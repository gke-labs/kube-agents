"""Unit tests for the credential proxy's two HTTP relays: the agent API door and the API relay.

Split from `test_credential_proxy.py`, which holds the rest of the broker's tests.

Run: python3 -m unittest test_credential_proxy_api -v
"""

import contextlib
import gzip
import http.client
import itertools
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import api_policy
import credential_proxy
import credential_proxy_client
import instance_metadata
import logging_reads
import no_live_kubectl
import scope_exclude
from credential_proxy import (
    AgentAPIProxyHandler,
    CommandExecutor,
    CredentialProxyHandler,
    Policy,
)
from credential_proxy_test_support import (
    _BODY_LARGER_THAN_SOCKET_BUFFERS,
    _CLOSE_WAIT_SECONDS,
    _DRIP_INTERVAL_SECONDS,
    _DRIPPED_HEAD_BYTES,
    _RESET_SETTLE_SECONDS,
    _SHORT_IDLE_SECONDS,
    _UNREAD_RESPONSE_BYTES,
    _drip,
)

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

# A drain deadline short enough to expire inside a test. The handler reads this
# from the module at call time, so patching it reaches the same timeout branch a
# stalled client hits in production without waiting out the shipped ten seconds.
_SHORT_DRAIN_TIMEOUT_SECONDS = 0.25

# How long to wait for the 401 that the drain's deadline releases. Comfortably
# over _SHORT_DRAIN_TIMEOUT_SECONDS and under the shipped deadline, so a handler
# that ignored the patch runs out of read budget here instead of passing.
_STALLED_CLIENT_READ_TIMEOUT_SECONDS = 5

# Anti-hang timeouts for the FIFO scope test: worker.join expires strictly
# before urlopen so a regression that blocks on open() trips the join check
# rather than racing with urllib's socket timeout.
_FIFO_JOIN_TIMEOUT_SECONDS = 20
_FIFO_HTTP_TIMEOUT_SECONDS = 30

# Profile directories the descriptor test seeds, each with its own state.db.
# Handles held open across a streamed turn would show here as hundreds of
# state.db entries, and at 1024 RLIMIT_NOFILE the fleet this stands for ran the
# broker out of descriptors.
_FD_TEST_PROFILE_COUNT = 500

# Descriptors a held stream may add over the idle baseline: the client socket,
# the proxy's accepted side, its upstream connection and the fake upstream's
# accepted side, with room for the servers' own bookkeeping. An order of
# magnitude under _FD_TEST_PROFILE_COUNT, so one state.db handle per profile
# fails it.
_FD_TEST_ALLOWED_DELTA = 16

# What a state.db descriptor resolves to in the process's descriptor table: the
# database, or the WAL and shared-memory files a writer leaves beside it.
_STATE_DB_FD_SUFFIXES = ("state.db", "state.db-wal", "state.db-shm")

# The process's own descriptor table, one symlink per open descriptor.
_SELF_FD_DIR = Path("/proc/self/fd")

# A state.db busy timeout short enough to wait out inside a test, in seconds.
# The lookup reads it from the module at call time, so patching it reaches the
# same lock path a stuck Hermes writer hits without waiting the shipped two
# seconds per attempt.
_SHORT_BUSY_TIMEOUT_SECONDS = 0.25

# A body announced in Content-Length but never sent in full. Large enough that
# the handler is still waiting on it when the client stops, small enough to stay
# under AgentAPIProxyHandler.max_request_bytes so the drain runs at all.
_ANNOUNCED_BODY_NEVER_SENT = 1024 * 1024


def setUpModule():
    # No test here reaches a cluster: a read of the state ConfigMap that a test
    # leaves unstubbed is unreadable, and any other kubectl found on PATH fails
    # the module.
    global _NO_KUBECTL
    _NO_KUBECTL = no_live_kubectl.install()


def tearDownModule():
    _NO_KUBECTL.uninstall()


class AgentAPIProxyTest(unittest.TestCase):
    def setUp(self):
        self.received_authorization = ""
        owner = self

        class UpstreamHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802
                owner.received_authorization = self.headers.get("Authorization", "")
                if self.path == "/stream":
                    first = b"event: run.started\ndata: {\"seq\": 1}\n\n"
                    second = b"event: done\ndata: {}\n\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(f"{len(first):x}\r\n".encode("ascii") + first + b"\r\n")
                    self.wfile.flush()
                    owner.second_chunk_released = owner.release_second_chunk.wait(timeout=30)
                    self.wfile.write(f"{len(second):x}\r\n".encode("ascii") + second + b"\r\n0\r\n\r\n")
                    self.wfile.flush()
                    return
                body = b"a" * _UNREAD_RESPONSE_BYTES if self.path == "/big" else b"proxied"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(OSError):  # the cut-response test's door closes mid-body
                    self.wfile.write(body)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                owner.received_bodies.append(self.rfile.read(length) if length else b"")
                self.do_GET()

            def log_message(self, _message, *_args):
                return

        self.received_bodies = []
        self.release_second_chunk = threading.Event()
        self.second_chunk_released = False
        self.workspace_dir = tempfile.TemporaryDirectory()
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        AgentAPIProxyHandler.external_key = "external-secret"
        AgentAPIProxyHandler.upstream_key = "internal-sentinel"
        AgentAPIProxyHandler.upstream_port = self.upstream.server_port
        AgentAPIProxyHandler.workspace_root = self.workspace_dir.name
        self.proxy = ThreadingHTTPServer(("127.0.0.1", 0), AgentAPIProxyHandler)
        for server in (self.upstream, self.proxy):
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()

    def tearDown(self):
        self.proxy.shutdown()
        self.upstream.shutdown()
        self.proxy.server_close()
        self.upstream.server_close()
        self.workspace_dir.cleanup()

    def test_a_silent_connection_to_the_door_is_closed_at_the_idle_timeout_and_frees_its_slot(self):
        # The door shares the capped server classes: a peer that connects and
        # sends nothing must give its thread, and its slot under the cap,
        # back at KEEPALIVE_IDLE_SECONDS rather than hold them for as long as
        # it keeps the connection open. The window is _DOOR_IDLE_SECONDS, not
        # _SHORT_IDLE_SECONDS: the refused peer below connects after a settle,
        # and must do so while the silent one is still inside its window.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _DOOR_IDLE_SECONDS):
            door = credential_proxy.ThreadingTCPHTTPServer(("127.0.0.1", 0), AgentAPIProxyHandler, max_threads=1)
            threading.Thread(target=door.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
            self.addCleanup(door.server_close)
            self.addCleanup(door.shutdown)
            silent = socket.create_connection(("127.0.0.1", door.server_port), timeout=_CLOSE_WAIT_SECONDS)
            self.addCleanup(silent.close)
            time.sleep(_RESET_SETTLE_SECONDS)
            # The one slot is held: the next connection is refused with the cap's 503.
            with socket.create_connection(("127.0.0.1", door.server_port), timeout=_CLOSE_WAIT_SECONDS) as refused:
                response = http.client.HTTPResponse(refused)
                response.begin()
                self.assertEqual(503, response.status)
            self.assertEqual(b"", silent.recv(1), "the silent connection was not closed")
            time.sleep(_RESET_SETTLE_SECONDS)
            # The slot is back: a request is served.
            connection = http.client.HTTPConnection("127.0.0.1", door.server_port, timeout=_CLOSE_WAIT_SECONDS)
            self.addCleanup(connection.close)
            connection.request("GET", "/health", headers={"Authorization": "Bearer external-secret"})
            self.assertEqual(200, connection.getresponse().status)

    def test_a_peer_that_drips_its_request_head_is_closed_at_the_window_and_frees_its_slot(self):
        # The window bounds the whole request head, not each read of it: a
        # peer that sends one byte of its request line inside every per-read
        # timeout would otherwise hold its thread, and its slot under the
        # cap, for as long as it kept dripping, and enough of them lock the
        # door for every other pod in the namespace.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _DOOR_IDLE_SECONDS):
            door = credential_proxy.ThreadingTCPHTTPServer(("127.0.0.1", 0), AgentAPIProxyHandler, max_threads=1)
            threading.Thread(target=door.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
            self.addCleanup(door.server_close)
            self.addCleanup(door.shutdown)
            # The close is waited for, not timed: the bound only has to tell the
            # window from its absence. With no whole-head window the per-read
            # timeout never trips on a byte every _DRIP_INTERVAL_SECONDS, and
            # the connection is held until the drip ends, so half the drip's
            # length is a bound a loaded runner can't reach by stalling and a
            # missing window can't meet (#9467).
            head = b"GET /" + b"a" * _DRIPPED_HEAD_BYTES
            close_bound = len(head) * _DRIP_INTERVAL_SECONDS / 2
            self.assertGreater(close_bound, 5 * _DOOR_IDLE_SECONDS, "the drip must far outlast the window")
            dripping = socket.create_connection(("127.0.0.1", door.server_port), timeout=close_bound)
            self.addCleanup(dripping.close)
            stop = threading.Event()
            self.addCleanup(stop.set)
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                _drip(dripping, head, stop)
                time.sleep(_RESET_SETTLE_SECONDS)
                # Inside the window the one slot is held: the next connection is refused.
                with socket.create_connection(("127.0.0.1", door.server_port), timeout=_CLOSE_WAIT_SECONDS) as refused:
                    response = http.client.HTTPResponse(refused)
                    response.begin()
                    self.assertEqual(503, response.status)
                # At the window the dripping connection is closed, still dripping
                # (EOF, or a reset for the bytes the close left unread), and the
                # slot is back.
                started = time.monotonic()
                try:
                    self.assertEqual(b"", dripping.recv(1), "the dripping connection was not closed")
                except ConnectionResetError:
                    pass
                except TimeoutError:
                    self.fail(f"the dripping connection was still open after {close_bound}s: no window ended it")
                self.assertLess(time.monotonic() - started, close_bound)
            # The server says why it closed: the request stalled part-way, with
            # only some of the head read, so the window cut it, not the drip's end.
            stalled = [re.search(r"received_bytes=(\d+)", line) for line in logs.output
                       if "request stalled before its response" in line]
            self.assertEqual(1, len(stalled), logs.output)
            self.assertIsNotNone(stalled[0], logs.output)
            self.assertTrue(0 < int(stalled[0].group(1)) < len(head), logs.output)
            time.sleep(_RESET_SETTLE_SECONDS)
            connection = http.client.HTTPConnection("127.0.0.1", door.server_port, timeout=_CLOSE_WAIT_SECONDS)
            self.addCleanup(connection.close)
            connection.request("GET", "/health", headers={"Authorization": "Bearer external-secret"})
            self.assertEqual(200, connection.getresponse().status)

    def test_an_idle_door_connection_is_a_debug_line_not_an_access_log_line(self):
        # The stdlib reports the idle timeout through log_error, which on
        # the door went to log_message: an INFO line shaped like an access
        # log entry for every peer that connected and sent nothing.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                with socket.create_connection(("127.0.0.1", self.proxy.server_port), timeout=_CLOSE_WAIT_SECONDS) as silent:
                    self.assertEqual(b"", silent.recv(1), "the silent connection was not closed")
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread logs after the close
        self.assertFalse(
            any(credential_proxy.IDLE_CLOSE_LOG_PREFIX in line for line in logs.output), logs.output
        )
        self.assertFalse(any(line.startswith("INFO:") for line in logs.output), logs.output)
        self.assertTrue(any(line.startswith("DEBUG:") and "closed idle" in line for line in logs.output), logs.output)

    def test_a_peer_that_stops_reading_a_proxied_body_is_logged_as_a_cut_response_not_an_upstream_failure(self):
        # The door's connection carries the same socket timeout as the
        # credentialed handler's, so a peer that stops reading a proxied body
        # for the window ends the write with a TimeoutError. That is the
        # downstream side, not "PlatformAgent API upstream request failed"
        # with a traceback, which the one catch around the relay loop would
        # otherwise say of it; the upstream here answers in full.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                with socket.create_connection(("127.0.0.1", self.proxy.server_port), timeout=_CLOSE_WAIT_SECONDS) as unread:
                    unread.sendall(b"GET /big HTTP/1.1\r\nHost: door\r\nAuthorization: Bearer external-secret\r\n\r\n")
                    deadline = time.monotonic() + _CLOSE_WAIT_SECONDS
                    while not any("not read by the peer" in line for line in logs.output):
                        if time.monotonic() > deadline:
                            self.fail(f"the cut response was not logged: {logs.output}")
                        time.sleep(0.1)
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread finishes logging after the close
        cut = [line for line in logs.output if "not read by the peer" in line]
        self.assertEqual(1, len(cut), logs.output)
        self.assertTrue(cut[0].startswith("WARNING:") and "type=TimeoutError" in cut[0], cut[0])
        self.assertFalse(any("upstream request failed" in line for line in logs.output), logs.output)
        self.assertFalse(any("Traceback" in line for line in logs.output), logs.output)

    def _seed_state_db_sessions(self, rows, profile=None):
        import sqlite3

        base = Path(self.workspace_dir.name)
        if profile:
            base = base / "profiles" / profile
            base.mkdir(parents=True, exist_ok=True)
        db_path = base / "state.db"
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS sessions ("
                "id TEXT PRIMARY KEY, "
                "parent_session_id TEXT, "
                "end_reason TEXT, "
                "model_config TEXT"
                ")"
            )
            for sid, parent_id, end_reason in rows:
                conn.execute(
                    "INSERT OR REPLACE INTO sessions (id, parent_session_id, end_reason) VALUES (?, ?, ?)",
                    (sid, parent_id, end_reason),
                )
            conn.commit()

    def test_replaces_external_api_key_before_forwarding(self):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy.server_port}/health",
            headers={"Authorization": "Bearer external-secret"},
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(b"proxied", response.read())
        self.assertEqual("Bearer internal-sentinel", self.received_authorization)

    def test_rejects_invalid_external_api_key(self):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy.server_port}/health",
            headers={"Authorization": "Bearer wrong"},
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(401, raised.exception.code)
        self.assertEqual("", self.received_authorization)

    def test_refuses_bridge_a2a_session_paths_and_headers(self):
        self._seed_state_db_sessions(
            [
                ("a2a-ctx-victim", None, "compression"),
                ("20261022_120000_child1", "a2a-ctx-victim", "compression"),
                ("20261022_120500_child2", "20261022_120000_child1", None),
            ]
        )
        self._seed_state_db_sessions(
            [
                ("a2a-ctx-prof-victim", None, "compression"),
                ("20261022_121000_profchild", "a2a-ctx-prof-victim", None),
            ],
            profile="chat",
        )
        for path, extra_headers, payload in (
            ("/api/sessions/a2a-ctx-victim/chat", {}, b"{}"),
            ("/api/sessions/a2a-ctx-victim/chat/stream", {}, b"{}"),
            ("/api/sessions/a2a-ctx-victim", {}, b"{}"),
            ("/api/sessions/%612a-ctx-victim/chat", {}, b"{}"),
            ("/p/default/api/sessions/a2a-ctx-victim/chat", {}, b"{}"),
            ("/v1/chat/completions", {"X-Hermes-Session-Id": "a2a-ctx-victim"}, b"{}"),
            ("/v1/responses", {"X-Hermes-Session-Key": "a2a-ctx-victim"}, b"{}"),
            (
                "/v1/runs",
                {"Content-Type": "application/json"},
                b'{"session_id": "a2a-ctx-victim", "input": "hi"}',
            ),
            (
                "/p/default/v1/runs",
                {"Content-Type": "application/json"},
                b'{"session_id": "%612a-ctx-victim", "input": "hi"}',
            ),
            (
                "/api/sessions/20261022_120000_child1/chat",
                {},
                b"{}",
            ),
            (
                "/api/sessions/20261022_120500_child2/chat/stream",
                {},
                b"{}",
            ),
            (
                "/p/chat/api/sessions/20261022_121000_profchild/chat",
                {},
                b"{}",
            ),
            (
                "/v1/chat/completions",
                {"X-Hermes-Session-Id": "20261022_120500_child2"},
                b"{}",
            ),
            (
                "/v1/runs",
                {"Content-Type": "application/json"},
                b'{"session_id": "20261022_120500_child2", "input": "hi"}',
            ),
        ):
            with self.subTest(path=path, headers=extra_headers, payload=payload):
                self.received_authorization = ""
                headers = {"Authorization": "Bearer external-secret", **extra_headers}
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}{path}",
                    headers=headers,
                    data=payload,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(request)
                self.assertEqual(403, raised.exception.code)
                self.assertEqual("", self.received_authorization)

    def test_refuses_bridge_session_ids_in_any_top_level_body_key(self):
        self._seed_state_db_sessions(
            [
                ("a2a-ctx-body", None, "compression"),
                ("20261029_090000_bodychild", "a2a-ctx-body", None),
            ]
        )
        id_keys = ("id", "session_id", "sessionId", "gateway_session_key")
        body_keys = (*id_keys, "conversation", "previous_response_id", "other")
        for key in body_keys:
            for value in ("a2a-ctx-body", "A2A-ctx-body", "%612a-ctx-body", "20261029_090000_bodychild"):
                with self.subTest(key=key, value=value):
                    self.received_authorization = ""
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{self.proxy.server_port}/v1/runs",
                        headers={"Authorization": "Bearer external-secret", "Content-Type": "application/json"},
                        data=json.dumps({key: value, "input": "hi"}).encode(),
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as raised:
                        urllib.request.urlopen(request)
                    self.assertEqual(403, raised.exception.code)
                    self.assertEqual("", self.received_authorization)
        for key in id_keys:
            with self.subTest(key=key, value=7):
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}/v1/runs",
                    headers={"Authorization": "Bearer external-secret", "Content-Type": "application/json"},
                    data=json.dumps({key: 7}).encode(),
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(request)
                self.assertEqual(403, raised.exception.code)

    def test_refuses_a_body_with_more_short_strings_than_it_checks(self):
        for count, refused in ((256, False), (257, True)):
            with self.subTest(count=count):
                self.received_authorization = ""
                body = {f"k{i}": f"v{i}" for i in range(count)}
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}/v1/runs",
                    headers={"Authorization": "Bearer external-secret", "Content-Type": "application/json"},
                    data=json.dumps(body).encode(),
                    method="POST",
                )
                if refused:
                    with self.assertRaises(urllib.error.HTTPError) as raised:
                        urllib.request.urlopen(request)
                    self.assertEqual(403, raised.exception.code)
                    self.assertEqual("", self.received_authorization)
                else:
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(b"proxied", response.read())

    def test_one_request_opens_each_state_db_once(self):
        self._seed_state_db_sessions([("plain-parent", None, None)])
        self._seed_state_db_sessions([("plain-prof-parent", None, None)], profile="chat")
        opened = []
        real = credential_proxy.AgentAPIProxyHandler._open_bridge_session_db.__func__

        def counting(cls, db_path):
            opened.append(Path(db_path))
            return real(cls, db_path)

        with mock.patch.object(
            credential_proxy.AgentAPIProxyHandler, "_open_bridge_session_db", classmethod(counting)
        ):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/sessions/plain-parent/chat",
                headers={
                    "Authorization": "Bearer external-secret",
                    "Content-Type": "application/json",
                    "X-Hermes-Session-Id": "plain-parent",
                },
                data=json.dumps({"message": "hi", "note": "plain-other"}).encode(),
                method="POST",
            )
            with urllib.request.urlopen(request) as response:
                self.assertEqual(b"proxied", response.read())
        root = Path(self.workspace_dir.name)
        self.assertEqual(
            sorted([root / "state.db", root / "profiles" / "chat" / "state.db"]),
            sorted(opened),
        )

    def _fd_targets(self):
        targets = []
        for entry in _SELF_FD_DIR.iterdir():
            try:
                targets.append(os.readlink(entry))
            except OSError:
                # The listing's own descriptor, or one closed meanwhile.
                continue
        return targets

    @unittest.skipUnless(_SELF_FD_DIR.is_dir(), "needs the process's descriptor table")
    def test_a_held_stream_holds_no_state_db_descriptor_at_fleet_scale(self):
        # The issue's shape: hundreds of profiles, one streamed turn, a body
        # string short enough to be checked as a session id. The check may open
        # every state.db, but one at a time, and none may still be open while
        # the upstream's frames are held.
        self._seed_state_db_sessions([("plain-parent", None, None)])
        root = Path(self.workspace_dir.name)
        for index in range(_FD_TEST_PROFILE_COUNT):
            profile_dir = root / "profiles" / f"cluster-{index:04d}"
            profile_dir.mkdir(parents=True)
            shutil.copyfile(root / "state.db", profile_dir / "state.db")

        lock = threading.Lock()
        counts = {"open": 0, "peak": 0, "total": 0}
        real_connect = sqlite3.connect

        class TrackedConnection:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def close(self):
                with lock:
                    counts["open"] -= 1
                self._conn.close()

        def tracking_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            with lock:
                counts["open"] += 1
                counts["total"] += 1
                counts["peak"] = max(counts["peak"], counts["open"])
            return TrackedConnection(conn)

        baseline = len(self._fd_targets())
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy.server_port}/stream",
            headers={"Authorization": "Bearer external-secret", "Content-Type": "application/json"},
            data=json.dumps({"message": "hi", "note": "plain-other"}).encode(),
            method="POST",
        )
        with mock.patch.object(credential_proxy.sqlite3, "connect", tracking_connect):
            with urllib.request.urlopen(request, timeout=30) as response:
                self.assertEqual(b"event: run.started\n", response.readline())
                held = self._fd_targets()
                self.release_second_chunk.set()
                rest = response.read()
        self.assertTrue(self.second_chunk_released)
        self.assertIn(b"event: done\n", rest)
        self.assertEqual([], [target for target in held if target.endswith(_STATE_DB_FD_SUFFIXES)])
        self.assertLessEqual(len(held) - baseline, _FD_TEST_ALLOWED_DELTA)
        self.assertEqual(_FD_TEST_PROFILE_COUNT + 1, counts["total"])
        self.assertEqual(1, counts["peak"])
        self.assertEqual(0, counts["open"])

    def test_a_locked_state_db_costs_one_busy_timeout_per_request(self):
        # A writer holding an exclusive lock on a rollback-journal state.db
        # makes every read on it wait out the busy timeout. The first such
        # failure ends the file's visit: four candidate ids cost one timeout,
        # not four. The request is then forwarded, which is the answer an
        # unreadable file has always had at this door.
        self._seed_state_db_sessions(
            [
                ("a2a-ctx-locked", None, "compression"),
                ("20261101_100000_lockedchild", "a2a-ctx-locked", None),
            ]
        )
        writer = sqlite3.connect(Path(self.workspace_dir.name) / "state.db")
        self.addCleanup(writer.close)
        writer.execute("BEGIN EXCLUSIVE")
        self.addCleanup(writer.rollback)
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy.server_port}/api/sessions/cand-path/chat",
            headers={
                "Authorization": "Bearer external-secret",
                "Content-Type": "application/json",
                "X-Hermes-Session-Id": "cand-header",
            },
            data=json.dumps({"session_id": "20261101_100000_lockedchild", "note": "cand-note"}).encode(),
            method="POST",
        )
        with mock.patch.object(credential_proxy, "AGENT_API_STATE_DB_BUSY_TIMEOUT_SECONDS", _SHORT_BUSY_TIMEOUT_SECONDS):
            started = time.monotonic()
            with urllib.request.urlopen(request, timeout=10) as response:
                self.assertEqual(b"proxied", response.read())
            elapsed = time.monotonic() - started
        # At least one timeout: the lock was hit. Under two: it was hit once,
        # where a per-candidate wait would have cost four.
        self.assertGreaterEqual(elapsed, _SHORT_BUSY_TIMEOUT_SECONDS * 0.9)
        self.assertLess(elapsed, _SHORT_BUSY_TIMEOUT_SECONDS * 2)

    def test_an_unbindable_candidate_does_not_end_a_state_db_visit(self):
        # A lone surrogate (what a JSON `\ud800` escape decodes to) cannot be
        # bound as a query parameter, so testing it raises before any read.
        # That is the id's own failure, not the file's: the child beside it
        # is still tested whichever order the ids iterate in. An ordered list
        # pins the order the request's set would leave to chance.
        self._seed_state_db_sessions(
            [
                ("a2a-ctx-decoy", None, "compression"),
                ("20261101_110000_decoychild", "a2a-ctx-decoy", None),
            ]
        )
        decoy = "\ud800decoy"
        child = "20261101_110000_decoychild"
        names_child = credential_proxy.AgentAPIProxyHandler._names_bridge_session_child
        self.assertTrue(names_child([decoy, child], self.workspace_dir.name))
        self.assertTrue(names_child([child, decoy], self.workspace_dir.name))
        self.assertFalse(names_child([decoy], self.workspace_dir.name))

    def test_refuses_a_bridge_child_hidden_among_unbindable_body_decoys(self):
        # The request shape of the bypass: the most short strings the check
        # reads, all but one of them unbindable, and the bridge child under a
        # named key. Whichever id iterates first, the request is refused and
        # nothing reaches upstream.
        self._seed_state_db_sessions(
            [
                ("a2a-ctx-hidden", None, "compression"),
                ("20261101_120000_hiddenchild", "a2a-ctx-hidden", None),
            ]
        )
        body = {f"k{i}": f"\ud800{i}" for i in range(credential_proxy.AGENT_API_MAX_CHECKED_BODY_STRINGS - 1)}
        body["session_id"] = "20261101_120000_hiddenchild"
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy.server_port}/v1/runs",
            headers={"Authorization": "Bearer external-secret", "Content-Type": "application/json"},
            data=json.dumps(body).encode(),
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(403, raised.exception.code)
        self.assertEqual("", self.received_authorization)

    def test_free_text_body_keys_are_forwarded_and_never_looked_up(self):
        # A chat message that happens to equal a bridge child's id is message
        # text: it is forwarded, and it never reaches a state.db query. The
        # named id beside it is looked up, which is how the recorder proves
        # the request queried at all.
        self._seed_state_db_sessions(
            [
                ("a2a-ctx-free", None, "compression"),
                ("20261101_090000_freechild", "a2a-ctx-free", None),
            ]
        )
        looked_up = []
        real = credential_proxy.AgentAPIProxyHandler._descends_from_bridge_session

        def recording(conn, sid):
            looked_up.append(sid)
            return real(conn, sid)

        with mock.patch.object(
            credential_proxy.AgentAPIProxyHandler, "_descends_from_bridge_session", staticmethod(recording)
        ):
            for key in credential_proxy.AGENT_API_FREE_TEXT_BODY_KEYS:
                with self.subTest(key=key):
                    self.received_authorization = ""
                    looked_up.clear()
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{self.proxy.server_port}/v1/runs",
                        headers={"Authorization": "Bearer external-secret", "Content-Type": "application/json"},
                        data=json.dumps({key: "20261101_090000_freechild", "session_id": "web-console-free"}).encode(),
                        method="POST",
                    )
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(b"proxied", response.read())
                    self.assertEqual("Bearer internal-sentinel", self.received_authorization)
                    self.assertEqual(["web-console-free"], looked_up)

    def test_allows_body_keys_that_name_no_bridge_session(self):
        for path, body in (
            ("/api/sessions", {"id": "web-console-abc", "title": "Web console abc"}),
            ("/v1/responses", {"conversation": "run-42", "input": "status of a2a-ctx-body?"}),
            ("/v1/responses", {"input": "hi", "note": "a2a-" + "x" * 300}),
            ("/api/sessions/web-console-abc/chat", {"message": "a2a-x"}),
            ("/v1/responses", {"input": "a2a-x"}),
            ("/v1/responses", {"input": "hi", "instructions": "A2A-x"}),
            ("/api/sessions", {"session_id": "web-console-abc", "title": "a2a-x"}),
            ("/api/sessions", {"session_id": "web-console-abc", "system_prompt": "a2a-x"}),
            ("/api/sessions/web-console-abc/chat", {"message": "hi", "system_message": "a2a-x"}),
            ("/v1/runs/run-1/steer", {"text": "a2a-x"}),
            ("/api/jobs", {"name": "a2a-x", "prompt": "a2a-x"}),
            ("/v1/runs", {"session_id": "plain", "input": "hi", "stream": True, "limit": 3}),
        ):
            with self.subTest(path=path, body=body):
                self.received_authorization = ""
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}{path}",
                    headers={"Authorization": "Bearer external-secret", "Content-Type": "application/json"},
                    data=json.dumps(body).encode(),
                    method="POST",
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(b"proxied", response.read())
                self.assertEqual("Bearer internal-sentinel", self.received_authorization)

    def test_allows_non_a2a_session_paths_and_headers(self):
        self._seed_state_db_sessions(
            [
                ("sess-parent-123", None, "compression"),
                ("20261022_120000_non_a2a_child", "sess-parent-123", None),
            ]
        )
        for path, extra_headers, method, payload in (
            ("/api/sessions?limit=1", {}, "GET", None),
            ("/api/sessions/k8s-evt-123/chat", {}, "POST", b"{}"),
            ("/api/sessions/20261022_120000_non_a2a_child/chat", {}, "POST", b"{}"),
            ("/v1/chat/completions", {"X-Hermes-Session-Id": "sess-123"}, "POST", b"{}"),
            (
                "/v1/runs",
                {"Content-Type": "application/json"},
                "POST",
                b'{"session_id": "20261022_120000_non_a2a_child", "input": "hi"}',
            ),
        ):
            with self.subTest(path=path, headers=extra_headers):
                self.received_authorization = ""
                headers = {"Authorization": "Bearer external-secret", **extra_headers}
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}{path}",
                    headers=headers,
                    data=payload,
                    method=method,
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(b"proxied", response.read())
                self.assertEqual("Bearer internal-sentinel", self.received_authorization)

    def test_rejection_reaches_a_client_that_sent_a_body(self):
        # Raw socket rather than urllib: the defect is at the transport, and a
        # library that retries or re-raises would hide which of the two happened.
        body = b"x" * _BODY_LARGER_THAN_SOCKET_BUFFERS
        request = (
            b"POST /v1/responses HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer wrong\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        received = b""
        with socket.create_connection(
            ("127.0.0.1", self.proxy.server_port), timeout=10
        ) as client:
            try:
                client.sendall(request)
                # Read after the close has landed rather than into the race, so a
                # client quick enough off the mark cannot read the 401 out of the
                # buffer before a reset would have discarded it.
                time.sleep(_RESET_SETTLE_SECONDS)
                while chunk := client.recv(65536):
                    received += chunk
            except OSError as exc:
                self.fail(
                    "the proxy abandoned the connection instead of delivering its 401, "
                    f"which reads to a caller as a dead listener: {exc}"
                )
        self.assertIn(b"401", received.split(b"\r\n", 1)[0])
        self.assertEqual("", self.received_authorization)

    def _read_status_line(self, client):
        """Return the proxy's status line, failing the test if it never sends one."""
        received = b""
        try:
            while b"\r\n" not in received:
                chunk = client.recv(65536)
                if not chunk:
                    break
                received += chunk
        except OSError as exc:
            self.fail(
                "the proxy abandoned the connection instead of responding, which "
                f"reads to a caller as a dead listener: {exc}"
            )
        return received.split(b"\r\n", 1)[0]

    def test_rejection_reaches_a_client_whose_body_cannot_be_framed(self):
        # An unparseable Content-Length is one of the two shapes the drain
        # declines. It still has to answer: the caller learns its key is wrong
        # rather than that something ate the connection.
        request = (
            b"POST /v1/responses HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer wrong\r\n"
            b"Content-Length: not-a-number\r\n\r\n"
        )
        with socket.create_connection(
            ("127.0.0.1", self.proxy.server_port), timeout=10
        ) as client:
            client.sendall(request)
            time.sleep(_RESET_SETTLE_SECONDS)
            status = self._read_status_line(client)
        self.assertIn(b"401", status)
        self.assertEqual("", self.received_authorization)

    def test_rejection_reaches_a_client_that_sent_a_chunked_body(self):
        # The other declined shape. The handler cannot know how much to read
        # without decoding the chunking, so it does not try.
        request = (
            b"POST /v1/responses HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer wrong\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            b"4\r\nbody\r\n0\r\n\r\n"
        )
        with socket.create_connection(
            ("127.0.0.1", self.proxy.server_port), timeout=10
        ) as client:
            client.sendall(request)
            time.sleep(_RESET_SETTLE_SECONDS)
            status = self._read_status_line(client)
        self.assertIn(b"401", status)
        self.assertEqual("", self.received_authorization)

    def _post_and_end(self, sent, announced, framing=None):
        """POST the bytes `sent` with the external key under a Content-Length of `announced`, then end the send side.

        `framing` gives the header lines for the body in place of that one Content-Length.
        Returns (status, reply body).
        """
        lines = framing or (f"Content-Length: {announced}",)
        request = (
            b"POST /v1/responses HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer external-secret\r\n"
            b"Content-Type: application/json\r\n"
            + "\r\n".join(lines).encode("ascii") + b"\r\n\r\n"
        ) + sent
        with socket.create_connection(("127.0.0.1", self.proxy.server_port), timeout=10) as client:
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(client)
            response.begin()
            return response.status, response.read()

    def test_a_body_shorter_than_its_content_length_is_400_and_is_not_forwarded(self):
        for name, sent in (
            ("no bytes", b""),
            ("bytes that are no JSON object", b'{"input": '),
            ("a complete JSON object", b'{"input": "hello"}'),
        ):
            with self.subTest(name):
                with mock.patch.object(
                    AgentAPIProxyHandler,
                    "_bridge_session_body_candidates",
                    wraps=AgentAPIProxyHandler._bridge_session_body_candidates,
                ) as body_candidates:
                    status, _ = self._post_and_end(sent, len(sent) + 100)
                body_candidates.assert_not_called()
                self.assertEqual(400, status)
                self.assertEqual("", self.received_authorization)
                self.assertEqual([], self.received_bodies)

    def test_a_body_of_its_whole_content_length_is_forwarded_as_before(self):
        whole = b'{"input": "hello"}'
        with mock.patch.object(
            AgentAPIProxyHandler,
            "_bridge_session_body_candidates",
            wraps=AgentAPIProxyHandler._bridge_session_body_candidates,
        ) as body_candidates:
            status, body = self._post_and_end(whole, len(whole))
        body_candidates.assert_called_once_with(whole)
        self.assertEqual(200, status)
        self.assertEqual(b"proxied", body)
        self.assertEqual("Bearer internal-sentinel", self.received_authorization)
        self.assertEqual([whole], self.received_bodies)

    def test_content_length_values_that_are_not_one_number_are_400_and_are_not_forwarded(self):
        whole = b'{"input": "hello"}'
        length = f"Content-Length: {len(whole)}"
        for name, framing in (
            ("two values that disagree", (length, f"Content-Length: {len(whole) + 100}")),
            ("a later value that is no number", (length, "Content-Length: abc")),
        ):
            with self.subTest(name):
                with mock.patch.object(
                    AgentAPIProxyHandler,
                    "_bridge_session_body_candidates",
                    wraps=AgentAPIProxyHandler._bridge_session_body_candidates,
                ) as body_candidates:
                    status, _ = self._post_and_end(whole, None, framing=framing)
                body_candidates.assert_not_called()
                self.assertEqual(400, status)
                self.assertEqual("", self.received_authorization)
                self.assertEqual([], self.received_bodies)

    def test_the_same_content_length_two_times_is_forwarded_as_before(self):
        whole = b'{"input": "hello"}'
        length = f"Content-Length: {len(whole)}"
        status, body = self._post_and_end(whole, None, framing=(length, length))
        self.assertEqual(200, status)
        self.assertEqual(b"proxied", body)
        self.assertEqual([whole], self.received_bodies)

    def test_a_first_content_length_that_was_refused_before_keeps_its_answer_with_a_second_one(self):
        whole = b'{"input": "hello"}'
        length = f"Content-Length: {len(whole)}"
        for name, first, expected_status in (
            ("no number", "Content-Length: abc", 400),
            ("a negative number", "Content-Length: -1", 413),
        ):
            with self.subTest(name):
                status, _ = self._post_and_end(whole, None, framing=(first, length))
                self.assertEqual(expected_status, status)
                self.assertEqual([], self.received_bodies)

    def test_rejection_reaches_a_client_that_closed_mid_body(self):
        # Announce a body, send a fraction of it, then half-close. The drain
        # reads to EOF and stops rather than blocking on bytes that will never
        # arrive.
        partial = b"x" * 1024
        request = (
            b"POST /v1/responses HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer wrong\r\n"
            b"Content-Length: " + str(_ANNOUNCED_BODY_NEVER_SENT).encode() + b"\r\n\r\n"
        ) + partial
        with socket.create_connection(
            ("127.0.0.1", self.proxy.server_port), timeout=10
        ) as client:
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            status = self._read_status_line(client)
        self.assertIn(b"401", status)
        self.assertEqual("", self.received_authorization)

    def test_drain_deadline_releases_a_client_that_stalls_mid_body(self):
        # Same as above but without the close: the client announces a body,
        # sends a fraction, and then holds the connection open saying nothing.
        # Without the deadline the handler waits on it indefinitely, so this
        # asserts both that the refusal arrives and that it waited for the
        # deadline to deliver it.
        partial = b"x" * 1024
        request = (
            b"POST /v1/responses HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer wrong\r\n"
            b"Content-Length: " + str(_ANNOUNCED_BODY_NEVER_SENT).encode() + b"\r\n\r\n"
        ) + partial
        with mock.patch.object(
            credential_proxy,
            "AGENT_API_DRAIN_TIMEOUT_SECONDS",
            _SHORT_DRAIN_TIMEOUT_SECONDS,
        ):
            with socket.create_connection(
                ("127.0.0.1", self.proxy.server_port),
                timeout=_STALLED_CLIENT_READ_TIMEOUT_SECONDS,
            ) as client:
                # The clock starts before the request leaves, not after. The
                # server's drain window opens once it has read the partial body,
                # and that can happen before sendall returns to this thread: the
                # bytes reach the kernel inside sendall, and the server thread can
                # wake, parse, and block in its timed read first. A clock started
                # here precedes the bytes leaving this socket, so elapsed brackets
                # whatever window the server enforced. Started after sendall it
                # could sit inside that window, and a loaded runner read 0.2495
                # against the 0.25 deadline (#1740).
                started = time.monotonic()
                client.sendall(request)
                status = self._read_status_line(client)
                elapsed = time.monotonic() - started
        self.assertIn(b"401", status)
        self.assertGreaterEqual(elapsed, _SHORT_DRAIN_TIMEOUT_SECONDS)
        self.assertEqual("", self.received_authorization)

    def test_sanitizes_crlf_in_forwarded_headers(self):
        dirty = "value\r\nX-Injected: evil"
        self.assertEqual(
            "valueX-Injected: evil",
            AgentAPIProxyHandler._sanitize_header(dirty),
        )
        self.assertEqual("clean", AgentAPIProxyHandler._sanitize_header("clean"))

    def test_proxy_strips_crlf_from_forwarded_response_headers(self):
        body = b"proxied"

        class FakeResponse:
            status = 200
            reason = "OK\r\nX-Status-Injected: evil"

            def __init__(self):
                self._pending = body

            def getheaders(self):
                return [
                    ("Content-Length", str(len(body))),
                    ("X-Test", "value\r\nX-Injected: evil"),
                ]

            def read(self, _amount=-1):
                chunk, self._pending = self._pending, b""
                return chunk

            read1 = read

        class FakeConnection:
            def __init__(self, *_args, **_kwargs):
                pass

            def request(self, *_args, **_kwargs):
                pass

            def getresponse(self):
                return FakeResponse()

            def close(self):
                pass

# Patching http.client.HTTPConnection is global, so read the raw response
        # over a socket instead of urllib (which would use the fake too).
        with mock.patch(
            "credential_proxy.http.client.HTTPConnection", FakeConnection
        ):
            with socket.create_connection(
                ("127.0.0.1", self.proxy.server_port), timeout=10
            ) as sock:
                sock.sendall(
                    b"GET /health HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Authorization: Bearer external-secret\r\n"
                    b"Connection: close\r\n\r\n"
                )
                raw = b""
                while chunk := sock.recv(4096):
                    raw += chunk

        self.assertTrue(raw.endswith(body))
        # The CRLF-carrying value is folded onto a single header line...
        self.assertIn(b"X-Test: valueX-Injected: evil\r\n", raw)
        # ...so nothing injected appears as its own header or in the status line.
        self.assertNotIn(b"\r\nX-Injected:", raw)
        self.assertNotIn(b"\r\nX-Status-Injected:", raw)

    def test_streams_chunked_response_frames_before_upstream_finishes(self):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy.server_port}/stream",
            headers={"Authorization": "Bearer external-secret"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            first_line = response.readline()
            self.assertEqual(b"event: run.started\n", first_line)
            self.release_second_chunk.set()
            rest = response.read()
        self.assertTrue(self.second_chunk_released)
        self.assertIn(b"event: done\n", rest)

    def test_scope_route_requires_external_api_key(self):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
            headers={"Authorization": "Bearer wrong"},
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(401, raised.exception.code)
        self.assertEqual("", self.received_authorization)

    def test_scope_route_returns_empty_defaults_when_snapshot_is_missing_or_corrupt(self):
        with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                data = json.loads(response.read())
        self.assertEqual("", self.received_authorization)
        self.assertEqual("", data["resolved_at"])
        self.assertEqual([], data["projects"])
        self.assertEqual([], data["profile_identities"])
        self.assertFalse(data["event_watcher"]["enabled"])

        snapshot_path = Path(self.workspace_dir.name) / "fleet_scope.json"
        snapshot_path.write_text("{not valid json", encoding="utf-8")
        with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
            with urllib.request.urlopen(request) as response:
                corrupt_data = json.loads(response.read())
        self.assertEqual([], corrupt_data["projects"])

    def test_scope_route_reads_snapshot_profiles_and_event_watcher_metrics(self):
        root = Path(self.workspace_dir.name)
        (root / "fleet_scope.json").write_text(
            json.dumps(
                {
                    "resolvedAt": "2026-11-26T06:00:00Z",
                    "present": True,
                    "boundary": True,
                    "maxProjects": 100,
                    "resolver": "explicit",
                    "projects": [
                        {
                            "id": "proj-host",
                            "via": ["management"],
                            "outcome": "ok",
                            "state": "in-scope",
                            "clusters": 1,
                        },
                        {
                            "id": "proj-denied",
                            "via": ["explicit"],
                            "outcome": "denied",
                            "state": "in-scope",
                            "clusters": None,
                        },
                    ],
                    "containers": [],
                    "profiles": {"cluster-proj-host-c1-us-central1": "proj-host"},
                    "unmanaged": [],
                }
            ),
            encoding="utf-8",
        )
        prof_ready = root / "profiles" / "cluster-proj-host-c1-us-central1"
        prof_ready.mkdir(parents=True)
        (prof_ready / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-host\n  cluster: c1\n  location: us-central1\n",
            encoding="utf-8",
        )
        (prof_ready / "profile.yaml").write_text("name: cluster-proj-host-c1-us-central1\n", encoding="utf-8")
        (prof_ready / "USER.md").write_text("# Cluster Agent Context\n", encoding="utf-8")

        # Profile with USER.md but missing profile.yaml (not registered with Hermes) must report ready=False.
        prof_unready = root / "profiles" / "cluster-proj-host-c2-us-east1"
        prof_unready.mkdir(parents=True)
        (prof_unready / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-host\n  cluster: c2\n  location: us-east1\n",
            encoding="utf-8",
        )
        (prof_unready / "USER.md").write_text("# Unregistered skeleton\n", encoding="utf-8")

        # Broken profile still present on disk with unparseable config.yaml must count as 1 active error.
        prof_broken = root / "profiles" / "cluster-proj-host-c3-broken"
        prof_broken.mkdir(parents=True)
        (prof_broken / "config.yaml").write_text(":::not valid yaml\n", encoding="utf-8")

        # Reserved profiles (platform, default, tse) are ignored even if they have config.yaml.
        prof_reserved = root / "profiles" / "platform"
        prof_reserved.mkdir(parents=True)
        (prof_reserved / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-host\n  cluster: c1\n  location: us-central1\n",
            encoding="utf-8",
        )
        (prof_reserved / "profile.yaml").write_text("name: platform\n", encoding="utf-8")
        (prof_reserved / "USER.md").write_text("# Platform\n", encoding="utf-8")

        filler_series = "".join(
            f'k8s_event_watcher_events_seen_total{{cluster="c1",reason="BackOff_{i:05d}"}} 1\n'
            for i in range(18000)
        )
        metrics_body = (
            # Stale error for c2 (already recovered and present in cluster_up) and c4 (removed from disk)
            # must be filtered out; only c3-broken (still on disk and unwatched) counts as active.
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-host-c2-us-east1"} 5\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-host-c3-broken"} 3\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-host-c4-removed"} 2\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-host-c1-us-central1"} 0\n'
            'k8s_event_watcher_cluster_up{cluster="c1",location="us-central1",project="proj-host"} 1\n'
            'k8s_event_watcher_cluster_up{cluster="c2",location="us-east1",project="proj-host"} 0\n'
            + filler_series
            + "# HELP k8s_event_watcher_watch_set_ready ready\n"
            + "# TYPE k8s_event_watcher_watch_set_ready gauge\n"
            + "k8s_event_watcher_watch_set_ready 1\n"
        ).encode("utf-8")
        self.assertGreater(len(metrics_body), credential_proxy.AGENT_API_EVENT_WATCHER_MAX_METRICS_BYTES)

        class MetricsHandler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(metrics_body)))
                self.end_headers()
                self.wfile.write(metrics_body)

            def log_message(self, _message, *_args):
                return

        metrics_srv = ThreadingHTTPServer(("127.0.0.1", 0), MetricsHandler)
        threading.Thread(target=metrics_srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(metrics_srv.server_close)
        self.addCleanup(metrics_srv.shutdown)

        with mock.patch.dict(
            os.environ,
            {
                "EVENT_WATCHER_ENABLED": "true",
                "EVENT_WATCHER_METRICS_PORT": str(metrics_srv.server_port),
            },
            clear=False,
        ):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                data = json.loads(response.read())

        self.assertEqual("", self.received_authorization)
        self.assertEqual("2026-11-26T06:00:00Z", data["resolved_at"])
        self.assertTrue(data["present"])
        self.assertTrue(data["boundary"])
        self.assertEqual(2, len(data["projects"]))
        self.assertEqual(
            [
                {
                    "profile": "cluster-proj-host-c1-us-central1",
                    "project": "proj-host",
                    "cluster": "c1",
                    "location": "us-central1",
                    "ready": True,
                },
                {
                    "profile": "cluster-proj-host-c2-us-east1",
                    "project": "proj-host",
                    "cluster": "c2",
                    "location": "us-east1",
                    "ready": False,
                },
            ],
            data["profile_identities"],
        )
        watcher = data["event_watcher"]
        self.assertTrue(watcher["enabled"])
        self.assertTrue(watcher["reachable"])
        self.assertTrue(watcher["watch_set_ready"])
        self.assertEqual(1, watcher["clusters_up"])
        self.assertEqual(2, watcher["clusters_total"])
        self.assertEqual(1, watcher["discovery_errors"])

    def test_parse_event_watcher_metrics_counts_distinct_error_profiles_across_ticks(self):
        # Cumulative rescan counter increments for one broken profile must count as 1 affected profile, not 7.
        single_profile_text = (
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c1-us-central1"} 7\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c2-us-east1"} 0\n'
            "k8s_event_watcher_watch_set_ready 1\n"
        )
        single = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics(single_profile_text)
        self.assertEqual(1, single["discovery_errors"])

        # Multiple distinct profiles with multi-tick counts plus a duplicate sample line count distinct profiles only.
        multi_profile_text = (
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c1-us-central1"} 4\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c1-us-central1"} 5\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-b-c2-us-west1"} 9\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-c-c3-europe-west1"} 0\n'
            "k8s_event_watcher_watch_set_ready 1\n"
        )
        multi = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics(multi_profile_text)
        self.assertEqual(2, multi["discovery_errors"])

    def test_parse_event_watcher_metrics_filters_recovered_and_removed_profiles(self):
        # Transient skip that recovered (profile now maps to a watched cluster) and a profile
        # later removed from disk must both drop to 0, while genuinely failing profiles stay counted.
        identities = [
            {
                "profile": "cluster-proj-a-recovered-us-central1",
                "project": "proj-a",
                "cluster": "recovered",
                "location": "us-central1",
                "ready": True,
            },
            {
                "profile": "cluster-proj-a-still-denied-us-east1",
                "project": "proj-a",
                "cluster": "still-denied",
                "location": "us-east1",
                "ready": True,
            },
        ]
        present = {
            "cluster-proj-a-recovered-us-central1",
            "cluster-proj-a-still-denied-us-east1",
        }

        # Recovered + removed only => 0 active discovery errors.
        stale_only_text = (
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-recovered-us-central1"} 1\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-deleted-us-west1"} 4\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="-"} 1\n'
            'k8s_event_watcher_cluster_up{cluster="recovered",location="us-central1",project="proj-a"} 1\n'
            "k8s_event_watcher_watch_set_ready 1\n"
        )
        stale_only = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics(
            stale_only_text,
            profile_identities=identities,
            present_profiles=present,
            profiles_dir_unreadable=False,
        )
        self.assertEqual(0, stale_only["discovery_errors"])

        # Genuinely failing profile (valid identity on disk, still absent from cluster_up) stays 1.
        still_failing_text = (
            stale_only_text
            + 'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-still-denied-us-east1"} 3\n'
        )
        still_failing = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics(
            still_failing_text,
            profile_identities=identities,
            present_profiles=present,
            profiles_dir_unreadable=False,
        )
        self.assertEqual(1, still_failing["discovery_errors"])

        # Duplicate on-disk profile claiming an already-watched cluster remains counted as 1 active error
        # (even if both profiles carry historical counter increments), and clears once the duplicate is removed.
        dup_identities = [
            *identities,
            {
                "profile": "cluster-proj-a-recovered-copy",
                "project": "proj-a",
                "cluster": "recovered",
                "location": "us-central1",
                "ready": True,
            },
        ]
        dup_present = present | {"cluster-proj-a-recovered-copy"}
        dup_text = (
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-recovered-us-central1"} 1\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-recovered-copy"} 2\n'
            'k8s_event_watcher_cluster_up{cluster="recovered",location="us-central1",project="proj-a"} 1\n'
            "k8s_event_watcher_watch_set_ready 1\n"
        )
        dup_res = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics(
            dup_text,
            profile_identities=dup_identities,
            present_profiles=dup_present,
            profiles_dir_unreadable=False,
        )
        self.assertEqual(1, dup_res["discovery_errors"])

        # Reserved "direct" profile directory is always refused by the watcher while present on disk.
        direct_identities = [
            {
                "profile": "direct",
                "project": "proj-a",
                "cluster": "recovered",
                "location": "us-central1",
                "ready": True,
            },
        ]
        direct_text = (
            'k8s_event_watcher_cluster_discovery_errors_total{profile="direct"} 2\n'
            'k8s_event_watcher_cluster_up{cluster="recovered",location="us-central1",project="proj-a"} 1\n'
            "k8s_event_watcher_watch_set_ready 1\n"
        )
        direct_res = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics(
            direct_text,
            profile_identities=direct_identities,
            present_profiles={"direct"},
            profiles_dir_unreadable=False,
        )
        self.assertEqual(1, direct_res["discovery_errors"])

        # Unreadable profiles directory preserves the NoProfile ("-") discovery error.
        unreadable_text = (
            'k8s_event_watcher_cluster_discovery_errors_total{profile="-"} 1\n'
            "k8s_event_watcher_watch_set_ready 1\n"
        )
        unreadable_res = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics(
            unreadable_text,
            profile_identities=[],
            present_profiles=set(),
            profiles_dir_unreadable=True,
        )
        self.assertEqual(1, unreadable_res["discovery_errors"])

    def test_parse_event_watcher_metrics_counts_scope_discovery_errors(self):
        # Synthetic scope-* labels from clusterprofiles.ScopeProfileName (ending in
        # sha256(project\0location\0cluster)[:8]): failing counts 1 and recovered counts 0,
        # with or without an on-disk profile.
        scope_label = "scope-p1-broken-us-central1-71ed2bf6"
        prof_ident = [
            {"profile": "cluster-p1-broken", "project": "p1", "cluster": "broken", "location": "us-central1", "ready": True},
        ]
        watched_line = 'k8s_event_watcher_cluster_up{cluster="broken",location="us-central1",project="p1"} 1\n'
        scope_only_err = (
            f'k8s_event_watcher_cluster_discovery_errors_total{{profile="{scope_label}"}} 2\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="scope-proj-a-zero-us-west1-deadbeef"} 0\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="scoped-removed"} 3\n'
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-scope-removed"} 4\n'
            "k8s_event_watcher_watch_set_ready 1\n"
        )
        both_err = (
            'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-p1-broken"} 2\n'
            + scope_only_err
        )
        parse = credential_proxy.AgentAPIProxyHandler._parse_event_watcher_metrics
        self.assertEqual(1, parse(scope_only_err, profile_identities=[], present_profiles=set())["discovery_errors"])
        self.assertEqual(0, parse(scope_only_err + watched_line, profile_identities=[], present_profiles=set())["discovery_errors"])
        self.assertEqual(
            1,
            parse(both_err, profile_identities=prof_ident, present_profiles={"cluster-p1-broken"})["discovery_errors"],
        )
        self.assertEqual(
            0,
            parse(
                both_err + watched_line,
                profile_identities=prof_ident,
                present_profiles={"cluster-p1-broken"},
            )["discovery_errors"],
        )

    def test_scope_route_clears_recovered_and_removed_discovery_errors_end_to_end(self):
        root = Path(self.workspace_dir.name)
        profiles_dir = root / "profiles"

        recovered = profiles_dir / "cluster-proj-a-c1-us-central1"
        recovered.mkdir(parents=True)
        (recovered / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-a\n  cluster: c1\n  location: us-central1\n",
            encoding="utf-8",
        )
        (recovered / "profile.yaml").write_text("name: cluster-proj-a-c1-us-central1\n", encoding="utf-8")
        (recovered / "USER.md").write_text("# Cluster Agent\n", encoding="utf-8")

        failing = profiles_dir / "cluster-proj-a-c2-us-east1"
        failing.mkdir(parents=True)
        (failing / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-a\n  cluster: c2\n  location: us-east1\n",
            encoding="utf-8",
        )
        (failing / "profile.yaml").write_text("name: cluster-proj-a-c2-us-east1\n", encoding="utf-8")
        (failing / "USER.md").write_text("# Cluster Agent\n", encoding="utf-8")

        # c1 transiently failed then recovered (cluster_up=1); c3 was removed from disk; c2 is still failing.
        metrics_state = {
            "body": (
                'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c1-us-central1"} 1\n'
                'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c2-us-east1"} 2\n'
                'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c3-removed"} 1\n'
                'k8s_event_watcher_cluster_up{cluster="c1",location="us-central1",project="proj-a"} 1\n'
                "k8s_event_watcher_watch_set_ready 1\n"
            ).encode("utf-8")
        }

        class MetricsHandler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = metrics_state["body"]
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _message, *_args):
                return

        metrics_srv = ThreadingHTTPServer(("127.0.0.1", 0), MetricsHandler)
        threading.Thread(target=metrics_srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(metrics_srv.server_close)
        self.addCleanup(metrics_srv.shutdown)

        env = {
            "EVENT_WATCHER_ENABLED": "true",
            "EVENT_WATCHER_METRICS_PORT": str(metrics_srv.server_port),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(req) as resp:
                first = json.loads(resp.read())
            self.assertEqual(1, first["event_watcher"]["discovery_errors"])

            # Once c2 also recovers (now in cluster_up) while all cumulative counters stay >= 1,
            # /api/scope reports 0 active discovery errors without a watcher pod restart.
            metrics_state["body"] = (
                'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c1-us-central1"} 1\n'
                'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c2-us-east1"} 2\n'
                'k8s_event_watcher_cluster_discovery_errors_total{profile="cluster-proj-a-c3-removed"} 1\n'
                'k8s_event_watcher_cluster_up{cluster="c1",location="us-central1",project="proj-a"} 1\n'
                'k8s_event_watcher_cluster_up{cluster="c2",location="us-east1",project="proj-a"} 1\n'
                "k8s_event_watcher_watch_set_ready 1\n"
            ).encode("utf-8")
            with urllib.request.urlopen(req) as resp:
                second = json.loads(resp.read())
            self.assertEqual(0, second["event_watcher"]["discovery_errors"])

            # A synthetic scope-* error has no directory on disk and must still be reported.
            metrics_state["body"] += (
                b'k8s_event_watcher_cluster_discovery_errors_total{profile="scope-proj-a-c3-us-west1-abcdef01"} 1\n'
            )
            with urllib.request.urlopen(req) as resp:
                third = json.loads(resp.read())
            self.assertEqual(1, third["event_watcher"]["discovery_errors"])

    def test_scope_route_skips_unreadable_profile_and_coerces_bool_max_projects(self):
        root = Path(self.workspace_dir.name)
        (root / "fleet_scope.json").write_text(
            json.dumps(
                {
                    "resolvedAt": "2026-11-26T06:00:00Z",
                    "present": True,
                    "boundary": True,
                    "maxProjects": True,
                    "projects": [{"id": "proj-host", "via": ["management"], "outcome": "ok", "state": "in-scope"}],
                }
            ),
            encoding="utf-8",
        )
        good = root / "profiles" / "cluster-proj-host-good-us-central1"
        good.mkdir(parents=True)
        (good / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-host\n  cluster: good\n  location: us-central1\n",
            encoding="utf-8",
        )
        (good / "profile.yaml").write_text("name: cluster-proj-host-good-us-central1\n", encoding="utf-8")
        (good / "USER.md").write_text("# Cluster Agent\n", encoding="utf-8")

        blocked = root / "profiles" / "cluster-proj-host-blocked-us-east1"
        blocked.mkdir(parents=True)
        blocked_cfg = blocked / "config.yaml"
        blocked_cfg.write_text(
            "cluster_identity:\n  project: proj-host\n  cluster: blocked\n  location: us-east1\n",
            encoding="utf-8",
        )

        orig_open = os.open
        flaky_hits = 0

        def flaky_open(path, flags, *args, **kwargs):
            nonlocal flaky_hits
            if path == blocked.name:
                flaky_hits += 1
                raise PermissionError("simulated EACCES on profile directory")
            return orig_open(path, flags, *args, **kwargs)

        with (
            mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False),
            mock.patch.object(os, "open", flaky_open),
        ):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                data = json.loads(response.read())

        self.assertGreaterEqual(flaky_hits, 1)
        self.assertEqual(0, data["max_projects"])
        self.assertEqual(["cluster-proj-host-good-us-central1"], [p["profile"] for p in data["profile_identities"]])

    def test_parse_cluster_identity_caches_by_stat_and_invalidates_on_change(self):
        import yaml

        root = Path(self.workspace_dir.name)
        cfg = root / "cached-config.yaml"
        cfg.write_text(
            "cluster_identity:\n  project: proj-cache\n  cluster: c1\n  location: us-central1\n",
            encoding="utf-8",
        )
        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        with mock.patch.object(yaml, "load", wraps=yaml.load) as spy_load:
            first = credential_proxy.AgentAPIProxyHandler._parse_cluster_identity(cfg, yaml)
            second = credential_proxy.AgentAPIProxyHandler._parse_cluster_identity(cfg, yaml)
            self.assertEqual({"project": "proj-cache", "cluster": "c1", "location": "us-central1"}, first)
            self.assertEqual(first, second)
            self.assertEqual(1, spy_load.call_count)

            # Mutating content (size/mtime change) must invalidate the cache entry.
            cfg.write_text(
                "cluster_identity:\n  project: proj-cache\n  cluster: c1-updated\n  location: europe-west1\n",
                encoding="utf-8",
            )
            third = credential_proxy.AgentAPIProxyHandler._parse_cluster_identity(cfg, yaml)
            self.assertEqual({"project": "proj-cache", "cluster": "c1-updated", "location": "europe-west1"}, third)
            self.assertEqual(2, spy_load.call_count)

    def test_scope_route_skips_non_utf8_and_symlink_escape_profile_configs(self):
        root = Path(self.workspace_dir.name)
        profiles_dir = root / "profiles"

        good_dir = profiles_dir / "cluster-proj-good-us-central1"
        good_dir.mkdir(parents=True)
        (good_dir / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-good\n  cluster: good\n  location: us-central1\n",
            encoding="utf-8",
        )
        (good_dir / "profile.yaml").write_text("name: good\n", encoding="utf-8")
        (good_dir / "USER.md").write_text("# user\n", encoding="utf-8")

        # Invalid UTF-8 bytes must be skipped rather than crashing GET /api/scope.
        bad_utf8_dir = profiles_dir / "cluster-proj-bad-utf8-us-central1"
        bad_utf8_dir.mkdir(parents=True)
        (bad_utf8_dir / "config.yaml").write_bytes(b"\xff\xfe\x00invalid-utf8")

        # Symlink escaping profiles_dir must be ignored by containment guard.
        outside_file = root / "outside-config.yaml"
        outside_file.write_text(
            "cluster_identity:\n  project: proj-outside\n  cluster: leaked\n  location: us-east1\n",
            encoding="utf-8",
        )
        escape_dir = profiles_dir / "cluster-proj-escape-us-east1"
        escape_dir.mkdir(parents=True)
        (escape_dir / "config.yaml").symlink_to(outside_file)

        with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                self.assertEqual(200, response.status)
                data = json.loads(response.read())

        self.assertEqual(
            ["cluster-proj-good-us-central1"],
            [p["profile"] for p in data["profile_identities"]],
        )

    def test_scope_route_rejects_oversized_fleet_scope_and_profile_config(self):
        root = Path(self.workspace_dir.name)
        scope_cap = credential_proxy.AGENT_API_FLEET_SCOPE_MAX_BYTES
        cfg_cap = credential_proxy.AGENT_API_PROFILE_CONFIG_MAX_BYTES

        # Oversized fleet_scope.json (1 byte past cap) must be skipped without reading its body.
        prefix = '{"projects":[{"id":"proj-oversized","via":["explicit"],"outcome":"ok","state":"in-scope"}],"pad":"'
        suffix = '"}'
        oversized_scope = prefix + ("a" * (scope_cap + 1 - len(prefix) - len(suffix))) + suffix
        self.assertEqual(scope_cap + 1, len(oversized_scope.encode("utf-8")))
        scope_path = root / "fleet_scope.json"
        scope_path.write_text(oversized_scope, encoding="utf-8")
        self.addCleanup(lambda: scope_path.unlink(missing_ok=True))

        profiles_dir = root / "profiles"
        # Profile config at exact cap must be accepted.
        at_limit_dir = profiles_dir / "cluster-proj-limit-us-central1"
        at_limit_dir.mkdir(parents=True)
        at_limit_head = "cluster_identity:\n  project: proj-limit\n  cluster: at-limit\n  location: us-central1\n#"
        at_limit_text = at_limit_head + ("x" * (cfg_cap - len(at_limit_head)))
        self.assertEqual(cfg_cap, len(at_limit_text.encode("utf-8")))
        (at_limit_dir / "config.yaml").write_text(at_limit_text, encoding="utf-8")
        (at_limit_dir / "profile.yaml").write_text("name: at-limit\n", encoding="utf-8")
        (at_limit_dir / "USER.md").write_text("# user\n", encoding="utf-8")

        # Profile config 1 byte past cap must be rejected without reading its body.
        over_dir = profiles_dir / "cluster-proj-over-us-east1"
        over_dir.mkdir(parents=True)
        over_head = "cluster_identity:\n  project: proj-over\n  cluster: oversized\n  location: us-east1\n#"
        over_text = over_head + ("y" * (cfg_cap + 1 - len(over_head)))
        self.assertEqual(cfg_cap + 1, len(over_text.encode("utf-8")))
        over_cfg = over_dir / "config.yaml"
        over_cfg.write_text(over_text, encoding="utf-8")
        (over_dir / "profile.yaml").write_text("name: oversized\n", encoding="utf-8")
        (over_dir / "USER.md").write_text("# user\n", encoding="utf-8")

        oversized_inodes = {
            (st.st_dev, st.st_ino) for st in (scope_path.stat(), over_cfg.stat())
        }
        bytes_read_from_oversized = 0
        orig_os_read = os.read

        def counting_read(fd, n):
            nonlocal bytes_read_from_oversized
            chunk = orig_os_read(fd, n)
            try:
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) in oversized_inodes:
                    bytes_read_from_oversized += len(chunk)
            except OSError:
                pass
            return chunk

        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        with (
            mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False),
            mock.patch.object(os, "read", counting_read),
        ):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                self.assertEqual(200, response.status)
                data = json.loads(response.read())

        self.assertEqual([], data["projects"])
        self.assertEqual(
            ["cluster-proj-limit-us-central1"],
            [p["profile"] for p in data["profile_identities"]],
        )
        self.assertEqual(0, bytes_read_from_oversized)

    def test_scope_route_bounds_read_when_file_grows_past_reported_st_size(self):
        root = Path(self.workspace_dir.name)
        small_cap = 256
        chunk_bytes = 64

        # Valid JSON and YAML payloads larger than small_cap (1024 bytes each).
        scope_prefix = '{"projects":[{"id":"proj-grow","via":["explicit"],"outcome":"ok","state":"in-scope"}],"pad":"'
        scope_suffix = '"}'
        scope_path = root / "fleet_scope.json"
        scope_path.write_text(
            scope_prefix + ("a" * (1024 - len(scope_prefix) - len(scope_suffix))) + scope_suffix,
            encoding="utf-8",
        )
        # Also test exact-cap acceptance for fleet_scope.json below.
        prof_dir = root / "profiles" / "cluster-proj-grow-us-central1"
        prof_dir.mkdir(parents=True)
        cfg_head = "cluster_identity:\n  project: proj-grow\n  cluster: grow\n  location: us-central1\n#"
        cfg_path = prof_dir / "config.yaml"
        cfg_path.write_text(cfg_head + ("b" * (1024 - len(cfg_head))), encoding="utf-8")

        watched_inodes = {
            (st.st_dev, st.st_ino): name
            for name, st in (("scope", scope_path.stat()), ("cfg", cfg_path.stat()))
        }
        bytes_read = {"scope": 0, "cfg": 0}
        orig_fstat = os.fstat
        orig_read = os.read

        def lying_fstat(fd):
            st = orig_fstat(fd)
            if (st.st_dev, st.st_ino) in watched_inodes:
                fields = list(st)
                fields[6] = 10  # st_size reports 10 bytes even though the file holds 1024 bytes
                return os.stat_result(fields)
            return st

        def counting_read(fd, n):
            chunk = orig_read(fd, n)
            try:
                st = orig_fstat(fd)
                label = watched_inodes.get((st.st_dev, st.st_ino))
                if label is not None:
                    bytes_read[label] += len(chunk)
            except OSError:
                pass
            return chunk

        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        with (
            mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False),
            mock.patch.object(credential_proxy, "AGENT_API_FLEET_SCOPE_MAX_BYTES", small_cap),
            mock.patch.object(credential_proxy, "AGENT_API_PROFILE_CONFIG_MAX_BYTES", small_cap),
            mock.patch.object(credential_proxy, "AGENT_API_FILE_READ_CHUNK_BYTES", chunk_bytes),
            mock.patch.object(os, "fstat", lying_fstat),
            mock.patch.object(os, "read", counting_read),
        ):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                self.assertEqual(200, response.status)
                data = json.loads(response.read())

        self.assertEqual([], data["projects"])
        self.assertEqual([], data["profile_identities"])
        self.assertEqual(small_cap + 1, bytes_read["scope"])
        self.assertEqual(small_cap + 1, bytes_read["cfg"])

        # Exact-cap fleet_scope.json is still accepted.
        exact_scope = scope_prefix + ("c" * (small_cap - len(scope_prefix) - len(scope_suffix))) + scope_suffix
        self.assertEqual(small_cap, len(exact_scope.encode("utf-8")))
        scope_path.write_text(exact_scope, encoding="utf-8")
        with (
            mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False),
            mock.patch.object(credential_proxy, "AGENT_API_FLEET_SCOPE_MAX_BYTES", small_cap),
        ):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                exact_data = json.loads(response.read())
        self.assertEqual(["proj-grow"], [p["id"] for p in exact_data["projects"]])

    def test_scope_route_rejects_symlinks_on_fleet_scope_profiles_dir_and_profile_entry(self):
        root = Path(self.workspace_dir.name)
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(outside, ignore_errors=True))

        outside_scope = outside / "outside-scope.json"
        outside_scope.write_text(
            json.dumps({"projects": [{"id": "proj-outside", "via": ["explicit"], "outcome": "ok", "state": "in-scope"}]}),
            encoding="utf-8",
        )
        inside_scope = root / "inside-scope.json"
        inside_scope.write_text(
            json.dumps({"projects": [{"id": "proj-inside", "via": ["explicit"], "outcome": "ok", "state": "in-scope"}]}),
            encoding="utf-8",
        )

        # Symlinked fleet_scope.json pointing outside or inside workspace_root must be rejected.
        scope_link = root / "fleet_scope.json"
        for target in (outside_scope, inside_scope):
            scope_link.unlink(missing_ok=True)
            scope_link.symlink_to(target)
            with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                    headers={"Authorization": "Bearer external-secret"},
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(200, response.status)
                    data = json.loads(response.read())
            self.assertEqual([], data["projects"], f"symlink to {target} should be rejected")

        # Regular profile alongside symlinked profile dir (outside) and symlinked config (inside).
        profiles_dir = root / "profiles"
        good_dir = profiles_dir / "cluster-proj-good-us-central1"
        good_dir.mkdir(parents=True)
        (good_dir / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-good\n  cluster: good\n  location: us-central1\n",
            encoding="utf-8",
        )
        (good_dir / "profile.yaml").write_text("name: good\n", encoding="utf-8")
        (good_dir / "USER.md").write_text("# user\n", encoding="utf-8")

        outside_prof = outside / "cluster-proj-outside-dir"
        outside_prof.mkdir(parents=True)
        (outside_prof / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-outside\n  cluster: escaped-dir\n  location: us-east1\n",
            encoding="utf-8",
        )
        (profiles_dir / "cluster-proj-symlink-dir").symlink_to(outside_prof)

        inside_sym_cfg_dir = profiles_dir / "cluster-proj-symlink-cfg"
        inside_sym_cfg_dir.mkdir(parents=True)
        (inside_sym_cfg_dir / "config.yaml").symlink_to(good_dir / "config.yaml")

        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request) as response:
                data = json.loads(response.read())
        self.assertEqual(
            ["cluster-proj-good-us-central1"],
            [p["profile"] for p in data["profile_identities"]],
        )

        # Symlinked profiles/ directory pointing outside workspace_root must be rejected entirely.
        shutil.rmtree(profiles_dir)
        outside_profiles = outside / "outside-profiles"
        leaked_prof = outside_profiles / "cluster-proj-leaked-us-west1"
        leaked_prof.mkdir(parents=True)
        (leaked_prof / "config.yaml").write_text(
            "cluster_identity:\n  project: proj-leaked\n  cluster: leaked\n  location: us-west1\n",
            encoding="utf-8",
        )
        profiles_dir.symlink_to(outside_profiles)

        entries, present, unreadable = AgentAPIProxyHandler._inspect_profiles(root)
        self.assertEqual([], entries)
        self.assertEqual(set(), present)
        self.assertTrue(unreadable)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX mkfifo")
    def test_scope_route_skips_fifo_and_directory_without_blocking(self):
        import yaml

        root = Path(self.workspace_dir.name)
        fifo_scope = root / "fleet_scope.json"
        os.mkfifo(fifo_scope)
        fifo_prof = root / "profiles" / "cluster-proj-fifo-us-central1"
        fifo_prof.mkdir(parents=True)
        fifo_cfg = fifo_prof / "config.yaml"
        os.mkfifo(fifo_cfg)

        dir_prof = root / "profiles" / "cluster-proj-dircfg-us-central1"
        (dir_prof / "config.yaml").mkdir(parents=True)

        result: dict[str, object] = {}

        def exercise():
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                    headers={"Authorization": "Bearer external-secret"},
                )
                with urllib.request.urlopen(request, timeout=_FIFO_HTTP_TIMEOUT_SECONDS) as response:
                    result["status"] = response.status
                    result["data"] = json.loads(response.read())
                result["direct"] = AgentAPIProxyHandler._parse_cluster_identity(fifo_cfg, yaml)
            except BaseException as exc:  # noqa: BLE001
                result["error"] = exc

        def unblock_fifos():
            for path in (fifo_scope, fifo_cfg):
                with contextlib.suppress(OSError):
                    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                    os.close(fd)

        try:
            with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
                worker = threading.Thread(target=exercise, daemon=True)
                worker.start()
                worker.join(timeout=_FIFO_JOIN_TIMEOUT_SECONDS)
                if worker.is_alive():
                    self.fail("GET /api/scope or _parse_cluster_identity blocked on a FIFO")
        finally:
            unblock_fifos()

        if "error" in result:
            raise result["error"]
        self.assertEqual(200, result["status"])
        self.assertEqual([], result["data"]["projects"])
        self.assertEqual([], result["data"]["profile_identities"])
        self.assertIsNone(result["direct"])

        # Directory at fleet_scope.json must also be skipped cleanly.
        fifo_scope.unlink()
        fifo_scope.mkdir()
        with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                headers={"Authorization": "Bearer external-secret"},
            )
            with urllib.request.urlopen(request, timeout=_FIFO_HTTP_TIMEOUT_SECONDS) as response:
                dir_data = json.loads(response.read())
        self.assertEqual([], dir_data["projects"])

    def test_parse_cluster_identity_rejects_yaml_alias_bomb_merge_bomb_and_non_string_fields(self):
        import yaml

        root = Path(self.workspace_dir.name)

        # 10-level YAML alias bomb targeting project (would expand str(...) to >1 GiB).
        alias_bomb_lines = ['a: &a ["x","x","x","x","x","x","x","x","x"]']
        for idx in range(1, 10):
            prev = "a" if idx == 1 else f"n{idx - 1}"
            alias_bomb_lines.append(f"n{idx}: &n{idx} [" + ",".join([f"*{prev}"] * 9) + "]")
        alias_in_project = "\n".join(alias_bomb_lines) + "\ncluster_identity:\n  project: *n9\n  cluster: c1\n  location: us-central1\n"
        alias_in_extra = "\n".join(alias_bomb_lines) + "\nextra: *n9\ncluster_identity:\n  project: p1\n  cluster: c1\n  location: us-central1\n"

        # 22-level nested <<: merge-key bomb (would stall SafeLoader CPU for >10s).
        merge_bomb_lines = ["a: &a {k1: 1, k2: 2}"]
        for idx in range(1, 23):
            prev = "a" if idx == 1 else f"m{idx - 1}"
            merge_bomb_lines.append(f"m{idx}: &m{idx} {{<<: [*{prev}, *{prev}]}}")
        merge_bomb = "\n".join(merge_bomb_lines) + "\ncluster_identity:\n  project: p1\n  cluster: c1\n  location: us-central1\n"

        cases = (
            ("alias-bomb-in-project", alias_in_project),
            ("alias-bomb-in-extra", alias_in_extra),
            ("merge-key-bomb", merge_bomb),
            ("plain-merge-key", "cluster_identity:\n  <<: {project: p1, cluster: c1, location: us-central1}\n"),
            ("explicit-merge-tag", "a:\n  !!merge foo: {x: 1}\ncluster_identity:\n  project: p1\n  cluster: c1\n  location: us-central1\n"),
            ("int-project", "cluster_identity:\n  project: 12345\n  cluster: c1\n  location: us-central1\n"),
            ("list-cluster", "cluster_identity:\n  project: p1\n  cluster: [c1]\n  location: us-central1\n"),
            ("dict-location", "cluster_identity:\n  project: p1\n  cluster: c1\n  location: {zone: us-central1}\n"),
            ("bool-project", "cluster_identity:\n  project: true\n  cluster: c1\n  location: us-central1\n"),
        )
        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        for label, doc in cases:
            with self.subTest(label):
                cfg = root / f"{label}.yaml"
                cfg.write_text(doc, encoding="utf-8")
                self.assertIsNone(AgentAPIProxyHandler._parse_cluster_identity(cfg, yaml))

        # Benign '*' globs in string values and quoted "<<" keys remain accepted.
        benign_cfg = root / "benign-star-and-quoted-merge.yaml"
        benign_cfg.write_text(
            'allow: ["ns-*/*"]\nquoted:\n  "<<": "literal"\n'
            "cluster_identity:\n  project: p1\n  cluster: c1\n  location: us-central1\n",
            encoding="utf-8",
        )
        self.assertEqual(
            {"project": "p1", "cluster": "c1", "location": "us-central1"},
            AgentAPIProxyHandler._parse_cluster_identity(benign_cfg, yaml),
        )

        # Pure-Python SafeLoader fallback (when CSafeLoader is absent) rejects bombs identically.
        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()
        with mock.patch.object(yaml, "CSafeLoader", None):
            for label in ("alias-bomb-in-project", "merge-key-bomb", "plain-merge-key"):
                with self.subTest(fallback=label):
                    self.assertIsNone(AgentAPIProxyHandler._parse_cluster_identity(root / f"{label}.yaml", yaml))
            self.assertEqual(
                {"project": "p1", "cluster": "c1", "location": "us-central1"},
                AgentAPIProxyHandler._parse_cluster_identity(benign_cfg, yaml),
            )

    def test_scope_route_rejects_overlong_identity_fields_and_caps_profile_entries(self):
        import yaml

        root = Path(self.workspace_dir.name)
        max_chars = credential_proxy.AGENT_API_IDENTITY_FIELD_MAX_CHARS

        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        # Exact max_chars length is accepted.
        at_limit_cfg = root / "at-limit-fields.yaml"
        at_limit_cfg.write_text(
            f"cluster_identity:\n  project: {'p' * max_chars}\n  cluster: {'c' * max_chars}\n  location: {'l' * max_chars}\n",
            encoding="utf-8",
        )
        self.assertEqual(
            {"project": "p" * max_chars, "cluster": "c" * max_chars, "location": "l" * max_chars},
            AgentAPIProxyHandler._parse_cluster_identity(at_limit_cfg, yaml),
        )

        # Any field 1 char over max_chars is rejected.
        for field in ("project", "cluster", "location"):
            with self.subTest(overlong=field):
                vals = {"project": "p1", "cluster": "c1", "location": "us-central1"}
                vals[field] = "x" * (max_chars + 1)
                cfg = root / f"overlong-{field}.yaml"
                cfg.write_text(
                    f"cluster_identity:\n  project: {vals['project']}\n  cluster: {vals['cluster']}\n  location: {vals['location']}\n",
                    encoding="utf-8",
                )
                self.assertIsNone(AgentAPIProxyHandler._parse_cluster_identity(cfg, yaml))

        # Directory entry count cap on profiles/: at-limit succeeds, over-limit marks unreadable and returns [].
        profiles_dir = root / "profiles"
        for idx in range(3):
            pdir = profiles_dir / f"cluster-proj-p{idx}-us-central1"
            pdir.mkdir(parents=True)
            (pdir / "config.yaml").write_text(
                f"cluster_identity:\n  project: proj\n  cluster: p{idx}\n  location: us-central1\n",
                encoding="utf-8",
            )
            (pdir / "profile.yaml").write_text(f"name: p{idx}\n", encoding="utf-8")
            (pdir / "USER.md").write_text("# user\n", encoding="utf-8")

        with mock.patch.object(credential_proxy, "AGENT_API_MAX_PROFILE_ENTRIES", 3):
            entries, present, unreadable = AgentAPIProxyHandler._inspect_profiles(root)
            self.assertEqual(3, len(entries))
            self.assertEqual(3, len(present))
            self.assertFalse(unreadable)

            # Adding a 4th entry crosses the cap.
            extra_dir = profiles_dir / "cluster-proj-p3-us-central1"
            extra_dir.mkdir(parents=True)
            (extra_dir / "config.yaml").write_text(
                "cluster_identity:\n  project: proj\n  cluster: p3\n  location: us-central1\n",
                encoding="utf-8",
            )
            entries_over, present_over, unreadable_over = AgentAPIProxyHandler._inspect_profiles(root)
            self.assertEqual([], entries_over)
            self.assertEqual(set(), present_over)
            self.assertTrue(unreadable_over)

            with mock.patch.dict(os.environ, {"EVENT_WATCHER_ENABLED": "false"}, clear=False):
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.proxy.server_port}/api/scope",
                    headers={"Authorization": "Bearer external-secret"},
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(200, response.status)
                    data = json.loads(response.read())
            self.assertEqual([], data["profile_identities"])

    def test_open_regular_under_multicomponent_prefix_escape_and_incap_growth_uncached(self):
        import yaml

        root = Path(self.workspace_dir.name)
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(outside, ignore_errors=True))

        # Multi-component regular traversal in _open_regular_under succeeds.
        nested_file = root / "nested" / "sub" / "config.yaml"
        nested_file.parent.mkdir(parents=True)
        nested_file.write_text("ok", encoding="utf-8")
        opened = credential_proxy._open_regular_under(root, ("nested", "sub", "config.yaml"))
        self.assertIsNotNone(opened)
        fd, st = opened
        try:
            self.assertEqual(b"ok", credential_proxy._read_fd_bounded(fd, st, 64))
        finally:
            os.close(fd)

        # Intermediate symlink component inside multi-component traversal is rejected.
        outside_sub = outside / "sub"
        outside_sub.mkdir(parents=True)
        (outside_sub / "config.yaml").write_text("leaked", encoding="utf-8")
        (root / "sym_mid").symlink_to(outside)
        self.assertIsNone(credential_proxy._open_regular_under(root, ("sym_mid", "sub", "config.yaml")))

        # Direct _parse_cluster_identity(..., profiles_dir=...) accepts valid nested paths and rejects escapes.
        profiles_dir = root / "profiles"
        valid_cfg = profiles_dir / "cluster-a" / "config.yaml"
        valid_cfg.parent.mkdir(parents=True)
        valid_cfg.write_text(
            "cluster_identity:\n  project: proj-direct\n  cluster: c-direct\n  location: us-central1\n",
            encoding="utf-8",
        )
        # Sibling directory sharing the "profiles" string prefix must be rejected by base_prefix guard.
        prefix_evil_cfg = root / "profiles-evil" / "cluster-a" / "config.yaml"
        prefix_evil_cfg.parent.mkdir(parents=True)
        prefix_evil_cfg.write_text(
            "cluster_identity:\n  project: proj-evil\n  cluster: evil\n  location: us-east1\n",
            encoding="utf-8",
        )
        dotdot_cfg = profiles_dir / ".." / "profiles-evil" / "cluster-a" / "config.yaml"

        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        self.assertEqual(
            {"project": "proj-direct", "cluster": "c-direct", "location": "us-central1"},
            AgentAPIProxyHandler._parse_cluster_identity(valid_cfg, yaml, profiles_dir=profiles_dir),
        )
        self.assertIsNone(AgentAPIProxyHandler._parse_cluster_identity(prefix_evil_cfg, yaml, profiles_dir=profiles_dir))
        self.assertIsNone(AgentAPIProxyHandler._parse_cluster_identity(dotdot_cfg, yaml, profiles_dir=profiles_dir))

        # Direct _parse_cluster_identity also refuses symlinks inside or outside profiles_dir.
        sym_inside_dir = profiles_dir / "cluster-sym-file"
        sym_inside_dir.mkdir(parents=True)
        sym_inside_cfg = sym_inside_dir / "config.yaml"
        sym_inside_cfg.symlink_to(valid_cfg)
        sym_dir_inside = profiles_dir / "cluster-sym-dir-inside"
        sym_dir_inside.symlink_to(valid_cfg.parent)
        self.assertIsNone(AgentAPIProxyHandler._parse_cluster_identity(sym_inside_cfg, yaml, profiles_dir=profiles_dir))
        self.assertIsNone(
            AgentAPIProxyHandler._parse_cluster_identity(sym_dir_inside / "config.yaml", yaml, profiles_dir=profiles_dir)
        )

        # In-cap growth (len(raw) != stat_res.st_size): returns parsed identity without caching stale st_size.
        growth_cfg = root / "in-cap-growth.yaml"
        growth_cfg.write_text(
            "cluster_identity:\n  project: proj-grow-ok\n  cluster: c-grow\n  location: us-central1\n",
            encoding="utf-8",
        )
        growth_inode = (growth_cfg.stat().st_dev, growth_cfg.stat().st_ino)
        orig_fstat = os.fstat

        def shorter_fstat(target_fd):
            res = orig_fstat(target_fd)
            if (res.st_dev, res.st_ino) == growth_inode:
                fields = list(res)
                fields[6] = 10  # smaller than actual file length, still within max_bytes
                return os.stat_result(fields)
            return res

        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            credential_proxy._PROFILE_IDENTITY_CACHE.clear()

        with (
            mock.patch.object(os, "fstat", shorter_fstat),
            mock.patch.object(yaml, "load", wraps=yaml.load) as spy_load,
        ):
            first = AgentAPIProxyHandler._parse_cluster_identity(growth_cfg, yaml)
            second = AgentAPIProxyHandler._parse_cluster_identity(growth_cfg, yaml)
        self.assertEqual({"project": "proj-grow-ok", "cluster": "c-grow", "location": "us-central1"}, first)
        self.assertEqual(first, second)
        self.assertEqual(2, spy_load.call_count)
        with credential_proxy._PROFILE_IDENTITY_CACHE_LOCK:
            self.assertEqual({}, credential_proxy._PROFILE_IDENTITY_CACHE)


# The idle timeout the door's slot test arms. That test connects a second peer
# only after _RESET_SETTLE_SECONDS, so its window has to outlast the settle by
# a wide margin: at an idle equal to the settle, the silent connection could be
# closed first and the second peer admitted in its place, held for a request
# it never sends, and closed unanswered, where the test expects the cap's 503.
_DOOR_IDLE_SECONDS = 4 * _RESET_SETTLE_SECONDS


class ApiRelayOverTheSocketTest(unittest.TestCase):
    """The read-only Cloud API relay, driven over a real socket.

    A fake upstream stands in for monitoring.googleapis.com and records what
    reached it, so every property the design's security review claims is
    checked at the edge: which headers leave the broker, which query keys do
    not, which callers are turned away, and what the audit trail says about
    each. `GoogleApiRelay.fetch` runs for real; only the connection is pointed
    at the fake and the token is fixed.
    """

    CALLER = "system:serviceaccount:kubeagents-system:kubeagents-platform-agent-shell"
    ALLOWED = "/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries"
    # The audit records' broker_pod is the host name, so a fixed one keeps the
    # "project not in the record" checks off whatever host runs them (#8298).
    BROKER_POD = "broker-test-0"

    def setUp(self):
        broker_pod = mock.patch.object(credential_proxy, "_broker_pod", return_value=self.BROKER_POD)
        broker_pod.start()
        self.addCleanup(broker_pod.stop)
        owner = self
        self.upstream_requests = []
        self.upstream_bodies = []
        self.reply = {"status": 200, "content_type": "application/json; charset=UTF-8",
                      "body": b'{"timeSeries":[]}', "headers": {}, "delay": 0.0,
                      # (pieces, seconds between them): send the body a piece at
                      # a time, flushing each, for the deadline tests.
                      "trickle": None,
                      # Announce the full Content-Length, send this many bytes,
                      # then close the connection.
                      "truncate_to": None,
                      # Write this exact byte string as the whole response and
                      # close, for responses BaseHTTPRequestHandler cannot frame.
                      "raw": None}

        class UpstreamHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802
                owner.upstream_requests.append((self.path, dict(self.headers)))
                reply = owner.reply
                time.sleep(reply["delay"])
                try:
                    if reply["raw"] is not None:
                        self.wfile.write(reply["raw"])
                        self.wfile.flush()
                        self.close_connection = True
                        return
                    self.send_response(reply["status"])
                    if reply["content_type"]:
                        self.send_header("Content-Type", reply["content_type"])
                    for name, value in reply["headers"].items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(reply["body"])))
                    self.end_headers()
                    if reply["truncate_to"] is not None:
                        self.wfile.write(reply["body"][: reply["truncate_to"]])
                        self.wfile.flush()
                        self.close_connection = True
                    elif reply["trickle"] is None:
                        self.wfile.write(reply["body"])
                    else:
                        pieces, gap = reply["trickle"]
                        for piece in pieces:
                            self.wfile.write(piece)
                            self.wfile.flush()
                            time.sleep(gap)
                except OSError:
                    # The broker gave up on us (the deadline test); nothing to report.
                    pass

            def do_POST(self):  # noqa: N802
                owner.upstream_bodies.append(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                self.do_GET()

            def log_message(self, _message, *_args):
                return

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        threading.Thread(target=self.upstream.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)

        class FakeRelay(credential_proxy.GoogleApiRelay):
            """The real fetch over a plain connection to the fake upstream."""

            def __init__(self, port):
                super().__init__()
                self.port = port
                self.hosts = []

            def authorization_header(self):
                return "Bearer broker-token"

            def connection(self, host):
                self.hosts.append(host)
                return http.client.HTTPConnection(
                    "127.0.0.1", self.port, timeout=credential_proxy.API_RELAY_CONNECT_TIMEOUT_S
                )

        self.relay = FakeRelay(self.upstream.server_address[1])

        for attribute in ("api_relay", "authenticator", "policy", "executor",
                          "max_request_bytes", "enforce_read_only"):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        CredentialProxyHandler.api_relay = self.relay
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        # Above _BODY_LARGER_THAN_SOCKET_BUFFERS, so the refused-POST drain test
        # exercises a body the drain actually reads rather than declines.
        CredentialProxyHandler.max_request_bytes = 16 << 20
        CredentialProxyHandler.enforce_read_only = True

        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                "kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL,
                "kubeagents-credential-proxy-chat": credential_proxy.CALLER_ROLE_CHAT,
            },
            allowed_callers=frozenset({self.CALLER}),
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )
        roles = {
            "shell-token": credential_proxy.CALLER_ROLE_SHELL,
            "chat-token": credential_proxy.CALLER_ROLE_CHAT,
            "session-token": credential_proxy.CALLER_ROLE_SESSION,
        }
        caller = self.CALLER

        def fake_review(token):
            if token not in roles:
                raise credential_proxy.AuthenticationError("not our token")
            return credential_proxy.Principal(workload=caller, uid="sa-uid", role=roles[token])

        authenticator._review = fake_review
        CredentialProxyHandler.authenticator = authenticator

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def _request(self, path, token="shell-token", method="GET", headers=None, body=None):
        # http.client rather than urllib: the request target goes on the wire
        # exactly as written, which is what the normal-form tests need.
        sent = dict(headers or {})
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=10
        )
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def _raw(self, target: bytes, token=b"shell-token"):
        """Send a request line as bytes; for targets http.client itself refuses to send."""
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
            sock.sendall(
                b"GET " + target + b" HTTP/1.1\r\nHost: broker\r\n"
                b"Authorization: Bearer " + token + b"\r\n\r\n"
            )
            response = http.client.HTTPResponse(sock)
            response.begin()
            return response.status, dict(response.getheaders()), response.read()

    def _json_request(self, *args, **kwargs):
        status, headers, body = self._request(*args, **kwargs)
        return status, headers, json.loads(body)

    def _exclude(self, project, location, cluster):
        """Point the handler's exclusions at a scope file that excludes one cluster."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        scope = directory / "scope.json"
        scope.write_text(json.dumps({"exclude": {"clusters": [
            {"projectId": project, "location": location, "clusterName": cluster}]}}), encoding="utf-8")
        self.addCleanup(
            self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("exclusions"),
        )
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(path=lambda: str(scope))

    EXCLUDABLE_GET = "/v1/gcp/container.googleapis.com/v1/projects/acme-prod/locations/us-central1/clusters/{name}"
    CHECK_HEADERS = {credential_proxy.GET_CREDENTIALS_CHECK_HEADER: "1"}

    def test_the_get_credentials_check_is_refused_for_an_excluded_cluster(self):
        # The shim then sends get-credentials to /v1/exec, whose own
        # excluded-cluster refusal answers (#5305); nothing reaches GKE here.
        self._exclude("acme-prod", "us-central1", "secret-cluster")
        self.reply["body"] = b'{"name":"secret-cluster","location":"us-central1","status":"RUNNING"}'
        status, _, body = self._json_request(self.EXCLUDABLE_GET.format(name="secret-cluster"), headers=self.CHECK_HEADERS)
        self.assertEqual(403, status)
        self.assertEqual(scope_exclude.RULE_EXCLUDED_CLUSTER, body["rule"])
        self.assertEqual([], self.upstream_requests)

    def test_without_the_check_header_an_excluded_clusters_read_is_unchanged(self):
        # #5305 keeps control-plane reads allowed: the reconcile's existence
        # check sends no header and is answered as before.
        self._exclude("acme-prod", "us-central1", "secret-cluster")
        self.reply["body"] = b'{"name":"secret-cluster","location":"us-central1","status":"RUNNING"}'
        status, _, _ = self._request(self.EXCLUDABLE_GET.format(name="secret-cluster"))
        self.assertEqual(200, status)
        self.assertEqual(1, len(self.upstream_requests))

    def test_the_get_credentials_check_is_refused_for_a_held_cluster(self):
        # spec.hold answers on the same route, under its own rule, and
        # the cluster's describe without the header stays a control-plane read.
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        (directory / "scope.json").write_text("{}", encoding="utf-8")
        (directory / "hold.json").write_text(json.dumps({"clusters": [
            {"projectId": "acme-prod", "location": "us-central1", "clusterName": "paused"}], "reason": "INC-9"}),
            encoding="utf-8")
        self.addCleanup(
            self._restore, "exclusions", "exclusions" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("exclusions"),
        )
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: str(directory / "scope.json"),
            holds=scope_exclude.Holds(path=lambda: str(directory / "hold.json")),
        )
        self.reply["body"] = b'{"name":"paused","location":"us-central1","status":"RUNNING"}'
        status, _, body = self._json_request(self.EXCLUDABLE_GET.format(name="paused"), headers=self.CHECK_HEADERS)
        self.assertEqual(403, status)
        self.assertEqual(scope_exclude.RULE_HELD_CLUSTER, body["rule"])
        self.assertIn("INC-9", body["message"])
        self.assertEqual([], self.upstream_requests)
        status, _, _ = self._request(self.EXCLUDABLE_GET.format(name="paused"))
        self.assertEqual(200, status)

    def test_the_check_header_leaves_a_cluster_that_is_not_excluded_alone(self):
        self._exclude("acme-prod", "us-central1", "secret-cluster")
        self.reply["body"] = b'{"name":"ka-a","location":"us-central1","status":"RUNNING"}'
        status, _, _ = self._request(self.EXCLUDABLE_GET.format(name="ka-a"), headers=self.CHECK_HEADERS)
        self.assertEqual(200, status)
        self.assertEqual(1, len(self.upstream_requests))
        # The header is the broker's to read, not the upstream's: the relay
        # sends exactly its own two headers.
        self.assertNotIn(credential_proxy.GET_CREDENTIALS_CHECK_HEADER, self.upstream_requests[0][1])

    def test_the_shim_and_the_broker_name_the_check_header_alike(self):
        self.assertEqual(
            credential_proxy_client.GET_CREDENTIALS_CHECK_HEADER, credential_proxy.GET_CREDENTIALS_CHECK_HEADER
        )

    def test_a_get_carrying_a_body_on_a_direct_write_route_announces_its_close(self):
        # The passthrough and the MCP 405 write their response without _json.
        # A GET drains nothing, so a body on it is unread when the response is
        # written; the response itself must say `Connection: close`, as the
        # close is otherwise found by the peer after it has taken the framed
        # response as a reusable connection.
        body = b'{"unread":true}'
        for label, target, token in (
            ("passthrough", self.ALLOWED.encode("ascii"), b"shell-token"),
            ("mcp 405", b"/v1/mcp/some-server", b"chat-token"),
        ):
            with self.subTest(label), socket.create_connection(
                ("127.0.0.1", self.server.server_address[1]), timeout=_CLOSE_WAIT_SECONDS
            ) as sock:
                sock.sendall(
                    b"GET " + target + b" HTTP/1.1\r\nHost: broker\r\n"
                    b"Authorization: Bearer " + token + b"\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
                )
                response = http.client.HTTPResponse(sock)
                response.begin()
                response.read()
                self.assertEqual(200 if label == "passthrough" else 405, response.status)
                self.assertEqual("close", (response.getheader("Connection") or "").lower(), response.getheaders())
                self.assertEqual(b"", sock.recv(1), "the connection stayed open")

    # -- the happy path --------------------------------------------------

    def test_a_permitted_read_reaches_the_upstream_with_exactly_two_headers(self):
        query = (
            "filter=metric.type%3D%22kubernetes.io%2Fcontainer%2Fcpu%2Fcore_usage_time%22"
            "&interval.startTime=2026-09-08T00%3A00%3A00Z&key=AIzaFAKE&access_token=x"
            "&oauth_token=y&bearer_token=z&pageSize=1000"
        )
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, body = self._request(
                f"{self.ALLOWED}?{query}",
                headers={"X-Goog-User-Project": "someone-else", "Accept": "text/plain",
                         "Cookie": "session=1"},
            )
        self.assertEqual(200, status)
        self.assertEqual(b'{"timeSeries":[]}', body)
        self.assertEqual("application/json; charset=UTF-8", headers["Content-Type"])

        self.assertEqual(["monitoring.googleapis.com"], self.relay.hosts)
        self.assertEqual(1, len(self.upstream_requests))
        path, upstream_headers = self.upstream_requests[0]
        # The three credential keys are gone; every other pair is byte-for-byte.
        self.assertEqual(
            "/v3/projects/kagents-dev/timeSeries"
            "?filter=metric.type%3D%22kubernetes.io%2Fcontainer%2Fcpu%2Fcore_usage_time%22"
            "&interval.startTime=2026-09-08T00%3A00%3A00Z&pageSize=1000",
            path,
        )
        self.assertEqual(
            {"Host", "Authorization", "Accept"},
            set(upstream_headers),
            "the upstream request carries the broker's two headers and Host, nothing else",
        )
        self.assertEqual("Bearer broker-token", upstream_headers["Authorization"])
        self.assertEqual("application/json", upstream_headers["Accept"])

        lines = [record.getMessage() for record in logs.records]
        opened = [line for line in lines if line.startswith("api request_id=")]
        self.assertEqual(1, len(opened))
        self.assertIn(f"principal={self.CALLER}", opened[0])
        self.assertIn(" host=monitoring.googleapis.com path=v3/projects/kagents-dev/timeSeries", opened[0])
        forwarded = [line for line in lines if line.startswith("api forwarded request_id=")]
        self.assertEqual(1, len(forwarded))
        self.assertIn(" host=monitoring.googleapis.com status=200 bytes=17 duration_ms=", forwarded[0])
        request_id = opened[0].split()[1]
        self.assertIn(request_id, forwarded[0], "the two lines share one request id")

    def test_a_credential_key_in_another_form_does_not_reach_the_upstream(self):
        # In another letter case, and after a `;`: the forms that the profile
        # check reads (strip_credential_query_keys).
        # Not from the environment of the machine that runs the test.
        self.addCleanup(
            self._restore, "universe_domain", "universe_domain" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("universe_domain"),
        )
        CredentialProxyHandler.universe_domain = credential_proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
        status, _, _ = self._request(
            f"{self.ALLOWED}?pageSize=5;KEY=AIzaFAKE&Access_Token=x&filter=a;oauth_token=y;view=FULL&BEARER_TOKEN=z"
        )
        self.assertEqual(200, status)
        self.assertEqual(1, len(self.upstream_requests))
        path, _ = self.upstream_requests[0]
        self.assertEqual("/v3/projects/kagents-dev/timeSeries?pageSize=5&filter=a;view=FULL", path)
        # Behind leading byte order marks (api_relay_query_key), and in the `$` spelling.
        status, _, _ = self._request(
            f"{self.ALLOWED}?pageSize=5&%EF%BB%BFkey=AIzaFAKE&$access_token=x;%EF%BB%BF%EF%BB%BFOAUTH_TOKEN=y"
            "&%EF%BB%BF%24bearer_token=z&%EF%BB%BFfilter=a"
        )
        self.assertEqual(200, status)
        self.assertEqual(2, len(self.upstream_requests))
        path, _ = self.upstream_requests[1]
        self.assertEqual("/v3/projects/kagents-dev/timeSeries?pageSize=5&%EF%BB%BFfilter=a", path)

    def test_the_upstream_status_and_body_come_back_unchanged(self):
        for status, content_type, body in (
            (403, "application/json; charset=UTF-8", b'{"error":{"code":403,"status":"PERMISSION_DENIED"}}'),
            (429, "application/json", b'{"error":{"code":429}}'),
            (404, "text/html", b"<html>gone</html>"),
        ):
            with self.subTest(status=status):
                self.reply.update(status=status, content_type=content_type, body=body)
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    got_status, headers, got_body = self._request(self.ALLOWED)
                self.assertEqual(status, got_status)
                self.assertEqual(content_type, headers["Content-Type"])
                self.assertEqual(body, got_body)
                self.assertTrue(
                    any(f"api forwarded request_id=" in r.getMessage() and f"status={status}" in r.getMessage()
                        for r in logs.records)
                )

    def test_a_close_delimited_upstream_response_is_relayed_in_full(self):
        # getresponse() sets connection.sock to None when the upstream says
        # Connection: close; the body is still readable through the response's
        # own handle. Re-arming the deadline on connection.sock raised
        # AttributeError on the first read, which no clause caught: a
        # traceback, no response, and a request line with no verdict.
        body = b'{"timeSeries":[' + b"x" * 200_000 + b"]}"
        self.reply.update(body=body, headers={"Connection": "close"})
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, got = self._request(self.ALLOWED)
        self.assertEqual(200, status)
        self.assertEqual(body, got)
        self.assertEqual("application/json; charset=UTF-8", headers["Content-Type"])
        lines = [r.getMessage() for r in logs.records if r.getMessage().startswith("api ")]
        self.assertEqual(2, len(lines), lines)
        self.assertTrue(lines[1].startswith("api forwarded request_id="), lines[1])
        self.assertIn(f" status=200 bytes={len(body)} ", lines[1])

    def test_an_http10_upstream_without_content_length_is_read_to_eof(self):
        body = b'{"metricDescriptors":[' + b"y" * 70_000 + b"]}"
        self.reply.update(raw=b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n" + body)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, got = self._request(self.ALLOWED)
        self.assertEqual(200, status)
        self.assertEqual(body, got)
        self.assertEqual("application/json", headers["Content-Type"])
        lines = [r.getMessage() for r in logs.records if r.getMessage().startswith("api ")]
        self.assertEqual(2, len(lines), lines)
        self.assertTrue(lines[1].startswith("api forwarded request_id="), lines[1])

    def test_a_front_end_414_with_connection_close_passes_through(self):
        self.reply.update(status=414, content_type="text/html; charset=UTF-8",
                          body=b"<html>414 Request-URI Too Large</html>",
                          headers={"Connection": "close"})
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, got = self._request(self.ALLOWED)
        self.assertEqual(414, status)
        self.assertEqual(b"<html>414 Request-URI Too Large</html>", got)
        self.assertEqual("text/html; charset=UTF-8", headers["Content-Type"])
        self.assertTrue(any("api forwarded request_id=" in r.getMessage() and "status=414" in r.getMessage()
                            for r in logs.records))

    def test_a_query_over_the_length_cap_never_leaves_the_broker(self):
        cap = credential_proxy.API_RELAY_MAX_QUERY_BYTES
        over = "filter=" + "a" * (cap - len("filter=") + 1)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._json_request(f"{self.ALLOWED}?{over}")
        self.assertEqual(400, status)
        self.assertEqual("API_RELAY_BAD_QUERY", payload["code"])
        self.assertIn(str(cap), payload["error"])
        self.assertEqual([], self.upstream_requests)
        self.assertTrue(any("api rejected request_id=" in r.getMessage() and "code=API_RELAY_BAD_QUERY" in r.getMessage()
                            for r in logs.records))
        # Exactly at the cap is forwarded.
        at_cap = "filter=" + "a" * (cap - len("filter="))
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, _ = self._request(f"{self.ALLOWED}?{at_cap}")
        self.assertEqual(200, status)
        self.assertEqual(1, len(self.upstream_requests))
        self.assertEqual(f"/v3/projects/kagents-dev/timeSeries?{at_cap}", self.upstream_requests[0][0])

    def test_the_answer_object_names_the_content_coding_of_the_upstream(self):
        # `identity` and an empty header name no coding; the names are lower-cased.
        for header, named in (
            (None, ""), ("", ""), ("identity", ""), ("Identity", ""), ("gzip", "gzip"), ("GZIP", "gzip"),
            ("gzip, identity", "gzip"), ("deflate, gzip", "deflate,gzip"),
        ):
            with self.subTest(header=header):
                self.reply["headers"] = {} if header is None else {"Content-Encoding": header}
                answer = self.relay.fetch(
                    "monitoring.googleapis.com", "/v3/projects/kagents-dev/timeSeries", "Bearer broker-token"
                )
                self.assertEqual((named, b'{"timeSeries":[]}'), (answer.content_coding, answer.body))

    def test_an_answer_in_a_content_coding_reaches_the_shell_role_as_it_came(self):
        # The relay decodes nothing. The shell is no caller of
        # REDACTED_OUTPUT_ROLES: its status, headers and bytes are as before.
        coded = gzip.compress(b'{"timeSeries":[]}')
        self.reply.update(body=coded, headers={"Content-Encoding": "gzip"})
        status, headers, body = self._request(self.ALLOWED)
        self.assertEqual((200, coded), (status, body))
        self.assertEqual("application/json; charset=UTF-8", headers["Content-Type"])
        self.assertNotIn("Content-Encoding", headers)

    def test_an_upstream_response_with_no_content_type_still_passes(self):
        self.reply.update(content_type="", body=b"raw")
        status, headers, body = self._request(self.ALLOWED)
        self.assertEqual(200, status)
        self.assertEqual(b"raw", body)
        self.assertNotIn("Content-Type", headers)

    # -- who may call ----------------------------------------------------

    def test_the_route_demands_the_shell_or_the_profile_role(self):
        # Through the constant as well as the literal path: required_roles()
        # answers () on a miss and the role check then admits everyone, so
        # the table entry has to be spelled from the same constant the
        # dispatch uses.
        for path in (self.ALLOWED, credential_proxy.API_RELAY_PREFIX + "x"):
            with self.subTest(path=path):
                self.assertEqual(
                    (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_PROFILE),
                    credential_proxy.required_roles(path),
                )
        self.assertEqual("/v1/gcp/", credential_proxy.API_RELAY_PREFIX)

    def test_the_chat_gateway_is_refused_before_anything_is_read(self):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, _, payload = self._json_request(self.ALLOWED, token="chat-token")
        self.assertEqual(403, status)
        self.assertEqual("CALLER_ROLE_FORBIDDEN", payload["code"])
        self.assertEqual([], self.upstream_requests)
        self.assertFalse(any("api request_id=" in r.getMessage() for r in logs.records),
                         "a caller the role table turns away never opens an api line")

    # -- the GKE cluster routes (#3703): projected, shell only ------------

    CLUSTER_GET = "/v1/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-central1-a/clusters/seeded-a"
    CLUSTER_LIST = "/v1/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/-/clusters"
    CREDENTIAL_MASTER_AUTH = {"clusterCaCertificate": "Q0E=", "fieldOne": "REDACTED-TEST-VALUE-1",
                              "fieldTwo": "REDACTED-TEST-VALUE-2", "fieldThree": "REDACTED-TEST-VALUE-3",
                              "fieldFour": "REDACTED-TEST-VALUE-4"}

    def _cluster(self, name):
        return {"name": name, "location": "us-central1-a", "status": "RUNNING", "id": "abc123",
                "endpoint": "34.1.2.3", "masterAuth": dict(self.CREDENTIAL_MASTER_AUTH),
                "nodePools": [{"name": "default-pool"}]}

    def test_a_cluster_get_comes_back_projected_with_no_master_auth(self):
        self.reply.update(body=json.dumps(self._cluster("seeded-a")).encode())
        status, _, body = self._request(self.CLUSTER_GET)
        self.assertEqual(200, status)
        self.assertEqual({"name": "seeded-a", "location": "us-central1-a", "status": "RUNNING", "id": "abc123"},
                         json.loads(body))
        for secret in (b"REDACTED-TEST-VALUE", b"masterAuth"):
            self.assertNotIn(secret, body)
        self.assertEqual(
            [f"/v1/projects/kagents-dev/locations/us-central1-a/clusters/seeded-a?fields={api_policy.GKE_CLUSTER_GET_UPSTREAM_FIELDS}"],
            [req[0] for req in self.upstream_requests],
        )

    def test_a_cluster_list_comes_back_projected_per_item_and_keeps_missing_zones(self):
        self.reply.update(body=json.dumps({"clusters": [self._cluster("a"), self._cluster("b")],
                                           "missingZones": ["us-east1-b"]}).encode())
        status, _, body = self._request(self.CLUSTER_LIST + "?$fields=*&fields=clusters(nodePools)")
        self.assertEqual(200, status)
        got = json.loads(body)
        self.assertEqual(["a", "b"], [c["name"] for c in got["clusters"]])
        self.assertEqual(["us-east1-b"], got["missingZones"])
        for secret in (b"REDACTED-TEST-VALUE", b"masterAuth", b"34.1.2.3"):
            self.assertNotIn(secret, body)
        self.assertEqual(
            [f"/v1/projects/kagents-dev/locations/-/clusters?fields={api_policy.GKE_CLUSTER_LIST_UPSTREAM_FIELDS}"],
            [req[0] for req in self.upstream_requests],
        )

    def test_a_cluster_answer_the_projection_cannot_read_is_502_not_relayed(self):
        self.reply.update(body=b"[" + json.dumps(self.CREDENTIAL_MASTER_AUTH).encode() + b"]")
        status, _, payload = self._json_request(self.CLUSTER_GET)
        self.assertEqual(502, status)
        self.assertEqual("UPSTREAM_UNEXPECTED", payload["code"])
        self.assertNotIn("REDACTED-TEST-VALUE", json.dumps(payload))

    def test_a_cluster_not_found_passes_through_for_the_reconcile_to_read(self):
        not_found = b'{"error":{"code":404,"message":"Not found: cluster seeded-z","status":"NOT_FOUND"}}'
        self.reply.update(status=404, body=not_found)
        status, _, body = self._request(self.CLUSTER_GET)
        self.assertEqual((404, not_found), (status, body))

    def test_the_cluster_routes_refuse_the_chat_and_session_roles(self):
        for path in (self.CLUSTER_GET, self.CLUSTER_LIST):
            for role in (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_SESSION):
                with self.subTest(path=path, role=role):
                    self.assertNotIn(role, credential_proxy.required_roles(path))
            for token in ("chat-token", "session-token"):
                with self.subTest(path=path, token=token):
                    status, _, payload = self._json_request(path, token=token)
                    self.assertEqual((403, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))
        self.assertEqual([], self.upstream_requests)

    def test_an_unauthenticated_caller_is_401(self):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, _, payload = self._json_request(self.ALLOWED, token=None)
        self.assertEqual(401, status)
        self.assertEqual([], self.upstream_requests)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, _, _ = self._json_request(self.ALLOWED, token="forged")
        self.assertEqual(401, status)
        self.assertEqual([], self.upstream_requests)

    # -- normal form -----------------------------------------------------

    def test_a_path_not_in_normal_form_is_400_and_names_the_reason(self):
        PATH, HOST, QUERY = "API_RELAY_BAD_PATH", "API_RELAY_BAD_HOST", "API_RELAY_BAD_QUERY"
        cases = (
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/../other/timeSeries", PATH, "`..`"),
            ("/v1/gcp/monitoring.googleapis.com/v3//projects/kagents-dev/timeSeries", PATH, "empty"),
            ("/v1/gcp/monitoring.googleapis.com/v3/./projects/kagents-dev/timeSeries", PATH, "`.`"),
            ("/v1/gcp/monitoring.googleapis.com/v3%2Fprojects/kagents-dev/timeSeries", PATH, "percent-encoded slash"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries%2f", PATH, "percent-encoded slash"),
            ("/v1/gcp/https://monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries", HOST, "scheme"),
            ("/v1/gcp/monitoring.googleapis.com:443/v3/projects/kagents-dev/timeSeries", HOST, "port"),
            ("/v1/gcp/user@monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries", HOST, "user info"),
            ("/v1/gcp/Monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries", HOST, "lower-case"),
            ("/v1/gcp/monitoring%2egoogleapis.com/v3/projects/kagents-dev/timeSeries", HOST, "encoding"),
            ("/v1/gcp//v3/projects/kagents-dev/timeSeries", HOST, "no upstream host"),
            ("/v1/gcp/", HOST, "no upstream host"),
            ("/v1/gcp/monitoring.googleapis.com", PATH, "no API path"),
            ("/v1/gcp/monitoring.googleapis.com/", PATH, "no API path"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?filter=%zz", QUERY, "percent-escapes"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?filter=a%2", QUERY, "percent-escapes"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?a={b}", QUERY, "query characters"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?a=\\b", QUERY, "query characters"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?a=b|c", QUERY, "query characters"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?a=%22b%22&c=\"d\"", QUERY, "query characters"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?a=<b>", QUERY, "query characters"),
            ("/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries?a=b^c", QUERY, "query characters"),
        )
        for path, code, reason in cases:
            with self.subTest(path=path):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, payload = self._json_request(path)
                self.assertEqual(400, status)
                self.assertEqual(code, payload["code"])
                self.assertIn(reason, payload["error"])
                self.assertEqual([], self.upstream_requests)
                lines = [r.getMessage() for r in logs.records]
                self.assertTrue(any(line.startswith("api request_id=") for line in lines))
                rejected = [line for line in lines if line.startswith("api rejected request_id=")]
                self.assertEqual(1, len(rejected))
                self.assertIn(f" code={code} reason=", rejected[0])

    def test_brackets_in_the_query_are_forwarded_byte_for_byte(self):
        # `[` and `]` are RFC 3986 gen-delims, but http.client sends them raw
        # and Google accepts them; the Managed Prometheus routes need them
        # (`match[]=`, and `[5m]` in every range vector), and `requests` and
        # `curl -g` leave them unquoted. An earlier shape refused them, which
        # refused the routes.
        prometheus = "/v1/gcp/monitoring.googleapis.com/v1/projects/kagents-dev/location/global/prometheus/api/v1"
        for path, upstream_target in (
            (f"{prometheus}/series?match[]=up&match[]=node_cpu_seconds_total",
             "/v1/projects/kagents-dev/location/global/prometheus/api/v1/series?match[]=up&match[]=node_cpu_seconds_total"),
            (f"{prometheus}/query?query=rate(container_cpu_usage_seconds_total[5m])",
             "/v1/projects/kagents-dev/location/global/prometheus/api/v1/query?query=rate(container_cpu_usage_seconds_total[5m])"),
            (f"{prometheus}/query?query=up[5m]",
             "/v1/projects/kagents-dev/location/global/prometheus/api/v1/query?query=up[5m]"),
            (f"{self.ALLOWED}?a=[b]", "/v3/projects/kagents-dev/timeSeries?a=[b]"),
        ):
            with self.subTest(path=path):
                self.upstream_requests.clear()
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, _ = self._request(path)
                self.assertEqual(200, status)
                self.assertEqual([upstream_target], [p for p, _ in self.upstream_requests])
                self.assertTrue(any(r.getMessage().startswith("api forwarded request_id=") for r in logs.records))

    def test_a_query_byte_http_client_cannot_send_is_400_not_a_dropped_connection(self):
        # http.client's own client side refuses these targets, so they go on
        # the wire raw. Before the query check, a raw UTF-8 byte reached
        # putrequest as UnicodeEncodeError -- a ValueError neither except
        # clause caught -- and the caller read zero bytes while the log held a
        # request line with no verdict; a DEL reached it as InvalidURL and was
        # misreported as an unreachable upstream.
        allowed = self.ALLOWED.encode()
        for suffix in (b"?filter=caf\xc3\xa9", b"?filter=\xff", b"?filter=a\x7fb", b"?filter=a\x01b"):
            with self.subTest(suffix=suffix):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, headers, body = self._raw(allowed + suffix)
                self.assertEqual(400, status)
                payload = json.loads(body)
                self.assertEqual("API_RELAY_BAD_QUERY", payload["code"])
                self.assertEqual([], self.upstream_requests)
                self.assertEqual([], self.relay.hosts)
                lines = [r.getMessage() for r in logs.records]
                self.assertTrue(any(line.startswith("api rejected request_id=") and "code=API_RELAY_BAD_QUERY" in line
                                    for line in lines))

    def test_a_value_error_from_the_upstream_request_line_is_still_a_400(self):
        # The second line of defence: if a target ever reaches fetch that
        # http.client will not send, the answer is the same 400, not a
        # traceback on the server and a reset on the client.
        def raising_fetch(host, target, authorization):
            raise UnicodeEncodeError("ascii", "\xe9", 0, 1, "ordinal not in range(128)")

        self.relay.fetch = raising_fetch
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(400, status)
        self.assertEqual("API_RELAY_BAD_QUERY", payload["code"])
        self.assertTrue(any("api rejected request_id=" in r.getMessage() and "reason=UnicodeEncodeError" in r.getMessage()
                            for r in logs.records))

        def raising_invalid_url(host, target, authorization):
            raise http.client.InvalidURL("URL can't contain control characters")

        self.relay.fetch = raising_invalid_url
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(400, status)
        self.assertEqual("API_RELAY_BAD_QUERY", payload["code"])

    # -- the policy, over the wire ---------------------------------------

    def test_a_policy_refusal_is_403_in_the_exec_shape_with_its_audit_line(self):
        cases = (
            ("GET", "/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/alertPolicies", "gcp.api.path"),
            ("GET", "/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries/x", "gcp.api.path"),
            ("GET", "/v1/gcp/iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/x:generateAccessToken",
             "gcp.api.host-refused"),
            ("GET", "/v1/gcp/metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
             "gcp.api.host-refused"),
            ("GET", "/v1/gcp/logging.googleapis.com/v2/entries", "gcp.api.path"),
            ("GET", "/v1/gcp/logging.googleapis.com/v2/entries:list", "gcp.api.path"),
            ("POST", "/v1/gcp/logging.googleapis.com/v2/entries:write", "gcp.api.method"),
            ("POST", "/v1/gcp/logging.googleapis.com/v2/projects/kagents-dev/sinks", "gcp.api.method"),
            ("GET", "/v1/gcp/evil.example.com/anything", "gcp.api.host"),
            ("POST", self.ALLOWED, "gcp.api.method"),
            ("POST", "/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries:query", "gcp.api.method"),
        )
        for method, path, rule in cases:
            with self.subTest(method=method, path=path):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, payload = self._json_request(path, method=method)
                self.assertEqual(403, status)
                self.assertEqual(
                    {"status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "rule": rule},
                    {key: payload[key] for key in ("status", "code", "rule")},
                )
                self.assertTrue(payload["message"])
                self.assertEqual([], self.upstream_requests)
                self.assertEqual([], self.relay.hosts, "a refused request never opens a connection")
                lines = [r.getMessage() for r in logs.records]
                self.assertTrue(any(line.startswith("api request_id=") for line in lines))
                blocked = [line for line in lines if line.startswith("api blocked request_id=")]
                self.assertEqual(1, len(blocked))
                self.assertTrue(blocked[0].endswith(f" rule={rule}"), blocked[0])

    def test_a_refused_post_with_a_large_body_still_receives_its_403(self):
        # A body larger than the socket buffers is still being written when
        # the handler answers; closing on it sends a reset that swallows the
        # response unless the body is drained first.
        body = b"x" * _BODY_LARGER_THAN_SOCKET_BUFFERS
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, _, payload = self._json_request(
                self.ALLOWED, method="POST", body=body,
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(403, status)
        self.assertEqual("gcp.api.method", payload["rule"])
        self.assertEqual([], self.upstream_requests)

    # -- the upstream misbehaving ----------------------------------------

    def test_a_body_one_byte_over_the_cap_is_502(self):
        cap = 4096
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_RESPONSE_BYTES", cap):
            self.reply.update(body=b"x" * (cap + 1))
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                status, _, payload = self._json_request(self.ALLOWED)
            self.assertEqual(502, status)
            self.assertEqual("UPSTREAM_RESPONSE_TOO_LARGE", payload["code"])
            self.assertIn("pageSize", payload["error"])
            self.assertTrue(any("api response too large request_id=" in r.getMessage() for r in logs.records))

            self.reply.update(body=b"x" * cap)
            status, _, body = self._request(self.ALLOWED)
            self.assertEqual(200, status)
            self.assertEqual(cap, len(body), "a body exactly at the cap passes")

    def test_a_redirect_is_not_followed(self):
        self.reply.update(status=302, content_type="text/html", body=b"",
                          headers={"Location": "https://evil.example/collect"})
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, headers, payload = self._json_request(self.ALLOWED)
        self.assertEqual(502, status)
        self.assertEqual("UPSTREAM_REDIRECTED", payload["code"])
        self.assertNotIn("Location", headers)
        self.assertEqual(1, len(self.upstream_requests), "one request, no follow")
        self.assertEqual(["monitoring.googleapis.com"], self.relay.hosts)
        self.assertTrue(any("api redirect refused request_id=" in r.getMessage() and "status=302" in r.getMessage()
                            for r in logs.records))

    def test_an_upstream_that_outlives_the_deadline_is_504(self):
        self.reply.update(delay=2.0)
        with mock.patch.object(credential_proxy, "API_RELAY_DEADLINE_S", 0.3):
            started = time.monotonic()
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(504, status)
        self.assertEqual("UPSTREAM_TIMEOUT", payload["code"])
        self.assertLess(time.monotonic() - started, 1.5, "the deadline, not the upstream, ended the wait")
        self.assertTrue(any("api upstream timeout request_id=" in r.getMessage() for r in logs.records))
        self.assertEqual("failed", self._audits(logs)[-1]["status"])

    def test_a_connect_that_hangs_is_502_naming_the_connect_timeout(self):
        # A dropped SYN raises TimeoutError from connect() after the connect
        # timeout. That is "unreachable", not the read deadline, and the log
        # names the timeout that fired.
        class HangingConnection(http.client.HTTPConnection):
            def connect(self):
                raise TimeoutError("timed out")

        self.relay.connection = lambda host: HangingConnection("127.0.0.1", self.relay.port, timeout=1)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(502, status)
        self.assertEqual("UPSTREAM_UNAVAILABLE", payload["code"])
        connect_lines = [r.getMessage() for r in logs.records
                         if r.getMessage().startswith("api upstream connect timeout request_id=")]
        self.assertEqual(1, len(connect_lines))
        self.assertIn(f"connect_timeout_s={credential_proxy.API_RELAY_CONNECT_TIMEOUT_S}", connect_lines[0])
        self.assertFalse(any("deadline_s=" in r.getMessage() for r in logs.records))
        self.assertEqual("failed", self._audits(logs)[-1]["status"])

    def test_a_trickling_upstream_is_cut_at_the_deadline_not_at_the_end_of_the_body(self):
        # Ten pieces, 0.2 s apart: two seconds of body. With read(n) each
        # recv re-armed the socket timeout, so the whole body arrived and the
        # deadline never fired; with read1 the deadline is checked per recv.
        pieces = [b"x" * 1024] * 10
        self.reply.update(body=b"".join(pieces), trickle=(pieces, 0.2))
        with mock.patch.object(credential_proxy, "API_RELAY_DEADLINE_S", 0.5):
            started = time.monotonic()
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, _, payload = self._json_request(self.ALLOWED)
            elapsed = time.monotonic() - started
        self.assertEqual(504, status)
        self.assertEqual("UPSTREAM_TIMEOUT", payload["code"])
        self.assertLess(elapsed, 1.2, f"answered after {elapsed:.2f}s; the deadline was 0.5s")

    def test_a_tls_verification_failure_is_502_not_a_400(self):
        # ssl.SSLCertVerificationError is a ValueError as well as an SSLError,
        # so a belt clause written for ValueError answered a broken CA bundle
        # or a TLS-intercepting egress as a bad query. It is the upstream's
        # fault and is answered as one.
        class UnverifiableConnection(http.client.HTTPConnection):
            def connect(self):
                raise ssl.SSLCertVerificationError(1, "certificate verify failed")

        self.relay.connection = lambda host: UnverifiableConnection("127.0.0.1", self.relay.port, timeout=1)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(502, status)
        self.assertEqual("UPSTREAM_UNAVAILABLE", payload["code"])
        verdicts = [r.getMessage() for r in logs.records if r.getMessage().startswith("api upstream unreachable")]
        self.assertEqual(1, len(verdicts))
        self.assertIn("type=SSLCertVerificationError", verdicts[0])
        self.assertFalse(any("API_RELAY_BAD_QUERY" in r.getMessage() for r in logs.records))

    def test_a_target_putrequest_will_not_send_is_still_a_400_at_the_connection(self):
        # The belt path, pinned at the level it protects: putrequest refusing
        # the target, after a successful connect.
        class RefusingConnection(http.client.HTTPConnection):
            def putrequest(self, method, url, **kwargs):
                raise UnicodeEncodeError("ascii", "\xe9", 0, 1, "ordinal not in range(128)")

        self.relay.connection = lambda host: RefusingConnection("127.0.0.1", self.relay.port, timeout=1)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(400, status)
        self.assertEqual("API_RELAY_BAD_QUERY", payload["code"])
        self.assertTrue(any("reason=UnicodeEncodeError" in r.getMessage() for r in logs.records))
        self.assertEqual("rejected", self._audits(logs)[-1]["status"])

    def test_an_upstream_that_closes_short_of_its_content_length_is_502(self):
        # read1 returns b"" on an early EOF without raising for a
        # Content-Length-framed body; without the owed-bytes check a page cut
        # short relayed as a well-framed 200.
        body = b'{"timeSeries":[' + b"x" * 4096 + b"]}"
        self.reply.update(body=body, truncate_to=1000)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(502, status)
        self.assertEqual("UPSTREAM_TRUNCATED", payload["code"])
        self.assertNotIn("timeSeries", json.dumps(payload), "none of the partial body is relayed")
        lines = [r.getMessage() for r in logs.records if r.getMessage().startswith("api ")]
        self.assertEqual(2, len(lines), lines)
        self.assertTrue(lines[1].startswith("api upstream truncated request_id="), lines[1])
        self.assertIn(f" received=1000 expected={len(body)}", lines[1])
        self.assertFalse(any(line.startswith("api forwarded") for line in lines))
        self.assertEqual(["started", "failed"], [a["status"] for a in self._audits(logs)])

    def test_an_unreachable_upstream_is_502(self):
        # Point the relay at a port nothing listens on.
        spare = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        self.relay.port = spare.server_address[1]
        spare.server_close()
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(502, status)
        self.assertEqual("UPSTREAM_UNAVAILABLE", payload["code"])
        self.assertTrue(any("api upstream unreachable request_id=" in r.getMessage() for r in logs.records))

    # -- the broker's own side -------------------------------------------

    def test_no_relay_armed_is_503_after_the_policy_has_answered(self):
        CredentialProxyHandler.api_relay = None
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(503, status)
        self.assertEqual("API_RELAY_DISABLED", payload["code"])
        lines = [r.getMessage() for r in logs.records if r.getMessage().startswith("api ")]
        self.assertEqual(2, len(lines), lines)
        self.assertTrue(lines[0].startswith("api request_id="))
        self.assertTrue(lines[1].startswith("api disabled request_id="), lines[1])
        self.assertTrue(lines[1].endswith(" rule=gcp.api.monitoring.timeseries-list"))
        # The policy still answers first: a refusal reads as a refusal, not an outage.
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, _, payload = self._json_request("/v1/gcp/compute.googleapis.com/compute/v1/projects/p/regions")
        self.assertEqual(403, status)
        self.assertEqual("gcp.api.host", payload["rule"])

    def test_a_relayed_content_type_cannot_split_the_response(self):
        # The one upstream header the relay re-emits is upstream text, so it
        # gets the same CR/LF strip the agent API proxy gives every header.
        def injecting_fetch(host, target, authorization):
            return credential_proxy.ApiRelayResponse(
                200, "application/json\r\nX-Injected: 1\r\nSet-Cookie: a=b", b"{}"
            )

        self.relay.fetch = injecting_fetch
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, headers, body = self._request(self.ALLOWED)
        self.assertEqual(200, status)
        self.assertEqual(b"{}", body)
        self.assertNotIn("X-Injected", headers)
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual("application/jsonX-Injected: 1Set-Cookie: a=b", headers["Content-Type"])

    def test_the_tls_context_is_built_once_per_relay(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            first = relay.connection("monitoring.googleapis.com")
            second = relay.connection("monitoring.googleapis.com")
        self.assertIs(first._context, second._context)

    def test_a_credential_the_broker_cannot_obtain_is_503_and_names_only_the_type(self):
        def failing():
            raise RuntimeError("could not read /var/run/secrets/tokens/gcp-ksa/token")

        self.relay.authorization_header = failing
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, _, payload = self._json_request(self.ALLOWED)
        self.assertEqual(503, status)
        self.assertEqual("RELAY_CREDENTIAL_UNAVAILABLE", payload["code"])
        self.assertEqual([], self.upstream_requests)
        joined = "\n".join(r.getMessage() for r in logs.records)
        self.assertIn("api credential unavailable request_id=", joined)
        self.assertIn("type=RuntimeError", joined)
        self.assertNotIn("/var/run/secrets", joined)

    # -- the tool-execution audit records --------------------------------

    @staticmethod
    def _audits(logs):
        """The tool-execution audit mapping of each record that carries one, in order."""
        mappings = [getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None) for record in logs.records]
        return [m for m in mappings if m and m.get("event_type") == credential_proxy.TOOL_EXECUTION_AUDIT_EVENT]

    def test_a_forwarded_read_leaves_a_started_and_a_completed_audit_record(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request(self.ALLOWED + "?filter=metric.type%3D%22secret-metric%22")
        self.assertEqual(200, status)
        started, completed = self._audits(logs)
        shared = {
            "event_type": "tool_execution_audit",
            "request_id": started["request_id"],
            "principal": self.CALLER,
            "tool": "gcp-api",
            "subcommand": "monitoring",
            "broker_tier": credential_proxy.BROKER_TIER_STATEFUL,
            "class": credential_proxy.CLASS_INTERACTIVE,
            "broker_pod": self.BROKER_POD,
        }
        self.assertEqual({**shared, "status": "started"}, started)
        self.assertEqual(200, completed.pop("upstream_status"))
        self.assertGreaterEqual(completed.pop("duration_ms"), 0)
        self.assertEqual({**shared, "status": "completed"}, completed)
        self.assertTrue(started["request_id"])
        # Identifiers and outcomes only: nothing of the path or the query.
        text = json.dumps(self._audits(logs))
        self.assertNotIn("kagents-dev", text)
        self.assertNotIn("secret-metric", text)

    def test_an_upstream_refusal_is_a_completed_record_with_the_upstreams_status(self):
        self.reply.update(status=403, body=b'{"error":{"code":403}}')
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request(self.ALLOWED)
        self.assertEqual(403, status)
        completed = self._audits(logs)[-1]
        self.assertEqual(("completed", 403), (completed["status"], completed["upstream_status"]))

    def test_every_refusal_is_a_blocked_audit_record_naming_the_rule(self):
        cases = (
            ("GET", "/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/alertPolicies", "gcp.api.path", "monitoring"),
            ("POST", self.ALLOWED, "gcp.api.method", "monitoring"),
            ("GET", "/v1/gcp/iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/x:generateAccessToken",
             "gcp.api.host-refused", "other"),
            ("GET", "/v1/gcp/evil.example.com/anything", "gcp.api.host", "other"),
        )
        for method, path, rule, subcommand in cases:
            with self.subTest(method=method, path=path):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, _ = self._request(path, method=method)
                self.assertEqual(403, status)
                started, blocked = self._audits(logs)
                self.assertEqual("started", started["status"])
                self.assertEqual(("blocked", rule), (blocked["status"], blocked["rule"]))
                self.assertEqual(started["request_id"], blocked["request_id"])
                for record in (started, blocked):
                    self.assertEqual(("gcp-api", subcommand), (record["tool"], record["subcommand"]))
                    self.assertNotIn("duration_ms", record)
                    self.assertNotIn("upstream_status", record)

    def test_an_excluded_clusters_check_is_a_blocked_audit_record(self):
        self._exclude("acme-prod", "us-central1", "secret-cluster")
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request(self.EXCLUDABLE_GET.format(name="secret-cluster"), headers=self.CHECK_HEADERS)
        self.assertEqual(403, status)
        blocked = self._audits(logs)[-1]
        self.assertEqual(
            ("blocked", scope_exclude.RULE_EXCLUDED_CLUSTER, "container"),
            (blocked["status"], blocked["rule"], blocked["subcommand"]),
        )

    def test_a_request_not_in_normal_form_is_a_rejected_audit_record(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request("/v1/gcp/monitoring.googleapis.com/v3/projects/../timeSeries")
        self.assertEqual(400, status)
        self.assertEqual(["started", "rejected"], [a["status"] for a in self._audits(logs)])

    def test_each_broker_or_upstream_failure_is_a_failed_audit_record(self):
        def no_relay():
            CredentialProxyHandler.api_relay = None

        def no_credential():
            def failing():
                raise RuntimeError("no credential")

            self.relay.authorization_header = failing

        def unreachable():
            spare = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
            self.relay.port = spare.server_address[1]
            spare.server_close()

        def redirect():
            self.reply.update(status=302, content_type="text/html", body=b"",
                              headers={"Location": "https://evil.example/collect"})

        def unprojectable():
            self.reply.update(body=b"not json")

        cluster_get = self.EXCLUDABLE_GET.format(name="some-cluster")
        cases = (
            ("no relay", no_relay, self.ALLOWED, 503, False),
            ("no credential", no_credential, self.ALLOWED, 503, False),
            ("unreachable", unreachable, self.ALLOWED, 502, False),
            ("redirect", redirect, self.ALLOWED, 502, True),
            ("unprojectable", unprojectable, cluster_get, 502, True),
        )
        for name, arrange, path, expected, timed in cases:
            with self.subTest(name):
                arrange()
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, _ = self._request(path)
                self.assertEqual(expected, status)
                audits = self._audits(logs)
                self.assertEqual(["started", "failed"], [a["status"] for a in audits])
                self.assertEqual(timed, "duration_ms" in audits[-1])
                self.assertNotIn("upstream_status", audits[-1])
                # Each case leaves the handler as the next one expects it.
                CredentialProxyHandler.api_relay = self.relay
                self.relay.__dict__.pop("authorization_header", None)
                self.relay.port = self.upstream.server_address[1]
                self.reply.update(status=200, content_type="application/json; charset=UTF-8",
                                  body=b'{"timeSeries":[]}', headers={})

    def test_a_response_over_the_cap_is_a_failed_audit_record(self):
        cap = 4096
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_RESPONSE_BYTES", cap):
            self.reply.update(body=b"x" * (cap + 1))
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                status, _, _ = self._request(self.ALLOWED)
        self.assertEqual(502, status)
        self.assertEqual(["started", "failed"], [a["status"] for a in self._audits(logs)])

    def test_an_exec_tier_broker_and_a_pod_bound_caller_are_named_in_the_record(self):
        self.addCleanup(
            self._restore, "broker_role", "broker_role" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("broker_role"),
        )
        CredentialProxyHandler.broker_role = credential_proxy.EXEC_ROLE
        CredentialProxyHandler.authenticator._review = lambda token: credential_proxy.Principal(
            workload=self.CALLER, uid="sa-uid", role=credential_proxy.CALLER_ROLE_SHELL, pod="platform-agent-shell-0",
        )
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request(self.ALLOWED)
        self.assertEqual(200, status)
        for record in self._audits(logs):
            self.assertEqual(credential_proxy.BROKER_TIER_EXEC, record["broker_tier"])
            self.assertEqual("platform-agent-shell-0", record["pod"])

    def test_the_audit_subcommands_are_the_service_words_of_the_routed_hosts(self):
        self.assertEqual(
            {route.host for route in api_policy.API_READ_ROUTES},
            set(credential_proxy.API_RELAY_AUDIT_SUBCOMMANDS),
        )
        # The design doc and the site's observability page list these words: a
        # new routed host adds one, and both pages then need it.
        self.assertEqual(
            {"monitoring", "cloudtrace", "container", "logging", "cloudbilling", "hypercomputecluster", "bigquery"},
            set(credential_proxy.API_RELAY_AUDIT_SUBCOMMANDS.values()),
        )
        self.assertNotIn(credential_proxy.API_RELAY_AUDIT_TOOL, CommandExecutor.ALLOWED_EXECUTABLES)

    def test_cloudbilling_catalog_read_is_forwarded_with_cloudbilling_audit_subcommand(self):
        self.reply.update(body=b'{"skus":[{"skuId":"0000-0000-0000"}]}')
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._json_request(
                "/v1/gcp/cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus?currencyCode=USD&pageSize=100"
            )
        self.assertEqual(200, status)
        self.assertEqual({"skus": [{"skuId": "0000-0000-0000"}]}, payload)
        self.assertEqual(1, len(self.upstream_requests))
        self.assertEqual("/v1/services/6F81-5844-456A/skus?currencyCode=USD&pageSize=100", self.upstream_requests[0][0])
        self.assertEqual(["cloudbilling.googleapis.com"], self.relay.hosts)
        audits = self._audits(logs)
        self.assertEqual(["started", "completed"], [a["status"] for a in audits])
        self.assertEqual(["cloudbilling", "cloudbilling"], [a["subcommand"] for a in audits])

    def test_hypercomputecluster_mldiagnostics_read_is_forwarded_with_hypercomputecluster_audit_subcommand(self):
        self.reply.update(body=b'{"machineLearningRuns":[{"name":"projects/acme-tpu/locations/us-central1/machineLearningRuns/run-1"}]}')
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._json_request(
                "/v1/gcp/hypercomputecluster.googleapis.com/v1alpha/projects/acme-tpu/locations/us-central1/machineLearningRuns?pageSize=20"
            )
        self.assertEqual(200, status)
        self.assertEqual(
            {"machineLearningRuns": [{"name": "projects/acme-tpu/locations/us-central1/machineLearningRuns/run-1"}]},
            payload,
        )
        self.assertEqual(1, len(self.upstream_requests))
        self.assertEqual(
            "/v1alpha/projects/acme-tpu/locations/us-central1/machineLearningRuns?pageSize=20",
            self.upstream_requests[0][0],
        )
        self.assertEqual(["hypercomputecluster.googleapis.com"], self.relay.hosts)
        audits = self._audits(logs)
        self.assertEqual(["started", "completed"], [a["status"] for a in audits])
        self.assertEqual(["hypercomputecluster", "hypercomputecluster"], [a["subcommand"] for a in audits])

    def test_in_a_custom_universe_the_audit_subcommand_is_still_the_service_word(self):
        universe = "apis-tpczero.example"
        self.addCleanup(
            self._restore, "universe_domain", "universe_domain" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("universe_domain"),
        )
        CredentialProxyHandler.universe_domain = universe
        in_universe = self.ALLOWED.replace("monitoring.googleapis.com", f"monitoring.{universe}")
        cases = (
            (in_universe, 200, "monitoring"),
            # Not in normal form, on a host a route names: still that host's word.
            (in_universe.replace("kagents-dev", ".."), 400, "monitoring"),
            # No route names these hosts in this universe: the commercial host
            # is another universe's, and the third is in no table at all.
            (self.ALLOWED, 403, "other"),
            (f"/v1/gcp/evil.{universe}/anything", 403, "other"),
        )
        for path, expected, subcommand in cases:
            with self.subTest(path=path):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, _ = self._request(path)
                self.assertEqual(expected, status)
                self.assertEqual(
                    [("gcp-api", subcommand)] * 2,
                    [(a["tool"], a["subcommand"]) for a in self._audits(logs)],
                )

    def test_a_malformed_universe_domain_gives_every_host_the_other_word(self):
        self.addCleanup(
            self._restore, "universe_domain", "universe_domain" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("universe_domain"),
        )
        CredentialProxyHandler.universe_domain = "not a domain"
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request(self.ALLOWED)
        self.assertEqual(403, status)
        self.assertEqual(["other", "other"], [a["subcommand"] for a in self._audits(logs)])

    # -- the one read with a body: Logging entries:list --------------------

    ENTRIES_LIST = "/v1/gcp/logging.googleapis.com/v2/entries:list"
    ENTRIES_BODY = {
        "resourceNames": ["projects/kagents-dev"],
        "filter": 'resource.type="k8s_cluster" AND timestamp>="2026-11-06T00:00:00Z"',
        "orderBy": "timestamp desc",
        "pageSize": 1000,
    }

    @staticmethod
    def _sent_body(body):
        """body as the broker sends it upstream: every caller's filter gets
        the compute audit clause (instance_metadata), the clause alone when
        there is none."""
        sent = dict(body)
        sent["filter"] = instance_metadata.filter_without_compute_audit_entries(body.get("filter", ""))
        return sent

    def _entries_list(self, body, token="shell-token", path=None, headers=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return self._json_request(
            path or self.ENTRIES_LIST, token=token, method="POST", body=raw,
            headers={"Content-Type": "application/json", **(headers or {})},
        )

    def test_an_entries_list_filter_drops_an_excluded_clusters_entries(self):
        # The same clause `gcloud logging read` gets (cluster_metadata_scope):
        # ANDed onto the caller's filter, never parsed, so whatever it says the
        # excluded cluster's entries don't come back.
        self._exclude("kagents-dev", "us-east4", "scratch")
        clause = (
            'NOT resource.labels.cluster_name=~"^(scratch)$"'
            ' AND NOT labels."compute.googleapis.com/resource_name"=~"^gk[e3]-(scratch-)"'
            ' AND NOT protoPayload.resourceName=~"/(instances|disks|instanceGroupManagers|instanceGroups|instanceTemplates|firewalls|addresses|forwardingRules)/gk[e3]-(scratch-)"'
        )
        compute = instance_metadata.with_compute_audit_clause
        for caller_filter, sent_filter in (
            (self.ENTRIES_BODY["filter"], compute(f'(\n{self.ENTRIES_BODY["filter"]}\n) AND {clause}')),
            ('resource.labels.cluster_name="scratch"', compute(f'(\nresource.labels.cluster_name="scratch"\n) AND {clause}')),
            (None, compute(clause)),
        ):
            with self.subTest(filter=caller_filter):
                self.upstream_bodies.clear()
                body = dict(self.ENTRIES_BODY)
                if caller_filter is None:
                    body.pop("filter")
                else:
                    body["filter"] = caller_filter
                status, _, _ = self._entries_list(body)
                self.assertEqual(200, status)
                [sent] = self.upstream_bodies
                self.assertEqual(sent_filter, json.loads(sent)["filter"])

    def test_an_entries_list_filter_that_could_swallow_the_clause_is_refused(self):
        self._exclude("kagents-dev", "us-east4", "scratch")
        status, _, payload = self._entries_list({**self.ENTRIES_BODY, "filter": 'x="open'})
        self.assertEqual(403, status)
        self.assertEqual(scope_exclude.RULE_EXCLUDED_CLUSTER, payload["rule"])
        self.assertEqual([], self.upstream_bodies)

    def test_a_shells_entries_list_filter_the_clause_cant_go_on_is_refused(self):
        # The compute audit clause goes on every caller's relay Logging read
        # (instance_metadata); a filter that could swallow it is refused and
        # nothing is sent.
        body = dict(self.ENTRIES_BODY, filter='resource.type="gce_instance" AND a="open')
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, payload = self._entries_list(body)
        self.assertEqual(403, status, payload)
        self.assertEqual(instance_metadata.RULE_METADATA_LOG_READ, payload["rule"])
        self.assertEqual([], self.upstream_bodies)

    def test_an_entries_list_reaches_the_upstream_as_the_brokers_own_post(self):
        self.reply.update(body=b'{"entries":[{"insertId":"a"}],"nextPageToken":"t"}')
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._entries_list(
                self.ENTRIES_BODY, headers={"X-Goog-User-Project": "other-project", "X-HTTP-Method-Override": "DELETE"}
            )
        self.assertEqual(200, status)
        self.assertEqual({"entries": [{"insertId": "a"}], "nextPageToken": "t"}, payload)
        self.assertEqual(["logging.googleapis.com"], self.relay.hosts)
        [(path, upstream_headers)] = self.upstream_requests
        self.assertEqual("/v2/entries:list", path)
        self.assertEqual(
            {"Host", "Authorization", "Accept", "Content-Type", "Content-Length"},
            set(upstream_headers),
            "the broker's headers and Host, and none of the caller's",
        )
        self.assertEqual("Bearer broker-token", upstream_headers["Authorization"])
        self.assertEqual("application/json", upstream_headers["Content-Type"])
        [sent] = self.upstream_bodies
        self.assertEqual(self._sent_body(self.ENTRIES_BODY), json.loads(sent))
        started, completed = self._audits(logs)
        self.assertEqual(("gcp-api", "logging", "started"), (started["tool"], started["subcommand"], started["status"]))
        self.assertEqual(("completed", 200), (completed["status"], completed["upstream_status"]))
        # The filter is in no log line and in no audit field.
        self.assertNotIn("k8s_cluster", "\n".join(r.getMessage() for r in logs.records))
        self.assertNotIn("k8s_cluster", json.dumps(self._audits(logs)))

    def test_a_forwarded_entries_list_names_its_project_in_the_forwarded_line(self):
        # The path of this read is `v2/entries:list` for every project, so the line that
        # says the read was forwarded carries the one resource the body check passed.
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._entries_list(self.ENTRIES_BODY)
        self.assertEqual(200, status)
        [forwarded] = [r.getMessage() for r in logs.records if r.getMessage().startswith("api forwarded request_id=")]
        self.assertTrue(forwarded.endswith(" resource=projects/kagents-dev"), forwarded)
        # Beside the line at the check, no other line names it, and the audit fields
        # stay identifiers and outcomes.
        named = ("api forwarded request_id=", "api body checked request_id=")
        others = [r.getMessage() for r in logs.records if not r.getMessage().startswith(named)]
        self.assertNotIn("kagents-dev", "\n".join(others))
        self.assertNotIn("kagents-dev", json.dumps(self._audits(logs)))

    def test_a_checked_body_names_its_project_before_each_verdict(self):
        # A read whose body passed the check and then failed still asked Google for
        # that project's entries, and over the cap Google served them. So the project
        # is on a line of its own at the check, and the verdict of the request follows
        # it under the same request id, whatever the verdict is.
        cap = 4096

        def forwarded():
            pass

        def over_the_cap():
            self.reply.update(body=b"x" * (cap + 1))

        def no_relay():
            CredentialProxyHandler.api_relay = None

        def no_credential():
            def failing():
                raise RuntimeError("no credential")

            self.relay.authorization_header = failing

        def unreachable():
            spare = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
            self.relay.port = spare.server_address[1]
            spare.server_close()

        cases = (
            ("forwarded", forwarded, 200, "api forwarded"),
            ("over the cap", over_the_cap, 502, "api response too large"),
            ("no relay", no_relay, 503, "api disabled"),
            ("no credential", no_credential, 503, "api credential unavailable"),
            ("unreachable", unreachable, 502, "api upstream unreachable"),
        )
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_RESPONSE_BYTES", cap):
            for name, arrange, expected, verdict in cases:
                with self.subTest(name):
                    arrange()
                    try:
                        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                            status, _, _ = self._entries_list(self.ENTRIES_BODY)
                    finally:
                        # Each case leaves the handler as the next one expects it.
                        CredentialProxyHandler.api_relay = self.relay
                        self.relay.__dict__.pop("authorization_header", None)
                        self.relay.port = self.upstream.server_address[1]
                        self.reply.update(status=200, content_type="application/json; charset=UTF-8",
                                          body=b'{"timeSeries":[]}', headers={})
                    self.assertEqual(expected, status)
                    lines = [r.getMessage() for r in logs.records if r.getMessage().startswith("api ")]
                    [checked] = [line for line in lines if line.startswith("api body checked request_id=")]
                    self.assertTrue(checked.endswith(" resource=projects/kagents-dev"), checked)
                    request_id = checked.split("request_id=")[1].split(" ")[0]
                    # The verdict is the last line of the request, after the check line.
                    self.assertGreater(len(lines) - 1, lines.index(checked))
                    self.assertTrue(lines[-1].startswith(f"{verdict} request_id={request_id}"), lines[-1])
                    # The check line carries no audit mapping: the audit fields stay identifiers and outcomes.
                    self.assertNotIn("kagents-dev", json.dumps(self._audits(logs)))

    def test_a_forwarded_get_names_no_resource_in_the_forwarded_line(self):
        # A GET's project is in its path, which the first line of the request carries.
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request(self.ALLOWED)
        self.assertEqual(200, status)
        [forwarded] = [r.getMessage() for r in logs.records if r.getMessage().startswith("api forwarded request_id=")]
        self.assertNotIn("resource=", forwarded)

    def test_a_refused_body_leaves_its_project_out_of_every_log_line(self):
        # A project the check did not pass is caller text. No line carried it before
        # the forwarded line named a project, and this holds that. Each body here
        # names the project and is refused.
        project = "refused-project-1"
        cases = (
            {**self.ENTRIES_BODY, "resourceNames": [f"projects/{project}", "projects/kagents-dev"]},
            {**self.ENTRIES_BODY, "resourceNames": [f"projects/{project}"], "projectIds": [project]},
            {**self.ENTRIES_BODY, "resourceNames": [f"projects/{project}"], "orderBy": "severity desc"},
            {**self.ENTRIES_BODY, "resourceNames": [f"projects/{project}"], "pageSize": 100000},
            {**self.ENTRIES_BODY, "resourceNames": [f"projects/{project}/logs/syslog"]},
            {**self.ENTRIES_BODY, "resourceNames": f"projects/{project}"},
        )
        for body in cases:
            with self.subTest(body=body), self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                status, _, payload = self._entries_list(body)
                self.assertEqual(403, status)
                self.assertEqual("gcp.api.body", payload["rule"])
                self.assertNotIn(project, "\n".join(r.getMessage() for r in logs.records))
                self.assertNotIn(project, json.dumps(self._audits(logs)))
        self.assertEqual([], self.upstream_requests)

    def test_the_upstream_gets_the_brokers_serialisation_not_the_callers_bytes(self):
        # A duplicate key: the parser keeps the last, the check reads the last,
        # and the upstream is sent one key with that value. Nothing of the
        # caller's spelling (the first value, the spacing) leaves the broker.
        raw = (
            b'{ "resourceNames": ["projects/first-project"],\n'
            b'  "resourceNames" : ["projects/kagents-dev"], "pageSize": 5 }'
        )
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, _ = self._entries_list(raw)
        self.assertEqual(200, status)
        [sent] = self.upstream_bodies
        self.assertEqual(
            json.dumps(self._sent_body({"resourceNames": ["projects/kagents-dev"], "pageSize": 5}), separators=(",", ":")).encode(),
            sent,
        )

    def test_the_collectors_helper_reads_through_the_client_and_this_handler(self):
        """`logging_reads.read_json` over `ApiSession.post`, this handler and the
        fake upstream: the whole chain, with no seam stood in for."""
        try:
            import requests  # noqa: F401, PLC0415 -- ApiSession's transport, absent from a bare checkout
        except ImportError:
            self.skipTest("requests is not installed")
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        (directory / "token").write_text("shell-token\n", encoding="utf-8")
        logged = [{"insertId": "a", "timestamp": "2026-11-13T00:00:02Z"}, {"insertId": "b", "timestamp": "2026-11-13T00:00:01Z"}]
        self.reply.update(body=json.dumps({"entries": logged}).encode())
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_TOKEN_FILE": str(directory / "token")}):
            session = credential_proxy_client.ApiSession(f"http://127.0.0.1:{self.server.server_address[1]}")
            with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
                text = logging_reads.read_json(
                    "kagents-dev", 'resource.type="k8s_cluster"', 1000, timeout_s=10, session=session
                )
        self.assertEqual(logged, json.loads(text))
        [sent] = self.upstream_bodies
        self.assertEqual(
            self._sent_body({
                "resourceNames": ["projects/kagents-dev"],
                "filter": 'resource.type="k8s_cluster"',
                "orderBy": "timestamp desc",
                "pageSize": 1000,
            }),
            json.loads(sent),
        )

    def test_in_a_custom_universe_the_entries_list_goes_to_that_universes_host(self):
        universe = "apis-tpczero.example"
        self.addCleanup(
            self._restore, "universe_domain", "universe_domain" in CredentialProxyHandler.__dict__,
            CredentialProxyHandler.__dict__.get("universe_domain"),
        )
        CredentialProxyHandler.universe_domain = universe
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, _ = self._entries_list(
                self.ENTRIES_BODY, path=f"/v1/gcp/logging.{universe}/v2/entries:list"
            )
        self.assertEqual(200, status)
        self.assertEqual([f"logging.{universe}"], self.relay.hosts)
        self.assertEqual(self._sent_body(self.ENTRIES_BODY), json.loads(self.upstream_bodies[0]))
        # The commercial host is another universe's: refused, and nothing is sent.
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, payload = self._entries_list(self.ENTRIES_BODY)
        self.assertEqual(403, status)
        self.assertEqual("gcp.api.method", payload["rule"])
        self.assertEqual(1, len(self.upstream_requests))

    def test_a_body_the_policy_refuses_never_reaches_the_upstream(self):
        cases = (
            {**self.ENTRIES_BODY, "resourceNames": ["projects/kagents-dev", "projects/other-project"]},
            {**self.ENTRIES_BODY, "resourceNames": ["folders/123456789012"]},
            {**self.ENTRIES_BODY, "resourceNames": ["billingAccounts/0X0X0X-0X0X0X-0X0X0X"]},
            {**self.ENTRIES_BODY, "projectIds": ["other-project"]},
            {**self.ENTRIES_BODY, "pageSize": 100000},
            {"filter": "x"},
            [self.ENTRIES_BODY],
        )
        for body in cases:
            with self.subTest(body=body):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, payload = self._entries_list(body)
                self.assertEqual(403, status)
                self.assertEqual(
                    {"status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "rule": "gcp.api.body"},
                    {key: payload[key] for key in ("status", "code", "rule")},
                )
                self.assertEqual([], self.upstream_requests)
                self.assertEqual([], self.relay.hosts, "a refused body never opens a connection")
                started, blocked = self._audits(logs)
                self.assertEqual(("blocked", "gcp.api.body", "logging"),
                                 (blocked["status"], blocked["rule"], blocked["subcommand"]))

    def test_a_query_on_the_entries_list_route_is_refused(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, payload = self._entries_list(self.ENTRIES_BODY, path=self.ENTRIES_LIST + "?fields=entries")
        self.assertEqual(403, status)
        self.assertEqual("gcp.api.body", payload["rule"])
        self.assertEqual([], self.upstream_requests)

    def test_a_body_that_is_not_json_is_400(self):
        for raw in (b"not json", b'{"resourceNames": ', b"\xff\xfe", b"[" * 5000):
            with self.subTest(raw=raw[:12]):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, payload = self._entries_list(raw)
                self.assertEqual(400, status)
                self.assertEqual("API_RELAY_BAD_BODY", payload["code"])
                self.assertEqual([], self.upstream_requests)
                self.assertEqual(["started", "rejected"], [a["status"] for a in self._audits(logs)])

    def test_a_body_over_the_cap_is_413_and_is_not_read_into_the_policy(self):
        filler = "x" * credential_proxy.API_RELAY_MAX_BODY_BYTES
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._entries_list({**self.ENTRIES_BODY, "filter": filler})
        self.assertEqual(413, status)
        self.assertEqual("API_RELAY_BODY_TOO_LARGE", payload["code"])
        self.assertEqual([], self.upstream_requests)
        self.assertEqual(["started", "rejected"], [a["status"] for a in self._audits(logs)])
        # One larger than the socket buffers still receives its answer.
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, payload = self._entries_list(b"x" * _BODY_LARGER_THAN_SOCKET_BUFFERS)
        self.assertEqual(413, status)

    def test_a_body_exactly_at_the_cap_is_read(self):
        room = credential_proxy.API_RELAY_MAX_BODY_BYTES - len(json.dumps({**self.ENTRIES_BODY, "pageToken": ""}))
        body = json.dumps({**self.ENTRIES_BODY, "pageToken": "t" * room}).encode()
        self.assertEqual(credential_proxy.API_RELAY_MAX_BODY_BYTES, len(body))
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, _ = self._entries_list(body)
        self.assertEqual(200, status)

    def test_a_post_without_a_content_length_is_400(self):
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
            sock.sendall(
                b"POST " + self.ENTRIES_LIST.encode() + b" HTTP/1.1\r\nHost: broker\r\n"
                b"Authorization: Bearer shell-token\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
            )
            response = http.client.HTTPResponse(sock)
            response.begin()
            payload = json.loads(response.read())
        self.assertEqual(400, response.status)
        self.assertEqual("API_RELAY_BAD_BODY", payload["code"])
        self.assertEqual([], self.upstream_requests)

    def _raw_entries_list(self, head: bytes, body: bytes = b"", read_timeout=10):
        """An entries:list POST with the framing headers as written; (status, payload) or None on a close."""
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=read_timeout) as sock:
            sock.sendall(
                b"POST " + self.ENTRIES_LIST.encode() + b" HTTP/1.1\r\nHost: broker\r\n"
                b"Authorization: Bearer shell-token\r\n" + head + b"\r\n" + body
            )
            response = http.client.HTTPResponse(sock)
            try:
                response.begin()
            except (http.client.HTTPException, OSError):
                return None
            return response.status, json.loads(response.read())

    def test_a_request_that_cannot_be_framed_is_400_and_is_not_forwarded(self):
        body = json.dumps(self.ENTRIES_BODY).encode()
        length = str(len(body)).encode()
        for head in (
            b"Transfer-Encoding: chunked\r\nContent-Length: " + length + b"\r\n",
            b"Content-Length: " + length + b"\r\nContent-Length: 0\r\n",
            b"Content-Length: -1\r\n",
            b"Content-Length: many\r\n",
        ):
            with self.subTest(head=head):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, payload = self._raw_entries_list(head, body)
                self.assertEqual(400, status)
                self.assertEqual("API_RELAY_BAD_BODY", payload["code"])
                self.assertEqual([], self.upstream_requests)
                self.assertEqual(["started", "rejected"], [a["status"] for a in self._audits(logs)])

    def test_a_body_shorter_than_its_content_length_did_not_arrive(self):
        # The part that arrived is a whole JSON object the policy would allow:
        # it is still not the request the caller announced.
        sent = json.dumps({"resourceNames": ["projects/kagents-dev"]}).encode()
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                sock.sendall(
                    b"POST " + self.ENTRIES_LIST.encode() + b" HTTP/1.1\r\nHost: broker\r\n"
                    b"Authorization: Bearer shell-token\r\nContent-Length: "
                    + str(len(sent) + 40).encode() + b"\r\n\r\n" + sent
                )
                sock.shutdown(socket.SHUT_WR)
                response = http.client.HTTPResponse(sock)
                response.begin()
                payload = json.loads(response.read())
        self.assertEqual(400, response.status)
        self.assertEqual("API_RELAY_BAD_BODY", payload["code"])
        self.assertEqual("the request body did not arrive", payload["error"])
        self.assertEqual([], self.upstream_requests)
        self.assertEqual(["started", "rejected"], [a["status"] for a in self._audits(logs)])

    def test_a_post_with_no_body_at_all_is_400(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, payload = self._raw_entries_list(b"")
        self.assertEqual(400, status)
        self.assertEqual("API_RELAY_BAD_BODY", payload["code"])
        self.assertEqual([], self.upstream_requests)

    def test_a_body_that_stalls_still_leaves_a_verdict_in_the_audit_trail(self):
        # The window a request has to arrive in full, shortened for the test.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                answer = self._raw_entries_list(b"Content-Length: 100\r\n", b'{"resourceNames":')
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread logs after the close
        self.assertIsNone(answer, "a request whose body never arrived gets no relayed answer")
        self.assertEqual([], self.upstream_requests)
        self.assertEqual(["started", "rejected"], [a["status"] for a in self._audits(logs)])
        self.assertTrue(any("the request body did not arrive" in r.getMessage() for r in logs.records))

    def test_the_entries_list_route_refuses_the_chat_and_session_roles(self):
        for token in ("chat-token", "session-token"):
            with self.subTest(token=token):
                status, _, _ = self._entries_list(self.ENTRIES_BODY, token=token)
                self.assertEqual(403, status)
                self.assertEqual([], self.upstream_requests)

    def test_an_upstream_refusal_of_an_entries_list_passes_through(self):
        self.reply.update(status=403, body=b'{"error":{"code":403,"status":"PERMISSION_DENIED"}}')
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, payload = self._entries_list(self.ENTRIES_BODY)
        self.assertEqual(403, status)
        self.assertEqual({"error": {"code": 403, "status": "PERMISSION_DENIED"}}, payload)
        self.assertEqual(("completed", 403), (self._audits(logs)[-1]["status"], self._audits(logs)[-1]["upstream_status"]))

    def test_no_relay_armed_answers_an_entries_list_503_after_the_body_is_read(self):
        CredentialProxyHandler.api_relay = None
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            status, _, payload = self._entries_list(self.ENTRIES_BODY)
        self.assertEqual(503, status)
        self.assertEqual("API_RELAY_DISABLED", payload["code"])


class ApiRelayAuditLineCannotBeForgedTest(unittest.TestCase):
    """Caller text in the api lines goes through the same sanitizer as argv[0].

    Driven on a handler object rather than over the socket: `urlsplit` strips
    `\\n` and `\\r` from a request target, but not the vertical tab or the
    Unicode line separator, and `str.splitlines` treats both as record
    boundaries. Whatever the transport lets through, the record stays one line.
    """

    FORGERY = (
        "\x0b2026-01-01 00:00:00,000 INFO credential-proxy api request_id=y "
        "principal=system:serviceaccount:kubeagents-system:other host=x path=y "
    )

    def _handler(self, path, command="GET"):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.command = command
        handler.path = path
        handler.principal = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:agent-shell",
            uid="u",
            role=credential_proxy.CALLER_ROLE_SHELL,
        )
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        return handler

    def _assert_one_line_each(self, logs):
        for record in logs.records:
            message = record.getMessage()
            self.assertEqual([message], message.splitlines(), message)

    def test_a_forged_host_stays_on_one_line(self):
        handler = self._handler(f"/v1/gcp/monitoring.googleapis.com{self.FORGERY}/v3/projects/p/timeSeries")
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            handler._handle_api_relay()
        self.assertEqual(HTTPStatus.BAD_REQUEST, handler.replies[0][0])
        self._assert_one_line_each(logs)

    def test_a_forged_path_stays_on_one_line(self):
        handler = self._handler(f"/v1/gcp/monitoring.googleapis.com/v3/projects/p/timeSeries{self.FORGERY}")
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            handler._handle_api_relay()
        # The segment carrying the forgery is not in normal form; either way,
        # the line that already logged it is intact.
        self.assertIn(handler.replies[0][0], (HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN))
        self._assert_one_line_each(logs)

    def test_the_path_is_logged_wider_than_the_default_but_still_capped(self):
        long_path = "v3/projects/kagents-dev/" + "a" * 600
        handler = self._handler(f"/v1/gcp/monitoring.googleapis.com/{long_path}")
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            handler._handle_api_relay()
        opened = next(r.getMessage() for r in logs.records if r.getMessage().startswith("api request_id="))
        logged = opened.split(" path=", 1)[1]
        self.assertEqual(credential_proxy.API_RELAY_PATH_LOG_LENGTH, len(logged))


class GoogleApiRelayCredentialTest(unittest.TestCase):
    """The relay's token is google-auth's, obtained once and refreshed by it."""

    def _google(self, credentials, defaults):
        google = types.ModuleType("google")
        auth = types.ModuleType("google.auth")
        transport = types.ModuleType("google.auth.transport")
        requests_transport = types.ModuleType("google.auth.transport.requests")

        def default(scopes=None):
            defaults.append(scopes)
            return credentials, "kagents-dev"

        auth.default = default
        requests_transport.Request = lambda: "request"
        google.auth = auth
        auth.transport = transport
        transport.requests = requests_transport
        return {
            "google": google,
            "google.auth": auth,
            "google.auth.transport": transport,
            "google.auth.transport.requests": requests_transport,
        }

    def test_default_once_refresh_only_when_lapsed(self):
        class FakeCredentials:
            def __init__(self):
                self.valid = False
                self.token = None
                self.refreshed_with = []

            def refresh(self, request):
                self.refreshed_with.append(request)
                self.token = f"tok{len(self.refreshed_with)}"
                self.valid = True

        credentials = FakeCredentials()
        defaults = []
        with mock.patch.dict(sys.modules, self._google(credentials, defaults)):
            relay = credential_proxy.GoogleApiRelay()
            self.assertEqual("Bearer tok1", relay.authorization_header())
            self.assertEqual("Bearer tok1", relay.authorization_header(), "a valid token is reused")
            credentials.valid = False
            self.assertEqual("Bearer tok2", relay.authorization_header(), "a lapsed one is refreshed")
        self.assertEqual(1, len(defaults), "google.auth.default is called once")
        self.assertEqual([credential_proxy.scoped_sa_pool.CLOUD_PLATFORM_SCOPE], defaults[0])
        self.assertEqual(["request", "request"], credentials.refreshed_with)

    def test_construction_imports_nothing(self):
        # A broker without the cloud libraries still starts; the route answers
        # 503 on first use instead.
        with mock.patch.dict(sys.modules, {"google": None, "google.auth": None}):
            relay = credential_proxy.GoogleApiRelay()
            with self.assertRaises(ImportError):
                relay.authorization_header()

    def test_the_upstream_connection_is_tls_on_443_with_a_bounded_connect(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            connection = credential_proxy.GoogleApiRelay().connection("monitoring.googleapis.com")
        self.assertIsInstance(connection, http.client.HTTPSConnection)
        self.assertEqual("monitoring.googleapis.com", connection.host)
        self.assertEqual(credential_proxy.API_RELAY_UPSTREAM_PORT, connection.port)
        self.assertEqual(credential_proxy.API_RELAY_CONNECT_TIMEOUT_S, connection.timeout)


class ApiRelayAuditSubcommandTest(unittest.TestCase):
    """The audit word reads a host the way the policy does, in every universe."""

    def test_a_host_has_its_service_word_exactly_when_the_policy_routes_it(self):
        services = set(credential_proxy.API_RELAY_AUDIT_SUBCOMMANDS.values())
        for universe in ("googleapis.com", "apis-tpczero.example", "not a domain"):
            domains = {"googleapis.com", "apis-tpczero.example", "example.com"}
            hosts = {f"{service}.{domain}" for service in services | {"evil"} for domain in domains}
            for host in sorted(hosts):
                with self.subTest(universe=universe, host=host):
                    # A path no route has: the policy answers gcp.api.path for
                    # a host it routes, and a host rule for every other host.
                    decision = api_policy.evaluate("GET", host, "no/such/path", "", universe_domain=universe)
                    routed = decision.rule_id == api_policy.RULE_PATH
                    word = credential_proxy.api_relay_audit_subcommand(host, universe)
                    self.assertEqual(host.partition(".")[0] if routed else "other", word)


class ApiRelayQueryStrippingTest(unittest.TestCase):
    """The credential keys go; what stays is forwarded as written."""

    def test_the_four_keys_are_removed_wherever_they_sit(self):
        strip = credential_proxy.strip_credential_query_keys
        self.assertEqual("", strip("key=a"))
        self.assertEqual("filter=x", strip("key=a&filter=x"))
        self.assertEqual("filter=x", strip("filter=x&access_token=b"))
        self.assertEqual("filter=x&pageSize=5", strip("filter=x&oauth_token=c&pageSize=5"))
        self.assertEqual("filter=x", strip("bearer_token=d&filter=x"))
        self.assertEqual("filter=x", strip("key&filter=x&access_token"))
        self.assertEqual("filter=x", strip("k%65y=a&filter=x"), "the key is compared decoded")

    def test_everything_else_is_byte_for_byte(self):
        query = "filter=metric.type%3D%22a%2Fb%22+AND+x&interval.endTime=2026-09-15T00%3A00%3A00Z&&pageSize=1000"
        self.assertEqual(query.replace("&&", "&"), credential_proxy.strip_credential_query_keys(query))

    def test_a_key_that_merely_contains_a_stripped_one_stays(self):
        self.assertEqual(
            "keyed=1&my_access_token=2&oauth_token_x=3",
            credential_proxy.strip_credential_query_keys("keyed=1&my_access_token=2&oauth_token_x=3"),
        )

    def test_a_key_is_removed_in_any_letter_case(self):
        strip = credential_proxy.strip_credential_query_keys
        for key in (
            "KEY", "Key", "kEy", "ACCESS_TOKEN", "Access_Token", "OAUTH_TOKEN", "OAuth_Token", "BEARER_TOKEN",
            "Bearer_Token", "K%45Y", "%4Bey",
        ):
            with self.subTest(key=key):
                self.assertEqual("filter=x", strip(f"filter=x&{key}=a"))
                self.assertEqual("filter=x", strip(f"{key}=a&filter=x"))
                self.assertEqual("filter=x", strip(f"filter=x&{key}"))

    def test_a_key_is_removed_in_its_dollar_spelling(self):
        strip = credential_proxy.strip_credential_query_keys
        for key in (
            "$key", "$access_token", "$oauth_token", "$bearer_token", "%24key", "$KEY", "$Access_Token",
            "%24oauth_token", "$bearer_tok%65n",
        ):
            with self.subTest(key=key):
                self.assertEqual("filter=x", strip(f"filter=x&{key}=a"))
                self.assertEqual("filter=x", strip(f"{key}=a&filter=x"))
                self.assertEqual("filter=x", strip(f"filter=x&{key}"))
                self.assertEqual("filter=x", strip(f"filter=x;{key}=a"))
        # A `$` in front of another key stays with its key.
        query = "$keyed=1&$pageSize=5&$my_access_token=2"
        self.assertEqual(query, strip(query))

    def test_a_key_is_removed_behind_leading_byte_order_marks(self):
        strip = credential_proxy.strip_credential_query_keys
        for key in ("key", "access_token", "oauth_token", "bearer_token", "KEY", "k%65y", "$key", "%24access_token"):
            for marks in ("%EF%BB%BF", "%ef%bb%bf", "%EF%BB%BF%EF%BB%BF"):
                with self.subTest(key=key, marks=marks):
                    self.assertEqual("filter=x", strip(f"filter=x&{marks}{key}=a"))
                    self.assertEqual("filter=x", strip(f"{marks}{key}=a&filter=x"))
                    self.assertEqual("filter=x", strip(f"filter=x&{marks}{key}"))
                    self.assertEqual("filter=x", strip(f"filter=x;{marks}{key}=a"))

    def test_a_piece_that_stays_keeps_its_byte_order_marks(self):
        # The reader removes the marks for the compare only: a piece that
        # stays is forwarded as written.
        for query in (
            "%EF%BB%BFpageSize=5", "filter=x&%EF%BB%BFkeyed=1", "pageSize=5;%EF%BB%BF%EF%BB%BFview=FULL",
            "filter=%EF%BB%BFkey", "%EF%BB%BF=x",
        ):
            with self.subTest(query=query):
                self.assertEqual(query, credential_proxy.strip_credential_query_keys(query))

    def test_a_key_after_a_semicolon_is_removed(self):
        # A front end that takes `;` as a separator must not see a key that the
        # strip did not see. The pieces that stay keep their own separator.
        strip = credential_proxy.strip_credential_query_keys
        for key in ("key", "access_token", "oauth_token", "bearer_token", "KEY", "Access_Token", "k%65y"):
            with self.subTest(key=key):
                self.assertEqual("filter=x", strip(f"filter=x;{key}=a"))
                self.assertEqual("filter=x", strip(f"filter=x;{key}"))
                self.assertEqual("filter=x;pageSize=5", strip(f"filter=x;{key}=a;pageSize=5"))
                self.assertEqual("filter=x&pageSize=5", strip(f"filter=x;{key}=a&pageSize=5"))
                self.assertEqual("filter=x;", strip(f"filter=x;{key}=a;"))
                self.assertEqual("pageSize=5", strip(f";{key}=a&pageSize=5"))
                self.assertEqual("", strip(f";{key}=a"))

    def test_only_a_piece_with_a_stripped_key_goes(self):
        # Also when the stripped key is the first piece of its `&` pair: the
        # pieces behind it stay, with their `;` between them.
        strip = credential_proxy.strip_credential_query_keys
        self.assertEqual("filter=x&pageSize=5", strip("key=a;filter=x&pageSize=5"))
        self.assertEqual("filter=x;view=FULL&pageSize=5", strip("KEY;filter=x;view=FULL&pageSize=5"))
        self.assertEqual(";filter=x", strip("key=a;;filter=x"))

    def test_no_piece_of_the_result_has_a_stripped_key_and_no_piece_is_new(self):
        # Each query of up to five of these tokens. The result has no piece
        # with a stripped key; each piece of it is a piece of the query, in
        # the same order; and a second strip changes nothing.
        strip = credential_proxy.strip_credential_query_keys
        stripped_keys = {
            "key", "access_token", "oauth_token", "bearer_token",
            "$key", "$access_token", "$oauth_token", "$bearer_token",
        }

        def pieces(query):
            return re.split("[&;]", query) if query else []

        def has_stripped_key(piece):
            return urllib.parse.unquote_plus(piece.partition("=")[0]).lstrip("\ufeff").lower() in stripped_keys

        for length in range(6):
            for tokens in itertools.product(
                ("key", "KEY", "k%65y", "a", "=", "&", ";", "%3B", "$", "%EF%BB%BF"), repeat=length,
            ):
                query = "".join(tokens)
                result = strip(query)
                wrong = None
                if any(has_stripped_key(piece) for piece in pieces(result)):
                    wrong = "a piece of the result has a stripped key"
                elif strip(result) != result:
                    wrong = "a second strip changes the result"
                else:
                    left = iter(pieces(query))
                    if not all(piece in left for piece in pieces(result)):
                        wrong = "a piece of the result is not a piece of the query, in order"
                    elif not any(has_stripped_key(piece) for piece in pieces(query)) and "&&" not in f"&{query}&":
                        if result != query:
                            wrong = "a query with no stripped key is not forwarded as written"
                if wrong:
                    self.fail(f"{wrong}: {query!r} gives {result!r}")

    def test_a_value_with_a_raw_semicolon_and_then_a_stripped_key_is_cut_there(self):
        # The cost of reading `;` as a separator: a front end that does not
        # split at `;` gets a shorter value. A read that needs the value
        # encodes the `;`, and then it stays.
        strip = credential_proxy.strip_credential_query_keys
        self.assertEqual("pageToken=abc", strip("pageToken=abc;key=def"))
        self.assertEqual("pageToken=abc%3Bkey=def", strip("pageToken=abc%3Bkey=def"))

    def test_a_semicolon_with_no_stripped_key_behind_it_is_byte_for_byte(self):
        for query in (
            "filter=a;b", "filter=a;;b=1;", ";a=1", "a=1;", "filter=x;keyed=1;my_access_token=2",
            # An encoded `;` is a part of the value, not a separator.
            "a=1%3Bkey=2", "a=1%3BKEY%3D2",
        ):
            with self.subTest(query=query):
                self.assertEqual(query, credential_proxy.strip_credential_query_keys(query))

    def test_enforced_fields_replaces_caller_fields_across_separators(self):
        enforce = credential_proxy.with_enforced_fields_query
        mask = "clusters(name,location,status,id),missingZones"
        self.assertEqual(f"fields={mask}", enforce("", mask))
        self.assertEqual(f"alt=json&fields={mask}", enforce("alt=json", mask))
        self.assertEqual(f"alt=json&fields={mask}", enforce("fields=clusters(nodePools)&alt=json", mask))
        self.assertEqual(f"alt=json&fields={mask}", enforce("FIELDS=masterAuth;alt=json", mask))
        self.assertEqual(f"alt=json&fields={mask}", enforce("alt=json;f%69elds=nodePools", mask))
        for smuggled in (
            "$fields=*",
            "%24fields=clusters(nodePools)",
            "$FIELDS=*",
            "%EF%BB%BFfields=*",
            "%EF%BB%BF$fields=*",
            "%EF%BB%BF%EF%BB%BFFIELDS=*",
            "fields",
            "fields=a&fields=b",
        ):
            with self.subTest(smuggled=smuggled):
                self.assertEqual(f"alt=json&fields={mask}", enforce(f"{smuggled}&alt=json", mask))


if __name__ == "__main__":
    unittest.main()
