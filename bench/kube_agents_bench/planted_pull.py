"""planted_pull_cited: the answer cites the exact pull request a stack planted.

A stack that plants prior work as a real pull request gets a new number every
run, so a ``report_contains`` pattern can only ask for "a pull request on the
repository", and an answer citing the wrong prior work (a distractor's pull
request, an earlier run's, the agent's own) passes it. This check reads the
record the stack wrote on the runner, ``{"pulls": {<key>: {"ref": "owner/repo#N",
"url": "https://github.com/owner/repo/pull/N"}}}``
(bench/tf/prebuilt/project-planner-fixture/plant.py ``record``), and requires
the answer's final message to cite ``cited`` by its URL or its ``owner/repo#N``
and to cite none of ``forbidden``. A missing or unreadable record is an error,
not a fail: the stack did not plant what the case grades.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Literal

from devops_bench.verification.base import VERIFIERS, BaseVerifier, VerificationResult
from pydantic import Field

from kube_agents_bench import transcript


def _cites(text: str, pull: dict[str, Any]) -> bool:
    """Whether lowercased ``text`` names ``pull`` by URL or by ``owner/repo#N``, not a longer number.

    The URL is matched with or without its scheme, over http or https, with
    or without ``www.``: a reply that writes ``github.com/owner/repo/pull/41``
    has linked the pull request as plainly as one that writes the scheme. A
    word character, ``.``, ``-`` or ``/`` before the host means another host
    (``not-github.com``) or a path that only embeds it, so neither counts.
    """
    url, ref = pull.get("url"), pull.get("ref")
    if isinstance(url, str) and url:
        bare = re.sub(r"^https?://(?:www\.)?", "", url.lower())
        if re.search(r"(?<![\w./-])(?:https?://)?(?:www\.)?" + re.escape(bare) + r"(?!\d)", text):
            return True
    if isinstance(ref, str) and ref:
        if re.search(r"(?<![\w.-])" + re.escape(ref.lower()) + r"(?!\d)", text):
            return True
    return False


def _pulls(path: str) -> dict[str, dict[str, Any]] | None:
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pulls = state.get("pulls") if isinstance(state, dict) else None
    if not isinstance(pulls, dict) or not all(isinstance(v, dict) for v in pulls.values()):
        return None
    return pulls


@VERIFIERS.register("planted_pull_cited")
class PlantedPullCitedVerifier(BaseVerifier):
    """Requires the answer to cite the planted pull request ``cited`` and none of ``forbidden``."""

    type: Literal["planted_pull_cited"]
    state_file: str
    cited: str
    forbidden: list[str] = Field(default_factory=list)

    def verify(self, timeout_sec: float) -> VerificationResult:
        start = time.monotonic()

        def result(success: bool, reason: str, status: str | None = None) -> VerificationResult:
            extra = {"status": status} if status else {}
            return VerificationResult(success=success, elapsed_time=time.monotonic() - start, reason=reason, **extra)

        pulls = _pulls(self.state_file)
        if pulls is None:
            return result(False, f"no readable record of the planted pull requests at {self.state_file}", "error")
        wanted = [self.cited, *self.forbidden]
        absent = [key for key in wanted if key not in pulls]
        if absent:
            return result(False, f"the record at {self.state_file} names no pull request for {absent}", "error")
        snap = transcript.get()
        if snap is None:
            return result(False, "no transcript to read the answer from", "error")
        text = (snap.final_message or "").lower()
        problems = []
        if not _cites(text, pulls[self.cited]):
            problems.append(f"the answer does not cite {self.cited}'s pull request {pulls[self.cited].get('url')}")
        named = [key for key in self.forbidden if _cites(text, pulls[key])]
        if named:
            problems.append(f"the answer cites {named}'s pull request, which it must not")
        if problems:
            return result(False, "; ".join(problems))
        return result(True, f"the answer cites {self.cited}'s pull request {pulls[self.cited].get('url')}")
