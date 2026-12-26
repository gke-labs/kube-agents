"""The eval streams each AgentProfile worker pod's log while the pod runs.

A Job's pod is deleted as soon as its task settles (endJob in
a2a/dispatch/job.go), so the exit dump never sees it (#8622). hack/ci-env.sh's
_profile_log_follow_loop, started with the eval's pod and event watches, lists
the profiles namespace every few seconds and starts one `kubectl logs -f` per
worker pod past Pending, bounded in streams at once, pods followed and bytes
read; _stop_agent_pod_watch keeps each stream's tail. These tests run the real
loop, lifted from ci-env.sh with its constants (some shrunk), under bash with a
`kubectl` stub whose pod listing comes from a file the test rewrites.
"""

import os
import pathlib
import re
import signal
import stat
import subprocess
import tempfile
import textwrap
import time
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_ENV = _REPO_ROOT / "hack" / "ci-env.sh"
_NS = "test-ns-profiles"
_DEADLINE_S = 15

# Lists from $STUB_LISTING (name, profile, phase per line); a `logs -f` prints
# its pod and then blocks like a live stream for $STUB_STREAM_SECONDS, its pid
# in $STUB_STREAM_PIDS. Every call is logged.
_KUBECTL_STUB = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    echo "$*" >> "${STUB_CALLS}"
    case " $* " in
      *" get pods "*) cat "${STUB_LISTING}" 2>/dev/null ;;
      *" logs -f "*)
        echo "$$" >> "${STUB_STREAM_PIDS}"
        args="$*"; pod="${args#*logs -f pod/}"; pod="${pod%% *}"
        echo "STREAM ${pod}"
        case " ${STUB_FAST_PODS:-} " in *" ${pod} "*) exit 0 ;; esac
        if [ -n "${STUB_GONE_DIR:-}" ]; then
          if [ -e "${STUB_GONE_DIR}/${pod}" ]; then
            echo "Error from server (NotFound): pods \"${pod}\" not found"
          else
            : > "${STUB_GONE_DIR}/${pod}"
            echo "INFO terminal published ${pod}"
          fi
          exit 0
        fi
        [ "${STUB_STREAM_BYTES:-0}" -eq 0 ] || head -c "${STUB_STREAM_BYTES}" /dev/zero | tr '\\0' 'x'
        exec sleep "${STUB_STREAM_SECONDS:-60}"
        ;;
    esac
    exit 0
    """
)


def _lifted(**overrides: str) -> str:
    src = _CI_ENV.read_text(encoding="utf-8")
    consts = re.findall(r"^readonly (?:A2A_DIAG_PROFILE[A-Z_]*|AGENT_DIAG_LOG_MAX_BYTES)=.*$", src, re.M)
    out = []
    for c in consts:
        name = c.split("=", 1)[0].split()[1]
        out.append(f"readonly {name}={overrides[name]}" if name in overrides else c)
    bodies = []
    for fn in ("_profile_log_follow_loop",):
        m = re.search(rf"^{fn}\(\) \{{\n.*?^\}}\n", src, re.M | re.S)
        assert m, fn
        bodies.append(m.group(0))
    return "\n".join(out) + "\n" + "\n".join(bodies)


def _alive(pid: int) -> bool:
    """Running, not a zombie: the loop's parent here is an exec'd sleep that never reaps."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False


def _group_alive(pgid: int) -> list[int]:
    """The running (not zombie) processes in process group `pgid`."""
    alive = []
    for stat_file in pathlib.Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat_file.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError, IndexError):
            continue
        if fields[0] != "Z" and int(fields[2]) == pgid:
            alive.append(int(stat_file.parent.name))
    return alive


class ProfileLogFollowTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        kubectl = bin_dir / "kubectl"
        kubectl.write_text(_KUBECTL_STUB)
        kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
        self.listing = self.root / "listing.txt"
        self.listing.write_text("")
        self.calls = self.root / "calls.log"
        self.calls.touch()
        self.streams = self.root / "streams.pids"
        self.streams.touch()
        self.dir = self.root / "follow"
        self.dir.mkdir()
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB_CALLS": str(self.calls),
            "STUB_LISTING": str(self.listing),
            "STUB_STREAM_PIDS": str(self.streams),
        }

    def start(self, ctx: str = "ctx-1", **overrides: str) -> subprocess.Popen:
        overrides.setdefault("A2A_DIAG_PROFILE_FOLLOW_POLL_SECONDS", "0.2")
        script = (
            f"set -euo pipefail\n{_lifted(**overrides)}\n"
            f"_profile_log_follow_loop $$ {self.dir} {_NS} '{ctx}' 30s &\n"
            # Written aside and renamed: the test reads the file as soon as
            # it exists, and a plain `>` creates it empty before the write.
            f'echo "$!" > {self.root}/loop.pid.tmp\nmv {self.root}/loop.pid.tmp {self.root}/loop.pid\nexec sleep 60\n'
        )
        self.loop_pid = None
        # Its own process group: the loop and every stream it starts are in
        # it, so teardown can kill them all, including a stream that has not
        # recorded its pid yet, and wait for them before the tempdir goes.
        proc = subprocess.Popen(
            ["bash", "-c", script], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True
        )
        self.addCleanup(self.stop_all, proc)
        self.wait_for(lambda: (self.root / "loop.pid").exists(), "the loop's pid")
        self.loop_pid = int((self.root / "loop.pid").read_text())
        return proc

    def stop_all(self, proc: subprocess.Popen) -> None:
        # The whole group, then a wait until none of it runs: a stream still
        # writing its log when the tempdir is removed fails the cleanup with
        # "Directory not empty".
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=_DEADLINE_S)
        deadline = time.monotonic() + _DEADLINE_S
        while _group_alive(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.05)

    def stream_pids(self) -> list[int]:
        return [int(p) for p in self.streams.read_text().split()]

    def wait_for(self, cond, what: str) -> None:
        deadline = time.monotonic() + _DEADLINE_S
        last: Exception | None = None
        while time.monotonic() < deadline:
            # The loop writes its files on its own schedule: one not created
            # yet, or a pid caught mid-write, is "not yet", not a failure.
            try:
                if cond():
                    return
            except (FileNotFoundError, ValueError) as e:
                last = e
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}" + (f" (last error: {last!r})" if last else ""))

    def stream_calls(self) -> list[str]:
        return [c for c in self.calls.read_text().splitlines() if " logs -f " in f" {c} "]

    def test_a_running_or_finished_pod_is_streamed_once_and_a_pending_one_waits(self) -> None:
        self.listing.write_text("parent-job-x\tfleet-audit\tRunning\nchild-job-y\tcluster\tSucceeded\nnew-job-z\tcluster\tPending\n")
        self.start()
        self.wait_for(lambda: len(self.stream_calls()) == 2, "two streams")
        polls = lambda: sum(" get pods " in f" {c} " for c in self.calls.read_text().splitlines())  # noqa: E731
        seen = polls()
        self.wait_for(lambda: polls() >= seen + 3, "three more polls")
        streamed = self.stream_calls()
        self.assertEqual(len(streamed), 2, streamed)
        self.assertEqual((self.dir / "profile-watch-fleet-audit-parent-job-x.log").read_text(), "STREAM parent-job-x\n")
        self.assertFalse((self.dir / "profile-watch-cluster-new-job-z.log").exists())
        # The pod leaves Pending: the next poll starts its stream.
        self.listing.write_text("new-job-z\tcluster\tRunning\n")
        self.wait_for(lambda: (self.dir / "profile-watch-cluster-new-job-z.log").exists(), "the started pod's stream")
        self.assertIn("parent-job-x\tfleet-audit", (self.dir / "followed.txt").read_text())

    def test_the_streams_carry_no_request_timeout_and_the_listing_does(self) -> None:
        self.listing.write_text("parent-job-x\tfleet-audit\tRunning\n")
        self.start()
        self.wait_for(lambda: self.stream_calls(), "a stream")
        stream = self.stream_calls()[0]
        self.assertNotIn("--request-timeout", stream)
        for flag in ("--context ctx-1", f"-n {_NS}", "--all-containers", "--prefix", "--ignore-errors", "--limit-bytes="):
            self.assertIn(flag, stream)
        listing = next(c for c in self.calls.read_text().splitlines() if " get pods " in f" {c} ")
        self.assertIn("--request-timeout=30s", listing)
        self.assertIn("--context ctx-1", listing)
        self.assertIn("-l kubeagents.x-k8s.io/agentprofile", listing)

    def test_no_context_means_no_context_flag(self) -> None:
        self.listing.write_text("parent-job-x\tfleet-audit\tRunning\n")
        self.start(ctx="")
        self.wait_for(lambda: self.stream_calls(), "a stream")
        self.assertFalse(any("--context" in c for c in self.calls.read_text().splitlines()))

    def test_the_live_streams_are_capped_and_a_new_pod_waits_for_a_free_one(self) -> None:
        self.listing.write_text("".join(f"job-{i}\tcluster\tRunning\n" for i in range(5)))
        self.start(A2A_DIAG_PROFILE_FOLLOW_MAX_LIVE="2")
        self.wait_for(lambda: len(self.stream_calls()) >= 2, "two streams")
        time.sleep(1.0)
        self.assertEqual(len(self.stream_calls()), 2)
        os.kill(self.stream_pids()[0], 9)
        self.wait_for(lambda: len(self.stream_calls()) == 3, "a third stream once one ended")

    def test_the_pods_followed_are_capped_and_the_cap_is_on_record(self) -> None:
        self.env["STUB_STREAM_SECONDS"] = "0"
        self.env["STUB_STREAM_BYTES"] = "2048"  # a stream that ran: no retry
        self.listing.write_text("".join(f"job-{i}\tcluster\tSucceeded\n" for i in range(5)))
        self.start(A2A_DIAG_PROFILE_FOLLOW_MAX_FOLLOWED="3")
        self.wait_for(lambda: "truncated" in (self.dir / "followed.txt").read_text(), "the cap's note")
        time.sleep(0.6)
        self.assertEqual(len(self.stream_calls()), 3)
        self.assertEqual((self.dir / "followed.txt").read_text().count("truncated"), 1)

    def test_term_ends_the_loop_and_every_stream(self) -> None:
        self.listing.write_text("job-a\tcluster\tRunning\njob-b\tcluster\tRunning\n")
        self.start()
        self.wait_for(lambda: len(self.stream_pids()) == 2, "two streams")
        os.kill(self.loop_pid, 15)
        self.wait_for(lambda: not any(_alive(p) for p in [self.loop_pid, *self.stream_pids()]), "loop and streams gone")

    def test_a_dead_parent_ends_the_loop_and_every_stream(self) -> None:
        self.listing.write_text("job-a\tcluster\tRunning\n")
        proc = self.start()
        self.wait_for(lambda: len(self.stream_pids()) == 1, "a stream")
        proc.kill()
        proc.wait(timeout=_DEADLINE_S)
        self.wait_for(lambda: not any(_alive(p) for p in [self.loop_pid, *self.stream_pids()]), "loop and streams gone")

    def test_a_stream_that_ended_at_once_is_retried_a_bounded_number_of_times(self) -> None:
        # A blip, or a container not serving logs yet: the stream prints an
        # error line and ends. It is started again, up to TRIES starts in all.
        self.env["STUB_STREAM_SECONDS"] = "0"
        self.listing.write_text("job-a\tcluster\tRunning\n")
        self.start(A2A_DIAG_PROFILE_FOLLOW_TRIES="3")
        self.wait_for(lambda: len(self.stream_calls()) >= 3, "three starts")
        time.sleep(1.0)
        self.assertEqual(len(self.stream_calls()), 3)
        self.assertEqual((self.dir / "followed.txt").read_text(), "job-a\tcluster\n")

    def test_a_retry_the_live_cap_holds_back_keeps_its_tries(self) -> None:
        # job-b's stream fails at once; job-a holds the only live slot for
        # many polls. Once it frees, job-b still gets its retries.
        self.env["STUB_FAST_PODS"] = "job-b"  # ends at once, with one line
        self.env["STUB_STREAM_BYTES"] = "2048"  # job-a's stream ran: never retried
        self.listing.write_text("job-b\tcluster\tRunning\n")
        self.start(A2A_DIAG_PROFILE_FOLLOW_MAX_LIVE="1", A2A_DIAG_PROFILE_FOLLOW_TRIES="3")
        b_starts = lambda: sum("pod/job-b " in f"{c} " for c in self.stream_calls())  # noqa: E731
        self.wait_for(lambda: b_starts() >= 1, "job-b's first stream")
        self.listing.write_text("job-a\tcluster\tRunning\n")
        self.wait_for(lambda: any("pod/job-a " in f"{c} " for c in self.stream_calls()), "job-a's stream")
        before = b_starts()
        self.listing.write_text("job-a\tcluster\tRunning\njob-b\tcluster\tRunning\n")
        time.sleep(1.5)  # several polls at the cap
        self.assertEqual(b_starts(), before)
        # job-a's task ends: its stream ends and its pod is deleted.
        self.listing.write_text("job-b\tcluster\tRunning\n")
        os.kill(self.stream_pids()[-1], 9)
        self.wait_for(lambda: b_starts() == 3, "job-b's remaining retries once the slot freed")

    def test_a_retry_that_finds_the_pod_gone_keeps_the_first_streams_log(self) -> None:
        # A short Job: its whole log is one line, under the retry threshold,
        # and its pod is still listed (terminating) after the Job is deleted.
        # The retries answer NotFound; the real line must survive them.
        gone = self.root / "gone"
        gone.mkdir()
        self.env["STUB_GONE_DIR"] = str(gone)
        self.listing.write_text("job-a\tcluster\tSucceeded\n")
        self.start(A2A_DIAG_PROFILE_FOLLOW_TRIES="3")
        self.wait_for(lambda: len(self.stream_calls()) >= 3, "three starts")
        log = (self.dir / "profile-watch-cluster-job-a.log").read_text()
        self.assertIn("INFO terminal published job-a", log)
        self.assertIn("NotFound", log)
        self.assertIn("--- retry 2 of 3", log)

    def test_a_stream_that_wrote_its_log_is_not_retried(self) -> None:
        self.env["STUB_STREAM_SECONDS"] = "0"
        self.env["STUB_STREAM_BYTES"] = "2048"
        self.listing.write_text("job-a\tcluster\tSucceeded\n")
        self.start()
        self.wait_for(lambda: self.stream_calls(), "a stream")
        time.sleep(1.0)
        self.assertEqual(len(self.stream_calls()), 1)

    def test_a_name_with_a_path_separator_stays_in_its_directory(self) -> None:
        self.listing.write_text("../evil\tcl/uster\tRunning\n")
        self.start()
        self.wait_for(lambda: self.stream_calls(), "a stream")
        self.assertTrue((self.dir / "profile-watch-cl_uster-.._evil.log").exists())
        self.assertFalse((self.root / "evil.log").exists())


class StopKeepsTheTailsTest(unittest.TestCase):
    def test_the_snapshot_keeps_each_streams_tail_and_the_list(self) -> None:
        src = _CI_ENV.read_text(encoding="utf-8")
        stop = re.search(r"^_stop_agent_pod_watch\(\) \{\n.*?^\}\n", src, re.M | re.S).group(0)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            watch, art = root / "watch", root / "art"
            (watch / "profile-logs").mkdir(parents=True)
            art.mkdir()
            (watch / "profile-logs" / "profile-watch-cluster-job-a.log").write_text("a" * 50 + "END")
            (watch / "profile-logs" / "followed.txt").write_text("job-a\tcluster\n")
            script = (
                "set -euo pipefail\nreadonly AGENT_DIAG_LOG_MAX_BYTES=100\nreadonly A2A_DIAG_PROFILE_FOLLOW_KEEP_BYTES=10\n"
                "readonly A2A_DIAG_PROFILE_FOLLOW_STREAM_BYTES=1000\n"
                f"{stop}\nAGENT_DIAG_WATCH_PIDS=999999999\nAGENT_DIAG_WATCH_DIR={watch}\n"
                f"_stop_agent_pod_watch {art}\necho rc=$?\n"
            )
            done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, check=False)
            self.assertIn("rc=0", done.stdout, done.stderr)
            self.assertEqual((art / "profile-watch-cluster-job-a.log").read_text(), "a" * 7 + "END")
            self.assertEqual((art / "profile-watch-pods.txt").read_text(), "job-a\tcluster\n")

    def test_a_stream_at_its_cap_is_marked_as_cut(self) -> None:
        src = _CI_ENV.read_text(encoding="utf-8")
        stop = re.search(r"^_stop_agent_pod_watch\(\) \{\n.*?^\}\n", src, re.M | re.S).group(0)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            watch, art = root / "watch", root / "art"
            (watch / "profile-logs").mkdir(parents=True)
            art.mkdir()
            (watch / "profile-logs" / "profile-watch-cluster-big.log").write_text("b" * 64)
            (watch / "profile-logs" / "profile-watch-cluster-small.log").write_text("s" * 10)
            (watch / "profile-logs" / "followed.txt").write_text("big\tcluster\nsmall\tcluster\n")
            script = (
                "set -euo pipefail\nreadonly AGENT_DIAG_LOG_MAX_BYTES=100\nreadonly A2A_DIAG_PROFILE_FOLLOW_KEEP_BYTES=10\n"
                "readonly A2A_DIAG_PROFILE_FOLLOW_STREAM_BYTES=64\n"
                f"{stop}\nAGENT_DIAG_WATCH_PIDS=999999999\nAGENT_DIAG_WATCH_DIR={watch}\n"
                f"_stop_agent_pod_watch {art}\necho rc=$?\n"
            )
            done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, check=False)
            self.assertIn("rc=0", done.stdout, done.stderr)
            listing = (art / "profile-watch-pods.txt").read_text()
            self.assertIn("cut: profile-watch-cluster-big.log", listing)
            self.assertNotIn("cut: profile-watch-cluster-small.log", listing)


if __name__ == "__main__":
    unittest.main()
