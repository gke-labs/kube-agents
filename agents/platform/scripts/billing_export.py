#!/usr/bin/env python3
"""The broker's run of one catalogue query on an install's billing export.

docs/designs/billing-export-queries.md is the design. A caller names a query
and gives typed values; this module does the rest, and nothing here forwards a
caller's request:

1. `billing_catalogue.plan` checks the name and the values and returns the
   statement.
2. The day's billed bytes are read from BigQuery's own list of the identity's
   jobs and held to the setting's daily budget.
3. The job is sent as a dry run, and the answer is checked: one `SELECT`, on
   the setting's table and its listed sources and nothing else, with an
   estimate inside the per-query limit.
4. The same job is created, under an id made from the request and the
   install's own identifier.
5. The broker waits for it and answers with the first page. It asks BigQuery
   to cancel the job at the deadline, and when a wait gets no answer or an
   error.

The results route reads later pages of a job this module made, after checking
that it is one.

The module makes no network call of its own. The broker hands it `call`, which
sends one request on the broker's credential, so every step is testable
against a stand-in.

Stdlib only.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus

import billing_catalogue

# Where the operator mounts the billing setting, when the install has one.
SETTING_FILE_ENV = "CREDENTIAL_PROXY_BILLING_EXPORT_FILE"
# A setting is a handful of names and two numbers.
SETTING_MAX_BYTES = 64 * 1024

BIGQUERY_HOST = "bigquery.googleapis.com"
BIGQUERY_API = "bigquery/v2"

# The whole sequence for one request, inside the relay's own deadline and the
# helper's patience; what each call may take is what is left of it.
REQUEST_DEADLINE_S = 100.0
# The least time worth starting a call with.
MIN_CALL_S = 2.0
# How long one wait on BigQuery may hold before the broker asks again.
WAIT_SLICE_S = 20.0
# What a cancel may take once the deadline has passed.
CANCEL_DEADLINE_S = 10.0
# BigQuery's own timeout for the job, a little past the broker's patience, so a
# job the broker failed to cancel still stops.
JOB_TIMEOUT_MS = 180_000

# Rows in the first page and the most a later page may ask for.
FIRST_PAGE_ROWS = 500
MAX_PAGE_ROWS = 1000

# A job older than this is not read: an old id cannot return old rows as new.
JOB_MAX_AGE_S = 900.0

# Queries in flight in one broker pod. Each holds a handler for up to the
# whole deadline.
IN_FLIGHT_LIMIT = 2

# How long the day's total is kept before BigQuery is asked again, and the
# most pages of the job list one read follows.
DAILY_TOTAL_TTL_S = 30.0
JOB_LIST_PAGE_SIZE = 1000
JOB_LIST_MAX_PAGES = 20
# The key of a job list answer that names the locations BigQuery skipped.
KEY_UNREACHABLE = "unreachable"

# The job id, and what marks a job as this install's broker's.
JOB_ID_PREFIX = "ka_billing_"
JOB_ID_DIGEST_CHARS = 40
JOB_ID_SHAPE = re.compile(rf"^{JOB_ID_PREFIX}[0-9a-f]{{{JOB_ID_DIGEST_CHARS}}}\Z")
LABEL_OWNER = "kube-agents"
LABEL_OWNER_VALUE = "billing-export"
LABEL_INSTALL = "kube-agents-install"
LABEL_QUERY = "kube-agents-query"
LABEL_VALUE_CHARS = 40

# The caller's request: its three keys and their shapes.
KEY_QUERY_NAME = "queryName"
KEY_PARAMETERS = "parameters"
KEY_REQUEST_ID = "requestId"
REQUEST_KEYS = frozenset({KEY_QUERY_NAME, KEY_PARAMETERS, KEY_REQUEST_ID})
REQUEST_ID_SHAPE = re.compile(r"^[A-Za-z0-9_-]{16,64}\Z")
QUERY_NAME_SHAPE = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")
PARAMETER_NAME_SHAPE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
MAX_PARAMETERS = 16
MAX_PARAMETER_CHARS = 256

# The results route's query keys.
RESULTS_PAGE_TOKEN = "pageToken"
RESULTS_MAX_RESULTS = "maxResults"
RESULTS_QUERY_KEYS = frozenset({RESULTS_PAGE_TOKEN, RESULTS_MAX_RESULTS})
PAGE_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_=+/-]{1,2048}\Z")
# ASCII digits only, and few enough that int() takes them: str.isdigit() admits
# characters int() refuses.
ROW_COUNT_SHAPE = re.compile(r"^[0-9]{1,4}\Z")
# A BigQuery location, as the CRD and the chart schema hold it.
LOCATION_SHAPE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{1,31}\Z")

# What BigQuery's dry run must say.
STATEMENT_SELECT = "SELECT"
# The dry run's lists of what a statement reads or calls. Two are compared with
# the setting, two must be empty, and so must any other list under the prefix:
# one BigQuery adds later names something this check has not been taught.
REFERENCE_LIST_PREFIX = "referenced"
REFERENCE_LISTS_COMPARED = frozenset({"referencedTables", "referencedLogicalViews"})
REFERENCE_LISTS_EMPTY = ("referencedRoutines", "referencedPropertyGraphs")
MESSAGE_FAILED_CANCELLED = "; the job was asked to stop"
ACCURACY_PRECISE = "PRECISE"
ACCURACY_LOWER_BOUND = "LOWER_BOUND"

# Codes a caller reads. None is retried by the helper's transport, which resends
# only the broker's own busy answers.
CODE_NOT_CONFIGURED = "BILLING_EXPORT_NOT_CONFIGURED"
CODE_REFUSED = "BILLING_QUERY_REFUSED"
# A path that names a project other than the setting's job project. The answer
# carries the job project under KEY_JOB_PROJECT, which is how the helper learns it.
CODE_WRONG_PROJECT = "BILLING_QUERY_WRONG_PROJECT"
KEY_JOB_PROJECT = "jobProject"
CODE_DRY_RUN_REFUSED = "BILLING_QUERY_DRY_RUN_REFUSED"
CODE_OVER_QUERY_LIMIT = "BILLING_QUERY_OVER_BYTE_LIMIT"
CODE_DAILY_BUDGET = "BILLING_DAILY_BUDGET_REACHED"
CODE_IN_FLIGHT = "BILLING_QUERIES_IN_FLIGHT"
CODE_TIMED_OUT = "BILLING_QUERY_TIMED_OUT"
CODE_FAILED = "BILLING_QUERY_FAILED"
CODE_PERMISSION = "BILLING_EXPORT_PERMISSION_DENIED"
CODE_NOT_A_BROKER_JOB = "BILLING_JOB_NOT_THE_BROKERS"
CODE_UPSTREAM = "UPSTREAM_UNAVAILABLE"

RULE_NOT_CONFIGURED = "gcp.api.bigquery.billing-export-not-configured"

# The two roles the setting's identity needs, as the refusal names them.
ROLE_JOBS = "the job role (bigquery.jobs.create) on the job project"
MESSAGE_NO_ANSWER = "BigQuery did not answer the broker"
MESSAGE_JOB_LIST_INCOMPLETE = (
    "BigQuery's list of the broker's jobs skipped a location it could not reach, so the day's total is not known; "
    "no job was created"
)
MESSAGE_NO_ANSWER_CANCELLED = (
    "BigQuery did not answer the broker while the query ran; the job was asked to stop and BigQuery may still bill it"
)
ROLE_READ = "the read role on the dataset of the setting's table"
PERMISSION_JOBS_CREATE = "bigquery.jobs.create"

_SECONDS_PER_MS = 0.001
_MS_PER_SECOND = 1000


class BillingSettingError(ValueError):
    """The billing setting file is not one the broker runs queries from."""


class UpstreamFailure(Exception):
    """A call to BigQuery that got no answer. `timed_out` says which kind."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out
        # Set once a job exists and the broker has asked BigQuery to stop it.
        self.cancel_requested = False


class JobListIncomplete(UpstreamFailure):
    """BigQuery answered the job list and said it skipped a location."""


class JobListDenied(Exception):
    """BigQuery refused the identity the list of its own jobs. Carries the answer."""

    def __init__(self, answer: "Response") -> None:
        super().__init__("the job list was refused")
        self.answer = answer


class TooManyInFlight(Exception):
    """The pod already runs as many billing queries as it may."""


@dataclass(frozen=True)
class Response:
    """One answer from BigQuery: the status, the parsed body, and whether it was cut at the cap."""

    status: int
    body: object = None
    over_cap: bool = False


# (method, path under the API, query, JSON body or None, seconds allowed) -> Response.
# Raises UpstreamFailure when no answer came.
Call = Callable[[str, str, Mapping[str, str], object, float], Response]


@dataclass(frozen=True)
class Table:
    table: str
    view_sources: tuple[str, ...] = ()
    partition_column: str = billing_catalogue.EXPORT_PARTITION_COLUMN


@dataclass(frozen=True)
class Setting:
    """The install's billing setting, as the operator rendered it."""

    install_id: str
    job_project: str
    location: str
    standard: Table
    detailed: Table | None
    max_bytes_per_query: int
    max_bytes_per_day: int

    @property
    def tables(self) -> billing_catalogue.Tables:
        return billing_catalogue.Tables(
            standard=self.standard.table,
            standard_partition_column=self.standard.partition_column,
            detailed=self.detailed.table if self.detailed else None,
            detailed_partition_column=(
                self.detailed.partition_column if self.detailed else billing_catalogue.EXPORT_PARTITION_COLUMN
            ),
        )

    def table_named(self, name: str) -> Table:
        if self.detailed is not None and name == self.detailed.table:
            return self.detailed
        return self.standard


@dataclass
class Outcome:
    """What the broker answers, and what its audit lines say."""

    status: int
    payload: dict
    code: str = ""
    # One line per step taken, for the log under the request's verdict.
    steps: list[str] = field(default_factory=list)
    job_id: str = ""
    bytes_billed: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == HTTPStatus.OK


def _table_of(value: object, where: str) -> Table:
    if not isinstance(value, Mapping):
        raise BillingSettingError(f"{where} must be an object")
    table = value.get("table")
    if not isinstance(table, str) or not billing_catalogue.TABLE_SHAPE.match(table):
        raise BillingSettingError(f"{where}.table is not a plain project.dataset.table")
    sources = value.get("viewSources", [])
    if not isinstance(sources, list) or any(
        not isinstance(s, str) or not billing_catalogue.TABLE_SHAPE.match(s) for s in sources
    ):
        raise BillingSettingError(f"{where}.viewSources must list plain project.dataset.table names")
    column = value.get("partitionColumn", billing_catalogue.EXPORT_PARTITION_COLUMN)
    if not isinstance(column, str) or not billing_catalogue.COLUMN_SHAPE.match(column):
        raise BillingSettingError(f"{where}.partitionColumn is not a plain column name")
    return Table(table, tuple(sources), column)


def _positive_int(document: Mapping, key: str) -> int:
    value = document.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BillingSettingError(f"{key} must be a positive whole number of bytes")
    return value


def parse_setting(document: object) -> Setting:
    """The setting in `document`, or a `BillingSettingError` that names what is wrong."""
    if not isinstance(document, Mapping):
        raise BillingSettingError("the billing setting must be a JSON object")
    install_id = document.get("installId")
    if not isinstance(install_id, str):
        raise BillingSettingError("installId must be a string")
    job_project = document.get("jobProject")
    if not isinstance(job_project, str) or not billing_catalogue._VALUE_SHAPES[
        billing_catalogue.KIND_PROJECT
    ].match(job_project):
        raise BillingSettingError("jobProject is not a project id")
    location = document.get("location")
    if not isinstance(location, str) or not LOCATION_SHAPE.match(location):
        raise BillingSettingError("location is not a BigQuery location")
    per_query = _positive_int(document, "maxBytesBilledPerQuery")
    per_day = _positive_int(document, "maxBytesBilledPerDay")
    if per_day < per_query:
        raise BillingSettingError("maxBytesBilledPerDay is below maxBytesBilledPerQuery")
    detailed = document.get("detailedTable")
    return Setting(
        install_id=install_id,
        job_project=job_project,
        location=location,
        standard=_table_of(document.get("standardTable"), "standardTable"),
        detailed=None if detailed is None else _table_of(detailed, "detailedTable"),
        max_bytes_per_query=per_query,
        max_bytes_per_day=per_day,
    )


def load_setting(path: str) -> Setting:
    """The setting in the file at `path`. Read once, at start; the pod rolls when it changes."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(SETTING_MAX_BYTES + 1)
    except OSError as exc:
        raise BillingSettingError(f"cannot read the billing setting: {type(exc).__name__}") from None
    if len(raw) > SETTING_MAX_BYTES:
        raise BillingSettingError("the billing setting file is larger than a setting")
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        raise BillingSettingError("the billing setting file is not JSON") from None
    return parse_setting(document)


def setting_from_env(environ: Mapping[str, str] | None = None) -> Setting | None:
    """The install's billing setting, or None when the install has none.

    The operator sets the variable only beside the file, so an unset variable
    is "no billing queries". A file that is named and cannot be read raises:
    a broker that starts without a setting it was given would refuse every
    query with a message that says the install set none.
    """
    path = (os.environ if environ is None else environ).get(SETTING_FILE_ENV, "")
    return load_setting(path) if path else None


def check_request_body(body: object) -> str | None:
    """What is wrong with a caller's query request, or None. Never repeats the caller's text.

    The shape only: three keys, a name, a request id, and a flat object of
    short values. Whether the name is a query and the values fit it is the
    catalogue's to say.
    """
    if not isinstance(body, dict):
        return "the body must be a JSON object"
    if set(body) != REQUEST_KEYS:
        return f"the body takes exactly these keys: {', '.join(sorted(REQUEST_KEYS))}"
    name, parameters, request_id = body[KEY_QUERY_NAME], body[KEY_PARAMETERS], body[KEY_REQUEST_ID]
    if not isinstance(name, str) or not QUERY_NAME_SHAPE.match(name):
        return f"{KEY_QUERY_NAME} must be the name of a catalogue query"
    if not isinstance(request_id, str) or not REQUEST_ID_SHAPE.match(request_id):
        return f"{KEY_REQUEST_ID} must be 16 to 64 letters, digits, hyphens or underscores"
    if not isinstance(parameters, dict) or len(parameters) > MAX_PARAMETERS:
        return f"{KEY_PARAMETERS} must be an object of at most {MAX_PARAMETERS} values"
    for key, value in parameters.items():
        if not isinstance(key, str) or not PARAMETER_NAME_SHAPE.match(key):
            return f"a name in {KEY_PARAMETERS} is not a parameter name"
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return f"a value in {KEY_PARAMETERS} must be a string or a whole number"
        if isinstance(value, str) and len(value) > MAX_PARAMETER_CHARS:
            return f"a value in {KEY_PARAMETERS} is longer than {MAX_PARAMETER_CHARS} characters"
    return None


def check_results_query(query: Mapping[str, list[str]]) -> str | None:
    """What is wrong with the results route's query string, as parsed, or None."""
    if set(query) - RESULTS_QUERY_KEYS:
        return f"the route takes only these query keys: {', '.join(sorted(RESULTS_QUERY_KEYS))}"
    if any(len(values) != 1 for values in query.values()):
        return "a query key is given more than once"
    token = query.get(RESULTS_PAGE_TOKEN)
    if token is not None and not PAGE_TOKEN_SHAPE.match(token[0]):
        return f"{RESULTS_PAGE_TOKEN} is not a page token"
    rows = query.get(RESULTS_MAX_RESULTS)
    if rows is not None and not (ROW_COUNT_SHAPE.match(rows[0]) and 1 <= int(rows[0]) <= MAX_PAGE_ROWS):
        return f"{RESULTS_MAX_RESULTS} must be a whole number from 1 to {MAX_PAGE_ROWS}"
    return None


def _digest(*parts: str) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        encoded = part.encode()
        hasher.update(str(len(encoded)).encode() + b":" + encoded)
    return hasher.hexdigest()


def job_id_for(setting: Setting, request_id: str, query_name: str, parameters: Mapping) -> str:
    """The job id of one request: a digest another identity cannot work out.

    It covers the install's own identifier (the PlatformAgent's UID, rendered
    into the policy file) and the caller's random request id, so an identity
    allowed to create jobs in the job project cannot take the id first. The same request gives the same id, so
    a resent request finds the job the first one made.
    """
    canonical = json.dumps(parameters, sort_keys=True, separators=(",", ":"))
    return JOB_ID_PREFIX + _digest(setting.install_id, request_id, query_name, canonical)[:JOB_ID_DIGEST_CHARS]


def install_label(setting: Setting) -> str:
    return _digest("install", setting.install_id)[:LABEL_VALUE_CHARS]


def job_labels(setting: Setting, query_name: str) -> dict[str, str]:
    return {LABEL_OWNER: LABEL_OWNER_VALUE, LABEL_INSTALL: install_label(setting), LABEL_QUERY: query_name}


def job_configuration(setting: Setting, plan: billing_catalogue.Plan, *, dry_run: bool) -> dict:
    """The job the broker sends: the catalogue's text and nothing a caller chose but typed values."""
    return {
        "dryRun": dry_run,
        "jobTimeoutMs": str(JOB_TIMEOUT_MS),
        "labels": job_labels(setting, plan.query_name),
        "query": {
            "query": plan.sql,
            "useLegacySql": False,
            "parameterMode": "NAMED",
            "queryParameters": list(plan.query_parameters),
            "maximumBytesBilled": str(setting.max_bytes_per_query),
            "priority": "INTERACTIVE",
            "useQueryCache": True,
        },
    }


def _table_name(reference: object) -> str:
    if not isinstance(reference, Mapping):
        return ""
    return ".".join(str(reference.get(key, "")) for key in ("projectId", "datasetId", "tableId"))


def dry_run_problem(setting: Setting, plan: billing_catalogue.Plan, answer: object) -> tuple[str, str] | None:
    """Why the dry run's answer does not let the job run, as (code, message), or None.

    The statement must be one `SELECT`. What it reads must be the setting's
    table and the sources the setting lists for it, and nothing else: no other
    table or view, no routine, no property graph, no reference list this
    check does not know. A byte estimate BigQuery
    calls precise or a lower bound must fit the per-query limit; an upper
    bound or an unknown one is left to the job's own limit.
    """
    statistics = answer.get("statistics") if isinstance(answer, Mapping) else None
    query = statistics.get("query") if isinstance(statistics, Mapping) else None
    if not isinstance(query, Mapping):
        return CODE_DRY_RUN_REFUSED, "BigQuery's dry run answered without query statistics"
    if query.get("statementType") != STATEMENT_SELECT:
        return CODE_DRY_RUN_REFUSED, "BigQuery does not classify the catalogue's statement as one SELECT"
    table = setting.table_named(plan.table)
    allowed = {table.table, *table.view_sources}
    read = {_table_name(reference) for reference in query.get("referencedTables") or []}
    if not read or not read <= allowed:
        return (
            CODE_DRY_RUN_REFUSED,
            "the statement reads a table that is neither the setting's table nor one of its viewSources; "
            "a view that reads another table must list it in billingExport viewSources",
        )
    views = {_table_name(reference) for reference in query.get("referencedLogicalViews") or []}
    if not views <= {table.table}:
        return CODE_DRY_RUN_REFUSED, "the statement reads a view the setting does not name"
    for key in REFERENCE_LISTS_EMPTY:
        if query.get(key):
            return CODE_DRY_RUN_REFUSED, "the statement calls a routine or a property graph"
    for key, value in query.items():
        if isinstance(key, str) and key.startswith(REFERENCE_LIST_PREFIX) and key not in REFERENCE_LISTS_COMPARED and value:
            return CODE_DRY_RUN_REFUSED, "the statement refers to something the broker does not know how to check"
    try:
        estimate = int(statistics.get("totalBytesProcessed", query.get("totalBytesProcessed", 0)))
    except (TypeError, ValueError):
        return CODE_DRY_RUN_REFUSED, "BigQuery's dry run gave no byte estimate"
    accuracy = query.get("totalBytesProcessedAccuracy", ACCURACY_PRECISE)
    if accuracy in (ACCURACY_PRECISE, ACCURACY_LOWER_BOUND) and estimate > setting.max_bytes_per_query:
        return (
            CODE_OVER_QUERY_LIMIT,
            "the query would read more than billingExport.maxBytesBilledPerQuery allows; narrow the range",
        )
    return None


def _error_message(body: object) -> str:
    error = body.get("error") if isinstance(body, Mapping) else None
    message = error.get("message") if isinstance(error, Mapping) else None
    return message if isinstance(message, str) else ""


def permission_note(message: str) -> str:
    """Which of the two roles a BigQuery permission error points at."""
    return ROLE_JOBS if PERMISSION_JOBS_CREATE in message else ROLE_READ


class InFlight:
    """How many billing queries this pod runs at once."""

    def __init__(self, limit: int = IN_FLIGHT_LIMIT) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._running = 0

    @contextmanager
    def slot(self):
        with self._lock:
            if self._running >= self._limit:
                raise TooManyInFlight()
            self._running += 1
        try:
            yield
        finally:
            with self._lock:
                self._running -= 1


class DailyTotal:
    """The bytes the identity's jobs were billed today, read from BigQuery and kept a short time.

    BigQuery's list of the identity's own jobs is the count, so it holds across
    the broker's pods and across restarts. The day is the UTC day.
    """

    def __init__(self, ttl_s: float = DAILY_TOTAL_TTL_S, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._read_at: float | None = None
        self._day: datetime.date | None = None
        self._total = 0

    def forget(self) -> None:
        """After a job ran: the next request reads the list again."""
        with self._lock:
            self._read_at = None

    def read(self, setting: Setting, call: Call, now: datetime.datetime, deadline_s: float) -> int:
        with self._lock:
            fresh = (
                self._read_at is not None
                and self._day == now.date()
                and self._clock() - self._read_at < self._ttl_s
            )
            if fresh:
                return self._total
        start = datetime.datetime.combine(now.date(), datetime.time(), tzinfo=datetime.timezone.utc)
        query = {
            "allUsers": "false",
            "minCreationTime": str(int(start.timestamp() * _MS_PER_SECOND)),
            "projection": "full",
            "maxResults": str(JOB_LIST_PAGE_SIZE),
        }
        total = 0
        for _ in range(JOB_LIST_MAX_PAGES):
            answer = call("GET", f"projects/{setting.job_project}/jobs", query, None, deadline_s)
            if answer.status == HTTPStatus.FORBIDDEN:
                raise JobListDenied(answer)
            if answer.status != HTTPStatus.OK or not isinstance(answer.body, Mapping):
                raise UpstreamFailure("BigQuery did not list the identity's jobs")
            if answer.body.get(KEY_UNREACHABLE):
                # A location BigQuery could not reach: its jobs are missing
                # from the list, and a missing job reads as nothing billed.
                raise JobListIncomplete("BigQuery could not list the jobs of every location")
            for job in answer.body.get("jobs") or []:
                statistics = job.get("statistics") if isinstance(job, Mapping) else None
                billed = (statistics.get("query") or {}).get("totalBytesBilled") if isinstance(statistics, Mapping) else None
                try:
                    total += int(billed or 0)
                except (TypeError, ValueError):
                    continue
            token = answer.body.get("nextPageToken")
            if not token:
                break
            query = {**query, "pageToken": str(token)}
        else:
            # More jobs today than the read follows: count what a full read
            # could not have been below, and refuse on it.
            total = max(total, setting.max_bytes_per_day)
        with self._lock:
            self._read_at, self._day, self._total = self._clock(), now.date(), total
        return total


class Runner:
    """Runs one request's sequence. One per broker process; `call` is given per request."""

    def __init__(
        self,
        setting: Setting,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
        in_flight: InFlight | None = None,
        daily_total: DailyTotal | None = None,
    ) -> None:
        self.setting = setting
        self._clock = clock
        self._now = now
        self._in_flight = in_flight or InFlight()
        self._daily_total = daily_total or DailyTotal(clock=clock)

    # ---- the query route -------------------------------------------------

    def run_query(self, body: Mapping, call: Call) -> Outcome:
        """Answer one checked request body. Never raises."""
        setting = self.setting
        try:
            plan = billing_catalogue.plan(
                body[KEY_QUERY_NAME], body[KEY_PARAMETERS], setting.tables, today=self._now().date()
            )
        except billing_catalogue.CatalogueRefusal as refusal:
            return self._refused(HTTPStatus.BAD_REQUEST, CODE_REFUSED, str(refusal), [])
        job_id = job_id_for(setting, body[KEY_REQUEST_ID], plan.query_name, body[KEY_PARAMETERS])
        steps = [f"query={plan.query_name} job={job_id}"]
        try:
            with self._in_flight.slot():
                return self._sequence(plan, job_id, call, steps)
        except TooManyInFlight:
            return self._refused(
                HTTPStatus.TOO_MANY_REQUESTS,
                CODE_IN_FLIGHT,
                "the broker already runs as many billing queries as it may at once; ask again when one has finished",
                steps,
            )
        except JobListDenied as denied:
            # The first BigQuery call of a query whose daily total is not cached.
            # An identity that may create jobs may list its own, so a refusal
            # here is the job role or the API.
            steps.append("job list denied")
            return self._refused(
                HTTPStatus.FORBIDDEN,
                CODE_PERMISSION,
                f"BigQuery refused the broker's identity the list of its own jobs; it is missing {ROLE_JOBS}, "
                "or the BigQuery API is not enabled there. "
                f"BigQuery said: {_error_message(denied.answer.body) or 'permission denied'}",
                steps,
                job_id=job_id,
            )
        except JobListIncomplete:
            steps.append("job list skipped a location")
            return self._refused(
                HTTPStatus.BAD_GATEWAY, CODE_UPSTREAM, MESSAGE_JOB_LIST_INCOMPLETE, steps, job_id=job_id
            )
        except UpstreamFailure as failure:
            status = HTTPStatus.GATEWAY_TIMEOUT if failure.timed_out else HTTPStatus.BAD_GATEWAY
            message = MESSAGE_NO_ANSWER_CANCELLED if failure.cancel_requested else MESSAGE_NO_ANSWER
            return self._refused(status, CODE_UPSTREAM, message, steps, job_id=job_id)

    def _sequence(self, plan: billing_catalogue.Plan, job_id: str, call: Call, steps: list[str]) -> Outcome:
        setting = self.setting
        deadline = self._clock() + REQUEST_DEADLINE_S

        def left() -> float:
            return max(MIN_CALL_S, deadline - self._clock())

        jobs = f"projects/{setting.job_project}/jobs"
        reference = {"projectId": setting.job_project, "location": setting.location}

        billed_today = self._daily_total.read(setting, call, self._now(), left())
        steps.append(f"billed-today={billed_today}")
        if billed_today >= setting.max_bytes_per_day:
            return self._refused(
                HTTPStatus.TOO_MANY_REQUESTS,
                CODE_DAILY_BUDGET,
                "the day's billing queries have reached billingExport.maxBytesBilledPerDay; "
                "the budget starts again at the next UTC day",
                steps,
                job_id=job_id,
            )

        dry = call(
            "POST", jobs, {}, {"configuration": job_configuration(setting, plan, dry_run=True), "jobReference": reference}, left()
        )
        if dry.status == HTTPStatus.FORBIDDEN:
            return self._permission(dry, steps, job_id)
        if dry.status != HTTPStatus.OK:
            steps.append(f"dry-run status={dry.status}")
            return self._refused(
                HTTPStatus.BAD_GATEWAY,
                CODE_DRY_RUN_REFUSED,
                "BigQuery refused the dry run of the catalogue's statement: " + (_error_message(dry.body) or "no reason given"),
                steps,
                job_id=job_id,
            )
        problem = dry_run_problem(setting, plan, dry.body)
        if problem is not None:
            code, message = problem
            steps.append(f"dry-run refused code={code}")
            return self._refused(HTTPStatus.FORBIDDEN, code, message, steps, job_id=job_id)
        steps.append("dry-run ok")

        created = call(
            "POST",
            jobs,
            {},
            {
                "configuration": job_configuration(setting, plan, dry_run=False),
                "jobReference": {**reference, "jobId": job_id},
            },
            left(),
        )
        if created.status == HTTPStatus.CONFLICT:
            # The same request, sent again: the job the first one made.
            refusal = self._job_problem(job_id, call, left())
            if refusal is not None:
                steps.append("existing job refused")
                return self._refused(HTTPStatus.FORBIDDEN, CODE_NOT_A_BROKER_JOB, refusal, steps, job_id=job_id)
            steps.append("job found")
        elif created.status == HTTPStatus.FORBIDDEN:
            return self._permission(created, steps, job_id)
        elif created.status != HTTPStatus.OK:
            steps.append(f"create status={created.status}")
            return self._refused(
                HTTPStatus.BAD_GATEWAY,
                CODE_FAILED,
                "BigQuery did not create the job: " + (_error_message(created.body) or "no reason given"),
                steps,
                job_id=job_id,
            )
        else:
            steps.append("job created")
        self._daily_total.forget()

        results = f"projects/{setting.job_project}/queries/{job_id}"
        while True:
            remaining = deadline - self._clock()
            if remaining < MIN_CALL_S:
                return self._cancel(job_id, call, steps)
            wait_s = min(WAIT_SLICE_S, max(remaining - MIN_CALL_S, 0.0))
            try:
                page = call(
                    "GET",
                    results,
                    {
                        "location": setting.location,
                        "timeoutMs": str(int(wait_s * _MS_PER_SECOND)),
                        "maxResults": str(FIRST_PAGE_ROWS),
                    },
                    None,
                    remaining,
                )
            except UpstreamFailure as failure:
                # The job exists and nobody will read it: ask BigQuery to stop
                # it, as at the deadline, before the failure is reported.
                steps.append("wait not answered")
                self._request_cancel(job_id, call, steps)
                failure.cancel_requested = True
                raise
            if page.over_cap:
                steps.append("first page over the answer cap")
                return self._answer(job_id, None, call, steps, left())
            if page.status != HTTPStatus.OK or not isinstance(page.body, Mapping):
                steps.append(f"job failed status={page.status}")
                # A wait BigQuery answers with an error does not say the job
                # ended: ask it to stop, as when the wait gets no answer.
                self._request_cancel(job_id, call, steps)
                return self._refused(
                    HTTPStatus.BAD_GATEWAY,
                    CODE_FAILED,
                    "the query failed in BigQuery: "
                    + (_error_message(page.body) or "no reason given")
                    + MESSAGE_FAILED_CANCELLED,
                    steps,
                    job_id=job_id,
                )
            if page.body.get("jobComplete"):
                return self._answer(job_id, page.body, call, steps, left())

    def _cancel(self, job_id: str, call: Call, steps: list[str]) -> Outcome:
        self._request_cancel(job_id, call, steps)
        return self._refused(
            HTTPStatus.GATEWAY_TIMEOUT,
            CODE_TIMED_OUT,
            "the query did not finish in the broker's time and was asked to stop; BigQuery may still bill it. "
            "Do not ask again with the same range: narrow it",
            steps,
            job_id=job_id,
        )

    def _request_cancel(self, job_id: str, call: Call, steps: list[str]) -> None:
        setting = self.setting
        try:
            call(
                "POST",
                f"projects/{setting.job_project}/jobs/{job_id}/cancel",
                {"location": setting.location},
                {},
                CANCEL_DEADLINE_S,
            )
            steps.append("cancel requested")
        except UpstreamFailure:
            steps.append("cancel not answered")

    def _answer(self, job_id: str, page: Mapping | None, call: Call, steps: list[str], left_s: float) -> Outcome:
        billed = self._bytes_billed(job_id, call, left_s)
        steps.append(f"done bytes-billed={billed}")
        payload: dict = {"jobId": job_id, "bytesBilled": billed}
        if page is None:
            payload.update({"rowsOmitted": True, "moreRows": True})
        else:
            payload.update(_rows_of(page))
        return Outcome(HTTPStatus.OK, payload, steps=steps, job_id=job_id, bytes_billed=billed)

    def _bytes_billed(self, job_id: str, call: Call, left_s: float) -> int | None:
        setting = self.setting
        try:
            job = call("GET", f"projects/{setting.job_project}/jobs/{job_id}", {"location": setting.location}, None, left_s)
        except UpstreamFailure:
            return None
        statistics = job.body.get("statistics") if isinstance(job.body, Mapping) else None
        try:
            return int(statistics["query"]["totalBytesBilled"])
        except (KeyError, TypeError, ValueError):
            return None

    # ---- the results route -----------------------------------------------

    def read_results(self, job_id: str, query: Mapping[str, list[str]], call: Call) -> Outcome:
        """A later page of a job this broker made. Never raises."""
        setting = self.setting
        steps = [f"results job={job_id}"]
        if not JOB_ID_SHAPE.match(job_id):
            return self._refused(HTTPStatus.FORBIDDEN, CODE_NOT_A_BROKER_JOB, "that is not a billing query's job id", steps)
        try:
            refusal = self._job_problem(job_id, call, REQUEST_DEADLINE_S)
            if refusal is not None:
                return self._refused(HTTPStatus.FORBIDDEN, CODE_NOT_A_BROKER_JOB, refusal, steps, job_id=job_id)
            params = {"location": setting.location, "maxResults": str(FIRST_PAGE_ROWS), "timeoutMs": "0"}
            if RESULTS_PAGE_TOKEN in query:
                params[RESULTS_PAGE_TOKEN] = query[RESULTS_PAGE_TOKEN][0]
            if RESULTS_MAX_RESULTS in query:
                params[RESULTS_MAX_RESULTS] = query[RESULTS_MAX_RESULTS][0]
            page = call("GET", f"projects/{setting.job_project}/queries/{job_id}", params, None, REQUEST_DEADLINE_S)
        except UpstreamFailure as failure:
            status = HTTPStatus.GATEWAY_TIMEOUT if failure.timed_out else HTTPStatus.BAD_GATEWAY
            return self._refused(status, CODE_UPSTREAM, MESSAGE_NO_ANSWER, steps, job_id=job_id)
        if page.over_cap:
            return self._refused(
                HTTPStatus.BAD_GATEWAY,
                CODE_FAILED,
                f"that page is larger than the broker relays; ask for fewer rows with {RESULTS_MAX_RESULTS}",
                steps,
                job_id=job_id,
            )
        if page.status != HTTPStatus.OK or not isinstance(page.body, Mapping) or not page.body.get("jobComplete"):
            return self._refused(
                HTTPStatus.BAD_GATEWAY,
                CODE_FAILED,
                "BigQuery did not return that page: " + (_error_message(page.body) or "the job is not complete"),
                steps,
                job_id=job_id,
            )
        steps.append("page read")
        return Outcome(HTTPStatus.OK, {"jobId": job_id, **_rows_of(page.body)}, steps=steps, job_id=job_id)

    # ---- shared ----------------------------------------------------------

    def _job_problem(self, job_id: str, call: Call, deadline_s: float) -> str | None:
        """Why `job_id` is not a job this broker may read, or None.

        BigQuery refuses an identity another identity's job, so a job the
        broker cannot read is not its own. One it can read must carry the
        labels this install's broker writes, and must be recent.
        """
        setting = self.setting
        job = call("GET", f"projects/{setting.job_project}/jobs/{job_id}", {"location": setting.location}, None, deadline_s)
        if job.status != HTTPStatus.OK or not isinstance(job.body, Mapping):
            return "no job of that id is one the broker made"
        configuration = job.body.get("configuration")
        labels = configuration.get("labels") if isinstance(configuration, Mapping) else None
        if not isinstance(labels, Mapping) or labels.get(LABEL_OWNER) != LABEL_OWNER_VALUE or labels.get(LABEL_INSTALL) != install_label(setting):
            return "that job does not carry this install's billing-query labels"
        statistics = job.body.get("statistics")
        try:
            created_s = int(statistics["creationTime"]) * _SECONDS_PER_MS
        except (KeyError, TypeError, ValueError):
            return "that job has no creation time"
        if self._now().timestamp() - created_s > JOB_MAX_AGE_S:
            return "that job is older than the broker reads results from; run the query again"
        return None

    def _permission(self, answer: Response, steps: list[str], job_id: str) -> Outcome:
        message = _error_message(answer.body)
        steps.append("permission denied")
        return self._refused(
            HTTPStatus.FORBIDDEN,
            CODE_PERMISSION,
            f"BigQuery refused the broker's identity; it is missing {permission_note(message)}. "
            f"BigQuery said: {message or 'permission denied'}",
            steps,
            job_id=job_id,
        )

    @staticmethod
    def _refused(status: int, code: str, message: str, steps: list[str], *, job_id: str = "") -> Outcome:
        payload = {"status": "refused", "code": code, "message": message}
        if job_id:
            payload["jobId"] = job_id
        return Outcome(status, payload, code=code, steps=steps, job_id=job_id)


def _rows_of(page: Mapping) -> dict:
    """The columns, the rows as plain lists, and whether more remain."""
    schema = page.get("schema") if isinstance(page.get("schema"), Mapping) else {}
    columns = [
        {"name": column.get("name"), "type": column.get("type")}
        for column in schema.get("fields") or []
        if isinstance(column, Mapping)
    ]
    rows = [
        [cell.get("v") if isinstance(cell, Mapping) else None for cell in row.get("f") or []]
        for row in page.get("rows") or []
        if isinstance(row, Mapping)
    ]
    token = page.get("pageToken")
    answer: dict = {"columns": columns, "rows": rows, "totalRows": page.get("totalRows"), "moreRows": bool(token)}
    if token:
        answer["pageToken"] = token
    return answer


def not_configured_message() -> str:
    """What the routes answer on an install with no billing setting."""
    return (
        "The credential proxy runs billing queries only where the install sets "
        "spec.integration.billingExport (platformAgent.integration.billingExport in the chart); this install does not."
    )
