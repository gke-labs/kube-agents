"""Unit tests for audit_report's findings records (#9572): `record`,
`assemble`, `fill` and `finish --assembled`.

Run:
  python3 -m unittest discover -s agents/platform/skills/fleet-audit/scripts \
      -p 'test_findings_records.py' -v
"""

import argparse
import contextlib
import io
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import audit_report  # noqa: E402
import gitops_workspace  # noqa: E402
import no_live_google_auth  # noqa: E402
import no_live_kubectl  # noqa: E402
import vcs_client  # noqa: E402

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
        # `assemble --workspace` reads only a checkout under the vcs client's
        # scratch root, where `workspace` clones; here, this test's directory.
        for name, value in (("ROOT", self.dir), ("SESSIONS", self.dir / ".sessions")):
            patch = mock.patch.object(vcs_client, name, value)
            patch.start()
            self.addCleanup(patch.stop)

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

    def test_a_record_file_pair_takes_a_domain_scoped_project(self):
        # The seal's allowlisted --cluster takes one, so its pair must too.
        pairs = audit_report.parse_record_file_pairs(["example.com:acme-prod/us-east1/prod-a=/tmp/x.txt"])
        self.assertEqual(pairs, [("example.com:acme-prod/us-east1/prod-a", "/tmp/x.txt")])
        with self.assertRaises(audit_report.ValidationError):
            audit_report.parse_record_file_pairs([":acme-prod/us-east1/prod-a=/tmp/x.txt"])

    def test_with_nothing_in_scope_assemble_says_the_run_is_a_failure_not_a_document(self):
        # An empty scope is a failed audit (validate_findings), on main as
        # here: assemble builds nothing and says how to end the run.
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "f.json")])
        self.assertEqual(rc, 2)
        self.assertIn("no cluster in scope", err)
        self.assertIn("failure, not a clean run", err)
        self.assertFalse((self.dir / "f.json").exists())

    def test_the_personas_item_route_for_a_direct_submission_yields_a_record_assemble_takes(self):
        # A request that gives no cluster task's text (a direct submission,
        # onboarding's first inventory): the persona ends each child's text
        # with the item route's steps. Those steps, with exactly the keys the
        # persona names, produce a sealed record, and the cluster is inspected.
        persona = Path(__file__).resolve().parents[5] / "agents/fleet-audit/persona/instructions.md"
        steps = persona.read_text(encoding="utf-8")
        command = re.search(r"`(python3 \S+audit_report\.py record --audit <audit id> --file (\S+))`", steps)
        self.assertIsNotNone(command, "the persona names no item-route record command")
        scope_keys = set(re.findall(r'"(\w+)"', re.search(r"`--scope` with `(\{.*?\})`", steps).group(1)))
        finding_keys = set(re.findall(r'"(\w+)"', re.search(r"`--finding` once per problem with `(\{.*?\})`", steps).group(1)))
        self.assertEqual(scope_keys, {"name", "project", "location", "checks_run", "check", "command"})
        # The record names each cluster as delegated, in full.
        self.assertIn('"name": "<project>/<location>/<cluster>"', steps)
        self.assertIn('"cluster" (that same <project>/<location>/<cluster>)', steps)
        rec = self.dir / "direct.json"
        rc, _, err = self.record(rec, "scope", {"name": "acme-prod/us-east1/prod-a", "project": "acme-prod", "location": "us-east1",
                                                 "checks_run": [{"check": "privileged-container", "command": "kubectl get pods -A -o json"}]})
        self.assertEqual(rc, 0, err)
        item = {"check": "privileged-container", "severity": "major", "title": "Privileged container", "cluster": "acme-prod/us-east1/prod-a",
                "namespace": "payments", "object": "Pod/api",
                "evidence": {"command": "kubectl get pods -A -o json", "excerpt": "privileged: true"},
                "impact": "The container can reach the node."}
        self.assertEqual(set(item), finding_keys - {"command", "excerpt"})
        rc, _, err = self.record(rec, "finding", item)
        self.assertEqual(rc, 0, err)
        rc, line, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--seal"])
        self.assertEqual(rc, 0, err)
        saved = self.dir / "direct.txt"
        saved.write_text(line + "\nChecked the cluster.\n")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", saved)])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual(document["scope"]["skipped"], [])
        self.assertEqual(len(document["findings"]), 1)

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

    # assemble --workspace (#10462)

    def gitops_checkout(self):
        return git_checkout(Path(tempfile.mkdtemp(dir=self.dir, prefix="gitops-")), {
            "clusters/prod-a/apps/payments/deploy.yaml": (
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n  namespace: payments\n"
            ),
            "clusters/prod-a/apps/payments/service.yaml": (
                "apiVersion: v1\nkind: Service\nmetadata:\n  name: api\n  namespace: payments\n"
            ),
        })

    def assemble_ws(self, pairs, workspace):
        out = self.dir / "findings.json"
        argv = ["assemble", "--audit", AUDIT, "--out", str(out), "--overwrite"]
        for name, f in pairs:
            argv += ["--record-file", f"{name}={f}"]
        if workspace is not None:
            argv += ["--workspace", str(workspace)]
        rc, stdout, err = self.run_cmd(argv)
        return rc, out, stdout, err

    def workload_finding(self, cluster):
        out = finding(cluster)
        out.update(check="privileged-container", object="Deployment/api", title="Privileged container")
        return out

    def located(self, out):
        return {f["object"] + "@" + f["cluster"]: f.get(audit_report.LOCATION_KEY) for f in json.loads(out.read_text())["findings"]}

    def test_assemble_workspace_writes_where_the_checkout_declares_each_finding(self):
        a_name, b_name = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        a = self.child_result(a_name, [self.workload_finding(a_name), finding(a_name)])
        b = self.child_result(b_name, [finding(b_name, "web")])
        rc, out, stdout, err = self.assemble_ws([(a_name, a), (b_name, b)], self.gitops_checkout())
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "")
        located = self.located(out)
        directory = {"path": "clusters/prod-a/apps/payments", "source": "sibling"}
        # The Deployment's own file, and the directory a new object goes in.
        self.assertEqual(located[f"Deployment/api@{a_name}"], {
            "declaration": {"path": "clusters/prod-a/apps/payments/deploy.yaml", "directory": "clusters/prod-a/apps/payments"},
            "namespace_directory": directory,
        })
        # An undeclared Namespace still gets the directory its new policy belongs in.
        self.assertEqual(located[f"Namespace/payments@{a_name}"], {"namespace_directory": directory})
        # A cluster the repository has no tree for gets nothing.
        self.assertIsNone(located[f"Namespace/web@{b_name}"])
        self.assertIn("2 finding(s) carry where", err)
        audit_report.check_assembled(str(out))

    def test_a_childs_record_carrying_a_location_does_not_get_it_through(self):
        name = "acme-prod/us-east1/prod-a"
        forged = finding(name, "web")
        forged[audit_report.LOCATION_KEY] = {"declaration": {"path": "clusters/prod-a/forged.yaml", "directory": "clusters/prod-a"}}
        a = self.child_result(name, [forged])
        for workspace in (None, self.gitops_checkout()):
            with self.subTest(workspace=workspace):
                rc, out, _, err = self.assemble_ws([(name, a)], workspace)
                self.assertEqual(rc, 0, err)
                # Without a checkout nothing; with one, only what the checkout says.
                expected = None if workspace is None else {
                    "namespace_directory": {"path": "clusters/prod-a/apps/payments", "source": "cluster"}}
                self.assertEqual(self.located(out)[f"Namespace/web@{name}"], expected)
                self.assertNotIn("forged.yaml", out.read_text())
                # Once per record, as a drop, never as a refusal: the cluster was inspected.
                self.assertEqual(err.count(f"assemble: {a}: dropped `{audit_report.LOCATION_KEY}` from 1 finding(s): "), 1)
                self.assertNotIn("assemble: refused", err)

    def test_an_unusable_workspace_prints_a_gap_line_and_annotates_nothing(self):
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        plain = self.dir / "plain"
        (plain / "clusters/prod-a").mkdir(parents=True)
        (plain / "clusters/prod-a/deploy.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n  namespace: payments\n", encoding="utf-8")
        for workspace in (plain, self.dir / "missing"):
            with self.subTest(workspace=workspace):
                rc, out, stdout, err = self.assemble_ws([(name, a)], workspace)
                self.assertEqual(rc, 0, err)
                self.assertEqual(stdout, f"no candidate will carry a declaration: --workspace {workspace} is not a git checkout\n")
                self.assertIsNone(self.located(out)[f"Deployment/api@{name}"])

    def test_a_workspace_outside_the_vcs_scratch_root_annotates_nothing(self):
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        checkout = self.gitops_checkout()
        with mock.patch.object(vcs_client, "ROOT", self.dir / "vcs"):
            rc, out, stdout, err = self.assemble_ws([(name, a)], checkout)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, f"no candidate will carry a declaration: --workspace {checkout} is not under "
                                 f"{self.dir / 'vcs'}, where `workspace` clones; pass the path it printed\n")
        self.assertIsNone(self.located(out)[f"Deployment/api@{name}"])
        # Not even through a link that sits under the root.
        (self.dir / "vcs").mkdir()
        (self.dir / "vcs" / "alias").symlink_to(checkout)
        with mock.patch.object(vcs_client, "ROOT", self.dir / "vcs"):
            rc, out, stdout, err = self.assemble_ws([(name, a)], self.dir / "vcs" / "alias")
        self.assertEqual(rc, 0, err)
        self.assertIn("is not under", stdout)
        self.assertIsNone(self.located(out)[f"Deployment/api@{name}"])

    def cloned_checkout(self, key):
        """gitops_checkout where `vcs_client.clone` would put it, with its session record."""
        tree = self.gitops_checkout().rename(self.dir / vcs_client._slug("github", "acme/fleet", key))
        vcs_client.save_session({"forge": "github", "repo": "acme/fleet", "spec": "acme/fleet", "branch": "main",
                                 "key": key, "path": str(tree)})
        return tree

    def test_assemble_discards_the_workspace_checkout_once_it_is_indexed(self):
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        tree = self.cloned_checkout(audit_report.WORKSPACE_CLONE_KEY.format(audit=AUDIT, run="task-1"))
        rc, out, stdout, err = self.assemble_ws([(name, a)], tree)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "")
        self.assertIn("declaration", self.located(out)[f"Deployment/api@{name}"])
        self.assertFalse(tree.exists())
        self.assertEqual(vcs_client.all_sessions(), [])
        self.assertIn(f"assemble: discarded {tree}", err)

    def test_assemble_leaves_a_checkout_that_is_not_a_workspace_clone(self):
        """A remediation branch's copy, or a tree with no session record, is never removed."""
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        for tree in (self.cloned_checkout("fix/privileged-api"), self.gitops_checkout()):
            with self.subTest(tree=tree.name):
                rc, out, _, err = self.assemble_ws([(name, a)], tree)
                self.assertEqual(rc, 0, err)
                self.assertIn("declaration", self.located(out)[f"Deployment/api@{name}"])
                self.assertTrue((tree / ".git").is_dir())
                self.assertNotIn("discarded", err)

    def test_a_discard_that_fails_still_assembles(self):
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        tree = self.cloned_checkout(audit_report.WORKSPACE_CLONE_KEY.format(audit=AUDIT, run="task-1"))
        with mock.patch.object(vcs_client, "discard", side_effect=OSError("read-only file system")):
            rc, out, stdout, err = self.assemble_ws([(name, a)], tree)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "")
        self.assertIn("declaration", self.located(out)[f"Deployment/api@{name}"])
        self.assertIn(f"could not discard {tree} (OSError: read-only file system)", err)
        audit_report.check_assembled(str(out))

    def test_a_run_end_discards_only_this_runs_workspace_checkout(self):
        mine = self.cloned_checkout(audit_report.WORKSPACE_CLONE_KEY.format(audit=AUDIT, run="task-1"))
        other_run = self.cloned_checkout(audit_report.WORKSPACE_CLONE_KEY.format(audit=AUDIT, run="task-2"))
        branch = self.cloned_checkout("fix/privileged-api")
        with mock.patch.object(audit_report, "log") as log:
            audit_report.discard_run_workspace(AUDIT, "task-1", "finish")
        self.assertFalse(mine.exists())
        self.assertTrue((other_run / ".git").is_dir())
        self.assertTrue((branch / ".git").is_dir())
        self.assertEqual(sorted(vcs_client.key_of(s) for s in vcs_client.all_sessions()),
                         sorted([audit_report.WORKSPACE_CLONE_KEY.format(audit=AUDIT, run="task-2"), "fix/privileged-api"]))
        log.assert_called_once_with("finish: discarded the checkout `workspace` cloned for this run.")

    def test_a_run_end_with_no_run_id_discards_nothing(self):
        """A checkout keyed by process id is the TTL reaper's."""
        tree = self.cloned_checkout(audit_report.WORKSPACE_CLONE_KEY.format(audit=AUDIT, run="pid42"))
        with mock.patch.object(vcs_client, "discard") as discard:
            audit_report.discard_run_workspace(AUDIT, None, "precheck")
        discard.assert_not_called()
        self.assertTrue((tree / ".git").is_dir())

    def test_a_run_end_discard_that_fails_is_a_warning(self):
        self.cloned_checkout(audit_report.WORKSPACE_CLONE_KEY.format(audit=AUDIT, run="task-1"))
        with mock.patch.object(vcs_client, "discard", side_effect=OSError("read-only file system")), \
                mock.patch.object(audit_report, "log") as log:
            audit_report.discard_run_workspace(AUDIT, "task-1", "precheck")
        self.assertIn("WARNING: precheck: could not discard this run's `workspace` checkout (OSError: read-only file system)",
                      log.call_args[0][0])

    def test_a_cluster_scoped_finding_gets_the_cluster_wide_directory(self):
        name = "acme-prod/us-east1/prod-a"
        scoped = finding(name, "")
        scoped.update(check="cluster-admin-binding", object="ClusterRole/foo", title="Cluster admin")
        a = self.child_result(name, [scoped])
        rc, out, _, err = self.assemble_ws([(name, a)], self.gitops_checkout())
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.located(out)[f"ClusterRole/foo@{name}"],
                         {"namespace_directory": {"path": "clusters/prod-a/apps/payments", "source": "cluster"}})

    def assemble_over(self, extra, name="acme-prod/us-east1/prod-a"):
        """assemble --workspace over gitops_checkout plus `extra(root)`'s changes, with one
        workload finding on prod-a and one on prod-b; (rc, located, stdout, err, document text)."""
        b_name = "acme-prod/us-east1/prod-b"
        root = self.gitops_checkout()
        git_checkout(root, {"clusters/prod-b/web/deploy.yaml": (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n  namespace: payments\n")})
        extra(root)
        for stale in self.dir.glob("rec-*.json"):
            stale.unlink()
        a = self.child_result(name, [self.workload_finding(name)])
        b = self.child_result(b_name, [self.workload_finding(b_name)])
        rc, out, stdout, err = self.assemble_ws([(name, a), (b_name, b)], root)
        return rc, self.located(out), stdout, err, out.read_text()

    def test_a_link_out_of_the_checkout_is_never_read_and_costs_its_cluster(self):
        outside = self.dir / "outside-secret-target.yaml"
        outside.write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n  namespace: payments\n"
            "# MARKER-7f3c2e-never-read\n", encoding="utf-8")
        reads = []
        real_open = io.open

        def watch_open(path, *a, **kw):
            # Both the path as given and where it leads: opening the link entry
            # itself follows it to the target.
            if isinstance(path, (str, os.PathLike)):
                reads.extend((str(path), os.path.realpath(path)))
            return real_open(path, *a, **kw)

        def extra(root):
            (root / "clusters/prod-a/apps/payments/evil.yaml").symlink_to(outside)
            (root / "clusters/prod-a/zero.yaml").symlink_to("/dev/zero")

        # builtins.open for open() and shutil; io.open for Path.read_text, which
        # the collector's indexers read through.
        with mock.patch("builtins.open", side_effect=watch_open), mock.patch("io.open", side_effect=watch_open):
            rc, located, stdout, err, text = self.assemble_over(extra)
        self.assertEqual(rc, 0, err)
        for output in (stdout, err, text):
            self.assertNotIn("MARKER-7f3c2e", output)
            self.assertNotIn(str(outside), output)
            self.assertNotIn("outside-secret-target", output)
        self.assertTrue(reads, "the spy saw no open at all")
        self.assertFalse(any("outside-secret-target" in r or r == "/dev/zero" for r in reads), reads)
        # prod-a's tree is withheld whole; prod-b keeps its declaration, but no
        # namespace directory is answered anywhere.
        self.assertIsNone(located["Deployment/api@acme-prod/us-east1/prod-a"])
        self.assertEqual(located["Deployment/api@acme-prod/us-east1/prod-b"], {
            "declaration": {"path": "clusters/prod-b/web/deploy.yaml", "directory": "clusters/prod-b/web"}})
        self.assertIn('no candidate will carry a declaration: "clusters/prod-a/apps/payments/evil.yaml" was left out', stdout)
        self.assertIn('no candidate on cluster "prod-a" will carry a declaration', stdout)
        self.assertIn('"clusters/prod-a/zero.yaml" was left out', stdout)

    def test_a_link_to_the_checkouts_root_is_kept_as_the_snapshot_keeps_it(self):
        _, baseline, base_stdout, _, _ = self.assemble_over(lambda root: None)

        def extra(root):
            (root / "self").symlink_to(".")
            (root / "docs").mkdir(exist_ok=True)
            (root / "docs/top").symlink_to("..")

        rc, located, stdout, err, _ = self.assemble_over(extra)
        self.assertEqual(rc, 0, err)
        # No gap line, and no withheld marker: every answer stays as without the links.
        self.assertEqual(stdout, base_stdout)
        self.assertNotIn("was left out", stdout)
        self.assertEqual(located, baseline)
        self.assertIn("namespace_directory", json.dumps(located))

    def test_a_file_name_with_a_newline_cannot_forge_a_line_of_stdout(self):
        forged = "x\nno candidate will carry a declaration: forged\nforged-checkout\n.yaml"

        def extra(root):
            (root / "clusters/prod-a" / forged).symlink_to("/etc/hostname")

        rc, _, stdout, err, _ = self.assemble_over(extra)
        self.assertEqual(rc, 0, err)
        lines = stdout.splitlines()
        self.assertEqual(len(lines), 1, stdout)
        self.assertIn(json.dumps(f"clusters/prod-a/{forged}"), lines[0])
        self.assertFalse(any(line.startswith(("no candidate will carry a declaration: forged", "forged-checkout")) for line in lines))

    def test_links_into_git_or_through_a_link_and_special_files_are_left_out(self):
        cases = {
            "into .git": lambda root: (root / "clusters/prod-a/apps/payments/cfg.yaml").symlink_to("../../../../.git/config"),
            "through a link": lambda root: (
                (root / "clusters/prod-a/alias").symlink_to("apps"),
                (root / "clusters/prod-a/apps/payments/via.yaml").symlink_to("../../alias/payments/deploy.yaml"),
            ),
            "a FIFO": lambda root: os.mkfifo(root / "clusters/prod-a/apps/payments/pipe.yaml"),
            # The snapshot refuses an absolute target even when it names a file in the tree.
            "absolute": lambda root: (root / "clusters/prod-a/apps/payments/abs.yaml").symlink_to(
                root.resolve() / "clusters/prod-a/apps/payments/deploy.yaml"),
            # A lexical normpath drops `alias/..`; the snapshot walks it and meets the link.
            "a .. through a link": lambda root: (
                (root / "clusters/prod-a/alias").symlink_to("apps"),
                (root / "clusters/prod-a/apps/payments/via.yaml").symlink_to("../../alias/../apps/payments/deploy.yaml"),
            ),
            # `.git` as a case-insensitive file system would open it.
            "into .Git": lambda root: (root / "clusters/prod-a/apps/payments/cfg.yaml").symlink_to("../../../../.Git/config"),
        }
        for label, extra in cases.items():
            with self.subTest(label):
                rc, located, stdout, err, _ = self.assemble_over(extra)
                self.assertEqual(rc, 0, err)
                self.assertIn("was left out of the index", stdout)
                self.assertIsNone(located["Deployment/api@acme-prod/us-east1/prod-a"])
                self.assertIn("declaration", located["Deployment/api@acme-prod/us-east1/prod-b"])

    def bare_fixture(self, root):
        """A directory laid out as a bare repository under prod-a, holding YAML."""
        bare = root / "clusters/prod-a/fixture"
        (bare / "objects").mkdir(parents=True)
        (bare / "refs").mkdir()
        (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (bare / "objects/other.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: other\n  namespace: payments\n", encoding="utf-8")

    def test_a_bare_repository_layout_is_left_out_and_costs_its_cluster(self):
        rc, located, stdout, err, _ = self.assemble_over(self.bare_fixture)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout.splitlines(), [
            'no candidate will carry a declaration: "clusters/prod-a/fixture" was left out of the index '
            f"({vcs_client.BARE_LAYOUT_SKIPPED}); no candidate on cluster \"prod-a\" will carry a declaration, "
            "and no candidate will carry a namespace_directory"])
        self.assertIsNone(located["Deployment/api@acme-prod/us-east1/prod-a"])
        self.assertEqual(located["Deployment/api@acme-prod/us-east1/prod-b"], {
            "declaration": {"path": "clusters/prod-b/web/deploy.yaml", "directory": "clusters/prod-b/web"}})

    def test_a_link_into_a_bare_repository_layout_costs_its_own_cluster(self):
        def extra(root):
            self.bare_fixture(root)
            (root / "clusters/prod-b/web/other.yaml").symlink_to("../../prod-a/fixture/objects/other.yaml")

        rc, located, stdout, err, _ = self.assemble_over(extra)
        self.assertEqual(rc, 0, err)
        self.assertIn('"clusters/prod-b/web/other.yaml" was left out of the index (a link to a file the index dropped); '
                      'no candidate on cluster "prod-b" will carry a declaration', stdout)
        self.assertEqual(set(located.values()), {None})

    def test_a_link_to_a_link_inside_the_checkout_is_read_as_the_file_at_its_end(self):
        """The snapshot keeps a link whose last component is another link, as a clone does."""
        def extra(root):
            (root / "clusters/prod-b/web/deploy.yaml").rename(root / "clusters/prod-b/shared.txt")
            (root / "clusters/prod-b/web/deploy.yaml").symlink_to("hop")
            (root / "clusters/prod-b/web/hop").symlink_to("../shared.txt")

        rc, located, stdout, err, _ = self.assemble_over(extra)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "")
        self.assertEqual(located["Deployment/api@acme-prod/us-east1/prod-b"]["declaration"],
                         {"path": "clusters/prod-b/web/deploy.yaml", "directory": "clusters/prod-b/web"})

    def test_a_link_inside_the_checkout_is_read_as_the_file_it_names(self):
        def extra(root):
            (root / "clusters/prod-b/web/deploy.yaml").unlink()
            (root / "clusters/prod-b/web/deploy.yaml").symlink_to("../shared.yaml")
            (root / "clusters/prod-b/shared.yaml").write_text(
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n  namespace: payments\n", encoding="utf-8")

        rc, located, stdout, err, _ = self.assemble_over(extra)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "")
        # Two files now declare it (the link and its target): the index refuses to choose.
        self.assertNotIn("declaration", located["Deployment/api@acme-prod/us-east1/prod-b"] or {})
        self.assertIn("declaration", located["Deployment/api@acme-prod/us-east1/prod-a"])

    def test_more_yaml_than_the_collector_indexes_annotates_nothing(self):
        collect = audit_report._collect_module()
        with mock.patch.object(collect, "MIRROR_MAX_FILES", 2):
            rc, located, stdout, err, _ = self.assemble_over(lambda root: None)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "no candidate will carry a declaration: the checkout holds more YAML than the collector "
                                 "indexes (2 files)\n")
        self.assertEqual(set(located.values()), {None})

    def test_a_file_nested_past_the_recursion_limit_annotates_nothing_and_assembles(self):
        def extra(root):
            (root / "clusters/prod-a/deep.yaml").write_text("[" * 20000 + "]" * 20000, encoding="utf-8")

        rc, located, stdout, err, _ = self.assemble_over(extra)
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "no candidate will carry a declaration: the checkout's indexes could not be built "
                                 "(RecursionError)\n")
        self.assertEqual(set(located.values()), {None})
        audit_report.check_assembled(str(self.dir / "findings.json"))

    def test_finish_dry_run_turns_an_assembled_location_into_the_manual_route_note(self):
        """End to end: `assemble --workspace`, then a real `finish --assembled --dry-run`
        reading the document from disk, as the parent runs it."""
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        _, out, _, err = self.assemble_ws([(name, a)], self.gitops_checkout())
        noted = []
        real = audit_report.disclose_manual_routes_and_log

        def spy(findings, *args, **kwargs):
            real(findings, *args, **kwargs)
            noted.extend(findings)

        argv = ["finish", "--audit", AUDIT, "--findings-file", str(out), "--assembled", "--dry-run",
                "--no-collector-manifest", "the records route"]
        with mock.patch.object(audit_report, "disclose_manual_routes_and_log", side_effect=spy), contextlib.chdir(self.dir):
            rc, stdout, err = self.run_cmd(argv)
        self.assertEqual(rc, 0, err)
        [published] = noted
        self.assertNotIn(audit_report.LOCATION_KEY, published)
        self.assertEqual(published["remediation"]["note"], (
            "Apply a default-deny NetworkPolicy.\n\n"
            "_(Declared in this repository at `clusters/prod-a/apps/payments/deploy.yaml`. "
            "Make the change in the repository, not on the live object.)_"))
        self.assertIn(f"DRY RUN: {published['id']}: its manual remediation now names where the fix belongs", err)
        self.assertNotIn(audit_report.LOCATION_KEY, stdout)

    def test_assemble_from_a_manifest_with_a_workspace_writes_the_locations_too(self):
        path, name = self.manifest_file()
        checkout = git_checkout(self.dir / "gitops-manifest", {"clusters/prod-us-east/payments/deploy.yaml": (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n  namespace: payments\n")})
        out = self.dir / "findings.json"
        rc, stdout, err = self.run_cmd(["assemble", "--audit", AUDIT, "--manifest-file", str(path),
                                        "--workspace", str(checkout), "--out", str(out)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(stdout, "")
        self.assertEqual(self.located(out), {f"Namespace/payments@{name}": {
            "namespace_directory": {"path": "clusters/prod-us-east/payments", "source": "sibling"}}})
        audit_report.check_assembled(str(out))

    def test_the_digest_covers_the_locations(self):
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        _, out, _, _ = self.assemble_ws([(name, a)], self.gitops_checkout())
        args = argparse.Namespace(findings_file=str(out), assembled=True, dry_run=True, store_only=False, scheduled=False, no_promote=False)
        sentinel = RuntimeError("reached load_findings")
        with mock.patch.object(audit_report, "run_started_iso", return_value=None), \
                mock.patch.object(audit_report, "load_findings", side_effect=sentinel):
            with self.assertRaises(RuntimeError) as caught:
                audit_report._finish(args, AUDIT)
            self.assertIs(caught.exception, sentinel)
            # A location edited after assemble is refused like any other edit.
            out.write_text(out.read_text().replace("deploy.yaml", "other.yaml"), encoding="utf-8")
            with self.assertRaisesRegex(audit_report.ValidationError, "changed after `assemble` or `fill`"):
                audit_report._finish(args, AUDIT)

    def test_finish_takes_the_locations_off_an_assembled_document_only(self):
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [self.workload_finding(name)])
        _, out, _, _ = self.assemble_ws([(name, a)], self.gitops_checkout())
        sentinel = RuntimeError("after the locations were taken")
        real_take = audit_report.take_assembled_locations
        for assembled in (True, False):
            with self.subTest(assembled=assembled):
                loaded = json.loads(out.read_text())
                args = argparse.Namespace(findings_file=str(out), assembled=assembled, dry_run=True, store_only=False,
                                          scheduled=False, no_promote=False)
                returned = []

                def take(findings, *, assembled):
                    returned.append(real_take(findings, assembled=assembled))
                    return returned[-1]

                with mock.patch.object(audit_report, "run_started_iso", return_value=None), \
                        mock.patch.object(audit_report, "load_findings", return_value=loaded), \
                        mock.patch.object(audit_report, "take_assembled_locations", side_effect=take), \
                        mock.patch.object(audit_report, "findings_predate_run", side_effect=sentinel):
                    with self.assertRaises(RuntimeError):
                        audit_report._finish(args, AUDIT)
                self.assertNotIn(audit_report.LOCATION_KEY, loaded["findings"][0])
                [taken] = returned
                if assembled:
                    fid = audit_report.derive_finding_id(loaded["findings"][0])
                    self.assertEqual(taken[fid]["declaration"]["path"], "clusters/prod-a/apps/payments/deploy.yaml")
                else:
                    self.assertEqual(taken, {})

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

    def test_assemble_fill_and_finish_assembled_run_end_to_end(self):
        # The persona's route with no collector manifest: children's records,
        # `assemble`, `fill`, then `finish --assembled --no-collector-manifest`,
        # run as the script itself in a dry run that reaches no cluster or forge.
        name = "acme-prod/us-east1/prod-a"
        a = self.child_result(name, [finding(name, recommendation=False)])
        rc, out, err = self.assemble([(name, a)])
        self.assertEqual(rc, 0, err)
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        self.assertEqual(self.fill(out, fid)[0], 0)
        state_dir = self.dir / "state"
        state_dir.mkdir()
        # The guards reach the child only through the environment install()
        # writes (a stand-in kubectl first on PATH, KUBECONFIG, credentials),
        # so the child's env is built after it.
        guards = [no_live_kubectl.install(), no_live_google_auth.install()]
        try:
            env = {**os.environ, "CREDENTIAL_PROXY_URL": "", "FLEET_AUDIT_REPORT_STORE": "",
                   no_live_kubectl.STATE_PATH_ENV: str(state_dir / gitops_workspace.MANAGED_REPOS_KEY),
                   "FLEET_AUDIT_SCRATCH_DIR": str(self.dir / "scratch"), "FLEET_AUDIT_GITOPS_ROOT": str(self.dir / "gitops"),
                   "FLEET_AUDIT_REPORTS_DIR": str(self.dir / "reports")}
            proc = subprocess.run([sys.executable, str(Path(audit_report.__file__).resolve()), "finish", "--audit", AUDIT,
                                   "--findings-file", str(out), "--assembled", "--dry-run",
                                   "--no-collector-manifest", "the children recorded what they read"],
                                  capture_output=True, text=True, env=env)
        finally:
            for guard in reversed(guards):
                guard.uninstall()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # The ledger names the assembled finding (withheld here: the fixture
        # records no declared-intent search) and the waiver's reason.
        self.assertIn("`netpol-missing` on `Namespace/payments` in `acme-prod/us-east1/prod-a`", proc.stdout)
        self.assertIn("the collector manifest was waived — the children recorded what they read", proc.stdout)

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

    def test_a_malformed_record_is_refused_and_the_other_clusters_assemble(self):
        # A digest-valid record whose fields have the wrong types (written by
        # hand, not by `record --seal`) costs its own cluster, never the run.
        good = "acme-prod/us-east1/prod-a"
        good_result = self.child_result(good, [finding(good)])
        for tag, bad, mutate in (
            ("checks-run-not-a-list", "acme-prod/us-east1/prod-b", lambda body, name: body["clusters"][0].update(checks_run=1)),
            ("name-not-a-string", "acme-prod/us-east1/prod-c", lambda body, name: body["clusters"][0].update(name=[name])),
            ("finding-cluster-a-list", "acme-prod/us-east1/prod-d",
             lambda body, name: body["findings"].append(finding(name) | {"cluster": [name]})),
        ):
            with self.subTest(tag):
                body = audit_report.empty_record(AUDIT)
                body["clusters"].append(scope(bad))
                mutate(body, bad)
                saved = self.dir / f"{tag}.txt"
                saved.write_text(audit_report.RECORD_PREFIX + audit_report._record_canonical({**body, "digest": audit_report._record_digest(body)}))
                (self.dir / "findings.json").unlink(missing_ok=True)
                rc, out, err = self.assemble([(good, good_result), (bad, saved)])
                self.assertEqual(rc, 0, err)
                document = json.loads(out.read_text())
                self.assertEqual([c["name"] for c in document["scope"]["clusters"]], [good])
                self.assertEqual(len(document["findings"]), 1)
                self.assertIn({"cluster": bad, "reason": audit_report.RECORD_MISSING_REASON}, document["scope"]["skipped"])
                self.assertIn(f"{saved}: the record is refused", err)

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

    def test_a_finding_for_another_cluster_is_refused_at_record_time(self):
        path = self.dir / "rec.json"
        self.assertEqual(self.record(path, "scope", scope("acme-prod/us-east1/prod-a"))[0], 0)
        rc, _, err = self.record(path, "finding", finding("acme-prod/us-east1/prod-b"))
        self.assertEqual(rc, 2)
        self.assertIn("has no scope entry in this record", err)
        self.assertEqual(audit_report.load_record_file(str(path), AUDIT)["findings"], [])

    def test_a_hand_sealed_record_with_a_siblings_finding_is_refused_at_assemble(self):
        # Sealed by hand around `record`'s check: assemble validates it again.
        body = audit_report.empty_record(AUDIT)
        body["clusters"].append(scope("acme-prod/us-east1/prod-a"))
        body["findings"].append(finding("acme-prod/us-east1/prod-b"))
        saved = self.dir / "forged.txt"
        saved.write_text(audit_report.seal_record(body), encoding="utf-8")
        b = self.child_result("acme-prod/us-east1/prod-b")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", saved), ("acme-prod/us-east1/prod-b", b)])
        self.assertEqual(rc, 0, err)
        self.assertIn("has no scope entry in this record", err)
        self.assertEqual(json.loads(out.read_text())["findings"], [])

    # assemble --listing-unavailable

    def test_listing_unavailable_alone_names_the_gap_per_project(self):
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out),
                                   "--listing-unavailable", "acme-prod", "--listing-unavailable", "acme-dev", "--listing-unavailable", "acme-prod"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["project/acme-prod", "project/acme-dev"])
        for entry in document["scope"]["clusters"]:
            self.assertEqual(entry["limitations"], audit_report.CLUSTER_LISTING_UNAVAILABLE)
        audit_report.validate_findings(document, AUDIT)
        gaps = audit_report.coverage_gaps(document)
        self.assertTrue(all(audit_report.CLUSTER_LISTING_UNAVAILABLE in g for g in gaps), gaps)

    def test_listing_unavailable_beside_the_records_keeps_both(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out),
                                   "--record-file", f"acme-prod/us-east1/prod-a={a}", "--listing-unavailable", "acme-dev"])
        self.assertEqual(rc, 0, err)
        names = [c["name"] for c in json.loads(out.read_text())["scope"]["clusters"]]
        self.assertEqual(names, ["acme-prod/us-east1/prod-a", "project/acme-dev"])

    def test_listing_unavailable_for_a_project_already_skipped_adds_no_second_entry(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        own = self.dir / "own.json"
        self.record(own, "skipped", {"cluster": "project/acme-dev", "reason": "its project's listing failed: PERMISSION_DENIED"})
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out), "--own-records", str(own),
                                   "--record-file", f"acme-prod/us-east1/prod-a={a}", "--listing-unavailable", "acme-dev"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["acme-prod/us-east1/prod-a"])
        self.assertEqual([s["cluster"] for s in document["scope"]["skipped"]], ["project/acme-dev"])

    def test_the_folded_count_rides_on_a_skipped_project_when_every_listed_one_is_skipped(self):
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        own = self.dir / "own.json"
        self.record(own, "skipped", {"cluster": "project/acme-dev", "reason": "its project's listing failed: PERMISSION_DENIED"})
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out), "--own-records", str(own),
                                   "--record-file", f"acme-prod/us-east1/prod-a={a}",
                                   "--listing-unavailable", "acme-dev", "--listing-unavailable-more", "7"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["acme-prod/us-east1/prod-a"])
        (skipped,) = document["scope"]["skipped"]
        self.assertTrue(skipped["reason"].startswith("its project's listing failed: PERMISSION_DENIED"), skipped["reason"])
        self.assertIn("plus 7 more projects not listed by name", skipped["reason"])
        self.assertTrue(any("plus 7 more projects" in g for g in audit_report.coverage_gaps(document)),
                        audit_report.coverage_gaps(document))

    def test_the_folded_count_goes_on_the_first_entry_added_when_an_earlier_project_is_skipped(self):
        own = self.dir / "own.json"
        self.record(own, "skipped", {"cluster": "project/acme-dev", "reason": "its project's listing failed: PERMISSION_DENIED"})
        a = self.child_result("acme-prod/us-east1/prod-a", [finding("acme-prod/us-east1/prod-a")])
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out), "--own-records", str(own),
                                   "--record-file", f"acme-prod/us-east1/prod-a={a}", "--listing-unavailable", "acme-dev",
                                   "--listing-unavailable", "acme-ops", "--listing-unavailable-more", "unknown"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        added = [c for c in document["scope"]["clusters"] if c["name"] == "project/acme-ops"]
        self.assertEqual(len(added), 1)
        self.assertIn("plus an unknown number of more projects", added[0]["limitations"])
        self.assertNotIn("more projects", document["scope"]["skipped"][0]["reason"])

    def test_the_folded_count_rides_on_a_scope_entry_when_every_listed_project_already_has_one(self):
        path, _ = self.manifest_file()
        manifest = json.loads(path.read_text())
        manifest["clusters"].append({
            "name": "project/acme-dev", "outcome": "collected", "candidates": [],
            "commands": [{"check": c, "command": f"kubectl get {c} -A -o json", "rc": 0} for c in audit_report.audit_checks(AUDIT)],
        })
        path.write_text(json.dumps(manifest), encoding="utf-8")
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--manifest-file", str(path), "--out", str(out),
                                   "--listing-unavailable", "acme-dev", "--listing-unavailable-more", "7"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        entries = [c for c in document["scope"]["clusters"] if c["name"] == "project/acme-dev"]
        self.assertEqual(len(entries), 1)
        self.assertIn("plus 7 more projects not listed by name", entries[0]["limitations"])

    def test_listing_unavailable_for_a_project_the_manifest_gate_failed_adds_no_second_entry(self):
        path, _ = self.manifest_file()
        manifest = json.loads(path.read_text())
        manifest["clusters"].append({"name": "project/acme-dev", "outcome": "gate-failed", "error": "clusters list failed: PERMISSION_DENIED"})
        path.write_text(json.dumps(manifest), encoding="utf-8")
        out = self.dir / "findings.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--manifest-file", str(path), "--out", str(out),
                                   "--listing-unavailable", "acme-dev"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out.read_text())
        names = [c["name"] for c in document["scope"]["clusters"]] + [s["cluster"] for s in document["scope"].get("skipped") or []]
        self.assertEqual(names.count("project/acme-dev"), 1, names)

    def test_the_folded_count_is_a_plain_positive_number_or_unknown(self):
        for more in ("0", "00005", "²", "١", "-3", "12345678901", "1" * 5000):
            with self.subTest(more=more[:12]):
                rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "f.json"),
                                           "--listing-unavailable", "acme-prod", "--listing-unavailable-more", more])
                self.assertEqual(rc, 2, err)
                self.assertIn("--listing-unavailable-more takes a positive count", err)

    def test_the_folded_projects_are_counted_in_the_gap(self):
        for more, want in (("40", "plus 40 more projects not listed by name"), ("unknown", "plus an unknown number of more projects")):
            with self.subTest(more):
                out = self.dir / f"f-{more}.json"
                rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out), "--listing-unavailable", "acme-prod",
                                           "--listing-unavailable", "acme-dev", "--listing-unavailable-more", more])
                self.assertEqual(rc, 0, err)
                entries = json.loads(out.read_text())["scope"]["clusters"]
                self.assertIn(want, entries[0]["limitations"])
                self.assertNotIn("more projects", entries[1]["limitations"])
        for argv, want in ((["--listing-unavailable-more", "3"], "only beside --listing-unavailable"),
                           (["--listing-unavailable", "acme-prod", "--listing-unavailable-more", "0"], "a positive count")):
            rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "x.json"), *argv])
            self.assertEqual(rc, 2)
            self.assertIn(want, err)

    def test_listing_unavailable_takes_only_a_project_id(self):
        rc, out, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "ok.json"), "--listing-unavailable", "example.com:acme-prod"])
        self.assertEqual(rc, 0, err)
        for bad in ("Acme", "acme/us-east1/prod", "x", "acme prod", ":acme-prod"):
            with self.subTest(bad):
                rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "f.json"), "--listing-unavailable", bad])
                self.assertEqual(rc, 2)
                self.assertIn("--listing-unavailable takes a project id", err)

    def test_assemble_with_no_source_is_refused(self):
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "f.json")])
        self.assertEqual(rc, 2)
        self.assertIn("give --record-file pairs, --manifest-file, or --listing-unavailable", err)

    # record --from-manifest

    def child_manifest(self, name="acme-prod/us-east1/prod-a", candidates=None, not_applicable=(), outcome="collected", **extra):
        """A one-cluster collection's manifest: the delegated cluster, and its
        project's other cluster as not read, as collect.py --cluster lists it."""
        entry = {"name": name, "outcome": outcome}
        if outcome == "collected":
            entry["commands"] = [
                {"check": c, "command": f"kubectl get {c} -A -o json", "rc": 0}
                for c in audit_report.audit_checks(AUDIT) if c not in not_applicable
            ]
            entry["candidates"] = [] if candidates is None else candidates
            if not_applicable:
                entry["checks_not_applicable"] = [{"check": c, "reason": "no such objects on an Autopilot cluster"} for c in not_applicable]
        else:
            entry["error"] = "API server unreachable"
        manifest = {"version": 1, "audit": AUDIT,
                    "clusters": [entry, {"name": "acme-prod/us-east1/prod-other", "outcome": "not-read", "error": "not read here"}],
                    **extra}
        path = self.dir / f"manifest-{name.replace('/', '_')}.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path

    def from_manifest(self, rec, manifest, cluster="acme-prod/us-east1/prod-a"):
        return self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--from-manifest", str(manifest), "--cluster", cluster])

    def seal(self, rec):
        rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--seal"])
        self.assertEqual(rc, 0, err)
        return out

    def test_from_manifest_records_the_clusters_findings_for_the_parent_to_fill(self):
        name = "acme-prod/us-east1/prod-a"
        cand = {"check": "netpol-missing", "cluster": name, "namespace": "payments", "object": "Namespace/payments",
                "severity": "critical", "excerpt": "zero NetworkPolicies in payments",
                "impact": "All pod-to-pod traffic in payments is unrestricted."}
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(candidates=[cand]))
        self.assertEqual(rc, 0, err)
        record = audit_report.load_record_file(str(rec), AUDIT)
        # The delegated cluster alone: the project's other, not read here, is left out.
        self.assertEqual([c["name"] for c in record["clusters"]], [name])
        self.assertEqual(record["skipped"], [])
        self.assertEqual([f["object"] for f in record["findings"]], ["Namespace/payments"])
        # Compacted: the empty recommendation is restored when it is read.
        self.assertNotIn("recommendation", record["findings"][0])
        self.assertEqual(audit_report._record_as_document(record)["findings"][0]["recommendation"], audit_report.DRAFT_RECOMMENDATION)
        # Sealed, assembled and filled, it finishes.
        saved = self.dir / "result.txt"
        saved.write_text("Collected.\n" + self.seal(rec), encoding="utf-8")
        rc, out, err = self.assemble([(name, saved)])
        self.assertEqual(rc, 0, err)
        fid = audit_report._shorten_id(audit_report.derive_finding_id(json.loads(out.read_text())["findings"][0]))
        self.assertEqual(self.fill(out, fid)[0], 0)
        audit_report.validate_findings(json.loads(out.read_text()), AUDIT)
        audit_report.check_assembled(str(out))

    def test_a_compacted_record_assembles_to_the_draft_of_the_same_manifest(self):
        # Lossless: assembled from the child's compact record, the document's
        # scope and findings are what `draft` makes of the same collection.
        name = "acme-prod/us-east1/prod-a"
        cands = self.candidates(3) + self.candidates(2, "wildcard-rbac", "major")
        cands[0]["command"] = "kubectl get namespaces -o json"
        manifest = self.child_manifest(candidates=cands)
        rec = self.dir / "rec.json"
        self.assertEqual(self.from_manifest(rec, manifest)[0], 0)
        compact = audit_report.load_record_file(str(rec), AUDIT)
        self.assertTrue(all("title" not in f and "id" not in f for f in compact["findings"]))
        self.assertEqual(sum("command" in f["evidence"] for f in compact["findings"]), 1)
        saved = self.dir / "result.txt"
        saved.write_text(self.seal(rec), encoding="utf-8")
        rc, out, err = self.assemble([(name, saved)])
        self.assertEqual(rc, 0, err)
        assembled = json.loads(out.read_text())
        entry = next(e for e in json.loads(manifest.read_text())["clusters"] if e["name"] == name)
        drafted = audit_report.draft_findings({"version": 1, "audit": AUDIT, "clusters": [entry]}, AUDIT)
        by_id = lambda fs: sorted(fs, key=lambda f: f["id"])
        self.assertEqual(by_id(assembled["findings"]), by_id(drafted["findings"]))
        self.assertEqual(assembled["scope"]["clusters"], drafted["scope"]["clusters"])

    def test_the_seal_covers_the_compact_form(self):
        # An edit to a compacted record after the seal (here, restoring a
        # different command than the scope's) fails its digest.
        rec = self.dir / "rec.json"
        self.assertEqual(self.from_manifest(rec, self.child_manifest(candidates=self.candidates(2)))[0], 0)
        line = self.seal(rec).strip()
        body = json.loads(line[len(audit_report.RECORD_PREFIX):])
        body["findings"][0]["evidence"]["command"] = "kubectl get secrets -A -o yaml"
        forged = audit_report.RECORD_PREFIX + audit_report._record_canonical(body)
        record, reason = audit_report.parse_record(forged, AUDIT)
        self.assertIsNone(record)
        self.assertIn("digest", reason)

    def test_a_supplied_id_that_differs_from_the_derived_one_is_refused(self):
        name = "acme-prod/us-east1/prod-a"
        path = self.dir / "rec.json"
        self.assertEqual(self.record(path, "scope", scope(name))[0], 0)
        good = dict(finding(name), id=f"netpol-missing.{name}.payments.Namespace/payments")
        self.assertEqual(self.record(path, "finding", good)[0], 0)
        bad = dict(finding(name, ns="web"), id=f"netpol-missing.{name}.payments.Namespace/payments")
        rc, _, err = self.record(path, "finding", bad)
        self.assertEqual(rc, 2)
        self.assertIn("is not the one its check, cluster, namespace and object derive", err)
        # Sealed by hand around `record`'s check, assemble refuses it too.
        body = audit_report.empty_record(AUDIT)
        body["clusters"].append(scope(name))
        body["findings"].append(bad)
        saved = self.dir / "forged.txt"
        saved.write_text(audit_report.seal_record(body), encoding="utf-8")
        rc, out, err = self.assemble([(name, saved)])
        self.assertIn("is not the one its check", err)

    def test_from_manifest_on_a_clean_cluster_records_its_scope_and_no_finding(self):
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest())
        self.assertEqual(rc, 0, err)
        record = audit_report.load_record_file(str(rec), AUDIT)
        self.assertEqual(len(record["clusters"]), 1)
        self.assertEqual(record["findings"], [])
        self.assertEqual(sorted(c["check"] for c in record["clusters"][0]["checks_run"]), sorted(audit_report.audit_checks(AUDIT)))
        self.assertTrue(self.seal(rec).startswith(audit_report.RECORD_PREFIX))

    def test_from_manifest_keeps_the_checks_found_not_applicable(self):
        na = list(audit_report.audit_checks(AUDIT))[:2]
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(not_applicable=na))
        self.assertEqual(rc, 0, err)
        entry = audit_report.load_record_file(str(rec), AUDIT)["clusters"][0]
        self.assertEqual([e["check"] for e in entry["checks_not_applicable"]], na)
        self.assertFalse(set(na) & {c["check"] for c in entry["checks_run"]})
        self.seal(rec)

    def test_from_manifest_on_a_cluster_not_collected_records_it_skipped(self):
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(outcome="gate-failed"))
        self.assertEqual(rc, 0, err)
        record = audit_report.load_record_file(str(rec), AUDIT)
        self.assertEqual(record["skipped"], [{"cluster": "acme-prod/us-east1/prod-a", "reason": "API server unreachable"}])
        self.seal(rec)

    def test_from_manifest_refuses_a_mis_shaped_manifest(self):
        good = self.child_manifest()
        cases = {
            "not JSON": ("{not json", "is not valid JSON"),
            "a findings document": (json.dumps({"audit": AUDIT, "scope": {"clusters": []}, "findings": []}), "is a findings document"),
            "another audit's": (json.dumps({**json.loads(good.read_text()), "audit": "obtainability-audit"}), "was written for audit 'obtainability-audit'"),
            "clusters not a list": (json.dumps({"audit": AUDIT, "clusters": {"x": 1}}), "`clusters` must be a list"),
            "a scoped run's": (json.dumps({**json.loads(good.read_text()), "scoped": True}), "carries scoped: true"),
        }
        for label, (text, want) in cases.items():
            with self.subTest(label):
                bad = self.dir / "bad.json"
                bad.write_text(text, encoding="utf-8")
                rec = self.dir / f"rec-{label.replace(' ', '-')}.json"
                rc, _, err = self.from_manifest(rec, bad)
                self.assertEqual(rc, 2)
                self.assertIn(want, err)
                self.assertFalse(rec.exists())

    def test_from_manifest_refuses_a_manifest_without_the_delegated_cluster(self):
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(), cluster="acme-prod/us-east1/prod-b")
        self.assertEqual(rc, 2)
        self.assertIn("holds no entries for 'acme-prod/us-east1/prod-b'", err)
        # Two entries for it, as a hand-edited manifest might hold: refused too.
        path = self.child_manifest()
        manifest = json.loads(path.read_text())
        manifest["clusters"].append(dict(manifest["clusters"][0]))
        path.write_text(json.dumps(manifest), encoding="utf-8")
        rc, _, err = self.from_manifest(rec, path)
        self.assertEqual(rc, 2)
        self.assertIn("holds 2 entries", err)

    def test_from_manifest_refuses_a_candidate_on_another_cluster(self):
        # An edited candidate naming a sibling's cluster: validation binds
        # each finding to the record's scope entry.
        cand = {"check": "netpol-missing", "cluster": "acme-prod/us-east1/prod-b", "namespace": "payments",
                "object": "Namespace/payments", "severity": "critical", "excerpt": "zero NetworkPolicies",
                "impact": "All pod-to-pod traffic in payments is unrestricted."}
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(candidates=[cand]))
        self.assertEqual(rc, 2, err)
        self.assertFalse(rec.exists())

    def candidates(self, n, check="netpol-missing", severity="minor", excerpt_len=250):
        name = "acme-prod/us-east1/prod-a"
        return [{"check": check, "cluster": name, "namespace": f"ns-{check}-{i}", "object": f"Namespace/ns-{check}-{i}",
                 "severity": severity, "excerpt": "e" * excerpt_len, "impact": "i" * 150} for i in range(n)]

    def left_out_by_severity(self, entry):
        """The per-severity counts the left-out line names, e.g. {"critical": 2, "minor": 30}."""
        import re
        m = re.search(r"(?:^|; )([^;]*?) findings were left out", entry.get("limitations", ""))
        if not m:
            return {}
        return {sev: int(n) for n, sev in re.findall(r"(\d+) ([a-z]+)", m.group(1))}

    def left_out_count(self, entry):
        return sum(self.left_out_by_severity(entry).values())

    def test_a_busy_cluster_seals_its_most_severe_findings_and_counts_the_rest(self):
        # Counts scale with the cap, so the minor ones always overflow it.
        k = audit_report.RECORD_MAX_BYTES // (24 * 1024)
        cands = self.candidates(30 * k, "netpol-missing", "minor") + self.candidates(10 * k, "cluster-admin-binding", "critical")
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(candidates=cands))
        self.assertEqual(rc, 0, err)
        record = audit_report.load_record_file(str(rec), AUDIT)
        line = self.seal(rec)
        self.assertLessEqual(len(line.strip().encode()), audit_report.RECORD_MAX_BYTES)
        kept = [f["check"] for f in record["findings"]]
        # Every critical one is kept; the minor ones fill what is left.
        self.assertEqual(kept.count("cluster-admin-binding"), 10 * k)
        entry = record["clusters"][0]
        self.assertEqual(len(kept) + self.left_out_count(entry), 40 * k)
        # Only minor ones were left out, and the severity counts add up per severity.
        kept_minor = sum(1 for f in record["findings"] if f["severity"] == "minor")
        self.assertEqual(self.left_out_by_severity(entry), {"minor": 30 * k - kept_minor})
        self.assertIn("by check: netpol-missing", entry["limitations"])
        # finish reads the count as a coverage gap.
        document = {"audit": AUDIT, "scope": {"clusters": record["clusters"], "skipped": []}, "findings": record["findings"]}
        self.assertTrue(any("left out of this cluster's findings record" in g
                            for g in audit_report.coverage_gaps(audit_report._with_pending_recommendations(document))))

    def test_a_left_out_note_past_its_reserve_drops_kept_findings_and_counts_them(self):
        # A note longer than the room reserved for it pushes the record over
        # the cap: the least severe kept ones go too, and the note's count
        # includes them.
        k = audit_report.RECORD_MAX_BYTES // (24 * 1024)
        cands = self.candidates(30 * k, "netpol-missing", "minor") + self.candidates(10 * k, "cluster-admin-binding", "critical")
        manifest = json.loads(self.child_manifest(candidates=cands).read_text())
        name = "acme-prod/us-east1/prod-a"
        long_note = audit_report.RECORD_LEFT_OUT_TEXT + " " + "n" * (audit_report.RECORD_LEFT_OUT_RESERVE + 1024)
        with mock.patch.object(audit_report, "RECORD_LEFT_OUT_TEXT", long_note):
            record = audit_report.record_from_manifest(audit_report.empty_record(AUDIT), manifest, name, AUDIT)
        self.assertLessEqual(audit_report._sealed_size(record), audit_report.RECORD_MAX_BYTES)
        audit_report.seal_record(record)
        entry = record["clusters"][0]
        self.assertEqual(len(record["findings"]) + self.left_out_count(entry), 40 * k)
        kept_minor = sum(1 for f in record["findings"] if f["severity"] == "minor")
        self.assertEqual(self.left_out_by_severity(entry), {"minor": 30 * k - kept_minor})
        # The overflow cost kept findings, beyond what the reserved budget left out.
        reserved = audit_report.record_from_manifest(audit_report.empty_record(AUDIT), manifest, name, AUDIT)
        self.assertLess(len(record["findings"]), len(reserved["findings"]))

    def test_the_collection_stamp_counts_while_the_record_is_packed(self):
        # The collecting seal's stamp is part of the sealed record, so a record
        # packed to the cap without it would be refused once stamped: the
        # packer counts it and leaves a finding out instead.
        name = "acme-prod/us-east1/prod-a"
        manifest = json.loads(self.child_manifest(candidates=self.candidates(3)).read_text())
        stamp = {"collected_by": "record --collect", "collected_at": "2026-12-22T00:00:00Z"}
        whole = {**audit_report.record_from_manifest(audit_report.empty_record(AUDIT), manifest, name, AUDIT), **stamp}
        cap = audit_report._sealed_size(whole) - 5
        out = self.dir / "rec.json"
        args = argparse.Namespace(file=str(out), cluster=name)
        with mock.patch.object(audit_report, "RECORD_MAX_BYTES", cap), \
                mock.patch.object(audit_report, "RECORD_LEFT_OUT_RESERVE", 0), \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            audit_report._seal_from_manifest(args, AUDIT, manifest, collected_at=stamp["collected_at"])
            line = printed.getvalue().strip()
            self.assertTrue(line, "no record was printed")
        # The printed, text-route record is the one packed to RECORD_MAX_BYTES;
        # the file holds the whole record at the artifact cap (#9795).
        body = audit_report.parse_record(line, AUDIT)[0]
        self.assertEqual(body["collected_by"], "record --collect")
        self.assertEqual(len(body["findings"]) + self.left_out_count(body["clusters"][0]), 3)
        self.assertLess(len(body["findings"]), 3)

    def test_a_stamped_record_at_the_cap_seals_whole_and_one_byte_over_is_packed(self):
        name = "acme-prod/us-east1/prod-a"
        manifest = json.loads(self.child_manifest(candidates=self.candidates(3)).read_text())
        stamp = {"collected_by": "record --collect", "collected_at": "2026-12-22T00:00:00Z"}
        whole = {**audit_report.record_from_manifest(audit_report.empty_record(AUDIT), manifest, name, AUDIT), **stamp}
        at_cap = audit_report._sealed_size(whole)
        for cap, kept_all in ((at_cap, True), (at_cap - 1, False)):
            with self.subTest(cap=cap - at_cap):
                out = self.dir / f"rec{cap}.json"
                args = argparse.Namespace(file=str(out), cluster=name)
                with mock.patch.object(audit_report, "RECORD_MAX_BYTES", cap), \
                        mock.patch.object(audit_report, "RECORD_LEFT_OUT_RESERVE", 0), \
                        contextlib.redirect_stdout(io.StringIO()) as printed:
                    audit_report._seal_from_manifest(args, AUDIT, manifest, collected_at=stamp["collected_at"])
                self.assertTrue(printed.getvalue().strip(), "no record was printed")
                # The printed, text-route record is the one packed to the cap (#9795).
                body = audit_report.parse_record(printed.getvalue(), AUDIT, cap)[0]
                self.assertLessEqual(audit_report._sealed_size(body), cap)
                self.assertEqual(len(body["findings"]) == 3, kept_all)
                self.assertEqual(len(body["findings"]) + self.left_out_count(body["clusters"][0]), 3)

    def test_a_scope_entry_that_cant_carry_its_left_out_count_is_refused(self):
        # Nothing kept and the count still doesn't fit: refused with a reason,
        # never looped and never sealed without the count.
        name = "acme-prod/us-east1/prod-a"
        bare = audit_report.record_from_manifest(audit_report.empty_record(AUDIT), json.loads(self.child_manifest().read_text()), name, AUDIT)
        manifest = json.loads(self.child_manifest(candidates=self.candidates(3)).read_text())
        cap = audit_report._sealed_size(bare) + 8
        with mock.patch.object(audit_report, "RECORD_MAX_BYTES", cap), \
                mock.patch.object(audit_report, "RECORD_LEFT_OUT_RESERVE", 0):
            with self.assertRaisesRegex(audit_report.ValidationError, "count of its findings left out are over"):
                audit_report.record_from_manifest(audit_report.empty_record(AUDIT), manifest, name, AUDIT)

    def test_an_oversized_impact_is_cut_before_a_short_excerpt(self):
        name = "acme-prod/us-east1/prod-a"
        item = finding(name, recommendation=False)
        item["evidence"]["excerpt"] = "short evidence line"
        item["impact"] = "i" * (audit_report.RECORD_ITEM_MAX_BYTES + 1024)
        fitted = audit_report._fit_item(item)
        self.assertEqual(fitted["evidence"]["excerpt"], "short evidence line")
        self.assertTrue(fitted["impact"].endswith(audit_report.RECORD_CUT_MARK))
        self.assertLessEqual(audit_report._item_size(fitted), audit_report.RECORD_ITEM_MAX_BYTES)
        # An oversized excerpt is still the one cut when it is the longer.
        item["evidence"]["excerpt"], item["impact"] = item["impact"], "short impact"
        fitted = audit_report._fit_item(item)
        self.assertEqual(fitted["impact"], "short impact")
        self.assertTrue(fitted["evidence"]["excerpt"].endswith(audit_report.RECORD_CUT_MARK))

    def test_hundreds_of_resources_on_one_check_still_seal_and_are_all_counted(self):
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(candidates=self.candidates(500)))
        self.assertEqual(rc, 0, err)
        record = audit_report.load_record_file(str(rec), AUDIT)
        self.seal(rec)
        self.assertGreater(len(record["findings"]), 0)
        self.assertEqual(len(record["findings"]) + self.left_out_count(record["clusters"][0]), 500)
        self.assertEqual(list(self.left_out_by_severity(record["clusters"][0])), ["minor"])

    def test_the_left_out_line_names_each_severity_in_order(self):
        k = audit_report.RECORD_MAX_BYTES // (24 * 1024)
        cands = (self.candidates(60 * k, "cluster-admin-binding", "critical") + self.candidates(60 * k, "wildcard-rbac", "major")
                 + self.candidates(60 * k, "netpol-missing", "minor"))
        rec = self.dir / "rec.json"
        self.assertEqual(self.from_manifest(rec, self.child_manifest(candidates=cands))[0], 0)
        record = audit_report.load_record_file(str(rec), AUDIT)
        entry = record["clusters"][0]
        counts = self.left_out_by_severity(entry)
        for sev in ("critical", "major", "minor"):
            kept = sum(1 for f in record["findings"] if f["severity"] == sev)
            self.assertEqual(kept + counts.get(sev, 0), 60 * k, sev)
        self.assertRegex(entry["limitations"], r"\d+ critical, \d+ major and \d+ minor findings were left out")
        self.seal(rec)

    def test_a_candidate_over_the_item_cap_keeps_its_finding_with_the_excerpt_cut(self):
        # A long excerpt (cluster content an attacker may shape) can't take a
        # critical finding out of the record: the excerpt is cut and marked.
        big = self.candidates(1, check="cluster-admin-binding", severity="critical", excerpt_len=audit_report.RECORD_ITEM_MAX_BYTES * 2)
        big[0]["excerpt"] = "\u00e9" * audit_report.RECORD_ITEM_MAX_BYTES
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(candidates=big + self.candidates(2, "wildcard-rbac")))
        self.assertEqual(rc, 0, err)
        record = audit_report.load_record_file(str(rec), AUDIT)
        self.assertEqual(sorted(f["check"] for f in record["findings"]), ["cluster-admin-binding", "wildcard-rbac", "wildcard-rbac"])
        kept = next(f for f in record["findings"] if f["check"] == "cluster-admin-binding")
        self.assertTrue(kept["evidence"]["excerpt"].endswith(audit_report.RECORD_CUT_MARK))
        self.assertLessEqual(len(json.dumps(kept).encode()), audit_report.RECORD_ITEM_MAX_BYTES)
        self.assertEqual(self.left_out_count(record["clusters"][0]), 0)
        self.seal(rec)

    def test_an_over_cap_excerpt_is_redacted_before_it_is_cut(self):
        # A private key whose END line falls past the cut: redacted first, so
        # no fragment of the block survives the cut.
        key = "-----BEGIN PRIVATE KEY-----\n" + ("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 400) + "\n-----END PRIVATE KEY-----"
        big = self.candidates(1, severity="critical")
        big[0]["excerpt"] = key
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, self.child_manifest(candidates=big))
        self.assertEqual(rc, 0, err)
        excerpt = audit_report.load_record_file(str(rec), AUDIT)["findings"][0]["evidence"]["excerpt"]
        self.assertIn("redacted by audit_report.py", excerpt)
        self.assertNotIn("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", excerpt)

    # The one-command seal a cluster child runs, which the worker returns verbatim.

    def seal_from_manifest(self, rec, manifest, cluster="acme-prod/us-east1/prod-a"):
        return self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--from-manifest", str(manifest), "--cluster", cluster, "--seal"])

    def test_the_one_command_seal_drafts_creates_and_prints_the_record(self):
        rec = self.dir / "rec.json"
        manifest = self.child_manifest(candidates=self.candidates(3))
        rc, out, err = self.seal_from_manifest(rec, manifest)
        self.assertEqual(rc, 0, err)
        out = self.record_and_digest(out, rec)
        self.assertTrue(out.startswith(audit_report.RECORD_PREFIX))
        # The same record the two-step route seals.
        two = self.dir / "two.json"
        self.assertEqual(self.from_manifest(two, manifest)[0], 0)
        self.assertEqual(out, self.seal(two))
        self.assertEqual(oct(rec.stat().st_mode & 0o777), oct(0o600))
        # The parent takes it.
        saved = self.dir / "saved.txt"
        saved.write_text(out)
        rc, _, err = self.assemble([("acme-prod/us-east1/prod-a", saved)])
        self.assertEqual(rc, 0, err)

    def test_the_one_command_seal_refuses_a_file_already_there(self):
        manifest = self.child_manifest(candidates=self.candidates(1))
        planted = self.dir / "planted.json"
        planted.write_text(json.dumps(audit_report.empty_record(AUDIT)))
        rc, out, err = self.seal_from_manifest(planted, manifest)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("already exists", err)

    def test_the_one_command_seal_run_again_prints_its_record_again(self):
        # A model re-running the seal to see its output must not leave the
        # worker's last run with no record.
        manifest = self.child_manifest(candidates=self.candidates(2))
        rec = self.dir / "again.json"
        rc, first, err = self.seal_from_manifest(rec, manifest)
        self.assertEqual(rc, 0, err)
        rc, second, err = self.seal_from_manifest(rec, manifest)
        self.assertEqual(rc, 0, err)
        self.assertEqual(second, first)
        # From another manifest, the file is not this call's: refused.
        rc, out, err = self.seal_from_manifest(rec, self.child_manifest(candidates=self.candidates(3)))
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("already exists", err)

    def test_the_one_command_seal_refuses_a_symlink_and_writes_nothing_through_it(self):
        manifest = self.child_manifest(candidates=self.candidates(1))
        elsewhere = self.dir / "elsewhere.json"
        link = self.dir / "link.json"
        link.symlink_to(elsewhere)
        rc, out, err = self.seal_from_manifest(link, manifest)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertFalse(elsewhere.exists())
        # A dangling or live link alike.
        elsewhere.write_text("x")
        rc, _, _ = self.seal_from_manifest(link, manifest)
        self.assertNotEqual(rc, 0)
        self.assertEqual(elsewhere.read_text(), "x")

    def test_seal_takes_no_item_flag_beside_it(self):
        rc, _, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(self.dir / "r.json"), "--scope", "--seal"])
        self.assertNotEqual(rc, 0)
        self.assertIn("--seal prints the record", err)
        rc, _, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(self.dir / "r.json")])
        self.assertNotEqual(rc, 0)

    def test_a_credential_in_a_manifest_excerpt_is_redacted_before_the_seal(self):
        # A synthetic token in a collected excerpt and impact: masked in the
        # sealed line, so the child's own scrub has nothing left to change
        # and the seal still verifies at the parent.
        token = "ghp_" + "SYNTHETIC" + "0" * 31
        cands = self.candidates(1, severity="critical")
        cands[0]["excerpt"] = f"env GITHUB_TOKEN={token}"
        cands[0]["impact"] = f"the token {token} is readable"
        rc, out, err = self.seal_from_manifest(self.dir / "rec.json", self.child_manifest(candidates=cands))
        self.assertEqual(rc, 0, err)
        self.assertNotIn(token, out)
        self.assertIn("redacted by audit_report.py", out)
        saved = self.dir / "saved.txt"
        saved.write_text(out)
        rc, _, err = self.assemble([("acme-prod/us-east1/prod-a", saved)])
        self.assertEqual(rc, 0, err)
        document = json.loads((self.dir / "findings.json").read_text())
        self.assertEqual(len(document["findings"]), 1)

    def test_another_scripts_record_line_is_not_taken_as_this_ones(self):
        # A drift record (another allowlisted script's prefix) in a child's
        # saved result is not a findings record: the cluster is not inspected.
        saved = self.dir / "saved.txt"
        saved.write_text('FLEET_DRIFT_RECORD {"calls":"x","digest":"0"}\n')
        b = self.child_result("acme-prod/us-east1/prod-b")
        rc, out, err = self.assemble([("acme-prod/us-east1/prod-a", saved), ("acme-prod/us-east1/prod-b", b)])
        self.assertEqual(rc, 0, err)
        self.assertIn("carried no findings record", err)
        document = json.loads(out.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], ["acme-prod/us-east1/prod-b"])
        self.assertIn("acme-prod/us-east1/prod-a", [s["cluster"] for s in document["scope"]["skipped"]])

    def test_a_cluster_that_fits_carries_no_left_out_note(self):
        rec = self.dir / "rec.json"
        self.assertEqual(self.from_manifest(rec, self.child_manifest(candidates=self.candidates(5)))[0], 0)
        self.assertNotIn("left out", audit_report.load_record_file(str(rec), AUDIT)["clusters"][0].get("limitations", ""))

    def test_a_failed_project_listing_records_the_cluster_skipped_with_its_error(self):
        path = self.dir / "manifest.json"
        path.write_text(json.dumps({"version": 1, "audit": AUDIT, "clusters": [
            {"name": "project/acme-prod", "outcome": "gate-failed", "error": "permission denied listing clusters"}]}), encoding="utf-8")
        rec = self.dir / "rec.json"
        rc, _, err = self.from_manifest(rec, path)
        self.assertEqual(rc, 0, err)
        record = audit_report.load_record_file(str(rec), AUDIT)
        self.assertEqual(record["skipped"], [{"cluster": "acme-prod/us-east1/prod-a",
                                              "reason": "its project's listing failed: permission denied listing clusters"}])
        self.seal(rec)

    def test_from_manifest_needs_its_cluster(self):
        rc, _, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(self.dir / "r.json"), "--from-manifest", str(self.child_manifest())])
        self.assertEqual(rc, 2)
        self.assertIn("--from-manifest and --cluster go together", err)


    # assemble --manifest-out (#10252)

    def assemble_with_manifest(self, pairs, manifest_out=None):
        out = self.dir / "findings-m.json"
        manifest_out = manifest_out or self.dir / "manifest-out.json"
        argv = ["assemble", "--audit", AUDIT, "--out", str(out), "--manifest-out", str(manifest_out)]
        for name, f in pairs:
            argv += ["--record-file", f"{name}={f}"]
        rc, _, err = self.run_cmd(argv)
        return rc, out, manifest_out, err

    def sealed_result(self, name, candidates, tag, collect=True, manifest=None):
        """A child's saved result: by default the collecting seal's (stamped),
        else `--from-manifest`'s over the same collection (unstamped)."""
        rec = self.dir / f"rec-{tag}.json"
        manifest = manifest or self.child_manifest(name=name, candidates=candidates)
        if collect:
            _, patch = self.fake_collector(manifest)
            with patch:
                rc, out, err = self.collect_seal(rec, cluster=name)
        else:
            rc, out, err = self.seal_from_manifest(rec, manifest, cluster=name)
        self.assertEqual(rc, 0, err)
        saved = self.dir / f"saved-{tag}.txt"
        saved.write_text(out, encoding="utf-8")
        return saved

    def two_cluster_run(self, tag, excerpt="zero NetworkPolicies", impact="unrestricted", severity="critical", drop_b=False):
        a, b = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        cand = {"check": "netpol-missing", "cluster": a, "namespace": "payments", "object": "Namespace/payments",
                "severity": severity, "excerpt": excerpt, "impact": impact, "command": "kubectl get networkpolicy -A -o json"}
        sa = self.sealed_result(a, [cand], f"{tag}-a")
        sb = self.sealed_result(b, [], f"{tag}-b")
        if drop_b:
            sb.write_text("Reviewed prod-b.\n[a record line in the model's reply, dropped: only the worker returns a record]\n", encoding="utf-8")
        mout = self.dir / f"manifest-{tag}.json"
        rc, out, mout, err = self.assemble_with_manifest([(a, sa), (b, sb)], mout)
        self.assertEqual(rc, 0, err)
        return json.loads(out.read_text()), mout

    def test_manifest_out_writes_the_collected_and_gate_failed_clusters(self):
        document, mout = self.two_cluster_run("rt", drop_b=True)
        with mock.patch.object(audit_report, "manifest_predates_run", return_value=None):
            manifest = audit_report.load_manifest(str(mout), AUDIT)
        by_name = {e["name"]: e for e in manifest["clusters"]}
        a = by_name["acme-prod/us-east1/prod-a"]
        self.assertEqual(a["outcome"], "collected")
        self.assertEqual(sorted(c["check"] for c in a["commands"]), sorted(audit_report.audit_checks(AUDIT)))
        self.assertTrue(all(c["rc"] == 0 for c in a["commands"]))
        self.assertEqual([(c["check"], c["object"], c["severity"]) for c in a["candidates"]],
                         [("netpol-missing", "Namespace/payments", "critical")])
        self.assertNotIn("checks_unevaluated", a)
        # A child whose result holds no worker-returned record (here, only the
        # worker's note that it dropped the model's) is a gap, never checked.
        b = by_name["acme-prod/us-east1/prod-b"]
        self.assertEqual(b["outcome"], "gate-failed")
        self.assertEqual(b["error"], audit_report.RECORD_MISSING_REASON)
        self.assertNotIn("commands", b)
        self.assertEqual(document["scope"]["skipped"], [{"cluster": "acme-prod/us-east1/prod-b", "reason": audit_report.RECORD_MISSING_REASON}])
        self.assertEqual(manifest["audit"], AUDIT)
        self.assertEqual(oct(mout.stat().st_mode & 0o777), oct(0o600))

    def test_the_assembled_document_passes_the_cross_check_against_its_manifest(self):
        document, mout = self.two_cluster_run("xc", drop_b=True)
        manifest = json.loads(mout.read_text())
        audit_report.cross_check_manifest(document, manifest)
        # Leaving a collected cluster out of the document is refused, as on any collector route.
        edited = json.loads(json.dumps(document))
        edited["scope"]["clusters"] = []
        edited["findings"] = []
        with self.assertRaisesRegex(audit_report.ValidationError, "omits 'acme-prod/us-east1/prod-a'"):
            audit_report.cross_check_manifest(edited, manifest)
        # Every candidate joins its finding by id, so the full document leaves
        # none unpublished; a finding dropped from it is disclosed, as on any
        # collector route.
        self.assertEqual(audit_report.unpublished_candidates(document["findings"], manifest), [])
        self.assertEqual([r["object"] for r in audit_report.unpublished_candidates([], manifest)], ["Namespace/payments"])

    def test_a_check_the_record_did_not_run_is_unevaluated_in_the_manifest(self):
        name = "acme-prod/us-east1/prod-a"
        checks = list(audit_report.audit_checks(AUDIT))
        manifest = self.child_manifest()
        body = json.loads(manifest.read_text())
        body["clusters"][0]["commands"] = [c for c in body["clusters"][0]["commands"] if c["check"] != checks[-1]]
        body["clusters"][0]["commands"].append({"check": checks[-1], "command": "kubectl get x", "rc": 1})
        manifest.write_text(json.dumps(body))
        saved = self.sealed_result(name, [], "partial", manifest=manifest)
        rc, doc, mout, err = self.assemble_with_manifest([(name, saved)])
        self.assertEqual(rc, 0, err)
        (entry,) = json.loads(mout.read_text())["clusters"]
        self.assertEqual(entry["outcome"], "collected")
        self.assertEqual([c["check"] for c in entry["checks_unevaluated"]], [checks[-1]])
        # The document names the gap the manifest holds it to, so finish passes and reports it.
        document = json.loads(doc.read_text())
        self.assertIn(checks[-1], document["scope"]["clusters"][0]["limitations"])
        audit_report.cross_check_manifest(document, json.loads(mout.read_text()))

    def test_a_record_not_stamped_by_the_collecting_seal_vouches_for_nothing(self):
        # A record sealed by hand, or by --from-manifest over a file the
        # child placed, is the child's word: the cluster is not collected,
        # the document names why, and the run reports it as a gap.
        a, b = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        cand = {"check": "netpol-missing", "cluster": b, "namespace": "payments", "object": "Namespace/payments",
                "severity": "critical", "excerpt": "e", "impact": "i"}
        sa = self.sealed_result(a, [], "st-a")
        sb = self.sealed_result(b, [cand], "st-b", collect=False)
        rc, out, mout, err = self.assemble_with_manifest([(a, sa), (b, sb)])
        self.assertEqual(rc, 0, err)
        manifest, document = json.loads(mout.read_text()), json.loads(out.read_text())
        by_name = {e["name"]: e for e in manifest["clusters"]}
        self.assertEqual(by_name[a]["outcome"], "collected")
        entry = by_name[b]
        self.assertEqual(entry["outcome"], audit_report.ASSEMBLED_MANIFEST_UNCOLLECTED)
        self.assertNotIn("commands", entry)
        self.assertNotIn("candidates", entry)
        self.assertEqual([f["object"] for f in entry["attested"]["findings"]], ["Namespace/payments"])
        doc_b = next(c for c in document["scope"]["clusters"] if c["name"] == b)
        self.assertIn(audit_report.ASSEMBLED_MANIFEST_UNCOLLECTED_LIMITATION, doc_b["limitations"])
        audit_report.cross_check_manifest(document, manifest)
        self.assertTrue(any(b in gap for gap in audit_report.coverage_gaps(document)))
        # Its finding is not corroborated by the manifest.
        self.assertNotIn(audit_report.derive_finding_id(document["findings"][0]), audit_report._flagged_identities(manifest))
        # Without --manifest-out the document is as before: no limitation added.
        out2 = self.dir / "plain.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out2), "--record-file", f"{b}={sb}"])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("limitations", json.loads(out2.read_text())["scope"]["clusters"][0])

    def test_a_record_collected_before_the_run_started_is_refused(self):
        a, b = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        fresh = self.sealed_result(a, [], "fresh")
        record, _ = audit_report.parse_record(self.sealed_result(b, [], "old").read_text(), AUDIT)
        record["collected_at"] = "2020-01-01T00:00:00Z"
        old = self.dir / "old.txt"
        old.write_text(audit_report.seal_record(record))
        started = {audit_report.RUN_RECORD_STARTED_KEY: "2026-01-01T00:00:00Z"}
        with mock.patch.object(audit_report, "read_run_record", return_value=started):
            rc, out, mout, err = self.assemble_with_manifest([(a, fresh), (b, old)])
        self.assertEqual(rc, 0, err)
        self.assertIn("collected before this run started", err)
        by_name = {e["name"]: e for e in json.loads(mout.read_text())["clusters"]}
        self.assertEqual((by_name[a]["outcome"], by_name[b]["outcome"]), ("collected", "gate-failed"))

    def test_only_the_collecting_seal_writes_the_stamp(self):
        name = "acme-prod/us-east1/prod-a"
        rec = self.dir / "hand.json"
        self.assertEqual(self.record(rec, "scope", scope(name))[0], 0)
        body = json.loads(rec.read_text())
        body.update(collected_by="record --collect", collected_at="2026-12-17T00:00:00Z")
        rec.write_text(json.dumps(body))
        rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--seal"])
        self.assertNotEqual(rc, 0)
        self.assertIn("collection stamp", err)
        # A stamp naming another writer is refused at assemble.
        forged = dict(body, collected_by="me")
        saved = self.dir / "forged.txt"
        saved.write_text(audit_report.seal_record(forged))
        rc, out, mout, err = self.assemble_with_manifest([(name, saved)])
        self.assertIn("collection stamp", err)

    def test_the_manifest_digest_ignores_the_excerpt_and_counts_identity_and_impact(self):
        import manifest_delta
        digest = lambda mout: manifest_delta.manifest_digest(json.loads(mout.read_text()))
        base = digest(self.two_cluster_run("d1")[1])
        self.assertEqual(base, digest(self.two_cluster_run("d2", excerpt="no policies found")[1]))
        # An impact counts: a record keeps no mark of which impact names the arm.
        self.assertNotEqual(base, digest(self.two_cluster_run("d2i", impact="open traffic")[1]))
        self.assertNotEqual(base, digest(self.two_cluster_run("d3", severity="major")[1]))
        self.assertNotEqual(base, digest(self.two_cluster_run("d4", drop_b=True)[1]))
        # A finding the fleet no longer shows.
        a, b = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        sa, sb = self.sealed_result(a, [], "d5-a"), self.sealed_result(b, [], "d5-b")
        rc, _, mout, err = self.assemble_with_manifest([(a, sa), (b, sb)], self.dir / "manifest-d5.json")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(base, digest(mout))

    def test_manifest_out_refuses_an_existing_path_or_symlink_and_writes_no_document(self):
        name = "acme-prod/us-east1/prod-a"
        saved = self.sealed_result(name, [], "ex")
        planted = self.dir / "planted.json"
        planted.write_text("x")
        rc, out, _, err = self.assemble_with_manifest([(name, saved)], planted)
        self.assertNotEqual(rc, 0)
        self.assertIn("already exists", err)
        self.assertEqual(planted.read_text(), "x")
        self.assertFalse(out.exists())
        elsewhere, link = self.dir / "elsewhere.json", self.dir / "link.json"
        link.symlink_to(elsewhere)
        rc, out, _, err = self.assemble_with_manifest([(name, saved)], link)
        self.assertNotEqual(rc, 0)
        self.assertFalse(elsewhere.exists())
        self.assertFalse(out.exists())

    def test_manifest_out_is_refused_beside_a_manifest_file(self):
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "f.json"),
                                   "--manifest-file", str(self.child_manifest()), "--manifest-out", str(self.dir / "m.json")])
        self.assertEqual(rc, 2)
        self.assertIn("only with --record-file", err)
        self.assertFalse((self.dir / "m.json").exists())


    def test_a_project_not_listed_is_a_gate_failed_entry_the_cross_check_accepts(self):
        name = "acme-prod/us-east1/prod-a"
        saved = self.sealed_result(name, [], "lu")
        out, mout = self.dir / "findings-lu.json", self.dir / "manifest-lu.json"
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(out), "--manifest-out", str(mout),
                                   "--record-file", f"{name}={saved}", "--listing-unavailable", "acme-dev"])
        self.assertEqual(rc, 0, err)
        by_name = {e["name"]: e for e in json.loads(mout.read_text())["clusters"]}
        self.assertEqual(by_name["project/acme-dev"]["outcome"], "gate-failed")
        self.assertTrue(by_name["project/acme-dev"]["error"].startswith(audit_report.CLUSTER_LISTING_UNAVAILABLE))
        audit_report.cross_check_manifest(json.loads(out.read_text()), json.loads(mout.read_text()))

    # record --collect --seal (#10252): collect and seal in one process

    def fake_collector(self, manifest_path, rc=0, write=True, chatter="collect.py: 1 cluster collected"):
        """A stand-in for collect.py: writes `manifest_path`'s content to --out and prints a summary."""
        calls = []

        def run(argv, **kw):
            calls.append((list(argv), kw))
            out = Path(argv[argv.index("--out") + 1])
            if write:
                out.write_text(manifest_path.read_text())
            return __import__("subprocess").CompletedProcess(argv, rc, stdout=chatter.encode(), stderr=None)

        return calls, mock.patch.object(audit_report.subprocess, "run", side_effect=run)

    def collect_seal(self, rec, cluster="acme-prod/us-east1/prod-a"):
        return self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--collect", "--cluster", cluster, "--seal"])

    def test_collect_seal_runs_the_collector_into_its_own_file_and_prints_only_the_record(self):
        manifest = self.child_manifest(candidates=self.candidates(2))
        calls, patch = self.fake_collector(manifest)
        rec = self.dir / "rec.json"
        with patch:
            rc, out, err = self.collect_seal(rec)
        self.assertEqual(rc, 0, err)
        (argv, kw), = calls
        out_path = Path(argv[argv.index("--out") + 1])
        self.assertEqual(argv[2:], [AUDIT, "--project", "acme-prod", "--cluster", "us-east1/prod-a",
                                    "--scope-projects", "acme-prod", "--out", str(out_path)])
        self.assertTrue(argv[1].endswith("/collect.py"))
        self.assertEqual(kw["stdout"], audit_report.subprocess.PIPE)
        # The collector's file lived in a directory of this call's own, now gone.
        self.assertTrue(out_path.parent.name.startswith("fleet-audit-collect-"))
        self.assertFalse(out_path.parent.exists())
        # stdout is the one record line; the collector's summary went to stderr.
        out = self.record_and_digest(out, rec)
        self.assertTrue(out.startswith(audit_report.RECORD_PREFIX))
        self.assertIn("1 cluster collected", err)
        # The record --from-manifest seals over the same collection, stamped.
        two = self.dir / "two.json"
        plain, _ = audit_report.parse_record(self.seal_from_manifest(two, manifest)[1], AUDIT)
        stamped, reason = audit_report.parse_record(out, AUDIT)
        self.assertEqual(reason, "")
        self.assertEqual(stamped.pop("collected_by"), "record --collect")
        self.assertIsNotNone(audit_report.parse_gh_timestamp(stamped.pop("collected_at")))
        self.assertEqual(stamped, plain)
        saved = self.dir / "saved.txt"
        saved.write_text(out)
        self.assertEqual(self.assemble([("acme-prod/us-east1/prod-a", saved)])[0], 0)

    def test_collect_seal_with_no_manifest_written_seals_nothing(self):
        calls, patch = self.fake_collector(self.child_manifest(), rc=2, write=False)
        rec = self.dir / "rec.json"
        with patch:
            rc, out, err = self.collect_seal(rec)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("wrote no manifest", err)
        self.assertFalse(rec.exists())

    def test_collect_seal_on_a_cluster_not_read_records_it_skipped(self):
        calls, patch = self.fake_collector(self.child_manifest(outcome="gate-failed"), rc=1)
        rec = self.dir / "rec.json"
        with patch:
            rc, out, err = self.collect_seal(rec)
        self.assertEqual(rc, 0, err)
        record, reason = audit_report.parse_record(out, AUDIT)
        self.assertEqual(reason, "")
        self.assertEqual([s["cluster"] for s in record["skipped"]], ["acme-prod/us-east1/prod-a"])

    def test_collect_needs_cluster_and_seal_and_takes_no_manifest(self):
        calls, patch = self.fake_collector(self.child_manifest())
        with patch:
            for argv, want in (
                (["--collect", "--cluster", "acme-prod/us-east1/prod-a"], "--collect goes with --cluster and --seal"),
                (["--collect", "--seal"], "--collect goes with --cluster and --seal"),
                (["--collect", "--cluster", "acme-prod/us-east1", "--seal"], "--cluster takes"),
            ):
                rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(self.dir / "r.json"), *argv])
                self.assertNotEqual(rc, 0, argv)
                self.assertIn(want, err)
            with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                self.run_cmd(["record", "--audit", AUDIT, "--file", str(self.dir / "r.json"), "--collect",
                              "--from-manifest", str(self.child_manifest()), "--cluster", "acme-prod/us-east1/prod-a", "--seal"])
            self.assertEqual(caught.exception.code, 2)
        self.assertEqual(calls, [])

    def test_collect_seal_run_again_replaces_the_file_and_prints_the_new_collection(self):
        # Last seal wins: a re-run collects again, removes what is at the
        # path unread and prints its own record, stamped with its own
        # collection. The earlier file's content appears nowhere.
        calls, patch = self.fake_collector(self.child_manifest())
        rec = self.dir / "rec.json"
        earlier = audit_report.empty_record(AUDIT)
        earlier.update(collected_by="record --collect", collected_at="2020-01-01T00:00:00Z")
        earlier["skipped"].append({"cluster": "acme-prod/us-east1/prod-a", "reason": "earlier-file-marker"})
        rec.write_text(json.dumps(earlier))
        with patch:
            rc, out, err = self.collect_seal(rec)
        self.assertEqual(rc, 0, err)
        record, reason = audit_report.parse_record(out, AUDIT)
        self.assertEqual(reason, "")
        self.assertNotEqual(record["collected_at"], "2020-01-01T00:00:00Z")
        self.assertNotIn("earlier-file-marker", out + rec.read_text())
        self.assertEqual(audit_report.parse_record(rec.read_text(), AUDIT, audit_report.RECORD_ARTIFACT_MAX_BYTES)[0], record)
        # And again: each run prints the record it collected.
        with patch, mock.patch.object(audit_report, "datetime", wraps=audit_report.datetime) as clock:
            clock.now.return_value = audit_report.datetime(2031, 1, 1, tzinfo=audit_report.timezone.utc)
            rc, again, err = self.collect_seal(rec)
        self.assertEqual(rc, 0, err)
        self.assertEqual(audit_report.parse_record(again, AUDIT)[0]["collected_at"], "2031-01-01T00:00:00Z")
        self.assertEqual(len(calls), 2)

    def test_collect_seal_removes_a_symlink_at_the_path_and_leaves_its_target(self):
        calls, patch = self.fake_collector(self.child_manifest())
        target, link = self.dir / "elsewhere.json", self.dir / "rec.json"
        target.write_text("untouched")
        link.symlink_to(target)
        with patch:
            rc, out, err = self.collect_seal(link)
        self.assertEqual(rc, 0, err)
        self.assertEqual(target.read_text(), "untouched")
        self.assertFalse(link.is_symlink())
        # The file holds the sealed line (#9795), here the same record printed.
        self.assertEqual(audit_report.parse_record(out, AUDIT)[0], audit_report.parse_record(link.read_text(), AUDIT, audit_report.RECORD_ARTIFACT_MAX_BYTES)[0])

    def test_collect_seal_that_loses_the_race_to_recreate_refuses_and_prints_nothing(self):
        calls, patch = self.fake_collector(self.child_manifest())
        rec = self.dir / "rec.json"
        rec.write_text("x")
        real_open = os.open
        opens = []

        def racing_open(path, flags, *rest, **kw):
            if str(path) == str(rec) and flags & os.O_EXCL:
                opens.append(path)
                Path(path).write_text("appeared")
                raise FileExistsError(path)
            return real_open(path, flags, *rest, **kw)

        with patch, mock.patch.object(audit_report.os, "open", side_effect=racing_open):
            rc, out, err = self.collect_seal(rec)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("appeared again", err)
        self.assertEqual(len(opens), 1)
        self.assertEqual(rec.read_text(), "appeared")

    def test_collect_seal_refuses_a_path_it_cannot_remove(self):
        calls, patch = self.fake_collector(self.child_manifest())
        rec = self.dir / "rec.json"
        rec.mkdir()
        with patch:
            rc, out, err = self.collect_seal(rec)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("could not be replaced", err)
        self.assertTrue(rec.is_dir())

    # The item route's seal (allowlist entry a1): `record --audit <id>
    # --file /tmp/fleet-audit-record.json --seal` over a record built item by
    # item. It keeps direct submissions and onboarding's first inventory
    # producing records, and what it seals is the child's word, never a
    # collection.

    def item_sealed(self, name, tag, audit=AUDIT):
        rec = self.dir / f"item-{tag}.json"
        self.assertEqual(self.record(rec, "scope", scope(name))[0], 0)
        self.assertEqual(self.record(rec, "finding", finding(name))[0], 0)
        return rec, self.run_cmd(["record", "--audit", audit, "--file", str(rec), "--seal"])

    def test_the_item_seal_is_checked_against_the_records_own_audit(self):
        rec, (rc, out, err) = self.item_sealed("acme-prod/us-east1/prod-a", "wrong-id", audit="ai-security-audit")
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("not 'ai-security-audit'", err)

    def test_the_item_seals_record_is_never_collected_or_corroborated(self):
        a = "acme-prod/us-east1/prod-a"
        rec, (rc, out, err) = self.item_sealed(a, "plain")
        self.assertEqual(rc, 0, err)
        record, _ = audit_report.parse_record(out, AUDIT)
        self.assertFalse(audit_report.RECORD_PROVENANCE_KEYS & set(record))
        saved = self.dir / "item-saved.txt"
        saved.write_text(out)
        rc, doc, mout, err = self.assemble_with_manifest([(a, saved)])
        self.assertEqual(rc, 0, err)
        (entry,) = json.loads(mout.read_text())["clusters"]
        self.assertEqual(entry["outcome"], audit_report.ASSEMBLED_MANIFEST_UNCOLLECTED)
        self.assertNotIn("commands", entry)
        self.assertNotIn("candidates", entry)
        document = json.loads(doc.read_text())
        self.assertNotIn(audit_report.derive_finding_id(document["findings"][0]), audit_report._flagged_identities(json.loads(mout.read_text())))

    def test_no_stamp_or_corroboration_gets_through_the_item_seal(self):
        # Mutations: each tries to have the item route's seal carry a
        # collection stamp or rc-0 reads; none does.
        a = "acme-prod/us-east1/prod-a"
        # A stamp written into the working file, then the item seal: refused.
        rec = self.dir / "mut.json"
        self.assertEqual(self.record(rec, "scope", scope(a))[0], 0)
        body = json.loads(rec.read_text())
        body.update(collected_by="record --collect", collected_at="2030-01-01T00:00:00Z")
        rec.write_text(json.dumps(body))
        rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--seal"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("collection stamp", err)
        # A stamp inside the scope item, and rc 0 on its reads: what seals is
        # still the child's word, and assemble vouches for none of it.
        for tag, item in (
            ("stamp-in-item", scope(a) | {"collected_by": "record --collect", "collected_at": "2030-01-01T00:00:00Z"}),
            ("rc-0", scope(a) | {"checks_run": [c | {"rc": 0} for c in scope(a)["checks_run"]]}),
        ):
            with self.subTest(tag):
                rec = self.dir / f"{tag}.json"
                self.assertEqual(self.record(rec, "scope", item)[0], 0)
                rc, out, err = self.run_cmd(["record", "--audit", AUDIT, "--file", str(rec), "--seal"])
                self.assertEqual(rc, 0, err)
                self.assertFalse(audit_report.RECORD_PROVENANCE_KEYS & set(audit_report.parse_record(out, AUDIT)[0]))
                saved = self.dir / f"{tag}.txt"
                saved.write_text(out)
                rc, _, mout, err = self.assemble_with_manifest([(a, saved)], self.dir / f"{tag}-manifest.json")
                self.assertEqual(rc, 0, err)
                (entry,) = json.loads(mout.read_text())["clusters"]
                self.assertEqual(entry["outcome"], audit_report.ASSEMBLED_MANIFEST_UNCOLLECTED)
                self.assertNotIn("commands", entry)

    def test_the_collect_argv_is_one_the_real_collector_takes(self):
        import collect
        # collect.main sets these module globals; reset them as test_collect does.
        self.addCleanup(setattr, collect, "only_cluster", collect.only_cluster)
        self.addCleanup(collect.declared_scope.set, None, None)
        out = self.dir / "m.json"
        argv = audit_report._collector_argv(AUDIT, "acme-prod/us-east1/prod-a", out)
        seen = {}

        def fake_fleet(audit, project, workspace=None):
            seen.update(audit=audit, project=project, cluster=collect.only_cluster)
            return {"version": 1, "audit": audit, "clusters": []}

        with mock.patch.object(collect, "collect_fleet", side_effect=fake_fleet), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            collect.main(argv[2:])
        self.assertEqual((seen["audit"], seen["project"], seen["cluster"]), (AUDIT, "acme-prod", ("us-east1", "prod-a")))
        self.assertTrue(out.is_file())

    def test_manifest_out_takes_a_path_and_leaves_none_behind_when_the_document_fails(self):
        name = "acme-prod/us-east1/prod-a"
        saved = self.sealed_result(name, [], "mo")
        rc, _, err = self.run_cmd(["assemble", "--audit", AUDIT, "--out", str(self.dir / "f.json"),
                                   "--manifest-out", " ", "--record-file", f"{name}={saved}"])
        self.assertEqual(rc, 2)
        self.assertIn("give the path", err)
        mout = self.dir / "m-fail.json"
        with mock.patch.object(audit_report, "_write_assembled", side_effect=OSError(28, "No space left on device")):
            rc, _, _, _ = self.assemble_with_manifest([(name, saved)], mout)
        self.assertNotEqual(rc, 0)
        self.assertFalse(mout.exists())


    # The record artifact (#9795): the seal's file carries the whole record,
    # which the parent's worker saves beside the child's result.

    def record_and_digest(self, out, rec):
        """The seal's stdout: the record line, then the --file's digest line. The record line, returned."""
        lines = out.split("\n")
        self.assertEqual(len(lines), 3, out[:200])
        self.assertEqual(lines[2], "")
        digest = hashlib.sha256(Path(rec).read_bytes()).hexdigest()
        self.assertEqual(lines[1], audit_report.RECORD_FILE_DIGEST_PREFIX + digest)
        return lines[0] + "\n"

    def artifact_seal(self, n, tag):
        """Seal a cluster with n candidates; (stdout line, file line)."""
        rec = self.dir / f"rec-{tag}.json"
        rc, out, err = self.seal_from_manifest(rec, self.child_manifest(candidates=self.candidates(n)))
        self.assertEqual(rc, 0, err)
        return self.record_and_digest(out, rec), rec.read_text()

    def saved_pair(self, tag, text_line, artifact=None, refused=None):
        """The parent's saved files for one child: <id>.txt, and maybe <id>.record or <id>.record-refused."""
        d = self.dir / f"delegations-{tag}"
        d.mkdir()
        txt = d / "task-0123abcd.txt"
        txt.write_text("Reviewed.\n" + text_line)
        if artifact is not None:
            (d / "task-0123abcd.record").write_text(artifact)
        if refused is not None:
            (d / "task-0123abcd.record-refused").write_text(refused)
        return txt

    def test_a_cluster_that_fits_the_text_cap_files_the_same_record_it_prints(self):
        out, filed = self.artifact_seal(3, "small")
        self.assertEqual(filed, out)
        self.assertTrue(filed.startswith(audit_report.RECORD_PREFIX))

    def test_a_cluster_over_the_text_cap_files_every_finding_and_prints_the_capped_record(self):
        out, filed = self.artifact_seal(200, "mid")
        printed, _ = audit_report.parse_record(out, AUDIT)
        whole, reason = audit_report.parse_record(filed, AUDIT, audit_report.RECORD_ARTIFACT_MAX_BYTES)
        self.assertEqual(reason, "")
        self.assertLess(len(printed["findings"]), 200)
        self.assertEqual(len(whole["findings"]), 200)
        self.assertFalse(audit_report._record_left_out(whole))
        self.assertGreater(len(filed.encode()), audit_report.RECORD_MAX_BYTES)
        # Read at the text cap alone, the file is refused: only the artifact route takes it.
        self.assertIsNone(audit_report.parse_record(filed, AUDIT)[0])
        # The parent assembles every finding from the saved artifact.
        name = "acme-prod/us-east1/prod-a"
        txt = self.saved_pair("mid", out, artifact=filed)
        rc, doc, err = self.assemble([(name, txt)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(json.loads(doc.read_text())["findings"]), 200)
        # With no artifact saved (an older child, gateway or parent worker), the text route.
        txt2 = self.saved_pair("mid-text", out)
        rc, doc, err = self.assemble([(name, txt2)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(json.loads(doc.read_text())["findings"]), len(printed["findings"]))

    def test_a_cluster_over_the_artifact_cap_files_the_capped_record_and_says_so(self):
        out, filed = self.artifact_seal(1100, "huge")
        self.assertEqual(filed, out)
        record, reason = audit_report.parse_record(filed, AUDIT)
        self.assertEqual(reason, "")
        limitation = record["clusters"][0]["limitations"]
        self.assertIn("artifact cap", limitation)
        self.assertIn("left out", limitation)

    def test_a_text_record_packed_to_its_cap_still_seals_with_the_artifact_cap_note(self):
        # The packer may land the text-route record right at its cap; the
        # over-artifact-cap note is counted against that cap, so the record
        # still seals rather than the cluster being lost.
        real = audit_report.record_from_manifest

        def packed_to_the_cap(record, manifest, cluster, audit_id, cap=None):
            out = real(record, manifest, cluster, audit_id, cap)
            if cap is not None and cap <= audit_report.RECORD_MAX_BYTES and out["clusters"]:
                entry = out["clusters"][-1]
                entry["limitations"] = str(entry.get("limitations") or "") + "x" * (cap - audit_report._sealed_size(out))
                self.assertEqual(audit_report._sealed_size(out), cap)
            return out

        with mock.patch.object(audit_report, "record_from_manifest", packed_to_the_cap):
            out, filed = self.artifact_seal(1100, "packed")
        self.assertEqual(filed, out)
        self.assertLessEqual(len(out.rstrip("\n").encode("utf-8")), audit_report.RECORD_MAX_BYTES)
        record, reason = audit_report.parse_record(filed, AUDIT)
        self.assertEqual(reason, "")
        self.assertIn("artifact cap", record["clusters"][0]["limitations"])

    def _assemble_a_malformed_record_beside(self, **sibling):
        # A sealed text-route record whose cluster entry isn't an object, beside
        # a record artifact or its refusal: read before validation, it is
        # refused on its own, and the sibling cluster still assembles.
        a, b = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        malformed = audit_report.empty_record(AUDIT)
        malformed["clusters"].append("x")
        line = audit_report.seal_record(malformed)
        if sibling.get("artifact") is True:
            sibling["artifact"] = line
        txt = self.saved_pair("malformed", line, **sibling)
        rc, doc, err = self.assemble([(a, txt), (b, self.child_result(b, [finding(b)]))])
        self.assertEqual(rc, 0, err)
        document = json.loads(doc.read_text())
        self.assertEqual([c["name"] for c in document["scope"]["clusters"]], [b])
        self.assertIn(a, [s["cluster"] for s in document["scope"]["skipped"]])
        self.assertIn("refused", err)

    def test_a_malformed_record_beside_a_refused_artifact_loses_its_cluster_not_the_run(self):
        self._assemble_a_malformed_record_beside(refused="the gateway's secret scrub changed it")

    def test_a_malformed_record_beside_an_artifact_loses_its_cluster_not_the_run(self):
        self._assemble_a_malformed_record_beside(artifact=True)

    def test_a_refused_artifact_assembles_from_the_text_record_and_says_so(self):
        # Over the text cap, the whole record refused on the way (a scrub
        # changed it in a finding only the whole record carries): the cluster
        # is its text-route record, with the refusal in the document, and
        # nothing of the whole record reaches it.
        name = "acme-prod/us-east1/prod-a"
        out, filed = self.artifact_seal(200, "ref")
        printed, _ = audit_report.parse_record(out, AUDIT)
        whole, _ = audit_report.parse_record(filed, AUDIT, audit_report.RECORD_ARTIFACT_MAX_BYTES)
        shown = {f["object"] for f in printed["findings"]}
        left_out = [f["object"] for f in whole["findings"] if f["object"] not in shown]
        self.assertTrue(left_out)
        marker = "Namespace/marker-only-in-the-whole-record"
        planted = filed.replace(left_out[-1], marker)
        self.assertNotIn(marker, out)
        # A stray .record beside the refusal is not read either.
        txt = self.saved_pair("ref", out, artifact=planted, refused="the gateway's secret scrub changed it")
        rc, doc, err = self.assemble([(name, txt)])
        self.assertEqual(rc, 0, err)
        body = doc.read_text()
        document = json.loads(body)
        self.assertEqual(len(document["findings"]), len(printed["findings"]))
        self.assertNotIn(marker, body)
        self.assertNotIn(left_out[-1], body)
        self.assertIn(audit_report.RECORD_ARTIFACT_SCRUBBED_TEXT, body)
        self.assertNotIn("gateway", audit_report.RECORD_ARTIFACT_SCRUBBED_TEXT)

    def test_a_refused_artifact_whose_text_record_was_changed_too_leaves_its_cluster_not_inspected(self):
        # The scrub changed the capped part as well: the text-route record
        # fails its seal, so the cluster is not inspected, as today.
        a, b = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        out, _ = self.artifact_seal(200, "ref2")
        printed, _ = audit_report.parse_record(out, AUDIT)
        masked = out.replace(printed["findings"][0]["object"], "Namespace/[redacted]")
        self.assertNotEqual(masked, out)
        txt = self.saved_pair("ref2", masked, refused="the worker's secret scrub changed it")
        rc, doc, err = self.assemble([(a, txt), (b, self.child_result(b))])
        self.assertEqual(rc, 0, err)
        document = json.loads(doc.read_text())
        self.assertEqual([s["cluster"] for s in document["scope"]["skipped"]], [a])

    def test_an_artifact_changed_on_the_way_is_refused_never_the_text_record(self):
        a, b = "acme-prod/us-east1/prod-a", "acme-prod/us-east1/prod-b"
        out, filed = self.artifact_seal(3, "chg")
        masked = filed.replace("Namespace/ns-netpol-missing-1", "Namespace/[redacted]")
        self.assertNotEqual(masked, filed)
        txt = self.saved_pair("chg", out, artifact=masked)
        other = self.child_result(b)
        rc, doc, err = self.assemble([(a, txt), (b, other)])
        self.assertEqual(rc, 0, err)
        self.assertIn("refused on the way", err)
        document = json.loads(doc.read_text())
        self.assertEqual([s["cluster"] for s in document["scope"]["skipped"]], [a])

    def test_an_artifact_another_seal_wrote_is_not_used_the_printed_record_is(self):
        # A whole, valid record, but not the one this child's seal printed.
        name = "acme-prod/us-east1/prod-a"
        out, _ = self.artifact_seal(3, "printed")
        _, other = self.artifact_seal(5, "other")
        txt = self.saved_pair("unbound", out, artifact=other)
        rc, doc, err = self.assemble([(name, txt)])
        self.assertEqual(rc, 0, err)
        document = json.loads(doc.read_text())
        self.assertEqual(len(document["findings"]), 3)
        self.assertIn("not the record the collector printed", json.dumps(document))


def git_checkout(root, files):
    """A real git repository at `root` holding `files` (path -> text), committed."""
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *argv], cwd=root, check=True, env=env, capture_output=True)
    return root


class WorkspaceTest(unittest.TestCase):
    """`workspace` (#10462): the parent's checkout for `assemble --workspace`."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.record = {"repo": "acme/fleet", "context_repos": []}
        patches = [
            mock.patch.object(audit_report, "read_run_record", side_effect=lambda audit_id, repo=None: self.record),
            mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": "http://broker.invalid"}),
            mock.patch.object(audit_report, "this_run_id", side_effect=lambda audit_id: self.run_id),
        ]
        self.run_id = "task-1"
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_workspace(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = audit_report.main(["workspace", "--audit", AUDIT])
        return rc, out.getvalue(), err.getvalue()

    def stub_clone(self, files=None):
        calls = []

        def clone(repository, branch=None, *, force=False, key=None):
            calls.append((repository, force, key))
            tree = git_checkout(self.dir / "vcs" / "copy", files or {"clusters/prod-a/app.yaml": "kind: ConfigMap\n"})
            return {"path": str(tree), "repo": repository}

        return clone, calls

    def assert_gap(self, rc, out, why):
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertTrue(lines[0].startswith("no candidate will carry a declaration: "), out)
        self.assertIn(why, lines[0])

    def test_prints_the_path_of_the_checkout_the_client_made(self):
        clone, calls = self.stub_clone()
        with mock.patch.object(vcs_client, "clone", side_effect=clone):
            rc, out, err = self.run_workspace()
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, f"{self.dir / 'vcs' / 'copy'}\n")
        self.assertTrue((Path(out.strip()) / ".git").is_dir())
        # The run's recorded repository, under a key of its own, never a branch.
        self.assertEqual(calls, [("acme/fleet", True, f"fleet-audit-declarations-{AUDIT}-task-1")])

    def test_two_runs_of_one_audit_get_their_own_checkouts(self):
        """A concurrent run of the same audit never replaces the checkout another is indexing."""
        paths = []

        def clone(repository, branch=None, *, force=False, key=None):
            tree = git_checkout(self.dir / "vcs" / key, {"clusters/prod-a/app.yaml": "kind: ConfigMap\n"})
            return {"path": str(tree), "repo": repository}

        for run_id in ("task-a", "cron/run b", None):
            self.run_id = run_id
            with mock.patch.object(vcs_client, "clone", side_effect=clone):
                rc, out, err = self.run_workspace()
            self.assertEqual(rc, 0, err)
            paths.append(out.strip())
        self.assertEqual(len(set(paths)), 3)
        self.assertTrue(paths[1].endswith("-cron-run-b"))
        # No run id: this process's.
        self.assertTrue(paths[2].endswith(f"-pid{os.getpid()}"))

    def test_the_size_bound_is_twice_the_collectors_mirror_bound(self):
        collect = audit_report._collect_module()
        self.assertEqual(audit_report.WORKSPACE_MAX_BYTES, 2 * collect.MIRROR_MAX_BYTES)

    def test_no_forge_is_a_gap_and_clones_nothing(self):
        self.record = {"repo": audit_report.NO_FORGE_REPO, "context_repos": []}
        with mock.patch.object(vcs_client, "clone", side_effect=AssertionError("cloned")):
            rc, out, _ = self.run_workspace()
        self.assert_gap(rc, out, "no GitOps repository is connected")

    def test_no_run_record_is_a_gap(self):
        self.record = None
        rc, out, _ = self.run_workspace()
        self.assert_gap(rc, out, "run `start` first")

    def test_an_unset_broker_is_a_gap(self):
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": ""}), \
                mock.patch.object(vcs_client, "clone", side_effect=AssertionError("cloned")):
            rc, out, _ = self.run_workspace()
        self.assert_gap(rc, out, "CREDENTIAL_PROXY_URL is unset")

    def test_a_client_that_will_not_import_is_a_gap(self):
        with mock.patch.dict(sys.modules, {"vcs_client": None}):
            rc, out, _ = self.run_workspace()
        self.assert_gap(rc, out, "the vcs client is not importable")

    def test_the_broker_refusing_the_clone_is_a_gap(self):
        refused = vcs_client.VcsError("this caller may not use clone", code="CALLER_VERB_FORBIDDEN")
        with mock.patch.object(vcs_client, "clone", side_effect=refused):
            rc, out, _ = self.run_workspace()
        self.assert_gap(rc, out, "[CALLER_VERB_FORBIDDEN]")

    def test_the_broker_refusing_a_clone_as_too_large_names_its_knob(self):
        refused = vcs_client.VcsError("too large", code=audit_report._collect_module().CLONE_TOO_LARGE_CODE)
        with mock.patch.object(vcs_client, "clone", side_effect=refused):
            rc, out, _ = self.run_workspace()
        self.assert_gap(rc, out, "CREDENTIAL_PROXY_MAX_CLONE_BYTES")

    def test_a_checkout_over_the_bound_is_removed_and_is_a_gap(self):
        clone, _ = self.stub_clone({"clusters/prod-a/big.yaml": "x" * 4096})
        with mock.patch.object(vcs_client, "clone", side_effect=clone), \
                mock.patch.object(vcs_client, "discard", side_effect=vcs_client.VcsError("no session")), \
                mock.patch.object(audit_report, "WORKSPACE_MAX_BYTES", 1024):
            rc, out, _ = self.run_workspace()
        self.assert_gap(rc, out, "over WORKSPACE_MAX_BYTES (1024 bytes)")
        self.assertIn("CREDENTIAL_PROXY_MAX_CLONE_BYTES", out)
        self.assertFalse((self.dir / "vcs" / "copy").exists())

    def test_any_other_client_failure_is_a_gap(self):
        for error in (vcs_client.VcsError("the broker could not be reached"), OSError("disk full")):
            with self.subTest(error=error), mock.patch.object(vcs_client, "clone", side_effect=error):
                rc, out, _ = self.run_workspace()
                self.assert_gap(rc, out, str(error))

    def test_the_local_git_failing_is_a_gap(self):
        """`vcs_client.clone` runs the sandbox's git with check=True and a timeout."""
        for error in (subprocess.CalledProcessError(128, ["git", "clone"], stderr="fatal: bad bundle"),
                      subprocess.TimeoutExpired(["git", "clone"], 600)):
            with self.subTest(error=type(error).__name__), mock.patch.object(vcs_client, "clone", side_effect=error):
                rc, out, _ = self.run_workspace()
                self.assert_gap(rc, out, f"cloning acme/fleet failed: {error}")

if __name__ == "__main__":
    unittest.main()
