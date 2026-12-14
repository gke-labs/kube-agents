"""The sandbox helper for billing queries, against a scripted broker."""

from __future__ import annotations

import contextlib
import io
import json
import unittest

import billing_catalogue
import billing_export
import billing_export_queries as helper
import credential_proxy
import test_billing_catalogue

PROJECT = "job-project"
JOB_ID = "ka_billing_" + "c" * 40
COLUMNS = [{"name": "service", "type": "STRING"}, {"name": "net", "type": "NUMERIC"}]
PARAMS = ["from=2026-11-01", "to=2026-11-30", "group=service"]


class Reply:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


def refused(status, code, **more):
    return Reply(status, {"status": "refused", "code": code, "message": f"words for {code}", **more})


class Broker:
    """A session whose answers are scripted; records every request."""

    def __init__(self, *, configured=True):
        self.requests = []
        self.probe = (
            refused(403, billing_export.CODE_WRONG_PROJECT, jobProject=PROJECT)
            if configured
            else refused(403, billing_export.CODE_NOT_CONFIGURED)
        )
        self.posts = [Reply(200, {"jobId": JOB_ID, "bytesBilled": 1024, "columns": COLUMNS, "rows": [["a", "1"]], "totalRows": "1", "moreRows": False})]
        self.pages = []

    def get(self, url, *, params=None, timeout=None):
        self.requests.append(("GET", url, params))
        if helper.PROBE_PROJECT in url:
            return self.probe
        return self.pages.pop(0)

    def post(self, url, *, json, timeout=None):
        self.requests.append(("POST", url, json))
        answer = self.posts.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def posted(self):
        return [request for request in self.requests if request[0] == "POST"]


def run(argv, broker):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = helper.main(argv, session=broker)
    return code, out.getvalue(), err.getvalue()


class CatalogueCopyTest(unittest.TestCase):
    def test_the_helpers_copy_is_the_brokers_catalogue(self):
        self.assertEqual(billing_catalogue.describe(), helper.CATALOGUE)

    def test_the_codes_and_keys_are_the_brokers(self):
        self.assertEqual(billing_export.CODE_NOT_CONFIGURED, helper.CODE_NOT_CONFIGURED)
        self.assertEqual(billing_export.CODE_WRONG_PROJECT, helper.CODE_WRONG_PROJECT)
        self.assertEqual(billing_export.CODE_FAILED, helper.CODE_FAILED)
        self.assertEqual(credential_proxy.BILLING_SETTING_INVALID_CODE, helper.CODE_SETTING_INVALID)
        self.assertEqual(billing_export.KEY_JOB_PROJECT, helper.KEY_JOB_PROJECT)
        self.assertRegex(helper.PROBE_JOB_ID, billing_export.JOB_ID_SHAPE)
        self.assertEqual(
            {billing_export.KEY_QUERY_NAME, billing_export.KEY_PARAMETERS, billing_export.KEY_REQUEST_ID},
            set(billing_export.REQUEST_KEYS),
        )

    def test_list_prints_every_query_with_its_parameters_and_asks_nobody(self):
        broker = Broker()
        code, out, _ = run(["list"], broker)
        self.assertEqual(helper.EXIT_OK, code)
        for query in billing_catalogue.describe():
            self.assertIn(query["name"] + ":", out)
        self.assertEqual([], broker.requests)


class StatusTest(unittest.TestCase):
    def test_a_configured_install_says_so_and_names_the_job_project(self):
        broker = Broker()
        code, out, _ = run(["status"], broker)
        self.assertEqual(helper.EXIT_OK, code)
        self.assertIn(PROJECT, out)
        self.assertEqual(1, len(broker.requests))
        self.assertIn(f"/projects/{helper.PROBE_PROJECT}/queries/{helper.PROBE_JOB_ID}", broker.requests[0][1])

    def test_an_install_without_the_setting_says_so_with_its_own_exit_code(self):
        code, out, _ = run(["status"], Broker(configured=False))
        self.assertEqual(helper.EXIT_NOT_CONFIGURED, code)
        self.assertIn("not configured", out)
        self.assertIn("list prices", out)

    def test_a_setting_the_broker_cannot_use_is_not_reported_as_configured(self):
        broker = Broker()
        broker.probe = refused(503, helper.CODE_SETTING_INVALID)
        code, out, _ = run(["status"], broker)
        self.assertEqual(helper.EXIT_NOT_CONFIGURED, code)
        self.assertIn("not usable", out)

    def test_any_other_answer_is_an_error_and_not_a_no(self):
        for probe in (Reply(403, {"code": "CALLER_ROLE_FORBIDDEN"}), Reply(502, None), Reply(200, {})):
            with self.subTest(status=probe.status_code):
                broker = Broker()
                broker.probe = probe
                code, out, err = run(["status"], broker)
                self.assertEqual(helper.EXIT_ERROR, code)
                self.assertEqual("", out)
                self.assertIn("did not say", err)


class RunTest(unittest.TestCase):
    def test_a_query_is_one_post_to_the_job_project_with_a_request_id(self):
        broker = Broker()
        code, out, _ = run(["run", "cost_by", *[x for p in PARAMS for x in ("--param", p)], "--format", "json"], broker)
        self.assertEqual(helper.EXIT_OK, code)
        (_, url, body), = broker.posted()
        self.assertEqual(f"{helper.BIGQUERY_BASE_URL}/projects/{PROJECT}/jobs", url)
        self.assertEqual("cost_by", body["queryName"])
        self.assertEqual({"from": "2026-11-01", "to": "2026-11-30", "group": "service"}, body["parameters"])
        self.assertIsNone(billing_export.check_request_body(body))
        result = json.loads(out)
        self.assertEqual([["a", "1"]], result["rows"])
        self.assertIs(True, result["complete"])
        self.assertEqual(JOB_ID, result["jobId"])
        self.assertIn("Not list prices", result["note"])

    def test_a_count_is_sent_as_a_whole_number(self):
        query = helper._query_named("top_cost_lines")
        required = [p["name"] for p in query["parameters"] if p["required"]]
        pairs = [f"{name}=2026-11-01" for name in required] + ["count=5"]
        self.assertEqual(5, helper.parse_parameters(query, pairs)["count"])
        with self.assertRaises(helper.HelperError):
            helper.parse_parameters(query, [f"{name}=2026-11-01" for name in required] + ["count=five"])
        with self.assertRaises(helper.HelperError):
            helper.parse_parameters(query, [f"{name}=2026-11-01" for name in required] + ["count=\u00b2"])

    def test_a_misspelt_query_or_parameter_costs_no_request(self):
        for argv in (
            ["run", "cost_per", "--param", "group=service"],
            ["run", "cost_by", "--param", "grp=service"],
            ["run", "cost_by", "--param", "group"],
            ["run", "cost_by", "--param", "group=service"],
            ["run", "cost_by", *[x for p in PARAMS for x in ("--param", p)], "--max-rows", "0"],
        ):
            with self.subTest(argv=argv[1:4]):
                broker = Broker()
                code, _, err = run(argv, broker)
                self.assertEqual(helper.EXIT_ERROR, code)
                self.assertEqual([], broker.requests)
                self.assertIn("billing_export_queries:", err)

    def test_an_install_without_the_setting_runs_nothing(self):
        broker = Broker(configured=False)
        code, out, err = run(["run", "cost_by", *[x for p in PARAMS for x in ("--param", p)]], broker)
        self.assertEqual(helper.EXIT_NOT_CONFIGURED, code)
        self.assertEqual([], broker.posted())
        self.assertIn("not configured", err)

    def test_further_pages_are_read_until_no_rows_remain(self):
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": [["a", "1"]], "totalRows": "3", "moreRows": True, "pageToken": "t1"})]
        broker.pages = [
            Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": [["b", "2"]], "moreRows": True, "pageToken": "t2"}),
            Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": [["c", "3"]], "moreRows": False}),
        ]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=100)
        self.assertEqual([["a", "1"], ["b", "2"], ["c", "3"]], result["rows"])
        self.assertIs(True, result["complete"])
        gets = [request for request in broker.requests if request[0] == "GET"]
        self.assertEqual(["t1", "t2"], [params["pageToken"] for _, _, params in gets])
        self.assertTrue(all(JOB_ID in url for _, url, _ in gets))
        self.assertEqual(1, len(broker.posted()))

    def test_a_result_cut_at_max_rows_says_it_is_not_complete(self):
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": [["a", "1"], ["b", "2"]], "totalRows": "9", "moreRows": True, "pageToken": "t1"})]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=2)
        self.assertIs(False, result["complete"])
        self.assertEqual(2, len(result["rows"]))
        self.assertIn("NOT complete", helper.render_markdown(result))

    def test_a_whole_first_answer_cut_at_max_rows_says_it_is_not_complete(self):
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": [["a", "1"], ["b", "2"], ["c", "3"]], "totalRows": "3", "moreRows": False})]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=2)
        self.assertIs(False, result["complete"])
        self.assertEqual([["a", "1"], ["b", "2"]], result["rows"])
        self.assertIn("2 of 3 row(s)", helper.render_markdown(result))

    def test_the_helpers_row_limit_is_the_catalogues(self):
        self.assertEqual(billing_catalogue.MAX_ROWS, helper.QUERY_ROW_LIMIT)
        counted = {
            name
            for name, parameters in test_billing_catalogue.REQUESTS.items()
            if test_billing_catalogue.plan(name, parameters).sql.endswith("LIMIT @count")
        }
        self.assertEqual(counted, set(helper.CALLER_COUNTED_QUERIES))

    def test_a_result_that_fills_the_statements_limit_says_it_is_not_complete(self):
        # BigQuery pages only the rows the LIMIT kept: no page token, totalRows of the limit.
        rows = [[str(i), "1"] for i in range(helper.QUERY_ROW_LIMIT)]
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": rows, "totalRows": str(len(rows)), "moreRows": False})]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=helper.DEFAULT_MAX_ROWS)
        self.assertIs(False, result["complete"])
        self.assertEqual(helper.QUERY_ROW_LIMIT, len(result["rows"]))
        shown = helper.render_markdown(result)
        self.assertIn("NOT complete; do not total it", shown)
        self.assertNotIn("all of the result", shown)

    def test_one_row_under_the_statements_limit_is_complete(self):
        rows = [[str(i), "1"] for i in range(helper.QUERY_ROW_LIMIT - 1)]
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": rows, "totalRows": str(len(rows)), "moreRows": False})]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=helper.DEFAULT_MAX_ROWS)
        self.assertIs(True, result["complete"])

    def test_a_count_the_caller_gave_is_not_a_cut(self):
        rows = [[str(i), "1"] for i in range(helper.QUERY_ROW_LIMIT)]
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": rows, "totalRows": str(len(rows)), "moreRows": False})]
        result = helper.run_query(broker, PROJECT, "top_cost_lines", {}, max_rows=helper.DEFAULT_MAX_ROWS)
        self.assertIs(True, result["complete"])

    def test_a_timestamp_cell_is_shown_as_a_utc_time(self):
        broker = Broker()
        columns = [{"name": "service", "type": "STRING"}, {"name": "data_loaded_until", "type": "TIMESTAMP"}]
        broker.posts = [Reply(200, {"jobId": JOB_ID, "columns": columns, "rows": [["a", "1.796409013209996E9"], ["b", None], ["c", "soon"]], "totalRows": "3", "moreRows": False})]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=10)
        self.assertEqual([["a", "2026-12-04T18:30:13Z"], ["b", None], ["c", "soon"]], result["rows"])

    def test_a_first_answer_with_no_rows_is_read_through_the_results_route(self):
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "bytesBilled": 1, "rowsOmitted": True, "moreRows": True})]
        broker.pages = [
            refused(502, helper.CODE_FAILED),
            Reply(200, {"jobId": JOB_ID, "columns": COLUMNS, "rows": [["a", "1"]], "totalRows": "1", "moreRows": False}),
        ]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=100)
        self.assertEqual([["a", "1"]], result["rows"])
        self.assertEqual(COLUMNS, result["columns"])
        sizes = [int(params["maxResults"]) for kind, _, params in broker.requests if kind == "GET"]
        self.assertEqual([100, 100], sizes)
        self.assertEqual(1, len(broker.posted()))

    def test_a_page_that_stays_too_large_ends_with_an_error_and_no_second_query(self):
        broker = Broker()
        broker.posts = [Reply(200, {"jobId": JOB_ID, "rowsOmitted": True, "moreRows": True})]
        broker.pages = [refused(502, helper.CODE_FAILED) for _ in range(10)]
        with self.assertRaises(helper.HelperError):
            helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=10_000)
        self.assertEqual(1, len(broker.posted()))
        self.assertLess(len(broker.requests), 8)

    def test_a_broken_connection_is_asked_once_more_with_the_same_request_id(self):
        broker = Broker()
        broker.posts = [ConnectionError("reset"), broker.posts[0]]
        result = helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=10)
        first, second = broker.posted()
        self.assertEqual(first[2]["requestId"], second[2]["requestId"])
        self.assertEqual(JOB_ID, result["jobId"])
        broker = Broker()
        broker.posts = [ConnectionError("reset"), ConnectionError("reset")]
        with self.assertRaises(ConnectionError):
            helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=10)
        self.assertEqual(2, len(broker.posted()))

    def test_a_refusal_or_a_deadline_cancel_is_not_asked_again(self):
        for status, code in (
            (504, billing_export.CODE_TIMED_OUT),
            (429, billing_export.CODE_DAILY_BUDGET),
            (429, billing_export.CODE_IN_FLIGHT),
            (403, billing_export.CODE_OVER_QUERY_LIMIT),
            (403, billing_export.CODE_PERMISSION),
            (400, billing_export.CODE_REFUSED),
        ):
            with self.subTest(code=code):
                broker = Broker()
                broker.posts = [refused(status, code)]
                code_out, out, err = run(["run", "cost_by", *[x for p in PARAMS for x in ("--param", p)]], broker)
                self.assertEqual(helper.EXIT_ERROR, code_out)
                self.assertEqual(1, len(broker.posted()))
                self.assertIn(code, err)
                self.assertEqual("", out)

    def test_two_runs_of_the_same_query_are_two_request_ids(self):
        broker = Broker()
        broker.posts = broker.posts * 2
        helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=10)
        helper.run_query(broker, PROJECT, "cost_by", {}, max_rows=10)
        first, second = broker.posted()
        self.assertNotEqual(first[2]["requestId"], second[2]["requestId"])

    def test_the_markdown_names_the_figures_as_billed(self):
        code, out, _ = run(["run", "cost_by", *[x for p in PARAMS for x in ("--param", p)]], Broker())
        self.assertEqual(helper.EXIT_OK, code)
        self.assertIn("| service | net |", out)
        self.assertIn("all of the result", out)
        self.assertIn("Not list prices", out)


if __name__ == "__main__":
    unittest.main()
