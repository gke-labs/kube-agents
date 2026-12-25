"""Tests for helper_state.py, against the real store client and a stand-in broker.

The broker below keeps the store in memory and applies the parts of the
broker's own-stream rule a helper meets: the task credential's builtin
schedule trigger must name the request's stream, the key must be the install's
publish key, a state record must be named for the credential's task and is
written once, `latest` must be a byte copy of a ring entry, and a ring entry's
writer is stamped `builtin-schedule:<stream>:<task>`.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
# report_status is the fleet-audit skill's; the worker image copies it flat beside this module.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts"))
import helper_state  # noqa: E402
import report_status  # noqa: E402

STREAM = "stall-watch"
PUBLISH_REPO = "acme/fleet"
PUBLISH_KEY = "acme%2Ffleet"
TOKEN = helper_state.report_status.FAILURE_TOKEN_RE


def task_token(task: str, stream: str | None) -> str:
    def segment(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    nats = {"type": "task", "task": task, "tier": "unattended"}
    if stream is not None:
        nats["trigger"] = {"name": f"schedule/{stream}", "origin": "builtin", "stream": stream}
    return f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"


def claims(token: str) -> dict:
    segment = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))["nats"]


class FakeBroker:
    """The audit-report routes a helper uses, in memory, per stream."""

    def __init__(self):
        self.records: dict[tuple[str, str], bytes] = {}
        self.ring: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.latest: dict[str, tuple[bytes, str]] = {}
        self.refusals: list[tuple[str, str, str]] = []
        self.unavailable = False
        # Answer a state record's PUT 409 as the listener does for a store path it can't use.
        self.path_conflict = False
        # The listener's had-builtin-run mark (#10820): a stream gets it once
        # a builtin run's ring entry or latest and that run's saved record are
        # both there, and keeps it. A marked stream's seed read is refused 409.
        self.marks: set[str] = set()
        broker = self
        prefix = "/v1/audit-reports/"

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, body=None, writer=None, raw=None):
                data = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
                self.send_response(status)
                if writer:
                    self.send_header("X-Report-Writer", writer)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def route(self):
                """(stream, rest, task) once the own-stream rule admits the request; None after a refusal."""
                if broker.unavailable:
                    self.answer(503, {"status": "unavailable"})
                    return None
                path = urllib.parse.urlsplit(self.path).path
                parts = path[len(prefix):].split("/")
                token = self.headers.get("X-Kube-Agents-Task-Credential") or ""
                nats = claims(token) if token else {}
                trigger = nats.get("trigger") or {}
                rule = None
                if not path.startswith(prefix) or len(parts) < 3:
                    rule = "audit-report.own-stream-route"
                elif trigger.get("origin") != "builtin" or trigger.get("name") != f"schedule/{parts[0]}" or trigger.get("stream") != parts[0]:
                    rule = "audit-report.trigger-stream"
                elif parts[1] != PUBLISH_KEY:
                    rule = "audit-report.repository-key"
                if rule:
                    broker.refusals.append((self.command, path, rule))
                    self.answer(403, {"rule": rule})
                    return None
                return parts[0], parts[2:], nats.get("task")

            def do_GET(self):  # noqa: N802
                routed = self.route()
                if routed is None:
                    return None
                stream, rest, _ = routed
                if rest == ["runs", "state-seed"] and broker.mark_if_due(stream):
                    return self.answer(409, report_status.LISTENER_SEED_SUPERSEDED)
                if rest == ["latest"] and stream in broker.latest:
                    data, writer = broker.latest[stream]
                    return self.answer(200, writer=writer, raw=data)
                if rest == ["runs"]:
                    return self.answer(200, sorted(stamp for s, stamp in broker.ring if s == stream))
                if len(rest) == 2 and rest[0] == "runs":
                    name = rest[1]
                    if (stream, name) in broker.ring:
                        data, writer = broker.ring[(stream, name)]
                        return self.answer(200, writer=writer, raw=data)
                    if (stream, name) in broker.records:
                        return self.answer(200, raw=broker.records[(stream, name)])
                return self.answer(404, {"error": "not found"})

            def do_PUT(self):  # noqa: N802
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                routed = self.route()
                if routed is None:
                    return None
                stream, rest, task = routed
                writer = f"builtin-schedule:{stream}:{task}"
                if rest == ["latest"]:
                    if not any(entry[0] == data for (s, _), entry in broker.ring.items() if s == stream):
                        return self.answer(409, {"error": "latest is not a ring entry"})
                    broker.latest[stream] = (data, writer)
                    return self.answer(204)
                name = rest[1]
                if name.startswith("state-"):
                    if broker.path_conflict:
                        return self.answer(409, {"error": "a symlink or a non-directory is on the store path"})
                    if name != f"state-{task}":
                        broker.refusals.append(("PUT", name, "audit-report.run-record"))
                        return self.answer(403, {"rule": "audit-report.run-record"})
                    if (stream, name) in broker.records and broker.records[(stream, name)] != data:
                        return self.answer(409, {"error": "written already"})
                    broker.records[(stream, name)] = data
                    broker.mark_if_due(stream)
                    return self.answer(204)
                broker.ring[(stream, name)] = (data, writer)
                broker.mark_if_due(stream)
                return self.answer(204)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def mark_if_due(self, stream: str) -> bool:
        """Whether `stream` has the mark, leaving it when a builtin entry's task has a saved record."""
        if stream not in self.marks:
            writers = [w for (s, _), (_, w) in self.ring.items() if s == stream]
            if stream in self.latest:
                writers.append(self.latest[stream][1])
            prefix = f"builtin-schedule:{stream}:"
            if any(w.startswith(prefix) and (stream, f"state-{w[len(prefix):]}") in self.records for w in writers):
                self.marks.add(stream)
        return stream in self.marks

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def record(self, stream: str, task: str) -> dict:
        return json.loads(self.records[(stream, f"state-{task}")])

    def latest_body(self, stream: str) -> dict:
        return json.loads(self.latest[stream][0])


class HelperStateTestCase(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker()
        self.addCleanup(self.broker.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.token_file = self.tmp / "task-token"
        env = mock.patch.dict(os.environ, {
            "CREDENTIAL_PROXY_URL": self.broker.url,
            "CREDENTIAL_PROXY_TASK_TOKEN_FILE": str(self.token_file),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CREDENTIAL_PROXY_TOKEN_FILE", None)
        os.environ.pop("KA_PARAM_DRY_RUN", None)
        repo = mock.patch.object(helper_state.gitops_workspace, "report_publish_repository", return_value=PUBLISH_REPO)
        repo.start()
        self.addCleanup(repo.stop)
        quiet = mock.patch.object(helper_state, "_stderr_line")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.as_task("task-1")

    def as_task(self, task: str, stream: str | None = STREAM) -> None:
        self.token_file.write_text(task_token(task, stream))

    def failure(self, **extra) -> dict:
        return {"stage": "tick", "detail": "RuntimeError: boom", "error_class": "RuntimeError", **extra}

    def run_ok(self, task: str, state: dict, summary: dict | None = None, stream: str = STREAM):
        self.as_task(task, stream)
        loaded = helper_state.load(stream)
        transition = helper_state.classify(loaded, None)
        helper_state.save_ok(stream, state, summary or {})
        return loaded, transition

    def run_failed(self, task: str, failure: dict | None = None, stream: str = STREAM):
        self.as_task(task, stream)
        loaded = helper_state.load(stream)
        transition = helper_state.classify(loaded, failure or self.failure())
        helper_state.save_failed(stream, loaded, transition.failure)
        return loaded, transition


class StreamNameTest(unittest.TestCase):
    def test_the_base_stream_off_a_canary(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(STREAM, helper_state.stream_name(STREAM))

    def test_the_canary_stream_when_dry_run_is_exactly_true(self):
        with mock.patch.dict(os.environ, {"KA_PARAM_DRY_RUN": "true"}, clear=True):
            self.assertEqual(STREAM + "-canary", helper_state.stream_name(STREAM))
        for value in ("false", "", "True", "1", "yes", " true"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"KA_PARAM_DRY_RUN": value}, clear=True):
                self.assertEqual(STREAM, helper_state.stream_name(STREAM))


class TaskIdTest(HelperStateTestCase):
    def test_the_task_credentials_task(self):
        self.assertEqual("task-1", helper_state.task_id())

    def test_no_credential_is_an_error_not_a_made_up_id(self):
        self.token_file.unlink()
        with self.assertRaises(RuntimeError):
            helper_state.task_id()
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_TASK_TOKEN_FILE": ""}):
            with self.assertRaises(RuntimeError):
                helper_state.task_id()

    def test_the_prefix_is_the_stores(self):
        self.assertEqual(report_status.STATE_RECORD_PREFIX, helper_state.STATE_PREFIX)
        self.assertEqual("no_forge%2Flocal", report_status.broker_store_key(helper_state.NO_FORGE_REPO))


class LoadTest(HelperStateTestCase):
    def test_a_first_run_loads_none(self):
        self.assertIsNone(helper_state.load(STREAM))

    def test_the_last_published_runs_record(self):
        self.run_ok("task-1", {"seen": [1]})
        self.as_task("task-2")
        self.assertEqual(
            ("task-1", {"run_id": "task-1", "v": 1, "state": {"seen": [1]}, "failure": None}),
            helper_state.load(STREAM),
        )

    def test_runs_that_published_and_saved_nothing_fail_closed(self):
        self.run_ok("task-1", {"seen": [1]})
        del self.broker.records[(STREAM, "state-task-1")]
        self.as_task("task-2")
        with self.assertRaises(report_status.ReportStoreError):
            helper_state.load(STREAM)

    def test_a_store_that_cannot_answer_fails_closed(self):
        self.broker.unavailable = True
        with self.assertRaises(report_status.ReportStoreUnavailable):
            helper_state.load(STREAM)

    def test_a_refused_read_fails_closed(self):
        with mock.patch.object(helper_state.gitops_workspace, "report_publish_repository", return_value="acme/other"):
            with self.assertRaises(report_status.ReportStoreError):
                helper_state.load(STREAM)
        self.assertEqual("audit-report.repository-key", self.broker.refusals[-1][2])

    def test_a_stream_that_is_not_the_triggers_is_refused_before_any_request(self):
        self.as_task("task-1", "other-stream")
        with self.assertRaises(ValueError) as caught:
            helper_state.load(STREAM)
        self.assertIn("'stall-watch'", str(caught.exception))
        self.assertIn("'other-stream'", str(caught.exception))
        self.assertEqual([], self.broker.refusals)
        # The canary's stream on a live row's credential is the same mistake.
        self.as_task("task-1", STREAM)
        with self.assertRaises(ValueError):
            helper_state.load(STREAM + "-canary")

    def test_a_credential_with_no_trigger_is_left_to_the_broker(self):
        self.as_task("task-1", None)
        with self.assertRaises(report_status.ReportStoreError) as caught:
            helper_state.load(STREAM)
        self.assertNotIsInstance(caught.exception, ValueError)
        self.assertEqual("audit-report.trigger-stream", self.broker.refusals[-1][2])

    def test_a_foreign_record_fails_closed(self):
        foreign = {
            "sa_role_watch's": {"identities": {}, "project_errors": {}, "updated_at": "x", "run_id": "task-1"},
            "a bare seed state": {"episodes": {}},
            "another version": {"run_id": "task-1", "v": 2, "state": {}, "failure": None},
            "no version": {"run_id": "task-1", "state": {}, "failure": None},
            "a boolean version": {"run_id": "task-1", "v": True, "state": {}, "failure": None},
            "a string version": {"run_id": "task-1", "v": "1", "state": {}, "failure": None},
            "no state": {"run_id": "task-1", "v": 1, "failure": None},
        }
        self.run_ok("task-1", {})
        self.as_task("task-2")
        for name, record in foreign.items():
            with self.subTest(name):
                self.broker.records[(STREAM, "state-task-1")] = json.dumps(record).encode()
                with self.assertRaises(ValueError):
                    helper_state.load(STREAM)
        self.broker.records[(STREAM, "state-task-1")] = json.dumps(
            {"run_id": "task-1", "v": 1, "state": None, "failure": None}).encode()
        self.assertIsNone(helper_state.load(STREAM)[1]["state"])

    def test_a_record_shaped_seed_loads(self):
        seed = {"run_id": "seed", "v": 1, "state": {"n": 0}, "failure": None}
        self.broker.records[(STREAM, "state-seed")] = json.dumps(seed).encode()
        self.assertEqual(("seed", seed), helper_state.load(STREAM))

    def test_a_marked_stream_loads_its_runs_record_not_the_seed(self):
        # #10820: once a run saved and published, the listener refuses the
        # seed, and load returns the run's record without reading it.
        seed = {"run_id": "seed", "v": 1, "state": {"n": 0}, "failure": None}
        self.broker.records[(STREAM, "state-seed")] = json.dumps(seed).encode()
        self.run_ok("task-1", {"n": 1})
        self.assertIn(STREAM, self.broker.marks)
        self.as_task("task-2")
        self.assertEqual(
            ("task-1", {"run_id": "task-1", "v": 1, "state": {"n": 1}, "failure": None}),
            helper_state.load(STREAM),
        )

    def test_a_marked_stream_with_no_reachable_record_raises_seed_superseded(self):
        # The mark stays after the run's record is gone: the seed is not a
        # fallback, so load fails closed rather than roll the stream back.
        seed = {"run_id": "seed", "v": 1, "state": {"n": 0}, "failure": None}
        self.broker.records[(STREAM, "state-seed")] = json.dumps(seed).encode()
        self.run_ok("task-1", {"n": 1})
        del self.broker.records[(STREAM, "state-task-1")]
        self.as_task("task-2")
        with self.assertRaises(report_status.SeedSuperseded):
            helper_state.load(STREAM)

    def test_a_run_whose_record_save_failed_leaves_the_stream_unmarked(self):
        # The record is written before the ring entry, so a failed save
        # publishes nothing and the next run still starts from the seed.
        seed = {"run_id": "seed", "v": 1, "state": {"n": 0}, "failure": None}
        self.broker.records[(STREAM, "state-seed")] = json.dumps(seed).encode()
        self.broker.path_conflict = True
        with self.assertRaises(report_status.ReportStoreError):
            self.run_ok("task-1", {"n": 1})
        self.broker.path_conflict = False
        self.assertNotIn(STREAM, self.broker.marks)
        self.as_task("task-2")
        self.assertEqual(("seed", seed), helper_state.load(STREAM))

    def test_a_publish_key_that_cannot_be_read_fails_closed(self):
        with mock.patch.object(helper_state.gitops_workspace, "report_publish_repository", side_effect=RuntimeError("bad list")):
            with self.assertRaises(RuntimeError):
                helper_state.load(STREAM)

    def test_a_record_that_is_not_an_object_fails_closed(self):
        self.run_ok("task-1", {})
        self.broker.records[(STREAM, "state-task-1")] = b"[1]\n"
        with self.assertRaises(ValueError):
            helper_state.load(STREAM)
        self.broker.records[(STREAM, "state-task-1")] = b"not json"
        with self.assertRaises(ValueError):
            helper_state.load(STREAM)

    def test_no_forge_is_the_key_with_no_repository(self):
        with mock.patch.object(helper_state.gitops_workspace, "report_publish_repository", return_value=None):
            with self.assertRaises(report_status.ReportStoreError):
                helper_state.load(STREAM)
        self.assertEqual("audit-report.repository-key", self.broker.refusals[-1][2])
        self.assertIn("/no_forge%2Flocal/", self.broker.refusals[-1][1])


class ClassifyTest(HelperStateTestCase):
    def test_good_after_good_or_nothing(self):
        self.assertEqual(helper_state.Transition(False, False, False, None, None), helper_state.classify(None, None))
        loaded = ("task-0", {"run_id": "task-0", "v": 1, "state": {}, "failure": None})
        self.assertEqual(helper_state.Transition(False, False, False, None, None), helper_state.classify(loaded, None))

    def test_good_after_a_failure_recovers(self):
        previous = {"stage": "tick", "fingerprint": "ab", "first_seen_run": "task-0", "runs": 1}
        loaded = ("task-0", {"run_id": "task-0", "v": 1, "state": {}, "failure": previous})
        self.assertEqual(helper_state.Transition(False, False, True, previous, None), helper_state.classify(loaded, None))

    def test_a_first_failure_is_new_and_starts_its_count(self):
        t = helper_state.classify(None, self.failure())
        self.assertEqual((True, False, False, None), (t.new_failure, t.standing, t.recovered, t.previous))
        self.assertEqual(
            {"stage": "tick", "detail": "RuntimeError: boom", "error_class": "RuntimeError",
             "fingerprint": helper_state.fingerprint("tick", "RuntimeError", "RuntimeError: boom"),
             "first_seen_run": "task-1", "runs": 1},
            t.failure,
        )

    def test_the_same_failure_again_stands_and_counts(self):
        first = helper_state.classify(None, self.failure())
        loaded = ("task-1", {"run_id": "task-1", "v": 1, "state": {}, "failure": first.failure})
        self.as_task("task-2")
        t = helper_state.classify(loaded, self.failure(detail="RuntimeError: boom"))
        self.assertEqual((False, True, False), (t.new_failure, t.standing, t.recovered))
        self.assertEqual(first.failure, t.previous)
        self.assertEqual(("task-1", 2), (t.failure["first_seen_run"], t.failure["runs"]))

    def test_another_failure_is_new(self):
        first = helper_state.classify(None, self.failure())
        loaded = ("task-1", {"run_id": "task-1", "v": 1, "state": {}, "failure": first.failure})
        self.as_task("task-2")
        for other in (self.failure(stage="delegate-unavailable"), self.failure(error_class="OSError"),
                      self.failure(detail="RuntimeError: bang")):
            with self.subTest(other=other):
                t = helper_state.classify(loaded, other)
                self.assertEqual((True, False), (t.new_failure, t.standing))
                self.assertEqual(("task-2", 1), (t.failure["first_seen_run"], t.failure["runs"]))

    def test_a_stage_that_is_not_a_token_is_refused(self):
        for stage in ("", "-tick", "a stage", "tick\n", "x" * 65, None, 3, "étape"):
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                helper_state.classify(None, self.failure(stage=stage))
        self.assertEqual("x" * 64, helper_state.classify(None, self.failure(stage="x" * 64)).failure["stage"])

    def test_a_malformed_failure_is_refused(self):
        for bad in ("boom", self.failure(detail=None), self.failure(error_class=3),
                    self.failure(signature="s" * 257), self.failure(signature=7)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                helper_state.classify(None, bad)

    def test_the_detail_is_kept_to_two_kib(self):
        t = helper_state.classify(None, self.failure(detail="y" * 5000))
        self.assertEqual("y" * helper_state.FAILURE_DETAIL_RECORD_MAX, t.failure["detail"])


class FingerprintTest(unittest.TestCase):
    def test_hex_and_a_reader_token(self):
        mark = helper_state.fingerprint("tick", "RuntimeError", "boom")
        self.assertRegex(mark, r"\A[0-9a-f]{32}\Z")
        self.assertTrue(report_status.FAILURE_TOKEN_RE.fullmatch(mark))

    def test_a_signature_is_used_verbatim_in_place_of_the_detail(self):
        a = helper_state.fingerprint("tick", "Refused", "refused at 2026-12-21T01:02:03Z", "rbac:get:pods")
        b = helper_state.fingerprint("tick", "Refused", "something else entirely", "rbac:get:pods")
        self.assertEqual(a, b)
        # Verbatim: a signature differing only in a number is another signature, unlike a detail.
        self.assertNotEqual(a, helper_state.fingerprint("tick", "Refused", "x", "rbac:get:pods2"))
        self.assertNotEqual(a, helper_state.fingerprint("tick", "Refused", "x", "RBAC:get:pods"))
        self.assertNotEqual(a, helper_state.fingerprint("tick", "Refused", "refused at 2026-12-21T01:02:03Z"))

    def test_a_dotted_word_with_no_digit_is_kept(self):
        self.assertEqual("config.yaml not found", helper_state.normalise_detail("config.yaml not found"))
        self.assertNotEqual(helper_state.normalise_detail("config.yaml not found"),
                            helper_state.normalise_detail("values.yaml not found"))

    def test_failures_differing_in_a_dotted_word_with_no_digit_stay_apart(self):
        """The other direction: a token rule that merges too much hides a new failure."""
        pairs = [
            ("dial api.example.com:443 refused", "dial auth.example.com:443 refused"),
            ("open config.yaml: no such file", "open values.yaml: no such file"),
            ("module requests.adapters failed", "module urllib.request failed"),
        ]
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                self.assertNotEqual(helper_state.fingerprint("tick", "E", a), helper_state.fingerprint("tick", "E", b))

    def test_details_differing_only_in_timestamps_ids_hex_and_numbers_share_it(self):
        pairs = [
            ("read failed at 2026-12-21T01:02:03.123456Z", "read failed at 2026-12-22T11:12:13Z"),
            ("read failed at 2026-12-21 01:02:03+00:00", "read failed at 2027-01-01 00:00:00-05:00"),
            ("run 20261221T010203.123456Z died", "run 20261222T111213.000001Z died"),
            ("task task-3f2a9c1b refused", "task task-77aa01 refused"),
            ("pod web-7d9f8b6c4-xk2pq crashed", "pod web-5c6b7d8e9-ab1cd crashed"),
            ("uid 123e4567-e89b-12d3-a456-426614174000 gone", "uid abcdefab-cdef-abcd-efab-cdefabcdefab gone"),
            ("digest deadbeefcafe gone", "digest abcdefabcdef gone"),
            ("HTTP 503 after 3 tries, 1.5s", "HTTP 504 after 12 tries, 0.25s"),
            ("object 0x7f3a2b1c freed", "object 0x00ff freed"),
            ("timed out after 1.5s", "timed out after 2s"),
            ("dial 10.0.0.12:443 refused", "dial 192.168.1.7:8443 refused"),
            ("exit status 1.", "exit status 137"),
        ]
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                self.assertEqual(helper_state.normalise_detail(a), helper_state.normalise_detail(b))
                self.assertEqual(helper_state.fingerprint("tick", "E", a), helper_state.fingerprint("tick", "E", b))

    def test_details_differing_in_words_do_not(self):
        self.assertNotEqual(
            helper_state.fingerprint("tick", "E", "listing clusters failed at 2026-12-21T01:02:03Z"),
            helper_state.fingerprint("tick", "E", "listing nodes failed at 2026-12-21T01:02:03Z"),
        )

    def test_nothing_left_of_the_detail_falls_back_to_stage_and_class(self):
        fallback = helper_state.fingerprint("tick", "E", "")
        self.assertEqual(fallback, helper_state.fingerprint("tick", "E", "2026-12-21T01:02:03Z 42 task-9f"))
        self.assertEqual(fallback, helper_state.fingerprint("tick", "E", "   "))
        self.assertNotEqual(fallback, helper_state.fingerprint("other", "E", ""))
        self.assertNotEqual(fallback, helper_state.fingerprint("tick", "F", ""))


class SaveOkTest(HelperStateTestCase):
    def test_the_record_then_one_body_for_the_ring_and_latest(self):
        helper_state.save_ok(STREAM, {"seen": ["a"]}, {"lines": ["one"], "coverage": {"read": 1}})
        self.assertEqual({"run_id": "task-1", "v": 1, "state": {"seen": ["a"]}, "failure": None},
                         self.broker.record(STREAM, "task-1"))
        body = self.broker.latest_body(STREAM)
        self.assertEqual({"outcome", "lines", "coverage", "run_id", "finished_at"}, set(body))
        self.assertEqual(("ok", ["one"], {"read": 1}, "task-1"), (body["outcome"], body["lines"], body["coverage"], body["run_id"]))
        ((stamp, (data, writer)),) = [(name, entry) for (s, name), entry in self.broker.ring.items() if s == STREAM]
        self.assertEqual(self.broker.latest[STREAM][0], data)
        self.assertEqual("builtin-schedule:stall-watch:task-1", writer)
        # The ring entry is named for finished_at, as the status view compares them.
        self.assertIsNone(report_status._newer_ring_entry(
            report_status.BrokerReportStore(self.broker.url), STREAM, PUBLISH_REPO, body))
        self.assertTrue(report_status.RUN_NAME_RE.match(stamp + ".json"))
        self.assertFalse(report_status.run_failed(body))

    def test_a_canary_body_is_a_shadow(self):
        with mock.patch.dict(os.environ, {"KA_PARAM_DRY_RUN": "true"}):
            self.as_task("task-1", STREAM + "-canary")
            helper_state.save_ok(helper_state.stream_name(STREAM), {}, {})
        body = self.broker.latest_body(STREAM + "-canary")
        self.assertIs(True, body["shadow"])
        self.assertTrue(report_status.stream_is_shadow({"repos": {PUBLISH_REPO: {"latest": report_status._project_latest(body)}}}))
        self.assertNotIn(STREAM, self.broker.latest)

    def test_a_summary_may_not_set_the_bodys_own_keys(self):
        for key in ("outcome", "failure", "last_good_run", "run_id", "finished_at", "shadow"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                helper_state.save_ok(STREAM, {}, {key: "x"})
        self.assertEqual({}, self.broker.records)

    def test_a_state_over_the_stores_cap_writes_nothing(self):
        with self.assertRaises(ValueError):
            helper_state.save_ok(STREAM, {"big": "z" * report_status.STATE_MAX_BYTES}, {})
        self.assertEqual(({}, {}, {}), (self.broker.records, self.broker.ring, self.broker.latest))

    def test_a_retry_of_the_same_run_rewrites_the_same_record(self):
        helper_state.save_ok(STREAM, {"n": 1}, {})
        helper_state.save_ok(STREAM, {"n": 1}, {})
        self.assertEqual({"n": 1}, self.broker.record(STREAM, "task-1")["state"])

    def test_a_retry_with_another_state_is_run_already_saved_and_publishes_nothing(self):
        helper_state.save_ok(STREAM, {"n": 1}, {})
        ring, latest = dict(self.broker.ring), dict(self.broker.latest)
        with self.assertRaises(helper_state.RunAlreadySaved) as caught:
            helper_state.save_ok(STREAM, {"n": 2}, {})
        self.assertIsInstance(caught.exception, report_status.ReportStoreError)
        self.assertNotIsInstance(caught.exception, report_status.ReportStoreUnavailable)
        self.assertEqual(409, caught.exception.status)
        with self.assertRaises(helper_state.RunAlreadySaved):
            helper_state.save_failed(STREAM, None, helper_state.classify(None, self.failure()).failure)
        self.assertEqual((ring, latest), (self.broker.ring, self.broker.latest))
        self.assertEqual({"n": 1}, self.broker.record(STREAM, "task-1")["state"])

    def test_a_409_with_no_record_there_is_not_run_already_saved(self):
        self.broker.path_conflict = True
        with self.assertRaises(report_status.ReportStoreError) as caught:
            helper_state.save_ok(STREAM, {"n": 1}, {})
        self.assertNotIsInstance(caught.exception, helper_state.RunAlreadySaved)
        self.assertEqual(409, caught.exception.status)
        self.assertEqual(({}, {}), (self.broker.ring, self.broker.latest))

    def test_an_outage_is_not_run_already_saved(self):
        self.broker.unavailable = True
        with self.assertRaises(report_status.ReportStoreUnavailable) as caught:
            helper_state.save_ok(STREAM, {"n": 1}, {})
        self.assertNotIsInstance(caught.exception, helper_state.RunAlreadySaved)

    def test_a_body_over_the_listeners_cap_writes_nothing(self):
        import audit_report_store  # noqa: PLC0415 - the listener, for its cap

        self.assertEqual(audit_report_store.REPORT_MAX_BYTES, helper_state.REPORT_MAX_BYTES)
        with self.assertRaises(ValueError):
            helper_state.save_ok(STREAM, {"n": 1}, {"lines": ["z" * helper_state.REPORT_MAX_BYTES]})
        self.assertEqual(({}, {}, {}), (self.broker.records, self.broker.ring, self.broker.latest))

    def test_the_next_run_loads_it(self):
        self.run_ok("task-1", {"n": 1})
        loaded, transition = self.run_ok("task-2", {"n": 2})
        self.assertEqual("task-1", loaded[0])
        self.assertEqual({"n": 1}, loaded[1]["state"])
        self.assertFalse(transition.recovered)


class SaveFailedTest(HelperStateTestCase):
    STATE = {"episodes": {"c1/ns/pod": {"since": "2026-12-20T00:00:00Z", "alerted": True}}, "cursor": 7}

    def assert_carries_the_loaded_state(self, save_failed=None):
        """A failed run after a good one stores the good run's state, unchanged, and the run after loads it."""
        save_failed = save_failed or helper_state.save_failed
        self.run_ok("task-1", copy.deepcopy(self.STATE))
        self.as_task("task-2")
        loaded = helper_state.load(STREAM)
        before = copy.deepcopy(loaded)
        save_failed(STREAM, loaded, helper_state.classify(loaded, self.failure()).failure)
        self.assertEqual(before, loaded, "save_failed changed what it was handed")
        self.assertEqual(self.STATE, self.broker.record(STREAM, "task-2")["state"])
        self.as_task("task-3")
        self.assertEqual(self.STATE, helper_state.load(STREAM)[1]["state"])

    def test_the_loaded_state_is_carried_unchanged(self):
        self.assert_carries_the_loaded_state()

    def test_the_carry_check_fails_on_a_save_failed_that_writes_another_state(self):
        """The mutation: save_failed storing anything but the loaded state fails the check above."""
        real = helper_state._publish

        def mutated_state(stream, run, record, body):
            record = {**record, "state": {**(record["state"] or {}), "cursor": 8}}
            return real(stream, run, record, body)

        def emptied_state(stream, run, record, body):
            return real(stream, run, {**record, "state": {}}, body)

        for mutant in (mutated_state, emptied_state):
            with self.subTest(mutant=mutant.__name__):
                self.broker.records.clear(), self.broker.ring.clear(), self.broker.latest.clear(), self.broker.marks.clear()
                with mock.patch.object(helper_state, "_publish", mutant), self.assertRaises(AssertionError):
                    self.assert_carries_the_loaded_state()

    def test_the_record_and_the_failed_body(self):
        self.run_ok("task-1", {"n": 1})
        loaded, transition = self.run_failed("task-2")
        record = self.broker.record(STREAM, "task-2")
        self.assertEqual({"run_id": "task-2", "v": 1, "state": {"n": 1}, "failure": transition.failure,
                          "last_good_run": "task-1"}, record)
        body = self.broker.latest_body(STREAM)
        self.assertEqual({"outcome", "failure", "last_good_run", "run_id", "finished_at"}, set(body))
        self.assertEqual(("failed", "task-1", "task-2"), (body["outcome"], body["last_good_run"], body["run_id"]))
        self.assertEqual(helper_state.published_failure(transition.failure), body["failure"])
        ring = [entry for (s, _), entry in self.broker.ring.items() if s == STREAM]
        self.assertIn((self.broker.latest[STREAM][0], "builtin-schedule:stall-watch:task-2"), ring)

    def test_a_standing_failure_keeps_the_last_good_run_and_counts(self):
        self.run_ok("task-1", {"n": 1})
        self.run_failed("task-2")
        loaded, transition = self.run_failed("task-3")
        self.assertTrue(transition.standing)
        body = self.broker.latest_body(STREAM)
        self.assertEqual(("task-1", "task-2", 2), (body["last_good_run"], body["failure"]["first_seen_run"], body["failure"]["runs"]))
        self.assertEqual({"n": 1}, self.broker.record(STREAM, "task-3")["state"])
        loaded, transition = self.run_ok("task-4", {"n": 4})
        self.assertTrue(transition.recovered)
        self.assertEqual({"n": 1}, loaded[1]["state"])

    def test_a_first_run_that_fails_has_no_state_and_no_last_good_run(self):
        loaded, transition = self.run_failed("task-1")
        self.assertIsNone(loaded)
        self.assertTrue(transition.new_failure)
        self.assertEqual({"run_id": "task-1", "v": 1, "state": None, "failure": transition.failure, "last_good_run": None},
                         self.broker.record(STREAM, "task-1"))
        self.assertIsNone(self.broker.latest_body(STREAM)["last_good_run"])

    def test_no_loaded_state_on_a_stream_that_has_one_is_refused(self):
        """A caller that saves after load raised, passing None, must not store a null state over the baseline."""
        self.run_ok("task-1", {"n": 1})
        self.as_task("task-2")
        failure = helper_state.classify(None, self.failure()).failure
        with self.assertRaises(ValueError):
            helper_state.save_failed(STREAM, None, failure)
        self.assertNotIn((STREAM, "state-task-2"), self.broker.records)
        self.as_task("task-3")
        self.assertEqual({"n": 1}, helper_state.load(STREAM)[1]["state"])

    def test_no_loaded_state_on_a_seeded_stream_is_refused(self):
        seed = {"run_id": "seed", "v": 1, "state": {"n": 0}, "failure": None}
        self.broker.records[(STREAM, "state-seed")] = json.dumps(seed).encode()
        failure = helper_state.classify(None, self.failure()).failure
        with self.assertRaises(ValueError):
            helper_state.save_failed(STREAM, None, failure)
        self.assertNotIn((STREAM, "state-task-1"), self.broker.records)

    def test_no_loaded_state_when_the_record_cannot_be_read_is_refused(self):
        """The store down, or a foreign record: the same read load does fails, and nothing is written."""
        self.broker.records[(STREAM, "state-seed")] = json.dumps({"n": 0}).encode()
        failure = helper_state.classify(None, self.failure()).failure
        with self.assertRaises(ValueError):
            helper_state.save_failed(STREAM, None, failure)
        self.assertEqual({(STREAM, "state-seed")}, set(self.broker.records))
        with mock.patch.object(helper_state.report_status, "current_run_record",
                               side_effect=helper_state.report_status.ReportStoreError("down")):
            with self.assertRaises(ValueError):
                helper_state.save_failed(STREAM, None, failure)
        self.assertEqual({(STREAM, "state-seed")}, set(self.broker.records))

    def test_a_seed_is_not_a_last_good_run(self):
        seed = {"run_id": "seed", "v": 1, "state": {"n": 0}, "failure": None}
        self.broker.records[(STREAM, "state-seed")] = json.dumps(seed).encode()
        self.run_failed("task-1")
        self.assertIsNone(self.broker.latest_body(STREAM)["last_good_run"])
        self.assertIsNone(self.broker.record(STREAM, "task-1")["last_good_run"])
        self.assertEqual({"n": 0}, self.broker.record(STREAM, "task-1")["state"])
        # Standing on, it stays null; the first good run after it is one.
        self.run_failed("task-2")
        self.assertIsNone(self.broker.latest_body(STREAM)["last_good_run"])
        self.run_ok("task-3", {"n": 3})
        self.run_failed("task-4")
        self.assertEqual("task-3", self.broker.latest_body(STREAM)["last_good_run"])

    def test_only_a_classified_failure_with_a_token_stage(self):
        for bad in (None, {"stage": "tick", "detail": "x"}, {"stage": "a b", "fingerprint": "ab"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                helper_state.save_failed(STREAM, None, bad)
        self.assertEqual({}, self.broker.records)

    def test_a_canary_failure_is_a_shadow(self):
        with mock.patch.dict(os.environ, {"KA_PARAM_DRY_RUN": "true"}):
            self.run_failed("task-1", stream=helper_state.stream_name(STREAM))
        self.assertIs(True, self.broker.latest_body(STREAM + "-canary")["shadow"])


class ReaderRoundTripTest(HelperStateTestCase):
    """The failed body as report_status reads it (#8370): failed, with every field projected as written."""

    def test_the_reader_reads_the_failed_body_as_failed(self):
        detail = "Traceback line one\n  line two\twith tabs " + "w" * 400
        self.run_ok("task-1", {"n": 1})
        self.run_failed("task-2", self.failure(detail=detail, error_class="DelegateUnavailable"))
        body = self.broker.latest_body(STREAM)
        self.assertTrue(report_status.run_failed(body))
        failure = body["failure"]
        self.assertEqual(report_status._bounded_failure(failure), failure)
        self.assertEqual(("tick", "DelegateUnavailable", "task-2", 1), (failure["stage"], failure["error_class"], failure["first_seen_run"], failure["runs"]))
        self.assertTrue(TOKEN.fullmatch(failure["fingerprint"]))
        self.assertNotIn("\n", failure["detail"])
        self.assertEqual(report_status.FAILURE_DETAIL_MAX, len(failure["detail"]))
        self.assertTrue(failure["detail"].startswith("Traceback line one line two with tabs w"))
        # The stored record keeps the longer detail.
        self.assertEqual(detail, self.broker.record(STREAM, "task-2")["failure"]["detail"])
        row = report_status._project_latest(body)
        self.assertEqual(("failed", "task-1", failure), (row["outcome"], row["last_good_run"], row["failure"]))
        self.assertEqual("failed", report_status.liveness(None, row, 0.0))
        self.assertFalse(report_status.stream_is_shadow({"repos": {PUBLISH_REPO: {"latest": row}}}))

    def test_the_reader_reads_the_stored_run_through_the_store(self):
        self.run_failed("task-1")
        store = report_status.BrokerReportStore(self.broker.url)
        latest = report_status.load_latest(store, STREAM, PUBLISH_REPO)
        self.assertTrue(report_status.run_failed(latest))
        self.assertEqual(self.broker.latest_body(STREAM), latest)

    def test_a_non_token_error_class_is_published_as_the_reader_would_project_it(self):
        self.run_failed("task-1", self.failure(error_class="_Private Error"))
        failure = self.broker.latest_body(STREAM)["failure"]
        self.assertIsNone(failure["error_class"])
        self.assertEqual(report_status._bounded_failure(failure), failure)
        self.assertEqual("_Private Error", self.broker.record(STREAM, "task-1")["failure"]["error_class"])

    def test_a_canary_failure_is_hidden_as_a_shadow(self):
        with mock.patch.dict(os.environ, {"KA_PARAM_DRY_RUN": "true"}):
            self.run_failed("task-1", stream=helper_state.stream_name(STREAM))
        row = report_status._project_latest(self.broker.latest_body(STREAM + "-canary"))
        self.assertTrue(report_status.run_failed(row))
        self.assertTrue(report_status.stream_is_shadow({"repos": {PUBLISH_REPO: {"latest": row}}}))


if __name__ == "__main__":
    unittest.main()
