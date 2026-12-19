"""Unit tests for audit_report's findings records (#9572): `record`,
`assemble`, `fill` and `finish --assembled`.

Run:
  python3 -m unittest discover -s agents/platform/skills/fleet-audit/scripts \
      -p 'test_findings_records.py' -v
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import audit_report  # noqa: E402

AUDIT = "compliance-audit"

# The worker image's settle command isn't on a test machine: the tests seal
# through a stand-in. `cat` leaves every text as it is, as the scrub leaves a
# clean record; the settle tests below put other stand-ins, and the real
# command where Go can build it, in its place.
_SETTLE_COMMAND = audit_report.SETTLE_COMMAND


def setUpModule():
    audit_report.SETTLE_COMMAND = shutil.which("cat")


def tearDownModule():
    audit_report.SETTLE_COMMAND = _SETTLE_COMMAND


def scope(name, checks=None):
    checks = list(audit_report.audit_checks(AUDIT)) if checks is None else checks
    return {
        "name": name,
        "location": "us-east1",
        "project": "acme-prod",
        "checks_run": [{"check": c, "command": f"kubectl --context {name} get {c} --all-namespaces -o json"} for c in checks],
    }


def finding(cluster, ns="payments", recommendation=True):
    out = {
        "check": "netpol-missing",
        "severity": "critical",
        "title": "Namespace has no NetworkPolicy",
        "cluster": cluster,
        "namespace": ns,
        "object": f"Namespace/{ns}",
        "evidence": {"command": f"kubectl --context {cluster} get networkpolicy -n {ns}", "excerpt": "No resources found."},
        "impact": "All pod-to-pod traffic in the namespace is unrestricted.",
    }
    if recommendation:
        out["recommendation"] = {
            "action": "Apply a default-deny NetworkPolicy.",
            "rationale": "Default-deny at the namespace is the smallest change that closes the exposure.",
            "risk": "Unlabelled callers break on apply; list them first.",
        }
        out["remediation"] = {"kind": "manual", "note": "Apply a default-deny NetworkPolicy."}
    return out


class RecordsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))

    def run_cmd(self, argv, stdin=None):
        """`audit_report.main(argv)` with `stdin` as JSON on stdin; (rc, stdout, stderr)."""
        data = b"" if stdin is None else (stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode())
        fake_in = io.TextIOWrapper(io.BytesIO(data))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", fake_in), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = audit_report.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def record(self, path, flag, item):
        return self.run_cmd(["record", "--audit", AUDIT, "--file", str(path), f"--{flag}"], item)

    def child_result(self, name, findings=(), extra_scope=None):
        """A child's saved result: some prose, then its sealed record line."""
        path = self.dir / f"rec-{name.replace('/', '_')}.json"
        self.assertEqual(self.record(path, "scope", scope(name))[0], 0)
        if extra_scope is not None:
            self.assertEqual(self.record(path, "scope", extra_scope)[0], 0)
        for f in findings:
            rc, _, err = self.record(path, "finding", f)
            self.assertEqual(rc, 0, err)
        rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(path), "--seal"])
        self.assertEqual(rc, 0, err)
        saved = self.dir / f"result-{name.replace('/', '_')}.txt"
        saved.write_text(f"Reviewed {name}.\n{out}", encoding="utf-8")
        return saved

    # record

    def test_a_record_is_built_one_item_per_call_and_sealed(self):
        saved = self.child_result("prod-a", [finding("prod-a")])
        record, reason = audit_report.parse_record(saved.read_text(), AUDIT)
        self.assertEqual(reason, "")
        self.assertEqual([c["name"] for c in record["clusters"]], ["prod-a"])
        self.assertEqual(len(record["findings"]), 1)

    def test_an_item_over_the_cap_is_refused_with_how_to_split_it(self):
        path = self.dir / "rec.json"
        self.assertEqual(self.record(path, "scope", scope("prod-a"))[0], 0)
        big = finding("prod-a")
        big["evidence"]["excerpt"] = "x" * audit_report.RECORD_ITEM_MAX_BYTES
        rc, _, err = self.record(path, "finding", big)
        self.assertEqual(rc, 2)
        self.assertIn(f"at most {audit_report.RECORD_ITEM_MAX_BYTES} bytes", err)
        self.assertIn("Split it", err)
        # The refused item left the record as it was.
        self.assertEqual(audit_report.load_record_file(str(path), AUDIT)["findings"], [])

    def test_a_finding_before_its_scope_entry_is_refused(self):
        rc, _, err = self.record(self.dir / "rec.json", "finding", finding("prod-a"))
        self.assertEqual(rc, 2)
        self.assertIn("scope entry first", err)

    def test_an_invalid_finding_is_refused_at_record_time(self):
        path = self.dir / "rec.json"
        self.record(path, "scope", scope("prod-a"))
        bad = finding("prod-a")
        bad["check"] = "not-a-check"
        rc, _, err = self.record(path, "finding", bad)
        self.assertEqual(rc, 2)
        self.assertIn("findings[0].check", err)

    def test_a_second_scope_entry_for_a_cluster_adds_its_checks(self):
        checks = list(audit_report.audit_checks(AUDIT))
        path = self.dir / "rec.json"
        self.assertEqual(self.record(path, "scope", scope("prod-a", checks[:1]))[0], 0)
        self.assertEqual(self.record(path, "scope", scope("prod-a", checks[1:]))[0], 0)
        record = audit_report.load_record_file(str(path), AUDIT)
        self.assertEqual(len(record["clusters"]), 1)
        self.assertEqual([e["check"] for e in record["clusters"][0]["checks_run"]], checks)

    def test_a_record_over_the_sealed_cap_is_refused_whole(self):
        record = audit_report.empty_record(AUDIT)
        record["clusters"].append({"name": "x" * audit_report.RECORD_MAX_BYTES})
        with self.assertRaisesRegex(audit_report.ValidationError, "over the .*-byte cap"):
            audit_report.seal_record(record)

    # parse

    def test_a_record_changed_on_the_way_fails_its_digest(self):
        saved = self.child_result("prod-a", [finding("prod-a")])
        text = saved.read_text().replace("payments", "paymentz")
        record, reason = audit_report.parse_record(text, AUDIT)
        self.assertIsNone(record)
        self.assertIn("digest", reason)

    def test_a_record_cut_short_is_refused(self):
        saved = self.child_result("prod-a", [finding("prod-a")])
        record, reason = audit_report.parse_record(saved.read_text()[:-40], AUDIT)
        self.assertIsNone(record)
        self.assertIn("not JSON", reason)

    def test_another_audits_record_is_refused(self):
        saved = self.child_result("prod-a")
        record, reason = audit_report.parse_record(saved.read_text(), "obtainability-audit")
        self.assertIsNone(record)
        self.assertIn("not 'obtainability-audit'", reason)

    # assemble

    def assemble(self, files, expect=(), own=None):
        out = self.dir / "findings.json"
        argv = ["assemble", "--audit", AUDIT, "--out", str(out)]
        for f in files:
            argv += ["--record-file", str(f)]
        for name in expect:
            argv += ["--expect-cluster", name]
        if own is not None:
            argv += ["--own-records", str(own)]
        rc, _, err = self.run_cmd(argv)
        return rc, out, err

    def test_assemble_merges_the_childrens_records_into_a_valid_document(self):
        a = self.child_result("prod-a", [finding("prod-a")])
        b = self.child_result("prod-b")
        rc, out, err = self.assemble([a, b], expect=["prod-a", "prod-b"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["prod-a", "prod-b"])
        self.assertEqual(len(document["findings"]), 1)
        # Filled by the child: nothing left to fill, and finish's own check passes.
        self.assertIn("Nothing to fill", err)
        audit_report.validate_findings(document, AUDIT)
        audit_report.check_assembled(str(out))

    def test_a_refused_record_leaves_its_cluster_skipped_with_the_reason_logged(self):
        a = self.child_result("prod-a")
        b = self.child_result("prod-b")
        b.write_text(b.read_text().replace("prod-b", "prod-c"), encoding="utf-8")
        rc, out, err = self.assemble([a, b], expect=["prod-a", "prod-b"])
        self.assertEqual(rc, 0, err)
        self.assertIn("digest", err)
        document = json.loads(out.read_text())
        self.assertEqual(document["scope"]["skipped"], [{"cluster": "prod-b", "reason": audit_report.RECORD_MISSING_REASON}])

    def test_a_record_naming_a_cluster_not_delegated_is_refused(self):
        a = self.child_result("prod-a")
        z = self.child_result("prod-z")
        rc, out, err = self.assemble([a, z], expect=["prod-a"])
        self.assertEqual(rc, 0, err)
        self.assertIn("was not delegated", err)
        self.assertEqual([c["name"] for c in json.loads(out.read_text())["scope"]["clusters"]], ["prod-a"])

    def test_a_cluster_two_records_name_is_taken_from_neither(self):
        a = self.child_result("prod-a", [finding("prod-a")])
        b = self.child_result("prod-b")
        # A second child claims prod-a too (a sibling's cluster).
        rogue = self.dir / "rogue.txt"
        rogue.write_text(a.read_text(), encoding="utf-8")
        rc, out, err = self.assemble([a, b, rogue], expect=["prod-a", "prod-b"])
        self.assertEqual(rc, 0, err)
        self.assertIn("more than one child's record named 'prod-a'", err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["prod-b"])
        self.assertEqual(document["findings"], [])
        self.assertEqual([e["cluster"] for e in document["scope"]["skipped"]], ["prod-a"])

    def test_a_record_covering_two_clusters_is_refused(self):
        path = self.dir / "two.json"
        self.record(path, "scope", scope("prod-a"))
        self.record(path, "skipped", {"cluster": "prod-b", "reason": "control plane unreachable"})
        rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(path), "--seal"])
        self.assertEqual(rc, 2)
        self.assertIn("this one names 2", err)
        # Sealed by hand anyway, assemble refuses it too.
        saved = self.dir / "two.txt"
        saved.write_text(audit_report.seal_record(audit_report.load_record_file(str(path), AUDIT)), encoding="utf-8")
        a2 = self.child_result("prod-c")
        rc, out, err = self.assemble([saved, a2], expect=["prod-a", "prod-b", "prod-c"])
        self.assertEqual(rc, 0, err)
        self.assertIn("names 2 clusters", err)

    def test_a_skipped_only_record_carrying_a_resolved_entry_is_refused(self):
        path = self.dir / "skip.json"
        self.record(path, "skipped", {"cluster": "prod-b", "reason": "control plane unreachable"})
        # validate_record lets a cluster-less record carry resolved entries
        # (the parent's own record does); a child's is refused at assemble.
        self.record(path, "resolved", {"check": "netpol-missing", "cluster": "prod-a", "namespace": "payments",
                                       "object": "Namespace/payments", "reason": "Re-ran the check; the object is gone."})
        saved = self.dir / "skip.txt"
        saved.write_text(audit_report.seal_record(audit_report.load_record_file(str(path), AUDIT)), encoding="utf-8")
        a = self.child_result("prod-a")
        rc, out, err = self.assemble([a, saved], expect=["prod-a", "prod-b"])
        self.assertEqual(rc, 0, err)
        self.assertIn("skips its cluster but carries", err)
        self.assertEqual(json.loads(out.read_text())["resolved_because"], [])

    def test_record_file_without_expect_cluster_is_refused(self):
        a = self.child_result("prod-a")
        rc, _, err = self.assemble([a])
        self.assertEqual(rc, 2)
        self.assertIn("--expect-cluster: required", err)

    def test_no_usable_record_at_all_writes_nothing(self):
        bad = self.dir / "bad.txt"
        bad.write_text("I could not finish.", encoding="utf-8")
        rc, out, err = self.assemble([bad], expect=["prod-a"])
        self.assertEqual(rc, 2)
        self.assertIn("scope.clusters", err)
        self.assertFalse(out.exists())

    def test_the_parents_own_record_adds_skipped_and_searched(self):
        own = self.dir / "own.json"
        self.assertEqual(self.record(own, "skipped", {"cluster": "dr-west", "reason": "control plane unreachable"})[0], 0)
        a = self.child_result("prod-a")
        rc, out, err = self.assemble([a], expect=["prod-a"], own=own)
        self.assertEqual(rc, 0, err)
        self.assertIn({"cluster": "dr-west", "reason": "control plane unreachable"}, json.loads(out.read_text())["scope"]["skipped"])

    # fill

    def test_fill_writes_one_recommendation_per_call_and_keeps_the_digest(self):
        a = self.child_result("prod-a", [finding("prod-a", "payments", recommendation=False), finding("prod-a", "web", recommendation=False)])
        rc, out, err = self.assemble([a], expect=["prod-a"])
        self.assertEqual(rc, 0, err)
        ids = [audit_report._shorten_id(audit_report.derive_finding_id(f)) for f in json.loads(out.read_text())["findings"]]
        self.assertIn(ids[0], err)
        # Unfilled, finish's validation refuses it.
        with self.assertRaises(audit_report.ValidationError):
            audit_report.validate_findings(json.loads(out.read_text()), AUDIT)
        for fid in ids:
            rc, _, err = self.run_cmd(
                ["fill", "--audit", AUDIT, "--findings-file", str(out), "--finding", fid,
                 "--action", "Apply a default-deny policy.", "--rationale", "Smallest change that closes it.",
                 "--risk", "Callers without labels break."]
            )
            self.assertEqual(rc, 0, err)
        self.assertIn("Every finding is filled", err)
        audit_report.validate_findings(json.loads(out.read_text()), AUDIT)
        audit_report.check_assembled(str(out))

    def test_fill_refuses_a_document_edited_by_hand(self):
        a = self.child_result("prod-a", [finding("prod-a", recommendation=False)])
        _, out, _ = self.assemble([a], expect=["prod-a"])
        out.write_text(out.read_text().replace("unrestricted", "open"), encoding="utf-8")
        rc, _, err = self.run_cmd(
            ["fill", "--audit", AUDIT, "--findings-file", str(out), "--finding", "x",
             "--action", "a", "--rationale", "b", "--risk", "c"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("changed after `assemble` or `fill` wrote it", err)

    def test_fill_refuses_an_unknown_finding_and_lists_what_is_left(self):
        a = self.child_result("prod-a", [finding("prod-a", recommendation=False)])
        _, out, _ = self.assemble([a], expect=["prod-a"])
        rc, _, err = self.run_cmd(
            ["fill", "--audit", AUDIT, "--findings-file", str(out), "--finding", "nope",
             "--action", "a", "--rationale", "b", "--risk", "c"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("Still to fill: netpol-missing", err)

    def test_fill_refuses_a_field_over_the_text_cap(self):
        a = self.child_result("prod-a", [finding("prod-a", recommendation=False)])
        _, out, err = self.assemble([a], expect=["prod-a"])
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        rc, _, err = self.run_cmd(
            ["fill", "--audit", AUDIT, "--findings-file", str(out), "--finding", fid,
             "--action", "a" * (audit_report.MAX_TEXT_CHARS + 1), "--rationale", "b", "--risk", "c"]
        )
        self.assertEqual(rc, 2)
        self.assertIn(f"at most {audit_report.MAX_TEXT_CHARS} characters", err)

    # finish --assembled

    def test_check_assembled_refuses_a_hand_written_document(self):
        doc = self.dir / "findings.json"
        doc.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(audit_report.ValidationError, "was not written by `assemble`"):
            audit_report.check_assembled(str(doc))

    def test_finish_assembled_checks_before_it_reads_the_document(self):
        doc = self.dir / "findings.json"
        doc.write_text("{}", encoding="utf-8")
        args = argparse.Namespace(findings_file=str(doc), assembled=True, dry_run=True, store_only=False, scheduled=False, no_promote=False)
        with mock.patch.object(audit_report, "run_started_iso", return_value=None), \
                mock.patch.object(audit_report, "load_findings", side_effect=AssertionError("read before the check")):
            with self.assertRaisesRegex(audit_report.ValidationError, "--assembled"):
                audit_report._finish(args, AUDIT)

    def test_finish_without_assembled_skips_the_check(self):
        doc = self.dir / "findings.json"
        doc.write_text("{}", encoding="utf-8")
        args = argparse.Namespace(findings_file=str(doc), assembled=False, dry_run=True, store_only=False, scheduled=False, no_promote=False)
        sentinel = RuntimeError("reached load_findings")
        with mock.patch.object(audit_report, "run_started_iso", return_value=None), \
                mock.patch.object(audit_report, "load_findings", side_effect=sentinel):
            with self.assertRaises(RuntimeError) as caught:
                audit_report._finish(args, AUDIT)
        self.assertIs(caught.exception, sentinel)

    # review gaps

    def test_a_result_with_two_record_lines_is_refused(self):
        saved = self.child_result("prod-a")
        line = [l for l in saved.read_text().splitlines() if l.startswith(audit_report.RECORD_PREFIX)][0]
        record, reason = audit_report.parse_record(saved.read_text() + line + "\n", AUDIT)
        self.assertIsNone(record)
        self.assertIn("2 findings records", reason)

    def test_a_record_line_over_the_cap_is_refused_on_parse(self):
        text = audit_report.RECORD_PREFIX + "x" * (audit_report.RECORD_MAX_BYTES + 1)
        record, reason = audit_report.parse_record(text, AUDIT)
        self.assertIsNone(record)
        self.assertIn("size cap", reason)

    def test_a_record_naming_no_cluster_is_refused(self):
        body = audit_report.empty_record(AUDIT)
        text = audit_report.RECORD_PREFIX + audit_report._record_canonical({**body, "digest": audit_report._record_digest(body)})
        bad = self.dir / "empty.txt"
        bad.write_text(text, encoding="utf-8")
        a = self.child_result("prod-a")
        rc, _, err = self.assemble([a, bad], expect=["prod-a"])
        self.assertEqual(rc, 0, err)
        self.assertIn("names 0 clusters", err)

    def test_a_long_refusal_reason_is_cut(self):
        bad = self.dir / "bad.txt"
        bad.write_text("x", encoding="utf-8")
        with mock.patch.object(audit_report, "parse_record", return_value=(None, "r" * 1000)):
            _, refused = audit_report.assemble_document([(str(bad), "x")], None, AUDIT, ["prod-a"])
        self.assertEqual(len(refused[0]), len(str(bad)) + 2 + audit_report.RECORD_REASON_CHARS)

    def test_a_skipped_cluster_recorded_twice_is_refused_at_record_time(self):
        path = self.dir / "rec.json"
        item = {"cluster": "prod-a", "reason": "control plane unreachable"}
        self.assertEqual(self.record(path, "skipped", item)[0], 0)
        rc, _, err = self.record(path, "skipped", item)
        self.assertEqual(rc, 2)
        self.assertIn("listed once", err)

    def test_a_scope_entry_whose_fields_differ_is_refused(self):
        path = self.dir / "rec.json"
        self.record(path, "scope", scope("prod-a"))
        other = scope("prod-a")
        other["location"] = "europe-west1"
        rc, _, err = self.record(path, "scope", other)
        self.assertEqual(rc, 2)
        self.assertIn("differs from the one already recorded", err)

    def test_searched_takes_a_string_once(self):
        path = self.dir / "own.json"
        self.assertEqual(self.record(path, "searched", "acme/fleet@" + "a" * 40)[0], 0)
        self.assertEqual(self.record(path, "searched", "acme/fleet@" + "a" * 40)[0], 0)
        self.assertEqual(audit_report.load_record_file(str(path), AUDIT)["declared_intent_searched"], ["acme/fleet@" + "a" * 40])
        rc, _, err = self.record(path, "searched", {"repo": "x"})
        self.assertEqual(rc, 2)
        self.assertIn("JSON string", err)

    def test_the_parents_own_skipped_wins_over_a_missing_child_and_loses_to_a_child_record(self):
        own = self.dir / "own.json"
        self.record(own, "skipped", {"cluster": "prod-b", "reason": "the parent could not delegate it"})
        self.record(own, "skipped", {"cluster": "prod-a", "reason": "stale guess"})
        a = self.child_result("prod-a")
        rc, out, err = self.assemble([a], expect=["prod-a", "prod-b"], own=own)
        self.assertEqual(rc, 0, err)
        self.assertIn("skipped 'prod-a' dropped", err)
        self.assertEqual(json.loads(out.read_text())["scope"]["skipped"], [{"cluster": "prod-b", "reason": "the parent could not delegate it"}])

    def test_the_parents_resolved_entry_for_a_refused_cluster_is_dropped_not_fatal(self):
        own = self.dir / "own.json"
        resolved = {"check": "netpol-missing", "cluster": "prod-b", "namespace": "payments", "object": "Namespace/payments",
                    "reason": "Re-ran the check on this cluster; the object is gone from the listing."}
        kept = dict(resolved, cluster="prod-a")
        self.assertEqual(self.record(own, "resolved", resolved)[0], 0)
        self.assertEqual(self.record(own, "resolved", kept)[0], 0)
        a = self.child_result("prod-a")
        rc, out, err = self.assemble([a], expect=["prod-a", "prod-b"], own=own)
        self.assertEqual(rc, 0, err)
        self.assertIn("resolved_because entry for 'prod-b' dropped", err)
        self.assertEqual(json.loads(out.read_text())["resolved_because"], [kept])

    def test_own_records_with_a_scope_entry_are_refused(self):
        own = self.dir / "own.json"
        self.record(own, "scope", scope("prod-a"))
        a = self.child_result("prod-a")
        rc, _, err = self.assemble([a], expect=["prod-a"], own=own)
        self.assertEqual(rc, 2)
        self.assertIn("must carry no scope entry", err)

    def test_a_second_assemble_refuses_to_erase_fills_without_overwrite(self):
        a = self.child_result("prod-a", [finding("prod-a", recommendation=False)])
        _, out, _ = self.assemble([a], expect=["prod-a"])
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        self.assertEqual(self.fill(out, fid)[0], 0)
        with self.assertRaises(SystemExit) as refused:
            self.assemble([a], expect=["prod-a"])
        self.assertIn("--overwrite", str(refused.exception))
        self.assertIn("Apply a default-deny policy.", out.read_text())
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out), "--record-file", str(a), "--expect-cluster", "prod-a", "--overwrite"])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Apply a default-deny policy.", out.read_text())

    def test_fill_refuses_an_empty_field(self):
        a = self.child_result("prod-a", [finding("prod-a", recommendation=False)])
        _, out, _ = self.assemble([a], expect=["prod-a"])
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        rc, _, err = self.fill(out, fid, action=" ")
        self.assertEqual(rc, 2)
        self.assertIn("--action: required", err)

    def test_fill_writes_the_remediation_and_caps_its_note(self):
        a = self.child_result("prod-a", [finding("prod-a", recommendation=False)])
        _, out, _ = self.assemble([a], expect=["prod-a"])
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        rc, _, err = self.fill(out, fid, extra=["--remediation-note", "n" * (audit_report.MAX_NOTE_CHARS + 1)])
        self.assertEqual(rc, 2)
        self.assertIn(f"at most {audit_report.MAX_NOTE_CHARS} characters", err)
        rc, _, err = self.fill(out, fid, extra=["--remediation-kind", "gcloud", "--remediation-note", "Turn it on."])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out.read_text())["findings"][0]["remediation"], {"kind": "gcloud", "note": "Turn it on."})

    def fill(self, out, fid, action="Apply a default-deny policy.", extra=()):
        return self.run_cmd(
            ["fill", "--audit", AUDIT, "--findings-file", str(out), "--finding", fid, "--action", action,
             "--rationale", "Smallest change that closes it.", "--risk", "Callers without labels break.", *extra]
        )

    # assemble --manifest-file

    def manifest_file(self):
        name = "acme/us-east1/prod-us-east"
        manifest = {
            "version": 1,
            "audit": AUDIT,
            "clusters": [
                {
                    "name": name,
                    "outcome": "collected",
                    "commands": [
                        {"check": c, "command": f"KUBECONFIG=/opt/data/.kubeconfigs/kc.yaml kubectl get {c} -A -o json", "rc": 0}
                        for c in audit_report.audit_checks(AUDIT)
                    ],
                    "candidates": [
                        {"check": "netpol-missing", "cluster": name, "namespace": "payments", "object": "Namespace/payments",
                         "severity": "critical", "excerpt": "zero NetworkPolicies in payments",
                         "impact": "All pod-to-pod traffic in payments is unrestricted."}
                    ],
                },
                {"name": "acme/us-west1/dr-west", "outcome": "gate-failed", "error": "API server unreachable"},
            ],
        }
        path = self.dir / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path, name

    def test_assemble_from_a_manifest_drafts_and_merges_the_parents_own_parts(self):
        path, name = self.manifest_file()
        own = self.dir / "own.json"
        repo = "acme/fleet@" + "b" * 40
        self.record(own, "searched", repo)
        self.record(own, "skipped", {"cluster": "acme/us-west1/dr-west", "reason": "duplicate of the manifest's"})
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--manifest-file", str(path), "--own-records", str(own), "--out", str(out)])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual(document, {**audit_report.draft_findings(json.loads(path.read_text()), AUDIT),
                                    "declared": [], "resolved_because": [], "declared_intent_searched": [repo]})
        self.assertIn("skipped 'acme/us-west1/dr-west' dropped", err)
        audit_report.check_assembled(str(out))

    def test_expect_cluster_is_refused_with_a_manifest(self):
        path, name = self.manifest_file()
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--manifest-file", str(path), "--expect-cluster", name,
                                   "--out", str(self.dir / "f.json")])
        self.assertEqual(rc, 2)
        self.assertIn("only with --record-file", err)



class SealSettleTest(unittest.TestCase):
    """The seal covers the text the answer scrub leaves unchanged (#9847)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.addCleanup(setattr, audit_report, "SETTLE_COMMAND", audit_report.SETTLE_COMMAND)

    def stand_in(self, body):
        path = self.dir / "settle"
        path.write_text("#!" + sys.executable + "\nimport sys\n" + body, encoding="utf-8")
        path.chmod(0o755)
        audit_report.SETTLE_COMMAND = str(path)

    def record(self):
        rec = audit_report.empty_record(AUDIT)
        rec["clusters"] = [scope("acme/us-central1/c0")]
        return rec

    def parsed(self, line):
        body, why = audit_report.parse_record("the child said:\n" + line, AUDIT)
        self.assertIsNotNone(body, why)
        return body

    def test_a_record_the_scrub_leaves_alone_seals_as_it_is(self):
        rec = self.record()
        line = audit_report.seal_record(rec)
        self.assertEqual(json.loads(line[len(audit_report.RECORD_PREFIX):])["clusters"], rec["clusters"])
        self.parsed(line)

    def test_the_seal_covers_the_settled_text(self):
        # A stand-in that changes the text once and then leaves it alone, as
        # the scrub settles: the seal covers its output.
        self.stand_in('sys.stdout.write(sys.stdin.read().replace("acme-prod", "acme-test"))\n')
        body = self.parsed(audit_report.seal_record(self.record()))
        self.assertEqual(body["clusters"][0]["project"], "acme-test")

    def test_a_record_that_does_not_settle_seals_its_cluster_as_skipped(self):
        for name, body in {
            # Each leaves the sealed line itself alone, so only the check it
            # names can refuse the record.
            "the command says it did not settle": "sys.stdout.write(sys.stdin.read())\nsys.exit(3)\n",
            "the settled text is not JSON": (
                "text = sys.stdin.read()\n"
                f"sys.stdout.write(text if text.startswith({audit_report.RECORD_PREFIX!r}) else 'not json')\n"
            ),
            "the settled text is not a findings record": (
                "text = sys.stdin.read()\n"
                f"sys.stdout.write(text if text.startswith({audit_report.RECORD_PREFIX!r}) else "
                "'{\"kind\":\"other\"}')\n"
            ),
        }.items():
            with self.subTest(name):
                self.stand_in(body)
                rec = self.parsed(audit_report.seal_record(self.record()))
                self.assertEqual(rec["clusters"], [])
                self.assertEqual(
                    rec["skipped"], [{"cluster": "acme/us-central1/c0", "reason": audit_report.SEAL_UNSETTLED_REASON}]
                )

    def test_with_no_settle_command_the_cluster_is_sealed_as_skipped(self):
        # It ships in the same image as this script, so this shouldn't happen;
        # if it does, the seal fails closed and says so.
        audit_report.SETTLE_COMMAND = str(self.dir / "absent")
        rec = self.parsed(audit_report.seal_record(self.record()))
        self.assertEqual(rec["clusters"], [])
        self.assertEqual(rec["skipped"][0]["reason"], audit_report.SEAL_UNSETTLED_REASON)

    def test_a_sealed_line_that_a_second_pass_would_change_is_not_sealed(self):
        # The first call settles the record; the check over the whole sealed
        # line then sees a change, so the line is not used.
        self.stand_in(
            "import os\n"
            "text = sys.stdin.read()\n"
            f"marker = {str(self.dir / 'seen')!r}\n"
            "if os.path.exists(marker):\n"
            "    text = text.replace('kind', 'kinds')\n"
            "open(marker, 'w').close()\n"
            "sys.stdout.write(text)\n"
        )
        rec = self.parsed(audit_report.seal_record(self.record()))
        self.assertEqual(rec["clusters"], [])

    def test_a_record_over_the_cap_is_refused_before_it_is_settled(self):
        # The child is told to shorten it and seal again, not sealed as skipped.
        self.stand_in("sys.stdin.read()\nsys.exit(2)\n")
        rec = self.record()
        rec["clusters"][0]["checks_run"] += [{"check": "c", "command": "x" * 200}] * 200
        with self.assertRaises(audit_report.ValidationError) as caught:
            audit_report.seal_record(rec)
        self.assertIn("Shorten excerpts", str(caught.exception))

    def test_a_settled_record_the_parent_would_refuse_is_sealed_as_skipped(self):
        # The scrub masks a cluster name: the settled record names another
        # cluster than the one delegated, so it is not sealed.
        self.stand_in('sys.stdout.write(sys.stdin.read().replace("acme/us-central1/c0", "acme/us-central1/[redacted]"))\n')
        rec = self.parsed(audit_report.seal_record(self.record()))
        self.assertEqual(rec["clusters"], [])

    def test_output_that_is_not_utf8_or_a_command_that_hangs_seals_as_skipped(self):
        self.stand_in('sys.stdin.read()\nsys.stdout.buffer.write(b"\\xff")\n')
        self.assertEqual(self.parsed(audit_report.seal_record(self.record()))["clusters"], [])
        self.stand_in("import time\nsys.stdin.read()\ntime.sleep(5)\n")
        with mock.patch.object(audit_report, "SETTLE_TIMEOUT_SECONDS", 0.5):
            self.assertEqual(self.parsed(audit_report.seal_record(self.record()))["clusters"], [])

    def test_a_record_sealed_as_skipped_says_which_check_failed_without_content(self):
        self.stand_in("sys.stdin.read()\nsys.exit(3)\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            audit_report.seal_record(self.record())
        self.assertIn("did not settle", err.getvalue())
        self.assertNotIn("acme", err.getvalue())

    def test_the_worker_image_puts_the_settle_command_where_the_seal_runs_it(self):
        dockerfile = (Path(__file__).resolve().parents[5] / "a2a" / "Dockerfile.worker").read_text(encoding="utf-8")
        self.assertIn(f"COPY --from=build /out/answerscrub-settle {_SETTLE_COMMAND}\n", dockerfile)
        self.assertIn("-o /out/answerscrub-settle ./cmd/answerscrub-settle", dockerfile)

    def test_the_skipped_reason_names_no_content(self):
        self.assertNotIn("{", audit_report.SEAL_UNSETTLED_REASON)
        self.assertLessEqual(len(audit_report.SEAL_UNSETTLED_REASON), audit_report.RECORD_REASON_CHARS)


@unittest.skipUnless(shutil.which("go"), "Go builds the real settle command")
class SealWithTheSettleCommandTest(unittest.TestCase):
    """The real command: a value the scrub masks, in a field other than an
    excerpt, seals to a line the scrub then leaves unchanged."""

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        repo = Path(__file__).resolve().parents[5]
        cls.command = cls.dir / "answerscrub-settle"
        built = subprocess.run(
            ["go", "build", "-o", str(cls.command), "./cmd/answerscrub-settle"],
            cwd=repo / "a2a", capture_output=True, text=True, check=False, env={**os.environ, "CGO_ENABLED": "0"},
        )
        if built.returncode != 0:
            if os.environ.get("CI"):
                raise RuntimeError("the settle command did not build in CI: " + built.stderr[-300:])
            raise unittest.SkipTest("the settle command did not build: " + built.stderr[-300:])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        self.addCleanup(setattr, audit_report, "SETTLE_COMMAND", audit_report.SETTLE_COMMAND)
        audit_report.SETTLE_COMMAND = str(self.command)

    def test_a_record_with_a_masked_value_outside_its_excerpts_seals_stable(self):
        rec = audit_report.empty_record(AUDIT)
        entry = scope("acme/us-central1/c0")
        entry["checks_run"][0]["command"] += " --token=Zq81mXv0Lw2Rt7Yp"
        rec["clusters"] = [entry]
        line = audit_report.seal_record(rec)
        self.assertNotIn("Zq81mXv0Lw2Rt7Yp", line)
        again = subprocess.run([str(self.command)], input=line.encode(), capture_output=True, check=True).stdout.decode()
        self.assertEqual(again, line, "the scrub changes the sealed line")
        body, why = audit_report.parse_record("the child said:\n" + line, AUDIT)
        self.assertIsNotNone(body, why)
        self.assertEqual([c["name"] for c in body["clusters"]], ["acme/us-central1/c0"])


if __name__ == "__main__":
    unittest.main()
