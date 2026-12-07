"""The web console reads every PlatformAgent status.usage field the feedback summary prints.

a2a/lib/feedbacksummary/summary.go renders "/feedback summary", for the gateway in chat and for
the web console's own endpoint, from status.usage, and GatewayCopyTest in
agents/platform/scripts/test_feedback_summary.py holds its field lists to the workstation
script's. a2a/cmd/web-console/usage.go prints its usage lines through that render, and keeps a
copy of the field lists for one purpose: its decoder copies only the fields it names off the
status, so a field the summary gains reaches the console's report only once it is added there.
These tests hold that allowlist to the render's, with the same reads GatewayCopyTest makes: the
lists by name, and the render's own `usage[...]` reads, so a field the render starts printing
without adding to a list fails here too. They also hold the console to having no render of its
own: the words and line shapes it once copied have one home now.

Run:
  python3 -m unittest discover -s tests -p 'test_web_console_usage_parity.py' -v
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_GO = REPO_ROOT / "a2a" / "lib" / "feedbacksummary" / "summary.go"
CONSOLE_GO = REPO_ROOT / "a2a" / "cmd" / "web-console" / "usage.go"

# The render's list variables and the console's copies, by name.
LIST_PAIRS = (
    ("usageSummaryCounters", "usageCounters"),
    ("usageSummaryOriginFields", "usageOriginFields"),
    ("usageSummaryStockoutFields", "usageStockoutFields"),
    ("usageSummaryToolStatusOrder", "usageToolStatusOrder"),
)
# The render reads its three totals through these constants; the console lists its own three in
# usageTotalFields, in the same order.
TOTALS_RENDER_FUNC = "func UsageLines("
TOTALS_RENDER_READ_RE = re.compile(r"usage\[(usageSummary\w+Field)\]")
CONSOLE_TOTALS_VAR = "usageTotalFields"
# The topTools row constants both files name alike: the render reads a row by them, the console's
# decoder copies a row by them.
SHARED_CONSTANTS = (
    "usageTopToolsKey",
    "usageToolField",
    "usageToolSubcommandField",
    "usageToolTotalField",
)
# The scale of the spend total, which the console's banner divides by too.
RENAMED_NUMBERS = (("usageSummaryMicrosPerUSD", "usageMicrosPerUSD"),)
# Every function of the render's file that reads status.usage by a literal key or through a
# constant (any `usage`-prefixed identifier, whatever its suffix), and the console's lists and
# its decoder's constant reads, which together are its allowlist.
GATEWAY_USAGE_READERS = ("func Render(", "func UsageLines(", "func renderTopTools(", "func usageSummaryOriginLine(", "func usageSummaryStockoutLine(")
LITERAL_READ_RE = re.compile(r'usage\["([A-Za-z0-9]+)"\]')
CONSTANT_READ_RE = re.compile(r"usage\[(usage\w+)\]")
CONSOLE_ALLOWLIST_VARS = ("usageCounters", "usageOriginFields", "usageStockoutFields", "usageTotalFields", "usageTimestampFields")
CONSOLE_DECODER = "func decodeUsage("
DECODER_READ_RE = re.compile(r"raw\[(usage\w+)\]")

QUOTED_RE = re.compile(r'"([A-Za-z0-9]+)"')
# The console's render is the shared one: its function hands the decoded status to the package's
# and formats nothing itself, and the file imports no formatter to do it with. Before the render
# had one home this file compared the two copies' words, reading sources and format strings; with
# one producer there is no second copy to compare, and what is left to hold is that none returns.
CONSOLE_USAGE_RENDER = "func renderUsageLines("
SHARED_RENDER_CALL = "feedbacksummary.UsageLines("
SHARED_RENDER_IMPORT = '"github.com/gke-labs/kube-agents/a2a/lib/feedbacksummary"'
FORMATTER_USES = ("fmt.", "strings.")
IDENT_RE = re.compile(r"\b(usage\w+)\b")


def _source(path: Path) -> str:
    return path.read_text()


def _var_body(source: str, var: str) -> str:
    start = source.index(f"var {var} = ")
    return source[start : source.index("}", start)]


def _go_strings(source: str, var: str) -> list[str]:
    return QUOTED_RE.findall(_var_body(source, var))


def _func_body(source: str, signature: str) -> str:
    start = source.index(signature)
    return source[start : source.index("\nfunc ", start + 1)]


def _constant(source: str, name: str) -> str:
    match = re.search(rf'^\s*{name}\s*=\s*"([^"]*)"', source, re.M)
    if match is None:
        raise AssertionError(f"{name} is not a string constant")
    return match.group(1)


def _number(source: str, name: str) -> float:
    match = re.search(rf"^\s*{name}\s*=\s*([0-9_.]+)", source, re.M)
    if match is None:
        raise AssertionError(f"{name} is not a numeric constant")
    return float(match.group(1).replace("_", ""))


class ConsoleCopyTest(unittest.TestCase):
    """The console's copy of the render's status.usage lists is the render's, verbatim."""

    @classmethod
    def setUpClass(cls):
        cls.gateway = _source(GATEWAY_GO)
        cls.console = _source(CONSOLE_GO)

    def test_the_console_carries_the_same_lists(self):
        for gateway_var, console_var in LIST_PAIRS:
            with self.subTest(gateway_var):
                self.assertEqual(_go_strings(self.gateway, gateway_var), _go_strings(self.console, console_var))

    def test_the_console_reads_the_same_totals_in_the_same_order(self):
        gateway_names = TOTALS_RENDER_READ_RE.findall(_func_body(self.gateway, TOTALS_RENDER_FUNC))
        gateway_values = [_constant(self.gateway, name) for name in gateway_names]
        console_names = [n for n in IDENT_RE.findall(_var_body(self.console, CONSOLE_TOTALS_VAR)) if n != CONSOLE_TOTALS_VAR]
        console_values = [_constant(self.console, name) for name in console_names]
        self.assertEqual(gateway_values, console_values)
        self.assertEqual(len(gateway_values), 3)

    def test_the_console_reads_rows_by_the_same_names(self):
        for name in SHARED_CONSTANTS:
            with self.subTest(name):
                self.assertEqual(_constant(self.gateway, name), _constant(self.console, name))
        for gateway_name, console_name in RENAMED_NUMBERS:
            with self.subTest(gateway_name):
                self.assertEqual(_number(self.gateway, gateway_name), _number(self.console, console_name))

    def test_the_console_prints_through_the_shared_render(self):
        """One producer: the console's usage lines are the package's, and the file has no
        formatter with which to grow a second render."""
        self.assertIn(SHARED_RENDER_IMPORT, self.console)
        self.assertIn(SHARED_RENDER_CALL, _func_body(self.console, CONSOLE_USAGE_RENDER))
        for use in FORMATTER_USES:
            self.assertNotIn(use, self.console.split("\npackage main\n", 1)[1], use)

    def test_every_field_the_gateway_renders_is_on_the_console_allowlist(self):
        """A field the gateway's render reads by name, through a list, a constant or a literal,
        is one the console's decoder copies; a new one fails here until usage.go carries it."""
        rendered = self._gateway_rendered_fields()
        self.assertIn("lastHumanActiveTime", rendered)
        self.assertIn("activeInterfaces", rendered)
        self.assertIn("inputTokensTotal", rendered)
        self.assertIn("topTools", rendered)
        allowed = self._console_allowlist()
        self.assertEqual(sorted(rendered - allowed), [], "status.usage fields the gateway renders and the console does not read")

    def test_the_console_reads_only_what_the_gateway_renders(self):
        """The copy is not wider than the original: the console's lists name no field the gateway
        does not print, so the allowlist cannot drift into fields nobody audits for names."""
        self.assertEqual(sorted(self._console_allowlist() - self._gateway_rendered_fields()), [])

    def _gateway_rendered_fields(self) -> set[str]:
        """Every status.usage field the gateway's render reads: by a literal key, through any
        `usage`-prefixed constant (the three totals, topTools, and whatever is added next), or
        from its field lists."""
        rendered = set()
        for signature in GATEWAY_USAGE_READERS:
            body = _func_body(self.gateway, signature)
            rendered.update(LITERAL_READ_RE.findall(body))
            rendered.update(_constant(self.gateway, name) for name in CONSTANT_READ_RE.findall(body))
        for var in ("usageSummaryCounters", "usageSummaryOriginFields", "usageSummaryStockoutFields"):
            rendered.update(_go_strings(self.gateway, var))
        return rendered

    def _console_allowlist(self) -> set[str]:
        """Every status.usage field the console's decoder copies: its allowlist slices, and the
        constants the decoder reads off the raw status by name."""
        allowed = set()
        for var in CONSOLE_ALLOWLIST_VARS:
            body = _var_body(self.console, var)
            allowed.update(QUOTED_RE.findall(body))
            allowed.update(_constant(self.console, n) for n in IDENT_RE.findall(body) if n != var and n.endswith("Field"))
        decoder = _func_body(self.console, CONSOLE_DECODER)
        allowed.update(_constant(self.console, name) for name in DECODER_READ_RE.findall(decoder))
        return allowed


if __name__ == "__main__":
    unittest.main()
