"""The broker's watcher routes, driven over a real socket.

A fake Google upstream answers the GKE describe and the Pub/Sub calls, and a
fake API server answers the Kubernetes reads, including a watch that streams
two events with a pause between them. `GoogleApiRelay.fetch` runs for real;
only the connections are pointed at the fakes and the token is fixed.
"""

import gzip
import http.client
import json
import os
import re
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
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
import mcp_external_transport
import mcp_policy
import scope_exclude
import scope_policy
import watcher_policy
from credential_proxy import CredentialProxyHandler, Policy

CALLER = "system:serviceaccount:kubeagents-system:kubeagents-platform-agent"
SUB = "projects/kagents-dev/subscriptions/platform-agent-drift-audit-sub"
CLUSTER = {
    "name": "fleet-a",
    "endpoint": "fleet-a.example.internal",
    "controlPlaneEndpointsConfig": {
        "dnsEndpointConfig": {"endpoint": "fleet-a.example.internal", "allowExternalTraffic": True}
    },
    # What clusters.get also returns, and the watcher route must not relay: a
    # client certificate and key where issuance is on, and fields no watcher reads.
    "masterAuth": {"clusterCaCertificate": "Q0EtUEVN", "clientCertificate": "Q0VSVA==", "clientKey": "S0VZ"},
    "nodePools": [{"name": "default-pool"}],
    "legacyAbac": {"enabled": True},
}
EVENT_GAP_S = 0.3
# What the fake API server answers a named Pod GET with: a Pod's whole
# ObjectMeta, which carries a client-side apply's manifest (env values
# included), other labels and annotations, and managedFields.
POD_METADATA_UPSTREAM = {
    "kind": "PartialObjectMetadata",
    "apiVersion": "meta.k8s.io/v1",
    "metadata": {
        "name": "web-0",
        "namespace": "default",
        "uid": "u-1",
        "labels": {"app": "web", "pod-template-hash": "6cfdb6b98b", "team": "payments"},
        "annotations": {
            "kubectl.kubernetes.io/last-applied-configuration": '{"spec":{"containers":[{"env":[{"name":"DB_PASSWORD","value":"hunter2"}]}]}}',
            "note": "x",
        },
        "managedFields": [{"manager": "kubectl", "fieldsV1": {"f:spec": {}}}],
        "ownerReferences": [
            {"apiVersion": "apps/v1", "kind": "StatefulSet", "name": "web", "uid": "u-2", "controller": True,
             "blockOwnerDeletion": True},
        ],
    },
}
POD_METADATA_PROJECTED = {
    "metadata": {"ownerReferences": [{"kind": "StatefulSet", "name": "web", "controller": True}]},
}
# For the peer that stops reading its stream: the window the broker gives
# it, how long a test waits for the broker to act, the handler thread's
# logging settle after the close, and the API server's chunk, written until
# the broker closes its side.
SHORT_IDLE_S = 0.5
CLOSE_WAIT_S = 5
TCP_CLOSE_WAIT_S = 3.0
SETTLE_S = 0.5
UNREAD_STREAM_CHUNK = b"a" * (64 * 1024)
# Captured before any test points the seam at a fake.
REAL_K8S_CONNECTION = CredentialProxyHandler._watcher_k8s_connection


def _real_k8s_connection(host, ca_pem, relay=None):
    """The real connection builder, on a stand-in handler that holds only the relay.

    A DNS endpoint (an empty `ca_pem`) takes its TLS context from the relay.
    """
    handler = types.SimpleNamespace(api_relay=relay if relay is not None else credential_proxy.GoogleApiRelay())
    return REAL_K8S_CONNECTION(handler, host, ca_pem)


class WatcherRelayOverTheSocketTest(unittest.TestCase):
    def setUp(self):
        owner = self
        self.google_requests = []
        self.k8s_requests = []
        self.pod_status, self.pod_body = 200, json.dumps(POD_METADATA_UPSTREAM).encode()
        self.events_body = b'{"kind":"EventList","items":[]}'
        self.truncate_content_length = False
        self.slow_chunk_delay_s = 0.0
        self.stream_unread = False
        self.idle_watch = False
        self.idle_watch_closed = threading.Event()
        self.idle_watch_release = threading.Event()
        self.addCleanup(self.idle_watch_release.set)
        # The fake API server takes the request and closes with no status line.
        self.close_before_status = False

        class Google(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _answer(self, body):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                owner.google_requests.append(("GET", self.path, dict(self.headers), b""))
                if "/clusters/" in self.path:
                    self._answer(json.dumps(CLUSTER).encode())
                else:
                    self._answer(b'{"name":"' + SUB.encode() + b'"}')

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                owner.google_requests.append(("POST", self.path, dict(self.headers), self.rfile.read(length)))
                self._answer(b'{"receivedMessages":[]}')

            def log_message(self, *_):
                return

        class ApiServer(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802
                owner.k8s_requests.append((self.path, dict(self.headers)))
                if owner.close_before_status:
                    self.close_connection = True
                    return
                if owner.stream_unread:
                    # A stream wider than any socket buffer, for the peer
                    # that stops reading it: written until the broker
                    # closes its side of the upstream connection.
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        while True:
                            self.wfile.write(UNREAD_STREAM_CHUNK)
                            self.wfile.flush()
                    except OSError:
                        return
                if "watch=true" in self.path:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    if owner.idle_watch:
                        line = json.dumps({"type": "ADDED", "object": {"metadata": {"name": "e1"}}}).encode() + b"\n"
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                        self.wfile.flush()
                        poller = select.poll()
                        fd = self.connection.fileno()
                        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
                        while not owner.idle_watch_release.is_set():
                            ready = dict(poller.poll(50)).get(fd, 0)
                            if ready & (select.POLLHUP | select.POLLERR):
                                owner.idle_watch_closed.set()
                                return
                            if ready & select.POLLIN:
                                if not self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT):
                                    owner.idle_watch_closed.set()
                                    return
                        return
                    for name in ("e1", "e2"):
                        line = json.dumps({"type": "ADDED", "object": {"metadata": {"name": name}}}).encode() + b"\n"
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                        self.wfile.flush()
                        time.sleep(EVENT_GAP_S)
                    self.wfile.write(b"0\r\n\r\n")
                    return
                status, body = 200, owner.events_body
                if "/pods/" in self.path:
                    status, body = owner.pod_status, owner.pod_body
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if owner.truncate_content_length:
                    self.send_header("Content-Length", str(len(body) + 32))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if owner.slow_chunk_delay_s > 0:
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    half = max(1, len(body) // 2)
                    self.wfile.write(body[:half])
                    self.wfile.flush()
                    time.sleep(owner.slow_chunk_delay_s)
                    try:
                        self.wfile.write(body[half:])
                        self.wfile.flush()
                    except OSError:
                        return
                    return
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                return

        self.google = ThreadingHTTPServer(("127.0.0.1", 0), Google)
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), ApiServer)
        for server in (self.google, self.api):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        google_port, api_port = self.google.server_address[1], self.api.server_address[1]

        class FakeRelay(credential_proxy.GoogleApiRelay):
            def authorization_header(self):
                return "Bearer broker-token"

            def connection(self, host):
                return http.client.HTTPConnection("127.0.0.1", google_port, timeout=5)

        def fake_k8s_connection(handler, host, ca_pem):
            owner.k8s_hosts.append((host, ca_pem))
            return http.client.HTTPConnection("127.0.0.1", api_port, timeout=5)

        self.k8s_hosts = []
        for attribute in ("api_relay", "authenticator", "policy", "max_request_bytes",
                          "watcher_subscription", "watcher_endpoints", "_watcher_k8s_connection"):
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        CredentialProxyHandler.api_relay = FakeRelay()
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.watcher_subscription = SUB
        CredentialProxyHandler.watcher_endpoints = {}
        CredentialProxyHandler._watcher_k8s_connection = fake_k8s_connection

        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                "kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL,
                "kubeagents-credential-proxy-chat": credential_proxy.CALLER_ROLE_CHAT,
                "kubeagents-credential-proxy-watcher": credential_proxy.CALLER_ROLE_WATCHER,
            },
            allowed_callers=frozenset({CALLER}),
            api_host="10.0.0.1", api_port="443", ca_file="", token_file="/nonexistent", cache_seconds=0.0,
        )
        roles = {"shell-token": credential_proxy.CALLER_ROLE_SHELL,
                 "chat-token": credential_proxy.CALLER_ROLE_CHAT,
                 "watcher-token": credential_proxy.CALLER_ROLE_WATCHER}

        def fake_review(token):
            if token not in roles:
                raise credential_proxy.AuthenticationError("not our token")
            return credential_proxy.Principal(workload=CALLER, uid="sa-uid", role=roles[token])

        authenticator._review = fake_review
        CredentialProxyHandler.authenticator = authenticator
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

    def _request(self, method, path, token="watcher-token", body=None, headers=None, response_headers=None):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if response_headers is not None:
                response_headers.update(response.getheaders())
            return response.status, response.read()
        finally:
            connection.close()

    # -- Google -----------------------------------------------------------

    def test_a_pull_on_the_subscription_reaches_pubsub_on_the_brokers_credential(self):
        path = f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull?alt=json&prettyPrint=false"
        status, body = self._request("POST", path, body=b'{"maxMessages":10}')
        self.assertEqual(status, 200, body)
        [(method, upstream_path, headers, sent)] = self.google_requests
        self.assertEqual((method, upstream_path), ("POST", f"/v1/{SUB}:pull?alt=json&prettyPrint=false"))
        self.assertEqual(headers["Authorization"], "Bearer broker-token")
        self.assertEqual(sent, b'{"maxMessages":10}')

    def test_another_subscription_never_reaches_pubsub(self):
        other = "projects/kagents-dev/subscriptions/other"
        status, body = self._request("POST", f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{other}:pull", body=b"{}")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["rule"], watcher_policy.RULE_GCP_SUBSCRIPTION)
        self.assertEqual(self.google_requests, [])

    def test_a_content_length_that_is_not_a_number_is_400_not_413(self):
        path = f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.putrequest("POST", path)
            connection.putheader("Authorization", "Bearer watcher-token")
            connection.putheader("Content-Length", "abc")
            connection.endheaders()
            response = connection.getresponse()
            status, body = response.status, response.read()
        finally:
            connection.close()
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"], "invalid content length")
        self.assertEqual(self.google_requests, [])

    def _post_and_end(self, path, sent, announced, token="watcher-token", framing=None):
        """POST the bytes `sent` under a Content-Length of `announced`, then end the send side.

        `framing` gives the header lines for the body in place of that one Content-Length.
        Returns (status, reply body).
        """
        head = "\r\n".join((
            f"POST {path} HTTP/1.1", "Host: broker", f"Authorization: Bearer {token}",
            "Content-Type: application/json", *(framing or (f"Content-Length: {announced}",)),
        ))
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
            sock.sendall(head.encode("ascii") + b"\r\n\r\n" + sent)
            sock.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(sock)
            response.begin()
            return response.status, response.read()

    def test_a_post_body_shorter_than_its_content_length_is_400_and_is_not_forwarded(self):
        path = f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull"
        for name, sent in (
            ("no bytes", b""),
            ("bytes that are no JSON object", b'{"maxMessages": '),
            ("a complete JSON object", b'{"maxMessages":10}'),
        ):
            with self.subTest(name):
                with (
                    mock.patch.object(watcher_policy, "evaluate_gcp", wraps=watcher_policy.evaluate_gcp) as evaluate,
                    self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs,
                ):
                    status, body = self._post_and_end(path, sent, len(sent) + 100)
                evaluate.assert_not_called()
                self.assertEqual(status, 400, body)
                self.assertEqual(json.loads(body), {"error": "the request body did not arrive"})
                self.assertEqual(self.google_requests, [])
                rejected = [line for line in logs.output if "watcher gcp rejected request_id=" in line]
                self.assertEqual(len(rejected), 1, logs.output)
                self.assertTrue(rejected[0].endswith(" reason=body"), rejected[0])
                self.assertFalse(any("watcher gcp blocked" in line for line in logs.output), logs.output)

    def test_a_post_body_of_its_whole_content_length_is_forwarded_as_before(self):
        path = f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull"
        whole = b'{"maxMessages":10}'
        with mock.patch.object(watcher_policy, "evaluate_gcp", wraps=watcher_policy.evaluate_gcp) as evaluate:
            status, body = self._post_and_end(path, whole, len(whole))
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"receivedMessages": []})
        self.assertEqual(evaluate.call_count, 1)
        self.assertEqual(evaluate.call_args.args[3], whole)
        [(method, upstream_path, _, forwarded)] = self.google_requests
        self.assertEqual((method, upstream_path, forwarded), ("POST", f"/v1/{SUB}:pull", whole))

    def test_a_post_with_no_one_content_length_is_400_and_is_not_forwarded(self):
        path = f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull"
        whole = b'{"maxMessages":10}'
        chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(whole), whole)
        length = f"Content-Length: {len(whole)}"
        for name, framing, sent in (
            ("a Transfer-Encoding with no Content-Length", ("Transfer-Encoding: chunked",), chunked),
            ("a Transfer-Encoding with a Content-Length",
             ("Transfer-Encoding: chunked", f"Content-Length: {len(chunked)}"), chunked),
            ("two Content-Length values that disagree", (length, f"Content-Length: {len(whole) + 100}"), whole),
            ("a later Content-Length that is no number", (length, "Content-Length: abc"), whole),
        ):
            with self.subTest(name):
                with (
                    mock.patch.object(watcher_policy, "evaluate_gcp", wraps=watcher_policy.evaluate_gcp) as evaluate,
                    self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs,
                ):
                    status, body = self._post_and_end(path, sent, None, framing=framing)
                evaluate.assert_not_called()
                self.assertEqual(status, 400, body)
                self.assertEqual(json.loads(body), {"error": "the request body has no usable Content-Length"})
                self.assertEqual(self.google_requests, [])
                rejected = [line for line in logs.output if "watcher gcp rejected request_id=" in line]
                self.assertEqual(len(rejected), 1, logs.output)
                self.assertTrue(rejected[0].endswith(" reason=content-length"), rejected[0])

    def test_a_post_with_the_same_content_length_two_times_is_forwarded_as_before(self):
        path = f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull"
        whole = b'{"maxMessages":10}'
        length = f"Content-Length: {len(whole)}"
        status, body = self._post_and_end(path, whole, None, framing=(length, length))
        self.assertEqual(status, 200, body)
        [(method, _, _, forwarded)] = self.google_requests
        self.assertEqual((method, forwarded), ("POST", whole))

    def test_a_first_content_length_that_was_refused_before_keeps_its_answer_with_a_second_one(self):
        path = f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull"
        whole = b'{"maxMessages":10}'
        length = f"Content-Length: {len(whole)}"
        for name, first, expected_status, expected_error in (
            ("no number", "Content-Length: abc", 400, "invalid content length"),
            ("a negative number", "Content-Length: -1", 413, "request body too large"),
        ):
            with self.subTest(name):
                status, body = self._post_and_end(path, whole, None, framing=(first, length))
                self.assertEqual(status, expected_status, body)
                self.assertEqual(json.loads(body), {"error": expected_error})
                self.assertEqual(self.google_requests, [])

    def test_a_query_outside_the_cloud_relays_shape_or_cap_is_refused(self):
        base = "/v1/watcher/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
        for query in ("alt=json{", "alt=" + "j" * 9000):
            with self.subTest(query=query[:20]):
                status, _ = self._request("GET", f"{base}?{query}")
                self.assertEqual(status, 400)
        self.assertEqual(self.google_requests, [])

    def test_a_cluster_read_relays_only_the_fields_the_watchers_read(self):
        path = "/v1/watcher/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
        status, body = self._request("GET", path + "?alt=json&prettyPrint=false")
        self.assertEqual(status, 200, body)
        cluster = json.loads(body)
        self.assertEqual(cluster["masterAuth"], {"clusterCaCertificate": "Q0EtUEVN"})
        self.assertEqual(set(cluster), {"name", "endpoint", "controlPlaneEndpointsConfig", "masterAuth", "nodePools"})
        self.assertNotIn(b"S0VZ", body)
        [(_, upstream_path, _, _)] = self.google_requests
        self.assertEqual(
            upstream_path,
            "/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
            f"?alt=json&prettyPrint=false&fields={watcher_policy.GKE_CLUSTER_UPSTREAM_FIELDS}",
        )

    def test_a_query_key_beyond_alt_and_prettyprint_is_refused(self):
        path = "/v1/watcher/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a?key=x"
        status, _ = self._request("GET", path)
        self.assertEqual(status, 400)
        self.assertEqual(self.google_requests, [])

    def test_a_query_with_a_raw_semicolon_is_refused_and_an_encoded_one_is_forwarded(self):
        # `&` is the only separator of a query on this relay: no raw `;`.
        path = "/v1/watcher/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
        for query in ("alt=json;x=y", "prettyPrint=false;x=y", "alt=json&prettyPrint=false;alt=media", "alt=json;"):
            with self.subTest(query=query):
                status, body = self._request("GET", f"{path}?{query}")
                self.assertEqual(status, 400, body)
                self.assertEqual(json.loads(body)["code"], credential_proxy.API_RELAY_BAD_QUERY)
        self.assertEqual(self.google_requests, [])
        status, body = self._request("GET", f"{path}?alt=json%3Bx=y")
        self.assertEqual(status, 200, body)
        [(_, upstream_path, _, _)] = self.google_requests
        self.assertEqual(
            upstream_path,
            "/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
            f"?alt=json%3Bx=y&fields={watcher_policy.GKE_CLUSTER_UPSTREAM_FIELDS}",
        )

    def test_a_query_with_a_broken_percent_escape_is_refused(self):
        path = "/v1/watcher/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
        for query in ("alt=json%zz", "alt=json%", "alt=json%2"):
            with self.subTest(query=query):
                status, body = self._request("GET", f"{path}?{query}")
                self.assertEqual(status, 400, body)
                self.assertEqual(json.loads(body)["code"], credential_proxy.API_RELAY_BAD_QUERY)
        self.assertEqual(self.google_requests, [])

    # -- Kubernetes ----------------------------------------------------------

    def test_an_events_list_resolves_the_cluster_and_reads_it(self):
        status, body = self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?limit=500")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["kind"], "EventList")
        self.assertEqual(self.k8s_hosts, [("fleet-a.example.internal", "")])
        [(path, headers)] = self.k8s_requests
        self.assertEqual(path, "/api/v1/events?limit=500")
        self.assertEqual(headers["Authorization"], "Bearer broker-token")
        # The describe is remembered: a second read costs no GKE call.
        self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/configmaps/app")
        self.assertEqual(len(self.k8s_requests), 2)
        describe_paths = [p for _, p, _, _ in self.google_requests if "/clusters/" in p]
        self.assertEqual(
            describe_paths,
            [
                "/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
                f"?fields={watcher_policy.WATCHER_ENDPOINT_UPSTREAM_FIELDS}"
            ],
        )

    def test_an_excluded_cluster_is_refused_before_its_endpoint_or_api_is_reached(self):
        import os
        import tempfile

        import scope_exclude

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scope_file = os.path.join(directory.name, "scope.json")
        with open(scope_file, "w", encoding="utf-8") as stream:
            json.dump({"exclude": {"projects": [], "clusters": [
                {"projectId": "kagents-dev", "location": "us-east4", "clusterName": "fleet-a"}]}}, stream)
        original = CredentialProxyHandler.__dict__.get("exclusions")
        self.addCleanup(setattr, CredentialProxyHandler, "exclusions", original)
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(path=lambda: scope_file)
        for path in ("/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?limit=500",
                     "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"):
            with self.subTest(path=path):
                status, body = self._request("GET", path)
                self.assertEqual(status, 403, body)
                self.assertIn(scope_exclude.RULE_EXCLUDED_CLUSTER, json.loads(body)["message"])
        self.assertEqual(self.k8s_requests, [])
        self.assertEqual(sum("/clusters/" in p for _, p, _, _ in self.google_requests), 0)

    def test_a_watch_streams_each_event_as_it_arrives(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        connection.request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true",
                           headers={"Authorization": "Bearer watcher-token"})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        first = response.readline()
        arrived = time.monotonic()
        second = response.readline()
        self.assertEqual(json.loads(first)["object"]["metadata"]["name"], "e1")
        self.assertEqual(json.loads(second)["object"]["metadata"]["name"], "e2")
        # The first event reached the client before the second was written.
        self.assertGreaterEqual(time.monotonic() - arrived, EVENT_GAP_S * 0.5)
        connection.close()

    def test_a_watch_stream_says_it_will_close_and_ends_with_eof(self):
        # The one response of unknown length the credentialed handler writes:
        # no Content-Length, `Connection: close`, and the connection closed
        # after the body, so a keep-alive client knows where the stream ends.
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        connection.request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true",
                           headers={"Authorization": "Bearer watcher-token"})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual("close", (response.getheader("Connection") or "").lower())
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertIsNone(response.getheader("Transfer-Encoding"))
        # A close-delimited read returns only at EOF: the server closed, within
        # the client's timeout, or this raises.
        self.assertTrue(response.will_close)
        body = response.read()
        self.assertEqual(["e1", "e2"], [json.loads(line)["object"]["metadata"]["name"] for line in body.splitlines()])
        connection.close()

    def test_a_watcher_that_stops_reading_its_stream_is_logged_as_the_peers_stall_not_an_upstream_failure(self):
        # The request read deadline leaves KEEPALIVE_IDLE_SECONDS on the
        # socket for the whole request, so the relay's write to a watcher
        # that stops reading for the window ends with a TimeoutError. That
        # is the broker's own peer, not the API server: the line says so
        # and names the request, the upstream-failure line that names the
        # API server is not written, and the cached address stands.
        self.stream_unread = True
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", SHORT_IDLE_S):
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=CLOSE_WAIT_S) as unread:
                    unread.sendall(f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n\r\n".encode("ascii"))
                    deadline = time.monotonic() + CLOSE_WAIT_S
                    while not any("not read by the peer" in line for line in logs.output):
                        if time.monotonic() > deadline:
                            self.fail(f"the cut stream was not logged: {logs.output}")
                        time.sleep(0.1)
                time.sleep(SETTLE_S)  # the handler thread finishes logging after the close
        cut = [line for line in logs.output if "not read by the peer" in line]
        self.assertEqual(1, len(cut), logs.output)
        self.assertTrue(cut[0].startswith("WARNING:") and "type=TimeoutError" in cut[0], cut[0])
        self.assertIn("request_id=", cut[0])
        self.assertFalse(any("upstream failed" in line for line in logs.output), logs.output)
        self.assertFalse(any("Traceback" in line for line in logs.output), logs.output)
        self.assertTrue(any("watcher k8s forwarded" in line for line in logs.output), logs.output)
        self.assertIn(("kagents-dev", "us-east4", "fleet-a"), CredentialProxyHandler.watcher_endpoints)

    def _start_unix_broker(self):
        """Start the broker handler on a Unix domain socket, matching the
        shipped Envoy-fronted topology where POLLHUP signals a closed peer and
        a half-closed (SHUT_WR) peer does not trigger POLLHUP on Linux."""
        sock_dir = tempfile.mkdtemp(prefix="watcher-relay-")
        sock_path = os.path.join(sock_dir, "broker.sock")

        class _UnixBrokerServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        unix_server = _UnixBrokerServer(sock_path, CredentialProxyHandler)
        thread = threading.Thread(target=unix_server.serve_forever, daemon=True)
        thread.start()

        def _cleanup():
            unix_server.shutdown()
            unix_server.server_close()
            thread.join(timeout=2)
            for p in (sock_path,):
                if os.path.exists(p):
                    os.unlink(p)
            if os.path.isdir(sock_dir):
                os.rmdir(sock_dir)

        self.addCleanup(_cleanup)
        return sock_path

    def test_an_idle_watch_closes_promptly_when_the_downstream_watcher_disconnects(self):
        # When a watcher drops an idle watch stream on the Envoy Unix socket
        # (for example during a pod restart), the broker must detect POLLHUP on
        # the downstream socket and close the upstream API server connection
        # promptly rather than pinning the handler thread until
        # WATCHER_WATCH_READ_TIMEOUT_S.
        self.idle_watch = True
        sock_path = self._start_unix_broker()
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(10)
            sock.connect(sock_path)
            sock.sendall(
                f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n\r\n".encode()
            )
            rfile = sock.makefile("rb")
            status_line = rfile.readline()
            self.assertIn(b"200", status_line)
            while rfile.readline() not in (b"\r\n", b""):
                pass
            first = rfile.readline()
            self.assertEqual(json.loads(first)["object"]["metadata"]["name"], "e1")
            rfile.close()
            sock.close()
            self.assertTrue(
                self.idle_watch_closed.wait(timeout=CLOSE_WAIT_S),
                "broker did not close the upstream watch connection after downstream disconnect",
            )
            time.sleep(SETTLE_S)
        self.assertFalse(any("upstream failed" in line for line in logs.output), logs.output)
        self.assertFalse(any("upstream timeout" in line for line in logs.output), logs.output)
        self.assertIn(("kagents-dev", "us-east4", "fleet-a"), CredentialProxyHandler.watcher_endpoints)

    def test_an_idle_watch_over_tcp_closes_promptly_when_the_downstream_watcher_disconnects(self):
        # On real Linux TCP sockets, closing the peer sends TCP FIN, which
        # puts the broker socket in CLOSE_WAIT and delivers POLLIN | POLLRDHUP
        # rather than POLLHUP. The broker must still reap the idle watch
        # handler and close the upstream API server connection in < 3 s.
        self.idle_watch = True
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10)
            sock.sendall(
                f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n\r\n".encode()
            )
            rfile = sock.makefile("rb")
            status_line = rfile.readline()
            self.assertIn(b"200", status_line)
            while rfile.readline() not in (b"\r\n", b""):
                pass
            first = rfile.readline()
            self.assertEqual(json.loads(first)["object"]["metadata"]["name"], "e1")
            rfile.close()
            closed_at = time.monotonic()
            sock.close()
            reaped = self.idle_watch_closed.wait(timeout=TCP_CLOSE_WAIT_S)
            elapsed = time.monotonic() - closed_at
            self.assertTrue(
                reaped,
                f"broker did not close upstream TCP watch connection within {TCP_CLOSE_WAIT_S:.1f}s after peer FIN (waited {elapsed:.2f}s)",
            )
            time.sleep(SETTLE_S)
        self.assertFalse(any("upstream failed" in line for line in logs.output), logs.output)
        self.assertFalse(any("upstream timeout" in line for line in logs.output), logs.output)
        self.assertIn(("kagents-dev", "us-east4", "fleet-a"), CredentialProxyHandler.watcher_endpoints)

    def test_an_idle_watch_over_tcp_closes_promptly_without_pollrdhup_via_msg_peek(self):
        # On platforms where select.POLLRDHUP is unavailable (0), closing a
        # real TCP peer must still reap the idle watch via POLLIN + MSG_PEEK EOF.
        self.idle_watch = True
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        with mock.patch.object(credential_proxy, "WATCHER_TCP_POLLRDHUP", 0):
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10)
                sock.sendall(
                    f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n\r\n".encode()
                )
                rfile = sock.makefile("rb")
                status_line = rfile.readline()
                self.assertIn(b"200", status_line)
                while rfile.readline() not in (b"\r\n", b""):
                    pass
                first = rfile.readline()
                self.assertEqual(json.loads(first)["object"]["metadata"]["name"], "e1")
                rfile.close()
                closed_at = time.monotonic()
                sock.close()
                reaped = self.idle_watch_closed.wait(timeout=TCP_CLOSE_WAIT_S)
                elapsed = time.monotonic() - closed_at
                self.assertTrue(
                    reaped,
                    f"broker did not close upstream TCP watch via MSG_PEEK within {TCP_CLOSE_WAIT_S:.1f}s (waited {elapsed:.2f}s)",
                )
                time.sleep(SETTLE_S)
        self.assertFalse(any("upstream failed" in line for line in logs.output), logs.output)
        self.assertFalse(any("upstream timeout" in line for line in logs.output), logs.output)

    def test_an_active_watch_over_tcp_keeps_streaming_without_false_disconnects(self):
        # An active full-duplex HTTP/1.1 watch over a real loopback TCP socket
        # must deliver all events across multiple poll intervals without false
        # disconnects.
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        with mock.patch.object(credential_proxy, "WATCHER_WATCH_POLL_INTERVAL_S", EVENT_GAP_S / 4):
            with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
                sock.sendall(
                    f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n\r\n".encode()
                )
                rfile = sock.makefile("rb")
                try:
                    status_line = rfile.readline()
                    self.assertIn(b"200", status_line)
                    while rfile.readline() not in (b"\r\n", b""):
                        pass
                    body = rfile.read()
                finally:
                    rfile.close()
        self.assertEqual(
            ["e1", "e2"],
            [json.loads(line)["object"]["metadata"]["name"] for line in body.splitlines()],
        )

    def test_an_idle_watch_over_tcp_with_unread_client_bytes_still_streams(self):
        # Unexpected unread client bytes on a TCP watch socket must not be
        # mistaken for EOF (disconnect) and must not prevent subsequent events
        # from streaming cleanly.
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        with mock.patch.object(credential_proxy, "WATCHER_WATCH_POLL_INTERVAL_S", EVENT_GAP_S / 4):
            with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
                sock.sendall(
                    f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n\r\n".encode()
                )
                rfile = sock.makefile("rb")
                try:
                    status_line = rfile.readline()
                    self.assertIn(b"200", status_line)
                    while rfile.readline() not in (b"\r\n", b""):
                        pass
                    first = rfile.readline()
                    self.assertEqual(json.loads(first)["object"]["metadata"]["name"], "e1")
                    sock.sendall(b"X")
                    rest = rfile.read()
                finally:
                    rfile.close()
        self.assertEqual(
            ["e2"],
            [json.loads(line)["object"]["metadata"]["name"] for line in rest.splitlines()],
        )

    def test_a_half_closed_watch_client_keeps_streaming(self):
        # On the Envoy Unix socket, an HTTP/1.1 client that calls
        # shutdown(SHUT_WR) after sending GET is still reading the response;
        # _wait_for_watch_read must not treat EOF on the Unix client socket as
        # a disconnect and cut the watch stream.
        sock_path = self._start_unix_broker()
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        with mock.patch.object(credential_proxy, "WATCHER_WATCH_POLL_INTERVAL_S", EVENT_GAP_S / 4):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(10)
            try:
                sock.connect(sock_path)
                sock.sendall(
                    f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n\r\n".encode()
                )
                sock.shutdown(socket.SHUT_WR)
                rfile = sock.makefile("rb")
                try:
                    status_line = rfile.readline()
                    self.assertIn(b"200", status_line)
                    while rfile.readline() not in (b"\r\n", b""):
                        pass
                    body = rfile.read()
                finally:
                    rfile.close()
            finally:
                sock.close()
        self.assertEqual(
            ["e1", "e2"],
            [json.loads(line)["object"]["metadata"]["name"] for line in body.splitlines()],
        )

    def test_a_watch_keeps_streaming_across_idle_poll_timeouts(self):
        # An active watch whose idle gap exceeds WATCHER_WATCH_POLL_INTERVAL_S
        # wakes to poll the downstream socket, sees the peer is still connected,
        # and delivers the remaining chunked events cleanly.
        with mock.patch.object(credential_proxy, "WATCHER_WATCH_POLL_INTERVAL_S", EVENT_GAP_S / 4):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
            try:
                connection.request(
                    "GET",
                    "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true",
                    headers={"Authorization": "Bearer watcher-token"},
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                body = response.read()
                self.assertEqual(
                    ["e1", "e2"],
                    [json.loads(line)["object"]["metadata"]["name"] for line in body.splitlines()],
                )
            finally:
                connection.close()

    def test_an_idle_watch_honours_read_timeout_and_max_duration(self):
        # _wait_for_watch_read owns idle deadline enforcement in Python, so
        # both WATCHER_WATCH_READ_TIMEOUT_S (logs upstream timeout) and
        # WATCHER_WATCH_MAX_S (closes cleanly) must still cut an idle watch.
        path = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
        for label, overrides, expect_timeout_log in (
            (
                "read timeout",
                {"WATCHER_WATCH_POLL_INTERVAL_S": 0.05, "WATCHER_WATCH_READ_TIMEOUT_S": 0.15},
                True,
            ),
            (
                "max duration",
                {"WATCHER_WATCH_POLL_INTERVAL_S": 0.05, "WATCHER_WATCH_MAX_S": 0.15},
                False,
            ),
        ):
            with self.subTest(label):
                self.idle_watch = True
                self.idle_watch_closed.clear()
                with mock.patch.multiple(credential_proxy, **overrides):
                    with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
                        try:
                            connection.request("GET", path, headers={"Authorization": "Bearer watcher-token"})
                            response = connection.getresponse()
                            self.assertEqual(response.status, 200)
                            body = response.read()
                            self.assertEqual(
                                ["e1"],
                                [json.loads(line)["object"]["metadata"]["name"] for line in body.splitlines()],
                            )
                            self.assertTrue(self.idle_watch_closed.wait(timeout=CLOSE_WAIT_S))
                        finally:
                            connection.close()
                has_timeout = any("upstream timeout" in line for line in logs.output)
                self.assertEqual(has_timeout, expect_timeout_log, logs.output)

    def test_a_get_carrying_a_body_on_the_cloud_passthrough_announces_its_close(self):
        # The Cloud API passthrough writes its response without _json, and a
        # GET reads no body, so a GET that announces one leaves it unread:
        # the response must say `Connection: close` and the connection close
        # after it, or the body is read as the next request line.
        path = "/v1/watcher/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a?alt=json&prettyPrint=false"
        body = b'{"unread":true}'
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
            sock.sendall(
                f"GET {path} HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer watcher-token\r\n"
                f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            )
            response = http.client.HTTPResponse(sock)
            response.begin()
            relayed = response.read()
            self.assertEqual(200, response.status, relayed)
            self.assertEqual("close", (response.getheader("Connection") or "").lower(), response.getheaders())
            self.assertEqual(b"", sock.recv(1), "the connection stayed open")
        [(method, upstream_path, _, _)] = self.google_requests
        self.assertEqual(
            (method, upstream_path),
            (
                "GET",
                "/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
                f"?alt=json&prettyPrint=false&fields={watcher_policy.GKE_CLUSTER_UPSTREAM_FIELDS}",
            ),
        )

    def test_secrets_writes_and_other_lists_never_reach_the_api_server(self):
        for method, path in (
            ("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/secrets/db"),
            ("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/pods"),
            ("POST", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/pods"),
        ):
            with self.subTest(method=method, path=path):
                status, _ = self._request(method, path, body=b"{}" if method == "POST" else None)
                self.assertEqual(status, 403)
        self.assertEqual(self.k8s_requests, [])

    def test_a_count_list_reaches_the_api_server_only_with_the_metadata_accept_it_forwards(self):
        metadata = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
        status, body = self._request(
            "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/apis/apps/v1/deployments?limit=1", headers={"Accept": metadata}
        )
        self.assertEqual(status, 200, body)
        [(path, headers)] = self.k8s_requests
        self.assertEqual(path, "/apis/apps/v1/deployments?limit=1")
        self.assertEqual(headers["Accept"], metadata)
        # The policy reads the Accept the broker forwards, so an Accept the
        # forwarding shape drops (too long) is evaluated as absent: refused,
        # not relayed as a list whose one item comes back whole. The over-long
        # one is metadata-only on every range, so the policy on its own admits
        # it; only the coupling to the forwarded value refuses it, which is
        # what a policy reading the raw header would get wrong.
        overlong = ",".join([metadata] * 5)
        self.assertTrue(watcher_policy.accepts_metadata_only(overlong))
        self.assertFalse(credential_proxy.WATCHER_K8S_ACCEPT_SHAPE.match(overlong))
        for accept in (None, "application/json", metadata + ",application/json", overlong):
            with self.subTest(accept=accept):
                status, body = self._request(
                    "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/apis/apps/v1/deployments?limit=1",
                    headers={"Accept": accept} if accept else None,
                )
                self.assertEqual(status, 403, body)
                self.assertIn(watcher_policy.RULE_K8S_ACCEPT, json.loads(body)["message"])
        status, _ = self._request(
            "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/apis/apps/v1/deployments?limit=2", headers={"Accept": metadata}
        )
        self.assertEqual(status, 403)
        self.assertEqual(len(self.k8s_requests), 1)

    def test_a_named_pod_reaches_the_api_server_only_as_metadata(self):
        # The event watcher's owner lookup. The broker forwards the Accept the
        # policy read, so the API server answers with the Pod's ObjectMeta.
        metadata = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
        status, body = self._request(
            "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/pods/web-0",
            headers={"Accept": metadata},
        )
        self.assertEqual(status, 200, body)
        [(path, headers)] = self.k8s_requests
        self.assertEqual(path, "/api/v1/namespaces/default/pods/web-0")
        self.assertEqual(headers["Accept"], metadata)
        # Only the projection leaves the broker: no annotation (the
        # last-applied manifest and its env value among them), no other label,
        # no managedFields.
        self.assertEqual(json.loads(body), POD_METADATA_PROJECTED)
        self.assertNotIn(b"hunter2", body)
        self.assertNotIn(b"managedFields", body)
        self.k8s_requests.clear()
        for accept in (None, "application/json", metadata + ",application/json"):
            with self.subTest(accept=accept):
                status, body = self._request(
                    "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/pods/web-0",
                    headers={"Accept": accept} if accept else None,
                )
                self.assertEqual(status, 403, body)
                self.assertIn(watcher_policy.RULE_K8S_ACCEPT, json.loads(body)["message"])
        self.assertEqual(self.k8s_requests, [])

    def _pod_metadata(self, response_headers=None):
        return self._request(
            "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/pods/web-0",
            headers={"Accept": "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"},
            response_headers=response_headers,
        )

    def test_a_projected_pod_answer_carries_its_length(self):
        # Framed by length, so it ends where the body ends under HTTP/1.1
        # keep-alive as well as under a close.
        response_headers = {}
        status, body = self._pod_metadata(response_headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(response_headers.get("Content-Length"), str(len(body)))

    def test_a_pod_read_that_carries_a_body_closes_with_its_answer(self):
        # The route reads no body on a GET, so the answer says it closes,
        # and the unread bytes are never parsed as a next request.
        response_headers = {}
        status, body = self._request(
            "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/pods/web-0",
            body=b"{}",
            headers={"Accept": "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"},
            response_headers=response_headers,
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(response_headers.get("Connection"), "close")
        response_headers.clear()
        self._pod_metadata(response_headers)
        self.assertNotEqual(response_headers.get("Connection"), "close")

    def test_a_pod_answer_the_broker_cannot_project_is_refused_not_relayed(self):
        # A 200 that is not a PartialObjectMetadata (a full Pod, should the
        # server ignore the Accept) and an answer past the size cap are each a
        # 502 with none of the upstream body.
        full_pod = json.dumps({"kind": "Pod", "metadata": POD_METADATA_UPSTREAM["metadata"], "spec": {}}).encode()
        oversize = json.dumps(dict(POD_METADATA_UPSTREAM, pad="x" * credential_proxy.WATCHER_POD_METADATA_MAX_BYTES)).encode()
        # An error answer past the cap is refused too, not relayed cut short.
        for name, status_code, upstream in (
            ("full pod", 200, full_pod), ("not json", 200, b"not json"), ("oversize", 200, oversize),
            ("oversize error", 500, oversize),
        ):
            with self.subTest(name):
                self.pod_status, self.pod_body = status_code, upstream
                status, body = self._pod_metadata()
                self.assertEqual(status, 502, body)
                self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNRELAYABLE")
                self.assertNotIn(b"hunter2", body)

    def test_a_pod_read_the_api_server_refuses_is_relayed_as_its_status(self):
        status_body = b'{"kind":"Status","apiVersion":"v1","status":"Failure","reason":"NotFound","code":404}'
        self.pod_status, self.pod_body = 404, status_body
        status, body = self._pod_metadata()
        self.assertEqual(status, 404)
        self.assertEqual(body, status_body)

    def test_a_refusal_is_a_kubernetes_status_naming_the_rule(self):
        # client-go turns this into a StatusError with the message verbatim, so
        # the drift join's lookup error says which rule refused the read.
        status, body = self._request(
            "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/nodes/node-1"
        )
        self.assertEqual(status, 403)
        refusal = json.loads(body)
        self.assertEqual(
            (refusal["kind"], refusal["apiVersion"], refusal["status"], refusal["reason"], refusal["code"]),
            ("Status", "v1", "Failure", "Forbidden", 403),
        )
        self.assertIn(f"SECURITY_POLICY_BLOCKED ({watcher_policy.RULE_K8S_KIND})", refusal["message"])
        self.assertEqual(refusal["details"]["causes"][0]["message"], watcher_policy.RULE_K8S_KIND)
        self.assertEqual(self.k8s_requests, [])

    def test_a_query_outside_the_relay_shape_is_400(self):
        # `{` is a byte http.client sends but the relay's query shape refuses.
        status, _ = self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?labelSelector={")
        self.assertEqual(status, 400)
        self.assertEqual(self.k8s_requests, [])

    def test_a_k8s_query_with_a_raw_semicolon_is_400_and_an_encoded_one_is_forwarded(self):
        # `&` is the only separator of a query on this route: no raw `;`.
        events = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events"
        named = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/configmaps/app"
        for path in (
            f"{events}?limit=500;x=y",
            f"{events}?limit=500&timeoutSeconds=5;x=y",
            f"{events}?fieldSelector=reason%3Da;x=y",
            f"{named}?resourceVersion=0;x=y",
        ):
            with self.subTest(path=path):
                status, body = self._request("GET", path)
                self.assertEqual(status, 400, body)
                self.assertEqual(json.loads(body)["code"], credential_proxy.API_RELAY_BAD_QUERY)
        self.assertEqual(self.k8s_requests, [])
        status, body = self._request("GET", f"{events}?fieldSelector=reason%3Da%3Bb&limit=500")
        self.assertEqual(status, 200, body)
        [(upstream_path, _)] = self.k8s_requests
        self.assertEqual(upstream_path, "/api/v1/events?fieldSelector=reason%3Da%3Bb&limit=500")

    def test_a_k8s_query_with_a_broken_percent_escape_is_400(self):
        events = "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events"
        for query in ("limit=500%zz", "limit=500%", "limit=500&timeoutSeconds=5%2"):
            with self.subTest(query=query):
                status, body = self._request("GET", f"{events}?{query}")
                self.assertEqual(status, 400, body)
                self.assertEqual(json.loads(body)["code"], credential_proxy.API_RELAY_BAD_QUERY)
        self.assertEqual(self.k8s_requests, [])

    def test_a_failed_connect_forgets_the_cached_address(self):
        self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertIn(("kagents-dev", "us-east4", "fleet-a"), CredentialProxyHandler.watcher_endpoints)
        original = CredentialProxyHandler._watcher_k8s_connection

        def refused(handler, host, ca_pem):
            return http.client.HTTPConnection("127.0.0.1", 1, timeout=2)

        CredentialProxyHandler._watcher_k8s_connection = refused
        try:
            status, _ = self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        finally:
            CredentialProxyHandler._watcher_k8s_connection = original
        self.assertEqual(status, 502)
        self.assertNotIn(("kagents-dev", "us-east4", "fleet-a"), CredentialProxyHandler.watcher_endpoints)

    def test_a_read_that_fails_after_the_status_line_keeps_the_cached_address(self):
        # The status line proves the cached host and CA reached the API
        # server: a buffered Pod read cut mid-body is a 502, and the next
        # request reuses the address with no new GKE describe.
        key = ("kagents-dev", "us-east4", "fleet-a")
        self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertIn(key, CredentialProxyHandler.watcher_endpoints)
        describes = sum("/clusters/" in p for _, p, _, _ in self.google_requests)
        # The status line comes over the socket; the broker's bounded body
        # read then resets. The test's own client reads with read() and is
        # left alone.
        real_read1 = http.client.HTTPResponse.read1

        def reset_mid_body(response, amt=None):
            if amt == credential_proxy.API_RELAY_READ_CHUNK_BYTES:
                raise ConnectionResetError("reset mid-body")
            return real_read1(response, amt)

        with mock.patch.object(http.client.HTTPResponse, "read1", reset_mid_body):
            status, body = self._pod_metadata()
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNAVAILABLE")
        self.assertIn(key, CredentialProxyHandler.watcher_endpoints)
        status, _ = self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertEqual(status, 200)
        self.assertEqual(sum("/clusters/" in p for _, p, _, _ in self.google_requests), describes)

    def test_a_non_watch_k8s_read_over_the_size_cap_is_refused_502(self):
        small_cap = 1024
        self.events_body = b'{"kind":"EventList","pad":"' + (b"x" * small_cap) + b'"}'
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_RESPONSE_BYTES", small_cap):
            status, body = self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?limit=500")
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNRELAYABLE")

    def test_a_non_watch_k8s_read_past_the_total_deadline_is_refused_504(self):
        self.slow_chunk_delay_s = 0.4
        with mock.patch.object(credential_proxy, "API_RELAY_DEADLINE_S", 0.15):
            status, body = self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?limit=500")
        self.assertEqual(status, 504, body)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_TIMEOUT")

    def test_a_watch_whose_connect_used_up_the_deadline_is_refused_504(self):
        # The connect holds the tunnel request to the proxy. A watch arms no
        # total deadline on its reads, so the time is checked after the connect.
        # The endpoint is cached, so no describe runs: the describe has a
        # deadline of its own, and this test is for the connect to the cluster.
        key = ("kagents-dev", "us-east4", "fleet-a")
        CredentialProxyHandler.watcher_endpoints[key] = (time.monotonic() + 300, "fleet-a.example.internal", "")
        with mock.patch.object(credential_proxy, "API_RELAY_DEADLINE_S", 0):
            status, body = self._request(
                "GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?watch=true"
            )
        self.assertEqual(status, 504, body)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_TIMEOUT")
        # The connect was made, and no request followed it.
        self.assertEqual(self.k8s_hosts, [("fleet-a.example.internal", "")])
        self.assertEqual(self.google_requests, [])
        self.assertEqual(self.k8s_requests, [])

    def test_a_truncated_content_length_k8s_response_is_refused_502(self):
        self.truncate_content_length = True
        for path, headers in (
            ("/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events?limit=500", None),
            (
                "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/pods/web-0",
                {"Accept": "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"},
            ),
        ):
            with self.subTest(path=path):
                status, body = self._request("GET", path, headers=headers)
                self.assertEqual(status, 502, body)
                self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNAVAILABLE")

    def test_an_api_server_that_closes_before_its_status_line_is_forgotten(self):
        # The lower edge of the rule above: with no status line, nothing
        # proves the cached address, so it is forgotten as on a failed connect.
        key = ("kagents-dev", "us-east4", "fleet-a")
        self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertIn(key, CredentialProxyHandler.watcher_endpoints)
        self.close_before_status = True
        status, body = self._pod_metadata()
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNAVAILABLE")
        self.assertNotIn(key, CredentialProxyHandler.watcher_endpoints)

    def test_a_cached_ca_that_will_not_load_is_answered_and_forgotten(self):
        # The real connection builder, so the TLS context is built from the
        # cached CA and fails to load it.
        key = ("kagents-dev", "us-east4", "fleet-a")
        CredentialProxyHandler.watcher_endpoints[key] = (time.monotonic() + 300, "10.0.0.9", "not a certificate")
        CredentialProxyHandler._watcher_k8s_connection = REAL_K8S_CONNECTION
        status, body = self._request("GET", "/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], "UPSTREAM_UNAVAILABLE")
        self.assertNotIn(key, CredentialProxyHandler.watcher_endpoints)

    def test_both_routes_log_the_caller_before_the_decision(self):
        # The broker calls on its own credential, so this line is the only
        # record of which ServiceAccount presented the watcher token.
        # The whole target too: the object read is what the line is for.
        for path, target in (
            ("/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/configmaps/app",
             "kagents-dev/us-east4/fleet-a/api/v1/namespaces/default/configmaps/app"),
            (f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}", f"pubsub.googleapis.com/v1/{SUB}"),
        ):
            with self.subTest(path=path):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    self._request("GET", path)
                self.assertTrue(
                    any("principal=" in line and CALLER in line and f"target={target}" in line for line in logs.output),
                    logs.output,
                )

    # -- who may call it ---------------------------------------------------

    def test_only_the_watcher_role_reaches_either_route(self):
        for token in ("chat-token", "shell-token"):
            for path in ("/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events",
                         f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}"):
                with self.subTest(token=token, path=path):
                    status, body = self._request("GET", path, token=token)
                    self.assertEqual(status, 403)
                    self.assertEqual(json.loads(body)["code"], "CALLER_ROLE_FORBIDDEN")
        self.assertEqual(self.google_requests, [])
        self.assertEqual(self.k8s_requests, [])


class ClusterAddressTest(unittest.TestCase):
    def test_the_same_choice_as_client_config_for_identity(self):
        import base64
        ca = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n").decode()
        address = credential_proxy.watcher_cluster_address
        self.assertEqual(address(CLUSTER), ("fleet-a.example.internal", ""))
        mirrored = {"endpoint": "d.example", "controlPlaneEndpointsConfig": {"dnsEndpointConfig": {"endpoint": "d.example"}}}
        self.assertEqual(address(mirrored), ("d.example", ""))
        ip = {"endpoint": "10.1.2.3", "masterAuth": {"clusterCaCertificate": ca},
              "controlPlaneEndpointsConfig": {"dnsEndpointConfig": {"endpoint": "d.example"}}}
        self.assertEqual(address(ip)[0], "10.1.2.3")
        self.assertIn("BEGIN CERTIFICATE", address(ip)[1])
        self.assertIsNone(address({"endpoint": "10.1.2.3"}))
        self.assertIsNone(address({}))




class WatcherAudienceTest(unittest.TestCase):
    """The watcher role is conferred by its own audience, and only after the chat split."""

    BASE = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
    }

    def build(self, **extra):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {**self.BASE, **extra}, clear=True):
            return credential_proxy.build_authenticator()

    def test_the_watcher_audience_confers_the_watcher_role(self):
        authenticator = self.build(
            CREDENTIAL_PROXY_CHAT_AUDIENCE="aud-chat",
            CREDENTIAL_PROXY_SESSION_AUDIENCE="aud-session",
            CREDENTIAL_PROXY_WATCHER_AUDIENCE="aud-watcher",
        )
        self.assertEqual(authenticator.audience_roles["aud-watcher"], credential_proxy.CALLER_ROLE_WATCHER)
        self.assertEqual(authenticator.audience_roles["aud-session"], credential_proxy.CALLER_ROLE_SESSION)

    def test_a_watcher_audience_equal_to_another_is_not_conferred(self):
        authenticator = self.build(
            CREDENTIAL_PROXY_CHAT_AUDIENCE="aud-chat", CREDENTIAL_PROXY_WATCHER_AUDIENCE="aud-chat"
        )
        self.assertEqual(authenticator.audience_roles["aud-chat"], credential_proxy.CALLER_ROLE_CHAT)


class HttpsProxyTunnelTest(unittest.TestCase):
    """Cloud API and watcher K8s relays honor HTTPS_PROXY / NO_PROXY via CONNECT tunnel."""

    def test_google_api_relay_tunnels_when_https_proxy_is_set(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.corp.example:3128"}, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            conn = relay.connection("container.googleapis.com")
        self.assertEqual(conn.host, "proxy.corp.example")
        self.assertEqual(conn.port, 3128)
        self.assertEqual(conn._tunnel_host, "container.googleapis.com")
        self.assertEqual(conn._tunnel_port, 443)
        self.assertIs(conn._context, relay._tls_context)
        self.assertEqual(conn._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(conn._context.check_hostname)
        self.assertFalse(any(k.lower() == "authorization" for k in conn._tunnel_headers))
        self.assertLessEqual({k.lower() for k in conn._tunnel_headers}, {"host"})

    def test_watcher_k8s_connection_tunnels_when_https_proxy_is_set(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.corp.example:3128"}, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            conn = _real_k8s_connection("fleet-a.example.internal", "", relay)
        # A DNS endpoint has no cluster CA: the context is the relay's own, not
        # a new one per request that would read SSL_CERT_FILE.
        self.assertIs(conn._context, relay._tls_context)
        self.assertEqual(conn.host, "proxy.corp.example")
        self.assertEqual(conn.port, 3128)
        self.assertEqual(conn._tunnel_host, "fleet-a.example.internal")
        self.assertEqual(conn._tunnel_port, 443)
        self.assertEqual(conn._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(conn._context.check_hostname)
        self.assertFalse(any(k.lower() == "authorization" for k in conn._tunnel_headers))
        self.assertLessEqual({k.lower() for k in conn._tunnel_headers}, {"host"})

    def test_the_proxy_variables_are_read_as_for_an_external_entry(self):
        # One reader for the broker (`mcp_external_transport.proxy_for`): the
        # upper-case form wins when the two differ, the lower-case form is read
        # when it is the only one, and a value with no scheme is refused.
        relay = credential_proxy.GoogleApiRelay()
        both = {"HTTPS_PROXY": "http://upper.example:3128", "https_proxy": "http://lower.example:8080"}
        with mock.patch.dict(os.environ, both, clear=True):
            conn = relay.connection("pubsub.googleapis.com")
        self.assertEqual((conn.host, conn.port), ("upper.example", 3128))
        self.assertEqual(conn._tunnel_host, "pubsub.googleapis.com")
        self.assertEqual(conn._tunnel_port, 443)
        self.assertIs(conn._context, relay._tls_context)
        with mock.patch.dict(os.environ, {"https_proxy": "http://lower.example:8080"}, clear=True):
            conn = relay.connection("pubsub.googleapis.com")
        self.assertEqual((conn.host, conn.port), ("lower.example", 8080))
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "lower.example:8080"}, clear=True):
            with self.assertRaises(mcp_external_transport.ProxyRefused):
                relay.connection("pubsub.googleapis.com")
        # The same answer as the module gives an external entry, for each case.
        for env in (both, {"https_proxy": "http://lower.example:8080"}, {"NO_PROXY": "*", **both}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True):
                conn = relay.connection("pubsub.googleapis.com")
                expected = mcp_external_transport.proxy_for("pubsub.googleapis.com", 443, os.environ)
                self.assertEqual(
                    (conn.host, conn.port) if getattr(conn, credential_proxy.API_RELAY_PROXIED_ATTR) else None,
                    expected,
                )

    def test_default_proxy_port_and_an_empty_lowercase_form_does_not_turn_the_proxy_off(self):
        relay = credential_proxy.GoogleApiRelay()
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.corp.example"}, clear=True):
            conn = relay.connection("container.googleapis.com")
        self.assertEqual(conn.host, "proxy.corp.example")
        self.assertEqual(conn.port, 80)
        self.assertEqual(conn._tunnel_host, "container.googleapis.com")
        self.assertEqual(conn._tunnel_port, 443)
        self.assertIs(conn._context, relay._tls_context)
        with mock.patch.dict(
            os.environ,
            {"HTTPS_PROXY": "http://proxy.corp.example:3128", "https_proxy": ""},
            clear=True,
        ):
            conn = relay.connection("container.googleapis.com")
        # The first form with a value wins: an empty one is not a value.
        self.assertEqual((conn.host, conn.port), ("proxy.corp.example", 3128))
        self.assertEqual(conn._tunnel_host, "container.googleapis.com")

    def test_direct_connection_when_https_proxy_is_unset(self):
        relay = credential_proxy.GoogleApiRelay()
        with mock.patch.dict(os.environ, {}, clear=True):
            api_conn = relay.connection("container.googleapis.com")
            k8s_conn = _real_k8s_connection("fleet-a.example.internal", "")
        self.assertEqual(api_conn.host, "container.googleapis.com")
        self.assertEqual(api_conn.port, 443)
        self.assertIsNone(api_conn._tunnel_host)
        self.assertIs(api_conn._context, relay._tls_context)
        self.assertEqual(k8s_conn.host, "fleet-a.example.internal")
        self.assertEqual(k8s_conn.port, 443)
        self.assertIsNone(k8s_conn._tunnel_host)

    def test_direct_connection_when_host_matches_no_proxy(self):
        relay = credential_proxy.GoogleApiRelay()
        for var_name in ("NO_PROXY", "no_proxy"):
            env = {
                "HTTPS_PROXY": "http://proxy.corp.example:3128",
                var_name: ".googleapis.com,10.0.0.0/8,*.example.internal,fd00::1,fd00:0:0:0::2,::1,fd01::/16",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                api_conn = relay.connection("container.googleapis.com")
                k8s_dns_conn = _real_k8s_connection("fleet-a.example.internal", "")
                k8s_cidr_conn = _real_k8s_connection("10.1.2.3", "")
                k8s_v6_bracket_conn = _real_k8s_connection("fd00::1", "")
                k8s_v6_expanded_conn = _real_k8s_connection("fd00::2", "")
                k8s_v6_loopback_conn = _real_k8s_connection("[::1]", "")
                k8s_v6_cidr_conn = _real_k8s_connection("fd01::42", "")
                non_matching_conn = relay.connection("notgoogleapis.com")
            for conn, expected_host in (
                (api_conn, "container.googleapis.com"),
                (k8s_dns_conn, "fleet-a.example.internal"),
                (k8s_cidr_conn, "10.1.2.3"),
                (k8s_v6_bracket_conn, "fd00::1"),
                (k8s_v6_expanded_conn, "fd00::2"),
                (k8s_v6_loopback_conn, "::1"),
                (k8s_v6_cidr_conn, "fd01::42"),
            ):
                with self.subTest(var_name=var_name, host=expected_host):
                    self.assertEqual(conn.host, expected_host)
                    self.assertEqual(conn.port, 443)
                    self.assertIsNone(conn._tunnel_host)
            self.assertEqual(non_matching_conn.host, "proxy.corp.example")
            self.assertEqual(non_matching_conn._tunnel_host, "notgoogleapis.com")
            # As in Go's httpproxy, which the gateway and kube-proxy use: an
            # entry with a dot in front names the subdomains and not the apex,
            # and brackets with no port are no address form.
            with mock.patch.dict(os.environ, env, clear=True):
                apex_conn = relay.connection("googleapis.com")
            self.assertEqual(apex_conn._tunnel_host, "googleapis.com")
            bracket_env = {"HTTPS_PROXY": "http://proxy.corp.example:3128", var_name: "[fd00::1]"}
            with mock.patch.dict(os.environ, bracket_env, clear=True):
                bracket_conn = _real_k8s_connection("fd00::1", "")
            self.assertEqual(bracket_conn.host, "proxy.corp.example")

        # "*" inside a comma-separated NO_PROXY list bypasses every host.
        with mock.patch.dict(
            os.environ,
            {"HTTPS_PROXY": "http://proxy.corp.example:3128", "NO_PROXY": "localhost,127.0.0.1,*"},
            clear=True,
        ):
            conn = relay.connection("container.googleapis.com")
        self.assertEqual(conn.host, "container.googleapis.com")
        self.assertIsNone(conn._tunnel_host)

    def test_no_proxy_port_qualifiers_must_match_target_port(self):
        relay = credential_proxy.GoogleApiRelay()
        # Mismatched or malformed port qualifiers must NOT bypass port 443.
        non_matching = (
            ("container.googleapis.com", "container.googleapis.com:8443"),
            ("container.googleapis.com", ".googleapis.com:8443"),
            ("10.1.2.3", "10.1.2.3:8080"),
            ("10.1.2.3", "10.1.2.3:garbage"),
            ("fd00::1", "[fd00::1]:8080"),
            ("fd00::1", "[fd00::1]garbage"),
            ("fd00::1", "[fd00::1]:99999"),
        )
        for target, no_proxy in non_matching:
            with self.subTest(mode="proxy", target=target, no_proxy=no_proxy):
                env = {"HTTPS_PROXY": "http://proxy.corp.example:3128", "NO_PROXY": no_proxy}
                with mock.patch.dict(os.environ, env, clear=True):
                    conn = relay.connection(target)
                self.assertEqual(conn.host, "proxy.corp.example")
                self.assertEqual(conn.port, 3128)
                self.assertTrue(getattr(conn, credential_proxy.API_RELAY_PROXIED_ATTR))

        # Matching :443 port qualifiers DO bypass port 443.
        matching = (
            ("container.googleapis.com", "container.googleapis.com:443"),
            ("container.googleapis.com", ".googleapis.com:443"),
            ("10.1.2.3", "10.1.2.3:443"),
            ("fd00::1", "[fd00::1]:443"),
        )
        for target, no_proxy in matching:
            with self.subTest(mode="direct", target=target, no_proxy=no_proxy):
                env = {"HTTPS_PROXY": "http://proxy.corp.example:3128", "NO_PROXY": no_proxy}
                with mock.patch.dict(os.environ, env, clear=True):
                    conn = relay.connection(target)
                self.assertEqual(conn.host, target)
                self.assertEqual(conn.port, 443)
                self.assertIsNone(conn._tunnel_host)
                self.assertFalse(getattr(conn, credential_proxy.API_RELAY_PROXIED_ATTR))

    def test_tunneled_ipv6_target_sends_bracketed_host_header(self):
        for target in ("fd00::1", "[fd00::1]"):
            with self.subTest(target=target):
                captured: list[bytes] = []
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                proxy_port = listener.getsockname()[1]

                def serve_once() -> None:
                    try:
                        client, _ = listener.accept()
                        with client:
                            client.settimeout(5.0)
                            buf = bytearray()
                            while b"\r\n\r\n" not in buf:
                                chunk = client.recv(4096)
                                if not chunk:
                                    break
                                buf.extend(chunk)
                            captured.append(bytes(buf))
                            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                    finally:
                        listener.close()

                thread = threading.Thread(target=serve_once, daemon=True)
                thread.start()
                with mock.patch.dict(
                    os.environ,
                    {"HTTPS_PROXY": f"http://127.0.0.1:{proxy_port}"},
                    clear=True,
                ):
                    conn = _real_k8s_connection(target, "")
                    try:
                        with self.assertRaises(OSError):
                            conn.connect()
                    finally:
                        conn.close()
                thread.join(timeout=5.0)
                self.assertEqual(len(captured), 1)
                head = captured[0].split(b"\r\n\r\n", 1)[0].decode("latin-1")
                lines = head.split("\r\n")
                self.assertTrue(lines[0].startswith("CONNECT [fd00::1]:443 HTTP/1."), lines[0])
                headers = {
                    line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip()
                    for line in lines[1:]
                    if ":" in line
                }
                self.assertEqual(headers.get("host"), "[fd00::1]:443")
                self.assertNotIn("authorization", headers)

    def test_a_proxy_url_in_a_form_the_broker_does_not_use_is_refused_without_the_url(self):
        relay = credential_proxy.GoogleApiRelay()
        for bad_proxy in (
            "http://",
            "http://proxy-url-must-not-log.example:notaport",
            "http://[deadbeef]:3128",
            "http://[::1::2]:3128",
            "https://proxy-url-must-not-log.example:443",
            "socks5://proxy-url-must-not-log.example:1080",
            # A user, a path, no scheme and port 0: no form of spec.proxy.httpsProxy.
            "http://user:pw-must-not-log@proxy-url-must-not-log.example:3128",
            "http://proxy-url-must-not-log.example:3128/path",
            "proxy-url-must-not-log.example:3128",
            "http://proxy-url-must-not-log.example:0",
        ):
            with self.subTest(proxy=bad_proxy):
                with mock.patch.dict(os.environ, {"HTTPS_PROXY": bad_proxy}, clear=True):
                    with self.assertRaises(mcp_external_transport.ProxyRefused) as ctx:
                        relay.connection("container.googleapis.com")
                    with self.assertRaises(mcp_external_transport.ProxyRefused):
                        _real_k8s_connection("fleet-a.example.internal", "", relay)
                    self.assertIsInstance(ctx.exception, OSError)
                    self.assertNotIn("proxy-url-must-not-log.example", str(ctx.exception))
                    self.assertNotIn("pw-must-not-log", str(ctx.exception))
                    self.assertNotIn("deadbeef", str(ctx.exception))

    def test_tls_inspection_exempt_pattern_tracks_host_universe_domain(self):
        self.assertEqual(
            credential_proxy._tls_inspection_exempt_pattern("container.googleapis.com"),
            "*.googleapis.com",
        )
        self.assertEqual(
            credential_proxy._tls_inspection_exempt_pattern("container.s3nsapis.fr"),
            "*.s3nsapis.fr",
        )
        self.assertEqual(
            credential_proxy._tls_inspection_exempt_pattern("monitoring.apis-tpczero.goog."),
            "*.apis-tpczero.goog",
        )
        # A GKE DNS endpoint has two labels in front of the suffix: the text
        # names the wildcard that the field text and the upgrade table name.
        for host in (DNS_ENDPOINT_HOST, "GKE-0123abcd-1.europe-west1.gke.goog.", "gke.goog"):
            with self.subTest(host=host):
                self.assertEqual(credential_proxy._tls_inspection_exempt_pattern(host), "*.gke.goog")
        # A look-alike suffix is not the known one.
        self.assertEqual(
            credential_proxy._tls_inspection_exempt_pattern("a.b.notgke.goog"), "*.b.notgke.goog"
        )


OPENSSL = shutil.which("openssl")
# The host of an external MCP entry of no vendor.
EXTERNAL_MCP_HOST = "mcp.example.com"
# A fleet cluster reached by its DNS endpoint: the describe gives no cluster CA.
DNS_ENDPOINT_HOST = "gke-0123abcd-123456789012.us-east4.gke.goog"


def _make_host_pki(root: Path, *, san_dns: str, ca_cn: str = "test resigning proxy CA") -> tuple[Path, Path, Path]:
    """Generate a throwaway CA and server cert for `san_dns` using openssl."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", "ca.key", "-out", "ca.crt", "-subj", f"/CN={ca_cn}",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "subjectKeyIdentifier=hash",
            "-addext", "authorityKeyIdentifier=keyid:always",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    (root / "leaf.ext").write_text(
        f"subjectAltName=DNS:{san_dns}\n"
        "basicConstraints=CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "authorityKeyIdentifier=keyid\n"
        "subjectKeyIdentifier=hash\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            OPENSSL, "req", "-new", "-newkey", "rsa:2048", "-nodes",
            "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", f"/CN={san_dns}",
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            OPENSSL, "x509", "-req", "-in", "leaf.csr",
            "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
            "-days", "2", "-out", "leaf.crt", "-extfile", "leaf.ext",
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return root / "ca.crt", root / "leaf.crt", root / "leaf.key"


class _ResigningConnectProxy:
    """Minimal loopback HTTP CONNECT proxy that terminates TLS with a given cert."""

    def __init__(self, cert: Path, key: Path, *, response_body: bytes = b'{"clusters":[]}') -> None:
        self.connect_requests: list[tuple[str, dict[str, str]]] = []
        self.inner_requests: list[tuple[str, str, dict[str, str]]] = []
        self._lock = threading.Lock()
        self._response_body = response_body
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self._tls.load_cert_chain(str(cert), str(key))
        outer = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(5.0)
                raw = b""
                while b"\r\n\r\n" not in raw:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    raw += chunk
                head = raw.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
                lines = head.split("\r\n")
                request_line = lines[0]
                connect_headers: dict[str, str] = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        connect_headers[k.strip().lower()] = v.strip()
                with outer._lock:
                    outer.connect_requests.append((request_line, connect_headers))
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                try:
                    tls_sock = outer._tls.wrap_socket(self.request, server_side=True)
                except (ssl.SSLError, OSError):
                    return
                with tls_sock:
                    tls_sock.settimeout(5.0)
                    inner = b""
                    try:
                        while b"\r\n\r\n" not in inner:
                            chunk = tls_sock.recv(4096)
                            if not chunk:
                                return
                            inner += chunk
                    except (ssl.SSLError, OSError):
                        return
                    inner_lines = inner.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1").split("\r\n")
                    parts = inner_lines[0].split(" ")
                    method = parts[0] if len(parts) >= 1 else ""
                    target = parts[1] if len(parts) >= 2 else ""
                    inner_headers: dict[str, str] = {}
                    for line in inner_lines[1:]:
                        if ":" in line:
                            k, v = line.split(":", 1)
                            inner_headers[k.strip().lower()] = v.strip()
                    with outer._lock:
                        outer.inner_requests.append((method, target, inner_headers))
                    body = outer._response_body
                    reply = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\n".encode("ascii")
                        + b"Connection: close\r\n\r\n"
                        + body
                    )
                    tls_sock.sendall(reply)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@unittest.skipUnless(OPENSSL, "openssl is needed for loopback TLS proxy tests")
class GoogleApiRelayProxyTLSTest(unittest.TestCase):
    """Real CONNECT proxy + TLS verification for Cloud API and fleet K8s relays."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.proxy_ca, self.proxy_cert, self.proxy_key = _make_host_pki(
            root / "proxy-pki", san_dns="container.googleapis.com", ca_cn="corp resigning proxy CA"
        )
        # Combined bundle mimicking the operator's outbound-ca-trust init container.
        self.combined_bundle = root / "ca-bundle.pem"
        system_bundle = Path(credential_proxy.SYSTEM_CA_BUNDLE_PATH)
        system_pem = system_bundle.read_text(encoding="utf-8") if system_bundle.is_file() else ""
        self.combined_bundle.write_text(
            system_pem + "\n" + self.proxy_ca.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        self.proxy = _ResigningConnectProxy(self.proxy_cert, self.proxy_key)
        self.addCleanup(self.proxy.close)
        self.proxy_url = f"http://127.0.0.1:{self.proxy.port}"

        class _Broker(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._saved = [
            (name, name in CredentialProxyHandler.__dict__, CredentialProxyHandler.__dict__.get(name))
            for name in ("policy", "authenticator", "api_relay", "universe_domain", "max_request_bytes")
        ]
        self.addCleanup(self._restore_handler)

        class _Auth:
            def authenticate(self, authorization):
                return credential_proxy.Principal(workload=CALLER, role=credential_proxy.CALLER_ROLE_SHELL)

        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.authenticator = _Auth()
        CredentialProxyHandler.universe_domain = "googleapis.com"
        CredentialProxyHandler.max_request_bytes = 1 << 20
        self._broker = _Broker(("127.0.0.1", 0), CredentialProxyHandler)
        self._broker_port = self._broker.server_address[1]
        self._broker_thread = threading.Thread(target=self._broker.serve_forever, daemon=True)
        self._broker_thread.start()
        self.addCleanup(self._broker.server_close)
        self.addCleanup(self._broker.shutdown)

    def _restore_handler(self) -> None:
        for name, had, value in self._saved:
            if had:
                setattr(CredentialProxyHandler, name, value)
            elif name in CredentialProxyHandler.__dict__:
                delattr(CredentialProxyHandler, name)

    def _broker_get(self, path: str) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self._broker_port, timeout=10)
        try:
            conn.request("GET", path, headers={"Authorization": "Bearer caller-token"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
        finally:
            conn.close()

    def test_resigning_proxy_fails_with_clear_error_when_opt_in_unset(self):
        # Even when SSL_CERT_FILE and CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE carry
        # spec.proxy.caBundleRef, the Cloud API relay verifies against public
        # roots only and refuses a re-signing proxy with a clear error.
        env = {
            "HTTPS_PROXY": self.proxy_url,
            "SSL_CERT_FILE": str(self.combined_bundle),
            "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE": str(self.combined_bundle),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            relay.authorization_header = lambda: "Bearer broker-gcp-token"
            CredentialProxyHandler.api_relay = relay
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                status, body = self._broker_get(
                    "/v1/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/-/clusters"
                )
        self.assertEqual(status, 502, body)
        self.assertEqual(body["code"], credential_proxy.API_RELAY_TLS_VERIFY_FAILED_CODE)
        self.assertTrue(
            body["error"].startswith("TLS certificate verification for container.googleapis.com "),
            body["error"],
        )
        self.assertIn("*.googleapis.com", body["error"])
        self.assertIn("TLS inspection", body["error"])
        self.assertNotIn(str(self.proxy.port), body["error"])
        # Proxy saw CONNECT without Authorization, and never received the bearer token.
        self.assertEqual(len(self.proxy.connect_requests), 1)
        req_line, connect_headers = self.proxy.connect_requests[0]
        self.assertTrue(req_line.startswith("CONNECT container.googleapis.com:443 HTTP/1."), req_line)
        self.assertNotIn("authorization", connect_headers)
        self.assertEqual(self.proxy.inner_requests, [])
        # Proxy URL must never appear in broker logs.
        all_logs = "\n".join(logs.output)
        self.assertNotIn(self.proxy_url, all_logs)
        self.assertNotIn(f"127.0.0.1:{self.proxy.port}", all_logs)

    def test_resigning_proxy_succeeds_when_opt_in_set(self):
        env = {
            "HTTPS_PROXY": self.proxy_url,
            "SSL_CERT_FILE": str(self.combined_bundle),
            "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE": str(self.combined_bundle),
            credential_proxy.CLOUD_API_RELAY_CA_BUNDLE_ENV: str(self.combined_bundle),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            relay.authorization_header = lambda: "Bearer broker-gcp-token"
            CredentialProxyHandler.api_relay = relay
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                status, body = self._broker_get(
                    "/v1/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/-/clusters"
                )
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"clusters": []})
        self.assertEqual(len(self.proxy.connect_requests), 1)
        req_line, connect_headers = self.proxy.connect_requests[0]
        self.assertTrue(req_line.startswith("CONNECT container.googleapis.com:443 HTTP/1."), req_line)
        self.assertNotIn("authorization", connect_headers)
        self.assertEqual(len(self.proxy.inner_requests), 1)
        method, target, inner_headers = self.proxy.inner_requests[0]
        self.assertEqual(method, "GET")
        self.assertTrue(target.startswith("/v1/projects/kagents-dev/locations/-/clusters"))
        self.assertEqual(inner_headers.get("authorization"), "Bearer broker-gcp-token")
        all_logs = "\n".join(logs.output)
        self.assertNotIn(self.proxy_url, all_logs)
        self.assertNotIn(f"127.0.0.1:{self.proxy.port}", all_logs)

    def test_wrong_hostname_cert_through_proxy_still_fails_without_inspection_message(self):
        root = Path(self._tmp.name)
        wrong_ca, wrong_cert, wrong_key = _make_host_pki(
            root / "wrong-host-pki", san_dns="wrong.googleapis.com", ca_cn="opted in CA"
        )
        wrong_proxy = _ResigningConnectProxy(wrong_cert, wrong_key)
        self.addCleanup(wrong_proxy.close)
        env = {
            "HTTPS_PROXY": f"http://127.0.0.1:{wrong_proxy.port}",
            credential_proxy.CLOUD_API_RELAY_CA_BUNDLE_ENV: str(wrong_ca),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            relay.authorization_header = lambda: "Bearer broker-gcp-token"
            CredentialProxyHandler.api_relay = relay
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                status, body = self._broker_get(
                    "/v1/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/-/clusters"
                )
        self.assertEqual(status, 502, body)
        self.assertEqual(body["code"], "UPSTREAM_UNAVAILABLE")
        self.assertEqual(wrong_proxy.inner_requests, [])
        self.assertNotIn(f"127.0.0.1:{wrong_proxy.port}", "\n".join(logs.output))

    def test_watcher_k8s_relay_keeps_cluster_ca_inside_tunnel(self):
        root = Path(self._tmp.name)
        cluster_ca, cluster_cert, cluster_key = _make_host_pki(
            root / "cluster-pki", san_dns="fleet-a.example.internal", ca_cn="cluster CA"
        )
        cluster_ca_pem = cluster_ca.read_text(encoding="utf-8")

        # 1. A re-signing proxy presenting a cert signed by the proxy CA (even
        # when SSL_CERT_FILE and the Cloud API relay opt-in bundle trust it)
        # must be rejected because the K8s relay verifies against the cluster CA.
        resign_ca, resign_cert, resign_key = _make_host_pki(
            root / "k8s-resign-pki", san_dns="fleet-a.example.internal", ca_cn="proxy CA"
        )
        resign_proxy = _ResigningConnectProxy(resign_cert, resign_key)
        self.addCleanup(resign_proxy.close)
        env = {
            "HTTPS_PROXY": f"http://127.0.0.1:{resign_proxy.port}",
            "SSL_CERT_FILE": str(resign_ca),
            "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE": str(resign_ca),
            credential_proxy.CLOUD_API_RELAY_CA_BUNDLE_ENV: str(resign_ca),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            conn = _real_k8s_connection("fleet-a.example.internal", cluster_ca_pem)
            with self.assertRaises(ssl.SSLCertVerificationError):
                conn.connect()
            conn.close()
        self.assertEqual(len(resign_proxy.connect_requests), 1)
        self.assertNotIn("authorization", resign_proxy.connect_requests[0][1])
        self.assertEqual(resign_proxy.inner_requests, [])

        # 2. A tunnel reaching a server presenting the cluster's own CA cert succeeds.
        cluster_proxy = _ResigningConnectProxy(cluster_cert, cluster_key, response_body=b'{"kind":"EventList"}')
        self.addCleanup(cluster_proxy.close)
        env["HTTPS_PROXY"] = f"http://127.0.0.1:{cluster_proxy.port}"
        with mock.patch.dict(os.environ, env, clear=True):
            conn = _real_k8s_connection("fleet-a.example.internal", cluster_ca_pem)
            try:
                conn.request("GET", "/api/v1/events", headers={"Authorization": "Bearer k8s-token"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b'{"kind":"EventList"}')
            finally:
                conn.close()
        self.assertEqual(len(cluster_proxy.connect_requests), 1)
        self.assertNotIn("authorization", cluster_proxy.connect_requests[0][1])
        self.assertEqual(len(cluster_proxy.inner_requests), 1)

    def _arm_watcher_k8s_route(self, host: str) -> tuple[str, str, str]:
        """Point `/v1/k8s/` at a DNS endpoint (`host`, no cluster CA) for a watcher caller."""
        saved = [
            (name, name in CredentialProxyHandler.__dict__, CredentialProxyHandler.__dict__.get(name))
            for name in ("watcher_endpoints", "_watcher_k8s_connection")
        ]

        def restore() -> None:
            for name, had, value in saved:
                if had:
                    setattr(CredentialProxyHandler, name, value)
                elif name in CredentialProxyHandler.__dict__:
                    delattr(CredentialProxyHandler, name)

        self.addCleanup(restore)

        class _WatcherAuth:
            def authenticate(self, authorization):
                return credential_proxy.Principal(workload=CALLER, role=credential_proxy.CALLER_ROLE_WATCHER)

        key = ("kagents-dev", "us-east4", "fleet-a")
        CredentialProxyHandler.authenticator = _WatcherAuth()
        CredentialProxyHandler._watcher_k8s_connection = REAL_K8S_CONNECTION
        # The describe is cached with an empty CA: what a DNS endpoint resolves to.
        CredentialProxyHandler.watcher_endpoints = {key: (time.monotonic() + 300, host, "")}
        return key

    def _dns_endpoint_proxy(self) -> tuple["_ResigningConnectProxy", Path]:
        """A proxy that re-signs the DNS endpoint's certificate, and its CA file."""
        pki = Path(self._tmp.name) / "dns-endpoint-pki"
        proxy_ca, dns_cert, dns_key = _make_host_pki(pki, san_dns=DNS_ENDPOINT_HOST, ca_cn="corp resigning proxy CA")
        dns_proxy = _ResigningConnectProxy(dns_cert, dns_key, response_body=b'{"kind":"EventList"}')
        self.addCleanup(dns_proxy.close)
        return dns_proxy, proxy_ca

    def test_watcher_k8s_dns_endpoint_refuses_resigning_proxy_when_opt_in_unset(self):
        # A DNS endpoint has no cluster CA to pin, and the request carries the
        # broker's Google token. With SSL_CERT_FILE holding the proxy's CA and
        # the opt-in unset, the proxy that re-signs TLS is refused before any
        # request: the token never enters a tunnel the proxy can read.
        dns_proxy, proxy_ca = self._dns_endpoint_proxy()
        bundle = Path(self._tmp.name) / "dns-endpoint-bundle.pem"
        system_bundle = Path(credential_proxy.SYSTEM_CA_BUNDLE_PATH)
        system_pem = system_bundle.read_text(encoding="utf-8") if system_bundle.is_file() else ""
        bundle.write_text(system_pem + "\n" + proxy_ca.read_text(encoding="utf-8"), encoding="utf-8")
        proxy_url = f"http://127.0.0.1:{dns_proxy.port}"
        key = self._arm_watcher_k8s_route(DNS_ENDPOINT_HOST)
        env = {
            "HTTPS_PROXY": proxy_url,
            "SSL_CERT_FILE": str(bundle),
            "CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE": str(bundle),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            relay.authorization_header = lambda: "Bearer broker-gcp-token"
            CredentialProxyHandler.api_relay = relay
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                status, body = self._broker_get("/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertEqual(status, 502, body)
        # The clear error of the Cloud API relay, with the wildcard of this host.
        self.assertEqual(body["code"], credential_proxy.API_RELAY_TLS_VERIFY_FAILED_CODE)
        self.assertTrue(
            body["error"].startswith(f"TLS certificate verification for {DNS_ENDPOINT_HOST} "), body["error"]
        )
        self.assertIn("Exempt *.gke.goog from TLS inspection", body["error"])
        self.assertIn(credential_proxy.API_RELAY_OPT_IN_FIELD, body["error"])
        self.assertNotIn(str(dns_proxy.port), body["error"])
        self.assertEqual(len(dns_proxy.connect_requests), 1)
        req_line, connect_headers = dns_proxy.connect_requests[0]
        self.assertTrue(req_line.startswith(f"CONNECT {DNS_ENDPOINT_HOST}:443 HTTP/1."), req_line)
        self.assertNotIn("authorization", connect_headers)
        self.assertEqual(dns_proxy.inner_requests, [])
        self.assertNotIn(key, CredentialProxyHandler.watcher_endpoints)
        all_logs = "\n".join(logs.output)
        self.assertNotIn(proxy_url, all_logs)
        self.assertNotIn(f"127.0.0.1:{dns_proxy.port}", all_logs)
        self.assertNotIn("broker-gcp-token", all_logs)

    def test_watcher_k8s_dns_endpoint_succeeds_through_resigning_proxy_when_opt_in_set(self):
        dns_proxy, proxy_ca = self._dns_endpoint_proxy()
        self._arm_watcher_k8s_route(DNS_ENDPOINT_HOST)
        env = {
            "HTTPS_PROXY": f"http://127.0.0.1:{dns_proxy.port}",
            "SSL_CERT_FILE": str(proxy_ca),
            credential_proxy.CLOUD_API_RELAY_CA_BUNDLE_ENV: str(proxy_ca),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            relay.authorization_header = lambda: "Bearer broker-gcp-token"
            CredentialProxyHandler.api_relay = relay
            status, body = self._broker_get("/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"kind": "EventList"})
        self.assertEqual(len(dns_proxy.connect_requests), 1)
        self.assertNotIn("authorization", dns_proxy.connect_requests[0][1])
        [(method, target, inner_headers)] = dns_proxy.inner_requests
        self.assertEqual((method, target), ("GET", "/api/v1/events"))
        self.assertEqual(inner_headers.get("authorization"), "Bearer broker-gcp-token")

    def test_watcher_k8s_pinned_ca_behind_resigning_proxy_keeps_the_generic_failure(self):
        # An IP endpoint pins the cluster's CA. The opt-in is no remedy for it,
        # so the route does not answer with the text that names the opt-in.
        root = Path(self._tmp.name)
        cluster_ca, _, _ = _make_host_pki(root / "pinned-cluster-pki", san_dns=DNS_ENDPOINT_HOST, ca_cn="cluster CA")
        dns_proxy, _ = self._dns_endpoint_proxy()
        key = self._arm_watcher_k8s_route(DNS_ENDPOINT_HOST)
        CredentialProxyHandler.watcher_endpoints[key] = (
            time.monotonic() + 300, DNS_ENDPOINT_HOST, cluster_ca.read_text(encoding="utf-8"),
        )
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": f"http://127.0.0.1:{dns_proxy.port}"}, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            relay.authorization_header = lambda: "Bearer broker-gcp-token"
            CredentialProxyHandler.api_relay = relay
            status, body = self._broker_get("/v1/k8s/kagents-dev/us-east4/fleet-a/api/v1/events")
        self.assertEqual(status, 502, body)
        self.assertEqual(body["code"], "UPSTREAM_UNAVAILABLE")
        self.assertEqual(dns_proxy.inner_requests, [])

    def test_external_mcp_entry_trusts_the_proxy_bundle_and_a_google_host_does_not(self):
        # Row 21 of docs/designs/external-mcp-servers.md: an external entry
        # trusts spec.proxy.caBundleRef (SSL_CERT_FILE) with no opt-in, and its
        # call carries the vendor's key only. The same relay refuses the same
        # proxy for a host that gets the Google token.
        root = Path(self._tmp.name)
        vendor_ca, vendor_cert, vendor_key = _make_host_pki(
            root / "vendor-pki", san_dns=EXTERNAL_MCP_HOST, ca_cn="corp resigning proxy CA"
        )
        vendor_proxy = _ResigningConnectProxy(vendor_cert, vendor_key, response_body=b"{}")
        self.addCleanup(vendor_proxy.close)
        entry = mcp_policy.McpServer(
            name="example",
            host=EXTERNAL_MCP_HOST,
            path="/v1/mcp",
            tools=frozenset({"search_things"}),
            credential_mode=mcp_policy.CREDENTIAL_STATIC_HEADER,
            header="X-Example-Key",
            protocol_version="2025-06-18",
        )
        pairs = mcp_external_transport.upstream_headers(entry, "vendor-key", "2025-06-18")
        proxy_env = {"HTTPS_PROXY": f"http://127.0.0.1:{vendor_proxy.port}"}

        # No body: the loopback proxy answers after the header block and closes,
        # and a body it did not read would reset the connection under the reply.
        def external_fetch(relay):
            return relay.fetch(
                entry.host,
                mcp_policy.request_target(entry),
                "",
                external_connection=relay.external_connection(entry),
                headers=pairs,
            )

        # Without the bundle the proxy's certificate is refused, and no request goes out.
        with mock.patch.dict(os.environ, proxy_env, clear=True):
            with self.assertRaises(ssl.SSLCertVerificationError):
                external_fetch(credential_proxy.GoogleApiRelay())
        self.assertEqual(vendor_proxy.inner_requests, [])

        with mock.patch.dict(os.environ, {**proxy_env, "SSL_CERT_FILE": str(vendor_ca)}, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            self.assertFalse(relay._uses_proxy_ca_bundle)
            response = external_fetch(relay)
            google_way = relay.connection(EXTERNAL_MCP_HOST)
            with self.assertRaises(ssl.SSLCertVerificationError):
                google_way.connect()
            google_way.close()
        self.assertEqual(response.status, 200)
        [(method, _, inner_headers)] = vendor_proxy.inner_requests
        self.assertEqual(method, "GET")
        self.assertEqual(inner_headers.get("x-example-key"), "vendor-key")
        self.assertNotIn("authorization", inner_headers)
        for _, connect_headers in vendor_proxy.connect_requests:
            self.assertNotIn("authorization", connect_headers)
            self.assertNotIn("x-example-key", connect_headers)

    def test_unloadable_opt_in_ca_bundle_falls_back_to_public_roots_without_crashing(self):
        root = Path(self._tmp.name)
        bad_pem = root / "bad-ca.pem"
        bad_pem.write_text("-----BEGIN CERTIFICATE-----\nNOTBASE64!!!\n-----END CERTIFICATE-----\n", encoding="utf-8")
        missing_pem = root / "does-not-exist.pem"

        for candidate in (bad_pem, missing_pem):
            with self.subTest(ca_bundle=candidate.name):
                env = {
                    "HTTPS_PROXY": self.proxy_url,
                    credential_proxy.CLOUD_API_RELAY_CA_BUNDLE_ENV: str(candidate),
                }
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as init_logs:
                        relay = credential_proxy.GoogleApiRelay()
                    self.assertFalse(relay._uses_proxy_ca_bundle)
                    self.assertTrue(
                        any("falling back to public roots only" in line for line in init_logs.output),
                        init_logs.output,
                    )
                    relay.authorization_header = lambda: "Bearer broker-gcp-token"
                    CredentialProxyHandler.api_relay = relay
                    status, body = self._broker_get(
                        "/v1/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/-/clusters"
                    )
                self.assertEqual(status, 502, body)
                self.assertEqual(body["code"], credential_proxy.API_RELAY_TLS_VERIFY_FAILED_CODE)
                # The opt-in is set: the text names the bundle that did not
                # load, and does not tell the admin to set the field.
                self.assertTrue(relay._proxy_ca_bundle_unloadable)
                self.assertIn("could not be loaded", body["error"])
                self.assertIn(f"{credential_proxy.API_RELAY_OPT_IN_FIELD} is set", body["error"])
                self.assertNotIn("or set", body["error"])
                self.assertIn("*.googleapis.com", body["error"])
                self.assertEqual(self.proxy.inner_requests, [])

    def test_billing_export_surfaces_tls_verify_failed_behind_resigning_proxy(self):
        import billing_export

        saved_billing = [
            (name, name in CredentialProxyHandler.__dict__, CredentialProxyHandler.__dict__.get(name))
            for name in ("billing_runner", "billing_setting_invalid")
        ]

        def restore_billing() -> None:
            for name, had, value in saved_billing:
                if had:
                    setattr(CredentialProxyHandler, name, value)
                elif name in CredentialProxyHandler.__dict__:
                    delattr(CredentialProxyHandler, name)

        self.addCleanup(restore_billing)
        setting = billing_export.Setting(
            install_id="install-test",
            job_project="kagents-dev",
            location="US",
            standard=billing_export.Table("kagents-dev.billing.gcp_billing_export_v1"),
            detailed=None,
            max_bytes_per_query=1 << 28,
            max_bytes_per_day=1 << 30,
        )
        CredentialProxyHandler.billing_runner = billing_export.Runner(setting)
        CredentialProxyHandler.billing_setting_invalid = False

        root = Path(self._tmp.name)
        _, bq_cert, bq_key = _make_host_pki(
            root / "bq-proxy-pki", san_dns="bigquery.googleapis.com", ca_cn="corp resigning proxy CA"
        )
        bq_proxy = _ResigningConnectProxy(bq_cert, bq_key)
        self.addCleanup(bq_proxy.close)

        job_id = f"{billing_export.JOB_ID_PREFIX}{'a' * billing_export.JOB_ID_DIGEST_CHARS}"
        env = {"HTTPS_PROXY": f"http://127.0.0.1:{bq_proxy.port}"}
        with mock.patch.dict(os.environ, env, clear=True):
            relay = credential_proxy.GoogleApiRelay()
            relay.authorization_header = lambda: "Bearer broker-gcp-token"
            CredentialProxyHandler.api_relay = relay
            conn = http.client.HTTPConnection("127.0.0.1", self._broker_port, timeout=10)
            try:
                conn.request(
                    "GET",
                    f"/v1/gcp/bigquery.googleapis.com/bigquery/v2/projects/kagents-dev/queries/{job_id}",
                    headers={"Authorization": "Bearer caller-token"},
                )
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()
        self.assertEqual(resp.status, 502, body)
        self.assertEqual(body["code"], credential_proxy.API_RELAY_TLS_VERIFY_FAILED_CODE)
        self.assertIn("bigquery.googleapis.com", body["message"])
        self.assertIn("*.googleapis.com", body["message"])
        self.assertEqual(bq_proxy.inner_requests, [])


class WatcherMonitoringRelayTest(unittest.TestCase):
    """End-to-end socket tests for `/v1/watcher/gcp/monitoring.<universe>/v3/projects/<p>/timeSeries`."""

    PROJECT = "kagents-dev"
    START = "2026-12-22T18:00:00Z"
    END = "2026-12-22T18:15:00Z"

    def setUp(self):
        owner = self
        self.google_requests = []
        self.upstream_status = 200
        self.upstream_body = json.dumps({"timeSeries": []}).encode("utf-8")
        self.upstream_headers = {"Content-Type": "application/json"}
        self.on_upstream_request = None

        class Google(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802
                owner.google_requests.append(("GET", self.path, dict(self.headers)))
                if owner.on_upstream_request is not None:
                    owner.on_upstream_request(self.path)
                body = owner.upstream_body
                self.send_response(owner.upstream_status)
                for key, value in owner.upstream_headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                owner.google_requests.append(("POST", self.path, dict(self.headers), self.rfile.read(length)))
                body = b'{"receivedMessages":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                return

        self.google = ThreadingHTTPServer(("127.0.0.1", 0), Google)
        threading.Thread(target=self.google.serve_forever, daemon=True).start()
        self.addCleanup(self.google.server_close)
        self.addCleanup(self.google.shutdown)
        google_port = self.google.server_address[1]

        class FakeRelay(credential_proxy.GoogleApiRelay):
            def authorization_header(self):
                return "Bearer broker-token"

            def connection(self, host):
                return http.client.HTTPConnection("127.0.0.1", google_port, timeout=5)

        for attribute in (
            "api_relay",
            "authenticator",
            "policy",
            "max_request_bytes",
            "watcher_subscription",
            "platform_pubsub_subscriptions",
            "exclusions",
            "universe_domain",
        ):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        CredentialProxyHandler.api_relay = FakeRelay()
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.watcher_subscription = SUB
        CredentialProxyHandler.platform_pubsub_subscriptions = frozenset({SUB})
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: "",
            holds=scope_exclude.Holds(path=lambda: ""),
        )
        CredentialProxyHandler.universe_domain = credential_proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
        # Isolate management-project env from the host so exclude.projects tests are hermetic.
        mgmt_patcher = mock.patch.dict(os.environ, {scope_policy.MANAGEMENT_PROJECT_ENV: ""})
        mgmt_patcher.start()
        self.addCleanup(mgmt_patcher.stop)

        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                "kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL,
                "kubeagents-credential-proxy-chat": credential_proxy.CALLER_ROLE_CHAT,
                "kubeagents-credential-proxy-watcher": credential_proxy.CALLER_ROLE_WATCHER,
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
            "watcher-token": credential_proxy.CALLER_ROLE_WATCHER,
        }

        def fake_review(token):
            if token not in roles:
                raise credential_proxy.AuthenticationError("not our token")
            return credential_proxy.Principal(workload=CALLER, uid="sa-uid", role=roles[token])

        authenticator._review = fake_review
        CredentialProxyHandler.authenticator = authenticator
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

    def _request(self, method, path, token="watcher-token", body=None, response_headers=None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if response_headers is not None:
                response_headers.update(response.getheaders())
            return response.status, response.read()
        finally:
            connection.close()

    @classmethod
    def _stage1_url(cls, *, host=watcher_policy.MONITORING_HOST, project=None, cluster_expr='"fleet-a"', extra=None):
        proj = project or cls.PROJECT
        filt = (
            f'metric.type="{watcher_policy.MONITORING_METRIC_PENDING_PODS}"'
            f' AND metric.labels.type="user_pod"'
            f' AND metric.labels.reason="unable_to_provision"'
            f' AND resource.type="k8s_entity"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.labels.project_id="{proj}"'
            f' AND resource.labels.cluster_name={cluster_expr}'
        )
        pairs = [("filter", filt), ("interval.startTime", cls.START), ("interval.endTime", cls.END), ("view", "FULL")]
        if extra:
            pairs.extend(extra)
        return f"/v1/watcher/gcp/{host}/v3/projects/{proj}/timeSeries?{urllib.parse.urlencode(pairs)}"

    @classmethod
    def _stage2_url(
        cls,
        *,
        host=watcher_policy.MONITORING_HOST,
        project=None,
        location="us-central1",
        cluster="fleet-a",
        entity="Scale-Out",
        extra=None,
    ):
        proj = project or cls.PROJECT
        filt = (
            f'metric.type="{watcher_policy.MONITORING_METRIC_FAILED_PROVISIONING}"'
            f' AND resource.type="k8s_entity"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.labels.project_id="{proj}"'
            f' AND resource.labels.location="{location}"'
            f' AND resource.labels.cluster_name="{cluster}"'
            f' AND resource.labels.entity_name="{entity}"'
        )
        pairs = [
            ("filter", filt),
            ("interval.startTime", cls.START),
            ("interval.endTime", cls.END),
            ("view", "FULL"),
            ("aggregation.alignmentPeriod", "86400s"),
            ("aggregation.perSeriesAligner", "ALIGN_SUM"),
        ]
        if extra:
            pairs.extend(extra)
        return f"/v1/watcher/gcp/{host}/v3/projects/{proj}/timeSeries?{urllib.parse.urlencode(pairs)}"

    @staticmethod
    def _series(project, location, cluster, value="2"):
        return {
            "resource": {
                "type": "k8s_entity",
                "labels": {"project_id": project, "location": location, "cluster_name": cluster},
            },
            "points": [{"value": {"int64Value": value}}],
        }

    def test_stage1_rebuilds_query_forwards_broker_token_and_omits_empty_execution_errors(self):
        keep = self._series(self.PROJECT, "us-central1", "fleet-a")
        foreign = self._series("other-proj", "us-central1", "fleet-a")
        self.upstream_body = json.dumps(
            {
                "timeSeries": [keep, foreign],
                "nextPageToken": "page-2",
                "unit": "1",
                "executionErrors": [],
            }
        ).encode("utf-8")
        self.upstream_headers = {"Content-Type": "text/plain; charset=utf-8"}
        # Reordered params and spaced one_of must be rebuilt canonically upstream.
        reordered = urllib.parse.urlencode(
            [
                ("prettyPrint", "false"),
                ("pageSize", "20000"),
                ("view", "FULL"),
                ("interval.endTime", self.END),
                (
                    "filter",
                    f'resource.labels.cluster_name=one_of("fleet-a", "fleet-b")'
                    f' AND resource.labels.project_id="{self.PROJECT}"'
                    f' AND resource.labels.entity_type="ComputeClass"'
                    f' AND resource.type="k8s_entity"'
                    f' AND metric.labels.reason="unable_to_provision"'
                    f' AND metric.labels.type="user_pod"'
                    f' AND metric.type="{watcher_policy.MONITORING_METRIC_PENDING_PODS}"',
                ),
                ("interval.startTime", self.START),
            ]
        )
        resp_headers = {}
        status, body = self._request(
            "GET",
            f"/v1/watcher/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/timeSeries?{reordered}",
            response_headers=resp_headers,
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(resp_headers.get("Content-Type"), "application/json")
        self.assertEqual(json.loads(body), {"timeSeries": [keep], "nextPageToken": "page-2", "unit": "1"})
        [(method, upstream_path, headers)] = self.google_requests
        self.assertEqual(method, "GET")
        self.assertEqual(headers["Authorization"], "Bearer broker-token")
        # Upstream receives rebuilt query (starts with filter=metric.type=..., no space in one_of).
        self.assertTrue(upstream_path.startswith(f"/v3/projects/{self.PROJECT}/timeSeries?filter=metric.type%3D"), upstream_path)
        self.assertIn("one_of%28%22fleet-a%22%2C%22fleet-b%22%29", upstream_path)

    def test_stage2_relays_with_required_aggregation_and_ai_zone_and_builtin_class(self):
        keep = self._series(self.PROJECT, "us-central1-ai1a", "fleet-a", value="4")
        self.upstream_body = json.dumps({"timeSeries": [keep]}).encode("utf-8")
        status, body = self._request("GET", self._stage2_url(location="us-central1-ai1a", entity="Scale-Out"))
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"timeSeries": [keep]})
        [(_, upstream_path, _)] = self.google_requests
        self.assertIn("aggregation.alignmentPeriod=86400s", upstream_path)
        self.assertIn("aggregation.perSeriesAligner=ALIGN_SUM", upstream_path)

    def test_container_and_pubsub_query_allowlists_remain_unchanged(self):
        self.assertEqual(credential_proxy.WATCHER_GCP_QUERY_KEYS, frozenset({"alt", "prettyPrint"}))
        for method, path, token, body in (
            ("GET", "/v1/watcher/gcp/container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a?filter=x", "watcher-token", None),
            ("POST", f"/v1/watcher/gcp/pubsub.googleapis.com/v1/{SUB}:pull?pageSize=10", "watcher-token", b'{"maxMessages":1}'),
            ("POST", f"/v1/pubsub/gcp/pubsub.googleapis.com/v1/{SUB}:pull?filter=x", "chat-token", b'{"maxMessages":1}'),
            ("GET", f"/v1/pubsub/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/timeSeries?filter=x", "chat-token", None),
        ):
            with self.subTest(path=path):
                status, resp = self._request(method, path, token=token, body=body)
                self.assertEqual(status, 400, resp)
                self.assertEqual(json.loads(resp)["code"], credential_proxy.API_RELAY_BAD_QUERY)
        # /v1/pubsub/gcp/ also refuses monitoring.googleapis.com outright.
        status, resp = self._request(
            "GET",
            f"/v1/pubsub/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/timeSeries?alt=json",
            token="chat-token",
        )
        self.assertEqual(status, 403, resp)
        self.assertEqual(json.loads(resp)["rule"], watcher_policy.RULE_PUBSUB_ROUTE)
        self.assertEqual(self.google_requests, [])

    def test_monitoring_refuses_bad_methods_paths_semicolons_duplicates_and_boundaries(self):
        valid_url = self._stage1_url()
        for label, method, url, expected_status, expected_key, expected_val in (
            ("raw_semicolon", "GET", valid_url + ";alt=json", 400, "code", credential_proxy.API_RELAY_BAD_QUERY),
            ("encoded_semicolon_upper", "GET", valid_url + "&pageToken=abc%3Bdef", 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("encoded_semicolon_lower", "GET", valid_url + "&pageToken=abc%3bdef", 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("dup_filter", "GET", valid_url + "&filter=x", 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("dup_pageSize", "GET", self._stage1_url(extra=[("pageSize", "1"), ("pageSize", "2")]), 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("pageSize_0", "GET", self._stage1_url(extra=[("pageSize", "0")]), 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("pageSize_20001", "GET", self._stage1_url(extra=[("pageSize", "20001")]), 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("one_of_0", "GET", self._stage1_url(cluster_expr="one_of()"), 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("one_of_51", "GET", self._stage1_url(cluster_expr="one_of(" + ",".join(f'"c-{i}"' for i in range(51)) + ")"), 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("stage1_agg", "GET", self._stage1_url(extra=[("aggregation.perSeriesAligner", "ALIGN_SUM")]), 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("stage2_reducer", "GET", self._stage2_url(extra=[("aggregation.crossSeriesReducer", "REDUCE_SUM")]), 403, "rule", watcher_policy.RULE_GCP_QUERY),
            ("project_number", "GET", f"/v1/watcher/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/123456789012/timeSeries?view=FULL", 403, "rule", watcher_policy.RULE_GCP_ROUTE),
            ("alertPolicies", "GET", f"/v1/watcher/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/alertPolicies", 403, "rule", watcher_policy.RULE_GCP_ROUTE),
            ("metricDescriptors", "GET", f"/v1/watcher/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/metricDescriptors", 403, "rule", watcher_policy.RULE_GCP_ROUTE),
            ("query_verb", "GET", f"/v1/watcher/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/timeSeries:query", 403, "rule", watcher_policy.RULE_GCP_ROUTE),
            ("post_method", "POST", valid_url, 403, "rule", watcher_policy.RULE_GCP_METHOD),
        ):
            with self.subTest(case=label):
                status, body = self._request(method, url, body=b"{}" if method == "POST" else None)
                self.assertEqual(status, expected_status, body)
                self.assertEqual(json.loads(body)[expected_key], expected_val, body)
        self.assertEqual(self.google_requests, [])

    def test_scope_exclusions_holds_and_unreadable_files_fail_closed(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        scope_file = os.path.join(tmpdir.name, "scope.json")
        hold_file = os.path.join(tmpdir.name, "hold.json")

        def write_files(scope_obj, hold_obj):
            with open(scope_file, "w", encoding="utf-8") as f:
                json.dump(scope_obj, f)
            with open(hold_file, "w", encoding="utf-8") as f:
                json.dump(hold_obj, f)
            CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
                path=lambda: scope_file,
                holds=scope_exclude.Holds(path=lambda: hold_file),
            )

        # 1. Stage 1 drops excluded & held clusters while keeping unblocked cluster;
        #    Stage 2 refuses excluded or held single cluster BEFORE calling upstream.
        write_files(
            {"exclude": {"projects": [], "clusters": [{"projectId": self.PROJECT, "location": "us-central1", "clusterName": "fleet-excl"}]}},
            {"all": False, "clusters": [{"projectId": self.PROJECT, "location": "us-central1", "clusterName": "fleet-held"}], "reason": "maint"},
        )
        ok_series = self._series(self.PROJECT, "us-central1", "fleet-ok")
        excl_series = self._series(self.PROJECT, "us-central1", "fleet-excl")
        held_series = self._series(self.PROJECT, "us-central1", "fleet-held")
        self.upstream_body = json.dumps({"timeSeries": [ok_series, excl_series, held_series]}).encode("utf-8")

        status, body = self._request("GET", self._stage1_url(cluster_expr='one_of("fleet-ok","fleet-excl","fleet-held")'))
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"timeSeries": [ok_series]})
        self.assertEqual(len(self.google_requests), 1)
        self.google_requests.clear()

        status, body = self._request("GET", self._stage2_url(cluster="fleet-excl"))
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_EXCLUDED_CLUSTER)
        status, body = self._request("GET", self._stage2_url(cluster="fleet-held"))
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_HELD_CLUSTER)
        self.assertEqual(self.google_requests, [])

        # 2. spec.hold.all refuses both Stage 1 and Stage 2 before upstream.
        write_files({"exclude": {"projects": [], "clusters": []}}, {"all": True, "clusters": [], "reason": "freeze"})
        for url in (self._stage1_url(), self._stage2_url()):
            status, body = self._request("GET", url)
            self.assertEqual(status, 403, body)
            self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_HELD_CLUSTER)
        self.assertEqual(self.google_requests, [])

        # 3. exclude.projects refuses matching project before upstream, except the
        #    configured management project (CREDENTIAL_PROXY_SCOPE_MANAGEMENT_PROJECT).
        write_files({"exclude": {"projects": [self.PROJECT, "other-excl"], "clusters": []}}, {"all": False, "clusters": []})
        status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_EXCLUDED_CLUSTER)
        self.assertEqual(self.google_requests, [])

        self.upstream_body = json.dumps({"timeSeries": [ok_series]}).encode("utf-8")
        with mock.patch.dict(os.environ, {scope_policy.MANAGEMENT_PROJECT_ENV: f" {self.PROJECT} "}):
            status, body = self._request("GET", self._stage1_url())
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body), {"timeSeries": [ok_series]})
            status, body = self._request("GET", self._stage1_url(project="other-excl"))
            self.assertEqual(status, 403, body)
            self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_EXCLUDED_CLUSTER)
        self.assertEqual(len(self.google_requests), 1)
        self.google_requests.clear()

        # 4. Unreadable scope.json / hold.json fail closed pre-fetch.
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: os.path.join(tmpdir.name, "missing-scope.json"),
            holds=scope_exclude.Holds(path=lambda: hold_file),
        )
        status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_EXCLUDE_UNREADABLE)

        write_files({"exclude": {"projects": [], "clusters": []}}, {"all": False, "clusters": []})
        with open(hold_file, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: scope_file,
            holds=scope_exclude.Holds(path=lambda: hold_file),
        )
        status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_HOLD_UNREADABLE)
        self.assertEqual(self.google_requests, [])

        # 5. Mid-request corruption of scope.json or hold.json fails closed even on empty `{}` 200 body!
        for target_file, expected_rule in (
            (scope_file, scope_exclude.RULE_EXCLUDE_UNREADABLE),
            (hold_file, scope_exclude.RULE_HOLD_UNREADABLE),
        ):
            with self.subTest(mid_request=expected_rule):
                write_files({"exclude": {"projects": [], "clusters": []}}, {"all": False, "clusters": []})
                self.upstream_body = b"{}"

                def corrupt(_path, path_to_corrupt=target_file):
                    with open(path_to_corrupt, "w", encoding="utf-8") as f:
                        f.write("not json")

                self.on_upstream_request = corrupt
                try:
                    status, body = self._request("GET", self._stage1_url())
                finally:
                    self.on_upstream_request = None
                self.assertEqual(status, 403, body)
                self.assertEqual(json.loads(body)["rule"], expected_rule)

        # 5b. Corruption of hold.json after the post-fetch scope check, during per-series
        #     filtering, still fails closed via the handler's ExcludedCluster catch.
        write_files({"exclude": {"projects": [], "clusters": []}}, {"all": False, "clusters": []})
        self.upstream_body = json.dumps({"timeSeries": [ok_series]}).encode("utf-8")
        real_filter = watcher_policy.filter_monitoring_timeseries

        def corrupt_during_filter(body_bytes, project_id, is_blocked):
            with open(hold_file, "w", encoding="utf-8") as f:
                f.write("not json")
            return real_filter(body_bytes, project_id, is_blocked)

        with mock.patch.object(watcher_policy, "filter_monitoring_timeseries", side_effect=corrupt_during_filter):
            status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["rule"], scope_exclude.RULE_HOLD_UNREADABLE)

        # 6. _is_excluded_or_held_cluster propagates unreadable errors fail-closed
        #    while returning True for excluded/held clusters.
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.exclusions = scope_exclude.Exclusions(
            path=lambda: os.path.join(tmpdir.name, "missing-scope.json"),
            holds=scope_exclude.Holds(path=lambda: ""),
        )
        with self.assertRaises(scope_exclude.ExcludedCluster) as ctx:
            handler._is_excluded_or_held_cluster(self.PROJECT, "us-central1", "fleet-a")
        self.assertEqual(ctx.exception.rule, scope_exclude.RULE_EXCLUDE_UNREADABLE)

        handler.exclusions = scope_exclude.Exclusions(
            path=lambda: "",
            holds=scope_exclude.Holds(path=lambda: os.path.join(tmpdir.name, "missing-hold.json")),
        )
        with self.assertRaises(scope_exclude.ExcludedCluster) as ctx:
            handler._is_excluded_or_held_cluster(self.PROJECT, "us-central1", "fleet-a")
        self.assertEqual(ctx.exception.rule, scope_exclude.RULE_HOLD_UNREADABLE)

    def test_upstream_malformed_coded_over_cap_redirect_and_error_handling(self):
        # 1. Malformed 200 JSON -> 502 UPSTREAM_UNRELAYABLE.
        for bad in (b"not json", b"[]", b'{"timeSeries":"oops"}'):
            with self.subTest(bad=bad):
                self.upstream_status = 200
                self.upstream_headers = {"Content-Type": "application/json"}
                self.upstream_body = bad
                status, body = self._request("GET", self._stage1_url())
                self.assertEqual(status, 502, body)
                self.assertEqual(json.loads(body)["code"], credential_proxy.WATCHER_K8S_UNRELAYABLE_CODE)

        # 2. Compressed (Content-Encoding: gzip) -> 502 (both on 200 and non-200 error bodies,
        #    and even if bytes look like JSON); identity -> 200.
        for coded_status, coded_body in (
            (200, gzip.compress(b'{"timeSeries":[]}')),
            (200, b'{"timeSeries":[]}'),
            (403, gzip.compress(b'{"error":{"code":403}}')),
        ):
            with self.subTest(coded_status=coded_status, body_len=len(coded_body)):
                self.upstream_status = coded_status
                self.upstream_headers = {"Content-Type": "application/json", "Content-Encoding": "gzip"}
                self.upstream_body = coded_body
                status, body = self._request("GET", self._stage1_url())
                self.assertEqual(status, 502, body)
                self.assertEqual(json.loads(body)["code"], credential_proxy.WATCHER_K8S_UNRELAYABLE_CODE)

        self.upstream_status = 200
        self.upstream_headers = {"Content-Type": "application/json", "Content-Encoding": "identity"}
        self.upstream_body = b'{"timeSeries":[]}'
        status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 200, body)

        # 3. 8 MiB cap (pin constant and test exact B / B+1 boundary under a smaller patched cap).
        self.assertEqual(credential_proxy.API_RELAY_MAX_RESPONSE_BYTES, 8 * 1024 * 1024)
        self.upstream_headers = {"Content-Type": "application/json"}
        payload = json.dumps({"timeSeries": [], "nextPageToken": "x" * 200}).encode("utf-8")
        self.upstream_body = payload
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_RESPONSE_BYTES", len(payload)):
            status, _ = self._request("GET", self._stage1_url())
            self.assertEqual(status, 200)
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_RESPONSE_BYTES", len(payload) - 1):
            status, body = self._request("GET", self._stage1_url())
            self.assertEqual(status, 502, body)
            self.assertEqual(json.loads(body)["code"], credential_proxy.WATCHER_K8S_UNRELAYABLE_CODE)

        # 4. Upstream 302 -> 502; upstream 403 (e.g. missing IAM) passes through.
        self.upstream_status = 302
        self.upstream_headers = {"Location": "https://evil.example/"}
        self.upstream_body = b""
        status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], credential_proxy.WATCHER_K8S_UNRELAYABLE_CODE)

        self.upstream_status = 403
        self.upstream_headers = {"Content-Type": "application/json"}
        self.upstream_body = b'{"error":{"code":403,"message":"missing roles/monitoring.viewer"}}'
        status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 403, body)
        self.assertIn(b"roles/monitoring.viewer", body)

        # 5. Non-200 2xx responses (201, 202, 206) still run scope/hold re-check,
        #    timeSeries[] filtering, empty executionErrors omission, and JSON Content-Type;
        #    empty 204 fails closed with 502 UPSTREAM_UNRELAYABLE.
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        scope_file = os.path.join(tmpdir.name, "scope.json")
        with open(scope_file, "w", encoding="utf-8") as f:
            json.dump(
                {"exclude": {"projects": [], "clusters": [{"projectId": self.PROJECT, "location": "us-central1", "clusterName": "fleet-excl"}]}},
                f,
            )
        CredentialProxyHandler.exclusions = scope_exclude.Exclusions(
            path=lambda: scope_file,
            holds=scope_exclude.Holds(path=lambda: ""),
        )
        keep_s = self._series(self.PROJECT, "us-central1", "fleet-ok")
        excl_s = self._series(self.PROJECT, "us-central1", "fleet-excl")
        foreign_s = self._series("other-proj", "us-central1", "fleet-ok")
        for status_2xx in (201, 202, 206):
            with self.subTest(status_2xx=status_2xx):
                self.upstream_status = status_2xx
                self.upstream_headers = {"Content-Type": "text/plain"}
                self.upstream_body = json.dumps(
                    {"timeSeries": [keep_s, excl_s, foreign_s], "executionErrors": []}
                ).encode("utf-8")
                resp_headers = {}
                status, body = self._request("GET", self._stage1_url(), response_headers=resp_headers)
                self.assertEqual(status, status_2xx, body)
                self.assertEqual(resp_headers.get("Content-Type"), "application/json")
                self.assertEqual(json.loads(body), {"timeSeries": [keep_s]})

        self.upstream_status = 204
        self.upstream_headers = {"Content-Type": "application/json"}
        self.upstream_body = b""
        status, body = self._request("GET", self._stage1_url())
        self.assertEqual(status, 502, body)
        self.assertEqual(json.loads(body)["code"], credential_proxy.WATCHER_K8S_UNRELAYABLE_CODE)

        # 6. Non-empty or malformed executionErrors fails closed with 502
        #    MONITORING_EXECUTION_ERRORS and leaks zero upstream text or partial series,
        #    while absent, empty [], and null executionErrors relay 200 cleanly.
        for clean_doc in (
            {"timeSeries": [keep_s]},
            {"timeSeries": [keep_s], "executionErrors": []},
            {"timeSeries": [keep_s], "executionErrors": None},
        ):
            with self.subTest(clean_execution_errors=clean_doc.get("executionErrors", "<absent>")):
                self.upstream_status = 200
                self.upstream_headers = {"Content-Type": "application/json"}
                self.upstream_body = json.dumps(clean_doc).encode("utf-8")
                status, body = self._request("GET", self._stage1_url())
                self.assertEqual(status, 200, body)
                parsed_body = json.loads(body)
                self.assertEqual(parsed_body, {"timeSeries": [keep_s]})
                self.assertNotIn("executionErrors", parsed_body)

        for status_2xx, partial_doc in (
            (200, {"timeSeries": [], "executionErrors": [{"code": 13, "message": "secret-metrics-scope-project"}]}),
            (200, {"timeSeries": [keep_s], "executionErrors": [{"code": 7, "message": "secret-metrics-scope-project"}]}),
            (206, {"timeSeries": [keep_s], "executionErrors": [{"code": 7, "message": "secret-metrics-scope-project"}]}),
            (200, {"timeSeries": [], "executionErrors": {"code": 13, "message": "secret-metrics-scope-project"}}),
            (200, {"timeSeries": [], "executionErrors": "secret-metrics-scope-project"}),
            (200, {"timeSeries": [], "executionErrors": {}}),
            (200, {"timeSeries": [], "executionErrors": ""}),
            (200, {"timeSeries": [], "executionErrors": 0}),
            (200, {"timeSeries": [], "executionErrors": False}),
        ):
            with self.subTest(status_2xx=status_2xx, partial_exec_errors=partial_doc["executionErrors"]):
                self.upstream_status = status_2xx
                self.upstream_headers = {"Content-Type": "application/json"}
                self.upstream_body = json.dumps(partial_doc).encode("utf-8")
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as log_ctx:
                    status, body = self._request("GET", self._stage1_url())
                self.assertEqual(status, 502, body)
                self.assertNotIn(b"secret-metrics-scope-project", body)
                self.assertNotIn(b"timeSeries", body)
                payload = json.loads(body)
                self.assertEqual(payload["code"], credential_proxy.WATCHER_GCP_MONITORING_PARTIAL_CODE)
                self.assertEqual(payload["error"], credential_proxy.WATCHER_GCP_MONITORING_PARTIAL_ERROR)
                self.assertTrue(
                    any(
                        re.fullmatch(r"watcher gcp partial monitoring response request_id=[0-9a-f-]+", rec.getMessage())
                        for rec in log_ctx.records
                    ),
                    log_ctx.output,
                )
                for msg in log_ctx.output:
                    self.assertNotIn("secret-metrics-scope-project", msg)
                    self.assertNotIn("timeSeries", msg)
                    self.assertNotIn(self.PROJECT, msg)

    def test_rebuilt_query_length_cap_and_expansion_boundary(self):
        # Raw query under 8192 bytes that expands past API_RELAY_MAX_QUERY_BYTES
        # after percent-encoding (e.g. raw `/` -> `%2F`) is refused
        # with 400 API_RELAY_BAD_QUERY before calling upstream.
        fifty_long = ",".join(f'"{"c" + str(i).zfill(2) + "-" + "a" * 35}"' for i in range(50))
        filt = (
            f'metric.type="{watcher_policy.MONITORING_METRIC_PENDING_PODS}"'
            f' AND metric.labels.type="user_pod"'
            f' AND metric.labels.reason="unable_to_provision"'
            f' AND resource.type="k8s_entity"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.labels.project_id="{self.PROJECT}"'
            f' AND resource.labels.cluster_name=one_of({fifty_long})'
        )
        # Keep `/` unencoded in the raw query (admitted by API_RELAY_QUERY_SHAPE) so
        # raw len <= 8192 while rebuilt_query expands `/` -> `%2F` past 8192 bytes.
        raw_query = (
            f"filter={urllib.parse.quote(filt, safe='/:,()=')}"
            f"&interval.startTime={self.START}&interval.endTime={self.END}"
            f"&view=FULL&pageToken={'/' * 2048}"
        )
        self.assertLessEqual(len(raw_query), credential_proxy.API_RELAY_MAX_QUERY_BYTES)
        parsed = watcher_policy.parse_monitoring_timeseries_request(f"v3/projects/{self.PROJECT}/timeSeries", raw_query)
        self.assertIsNotNone(parsed)
        self.assertGreater(len(parsed.rebuilt_query), credential_proxy.API_RELAY_MAX_QUERY_BYTES)
        status, body = self._request(
            "GET",
            f"/v1/watcher/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/timeSeries?{raw_query}",
        )
        self.assertEqual(status, 400, body)
        payload = json.loads(body)
        self.assertEqual(payload["code"], credential_proxy.API_RELAY_BAD_QUERY)
        self.assertEqual(payload["error"], credential_proxy.WATCHER_GCP_REBUILT_QUERY_TOO_LONG)
        self.assertEqual(self.google_requests, [])

        # Exact B / B+1 boundary on rebuilt_query length.
        base_url = self._stage1_url()
        base_parsed = watcher_policy.parse_monitoring_timeseries_request(
            f"v3/projects/{self.PROJECT}/timeSeries", base_url.split("?", 1)[1]
        )
        self.assertIsNotNone(base_parsed)
        rebuilt_len = len(base_parsed.rebuilt_query)
        self.upstream_status = 200
        self.upstream_headers = {"Content-Type": "application/json"}
        self.upstream_body = b'{"timeSeries":[]}'
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_QUERY_BYTES", rebuilt_len):
            status, body = self._request("GET", base_url)
            self.assertEqual(status, 200, body)
        self.google_requests.clear()
        with mock.patch.object(credential_proxy, "API_RELAY_MAX_QUERY_BYTES", rebuilt_len - 1):
            status, body = self._request("GET", base_url)
            self.assertEqual(status, 400, body)
            payload = json.loads(body)
            self.assertEqual(payload["code"], credential_proxy.API_RELAY_BAD_QUERY)
            self.assertEqual(payload["error"], credential_proxy.WATCHER_GCP_REBUILT_QUERY_TOO_LONG)
        self.assertEqual(self.google_requests, [])

    def test_custom_universe_domain_and_caller_role_isolation(self):
        # Non-watcher roles are refused before policy.
        for token in ("shell-token", "chat-token"):
            with self.subTest(token=token):
                status, body = self._request("GET", self._stage1_url(), token=token)
                self.assertEqual(status, 403, body)
                self.assertEqual(json.loads(body)["code"], "CALLER_ROLE_FORBIDDEN")
        self.assertEqual(self.google_requests, [])

        # Custom universe accepts monitoring.<universe> and refuses commercial monitoring.googleapis.com
        # (both with Monitoring query keys -> 400 API_RELAY_BAD_QUERY and with alt=json -> 403 gcp.watcher.route).
        custom = "universe.example.test"
        CredentialProxyHandler.universe_domain = custom
        status, body = self._request("GET", self._stage1_url(host=watcher_policy.MONITORING_HOST))
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["code"], credential_proxy.API_RELAY_BAD_QUERY)
        status, body = self._request(
            "GET",
            f"/v1/watcher/gcp/{watcher_policy.MONITORING_HOST}/v3/projects/{self.PROJECT}/timeSeries?alt=json",
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["rule"], watcher_policy.RULE_GCP_ROUTE)
        self.assertEqual(self.google_requests, [])

        self.upstream_body = json.dumps({"timeSeries": []}).encode("utf-8")
        status, body = self._request("GET", self._stage1_url(host=watcher_policy.monitoring_host(custom)))
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.google_requests), 1)


if __name__ == "__main__":
    unittest.main()
