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
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import audit_report  # noqa: E402

AUDIT = "compliance-audit"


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
        saved = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        record, reason = audit_report.parse_record(saved.read_text(), AUDIT)
        self.assertEqual(reason, "")
        self.assertEqual([c["name"] for c in record["clusters"]], ["acme-prod/us-east1/prod-a"])
        self.assertEqual(len(record["findings"]), 1)

    def test_an_item_over_the_cap_is_refused_with_how_to_split_it(self):
        path = self.dir / "rec.json"
        self.assertEqual(self.record(path, "scope", scope("acme-prod/us-east1/prod-a"))[0], 0)
        big = finding("acme-prod/us-east1/prod-a")
        big["evidence"]["excerpt"] = "x" * audit_report.RECORD_ITEM_MAX_BYTES
        rc, _, err = self.record(path, "finding", big)
        self.assertEqual(rc, 2)
        self.assertIn(f"at most {audit_report.RECORD_ITEM_MAX_BYTES} bytes", err)
        self.assertIn("Split it", err)
        # The refused item left the record as it was.
        self.assertEqual(audit_report.load_record_file(str(path), AUDIT)["findings"], [])

    def test_a_finding_before_its_scope_entry_is_refused(self):
        rc, _, err = self.record(self.dir / "rec.json", "finding", finding("acme-prod/us-east1/prod-a"))
        self.assertEqual(rc, 2)
        self.assertIn("scope entry first", err)

    def test_an_invalid_finding_is_refused_at_record_time(self):
        path = self.dir / "rec.json"
        self.record(path, "scope", scope("acme-prod/us-east1/prod-a"))
        bad = finding("acme-prod/us-east1/prod-a")
        bad["check"] = "not-a-check"
        rc, _, err = self.record(path, "finding", bad)
        self.assertEqual(rc, 2)
        self.assertIn("findings[0].check", err)

    def test_a_second_scope_entry_for_a_cluster_adds_its_checks(self):
        checks = list(audit_report.audit_checks(AUDIT))
        path = self.dir / "rec.json"
        self.assertEqual(self.record(path, "scope", scope("acme-prod/us-east1/prod-a", checks[:1]))[0], 0)
        self.assertEqual(self.record(path, "scope", scope("acme-prod/us-east1/prod-a", checks[1:]))[0], 0)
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
        saved = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        text = saved.read_text().replace("payments", "paymentz")
        record, reason = audit_report.parse_record(text, AUDIT)
        self.assertIsNone(record)
        self.assertIn("digest", reason)

    def test_a_record_cut_short_is_refused(self):
        saved = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        record, reason = audit_report.parse_record(saved.read_text()[:-40], AUDIT)
        self.assertIsNone(record)
        self.assertIn("not JSON", reason)

    def test_another_audits_record_is_refused(self):
        saved = self.child_result("acme-prod/us-east1/prod-a")
        record, reason = audit_report.parse_record(saved.read_text(), "obtainability-audit")
        self.assertIsNone(record)
        self.assertIn("not 'obtainability-audit'", reason)

    # assemble

    def assemble(self, pairs, own=None):
        """`assemble` over `(cluster, saved result)` pairs."""
        out = self.dir / "findings.json"
        argv = ["assemble", "--audit", AUDIT, "--out", str(out)]
        for name, f in pairs:
            argv += ["--record-file", f"{name}={f}"]
        if own is not None:
            argv += ["--own-records", str(own)]
        rc, _, err = self.run_cmd(argv)
        return rc, out, err

    def test_assemble_merges_the_childrens_records_into_a_valid_document(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        b = self.child_result("acme-prod/us-east1/prod-b")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", b)])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"])
        self.assertEqual(len(document["findings"]), 1)
        # Filled by the child: nothing left to fill, and finish's own check passes.
        self.assertIn("Nothing to fill", err)
        audit_report.validate_findings(document, AUDIT)
        audit_report.check_assembled(str(out))

    def test_a_refused_record_leaves_its_cluster_skipped_with_the_reason_logged(self):
        a = self.child_result("acme-prod/us-east1/prod-a")
        b = self.child_result("acme-prod/us-east1/prod-b")
        b.write_text(b.read_text().replace("acme-prod/us-east1/prod-b", "acme-prod/us-east1/prod-c"), encoding="utf-8")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", b)])
        self.assertEqual(rc, 0, err)
        self.assertIn("digest", err)
        document = json.loads(out.read_text())
        self.assertEqual(document["scope"]["skipped"], [{"cluster": "acme-prod/us-east1/prod-b", "reason": audit_report.RECORD_MISSING_REASON}])

    def test_a_record_naming_another_cluster_than_its_pair_is_refused(self):
        a = self.child_result("acme-prod/us-east1/prod-a")
        z = self.child_result("acme-prod/us-east1/prod-z")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", z)])
        self.assertEqual(rc, 0, err)
        self.assertIn("names 'acme-prod/us-east1/prod-z', not 'acme-prod/us-east1/prod-b'", err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["acme-prod/us-east1/prod-a"])
        self.assertEqual(document["scope"]["skipped"], [{"cluster": "acme-prod/us-east1/prod-b", "reason": audit_report.RECORD_MISSING_REASON}])

    def test_a_child_naming_its_siblings_cluster_cannot_stand_in_for_it(self):
        # The sibling's own result is bound to prod-a, so the copy under
        # prod-b's pair is refused and prod-a still comes from its own child.
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", a)])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["acme-prod/us-east1/prod-a"])
        self.assertEqual(len(document["findings"]), 1)
        self.assertEqual([e["cluster"] for e in document["scope"]["skipped"]], ["acme-prod/us-east1/prod-b"])

    def test_a_cluster_named_twice_is_taken_from_neither_result(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        b = self.child_result("acme-prod/us-east1/prod-b")
        # A second child claims prod-a too (a sibling's cluster).
        rogue = self.dir / "rogue.txt"
        rogue.write_text(a.read_text(), encoding="utf-8")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", b), ("acme-prod/us-east1/prod-a", rogue)])
        self.assertEqual(rc, 0, err)
        self.assertIn("names 'acme-prod/us-east1/prod-a' more than once", err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["acme-prod/us-east1/prod-b"])
        self.assertEqual(document["findings"], [])
        self.assertEqual([e["cluster"] for e in document["scope"]["skipped"]], ["acme-prod/us-east1/prod-a"])

    def test_a_record_covering_two_clusters_is_refused(self):
        path = self.dir / "two.json"
        self.record(path, "scope", scope("acme-prod/us-east1/prod-a"))
        self.record(path, "skipped", {"cluster": "acme-prod/us-east1/prod-b", "reason": "control plane unreachable"})
        rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(path), "--seal"])
        self.assertEqual(rc, 2)
        self.assertIn("this one names 2", err)
        # Sealed by hand anyway, assemble refuses it too.
        saved = self.dir / "two.txt"
        saved.write_text(audit_report.seal_record(audit_report.load_record_file(str(path), AUDIT)), encoding="utf-8")
        a2 = self.child_result("acme-prod/us-east1/prod-c")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", saved), ("acme-prod/us-east1/prod-c", a2)])
        self.assertEqual(rc, 0, err)
        self.assertIn("names 2 clusters", err)

    def test_a_skipped_only_record_carrying_a_resolved_entry_is_refused(self):
        path = self.dir / "skip.json"
        self.record(path, "skipped", {"cluster": "acme-prod/us-east1/prod-b", "reason": "control plane unreachable"})
        # validate_record lets a cluster-less record carry resolved entries
        # (the parent's own record does); a child's is refused at assemble.
        self.record(path, "resolved", {"check": "netpol-missing", "cluster": "acme-prod/us-east1/prod-a", "namespace": "payments",
                                       "object": "Namespace/payments", "reason": "Re-ran the check; the object is gone."})
        saved = self.dir / "skip.txt"
        saved.write_text(audit_report.seal_record(audit_report.load_record_file(str(path), AUDIT)), encoding="utf-8")
        a = self.child_result("acme-prod/us-east1/prod-a")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", saved)])
        self.assertEqual(rc, 0, err)
        self.assertIn("skips its cluster but carries", err)
        self.assertEqual(json.loads(out.read_text())["resolved_because"], [])

    def test_a_record_file_without_its_cluster_is_refused(self):
        a = self.child_result("acme-prod/us-east1/prod-a")
        for bad in (str(a), f"prod-a={a}", f"Acme/us-east1/prod-a={a}"):
            rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "f.json"), "--record-file", bad])
            self.assertEqual(rc, 2, bad)
            self.assertIn("--record-file takes PROJECT/LOCATION/CLUSTER=PATH", err)

    def test_a_delegated_cluster_with_no_saved_result_is_skipped(self):
        # A child that never started has no saved file: its pair names the
        # cluster with an empty path, and the cluster is listed as skipped.
        a = self.child_result("acme-prod/us-east1/prod-a")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", "")])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out.read_text())["scope"]["skipped"], [{"cluster": "acme-prod/us-east1/prod-b", "reason": audit_report.RECORD_MISSING_REASON}])

    def test_no_usable_record_at_all_writes_nothing(self):
        bad = self.dir / "bad.txt"
        bad.write_text("I could not finish.", encoding="utf-8")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", bad)])
        self.assertEqual(rc, 2)
        self.assertIn("scope.clusters", err)
        self.assertFalse(out.exists())

    def test_the_parents_own_record_adds_skipped_and_searched(self):
        own = self.dir / "own.json"
        self.assertEqual(self.record(own, "skipped", {"cluster": "dr-west", "reason": "control plane unreachable"})[0], 0)
        a = self.child_result("acme-prod/us-east1/prod-a")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a)], own=own)
        self.assertEqual(rc, 0, err)
        self.assertIn({"cluster": "dr-west", "reason": "control plane unreachable"}, json.loads(out.read_text())["scope"]["skipped"])

    # fill

    def test_fill_writes_one_recommendation_per_call_and_keeps_the_digest(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a", "payments", recommendation=False), finding("acme-prod/us-east1/prod-a", "web", recommendation=False)])
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a)])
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
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a", recommendation=False)])
        _, out, _ = self.assemble([("acme-prod/us-east1/prod-a", a)])
        out.write_text(out.read_text().replace("unrestricted", "open"), encoding="utf-8")
        rc, _, err = self.run_cmd(
            ["fill", "--audit", AUDIT, "--findings-file", str(out), "--finding", "x",
             "--action", "a", "--rationale", "b", "--risk", "c"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("changed after `assemble` or `fill` wrote it", err)

    def test_fill_refuses_an_unknown_finding_and_lists_what_is_left(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a", recommendation=False)])
        _, out, _ = self.assemble([("acme-prod/us-east1/prod-a", a)])
        rc, _, err = self.run_cmd(
            ["fill", "--audit", AUDIT, "--findings-file", str(out), "--finding", "nope",
             "--action", "a", "--rationale", "b", "--risk", "c"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("Still to fill: netpol-missing", err)

    def test_fill_refuses_a_field_over_the_text_cap(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a", recommendation=False)])
        _, out, err = self.assemble([("acme-prod/us-east1/prod-a", a)])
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
        saved = self.child_result("acme-prod/us-east1/prod-a")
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
        a = self.child_result("acme-prod/us-east1/prod-a")
        rc, _, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", bad)])
        self.assertEqual(rc, 0, err)
        self.assertIn("names 0 clusters", err)

    def test_a_long_refusal_reason_is_cut(self):
        bad = self.dir / "bad.txt"
        bad.write_text("x", encoding="utf-8")
        with mock.patch.object(audit_report, "parse_record", return_value=(None, "r" * 1000)):
            _, refused = audit_report.assemble_document([("acme-prod/us-east1/prod-a", str(bad), "x")], None, AUDIT)
        self.assertEqual(len(refused[0]), len(str(bad)) + 2 + audit_report.RECORD_REASON_CHARS)

    def test_a_skipped_cluster_recorded_twice_is_refused_at_record_time(self):
        path = self.dir / "rec.json"
        item = {"cluster": "acme-prod/us-east1/prod-a", "reason": "control plane unreachable"}
        self.assertEqual(self.record(path, "skipped", item)[0], 0)
        rc, _, err = self.record(path, "skipped", item)
        self.assertEqual(rc, 2)
        self.assertIn("listed once", err)

    def test_a_scope_entry_whose_fields_differ_is_refused(self):
        path = self.dir / "rec.json"
        self.record(path, "scope", scope("acme-prod/us-east1/prod-a"))
        other = scope("acme-prod/us-east1/prod-a")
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
        self.record(own, "skipped", {"cluster": "acme-prod/us-east1/prod-b", "reason": "the parent could not delegate it"})
        self.record(own, "skipped", {"cluster": "acme-prod/us-east1/prod-a", "reason": "stale guess"})
        a = self.child_result("acme-prod/us-east1/prod-a")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", "")], own=own)
        self.assertEqual(rc, 0, err)
        self.assertIn("skipped 'acme-prod/us-east1/prod-a' dropped", err)
        self.assertEqual(json.loads(out.read_text())["scope"]["skipped"], [{"cluster": "acme-prod/us-east1/prod-b", "reason": "the parent could not delegate it"}])

    def test_the_parents_resolved_entry_for_a_refused_cluster_is_dropped_not_fatal(self):
        own = self.dir / "own.json"
        resolved = {"check": "netpol-missing", "cluster": "acme-prod/us-east1/prod-b", "namespace": "payments", "object": "Namespace/payments",
                    "reason": "Re-ran the check on this cluster; the object is gone from the listing."}
        kept = dict(resolved, cluster="acme-prod/us-east1/prod-a")
        self.assertEqual(self.record(own, "resolved", resolved)[0], 0)
        self.assertEqual(self.record(own, "resolved", kept)[0], 0)
        a = self.child_result("acme-prod/us-east1/prod-a")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", a), ("acme-prod/us-east1/prod-b", "")], own=own)
        self.assertEqual(rc, 0, err)
        self.assertIn("resolved_because entry for 'acme-prod/us-east1/prod-b' dropped", err)
        self.assertEqual(json.loads(out.read_text())["resolved_because"], [kept])

    def test_own_records_with_a_scope_entry_are_refused(self):
        own = self.dir / "own.json"
        self.record(own, "scope", scope("acme-prod/us-east1/prod-a"))
        a = self.child_result("acme-prod/us-east1/prod-a")
        rc, _, err = self.assemble([("acme-prod/us-east1/prod-a", a)], own=own)
        self.assertEqual(rc, 2)
        self.assertIn("must carry no scope entry", err)

    def test_a_second_assemble_refuses_to_erase_fills_without_overwrite(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a", recommendation=False)])
        _, out, _ = self.assemble([("acme-prod/us-east1/prod-a", a)])
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        self.assertEqual(self.fill(out, fid)[0], 0)
        with self.assertRaises(SystemExit) as refused:
            self.assemble([("acme-prod/us-east1/prod-a", a)])
        self.assertIn("--overwrite", str(refused.exception))
        self.assertIn("Apply a default-deny policy.", out.read_text())
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out), "--record-file", f"acme-prod/us-east1/prod-a={a}", "--overwrite"])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Apply a default-deny policy.", out.read_text())

    def test_fill_refuses_an_empty_field(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a", recommendation=False)])
        _, out, _ = self.assemble([("acme-prod/us-east1/prod-a", a)])
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        rc, _, err = self.fill(out, fid, action=" ")
        self.assertEqual(rc, 2)
        self.assertIn("--action: required", err)

    def test_fill_writes_the_remediation_and_caps_its_note(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a", recommendation=False)])
        _, out, _ = self.assemble([("acme-prod/us-east1/prod-a", a)])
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

    def test_record_file_is_refused_with_a_manifest(self):
        path, name = self.manifest_file()
        a = self.child_result("acme-prod/us-east1/prod-a")
        with self.assertRaises(SystemExit) as refused, contextlib.redirect_stderr(io.StringIO()) as err:
            audit_report.main(["assemble", "--audit", AUDIT, "--manifest-file", str(path),
                               "--record-file", f"acme-prod/us-east1/prod-a={a}", "--out", str(self.dir / "f.json")])
        self.assertEqual(refused.exception.code, 2)
        self.assertIn("not allowed with argument", err.getvalue())


if __name__ == "__main__":
    unittest.main()
