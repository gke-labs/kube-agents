"""A profile task's Monitoring timeSeries read while the install excludes a cluster (#10271).

The profile role's Cloud API relay entries hold a read to the project of the
task's target (credential_proxy.profile_api_relay_refusal). While the install
excludes a cluster, a Monitoring read on that project can also return the
excluded cluster's series, and a reducer can merge them into a series that no
longer names any cluster. So a timeSeries read of a profile caller is admitted
then only in the form below, and its answer is checked series by series:

- The request (``rebuilt_query``). The query keys are TIMESERIES_QUERY_KEYS,
  each once but the repeatable ones. The filter is a conjunction of
  ``field = "literal"`` terms (``filter_refusal``): it pins
  ``resource.labels.project_id``, ``resource.labels.location`` and
  ``resource.labels.cluster_name`` to the task's target, names a
  ``resource.type`` of ANCHORED_RESOURCE_TYPES, and a ``metric.type`` under a
  prefix of GOOGLE_METRIC_PREFIXES (not a user-defined log metric). Terms are
  separated by spaces alone, and a literal is printable ASCII. A read that
  sets a cross-series reducer
  groups by all three cluster labels, so every series of the answer names its
  cluster. The broker forwards the query it rebuilt from the parsed keys,
  never the caller's bytes.
- The answer (``filtered_answer``). A series is passed only when its resource
  labels name the target's project, location and cluster, all three; each
  other series is dropped. The answer keeps ANSWER_KEYS and is re-serialised.
  A body that isn't the API's shape is None, and the relay answers 502. A
  metricDescriptors answer keeps only the descriptors of Google's own metrics
  (``filtered_descriptors``): a descriptor a workload's first write created
  names that workload's metric.

An install that excludes no cluster is unchanged: the relay forwards the read
as before. A held target, an excluded one, or a scope or hold file the broker
can't read is refused before this module is reached, and again when the answer
comes (credential_proxy's relay).
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

TIMESERIES_RULE = "gcp.api.monitoring.timeseries-list"
METRIC_DESCRIPTORS_RULE = "gcp.api.monitoring.metricdescriptors-list"

# The keys a timeSeries read may carry while a cluster is excluded: the ones
# the fleet-audit collectors send, and the API's paging and view keys.
TIMESERIES_QUERY_KEYS = frozenset({
    "filter",
    "interval.startTime",
    "interval.endTime",
    "aggregation.alignmentPeriod",
    "aggregation.perSeriesAligner",
    "aggregation.crossSeriesReducer",
    "aggregation.groupByFields",
    "secondaryAggregation.alignmentPeriod",
    "secondaryAggregation.perSeriesAligner",
    "secondaryAggregation.crossSeriesReducer",
    "secondaryAggregation.groupByFields",
    "pageSize",
    "pageToken",
    "view",
    "orderBy",
})
REPEATABLE_QUERY_KEYS = frozenset({"aggregation.groupByFields", "secondaryAggregation.groupByFields"})
# Each reducer key with the group-by key that must name the three cluster labels.
REDUCER_GROUP_BY = (
    ("aggregation.crossSeriesReducer", "aggregation.groupByFields"),
    ("secondaryAggregation.crossSeriesReducer", "secondaryAggregation.groupByFields"),
)
REDUCE_NONE = "REDUCE_NONE"

# The monitored resource types whose labels carry project_id, location and
# cluster_name.
ANCHORED_RESOURCE_TYPES = frozenset({"k8s_container", "k8s_pod", "k8s_node", "k8s_cluster"})
# Metric types Google's own services write. A project's workloads can write a
# custom or external metric under any resource labels, the target's included.
GOOGLE_METRIC_PREFIXES = ("kubernetes.io/", "logging.googleapis.com/")
# A log-based metric a project's user defines: named by that user, not Google.
USER_METRIC_PREFIXES = ("logging.googleapis.com/user/",)

PROJECT_LABEL = "project_id"
LOCATION_LABEL = "location"
CLUSTER_LABEL = "cluster_name"
CLUSTER_LABELS = (PROJECT_LABEL, LOCATION_LABEL, CLUSTER_LABEL)

METRIC_TYPE_FIELD = "metric.type"
RESOURCE_TYPE_FIELD = "resource.type"
# `resource.label.<k>` and `resource.labels.<k>` are one field to the API.
_LABEL_FIELD = re.compile(r"\A(metric|resource)\.labels?\.([a-z_][a-z0-9_]*)\Z")
# One term: a field, `=`, a double-quoted literal with no escape and no quote.
# Spaces only, and printable ASCII inside a literal: no other character the
# upstream's lexer might read another way.
_TERM = re.compile(r' *([A-Za-z0-9_.]+) *= *"([ !#-\[\]-~]*)" *')
_AND = re.compile(r"(?<= )AND(?= )")

# executionErrors is dropped: its text can name the projects of a metrics scope.
ANSWER_KEYS = ("timeSeries", "nextPageToken", "unit")
DESCRIPTOR_ANSWER_KEYS = ("metricDescriptors", "nextPageToken")
DESCRIPTORS_KEY = "metricDescriptors"
TIMESERIES_KEY = "timeSeries"
# A caller-supplied field or key named in a refusal is cut to this many
# characters, so a refusal never echoes an unbounded value.
REFUSAL_ECHO_LIMIT = 80


def google_metric(metric_type: Any) -> bool:
    """Whether ``metric_type`` is one Google's own services write."""
    return (
        isinstance(metric_type, str)
        and metric_type.startswith(GOOGLE_METRIC_PREFIXES)
        and not metric_type.startswith(USER_METRIC_PREFIXES)
    )


class Unanchored(ValueError):
    """A timeSeries read this module doesn't admit while a cluster is excluded."""


def _field(name: str) -> str | None:
    """The field's one spelling, or None for a field the grammar doesn't have."""
    if name in (METRIC_TYPE_FIELD, RESOURCE_TYPE_FIELD):
        return name
    match = _LABEL_FIELD.match(name)
    return f"{match.group(1)}.labels.{match.group(2)}" if match else None


def filter_terms(text: str) -> dict[str, str]:
    """The filter's terms, field to literal; raises Unanchored for any other form."""
    terms: dict[str, str] = {}
    position = 0
    while True:
        match = _TERM.match(text, position)
        if match is None:
            raise Unanchored(
                'the filter is not a conjunction of field = "literal" terms (no OR, NOT, !=, '
                "regular expression, function, parenthesis or escape)"
            )
        field = _field(match.group(1))
        if field is None:
            raise Unanchored(f"the filter names a field it may not: {match.group(1)[:REFUSAL_ECHO_LIMIT]}")
        if field in terms:
            raise Unanchored(f"the filter names {field} more than once")
        terms[field] = match.group(2)
        position = match.end()
        if position == len(text):
            return terms
        joiner = _AND.match(text, position)
        if joiner is None:
            raise Unanchored("the filter's terms are joined by something other than AND")
        position = joiner.end()


def filter_refusal(text: str, project: str, location: str, cluster: str) -> str | None:
    """Why the filter ``text`` isn't admitted for the target, or None."""
    try:
        terms = filter_terms(text)
    except Unanchored as exc:
        return str(exc)
    for label, value in zip(CLUSTER_LABELS, (project, location, cluster)):
        if terms.get(f"resource.labels.{label}") != value:
            return f'the filter must carry resource.labels.{label} = "{value}", the task\'s target'
    if terms.get(RESOURCE_TYPE_FIELD) not in ANCHORED_RESOURCE_TYPES:
        return "the filter must name a resource.type of " + ", ".join(sorted(ANCHORED_RESOURCE_TYPES))
    if not google_metric(terms.get(METRIC_TYPE_FIELD)):
        return (
            "the filter must name a metric.type under " + ", ".join(GOOGLE_METRIC_PREFIXES)
            + ", other than a user-defined log metric (" + ", ".join(USER_METRIC_PREFIXES) + ")"
        )
    return None


def _group_by_field(name: str) -> str | None:
    match = _LABEL_FIELD.match(name)
    return f"{match.group(1)}.labels.{match.group(2)}" if match else None


def rebuilt_query(query: str, project: str, location: str, cluster: str) -> str:
    """The query the broker forwards for this read; raises Unanchored for one it doesn't admit.

    ``query`` is the caller's raw query string. Each piece is decoded once, as a
    form value (``+`` is a space).
    """
    pairs: list[tuple[str, str]] = []
    seen: dict[str, list[str]] = {}
    for piece in re.split("[&;]", query):
        if not piece:
            continue
        key, sep, value = piece.partition("=")
        key = urllib.parse.unquote_plus(key)
        value = urllib.parse.unquote_plus(value)
        if key not in TIMESERIES_QUERY_KEYS:
            raise Unanchored(f"the query key {key[:REFUSAL_ECHO_LIMIT]} is not one a timeSeries read carries while a cluster is excluded")
        if not sep:
            raise Unanchored(f"the query key {key} has no value")
        if key in seen and key not in REPEATABLE_QUERY_KEYS:
            raise Unanchored(f"the query key {key} appears more than once")
        seen.setdefault(key, []).append(value)
        pairs.append((key, value))
    if "filter" not in seen:
        raise Unanchored("a timeSeries read needs a filter")
    refusal = filter_refusal(seen["filter"][0], project, location, cluster)
    if refusal is not None:
        raise Unanchored(refusal)
    for reducer, group_by in REDUCER_GROUP_BY:
        values = seen.get(reducer)
        if not values or values[0] == REDUCE_NONE:
            continue
        grouped = {_group_by_field(name) for name in seen.get(group_by, [])}
        missing = [label for label in CLUSTER_LABELS if f"resource.labels.{label}" not in grouped]
        if missing:
            raise Unanchored(
                f"a read with {reducer} must group by resource.labels."
                + ", resource.labels.".join(CLUSTER_LABELS)
                + f" ({group_by})"
            )
    return urllib.parse.urlencode(pairs, quote_via=urllib.parse.quote)


def _attributed(series: Any, project: str, location: str, cluster: str) -> bool:
    if not isinstance(series, dict):
        raise ValueError("a series is not an object")
    resource = series.get("resource")
    labels = resource.get("labels") if isinstance(resource, dict) else None
    if not isinstance(labels, dict):
        return False
    return (
        labels.get(PROJECT_LABEL) == project
        and labels.get(LOCATION_LABEL) == location
        and labels.get(CLUSTER_LABEL) == cluster
    )


def filtered_answer(body: bytes, project: str, location: str, cluster: str) -> bytes | None:
    """The answer with only the target's series, re-serialised; None for a body
    that isn't the API's shape. An empty body is an empty answer."""
    if not body:
        return body
    try:
        answer = json.loads(body)
        if not isinstance(answer, dict):
            return None
        series = answer.get(TIMESERIES_KEY, [])
        if not isinstance(series, list):
            return None
        kept = {key: answer[key] for key in ANSWER_KEYS if key in answer and key != TIMESERIES_KEY}
        passed = [item for item in series if _attributed(item, project, location, cluster)]
    except (ValueError, RecursionError):
        return None
    if passed:
        kept[TIMESERIES_KEY] = passed
    return json.dumps(kept, separators=(",", ":")).encode()


def filtered_descriptors(body: bytes) -> bytes | None:
    """A metricDescriptors answer with only the descriptors of metrics Google's
    own services write (google_metric), re-serialised: a descriptor that a
    workload's first write created carries names from that workload's
    cluster. None for a body that isn't the API's shape."""
    if not body:
        return body
    try:
        answer = json.loads(body)
        if not isinstance(answer, dict):
            return None
        descriptors = answer.get(DESCRIPTORS_KEY, [])
        if not isinstance(descriptors, list) or not all(isinstance(item, dict) for item in descriptors):
            return None
    except (ValueError, RecursionError):
        return None
    kept = {key: answer[key] for key in DESCRIPTOR_ANSWER_KEYS if key in answer and key != DESCRIPTORS_KEY}
    passed = [item for item in descriptors if google_metric(item.get("type"))]
    if passed:
        kept[DESCRIPTORS_KEY] = passed
    return json.dumps(kept, separators=(",", ":")).encode()
