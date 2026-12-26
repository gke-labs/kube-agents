#!/usr/bin/env python3
"""The transport pieces for an external MCP server: the connection, the key and the headers.

An external entry of `mcp_policy` is a vendor's hosted MCP server outside
Google. This module holds what the credential proxy needs to send one request
to such a host. It builds three decisions of
docs/designs/external-mcp-servers.md:

- **The address check.** With no proxy, the broker refuses a connection to a
  loopback, a link-local or a metadata address. The check is at each call, on
  the address of the connection and not on the name.
- **The proxy.** For an external host only, the broker uses the `HTTPS_PROXY`
  value of its environment and obeys `NO_PROXY`. Behind a proxy, the proxy
  resolves the name, and the broker checks no address.
- **The key and the headers.** The broker reads one key from a file at each
  call and sends it in the one header that the entry names. The Google token
  and `X-Goog-User-Project` never go to an external host. The broker sends
  its own `User-Agent`, and of the caller's headers only
  `MCP-Protocol-Version`, with its shape check.

No request path calls this module yet. `GoogleApiRelay.external_connection`
calls `connection_for`, and no handler calls that method.

The caller gives the TLS context to each function that connects. This module
makes no TLS context. `GoogleApiRelay` gives its context for external entries,
which trusts the CA bundle of `spec.proxy` when the admin set it (row 21 of the
design), and not its context for Google hosts. It reads no environment
variable itself: the caller passes the environment as a mapping.

Standard library only, like `mcp_policy`: the process holding the credential
imports it, and so do its tests.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import ssl
import string
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping

import mcp_policy

# The metadata server addresses that the tree names (METADATA_SERVER_HOSTS of
# worker_transcript.py), as addresses. The third one is not link-local.
METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(address) for address in ("169.254.169.254", "169.254.169.252", "fd20:ce::254")
)
# Why `refused_address` refuses an address: one word for a log line.
ADDRESS_METADATA = "metadata"
ADDRESS_LOOPBACK = "loopback"
ADDRESS_LINK_LOCAL = "link-local"
# The unspecified address (0.0.0.0, ::): a connect to it reaches the local host.
ADDRESS_UNSPECIFIED = "unspecified"
ADDRESS_NOT_AN_ADDRESS = "not-an-address"
# The text of the OSError for a name that the name service gives no address for.
NO_ADDRESS_MESSAGE = "the name resolved to no address"

# The variables that name the proxy and the hosts that bypass it. The operator
# sets each one in both forms, with one value; the first form that has a
# value wins, so the upper-case form wins when the two differ.
PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy")
NO_PROXY_VARIABLES = ("NO_PROXY", "no_proxy")
# The proxy URL forms: what `spec.proxy.httpsProxy` of the PlatformAgent
# admits. A scheme, a host (a name, an IPv4 address or an IPv6 address in
# brackets), a port or none, one `/` at the end or none. No user, no path.
PROXY_SCHEME_SEPARATOR = "://"
PROXY_SCHEME_PLAIN = "http"
# `http.client` sends `CONNECT` as plain text, and a proxy behind an `https`
# URL expects TLS first. So this form gets a refusal, not a tunnel.
PROXY_SCHEME_TLS = "https"
PROXY_URL_MAX_LENGTH = 255
PROXY_URL_END = "/"
# The port of an `http` proxy URL that names none.
PROXY_DEFAULT_PORT = 80
PROXY_HOST_EDGE_CHARACTERS = frozenset(string.ascii_letters + string.digits)
PROXY_HOST_CHARACTERS = PROXY_HOST_EDGE_CHARACTERS | frozenset(".-")
PROXY_IPV6_CHARACTERS = frozenset(string.hexdigits + ":.")
HOST_ROOT_DOT = "."
IPV6_OPEN = "["
IPV6_CLOSE = "]"
PORT_SEPARATOR = ":"
PORT_DIGITS = frozenset(string.digits)
PORT_MAX_DIGITS = 5
PORT_MAX = 65535
# Why `proxy_address` refuses a proxy URL: one word for a log line.
PROXY_REFUSED_FORM = "proxy-url-form"
PROXY_REFUSED_TLS = "proxy-url-https"

# The parts of a NO_PROXY value. The rule is the one of Go's
# `golang.org/x/net/http/httpproxy`, which the gateway and kube-proxy use.
NO_PROXY_SEPARATOR = ","
NO_PROXY_EVERY_HOST = "*"
NO_PROXY_SUBDOMAINS_PREFIX = "*."
NO_PROXY_NETWORK_MARK = "/"
DOMAIN_SEPARATOR = "."

# Where the operator mounts the key of each external entry:
# <root>/<entry name>/<file name>. One Secret key, one file.
CREDENTIAL_ROOT_PATH = "/var/run/kube-agents/external-mcp-credentials"
CREDENTIAL_FILE_NAME = "credential"
# The most bytes the key file may hold. A header line of this length is past
# what common servers accept, so a longer file is not a key.
CREDENTIAL_FILE_MAX_BYTES = 8 * 1024
CREDENTIAL_FILE_OPEN_MODE = "rb"
CREDENTIAL_FILE_ENCODING = "utf-8"
# The line breaks at the end of a key file. `read_credential_file` removes one.
LINE_BREAKS = ("\r\n", "\n")
# The Unicode category of a control character.
CONTROL_CATEGORY = "Cc"
# The characters of a key: printable ASCII, from the space to `~`. The file
# is read as UTF-8 and `http.client` writes a header value as Latin-1, so
# another character would go out with other bytes than the file has.
KEY_FIRST_CHARACTER = " "
KEY_LAST_CHARACTER = "~"
# Characters that no entry name holds: with one, the name is not one path segment.
NAME_REFUSED_CHARACTERS = frozenset("/\\\x00")
# Why `read_credential_file` gives no key: one word for a log line. A later
# change turns each into a failure word of `mcp_policy`.
KEY_BAD_NAME = "bad-name"
KEY_NO_FILE = "no-file"
KEY_TOO_LONG = "too-long"
KEY_EMPTY = "empty"
KEY_CONTROL_CHARACTER = "control-character"
KEY_NOT_SENDABLE = "not-sendable"

# The headers that the broker writes for an external host besides the key.
# The `User-Agent` value names the broker, in the form of feedback_broker.py.
USER_AGENT_HEADER = "User-Agent"
USER_AGENT = "kube-agents-credential-proxy"
PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
# Why `upstream_headers` and `connection_for` refuse an entry.
ENTRY_NOT_EXTERNAL = "not-an-external-entry"


class ExternalTransportError(OSError):
    """A connection for an external entry that this module does not make.

    `reason` is a word of this module. The text holds that word and no value
    of the environment, of the name service or of the caller.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AddressRefused(ExternalTransportError):
    """A resolved address of the host is one that `refused_address` refuses."""


class ProxyRefused(ExternalTransportError):
    """The proxy value of the environment is not in a form this module uses."""


class NotExternalEntry(ValueError):
    """The entry is not an external entry with a host: it gets no key and no proxy."""


class KeyRefused(ValueError):
    """A key that cannot go into a header. The text holds the reason word and not the key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class KeyRead:
    """What one read of a key file gave: the key, or the reason word for no key."""

    api_key: str | None = field(repr=False)  # never in the text form of the object
    reason: str = ""


def refused_address(address: Any) -> str | None:
    """Why the broker refuses a direct connection to `address`, or None when it does not.

    `address` is one IPv4 or IPv6 address text. Refused: a metadata address,
    a loopback address, a link-local address, the unspecified address, the
    IPv4-mapped IPv6 form of each, and a text that is not an address. An IPv6
    address can have one scope that is not empty, as in `fe80::1%eth0`; each
    other text with `%` is not an address.

    Each other address passes. This check does not refuse private ranges, the
    Service and Pod ranges of a cluster or the address of its API server: the
    design keeps those for a later design.
    """
    if not isinstance(address, str):
        return ADDRESS_NOT_AN_ADDRESS
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return ADDRESS_NOT_AN_ADDRESS
    if isinstance(ip, ipaddress.IPv6Address):
        # The scope of an address does not change its class: the number of the address has no scope.
        ip = ipaddress.IPv6Address(int(ip))
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
    if ip in METADATA_ADDRESSES:
        return ADDRESS_METADATA
    if ip.is_loopback:
        return ADDRESS_LOOPBACK
    if ip.is_link_local:
        return ADDRESS_LINK_LOCAL
    if ip.is_unspecified:
        return ADDRESS_UNSPECIFIED
    return None


def _checked_socket(host: str, port: int, timeout: float | None) -> socket.socket:
    """A TCP socket to `host`, connected to an address that passed `refused_address`.

    The name is resolved one time. Each resolved address is checked before a
    connect to any of them, and one refused address refuses the call. The
    connect goes to the resolved address itself, so the name is not resolved
    a second time.
    """
    resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for *_, address in resolved:
        reason = refused_address(address[0])
        if reason is not None:
            raise AddressRefused(reason)
    failure: OSError | None = None
    for family, kind, protocol, _, address in resolved:
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(timeout)
            sock.connect(address)
            # As `http.client` does: a request goes out in more than one write.
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            sock.close()
            failure = exc
            continue
        return sock
    if failure is None:
        raise OSError(NO_ADDRESS_MESSAGE)
    raise failure


class CheckedConnection(http.client.HTTPSConnection):
    """A direct TLS connection to an external host, with the address check before a connect.

    TLS is made with the name of the entry as the server name, and with the
    context that the caller gives. The timeout is the caller's.
    """

    def __init__(self, host: str, port: int, *, timeout: float | None, context: ssl.SSLContext) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._caller_context = context

    def connect(self) -> None:
        sock = _checked_socket(self.host, self.port, self.timeout)
        try:
            self.sock = self._caller_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def proxy_address(value: str) -> tuple[str, int]:
    """The (host, port) of the proxy URL `value`. Raises `ProxyRefused` for a form it does not use.

    The forms are those of `spec.proxy.httpsProxy`. An `https` URL is one of
    them and is refused here (PROXY_SCHEME_TLS says why). The port is 1 to
    PORT_MAX. An IPv6 host comes back with no brackets.
    """
    scheme, separator, rest = value.partition(PROXY_SCHEME_SEPARATOR)
    if len(value) > PROXY_URL_MAX_LENGTH or not separator:
        raise ProxyRefused(PROXY_REFUSED_FORM)
    if scheme == PROXY_SCHEME_TLS:
        raise ProxyRefused(PROXY_REFUSED_TLS)
    if scheme != PROXY_SCHEME_PLAIN:
        raise ProxyRefused(PROXY_REFUSED_FORM)
    if rest.endswith(PROXY_URL_END):
        rest = rest[: -len(PROXY_URL_END)]
    if rest.startswith(IPV6_OPEN):
        host, closed, port_part = rest[len(IPV6_OPEN) :].partition(IPV6_CLOSE)
        if not closed or not host or not set(host) <= PROXY_IPV6_CHARACTERS:
            raise ProxyRefused(PROXY_REFUSED_FORM)
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ProxyRefused(PROXY_REFUSED_FORM) from None
        if port_part and not port_part.startswith(PORT_SEPARATOR):
            raise ProxyRefused(PROXY_REFUSED_FORM)
        has_port, port_text = bool(port_part), port_part[len(PORT_SEPARATOR) :]
    else:
        host, colon, port_text = rest.partition(PORT_SEPARATOR)
        name = host[: -len(HOST_ROOT_DOT)] if host.endswith(HOST_ROOT_DOT) else host
        if (
            not name
            or not set(name) <= PROXY_HOST_CHARACTERS
            or name[0] not in PROXY_HOST_EDGE_CHARACTERS
            or name[-1] not in PROXY_HOST_EDGE_CHARACTERS
        ):
            raise ProxyRefused(PROXY_REFUSED_FORM)
        has_port = bool(colon)
    if not has_port:
        return host, PROXY_DEFAULT_PORT
    if not port_text or len(port_text) > PORT_MAX_DIGITS or not set(port_text) <= PORT_DIGITS:
        raise ProxyRefused(PROXY_REFUSED_FORM)
    port = int(port_text)
    if not 1 <= port <= PORT_MAX:
        raise ProxyRefused(PROXY_REFUSED_FORM)
    return host, port


def _address_or_none(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _entry_host_and_port(entry: str) -> tuple[str, str]:
    """One NO_PROXY entry as (host, port text), split as Go's `net.SplitHostPort` splits it.

    The port text is "" for an entry that names no port. An IPv6 address has
    a port only in the form `[address]:port`.
    """
    head, colon, port = entry.rpartition(PORT_SEPARATOR)
    if not colon:
        return entry, ""
    if head.startswith(IPV6_OPEN) and head.endswith(IPV6_CLOSE):
        return head[len(IPV6_OPEN) : -len(IPV6_CLOSE)], port
    if PORT_SEPARATOR in head or IPV6_OPEN in head or IPV6_CLOSE in head:
        return entry, ""
    return head, port


def no_proxy_matches(host: str, port: int, no_proxy: str) -> bool:
    """True when the NO_PROXY value `no_proxy` names `host` at `port`.

    The rule of Go's `httpproxy` package, with no letter case:

    - `*` as an entry names each host.
    - A host name names that host and its subdomains.
    - An entry with `.` or `*.` in front names the subdomains only.
    - An entry with a port (`host:port`) names that port only.
    - An IP address or a CIDR range names only a host that is itself an
      address text.

    No name is resolved here. An external entry has a host name, so an address
    entry or a range entry does not name it.
    """
    host = host.lower()
    host_address = _address_or_none(host)
    entries = [entry.strip().lower() for entry in no_proxy.split(NO_PROXY_SEPARATOR)]
    if NO_PROXY_EVERY_HOST in entries:
        return True
    for entry in entries:
        if not entry:
            continue
        if NO_PROXY_NETWORK_MARK in entry:
            try:
                network = ipaddress.ip_network(entry, strict=False)
            except ValueError:
                network = None
            if network is not None:
                if host_address is not None and host_address in network:
                    return True
                continue
        name, entry_port = _entry_host_and_port(entry)
        if not name or (entry_port and entry_port != str(port)):
            continue
        entry_address = _address_or_none(name)
        if entry_address is not None:
            if host_address == entry_address:
                return True
            continue
        if host_address is not None:
            continue
        if name.startswith(NO_PROXY_SUBDOMAINS_PREFIX):
            name = name[len(NO_PROXY_EVERY_HOST) :]
        if name.startswith(DOMAIN_SEPARATOR):
            if host.endswith(name):
                return True
        elif host == name or host.endswith(DOMAIN_SEPARATOR + name):
            return True
    return False


def _first_value(environment: Mapping[str, str], names: tuple[str, ...]) -> str:
    """The value of the first of `names` that `environment` sets to a text that is not empty, or ""."""
    for name in names:
        value = environment.get(name)
        if isinstance(value, str) and value:
            return value
    return ""


def proxy_for(host: str, port: int, environment: Mapping[str, str]) -> tuple[str, int] | None:
    """The proxy (host, port) for a connection to `host` at `port`, or None for a direct connection.

    None when `environment` names no proxy, or when its NO_PROXY value names
    the host. The NO_PROXY value is read first, so a host that it names takes
    the direct way whatever the proxy value is. Raises `ProxyRefused` for a
    proxy value in a form that `proxy_address` refuses: a direct connection
    never takes the place of such a proxy.
    """
    value = _first_value(environment, PROXY_VARIABLES)
    if not value:
        return None
    if no_proxy_matches(host, port, _first_value(environment, NO_PROXY_VARIABLES)):
        return None
    return proxy_address(value)


def connection_for(
    entry: mcp_policy.McpServer,
    environment: Mapping[str, str],
    *,
    context: ssl.SSLContext,
    timeout: float | None,
) -> http.client.HTTPSConnection:
    """A fresh connection for the external entry `entry`: through the proxy, or direct.

    With a proxy (`proxy_for`), the connection goes to the proxy and asks it
    for a tunnel to the host of the entry. The proxy resolves the name, and
    this module checks no address. With no proxy, the connection is a
    `CheckedConnection`. On both ways TLS is made with `context` and with the
    name of the entry as the server name, and `timeout` bounds each socket
    operation. Raises `NotExternalEntry` for an entry that is not external or
    has no host.
    """
    if not mcp_policy.is_external(entry) or not entry.host:
        raise NotExternalEntry(ENTRY_NOT_EXTERNAL)
    proxy = proxy_for(entry.host, entry.port, environment)
    if proxy is None:
        return CheckedConnection(entry.host, entry.port, timeout=timeout, context=context)
    proxy_host, proxy_port = proxy
    connection = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout, context=context)
    connection.set_tunnel(entry.host, entry.port)
    return connection


def key_fault(api_key: Any) -> str | None:
    """Why `api_key` cannot be the key of a request, as a reason word, or None when it can.

    A key is a text that is not empty, has no control character and has
    printable ASCII characters only. A space is one of them: a space inside
    or at an end of a key stays in the value.
    """
    if not isinstance(api_key, str):
        return KEY_NOT_SENDABLE
    if not api_key:
        return KEY_EMPTY
    if any(unicodedata.category(character) == CONTROL_CATEGORY for character in api_key):
        return KEY_CONTROL_CHARACTER
    if not all(KEY_FIRST_CHARACTER <= character <= KEY_LAST_CHARACTER for character in api_key):
        return KEY_NOT_SENDABLE
    return None


def read_credential_file(name: Any, root: str = CREDENTIAL_ROOT_PATH) -> KeyRead:
    """The key of the external entry `name`, read from its file now, or the reason for no key.

    The path is `<root>/<name>/credential` and comes from the name only. A
    name that is not one plain path segment is refused. The read is bounded.
    One line break at the end of the value is removed, and no more. No reason
    word holds a part of the value. Never raises.
    """
    if (
        not isinstance(name, str)
        or not name
        or name in mcp_policy.PATH_DOT_SEGMENTS
        or NAME_REFUSED_CHARACTERS & set(name)
    ):
        return KeyRead(None, KEY_BAD_NAME)
    try:
        with open(os.path.join(root, name, CREDENTIAL_FILE_NAME), CREDENTIAL_FILE_OPEN_MODE) as stream:
            api_key_bytes = stream.read(CREDENTIAL_FILE_MAX_BYTES + 1)
    except ValueError:
        # A name that no file path can hold, such as one with a lone surrogate.
        return KeyRead(None, KEY_BAD_NAME)
    except OSError:
        return KeyRead(None, KEY_NO_FILE)
    if len(api_key_bytes) > CREDENTIAL_FILE_MAX_BYTES:
        return KeyRead(None, KEY_TOO_LONG)
    try:
        api_key = api_key_bytes.decode(CREDENTIAL_FILE_ENCODING)
    except UnicodeDecodeError:
        return KeyRead(None, KEY_NOT_SENDABLE)
    for line_break in LINE_BREAKS:
        if api_key.endswith(line_break):
            api_key = api_key[: -len(line_break)]
            break
    fault = key_fault(api_key)
    if fault is not None:
        return KeyRead(None, fault)
    return KeyRead(api_key)


def upstream_headers(
    entry: mcp_policy.McpServer, api_key: str, protocol_version: Any
) -> tuple[tuple[str, str], ...]:
    """The header pairs that the broker chooses for one request to the external entry `entry`.

    The key goes into the one header of the entry, behind the prefix of the
    entry, and into no other pair. `User-Agent` is the broker's own.
    `protocol_version` is the caller's `MCP-Protocol-Version` value or None;
    it is sent only in the shape `mcp_policy.PROTOCOL_VERSION_SHAPE`. Raises
    `NotExternalEntry` for an entry that is not external, so the key never
    goes to a Google entry, and `KeyRefused` for a key that `key_fault`
    refuses.
    """
    if not mcp_policy.is_external(entry) or not entry.header:
        raise NotExternalEntry(ENTRY_NOT_EXTERNAL)
    fault = key_fault(api_key)
    if fault is not None:
        raise KeyRefused(fault)
    headers = [(entry.header, entry.header_value_prefix + api_key), (USER_AGENT_HEADER, USER_AGENT)]
    if isinstance(protocol_version, str) and mcp_policy.PROTOCOL_VERSION_SHAPE.match(protocol_version):
        headers.append((PROTOCOL_VERSION_HEADER, protocol_version))
    return tuple(headers)
