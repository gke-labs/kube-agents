"""Unit tests for mocks/llm/server.py."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from mocks.llm.server import MockLLMState, make_handler


class TestMockLLMServer(unittest.TestCase):
    def test_scripted_llm_tool_call_and_streaming(self) -> None:
        state = MockLLMState(sse_delay_ms=1)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "mock",
                        "messages": [{"role": "user", "content": "Run fleet-audit"}],
                        "tools": [{"type": "function", "function": {"name": "terminal"}}],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["choices"][0]["finish_reason"], "tool_calls")
            self.assertEqual(
                data["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
                "terminal",
            )

            # Streaming tool calls include the OpenAI SSE index field.
            req_stream_tool = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "mock",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Investigate incident"}],
                        "tools": [{"type": "function", "function": {"name": "terminal"}}],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_stream_tool, timeout=5) as resp:
                raw_tool_sse = resp.read().decode("utf-8")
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

            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "mock",
                        "stream": True,
                        "messages": [
                            {"role": "user", "content": "Run fleet-audit"},
                            {"role": "tool", "content": "ok"},
                        ],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
            self.assertIn("data: [DONE]", raw)
            self.assertIn("Audit sweep completed", raw)
            self.assertEqual(state.snapshot()["requests"], 3)

            # Prompt carrying both markers chooses fleet-audit on both turns.
            req_both = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "mock",
                        "messages": [
                            {"role": "system", "content": "Escalate any incident found"},
                            {"role": "user", "content": "Run fleet-audit"},
                        ],
                        "tools": [{"type": "function", "function": {"name": "terminal"}}],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_both, timeout=5) as resp:
                both_data = json.loads(resp.read().decode("utf-8"))
            self.assertIn(
                "get deploy",
                both_data["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"],
            )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_malformed_post_bodies_return_400(self) -> None:
        state = MockLLMState(sse_delay_ms=0)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            for bad_body in (b"[1, 2, 3]", b"null", b"\xff\xfe", b"{not-json"):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/chat/completions",
                    data=bad_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
