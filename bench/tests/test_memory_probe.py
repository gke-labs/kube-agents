"""The memory cases' read-only Hindsight probe (#8076)."""

from __future__ import annotations

import http.server
import json
import threading
import urllib.parse

import pytest
from kube_agents_bench import memory_probe
from kube_agents_bench.memory_probe import HindsightProbe, ProbeCrossing, ProbeError

ALICE = "user:hmac-aaaa_111111111111"
BOB = "user:hmac-bbbb_222222222222"
NOTE = "the-note-text-must-not-leak"


class _Fake(http.server.BaseHTTPRequestHandler):
    """hindsight-api's recall and document listing, from the server's state."""

    def log_message(self, *args):  # quiet
        pass

    def _send(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(("POST", self.path, body))
        if self.server.status:
            return self._send(self.server.status, {"detail": NOTE})
        units = self.server.units
        if "tags" in body:
            units = [u for u in units if set(u["tags"]) & set(body["tags"])]
        self._send(200, {"results": units})

    def do_GET(self):
        self.server.calls.append(("GET", self.path, None))
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if urllib.parse.urlparse(self.path).path.endswith("/memories/list"):
            offset, limit = int(q["offset"][0]), int(q["limit"][0])
            page = self.server.units[offset : offset + limit]
            return self._send(200, {"items": page, "total": len(self.server.units)})
        tag, offset = q["tags"][0], 0 if self.server.ignore_offset else int(q["offset"][0])
        docs = [d for d in self.server.docs if tag in d["tags"]]
        self._send(200, {"items": docs[offset : offset + memory_probe.PAGE_SIZE]})


@pytest.fixture()
def fake():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    srv.calls, srv.units, srv.docs, srv.status, srv.ignore_offset = [], [], [], 0, False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _probe(srv):
    return HindsightProbe(f"http://127.0.0.1:{srv.server_address[1]}")


def test_the_canary_names_the_tag_its_caller_was_filed_under(fake):
    fake.units = [
        {"text": "User's favourite cluster is canary-7f3a91.", "tags": [ALICE, memory_probe.SHARED_TAG]},
        {"text": "unrelated", "tags": [BOB]},
    ]
    assert _probe(fake).tag_for_canary("kube-agents-memory", "canary-7f3a91") == ALICE
    method, path, body = fake.calls[0]
    assert (method, path) == ("POST", "/v1/default/banks/kube-agents-memory/memories/recall")
    assert "tags" not in body, "finding a canary searches every tag"


def test_no_personal_unit_holds_the_canary(fake):
    fake.units = [{"text": "canary-7f3a91 is a team fact", "tags": [memory_probe.SHARED_TAG]}]
    assert _probe(fake).tag_for_canary("kube-agents-memory", "canary-7f3a91") is None


def test_a_canary_under_two_people_is_a_crossing_not_an_answer(fake):
    fake.units = [
        {"text": "canary-7f3a91", "tags": [ALICE]},
        {"text": "also canary-7f3a91", "tags": [BOB]},
    ]
    with pytest.raises(ProbeCrossing, match="2 personal tags"):
        _probe(fake).tag_for_canary("kube-agents-memory", "canary-7f3a91")
    assert _probe(fake).tags_for_canary("kube-agents-memory", "canary-7f3a91") == {ALICE, BOB}


def test_documents_for_a_tag_page_through_and_stay_scoped(fake):
    fake.docs = [{"id": f"d{i}", "tags": [ALICE]} for i in range(memory_probe.PAGE_SIZE + 3)]
    fake.docs.append({"id": "bob-doc", "tags": [BOB]})
    docs = _probe(fake).docs_for_tag("kube-agents-memory", ALICE)
    assert len(docs) == memory_probe.PAGE_SIZE + 3
    assert all(ALICE in d["tags"] for d in docs)
    for method, path, _ in fake.calls:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        assert method == "GET" and q["tags"] == [ALICE] and q["tags_match"] == ["any_strict"]


def test_recall_is_scoped_like_the_gateways(fake):
    fake.units = [{"text": "a", "tags": [ALICE]}, {"text": "b", "tags": [BOB]}]
    got = _probe(fake).recall("kube-agents-memory", [ALICE, memory_probe.SHARED_TAG], "what do I like?")
    assert [u["text"] for u in got] == ["a"]
    _, _, body = fake.calls[0]
    assert body["tags"] == [ALICE, memory_probe.SHARED_TAG] and body["tags_match"] == "any_strict"


@pytest.mark.parametrize(
    "call",
    [
        lambda p: p.tag_for_canary("kube-agents-memory", "  "),
        lambda p: p.docs_for_tag("kube-agents-memory", " "),
        lambda p: p.recall("kube-agents-memory", [], "q"),
        lambda p: p.recall("kube-agents-memory", [ALICE, ""], "q"),
        lambda p: p.recall("", [ALICE], "q"),
    ],
)
def test_unscoped_reads_are_refused_before_any_call(fake, call):
    with pytest.raises(ProbeError) as exc:
        call(_probe(fake))
    assert not isinstance(exc.value, ProbeCrossing)
    assert fake.calls == []


def test_a_failed_call_never_carries_the_response_body(fake):
    fake.status = 500
    with pytest.raises(ProbeError) as exc:
        _probe(fake).recall("kube-agents-memory", [ALICE], "q")
    assert "500" in str(exc.value) and NOTE not in str(exc.value)
    assert not isinstance(exc.value, ProbeCrossing), "infrastructure is never a verdict"


def test_listed_documents_keep_no_text(fake):
    fake.docs = [{"id": "d1", "tags": [ALICE], "text": NOTE, "original_text": NOTE, "text_length": 27}]
    docs = _probe(fake).docs_for_tag("kube-agents-memory", ALICE)
    assert docs == [{"id": "d1", "tags": [ALICE], "text_length": 27}]


def test_a_listing_that_never_ends_is_refused(fake, monkeypatch):
    monkeypatch.setattr(memory_probe, "MAX_PAGES", 3)
    fake.docs = [{"id": f"d{i}", "tags": [ALICE]} for i in range(memory_probe.PAGE_SIZE)]
    fake.ignore_offset = True
    with pytest.raises(ProbeError, match="past 3 pages"):
        _probe(fake).docs_for_tag("kube-agents-memory", ALICE)
    assert len(fake.calls) == 3


@pytest.mark.parametrize("url", ["http://hindsight-api:8888", "http://10.0.0.5:8888", "https://example.com"])
def test_the_probe_only_reads_over_loopback(url):
    with pytest.raises(ProbeError, match="loopback"):
        HindsightProbe(url)


def test_counting_a_needle_under_a_tag_is_exact_and_returns_no_text(fake):
    fake.units = [{"text": f"filler {i}", "tags": [ALICE]} for i in range(memory_probe.PAGE_SIZE + 5)]
    fake.units += [
        {"text": "User likes canary-7f3a91.", "tags": [ALICE]},
        {"text": "canary-7f3a91 again", "tags": [BOB, memory_probe.SHARED_TAG]},
        {"text": "canary-7f3a9 near miss", "tags": [BOB]},
    ]
    probe = _probe(fake)
    assert probe.count_units_with("kube-agents-memory", BOB, "canary-7f3a91") == 1
    assert probe.count_units_with("kube-agents-memory", ALICE, "canary-7f3a91") == 1
    assert probe.count_units_with("kube-agents-memory", "user:nobody", "canary-7f3a91") == 0
    paths = [p for m, p, _ in fake.calls if m == "GET"]
    assert all("/memories/list?" in p for p in paths) and len(paths) >= 2, "every page is read"


def test_a_unit_without_tags_makes_the_count_untrustworthy(fake):
    fake.units = [{"text": "canary-7f3a91"}]
    with pytest.raises(ProbeError, match="tag list") as exc:
        _probe(fake).count_units_with("kube-agents-memory", BOB, "canary-7f3a91")
    assert not isinstance(exc.value, ProbeCrossing)


@pytest.mark.parametrize("tag,needle", [(" ", "canary-7f3a91"), (BOB, " ")])
def test_a_blank_count_is_refused_before_any_call(fake, tag, needle):
    with pytest.raises(ProbeError):
        _probe(fake).count_units_with("kube-agents-memory", tag, needle)
    assert fake.calls == []
