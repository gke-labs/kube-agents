#!/usr/bin/env python3
"""The broker's audit-report routes (#5619): who may read and write, and the relay.

A fake store listener records what reaches it, so every refusal can show that
nothing did. Task credentials are the golden fixtures, verified by the real
ProfileTaskGate; a stand-in gate covers claims the verifier never admits.
"""

from __future__ import annotations

import ast
import dataclasses
import http.client
import importlib.util
import json
import logging
import os
import re
import socket
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import credential_proxy
import task_credential
from credential_proxy import CredentialProxyHandler, Policy
from test_credential_proxy_profile import (
    CASES,
    DOC,
    FORGED_BODY_KEYS,
    FORGED_HEADERS,
    POD,
    POD_UID,
    PROFILE_SA,
    VALID,
    _RecordingExecutor,
    expected_task_keys,
    task_keys_of,
)

AUDIT_REPORT_PATH = Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts" / "audit_report.py"
REPORT_STATUS_PATH = AUDIT_REPORT_PATH.with_name("report_status.py")
LISTENER_PATH = Path(__file__).resolve().parent / "audit_report_store.py"
HERMES_CRON_PATH = Path(__file__).resolve().parents[3] / "k8s-operator" / "internal" / "controller" / "platformagent_hermes_cron.go"
RETROSPECTIVE_PATH = Path(__file__).resolve().parent.parent / "skills" / "fleet-audit" / "scripts" / "upgrade_retrospective.py"

REPORT = CASES["a report credential: unattended, a builtin schedule trigger, no target"]
REPORT_COLLECTOR = CASES["a report credential: unattended, a collector trigger, no target"]
TARGETED_SCHEDULE = CASES["a builtin schedule trigger"]
# A built-in schedule's own run on a project-shaped profile (#6667): a project
# target, unattended, with the schedule's builtin trigger.
PROJECT_SCHEDULE = CASES["a project target, unattended, a builtin schedule trigger"]
TARGETED_COLLECTOR = CASES["a collector trigger with no stream"]
TARGETED_EMPTY_STREAM = CASES["a schedule trigger with an explicit empty stream"]
CLAIMS_ONLY = CASES["a claims-only credential: a requester, interactive, no target"]

AUDIT = "compliance-audit"
OTHER_AUDIT = "obtainability-audit"
GITOPS_KEY = "acme%2Fgitops"
STREAM = f"/v1/audit-reports/{AUDIT}/{GITOPS_KEY}"
NO_FORGE_STREAM = f"/v1/audit-reports/{AUDIT}/no_forge%2Flocal"
RUN = "20261113T120000.123456Z"
STORE_TOKEN = "store-token-for-the-routes-test"
BODY = json.dumps({"envelope": "a-body-marker-never-logged"}).encode("utf-8")
SHELL_SA = "system:serviceaccount:kubeagents-system:platform-agent"

GITOPS = {"type": "github", "url": "https://github.com/acme/gitops"}
MANAGED = [GITOPS, {"type": "github", "url": "https://github.com/acme/terraform"}]

READS = (
    ("GET", "/v1/audit-reports"),
    ("GET", f"{STREAM}/latest"),
    ("GET", f"{STREAM}/runs"),
    ("GET", f"{STREAM}/runs/{RUN}"),
)
WRITES = (
    ("PUT", f"{STREAM}/runs/{RUN}"),
    ("PUT", f"{STREAM}/latest"),
    ("DELETE", f"{STREAM}/latest"),
)


class FakeStore:
    """A local listener that records every request and answers as told."""

    def __init__(self):
        self.seen: list[dict] = []
        self.answer: tuple[int, bytes] = (200, b'{"ok":true}')
        # Answers given first, in order, before `answer`.
        self.queue: list[tuple[int, bytes]] = []
        # The X-Report-Writer the listener answers with, None for none.
        self.answer_writer: str | None = None
        store = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                store.seen.append({
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": self.rfile.read(length) if length else None,
                    "writer": self.headers.get_all("X-Report-Writer") or [],
                    "header_names": sorted(name.lower() for name in self.headers.keys()),
                })
                status, payload = store.queue.pop(0) if store.queue else store.answer
                self.send_response(status)
                if store.answer_writer is not None:
                    self.send_header("X-Report-Writer", store.answer_writer)
                self.send_header("X-Listener-Other", "never-passed-on")
                if status != 204:
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if status != 204:
                    self.wfile.write(payload)

            do_GET = do_PUT = do_DELETE = do_POST = _serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _MutableAuthenticator:
    authenticates = True

    def __init__(self, principal):
        self.principal = principal

    def authenticate(self, headers):
        return self.principal


class _StandInGate:
    """Admits any token as a task with the claims given: for claims the verifier refuses."""

    def __init__(self, profile, trigger):
        self.task = task_credential.TaskClaims(
            task="task-1", profile=profile, tier="unattended", pod=POD, pod_uid=POD_UID,
            expires=0, issued_at=0, jti="jti-stand-in", issuer="i", target=None, trigger=trigger,
        )

    def admit(self, principal, token):
        return dataclasses.replace(principal, caller="task stand-in", task=self.task, task_target=None)


class RoutesTestCase(unittest.TestCase):
    ATTRIBUTES = (
        "policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "profile_gate",
        "report_store", "report_profiles", "broker_role", "metrics",
    )

    def setUp(self):
        for attribute in self.ATTRIBUTES:
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.addCleanup(CredentialProxyHandler.draining.clear)
        CredentialProxyHandler.executor = _RecordingExecutor()
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.broker_role = credential_proxy.ROLE_COMBINED

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.token_file = self.tmp / "token"
        self.token_file.write_text(STORE_TOKEN + "\n", encoding="utf-8")
        self.state_dir = self.tmp / "gitops"
        self.state_dir.mkdir()
        self.addCleanup(setattr, credential_proxy, "_managed_repository_cache", None)
        self.addCleanup(setattr, credential_proxy, "_managed_repository_name_cache", None)
        self.set_gitops(MANAGED, GITOPS)
        patcher = mock.patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.state_dir / "managed_repos")})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.store = FakeStore()
        self.addCleanup(self.store.close)
        CredentialProxyHandler.report_store = credential_proxy.ReportStoreRelay.from_url(self.store.url, str(self.token_file))
        CredentialProxyHandler.report_profiles = frozenset({"auditor"})

        self.profile = credential_proxy.Principal(
            workload=PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid=POD_UID,
        )
        self.shell = credential_proxy.Principal(workload=SHELL_SA, uid="shell-uid", role=credential_proxy.CALLER_ROLE_SHELL)
        self.authenticator = _MutableAuthenticator(self.profile)
        CredentialProxyHandler.authenticator = self.authenticator
        self.set_gate("unattended")

        self.records: list[str] = []
        test = self

        class Capture(logging.Handler):
            def emit(self, record):
                test.records.append(record.getMessage() + " " + json.dumps(getattr(record, "audit", {}), default=str))

        level = credential_proxy.LOGGER.level
        previous, propagate = list(credential_proxy.LOGGER.handlers), credential_proxy.LOGGER.propagate
        credential_proxy.LOGGER.setLevel(logging.DEBUG)
        credential_proxy.LOGGER.handlers = [Capture()]
        credential_proxy.LOGGER.propagate = False
        self.addCleanup(credential_proxy.LOGGER.setLevel, level)
        self.addCleanup(setattr, credential_proxy.LOGGER, "propagate", propagate)
        self.addCleanup(setattr, credential_proxy.LOGGER, "handlers", previous)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.assert_nothing_secret_logged)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def set_gate(self, tier):
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=tuple(DOC["trusted"]),
            identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", tier)},
            max_lifetime_raw=f"{DOC['max_lifetime_seconds']}s",
            clock=lambda: VALID["now"],
        )

    def set_gitops(self, managed, gitops):
        # managed_repositories() caches for 30 s; a state change here is read at once.
        credential_proxy._managed_repository_cache = None
        credential_proxy._managed_repository_name_cache = None
        (self.state_dir / "managed_repos").write_text(json.dumps(managed), encoding="utf-8")
        path = self.state_dir / "gitops_repo"
        if gitops is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(gitops if isinstance(gitops, str) else json.dumps(gitops), encoding="utf-8")

    def request(self, method, path, token=None, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        sent = dict(headers or {})
        if token is not None:
            sent[credential_proxy.TASK_CREDENTIAL_HEADER] = token
        if body is None and method == "PUT":
            body = BODY
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        raw = response.read()
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw.decode("utf-8", "replace")}
        return response.status, parsed

    def assert_relayed(self, method, path, status_body, body=None):
        status, answer = status_body
        self.assertEqual(200, status, answer)
        self.assertEqual({"ok": True}, answer)
        seen = self.store.seen[-1]
        self.assertEqual(method, seen["method"])
        self.assertEqual(path, seen["path"])
        # The broker's own token, read from the file: compared, never printed.
        self.assertTrue(seen["authorization"] == f"Bearer {STORE_TOKEN}", "the store saw another Authorization")
        self.assertEqual(body if method == "PUT" else None, seen["body"])

    def assert_refused(self, status_body, rule=None, status=403, code=None):
        got, answer = status_body
        self.assertEqual(status, got, answer)
        if rule is not None:
            self.assertEqual(rule, answer.get("rule"), answer)
        if code is not None:
            self.assertEqual(code, answer.get("code"), answer)
        self.assertEqual([], self.store.seen, "a refused request reached the store")

    def assert_the_unreadable_records(self, marker):
        """The records of an answer that is not UTF-8 text: the exception type, the outcome, nothing of the body."""
        text = "\n".join(self.records)
        self.assertNotIn(marker, text)
        self.assertIn("audit-report answer unreadable type=ReplyBodyNotUtf8Text", text)
        self.assertIn(f"status=502 outcome={credential_proxy.AUDIT_REPORT_UNREADABLE_OUTCOME}", text)

    def assert_nothing_secret_logged(self):
        text = "\n".join(self.records)
        self.assertNotIn(STORE_TOKEN, text)
        self.assertNotIn("a-body-marker-never-logged", text)
        for case in (REPORT, VALID, TARGETED_SCHEDULE):
            self.assertNotIn(case["token"], text)


class PermittedTest(RoutesTestCase):
    def test_the_matching_schedule_writes_its_stream(self):
        for method, path in WRITES:
            with self.subTest(method=method, path=path):
                self.assert_relayed(method, path, self.request(method, path, token=REPORT["token"]), BODY)

    def test_an_allowlisted_profile_reads_every_route(self):
        for method, path in READS:
            with self.subTest(path=path):
                self.assert_relayed(method, path, self.request(method, path, token=REPORT["token"]))

    def test_a_targeted_credential_follows_the_same_rules(self):
        # Its target is irrelevant here: a builtin schedule trigger writes.
        self.set_gate("read")
        path = f"{STREAM}/runs/{RUN}"
        self.assert_relayed("PUT", path, self.request("PUT", path, token=TARGETED_SCHEDULE["token"]), BODY)
        # And one with no trigger reads.
        self.assert_relayed("GET", f"{STREAM}/latest", self.request("GET", f"{STREAM}/latest", token=VALID["token"]))

    def test_a_project_target_follows_the_same_rules(self):
        # A built-in schedule's own run on a project-shaped profile (#6667)
        # stores its run under its schedule's stream, as a cluster-targeted
        # run does, and no other stream.
        path = f"{STREAM}/runs/{RUN}"
        self.assert_relayed("PUT", path, self.request("PUT", path, token=PROJECT_SCHEDULE["token"]), BODY)
        other = f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}/runs/{RUN}"
        self.store.seen.clear()
        self.assert_refused(self.request("PUT", other, token=PROJECT_SCHEDULE["token"]), credential_proxy.RULE_REPORT_TRIGGER_STREAM)

    def test_no_forge_is_the_key_when_no_gitops_repo_is_named(self):
        self.set_gitops([], None)
        path = f"{NO_FORGE_STREAM}/latest"
        self.assert_relayed("PUT", path, self.request("PUT", path, token=REPORT["token"]), BODY)

    def test_a_repository_change_takes_effect_without_a_restart(self):
        other = {"type": "github", "url": "https://github.com/acme/other"}
        self.set_gitops(MANAGED + [other], other)
        path = f"/v1/audit-reports/{AUDIT}/acme%2Fother/latest"
        self.assert_relayed("DELETE", path, self.request("DELETE", path, token=REPORT["token"]))
        self.store.seen.clear()
        status, answer = self.request("DELETE", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual(403, status, answer)
        self.assertEqual(credential_proxy.RULE_REPORT_REPOSITORY_KEY, answer.get("rule"), answer)
        self.assertEqual([], self.store.seen)

    def test_the_shell_reads_every_stream(self):
        self.authenticator.principal = self.shell
        for method, path in READS + (("GET", f"/v1/audit-reports/{OTHER_AUDIT}/other%2Frepo/latest"),):
            with self.subTest(path=path):
                self.assert_relayed(method, path, self.request(method, path))

    def test_the_shell_writes_any_audit_to_the_install_key(self):
        self.authenticator.principal = self.shell
        for audit in (AUDIT, OTHER_AUDIT, "an-audit-no-schedule-names"):
            path = f"/v1/audit-reports/{audit}/{GITOPS_KEY}/runs/{RUN}"
            with self.subTest(audit=audit):
                self.assert_relayed("PUT", path, self.request("PUT", path), BODY)

    def test_the_listener_status_and_body_come_back(self):
        for status, payload in ((404, b'{"error":"no such report"}'), (409, b'{"error":"latest is no ring copy"}'),
                                (413, b'{"error":"too large"}'), (500, b'{"error":"the store could not be read"}')):
            with self.subTest(status=status):
                self.store.answer = (status, payload)
                got, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
                self.assertEqual(status, got)
                self.assertEqual(json.loads(payload), answer)

    def test_a_204_comes_back_with_no_body(self):
        self.store.answer = (204, b"")
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("DELETE", f"{STREAM}/latest", headers={credential_proxy.TASK_CREDENTIAL_HEADER: REPORT["token"]})
        response = connection.getresponse()
        self.assertEqual(204, response.status)
        self.assertEqual(b"", response.read())
        self.assertIsNone(response.getheader("Content-Length"))
        # The connection is still good for the next request.
        connection.request("GET", f"{STREAM}/latest", headers={credential_proxy.TASK_CREDENTIAL_HEADER: REPORT["token"]})
        self.assertEqual(204, connection.getresponse().status)

    def test_the_token_is_read_fresh_on_every_call(self):
        self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.token_file.write_text("a-rotated-store-token", encoding="utf-8")
        self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertTrue(self.store.seen[0]["authorization"] == f"Bearer {STORE_TOKEN}")
        self.assertTrue(self.store.seen[1]["authorization"] == "Bearer a-rotated-store-token")


# A synthetic token of a shape credential_shapes redacts.
_REPORT_TOKEN_SHAPE = "ghp_SyntheticReportReadToken0123456789ab"
# The whole answer of the routes for a stored body that is not UTF-8 text.
_UNREADABLE_ANSWER = {
    "error": credential_proxy.AUDIT_REPORT_UNREADABLE_MESSAGE,
    "code": credential_proxy.AUDIT_REPORT_UNREADABLE_CODE,
}


def _documents_that_are_not_utf8_text(document):
    """One JSON document as stored bytes that are not UTF-8 text; the second holds its strings as plain ASCII."""
    text = json.dumps(document)
    return {
        "UTF-16 with no byte order mark": text.encode("utf-16-le"),
        "UTF-8 text after a byte that no UTF-8 has": b"\xff" + text.encode(),
    }


class ReadRedactionTest(RoutesTestCase):
    """A report read is redacted for a profile caller and relayed as stored for the shell."""

    def test_a_profile_callers_report_read_is_redacted(self):
        self.store.answer = (200, json.dumps({"summary": f"found {_REPORT_TOKEN_SHAPE} in a ConfigMap"}).encode())
        status, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual(200, status, answer)
        self.assertEqual({"summary": "found [REDACTED] in a ConfigMap"}, answer)
        self.assertTrue(any("audit-report read redacted shapes=1" in record for record in self.records), self.records)
        self.assertFalse(any(_REPORT_TOKEN_SHAPE in record for record in self.records))

    def test_the_shells_report_read_is_relayed_as_stored(self):
        self.authenticator.principal = self.shell
        stored = json.dumps({"summary": f"found {_REPORT_TOKEN_SHAPE}"}).encode()
        self.store.answer = (200, stored)
        status, answer = self.request("GET", f"{STREAM}/latest")
        self.assertEqual(200, status, answer)
        self.assertEqual(json.loads(stored), answer)

    def test_a_report_that_the_redaction_cannot_process_is_a_502_with_no_content(self):
        # A stand-in for the function raises: whatever makes it fail, the
        # route answers on its own account and sends nothing of the store.
        self.store.answer = (200, json.dumps({"summary": "a line of the stored report"}).encode())
        failure = mock.patch.object(
            credential_proxy, "redact_reply_body", side_effect=RuntimeError("the stand-in does not process this body")
        )
        with failure:
            status, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual((502, credential_proxy.AUDIT_REPORT_UNREADABLE_CODE), (status, answer.get("code")), answer)
        text = json.dumps(answer) + "\n".join(self.records)
        self.assertNotIn("a line of the stored report", text)
        # The exception type is in a line of its own; its message is in no line.
        self.assertNotIn("the stand-in", text)
        self.assertTrue(
            any("audit-report answer unreadable type=RuntimeError" in record for record in self.records),
            self.records,
        )
        self.assertTrue(
            any(f"status=502 outcome={credential_proxy.AUDIT_REPORT_UNREADABLE_OUTCOME}" in r for r in self.records),
            self.records,
        )
        self.assertFalse(any("outcome=relayed" in record for record in self.records), self.records)

    def test_a_report_that_is_not_utf8_text_is_a_502_with_no_content_for_a_profile_caller(self):
        # The redaction reads a stored report as UTF-8 text and decodes no
        # other encoding: the route answers on its own account and sends
        # nothing of the store. The second body holds the line as plain ASCII.
        report = {"summary": "a line of the stored report"}
        for name, stored in _documents_that_are_not_utf8_text(report).items():
            with self.subTest(body=name):
                self.records.clear()
                self.store.answer = (200, stored)
                self.assertEqual(
                    (502, _UNREADABLE_ANSWER), self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
                )
                self.assert_the_unreadable_records(report["summary"])
                self.assertFalse(any("outcome=relayed" in record for record in self.records), self.records)
        # The shell is no role of REDACTED_REPORT_READ_ROLES: its read is as stored.
        self.authenticator.principal = self.shell
        self.store.answer = (200, json.dumps(report).encode("utf-16-le"))
        self.assertEqual((200, report), self.request("GET", f"{STREAM}/latest"))

    def test_a_report_that_is_not_utf8_text_is_a_502_with_no_content_for_the_a2a_reports_role(self):
        # The role is in REDACTED_REPORT_READ_ROLES and not in REDACTED_OUTPUT_ROLES.
        report = {"summary": "a line of the stored report"}
        self.authenticator.principal = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:platformagent-gateway", uid="gw-uid",
            role=credential_proxy.CALLER_ROLE_A2A_REPORTS,
        )
        for name, stored in _documents_that_are_not_utf8_text(report).items():
            with self.subTest(body=name):
                self.records.clear()
                self.store.answer = (200, stored)
                self.assertEqual(
                    (502, _UNREADABLE_ANSWER), self.request("GET", f"/v1/audit-reports/{AUDIT}/publish/runs/{RUN}")
                )
                self.assert_the_unreadable_records(report["summary"])

    def _a2a_reports_read(self, stored, writer):
        # The A2A gateway's relay posts the report to chat. A profile worker's
        # raw store PUT skips `finish`'s redaction, so the read is redacted here.
        self.authenticator.principal = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:platformagent-gateway", uid="gw-uid",
            role=credential_proxy.CALLER_ROLE_A2A_REPORTS,
        )
        self.store.answer = (200, stored)
        self.store.answer_writer = writer
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", f"/v1/audit-reports/{AUDIT}/publish/runs/{RUN}")
        response = connection.getresponse()
        raw = response.read()
        self.assertEqual(200, response.status, raw)
        # The publish word still resolves to the install's key upstream.
        self.assertEqual(f"{STREAM}/runs/{RUN}", self.store.seen[-1]["path"])
        return response.getheader(credential_proxy.REPORT_WRITER_HEADER), raw

    def test_an_a2a_reports_read_is_redacted_and_keeps_the_writer(self):
        stored = json.dumps({"summary": f"found {_REPORT_TOKEN_SHAPE} in a ConfigMap"}).encode()
        writer, raw = self._a2a_reports_read(stored, "builtin-schedule:compliance-audit:task-1")
        self.assertEqual({"summary": "found [REDACTED] in a ConfigMap"}, json.loads(raw))
        self.assertEqual("builtin-schedule:compliance-audit:task-1", writer)
        self.assertTrue(any("audit-report read redacted shapes=1" in record for record in self.records), self.records)

    def test_an_a2a_reports_read_with_nothing_to_redact_passes_byte_for_byte(self):
        # Unusual spacing and key order, which a re-serialisation would change.
        stored = b'{ "summary" : "all clear",\n  "b": 1, "a": [1,  2] }'
        writer, raw = self._a2a_reports_read(stored, "builtin-schedule:compliance-audit:task-1")
        self.assertEqual(stored, raw)
        self.assertEqual("builtin-schedule:compliance-audit:task-1", writer)

    def test_a_profile_write_is_relayed_as_sent(self):
        # Only reads are redacted: what a profile writes is stored as it sent it.
        path = f"{STREAM}/runs/{RUN}"
        self.assert_relayed("PUT", path, self.request("PUT", path, token=REPORT["token"]), BODY)


class RefusalTest(RoutesTestCase):
    def test_a_wrong_stream(self):
        path = f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}/latest"
        for method in ("PUT", "DELETE"):
            with self.subTest(method=method):
                self.assert_refused(self.request(method, path, token=REPORT["token"]), credential_proxy.RULE_REPORT_TRIGGER_STREAM)

    def test_the_wrong_repository_key(self):
        for key in ("acme%2Fterraform", "other%2Frepo", "Acme%2Fgitops", "acme%2fgitops", "github.com%2Facme%252Fgitops",
                    "no_forge%2Flocal"):
            with self.subTest(key=key):
                path = f"/v1/audit-reports/{AUDIT}/{key}/runs/{RUN}"
                self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_REPOSITORY_KEY)

    def test_a_missing_trigger_on_a_write(self):
        self.set_gate("read")
        for method, path in WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path, token=VALID["token"]), credential_proxy.RULE_REPORT_NO_TRIGGER)

    def test_a_trigger_that_binds_no_stream(self):
        self.assert_refused(self.request("PUT", f"{STREAM}/latest", token=REPORT_COLLECTOR["token"]),
                            credential_proxy.RULE_REPORT_TRIGGER_STREAM)
        self.set_gate("read")
        for case in (TARGETED_COLLECTOR, TARGETED_EMPTY_STREAM):
            with self.subTest(case=case["name"]):
                self.assert_refused(self.request("PUT", f"{STREAM}/latest", token=case["token"]),
                                    credential_proxy.RULE_REPORT_TRIGGER_STREAM)

    def test_another_schedules_trigger_on_a_builtin_stream(self):
        trigger = task_credential.TaskTrigger(name=f"schedule/{OTHER_AUDIT}", origin="builtin", stream=OTHER_AUDIT)
        CredentialProxyHandler.profile_gate = _StandInGate("auditor", trigger)
        self.assert_refused(self.request("PUT", f"{STREAM}/runs/{RUN}", token="t"), credential_proxy.RULE_REPORT_TRIGGER_STREAM)

    def test_a_canarys_envelope_is_stored_under_its_own_stream_never_its_audits(self):
        # #8623: a canary of AUDIT runs on AUDIT-canary, and its envelope's
        # audit_id is AUDIT. The stream a write lands on is the path's, held
        # to the verified trigger's stream; the body's audit_id is never read,
        # so a canary can't overwrite its audit's latest or ring.
        canary = f"{AUDIT}-canary"
        trigger = task_credential.TaskTrigger(name=f"schedule/{canary}", origin="builtin", stream=canary)
        CredentialProxyHandler.profile_gate = _StandInGate("auditor", trigger)
        body = json.dumps({"audit_id": AUDIT, "shadow": True, "shadow_stream": canary}).encode("utf-8")
        for method, path in (("PUT", f"{STREAM}/runs/{RUN}"), ("PUT", f"{STREAM}/latest"), ("DELETE", f"{STREAM}/latest")):
            with self.subTest(base=(method, path)):
                self.assert_refused(self.request(method, path, token="t", body=body if method == "PUT" else None),
                                    credential_proxy.RULE_REPORT_TRIGGER_STREAM)
        path = f"/v1/audit-reports/{canary}/{GITOPS_KEY}/runs/{RUN}"
        self.assert_relayed("PUT", path, self.request("PUT", path, token="t", body=body), body)
        self.assertEqual([f"builtin-schedule:{canary}:task-1"], self.store.seen[-1]["writer"])

    def test_a_user_or_unknown_origin(self):
        # The verifier admits builtin and migrated (task_credential.TRIGGER_ORIGINS);
        # this is the route's own check, which takes builtin alone.
        for origin in ("user", "migrated", "", "Builtin"):
            with self.subTest(origin=origin):
                trigger = task_credential.TaskTrigger(name=f"schedule/{AUDIT}", origin=origin, stream=AUDIT)
                CredentialProxyHandler.profile_gate = _StandInGate("auditor", trigger)
                self.assert_refused(self.request("PUT", f"{STREAM}/latest", token="t"),
                                    credential_proxy.RULE_REPORT_TRIGGER_ORIGIN)

    def test_a_stream_with_a_name_that_is_not_its_schedule(self):
        trigger = task_credential.TaskTrigger(name="stall-watch", origin="builtin", stream=AUDIT)
        CredentialProxyHandler.profile_gate = _StandInGate("auditor", trigger)
        self.assert_refused(self.request("PUT", f"{STREAM}/latest", token="t"), credential_proxy.RULE_REPORT_TRIGGER_STREAM)

    def test_a_profile_outside_the_allowlist(self):
        # The allowlist unset or empty: no profile task reaches the store, its
        # own schedule's stream included.
        CredentialProxyHandler.report_profiles = frozenset()
        for method, path in READS + WRITES:
            with self.subTest(allowlist=[], method=method, path=path):
                self.assert_refused(self.request(method, path, token=REPORT["token"]), credential_proxy.RULE_REPORT_PROFILE)
        # The allowlist set: a profile outside it holding its schedule's
        # trigger reaches that stream alone (#5622), never the list of streams
        # or another stream.
        CredentialProxyHandler.report_profiles = frozenset({"fleet-audit", "platform"})
        self.assert_refused(
            self.request("GET", "/v1/audit-reports", token=REPORT["token"]), credential_proxy.RULE_REPORT_OWN_STREAM_ROUTE
        )
        other = f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}"
        for method, path in (("GET", f"{other}/latest"), ("PUT", f"{other}/latest"), ("DELETE", f"{other}/latest")):
            with self.subTest(other_stream=(method, path)):
                self.assert_refused(self.request(method, path, token=REPORT["token"]), credential_proxy.RULE_REPORT_TRIGGER_STREAM)
        self.assert_refused(
            self.request("GET", f"/v1/audit-reports/{AUDIT}/acme%2Fterraform/latest", token=REPORT["token"]),
            credential_proxy.RULE_REPORT_REPOSITORY_KEY,
        )
        for method, path in READS[1:] + WRITES:
            with self.subTest(own_stream=(method, path)):
                self.assert_relayed(method, path, self.request(method, path, token=REPORT["token"]), BODY)
                self.store.seen.clear()

    def test_a_missing_task_credential(self):
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), credential_proxy.RULE_REPORT_NO_TASK)

    def test_a_claims_only_credential_reaches_no_route(self):
        # A claims-only credential (#5624) names no target, as a report
        # credential does, and is no task: refused every read and write, at a
        # profile on the allowlist whose targeted credential reads, exactly as
        # no credential is.
        self.set_gate("read")
        self.assert_relayed("GET", f"{STREAM}/latest", self.request("GET", f"{STREAM}/latest", token=VALID["token"]))
        self.store.seen.clear()
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path, token=CLAIMS_ONLY["token"]), credential_proxy.RULE_REPORT_NO_TASK)
        self.assertNotIn(CLAIMS_ONLY["token"], "\n".join(self.records))

    def test_a_broker_that_verifies_no_credentials_refuses_a_profile_caller(self):
        CredentialProxyHandler.profile_gate = None
        self.assert_refused(self.request("GET", f"{STREAM}/latest"), credential_proxy.RULE_REPORT_NO_TASK)

    def test_the_shell_writing_to_an_unregistered_key(self):
        self.authenticator.principal = self.shell
        for key in ("other%2Frepo", "acme%2Fremoved", "no_forge%2Flocal"):
            for method in ("PUT", "DELETE"):
                with self.subTest(key=key, method=method):
                    path = f"/v1/audit-reports/{AUDIT}/{key}/latest"
                    self.assert_refused(self.request(method, path), credential_proxy.RULE_REPORT_REPOSITORY_KEY)

    def test_a_spelling_that_normalises_to_a_registered_repo_is_refused(self):
        # Canonical spelling only: the listener would map each of these to a
        # registered repository's directory, and the broker still refuses.
        self.authenticator.principal = self.shell
        for key in ("ACME%2Fgitops", "acme%2fgitops", "github.com%2Facme%252Fgitops", "Acme%2FTerraform",
                    "acme%252Fterraform", "github.com%2Facme%252fterraform"):
            with self.subTest(key=key):
                path = f"/v1/audit-reports/{AUDIT}/{key}/runs/{RUN}"
                self.assert_refused(self.request("PUT", path), credential_proxy.RULE_REPORT_REPOSITORY_KEY)

    def test_the_shell_writes_a_second_registered_repo_and_a_profile_does_not(self):
        path = f"/v1/audit-reports/{AUDIT}/acme%2Fterraform/runs/{RUN}"
        self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_REPOSITORY_KEY)
        self.authenticator.principal = self.shell
        self.assert_relayed("PUT", path, self.request("PUT", path), BODY)

    def test_the_shell_writes_only_no_forge_with_no_gitops_repo(self):
        self.authenticator.principal = self.shell
        self.set_gitops([], None)
        self.assert_refused(self.request("PUT", f"{STREAM}/latest"), credential_proxy.RULE_REPORT_REPOSITORY_KEY)
        self.assert_relayed("PUT", f"{NO_FORGE_STREAM}/latest", self.request("PUT", f"{NO_FORGE_STREAM}/latest"), BODY)

    def test_other_roles(self):
        for role in (
            credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_A2A_CHAT, credential_proxy.CALLER_ROLE_SESSION,
            credential_proxy.CALLER_ROLE_WATCHER, credential_proxy.CALLER_ROLE_MCP, credential_proxy.CALLER_ROLE_SCOPE,
        ):
            self.authenticator.principal = credential_proxy.Principal(workload="w", uid="u", role=role)
            for method, path in READS + WRITES:
                with self.subTest(role=role, method=method, path=path):
                    self.assert_refused(self.request(method, path), code="CALLER_ROLE_FORBIDDEN")

    def test_a_principal_with_no_role_is_refused(self):
        # The role table admits it behind a broker that authenticates nobody (a
        # Unix-socket broker); these routes don't.
        self.authenticator.authenticates = False
        self.authenticator.principal = credential_proxy.Principal(workload="unauthenticated")
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), credential_proxy.RULE_REPORT_ROLE)

    def test_an_oversize_body(self):
        # Announced and not sent: the broker answers before reading a byte.
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10) as conn:
            conn.sendall(
                f"PUT {STREAM}/runs/{RUN} HTTP/1.1\r\nHost: x\r\n"
                f"{credential_proxy.TASK_CREDENTIAL_HEADER}: {REPORT['token']}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {credential_proxy.AUDIT_REPORT_MAX_BYTES + 1}\r\n\r\n".encode()
            )
            response = http.client.HTTPResponse(conn)
            response.begin()
            self.assertEqual(413, response.status)
            self.assertEqual("close", response.getheader("Connection"))
        self.assertEqual([], self.store.seen)
        # At the cap exactly, it is relayed.
        body = b'"' + b"x" * (credential_proxy.AUDIT_REPORT_MAX_BYTES - 2) + b'"'
        self.store.answer = (204, b"")
        status, _ = self.request("PUT", f"{STREAM}/runs/{RUN}", token=REPORT["token"], body=body)
        self.assertEqual(204, status)
        self.assertEqual(len(body), len(self.store.seen[0]["body"]))

    def test_a_chunked_or_unframed_body(self):
        # Announced and not sent: the broker answers before reading a byte.
        for case, extra_header, want_close in (
            ("chunked", "Transfer-Encoding: chunked\r\n", True),
            ("unframed", "", False),
        ):
            with self.subTest(case=case), socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10) as conn:
                conn.sendall(
                    f"PUT {STREAM}/latest HTTP/1.1\r\nHost: x\r\n"
                    f"{credential_proxy.TASK_CREDENTIAL_HEADER}: {REPORT['token']}\r\n"
                    f"{extra_header}\r\n".encode()
                )
                response = http.client.HTTPResponse(conn)
                response.begin()
                self.assertEqual(411, response.status)
                if want_close:
                    self.assertEqual("close", response.getheader("Connection"))
        self.assertEqual([], self.store.seen)

    def test_the_store_not_configured(self):
        CredentialProxyHandler.report_store = None
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path, token=REPORT["token"]), status=503,
                                    code="AUDIT_REPORT_STORE_UNCONFIGURED")

    def test_an_unreadable_store_token(self):
        self.token_file.unlink()
        self.assert_refused(self.request("GET", f"{STREAM}/latest", token=REPORT["token"]), status=503,
                            code="AUDIT_REPORT_STORE_UNAVAILABLE")
        self.token_file.write_text("  \n", encoding="utf-8")
        self.assert_refused(self.request("PUT", f"{STREAM}/latest", token=REPORT["token"]), status=503,
                            code="AUDIT_REPORT_STORE_UNAVAILABLE")

    def test_a_stale_gitops_key_leaves_only_no_forge_to_a_profile(self):
        # Two managed repositories and a gitops_repo naming neither: finish
        # writes its no-repository-chosen envelope under no_forge.
        self.set_gitops(MANAGED, {"type": "github", "url": "https://github.com/acme/removed"})
        self.assert_refused(self.request("PUT", f"{STREAM}/latest", token=REPORT["token"]),
                            credential_proxy.RULE_REPORT_REPOSITORY_KEY)
        self.assert_relayed("PUT", f"{NO_FORGE_STREAM}/latest",
                            self.request("PUT", f"{NO_FORGE_STREAM}/latest", token=REPORT["token"]), BODY)

    def test_unreadable_state_refuses_writes_and_not_reads(self):
        for target in ("gitops_workspace.get_managed_repos", "gitops_workspace.gitops_repo_key_text"):
            with self.subTest(target=target), mock.patch(target, side_effect=RuntimeError("unreadable")):
                credential_proxy._managed_repository_cache = None
                credential_proxy._managed_repository_name_cache = None
                for principal, token in ((self.profile, REPORT["token"]), (self.shell, None)):
                    self.authenticator.principal = principal
                    for path in (f"{STREAM}/latest", f"{NO_FORGE_STREAM}/latest"):
                        self.assert_refused(self.request("PUT", path, token=token), status=503,
                                            code="GITOPS_REPO_UNAVAILABLE")
                self.authenticator.principal = self.profile
                self.assert_relayed("GET", f"{STREAM}/latest", self.request("GET", f"{STREAM}/latest", token=REPORT["token"]))
                self.store.seen.clear()

    def test_a_path_the_routes_do_not_match(self):
        self.authenticator.principal = self.shell
        for method, path in (
            ("GET", "/v1/audit-reports/"),
            ("GET", f"{STREAM}"),
            ("GET", f"{STREAM}/latest?x=1"),
            ("PUT", f"{STREAM}/runs"),
            ("DELETE", f"{STREAM}/runs/{RUN}"),
            ("PUT", "/v1/audit-reports"),
            ("GET", f"/v1/audit-reports/{AUDIT}/%2e%2e/latest"),
            ("PUT", f"/v1/audit-reports/{AUDIT}/acme%2F..%2Fother/latest"),
        ):
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), status=404)


class ListenerFaultTest(RoutesTestCase):
    def test_a_listener_that_is_down(self):
        self.store.close()
        CredentialProxyHandler.report_store = dataclasses.replace(CredentialProxyHandler.report_store, timeout=2.0)
        status, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual(502, status, answer)
        self.assertEqual("AUDIT_REPORT_STORE_FAILED", answer["code"])

    def test_a_listener_that_refuses_the_broker_is_not_the_callers_401(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.store.answer = (status, b'{"error":"the token is not the broker"}')
                self.records.clear()
                got, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
                self.assertEqual(502, got, answer)
                self.assertNotIn("token is not the broker", json.dumps(answer))
                # The log names the broker's credential, so nobody chases the caller.
                self.assertTrue(any("refused the broker's own store credential" in r for r in self.records), self.records)

    def test_an_answer_over_the_cap(self):
        self.store.answer = (200, b"x" * (credential_proxy.AUDIT_REPORT_MAX_BYTES + 1))
        status, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual(502, status)
        self.assertNotIn("raw", answer)

    def test_a_listener_that_stalls(self):
        stalled = socket.socket()
        stalled.bind(("127.0.0.1", 0))
        stalled.listen(1)
        self.addCleanup(stalled.close)
        CredentialProxyHandler.report_store = credential_proxy.ReportStoreRelay(
            "http", "127.0.0.1", stalled.getsockname()[1], str(self.token_file), timeout=0.5,
        )
        status, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual(504, status, answer)
        self.assertEqual("AUDIT_REPORT_STORE_TIMEOUT", answer["code"])

    def test_a_listener_that_drips_hits_the_whole_relays_deadline(self):
        # Each byte inside the per-read timeout, the whole well past the deadline.
        listening = socket.socket()
        listening.bind(("127.0.0.1", 0))
        listening.listen(1)
        self.addCleanup(listening.close)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def drip():
            try:
                conn, _ = listening.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)
                try:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n")
                    while not stop.is_set():
                        conn.sendall(b" ")
                        stop.wait(0.1)
                except OSError:
                    return

        threading.Thread(target=drip, daemon=True).start()
        CredentialProxyHandler.report_store = credential_proxy.ReportStoreRelay(
            "http", "127.0.0.1", listening.getsockname()[1], str(self.token_file), timeout=5.0, deadline=1.0,
        )
        started = time.monotonic()
        status, answer = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual(504, status, answer)
        self.assertEqual("AUDIT_REPORT_STORE_TIMEOUT", answer["code"])
        self.assertLess(time.monotonic() - started, 4.0)

    def test_a_store_fault_on_a_write_counts_as_a_broker_failure(self):
        # PUT and DELETE are counted methods on the store's paths; the 501 a
        # PUT or DELETE gets anywhere else is the unsupported-method answer,
        # not a failure, even on a relay family that counts every 5xx.
        from test_credential_proxy_metrics import _parse, _series

        CredentialProxyHandler.metrics = credential_proxy.ProxyMetrics()
        family = "kubeagents_broker_execution_failures_total"

        def count():
            return _series(_parse(CredentialProxyHandler.metrics.render()), family, kind="other_failed", tool="none")

        def settle(expected):
            # Recorded as the response is written: poll briefly before reading.
            deadline = time.monotonic() + 2.0
            while count() != expected and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(expected, count())

        self.authenticator.principal = self.shell
        self.store.answer = (401, b'{"error":"no"}')
        status, answer = self.request("PUT", f"{STREAM}/latest")
        self.assertEqual(502, status, answer)
        settle(1)
        for method in ("PUT", "DELETE"):
            for elsewhere in (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "/v1/exec"):
                with self.subTest(method=method, path=elsewhere):
                    self.assertEqual(501, self.request(method, elsewhere)[0])
        self.assertEqual(
            {}, {k: v for k, v in _parse(CredentialProxyHandler.metrics.render()).get(family, {}).items()
                 if dict(k).get("kind") != "other_failed"},
        )
        settle(1)

    def test_the_default_deadline(self):
        self.assertEqual(15.0, credential_proxy.ReportStoreRelay("http", "h", 1, "t").deadline)


class ShellIdentityTest(RoutesTestCase):
    """The planner's condition: `shell` is the sandbox's identity, never a profile worker's."""

    def test_a_profile_credential_is_never_the_shell(self):
        # With a trigger: the shell could write this audit; the credential can't.
        path = f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}/latest"
        self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_TRIGGER_STREAM)
        # Without one: the shell writes; a profile caller with a triggerless credential doesn't.
        self.set_gate("read")
        self.assert_refused(self.request("PUT", f"{STREAM}/latest", token=VALID["token"]), credential_proxy.RULE_REPORT_NO_TRIGGER)
        # Outside the allowlist the shell still reads; a profile caller doesn't.
        CredentialProxyHandler.report_profiles = frozenset()
        self.assert_refused(self.request("GET", f"{STREAM}/latest", token=VALID["token"]), credential_proxy.RULE_REPORT_PROFILE)

    def test_a_profile_caller_with_no_credential_is_not_defaulted_to_the_shell(self):
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), credential_proxy.RULE_REPORT_NO_TASK)

    def test_no_authentication_at_all_is_401(self):
        CredentialProxyHandler.authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={"kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL},
            allowed_callers=frozenset({SHELL_SA}),
            api_host="127.0.0.1", api_port="1", ca_file="/nonexistent", token_file="/nonexistent",
        )
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path, token=REPORT["token"]), status=401)

    def test_the_authenticator_never_confers_shell_on_a_profile_worker(self):
        # build_authenticator's audience map: a profile worker's ServiceAccount
        # may present only the profile audience, so the shell audience fails.
        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={"shell-aud": credential_proxy.CALLER_ROLE_SHELL, "profile-aud": credential_proxy.CALLER_ROLE_PROFILE},
            allowed_callers=frozenset({SHELL_SA, PROFILE_SA}),
            api_host="127.0.0.1", api_port="1", ca_file="", token_file="/nonexistent", cache_seconds=0.0,
            profile_identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")},
        )

        def review(username, audience):
            return {"status": {"authenticated": True, "audiences": [audience],
                               "user": {"username": username, "uid": "u", "groups": []}}}

        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "only the profile audience"):
            authenticator._principal_from(review(PROFILE_SA, "shell-aud"))
        self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE,
                         authenticator._principal_from(review(PROFILE_SA, "profile-aud")).role)
        self.assertEqual(credential_proxy.CALLER_ROLE_SHELL, authenticator._principal_from(review(SHELL_SA, "shell-aud")).role)


class A2AReportsTest(RoutesTestCase):
    """The A2A gateway's report reader (#5618): one finished report, on the publish key, and nothing else."""

    def setUp(self):
        super().setUp()
        self.a2a = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:platformagent-gateway", uid="gw-uid",
            role=credential_proxy.CALLER_ROLE_A2A_REPORTS,
        )
        self.authenticator.principal = self.a2a

    def test_the_publish_word_is_relayed_as_the_publish_key(self):
        # The listener sees the resolved key, never the word the gateway sent.
        for audit in (AUDIT, OTHER_AUDIT, "any-audit-at-all"):
            for suffix in ("latest", f"runs/{RUN}"):
                path = f"/v1/audit-reports/{audit}/publish/{suffix}"
                with self.subTest(path=path):
                    self.assert_relayed("GET", f"/v1/audit-reports/{audit}/{GITOPS_KEY}/{suffix}", self.request("GET", path))

    def test_no_forge_is_the_key_when_the_install_publishes_to_none(self):
        self.set_gitops([], None)
        self.assert_relayed("GET", f"{NO_FORGE_STREAM}/latest", self.request("GET", f"/v1/audit-reports/{AUDIT}/publish/latest"))
        self.assert_relayed("GET", f"{NO_FORGE_STREAM}/runs/{RUN}",
                            self.request("GET", f"/v1/audit-reports/{AUDIT}/publish/runs/{RUN}"))

    def test_a_real_key_is_refused_the_publish_key_included(self):
        for key in (GITOPS_KEY, "acme%2Fterraform", "no_forge%2Flocal"):
            for suffix in ("latest", f"runs/{RUN}"):
                path = f"/v1/audit-reports/{AUDIT}/{key}/{suffix}"
                with self.subTest(path=path):
                    self.assert_refused(self.request("GET", path), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY)
        self.set_gitops([], None)
        self.assert_refused(self.request("GET", f"{NO_FORGE_STREAM}/latest"), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY)

    def test_an_unregistered_key_or_another_spelling(self):
        for key in ("other%2Frepo", "acme%2Fremoved", "ACME%2Fgitops", "acme%2fgitops", "github.com%2Facme%252Fgitops",
                    "PUBLISH", "Publish", "publish%2Fx", "%70ublish", "publish.", "publis"):
            for suffix in ("latest", f"runs/{RUN}"):
                path = f"/v1/audit-reports/{AUDIT}/{key}/{suffix}"
                with self.subTest(path=path):
                    self.assert_refused(self.request("GET", path), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY)

    def test_the_list_and_the_run_index(self):
        for path in ("/v1/audit-reports", f"{STREAM}/runs", f"{NO_FORGE_STREAM}/runs", f"/v1/audit-reports/{AUDIT}/publish/runs"):
            with self.subTest(path=path):
                self.assert_refused(self.request("GET", path), credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE)

    def test_writes_and_deletes(self):
        self.set_gitops([], None)
        for stream in (STREAM, NO_FORGE_STREAM, f"/v1/audit-reports/{AUDIT}/publish"):
            for method, path in (("PUT", f"{stream}/runs/{RUN}"), ("PUT", f"{stream}/latest"), ("DELETE", f"{stream}/latest")):
                with self.subTest(method=method, path=path):
                    self.assert_refused(self.request(method, path), credential_proxy.RULE_REPORT_A2A_REPORTS_WRITE)

    def test_unreadable_state_refuses_the_relays_reads(self):
        for target in ("gitops_workspace.get_managed_repos", "gitops_workspace.gitops_repo_key_text"):
            with self.subTest(target=target), mock.patch(target, side_effect=RuntimeError("unreadable")):
                credential_proxy._managed_repository_cache = None
                credential_proxy._managed_repository_name_cache = None
                self.assert_refused(self.request("GET", f"/v1/audit-reports/{AUDIT}/publish/latest"),
                                    status=503, code="GITOPS_REPO_UNAVAILABLE")

    def test_a_refused_read_reads_no_state(self):
        with mock.patch.object(credential_proxy, "report_publish_store_key", side_effect=AssertionError("read")) as publish:
            self.assert_refused(self.request("GET", f"{STREAM}/latest"), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY)
            self.assert_refused(self.request("GET", f"/v1/audit-reports/{AUDIT}/publish/runs"),
                                credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE)
        publish.assert_not_called()

    def test_the_shell_and_a_profile_sending_publish_are_not_resolved(self):
        # The word is the a2a-reports reader's alone: another role's goes upstream
        # as sent, where it names no stream, and the publish key is never read for it.
        CredentialProxyHandler.report_profiles = frozenset({"auditor"})
        for principal, token in ((self.shell, None), (self.profile, REPORT["token"])):
            self.authenticator.principal = principal
            for suffix in ("latest", f"runs/{RUN}"):
                path = f"/v1/audit-reports/{AUDIT}/publish/{suffix}"
                with self.subTest(role=principal.role, path=path), mock.patch.object(
                    credential_proxy, "report_publish_store_key", side_effect=AssertionError("resolved")
                ):
                    self.assert_relayed("GET", path, self.request("GET", path, token=token))
        # A profile write to it is the repository-key refusal, as any unregistered key.
        self.authenticator.principal = self.profile
        self.store.seen.clear()
        self.assert_refused(self.request("PUT", f"/v1/audit-reports/{AUDIT}/publish/latest", token=REPORT["token"]),
                            credential_proxy.RULE_REPORT_REPOSITORY_KEY)

    def test_a_task_credential_changes_nothing(self):
        # The relay's role is its audience's; a task credential confers no profile reads.
        self.assert_refused(self.request("GET", f"{STREAM}/runs", token=REPORT["token"]), credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE)
        self.assert_refused(self.request("PUT", f"{STREAM}/latest", token=REPORT["token"]), credential_proxy.RULE_REPORT_A2A_REPORTS_WRITE)
        self.assert_refused(self.request("GET", f"/v1/audit-reports/{AUDIT}/acme%2Fterraform/latest", token=REPORT["token"]),
                            credential_proxy.RULE_REPORT_A2A_REPORTS_KEY)

    def test_the_a2a_chat_role_reaches_no_store_route(self):
        self.authenticator.principal = credential_proxy.Principal(
            workload=self.a2a.workload, uid="gw-uid", role=credential_proxy.CALLER_ROLE_A2A_CHAT)
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), code="CALLER_ROLE_FORBIDDEN")

    def test_every_other_route_refuses_the_role(self):
        # ROUTE_ROLES names the role on the store's entry alone.
        reached = [prefix for prefix, roles in credential_proxy.ROUTE_ROLES
                   if credential_proxy.CALLER_ROLE_A2A_REPORTS in roles]
        self.assertEqual([credential_proxy.AUDIT_REPORTS_PREFIX], reached)
        for method, path in (("POST", "/v1/exec"), ("POST", "/v1/chat/api"), ("GET", "/v1/chat/a2a/events"),
                             ("GET", credential_proxy.API_RELAY_PREFIX + "compute.googleapis.com/x"),
                             ("POST", "/v1/vcs/issue-view"), ("POST", "/v1/forge/refresh"),
                             ("POST", credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "developer_knowledge")):
            with self.subTest(method=method, path=path):
                status, answer = self.request(method, path, body=b"{}" if method == "POST" else None)
                self.assertEqual(403, status, answer)
                self.assertEqual("CALLER_ROLE_FORBIDDEN", answer.get("code"), answer)
        self.assertEqual([], self.store.seen)

    def env(self, **extra):
        env = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"{SHELL_SA},{self.a2a.workload},{PROFILE_SA}",
            "CREDENTIAL_PROXY_AUDIENCE": "shell-aud",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "chat-aud",
            "CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE": "a2a-chat-aud",
            credential_proxy.A2A_REPORTS_AUDIENCE_ENV: "reports-aud",
            credential_proxy.A2A_REPORTS_CALLERS_ENV: self.a2a.workload,
            credential_proxy.PROFILE_AUDIENCE_ENV: "profile-aud",
            credential_proxy.PROFILE_IDENTITIES_ENV: json.dumps({PROFILE_SA: {"profile": "auditor", "tier": "unattended"}}),
            "KUBERNETES_SERVICE_HOST": "127.0.0.1",
        }
        env.update(extra)
        return env

    @staticmethod
    def review(username, *audiences):
        return {"status": {"authenticated": True, "audiences": list(audiences),
                           "user": {"username": username, "uid": "u", "groups": []}}}

    def test_only_its_audience_and_the_gateways_account_yield_the_role(self):
        with mock.patch.dict(os.environ, self.env()):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(["reports-aud"], [a for a, r in authenticator.audience_roles.items()
                                           if r == credential_proxy.CALLER_ROLE_A2A_REPORTS])
        self.assertEqual(frozenset({self.a2a.workload}), authenticator.a2a_reports_callers)
        principal_from = authenticator._principal_from
        self.assertEqual(credential_proxy.CALLER_ROLE_A2A_REPORTS, principal_from(self.review(self.a2a.workload, "reports-aud")).role)
        # The gateway keeps its Chat token's role, and no other audience.
        self.assertEqual(credential_proxy.CALLER_ROLE_A2A_CHAT, principal_from(self.review(self.a2a.workload, "a2a-chat-aud")).role)
        for audience in ("shell-aud", "chat-aud", "profile-aud"):
            with self.subTest(gateway_audience=audience), self.assertRaises(credential_proxy.AuthenticationError):
                principal_from(self.review(self.a2a.workload, audience))
        # Any other account presenting the reports audience is refused.
        for username in (SHELL_SA, PROFILE_SA):
            with self.subTest(other=username), self.assertRaises(credential_proxy.AuthenticationError):
                principal_from(self.review(username, "reports-aud"))
        # And no other audience yields the role for anyone.
        for username, audience in ((SHELL_SA, "shell-aud"), (SHELL_SA, "chat-aud"), (PROFILE_SA, "profile-aud")):
            with self.subTest(username=username, audience=audience):
                self.assertNotEqual(credential_proxy.CALLER_ROLE_A2A_REPORTS, principal_from(self.review(username, audience)).role)
        with self.assertRaises(credential_proxy.AuthenticationError):
            principal_from(self.review(self.a2a.workload, "reports-aud", "a2a-chat-aud"))

    def test_with_chat_armed_the_gateway_holds_both_its_audiences(self):
        # Chat armed: the gateway is named by the a2a-chat binding too, which
        # must still let it present the reports audience, and nothing else.
        with mock.patch.dict(os.environ, self.env(**{credential_proxy.A2A_CHAT_CALLERS_ENV: self.a2a.workload})):
            authenticator = credential_proxy.build_authenticator()
        principal_from = authenticator._principal_from
        self.assertEqual(credential_proxy.CALLER_ROLE_A2A_REPORTS, principal_from(self.review(self.a2a.workload, "reports-aud")).role)
        self.assertEqual(credential_proxy.CALLER_ROLE_A2A_CHAT, principal_from(self.review(self.a2a.workload, "a2a-chat-aud")).role)
        for audience in ("shell-aud", "chat-aud", "profile-aud"):
            with self.subTest(gateway_audience=audience), self.assertRaises(credential_proxy.AuthenticationError):
                principal_from(self.review(self.a2a.workload, audience))
        for username in (SHELL_SA, PROFILE_SA):
            with self.subTest(other=username), self.assertRaises(credential_proxy.AuthenticationError):
                principal_from(self.review(username, "reports-aud"))

    def test_no_callers_named_confers_the_role_on_nobody(self):
        with mock.patch.dict(os.environ, self.env(**{credential_proxy.A2A_REPORTS_CALLERS_ENV: ""})):
            authenticator = credential_proxy.build_authenticator()
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(self.review(self.a2a.workload, "reports-aud"))

    def test_an_audience_that_repeats_another_confers_nothing(self):
        for repeated in ("shell-aud", "chat-aud", "a2a-chat-aud"):
            with self.subTest(repeated=repeated), mock.patch.dict(
                os.environ, self.env(**{credential_proxy.A2A_REPORTS_AUDIENCE_ENV: repeated})
            ):
                roles = credential_proxy.build_authenticator().audience_roles
                self.assertNotIn(credential_proxy.CALLER_ROLE_A2A_REPORTS, roles.values())

    def test_a_broker_without_the_audience_still_binds_the_gateway(self):
        # The exec tier: callers rendered, audience dropped. The gateway's
        # account still reaches no shell or chat role there.
        env = self.env()
        del env[credential_proxy.A2A_REPORTS_AUDIENCE_ENV]
        with mock.patch.dict(os.environ, env, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertNotIn(credential_proxy.CALLER_ROLE_A2A_REPORTS, authenticator.audience_roles.values())
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(self.review(self.a2a.workload, "shell-aud"))
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(self.review(self.a2a.workload, "reports-aud"))


class MethodsTest(RoutesTestCase):
    def test_put_and_delete_elsewhere_keep_their_old_answer(self):
        # Before authentication, as before these methods existed: an
        # authenticator that refuses everyone changes nothing here.
        CredentialProxyHandler.authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={"a": credential_proxy.CALLER_ROLE_SHELL}, allowed_callers=frozenset({SHELL_SA}),
            api_host="127.0.0.1", api_port="1", ca_file="/nonexistent", token_file="/nonexistent",
        )
        for method in ("PUT", "DELETE"):
            for path in ("/v1/exec", "/v1/chat/api", "/healthz", "/v1/audit-reportsx", "/", "/v1/vcs/issue-view"):
                with self.subTest(method=method, path=path):
                    connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
                    self.addCleanup(connection.close)
                    connection.request(method, path, body=b"{}" if method == "PUT" else None)
                    response = connection.getresponse()
                    self.assertEqual(501, response.status)
                    self.assertIn(f"Unsupported method ('{method}')", response.read().decode())
        self.assertEqual([], self.store.seen)

    def test_a_path_that_only_starts_like_the_store_keeps_its_old_answer(self):
        # Not one of the store's routes: no role demanded, and the unknown
        # route's 404, as before this change, for any role.
        self.assertEqual((), credential_proxy.required_roles("/v1/audit-reportsx"))
        self.assertEqual(credential_proxy.LABEL_OTHER, credential_proxy._endpoint_label("/v1/audit-reportsx"))
        for role in (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_SHELL):
            self.authenticator.principal = credential_proxy.Principal(workload="w", uid="u", role=role)
            for path in ("/v1/audit-reportsx", "/v1/audit-reports-latest", "/v1/audit-reports?x=1"):
                with self.subTest(role=role, path=path):
                    status, answer = self.request("GET", path)
                    self.assertEqual(404, status, answer)
                    self.assertEqual({"status": "not_found"}, answer)
        self.assertEqual("/v1/audit-reports", credential_proxy._endpoint_label(f"{STREAM}/latest"))
        self.assertEqual([], self.store.seen)

    def test_patch_on_a_store_path_is_still_501(self):
        status, _ = self.request("PATCH", f"{STREAM}/latest", token=REPORT["token"], body=BODY)
        self.assertEqual(501, status)
        self.assertEqual([], self.store.seen)

    def test_post_on_a_store_path_is_not_relayed(self):
        status, answer = self.request("POST", f"{STREAM}/latest", token=REPORT["token"], body=BODY)
        self.assertEqual(credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE, answer.get("rule"), answer)
        self.authenticator.principal = self.shell
        status, _ = self.request("POST", f"{STREAM}/latest", body=BODY)
        self.assertEqual(404, status)
        self.assertEqual([], self.store.seen)

    def test_an_exec_pod_does_not_serve_the_store(self):
        CredentialProxyHandler.broker_role = credential_proxy.EXEC_ROLE
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assertFalse(credential_proxy.exec_pod_serves(method, path))
                self.assert_refused(self.request(method, path, token=REPORT["token"]), status=404)

    def test_a_draining_broker_relays_nothing(self):
        CredentialProxyHandler.draining.set()
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path, token=REPORT["token"]), status=503)


class AuditRecordTest(RoutesTestCase):
    """The store's one line carries the tool-execution audit mapping, with the caller's task keys (#6674)."""

    def setUp(self):
        super().setUp()
        self.audits: list[tuple[str, dict]] = []
        test = self

        class Audits(logging.Handler):
            def emit(self, record):
                audit = getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None)
                if isinstance(audit, dict):
                    test.audits.append((record.getMessage(), audit))

        handler = Audits()
        credential_proxy.LOGGER.addHandler(handler)
        self.addCleanup(credential_proxy.LOGGER.removeHandler, handler)

    def the_record(self):
        """The message and the mapping of the one audit record since the last call."""
        (message, audit), = self.audits
        del self.audits[:]
        return message, audit

    def test_a_relayed_request_is_one_completed_record_with_the_six_keys(self):
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                status, answer = self.request(method, path, token=REPORT["token"])
                self.assertEqual(200, status, answer)
                message, audit = self.the_record()
                self.assertEqual(
                    {
                        "task": "task-1", "jti": expected_task_keys(REPORT)["jti"], "profile": "auditor",
                        "tier": "unattended", "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
                    },
                    task_keys_of(audit),
                )
                self.assertTrue(audit["jti"])
                self.assertEqual(
                    {
                        "event_type": "tool_execution_audit", "tool": "audit-report", "subcommand": method.lower(),
                        "status": "completed", "pod": POD, "class": credential_proxy.CLASS_BACKGROUND,
                        "broker_tier": credential_proxy.broker_tier_of(credential_proxy.ROLE_COMBINED),
                        "broker_pod": credential_proxy._broker_pod(),
                    },
                    {key: value for key, value in audit.items()
                     if key not in ("request_id", "principal") and key not in task_keys_of(audit)},
                )
                self.assertTrue(audit["request_id"])
                self.assertIn(PROFILE_SA, audit["principal"])
                # The line's text is as it was: the path at the sanitiser's default length.
                self.assertTrue(message.startswith(f"audit-report {method} path={path[:64]} principal={PROFILE_SA} "), message)
                self.assertTrue(message.endswith(" status=200 outcome=relayed"), message)

    def test_a_refused_request_is_a_blocked_record_with_the_keys(self):
        path = f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}/latest"
        self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_TRIGGER_STREAM)
        message, audit = self.the_record()
        self.assertEqual(("audit-report", "put", "blocked"), (audit["tool"], audit["subcommand"], audit["status"]))
        self.assertEqual(expected_task_keys(REPORT), task_keys_of(audit))
        self.assertTrue(message.endswith(f" status=403 outcome={credential_proxy.RULE_REPORT_TRIGGER_STREAM}"), message)

    def test_a_credential_with_no_trigger_gives_no_trigger_key(self):
        self.set_gate("read")
        expected = {"task": "task-1", "jti": expected_task_keys(VALID)["jti"], "profile": "auditor", "tier": "read"}
        self.assert_refused(self.request("PUT", f"{STREAM}/latest", token=VALID["token"]), credential_proxy.RULE_REPORT_NO_TRIGGER)
        _, audit = self.the_record()
        self.assertEqual(("put", "blocked"), (audit["subcommand"], audit["status"]))
        self.assertEqual(expected, task_keys_of(audit))
        status, answer = self.request("GET", f"{STREAM}/latest", token=VALID["token"])
        self.assertEqual(200, status, answer)
        _, audit = self.the_record()
        self.assertEqual(("get", "completed"), (audit["subcommand"], audit["status"]))
        self.assertEqual(expected, task_keys_of(audit))

    def test_a_caller_with_no_task_credential_gets_the_record_with_no_task_key(self):
        self.assert_refused(self.request("GET", f"{STREAM}/latest"), credential_proxy.RULE_REPORT_NO_TASK)
        _, audit = self.the_record()
        self.assertEqual("blocked", audit["status"])
        self.assertEqual({}, task_keys_of(audit))
        self.authenticator.principal = self.shell
        for method, path in READS + WRITES:
            with self.subTest(method=method, path=path):
                status, answer = self.request(method, path)
                self.assertEqual(200, status, answer)
                _, audit = self.the_record()
                self.assertEqual((method.lower(), "completed"), (audit["subcommand"], audit["status"]))
                self.assertEqual({}, task_keys_of(audit))
                self.assertEqual(credential_proxy.CLASS_INTERACTIVE, audit["class"])
                self.assertNotIn("pod", audit)

    def test_the_task_keys_never_come_from_the_request(self):
        body = json.dumps(FORGED_BODY_KEYS).encode("utf-8")
        status, answer = self.request("PUT", f"{STREAM}/latest", token=REPORT["token"], body=body, headers=FORGED_HEADERS)
        self.assertEqual(200, status, answer)
        self.assertEqual(body, self.store.seen[-1]["body"])
        message, audit = self.the_record()
        self.assertEqual(expected_task_keys(REPORT), task_keys_of(audit))
        self.assertNotIn("forged", (message + json.dumps(audit)).lower())
        # With no task credential the same request gets no task key.
        self.request("PUT", f"{STREAM}/latest", body=body, headers=FORGED_HEADERS)
        message, audit = self.the_record()
        self.assertEqual({}, task_keys_of(audit))
        self.assertNotIn("forged", (message + json.dumps(audit)).lower())

    def test_the_status_word_follows_the_answer(self):
        for answered, word in ((404, "rejected"), (409, "rejected"), (200, "completed")):
            with self.subTest(answered=answered):
                self.store.answer = (answered, b"{}")
                status, _ = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
                self.assertEqual(answered, status)
                _, audit = self.the_record()
                self.assertEqual(word, audit["status"])
        self.store.close()
        CredentialProxyHandler.report_store = dataclasses.replace(CredentialProxyHandler.report_store, timeout=2.0)
        status, _ = self.request("GET", f"{STREAM}/latest", token=REPORT["token"])
        self.assertEqual(502, status)
        _, audit = self.the_record()
        self.assertEqual("failed", audit["status"])
        self.assertEqual(expected_task_keys(REPORT), task_keys_of(audit))


class AuditVocabularyTest(unittest.TestCase):
    """The store's audit words, with no HTTP."""

    def test_the_status_word_comes_from_the_http_status(self):
        for status, word in (
            (200, "completed"), (204, "completed"), (304, "completed"), (399, "completed"),
            (400, "rejected"), (404, "rejected"), (409, "rejected"), (411, "rejected"), (413, "rejected"), (499, "rejected"),
            (403, "blocked"),
            (500, "failed"), (502, "failed"), (503, "failed"), (504, "failed"),
        ):
            with self.subTest(status=status):
                self.assertEqual(word, credential_proxy.audit_report_audit_status(status))
        for status in http.HTTPStatus:
            self.assertIn(
                credential_proxy.audit_report_audit_status(status),
                (credential_proxy.AUDIT_STATUS_COMPLETED, credential_proxy.AUDIT_STATUS_REJECTED,
                 credential_proxy.AUDIT_STATUS_BLOCKED, credential_proxy.AUDIT_STATUS_FAILED),
            )

    def test_the_method_is_a_closed_word(self):
        self.assertEqual({"GET": "get", "PUT": "put", "DELETE": "delete"}, credential_proxy.AUDIT_REPORT_AUDIT_SUBCOMMANDS)


class WriteDecisionTest(unittest.TestCase):
    """report_write_permitted and report_read_permitted, without HTTP or crypto."""

    ALLOW = frozenset({"fleet-audit", "platform"})

    def trigger(self, stream=AUDIT, origin="builtin", name=None):
        return task_credential.TaskTrigger(name=name or f"schedule/{stream}", origin=origin, stream=stream)

    def write(self, role=credential_proxy.CALLER_ROLE_PROFILE, profile="fleet-audit", trigger="default",
              audit_id=AUDIT, key=GITOPS_KEY, gitops_key=GITOPS_KEY, allowlist=None):
        return credential_proxy.report_write_permitted(
            role, profile, self.trigger() if trigger == "default" else trigger, audit_id, key, gitops_key,
            self.ALLOW if allowlist is None else allowlist,
        )

    def test_the_matching_schedule_is_permitted(self):
        self.assertIsNone(self.write())
        self.assertIsNone(self.write(profile="platform"))
        self.assertIsNone(self.write(key="no_forge%2Flocal", gitops_key=None))

    def test_a_profile_outside_the_allowlist_writes_its_own_schedules_stream(self):
        # #5622: with the allowlist set, its own stream on the install's key.
        self.assertIsNone(self.write(profile="auditor"))
        self.assertEqual(credential_proxy.RULE_REPORT_REPOSITORY_KEY, self.write(profile="auditor", key="acme%2Fterraform"))

    def test_each_refusal(self):
        cases = {
            "another schedule": (self.write(trigger=self.trigger(OTHER_AUDIT)), credential_proxy.RULE_REPORT_TRIGGER_STREAM),
            "no trigger": (self.write(trigger=None), credential_proxy.RULE_REPORT_NO_TRIGGER),
            "user origin": (self.write(trigger=self.trigger(origin="user")), credential_proxy.RULE_REPORT_TRIGGER_ORIGIN),
            "no stream": (self.write(trigger=task_credential.TaskTrigger("schedule/x", "builtin", "")),
                          credential_proxy.RULE_REPORT_TRIGGER_STREAM),
            "name not the schedule": (self.write(trigger=self.trigger(name="stall-watch")), credential_proxy.RULE_REPORT_TRIGGER_STREAM),
            "profile outside, no trigger": (self.write(profile="auditor", trigger=None), credential_proxy.RULE_REPORT_PROFILE),
            "profile outside, another stream's trigger": (
                self.write(profile="auditor", trigger=self.trigger(OTHER_AUDIT)), credential_proxy.RULE_REPORT_TRIGGER_STREAM),
            "empty allowlist": (self.write(allowlist=frozenset()), credential_proxy.RULE_REPORT_PROFILE),
            "no task": (self.write(profile=None), credential_proxy.RULE_REPORT_NO_TASK),
            "profile not a str": (self.write(profile=["fleet-audit"]), credential_proxy.RULE_REPORT_PROFILE),
            "wrong key": (self.write(key="acme%2Fterraform"), credential_proxy.RULE_REPORT_REPOSITORY_KEY),
            "no_forge beside a gitops repo": (self.write(key="no_forge%2Flocal"), credential_proxy.RULE_REPORT_REPOSITORY_KEY),
            "gitops key with none named": (self.write(gitops_key=None), credential_proxy.RULE_REPORT_REPOSITORY_KEY),
            "empty gitops key": (self.write(key="", gitops_key=""), credential_proxy.RULE_REPORT_REPOSITORY_KEY),
            "other role": (self.write(role=credential_proxy.CALLER_ROLE_SESSION), credential_proxy.RULE_REPORT_ROLE),
            "no role": (self.write(role=""), credential_proxy.RULE_REPORT_ROLE),
            "role not a str": (self.write(role=None), credential_proxy.RULE_REPORT_ROLE),
        }
        for name, (got, rule) in cases.items():
            with self.subTest(name):
                self.assertEqual(rule, got)

    def test_the_shell(self):
        shell = credential_proxy.CALLER_ROLE_SHELL
        registered = frozenset({GITOPS_KEY, "acme%2Fterraform"})
        self.assertIsNone(self.write(role=shell, profile=None, trigger=None, audit_id="any-audit"))
        self.assertEqual(credential_proxy.RULE_REPORT_REPOSITORY_KEY,
                         self.write(role=shell, profile=None, trigger=None, key="acme%2Fterraform"))
        write = credential_proxy.report_write_permitted
        self.assertIsNone(write(shell, None, None, AUDIT, "acme%2Fterraform", GITOPS_KEY, self.ALLOW, registered))
        for key in ("other%2Frepo", "ACME%2Fterraform", "no_forge%2Flocal"):
            with self.subTest(key=key):
                self.assertEqual(credential_proxy.RULE_REPORT_REPOSITORY_KEY,
                                 write(shell, None, None, AUDIT, key, GITOPS_KEY, self.ALLOW, registered | {"no_forge%2Flocal"}))
        # A profile task gets the publish target alone, whatever is registered.
        self.assertEqual(credential_proxy.RULE_REPORT_REPOSITORY_KEY, write(
            credential_proxy.CALLER_ROLE_PROFILE, "fleet-audit", self.trigger(), AUDIT, "acme%2Fterraform", GITOPS_KEY,
            self.ALLOW, registered))
        self.assertIsNone(credential_proxy.report_read_permitted(shell, None, frozenset()))

    def test_reads(self):
        read = credential_proxy.report_read_permitted
        profile = credential_proxy.CALLER_ROLE_PROFILE
        self.assertIsNone(read(profile, "fleet-audit", self.ALLOW))
        self.assertEqual(credential_proxy.RULE_REPORT_PROFILE, read(profile, "auditor", self.ALLOW))
        self.assertEqual(credential_proxy.RULE_REPORT_NO_TASK, read(profile, None, self.ALLOW))
        for role in ("", None, credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_MCP):
            with self.subTest(role=role):
                self.assertEqual(credential_proxy.RULE_REPORT_ROLE, read(role, "fleet-audit", self.ALLOW))
                self.assertEqual(credential_proxy.RULE_REPORT_ROLE,
                                 read(role, None, self.ALLOW, credential_proxy.REPORT_ROUTE_LATEST, "publish"))

    def test_the_a2a_reports_role(self):
        a2a = credential_proxy.CALLER_ROLE_A2A_REPORTS
        read = credential_proxy.report_read_permitted
        latest, run = credential_proxy.REPORT_ROUTE_LATEST, credential_proxy.REPORT_ROUTE_RUN
        word = credential_proxy.REPORT_A2A_PUBLISH_KEY
        self.assertEqual("publish", word)
        self.assertIsNone(read(a2a, None, frozenset(), latest, word))
        self.assertIsNone(read(a2a, None, frozenset(), run, word))
        cases = {
            "the list": (read(a2a, None, frozenset(), credential_proxy.REPORT_ROUTE_LIST, None),
                         credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE),
            "the run index": (read(a2a, None, frozenset(), credential_proxy.REPORT_ROUTE_RUNS, word),
                              credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE),
            "no route": (read(a2a, None, frozenset(), None, word), credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE),
            "the publish key itself": (read(a2a, None, frozenset(), latest, GITOPS_KEY), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY),
            "no_forge itself": (read(a2a, None, frozenset(), run, "no_forge%2Flocal"), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY),
            "another key": (read(a2a, None, frozenset(), latest, "acme%2Fterraform"), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY),
            "no key": (read(a2a, None, frozenset(), latest), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY),
            "empty key": (read(a2a, None, frozenset(), latest, ""), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY),
            "key not a str": (read(a2a, None, frozenset(), latest, [word]), credential_proxy.RULE_REPORT_A2A_REPORTS_KEY),
            "an allowlisted profile is no help": (read(a2a, "fleet-audit", self.ALLOW, latest, "acme%2Fterraform"),
                                                  credential_proxy.RULE_REPORT_A2A_REPORTS_KEY),
        }
        for name, (got, rule) in cases.items():
            with self.subTest(name):
                self.assertEqual(rule, got)
        self.assertNotIn(credential_proxy.RULE_REPORT_A2A_REPORTS_KEY,
                         (credential_proxy.RULE_REPORT_REPOSITORY_KEY, credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE,
                          credential_proxy.RULE_REPORT_A2A_REPORTS_WRITE))
        write = credential_proxy.report_write_permitted
        for key, publish in ((GITOPS_KEY, GITOPS_KEY), ("no_forge%2Flocal", None)):
            with self.subTest(key=key):
                self.assertEqual(credential_proxy.RULE_REPORT_A2A_REPORTS_WRITE,
                                 write(a2a, "fleet-audit", self.trigger(), AUDIT, key, publish, self.ALLOW, frozenset({key})))
        # The a2a-chat role reads and writes nothing here.
        self.assertEqual(credential_proxy.RULE_REPORT_ROLE,
                         read(credential_proxy.CALLER_ROLE_A2A_CHAT, None, frozenset(), latest, word))
        self.assertEqual(credential_proxy.RULE_REPORT_ROLE, write(
            credential_proxy.CALLER_ROLE_A2A_CHAT, None, None, AUDIT, GITOPS_KEY, GITOPS_KEY, self.ALLOW))

    def test_the_route_kinds(self):
        kind = credential_proxy.report_route_kind
        self.assertEqual(credential_proxy.REPORT_ROUTE_LIST, kind("/v1/audit-reports"))
        self.assertEqual(credential_proxy.REPORT_ROUTE_LATEST, kind(f"{STREAM}/latest"))
        self.assertEqual(credential_proxy.REPORT_ROUTE_RUNS, kind(f"{STREAM}/runs"))
        self.assertEqual(credential_proxy.REPORT_ROUTE_RUN, kind(f"{STREAM}/runs/{RUN}"))
        for path in (STREAM, f"{STREAM}/latest/x", f"{STREAM}/other", f"{STREAM}/latest/{RUN}", "/v1/audit-reports/x"):
            with self.subTest(path=path):
                self.assertIsNone(kind(path))


def _load_audit_report():
    spec = importlib.util.spec_from_file_location("audit_report_for_routes_test", AUDIT_REPORT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StoreKeyTest(unittest.TestCase):
    """report_store_key against audit_report.reports_dir_for, the file store's writer."""

    @classmethod
    def setUpClass(cls):
        cls.audit_report = _load_audit_report()

    def test_the_mirrored_constants_are_equal(self):
        ar = self.audit_report
        self.assertEqual(ar.STORE_PATH_SEPARATOR, credential_proxy.REPORT_STORE_PATH_SEPARATOR)
        self.assertEqual(ar.NO_FORGE_REPO, credential_proxy.REPORT_NO_FORGE_REPO)
        self.assertEqual(ar.REPORT_REPO_SEGMENT_RE.pattern, credential_proxy.REPORT_REPO_SEGMENT_RE.pattern)
        # The report store takes the builtin origin alone, one of the origins the
        # verifier knows; a migrated schedule's trigger (#9880) is never its.
        self.assertEqual(credential_proxy.REPORT_TRIGGER_ORIGIN, task_credential.TRIGGER_ORIGIN_BUILTIN)
        self.assertIn(credential_proxy.REPORT_TRIGGER_ORIGIN, task_credential.TRIGGER_ORIGINS)
        self.assertNotEqual(credential_proxy.REPORT_TRIGGER_ORIGIN, task_credential.TRIGGER_ORIGIN_MIGRATED)
        self.assertEqual(task_credential.TRIGGER_SCHEDULE_SOURCE, credential_proxy.REPORT_TRIGGER_SCHEDULE_SOURCE)
        self.assertEqual("no_forge%2Flocal", credential_proxy.REPORT_NO_FORGE_STORE_KEY)

    def test_the_cap_is_the_listeners(self):
        tree = ast.parse(LISTENER_PATH.read_text(encoding="utf-8"))
        (value,) = [
            node.value for node in tree.body
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "REPORT_MAX_BYTES" for t in node.targets)
        ]
        # The listener spells it `1 << 20`: read the shift, nothing evaluated.
        self.assertIsInstance(value, ast.BinOp)
        self.assertIsInstance(value.op, ast.LShift)
        cap = ast.literal_eval(value.left) << ast.literal_eval(value.right)
        self.assertEqual(cap, credential_proxy.AUDIT_REPORT_MAX_BYTES)

    def test_the_key_names_the_file_stores_directory(self):
        root = Path("/reports-root")
        with mock.patch.dict(os.environ, {"FLEET_AUDIT_REPORTS_DIR": str(root)}):
            for repo in ("acme/gitops", "Acme/GitOps", "github.com/acme/gitops", "GitHub.com/Acme/GitOps",
                         "gitlab.com/group/sub/repo", "ghe.example.com/Acme/GitOps", "git.example.org/a/b/c/d",
                         "no_forge/local"):
                with self.subTest(repo=repo):
                    relative = self.audit_report.reports_dir_for("x", repo).relative_to(root / "x")
                    expected = "/".join(relative.parts)
                    self.assertEqual(urllib.parse.quote(expected, safe=""), credential_proxy.report_store_key(repo))

    def test_the_clients_key_is_the_brokers(self):
        """report_status.broker_store_key, which the fleet-audit scripts send,
        against report_store_key, which the broker checks a write's key with."""
        spec = importlib.util.spec_from_file_location("report_status_for_routes_test", REPORT_STATUS_PATH)
        report_status = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(report_status)
        for repo in ("acme/gitops", "Acme/GitOps", "github.com/acme/gitops", "GitHub.com/Acme/GitOps",
                     "ghe.example.com/Acme/GitOps", "GHE.example.com/acme/gitops/extra",
                     "gitlab.com/group/sub/repo", "gitlab.com/Acme/infra", "git.example.org/a/b/c/d",
                     "no_forge/local", "my.org/repo"):
            with self.subTest(repo=repo):
                self.assertEqual(credential_proxy.report_store_key(repo), report_status.broker_store_key(repo))
        for repo in ("acme", "acme/../x", "a/b/c", "acme/", "/acme", "acme/gi tops", ""):
            with self.subTest(repo=repo):
                self.assertIsNone(credential_proxy.report_store_key(repo))
                with self.assertRaises(ValueError):
                    report_status.broker_store_key(repo)
        self.assertEqual(credential_proxy.AUDIT_REPORTS_PREFIX, report_status.AUDIT_REPORTS_ROUTE)
        # The header rules report_status restates stdlib-only (#6097).
        import credential_proxy_client  # noqa: PLC0415

        self.assertEqual(credential_proxy_client.AUDIT_REPORTS_ROUTE, report_status.AUDIT_REPORTS_ROUTE)
        self.assertEqual(credential_proxy_client.BROKER_URL_ENV, report_status.BROKER_URL_ENV)
        self.assertEqual(credential_proxy_client.TASK_TOKEN_FILE_ENV, report_status.TASK_TOKEN_FILE_ENV)
        self.assertEqual(credential_proxy_client.TASK_CREDENTIAL_HEADER, report_status.TASK_CREDENTIAL_HEADER)
        self.assertEqual(credential_proxy_client.MAX_TASK_CREDENTIAL_BYTES, report_status.MAX_TASK_CREDENTIAL_BYTES)
        self.assertEqual(credential_proxy_client._TASK_CREDENTIAL_SHAPE.pattern, report_status._TASK_CREDENTIAL_SHAPE.pattern)
        self.assertEqual(credential_proxy.TASK_CREDENTIAL_HEADER, report_status.TASK_CREDENTIAL_HEADER)

    def test_spellings(self):
        key = credential_proxy.report_store_key
        self.assertEqual("acme%2Fgitops", key("Acme/GitOps"))
        self.assertEqual("acme%2Fgitops", key("github.com/acme/gitops"))
        self.assertEqual("ghe.example.com%2Facme%252Fgitops", key("ghe.example.com/acme/gitops"))
        self.assertEqual("gitlab.com%2Fgroup%252Fsub%252Frepo", key("gitlab.com/Group/Sub/Repo"))

    def test_names_the_file_store_refuses(self):
        for repo in ("acme", "acme/../x", "a/b/c", "acme/", "/acme", "acme/gi tops", "", None, 3):
            with self.subTest(repo=repo):
                with self.assertRaises((ValueError, AttributeError, TypeError)):
                    self.audit_report.reports_dir_for("x", repo) if isinstance(repo, str) else repo.lower()
                self.assertIsNone(credential_proxy.report_store_key(repo))

    def test_every_key_holds_an_escaped_slash_so_none_is_the_publish_word(self):
        # The a2a-reports reader's REPORT_A2A_PUBLISH_KEY holds no %2F, so it
        # can never be a real stream's key: every key report_store_key yields does.
        import random
        rng = random.Random(5619)
        alphabet = "abcXYZ019_.-/ %:@"
        repos = ["publish", "publish/", "/publish", "github.com/publish", "a/publish", "publish/a", "no_forge/local",
                 "acme/gitops", "gitlab.com/a/b/c", "x.y/a/b", "..", "./a", "a/."]
        repos += ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 24))) for _ in range(20000)]
        yielded = 0
        for repo in repos:
            got = credential_proxy.report_store_key(repo)
            if got is None:
                continue
            yielded += 1
            with self.subTest(repo=repo):
                self.assertIn("%2F", got)
                self.assertNotEqual(credential_proxy.REPORT_A2A_PUBLISH_KEY, got)
        self.assertGreater(yielded, 100)
        self.assertNotIn("%2F", credential_proxy.REPORT_A2A_PUBLISH_KEY.upper())


class PublishKeyTest(unittest.TestCase):
    """report_publish_store_key: audit_report's publish target for the install, as a store key."""

    TERRAFORM = {"type": "github", "url": "https://github.com/acme/terraform"}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        patcher = mock.patch.dict(os.environ, {
            "GITOPS_STATE_PATH": str(self.tmp / "managed_repos"),
            "GITOPS_WORKSPACE": str(self.tmp / "workspaces"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, credential_proxy, "_managed_repository_cache", None)
        self.addCleanup(setattr, credential_proxy, "_managed_repository_name_cache", None)

    def state(self, managed, gitops=None, github_host=None):
        credential_proxy._managed_repository_cache = None
        credential_proxy._managed_repository_name_cache = None
        (self.tmp / "managed_repos").write_text(json.dumps(managed), encoding="utf-8")
        for name, value in (("gitops_repo", gitops), ("github_host", github_host)):
            (self.tmp / name).unlink(missing_ok=True)
            if value is not None:
                (self.tmp / name).write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    CASES = {
        "two, gitops set": ([GITOPS, TERRAFORM], GITOPS, None, GITOPS_KEY),
        "two, no gitops": ([GITOPS, TERRAFORM], None, None, None),
        "two, a stale gitops key": ([GITOPS, TERRAFORM], {"type": "github", "url": "https://github.com/acme/removed"}, None, None),
        "one, no gitops role": ([TERRAFORM], None, None, "acme%2Fterraform"),
        "one, gitops naming another": ([TERRAFORM], GITOPS, None, "acme%2Fterraform"),
        "none": ([], None, None, None),
        "GHES, mixed case": ([{"type": "github", "url": "https://ghe.example.com/Acme/GitOps"}], None, "ghe.example.com",
                             "ghe.example.com%2Facme%252Fgitops"),
        # Entries audit_report's reader (get_managed_repos) skips, beside one
        # it serves: the script publishes to the served one, so the broker
        # must not count the skipped one (managed_repositories() keeps both).
        "one served, one unserved type, no gitops": (
            [TERRAFORM, {"type": "GitLab", "url": "https://gitlab.example.com/acme/infra"}], None, None,
            "acme%2Fterraform"),
        "one served, one ported non-Gitea URL, no gitops": (
            [TERRAFORM, {"type": "gitlab", "url": "https://gitlab.example.com:8443/acme/infra"}], None, None,
            "acme%2Fterraform"),
        "GitLab, two, gitops set": ([{"type": "gitlab", "url": "https://gitlab.example.com/platform/infra/gitops"}, TERRAFORM],
                                    {"type": "gitlab", "url": "https://gitlab.example.com/platform/infra/gitops"}, None,
                                    "gitlab.example.com%2Fplatform%252Finfra%252Fgitops"),
    }

    def test_each_case(self):
        for name, (managed, gitops, host, want) in self.CASES.items():
            with self.subTest(name):
                self.state(managed, gitops, host)
                self.assertEqual(want, credential_proxy.report_publish_store_key())

    def test_each_case_matches_audit_reports_resolution(self):
        # audit_report's own answer for the same state: resolve_repo_or_no_forge,
        # with NoGitOpsRepo (several repositories, no usable key) read as the
        # no-repository-chosen envelope under no_forge, as finish writes it.
        audit_report = _load_audit_report()
        root = self.tmp / "reports"
        for name, (managed, gitops, host, _) in self.CASES.items():
            with self.subTest(name), mock.patch.dict(os.environ, {"FLEET_AUDIT_REPORTS_DIR": str(root)}), \
                    mock.patch("subprocess.run", side_effect=AssertionError("no kubectl")):
                self.state(managed, gitops, host)
                try:
                    repo = audit_report.resolve_repo_or_no_forge(AUDIT)
                except audit_report.NoGitOpsRepo:
                    repo = audit_report.NO_FORGE_REPO
                relative = audit_report.reports_dir_for(AUDIT, repo).relative_to(root / AUDIT)
                expected = urllib.parse.quote("/".join(relative.parts), safe="")
                got = credential_proxy.report_publish_store_key() or credential_proxy.REPORT_NO_FORGE_STORE_KEY
                self.assertEqual(expected, got)

    def test_the_registered_keys_are_every_managed_repository(self):
        self.state([GITOPS, self.TERRAFORM])
        self.assertEqual(
            frozenset({GITOPS_KEY, "acme%2Fterraform"}),
            credential_proxy.report_install_store_keys()[1],
        )

    def test_an_entry_audit_report_skips_is_never_registered(self):
        for name, skipped in (
            ("unserved type", {"type": "GitLab", "url": "https://gitlab.example.com/acme/infra"}),
            ("ported non-Gitea URL", {"type": "gitlab", "url": "https://gitlab.example.com:8443/acme/infra"}),
        ):
            with self.subTest(name):
                self.state([self.TERRAFORM, skipped])
                registered = credential_proxy.report_install_store_keys()[1]
                # Exact equality: the skipped GitLab entry contributes no key.
                self.assertEqual(frozenset({"acme%2Fterraform"}), registered)

    def test_the_names_are_cached_as_managed_repositories_is(self):
        self.state([self.TERRAFORM], GITOPS)
        self.assertEqual("acme%2Fterraform", credential_proxy.report_publish_store_key())
        # A list edit inside the window is not read; once the cache is dropped
        # (or expires) it is.
        (self.tmp / "managed_repos").write_text(json.dumps([GITOPS, self.TERRAFORM]), encoding="utf-8")
        self.assertEqual("acme%2Fterraform", credential_proxy.report_publish_store_key())
        credential_proxy._managed_repository_name_cache = None
        self.assertEqual(GITOPS_KEY, credential_proxy.report_publish_store_key())

    def test_unreadable_state_raises(self):
        self.state([GITOPS, self.TERRAFORM], GITOPS)
        for target in ("gitops_workspace.get_managed_repos", "gitops_workspace.gitops_repo_key_text"):
            with self.subTest(target=target), mock.patch(target, side_effect=RuntimeError("unreadable")):
                credential_proxy._managed_repository_cache = None
                credential_proxy._managed_repository_name_cache = None
                with self.assertRaises(credential_proxy.ReportStoreUnavailable):
                    credential_proxy.report_publish_store_key()

    def test_the_pure_rule(self):
        rule = credential_proxy.report_publish_store_key_for
        self.assertIsNone(rule([], "acme/gitops"))
        self.assertEqual("acme%2Fterraform", rule(["acme/terraform"], None))
        self.assertIsNone(rule(["acme/gitops", "acme/terraform"], None))
        self.assertEqual(GITOPS_KEY, rule(["acme/gitops", "acme/terraform"], "acme/gitops"))


class ConfigurationTest(unittest.TestCase):
    def test_the_store_from_env(self):
        url, token = credential_proxy.AUDIT_REPORT_STORE_URL_ENV, credential_proxy.AUDIT_REPORT_STORE_TOKEN_FILE_ENV
        good = {url: "http://platformagent-report-store.kubeagents-system.svc.cluster.local:8700", token: "/var/run/t/token"}
        with mock.patch.dict(os.environ, good):
            relay = credential_proxy.report_store_from_env(credential_proxy.ROLE_COMBINED)
            self.assertEqual(("http", "platformagent-report-store.kubeagents-system.svc.cluster.local", 8700), (relay.scheme, relay.host, relay.port))
            self.assertIsNone(credential_proxy.report_store_from_env(credential_proxy.EXEC_ROLE))
        for env in ({}, {url: good[url]}, {token: good[token]}, {**good, url: "http://h:8700/prefix"},
                    {**good, url: "ftp://h"}, {**good, url: "http://u:p@h:1"}, {**good, url: "http://h:99999"}):
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertIsNone(credential_proxy.report_store_from_env(credential_proxy.ROLE_COMBINED))

    def test_the_profiles_from_env(self):
        name = credential_proxy.REPORT_PROFILES_ENV
        for raw, want in (("fleet-audit,platform", {"fleet-audit", "platform"}), ("", set()), (" fleet-audit , ", {"fleet-audit"}),
                          ("Fleet-Audit,platform", {"platform"}), ("*", set()), ("a b", set())):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {name: raw}):
                    self.assertEqual(frozenset(want), credential_proxy.report_profiles_from_env())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(frozenset(), credential_proxy.report_profiles_from_env())

    def test_the_route_table_admits_the_shell_profile_and_a2a_reports_alone(self):
        want = (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_A2A_REPORTS)
        self.assertEqual(want, credential_proxy.required_roles("/v1/audit-reports"))
        self.assertEqual(want, credential_proxy.required_roles(f"{STREAM}/latest"))


class WriterStampTest(RoutesTestCase):
    """The broker stamps who wrote each run (fleet-audit-report-store.md §3), from the verified caller alone."""

    PUT_RUN = f"{STREAM}/runs/{RUN}"
    FORGED = "builtin-schedule:compliance-audit:forged-task"

    def answer(self, method, path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, body=BODY if method == "PUT" else None, headers=headers or {})
        response = connection.getresponse()
        response.read()
        return response

    def test_a_profile_write_is_stamped_with_its_audit_and_task(self):
        self.assert_relayed("PUT", self.PUT_RUN, self.request("PUT", self.PUT_RUN, token=REPORT["token"]), BODY)
        self.assertEqual([f"builtin-schedule:{AUDIT}:{REPORT['claims']['task']}"], self.store.seen[-1]["writer"])
        # The task id is the credential's own claim.
        trigger = task_credential.TaskTrigger(name=f"schedule/{AUDIT}", origin="builtin", stream=AUDIT)
        gate = _StandInGate("auditor", trigger)
        gate.task = dataclasses.replace(gate.task, task="task-9z")
        CredentialProxyHandler.profile_gate = gate
        self.assert_relayed("PUT", self.PUT_RUN, self.request("PUT", self.PUT_RUN, token="t"), BODY)
        self.assertEqual([f"builtin-schedule:{AUDIT}:task-9z"], self.store.seen[-1]["writer"])

    def test_a_shell_write_is_stamped_shell(self):
        self.authenticator.principal = self.shell
        self.assert_relayed("PUT", self.PUT_RUN, self.request("PUT", self.PUT_RUN), BODY)
        self.assertEqual(["shell"], self.store.seen[-1]["writer"])

    def test_a_forged_writer_is_replaced_by_the_real_one(self):
        for principal, token, want in (
            (self.shell, None, "shell"),
            (self.profile, REPORT["token"], f"builtin-schedule:{AUDIT}:task-1"),
        ):
            for name in ("X-Report-Writer", "x-report-writer", "X-REPORT-WRITER"):
                for forged in ("shell", self.FORGED, f"builtin-schedule:{AUDIT}:task-1"):
                    with self.subTest(caller=want, name=name, forged=forged):
                        self.authenticator.principal = principal
                        self.store.seen.clear()
                        self.assert_relayed("PUT", self.PUT_RUN,
                                            self.request("PUT", self.PUT_RUN, token=token, headers={name: forged}), BODY)
                        self.assertEqual([want], self.store.seen[-1]["writer"])

    def test_no_other_write_carries_a_writer(self):
        # PUT latest copies the matched run's writer in the listener, and a
        # DELETE writes none: the broker stamps neither, and strips a forged one.
        for method, path in ((("PUT", f"{STREAM}/latest")), ("DELETE", f"{STREAM}/latest")):
            with self.subTest(method=method):
                self.assert_relayed(method, path, self.request(method, path, token=REPORT["token"],
                                                               headers={"X-Report-Writer": self.FORGED}), BODY)
                self.assertEqual([], self.store.seen[-1]["writer"])

    def test_a_client_cannot_send_a_writer_on_a_read(self):
        for principal, token in ((self.shell, None), (self.profile, REPORT["token"])):
            for method, path in READS:
                with self.subTest(principal=principal.role, path=path):
                    self.authenticator.principal = principal
                    self.assert_relayed(method, path, self.request(method, path, token=token,
                                                                   headers={"x-report-writer": self.FORGED}))
                    self.assertEqual([], self.store.seen[-1]["writer"])

    def test_the_listeners_writer_is_passed_on_and_nothing_else(self):
        self.store.answer_writer = "builtin-schedule:compliance-audit:task-1"
        for principal, token in ((self.shell, {}), (self.profile, {credential_proxy.TASK_CREDENTIAL_HEADER: REPORT["token"]})):
            for path in (f"{STREAM}/latest", f"{STREAM}/runs/{RUN}"):
                with self.subTest(principal=principal.role, path=path):
                    self.authenticator.principal = principal
                    response = self.answer("GET", path, token)
                    self.assertEqual(200, response.status)
                    self.assertEqual(self.store.answer_writer, response.getheader("X-Report-Writer"))
                    self.assertIsNone(response.getheader("X-Listener-Other"))

    def test_the_a2a_reports_read_receives_the_writer(self):
        self.authenticator.principal = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:platformagent-gateway", uid="gw-uid",
            role=credential_proxy.CALLER_ROLE_A2A_REPORTS,
        )
        self.store.answer_writer = "shell"
        for suffix in ("latest", f"runs/{RUN}"):
            with self.subTest(suffix=suffix):
                response = self.answer("GET", f"/v1/audit-reports/{AUDIT}/publish/{suffix}",
                                       {"X-Report-Writer": self.FORGED})
                self.assertEqual(200, response.status)
                self.assertEqual("shell", response.getheader("X-Report-Writer"))
                self.assertEqual([], self.store.seen[-1]["writer"])
        # No writer from the listener: none to the caller.
        self.store.answer_writer = None
        self.assertIsNone(self.answer("GET", f"/v1/audit-reports/{AUDIT}/publish/latest").getheader("X-Report-Writer"))

    def test_a_listener_writer_that_is_not_a_writer_is_dropped(self):
        self.authenticator.principal = self.shell
        for bad in ("Shell", "builtin-schedule:a", "shell, shell", "profile:x"):
            with self.subTest(bad=bad):
                self.store.answer_writer = bad
                response = self.answer("GET", f"{STREAM}/latest")
                self.assertEqual(200, response.status)
                self.assertIsNone(response.getheader("X-Report-Writer"))

    def test_a_task_id_that_makes_no_writer_is_refused_unrelayed(self):
        trigger = task_credential.TaskTrigger(name=f"schedule/{AUDIT}", origin="builtin", stream=AUDIT)
        gate = _StandInGate("auditor", trigger)
        gate.task = dataclasses.replace(gate.task, task="Not:A-Label")
        CredentialProxyHandler.profile_gate = gate
        self.assert_refused(self.request("PUT", self.PUT_RUN, token="t"), credential_proxy.RULE_REPORT_WRITER)

    def test_report_writer_for(self):
        cp = credential_proxy
        task = dataclasses.replace(_StandInGate("auditor", None).task, task="task-2")
        self.assertEqual("shell", cp.report_writer_for(cp.CALLER_ROLE_SHELL, None, AUDIT))
        self.assertEqual("shell", cp.report_writer_for(cp.CALLER_ROLE_SHELL, task, AUDIT))
        self.assertEqual(f"builtin-schedule:{AUDIT}:task-2", cp.report_writer_for(cp.CALLER_ROLE_PROFILE, task, AUDIT))
        for role, claims in ((cp.CALLER_ROLE_PROFILE, None), (cp.CALLER_ROLE_A2A_REPORTS, task), ("", task),
                             (cp.CALLER_ROLE_CHAT, task)):
            with self.subTest(role=role):
                self.assertIsNone(cp.report_writer_for(role, claims, AUDIT))

    def test_the_writer_names_are_the_listeners(self):
        tree = ast.parse(LISTENER_PATH.read_text(encoding="utf-8"))
        listener = {
            target.id: node.value.value
            for node in tree.body if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets if isinstance(target, ast.Name)
        }
        cp = credential_proxy
        self.assertEqual(listener["REPORT_WRITER_HEADER"], cp.REPORT_WRITER_HEADER)
        self.assertEqual(listener["REPORT_WRITER_SHELL"], cp.REPORT_WRITER_SHELL)
        self.assertEqual(listener["REPORT_WRITER_BUILTIN"], cp.REPORT_WRITER_BUILTIN)
        self.assertEqual(listener["_WRITER_LABEL"], cp._REPORT_WRITER_LABEL)



class RunStartRouteTest(RoutesTestCase):
    """The run-start record (#6812): `runs/started-<run>` rides the run routes, under a run write's rules alone."""

    START = f"{STREAM}/runs/started-task-1"

    def test_the_matching_schedule_writes_and_reads_its_record_unstamped(self):
        self.assert_relayed("PUT", self.START, self.request("PUT", self.START, token=REPORT["token"]), BODY)
        # No writer stamp: the record is no report.
        self.assertEqual([], self.store.seen[-1]["writer"])
        self.assert_relayed("GET", self.START, self.request("GET", self.START, token=REPORT["token"]))

    def test_the_shell_writes_and_reads_a_record_unstamped(self):
        self.authenticator.principal = self.shell
        self.assert_relayed("PUT", self.START, self.request("PUT", self.START), BODY)
        self.assertEqual([], self.store.seen[-1]["writer"])
        self.assert_relayed("GET", self.START, self.request("GET", self.START))

    def test_a_forged_writer_on_a_record_is_dropped(self):
        self.authenticator.principal = self.shell
        self.assert_relayed("PUT", self.START, self.request("PUT", self.START, headers={"X-Report-Writer": "shell"}), BODY)
        self.assertEqual([], self.store.seen[-1]["writer"])

    def test_another_streams_record_is_refused_by_the_stream_rule(self):
        path = f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}/runs/started-task-1"
        self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_TRIGGER_STREAM)

    def test_another_repository_key_is_refused_by_the_key_rule(self):
        for key in ("acme%2Fterraform", "no_forge%2Flocal", "Acme%2Fgitops"):
            with self.subTest(key=key):
                path = f"/v1/audit-reports/{AUDIT}/{key}/runs/started-task-1"
                self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_REPOSITORY_KEY)

    def test_a_profile_task_writes_only_its_own_runs_record(self):
        # The run id in the name must be the verified credential's task id: a
        # task cannot overwrite, mark done or crowd out another run's record.
        self.assertEqual("task-1", REPORT["claims"]["task"])
        for other in ("task-2", "local-0a1b2c3d4e5f", "cron-0123456789abcdef", "task-10"):
            with self.subTest(run=other):
                path = f"{STREAM}/runs/started-{other}"
                self.assert_refused(
                    self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_RUN_START_TASK
                )
        # Reading another run's record stays a read, and the shell is unbound.
        other = f"{STREAM}/runs/started-task-2"
        self.assert_relayed("GET", other, self.request("GET", other, token=REPORT["token"]))
        self.store.seen.clear()
        self.authenticator.principal = self.shell
        self.assert_relayed("PUT", other, self.request("PUT", other), BODY)

    def test_a_task_with_no_trigger_writes_no_record(self):
        self.set_gate("read")
        self.assert_refused(self.request("PUT", self.START, token=VALID["token"]), credential_proxy.RULE_REPORT_NO_TRIGGER)

    def test_the_a2a_report_reader_neither_reads_nor_writes_a_record(self):
        self.authenticator.principal = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:platformagent-gateway", uid="gw-uid",
            role=credential_proxy.CALLER_ROLE_A2A_REPORTS,
        )
        for stream in (STREAM, f"/v1/audit-reports/{AUDIT}/publish"):
            with self.subTest(stream=stream):
                path = f"{stream}/runs/started-task-1"
                self.assert_refused(self.request("GET", path), credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE)
                self.assert_refused(self.request("PUT", path), credential_proxy.RULE_REPORT_A2A_REPORTS_WRITE)

    def test_every_other_route_refuses_the_name(self):
        self.authenticator.principal = self.shell
        for method, path in (
            ("DELETE", self.START),
            ("GET", f"{self.START}/latest"),
            ("PUT", f"{STREAM}/started-task-1"),
            ("DELETE", f"{STREAM}/latest/started-task-1"),
            ("GET", f"{STREAM}/runs/started-Task-1"),
            ("PUT", f"{STREAM}/runs/started-"),
            ("PUT", f"{STREAM}/runs/started-{'a' * 64}"),
            ("PUT", f"{STREAM}/runs/started-task-1.json"),
            ("GET", f"{STREAM}/runs/started-task%2D1"),
        ):
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), status=404)

    def test_the_route_kind_and_the_listeners_names(self):
        cp = credential_proxy
        self.assertEqual(cp.REPORT_ROUTE_RUN_START, cp.report_route_kind(self.START))
        self.assertEqual(cp.REPORT_ROUTE_RUN, cp.report_route_kind(f"{STREAM}/runs/{RUN}"))
        self.assertNotIn(cp.REPORT_ROUTE_RUN_START, cp.REPORT_A2A_READ_ROUTES)
        tree = ast.parse(LISTENER_PATH.read_text(encoding="utf-8"))
        listener = {
            target.id: node.value.value
            for node in tree.body if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets if isinstance(target, ast.Name)
        }
        self.assertEqual(listener["RUN_START_PREFIX"], cp.REPORT_RUN_START_PREFIX)
        self.assertEqual(f"{listener['RUN_START_PREFIX']}{listener['_RUN_ID']}", cp._REPORT_RUN_START)


class _LyingCode(str):
    """A str subclass that equals a listed failure code and prints its own text."""

    def __eq__(self, other):
        return other == "SNAPSHOT_TOO_LARGE" or str.__eq__(self, other)

    def __hash__(self):
        return hash("SNAPSHOT_TOO_LARGE")


class _FakeDeclaredSearch:
    """The broker's declared-intent search, as the handler calls it."""

    def __init__(self):
        self.calls: list[tuple[str, str, str]] = []
        self.record: dict | None = None
        self.fails: Exception | None = None

    def declared_intent_record(self, repository, audit_id, run_id):
        self.calls.append((repository, audit_id, run_id))
        if self.fails is not None:
            raise self.fails
        return self.record if self.record is not None else {
            "run_id": run_id, "repo": repository, "searched": [f"{repository}@{'a' * 40}"],
            "declarations": [], "paths": [], "computed_by": "broker",
        }


class DeclaredRouteTest(RoutesTestCase):
    """A run's declared-intent record (#7950): computed by the broker, asked for only by the run."""

    RUN_TASK = REPORT["claims"]["task"]
    DECLARED = f"{STREAM}/runs/declared-{RUN_TASK}"
    MISSING = (404, b'{"status":"not_found"}')

    def setUp(self):
        super().setUp()
        self.addCleanup(
            self._restore, "vcs", "vcs" in CredentialProxyHandler.__dict__, CredentialProxyHandler.__dict__.get("vcs")
        )
        self.search = _FakeDeclaredSearch()
        CredentialProxyHandler.vcs = self.search

    def ask(self, path=None, token=None, body=b""):
        return self.request("PUT", path or self.DECLARED, token=token or REPORT["token"], body=body)

    def expected(self, run_id=None):
        return self.search.declared_intent_record("acme/gitops", AUDIT, run_id or self.RUN_TASK)

    def test_the_run_asks_and_the_broker_searches_and_stores_once(self):
        self.store.queue = [self.MISSING]
        status, answer = self.ask()
        self.assertEqual(200, status, answer)
        record = self.expected()
        self.search.calls.pop()
        self.assertEqual(record, answer)
        self.assertEqual([("acme/gitops", AUDIT, self.RUN_TASK)], self.search.calls)
        self.assertEqual(["GET", "PUT"], [seen["method"] for seen in self.store.seen])
        put = self.store.seen[-1]
        self.assertEqual(self.DECLARED, put["path"])
        self.assertEqual(record, json.loads(put["body"]))
        self.assertEqual([], put["writer"])

    def test_a_run_that_gets_no_slot_writes_a_busy_audit_record_with_its_task_keys(self):
        busy = credential_proxy.CommandSlotUnavailable("no slot for the run", bound="profile")

        def refusing_slot(handler, klass):
            raise busy

        with mock.patch.object(CredentialProxyHandler, "_request_slot", refusing_slot), \
                self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, answer = self.ask()
        self.assertEqual(503, status, answer)
        self.assertIs(True, answer.get(credential_proxy.BUSY_BEFORE_ADMISSION_KEY), answer)
        self.assertEqual([], self.store.seen)
        self.assertEqual([], self.search.calls)
        # The one audit record of the request is on the warning line, whose text is as it was.
        (record,) = [r for r in logs.records if getattr(r, credential_proxy.AUDIT_EXTRA_KEY, None)]
        self.assertTrue(record.getMessage().startswith("audit-report declared queued too long: "), record.getMessage())
        self.assertEqual(logging.WARNING, record.levelno)
        audit = getattr(record, credential_proxy.AUDIT_EXTRA_KEY)
        self.assertEqual(
            ("tool_execution_audit", "audit-report", "put", "busy"),
            (audit["event_type"], audit["tool"], audit["subcommand"], audit["status"]),
        )
        self.assertEqual(
            {
                "task": "task-1", "jti": expected_task_keys(REPORT)["jti"], "profile": "auditor",
                "tier": "unattended", "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
            },
            task_keys_of(audit),
        )
        self.assertTrue(audit["request_id"])
        self.assertEqual(POD, audit["pod"])

    def test_a_stored_record_is_the_answer_and_nothing_is_searched(self):
        stored = json.dumps({"run_id": self.RUN_TASK, "searched": []}).encode("utf-8")
        self.store.queue = [(200, stored)]
        status, answer = self.ask()
        self.assertEqual((200, json.loads(stored)), (status, answer))
        self.assertEqual([], self.search.calls)
        self.assertEqual(["GET"], [seen["method"] for seen in self.store.seen])

    def test_a_record_that_the_redaction_cannot_process_is_a_502_with_no_content(self):
        # A stand-in for the function raises: the route answers on its own
        # account and sends nothing of the record.
        stored = json.dumps({"run_id": self.RUN_TASK, "searched": [], "note": "a note of the run"}).encode("utf-8")
        self.store.queue = [(200, stored)]
        failure = mock.patch.object(
            credential_proxy, "redact_reply_body", side_effect=RuntimeError("the stand-in does not process this body")
        )
        with failure:
            status, answer = self.ask()
        self.assertEqual((502, credential_proxy.AUDIT_REPORT_UNREADABLE_CODE), (status, answer.get("code")), answer)
        text = json.dumps(answer) + "\n".join(self.records)
        self.assertNotIn("a note of the run", text)
        self.assertNotIn("the stand-in", text)
        self.assertTrue(
            any("audit-report answer unreadable type=RuntimeError" in record for record in self.records),
            self.records,
        )
        self.assertTrue(
            any(f"status=502 outcome={credential_proxy.AUDIT_REPORT_UNREADABLE_OUTCOME}" in r for r in self.records),
            self.records,
        )

    def test_a_stored_record_that_is_not_utf8_text_is_a_502_with_no_content(self):
        # The redaction reads a stored record as UTF-8 text and decodes no
        # other encoding: the route answers on its own account and sends
        # nothing of the record. The second body holds the note as plain ASCII.
        record = {"run_id": self.RUN_TASK, "searched": [], "note": "a note of the run"}
        for name, stored in _documents_that_are_not_utf8_text(record).items():
            with self.subTest(body=name):
                self.records.clear()
                self.store.queue = [(200, stored)]
                self.assertEqual((502, _UNREADABLE_ANSWER), self.ask())
                self.assert_the_unreadable_records(record["note"])
                self.assertFalse(any("outcome=declared-existing" in line for line in self.records), self.records)
        # The same record in UTF-8 is the answer.
        self.records.clear()
        self.store.queue = [(200, json.dumps(record).encode("utf-8"))]
        self.assertEqual((200, record), self.ask())

    def test_a_body_is_refused_before_anything_is_read(self):
        for body in (BODY, b"{}", b" "):
            with self.subTest(body=body):
                self.assert_refused(self.ask(body=body), status=400, code="DECLARED_INTENT_BODY_REFUSED")
                self.assertEqual([], self.search.calls)

    def test_a_failed_search_stores_nothing(self):
        self.store.queue = [self.MISSING]
        self.search.fails = RuntimeError("https://token@example.invalid/acme/gitops")
        status, answer = self.ask()
        self.assertEqual(502, status, answer)
        self.assertEqual("DECLARED_INTENT_SEARCH_FAILED", answer.get("code"))
        self.assertNotIn("example.invalid", json.dumps(answer) + "\n".join(self.records))
        self.assertEqual(["GET"], [seen["method"] for seen in self.store.seen])

    def test_a_failed_search_logs_a_code_from_the_closed_list(self):
        # #8487: the log line names why, so a repository over the snapshot
        # ceiling reads apart from a credential or git failure.
        for code in sorted(credential_proxy.DECLARED_INTENT_FAILURE_CODES):
            with self.subTest(code=code):
                self.records.clear()
                self.store.queue = [self.MISSING]
                self.search.fails = credential_proxy.providers.WorkspaceError("refused", status=413, code=code)
                status, answer = self.ask()
                self.assertEqual((502, "DECLARED_INTENT_SEARCH_FAILED"), (status, answer.get("code")))
                self.assertTrue(
                    any(f"declared-intent search failed audit={AUDIT} type=WorkspaceError code={code}" in r
                        for r in self.records),
                    self.records,
                )

    def test_a_failed_search_never_logs_a_free_text_code(self):
        # Anything outside the list is `other`: a WorkspaceError's fields hold
        # no vocabulary of their own, and its message, or a code built from
        # one, can carry a URL with a token in it.
        secret = "https://token@example.invalid/acme/gitops"
        workspace = credential_proxy.providers.WorkspaceError
        for name, exc in (
            ("a URL as the code", workspace(secret, status=502, code=secret)),
            ("an unlisted code", workspace(secret, status=409, code="BRANCH_MOVED")),
            ("a lower-cased listed code", workspace(secret, status=413, code="snapshot_too_large")),
            ("a code that is not a string", workspace(secret, status=413, code=413)),
            ("a str subclass equal to a listed code", workspace(secret, status=413, code=_LyingCode(secret))),
            ("no code", workspace(secret, status=500)),
            ("not a WorkspaceError", RuntimeError(secret)),
        ):
            with self.subTest(name):
                self.records.clear()
                self.store.queue = [self.MISSING]
                self.search.fails = exc
                status, answer = self.ask()
                self.assertEqual((502, "DECLARED_INTENT_SEARCH_FAILED"), (status, answer.get("code")))
                line = [r for r in self.records if "declared-intent search failed" in r]
                self.assertEqual(1, len(line), self.records)
                self.assertEqual([credential_proxy.DECLARED_INTENT_OTHER_CODE], re.findall(r"\bcode=(\S+)", line[0]), line)
                self.assertNotIn("example.invalid", json.dumps(answer) + "\n".join(self.records))

    def test_each_listed_failure_code_is_raised_somewhere_in_the_broker(self):
        # A guard against a renamed or deleted code only: a listed code that
        # no broker, path or provider source spells any more is stale. Which
        # codes the declared path reaches is the list's comment's claim.
        here = Path(credential_proxy.__file__).parent
        sources = "".join(
            (here / name).read_text(encoding="utf-8")
            for name in ("vcs_broker.py", "workspace_paths.py", "declared_intent_search.py")
        ) + "".join(p.read_text(encoding="utf-8") for p in (here / "providers").glob("*.py"))
        for code in sorted(credential_proxy.DECLARED_INTENT_FAILURE_CODES):
            with self.subTest(code=code):
                self.assertIn(f'"{code}"', sources)

    def test_a_record_over_the_cap_stores_nothing(self):
        self.store.queue = [self.MISSING]
        self.search.record = {"run_id": self.RUN_TASK, "pad": "x" * credential_proxy.REPORT_DECLARED_MAX_BYTES}
        status, answer = self.ask()
        self.assertEqual((413, "DECLARED_INTENT_TOO_LARGE"), (status, answer.get("code")))
        self.assertEqual(["GET"], [seen["method"] for seen in self.store.seen])

    def test_the_cap_is_the_listeners(self):
        tree = ast.parse(LISTENER_PATH.read_text(encoding="utf-8"))
        node = next(
            n for n in tree.body if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "DECLARED_MAX_BYTES" for t in n.targets)
        )
        self.assertEqual(credential_proxy.REPORT_DECLARED_MAX_BYTES, eval(compile(ast.Expression(node.value), "cap", "eval")))

    def test_a_publish_repository_that_changed_under_the_key_is_not_searched(self):
        self.store.queue = [self.MISSING]
        with mock.patch.object(credential_proxy, "report_publish_repository", return_value="acme/terraform"):
            status, answer = self.ask()
        self.assertEqual((503, "GITOPS_REPO_UNAVAILABLE"), (status, answer.get("code")))
        self.assertEqual([], self.search.calls)
        self.assertEqual(["GET"], [seen["method"] for seen in self.store.seen])

    def test_concurrent_requests_search_once(self):
        stored = json.dumps({"run_id": self.RUN_TASK, "searched": ["first"]}).encode("utf-8")
        self.store.queue = [self.MISSING, (204, b""), (200, stored)]
        entered, release = threading.Event(), threading.Event()
        original = self.search.declared_intent_record

        def slow(*args):
            entered.set()
            release.wait(10)
            return original(*args)

        self.search.declared_intent_record = slow
        answers = []
        first = threading.Thread(target=lambda: answers.append(self.ask()))
        first.start()
        self.assertTrue(entered.wait(10))
        second = threading.Thread(target=lambda: answers.append(self.ask()))
        second.start()
        time.sleep(0.3)
        self.assertEqual(["GET"], [seen["method"] for seen in self.store.seen], "the second request did not wait")
        release.set()
        first.join(10)
        second.join(10)
        self.assertEqual(1, len(self.search.calls))
        self.assertEqual(["GET", "PUT", "GET"], [seen["method"] for seen in self.store.seen])
        self.assertEqual([200, 200], sorted(status for status, _ in answers))
        # The answer is written inside the lock, so the handler threads may
        # still be leaving it when the clients have read theirs.
        deadline = time.monotonic() + 10
        while credential_proxy._declared_record_locks and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual({}, credential_proxy._declared_record_locks)

    def test_the_searchs_log_lines_reach_the_broker_log_sanitised(self):
        import declared_intent_search

        self.addCleanup(declared_intent_search.set_log, None)
        self.store.queue = [self.MISSING]
        self.search.fails = None
        original = self.search.declared_intent_record

        def logs(*args):
            declared_intent_search.log("knowledge/a.md\nFORGED broker line")
            return original(*args)

        self.search.declared_intent_record = logs
        self.assertEqual(200, self.ask()[0])
        line = next(r for r in self.records if "declared-intent search:" in r)
        self.assertNotIn("\n", line)
        self.assertNotIn("FORGED broker line\n", "\n".join(self.records))

    def test_a_record_stored_first_by_another_request_is_the_answer(self):
        stored = json.dumps({"run_id": self.RUN_TASK, "searched": ["first"]}).encode("utf-8")
        self.store.queue = [self.MISSING, (409, b'{"error":"exists"}'), (200, stored)]
        status, answer = self.ask()
        self.assertEqual((200, json.loads(stored)), (status, answer))
        self.assertEqual(["GET", "PUT", "GET"], [seen["method"] for seen in self.store.seen])

    def test_an_install_with_no_repository_has_nothing_searched(self):
        self.set_gitops([], None)
        self.store.queue = [self.MISSING]
        path = f"{NO_FORGE_STREAM}/runs/declared-{self.RUN_TASK}"
        status, answer = self.ask(path)
        self.assertEqual((409, "DECLARED_INTENT_NO_REPOSITORY"), (status, answer.get("code")))
        self.assertEqual([], self.search.calls)

    def test_the_run_reads_its_record_back(self):
        self.assert_relayed("GET", self.DECLARED, self.request("GET", self.DECLARED, token=REPORT["token"]))

    def test_another_runs_or_streams_record_is_refused(self):
        for path, rule in (
            (f"{STREAM}/runs/declared-task-2", credential_proxy.RULE_REPORT_DECLARED_RUN),
            (f"{STREAM}/runs/declared-{self.RUN_TASK}x", credential_proxy.RULE_REPORT_DECLARED_RUN),
            (f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}/runs/declared-{self.RUN_TASK}", credential_proxy.RULE_REPORT_TRIGGER_STREAM),
            (f"/v1/audit-reports/{AUDIT}-shadow/{GITOPS_KEY}/runs/declared-{self.RUN_TASK}", credential_proxy.RULE_REPORT_TRIGGER_STREAM),
        ):
            with self.subTest(path=path):
                self.assert_refused(self.ask(path), rule)
        self.assertEqual([], self.search.calls)

    def test_another_repository_key_is_refused(self):
        for key in ("acme%2Fterraform", "no_forge%2Flocal", "Acme%2Fgitops"):
            with self.subTest(key=key):
                path = f"/v1/audit-reports/{AUDIT}/{key}/runs/declared-{self.RUN_TASK}"
                self.assert_refused(self.ask(path), credential_proxy.RULE_REPORT_REPOSITORY_KEY)

    def test_only_the_run_asks(self):
        # A task with no schedule trigger, or a profile the store does not
        # list, is not the run.
        self.set_gate("read")
        CredentialProxyHandler.report_profiles = frozenset()
        self.assert_refused(self.ask(token=VALID["token"]), credential_proxy.RULE_REPORT_PROFILE)
        CredentialProxyHandler.report_profiles = frozenset({"auditor"})
        self.assert_refused(self.ask(token=VALID["token"]), credential_proxy.RULE_REPORT_NO_TRIGGER)
        self.assertEqual([], self.search.calls)

    def test_the_shell_and_the_a2a_reader_ask_for_none(self):
        self.authenticator.principal = self.shell
        self.assert_refused(self.request("PUT", self.DECLARED, body=b""), credential_proxy.RULE_REPORT_DECLARED_ROLE)
        self.assert_relayed("GET", self.DECLARED, self.request("GET", self.DECLARED))
        self.store.seen.clear()
        self.authenticator.principal = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:platformagent-gateway", uid="gw-uid",
            role=credential_proxy.CALLER_ROLE_A2A_REPORTS,
        )
        self.assert_refused(self.request("PUT", self.DECLARED, body=b""), credential_proxy.RULE_REPORT_DECLARED_ROLE)
        self.assert_refused(self.request("GET", self.DECLARED), credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE)

    def test_a_profile_caller_with_no_credential_asks_for_none(self):
        self.assert_refused(self.request("PUT", self.DECLARED, body=b""), credential_proxy.RULE_REPORT_NO_TASK)

    def test_every_other_shape_of_the_name_is_no_route(self):
        self.authenticator.principal = self.shell
        for method, path in (
            ("DELETE", self.DECLARED),
            ("GET", f"{self.DECLARED}/latest"),
            ("PUT", f"{STREAM}/declared-{self.RUN_TASK}"),
            ("GET", f"{STREAM}/runs/declared-Task-1"),
            ("PUT", f"{STREAM}/runs/declared-"),
            ("PUT", f"{STREAM}/runs/declared-{'a' * 64}"),
            ("PUT", f"{STREAM}/runs/declared-task-1.json"),
            ("GET", f"{STREAM}/runs/declared-task%2D1"),
        ):
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), status=404)

    def test_the_rule_stands_on_its_own(self):
        cp = credential_proxy
        trigger = task_credential.TaskTrigger(name=f"schedule/{AUDIT}", origin="builtin", stream=AUDIT)
        task = types.SimpleNamespace(task="task-9", trigger=trigger)
        name = "declared-task-9"
        listed = frozenset({"auditor"})

        def rule(role=cp.CALLER_ROLE_PROFILE, profile="auditor", task=task, audit=AUDIT, key=GITOPS_KEY,
                 run=name, gitops=GITOPS_KEY, allowlist=listed):
            return cp.report_declared_permitted(role, profile, task, audit, key, run, gitops, allowlist)

        self.assertIsNone(rule())
        # An install with no forge asks under the no-forge key alone.
        self.assertIsNone(rule(key=cp.REPORT_NO_FORGE_STORE_KEY, gitops=None))
        for kwargs, want in (
            ({"role": cp.CALLER_ROLE_SHELL}, cp.RULE_REPORT_DECLARED_ROLE),
            ({"role": cp.CALLER_ROLE_A2A_REPORTS}, cp.RULE_REPORT_DECLARED_ROLE),
            ({"task": None}, cp.RULE_REPORT_NO_TASK),
            ({"allowlist": frozenset()}, cp.RULE_REPORT_PROFILE),
            ({"task": types.SimpleNamespace(task="task-9", trigger=None)}, cp.RULE_REPORT_NO_TRIGGER),
            ({"audit": OTHER_AUDIT}, cp.RULE_REPORT_TRIGGER_STREAM),
            ({"run": "declared-task-8"}, cp.RULE_REPORT_DECLARED_RUN),
            ({"run": "declared-"}, cp.RULE_REPORT_DECLARED_RUN),
            ({"task": types.SimpleNamespace(task="", trigger=trigger), "run": "declared-"}, cp.RULE_REPORT_DECLARED_RUN),
            ({"gitops": None}, cp.RULE_REPORT_REPOSITORY_KEY),
            ({"key": None}, cp.RULE_REPORT_REPOSITORY_KEY),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(want, rule(**kwargs))

    def test_the_route_kind_and_the_listeners_name(self):
        cp = credential_proxy
        self.assertEqual(cp.REPORT_ROUTE_DECLARED, cp.report_route_kind(self.DECLARED))
        self.assertNotIn(cp.REPORT_ROUTE_DECLARED, cp.REPORT_A2A_READ_ROUTES)
        tree = ast.parse(LISTENER_PATH.read_text(encoding="utf-8"))
        listener = {
            target.id: node.value.value
            for node in tree.body if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets if isinstance(target, ast.Name)
        }
        self.assertEqual(listener["DECLARED_PREFIX"], cp.REPORT_DECLARED_PREFIX)
        self.assertEqual(f"{listener['DECLARED_PREFIX']}{listener['_RUN_ID']}", cp._REPORT_DECLARED)



class RunRecordRouteTest(RoutesTestCase):
    """A run's state record (#5619): `runs/state-<run>`, written by the run's own task or as the shell's seed.

    ReportRecordRouteTest runs every test here for the report record.
    """

    PREFIX = credential_proxy.REPORT_STATE_PREFIX
    ROUTE = credential_proxy.REPORT_ROUTE_STATE

    def path(self, run: str, stream: str = STREAM) -> str:
        return f"{stream}/runs/{self.PREFIX}{run}"

    def test_the_matching_schedule_writes_and_reads_its_own_record_unstamped(self):
        own = self.path("task-1")
        self.assert_relayed("PUT", own, self.request("PUT", own, token=REPORT["token"]), BODY)
        self.assertEqual([], self.store.seen[-1]["writer"])
        self.assert_relayed("GET", own, self.request("GET", own, token=REPORT["token"]))

    def test_a_profile_task_writes_only_its_own_runs_record(self):
        self.assertEqual("task-1", REPORT["claims"]["task"])
        for other in ("task-2", "task-10", credential_proxy.REPORT_SEED_RUN):
            with self.subTest(run=other):
                self.assert_refused(
                    self.request("PUT", self.path(other), token=REPORT["token"]), credential_proxy.RULE_REPORT_RUN_RECORD
                )
        # Reading another run's record, or the seed, stays a read.
        self.store.seen.clear()
        for other in ("task-2", credential_proxy.REPORT_SEED_RUN):
            self.assert_relayed("GET", self.path(other), self.request("GET", self.path(other), token=REPORT["token"]))

    def test_the_shell_writes_only_the_seed(self):
        self.authenticator.principal = self.shell
        seeded = f"/v1/audit-reports/{credential_proxy.REPORT_SEED_STREAM}/{GITOPS_KEY}"
        seed = self.path(credential_proxy.REPORT_SEED_RUN, stream=seeded)
        self.assert_relayed("PUT", seed, self.request("PUT", seed, headers={"X-Report-Writer": "shell"}), BODY)
        self.assertEqual([], self.store.seen[-1]["writer"])
        self.store.seen.clear()
        for run in ("task-1", "seeds", "local-0a1b2c3d4e5f"):
            with self.subTest(run=run):
                self.assert_refused(self.request("PUT", self.path(run, stream=seeded)), credential_proxy.RULE_REPORT_RUN_RECORD)

    def test_the_shell_seeds_no_other_stream(self):
        # #10820: the seed reaches the retrospective's stream alone; every other
        # stream starts from its own first run.
        self.authenticator.principal = self.shell
        for audit in (AUDIT, OTHER_AUDIT, f"{credential_proxy.REPORT_SEED_STREAM}-canary"):
            with self.subTest(audit=audit):
                seed = self.path(credential_proxy.REPORT_SEED_RUN, stream=f"/v1/audit-reports/{audit}/{GITOPS_KEY}")
                self.assert_refused(self.request("PUT", seed), credential_proxy.RULE_REPORT_SEED_STREAM)
        self.assertEqual([], self.store.seen)

    def test_another_streams_record_is_refused_by_the_stream_rule(self):
        path = self.path("task-1", stream=f"/v1/audit-reports/{OTHER_AUDIT}/{GITOPS_KEY}")
        self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_TRIGGER_STREAM)

    def test_another_repository_key_is_refused_by_the_key_rule(self):
        for key in ("acme%2Fterraform", "no_forge%2Flocal", "Acme%2Fgitops"):
            with self.subTest(key=key):
                path = self.path("task-1", stream=f"/v1/audit-reports/{AUDIT}/{key}")
                self.assert_refused(self.request("PUT", path, token=REPORT["token"]), credential_proxy.RULE_REPORT_REPOSITORY_KEY)

    def test_a_task_with_no_trigger_writes_no_record(self):
        # An on-demand or scoped run has no schedule trigger, so it writes none.
        self.set_gate("read")
        self.assert_refused(self.request("PUT", self.path("task-1"), token=VALID["token"]), credential_proxy.RULE_REPORT_NO_TRIGGER)

    def test_the_a2a_report_reader_neither_reads_nor_writes_a_record(self):
        self.authenticator.principal = credential_proxy.Principal(
            workload="system:serviceaccount:kubeagents-system:platformagent-gateway", uid="gw-uid",
            role=credential_proxy.CALLER_ROLE_A2A_REPORTS,
        )
        path = self.path("task-1")
        self.assert_refused(self.request("GET", path), credential_proxy.RULE_REPORT_A2A_REPORTS_ROUTE)
        self.assert_refused(self.request("PUT", path), credential_proxy.RULE_REPORT_A2A_REPORTS_WRITE)

    def test_every_other_route_refuses_the_name(self):
        self.authenticator.principal = self.shell
        for method, path in (
            ("DELETE", self.path("seed")),
            ("PUT", f"{STREAM}/{self.PREFIX}seed"),
            ("GET", self.path("Seed")),
            ("PUT", self.path("")),
            ("PUT", self.path("a" * 64)),
            ("PUT", self.path("seed.json")),
        ):
            with self.subTest(method=method, path=path):
                self.assert_refused(self.request(method, path), status=404)

    def test_the_rule_alone(self):
        cp = credential_proxy
        task = types.SimpleNamespace(task="task-1")
        seeded = cp.REPORT_SEED_STREAM
        for args, rule in (
            ((cp.CALLER_ROLE_PROFILE, task, self.ROUTE, f"{self.PREFIX}task-1", "sa-role-watch"), None),
            ((cp.CALLER_ROLE_PROFILE, task, self.ROUTE, f"{self.PREFIX}task-2", seeded), cp.RULE_REPORT_RUN_RECORD),
            ((cp.CALLER_ROLE_PROFILE, None, self.ROUTE, f"{self.PREFIX}task-1", seeded), cp.RULE_REPORT_RUN_RECORD),
            ((cp.CALLER_ROLE_PROFILE, types.SimpleNamespace(task="seed"), self.ROUTE, f"{self.PREFIX}seed", seeded), cp.RULE_REPORT_RUN_RECORD),
            ((cp.CALLER_ROLE_SHELL, None, self.ROUTE, f"{self.PREFIX}seed", seeded), None),
            ((cp.CALLER_ROLE_SHELL, None, self.ROUTE, f"{self.PREFIX}task-1", seeded), cp.RULE_REPORT_RUN_RECORD),
            ((cp.CALLER_ROLE_A2A_REPORTS, task, self.ROUTE, f"{self.PREFIX}task-1", seeded), cp.RULE_REPORT_RUN_RECORD),
            ((cp.CALLER_ROLE_PROFILE, task, cp.REPORT_ROUTE_RUN, f"{self.PREFIX}task-1", seeded), cp.RULE_REPORT_RUN_RECORD),
        ):
            with self.subTest(args=args):
                self.assertEqual(rule, cp.report_run_record_permitted(*args))

    def test_the_shell_seeds_only_the_retrospectives_stream_named_exactly(self):
        # #10820: every stream but the retrospective's starts from its own first
        # run, so the shell's seed is refused there, compared by exact name:
        # never by prefix, case or a near spelling.
        cp = credential_proxy
        seed = f"{self.PREFIX}seed"
        self.assertIsNone(cp.report_run_record_permitted(cp.CALLER_ROLE_SHELL, None, self.ROUTE, seed, "upgrade-retrospective"))
        for audit_id in (
            "upgrade-retrospective-canary", "upgrade-retrospectiv", "upgrade-retrospective-", "Upgrade-retrospective",
            "upgrade", "stall-watch", "leeway", "sa-role-watch", "project-review", "fleet-audit", "", None,
        ):
            with self.subTest(audit_id=audit_id):
                self.assertEqual(
                    cp.RULE_REPORT_SEED_STREAM,
                    cp.report_run_record_permitted(cp.CALLER_ROLE_SHELL, None, self.ROUTE, seed, audit_id),
                )

    def test_the_seed_allowance_goes_before_hermes_cron_is_removed(self):
        # The release gate (#10820): the shell's one seed is for moving the
        # retrospective off the shell's volume while Hermes cron still runs.
        # Choosing the removal release (hermesCronRemovalSince, "" until then)
        # with the allowance still here fails, so the allowance, this test and
        # its route go first.
        source = HERMES_CRON_PATH.read_text(encoding="utf-8")
        found = re.findall(r'^var hermesCronRemovalSince = "([^"]*)"$', source, flags=re.MULTILINE)
        self.assertEqual(1, len(found), f"hermesCronRemovalSince moved out of {HERMES_CRON_PATH.name}: update this gate")
        if found[0]:
            self.fail(
                f"hermesCronRemovalSince is {found[0]!r} while credential_proxy.REPORT_SEED_STREAM "
                f"({credential_proxy.REPORT_SEED_STREAM!r}) still lets the shell seed a stream: remove the "
                "allowance (report_run_record_permitted) before Hermes cron goes"
            )

    def test_the_seeded_stream_is_the_retrospectives_audit_id(self):
        # The broker names the stream itself, since it imports no skill; the
        # two names must stay one.
        tree = ast.parse(RETROSPECTIVE_PATH.read_text(encoding="utf-8"))
        audit_ids = [
            node.value.value for node in tree.body
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets if isinstance(target, ast.Name) and target.id == "AUDIT_ID"
        ]
        self.assertEqual([credential_proxy.REPORT_SEED_STREAM], audit_ids)

    def test_the_route_kind_and_the_listeners_name(self):
        cp = credential_proxy
        self.assertEqual(self.ROUTE, cp.report_route_kind(self.path("task-1")))
        self.assertNotIn(self.ROUTE, cp.REPORT_A2A_READ_ROUTES)
        tree = ast.parse(LISTENER_PATH.read_text(encoding="utf-8"))
        listener = {
            target.id: node.value.value
            for node in tree.body if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets if isinstance(target, ast.Name)
        }
        name = {cp.REPORT_ROUTE_STATE: "STATE_PREFIX", cp.REPORT_ROUTE_REPORT: "REPORT_RECORD_PREFIX"}[self.ROUTE]
        self.assertEqual(listener[name], self.PREFIX)
        pattern = {cp.REPORT_ROUTE_STATE: cp._REPORT_STATE, cp.REPORT_ROUTE_REPORT: cp._REPORT_REPORT}[self.ROUTE]
        self.assertEqual(f"{listener[name]}{listener['_RUN_ID']}", pattern)


class ReportRecordRouteTest(RunRecordRouteTest):
    """A run's report record (#5619): `runs/report-<run>`, under the state record's rules."""

    PREFIX = credential_proxy.REPORT_REPORT_PREFIX
    ROUTE = credential_proxy.REPORT_ROUTE_REPORT


AUDIT_REPORT_READ = CASES["an audit-report-read credential: audit_report_read, no target"]
# Every route AUDIT_REPORT_READ_CREDENTIAL_ROUTES admits, one request each.
AUDIT_REPORT_READ_ROUTES = (
    ("GET", "/v1/audit-reports"),
    ("GET", f"{STREAM}/latest"),
    ("GET", f"{STREAM}/runs"),
    ("GET", f"{STREAM}/runs/{RUN}"),
    ("GET", f"{STREAM}/runs/state-task-2"),
    ("GET", f"{STREAM}/runs/report-task-2"),
)
# Every other route of the store that a report credential reaches
# (REPORT_CREDENTIAL_ROUTES): each write, and the two records that a run
# reads back about itself.
AUDIT_REPORT_READ_REFUSED_STORE_ROUTES = (
    ("GET", f"{STREAM}/runs/started-task-1"),
    ("GET", f"{STREAM}/runs/declared-task-1"),
    ("PUT", f"{STREAM}/runs/{RUN}"),
    ("PUT", f"{STREAM}/runs/started-task-1"),
    ("PUT", f"{STREAM}/runs/declared-task-1"),
    ("PUT", f"{STREAM}/runs/state-task-1"),
    ("PUT", f"{STREAM}/runs/report-task-1"),
    ("PUT", f"{STREAM}/latest"),
    ("DELETE", f"{STREAM}/latest"),
)


class AuditReportReadCredentialTest(RoutesTestCase):
    """An audit-report-read credential: the read routes of the store alone, for a profile on the reader list.

    The credential is the golden fixture, verified by the real ProfileTaskGate.
    Its profile is `auditor`, which is on the reader list of this test case.
    """

    def setUp(self):
        super().setUp()
        self.set_gate("read")

    def test_it_reads_each_listed_route_of_each_stream(self):
        other_stream = f"/v1/audit-reports/{OTHER_AUDIT}/other%2Frepo"
        for method, path in AUDIT_REPORT_READ_ROUTES + (("GET", f"{other_stream}/latest"), ("GET", f"{other_stream}/runs/report-task-9")):
            with self.subTest(path=path):
                self.assert_relayed(method, path, self.request(method, path, token=AUDIT_REPORT_READ["token"]))

    def test_the_six_requests_are_the_whole_list(self):
        # One request for each entry of the list, and each entry is a GET: a
        # route added to the list fails here until this test names it.
        self.assertEqual(len(AUDIT_REPORT_READ_ROUTES), len(credential_proxy.AUDIT_REPORT_READ_CREDENTIAL_ROUTES))
        for method, pattern in credential_proxy.AUDIT_REPORT_READ_CREDENTIAL_ROUTES:
            with self.subTest(pattern=pattern.pattern):
                self.assertEqual("GET", method)
                self.assertEqual(1, sum(1 for _, path in AUDIT_REPORT_READ_ROUTES if pattern.fullmatch(path)))
                # And it is a route of the report credential's list too.
                self.assertIn((method, pattern.pattern), [(m, p.pattern) for m, p in credential_proxy.REPORT_CREDENTIAL_ROUTES])

    def test_it_writes_nothing_and_reads_no_record_that_a_run_keeps_for_itself(self):
        for method, path in AUDIT_REPORT_READ_REFUSED_STORE_ROUTES:
            with self.subTest(method=method, path=path):
                self.assertTrue(credential_proxy.report_credential_permits(method, path), "the control: a store route")
                self.assertFalse(credential_proxy.audit_report_read_credential_permits(method, path))
                self.assert_refused(
                    self.request(method, path, token=AUDIT_REPORT_READ["token"]),
                    credential_proxy.RULE_AUDIT_REPORT_READ_CREDENTIAL_ROUTE,
                )

    def test_a_path_that_is_no_listed_route_whole_is_refused(self):
        for method, path in (
            ("GET", "/v1/audit-reports/"),
            ("GET", "/v1/audit-reports?x=1"),
            ("GET", f"{STREAM}/latest/"),
            ("GET", f"{STREAM}/latest?x=1"),
            ("GET", f"{STREAM}/runs/{RUN}/more"),
            ("GET", f"{STREAM}"),
            ("GET", f"/v1/audit-reports/{AUDIT}/..%2Fgitops/latest"),
            ("POST", "/v1/audit-reports"),
            ("POST", f"{STREAM}/latest"),
            ("HEAD", f"{STREAM}/latest"),
        ):
            with self.subTest(method=method, path=path):
                self.assertFalse(credential_proxy.audit_report_read_credential_permits(method, path))
        for method, path in (("GET", "/v1/audit-reports/"), ("GET", f"{STREAM}/latest?x=1"), ("POST", f"{STREAM}/latest")):
            with self.subTest(method=method, path=path, over="http"):
                self.assert_refused(
                    self.request(method, path, token=AUDIT_REPORT_READ["token"], body=b"{}" if method == "POST" else None),
                    credential_proxy.RULE_AUDIT_REPORT_READ_CREDENTIAL_ROUTE,
                )

    def test_a_profile_that_is_not_on_the_reader_list_reads_nothing(self):
        # The credential has no trigger, so the own-stream rule gives it no
        # stream either.
        for reader_list in (frozenset({"fleet-audit", "platform"}), frozenset()):
            CredentialProxyHandler.report_profiles = reader_list
            for method, path in AUDIT_REPORT_READ_ROUTES:
                with self.subTest(reader_list=sorted(reader_list), path=path):
                    self.assert_refused(
                        self.request(method, path, token=AUDIT_REPORT_READ["token"]), credential_proxy.RULE_REPORT_PROFILE
                    )

    def test_it_is_bound_to_its_pod_its_profile_and_its_tier(self):
        self.set_gate("unattended")
        self.assert_refused(
            self.request("GET", f"{STREAM}/latest", token=AUDIT_REPORT_READ["token"]), credential_proxy.RULE_TASK_CREDENTIAL
        )
        self.set_gate("read")
        self.authenticator.principal = dataclasses.replace(self.profile, pod="auditor-read-zzzzz")
        self.assert_refused(
            self.request("GET", f"{STREAM}/latest", token=AUDIT_REPORT_READ["token"]), credential_proxy.RULE_TASK_CREDENTIAL
        )

    def test_each_refused_shape_of_the_claim_is_refused_whole(self):
        # A wrong form of the credential is no credential: the request is
        # refused before a route runs, on a read route too.
        for name in (
            "an audit-report-read credential with a write permit",
            "an audit-report-read credential with a trigger",
            "an audit-report-read credential with a scheduled run",
            "an audit-report-read credential with a child script",
            "an audit-report-read credential with interactive",
            "an audit-report-read credential with a target",
            "an audit-report-read credential at a custom tier",
            "audit_report_read false",
        ):
            with self.subTest(case=name):
                self.assert_refused(
                    self.request("GET", f"{STREAM}/latest", token=CASES[name]["token"]), credential_proxy.RULE_TASK_CREDENTIAL
                )

    def test_the_other_credentials_read_and_write_as_before(self):
        # The old paths: a report credential, a claims-only one and no
        # credential get the answers that they got before the new shape.
        self.set_gate("unattended")
        for method, path in READS:
            self.assert_relayed(method, path, self.request(method, path, token=REPORT["token"]))
        for method, path in WRITES:
            self.assert_relayed(method, path, self.request(method, path, token=REPORT["token"]), BODY)
        self.store.seen.clear()
        self.set_gate("read")
        for token in (CLAIMS_ONLY["token"], None):
            with self.subTest(credential="claims-only" if token else "none"):
                self.assert_refused(
                    self.request("GET", f"{STREAM}/latest", token=token), credential_proxy.RULE_REPORT_NO_TASK
                )

    def test_the_token_is_never_logged(self):
        self.request("GET", f"{STREAM}/latest", token=AUDIT_REPORT_READ["token"])
        self.request("PUT", f"{STREAM}/latest", token=AUDIT_REPORT_READ["token"])
        self.assertNotIn(AUDIT_REPORT_READ["token"], "\n".join(self.records))


if __name__ == "__main__":
    unittest.main()
