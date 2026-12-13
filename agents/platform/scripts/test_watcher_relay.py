"""The broker's watcher routes, driven over a real socket.

A fake Google upstream answers the GKE describe and the Pub/Sub calls, and a
fake API server answers the Kubernetes reads, including a watch that streams
two events with a pause between them. `GoogleApiRelay.fetch` runs for real;
only the connections are pointed at the fakes and the token is fixed.
"""

import http.client
import json
import os
import select
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import credential_proxy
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
SETTLE_S = 0.5
UNREAD_STREAM_CHUNK = b"a" * (64 * 1024)
# Captured before any test points the seam at a fake.
REAL_K8S_CONNECTION = CredentialProxyHandler._watcher_k8s_connection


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
        self.assertEqual(set(cluster), {"name", "endpoint", "controlPlaneEndpointsConfig", "masterAuth"})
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

    def test_a_half_closed_watch_client_keeps_streaming(self):
        # An HTTP/1.1 client that calls shutdown(SHUT_WR) after sending GET is
        # still reading the response; _wait_for_watch_read must not treat EOF
        # on the client socket as a disconnect and cut the watch stream.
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
        relay = credential_proxy.GoogleApiRelay()
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.corp.example:3128"}, clear=True):
            conn = relay.connection("container.googleapis.com")
        self.assertEqual(conn.host, "proxy.corp.example")
        self.assertEqual(conn.port, 3128)
        self.assertEqual(conn._tunnel_host, "container.googleapis.com")
        self.assertEqual(conn._tunnel_port, 443)

    def test_watcher_k8s_connection_tunnels_when_https_proxy_is_set(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.corp.example:3128"}, clear=True):
            conn = REAL_K8S_CONNECTION(None, "fleet-a.example.internal", "")
        self.assertEqual(conn.host, "proxy.corp.example")
        self.assertEqual(conn.port, 3128)
        self.assertEqual(conn._tunnel_host, "fleet-a.example.internal")
        self.assertEqual(conn._tunnel_port, 443)

    def test_lowercase_https_proxy_and_bare_host_port_work(self):
        relay = credential_proxy.GoogleApiRelay()
        with mock.patch.dict(
            os.environ,
            {"HTTPS_PROXY": "http://upper.example:3128", "https_proxy": "lower.example:8080"},
            clear=True,
        ):
            conn = relay.connection("pubsub.googleapis.com")
        self.assertEqual(conn.host, "lower.example")
        self.assertEqual(conn.port, 8080)
        self.assertEqual(conn._tunnel_host, "pubsub.googleapis.com")
        self.assertEqual(conn._tunnel_port, 443)

    def test_default_proxy_ports_and_empty_lowercase_override(self):
        relay = credential_proxy.GoogleApiRelay()
        for proxy_url, expected_port in (
            ("http://proxy.corp.example", 80),
            ("https://proxy.corp.example", 443),
        ):
            with self.subTest(proxy_url=proxy_url):
                with mock.patch.dict(os.environ, {"HTTPS_PROXY": proxy_url}, clear=True):
                    conn = relay.connection("container.googleapis.com")
                self.assertEqual(conn.host, "proxy.corp.example")
                self.assertEqual(conn.port, expected_port)
                self.assertEqual(conn._tunnel_host, "container.googleapis.com")
                self.assertEqual(conn._tunnel_port, 443)
        with mock.patch.dict(
            os.environ,
            {"HTTPS_PROXY": "http://proxy.corp.example:3128", "https_proxy": ""},
            clear=True,
        ):
            conn = relay.connection("container.googleapis.com")
        self.assertEqual(conn.host, "container.googleapis.com")
        self.assertEqual(conn.port, 443)
        self.assertIsNone(conn._tunnel_host)

    def test_direct_connection_when_https_proxy_is_unset(self):
        relay = credential_proxy.GoogleApiRelay()
        with mock.patch.dict(os.environ, {}, clear=True):
            api_conn = relay.connection("container.googleapis.com")
            k8s_conn = REAL_K8S_CONNECTION(None, "fleet-a.example.internal", "")
        self.assertEqual(api_conn.host, "container.googleapis.com")
        self.assertEqual(api_conn.port, 443)
        self.assertIsNone(api_conn._tunnel_host)
        self.assertEqual(k8s_conn.host, "fleet-a.example.internal")
        self.assertEqual(k8s_conn.port, 443)
        self.assertIsNone(k8s_conn._tunnel_host)

    def test_direct_connection_when_host_matches_no_proxy(self):
        relay = credential_proxy.GoogleApiRelay()
        for var_name in ("NO_PROXY", "no_proxy"):
            env = {
                "HTTPS_PROXY": "http://proxy.corp.example:3128",
                var_name: ".googleapis.com,10.0.0.0/8,fleet-a.example.internal",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                api_conn = relay.connection("container.googleapis.com")
                k8s_dns_conn = REAL_K8S_CONNECTION(None, "fleet-a.example.internal", "")
                k8s_cidr_conn = REAL_K8S_CONNECTION(None, "10.1.2.3", "")
            for conn, expected_host in (
                (api_conn, "container.googleapis.com"),
                (k8s_dns_conn, "fleet-a.example.internal"),
                (k8s_cidr_conn, "10.1.2.3"),
            ):
                with self.subTest(var_name=var_name, host=expected_host):
                    self.assertEqual(conn.host, expected_host)
                    self.assertEqual(conn.port, 443)
                    self.assertIsNone(conn._tunnel_host)

    def test_malformed_https_proxy_raises_non_invalid_url_http_exception(self):
        relay = credential_proxy.GoogleApiRelay()
        for bad_proxy in (
            "http://",
            "http://proxy.corp.example:notaport",
            "socks5://proxy.corp.example:1080",
        ):
            with self.subTest(proxy=bad_proxy):
                with mock.patch.dict(os.environ, {"HTTPS_PROXY": bad_proxy}, clear=True):
                    with self.assertRaises(http.client.HTTPException) as ctx:
                        relay.connection("container.googleapis.com")
                    self.assertNotIsInstance(ctx.exception, http.client.InvalidURL)


if __name__ == "__main__":
    unittest.main()
