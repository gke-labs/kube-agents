"""Tests for scripts/release/check_known_issues.py (#8899)."""

from __future__ import annotations

import importlib.util
import io
import contextlib
import sys
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("check_known_issues", _REPO / "scripts" / "release" / "check_known_issues.py")
cki = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cki)
sys.path.insert(0, str(_REPO / "scripts" / "release"))
import release_vex  # noqa: E402

NOTES = """## Known Issues & Security

### Security

The OpenVEX document has 1 statement:

- `CVE-2026-97040` in `agent-sandbox`: not affected

### Known Issues

{known}

## What's Changed

* fix: something by @someone in #1 (mentions CVE-2026-11111 in a PR title)
"""


class KnownIssuesTest(unittest.TestCase):
    def test_a_cve_under_known_issues_is_found_once_and_upper_cased(self):
        body = NOTES.format(known="- The gateway drops a reply (#900).\n- cve-2026-1234 in openssl.\n- CVE-2026-1234 again.")
        self.assertEqual(cki.cves_in_known_issues(body), ["CVE-2026-1234"])

    def test_cves_elsewhere_in_the_notes_do_not_count(self):
        # The Security part and the generated changelog name CVEs legitimately.
        body = NOTES.format(known="None at release time.")
        self.assertEqual(cki.cves_in_known_issues(body), [])

    def test_the_subsection_ends_at_the_next_heading_of_any_level(self):
        body = "### Known Issues\n\n- a regression\n#### Details\n- CVE-2026-5555\n"
        self.assertEqual(cki.cves_in_known_issues(body), [])

    def test_the_ways_a_maintainer_may_write_the_heading_all_count(self):
        for heading in ("### Known issues", "## Known Issues", "### Known Issues:", "**Known Issues**",
                        "<h3>Known Issues</h3>", "###\tKnown Issues", "#### KNOWN ISSUES ####"):
            with self.subTest(heading=heading):
                self.assertEqual(cki.cves_in_known_issues(f"{heading}\n\n- CVE-2026-7777 in libfoo\n"), ["CVE-2026-7777"])

    def test_the_section_that_holds_the_subsection_is_not_it(self):
        self.assertEqual(cki.cves_in_known_issues("## Known Issues & Security\n\n- CVE-2026-7777\n"), [])

    def test_a_heading_inside_a_code_fence_does_not_end_the_subsection(self):
        body = "### Known Issues\n\n```\n# a shell comment\n```\n- CVE-2026-8888 in libbar\n"
        self.assertEqual(cki.cves_in_known_issues(body), ["CVE-2026-8888"])

    def test_an_inline_triple_backtick_span_is_not_a_fence(self):
        # A line that starts with ```code``` must not hide the headings after it.
        before = "```kubectl rollout restart``` is the workaround\n### Known Issues\n- CVE-2026-6001\n"
        self.assertEqual(cki.cves_in_known_issues(before), ["CVE-2026-6001"])
        inside = "### Known Issues\n```kubectl rollout restart``` fixes it\n## What's Changed\n- fix CVE-2026-6002 by @x\n"
        self.assertEqual(cki.cves_in_known_issues(inside), [])

    def test_a_shorter_fence_line_inside_a_longer_fence_does_not_close_it(self):
        body = ("### Known Issues\n````\n```\n# a comment, not a heading\n```\n````\n"
                "- CVE-2026-6003 after the fence\n")
        self.assertEqual(cki.cves_in_known_issues(body), ["CVE-2026-6003"])

    def test_a_tilde_fence_closes_only_on_tildes(self):
        body = "### Known Issues\n~~~\n```\n# text\n~~~\n- CVE-2026-6004\n"
        self.assertEqual(cki.cves_in_known_issues(body), ["CVE-2026-6004"])

    def test_a_cve_after_an_underscore_or_in_a_link_counts_and_a_longer_word_does_not(self):
        body = "### Known Issues\n- see foo_CVE-2026-1001 and [x](https://nvd.example/CVE-2026-1002)\n- XCVE-2026-1003\n"
        self.assertEqual(cki.cves_in_known_issues(body), ["CVE-2026-1001", "CVE-2026-1002"])

    def test_notes_with_no_known_issues_subsection_pass(self):
        self.assertEqual(cki.cves_in_known_issues("## What's Changed\n- CVE-2026-1 mention\n"), [])

    def test_notes_release_vex_renders_pass_even_with_a_cve_statement(self):
        document = {"statements": [{
            "vulnerability": {"name": "CVE-2026-97040"},
            "products": [{"@id": "pkg:oci/agent-sandbox@sha256%3Aabc?repository_url=ghcr.io/x/agent-sandbox"}],
            "status": "not_affected",
            "justification": "vulnerable_code_not_present",
            "impact_statement": "The vulnerable code is not in the image.",
        }]}
        body = release_vex.render_notes("0.60.0", "gke-labs/kube-agents", document, ["kube-agents-0.60.0.openvex.json"])
        self.assertIn("CVE-2026-97040", body)
        self.assertEqual(cki.cves_in_known_issues(body), [])

    def test_the_heading_release_vex_renders_is_the_one_read(self):
        self.assertEqual(cki.KNOWN_ISSUES_HEADING, release_vex.NOTES_KNOWN_ISSUES_HEADING)

    def run_main(self, body, *extra):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(body)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cki.main(["--body-file", f.name, *extra])
        Path(f.name).unlink()
        return code, out.getvalue()

    def test_the_command_fails_with_an_annotation_naming_the_cves(self):
        code, out = self.run_main(NOTES.format(known="- CVE-2026-4242 in glibc"), "--release", "0.60.0")
        self.assertEqual(code, cki.EXIT_CVE)
        self.assertIn("::error title=Known Issues lists a CVE::release 0.60.0 names CVE-2026-4242", out)

    def test_the_command_passes_clean_notes(self):
        code, out = self.run_main(NOTES.format(known="None at release time."))
        self.assertEqual((code, out.strip()), (0, "Known Issues names no CVE."))


if __name__ == "__main__":
    unittest.main()
