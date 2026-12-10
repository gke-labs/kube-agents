"""The operator's idea of a worker's default turn budget is the worker's own.

A profile that sets no spec.harness.maxTurns gets no A2A_MAX_TURNS, and its
worker runs with the worker adapter's defaultMaxTurns
(a2a/cmd/worker-adapter/main.go). The operator notes on an AgentSchedule's
Accepted condition when the schedule's maxTurns is above that budget
(gke-labs/kube-agents#8659), so it keeps the same figure,
agentProfileDefaultMaxTurns (k8s-operator/internal/controller/
agentschedule_controller.go). The two are separate Go modules with no shared
package, so this reads both sources and holds them equal. Each read must
match, or the check fails rather than passing on nothing.

Run:
  python3 -m unittest discover -s tests -p 'test_default_max_turns_agree.py' -v
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKER = ROOT / "a2a" / "cmd" / "worker-adapter" / "main.go"
OPERATOR = ROOT / "k8s-operator" / "internal" / "controller" / "agentschedule_controller.go"

WORKER_RE = re.compile(r'^\s*defaultMaxTurns\s*=\s*"(\d+)"', re.MULTILINE)
# Standalone ("const agentProfileDefaultMaxTurns int32 = 20") or inside a
# const ( ... ) block, as gofmt aligns it.
OPERATOR_RE = re.compile(r"^\s*(?:const\s+)?agentProfileDefaultMaxTurns\s+int32\s*=\s*(\d+)", re.MULTILINE)


def read_default(path: Path, pattern: re.Pattern[str]) -> int:
    found = pattern.findall(path.read_text(encoding="utf-8"))
    if len(found) != 1:
        raise AssertionError(f"{path.relative_to(ROOT)}: want exactly one match of {pattern.pattern!r}, found {len(found)}")
    return int(found[0])


class DefaultMaxTurnsAgreeTest(unittest.TestCase):
    def test_the_operator_and_the_worker_agree_on_the_default_turn_budget(self) -> None:
        worker = read_default(WORKER, WORKER_RE)
        operator = read_default(OPERATOR, OPERATOR_RE)
        self.assertGreater(worker, 0)
        self.assertEqual(
            operator,
            worker,
            f"the operator's agentProfileDefaultMaxTurns ({operator}) differs from the worker's defaultMaxTurns ({worker}); "
            "change both together",
        )


if __name__ == "__main__":
    unittest.main()
