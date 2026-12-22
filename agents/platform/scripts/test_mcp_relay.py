"""The credential proxy's remote MCP relay, driven over a real socket.

A fake upstream stands in for container.googleapis.com/mcp and records what
reached it, so what the relay claims is checked at the edge: which calls reach
Google at all, which headers and bytes leave the broker, which callers are
turned away, and what the model reads when a call is refused.
`GoogleApiRelay.fetch` runs for real; only the connection is pointed at the
fake and the token is fixed.
"""

import codecs
import dataclasses
import gzip
import http.client
import itertools
import json
import os
import socket
import ssl
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import config_connector_metadata
import credential_proxy
import mcp_external_transport
import mcp_policy
import task_credential
from credential_proxy import CredentialProxyHandler, Policy
from test_mcp_policy import external_entry

CALLER = "system:serviceaccount:kubeagents-system:kubeagents-platform-agent"
GKE = "/v1/mcp/gke"
USER_AGENT = "kube-agents/abc123 (daemon)"
# The task keys of the broker's audit record (#6674).
AUDIT_TASK_KEYS = ("task", "jti", "profile", "tier", "trigger", "triggerOrigin")


def tools_call(name, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": name, "arguments": {"parent": "projects/p/locations/-"}}}


class _ClaimsGate:
    """Binds any presented task credential as a task with the claims given.

    The real gate's checks have their own tests (test_credential_proxy_profile.py).
    """

    def __init__(self, trigger=None):
        self.claims = task_credential.TaskClaims(
            task="task-1", profile="auditor", tier="read", pod="p", pod_uid="u", expires=0, issued_at=0,
            jti="jti-stand-in", issuer="i", target=None, trigger=trigger,
        )

    def admit(self, principal, token):
        if token is None:
            return principal
        return dataclasses.replace(principal, task=self.claims, caller=f"task {self.claims.task} jti {self.claims.jti}")


class McpRelayOverTheSocketTest(unittest.TestCase):
    def setUp(self):
        owner = self
        self.upstream_requests = []
        # The header lines of each upstream request, in the order they came.
        self.upstream_header_lines = []
        # The connections that the fake upstream accepted.
        self.upstream_connections = 0
        self.reply = {"status": 200, "content_type": "application/json; charset=UTF-8",
                      "body": b'{"jsonrpc":"2.0","id":1,"result":{"content":[]}}'}

        class UpstreamHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                owner.upstream_connections += 1
                super().setup()

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                owner.upstream_header_lines.append(self.headers.items())
                owner.upstream_requests.append(
                    (self.command, self.path, dict(self.headers), self.rfile.read(length))
                )
                reply = owner.reply
                self.send_response(reply["status"])
                if reply["content_type"]:
                    self.send_header("Content-Type", reply["content_type"])
                for name, value in reply.get("headers", {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(reply["body"])))
                self.end_headers()
                self.wfile.write(reply["body"])

            def log_message(self, _message, *_args):
                return

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)

        class FakeRelay(credential_proxy.GoogleApiRelay):
            def __init__(self, port):
                super().__init__()
                self.port = port
                self.hosts = []
                self.external_entries = []
                # The connects of the connections that the external seam gave.
                self.external_connects = 0

            def authorization_header(self):
                return "Bearer broker-token"

            def project_id(self):
                return "kagents-dev"

            def connection(self, host):
                self.hosts.append(host)
                return http.client.HTTPConnection(
                    "127.0.0.1", self.port, timeout=credential_proxy.API_RELAY_CONNECT_TIMEOUT_S
                )

            def external_connection(self, entry):
                self.external_entries.append(entry)
                relay = self

                class CountedConnection(http.client.HTTPConnection):
                    def connect(self):
                        relay.external_connects += 1
                        super().connect()

                return CountedConnection("127.0.0.1", self.port, timeout=credential_proxy.API_RELAY_CONNECT_TIMEOUT_S)

        self.relay = FakeRelay(self.upstream.server_address[1])

        for attribute in ("api_relay", "authenticator", "policy", "max_request_bytes", "profile_gate"):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        CredentialProxyHandler.api_relay = self.relay
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20

        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                "kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL,
                "kubeagents-credential-proxy-chat": credential_proxy.CALLER_ROLE_CHAT,
                "kubeagents-credential-proxy-session": credential_proxy.CALLER_ROLE_SESSION,
            },
            allowed_callers=frozenset({CALLER}),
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
            "profile-token": credential_proxy.CALLER_ROLE_PROFILE,
        }

        def fake_review(token):
            if token not in roles:
                raise credential_proxy.AuthenticationError("not our token")
            return credential_proxy.Principal(workload=CALLER, uid="sa-uid", role=roles[token])

        authenticator._review = fake_review
        CredentialProxyHandler.authenticator = authenticator

        class FakeProfileGate:
            # Binds any presented task credential; the real gate's checks have
            # their own tests (test_credential_proxy_profile.py).
            def admit(self, principal, token):
                if token is None:
                    return principal
                if token == "a-refused-credential":
                    raise credential_proxy.TaskCredentialRefused("signature does not verify")
                return dataclasses.replace(principal, task=object(), caller=f"task:{token}")

        CredentialProxyHandler.profile_gate = FakeProfileGate()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def _request(self, path=GKE, message=None, token="chat-token", method="POST", headers=None, body=None):
        sent = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        sent.update(headers or {})
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        if body is None and message is not None:
            body = json.dumps(message).encode()
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    # -- profile workers (#3658) --------------------------------------------

    DK = "/v1/mcp/developer_knowledge"
    TASK = {credential_proxy.TASK_CREDENTIAL_HEADER: "a-task-credential"}

    def _profile(self, path, message, task=True):
        return self._request(path=path, message=message, token="profile-token",
                             headers=self.TASK if task else None)

    def _refused_rule(self, body):
        text = json.loads(body)["result"]["content"][0]["text"]
        return text.rsplit("policy rule: ", 1)[1].strip()

    def test_a_profile_worker_reads_documents_inside_a_task(self):
        status, _, body = self._profile(self.DK, tools_call("search_documents"))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.relay.hosts, ["developerknowledge.googleapis.com"])
        self.assertEqual(len(self.upstream_requests), 1)

    def test_a_profile_worker_with_no_task_reaches_nothing(self):
        status, _, body = self._profile(self.DK, tools_call("search_documents"), task=False)
        self.assertEqual(status, 200)
        self.assertEqual(self._refused_rule(body), credential_proxy.RULE_TASK_CREDENTIAL)
        self.assertEqual(self.upstream_requests, [])

    def test_a_profile_worker_is_refused_the_gke_server(self):
        # A gke tool names its cluster in its arguments, and the relay has no
        # per-task target check, so a task could read any cluster through it.
        status, _, body = self._profile(GKE, tools_call("get_cluster"))
        self.assertEqual(status, 200)
        self.assertEqual(self._refused_rule(body), mcp_policy.RULE_PROFILE_SERVER)
        self.assertEqual(self.upstream_requests, [])

    def test_a_profile_worker_is_refused_answer_query(self):
        status, _, body = self._profile(self.DK, tools_call("answer_query"))
        self.assertEqual(status, 200)
        self.assertEqual(self._refused_rule(body), mcp_policy.RULE_PROFILE_TOOL)
        self.assertEqual(self.upstream_requests, [])

    def test_a_profile_workers_tool_list_is_its_two_reads(self):
        self.reply = {"status": 200, "content_type": "application/json", "body": json.dumps({
            "jsonrpc": "2.0", "id": 1, "result": {"tools": [
                {"name": "answer_query"}, {"name": "get_documents"}, {"name": "search_documents"},
            ]}}).encode()}
        status, _, body = self._profile(self.DK, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 200, body)
        names = sorted(t["name"] for t in json.loads(body)["result"]["tools"])
        self.assertEqual(names, ["get_documents", "search_documents"])
        # The chat role still sees all three the table allows.
        status, _, body = self._request(path=self.DK, message={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(len(json.loads(body)["result"]["tools"]), 3)

    def test_a_profile_worker_whose_credential_fails_is_refused_before_the_relay(self):
        status, _, body = self._request(
            path=self.DK, message=tools_call("search_documents"), token="profile-token",
            headers={credential_proxy.TASK_CREDENTIAL_HEADER: "a-refused-credential"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["rule"], credential_proxy.RULE_TASK_CREDENTIAL)
        self.assertEqual(self.upstream_requests, [])

    def test_every_method_on_gke_is_refused_to_a_profile_worker(self):
        for method in ("initialize", "ping", "tools/list"):
            with self.subTest(method=method):
                status, _, body = self._profile(GKE, {"jsonrpc": "2.0", "id": 1, "method": method})
                self.assertEqual(status, 200)
                self.assertIn(mcp_policy.RULE_PROFILE_SERVER, json.loads(body)["error"]["message"])
        self.assertEqual(self.upstream_requests, [])

    def test_a_session_pod_still_reaches_no_mcp_server(self):
        status, _, _ = self._request(path=self.DK, message=tools_call("search_documents"), token="session-token")
        self.assertEqual(status, 403)
        self.assertEqual(self.upstream_requests, [])

    # -- what the caller reads back --------------------------------------

    # A synthetic token of a shape credential_shapes redacts. After a newline
    # in the tool's text, so the reply carries it behind a JSON `\\n`.
    TOKEN = "ya29.a0SyntheticMcpRelayToken_0123456789abcdef"

    def _result_reply(self, text):
        return json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}
        ).encode()

    def test_a_profile_workers_tool_result_is_redacted(self):
        self.reply["body"] = self._result_reply(f"The setup page says:\n{self.TOKEN}\nthen restart.")
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, body = self._profile(self.DK, tools_call("search_documents"))
        self.assertEqual(status, 200, body)
        self.assertNotIn(self.TOKEN.encode(), body)
        self.assertEqual(
            json.loads(body)["result"]["content"][0]["text"], "The setup page says:\n[REDACTED]\nthen restart."
        )
        self.assertEqual(int(headers["Content-Length"]), len(body))
        self.assertTrue(any("mcp reply redacted" in line and "shapes=1" in line for line in logs.output), logs.output)
        self.assertFalse(any(self.TOKEN in line for line in logs.output), logs.output)

    def test_a_profile_workers_reply_with_no_shape_passes_byte_for_byte(self):
        # Digests and UUIDs are not shapes, and nothing is re-serialised.
        self.reply["body"] = self._result_reply(
            "image@sha256:3f1c9a6e2b7d4c8f0a5e1b9d7c3a2f6e4d8b0c1a9e7f5d3b2c4a6e8f0d1b3c5a "
            "uid 6f1e2d3c-4b5a-4968-8776-5a4b3c2d1e0f"
        ).replace(b'"id": 1', b'"id":   1')
        status, _, body = self._profile(self.DK, tools_call("search_documents"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body, self.reply["body"])

    def test_a_profile_workers_reply_with_a_body_in_a_content_coding_is_refused(self):
        # The relay asks the upstream for no content coding and decodes none:
        # a caller of REDACTED_OUTPUT_ROLES gets the relay's own refusal, with
        # a code of its own, and no byte of such a body.
        coded = gzip.compress(self._result_reply("a page of the upstream"))
        for message, upstream_status in (
            (tools_call("search_documents"), 200),
            ({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, 200),
            (tools_call("search_documents"), 500),
        ):
            with self.subTest(method=message["method"], upstream_status=upstream_status):
                self.reply.update(status=upstream_status, body=coded, headers={"Content-Encoding": "gzip"})
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, body = self._profile(self.DK, message)
                self.assertEqual(status, 502, body)
                self.assertEqual(json.loads(body)["code"], credential_proxy.MCP_RELAY_REPLY_CODED[0])
                self.assertNotIn(coded, body)
                self.assertTrue(
                    any(
                        "mcp upstream refused" in line and f"code={credential_proxy.MCP_RELAY_REPLY_CODED[0]}" in line
                        for line in logs.output
                    ),
                    logs.output,
                )
                self.assertFalse(any("mcp forwarded" in line for line in logs.output), logs.output)

    def test_a_reply_in_a_content_coding_with_another_content_type_keeps_the_not_json_refusal(self):
        coded = gzip.compress(b"event: message\ndata: {}\n\n")
        self.reply.update(content_type="text/event-stream", body=coded, headers={"Content-Encoding": "gzip"})
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, body = self._profile(self.DK, tools_call("search_documents"))
        self.assertEqual((status, json.loads(body)["code"]), (502, "UPSTREAM_NOT_JSON"))
        self.assertNotIn(coded, body)
        self.assertTrue(
            any("mcp upstream refused" in line and "code=UPSTREAM_NOT_JSON" in line for line in logs.output),
            logs.output,
        )
        self.assertFalse(any("mcp forwarded" in line for line in logs.output), logs.output)

    def test_a_reply_whose_header_names_no_coding_is_redacted_as_before(self):
        # `identity` and an empty header name no coding.
        for header in ("identity", "Identity", ""):
            with self.subTest(header=header):
                self.reply.update(
                    body=self._result_reply(f"The setup page says:\n{self.TOKEN}\nthen restart."),
                    headers={"Content-Encoding": header},
                )
                status, _, body = self._profile(self.DK, tools_call("search_documents"))
                self.assertEqual(status, 200, body)
                self.assertEqual(
                    json.loads(body)["result"]["content"][0]["text"],
                    "The setup page says:\n[REDACTED]\nthen restart.",
                )

    def test_a_reply_with_a_content_coding_and_no_body_passes_as_before(self):
        self.reply.update(body=b"", headers={"Content-Encoding": "gzip"})
        status, _, body = self._profile(self.DK, tools_call("search_documents"))
        self.assertEqual((status, body), (200, b""))

    def test_the_gateways_reply_in_a_content_coding_is_refused(self):
        # The chat role is a caller of REDACTED_MCP_RELAY_ROLES: a coded body
        # gets the relay's own refusal, as a profile worker's does.
        coded = gzip.compress(self._result_reply("a page of the upstream"))
        self.reply.update(body=coded, headers={"Content-Encoding": "gzip"})
        status, _, body = self._request(message=tools_call("get_cluster"))
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], credential_proxy.MCP_RELAY_REPLY_CODED[0])
        self.assertNotIn(coded, body)

    def test_a_reply_that_the_redaction_cannot_process_is_refused(self):
        # A stand-in for the function raises: whatever makes it fail, the
        # relay answers on its own account and sends no byte of the upstream.
        page = "a page of the upstream"
        self.reply["body"] = self._result_reply(page)
        failure = mock.patch.object(
            credential_proxy, "redact_reply_body", side_effect=RuntimeError("the stand-in does not process this body")
        )
        with failure, self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, body = self._profile(self.DK, tools_call("search_documents"))
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNREADABLE")
        self.assertNotIn(page.encode(), body)
        self.assertTrue(
            any("mcp upstream refused" in line and "code=UPSTREAM_UNREADABLE" in line for line in logs.output),
            logs.output,
        )
        # The exception type is in a line of its own; its message is in no line.
        self.assertTrue(
            any("mcp reply unreadable" in line and line.endswith("type=RuntimeError") for line in logs.output),
            logs.output,
        )
        self.assertFalse(
            any("mcp forwarded" in line or page in line or "the stand-in" in line for line in logs.output),
            logs.output,
        )

    # A GitHub token shape, synthetic.
    GITHUB_TOKEN = "ghp_" + "SyntheticRelayValue0123456789abcdefg"

    def test_the_gateways_tool_result_is_redacted_on_every_relayed_server(self):
        # The gateway's Hermes presents the chat token. Its redaction patch
        # masks terminal output, not an MCP tool's result, so the broker
        # redacts the reply. Every server of the table, so an entry added later
        # is covered or fails here.
        self.assertEqual(36, len(self.GITHUB_TOKEN) - len("ghp_"))
        for entry in mcp_policy.MCP_SERVERS:
            with self.subTest(server=entry.name):
                if mcp_policy.is_external(entry):
                    self.fail(f"cover the external entry {entry.name} here")
                tool = sorted(entry.tools)[0]
                for secret in (self.GITHUB_TOKEN, self.TOKEN):
                    self.reply["body"] = self._result_reply(f"data:\n  token: {secret}\n")
                    with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                        status, _, body = self._request(path=f"/v1/mcp/{entry.name}", message=tools_call(tool))
                    self.assertEqual(status, 200, body)
                    self.assertNotIn(secret.encode(), body)
                    self.assertEqual(
                        json.loads(body)["result"]["content"][0]["text"], "data:\n  token: [REDACTED]\n"
                    )
                    self.assertTrue(any("mcp reply redacted" in line for line in logs.output), logs.output)
                    self.assertFalse(any(secret in line for line in logs.output), logs.output)

    def test_the_gateways_tools_list_and_error_replies_are_redacted(self):
        # The redaction runs after the tools/list filter, and on a reply of
        # any status the relay passes on.
        tool = sorted(mcp_policy.GKE_READ_TOOLS)[0]
        listing = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [
            {"name": tool, "description": f"example {self.GITHUB_TOKEN}", "inputSchema": {"type": "object"}},
        ]}}).encode()
        error = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {
            "code": -32000, "message": f"upstream said token {self.GITHUB_TOKEN}",
        }}).encode()
        for name, message, upstream_status, body_sent in (
            ("tools/list", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, 200, listing),
            ("error status", tools_call("get_cluster"), 500, error),
        ):
            with self.subTest(reply=name):
                self.reply.update(status=upstream_status, body=body_sent)
                status, _, body = self._request(message=message)
                self.assertEqual(status, upstream_status, body)
                self.assertNotIn(self.GITHUB_TOKEN.encode(), body)
                self.assertIn(b"[REDACTED]", body)

    def test_the_gateways_reply_with_no_shape_passes_byte_for_byte(self):
        # A tool whose reply carries no cluster or node pool: those replies
        # are parsed for node metadata (container_metadata), and a text one
        # isn't JSON.
        self.reply["body"] = self._result_reply("operation o1 RUNNING").replace(b'"id": 1', b'"id":   1')
        status, _, body = self._request(message=tools_call("list_operations"))
        self.assertEqual((status, body), (200, self.reply["body"]))

    def test_the_mcp_relay_redacts_for_chat_beside_the_output_roles_and_nothing_else_widens(self):
        self.assertEqual(
            credential_proxy.REDACTED_MCP_RELAY_ROLES,
            credential_proxy.REDACTED_OUTPUT_ROLES | {credential_proxy.CALLER_ROLE_CHAT},
        )
        # The exec route and the other derived sets keep their roles: the
        # shell's /v1/exec output is Hermes's to redact, and chat reaches
        # neither the version-control reads nor the report store.
        self.assertEqual(
            credential_proxy.REDACTED_OUTPUT_ROLES,
            frozenset({credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SESSION}),
        )
        self.assertNotIn(credential_proxy.CALLER_ROLE_CHAT, credential_proxy.REDACTED_VCS_READ_ROLES)
        self.assertNotIn(credential_proxy.CALLER_ROLE_CHAT, credential_proxy.REDACTED_REPORT_READ_ROLES)
        # Every role the route admits is redacted.
        admitted = set(credential_proxy.required_roles(mcp_policy.MCP_RELAY_PREFIX + "gke"))
        self.assertTrue(admitted)
        self.assertLessEqual(admitted, credential_proxy.REDACTED_MCP_RELAY_ROLES)

    def test_which_roles_each_set_redacts_the_reply_for(self):
        # The default set is REDACTED_OUTPUT_ROLES; the relay names
        # REDACTED_MCP_RELAY_ROLES, which adds chat. The session role is
        # refused the route (above); were it admitted, its reply would be
        # redacted as the profile worker's is.
        reply = self._result_reply(f"token {self.TOKEN}")
        for roles, role, redacted in (
            (None, credential_proxy.CALLER_ROLE_PROFILE, True),
            (None, credential_proxy.CALLER_ROLE_SESSION, True),
            (None, credential_proxy.CALLER_ROLE_CHAT, False),
            (None, credential_proxy.CALLER_ROLE_SHELL, False),
            (credential_proxy.REDACTED_MCP_RELAY_ROLES, credential_proxy.CALLER_ROLE_PROFILE, True),
            (credential_proxy.REDACTED_MCP_RELAY_ROLES, credential_proxy.CALLER_ROLE_SESSION, True),
            (credential_proxy.REDACTED_MCP_RELAY_ROLES, credential_proxy.CALLER_ROLE_CHAT, True),
            (credential_proxy.REDACTED_MCP_RELAY_ROLES, credential_proxy.CALLER_ROLE_SHELL, False),
        ):
            with self.subTest(roles="relay" if roles else "default", role=role):
                if roles is None:
                    body, count = credential_proxy.redact_reply_body(reply, role)
                else:
                    body, count = credential_proxy.redact_reply_body(reply, role, roles)
                self.assertEqual((redacted, int(redacted)), (self.TOKEN.encode() not in body, count))

    def test_object_keys_are_redacted_and_colliding_keys_both_kept(self):
        other = "ya29.a0AnotherSyntheticMcpRelayToken_0123456789"
        reply = json.dumps({"result": {self.TOKEN: "a", other: "b", "plain": "c"}}).encode()
        body, count = credential_proxy.redact_reply_body(reply, credential_proxy.CALLER_ROLE_PROFILE)
        self.assertEqual(2, count)
        self.assertEqual({"result": {"[REDACTED]": "a", "[REDACTED]#2": "b", "plain": "c"}}, json.loads(body))

    def test_a_redacted_key_that_collides_with_a_literal_key_keeps_both_values(self):
        # Either order: the literal key first, or the token's key first.
        for pairs in ((self.TOKEN, "v1"), ("[REDACTED]", "v2")), (("[REDACTED]", "v2"), (self.TOKEN, "v1")):
            with self.subTest(first=pairs[0][0][:4]):
                reply = ("{" + ",".join(f"{json.dumps(k)}:{json.dumps(v)}" for k, v in pairs) + "}").encode()
                body, count = credential_proxy.redact_reply_body(reply, credential_proxy.CALLER_ROLE_PROFILE)
                self.assertEqual(1, count)
                self.assertNotIn(self.TOKEN.encode(), body)
                self.assertEqual(["v1", "v2"], sorted(json.loads(body).values()))

    def test_a_token_under_a_duplicate_key_the_parser_drops_is_redacted(self):
        # A JSON parser keeps the last of two equal keys, so the parsed pass
        # never sees the first one's value; the upstream's bytes still carry it.
        reply = ('{"result":{"a":"' + self.TOKEN + '","a":"x"}}').encode()
        body, count = credential_proxy.redact_reply_body(reply, credential_proxy.CALLER_ROLE_PROFILE)
        self.assertNotIn(self.TOKEN.encode(), body)
        self.assertEqual(1, count)
        self.assertEqual(b'{"result":{"a":"[REDACTED]","a":"x"}}', body)

    def test_a_reply_that_is_not_json_is_redacted_as_utf8_text(self):
        reply = "caf\u00e9: upstream said ".encode() + self.TOKEN.encode() + b"\n"
        body, count = credential_proxy.redact_reply_body(reply, credential_proxy.CALLER_ROLE_PROFILE)
        self.assertEqual(("caf\u00e9: upstream said [REDACTED]\n".encode(), 1), (body, count))
        clean = "caf\u00e9: nothing here\n".encode()
        self.assertIs(clean, credential_proxy.redact_reply_body(clean, credential_proxy.CALLER_ROLE_PROFILE)[0])

    # A reply as text, and the bodies that are not UTF-8 text: each named
    # encoding of that text, a zero byte in UTF-8 text, bytes no UTF-8 has.
    PAGE = "a page of the upstream"

    def _bodies_that_are_not_utf8_text(self):
        text = self._result_reply(self.PAGE).decode()
        return {
            "UTF-16 with a byte order mark": codecs.BOM_UTF16_LE + text.encode("utf-16-le"),
            "UTF-16 little-endian with no mark": text.encode("utf-16-le"),
            "UTF-16 big-endian with no mark": text.encode("utf-16-be"),
            "UTF-32 with a byte order mark": codecs.BOM_UTF32_LE + text.encode("utf-32-le"),
            "UTF-32 little-endian with no mark": text.encode("utf-32-le"),
            "UTF-32 big-endian with no mark": text.encode("utf-32-be"),
            "plain text in UTF-16": self.PAGE.encode("utf-16-le"),
            "UTF-8 text with a zero byte": b"a page\x00of the upstream\n",
            "bytes that are not valid UTF-8": b"\xff\xfe a page of the upstream\n",
            "Latin-1 text": "caf\u00e9: a page of the upstream\n".encode("latin-1"),
        }

    def test_a_reply_body_that_is_not_utf8_text_is_refused_for_the_profile_and_session_roles(self):
        # The function reads a body as UTF-8 text and decodes no other
        # encoding: for a role of the set such a body raises, and the call
        # site answers its route's 502. The exception holds nothing of the body.
        for role in (credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SESSION):
            for name, reply in self._bodies_that_are_not_utf8_text().items():
                with self.subTest(role=role, body=name):
                    with self.assertRaises(credential_proxy.ReplyBodyNotUtf8Text) as raised:
                        credential_proxy.redact_reply_body(reply, role)
                    self.assertEqual((), raised.exception.args)
                    self.assertIsNone(raised.exception.__cause__)
                    self.assertIsNone(raised.exception.__context__)

    def test_a_reply_body_that_is_not_utf8_text_is_refused_for_a_role_of_the_set_that_the_caller_names(self):
        # The audit-report answers name their own set, which has the
        # a2a-reports role; that role is not in the default set.
        role, roles = credential_proxy.CALLER_ROLE_A2A_REPORTS, credential_proxy.REDACTED_REPORT_READ_ROLES
        for name, reply in self._bodies_that_are_not_utf8_text().items():
            with self.subTest(body=name):
                with self.assertRaises(credential_proxy.ReplyBodyNotUtf8Text):
                    credential_proxy.redact_reply_body(reply, role, roles)
                self.assertIs(reply, credential_proxy.redact_reply_body(reply, role)[0])

    def test_a_reply_body_that_is_not_utf8_text_is_as_it_came_for_a_role_outside_the_set(self):
        for role in (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_SHELL, None):
            for name, reply in self._bodies_that_are_not_utf8_text().items():
                with self.subTest(role=role, body=name):
                    body, count = credential_proxy.redact_reply_body(reply, role)
                    self.assertIs(reply, body)
                    self.assertEqual(0, count)

    def test_a_utf8_reply_body_with_a_byte_order_mark_is_redacted_as_utf8_text(self):
        mark = codecs.BOM_UTF8
        body, count = credential_proxy.redact_reply_body(
            mark + self._result_reply(f"token {self.TOKEN}"), credential_proxy.CALLER_ROLE_PROFILE
        )
        self.assertEqual(1, count)
        self.assertNotIn(self.TOKEN.encode(), body)
        self.assertEqual("token [REDACTED]", json.loads(body)["result"]["content"][0]["text"])
        clean = mark + self._result_reply(self.PAGE)
        self.assertIs(clean, credential_proxy.redact_reply_body(clean, credential_proxy.CALLER_ROLE_PROFILE)[0])

    def test_a_profile_workers_reply_that_is_not_utf8_text_is_refused(self):
        # The redaction reads a reply as UTF-8 text and decodes no other
        # encoding, whatever charset the Content-Type names: a caller of
        # REDACTED_OUTPUT_ROLES gets the relay's own refusal and nothing of
        # such a body. The last body holds the page as plain ASCII.
        text = self._result_reply(self.PAGE).decode()
        code, reason = credential_proxy.MCP_RELAY_REPLY_UNREADABLE
        for name, reply, content_type in (
            ("UTF-16 with no byte order mark", text.encode("utf-16-le"), "application/json"),
            ("UTF-16 with a byte order mark", codecs.BOM_UTF16_LE + text.encode("utf-16-le"), "application/json"),
            (
                "UTF-16 with a byte order mark and its charset",
                codecs.BOM_UTF16_LE + text.encode("utf-16-le"),
                "application/json; charset=utf-16",
            ),
            (
                "UTF-32 with a byte order mark and its charset",
                codecs.BOM_UTF32_LE + text.encode("utf-32-le"),
                "application/json; charset=utf-32",
            ),
            ("UTF-8 text after a byte that no UTF-8 has", b"\xff" + text.encode(), "application/json"),
        ):
            with self.subTest(body=name):
                self.reply.update(content_type=content_type, body=reply)
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, body = self._profile(self.DK, tools_call("search_documents"))
                self.assertEqual(status, 502, body)
                self.assertEqual(json.loads(body), {"error": reason, "code": code})
                self.assertFalse(any(self.PAGE in line for line in logs.output), logs.output)
                self.assertTrue(
                    any("mcp upstream refused" in line and "code=UPSTREAM_UNREADABLE" in line for line in logs.output),
                    logs.output,
                )
                self.assertTrue(
                    any(
                        "mcp reply unreadable" in line and line.endswith("type=ReplyBodyNotUtf8Text")
                        for line in logs.output
                    ),
                    logs.output,
                )
                self.assertFalse(any("mcp forwarded" in line for line in logs.output), logs.output)
        # The same reply in UTF-8 is relayed byte for byte.
        self.reply.update(content_type="application/json", body=text.encode())
        status, _, body = self._profile(self.DK, tools_call("search_documents"))
        self.assertEqual((status, body), (200, text.encode()))

    def test_the_gateways_reply_that_is_not_utf8_text_is_refused(self):
        # The chat role is a caller of REDACTED_MCP_RELAY_ROLES: a body the
        # redaction can't read is refused, not relayed.
        reply = codecs.BOM_UTF16_LE + self._result_reply(self.PAGE).decode().encode("utf-16-le")
        self.reply["body"] = reply
        status, _, body = self._request(message=tools_call("get_cluster"))
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], credential_proxy.MCP_RELAY_REPLY_UNREADABLE[0])
        self.assertNotIn(reply, body)

    # -- what reaches Google ---------------------------------------------

    def test_a_read_tool_reaches_the_upstream_on_the_brokers_credential(self):
        status, headers, body = self._request(
            message=tools_call("get_cluster"),
            headers={"Mcp-Session-Id": "s1", "X-Goog-User-Project": "someone-else", "Cookie": "c"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["id"], 1)
        self.assertEqual(self.relay.hosts, ["container.googleapis.com"])
        [(method, path, sent, forwarded)] = self.upstream_requests
        self.assertEqual((method, path), ("POST", "/mcp"))
        self.assertEqual(sent["Authorization"], "Bearer broker-token")
        self.assertEqual(sent["X-Goog-User-Project"], "kagents-dev")
        self.assertEqual(sent["User-Agent"], USER_AGENT)
        # Nothing else the caller sent rides along.
        self.assertEqual(
            {name.lower() for name in sent},
            {"host", "authorization", "accept", "content-type", "content-length",
             "user-agent", "x-goog-user-project"},
        )
        # The upstream sees the broker's re-serialisation of what it evaluated.
        self.assertEqual(json.loads(forwarded), tools_call("get_cluster"))
        self.assertNotIn(b" ", forwarded)

    def exclude(self, *clusters):
        """Hold the handler to a scope.json excluding these (project, location, cluster) triples."""
        import os
        import tempfile

        import scope_exclude

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = os.path.join(directory.name, "scope.json")
        with open(scope_file, "w", encoding="utf-8") as stream:
            json.dump({"exclude": {"projects": [], "clusters": [
                {"projectId": p, "location": l, "clusterName": c} for p, l, c in clusters]}}, stream)
        original = CredentialProxyHandler.__dict__.get("exclusions")
        self.addCleanup(setattr, CredentialProxyHandler, "exclusions", original)
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(path=lambda: scope_file)

    def k8s_call(self, parent, name="get_k8s_resource", request_id=4):
        return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"name": name, "arguments": {"parent": parent, "resourceType": "pod"}}}

    def test_an_in_cluster_tool_on_an_excluded_cluster_never_reaches_the_upstream(self):
        import scope_exclude

        self.exclude(("p", "us-east4", "scratch"))
        for message in (
            self.k8s_call("projects/p/locations/us-east4/clusters/scratch"),
            self.k8s_call("projects/p/locations/us-east4/clusters/scratch", name="get_k8s_logs"),
            # One the broker can't tie to a cluster, while any is excluded.
            self.k8s_call("projects/p/locations/-/clusters/scratch"),
            self.k8s_call("scratch"),
            # A readable allowed name can't vouch for one the broker can't read.
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_k8s_resource", "arguments": {
                "parent": "projects/p/locations/us-east4/clusters/%73cratch",
                "context": "projects/p/locations/us-east4/clusters/other"}}},
            self.k8s_call("projects/p/locations/us-east4/clusters/other/../scratch"),
            self.k8s_call("projects/p/zones/us-east4-a/clusters/scratch"),
            self.k8s_call("projects/P/locations/us-east4/clusters/scratch"),
        ):
            with self.subTest(message=message):
                status, _, body = self._request(message=message)
                self.assertEqual(status, 200)
                reply = json.loads(body)
                self.assertTrue(reply["result"]["isError"], reply)
                self.assertIn(scope_exclude.RULE_EXCLUDED_CLUSTER, reply["result"]["content"][0]["text"])
        self.assertEqual(self.upstream_requests, [])

    def metadata_call(self, tool, name, request_id=6):
        return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"name": tool, "arguments": {"name": name}}}

    def test_a_metadata_tool_on_an_excluded_cluster_never_reaches_the_upstream(self):
        import scope_exclude

        self.exclude(("p", "us-east4", "scratch"))
        for message in (
            self.metadata_call("get_cluster", "projects/p/locations/us-east4/clusters/scratch"),
            self.metadata_call("get_node_pool", "projects/p/locations/us-east4/clusters/scratch/nodePools/default-pool"),
            self.metadata_call("run_preflight_check", "projects/p/locations/us-east4/clusters/scratch"),
            self.metadata_call("run_preflight_check", "projects/p/locations/us-east4/clusters/scratch/nodePools/default-pool"),
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "list_node_pools",
                                                                            "arguments": {"parent": "projects/p/locations/us-east4/clusters/scratch"}}},
            # One the broker can't tie to a cluster, while any is excluded.
            self.metadata_call("get_cluster", "projects/p/locations/-/clusters/scratch"),
            self.metadata_call("get_cluster", "projects/p/locations/us-east4/clusters/%73cratch"),
            tools_call("get_cluster"),
        ):
            with self.subTest(message=message):
                status, _, body = self._request(message=message)
                self.assertEqual(status, 200)
                reply = json.loads(body)
                self.assertTrue(reply["result"]["isError"], reply)
                self.assertIn(scope_exclude.RULE_EXCLUDED_CLUSTER, reply["result"]["content"][0]["text"])
        self.assertEqual(self.upstream_requests, [])

    def hold(self, *clusters):
        """Hold the handler to a hold.json holding these triples, and nothing excluded."""
        import os
        import tempfile

        import scope_exclude

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        hold_file = os.path.join(directory.name, "hold.json")
        with open(hold_file, "w", encoding="utf-8") as stream:
            json.dump({"clusters": [
                {"projectId": p, "location": l, "clusterName": c} for p, l, c in clusters]}, stream)
        original = CredentialProxyHandler.__dict__.get("exclusions")
        self.addCleanup(setattr, CredentialProxyHandler, "exclusions", original)
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: "", holds=scope_exclude.Holds(path=lambda: hold_file))

    def test_a_hold_refuses_in_cluster_tools_and_leaves_metadata_tools_alone(self):
        import scope_exclude

        self.hold(("p", "us-east4", "paused"))
        status, _, body = self._request(message=self.k8s_call("projects/p/locations/us-east4/clusters/paused"))
        reply = json.loads(body)
        self.assertTrue(reply["result"]["isError"], reply)
        self.assertIn(scope_exclude.RULE_HELD_CLUSTER, reply["result"]["content"][0]["text"])
        self.assertEqual(self.upstream_requests, [])
        status, _, body = self._request(
            message=self.metadata_call("get_cluster", "projects/p/locations/us-east4/clusters/paused"))
        self.assertEqual(status, 200, body)
        self.assertNotIn("isError", json.loads(body).get("result", {}))
        self.assertEqual(len(self.upstream_requests), 1)

    def test_a_metadata_name_that_only_starts_like_another_cluster_is_refused(self):
        import scope_exclude

        self.exclude(("p", "us-east4", "scratch"))
        for message in (
            self.metadata_call("get_cluster", "projects/p/locations/us-east4/clusters/other/../scratch"),
            self.metadata_call("get_node_pool", "projects/p/locations/us-east4/clusters/other/nodePools/../../scratch"),
            self.metadata_call("get_cluster", "projects/p/locations/us-east4/clusters/other/nodePools/x"),
        ):
            with self.subTest(message=message):
                _, _, body = self._request(message=message)
                reply = json.loads(body)
                self.assertTrue(reply["result"]["isError"], reply)
                self.assertIn(scope_exclude.RULE_EXCLUDED_CLUSTER, reply["result"]["content"][0]["text"])
        self.assertEqual(self.upstream_requests, [])

    def test_control_plane_tools_and_other_clusters_still_reach_the_upstream(self):
        self.exclude(("p", "us-east4", "scratch"))
        for message in (
            self.k8s_call("projects/p/locations/us-east4/clusters/other"),
            self.metadata_call("get_cluster", "projects/p/locations/us-east4/clusters/other"),
            self.metadata_call("get_node_pool", "projects/p/locations/us-east4/clusters/other/nodePools/default-pool"),
            self.metadata_call("run_preflight_check", "projects/p/locations/us-east4/clusters/other"),
            self.metadata_call("run_preflight_check", "projects/p/locations/us-east4/clusters/other/nodePools/default-pool"),
            # A field mask is not a resource name: the gke-reliability skill's call.
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "get_cluster", "arguments": {
                "name": "projects/p/locations/us-east4/clusters/other",
                "readMask": "location,locations,nodePools.locations"}}},
            tools_call("list_clusters"),
        ):
            with self.subTest(message=message):
                status, _, body = self._request(message=message)
                self.assertEqual(status, 200, body)
                self.assertNotIn("isError", json.loads(body).get("result", {}))
        self.assertEqual(len(self.upstream_requests), 7)

    def test_a_write_tool_never_reaches_the_upstream(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, body = self._request(message=tools_call("patch_k8s_resource", request_id=9))
        self.assertEqual(status, 200)
        reply = json.loads(body)
        self.assertEqual(reply["id"], 9)
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("policy rule: gcp.mcp.read-only", reply["result"]["content"][0]["text"])
        self.assertEqual(self.upstream_requests, [])
        self.assertTrue(any("mcp blocked request_id=" in line and "rule=gcp.mcp.read-only" in line
                            for line in logs.output))

    def test_a_smuggled_duplicate_name_never_reaches_the_upstream(self):
        body = (b'{"jsonrpc":"2.0","id":3,"method":"tools/call",'
                b'"params":{"name":"get_cluster","name":"delete_k8s_resource"}}')
        status, _, reply = self._request(body=body)
        self.assertEqual(status, 200)
        self.assertIn("gcp.mcp.unreadable-request", json.loads(reply)["error"]["message"])
        self.assertEqual(self.upstream_requests, [])

    def test_tools_list_is_cut_down_to_the_table(self):
        tools = [{"name": name} for name in ("get_cluster", "create_cluster", "patch_k8s_resource")]
        self.reply["body"] = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": tools}}).encode()
        status, _, body = self._request(message={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(status, 200)
        self.assertEqual([tool["name"] for tool in json.loads(body)["result"]["tools"]], ["get_cluster"])

    def test_a_notification_is_relayed_and_its_202_passed_back(self):
        self.reply.update(status=202, content_type="", body=b"")
        status, _, body = self._request(message={"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((status, body), (202, b""))
        self.assertEqual(len(self.upstream_requests), 1)

    # -- what the relay refuses to pass back -----------------------------

    def test_a_streamed_reply_is_refused_not_relayed(self):
        self.reply.update(content_type="text/event-stream", body=b"event: message\ndata: {}\n\n")
        status, _, body = self._request(message={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_NOT_JSON")

    def test_an_upstream_401_is_the_brokers_fault_not_the_callers(self):
        self.reply.update(status=401, body=b'{"error":{"code":401}}')
        status, _, body = self._request(message=tools_call("get_cluster"))
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNAUTHORIZED")

    def test_an_upstream_error_status_is_passed_through(self):
        self.reply.update(status=403, body=b'{"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[]}}')
        status, _, _ = self._request(message=tools_call("get_cluster"))
        self.assertEqual(status, 403)

    # -- who may call it -------------------------------------------------

    def test_only_the_gateway_role_reaches_the_relay(self):
        for token in ("shell-token", "session-token"):
            with self.subTest(token=token):
                status, _, body = self._request(message=tools_call("get_cluster"), token=token)
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body)["code"], "CALLER_ROLE_FORBIDDEN")
        status, _, _ = self._request(message=tools_call("get_cluster"), token=None)
        self.assertEqual(status, 401)
        self.assertEqual(self.upstream_requests, [])

    def test_an_unknown_server_is_refused(self):
        status, _, body = self._request(path="/v1/mcp/secretmanager", message=tools_call("get_cluster"))
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["rule"], mcp_policy.RULE_SERVER)
        self.assertEqual(self.upstream_requests, [])

    # -- an external entry, which this handler does not serve ------------

    # An entry outside Google. The shipped table holds none yet, so the tests put
    # in the one that the policy tests hold to the import check
    # (`external_entry`). In the table such an entry has no host: the host
    # comes from a site (`mcp_policy.at_site`).
    EXTERNAL_PATH = "/v1/mcp/example"

    def _with_entry(self, entry):
        patcher = mock.patch.dict(mcp_policy._SERVERS_BY_NAME, {entry.name: entry})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_external_entry_is_refused_before_the_upstream_request_is_built(self):
        external = external_entry()
        messages = {
            "initialize": {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            "ping": {"jsonrpc": "2.0", "id": 5, "method": "ping"},
            "tools/list": {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            "tools/call": {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "get_thing", "arguments": {"id": "1"}}},
            "a notification": {"jsonrpc": "2.0", "method": "notifications/initialized"},
        }
        entries = {
            "as the table holds it": external,
            "with the host of a site": mcp_policy.at_site(external, "example.com"),
        }
        # Each caller with the request it sends and the policy's decision for
        # it. The test puts the entry into the set of the profile worker.
        callers = {
            "the chat role": ({}, mcp_policy.evaluate),
            "a profile worker inside a task": (
                {"token": "profile-token", "headers": self.TASK}, mcp_policy.evaluate_for_profile),
        }
        universes = (mcp_policy.DEFAULT_UNIVERSE_DOMAIN, "example.sovereign")
        profile_set = mock.patch.dict(mcp_policy.PROFILE_SERVER_TOOLS, {external.name: frozenset({"get_thing"})})
        profile_set.start()
        self.addCleanup(profile_set.stop)
        for form, label, caller, universe in itertools.product(entries, messages, callers, universes):
            entry, message = entries[form], messages[label]
            sent, policy = callers[caller]
            with self.subTest(entry=form, message=label, caller=caller, universe=universe):
                with mock.patch.dict(mcp_policy._SERVERS_BY_NAME, {entry.name: entry}), \
                        mock.patch.object(CredentialProxyHandler, "universe_domain", universe), \
                        mock.patch.object(self.relay, "authorization_header",
                                          wraps=self.relay.authorization_header) as token_asked, \
                        self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                    # The policy allows the message for this caller, so the
                    # refusal below is the handler's own and not the policy's.
                    self.assertTrue(policy(entry.name, message).allowed)
                    status, _, body = self._request(path=self.EXTERNAL_PATH, message=message, **sent)
                # The answer of a server that the relay does not relay. Another
                # status is a request that the handler did not refuse here.
                self.assertEqual(status, 403, body)
                refusal = json.loads(body)
                self.assertEqual(
                    (refusal["status"], refusal["code"], refusal["rule"]),
                    ("blocked", "SECURITY_POLICY_BLOCKED", mcp_policy.RULE_SERVER),
                )
                # The refusal comes before the handler builds the upstream
                # request: no credential asked for, no connection, no request.
                token_asked.assert_not_called()
                self.assertEqual(self.relay.hosts, [])
                self.assertEqual(self.upstream_requests, [])
                # The refusal is in the log with its rule.
                self.assertTrue(
                    any("mcp blocked request_id=" in line and f"rule={mcp_policy.RULE_SERVER}" in line
                        for line in logs.output),
                    logs.output,
                )

    def test_a_refusal_of_the_policy_for_an_external_entry_keeps_its_own_answer(self):
        # The handler does not relay a message that the policy refuses. The
        # message keeps the reply that the model can read, with the rule of
        # the policy.
        self._with_entry(external_entry())
        status, _, body = self._request(
            path=self.EXTERNAL_PATH,
            message={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "write_thing"}},
        )
        self.assertEqual(status, 200, body)
        text = json.loads(body)["result"]["content"][0]["text"]
        self.assertIn(f"policy rule: {mcp_policy.RULE_EXTERNAL_READ_ONLY}", text)
        self.assertEqual(self.upstream_requests, [])

    def test_a_google_entry_is_relayed_as_before_beside_an_external_entry(self):
        self._with_entry(external_entry())
        status, _, _ = self._request(message=tools_call("get_cluster"))
        self.assertEqual(status, 200)
        self.assertEqual(len(self.upstream_requests), 1)
        self.assertEqual(self.upstream_requests[0][2]["Authorization"], "Bearer broker-token")

    def test_an_unparseable_content_length_is_400(self):
        status, _, _ = self._request(body=b"{}", headers={"Content-Length": "abc"})
        self.assertEqual(status, 400)
        self.assertEqual(self.upstream_requests, [])

    def test_get_is_405_and_an_oversized_body_is_413(self):
        status, headers, _ = self._request(method="GET")
        self.assertEqual(status, 405)
        self.assertEqual(headers.get("Allow"), "POST")
        # Announced rather than sent: the broker answers before reading a body
        # over the cap and closes, which would reset a client still writing.
        status, _, _ = self._request(body=b"{}", headers={"Content-Length": str(2 << 20)})
        self.assertEqual(status, 413)
        self.assertEqual(self.upstream_requests, [])

    def test_a_relayed_message_whose_body_the_handler_cannot_frame_announces_its_close(self):
        # The relay's direct write of the upstream's reply. The route reads
        # Content-Length bytes before answering, so the one request on which
        # the body counts as unread at that write is a POST carrying both
        # Transfer-Encoding and a Content-Length: the handler frames no
        # chunked body, so whatever it read, bytes may follow. The response
        # must then say `Connection: close` itself, as the close is otherwise
        # found by Envoy after it has pooled the connection as reusable.
        body = json.dumps(tools_call("get_cluster")).encode()
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
            sock.sendall(
                b"POST " + GKE.encode("ascii") + b" HTTP/1.1\r\nHost: broker\r\n"
                b"Authorization: Bearer chat-token\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
            )
            response = http.client.HTTPResponse(sock)
            response.begin()
            self.assertEqual(200, response.status)
            self.assertEqual(self.reply["body"], response.read())
            self.assertEqual("close", (response.getheader("Connection") or "").lower(), response.getheaders())
            self.assertEqual(b"", sock.recv(1), "the connection stayed open")
        # The message itself reached the upstream: this is the relayed path,
        # not a refusal written through _json.
        self.assertEqual(1, len(self.upstream_requests))

    # -- a body and its Content-Length ---------------------------------------

    def _post_and_end(self, sent, announced, path=GKE, token="chat-token", headers=None):
        """POST the bytes `sent` under a Content-Length of `announced`, then end the send side.

        Returns (status, reply headers, reply body), as `_request` does.
        """
        lines = [
            f"POST {path} HTTP/1.1", "Host: broker", f"Authorization: Bearer {token}",
            "Content-Type: application/json", f"Content-Length: {announced}",
        ]
        lines.extend(f"{name}: {value}" for name, value in (headers or {}).items())
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
            sock.sendall("\r\n".join(lines).encode("ascii") + b"\r\n\r\n" + sent)
            sock.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(sock)
            response.begin()
            return response.status, dict(response.getheaders()), response.read()

    def test_a_body_shorter_than_its_content_length_is_400_and_is_not_parsed(self):
        whole = json.dumps(tools_call("get_cluster")).encode()
        for name, sent in (
            ("bytes that are no message", b'{"jsonrpc": '),
            ("a complete message", whole),
        ):
            with self.subTest(name):
                with (
                    mock.patch.object(mcp_policy, "parse", wraps=mcp_policy.parse) as parse,
                    self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs,
                ):
                    status, _, body = self._post_and_end(sent, len(sent) + 100)
                parse.assert_not_called()
                self.assertEqual(400, status, body)
                self.assertEqual({"error": "the request body did not arrive"}, json.loads(body))
                self.assertEqual([], self.upstream_requests)
                started, verdict = self._audits(logs)
                self.assertEqual(("started", "rejected"), (started["status"], verdict["status"]))
                self.assertEqual(started["request_id"], verdict["request_id"])
                self.assertNotIn("rule", verdict)
                self.assertTrue(
                    any(f"mcp rejected request_id={started['request_id']} reason=body" in line for line in logs.output),
                    logs.output,
                )
                self.assertFalse(any("mcp blocked" in line for line in logs.output), logs.output)

    def test_a_body_of_its_whole_content_length_is_served_as_before(self):
        whole = json.dumps(tools_call("get_cluster")).encode()
        with (
            mock.patch.object(mcp_policy, "parse", wraps=mcp_policy.parse) as parse,
            self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs,
        ):
            status, _, body = self._post_and_end(whole, len(whole))
        parse.assert_called_once_with(whole)
        self.assertEqual(200, status, body)
        self.assertEqual(self.reply["body"], body)
        self.assertEqual([whole], [json.dumps(json.loads(request[3])).encode() for request in self.upstream_requests])
        self.assertEqual(["started", "completed"], [audit["status"] for audit in self._audits(logs)])

    def test_the_record_of_a_short_body_carries_the_task_keys_of_the_credential(self):
        CredentialProxyHandler.profile_gate = _ClaimsGate()
        sent = json.dumps(tools_call("search_documents")).encode()
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._post_and_end(sent, len(sent) + 1, path=self.DK, token="profile-token", headers=self.TASK)
        self.assertEqual(400, status)
        self.assertEqual([], self.upstream_requests)
        started, verdict = self._audits(logs)
        self.assertEqual(("started", "rejected"), (started["status"], verdict["status"]))
        for audit in (started, verdict):
            self.assertEqual(
                {"task": "task-1", "jti": "jti-stand-in", "profile": "auditor", "tier": "read"}, self._task_keys(audit)
            )
            self.assertEqual(("mcp", "developer_knowledge"), (audit["tool"], audit["subcommand"]))

    # -- the audit record (#6674) ------------------------------------------

    @staticmethod
    def _audits(logs):
        """The tool-execution audit mapping of each record that carries one, in order."""
        mappings = [getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None) for record in logs.records]
        return [m for m in mappings if m and m.get("event_type") == credential_proxy.TOOL_EXECUTION_AUDIT_EVENT]

    @staticmethod
    def _task_keys(audit):
        return {key: audit[key] for key in AUDIT_TASK_KEYS if key in audit}

    def test_a_forwarded_call_leaves_a_started_and_a_completed_audit_record(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, body = self._request(message=tools_call("get_cluster"))
        self.assertEqual(status, 200, body)
        started, completed = self._audits(logs)
        self.assertEqual(200, completed.pop("upstream_status"))
        self.assertGreaterEqual(completed.pop("duration_ms"), 0)
        for audit, word in ((started, "started"), (completed, "completed")):
            self.assertEqual(
                {
                    "event_type": "tool_execution_audit", "request_id": started["request_id"], "principal": CALLER,
                    "tool": "mcp", "subcommand": "gke", "status": word,
                    "broker_tier": credential_proxy.broker_tier_of(CredentialProxyHandler.broker_role),
                    "class": credential_proxy.CLASS_INTERACTIVE, "broker_pod": credential_proxy._broker_pod(),
                },
                audit,
            )
        self.assertTrue(started["request_id"])
        # The gateway has no task credential: no task key. And each line keeps its text.
        self.assertTrue(any(f"mcp request_id={started['request_id']} principal={CALLER} server=gke" in line for line in logs.output))
        self.assertTrue(any("mcp forwarded request_id=" in line and "server=gke method=tools/call status=200" in line
                            for line in logs.output))

    def test_a_profile_tasks_records_carry_the_task_keys_of_its_credential(self):
        trigger = task_credential.TaskTrigger(name="schedule/compliance-audit", origin="builtin", stream="compliance-audit")
        for name, gate, expected in (
            ("a builtin schedule trigger", _ClaimsGate(trigger), {
                "task": "task-1", "jti": "jti-stand-in", "profile": "auditor", "tier": "read",
                "trigger": "schedule/compliance-audit", "triggerOrigin": "builtin",
            }),
            ("no trigger", _ClaimsGate(), {"task": "task-1", "jti": "jti-stand-in", "profile": "auditor", "tier": "read"}),
        ):
            with self.subTest(name):
                CredentialProxyHandler.profile_gate = gate
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, body = self._profile(self.DK, tools_call("search_documents"))
                self.assertEqual(status, 200, body)
                started, completed = self._audits(logs)
                self.assertEqual(("started", "completed"), (started["status"], completed["status"]))
                for audit in (started, completed):
                    self.assertEqual(expected, self._task_keys(audit))
                    self.assertEqual(("mcp", "developer_knowledge"), (audit["tool"], audit["subcommand"]))
                    self.assertEqual(credential_proxy.CLASS_BACKGROUND, audit["class"])
                # A refusal's records carry them too.
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    self._profile(GKE, tools_call("get_cluster"))
                started, blocked = self._audits(logs)
                self.assertEqual(("blocked", mcp_policy.RULE_PROFILE_SERVER), (blocked["status"], blocked["rule"]))
                for audit in (started, blocked):
                    self.assertEqual(expected, self._task_keys(audit))

    def test_a_caller_with_no_task_credential_gets_the_records_with_no_task_key(self):
        for name, send in (
            ("the gateway", lambda: self._request(message=tools_call("get_cluster"))),
            ("a profile worker with no task", lambda: self._profile(self.DK, tools_call("search_documents"), task=False)),
        ):
            with self.subTest(name):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    send()
                audits = self._audits(logs)
                self.assertEqual(2, len(audits), audits)
                for audit in audits:
                    self.assertEqual({}, self._task_keys(audit))

    def test_the_task_keys_never_come_from_the_request(self):
        CredentialProxyHandler.profile_gate = _ClaimsGate()
        forged = {"task": "forged-task", "jti": "FORGEDJTI", "profile": "forged-profile", "tier": "forged-tier",
                  "trigger": "forged-trigger", "triggerOrigin": "forged-origin"}
        message = tools_call("search_documents")
        message["params"]["arguments"].update(forged)
        message["params"]["_meta"] = forged
        headers = {**self.TASK, "task": "forged-task", "jti": "FORGEDJTI", "profile": "forged-profile"}
        for name, sent in (("in the arguments", message), ("at the top of the message", {**message, **forged})):
            with self.subTest(name):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    self._request(path=self.DK, message=sent, token="profile-token", headers=headers)
                audits = self._audits(logs)
                self.assertEqual(2, len(audits), audits)
                for audit in audits:
                    self.assertEqual(
                        {"task": "task-1", "jti": "jti-stand-in", "profile": "auditor", "tier": "read"},
                        self._task_keys(audit),
                    )
                    self.assertNotIn("forged", json.dumps(audit).lower())
        # With no task credential the same request gets no task key.
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            self._request(path=self.DK, message={**message, **forged}, token="profile-token",
                          headers={name: value for name, value in headers.items() if name not in self.TASK})
        audits = self._audits(logs)
        self.assertEqual(2, len(audits), audits)
        for audit in audits:
            self.assertEqual({}, self._task_keys(audit))

    def test_a_server_outside_the_table_is_audited_as_other(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, _ = self._request(path="/v1/mcp/a-forged-server", message=tools_call("get_cluster"))
        self.assertEqual(status, 403)
        started, blocked = self._audits(logs)
        for audit in (started, blocked):
            self.assertEqual(("mcp", credential_proxy.LABEL_OTHER), (audit["tool"], audit["subcommand"]))
            self.assertNotIn("forged", json.dumps(audit))
        self.assertEqual(("blocked", mcp_policy.RULE_SERVER), (blocked["status"], blocked["rule"]))
        # Each entry of the table is audited under its own name.
        for entry in mcp_policy.MCP_SERVERS:
            with self.subTest(server=entry.name):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    self._request(path=f"/v1/mcp/{entry.name}", message=tools_call(sorted(entry.tools)[0]))
                self.assertEqual({entry.name}, {audit["subcommand"] for audit in self._audits(logs)})

    def test_each_verdict_of_the_relay_is_an_audit_record(self):
        def rejected():
            return self._request(body=b"{}", headers={"Content-Length": "abc"})

        def too_large():
            return self._request(body=b"{}", headers={"Content-Length": str(2 << 20)})

        def blocked():
            return self._request(message=tools_call("patch_k8s_resource"))

        def streamed():
            self.reply.update(content_type="text/event-stream", body=b"event: message\ndata: {}\n\n")
            return self._request(message={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

        def credential_unavailable():
            with mock.patch.object(self.relay, "authorization_header", side_effect=RuntimeError("no credential")):
                return self._request(message=tools_call("get_cluster"))

        def unreachable():
            with mock.patch.object(self.relay, "connection", side_effect=OSError("refused")):
                return self._request(message=tools_call("get_cluster"))

        def disabled():
            with mock.patch.object(CredentialProxyHandler, "api_relay", None):
                return self._request(message=tools_call("get_cluster"))

        for send, http_status, word, rule, timed in (
            (rejected, 400, "rejected", None, False),
            (too_large, 413, "rejected", None, False),
            (blocked, 200, "blocked", mcp_policy.RULE_READ_ONLY, False),
            (disabled, 503, "failed", None, False),
            (credential_unavailable, 503, "failed", None, False),
            (unreachable, 502, "failed", None, False),
            (streamed, 502, "failed", None, True),
        ):
            with self.subTest(send.__name__):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, _, _ = send()
                self.assertEqual(http_status, status)
                started, verdict = self._audits(logs)
                self.assertEqual(("started", word), (started["status"], verdict["status"]))
                self.assertEqual(started["request_id"], verdict["request_id"])
                self.assertEqual(rule, verdict.get("rule"))
                self.assertEqual(timed, "duration_ms" in verdict)
                self.assertNotIn("upstream_status", verdict)
                for audit in (started, verdict):
                    self.assertEqual(("mcp", "gke"), (audit["tool"], audit["subcommand"]))

    # -- the seam for an external entry ------------------------------------
    #
    # No handler calls it yet: these tests call `fetch` as a later handler will.

    EXTERNAL_KEY = "test-key-value"

    def _external_entry(self, **changes):
        """An external entry of no vendor, with a host: MCP_SERVERS holds none yet."""
        fields = dict(
            name="example",
            host="mcp.example.com",
            path="/v1/mcp",
            tools=frozenset({"search_things"}),
            credential_mode=mcp_policy.CREDENTIAL_STATIC_HEADER,
            query="toolsets=core",
            header="X-Example-Key",
            protocol_version="2025-06-18",
        )
        fields.update(changes)
        return mcp_policy.McpServer(**fields)

    def _external_fetch(self, entry, authorization=""):
        pairs = mcp_external_transport.upstream_headers(entry, self.EXTERNAL_KEY, "2025-06-18")
        return self.relay.fetch(
            entry.host,
            mcp_policy.request_target(entry),
            authorization,
            external_connection=self.relay.external_connection(entry),
            body=b"{}",
            headers=(("Content-Type", credential_proxy.MCP_RELAY_CONTENT_TYPE),) + pairs,
        )

    def test_an_external_fetch_sends_the_pairs_it_got_and_no_google_credential(self):
        entry = self._external_entry()
        response = self._external_fetch(entry)
        self.assertEqual(response.status, 200)
        # The connection came from the external seam, not from the Google one.
        self.assertEqual((self.relay.hosts, self.relay.external_entries), ([], [entry]))
        [(method, path, _, forwarded)] = self.upstream_requests
        self.assertEqual((method, path, forwarded), ("POST", "/v1/mcp?toolsets=core", b"{}"))
        # Each header line of the request: no `Authorization` line, no
        # `X-Goog-User-Project` line, and no value of the broker's Google token.
        self.assertEqual(
            self.upstream_header_lines,
            [[
                ("Host", f"127.0.0.1:{self.relay.port}"),
                ("Accept", "application/json"),
                ("Content-Type", "application/json"),
                ("X-Example-Key", self.EXTERNAL_KEY),
                ("User-Agent", mcp_external_transport.USER_AGENT),
                ("MCP-Protocol-Version", "2025-06-18"),
                ("Content-Length", "2"),
            ]],
        )

    def test_an_external_fetch_whose_entry_names_authorization_sends_only_the_key_there(self):
        entry = self._external_entry(header="Authorization", header_value_prefix="Bearer ")
        self.assertEqual(self._external_fetch(entry).status, 200)
        [lines] = self.upstream_header_lines
        self.assertEqual(
            [value for name, value in lines if name.lower() == "authorization"], [f"Bearer {self.EXTERNAL_KEY}"]
        )
        self.assertNotIn("broker-token", repr(lines))

    def test_an_external_fetch_refuses_an_authorization_value_before_a_connect(self):
        entry = self._external_entry()
        with self.assertRaises(ValueError):
            self._external_fetch(entry, authorization=self.relay.authorization_header())
        self.assertEqual(self.upstream_requests, [])
        # No connect: the connection of the seam did not connect, and the
        # fake upstream accepted no connection. The first count is exact at
        # this line; the count of the upstream can only be late.
        self.assertEqual(self.relay.external_entries, [entry])
        self.assertEqual(self.relay.external_connects, 0)
        self.assertEqual(self.upstream_connections, 0)

    def test_a_google_fetch_goes_through_the_tunnel_and_a_no_proxy_host_goes_direct(self):
        # ONE test of its own for the Proof part of the design: with
        # HTTPS_PROXY set, a call to a Google host asks the proxy for a tunnel
        # and opens no connection to the host itself, and a host of NO_PROXY
        # gets a direct connection and the proxy gets none. `connection` is
        # the real one of GoogleApiRelay here. The stand-in for the TLS
        # context leaves the socket plain, and the patch of
        # `socket.create_connection` sends the Google host to the fake upstream.
        proxy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(proxy.close)
        proxy.bind(("127.0.0.1", 0))
        proxy.listen()
        proxy_address = proxy.getsockname()
        proxy_connections = []
        proxy_requests = []

        def refuse_each_connection():
            # The fake proxy reads the header block of the tunnel request and
            # closes: it gives no tunnel, so no request can follow it.
            while True:
                try:
                    accepted, _ = proxy.accept()
                except OSError:
                    return  # the test closed the listener
                proxy_connections.append(accepted.getpeername())
                accepted.settimeout(5)
                received = b""
                try:
                    while b"\r\n\r\n" not in received:
                        chunk = accepted.recv(4096)
                        if not chunk:
                            break
                        received += chunk
                except OSError:
                    pass
                proxy_requests.append(received.decode("latin-1"))
                accepted.close()

        threading.Thread(target=refuse_each_connection, daemon=True).start()

        class PlainContext:
            verify_mode = ssl.CERT_REQUIRED
            check_hostname = True

            def wrap_socket(self, sock, server_hostname=None):
                return sock

        class GoogleWayRelay(credential_proxy.GoogleApiRelay):
            def authorization_header(self):
                return "Bearer broker-token"

        relay = GoogleWayRelay()
        relay._tls_context = PlainContext()
        upstream = ("127.0.0.1", self.upstream.server_address[1])
        google = ("container.googleapis.com", credential_proxy.API_RELAY_UPSTREAM_PORT)
        created = []
        real_create_connection = socket.create_connection

        def create_connection(address, *args, **kwargs):
            created.append(address)
            if address == google:
                return real_create_connection(upstream, *args, **kwargs)
            if address == proxy_address:
                return real_create_connection(address, *args, **kwargs)
            raise AssertionError("a connection to another address")

        url = f"http://127.0.0.1:{proxy_address[1]}"
        proxy_env = {"HTTPS_PROXY": url, "https_proxy": url}

        def google_fetch():
            return relay.fetch(
                google[0],
                "/mcp",
                relay.authorization_header(),
                body=b"{}",
                headers=(("Content-Type", credential_proxy.MCP_RELAY_CONTENT_TYPE),),
            )

        with mock.patch.dict(os.environ, proxy_env, clear=True), mock.patch.object(
            socket, "create_connection", side_effect=create_connection
        ):
            with self.assertRaises(OSError):
                google_fetch()
        # The one connection went to the proxy, which got the request for a
        # tunnel to the Google host with no credential, and the host got none.
        self.assertEqual(created, [proxy_address])
        self.assertEqual(len(proxy_connections), 1)
        [tunnel_request] = proxy_requests
        self.assertTrue(
            tunnel_request.startswith(f"CONNECT {google[0]}:{credential_proxy.API_RELAY_UPSTREAM_PORT} HTTP/1."),
            tunnel_request,
        )
        self.assertNotIn("authorization", tunnel_request.lower())
        self.assertNotIn("broker-token", tunnel_request)
        self.assertEqual(self.upstream_header_lines, [])

        created.clear()
        proxy_connections.clear()
        no_proxy_env = {**proxy_env, "NO_PROXY": ".googleapis.com", "no_proxy": ".googleapis.com"}
        with mock.patch.dict(os.environ, no_proxy_env, clear=True), mock.patch.object(
            socket, "create_connection", side_effect=create_connection
        ):
            response = google_fetch()
        self.assertEqual(response.status, 200)
        # The one connection went to the Google host, and the proxy got none.
        self.assertEqual(created, [google])
        self.assertEqual(proxy_connections, [])
        self.assertEqual(
            self.upstream_header_lines,
            [[
                ("Host", google[0]),
                ("Authorization", "Bearer broker-token"),
                ("Accept", "application/json"),
                ("Content-Type", "application/json"),
                ("Content-Length", "2"),
            ]],
        )

    def test_the_relays_external_connection_is_the_one_of_the_module_for_the_brokers_environment(self):
        relay = credential_proxy.GoogleApiRelay()
        entry = self._external_entry()
        with mock.patch.dict(os.environ, {}, clear=True):
            direct = relay.external_connection(entry)
            os.environ["HTTPS_PROXY"] = "http://proxy.corp.example:3128"
            tunnel = relay.external_connection(entry)
        self.assertIsInstance(direct, mcp_external_transport.CheckedConnection)
        self.assertEqual((direct.host, direct.port), ("mcp.example.com", mcp_policy.UPSTREAM_PORT))
        self.assertEqual((tunnel.host, tunnel.port), ("proxy.corp.example", 3128))
        for connection in (direct, tunnel):
            self.assertEqual(connection.timeout, credential_proxy.API_RELAY_CONNECT_TIMEOUT_S)
            # Its own context, which reads the CA bundle of the proxy (row 21
            # of the design), and not the context of the Google hosts.
            self.assertIs(connection._context, relay._external_tls_context)
            self.assertIsNot(connection._context, relay._tls_context)
            self.assertEqual(connection._context.minimum_version, ssl.TLSVersion.TLSv1_2)
        # An entry of the Google credential mode gets no external connection.
        with self.assertRaises(mcp_external_transport.NotExternalEntry):
            relay.external_connection(mcp_policy.server("gke"))


def _cluster(name, location="us-east4", project="p"):
    # The gke server's shape (captured on a dev install, names redacted): each
    # listed cluster is a JSON string, in content[].text and structuredContent.
    return json.dumps({"name": name, "location": location, "status": "RUNNING",
                       "selfLink": f"https://container.googleapis.com/v1/projects/{project}/locations/{location}/clusters/{name}"})


def _listing_reply(key, items):
    document = {key: items}
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
        "content": [{"type": "text", "text": json.dumps(document)}], "structuredContent": document}}).encode()



class NodeMetadataReplyTest(unittest.TestCase):
    """A gke reply carrying a cluster or a node pool loses its node metadata
    values, for every caller, and one the broker can't read is refused
    (container_metadata). Borrows McpRelayOverTheSocketTest's live relay."""

    _restore = staticmethod(McpRelayOverTheSocketTest._restore)
    _request = McpRelayOverTheSocketTest._request

    VALUE = "bm9kZS1tZXRhZGF0YQ"
    CLUSTER_NAME = "projects/p/locations/us-east4/clusters/c"
    CALLS = (
        ("get_cluster", {"name": CLUSTER_NAME}),
        ("get_node_pool", {"name": f"{CLUSTER_NAME}/nodePools/np"}),
        ("list_node_pools", {"parent": CLUSTER_NAME}),
        ("list_clusters", {"parent": "projects/p/locations/-"}),
        ("run_preflight_check", {"name": f"{CLUSTER_NAME}/nodePools/np"}),
    )

    def setUp(self):
        McpRelayOverTheSocketTest.setUp(self)

    def call(self, name, arguments):
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}

    def test_every_cluster_and_node_pool_tool_loses_the_values(self):
        pool = {"name": "np", "config": {"metadata": {"k": self.VALUE}}}
        cluster = json.dumps({"name": "c", "nodeConfig": {"metadata": {"k": self.VALUE}}, "nodePools": [pool],
                              "selfLink": f"https://container.googleapis.com/v1/{self.CLUSTER_NAME}"})
        document = {"clusters": [cluster], "nodePools": [pool]}
        self.reply["body"] = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps(document)}], "structuredContent": document}}).encode()
        relayed = 0
        for token in ("chat-token", "session-token", "shell-token"):
            for name, arguments in self.CALLS:
                with self.subTest(token=token, tool=name):
                    status, _, body = self._request(message=self.call(name, arguments), token=token)
                    if status == 403 or b"SECURITY_POLICY" in body:
                        continue
                    self.assertEqual(status, 200, body)
                    self.assertNotIn(self.VALUE.encode(), body)
                    self.assertIn(b"[REDACTED]", body)
                    relayed += 1
        self.assertGreaterEqual(relayed, len(self.CALLS))

    def test_an_unreadable_reply_is_refused(self):
        self.reply["body"] = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": f"metadata k={self.VALUE}"}]}}).encode()
        status, _, body = self._request(message=self.call("get_cluster", {"name": self.CLUSTER_NAME}))
        self.assertEqual(status, 502, body)
        self.assertNotIn(self.VALUE.encode(), body)

    def test_an_error_status_body_is_walked_and_a_plain_one_relayed(self):
        cluster = json.dumps({"name": "c", "nodeConfig": {"metadata": {"k": self.VALUE}}})
        self.reply["status"] = 500
        for body in (json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x", "data": json.loads(cluster)}}).encode(),
                     f"backend failed on {cluster}".encode()):
            with self.subTest(body=body[:30]):
                self.reply["body"] = body
                status, _, out = self._request(message=self.call("get_cluster", {"name": self.CLUSTER_NAME}))
                self.assertNotIn(self.VALUE.encode(), out)
        self.reply["body"] = b"upstream unavailable"
        status, _, out = self._request(message=self.call("get_cluster", {"name": self.CLUSTER_NAME}))
        self.assertEqual(b"upstream unavailable", out)

    def test_another_tools_reply_is_unchanged(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps({"metadata": {"k": "v"}})}]}}).encode()
        self.reply["body"] = body
        status, _, out = self._request(message=self.call("get_operation", {"name": "projects/p/locations/us-east4/operations/o"}))
        self.assertEqual((status, out), (200, body))


class ListingReplyTest(unittest.TestCase):
    """#7031: a gke listing's reply drops excluded clusters for the filtered callers.
    It borrows McpRelayOverTheSocketTest's live relay and helpers, not its tests."""

    _restore = staticmethod(McpRelayOverTheSocketTest._restore)
    _request = McpRelayOverTheSocketTest._request
    exclude = McpRelayOverTheSocketTest.exclude

    def setUp(self):
        McpRelayOverTheSocketTest.setUp(self)
        original = credential_proxy.LISTING_FILTERED_ROLES
        self.addCleanup(setattr, credential_proxy, "LISTING_FILTERED_ROLES", original)
        # The platform agent's MCP children call as chat: option A's set.
        credential_proxy.LISTING_FILTERED_ROLES = original | {credential_proxy.CALLER_ROLE_CHAT}

    def listed(self, body, key):
        result = json.loads(body)["result"]
        text = json.loads(result["content"][0]["text"])[key]
        structured = result["structuredContent"][key]
        return [json.loads(i)["name"] for i in text], [json.loads(i)["name"] for i in structured]

    def test_list_clusters_drops_an_excluded_cluster_in_both_places(self):
        self.exclude(("p", "us-east4", "scratch"))
        self.reply["body"] = _listing_reply("clusters", [_cluster("scratch"), _cluster("prod"), _cluster("scratch", "us-west1")])
        status, _, body = self._request(message=tools_call("list_clusters"))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.listed(body, "clusters"), (["prod", "scratch"], ["prod", "scratch"]))

    def test_list_operations_drops_operations_on_an_excluded_cluster(self):
        self.exclude(("p", "us-east4", "scratch"))
        ops = [json.dumps({"name": n, "targetLink": f"https://container.googleapis.com/v1/projects/p/locations/us-east4/clusters/{c}"})
               for n, c in (("op-1", "scratch"), ("op-2", "prod"),
                            ("op-3", "scratch/nodePools/default-pool"))]
        self.reply["body"] = _listing_reply("operations", ops)
        status, _, body = self._request(message=tools_call("list_operations"))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.listed(body, "operations"), (["op-2"], ["op-2"]))

    def test_an_unreadable_listing_is_refused_while_any_is_excluded(self):
        self.exclude(("p", "us-east4", "scratch"))
        for body in (
            b'{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"not json"}]}}',
            _listing_reply("clusters", [json.dumps({"name": "x"})]),
            # No recognised carrier: the list sits somewhere the filter doesn't read.
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"clusters": [_cluster("scratch")]}}).encode(),
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": []}}).encode(),
            # A carrier without the list key, in either place.
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                "content": [{"type": "text", "text": json.dumps({"items": [_cluster("scratch")]})}]}}).encode(),
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"items": [_cluster("scratch")]}}}).encode(),
        ):
            with self.subTest(body=body):
                self.reply["body"] = body
                status, _, _ = self._request(message=tools_call("list_clusters"))
                self.assertEqual(status, 502)

    def test_nothing_changes_with_nothing_excluded_or_for_an_unfiltered_caller(self):
        body = _listing_reply("clusters", [_cluster("scratch")])
        self.reply["body"] = body
        status, _, out = self._request(message=tools_call("list_clusters"))
        self.assertEqual((status, out), (200, body))
        credential_proxy.LISTING_FILTERED_ROLES = frozenset()
        self.exclude(("p", "us-east4", "scratch"))
        status, _, out = self._request(message=tools_call("list_clusters"))
        self.assertEqual((status, out), (200, body))


def _kcc_call(tool="get_k8s_resource", **arguments):
    arguments.setdefault("parent", "projects/p/locations/us-east4/clusters/prod")
    return {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


class ConfigConnectorReplyTest(unittest.TestCase):
    """#9196: the gke reads of Config Connector clusters and node pools carry no
    node metadata values. It borrows McpRelayOverTheSocketTest's live relay."""

    PLANTED = "planted-node-metadata-value"
    _restore = staticmethod(McpRelayOverTheSocketTest._restore)
    _request = McpRelayOverTheSocketTest._request
    _refused_rule = McpRelayOverTheSocketTest._refused_rule

    def setUp(self):
        McpRelayOverTheSocketTest.setUp(self)

    def _output_reply(self, output):
        return _listing_reply("output", output)

    def test_a_yaml_get_comes_back_with_the_values_replaced(self):
        cluster = ("apiVersion: container.cnrm.cloud.google.com/v1beta1\nkind: ContainerCluster\n"
                   "metadata:\n  name: c\nspec:\n  nodeConfig:\n    metadata:\n      k: " + self.PLANTED + "\n")
        self.reply["body"] = self._output_reply(cluster)
        status, _, body = self._request(message=_kcc_call(resourceType="containercluster", outputFormat="yaml"))
        self.assertEqual(status, 200, body)
        self.assertNotIn(self.PLANTED.encode(), body)
        result = json.loads(body)["result"]
        for output in (json.loads(result["content"][0]["text"])["output"], result["structuredContent"]["output"]):
            self.assertIn("k: '[REDACTED]'", output)
        self.assertEqual(len(self.upstream_requests), 1)

    def test_describe_and_custom_columns_never_reach_the_upstream(self):
        for message, rule in (
            (_kcc_call("describe_k8s_resource", resourceType="containernodepool", name="np"),
             config_connector_metadata.REFUSED_DESCRIBE[0]),
            (_kcc_call(resourceType="all", customColumns="X:.spec.nodeConfig.metadata"),
             config_connector_metadata.REFUSED_COLUMNS[0]),
        ):
            with self.subTest(message=message):
                status, _, body = self._request(message=message)
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["result"]["isError"])
                self.assertEqual(self._refused_rule(body), rule)
        self.assertEqual(self.upstream_requests, [])

    def test_a_reply_it_cant_vouch_for_is_refused(self):
        for output in ("NAME   STARTUP\nc      " + self.PLANTED + "\n",
                       "apiVersion: container.cnrm.cloud.google.com/v1beta1\nkind: ContainerCluster\nspec: [x"):
            with self.subTest(output=output):
                self.reply["body"] = self._output_reply(output)
                status, _, body = self._request(message=_kcc_call(resourceType="containercluster"))
                self.assertEqual(status, 502)
                self.assertNotIn(self.PLANTED.encode(), body)

    def test_a_mixed_listing_passes_when_the_kcc_section_has_the_printer_columns(self):
        listing = ("NAME        READY   STATUS    RESTARTS   AGE\n"
                   "pod/web-1   1/1     Running   0          1d\n"
                   "\n"
                   "NAME                                                AGE   READY   STATUS     STATUS AGE\n"
                   "containercluster.container.cnrm.cloud.google.com/c  5m    True    UpToDate   5m\n")
        body = self._output_reply(listing)
        self.reply["body"] = body
        status, _, out = self._request(message=_kcc_call(resourceType="all"))
        self.assertEqual(status, 200, out)
        self.assertEqual(json.loads(out)["result"]["structuredContent"]["output"], listing)

    def test_other_kinds_pass_byte_for_byte(self):
        body = self._output_reply("NAME   READY\nweb    1/1\n")
        self.reply["body"] = body
        status, _, out = self._request(message=_kcc_call(resourceType="pod"))
        self.assertEqual((status, out), (200, body))



if __name__ == "__main__":
    unittest.main()
