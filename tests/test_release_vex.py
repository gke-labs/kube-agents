"""Tests for scripts/release/release_vex.py.

The statements source is a list of security claims, and the script turns it
into two public outputs, so the cases that matter are a source it must refuse,
a document that must not depend on anything but its inputs, and release notes
that must not say "no statement applies" when one does.
"""

import contextlib
import copy
import importlib.util
import io
import json
import os
import pathlib
import runpy
import sys
import tempfile
import unittest
from unittest import mock

from tests.testing.common import create_mock_git_repo
from tests.testing.release import parse_required_release_images, parse_retired_release_images

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "release" / "release_vex.py"
_STATEMENTS = _REPO_ROOT / "scripts" / "release" / "openvex_statements.json"
_COMMON_SH = _REPO_ROOT / "scripts" / "release" / "common.sh"

_spec = importlib.util.spec_from_file_location("release_vex", _SCRIPT)
release_vex = importlib.util.module_from_spec(_spec)
sys.modules["release_vex"] = release_vex
_spec.loader.exec_module(release_vex)

VERSION = "0.3.0"
REPO = "gke-labs/kube-agents"
TIMESTAMP = "2026-12-07T10:00:00Z"
RELEASE_IMAGES = ["k8s-operator", "platform-agent", "web-console"]
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
REGISTRY = "ghcr.io/gke-labs/kube-agents"
OTHER_REGISTRY = "us-docker.pkg.dev/mock-release-project/mock-release"

NOT_AFFECTED = {
    "vulnerability": "CVE-2026-11111",
    "images": ["platform-agent"],
    "status": "not_affected",
    "justification": "vulnerable_code_not_in_execute_path",
    "impact_statement": "The image never starts the affected daemon.",
    "assessed": "2026-12-01",
    "applies_from": "0.3.0",
}
AFFECTED = {
    "vulnerability": "GHSA-2c3f-4g5h-6j7m",
    "images": ["web-console", "k8s-operator"],
    "status": "affected",
    "action_statement": "No upstream fix exists. Keep the console behind the cluster's ingress policy.",
    "assessed": "2026-12-02",
    "applies_from": "0.1.0",
}


def _refs(*pairs):
    return [f"{name}={registry}/{name}@sha256:{digest}" for name, registry, digest in pairs]


def _windows(*entries):
    """The (vulnerability, image) windows stated when a release commit holds `entries`."""
    return release_vex.statement_windows({"statements": list(entries)})


def _problems(source, known_images=None):
    try:
        release_vex.validate_source(source, known_images)
    except release_vex.VexError as err:
        return err.problems
    return []


def _one(entry, **changes):
    """A source holding `entry` with keys replaced, or removed when the value is None."""
    changed = copy.deepcopy(entry)
    for key, value in changes.items():
        if value is None:
            changed.pop(key, None)
        else:
            changed[key] = value
    return {"statements": [changed]}


class ValidateSourceTest(unittest.TestCase):
    def test_empty_source_is_valid(self):
        self.assertEqual(release_vex.validate_source({"statements": []}), [])

    def test_both_statuses_are_valid(self):
        entries = release_vex.validate_source({"statements": [NOT_AFFECTED, AFFECTED]}, set(RELEASE_IMAGES))
        self.assertEqual(len(entries), 2)

    def test_optional_keys_are_valid(self):
        source = _one(NOT_AFFECTED, status_notes="Checked against the image's process list.", subcomponents=["pkg:deb/debian/libfoo@1.2"])
        self.assertEqual(_problems(source), [])

    def test_top_level_shape_is_refused(self):
        for source in ([], {}, {"statements": {}}, {"statements": [], "extra": 1}, {"statement": []}):
            with self.subTest(source=source):
                self.assertTrue(_problems(source))

    def test_malformed_entries_are_refused(self):
        cases = {
            "not an object": {"statements": ["CVE-2026-11111"]},
            "unknown status": _one(NOT_AFFECTED, status="fixed"),
            "missing status": _one(NOT_AFFECTED, status=None),
            "bad vulnerability id": _one(NOT_AFFECTED, vulnerability="cve-2026-11111"),
            "vulnerability not a string": _one(NOT_AFFECTED, vulnerability=11111),
            "no images": _one(NOT_AFFECTED, images=[]),
            "images not a list": _one(NOT_AFFECTED, images="platform-agent"),
            "image twice": _one(NOT_AFFECTED, images=["platform-agent", "platform-agent"]),
            "image by reference": _one(NOT_AFFECTED, images=["ghcr.io/gke-labs/kube-agents/platform-agent"]),
            "not_affected without justification": _one(NOT_AFFECTED, justification=None),
            "unknown justification": _one(NOT_AFFECTED, justification="not_exploitable"),
            "not_affected without impact": _one(NOT_AFFECTED, impact_statement=None),
            "not_affected with action": _one(NOT_AFFECTED, action_statement="Upgrade."),
            "affected without action": _one(AFFECTED, action_statement=None),
            "affected with justification": _one(AFFECTED, justification="component_not_present"),
            "empty text": _one(AFFECTED, action_statement=""),
            "multi-line text": _one(AFFECTED, action_statement="one\ntwo"),
            "padded text": _one(AFFECTED, action_statement=" Upgrade. "),
            "overlong text": _one(AFFECTED, action_statement="x" * (release_vex.MAX_TEXT_LENGTH + 1)),
            "missing date": _one(AFFECTED, assessed=None),
            "date and time": _one(AFFECTED, assessed="2026-12-02T00:00:00Z"),
            "impossible date": _one(AFFECTED, assessed="2026-02-30"),
            "misspelt key": _one(AFFECTED, impact="High."),
            "subcomponent not a package URL": _one(AFFECTED, subcomponents=["libfoo"]),
            "subcomponents empty": _one(AFFECTED, subcomponents=[]),
            "missing applies_from": _one(AFFECTED, applies_from=None),
            "applies_from with a prefix": _one(AFFECTED, applies_from="v0.3.0"),
            "applies_from as a line": _one(AFFECTED, applies_from="0.3"),
            "applies_from as a number": _one(AFFECTED, applies_from=0.3),
            "applies_from with a newline": _one(AFFECTED, applies_from="0.3.0\n"),
            "applies_before with a prefix": _one(AFFECTED, applies_before="v0.4.0"),
            "applies_before as a number": _one(AFFECTED, applies_before=0.4),
            "applies_before equal to applies_from": _one(AFFECTED, applies_from="0.3.0", applies_before="0.3.0"),
            "applies_before earlier than applies_from": _one(AFFECTED, applies_from="0.3.0", applies_before="0.2.9"),
            "vulnerability with a newline": _one(NOT_AFFECTED, vulnerability="CVE-2026-11111\n"),
            "image with a newline": _one(NOT_AFFECTED, images=["platform-agent\n"]),
            "date with a newline": _one(AFFECTED, assessed="2026-12-02\n"),
            "text with a backtick": _one(AFFECTED, action_statement="Run `upgrade.sh`."),
            "status as a list": _one(AFFECTED, status=["affected"]),
            "status as an object": _one(AFFECTED, status={"is": "affected"}),
            "empty impact": _one(NOT_AFFECTED, impact_statement=""),
            "multi-line impact": _one(NOT_AFFECTED, impact_statement="one\ntwo"),
            "padded impact": _one(NOT_AFFECTED, impact_statement=" The image is not affected. "),
            "overlong impact": _one(NOT_AFFECTED, impact_statement="x" * (release_vex.MAX_TEXT_LENGTH + 1)),
            "impact with a backtick": _one(NOT_AFFECTED, impact_statement="No `sshd` runs."),
            "impact not a string": _one(NOT_AFFECTED, impact_statement=["The image is not affected."]),
            "status notes with a backtick": _one(NOT_AFFECTED, status_notes="See `ps`."),
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                self.assertTrue(_problems(source), f"{name} was accepted")

    def test_every_problem_is_reported(self):
        source = {"statements": [_one(NOT_AFFECTED, justification=None)["statements"][0], _one(AFFECTED, assessed="soon")["statements"][0]]}
        problems = _problems(source)
        self.assertTrue(any(p.startswith("statements[0]") for p in problems))
        self.assertTrue(any(p.startswith("statements[1]") for p in problems))

    def test_same_vulnerability_and_image_twice_is_refused(self):
        again = dict(AFFECTED, vulnerability=NOT_AFFECTED["vulnerability"], images=["k8s-operator", "platform-agent"])
        problems = _problems({"statements": [NOT_AFFECTED, again]})
        self.assertEqual(len(problems), 1)
        self.assertIn("already assessed for 'platform-agent'", problems[0])

    def test_disjoint_applies_before_windows_for_same_vulnerability_and_image_are_valid(self):
        older = dict(NOT_AFFECTED, applies_from="0.1.0", applies_before="0.3.0")
        newer = dict(NOT_AFFECTED, applies_from="0.3.0")
        self.assertEqual(_problems({"statements": [older, newer]}), [])
        overlapping = dict(NOT_AFFECTED, applies_from="0.2.0")
        self.assertEqual(len(_problems({"statements": [older, overlapping]})), 1)

    def test_image_outside_the_known_set_is_refused(self):
        problems = _problems(_one(NOT_AFFECTED, images=["platfrom-agent"]), set(RELEASE_IMAGES))
        self.assertEqual(len(problems), 1)
        self.assertIn("'platfrom-agent' is not a release image", problems[0])

    def test_a_key_that_occurs_twice_is_refused(self):
        # json.loads keeps the last value: the first source would apply from 0.1.0,
        # and the second would hold no statement at all.
        entry = json.dumps(dict(AFFECTED, applies_from="0.60.0"))[:-1] + ', "applies_from": "0.1.0"}'
        cases = {
            "applies_from": '{"statements": [' + entry + "]}",
            "statements": '{"statements": [' + json.dumps(AFFECTED) + '], "statements": []}',
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            for key, text in cases.items():
                path = pathlib.Path(temp_dir) / f"{key}.json"
                path.write_text(text)
                with self.subTest(key=key), self.assertRaises(release_vex.VexError) as raised:
                    release_vex.load_source(path)
                self.assertIn(f"the key '{key}' occurs twice", raised.exception.problems[0])

    def test_load_source_refuses_invalid_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "statements.json"
            path.write_text('{"statements": [')
            with self.assertRaises(release_vex.VexError) as raised:
                release_vex.load_source(path)
            self.assertIn("not valid JSON", raised.exception.problems[0])
            with self.assertRaises(release_vex.VexError) as raised:
                release_vex.load_source(pathlib.Path(temp_dir) / "absent.json")
            self.assertIn("cannot read", raised.exception.problems[0])


class CheckedInStatementsTest(unittest.TestCase):
    def test_checked_in_statements_are_valid_and_name_release_images(self):
        # The release reads this file after the GA tag is public, so a source it
        # would refuse, or an image name it would silently skip, fails here.
        common_text = _COMMON_SH.read_text()
        known = set(parse_required_release_images(common_text)) | set(parse_retired_release_images(common_text))
        release_vex.load_source(_STATEMENTS, known)

    def test_parse_retired_release_images(self):
        self.assertEqual(parse_retired_release_images("export REQUIRED_RELEASE_IMAGES=(\n  \"a\"\n)\n"), [])
        self.assertEqual(parse_retired_release_images("export RETIRED_RELEASE_IMAGES=(\n)\n"), [])
        self.assertEqual(
            parse_retired_release_images("export RETIRED_RELEASE_IMAGES=(\n  \"replay-proxy\"\n)\n"),
            ["replay-proxy"],
        )
        for bad in (
            "export RETIRED_RELEASE_IMAGES=(\n  replay-proxy\n)\n",
            "export RETIRED_RELEASE_IMAGES=(\n  \"a\"\n  \"a\"\n)\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_retired_release_images(bad)


class SelectForReleaseTest(unittest.TestCase):
    def test_entries_are_cut_to_the_release_images_and_sorted(self):
        selected = release_vex.select_for_release(
            [NOT_AFFECTED, AFFECTED], ["k8s-operator", "platform-agent"], VERSION, _windows(NOT_AFFECTED, AFFECTED)
        )
        self.assertEqual([entry["vulnerability"] for entry in selected], ["CVE-2026-11111", "GHSA-2c3f-4g5h-6j7m"])
        self.assertEqual(selected[1]["images"], ["k8s-operator"])
        self.assertEqual(release_vex.affected_images(selected), ["k8s-operator", "platform-agent"])

    def test_entry_for_an_image_the_release_does_not_ship_is_dropped(self):
        self.assertEqual(release_vex.select_for_release([NOT_AFFECTED], ["k8s-operator"], VERSION, _windows(NOT_AFFECTED)), [])


class AppliesFromTest(unittest.TestCase):
    """A statement is true from one release on; the source is read from main for every line."""

    def _selected(self, version, applies_from):
        entry = dict(NOT_AFFECTED, applies_from=applies_from)
        return release_vex.select_for_release([entry], RELEASE_IMAGES, version, _windows(entry))

    def test_a_line_patch_below_the_bound_gets_no_statement(self):
        self.assertEqual(self._selected("0.2.7", "0.3.0"), [])
        self.assertEqual(self._selected("0.2.99", "0.3.0"), [])

    def test_a_release_at_or_above_the_bound_gets_the_statement(self):
        for version in ("0.3.0", "0.3.1", "0.4.0", "1.0.0"):
            with self.subTest(version=version):
                self.assertEqual(len(self._selected(version, "0.3.0")), 1)

    def test_versions_compare_by_number_not_as_text(self):
        # As text "0.10.0" sorts below "0.9.0", and "0.9.0" above "0.10.0".
        self.assertEqual(len(self._selected("0.10.0", "0.9.0")), 1)
        self.assertEqual(self._selected("0.9.0", "0.10.0"), [])
        self.assertEqual(len(self._selected("0.3.10", "0.3.9")), 1)

    def test_applies_before_excludes_release_at_or_above_upper_bound(self):
        entry = dict(NOT_AFFECTED, applies_from="0.3.0", applies_before="0.5.0")
        for version in ("0.3.0", "0.4.9"):
            with self.subTest(version=version):
                self.assertEqual(len(release_vex.select_for_release([entry], RELEASE_IMAGES, version, _windows(entry))), 1)
        for version in ("0.5.0", "0.5.1", "0.10.0"):
            with self.subTest(version=version):
                self.assertEqual(release_vex.select_for_release([entry], RELEASE_IMAGES, version, _windows(entry)), [])


class ReleaseCommitTest(unittest.TestCase):
    """The checkout can be ahead of the commit the images were built from.

    A statement applies only when the release commit's own copy of the source
    states it too, so one that depends on a change is not made for a commit
    that predates the change.
    """

    def _selected(self, checkout, committed, version=VERSION):
        return release_vex.select_for_release(checkout, RELEASE_IMAGES, version, _windows(*committed))

    def test_candidate_older_than_the_statement_gets_none(self):
        self.assertEqual(self._selected([NOT_AFFECTED], []), [])

    def test_candidate_that_carries_the_statement_gets_it(self):
        (entry,) = self._selected([NOT_AFFECTED], [NOT_AFFECTED])
        self.assertEqual(entry["vulnerability"], NOT_AFFECTED["vulnerability"])

    def test_removal_in_the_checkout_drops_the_statement(self):
        self.assertEqual(self._selected([], [NOT_AFFECTED]), [])

    def test_identity_is_the_vulnerability_and_the_image(self):
        other_image = dict(NOT_AFFECTED, images=["k8s-operator"])
        other_id = dict(NOT_AFFECTED, vulnerability="CVE-2026-99999")
        self.assertEqual(self._selected([NOT_AFFECTED], [other_image]), [])
        self.assertEqual(self._selected([NOT_AFFECTED], [other_id]), [])
        # Only the images the commit states for the vulnerability are kept.
        (entry,) = self._selected([AFFECTED], [dict(AFFECTED, images=["web-console"])])
        self.assertEqual(entry["images"], ["web-console"])

    def test_text_is_the_checkouts_when_the_two_copies_differ(self):
        committed = dict(NOT_AFFECTED, impact_statement="An earlier wording.", assessed="2026-11-01")
        (entry,) = self._selected([NOT_AFFECTED], [committed])
        self.assertEqual(entry["impact_statement"], NOT_AFFECTED["impact_statement"])
        self.assertEqual(entry["assessed"], NOT_AFFECTED["assessed"])

    def test_backport_reaches_only_the_lines_that_carry_the_entry(self):
        # The change is on main from 0.5.0 and backported to 0.3.5; 0.4.2 has no backport.
        checkout = dict(NOT_AFFECTED, applies_from="0.3.5")
        main_commit = dict(NOT_AFFECTED, applies_from="0.5.0")
        self.assertEqual(self._selected([checkout], [], "0.3.4"), [])
        self.assertEqual(len(self._selected([checkout], [checkout], "0.3.5")), 1)
        self.assertEqual(self._selected([checkout], [], "0.4.2"), [])
        self.assertEqual(len(self._selected([checkout], [main_commit], "0.5.0")), 1)
        # Even when main widens applies_from to 0.3.5, a 0.4.2 commit carrying 0.5.0 does not confirm 0.4.2.
        self.assertEqual(self._selected([checkout], [main_commit], "0.4.2"), [])

    def test_single_window_replacement_is_not_confirmed_by_earlier_commit_window(self):
        older = dict(AFFECTED, images=["platform-agent"], applies_from="0.2.0")
        replacement = dict(NOT_AFFECTED, vulnerability=AFFECTED["vulnerability"], applies_from="0.3.0")
        self.assertEqual(self._selected([replacement], [older], "0.3.0"), [])

    def test_older_window_at_release_commit_does_not_confirm_newer_superseding_window(self):
        # Commit C1 precedes the superseding window added on main at 0.3.0; it carries
        # only the older 0.1.0 window (bounded, unbounded, or lacking applies_from).
        older_bounded = dict(AFFECTED, images=["platform-agent"], applies_from="0.1.0", applies_before="0.3.0")
        older_unbounded = dict(AFFECTED, images=["platform-agent"], applies_from="0.1.0")
        older_unversioned = {"vulnerability": AFFECTED["vulnerability"], "images": ["platform-agent"]}
        newer = dict(NOT_AFFECTED, vulnerability=AFFECTED["vulnerability"], applies_from="0.3.0")
        checkout = [older_bounded, newer]
        for committed in ([older_bounded], [older_unbounded]):
            windows = release_vex.statement_windows({"statements": committed})
            self.assertEqual(release_vex.select_for_release(checkout, RELEASE_IMAGES, "0.3.0", windows), [])
            self.assertEqual(len(release_vex.select_for_release(checkout, RELEASE_IMAGES, "0.2.5", windows)), 1)
        unversioned = release_vex.statement_windows({"statements": [older_unversioned]})
        self.assertEqual(release_vex.select_for_release(checkout, RELEASE_IMAGES, "0.3.0", unversioned), [])
        self.assertEqual(release_vex.select_for_release(checkout, RELEASE_IMAGES, "0.2.5", unversioned), [])
        both = release_vex.statement_windows({"statements": checkout})
        (selected,) = release_vex.select_for_release(checkout, RELEASE_IMAGES, "0.3.0", both)
        self.assertEqual(selected["status"], "not_affected")

    def test_a_commit_copy_of_an_older_shape_still_states_its_entries(self):
        old_shape = {"vulnerability": NOT_AFFECTED["vulnerability"], "images": ["platform-agent"], "state": "x"}
        source = {"statements": [old_shape, "not an entry", {"vulnerability": 7, "images": ["a"]}, {"images": "a"}]}
        self.assertEqual(
            release_vex.statement_windows(source), {(NOT_AFFECTED["vulnerability"], "platform-agent"): [(None, None)]}
        )
        for not_a_source in ([], {}, {"statements": {}}, "text", None):
            self.assertEqual(release_vex.statement_windows(not_a_source), {})

    def test_commit_without_a_readable_source_states_nothing(self):
        text = json.dumps({"statements": [NOT_AFFECTED]})
        cases = {
            "no commit": ("", lambda commit, path: text),
            "no file at the commit": ("abc", lambda commit, path: None),
            "invalid JSON": ("abc", lambda commit, path: '{"statements": ['),
            "a key twice": ("abc", lambda commit, path: '{"statements": [], "statements": ' + text[15:]),
        }
        for name, (commit, git_show) in cases.items():
            with self.subTest(case=name), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(release_vex.release_commit_windows(commit, git_show), {})
                self.assertIn("NOTE:", stderr.getvalue())

    def test_the_source_is_read_at_the_commit_from_its_path_in_the_tree(self):
        asked = []

        def git_show(commit, path):
            asked.append((commit, path))
            return json.dumps({"statements": [NOT_AFFECTED]})

        self.assertEqual(release_vex.release_commit_windows("abc123", git_show), _windows(NOT_AFFECTED))
        self.assertEqual(asked, [("abc123", "scripts/release/openvex_statements.json")])
        self.assertTrue((_REPO_ROOT / asked[0][1]).is_file())

    def test_git_show_reads_a_commit_not_the_working_tree(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        self.addCleanup(temp_dir.cleanup)
        path = pathlib.Path(repo_dir) / release_vex.SOURCE_REPOSITORY_PATH
        path.parent.mkdir(parents=True)
        before = git("rev-parse", "HEAD").stdout.strip()
        path.write_text(json.dumps({"statements": [NOT_AFFECTED]}))
        git("add", release_vex.SOURCE_REPOSITORY_PATH)
        git("commit", "-m", "add a statement")
        after = git("rev-parse", "HEAD").stdout.strip()
        path.write_text('{"statements": []}')
        cwd = os.getcwd()
        os.chdir(repo_dir)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(release_vex.release_commit_windows(before), {})
                self.assertEqual(release_vex.release_commit_windows(after), _windows(NOT_AFFECTED))
                self.assertEqual(release_vex.release_commit_windows("0" * 40), {})
        finally:
            os.chdir(cwd)


class BuildDocumentTest(unittest.TestCase):
    def _document(self, entries, refs):
        selected = release_vex.select_for_release(entries, RELEASE_IMAGES, VERSION, _windows(*entries))
        return release_vex.build_document(selected, VERSION, REPO, TIMESTAMP, release_vex.parse_image_refs(refs))

    def test_no_entry_gives_no_document(self):
        self.assertIsNone(self._document([], []))

    def test_not_affected_statement(self):
        document = self._document([NOT_AFFECTED], _refs(("platform-agent", REGISTRY, DIGEST_A)))
        self.assertEqual(document["@context"], "https://openvex.dev/ns/v0.2.0")
        self.assertEqual(
            document["@id"],
            "https://github.com/gke-labs/kube-agents/releases/download/0.3.0/kube-agents-0.3.0.openvex.json",
        )
        self.assertEqual(document["timestamp"], TIMESTAMP)
        self.assertEqual(document["version"], 1)
        self.assertTrue(document["author"])
        purl = f"pkg:oci/platform-agent@sha256%3A{DIGEST_A}?repository_url=ghcr.io/gke-labs/kube-agents/platform-agent"
        self.assertEqual(
            document["statements"],
            [
                {
                    "vulnerability": {"name": "CVE-2026-11111"},
                    "timestamp": "2026-12-01T00:00:00Z",
                    "products": [{"@id": purl, "identifiers": {"purl": purl}}],
                    "status": "not_affected",
                    "justification": "vulnerable_code_not_in_execute_path",
                    "impact_statement": "The image never starts the affected daemon.",
                }
            ],
        )

    def test_affected_statement_has_a_product_per_image_and_registry(self):
        refs = _refs(
            ("k8s-operator", REGISTRY, DIGEST_A),
            ("web-console", REGISTRY, DIGEST_B),
            ("k8s-operator", OTHER_REGISTRY, DIGEST_A),
            ("web-console", OTHER_REGISTRY, DIGEST_B),
        )
        (statement,) = self._document([AFFECTED], refs)["statements"]
        self.assertEqual(statement["status"], "affected")
        self.assertEqual(statement["action_statement"], AFFECTED["action_statement"])
        self.assertNotIn("justification", statement)
        self.assertEqual(
            [product["@id"] for product in statement["products"]],
            [
                f"pkg:oci/k8s-operator@sha256%3A{DIGEST_A}?repository_url={REGISTRY}/k8s-operator",
                f"pkg:oci/k8s-operator@sha256%3A{DIGEST_A}?repository_url={OTHER_REGISTRY}/k8s-operator",
                f"pkg:oci/web-console@sha256%3A{DIGEST_B}?repository_url={REGISTRY}/web-console",
                f"pkg:oci/web-console@sha256%3A{DIGEST_B}?repository_url={OTHER_REGISTRY}/web-console",
            ],
        )

    def test_subcomponents_are_carried_on_each_product(self):
        entry = dict(NOT_AFFECTED, subcomponents=["pkg:deb/debian/libfoo@1.2"])
        (statement,) = self._document([entry], _refs(("platform-agent", REGISTRY, DIGEST_A)))["statements"]
        self.assertEqual(
            statement["products"][0]["subcomponents"],
            [{"@id": "pkg:deb/debian/libfoo@1.2", "identifiers": {"purl": "pkg:deb/debian/libfoo@1.2"}}],
        )

    def test_output_does_not_depend_on_source_or_argument_order(self):
        refs = _refs(
            ("platform-agent", REGISTRY, DIGEST_A),
            ("k8s-operator", REGISTRY, DIGEST_A),
            ("web-console", REGISTRY, DIGEST_B),
        )
        first = release_vex.render_document(self._document([NOT_AFFECTED, AFFECTED], refs))
        second = release_vex.render_document(self._document([AFFECTED, NOT_AFFECTED], refs))
        self.assertEqual(first, second)
        self.assertTrue(first.endswith("}\n"))
        self.assertEqual(json.loads(first)["statements"][0]["vulnerability"]["name"], "CVE-2026-11111")

    def test_statement_keys_are_ones_openvex_defines(self):
        # The names the OpenVEX v0.2.0 schema allows; it refuses any other.
        document_keys = {"@context", "@id", "author", "role", "timestamp", "last_updated", "version", "tooling", "statements"}
        statement_keys = {
            "@id", "version", "vulnerability", "timestamp", "last_updated", "products", "status", "supplier",
            "status_notes", "justification", "impact_statement", "action_statement", "action_statement_timestamp",
        }
        entries = [dict(NOT_AFFECTED, status_notes="Checked."), AFFECTED]
        refs = _refs(
            ("platform-agent", REGISTRY, DIGEST_A),
            ("k8s-operator", REGISTRY, DIGEST_A),
            ("web-console", REGISTRY, DIGEST_B),
        )
        document = self._document(entries, refs)
        self.assertLessEqual(set(document), document_keys)
        for statement in document["statements"]:
            self.assertLessEqual(set(statement), statement_keys)
            self.assertTrue(statement["products"])

    def test_missing_digest_is_refused(self):
        with self.assertRaises(release_vex.VexError) as raised:
            self._document([AFFECTED], _refs(("k8s-operator", REGISTRY, DIGEST_A)))
        self.assertEqual(raised.exception.problems, ["no image reference by digest for 'web-console'"])

    def test_image_reference_without_a_digest_is_refused(self):
        for pair in (
            "platform-agent",
            f"platform-agent={REGISTRY}/platform-agent:0.3.0",
            f"platform-agent={REGISTRY}/platform-agent@sha256:abc",
            f"platform-agent={REGISTRY}/platform-agent@sha512:{DIGEST_A}",
        ):
            with self.subTest(pair=pair), self.assertRaises(release_vex.VexError):
                release_vex.parse_image_refs([pair])


class RenderNotesTest(unittest.TestCase):
    ALL_REFS = _refs(
        ("k8s-operator", REGISTRY, DIGEST_A),
        ("web-console", REGISTRY, DIGEST_B),
        ("platform-agent", REGISTRY, DIGEST_A),
    )
    ASSETS = [
        "checksums.txt",
        "checksums.txt.bundle",
        "k8s-operator-0.3.0.spdx.json",
        "kube-agents-0.3.0.cdx.json",
        "kube-agents-0.3.0.spdx.json",
        "kube-agents-0.3.0.tar.gz",
    ]

    def _notes(self, entries, refs, assets=None):
        selected = release_vex.select_for_release(entries, RELEASE_IMAGES, VERSION, _windows(*entries))
        document = release_vex.build_document(selected, VERSION, REPO, TIMESTAMP, release_vex.parse_image_refs(refs))
        assets = list(self.ASSETS if assets is None else assets)
        if document is not None:
            assets.append("kube-agents-0.3.0.openvex.json")
        return release_vex.render_notes(VERSION, REPO, document, assets)

    def test_no_statement_is_said_explicitly(self):
        notes = self._notes([], [])
        self.assertTrue(notes.startswith("## Known Issues & Security\n"))
        self.assertIn("No OpenVEX statement applies to the images of this release", notes)
        self.assertNotIn("openvex.json", notes)
        self.assertIn("### Known Issues\n", notes)
        self.assertIn("https://github.com/gke-labs/kube-agents/blob/main/SECURITY.md", notes)
        self.assertTrue(notes.endswith("\n"))

    def test_sboms_and_signature_are_linked(self):
        notes = self._notes([], [])
        base = "https://github.com/gke-labs/kube-agents/releases/download/0.3.0/"
        self.assertIn("Software bills of materials (Syft): 3 files<", notes)
        for asset in ("k8s-operator-0.3.0.spdx.json", "kube-agents-0.3.0.cdx.json", "checksums.txt.bundle"):
            self.assertIn(f"[`{asset}`]({base}{asset})", notes)
        self.assertNotIn("kube-agents-0.3.0.tar.gz", notes)

    def test_absent_assets_are_not_linked(self):
        notes = self._notes([], [], assets=[])
        self.assertIn("This release attaches no software bill of materials.", notes)
        self.assertNotIn("checksums.txt", notes)
        self.assertNotIn("releases/download", notes)

    def test_not_affected_statement_is_summarised(self):
        notes = self._notes([NOT_AFFECTED], _refs(("platform-agent", REGISTRY, DIGEST_A)))
        self.assertIn(
            "[`kube-agents-0.3.0.openvex.json`]"
            "(https://github.com/gke-labs/kube-agents/releases/download/0.3.0/kube-agents-0.3.0.openvex.json)",
            notes,
        )
        self.assertIn("The document has 1 statement about", notes)
        self.assertIn(
            "- `CVE-2026-11111` in `platform-agent`: not affected (`vulnerable_code_not_in_execute_path`).\n\n"
            "  The image never starts the affected daemon.",
            notes,
        )
        self.assertNotIn("No OpenVEX statement applies", notes)

    def test_the_documents_own_signature_is_linked_only_when_attached(self):
        refs = _refs(("platform-agent", REGISTRY, DIGEST_A))
        bundle = "kube-agents-0.3.0.openvex.json.bundle"
        link = f"[`{bundle}`](https://github.com/gke-labs/kube-agents/releases/download/0.3.0/{bundle}) is its Cosign signature."
        self.assertIn(link, self._notes([NOT_AFFECTED], refs, assets=self.ASSETS + [bundle]))
        self.assertNotIn(bundle, self._notes([NOT_AFFECTED], refs))

    def test_statement_text_is_not_read_as_markdown(self):
        text = r"Upgrade @babel/traverse *v1* _x_ ~2~ [link](u) & #12 <!-- <tag> > quote \end"
        notes = self._notes([dict(AFFECTED, action_statement=text)], self.ALL_REFS)
        self.assertIn(
            "affected, no upstream fix.\n\n"
            r"  Upgrade &#64;babel/traverse \*v1\* \_x\_ \~2\~ \[link\](u) &amp; &#35;12 &lt;!-- &lt;tag&gt; &gt; quote \\end"
            "\n",
            notes,
        )
        # Raw unescaped triggers never appear in the rendered notes.
        self.assertNotIn("@babel/traverse", notes)
        self.assertNotIn("#12", notes)
        self.assertNotIn("<!--", notes)
        self.assertIn("### Known Issues", notes.split("&lt;!--")[1])

    def test_leading_block_markers_are_escaped_in_subparagraph(self):
        for raw, expected in (
            ("- list item", r"\- list item"),
            ("+ plus item", r"\+ plus item"),
            ("---", r"\---"),
            ("1. ordered item", r"1\. ordered item"),
            ("2) paren item", r"2\) paren item"),
            ("~~~note", r"\~\~\~note"),
        ):
            notes = self._notes([dict(AFFECTED, action_statement=raw)], self.ALL_REFS)
            self.assertIn(f"affected, no upstream fix.\n\n  {expected}\n", notes)

    def test_text_from_a_document_with_a_backtick_is_escaped_in_prose(self):
        # The validator refuses a backtick, but the notes are rendered from the
        # document, and a document is whatever is in the dist directory.
        document = {
            "statements": [
                {
                    "vulnerability": {"name": "CVE-2026-11111"},
                    "products": [{"@id": "pkg:oci/platform-agent@sha256%3A" + DIGEST_A}],
                    "status": "affected",
                    "action_statement": "close ` then @someone and\na second line",
                }
            ]
        }
        notes = release_vex.render_notes(VERSION, REPO, document, [])
        self.assertIn("fix.\n\n  close \\` then &#64;someone and a second line\n", notes)
        ends = dict(document["statements"][0], action_statement="ends with `")
        self.assertIn("fix.\n\n  ends with \\`\n", release_vex.render_notes(VERSION, REPO, {"statements": [ends]}, []))

    def test_one_file_is_singular(self):
        notes = self._notes([], [], assets=["k8s-operator-0.3.0.spdx.json"])
        self.assertIn("Software bills of materials (Syft): 1 file<", notes)

    def test_checksums_sentence_does_not_claim_the_signature_files(self):
        notes = self._notes([], [])
        self.assertIn("holds the SHA-256 of each file of the release that is not a Cosign signature", notes)
        self.assertNotIn("each file above", notes)

    def test_affected_statement_names_each_image_once(self):
        refs = _refs(
            ("k8s-operator", REGISTRY, DIGEST_A),
            ("k8s-operator", OTHER_REGISTRY, DIGEST_A),
            ("web-console", REGISTRY, DIGEST_B),
            ("web-console", OTHER_REGISTRY, DIGEST_B),
        )
        notes = self._notes([AFFECTED, NOT_AFFECTED], refs + _refs(("platform-agent", REGISTRY, DIGEST_A)))
        self.assertIn("The document has 2 statements about", notes)
        self.assertIn(
            "- `GHSA-2c3f-4g5h-6j7m` in `k8s-operator`, `web-console`: affected, no upstream fix.\n\n"
            "  No upstream fix exists. Keep the console behind the cluster's ingress policy.",
            notes,
        )

    def test_notes_carry_no_digest_and_no_count_of_findings(self):
        notes = self._notes([NOT_AFFECTED], _refs(("platform-agent", REGISTRY, DIGEST_A)))
        self.assertNotIn(DIGEST_A, notes)
        self.assertNotIn("Critical", notes)
        self.assertNotIn("High", notes)


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp = pathlib.Path(temp_dir.name)
        self.dist = self.temp / "dist"
        self.dist.mkdir()
        self.statements = self.temp / "statements.json"
        self.output = self.dist / "kube-agents-0.3.0.openvex.json"
        # What `git show <release commit>:<path>` answers: by default the
        # release commit carries what the checkout does.
        self.committed = None
        patcher = mock.patch.object(release_vex, "_git_show", lambda commit, path: self.committed)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, *entries, committed=None):
        self.statements.write_text(json.dumps({"statements": list(entries)}))
        self.committed = json.dumps({"statements": list(entries if committed is None else committed)})

    def _run(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = release_vex.main([argv[0], "--statements", str(self.statements), *argv[1:]])
        stderr = io.StringIO("".join(line for line in stderr.getvalue().splitlines(True) if "NOTE:" not in line))
        return code, stdout.getvalue(), stderr.getvalue()

    def _release_args(self):
        return ["--release-commit", "abc123"] + [arg for image in RELEASE_IMAGES for arg in ("--release-image", image)]

    def _document_args(self, *refs):
        args = ["--version", VERSION, "--repo", REPO, "--timestamp", TIMESTAMP, "--dist-dir", str(self.dist)]
        return args + self._release_args() + [arg for ref in refs for arg in ("--image-ref", ref)]

    def _notes_args(self, version=VERSION):
        return ["--version", version, "--repo", REPO, "--dist-dir", str(self.dist)] + self._release_args()

    def test_a_failure_is_an_error_line_not_a_traceback(self):
        self._write(dict(AFFECTED, status=["affected"]))
        code, _, stderr = self._run("validate")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: statements[0]: 'status' must be one of", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_validate_refuses_a_trailing_newline(self):
        self._write(dict(NOT_AFFECTED, images=["platform-agent\n"]))
        code, _, stderr = self._run("validate")
        self.assertEqual(code, 1)
        self.assertIn("is not a release image name", stderr)

    def test_asset_name_is_the_name_document_writes(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(release_vex.main(["asset-name", "--version", VERSION]), 0)
        self.assertEqual(stdout.getvalue(), self.output.name + "\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(release_vex.main(["asset-name", "--version", "0.3.0\n"]), 1)

    def test_every_command_leaves_out_a_statement_above_the_release(self):
        # A patch of an older line: main's statement starts at 0.3.0.
        self._write(NOT_AFFECTED)
        old = "0.2.9"
        code, stdout, _ = self._run("images", "--version", old, *self._release_args())
        self.assertEqual((code, stdout), (0, ""))
        args = self._document_args()
        args[args.index("--version") + 1] = old
        code, stdout, _ = self._run("document", *args)
        self.assertEqual(code, 0)
        self.assertIn("no OpenVEX document written", stdout)
        self.assertEqual(list(self.dist.iterdir()), [])
        code, stdout, _ = self._run("notes", *self._notes_args(old))
        self.assertEqual(code, 0)
        self.assertIn("No OpenVEX statement applies", stdout)

    def test_every_command_leaves_out_a_statement_the_release_commit_does_not_carry(self):
        # The reviewer's run: one statement in the checkout, none at the release commit.
        self._write(NOT_AFFECTED, committed=[])
        code, stdout, _ = self._run("images", "--version", VERSION, *self._release_args())
        self.assertEqual((code, stdout), (0, ""))
        code, stdout, _ = self._run("document", *self._document_args())
        self.assertEqual(code, 0)
        self.assertIn("no OpenVEX document written", stdout)
        self.assertEqual(list(self.dist.iterdir()), [])
        code, stdout, _ = self._run("notes", *self._notes_args())
        self.assertEqual(code, 0)
        self.assertIn("No OpenVEX statement applies", stdout)

    def test_cli_does_not_promote_older_commit_window_into_newer_superseding_window(self):
        older = dict(AFFECTED, images=["platform-agent"], applies_from="0.1.0", applies_before=VERSION)
        newer = dict(NOT_AFFECTED, vulnerability=AFFECTED["vulnerability"], applies_from=VERSION)
        self._write(older, newer, committed=[older])
        code, stdout, _ = self._run("images", "--version", VERSION, *self._release_args())
        self.assertEqual((code, stdout), (0, ""))
        code, stdout, _ = self._run("document", *self._document_args())
        self.assertEqual(code, 0)
        self.assertIn("no OpenVEX document written", stdout)

    def test_release_commit_with_no_source_gets_no_statement(self):
        self._write(NOT_AFFECTED)
        self.committed = None
        code, stdout, _ = self._run("document", *self._document_args())
        self.assertEqual(code, 0)
        self.assertIn("no OpenVEX document written", stdout)

    def test_the_release_commit_is_a_required_argument(self):
        self._write(NOT_AFFECTED)
        args = [arg for arg in self._release_args() if arg not in ("--release-commit", "abc123")]
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            release_vex.main(["images", "--statements", str(self.statements), "--version", VERSION, *args])

    def test_notes_refuse_a_document_an_earlier_run_left(self):
        # Run one wrote the document; run two, for the same version, has no statement.
        self._write(NOT_AFFECTED)
        self._run("document", *self._document_args(*_refs(("platform-agent", REGISTRY, DIGEST_A))))
        self.assertTrue(self.output.exists())
        self._write()
        code, stdout, stderr = self._run("notes", *self._notes_args())
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn(f"no statement applies to release 0.3.0 but {self.output} exists", stderr)

    def test_duplicate_key_is_an_error_line(self):
        self.statements.write_text('{"statements": [], "statements": []}')
        code, _, stderr = self._run("validate")
        self.assertEqual(code, 1)
        self.assertIn("ERROR:", stderr)
        self.assertIn("the key 'statements' occurs twice", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_the_script_runs_as_a_program(self):
        argv = [str(_SCRIPT), "asset-name", "--version", VERSION]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as stdout:
            with self.assertRaises(SystemExit) as exited:
                runpy.run_path(str(_SCRIPT), run_name="__main__")
        self.assertEqual(exited.exception.code, 0)
        self.assertEqual(stdout.getvalue(), "kube-agents-0.3.0.openvex.json\n")

    def test_notes_require_the_documents_signature_when_asked(self):
        self._write(NOT_AFFECTED)
        self._run("document", *self._document_args(*_refs(("platform-agent", REGISTRY, DIGEST_A))))
        code, stdout, stderr = self._run("notes", "--require-signature", *self._notes_args())
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("its Cosign signature kube-agents-0.3.0.openvex.json.bundle does not", stderr)
        (self.dist / "kube-agents-0.3.0.openvex.json.bundle").write_text("x")
        code, stdout, _ = self._run("notes", "--require-signature", *self._notes_args())
        self.assertEqual(code, 0)
        self.assertIn("is its Cosign signature", stdout)

    def test_notes_with_no_document_need_no_signature(self):
        self._write()
        self.assertEqual(self._run("notes", "--require-signature", *self._notes_args())[0], 0)

    def test_validate_reports_each_problem_and_fails(self):
        self._write(dict(NOT_AFFECTED, justification="nope"), dict(AFFECTED, images=[]))
        code, _, stderr = self._run("validate")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: statements[0]: 'justification' must be one of", stderr)
        self.assertIn("ERROR: statements[1]: 'images' must be a non-empty list", stderr)

    def test_validate_known_image(self):
        self._write(NOT_AFFECTED)
        self.assertEqual(self._run("validate", "--known-image", "platform-agent")[0], 0)
        self.assertEqual(self._run("validate", "--known-image", "k8s-operator")[0], 1)

    def test_images_prints_only_release_images_the_statements_name(self):
        self._write(NOT_AFFECTED, dict(AFFECTED, images=["web-console", "retired-image"]))
        code, stdout, _ = self._run("images", "--version", VERSION, *self._release_args())
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "platform-agent\nweb-console\n")

    def test_document_is_written_and_is_the_same_on_a_second_run(self):
        self._write(NOT_AFFECTED)
        ref = _refs(("platform-agent", REGISTRY, DIGEST_A))
        self.assertEqual(self._run("document", *self._document_args(*ref))[0], 0)
        first = self.output.read_bytes()
        self.assertEqual(self._run("document", *self._document_args(*ref))[0], 0)
        self.assertEqual(self.output.read_bytes(), first)
        self.assertEqual(json.loads(first)["statements"][0]["status"], "not_affected")

    def test_document_with_no_statement_writes_nothing_and_removes_a_stale_one(self):
        self._write()
        self.output.write_text("{}")
        code, stdout, _ = self._run("document", *self._document_args())
        self.assertEqual(code, 0)
        self.assertIn("no OpenVEX document written", stdout)
        self.assertFalse(self.output.exists())

    def test_document_refuses_a_malformed_source_and_writes_nothing(self):
        self._write(dict(AFFECTED, status="unknown"))
        code, _, stderr = self._run("document", *self._document_args())
        self.assertEqual(code, 1)
        self.assertIn("'status' must be one of", stderr)
        self.assertFalse(self.output.exists())

    def test_document_refuses_a_bad_version_or_timestamp(self):
        self._write(NOT_AFFECTED)
        ref = _refs(("platform-agent", REGISTRY, DIGEST_A))
        args = self._document_args(*ref)
        for flag, value in (("--version", "v0.3.0"), ("--timestamp", "2026-12-07 10:00")):
            changed = list(args)
            changed[changed.index(flag) + 1] = value
            with self.subTest(flag=flag):
                self.assertEqual(self._run("document", *changed)[0], 1)
                self.assertFalse(self.output.exists())

    def test_notes_read_the_document_in_the_dist_directory(self):
        self._write(NOT_AFFECTED)
        self._run("document", *self._document_args(*_refs(("platform-agent", REGISTRY, DIGEST_A))))
        (self.dist / "checksums.txt").write_text("x")
        (self.dist / "checksums.txt.bundle").write_text("x")
        code, stdout, _ = self._run("notes", *self._notes_args())
        self.assertEqual(code, 0)
        self.assertIn("- `CVE-2026-11111` in `platform-agent`: not affected", stdout)
        self.assertIn("checksums.txt.bundle", stdout)

    def test_notes_with_no_statement_and_no_document(self):
        self._write()
        code, stdout, _ = self._run("notes", *self._notes_args())
        self.assertEqual(code, 0)
        self.assertIn("No OpenVEX statement applies", stdout)

    def test_notes_refuse_to_say_none_when_the_document_is_missing(self):
        self._write(NOT_AFFECTED)
        code, stdout, stderr = self._run("notes", *self._notes_args())
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("1 statement(s) apply to release 0.3.0", stderr)

    def test_notes_refuse_an_unreadable_document(self):
        self._write(NOT_AFFECTED)
        for content in ("not json", "{}", '{"statements": []}', '{"statements": [{"status": "affected"}]}'):
            self.output.write_text(content)
            with self.subTest(content=content):
                code, stdout, _ = self._run("notes", *self._notes_args())
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")


if __name__ == "__main__":
    unittest.main()
