#!/usr/bin/env python3
# Copyright 2026 Google LLC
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

"""Unit tests for the deterministic k8s-event-watcher daily activity summary."""

import base64
import contextlib
import datetime
import io
import json
import os
import re
import socketserver
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
# Script mode publishes its run with the fleet-audit store client, which the
# worker image ships beside it (as test_sa_role_watch.py imports it).
sys.path.append(str(Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts"))
REPO_ROOT = Path(__file__).resolve().parents[3]

import audit_report_store  # noqa: E402
import eod_report_generator  # noqa: E402
import gitops_workspace  # noqa: E402
import report_status  # noqa: E402
from eod_report_generator import (
    LISTED_SEVERITIES,
    filter_and_aggregate_events,
    generate_markdown_report,
    load_intercepted_events,
)


def exclude(*namespaces):
    """Replace the excluded-namespace set for the duration of a `with` block."""
    return mock.patch.dict(os.environ, {"EOD_EXCLUDE_NAMESPACES": ",".join(namespaces)})


def recap(events, **kwargs):
    """Aggregate `events` and render them, returning `(summary, report)`.

    Every test that asserts on the rendered recap goes through here, so the
    cluster name and date are fixed rather than reaching for the clock. Both
    halves are returned because most assertions want to pin the number and the
    line that prints it together.
    """
    kwargs.setdefault("cluster_name", "test-cluster")
    kwargs.setdefault("report_date", "2026-08-14")
    summary = filter_and_aggregate_events(events)
    return summary, generate_markdown_report(summary, **kwargs)


# `1. 🔹 *`ns/workload`* (`reason` • 4 events)`
_ENTRY = re.compile(
    r"^\d+\. "
    + re.escape(eod_report_generator._LISTED_EMOJI)
    + r" \*`(?P<label>[^`]+)`\* \(`(?P<reason>[^`]+)` • (?P<count>\d+) events?\)$"
)


def listing_of(report):
    """The workload breakdown, parsed into dicts, or `[]` when the section is absent.

    Asserting on the parsed section rather than on `assertIn("BackOff", report)`
    is the difference between "this workload is in the listing" and "this string
    is somewhere in the recap" — the latter also passes when the name only
    appears in the headline, or in a heading, or in another workload's message.
    """
    heading = f"*{eod_report_generator._SECTION_HEADING}*"
    lines = report.splitlines()
    if heading not in lines:
        return []
    entries = []
    for line in lines[lines.index(heading) + 1:]:
        matched = _ENTRY.match(line)
        if matched:
            entries.append(
                {
                    "label": matched["label"],
                    "reason": matched["reason"],
                    "count": int(matched["count"]),
                    "message": None,
                }
            )
        elif line.startswith("    • *Issue:* ") and entries:
            entries[-1]["message"] = line[len("    • *Issue:* "):]
        elif not line or line.startswith("_"):
            break
    return entries


def listed_labels(report):
    """`namespace/workload` for each entry in the breakdown, in printed order."""
    return [entry["label"] for entry in listing_of(report)]



def event(**overrides):
    """One ledger row, with the fields a test does not care about filled in.

    `occurrences` is 1 because that is the only value production writes: the
    watcher drops duplicates before /inject and the payload's `count` comes
    from the dedupNewIncident branch, which hardcodes 1. Tests that assert on
    richer values were asserting a shape the system cannot produce. The one
    exception is a test about the *unit* a count is kept in, where the whole
    point is that rows and occurrences stop agreeing when they differ — see
    `test_the_total_is_in_the_same_unit_the_listing_prints`.
    """
    row = {
        "namespace": "prod-api",
        "workload": "payment-api",
        "object_kind": "Pod",
        # One pod per workload unless a test overrides it. The recap counts
        # withheld alerts per UID, so N rows of one workload is one pod
        # re-offering, and a test that means N replicas has to say so.
        "object_uid": None,
        "reason": "OOMKilled",
        "message": "Memory cgroup out of memory",
        "severity": "Critical",
        "occurrences": 1,
        "notified": True,
        "created_at": "2026-08-10 12:00:00",
    }
    row.update(overrides)
    if row.get("object_uid") is None:
        row["object_uid"] = f"uid-{row['workload']}"
    return row


def listed(**overrides):
    """One ledger row the recap will actually list: informational, held back from chat.

    `event()` defaults to an alerted Critical because that is the row most of the
    tally tests are about. The listing is fixed to Info in `LISTED_SEVERITIES`, so
    a test about grouping, ranking or formatting has to seed this instead — with
    an `event()` its entry list is empty and every assertion about ordering passes
    over nothing.
    """
    return event(severity="Info", notified=False, **overrides)


class TestEODWatcherRecap(unittest.TestCase):
    """The listing is fixed to Info in `LISTED_SEVERITIES` and nothing widens it.

    A test about grouping or formatting therefore seeds `listed()` rows rather
    than `event()`, whose default Critical is never listed.
    """

    def test_the_recap_lists_the_suppressed_event_and_not_the_alerted_one(self):
        """The inversion, stated directly: chat got the alert, the recap gets the rest.

        A Critical was posted to chat the moment it happened, so naming it again
        in the recap repeats what the on-call already read. The informational event
        is the only one of the two nobody was told about.
        """
        events = [
            event(),
            event(reason="BackOff", severity="Info", notified=False),
        ]
        summary, report = recap(events)

        self.assertEqual(summary["alerts_posted"], 1)
        self.assertEqual(summary["suppressed_info"], 1)
        self.assertEqual(summary["total_occurrences"], 2)
        # Both counted in the telemetry; only the suppressed one is listed.
        self.assertEqual(summary["unique_incidents"], 2)
        self.assertEqual([e["reason"] for e in summary["entries"]], ["BackOff"])
        self.assertEqual([e["reason"] for e in listing_of(report)], ["BackOff"])
        self.assertNotIn("OOMKilled", report)
        # The alert is still accounted for as a number, so a digest of nothing
        # but routine cannot be mistaken for a fleet that had a quiet day.
        self.assertIn("*1 alert* went to chat as it happened", report)
        self.assertIn("*1 informational event* held back from chat in this window", report)

    def test_one_reason_at_two_grades_does_not_share_a_group(self):
        """`BackOff` is Info when typed Normal and Warning when it is not.

        Keyed without the grade, forty Info rows and one Warning row are a
        single group whose severity is whichever arrived first — so the whole
        group is listed or dropped on a coin flip, taking the other grade with
        it.
        """
        events = [
            event(workload="api", reason="BackOff", severity="Warning", notified=True)
        ] + [
            event(workload="api", reason="BackOff", severity="Info", notified=False)
            for _ in range(40)
        ]
        summary = filter_and_aggregate_events(events)

        self.assertEqual(summary["unique_incidents"], 2)
        self.assertEqual([e["count"] for e in summary["entries"]], [40])
        self.assertEqual(summary["entries"][0]["severity"], "Info")
        self.assertEqual(summary["alerts_posted"], 1)
        self.assertEqual(summary["suppressed_info"], 40)

    def test_routine_churn_is_the_subject_not_the_thing_crowded_out(self):
        """The same fixture the old ranking test used, with the intent inverted.

        Three routine image-pull BackOffs outrank the two real warnings by
        count. That used to be the failure mode — the warnings fell off a list
        read for warnings. Now the warnings went to chat when they happened and
        the churn is what the digest is for, so the ranking is simply correct.
        """
        events = [
            event(
                workload=f"noisy-{i}", reason="BackOff", severity="Info",
                notified=False,
            )
            for i in range(3)
            for _ in range(40)
        ] + [
            event(workload="payment-api", reason="OOMKilled") for _ in range(6)
        ] + [
            event(workload="checkout", reason="CrashLoopBackOff") for _ in range(4)
        ]
        summary, report = recap(events)

        self.assertEqual(
            sorted(e["workload"] for e in summary["entries"]),
            ["noisy-0", "noisy-1", "noisy-2"],
        )
        self.assertEqual(
            sorted(listed_labels(report)),
            ["prod-api/noisy-0", "prod-api/noisy-1", "prod-api/noisy-2"],
        )

    def test_the_entry_list_is_cut_at_ten_and_says_how_many_it_dropped(self):
        """Info churn is high-cardinality, so silent truncation loses most of it."""
        events = [
            event(workload=f"svc-{i:02d}", reason="BackOff", severity="Info", notified=False)
            for i in range(14)
        ]
        summary, report = recap(events)

        self.assertEqual(len(summary["entries"]), 14)
        self.assertEqual(len(listing_of(report)), 10)
        self.assertIn("…and 4 further groups not listed.", report)


    def test_an_all_suppressed_day_is_the_populated_report_now(self):
        """Nine informational events used to be a blank recap; they are its body."""
        summary, report = recap([event(severity="Info", notified=False) for _ in range(9)])

        self.assertEqual(len(summary["entries"]), 1)
        self.assertEqual(summary["entries"][0]["count"], 9)
        self.assertEqual([e["count"] for e in listing_of(report)], [9])
        self.assertIn("*0 alerts* went to chat", report)
        self.assertIn("*9 informational events* held back from chat in this window", report)

    def test_a_folded_event_is_not_withheld_by_the_ceiling(self):
        """A row folded into its workload's alert went nowhere because one alert already did."""
        events = [event()] + [event(notified=False, duplicate_of=1) for _ in range(3)]
        summary, report = recap(events)

        self.assertEqual(summary["alerts_posted"], 1)
        self.assertEqual(summary["cap_dropped"], 0)
        self.assertNotIn("withheld by the daily", report)
        # One workload, one reason: one group, as before folding existed.
        self.assertEqual(summary["unique_incidents"], 1)

    def test_a_cap_dropped_alert_is_not_an_informational_event(self):
        """`notified = 0` covers two outcomes; counting them as one hides alerts.

        Forty OOMKills against a ceiling of ten leaves thirty rows the severity
        gate never touched — graded Critical, on their way to chat, stopped by
        the budget. Counted as "informational" they inflate the one number this
        recap exists to report, and read as routine churn.

        The recap does not name them; this is about the tally staying honest.
        """
        events = [event() for _ in range(10)] + [
            event(notified=False) for _ in range(30)
        ]
        summary = filter_and_aggregate_events(events)

        self.assertEqual(summary["alerts_posted"], 10)
        self.assertEqual(summary["cap_dropped"], 30)
        self.assertEqual(summary["suppressed_info"], 0)

        report = generate_markdown_report(
            summary, cluster_name="test-cluster"
        )
        self.assertIn("*0 informational events* held back from chat in this window", report)

    def test_a_withheld_alert_is_counted_but_not_named(self):
        """Told, not listed.

        A ceiling-withheld alert is graded Critical or Warning, so it is not
        this recap's subject and does not join the breakdown — the workload and
        the reason stay out. That it happened at all is a different question,
        and the answer has to be printed: the recap is the only channel that
        reaches the on-call unprompted, and alert loss is the one thing this
        ledger uniquely records. `GET /v1/alert-quota` and the quota counter
        only help a reader who already suspects it.

        SOP: "What this recap does not report".
        """
        events = [
            event(workload="checkout", reason="CrashLoopBackOff", notified=False)
            for _ in range(12)
        ]
        summary = filter_and_aggregate_events(events)
        report = generate_markdown_report(
            summary, cluster_name="test-cluster"
        )

        self.assertEqual(summary["cap_dropped"], 12)
        self.assertIn("*1 alert from 1 workload withheld by the daily ceiling and never reached chat.*", report)
        # Counted, and still not listed: the breakdown is informational events.
        self.assertNotIn("checkout", report)

    def test_the_withheld_line_sizes_the_loss_in_alerts_not_rows(self):
        """One failure re-offered all afternoon is one alert chat did not get.

        A quota refusal makes the watcher forget the dedup entry, so the same
        crash loop writes a fresh row every kubelet re-emit. Chat would have
        received one alert and deduplicated the rest, so printing the row count
        sizes the loss two orders of magnitude high. The row count still vetoes
        the all-clear, where any row at all is the whole question.
        """
        events = [
            event(workload="api", reason="CrashLoopBackOff", notified=False)
            for _ in range(50)
        ] + [event(workload="web", reason="OOMKilled", notified=False)]
        summary = filter_and_aggregate_events(events)
        report = generate_markdown_report(summary, cluster_name="test-cluster")

        self.assertEqual(summary["cap_dropped"], 51)
        self.assertEqual(summary["cap_dropped_alerts"], 2)
        self.assertIn("*2 alerts from 2 workloads withheld by the daily ceiling and never reached chat.*", report)
        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertNotIn("CrashLoopBackOff", report)

    def test_the_withheld_line_counts_replicas_separately(self):
        """The other half of the same number, and it fails the opposite way.

        `clean_workload_name` strips the replica suffix before the row is
        written, so forty pods of one Deployment share a `workload`, a
        `namespace`, a `reason`, a `severity` and `notified = 0`. Counting on
        those alone reports a rollout that OOMKilled the whole Deployment as
        one withheld alert, which is the reading that makes an on-call skip it.
        The watcher held forty dedup keys and forty alerts is what chat lost.
        """
        events = [
            event(workload="payment-api", object_uid=f"pod-{i}", notified=False)
            for i in range(30)
        ]
        summary = filter_and_aggregate_events(events)
        report = generate_markdown_report(summary, cluster_name="test-cluster")

        self.assertEqual(summary["cap_dropped_alerts"], 30)
        self.assertIn("*30 alerts from 1 workload withheld by the daily ceiling and never reached chat.*", report)

    def test_a_replica_re_offering_is_still_one_withheld_alert(self):
        """The control for the two tests above: both effects at once.

        Three pods of one Deployment, each re-offered ten times after the
        ceiling refused it. Neither counting rows nor counting cleaned
        workloads gets this right.
        """
        events = [
            event(workload="payment-api", object_uid=f"pod-{i}", notified=False)
            for i in range(3)
            for _ in range(10)
        ]
        summary = filter_and_aggregate_events(events)

        self.assertEqual(summary["cap_dropped"], 30)
        self.assertEqual(summary["cap_dropped_alerts"], 3)

    def test_the_withheld_line_counts_one_workload_for_its_replicas(self):
        """Thirty withheld replicas of one Deployment are one workload.

        The alert count stays at thirty, because chat lost thirty alerts. The
        workload count tells the on-call that one rollout caused all of them.
        """
        events = [
            event(workload="payment-api", object_uid=f"pod-{i}", notified=False)
            for i in range(30)
        ]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_alerts"], 30)
        self.assertEqual(summary["cap_dropped_workloads"], 1)
        self.assertIn(
            "*30 alerts from 1 workload withheld by the daily ceiling and never reached chat.*",
            report,
        )

    def test_the_withheld_line_counts_each_workload(self):
        """Two workloads give two, also when one of them has more alerts."""
        events = [
            event(workload="payment-api", object_uid=f"pod-{i}", notified=False)
            for i in range(3)
        ] + [event(workload="checkout", notified=False)]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_workloads"], 2)
        self.assertIn(
            "*4 alerts from 2 workloads withheld by the daily ceiling and never reached chat.*",
            report,
        )

    def test_a_pod_and_its_deployment_are_one_withheld_workload(self):
        """The workload key does not include the object kind.

        A Pod event and a Deployment event with the same workload name are
        about one workload. They are two alerts, because each object has its
        own UID.
        """
        events = [
            event(workload="payment-api", object_kind="Pod", object_uid="pod-0", notified=False),
            event(
                workload="payment-api",
                object_kind="Deployment",
                object_uid="deploy-0",
                reason="ProgressDeadlineExceeded",
                notified=False,
            ),
        ]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_alerts"], 2)
        self.assertEqual(summary["cap_dropped_workloads"], 1)
        self.assertIn("*2 alerts from 1 workload withheld", report)

    def test_statefulset_pods_count_as_separate_withheld_workloads(self):
        """This pins the caveat that the design doc states.

        `clean_workload_name` does not remove the ordinal from a StatefulSet
        pod, so the ledger stores `db-0` and `db-1`. The recap counts two
        workloads. This test gives the stored names.
        `test_clean_workload_name_gives_the_workloads_the_recap_counts` in
        test_session_kv_server.py pins the cleaner side.
        """
        events = [
            event(workload="db-0", object_uid="pod-0", notified=False),
            event(workload="db-1", object_uid="pod-1", notified=False),
        ]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_workloads"], 2)
        self.assertIn("*2 alerts from 2 workloads withheld", report)

    def test_the_same_workload_name_in_two_places_is_two_withheld_workloads(self):
        """The key includes the cluster and the namespace.

        One ledger serves every cluster, and one workload name can occur in
        many namespaces.
        """
        for place in ("cluster", "namespace"):
            with self.subTest(place=place):
                events = [
                    event(object_uid="pod-a", notified=False, **{place: "a"}),
                    event(object_uid="pod-b", notified=False, **{place: "b"}),
                ]
                summary, _ = recap(events)

                self.assertEqual(summary["cap_dropped_workloads"], 2)

    def test_withheld_rows_with_no_uid_count_one_alert_for_each_workload(self):
        """A row with no UID counts its alert by workload.

        Without this, three workloads with no UIDs and one reason give one
        alert key and three workload keys: "1 alert from 3 workloads".
        """
        events = [
            event(workload=name, object_uid="", reason="OOMKilled", notified=False)
            for name in ("payment-api", "checkout", "search")
        ]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_alerts"], 3)
        self.assertEqual(summary["cap_dropped_workloads"], 3)
        self.assertIn("*3 alerts from 3 workloads withheld", report)

    def test_withheld_rows_with_a_uid_still_count_by_uid(self):
        """The control: a row with a UID keeps the UID key.

        Two pods of one workload are two alerts, and one pod that re-offers
        is one alert.
        """
        events = [
            event(object_uid="pod-0", notified=False),
            event(object_uid="pod-0", notified=False),
            event(object_uid="pod-1", notified=False),
        ]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_alerts"], 2)
        self.assertEqual(summary["cap_dropped_workloads"], 1)
        self.assertIn("*2 alerts from 1 workload withheld", report)

    def test_withheld_rows_with_no_workload_name_count_by_uid(self):
        """Rows with no workload name on different objects are different workloads.

        If they all counted as "unknown-workload", three objects would give
        "3 alerts from 1 workload".
        """
        events = [
            event(workload="", object_uid=f"obj-{i}", notified=False)
            for i in range(3)
        ]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_alerts"], 3)
        self.assertEqual(summary["cap_dropped_workloads"], 3)
        self.assertIn("*3 alerts from 3 workloads withheld", report)

    def test_a_nameless_row_and_an_unknown_workload_row_are_two_alerts(self):
        """The alert key uses the stored name, as the workload key does.

        If the alert key used the listing label, both rows would be
        "unknown-workload": "1 alert from 2 workloads".
        """
        events = [
            event(workload=name, object_uid="", reason="OOMKilled", notified=False)
            for name in ("unknown-workload", "")
        ]
        summary, report = recap(events)

        self.assertEqual(summary["cap_dropped_alerts"], 2)
        self.assertEqual(summary["cap_dropped_workloads"], 2)
        self.assertIn("*2 alerts from 2 workloads withheld", report)

    def test_a_clean_day_is_not_told_about_alerts_it_did_not_lose(self):
        """The control. Without it the assertion above passes on a fixed string."""
        summary = filter_and_aggregate_events([event(), listed()])
        report = generate_markdown_report(summary, cluster_name="test-cluster")

        self.assertEqual(summary["cap_dropped"], 0)
        self.assertEqual(summary["delivery_failed"], 0)
        self.assertNotIn("withheld by the daily ceiling", report)
        self.assertNotIn("failed to post to chat", report)

    def test_a_failed_delivery_is_counted_on_its_own_line(self):
        """Nothing else counts this one at all.

        A ceiling drop is at least in `k8s_event_watcher_events_quota_suppressed_total`.
        A failed post is recorded as sent by every metric there is; the ledger's
        `delivery_error` column is its only trace.
        """
        summary = filter_and_aggregate_events(
            [event(notified=True, delivery_error="502 from chat.googleapis.com")
             for _ in range(3)]
        )
        report = generate_markdown_report(summary, cluster_name="test-cluster")

        self.assertEqual(summary["delivery_failed"], 3)
        self.assertIn("*3 alerts failed to post to chat.*", report)

    def test_a_withheld_alert_is_never_covered_by_an_all_clear(self):
        """The regression this file exists to prevent, at its sharpest.

        Thirty Critical alerts the ceiling ate: chat never saw them and no triage
        session was opened. Printing "nothing was held back" over them, or a
        green header, is the same lie in one character. Now that the count is
        printed the card says so outright — but the veto stays, because a
        reader who skims to the ✅ must not find one.
        """
        events = [event(notified=False) for _ in range(30)]
        summary = filter_and_aggregate_events(events)
        report = generate_markdown_report(
            summary, cluster_name="test-cluster"
        )

        self.assertEqual(summary["cap_dropped"], 30)
        self.assertIn("*1 alert from 1 workload withheld by the daily ceiling and never reached chat.*", report)
        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertNotIn("🟢", report)
        self.assertIn("📊", report)

    def test_the_withheld_line_is_above_the_body(self):
        """Under the breakdown it is a footnote; above it, it is the headline.

        A day with both a listing and a ceiling drop must not bury the drop
        beneath five rows of informational churn.
        """
        events = [listed() for _ in range(6)] + [event(notified=False) for _ in range(4)]
        summary = filter_and_aggregate_events(events)
        report = generate_markdown_report(summary, cluster_name="test-cluster")

        self.assertLess(
            report.index("withheld by the daily ceiling"),
            report.index("Forwarded"),
        )

    def test_an_unreadable_ledger_is_not_a_quiet_day_either(self):
        """An unopened table measures nothing, so it cannot clear the day.

        `problems=` by keyword, because the second positional parameter is
        `cluster_name`: passed there, the list never reaches the guard and this
        read as a test of a branch it did not enter.
        """
        summary = filter_and_aggregate_events(
            [event(notified=False) for _ in range(3)]
        )
        self.assertEqual(summary["cap_dropped"], 3)

        report = generate_markdown_report(
            summary,
            cluster_name="test-cluster",
            problems=["`/nope/session_kv.db` — no session KV database found"],
        )
        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertIn("could not read the event ledger", report)
        self.assertIn("🔴", report)

    def test_two_clusters_do_not_merge_one_workload(self):
        """One session KV database serves every cluster profile in the pod.

        Keyed on namespace/workload/reason alone, `prod-api/payment-api` on two
        clusters is one line with the counts added together, and the recap says
        one service failed twice as often as it did while the other is invisible.
        """
        events = [listed(cluster="cluster-a"), listed(cluster="cluster-b")]
        summary = filter_and_aggregate_events(events)

        self.assertEqual(summary["unique_incidents"], 2)
        self.assertEqual([e["count"] for e in summary["entries"]], [1, 1])

        # The report runs on one cluster but reports rows from several, so a
        # foreign cluster is named and the local one is left as it always was.
        report = generate_markdown_report(summary, cluster_name="cluster-a")
        self.assertEqual(
            sorted(listed_labels(report)),
            ["cluster-b:prod-api/payment-api", "prod-api/payment-api"],
        )

    def test_excluded_namespace_leaves_the_headline_counts(self):
        """The summary must describe the same scope the breakdown does."""
        events = [event()] + [event(namespace="kube-system") for _ in range(500)]
        summary = filter_and_aggregate_events(events)

        self.assertEqual(summary["total_occurrences"], 1)
        self.assertEqual(summary["unique_incidents"], 1)

    def test_ledger_workload_names_are_used_as_stored(self):
        """The server already stripped the replica hash; a second pass merges services.

        `api-store` and `api-cache` both end in five alphanumerics, so a
        kind-agnostic strip turns both into `api` and the recap reports one
        workload that does not exist.
        """
        events = [
            listed(namespace="prod", workload="api-store", reason="CrashLoopBackOff"),
            listed(namespace="prod", workload="api-cache", reason="CrashLoopBackOff"),
        ]
        summary = filter_and_aggregate_events(events)

        self.assertEqual(
            sorted(e["workload"] for e in summary["entries"]),
            ["api-cache", "api-store"],
        )

    def test_rows_the_server_already_collapsed_group_together(self):
        events = [listed(workload="payment-api") for _ in range(2)]
        summary = filter_and_aggregate_events(events)

        self.assertEqual(len(summary["entries"]), 1)
        self.assertEqual(summary["entries"][0]["workload"], "payment-api")
        self.assertEqual(summary["entries"][0]["count"], 2)

    def test_report_uses_chat_markup_not_markdown(self):
        """stdout is delivered verbatim to Chat/Slack, which render neither."""
        _, report = recap([event()])

        self.assertNotIn("**", report)
        self.assertNotIn("###", report)

    def test_no_noise_reduction_claim_is_printed(self):
        """Every ledger row is one forwarded incident; there is no ratio to report."""
        summary, report = recap([event() for _ in range(3)])

        self.assertNotIn("noise reduction", report)
        self.assertNotIn("dedup_ratio", summary)




class TestReportWindow(unittest.TestCase):
    """Monday has to reach back over a weekend the cron never ran on.

    And the card has to say when it did. `report_date` is a single date, so a
    72-hour run headed by Monday's date attributes three days of churn to one
    unless the header discloses the window.
    """

    def test_monday_covers_the_weekend(self):
        # 2026-08-10 is a Monday.
        monday = datetime.datetime(2026, 8, 10, 17, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(eod_report_generator.default_window_hours(monday), 72)

    def test_other_weekdays_look_back_a_day(self):
        tuesday = datetime.datetime(2026, 8, 11, 17, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(eod_report_generator.default_window_hours(tuesday), 24)

    def _render(self, **kwargs):
        return generate_markdown_report(
            filter_and_aggregate_events([listed()]),
            cluster_name="c1",
            report_date="2026-08-10",
            **kwargs,
        )

    def test_a_weekend_catch_up_names_its_window_in_the_header(self):
        report = self._render(window_hours=72)

        self.assertIn("(2026-08-10, last 72h)", report.splitlines()[0])

    def test_an_ordinary_day_leaves_the_header_alone(self):
        """The control. Stating the default on every card is noise."""
        report = self._render(window_hours=24)

        self.assertIn("(2026-08-10)", report.splitlines()[0])
        self.assertNotIn("last 24h", report)

    def test_a_hand_run_window_is_named_too(self):
        """`--window-hours` is an operator override, and it moves the same scope."""
        report = self._render(window_hours=6)

        self.assertIn("(2026-08-10, last 6h)", report.splitlines()[0])

    def test_the_closing_total_does_not_call_the_window_today(self):
        """It is summed over `window_hours`, which on Mondays is three days.

        The ✅ line beside it is worded for the window, and this one has to
        agree: a card cannot label a weekend's count with a single day.
        """
        report = self._render(window_hours=72)

        self.assertIn("held back from chat in this window", report)
        self.assertNotIn("today", report)

    def test_main_hands_the_window_to_the_renderer(self):
        """The header can only disclose a window `main` bothers to pass down.

        Driven end to end because the renderer's default hides a broken wire:
        a `main` that resolves the window for the query and forgets to pass it
        on still prints a plausible card, and every unit test still passes.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session_kv.db")
            conn = sqlite3.connect(path)
            with conn:
                conn.execute(
                    "CREATE TABLE intercepted_events ("
                    " id INTEGER PRIMARY KEY AUTOINCREMENT, cluster TEXT DEFAULT '',"
                    " namespace TEXT, workload TEXT, object_uid TEXT DEFAULT '',"
                    " object_kind TEXT, reason TEXT, message TEXT, severity TEXT,"
                    " occurrences INTEGER, notified INTEGER, created_at TIMESTAMP)"
                )
            conn.close()

            argv = ["eod_report_generator.py", "--db", path, "--cluster-name", "c1"]
            out = io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(eod_report_generator, "default_window_hours",
                                      return_value=72), \
                    contextlib.redirect_stdout(out):
                eod_report_generator.main()

        self.assertIn(", last 72h)", out.getvalue().splitlines()[0])


class TestLedgerLoading(unittest.TestCase):
    """The generator reads the table session_kv_server actually writes."""

    def _db(self, rows, table_sql=None):
        path = os.path.join(self.tmp.name, "session_kv.db")
        conn = sqlite3.connect(path)
        with conn:
            conn.execute(
                table_sql
                or """
                CREATE TABLE intercepted_events (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    cluster     TEXT NOT NULL DEFAULT '',
                    namespace   TEXT NOT NULL DEFAULT '',
                    workload    TEXT NOT NULL DEFAULT '',
                    object_uid  TEXT NOT NULL DEFAULT '',
                    object_kind TEXT NOT NULL DEFAULT '',
                    reason      TEXT NOT NULL DEFAULT '',
                    message     TEXT NOT NULL DEFAULT '',
                    severity    TEXT NOT NULL DEFAULT '',
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    notified    INTEGER NOT NULL DEFAULT 0,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            for ns, workload, reason, notified, age_hours in rows:
                conn.execute(
                    "INSERT INTO intercepted_events "
                    "(namespace, workload, object_uid, object_kind, reason, message, "
                    " severity, occurrences, notified, created_at) "
                    "VALUES (?, ?, ?, 'Pod', ?, 'msg', 'Warning', 2, ?, "
                    "        datetime('now', ?))",
                    (ns, workload, f"uid-{workload}", reason, notified, f"-{age_hours} hours"),
                )
        conn.close()
        return path

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_drift_rows_are_not_counted_as_watcher_events(self):
        """`intercepted_events` has two writers; this recap reports one of them.

        The drift detector's injects land in the same table under
        `reason = 'OutOfBandChange'`. Every number this report prints is
        labelled as the event watcher's — "Forwarded N events", "N alerts went
        to chat", the clusters in the fan-in header — so a drift row counted
        here inflates all of them with no way to separate them again.
        """
        path = self._db(
            [
                ("prod", "api", "OOMKilled", 1, 2),
                ("prod", "checkout", eod_report_generator.DRIFT_LEDGER_REASON, 1, 2),
                ("prod", "billing", eod_report_generator.DRIFT_LEDGER_REASON, 0, 2),
            ]
        )
        rows = load_intercepted_events(path, window_hours=24)

        self.assertEqual(
            [row["workload"] for row in rows],
            ["api"],
            "a drift row reached the event watcher's recap",
        )

    def test_duplicate_of_is_read_when_the_column_exists(self):
        path = self._db([("prod", "api", "BackOff", 1, 2), ("prod", "api", "BackOff", 0, 1)])
        conn = sqlite3.connect(path)
        with conn:
            conn.execute("ALTER TABLE intercepted_events ADD COLUMN duplicate_of INTEGER")
            conn.execute("UPDATE intercepted_events SET duplicate_of = 1 WHERE id = 2")
        conn.close()

        rows = load_intercepted_events(path, window_hours=24)

        self.assertEqual(sorted(row["duplicate_of"] for row in rows if row["duplicate_of"]), [1])
        self.assertEqual(filter_and_aggregate_events(rows)["cap_dropped"], 0)

    def test_a_ledger_without_duplicate_of_still_loads(self):
        rows = load_intercepted_events(self._db([("prod", "api", "BackOff", 0, 1)]), window_hours=24)

        self.assertEqual([row["duplicate_of"] for row in rows], [None])

    def test_the_drift_reason_matches_the_writer(self):
        """The constant is copied rather than imported; this is what pins it.

        Importing session_kv_server here would pull in FastAPI for a cron
        script that needs neither. The cost of copying is that a rename can
        miss one side, and the failure is silent: drift rows fold back into the
        watcher's totals and every number goes up a little.
        """
        source = (Path(__file__).resolve().parent / "session_kv_server.py").read_text()
        self.assertIn(
            f'DRIFT_LEDGER_REASON = "{eod_report_generator.DRIFT_LEDGER_REASON}"',
            source,
        )

    def test_stall_rows_are_not_counted_as_watcher_events(self):
        path = self._db(
            [
                ("prod", "api", "OOMKilled", 1, 2),
                ("prod", "Deployment/checkout", eod_report_generator.STALL_LEDGER_REASON, 1, 2),
            ]
        )
        rows = load_intercepted_events(path, window_hours=24)

        self.assertEqual(
            [row["workload"] for row in rows],
            ["api"],
            "a stall row reached the event watcher's recap",
        )

    def test_the_stall_reason_matches_the_writer(self):
        source = (Path(__file__).resolve().parent / "session_kv_server.py").read_text()
        self.assertIn(
            f'STALL_LEDGER_REASON = "{eod_report_generator.STALL_LEDGER_REASON}"',
            source,
        )

    def test_window_excludes_older_rows(self):
        path = self._db(
            [
                ("prod", "api", "OOMKilled", 1, 2),
                ("prod", "worker", "BackOff", 0, 40),
            ]
        )
        rows = load_intercepted_events(path, window_hours=24)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["workload"], "api")
        self.assertTrue(rows[0]["notified"])

    def test_the_cluster_column_is_read_when_present(self):
        """The column the recap groups and scopes by, read as stored."""
        path = self._db(
            [("prod", "api", "OOMKilled", 1, 2)],
            table_sql="""
            CREATE TABLE intercepted_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                cluster     TEXT NOT NULL DEFAULT 'cluster-b',
                namespace   TEXT NOT NULL DEFAULT '',
                workload    TEXT NOT NULL DEFAULT '',
                object_uid  TEXT NOT NULL DEFAULT '',
                object_kind TEXT NOT NULL DEFAULT '',
                reason      TEXT NOT NULL DEFAULT '',
                message     TEXT NOT NULL DEFAULT '',
                severity    TEXT NOT NULL DEFAULT '',
                occurrences INTEGER NOT NULL DEFAULT 1,
                notified    INTEGER NOT NULL DEFAULT 0,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
        )
        self.assertEqual(
            load_intercepted_events(path, window_hours=24)[0]["cluster"], "cluster-b"
        )

    def test_a_table_without_the_cluster_column_is_a_read_failure(self):
        """A pre-release shape the writer cannot use, not an older one to tolerate.

        `record_intercepted_event` names `cluster` in its INSERT
        unconditionally and swallows the resulting `no such column` per event,
        so on this shape nothing is ever recorded. Reading it as an empty ledger
        would print a green all-clear every weekday over a table no event can
        reach. It is reported as a read failure, which the recap renders as 🔴
        with the path named.
        """
        err = io.StringIO()
        path = self._db(
            [("prod", "api", "OOMKilled", 1, 2)],
            table_sql="""
            CREATE TABLE intercepted_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                namespace   TEXT NOT NULL DEFAULT '',
                workload    TEXT NOT NULL DEFAULT '',
                object_uid  TEXT NOT NULL DEFAULT '',
                object_kind TEXT NOT NULL DEFAULT '',
                reason      TEXT NOT NULL DEFAULT '',
                message     TEXT NOT NULL DEFAULT '',
                severity    TEXT NOT NULL DEFAULT '',
                occurrences INTEGER NOT NULL DEFAULT 1,
                notified    INTEGER NOT NULL DEFAULT 0,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
        )
        problems = []
        with mock.patch.object(eod_report_generator.sys, "stderr", err):
            rows = load_intercepted_events(path, window_hours=24, problems=problems)

        self.assertEqual(rows, [])
        self.assertEqual(len(problems), 1)
        self.assertIn(path, problems[0])
        self.assertIn("cluster", problems[0])
        self.assertIn("drop the table", problems[0])

        report = generate_markdown_report(
            filter_and_aggregate_events(rows),
            cluster_name="prod",
            report_date="2026-08-14",
            problems=problems,
        )
        self.assertTrue(report.startswith("🔴"), report.splitlines()[0])
        self.assertNotIn("Nothing was held back from chat in this window", report)

    def test_a_table_without_the_uid_column_is_a_read_failure_too(self):
        """`object_uid` is in the INSERT, so it fails the same way `cluster` does.

        A pre-release database carrying every other column still records
        nothing, and the empty table it leaves behind reads as a quiet fleet.
        The distinction worth keeping is against `delivery_error`, which the
        INSERT does not name and which is therefore tolerated as ''.
        """
        err = io.StringIO()
        # Seeded with no rows, because that is the production shape: the writer
        # names `object_uid`, so on this table every write raises and is
        # swallowed, and the recap meets an empty ledger.
        path = self._db(
            [],
            table_sql="""
            CREATE TABLE intercepted_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                cluster     TEXT NOT NULL DEFAULT '',
                namespace   TEXT NOT NULL DEFAULT '',
                workload    TEXT NOT NULL DEFAULT '',
                object_kind TEXT NOT NULL DEFAULT '',
                reason      TEXT NOT NULL DEFAULT '',
                message     TEXT NOT NULL DEFAULT '',
                severity    TEXT NOT NULL DEFAULT '',
                occurrences INTEGER NOT NULL DEFAULT 1,
                notified    INTEGER NOT NULL DEFAULT 0,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
        )
        problems = []
        with mock.patch.object(eod_report_generator.sys, "stderr", err):
            rows = load_intercepted_events(path, window_hours=24, problems=problems)

        self.assertEqual(rows, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("object_uid", problems[0])
        self.assertIn("drop the table", problems[0])

    def test_missing_table_reports_rather_than_crashing(self):
        """A volume that predates the ledger has the DB but not the table."""
        path = os.path.join(self.tmp.name, "session_kv.db")
        sqlite3.connect(path).close()

        self.assertEqual(load_intercepted_events(path), [])

    def test_absent_database_says_so_on_stderr(self):
        """An unmounted volume must not read as a quiet fleet."""
        err = io.StringIO()
        with mock.patch.object(eod_report_generator.sys, "stderr", err):
            rows = load_intercepted_events(os.path.join(self.tmp.name, "nope.db"))

        self.assertEqual(rows, [])
        self.assertIn("no session KV database found", err.getvalue())

    def test_the_env_var_the_server_reads_is_searched_first(self):
        """SESSION_KV_DB_PATH is what session_kv_server.py and the operator use."""
        path = self._db([("prod", "api", "OOMKilled", 1, 2)])

        with mock.patch.dict(os.environ, {"SESSION_KV_DB_PATH": path}):
            rows = load_intercepted_events(window_hours=24)

        self.assertEqual([r["workload"] for r in rows], ["api"])



class TestTheRecapReadsOneDatabaseAndOnlyATrustedOne(unittest.TestCase):
    """A fallback that succeeds is as dangerous as one that fails loudly.

    `load_intercepted_events` stops at the first candidate that reads and
    discards the earlier failures, so a search that quietly moves on renders a
    normal-looking recap over whatever it landed on. What keeps that honest is
    the candidate list: nothing on it is writable by the workload.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.err = io.StringIO()
        patcher = mock.patch.object(eod_report_generator.sys, "stderr", self.err)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ledger(self, name, workload):
        path = os.path.join(self.tmp.name, name)
        conn = sqlite3.connect(path)
        with conn:
            conn.execute(
                "CREATE TABLE intercepted_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " cluster TEXT DEFAULT '', namespace TEXT, workload TEXT,"
                " object_uid TEXT DEFAULT '', object_kind TEXT,"
                " reason TEXT, message TEXT, severity TEXT, occurrences INTEGER,"
                " notified INTEGER, created_at TIMESTAMP, delivery_error TEXT DEFAULT '')"
            )
            conn.execute(
                "INSERT INTO intercepted_events (namespace, workload, object_kind, reason,"
                " message, severity, occurrences, notified, created_at)"
                " VALUES ('prod', ?, 'Pod', 'OOMKilled', 'm', 'Critical', 1, 1, datetime('now'))",
                (workload,),
            )
        conn.close()
        return path

    def test_no_built_in_candidate_path_is_writable_by_the_workload(self):
        """`/tmp` held a candidate, and anything the agent runs can write there.

        A stray file — a leftover scratch database from a debugging session, or
        one planted deliberately — would have supplied the whole recap.

        `SESSION_KV_DB_PATH` is cleared rather than asserted on. An operator who
        points it somewhere odd has made a choice; the built-in list is what
        answers when nobody chose, and that is what must not be world-writable.
        Clearing it also makes this deterministic: the variable is set by other
        tests in this suite, and to a tempdir under `/tmp`.
        """
        with mock.patch.dict(os.environ, {}, clear=True):
            candidates = eod_report_generator.default_db_paths()
        self.assertTrue(candidates)
        for path in candidates:
            self.assertFalse(
                path.startswith("/tmp/"),
                f"{path} is world-writable in the agent container",
            )

    def test_the_named_ledger_is_the_one_read(self):
        path = self._ledger("session_kv.db", "api")
        events = load_intercepted_events(path, window_hours=24)
        self.assertEqual([e["workload"] for e in events], ["api"])




class TheAllClearClaimsOnlyWhatWasMeasured(unittest.TestCase):
    """The recap never contacts the watcher, so it cannot vouch for it.

    Both tables it reads are written by the daemon's `/inject` path, so zero
    rows means no event arrived — which a dead, crash-looping or deliberately
    stopped watcher produces exactly as readily as a quiet fleet.
    `EVENT_WATCHER_ENABLED=false` is a documented emergency stop, and the old
    wording gave it a daily green light for as long as it stayed off.
    """

    def test_the_all_clear_does_not_assert_the_daemon_is_running(self):
        _, report = recap([])
        self.assertIn("✅", report)
        self.assertNotIn("Watcher daemon active", report)
        self.assertNotIn("streaming GKE events", report)

    def test_it_says_what_it_actually_read_instead(self):
        _, report = recap([])
        self.assertIn("reports the ledger, not the watcher", report)

    def test_a_day_whose_events_all_reached_chat_still_reads_true(self):
        """The branch fires here too, so it cannot claim an empty ledger.

        One Critical was forwarded and posted: nothing was held back, but
        something certainly reached the ledger.
        """
        events = [
            {
                "cluster": "", "namespace": "prod", "workload": "api", "object_kind": "Pod",
                "reason": "OOMKilled", "message": "m", "severity": "Critical",
                "occurrences": 1, "notified": True, "delivery_error": "",
                "created_at": "2026-08-14 10:00:00",
            }
        ]
        _, report = recap(events)
        self.assertIn("Nothing was held back from chat", report)
        self.assertNotIn("No events reached the ledger", report)


class TestAnUnreadableLedgerIsNotAQuietDay(unittest.TestCase):
    """A broken reporting path must not render as a clean bill of health.

    Every read failure returns `[]`, which aggregates to the same empty summary
    a quiet fleet produces. The warning goes to stderr, and this job runs
    `no_agent` — its stdout is the entire chat message, so stderr reaches the
    container log and nobody else. Left there, the one reader who could notice
    the watcher had stopped is told in green that it is streaming fine.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.err = io.StringIO()
        patcher = mock.patch.object(eod_report_generator.sys, "stderr", self.err)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _render(self, db_path):
        problems = []
        events = load_intercepted_events(db_path, window_hours=24, problems=problems)
        summary = filter_and_aggregate_events(events)
        return generate_markdown_report(
            summary,
            cluster_name="prod",
            report_date="2026-08-14",
            problems=problems,
        ), problems

    def _empty_ledger(self):
        path = os.path.join(self.tmp.name, "session_kv.db")
        conn = sqlite3.connect(path)
        with conn:
            conn.execute(
                "CREATE TABLE intercepted_events ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, cluster TEXT DEFAULT '',"
                " namespace TEXT, workload TEXT, object_uid TEXT DEFAULT '',"
                " object_kind TEXT, reason TEXT, message TEXT, severity TEXT,"
                " occurrences INTEGER, notified INTEGER, created_at TIMESTAMP)"
            )
        conn.close()
        return path

    def test_an_absent_database_is_named_in_the_report_body(self):
        missing = os.path.join(self.tmp.name, "nope.db")

        report, problems = self._render(missing)

        self.assertEqual(len(problems), 1)
        self.assertIn(missing, report)
        self.assertIn("could not read the event ledger", report)
        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertTrue(report.startswith("🔴"), report.splitlines()[0])
        # The zeroes are the absence of a measurement, not a measurement of
        # zero; printed bare they read as a quiet day.
        self.assertNotIn("Events Forwarded", report)
        self.assertNotIn("📉", report)

    def test_a_missing_table_is_named_in_the_report_body(self):
        """The rollback path: the volume predates the ledger, so the DB is there."""
        path = os.path.join(self.tmp.name, "session_kv.db")
        sqlite3.connect(path).close()

        report, problems = self._render(path)

        self.assertEqual(len(problems), 1)
        self.assertIn("intercepted_events", problems[0])
        self.assertIn(path, report)
        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertTrue(report.startswith("🔴"), report.splitlines()[0])

    def test_a_missing_table_is_not_also_called_a_missing_database(self):
        """Two different faults pointing at two different things.

        Nothing on any path means the volume is not mounted; a database that
        was found and would not read means the schema is behind. Reporting both
        sends whoever is paged to check the wrong one.
        """
        path = os.path.join(self.tmp.name, "session_kv.db")
        sqlite3.connect(path).close()

        _, problems = self._render(path)

        self.assertNotIn("no session KV database found", self.err.getvalue())
        self.assertEqual([p for p in problems if "no session KV database" in p], [])

    def test_a_readable_path_discards_an_earlier_failure(self):
        """A fault another candidate made up for is not the recap's business."""
        broken = os.path.join(self.tmp.name, "broken.db")
        sqlite3.connect(broken).close()
        good = self._empty_ledger()

        with mock.patch.object(
            eod_report_generator, "default_db_paths", lambda: [broken, good]
        ):
            problems = []
            load_intercepted_events(window_hours=24, problems=problems)

        self.assertEqual(problems, [])

    def test_a_genuinely_quiet_day_is_still_green(self):
        """The negative control: the all-clear has to survive, or it means nothing."""
        report, problems = self._render(self._empty_ledger())

        self.assertEqual(problems, [])
        self.assertTrue(report.startswith("🟢"), report.splitlines()[0])
        self.assertIn("Nothing was held back from chat in this window", report)
        self.assertIn("*0 informational events* held back from chat in this window", report)
        self.assertNotIn("could not read the event ledger", report)


class TestAnUndeliveredAlertIsNotADeliveredOne(unittest.TestCase):
    """`notified` is written before the post is attempted, so it can be wrong.

    The session server writes the ledger row and only then hands the send to a
    background task; when that send fails it corrects the row with
    `mark_delivery_failed`. These tests are the recap's half of that contract:
    the corrected row must never be counted as an alert the on-call has already
    read, and — since the recap does not report undelivered alerts — must still
    stop the recap calling the day clean.
    """

    def undelivered(self, **overrides):
        row = event(notified=True, delivery_error="no message id from 'google_chat'")
        row.update(overrides)
        return row

    def test_an_undelivered_alert_is_not_counted_as_one_that_went_to_chat(self):
        """The false-reassurance case, stated at the counter that produces it.

        `alerts_posted` feeds "*N alerts* went to chat as it happened and are
        not repeated here", and under the Info-only default it is also the
        reason the workload is left out of the body. Counting an undelivered
        alert there tells the reader to go and find a message that was never
        sent.
        """
        summary = filter_and_aggregate_events([self.undelivered()])

        self.assertEqual(summary["alerts_posted"], 0)
        self.assertEqual(summary["delivery_failed"], 1)
        # Not the ceiling: that is the fleet's own policy working as intended,
        # and pointing the reader at ALERT_DAILY_LIMITS would send them to tune
        # a limit that is not the fault.
        self.assertEqual(summary["cap_dropped"], 0)
        # Not informational either, which is the bucket that would hide it.
        self.assertEqual(summary["suppressed_info"], 0)

    def test_the_undelivered_alert_is_not_named_either(self):
        """The accepted gap, pinned so it cannot be reintroduced by accident.

        An undelivered Critical is the one case where nothing else records the
        event at all — the alert is not in chat and no metric counts it, so the
        `delivery_error` column is the only trace. This recap still does not
        report it: its subject is informational events. The decision is
        deliberate and the gap is real; SOP, "What this recap does not report",
        is where it is written down.
        """
        report = generate_markdown_report(
            filter_and_aggregate_events([self.undelivered()]),
            cluster_name="test-cluster",
        )

        self.assertNotIn("Alerts That Never Reached Chat", report)
        self.assertNotIn("payment-api", report)
        self.assertNotIn("no message id from 'google_chat'", report)
        self.assertIn("*Alerts Raised:* 0", report)

    def test_a_failed_delivery_still_withholds_the_all_clear(self):
        """Not reported is not the same as did not happen.

        A report that ends "nothing was held back from chat in this window"
        over a day whose alerts never arrived is not silence about the failure,
        it is a denial of it — and 🟢 says the same thing in one character.
        """
        report = generate_markdown_report(
            filter_and_aggregate_events([self.undelivered()]),
            cluster_name="test-cluster",
        )

        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertNotIn("🟢", report)
        self.assertIn("📊", report)

    def test_a_delivered_alert_is_unaffected(self):
        """The control. Without it every assertion above passes on a no-op."""
        summary = filter_and_aggregate_events([event(notified=True)])

        self.assertEqual(summary["alerts_posted"], 1)
        self.assertEqual(summary["delivery_failed"], 0)
        report = generate_markdown_report(summary, cluster_name="test-cluster")
        self.assertNotIn("Alerts That Never Reached Chat", report)
        self.assertIn("*Alerts Raised:* 1", report)
        # Still a green day: one delivered alert is the system working.
        self.assertIn("Nothing was held back from chat in this window", report)

    def test_a_ledger_without_the_column_still_reads(self):
        """A session server predating the write-back writes no such column.

        Naming it unconditionally in the SELECT would cost the whole day's
        ledger for nothing: the INSERT does not name `delivery_error`, so this
        shape is still recording events correctly and only the write-back
        fails. `cluster` is the opposite case and is a read failure — see
        `test_a_table_without_the_cluster_column_is_a_read_failure`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session_kv.db")
            conn = sqlite3.connect(path)
            conn.execute(
                """
                CREATE TABLE intercepted_events (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    cluster     TEXT NOT NULL DEFAULT '',
                    namespace   TEXT NOT NULL DEFAULT '',
                    workload    TEXT NOT NULL DEFAULT '',
                    object_uid  TEXT NOT NULL DEFAULT '',
                    object_kind TEXT NOT NULL DEFAULT '',
                    reason      TEXT NOT NULL DEFAULT '',
                    message     TEXT NOT NULL DEFAULT '',
                    severity    TEXT NOT NULL DEFAULT '',
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    notified    INTEGER NOT NULL DEFAULT 0,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "INSERT INTO intercepted_events "
                "(namespace, workload, reason, severity, notified, created_at) "
                "VALUES ('prod', 'api', 'OOMKilled', 'Critical', 1, datetime('now'))"
            )
            conn.commit()
            conn.close()

            rows = load_intercepted_events(path, window_hours=24)

        self.assertEqual(len(rows), 1)
        # Absent reads as "no failure recorded", which is the truthful answer
        # for a row whose delivery nobody ever checked.
        self.assertEqual(rows[0]["delivery_error"], "")
        self.assertTrue(rows[0]["notified"])


class TestTheHeaderGradesTheDayAndNotTheListing(unittest.TestCase):
    """The header must carry the worst thing the ledger saw, busy day or not.

    The listing is fixed to Info, so a single informational event fills
    `entries` and almost every real day takes the listing arm. A header graded
    only on the quiet arm therefore opens 📊 on precisely the days that have
    something wrong.

    The recap does not report withheld or undelivered alerts, so the header has
    no colour left to signal them with — but 🟢 is an assertion that the day was
    clean, and it must not be spent on a day that was not. Those days fall to
    📊: neutral, which is honest, where green would not be.
    """

    def setUp(self):
        # The informational event that makes the day a listing day.
        self.routine = event(
            workload="log-shipper", reason="BackOff", severity="Info", notified=False
        )

    def header(self, events, expect_listing=True):
        summary, report = recap(events)
        if expect_listing:
            self.assertTrue(summary["entries"], "the day must take the listing arm")
        return report.splitlines()[0]

    def test_a_busy_day_with_an_undelivered_alert_is_not_green(self):
        undelivered = event(notified=True, delivery_error="no message id from 'google_chat'")

        self.assertTrue(self.header([self.routine, undelivered]).startswith("📊"))

    def test_a_busy_day_with_nothing_wrong_still_opens_with_the_chart(self):
        """The control. Without it every assertion here passes on a no-op."""
        self.assertTrue(self.header([self.routine]).startswith("📊"))

    def test_a_quiet_day_hiding_withheld_alerts_is_not_green(self):
        """The bug this gating exists to close.

        No informational events, so nothing to list and nothing to say — and 30
        Criticals the ceiling ate. Graded on `entry_count` alone the report
        opened 🟢 over them.
        """
        header = self.header(
            [event(notified=False) for _ in range(30)], expect_listing=False
        )

        self.assertTrue(header.startswith("📊"))

    def test_a_genuinely_empty_day_is_the_only_green_one(self):
        """The control for the control: 🟢 has to still be reachable."""
        self.assertTrue(self.header([], expect_listing=False).startswith("🟢"))

    def test_an_unreadable_ledger_outranks_everything(self):
        _, report = recap(
            [self.routine],
            problems=["`/nope/session_kv.db` — no session KV database found"],
        )

        self.assertTrue(report.splitlines()[0].startswith("🔴"))


class TestTheTalliesCountWhatTheyClaimToCount(unittest.TestCase):
    """The two alert tallies count rows, not the groups those rows landed in.

    Both are printed as a number of alerts and both veto the all-clear, so a
    group total standing in for either would deny a day over events that
    reached chat.
    """

    def test_the_undelivered_tally_counts_only_the_undelivered_rows(self):
        # One failed post among nine that arrived. Same workload, reason and
        # severity, so the ledger rows land in one group.
        events = [event(notified=True) for _ in range(9)]
        events.append(event(notified=True, delivery_error="no message id from 'google_chat'"))

        summary = filter_and_aggregate_events(events)

        self.assertEqual(summary["delivery_failed"], 1)

    def test_the_withheld_tally_counts_only_the_withheld_rows(self):
        """One withheld alert among nine that reached chat is one, not ten."""
        events = [event(notified=True) for _ in range(9)]
        events.append(event(notified=False))

        summary = filter_and_aggregate_events(events)

        self.assertEqual(summary["cap_dropped"], 1)
        self.assertEqual(summary["alerts_posted"], 9)


class TestTheListingIsFixedToInfo(unittest.TestCase):
    """Nothing widens the listing: it is a constant, not a knob.

    The recap's whole subject is the events chat was not told about, and those
    are the informational ones. A Critical or a Warning either reached chat or
    was withheld by the alert ceiling, and both of those are somebody else's
    report.
    """

    def test_the_listing_is_info_and_nothing_else(self):
        self.assertEqual(set(LISTED_SEVERITIES), {"Info"})

    def test_only_the_informational_event_is_listed(self):
        events = [
            event(reason="OOMKilled", severity="Critical", notified=True),
            event(reason="Unhealthy", severity="Warning", notified=True),
            event(reason="BackOff", severity="Info", notified=False),
        ]

        summary = filter_and_aggregate_events(events)

        self.assertEqual([e["reason"] for e in summary["entries"]], ["BackOff"])


class TestTheNamespaceFilterDoesNotReachTheAlertVeto(unittest.TestCase):
    """`EOD_EXCLUDE_NAMESPACES` is a noise filter, and stops where the noise does.

    `kube-system` ships excluded and the watcher forwards it anyway. The recap
    does not report withheld or undelivered alerts from anywhere — but it must
    still count them, from every namespace, because that count is what stops it
    printing an all-clear. A `continue` on the excluded row would let a
    control-plane delivery failure end the day green.

    The informational tally is the deliberate exception, and the class named
    below pins what pays for it. Counting excluded `Info` churn in the veto
    would leave every stock install permanently out of all-clear on `kube-system`
    `BackOff` noise, which is the one thing the filter exists to stop reporting.
    """

    report = staticmethod(recap)

    def test_an_undelivered_alert_in_an_excluded_namespace_still_vetoes(self):
        summary, report = self.report(
            [event(namespace="kube-system", workload="kube-apiserver",
                   delivery_error="no message id from 'google_chat'")]
        )

        self.assertEqual(summary["delivery_failed"], 1)
        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertNotIn("🟢", report)
        # Not named, per this recap's scope — the veto is the whole effect.
        self.assertNotIn("kube-apiserver", report)

    def test_a_withheld_alert_in_an_excluded_namespace_still_vetoes(self):
        summary, report = self.report(
            [event(namespace="kube-system", workload="kube-apiserver", notified=False)]
        )

        self.assertEqual(summary["cap_dropped"], 1)
        self.assertNotIn("Nothing was held back from chat in this window", report)
        self.assertNotIn("🟢", report)
        self.assertNotIn("kube-apiserver", report)
        # The withheld line counts the excluded workload too. Without it, the
        # line says "1 alert from 0 workloads".
        self.assertIn("*1 alert from 1 workload withheld", report)

    def test_an_excluded_alert_that_reached_chat_is_not_counted_as_withheld(self):
        """Excluding a namespace drops the row from the counts, not into another one.

        Folding `not excluded` into the `notified` branch instead of nesting it
        lets a delivered alert fall through to the `else` and be counted as one
        the daily ceiling ate — which would then veto a legitimate all-clear.
        """
        summary, report = self.report(
            [event(namespace="kube-system", workload="kube-apiserver", notified=True)]
        )

        self.assertEqual(summary["cap_dropped"], 0)
        self.assertEqual(summary["alerts_posted"], 0)
        self.assertIn("Nothing was held back from chat in this window", report)

    def test_informational_churn_in_an_excluded_namespace_stays_excluded(self):
        """The filter's actual job, and the reason it exists."""
        events = [
            event(namespace="kube-system", workload="kube-proxy", severity="Info",
                  notified=False)
            for _ in range(50)
        ]
        summary, report = self.report(events)

        self.assertEqual(summary["suppressed_info"], 0)
        self.assertEqual(summary["entries"], [])
        self.assertEqual(summary["unique_incidents"], 0)
        self.assertEqual(listing_of(report), [])
        self.assertNotIn("kube-proxy", report)

    def test_the_closing_lines_admit_the_filter_narrowed_them(self):
        """A count over part of the fleet must not read as a count over all of it."""
        events = [
            event(namespace="kube-system", workload="kube-proxy", severity="Info",
                  notified=False)
        ]
        _, excluded = self.report(events)
        _, clean = self.report([event(severity="Info", notified=False)])

        self.assertIn("outside this recap's scope", excluded)
        self.assertNotIn("outside this recap's scope", clean)

    def test_an_all_clear_over_excluded_churn_says_what_it_did_not_look_at(self):
        events = [
            event(namespace="kube-system", workload="kube-proxy", severity="Info",
                  notified=False)
        ]
        _, report = self.report(events)

        self.assertIn("Nothing was held back from chat in this window.", report)
        self.assertIn("outside this recap's scope", report)


class TestTheCountsSayWhatTheyCover(unittest.TestCase):
    """The numbers are summed over every severity. The listing under them is not.

    `LISTED_SEVERITIES` holds `Info` alone while `total_occurrences` and
    `unique_incidents` count every row in scope, so a day of ceiling-dropped
    Criticals reports events and groups no listed line accounts for. A
    delivered alert is already explained in words — "*N alerts* went to chat",
    "*Alerts Raised:* N" — which leaves the ceiling drop and the failed
    delivery as the residue nothing accounts for, and those two are the gate.

    Both qualifications share one line, printed once. Appended to each claim
    instead, the namespace note reached the headline, the ✅ and the 📉 of one
    small card, and a note printed three times is read none.
    """

    report = staticmethod(recap)

    SEVERITY_NOTE = "Counts cover every severity; only informational events are listed."
    SCOPE_NOTE = "Namespaces in `EOD_EXCLUDE_NAMESPACES` are outside this recap's scope."

    def test_a_ceiling_drop_in_the_counts_is_declared(self):
        """The headline counts a Critical the listing cannot show."""
        summary, report = self.report([listed(), event(notified=False)])

        self.assertEqual(summary["cap_dropped"], 1)
        self.assertEqual(summary["total_occurrences"], 2)
        self.assertEqual(len(listing_of(report)), 1)
        self.assertIn(self.SEVERITY_NOTE, report)

    def test_a_day_of_ceiling_drops_alone_still_declares_it(self):
        """The card with no listing at all — three bullets are the whole of it.

        30 events across 30 groups over a listing naming none of them is the
        shape the note exists for, and the one card where the reader has
        nothing else to reconcile the numbers against.
        """
        summary, report = self.report(
            [event(workload=f"svc-{i}", notified=False) for i in range(30)]
        )

        self.assertEqual(summary["cap_dropped"], 30)
        self.assertEqual(listing_of(report), [])
        self.assertIn("• *Events Forwarded:* 30", report)
        self.assertIn(self.SEVERITY_NOTE, report)

    def test_an_undelivered_alert_is_the_other_trigger(self):
        summary, report = self.report([event(delivery_error="chat 503")])

        self.assertEqual(summary["delivery_failed"], 1)
        self.assertIn(self.SEVERITY_NOTE, report)

    def test_an_informational_day_does_not_qualify_what_needs_no_qualifying(self):
        """The control. Every counted row is a listed row, so the numbers reconcile."""
        _, report = self.report([listed(), listed(workload="web")])

        self.assertNotIn(self.SEVERITY_NOTE, report)

    def test_a_delivered_alert_is_explained_by_the_sentence_it_is_already_in(self):
        """The second control, and the reason the gate is not `severity != Info`.

        A Critical that reached chat is counted in the headline and absent from
        the listing, exactly like a cap-dropped one — but "*1 alert* went to
        chat as it happened and is not repeated here" has already said so, and
        a second sentence saying it again is the repetition this line replaced.
        """
        _, report = self.report([listed(), event()])

        self.assertIn("*1 alert* went to chat as it happened", report)
        self.assertNotIn(self.SEVERITY_NOTE, report)

    def test_the_namespace_note_is_printed_once_and_not_three_times(self):
        """A kube-system-only day carries the bullet counts, the ✅ and the 📉.

        The note used to be appended to all three. One card, one statement of
        what it did not read.
        """
        _, report = self.report(
            [event(namespace="kube-system", workload="kube-proxy", severity="Info",
                   notified=False)]
        )

        self.assertEqual(report.count(self.SCOPE_NOTE), 1)
        # Still on the card, and still above both lines that used to carry it.
        self.assertIn("Nothing was held back from chat in this window.", report)
        self.assertIn("📉", report)
        self.assertLess(report.index(self.SCOPE_NOTE), report.index("✅"))

    def test_both_qualifications_share_one_line(self):
        """A day needing each of them prints two sentences, not two lines."""
        _, report = self.report([
            listed(),
            event(notified=False),
            event(namespace="kube-system", workload="kube-proxy", notified=False),
        ])

        self.assertEqual(report.count(self.SEVERITY_NOTE), 1)
        self.assertEqual(report.count(self.SCOPE_NOTE), 1)
        self.assertIn(f"_{self.SEVERITY_NOTE} {self.SCOPE_NOTE}_", report)


class TestAnExclusionDoesNotBarTheGreenHeader(unittest.TestCase):
    """A veto that fires every day is not a veto.

    Vetoing green on `excluded_occurrences` reads defensible in isolation: the
    recap did not look in the excluded namespaces, so green overclaims by a
    little. It does not survive the deployment. `kube-system` ships in
    `DEFAULT_EXCLUDE_NAMESPACES` and the watcher runs with no namespace filter
    of its own, so on any real cluster that count is non-zero every day of the
    year — the header would be pinned to 📊 permanently, 🟢 unreachable outside
    an empty ledger, and 📊 itself would stop marking the days it exists to
    mark. Three-state grading that can only emit one state grades nothing.

    What carries the caveat instead is the ✅, in words, one line below. That
    was always the better place for it, and it was the argument for the veto in
    the first place.

    The alert tallies are unfiltered and still veto, so this changes nothing
    about a day a ceiling drop or a failed delivery spoiled: those were never
    green.
    """

    report = staticmethod(recap)

    def excluded_churn(self):
        return [
            event(namespace="kube-system", workload="kube-proxy", severity="Info",
                  notified=False)
        ]

    def test_a_day_of_excluded_churn_is_still_green(self):
        _, report = self.report(self.excluded_churn())

        self.assertIn("🟢", report)
        self.assertNotIn("📊", report)
        # Green, and the sentence beside it still says what "in scope" left out.
        self.assertIn("Nothing was held back from chat in this window.", report)
        self.assertIn("outside this recap's scope", report)

    def test_a_ceiling_drop_still_bars_green(self):
        """The control that keeps the veto from being deleted wholesale.

        `excluded_occurrences` stopped vetoing; `cap_dropped` did not. Without
        this the change above is indistinguishable from removing the gate.
        """
        summary, report = self.report(
            [event(namespace="kube-system", workload="kube-proxy", notified=False)]
        )

        self.assertEqual(summary["cap_dropped"], 1)
        self.assertNotIn("🟢", report)
        self.assertIn("📊", report)

    def test_in_scope_churn_is_neutral_not_green(self):
        """The other control: green tracks `all_clear`, not the exclusion list."""
        with exclude(""):
            _, report = self.report(self.excluded_churn())

        # Nothing excluded now, so the same rows are ordinary listed churn.
        self.assertNotIn("🟢", report)
        self.assertIn("📊", report)

        _, empty = self.report([])
        self.assertIn("🟢", empty)
        self.assertIn("Nothing was held back from chat in this window.", empty)
        self.assertNotIn("outside this recap's scope", empty)

    def test_an_excluded_delivered_alert_does_not_bar_green(self):
        """A delivered alert in an excluded namespace spoils nothing.

        It is not withheld, so the ✅ is correct, and after this change the
        header agrees with it instead of contradicting it.
        """
        summary, report = self.report(
            [event(namespace="kube-system", workload="kube-apiserver", notified=True)]
        )

        self.assertEqual(summary["cap_dropped"], 0)
        self.assertIn("🟢", report)
        self.assertIn("Nothing was held back from chat in this window.", report)



class TestTheHeaderSaysWhichClustersItCounted(unittest.TestCase):
    """The counts are fleet-wide; the header names one cluster.

    `start-services.sh` starts the watcher with `--profiles-dir`, so every
    Cluster Agent profile in the pod fans into one ledger, and the reader
    deliberately does not scope its query by cluster — filtering to the host
    would throw most of the fleet's events away. What that leaves is a header
    reading "— `platform-agent-host`" over totals that are nothing of the sort,
    and an on-call who reads three OOMKills as three on the cluster named.
    """

    report = staticmethod(recap)

    def test_a_foreign_cluster_is_named_above_the_counts(self):
        _, report = self.report(
            [listed(cluster="test-cluster"), listed(cluster="cluster-b")]
        )

        header = report.splitlines()[0]
        self.assertIn("`test-cluster` +1 cluster", header)
        self.assertIn("every count below covers `cluster-b`", report)

    def test_a_single_cluster_recap_is_unchanged(self):
        """The control. The ordinary install watches one cluster and says so once."""
        _, report = self.report([listed(cluster="test-cluster")])

        self.assertEqual(
            report.splitlines()[0].split("— ")[1],
            "`test-cluster` (2026-08-14)",
        )
        self.assertNotIn("every count below covers", report)

    def test_rows_with_no_cluster_belong_to_the_host(self):
        """A ledger row written before the column had a value is not a fan-in.

        `_workload_label` already reads an empty cluster as this report's own,
        so counting it as a second cluster would put a scope line on every
        single-cluster recap that ever saw one.
        """
        _, report = self.report([listed(cluster=""), listed(workload="other")])

        self.assertNotIn("every count below covers", report)
        self.assertNotIn("+1 cluster", report.splitlines()[0])

    def test_the_scope_line_counts_the_clusters_it_does_not_name(self):
        """A fan-in install can watch more clusters than a chat card can carry."""
        _, report = self.report(
            [listed(cluster=f"cluster-{i}", workload=f"w{i}") for i in range(8)]
        )

        header = report.splitlines()[0]
        self.assertIn("`test-cluster` +8 clusters", header)
        # Five named, three counted — and nothing dropped silently.
        self.assertIn("and 3 others", report)
        self.assertIn("`cluster-4`", report)
        self.assertNotIn("`cluster-5`", report)

    def test_an_excluded_namespace_is_still_a_cluster_the_recap_read(self):
        """The scope line reports where it looked, not where it found noise.

        Keyed off the counted rows instead, a fan-in whose only foreign traffic
        was `kube-system` churn would report fleet-wide totals under one
        cluster's name again.
        """
        _, report = self.report(
            [listed(), listed(cluster="cluster-b", namespace="kube-system")]
        )

        self.assertIn("every count below covers `cluster-b`", report)


class TestTheListingHoldsOnlyRowsHeldBackFromChat(unittest.TestCase):
    """The heading, the headline and the closing total describe one set of rows.

    Selecting the listing on severity alone let an Info row that *did* reach
    chat into it, while `suppressed_info` — the 📉 total — counted only the
    rows that did not. One set of rows was then announced as "not repeated
    here", repeated here under a heading saying they never arrived, and
    totalled as zero. Only a session server predating the Info gate writes such
    a row, which is what made it easy to miss.
    """

    report = staticmethod(recap)

    def test_an_informational_row_that_reached_chat_is_not_listed(self):
        summary, report = self.report([event(severity="Info", notified=True) for _ in range(3)])

        self.assertEqual(summary["entries"], [])
        self.assertEqual(summary["suppressed_info"], 0)
        self.assertEqual(summary["alerts_posted"], 3)
        self.assertEqual(listing_of(report), [])
        self.assertIn("*0 informational events* held back", report)

    def test_the_listing_and_the_closing_total_report_the_same_rows(self):
        """The mixed group: one delivered and one withheld under one key.

        `notified` is part of the group key, so the two do not merge. Without
        that the pair is one group and the listing prints `2 events` under a
        heading that says none of them arrived, while the total says 1.
        """
        summary, report = self.report(
            [event(severity="Info", notified=True), event(severity="Info", notified=False)]
        )

        self.assertEqual(len(summary["entries"]), 1)
        self.assertEqual(summary["entries"][0]["count"], summary["suppressed_info"])
        self.assertEqual([e["count"] for e in listing_of(report)], [1])
        self.assertIn("*1 informational event* held back", report)

    def test_the_total_is_in_the_same_unit_the_listing_prints(self):
        """Occurrences, not rows.

        The invariant above holds trivially while every row carries
        `occurrences = 1`, which is all production writes: the watcher's
        payload count comes from `Observe`'s new-incident branch and a
        duplicate never reaches the dispatch. Counted per row, a ledger whose
        rows stood for several sightings each would print `7 events` and
        `3 events` in the listing and total them as 2 — one card, two units.
        """
        summary, report = self.report([
            listed(workload="api", occurrences=7),
            listed(workload="web", occurrences=3),
        ])

        self.assertEqual([e["count"] for e in listing_of(report)], [7, 3])
        self.assertEqual(summary["suppressed_info"], 10)
        self.assertEqual(summary["suppressed_info"], sum(e["count"] for e in summary["entries"]))
        self.assertIn("*10 informational events* held back", report)

    def test_the_ordinary_day_is_unchanged(self):
        """The control. Every row this version writes is notified=0."""
        summary, report = self.report([event(severity="Info", notified=False) for _ in range(3)])

        self.assertEqual(len(summary["entries"]), 1)
        self.assertEqual(summary["entries"][0]["count"], 3)
        self.assertEqual([e["count"] for e in listing_of(report)], [3])
        self.assertIn("*3 informational events* held back", report)


class TestTheNamespaceFilterReadsItsValue(unittest.TestCase):
    """Unset, empty and padded are three different answers, not one.

    `excluded_namespaces()` is a `getenv`, a `split(",")` and a `strip()`, so no
    value can raise and no typo can cost the fleet its recap. The hazard these
    pin is the quieter one: absent takes the three system defaults, while
    set-but-empty excludes nothing, so clearing the variable widens the recap
    instead of restoring the default.
    """

    def test_the_defaults_are_the_three_system_namespaces(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                eod_report_generator.excluded_namespaces(),
                frozenset({"kube-system", "kube-public", "kube-node-lease"}),
            )

    def test_an_empty_exclusion_list_excludes_nothing(self):
        """`""` means "exclude nothing", which is not the same as saying nothing."""
        with exclude(""):
            self.assertEqual(eod_report_generator.excluded_namespaces(), frozenset())

    def test_whitespace_around_a_namespace_is_ignored(self):
        with mock.patch.dict(os.environ, {"EOD_EXCLUDE_NAMESPACES": " prod , , staging "}):
            self.assertEqual(
                eod_report_generator.excluded_namespaces(), frozenset({"prod", "staging"})
            )


class TestAlertExcludedEventsAreCountedApart(unittest.TestCase):
    """Rows an alert-exclude rule held back in the watcher (`excluded = 1`).

    Told as one count, like the withheld alerts, and kept out of every other
    figure: the rules silenced them on purpose, so they are not forwarded
    events, not withheld alerts, and no reason to withhold the all-clear.
    """

    def _excluded(self, **overrides):
        row = dict(notified=False, severity="Warning", reason="BackOff", alert_excluded=True)
        row.update(overrides)
        return event(**row)

    def test_they_get_their_own_line_and_no_other_figure(self):
        events = [
            event(workload="api", reason="OOMKilled", notified=True),
            self._excluded(workload="payments-api", object_uid="u1", occurrences=4),
            self._excluded(workload="payments-api", object_uid="u2", occurrences=2),
            self._excluded(workload="inventory", object_uid="u3", occurrences=1),
        ]
        summary, report = recap(events)

        self.assertEqual(summary["alert_excluded_events"], 7)
        self.assertEqual(summary["alert_excluded_workloads"], 2)
        self.assertIn("🔇 7 events from 2 workloads were silenced by alert-exclude rules:", report)
        self.assertIn("    • `prod-api/payments-api` (6 events)", report)
        self.assertIn("    • `prod-api/inventory` (1 event)", report)
        self.assertEqual(summary["total_occurrences"], 1)
        self.assertEqual(summary["alerts_posted"], 1)
        self.assertEqual(summary["cap_dropped"], 0)
        self.assertEqual(listed_labels(report), [])
        self.assertEqual(report.count("payments-api"), 1, "named once, on the alert-exclude line only")

    def test_a_day_with_only_excluded_events_is_still_all_clear(self):
        summary, report = recap([self._excluded(object_uid="u1", occurrences=3)])

        self.assertTrue(report.startswith("🟢"), report.splitlines()[0])
        self.assertIn("🔇 3 events from 1 workload were silenced by alert-exclude rules:", report)

    def test_one_event_reads_in_the_singular(self):
        _, report = recap([self._excluded(object_uid="u1")])

        self.assertIn("🔇 1 event from 1 workload was silenced by alert-exclude rules:", report)

    def test_the_noisiest_workloads_are_named_and_the_rest_counted(self):
        events = [
            self._excluded(namespace="ns", workload=f"w{i}", object_uid=f"u{i}", occurrences=i)
            for i in range(1, 8)
        ]
        summary, report = recap(events)
        lines = report.splitlines()
        start = lines.index("🔇 28 events from 7 workloads were silenced by alert-exclude rules:")
        listed = lines[start + 1:start + 7]

        self.assertEqual(listed, [
            "    • `ns/w7` (7 events)",
            "    • `ns/w6` (6 events)",
            "    • `ns/w5` (5 events)",
            "    • `ns/w4` (4 events)",
            "    • `ns/w3` (3 events)",
            "    • and 2 more workloads",
        ])
        self.assertNotIn("ns/w2", report)

    def test_a_workload_on_another_cluster_is_named_with_its_cluster(self):
        _, report = recap([self._excluded(cluster="seeded-a", namespace="ns", workload="api", object_uid="u1")],
                          cluster_name="host")

        self.assertIn("    • `seeded-a:ns/api` (1 event)", report)

    def test_an_excluded_namespace_is_out_of_the_line(self):
        with exclude("kube-system"):
            summary, report = recap([self._excluded(namespace="kube-system", workload="kube-dns", object_uid="u1",
                                                    occurrences=4)])

        self.assertNotIn(eod_report_generator.ALERT_EXCLUDED_EMOJI, report)
        self.assertNotIn("kube-dns", report)
        # Counted as removed by the filter, so the scope line still says the
        # namespace is outside the recap.
        self.assertEqual(summary["excluded_occurrences"], 4)
        self.assertIn("EOD_EXCLUDE_NAMESPACES", report)

    def test_an_excluded_namespace_keeps_its_cluster_in_the_scope(self):
        with exclude("kube-system"):
            summary, _ = recap([event(cluster="host"),
                                self._excluded(cluster="seeded-a", namespace="kube-system", object_uid="u1")])

        self.assertIn("seeded-a", summary["clusters"])

    def test_a_row_with_no_name_is_listed_by_its_uid_or_as_unknown(self):
        _, report = recap([
            self._excluded(namespace="ns", workload="", object_uid="uid-9", occurrences=2),
            self._excluded(namespace="ns", workload="", object_uid="", occurrences=1),
        ])

        self.assertIn("    • `ns/uid-9` (2 events)", report)
        self.assertIn(f"    • `ns/{eod_report_generator.UNKNOWN_WORKLOAD}` (1 event)", report)

    def test_a_cluster_with_only_excluded_rows_is_named_in_the_scope(self):
        summary, _ = recap([event(cluster="host"), self._excluded(cluster="seeded-a", object_uid="u1")])

        self.assertIn("seeded-a", summary["clusters"])

    def test_no_excluded_rows_print_no_line(self):
        _, report = recap([event()])

        self.assertNotIn(eod_report_generator.ALERT_EXCLUDED_EMOJI, report)


class TestTheLoaderReadsTheExcludedMarker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _db(self, with_column):
        path = os.path.join(self.tmp.name, "session_kv.db")
        conn = sqlite3.connect(path)
        with conn:
            conn.execute(
                "CREATE TABLE intercepted_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "cluster TEXT NOT NULL DEFAULT '', namespace TEXT NOT NULL DEFAULT '', "
                "workload TEXT NOT NULL DEFAULT '', object_uid TEXT NOT NULL DEFAULT '', "
                "object_kind TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', "
                "message TEXT NOT NULL DEFAULT '', severity TEXT NOT NULL DEFAULT '', "
                "occurrences INTEGER NOT NULL DEFAULT 1, notified INTEGER NOT NULL DEFAULT 0, "
                "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
                + (", excluded INTEGER NOT NULL DEFAULT 0" if with_column else "")
                + ")"
            )
            conn.execute(
                "INSERT INTO intercepted_events (namespace, workload, object_uid, reason, severity, notified) "
                "VALUES ('prod', 'api', 'u1', 'OOMKilled', 'Critical', 1)"
            )
            if with_column:
                conn.execute(
                    "INSERT INTO intercepted_events "
                    "(namespace, workload, object_uid, reason, severity, occurrences, notified, excluded) "
                    "VALUES ('payments', 'payments-api', 'u2', 'BackOff', 'Warning', 5, 0, 1)"
                )
        conn.close()
        return path

    def test_the_marker_is_read(self):
        rows = load_intercepted_events(self._db(with_column=True), window_hours=24)

        self.assertEqual(sorted((r["workload"], r["alert_excluded"]) for r in rows),
                         [("api", False), ("payments-api", True)])

    def test_a_ledger_without_the_column_reads_no_row_as_excluded(self):
        rows = load_intercepted_events(self._db(with_column=False), window_hours=24)

        self.assertEqual([r["alert_excluded"] for r in rows], [False])

    def test_the_column_name_matches_the_writer(self):
        source = (Path(__file__).resolve().parent / "session_kv_server.py").read_text()
        self.assertIn('("excluded", "excluded INTEGER NOT NULL DEFAULT 0")', source)


# The read session_kv_server.list_events makes, without the INDEXED BY its
# ledger's index allows: TestScriptMode's stand-in broker serves the same rows
# from the same database, and test_the_stand_in_reads_as_the_server_reads pins
# the copy to the server's statement.
SERVER_EVENTS_WHERE = "WHERE created_at >= ? AND id > ? AND reason NOT IN (?, ?) ORDER BY id ASC LIMIT ?"
SERVER_TOLERATED = (("delivery_error", ""), ("duplicate_of", None), ("excluded", 0))
TASK_CREDENTIAL_HEADER = "X-Kube-Agents-Task-Credential"


def credential_claims(credential):
    """The `nats` claims of an unsigned task credential, as the broker reads them once verified."""
    payload = credential.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["nats"]


class LedgerBroker:
    """The broker's events read as the script sees it, served from a ledger database.

    It answers the route as Session KV's GET /v1/events would through the
    listener: the window from `since`, oldest first, from `since_id`, at most
    `limit` rows, with `truncated` and `next_since_id`. `answers` replaces the
    page with (status, body) pairs, one per request, for the failure cases.

    It also takes the report store's two writes a script run makes, a ring
    entry (PUT .../runs/<stamp>) and `latest` (PUT .../latest), as the broker
    and the listener do for a built-in schedule's task: only on the stream its
    credential's trigger names (else 403, credential_proxy.report_write_permitted),
    a body over the listener's cap is 413 (audit_report_store.REPORT_MAX_BYTES),
    `latest` must be a byte copy of a ring entry, and each write is stamped
    with its writer, `builtin-schedule:<stream>:<task>`
    (credential_proxy.report_writer_for). `store_answers` replaces a write's
    answer with (status, body) pairs, one per write.
    """

    def __init__(self, db_path, answers=None, store_answers=None):
        self.db_path = db_path
        self.answers = list(answers or [])
        self.store_answers = list(store_answers or [])
        self.seen = []
        # (path, body, writer), in the order written.
        self.writes = []
        broker = self

        class Handler(BaseHTTPRequestHandler):
            def do_PUT(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                credential = self.headers.get(TASK_CREDENTIAL_HEADER)
                broker.seen.append((self.path, credential, self.headers.get("Authorization")))
                if broker.store_answers:
                    return self.answer(*broker.store_answers.pop(0))
                parts = self.path.split("/")
                if parts[:3] != ["", "v1", "audit-reports"] or len(parts) not in (6, 7):
                    return self.answer(404, {"error": "not found"})
                if not credential:
                    return self.answer(403, {"rule": "report.no-task"})
                nats = credential_claims(credential)
                trigger = nats.get("trigger") or {}
                if trigger.get("origin") != "builtin" or trigger.get("name") != f"schedule/{parts[3]}":
                    return self.answer(403, {"rule": "report.trigger-stream"})
                if len(body) > audit_report_store.REPORT_MAX_BYTES:
                    return self.answer(413, {"error": "the body is over the cap"})
                if parts[5:] == ["latest"] and body not in [b for _, b, _ in broker.writes]:
                    return self.answer(409, {"error": "latest is not a copy of a ring entry"})
                broker.writes.append((self.path, body, f"builtin-schedule:{parts[3]}:{nats['task']}"))
                self.send_response(204)
                self.end_headers()

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                broker.seen.append((self.path, self.headers.get(TASK_CREDENTIAL_HEADER), self.headers.get("Authorization")))
                if broker.answers:
                    return self.answer(*broker.answers.pop(0))
                route, _, query = self.path.partition("?")
                if route != "/v1/helpers/eod-event-watcher-daily-report/events":
                    return self.answer(404, {"error": "not found"})
                params = dict(urllib.parse.parse_qsl(query, strict_parsing=True))
                since_id, limit = int(params.get("since_id", 0)), int(params.get("limit", 500))
                conn = sqlite3.connect(broker.db_path)
                conn.row_factory = sqlite3.Row
                try:
                    cursor = conn.execute(
                        "SELECT * FROM intercepted_events " + SERVER_EVENTS_WHERE,
                        (params["since"], since_id, eod_report_generator.DRIFT_LEDGER_REASON,
                         eod_report_generator.STALL_LEDGER_REASON, limit + 1),
                    )
                    present = {c[0] for c in cursor.description}
                    rows = cursor.fetchall()
                finally:
                    conn.close()
                events = [
                    {
                        **{k: row[k] for k in row.keys() if k not in dict(SERVER_TOLERATED)},
                        **{k: (row[k] if k in present else absent) for k, absent in SERVER_TOLERATED},
                    }
                    for row in rows[:limit]
                ]
                self.answer(200, {
                    "events": events,
                    "truncated": len(rows) > limit,
                    "next_since_id": max([since_id] + [e["id"] for e in events]),
                })

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def reset(self, store_answers=None):
        """Forget what was seen and written, for another run on the same listener."""
        self.seen.clear()
        self.writes.clear()
        self.store_answers = list(store_answers or [])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class StallingBroker:
    """A broker on 127.0.0.1 that answers its first requests with ``pages``
    (one JSON body each, in order) and then accepts each request and never
    answers. A held connection is closed at close() or after HOLD_SECONDS, so
    a read with no bound ends in a closed connection, which the tests tell
    apart from a timeout by its message, instead of hanging the suite."""

    HOLD_SECONDS = 10

    def __init__(self, pages=()):
        self.pages = list(pages)
        self.released = threading.Event()
        # Set once a request the broker will never answer has been read and
        # its path recorded, so a test can wait for that instead of for time.
        self.stalled = threading.Event()
        self.paths = []
        broker = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline().decode("latin-1")
                while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                broker.paths.append(line.split(" ")[1] if line.count(" ") >= 2 else "")
                if not broker.pages:
                    broker.stalled.set()
                    broker.released.wait(broker.HOLD_SECONDS)
                    return
                body = json.dumps(broker.pages.pop(0)).encode()
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                    b"Connection: close\r\n\r\n" % len(body) + body
                )

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.released.set()
        self.server.shutdown()
        self.server.server_close()


# A stalled read's bound in the tests: far below StallingBroker.HOLD_SECONDS,
# so a read that times out is told apart from one the broker's close ended.
STALL_TIMEOUT = 0.3


def report_credential():
    """A report credential of the recap script's built-in run, as the worker hands it over (unsigned)."""
    def segment(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    script = "eod-event-watcher-daily-report"
    nats = {"type": "task", "task": "task-1", "tier": "unattended", "trigger": {
        "name": f"schedule/{script}", "origin": "builtin", "stream": script, "script": script}}
    return f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"


class TestScriptMode(unittest.TestCase):
    """Script mode reads the window through the broker, and the same rows give the same report."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "session_kv.db")
        conn = sqlite3.connect(self.db)
        with conn:
            conn.execute(
                """
                CREATE TABLE intercepted_events (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    cluster        TEXT NOT NULL DEFAULT '',
                    namespace      TEXT NOT NULL DEFAULT '',
                    workload       TEXT NOT NULL DEFAULT '',
                    object_uid     TEXT NOT NULL DEFAULT '',
                    object_kind    TEXT NOT NULL DEFAULT '',
                    reason         TEXT NOT NULL DEFAULT '',
                    message        TEXT NOT NULL DEFAULT '',
                    severity       TEXT NOT NULL DEFAULT '',
                    occurrences    INTEGER NOT NULL DEFAULT 1,
                    notified       INTEGER NOT NULL DEFAULT 0,
                    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    delivery_error TEXT NOT NULL DEFAULT '',
                    duplicate_of   INTEGER,
                    excluded       INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # The index session_kv_server.init_db makes, which both reads walk:
            # the database read backwards, so a tie on created_at is the
            # higher id first.
            conn.execute("CREATE INDEX idx_intercepted_events_created_at ON intercepted_events (created_at)")
            rows = [
                # cluster, ns, workload, uid, reason, message, severity, occurrences, notified, age, delivery_error, duplicate_of, excluded
                ("", "prod", "api", "u1", "BackOff", "first message", "Info", 1, 0, "-2 hours", "", None, 0),
                ("", "prod", "api", "u2", "BackOff", "second message", "Info", 1, 0, "-2 hours", "", None, 0),
                ("", "prod", "api", "u3", "BackOff", "third message", "Info", 1, 0, "-3 hours", "", None, 0),
                ("other", "prod", "web", "u4", "Pulled", "image pulled", "Info", 1, 0, "-4 hours", "", None, 0),
                ("", "prod", "db", "u5", "OOMKilled", "oom", "Critical", 1, 1, "-5 hours", "", None, 0),
                ("", "prod", "db", "u6", "OOMKilled", "oom", "Critical", 1, 0, "-5 hours", "", None, 0),
                ("", "prod", "db", "u7", "OOMKilled", "oom", "Critical", 1, 0, "-6 hours", "chat refused", None, 0),
                ("", "prod", "db", "u8", "OOMKilled", "oom", "Critical", 1, 0, "-6 hours", "", 5, 0),
                ("", "prod", "cache", "u9", "BackOff", "headless", "Warning", 1, 2, "-7 hours", "", None, 0),
                ("", "kube-system", "dns", "u10", "BackOff", "kube noise", "Info", 1, 0, "-7 hours", "", None, 0),
                ("", "payments", "pay", "u11", "BackOff", "muted", "Warning", 4, 0, "-8 hours", "", None, 1),
                ("", "prod", "gone", "u12", "BackOff", "out of window", "Info", 1, 0, "-30 hours", "", None, 0),
                ("", "prod", "drifted", "u13", eod_report_generator.DRIFT_LEDGER_REASON, "drift", "Warning", 1, 1, "-2 hours", "", None, 0),
                ("", "prod", "stalled", "u14", eod_report_generator.STALL_LEDGER_REASON, "stall", "Warning", 1, 1, "-2 hours", "", None, 0),
            ] + [
                ("", "batch", f"job-{i}", f"j{i}", "Completed", f"done {i}", "Info", 1, 0, f"-{9 + i % 3} hours", "", None, 0)
                for i in range(14)
            ]
            for r in rows:
                conn.execute(
                    "INSERT INTO intercepted_events (cluster, namespace, workload, object_uid, object_kind, reason, "
                    "message, severity, occurrences, notified, created_at, delivery_error, duplicate_of, excluded) "
                    "VALUES (?, ?, ?, ?, 'Pod', ?, ?, ?, ?, ?, datetime('now', ?), ?, ?, ?)",
                    r,
                )
            # Two rows of one second, inserted out of id order relative to an older one.
            conn.execute(
                "UPDATE intercepted_events SET created_at = (SELECT created_at FROM intercepted_events WHERE id = 1) "
                "WHERE id IN (2, 3)"
            )
        conn.close()
        Path(self.tmp.name, "task-token").write_text(report_credential())
        Path(self.tmp.name, "broker-token").write_text("broker-token\n")
        self.env = {
            "CREDENTIAL_PROXY_TASK_TOKEN_FILE": str(Path(self.tmp.name, "task-token")),
            "CREDENTIAL_PROXY_TOKEN_FILE": str(Path(self.tmp.name, "broker-token")),
        }
        # The install's report-store key, as the broker reads it: no repository
        # registered is no_forge (gitops_workspace.report_publish_repository).
        self.publish_repo = None
        patcher = mock.patch.object(gitops_workspace, "report_publish_repository", lambda: self.publish_repo)
        patcher.start()
        self.addCleanup(patcher.stop)

    def broker(self, answers=None, store_answers=None):
        broker = LedgerBroker(self.db, answers, store_answers)
        self.addCleanup(broker.close)
        return broker

    def run_once(self, broker, dry_run="", **env):
        """One script run against `broker`: (exit status, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, "CREDENTIAL_PROXY_URL": broker.url, "KA_PARAM_DRY_RUN": dry_run, **env}):
            code = eod_report_generator.run_script(out, err)
        return code, out.getvalue(), err.getvalue()

    def stored(self, broker):
        """The run's two writes, checked to be the ring entry then `latest`, the
        same bytes, on one stream and key: (stream, key, ring name, writer, body)."""
        self.assertEqual(2, len(broker.writes), broker.writes)
        (ring_path, ring_body, writer), (latest_path, latest_body, latest_writer) = broker.writes
        _, _, _, stream, key, runs, name = ring_path.split("/")
        self.assertEqual("runs", runs)
        self.assertEqual(f"/v1/audit-reports/{stream}/{key}/latest", latest_path)
        self.assertEqual(ring_body, latest_body)
        self.assertEqual(writer, latest_writer)
        return stream, key, name, writer, json.loads(ring_body)

    def through_broker(self, broker, **kwargs):
        problems = []
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(io.StringIO()):
            events = eod_report_generator.load_events_through_broker(broker.url, problems=problems, **kwargs)
        return events, problems

    def test_the_same_rows_give_the_same_report(self):
        broker = self.broker()
        for page in (500, 4, 1):
            with self.subTest(page=page), mock.patch.object(eod_report_generator, "EVENTS_PAGE_LIMIT", page):
                broker.seen.clear()
                direct_problems, broker_events = [], None
                direct = load_intercepted_events(self.db, window_hours=24, problems=direct_problems)
                broker_events, problems = self.through_broker(broker, window_hours=24)
                self.assertEqual(([], []), (direct_problems, problems))
                self.assertEqual(direct, broker_events)
                self.assertEqual(
                    recap(direct, window_hours=24)[1],
                    recap(broker_events, window_hours=24)[1],
                )
                # The window's 25 rows in pages of `page`: an answer is
                # truncated only while a row is left after it.
                self.assertEqual(25, len(direct))
                self.assertEqual(-(-25 // page), len(broker.seen))
        self.assertNotIn("gone", [e["workload"] for e in broker_events])
        self.assertNotIn("drifted", [e["workload"] for e in broker_events])
        # Three rows of one second in one group: the newest id's message, as the database read gives it.
        self.assertIn("*Issue:* third message", recap(broker_events)[1])

    def test_the_reads_carry_the_credential_and_the_three_parameters_alone(self):
        broker = self.broker()
        now = datetime.datetime(2026, 12, 21, 21, 0, 0, tzinfo=datetime.timezone.utc)
        with mock.patch.object(eod_report_generator, "EVENTS_PAGE_LIMIT", 10):
            self.through_broker(broker, now=now)
        self.assertEqual(3, len(broker.seen))
        for i, (path, credential, authorization) in enumerate(broker.seen):
            route, _, query = path.partition("?")
            self.assertEqual("/v1/helpers/eod-event-watcher-daily-report/events", route)
            pairs = urllib.parse.parse_qsl(query, strict_parsing=True)
            self.assertEqual(["since", "since_id", "limit"], [name for name, _ in pairs])
            # Monday: the window reaches back over the weekend.
            self.assertEqual("2026-12-18 21:00:00", dict(pairs)["since"])
            self.assertEqual("10", dict(pairs)["limit"])
            self.assertEqual(report_credential(), credential)
            self.assertEqual("Bearer broker-token", authorization)
        self.assertEqual("0", dict(urllib.parse.parse_qsl(broker.seen[0][0].partition("?")[2]))["since_id"])

    def test_a_refused_read_is_the_read_failure_card(self):
        for answer, want in (
            ((503, {"detail": "the events ledger cannot be read"}), "HTTP 503: the events ledger cannot be read"),
            ((403, {"rule": "caller.eod-report-route", "message": "This read is the weekday recap helper script's"}), "HTTP 403"),
            ((502, {"error": "the findings listener failed\n`oops`"}), "HTTP 502: the findings listener failed oops"),
            ((200, {"events": "no"}), "not a page of the events ledger"),
            ((200, {"events": [{"id": "1"}], "truncated": False, "next_since_id": 1}), "not a page of the events ledger"),
            ((200, {"events": [], "truncated": True, "next_since_id": 0}), "cursor did not advance"),
        ):
            with self.subTest(answer=answer):
                events, problems = self.through_broker(self.broker([answer]))
                self.assertEqual([], events)
                self.assertEqual(1, len(problems))
                self.assertIn(want, problems[0])
                self.assertTrue(problems[0].startswith("`/v1/helpers/eod-event-watcher-daily-report/events` — "))
                _, report = recap(events, problems=problems)
                self.assertTrue(report.startswith("🔴"))
                self.assertIn("could not read the event ledger", report)

    def test_a_partly_read_window_is_no_window(self):
        page = {"events": [{"id": 1, "created_at": "2026-12-18 22:00:00", "reason": "BackOff", "severity": "Info"}],
                "truncated": True, "next_since_id": 1}
        events, problems = self.through_broker(self.broker([(200, page), (503, {"detail": "busy"})]))
        self.assertEqual([], events)
        self.assertIn("HTTP 503: busy", problems[0])

    def test_a_cursor_that_does_not_advance_is_no_window(self):
        row = {"id": 5, "created_at": "2026-12-18 22:00:00", "reason": "BackOff", "severity": "Info"}
        page = {"events": [row], "truncated": True, "next_since_id": 5}
        events, problems = self.through_broker(self.broker([(200, page), (200, page)]))
        self.assertEqual([], events)
        self.assertIn("the broker's cursor did not advance", problems[0])

    def test_a_window_past_the_page_cap_is_no_window(self):
        def page(n):
            return (200, {"events": [{"id": n, "created_at": "2026-12-18 22:00:00", "reason": "BackOff", "severity": "Info"}],
                          "truncated": True, "next_since_id": n})
        with mock.patch.object(eod_report_generator, "EVENTS_MAX_PAGES", 2):
            events, problems = self.through_broker(self.broker([page(1), page(2), page(3)]))
        self.assertEqual([], events)
        self.assertIn("more than 2 pages", problems[0])

    def test_a_connection_cut_mid_answer_is_the_read_failure_card(self):
        # http.client raises these out of the response, outside urllib's
        # URLError wrapping and not as an OSError.
        import http.client
        import urllib.error

        class Cut:
            def __init__(self, exc):
                self.exc = exc

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *args):
                raise self.exc

        def refused(body_exc):
            err = urllib.error.HTTPError("http://broker/x", 503, "busy", {}, None)
            err.read = lambda *a: (_ for _ in ()).throw(body_exc)
            err.close = lambda: None
            return err

        cases = (
            ("a body cut short", lambda req, **kw: Cut(http.client.IncompleteRead(b"{", 10))),
            ("a malformed status line", lambda req, **kw: (_ for _ in ()).throw(http.client.BadStatusLine("x"))),
            ("a refusal whose body is cut short", lambda req, **kw: (_ for _ in ()).throw(refused(http.client.IncompleteRead(b"{", 10)))),
        )
        import credential_proxy_client
        for name, opener in cases:
            with self.subTest(name), mock.patch.object(credential_proxy_client, "open_broker_request", opener):
                events, problems = self.through_broker(self.broker())
                self.assertEqual([], events)
                self.assertEqual(1, len(problems))

    def stalling_broker(self, pages=()):
        broker = StallingBroker(pages)
        self.addCleanup(broker.close)
        return broker

    def test_a_broker_that_stops_answering_fails_the_read_on_time(self):
        broker = self.stalling_broker()
        with mock.patch.object(eod_report_generator, "EVENTS_READ_TIMEOUT_SECONDS", STALL_TIMEOUT):
            events, problems = self.through_broker(broker, window_hours=24)
        self.assertEqual([], events)
        self.assertEqual(1, len(problems))
        self.assertIn("/v1/helpers/eod-event-watcher-daily-report/events", problems[0])
        self.assertIn(f"the broker did not answer within {STALL_TIMEOUT:g}s", problems[0])

    def test_a_stall_on_a_later_page_fails_the_whole_window(self):
        import credential_proxy_client

        # Page 1 has to answer, so it keeps the module's bound; only page 2,
        # the read meant to stall, gets STALL_TIMEOUT.
        real, calls = credential_proxy_client.open_broker_request, []

        def stall_bound_on_the_second_read(request, **kwargs):
            calls.append(kwargs.get("read_timeout"))
            if len(calls) > 1:
                kwargs["read_timeout"] = STALL_TIMEOUT
            return real(request, **kwargs)

        first = {"events": [{"id": 1, "created_at": "2026-12-23 10:00:00"}], "truncated": True, "next_since_id": 1}
        broker = self.stalling_broker([first])
        with mock.patch.object(credential_proxy_client, "open_broker_request", stall_bound_on_the_second_read):
            events, problems = self.through_broker(broker, window_hours=24)
        self.assertEqual([eod_report_generator.EVENTS_READ_TIMEOUT_SECONDS] * 2, calls)
        # The client's bound runs whether or not the handler has reached page
        # 2 yet; wait for the broker to have read it before counting paths.
        self.assertTrue(broker.stalled.wait(30), "the broker never read page 2's request")
        self.assertEqual(2, len(broker.paths))
        self.assertEqual([], events)
        self.assertIn("did not answer", problems[0])

    def test_a_stall_while_sending_is_a_timeout_too(self):
        # urllib wraps only the send, as a URLError whose reason is the
        # TimeoutError; a stall while the answer is read raises it bare (the
        # real-socket tests above).
        import urllib.error

        import credential_proxy_client

        def stalled_send(request, **kwargs):
            raise urllib.error.URLError(TimeoutError("timed out"))

        with mock.patch.object(credential_proxy_client, "open_broker_request", stalled_send):
            events, problems = self.through_broker(self.broker(), window_hours=24)
        self.assertEqual([], events)
        self.assertIn("did not answer within", problems[0])

    def test_each_page_read_carries_the_recap_read_bound(self):
        import credential_proxy_client

        real, bounds = credential_proxy_client.open_broker_request, []

        def recording(request, **kwargs):
            bounds.append(kwargs.get("read_timeout"))
            return real(request, **kwargs)

        broker = self.broker()
        with mock.patch.object(eod_report_generator, "EVENTS_PAGE_LIMIT", 4), \
                mock.patch.object(credential_proxy_client, "open_broker_request", recording):
            events, problems = self.through_broker(broker, window_hours=24)
        self.assertEqual([], problems)
        self.assertTrue(events)
        self.assertGreater(len(bounds), 1)
        self.assertEqual({eod_report_generator.EVENTS_READ_TIMEOUT_SECONDS}, set(bounds))

    def test_a_stalled_broker_gives_the_read_failure_card(self):
        broker = self.stalling_broker()
        env = {**self.env, "CREDENTIAL_PROXY_URL": broker.url, "KA_PARAM_DRY_RUN": "true"}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(eod_report_generator, "EVENTS_READ_TIMEOUT_SECONDS", STALL_TIMEOUT):
            self.assertEqual(0, eod_report_generator.run_script(out, err), err.getvalue())
        self.assertIn("could not read the event ledger", out.getvalue())
        self.assertIn("did not answer", out.getvalue())
        self.assertNotIn("🟢", out.getvalue())

    def test_no_broker_is_the_read_failure_card(self):
        # A refused connection, raised by the opener rather than by connecting
        # to a port this test freed: another listener could take a freed port
        # first (.agents/rules/test_flakes.md).
        broker = self.broker()
        url = broker.url

        def refused(request, *, read_timeout=None):
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

        import credential_proxy_client

        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(credential_proxy_client, "open_broker_request", refused):
            problems = []
            self.assertEqual([], eod_report_generator.load_events_through_broker(url, window_hours=24, problems=problems))
        self.assertIn("the broker could not be read", problems[0])

    def test_the_run_prints_the_report_and_publishes_it_on_its_own_stream(self):
        stream = "eod-event-watcher-daily-report"
        broker = self.broker()
        for dry_run in ("", "false", "0", "no"):
            for repo, key in ((None, "no_forge%2Flocal"), ("acme/gitops", "acme%2Fgitops")):
                with self.subTest(dry_run=dry_run, repo=repo):
                    self.publish_repo = repo
                    broker.reset()
                    code, out, err = self.run_once(broker, dry_run)
                    self.assertEqual((0, ""), (code, err))
                    self.assertIn("k8s-event-watcher Daily Activity Recap", out)
                    self.assertIn("third message", out)
                    got_stream, got_key, name, writer, body = self.stored(broker)
                    self.assertEqual((stream, key), (got_stream, got_key))
                    self.assertEqual(f"builtin-schedule:{stream}:task-1", writer)
                    self.assertEqual(out.rstrip("\n").split("\n"), body["lines"])
                    self.assertEqual(
                        {"audit_id": stream, "repo": repo or "no_forge/local", "run_id": "task-1",
                         "outcome": "ok", "silent_ok": False},
                        {k: body[k] for k in ("audit_id", "repo", "run_id", "outcome", "silent_ok")},
                    )
                    self.assertNotIn("shadow", body)
                    self.assertNotIn("failure", body)
                    self.assertNotIn("lines_truncated", body)
                    # One clock reading names the ring entry and its finished_at
                    # (report_status._newer_ring_entry reads a later name as a
                    # run whose latest did not land).
                    finished = datetime.datetime.fromisoformat(body["finished_at"])
                    self.assertEqual(finished.strftime(report_status.RUN_STAMP_FORMAT), name)
                    # Every write carries the task credential the broker binds the stream to.
                    puts = [seen for seen in broker.seen if seen[0].startswith("/v1/audit-reports/")]
                    self.assertEqual(2, len(puts))
                    self.assertTrue(all(c == report_credential() and a == "Bearer broker-token" for _, c, a in puts))

    def test_a_canary_run_is_stored_as_a_shadow_run_and_prints_the_same_recap(self):
        broker = self.broker()
        _, live_out, _ = self.run_once(broker, "false")
        for dry_run in ("true", "1", "yes", " TRUE "):
            with self.subTest(dry_run=dry_run):
                broker.reset()
                code, out, err = self.run_once(broker, dry_run)
                self.assertEqual((0, "", live_out), (code, err, out))
                *_, body = self.stored(broker)
                self.assertIs(True, body["shadow"])
                self.assertEqual("ok", body["outcome"])
                self.assertEqual(out.rstrip("\n").split("\n"), body["lines"])

    def test_a_failed_read_is_stored_as_a_failed_run(self):
        broker = self.broker(answers=[(503, {"detail": "the events ledger cannot be read"})])
        code, out, err = self.run_once(broker, "true")
        self.assertEqual(0, code)
        self.assertTrue(out.startswith("🔴"), out)
        self.assertIn("could not read the event ledger", out)
        *_, body = self.stored(broker)
        self.assertEqual(report_status.FAILED_OUTCOME, body["outcome"])
        self.assertEqual("read", body["failure"]["stage"])
        self.assertIn("HTTP 503: the events ledger cannot be read", body["failure"]["detail"])
        self.assertEqual(out.rstrip("\n").split("\n"), body["lines"])
        self.assertIs(True, body["shadow"])
        # The projection status views read carries the failure.
        self.assertTrue(report_status.run_failed(body))

    def test_a_store_that_cannot_be_written_still_prints_the_same_recap(self):
        """Delivery parity: the recap's stdout is what a live row posts, so a
        store write that fails changes nothing printed and not the exit status;
        stderr says why, holding nothing of a row."""
        broker = self.broker()
        _, want, _ = self.run_once(broker)
        self.assertEqual(2, len(broker.writes))

        class NoStore:
            def open(self, request, timeout=None):
                raise OSError("connection refused")

        def unusable_key():
            raise RuntimeError("managed_repos holds a value this image cannot use")

        untriggered = Path(self.tmp.name, "untriggered-token")
        claims = credential_claims(report_credential())
        del claims["trigger"]

        def segment(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

        untriggered.write_text(f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': claims})}.c2ln")
        cases = (
            ("the ring entry refused", [(403, {"rule": "report.repository-key"})], {}, None, "HTTP 403"),
            ("latest refused", [(200, {}), (413, {"error": "too large"})], {}, None, "HTTP 413"),
            ("the store unavailable", [(503, {"error": "down"})], {}, None, "unavailable"),
            ("no answer at all", [], {}, (report_status, "_broker_opener", lambda: NoStore()), "connection refused"),
            ("the store key unreadable", [], {}, (gitops_workspace, "report_publish_repository", unusable_key), "managed_repos"),
            ("no built-in schedule trigger", [], {"CREDENTIAL_PROXY_TASK_TOKEN_FILE": str(untriggered)}, None, "built-in schedule"),
        )
        for name, store_answers, env, patch, reason in cases:
            with self.subTest(name):
                broker.reset(store_answers)
                with mock.patch.object(*patch) if patch else contextlib.nullcontext():
                    code, out, err = self.run_once(broker, **env)
                self.assertEqual((0, want), (code, out))
                self.assertIn("eod_report_generator: the run's ring entry and latest were not written", err)
                self.assertIn(reason, err)
                self.assertEqual(1, len(err.strip().splitlines()), err)
                for row_text in ("third message", "prod/api", "image pulled", "BackOff"):
                    self.assertNotIn(row_text, err)

    def test_the_recap_is_printed_before_the_store_is_written(self):
        """Printed first, so nothing the store does (a hang, a crash) can hold
        back or change what a live row posts."""
        broker = self.broker()
        out, err = io.StringIO(), io.StringIO()
        at_write = []
        real = report_status.BrokerReportStore.write_run

        def write_run(store, *args):
            at_write.append(out.getvalue())
            return real(store, *args)

        with mock.patch.object(report_status.BrokerReportStore, "write_run", write_run), \
                mock.patch.dict(os.environ, {**self.env, "CREDENTIAL_PROXY_URL": broker.url, "KA_PARAM_DRY_RUN": "true"}):
            self.assertEqual(0, eod_report_generator.run_script(out, err))
        self.assertEqual([out.getvalue()], at_write)
        self.assertIn("third message", at_write[0])

    def test_the_stored_lines_stop_where_the_worker_cuts_the_output(self):
        """The worker posts at most its stdout cap of a script's output, so the
        record keeps no more of the recap than that: the first bytes up to the
        cap, marked lines_truncated. What prints is unchanged."""
        broker = self.broker()
        _, whole, _ = self.run_once(broker)
        cap = 200
        self.assertGreater(len(whole.encode("utf-8")), cap)
        with mock.patch.object(eod_report_generator, "SCRIPT_STDOUT_CAP_BYTES", cap):
            broker.reset()
            code, out, err = self.run_once(broker)
        self.assertEqual((0, "", whole), (code, err, out))
        body = json.loads(broker.writes[0][1])
        self.assertIs(True, body["lines_truncated"])
        kept = "\n".join(body["lines"])
        self.assertLessEqual(len(kept.encode("utf-8")), cap)
        self.assertTrue(whole.startswith(kept), kept)
        self.assertGreater(len(kept), 0)

    def test_a_recap_whose_printed_line_passes_the_cap_is_marked_cut(self):
        """print adds a newline, so a recap of exactly the cap prints one byte
        past it and the worker marks the post truncated: the record says so too."""
        cap = eod_report_generator.SCRIPT_STDOUT_CAP_BYTES
        _, cut = eod_report_generator.posted_text("x" * cap)
        self.assertTrue(cut)
        text, cut = eod_report_generator.posted_text("x" * (cap - 1))
        self.assertEqual(("x" * (cap - 1), False), (text, cut))

    def test_the_stdout_cap_is_the_workers(self):
        go = (REPO_ROOT / "a2a" / "worker-adapter" / "script.go").read_text()
        self.assertIn("scriptStdoutCap = 64 << 10", go)
        self.assertEqual(64 << 10, eod_report_generator.SCRIPT_STDOUT_CAP_BYTES)

    def test_a_run_without_time_left_for_the_store_writes_no_record(self):
        """The worker drops a script's stdout once it runs past its entry's
        timeout, so a run that hasn't the time for two store requests left
        skips the record rather than risk the recap: one line on stderr, the
        recap printed the same."""
        broker = self.broker()
        _, want, _ = self.run_once(broker)
        with mock.patch.object(eod_report_generator, "SCRIPT_TIMEOUT_S", eod_report_generator.PUBLISH_RESERVE_S - 1):
            broker.reset()
            code, out, err = self.run_once(broker)
        self.assertEqual((0, want), (code, out))
        self.assertEqual([], broker.writes)
        self.assertIn("not written", err)
        self.assertIn("time", err)
        self.assertEqual(1, len(err.strip().splitlines()), err)

    def test_the_timeout_is_the_profile_entrys(self):
        chart = (REPO_ROOT / "charts" / "kube-agents" / "templates" / "profiles.yaml").read_text()
        entry = re.search(r'- name: eod-event-watcher-daily-report\n\s+path: [^\n]+\n\s+timeoutSeconds: (\d+)', chart)
        self.assertIsNotNone(entry)
        self.assertEqual(int(entry.group(1)), eod_report_generator.SCRIPT_TIMEOUT_S)
        self.assertGreaterEqual(eod_report_generator.PUBLISH_RESERVE_S, 2 * report_status.BROKER_TIMEOUT_S)

    def test_an_oversize_body_is_cut_to_the_stores_bound(self):
        broker = self.broker()
        _, whole, _ = self.run_once(broker)
        whole_lines = whole.rstrip("\n").split("\n")
        for bound in (1500, 600, 50):
            with self.subTest(bound=bound), mock.patch.object(eod_report_generator, "REPORT_STORE_BODY_MAX_BYTES", bound):
                broker.reset()
                code, out, err = self.run_once(broker)
                self.assertEqual((0, "", whole), (code, err, out))
                self.assertEqual(2, len(broker.writes))
                ring_body = broker.writes[0][1]
                body = json.loads(ring_body)
                self.assertLessEqual(len(ring_body), max(bound, len(json.dumps({**body, "lines": []}, sort_keys=True, separators=(",", ":"))) + 1))
                self.assertIs(True, body["lines_truncated"])
                self.assertEqual(whole_lines[: len(body["lines"])], body["lines"])
                self.assertLess(len(body["lines"]), len(whole_lines))
                self.assertEqual("ok", body["outcome"])
        # At the real bound, a title past the store's cap (an absurd cluster
        # name): the store takes the entry, and the recap prints whole.
        huge = "c" * (audit_report_store.REPORT_MAX_BYTES + 10)
        broker.reset()
        code, out, err = self.run_once(broker, "true", KA_PARAM_CLUSTER_NAME=huge)
        self.assertEqual((0, ""), (code, err))
        self.assertIn(huge, out)
        *_, body = self.stored(broker)
        self.assertLessEqual(len(broker.writes[0][1]), audit_report_store.REPORT_MAX_BYTES)
        self.assertIs(True, body["lines_truncated"])
        self.assertTrue(all(huge not in line for line in body["lines"]))
        self.assertIs(True, body["shadow"])

    def test_the_body_bound_is_the_stores(self):
        self.assertEqual(audit_report_store.REPORT_MAX_BYTES, eod_report_generator.REPORT_STORE_BODY_MAX_BYTES)

    def test_a_hermes_run_writes_nothing(self):
        """The Hermes job (no task credential file) and a hand-run (arguments)
        read the database file, print, and touch no store, even where the
        store could be named."""
        constructed = []

        class Recorder:
            def __init__(self, *args, **kwargs):
                constructed.append(args)
                raise AssertionError("a Hermes run opened the report store")

        cleared = {k: v for k, v in os.environ.items() if k != "CREDENTIAL_PROXY_TASK_TOKEN_FILE"}
        for argv, env in (
            (["eod_report_generator.py"], {**cleared, "SESSION_KV_DB_PATH": self.db}),
            (["eod_report_generator.py", "--db", self.db, "--window-hours", "24"], {**cleared, **self.env, "CREDENTIAL_PROXY_URL": "http://broker.invalid"}),
        ):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(report_status, "BrokerReportStore", Recorder), \
                        mock.patch.object(report_status, "task_trigger_stream", lambda: "eod-event-watcher-daily-report"), \
                        mock.patch.object(report_status, "task_id_from_credential", lambda: "task-1"), \
                        mock.patch.object(sys, "argv", argv), \
                        mock.patch.dict(os.environ, env, clear=True), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    eod_report_generator.main()
                self.assertIn("third message", out.getvalue())
                self.assertEqual([], constructed)
                self.assertNotIn("ring entry", err.getvalue())

    def test_the_run_titles_the_recap_with_the_cluster_name_parameter(self):
        broker = self.broker()
        base = {**self.env, "CREDENTIAL_PROXY_URL": broker.url, "KA_PARAM_DRY_RUN": "true"}
        cleared = {k: v for k, v in os.environ.items() if k not in ("GKE_CLUSTER_NAME", "CLUSTER_NAME", "KA_PARAM_CLUSTER_NAME")}
        for param, want in (("prod-east", "`prod-east`"), ("  prod-east  ", "`prod-east`"), ("", "`kubernetes-cluster`"), (None, "`kubernetes-cluster`")):
            with self.subTest(param=param):
                env = dict(base) if param is None else {**base, "KA_PARAM_CLUSTER_NAME": param}
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, {**cleared, **env}, clear=True):
                    self.assertEqual(0, eod_report_generator.run_script(out, err), err.getvalue())
                title = out.getvalue().splitlines()[0]
                self.assertIn(want, title)

    def test_the_run_takes_the_default_exclusions_and_reads_no_settings_file(self):
        """A script run's exclusions are DEFAULT_EXCLUDE_NAMESPACES: it reads
        no EOD_EXCLUDE_NAMESPACES (the worker never hands it one) and no
        schedule settings file, whatever one says (#10787 brings that)."""
        broker = self.broker()
        settings = Path(self.tmp.name, "settings.json")
        settings.write_text(json.dumps({"v": 1, "settings": {"eodEventWatcherDailyReport": {"excludeNamespaces": ["prod"]}}}))
        cleared = {k: v for k, v in os.environ.items() if k != "EOD_EXCLUDE_NAMESPACES"}
        env = {**cleared, **self.env, "CREDENTIAL_PROXY_URL": broker.url, "KA_PARAM_DRY_RUN": "true", "KA_SCHEDULE_SETTINGS_FILE": str(settings)}
        out, err = io.StringIO(), io.StringIO()
        real_open = open
        opened = []

        def watching_open(file, *args, **kwargs):
            opened.append(str(file))
            return real_open(file, *args, **kwargs)

        with mock.patch.dict(os.environ, env, clear=True), mock.patch("builtins.open", watching_open):
            self.assertEqual(0, eod_report_generator.run_script(out, err), err.getvalue())
        self.assertNotIn(str(settings), opened)
        self.assertIn("third message", out.getvalue())
        self.assertNotIn("kube noise", out.getvalue())
        self.assertEqual(
            frozenset({"kube-system", "kube-public", "kube-node-lease"}), eod_report_generator.DEFAULT_EXCLUDE_NAMESPACES
        )

    def test_a_run_that_cannot_start_prints_nothing(self):
        for env, want in (
            ({"CREDENTIAL_PROXY_URL": "http://127.0.0.1:1", "KA_PARAM_DRY_RUN": "maybe"}, "KA_PARAM_DRY_RUN"),
            ({"CREDENTIAL_PROXY_URL": ""}, "CREDENTIAL_PROXY_URL"),
        ):
            with self.subTest(env=env):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, {**self.env, **env}):
                    self.assertEqual(2, eod_report_generator.run_script(out, err))
                self.assertEqual("", out.getvalue())
                self.assertIn(want, err.getvalue())

    def test_main_runs_script_mode_with_no_arguments_alone(self):
        with mock.patch.object(eod_report_generator, "run_script", return_value=0) as run, \
                mock.patch.object(sys, "argv", ["eod_report_generator.py"]), \
                mock.patch.dict(os.environ, self.env):
            with self.assertRaises(SystemExit) as caught:
                eod_report_generator.main()
        self.assertEqual(0, caught.exception.code)
        run.assert_called_once_with()
        # A Hermes run has no task credential file, and a hand-run passes arguments:
        # both read the database file.
        for argv, env in ((["eod_report_generator.py"], {}), (["eod_report_generator.py", "--db", self.db], self.env)):
            with self.subTest(argv=argv), mock.patch.object(eod_report_generator, "run_script") as run, \
                    mock.patch.object(sys, "argv", argv), \
                    mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "CREDENTIAL_PROXY_TASK_TOKEN_FILE"} | env, clear=True), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                eod_report_generator.main()
            run.assert_not_called()

    def test_the_stand_in_reads_as_the_server_reads(self):
        """The copies above are pinned to session_kv_server.py's own, read as text."""
        source = (Path(__file__).resolve().parent / "session_kv_server.py").read_text()
        for line in (
            f'"{SERVER_EVENTS_WHERE}"',
            "EVENTS_READ_TOLERATED_COLUMNS = (" + ", ".join(f'("{k}", {json.dumps(v) if v is not None else "None"})' for k, v in SERVER_TOLERATED) + ")",
            f'FEED_EVENTS_SINCE_FORMAT = "{eod_report_generator.LEDGER_TIME_FORMAT}"',
            f"FEED_EVENTS_MAX_LIMIT = {eod_report_generator.EVENTS_PAGE_LIMIT}",
            "EVENTS_READ_MAX_LIMIT = FEED_EVENTS_MAX_LIMIT",
            f"EVENTS_READ_MAX_AGE_HOURS = {eod_report_generator.WEEKEND_WINDOW_HOURS}",
        ):
            with self.subTest(line=line):
                self.assertTrue(line in source, f"session_kv_server.py has no line {line!r}")


if __name__ == "__main__":
    unittest.main()
