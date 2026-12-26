"""The broker's two billing export routes, driven over a real socket.

`billing_export.Runner` has its own tests. These hold what the handler adds in
front of it and around it: who may call, what is refused before the runner is
asked, what the runner is handed, how its calls leave the broker, and what the
caller and the log get back.
"""

from __future__ import annotations

import json
import unittest
from http import HTTPStatus

import api_policy
import billing_export
import credential_proxy
from credential_proxy import CredentialProxyHandler
import test_credential_proxy_api

PROJECT = "kagents-dev"
JOB_ID = "ka_billing_" + "a" * 40
QUERY_PATH = f"/v1/gcp/bigquery.googleapis.com/bigquery/v2/projects/{PROJECT}/jobs"
RESULTS_PATH = f"/v1/gcp/bigquery.googleapis.com/bigquery/v2/projects/{PROJECT}/queries/{JOB_ID}"
REQUEST = {"queryName": "cost_by", "parameters": {"group": "service"}, "requestId": "r" * 16}
SETTING = {
    "installId": "install-uid",
    "jobProject": PROJECT,
    "location": "US",
    "standardTable": {"table": f"{PROJECT}.billing.gcp_billing_export_v1_X"},
    "detailedTable": None,
    "maxBytesBilledPerQuery": 20 * 1024 * 1024,
    "maxBytesBilledPerDay": 1024 * 1024 * 1024,
}


class RecordingRunner:
    """Stands in for the runner: records what it was handed and answers as told."""

    def __init__(self, setting):
        self.setting = setting
        self.queries = []
        self.results = []
        self.outcome = billing_export.Outcome(HTTPStatus.OK, {"jobId": JOB_ID, "rows": []}, job_id=JOB_ID, bytes_billed=10)
        # (method, path, query, body, seconds) to send through the handler's call, or None.
        self.send = None
        self.answer = None
        self.failure = None

    def _maybe_call(self, call):
        if self.send is None:
            return
        try:
            self.answer = call(*self.send)
        except billing_export.UpstreamFailure as failure:
            self.failure = failure

    def run_query(self, body, call):
        self.queries.append(body)
        self._maybe_call(call)
        return self.outcome

    def read_results(self, job_id, query, call):
        self.results.append((job_id, query))
        self._maybe_call(call)
        return self.outcome


class BillingExportRoutesOverTheSocketTest(unittest.TestCase):
    setUp_relay = test_credential_proxy_api.ApiRelayOverTheSocketTest.setUp
    _restore = staticmethod(test_credential_proxy_api.ApiRelayOverTheSocketTest._restore)
    _request = test_credential_proxy_api.ApiRelayOverTheSocketTest._request
    CALLER = test_credential_proxy_api.ApiRelayOverTheSocketTest.CALLER
    BROKER_POD = test_credential_proxy_api.ApiRelayOverTheSocketTest.BROKER_POD

    def setUp(self):
        self.setUp_relay()
        for attribute in ("billing_runner", "billing_setting_invalid"):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.runner = RecordingRunner(billing_export.parse_setting(SETTING))
        CredentialProxyHandler.billing_runner = self.runner
        CredentialProxyHandler.billing_setting_invalid = False

    def _query(self, body=None, **kwargs):
        sent = json.dumps(REQUEST if body is None else body).encode()
        headers = {"Content-Type": "application/json", "Content-Length": str(len(sent))}
        status, _, answer = self._request(QUERY_PATH, method="POST", headers=headers, body=sent, **kwargs)
        return status, json.loads(answer)

    def _results(self, query="", **kwargs):
        status, _, answer = self._request(RESULTS_PATH + query, **kwargs)
        return status, json.loads(answer)

    def test_a_query_reaches_the_runner_as_the_checked_body_and_its_outcome_is_the_answer(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, answer = self._query()
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual({"jobId": JOB_ID, "rows": []}, answer)
        self.assertEqual([REQUEST], self.runner.queries)
        self.assertEqual([], self.upstream_requests)
        line = next(record for record in logs.records if record.getMessage().startswith("api billing "))
        message = line.getMessage()
        self.assertIn(f"rule={api_policy.BILLING_QUERY_RULE}", message)
        self.assertIn("status=200 code=ok", message)
        self.assertIn(f"job={JOB_ID} bytes_billed=10", message)

    def test_a_refusal_from_the_runner_is_answered_with_its_status_and_code(self):
        self.runner.outcome = billing_export.Outcome(
            HTTPStatus.TOO_MANY_REQUESTS,
            {"error": "the day's budget is used", "code": billing_export.CODE_DAILY_BUDGET},
            billing_export.CODE_DAILY_BUDGET,
        )
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, answer = self._query()
        self.assertEqual(HTTPStatus.TOO_MANY_REQUESTS, status)
        self.assertEqual(billing_export.CODE_DAILY_BUDGET, answer["code"])
        self.assertTrue(any(f"code={billing_export.CODE_DAILY_BUDGET}" in r.getMessage() for r in logs.records))

    def test_an_install_with_no_billing_setting_is_told_so_and_nothing_runs(self):
        CredentialProxyHandler.billing_runner = None
        for send in (self._query, self._results):
            with self.subTest(route=send.__name__):
                status, answer = send()
                self.assertEqual(HTTPStatus.FORBIDDEN, status)
                self.assertEqual(billing_export.CODE_NOT_CONFIGURED, answer["code"])
                self.assertEqual(billing_export.RULE_NOT_CONFIGURED, answer["rule"])
        self.assertEqual([], self.upstream_requests)

    def test_a_setting_file_that_did_not_parse_refuses_both_routes(self):
        CredentialProxyHandler.billing_setting_invalid = True
        for send in (self._query, self._results):
            with self.subTest(route=send.__name__):
                status, answer = send()
                self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
                self.assertEqual(credential_proxy.BILLING_SETTING_INVALID_CODE, answer["code"])
        self.assertEqual([], self.runner.queries + self.runner.results)

    def test_a_path_that_names_another_project_is_refused_before_the_runner(self):
        other = QUERY_PATH.replace(PROJECT, "another-project")
        sent = json.dumps(REQUEST).encode()
        status, _, answer = self._request(
            other, method="POST", headers={"Content-Length": str(len(sent))}, body=sent
        )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual(billing_export.CODE_WRONG_PROJECT, json.loads(answer)["code"])
        self.assertEqual(PROJECT, json.loads(answer)["jobProject"])
        status, _, answer = self._request(RESULTS_PATH.replace(PROJECT, "another-project"))
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual(PROJECT, json.loads(answer)["jobProject"])
        self.assertEqual([], self.runner.queries + self.runner.results)

    def test_a_body_that_carries_sql_is_refused_by_the_route_check(self):
        for extra in ({"query": "SELECT 1"}, {"configuration": {"query": {"query": "SELECT 1"}}}):
            with self.subTest(extra=sorted(extra)):
                status, answer = self._query({**REQUEST, **extra})
                self.assertEqual(HTTPStatus.FORBIDDEN, status)
                self.assertEqual(api_policy.RULE_BODY, answer["rule"])
                self.assertNotIn("SELECT", json.dumps(answer))
        self.assertEqual([], self.runner.queries)

    def test_only_the_shell_role_reaches_either_route(self):
        for token in ("chat-token", "session-token"):
            with self.subTest(token=token):
                self.assertEqual(HTTPStatus.FORBIDDEN, self._query(token=token)[0])
                self.assertEqual(HTTPStatus.FORBIDDEN, self._results(token=token)[0])
        self.assertEqual([], self.runner.queries + self.runner.results)

    def test_the_results_route_hands_the_runner_the_job_id_and_the_two_query_keys(self):
        status, _ = self._results("?maxResults=10&pageToken=abc")
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual([(JOB_ID, {"maxResults": ["10"], "pageToken": ["abc"]})], self.runner.results)

    def test_the_results_route_refuses_any_other_query_key(self):
        for query in ("?location=EU", "?maxResults=10&maxResults=20", "?maxResults=0", "?timeoutMs=1"):
            with self.subTest(query=query):
                status, answer = self._results(query)
                self.assertEqual(HTTPStatus.BAD_REQUEST, status)
                self.assertEqual(billing_export.CODE_REFUSED, answer["code"])
        self.assertEqual([], self.runner.results)

    def test_a_call_of_the_runner_leaves_on_the_brokers_credential_with_its_own_body(self):
        self.reply["body"] = b'{"jobReference":{"jobId":"x"}}'
        self.runner.send = ("POST", f"projects/{PROJECT}/jobs", {"location": "US"}, {"dryRun": True}, 5.0)
        self._query()
        self.assertEqual(["bigquery.googleapis.com"], self.relay.hosts)
        (path, headers), = self.upstream_requests
        self.assertEqual(f"/bigquery/v2/projects/{PROJECT}/jobs?location=US", path)
        self.assertEqual("Bearer broker-token", headers["Authorization"])
        self.assertEqual("application/json", headers["Content-Type"])
        self.assertEqual([b'{"dryRun":true}'], self.upstream_bodies)
        self.assertEqual(
            billing_export.Response(HTTPStatus.OK, {"jobReference": {"jobId": "x"}}, False), self.runner.answer
        )

    def test_a_get_of_the_runner_carries_no_body_and_an_error_status_comes_back_parsed(self):
        self.reply.update(status=403, body=b'{"error":{"message":"denied"}}')
        self.runner.send = ("GET", f"projects/{PROJECT}/jobs/{JOB_ID}", {}, None, 5.0)
        self._results()
        (path, _), = self.upstream_requests
        self.assertEqual(f"/bigquery/v2/projects/{PROJECT}/jobs/{JOB_ID}", path)
        self.assertEqual([], self.upstream_bodies)
        self.assertEqual(HTTPStatus.FORBIDDEN, self.runner.answer.status)
        self.assertEqual({"error": {"message": "denied"}}, self.runner.answer.body)

    def test_a_call_that_outlives_its_own_deadline_is_a_timed_out_failure(self):
        self.reply["delay"] = 1.0
        self.runner.send = ("GET", f"projects/{PROJECT}/jobs/{JOB_ID}", {}, None, 0.2)
        self._results()
        self.assertIsNotNone(self.runner.failure)
        self.assertTrue(self.runner.failure.timed_out)

    def test_an_answer_that_is_not_json_reaches_the_runner_as_no_body(self):
        self.reply.update(content_type="text/html", body=b"<html>")
        self.runner.send = ("GET", f"projects/{PROJECT}/jobs/{JOB_ID}", {}, None, 5.0)
        self._results()
        self.assertIsNone(self.runner.answer.body)


if __name__ == "__main__":
    unittest.main()
