"""Unit tests for bootstrap_handoff.py, the onboarding sweep's hand-off to ranking.

Run: python3 -m unittest agents/chat/scripts/test_bootstrap_handoff.py

The cluster metadata in testdata/bootstrap_handoff/ is what four of the
Cluster Agents on a live install returned, trimmed and with the project id
replaced, so
the findings carry the shapes the agents really produce: no `workload` field,
`namespace: multiple`, several workloads named in one `issue`. The raw file is
checked with the ranking stage's own parser, inventory_findings.parse_block,
rather than with a copy of its rules.
"""

import contextlib
import copy
import json
import os
import shlex
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.absolute()))
sys.path.insert(1, str(Path(__file__).resolve().parents[2] / "platform" / "scripts"))

import bootstrap_handoff as h
import inventory_findings


FIXTURE = Path(__file__).parent / "testdata" / "bootstrap_handoff" / "cluster_metadata.json"
SWEEP = "t_sweep"
SWEEP_CREATED = 1000
NOW = 5000


def _metadata() -> dict:
    return json.loads(FIXTURE.read_text())


def _board(path: Path, sweep_status="done", sweep_meta=None, clusters=None) -> None:
    """A board with the columns the hand-off reads, in the board's own names."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE tasks (id TEXT, status TEXT, idempotency_key TEXT, title TEXT, created_at INTEGER, body TEXT);"
        "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, outcome TEXT, metadata TEXT);"
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, payload TEXT);"
    )
    conn.execute("INSERT INTO tasks (id, status, idempotency_key, title, created_at) VALUES (?, ?, 'bootstrap-inventory-scan', 'sweep', ?)",
                 (SWEEP, sweep_status, SWEEP_CREATED))
    if sweep_meta is not None:
        conn.execute("INSERT INTO task_runs (task_id, outcome, metadata) VALUES (?, 'completed', ?)",
                     (SWEEP, json.dumps(sweep_meta)))
    for i, (tid, status, meta, reason) in enumerate(clusters or []):
        conn.execute("INSERT INTO tasks (id, status, idempotency_key, title, created_at) VALUES (?, ?, ?, ?, ?)",
                     (tid, status, f"{h.CLUSTER_KEY_PREFIX}{tid}", f"Report cluster inventory: {tid}",
                      SWEEP_CREATED + 1 + i))
        if meta is not None:
            conn.execute("INSERT INTO task_runs (task_id, outcome, metadata) VALUES (?, 'completed', ?)",
                         (tid, json.dumps(meta)))
        if reason:
            conn.execute("INSERT INTO task_events (task_id, kind, payload) VALUES (?, 'blocked', ?)",
                         (tid, json.dumps({"reason": reason})))
    conn.commit()
    conn.close()


def _all_done() -> list:
    return [(tid, "done", meta, "") for tid, meta in _metadata().items()]


class SharedNamesTest(unittest.TestCase):
    def test_keys_and_paths_match_the_gate(self):
        import bootstrap_scan_gate as g

        self.assertEqual(h.CLUSTER_KEY_PREFIX, g.CLUSTER_IDEMPOTENCY_KEY_PREFIX)
        self.assertEqual(h.PRIORITIZE_KEY, g.PRIORITIZE_IDEMPOTENCY_KEY)
        self.assertEqual(h.ASSIGNEE, g.SCAN_ASSIGNEE)
        self.assertEqual(h.RAW_PATH, g.RAW_INVENTORY_PATH)
        self.assertEqual(h.REPORT_PATH, g.INVENTORY_PATH)
        self.assertEqual(h.PRIORITIZE_INSTRUCTIONS_PATHS, g.PRIORITIZE_INSTRUCTIONS_PATHS)
        self.assertEqual(h.CLUSTER_AUDIT_INSTRUCTIONS_PATHS, g.CLUSTER_AUDIT_INSTRUCTIONS_PATHS)

    def test_the_limits_path_is_the_one_select_reads(self):
        self.assertEqual(h.LIMITS_PATH, inventory_findings.DEFAULT_LIMITS_PATH)


class MarkerTest(unittest.TestCase):
    def test_a_marker_with_a_space_after_the_equals_sign_still_names_the_sweep(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m"
            path.write_text("task_id= t_abc\n")
            self.assertEqual(h._read_marker(path), {"task_id": "t_abc"})

    def test_a_hand_written_marker_with_spaces_still_names_the_sweep(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m"
            path.write_text("task_id = t_abc\nfiled_at=123\n")
            self.assertEqual(h._read_marker(path), {"task_id": "t_abc", "filed_at": "123"})


class ScanMarkerTest(unittest.TestCase):
    """read_scan_marker, the one reader of the gate's marker for the hand-off and the oobe stage."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.marker = Path(self._tmp.name) / ".bootstrap_scan_filed"

    def tearDown(self):
        self._tmp.cleanup()

    def test_an_id_and_an_epoch_stamp_are_read(self):
        self.marker.write_text("task_id=t_s\nfiled_at=1000\n")
        self.assertEqual(h.read_scan_marker(self.marker, now=2000), ("t_s", 1000.0))

    def test_no_readable_id_is_none(self):
        for text in ("filed_at=1000\n", "task_id=\nfiled_at=1000\n", "task_id = t_s # note\n"):
            with self.subTest(text=text):
                self.marker.write_text(text)
                self.assertIsNone(h.read_scan_marker(self.marker, now=2000))

    def test_a_stamp_that_is_not_epoch_seconds_falls_back_to_the_files_age(self):
        mtime = 1500.0
        for stamp in ("", "garbage", "nan", "inf", "-5", "1000000000000"):
            with self.subTest(stamp=stamp):
                self.marker.write_text(f"task_id=t_s\nfiled_at={stamp}\n")
                os.utime(self.marker, (mtime, mtime))
                self.assertEqual(h.read_scan_marker(self.marker, now=2000), ("t_s", mtime))


    def test_a_marker_gone_before_its_age_is_read_is_none(self):
        self.marker.write_text("task_id=t_s\nfiled_at=garbage\n")
        with mock.patch.object(Path, "stat", side_effect=FileNotFoundError(self.marker)):
            self.assertIsNone(h.read_scan_marker(self.marker, now=2000))


class FindingLinesTest(unittest.TestCase):
    def test_every_reported_finding_becomes_a_line_the_ranking_parser_accepts(self):
        for meta in _metadata().values():
            lines = h.finding_lines(meta)
            self.assertEqual(len(lines), len(meta.get("findings") or []), meta["cluster"])
            text = "```findings\n" + "\n".join(json.dumps(line) for line in lines) + "\n```\n"
            self.assertEqual(len(inventory_findings.parse_block(text)), len(lines))

    def test_a_finding_with_no_workload_is_filed_against_its_namespace(self):
        meta = _metadata()["t_ccbfda55"]
        line = h.finding_lines(meta)[0]
        self.assertEqual((line["namespace"], line["object"]), ("seeded-capacity", "seeded-capacity"))

    def test_a_finding_over_several_namespaces_is_filed_against_the_cluster(self):
        meta = _metadata()["t_d9c96cd4"]
        multi = [line for line in h.finding_lines(meta) if "namespace" not in line]
        self.assertEqual(len(multi), 1)
        self.assertEqual(multi[0]["object"], meta["cluster"])

    def test_provider_namespaces_are_marked_and_others_are_not(self):
        lines = h.finding_lines(_metadata()["t_3849261c"])
        managed = {line["namespace"]: line.get("provider_managed", False) for line in lines}
        self.assertTrue(managed["kube-system"])
        self.assertFalse(managed["buildkit"])

    def test_a_dash_placeholder_names_no_object(self):
        # A Cluster Agent wrote "workload": "-" on a namespace finding, and the ranking stage
        # refused the line whose object was "-".
        meta = {"project": "p", "cluster": "c", "findings": [
            {"check": "no-resourcequota", "namespace": "default", "workload": "-", "issue": "no ResourceQuota"},
            {"check": "no-resourcequota", "namespace": "—", "workload": "-", "issue": "no ResourceQuota"}]}
        first, second = h.finding_lines(meta)
        self.assertEqual((first["namespace"], first["object"]), ("default", "default"))
        self.assertEqual(second["object"], "c")
        self.assertNotIn("namespace", second)

    def test_a_check_the_agent_named_is_kept(self):
        meta = {"project": "p", "cluster": "c", "findings": [
            {"check": "probes-readiness", "namespace": "ns", "workload": "api", "issue": "no readinessProbe"}]}
        self.assertEqual(h.finding_lines(meta)[0]["check"], "probes-readiness")


class ComposeTest(unittest.TestCase):
    def _state(self, clusters, sweep_meta=None, sweep_status="done"):
        with tempfile.TemporaryDirectory() as d:
            board = Path(d) / "kanban.db"
            _board(board, sweep_status, sweep_meta, clusters)
            return h.read_board(board, SWEEP)

    def test_the_raw_file_carries_a_block_with_every_cluster_that_reported_findings(self):
        text = h.compose(self._state(_all_done()), timed_out=False, now=NOW)
        items = inventory_findings.parse_block(text)
        reported = {m["cluster"] for m in _metadata().values() if m.get("findings")}
        self.assertEqual({i["cluster"] for i in items}, reported)
        self.assertEqual(len(items), sum(len(m.get("findings") or []) for m in _metadata().values()))

    def test_a_clean_cluster_is_covered_without_block_lines(self):
        text = h.compose(self._state(_all_done()), timed_out=False, now=NOW)
        self.assertIn("| seeded-b |", text)
        self.assertNotIn('"cluster": "seeded-b"', text)

    def test_the_workload_table_carries_only_the_scans_own_checks(self):
        workload = {"namespace": "ns", "name": "api", "kind": "Deployment", "replicas": "2/2",
                    "probes": {"startup": False}, "telemetry": "otlp", "security_context": {"read_only_root_fs": True}}
        meta = {"project": "p", "cluster": "c", "workloads": [workload], "findings": []}
        text = h.compose(self._state([("t_w", "done", meta, "")]), timed_out=False, now=NOW)
        self.assertIn("| Replicas | Startup Probe | Telemetry | ReadOnlyFS |", text)
        self.assertIn("| c | ns | api | Deployment | 2/2 | no | otlp | yes |", text)
        self.assertNotIn("Requests/Limits", text)
        self.assertIn(inventory_findings.SCAN_SCOPE_LINE, text)
        # The full inventory a user asks for names the checks.
        for _, words in inventory_findings.SCAN_CHECKS:
            self.assertIn(words, text)

    def test_a_blocked_card_is_a_named_gap(self):
        clusters = _all_done()[:1] + [("t_blocked", "blocked", None, "Cluster preflight check failed with exit code 255.")]
        text = h.compose(self._state(clusters), timed_out=False, now=NOW)
        self.assertIn("t_blocked): blocked — Cluster preflight check failed with exit code 255.", text)

    def test_a_fleet_cluster_nobody_reported_on_is_a_gap(self):
        fleet = [{"project": "example-project", "cluster": "orphan", "location": "us-east1"}]
        text = h.compose(self._state(_all_done(), {"fleet": fleet}), timed_out=False, now=NOW)
        self.assertIn("orphan (example-project, us-east1): listed in the fleet but no audit reported on it", text)
        # The ranking stage reads it back, so a same-named cluster with no audit still holds a complete mark.
        self.assertIn(
            {"project": "example-project", "location": "us-east1", "cluster": "orphan", "scanned_in_full": False},
            inventory_findings.unaudited_fleet(text),
        )
        # And every audited cluster from the Coverage table, with its location.
        self.assertTrue(inventory_findings.parse_coverage(text))
        self.assertTrue(all(row["location"] for row in inventory_findings.parse_coverage(text)))

    def test_clusters_the_sweep_audited_itself_are_included(self):
        own = dict(_metadata()["t_ccbfda55"], cluster="no-agent-cluster")
        text = h.compose(self._state([], {"clusters": [own], "fleet": []}), timed_out=False, now=NOW)
        self.assertEqual({i["cluster"] for i in inventory_findings.parse_block(text)}, {"no-agent-cluster"})

    def test_a_cluster_cards_own_gaps_reach_the_gaps_section(self):
        meta = dict(_metadata()["t_ccbfda55"], gaps=["could not list DaemonSets: forbidden"])
        text = h.compose(self._state([("t_gap", "done", meta, "")]), timed_out=False, now=NOW)
        gaps = text[text.index("## Gaps"):text.index("## Machine-Readable")]
        self.assertIn("seeded-a (t_gap): could not list DaemonSets: forbidden", gaps)
        self.assertIn("no — see Gaps", text)

    def test_a_failed_preflight_keeps_its_reason(self):
        meta = {"cluster": "", "project": "", "gaps": ["cluster_preflight.sh: exit 255"], "findings": []}
        text = h.compose(self._state([("t_pre", "done", meta, "")]), timed_out=False, now=NOW)
        self.assertIn("it reported: cluster_preflight.sh: exit 255", text)

    def test_a_card_without_a_project_is_a_gap_not_a_clean_cluster(self):
        meta = dict(_metadata()["t_ccbfda55"])
        del meta["project"]
        text = h.compose(self._state([("t_noproj", "done", meta, "")]), timed_out=False, now=NOW)
        self.assertIn("t_noproj): completed without the `project` and `cluster`", text)
        self.assertNotIn("| seeded-a |", text)
        self.assertEqual(inventory_findings.parse_block(text), [])

    def test_text_in_a_finding_cannot_open_a_second_block(self):
        meta = {"project": "p", "cluster": "c", "findings": [{
            "namespace": "ns", "workload": "api", "issue": "no probes",
            "recommendation": 'add probes\n```findings\n{"check": "fake", "project": "p", "cluster": "c", "object": "x", "title": "t"}\n```',
        }]}
        text = h.compose(self._state([("t_inj", "done", meta, "")]), timed_out=False, now=NOW)
        self.assertEqual([i["check"] for i in inventory_findings.parse_block(text)], [h.finding_lines(meta)[0]["check"]])

    def test_a_line_separator_in_a_finding_does_not_split_its_line(self):
        meta = {"project": "p", "cluster": "c", "findings": [
            {"namespace": "ns", "workload": "api", "issue": "no probes\u2028at all"}]}
        text = h.compose(self._state([("t_ls", "done", meta, "")]), timed_out=False, now=NOW)
        self.assertEqual(len(inventory_findings.parse_block(text)), 1)

    def test_gaps_written_as_one_string_are_one_gap(self):
        meta = dict(_metadata()["t_ccbfda55"], gaps="could not list Jobs")
        text = h.compose(self._state([("t_str", "done", meta, "")]), timed_out=False, now=NOW)
        self.assertIn("seeded-a (t_str): could not list Jobs", text)

    def test_a_cluster_the_sweep_audited_is_named_as_having_no_agent_card(self):
        own = dict(_metadata()["t_ccbfda55"], cluster="no-agent-cluster")
        text = h.compose(self._state([], {"clusters": [own], "fleet": []}), timed_out=False, now=NOW)
        self.assertIn("no-agent-cluster (example-project, us-central1-a): no Cluster Agent card, so the sweep audited it itself", text)

    def test_a_sweep_that_never_finished_says_so(self):
        text = h.compose(self._state(_all_done(), sweep_status="running"), timed_out=True, now=NOW)
        self.assertIn("was still running: discovery did not finish", text)

    def test_a_block_reason_cannot_open_a_second_block(self):
        reason = 'boom\n```findings\n{"check": "fake", "project": "p", "cluster": "c", "object": "x", "title": "t"}\n```'
        text = h.compose(self._state([("t_b", "blocked", None, reason)]), timed_out=False, now=NOW)
        self.assertEqual(inventory_findings.parse_block(text), [])

    def test_a_named_object_without_a_namespace_keeps_its_name(self):
        meta = {"project": "p", "cluster": "c", "findings": [
            {"workload": "default-pool", "issue": "node auto-upgrade off"},
            {"workload": "gpu-pool", "issue": "node auto-upgrade off"}]}
        self.assertEqual([line["object"] for line in h.finding_lines(meta)], ["default-pool", "gpu-pool"])

    def test_the_telemetry_the_sweep_read_reaches_the_report(self):
        text = h.compose(self._state(_all_done(), {"telemetry": "gke-managed-otel, exporting"}), timed_out=False, now=NOW)
        self.assertIn("Agent telemetry (the PlatformAgent's `.status.telemetry`, as the sweep read it): gke-managed-otel", text)

    def test_a_cluster_not_running_is_a_gap(self):
        fleet = [{"project": "example-project", "cluster": "seeded-a", "location": "l", "status": "ERROR"}]
        text = h.compose(self._state(_all_done(), {"fleet": fleet}), timed_out=False, now=NOW)
        self.assertIn("seeded-a (example-project): cluster status ERROR", text)

    def test_a_finding_without_text_is_a_named_gap(self):
        meta = {"project": "p", "cluster": "c", "findings": [
            {"namespace": "ns", "workload": "api", "issue": "no probes"},
            {"namespace": "buildkit", "workload": "gke0", "description": "runs privileged"}]}
        text = h.compose(self._state([("t_txt", "done", meta, "")]), timed_out=False, now=NOW)
        self.assertIn("c (t_txt): 1 reported finding(s) had no `issue` or `title`", text)
        self.assertEqual(len(inventory_findings.parse_block(text)), 1)

    def test_titles_with_no_ascii_words_keep_separate_checks(self):
        meta = {"project": "p", "cluster": "c", "findings": [
            {"namespace": "ns", "workload": "api", "area": "security", "issue": "\u0431\u0435\u0437 \u043f\u0440\u043e\u0431"},
            {"namespace": "ns", "workload": "api", "area": "security", "issue": "\u0440\u0430\u0431\u043e\u0442\u0430\u0435\u0442 \u043e\u0442 \u043a\u043e\u0440\u043d\u044f"}]}
        checks = [line["check"] for line in h.finding_lines(meta)]
        self.assertEqual(len(set(checks)), 2)

    def test_a_cancelled_or_failed_card_counts_as_settled(self):
        clusters = _all_done() + [("t_c", "cancelled", None, ""), ("t_f", "failed", None, "")]
        self.assertTrue(h.settled(self._state(clusters)))

    def test_a_failed_or_cancelled_card_says_so(self):
        text = h.compose(self._state([("t_f", "failed", None, ""), ("t_c", "cancelled", None, "")]), timed_out=False, now=NOW)
        self.assertIn("(t_f): failed before it reported", text)
        self.assertIn("(t_c): cancelled before it reported", text)

    def test_a_card_in_triage_keeps_its_block_reason(self):
        text = h.compose(self._state([("t_t", "triage", None, "HTTP 429 rate limit")]), timed_out=False, now=NOW)
        self.assertIn("(t_t): triage — HTTP 429 rate limit", text)

    def test_no_findings_still_writes_an_empty_block(self):
        clusters = [("t_5ca49c4e", "done", _metadata()["t_5ca49c4e"], "")]
        text = h.compose(self._state(clusters), timed_out=False, now=NOW)
        self.assertEqual(inventory_findings.parse_block(text), [])


class ClusterOrderTest(unittest.TestCase):
    """The raw file lists clusters by (project, location, cluster), whatever order the cards were filed in (#5610).

    Cards filed in one second sorted by their random task id, so two runs over one fleet wrote the same clusters
    in different orders, and every later prompt that read the file differed from the recorded one.
    """

    # The fixture's audits, a blocked card and a failed one with no identity of their own, keyed by profile name
    # as the gate keys them.
    CARDS = [
        ("t_d9c96cd4", "done", "agent-harness-dev-cluster", ""),
        ("t_ccbfda55", "done", "seeded-a", ""),
        ("t_5ca49c4e", "done", "seeded-b", ""),
        ("t_3849261c", "done", "platform-agent-host", ""),
        ("t_0b10c4ed", "blocked", "zz-blocked", "capacity: the card waited 605 s for a worker slot"),
        ("t_fa11ed00", "failed", "aa-failed", ""),
    ]
    SWEEP_AUDITED = ("no-agent-a", "no-agent-b")
    FLEET_ONLY = ("orphan-a", "orphan-b")

    def _sweep_meta(self, reverse: bool) -> dict:
        base = _metadata()["t_5ca49c4e"]
        own = [dict(base, cluster=name, location="us-central1-a") for name in self.SWEEP_AUDITED]
        fleet = [{"project": "example-project", "location": "us-east1", "cluster": name} for name in self.FLEET_ONLY]
        if reverse:
            own.reverse()
            fleet.reverse()
        return {"clusters": own, "fleet": fleet}

    def _text(self, cards, created, reverse_sweep=False) -> str:
        """``cards`` as (id, status, profile, reason) inserted in that order, each filed at ``created(index)``."""
        meta = _metadata()
        with tempfile.TemporaryDirectory() as d:
            board = Path(d) / "kanban.db"
            _board(board, "done", self._sweep_meta(reverse_sweep))
            conn = sqlite3.connect(board)
            for i, (tid, status, profile, reason) in enumerate(cards):
                conn.execute(
                    "INSERT INTO tasks (id, status, idempotency_key, title, created_at) VALUES (?, ?, ?, ?, ?)",
                    (tid, status, h.CLUSTER_KEY_PREFIX + profile, f"Report cluster inventory: {profile}", created(i)),
                )
                if status == "done":
                    source = next(m for t, m in meta.items() if m["cluster"] == profile)
                    conn.execute("INSERT INTO task_runs (task_id, outcome, metadata) VALUES (?, 'completed', ?)",
                                 (tid, json.dumps(source)))
                if reason:
                    conn.execute("INSERT INTO task_events (task_id, kind, payload) VALUES (?, 'blocked', ?)",
                                 (tid, json.dumps({"reason": reason})))
            conn.commit()
            conn.close()
            state = h.read_board(board, SWEEP)
        text = h.compose(state, timed_out=False, now=NOW)
        # The ids are the board's, random per run; the replay normaliser numbers them in order of appearance.
        for tid, _, profile, _ in cards:
            text = text.replace(tid, f"<{profile}>")
        return text

    @staticmethod
    def _coverage(text: str) -> list[tuple[str, str, str]]:
        section = text[text.index("## Coverage"):text.index("## GKE Fleet Discovery")]
        rows = [line.strip("|").split("|") for line in section.splitlines() if line.startswith("| ") and "---" not in line]
        return [(project.strip(), location.strip(), cluster.strip()) for cluster, project, location, *_ in rows[1:]]

    def test_insertion_time_and_id_order_do_not_change_the_raw_file(self):
        ascending = self._text(self.CARDS, lambda i: SWEEP_CREATED + 1 + i)
        variants = {
            "reverse insertion, one second": self._text(self.CARDS[::-1], lambda i: SWEEP_CREATED + 1, reverse_sweep=True),
            "reverse creation time": self._text(self.CARDS, lambda i: SWEEP_CREATED + 1 + len(self.CARDS) - i),
            # The same profiles under ids that sort the other way round.
            "ids reassigned": self._text(
                [(f"t_{9 - i:08x}", status, profile, reason) for i, (_, status, profile, reason) in enumerate(self.CARDS)],
                lambda i: SWEEP_CREATED + 1,
                reverse_sweep=True,
            ),
        }
        for name, text in variants.items():
            with self.subTest(variant=name):
                self.assertEqual(text, ascending)

    def test_clusters_are_listed_by_project_location_and_cluster(self):
        text = self._text(self.CARDS[::-1], lambda i: SWEEP_CREATED + 1, reverse_sweep=True)
        coverage = self._coverage(text)
        self.assertEqual(coverage, sorted(coverage))
        self.assertEqual(len(coverage), len(_metadata()) + len(self.SWEEP_AUDITED))
        findings = [h.cluster_identity(item) for item in inventory_findings.parse_block(text)]
        self.assertEqual(findings, sorted(findings))
        gaps = text[text.index("## Gaps"):text.index("## Machine-Readable")]
        # Cards with no identity follow by key; fleet gaps by identity.
        self.assertLess(gaps.index("<aa-failed>"), gaps.index("<zz-blocked>"))
        self.assertLess(gaps.index("orphan-a"), gaps.index("orphan-b"))
        self.assertLess(gaps.index("no-agent-a (example-project"), gaps.index("no-agent-b (example-project"))

    def test_the_project_orders_clusters_before_the_location(self):
        # The fixture's clusters share one project. Here the project order runs against the location order,
        # for two cards and an audit the sweep made itself.
        base = _metadata()["t_ccbfda55"]
        aa = dict(base, project="aa-project", location="us-west1", cluster="zzz")
        bb = dict(base, project="bb-project", location="us-central1", cluster="mmm")
        zz = dict(base, project="zz-project", location="asia-east1", cluster="aaa")
        state = ComposeTest._state(self, [("t_00000001", "done", zz, ""), ("t_00000002", "done", aa, "")],
                                   {"clusters": [bb], "fleet": []})
        text = h.compose(state, timed_out=False, now=NOW)
        wanted = [h.cluster_identity(m) for m in (aa, bb, zz)]
        self.assertEqual(self._coverage(text), wanted)
        findings = [h.cluster_identity(item) for item in inventory_findings.parse_block(text)]
        self.assertEqual(list(dict.fromkeys(findings)), wanted)

    def test_audits_of_one_cluster_keep_one_order(self):
        # A Cluster Agent card and the sweep can both report one cluster, and the merge keeps every
        # location-less sweep entry, so two of them can share an identity.
        card = _metadata()["t_ccbfda55"]
        twins = [dict(card, location="", findings=[], gaps=[gap]) for gap in ("first copy", "second copy")]
        sweep_copy = dict(card, gaps=["the sweep's copy"])
        # The fleet list can name one cluster twice too, with two statuses.
        fleet = [{"project": card["project"], "location": card["location"], "cluster": card["cluster"], "status": status}
                 for status in ("ERROR", "DEGRADED")]

        def text(sweep_entries, fleet_entries):
            return h.compose(
                ComposeTest._state(self, [("t_ccbfda55", "done", card, "")],
                                   {"clusters": sweep_entries, "fleet": fleet_entries}),
                timed_out=False, now=NOW,
            )

        forward = text([sweep_copy] + twins, fleet)
        self.assertEqual(text(twins[::-1] + [sweep_copy], fleet[::-1]), forward)
        coverage = forward[forward.index("## Coverage"):forward.index("## GKE Fleet Discovery")]
        located = "| seeded-a | example-project | us-central1-a |"
        self.assertLess(coverage.index(f"{located} t_ccbfda55 |"), coverage.index(f"{located} {SWEEP} |"))

    def test_the_board_read_lists_cards_by_identity_then_by_key(self):
        with tempfile.TemporaryDirectory() as d:
            board = Path(d) / "kanban.db"
            _board(board, clusters=[(tid, status, _metadata().get(tid), reason) for tid, status, _, reason in self.CARDS[::-1]])
            state = h.read_board(board, SWEEP)
        named = [h.cluster_identity(c["metadata"]) for c in state["clusters"] if c["metadata"]]
        self.assertEqual(named, sorted(named))
        self.assertEqual([c["id"] for c in state["clusters"] if not c["metadata"]], ["t_0b10c4ed", "t_fa11ed00"])


class _ReadFailed(RuntimeError):
    """sandbox_exec.SandboxReadFailed, as the stub raises it."""


class _Unavailable(RuntimeError):
    """sandbox_exec.SandboxUnavailable, as the stub raises it."""


class CollectedAuditsTest(unittest.TestCase):
    """The sweep's relayed audits give way to the collector's files (#4115)."""

    IDENT = {"project": "p", "location": "us-central1-a", "cluster": "seeded-c"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.sweep_dir = self.d / Path(h.SWEEP_DIR).name
        self.sweep_dir.mkdir()
        self.sandbox = types.SimpleNamespace(
            sandbox_enabled=lambda: False, TERMINAL_PRINCIPAL="agent", run=None,
            read_bytes=lambda *_a, **_k: None, SandboxReadFailed=_ReadFailed, SandboxUnavailable=_Unavailable,
        )
        p = mock.patch.object(h, "_sandbox", lambda: self.sandbox)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def _file(self, ident=None, **over):
        ident = ident or self.IDENT
        obj = {
            **ident,
            "topology": {"k8s_version": "1.35"},
            "workloads": [{"namespace": "shop", "name": "web", "kind": "Deployment", "replicas": "1/1",
                           "probes": {"startup": False}, "telemetry": "none",
                           "security_context": {"read_only_root_fs": False, "added_capabilities": []}}],
            "namespace_governance": [],
            "findings": [{"check": "probes-startup", "severity": "medium", "area": "reliability",
                          "namespace": "shop", "workload": "web", "issue": "web has no startupProbe",
                          "recommendation": "add one"}],
            "gaps": [],
            h.SWEEP_FILE_STAMP_AT: NOW - 10,
            h.SWEEP_FILE_STAMP_SWEEP: SWEEP,
        }
        obj.update(over)
        return obj

    def _write(self, obj, ident=None):
        ident = ident or self.IDENT
        path = self.sweep_dir / Path(h.sweep_file_path(**ident)).name
        path.write_text(json.dumps(obj) if not isinstance(obj, (bytes, str)) else obj if isinstance(obj, str) else "")
        if isinstance(obj, bytes):
            path.write_bytes(obj)
        return path

    def _state(self, clusters):
        return {"sweep": {"id": SWEEP, "status": "done", "block_reason": "", "metadata": {"clusters": clusters, "fleet": []}},
                "clusters": [], "archived_clusters": 0}

    def _merge(self, state, past_cap=()):
        return h.merge_collected_audits(state, self.d, SWEEP, NOW - 60, list(past_cap))

    def test_the_file_replaces_the_card_entry_the_worker_relayed(self):
        # Green 1's shape: the worker's copy lost every list to a boolean.
        self._write(self._file())
        relayed = {**self.IDENT, "topology": False, "workloads": False, "findings": [False], "gaps": []}
        state = self._state([relayed])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertEqual(len(entry["workloads"]), 1)
        self.assertEqual(entry["findings"][0]["check"], "probes-startup")
        self.assertEqual(h._malformed(entry), [])
        self.assertIn("| seeded-c | p | us-central1-a | t_sweep | 1 | yes |", h.compose(state, timed_out=False, now=NOW))

    def test_a_named_cluster_without_a_file_keeps_its_entry_with_a_gap(self):
        state = self._state([{**self.IDENT, "workloads": [], "findings": [], "gaps": []}])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertEqual(len(entry["gaps"]), 1)
        self.assertIn("is missing", entry["gaps"][0])
        self.assertIn(h.sweep_file_path(**self.IDENT), entry["gaps"][0])
        self.assertIn("no — see Gaps", h.compose(state, timed_out=False, now=NOW))

    def test_a_by_hand_audit_without_a_file_keeps_its_entry_without_a_gap(self):
        # The card's fallback where the collector cannot run: the SOP's full
        # object in the entry. No file is not a gap for it.
        by_hand = {k: v for k, v in self._file().items() if k not in (h.SWEEP_FILE_STAMP_AT, h.SWEEP_FILE_STAMP_SWEEP)}
        state = self._state([by_hand])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertEqual(entry, by_hand)
        self.assertIn("| seeded-c | p | us-central1-a | t_sweep | 1 | yes |", h.compose(state, timed_out=False, now=NOW))

    def test_a_relayed_boolean_object_is_not_a_by_hand_audit(self):
        state = self._state([{**self.IDENT, "topology": False, "workloads": False, "findings": False, "gaps": []}])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertIn("is missing", entry["gaps"][0])

    def test_the_fleet_check_and_the_sweep_line_carry_the_location(self):
        # Two clusters of one name in two locations: the audited one is listed
        # as the sweep's, the other is unreported; a pair key would hide it.
        twin = {**self.IDENT, "location": "europe-west1-b"}
        audit = {k: v for k, v in self._file().items() if k not in (h.SWEEP_FILE_STAMP_AT, h.SWEEP_FILE_STAMP_SWEEP)}
        state = self._state([audit])
        state["sweep"]["metadata"]["fleet"] = [dict(self.IDENT, status="RUNNING"), dict(twin, status="RUNNING")]
        text = h.compose(state, timed_out=False, now=NOW)
        self.assertIn("seeded-c (p, us-central1-a): no Cluster Agent card, so the sweep audited it itself", text)
        self.assertIn("seeded-c (p, europe-west1-b): listed in the fleet but no audit reported on it", text)
        self.assertNotIn("seeded-c (p, us-central1-a): listed in the fleet", text)
        [line] = h.finding_lines(audit)
        self.assertEqual((line["project"], line["location"], line["cluster"]), ("p", "us-central1-a", "seeded-c"))
        self.assertEqual(h.cluster_identity(audit), ("p", "us-central1-a", "seeded-c"))

    def test_a_past_cap_cluster_the_worker_did_not_name_takes_its_file(self):
        self._write(self._file())
        state = self._state([])
        agent = {"name": "cluster-p-seeded-c", "key": "k", "identity": dict(self.IDENT)}
        self.assertTrue(self._merge(state, past_cap=[agent]))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertEqual(entry["cluster"], "seeded-c")

    def test_a_past_cap_cluster_with_neither_name_nor_file_is_left_alone(self):
        state = self._state([])
        agent = {"name": "cluster-p-seeded-c", "key": "k", "identity": dict(self.IDENT)}
        self.assertTrue(self._merge(state, past_cap=[agent]))
        self.assertEqual(state["sweep"]["metadata"]["clusters"], [])

    def test_a_wrong_file_is_a_gap_not_an_audit(self):
        cases = {
            "not JSON": b"{not json",
            "not a JSON object": json.dumps([1, 2]).encode(),
            "names cluster 'other'": json.dumps(self._file(cluster="other")).encode(),
            "from sweep t_old": json.dumps(self._file(**{h.SWEEP_FILE_STAMP_SWEEP: "t_old"})).encode(),
            "before this sweep was filed": json.dumps(self._file(**{h.SWEEP_FILE_STAMP_AT: NOW - 600})).encode(),
            "carries no collected_at": json.dumps({k: v for k, v in self._file().items() if k != h.SWEEP_FILE_STAMP_AT}).encode(),
            f"over {h.SWEEP_FILE_MAX_BYTES} bytes": b"{" + b" " * h.SWEEP_FILE_MAX_BYTES + b"}",
        }
        for why, raw in cases.items():
            with self.subTest(why=why):
                self._write(raw)
                state = self._state([{**self.IDENT, "workloads": [], "findings": [], "gaps": []}])
                self.assertTrue(self._merge(state))
                [entry] = state["sweep"]["metadata"]["clusters"]
                self.assertEqual(entry["workloads"], [])
                self.assertIn(why, entry["gaps"][0])

    def test_an_unreachable_sandbox_asks_for_a_retry(self):
        self.sandbox.sandbox_enabled = lambda: True

        def unreachable(*_a, **_k):
            raise self.sandbox.SandboxUnavailable("ssh: no route")

        self.sandbox.read_bytes = unreachable
        state = self._state([{**self.IDENT, "workloads": [], "findings": [], "gaps": []}])
        self.assertFalse(self._merge(state))

    def test_a_read_that_ran_and_failed_is_a_gap(self):
        self.sandbox.sandbox_enabled = lambda: True

        def failed(*_a, **_k):
            raise self.sandbox.SandboxReadFailed("not a regular file")

        self.sandbox.read_bytes = failed
        state = self._state([{**self.IDENT, "workloads": [], "findings": [], "gaps": []}])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertIn("could not be read", entry["gaps"][0])

    def test_the_sandbox_read_is_byte_capped_and_as_the_terminal_login(self):
        self.sandbox.sandbox_enabled = lambda: True
        reads = []
        self.sandbox.read_bytes = lambda path, **kw: reads.append((path, kw)) or json.dumps(self._file()).encode()
        state = self._state([{**self.IDENT, "workloads": [], "findings": [], "gaps": []}])
        self.assertTrue(self._merge(state))
        [(path, kw)] = reads
        self.assertEqual(path, h.sweep_file_path(**self.IDENT))
        self.assertEqual(kw["max_bytes"], h.SWEEP_FILE_MAX_BYTES + 1)
        self.assertEqual(kw["principal"], "agent")
        self.assertEqual(len(state["sweep"]["metadata"]["clusters"][0]["workloads"]), 1)

    def test_cluster_agent_cards_are_never_touched(self):
        self._write(self._file())
        state = self._state([])
        card = {"id": "t_card", "status": "done", "key": "k", "title": "x",
                "metadata": {**self.IDENT, "workloads": [], "findings": []}, "block_reason": ""}
        state["clusters"] = [copy.deepcopy(card)]
        agent = {"name": "cluster-p-seeded-c", "key": "k", "identity": dict(self.IDENT)}
        self.assertTrue(self._merge(state, past_cap=[agent]))
        self.assertEqual(state["clusters"], [card])
        # The roster read puts the file under the sweep, not under the card.
        self.assertEqual(state["sweep"]["metadata"]["clusters"][0]["cluster"], "seeded-c")

    def test_two_clusters_of_one_name_in_two_locations_are_two_audits(self):
        # GKE names are unique per project and location; the files and the
        # merge are keyed on all three, so both are read.
        west = {"project": "p", "location": "europe-west1", "cluster": "seeded-c"}
        self._write(self._file())
        self._write(self._file(west), west)
        state = self._state([{**self.IDENT, "gaps": []}, {**west, "gaps": []}])
        self.assertTrue(self._merge(state))
        entries = state["sweep"]["metadata"]["clusters"]
        self.assertEqual([e["location"] for e in entries], ["us-central1-a", "europe-west1"])
        self.assertTrue(all(len(e["workloads"]) == 1 and not e["gaps"] for e in entries))

    def test_an_entry_without_a_location_and_two_roster_matches_keeps_its_copy(self):
        agents = [
            {"name": "a", "key": "ka", "identity": dict(self.IDENT)},
            {"name": "b", "key": "kb", "identity": {"project": "p", "location": "europe-west1", "cluster": "seeded-c"}},
        ]
        state = self._state([{"project": "p", "cluster": "seeded-c", "workloads": [], "findings": [], "gaps": []}])
        self.assertTrue(self._merge(state, past_cap=agents))
        copies = [e for e in state["sweep"]["metadata"]["clusters"] if e.get("gaps")]
        self.assertEqual(len(copies), 1)
        self.assertIn("roster has 2 clusters of that name", copies[0]["gaps"][0])

    def test_a_file_with_no_sweep_stamp_is_refused(self):
        self._write(self._file(**{h.SWEEP_FILE_STAMP_SWEEP: ""}))
        state = self._state([{**self.IDENT, "workloads": [], "findings": [], "gaps": []}])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertIn("carries no sweep_id", entry["gaps"][0])

    def test_a_roster_only_cluster_with_a_wrong_file_leaves_a_gap_under_the_sweep(self):
        self._write(self._file(**{h.SWEEP_FILE_STAMP_AT: NOW - 600}))
        state = self._state([])
        agent = {"name": "cluster-p-seeded-c", "key": "k", "identity": dict(self.IDENT)}
        self.assertTrue(self._merge(state, past_cap=[agent]))
        self.assertEqual(state["sweep"]["metadata"]["clusters"], [])
        [gap] = state["sweep"]["metadata"]["gaps"]
        self.assertIn("before this sweep was filed", gap)
        self.assertIn("the card did not name this cluster", gap)

    def test_an_entry_without_a_location_takes_the_rosters_and_one_row_results(self):
        # B1: the card named the cluster without its location; keyed by project and
        # cluster, the entry and the roster's identity are one cluster, one file, one row.
        self._write(self._file())
        state = self._state([{"project": "p", "cluster": "seeded-c", "gaps": ["worker note"]}])
        agent = {"name": "cluster-p-seeded-c", "key": "k", "identity": dict(self.IDENT)}
        self.assertTrue(self._merge(state, past_cap=[agent]))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertEqual(entry["location"], "us-central1-a")
        self.assertEqual(len(entry["workloads"]), 1)
        self.assertEqual(entry["gaps"], ["worker note"])  # the worker's gaps ride along
        self.assertEqual(h.compose(state, timed_out=False, now=NOW).count("| seeded-c | p |"), 1)

    def test_an_entry_without_a_location_anywhere_keeps_its_copy_with_a_gap(self):
        state = self._state([{"project": "p", "cluster": "seeded-c", "workloads": [], "findings": [], "gaps": []}])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertIn("names no location", entry["gaps"][0])

    def test_a_cluster_named_twice_keeps_the_first_entry_with_a_gap(self):
        self._write(self._file())
        first = {**self.IDENT, "workloads": [], "findings": [], "gaps": []}
        state = self._state([first, {**self.IDENT, "gaps": ["second"]}])
        self.assertTrue(self._merge(state))
        [entry] = state["sweep"]["metadata"]["clusters"]
        self.assertIn("names this cluster twice", entry["gaps"][0])
        self.assertEqual(entry["workloads"], [])

    def test_an_identity_that_is_not_a_bare_name_is_not_read(self):
        reads = []
        self.sandbox.sandbox_enabled = lambda: True
        self.sandbox.read_bytes = lambda path, **kw: reads.append(path) or None
        for bad in ({"cluster": "../etc"}, {"project": "p/q"}, {"location": ""}):
            with self.subTest(bad=bad):
                state = self._state([{**self.IDENT, **bad, "workloads": [], "findings": [], "gaps": []}])
                self.assertTrue(self._merge(state))
                [entry] = state["sweep"]["metadata"]["clusters"]
                self.assertTrue(any("bare name" in g or "no location" in g for g in entry["gaps"]), entry["gaps"])
        self.assertEqual(reads, [])


class HandOffTest(unittest.TestCase):
    _real_file_prioritize = staticmethod(h.file_prioritize)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.board = self.d / "kanban.db"
        self.scan_marker = self.d / ".bootstrap_scan_filed"
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\n")
        self.filed = []
        self.sandbox = types.SimpleNamespace(
            sandbox_enabled=lambda: False, TERMINAL_PRINCIPAL="agent", run=None,
            read_bytes=lambda *_a, **_k: None)
        patches = [
            mock.patch.object(h, "_board_path", lambda _d: self.board),
            mock.patch.object(h, "_sandbox", lambda: self.sandbox),
            mock.patch.object(h, "file_prioritize", self._file),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _file(self, _parse, stale=None):
        self.filed.append(1)
        return f"t_rank{len(self.filed)}"

    def _run(self, now=NOW, full_roster=None):
        return h.hand_off(self.d, self.scan_marker, None, now=now, full_roster=full_roster)

    def test_the_hand_off_reads_the_collectors_file_for_a_past_cap_cluster(self):
        # The worker named the cluster and nothing more (SOP step 4); the audit came by file.
        sweep_dir = self.d / Path(h.SWEEP_DIR).name
        sweep_dir.mkdir()
        ident = {"project": "p", "location": "us-central1-a", "cluster": "seeded-c"}
        obj = {**ident, "topology": {}, "workloads": [{"namespace": "shop", "name": "web", "kind": "Deployment",
               "replicas": "1/1", "probes": {"startup": True}, "telemetry": "none",
               "security_context": {"read_only_root_fs": True, "added_capabilities": []}}],
               "namespace_governance": [], "findings": [], "gaps": [],
               h.SWEEP_FILE_STAMP_AT: NOW - 10, h.SWEEP_FILE_STAMP_SWEEP: SWEEP}
        (sweep_dir / Path(h.sweep_file_path(**ident)).name).write_text(json.dumps(obj))
        _board(self.board, "done", {"clusters": [{**ident, "gaps": []}], "fleet": []}, [])
        self.assertEqual(self._run(), "t_rank1")
        raw = (self.d / "INVENTORY.raw.md").read_text()
        self.assertIn("| seeded-c | p | us-central1-a | t_sweep | 1 | yes |", raw)
        self.assertIn("| seeded-c | shop | web | Deployment | 1/1 | yes | none | yes |", raw)

    def test_a_carded_clusters_file_is_not_read_as_the_sweeps(self):
        # The roster entry whose key the marker lists as carded has its own
        # card; a file for it (a collector run by hand) must not become a sweep
        # row beside that card's.
        sweep_dir = self.d / Path(h.SWEEP_DIR).name
        sweep_dir.mkdir()
        ident = {"project": "p", "location": "us-central1-a", "cluster": "seeded-a"}
        obj = {**ident, "topology": {}, "workloads": [], "namespace_governance": [], "findings": [], "gaps": [],
               h.SWEEP_FILE_STAMP_AT: NOW - 10, h.SWEEP_FILE_STAMP_SWEEP: SWEEP}
        (sweep_dir / Path(h.sweep_file_path(**ident)).name).write_text(json.dumps(obj))
        key = "bootstrap-inventory-cluster-cluster-p-seeded-a-us-central1-a"
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\ncarded={key}\n")
        _board(self.board, "done", {"clusters": [], "fleet": []}, [])
        roster = [{"name": "cluster-p-seeded-a-us-central1-a", "key": key, "title": "t", "cluster_label": "c", "identity": ident}]
        # With every roster cluster carded and no card done, nothing was audited:
        # the hand-off writes the no-coverage report and files no ranking card.
        self.assertIsNone(self._run(full_roster=lambda: roster))
        raw = (self.d / "INVENTORY.raw.md").read_text()
        self.assertNotIn("| seeded-a | p | us-central1-a | t_sweep |", raw)
        self.assertIn("no cluster was audited", (self.d / "INVENTORY.md").read_text())

    def test_the_hand_off_reads_a_past_cap_file_the_card_did_not_name(self):
        # The roster leg: hand_off builds past_cap from full_roster minus the
        # carded keys and the file is read though the worker named nothing.
        sweep_dir = self.d / Path(h.SWEEP_DIR).name
        sweep_dir.mkdir()
        ident = {"project": "p", "location": "us-central1-a", "cluster": "seeded-c"}
        obj = {**ident, "topology": {}, "workloads": [{"namespace": "shop", "name": "web", "kind": "Deployment",
               "replicas": "1/1", "probes": {"startup": True}, "telemetry": "none",
               "security_context": {"read_only_root_fs": True, "added_capabilities": []}}],
               "namespace_governance": [], "findings": [], "gaps": [],
               h.SWEEP_FILE_STAMP_AT: NOW - 10, h.SWEEP_FILE_STAMP_SWEEP: SWEEP}
        (sweep_dir / Path(h.sweep_file_path(**ident)).name).write_text(json.dumps(obj))
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\ncarded=\n")
        _board(self.board, "done", {"clusters": [], "fleet": []}, [])
        roster = [{"name": "cluster-p-seeded-c-us-central1-a", "key": "bootstrap-inventory-cluster-cluster-p-seeded-c-us-central1-a",
                   "title": "t", "cluster_label": "c", "identity": ident}]
        self.assertEqual(self._run(full_roster=lambda: roster), "t_rank1")
        raw = (self.d / "INVENTORY.raw.md").read_text()
        self.assertIn("| seeded-c | p | us-central1-a | t_sweep | 1 | yes |", raw)

    def _run_roster(self, roster, now=NOW):
        import bootstrap_scan_gate

        return h.hand_off(self.d, self.scan_marker, bootstrap_scan_gate._parse_task_id, roster=roster, now=now)

    def _run_with_parser(self):
        import bootstrap_scan_gate

        return h.hand_off(self.d, self.scan_marker, bootstrap_scan_gate._parse_task_id, now=NOW)

    def test_waits_while_a_cluster_card_is_running(self):
        _board(self.board, clusters=_all_done() + [("t_running", "running", None, "")])
        self.assertIsNone(self._run())
        self.assertFalse((self.d / "INVENTORY.raw.md").exists())
        self.assertEqual(self.filed, [])

    def test_waits_while_the_sweep_is_still_running(self):
        _board(self.board, sweep_status="running", clusters=_all_done())
        self.assertIsNone(self._run())

    def test_settled_cards_get_a_raw_file_and_one_ranking_card(self):
        _board(self.board, clusters=_all_done())
        self.assertEqual(self._run(), "t_rank1")
        inventory_findings.parse_block((self.d / "INVENTORY.raw.md").read_text())
        self.assertEqual(self._run(), None)  # once only
        self.assertEqual(self.filed, [1])

    def test_a_re_armed_sweep_gets_its_own_hand_off(self):
        _board(self.board, clusters=_all_done())
        self._run()
        (self.d / h.HANDOFF_MARKER).write_text("sweep=t_older\ntask_id=t_rank0\n")
        self.assertEqual(self._run(), "t_rank2")

    def test_the_deadline_hands_off_what_settled(self):
        _board(self.board, clusters=_all_done() + [("t_stuck", "ready", None, "")])
        limit = h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * (len(_all_done()) + 1)
        self.assertIsNone(self._run(now=NOW - 60 + h.DEADLINE_SECONDS))
        self.assertEqual(self._run(now=NOW - 60 + limit), "t_rank1")
        text = (self.d / "INVENTORY.raw.md").read_text()
        self.assertIn("t_stuck): still ready when the hand-off ran", text)
        self.assertIn("stopped waiting", text)

    def test_a_blocked_sweep_waits_for_the_deadline(self):
        _board(self.board, sweep_status="blocked", clusters=_all_done())
        self.assertIsNone(self._run())
        self.assertEqual(self.filed, [])
        limit = h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * len(_all_done())
        self.assertEqual(self._run(now=NOW - 60 + limit), "t_rank1")
        self.assertIn("blocked —", (self.d / "INVENTORY.raw.md").read_text())

    def test_no_cluster_audited_is_reported_not_ranked(self):
        # No Cluster Agents and a sweep that completed with nothing: ranked, the
        # empty raw file would read as a clean environment.
        _board(self.board, clusters=[])
        self.assertIsNone(self._run_roster([]))
        self.assertEqual(self.filed, [])
        report = (self.d / "INVENTORY.md").read_text()
        self.assertIn("no cluster was audited", report)
        self.assertIn("the sweep reported no fleet list", report)
        self.assertIn("task_id=none", (self.d / h.HANDOFF_MARKER).read_text())
        (self.d / "INVENTORY.md").unlink()
        self.assertIsNone(self._run_roster([]))
        self.assertFalse((self.d / "INVENTORY.md").exists())
        # Nothing is selected, so nothing reads the limits.
        self.assertFalse((self.d / "INVENTORY.limits.json").exists())

    def test_the_ranking_card_gets_the_limits_this_pod_is_set_to(self):
        _board(self.board, clusters=_all_done())
        with mock.patch.dict(os.environ, {"FINDINGS_FIRST_REPORT_CRITICALS": "3"}):
            self.assertEqual(self._run(), "t_rank1")
        limits = json.loads((self.d / "INVENTORY.limits.json").read_text())
        self.assertEqual(limits["first_report_criticals"], 3)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "limits.json"
            path.write_text(json.dumps(limits))
            self.assertEqual(inventory_findings.read_limits(str(path)).first_report_criticals, 3)
        # Not in the body, the card's identity: a changed limit would archive a live card.
        self.assertNotIn("3", h._prioritize_body())

    def test_an_unset_limit_writes_the_default(self):
        _board(self.board, clusters=_all_done())
        with mock.patch.dict(os.environ, {"FINDINGS_FIRST_REPORT_CRITICALS": ""}):
            self._run()
        limits = json.loads((self.d / "INVENTORY.limits.json").read_text())
        self.assertEqual(limits["first_report_criticals"], inventory_findings.fq.DEFAULT_FIRST_REPORT_CRITICALS)

    def test_no_ranking_card_without_the_limits_file(self):
        _board(self.board, clusters=_all_done())
        real = h.write_raw
        with mock.patch.object(h, "write_raw", lambda d, text, path=h.RAW_PATH: path != h.LIMITS_PATH and real(d, text, path)):
            self.assertIsNone(self._run())
        self.assertEqual(self.filed, [])
        self.assertEqual(self._run(), "t_rank1")

    def test_the_no_coverage_report_lists_only_the_first_gaps(self):
        raw = "# r\n\n## Gaps\n\n" + "".join(f"- gap {i}\n" for i in range(25)) + "\n## Machine-Readable Findings\n"
        report = h.no_coverage_report(raw)
        self.assertIn("- gap 9\n", report)
        self.assertNotIn("- gap 10", report)
        self.assertIn("15 more in the full record.", report)
        self.assertNotIn("Machine-Readable", report)

    def test_a_sweep_audit_written_as_one_object_counts(self):
        # A single-cluster install with no Cluster Agents: the sweep's own audit,
        # written as an object where the SOP asks for a list.
        audit = {"project": "p", "cluster": "c", "workloads": [], "findings": [], "gaps": []}
        _board(self.board, sweep_meta={"clusters": audit, "fleet": [{"project": "p", "cluster": "c"}]}, clusters=[])
        self.assertEqual(self._run_roster([]), "t_rank1")
        self.assertFalse((self.d / "INVENTORY.md").exists())
        self.assertNotIn("no audit reported on it", (self.d / "INVENTORY.raw.md").read_text())

    def test_an_empty_value_of_the_wrong_type_is_not_a_gap(self):
        meta = {"project": "p", "cluster": "c", "workloads": [], "findings": "", "gaps": {}}
        _board(self.board, clusters=[("t_odd", "done", meta, "")])
        self.assertEqual(self._run(), "t_rank1")
        raw = (self.d / "INVENTORY.raw.md").read_text()
        self.assertNotIn("not a list", raw)
        self.assertIn("| t_odd | 0 | yes |", raw)

    def test_a_gaps_heading_inside_a_value_is_not_the_section(self):
        raw = "# r\n\n| x | telemetry ## Gaps\n- not this |\n\n## Gaps\n\n- the real gap\n\n## Machine-Readable Findings\n"
        report = h.no_coverage_report(raw)
        self.assertIn("- the real gap", report)
        self.assertNotIn("not this", report)

    def test_a_list_field_of_the_wrong_type_is_a_gap_not_a_clean_cluster(self):
        meta = {"project": "p", "cluster": "c", "workloads": [{"name": "w"}], "findings": "buildkit runs privileged",
                "gaps": {"reason": "ssh exit 255"}}
        _board(self.board, clusters=[("t_odd", "done", meta, "")])
        self.assertEqual(self._run(), "t_rank1")
        raw = (self.d / "INVENTORY.raw.md").read_text()
        self.assertIn("c (t_odd): `findings` was a str, not a list, so nothing from it is listed", raw)
        self.assertIn("c (t_odd): `gaps` was a dict, not a list", raw)
        self.assertIn("| t_odd | 1 | no — see Gaps |", raw)

    def test_one_archived_cluster_card_only_skips_that_cluster(self):
        _board(self.board, clusters=_all_done() + [("t_gone", "archived", None, "")])
        self.assertEqual(self._run(), "t_rank1")
        self.assertIn("1 cluster card(s) were archived before they reported", (self.d / "INVENTORY.raw.md").read_text())

    def test_every_cluster_card_archived_cancels_the_hand_off(self):
        _board(self.board, clusters=[(tid, "archived", meta, "") for tid, _, meta, _ in _all_done()])
        (self.d / "INVENTORY.raw.md").write_text("planted")
        self.assertIsNone(self._run(now=NOW + 10 * h.DEADLINE_SECONDS))
        self.assertEqual(self.filed, [])
        self.assertEqual((self.d / "INVENTORY.raw.md").read_text(), "planted")
        self.assertFalse((self.d / "INVENTORY.md").exists())

    def test_a_report_already_written_is_left_for_delivery(self):
        # Upgraded mid-delivery: the previous design's sweep wrote both files and
        # completed with no metadata; the user has not spoken yet.
        _board(self.board, sweep_meta={}, clusters=[])
        (self.d / "INVENTORY.raw.md").write_text("old raw")
        (self.d / "INVENTORY.md").write_text("ranked report")
        self.assertIsNone(self._run_roster([]))
        self.assertEqual((self.d / "INVENTORY.md").read_text(), "ranked report")
        self.assertEqual((self.d / "INVENTORY.raw.md").read_text(), "old raw")
        self.assertFalse((self.d / h.HANDOFF_MARKER).exists())
        self.assertEqual(self.filed, [])

    def test_the_report_check_reads_the_sandbox(self):
        _board(self.board, clusters=_all_done())
        self.sandbox.sandbox_enabled = lambda: True
        self.sandbox.run = lambda *_a, **_k: types.SimpleNamespace(returncode=0, stderr="")
        reads = []
        self.sandbox.read_bytes = lambda path, **kw: reads.append((path, kw)) or b"#"
        self.assertIsNone(self._run())
        self.assertEqual(reads[0][0], h.REPORT_PATH)
        self.assertEqual(reads[0][1]["principal"], "agent")

        def unreachable(*_a, **_k):
            raise RuntimeError("ssh exit 255")

        self.sandbox.read_bytes = unreachable
        self.assertIsNone(self._run())
        self.assertEqual(self.filed, [])

    def test_a_raw_file_already_in_place_is_rebuilt_from_the_cards(self):
        _board(self.board, clusters=_all_done())
        (self.d / "INVENTORY.raw.md").write_text("# report a model typed, no findings block\n")
        self.assertEqual(self._run(), "t_rank1")
        inventory_findings.parse_block((self.d / "INVENTORY.raw.md").read_text())

    def test_a_marker_without_filed_at_times_out_from_its_own_timestamp(self):
        _board(self.board, clusters=_all_done() + [("t_stuck", "ready", None, "")])
        self.scan_marker.write_text(f"task_id={SWEEP}\n")
        old = NOW - 10 * h.DEADLINE_SECONDS
        os.utime(self.scan_marker, (old, old))
        self.assertEqual(self._run(), "t_rank1")

    def test_a_filed_at_in_milliseconds_times_out_from_its_own_timestamp(self):
        # Read as seconds it would lie in the far future, and the deadline would never arrive.
        _board(self.board, clusters=_all_done() + [("t_stuck", "ready", None, "")])
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={int(NOW * 1000)}\n")
        old = NOW - 10 * h.DEADLINE_SECONDS
        os.utime(self.scan_marker, (old, old))
        self.assertEqual(self._run(), "t_rank1")

    def test_metadata_of_the_wrong_type_does_not_raise(self):
        meta = {"project": "p", "cluster": "c", "workloads": 12, "findings": "none", "gaps": 3,
                "topology": {"node_pools": "default"}}
        _board(self.board, sweep_meta={"clusters": 5, "fleet": "x"}, clusters=[("t_odd", "done", meta, "")])
        self.assertEqual(self._run(), "t_rank1")
        inventory_findings.parse_block((self.d / "INVENTORY.raw.md").read_text())

    def _agent(self, tid):
        return {"name": f"cluster-{tid}", "key": f"{h.CLUSTER_KEY_PREFIX}{tid}",
                "title": f"Report cluster inventory: {tid}", "cluster_label": f"`{tid}`"}

    def _stub_kanban(self, sent, reply='{"id": "t_new"}'):
        kanban = types.ModuleType("hermes_cli.kanban")
        kanban.run_slash = lambda cmd: sent.append(cmd) or reply
        pkg = types.ModuleType("hermes_cli")
        pkg.kanban = kanban
        return mock.patch.dict(sys.modules, {"hermes_cli": pkg, "hermes_cli.kanban": kanban})

    def test_the_gate_files_a_card_for_each_cluster_agent_without_one(self):
        _board(self.board, clusters=_all_done()[:1])
        have = _all_done()[0][0]
        sent = []
        roster = [self._agent(have), self._agent("t_missing")]
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster(roster))
        self.assertEqual(len(sent), 1)
        argv = shlex.split(sent[0])
        self.assertEqual(argv[argv.index("--idempotency-key") + 1], f"{h.CLUSTER_KEY_PREFIX}t_missing")
        self.assertEqual(argv[argv.index("--assignee") + 1], "cluster-t_missing")
        self.assertIn("cluster_inventory_audit_sop.md", argv[argv.index("--body") + 1])
        self.assertEqual(self.filed, [])

    def test_onboarding_cards_are_stamped_chat_by_a_minted_ticket_never_an_argument(self):
        _board(self.board, clusters=[])
        sent, seen, minted = [], [], []
        origin = types.ModuleType("hermes_cli.kanban_origin")

        held = []

        @contextlib.contextmanager
        def writer_ticket(value):
            minted.append(value)
            held.append("t1cket")
            try:
                yield "t1cket"
            finally:
                held.pop()

        origin.writer_ticket = writer_ticket
        kanban_stub = self._stub_kanban(sent, reply=json.dumps({"id": "t_new"}))
        with kanban_stub, mock.patch.dict(sys.modules, {"hermes_cli.kanban_origin": origin}):
            sys.modules["hermes_cli"].kanban_origin = origin
            kanban = sys.modules["hermes_cli.kanban"]
            reply = kanban.run_slash
            kanban.run_slash = lambda cmd: seen.append(held[-1] if held else None) or reply(cmd)
            self.assertIsNone(self._run_roster([self._agent("t_a")]))
        self.assertEqual(minted, ["chat"])
        self.assertEqual(h.CARD_ORIGIN, "chat")
        self.assertEqual(seen, ["t1cket"])
        self.assertNotIn("--origin", sent[0])

    def test_a_sweep_that_filed_no_cards_does_not_report_a_clean_fleet(self):
        # The live failure: a done sweep with no cluster cards at all.
        _board(self.board, clusters=[])
        sent = []
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster([self._agent("t_a"), self._agent("t_b")]))
        self.assertEqual(len(sent), 2)
        self.assertFalse((self.d / "INVENTORY.raw.md").exists())
        self.assertEqual(self.filed, [])

    def test_the_first_run_cap_bounds_the_cards_one_sweep_files(self):
        # #3702: a roster past the cap files the cap's worth, and the rest are
        # left to the sweep rather than counted as unfiled.
        _board(self.board, clusters=[])
        (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).write_text("3\n")
        sent = []
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster([self._agent(f"t_{i}") for i in range(10)]))
        self.assertEqual(len(sent), 3)

    def test_the_cap_counts_cards_already_filed_for_the_sweep(self):
        # A roster that changes between ticks cannot file past the cap: two
        # cards are on the board, so a cap of three files one more.
        _board(self.board, clusters=_all_done()[:2])
        (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).write_text("3")
        sent = []
        roster = [self._agent(f"t_new{i}") for i in range(5)]
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster(roster))
        self.assertEqual(len(sent), 1)

    def test_an_agent_past_the_cap_is_not_a_card_the_gate_could_not_file(self):
        # #3702: the cap's worth of cards are on the board and done and the sweep
        # finished, so the hand-off goes ahead; the agents past the cap were left
        # to the sweep, so the raw report has no unfiled-card gap for them.
        _board(self.board, clusters=_all_done())
        (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).write_text(str(len(_all_done())))
        roster = [self._agent(tid) for tid, _, _, _ in _all_done()] + [self._agent(f"t_past{i}") for i in range(3)]
        sent = []
        with self._stub_kanban(sent):
            self.assertEqual(self._run_roster(roster), "t_rank1")
        self.assertEqual(sent, [])
        self.assertNotIn("could not file this Cluster Agent's card", (self.d / "INVENTORY.raw.md").read_text())

    def test_the_deadline_budgets_for_the_agents_the_marker_left_uncarded(self):
        # #3702: the gate's marker records the agents past the cap, and the
        # hand-off waits five more minutes for each before it stops waiting.
        uncarded = 4
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\nuncarded={uncarded}\n")
        _board(self.board, clusters=_all_done() + [("t_stuck", "running", None, "")])
        unbudgeted = h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * (len(_all_done()) + 1)
        budgeted = unbudgeted + h.DEADLINE_PER_CARD_SECONDS * uncarded
        self.assertIsNone(self._run(now=NOW - 60 + unbudgeted))
        self.assertIsNone(self._run(now=NOW - 60 + budgeted - 1))
        self.assertFalse((self.d / "INVENTORY.raw.md").exists())
        self.assertEqual(self._run(now=NOW - 60 + budgeted), "t_rank1")
        self.assertIn("stopped waiting", (self.d / "INVENTORY.raw.md").read_text())

    def _mid_sweep(self, marker_cap):
        # Six of the sweep's cluster cards are on the board, four more agents
        # are ready, and the operator has since raised the file to 20.
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\nuncarded=4\n{marker_cap}")
        _board(self.board, clusters=[(f"t_{i}", "running", None, "") for i in range(6)])
        (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).write_text("20\n")
        sent = []
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster([self._agent(f"t_{i}") for i in range(10)]))
        return sent

    def test_a_cap_raised_mid_sweep_files_no_more_cards(self):
        # #3702: the sweep card told its worker to audit the four past cap 6;
        # carding them now would audit them twice.
        self.assertEqual(self._mid_sweep("cap=6\n"), [])

    def test_a_sweep_marker_without_a_cap_falls_back_to_the_file(self):
        # A sweep filed by an older build records no cap= and keeps the file's.
        self.assertEqual(len(self._mid_sweep("")), 4)

    def _carded_run(self, carded, clusters, roster, cap=3):
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\ncap={cap}\ncarded={carded}\n")
        self.board.unlink(missing_ok=True)
        _board(self.board, clusters=clusters)
        sent = []
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster([self._agent(t) for t in roster]))
        return [shlex.split(cmd)[shlex.split(cmd).index("--idempotency-key") + 1] for cmd in sent]

    def test_a_failed_carded_create_is_retried_and_a_newly_ready_profile_gets_none(self):
        # #3702: t_3's create failed on the filing tick, and t_0, which sorts
        # first, has become ready since. The sweep card gave t_0 to its worker,
        # so the free slot goes to t_3 alone.
        carded = ",".join(f"{h.CLUSTER_KEY_PREFIX}t_{i}" for i in (1, 2, 3))
        running = [(f"t_{i}", "running", None, "") for i in (1, 2)]
        self.assertEqual(self._carded_run(carded, running, ["t_0", "t_1", "t_2", "t_3"]),
                         [f"{h.CLUSTER_KEY_PREFIX}t_3"])

    def test_a_stray_cluster_card_takes_no_carded_agents_slot(self):
        # #3702: cap 3 over a, b, c; a's create failed, b and c are on the board,
        # and so is a card for x, which the sweep card never listed. Counting x
        # against the cap would leave a without a card for the whole sweep.
        carded = ",".join(f"{h.CLUSTER_KEY_PREFIX}t_{n}" for n in "abc")
        clusters = [(f"t_{n}", "running", None, "") for n in "bcx"]
        self.assertEqual(self._carded_run(carded, clusters, ["t_a", "t_b", "t_c"], cap=3),
                         [f"{h.CLUSTER_KEY_PREFIX}t_a"])

    def test_an_archived_carded_card_frees_no_slot_for_an_unlisted_profile(self):
        carded = f"{h.CLUSTER_KEY_PREFIX}t_1,{h.CLUSTER_KEY_PREFIX}t_2"
        clusters = [("t_1", "running", None, ""), ("t_2", "archived", None, "")]
        self.assertEqual(self._carded_run(carded, clusters, ["t_0", "t_1", "t_2"], cap=2), [])

    def test_a_boolean_where_a_list_belongs_is_malformed(self):
        # Green 1 of #4115: a worker relayed the collector's object with
        # `workloads: false` and `findings: [false, ...]`; a falsy bool must not
        # read as "none" and leave the Coverage row saying scanned in full.
        meta = {"project": "p", "cluster": "c", "workloads": False, "findings": [False, False], "gaps": False}
        bad = dict(h._malformed(meta))
        self.assertEqual(bad.get("workloads"), "bool")
        self.assertEqual(bad.get("gaps"), "bool")
        self.assertNotIn("findings", bad)  # a list, its items dropped as unnamed findings
        self.assertEqual(h._malformed({"project": "p", "cluster": "c", "workloads": 0, "findings": ""}), [])

    def test_workloads_that_are_not_objects_are_not_counted(self):
        meta = {"project": "p", "cluster": "c", "location": "l", "workloads": [False, "x", {"namespace": "n", "name": "w"}],
                "findings": [], "topology": {}}
        state = {"sweep": {"id": "t_s", "status": "done", "block_reason": "", "metadata": {"clusters": [meta], "fleet": []}},
                 "clusters": [], "archived_clusters": 0}
        raw = h.compose(state, timed_out=False, now=NOW)
        self.assertIn("| c | p | l | t_s | 1 | no — see Gaps |", raw)
        self.assertIn("c (t_s): 2 reported workload(s) were not objects, so they are neither counted nor listed", raw)

    def test_a_malformed_carded_list_narrows_and_never_widens(self):

        # Entries that are not cluster card keys are dropped; a list with none
        # left files nothing rather than falling back to the cap alone.
        roster = ["t_0", "t_1", "t_2"]
        self.assertEqual(self._carded_run(f"garbage,,bootstrap-inventory-other-t_0,{h.CLUSTER_KEY_PREFIX}t_1", [], roster),
                         [f"{h.CLUSTER_KEY_PREFIX}t_1"])
        for carded in ("!!", "-", f"{h.CLUSTER_KEY_PREFIX}t_0;rm"):
            with self.subTest(carded=carded):
                self.assertEqual(self._carded_run(carded, [], roster), [])

    def test_a_marker_without_carded_keeps_the_cap_as_the_only_bound(self):
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\ncap=2\n")
        _board(self.board, clusters=[])
        sent = []
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster([self._agent(f"t_{i}") for i in range(4)]))
        self.assertEqual(len(sent), 2)

    def _unpinned_at(self, now, full_roster):
        # #3702: a marker that pinned nothing (an empty or failed listing at
        # filing), cap 6, six cluster cards, and 200 ready agents now.
        self.scan_marker.write_text(f"task_id={SWEEP}\nfiled_at={NOW - 60}\ncap=6\n")
        self.board.unlink(missing_ok=True)
        # Four done with findings and two still running: six cards, so the
        # timed-out hand-off has audits to rank.
        _board(self.board, clusters=_all_done() + [(f"t_run{i}", "running", None, "") for i in range(2)])
        with self._stub_kanban([]):
            return h.hand_off(self.d, self.scan_marker, None, roster=[], now=now, full_roster=full_roster)

    def test_an_unpinned_sweep_budgets_the_live_roster_past_the_cap(self):
        roster = [self._agent(f"t_{i:03d}") for i in range(200)]
        filed_at = NOW - 60
        self.assertEqual(h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * (6 + 194), 63600)
        self.assertIsNone(self._unpinned_at(filed_at + h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * 6 + 1, lambda: roster))
        self.assertIsNone(self._unpinned_at(filed_at + 63600 - 1, lambda: roster))
        self.assertFalse((self.d / "INVENTORY.raw.md").exists())
        self.assertEqual(self._unpinned_at(filed_at + 63600, lambda: roster), "t_rank1")
        self.assertIn("stopped waiting", (self.d / "INVENTORY.raw.md").read_text())

    def test_a_full_roster_that_raises_reads_as_no_live_budget(self):
        def broken():
            raise OSError("profiles unreadable")

        with mock.patch.object(h, "_log"):
            self.assertEqual(
                self._unpinned_at(NOW - 60 + h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * 6, broken), "t_rank1"
            )

    def test_a_pinned_marker_ignores_the_live_roster(self):
        marker = self.d / "pinned"
        roster = [self._agent(f"t_{i}") for i in range(200)]
        marker.write_text("task_id=t\ncap=6\nuncarded=4\n")
        self.assertEqual(h.uncarded_budget(marker, 6, roster), 4)
        marker.write_text(f"task_id=t\ncap=6\ncarded={h.CLUSTER_KEY_PREFIX}t_0\n")
        self.assertEqual(h.uncarded_budget(marker, 6, roster), 0)
        marker.write_text("task_id=t\ncap=6\n")
        self.assertEqual(h.uncarded_budget(marker, 6, roster), 194)
        self.assertEqual(h.uncarded_budget(marker, 6, None), 0)
        self.assertEqual(h.uncarded_budget(marker, 6, [self._agent("t")] * 5000), h.FIRST_RUN_UNCARDED_MAX)

    def test_a_roster_under_the_cap_files_every_card(self):
        _board(self.board, clusters=[])
        sent = []
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster([self._agent(f"t_{i}") for i in range(h.FIRST_RUN_CLUSTER_CARDS - 1)]))
        self.assertEqual(len(sent), h.FIRST_RUN_CLUSTER_CARDS - 1)

    def test_an_archived_cluster_card_is_not_filed_again(self):
        _board(self.board, clusters=_all_done() + [("t_gone", "archived", None, "")])
        sent = []
        roster = [self._agent(tid) for tid, _, _, _ in _all_done()] + [self._agent("t_gone")]
        with self._stub_kanban(sent):
            self.assertEqual(self._run_roster(roster), "t_rank1")
        self.assertEqual(sent, [])

    def test_a_card_the_gate_could_not_file_holds_the_hand_off_then_is_a_gap(self):
        _board(self.board, clusters=_all_done())
        roster = [self._agent(tid) for tid, _, _, _ in _all_done()] + [self._agent("t_lost")]
        with self._stub_kanban([], reply="board unavailable"):
            self.assertIsNone(self._run_roster(roster))
            limit = h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * len(_all_done())
            self.assertEqual(self._run_roster(roster, now=NOW - 60 + limit), "t_rank1")
        self.assertIn("Report cluster inventory: t_lost: the gate could not file", (self.d / "INVENTORY.raw.md").read_text())

    def test_an_earlier_runs_open_card_does_not_hold_the_hand_off_forever(self):
        _board(self.board, clusters=_all_done())
        conn = sqlite3.connect(self.board)
        conn.execute("INSERT INTO tasks (id, status, idempotency_key, title, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("t_old", "running", f"{h.CLUSTER_KEY_PREFIX}t_old", "old", SWEEP_CREATED - 100))
        conn.commit()
        conn.close()
        roster = [self._agent(tid) for tid, _, _, _ in _all_done()] + [self._agent("t_old")]
        sent = []
        with self._stub_kanban(sent):
            self.assertIsNone(self._run_roster(roster))
        self.assertEqual(sent[0], "archive t_old")
        argv = shlex.split(sent[1])
        self.assertEqual(argv[argv.index("--idempotency-key") + 1], f"{h.CLUSTER_KEY_PREFIX}t_old")

    def test_an_earlier_runs_ranking_card_is_archived_before_filing(self):
        _board(self.board, clusters=_all_done())
        conn = sqlite3.connect(self.board)
        conn.execute("INSERT INTO tasks (id, status, idempotency_key, title, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("t_oldrank", "blocked", h.PRIORITIZE_KEY, "old ranking", SWEEP_CREATED - 100))
        conn.commit()
        conn.close()
        sent = []
        with self._stub_kanban(sent, reply='{"id": "t_newrank"}'), \
                mock.patch.object(h, "file_prioritize", HandOffTest._real_file_prioritize):
            self.assertEqual(self._run_with_parser(), "t_newrank")
        self.assertEqual(sent[0], "archive t_oldrank")

    def test_an_archive_the_board_ignored_is_a_gap_not_a_filed_card(self):
        _board(self.board, clusters=_all_done())
        conn = sqlite3.connect(self.board)
        conn.execute("INSERT INTO tasks (id, status, idempotency_key, title, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("t_old", "running", f"{h.CLUSTER_KEY_PREFIX}t_old", "old", SWEEP_CREATED - 100))
        conn.commit()
        conn.close()
        roster = [self._agent(tid) for tid, _, _, _ in _all_done()] + [self._agent("t_old")]
        # The archive's error comes back as text; the create returns the old card.
        with self._stub_kanban([], reply='{"id": "t_old"}'):
            limit = h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * len(_all_done())
            self.assertIsNone(self._run_roster(roster))
            self.assertEqual(self._run_roster(roster, now=NOW - 60 + limit), "t_rank1")
        self.assertIn("card t_old holds this Cluster Agent's key and could not be archived",
                      (self.d / "INVENTORY.raw.md").read_text())

    def test_a_ranking_card_the_archive_left_is_not_recorded(self):
        _board(self.board, clusters=_all_done())
        conn = sqlite3.connect(self.board)
        conn.execute("INSERT INTO tasks (id, status, idempotency_key, title, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("t_oldrank", "blocked", h.PRIORITIZE_KEY, "old ranking", SWEEP_CREATED - 100))
        conn.commit()
        conn.close()
        with self._stub_kanban([], reply='{"id": "t_oldrank"}'), \
                mock.patch.object(h, "file_prioritize", HandOffTest._real_file_prioritize):
            self.assertIsNone(self._run_with_parser())
        self.assertFalse((self.d / h.HANDOFF_MARKER).exists())

    def test_a_failed_or_cancelled_sweep_is_a_gap(self):
        for status in ("failed", "cancelled"):
            _board(self.board, sweep_status=status, clusters=_all_done())
            self.assertEqual(self._run(), f"t_rank{len(self.filed)}")
            raw = (self.d / "INVENTORY.raw.md").read_text()
            self.assertIn(f"sweep {SWEEP} {status}: the fleet list and any agent-less audits are missing", raw)
            self.board.unlink()
            (self.d / h.HANDOFF_MARKER).unlink()

    def _ranking_card(self, tid, status, created_at, body="Rank the inventory now."):
        conn = sqlite3.connect(self.board)
        conn.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?)",
                     (tid, status, h.PRIORITIZE_KEY, "early ranking", created_at, body))
        conn.commit()
        conn.close()

    def test_a_ranking_card_the_hand_off_did_not_file_is_replaced(self):
        # A sweep worker that filed the key itself: newer than the sweep, in
        # any status, including running before the raw file exists.
        for status in ("todo", "running", "blocked", "done"):
            _board(self.board, clusters=_all_done())
            self._ranking_card("t_early", status, SWEEP_CREATED + 50)
            sent = []
            with self._stub_kanban(sent, reply='{"id": "t_newrank"}'), \
                    mock.patch.object(h, "file_prioritize", HandOffTest._real_file_prioritize):
                self.assertEqual(self._run_with_parser(), "t_newrank", status)
            self.assertEqual(sent[0], "archive t_early", status)
            self.board.unlink()
            (self.d / h.HANDOFF_MARKER).unlink()

    def test_an_earlier_runs_own_ranking_card_is_replaced(self):
        # Same body, filed for the previous sweep: not this sweep's card.
        _board(self.board, clusters=_all_done())
        self._ranking_card("t_prev", "blocked", SWEEP_CREATED - 100, body=h._prioritize_body())
        sent = []
        with self._stub_kanban(sent, reply='{"id": "t_newrank"}'), \
                mock.patch.object(h, "file_prioritize", HandOffTest._real_file_prioritize):
            self.assertEqual(self._run_with_parser(), "t_newrank")
        self.assertEqual(sent[0], "archive t_prev")

    def test_the_hand_offs_own_unrecorded_ranking_card_is_kept(self):
        # A tick that filed the card but failed to record it finds it again,
        # whatever became of it, so a blocked one is not re-filed every tick.
        for status in ("running", "blocked"):
            _board(self.board, clusters=_all_done())
            self._ranking_card("t_mine", status, SWEEP_CREATED + 50, body=h._prioritize_body())
            sent = []
            with self._stub_kanban(sent, reply='{"id": "t_mine"}'), \
                    mock.patch.object(h, "file_prioritize", HandOffTest._real_file_prioritize):
                self.assertEqual(self._run_with_parser(), "t_mine", status)
            self.assertFalse(any(cmd.startswith("archive") for cmd in sent), status)
            self.board.unlink()
            (self.d / h.HANDOFF_MARKER).unlink()

    def test_a_sweep_in_triage_reports_its_reason(self):
        _board(self.board, sweep_status="triage", clusters=_all_done())
        conn = sqlite3.connect(self.board)
        conn.execute("INSERT INTO task_events (task_id, kind, payload) VALUES (?, 'blocked', ?)",
                     (SWEEP, json.dumps({"reason": "cannot list clusters"})))
        conn.commit()
        conn.close()
        state = h.read_board(self.board, SWEEP)
        text = h.compose(state, timed_out=True, now=NOW)
        self.assertIn(f"sweep {SWEEP} triage — cannot list clusters", text)
        self.assertNotIn("was still", text)

    def test_a_failed_or_cancelled_sweep_settles(self):
        for status in ("failed", "cancelled"):
            _board(self.board, sweep_status=status, clusters=_all_done())
            self.assertTrue(h.settled(h.read_board(self.board, SWEEP)), status)
            self.board.unlink()

    def test_the_ranking_card_is_filed_with_its_key(self):
        _board(self.board, clusters=_all_done())
        sent = []
        kanban = types.ModuleType("hermes_cli.kanban")
        kanban.run_slash = lambda cmd: sent.append(cmd) or '{"id": "t_real"}'
        pkg = types.ModuleType("hermes_cli")
        pkg.kanban = kanban
        with mock.patch.dict(sys.modules, {"hermes_cli": pkg, "hermes_cli.kanban": kanban}), \
                mock.patch.object(h, "file_prioritize", HandOffTest._real_file_prioritize):
            self.assertEqual(self._run_with_parser(), "t_real")
        argv = shlex.split(sent[0])
        self.assertEqual(argv[argv.index("--idempotency-key") + 1], h.PRIORITIZE_KEY)
        self.assertEqual(argv[argv.index("--assignee") + 1], h.ASSIGNEE)

    def test_an_archived_sweep_is_left_alone_even_past_the_deadline(self):
        _board(self.board, sweep_status="archived", clusters=_all_done())
        self.assertIsNone(self._run(now=NOW + 10 * h.DEADLINE_SECONDS))
        self.assertFalse((self.d / "INVENTORY.raw.md").exists())
        self.assertEqual(self.filed, [])

    def test_no_ranking_card_without_a_raw_file(self):
        _board(self.board, clusters=_all_done())
        with mock.patch.object(h, "write_raw", lambda *_a: False):
            self.assertIsNone(self._run())
        self.assertEqual(self.filed, [])
        self.assertFalse((self.d / h.HANDOFF_MARKER).exists())

    def test_a_failed_filing_leaves_the_next_tick_to_retry(self):
        _board(self.board, clusters=_all_done())
        with mock.patch.object(h, "file_prioritize", lambda _p, _stale=None: None):
            self.assertIsNone(self._run())
        self.assertFalse((self.d / h.HANDOFF_MARKER).exists())
        self.assertEqual(self._run(), "t_rank1")

    def test_the_sandbox_copy_is_written_as_the_terminal_login(self):
        _board(self.board, clusters=_all_done())
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            return types.SimpleNamespace(returncode=0, stderr="")

        self.sandbox.sandbox_enabled = lambda: True
        self.sandbox.run = run
        self.assertEqual(self._run(), "t_rank1")
        argv, kw = calls[0]
        self.assertEqual(argv[-1], h.RAW_PATH)
        self.assertEqual(kw["principal"], "agent")
        inventory_findings.parse_block(kw["stdin"])
        argv, kw = calls[1]
        self.assertEqual(argv[-1], h.LIMITS_PATH)
        self.assertEqual(kw["principal"], "agent")
        self.assertIn("first_report_criticals", json.loads(kw["stdin"]))
        self.assertFalse((self.d / "INVENTORY.raw.md").exists())


class FirstRunClusterCardsTest(unittest.TestCase):
    """The cap file's clamp (#3702): it can lower or raise the cap within
    bounds, and nothing in it uncaps the scan."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def _cap(self, content=None):
        if content is not None:
            (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).write_text(content)
        with mock.patch.object(h, "_log"):
            return h.first_run_cluster_cards(self.d)

    def test_absent_is_the_default(self):
        self.assertEqual(self._cap(), h.FIRST_RUN_CLUSTER_CARDS)

    def test_a_value_in_range_is_used(self):
        self.assertEqual(self._cap("2\n"), 2)
        self.assertEqual(self._cap(str(h.FIRST_RUN_CLUSTER_CARDS_MAX)), h.FIRST_RUN_CLUSTER_CARDS_MAX)

    def test_malformed_zero_or_negative_is_the_default(self):
        for content in ("", "six", "2.5", "0", "-3", "1e9"):
            with self.subTest(content=content):
                self.assertEqual(self._cap(content), h.FIRST_RUN_CLUSTER_CARDS)

    def test_a_value_past_the_maximum_is_clamped(self):
        self.assertEqual(self._cap("100000"), h.FIRST_RUN_CLUSTER_CARDS_MAX)

    def test_an_unreadable_file_is_the_default(self):
        (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).mkdir()
        self.assertEqual(self._cap(), h.FIRST_RUN_CLUSTER_CARDS)

    def test_a_file_that_is_not_utf8_is_the_default(self):
        # UnicodeDecodeError is a ValueError, not an OSError.
        (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).write_bytes(b"\xff\xfe6\x00")
        self.assertEqual(self._cap(), h.FIRST_RUN_CLUSTER_CARDS)

    def test_the_marker_count_of_uncarded_agents_is_clamped(self):
        marker = self.d / "scan_filed"
        for content, want in (("task_id=t\nfiled_at=1\n", 0), ("task_id=t\nuncarded=194\n", 194),
                              ("task_id=t\nuncarded=-4\n", 0), ("task_id=t\nuncarded=lots\n", 0),
                              (f"task_id=t\nuncarded={h.FIRST_RUN_UNCARDED_MAX + 1}\n", h.FIRST_RUN_UNCARDED_MAX)):
            with self.subTest(content=content):
                marker.write_text(content)
                self.assertEqual(h.uncarded_agents(marker), want)

    def test_the_marker_cap_is_read_like_the_file(self):
        marker = self.d / "scan_filed"
        for content, want in (("task_id=t\nfiled_at=1\n", None), ("task_id=t\ncap=3\n", 3),
                              ("task_id=t\ncap=0\n", h.FIRST_RUN_CLUSTER_CARDS),
                              ("task_id=t\ncap=-2\n", h.FIRST_RUN_CLUSTER_CARDS),
                              ("task_id=t\ncap=lots\n", h.FIRST_RUN_CLUSTER_CARDS),
                              (f"task_id=t\ncap={h.FIRST_RUN_CLUSTER_CARDS_MAX + 1}\n", h.FIRST_RUN_CLUSTER_CARDS_MAX)):
            with self.subTest(content=content), mock.patch.object(h, "_log"):
                marker.write_text(content)
                self.assertEqual(h.marker_cap(marker), want)

    def test_a_sweep_uses_its_marker_cap_and_else_the_file(self):
        marker = self.d / "scan_filed"
        (self.d / h.FIRST_RUN_CLUSTER_CARDS_FILE).write_text("20")
        marker.write_text("task_id=t\ncap=99\n")
        with mock.patch.object(h, "_log"):
            self.assertEqual(h.sweep_cluster_cards(self.d, marker), h.FIRST_RUN_CLUSTER_CARDS_MAX)
            marker.write_text("task_id=t\n")
            self.assertEqual(h.sweep_cluster_cards(self.d, marker), 20)
            marker.write_bytes(b"\xff\xfecap=2\n")
            self.assertEqual(h.sweep_cluster_cards(self.d, marker), 20)

    def test_the_carded_keys_are_read_from_the_marker(self):
        marker = self.d / "scan_filed"
        key = h.CLUSTER_KEY_PREFIX
        for content, want in (("task_id=t\n", None),
                              (f"task_id=t\ncarded={key}a,{key}b.c\n", {f"{key}a", f"{key}b.c"}),
                              (f"task_id=t\ncarded={key}a,x,{key}\n", {f"{key}a"}),
                              ("task_id=t\ncarded=-\n", set())):
            with self.subTest(content=content):
                marker.write_text(content)
                got = h.carded_keys(marker)
                self.assertEqual(got if got is None else set(got), want)
        many = ",".join(f"{key}p{i:03d}" for i in range(h.FIRST_RUN_CLUSTER_CARDS_MAX + 5))
        marker.write_text(f"task_id=t\ncarded={many}\n")
        self.assertEqual(len(h.carded_keys(marker)), h.FIRST_RUN_CLUSTER_CARDS_MAX)
        marker.write_bytes(b"\xff\xfecarded=x\n")
        self.assertIsNone(h.carded_keys(marker))

    def test_a_marker_that_is_not_utf8_records_no_uncarded_agents(self):
        # _read_marker raises UnicodeDecodeError, a ValueError, which this read catches.
        marker = self.d / "scan_filed"
        marker.write_bytes(b"\xff\xfe6\x00")
        self.assertEqual(h.uncarded_agents(marker), 0)

    def test_the_deadline_budgets_for_clusters_left_to_the_sweep(self):
        state = {"clusters": [{}] * 6, "uncarded": 194}
        self.assertEqual(h.deadline(state), h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * 200)
        self.assertEqual(h.deadline({"clusters": [{}] * 6}), h.DEADLINE_SECONDS + h.DEADLINE_PER_CARD_SECONDS * 6)


if __name__ == "__main__":
    unittest.main()
