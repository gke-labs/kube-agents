"""Seam: the Go event-watcher injector ↔ the Python session KV server.

The two halves of the alert hand-off have only ever been tested against
same-language fakes of each other — Go's `injector_test.go` against an
httptest stub, Python's `test_session_kv_server.py` against a TestClient. The
existing drift scar (`kind_of_object` OR `kindOfObject` accepted server-side)
is what that gap looks like once it has already bitten. This test compiles and
runs the real Go client (`injector_integration_test.go`, env-gated in the
watcher package) against the real server over a real socket.

Skips when no Go toolchain is available, which makes a laptop without `go`
report OK on four tests it never ran -- install one before you believe a green
run here. CI's `test-shard` jobs set Go up for exactly that reason, since this
tier gates from inside the `PYTHON_TEST_DIRS` sweep those jobs run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from _seams import API_KEY, KVServer, LOOPBACK_HOST, REPO_ROOT, http_json


SYSTEM_GO_PATH = "/usr/local/go/bin/go"
# `go env GOCACHE` is a local read of the toolchain's own configuration; it
# neither builds nor reaches the network, so anything approaching this bound
# means the toolchain is wedged rather than slow.
GO_ENV_PROBE_TIMEOUT_SECONDS = 30
FALLBACK_GOCACHE_DIRNAME = "gocache"
# What `go env GOCACHE` prints instead of a path when the build cache is
# switched off -- which is what an unset HOME produces, since Go has nowhere to
# put a default cache. It is a sentinel, not a directory.
GOCACHE_DISABLED = "off"
OPERATOR_MODULE_DIR = REPO_ROOT / "k8s-operator"
WATCHER_PACKAGE_SUBDIR = "cmd/k8s-event-watcher"
WATCHER_PACKAGE = f"./{WATCHER_PACKAGE_SUBDIR}/"
WATCHER_PACKAGE_DIR = OPERATOR_MODULE_DIR / WATCHER_PACKAGE_SUBDIR
WATCHER_TEST_BINARY_NAME = "k8s-event-watcher.test"
# Matches the previous per-`go test` subprocess timeout for both the one-time
# compile in `setUpClass` and each invocation of the compiled test binary.
GO_TEST_TIMEOUT_SECONDS = 300
GO_TEST_COMPILE_ARGS = ("test", "-c", "-o")
GO_TEST_COMPILE_LABEL = f"-c {WATCHER_PACKAGE}"
GO_TEST_RUN_FLAG = "-test.run"
# Compiled test binaries never cache results; `-test.count=1` keeps the run
# count explicit and `-test.v` emits per-test RUN/PASS lines as they run
# (Go already prints failure details without `-test.v`).
GO_TEST_BINARY_FLAGS = ("-test.count=1", "-test.v")
# Python's HTTPServer.serve_forever defaults to a 0.5s poll interval, stalling
# shutdown() for up to half a second after a request completes.
SERVER_POLL_INTERVAL = 0.01
ENV_SESSION_KV_URL = "SESSION_KV_INTEGRATION_URL"
ENV_SESSION_KV_BEARER_VAR = "SESSION_KV_INTEGRATION_TOKEN"
ENV_GOCACHE = "GOCACHE"


def _go_binary():
    found = shutil.which("go")
    if found:
        return found
    # PATH plus the one conventional system location. Never a /tmp path: a
    # world-writable directory is an execution hazard on shared hosts.
    return SYSTEM_GO_PATH if Path(SYSTEM_GO_PATH).exists() else None


GO = _go_binary()


def _go_cache_dir(fallback_parent):
    """The toolchain's own build cache when it is usable, a temp dir when not.

    `go test` below compiles the whole operator dependency tree -- controller-runtime
    and client-go -- and whether that is free or expensive is decided entirely by
    which cache it writes into. Measured on this package: 88s into an empty cache,
    3.3s into a warm one. That is not a tuning detail, it is the runtime of this
    file, and through it roughly 40% of `make test-python`.

    So the default is what we want, because in both places that matter it is already
    warm: CI's `test` and `coverage` jobs run actions/setup-go, which restores ~413 MB
    into ~/.cache/go-build before this runs, and a developer's machine has whatever
    they last built. This used to point unconditionally at a fresh temp directory,
    which threw that away and paid the cold compile every run.

    The fallback stays for the case that motivated it -- a HOME that is missing or
    read-only, where the default path cannot be created and `go` would fail rather
    than run slowly. Probing beats assuming: the cheap `go env` read below is what
    tells the two apart, and it is why this is a function and not a constant.

    The probe's answer is not always a path. With HOME unset, `go env GOCACHE`
    prints "off" and exits 0, and taking that at its word both writes a stray
    `off/` directory into whatever the cwd happens to be and hands `go test` a
    disabled cache, which it refuses outright ("build cache is disabled by
    GOCACHE=off, but required as of Go 1.12"). So the sentinel and anything else
    that is not an absolute path go to the fallback.
    """
    try:
        probe = subprocess.run(
            [GO, "env", "GOCACHE"],
            capture_output=True,
            text=True,
            timeout=GO_ENV_PROBE_TIMEOUT_SECONDS,
        )
        default = probe.stdout.strip()
        if probe.returncode == 0 and default != GOCACHE_DISABLED and os.path.isabs(default):
            # mkdir first: a configured-but-absent cache directory is the normal
            # state of a fresh checkout, and `go` creates it on demand, so its
            # not existing yet says nothing about whether it is usable.
            Path(default).mkdir(parents=True, exist_ok=True)
            if os.access(default, os.W_OK):
                return default
    except (OSError, subprocess.SubprocessError):
        # Any failure here means we could not establish that the default is
        # usable, which is exactly the case the fallback exists for.
        pass
    return str(Path(fallback_parent) / FALLBACK_GOCACHE_DIRNAME)


def _go_test_output(test_filter: str, completed: subprocess.CompletedProcess) -> str:
    """The assertion message for a `go test` run: exit code, stdout, stderr.

    Both streams, always. A failed compile (such as a module download that
    failed before the package could load) or a binary run that stopped before
    the Go test ran puts its cause on stderr; a message without stderr shows
    the job log the verdict and not the error.
    """
    return (
        f"go test {test_filter} exited {completed.returncode}\n"
        f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
    )


@unittest.skipUnless(GO, "no Go toolchain on PATH")
class InjectorKVSeamTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        try:
            cls.tmp_path = Path(cls.tmp.name)
            # Resolved once per class rather than per call: the probe is cheap but
            # not free, and every test in this class wants the same answer.
            cls.gocache = _go_cache_dir(cls.tmp_path)
            cls.test_binary = cls.tmp_path / WATCHER_TEST_BINARY_NAME
            # Compile once per class instead of re-loading the package graph and
            # re-linking in every test. Inherit os.environ (including any caller
            # GOFLAGS such as -race) with GOCACHE pointed at the writable cache.
            env = dict(os.environ)
            env[ENV_GOCACHE] = cls.gocache
            build = subprocess.run(
                [GO, *GO_TEST_COMPILE_ARGS, str(cls.test_binary), WATCHER_PACKAGE],
                cwd=str(OPERATOR_MODULE_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=GO_TEST_TIMEOUT_SECONDS,
            )
            if build.returncode != 0 or not cls.test_binary.is_file():
                raise AssertionError(_go_test_output(GO_TEST_COMPILE_LABEL, build))
        except BaseException:
            # unittest does not call tearDownClass when setUpClass raises.
            cls.tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _invoke_go(self, kv_url, test_filter, extra_env=None):
        env = dict(os.environ)
        env.update(
            {
                ENV_SESSION_KV_URL: kv_url,
                ENV_SESSION_KV_BEARER_VAR: API_KEY,
                # Kept writable for parity with the class compile in setUpClass
                # -- see _go_cache_dir.
                ENV_GOCACHE: self.gocache,
            }
        )
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(self.test_binary), GO_TEST_RUN_FLAG, test_filter, *GO_TEST_BINARY_FLAGS],
            # `go test` executes a package's compiled test binary with cwd set
            # to the package directory rather than the module root.
            cwd=str(WATCHER_PACKAGE_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=GO_TEST_TIMEOUT_SECONDS,
        )

    def _run_go(self, kv, test_filter, extra_env=None):
        completed = self._invoke_go(kv.url, test_filter, extra_env=extra_env)
        self.assertEqual(0, completed.returncode, _go_test_output(test_filter, completed))
        return completed.stdout

    def test_the_real_client_creates_a_session_and_injects_through_the_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            kv = KVServer(Path(tmp), env={"PLATFORM_API_URL": "http://127.0.0.1:1"})
            try:
                self._run_go(kv, "TestLiveKVCreateAndInject")
                # The payload crossed the double-JSON envelope: the server
                # derived Critical severity from reason=CrashLoopBackOff, so
                # the quota row for Critical exists and counts one send.
                status, quota = http_json(f"{kv.url}/v1/alert-quota")
                self.assertEqual(200, status)
                flattened = str(quota)
                self.assertIn("Critical", flattened)
            finally:
                kv.stop()

    def test_a_spent_quota_reads_back_as_suppressed_on_the_go_side(self):
        with tempfile.TemporaryDirectory() as tmp:
            kv = KVServer(
                Path(tmp),
                env={
                    "PLATFORM_API_URL": "http://127.0.0.1:1",
                    "ALERT_DAILY_LIMIT_CRITICAL": "1",
                    # The two injects name one workload, which the daemon folds
                    # by default before the quota is asked; this test is about
                    # the quota's answer, so folding is off.
                    "INCIDENT_WORKLOAD_DEDUP_SECONDS": "0",
                },
            )
            try:
                self._run_go(
                    kv,
                    "TestLiveKVQuotaSuppression",
                    extra_env={"SESSION_KV_INTEGRATION_QUOTA": "1"},
                )
            finally:
                kv.stop()

    def test_a_bad_bearer_is_an_error_on_both_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            kv = KVServer(Path(tmp), env={"PLATFORM_API_URL": "http://127.0.0.1:1"})
            try:
                self._run_go(kv, "TestLiveKVBadBearer")
            finally:
                kv.stop()

    def test_a_200_with_an_empty_body_reads_as_delivered(self):
        """The documented fallback semantics, pinned against drift.

        `injector.go` deliberately reads an empty or unparseable 2xx body as
        "delivered" — a daemon predating the status field always delivers, and
        guessing "dropped" would reopen every incident on every sighting. The
        daemon never answers empty today, so this pins the CLIENT semantics
        with a stub — the one assertion in this file where the fake sits on
        the Python side of the seam.
        """
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class EmptyBody(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path == "/sessions":
                    body = b'{"sessionID": "k8s-evt-stub0001"}'
                    self.send_response(201)
                else:
                    body = b""
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        stub = ThreadingHTTPServer(("127.0.0.1", 0), EmptyBody)
        threading.Thread(
            target=stub.serve_forever,
            kwargs={"poll_interval": SERVER_POLL_INTERVAL},
            daemon=True,
        ).start()
        self.addCleanup(stub.server_close)
        self.addCleanup(stub.shutdown)

        # An empty 2xx body is a tolerated answer, not a failure: the Go test
        # run against this stub must get past session-create and the inject
        # transport, and fail only on its status expectation (the stub answers
        # "" where the real daemon answers "injected"). What must NOT appear
        # is a transport or decode error — that would mean the client stopped
        # tolerating the documented legacy-daemon shape.
        test_filter = "TestLiveKVCreateAndInject"
        completed = self._invoke_go(f"http://{LOOPBACK_HOST}:{stub.server_port}", test_filter)
        combined = completed.stdout + completed.stderr
        # Every assertion message carries both streams: a non-zero exit before
        # the Go test runs (such as a flag error or panic) fails the last
        # assertion below, and its cause is on stderr.
        output = _go_test_output(test_filter, completed)
        # No transport/decode error from the client (its error strings all
        # carry the "injector:" prefix)...
        self.assertNotIn("injector: POST inject", combined, output)
        self.assertNotIn("injector: decode", combined, output)
        # ...and the run failed only on the Go test's own status expectation,
        # which proves the empty body was read as a status, not an error.
        self.assertNotEqual(0, completed.returncode, output)
        self.assertIn("expected status injected", completed.stdout, output)


if __name__ == "__main__":
    unittest.main()
