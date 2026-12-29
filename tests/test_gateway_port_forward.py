"""hack/gateway-port-forward.sh against a fake kubectl.

The helper forwards a gateway door to the pod holding the gateway's Lease, if
the door's Service selects it, and restarts the forward when the lease moves.
The fake kubectl answers the three reads from files the test writes, and its
port-forward records the target and sleeps until killed.
"""

import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "hack" / "gateway-port-forward.sh"
DOOR_PORT = "8099"
LOCAL_PORT = "28099"
EXEC_MODE = 0o755
# Defaults in hack/gateway-port-forward.sh are 5s (poll) and 2s (respawn);
# override both so tests do not sleep through production intervals.
TEST_HOLDER_POLL_SECONDS = "0.05"
TEST_RESPAWN_DELAY_SECONDS = "0.05"
DEFAULT_HOLDER_POLL_SECONDS = "5"
DEFAULT_RESPAWN_DELAY_SECONDS = "2"
SLOW_RESPAWN_DELAY_SECONDS = "5"
PROMPT_EXIT_TIMEOUT_SECONDS = 2
EXIT_WAIT_SECONDS = 10
FAILING_SLEEP_EXIT_CODE = 42
COLLATED_UTF8_LOCALE = "en_US.UTF-8"
POLL_STEP_SECONDS = 0.02
MOVE_WAIT_SECONDS = 15
START_WAIT_SECONDS = 5

FAKE_KUBECTL = r"""#!/usr/bin/env bash
# args: -n <ns> <verb> ...
shift 2
echo "$1 $2" >>"${FAKE_DIR}/calls"
case "$1 $2" in
  "get lease")
    if [ -e "${FAKE_DIR}/lease_fails" ]; then
      echo 'Error from server (InternalError): an error on the server ("") has prevented the request from succeeding' >&2
      exit 1
    fi
    if [ -e "${FAKE_DIR}/lease_missing" ]; then
      echo 'Error from server (NotFound): leases.coordination.k8s.io "platform-agent-a2a-gateway" not found' >&2
      exit 1
    fi
    cat "${FAKE_DIR}/holder" ;;
  "get svc") printf 'app=platform-agent-a2a-gateway,' ;;
  "get pods")
    if [ -e "${FAKE_DIR}/pods_forbidden" ]; then
      echo 'Error from server (Forbidden): pods is forbidden: cannot list resource "pods"' >&2
      exit 1
    fi
    cat "${FAKE_DIR}/pods" ;;
  port-forward*)
    echo "$$" >>"${FAKE_DIR}/pids"
    echo "$2" >>"${FAKE_DIR}/forwards"
    if [ -e "${FAKE_DIR}/pf_exit" ]; then
      exit 1
    fi
    exec sleep 300 ;;
  *) echo "fake kubectl: unsupported $*" >&2; exit 1 ;;
esac
"""


class GatewayPortForwardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        kubectl = bin_dir / "kubectl"
        kubectl.write_text(FAKE_KUBECTL)
        kubectl.chmod(0o755)
        (self.dir / "forwards").write_text("")
        (self.dir / "pods").write_text("pod/gw-a\npod/gw-b\n")
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_DIR": str(self.dir),
            "KUBE_CONTEXT": "",
            "HOLDER_POLL_SECONDS": TEST_HOLDER_POLL_SECONDS,
            "RESPAWN_DELAY_SECONDS": TEST_RESPAWN_DELAY_SECONDS,
        }
        self.proc: subprocess.Popen[bytes] | None = None

    def tearDown(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=10)

    def start(self) -> None:
        self.proc = subprocess.Popen(
            ["bash", str(SCRIPT), "8099", "28099"],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def calls(self, verb: str) -> int:
        path = self.dir / "calls"
        return path.read_text().splitlines().count(verb) if path.exists() else 0

    def forwards(self) -> list[str]:
        return (self.dir / "forwards").read_text().split()

    def install_sleep_spy(self) -> None:
        real_sleep = shutil.which("sleep", path=os.environ["PATH"])
        assert real_sleep is not None
        spy = self.dir / "bin" / "sleep"
        spy.write_text(
            f'#!/usr/bin/env bash\nprintf \'%s %s\\n\' "$$" "$*" >>"${{FAKE_DIR}}/sleeps"\nexec "{real_sleep}" "$@"\n'
        )
        spy.chmod(EXEC_MODE)

    def wait_for_sleep_pid(self, want_seconds: str, within: float) -> int:
        path = self.dir / "sleeps"
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if path.exists():
                for line in path.read_text().splitlines():
                    parts = line.split(maxsplit=1)
                    if len(parts) == 2 and parts[1] == want_seconds:
                        return int(parts[0])
            time.sleep(POLL_STEP_SECONDS)
        seen = path.read_text().splitlines() if path.exists() else []
        self.fail(f"sleeps {seen}, want argument {want_seconds!r}")

    def wait_for(self, want: list[str], within: float) -> None:
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if self.forwards() == want:
                return
            time.sleep(POLL_STEP_SECONDS)
        self.fail(f"forwards {self.forwards()}, want {want}")

    def test_the_forward_follows_the_lease(self) -> None:
        (self.dir / "holder").write_text("gw-a")
        self.start()
        self.wait_for(["pod/gw-a"], START_WAIT_SECONDS)
        # A handover where gw-a's pod survives: the forward stays up, and
        # only the helper's read of the Lease notices.
        holder_tmp = self.dir / "holder.tmp"
        holder_tmp.write_text("gw-b")
        holder_tmp.replace(self.dir / "holder")
        self.wait_for(["pod/gw-a", "pod/gw-b"], MOVE_WAIT_SECONDS)

    def test_a_failed_lease_read_keeps_the_forward_that_is_up(self) -> None:
        # An API blip mid-forward moves nothing: the forward to gw-a stays,
        # and the failure is said.
        (self.dir / "holder").write_text("gw-a")
        self.start()
        self.wait_for(["pod/gw-a"], START_WAIT_SECONDS)
        (self.dir / "lease_fails").write_text("")
        polls = self.calls("get lease")
        deadline = time.monotonic() + MOVE_WAIT_SECONDS
        while time.monotonic() < deadline and self.calls("get lease") < polls + 2:
            time.sleep(POLL_STEP_SECONDS)
        self.assertGreaterEqual(self.calls("get lease"), polls + 2, "the helper stopped polling")
        self.assertEqual(self.forwards(), ["pod/gw-a"])
        (self.dir / "lease_fails").unlink()
        assert self.proc is not None
        self.proc.send_signal(signal.SIGTERM)
        _, stderr = self.proc.communicate(timeout=10)
        self.assertIn(b"reading lease platform-agent-a2a-gateway failed", stderr)

    def test_steady_polls_read_only_the_lease(self) -> None:
        # The Service and its pods are checked when the holder changes, not
        # on every poll.
        (self.dir / "holder").write_text("gw-a")
        self.start()
        self.wait_for(["pod/gw-a"], START_WAIT_SECONDS)
        polls = self.calls("get lease")
        deadline = time.monotonic() + MOVE_WAIT_SECONDS
        while time.monotonic() < deadline and self.calls("get lease") < polls + 2:
            time.sleep(POLL_STEP_SECONDS)
        self.assertGreaterEqual(self.calls("get lease"), polls + 2)
        self.assertEqual((self.calls("get svc"), self.calls("get pods")), (1, 1))

    def test_a_missing_lease_forwards_the_service_quietly(self) -> None:
        (self.dir / "holder").write_text("")
        (self.dir / "lease_missing").write_text("")
        self.start()
        self.wait_for(["svc/platform-agent-a2a-inject"], START_WAIT_SECONDS)
        assert self.proc is not None
        self.proc.send_signal(signal.SIGTERM)
        _, stderr = self.proc.communicate(timeout=10)
        self.assertNotIn(b"failed", stderr)

    def test_a_failed_pod_list_is_said_once_not_blamed_on_the_holder(self) -> None:
        # A caller without list on pods: the Service, and the read that
        # failed named, once, not every poll.
        (self.dir / "holder").write_text("gw-a")
        (self.dir / "pods_forbidden").write_text("")
        self.start()
        self.wait_for(["svc/platform-agent-a2a-inject"], START_WAIT_SECONDS)
        polls = self.calls("get lease")
        deadline = time.monotonic() + MOVE_WAIT_SECONDS
        while time.monotonic() < deadline and self.calls("get lease") < polls + 2:
            time.sleep(POLL_STEP_SECONDS)
        assert self.proc is not None
        self.proc.send_signal(signal.SIGTERM)
        _, stderr = self.proc.communicate(timeout=10)
        self.assertEqual(stderr.count(b"listing the pods svc/platform-agent-a2a-inject selects failed"), 1, stderr)
        self.assertIn(b"Forbidden", stderr)
        self.assertNotIn(b"which is not a pod", stderr)

    def test_a_holder_that_is_not_a_pod_name_gets_the_service(self) -> None:
        # A newline would pass grep -F as two patterns, gw-a among them.
        (self.dir / "holder").write_text("gw-a\nanything")
        self.start()
        self.wait_for(["svc/platform-agent-a2a-inject"], START_WAIT_SECONDS)

    def test_a_holder_the_service_does_not_select_gets_the_service(self) -> None:
        (self.dir / "holder").write_text("some-other-pod")
        self.start()
        self.wait_for(["svc/platform-agent-a2a-inject"], START_WAIT_SECONDS)

    def test_no_lease_forwards_the_service(self) -> None:
        (self.dir / "holder").write_text("")
        self.start()
        self.wait_for(["svc/platform-agent-a2a-inject"], START_WAIT_SECONDS)

    def test_sigterm_stops_the_forward(self) -> None:
        (self.dir / "holder").write_text("gw-a")
        self.start()
        self.wait_for(["pod/gw-a"], START_WAIT_SECONDS)
        assert self.proc is not None
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(timeout=10), 0)
        # The forward it ran (the fake's sleep, under the pid it recorded) is
        # gone with it.
        for pid in (self.dir / "pids").read_text().split():
            self.assert_pid_gone(int(pid), "forward", START_WAIT_SECONDS)

    def assert_pid_gone(self, pid: int, label: str, within: float) -> None:
        deadline = time.monotonic() + within
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(POLL_STEP_SECONDS)
        self.assertFalse(_alive(pid), f"{label} {pid} outlived the helper")

    def test_sigterm_wakes_default_poll_sleep_promptly(self) -> None:
        self.install_sleep_spy()
        self.env.pop("HOLDER_POLL_SECONDS")
        (self.dir / "holder").write_text("gw-a")
        self.start()
        self.wait_for(["pod/gw-a"], START_WAIT_SECONDS)
        sleep_pid = self.wait_for_sleep_pid(DEFAULT_HOLDER_POLL_SECONDS, START_WAIT_SECONDS)
        assert self.proc is not None
        started = time.monotonic()
        self.proc.send_signal(signal.SIGTERM)
        _, stderr = self.proc.communicate(timeout=EXIT_WAIT_SECONDS)
        elapsed = time.monotonic() - started
        self.assertEqual(self.proc.returncode, 0, stderr)
        self.assertLess(elapsed, PROMPT_EXIT_TIMEOUT_SECONDS)
        self.assertNotIn(b"Terminated", stderr)
        self.assert_pid_gone(sleep_pid, "sleep", PROMPT_EXIT_TIMEOUT_SECONDS)
        for pid in (self.dir / "pids").read_text().split():
            self.assert_pid_gone(int(pid), "forward", START_WAIT_SECONDS)

    def test_sigterm_wakes_respawn_sleep_promptly(self) -> None:
        self.install_sleep_spy()
        self.env["RESPAWN_DELAY_SECONDS"] = SLOW_RESPAWN_DELAY_SECONDS
        (self.dir / "holder").write_text("gw-a")
        (self.dir / "pf_exit").write_text("")
        self.start()
        sleep_pid = self.wait_for_sleep_pid(SLOW_RESPAWN_DELAY_SECONDS, START_WAIT_SECONDS)
        assert self.proc is not None
        started = time.monotonic()
        self.proc.send_signal(signal.SIGTERM)
        _, stderr = self.proc.communicate(timeout=EXIT_WAIT_SECONDS)
        elapsed = time.monotonic() - started
        self.assertEqual(self.proc.returncode, 0, stderr)
        self.assertLess(elapsed, PROMPT_EXIT_TIMEOUT_SECONDS)
        self.assertNotIn(b"Terminated", stderr)
        self.assert_pid_gone(sleep_pid, "sleep", PROMPT_EXIT_TIMEOUT_SECONDS)

    def test_unset_and_empty_interval_env_use_defaults(self) -> None:
        self.install_sleep_spy()
        (self.dir / "holder").write_text("gw-a")
        base_env = dict(self.env)
        cases = (
            ("respawn_unset", {"RESPAWN_DELAY_SECONDS": None}, True, DEFAULT_RESPAWN_DELAY_SECONDS),
            ("respawn_empty", {"RESPAWN_DELAY_SECONDS": ""}, True, DEFAULT_RESPAWN_DELAY_SECONDS),
            ("poll_empty", {"HOLDER_POLL_SECONDS": ""}, False, DEFAULT_HOLDER_POLL_SECONDS),
        )
        for label, overrides, exit_forward, want_seconds in cases:
            with self.subTest(case=label):
                for name in ("sleeps", "pids", "pf_exit"):
                    (self.dir / name).unlink(missing_ok=True)
                (self.dir / "forwards").write_text("")
                self.env = dict(base_env)
                for key, value in overrides.items():
                    if value is None:
                        self.env.pop(key, None)
                    else:
                        self.env[key] = value
                if exit_forward:
                    (self.dir / "pf_exit").write_text("")
                try:
                    self.start()
                    if not exit_forward:
                        self.wait_for(["pod/gw-a"], START_WAIT_SECONDS)
                    sleep_pid = self.wait_for_sleep_pid(want_seconds, START_WAIT_SECONDS)
                    assert self.proc is not None
                    started = time.monotonic()
                    self.proc.send_signal(signal.SIGTERM)
                    _, stderr = self.proc.communicate(timeout=EXIT_WAIT_SECONDS)
                    elapsed = time.monotonic() - started
                    self.assertEqual(self.proc.returncode, 0, stderr)
                    if float(want_seconds) > PROMPT_EXIT_TIMEOUT_SECONDS:
                        self.assertLess(elapsed, PROMPT_EXIT_TIMEOUT_SECONDS)
                    self.assertNotIn(b"Terminated", stderr)
                    self.assert_pid_gone(sleep_pid, "sleep", PROMPT_EXIT_TIMEOUT_SECONDS)
                    for pid in (self.dir / "pids").read_text().split():
                        self.assert_pid_gone(int(pid), "forward", START_WAIT_SECONDS)
                finally:
                    self.tearDown()
                    self.proc = None

    def test_failing_sleep_exits_and_stops_the_forward(self) -> None:
        real_sleep = shutil.which("sleep", path=os.environ["PATH"])
        assert real_sleep is not None
        fake_sleep = self.dir / "bin" / "sleep"
        fake_sleep.write_text(
            "#!/usr/bin/env bash\n"
            f'if [ "$1" = "{TEST_HOLDER_POLL_SECONDS}" ] && [ -e "${{FAKE_DIR}}/fail_sleep" ]; then\n'
            '  printf \'%s\\n\' "$*" >>"${FAKE_DIR}/fail_sleeps"\n'
            "  echo 'sleep: forced failure' >&2\n"
            f"  exit {FAILING_SLEEP_EXIT_CODE}\n"
            "fi\n"
            f'exec "{real_sleep}" "$@"\n'
        )
        fake_sleep.chmod(EXEC_MODE)
        (self.dir / "holder").write_text("gw-a")
        self.start()
        self.wait_for(["pod/gw-a"], START_WAIT_SECONDS)
        (self.dir / "fail_sleep").write_text("")
        assert self.proc is not None
        _, stderr = self.proc.communicate(timeout=EXIT_WAIT_SECONDS)
        self.assertEqual(self.proc.returncode, FAILING_SLEEP_EXIT_CODE, stderr)
        self.assertIn(b"sleep: forced failure", stderr)
        self.assertEqual((self.dir / "fail_sleeps").read_text().splitlines(), [TEST_HOLDER_POLL_SECONDS])
        self.assertEqual(self.forwards(), ["pod/gw-a"])
        pids = (self.dir / "pids").read_text().split()
        self.assertEqual(len(pids), 1)
        self.assert_pid_gone(int(pids[0]), "forward", START_WAIT_SECONDS)

    def test_invalid_interval_env_is_rejected(self) -> None:
        bad_values = (
            "0",
            "0.0",
            "0.00",
            "-1",
            "+1",
            ".5",
            "5.",
            "5s",
            "1e2",
            "5 5",
            "5;id",
            "5\n0",
            "\u0665",
            "\uff15",
        )
        for var in ("HOLDER_POLL_SECONDS", "RESPAWN_DELAY_SECONDS"):
            for bad in bad_values:
                with self.subTest(var=var, value=bad):
                    env = {
                        **self.env,
                        "LC_ALL": COLLATED_UTF8_LOCALE,
                        "LANG": COLLATED_UTF8_LOCALE,
                        var: bad,
                    }
                    res = subprocess.run(
                        ["bash", str(SCRIPT), DOOR_PORT, LOCAL_PORT],
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=START_WAIT_SECONDS,
                        check=False,
                    )
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn(var.encode(), res.stderr)
        self.assertFalse((self.dir / "calls").exists())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True

if __name__ == "__main__":
    unittest.main()
