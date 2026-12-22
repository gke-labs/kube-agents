"""Tests for delegate_client: a helper script's client for its delegate socket."""

import io
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from unittest import mock

import delegate_client as dc

ADVERTISED = {
    "delegateTargets": {
        "scriptChildren": True,
        "widthMax": 4,
        "targets": [
            {"name": "helpers-cluster", "scriptsOnly": True, "scripts": ["stall-scan"]},
            {"name": "scanner", "scripts": ["drift-record"]},
        ],
    },
    "scopeClusters": {"count": 1, "clusters": [{"project": "p1", "location": "us-east1", "cluster": "prod"}]},
}


class FakeWorker:
    """A unix socket answering each connection's one request with the next reply, recording the request."""

    def __init__(self, path, replies):
        self.requests, self.replies = [], list(replies)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while self.replies:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                decoder, buf = json.JSONDecoder(), ""
                while True:
                    buf += conn.recv(4096).decode("utf-8")
                    try:
                        req, _ = decoder.raw_decode(buf)
                        break
                    except ValueError:
                        continue
                self.requests.append(req)
                conn.sendall((json.dumps(self.replies.pop(0)) + "\n").encode("utf-8"))

    def close(self):
        self.sock.close()


class DelegateClientTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.sock = os.path.join(self.dir, "d.sock")
        self.targets = os.path.join(self.dir, "targets.json")
        with open(self.targets, "w", encoding="utf-8") as f:
            json.dump(ADVERTISED, f)
        env = mock.patch.dict(os.environ, {dc.SOCKET_ENV: self.sock, dc.TARGETS_FILE_ENV: self.targets})
        env.start()
        self.addCleanup(env.stop)

    def worker(self, *replies):
        w = FakeWorker(self.sock, replies)
        self.addCleanup(w.close)
        return w

    def test_every_call_fails_closed_without_a_socket(self):
        with mock.patch.dict(os.environ, {dc.SOCKET_ENV: ""}):
            for call in (dc.targets, dc.wait, lambda: dc.delegate([{"addressee": "helpers-cluster", "script": "stall-scan"}])):
                with self.assertRaises(dc.NoDelegateSocket) as ctx:
                    call()
                self.assertIn("no delegate socket", str(ctx.exception))

    def test_the_command_exits_non_zero_saying_no_delegate_socket(self):
        with mock.patch.dict(os.environ, {dc.SOCKET_ENV: ""}):
            for argv in (["targets"], ["wait"], ["delegate", "[]"]):
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertNotEqual(dc.main(argv), 0)
                self.assertIn("no delegate socket", err.getvalue())

    def test_targets_is_the_files_content(self):
        self.assertEqual(dc.targets(), ADVERTISED)

    def test_one_task_goes_as_the_single_shape_and_several_as_a_batch(self):
        w = self.worker({"ok": True, "message": "delegated to helpers-cluster"}, {"ok": True, "message": "delegated 2 tasks"})
        one = {"addressee": "helpers-cluster", "script": "stall-scan", "parameters": {"cluster": "prod"}}
        self.assertEqual(dc.delegate([one]), "delegated to helpers-cluster")
        self.assertEqual(dc.delegate([one, {"addressee": "scanner", "script": "drift-record"}]), "delegated 2 tasks")
        self.assertEqual(
            w.requests,
            [
                {"addressee": "helpers-cluster", "script": "stall-scan", "parameters": {"cluster": "prod"}},
                {
                    "tasks": [
                        {"addressee": "helpers-cluster", "script": "stall-scan", "parameters": {"cluster": "prod"}},
                        {"addressee": "scanner", "script": "drift-record"},
                    ]
                },
            ],
        )

    def test_a_model_or_unadvertised_task_is_refused_and_nothing_is_sent(self):
        w = self.worker({"ok": True, "message": "never"})
        for tasks in (
            [{"addressee": "helpers-cluster", "text": "sweep the clusters"}],
            [{"addressee": "helpers-cluster", "script": "stall-scan", "text": "run it"}],
            [{"addressee": "helpers-cluster", "script": "drift-record"}],
            [{"addressee": "elsewhere", "script": "stall-scan"}],
            [{"script": "stall-scan"}],
            [{"addressee": "helpers-cluster", "script": "stall-scan"}, {"addressee": "scanner", "text": "look"}],
        ):
            with self.subTest(tasks=tasks), self.assertRaises(dc.DelegateError):
                dc.delegate(tasks)
        self.assertEqual(w.requests, [])

    def test_no_script_is_sent_when_the_run_offers_no_script_children(self):
        off = json.loads(json.dumps(ADVERTISED))
        off["delegateTargets"]["scriptChildren"] = False
        with open(self.targets, "w", encoding="utf-8") as f:
            json.dump(off, f)
        w = self.worker({"ok": True, "message": "never"})
        with self.assertRaises(dc.DelegateError):
            dc.delegate([{"addressee": "helpers-cluster", "script": "stall-scan"}])
        self.assertEqual(w.requests, [])

    def test_wait_sends_the_wait_kind_and_returns_each_result(self):
        results = [
            {"entry": 1, "target": "helpers-cluster", "state": "unreported", "text": ""},
            {"entry": 2, "target": "helpers-cluster", "state": "completed", "text": "prod ok"},
        ]
        w = self.worker({"ok": True, "message": "deadline-reserve", "results": results})
        self.assertEqual(dc.wait(), results)
        self.assertEqual(w.requests, [{"kind": "wait"}])

    def test_wait_reads_an_entry_it_cannot_use_as_none_named(self):
        # Every task can go to one target, so the entry is what pairs a
        # result with its task; a value that is not a count is 0, never a
        # guess, and an older worker's result without one reads as 0 too.
        results = [
            {"entry": "1", "target": "t", "state": "completed", "text": ""},
            {"entry": True, "target": "t", "state": "completed", "text": ""},
            {"entry": -2, "target": "t", "state": "completed", "text": ""},
            {"target": "t", "state": "completed", "text": ""},
        ]
        self.worker({"ok": True, "message": "settled", "results": results})
        self.assertEqual([r["entry"] for r in dc.wait()], [0, 0, 0, 0])

    def test_a_refusal_from_the_worker_raises_its_message(self):
        self.worker({"ok": False, "message": "a delegation round is still live"})
        with self.assertRaises(dc.DelegateError) as ctx:
            dc.delegate([{"addressee": "helpers-cluster", "script": "stall-scan"}])
        self.assertIn("still live", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
