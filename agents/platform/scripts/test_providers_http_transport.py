#!/usr/bin/env python3
"""The in-process transport a forge with a REST API is reached through.

    python3 -m pytest -q agents/platform/scripts/test_providers_http_transport.py

No network: every test hands the transport an opener that records the request
and answers from a fixture, which is also how the broker's tests reach it. What
is pinned is what the transport owns and no forge may -- the URL it composes,
the bounds it enforces, how a refusal becomes a caller-facing answer, and that
the credential never follows a redirect.
"""

from __future__ import annotations

import http.client
import io
import json
import ssl
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import forge_budget
import providers
import vcs_broker
from providers.transport import _ERROR_BODY_BYTES, HttpTransport, _RefuseRedirect
from workspace_paths import WorkspaceError

BASE = "https://forge.example.test/api/v4"
# The `max_bytes` of the answer that `nested_past_the_parser` builds; the search
# tries no document larger than this.
DEEP_ANSWER_MAX_BYTES = 1 << 20
# Why a test skips when the search of `nested_past_the_parser` finds no document.
NO_DOCUMENT_REFUSED = "the JSON parser of this Python parses %d levels, the deepest that this test tries"


def nested_past_the_parser(levels, most):
    """A JSON array nested `levels` deep or deeper that `json.loads` refuses for its
    depth on this run, or None when one of `most` levels still parses.

    The parser's depth limit is the interpreter's: about 10,000 levels on Python
    3.12 and 3.13, and on 3.14 as many as the stack holds (more than 100,000
    with a 16 MB stack). So no fixed depth is past it on every run.
    """
    depth = levels
    while True:
        text = "[" * depth + "]" * depth
        try:
            json.loads(text)
        except RecursionError:
            return text
        if depth >= most:
            return None
        depth = min(2 * depth, most)


class _Response(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200, headers: dict | None = None) -> None:
        super().__init__(body)
        self.status = status
        self.headers = http.client.HTTPMessage()
        for name, value in (headers or {}).items():
            self.headers[name] = value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class Opener:
    """Records each request and answers with the next fixture."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float] = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, _Response):
            return answer
        return _Response(json.dumps(answer).encode())


def refusal(status: int, body: object) -> urllib.error.HTTPError:
    text = body if isinstance(body, str) else json.dumps(body)
    return urllib.error.HTTPError(
        f"{BASE}/x", status, "refused", {}, io.BytesIO(text.encode())
    )


def transport(opener, headers=None, **kwargs) -> HttpTransport:
    kwargs.setdefault("timeout", 7.0)
    kwargs.setdefault("max_bytes", 1 << 16)
    return HttpTransport(BASE, headers or (lambda: {"PRIVATE-TOKEN": "t"}), opener=opener, **kwargs)


class RequestTest(unittest.TestCase):
    def test_a_get_is_composed_from_the_base_the_path_and_the_params(self):
        opener = Opener([{"iid": 1}])
        answer = transport(opener).api(
            "GET", "projects/acme%2Finfra/merge_requests", params={"state": "opened", "page": None}
        )
        self.assertEqual([{"iid": 1}], answer)
        request = opener.requests[0]
        self.assertEqual("GET", request.get_method())
        self.assertEqual(f"{BASE}/projects/acme%2Finfra/merge_requests?state=opened", request.full_url)
        self.assertEqual("application/json", request.get_header("Accept"))
        self.assertEqual([7.0], opener.timeouts)

    def test_the_configured_timeout_reaches_the_opener_exactly_on_a_large_clock(self):
        # CI: at some monotonic clock readings
        # `(now + 7.0) - now` is not 7.0 (CI saw 6.999999999999986).
        opener = Opener([{}])
        with mock.patch("providers.transport.time.monotonic", return_value=123.456):
            transport(opener).api("GET", "projects")
        self.assertEqual([7.0], opener.timeouts)

    def test_the_credential_headers_are_read_per_call(self):
        # A rotated token file is the next call's token, with no restart.
        tokens = iter(["old", "new"])
        opener = Opener({}, {})
        sender = transport(opener, headers=lambda: {"PRIVATE-TOKEN": next(tokens)})
        sender.api("GET", "user")
        sender.api("GET", "user")
        self.assertEqual(
            ["old", "new"], [r.get_header("Private-token") for r in opener.requests]
        )

    def test_a_body_is_sent_as_json(self):
        opener = Opener({"iid": 3})
        transport(opener).api("POST", "projects/1/issues", body={"title": "t"})
        request = opener.requests[0]
        self.assertEqual("POST", request.get_method())
        self.assertEqual({"title": "t"}, json.loads(request.data))
        self.assertEqual("application/json", request.get_header("Content-type"))

    def test_a_raw_answer_is_returned_as_text_under_the_media_type_asked(self):
        opener = Opener(_Response(b"diff --git a/x b/x\n"))
        text = transport(opener).api("GET", "projects/1/merge_requests/2/raw_diffs", raw="text/plain")
        self.assertEqual("diff --git a/x b/x\n", text)
        self.assertEqual("text/plain", opener.requests[0].get_header("Accept"))

    def test_headers_come_back_beside_the_answer_only_when_asked(self):
        # A forge that counts in a header (GitLab's `X-Total`, Gitea's
        # `X-Total-Count`) reads it here, by its lower-case name.
        answer = _Response(b'[{"iid": 1}]', headers={"X-Total": "41", "Content-Type": "application/json"})
        payload, headers = transport(Opener(answer)).api("GET", "projects/1/merge_requests", with_headers=True)
        self.assertEqual([{"iid": 1}], payload)
        self.assertEqual("41", headers["x-total"])
        self.assertEqual("application/json", headers["content-type"])
        plain = _Response(b"[]", headers={"X-Total": "0"})
        self.assertEqual([], transport(Opener(plain)).api("GET", "projects/1/merge_requests"))

    def test_the_cli_transport_refuses_to_answer_headers(self):
        runner = mock.Mock()
        with self.assertRaises(providers.ForgeUnsupported) as caught:
            providers.CliTransport(runner, "gh").api("GET", "search/issues", with_headers=True)
        self.assertIn("with-headers", str(caught.exception))
        runner.assert_not_called()

    def test_a_path_that_names_a_host_or_climbs_out_is_not_sent(self):
        # The credential header goes wherever the URL does.
        for path in ("https://elsewhere.test/api", "projects/../../admin", "../user"):
            with self.subTest(path=path):
                opener = Opener()
                with self.assertRaises(WorkspaceError) as caught:
                    transport(opener).api("GET", path)
                self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])
                self.assertEqual([], opener.requests)

    def test_only_https_is_accepted(self):
        with self.assertRaises(ValueError):
            HttpTransport("http://forge.example.test/api/v4", dict, timeout=1, max_bytes=1)


class BoundsTest(unittest.TestCase):
    def test_an_answer_over_the_ceiling_is_refused_not_truncated(self):
        opener = Opener(_Response(b"x" * 65))
        with self.assertRaises(WorkspaceError) as caught:
            transport(opener, max_bytes=64).api("GET", "projects")
        self.assertEqual("FORGE_RESPONSE_TOO_LARGE", caught.exception.fields["code"])

    def test_a_call_that_got_no_answer_is_a_call_failure(self):
        opener = Opener(urllib.error.URLError("connection refused"))
        with self.assertRaises(WorkspaceError) as caught:
            transport(opener).api("GET", "projects")
        self.assertEqual(502, caught.exception.status)
        self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])

    def test_a_connect_failure_names_its_reason_and_an_untrusted_certificate_plainly(self):
        # Review round 2: only the exception type reached the caller and the
        # log, so a TLS or DNS failure read as "retry once".
        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(urllib.error.URLError("[Errno -2] Name or service not known"))).api("GET", "x")
        self.assertIn("Name or service not known", caught.exception.fields["detail"])
        cert = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(urllib.error.URLError(cert))).api("GET", "x")
        # #2750: a certificate has its own code, not "one retry is
        # reasonable", and the detail names the host it failed for.
        self.assertEqual("FORGE_TLS_UNTRUSTED", caught.exception.fields["code"])
        self.assertEqual(502, caught.exception.status)
        self.assertIn("forge.example.test", caught.exception.fields["detail"])
        self.assertIn("certificate verify failed", caught.exception.fields["detail"])
        self.assertIn("caBundleRef", str(caught.exception))
        # Review (#2439): the verifier's own reason was dropped, so an expired
        # certificate or a hostname mismatch read as a private CA.
        expired = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        expired.verify_message = "certificate has expired"
        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(urllib.error.URLError(expired))).api("GET", "x")
        self.assertIn("certificate has expired", caught.exception.fields["detail"])

    def test_no_call_outlives_the_requests_shared_deadline(self):
        # Review round 2: each call took a fresh full timeout, so a verb that
        # loops could hold a request slot for many times the broker's bound.
        now = [100.0]
        opener = Opener({"ok": True}, {"ok": True})
        api = transport(opener, timeout=30.0, outer_deadline=lambda: 103.0)
        with mock.patch("providers.transport.time.monotonic", lambda: now[0]):
            api.api("GET", "projects")
            self.assertEqual(3.0, opener.timeouts[0])
            now[0] = 104.0
            with self.assertRaises(WorkspaceError) as caught:
                api.api("GET", "projects")
        self.assertIn("time ran out", caught.exception.fields["detail"])
        self.assertEqual(1, len(opener.requests))

    def test_a_stall_mid_body_is_reported_as_a_stall_in_the_right_words(self):
        # Review round 3: the receive timing out inside the read -- the usual
        # shape of a stall, since the socket's timeout is the deadline's
        # remainder -- read as "could not be reached", and a cut by the
        # request's shared deadline was reported as the per-call timeout.
        class Stalls(_Response):
            def read1(self, n=-1):
                raise TimeoutError("timed out")

        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(Stalls(b"")), timeout=30.0).api("GET", "projects")
        self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])
        self.assertIn("took longer than 30s", caught.exception.fields["detail"])
        with mock.patch("providers.transport.time.monotonic", lambda: 100.0):
            with self.assertRaises(WorkspaceError) as caught:
                transport(Opener(Stalls(b"")), timeout=30.0, outer_deadline=lambda: 102.0).api(
                    "GET", "projects"
                )
        self.assertIn("request's time ran out while the forge was answering", caught.exception.fields["detail"])

    def test_the_first_call_under_a_slot_stalling_is_the_forge_being_slow(self):
        # Review: the slot is armed with the same timeout a moment before the
        # first call, so `outer < deadline` by milliseconds and every stall
        # read as the request's time running out, even on the only call.
        class Stalls(_Response):
            def read1(self, n=-1):
                raise TimeoutError("timed out")

        with mock.patch("providers.transport.time.monotonic", lambda: 100.0):
            with self.assertRaises(WorkspaceError) as caught:
                transport(Opener(Stalls(b"")), timeout=30.0, outer_deadline=lambda: 129.99).api(
                    "GET", "projects"
                )
        self.assertIn("took longer than 30s", caught.exception.fields["detail"])

    def test_a_reset_after_the_send_is_an_answer_broken_off_not_unreachable(self):
        # Review: `urllib` wraps send-phase failures in URLError, so a bare
        # OSError is a forge that took the request and then stopped.
        for raised in (ConnectionResetError("reset by peer"), ssl.SSLEOFError("EOF")):
            with self.subTest(raised=type(raised).__name__):
                with self.assertRaises(WorkspaceError) as caught:
                    transport(Opener(raised)).api("GET", "projects")
                detail = caught.exception.fields["detail"]
                self.assertIn("answer could not be read", detail)
                self.assertNotIn("could not be reached", detail)

    def test_a_timeout_is_a_call_failure(self):
        opener = Opener(TimeoutError("timed out"))
        with self.assertRaises(WorkspaceError) as caught:
            transport(opener).api("GET", "projects")
        self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])
        # Review round 4: a bare timeout is the wait for the status line --
        # the forge was reached and stopped -- not "could not be reached".
        self.assertIn("took longer than 7s", caught.exception.fields["detail"])
        self.assertNotIn("could not be reached", caught.exception.fields["detail"])

    def test_an_answer_the_forge_broke_off_says_it_answered(self):
        for raised in (http.client.BadStatusLine("x"), http.client.IncompleteRead(b"{", 9)):
            with self.subTest(raised=type(raised).__name__):
                with self.assertRaises(WorkspaceError) as caught:
                    transport(Opener(raised)).api("GET", "projects")
                self.assertIn("answer could not be read", caught.exception.fields["detail"])

    def test_a_connect_cut_by_the_requests_spent_deadline_says_so(self):
        # Review (#2439): the connect arm said "could not be reached" for a
        # cut the request's own budget made.
        with mock.patch("providers.transport.time.monotonic", lambda: 100.0):
            with self.assertRaises(WorkspaceError) as caught:
                transport(
                    Opener(urllib.error.URLError(TimeoutError("timed out"))),
                    timeout=30.0, outer_deadline=lambda: 105.0,
                ).api("GET", "projects")
        self.assertIn("request's time ran out while connecting", caught.exception.fields["detail"])

    def test_a_connect_failure_still_reads_as_unreachable(self):
        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(urllib.error.URLError(TimeoutError("timed out")))).api("GET", "projects")
        self.assertIn("could not be reached", caught.exception.fields["detail"])

    def test_a_redirect_is_never_followed(self):
        # The credential rides in a header; a hop would present it to wherever
        # the redirect pointed.
        handler = _RefuseRedirect()
        self.assertIsNone(
            handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere.test/")
        )
        opener = transport(None)._build_opener()
        self.assertTrue(any(isinstance(h, _RefuseRedirect) for h in opener.handlers))

    def test_a_redirect_says_the_host_is_misconfigured_not_retry(self):
        # Review finding: the declined hop arrives as an HTTPError, and a 3xx
        # has no entry in the shared table, so it read "one retry is
        # reasonable" -- for a host that will redirect every time.
        for status in (301, 302, 307):
            with self.subTest(status=status):
                with self.assertRaises(WorkspaceError) as caught:
                    transport(Opener(refusal(status, "moved"))).api("GET", "projects")
                self.assertEqual("FORGE_REDIRECTED", caught.exception.fields["code"])
                self.assertIn("misconfigured", str(caught.exception))

    def test_a_broken_response_is_a_call_failure_not_an_opaque_error(self):
        # Review finding: `urllib` wraps only the send in URLError; a bad
        # status line or a chunked body cut short raises http.client's own.
        for raised in (http.client.BadStatusLine("x"), http.client.IncompleteRead(b"{", 9)):
            with self.subTest(raised=type(raised).__name__):
                with self.assertRaises(WorkspaceError) as caught:
                    transport(Opener(raised)).api("GET", "projects")
                self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])

    def test_a_peer_that_trickles_is_cut_off_at_the_calls_deadline(self):
        # Review finding: the opener's timeout bounds each receive, so a byte
        # inside every window held the call -- and a request slot -- forever.
        class Trickle(_Response):
            def read1(self, n=-1):
                return b" "

        clock = iter(range(0, 10_000, 5))
        opener = Opener(Trickle(b""))
        with mock.patch("providers.transport.time.monotonic", lambda: next(clock)):
            with self.assertRaises(WorkspaceError) as caught:
                transport(opener, timeout=30.0).api("GET", "projects")
        self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])
        self.assertIn("longer than 30s", caught.exception.fields["detail"])

    def test_a_body_cut_short_of_its_length_is_a_call_failure_not_the_answer(self):
        # Review round 2: `read1` answers b"" at EOF without raising, so a
        # diff the peer cut short came back as the whole diff.
        class CutShort(_Response):
            length = 40  # what http.client still expected when the peer closed

        for raw in (None, "text/plain"):
            with self.subTest(raw=raw):
                with self.assertRaises(WorkspaceError) as caught:
                    transport(Opener(CutShort(b"diff --git a/x"))).api("GET", "diff", raw=raw)
                self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])
                self.assertIn("before its answer was complete", caught.exception.fields["detail"])

    def test_each_receive_is_bounded_by_what_is_left_of_the_deadline(self):
        # Review round 2: the opener's full timeout bounded every receive, so
        # one byte just inside the deadline bought another whole window.
        armed = []

        class Sock:
            def settimeout(self, seconds):
                armed.append(seconds)

        response = _Response(b"{}")
        response.fp = mock.Mock(raw=mock.Mock(_sock=Sock()))
        clock = iter([0.0, 4.0, 6.0])
        with mock.patch("providers.transport.time.monotonic", lambda: next(clock)):
            transport(Opener(response), timeout=7.0).api("GET", "projects")
        self.assertEqual([3.0, 1.0], armed)

    def test_the_ceiling_refuses_before_the_whole_body_arrives(self):
        reads = []

        class Endless(_Response):
            def read1(self, n=-1):
                reads.append(n)
                return b"x" * 1024

        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(Endless(b"")), max_bytes=4096).api("GET", "projects")
        self.assertEqual("FORGE_RESPONSE_TOO_LARGE", caught.exception.fields["code"])
        self.assertLessEqual(len(reads), 5)


class RefusalTest(unittest.TestCase):
    def refuse(self, status, body, **kwargs):
        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(refusal(status, body)), **kwargs).api("GET", "projects/1")
        return caught.exception

    def test_a_status_takes_the_shared_guidance_and_the_forges_reason(self):
        err = self.refuse(404, {"message": "404 Project Not Found"})
        self.assertEqual(404, err.status)
        self.assertEqual("FORGE_NOT_FOUND", err.fields["code"])
        self.assertIn("404 Project Not Found", err.fields["detail"])

    def test_an_error_key_is_read_as_well_as_message(self):
        self.assertIn("404 Not Found", self.refuse(404, {"error": "404 Not Found"}).fields["detail"])

    def test_a_message_that_is_a_list_is_joined(self):
        err = self.refuse(409, {"message": ["Another open merge request already exists"]})
        self.assertEqual("FORGE_CONFLICT", err.fields["code"])
        self.assertIn("Another open merge request already exists", err.fields["detail"])

    def test_per_field_reasons_name_their_field(self):
        err = self.refuse(422, {"message": {"title": ["is too long"]}})
        self.assertEqual("FORGE_REJECTED", err.fields["code"])
        self.assertIn("title: is too long", err.fields["detail"])

    def test_a_plain_text_body_gives_its_first_line(self):
        self.assertIn("upstream gone", self.refuse(500, "upstream gone\nmore").fields["detail"])

    def test_a_body_nested_past_the_recursion_limit_keeps_the_status(self):
        # Review finding: RecursionError escaped and the 404 was lost.
        with self.subTest("a refusal's body"):
            # The parser gets the first `_ERROR_BODY_BYTES` of a refusal's body, so
            # it refuses that body for depth only where its limit is below them.
            deep = "[" * 100_000 + "]" * 100_000
            err = self.refuse(404, deep)
            self.assertEqual("FORGE_NOT_FOUND", err.fields["code"])
            try:
                json.loads(deep[:_ERROR_BODY_BYTES])
            except RecursionError:
                pass
            except json.JSONDecodeError:
                self.skipTest(
                    "the JSON parser of this Python parses the %d levels that the transport keeps of a refusal's body"
                    % _ERROR_BODY_BYTES
                )
        deep = nested_past_the_parser(100_000, DEEP_ANSWER_MAX_BYTES // 2)
        if deep is None:
            self.skipTest(NO_DOCUMENT_REFUSED % (DEEP_ANSWER_MAX_BYTES // 2))
        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener(_Response(deep.encode())), max_bytes=DEEP_ANSWER_MAX_BYTES).api("GET", "projects")
        self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])

    def test_a_body_the_parser_accepts_but_nests_past_the_frame_limit_keeps_the_status(self):
        # Review round 2: the C scanner's nesting budget is larger than
        # Python's frame limit, so this parses -- and the walk overflowed.
        deep = "[" * 1_500 + '"why"' + "]" * 1_500
        self.assertEqual("FORGE_NOT_FOUND", self.refuse(404, deep).fields["code"])

    def test_a_refusal_whose_body_breaks_off_or_stalls_keeps_its_status(self):
        # Review round 2: the error body was read outside the deadline and
        # outside the failure handling, so a reset or a stall became a bare
        # exception and the forge's status was lost.
        class Broken(io.BytesIO):
            def read1(self, n=-1):
                raise ConnectionResetError("reset")

        class Trickle(io.BytesIO):
            def read1(self, n=-1):
                return b" "

        for body in (Broken(b""), Trickle(b"")):
            with self.subTest(body=type(body).__name__):
                exc = urllib.error.HTTPError(f"{BASE}/x", 404, "refused", {}, body)
                clock = iter(range(0, 10_000, 5))
                with mock.patch("providers.transport.time.monotonic", lambda: next(clock)):
                    with self.assertRaises(WorkspaceError) as caught:
                        transport(Opener(exc), timeout=30.0).api("GET", "projects/1")
                self.assertEqual("FORGE_NOT_FOUND", caught.exception.fields["code"])

    def test_a_forge_override_is_applied(self):
        named = providers.Guidance(401, "FORGE_TOKEN_EXPIRED", "the token in Secret x expired")
        err = self.refuse(401, {"message": "401 Unauthorized"}, overrides={401: named})
        self.assertEqual("FORGE_TOKEN_EXPIRED", err.fields["code"])


class WhoamiTest(unittest.TestCase):
    def test_the_declared_route_names_the_login(self):
        opener = Opener({"username": "group_42_bot_abc", "id": 9})
        login = transport(opener, whoami_route=("user", "username")).whoami()
        self.assertEqual("group_42_bot_abc", login)
        self.assertTrue(opener.requests[0].full_url.endswith("/user"))

    def test_no_route_says_so_rather_than_guessing(self):
        self.assertEqual("", transport(Opener()).whoami())

    def test_a_refused_lookup_raises_rather_than_answering_empty(self):
        opener = Opener(refusal(401, {"message": "401 Unauthorized"}))
        with self.assertRaises(WorkspaceError):
            transport(opener, whoami_route=("user", "username")).whoami()


GRAPHQL_URL = "https://forge.example.test/api/graphql"


class GraphqlTest(unittest.TestCase):
    """The combined request a batch listing sends: one POST to the forge's own endpoint."""

    def test_the_document_and_its_variables_are_posted_to_the_declared_endpoint(self):
        opener = Opener({"data": {"r0": {"id": 1}}})
        built = transport(opener, graphql_url=GRAPHQL_URL)
        self.assertEqual({"r0": {"id": 1}}, built.graphql("query($r0: ID!) { r0: project(fullPath: $r0) { id } }", {"r0": "acme/infra"}))
        request = opener.requests[0]
        self.assertEqual("POST", request.get_method())
        self.assertEqual(GRAPHQL_URL, request.full_url)
        self.assertEqual("t", request.get_header("Private-token"))
        sent = json.loads(request.data)
        self.assertEqual({"r0": "acme/infra"}, sent["variables"])
        self.assertIn("project(fullPath: $r0)", sent["query"])
        self.assertEqual(GRAPHQL_URL, built.graphql_path())

    def test_an_answer_with_errors_is_a_refusal_even_with_status_200(self):
        # How a forge answers a request it scores too costly to run.
        for answer in (
            {"errors": [{"message": "Query has complexity of 256, which exceeds max complexity of 250"}]},
            {"data": {"r0": None}, "errors": [{"message": "partial"}]},
            {"data": None},
            [],
        ):
            with self.subTest(answer=answer):
                with self.assertRaises(WorkspaceError) as caught:
                    transport(Opener(answer), graphql_url=GRAPHQL_URL).graphql("query { x }")
                self.assertEqual(502, caught.exception.status)
                self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields["code"])
        with self.assertRaises(WorkspaceError) as caught:
            transport(Opener({"errors": [{"message": "exceeds max complexity"}]}), graphql_url=GRAPHQL_URL).graphql("query { x }")
        self.assertIn("exceeds max complexity", str(caught.exception))

    def test_a_forge_refusal_passes_through_as_any_call_s_does(self):
        opener = Opener(refusal(401, {"message": "401 Unauthorized"}))
        with self.assertRaises(WorkspaceError) as caught:
            transport(opener, graphql_url=GRAPHQL_URL).graphql("query { x }")
        self.assertEqual(401, caught.exception.status)

    def test_the_endpoint_must_be_on_the_forges_own_host_over_https(self):
        # The credential's headers go with the call.
        for url in ("https://elsewhere.example.test/api/graphql", "http://forge.example.test/api/graphql", "/api/graphql"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                transport(Opener(), graphql_url=url)

    def test_a_transport_built_without_an_endpoint_sends_nothing(self):
        opener = Opener()
        with self.assertRaises(WorkspaceError):
            transport(opener).graphql("query { x }")
        self.assertEqual([], opener.requests)
        self.assertEqual("", transport(opener).graphql_path())

    def test_the_quota_an_answer_reports_is_read_as_on_any_call(self):
        headers = {"RateLimit-Limit": "100", "RateLimit-Remaining": "97", "RateLimit-Reset": "1767225600"}
        opener = Opener(_Response(json.dumps({"data": {}}).encode(), headers=headers))
        built = transport(opener, graphql_url=GRAPHQL_URL, quota_from_headers=FORGES["gitlab"].quota_from_headers)
        built.graphql("query { x }")
        self.assertEqual((100, 97), (built.quota().limit, built.quota().remaining))


FORGES = {cls.name: cls for cls in providers.AVAILABLE}
GITHUB_CORE = {
    "X-RateLimit-Limit": "5000",
    "X-RateLimit-Remaining": "4321",
    "X-RateLimit-Reset": "1767225600",
    "X-RateLimit-Resource": "core",
}


def refusal_with(status: int, headers: dict) -> urllib.error.HTTPError:
    message = http.client.HTTPMessage()
    for name, value in headers.items():
        message[name] = value
    return urllib.error.HTTPError(f"{BASE}/x", status, "refused", message, io.BytesIO(b'{"message": "no"}'))


class QuotaTest(unittest.TestCase):
    """#4615: the transport keeps the quota the forge's headers report."""

    def quota_transport(self, opener, forge="github"):
        return transport(opener, quota_from_headers=FORGES[forge].quota_from_headers)

    def test_a_success_answer_records_the_quota(self):
        sender = self.quota_transport(Opener(_Response(b"{}", headers=GITHUB_CORE)))
        self.assertIsNone(sender.quota())
        sender.api("GET", "repos/acme/infra/pulls/1")
        self.assertEqual(providers.QuotaReading(5000, 4321, 1767225600.0), sender.quota())

    def test_a_refusal_records_the_quota_it_carried(self):
        spent = {**GITHUB_CORE, "X-RateLimit-Remaining": "0"}
        sender = self.quota_transport(Opener(refusal_with(403, spent)))
        with self.assertRaises(WorkspaceError):
            sender.api("GET", "repos/acme/infra/pulls/1")
        self.assertEqual(providers.QuotaReading(5000, 0, 1767225600.0), sender.quota())

    def test_a_refusal_keeps_the_wait_it_named_until_the_next_answer(self):
        waited = {**GITHUB_CORE, "Retry-After": "30"}
        sender = self.quota_transport(
            Opener(refusal_with(429, waited), refusal_with(403, GITHUB_CORE), refusal_with(429, {"Retry-After": "soon"}),
                   refusal_with(429, waited), _Response(b"{}", headers=GITHUB_CORE))
        )
        self.assertIsNone(sender.retry_after())
        for wait in (30.0, None, None, 30.0):
            with self.assertRaises(WorkspaceError):
                sender.api("GET", "repos/acme/infra/pulls/1")
            self.assertEqual(wait, sender.retry_after())
        sender.api("GET", "user")
        self.assertIsNone(sender.retry_after())

    def test_an_answer_with_no_quota_headers_records_nothing(self):
        sender = self.quota_transport(Opener(_Response(b"{}"), refusal(404, {"message": "Not Found"})))
        sender.api("GET", "user")
        with self.assertRaises(WorkspaceError):
            sender.api("GET", "user")
        self.assertIsNone(sender.quota())

    def test_an_answer_with_no_quota_headers_keeps_the_reading_before(self):
        sender = self.quota_transport(Opener(_Response(b"{}", headers=GITHUB_CORE), _Response(b"{}")))
        sender.api("GET", "user")
        sender.api("GET", "user")
        self.assertEqual(4321, sender.quota().remaining)

    def test_a_reading_with_no_remaining_keeps_the_reading_before(self):
        limit_only = {"X-RateLimit-Limit": "5000", "X-RateLimit-Reset": "1767229200"}
        sender = self.quota_transport(
            Opener(_Response(b"{}", headers=GITHUB_CORE), _Response(b"{}", headers=limit_only))
        )
        sender.api("GET", "user")
        sender.api("GET", "user")
        self.assertEqual(providers.QuotaReading(5000, 4321, 1767225600.0), sender.quota())

    def test_malformed_values_read_as_unknown_fields(self):
        headers = {"X-RateLimit-Limit": "lots", "X-RateLimit-Remaining": "-3", "X-RateLimit-Reset": "12"}
        self.assertEqual(
            providers.QuotaReading(None, None, 12.0), FORGES["github"].quota_from_headers(
                {name.lower(): value for name, value in headers.items()}
            )
        )
        # With no `remaining`, the transport keeps none of it.
        sender = self.quota_transport(Opener(_Response(b"{}", headers=headers)))
        sender.api("GET", "user")
        self.assertIsNone(sender.quota())

    def test_a_github_answer_for_another_resource_is_not_read(self):
        search = {**GITHUB_CORE, "X-RateLimit-Remaining": "3", "X-RateLimit-Resource": "search"}
        sender = self.quota_transport(
            Opener(_Response(b"{}", headers=GITHUB_CORE), _Response(b"{}", headers=search))
        )
        sender.api("GET", "user")
        sender.api("GET", "search/issues")
        self.assertEqual(4321, sender.quota().remaining, "the search quota overwrote the core one")

    def test_no_reader_means_no_quota(self):
        sender = transport(Opener(_Response(b"{}", headers=GITHUB_CORE)))
        sender.api("GET", "user")
        self.assertIsNone(sender.quota())

    def test_a_reader_that_raises_never_fails_the_call(self):
        def broken(headers):
            raise KeyError("x")

        sender = transport(Opener(_Response(b'{"ok": 1}', headers=GITHUB_CORE)), quota_from_headers=broken)
        self.assertEqual({"ok": 1}, sender.api("GET", "user"))
        self.assertIsNone(sender.quota())

    def test_a_cli_transport_not_told_to_print_headers_knows_no_quota(self):
        self.assertIsNone(providers.CliTransport(mock.Mock(), "gh").quota())

    def test_the_broker_hands_its_http_transport_the_forges_reader(self):
        class _Counted(_HttpForge):
            quota_from_headers = staticmethod(FORGES["gitlab"].quota_from_headers)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        opener = Opener(_Response(b"{}", headers={"RateLimit-Remaining": "7"}))
        broker = vcs_broker.VcsBroker(Path(tmp.name), git_runner=lambda *a, **k: None, http_opener=opener)
        built = broker._transport(_Counted(), "acme/infra")
        built.api("GET", "user")
        self.assertEqual(providers.QuotaReading(None, 7, None), built.quota())


class ResourceQuotaTest(unittest.TestCase):
    """The transport keeps the latest reading with the forge's name for the quota it described."""

    GITHUB_SEARCH = {**GITHUB_CORE, "X-RateLimit-Limit": "30", "X-RateLimit-Remaining": "28",
                     "X-RateLimit-Resource": "search"}

    def sender(self, opener, forge="github"):
        return transport(
            opener,
            quota_from_headers=FORGES[forge].quota_from_headers,
            resource_quota_from_headers=FORGES[forge].resource_quota_from_headers,
        )

    def test_a_search_answer_is_kept_under_search_and_leaves_the_core_reading_alone(self):
        sender = self.sender(Opener(_Response(b"{}", headers=GITHUB_CORE), _Response(b"{}", headers=self.GITHUB_SEARCH)))
        sender.api("GET", "user")
        core = sender.quota()
        self.assertEqual(("core", core), sender.resource_quota())
        sender.api("GET", "search/issues")
        self.assertIs(core, sender.quota())
        self.assertEqual(("search", providers.QuotaReading(30, 28, 1767225600.0)), sender.resource_quota())

    def test_a_refusal_is_read_too(self):
        sender = self.sender(Opener(refusal_with(403, self.GITHUB_SEARCH)))
        with self.assertRaises(WorkspaceError):
            sender.api("GET", "search/issues")
        self.assertEqual("search", sender.resource_quota()[0])

    def test_a_forge_with_one_quota_names_it_core(self):
        sender = self.sender(Opener(_Response(b"{}", headers={"RateLimit-Remaining": "7"})), forge="gitlab")
        sender.api("GET", "user")
        self.assertEqual(("core", providers.QuotaReading(None, 7, None)), sender.resource_quota())

    def test_no_reader_a_reader_that_raises_and_a_wrong_answer_keep_nothing(self):
        def broken(headers):
            raise KeyError("x")

        for reader in (None, broken, lambda headers: "core", lambda headers: ("core", None), lambda headers: (1, 2)):
            with self.subTest(reader=reader):
                sender = transport(Opener(_Response(b'{"ok": 1}', headers=GITHUB_CORE)), resource_quota_from_headers=reader)
                self.assertEqual({"ok": 1}, sender.api("GET", "user"))
                self.assertIsNone(sender.resource_quota())

    def test_whoami_names_the_graphql_route_only_when_it_asks_there(self):
        self.assertEqual("", transport(Opener()).whoami_path())
        graphql = f"{BASE}/graphql"
        self.assertEqual(graphql, transport(Opener(), whoami_graphql=graphql).whoami_path())

    def test_the_broker_hands_both_transports_the_forges_resource_reader(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        opener = Opener(_Response(b"{}", headers=self.GITHUB_SEARCH))
        broker = vcs_broker.VcsBroker(Path(tmp.name), git_runner=lambda *a, **k: None, http_opener=opener)

        class _Named(_HttpForge):
            resource_quota_from_headers = FORGES["github"].resource_quota_from_headers

        built = broker._transport(_Named(), "acme/infra")
        built.api("GET", "user")
        self.assertEqual("search", built.resource_quota()[0])


class GitHubQuotaResourceTest(unittest.TestCase):
    """GitHub counts search and GraphQL apart from everything else."""

    def test_each_route_is_placed_on_the_quota_github_counts_it_against(self):
        place = FORGES["github"].quota_resource
        for path, resource in (
            ("repos/acme/infra/pulls", "core"),
            ("user", "core"),
            ("search/issues", "search"),
            ("/search/issues?q=is:pr", "search"),
            ("graphql", "graphql"),
            ("https://github.com/api/graphql", "graphql"),
            ("https://ghe.example.com/api/graphql", "graphql"),
            ("repos/acme/graphql/pulls", "core"),
            ("repos/acme/graphql", "core"),
            ("repos/acme/search/issues", "core"),
        ):
            with self.subTest(path=path):
                self.assertEqual(resource, place(path))

    def test_every_other_forge_has_one_quota(self):
        for name, cls in FORGES.items():
            if name == "github":
                continue
            with self.subTest(forge=name):
                self.assertEqual("core", cls.quota_resource("search/issues"))
                self.assertEqual({}, dict(cls.quota_windows))

    def test_the_search_quota_is_counted_per_minute(self):
        self.assertEqual({"search": 60.0}, dict(FORGES["github"].quota_windows))
        self.assertEqual(3600.0, FORGES["github"].quota_window_seconds)

    def test_the_named_resource_is_read_and_an_unnamed_one_is_core(self):
        read = FORGES["github"].resource_quota_from_headers
        lower = {name.lower(): value for name, value in GITHUB_CORE.items()}
        expected = providers.QuotaReading(5000, 4321, 1767225600.0)
        self.assertEqual(("core", expected), read(lower))
        self.assertEqual(("core", expected), read({k: v for k, v in lower.items() if k != "x-ratelimit-resource"}))
        for resource in ("search", "graphql", "code_search"):
            with self.subTest(resource=resource):
                self.assertEqual((resource, expected), read({**lower, "x-ratelimit-resource": resource.upper()}))
        self.assertIsNone(read({"content-type": "application/json"}))


class ForgeQuotaHeadersTest(unittest.TestCase):
    """Each forge reads the quota headers it documents, and only those."""

    def test_github_reads_its_core_rate_limit_headers(self):
        read = FORGES["github"].quota_from_headers
        lower = {name.lower(): value for name, value in GITHUB_CORE.items()}
        self.assertEqual(providers.QuotaReading(5000, 4321, 1767225600.0), read(lower))
        unnamed = {k: v for k, v in lower.items() if k != "x-ratelimit-resource"}
        self.assertEqual(providers.QuotaReading(5000, 4321, 1767225600.0), read(unnamed))
        for resource in ("search", "graphql", "code_search"):
            with self.subTest(resource=resource):
                self.assertIsNone(read({**lower, "x-ratelimit-resource": resource}))
        self.assertIsNone(read({}))
        self.assertIsNone(read({"ratelimit-remaining": "5"}), "GitLab's spelling is not GitHub's")

    def test_gitlab_reads_its_ratelimit_headers(self):
        read = FORGES["gitlab"].quota_from_headers
        self.assertEqual(
            providers.QuotaReading(2000, 1999, 1767225600.0),
            read({"ratelimit-limit": "2000", "ratelimit-remaining": "1999", "ratelimit-reset": "1767225600"}),
        )
        self.assertEqual(providers.QuotaReading(None, 12, None), read({"ratelimit-remaining": "12"}))
        self.assertIsNone(read({}))
        self.assertIsNone(read({"x-ratelimit-remaining": "5"}), "GitHub's spelling is not GitLab's")

    def test_the_quota_scope_is_the_owner_on_github_and_the_host_elsewhere(self):
        self.assertEqual("acme", FORGES["github"].quota_scope("Acme/infra"))
        self.assertEqual("acme", FORGES["github"].quota_scope("acme/apps"))
        for name in ("gitlab", "gitea", "bitbucket", "bitbucket-datacenter", "azure-devops"):
            with self.subTest(forge=name):
                self.assertEqual("", FORGES[name].quota_scope("acme/infra"))

    def test_gitea_and_bitbucket_report_no_quota(self):
        everything = {
            "x-ratelimit-limit": "5000",
            "x-ratelimit-remaining": "1",
            "x-ratelimit-reset": "1767225600",
            "ratelimit-limit": "5000",
            "ratelimit-remaining": "1",
            "ratelimit-reset": "1767225600",
        }
        for name in ("gitea", "bitbucket", "bitbucket-datacenter", "azure-devops"):
            with self.subTest(forge=name):
                self.assertIsNone(FORGES[name].quota_from_headers(everything))


class _HttpForge(providers.Forge):
    name = "httpforge"
    hosts = ("forge.example.test",)
    transport = "http"
    verbs = ("issue-view",)

    def __init__(self, api_url=BASE):
        super().__init__()
        self.api_url = api_url


class BrokerBuildsItTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def broker(self, **kwargs):
        return vcs_broker.VcsBroker(self.root, git_runner=lambda *a, **k: None, **kwargs)

    def test_an_http_forge_gets_the_in_process_transport_with_the_brokers_bounds(self):
        opener = Opener({}, {})
        deadline = [None]
        broker = self.broker(
            http_timeout=3.0, http_max_bytes=99, http_opener=opener,
            request_deadline=lambda: deadline[0],
        )
        built = broker._transport(_HttpForge(), "acme/infra")
        self.assertIsInstance(built, HttpTransport)
        built.api("GET", "user")
        self.assertEqual([3.0], opener.timeouts)
        self.assertEqual(99, built._max_bytes)
        # Review round 3: the request slot's deadline reaches the transport
        # too -- with one second left of the request, the 3s call gets one.
        deadline[0] = 101.0
        with mock.patch("providers.transport.time.monotonic", lambda: 100.0):
            built.api("GET", "user")
        self.assertEqual([3.0, 1.0], opener.timeouts)

    def test_a_scheme_http_forge_passes_allow_http_to_transport_and_git_runner(self):
        opener = Opener({})
        recorded = []

        def recording_git_runner(argv, cwd, check=True, config=(), **kwargs):
            recorded.append((argv, cwd, check, config, kwargs))
            return None

        broker = vcs_broker.VcsBroker(
            self.root, git_runner=recording_git_runner, http_opener=opener
        )
        http_forge = _HttpForge(api_url="http://gitea.gitea.svc.cluster.local:3000/api/v1")
        http_forge.scheme = "http"
        built = broker._transport(http_forge, "acme/infra")
        self.assertIsInstance(built, HttpTransport)
        built.api("GET", "user")

        https_forge = _HttpForge(api_url="http://gitea.gitea.svc.cluster.local:3000/api/v1")
        with self.assertRaisesRegex(ValueError, "https"):
            broker._transport(https_forge, "acme/infra")

        broker._git_for(http_forge, "acme/infra")(self.root, "status")
        broker._git_for( _HttpForge(), "acme/infra")(self.root, "status")
        self.assertEqual({"allow_http": True}, recorded[0][4])
        self.assertEqual({}, recorded[1][4])

    def test_the_reach_question_goes_through_the_forges_own_transport(self):
        # Review round 3: the one line joining the startup diagnostic to the
        # forge was replaced by a Mock in every test that reached it.
        opener = Opener([{"path_with_namespace": "acme/infra"}])

        class _Reaches(_HttpForge):
            def reach(self, api):
                return [p["path_with_namespace"] for p in api("GET", "projects")], False

        broker = self.broker(http_opener=opener)
        self.assertEqual((["acme/infra"], False), broker.credential_reach(_Reaches()))
        self.assertTrue(opener.requests[0].full_url.endswith("/projects"))

    def test_the_brokers_transport_carries_the_forges_graphql_endpoint_and_counts_the_call(self):
        opener = Opener({"data": {"ok": True}})
        forge = _HttpForge()
        forge.graphql_url = GRAPHQL_URL
        broker = self.broker(http_opener=opener, budget=forge_budget.ForgeBudget())
        built = broker._transport(forge, "acme/infra")
        self.assertEqual({"ok": True}, built.graphql("query { ok }", {}))
        self.assertEqual(GRAPHQL_URL, opener.requests[0].full_url)
        # Through the budget's wrapper, so a combined request is one counted call.
        self.assertIsInstance(built, forge_budget.MeteredTransport)
        self.assertEqual({(1, "httpforge"): 1}, broker.forge_budget.calls())

    def test_an_http_forge_with_no_api_root_is_refused_by_name(self):
        with self.assertRaises(WorkspaceError) as caught:
            self.broker()._transport(_HttpForge(api_url=""), "acme/infra")
        self.assertEqual("FORGE_UNSUPPORTED", caught.exception.fields["code"])


if __name__ == "__main__":
    unittest.main()



class CliTransportRawReadTest(unittest.TestCase):
    """A forge's raw-read arguments reach a raw read, and nothing else."""

    def argv(self, raw, raw_read_args=()):
        runner = mock.Mock(return_value=subprocess.CompletedProcess(["cli"], 0, "body" if raw else "{}", ""))
        providers.CliTransport(runner, "cli", raw_read_args=raw_read_args).api("GET", "repos/a/b/pulls/1", raw=raw)
        return runner.call_args[0][0]

    def test_a_raw_read_carries_the_forge_s_arguments(self):
        self.assertEqual("--flag", self.argv("text/x-diff", ("--flag",))[-1])

    def test_a_json_read_and_a_forge_without_them_do_not(self):
        self.assertNotIn("--flag", self.argv(None, ("--flag",)))
        self.assertEqual(["-H", "Accept: text/x-diff"], self.argv("text/x-diff")[-2:])
