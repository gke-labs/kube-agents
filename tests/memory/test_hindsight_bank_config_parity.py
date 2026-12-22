#!/usr/bin/env python3
"""Parity between ``kube_agents_memory/config_schema.py`` and ``a2a/usermemory/hindsight.go``.

Both the Hermes provider and the A2A gateway's ``HindsightStore`` provision and
query the same ``kube-agents-memory`` bank. This test holds the Python schema
constants to ``a2a/usermemory/testdata/hindsight_bank_config.json``; the sibling
Go test in ``a2a/usermemory/hindsight_test.go`` holds the Go constants to the
same file, so a drift on either side fails a test instead of silently diverging
missions, strategy names, or extraction modes.
"""

from __future__ import annotations

import json
import os
import sys
import unittest

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HERMES = os.environ.get("HERMES_ROOT") or "/opt/hermes"
if os.path.isdir(_HERMES):
    sys.path.insert(0, _HERMES)
_GOLDEN_PATH = os.path.join(_REPO, "a2a", "usermemory", "testdata", "hindsight_bank_config.json")
sys.path.insert(0, os.path.join(_REPO, "agents", "chat", "plugins", "memory"))

try:
    from . import _stubs  # noqa: F401
except (ImportError, ValueError):
    import _stubs  # type: ignore # noqa: F401

from kube_agents_memory import config_schema  # noqa: E402


class TestHindsightBankConfigParity(unittest.TestCase):
    def test_config_schema_matches_gateway_golden(self) -> None:
        with open(_GOLDEN_PATH, encoding="utf-8") as f:
            golden = json.load(f)

        self.assertEqual(config_schema.DEFAULT_BANK_ID, golden["bank_id"])
        self.assertEqual(config_schema.TAGS_MATCH, golden["tags_match"])
        self.assertEqual(config_schema.PERSONAL_STRATEGY, golden["strategies"]["personal"])
        self.assertEqual(config_schema.SHARED_STRATEGY, golden["strategies"]["shared"])
        self.assertEqual(config_schema.CHECKPOINT_STRATEGY, golden["strategies"]["checkpoint"])
        self.assertEqual(
            config_schema.RETAIN_STRATEGIES[config_schema.CHECKPOINT_STRATEGY]["retain_extraction_mode"],
            golden["extraction_mode"],
        )
        self.assertEqual(config_schema.BANK_MISSION, golden["bank_mission"])
        self.assertEqual(config_schema.RETAIN_STRATEGIES, golden["retain_strategies"])


if __name__ == "__main__":
    unittest.main()
