#!/usr/bin/env python3
"""Tests for the task credential on the Cloud API relay (`credential_proxy_client.ApiSession`).

A profile worker's task credential goes in `X-Kube-Agents-Task-Credential` on
each relay request: the GET, the POST, and the send that follows when the exec
tier cannot be reached. `task_credential_headers` decides the header, as for
the exec call and the version-control call.

Run:  python3 agents/platform/scripts/test_credential_proxy_client_relay_task_credential.py
"""

import http
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import credential_proxy_client

# The hand-signed task credentials that the broker's verifier and the Go
# minter share. The client reads their claims and verifies nothing.
_FIXTURES = Path(__file__).resolve().parents[3] / "a2a" / "taskcred" / "testdata" / "credential_proxy_fixtures.json"
_CLUSTER_TARGET_CASE = "valid"
_PROJECT_TARGET_CASE = "a project target"
_REPORT_CASE = "a report credential: unattended, a builtin schedule trigger, no target"
_REPO_READ_CASE = "a repository-read credential: repo_read, no target"
_CLAIMS_ONLY_CASE = "a claims-only credential: a requester, interactive, no target"

_HEADER = credential_proxy_client.TASK_CREDENTIAL_HEADER


def fixture_token(name: str) -> str:
    cases = json.loads(_FIXTURES.read_text(encoding="utf-8"))["cases"]
    return next(case["token"] for case in cases if case["name"] == name)


class RecordingHttp:
    """A `requests.Session` stand-in that keeps each request it is asked to send."""

    def __init__(self, unreachable_hosts=()):
        self.sent = []
        self.unreachable_hosts = set(unreachable_hosts)

    def _send(self, method, url, headers, **rest):
        self.sent.append({"method": method, "url": url, "headers": dict(headers or {}), **rest})
        if urllib.parse.urlsplit(url).netloc in self.unreachable_hosts:
            raise ConnectionError(f"cannot connect to {url}")
        return "upstream-response"

    def get(self, url, *, params=None, headers=None, timeout=None):
        return self._send("GET", url, headers, params=params)

    def post(self, url, *, json=None, headers=None, timeout=None):
        return self._send("POST", url, headers, json=json)


class RelayTaskCredentialTestCase(unittest.TestCase):
    EXEC = "http://exec-tier:8765"
    STATEFUL = "http://stateful:8765"
    URL = "https://container.googleapis.com/v1/projects/proj-a/locations/us-central1/clusters/cluster-a"
    POST_URL = "https://logging.googleapis.com/v2/entries:list"
    POST_BODY = {"resourceNames": ["projects/proj-a"], "pageSize": 1}

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        (self.directory / "caller-token").write_text("caller-token\n", encoding="utf-8")
        self.task_file = self.directory / "task-token"
        patcher = patch.dict(os.environ, {
            "CREDENTIAL_PROXY_URL": self.STATEFUL,
            "CREDENTIAL_PROXY_EXEC_URL": "",
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.directory / "caller-token"),
            credential_proxy_client.TASK_TOKEN_FILE_ENV: str(self.task_file),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        # A test of this file that starts a command through `subprocess.Popen`
        # fails here and starts nothing on the machine.
        guard = patch("subprocess.Popen", side_effect=AssertionError("a relay test started a command"))
        guard.start()
        self.addCleanup(guard.stop)

    def session(self, http_):
        return credential_proxy_client.ApiSession(http=http_)


class TestTheRelaySendsATaskCredentialThatNamesATarget(RelayTaskCredentialTestCase):
    def test_the_get_has_the_header(self):
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        http_ = RecordingHttp()
        self.assertEqual("upstream-response", self.session(http_).get(self.URL))
        (request,) = http_.sent
        self.assertEqual("GET", request["method"])
        self.assertEqual(token, request["headers"][_HEADER])

    def test_the_post_has_the_header(self):
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        http_ = RecordingHttp()
        self.assertEqual("upstream-response", self.session(http_).post(self.POST_URL, json=self.POST_BODY))
        (request,) = http_.sent
        self.assertEqual("POST", request["method"])
        self.assertEqual(token, request["headers"][_HEADER])

    def test_the_second_send_has_the_header(self):
        """The exec tier cannot be reached: the request goes again, to the stateful broker."""
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        for method in ("get", "post"):
            with self.subTest(method=method):
                http_ = RecordingHttp(unreachable_hosts={"exec-tier:8765"})
                notice = io.StringIO()
                with patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": self.EXEC}), patch("sys.stderr", new=notice):
                    session = self.session(http_)
                    if method == "get":
                        session.get(self.URL)
                    else:
                        session.post(self.POST_URL, json=self.POST_BODY)
                first, second = http_.sent
                self.assertTrue(first["url"].startswith(self.EXEC), first["url"])
                self.assertTrue(second["url"].startswith(self.STATEFUL), second["url"])
                self.assertEqual(token, first["headers"][_HEADER])
                self.assertEqual(token, second["headers"][_HEADER])
                # What the client writes to stderr for the move has no credential text.
                self.assertNotIn(token, notice.getvalue())
                self.assertNotIn("caller-token", notice.getvalue())

    def test_the_value_is_the_file_content_with_no_white_space_around_it(self):
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(f"  \n{token}\t\n\n", encoding="utf-8")
        http_ = RecordingHttp()
        self.session(http_).get(self.URL)
        self.session(http_).post(self.POST_URL, json=self.POST_BODY)
        self.assertEqual([token, token], [request["headers"][_HEADER] for request in http_.sent])

    def test_a_credential_that_names_a_project_alone_has_a_target_and_is_sent(self):
        token = fixture_token(_PROJECT_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        http_ = RecordingHttp()
        self.session(http_).get(self.URL)
        self.assertEqual(token, http_.sent[0]["headers"][_HEADER])

    def test_the_caller_token_stays_and_the_credential_is_in_no_other_part_of_the_request(self):
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        http_ = RecordingHttp()
        self.session(http_).get(self.URL, params={"fields": "name"})
        self.session(http_).post(self.POST_URL, json=self.POST_BODY)
        self.assertEqual(["GET", "POST"], [request["method"] for request in http_.sent])
        for request in http_.sent:
            with self.subTest(method=request["method"]):
                self.assertEqual("Bearer caller-token", request["headers"]["Authorization"])
                self.assertEqual({"Authorization", _HEADER}, set(request["headers"]))
                self.assertNotIn(token, request["url"])
                self.assertNotIn(token, json.dumps({"params": request.get("params"), "json": request.get("json")}))

    def test_a_header_of_the_caller_of_get_once_stays_beside_the_credential(self):
        """The get-credentials check calls `_get_once` with a header of its own."""
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        http_ = RecordingHttp()
        check = {credential_proxy_client.GET_CREDENTIALS_CHECK_HEADER: "1"}
        self.session(http_)._get_once(self.URL, headers=check)
        (request,) = http_.sent
        self.assertEqual("1", request["headers"][credential_proxy_client.GET_CREDENTIALS_CHECK_HEADER])
        self.assertEqual(token, request["headers"][_HEADER])

    def test_a_header_of_the_caller_of_get_once_replaces_no_credential(self):
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        http_ = RecordingHttp()
        own = {_HEADER: "another-credential", "Authorization": "Bearer another-token", "X-Own": "1"}
        self.session(http_)._get_once(self.URL, headers=own)
        (request,) = http_.sent
        self.assertEqual(
            {_HEADER: token, "Authorization": "Bearer caller-token", "X-Own": "1"},
            request["headers"],
        )

    def test_the_file_is_read_for_each_call(self):
        first_token = fixture_token(_CLUSTER_TARGET_CASE)
        second_token = fixture_token(_PROJECT_TARGET_CASE)
        self.assertNotEqual(first_token, second_token)
        http_ = RecordingHttp()
        session = self.session(http_)
        self.task_file.write_text(first_token, encoding="utf-8")
        session.get(self.URL)
        self.task_file.write_text(second_token, encoding="utf-8")
        session.get(self.URL)
        session.post(self.POST_URL, json=self.POST_BODY)
        self.task_file.unlink()
        session.get(self.URL)
        self.assertEqual(
            [first_token, second_token, second_token, None],
            [request["headers"].get(_HEADER) for request in http_.sent],
        )

    def test_the_second_send_reads_the_file_again(self):
        first_token = fixture_token(_CLUSTER_TARGET_CASE)
        second_token = fixture_token(_PROJECT_TARGET_CASE)
        self.task_file.write_text(first_token, encoding="utf-8")
        task_file = self.task_file

        class ChangesTheFileThenFails(RecordingHttp):
            def get(self, url, *, params=None, headers=None, timeout=None):
                if not self.sent:
                    task_file.write_text(second_token, encoding="utf-8")
                return super().get(url, params=params, headers=headers, timeout=timeout)

        http_ = ChangesTheFileThenFails(unreachable_hosts={"exec-tier:8765"})
        with patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": self.EXEC}), patch("sys.stderr", new=io.StringIO()):
            self.session(http_).get(self.URL)
        self.assertEqual([first_token, second_token], [request["headers"][_HEADER] for request in http_.sent])

    def test_the_second_send_has_no_header_when_the_file_is_empty_by_then(self):
        token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        task_file = self.task_file

        class EmptiesTheFileThenFails(RecordingHttp):
            def get(self, url, *, params=None, headers=None, timeout=None):
                if not self.sent:
                    task_file.write_text("", encoding="utf-8")
                return super().get(url, params=params, headers=headers, timeout=timeout)

        http_ = EmptiesTheFileThenFails(unreachable_hosts={"exec-tier:8765"})
        with patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": self.EXEC}), patch("sys.stderr", new=io.StringIO()):
            self.session(http_).get(self.URL)
        first, second = http_.sent
        self.assertEqual(token, first["headers"][_HEADER])
        self.assertNotIn(_HEADER, second["headers"])
        self.assertEqual("Bearer caller-token", second["headers"]["Authorization"])


class TestTheRelaySendsNoHeaderWithoutATaskCredential(RelayTaskCredentialTestCase):
    def assert_no_header_on_each_request(self):
        http_ = RecordingHttp()
        session = self.session(http_)
        self.assertEqual("upstream-response", session.get(self.URL))
        self.assertEqual("upstream-response", session.post(self.POST_URL, json=self.POST_BODY))
        self.assertEqual(2, len(http_.sent))
        for request in http_.sent:
            with self.subTest(method=request["method"]):
                self.assertNotIn(_HEADER, request["headers"])
                self.assertEqual("Bearer caller-token", request["headers"]["Authorization"])

    def test_the_variable_is_not_set(self):
        with patch.dict(os.environ):
            del os.environ[credential_proxy_client.TASK_TOKEN_FILE_ENV]
            self.assert_no_header_on_each_request()

    def test_the_variable_is_empty_or_white_space(self):
        for value in ("", "  "):
            with self.subTest(value=value), patch.dict(os.environ, {credential_proxy_client.TASK_TOKEN_FILE_ENV: value}):
                self.assert_no_header_on_each_request()

    def test_the_file_is_absent(self):
        self.assertFalse(self.task_file.exists())
        self.assert_no_header_on_each_request()

    def test_the_file_is_empty(self):
        for content in ("", "\n", "  \t\n"):
            with self.subTest(content=content):
                self.task_file.write_text(content, encoding="utf-8")
                self.assert_no_header_on_each_request()


class TestTheRelaySendsNoCredentialThatNamesNoTarget(RelayTaskCredentialTestCase):
    def test_a_report_a_repository_read_and_a_claims_only_credential_are_not_sent(self):
        for case in (_REPORT_CASE, _REPO_READ_CASE, _CLAIMS_ONLY_CASE):
            with self.subTest(case=case):
                token = fixture_token(case)
                self.assertIsNotNone(credential_proxy_client._targetless_nats(token), "the fixture names no target")
                self.task_file.write_text(token, encoding="utf-8")
                http_ = RecordingHttp(unreachable_hosts={"exec-tier:8765"})
                with patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": self.EXEC}), patch("sys.stderr", new=io.StringIO()):
                    session = self.session(http_)
                    session.get(self.URL)
                    session.post(self.POST_URL, json=self.POST_BODY)
                # The first GET goes to the exec tier and again to the stateful broker.
                self.assertEqual(["GET", "GET", "POST"], [request["method"] for request in http_.sent])
                for request in http_.sent:
                    self.assertNotIn(_HEADER, request["headers"])
                    self.assertNotIn(token, json.dumps(request))

    def test_the_relay_path_is_the_path_the_header_is_decided_for(self):
        """The header is decided for the relay path of the request, without its query."""
        token = fixture_token(_REPO_READ_CASE)
        self.task_file.write_text(token, encoding="utf-8")
        seen = []
        real = credential_proxy_client.task_credential_headers

        def recording(path):
            seen.append(path)
            return real(path)

        http_ = RecordingHttp()
        with patch.object(credential_proxy_client, "task_credential_headers", recording):
            self.session(http_).get(self.URL + "?fields=name")
        self.assertEqual(
            [credential_proxy_client.API_RELAY_PREFIX + "container.googleapis.com"
             + "/v1/projects/proj-a/locations/us-central1/clusters/cluster-a"],
            seen,
        )
        self.assertNotIn(_HEADER, http_.sent[0]["headers"])


class TestAFaultOfTheTaskCredentialFileStopsTheCall(RelayTaskCredentialTestCase):
    def assert_no_request_leaves(self, message, absent=None):
        """`absent`: a text that the message of the error does not have."""
        for method in ("get", "post"):
            for exec_url in ("", self.EXEC):
                with self.subTest(method=method, exec_url=exec_url):
                    http_ = RecordingHttp()
                    with patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": exec_url}):
                        session = self.session(http_)
                        with self.assertRaises(credential_proxy_client.TokenUnavailable) as raised:
                            if method == "get":
                                session.get(self.URL)
                            else:
                                session.post(self.POST_URL, json=self.POST_BODY)
                    self.assertIn(message, str(raised.exception))
                    if absent is not None:
                        self.assertNotIn(absent, str(raised.exception))
                    self.assertEqual([], http_.sent)

    def test_the_client_cannot_read_the_file(self):
        # A folder at the path: the read fails with an error that is not "no such file".
        self.task_file.mkdir()
        self.assert_no_request_leaves(str(self.task_file))

    def test_the_file_is_not_text(self):
        self.task_file.write_bytes(b"\xff\xfe\x00not utf-8")
        self.assert_no_request_leaves(str(self.task_file))

    def test_the_text_has_a_character_outside_the_permitted_set(self):
        token = fixture_token(_CLUSTER_TARGET_CASE)
        for text in (token + " x", token + "\nx", token[:10] + "/" + token[10:], token + "=", "Bearer " + token, "é"):
            with self.subTest(text=text[-12:]):
                self.task_file.write_text(text, encoding="utf-8")
                # The message names the file and has no part of its text.
                self.assert_no_request_leaves("does not hold a task credential", absent=token[:10])

    def test_the_text_has_more_than_the_permitted_number_of_characters(self):
        limit = 8192
        self.task_file.write_text("a" * (limit + 1), encoding="utf-8")
        self.assert_no_request_leaves("does not hold a task credential")
        # At the limit the text is a credential for the client; the broker verifies it.
        self.task_file.write_text("a" * limit, encoding="utf-8")
        http_ = RecordingHttp()
        self.session(http_).get(self.URL)
        self.assertEqual("a" * limit, http_.sent[0]["headers"][_HEADER])

    def test_a_fault_of_the_caller_token_stops_the_call(self):
        self.task_file.write_text(fixture_token(_CLUSTER_TARGET_CASE), encoding="utf-8")
        (self.directory / "caller-token").write_text("\n", encoding="utf-8")
        http_ = RecordingHttp()
        with self.assertRaises(credential_proxy_client.TokenUnavailable):
            self.session(http_).get(self.URL)
        self.assertEqual([], http_.sent)


class TestTheSessionThatApiSessionBuilds(RelayTaskCredentialTestCase):
    """With stand-ins for the `requests` module and for a session, so the tests also run where `requests` is absent."""

    def test_it_follows_no_redirect_and_takes_no_proxy_from_the_environment(self):
        built = []

        def make_session():
            built.append(types.SimpleNamespace(trust_env=True, max_redirects=30))
            return built[-1]

        with patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=make_session)}):
            session = credential_proxy_client.ApiSession(self.STATEFUL)
        (http_,) = built
        self.assertIs(http_, session._http)
        self.assertEqual(0, http_.max_redirects)
        self.assertFalse(http_.trust_env)

    def test_a_session_that_the_caller_passes_follows_no_redirect(self):
        passed = types.SimpleNamespace(trust_env=True, max_redirects=30)
        session = credential_proxy_client.ApiSession(self.STATEFUL, http=passed)
        self.assertIs(passed, session._http)
        self.assertEqual(0, passed.max_redirects)
        # The other settings of that session stay as the caller made them.
        self.assertTrue(passed.trust_env)


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    """Keeps each request; answers with the server's redirect, or with an empty JSON object."""

    def log_message(self, *args):  # noqa: ARG002 - no access log in the test output
        return

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.server.seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers.items())})
        if self.server.location:
            self.send_response(self.server.redirect_status)
            self.send_header("Location", self.server.location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"{}"
        self.send_response(http.HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer


class TestTheSessionOfTheRelayFollowsNoRedirect(RelayTaskCredentialTestCase):
    """With the `requests` session that `ApiSession` builds when it gets no `http`."""

    def setUp(self):
        super().setUp()
        try:
            import requests
        except ImportError:
            self.skipTest("requests is not installed here; the sandbox image has it")
        self.requests = requests
        self.token = fixture_token(_CLUSTER_TARGET_CASE)
        self.task_file.write_text(self.token, encoding="utf-8")

    def start_server(self, location="", redirect_status=http.HTTPStatus.FOUND):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        server.seen = []
        server.location = location
        server.redirect_status = redirect_status
        # A short poll, so the shutdown of each test's servers costs no half second.
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    @staticmethod
    def address(server) -> str:
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_the_session_sends_the_header_to_the_broker(self):
        broker = self.start_server()
        session = credential_proxy_client.ApiSession(self.address(broker))
        self.assertEqual(http.HTTPStatus.OK, session.get(self.URL).status_code)
        self.assertEqual(http.HTTPStatus.OK, session.post(self.POST_URL, json=self.POST_BODY).status_code)
        self.assertEqual(["GET", "POST"], [request["method"] for request in broker.seen])
        for request in broker.seen:
            self.assertEqual(self.token, request["headers"][_HEADER])
            self.assertTrue(request["path"].startswith(credential_proxy_client.API_RELAY_PREFIX), request["path"])

    def test_the_address_that_a_redirect_names_gets_no_request(self):
        for status in (http.HTTPStatus.MOVED_PERMANENTLY, http.HTTPStatus.FOUND, http.HTTPStatus.SEE_OTHER,
                       http.HTTPStatus.TEMPORARY_REDIRECT, http.HTTPStatus.PERMANENT_REDIRECT):
            for method in ("get", "post"):
                with self.subTest(status=int(status), method=method):
                    elsewhere = self.start_server()
                    broker = self.start_server(location=self.address(elsewhere) + "/elsewhere", redirect_status=status)
                    session = credential_proxy_client.ApiSession(self.address(broker))
                    with self.assertRaises(self.requests.exceptions.TooManyRedirects) as raised:
                        if method == "get":
                            session.get(self.URL)
                        else:
                            session.post(self.POST_URL, json=self.POST_BODY)
                    self.assertEqual(1, len(broker.seen))
                    self.assertEqual([], elsewhere.seen)
                    self.assertNotIn(self.token, str(raised.exception))

    def test_a_session_that_the_caller_passes_sends_no_request_to_that_address(self):
        elsewhere = self.start_server()
        broker = self.start_server(location=self.address(elsewhere) + "/elsewhere")
        passed = self.requests.Session()
        passed.trust_env = False
        session = credential_proxy_client.ApiSession(self.address(broker), http=passed)
        with self.assertRaises(self.requests.exceptions.TooManyRedirects):
            session.get(self.URL)
        self.assertEqual(1, len(broker.seen))
        self.assertEqual([], elsewhere.seen)

    def test_a_redirect_to_the_same_address_gets_no_second_request(self):
        for method in ("get", "post"):
            with self.subTest(method=method):
                broker = self.start_server(location="/v1/elsewhere", redirect_status=http.HTTPStatus.TEMPORARY_REDIRECT)
                session = credential_proxy_client.ApiSession(self.address(broker))
                with self.assertRaises(self.requests.exceptions.TooManyRedirects):
                    if method == "get":
                        session.get(self.URL)
                    else:
                        session.post(self.POST_URL, json=self.POST_BODY)
                self.assertEqual(1, len(broker.seen))

    def test_a_redirect_from_the_exec_tier_does_not_move_the_session_to_the_stateful_broker(self):
        """A redirect is an answer, not a failed connection: the request does not go again."""
        stateful = self.start_server()
        elsewhere = self.start_server()
        exec_tier = self.start_server(location=self.address(elsewhere) + "/elsewhere")
        with patch.dict(os.environ, {
            "CREDENTIAL_PROXY_URL": self.address(stateful),
            "CREDENTIAL_PROXY_EXEC_URL": self.address(exec_tier),
        }):
            session = credential_proxy_client.ApiSession()
            with self.assertRaises(self.requests.exceptions.TooManyRedirects):
                session.get(self.URL)
        self.assertEqual(1, len(exec_tier.seen))
        self.assertEqual([], elsewhere.seen)
        self.assertEqual([], stateful.seen)


if __name__ == "__main__":
    unittest.main()
