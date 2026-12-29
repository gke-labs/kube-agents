"""hack/ci-connectivity-ping.py: one agent turn through the inject door (#10236).

Against a fake inject door served in-process: it passes only on a completed
terminal for the task it submitted with a reply posted, reports every other
end as a failure with its reason, sends the token as a bearer header, and
reads it from the environment alone.
"""

import importlib.util
import json
import pathlib
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("ci_connectivity_ping", REPO_ROOT / "hack" / "ci-connectivity-ping.py")
ping_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ping_mod)

TOKEN = "test-token"


class FakeDoor:
    """An inject door: answers the submit with `submit`, and each read with
    the next of `reads` (the last one repeats)."""

    def __init__(self, submit, reads):
        self.submit, self.reads, self.seen = submit, list(reads), []
        door = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                door.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
                code, resp = door.submit
                self._reply(code, resp)

            def do_GET(self):
                door.seen.append(("GET", self.path, self.headers.get("Authorization"), None))
                body = door.reads.pop(0) if len(door.reads) > 1 else door.reads[0]
                self._reply(200, body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()


ACCEPTED = (200, {"accepted": True, "taskId": "task-1", "conversation": "inject:c1"})
TASK = {"kind": "task", "taskId": "task-1", "state": "working"}
PLACEHOLDER = {"kind": "post", "messageId": "m1", "text": "⏳ submitted…"}
EDITED = {"kind": "edit", "messageId": "m1", "text": "✅ completed"}
ANSWER = {"kind": "post", "messageId": "m2", "text": "pong"}
REPORT = {"kind": "post", "messageId": "m3", "text": "a card's report", "report": True}
DONE = {"kind": "terminal", "taskId": "task-1", "state": "completed"}


def run(door, deadline=30):
    # No real sleeping, and a clock that moves a second per read.
    t = [0.0]

    def clock():
        return t[0]

    def sleep(_):
        t[0] += 1

    return ping_mod.ping(door.base, TOKEN, "c1", deadline, 1, clock=clock, sleep=sleep)


class ConnectivityPingTest(unittest.TestCase):
    def door(self, submit, reads):
        d = FakeDoor(submit, reads)
        self.addCleanup(d.close)
        return d

    def test_a_completed_turn_with_a_reply_passes(self):
        d = self.door(ACCEPTED, [
            {"entries": [TASK, PLACEHOLDER]},
            {"entries": [TASK, PLACEHOLDER, EDITED, ANSWER, DONE]},
        ])
        ok, msg = run(d)
        self.assertTrue(ok, msg)
        post = d.seen[0]
        self.assertEqual(post[:3], ("POST", "/inject", f"Bearer {TOKEN}"))
        self.assertEqual(post[3], {"conversation": "c1", "author": "devops-bench", "text": "ping", "messageId": "c1"})
        self.assertEqual(d.seen[1][:3], ("GET", "/conversations/c1", f"Bearer {TOKEN}"))

    def test_the_placeholder_or_a_report_alone_is_no_reply(self):
        # The gateway always posts its status placeholder; a completed task
        # whose only posts are that (edited or not) or a relayed report did
        # not answer.
        for entries in ([TASK, PLACEHOLDER, DONE], [TASK, PLACEHOLDER, EDITED, DONE],
                        [TASK, PLACEHOLDER, EDITED, REPORT, DONE]):
            d = self.door(ACCEPTED, [{"entries": entries}])
            ok, msg = run(d)
            self.assertFalse(ok, entries)
            self.assertIn("reply posted: False", msg)

    def test_another_tasks_answer_is_not_this_ones(self):
        # An earlier task's answer, before this task's marker, doesn't count.
        entries = [{"kind": "task", "taskId": "task-0"}, {"kind": "post", "messageId": "m0", "text": "old answer"},
                   TASK, PLACEHOLDER, EDITED, DONE]
        d = self.door(ACCEPTED, [{"entries": entries}])
        ok, _ = run(d)
        self.assertFalse(ok)

    def test_the_author_is_the_one_the_operator_admits(self):
        # The inject door's principal map admits one author; any other is
        # refused as unverified, every attempt.
        src = (REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_a2a_manifests.go").read_text(encoding="utf-8")
        import re
        match = re.search(r'^\s*a2aInjectAuthor\s*=\s*"([^"]+)"', src, re.MULTILINE)
        self.assertIsNotNone(match, "a2aInjectAuthor not found in the operator")
        self.assertEqual(ping_mod.AUTHOR, match.group(1))

    def test_a_failed_or_replyless_turn_fails_with_its_reason(self):
        d = self.door(ACCEPTED, [{"entries": [TASK, PLACEHOLDER, {"kind": "terminal", "taskId": "task-1", "state": "failed", "reason": "model-error"}]}])
        ok, msg = run(d)
        self.assertFalse(ok)
        self.assertIn("ended failed", msg)
        self.assertIn("model-error", msg)
        d = self.door(ACCEPTED, [{"entries": [TASK, DONE]}])
        ok, msg = run(d)
        self.assertFalse(ok)
        self.assertIn("reply posted: False", msg)
        # A failed task can still post: the answer alone doesn't pass it.
        d = self.door(ACCEPTED, [{"entries": [TASK, ANSWER, {"kind": "terminal", "taskId": "task-1", "state": "failed", "reason": "model-error"}]}])
        ok, msg = run(d)
        self.assertFalse(ok)
        self.assertIn("ended failed", msg)
        self.assertIn("reply posted: True", msg)

    def test_another_tasks_terminal_is_not_this_ones(self):
        d = self.door(ACCEPTED, [{"entries": [{"kind": "post", "text": "x"}, {"kind": "terminal", "taskId": "task-0", "state": "completed"}]}])
        ok, msg = run(d, deadline=3)
        self.assertFalse(ok)
        self.assertIn("no terminal for task task-1 within 3s", msg)

    def test_a_refused_or_failed_submit_fails(self):
        d = self.door((200, {"accepted": False, "taskId": "task-9", "refusal": "unverified-author"}), [{"entries": []}])
        ok, msg = run(d)
        self.assertFalse(ok)
        self.assertIn("inject refused", msg)
        d = self.door((401, {"error": "bad token"}), [{"entries": []}])
        ok, msg = run(d)
        self.assertFalse(ok)
        self.assertIn("inject HTTP 401", msg)
        ok, msg = ping_mod.ping("http://127.0.0.1:1", TOKEN, "c1", 5, 1)
        self.assertFalse(ok)
        self.assertIn("inject failed", msg)

    def test_the_token_comes_from_the_environment_alone(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INJECT_TOKEN", None)
            self.assertEqual(ping_mod.main(["--base", "http://127.0.0.1:1", "--conversation", "c", "--deadline", "1"]), 2)
        with self.assertRaises(SystemExit):
            ping_mod.main(["--base", "x", "--conversation", "c", "--deadline", "1", "--token", "t"])


if __name__ == "__main__":
    unittest.main()
