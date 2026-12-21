#!/usr/bin/env python3
"""What `api_deprecation_scan.py` prints after scanning a long repository list.

Up to `FULL_LIST_MOST` sources the report is what it was, byte for byte: the
digests below were taken from what the code printed before the count existed,
for the same fake repositories. Over it, the section of every source that
needs attention is still printed, the clean ones are counted, and
`--all-repositories` prints the old report whole. The `--output` file is
never shortened.

The broker is faked at `read_repo_content`, one snapshot per repository, so
the scan, the grading and the command line all run.
"""

import contextlib
import hashlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import api_deprecation_scan as scan  # noqa: E402

CRONJOB_V1 = b"apiVersion: batch/v1\nkind: CronJob\nmetadata:\n  name: nightly\n"
PDB_V1BETA1 = b"apiVersion: policy/v1beta1\nkind: PodDisruptionBudget\nmetadata:\n  name: web-pdb\n"
HELM_TEMPLATE = b"apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: {{ .Release.Name }}\n"
HELM_VALUES = b"replicas: 2\n"

# What a repository's read can come back as. Only CLEAN is quiet.
CLEAN, HIT, UNREAD, SKIPPED, STOPPED, IN_PARTS, MOVED, EMPTY, NO_DOCUMENT = (
    "clean", "hit", "unread", "skipped", "stopped", "in-parts", "moved", "empty", "no-document",
)
ATTENTION_KINDS = (HIT, UNREAD, SKIPPED, STOPPED, IN_PARTS, MOVED, EMPTY, NO_DOCUMENT)


def names(count):
    return [f"acme-platform/service-{index:04d}" for index in range(count)]


def snapshot_for(index, kind):
    sha = f"{index:07x}"
    source = scan.SOURCE_REPO.format(sha=sha)
    if kind == UNREAD:
        raise RuntimeError("FORGE_NOT_FOUND: the forge answered 404")
    if kind == HIT:
        return scan.Snapshot(source=source, sha=sha, files={"apps/pdb.yaml": PDB_V1BETA1})
    if kind == EMPTY:
        # A repository with no manifest file: nothing was read, so "clean" says nothing.
        return scan.Snapshot(source=source, sha=sha, files={})
    if kind == NO_DOCUMENT:
        # YAML that parses and is no Kubernetes object: a file was read, no document was.
        return scan.Snapshot(source=source, sha=sha, files={"chart/values.yaml": HELM_VALUES})
    if kind == SKIPPED:
        return scan.Snapshot(source=source, sha=sha, files={"apps/job.yaml": CRONJOB_V1, "chart/templates/d.yaml": HELM_TEMPLATE})
    if kind == STOPPED:
        return scan.Snapshot(source=source, sha=sha, files={"apps/job.yaml": CRONJOB_V1}, stopped="file")
    if kind == IN_PARTS:
        return scan.Snapshot(source=source, sha=sha, files={"apps/job.yaml": CRONJOB_V1}, in_parts=True, parts=2, revisions=[sha])
    if kind == MOVED:
        return scan.Snapshot(source=source, sha=sha, files={"apps/job.yaml": CRONJOB_V1}, revisions=[sha, "fffffff"])
    return scan.Snapshot(source=source, sha=sha, files={"apps/job.yaml": CRONJOB_V1})


def run_scan(module, count, kinds=None, flags=(), output=None):
    """Run the command line over `count` fake repositories; returns (stdout, exit code).

    `kinds` maps a repository's index to how its read comes back; the rest are clean.
    """
    kinds = dict(kinds or {})
    repos = names(count)

    def read(repo, max_files, max_bytes):
        index = repos.index(repo)
        return snapshot_for(index, kinds.get(index, CLEAN))

    argv = ["--current-version", "1.24", "--target-version", "1.27", *flags]
    if output:
        argv += ["--output", output]
    out = io.StringIO()
    with (
        mock.patch.object(module.gitops_workspace, "get_managed_repos", lambda: list(repos)),
        mock.patch.object(module, "proxy_endpoint", lambda: "http://broker.invalid"),
        mock.patch.object(module, "read_repo_content", read),
        contextlib.redirect_stdout(out),
    ):
        code = module.main(argv)
    return out.getvalue(), code


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


MIXED = {3: HIT, 5: UNREAD, 17: SKIPPED, 21: STOPPED, 30: IN_PARTS, 44: MOVED}

# (count, kinds) -> (bytes, sha256) of what the code printed before the count existed.
BEFORE = {
    "clean-1": ((1, {}), (1061, "7b443f46d5bb19f8757b252c0f4bd39a5c4b013c6847a7fd8ac68ad628439bb9")),
    "clean-50": ((50, {}), (9342, "5bbd1c05480616074febde411195ac0c8fed904486998eeb2f5b5cec27e3d588")),
    "mixed-50": ((50, MIXED), (9882, "57729acf7c6d3a50116667d5b341438d78592a374074faab9c887bbca29cc3e6")),
    "clean-51": ((51, {}), (9511, "16eb20fe0fa465a6af691823ef58dc6cb35cb1b94a6636fb2c4f8b94fc4979dc")),
    "mixed-2000": ((2000, {**MIXED, 1940: HIT}), (339648, "100e1cb4cf39f51319122edddff39d55ebf2b812008d3bac5eb88c9f6d43baec")),
}


class ShortListIsUnchanged(unittest.TestCase):
    def test_fifty_or_fewer_print_the_report_they_always_did(self):
        for name in ("clean-1", "clean-50", "mixed-50"):
            (count, kinds), (size, sha) = BEFORE[name]
            with self.subTest(name):
                text, _ = run_scan(scan, count, kinds)
                self.assertEqual((len(text.encode("utf-8")), digest(text)), (size, sha))

    def test_the_limit_is_fifty(self):
        self.assertEqual(scan.FULL_LIST_MOST, 50)


class LongListWithTheFlagIsUnchanged(unittest.TestCase):
    def test_all_repositories_prints_the_report_as_before(self):
        for name in ("clean-51", "mixed-2000"):
            (count, kinds), (size, sha) = BEFORE[name]
            with self.subTest(name):
                text, _ = run_scan(scan, count, kinds, flags=("--all-repositories",))
                self.assertEqual((len(text.encode("utf-8")), digest(text)), (size, sha))


class LongListKeepsWhatNeedsAttention(unittest.TestCase):
    def test_every_section_that_needs_attention_is_printed_whole_and_the_clean_are_counted(self):
        rng = random.Random(9930)
        for count in (51, 749, 2000):
            for _ in range(4):
                indexes = list(range(count))
                rng.shuffle(indexes)
                most = count if rng.random() < 0.3 else 15
                kinds = {index: rng.choice(ATTENTION_KINDS) for index in indexes[: rng.randint(0, most)]}
                with self.subTest(count=count, attention=len(kinds)):
                    text, code = run_scan(scan, count, kinds)
                    whole, _ = run_scan(scan, count, kinds, flags=("--all-repositories",))
                    repos = names(count)
                    headed = [line for line in text.splitlines() if line.startswith("## acme-platform/")]
                    self.assertEqual(
                        [line.split(" — ")[0][3:] for line in headed],
                        [repos[index] for index in sorted(kinds)],
                    )
                    # Each attention section is the one the whole report prints, line for line.
                    for index in kinds:
                        section = _section_of(whole, repos[index])
                        self.assertTrue(section.strip())
                        self.assertIn(section, text)
                    needs = "needs" if len(kinds) == 1 else "need"
                    sources = "source" if count - len(kinds) == 1 else "sources"
                    self.assertIn(
                        f"{count:,} sources scanned, {len(kinds):,} {needs} attention; "
                        f"{count - len(kinds):,} {sources} scanned and clean. ",
                        text,
                    )
                    partial = any(kind in (UNREAD,) for kind in kinds.values())
                    self.assertEqual(code, scan.EXIT_PARTIAL if partial else scan.EXIT_OK)

    def test_the_count_line(self):
        text, _ = run_scan(scan, 2000, {index: HIT for index in range(120)})
        self.assertIn(
            "## Sources\n\n"
            "2,000 sources scanned, 120 need attention; 1,880 sources scanned and clean. Clean here "
            "means that at least one Kubernetes document was read, none declares an apiVersion removed after "
            "1.24 up to 1.27, and no file was skipped or left unread. Every source that needs attention "
            "has its section below. The clean ones are counted, not listed: --output writes a file that "
            "names each with the commit it was read at, and --all-repositories prints a section for each.\n\n"
            "## acme-platform/service-0000 — repo manifests as of 0000000\n",
            text,
        )

    def test_a_count_of_one_reads_as_one(self):
        text, _ = run_scan(scan, 51, {3: HIT})
        self.assertIn("51 sources scanned, 1 needs attention; 50 sources scanned and clean. ", text)
        text, _ = run_scan(scan, 51, {index: HIT for index in range(50)})
        self.assertIn("51 sources scanned, 50 need attention; 1 source scanned and clean. ", text)

    def test_a_source_with_no_manifest_file_keeps_its_section(self):
        text, _ = run_scan(scan, 51, {7: EMPTY})
        self.assertIn("51 sources scanned, 1 needs attention; 50 sources scanned and clean. ", text)
        self.assertIn(
            "## acme-platform/service-0007 — repo manifests as of 0000007\n\n"
            "Clean: no manifest declares an apiVersion removed after 1.24 up to 1.27; "
            "0 file(s), 0 document(s) read.\n",
            text,
        )

    def test_a_source_with_no_kubernetes_document_keeps_its_section(self):
        text, _ = run_scan(scan, 51, {index: NO_DOCUMENT for index in range(51)})
        self.assertIn("51 sources scanned, 51 need attention; 0 sources scanned and clean. ", text)
        self.assertIn(
            "## acme-platform/service-0007 — repo manifests as of 0000007\n\n"
            "Clean: no manifest declares an apiVersion removed after 1.24 up to 1.27; "
            "1 file(s), 0 document(s) read.\n",
            text,
        )

    def test_the_paragraph_does_not_say_a_file_was_written(self):
        # The same words with and without --output: they say what the flag does.
        with tempfile.TemporaryDirectory() as tmp:
            texts = [run_scan(scan, 51)[0], run_scan(scan, 51, output=os.path.join(tmp, "scan.json"))[0]]
        for text in texts:
            self.assertIn("--output writes a file that names each with the commit it was read at", text)
            self.assertNotIn("the --output file", text)

    def test_the_output_file_names_every_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "scan.json")
            text, _ = run_scan(scan, 749, {3: HIT}, output=path)
            with open(path, encoding="utf-8") as handle:
                written = json.load(handle)
        self.assertEqual(list(written["sources"]), names(749))
        self.assertEqual(written["sources"]["acme-platform/service-0700"]["sha"], f"{700:07x}")
        self.assertIn("Wrote 749 source(s) to", text)

    def test_the_report_stays_small_when_few_need_attention(self):
        for count in (749, 1000, 2000):
            with self.subTest(count=count):
                self.assertLess(len(run_scan(scan, count)[0].encode("utf-8")), 1600)
                self.assertLess(len(run_scan(scan, count, {3: HIT, 5: UNREAD})[0].encode("utf-8")), 2400)

    def test_a_quiet_section_is_only_the_plain_clean_one(self):
        for kind in (CLEAN, *ATTENTION_KINDS):
            with self.subTest(kind):
                text, _ = run_scan(scan, 51, {7: kind})
                self.assertEqual("## acme-platform/service-0007" in text, kind != CLEAN)


def _section_of(report, name):
    """One source's section of a whole report: its heading up to the next heading or the footer."""
    start = report.index(f"## {name} — ")
    ends = [report.find(mark, start + 1) for mark in ("\n## ", "\n---\n")]
    return report[start : min(end for end in ends if end >= 0) + 1]


if __name__ == "__main__":
    unittest.main()
