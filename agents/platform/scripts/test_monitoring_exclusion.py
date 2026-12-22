#!/usr/bin/env python3
"""monitoring_exclusion: a profile task's timeSeries read while a cluster is excluded (#10271)."""
from __future__ import annotations

import json
import os
import sys
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import monitoring_exclusion as me  # noqa: E402

PROJECT, LOCATION, CLUSTER = "proj-a", "us-central1", "cluster-a"
ANCHOR = (
    f'resource.labels.project_id="{PROJECT}" AND resource.labels.location="{LOCATION}"'
    f' AND resource.labels.cluster_name="{CLUSTER}"'
)
METRIC = 'metric.type="kubernetes.io/container/cpu/core_usage_time"'
RESOURCE = 'resource.type="k8s_container"'
GOOD_FILTER = f"{METRIC} AND {RESOURCE} AND {ANCHOR}"
GROUP_BY = [f"resource.labels.{label}" for label in me.CLUSTER_LABELS]


def query(params) -> str:
    return urllib.parse.urlencode(params, doseq=True)


def rebuilt(params) -> str:
    return me.rebuilt_query(query(params), PROJECT, LOCATION, CLUSTER)


def series(**labels):
    return {"resource": {"type": "k8s_container", "labels": labels}, "points": [{"value": {"int64Value": "1"}}]}


TARGET_LABELS = {"project_id": PROJECT, "location": LOCATION, "cluster_name": CLUSTER}


class FilterTest(unittest.TestCase):
    def refusal(self, text):
        return me.filter_refusal(text, PROJECT, LOCATION, CLUSTER)

    def test_an_anchored_conjunction_is_admitted(self):
        self.assertIsNone(self.refusal(GOOD_FILTER))
        # Either spelling of a label field, in any order, with spaces around `=`.
        self.assertIsNone(self.refusal(
            f'resource.label.cluster_name = "{CLUSTER}" AND {RESOURCE} AND resource.label.location="{LOCATION}"'
            f' AND {METRIC} AND resource.labels.project_id="{PROJECT}" AND metric.labels.memory_type="non-evictable"'
        ))

    def test_each_other_filter_form_is_refused(self):
        for text in (
            f"{GOOD_FILTER} OR {METRIC}",
            f"NOT {GOOD_FILTER}",
            f'{GOOD_FILTER} AND resource.labels.namespace_name!="x"',
            f'{GOOD_FILTER} AND resource.labels.namespace_name=~"x"',
            f'{GOOD_FILTER} AND resource.labels.namespace_name=one_of("a","b")',
            f'{GOOD_FILTER} AND metric.type=starts_with("x")',
            f"({GOOD_FILTER})",
            f'{GOOD_FILTER} AND resource.labels.namespace_name="a\\"b"',
            f'{GOOD_FILTER} AND resource.labels.namespace_name:"x"',
            f'{GOOD_FILTER} and resource.labels.namespace_name="x"',
            f'{METRIC}AND {RESOURCE} AND {ANCHOR}',
            f'{GOOD_FILTER} AND',
            f'{METRIC} ANDresource.type="k8s_container" AND {ANCHOR}',
            f'{GOOD_FILTER} AND resource.labelsnamespace_name="x"',
            f'{GOOD_FILTER} AND resource.labels.namespace_name="a\\"',
            f'resource.labels.namespace_name="a\\" AND {GOOD_FILTER}',
            GOOD_FILTER.replace(" AND ", "\u3000AND\u3000", 1),
            GOOD_FILTER.replace(" AND ", "\nAND ", 1),
            GOOD_FILTER.replace(" AND ", "\tAND\t", 1),
            GOOD_FILTER.replace(" AND ", "\x85AND\x85", 1),
            f'{GOOD_FILTER} AND resource.labels.namespace_name="\u00e9"',
            f"{GOOD_FILTER} AND project=\"{PROJECT}\"",
            f'{GOOD_FILTER} AND resource.labels.cluster_name="{CLUSTER}"',
            f'{GOOD_FILTER} AND resource.label.cluster_name="{CLUSTER}"',
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(self.refusal(text))

    def test_each_anchor_must_name_the_target(self):
        for label in me.CLUSTER_LABELS:
            with self.subTest(dropped=label):
                terms = [t for t in GOOD_FILTER.split(" AND ") if f".{label}=" not in t]
                self.assertIn(f"resource.labels.{label}", self.refusal(" AND ".join(terms)))
            with self.subTest(other=label):
                self.assertIsNotNone(self.refusal(GOOD_FILTER.replace(f'{label}="', f'{label}="x')))

    def test_the_resource_type_and_metric_prefix_are_held(self):
        self.assertIsNotNone(self.refusal(f"{METRIC} AND {ANCHOR}"))
        self.assertIsNotNone(self.refusal(GOOD_FILTER.replace("k8s_container", "gce_instance")))
        self.assertIsNotNone(self.refusal(f"{RESOURCE} AND {ANCHOR}"))
        for metric in ("custom.googleapis.com/x", "external.googleapis.com/x", "prometheus.googleapis.com/x/counter",
                       "workload.googleapis.com/x", "logging.googleapis.com/user/x"):
            with self.subTest(metric=metric):
                self.assertIsNotNone(self.refusal(GOOD_FILTER.replace(METRIC, f'metric.type="{metric}"')))
        self.assertIsNone(self.refusal(GOOD_FILTER.replace(METRIC, 'metric.type="logging.googleapis.com/byte_count"')))


class QueryTest(unittest.TestCase):
    BASE = {
        "filter": GOOD_FILTER,
        "interval.startTime": "2026-12-01T00:00:00Z",
        "interval.endTime": "2026-12-08T00:00:00Z",
        "aggregation.alignmentPeriod": "60s",
        "aggregation.perSeriesAligner": "ALIGN_RATE",
        "aggregation.crossSeriesReducer": "REDUCE_SUM",
        "aggregation.groupByFields": [*GROUP_BY, "resource.labels.namespace_name"],
        "pageSize": "100",
    }

    def test_an_anchored_read_is_rebuilt_byte_stable(self):
        once = rebuilt(self.BASE)
        self.assertEqual(once, me.rebuilt_query(once, PROJECT, LOCATION, CLUSTER))
        self.assertEqual(
            {key: (value if isinstance(value, list) else [value]) for key, value in self.BASE.items()},
            urllib.parse.parse_qs(once),
        )

    def test_a_plus_and_a_percent_escape_are_one_decoding(self):
        raw = query(self.BASE).replace("%20", "+")
        self.assertEqual(rebuilt(self.BASE), me.rebuilt_query(raw, PROJECT, LOCATION, CLUSTER))

    def test_an_unknown_or_duplicate_key_is_refused(self):
        for raw in (
            query({**self.BASE, "interval.startTime": None}).replace("interval.startTime=None", "fields=x"),
            query(self.BASE) + "&filter=" + urllib.parse.quote(GOOD_FILTER),
            query(self.BASE) + "&pageSize=5",
            query(self.BASE) + "&pageSize",
            query(self.BASE) + ";filter=x",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(me.Unanchored):
                    me.rebuilt_query(raw, PROJECT, LOCATION, CLUSTER)
        no_filter = {key: value for key, value in self.BASE.items() if key != "filter"}
        with self.assertRaises(me.Unanchored):
            rebuilt(no_filter)

    def test_a_reducer_groups_by_the_three_cluster_labels(self):
        for prefix in ("aggregation", "secondaryAggregation"):
            for label in GROUP_BY:
                with self.subTest(prefix=prefix, missing=label):
                    params = {
                        **self.BASE,
                        f"{prefix}.crossSeriesReducer": "REDUCE_SUM",
                        f"{prefix}.groupByFields": [field for field in GROUP_BY if field != label],
                    }
                    with self.assertRaises(me.Unanchored):
                        rebuilt(params)
        # Either spelling of a label in a group-by field.
        rebuilt({**self.BASE, "aggregation.groupByFields": [f.replace(".labels.", ".label.") for f in GROUP_BY]})
        # No reducer, or REDUCE_NONE: no group-by needed.
        for params in (
            {key: value for key, value in self.BASE.items() if not key.startswith("aggregation.")},
            {**self.BASE, "aggregation.crossSeriesReducer": "REDUCE_NONE", "aggregation.groupByFields": []},
        ):
            with self.subTest(params=sorted(params)):
                rebuilt({key: value for key, value in params.items() if value != []})

    def test_a_reducer_key_is_held_once_and_read_exactly(self):
        base = {key: value for key, value in self.BASE.items() if not key.startswith("aggregation.")}
        with self.assertRaises(me.Unanchored):
            me.rebuilt_query(
                query(base) + "&aggregation.crossSeriesReducer=REDUCE_NONE&aggregation.crossSeriesReducer=REDUCE_SUM",
                PROJECT, LOCATION, CLUSTER,
            )
        with self.assertRaises(me.Unanchored):
            rebuilt({**base, "aggregation.crossSeriesReducer": "REDUCE_NONEX"})

    def test_a_key_with_no_value_is_refused(self):
        with self.assertRaises(me.Unanchored):
            me.rebuilt_query(query(self.BASE) + "&orderBy", PROJECT, LOCATION, CLUSTER)

    def test_a_metric_label_of_the_same_name_is_not_a_cluster_group_by(self):
        with self.assertRaises(me.Unanchored):
            rebuilt({**self.BASE, "aggregation.groupByFields": [f.replace("resource.", "metric.") for f in GROUP_BY]})


class DescriptorTest(unittest.TestCase):
    def test_only_googles_own_metrics_pass(self):
        kept = {"type": "kubernetes.io/container/cpu/core_usage_time", "labels": []}
        log = {"type": "logging.googleapis.com/byte_count"}
        answer = {
            "metricDescriptors": [
                kept, log,
                {"type": "prometheus.googleapis.com/app_metric/gauge"},
                {"type": "custom.googleapis.com/x"},
                {"type": "logging.googleapis.com/user/x"},
                {"name": "no type"},
            ],
            "nextPageToken": "t",
            "other": "dropped",
        }
        out = json.loads(me.filtered_descriptors(json.dumps(answer).encode()))
        self.assertEqual({"metricDescriptors": [kept, log], "nextPageToken": "t"}, out)

    def test_a_body_not_of_the_apis_shape_is_none(self):
        for body in (b"x", b"[]", b'{"metricDescriptors": {}}', b'{"metricDescriptors": ["x"]}'):
            with self.subTest(body=body):
                self.assertIsNone(me.filtered_descriptors(body))
        self.assertEqual(b"", me.filtered_descriptors(b""))


class AnswerTest(unittest.TestCase):
    def filtered(self, answer):
        out = me.filtered_answer(json.dumps(answer).encode(), PROJECT, LOCATION, CLUSTER)
        return None if out is None else json.loads(out)

    def test_only_the_targets_series_pass(self):
        target = series(**TARGET_LABELS, namespace_name="ns")
        answer = {
            "timeSeries": [
                target,
                series(**{**TARGET_LABELS, "cluster_name": "cluster-b"}),
                series(**{**TARGET_LABELS, "project_id": "proj-b"}),
                series(**{**TARGET_LABELS, "location": "us-east1"}),
                series(project_id=PROJECT, location=LOCATION),
                series(namespace_name="ns"),
                {"points": []},
                {"resource": {"labels": "x"}},
                series(**{**TARGET_LABELS, "cluster_name": CLUSTER + " "}),
            ],
            "nextPageToken": "t",
            "unit": "s",
            "executionErrors": [{"code": 7, "message": "projects/other-scope-project"}],
            "other": "dropped",
        }
        self.assertEqual({"timeSeries": [target], "nextPageToken": "t", "unit": "s"}, self.filtered(answer))

    def test_an_empty_filtered_page_keeps_its_token(self):
        answer = {"timeSeries": [series(namespace_name="ns")], "nextPageToken": "t"}
        self.assertEqual({"nextPageToken": "t"}, self.filtered(answer))
        self.assertEqual({}, self.filtered({}))
        self.assertEqual(b"", me.filtered_answer(b"", PROJECT, LOCATION, CLUSTER))

    def test_a_body_not_of_the_apis_shape_is_none(self):
        for body in (b"not json", b"[]", b'"x"', b'{"timeSeries": {}}', b'{"timeSeries": ["x"]}',
                     b'{"timeSeries": [' + b"[" * 100000 + b"]" * 100000 + b"]}"):
            with self.subTest(body=body[:40]):
                self.assertIsNone(me.filtered_answer(body, PROJECT, LOCATION, CLUSTER))


if __name__ == "__main__":
    unittest.main()
