"""The drift-detector's two lifecycle edges in deploy/shared/start-services.sh.

Both are invisible when they break. The container stays Ready either way, the
detector's own logs look the same, and what is lost -- a graceful shutdown, or
the truthfulness of the one ALERT this feature has -- shows up somewhere else
entirely, days later.

Shutdown has three parts and each has its own failure. `terminate` has to signal
each supervised process before it kills the subshell supervising it, because the
other order reparents the process to PID 1 the moment the subshell dies, after
which `pkill -P` on the dead subshell's pid matches nothing. It then has to
outlive the signal it sent: this script is the container's PID 1, so returning
from `terminate` is the script exiting, and the kernel takes the PID namespace
with it -- a SIGTERM delivered and not waited for buys nothing over a SIGKILL.
And it must not orphan a process launched during the wait, which is what a
supervisor free to go round its loop will do: the process it was supervising
exits, the loop reaches its backoff `sleep`, and once that elapses it starts a
replacement inside the drain that the drain then kills unsignalled.

That last one is why every fake supervisor below is the shape the script ships --
a `while true` loop that runs its process in the foreground and sleeps between
runs -- and not the `( child & wait )` shape that is easier to write. Against the
easier shape the supervisor exits as soon as its child does, so the drain's poll
goes empty on its own and a drain that would loop forever against the real thing
looks correct.

What all three protect is the detector's shutdown, which NACKs the records it
has not finished with so that they redeliver rather than each costing a
duplicate inject, and the watcher's, which writes its dedup snapshot so that a
restart does not replay every event still inside the API server's TTL.

`wait_for_drift_daemon` has to wait for the Session KV server before every
launch, and has to do it inside the supervisor subshell. This container is a
native sidecar, so it starts before the platform-agent container the daemon runs
in; the detector's startup check against the daemon is fatal by design, so
without the wait it exits on connection-refused two or three times on every cold
start and the supervisor prints "NO out-of-band changes are being detected"
while nothing is wrong. Waiting in the foreground instead would trade that for a
script that does not reach its `wait -n` on the credential path for as long as
the deadline runs, during which a dead credential runtime or Envoy would not end
the container.

Every launch rather than the first, because being a native sidecar cuts the
other way too: this container outlives the platform-agent container, so an agent
restart at any point takes the daemon away while the supervisor keeps going. A
wait above the loop would cover the cold start and leave every relaunch after
that reaching the same connection-refused by the same fatal path.

The intervals both of those sleep on arrive from the environment unfiltered, so
the last class here holds the clamp that keeps a hand-typed value from turning a
supervisor into a hot loop or the wait into a permanent one.

These run bash against the functions and constants as they ship rather than
against a copy, so a fix to the script cannot pass a test of last week's text.
"""

import os
import pathlib
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _lift_shell import lift_constant, lift_function  # noqa: E402

_REPO_ROOT = _HERE.parent
_SCRIPT = _REPO_ROOT / "deploy" / "shared" / "start-services.sh"

# Long enough that the child is still running when terminate() is called, short
# enough that a hung test is a slow test rather than a stuck suite.
_CHILD_LIFETIME_SECONDS = 30

# How long to wait for the fake child to install its SIGTERM trap, and for it
# to react once signalled. Both are a loop iteration of a bash script on an
# unloaded machine; the ceiling is for a loaded CI runner.
_MARKER_TIMEOUT_SECONDS = 10.0
_MARKER_POLL_SECONDS = 0.05

# How long the fake child spends shutting down, and the floor terminate() must
# therefore not return before. Two seconds is comfortably longer than the
# milliseconds a signal-and-return takes, and comfortably shorter than the drain
# budget the script ships.
_CHILD_SHUTDOWN_SECONDS = 2
_SHUTDOWN_FLOOR_SECONDS = 1.0

# The drain budget handed to terminate() when the test wants it to expire: a
# child that ignores SIGTERM must not hold the container open indefinitely.
_SHORT_DRAIN_SECONDS = 2
_DRAIN_CEILING_SECONDS = 8.0

# The supervisors' budget in the test that proves the runtime drain has its own:
# well past the ceiling above, so a drain that used it fails on the clock, and
# inside _run_bash's timeout, so it fails on the assertion rather than by hanging.
_LONG_DRAIN_SECONDS = 20

# The broker role's runtime budget in the test that proves the role picks it:
# longer than _SHORT_DRAIN_SECONDS by more than a poll, so the clock tells the
# two apart, and inside _DRAIN_CEILING_SECONDS.
_BROKER_RUNTIME_DRAIN_SECONDS = 5

# The exec role's runtime budget in the same test: at _DRAIN_CEILING_SECONDS, so
# a broker that waited it fails the broker row's ceiling, and its floor sits
# above the broker's budget, so an exec pod that waited the broker's fails. Its
# ceiling allows the broker row's slack past the budget, inside _run_bash's
# timeout.
_EXEC_RUNTIME_DRAIN_SECONDS = 8
_EXEC_DRAIN_CEILING_SECONDS = 11.0

# How long to give bash to reap a supervisor the drain has just killed. The wait
# is what makes the check deterministic: SIGKILL is delivered synchronously but
# the reap that makes `kill -0` fail is a SIGCHLD the shell handles when it next
# runs a command, so testing once immediately after terminate() races it.
_REAP_OBSERVATION_SECONDS = 2

# The fake supervisor's backoff between runs of its process. Short enough that a
# supervisor still free to go round its loop gets there well inside the drain
# budget below, which is the whole point of the relaunch test: the defect has to
# have room to happen, or the test passes on a broken drain by running out of
# scenario rather than by being satisfied.
_SUPERVISOR_BACKOFF_SECONDS = 2

# The drain budget for the relaunch test. Comfortably longer than a backoff plus
# the relaunch after it, so a drain that leaves the supervisor looping fails on
# the replacement it orphaned rather than on the clock.
_RELAUNCH_DRAIN_SECONDS = 8

# How long that test's child takes to shut down, so that the drain's first poll
# lands while it is still there. A child that dies the instant it is signalled
# lets the drain finish before the supervisor has left its loop, which is a pass
# for a reason the test is not making an assertion about.
_RELAUNCH_SHUTDOWN_SECONDS = 1

# What the drain should cost once the supervisor leaves its loop: its child exits
# on the signal, so anything near the budget means the poll never went empty.
_EARLY_BREAK_CEILING_SECONDS = 4.0

# Every setting the clamp block covers, with a value the clamp leaves alone. The
# harness sets all of them because `clamp_at_least` reads each by name under
# `set -u`, and a test interested in one still has to supply the rest.
_GOOD_INTERVAL_SECONDS = 10
_CLAMPED_SETTINGS = (
    "WATCHER_RETRY_MIN_SECONDS",
    "WATCHER_RETRY_MAX_SECONDS",
    "DRIFT_RETRY_MIN_SECONDS",
    "DRIFT_RETRY_MAX_SECONDS",
    "DRIFT_DAEMON_POLL_SECONDS",
    "DRIFT_DAEMON_WAIT_SECONDS",
    "WATCHER_HEALTHY_RUN_SECONDS",
    "DRIFT_HEALTHY_RUN_SECONDS",
    "DRIFT_SHORT_EXIT_ALERT_COUNT",
)

# A value that is all digits, in range, and still fatal: bash reads a leading
# zero as octal, and 8 is not an octal digit, so `$(( 08 ))` is an error rather
# than eight. `012` would be the quieter half of the same bug -- valid octal,
# silently ten -- but an error is the half a test can assert on cheaply.
_LEADING_ZERO_VALUE = "08"

# The two ceilings and the settings that floor them. A test that hands a ceiling
# a small value has to lower its floor too, or the clamp it is measuring is the
# floor's rather than the one it meant to exercise.
_CEILING_FLOORS = {
    "WATCHER_RETRY_MAX_SECONDS": "WATCHER_RETRY_MIN_SECONDS",
    "DRIFT_RETRY_MAX_SECONDS": "DRIFT_RETRY_MIN_SECONDS",
}

# The deadline handed to wait_for_drift_daemon when the test wants it to expire.
# Two polls of one second: enough to prove it loops rather than falling straight
# through, short enough to keep the suite fast.
_SHORT_WAIT_SECONDS = 2
_SHORT_POLL_SECONDS = 1

# What "returned promptly" means for the connect-succeeds case. One poll
# interval is 1s in that test, so anything under it proves the function did not
# sleep before noticing the listener.
_PROMPT_RETURN_SECONDS = 1.0

# Long enough that a wait loop which never advances its counter is still going
# when we look, short enough not to dominate the suite.
_HANG_OBSERVATION_SECONDS = 6

# A port nothing listens on, for the probes that have to fail. Port 1 rather
# than an ephemeral one the kernel just handed back: binding and closing a
# socket returns a number anything on the machine may claim before bash probes
# it, which is a rare green where a red belongs, and holding the socket bound
# instead makes macOS hang the connect for eight seconds rather than refusing
# it. Port 1 needs root to bind and is refused immediately on both platforms.
_UNLISTENING_PORT = 1


def _run_bash(
    script: str, timeout: float = _MARKER_TIMEOUT_SECONDS * 3
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _interval_settings(**overrides: object) -> str:
    """Bash assignments for every setting the clamp block reads.

    All of them every time: `clamp_at_least` dereferences each by name under
    `set -u`, so a test interested in one still has to supply the rest, and the
    ones it is not interested in get a value the clamp leaves alone.
    """
    values: dict[str, object] = dict.fromkeys(_CLAMPED_SETTINGS, _GOOD_INTERVAL_SECONDS)
    values.update(overrides)
    return "\n".join(f'{name}="{value}"' for name, value in values.items())


def _kill_recorded(pidfile: pathlib.Path) -> None:
    """SIGKILL the process whose pid is in `pidfile`, if it is still there.

    A test that proves the drain gives up leaves behind the process it gave up
    on. Left alone it holds the harness's stdout pipe open for its whole
    lifetime, which turns every later assertion in the module into a wait.
    """
    try:
        os.kill(int(pidfile.read_text().strip()), signal.SIGKILL)
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        pass


class _ScriptCase(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _SCRIPT.read_text()

    def lift(self, name: str) -> str:
        return lift_function(name, self.text, _SCRIPT)

    def clamp_block(self) -> str:
        """The shipped interval clamp: the floor, the helper, and the calls.

        The three together, because each is inert without the others -- a helper
        nobody calls clamps nothing, and the calls are what decide which settings
        are covered and which floor each gets.
        """
        calls = re.findall(r"^clamp_at_least .*$", self.text, re.M)
        assert calls, f"{_SCRIPT} no longer clamps anything"
        return "\n".join(
            [
                lift_constant("MIN_SETTING_VALUE", self.text, _SCRIPT),
                lift_function("clamp_at_least", self.text, _SCRIPT),
                *calls,
            ]
        )


class TerminateShutsTheProcessDownRatherThanJustSignallingIt(_ScriptCase):
    """The three shutdown edges, exercised as bash rather than read as text."""

    def _harness(
        self,
        body: str,
        drain: int = _SHORT_DRAIN_SECONDS,
        runtime_drain: int = _SHORT_DRAIN_SECONDS,
        role: str = "combined",
        broker_runtime_drain: int = _LONG_DRAIN_SECONDS,
        exec_runtime_drain: int = _LONG_DRAIN_SECONDS,
    ) -> str:
        """The shipped drain functions, wired to a fake supervisor.

        `body` sets up `drift_pid` and then calls terminate; the caller asserts
        on what the child left behind.
        """
        return f"""
        set -euo pipefail
        readonly SHUTDOWN_DRAIN_SECONDS={drain}
        readonly SHUTDOWN_DRAIN_POLL_SECONDS=1
        readonly RUNTIME_DRAIN_SECONDS={runtime_drain}
        readonly BROKER_RUNTIME_DRAIN_SECONDS={broker_runtime_drain}
        readonly EXEC_RUNTIME_DRAIN_SECONDS={exec_runtime_drain}
        CREDENTIAL_PROXY_ROLE={role}
        {self.lift("drain_supervised")}
        {self.lift("wait_for_exit")}
        {self.lift("drain_runtime")}
        {self.lift("terminate")}
        runtime_pid=""
        envoy_pid=""
        watcher_pid=""
        drift_pid=""
        store_pid=""
        findings_pid=""
        revocations_pid=""
        {body}
        """

    def _supervisor(
        self,
        child: str,
        pidfile: pathlib.Path,
        backoff: int = _SUPERVISOR_BACKOFF_SECONDS,
    ) -> str:
        """A fake supervisor of the shape both launchers ship, assigned to drift_pid.

        A `while true` loop that runs its process in the *foreground* and sleeps
        between runs, carrying the `trap 'exit 0' TERM` the real ones carry. Both
        halves matter. The process is a real child, so `pkill -P` reaches it; the
        loop means a drain that signals only the child does not end the
        supervisor, which is the difference between this and a
        `( child & wait )` stand-in that exits when its child does and makes a
        broken drain look correct.

        Its output goes to /dev/null and its pid to `pidfile`, both because a
        drain under test may fail to end it: on the captured pipe it would block
        `subprocess.run` until the timeout instead of failing an assertion, and
        unrecorded it would loop for the rest of the session.
        """
        return f"""
        (
          trap 'exit 0' TERM
          while true; do
            bash -c {shlex.quote(child)} || true
            sleep {backoff}
          done
        ) >/dev/null 2>&1 &
        drift_pid=$!
        echo "${{drift_pid}}" > {pidfile}
        """

    def test_the_supervised_process_receives_sigterm(self) -> None:
        """The first regression: kill the subshell first and this never arrives."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            ready = tmpdir / "ready"
            signalled = tmpdir / "signalled"
            supervisor = tmpdir / "supervisor"

            child = f"""trap 'touch {signalled}; exit 0' TERM
                        touch {ready}
                        for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
            body = f"""
            {self._supervisor(child, supervisor)}
            while [ ! -e {ready} ]; do sleep {_MARKER_POLL_SECONDS}; done
            terminate
            """
            try:
                _run_bash(self._harness(body))
            finally:
                _kill_recorded(supervisor)

            self.assertTrue(
                signalled.exists(),
                "the supervised process did not receive SIGTERM; terminate() most likely "
                "killed the supervisor subshell first, reparenting the process to PID 1 "
                "where `pkill -P` on the dead pid matches nothing",
            )

    def test_it_waits_for_the_signalled_process_to_finish(self) -> None:
        """The second: a SIGTERM this script does not outlive buys nothing.

        `terminate` returning is the script exiting, and the script is the
        container's PID 1, so the kernel SIGKILLs whatever is still shutting
        down. The detector budgets ten seconds to settle its in-flight records.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            ready = tmpdir / "ready"
            done = tmpdir / "done"
            returned = tmpdir / "returned"
            supervisor = tmpdir / "supervisor"

            child = f"""trap 'sleep {_CHILD_SHUTDOWN_SECONDS}; touch {done}; exit 0' TERM
                        touch {ready}
                        for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
            body = f"""
            {self._supervisor(child, supervisor)}
            while [ ! -e {ready} ]; do sleep {_MARKER_POLL_SECONDS}; done
            terminate
            touch {returned}
            echo "terminate-returned"
            """
            try:
                started = time.monotonic()
                result = _run_bash(self._harness(body, drain=_CHILD_SHUTDOWN_SECONDS * 5))
                elapsed = time.monotonic() - started
            finally:
                _kill_recorded(supervisor)

            self.assertIn("terminate-returned", result.stdout)
            self.assertTrue(
                done.exists(),
                "terminate() returned before the process it signalled had finished "
                "shutting down; as PID 1 that is the script exiting, and the kernel "
                "SIGKILLs the shutdown it just started",
            )
            self.assertLess(
                done.stat().st_mtime,
                returned.stat().st_mtime,
                "the signalled process finished after terminate() returned, so on a "
                "real pod it would have been SIGKILLed mid-shutdown",
            )
            self.assertGreater(
                elapsed,
                _SHUTDOWN_FLOOR_SECONDS,
                "terminate() returned too quickly to have waited for anything",
            )

    def _runtime(self, child: str, pidfile: pathlib.Path) -> str:
        """A fake credential runtime assigned to runtime_pid: one process, no loop.

        The broker's shutdown handler is a trap that spends a settle window
        before exiting, which is what the child stands in for.
        """
        return f"""
        bash -c {shlex.quote(child)} >/dev/null 2>&1 &
        runtime_pid=$!
        echo "${{runtime_pid}}" > {pidfile}
        """

    def test_it_waits_for_the_credential_runtime_to_finish(self) -> None:
        """The runtime leaves on SIGTERM (its settle window, its Pub/Sub hand-back);
        a terminate() that killed it and returned SIGKILLed that mid-drain as PID 1.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            ready = tmpdir / "ready"
            done = tmpdir / "done"
            returned = tmpdir / "returned"
            runtime = tmpdir / "runtime"

            child = f"""trap 'sleep {_CHILD_SHUTDOWN_SECONDS}; touch {done}; exit 0' TERM
                        touch {ready}
                        for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
            body = f"""
            {self._runtime(child, runtime)}
            while [ ! -e {ready} ]; do sleep {_MARKER_POLL_SECONDS}; done
            terminate
            touch {returned}
            echo "terminate-returned"
            """
            try:
                started = time.monotonic()
                result = _run_bash(
                    self._harness(body, runtime_drain=_CHILD_SHUTDOWN_SECONDS * 5)
                )
                elapsed = time.monotonic() - started
            finally:
                _kill_recorded(runtime)

            self.assertIn("terminate-returned", result.stdout)
            self.assertTrue(
                done.exists(),
                "terminate() returned before the credential runtime had finished shutting "
                "down; as PID 1 that is the script exiting, and the kernel SIGKILLs the "
                "settle window the runtime had just started",
            )
            self.assertLess(done.stat().st_mtime, returned.stat().st_mtime)
            self.assertGreater(elapsed, _SHUTDOWN_FLOOR_SECONDS)

    def test_the_runtime_drain_leaves_the_brokered_commands_to_the_runtime(self) -> None:
        """The runtime's children are brokered commands mid-flight; the runtime keeps
        its exec route open through its settle window so they finish. A shell-side
        sweep of them (what drain_supervised does for a supervisor's process) would
        end them at the first instant of the stop.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            ready = tmpdir / "ready"
            command_signalled = tmpdir / "command-signalled"
            runtime = tmpdir / "runtime"

            # The fake runtime: one child standing in for a brokered command,
            # then a TERM trap that exits without touching it, as the real
            # runtime leaves a running command to finish inside its window.
            # The command touches `ready` itself, after its trap, so terminate
            # cannot run before the trap that the assertion depends on exists.
            child = f"""bash -c 'trap "touch {command_signalled}; exit 0" TERM
                                 touch {ready}
                                 for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done' &
                        trap 'exit 0' TERM
                        for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
            body = f"""
            {self._runtime(child, runtime)}
            while [ ! -e {ready} ]; do sleep {_MARKER_POLL_SECONDS}; done
            terminate
            echo "terminate-returned"
            """
            try:
                result = _run_bash(self._harness(body))
            finally:
                _kill_recorded(runtime)
                # SIGKILL, never SIGTERM: the orphaned command's TERM trap is
                # the very marker the assertion below needs to find absent.
                subprocess.run(["pkill", "-KILL", "-f", f"touch {command_signalled}"], check=False)

            self.assertIn("terminate-returned", result.stdout)
            self.assertFalse(
                command_signalled.exists(),
                "terminate() sent SIGTERM to the runtime's child, a brokered command in "
                "flight, at the first instant of the stop; the runtime's settle window "
                "exists so that command can finish",
            )

    def test_the_runtime_drain_is_bounded_by_its_own_budget(self) -> None:
        """A runtime that ignores SIGTERM holds the container for RUNTIME_DRAIN_SECONDS,
        not for the supervisors' budget: the two are sized for different pods.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            ready = tmpdir / "ready"
            runtime = tmpdir / "runtime"

            child = f"""trap '' TERM
                        touch {ready}
                        for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
            body = f"""
            {self._runtime(child, runtime)}
            while [ ! -e {ready} ]; do sleep {_MARKER_POLL_SECONDS}; done
            terminate
            echo "terminate-returned"
            """
            try:
                started = time.monotonic()
                result = _run_bash(
                    self._harness(body, drain=_LONG_DRAIN_SECONDS, runtime_drain=_SHORT_DRAIN_SECONDS)
                )
                elapsed = time.monotonic() - started
            finally:
                _kill_recorded(runtime)

            self.assertIn("terminate-returned", result.stdout)
            self.assertLess(
                elapsed,
                _DRAIN_CEILING_SECONDS,
                "terminate() waited on the runtime for the supervisors' budget rather "
                "than RUNTIME_DRAIN_SECONDS",
            )

    def test_the_broker_and_exec_roles_wait_on_their_own_longer_budgets(self) -> None:
        """The standalone broker and the exec tier's pods drain their requests in
        flight on SIGTERM, so their runtime gets BROKER_RUNTIME_DRAIN_SECONDS or,
        for the exec role's longer drain, EXEC_RUNTIME_DRAIN_SECONDS; the sidecar
        roles keep RUNTIME_DRAIN_SECONDS, which their pods' grace periods hold.
        """
        for role, floor, ceiling in (
            ("broker", _BROKER_RUNTIME_DRAIN_SECONDS - 1, _DRAIN_CEILING_SECONDS),
            ("exec", _EXEC_RUNTIME_DRAIN_SECONDS - 1, _EXEC_DRAIN_CEILING_SECONDS),
            ("combined", 0, _BROKER_RUNTIME_DRAIN_SECONDS - 1),
        ):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp:
                tmpdir = pathlib.Path(tmp)
                ready = tmpdir / "ready"
                runtime = tmpdir / "runtime"
                child = f"""trap '' TERM
                            touch {ready}
                            for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
                body = f"""
                {self._runtime(child, runtime)}
                while [ ! -e {ready} ]; do sleep {_MARKER_POLL_SECONDS}; done
                terminate
                echo "terminate-returned"
                """
                try:
                    started = time.monotonic()
                    result = _run_bash(self._harness(
                        body, runtime_drain=_SHORT_DRAIN_SECONDS, role=role,
                        broker_runtime_drain=_BROKER_RUNTIME_DRAIN_SECONDS,
                        exec_runtime_drain=_EXEC_RUNTIME_DRAIN_SECONDS,
                    ))
                    elapsed = time.monotonic() - started
                finally:
                    _kill_recorded(runtime)

                self.assertIn("terminate-returned", result.stdout)
                self.assertGreaterEqual(elapsed, floor, f"the {role} role cut the runtime's drain short")
                self.assertLess(elapsed, ceiling, f"the {role} role waited past its own budget")

    def test_it_gives_up_on_a_process_that_ignores_sigterm(self) -> None:
        """The drain is bounded: the pod's grace period is not ours to spend."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            pidfile = tmpdir / "pid"
            supervisor = tmpdir / "supervisor"

            # This child outlives the harness by design, so it records its pid
            # for the cleanup below rather than being left to the reaper. Its
            # supervisor outlives it too: bash runs the trap between commands, so
            # a supervisor whose foreground child never returns never reaches it.
            child = f"""trap '' TERM
                        echo $$ > {pidfile}
                        for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
            # Whether the supervisor is gone afterwards is the other half of the
            # claim, and the poll is why it is not a race: SIGKILL lands at once
            # but the reap that makes `kill -0` fail is a SIGCHLD this shell
            # handles between commands.
            reap_polls = int(_REAP_OBSERVATION_SECONDS / _MARKER_POLL_SECONDS)
            body = f"""
            {self._supervisor(child, supervisor)}
            while [ ! -s {pidfile} ]; do sleep {_MARKER_POLL_SECONDS}; done
            terminate
            echo "terminate-returned"
            reaped=no
            for _ in $(seq 1 {reap_polls}); do
              kill -0 "$(cat {supervisor})" 2>/dev/null || {{ reaped=yes; break; }}
              sleep {_MARKER_POLL_SECONDS}
            done
            echo "supervisor-reaped=${{reaped}}"
            """
            try:
                started = time.monotonic()
                result = _run_bash(self._harness(body))
                elapsed = time.monotonic() - started
            finally:
                _kill_recorded(pidfile)
                _kill_recorded(supervisor)

            self.assertIn("terminate-returned", result.stdout)
            self.assertLess(
                elapsed,
                _DRAIN_CEILING_SECONDS,
                "terminate() outlasted its drain budget waiting on a process that "
                "will never exit",
            )
            self.assertIn(
                "supervisor-reaped=yes",
                result.stdout,
                "the drain gave up without ending the supervisor. Its last resort "
                "has to be SIGKILL: the trap defers a second SIGTERM exactly as it "
                "deferred the first, and a supervisor still running at the budget "
                "is by definition one whose process did not return",
            )

    def test_the_supervisor_does_not_relaunch_inside_the_drain(self) -> None:
        """The third: the drain must end the loop, not just the process in it.

        Signalling only the child leaves the supervisor going round: the child
        exits, the loop reaches its backoff `sleep`, and when that elapses it
        starts a replacement *inside* the drain -- which the drain then kills
        without signalling, since its one round of `pkill` is long past. The
        symptom on a pod is a detector that is SIGKILLed mid-flight on every
        shutdown, redelivering whatever it was holding, and a drain that always
        costs its full budget: the drain that had this bug polled the child set
        with `pgrep -P`, and the backoff `sleep` is itself a child, so the poll
        never went empty. The shipped drain polls the supervisors themselves.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            launches = tmpdir / "launches"
            supervisor = tmpdir / "supervisor"

            child = f"""trap 'sleep {_RELAUNCH_SHUTDOWN_SECONDS}; exit 0' TERM
                        echo started >> {launches}
                        for _ in $(seq 1 {_CHILD_LIFETIME_SECONDS * 10}); do sleep 0.1; done"""
            body = f"""
            {self._supervisor(child, supervisor)}
            while [ ! -s {launches} ]; do sleep {_MARKER_POLL_SECONDS}; done
            terminate
            echo "terminate-returned"
            """
            try:
                started = time.monotonic()
                result = _run_bash(self._harness(body, drain=_RELAUNCH_DRAIN_SECONDS))
                elapsed = time.monotonic() - started
                # The replacement, if there is one, may still be starting as
                # terminate() returns.
                time.sleep(_SUPERVISOR_BACKOFF_SECONDS)
            finally:
                _kill_recorded(supervisor)

            self.assertIn("terminate-returned", result.stdout)
            self.assertEqual(
                launches.read_text().count("started"),
                1,
                "the supervisor went round its loop during the drain and started a "
                "replacement, which terminate() then killed without signalling",
            )
            self.assertLess(
                elapsed,
                _EARLY_BREAK_CEILING_SECONDS,
                "the drain ran for most of its budget although the supervised process "
                "exited at once, so the poll kept finding the supervisor alive -- still "
                "in its loop, waiting out the backoff `sleep` rather than leaving on the "
                "trap",
            )

    def test_both_launchers_leave_their_loop_on_sigterm(self) -> None:
        """The mechanism above, asserted against the two real supervisors.

        bash defers a trap until the foreground command returns, which is what
        makes this safe: the supervised process still gets its full shutdown, and
        the supervisor then exits instead of reaching its backoff `sleep`. Drop
        the trap from either launcher and the orphan comes back with every test
        above still green, because they run a fake supervisor rather than these.
        """
        for name in ("start_event_watcher", "start_drift_detector", "start_audit_report_store", "start_findings_listener", "start_session_revocations"):
            with self.subTest(launcher=name):
                self.assertIn(
                    "trap 'exit 0' TERM",
                    self.lift(name),
                    f"{name}'s supervisor no longer leaves its loop on SIGTERM, so "
                    "terminate() can orphan the replacement it starts mid-drain",
                )

    def test_both_supervisors_are_drained_and_the_signal_precedes_the_kill(self) -> None:
        # The wait and the last-resort kill live in wait_for_exit. The order
        # is asserted in two halves: drain_supervised signals and then calls
        # wait_for_exit (its own text), and wait_for_exit polls before it
        # kills (its text); a concatenation alone could not tell whether
        # drain_supervised waits at all.
        supervised = self.lift("drain_supervised")
        waiter = self.lift("wait_for_exit")
        handoff_at = supervised.find("wait_for_exit")
        self.assertNotEqual(handoff_at, -1, "drain_supervised no longer waits for them to exit")
        self.assertLess(
            max(supervised.find("pkill -TERM -P"), supervised.find('kill -TERM "${pid}"')),
            handoff_at,
            "drain_supervised waits before it signals, so it waits for nothing",
        )
        drain = supervised + waiter
        pkill_at = drain.find("pkill -TERM -P")
        term_at = drain.find('kill -TERM "${pid}"')
        wait_at = drain.find('kill -0 "${pid}"')
        kill_at = drain.find('kill -KILL "${pid}"')

        self.assertNotEqual(pkill_at, -1, "drain_supervised no longer signals children")
        self.assertNotEqual(term_at, -1, "drain_supervised no longer signals the supervisors")
        self.assertNotEqual(wait_at, -1, "drain_supervised no longer waits for them to exit")
        self.assertNotEqual(
            kill_at,
            -1,
            "drain_supervised's last resort is no longer SIGKILL; a second SIGTERM is "
            "deferred by the supervisor's trap exactly as the first was, so it cannot "
            "end a supervisor whose process is ignoring the signal",
        )
        self.assertLess(
            max(pkill_at, term_at),
            wait_at,
            "drain_supervised waits before it signals, so it waits for nothing",
        )
        self.assertLess(
            wait_at,
            kill_at,
            "drain_supervised kills the supervisors before its children have exited, "
            "reparenting them to PID 1 mid-shutdown",
        )

        terminate = self.lift("terminate")
        for pid_var in ("watcher_pid", "drift_pid", "store_pid", "findings_pid", "revocations_pid"):
            with self.subTest(pid_var=pid_var):
                self.assertRegex(
                    terminate,
                    r"supervisors\+=\(\"\$\{%s\}\"\)" % pid_var,
                    f"terminate() no longer drains {pid_var}",
                )


class WaitForDriftDaemon(_ScriptCase):
    def _harness(self, port: int, wait: int, poll: str) -> str:
        return f"""
        set -u
        readonly KV_DAEMON_HOST=127.0.0.1
        readonly KV_DAEMON_PORT={port}
        readonly KV_DAEMON_URL="http://127.0.0.1:{port}"
        {_interval_settings(DRIFT_DAEMON_WAIT_SECONDS=wait, DRIFT_DAEMON_POLL_SECONDS=poll)}
        {self.clamp_block()}
        {self.lift("wait_for_drift_daemon")}
        wait_for_drift_daemon
        echo "returned=$?"
        """

    def test_it_returns_as_soon_as_the_daemon_is_listening(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]

            started = time.monotonic()
            result = _run_bash(self._harness(port, _SHORT_WAIT_SECONDS, str(_SHORT_POLL_SECONDS)))
            elapsed = time.monotonic() - started

        self.assertIn("returned=0", result.stdout)
        self.assertLess(
            elapsed,
            _PROMPT_RETURN_SECONDS + _SHORT_POLL_SECONDS,
            "the wait did not notice a listening daemon on its first probe",
        )
        self.assertNotIn("was not listening", result.stderr)

    def test_it_gives_up_after_the_deadline_rather_than_blocking_forever(self) -> None:
        """A daemon that never arrives must not be why drift goes undetected."""
        result = _run_bash(
            self._harness(_UNLISTENING_PORT, _SHORT_WAIT_SECONDS, str(_SHORT_POLL_SECONDS))
        )

        self.assertIn("returned=0", result.stdout)
        self.assertIn("was not listening", result.stderr)

    def test_a_zero_poll_interval_does_not_hang_the_wait_forever(self) -> None:
        """The counter would never advance, and the silence would be total.

        A detector that is never launched has no short exits, so the supervisor's
        ALERT never fires either: the container stays Ready with drift detection
        off and nothing in the log.
        """
        try:
            result = _run_bash(
                self._harness(_UNLISTENING_PORT, _SHORT_WAIT_SECONDS, "0"),
                timeout=_HANG_OBSERVATION_SECONDS,
            )
        except subprocess.TimeoutExpired:
            self.fail(
                "DRIFT_DAEMON_POLL_SECONDS=0 left the wait loop spinning; the counter "
                "never advances, so the detector is never launched"
            )

        self.assertIn("returned=0", result.stdout)
        self.assertIn("was not listening", result.stderr)

    def test_it_says_nothing_when_the_daemon_was_there(self) -> None:
        """The log line is the context for a later ALERT, not an event."""
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            result = _run_bash(
                self._harness(
                    listener.getsockname()[1], _SHORT_WAIT_SECONDS, str(_SHORT_POLL_SECONDS)
                )
            )

        self.assertEqual(result.stderr.strip(), "")

    def test_the_wait_happens_inside_the_supervisor_subshell(self) -> None:
        """In front of it, the script does not reach its `wait -n` for the deadline."""
        launcher = self.lift("start_drift_detector")
        call_at = launcher.find("wait_for_drift_daemon")
        subshell_at = launcher.find("\n  (\n")

        self.assertNotEqual(call_at, -1, "start_drift_detector no longer waits for the daemon")
        self.assertNotEqual(
            subshell_at, -1, "start_drift_detector no longer has a supervisor subshell"
        )
        self.assertGreater(
            call_at,
            subshell_at,
            "the daemon wait runs before the supervisor subshell is backgrounded, so the script "
            "does not reach its `wait -n` on the credential path until the deadline expires",
        )

    def test_the_wait_runs_before_every_launch_and_not_only_the_first(self) -> None:
        """Above the loop it covers the cold start and nothing after it."""
        launcher = self.lift("start_drift_detector")
        loop_at = launcher.find("while true; do")
        call_at = launcher.find("wait_for_drift_daemon")
        clock_at = launcher.find("started=$SECONDS")

        self.assertNotEqual(loop_at, -1, "start_drift_detector no longer has a supervisor loop")
        self.assertNotEqual(call_at, -1, "start_drift_detector no longer waits for the daemon")
        self.assertNotEqual(clock_at, -1, "the supervisor no longer times the runs it supervises")
        self.assertGreater(
            call_at,
            loop_at,
            "the daemon wait sits above the loop, so only the first launch waits; a relaunch "
            "while the platform-agent container is down exits on connection-refused and three "
            "of those print NO out-of-band changes are being detected with nothing wrong",
        )
        self.assertLess(
            call_at,
            clock_at,
            "the run clock starts before the wait, so waiting counts as running and a long wait "
            "followed by an immediate failure clears the short-exit count that raises the ALERT",
        )


class TheDetectorIsToldTheInstallsOwnRelease(_ScriptCase):
    """DRIFT_DETECTOR_OWN_RELEASE reaches the detector as --own-release.

    The operator names the Helm release there, and the detector sends that
    release's own writes to the digest. A variable that stops reaching argv
    turns the rule off with nothing in the log: every upgrade is carded again.
    """

    def _argv(self, **environment: str) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            argv_file = shlex.quote(str(pathlib.Path(tmp) / "argv"))
            script = "\n".join(
                [
                    "set -u",
                    "KV_DAEMON_URL=http://127.0.0.1:8699",
                    _interval_settings(DRIFT_RETRY_MIN_SECONDS=1, DRIFT_RETRY_MAX_SECONDS=1),
                    'drift_pid=""',
                    "drift_detector_enabled() { return 0; }",
                    "drift_detector_log_dropped() { return 1; }",
                    "wait_for_drift_daemon() { :; }",
                    # Written whole and then renamed, so the wait below never
                    # reads half an argv.
                    "function /usr/local/bin/drift-detector { "
                    f"printf '%s\\n' \"$@\" > {argv_file}.tmp; mv {argv_file}.tmp {argv_file}; }}",
                    self.lift("start_drift_detector"),
                    *(f"export {name}={shlex.quote(value)}" for name, value in environment.items()),
                    "start_drift_detector",
                    f"for _ in $(seq 200); do [ -e {argv_file} ] && break; sleep {_MARKER_POLL_SECONDS}; done",
                    'kill -KILL "$drift_pid"',
                    f"cat {argv_file}",
                ]
            )
            result = _run_bash(script)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.split()

    def _environment(self, **extra: str) -> dict[str, str]:
        return {
            "DRIFT_DETECTOR_PROJECT_ID": "example-project",
            "DRIFT_DETECTOR_CLUSTER_NAME": "prod-a",
            "DRIFT_DETECTOR_CLUSTER_LOCATION": "us-central1",
            "SESSION_KV_API_KEY": "token-value",
            **extra,
        }

    def test_the_release_is_passed_as_a_flag_and_only_when_set(self) -> None:
        argv = self._argv(**self._environment(DRIFT_DETECTOR_OWN_RELEASE="kubeagents-system/kube-agents"))
        self.assertIn("--own-release=kubeagents-system/kube-agents", argv)

        for environment in (self._environment(), self._environment(DRIFT_DETECTOR_OWN_RELEASE="")):
            argv = self._argv(**environment)
            self.assertIn("--in-cluster", argv, "the fake detector did not record its argv")
            self.assertFalse(
                [arg for arg in argv if arg.startswith("--own-release")],
                "not configured is spelled by omitting the flag, as it is for --gitops-managers",
            )


class ANoPullExitCountsAsAFailedStart(_ScriptCase):
    """#1936: exit 69 counts towards the ALERT however long the run was.

    The detector exits with DRIFT_EXIT_NO_PULL when no pull has succeeded within
    its first-pull deadline, which is minutes after start. The run-time rule alone
    reads any run that long as healthy and resets the count, so a subscription
    that does not exist, or a missing roles/pubsub.subscriber grant, could never
    raise the one ALERT this feature has.
    """

    def _stderr_after_runs(self, status: int) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            runs = shlex.quote(str(pathlib.Path(tmp) / "runs"))
            script = "\n".join(
                [
                    "set -u",
                    "KV_DAEMON_URL=http://127.0.0.1:8699",
                    _interval_settings(
                        DRIFT_RETRY_MIN_SECONDS=1,
                        DRIFT_RETRY_MAX_SECONDS=1,
                        DRIFT_HEALTHY_RUN_SECONDS=1,
                        DRIFT_SHORT_EXIT_ALERT_COUNT=3,
                    ),
                    lift_constant("DRIFT_EXIT_NO_PULL", self.text, _SCRIPT),
                    'drift_pid=""',
                    "drift_detector_enabled() { return 0; }",
                    "drift_detector_log_dropped() { return 1; }",
                    "wait_for_drift_daemon() { :; }",
                    # Every run outlasts DRIFT_HEALTHY_RUN_SECONDS, so only the
                    # status can make it count as a failed start.
                    f"function /usr/local/bin/drift-detector {{ echo run >> {runs}; sleep 1.2; return {status}; }}",
                    self.lift("start_drift_detector"),
                    "export DRIFT_DETECTOR_PROJECT_ID=example-project DRIFT_DETECTOR_CLUSTER_NAME=prod-a",
                    "export DRIFT_DETECTOR_CLUSTER_LOCATION=us-central1 SESSION_KV_API_KEY=token-value",
                    "start_drift_detector",
                    # The fourth launch means the third run's verdict is printed.
                    f"for _ in $(seq 400); do [ \"$(wc -l < {runs} 2>/dev/null || echo 0)\" -ge 4 ] && break; "
                    f"sleep {_MARKER_POLL_SECONDS}; done",
                    'kill -KILL "$drift_pid"',
                ]
            )
            result = _run_bash(script)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stderr

    def test_a_long_run_ending_in_the_no_pull_status_raises_the_alert(self) -> None:
        stderr = self._stderr_after_runs(69)
        self.assertIn("consecutive failed starts: 3", stderr)
        self.assertIn("ALERT drift-detector has failed to start", stderr)

    def test_a_long_run_ending_in_any_other_status_still_counts_as_healthy(self) -> None:
        """The control: without it the test above passes on a supervisor that
        counts every exit."""
        stderr = self._stderr_after_runs(1)
        self.assertIn("consecutive failed starts: 0", stderr)
        self.assertNotIn("ALERT", stderr)

    def test_the_script_and_the_binary_agree_on_the_status(self) -> None:
        main_go = (_REPO_ROOT / "k8s-operator" / "cmd" / "drift-detector" / "main.go").read_text()
        binary = re.search(r"^\s*exitNoPull\s*=\s*(\d+)\s*$", main_go, re.M)
        script = re.search(r"^readonly DRIFT_EXIT_NO_PULL=(\d+)$", self.text, re.M)
        self.assertIsNotNone(binary, "main.go no longer declares exitNoPull")
        self.assertIsNotNone(script, "start-services.sh no longer declares DRIFT_EXIT_NO_PULL")
        self.assertEqual(
            binary.group(1),
            script.group(1),
            "the detector's no-pull status and the supervisor's differ, so the exit is read as healthy",
        )


class EveryTunableIsCorrectedBeforeAnythingReadsIt(_ScriptCase):
    """The settings all arrive from the environment, unfiltered.

    `spec.deployment.env` reaches this container as written, so a hand-typed
    value is the realistic source of a bad one, and every way of getting one
    wrong ends the same way: a container that stays Ready with nothing in the
    log. Four shapes, each with its own route there.

    Zero survives every check the retry loops already make: `sleep 0` returns at
    once, `0 * 2` stays zero, and the cap comparison never lifts it, so a
    detector that exits quickly is re-exec'd as fast as the kernel allows -- in
    the same container as the API authenticator, for the life of the pod. A
    ceiling below its floor is the same loop by a longer route, the cap line
    dragging every backoff back down on the second failure. A non-numeric value
    makes `sleep` fail and, worse, is read as a variable name by the bare-word
    comparisons these feed, so under `set -u` it is a fatal "unbound variable" on
    the loop's first pass. And a leading zero passes for a number right up until
    the first `$(( ))` touches it, where bash reads it as octal.
    """

    def _clamped(self, **overrides: object) -> tuple[dict[str, str], str]:
        script = "\n".join(
            [
                "set -u",
                _interval_settings(**overrides),
                self.clamp_block(),
                *(f'echo "{name}=${{{name}}}"' for name in _CLAMPED_SETTINGS),
            ]
        )
        result = _run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.split()), result.stderr

    def test_a_zero_retry_floor_cannot_become_a_hot_loop(self) -> None:
        values, stderr = self._clamped(
            WATCHER_RETRY_MIN_SECONDS=0, DRIFT_RETRY_MIN_SECONDS=0
        )

        for name in ("WATCHER_RETRY_MIN_SECONDS", "DRIFT_RETRY_MIN_SECONDS"):
            with self.subTest(setting=name):
                self.assertNotEqual(
                    values[name],
                    "0",
                    f"{name}=0 reaches the supervisor's backoff, which then re-execs a "
                    "fast-failing process as fast as the kernel allows",
                )
                self.assertIn(name, stderr, f"{name} was clamped without saying so")

    def test_a_ceiling_below_its_floor_is_raised_to_it(self) -> None:
        """Otherwise the cap line drags every backoff back down to the ceiling."""
        floor = _GOOD_INTERVAL_SECONDS
        overrides: dict[str, object] = {}
        for ceiling, floor_name in _CEILING_FLOORS.items():
            overrides[floor_name] = floor
            overrides[ceiling] = 1
        values, stderr = self._clamped(**overrides)

        for ceiling, floor_name in _CEILING_FLOORS.items():
            with self.subTest(setting=ceiling):
                self.assertGreaterEqual(
                    int(values[ceiling]),
                    floor,
                    f"{ceiling} stayed below its minimum, so the cap pulls the backoff "
                    "down to it on the second failure and the retry never slows",
                )
                # The setting that was wrong is the ceiling; the one that set the
                # floor is a different variable, and an operator debugging the
                # message needs to be sent to both rather than to the default.
                self.assertRegex(stderr, rf"{ceiling}=.*minimum {floor_name}={floor}")

    def test_a_non_numeric_interval_never_reaches_sleep(self) -> None:
        """`sleep abc` fails, errexit ends the supervisor, and nothing says so."""
        for name in _CLAMPED_SETTINGS:
            with self.subTest(setting=name):
                values, stderr = self._clamped(**{name: "abc"})

                self.assertRegex(
                    values[name],
                    r"^[0-9]+$",
                    f"{name} would be passed to `sleep` as written",
                )
                self.assertIn(name, stderr, f"{name} was clamped without saying so")

    def test_a_leading_zero_is_normalised_rather_than_passed_through(self) -> None:
        """`08` is all digits and in range, and still kills the supervisor.

        Every arithmetic expansion downstream reads it as octal -- `08: value too
        great for base` -- which under errexit ends the subshell. A check that
        tested only the shape would let it through, so the clamp rewrites the
        value rather than merely accepting it.
        """
        for name in _CLAMPED_SETTINGS:
            with self.subTest(setting=name):
                overrides: dict[str, object] = {name: _LEADING_ZERO_VALUE}
                if name in _CEILING_FLOORS:
                    overrides[_CEILING_FLOORS[name]] = 1
                values, _ = self._clamped(**overrides)
                usable = _run_bash(f"set -e; echo $(( {values[name]} + 1 ))")

                self.assertEqual(
                    usable.returncode,
                    0,
                    f"{name}={values[name]} still fails bash arithmetic: "
                    f"{usable.stderr.strip()}",
                )
                self.assertEqual(int(values[name]), int(_LEADING_ZERO_VALUE))

    def test_usable_values_are_left_alone_and_say_nothing(self) -> None:
        """The clamp is a floor, not a policy: it must not rewrite a good value."""
        values, stderr = self._clamped()

        self.assertEqual(
            values,
            {name: str(_GOOD_INTERVAL_SECONDS) for name in _CLAMPED_SETTINGS},
        )
        self.assertEqual(stderr.strip(), "")


class TheDaemonAddressIsDeclaredOnceAndUsedByBoth(_ScriptCase):
    """Both launchers post to the same loopback daemon.

    The watcher's `--daemon-url` carried the literal for as long as the watcher
    was the only one there. It stopped being safe when the detector's wait began
    probing a named host and port: changing the port would then take two edits,
    and the second one is silent.
    """

    def test_the_url_is_composed_from_the_host_and_port(self) -> None:
        composed = _run_bash(
            "set -u\n"
            + lift_constant("KV_DAEMON_HOST", self.text, _SCRIPT)
            + lift_constant("KV_DAEMON_PORT", self.text, _SCRIPT)
            + lift_constant("KV_DAEMON_URL", self.text, _SCRIPT)
            + 'printf "%s|%s|%s" "${KV_DAEMON_HOST}" "${KV_DAEMON_PORT}" "${KV_DAEMON_URL}"'
        )
        host, port, url = composed.stdout.split("|")

        self.assertEqual(url, f"http://{host}:{port}")

    def test_neither_launcher_writes_the_address_out(self) -> None:
        for name in ("start_event_watcher", "start_drift_detector"):
            with self.subTest(launcher=name):
                launcher = self.lift(name)
                self.assertIn('--daemon-url="${KV_DAEMON_URL}"', launcher)
                self.assertNotRegex(
                    launcher,
                    r"--daemon-url=http",
                    f"{name} writes the daemon address out instead of using KV_DAEMON_URL, "
                    "so changing the port takes two edits and the second is silent",
                )

    def test_the_watcher_waits_for_the_agent_gateway(self) -> None:
        # Without the flag the watcher offers events while the gateway boots,
        # and the daemon accepts them with no triage turn behind them.
        url = _run_bash(
            "set -u\n"
            + lift_constant("AGENT_GATEWAY_URL", self.text, _SCRIPT)
            + 'printf "%s" "${AGENT_GATEWAY_URL}"'
        ).stdout
        self.assertEqual(url, "http://127.0.0.1:8642")
        self.assertIn('--gateway-url="${AGENT_GATEWAY_URL}"', self.lift("start_event_watcher"))


class NormalizeBooleanResolvesWhatTheWatcherIsHandedAsAFlag(_ScriptCase):
    """The boolean normaliser, exercised as bash rather than read as text.

    Its output is pasted straight into `--autopilot-scale-to-zero-hold=`, so an
    inverted arm does not fail anywhere visible: the watcher starts, parses the
    flag, and silently runs with the Autopilot scale-to-zero hold off, which is
    the behaviour the hold exists to prevent. A value Go's flag package cannot
    parse is the other direction -- an immediate non-zero exit on every start.
    """

    def _resolve(self, value: str, default: str = "true") -> subprocess.CompletedProcess:
        return _run_bash(
            f"""
            set -u
            {self.lift("normalize_boolean")}
            SETTING={shlex.quote(value)}
            normalize_boolean SETTING {shlex.quote(default)}
            printf "resolved=%s" "${{SETTING}}"
            """
        )

    def test_it_resolves_every_spelling_the_enabled_gate_accepts(self) -> None:
        for value, want in (
            ("true", "true"),
            ("TRUE", "true"),
            ("True", "true"),
            ("1", "true"),
            ("yes", "true"),
            ("on", "true"),
            ("false", "false"),
            ("FALSE", "false"),
            ("0", "false"),
            ("no", "false"),
            ("off", "false"),
        ):
            with self.subTest(value=value):
                result = self._resolve(value)
                self.assertIn(f"resolved={want}", result.stdout)
                self.assertNotIn("is not a recognised boolean", result.stderr)

    def test_it_never_inverts_a_spelling_go_itself_would_have_parsed(self) -> None:
        """`strconv.ParseBool`'s vocabulary, which the flag package uses.

        A spelling missing from the table does not fail closed -- it falls to
        the caller's fallback, so `F` with a `true` default reaches the watcher
        as `--autopilot-scale-to-zero-hold=true`. The operator asked for the
        hold off and got it on. Rejecting a spelling is survivable; rewriting
        one to its opposite is not.
        """
        for value, want in (
            ("t", "true"),
            ("T", "true"),
            ("TRUE", "true"),
            ("True", "true"),
            ("true", "true"),
            ("1", "true"),
            ("f", "false"),
            ("F", "false"),
            ("FALSE", "false"),
            ("False", "false"),
            ("false", "false"),
            ("0", "false"),
        ):
            with self.subTest(value=value):
                # Default deliberately opposite to `want`, so a value that
                # falls through to the fallback reads as the inversion.
                opposite = "false" if want == "true" else "true"
                result = self._resolve(value, default=opposite)
                self.assertIn(f"resolved={want}", result.stdout)
                self.assertNotIn("is not a recognised boolean", result.stderr)

    def test_an_unrecognised_value_lands_on_the_callers_default_and_says_so(self) -> None:
        """Loudly, because the alternative is a flag error on every start."""
        for value in ("bogus", "", "   ", "truthy", "0.0"):
            with self.subTest(value=value):
                result = self._resolve(value, default="true")
                self.assertIn("resolved=true", result.stdout)
                self.assertIn("is not a recognised boolean", result.stderr)
                self.assertIn("SETTING", result.stderr)

        # The fallback is the caller's, not a constant inside the helper.
        result = self._resolve("bogus", default="false")
        self.assertIn("resolved=false", result.stdout)

    def test_surrounding_whitespace_does_not_invert_the_answer(self) -> None:
        """A `case` pattern matches the whole word, so ` false` misses every arm.

        Landing on the fallback is the wrong answer for a value whose intent is
        not in doubt: `false ` from a quoted YAML scalar or a wrapper's printf
        would reach the watcher as `--autopilot-scale-to-zero-hold=true`, the
        opposite of what was set. The default is pinned opposite to the
        expectation in each case, so a value that falls through reads as the
        inversion rather than coincidentally matching -- which is what an
        earlier version of this test did, asserting `" true"` against a `true`
        default and passing while the bug was live.
        """
        for value, want in (
            (" false", "false"),
            ("false ", "false"),
            ("  false  ", "false"),
            ("\tfalse\n", "false"),
            (" true", "true"),
            ("true ", "true"),
            ("  F  ", "false"),
            (" off", "false"),
            (" on ", "true"),
        ):
            with self.subTest(value=repr(value)):
                opposite = "false" if want == "true" else "true"
                result = self._resolve(value, default=opposite)
                self.assertIn(f"resolved={want}", result.stdout)
                self.assertNotIn("is not a recognised boolean", result.stderr)

    def test_the_watcher_hold_is_normalised_and_defaulted_from_one_name(self) -> None:
        """Both the unset path and the unrecognised path answer `true`.

        Stated twice in the script they could drift into disagreeing, so the
        default is a named constant and this is what holds it that way.
        """
        default = lift_constant(
            "WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD_DEFAULT", self.text, _SCRIPT
        )
        self.assertIn("=true", default)

        self.assertRegex(
            self.text,
            r'WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD="\$\{WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD:-'
            r'\$\{WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD_DEFAULT\}\}"',
            f"{_SCRIPT} no longer defaults the hold from the named constant",
        )
        self.assertIn(
            "normalize_boolean WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD "
            '"${WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD_DEFAULT}"',
            self.text,
            f"{_SCRIPT} no longer normalises the hold against the named constant",
        )

        self.assertIn(
            '--autopilot-scale-to-zero-hold="${WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD}"',
            self.lift("start_event_watcher"),
            "the normalised value no longer reaches the watcher",
        )


# The eight tunables the script hands the watcher as duration or count flags,
# and which normaliser each goes through. The positive flag marks the ones that
# also refuse zero: validate() rejects a zero window, and the watcher replaces
# a zero hold or count with its default without a log line.
_WATCHER_DURATION_KNOBS = {
    "WATCHER_DEDUP_WINDOW": "--dedup-window",
    "WATCHER_FAILEDSCHEDULING_MIN_SPAN": "--failedscheduling-min-span",
    "WATCHER_SCALEUP_HOLD": "--scaleup-hold",
    "WATCHER_SETTLE": "--settle",
    "WATCHER_QUIET_AFTER": "--quiet-after",
}
_WATCHER_POSITIVE_KNOBS = (
    "WATCHER_DEDUP_WINDOW",
    "WATCHER_SCALEUP_HOLD",
    "WATCHER_BACKOFF_MIN_COUNT",
    "WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT",
    "WATCHER_FAILEDSCHEDULING_MIN_COUNT",
)
_WATCHER_COUNT_KNOBS = {
    "WATCHER_BACKOFF_MIN_COUNT": "--backoff-min-count",
    "WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT": "--imagepull-transient-min-count",
    "WATCHER_FAILEDSCHEDULING_MIN_COUNT": "--failedscheduling-min-count",
}
_FALLBACK_DURATION = "2m"
_FALLBACK_COUNT = "5"

# The most components WATCHER_DURATION_PATTERN admits, and a value far past it:
# 65,000 of `1s` is 128 KiB, the largest single string execve passes in the
# environment. Before the cap the loop rescanned the remainder on every pass and
# took minutes over it; refused by the pattern, it costs one failed match.
_DURATION_MAX_COMPONENTS = 16
_PATHOLOGICAL_COMPONENTS = 65000
_PATHOLOGICAL_SECONDS = 5.0


def _watcher_values_passed(watcher: str) -> set[str]:
    """Every WATCHER_* name read anywhere in the watcher's command line.

    The command runs from the binary's path to the `|| true` that ends it, and
    every WATCHER_* token inside it counts, however it is quoted, prefixed or
    nested: `"${ROOT:-/opt}/${WATCHER_X}"` and `"${A:-${WATCHER_X}}"` are found
    as surely as `"${WATCHER_X}"`. An array the command expands
    (`"${args[@]}"`) counts with every value assigned to it in the function. The
    lookbehind keeps EVENT_WATCHER_* out; the supervisor's own WATCHER_*
    settings sit outside the command.
    """
    command = re.search(r"/usr/local/bin/k8s-event-watcher\b(.*?)\|\| true", watcher, re.S)
    assert command, "the watcher's command line was not found"
    text = command.group(1)
    for array in re.findall(r'"\$\{(\w+)\[@\]\}"', text):
        assignments = re.findall(rf"(?m)^\s*{array}=\((.*)\)$", watcher)
        assert assignments, f"the array {array} the command expands is never assigned"
        text += "\n".join(assignments)
    return set(re.findall(r"(?<![A-Z0-9_])WATCHER_[A-Z0-9_]+", text))


class TheWatchersDurationAndCountFlagsCannotStopItStarting(_ScriptCase):
    """The duration and count normalisers, exercised as bash.

    Each value is pasted into a watcher flag, and one the flag package or
    validate() rejects is an exit on every start: the supervisor backs off,
    logs that no cluster events are being watched, and the container stays
    Ready. `120` for a span (a missing unit) and `08` for a count (a bad octal
    literal to Go) were both enough.
    """

    def _resolve(
        self, helper: str, value: str, *args: str, repeat: int = 1
    ) -> subprocess.CompletedProcess:
        """Run `helper` on `value` repeated `repeat` times, built inside bash.

        Built there rather than passed in because Linux caps one argument at
        128 KiB, which the pathological case would exceed inside `bash -c`.
        """
        patterns = "\n".join(
            lift_constant(name, self.text, _SCRIPT)
            for name in (
                "WATCHER_DURATION_PATTERN",
                "WATCHER_COUNT_PATTERN",
                "NS_PER_US",
                "NS_PER_MS",
                "NS_PER_S",
                "NS_PER_M",
                "NS_PER_H",
                "NS_MAX",
                "DECIMAL_BASE",
                "WATCHER_DURATION_MAX_HOURS",
            )
        )
        return _run_bash(
            f"""
            set -u
            {patterns}
            {self.lift("duration_nanoseconds")}
            {self.lift(helper)}
            SETTING=""
            for ((i = 0; i < {repeat}; i++)); do SETTING+={shlex.quote(value)}; done
            {helper} SETTING {" ".join(shlex.quote(a) for a in args)}
            printf "resolved=%s" "${{SETTING}}"
            """
        )

    def test_a_go_duration_passes_through_unchanged(self) -> None:
        # 1000000h is the ceiling itself (WATCHER_DURATION_MAX_HOURS).
        for value in (
            "2m", "90s", "1h30m", "1.5h", "500ms", "24h", "0", "0s",
            "604800s", "120000ms", "100000h", "1h1m1s1ms1us", "1000000h",
        ):
            with self.subTest(value=value):
                result = self._resolve("normalize_duration", value, _FALLBACK_DURATION)
                self.assertIn(f"resolved={value}", result.stdout)
                self.assertEqual("", result.stderr)

    def test_surrounding_whitespace_is_dropped_not_reported(self) -> None:
        result = self._resolve("normalize_duration", " 15m\n", _FALLBACK_DURATION)
        self.assertIn("resolved=15m", result.stdout)
        self.assertEqual("", result.stderr)

    def test_a_value_the_watcher_would_reject_lands_on_the_default_and_says_so(self) -> None:
        # 120: no unit. -5m: validate() refuses a negative. 00: ParseDuration
        # only special-cases a bare 0. The last four are past int64 nanoseconds:
        # one unit, a second component, and a fraction over the line; without
        # the range check each wraps negative and passes the ceiling.
        for value in (
            "120", "2", "-5m", "abc", "00", "2 m", "5min",
            "2562048h", "3000000h", "2562047h1h", "2562047h47m16.855s",
        ):
            with self.subTest(value=value):
                result = self._resolve("normalize_duration", value, _FALLBACK_DURATION)
                self.assertIn(f"resolved={_FALLBACK_DURATION}", result.stdout)
                self.assertIn("SETTING=", result.stderr)
                self.assertIn("is not a usable duration", result.stderr)

    def test_the_positive_form_refuses_every_spelling_of_zero(self) -> None:
        # 0.5ns has a non-zero digit, and Go truncates it to 0 all the same.
        for value in ("0", "0s", "0m0s", "0.0h", "0.5ns", "0.9ns0.0s"):
            with self.subTest(value=value):
                result = self._resolve("normalize_duration", value, "24h", "positive")
                self.assertIn("resolved=24h", result.stdout)
                self.assertIn("SETTING=", result.stderr)
                self.assertIn("above zero", result.stderr)
        for value in ("30m", "1ns", "1.5ns", "0.001us", "0.5s"):
            with self.subTest(value=value):
                result = self._resolve("normalize_duration", value, "24h", "positive")
                self.assertIn(f"resolved={value}", result.stdout)
                self.assertEqual("", result.stderr)

    def test_a_count_is_rewritten_as_decimal(self) -> None:
        for value, want in (("5", "5"), ("08", "8"), ("007", "7"), (" 3 ", "3"), ("0", "0")):
            with self.subTest(value=repr(value)):
                result = self._resolve("normalize_count", value, _FALLBACK_COUNT)
                self.assertIn(f"resolved={want}", result.stdout)
                self.assertEqual("", result.stderr)

    def test_the_positive_count_form_refuses_zero(self) -> None:
        for value in ("0", "00", " 0 "):
            with self.subTest(value=repr(value)):
                result = self._resolve("normalize_count", value, _FALLBACK_COUNT, "positive")
                self.assertIn(f"resolved={_FALLBACK_COUNT}", result.stdout)
                self.assertIn("SETTING=", result.stderr)
                self.assertIn("above zero", result.stderr)
        for value, want in (("1", "1"), ("08", "8"), ("10", "10")):
            with self.subTest(value=value):
                result = self._resolve("normalize_count", value, _FALLBACK_COUNT, "positive")
                self.assertIn(f"resolved={want}", result.stdout)
                self.assertEqual("", result.stderr)
        result = self._resolve("normalize_count", "abc", _FALLBACK_COUNT, "positive")
        self.assertIn(f"resolved={_FALLBACK_COUNT}", result.stdout)
        self.assertIn("is not a usable count", result.stderr)

    def test_a_count_the_watcher_would_reject_lands_on_the_default_and_says_so(self) -> None:
        # Nineteen digits can overflow the int64 the flag package parses into.
        for value in ("abc", "1.5", "3x", "1234567890123456789"):
            with self.subTest(value=value):
                result = self._resolve("normalize_count", value, _FALLBACK_COUNT)
                self.assertIn(f"resolved={_FALLBACK_COUNT}", result.stdout)
                self.assertIn("is not a usable count", result.stderr)

    def test_spellings_go_accepts_but_a_tunable_does_not_need_land_on_the_default(self) -> None:
        """Narrowed on purpose, and safe because it is a fallback, never a crash.

        The flag package reads `0x10` as sixteen and `+5m` as five minutes, and
        validate() lets a negative count through to the filter's default; none
        is a way anyone sets a debounce or a window, and passing one through
        would mean copying more of Go's grammar for no tunable's benefit.
        """
        for helper, value, fallback in (
            ("normalize_count", "0x10", _FALLBACK_COUNT),
            ("normalize_count", "-1", _FALLBACK_COUNT),
            ("normalize_count", "+3", _FALLBACK_COUNT),
            ("normalize_count", "1_000", _FALLBACK_COUNT),
            ("normalize_duration", "+5m", _FALLBACK_DURATION),
            ("normalize_duration", ".5h", _FALLBACK_DURATION),
            ("normalize_duration", "1.h", _FALLBACK_DURATION),
            ("normalize_duration", "0.0001s", _FALLBACK_DURATION),
            # Inside Go's range, past the ceiling the watcher's sums need.
            ("normalize_duration", "1000000h1ns", _FALLBACK_DURATION),
            ("normalize_duration", "2562047h", _FALLBACK_DURATION),
            ("normalize_duration", "3600000000000001us", _FALLBACK_DURATION),
            # Inside Go's range, but nineteen digits: the pattern's own cap,
            # which keeps the arithmetic inside bash's int64.
            ("normalize_duration", "9223372036854775807ns", _FALLBACK_DURATION),
        ):
            with self.subTest(value=value):
                result = self._resolve(helper, value, fallback)
                self.assertIn(f"resolved={fallback}", result.stdout)
                self.assertIn("is not a usable", result.stderr)

    def test_the_unnormalised_value_check_sees_every_spelling_of_a_flag(self) -> None:
        """The scan behind the last assertion below, on spellings it must not miss."""
        for line, want in (
            ('--new-flag="${CREDENTIAL_PROXY_WORKSPACE_ROOT:-/opt/data}/${WATCHER_NEW}"', "WATCHER_NEW"),
            ('--new-flag="${EVENT_WATCHER_NEW:-${WATCHER_NEW}}"', "WATCHER_NEW"),
            ('--new-flag="$(printf %s "${WATCHER_NEW}")"', "WATCHER_NEW"),
            ('--new-flag="${WATCHER_NEW:-2m}"', "WATCHER_NEW"),
            ("--new-flag=${WATCHER_NEW}", "WATCHER_NEW"),
            ("--new-flag=$WATCHER_NEW", "WATCHER_NEW"),
            ('--new-flag="${WATCHER_5XX_MIN_COUNT}"', "WATCHER_5XX_MIN_COUNT"),
            ('--new-flag "${WATCHER_NEW}"', "WATCHER_NEW"),
            ("--http2-window=${WATCHER_NEW}", "WATCHER_NEW"),
            ('--new-flag="p${WATCHER_NEW}"', "WATCHER_NEW"),
            ('--settle="${WATCHER_SETTLE}"', "WATCHER_SETTLE"),
        ):
            with self.subTest(line=line):
                command = f"/usr/local/bin/k8s-event-watcher \\\n  {line} || true"
                self.assertEqual({want}, _watcher_values_passed(command))

    def test_a_duration_is_bounded_in_components(self) -> None:
        many = "1s" * _DURATION_MAX_COMPONENTS
        result = self._resolve("normalize_duration", many, _FALLBACK_DURATION)
        self.assertIn(f"resolved={many}", result.stdout)
        result = self._resolve("normalize_duration", many + "1s", _FALLBACK_DURATION)
        self.assertIn(f"resolved={_FALLBACK_DURATION}", result.stdout)

        started = time.monotonic()
        result = self._resolve(
            "normalize_duration", "1s", _FALLBACK_DURATION, repeat=_PATHOLOGICAL_COMPONENTS
        )
        self.assertIn(f"resolved={_FALLBACK_DURATION}", result.stdout)
        self.assertLess(time.monotonic() - started, _PATHOLOGICAL_SECONDS)

    def test_every_watcher_flag_tunable_is_normalised_against_a_named_default(self) -> None:
        """Declared from a named default, normalised, and passed to the watcher.

        A tunable added to the flag list without the middle line is the bug this
        class exists for, so each of the three is checked per knob.
        """
        watcher = self.lift("start_event_watcher")
        for knobs, helper in (
            (_WATCHER_DURATION_KNOBS, "normalize_duration"),
            (_WATCHER_COUNT_KNOBS, "normalize_count"),
        ):
            for name, flag in knobs.items():
                with self.subTest(name=name):
                    lift_constant(f"{name}_DEFAULT", self.text, _SCRIPT)
                    self.assertIn(f'{name}="${{{name}:-${{{name}_DEFAULT}}}}"', self.text)
                    suffix = " positive" if name in _WATCHER_POSITIVE_KNOBS else ""
                    self.assertRegex(
                        self.text,
                        rf'(?m)^{helper} {name} "\$\{{{name}_DEFAULT\}}"{suffix}$',
                    )
                    self.assertIn(f'{flag}="${{{name}}}"', watcher)

        # And no WATCHER_* value reaches a duration or count flag unnormalised.
        passed = _watcher_values_passed(watcher)
        covered = set(_WATCHER_DURATION_KNOBS) | set(_WATCHER_COUNT_KNOBS)
        self.assertEqual(
            set(),
            passed
            - covered
            - {
                "WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD",
                "WATCHER_ALERT_EXCLUDE",
                "WATCHER_ALERT_EXCLUDE_FILE",
                "WATCHER_CCC_WATCH_CONFIG_FILE",
                "WATCHER_HOLD_FILE",
            },
            "a WATCHER_* value reaches the watcher without a normaliser",
        )

    def test_the_alert_exclude_list_reaches_the_watcher_as_it_is(self) -> None:
        """A JSON list, so the watcher parses it, and fails open on a bad one.

        Quoted whole: the list carries spaces and double quotes.
        """
        self.assertIn('WATCHER_ALERT_EXCLUDE="${WATCHER_ALERT_EXCLUDE:-}"', self.text)
        self.assertIn(
            '--alert-exclude="${WATCHER_ALERT_EXCLUDE}"',
            self.lift("start_event_watcher"),
        )

    def test_the_rules_file_replaces_the_list_when_it_is_named(self) -> None:
        """The operator's mounted file, read again by the watcher, wins.

        Only one flag is passed: the watcher refuses both. An older operator
        names no file, so the list is passed as before.
        """
        self.assertIn('WATCHER_ALERT_EXCLUDE_FILE="${WATCHER_ALERT_EXCLUDE_FILE:-}"', self.text)
        watcher = self.lift("start_event_watcher")
        block = re.search(r"(?ms)^  alert_exclude_arg=.*?^  fi$", watcher)
        self.assertIsNotNone(block, "the alert-exclude argument block was not found")
        self.assertIn('"${alert_exclude_arg[@]}" || true', watcher)
        rules = '[{"namespace": "payments"}]'
        for file, want in (
            ("", f"--alert-exclude={rules}"),
            (
                "/etc/kube-agents/event-watcher/rules.json",
                "--alert-exclude-file=/etc/kube-agents/event-watcher/rules.json",
            ),
        ):
            with self.subTest(file=file):
                result = _run_bash(
                    f"""
                    set -u
                    WATCHER_ALERT_EXCLUDE={shlex.quote(rules)}
                    WATCHER_ALERT_EXCLUDE_FILE={shlex.quote(file)}
                    {block.group(0)}
                    printf "%s\\n" "${{alert_exclude_arg[@]}}"
                    """
                )
                self.assertEqual(want + "\n", result.stdout)

    def test_the_ccc_watch_config_and_hold_files_reach_the_watcher(self) -> None:
        """Both mounted ConfigMap paths are forwarded to the watcher as-is."""
        self.assertIn(
            'WATCHER_CCC_WATCH_CONFIG_FILE="${WATCHER_CCC_WATCH_CONFIG_FILE:-}"',
            self.text,
        )
        self.assertIn('WATCHER_HOLD_FILE="${WATCHER_HOLD_FILE:-}"', self.text)
        watcher = self.lift("start_event_watcher")
        self.assertIn(
            '--ccc-watch-config-file="${WATCHER_CCC_WATCH_CONFIG_FILE:-}"',
            watcher,
        )
        self.assertIn('--hold-file="${WATCHER_HOLD_FILE:-}"', watcher)


if __name__ == "__main__":
    unittest.main()
