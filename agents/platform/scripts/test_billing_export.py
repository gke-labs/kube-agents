"""The broker's run of a billing query, against a scripted BigQuery."""

from __future__ import annotations

import datetime
import json
import os
import tempfile
import unittest
from http import HTTPStatus

import billing_export
from billing_export import Response

PROJECT = "job-project"
TABLE = "billing-project.billing.gcp_billing_export_v1_ABC"
SOURCE = "billing-project.raw.gcp_billing_export_v1_ABC"
NOW = datetime.datetime(2026, 12, 7, 15, 0, tzinfo=datetime.timezone.utc)
MIB = 1024 * 1024
DOCUMENT = {
    "installId": "install-uid",
    "jobProject": PROJECT,
    "location": "US",
    "standardTable": {"table": TABLE},
    "detailedTable": None,
    "maxBytesBilledPerQuery": 20 * MIB,
    "maxBytesBilledPerDay": 100 * MIB,
}
REQUEST = {
    "queryName": "cost_by",
    "parameters": {"from": "2026-12-01", "to": "2026-12-05", "group": "service"},
    "requestId": "request-0123456789",
}
PAGE = {
    "jobComplete": True,
    "totalRows": "1",
    "schema": {"fields": [{"name": "service", "type": "STRING"}, {"name": "cost", "type": "NUMERIC"}]},
    "rows": [{"f": [{"v": "Compute Engine"}, {"v": "12.5"}]}],
}


def setting(**over):
    return billing_export.parse_setting({**DOCUMENT, **over})


def table_reference(name):
    project, dataset, table = name.split(".")
    return {"projectId": project, "datasetId": dataset, "tableId": table}


def dry_answer(tables=(TABLE,), estimate=MIB, **query):
    return {
        "statistics": {
            "totalBytesProcessed": str(estimate),
            "query": {
                "statementType": "SELECT",
                "referencedTables": [table_reference(name) for name in tables],
                **query,
            },
        }
    }


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeBigQuery:
    """Answers the runner's calls from a script and records each one."""

    def __init__(self, test_setting):
        self.setting = test_setting
        self.calls = []
        self.listed = Response(HTTPStatus.OK, {"jobs": []})
        self.dry = Response(HTTPStatus.OK, dry_answer())
        self.created = Response(HTTPStatus.OK, {})
        self.pages = [Response(HTTPStatus.OK, PAGE)]
        self.job = Response(HTTPStatus.OK, self.job_body())
        self.cancelled = Response(HTTPStatus.OK, {})
        self.fail = {}
        self.on_call = None

    def job_body(self, *, labels=None, created=NOW, billed="10485760"):
        if labels is None:
            labels = billing_export.job_labels(self.setting, "cost_by")
        return {
            "configuration": {"labels": labels},
            "statistics": {"creationTime": str(int(created.timestamp() * 1000)), "query": {"totalBytesBilled": billed}},
        }

    def kind(self, method, path, body):
        tail = path.split("/")
        if path.endswith("/cancel"):
            return "cancel"
        if tail[-2] == "queries":
            return "page"
        if tail[-1] == "jobs":
            if method == "GET":
                return "list"
            return "dry" if body["configuration"]["dryRun"] else "create"
        return "job"

    def __call__(self, method, path, query, body, deadline_s):
        kind = self.kind(method, path, body)
        self.calls.append((kind, method, path, dict(query), body, deadline_s))
        if self.on_call is not None:
            self.on_call(kind)
        if kind in self.fail:
            raise self.fail[kind]
        if kind == "page":
            return self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
        return {
            "list": self.listed,
            "dry": self.dry,
            "create": self.created,
            "job": self.job,
            "cancel": self.cancelled,
        }[kind]

    def kinds(self):
        return [call[0] for call in self.calls]

    def sent(self, kind):
        return next(call for call in self.calls if call[0] == kind)


class SettingTest(unittest.TestCase):
    def test_a_rendered_setting_parses(self):
        parsed = setting(detailedTable={"table": TABLE + "_res", "viewSources": [SOURCE], "partitionColumn": "day"})
        self.assertEqual(PROJECT, parsed.job_project)
        self.assertEqual(TABLE, parsed.standard.table)
        self.assertEqual((SOURCE,), parsed.detailed.view_sources)
        self.assertEqual("day", parsed.detailed.partition_column)
        self.assertEqual(parsed.detailed, parsed.table_named(TABLE + "_res"))
        self.assertEqual(parsed.standard, parsed.table_named(TABLE))

    def test_each_malformed_setting_is_refused_with_its_field_named(self):
        cases = {
            "installId": 5,
            "jobProject": "Not A Project",
            "location": "US; DROP",
            "maxBytesBilledPerQuery": "20Mi",
            "maxBytesBilledPerDay": 0,
            "standardTable": {"table": "`x`.y.z"},
            "detailedTable": {"table": TABLE, "viewSources": ["not a table"]},
        }
        for key, value in cases.items():
            with self.subTest(key=key):
                with self.assertRaises(billing_export.BillingSettingError) as raised:
                    setting(**{key: value})
                self.assertIn(key, str(raised.exception))
        with self.assertRaises(billing_export.BillingSettingError):
            setting(maxBytesBilledPerDay=MIB)
        with self.assertRaises(billing_export.BillingSettingError):
            billing_export.parse_setting([DOCUMENT])
        with self.assertRaises(billing_export.BillingSettingError):
            setting(maxBytesBilledPerQuery=True)

    def test_the_file_is_read_once_and_a_bad_file_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            good = os.path.join(folder, "billing-export.json")
            with open(good, "w") as handle:
                json.dump(DOCUMENT, handle)
            self.assertEqual(setting(), billing_export.load_setting(good))
            self.assertEqual(setting(), billing_export.setting_from_env({billing_export.SETTING_FILE_ENV: good}))
            not_json = os.path.join(folder, "not-json")
            with open(not_json, "w") as handle:
                handle.write("{")
            large = os.path.join(folder, "large")
            with open(large, "w") as handle:
                handle.write(" " * (billing_export.SETTING_MAX_BYTES + 1))
            for path in (not_json, large, os.path.join(folder, "absent")):
                with self.subTest(path=os.path.basename(path)):
                    with self.assertRaises(billing_export.BillingSettingError) as raised:
                        billing_export.load_setting(path)
                    self.assertNotIn(folder, str(raised.exception))

    def test_no_variable_means_no_billing_queries(self):
        self.assertIsNone(billing_export.setting_from_env({}))
        with self.assertRaises(billing_export.BillingSettingError):
            billing_export.setting_from_env({billing_export.SETTING_FILE_ENV: "/nonexistent/billing-export.json"})


class RequestShapeTest(unittest.TestCase):
    def test_a_request_is_a_name_parameters_and_a_request_id(self):
        self.assertIsNone(billing_export.check_request_body(REQUEST))
        self.assertIsNone(billing_export.check_request_body({**REQUEST, "parameters": {"limit": 5}}))

    def test_every_other_shape_is_refused_without_the_callers_text(self):
        marker = "SELECT-marker"
        cases = [
            [REQUEST],
            {**REQUEST, "query": marker},
            {key: value for key, value in REQUEST.items() if key != "requestId"},
            {**REQUEST, "queryName": marker + " 1"},
            {**REQUEST, "queryName": 5},
            {**REQUEST, "requestId": "short"},
            {**REQUEST, "requestId": marker + " " * 20},
            {**REQUEST, "parameters": [marker]},
            {**REQUEST, "parameters": {f"p{i}": "x" for i in range(billing_export.MAX_PARAMETERS + 1)}},
            {**REQUEST, "parameters": {marker.upper(): "x"}},
            {**REQUEST, "parameters": {"group": [marker]}},
            {**REQUEST, "parameters": {"group": True}},
            {**REQUEST, "parameters": {"group": 1.5}},
            {**REQUEST, "parameters": {"group": marker * billing_export.MAX_PARAMETER_CHARS}},
        ]
        for index, body in enumerate(cases):
            with self.subTest(case=index):
                problem = billing_export.check_request_body(body)
                self.assertIsNotNone(problem)
                self.assertNotIn(marker, problem)

    def test_the_results_route_takes_a_page_token_and_a_row_count(self):
        self.assertIsNone(billing_export.check_results_query({}))
        self.assertIsNone(billing_export.check_results_query({"pageToken": ["abc="], "maxResults": ["1000"]}))
        for query in (
            {"location": ["EU"]},
            {"maxResults": ["1", "2"]},
            {"maxResults": ["0"]},
            {"maxResults": ["1001"]},
            {"maxResults": ["ten"]},
            {"maxResults": ["\u00b2"]},
            {"maxResults": ["\u0663"]},
            {"maxResults": ["9" * 5000]},
            {"pageToken": ["a b"]},
            {"pageToken": [""]},
        ):
            with self.subTest(query=query):
                self.assertIsNotNone(billing_export.check_results_query(query))


class JobShapeTest(unittest.TestCase):
    def test_the_job_id_is_the_same_for_the_same_request_and_differs_otherwise(self):
        base = billing_export.job_id_for(setting(), "request-a", "cost_by", {"a": "1", "b": "2"})
        self.assertRegex(base, billing_export.JOB_ID_SHAPE)
        self.assertEqual(base, billing_export.job_id_for(setting(), "request-a", "cost_by", {"b": "2", "a": "1"}))
        others = {
            billing_export.job_id_for(setting(installId="another-install"), "request-a", "cost_by", {"a": "1", "b": "2"}),
            billing_export.job_id_for(setting(), "request-b", "cost_by", {"a": "1", "b": "2"}),
            billing_export.job_id_for(setting(), "request-a", "top_cost_lines", {"a": "1", "b": "2"}),
            billing_export.job_id_for(setting(), "request-a", "cost_by", {"a": "1", "b": "3"}),
        }
        self.assertEqual(4, len(others))
        self.assertNotIn(base, others)

    def test_the_job_id_and_labels_do_not_carry_the_install_identifier(self):
        test_setting = setting(installId="very-identifying-uid")
        labels = billing_export.job_labels(test_setting, "cost_by")
        text = json.dumps(labels) + billing_export.job_id_for(test_setting, "request-a", "cost_by", {})
        self.assertNotIn("very-identifying-uid", text)
        self.assertEqual("billing-export", labels["kube-agents"])
        self.assertEqual("cost_by", labels["kube-agents-query"])

    def test_the_job_is_standard_sql_with_named_parameters_and_the_byte_limit(self):
        plan = billing_export.billing_catalogue.plan(
            REQUEST["queryName"], REQUEST["parameters"], setting().tables, today=NOW.date()
        )
        for dry_run in (True, False):
            job = billing_export.job_configuration(setting(), plan, dry_run=dry_run)
            self.assertIs(dry_run, job["dryRun"])
            self.assertIs(False, job["query"]["useLegacySql"])
            self.assertEqual("NAMED", job["query"]["parameterMode"])
            self.assertEqual(str(20 * MIB), job["query"]["maximumBytesBilled"])
            self.assertEqual(plan.sql, job["query"]["query"])
            self.assertNotIn("destinationTable", job["query"])
            self.assertEqual(str(billing_export.JOB_TIMEOUT_MS), job["jobTimeoutMs"])


class DryRunTest(unittest.TestCase):
    def setUp(self):
        self.setting = setting()
        self.plan = billing_export.billing_catalogue.plan(
            REQUEST["queryName"], REQUEST["parameters"], self.setting.tables, today=NOW.date()
        )

    def problem(self, answer, test_setting=None):
        return billing_export.dry_run_problem(test_setting or self.setting, self.plan, answer)

    def test_a_select_of_the_settings_table_within_the_limit_passes(self):
        self.assertIsNone(self.problem(dry_answer()))

    def test_a_view_passes_only_with_its_sources_listed(self):
        answer = dry_answer(tables=(TABLE, SOURCE), referencedLogicalViews=[table_reference(TABLE)])
        self.assertEqual(billing_export.CODE_DRY_RUN_REFUSED, self.problem(answer)[0])
        listed = setting(standardTable={"table": TABLE, "viewSources": [SOURCE], "partitionColumn": "day"})
        plan = billing_export.billing_catalogue.plan(
            REQUEST["queryName"], REQUEST["parameters"], listed.tables, today=NOW.date()
        )
        self.assertIsNone(billing_export.dry_run_problem(listed, plan, answer))

    def test_everything_else_is_refused(self):
        cases = {
            "no statistics": {},
            "not a mapping": ["x"],
            "not a select": dry_answer(statementType="INSERT"),
            "a script": dry_answer(statementType="SCRIPT"),
            "another table": dry_answer(tables=(TABLE, "other-project.other.table")),
            "no table at all": dry_answer(tables=()),
            "another view": dry_answer(referencedLogicalViews=[table_reference("other-project.other.view")]),
            "a routine": dry_answer(referencedRoutines=[{"routineId": "f"}]),
            "a property graph": dry_answer(referencedPropertyGraphs=[{"propertyGraphId": "g"}]),
            "an unknown reference list": dry_answer(referencedConnections=[{"connectionId": "c"}]),
            "no estimate": dry_answer(estimate="many"),
        }
        for name, answer in cases.items():
            with self.subTest(case=name):
                self.assertEqual(billing_export.CODE_DRY_RUN_REFUSED, self.problem(answer)[0])

    def test_a_precise_or_lower_bound_estimate_over_the_limit_is_refused(self):
        for accuracy in ({}, {"totalBytesProcessedAccuracy": "PRECISE"}, {"totalBytesProcessedAccuracy": "LOWER_BOUND"}):
            with self.subTest(accuracy=accuracy):
                answer = dry_answer(estimate=21 * MIB, **accuracy)
                self.assertEqual(billing_export.CODE_OVER_QUERY_LIMIT, self.problem(answer)[0])
        upper = dry_answer(estimate=21 * MIB, totalBytesProcessedAccuracy="UPPER_BOUND")
        self.assertIsNone(self.problem(upper))


class DailyTotalTest(unittest.TestCase):
    def setUp(self):
        self.setting = setting()
        self.bigquery = FakeBigQuery(self.setting)
        self.clock = Clock()
        self.total = billing_export.DailyTotal(clock=self.clock)

    def jobs(self, *billed):
        return [{"statistics": {"query": {"totalBytesBilled": value}}} for value in billed]

    def test_it_sums_the_days_jobs_of_the_identity_alone(self):
        self.bigquery.listed = Response(HTTPStatus.OK, {"jobs": self.jobs("100", "250", None, "x") + [{}, "job"]})
        self.assertEqual(350, self.total.read(self.setting, self.bigquery, NOW, 5.0))
        _, method, path, query, body, _ = self.bigquery.sent("list")
        self.assertEqual(("GET", f"projects/{PROJECT}/jobs", None), (method, path, body))
        self.assertEqual("false", query["allUsers"])
        self.assertEqual("full", query["projection"])
        midnight = datetime.datetime(2026, 12, 7, tzinfo=datetime.timezone.utc)
        self.assertEqual(str(int(midnight.timestamp() * 1000)), query["minCreationTime"])

    def test_it_is_kept_for_a_short_time_and_read_again_after_a_job_or_a_new_day(self):
        self.bigquery.listed = Response(HTTPStatus.OK, {"jobs": self.jobs("100")})
        self.total.read(self.setting, self.bigquery, NOW, 5.0)
        self.total.read(self.setting, self.bigquery, NOW, 5.0)
        self.assertEqual(1, len(self.bigquery.calls))
        self.clock.now += billing_export.DAILY_TOTAL_TTL_S
        self.total.read(self.setting, self.bigquery, NOW, 5.0)
        self.assertEqual(2, len(self.bigquery.calls))
        self.total.forget()
        self.total.read(self.setting, self.bigquery, NOW, 5.0)
        self.assertEqual(3, len(self.bigquery.calls))
        self.total.read(self.setting, self.bigquery, NOW + datetime.timedelta(days=1), 5.0)
        self.assertEqual(4, len(self.bigquery.calls))

    def test_it_follows_the_lists_pages(self):
        pages = [
            Response(HTTPStatus.OK, {"jobs": self.jobs("100"), "nextPageToken": "next"}),
            Response(HTTPStatus.OK, {"jobs": self.jobs("50")}),
        ]
        tokens = []

        def call(method, path, query, body, deadline_s):
            tokens.append(query.get("pageToken"))
            return pages.pop(0)

        self.assertEqual(150, self.total.read(self.setting, call, NOW, 5.0))
        self.assertEqual([None, "next"], tokens)

    def test_a_list_longer_than_it_follows_counts_as_the_whole_budget(self):
        endless = Response(HTTPStatus.OK, {"jobs": self.jobs("1"), "nextPageToken": "next"})
        self.bigquery.listed = endless
        self.assertEqual(self.setting.max_bytes_per_day, self.total.read(self.setting, self.bigquery, NOW, 5.0))
        self.assertEqual(billing_export.JOB_LIST_MAX_PAGES, len(self.bigquery.calls))

    def test_a_list_that_is_not_answered_is_a_failure_and_never_a_zero(self):
        for answer, failure in (
            (Response(HTTPStatus.FORBIDDEN, {"error": {}}), billing_export.JobListDenied),
            (Response(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": {}}), billing_export.UpstreamFailure),
            (Response(HTTPStatus.OK, None), billing_export.UpstreamFailure),
            # A location the list could not reach: the jobs it holds are not counted.
            (Response(HTTPStatus.OK, {"jobs": [], "unreachable": ["us-east1"]}), billing_export.JobListIncomplete),
        ):
            with self.subTest(status=answer.status, body=answer.body):
                self.bigquery.listed = answer
                with self.assertRaises(failure):
                    self.total.read(self.setting, self.bigquery, NOW, 5.0)


class RunQueryTest(unittest.TestCase):
    def setUp(self):
        self.setting = setting()
        self.bigquery = FakeBigQuery(self.setting)
        self.clock = Clock()
        self.runner = billing_export.Runner(self.setting, clock=self.clock, now=lambda: NOW)
        self.job_id = billing_export.job_id_for(
            self.setting, REQUEST["requestId"], REQUEST["queryName"], REQUEST["parameters"]
        )

    def run_query(self, body=None):
        return self.runner.run_query(REQUEST if body is None else body, self.bigquery)

    def test_the_sequence_is_list_dry_run_create_wait_and_read_the_bill(self):
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.OK, outcome.status)
        self.assertEqual(["list", "dry", "create", "page", "job"], self.bigquery.kinds())
        self.assertEqual(
            {
                "jobId": self.job_id,
                "bytesBilled": 10 * MIB,
                "columns": [{"name": "service", "type": "STRING"}, {"name": "cost", "type": "NUMERIC"}],
                "rows": [["Compute Engine", "12.5"]],
                "totalRows": "1",
                "moreRows": False,
            },
            outcome.payload,
        )
        self.assertEqual(self.job_id, outcome.job_id)
        self.assertEqual(10 * MIB, outcome.bytes_billed)
        dry, create = self.bigquery.sent("dry")[4], self.bigquery.sent("create")[4]
        self.assertEqual({"projectId": PROJECT, "location": "US"}, dry["jobReference"])
        self.assertEqual({"projectId": PROJECT, "location": "US", "jobId": self.job_id}, create["jobReference"])
        self.assertEqual(dry["configuration"]["query"], create["configuration"]["query"])
        page = self.bigquery.sent("page")
        self.assertEqual(f"projects/{PROJECT}/queries/{self.job_id}", page[2])
        self.assertEqual("US", page[3]["location"])
        self.assertEqual(str(billing_export.FIRST_PAGE_ROWS), page[3]["maxResults"])

    def test_a_page_token_is_handed_on_when_more_rows_remain(self):
        self.bigquery.pages = [Response(HTTPStatus.OK, {**PAGE, "pageToken": "next"})]
        outcome = self.run_query()
        self.assertIs(True, outcome.payload["moreRows"])
        self.assertEqual("next", outcome.payload["pageToken"])

    def test_a_name_or_value_the_catalogue_refuses_makes_no_call(self):
        for body in (
            {**REQUEST, "queryName": "drop_everything"},
            {**REQUEST, "parameters": {**REQUEST["parameters"], "group": "service; DROP TABLE x"}},
            {**REQUEST, "parameters": {**REQUEST["parameters"], "extra": "1"}},
        ):
            with self.subTest(body=body):
                outcome = self.run_query(body)
                self.assertEqual(HTTPStatus.BAD_REQUEST, outcome.status)
                self.assertEqual(billing_export.CODE_REFUSED, outcome.code)
        self.assertEqual([], self.bigquery.calls)

    def test_a_reached_daily_budget_refuses_before_the_dry_run(self):
        self.bigquery.listed = Response(
            HTTPStatus.OK, {"jobs": [{"statistics": {"query": {"totalBytesBilled": str(100 * MIB)}}}]}
        )
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.TOO_MANY_REQUESTS, outcome.status)
        self.assertEqual(billing_export.CODE_DAILY_BUDGET, outcome.code)
        self.assertEqual(["list"], self.bigquery.kinds())

    def test_a_budget_one_byte_short_still_runs(self):
        self.bigquery.listed = Response(
            HTTPStatus.OK, {"jobs": [{"statistics": {"query": {"totalBytesBilled": str(100 * MIB - 1)}}}]}
        )
        self.assertEqual(HTTPStatus.OK, self.run_query().status)

    def test_a_dry_run_that_reads_another_table_creates_no_job(self):
        self.bigquery.dry = Response(HTTPStatus.OK, dry_answer(tables=(TABLE, "other-project.other.table")))
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.FORBIDDEN, outcome.status)
        self.assertEqual(billing_export.CODE_DRY_RUN_REFUSED, outcome.code)
        self.assertEqual(["list", "dry"], self.bigquery.kinds())

    def test_a_dry_run_over_the_byte_limit_creates_no_job(self):
        self.bigquery.dry = Response(HTTPStatus.OK, dry_answer(estimate=21 * MIB))
        outcome = self.run_query()
        self.assertEqual(billing_export.CODE_OVER_QUERY_LIMIT, outcome.code)
        self.assertEqual(["list", "dry"], self.bigquery.kinds())

    def test_a_dry_run_bigquery_rejects_creates_no_job(self):
        self.bigquery.dry = Response(HTTPStatus.BAD_REQUEST, {"error": {"message": "Unrecognized name: x"}})
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.BAD_GATEWAY, outcome.status)
        self.assertEqual(billing_export.CODE_DRY_RUN_REFUSED, outcome.code)
        self.assertIn("Unrecognized name", outcome.payload["message"])
        self.assertEqual(["list", "dry"], self.bigquery.kinds())

    def test_a_permission_error_names_the_role_that_is_missing(self):
        denied_jobs = {"error": {"message": "User does not have bigquery.jobs.create permission in project x"}}
        denied_read = {"error": {"message": "Access Denied: Table x: User does not have permission to query table"}}
        for step, body, role in (
            ("dry", denied_jobs, billing_export.ROLE_JOBS),
            ("dry", denied_read, billing_export.ROLE_READ),
            ("created", denied_read, billing_export.ROLE_READ),
        ):
            with self.subTest(step=step, role=role):
                bigquery = FakeBigQuery(self.setting)
                setattr(bigquery, step, Response(HTTPStatus.FORBIDDEN, body))
                outcome = billing_export.Runner(self.setting, clock=self.clock, now=lambda: NOW).run_query(
                    REQUEST, bigquery
                )
                self.assertEqual(HTTPStatus.FORBIDDEN, outcome.status)
                self.assertEqual(billing_export.CODE_PERMISSION, outcome.code)
                self.assertIn(role, outcome.payload["message"])
                self.assertNotIn("page", bigquery.kinds())

    def test_a_refused_job_list_names_the_job_role(self):
        self.bigquery.listed = Response(
            HTTPStatus.FORBIDDEN, {"error": {"message": "Access Denied: Project x: User does not have permission"}}
        )
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.FORBIDDEN, outcome.status)
        self.assertEqual(billing_export.CODE_PERMISSION, outcome.code)
        self.assertIn(billing_export.ROLE_JOBS, outcome.payload["message"])
        self.assertEqual(["list"], self.bigquery.kinds())

    def test_a_job_list_that_skipped_a_location_refuses_before_the_dry_run(self):
        self.bigquery.listed = Response(HTTPStatus.OK, {"jobs": [], "unreachable": ["us-east1"]})
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.BAD_GATEWAY, outcome.status)
        self.assertEqual(billing_export.CODE_UPSTREAM, outcome.code)
        self.assertEqual(billing_export.MESSAGE_JOB_LIST_INCOMPLETE, outcome.payload["message"])
        self.assertIn("job list skipped a location", outcome.steps)
        self.assertEqual(["list"], self.bigquery.kinds())

    def test_a_job_list_with_an_empty_unreachable_list_counts_as_read(self):
        self.bigquery.listed = Response(HTTPStatus.OK, {"jobs": [], "unreachable": []})
        self.assertEqual(HTTPStatus.OK, self.run_query().status)

    def test_a_wait_that_gets_no_answer_asks_bigquery_to_stop_the_job(self):
        self.bigquery.fail["page"] = billing_export.UpstreamFailure("no answer")
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.BAD_GATEWAY, outcome.status)
        self.assertEqual(["list", "dry", "create", "page", "cancel"], self.bigquery.kinds())

    def test_the_same_request_again_finds_the_job_the_first_one_made(self):
        self.bigquery.created = Response(HTTPStatus.CONFLICT, {"error": {"message": "Already Exists"}})
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.OK, outcome.status)
        self.assertEqual(["list", "dry", "create", "job", "page", "job"], self.bigquery.kinds())
        self.assertEqual(self.job_id, outcome.job_id)

    def test_an_existing_job_that_is_not_this_installs_is_refused(self):
        self.bigquery.created = Response(HTTPStatus.CONFLICT, {"error": {"message": "Already Exists"}})
        cases = {
            "another identity's": Response(HTTPStatus.FORBIDDEN, {"error": {"message": "Access Denied"}}),
            "no labels": Response(HTTPStatus.OK, self.bigquery.job_body(labels={})),
            "another install's labels": Response(
                HTTPStatus.OK,
                self.bigquery.job_body(labels=billing_export.job_labels(setting(installId="another"), "cost_by")),
            ),
            "too old": Response(
                HTTPStatus.OK,
                self.bigquery.job_body(created=NOW - datetime.timedelta(seconds=billing_export.JOB_MAX_AGE_S + 1)),
            ),
        }
        for name, job in cases.items():
            with self.subTest(case=name):
                self.bigquery.calls.clear()
                self.bigquery.job = job
                outcome = self.run_query()
                self.assertEqual(HTTPStatus.FORBIDDEN, outcome.status)
                self.assertEqual(billing_export.CODE_NOT_A_BROKER_JOB, outcome.code)
                self.assertNotIn("page", self.bigquery.kinds())

    def test_a_job_bigquery_does_not_create_is_a_failure(self):
        self.bigquery.created = Response(HTTPStatus.BAD_REQUEST, {"error": {"message": "quota"}})
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.BAD_GATEWAY, outcome.status)
        self.assertEqual(billing_export.CODE_FAILED, outcome.code)
        self.assertNotIn("page", self.bigquery.kinds())

    def test_it_waits_in_slices_until_the_job_is_complete(self):
        self.bigquery.pages = [
            Response(HTTPStatus.OK, {"jobComplete": False}),
            Response(HTTPStatus.OK, {"jobComplete": False}),
            Response(HTTPStatus.OK, PAGE),
        ]
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.OK, outcome.status)
        self.assertEqual(3, self.bigquery.kinds().count("page"))
        self.assertEqual(
            str(int(billing_export.WAIT_SLICE_S * 1000)), self.bigquery.sent("page")[3]["timeoutMs"]
        )

    def test_a_job_that_outlives_the_requests_time_is_cancelled_and_never_run_again(self):
        self.bigquery.pages = [Response(HTTPStatus.OK, {"jobComplete": False})]

        def advance(kind):
            if kind == "page":
                self.clock.now += billing_export.WAIT_SLICE_S

        self.bigquery.on_call = advance
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.GATEWAY_TIMEOUT, outcome.status)
        self.assertEqual(billing_export.CODE_TIMED_OUT, outcome.code)
        self.assertEqual("cancel", self.bigquery.kinds()[-1])
        self.assertEqual(1, self.bigquery.kinds().count("create"))
        cancel = self.bigquery.sent("cancel")
        self.assertEqual(f"projects/{PROJECT}/jobs/{self.job_id}/cancel", cancel[2])
        self.assertEqual(self.job_id, outcome.payload["jobId"])

    def test_a_cancel_that_is_not_answered_still_answers_timed_out(self):
        self.bigquery.pages = [Response(HTTPStatus.OK, {"jobComplete": False})]
        self.bigquery.on_call = lambda kind: setattr(self.clock, "now", self.clock.now + 30) if kind == "page" else None
        self.bigquery.fail["cancel"] = billing_export.UpstreamFailure("no answer")
        outcome = self.run_query()
        self.assertEqual(billing_export.CODE_TIMED_OUT, outcome.code)
        self.assertIn("cancel not answered", outcome.steps)

    def test_a_first_page_over_the_answer_cap_answers_the_job_id_with_no_rows(self):
        self.bigquery.pages = [Response(HTTPStatus.OK, None, over_cap=True)]
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.OK, outcome.status)
        self.assertEqual(
            {"jobId": self.job_id, "bytesBilled": 10 * MIB, "rowsOmitted": True, "moreRows": True}, outcome.payload
        )

    def test_a_query_that_fails_in_bigquery_is_a_failure_with_its_reason(self):
        self.bigquery.pages = [Response(HTTPStatus.BAD_REQUEST, {"error": {"message": "bytes billed limit exceeded"}})]
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.BAD_GATEWAY, outcome.status)
        self.assertEqual(billing_export.CODE_FAILED, outcome.code)
        self.assertIn("bytes billed limit exceeded", outcome.payload["message"])
        self.assertEqual(["list", "dry", "create", "page", "cancel"], self.bigquery.kinds())
        self.assertIn("asked to stop", outcome.payload["message"])

    def test_a_bill_that_cannot_be_read_does_not_fail_the_answer(self):
        self.bigquery.fail["job"] = billing_export.UpstreamFailure("no answer")
        outcome = self.run_query()
        self.assertEqual(HTTPStatus.OK, outcome.status)
        self.assertIsNone(outcome.payload["bytesBilled"])

    def test_an_unanswered_call_is_502_and_a_timed_out_one_504(self):
        for kind in ("list", "dry", "create", "page"):
            for timed_out, status in ((False, HTTPStatus.BAD_GATEWAY), (True, HTTPStatus.GATEWAY_TIMEOUT)):
                with self.subTest(kind=kind, timed_out=timed_out):
                    bigquery = FakeBigQuery(self.setting)
                    bigquery.fail[kind] = billing_export.UpstreamFailure("no answer", timed_out=timed_out)
                    outcome = billing_export.Runner(self.setting, clock=self.clock, now=lambda: NOW).run_query(
                        REQUEST, bigquery
                    )
                    self.assertEqual(status, outcome.status)
                    self.assertEqual(billing_export.CODE_UPSTREAM, outcome.code)
                    # Only a wait leaves a job behind, and only then is it asked to stop.
                    expected = (
                        billing_export.MESSAGE_NO_ANSWER_CANCELLED if kind == "page" else billing_export.MESSAGE_NO_ANSWER
                    )
                    self.assertEqual(expected, outcome.payload["message"])

    def test_the_pod_runs_a_bounded_number_at_once_and_frees_the_slot_after(self):
        in_flight = billing_export.InFlight(limit=1)
        runner = billing_export.Runner(self.setting, clock=self.clock, now=lambda: NOW, in_flight=in_flight)
        inner = []

        def nested(kind):
            if kind == "dry" and not inner:
                inner.append(runner.run_query({**REQUEST, "requestId": "another-request-01"}, FakeBigQuery(self.setting)))

        self.bigquery.on_call = nested
        outcome = runner.run_query(REQUEST, self.bigquery)
        self.assertEqual(HTTPStatus.OK, outcome.status)
        self.assertEqual(HTTPStatus.TOO_MANY_REQUESTS, inner[0].status)
        self.assertEqual(billing_export.CODE_IN_FLIGHT, inner[0].code)
        self.assertEqual(HTTPStatus.OK, runner.run_query(REQUEST, FakeBigQuery(self.setting)).status)

    def test_the_days_total_is_read_again_after_a_job_ran(self):
        self.run_query()
        self.run_query({**REQUEST, "requestId": "another-request-01"})
        self.assertEqual(2, self.bigquery.kinds().count("list"))


class ReadResultsTest(unittest.TestCase):
    JOB_ID = "ka_billing_" + "b" * 40

    def setUp(self):
        self.setting = setting()
        self.bigquery = FakeBigQuery(self.setting)
        self.runner = billing_export.Runner(self.setting, clock=Clock(), now=lambda: NOW)

    def read(self, query=None, job_id=None):
        return self.runner.read_results(job_id or self.JOB_ID, query or {}, self.bigquery)

    def test_a_page_of_the_brokers_own_job_is_read_after_the_job_is_checked(self):
        outcome = self.read({"pageToken": ["next"], "maxResults": ["10"]})
        self.assertEqual(HTTPStatus.OK, outcome.status)
        self.assertEqual(["job", "page"], self.bigquery.kinds())
        self.assertEqual([["Compute Engine", "12.5"]], outcome.payload["rows"])
        page = self.bigquery.sent("page")
        self.assertEqual(f"projects/{PROJECT}/queries/{self.JOB_ID}", page[2])
        self.assertEqual({"location": "US", "maxResults": "10", "timeoutMs": "0", "pageToken": "next"}, page[3])

    def test_an_id_that_is_not_the_brokers_shape_makes_no_call(self):
        for job_id in ("job_abc", self.JOB_ID.upper(), self.JOB_ID + "0", self.JOB_ID + "\n"):
            with self.subTest(job_id=job_id):
                outcome = self.read(job_id=job_id)
                self.assertEqual(HTTPStatus.FORBIDDEN, outcome.status)
                self.assertEqual(billing_export.CODE_NOT_A_BROKER_JOB, outcome.code)
        self.assertEqual([], self.bigquery.calls)

    def test_a_job_that_is_not_this_installs_or_is_old_reads_no_page(self):
        cases = {
            "not found": Response(HTTPStatus.NOT_FOUND, {"error": {}}),
            "another identity's": Response(HTTPStatus.FORBIDDEN, {"error": {}}),
            "no configuration": Response(HTTPStatus.OK, {"statistics": {}}),
            "another owner label": Response(HTTPStatus.OK, self.bigquery.job_body(labels={"kube-agents": "other"})),
            "another install": Response(
                HTTPStatus.OK,
                self.bigquery.job_body(labels=billing_export.job_labels(setting(installId="another"), "cost_by")),
            ),
            "no creation time": Response(
                HTTPStatus.OK, {"configuration": {"labels": billing_export.job_labels(self.setting, "cost_by")}}
            ),
            "too old": Response(
                HTTPStatus.OK,
                self.bigquery.job_body(created=NOW - datetime.timedelta(seconds=billing_export.JOB_MAX_AGE_S + 1)),
            ),
        }
        for name, job in cases.items():
            with self.subTest(case=name):
                self.bigquery.calls.clear()
                self.bigquery.job = job
                outcome = self.read()
                self.assertEqual(HTTPStatus.FORBIDDEN, outcome.status)
                self.assertEqual(billing_export.CODE_NOT_A_BROKER_JOB, outcome.code)
                self.assertEqual(["job"], self.bigquery.kinds())

    def test_a_page_over_the_cap_fails_and_asks_for_fewer_rows(self):
        self.bigquery.pages = [Response(HTTPStatus.OK, None, over_cap=True)]
        outcome = self.read()
        self.assertEqual(HTTPStatus.BAD_GATEWAY, outcome.status)
        self.assertEqual(billing_export.CODE_FAILED, outcome.code)
        self.assertIn("maxResults", outcome.payload["message"])

    def test_a_page_bigquery_does_not_return_is_a_failure(self):
        for page in (
            Response(HTTPStatus.BAD_REQUEST, {"error": {"message": "bad token"}}),
            Response(HTTPStatus.OK, {"jobComplete": False}),
            Response(HTTPStatus.OK, None),
        ):
            with self.subTest(status=page.status):
                self.bigquery.pages = [page]
                outcome = self.read()
                self.assertEqual(HTTPStatus.BAD_GATEWAY, outcome.status)
                self.assertEqual(billing_export.CODE_FAILED, outcome.code)

    def test_an_unanswered_call_is_502_and_a_timed_out_one_504(self):
        for kind in ("job", "page"):
            for timed_out, status in ((False, HTTPStatus.BAD_GATEWAY), (True, HTTPStatus.GATEWAY_TIMEOUT)):
                with self.subTest(kind=kind, timed_out=timed_out):
                    self.bigquery.fail = {kind: billing_export.UpstreamFailure("no answer", timed_out=timed_out)}
                    outcome = self.read()
                    self.assertEqual(status, outcome.status)
                    self.assertEqual(billing_export.CODE_UPSTREAM, outcome.code)


if __name__ == "__main__":
    unittest.main()
