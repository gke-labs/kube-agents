"""Unit tests for chart_release_size.py that need no helm or Go. The encoding
itself is Go's and is tested there (hack/chart-release-size)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chart_release_size as crs  # noqa: E402


class ChartReleaseSizeTest(unittest.TestCase):
    def test_set_values_become_flags_in_order(self) -> None:
        self.assertEqual(crs.set_flags({"a.b": "1", "c": "true"}), ["--set", "a.b=1", "--set", "c=true"])

    def test_the_worst_case_adds_the_two_largest_renders_to_the_required_values(self) -> None:
        self.assertEqual(crs.WORST_CASE, {**crs.REQUIRED, "litellm.redaction.enabled": "true",
                                           "litellm.traceLogEnabled": "true"})
        self.assertEqual(set(crs.CASES), {"required values only", "worst case"})

    def test_the_threshold_is_the_limit_less_the_margin(self) -> None:
        self.assertEqual(crs.RECORD_LIMIT, 1048576)
        self.assertEqual(crs.THRESHOLD, crs.RECORD_LIMIT - 92 * 1024)

    def test_the_encoder_is_in_the_repository(self) -> None:
        self.assertTrue((crs.ENCODER / "main.go").is_file())


if __name__ == "__main__":
    unittest.main()
