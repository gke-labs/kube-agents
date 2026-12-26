"""The transport pieces for an external MCP host, held at their edges.

The address check, the proxy choice, the key read and the headers are pure
functions, tested on values. The two connections are tested on real sockets
on 127.0.0.1: a listener that shows if a connection reached it, and a fake
proxy that records the lines that reach it. No test resolves a real name, and
the keys are plain words.
"""

import dataclasses
import http.client
import ipaddress
import json
import os
import pathlib
import socket
import ssl
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import yaml

import mcp_external_transport as transport
import mcp_policy
import worker_transcript

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

HOST = "mcp.example.com"
KEY = "test-key-value"
TIMEOUT_S = 10
PROXY_URL = "http://proxy.corp.example:3128"
PROXY = ("proxy.corp.example", 3128)
# This file is three folders below the root of the repository.
REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[3]
# The objects that the operator renders for an install with an external MCP server on, in its test data.
OPERATOR_RENDERED_MANIFEST = REPOSITORY_ROOT / "k8s-operator/internal/testing/testdata/platform/expected/platformagent-external-mcp.yaml"
# Two names of the operator: the ConfigMap key of the server list, and the start of the name of a credential volume.
OPERATOR_LIST_KEY = "external-mcp-servers.json"
OPERATOR_CREDENTIAL_VOLUME_PREFIX = "external-mcp-credentials-"


def external_entry(**changes):
    """An external entry of no vendor, with a host, as `mcp_policy.at_site` gives one."""
    fields = dict(
        name="example",
        host=HOST,
        path="/v1/mcp",
        tools=frozenset({"search_things"}),
        credential_mode=mcp_policy.CREDENTIAL_STATIC_HEADER,
        header="X-Example-Key",
        protocol_version="2025-06-18",
    )
    fields.update(changes)
    return mcp_policy.McpServer(**fields)


def resolved(*addresses):
    """What `socket.getaddrinfo` gives for a name with these (address, port) pairs."""
    return [
        (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))
        for address, port in addresses
    ]


class RecordingContext:
    """In place of a TLS context: it records the server name and leaves the socket plain."""

    verify_mode = ssl.CERT_REQUIRED
    check_hostname = True

    def __init__(self):
        self.server_names = []

    def wrap_socket(self, sock, server_hostname=None):
        self.server_names.append(server_hostname)
        return sock


class AddressCheckTest(unittest.TestCase):
    def test_each_refused_class_is_refused_with_its_word(self):
        cases = {
            transport.ADDRESS_LOOPBACK: (
                "127.0.0.1",
                "127.255.255.254",
                "::1",
                "::ffff:127.0.0.1",
                "::ffff:7f00:1",
                # With a scope: the scope does not change the class.
                "::1%lo",
                "::ffff:127.0.0.1%eth0",
            ),
            transport.ADDRESS_LINK_LOCAL: ("169.254.0.1", "fe80::1", "fe80::1%eth0", "::ffff:169.254.0.1"),
            transport.ADDRESS_METADATA: (
                "169.254.169.254",
                "169.254.169.252",
                "fd20:ce::254",
                "::ffff:169.254.169.254",
                "::ffff:169.254.169.252",
                # Not link-local: only the list of the metadata addresses refuses it.
                "fd20:ce::254%eth0",
            ),
            transport.ADDRESS_UNSPECIFIED: ("0.0.0.0", "::", "::ffff:0.0.0.0", "::%eth0"),
            transport.ADDRESS_NOT_AN_ADDRESS: (
                HOST,
                "",
                "127.0.0.1:443",
                "localhost",
                None,
                2130706433,
                # Only an IPv6 address has a scope, and it has one scope that is not empty.
                "192.0.2.10%x",
                "127.0.0.1%lo",
                "fe80::1%",
                "fe80::1%eth0%eth1",
                "2001:db8::10%",
                "%eth0",
            ),
        }
        for reason, addresses in cases.items():
            for address in addresses:
                with self.subTest(address=address):
                    self.assertEqual(transport.refused_address(address), reason)

    def test_a_public_address_passes(self):
        for address in ("192.0.2.10", "198.51.100.7", "203.0.113.9", "2001:db8::10", "2001:db8::10%eth0", "::ffff:192.0.2.10"):
            with self.subTest(address=address):
                self.assertIsNone(transport.refused_address(address))

    def test_a_private_range_passes(self):
        # The design does not refuse private ranges, the Service and Pod
        # ranges of a cluster or its API server here: a later design has them.
        for address in ("10.0.0.1", "172.16.0.1", "192.168.1.1", "100.64.0.1", "fd00::1", "::ffff:10.0.0.1"):
            with self.subTest(address=address):
                self.assertIsNone(transport.refused_address(address))


class DirectConnectionTest(unittest.TestCase):
    def setUp(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(self.listener.close)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.context = RecordingContext()

    def reached(self):
        """True when a connection reached the listener. A connect on the loopback is complete when it returns."""
        self.listener.setblocking(False)
        try:
            accepted, _ = self.listener.accept()
        except BlockingIOError:
            return False
        accepted.close()
        return True

    def connection(self):
        connection = transport.CheckedConnection(HOST, self.port, timeout=TIMEOUT_S, context=self.context)
        self.addCleanup(connection.close)
        return connection

    def test_a_name_that_resolves_to_a_refused_address_gets_no_connection(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=resolved(("127.0.0.1", self.port))) as getaddrinfo:
            with self.assertRaises(transport.AddressRefused) as caught:
                self.connection().connect()
        self.assertEqual(caught.exception.reason, transport.ADDRESS_LOOPBACK)
        self.assertFalse(self.reached())
        self.assertEqual(self.context.server_names, [])
        getaddrinfo.assert_called_once_with(HOST, self.port, type=socket.SOCK_STREAM)

    def test_one_refused_address_among_the_resolved_ones_refuses_the_call_before_any_socket(self):
        # The public address is first: no socket is made for it either.
        addresses = resolved(("192.0.2.10", self.port), ("169.254.169.254", self.port))
        with mock.patch.object(socket, "getaddrinfo", return_value=addresses), mock.patch.object(
            socket, "socket", side_effect=AssertionError("a socket was made")
        ):
            with self.assertRaises(transport.AddressRefused) as caught:
                self.connection().connect()
        self.assertEqual(caught.exception.reason, transport.ADDRESS_METADATA)

    def test_the_refusal_is_an_os_error_that_names_no_address(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=resolved(("127.0.0.1", self.port))):
            with self.assertRaises(OSError) as caught:
                self.connection().connect()
        self.assertNotIsInstance(caught.exception, TimeoutError)
        self.assertEqual(str(caught.exception), transport.ADDRESS_LOOPBACK)

    def _serve(self):
        """Answer each request on the listener with 200 and record its Host header."""
        hosts = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802
                hosts.append(self.headers.get("Host"))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, _message, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1], hosts

    def test_it_resolves_one_time_and_connects_to_the_resolved_address_with_the_name_for_tls(self):
        # The check is off here, so that the resolved address can be the
        # server of this test on 127.0.0.1.
        port, hosts = self._serve()
        connection = transport.CheckedConnection(HOST, port, timeout=TIMEOUT_S, context=self.context)
        self.addCleanup(connection.close)
        with mock.patch.object(transport, "refused_address", return_value=None), mock.patch.object(
            socket, "getaddrinfo", return_value=resolved(("127.0.0.1", port))
        ) as getaddrinfo:
            connection.request("GET", "/")
            self.assertEqual(connection.sock.gettimeout(), TIMEOUT_S)
            response = connection.getresponse()
            response.read()
        self.assertEqual(response.status, 200)
        getaddrinfo.assert_called_once_with(HOST, port, type=socket.SOCK_STREAM)
        self.assertEqual(self.context.server_names, [HOST])
        self.assertEqual(hosts, [f"{HOST}:{port}"])

    def test_it_takes_the_next_resolved_address_when_a_connect_fails(self):
        # A bound socket that does not listen refuses each connect, and holds its port.
        closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(closed.close)
        closed.bind(("127.0.0.1", 0))
        addresses = resolved(("127.0.0.1", closed.getsockname()[1]), ("127.0.0.1", self.port))
        with mock.patch.object(transport, "refused_address", return_value=None), mock.patch.object(
            socket, "getaddrinfo", return_value=addresses
        ):
            self.connection().connect()
        self.assertTrue(self.reached())

    def test_a_connect_that_fails_at_each_address_raises_the_os_error(self):
        closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(closed.close)
        closed.bind(("127.0.0.1", 0))
        addresses = resolved(("127.0.0.1", closed.getsockname()[1]))
        with mock.patch.object(transport, "refused_address", return_value=None), mock.patch.object(
            socket, "getaddrinfo", return_value=addresses
        ):
            with self.assertRaises(ConnectionRefusedError):
                self.connection().connect()
        self.assertEqual(self.context.server_names, [])

    def test_each_call_resolves_the_name_again_and_checks_the_new_answer(self):
        # The second answer of the name service has a refused address. The
        # sockets are stand-ins: the first answer is a public address.
        answers = [resolved(("192.0.2.10", 443)), resolved(("192.0.2.10", 443), ("127.0.0.1", 443))]
        with mock.patch.object(socket, "getaddrinfo", side_effect=answers) as getaddrinfo, mock.patch.object(
            socket, "socket"
        ) as made:
            transport.connection_for(external_entry(), {}, context=self.context, timeout=TIMEOUT_S).connect()
            with self.assertRaises(transport.AddressRefused) as caught:
                transport.connection_for(external_entry(), {}, context=self.context, timeout=TIMEOUT_S).connect()
        self.assertEqual(caught.exception.reason, transport.ADDRESS_LOOPBACK)
        self.assertEqual(getaddrinfo.call_count, 2)
        self.assertEqual(made.return_value.connect.call_args_list, [mock.call(("192.0.2.10", 443))])

    def test_an_ipv6_socket_address_of_four_parts_is_checked_and_used(self):
        def four_parts(address, scope=0):
            return [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443, 0, scope))]

        for address, scope, reason in (
            ("::1", 0, transport.ADDRESS_LOOPBACK),
            ("fe80::1%eth0", 2, transport.ADDRESS_LINK_LOCAL),
            ("fd20:ce::254", 0, transport.ADDRESS_METADATA),
        ):
            with self.subTest(address=address):
                with mock.patch.object(socket, "getaddrinfo", return_value=four_parts(address, scope)), mock.patch.object(
                    socket, "socket", side_effect=AssertionError("a socket was made")
                ):
                    with self.assertRaises(transport.AddressRefused) as caught:
                        self.connection().connect()
                self.assertEqual(caught.exception.reason, reason)
        with mock.patch.object(socket, "getaddrinfo", return_value=four_parts("2001:db8::10")), mock.patch.object(
            socket, "socket"
        ) as made:
            self.connection().connect()
        made.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        made.return_value.connect.assert_called_once_with(("2001:db8::10", 443, 0, 0))

    def test_a_name_that_resolves_to_no_address_is_an_os_error_with_no_socket(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=[]), mock.patch.object(
            socket, "socket", side_effect=AssertionError("a socket was made")
        ):
            with self.assertRaises(OSError) as caught:
                self.connection().connect()
        self.assertEqual(str(caught.exception), transport.NO_ADDRESS_MESSAGE)
        self.assertEqual(self.context.server_names, [])


class ProxyUrlTest(unittest.TestCase):
    """The proxy URL forms are those of `spec.proxy.httpsProxy`. The cases of the operator's test are here."""

    def test_the_admitted_http_forms_give_the_host_and_the_port(self):
        cases = {
            PROXY_URL: PROXY,
            "http://10.50.0.10:3128": ("10.50.0.10", 3128),
            "http://10.50.0.10:3128/": ("10.50.0.10", 3128),
            "http://[fd00::10]:3128": ("fd00::10", 3128),
            "http://p:8080": ("p", 8080),
            "http://proxy.corp.example.:3128": ("proxy.corp.example.", 3128),
            "http://proxy.corp.example": ("proxy.corp.example", transport.PROXY_DEFAULT_PORT),
            "http://[fd00::10]/": ("fd00::10", transport.PROXY_DEFAULT_PORT),
            "http://proxy.corp.example:65535": ("proxy.corp.example", 65535),
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(transport.proxy_address(value), expected)

    def test_an_https_proxy_url_is_refused_with_its_own_word(self):
        # The operator admits this form. `http.client` sends CONNECT as plain
        # text, which a proxy that expects TLS does not read.
        for value in ("https://proxy.corp.example", "https://proxy.corp.example:3129", "https://[fd00::10]:3129/"):
            with self.subTest(value=value):
                with self.assertRaises(transport.ProxyRefused) as caught:
                    transport.proxy_address(value)
                self.assertEqual(caught.exception.reason, transport.PROXY_REFUSED_TLS)

    def test_each_other_form_is_refused(self):
        for value in (
            "",
            "proxy.corp.example:3128",
            "socks5://proxy.corp.example:1080",
            "HTTP://proxy.corp.example:3128",
            "http://user:pw@proxy.corp.example:3128",
            "http://user@proxy.corp.example:3128",
            "http://proxy.corp.example:3128/path",
            "http://proxy.corp.example:3128//",
            "http://proxy.corp.example:abc",
            "http://proxy.corp.example:123456",
            # Six digits, and a number in the range of a port.
            "http://proxy.corp.example:000080",
            "http://proxy.corp.example:99999",
            "http://proxy.corp.example:0",
            "http://proxy.corp.example:",
            "http://proxy.corp.example:\u0663128",  # a digit that is not ASCII
            "http://:::",
            "http://:3128",
            "http://proxy.corp.example:3128?x=1",
            "http://proxy corp:3128",
            "http://-proxy:3128",
            "http://proxy.corp.example..:3128",
            " http://proxy.corp.example:3128",
            "http://proxy.corp.example:3128\n",
            "http://[fd00::10",
            "http://[fd00::10]3128",
            "http://[fd00::10]:",
            "http://[not-an-address]:3128",
            "http://[::::]:3128",
            "http://[fe80::1%eth0]:3128",
            "http://" + "p" * 250,
        ):
            with self.subTest(value=value):
                with self.assertRaises(transport.ProxyRefused) as caught:
                    transport.proxy_address(value)
                self.assertEqual(caught.exception.reason, transport.PROXY_REFUSED_FORM)

    def test_a_refusal_holds_no_part_of_the_value(self):
        with self.assertRaises(transport.ProxyRefused) as caught:
            transport.proxy_address(f"http://user:{KEY}@proxy.corp.example:3128")
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn(KEY, repr(caught.exception))


class NoProxyRuleTest(unittest.TestCase):
    def test_entries_that_name_the_host(self):
        for no_proxy in (
            "*",
            "other.test, *",
            HOST,
            "example.com",
            "com",
            ".example.com",
            "*.example.com",
            "MCP.Example.COM",
            f" {HOST} ",
            f"other.test,{HOST}",
            f"{HOST}:443",
            "example.com:443",
            ".example.com:443",
            f"{HOST}:",
        ):
            with self.subTest(no_proxy=no_proxy):
                self.assertTrue(transport.no_proxy_matches(HOST, 443, no_proxy))
        self.assertTrue(transport.no_proxy_matches("MCP.Example.com", 443, "example.COM"))

    def test_entries_that_do_not_name_the_host(self):
        for no_proxy in (
            "",
            ",,",
            "example.org",
            "ample.com",
            "cp.example.com",
            # `.` or `*.` in front: the subdomains only, not the host itself.
            f".{HOST}",
            f"*.{HOST}",
            f"{HOST}:8443",
            "example.com:8443",
            f"{HOST}:0443",
            ":443",
            "*.",
            f"*{HOST}",
        ):
            with self.subTest(no_proxy=no_proxy):
                self.assertFalse(transport.no_proxy_matches(HOST, 443, no_proxy))
        # An entry with a port and no name names no host, also not a host
        # name with a dot at its end.
        self.assertFalse(transport.no_proxy_matches(f"{HOST}.", 443, ":443"))

    def test_an_address_or_a_range_entry_never_names_a_host_name(self):
        # An external entry has a host name. No name is resolved for the proxy choice.
        with mock.patch.object(socket, "getaddrinfo", side_effect=AssertionError("a name was resolved")):
            for no_proxy in ("0.0.0.0/0", "::/0", "10.0.0.0/8", "192.0.2.10", "[2001:db8::10]:443", "2001:db8::10"):
                with self.subTest(no_proxy=no_proxy):
                    self.assertFalse(transport.no_proxy_matches(HOST, 443, no_proxy))

    def test_an_address_or_a_range_entry_names_a_host_that_is_an_address(self):
        cases = (
            ("10.1.2.3", "10.0.0.0/8", True),
            ("10.1.2.3", "10.1.2.3/8", True),
            ("10.1.2.3", "192.168.0.0/16", False),
            ("10.1.2.3", "::/0", False),
            ("10.1.2.3", "10.1.2.3", True),
            ("10.1.2.3", "10.1.2.3:443", True),
            ("10.1.2.3", "10.1.2.3:8443", False),
            ("10.1.2.3", "10.1.2.4", False),
            ("fd00::5", "fd00::/8", True),
            ("fd00::5", "fd00::5", True),
            ("fd00::5", "FD00:0::5", True),
            ("fd00::5", "[fd00::5]:443", True),
            ("fd00::5", "[fd00::5]:8443", False),
            # As in Go: brackets with no port are no address form.
            ("fd00::5", "[fd00::5]", False),
            # A name entry does not name an address.
            ("10.1.2.3", "2.3", False),
            ("10.1.2.3", ".3", False),
        )
        for host, no_proxy, expected in cases:
            with self.subTest(host=host, no_proxy=no_proxy):
                self.assertEqual(transport.no_proxy_matches(host, 443, no_proxy), expected)


class ProxyChoiceTest(unittest.TestCase):
    def test_no_proxy_variable_gives_a_direct_connection(self):
        for environment in ({}, {"HTTPS_PROXY": ""}, {"HTTPS_PROXY": "", "https_proxy": ""}):
            with self.subTest(environment=environment):
                self.assertIsNone(transport.proxy_for(HOST, 443, environment))

    def test_only_the_https_proxy_variables_name_the_proxy(self):
        environment = {"HTTP_PROXY": PROXY_URL, "http_proxy": PROXY_URL, "ALL_PROXY": PROXY_URL, "all_proxy": PROXY_URL}
        self.assertIsNone(transport.proxy_for(HOST, 443, environment))

    def test_each_form_of_the_variable_names_the_proxy(self):
        self.assertEqual(transport.proxy_for(HOST, 443, {"HTTPS_PROXY": PROXY_URL}), PROXY)
        self.assertEqual(transport.proxy_for(HOST, 443, {"https_proxy": PROXY_URL}), PROXY)
        self.assertEqual(transport.proxy_for(HOST, 443, {"HTTPS_PROXY": "", "https_proxy": PROXY_URL}), PROXY)

    def test_the_upper_case_form_wins_when_the_two_differ(self):
        environment = {"https_proxy": "http://other.corp.example:8080", "HTTPS_PROXY": PROXY_URL}
        self.assertEqual(transport.proxy_for(HOST, 443, environment), PROXY)
        environment = {"HTTPS_PROXY": PROXY_URL, "NO_PROXY": "other.test", "no_proxy": "example.com"}
        self.assertEqual(transport.proxy_for(HOST, 443, environment), PROXY)

    def test_a_host_of_no_proxy_takes_the_direct_way(self):
        for name in ("NO_PROXY", "no_proxy"):
            with self.subTest(name=name):
                self.assertIsNone(transport.proxy_for(HOST, 443, {"HTTPS_PROXY": PROXY_URL, name: "localhost,.example.com"}))
                self.assertEqual(transport.proxy_for(HOST, 443, {"HTTPS_PROXY": PROXY_URL, name: "localhost,.svc"}), PROXY)
        self.assertEqual(transport.proxy_for(HOST, 443, {"HTTPS_PROXY": PROXY_URL, "NO_PROXY": f"{HOST}:8443"}), PROXY)

    def test_a_host_of_no_proxy_takes_the_direct_way_whatever_the_proxy_value_is(self):
        environment = {"HTTPS_PROXY": "https://proxy.corp.example:3129", "NO_PROXY": "example.com"}
        self.assertIsNone(transport.proxy_for(HOST, 443, environment))

    def test_a_proxy_value_in_a_refused_form_is_an_error_and_never_a_direct_connection(self):
        for value in ("https://proxy.corp.example:3129", "socks5://proxy.corp.example:1080", "proxy.corp.example:3128", " "):
            with self.subTest(value=value):
                with self.assertRaises(transport.ProxyRefused):
                    transport.proxy_for(HOST, 443, {"HTTPS_PROXY": value, "NO_PROXY": "other.test"})
        # A refused upper-case value does not pass the choice to the lower-case one.
        with self.assertRaises(transport.ProxyRefused):
            transport.proxy_for(HOST, 443, {"HTTPS_PROXY": "socks5://p:1080", "https_proxy": PROXY_URL})


class FakeProxy:
    """A listener on 127.0.0.1 for one connection: it records each request head and answers it.

    `answers` has one answer for each request head that the test sends, in
    order. The first one is the answer to `CONNECT` when the listener is a
    proxy. `heads` gets the lines of each head; `lines` is the first head.
    """

    TUNNEL_OPEN = b"HTTP/1.1 200 Connection established\r\n\r\n"
    TUNNEL_REFUSED = b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n"
    REQUEST_DONE = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"

    def __init__(self, test, answers=(TUNNEL_OPEN,)):
        self.answers = answers
        self.heads = []
        self.lines = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        test.addCleanup(self.listener.close)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.accepted = []
        test.addCleanup(self._close_accepted)
        threading.Thread(target=self._serve, daemon=True).start()

    def _close_accepted(self):
        for accepted in self.accepted:
            accepted.close()

    def _serve(self):
        try:
            accepted, _ = self.listener.accept()
        except OSError:
            return  # the test closed the listener with no connection
        self.accepted.append(accepted)
        received = b""
        for answer in self.answers:
            while b"\r\n\r\n" not in received:
                chunk = accepted.recv(4096)
                if not chunk:
                    return
                received += chunk
            head, _, received = received.partition(b"\r\n\r\n")
            lines = head.decode("ascii").split("\r\n")
            if not self.heads:
                self.lines.extend(lines)
            self.heads.append(lines)
            accepted.sendall(answer)


class ConnectionForTest(unittest.TestCase):
    def setUp(self):
        self.context = RecordingContext()

    def connection_for(self, entry, environment):
        connection = transport.connection_for(entry, environment, context=self.context, timeout=TIMEOUT_S)
        self.addCleanup(connection.close)
        return connection

    def loopback_only(self):
        """A patch of `socket.getaddrinfo` that resolves 127.0.0.1 and fails the test for each other host."""
        real_getaddrinfo = socket.getaddrinfo

        def getaddrinfo(host, *args, **kwargs):
            if host != "127.0.0.1":
                raise AssertionError("the broker resolved a host name")
            return real_getaddrinfo(host, *args, **kwargs)

        return mock.patch.object(socket, "getaddrinfo", side_effect=getaddrinfo)

    def test_with_a_proxy_the_connection_asks_the_proxy_for_a_tunnel_and_resolves_no_host_name(self):
        proxy = FakeProxy(self)
        with self.loopback_only() as getaddrinfo:
            connection = self.connection_for(external_entry(), {"HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}"})
            connection.connect()
        self.assertNotIsInstance(connection, transport.CheckedConnection)
        self.assertEqual((connection.host, connection.port), ("127.0.0.1", proxy.port))
        method, target, _version = proxy.lines[0].split(" ")
        self.assertEqual((method, target), ("CONNECT", f"{HOST}:443"))
        # The broker resolved the address of the proxy only. The proxy is on
        # the loopback here: behind a proxy the broker checks no address.
        self.assertEqual([call.args[0] for call in getaddrinfo.call_args_list], ["127.0.0.1"])
        # TLS is for the name of the entry, not for the proxy.
        self.assertEqual(self.context.server_names, [HOST])
        self.assertEqual(connection.sock.gettimeout(), TIMEOUT_S)

    def test_the_lower_case_variable_gives_the_tunnel_too(self):
        proxy = FakeProxy(self)
        with self.loopback_only():
            connection = self.connection_for(external_entry(), {"https_proxy": f"http://127.0.0.1:{proxy.port}"})
            connection.connect()
        self.assertEqual(proxy.lines[0].split(" ")[:2], ["CONNECT", f"{HOST}:443"])

    def test_one_request_through_the_tunnel_has_the_host_of_the_entry_and_the_key_in_one_header(self):
        proxy = FakeProxy(self, answers=(FakeProxy.TUNNEL_OPEN, FakeProxy.REQUEST_DONE))
        entry = external_entry()
        with self.loopback_only():
            connection = self.connection_for(entry, {"HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}"})
            connection.putrequest("POST", mcp_policy.request_target(entry), skip_accept_encoding=True)
            for name, value in transport.upstream_headers(entry, KEY, "2025-06-18"):
                connection.putheader(name, value)
            connection.putheader("Content-Length", "2")
            connection.endheaders(b"{}")
            response = connection.getresponse()
            response.read()
        self.assertEqual(response.status, 200)
        tunnel, request = proxy.heads
        self.assertEqual(tunnel[0].split(" ")[:2], ["CONNECT", f"{HOST}:443"])
        # The request came through the socket of the tunnel. Its `Host` line
        # has the host of the entry, and the key is in the header of the entry only.
        self.assertEqual(
            request,
            [
                "POST /v1/mcp HTTP/1.1",
                f"Host: {HOST}",
                f"X-Example-Key: {KEY}",
                "User-Agent: kube-agents-credential-proxy",
                "MCP-Protocol-Version: 2025-06-18",
                "Content-Length: 2",
            ],
        )
        self.assertFalse([line for line in tunnel if KEY in line])

    def test_a_proxy_that_refuses_the_tunnel_is_an_os_error_and_the_host_gets_no_connection(self):
        proxy = FakeProxy(self, answers=(FakeProxy.TUNNEL_REFUSED,))
        entry = external_entry()
        pairs = transport.upstream_headers(entry, KEY, "2025-06-18")
        with self.loopback_only() as getaddrinfo:
            connection = self.connection_for(entry, {"HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}"})
            with self.assertRaises(OSError) as caught:
                connection.request("POST", mcp_policy.request_target(entry), body=b"{}", headers=dict(pairs))
        # The broker resolved the proxy only, made no TLS, and sent the proxy the CONNECT only.
        self.assertEqual([call.args[0] for call in getaddrinfo.call_args_list], ["127.0.0.1"])
        self.assertEqual(self.context.server_names, [])
        self.assertEqual(len(proxy.heads), 1)
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn(KEY, repr(caught.exception))
        self.assertFalse([line for line in proxy.lines if KEY in line])

    def test_with_no_proxy_the_connection_is_the_checked_one(self):
        for environment in ({}, {"HTTPS_PROXY": PROXY_URL, "NO_PROXY": "example.com"}, {"https_proxy": PROXY_URL, "no_proxy": HOST}):
            with self.subTest(environment=environment):
                connection = self.connection_for(external_entry(), environment)
                self.assertIsInstance(connection, transport.CheckedConnection)
                self.assertEqual((connection.host, connection.port, connection.timeout), (HOST, 443, TIMEOUT_S))

    def test_a_host_of_no_proxy_does_not_reach_the_proxy(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        environment = {"HTTPS_PROXY": f"http://127.0.0.1:{port}", "NO_PROXY": "example.com"}
        connection = self.connection_for(external_entry(), environment)
        # The direct way has the address check: the name resolves to the loopback here.
        with mock.patch.object(socket, "getaddrinfo", return_value=resolved(("127.0.0.1", port))):
            with self.assertRaises(transport.AddressRefused):
                connection.connect()
        listener.setblocking(False)
        with self.assertRaises(BlockingIOError):
            listener.accept()

    def test_a_proxy_value_in_a_refused_form_gives_no_connection(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        for value in (f"https://127.0.0.1:{port}", f"socks5://127.0.0.1:{port}", f"127.0.0.1:{port}"):
            with self.subTest(value=value):
                with mock.patch.object(socket, "socket", side_effect=AssertionError("a socket was made")):
                    with self.assertRaises(transport.ProxyRefused):
                        transport.connection_for(external_entry(), {"HTTPS_PROXY": value}, context=self.context, timeout=TIMEOUT_S)
        listener.setblocking(False)
        with self.assertRaises(BlockingIOError):
            listener.accept()

    def test_an_entry_that_is_not_external_gets_no_connection(self):
        for entry in mcp_policy.MCP_SERVERS:
            if mcp_policy.is_external(entry):
                continue
            with self.subTest(entry=entry.name):
                for environment in ({}, {"HTTPS_PROXY": PROXY_URL}):
                    with self.assertRaises(transport.NotExternalEntry):
                        transport.connection_for(entry, environment, context=self.context, timeout=TIMEOUT_S)
        # An external entry of the table has no host before `at_site`.
        with self.assertRaises(transport.NotExternalEntry):
            transport.connection_for(external_entry(host=""), {}, context=self.context, timeout=TIMEOUT_S)


class KeyReadTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = os.path.join(folder.name, "root")
        os.mkdir(self.root)

    def write(self, content, name="example", root=None):
        folder = os.path.join(root or self.root, name)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, transport.CREDENTIAL_FILE_NAME), "wb") as stream:
            stream.write(content)

    def read(self, name="example"):
        return transport.read_credential_file(name, self.root)

    def test_the_key_of_the_file(self):
        self.write(KEY.encode())
        self.assertEqual(self.read(), transport.KeyRead(KEY))
        self.assertEqual(self.read().reason, "")

    def test_the_file_is_read_at_each_call(self):
        self.write(KEY.encode())
        self.assertEqual(self.read().api_key, KEY)
        self.write(b"test-key-second")
        self.assertEqual(self.read().api_key, "test-key-second")

    def test_one_line_break_at_the_end_is_removed(self):
        for content in (b"test-key-value\n", b"test-key-value\r\n"):
            with self.subTest(content=content):
                self.write(content)
                self.assertEqual(self.read(), transport.KeyRead(KEY))

    def test_a_second_line_break_stays_and_is_a_control_character(self):
        for content in (b"test-key-value\n\n", b"test-key-value\r\n\r\n", b"test-key-value\n\r\n", b"test-key-value\r", b"\ntest-key-value"):
            with self.subTest(content=content):
                self.write(content)
                self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_CONTROL_CHARACTER))

    def test_an_empty_value_is_no_key(self):
        for content in (b"", b"\n", b"\r\n"):
            with self.subTest(content=content):
                self.write(content)
                self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_EMPTY))

    def test_no_file_is_no_key(self):
        self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_NO_FILE))
        os.mkdir(os.path.join(self.root, "example"))
        self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_NO_FILE))
        # A folder in the place of the file: the read fails.
        os.mkdir(os.path.join(self.root, "example", transport.CREDENTIAL_FILE_NAME))
        self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_NO_FILE))

    def test_a_name_that_is_not_one_plain_segment_is_refused(self):
        # A key that such a name would reach, outside the root and below it.
        self.write(KEY.encode(), name="outside", root=os.path.dirname(self.root))
        self.write(KEY.encode(), name=os.path.join("example", "deeper"))
        self.write(KEY.encode(), name="example")
        for name in ("", ".", "..", "../outside", "example/deeper", "example/", "/example", "./example", "example\\deeper",
                     "example\x00", os.path.join(self.root, "example"), None, 7, b"example"):
            with self.subTest(name=name):
                self.assertEqual(self.read(name), transport.KeyRead(None, transport.KEY_BAD_NAME))

    def test_a_name_that_no_file_path_can_hold_is_refused_and_the_read_does_not_raise(self):
        # A lone surrogate: `open` raises a ValueError for such a path.
        for name in ("\ud800", "example\udfff"):
            with self.subTest(name=ascii(name)):
                self.assertEqual(self.read(name), transport.KeyRead(None, transport.KEY_BAD_NAME))

    def test_a_key_file_behind_symbolic_links_is_read(self):
        # The form of a Secret mount: the file is a link into a `..data` folder, which is a link too.
        folder = os.path.join(self.root, "example")
        os.makedirs(os.path.join(folder, "..2026_12_15"))
        with open(os.path.join(folder, "..2026_12_15", transport.CREDENTIAL_FILE_NAME), "wb") as stream:
            stream.write(KEY.encode() + b"\n")
        os.symlink("..2026_12_15", os.path.join(folder, "..data"))
        os.symlink(os.path.join("..data", transport.CREDENTIAL_FILE_NAME), os.path.join(folder, transport.CREDENTIAL_FILE_NAME))
        self.assertEqual(self.read(), transport.KeyRead(KEY))

    def test_a_space_inside_and_at_the_end_stays_in_the_value(self):
        for content, api_key in ((b"test key value \n", "test key value "), (b" test-key-value", " test-key-value"), (b" ", " ")):
            with self.subTest(content=content):
                self.write(content)
                self.assertEqual(self.read(), transport.KeyRead(api_key))

    def test_a_control_character_is_no_key(self):
        for content in (b"test\tkey", b"test\x00key", b"test\x1bkey", b"test\x7fkey", "test\u0085key".encode(), b"test\nkey\n"):
            with self.subTest(content=content):
                self.write(content)
                self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_CONTROL_CHARACTER))

    def test_a_value_that_cannot_go_into_a_header_line_is_no_key(self):
        for content in (
            b"test-\xff-key",
            b"\xfe\xfftest",
            "test-key-\u20ac".encode(),
            "test-key-\u2028".encode(),
            # A character outside printable ASCII, also one of Latin-1: the
            # bytes of the header line would not be the bytes of the file.
            "test-key-\u00e9".encode(),
            "test-key-\u00a0".encode(),
            "\ufefftest-key-value".encode(),
        ):
            with self.subTest(content=content):
                self.write(content)
                self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_NOT_SENDABLE))
        # Each printable ASCII character goes into a header line as it is.
        printable = "".join(chr(code) for code in range(0x20, 0x7F))
        self.write(printable.encode())
        self.assertEqual(self.read(), transport.KeyRead(printable))

    def test_a_value_over_the_bound_is_no_key(self):
        self.write(b"k" * transport.CREDENTIAL_FILE_MAX_BYTES)
        self.assertEqual(self.read().api_key, "k" * transport.CREDENTIAL_FILE_MAX_BYTES)
        self.write(b"k" * (transport.CREDENTIAL_FILE_MAX_BYTES + 1))
        self.assertEqual(self.read(), transport.KeyRead(None, transport.KEY_TOO_LONG))

    def test_no_reason_and_no_text_form_holds_the_value(self):
        for content in (
            KEY.encode(),
            KEY.encode() + b"\n\n",
            KEY.encode() + b"\x00",
            KEY.encode() + b"\xff",
            (KEY + "\u20ac").encode(),
            KEY.encode() * transport.CREDENTIAL_FILE_MAX_BYTES,
        ):
            with self.subTest(content=content[:32]):
                self.write(content)
                with self.assertNoLogs():
                    result = self.read()
                for text in (result.reason, repr(result), str(result)):
                    self.assertNotIn(KEY, text)

    def test_the_default_root_is_the_mount_path_of_the_operator(self):
        self.assertEqual(transport.CREDENTIAL_ROOT_PATH, "/var/run/kube-agents/external-mcp-credentials")
        self.assertEqual(transport.CREDENTIAL_FILE_NAME, "credential")
        with mock.patch("builtins.open", side_effect=FileNotFoundError) as opened:
            self.assertEqual(transport.read_credential_file("example"), transport.KeyRead(None, transport.KEY_NO_FILE))
        opened.assert_called_once_with("/var/run/kube-agents/external-mcp-credentials/example/credential", "rb")


class UpstreamHeadersTest(unittest.TestCase):
    def test_the_pairs_for_an_entry(self):
        self.assertEqual(
            transport.upstream_headers(external_entry(), KEY, "2025-06-18"),
            (("X-Example-Key", KEY), ("User-Agent", "kube-agents-credential-proxy"), ("MCP-Protocol-Version", "2025-06-18")),
        )

    def test_the_key_is_only_in_the_header_of_the_entry_behind_its_prefix(self):
        entry = external_entry(header="Authorization", header_value_prefix="Bearer ")
        pairs = transport.upstream_headers(entry, KEY, None)
        self.assertEqual(pairs, (("Authorization", f"Bearer {KEY}"), ("User-Agent", transport.USER_AGENT)))
        self.assertEqual([name for name, value in pairs if KEY in value], ["Authorization"])

    def test_no_authorization_and_no_google_header_unless_the_entry_names_it(self):
        names = {name.lower() for name, _ in transport.upstream_headers(external_entry(), KEY, "2025-06-18")}
        self.assertEqual(names, {"x-example-key", "user-agent", "mcp-protocol-version"})

    def test_the_protocol_version_is_sent_only_in_its_shape(self):
        for value in (None, "", "2025-6-18", "2025-06-18\n", "2025-06-18 x", " 2025-06-18", "x2025-06-18",
                      "2025-06-18\r\nX-Injected: 1", "\uff12\uff10\uff12\uff15-06-18", 20250618, b"2025-06-18"):
            with self.subTest(value=value):
                pairs = transport.upstream_headers(external_entry(), KEY, value)
                self.assertEqual([name for name, _ in pairs], ["X-Example-Key", "User-Agent"])

    def test_an_entry_that_is_not_external_is_refused(self):
        for entry in mcp_policy.MCP_SERVERS:
            if mcp_policy.is_external(entry):
                continue
            with self.subTest(entry=entry.name):
                with self.assertRaises(transport.NotExternalEntry) as caught:
                    transport.upstream_headers(entry, KEY, "2025-06-18")
                self.assertNotIn(KEY, str(caught.exception))

    def test_a_google_entry_with_a_header_name_gets_no_key(self):
        # The entry has a header name, so only its credential mode refuses it.
        entry = dataclasses.replace(mcp_policy.server("gke"), header="X-Example-Key")
        self.assertFalse(mcp_policy.is_external(entry))
        with self.assertRaises(transport.NotExternalEntry):
            transport.upstream_headers(entry, KEY, "2025-06-18")

    def test_an_external_entry_with_no_header_name_is_refused(self):
        with self.assertRaises(transport.NotExternalEntry):
            transport.upstream_headers(external_entry(header=""), KEY, "2025-06-18")

    def test_a_key_that_cannot_go_into_a_header_is_refused_with_no_value_in_the_text(self):
        cases = {
            "": transport.KEY_EMPTY,
            f"{KEY}\r\nX-Injected: 1": transport.KEY_CONTROL_CHARACTER,
            f"{KEY}\n": transport.KEY_CONTROL_CHARACTER,
            f"{KEY}\u20ac": transport.KEY_NOT_SENDABLE,
            f"{KEY}\u00e9": transport.KEY_NOT_SENDABLE,
            None: transport.KEY_NOT_SENDABLE,
            KEY.encode(): transport.KEY_NOT_SENDABLE,
        }
        for api_key, reason in cases.items():
            with self.subTest(reason=reason):
                with self.assertRaises(transport.KeyRefused) as caught:
                    transport.upstream_headers(external_entry(), api_key, None)
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn(KEY, str(caught.exception))
                self.assertNotIn(KEY, repr(caught.exception))

    def test_the_pairs_go_out_as_the_header_lines_of_a_request_of_http_client(self):
        listener = FakeProxy(self, answers=(FakeProxy.REQUEST_DONE,))
        entry = external_entry(header="Authorization", header_value_prefix="Bearer ")
        # Each printable ASCII character but the space at the two ends.
        api_key = "".join(chr(code) for code in range(0x21, 0x7F)) + " " + KEY
        connection = http.client.HTTPConnection("127.0.0.1", listener.port, timeout=TIMEOUT_S)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/v1/mcp", skip_accept_encoding=True)
        for name, value in transport.upstream_headers(entry, api_key, "2025-06-18"):
            connection.putheader(name, value)
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 200)
        self.assertEqual(
            listener.lines,
            [
                "POST /v1/mcp HTTP/1.1",
                f"Host: 127.0.0.1:{listener.port}",
                f"Authorization: Bearer {api_key}",
                "User-Agent: kube-agents-credential-proxy",
                "MCP-Protocol-Version: 2025-06-18",
            ],
        )


class CopiesInStepTest(unittest.TestCase):
    """Two values of the module are copies of values of other files. These tests hold them in step."""

    def test_each_metadata_address_of_the_transcript_list_is_refused_as_metadata(self):
        addresses = []
        for host in worker_transcript.METADATA_SERVER_HOSTS:
            try:
                addresses.append(ipaddress.ip_address(host))
            except ValueError:
                continue  # a host name of the metadata server, not an address
        self.assertEqual(frozenset(addresses), transport.METADATA_ADDRESSES)
        self.assertGreaterEqual(len(addresses), 3)
        for address in addresses:
            with self.subTest(address=str(address)):
                self.assertEqual(transport.refused_address(str(address)), transport.ADDRESS_METADATA)

    def test_the_key_path_is_the_file_that_the_operator_mounts(self):
        objects = [item for item in yaml.safe_load_all(OPERATOR_RENDERED_MANIFEST.read_text(encoding="utf-8")) if item]
        lists = [item["data"][OPERATOR_LIST_KEY] for item in objects if OPERATOR_LIST_KEY in (item.get("data") or {})]
        self.assertEqual(len(lists), 1)
        servers = json.loads(lists[0])["servers"]
        self.assertTrue(servers)
        pods = [item["spec"]["template"]["spec"] for item in objects if "template" in (item.get("spec") or {})]
        for server in servers:
            with self.subTest(server=server["name"]):
                volume = OPERATOR_CREDENTIAL_VOLUME_PREFIX + server["name"]
                # Each mount of the credential volume of the server in a rendered pod, with each item of its Secret.
                mounted = [
                    (mount, item)
                    for pod in pods
                    for declared in pod.get("volumes", [])
                    if declared["name"] == volume
                    for item in declared["secret"]["items"]
                    for container in pod.get("initContainers", []) + pod["containers"]
                    for mount in container.get("volumeMounts", [])
                    if mount["name"] == volume
                ]
                self.assertEqual(len(mounted), 1, mounted)
                mount, item = mounted[0]
                # The file is the path of the item below the mount path. With a subPath it is not.
                self.assertNotIn("subPath", mount)
                with mock.patch("builtins.open", side_effect=FileNotFoundError) as opened:
                    transport.read_credential_file(server["name"])
                opened.assert_called_once_with(mount["mountPath"] + "/" + item["path"], "rb")


if __name__ == "__main__":
    unittest.main()
