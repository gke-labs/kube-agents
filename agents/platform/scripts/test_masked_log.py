"""masked_log.py, run as the entrypoint runs it: a real child, a real pipe.

The masking module is the real deploy/docker/patches/credential_redaction.py,
installed as ``agent.credential_redaction`` in a temporary tree. Only Hermes'
``agent.redact`` is a stand-in, masking one marker shape, so these tests run
without the image; the image build runs the wrapper against the real redactor.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
WRAPPER = HERE / "masked_log.py"
MODULE = HERE.parents[2] / "deploy" / "docker" / "patches" / "credential_redaction.py"
SECRET = "MARKERSECRET" + "q7" * 12

STUB_REDACT = textwrap.dedent(
    """
    import re
    import time

    def redact_sensitive_text(text, *, force=False, **_kwargs):
        if "SLOWMARKER" in text:  # a slow redaction, for the drain test
            time.sleep(0.5)
        return re.sub(r"MARKERSECRET\\w+", "MARK...ED", text)
    """
)


class MaskedLogTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        package = self.dir / "site" / "agent"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "redact.py").write_text(STUB_REDACT)
        shutil.copy(MODULE, package / "credential_redaction.py")
        self.log = self.dir / "server.log"

    def start(self, code: str, *, append: bool = False, with_module: bool = True):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.dir / "site") if with_module else str(self.dir)
        argv = [sys.executable, str(WRAPPER)]
        if append:
            argv.append("--append")
        argv += [str(self.log), "--", sys.executable, "-u", "-c", textwrap.dedent(code)]
        return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL)

    def wait_for(self, text: str, timeout: float = 10) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            body = self.log.read_text() if self.log.exists() else ""
            if text in body:
                return body
            time.sleep(0.02)
        self.fail(f"{text!r} never reached the log: {body!r}")

    def test_output_is_masked_and_the_status_is_the_commands(self):
        wrapper = self.start(
            f"""
            import sys
            print("out {SECRET}")
            sys.stderr.write("err {SECRET}\\n")
            sys.exit(3)
            """
        )
        self.assertEqual(wrapper.wait(10), 3)
        body = self.log.read_text()
        self.assertNotIn(SECRET, body)
        self.assertIn("out MARK...ED\n", body)
        self.assertIn("err MARK...ED\n", body)

    def test_the_log_is_truncated_unless_append(self):
        self.log.write_text("before\n")
        self.assertEqual(self.start("print('one')", append=True).wait(10), 0)
        self.assertEqual(self.log.read_text(), "before\none\n")
        self.assertEqual(self.start("print('two')").wait(10), 0)
        self.assertEqual(self.log.read_text(), "two\n")

    def test_sigterm_to_the_wrapper_reaches_the_command(self):
        wrapper = self.start(
            """
            import signal, sys, time
            def done(*_):
                print("got sigterm")
                sys.exit(0)
            signal.signal(signal.SIGTERM, done)
            print("ready")
            while True:
                time.sleep(0.1)
            """
        )
        self.wait_for("ready")
        wrapper.send_signal(signal.SIGTERM)
        self.assertEqual(wrapper.wait(10), 0)
        self.assertIn("got sigterm\n", self.log.read_text())

    def test_the_wrapper_exits_when_the_command_is_signalled_directly(self):
        wrapper = self.start(
            """
            import os, time
            print("pid", os.getpid())
            while True:
                time.sleep(0.1)
            """
        )
        body = self.wait_for("pid ")
        pid = int(body.split("pid ", 1)[1].split()[0])
        os.kill(pid, signal.SIGTERM)
        self.assertEqual(wrapper.wait(10), 128 + signal.SIGTERM)

    def test_without_the_module_output_is_discarded_not_written_raw(self):
        wrapper = self.start(f"print('out {SECRET}')", with_module=False)
        self.assertEqual(wrapper.wait(10), 0)
        body = self.log.read_text()
        self.assertNotIn(SECRET, body)
        self.assertTrue(body.startswith("kube-agents: output masking unavailable"), body)

    def test_the_last_lines_before_the_command_exits_reach_the_log(self):
        # The command's last lines are still being masked when it exits: the
        # wrapper waits for its pump to finish before it exits itself.
        wrapper = self.start(
            """
            print("SLOWMARKER")
            print("last line before exit")
            """
        )
        self.assertEqual(wrapper.wait(10), 0)
        self.assertTrue(self.log.read_text().endswith("last line before exit\n"), self.log.read_text())

    def test_usage(self):
        result = subprocess.run(
            [sys.executable, str(WRAPPER), str(self.log), "echo"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("usage:", result.stderr)


if __name__ == "__main__":
    unittest.main()
