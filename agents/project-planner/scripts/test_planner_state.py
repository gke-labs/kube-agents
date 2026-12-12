# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for the project review's state script (persona skills/project-review/scripts/planner_state.py).

Here rather than beside the script: the persona directory is the image's
content, and its manifest covers every file in it.
"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "persona" / "skills" / "project-review" / "scripts" / "planner_state.py"
REPORT_SCRIPTS = HERE.parents[1] / "platform" / "skills" / "fleet-audit" / "scripts"

_spec = importlib.util.spec_from_file_location("planner_state", SCRIPT)
ps = importlib.util.module_from_spec(_spec)
# No __pycache__ inside the persona: its skills manifest lists every file the
# skill ships, and the persona loader refuses one it doesn't list.
_write_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec.loader.exec_module(ps)
finally:
    sys.dont_write_bytecode = _write_bytecode
sys.path.insert(0, str(REPORT_SCRIPTS))
import report_status  # noqa: E402

NOW = datetime(2026, 12, 7, 7, 0, 0, tzinfo=timezone.utc)
STAMP = "2026-12-07T07:00:00Z"
FP = "a" * 64
REPO = "https://github.com/acme/infra"
LABEL = ps.CANDIDATE_LABELS[0]


def links(n, base=1):
    return [f"{REPO}/issues/{base + i}" for i in range(n - 1)] + [f"{REPO}/pull/{base + 100}"]


def key(n, base=1):
    return ps.candidate_key(links(n, base))


def state(**over):
    doc = {"v": 1, "window_end": STAMP, "digest_fingerprint": FP, "reported": {}, "named": {}}
    doc.update(over)
    return doc


def digest_naming(*keys, label=LABEL):
    body = ["Project review, week of 2026-12-07", "- stalled: acme/infra#7 (2026-10-01) has had no activity since."]
    body += [f"- candidate ({label}): {k}" for k in keys]
    body.append("What I didn't check: anything outside what this install can see.")
    return "\n".join(body) + "\n"


class FakeClient:
    """The slice of report_status.BrokerReportStore that current_run_record and save call."""

    def __init__(self):
        self.records = {}
        self.runs = []
        self.writers = {}
        self.latest = None
        self.latest_by = None
        self.fail_on = None

    def latest_writer(self, stream, repo):
        return self.latest_by

    def list_runs(self, stream, repo):
        return list(self.runs)

    def run_writer(self, stream, repo, name):
        return self.writers.get(name)

    def read_run_record(self, prefix, stream, repo, run):
        return self.records.get(prefix + run)

    def write_run_record(self, prefix, stream, repo, run, data):
        if self.fail_on == prefix:
            raise report_status.ReportStoreError("refused")
        # The client's own name check, then the listener's: a record names its run.
        name = report_status.BrokerReportStore._run_record_name(prefix, run)
        if json.loads(data).get("run_id") != run:
            raise report_status.ReportStoreError(f"400: {name} names another run")
        self.records[name] = data

    def write_run(self, stream, repo, name, data):
        report_status.BrokerReportStore._stamp(name)  # raises ValueError unless the store's stamp
        self.runs.append(name)
        self.writers[name] = f"builtin-schedule:{stream}:{self.current_task}"

    def write_latest(self, stream, repo, data):
        self.latest = data
        self.latest_by = f"builtin-schedule:{stream}:{self.current_task}"


def store(client, task="task-1"):
    client.current_task = task
    return ps.Store(client, "project-review-canary", "acme/infra", task, (report_status.ReportStoreError,))


class TheStallWindow(unittest.TestCase):
    def test_thirty_days_quiet_is_stalled_and_twenty_nine_is_not(self):
        self.assertTrue(ps.is_stalled(NOW - timedelta(days=30), NOW, 30))
        self.assertFalse(ps.is_stalled(NOW - timedelta(days=29), NOW, 30))
        self.assertFalse(ps.is_stalled(NOW - timedelta(days=29, hours=23, minutes=59), NOW, 30))

    def test_a_window_of_zero_counts_every_open_item(self):
        self.assertTrue(ps.is_stalled(NOW, NOW, 0))

    def test_no_file_and_no_project_repo_are_thirty(self):
        self.assertEqual(ps.stall_days(None), (30, None))
        self.assertEqual(ps.stall_days("owners: [team-a]\n"), (30, None))

    def test_zero_and_thirty_are_read(self):
        self.assertEqual(ps.stall_days("stall_days: 0\n"), (0, None))
        self.assertEqual(ps.stall_days("# the review\nstall_days: 30  # a month\n"), (30, None))
        self.assertEqual(ps.stall_days("stall_days: 365\n"), (365, None))

    def test_out_of_range_and_garbage_fall_back_to_thirty_with_the_note(self):
        for text in ("stall_days: 366\n", "stall_days: -1\n", "stall_days: 7d\n", "stall_days: '7'\n",
                     "stall_days: 1.5\n", "stall_days:\n", "stall_days: 7\nstall_days: 8\n"):
            with self.subTest(text=text):
                self.assertEqual(ps.stall_days(text), (30, ps.CONFIG_NOTE))

    def test_the_window_subcommand_reads_the_file_and_treats_a_missing_one_as_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "planner.yaml"
            self.assertEqual(ps.run(["window", "--config", str(path)]), (0, {"stall_days": 30, "config_note": None}))
            path.write_text("stall_days: 0\n")
            self.assertEqual(ps.run(["window", "--config", str(path)]), (0, {"stall_days": 0, "config_note": None}))
            path.write_text("stall_days: forever\n")
            self.assertEqual(ps.run(["window", "--config", str(path)]), (0, {"stall_days": 30, "config_note": ps.CONFIG_NOTE}))


class TheFingerprint(unittest.TestCase):
    def test_order_does_not_matter_and_a_standing_change_does(self):
        a = [{"ref": "acme/infra#7", "standing": "open"}, {"ref": "LES-2026-001", "standing": "active"}]
        self.assertEqual(ps.fingerprint(a), ps.fingerprint(list(reversed(a))))
        b = [{"ref": "acme/infra#7", "standing": "closed"}, a[1]]
        self.assertNotEqual(ps.fingerprint(a), ps.fingerprint(b))
        self.assertRegex(ps.fingerprint(a), ps.FINGERPRINT_RE)


    def test_items_that_are_not_json_are_a_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            items = Path(tmp) / "items.json"
            items.write_text('[{"ref": "acme/infra#7",')
            code, out = ps.run(["fingerprint", "--items", str(items)], store_factory=lambda: self.fail("no store"))
        self.assertEqual(code, 2)
        self.assertIn("is not JSON", out["error"])

class TheCaps(unittest.TestCase):
    def test_one_candidate_named_in_the_digest_and_the_state_saves(self):
        out = ps.next_state({}, state(named={key(3): STAMP}), digest_naming(key(3)), NOW)
        self.assertEqual(out["named"], {key(3): STAMP})

    def test_three_new_is_the_most_per_run(self):
        keys = [key(3, base) for base in (1, 11, 21)]
        ps.next_state({}, state(named={k: STAMP for k in keys}), digest_naming(*keys), NOW)
        four = keys + [key(3, 31)]
        with self.assertRaisesRegex(ps.Refused, "at most 3"):
            ps.next_state({}, state(named={k: STAMP for k in four}), digest_naming(*four), NOW)

    def test_five_unrecorded_stop_any_new_one(self):
        old = {key(3, base): "2026-12-01T07:00:00Z" for base in (1, 11, 21, 31, 41)}
        new = key(3, 51)
        with self.assertRaisesRegex(ps.Refused, "5 named candidates are still unrecorded"):
            ps.next_state(state(named=old), state(named={**old, new: STAMP}), digest_naming(new), NOW)
        # With none new, the run saves, and its digest names no candidate.
        out = ps.next_state(state(named=old), state(named=dict(old)), digest_naming(), NOW)
        self.assertEqual(len(out["named"]), 5)

    def test_four_unrecorded_allow_new_ones_up_to_the_per_run_cap(self):
        old = {key(3, base): "2026-12-01T07:00:00Z" for base in (1, 11, 21, 31)}
        new = key(3, 51)
        out = ps.next_state(state(named=old), state(named={**old, new: STAMP}), digest_naming(new), NOW)
        self.assertEqual(len(out["named"]), 5)

    def test_a_recorded_candidate_no_longer_counts_toward_the_cap(self):
        old = {key(3, base): "2026-12-01T07:00:00Z" for base in (1, 11, 21, 31, 41)}
        new = key(3, 51)
        out = ps.next_state(state(named=old), state(named={**old, new: STAMP}, recorded=[key(3, 1)]), digest_naming(new), NOW)
        self.assertNotIn(key(3, 1), out["named"])
        self.assertIn(new, out["named"])
        self.assertNotIn("recorded", out)

    def test_closed_links_alone_keep_a_named_entry(self):
        # A candidate's merged fix is closed when it's named; only a record covering it drops it.
        old = {key(3): "2026-12-01T07:00:00Z"}
        out = ps.next_state(state(named=old), state(named=dict(old), closed=links(3)), None, NOW)
        self.assertIn(key(3), out["named"])

    def test_a_candidate_whose_links_are_all_closed_can_be_named(self):
        new = key(3, 51)
        out = ps.next_state(state(), state(named={new: STAMP}, closed=links(3, 51)), digest_naming(new), NOW)
        self.assertIn(new, out["named"])

    def test_only_an_earlier_named_candidate_can_be_recorded(self):
        new = key(3, 51)
        with self.assertRaisesRegex(ps.Refused, "only a candidate an earlier review named can be recorded"):
            ps.next_state(state(), state(named={new: STAMP}, recorded=[new]), digest_naming(new), NOW)

    def test_a_closed_reported_item_is_dropped(self):
        reported = {"acme/infra#41": "2026-12-01T07:00:00Z", "acme/infra#42": "2026-12-01T07:00:00Z"}
        out = ps.next_state(state(), state(reported=dict(reported), closed=["acme/infra#41"]), None, NOW)
        self.assertEqual(out["reported"], {"acme/infra#42": "2026-12-01T07:00:00Z"})
        self.assertNotIn("closed", out)

    def test_a_named_entry_is_kept_with_its_first_time(self):
        old = {key(3, base): "2026-12-01T07:00:00Z" for base in (1, 11, 21, 31, 41)}
        dropped = {k: v for k, v in old.items() if k != key(3, 1)}
        restamped = {**old, key(3, 1): STAMP}
        for given in (dropped, {}, restamped):
            with self.subTest(n=len(given)), self.assertRaisesRegex(ps.Refused, "keeps its first time"):
                ps.next_state(state(named=old), state(named=given), None, NOW)

    def test_an_entry_stamped_in_the_future_is_refused(self):
        for field in ("named", "reported"):
            ref = key(3) if field == "named" else "acme/infra#41"
            prev = state(named={ref: "2036-12-07T07:00:00Z"}) if field == "named" else state()
            with self.subTest(field=field), self.assertRaisesRegex(ps.Refused, "stamped in the future"):
                ps.next_state(prev, state(**{field: {ref: "2036-12-07T07:00:00Z"}}), None, NOW)

    def test_an_entry_older_than_ninety_days_is_dropped(self):
        old = {key(3): "2026-09-07T06:00:00Z", key(3, 11): "2026-09-08T08:00:00Z"}
        out = ps.next_state(state(named=old), state(named=dict(old)), None, NOW)
        self.assertEqual(list(out["named"]), [key(3, 11)])


class TheDigestRules(unittest.TestCase):
    def test_the_digest_must_name_exactly_the_new_candidates(self):
        with self.assertRaisesRegex(ps.Refused, "exactly the state's newly named"):
            ps.next_state({}, state(named={key(3): STAMP}), digest_naming(), NOW)
        with self.assertRaisesRegex(ps.Refused, "exactly the state's newly named"):
            ps.next_state({}, state(), digest_naming(key(3)), NOW)

    def test_a_label_off_the_list_is_refused(self):
        with self.assertRaisesRegex(ps.Refused, "not one of"):
            ps.next_state({}, state(named={key(3): STAMP}), digest_naming(key(3), label="the probe was wrong"), NOW)

    def test_a_candidate_named_without_links_or_in_another_shape_is_refused(self):
        with self.assertRaisesRegex(ps.Refused, "full https links"):
            ps.digest_candidates(f"- candidate ({LABEL}): acme/infra#1 acme/infra#2\n")
        with self.assertRaisesRegex(ps.Refused, "must read"):
            ps.digest_candidates(f"- Candidate: {LABEL} {key(3)}\n")

    def test_proposed_record_text_is_refused(self):
        for text in ("---\ntype: lesson\n", "status: proposed\n", "type: decision\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ps.Refused, "proposed record text"):
                ps.next_state({}, state(), digest_naming() + text, NOW)

    def test_frontmatter_in_a_blockquote_is_refused(self):
        for text in ("> ---\n> type: lesson\n", ">  status: proposed\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ps.Refused, "proposed record text"):
                ps.next_state({}, state(), digest_naming() + text, NOW)

    def test_a_rule_and_a_candidates_heading_are_ordinary_text(self):
        digest = digest_naming() + "---\nCandidates: none\n- Candidates withheld while five are unrecorded\n"
        ps.next_state({}, state(), digest, NOW)

    def test_a_reworded_candidate_line_is_refused(self):
        with self.assertRaisesRegex(ps.Refused, "must read"):
            ps.next_state({}, state(), digest_naming() + f"- new record candidates: {key(3)}\n", NOW)
        ps.next_state({}, state(), digest_naming() + "Candidate facts: none\n", NOW)

    def test_silent_is_no_digest_and_names_nothing(self):
        with self.assertRaisesRegex(ps.Refused, "passes no --digest"):
            ps.next_state({}, state(), "[SILENT]\n", NOW)
        with self.assertRaisesRegex(ps.Refused, "names no candidate"):
            ps.next_state({}, state(named={key(3): STAMP}), None, NOW)

    def test_an_oversized_digest_is_refused(self):
        with self.assertRaisesRegex(ps.Refused, "chat message"):
            ps.next_state({}, state(), digest_naming() + "x" * ps.DIGEST_MAX_BYTES, NOW)


    def test_a_digest_that_opens_any_other_way_is_refused(self):
        # The answer contract withholds it, so saving it would mark items reported that nobody saw.
        good = digest_naming()
        for opening in ("# Project review, ", "Project Review, ", "Project review - ", "- stalled: "):
            with self.subTest(opening=opening), self.assertRaisesRegex(ps.Refused, "header line"):
                ps.next_state({}, state(), good.replace("Project review, ", opening, 1), NOW)
        ps.next_state({}, state(), good, NOW)

    def test_the_header_opening_is_one_the_persona_declares(self):
        persona = (HERE.parent / "persona" / "persona.yaml").read_text(encoding="utf-8")
        self.assertIn(f'"{ps.DIGEST_OPENING.rstrip()}"', persona)

    def test_a_candidate_line_without_its_dash_is_refused(self):
        # CANDIDATE_START_RE: a line that starts like a candidate but isn't the exact form.
        for line in ("candidate (repeated incident with a merged fix): https://github.com/acme/infra/issues/1",
                     "* Candidate: https://github.com/acme/infra/issues/1"):
            with self.subTest(line=line), self.assertRaisesRegex(ps.Refused, "a candidate line must read"):
                ps.next_state({}, state(), digest_naming().replace("What I didn't", line + "\nWhat I didn't", 1), NOW)

    def test_the_dry_run_variable_is_the_one_the_worker_sets(self):
        # The worker exports each declared parameter as PROFILE_TASK_<NAME> (a2a/worker-adapter/profile.go).
        worker = (HERE.parents[2] / "a2a" / "worker-adapter" / "profile.go").read_text(encoding="utf-8")
        self.assertIn('"PROFILE_TASK_"+strings.ToUpper(name)', worker)
        self.assertEqual(ps.SHADOW_TASK_ENV, "PROFILE_TASK_" + "dry_run".upper())

class TheStateShape(unittest.TestCase):
    def test_the_pinned_shape_is_held(self):
        bad = [
            state(v=2),
            state(window_end="2026-12-07T07:00:00+00:00"),
            state(digest_fingerprint="xyz"),
            state(named={"https://github.com/acme/infra/pull/2 https://github.com/acme/infra/issues/1": STAMP}),
            state(named={"https://github.com/acme/infra/issues/1  https://github.com/acme/infra/issues/2": STAMP}),
            state(named={"acme/infra#1": STAMP}),
            state(reported={"acme/infra#7": "yesterday"}),
            state(proposed={}),
            state(config_note="anything"),
        ]
        for doc in bad:
            with self.subTest(doc=doc), self.assertRaises(ps.Refused):
                ps.check_state(doc)
        ps.check_state(state(config_note=ps.CONFIG_NOTE, named={key(3): STAMP}))


class TheStore(unittest.TestCase):
    def test_a_first_run_loads_empty_and_the_next_run_loads_what_it_saved(self):
        client = FakeClient()
        first = store(client, "task-1")
        self.assertEqual(first.current(), {})
        saved = ps.next_state({}, state(named={key(3): STAMP}), digest_naming(key(3)), NOW)
        written = first.save(saved, digest_naming(key(3)), NOW)
        self.assertEqual(written, ["state-task-1", "report-task-1", "20261207T070000.000000Z.json", "latest"])
        self.assertEqual(json.loads(client.records["report-task-1"])["digest"], digest_naming(key(3)))
        self.assertEqual(json.loads(client.records["state-task-1"])["run_id"], "task-1")
        self.assertEqual(store(client, "task-2").current(), saved)

    def test_the_latest_record_names_the_ring_entry_it_wrote(self):
        # report_status._newer_ring_entry stamps finished_at the ring's way; a later entry means
        # the latest record missed a run, so a run at any microsecond must stamp equal.
        client = FakeClient()
        when = NOW.replace(microsecond=123456)
        store(client).save(state(), None, when)
        finished = datetime.fromisoformat(json.loads(client.latest)["finished_at"])
        stamp = finished.astimezone(timezone.utc).strftime(report_status.RUN_STAMP_FORMAT)
        self.assertEqual(client.runs[-1], f"{stamp}.json")

    def test_a_silent_run_writes_state_and_no_report(self):
        client = FakeClient()
        written = store(client).save(state(), None, NOW)
        self.assertEqual(written, ["state-task-1", "20261207T070000.000000Z.json", "latest"])
        self.assertNotIn("report-task-1", client.records)
        self.assertTrue(json.loads(client.latest)["silent_ok"])

    def test_a_dry_run_task_writes_a_shadow_envelope(self):
        for value, shadow in (("true", True), ("TRUE", True), ("false", False), ("", False), (None, False)):
            client = FakeClient()
            env = {} if value is None else {ps.SHADOW_TASK_ENV: value}
            with self.subTest(value=value), mock.patch.dict(os.environ, env, clear=False):
                if value is None:
                    os.environ.pop(ps.SHADOW_TASK_ENV, None)
                store(client).save(state(), None, NOW)
                latest = json.loads(client.latest)
                self.assertEqual(latest.get(report_status.SHADOW_KEY) is True, shadow)
                self.assertEqual(report_status.stream_is_shadow({"repos": {"acme/infra": {"latest": latest}}}), shadow)

    def test_the_shells_seed_is_read_when_no_run_has_published(self):
        client = FakeClient()
        seeded = state(named={key(3, b): "2026-12-01T07:00:00Z" for b in (1, 11, 21, 31, 41)})
        client.records["state-seed"] = ps.record_bytes({**seeded, "run_id": "seed"})
        self.assertEqual(store(client).current(), seeded)

    def test_a_refused_write_is_a_store_error_naming_what_was_written(self):
        client = FakeClient()
        client.fail_on = "report-"
        with self.assertRaisesRegex(ps.StoreError, "after \\['state-task-1'\\]"):
            store(client).save(state(), digest_naming(), NOW)

    def test_save_through_the_command_line(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as tmp:
            path, dpath = Path(tmp) / "s.json", Path(tmp) / "d.md"
            path.write_text(json.dumps(state(named={key(3): STAMP})))
            dpath.write_text(digest_naming(key(3)))
            code, out = ps.run(["save", "--file", str(path), "--digest", str(dpath)], lambda: store(client), lambda: NOW)
            self.assertEqual(code, 0, out)
            self.assertEqual(out["named"], 1)
            path.write_text(json.dumps(state(named={key(3): STAMP, **{key(3, b): STAMP for b in (11, 21, 31)}})))
            code, out = ps.run(["save", "--file", str(path)], lambda: store(client, "task-2"), lambda: NOW)
            self.assertEqual(code, 2)
            self.assertIn("names no candidate", out["error"])

    def test_no_scheduled_task_is_a_store_error(self):
        code, out = ps.run(["load"], lambda: (_ for _ in ()).throw(ps.StoreError("no scheduled task")))
        self.assertEqual((code, out), (1, {"error": "no scheduled task"}))


SOURCES_FIXTURE = HERE.parents[1].parent / "a2a" / "memory" / "testdata" / "record_sources.json"


class TheProposal(unittest.TestCase):
    def make(self, **over):
        args = dict(kind="lesson", record_id="LES-2026-014", title="checkout-api: start-up probe before liveness",
                    sources=[{"type": "issue", "ref": "acme/infra#52"}, {"type": "pr", "ref": "acme/infra#56"}],
                    managed=["acme/infra"], project_repo="acme/records", branch="main",
                    body="checkout-api crash-looped twice before #56 added a start-up probe.\n", today="2026-12-07",
                    scope={"resources": ["Deployment/shop/checkout-api"]})
        args.update(over)
        return ps.proposal(**args)

    def test_the_file_path_and_link_a_person_needs(self):
        out = self.make()
        self.assertEqual(out["path"], "knowledge/lesson/LES-2026-014.md")
        self.assertTrue(out["file"].startswith("---\ntype: lesson\nid: LES-2026-014\n"))
        self.assertIn("status: proposed\n", out["file"])
        self.assertIn("sources:\n  - type: issue\n    ref: acme/infra#52\n  - type: pr\n    ref: acme/infra#56\n", out["file"])
        self.assertTrue(out["link"].startswith("https://github.com/acme/records/new/main?filename=knowledge/lesson/LES-2026-014.md&value="))
        self.assertTrue(out["link_has_file"])
        from urllib.parse import parse_qs, urlsplit
        self.assertEqual(parse_qs(urlsplit(out["link"]).query)["value"], [out["file"]])

    def test_the_record_passes_the_records_own_validator(self):
        validator = HERE.parents[1] / "platform" / "skills" / "decision-memory" / "scripts" / "decision_memory.py"
        out = self.make()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / out["path"]
            path.parent.mkdir(parents=True)
            path.write_text(out["file"])
            import subprocess
            done = subprocess.run([sys.executable, str(validator), "--repo", tmp, "validate"], capture_output=True, text=True, check=False)
            report = json.loads(done.stdout)
            self.assertTrue(report["ok"], report["problems"])

    def test_a_long_record_gets_the_bare_link_and_the_file_to_paste(self):
        out = self.make(body="x" * 8000)
        self.assertFalse(out["link_has_file"])
        self.assertEqual(out["link"], "https://github.com/acme/records/new/main?filename=knowledge/lesson/LES-2026-014.md")
        self.assertIn("x" * 8000, out["file"])

    def test_a_record_that_would_fail_the_source_check_is_not_offered(self):
        cases = {
            "no-source": [],
            "unknown-source-type": [{"type": "record", "ref": "LES-2026-001"}],
            "unparseable-ref": [{"type": "pr", "ref": "https://github.com/acme/infra/pull/56"}],
            "repo-not-managed": [{"type": "pr", "ref": "acme/other-infra#12"}],
        }
        for refusal, sources in cases.items():
            with self.subTest(refusal=refusal), self.assertRaisesRegex(ps.Refused, refusal):
                self.make(sources=sources)

    def test_the_shape_of_every_other_field_is_held(self):
        for over, why in (
            ({"record_id": "DEC-2026-014"}, "LES-YYYY-NNN"),
            ({"kind": "plan"}, "--type"),
            ({"title": "two\nlines"}, "one line"),
            ({"project_repo": "records"}, "owner/name"),
            ({"branch": "../main"}, "branch name"),
            ({"body": "---\ntype: decision\n---\n"}, "frontmatter fence"),
            ({"scope": {}}, "needs a scope"),
            ({"scope": {"resources": ["two words"]}}, "one token"),
            ({"record_id": "LES-2026-014", "today": "2027-01-04"}, "year of its date, 2027"),
        ):
            with self.subTest(over=over), self.assertRaisesRegex(ps.Refused, why):
                self.make(**over)

    def test_the_id_takes_the_year_of_the_date(self):
        out = self.make(record_id="LES-2027-001", today="2027-01-04")
        self.assertEqual(out["path"], "knowledge/lesson/LES-2027-001.md")

    def test_an_id_past_four_sequence_digits_is_taken(self):
        out = self.make(record_id="LES-2026-10000")
        self.assertEqual(out["path"], "knowledge/lesson/LES-2026-10000.md")

    def test_the_command_line_writes_nothing_and_prints_the_three(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = Path(tmp) / "body.md"
            body.write_text("Twice, then fixed.\n")
            before = sorted(Path(tmp).iterdir())
            code, out = ps.run(["proposal", "--type", "lesson", "--id", "LES-2026-014", "--title", "t",
                                "--source", "pr:acme/infra#56", "--managed", "acme/infra",
                                "--project-repo", "acme/records", "--body-file", str(body), "--date", "2026-12-07",
                                "--scope-resource", "Deployment/shop/checkout-api"],
                               store_factory=lambda: self.fail("a proposal opens no store"))
            self.assertEqual(code, 0, out)
            self.assertEqual(set(out), {"path", "file", "link", "link_has_file"})
            self.assertEqual(sorted(Path(tmp).iterdir()), before)

    def test_the_grammar_agrees_with_the_shared_record_source_cases(self):
        if not SOURCES_FIXTURE.exists():
            self.skipTest("a2a/memory/testdata/record_sources.json is not on this tree yet")
        cases = json.loads(SOURCES_FIXTURE.read_text())["cases"]
        managed = frozenset({"acme/gitops", "acme.inc/git_ops-2"})
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(ps.source_refusal({"type": case["type"], "ref": case["ref"]}, managed), case["want"])


if __name__ == "__main__":
    unittest.main()
