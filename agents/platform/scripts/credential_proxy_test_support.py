"""Test support: the constants and helpers the credential proxy's test files share.

`test_credential_proxy.py` and the files split from it (`test_credential_proxy_api.py`,
`test_credential_proxy_exec_route.py`, `test_credential_proxy_executor.py`) import these;
what one file alone uses stays in that file.

Used by tests only; nothing at runtime imports it.
"""

import threading
import time

# How long to let a close (or a reset) reach the client before reading the
# response, in seconds. Loopback needs no more than a few milliseconds; this is
# padded for a loaded CI runner, and it is only ever waited out once.
_RESET_SETTLE_SECONDS = 0.5

# How often a test waiting for a server thread's work, such as the line a
# handler writes as it returns, checks again. The wait ends at a deadline rather
# than after a settle, since a loaded runner can stall that thread past any
# fixed sleep.
_POLL_SECONDS = 0.01

# A request body that cannot sit entirely in the kernel's socket buffers, and so
# is still being written when a handler that does not read it closes. Below that
# threshold the write completes, the close is orderly, and the response arrives
# whether or not the body was drained -- measured on loopback, 1 MiB passes
# either way and 4 MiB does not. 8 MiB leaves room for a runner tuned higher
# while staying under AgentAPIProxyHandler.max_request_bytes, above which the
# handler refuses the request instead of reading it.
_BODY_LARGER_THAN_SOCKET_BUFFERS = 8 * 1024 * 1024

# Decimal places the fake clock keeps; enough for any poll interval the kill
# uses, few enough that repeated sums stay exact.
_FAKE_CLOCK_DECIMALS = 9


class _FakeClock:
    """A `time` stand-in for the kill's waits: `sleep` advances `monotonic`.

    `ceiling` is fake seconds; a `sleep` that would carry the clock past it
    raises instead, so a wait that stopped honouring its bound fails the test
    with a line naming the cause rather than looping until the runner's own
    timeout ends the job.
    """

    def __init__(self, ceiling):
        self.now = 0.0
        self.ceiling = ceiling

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if self.now + seconds > self.ceiling:
            raise AssertionError(
                f"still waiting at fake t={self.now:.2f}s, past the "
                f"{self.ceiling}s ceiling: a wait no longer honours its bound"
            )
        # Rounded so that the polls sum to the bound exactly: forty 0.05s
        # sleeps in binary floating point land a hair past 2.0, and the
        # deadline computed from there would then buy one poll more or fewer
        # than the arithmetic says.
        self.now = round(self.now + seconds, _FAKE_CLOCK_DECIMALS)


# How long a test waits for a close the server owes it; a server that keeps the
# connection open past this fails the test rather than hanging it.
_CLOSE_WAIT_SECONDS = 5
# The idle keep-alive timeout a test arms, short enough to observe.
_SHORT_IDLE_SECONDS = 0.5
# A _json body a caller that never reads cannot be written in full: wider than
# a Unix socket's buffers, so the write blocks and the deadline ends it.
_UNREAD_RESPONSE_BYTES = 8 << 20
# How often a dripping peer sends its next byte: well inside every per-read
# timeout the tests arm, so a handler that bounded each read rather than the
# whole request head would never close on it.
_DRIP_INTERVAL_SECONDS = _SHORT_IDLE_SECONDS / 5
# A request line, header or body long enough that, dripped at that interval,
# it is still incomplete when every window the tests arm has passed. The drip
# tests wait up to half its drip time for the window's close, which tells a
# window from none only while that is several windows long; they assert it.
_DRIPPED_HEAD_BYTES = 400


def _wait_until(case, condition, failure, deadline_seconds=_CLOSE_WAIT_SECONDS):
    """Poll ``condition`` every _POLL_SECONDS until it holds; past ``deadline_seconds``, fail ``case`` with ``failure()``.

    The one loop for a test waiting on a server thread's work (a line a
    handler writes as it returns, a stamp the accept loop sets, a request
    queued behind a budget), so the deadline arithmetic and the poll interval
    are not kept in step by hand at each site. ``failure`` is called only on
    the way out, so a message can carry what the wait saw.
    """
    deadline = time.monotonic() + deadline_seconds
    while not condition():
        if time.monotonic() > deadline:
            case.fail(failure())
        time.sleep(_POLL_SECONDS)


def _drip(sock, data, stop):
    """Send `data` to `sock` a byte at a time, every _DRIP_INTERVAL_SECONDS, on a thread until `stop` is set or the send fails."""

    def dripper():
        for byte in data:
            if stop.is_set():
                return
            try:
                sock.send(bytes([byte]))
            except OSError:
                return
            time.sleep(_DRIP_INTERVAL_SECONDS)

    thread = threading.Thread(target=dripper, daemon=True)
    thread.start()
    return thread
