"""Unit tests for mocks/llm/server.py."""

from __future__ import annotations

import http.client
import json
import os
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import weakref
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import NoReturn

from mocks.llm.server import (
    COMPLETIONS_PATH,
    DEFAULT_SSE_CHUNKS,
    ENCODING_UTF8,
    HEALTH_PATH,
    MAX_REQUEST_BODY_BYTES,
    READY_LINE_PREFIX,
    SHELL_TOOL_NAME,
    MockLLMState,
    decide_response,
    make_handler,
    make_sigterm_handler,
    split_reply,
    validate_payload,
)

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

REPO_ROOT = Path(__file__).resolve().parents[2]
LOOPBACK_HOST = "127.0.0.1"
START_DEADLINE_S = 20
STOP_DEADLINE_S = 10
POLL_INTERVAL_S = 0.1
HEALTH_PROBE_TIMEOUT_S = 1
REQUEST_TIMEOUT_S = 5
READ_CHUNK_BYTES = 1024
SHORT_SOCKET_TIMEOUT_S = 0.3
IDLE_CLOSE_DEADLINE_S = 10
DEEP_NESTING = 200_000


def _tool(name: str) -> dict:
    return {"type": "function", "function": {"name": name}}


class TestScript(unittest.TestCase):
    def test_the_terminal_tool_is_called_wherever_it_is_in_the_list(self) -> None:
        payload = {
            "messages": [{"role": "user", "content": "Investigate incident"}],
            "tools": [_tool("read_file"), {"type": "other"}, _tool(SHELL_TOOL_NAME)],
        }
        text, calls = decide_response(payload)
        self.assertEqual(text, "")
        self.assertEqual(calls[0]["function"]["name"], SHELL_TOOL_NAME)
        self.assertIn("get events", json.loads(calls[0]["function"]["arguments"])["command"])

    def test_a_request_without_the_terminal_tool_gets_text(self) -> None:
        for tools in ([_tool("read_file")], [{"type": "function"}], [{"function": "terminal"}], []):
            with self.subTest(tools):
                text, calls = decide_response(
                    {"messages": [{"role": "user", "content": "Run fleet-audit"}], "tools": tools}
                )
                self.assertIsNone(calls)
                self.assertIn("Audit sweep completed", text)

    def test_a_tool_result_ends_the_tool_calls(self) -> None:
        text, calls = decide_response(
            {
                "messages": [{"role": "user", "content": "hello"}, {"role": "tool", "content": "ok"}],
                "tools": [_tool(SHELL_TOOL_NAME)],
            }
        )
        self.assertIsNone(calls)
        self.assertIn("Mock fleet status verified", text)

    def test_each_scripted_reply_streams_in_the_same_count_of_chunks(self) -> None:
        for prompt in ("Run fleet-audit", "Investigate incident", "hello"):
            with self.subTest(prompt):
                text, _ = decide_response({"messages": [{"role": "user", "content": prompt}]})
                parts = split_reply(text)
                self.assertEqual(len(parts), DEFAULT_SSE_CHUNKS)
                self.assertEqual("".join(parts), text)
        for length in range(DEFAULT_SSE_CHUNKS, 4 * DEFAULT_SSE_CHUNKS):
            parts = split_reply("x" * length)
            self.assertEqual(len(parts), DEFAULT_SSE_CHUNKS, length)
            self.assertTrue(all(parts), length)
        self.assertEqual(split_reply("ab"), ["a", "b"])
        self.assertEqual(split_reply(""), [])

    def test_messages_and_tools_must_be_lists_of_objects(self) -> None:
        self.assertIsNone(validate_payload({}))
        self.assertIsNone(validate_payload({"messages": None, "tools": None}))
        self.assertIsNone(validate_payload({"messages": [{"role": "user"}], "tools": [_tool("x")]}))
        for bad in (
            {"messages": "hello"},
            {"messages": {"role": "user"}},
            {"messages": ["hello"]},
            {"messages": [None]},
            {"tools": "terminal"},
            {"tools": [["terminal"]]},
            {"tools": 3},
        ):
            with self.subTest(bad):
                self.assertIsNotNone(validate_payload(bad))


class TestRequestHandling(unittest.TestCase):
    def setUp(self) -> None:
        self.state = MockLLMState(sse_delay_ms=0)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def _post(self, conn: http.client.HTTPConnection, path: str, body: bytes) -> http.client.HTTPResponse:
        conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        return conn.getresponse()

    def test_a_malformed_completion_gets_400_and_is_not_counted(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        for bad in ({"messages": "hello"}, {"messages": [1]}, {"tools": {"a": 1}}, {"tools": ["x"]}):
            with self.subTest(bad):
                resp = self._post(conn, COMPLETIONS_PATH, json.dumps(bad).encode())
                body = json.loads(resp.read())
                self.assertEqual(resp.status, 400)
                self.assertIn("must be", body["error"])
        self.assertEqual(self.state.snapshot()["requests"], 0)
        # The body was read, so the same connection takes the next request.
        resp = self._post(conn, COMPLETIONS_PATH, json.dumps({"messages": []}).encode())
        self.assertEqual(resp.status, 200)
        resp.read()

    def test_a_body_nested_too_deep_gets_400(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        resp = self._post(conn, COMPLETIONS_PATH, b"[" * DEEP_NESTING + b"]" * DEEP_NESTING)
        body = json.loads(resp.read())
        self.assertEqual(resp.status, 400)
        self.assertIn("error", body)
        self.assertEqual(self.state.snapshot()["requests"], 0)

    def test_a_refusal_that_leaves_the_body_unread_ends_the_connection(self) -> None:
        cases = {
            "an unknown path": ("/v1/embeddings", {}, 404),
            "a length that is not a number": (COMPLETIONS_PATH, {"Content-Length": "abc"}, 400),
            "a negative length": (COMPLETIONS_PATH, {"Content-Length": "-5"}, 400),
            "a chunked body": (COMPLETIONS_PATH, {"Transfer-Encoding": "chunked"}, 411),
            "a body over the limit": (
                COMPLETIONS_PATH,
                {"Content-Length": str(MAX_REQUEST_BODY_BYTES + 1)},
                413,
            ),
        }
        for name, (path, headers, want) in cases.items():
            with self.subTest(name):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                conn.putrequest("POST", path)
                for key, value in headers.items():
                    conn.putheader(key, value)
                if not headers:
                    conn.putheader("Content-Length", "2")
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, want)
                self.assertEqual(resp.getheader("Connection"), "close")
                conn.close()

    def test_a_chunked_completion_is_not_answered_from_the_script(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(
            "POST",
            COMPLETIONS_PATH,
            body=iter([json.dumps({"tools": "bad"}).encode()]),
            headers={"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
        )
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 411)
        self.assertEqual(resp.getheader("Connection"), "close")
        self.assertEqual(self.state.snapshot()["requests"], 0)

    def test_a_connection_that_sends_nothing_is_closed(self) -> None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state, SHORT_SOCKET_TIMEOUT_S))
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=IDLE_CLOSE_DEADLINE_S) as idle:
            started = time.monotonic()
            self.assertEqual(idle.recv(1), b"", "the server did not close the idle connection")
            self.assertGreaterEqual(time.monotonic() - started, SHORT_SOCKET_TIMEOUT_S / 2)

    def test_a_stream_ends_with_the_connection(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        resp = self._post(conn, COMPLETIONS_PATH, json.dumps({"stream": True, "messages": []}).encode())
        raw = resp.read().decode()
        self.assertEqual(resp.getheader("Connection"), "close")
        self.assertTrue(raw.rstrip().endswith("data: [DONE]"))
        frames = [json.loads(line[len("data: ") :]) for line in raw.splitlines() if line.startswith("data: {")]
        self.assertEqual(frames[-1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(
            "".join(frame["choices"][0]["delta"]["content"] for frame in frames),
            "Mock fleet status verified: all virtual clusters reachable and healthy.",
        )


class _Referent:
    """An object a weak reference can point at."""


class TestSigtermHandler(unittest.TestCase):
    def test_a_sigterm_taken_inside_a_weakref_callback_still_stops_the_server(self) -> None:
        # Python runs a signal handler in the frame the main thread is in. When
        # that frame is a weakref callback, an exception the handler raises is
        # printed and dropped, so a handler that stops the server by raising
        # leaves it running. The callback below puts the handler in that frame.
        srv = ThreadingHTTPServer((LOOPBACK_HOST, 0), make_handler(MockLLMState(sse_delay_ms=0)))
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True
        )
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        on_sigterm = make_sigterm_handler(srv)
        referent = _Referent()
        ref = weakref.ref(referent, lambda _ref: on_sigterm(signal.SIGTERM, None))
        del referent
        self.assertIsNone(ref())
        thread.join(STOP_DEADLINE_S)
        self.assertFalse(thread.is_alive(), "serve_forever did not return after the SIGTERM handler ran")


class TestProcess(unittest.TestCase):
    def _cleanup_proc(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=STOP_DEADLINE_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=STOP_DEADLINE_S)
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    def _read_stderr(self, proc: subprocess.Popen[bytes]) -> str:
        if proc.stderr is None:
            return ""
        return proc.stderr.read().decode(ENCODING_UTF8, errors="replace")

    def _fail_startup(
        self, proc: subprocess.Popen[bytes], reason: str, *, expect_exit: bool = False
    ) -> NoReturn:
        returncode = proc.poll()
        if returncode is None and expect_exit:
            try:
                returncode = proc.wait(timeout=STOP_DEADLINE_S)
            except subprocess.TimeoutExpired:
                pass
        if returncode is None:
            proc.terminate()
            try:
                proc.wait(timeout=STOP_DEADLINE_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=STOP_DEADLINE_S)
        stderr = self._read_stderr(proc)
        self.fail(f"{reason}; returncode={returncode}; stderr={stderr!r}")

    def _read_ready_port(self, proc: subprocess.Popen[bytes], deadline: float) -> int:
        assert proc.stdout is not None
        buf = bytearray()
        fd = proc.stdout.fileno()
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stdout_text = buf.decode(ENCODING_UTF8, errors="replace")
                    self._fail_startup(proc, f"timed out waiting for ready line; stdout={stdout_text!r}")
                if not sel.select(timeout=remaining):
                    continue
                chunk = os.read(fd, READ_CHUNK_BYTES)
                if not chunk:
                    stdout_text = buf.decode(ENCODING_UTF8, errors="replace")
                    self._fail_startup(
                        proc,
                        f"stdout closed before ready line; stdout={stdout_text!r}",
                        expect_exit=True,
                    )
                buf.extend(chunk)
                if b"\n" in buf:
                    line = bytes(buf).splitlines()[0].decode(ENCODING_UTF8, errors="replace").strip()
                    if not line.startswith(READY_LINE_PREFIX):
                        self._fail_startup(proc, f"unexpected startup line: {line!r}")
                    try:
                        _, port_text = line[len(READY_LINE_PREFIX) :].rsplit(":", 1)
                        return int(port_text)
                    except ValueError:
                        self._fail_startup(proc, f"invalid port in startup line: {line!r}")

    def test_sigterm_stops_the_server_with_exit_0(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-m", "mocks.llm.server", "--port=0"],
            cwd=REPO_ROOT,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self._cleanup_proc, proc)
        deadline = time.monotonic() + START_DEADLINE_S
        port = self._read_ready_port(proc, deadline)
        while True:
            conn = http.client.HTTPConnection(LOOPBACK_HOST, port, timeout=HEALTH_PROBE_TIMEOUT_S)
            try:
                conn.request("GET", HEALTH_PATH)
                resp = conn.getresponse()
                resp.read()
                if resp.status == HTTPStatus.OK:
                    break
            except (OSError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            if time.monotonic() > deadline or proc.poll() is not None:
                self._fail_startup(proc, f"server on port {port} did not answer {HEALTH_PATH}")
            time.sleep(POLL_INTERVAL_S)
        proc.send_signal(signal.SIGTERM)
        try:
            returncode = proc.wait(timeout=STOP_DEADLINE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=STOP_DEADLINE_S)
            stderr = self._read_stderr(proc)
            self.fail(
                f"server did not exit within {STOP_DEADLINE_S}s of SIGTERM; stderr={stderr!r}"
            )
        stderr = self._read_stderr(proc)
        self.assertEqual(returncode, 0, f"expected exit 0 on SIGTERM; stderr={stderr!r}")


class TestMockLLMServer(unittest.TestCase):
    def _post_completions(self, port: int, body: bytes) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection(LOOPBACK_HOST, port, timeout=REQUEST_TIMEOUT_S)
        try:
            conn.request(
                "POST",
                COMPLETIONS_PATH,
                body=body,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_scripted_llm_tool_call_and_streaming(self) -> None:
        state = MockLLMState(sse_delay_ms=1)
        srv = ThreadingHTTPServer((LOOPBACK_HOST, 0), make_handler(state))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True)
        thread.start()
        try:
            status, raw_body = self._post_completions(
                port,
                json.dumps(
                    {
                        "model": "mock",
                        "messages": [{"role": "user", "content": "Run fleet-audit"}],
                        "tools": [{"type": "function", "function": {"name": "terminal"}}],
                    }
                ).encode(ENCODING_UTF8),
            )
            self.assertEqual(status, HTTPStatus.OK)
            data = json.loads(raw_body.decode(ENCODING_UTF8))
            self.assertEqual(data["choices"][0]["finish_reason"], "tool_calls")
            self.assertEqual(
                data["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
                "terminal",
            )

            # Streaming tool calls include the OpenAI SSE index field.
            status, raw_tool_bytes = self._post_completions(
                port,
                json.dumps(
                    {
                        "model": "mock",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Investigate incident"}],
                        "tools": [{"type": "function", "function": {"name": "terminal"}}],
                    }
                ).encode(ENCODING_UTF8),
            )
            self.assertEqual(status, HTTPStatus.OK)
            raw_tool_sse = raw_tool_bytes.decode(ENCODING_UTF8)
            self.assertIn("data: [DONE]", raw_tool_sse)
            first_data = next(
                line[len("data: ") :]
                for line in raw_tool_sse.splitlines()
                if line.startswith("data: {")
            )
            chunk = json.loads(first_data)
            delta_calls = chunk["choices"][0]["delta"]["tool_calls"]
            self.assertEqual(delta_calls[0]["index"], 0)
            self.assertEqual(delta_calls[0]["function"]["name"], "terminal")

            status, raw_stream_bytes = self._post_completions(
                port,
                json.dumps(
                    {
                        "model": "mock",
                        "stream": True,
                        "messages": [
                            {"role": "user", "content": "Run fleet-audit"},
                            {"role": "tool", "content": "ok"},
                        ],
                    }
                ).encode(ENCODING_UTF8),
            )
            self.assertEqual(status, HTTPStatus.OK)
            raw = raw_stream_bytes.decode(ENCODING_UTF8)
            self.assertIn("data: [DONE]", raw)
            self.assertIn("Audit sweep completed", raw)
            self.assertEqual(state.snapshot()["requests"], 3)

            # Prompt carrying both markers chooses fleet-audit on both turns.
            status, both_bytes = self._post_completions(
                port,
                json.dumps(
                    {
                        "model": "mock",
                        "messages": [
                            {"role": "system", "content": "Escalate any incident found"},
                            {"role": "user", "content": "Run fleet-audit"},
                        ],
                        "tools": [{"type": "function", "function": {"name": "terminal"}}],
                    }
                ).encode(ENCODING_UTF8),
            )
            self.assertEqual(status, HTTPStatus.OK)
            both_data = json.loads(both_bytes.decode(ENCODING_UTF8))
            self.assertIn(
                "get deploy",
                both_data["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"],
            )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_malformed_post_bodies_return_400(self) -> None:
        state = MockLLMState(sse_delay_ms=0)
        srv = ThreadingHTTPServer((LOOPBACK_HOST, 0), make_handler(state))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True)
        thread.start()
        try:
            for bad_body in (b"[1, 2, 3]", b"null", b"\xff\xfe", b"{not-json"):
                status, _ = self._post_completions(port, bad_body)
                self.assertEqual(status, HTTPStatus.BAD_REQUEST)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
