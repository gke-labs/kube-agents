#!/usr/bin/env python3
"""Unit tests for the computation of the Debian snapshot day.

Run: cd scripts && python3 -m unittest test_debian_snapshot_day

Nothing reaches the network and nothing starts a command: the script gets a
fetch function that answers from a dict, and a small Dockerfile in a temporary
folder. The addresses and the `InRelease` texts of the test are written out
here and not made from the tables of the script, so a wrong form in a table
fails a test. Three tests read the real Dockerfile of the repository: they
hold the ties between the script and the build.
"""

import contextlib
import datetime
import hashlib
import io
import json
import lzma
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import debian_snapshot_day as snapshot

REPO_ROOT = _HERE.parent
REAL_DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
UTC = datetime.timezone.utc
# The run is on 2026-12-16, so the new day is the day before it at 12:00.
NOW = datetime.datetime(2026, 12, 16, 6, 0, 0, tzinfo=UTC)
PIN = "20261209T120000Z"
NEW_DAY = "20261215T120000Z"
ROOT = "https://snapshot.debian.org"
TIMESTAMPS = ROOT + "/mr/timestamp/"
# An import after the new day in each of the two archives, and older imports.
IMPORTS = {
    "debian": ["20261209T083744Z", "20261215T082954Z", "20261215T143649Z"],
    "debian-security": ["20261209T060436Z", "20261215T115613Z", "20261215T121311Z"],
    "debian-ports": ["20261216T000000Z"],
}
SUITE_PATHS = {
    "trixie": "debian",
    "trixie-updates": "debian",
    "trixie-security": "debian-security",
}
ARCHES = ("amd64", "arm64")


def index(packages):
    """A package index as the archive serves it: xz of stanzas with more fields than the script reads.
    A package is (name, version) or (name, version, the value of its `Source` field)."""
    stanzas = []
    for name, version, *source in packages:
        source_line = f"Source: {source[0]}\n" if source else ""
        stanzas.append(f"Package: {name}\n{source_line}Version: {version}\nDepends: libc6 (>= 2.41)\nDescription: a package\n Source: text of the description\n")
    return lzma.compress("\n".join(stanzas).encode())


def in_release(indexes):
    """An `InRelease` text with the three sum blocks of the real file, for the indexes of each arch."""
    lines = ["-----BEGIN PGP SIGNED MESSAGE-----", "Hash: SHA512", "", "Origin: Debian", "Date: Tue, 15 Dec 2026 11:38:44 UTC", "MD5Sum:"]
    lines += [f" {hashlib.md5(data).hexdigest()} {len(data):8d} main/binary-{arch}/Packages.xz" for arch, data in indexes.items()]
    lines += ["SHA1:"] + [f" {hashlib.sha1(data).hexdigest()} {len(data):8d} main/binary-{arch}/Packages.xz" for arch, data in indexes.items()]
    lines += ["SHA256:"]
    for arch, data in indexes.items():
        lines.append(f" {hashlib.sha256(b'other').hexdigest()} {7:8d} main/binary-{arch}/Packages.gz")
        lines.append(f" {hashlib.sha256(data).hexdigest()} {len(data):8d} main/binary-{arch}/Packages.xz")
        lines.append(f" {hashlib.sha256(b'other').hexdigest()} {7:8d} contrib/binary-{arch}/Packages.xz")
        # A name that differs only where the real name has its dot.
        lines.append(f" {hashlib.sha256(b'decoy').hexdigest()} {7:8d} main/binary-{arch}/Packages-xz")
    lines += ["-----BEGIN PGP SIGNATURE-----", "", "iQIzBAEBCgAdFiEE", "-----END PGP SIGNATURE-----"]
    return ("\n".join(lines) + "\n").encode()


def archive(days, imports=None):
    """The answers of a stand-in archive. `days` is {day: {suite: {arch: [(package, version)]}}}."""
    answers = {TIMESTAMPS: json.dumps({"_comment": "foo", "result": IMPORTS if imports is None else imports}).encode()}
    for day, suites in days.items():
        for suite, arches in suites.items():
            base = f"{ROOT}/archive/{SUITE_PATHS[suite]}/{day}/dists/{suite}"
            indexes = {arch: index(packages) for arch, packages in arches.items()}
            answers[f"{base}/InRelease"] = in_release(indexes)
            for arch, data in indexes.items():
                answers[f"{base}/main/binary-{arch}/Packages.xz"] = data
    return answers


def same(packages):
    return {arch: list(packages) for arch in ARCHES}


BASE = [("bash", "5.2.37-2"), ("openssl", "3.5.4-1"), ("zlib1g", "1:1.3.1-1")]
# The state of the pin: the three suites.
PINNED = {"trixie": same(BASE), "trixie-updates": same([]), "trixie-security": same([("openssl", "3.5.4-1+deb13u1")])}


class Fetch:
    """Answers from a dict and records each address that the script reads."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        if url not in self.answers:
            raise OSError(f"HTTP Error 404: no answer for {url}")
        return self.answers[url]


class SnapshotDayTest(unittest.TestCase):
    def setUp(self):
        # No test reaches the network: the default fetch of the script refuses.
        patcher = mock.patch.object(snapshot.report, "fetch_https", side_effect=AssertionError("a test reached the network"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def assess(self, days, imports=None, pin=PIN, now=NOW):
        fetch = Fetch(archive(days, imports))
        return snapshot.assess(pin, now, fetch), fetch


class NewDayTest(SnapshotDayTest):
    def test_the_new_day_is_the_day_before_the_run_at_noon(self):
        self.assertEqual(snapshot.new_day(NOW), "20261215T120000Z")
        self.assertEqual(snapshot.new_day(datetime.datetime(2026, 12, 16, 23, 59, 59, tzinfo=UTC)), "20261215T120000Z")

    def test_the_new_day_crosses_a_month_and_a_year(self):
        self.assertEqual(snapshot.new_day(datetime.datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)), "20261231T120000Z")
        self.assertEqual(snapshot.new_day(datetime.datetime(2028, 3, 1, 5, 0, 0, tzinfo=UTC)), "20280229T120000Z")

    def test_a_new_day_that_is_not_later_than_the_pin_reads_nothing(self):
        for pin in ("20261215T120000Z", "20261215T180000Z", "20261220T120000Z"):
            with self.subTest(pin=pin):
                result, fetch = self.assess({}, pin=pin)
                self.assertEqual(result["result"], "not-newer")
                self.assertEqual((result["pin"], result["new_day"], result["suites"]), (pin, NEW_DAY, []))
                self.assertEqual(fetch.calls, [])


class PinTest(SnapshotDayTest):
    def test_the_pin_is_the_one_arg_line(self):
        text = "# ARG DEBIAN_SNAPSHOT=20200101T000000Z in a comment\nARG DEBIAN_SNAPSHOT=20261209T120000Z\nARG DEBIAN_SNAPSHOT_URL=https://snapshot.debian.org/archive\nARG DEBIAN_SNAPSHOT\n"
        self.assertEqual(snapshot.read_pin(text), "20261209T120000Z")

    def test_no_line_two_lines_and_a_value_that_is_no_day_are_faults(self):
        for text in (
            "FROM scratch\n",
            "ARG DEBIAN_SNAPSHOT=20261209T120000Z\nARG DEBIAN_SNAPSHOT=20261210T120000Z\n",
            "ARG DEBIAN_SNAPSHOT=2026-12-09\n",
            # The form of a day, and no day of the calendar.
            "ARG DEBIAN_SNAPSHOT=20261232T120000Z\n",
            "ARG DEBIAN_SNAPSHOT=20261209T250000Z\n",
            "ARG DEBIAN_SNAPSHOT=20261209T120000Z # a comment\n",
            "ARG DEBIAN_SNAPSHOT=\n",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                snapshot.read_pin(text)


class FinalCheckTest(SnapshotDayTest):
    def test_a_day_that_the_archive_answers_for_but_has_no_later_import_is_not_final(self):
        # The archive answers for each time, also one in the future, with its newest state. So the
        # stand-in has the files of the new day, and a list with no import after it.
        for name in ("debian", "debian-security"):
            with self.subTest(archive=name):
                imports = {**IMPORTS, name: [stamp for stamp in IMPORTS[name] if stamp <= NEW_DAY]}
                changed = {**PINNED, "trixie-security": same([("openssl", "3.5.4-1+deb13u2")])}
                result, fetch = self.assess({PIN: PINNED, NEW_DAY: changed}, imports=imports)
                self.assertEqual(result["result"], "not-final")
                self.assertIn(f"`{name}`", result["reason"])
                self.assertEqual(result["suites"], [])
                self.assertEqual(fetch.calls, [TIMESTAMPS])

    def test_an_import_at_exactly_the_new_day_is_not_later(self):
        imports = {**IMPORTS, "debian": ["20261209T083744Z", NEW_DAY]}
        result, _ = self.assess({PIN: PINNED, NEW_DAY: PINNED}, imports=imports)
        self.assertEqual(result["result"], "not-final")

    def test_a_later_import_of_another_archive_does_not_count(self):
        imports = {"debian": ["20261209T083744Z"], "debian-security": ["20261209T060436Z"], "debian-ports": ["20261216T000000Z"]}
        result, _ = self.assess({PIN: PINNED, NEW_DAY: PINNED}, imports=imports)
        self.assertEqual(result["result"], "not-final")

    def test_an_empty_list_of_one_archive_is_not_final(self):
        # A list with no import is a list: no import after the new day.
        result, fetch = self.assess({PIN: PINNED, NEW_DAY: PINNED}, imports={**IMPORTS, "debian-security": []})
        self.assertEqual(result["result"], "not-final")
        self.assertIn("`debian-security`", result["reason"])
        self.assertEqual(fetch.calls, [TIMESTAMPS])

    def test_a_list_with_another_form_is_not_checked(self):
        later = '["20261216T000000Z"]'
        for body in (
            b"<html>busy</html>",
            b'{"result": {"debian": ["20261216T000000Z"]}}',
            b'{"result": {"debian": ["tomorrow"], "debian-security": []}}',
            # A text that sorts behind each day, and a number.
            ('{"result": {"debian": ["tomorrow"], "debian-security": %s}}' % later).encode(),
            ('{"result": {"debian": [20261216], "debian-security": %s}}' % later).encode(),
            ('{"result": {"debian": "20261216T000000Z", "debian-security": %s}}' % later).encode(),
            # A value that is no list: an empty text, an empty object, and an object with days as its keys.
            ('{"result": {"debian": "", "debian-security": %s}}' % later).encode(),
            ('{"result": {"debian": {}, "debian-security": %s}}' % later).encode(),
            ('{"result": {"debian": {"20261216T000000Z": 1}, "debian-security": %s}}' % later).encode(),
            ('{"result": {"debian": null, "debian-security": %s}}' % later).encode(),
            # A later time with the form of a day that is no day of the calendar.
            ('{"result": {"debian": ["20261232T000000Z"], "debian-security": %s}}' % later).encode(),
            ('{"result": {"debian": ["20261209T083744Z", "99999999T999999Z"], "debian-security": %s}}' % later).encode(),
            ('{"result": {"debian": %s, "debian-security": ["20261216T250000Z"]}}' % later).encode(),
            b'{"other": {}}',
            b"[]",
        ):
            with self.subTest(body=body):
                fetch = Fetch({**archive({PIN: PINNED, NEW_DAY: PINNED}), TIMESTAMPS: body})
                result = snapshot.assess(PIN, NOW, fetch)
                self.assertEqual(result["result"], "not-checked")
                self.assertEqual(result["suites"], [])


class ChangeCheckTest(SnapshotDayTest):
    def test_equal_sums_give_no_change_and_no_index_is_read(self):
        result, fetch = self.assess({PIN: PINNED, NEW_DAY: PINNED})
        self.assertEqual(result["result"], "no-change")
        self.assertEqual(result["suites"], [])
        self.assertEqual(
            fetch.calls,
            [TIMESTAMPS]
            + [
                f"{ROOT}/archive/{path}/{day}/dists/{suite}/InRelease"
                for suite, path in (("trixie", "debian"), ("trixie-updates", "debian"), ("trixie-security", "debian-security"))
                for day in (PIN, NEW_DAY)
            ],
        )

    def test_a_changed_security_index_gives_a_move_with_the_list_by_source_package(self):
        # Three binary packages of the source `openssl` move, and the source `curl` is new with two.
        old_security = [("openssl", "3.5.4-1+deb13u1"), ("libssl3t64", "3.5.4-1+deb13u1", "openssl"), ("libssl-dev", "3.5.4-1+deb13u1", "openssl"), ("unbound", "1.22.0-2+deb13u1")]
        new_security = [
            ("openssl", "3.5.4-1+deb13u2"),
            ("libssl3t64", "3.5.4-1+deb13u2", "openssl"),
            ("libssl-dev", "3.5.4-1+deb13u2", "openssl"),
            ("unbound", "1.22.0-2+deb13u1"),
            ("curl", "8.14.1-2+deb13u3"),
            ("libcurl4t64", "8.14.1-2+deb13u3", "curl"),
        ]
        result, fetch = self.assess({PIN: {**PINNED, "trixie-security": same(old_security)}, NEW_DAY: {**PINNED, "trixie-security": same(new_security)}})
        self.assertEqual(result["result"], "move")
        self.assertEqual(
            result["suites"],
            [
                {
                    "suite": "trixie-security",
                    "count": 2,
                    "sources": [
                        {"source": "curl", "old": None, "new": "8.14.1-2+deb13u3", "packages": 2, "arches": ["amd64", "arm64"]},
                        {"source": "openssl", "old": "3.5.4-1+deb13u1", "new": "3.5.4-1+deb13u2", "packages": 3, "arches": ["amd64", "arm64"]},
                    ],
                }
            ],
        )
        # The indexes of the two suites with equal sums are not read.
        indexes = [url for url in fetch.calls if url.endswith("Packages.xz")]
        self.assertEqual(len(indexes), 4)
        self.assertTrue(all("/debian-security/" in url and "/dists/trixie-security/main/binary-" in url for url in indexes))

    def test_the_source_field_with_a_version_in_brackets_gives_the_name_alone(self):
        # A binary package with a version of its own names the version of its source in brackets.
        old = same([("libgcc-s1", "14.2.0-19", "gcc-14"), ("emacs-nox", "1:30.1+1-6+deb13u1", "emacs (30.1+1-6+deb13u1)")])
        new = same([("libgcc-s1", "14.2.0-19", "gcc-14"), ("emacs-nox", "1:30.1+1-6+deb13u2", "emacs (30.1+1-6+deb13u2)")])
        result, _ = self.assess({PIN: {**PINNED, "trixie-security": old}, NEW_DAY: {**PINNED, "trixie-security": new}})
        self.assertEqual(result["suites"][0]["sources"], [{"source": "emacs", "old": "1:30.1+1-6+deb13u1", "new": "1:30.1+1-6+deb13u2", "packages": 1, "arches": ["amd64", "arm64"]}])

    def test_a_change_of_one_arch_names_that_arch_and_reads_only_its_indexes(self):
        new = {"amd64": [("openssl", "3.5.4-1+deb13u1")], "arm64": [("openssl", "3.5.4-1+deb13u1+b1")]}
        result, fetch = self.assess({PIN: PINNED, NEW_DAY: {**PINNED, "trixie-security": new}})
        self.assertEqual(result["result"], "move")
        self.assertEqual(result["suites"][0]["sources"], [{"source": "openssl", "old": "3.5.4-1+deb13u1", "new": "3.5.4-1+deb13u1+b1", "packages": 1, "arches": ["arm64"]}])
        self.assertEqual([url for url in fetch.calls if url.endswith("Packages.xz")], [f"{ROOT}/archive/debian-security/{day}/dists/trixie-security/main/binary-arm64/Packages.xz" for day in (PIN, NEW_DAY)])

    def test_arches_with_another_change_of_one_source_get_a_row_each(self):
        new = {"amd64": [("openssl", "3.5.4-1+deb13u2")], "arm64": [("openssl", "3.5.4-1+deb13u2+b1"), ("libssl3t64", "3.5.4-1+deb13u2+b1", "openssl")]}
        result, _ = self.assess({PIN: PINNED, NEW_DAY: {**PINNED, "trixie-security": new}})
        self.assertEqual(
            result["suites"][0],
            {
                "suite": "trixie-security",
                # One source package, in two rows.
                "count": 1,
                "sources": [
                    {"source": "openssl", "old": "3.5.4-1+deb13u1", "new": "3.5.4-1+deb13u2", "packages": 1, "arches": ["amd64"]},
                    {"source": "openssl", "old": "3.5.4-1+deb13u1", "new": "3.5.4-1+deb13u2+b1", "packages": 2, "arches": ["arm64"]},
                ],
            },
        )

    def test_a_removed_source_and_two_versions_of_one_package(self):
        old = same([("openssl", "3.5.4-1+deb13u1"), ("gone", "1.0-1"), ("libgone1", "1.0-1", "gone")])
        new = same([("openssl", "3.5.4-1+deb13u1"), ("openssl", "3.5.4-1+deb13u2")])
        result, _ = self.assess({PIN: {**PINNED, "trixie-security": old}, NEW_DAY: {**PINNED, "trixie-security": new}})
        self.assertEqual(
            [(change["source"], change["old"], change["new"], change["packages"]) for change in result["suites"][0]["sources"]],
            [("gone", "1.0-1", None, 2), ("openssl", "3.5.4-1+deb13u1", "3.5.4-1+deb13u1, 3.5.4-1+deb13u2", 1)],
        )

    def test_a_binary_package_that_did_not_move_is_not_in_the_count_of_its_source(self):
        old = same([("openssl", "3.5.4-1+deb13u1"), ("libssl-doc", "3.5.4-1+deb13u1", "openssl")])
        new = same([("openssl", "3.5.4-1+deb13u2"), ("libssl-doc", "3.5.4-1+deb13u1", "openssl")])
        result, _ = self.assess({PIN: {**PINNED, "trixie-security": old}, NEW_DAY: {**PINNED, "trixie-security": new}})
        self.assertEqual(result["suites"][0]["sources"], [{"source": "openssl", "old": "3.5.4-1+deb13u1", "new": "3.5.4-1+deb13u2", "packages": 1, "arches": ["amd64", "arm64"]}])

    def test_a_binary_package_that_moves_to_another_source_is_in_the_row_of_the_new_source(self):
        old = same([("libfoo1", "1.0-1", "foo")])
        new = same([("libfoo1", "1.1-1", "bar")])
        result, _ = self.assess({PIN: {**PINNED, "trixie-security": old}, NEW_DAY: {**PINNED, "trixie-security": new}})
        self.assertEqual(result["suites"][0]["sources"], [{"source": "bar", "old": "1.0-1", "new": "1.1-1", "packages": 1, "arches": ["amd64", "arm64"]}])

    def test_a_new_version_from_another_source_is_in_the_row_of_that_source_in_each_stanza_order(self):
        # The new index keeps the old version of the old source and adds a version of another source.
        old = same([("libfoo1", "1.0-1", "foo")])
        stanzas = [("libfoo1", "1.0-1", "foo"), ("libfoo1", "2.0-1", "qux")]
        for order in (stanzas, stanzas[::-1]):
            with self.subTest(first=order[0][2]):
                result, _ = self.assess({PIN: {**PINNED, "trixie-security": old}, NEW_DAY: {**PINNED, "trixie-security": same(order)}})
                self.assertEqual(result["suites"][0]["sources"], [{"source": "qux", "old": "1.0-1", "new": "1.0-1, 2.0-1", "packages": 1, "arches": ["amd64", "arm64"]}])

    def test_a_version_that_goes_with_no_new_version_is_in_the_row_of_its_own_source(self):
        stanzas = [("libfoo1", "1.0-1", "foo"), ("libfoo1", "2.0-1", "qux")]
        for order in (stanzas, stanzas[::-1]):
            with self.subTest(first=order[0][2]):
                new = same([("libfoo1", "2.0-1", "qux")])
                result, _ = self.assess({PIN: {**PINNED, "trixie-security": same(order)}, NEW_DAY: {**PINNED, "trixie-security": new}})
                self.assertEqual(result["suites"][0]["sources"], [{"source": "foo", "old": "1.0-1, 2.0-1", "new": "2.0-1", "packages": 1, "arches": ["amd64", "arm64"]}])

    def test_the_count_of_a_row_is_of_the_binary_packages_of_each_of_its_arches(self):
        # The two arches show the same change of the source, with other binary packages.
        old = same([("openssl", "3.5.4-1+deb13u1"), ("libssl3t64", "3.5.4-1+deb13u1", "openssl"), ("libssl-dev", "3.5.4-1+deb13u1", "openssl")])
        new = {
            "amd64": [("openssl", "3.5.4-1+deb13u2"), ("libssl3t64", "3.5.4-1+deb13u2", "openssl"), ("libssl-dev", "3.5.4-1+deb13u1", "openssl")],
            "arm64": [("openssl", "3.5.4-1+deb13u2"), ("libssl3t64", "3.5.4-1+deb13u1", "openssl"), ("libssl-dev", "3.5.4-1+deb13u2", "openssl")],
        }
        result, _ = self.assess({PIN: {**PINNED, "trixie-security": old}, NEW_DAY: {**PINNED, "trixie-security": new}})
        self.assertEqual(result["suites"][0], {"suite": "trixie-security", "count": 1, "sources": [{"source": "openssl", "old": "3.5.4-1+deb13u1", "new": "3.5.4-1+deb13u2", "packages": 3, "arches": ["amd64", "arm64"]}]})

    def test_each_changed_suite_has_its_list_in_the_order_of_the_sources(self):
        new = {"trixie": same(BASE + [("new-in-point-release", "1.0-1")]), "trixie-updates": same([("tzdata", "2026c-0+deb13u1")]), "trixie-security": PINNED["trixie-security"]}
        result, _ = self.assess({PIN: PINNED, NEW_DAY: new})
        self.assertEqual([(suite["suite"], suite["count"]) for suite in result["suites"]], [("trixie", 1), ("trixie-updates", 1)])

    def test_an_index_that_differs_with_no_other_version_is_a_move_with_an_empty_list(self):
        fetch = Fetch(archive({PIN: PINNED, NEW_DAY: PINNED}))
        base = f"{ROOT}/archive/debian/{NEW_DAY}/dists/trixie-updates"
        # An index with other bytes and no package, as the index of the pin: another sum, no other version.
        indexes = {arch: lzma.compress(b"\n\n") for arch in ARCHES}
        fetch.answers[f"{base}/InRelease"] = in_release(indexes)
        for arch, data in indexes.items():
            fetch.answers[f"{base}/main/binary-{arch}/Packages.xz"] = data
        result = snapshot.assess(PIN, NOW, fetch)
        self.assertEqual(result["result"], "move")
        self.assertEqual(result["suites"], [{"suite": "trixie-updates", "count": 0, "sources": []}])

    def test_the_data_holds_each_source_package_of_a_long_list(self):
        many = [(f"package-{number:04d}", "2.0-1") for number in range(130)]
        result, _ = self.assess({PIN: PINNED, NEW_DAY: {**PINNED, "trixie": same(BASE + many)}})
        suite = result["suites"][0]
        self.assertEqual((suite["suite"], suite["count"], len(suite["sources"])), ("trixie", 130, 130))
        self.assertEqual([suite["sources"][0]["source"], suite["sources"][-1]["source"]], ["package-0000", "package-0129"])


class FailedReadTest(SnapshotDayTest):
    def changed(self):
        return archive({PIN: PINNED, NEW_DAY: {**PINNED, "trixie-security": same([("openssl", "3.5.4-1+deb13u2")])}})

    def test_each_read_that_fails_gives_not_checked_with_the_reason(self):
        answers = self.changed()
        # The addresses that a run with no fault reads: the list, six `InRelease` files, four indexes.
        whole = Fetch(answers)
        self.assertEqual(snapshot.assess(PIN, NOW, whole)["result"], "move")
        self.assertEqual(len(whole.calls), 11)
        self.assertEqual(len(set(whole.calls)), 11)
        for url in whole.calls:
            with self.subTest(url=url):
                fetch = Fetch({key: value for key, value in answers.items() if key != url})
                result = snapshot.assess(PIN, NOW, fetch)
                self.assertEqual(result["result"], "not-checked")
                self.assertIn("OSError: HTTP Error 404", result["reason"])
                self.assertEqual(result["suites"], [])

    def test_a_fault_of_another_kind_is_not_checked_too(self):
        def fetch(url):
            raise TimeoutError("the download took more than 300 seconds")

        result = snapshot.assess(PIN, NOW, fetch)
        self.assertEqual((result["result"], result["reason"]), ("not-checked", "TimeoutError: the download took more than 300 seconds"))

    def test_a_long_fault_text_is_cut(self):
        def fetch(url):
            raise OSError("x" * 1000)

        self.assertEqual(len(snapshot.assess(PIN, NOW, fetch)["reason"]), 300)

    def test_an_index_with_another_sum_than_its_in_release_states_is_not_checked(self):
        answers = self.changed()
        url = f"{ROOT}/archive/debian-security/{NEW_DAY}/dists/trixie-security/main/binary-amd64/Packages.xz"
        answers[url] = index([("openssl", "9.9.9-1")])
        result = snapshot.assess(PIN, NOW, Fetch(answers))
        self.assertEqual(result["result"], "not-checked")
        self.assertIn("does not have the sum", result["reason"])

    def test_an_in_release_without_the_sum_of_an_arch_is_not_checked(self):
        answers = self.changed()
        url = f"{ROOT}/archive/debian/{NEW_DAY}/dists/trixie/InRelease"
        answers[url] = re.sub(rb"(?m)^ [0-9a-f]{64} +[0-9]+ main/binary-arm64/Packages\.xz\n", b"", answers[url])
        result = snapshot.assess(PIN, NOW, Fetch(answers))
        self.assertEqual(result["result"], "not-checked")
        self.assertIn("states 0 sha256 sums for main/binary-arm64/Packages.xz", result["reason"])

    def test_an_in_release_with_two_sums_for_one_index_is_not_checked(self):
        answers = self.changed()
        url = f"{ROOT}/archive/debian/{NEW_DAY}/dists/trixie/InRelease"
        answers[url] += f" {'0' * 64}       12 main/binary-amd64/Packages.xz\n".encode()
        result = snapshot.assess(PIN, NOW, Fetch(answers))
        self.assertEqual(result["result"], "not-checked")
        self.assertIn("states 2 sha256 sums", result["reason"])

    def test_an_index_that_is_no_xz_file_or_has_a_broken_stanza_is_not_checked(self):
        broken = "one package, one version and at most one source"
        for data, words in (
            (b"not xz", "is not an xz file"),
            (lzma.compress(b"Package: a\nVersion: 1\nVersion: 2\n"), broken),
            (lzma.compress(b"Version: 1\n"), broken),
            (lzma.compress(b"Package: a\n"), broken),
            (lzma.compress(b"Package: a\nSource: b\nSource: c\nVersion: 1\n"), broken),
        ):
            with self.subTest(words=words):
                answers = self.changed()
                base = f"{ROOT}/archive/debian-security/{NEW_DAY}/dists/trixie-security"
                indexes = {arch: data for arch in ARCHES}
                answers[f"{base}/InRelease"] = in_release(indexes)
                for arch in ARCHES:
                    answers[f"{base}/main/binary-{arch}/Packages.xz"] = data
                result = snapshot.assess(PIN, NOW, Fetch(answers))
                self.assertEqual(result["result"], "not-checked")
                self.assertIn(words, result["reason"])


class MainTest(SnapshotDayTest):
    def run_main(self, dockerfile, answers, extra=()):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            if dockerfile is not None:
                (root / "deploy" / "docker").mkdir(parents=True)
                (root / "deploy" / "docker" / "Dockerfile").write_text(dockerfile, encoding="utf-8")
            output = root / "result.json"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = snapshot.main(["--root", folder, "--json-output", str(output), *extra], fetch=Fetch(answers), now=NOW)
            data = json.loads(output.read_text(encoding="utf-8")) if output.exists() else None
        return code, out.getvalue(), err.getvalue(), data

    def test_a_move_prints_the_report_and_writes_the_same_result_as_json(self):
        new = {**PINNED, "trixie-security": {"amd64": [("openssl", "3.5.4-1+deb13u2")], "arm64": [("openssl", "3.5.4-1+deb13u2"), ("curl", "8.14.1-2+deb13u3"), ("libcurl4t64", "8.14.1-2+deb13u3", "curl")]}}
        code, out, err, data = self.run_main(f"FROM scratch\nARG DEBIAN_SNAPSHOT={PIN}\n", archive({PIN: PINNED, NEW_DAY: new}))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(sorted(data), ["new_day", "pin", "reason", "result", "suites"])
        self.assertEqual((data["result"], data["pin"], data["new_day"]), ("move", PIN, NEW_DAY))
        self.assertEqual([(source["source"], source["packages"], source["arches"]) for source in data["suites"][0]["sources"]], [("curl", 2, ["arm64"]), ("openssl", 1, ["amd64", "arm64"])])
        self.assertEqual(
            out,
            "## Debian snapshot day\n\n"
            "- The pin: `20261209T120000Z` (`ARG DEBIAN_SNAPSHOT` of `deploy/docker/Dockerfile`).\n"
            "- The new day: `20261215T120000Z`.\n"
            "- The result: **move**: a package index differs between the two days.\n\n"
            "### `trixie-security`: 2 source package(s) with other versions\n\n"
            "| Source package | On the pin | On the new day | Binary packages | Arch |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| curl | — | 8.14.1-2+deb13u3 | 2 | arm64 |\n"
            "| openssl | 3.5.4-1+deb13u1 | 3.5.4-1+deb13u2 | 1 | amd64, arm64 |\n",
        )

    def test_the_report_cuts_a_long_list_and_the_data_keeps_each_row(self):
        many = [(f"package-{number:04d}", "2.0-1") for number in range(130)]
        _, out, _, data = self.run_main(f"ARG DEBIAN_SNAPSHOT={PIN}\n", archive({PIN: PINNED, NEW_DAY: {**PINNED, "trixie": same(BASE + many)}}))
        self.assertIn("### `trixie`: 130 source package(s) with other versions, the first 100 of 130 rows below\n", out)
        self.assertEqual(out.count("| package-"), 100)
        self.assertIn("| package-0099 |", out)
        self.assertNotIn("| package-0100 |", out)
        self.assertEqual(len(data["suites"][0]["sources"]), 130)

    def test_the_text_of_the_archive_is_no_markup_in_the_report(self):
        # The script does not verify who signed an index, so a name and a version are the text of a host.
        new = same([("lib_x", "1:2.0~rc1-1|2`3 <b>x</b>", "src*one [a](b)")])
        _, out, _, data = self.run_main(f"ARG DEBIAN_SNAPSHOT={PIN}\n", archive({PIN: PINNED, NEW_DAY: {**PINNED, "trixie-updates": new}}))
        self.assertIn("| src\\*one | — | 1:2.0\\~rc1-1\\|2\\`3 &lt;b&gt;x&lt;/b&gt; | 1 | amd64, arm64 |\n", out)
        self.assertEqual(out.count("|\n"), 3)
        # The data keeps the text as the archive has it.
        self.assertEqual(data["suites"][0]["sources"][0]["new"], "1:2.0~rc1-1|2`3 <b>x</b>")

    def test_the_text_of_a_fault_is_no_markup_in_the_report(self):
        def fetch(url):
            # The form of the fault that urllib gives for a connect timeout: a page reads it as a tag.
            raise OSError("<urlopen error timed out>\nsecond | line")

        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "deploy" / "docker").mkdir(parents=True)
            (Path(folder) / "deploy" / "docker" / "Dockerfile").write_text(f"ARG DEBIAN_SNAPSHOT={PIN}\n", encoding="utf-8")
            output = Path(folder) / "result.json"
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = snapshot.main(["--root", folder, "--json-output", str(output)], fetch=fetch, now=NOW)
            data = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertIn("- The result: **not-checked**: OSError: &lt;urlopen error timed out&gt; second \\| line.\n", out.getvalue())
        self.assertEqual(data["reason"], "OSError: <urlopen error timed out>\nsecond | line")

    def test_no_move_and_a_failed_read_end_with_the_status_0(self):
        for answers, word in ((archive({PIN: PINNED, NEW_DAY: PINNED}), "no-change"), ({}, "not-checked")):
            with self.subTest(word=word):
                code, out, _, data = self.run_main(f"ARG DEBIAN_SNAPSHOT={PIN}\n", answers)
                self.assertEqual((code, data["result"], data["suites"]), (0, word, []))
                self.assertIn(f"- The result: **{word}**: ", out)

    def test_a_dockerfile_that_is_not_there_or_has_no_pin_ends_with_the_status_1(self):
        for dockerfile in (None, "FROM scratch\n", "ARG DEBIAN_SNAPSHOT=tomorrow\n", "ARG DEBIAN_SNAPSHOT=20261232T120000Z\n"):
            with self.subTest(dockerfile=dockerfile):
                code, out, err, data = self.run_main(dockerfile, archive({PIN: PINNED, NEW_DAY: PINNED}))
                self.assertEqual((code, out, data), (1, "", None))
                self.assertIn("debian snapshot day: cannot read the pin: ", err)

    def test_the_default_fetch_is_the_https_fetch_of_the_tool_pin_report(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "deploy" / "docker").mkdir(parents=True)
            (Path(folder) / "deploy" / "docker" / "Dockerfile").write_text(f"ARG DEBIAN_SNAPSHOT={PIN}\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = snapshot.main(["--root", folder], now=NOW)
        # The guard of setUp answers the first read: the result is "not checked", and the address is the list.
        self.assertEqual(code, 0)
        self.assertIn("**not-checked**: AssertionError: a test reached the network", out.getvalue())
        snapshot.report.fetch_https.assert_called_once_with("https://snapshot.debian.org/mr/timestamp/")


class DefaultClockTest(SnapshotDayTest):
    def test_the_default_time_of_the_run_is_in_utc(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "deploy" / "docker").mkdir(parents=True)
            (Path(folder) / "deploy" / "docker" / "Dockerfile").write_text(f"ARG DEBIAN_SNAPSHOT={PIN}\n", encoding="utf-8")
            with mock.patch.object(snapshot.datetime, "datetime", wraps=datetime.datetime) as clock, contextlib.redirect_stdout(io.StringIO()):
                clock.now.return_value = NOW
                code = snapshot.main(["--root", folder], fetch=Fetch(archive({PIN: PINNED, NEW_DAY: PINNED})))
        self.assertEqual(code, 0)
        clock.now.assert_called_once_with(datetime.timezone.utc)


class IndexSizeTest(SnapshotDayTest):
    def with_index(self, data):
        answers = archive({PIN: PINNED, NEW_DAY: {**PINNED, "trixie-security": same([("openssl", "3.5.4-1+deb13u2")])}})
        base = f"{ROOT}/archive/debian-security/{NEW_DAY}/dists/trixie-security"
        answers[f"{base}/InRelease"] = in_release({arch: data for arch in ARCHES})
        for arch in ARCHES:
            answers[f"{base}/main/binary-{arch}/Packages.xz"] = data
        return snapshot.assess(PIN, NOW, Fetch(answers))

    def test_an_index_with_more_text_than_the_limit_is_not_checked(self):
        # Longer than the index of the pin, which the script unpacks too.
        text = b"Package: openssl\nVersion: 3.5.4-1+deb13u2\nDescription: " + b"x" * 400 + b"\n"
        with mock.patch.object(snapshot, "MAX_INDEX_BYTES", len(text)):
            self.assertEqual(self.with_index(lzma.compress(text))["result"], "move")
            result = self.with_index(lzma.compress(text + b"\n"))
        self.assertEqual(result["result"], "not-checked")
        self.assertIn("is not one xz stream of at most", result["reason"])

    def test_a_small_xz_file_of_a_very_large_text_is_not_unpacked_past_the_limit(self):
        # 8 MiB of blanks are some kilobytes of xz.
        bomb = lzma.compress(b" " * (8 * 1024 * 1024))
        self.assertLess(len(bomb), 16 * 1024)
        unpacked = []
        real = lzma.LZMADecompressor

        class Recording:
            def __init__(self):
                self.inner = real()

            def decompress(self, data, max_length=-1):
                out = self.inner.decompress(data, max_length=max_length)
                unpacked.append(len(out))
                self.eof, self.unused_data = self.inner.eof, self.inner.unused_data
                return out

        with mock.patch.object(snapshot, "MAX_INDEX_BYTES", 1024), mock.patch.object(snapshot.lzma, "LZMADecompressor", Recording):
            result = self.with_index(bomb)
        self.assertEqual(result["result"], "not-checked")
        self.assertIn("is not one xz stream of at most 1024 bytes", result["reason"])
        # The index of the pin (some bytes), then the limit and the one byte that shows more text.
        self.assertEqual(unpacked[-2:], [1024, 1])
        self.assertEqual(max(unpacked), 1024)

    def test_an_index_of_two_xz_streams_is_not_checked(self):
        one = lzma.compress(b"Package: openssl\nVersion: 3.5.4-1+deb13u2\n")
        result = self.with_index(one + one)
        self.assertEqual(result["result"], "not-checked")
        self.assertIn("is not one xz stream", result["reason"])


class RealDockerfileTest(unittest.TestCase):
    """The ties between the script and the Dockerfile of the repository."""

    def setUp(self):
        self.text = REAL_DOCKERFILE.read_text(encoding="utf-8")

    def test_the_pin_of_the_repository_is_one_line_with_a_day(self):
        self.assertRegex(snapshot.read_pin(self.text), r"^[0-9]{8}T[0-9]{6}Z$")

    def test_the_archive_of_the_script_is_the_default_of_the_build(self):
        self.assertEqual(re.findall(r"(?m)^ARG DEBIAN_SNAPSHOT_URL=(.*)$", self.text), ["https://snapshot.debian.org/archive"])
        self.assertEqual(snapshot.SNAPSHOT_ROOT + snapshot.ARCHIVE_PATH, "https://snapshot.debian.org/archive")

    def test_the_suites_of_the_script_are_the_suites_of_the_sources(self):
        # The `printf` line of the stage `hermes-cleaned`: one source for each archive, with its suites.
        sources = set(re.findall(r"URIs: %s/([a-z-]+)/%s\\nSuites: ([a-z -]+)\\nComponents: main\\n", self.text))
        self.assertEqual(sources, {("debian", "trixie trixie-updates"), ("debian-security", "trixie-security")})
        self.assertEqual(snapshot.SUITES, (("debian", "trixie"), ("debian", "trixie-updates"), ("debian-security", "trixie-security")))
        self.assertEqual(snapshot.ARCHIVES, ("debian", "debian-security"))


if __name__ == "__main__":
    unittest.main()
