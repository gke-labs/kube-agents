"""Shared fixtures for the integration seam tests.

The tier's contract (testing strategy §4.1b): real components wired together,
the agent replaced by a fake, no model calls, deterministic. Everything here
serves that — a real `session_kv_server` in a subprocess with a controlled
environment, fake executables that record their argv, and small stub HTTP
servers that stand in for the one component deliberately not under test.

The KV server runs as a subprocess rather than in-thread because its quota
table and platform detection are configured from environment variables read at
module import; a subprocess gives every test its own configuration without
module-reload games, and it is also how the entrypoint runs it in the pod
(uvicorn, backgrounded). The one difference is the bind: the pod gives uvicorn
a host and port, and the harness gives it a socket it has already bound, for
the reason at `KVServer.__init__`.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "agents" / "platform" / "scripts"

API_KEY = "integration-test-key"
LOOPBACK_HOST = "127.0.0.1"
# How long `KVServer` waits for the server to answer `/healthz`. Idle, the
# server answers in about a second, but its start is CPU-bound (a 9,600-line
# module plus FastAPI imported before uvicorn serves) and the sweep runs one
# test file per core, each free to start subprocesses of its own. Measured
# under contention: 10 to 24 seconds at a three-fold CPU oversubscription;
# 31 to 34 seconds for one start at eight-fold on a shared workstation, and
# one start there at ten-fold passed 60. A server that crashes still fails at
# once, because `_healthy` raises as soon as the process has exited, so the
# budget costs time only when the server hangs without exiting.
KV_SERVER_STARTUP_TIMEOUT_SECONDS = 120.0
# How much of the server's log a failed start carries in its message. The
# test's temporary directory deletes the file, so the message is all a CI run
# keeps of it. The log is written at warning level and is short; the cap keeps
# a runaway one out of the assertion.
KV_SERVER_LOG_TAIL_CHARS = 4000


def wait_until(predicate, timeout=15.0, interval=0.1, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {message}")


def http_json(url, payload=None, token=API_KEY, method=None, timeout=10.0):
    """One JSON round-trip; returns (status, parsed-body-or-None)."""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        url, data=body, headers=headers, method=method or ("POST" if body else "GET")
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw)
        except Exception:
            return error.code, None


class KVServer:
    """The real session_kv_server, on a loopback port, in a subprocess."""

    def __init__(
        self,
        tmp_path: Path,
        env: dict | None = None,
        path_prepend: str = "",
        startup_timeout: float = KV_SERVER_STARTUP_TIMEOUT_SECONDS,
    ):
        # The harness binds the port itself and hands the bound socket to
        # uvicorn by file descriptor (`--fd`, the systemd socket-activation
        # path). Picking a free port, closing it, and passing the number for
        # the server to bind leaves the port free for the seconds the server
        # spends importing, and the sweep runs every seam file at once: another
        # server's pick, or the ephemeral source port of one health poll, can
        # take it first, and uvicorn then exits with "address already in use".
        # Bound here, the port is held from pick to serve: this copy of the
        # socket holds it until the server answers, and the server's inherited
        # copy holds it from then on.
        self.socket = socket.socket()
        self.socket.bind((LOOPBACK_HOST, 0))
        self.port = self.socket.getsockname()[1]
        self.db_path = str(tmp_path / "session_kv.db")
        self.url = f"http://{LOOPBACK_HOST}:{self.port}"
        run_env = dict(os.environ)
        run_env.update(
            {
                "SESSION_KV_DB_PATH": self.db_path,
                "SESSION_KV_API_KEY": API_KEY,
                "PLATFORM_AGENT_CONFIG_PATH": str(tmp_path / "absent-config.yaml"),
                "PLATFORM_AGENT_DOTENV_PATH": str(tmp_path / "absent.env"),
                # The managed scope, and the reason it is pinned at an empty
                # directory rather than left alone: it is the HIGHEST-precedence
                # source `enabled_chat_platforms` reads, resolved from this
                # variable with a default of /etc/hermes. A maintainer running
                # the seams on a workstation that has an /etc/hermes/config.yaml
                # -- or that exports this variable -- would otherwise have the
                # server answer from their own install, ahead of everything
                # below. Absent files here, so both yaml branches fall through
                # and the scrubbed environment is what decides.
                "HERMES_MANAGED_DIR": str(tmp_path / "absent-managed-scope"),
                "PYTHONPATH": str(SCRIPTS_DIR),
            }
        )
        # With both config files absent, `enabled_chat_platforms` resolves each
        # platform from the environment, and a maintainer's own shell is exactly
        # where those variables live. Dropping every signal it reads is what
        # makes the fallback deterministic, and dropping the credentials among
        # them also means a server started here holds no token to post with.
        # Keep this list in step with `session_kv_server._CHAT_ENV_SIGNALS`; a
        # signal it gains and this loses reintroduces the hazard silently.
        for leaked in (
            "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_RELAY_URL", "SLACK_HOME_CHANNEL",
            "GOOGLE_CHAT_WEBHOOK", "GOOGLE_CHAT_RELAY_URL", "GOOGLE_CHAT_PROJECT_ID",
            "GOOGLE_CHAT_HOME_CHANNEL",
        ):
            run_env.pop(leaked, None)
        # And a `hermes` that cannot reach a workspace, shadowing any real one
        # on the runner's PATH. `_post_initial_alert` shells out to a bare
        # `hermes send --json --to <platform>` (`session_kv_server.py:439-445`)
        # on every Critical inject, resolved through this env's PATH, so a
        # maintainer running `make test-integration` on a configured
        # workstation would otherwise post an actual alert into the real
        # workspace. Every seam test that drives an inject gets this whether it
        # asked for it or not; a test that wants to observe the call installs
        # its own recording fake through `path_prepend`, which is searched
        # first.
        guard_dir = tmp_path / "_seam-path-guard"
        fake_executable(
            guard_dir,
            "hermes",
            """
            import sys
            sys.stderr.write(
                "hermes: refusing to send from a seam test -- this process was "
                "started by tests/integration/_seams.py:KVServer, which shadows "
                "the real hermes. A test that needs the call recorded should "
                "pass its own fake via path_prepend.\\n"
            )
            sys.exit(127)
            """,
        )
        if env:
            run_env.update(env)
        # PATH is assembled last, after the caller's `env`, so that a test
        # setting PATH explicitly still gets the guard in front of whatever it
        # set. Nothing here should be able to opt back into the real hermes by
        # accident.
        prepends = [p for p in (path_prepend, str(guard_dir)) if p]
        run_env["PATH"] = os.pathsep.join(prepends + [run_env.get("PATH", "")])
        self.log = open(tmp_path / "kv-server.log", "wb")
        # What the last health poll saw, for the failure message: a start that
        # runs out its budget otherwise says only that it did, and at warning
        # level uvicorn writes nothing a slow start could be told apart by.
        self.last_poll = "not polled"
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "session_kv_server:app",
                "--fd",
                str(self.socket.fileno()),
                "--log-level",
                "warning",
            ],
            cwd=str(SCRIPTS_DIR),
            env=run_env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            pass_fds=(self.socket.fileno(),),
        )
        try:
            wait_until(
                self._healthy,
                timeout=startup_timeout,
                message=f"session_kv_server on :{self.port}",
            )
        except AssertionError as error:
            # Read the log before `stop()` closes it and the test's temporary
            # directory deletes it.
            tail = self._log_tail()
            self.stop()
            raise AssertionError(
                f"{error} (last poll: {self.last_poll});"
                f" last {KV_SERVER_LOG_TAIL_CHARS} chars of its log:\n{tail}"
            ) from None
        # Once the server listens, its copy of the socket is the one that
        # matters, and this copy must go: the listen state is shared, so a
        # server that dies mid-test would otherwise leave a listening port with
        # nothing behind it, and every request to it would wait out its timeout
        # instead of being refused at once.
        self.socket.close()

    def _log_tail(self) -> str:
        return Path(self.log.name).read_text(errors="replace")[-KV_SERVER_LOG_TAIL_CHARS:]

    def _healthy(self) -> bool:
        if self.process.poll() is not None:
            raise AssertionError(
                f"session_kv_server on :{self.port} exited early"
                f" with status {self.process.returncode}"
            )
        try:
            status, _ = http_json(f"{self.url}/healthz", token=None, timeout=2.0)
        except Exception as error:
            self.last_poll = f"{type(error).__name__}: {error}"
            return False
        self.last_poll = f"HTTP {status}"
        return status == 200

    def stop(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
        self.log.close()
        self.socket.close()


def fake_executable(bin_dir: Path, name: str, script_body: str) -> Path:
    """Install an argv-recording fake executable onto a PATH directory.

    `script_body` is a Python program; sys.argv[1:] are the fake's arguments.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(script_body))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class RecordingHTTPServer:
    """A stub HTTP server that records every request and replays canned replies.

    Stands in for the one component a seam test deliberately fakes (the hermes
    gateway, mostly). `responses` maps a path prefix to (status, body-dict).
    """

    def __init__(self, responses: dict[str, tuple[int, dict]] | None = None):
        self.requests: list[dict] = []
        self.responses = responses or {}
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                try:
                    parsed = json.loads(body) if body else None
                except Exception:
                    parsed = None
                recorder.requests.append(
                    {
                        "method": method,
                        "path": self.path,
                        "body": parsed,
                        "headers": dict(self.headers),
                    }
                )
                status, reply = 200, {"status": "ok"}
                for prefix, canned in recorder.responses.items():
                    if self.path.startswith(prefix):
                        status, reply = canned
                        break
                payload = json.dumps(reply).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):  # noqa: N802
                self._serve("GET")

            def do_POST(self):  # noqa: N802
                self._serve("POST")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()

    def paths(self, method=None):
        return [
            r["path"]
            for r in self.requests
            if method is None or r["method"] == method
        ]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
