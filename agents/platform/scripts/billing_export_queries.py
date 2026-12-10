#!/usr/bin/env python3
"""Billed spend from the install's own Cloud Billing export, by named query.

The sandbox holds no Google credential and writes no SQL. This helper names a
query from the catalogue below and sends its typed values to the credential
broker, which runs the query on its own identity against the table the
install's billing setting names (`spec.integration.billingExport`), within the
setting's byte limits. `status` says whether this install has the setting; the
answer comes from the broker, since the image is the same on every install.

    billing_export_queries.py status
    billing_export_queries.py list
    billing_export_queries.py run cost_by --param from=2026-11-01 --param to=2026-11-30 --param group=service

Figures are billed cost from the export: cost before credits, credits, and the
net of the two, per currency. They are not list prices.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
import uuid
from typing import Any

BIGQUERY_BASE_URL = "https://bigquery.googleapis.com/bigquery/v2"
JOBS_URL_TEMPLATE = BIGQUERY_BASE_URL + "/projects/{project}/jobs"
RESULTS_URL_TEMPLATE = BIGQUERY_BASE_URL + "/projects/{project}/queries/{job_id}"

# A project no install uses as its job project, and a job id of the broker's
# shape that no request makes: the probe that asks the broker for its setting.
# A broker with a setting answers CODE_WRONG_PROJECT with the job project; one
# without answers CODE_NOT_CONFIGURED. Neither reaches BigQuery.
PROBE_PROJECT = "kube-agents-billing-probe"
PROBE_JOB_ID = "ka_billing_" + "0" * 40

# The broker's codes this helper acts on (billing_export.py holds them).
CODE_NOT_CONFIGURED = "BILLING_EXPORT_NOT_CONFIGURED"
CODE_SETTING_INVALID = "BILLING_EXPORT_SETTING_INVALID"
CODE_WRONG_PROJECT = "BILLING_QUERY_WRONG_PROJECT"
CODE_FAILED = "BILLING_QUERY_FAILED"
KEY_JOB_PROJECT = "jobProject"

# The broker allows a request 100 seconds; the helper waits a little longer for
# its answer, so a deadline cancel arrives as the broker's words and not as a
# broken connection.
QUERY_TIMEOUT_SECONDS = 130.0
PAGE_TIMEOUT_SECONDS = 60.0
PROBE_TIMEOUT_SECONDS = 20.0

# Rows: what one `run` returns at most, the page size it asks for, and the
# smallest page it falls back to when a page is larger than the broker relays.
DEFAULT_MAX_ROWS = 2000
PAGE_ROWS = 500
MIN_PAGE_ROWS = 10
PAGE_SHRINK_FACTOR = 4

# The most rows a catalogue query's statement returns (billing_catalogue.MAX_ROWS;
# test_billing_export_queries.py holds the two equal). A result of that many
# rows may have lost the rest to the statement's LIMIT, and BigQuery reports no
# further page for them. The queries named here are cut at a count the caller
# gave, so a full result there is what was asked for.
QUERY_ROW_LIMIT = 1000
CALLER_COUNTED_QUERIES = frozenset({"top_cost_lines"})

KIND_COUNT = "count"
# ASCII digits only: str.isdigit() admits characters int() refuses.
COUNT_MAX_DIGITS = 4
COUNT_SHAPE = re.compile(rf"^[0-9]{{1,{COUNT_MAX_DIGITS}}}\Z")
FORMAT_JSON = "json"
FORMAT_MARKDOWN = "markdown"
FORMATS = (FORMAT_MARKDOWN, FORMAT_JSON)
JSON_INDENT_SPACES = 2

# BigQuery's REST answer writes a TIMESTAMP as seconds since 1970 in a string
# such as "1.796409013209996E9"; the helper shows it as a UTC time.
TYPE_TIMESTAMP = "TIMESTAMP"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

EXIT_OK = 0
EXIT_ERROR = 2
# `status` on an install with no billing setting: not an error, and not "yes".
EXIT_NOT_CONFIGURED = 3

HTTP_OK = 200

NOT_CONFIGURED_TEXT = (
    "Billing queries are not configured on this install (spec.integration.billingExport is not set). "
    "Billed spend is out of reach here; use list prices and say that they are list prices."
)
FIGURES_NOTE = (
    "Billed figures from the install's Cloud Billing export: cost before credits, credits, and net, per currency. "
    "Not list prices."
)

# The broker's catalogue, by name: what each query is for and the values it
# takes. A copy for `list` and for reading `--param`; the broker's own
# catalogue decides what runs. test_billing_export_queries.py holds this equal
# to billing_catalogue.describe().
CATALOGUE: list[dict[str, Any]] = [
    {
        "name": "cost_by",
        "summary": "Cost over a range of usage dates, grouped by project, service, SKU, location, day or month.",
        "table": "standard",
        "parameters": [
            {
                "name": "from",
                "kind": "date",
                "required": True,
                "help": "first usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "to",
                "kind": "date",
                "required": True,
                "help": "last usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "group",
                "kind": "group",
                "required": True,
                "choices": [
                    "project",
                    "service",
                    "sku",
                    "location",
                    "day",
                    "month"
                ],
                "help": "what to group the cost by"
            },
            {
                "name": "project",
                "kind": "project",
                "required": False,
                "help": "only this project id"
            },
            {
                "name": "service",
                "kind": "name",
                "required": False,
                "help": "only this service, by its description"
            },
            {
                "name": "label_key",
                "kind": "label-key",
                "required": False,
                "help": "only rows with this label; needs label_value"
            },
            {
                "name": "label_value",
                "kind": "label-value",
                "required": False,
                "help": "the value of label_key"
            }
        ]
    },
    {
        "name": "invoice_month_cost_by",
        "summary": "Cost for one invoice month, with the same groupings: the query to set beside an invoice.",
        "table": "standard",
        "parameters": [
            {
                "name": "invoice_month",
                "kind": "invoice-month",
                "required": True,
                "help": "invoice month, YYYYMM"
            },
            {
                "name": "group",
                "kind": "group",
                "required": True,
                "choices": [
                    "project",
                    "service",
                    "sku",
                    "location",
                    "day",
                    "month"
                ],
                "help": "what to group the cost by"
            },
            {
                "name": "project",
                "kind": "project",
                "required": False,
                "help": "only this project id"
            },
            {
                "name": "service",
                "kind": "name",
                "required": False,
                "help": "only this service, by its description"
            },
            {
                "name": "label_key",
                "kind": "label-key",
                "required": False,
                "help": "only rows with this label; needs label_value"
            },
            {
                "name": "label_value",
                "kind": "label-value",
                "required": False,
                "help": "the value of label_key"
            }
        ]
    },
    {
        "name": "credits_by_type",
        "summary": "Credits over a range of usage dates by type (discounts, commitments, promotions), beside cost and net.",
        "table": "standard",
        "parameters": [
            {
                "name": "from",
                "kind": "date",
                "required": True,
                "help": "first usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "to",
                "kind": "date",
                "required": True,
                "help": "last usage date, YYYY-MM-DD (Pacific time)"
            }
        ]
    },
    {
        "name": "invoice_month_credits_by_type",
        "summary": "Credits for one invoice month by type, beside cost and net.",
        "table": "standard",
        "parameters": [
            {
                "name": "invoice_month",
                "kind": "invoice-month",
                "required": True,
                "help": "invoice month, YYYYMM"
            }
        ]
    },
    {
        "name": "gke_cost_by",
        "summary": "GKE cost by cluster, namespace or workload, per project, from the labels GKE cost allocation writes.",
        "table": "detailed",
        "parameters": [
            {
                "name": "from",
                "kind": "date",
                "required": True,
                "help": "first usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "to",
                "kind": "date",
                "required": True,
                "help": "last usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "group",
                "kind": "group",
                "required": True,
                "choices": [
                    "cluster",
                    "namespace",
                    "workload"
                ],
                "help": "cluster, namespace or workload"
            },
            {
                "name": "cluster",
                "kind": "kubernetes-name",
                "required": False,
                "help": "only this cluster"
            }
        ]
    },
    {
        "name": "gke_workload_cost",
        "summary": "The cost of one named GKE workload, by day and SKU, with its project and cluster location.",
        "table": "detailed",
        "parameters": [
            {
                "name": "from",
                "kind": "date",
                "required": True,
                "help": "first usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "to",
                "kind": "date",
                "required": True,
                "help": "last usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "cluster",
                "kind": "kubernetes-name",
                "required": True,
                "help": "the workload's cluster"
            },
            {
                "name": "namespace",
                "kind": "kubernetes-name",
                "required": True,
                "help": "the workload's namespace"
            },
            {
                "name": "workload",
                "kind": "kubernetes-name",
                "required": True,
                "help": "the workload's name"
            }
        ]
    },
    {
        "name": "top_cost_lines",
        "summary": "The largest cost lines over a range of usage dates, by project, service and SKU.",
        "table": "standard",
        "parameters": [
            {
                "name": "from",
                "kind": "date",
                "required": True,
                "help": "first usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "to",
                "kind": "date",
                "required": True,
                "help": "last usage date, YYYY-MM-DD (Pacific time)"
            },
            {
                "name": "count",
                "kind": "count",
                "required": False,
                "help": "how many lines, up to 100"
            }
        ]
    }
]


class HelperError(Exception):
    """A failure the helper reports in one line."""


def _catalogue() -> list[dict[str, Any]]:
    return CATALOGUE


def _query_named(name: str) -> dict[str, Any]:
    for query in _catalogue():
        if query["name"] == name:
            return query
    names = ", ".join(query["name"] for query in _catalogue())
    raise HelperError(f"no query named {name!r} is in the catalogue; the queries are: {names}")


def parse_parameters(query: dict[str, Any], pairs: list[str]) -> dict[str, Any]:
    """`name=value` pairs as the request's parameters; a count becomes a whole number."""
    kinds = {parameter["name"]: parameter["kind"] for parameter in query["parameters"]}
    parameters: dict[str, Any] = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not separator or name not in kinds:
            raise HelperError(f"{query['name']} takes these parameters as name=value: {', '.join(kinds)}")
        if kinds[name] == KIND_COUNT:
            if not COUNT_SHAPE.match(value):
                raise HelperError(f"parameter {name} must be a whole number of at most {COUNT_MAX_DIGITS} digits")
            parameters[name] = int(value)
        else:
            parameters[name] = value
    missing = [p["name"] for p in query["parameters"] if p["required"] and p["name"] not in parameters]
    if missing:
        raise HelperError(f"{query['name']} needs these parameters: {', '.join(missing)}")
    return parameters


def _body(response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {}


def _refusal(response) -> str:
    body = _body(response)
    code = body.get("code") or f"HTTP {response.status_code}"
    return f"{code}: {body.get('message') or body.get('error') or 'the broker gave no reason'}"


def probe(session) -> tuple[bool, str]:
    """(configured, the job project or the reason it is not), asked of the broker."""
    response = session.get(
        RESULTS_URL_TEMPLATE.format(project=PROBE_PROJECT, job_id=PROBE_JOB_ID), timeout=PROBE_TIMEOUT_SECONDS
    )
    body = _body(response)
    code = body.get("code")
    if code == CODE_WRONG_PROJECT and isinstance(body.get(KEY_JOB_PROJECT), str):
        return True, body[KEY_JOB_PROJECT]
    if code == CODE_NOT_CONFIGURED:
        return False, NOT_CONFIGURED_TEXT
    if code == CODE_SETTING_INVALID:
        return False, f"The install's billing setting is not usable. {_refusal(response)}"
    raise HelperError(f"the broker did not say whether billing queries are configured. {_refusal(response)}")


def _post_query(session, project: str, request: dict[str, Any]):
    """The query request, asked once more with the same request id if the connection breaks.

    The same request id names the same job, so the second ask finds the job
    the first one made and no second job runs. A refusal, a timeout the broker
    reports, or a second broken connection is not asked again.
    """
    url = JOBS_URL_TEMPLATE.format(project=project)
    try:
        return session.post(url, json=request, timeout=QUERY_TIMEOUT_SECONDS)
    except _connection_errors():
        return session.post(url, json=request, timeout=QUERY_TIMEOUT_SECONDS)


def _connection_errors() -> tuple[type[BaseException], ...]:
    try:
        import requests
    except ImportError:
        return (ConnectionError, TimeoutError)
    return (requests.ConnectionError, requests.Timeout, ConnectionError, TimeoutError)


def _page(session, project: str, job_id: str, token: str | None, rows: int):
    params = {"maxResults": str(rows)}
    if token:
        params["pageToken"] = token
    return session.get(
        RESULTS_URL_TEMPLATE.format(project=project, job_id=job_id), params=params, timeout=PAGE_TIMEOUT_SECONDS
    )


def run_query(session, project: str, name: str, parameters: dict[str, Any], *, max_rows: int, request_id: str | None = None) -> dict[str, Any]:
    """Run one query and read its rows, up to `max_rows`. The query runs once."""
    request = {"queryName": name, "parameters": parameters, "requestId": request_id or uuid.uuid4().hex}
    response = _post_query(session, project, request)
    if response.status_code != HTTP_OK:
        raise HelperError(_refusal(response))
    first = _body(response)
    job_id = first.get("jobId")
    if not isinstance(job_id, str):
        raise HelperError("the broker's answer names no job")
    result: dict[str, Any] = {
        "query": name,
        "parameters": parameters,
        "jobId": job_id,
        "bytesBilled": first.get("bytesBilled"),
        "columns": first.get("columns") or [],
        "rows": list(first.get("rows") or []),
        "totalRows": first.get("totalRows"),
        "note": FIGURES_NOTE,
    }
    token = first.get("pageToken")
    more = bool(first.get("moreRows"))
    page_rows = PAGE_ROWS
    while more and len(result["rows"]) < max_rows:
        response = _page(session, project, job_id, token, min(page_rows, max_rows - len(result["rows"])))
        body = _body(response)
        if response.status_code != HTTP_OK:
            if body.get("code") == CODE_FAILED and page_rows > MIN_PAGE_ROWS:
                # A page larger than the broker relays: the same page, with fewer rows.
                page_rows = max(MIN_PAGE_ROWS, page_rows // PAGE_SHRINK_FACTOR)
                continue
            raise HelperError(f"the rows of job {job_id} could not all be read. {_refusal(response)}")
        result["columns"] = result["columns"] or body.get("columns") or []
        result["totalRows"] = result["totalRows"] or body.get("totalRows")
        result["rows"].extend(body.get("rows") or [])
        token = body.get("pageToken")
        more = bool(body.get("moreRows"))
    # A first page is never the whole unless the broker said no rows remain,
    # and rows dropped here are missing from the result as well.
    result["rowLimitReached"] = name not in CALLER_COUNTED_QUERIES and len(result["rows"]) >= QUERY_ROW_LIMIT
    result["complete"] = not more and len(result["rows"]) <= max_rows and not result["rowLimitReached"]
    result["rows"] = _readable_rows(result["columns"], result["rows"][:max_rows])
    return result


def _readable_rows(columns: list[Any], rows: list[Any]) -> list[Any]:
    """The rows with each TIMESTAMP cell written as a UTC time."""
    stamps = [i for i, column in enumerate(columns) if isinstance(column, dict) and column.get("type") == TYPE_TIMESTAMP]
    if not stamps:
        return rows
    readable = []
    for row in rows:
        row = list(row) if isinstance(row, list) else row
        if isinstance(row, list):
            for i in stamps:
                if i < len(row):
                    row[i] = _utc_time(row[i])
        readable.append(row)
    return readable


def _utc_time(cell: Any) -> Any:
    try:
        moment = datetime.datetime.fromtimestamp(float(cell), tz=datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return cell
    return moment.strftime(TIMESTAMP_FORMAT)


def render_markdown(result: dict[str, Any]) -> str:
    names = [str(column.get("name")) for column in result["columns"]]
    lines = [f"**{result['query']}** ({', '.join(f'{k}={v}' for k, v in result['parameters'].items())})", ""]
    if names:
        lines.append("| " + " | ".join(names) + " |")
        lines.append("| " + " | ".join("---" for _ in names) + " |")
        for row in result["rows"]:
            lines.append("| " + " | ".join("" if cell is None else str(cell) for cell in row) + " |")
        lines.append("")
    shown, total = len(result["rows"]), result.get("totalRows")
    if result["complete"]:
        lines.append(f"{shown} row(s), all of the result.")
    elif result.get("rowLimitReached"):
        lines.append(
            f"{shown} row(s), and a query returns at most {QUERY_ROW_LIMIT}: the result is NOT complete; "
            "do not total it. Ask for a shorter range or a coarser grouping."
        )
    else:
        lines.append(f"{shown} of {total or 'more'} row(s): the result is NOT complete; do not total it.")
    lines.append(result["note"])
    return "\n".join(lines)


def render_list() -> str:
    lines = []
    for query in _catalogue():
        lines.append(f"{query['name']}: {query['summary']}")
        for parameter in query["parameters"]:
            need = "required" if parameter["required"] else "optional"
            choices = f" (one of: {', '.join(parameter['choices'])})" if parameter.get("choices") else ""
            lines.append(f"  --param {parameter['name']}=...  {need}: {parameter['help']}{choices}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="whether this install has billing queries configured")
    commands.add_parser("list", help="the queries and the values each takes")
    run = commands.add_parser("run", help="run one query and print its rows")
    run.add_argument("query")
    run.add_argument("--param", action="append", default=[], metavar="NAME=VALUE")
    run.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS)
    run.add_argument("--format", choices=FORMATS, default=FORMAT_MARKDOWN)
    return parser


def main(argv: list[str] | None = None, session=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "list":
        print(render_list())
        return EXIT_OK
    try:
        if args.command == "run":
            # Before the broker is asked: a misspelt query or value costs no call.
            query = _query_named(args.query)
            parameters = parse_parameters(query, args.param)
            if args.max_rows < 1:
                raise HelperError("--max-rows must be at least 1")
        if session is None:
            import credential_proxy_client

            session = credential_proxy_client.ApiSession()
        configured, detail = probe(session)
        if args.command == "status":
            print(f"Billing queries are configured on this install (job project {detail})." if configured else detail)
            return EXIT_OK if configured else EXIT_NOT_CONFIGURED
        if not configured:
            print(detail, file=sys.stderr)
            return EXIT_NOT_CONFIGURED
        result = run_query(session, detail, args.query, parameters, max_rows=args.max_rows)
    except HelperError as error:
        print(f"billing_export_queries: {error}", file=sys.stderr)
        return EXIT_ERROR
    except _connection_errors() as error:
        print(f"billing_export_queries: the credential broker did not answer ({type(error).__name__})", file=sys.stderr)
        return EXIT_ERROR
    if args.format == FORMAT_JSON:
        print(json.dumps(result, indent=JSON_INDENT_SPACES))
    else:
        print(render_markdown(result))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
