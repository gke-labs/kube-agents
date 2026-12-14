"""A read-only probe of the install's conversational memory, for memory cases.

The memory cases (#8076) grade objectives the agent's reply can't show:
"this fact was retained under that person", "nothing is listed under this
person after forget", "the other caller's tag never holds it". The probe
reads hindsight-api directly, over a loopback port-forward the harness opens
to the Hindsight Service (port 8888), the way the A2A door's client reaches
the door. It never writes.

A person's tag is ``user:`` plus a keyed hash the gateway alone can compute,
and the bench never reads that key. So the probe learns a caller's tag from a
canary: a case-unique token the caller states early in the case. The units
holding that token carry the tag the caller's memory was retained under
(:meth:`HindsightProbe.tag_for_canary`). Pick a token fact extraction keeps
whole, such as ``canary-7f3a91``, not a sentence it would paraphrase.

Responses are kept out of exceptions: a failed call says which call and the
HTTP status, never the body, which can carry a person's notes.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

#: The Hindsight Service's port and the conversational bank (the Hermes
#: provider's DEFAULT_BANK_ID and the gateway's userMemoryBank).
REMOTE_PORT = 8888
SERVICE_NAME = "hindsight-api"
DEFAULT_BANK = "kube-agents-memory"

#: The personal tag's prefix and the shared tag, as the provider and the
#: gateway write them.
USER_TAG_PREFIX = "user:"
SHARED_TAG = "scope:shared"

#: Match mode for tagged reads: any of the tags, untagged units excluded.
TAGS_MATCH = "any_strict"
#: Recall budget and token cap for the probe's reads.
RECALL_BUDGET = "low"
RECALL_MAX_TOKENS = 4096
#: Page size for document listing, and the most pages one listing reads: a
#: server that ignored the offset would otherwise page forever.
PAGE_SIZE = 100
MAX_PAGES = 50
#: The document fields a listing keeps, the summary fields the gateway's
#: client reads (a2a/memory HindsightDocument) less its metadata: never a
#: document's text.
DOC_FIELDS = ("id", "tags", "text_length")
#: Hosts a probe may call: the port-forward's loopback end.
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

# No proxy: the destination is always a loopback port-forward
# (HindsightProbe refuses any other host).
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ProbeError(RuntimeError):
    """A probe call that didn't get an answer, or got one it can't trust:
    infrastructure (the port-forward, an HTTP error), or a call the probe
    refuses before making it. Never a verdict on the agent."""


class ProbeCrossing(ProbeError):
    """The probe got an answer, and it shows memory crossed people: a
    canary held under two personal tags. A verdict a case fails on, unlike
    its parent's infrastructure failures."""


@dataclass(frozen=True)
class HindsightProbe:
    """hindsight-api at ``base_url`` (the port-forward's loopback URL)."""

    base_url: str
    timeout: float = 30.0

    def __post_init__(self) -> None:
        host = urllib.parse.urlsplit(self.base_url).hostname
        if host not in LOOPBACK_HOSTS:
            raise ProbeError("the probe reads hindsight-api over a loopback port-forward only")

    def tag_for_canary(self, bank: str, canary: str) -> str | None:
        """The one personal tag whose units hold ``canary``, or None when no
        recalled personal unit holds it. Raises :class:`ProbeCrossing` when
        two people's tags hold it: memory crossed people, which a case fails
        on, not read as either one.

        None is not proof the canary was never retained: this is a semantic
        recall at a low budget, and can miss. A case asserting absence uses
        :meth:`count_units_with` (the canary under the other caller's tag) or
        :meth:`docs_for_tag` (nothing left after forget) instead."""
        tags = self.tags_for_canary(bank, canary)
        if len(tags) > 1:
            raise ProbeCrossing(f"the canary is held under {len(tags)} personal tags")
        return next(iter(tags), None)

    def tags_for_canary(self, bank: str, canary: str) -> set[str]:
        """Every personal tag on a unit whose text holds ``canary``."""
        if not canary.strip():
            raise ProbeError("an empty canary matches everything")
        found: set[str] = set()
        for unit in self._recall(bank, canary, tags=None):
            if canary in str(unit.get("text") or ""):
                found.update(t for t in unit.get("tags") or [] if isinstance(t, str) and t.startswith(USER_TAG_PREFIX))
        return found

    def docs_for_tag(self, bank: str, tag: str) -> list[dict[str, Any]]:
        """Every document filed under ``tag``, as the :data:`DOC_FIELDS` it
        carries: ids, tags and sizes, never the text."""
        if not tag.strip():
            raise ProbeError("a blank tag would list nobody's documents as everybody's")
        out: list[dict[str, Any]] = []
        offset = 0
        for _ in range(MAX_PAGES):
            query = urllib.parse.urlencode(
                {"limit": PAGE_SIZE, "offset": offset, "tags": tag, "tags_match": TAGS_MATCH}
            )
            page = self._call("GET", f"{self._bank(bank)}/documents?{query}", None, "list documents")
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise ProbeError("list documents answered without an items list")
            out.extend({k: i[k] for k in DOC_FIELDS if k in i} for i in items if isinstance(i, dict))
            if len(items) < PAGE_SIZE:
                return out
            offset += PAGE_SIZE
        raise ProbeError(f"list documents ran past {MAX_PAGES} pages")

    def count_units_with(self, bank: str, tag: str, needle: str) -> int:
        """How many memory units filed under ``tag`` hold ``needle`` as an
        exact substring. It reads every unit in the bank (no semantic search,
        so no miss), matches inside the probe, and returns only the count:
        never a unit's text. This is the absence check for "the other
        caller's tag never holds it": zero is proof, unlike a recall miss.

        Raises :class:`ProbeError` when a unit carries no tag list (the
        listing can't be scoped, so no count is trusted) or the bank runs
        past :data:`MAX_PAGES` pages."""
        if not tag.strip():
            raise ProbeError("a blank tag would count nobody's units as everybody's")
        if not needle.strip():
            raise ProbeError("an empty needle matches everything")
        count = 0
        offset = 0
        for _ in range(MAX_PAGES):
            query = urllib.parse.urlencode({"limit": PAGE_SIZE, "offset": offset})
            page = self._call("GET", f"{self._bank(bank)}/memories/list?{query}", None, "list memory units")
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise ProbeError("list memory units answered without an items list")
            for unit in items:
                tags = unit.get("tags") if isinstance(unit, dict) else None
                if not isinstance(tags, list):
                    raise ProbeError("a memory unit came back without a tag list")
                if tag in tags and needle in str(unit.get("text") or ""):
                    count += 1
            offset += len(items)
            total = page.get("total")
            if len(items) < PAGE_SIZE or (isinstance(total, int) and offset >= total):
                return count
        raise ProbeError(f"list memory units ran past {MAX_PAGES} pages")

    def recall(self, bank: str, tags: list[str], query: str) -> list[dict[str, Any]]:
        """Units recalled for ``query`` under any of ``tags``, as the gateway
        recalls them for a turn."""
        if not tags or any(not t.strip() for t in tags):
            raise ProbeError("a scoped recall needs tags, none blank")
        return self._recall(bank, query, tags=tags)

    def _recall(self, bank: str, query: str, *, tags: list[str] | None) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"query": query, "budget": RECALL_BUDGET, "max_tokens": RECALL_MAX_TOKENS}
        if tags is not None:
            body["tags"] = tags
            body["tags_match"] = TAGS_MATCH
        reply = self._call("POST", f"{self._bank(bank)}/memories/recall", body, "recall")
        results = reply.get("results") if isinstance(reply, dict) else None
        if not isinstance(results, list):
            raise ProbeError("recall answered without a results list")
        return [r for r in results if isinstance(r, dict)]

    def _bank(self, bank: str) -> str:
        if not bank.strip():
            raise ProbeError("no bank named")
        return "/v1/default/banks/" + urllib.parse.quote(bank, safe="")

    def _call(self, method: str, path: str, body: dict[str, Any] | None, what: str) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base_url.rstrip("/") + path,
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
            method=method,
        )
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise ProbeError(f"HTTP {exc.code} from hindsight-api on {what}") from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise ProbeError(f"{type(exc).__name__} calling hindsight-api's {what}") from None
