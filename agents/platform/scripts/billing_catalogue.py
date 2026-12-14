#!/usr/bin/env python3
"""The catalogue of cost queries the broker may run on an install's billing export.

A caller never writes SQL (docs/designs/billing-export-queries.md). It names one
of the queries here and supplies typed values; `plan` checks the values and
returns the statement and its BigQuery query parameters. Three things reach a
statement:

- the text in this file;
- the setting's table and partition column, as identifiers this module quotes,
  after checking that they hold no character that needs escaping;
- a grouping column, chosen by name from a query's own fixed list.

A caller's value is never placed in the text. It travels as a BigQuery query
parameter with a declared type.

Adding a query is a change to this file, with its test, reviewed as a diff. The
sandbox helper (`billing_export_queries.py`) carries its own copy of the names
and parameters to list them, held equal to `describe()` by a test; the broker's
catalogue is the one that decides.

What the figures mean:

- A date range is a range of usage dates in Pacific time, as Google's own
  invoice-reconciliation queries cut a day. The invoice-month queries take an
  invoice month; only those are meant to match an invoice.
- Every cost query returns cost before credits, the total of credits, and the
  net of the two, summed as NUMERIC and not as floating point, with the
  currency, the cost type (so tax, adjustment and rounding lines stay apart
  from usage) and the latest load time the query saw.
- The export is partitioned by load time, and rows for a usage date can be
  loaded long after it. Every query filters the partition column from the day
  before its range starts, with no upper bound, and filters usage date or
  invoice month for the range itself.

Stdlib only: the broker imports it.
"""
from __future__ import annotations

import datetime
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

# The two tables a setting may name, as a query declares which one it reads.
STANDARD_TABLE = "standard"
DETAILED_TABLE = "detailed"

# The raw export's partition time. A view exposes it only under a name of its
# own, which the setting gives.
EXPORT_PARTITION_COLUMN = "_PARTITIONTIME"

# What a table and a partition column from the setting may look like. The
# schema holds the setting to the same shapes; they are checked again here
# because this is where they become part of a statement.
PROJECT_ID_PATTERN = r"(?:[a-z0-9][a-z0-9.-]{0,61}[a-z0-9]:)?[a-z][a-z0-9-]{4,28}[a-z0-9]"
TABLE_SHAPE = re.compile(rf"^{PROJECT_ID_PATTERN}\.[A-Za-z0-9_]{{1,128}}\.[A-Za-z0-9_]{{1,128}}\Z")
COLUMN_SHAPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}\Z")

# The time zone a usage start time becomes a date in.
USAGE_TIME_ZONE = "America/Los_Angeles"

# How far back a query may reach, and how long a range may be. The byte limit
# bounds the rest.
MAX_LOOKBACK_DAYS = 400
MAX_RANGE_DAYS = 366

# The most rows a query returns, and the bounds on the one count a caller sets.
MAX_ROWS = 1000
DEFAULT_TOP_COUNT = 20
MAX_TOP_COUNT = 100

# BigQuery parameter types.
TYPE_DATE = "DATE"
TYPE_STRING = "STRING"
TYPE_INT64 = "INT64"

# Parameter kinds: what a value must look like, and its BigQuery type.
KIND_DATE = "date"
KIND_INVOICE_MONTH = "invoice-month"
KIND_GROUP = "group"
KIND_PROJECT = "project"
KIND_NAME = "name"
KIND_LABEL_KEY = "label-key"
KIND_LABEL_VALUE = "label-value"
KIND_KUBERNETES_NAME = "kubernetes-name"
KIND_COUNT = "count"

_VALUE_SHAPES: dict[str, re.Pattern] = {
    KIND_INVOICE_MONTH: re.compile(r"^[0-9]{6}\Z"),
    KIND_PROJECT: re.compile(rf"^{PROJECT_ID_PATTERN}\Z"),
    # A service or SKU description, as the export writes one.
    KIND_NAME: re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/()&+,'-]{0,127}\Z"),
    KIND_LABEL_KEY: re.compile(r"^[a-z][a-z0-9_-]{0,62}\Z"),
    KIND_LABEL_VALUE: re.compile(r"^[a-z0-9_-]{0,63}\Z"),
    KIND_KUBERNETES_NAME: re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z"),
}
_DATE_SHAPE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")

# The labels GKE cost allocation writes on a detailed export row.
LABEL_CLUSTER = "goog-k8s-cluster-name"
LABEL_CLUSTER_LOCATION = "goog-k8s-cluster-location"
LABEL_NAMESPACE = "k8s-namespace"
LABEL_WORKLOAD = "k8s-workload-name"
LABEL_WORKLOAD_TYPE = "k8s-workload-type"

# Grouping columns, by the name a caller gives. The expression is this file's.
_USAGE_DATE = f"DATE(usage_start_time, '{USAGE_TIME_ZONE}')"
COST_GROUPS: dict[str, str] = {
    "project": "project.id",
    "service": "service.description",
    "sku": "sku.description",
    "location": "location.location",
    "day": _USAGE_DATE,
    "month": f"FORMAT_DATE('%Y-%m', {_USAGE_DATE})",
}


def _label(key: str) -> str:
    return f"(SELECT l.value FROM UNNEST(labels) AS l WHERE l.key = '{key}' LIMIT 1)"


GKE_GROUPS: dict[str, tuple[tuple[str, str], ...]] = {
    "cluster": (("cluster", _label(LABEL_CLUSTER)), ("cluster_location", _label(LABEL_CLUSTER_LOCATION))),
    "namespace": (
        ("cluster", _label(LABEL_CLUSTER)),
        ("cluster_location", _label(LABEL_CLUSTER_LOCATION)),
        ("namespace", _label(LABEL_NAMESPACE)),
    ),
    "workload": (
        ("cluster", _label(LABEL_CLUSTER)),
        ("cluster_location", _label(LABEL_CLUSTER_LOCATION)),
        ("namespace", _label(LABEL_NAMESPACE)),
        ("workload_type", _label(LABEL_WORKLOAD_TYPE)),
        ("workload", _label(LABEL_WORKLOAD)),
    ),
}

# The three figures every cost query returns, and what else every answer carries.
_CREDITS_OF_A_ROW = "IFNULL((SELECT SUM(CAST(c.amount AS NUMERIC)) FROM UNNEST(credits) AS c), 0)"
_FIGURES = (
    "SUM(CAST(cost AS NUMERIC)) AS cost, "
    f"SUM({_CREDITS_OF_A_ROW}) AS credits, "
    f"SUM(CAST(cost AS NUMERIC)) + SUM({_CREDITS_OF_A_ROW}) AS net, "
    "MAX(export_time) AS data_loaded_until"
)


class CatalogueRefusal(ValueError):
    """A request the catalogue does not run. The message never repeats a caller's value."""


@dataclass(frozen=True)
class Parameter:
    """One value a query takes."""

    name: str
    kind: str
    required: bool = False
    choices: tuple[str, ...] = ()
    help: str = ""


@dataclass(frozen=True)
class Tables:
    """The setting's tables, as the catalogue needs them."""

    standard: str
    standard_partition_column: str = EXPORT_PARTITION_COLUMN
    detailed: str | None = None
    detailed_partition_column: str = EXPORT_PARTITION_COLUMN


@dataclass(frozen=True)
class Plan:
    """A statement ready to send: the text, its typed parameters, and the table it reads."""

    query_name: str
    table: str
    sql: str
    query_parameters: tuple[dict, ...]


@dataclass(frozen=True)
class Query:
    """A named query: what it answers, which table it reads, what it takes, and its text."""

    name: str
    summary: str
    table: str
    parameters: tuple[Parameter, ...]
    # (quoted table, quoted partition column, checked values) -> statement text.
    text: Callable[[str, str, Mapping[str, object]], str]


_FROM = Parameter("from", KIND_DATE, required=True, help="first usage date, YYYY-MM-DD (Pacific time)")
_TO = Parameter("to", KIND_DATE, required=True, help="last usage date, YYYY-MM-DD (Pacific time)")
_INVOICE_MONTH = Parameter("invoice_month", KIND_INVOICE_MONTH, required=True, help="invoice month, YYYYMM")
_COST_GROUP = Parameter(
    "group", KIND_GROUP, required=True, choices=tuple(COST_GROUPS), help="what to group the cost by"
)
_COST_FILTERS = (
    Parameter("project", KIND_PROJECT, help="only this project id"),
    Parameter("service", KIND_NAME, help="only this service, by its description"),
    Parameter("label_key", KIND_LABEL_KEY, help="only rows with this label; needs label_value"),
    Parameter("label_value", KIND_LABEL_VALUE, help="the value of label_key"),
)


def _range_filter(partition: str) -> str:
    return (
        f"{partition} >= TIMESTAMP(DATE_SUB(@from, INTERVAL 1 DAY)) "
        f"AND {_USAGE_DATE} BETWEEN @from AND @to"
    )


def _invoice_month_filter(partition: str) -> str:
    return (
        f"{partition} >= TIMESTAMP(DATE_SUB(PARSE_DATE('%Y%m', @invoice_month), INTERVAL 1 DAY)) "
        "AND invoice.month = @invoice_month"
    )


def _cost_filters(values: Mapping[str, object]) -> str:
    clauses = []
    if "project" in values:
        clauses.append("AND project.id = @project")
    if "service" in values:
        clauses.append("AND service.description = @service")
    if "label_key" in values:
        clauses.append(
            "AND EXISTS(SELECT 1 FROM UNNEST(labels) AS l WHERE l.key = @label_key AND l.value = @label_value)"
        )
    return " ".join(clauses)


def _cost_by(period_filter: Callable[[str], str]) -> Callable[[str, str, Mapping[str, object]], str]:
    def text(table: str, partition: str, values: Mapping[str, object]) -> str:
        group = COST_GROUPS[str(values["group"])]
        return (
            f"SELECT {group} AS {values['group']}, currency, cost_type, {_FIGURES} "
            f"FROM {table} WHERE {period_filter(partition)} {_cost_filters(values)} "
            f"GROUP BY 1, currency, cost_type ORDER BY net DESC LIMIT {MAX_ROWS}"
        )

    return text


def _credits_by_type(period_filter: Callable[[str], str]) -> Callable[[str, str, Mapping[str, object]], str]:
    def text(table: str, partition: str, values: Mapping[str, object]) -> str:
        return (
            "WITH lines AS ("
            f"SELECT currency, cost_type, cost, credits, export_time FROM {table} WHERE {period_filter(partition)}"
            "), totals AS ("
            f"SELECT currency, cost_type, {_FIGURES} FROM lines GROUP BY currency, cost_type"
            "), by_type AS ("
            "SELECT currency, cost_type, c.type AS credit_type, SUM(CAST(c.amount AS NUMERIC)) AS credits_of_type "
            "FROM lines, UNNEST(credits) AS c GROUP BY currency, cost_type, credit_type"
            ") SELECT by_type.credit_type, by_type.credits_of_type, totals.currency, totals.cost_type, totals.cost, "
            "totals.credits, totals.net, totals.data_loaded_until "
            "FROM totals LEFT JOIN by_type USING (currency, cost_type) "
            f"ORDER BY by_type.credits_of_type LIMIT {MAX_ROWS}"
        )

    return text


def _gke_cost_by(table: str, partition: str, values: Mapping[str, object]) -> str:
    # The project first: two clusters of one name in two projects are two lines.
    columns = (("project", "project.id"),) + GKE_GROUPS[str(values["group"])]
    select = ", ".join(f"{expression} AS {alias}" for alias, expression in columns)
    positions = ", ".join(str(index + 1) for index in range(len(columns)))
    cluster = (
        f"AND EXISTS(SELECT 1 FROM UNNEST(labels) AS l WHERE l.key = '{LABEL_CLUSTER}' AND l.value = @cluster)"
        if "cluster" in values
        else f"AND EXISTS(SELECT 1 FROM UNNEST(labels) AS l WHERE l.key = '{LABEL_CLUSTER}')"
    )
    return (
        f"SELECT {select}, currency, cost_type, {_FIGURES} "
        f"FROM {table} WHERE {_range_filter(partition)} {cluster} "
        f"GROUP BY {positions}, currency, cost_type ORDER BY net DESC LIMIT {MAX_ROWS}"
    )


def _gke_workload_cost(table: str, partition: str, values: Mapping[str, object]) -> str:
    def has(key: str, parameter: str) -> str:
        return f"AND EXISTS(SELECT 1 FROM UNNEST(labels) AS l WHERE l.key = '{key}' AND l.value = @{parameter})"

    return (
        # The project and the cluster's location are columns: a cluster name is
        # not unique across a billing account, and the rows must show a second one.
        f"SELECT {_USAGE_DATE} AS day, sku.description AS sku, project.id AS project, "
        f"{_label(LABEL_CLUSTER_LOCATION)} AS cluster_location, currency, cost_type, {_FIGURES} "
        f"FROM {table} WHERE {_range_filter(partition)} "
        f"{has(LABEL_CLUSTER, 'cluster')} {has(LABEL_NAMESPACE, 'namespace')} {has(LABEL_WORKLOAD, 'workload')} "
        f"GROUP BY 1, 2, 3, 4, currency, cost_type ORDER BY day, net DESC LIMIT {MAX_ROWS}"
    )


def _top_cost_lines(table: str, partition: str, values: Mapping[str, object]) -> str:
    return (
        "SELECT project.id AS project, service.description AS service, sku.description AS sku, "
        f"currency, cost_type, {_FIGURES} "
        f"FROM {table} WHERE {_range_filter(partition)} "
        "GROUP BY 1, 2, 3, currency, cost_type ORDER BY net DESC LIMIT @count"
    )


_GKE_GROUP = Parameter(
    "group", KIND_GROUP, required=True, choices=tuple(GKE_GROUPS), help="cluster, namespace or workload"
)

CATALOGUE: dict[str, Query] = {
    query.name: query
    for query in (
        Query(
            "cost_by",
            "Cost over a range of usage dates, grouped by project, service, SKU, location, day or month.",
            STANDARD_TABLE,
            (_FROM, _TO, _COST_GROUP, *_COST_FILTERS),
            _cost_by(_range_filter),
        ),
        Query(
            "invoice_month_cost_by",
            "Cost for one invoice month, with the same groupings: the query to set beside an invoice.",
            STANDARD_TABLE,
            (_INVOICE_MONTH, _COST_GROUP, *_COST_FILTERS),
            _cost_by(_invoice_month_filter),
        ),
        Query(
            "credits_by_type",
            "Credits over a range of usage dates by type (discounts, commitments, promotions), beside cost and net.",
            STANDARD_TABLE,
            (_FROM, _TO),
            _credits_by_type(_range_filter),
        ),
        Query(
            "invoice_month_credits_by_type",
            "Credits for one invoice month by type, beside cost and net.",
            STANDARD_TABLE,
            (_INVOICE_MONTH,),
            _credits_by_type(_invoice_month_filter),
        ),
        Query(
            "gke_cost_by",
            "GKE cost by cluster, namespace or workload, per project, from the labels GKE cost allocation writes.",
            DETAILED_TABLE,
            (_FROM, _TO, _GKE_GROUP, Parameter("cluster", KIND_KUBERNETES_NAME, help="only this cluster")),
            _gke_cost_by,
        ),
        Query(
            "gke_workload_cost",
            "The cost of one named GKE workload, by day and SKU, with its project and cluster location.",
            DETAILED_TABLE,
            (
                _FROM,
                _TO,
                Parameter("cluster", KIND_KUBERNETES_NAME, required=True, help="the workload's cluster"),
                Parameter("namespace", KIND_KUBERNETES_NAME, required=True, help="the workload's namespace"),
                Parameter("workload", KIND_KUBERNETES_NAME, required=True, help="the workload's name"),
            ),
            _gke_workload_cost,
        ),
        Query(
            "top_cost_lines",
            "The largest cost lines over a range of usage dates, by project, service and SKU.",
            STANDARD_TABLE,
            (_FROM, _TO, Parameter("count", KIND_COUNT, help=f"how many lines, up to {MAX_TOP_COUNT}")),
            _top_cost_lines,
        ),
    )
}


def describe() -> list[dict]:
    """The catalogue as data, for a caller that lists what it may ask."""
    return [
        {
            "name": query.name,
            "summary": query.summary,
            "table": query.table,
            "parameters": [
                {
                    "name": parameter.name,
                    "kind": parameter.kind,
                    "required": parameter.required,
                    **({"choices": list(parameter.choices)} if parameter.choices else {}),
                    "help": parameter.help,
                }
                for parameter in query.parameters
            ],
        }
        for query in CATALOGUE.values()
    ]


def quoted_table(table: str) -> str:
    """`table` as an identifier in a statement. Refuses what would need escaping."""
    if not isinstance(table, str) or not TABLE_SHAPE.match(table):
        raise CatalogueRefusal("the setting's table is not a plain project.dataset.table")
    return f"`{table}`"


def quoted_column(column: str) -> str:
    """`column` as an identifier in a statement. Refuses what would need escaping."""
    if not isinstance(column, str) or not COLUMN_SHAPE.match(column):
        raise CatalogueRefusal("the setting's partition column is not a plain column name")
    return column if column == EXPORT_PARTITION_COLUMN else f"`{column}`"


def _date(parameter: Parameter, value: object) -> datetime.date:
    if not isinstance(value, str) or not _DATE_SHAPE.match(value):
        raise CatalogueRefusal(f"parameter {parameter.name} must be a date written YYYY-MM-DD")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise CatalogueRefusal(f"parameter {parameter.name} is not a date on the calendar") from None


def _checked(parameter: Parameter, value: object, today: datetime.date) -> tuple[object, dict]:
    """The value as the statement's builder sees it, and its BigQuery parameter."""

    def typed(kind: str, text: str) -> dict:
        return {"name": parameter.name, "parameterType": {"type": kind}, "parameterValue": {"value": text}}

    if parameter.kind == KIND_DATE:
        day = _date(parameter, value)
        if day < today - datetime.timedelta(days=MAX_LOOKBACK_DAYS):
            raise CatalogueRefusal(
                f"parameter {parameter.name} reaches back more than {MAX_LOOKBACK_DAYS} days"
            )
        return day, typed(TYPE_DATE, day.isoformat())
    if parameter.kind == KIND_GROUP:
        if not isinstance(value, str) or value not in parameter.choices:
            raise CatalogueRefusal(
                f"parameter {parameter.name} must be one of: {', '.join(parameter.choices)}"
            )
        return value, {}
    if parameter.kind == KIND_COUNT:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TOP_COUNT:
            raise CatalogueRefusal(
                f"parameter {parameter.name} must be a whole number from 1 to {MAX_TOP_COUNT}"
            )
        return value, typed(TYPE_INT64, str(value))
    shape = _VALUE_SHAPES[parameter.kind]
    if not isinstance(value, str) or not shape.match(value):
        raise CatalogueRefusal(f"parameter {parameter.name} is not written as a {parameter.kind} is")
    if parameter.kind == KIND_INVOICE_MONTH:
        try:
            first = datetime.date(int(value[:4]), int(value[4:]), 1)
        except ValueError:
            raise CatalogueRefusal(f"parameter {parameter.name} is not a month on the calendar") from None
        if first < today - datetime.timedelta(days=MAX_LOOKBACK_DAYS):
            raise CatalogueRefusal(
                f"parameter {parameter.name} reaches back more than {MAX_LOOKBACK_DAYS} days"
            )
    return value, typed(TYPE_STRING, value)


def plan(query_name: object, parameters: object, tables: Tables, *, today: datetime.date) -> Plan:
    """The statement for `query_name` with `parameters`, or a `CatalogueRefusal`.

    `today` is the caller's clock, passed in so a test fixes it. Nothing a
    caller wrote is placed in the text: a value is a typed parameter, and a
    grouping is a name looked up in this file.
    """
    if not isinstance(query_name, str) or query_name not in CATALOGUE:
        raise CatalogueRefusal("no query of that name is in the catalogue")
    query = CATALOGUE[query_name]
    if not isinstance(parameters, Mapping):
        raise CatalogueRefusal("parameters must be an object of names and values")
    declared = {parameter.name: parameter for parameter in query.parameters}
    if any(not isinstance(name, str) or name not in declared for name in parameters):
        raise CatalogueRefusal(
            f"{query.name} takes only these parameters: {', '.join(declared)}"
        )
    missing = [p.name for p in query.parameters if p.required and p.name not in parameters]
    if missing:
        raise CatalogueRefusal(f"{query.name} needs these parameters: {', '.join(missing)}")

    values: dict[str, object] = {}
    query_parameters: list[dict] = []
    for parameter in query.parameters:
        if parameter.name not in parameters:
            continue
        value, typed = _checked(parameter, parameters[parameter.name], today)
        values[parameter.name] = value
        if typed:
            query_parameters.append(typed)
    if ("label_key" in values) != ("label_value" in values):
        raise CatalogueRefusal("label_key and label_value go together")
    if "from" in values:
        first, last = values["from"], values["to"]
        if last < first:
            raise CatalogueRefusal("parameter to is before parameter from")
        if (last - first).days > MAX_RANGE_DAYS:
            raise CatalogueRefusal(f"the range is longer than {MAX_RANGE_DAYS} days")
    if any(parameter.kind == KIND_COUNT for parameter in query.parameters) and "count" not in values:
        values["count"] = DEFAULT_TOP_COUNT
        query_parameters.append(
            {"name": "count", "parameterType": {"type": TYPE_INT64}, "parameterValue": {"value": str(DEFAULT_TOP_COUNT)}}
        )

    if query.table == DETAILED_TABLE:
        if tables.detailed is None:
            raise CatalogueRefusal(
                f"{query.name} reads the detailed export, and the install's billingExport.detailedTable is not set"
            )
        table, partition = tables.detailed, tables.detailed_partition_column
    else:
        table, partition = tables.standard, tables.standard_partition_column
    sql = query.text(quoted_table(table), quoted_column(partition), values)
    return Plan(query.name, table, sql, tuple(query_parameters))
