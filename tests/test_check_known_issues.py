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
