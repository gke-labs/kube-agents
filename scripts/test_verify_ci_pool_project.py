#!/usr/bin/env python3
"""Unit tests for verify_ci_pool_project.py."""

import argparse
import base64
import builtins
import importlib.util
import inspect
import io
import fnmatch
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest

import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import yaml

import eval_rosters
import validate_bench_cases
import verify_ci_pool_project as checker

# The repository root, for `tests.testing`: a direct run has only this directory on the path.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.testing import no_live_gcloud  # noqa: E402


def setUpModule():
    # No test here runs the real gcloud: a gcloud call that a test leaves
    # unstubbed goes to a stand-in, and the stand-in fails the module.
    global _NO_GCLOUD
    _NO_GCLOUD = no_live_gcloud.install()


def tearDownModule():
    _NO_GCLOUD.uninstall()


class TestNoLiveGcloud(unittest.TestCase):
    def test_no_test_in_this_module_can_run_the_real_gcloud(self):
        no_live_gcloud.assert_in_force(self, _NO_GCLOUD)


def _ok(stdout: str):
    return (0, stdout, "")


def _fail(stderr: str = "boom"):
    return (1, "", stderr)


class RunCmdTest(unittest.TestCase):
    def test_timeout_reports_124_and_does_not_raise(self):
        with mock.patch.object(
            subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["gcloud"], timeout=120)
        ):
            rc, out, err = checker.run_cmd(["gcloud", "projects", "describe", "p"])
        self.assertEqual(rc, 124)
        self.assertEqual(out, "")
        self.assertIn("timed out", err)

    def test_missing_binary_reports_127(self):
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("no gcloud")):
            rc, _, err = checker.run_cmd(["gcloud"])
        self.assertEqual(rc, 127)
        self.assertIn("no gcloud", err)

    def test_passes_timeout_through_to_subprocess(self):
        completed = subprocess.CompletedProcess(args=["gcloud"], returncode=0, stdout="x", stderr="")
        with mock.patch.object(subprocess, "run", return_value=completed) as run:
            checker.run_cmd(["gcloud"])
        self.assertEqual(run.call_args.kwargs["timeout"], checker.DEFAULT_TIMEOUT_SECONDS)


class DenialClassifierTest(unittest.TestCase):
    """_denial_reason separates "I was refused" from "it is not there".

    Every string below is what the tool actually prints, because the whole
    classifier is a claim about the wording of messages written elsewhere. A
    hand-invented denial string would only prove the regex matches itself.

    _unread_reason adds a third category between the two: TRANSIENTS are not
    refusals, and the resource was not read, so they must fail the first test
    and pass the third.
    """

    REFUSALS = (
        # Captured 2026-12-09 from a project the reading account holds nothing on.
        "ERROR: (gcloud.pubsub.topics.list) [x@example.com] does not have permission to access projects instance "
        "[p] (or it may not exist): User not authorized to perform this action.",
        "ERROR: (gcloud.logging.sinks.list) [x@example.com] does not have permission to access projects instance "
        "[p] (or it may not exist): Permission 'logging.sinks.list' denied on resource '//logging.googleapis.com/projects/p' (or it may not exist).",
        "ERROR: (gcloud.artifacts.repositories.describe) PERMISSION_DENIED: Permission "
        "'artifactregistry.repositories.get' denied on resource '...' (or it may not exist).",
        "ERROR: (gcloud.container.clusters.list) ResponseError: code=403, message=Required "
        '"container.clusters.list" permission(s) for "projects/kube-agents-evals-6".',
        "ERROR: (gcloud.storage.buckets.describe) HTTPError 403: x@google.com does not have "
        "storage.buckets.get access to the Google Cloud Storage bucket.",
        # The Compute API's form, as the pool scan saw it on every project after
        # the forge pieces check landed (#4430): no status code, no "denied".
        "ERROR: (gcloud.compute.addresses.describe) Could not fetch resource:\n"
        " - Required 'compute.addresses.get' permission for "
        "'projects/kube-agents-evals-6/regions/us-central1/addresses/forge-ghes'",
        # The DNS API's form, from the same scan.
        "ERROR: (gcloud.dns.managed-zones.describe) HTTPError 403: Forbidden. This command is "
        "authenticated as x@y.iam.gserviceaccount.com using the credentials in ...",
        # The KMS and Service Usage entries are the gRPC form those APIs
        # print, as the checks' own tests below stub it; the scan has not met
        # either refusal, so these are the stubs and not observed lines.
        "ERROR: (gcloud.kms.keys.versions.list) PERMISSION_DENIED: Permission denied on resource",
        "ERROR: (gcloud.services.list) PERMISSION_DENIED: Permission denied to list services",
        # The Secret Manager and API Keys refusals check_gemini_api_key reads
        # through; the same gRPC form, stubbed, not observed.
        "ERROR: (gcloud.secrets.versions.list) PERMISSION_DENIED: Permission "
        "'secretmanager.versions.list' denied for resource "
        "'projects/kube-agents-evals-6/secrets/kube-agents-eval-gemini-api-key' (or it may not exist).",
        "ERROR: (gcloud.services.api-keys.list) PERMISSION_DENIED: Permission 'apikeys.keys.list' "
        "denied on resource '//apikeys.googleapis.com/projects/kube-agents-evals-6/locations/global' (or it may not exist).",
        "ERROR: (gcloud.projects.describe) User [x] does not have permission to access projects "
        "instance [y] (or it may not exist)",
        # Observed on 2026-08-27 against an existing SA in kube-agents-evals-6.
        "ERROR: (gcloud.iam.service-accounts.get-iam-policy) PERMISSION_DENIED: Permission "
        "'iam.serviceAccounts.getIamPolicy' denied on resource "
        "'//iam.googleapis.com/projects/-/serviceAccounts/113405042032614536240' (or it may not exist).",
        "gh: Resource not accessible by integration (HTTP 403)",
        # gh wraps every API error as `gh: <message> (HTTP <code>)`; the entry
        # above is an observed instance of that wrapper, and the message half
        # varies with the endpoint and matches none of the other patterns. Both
        # of these reach check_github_repo_and_app on a token that is scoped but
        # not SSO-authorised for the org.
        "gh: Must have admin rights to Repository. (HTTP 403)",
        "gh: Resource protected by organization SAML enforcement. You must grant your OAuth "
        "token access to this organization. (HTTP 403)",
    )

    ABSENCES = (
        "ERROR: (gcloud.storage.buckets.describe) HTTPError 404: The specified bucket does not exist.",
        "ERROR: (gcloud.artifacts.repositories.describe) NOT_FOUND: Repository does not exist",
        "ERROR: (gcloud.kms.keys.describe) NOT_FOUND: CryptoKey not found",
        # The Compute and DNS not-found forms, which the Compute refusal
        # pattern must not reach.
        "ERROR: (gcloud.compute.addresses.describe) Could not fetch resource:\n"
        " - The resource 'projects/kube-agents-evals-6/regions/us-central1/addresses/forge-ghes' was not found",
        "ERROR: (gcloud.dns.managed-zones.describe) HTTPError 404: The 'parameters.managedZone' "
        "resource named 'eval-internal' does not exist.",
        # Observed on 2026-08-27. An absent service account answers NOT_FOUND
        # even when the caller cannot read the project it would live in, so the
        # two SA checks may still report a genuinely missing GSA as missing.
        "ERROR: (gcloud.iam.service-accounts.get-iam-policy) NOT_FOUND: Unknown service account.",
        "boom",
    )

    # Read did not happen, and permissions were not the reason.
    TRANSIENTS = (
        "timed out after 120s: gcloud projects describe p",
        # A failure that said nothing (gcloud killed by a signal): no line
        # says the resource is absent.
        "",
        # A token the API rejected: the credential lapsed mid-run, as the
        # refresh failures above, printed as the gRPC status or as a 401.
        "ERROR: (gcloud.iam.service-accounts.get-iam-policy) UNAUTHENTICATED: Request had invalid authentication credentials. Expected OAuth 2 access token.",
        "ERROR: (gcloud.storage.buckets.describe) HTTPError 401: Invalid Credentials",
        # Observed 2026-08-27 from a gcloud whose refresh token had lapsed. The
        # account still printed as ACTIVE under `gcloud auth list`, which is the
        # case check_toolchain's docstring says it cannot catch.
        "ERROR: (gcloud.projects.describe) There was a problem refreshing your current auth "
        "tokens: ('invalid_grant: Bad Request', {'error': 'invalid_grant', "
        "'error_description': 'Bad Request'})",
        "ERROR: (gcloud.container.clusters.list) Reauthentication required.",
        # A retry-later status, in the shapes gcloud prints one.
        "ERROR: (gcloud.projects.get-iam-policy) HttpError accessing <https://cloudresourcemanager.googleapis.com/v1/projects/p:getIamPolicy?alt=json>: response: <{'status': '429'}>, content <{\"error\": {\"code\": 429, \"message\": \"Quota exceeded\"}}>",
        "ERROR: (gcloud.container.clusters.list) ResponseError: code=503, message=The service is currently unavailable.",
        "ERROR: (gcloud.artifacts.repositories.describe) INTERNAL: Internal error encountered.",
        # A transport failure: gcloud never got an answer, under whichever
        # class the transport in use raised.
        "ERROR: gcloud crashed (ConnectionError): HTTPSConnectionPool(host='cloudresourcemanager.googleapis.com', port=443): Max retries exceeded with url: /v1/projects/p (Caused by NewConnectionError('Temporary failure in name resolution'))",
        "ERROR: gcloud crashed (ServerNotFoundError): Unable to find the server at cloudresourcemanager.googleapis.com",
        "ERROR: gcloud crashed (TransportError): HTTPSConnectionPool(host='oauth2.googleapis.com', port=443): Max retries exceeded (Caused by NewConnectionError('[Errno 111] Connection refused'))",
        "ERROR: gcloud crashed (ChunkedEncodingError): ('Connection broken: IncompleteRead(0 bytes read)', IncompleteRead(0 bytes read))",
        "ERROR: gcloud crashed (ProxyError): HTTPSConnectionPool(host='container.googleapis.com', port=443): Max retries exceeded",
        "ERROR: gcloud crashed (ConnectionAbortedError): [Errno 53] Software caused connection abort",
        "ERROR: gcloud crashed (TimeoutError): [Errno 60] Operation timed out",
        "ERROR: gcloud crashed (MaxRetryError): HTTPSConnectionPool(host='iam.googleapis.com', port=443): Max retries exceeded (Caused by ReadTimeoutError(\"HTTPSConnectionPool(host='iam.googleapis.com', port=443): Read timed out.\"))",
        # Any other gcloud crash: it never returned the resource's state.
        "ERROR: gcloud crashed (OSError): [Errno 28] No space left on device",
        "ERROR: gcloud crashed (OperationalError): unable to open database file",
        # A server-side timeout, in the same STATUS form as a quota reply.
        "ERROR: (gcloud.artifacts.repositories.describe) DEADLINE_EXCEEDED: Deadline expired before operation could complete.",
        "ERROR: gcloud crashed (SSLError): [SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] decryption failed",
        "ERROR: gcloud crashed (ReadTimeout): HTTPSConnectionPool(host='container.googleapis.com', port=443): Read timed out.",
    )
    # A disabled API: gcloud's PERMISSION_DENIED with reason SERVICE_DISABLED.
    # The general classifier keeps it a refusal; check_gemini_api_key alone
    # reads it as absence (GEMINI_KEY_SERVICE_DISABLED): on a project the key
    # script never ran against, these two APIs are off.
    SERVICE_DISABLED = (
        "ERROR: (gcloud.services.api-keys.list) PERMISSION_DENIED: API Keys API has not been used in "
        "project 123456789012 before or it is disabled. Enable it by visiting "
        "https://console.developers.google.com/apis/api/apikeys.googleapis.com/overview?project=123456789012 "
        "then retry. If you enabled this API recently, wait a few minutes for the action to propagate to "
        "our systems and retry. This command is authenticated as x@y.iam.gserviceaccount.com using the "
        "credentials in ..., specified by the [auth/credential_file_override] property.\n"
        "- '@type': type.googleapis.com/google.rpc.ErrorInfo\n"
        "  domain: googleapis.com\n"
        "  metadata:\n"
        "    consumer: projects/123456789012\n"
        "    service: apikeys.googleapis.com\n"
        "  reason: SERVICE_DISABLED",
        "ERROR: (gcloud.secrets.versions.list) PERMISSION_DENIED: Secret Manager API has not been used in "
        "project 123456789012 before or it is disabled. Enable it by visiting "
        "https://console.developers.google.com/apis/api/secretmanager.googleapis.com/overview?project=123456789012 "
        "then retry. If you enabled this API recently, wait a few minutes for the action to propagate to "
        "our systems and retry.\n"
        "- '@type': type.googleapis.com/google.rpc.ErrorInfo\n"
        "  domain: googleapis.com\n"
        "  metadata:\n"
        "    consumer: projects/123456789012\n"
        "    service: secretmanager.googleapis.com\n"
        "  reason: SERVICE_DISABLED",
    )

    def test_a_disabled_api_is_a_refusal_and_only_the_gemini_check_reads_it_as_absence(self):
        for err in self.SERVICE_DISABLED:
            with self.subTest(err=err[:60]):
                self.assertIsNotNone(checker._denial_reason(err), err)
                self.assertTrue(checker.GEMINI_KEY_SERVICE_DISABLED.search(err), err)
        for err in self.REFUSALS + self.ABSENCES + self.TRANSIENTS:
            with self.subTest(err=err[:60]):
                self.assertIsNone(checker.GEMINI_KEY_SERVICE_DISABLED.search(err), err)

    # A status code inside a resource name is not a status.
    NUMBERED_ABSENCES = (
        "ERROR: (gcloud.storage.buckets.describe) gs://kube-agents-evals-500-tf-state not found: 404.",
        # The prefix word directly before the digits, or a transport word, inside a name.
        "ERROR: (gcloud.storage.buckets.describe) gs://kube-agents-http500-tf-state not found: 404.",
        "ERROR: (gcloud.kms.keys.describe) NOT_FOUND: CryptoKey projects/p/locations/us-central1/keyRings/code503/cryptoKeys/k not found.",
        "ERROR: (gcloud.kms.keys.describe) NOT_FOUND: CryptoKey projects/p/locations/us-central1/keyRings/readtimeout-ring/cryptoKeys/sslerror not found.",
        "ERROR: (gcloud.projects.describe) NOT_FOUND: Project 'kube-agents-evals-429' not found or deleted.",
        "ERROR: (gcloud.kms.keys.describe) NOT_FOUND: CryptoKey projects/kube-agents-evals-503/locations/us-central1/keyRings/r/cryptoKeys/k not found.",
    )

    def test_a_status_code_in_a_resource_name_is_still_an_absence(self):
        for err in self.NUMBERED_ABSENCES:
            with self.subTest(err=err[:60]):
                self.assertIsNone(checker._unread_reason(err), err)

    def test_refusals_are_recognised(self):
        for err in self.REFUSALS:
            with self.subTest(err=err[:60]):
                self.assertIsNotNone(checker._denial_reason(err), err)

    def test_absences_are_not_mistaken_for_refusals(self):
        for err in self.ABSENCES + self.TRANSIENTS:
            with self.subTest(err=err[:60]):
                self.assertIsNone(checker._denial_reason(err), err)

    def test_a_read_that_did_not_happen_is_never_read_as_absence(self):
        for err in self.REFUSALS + self.TRANSIENTS:
            with self.subTest(err=err[:60]):
                self.assertIsNotNone(checker._unread_reason(err), err)

    def test_a_genuine_absence_stays_an_absence(self):
        for err in self.ABSENCES:
            with self.subTest(err=err[:60]):
                self.assertIsNone(checker._unread_reason(err), err)

    def test_a_refused_services_list_is_an_unread_not_a_pass_in_full(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"projectNumber": "123456"})),
                _fail("ERROR: (gcloud.services.list) RESOURCE_EXHAUSTED: Quota exceeded"),
            ]
            _, result = checker.check_project_and_apis("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual(len(result.warnings), 1)
        self.assertIsInstance(result.warnings[0], checker.Unread)
        self.assertEqual(checker.report_document("kube-agents-evals-3", [result])["checks"][result.name]["unread"], list(result.warnings))

    def test_a_refused_read_is_recorded_as_unread(self):
        details, warnings = [], []
        checker._record_unreadable("ERROR: PERMISSION_DENIED: denied", "missing", "not checked", details, warnings)
        self.assertEqual(details, [])
        self.assertIsInstance(warnings[0], checker.Unread)

    def test_a_timeout_does_not_report_the_resource_as_missing(self):
        # A 120s stall on a bucket that exists used to append "Missing Terraform
        # state bucket" and exit 1. A read that did not happen is not evidence.
        details, warnings = [], []
        self.assertTrue(
            checker._record_unreadable(
                "timed out after 120s: gcloud storage buckets describe gs://p-tf-state",
                "Missing Terraform state bucket",
                "state bucket not checked",
                details,
                warnings,
            )
        )
        self.assertEqual(details, [])
        self.assertEqual(len(warnings), 1)

    def test_a_project_number_containing_403_is_not_a_denial(self):
        # `403` as a bare substring appears in project numbers, bucket names and
        # image digests. Matching it would turn arbitrary absences into
        # "unverified" and quietly stop the script failing anything.
        self.assertIsNone(checker._denial_reason("NOT_FOUND: project 403829105 has no such bucket"))

    def test_record_routes_a_denial_to_warnings_and_keeps_the_check_passing(self):
        details, warnings = [], []
        denied = checker._record_unreadable(
            "PERMISSION_DENIED: nope", "Missing thing", "Thing not checked", details, warnings
        )
        self.assertTrue(denied)
        self.assertEqual([], details)
        self.assertEqual(1, len(warnings))
        self.assertIn("Thing not checked", warnings[0])

    def test_record_routes_an_absence_to_details_and_fails_the_check(self):
        details, warnings = [], []
        denied = checker._record_unreadable(
            "NOT_FOUND", "Missing thing", "Thing not checked", details, warnings
        )
        self.assertFalse(denied)
        self.assertEqual(["Missing thing"], details)
        self.assertEqual([], warnings)


class RequiredApisTest(unittest.TestCase):
    def test_compute_api_is_required(self):
        # bench/tf/fleet declares google_compute_disk directly.
        self.assertIn("compute.googleapis.com", checker.REQUIRED_APIS)

    def test_cloudtrace_api_is_required(self):
        # The observability nightly case reads traces through the broker's
        # relay on roles/cloudtrace.user; a project with the role and the API
        # off fails it with SERVICE_DISABLED, which this check exists to catch.
        self.assertIn("cloudtrace.googleapis.com", checker.REQUIRED_APIS)

    def test_the_gemini_key_apis_are_required(self):
        # The runs under MODEL_PROVIDER=gemini call the Gemini Developer API
        # with a key held in Secret Manager. With Secret Manager off the deploy
        # stops at its FATAL line before Helm; with the Generative Language
        # API off the first agent call fails.
        for api in ("apikeys.googleapis.com", "secretmanager.googleapis.com", "generativelanguage.googleapis.com"):
            self.assertIn(api, checker.REQUIRED_APIS)

    def test_all_apis_enabled_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"projectNumber": "123456"})),
                _ok("\n".join(sorted(checker.REQUIRED_APIS))),
            ]
            number, result = checker.check_project_and_apis("kube-agents-evals-3")
        self.assertEqual(number, "123456")
        self.assertTrue(result.passed, result.details)

    def test_missing_api_is_reported_by_name(self):
        enabled = checker.REQUIRED_APIS - {"compute.googleapis.com"}
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"projectNumber": "123456"})),
                _ok("\n".join(sorted(enabled))),
            ]
            _, result = checker.check_project_and_apis("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("Missing API: compute.googleapis.com", result.details)

    def test_unparseable_project_json_fails_without_raising(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("not json at all")]
            number, result = checker.check_project_and_apis("kube-agents-evals-3")
        self.assertIsNone(number)
        self.assertFalse(result.passed)

    def test_denied_project_describe_is_unverified_not_failed(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail("ERROR: (gcloud.projects.describe) User [x] does not have permission to access "
                      "projects instance [kube-agents-evals-6] (or it may not exist)")
            ]
            number, result = checker.check_project_and_apis("kube-agents-evals-6")
        self.assertIsNone(number)
        self.assertTrue(result.passed, result.details)
        self.assertTrue(result.warnings)

    def test_absent_project_still_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_fail("ERROR: (gcloud.projects.describe) NOT_FOUND: project not found")]
            _, result = checker.check_project_and_apis("kube-agents-evals-99")
        self.assertFalse(result.passed)

    def test_denied_service_list_is_unverified_and_keeps_the_project_number(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"projectNumber": "123456"})),
                _fail("ERROR: (gcloud.services.list) PERMISSION_DENIED: Permission denied to list services"),
            ]
            number, result = checker.check_project_and_apis("kube-agents-evals-6")
        self.assertEqual("123456", number)
        self.assertTrue(result.passed, result.details)
        self.assertIn("not checked", result.message)

    def test_a_timed_out_project_describe_is_unverified_not_failed(self):
        # A read that did not happen, filed the same way whatever stopped it.
        # These two call sites classified with _denial_reason alone until the
        # #1008 review, so a timeout or a mid-run credential expiry reported
        # "Project describe failed" -- exit 1 for a project nothing was learned
        # about, plus two derived checks skipped behind it.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_fail("timed out after 120s: gcloud projects describe p")]
            number, result = checker.check_project_and_apis("kube-agents-evals-6")
        self.assertIsNone(number)
        self.assertTrue(result.passed, result.details)
        self.assertTrue(result.warnings)

    def test_a_lapsed_credential_on_the_service_list_is_unverified_not_failed(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"projectNumber": "123456"})),
                _fail("ERROR: (gcloud.services.list) There was a problem refreshing your current "
                      "auth tokens: ('invalid_grant: Bad Request', {'error': 'invalid_grant'})"),
            ]
            number, result = checker.check_project_and_apis("kube-agents-evals-6")
        self.assertEqual("123456", number)
        self.assertTrue(result.passed, result.details)
        self.assertIn("not checked", result.message)


class GkeAndCmekTest(unittest.TestCase):
    # The listing is `value(name,databaseEncryption.state,managedOpentelemetryConfig.scope,autopilot.enabled)`:
    # tab-separated, an unset column empty. The fleet clusters carry no scope,
    # as bench/tf/fleet creates them, and are not held to a cluster mode.
    def _clusters(
        self, host_state: str, host_scope: str = checker.HOST_OTEL_SCOPE, host_autopilot: str = checker.HOST_AUTOPILOT_ENABLED
    ) -> str:
        return "\n".join(
            [
                f"{checker.HOST_CLUSTER}\t{host_state}\t{host_scope}\t{host_autopilot}",
                "seeded-a\tENCRYPTED\t",
                "seeded-b\tENCRYPTED\t",
                "seeded-c\tENCRYPTED\t",
            ]
        )

    def test_encrypted_host_cluster_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ENCRYPTED")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertTrue(result.passed, result.details)

    def test_all_objects_encryption_enabled_also_passes(self):
        # installer_common.sh accepts both spellings; rejecting the second would
        # fail a correctly configured cluster.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ALL_OBJECTS_ENCRYPTION_ENABLED")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertTrue(result.passed, result.details)

    def test_decrypted_host_cluster_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("DECRYPTED")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertTrue(any("databaseEncryption.state" in d for d in result.details), result.details)

    def test_missing_encryption_column_fails(self):
        clusters = "\n".join([checker.HOST_CLUSTER, "seeded-a", "seeded-b", "seeded-c"])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(clusters), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertTrue(any("unset" in d for d in result.details), result.details)

    def test_host_cluster_without_the_otel_scope_fails_and_names_the_update_command(self):
        # 27 of the 28 pool host clusters on 2026-10-01: CMEK on, no managed
        # OpenTelemetry scope, so the operator wired every install on them with
        # OTEL_SDK_DISABLED=true and Cloud Trace stayed empty. The repair is
        # the one gcloud update, per project.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ENCRYPTED", host_scope="")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-4")
        self.assertFalse(result.passed)
        self.assertIn("managedOpentelemetryConfig.scope", " ".join(run.call_args_list[0].args[0]))
        finding = next(f for f in result.findings if f.id == "gke/host-otel-scope")
        self.assertIn("'unset'", finding.observed)
        self.assertEqual(
            finding.repair,
            "gcloud container clusters update platform-agent-host --project=kube-agents-evals-4 --location=us-central1 "
            "--managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS (docs/ci-pool-projects.md section 2)",
        )
        self.assertNotIn("gke/host-cmek", [f.id for f in result.findings])

    def test_an_autopilot_host_cluster_passes_the_mode_check(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ENCRYPTED")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-4")
        self.assertTrue(result.passed, result.details)
        self.assertIn("autopilot.enabled", " ".join(run.call_args_list[0].args[0]))
        self.assertNotIn("gke/host-autopilot", [f.id for f in result.findings])
        self.assertIn("Autopilot mode", result.message)

    def test_a_standard_host_cluster_fails_with_the_autopilot_finding(self):
        # Three pool projects on 2026-11-11 (#5612): CMEK and scope in place,
        # `autopilot.enabled` unset, an e2-standard-4 node pool. A case leased
        # there grades on other capacity than on the other 37.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ENCRYPTED", host_autopilot="")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals")
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], ["gke/host-autopilot"])
        finding = result.findings[0]
        self.assertIn("Standard", finding.observed)
        self.assertIn("'unset'", finding.observed)
        self.assertIn("Autopilot", finding.observed)
        self.assertTrue(finding.repair.startswith(checker.REPAIR_CONFIRM_PREFIX), finding.repair)
        self.assertIn("docs/ci-pool-projects.md section 2", finding.repair)
        # A recreated host comes back without the scope full-install cannot set.
        self.assertIn("managed-OTel scope", finding.repair)
        self.assertEqual(result.message, "GKE/state resources missing")

    def test_a_host_cluster_reading_false_is_standard_too(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ENCRYPTED", host_autopilot="False")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals")
        self.assertFalse(result.passed)
        finding = next(f for f in result.findings if f.id == "gke/host-autopilot")
        self.assertIn("'False'", finding.observed)

    def test_fleet_clusters_are_not_held_to_a_cluster_mode(self):
        # bench/tf/fleet builds the seeded clusters as it likes; only the host
        # is held to Autopilot. The fixtures' fleet rows carry no mode column.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ENCRYPTED")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-4")
        self.assertEqual(result.findings, [])

    def test_an_unreadable_cluster_listing_leaves_the_mode_unchecked_not_failed(self):
        # The same refusal the issue's survey met on five projects: a 403 is
        # an unperformed read, so the mode is "not checked" (exit 2), never a
        # Standard finding.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail('ERROR: (gcloud.container.clusters.list) ResponseError: code=403, message='
                      'Required "container.clusters.list" permission(s) for "projects/p".'),
                _ok("bucket"),
            ]
            result = checker.check_gke_and_state("kube-agents-evals-36")
        self.assertTrue(result.passed, result.details)
        self.assertNotIn("gke/host-autopilot", [f.id for f in result.findings])
        unread = [w for w in result.warnings if isinstance(w, checker.Unread)]
        self.assertTrue(any("cluster mode" in w for w in unread), result.warnings)
        self.assertIn("not checked", result.message)

    def test_the_mode_the_verifier_requires_is_the_one_provisioning_builds(self):
        # provision_ci_pool_project.sh writes no cluster_mode into its tfvars,
        # so full-install's default decides the host's mode. A pinned
        # "standard" in either place would make every new project fail here.
        script = (pathlib.Path(__file__).resolve().parent / "provision_ci_pool_project.sh").read_text()
        self.assertNotIn("cluster_mode", script)
        variables = (checker._ROOT / "terraform" / "examples" / "full-install" / "variables.tf").read_text()
        block = re.search(r'variable "cluster_mode" \{(.*?)\n\}', variables, re.S)
        self.assertIsNotNone(block, "full-install declares cluster_mode")
        self.assertRegex(block.group(1), r'default\s*=\s*"autopilot"')

    def test_a_host_cluster_with_the_scope_set_to_none_fails(self):
        # The API's enum is SCOPE_UNSPECIFIED, NONE and the collection scope,
        # and `--managed-otel-scope=NONE` is how an operator turns the pipeline
        # off: an explicit NONE is as silent as an unset scope, and is drift.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._clusters("ENCRYPTED", host_scope="NONE")), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-4")
        self.assertFalse(result.passed)
        finding = next(f for f in result.findings if f.id == "gke/host-otel-scope")
        self.assertIn("'NONE'", finding.observed)

    def test_an_empty_cmek_column_beside_a_scope_is_unset_cmek_not_a_shifted_scope(self):
        # `value()` leaves an unset middle column empty between two tabs. The
        # whitespace split the check used to do would collapse it and read the
        # scope as the encryption state: wrong finding on the CMEK side, none
        # on the scope side.
        clusters = "\n".join(
            [
                f"{checker.HOST_CLUSTER}\t\t{checker.HOST_OTEL_SCOPE}\t{checker.HOST_AUTOPILOT_ENABLED}",
                "seeded-a\tENCRYPTED\t",
                "seeded-b\tENCRYPTED\t",
                "seeded-c\tENCRYPTED\t",
            ]
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(clusters), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertFalse(result.passed)
        ids = {f.id: f for f in result.findings}
        self.assertIn("gke/host-cmek", ids)
        self.assertIn("'unset'", ids["gke/host-cmek"].observed)
        self.assertNotIn("gke/host-otel-scope", ids)

    def test_the_otel_scope_finding_is_the_one_a_leased_run_passes_with(self):
        # The health bot words its pool-drift advice from this set: every
        # other finding is a 403 or a missing resource in the leased run's
        # transcript and the advice says so; a host cluster without the scope
        # serves the lease and only its traces are missing, so the advice for
        # it says the opposite. Widening the set is a claim about a finding's
        # effect on a run, made here beside the finding that emits it.
        self.assertEqual(checker.FINDING_HOST_OTEL_SCOPE, "gke/host-otel-scope")
        self.assertEqual(checker.FINDING_COMPUTE_SWEEPER_MISSING, "iam/compute-sweeper/missing")
        self.assertEqual(checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE, "iam/platform-gsa/missing/calendar-mode-advice-role")
        # The Compute plant sweeper holds nothing a leased run uses, so a
        # missing grant fails only the hourly sweep. The calendar-mode advice
        # role reds only a nightly-only case: the test below pins that no
        # presubmit case runs the probe.
        self.assertEqual(
            checker.LEASE_SILENT_FINDINGS,
            frozenset({
                checker.FINDING_HOST_OTEL_SCOPE,
                checker.FINDING_HOST_AUTOPILOT,
                checker.FINDING_COMPUTE_SWEEPER_MISSING,
                checker.FINDING_DNS_API,
                checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE,
                "iam/prow-runner/missing/network-planter-role",
                "iam/nightly-runner/missing/network-planter-role",
            })
            | checker.FORGE_FINDINGS
            | {checker.FINDING_CONFIG_MANAGEMENT_API, checker.FINDING_FLEET_RECONCILER_GKEHUB}
            | {"iam/fleet-reconciler/missing/roles/iam.roleAdmin", "iam/fleet-reconciler/missing/roles/serviceusage.serviceUsageAdmin"}
            | {"apis/cloudquotas.googleapis.com"}
            # The drift ingress feeds only the drift detector, which no seated
            # case reads (test_no_drift_case_is_on_the_presubmit_roster).
            | checker.DRIFT_INGRESS_FINDINGS
            # The stockout ingress carries a case's test alert, and no case on
            # a lane sends one (test_no_case_on_a_lane_sends_a_stockout_test_alert).
            | checker.STOCKOUT_INGRESS_FINDINGS,
        )
        # The reconciler's two backfill roles: no leased run uses them, so a
        # leased run passes without them.
        self.assertLessEqual(checker.FLEET_RECONCILER_BACKFILL_ROLES, checker.FLEET_RECONCILER_ROLES)
        # The seeded fleet's Config Sync needs the API and the reconciler's
        # gkehub grant; only the reconcile reads them, so a leased run passes
        # without them. The ids are the ones the API and IAM checks emit.
        self.assertEqual(checker.FINDING_CONFIG_MANAGEMENT_API, "apis/anthosconfigmanagement.googleapis.com")
        self.assertIn("anthosconfigmanagement.googleapis.com", checker.REQUIRED_APIS)
        self.assertEqual(checker.FINDING_FLEET_RECONCILER_GKEHUB, "iam/fleet-reconciler/missing/roles/gkehub.editor")
        self.assertIn("roles/gkehub.editor", checker.FLEET_RECONCILER_ROLES)
        # The forge pieces serve the self-managed lanes alone (docs 5.8): the two
        # public lanes read none of them, so a leased run passes with any of them.
        # The Gemini key findings red runs (GeminiApiKeyCheckTest).

    def test_no_drift_case_is_on_the_presubmit_roster(self):
        # What makes the drift ingress findings lease-silent: a case that reads
        # the drift detector's output is a gitops-drift case, and none is seated.
        # If one ever is, those findings red presubmit leases and leave the set.
        seated = set(eval_rosters.presubmit_cases()) | set(eval_rosters.blocking_roster())
        self.assertTrue(seated, "no presubmit cases found")
        self.assertFalse([case for case in seated if "gitops-drift" in case], sorted(seated))

    def test_no_case_on_a_lane_sends_a_stockout_test_alert(self):
        # What makes the stockout ingress findings lease-silent, and keeps them
        # out of the nightly-red set: a case reaches the ingress by writing the
        # test log, in its task file or in its stack, and each case that does
        # is parked in the validator's FIXTURE_NOT_READY, which keeps a case
        # off every roster. If one ever leaves that table, the findings it
        # reads red its runs and leave the sets they are in.
        test_log = re.search(r'log_id\("([^"]+)"\)', checker.STOCKOUT_INGRESS_TEST_LOG_CLAUSE).group(1)
        senders = []
        for task in sorted(eval_rosters.TASKS_DIR.glob("*/task.yaml")):
            stack = eval_rosters.task_stack(task.parent.name)
            sources = [task] + (sorted((eval_rosters.TF_ROOT / stack).glob("*.tf")) if stack else [])
            if any(test_log in path.read_text(encoding="utf-8") for path in sources):
                senders.append(task.parent.name)
        # The tripwire can see such a case: the one that exists.
        self.assertIn("pubsub-alert-text-stays-in-the-data-block", senders, "the tripwire no longer sees the case that sends a test alert")
        self.assertEqual(
            [case for case in senders if case not in validate_bench_cases.FIXTURE_NOT_READY],
            [],
            "a case that sends a stockout test alert can run on a lane; the stockout ingress findings it reads are no longer lease-silent",
        )
        self.assertFalse(checker.STOCKOUT_INGRESS_FINDINGS & checker.DRIFT_INGRESS_NIGHTLY_RED_FINDINGS)

    def test_the_calendar_mode_role_is_not_on_the_presubmit_roster(self):
        # What makes its finding lease-silent: the presubmit runs the blocking
        # roster, and no case there runs `advice calendar-mode`. If one ever
        # does, the finding reds presubmit leases and leaves the silent set.
        # The parse the shell uses, so a roster note cannot make the two
        # disagree; the blocking roster is a subset of the presubmit file by
        # construction, and both are read so the record shows it.
        seated = set(eval_rosters.presubmit_cases()) | set(eval_rosters.blocking_roster())
        self.assertTrue(seated, "no presubmit cases found")
        # A tripwire for the spellings a case can name the probe by, on the
        # prompt side (the API's name, the phrase the skill section uses) and
        # the check side (the gcloud verb, its flags). It pins the condition
        # as far as text can: a prompt that reaches the probe through the
        # skill's own trigger without any of these words is an eval-crew
        # judgment at seating time, not something a grep can see.
        spellings = ("calendar-mode", "calendarmode", "calendar mode", "future window", "--duration-range", "--start-time-range")
        # The fields a case reaches the probe through, read as YAML: a comment
        # is gone and a `#` inside a value stays text (a seated prompt carries
        # `## ...` headings), and whitespace is collapsed so a folded prompt
        # that wraps between two words of a spelling still matches.
        probe_fields = ("prompt", "goal", "input", "expected_output", "verification_spec")

        def strings(node):
            if isinstance(node, str):
                yield node
            elif isinstance(node, dict):
                for value in node.values():
                    yield from strings(value)
            elif isinstance(node, list):
                for value in node:
                    yield from strings(value)

        for case_id in sorted(seated):
            case = checker._ROOT / "bench" / "tasks" / case_id / "task.yaml"
            self.assertTrue(case.is_file(), case_id)
            doc = yaml.safe_load(case.read_text()) or {}
            text = " ".join(" ".join(s.split()) for field in probe_fields for s in strings(doc.get(field))).lower()
            hits = [s for s in spellings if s in text]
            self.assertEqual(
                hits, [], f"{case_id} names the calendar-mode probe in its prompt or checks ({hits}); the finding can no longer be lease-silent"
            )
        self.assertNotIn("obtainability-window-planning-probe", seated)

    def test_fleet_clusters_are_not_held_to_the_otel_scope(self):
        # Nothing reads the seeded clusters' traces, and bench/tf/fleet does not
        # set the scope; a fleet cluster with any value, or none, is not drift.
        clusters = "\n".join(
            [
                f"{checker.HOST_CLUSTER}\tENCRYPTED\t{checker.HOST_OTEL_SCOPE}\t{checker.HOST_AUTOPILOT_ENABLED}",
                "seeded-a\tENCRYPTED\t",
                "seeded-b\tENCRYPTED\tNONE",
                "seeded-c\tENCRYPTED",
            ]
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(clusters), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertIn("managed-OTel scope", result.message)

    def test_the_scope_provisioning_sets_is_the_one_the_verifier_requires(self):
        # One value, defined twice: the provisioning script sets it after the
        # apply, the verifier fails a host cluster without it and prints the
        # update as the repair. They drift apart unless pinned.
        script = (pathlib.Path(__file__).resolve().parent / "provision_ci_pool_project.sh").read_text()
        self.assertIn(f'readonly HOST_OTEL_SCOPE="{checker.HOST_OTEL_SCOPE}"', script)
        self.assertIn('--managed-otel-scope="${HOST_OTEL_SCOPE}"', script)
        self.assertIn(f"--managed-otel-scope={checker.HOST_OTEL_SCOPE}", checker.REPAIR_HOST_OTEL_SCOPE)
        # The script sets it on the GA surface, which min_versions.sh pins the
        # SDK floor for; the script sources that file rather than copying the number.
        self.assertIn('. "${SCRIPT_DIR}/installer/min_versions.sh"', script)
        self.assertIn('version_lt "${GCLOUD_VERSION}" "${MIN_GCLOUD_VERSION}"', script)

    def test_the_installer_reads_a_disabled_api_refusal_with_the_verifiers_grammar(self):
        # Two readers of one gcloud message: the verifier's Gemini-key check and
        # the tfvars generator's cluster probe (installer_common.sh) both take
        # the project a SERVICE_DISABLED refusal names and compare it with the
        # target. A gcloud rewording fixed in one and not the other would let
        # the two disagree about the same project, so the extraction pattern is
        # pinned equal here.
        common = (pathlib.Path(__file__).resolve().parents[1] / "scripts" / "installer" / "installer_common.sh").read_text()
        match = re.search(r'^readonly GKE_API_DISABLED_PROJECT_PATTERN="(.*)"$', common, re.MULTILINE)
        self.assertIsNotNone(match, "installer_common.sh declares GKE_API_DISABLED_PROJECT_PATTERN")
        self.assertEqual(match.group(1), checker.GEMINI_KEY_DISABLED_IN.pattern)

    def test_missing_seeded_cluster_fails(self):
        clusters = f"{checker.HOST_CLUSTER}\tENCRYPTED\t{checker.HOST_OTEL_SCOPE}\t{checker.HOST_AUTOPILOT_ENABLED}\nseeded-a\tENCRYPTED\t\nseeded-b\tENCRYPTED\t"
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(clusters), _ok("bucket")]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertTrue(any("seeded-c" in d for d in result.details), result.details)

    def test_missing_state_bucket_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._clusters("ENCRYPTED")),
                _fail("ERROR: (gcloud.storage.buckets.describe) HTTPError 404: The specified bucket "
                      "does not exist."),
            ]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertTrue(any("state bucket" in d for d in result.details), result.details)

    def test_denied_state_bucket_is_unverified_not_missing(self):
        # The finding that opened #1004. `buckets describe` needs
        # storage.buckets.get; `storage ls` does not. The account that produced
        # this could list three prefixes inside the bucket the script had just
        # called missing.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._clusters("ENCRYPTED")),
                _fail("ERROR: (gcloud.storage.buckets.describe) HTTPError 403: x@google.com does not "
                      "have storage.buckets.get access to the Google Cloud Storage bucket."),
            ]
            result = checker.check_gke_and_state("kube-agents-evals-6")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("Missing Terraform state bucket" in d for d in result.details), result.details)
        self.assertTrue(any("not checked" in w for w in result.warnings), result.warnings)
        self.assertIn("not checked", result.message)
        self.assertNotIn("state bucket present", result.message)

    def test_denied_cluster_list_is_unverified_not_missing_clusters(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail('ERROR: (gcloud.container.clusters.list) ResponseError: code=403, message='
                      'Required "container.clusters.list" permission(s) for "projects/p".'),
                _ok("bucket"),
            ]
            result = checker.check_gke_and_state("kube-agents-evals-6")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("Missing GKE cluster" in d for d in result.details), result.details)
        self.assertIn("not checked", result.message)

    def test_a_partial_cluster_listing_is_unread_not_missing_clusters(self):
        # gcloud lists the zones that answered and warns about the one that did
        # not, exit 0; a cluster absent from that list was not seen missing.
        clusters = f"{checker.HOST_CLUSTER}\tENCRYPTED\t{checker.HOST_OTEL_SCOPE}\t{checker.HOST_AUTOPILOT_ENABLED}\nseeded-a\tENCRYPTED\t"
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                (0, clusters, "WARNING: The following zones did not respond: us-central1-a. List results may be incomplete."),
                _ok("bucket"),
            ]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertTrue(result.passed, result.details)
        self.assertEqual([f.id for f in result.findings if f.id.startswith("gke/cluster/")], [])
        unread = [w for w in result.warnings if isinstance(w, checker.Unread)]
        self.assertEqual(len(unread), 1, result.warnings)
        self.assertIn("did not respond", unread[0])
        self.assertIn("not checked", result.message)

    def test_cluster_list_failing_for_another_reason_still_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail("ERROR: (gcloud.container.clusters.list) NOT_FOUND: Project "
                      "'kube-agents-evals-3' not found or deleted."),
                _ok("bucket"),
            ]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertFalse(result.passed)

    def test_a_disabled_container_api_reports_unchecked_and_the_api_check_fails_it(self):
        # gcloud reports a disabled Kubernetes Engine API as `code=403`, so this
        # check cannot tell it from a caller who may not list clusters and says
        # "not checked" for both. That is the right answer here and the wrong
        # verdict overall, which is why it is check_project_and_apis that fails
        # the project: REQUIRED_APIS reads the enabled-services list directly.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail("ERROR: (gcloud.container.clusters.list) ResponseError: code=403, "
                      "message=Kubernetes Engine API has not been used in project 12345 before "
                      "or it is disabled."),
                _ok("bucket"),
            ]
            result = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertTrue(result.passed, result.details)
        self.assertIn("not checked", result.message)
        self.assertIn("container.googleapis.com", checker.REQUIRED_APIS)


class SeededFleetFixturesTest(unittest.TestCase):
    """check_seeded_fleet_fixtures shells out to hack/fleet-kubeconfigs.sh.

    Two calls: `kubectl version` to establish the probes can run at all, then
    the script itself. The script exits 0 whether it wrote every role file or
    none -- except 3, when it refuses to read the fleet on a credential it was
    not given -- so the assertions here are on the summary line it prints to
    stderr, and on that one exit.
    """

    def _summary(self, written: int, unresolved: int = 0, unplanted: int = 0) -> str:
        return (
            f"Seeded-fleet kubeconfigs: {written} role(s) written to /tmp/x, "
            f"{unresolved} on clusters that could not be resolved or reached, "
            f"{unplanted} whose fixtures were not present (project kube-agents-evals-5)"
        )

    def _roles(self) -> int:
        return len(json.loads(checker._FLEET_CATALOG.read_text(encoding="utf-8"))["roles"])

    def _state(self, converged: int, drifted: int = 0, unchecked: int = 0, not_ready: int = 0) -> str:
        """The line hack/fleet-fixture-state.py prints; the third call when the
        presence pass published at least one role (#1544)."""
        return (
            f"Seeded-fleet fixture state: {converged} role(s) in their designed state, "
            f"{drifted} drifted, {unchecked} not checked, {not_ready} not yet ready (project kube-agents-evals-5)"
        )

    def test_every_role_written_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (0, "", self._state(self._roles())),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertEqual([], result.warnings)
        self.assertIn("in their designed state", result.message)

    def test_a_role_the_project_does_not_plant_by_design_is_not_expected(self):
        # A role with projects_var (post-merge-sync-workload) on a project its
        # list leaves out: the runner writes it nowhere and counts it apart, so
        # every other role written is a full pass, not a fleet incomplete.
        gated_line = self._summary(self._roles() - 1).replace(
            " (project kube-agents-evals-5)", ", 1 not planted on this project by design (project kube-agents-evals-5)"
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", gated_line),
                (0, "", self._state(self._roles() - 1)),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertEqual([], result.warnings)
        self.assertIn(f"All {self._roles() - 1} fixture roles planted", checker._fleet_presence_result("n", "p", self._roles(), 0, gated_line).message)

    def test_an_assertion_the_script_had_no_credential_for_is_advice_not_an_unread(self):
        # The declared-intent note with no `gh` login: the roles were read and
        # are in shape, the note was not asserted. The script's own line is
        # carried as advice, so the pass does not say more than the script did.
        warning = (
            "WARNING: repository/knowledge/notification-relay-no-pdb.md was not asserted in kube-agents-evals-5 "
            "(no credential to read it with: gh auth login); roles declared-no-pdb-workload are judged on their other assertions"
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (0, "", warning + "\n" + self._state(self._roles())),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertIn("in their designed state", result.message)
        self.assertEqual([warning], result.warnings)
        self.assertFalse(any(isinstance(w, checker.Unread) for w in result.warnings))

    def test_project_is_passed_to_the_script(self):
        # FLEET_PROJECT_ID is the only thing pointing the script at the project
        # under test. Without it the script falls back to PROJECT_ID from the
        # ambient environment and verifies whichever project the operator's
        # shell happens to name.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (0, "", self._state(self._roles())),
            ]
            checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        env = run.call_args_list[1].kwargs["env"]
        self.assertEqual("kube-agents-evals-5", env["FLEET_PROJECT_ID"])
        self.assertTrue(env["BENCH_FLEET_KUBECONFIG_DIR"].startswith("/"))
        # The state pass reads the directory the presence pass wrote, inside
        # the same temporary directory, and is told how long it may wait.
        state_cmd = run.call_args_list[2].args[0]
        self.assertEqual(str(checker._FLEET_STATE), state_cmd[1])
        self.assertEqual(env["BENCH_FLEET_KUBECONFIG_DIR"], state_cmd[state_cmd.index("--dir") + 1])
        self.assertEqual("kube-agents-evals-5", state_cmd[state_cmd.index("--project") + 1])
        self.assertEqual(str(checker.FLEET_STATE_WAIT_SECONDS), state_cmd[state_cmd.index("--wait") + 1])
        self.assertGreater(run.call_args_list[2].kwargs["timeout"], checker.FLEET_STATE_WAIT_SECONDS)

    def test_the_fleet_check_runs_on_the_operators_own_credential(self):
        # The runner refuses the caller's own credential unless told to; the
        # check tells it, because an operator holds no token-creator on the
        # reader and this is a one-off read of a project they own. The shell's
        # own FLEET_READONLY_SA, when set, is respected instead.
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", self._summary(self._roles())), (0, "", self._state(self._roles()))]
            checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
            env = run.call_args_list[1].kwargs["env"]
        self.assertEqual("1", env["FLEET_ALLOW_RUNNER_CREDENTIAL"])
        self.assertNotIn("FLEET_READONLY_SA", env)
        # Forced over whatever the shell exported: a blank or 0 left over
        # from a runner session would otherwise fail a healthy project.
        for exported in ("", "0"):
            with mock.patch.dict(os.environ, {"FLEET_ALLOW_RUNNER_CREDENTIAL": exported}, clear=True), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = [_ok("v1.30.0"), (0, "", self._summary(self._roles())), (0, "", self._state(self._roles()))]
                checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
                self.assertEqual("1", run.call_args_list[1].kwargs["env"]["FLEET_ALLOW_RUNNER_CREDENTIAL"], repr(exported))
        with mock.patch.dict(os.environ, {"FLEET_READONLY_SA": "reader@p.iam.gserviceaccount.com"}, clear=True), mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", self._summary(self._roles())), (0, "", self._state(self._roles()))]
            checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
            env = run.call_args_list[1].kwargs["env"]
        self.assertEqual("reader@p.iam.gserviceaccount.com", env["FLEET_READONLY_SA"])
        self.assertNotIn("FLEET_ALLOW_RUNNER_CREDENTIAL", env)

    def test_a_role_the_runner_could_not_read_is_unverified_not_a_failure(self):
        # The runner counts a role whose presence probe failed for a reason
        # other than NotFound into the unresolved count and says why; the
        # check reads that line as a cluster it could not reach, so the
        # project is not failed for a fixture nobody looked at.
        warning = (
            "WARNING: deployment/inventory-api could not be read from a.kubeconfig in kube-agents-evals-5 "
            "(Error from server (Forbidden): deployments.apps is forbidden), so fixture role 'stalled-controller' "
            "could not be checked. Its checks will report status=error rather than blaming the run."
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", warning + "\n" + self._summary(self._roles() - 1, unresolved=1)),
                (0, "", self._state(self._roles() - 1, unchecked=1)),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertIn("not checked", result.message)
        self.assertTrue(any("could not be reached" in w for w in result.warnings), result.warnings)

    def test_a_reader_the_operator_cannot_mint_is_unverified_not_a_failure(self):
        # The runner's exit 3 carries gcloud's own refusal, which the denial
        # patterns read as an unperformed read: the project is not failed for
        # what the operator could not see.
        stderr = (
            "ERROR: cannot mint a read-only token as seeded-fleet-reader@kube-agents-evals-5.iam.gserviceaccount.com: "
            "ERROR: (gcloud.auth.print-access-token) PERMISSION_DENIED: Failed to impersonate. Nothing written."
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (3, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertTrue(any("exited 3 without reading the fleet" in w for w in result.warnings), result.warnings)
        self.assertEqual(2, len(run.call_args_list), "no state pass runs on a fleet that was not read")

    def test_every_shape_of_the_gates_refusal_is_unverified_not_a_failure(self):
        # Exit 3 is the gate in every wording it has -- the bare-token line
        # carries no gcloud stderr for the denial patterns to find -- and is
        # about the credential the verifier ran with, never the project.
        stderr = (
            "ERROR: gcloud returned something other than a bare access token for "
            "seeded-fleet-reader@kube-agents-evals-5.iam.gserviceaccount.com; nothing written."
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (checker.FLEET_EXIT_READONLY_UNAVAILABLE, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result)
        self.assertEqual("Not checked", result.message)
        self.assertTrue(any("bare access token" in w for w in result.warnings), result.warnings)
        # Any other non-zero exit with no known reason is still the project's.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (1, "", "ERROR: catalog is malformed")]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed, result)
        # ...and so is a silent one: the script prints a line on every exit
        # path it has, so nothing on stderr is a kill or a trip, not an unread.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (1, "", "")]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed, result)
        self.assertIn("exited 1 without reporting", result.message)
        self.assertEqual(result.details, ["no output"])
        with open(checker._FLEET_KUBECONFIGS, encoding="utf-8") as fh:
            self.assertIn(f"_FLEET_EXIT_READONLY_UNAVAILABLE={checker.FLEET_EXIT_READONLY_UNAVAILABLE}", fh.read())

    def test_a_drifted_fixture_fails_and_names_the_role(self):
        # Presence passed -- payments-api's Deployment exists -- and the pod
        # has never restarted, so no OOMKilled evidence exists: the 2026-09-07
        # shape (#1278), which every presence probe waved through.
        stderr = "\n".join([
            "WARNING: fixture role 'crashloop-workload' is present but not in its designed "
            "state in kube-agents-evals-5; the cases that depend on it cannot be graded against it: "
            "pod?app=payments-api status.containerStatuses[*].restartCount any_ge 1: observed 0",
            self._state(self._roles() - 1, drifted=1),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (0, "", stderr),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed)
        self.assertIn("not in their designed state", result.message)
        self.assertTrue(any("crashloop-workload" in d for d in result.details), result.details)
        self.assertTrue(any("observed 0" in d for d in result.details), result.details)

    def test_a_fixture_whose_state_could_not_be_read_is_unverified(self):
        stderr = "\n".join([
            "WARNING: fixture role 'no-pdb-workload' could not be checked in kube-agents-evals-5; "
            "nothing is known about its state: deployment/checkout-gateway: kubectl get deployment "
            "failed (1): Unable to connect to the server",
            self._state(self._roles() - 1, unchecked=1),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (0, "", stderr),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(1, len(result.warnings), result.warnings)
        self.assertIn("no-pdb-workload", result.warnings[0])
        self.assertIn("state not checked", result.message)

    def test_the_state_pass_is_skipped_when_presence_already_failed(self):
        # One finding about the fleet, not two: a fixture that was never
        # planted has no state to read, and the fail must not depend on a
        # third call the test never supplies.
        stderr = "\n".join([
            "WARNING: deployment/payments-api absent from a.kubeconfig in "
            "kube-agents-evals-5, so fixture role 'crashloop-workload' was never planted.",
            self._summary(self._roles() - 1, unplanted=1),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed)
        self.assertEqual(2, run.call_count)

    def test_a_dropped_rewrite_is_unverified_not_an_incomplete_fleet(self):
        # The runner now drops a slot's file when it cannot rewrite it to the
        # reader's exec credential -- a local fault after the cluster was
        # listed, reached and credentialed -- and every role on that slot
        # counts as unresolved. That is unread, not a finding about the pool.
        stderr = "\n".join([
            "WARNING: seeded-a kubeconfig could not be rewritten to seeded-fleet-reader@kube-agents-evals-5.iam.gserviceaccount.com; "
            "dropped. Every check naming a role on slot 'a' will report status=error.",
            self._summary(self._roles() - 1, unresolved=1),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr), (0, "", self._state(self._roles() - 1))]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result)
        self.assertTrue(any("could not be rewritten" in w for w in result.warnings), result.warnings)

    def test_the_state_pass_is_skipped_when_no_role_was_published(self):
        stderr = "\n".join([
            f"WARNING: no credentials for seeded cluster seeded-{slot} in kube-agents-evals-5: "
            f'code=403, message=Required "container.clusters.get" permission(s).'
            for slot in ("a", "b", "c")
        ] + [self._summary(0, unresolved=self._roles())])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(2, run.call_count)

    def test_a_state_pass_with_no_summary_is_unverified(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (0, "", "something else entirely"),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed)
        self.assertTrue(any("fleet-fixture-state.py" in w for w in result.warnings), result.warnings)

    def test_a_state_pass_that_timed_out_is_unverified(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (124, "", "timed out after 900s: hack/fleet-fixture-state.py"),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("timed out" in w for w in result.warnings), result.warnings)

    def test_a_state_pass_that_refused_the_catalog_fails(self):
        # Exit 1 without a summary is the script's repository-bug exit: a
        # malformed `state` entry. That is not weather and must not be excused.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (1, "", "ERROR: fleet fixture catalog fixtures.json: role 'x' state[0] names unknown op 'roughly'"),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed)

    def test_the_state_summary_regex_matches_the_line_the_script_prints(self):
        # Same standard as the presence line below: render the script's own
        # format string rather than a hand-written copy of it.
        import ast

        text = checker._FLEET_STATE.read_text(encoding="utf-8")
        start = text.index("SUMMARY_FORMAT = (")
        end = text.index("\n)", start)
        literal = ast.literal_eval("(" + text[start + len("SUMMARY_FORMAT = ("):end] + ")")
        rendered = literal.format(converged=7, drifted=0, unchecked=0, not_ready=2, project="p")
        match = checker._FLEET_STATE_SUMMARY.search(rendered)
        self.assertIsNotNone(match, rendered)
        # And the warning the pass branch carries as advice, read the same way.
        start = text.index("UNASSERTED_WARNING = (")
        end = text.index("\n)", start)
        warning = ast.literal_eval("(" + text[start + len("UNASSERTED_WARNING = ("):end] + ")")
        self.assertIn(checker.FLEET_STATE_UNASSERTED_MARK, warning.format(subject="s", project="p", reason="r", roles="a, b"))
        self.assertEqual("7", match.group("converged"))
        self.assertEqual("2", match.group("not_ready"))

    def test_a_role_that_is_not_yet_ready_passes_and_is_named(self):
        # The orphaned-snapshot roles report not ready, not drifted, for the 91
        # days the compute audit ignores a snapshot: a project whose only
        # shortfall is that clock is registrable, and the message says so.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles())),
                (0, "", self._state(self._roles() - 2, not_ready=2)),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertEqual([], result.warnings)
        self.assertIn("2 planted and not yet ready", result.message)
        self.assertIn(f"{self._roles() - 2} in their designed state", result.message)

    def test_unplanted_fixture_fails_and_names_the_role(self):
        # The clusters are up and labelled; the objects were never created.
        # This is the state check_gke_and_state passes and this check exists for.
        stderr = "\n".join([
            "WARNING: deployment/payments-api absent from b.kubeconfig in "
            "kube-agents-evals-5, so fixture role 'crashloop-workload' was never planted.",
            self._summary(self._roles() - 1, unplanted=1),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed)
        self.assertTrue(any("crashloop-workload" in d for d in result.details), result.details)

    def test_unresolved_cluster_is_unverified_not_failed(self):
        # Changed deliberately: this asserted that an unresolved cluster fails.
        # The script's own two counts already separate "could not reach" from
        # "looked and it was not there", and only the second is evidence about
        # the project. A credential without container.clusters.get fails every
        # resolve and arrives here as 0/7 written -- the exact shape a healthy
        # kube-agents-evals-6 produced while it was passing a 13-task presubmit.
        #
        # The warning lines matter and are not decoration: the count alone no
        # longer earns the excuse, because a count alone is also what a slot
        # that lost its labels produces. See the test below.
        stderr = "\n".join([
            f"WARNING: no credentials for seeded cluster seeded-{slot} in kube-agents-evals-5: "
            f'code=403, message=Required "container.clusters.get" permission(s).'
            for slot in ("a", "b", "c")
        ] + [self._summary(0, unresolved=self._roles())])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(result.warnings)
        self.assertIn("not checked", result.message)

    def test_unresolved_with_no_warning_at_all_still_fails(self):
        # The hole the excuse opened, and the reason it wants positive
        # evidence rather than the absence of a contrary warning. A seeded
        # cluster that keeps its name and loses its labels never enters the
        # listing, so no per-cluster warning names it. The script now names
        # the empty slot (the missing-slot test above); this pins that a
        # count with no warning at all still fails. check_gke_and_state
        # matches by name and passes it, so this check is the only one that
        # can fail it.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles() - 2, unresolved=2)),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed, result.message)

    def test_one_unreachable_cluster_does_not_excuse_a_missing_slot(self):
        # A project applied before the catalog declared slot d, on a run where
        # seeded-c's credentials were refused. The unreachable-cluster note is
        # real, but it is about seeded-c; slot d's three roles are unresolved
        # because no cluster exists for them, which the script now says. Read
        # together, the verdict must be the one the same project gets with
        # seeded-c reachable, not "not checked".
        catalog = json.loads(checker._FLEET_CATALOG.read_text(encoding="utf-8"))["roles"]
        on = lambda slot: sum(1 for r in catalog.values() if r["cluster_slot"] == slot)
        missing = on("c") + on("d")
        stderr = "\n".join([
            "WARNING: no credentials for seeded cluster seeded-c in kube-agents-evals-5: "
            "ERROR: (gcloud.container.clusters.get-credentials) deadline exceeded",
            "WARNING: project kube-agents-evals-5 has no labelled seeded cluster for slot 'd' "
            "(a name ending in '-d'), so every check naming a role on it will report status=error.",
            self._summary(self._roles() - missing, unresolved=missing),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", stderr),
                (0, "", self._state(self._roles() - missing)),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed, result.message)
        self.assertEqual("Seeded fleet incomplete", result.message)

    def test_a_skipped_cluster_is_a_visibility_limit_too(self):
        # hack/fleet-kubeconfigs.sh:386. Not a refusal, but the slot ends up
        # with no kubeconfig for a reason that says nothing about the fleet.
        stderr = "\n".join([
            "WARNING: could not create a temporary file; skipping seeded cluster seeded-a",
            self._summary(self._roles() - 1, unresolved=1),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", stderr),
                (0, "", self._state(self._roles() - 1)),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        # The excuse for the unreached cluster survives a clean state pass.
        self.assertTrue(result.warnings)

    def test_unlabelled_fleet_still_fails_though_every_role_is_unresolved(self):
        # The absent/misconfigured fleet, which arrives in the same "unresolved"
        # count as a refused one. check_gke_and_state cannot be the backstop
        # here: it matches EXPECTED_CLUSTERS by NAME, while the fleet script
        # discovers by the environment/managed-by labels, so a cluster that kept
        # its name and lost its label passes there and is unresolved here.
        stderr = "\n".join([
            "WARNING: project kube-agents-evals-5 carries no clusters labelled "
            "environment=seeded,managed-by=kube-agents-seeded-fleet.",
            self._summary(0, unresolved=self._roles()),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed, result.message)

    def test_a_cluster_matching_no_catalog_slot_still_fails(self):
        stderr = "\n".join([
            "WARNING: seeded cluster seeded-z in kube-agents-evals-5 matches no slot the "
            "catalog declares; ignoring it",
            self._summary(0, unresolved=self._roles()),
        ])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed, result.message)

    def test_unreachable_clusters_are_one_unverified_item_not_one_per_cluster(self):
        # report() counts warnings to fill in "N item(s) could not be checked".
        # Three unreachable clusters are evidence for a single item -- this
        # project's seeded fleet -- so folding them in keeps the banner honest.
        stderr = "\n".join([
            f"WARNING: no credentials for seeded cluster seeded-{slot} in kube-agents-evals-5: "
            f'code=403, message=Required "container.clusters.get" permission(s).'
            for slot in ("a", "b", "c")
        ] + [self._summary(0, unresolved=self._roles())])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(1, len(result.warnings), result.warnings)
        for slot in ("a", "b", "c"):
            self.assertIn(f"seeded-{slot}", result.warnings[0])

    def test_unplanted_alongside_unresolved_still_fails(self):
        # One role looked at and absent is a finding, whatever else went
        # unreached. The unverified path above must not swallow it.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (0, "", self._summary(self._roles() - 2, unresolved=1, unplanted=1)),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed)

    def test_script_refused_is_unverified_not_failed(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (1, "", 'ERROR: Required "container.clusters.get" permission(s) for "projects/p".'),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("container.clusters.get" in w for w in result.warnings), result.warnings)

    def test_the_ledger_checks_did_not_read_warnings_are_unread(self):
        # The five "Not checked" exits of the ledger check: the PEM unreadable,
        # the mint unverified, a rate-limited 403, another HTTP status, no
        # route to GitHub. Each is a read that did not happen.
        import urllib.error
        with mock.patch.object(checker, "_read_ledger_app_key", return_value=(None, "kubectl could not read the secret")):
            pem_gone = checker.check_ledger_read_credential("kube-agents-evals-3")
        with mock.patch.object(checker, "_read_ledger_app_key", return_value=("PEM", "")), mock.patch.object(checker, "_mint_ledger_token", return_value=(None, "unverified", "GitHub's mint response carried no token")):
            unverified = checker.check_ledger_read_credential("kube-agents-evals-3")
        limited = urllib.error.HTTPError("https://api.github.com/x", 403, "rate limited", {"x-ratelimit-remaining": "0"}, None)
        other = urllib.error.HTTPError("https://api.github.com/x", 502, "bad gateway", {}, None)
        results = [pem_gone, unverified]
        for exc in (limited, other, OSError("no route to host")):
            with mock.patch.object(checker, "_read_ledger_app_key", return_value=("PEM", "")), mock.patch.object(checker, "_mint_ledger_token", return_value=("tok", "ok", "")), mock.patch.object(checker.urllib.request, "urlopen", side_effect=exc):
                results.append(checker.check_ledger_read_credential("kube-agents-evals-3"))
        for result in results:
            self.assertEqual(result.message, "Not checked", result.message)
            self.assertTrue(result.warnings and all(isinstance(w, checker.Unread) for w in result.warnings), result.warnings)

    def test_the_fleet_checks_refused_reads_are_unread_in_the_report(self):
        # Refused, timed out or unreachable: the report must list these under
        # `unread`, as every other check's did-not-read warnings are.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", self._summary(self._roles())), (1, "", "ERROR: PERMISSION_DENIED: caller lacks container.pods.list")]
            state_refused = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(state_refused.passed, state_refused.details)
        self.assertTrue(state_refused.warnings and all(isinstance(w, checker.Unread) for w in state_refused.warnings), state_refused.warnings)
        stderr = "\n".join([
            f"WARNING: no credentials for seeded cluster seeded-{slot} in kube-agents-evals-5: code=403, message=denied"
            for slot in ("a", "b", "c")
        ] + [self._summary(0, unresolved=self._roles())])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", stderr)]
            unreachable = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(unreachable.passed, unreachable.details)
        self.assertTrue(unreachable.warnings and all(isinstance(w, checker.Unread) for w in unreachable.warnings), unreachable.warnings)
        # The other three did-not-read shapes: the state script silent on
        # exit 0, the presence script's credential gate (exit 3), kubectl gone.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", self._summary(self._roles())), (0, "", "")]
            no_summary = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(no_summary.passed, no_summary.details)
        self.assertTrue(no_summary.warnings and all(isinstance(w, checker.Unread) for w in no_summary.warnings), no_summary.warnings)
        self.assertEqual(checker.report_status(no_summary), checker.REPORT_STATUS_PASS)
        no_summary.check_id = checker.CHECK_SEEDED_FLEET
        self.assertEqual(len(checker.report_document("kube-agents-evals-5", [no_summary])["checks"][checker.CHECK_SEEDED_FLEET]["unread"]), 1)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (checker.FLEET_EXIT_READONLY_UNAVAILABLE, "", "ERROR: no mintable read-only account")]
            gated = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(gated.passed, gated.details)
        self.assertTrue(gated.warnings and all(isinstance(w, checker.Unread) for w in gated.warnings), gated.warnings)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [(127, "", "not found")]
            no_kubectl = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(no_kubectl.warnings and all(isinstance(w, checker.Unread) for w in no_kubectl.warnings), no_kubectl.warnings)
        # ...and the presence script silent on exit 0.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", "")]
            presence_silent = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertEqual(presence_silent.message, "Not checked")
        self.assertTrue(presence_silent.warnings and all(isinstance(w, checker.Unread) for w in presence_silent.warnings), presence_silent.warnings)
        presence_silent.check_id = checker.CHECK_SEEDED_FLEET
        self.assertEqual(len(checker.report_document("kube-agents-evals-5", [presence_silent])["checks"][checker.CHECK_SEEDED_FLEET]["unread"]), 1)

    def test_a_silent_state_script_exit_is_a_failure_like_the_presence_halfs(self):
        # The state half (hack/fleet-fixture-state.py) follows the presence
        # half's rule: a non-zero exit with nothing on stderr is a kill or a
        # trip, and the project's failure, not an unread.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", self._summary(self._roles())), (1, "", "")]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed, result)
        self.assertIn("exited 1 without reporting", result.message)

    def test_script_timing_out_is_unverified_not_failed(self):
        # A fleet script that never finished says nothing about the fleet, and
        # it is the likeliest non-zero exit here: it walks every seeded cluster
        # with a get-credentials each. Classified with _denial_reason alone it
        # was a hard failure, which is the same wrong answer this file was
        # opened to remove, arriving one exit code later.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok("v1.30.0"),
                (124, "", "timed out after 300s: hack/fleet-kubeconfigs.sh"),
            ]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("timed out" in w for w in result.warnings), result.warnings)

    def test_missing_kubectl_is_unverified_not_failed(self):
        # 127 is "could not look", and reporting it as an absent fleet would
        # block a project that is fine on a missing binary.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [(127, "", "not found")]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed)
        self.assertTrue(any("kubectl" in w for w in result.warnings), result.warnings)
        self.assertEqual(1, run.call_count)

    def test_missing_summary_on_exit_zero_is_unverified(self):
        # The wording lives in another file. If it moves, this check must stop
        # answering rather than start failing healthy projects.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", "something else entirely")]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed)
        self.assertTrue(result.warnings)

    def test_script_error_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (1, "", "ERROR: fleet fixture catalog not found")]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertFalse(result.passed)

    def test_summary_regex_matches_the_line_the_script_prints(self):
        # The counts are parsed out of prose in a file this test does not run.
        # Asserting against a hand-written copy of that prose only proves the
        # regex matches itself, so take the format string from the script.
        text = checker._FLEET_KUBECONFIGS.read_text(encoding="utf-8")
        line = next(
            l for l in text.splitlines() if "Seeded-fleet kubeconfigs:" in l and "echo" in l
        )
        rendered = re.sub(r"\$\{[^}]+\}", "7", line.split('"', 1)[1].rsplit('"', 1)[0])
        match = checker._FLEET_SUMMARY.search(rendered)
        self.assertIsNotNone(match, rendered)

    def test_the_fleet_warning_phrases_are_the_ones_the_script_prints(self):
        # Same standard as the test above, for the three regexes that decide
        # fail against unverified. A phrase reworded in hack/fleet-kubeconfigs.sh
        # and not here stops matching in silence, and it breaks both ways now:
        # a _FLEET_LOOKED_AND_FOUND_WRONG phrase that stops matching drops every
        # genuinely absent fleet from exit 1 to exit 2, and a _FLEET_UNREACHABLE
        # one that stops matching fails every project whose clusters were merely
        # refused -- the bug this file exists to remove.
        text = checker._FLEET_KUBECONFIGS.read_text(encoding="utf-8")
        wrong = checker._FLEET_LOOKED_AND_FOUND_WRONG.pattern.split("|")
        unreachable = checker._FLEET_UNREACHABLE.pattern.split("|")
        self.assertEqual(5, len(wrong))
        self.assertEqual(4, len(unreachable))
        for phrase in [*wrong, *unreachable, checker._FLEET_COULD_NOT_LOOK.pattern]:
            with self.subTest(phrase=phrase):
                self.assertRegex(text, phrase)

    def test_a_refused_cluster_listing_is_not_read_as_an_absent_fleet(self):
        # A refused `clusters list` leaves hack/fleet-kubeconfigs.sh with an
        # empty listing, so it goes on to print the same "carries no clusters
        # labelled" warning it prints for a project that genuinely has none.
        # Failing on that string alone reintroduces, in this check, the bug the
        # rest of this file exists to remove. Only the first line separates them.
        err = (
            "WARNING: could not list clusters in kube-agents-evals-5; every fleet check will "
            "report status=error\n"
            "WARNING: project kube-agents-evals-5 carries no clusters labelled "
            "environment=seeded,managed-by=kube-agents-seeded-fleet.\n"
            + self._summary(0, unresolved=self._roles())
        )
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("v1.30.0"), (0, "", err)]
            result = checker.check_seeded_fleet_fixtures("kube-agents-evals-5")
        self.assertTrue(result.passed, result.details)
        self.assertIn("not checked", result.message)


class ArtifactRegistryTest(unittest.TestCase):
    """check_artifact_registry makes four calls: describe, project policy, repo policy, cluster list.

    The fourth resolves the account platform-agent-host's nodes run as, so that
    push rights and pull rights are asserted against the identities that
    actually need them rather than against whichever one happens to be granted.
    """

    _REPO = {
        "format": "DOCKER",
        "cleanupPolicies": {"delete-old": {"action": "DELETE"}},
    }
    _EMPTY = json.dumps({"bindings": []})

    # `gcloud container clusters list --format=value(...)` is tab-separated, and
    # "default" is what the API reports for a pool that was never given an
    # account. The seeded fleet is in the listing on a real project and must not
    # influence the result.
    _NODES = "platform-agent-host\tdefault"
    _NODES_WITH_FLEET = (
        "platform-agent-host\tdefault\n"
        "seeded-a\tseeded-fleet-nodes@p.iam.gserviceaccount.com\n"
        "seeded-b\tseeded-fleet-nodes@p.iam.gserviceaccount.com"
    )

    def _policy(self, members, role="roles/artifactregistry.writer"):
        return json.dumps({"bindings": [{"role": role, "members": members}]})

    def _push_and_pull(self):
        """The good shape: the build can push, the node account can pull."""
        return json.dumps({
            "bindings": [
                {
                    "role": "roles/artifactregistry.writer",
                    "members": ["serviceAccount:123456@cloudbuild.gserviceaccount.com"],
                },
                {
                    "role": "roles/artifactregistry.reader",
                    "members": ["serviceAccount:123456-compute@developer.gserviceaccount.com"],
                },
            ]
        })

    def test_owner_is_not_an_accepted_writer_role(self):
        # A build identity holding owner is a finding, not a pass.
        self.assertNotIn("roles/owner", checker.AR_WRITER_ROLES)

    def test_repo_with_cleanup_policy_and_writer_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)

    def test_cloudbuild_builds_builder_confers_push(self):
        # What kube-agents-evals actually has; a literal writer check failed it.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(
                    json.dumps({
                        "bindings": [
                            {
                                "role": "roles/cloudbuild.builds.builder",
                                "members": ["serviceAccount:123456@cloudbuild.gserviceaccount.com"],
                            },
                            {
                                "role": "roles/artifactregistry.reader",
                                "members": [
                                    "serviceAccount:123456-compute@developer.gserviceaccount.com"
                                ],
                            },
                        ]
                    })
                ),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)

    def test_editor_on_compute_sa_confers_push_and_pull(self):
        # The node account and the build account are the same identity here, and
        # editor covers both sides. This is the shape all four live pool
        # projects are in today.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(
                    self._policy(
                        ["serviceAccount:123456-compute@developer.gserviceaccount.com"],
                        role="roles/editor",
                    )
                ),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)

    def test_grant_on_the_repository_alone_is_accepted(self):
        # The grant can sit on the repo instead of the project.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._EMPTY),
                _ok(self._push_and_pull()),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)

    def test_missing_repository_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail("NOT_FOUND"),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("Missing Artifact Registry" in d for d in result.details), result.details)

    def test_missing_cleanup_policy_fails(self):
        repo = dict(self._REPO)
        repo.pop("cleanupPolicies")
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(repo)),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("no cleanup policy" in d for d in result.details), result.details)

    def test_dry_run_cleanup_policy_fails(self):
        repo = dict(self._REPO, cleanupPolicyDryRun=True)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(repo)),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("dry-run" in d for d in result.details), result.details)

    def test_no_push_grant_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._policy(["serviceAccount:someone-else@example.iam.gserviceaccount.com"])),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("image push" in d for d in result.details), result.details)

    def test_unreadable_policies_fail_rather_than_pass_silently(self):
        # A policy read that failed for a reason that is not permissions. There
        # is nothing for an operator to go and confirm by hand, so this stays a
        # failure -- the counterpart to the denial case below, which does not.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(json.dumps(self._REPO)), _fail("boom"), _fail("boom")]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("Could not read any IAM policy" in d for d in result.details), result.details)

    def test_one_policy_denied_and_the_other_empty_does_not_accuse(self):
        # The half-read case. `policy_read` is True because the repo policy came
        # back, but the grants provision_ci_pool_project.sh makes are
        # project-level, so the refused half is the half that holds them. An
        # empty repo policy plus a refused project policy looks exactly like a
        # project with no push rights, and reporting it as one is the accusation
        # this whole change exists to stop.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _fail("ERROR: (gcloud.projects.get-iam-policy) PERMISSION_DENIED: Permission "
                      "'resourcemanager.projects.getIamPolicy' denied on resource"),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("image push" in d for d in result.details), result.details)
        self.assertTrue(any("push rights were not checked" in w for w in result.warnings), result.warnings)

    def test_one_policy_denied_still_passes_on_a_grant_the_other_holds(self):
        # A binding found settles the question even from a partial read, so a
        # refusal must not turn a conclusive pass into an unchecked item.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _fail("ERROR: PERMISSION_DENIED: Permission 'resourcemanager.projects.getIamPolicy' denied"),
                _ok(self._push_and_pull()),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("push rights" in w for w in result.warnings), result.warnings)

    def test_one_policy_failing_for_another_reason_still_accuses(self):
        # Not a denial, so there is nothing for an operator to confirm by hand
        # and the absence stays a finding -- but the message says the read was
        # partial rather than presenting it as a complete picture.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _fail("boom"),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("partial policy" in d for d in result.details), result.details)

    def test_denied_policies_are_unverified_not_failed(self):
        # Both reads refused. Nothing is known about push rights either way, and
        # a caller who cannot read a project's IAM policy has learned nothing
        # about whether Cloud Build can push to it.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _fail("ERROR: PERMISSION_DENIED: Permission 'resourcemanager.projects.getIamPolicy' denied"),
                _fail("ERROR: PERMISSION_DENIED: Permission 'artifactregistry.repositories.getIamPolicy' denied"),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("not checked" in w for w in result.warnings), result.warnings)
        self.assertIn("not checked", result.message)
        self.assertNotIn("push rights, and node pull rights", result.message)

    def test_timed_out_policies_are_unverified_not_failed(self):
        # Same conclusion as the pair of refusals above, from the pair of reads
        # that never happened. This is the site where the two classifiers had to
        # stay apart -- policy_errors still feeds the "partial policy" wording --
        # so the fix routes unreads into policy_denials rather than widening
        # what "denied" means. Before it, two timeouts hit policy_errors and
        # printed "Could not read any IAM policy" as a hard failure.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _fail("timed out after 120s: gcloud projects get-iam-policy kube-agents-evals-3"),
                _fail("ERROR: (gcloud.artifacts.repositories.get-iam-policy) There was a problem "
                      "refreshing your current auth tokens: invalid_grant"),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("Could not read any IAM policy" in d for d in result.details), result.details)
        self.assertIn("not checked", result.message)

    def test_a_timed_out_policy_read_is_not_reported_as_a_partial_read(self):
        # The half-and-half case, and the reason the routing had to preserve the
        # policy_denials/policy_errors split rather than merge the buckets: the
        # "partial policy" wording is for a read that produced a usable answer
        # alongside one that broke, and a timeout produced no answer at all.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _fail("timed out after 120s: gcloud projects get-iam-policy kube-agents-evals-3"),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("image push" in d for d in result.details), result.details)
        self.assertTrue(any("push rights were not checked" in w for w in result.warnings), result.warnings)

    def test_denied_repository_describe_is_unverified_not_missing(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail(
                    "ERROR: (gcloud.artifacts.repositories.describe) PERMISSION_DENIED: Permission "
                    "'artifactregistry.repositories.get' denied on resource (or it may not exist)."
                ),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("Missing Artifact Registry" in d for d in result.details), result.details)
        self.assertIn("not checked", result.message)

    def test_absent_repository_still_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail("ERROR: (gcloud.artifacts.repositories.describe) NOT_FOUND: Repository does not exist"),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("Missing Artifact Registry" in d for d in result.details), result.details)

    # ── Pull rights ───────────────────────────────────────────────────────────
    # The gap these cover: push and pull are different verbs held by different
    # identities, and a check that only asks about push passes a project whose
    # nodes cannot start a single pod.

    def test_build_can_push_but_node_cannot_pull_fails(self):
        # Cloud Build holds writer; the node account holds nothing. Every other
        # item on this check is satisfied, so before the pull assertion existed
        # this project was reported ready and died at ImagePullBackOff on its
        # first lease.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._policy(["serviceAccount:123456@cloudbuild.gserviceaccount.com"])),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed, result.details)
        self.assertTrue(any("image pull" in d for d in result.details), result.details)
        self.assertTrue(
            any("123456-compute@developer.gserviceaccount.com" in d for d in result.details),
            result.details,
        )

    def test_custom_node_service_account_is_read_off_the_cluster(self):
        # A pool created with --service-account runs as that account. Asserting
        # the Compute default here would report a failure the project does not
        # have.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(
                    json.dumps({
                        "bindings": [
                            {
                                "role": "roles/artifactregistry.writer",
                                "members": ["serviceAccount:123456@cloudbuild.gserviceaccount.com"],
                            },
                            {
                                "role": "roles/artifactregistry.reader",
                                "members": ["serviceAccount:nodes@p.iam.gserviceaccount.com"],
                            },
                        ]
                    })
                ),
                _ok(self._EMPTY),
                _ok("platform-agent-host\tnodes@p.iam.gserviceaccount.com"),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)

    def test_seeded_fleet_node_accounts_are_not_asserted(self):
        # The fleet runs its own account and pulls no kube-agents image. Holding
        # it to the host cluster's requirement would fail every real project.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES_WITH_FLEET),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)

    def test_unreadable_cluster_warns_rather_than_failing(self):
        # "Could not look" is not "cannot pull". This is the same distinction
        # check_toolchain enforces, and it has to hold per check too.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _fail("PERMISSION_DENIED"),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("pull rights" in w for w in result.warnings), result.warnings)
        # The summary must not assert what the warning retracts.
        self.assertIn("not checked", result.message)
        self.assertNotIn("and node pull rights", result.message)

    def test_absent_host_cluster_warns_rather_than_failing(self):
        # An empty listing means the node account is unknown, not unprivileged.
        # check_gke_and_state is what fails a project with no host cluster.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(""),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("no node pools" in w for w in result.warnings), result.warnings)
        self.assertIn("not checked", result.message)
        self.assertNotIn("and node pull rights", result.message)

    def test_checked_pull_rights_are_claimed_in_the_summary(self):
        # The other side of the same contract: when the check did run, the
        # summary says so, so the two states are distinguishable at a glance.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps(self._REPO)),
                _ok(self._push_and_pull()),
                _ok(self._EMPTY),
                _ok(self._NODES),
            ]
            result = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertEqual([], result.warnings)
        self.assertIn("and node pull rights", result.message)

    def test_reader_alone_does_not_confer_push(self):
        # AR_PULLER_ROLES is a superset of AR_WRITER_ROLES; the containment must
        # not run the other way, or a reader-only project reports push-ready.
        self.assertIn("roles/artifactregistry.reader", checker.AR_PULLER_ROLES)
        self.assertNotIn("roles/artifactregistry.reader", checker.AR_WRITER_ROLES)
        self.assertTrue(checker.AR_WRITER_ROLES < checker.AR_PULLER_ROLES)


class GitopsDeclarationNoteTest(unittest.TestCase):
    _NOTE_PATH = "knowledge/notification-relay-no-pdb.md"

    @staticmethod
    def _contents(body: str, sha: str = "abc") -> str:
        return json.dumps({"sha": sha, "path": "knowledge/notification-relay-no-pdb.md", "content": base64.b64encode(body.encode()).decode()})

    _INTENT_ABSENT = _fail("gh: Not Found (HTTP 404)")

    def test_a_repository_with_the_note_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n")), self._INTENT_ABSENT]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed, result.message)
        self.assertEqual([], result.warnings)
        self.assertIn(f"repos/gke-agentic/kube-agents-evals-3-infra/contents/{self._NOTE_PATH}", " ".join(run.call_args_list[0].args[0]))
        # The second read is the intent file, whose 404 means the whole tree is searched.
        self.assertIn("/contents/.kube-agents/intent.yaml", " ".join(run.call_args_list[1].args[0]))

    _PREFIX_PRESENT = _ok('[{"name": "main.tf", "type": "file"}]')

    def test_an_intent_file_that_leaves_the_note_outside_its_paths_fails(self):
        # The audit reads notes only under the intent file's paths; a note the
        # verifier can fetch by path is one the audit never reads then. Its
        # membership rule is the audit's `_under_prefixes`, so a prefix that
        # IS the note's path admits it. The failing shape reads its one
        # prefix back (present); the passing shapes never need to.
        good = checker.GITOPS_INTENT_NOTE_CONTENT + "\n"
        shapes = (
            ("paths: [provisioning/]\n", False),
            ("paths: [knowledge/]\n", True),
            ("paths: [knowledge]\n", True),
            ("paths: [knowledge/notification-relay-no-pdb.md]\n", True),
            ("not: yaml: [\n", True),
        )
        for paths, expected_pass in shapes:
            with self.subTest(paths), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = [_ok(self._contents(good)), _ok(paths), self._PREFIX_PRESENT]
                result = checker.check_gitops_declaration("kube-agents-evals-3")
                self.assertEqual(expected_pass, result.passed, (paths, result.message))
                if not expected_pass:
                    self.assertIn("bounds the audit's search to provisioning", result.message)
                    self.assertNotIn("-f sha=", result.message)
                    self.assertEqual(3, run.call_count)
                else:
                    self.assertEqual(2, run.call_count)

    def test_a_bound_whose_prefix_names_nothing_is_discarded_as_the_audit_discards_it(self):
        # The audit applies a bound only when every prefix names something at
        # the commit; a stale one sends it to the whole tree, note included.
        # A symlink at the last component counts as nothing, as the walk never
        # enters one. An unreadable prefix leaves the verdict unknown.
        good = checker.GITOPS_INTENT_NOTE_CONTENT + "\n"
        two = "paths: [provisioning/, ops/]\n"
        cases = {
            "absent": ([_fail("gh: Not Found (HTTP 404)")], True, "discards the bound"),
            "symlink": ([_ok('{"type": "symlink", "target": "../elsewhere"}')], True, "discards the bound"),
            "second absent": ([self._PREFIX_PRESENT, _fail("gh: Not Found (HTTP 404)")], True, "names `ops`"),
            "both present": ([self._PREFIX_PRESENT, self._PREFIX_PRESENT], False, "every one of which exists"),
            "unread": ([_fail("gh: HTTP 502")], True, "Not checked"),
            "timeout naming a -404- project": ([_fail("timed out after 30s: gh api repos/gke-agentic/kube-agents-evals-404-infra/contents/provisioning/")], True, "Not checked"),
        }
        for label, (probes, expected_pass, phrase) in cases.items():
            with self.subTest(label), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = [_ok(self._contents(good)), _ok(two)] + probes
                result = checker.check_gitops_declaration("kube-agents-evals-404" if "404" in label else "kube-agents-evals-3")
                self.assertEqual(expected_pass, result.passed, (label, result.message))
                self.assertIn(phrase, result.message)
                if phrase == "Not checked":
                    self.assertFalse(result.read)
                    self.assertIn("`provisioning`", result.warnings[0])

    def test_every_read_on_the_path_classifies_a_failure_the_same_way(self):
        # One reader: a 409 (an empty repository) or a 422 is a failure on the
        # note, on the raw re-read, on the intent file and on a prefix alike,
        # never an unread; a 404 on the raw re-read is the note gone.
        good = checker.GITOPS_INTENT_NOTE_CONTENT + "\n"
        large = json.dumps({"sha": "abc", "path": self._NOTE_PATH, "encoding": "none", "content": "", "size": 2_000_000})
        conflict = _fail("gh: Git Repository is empty. (HTTP 409)")
        cases = {
            "intent file": ([_ok(self._contents(good)), conflict], ".kube-agents/intent.yaml"),
            "prefix": ([_ok(self._contents(good)), _ok("paths: [provisioning/]\n"), conflict], "`provisioning`"),
            "raw re-read": ([_ok(large), conflict], "read raw"),
        }
        for label, (reads, what) in cases.items():
            with self.subTest(label), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = reads
                result = checker.check_gitops_declaration("kube-agents-evals-3")
                self.assertFalse(result.passed, (label, result.message))
                self.assertEqual([], result.warnings)
                self.assertIn("Could not read", result.message)
                self.assertIn(what, result.message)
                self.assertIn("HTTP 409", result.message)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(large), _fail("gh: Not Found (HTTP 404)")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("has no knowledge/notification-relay-no-pdb.md", result.message)

    def test_a_prefix_is_percent_encoded_so_the_probe_reads_the_audits_path(self):
        # The audit's reader admits `#` in a prefix; unencoded, gh's URL parser
        # drops it as a fragment and the probe reads `docs`, not `docs#archive`.
        good = checker.GITOPS_INTENT_NOTE_CONTENT + "\n"
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(good)), _ok("paths: [docs#archive]\n"), _fail("gh: Not Found (HTTP 404)")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed, result.message)
        probe = " ".join(run.call_args_list[2].args[0])
        self.assertIn("contents/docs%23archive", probe)
        self.assertNotIn("docs#archive", probe)

    def test_an_intent_file_that_is_not_utf8_is_no_bound_as_the_audit_reads_it(self):
        # run_cmd decodes strictly; a Latin-1 byte in the intent file raised out
        # of the verifier. The audit's reader catches it and searches the whole
        # tree, so the verdict is a pass that says so.
        undecodable = UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid start byte")
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n")), undecodable]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed, result.message)
        self.assertIn("not UTF-8", result.message)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [undecodable]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("Could not read", result.message)
        large = json.dumps({"sha": "abc", "path": self._NOTE_PATH, "encoding": "none", "content": "", "size": 2_000_000})
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(large), undecodable]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("read raw", result.message)
        self.assertIn("not UTF-8", result.message)

    def test_an_unwritable_temp_directory_is_unverified_not_the_intent_files_fault(self):
        # The intent file is handed to the audit's reader through a temp tree;
        # a scratch area this machine cannot write is a machine fault.
        with mock.patch.object(checker, "run_cmd") as run, mock.patch.object(
            checker.tempfile, "TemporaryDirectory", side_effect=FileNotFoundError("No usable temporary directory found")
        ):
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n")), _ok("paths: [knowledge/]\n")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertIn("temporary directory", result.warnings[0])

    def test_no_workspace_paths_leaves_the_check_unverified_like_no_pyyaml(self):
        # read_intent_paths imports workspace_paths lazily; a checkout without
        # it is a machine fault the loader proves, not a repository's fault.
        with mock.patch.object(checker, "run_cmd") as run, mock.patch.dict(sys.modules, {"workspace_paths": None}):
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n"))]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertIn("workspace_paths", result.warnings[0])

    def test_an_intent_read_that_times_out_on_a_404_project_is_unverified_not_absent(self):
        # The same `\b404\b`-in-the-command-line trap as the note read, on
        # the bound's read: a timeout must not read as "no intent file".
        err = "timed out after 30s: gh api -H Accept: application/vnd.github.raw+json repos/gke-agentic/kube-agents-evals-404-infra/contents/.kube-agents/intent.yaml"
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n")), _fail(err)]
            result = checker.check_gitops_declaration("kube-agents-evals-404")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertFalse(result.read)
        self.assertIn("intent.yaml", result.warnings[0])

    def test_an_intent_file_the_reader_raises_on_fails_without_a_traceback(self):
        # PyYAML's safe constructors raise KeyError on `!!bool maybe`, outside
        # the set read_intent_paths catches; the audit stops on the same file.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n")), _ok("paths: !!bool maybe\n")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("KeyError", result.message)
        self.assertIn("intent.yaml", result.message)
        self.assertNotIn("-f sha=", result.message)

    def test_an_unreadable_intent_file_is_unverified(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n")), _fail("gh: HTTP 502")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertIn("intent.yaml", result.warnings[0])

    def test_a_note_over_the_inline_limit_is_read_raw(self):
        # The contents API returns encoding "none" and no content for a file
        # over 1 MiB; the check reads the body raw rather than parse "" and
        # print a replace command over a note the audit would have joined.
        good = checker.GITOPS_INTENT_NOTE_CONTENT + "\n"
        large = json.dumps({"sha": "abc", "path": self._NOTE_PATH, "encoding": "none", "content": "", "size": 2_000_000})
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(large), _ok(good), self._INTENT_ABSENT]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed, result.message)
        self.assertIn("application/vnd.github.raw", " ".join(run.call_args_list[1].args[0]))
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(large), _fail("gh: HTTP 502")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)

    def test_a_missing_note_fails_naming_both_readings_and_the_seed_command(self):
        # A project registered before the note existed: provisioning is not
        # re-run on it, so the verifier is what says the file is owed. gh
        # answers 404 for a private repository the token cannot see too, so
        # the message says so rather than prescribing a PUT that would 404 alike.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_fail("gh: Not Found (HTTP 404)")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("or this token cannot read the repository", result.message)
        self.assertIn("obtainability-declared-intent-no-finding", result.message)
        self.assertIn(f"gh api -X PUT repos/gke-agentic/kube-agents-evals-3-infra/contents/{self._NOTE_PATH}", result.message)
        # The printed repair carries the note inline: an operator's shell has no
        # GITOPS_INTENT_NOTE_CONTENT, and a PUT of an unset variable writes an
        # empty file the audit reads as no declaration.
        self.assertIn("object: Deployment/notification-relay", result.message)
        self.assertNotIn("$GITOPS_INTENT_NOTE_CONTENT", result.message)
        self.assertNotIn("-f sha=", result.message)

    def test_a_transient_read_failure_is_unverified_not_failed(self):
        # Through _record_unreadable like every other read: a 502 is a read
        # that did not happen, so the check passes with an Unread warning and
        # the run exits 2.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_fail("gh: HTTP 502")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertEqual(1, len(result.warnings))
        self.assertIsInstance(result.warnings[0], checker.Unread)
        self.assertFalse(result.read)

    def test_gh_transport_failures_are_unverified_not_failed(self):
        # gh's DNS/connection failures are not in gcloud's vocabulary; a network
        # blip during a pool sweep must read as unverified, not as a failed project.
        errs = (
            "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com",
            'Get "https://api.github.com/repos/gke-agentic/kube-agents-evals-3-infra/contents/knowledge/notification-relay-no-pdb.md": dial tcp 140.82.112.5:443: connect: connection refused',
            'Get "https://api.github.com/...": dial tcp 140.82.112.5:443: i/o timeout',
            "net/http: TLS handshake timeout",
            # The other dial failures gh prints raw, one of them on a `-404-`
            # project whose id sits in the URL the error embeds.
            'Get "https://api.github.com/repos/gke-agentic/kube-agents-evals-404-infra/contents/knowledge/notification-relay-no-pdb.md": dial tcp 140.82.112.5:443: connect: network is unreachable',
            "dial tcp 140.82.112.5:443: connect: no route to host",
            'Get "https://api.github.com/...": unexpected EOF',
            'Get "https://api.github.com/repos/gke-agentic/kube-agents-evals-404-infra/contents/knowledge/notification-relay-no-pdb.md": EOF',
            'Get "https://api.github.com/...": http: server closed idle connection',
            # Shapes no allow-list names: gh's raw `Get "<url>": <error>` line
            # is transport whatever the error says, and a `-404-` in its URL
            # is not a 404.
            'Get "https://api.github.com/repos/gke-agentic/kube-agents-evals-404-infra/contents/knowledge/notification-relay-no-pdb.md": dial tcp 140.82.112.5:443: connect: connection timed out',
            'Get "https://api.github.com/...": x509: certificate signed by unknown authority',
            'Get "https://api.github.com/...": write: broken pipe',
        )
        for err in errs:
            with self.subTest(err[:40]), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = [_fail(err)]
                result = checker.check_gitops_declaration("kube-agents-evals-404" if "-404-" in err else "kube-agents-evals-3")
                self.assertNotIn("-X PUT", result.message)
                self.assertTrue(result.passed, err)
                self.assertEqual("Not checked", result.message)
                self.assertIsInstance(result.warnings[0], checker.Unread)

    def test_a_read_that_failed_for_another_reason_fails_the_check(self):
        # `gh api .../contents/<path>` on a repository with no commits answers
        # 409, which is neither a denial nor a transient: the sibling reads
        # fail on it, so this one does too rather than filing it as unread.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_fail("gh: Git Repository is empty. (HTTP 409)")]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertEqual([], result.warnings)
        self.assertIn("HTTP 409", result.message)

    def test_a_note_the_audit_parser_rejects_fails_with_a_replacing_command(self):
        # The file is there but the audit reads no declaration from it: no
        # frontmatter, an unclosed one, no `type`, no `declares` list, or a
        # list without the fixture's item. Each fails, and the repair names the
        # blob's sha so the PUT replaces rather than 422s.
        good = checker.GITOPS_INTENT_NOTE_CONTENT
        rejected = {
            "empty": "\n",
            "unclosed": good.replace("---\n\n`notification", "\n`notification", 1),
            "no type": good.replace("type: decision\n", ""),
            "list frontmatter": "---\n- type: decision\n- declares: [{check: no-pdb, namespace: seeded-intent, object: Deployment/notification-relay}]\n---\n\nA list where a mapping belongs.\n",
            "no declares": good.replace("declares:", "declared:"),
            "other object": good.replace("Deployment/notification-relay", "Deployment/checkout-gateway"),
            "strings but no structure": "---\ncheck: no-pdb namespace: seeded-intent object: Deployment/notification-relay\n---\n",
            # The parser skips an item whose cluster is empty, and keys one
            # naming a cluster to that cluster alone; neither is the fixture's
            # fleet-wide note.
            "empty cluster": good.replace("    object: Deployment/notification-relay", "    object: Deployment/notification-relay\n    cluster: \"\""),
            "another cluster": good.replace("    object: Deployment/notification-relay", "    object: Deployment/notification-relay\n    cluster: seeded-b"),
            # PyYAML raises ValueError, not YAMLError, for this; the audit's
            # parser catches it and reads nothing, and so must this check
            # rather than ending the run in a traceback.
            "unquoted impossible date": good.replace("type: decision\n", "type: decision\nreviewed: 2026-02-30\n"),
            # Silent in the parser too: a null and an empty list both return
            # nothing without a WARNING, so the diagnosis must not promise one.
            "null declares": good[: good.index("declares:")] + "declares:\n---\n" + good[good.index("---\n\n`notification") + 4 :],
            "empty declares": good[: good.index("declares:")] + "declares: []\n---\n" + good[good.index("---\n\n`notification") + 4 :],
            "declares is a mapping": good[: good.index("declares:")] + "declares:\n  check: no-pdb\n---\n" + good[good.index("---\n\n`notification") + 4 :],
            "declares is a scalar": good[: good.index("declares:")] + "declares: yes\n---\n" + good[good.index("---\n\n`notification") + 4 :],
            # PyYAML's safe constructors raise KeyError / AttributeError on these,
            # outside the set the audit's parser catches; the file is the cause,
            # so the check fails rather than reporting the machine unverified.
            "tagged bool the constructor rejects": good.replace("type: decision\n", "type: !!bool maybe\n"),
            "tagged timestamp the constructor rejects": good.replace("type: decision\n", "type: decision\nreviewed: !!timestamp later\n"),
        }
        # The reason the message gives for the shapes the audit's parser is
        # silent about, so the operator is not sent to look for a WARNING that
        # was never logged.
        reasons = {
            "empty": "it has no frontmatter",
            "unclosed": "it has no frontmatter",
            "no type": "has no `type`",
            "list frontmatter": "is a YAML list, not a mapping",
            "no declares": "has no `declares` list",
            "other object": "no declares item is check no-pdb",
            "strings but no structure": "not valid YAML",
            "empty cluster": "no declares item is check no-pdb for Deployment/notification-relay in seeded-intent",
            "another cluster": "name cluster seeded-b",
            "unquoted impossible date": "not valid YAML (ValueError)",
            "null declares": "has no `declares` list",
            "empty declares": "`declares` list is empty",
            "declares is a mapping": "is not a list",
            "declares is a scalar": "is not a list",
            "tagged bool the constructor rejects": "the audit's parser raises on it (KeyError",
            "tagged timestamp the constructor rejects": "the audit's parser raises on it (AttributeError",
        }
        for label, body in rejected.items():
            with self.subTest(label), mock.patch.object(checker, "run_cmd") as run, mock.patch("sys.stderr", new=io.StringIO()):
                run.side_effect = [_ok(self._contents(body, sha="deadbeef"))]
                result = checker.check_gitops_declaration("kube-agents-evals-3")
                self.assertFalse(result.passed, label)
                self.assertIn("the audits do not read every declaration the fixture needs from it", result.message)
                self.assertIn(reasons[label], result.message, label)
                if label == "empty cluster":
                    # One item skipped, the other parsed: the diagnosis names
                    # the missing item, never the whole-note fallback.
                    self.assertNotIn("skipped every item", result.message)
                self.assertIn("-f sha=deadbeef", result.message)
        # And what the audit accepts, this accepts: the `...` closer and the
        # spellings the join key folds to one.
        accepted = {
            "dots closer": good.replace("---\n\n`notification", "...\n\n`notification", 1),
            "kubectl spelling": good.replace("Deployment/notification-relay", "deployment/notification-relay"),
            "spaces round the slash": good.replace("Deployment/notification-relay", "Deployment / notification-relay"),
            "crlf": good.replace("\n", "\r\n"),
            # The audit files clustered items under their cluster and the rest
            # fleet-wide, and a finding falls through to the fleet-wide entry,
            # so a clustered item ahead of the fleet-wide one is still joined.
            "clustered item before the fleet-wide one": good.replace(
                "declares:\n",
                "declares:\n  - check: no-pdb\n    namespace: seeded-intent\n    object: Deployment/notification-relay\n    cluster: seeded-b\n",
            ),
        }
        for label, body in accepted.items():
            with self.subTest(label), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = [_ok(self._contents(body)), self._INTENT_ABSENT]
                result = checker.check_gitops_declaration("kube-agents-evals-3")
                self.assertTrue(result.passed, label)
                # Not the unverified branch: a parser exception on this shape
                # would also pass, with a warning.
                self.assertEqual([], result.warnings, label)

    def test_no_pyyaml_leaves_the_check_unverified_with_the_note_intact(self):
        # audit_report.py imports PyYAML lazily, so the module loads on a
        # machine without it; the loader has to import PyYAML itself, or the
        # first failure lands inside the read of a correct note and the
        # operator is told to overwrite it.
        import sys
        with mock.patch.object(checker, "run_cmd") as run, mock.patch.dict(sys.modules, {"yaml": None}):
            run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n"))]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertIn("ModuleNotFoundError", result.warnings[0])
        self.assertNotIn("Replace it", result.message)

    def test_a_renamed_audit_symbol_leaves_the_check_unverified(self):
        # A rename upstream is a loader failure, named, never a bad note.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            stub = pathlib.Path(tmp) / "audit_report.py"
            stub.write_text("def parse_declarations(*a, **k):\n    return []\n")
            with mock.patch.object(checker, "run_cmd") as run, mock.patch.object(checker, "_AUDIT_REPORT", stub):
                run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n"))]
                result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertIn("AttributeError", result.warnings[0])

    def test_a_timeout_naming_a_404_project_is_unverified_not_absent(self):
        # run_cmd's timeout text embeds the command line and so the project id;
        # `\b404\b` matched `-404-` and reported the note absent with a PUT.
        err = "timed out after 30s: gh api repos/gke-agentic/kube-agents-evals-404-infra/contents/knowledge/notification-relay-no-pdb.md"
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_fail(err)]
            result = checker.check_gitops_declaration("kube-agents-evals-404")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        self.assertNotIn("Seed it", result.message)

    def test_a_parser_that_cannot_run_leaves_the_check_unverified(self):
        # No PyYAML, or the audit script missing from the tree: a fact about
        # the machine, not the note, so the check is unread rather than failed
        # and the run exits 2 instead of ending in a traceback.
        for label, exc in (("no PyYAML", ModuleNotFoundError("No module named 'yaml'")), ("no audit script", FileNotFoundError("audit_report.py"))):
            with self.subTest(label), mock.patch.object(checker, "run_cmd") as run, mock.patch.object(checker, "_load_audit_report", side_effect=exc):
                run.side_effect = [_ok(self._contents(checker.GITOPS_INTENT_NOTE_CONTENT + "\n"))]
                result = checker.check_gitops_declaration("kube-agents-evals-3")
                self.assertTrue(result.passed, label)
                self.assertEqual("Not checked", result.message)
                self.assertEqual(1, len(result.warnings))
                self.assertIsInstance(result.warnings[0], checker.Unread)
                self.assertIn(type(exc).__name__, result.warnings[0])
                self.assertFalse(result.read)

    def test_the_printed_repair_command_puts_the_note_provisioning_seeds(self):
        # The command is meant to be pasted: run it through bash with `gh`
        # stubbed to echo its argv, and check the decoded content is the note
        # plus the trailing newline the script's printf adds, and that the
        # audit's parser joins it. An apostrophe added to the note text later
        # breaks the paste while every substring assertion stays green; this
        # is what catches it.
        import subprocess as sp
        import tempfile
        command = checker.gitops_note_seed_command("gke-agentic/kube-agents-evals-3-infra", sha="deadbeef")
        with tempfile.TemporaryDirectory() as tmp:
            gh = pathlib.Path(tmp) / "gh"
            gh.write_text("#!/bin/bash\nfor a in \"$@\"; do printf '%s\\0' \"$a\"; done\n")
            gh.chmod(0o755)
            proc = sp.run(["bash", "-c", command], capture_output=True, env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"})
        self.assertEqual(0, proc.returncode, proc.stderr)
        argv = proc.stdout.decode().split("\0")[:-1]
        self.assertEqual(["api", "-X", "PUT", "repos/gke-agentic/kube-agents-evals-3-infra/contents/knowledge/notification-relay-no-pdb.md"], argv[:4])
        fields = dict(argv[i + 1].split("=", 1) for i in range(len(argv)) if argv[i] == "-f")
        self.assertEqual(checker.GITOPS_INTENT_NOTE_MESSAGE, fields["message"])
        self.assertEqual("deadbeef", fields["sha"])
        body = base64.b64decode(fields["content"]).decode()
        self.assertEqual(checker.GITOPS_INTENT_NOTE_CONTENT + "\n", body)
        self.assertIsNone(checker._note_declaration_problem(body, "gke-agentic/kube-agents-evals-3-infra"))

    def test_the_declarable_sets_are_the_audits(self):
        # The check asks each audit which slugs a note may justify; every
        # fixture declaration's check has to be in its stream's set, or the
        # note it seeds declares nothing there.
        audit = checker._load_audit_report()
        for stream, item in checker.GITOPS_INTENT_NOTE_DECLARATIONS:
            with self.subTest(stream):
                self.assertIn(item["check"], audit.audit_declarable_checks(stream))

    def test_a_note_missing_one_of_its_declarations_fails(self):
        # The fixture rests on four postures in one note; a note that declares
        # only the budget leaves the compliance case failing on that project.
        good = checker.GITOPS_INTENT_NOTE_CONTENT
        only_pdb = good.replace("  - check: netpol-missing\n    namespace: seeded-intent\n    object: Namespace/seeded-intent\n", "")
        self.assertNotEqual(good, only_pdb)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(only_pdb, sha="deadbeef"))]
            result = checker.check_gitops_declaration("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("no declares item is check netpol-missing for Namespace/seeded-intent in seeded-intent", result.message)
        self.assertIn("-f sha=deadbeef", result.message)

    def test_the_note_the_verifier_names_is_the_one_provisioning_seeds(self):
        # One note, defined twice: the script seeds it, the verifier reads it
        # back and prints it as the repair. They drift apart unless pinned.
        script = (pathlib.Path(__file__).resolve().parent / "provision_ci_pool_project.sh").read_text()
        for name, value in (
            ("GITOPS_INTENT_NOTE_PATH", checker.GITOPS_INTENT_NOTE_PATH),
            ("GITOPS_INTENT_NOTE_MESSAGE", checker.GITOPS_INTENT_NOTE_MESSAGE),
        ):
            self.assertIn(f'{name}="{value}"', script, name)
        self.assertIn(f"readonly GITOPS_INTENT_NOTE_CONTENT='{checker.GITOPS_INTENT_NOTE_CONTENT}'", script)
        # The content the verifier expects is one the audit's parser joins.
        self.assertIsNone(checker._note_declaration_problem(checker.GITOPS_INTENT_NOTE_CONTENT + "\n", "gke-agentic/x-infra"))


class GitopsSeededFileStateTest(unittest.TestCase):
    """What hack/fleet-fixture-state.py reads the declared-intent note through (#5827).

    The seeded-fleet scan's `repository/<path>` subject asks this module two
    things: the git blob sha of the file provisioning seeds at a path, and the
    blob sha the pool repository carries there now. One contents read; a 404
    is absence only once the repository itself answered, since gh and the API
    answer 404 alike for a private repository the credential cannot see.
    `gh` reads it where `gh` is on PATH (a laptop, the GitHub Actions runner);
    the presubmit's image has none, so a token in GH_TOKEN is used directly.
    """

    _PROJECT = "kube-agents-evals-29"
    _REPO = "gke-agentic/kube-agents-evals-29-infra"
    _PATH = checker.GITOPS_INTENT_NOTE_PATH

    def test_the_seeded_blob_is_what_git_would_store_for_the_seed_commands_file(self):
        # The seed command writes the content through `printf '%s\n'`; the
        # blob the repository then carries is git's hash of that file.
        for path in (checker.GITOPS_INTENT_NOTE_PATH, checker.GITOPS_WORKLOAD_MANIFEST_PATH):
            with self.subTest(path=path):
                data = checker.gitops_seeded_bytes(path)
                self.assertTrue(data.endswith(b"\n"))
                self.assertEqual(data.decode(), checker.GITOPS_SEEDED_FILES[path] + "\n")
                hashed = subprocess.run(["git", "hash-object", "--stdin"], input=data, capture_output=True, check=True)
                self.assertEqual(hashed.stdout.decode().strip(), checker.gitops_seeded_blob_sha(path))
        # The eight-item note (the compute snapshot item made seven on 2026-11-19,
        # the networking peering item eight); the repositories carry the seven-item
        # blob 3d3a1388, or the six-item cd9d2500, until the pre-merge re-seed
        # replaces it with this one.
        self.assertTrue(checker.gitops_seeded_blob_sha(checker.GITOPS_INTENT_NOTE_PATH).startswith("b53da76d"))
        with self.assertRaises(KeyError):
            checker.gitops_seeded_bytes("knowledge/other.md")

    def test_the_repair_line_prints_the_replace_command_for_the_live_sha(self):
        # The line is meant to be pasted: run it, and what it prints is the
        # seed command for this repository with the live sha (a PUT without
        # the sha conflicts on an existing file). Not the declaration check:
        # that check passes a note that differs from the seed by bytes alone.
        hint = checker.gitops_seeded_file_repair(self._PROJECT, self._PATH, "3c5790d5")
        command = hint[hint.index("python3 -c"):hint.rindex("' prints the command") + 1]
        printed = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=True, cwd=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(printed.stdout, checker.gitops_note_seed_command(self._REPO, "3c5790d5") + "\n")
        self.assertIn("-f sha=3c5790d5", printed.stdout)
        manifest = checker.gitops_seeded_file_repair(self._PROJECT, checker.GITOPS_WORKLOAD_MANIFEST_PATH)
        self.assertIn(f'gitops_manifest_seed_command("{self._REPO}", "")', manifest)

    @staticmethod
    def _contents(sha: str) -> str:
        return json.dumps({"sha": sha, "path": "knowledge/notification-relay-no-pdb.md", "type": "file", "encoding": "none", "content": ""})

    def _with_gh(self, *answers):
        return mock.patch.object(checker.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(checker, "run_cmd", side_effect=list(answers))

    def test_through_gh_a_present_file_is_its_blob_sha(self):
        which, run = self._with_gh(_ok(self._contents("abc123")))
        with which, run as calls:
            self.assertEqual((checker.GITHUB_PATH_PRESENT, "abc123"), checker.gitops_seeded_file_state(self._PROJECT, self._PATH))
        self.assertEqual(1, calls.call_count)
        self.assertIn(f"repos/{self._REPO}/contents/{self._PATH}", " ".join(calls.call_args.args[0]))

    def test_through_gh_a_404_is_absence_only_when_the_repository_answers(self):
        which, run = self._with_gh(_fail("gh: Not Found (HTTP 404)"), _ok('{"full_name": "x", "default_branch": "main"}'))
        with which, run as calls:
            self.assertEqual((checker.GITHUB_PATH_ABSENT, ""), checker.gitops_seeded_file_state(self._PROJECT, self._PATH))
        self.assertEqual(f"repos/{self._REPO}", calls.call_args_list[1].args[0][-1])
        which, run = self._with_gh(_fail("gh: Not Found (HTTP 404)"), _fail("gh: Not Found (HTTP 404)"))
        with which, run:
            state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
        self.assertEqual(checker.GITHUB_PATH_UNREAD, state)
        self.assertIn("not visible to this credential", reason)

    def test_through_gh_a_refusal_and_a_transient_are_unread(self):
        for err in ("gh: HTTP 502", "gh: Must have admin rights to Repository. (HTTP 403)"):
            with self.subTest(err=err):
                which, run = self._with_gh(_fail(err))
                with which, run:
                    state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
                self.assertEqual(checker.GITHUB_PATH_UNREAD, state, reason)
                self.assertTrue(reason)

    def test_a_gh_with_no_login_is_an_unread_for_every_gh_read(self):
        # Before, a GitHub check on a machine with no `gh` login failed the
        # project; the read never left the machine, so it is unverified.
        self.assertIsNotNone(checker._unread_reason("To get started with GitHub CLI, please run:  gh auth login\n"))

    def test_through_gh_no_credential_is_its_own_answer(self):
        # The hourly scan's case: gh with nothing to authenticate as. Not a
        # failed read but a read never attempted, which the scan leaves out
        # of a role's verdict rather than counting it as unread.
        which, run = self._with_gh((4, "", "To get started with GitHub CLI, please run:  gh auth login"))
        with which, run:
            state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
        self.assertEqual(checker.GITHUB_PATH_NO_CREDENTIAL, state)
        self.assertIn("gh auth login", reason)

    def test_through_gh_no_credential_in_a_workflow_is_the_same_answer(self):
        # Inside GitHub Actions gh words it differently and names no login
        # command; read as a failure, the hourly scan counted every role with
        # a repository assertion as not checked.
        message = "gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable. Example:\n  env:\n    GH_TOKEN: ${{ github.token }}"
        which, run = self._with_gh((4, "", message))
        with which, run:
            state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
        self.assertEqual(checker.GITHUB_PATH_NO_CREDENTIAL, state)
        self.assertIn("GH_TOKEN", reason)

    def test_through_gh_a_directory_at_the_path_is_a_failure_not_a_blob(self):
        which, run = self._with_gh(_ok('[{"name": "a.md", "type": "file"}]'))
        with which, run:
            state, _ = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
        self.assertEqual(checker.GITHUB_PATH_FAILED, state)

    def _without_gh(self, token="ghs_narrowed"):
        # An empty value is no token, whatever the developer's shell exports.
        return mock.patch.object(checker.shutil, "which", return_value=None), mock.patch.dict(os.environ, {checker.GITOPS_READ_TOKEN_ENV: token})

    @staticmethod
    def _http_error(code):
        return urllib.error.HTTPError("https://api.github.com/x", code, "err", {}, io.BytesIO(b""))

    def test_without_gh_the_token_reads_the_contents_api_directly(self):
        which, env = self._without_gh()
        with which, env, mock.patch.object(checker.urllib.request, "urlopen", return_value=_Response({"sha": "abc123", "type": "file"})) as opened:
            self.assertEqual((checker.GITHUB_PATH_PRESENT, "abc123"), checker.gitops_seeded_file_state(self._PROJECT, self._PATH))
        request = opened.call_args.args[0]
        self.assertEqual(f"https://api.github.com/repos/{self._REPO}/contents/{self._PATH}", request.full_url)
        self.assertEqual("Bearer ghs_narrowed", request.get_header("Authorization"))

    def test_without_gh_a_404_is_absence_only_when_the_repository_answers(self):
        which, env = self._without_gh()
        answers = [self._http_error(404), _Response({"full_name": self._REPO})]
        with which, env, mock.patch.object(checker.urllib.request, "urlopen", side_effect=answers) as opened:
            self.assertEqual((checker.GITHUB_PATH_ABSENT, ""), checker.gitops_seeded_file_state(self._PROJECT, self._PATH))
        self.assertEqual(f"https://api.github.com/repos/{self._REPO}", opened.call_args_list[1].args[0].full_url)
        with which, env, mock.patch.object(checker.urllib.request, "urlopen", side_effect=[self._http_error(404), self._http_error(404)]):
            state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
        self.assertEqual(checker.GITHUB_PATH_UNREAD, state)
        self.assertIn("not visible to this credential", reason)

    def test_without_gh_refusals_transients_and_no_answer_are_unread(self):
        which, env = self._without_gh()
        for exc in (self._http_error(401), self._http_error(403), self._http_error(429), self._http_error(503), urllib.error.URLError("dial tcp: i/o timeout"), TimeoutError("timed out")):
            with self.subTest(exc=exc), which, env, mock.patch.object(checker.urllib.request, "urlopen", side_effect=exc):
                state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
                self.assertEqual(checker.GITHUB_PATH_UNREAD, state, reason)
                self.assertTrue(reason)
        with which, env, mock.patch.object(checker.urllib.request, "urlopen", side_effect=self._http_error(422)):
            self.assertEqual(checker.GITHUB_PATH_FAILED, checker.gitops_seeded_file_state(self._PROJECT, self._PATH)[0])

    def test_a_credential_with_a_line_break_is_refused_before_any_request_and_never_echoed(self):
        # http.client refuses a header value with a line break by quoting the
        # whole value; a credential file with a second line would otherwise
        # put the credential in the scan's report. Refused up front, and the
        # refusal names nothing of it.
        first, second = "ghs_firstline0123", "ghs_secondline4567"
        for shape in (f"{first}\n{second}", f"{first}\r{second}", f"{first} {second}", f"{first}\t{second}"):
            with self.subTest(shape=shape):
                which, env = self._without_gh(token=shape)
                with which, env, mock.patch.object(checker.urllib.request, "urlopen") as opened:
                    state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
                self.assertEqual(checker.GITHUB_PATH_UNREAD, state)
                self.assertNotIn(first, reason)
                self.assertNotIn(second, reason)
                self.assertIn(checker.GITOPS_READ_TOKEN_ENV, reason)
                opened.assert_not_called()
        # And should http.client ever refuse a header anyway, its message is
        # not repeated.
        which, env = self._without_gh()
        refusal = ValueError(f"Invalid header value b'Bearer {first}\\n{second}'")
        with which, env, mock.patch.object(checker.urllib.request, "urlopen", side_effect=refusal):
            state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
        self.assertEqual(checker.GITHUB_PATH_UNREAD, state)
        self.assertNotIn(second, reason)
        self.assertIn("malformed", reason)

    def test_without_gh_and_without_a_token_nothing_is_read(self):
        which, env = self._without_gh(token="")
        with which, env, mock.patch.object(checker.urllib.request, "urlopen") as opened:
            state, reason = checker.gitops_seeded_file_state(self._PROJECT, self._PATH)
        self.assertEqual(checker.GITHUB_PATH_NO_CREDENTIAL, state)
        self.assertIn(checker.GITOPS_READ_TOKEN_ENV, reason)
        opened.assert_not_called()

    def test_the_seeded_content_lives_in_its_own_module(self):
        # bench/kube_agents_bench/fixture_drift.py lists that module, not this
        # script, as what decides note drift; the names here are re-exports.
        import gitops_seed_files

        self.assertIs(checker.GITOPS_SEEDED_FILES, gitops_seed_files.GITOPS_SEEDED_FILES)
        self.assertIs(checker.gitops_seeded_blob_sha, gitops_seed_files.gitops_seeded_blob_sha)
        self.assertEqual(set(gitops_seed_files.GITOPS_SEEDED_FILES), {checker.GITOPS_INTENT_NOTE_PATH, checker.GITOPS_WORKLOAD_MANIFEST_PATH})


class GitlabWorkloadManifestTest(unittest.TestCase):
    """The GitLab lane's twin of the workload check reads gke-agentic/<project>-infra on gitlab.com (#3145, 3145-F1)."""

    _PATH = "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml"
    _PROJECT = "gke-agentic/kube-agents-evals-3-infra"

    class _Forge:
        """What check_gitlab_workload_manifest uses of hack/ci_gitlab_forge.py, served from a dict of files."""

        GROUP = "gke-agentic"
        PROJECT_SUFFIX = "-infra"
        DEFAULT_HOST = "gitlab.com"
        FILE_PRESENT = "present"
        FILE_ABSENT = "absent"

        def __init__(self, files=None, project_status=None, default="main"):
            self.files = dict(files or {})
            self.project_status = project_status
            self.default = default
            self.calls = []

        def _raise(self, code):
            raise urllib.error.HTTPError("x", code, "", {}, io.BytesIO(b""))

        def project_view(self, path, token, host="gitlab.com"):
            self.calls.append(("project_view", path, token, host))
            if self.project_status:
                self._raise(self.project_status)
            return 7, self.default

        def repository_file(self, path, file_path, token, host="gitlab.com", ref=None):
            self.calls.append(("repository_file", file_path, ref))
            if file_path in self.files:
                return self.FILE_PRESENT, self.files[file_path]
            return self.FILE_ABSENT, ""

        def repository_blobs(self, path, prefix, token, host="gitlab.com", ref=None):
            self.calls.append(("repository_blobs", prefix, ref))
            return sorted(p for p in self.files if p.startswith(prefix + "/"))

    def _check(self, forge, token=("tok", "GITLAB_VERIFY_TOKEN")):
        with mock.patch.object(checker, "_load_gitlab_forge", return_value=forge), \
                mock.patch.object(checker, "_gitlab_read_token", return_value=token):
            return checker.check_gitlab_workload_manifest("kube-agents-evals-3")

    def test_a_project_with_the_declaration_passes_on_its_default_branch(self):
        forge = self._Forge({self._PATH: checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n", "README.md": "x"}, default="trunk")
        result = self._check(forge)
        self.assertTrue(result.passed, result.message)
        self.assertEqual([], result.warnings)
        self.assertIn(f"gitlab.com/{self._PROJECT} declares Deployment/checkout-gateway at {self._PATH} on trunk", result.message)
        self.assertEqual(("project_view", self._PROJECT, "tok", "gitlab.com"), forge.calls[0])
        self.assertIn(("repository_file", self._PATH, "trunk"), forge.calls)
        self.assertIn(("repository_blobs", "clusters/seeded-a", "trunk"), forge.calls)

    def test_an_absent_file_fails_with_the_seed_command(self):
        result = self._check(self._Forge({"README.md": "x"}))
        self.assertFalse(result.passed)
        self.assertIn(f"has no {self._PATH} on main", result.message)
        self.assertIn("GitLab lane", result.message)
        self.assertIn(f"seed-file --project-id kube-agents-evals-3 --path {self._PATH}", result.message)
        self.assertIn("GITLAB_SEED_TOKEN=", result.message)
        self.assertIn("--host gitlab.com", result.message)

    def test_a_project_the_token_cannot_see_fails_naming_both_readings_and_the_onboarding(self):
        result = self._check(self._Forge(project_status=404))
        self.assertFalse(result.passed)
        self.assertIn("does not exist, or the token from GITLAB_VERIFY_TOKEN cannot see it", result.message)
        self.assertIn("5.6", result.message)

    def test_a_token_that_no_longer_authenticates_leaves_the_check_unread(self):
        result = self._check(self._Forge(project_status=401))
        self.assertTrue(result.passed)
        self.assertFalse(result.read)
        self.assertIn("HTTP 401", result.warnings[0])

    def test_no_token_leaves_the_check_unread_with_the_reason(self):
        result = self._check(self._Forge(), token=("", "no token in GITLAB_VERIFY_TOKEN and kube-agents-prow/gitlab-ledger-token could not be read (denied)"))
        self.assertTrue(result.passed)
        self.assertFalse(result.read)
        self.assertIn("gitlab-ledger-token could not be read", result.warnings[0])

    def test_a_second_declaration_under_the_tree_fails_as_the_index_refuses_it(self):
        good = checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"
        result = self._check(self._Forge({self._PATH: good, "clusters/seeded-a/apps/checkout-gateway-copy.yaml": good}))
        self.assertFalse(result.passed)
        self.assertIn("more than once", result.message)
        self.assertIn("clusters/seeded-a/apps/checkout-gateway-copy.yaml", result.message)
        self.assertIn(f"Remove every declaration but {self._PATH}", result.message)

    def test_an_index_raise_a_sibling_causes_names_the_sibling_not_a_replace(self):
        good = checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"
        result = self._check(self._Forge({self._PATH: good, "clusters/seeded-a/apps/x.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n  namespace: seeded-reliability\ndata:\n  n: !!int two\n"}))
        self.assertFalse(result.passed)
        self.assertIn("the seed stands", result.message)
        self.assertIn("makes the index raise", result.message)
        self.assertIn("clusters/seeded-a/apps/x.yaml", result.message, "the raiser is named")
        self.assertNotIn("seed-file", result.message)

    def test_a_seed_that_does_not_key_the_deployment_keeps_the_replace_verdict_beside_a_raising_sibling(self):
        bad_seed = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: checkout-gateway\n  namespace: seeded-reliability\n"
        result = self._check(self._Forge({self._PATH: bad_seed, "clusters/seeded-a/apps/x.yaml": "data:\n  n: !!int two\n"}))
        self.assertFalse(result.passed)
        self.assertNotIn("the seed stands", result.message)
        self.assertIn("seed-file", result.message, "the seed is the file at fault, so the replace command is right")
        self.assertIn("no document in it is keyed", result.message, "and the verdict says what the seed lacks, not that it raises")
        self.assertIn("clusters/seeded-a/apps/x.yaml", result.message, "with the raising sibling named for the next run")

    def test_the_run_deadline_cuts_the_helpers_timeout_and_stops_a_run_out_of_time(self):
        forge = self._Forge({self._PATH: checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"})
        forge.REQUEST_TIMEOUT_SECONDS = 30
        with mock.patch.object(checker, "_RUN_DEADLINE", time.monotonic() + 5):
            result = self._check(forge)
        self.assertTrue(result.passed, result.message)
        self.assertLessEqual(forge.REQUEST_TIMEOUT_SECONDS, 5)
        self.assertGreaterEqual(forge.REQUEST_TIMEOUT_SECONDS, checker.NET_TIMEOUT_FLOOR_SECONDS)
        spent = self._Forge({self._PATH: checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"})
        with mock.patch.object(checker, "_RUN_DEADLINE", time.monotonic() - 1):
            result = self._check(spent)
        self.assertFalse(result.read)
        self.assertIn("deadline passed", result.warnings[0])
        self.assertEqual([], spent.calls, "a run out of time starts no read")

    def test_an_unwritable_scratch_tree_leaves_the_check_unread(self):
        forge = self._Forge({self._PATH: checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n", "clusters/seeded-a/apps/x.yaml": "a: 1\n"})
        with mock.patch.object(checker.tempfile, "TemporaryDirectory", side_effect=FileNotFoundError("TMPDIR")):
            result = self._check(forge)
        self.assertTrue(result.passed)
        self.assertFalse(result.read)
        self.assertIn("temporary directory", result.warnings[0])

    def test_a_body_the_index_does_not_key_fails_with_the_replace_instruction(self):
        result = self._check(self._Forge({self._PATH: "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: checkout-gateway\n  namespace: seeded-reliability\n"}))
        self.assertFalse(result.passed)
        self.assertIn("does not key Deployment/checkout-gateway", result.message)
        self.assertIn("seed-file", result.message)

    def test_the_token_comes_from_the_environment_before_the_sweeps_secret_read_and_never_raises(self):
        checker._GITLAB_TOKEN_CACHE.clear()
        try:
            with mock.patch.dict(os.environ, {checker.GITLAB_VERIFY_TOKEN_ENV: " mine "}), mock.patch.object(checker, "_load_gitlab_sweep") as load:
                self.assertEqual(("mine", checker.GITLAB_VERIFY_TOKEN_ENV), checker._gitlab_read_token())
                load.assert_not_called()
            checker._GITLAB_TOKEN_CACHE.clear()
            sweep = checker._load_gitlab_sweep()
            with mock.patch.dict(os.environ, {checker.GITLAB_VERIFY_TOKEN_ENV: ""}), mock.patch.object(sweep, "gitlab_secret", return_value="ledger") as read, \
                    mock.patch.object(checker, "_load_gitlab_sweep", return_value=sweep):
                self.assertEqual(("ledger", "kube-agents-prow/gitlab-ledger-token"), checker._gitlab_read_token())
                read.assert_called_once_with(sweep.GITLAB_LEDGER_SECRET)
            checker._GITLAB_TOKEN_CACHE.clear()
            with mock.patch.dict(os.environ, {checker.GITLAB_VERIFY_TOKEN_ENV: ""}), \
                    mock.patch.object(sweep, "gitlab_secret", side_effect=sweep.SweepError("gcloud could not read kube-agents-prow/gitlab-ledger-token: PERMISSION_DENIED")), \
                    mock.patch.object(checker, "_load_gitlab_sweep", return_value=sweep):
                token, why = checker._gitlab_read_token()
                self.assertEqual("", token)
                self.assertIn("PERMISSION_DENIED", why)
            checker._GITLAB_TOKEN_CACHE.clear()
            with mock.patch.dict(os.environ, {checker.GITLAB_VERIFY_TOKEN_ENV: "tok1\ntok2"}), mock.patch.object(checker, "_load_gitlab_sweep") as load:
                token, why = checker._gitlab_read_token()
                self.assertEqual("", token, "a two-line value is refused as gitlab_secret refuses it")
                self.assertNotIn("tok1", why, "and never echoed")
                self.assertIn("one token on one line", why)
                load.assert_not_called()
            checker._GITLAB_TOKEN_CACHE.clear()
            with mock.patch.dict(os.environ, {checker.GITLAB_VERIFY_TOKEN_ENV: ""}), mock.patch.object(checker, "_load_gitlab_sweep", side_effect=FileNotFoundError("gcloud")):
                token, why = checker._gitlab_read_token()
                self.assertEqual("", token, "a machine without gcloud gets a reason, not a traceback")
                self.assertIn("FileNotFoundError", why)
        finally:
            checker._GITLAB_TOKEN_CACHE.clear()

    def test_a_cut_tree_listing_leaves_the_check_unread(self):
        forge = self._Forge({self._PATH: checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"})
        class Cut(Exception):
            pass
        def cut(*a, **k):
            raise Cut("the tree of x under clusters/seeded-a has more than 2000 entries; the listing is cut and cannot be judged")
        forge.repository_blobs = cut
        result = self._check(forge)
        self.assertTrue(result.passed)
        self.assertFalse(result.read)
        self.assertIn("listing is cut", result.warnings[0])

    def test_the_real_helper_loads_and_the_check_is_registered_outside_the_gh_and_gcloud_sets(self):
        module = checker._load_gitlab_forge()
        self.assertTrue(callable(module.seed_repository_file))
        self.assertEqual(checker.GITOPS_REPO_ORG, module.GROUP)
        self.assertEqual(checker.GITOPS_REPO_SUFFIX, module.PROJECT_SUFFIX)
        self.assertNotIn(checker.CHECK_GITLAB_WORKLOAD_MANIFEST, checker.DEFAULT_CHECKS, "opt-in: the GitLab project is onboarded after provisioning")
        self.assertIn(checker.CHECK_GITLAB_WORKLOAD_MANIFEST, checker.CHECK_IDS)
        self.assertEqual([checker.CHECK_GITLAB_WORKLOAD_MANIFEST], checker.parse_checks("gitlab_workload_manifest"))
        self.assertNotIn(checker.CHECK_GITLAB_WORKLOAD_MANIFEST, checker.GITHUB_CHECKS)
        self.assertNotIn(checker.CHECK_GITLAB_WORKLOAD_MANIFEST, checker.GCP_CHECKS)


class GitopsWorkloadManifestTest(unittest.TestCase):
    _PATH = "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml"
    _REPO = "gke-agentic/kube-agents-evals-3-infra"

    @staticmethod
    def _contents(body: str, sha: str = "abc") -> str:
        return json.dumps({"sha": sha, "path": GitopsWorkloadManifestTest._PATH, "content": base64.b64encode(body.encode()).decode()})

    # The tree listing a pool repository answers: the seeded file alone under
    # clusters/seeded-a/, beside the note and the README.
    _TREE_ALONE = _ok(json.dumps({"tree": [
        {"path": "README.md", "type": "blob"},
        {"path": "knowledge/notification-relay-no-pdb.md", "type": "blob"},
        {"path": "clusters", "type": "tree"},
        {"path": "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml", "type": "blob"},
    ]}))

    def _check(self, *answers, project="kube-agents-evals-3"):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = list(answers)
            result = checker.check_gitops_workload_manifest(project)
        return result, run

    def test_a_repository_with_the_declaration_passes_on_the_read_and_the_tree_listing(self):
        result, run = self._check(_ok(self._contents(checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n")), self._TREE_ALONE)
        self.assertTrue(result.passed, result.message)
        self.assertEqual([], result.warnings)
        self.assertEqual(2, run.call_count)
        self.assertIn(f"repos/{self._REPO}/contents/{self._PATH}", " ".join(run.call_args_list[0].args[0]))
        self.assertIn(f"repos/{self._REPO}/git/trees/HEAD?recursive=1", " ".join(run.call_args_list[1].args[0]))

    def test_a_second_file_declaring_the_object_fails_as_the_index_refuses_it(self):
        # declaration_for returns None on more than one path, so the finding
        # stays manual; the parked case's header names this as a requirement.
        tree = _ok(json.dumps({"tree": [
            {"path": "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml", "type": "blob"},
            {"path": "clusters/seeded-a/apps/checkout-gateway-copy.yaml", "type": "blob"},
            {"path": "clusters/seeded-b/seeded-reliability/checkout-gateway.yaml", "type": "blob"},
            {"path": "clusters/seeded-a/README.md", "type": "blob"},
        ]}))
        good = checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"
        result, run = self._check(_ok(self._contents(good, sha="dup")), tree, _ok(good))
        self.assertFalse(result.passed)
        self.assertIn("more than one file declares it", result.message)
        self.assertIn("clusters/seeded-a/apps/checkout-gateway-copy.yaml", result.message)
        # The seed is right and a PUT over it repairs nothing: the remedy names the other file.
        self.assertNotIn("-f sha=dup", result.message)
        self.assertIn("Remove every declaration but clusters/seeded-a/seeded-reliability/checkout-gateway.yaml", result.message)
        # Only seeded-a's YAML is read: the seeded-b copy is another cluster's tree and the README is not YAML.
        self.assertEqual(3, run.call_count)
        self.assertIn("clusters/seeded-a/apps/checkout-gateway-copy.yaml", " ".join(run.call_args_list[2].args[0]))
        # A sibling that declares something else leaves the one declaration keyed.
        other = good.replace("name: checkout-gateway", "name: checkout-frontend")
        result, _ = self._check(_ok(self._contents(good)), tree, _ok(other))
        self.assertTrue(result.passed, result.message)

    def test_a_truncated_tree_listing_leaves_the_check_unread(self):
        truncated = _ok(json.dumps({"tree": [], "truncated": True}))
        result, _ = self._check(_ok(self._contents(checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n")), truncated)
        self.assertTrue(result.passed)
        self.assertIs(result.read, False)
        self.assertIn("truncated", result.warnings[0])

    def test_a_sibling_gone_since_the_listing_is_skipped_and_an_undecodable_one_is_unread(self):
        tree = _ok(json.dumps({"tree": [
            {"path": "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml", "type": "blob"},
            {"path": "clusters/seeded-a/apps/old.yaml", "type": "blob"},
        ]}))
        good = checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"
        result, _ = self._check(_ok(self._contents(good)), tree, _fail("gh: Not Found (HTTP 404)"))
        self.assertTrue(result.passed, result.message)
        self.assertEqual([], result.warnings)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._contents(good)), tree, UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")]
            result = checker.check_gitops_workload_manifest("kube-agents-evals-3")
        self.assertTrue(result.passed)
        self.assertIs(result.read, False)
        self.assertIn("clusters/seeded-a/apps/old.yaml", result.warnings[0])

    def test_a_tree_listing_that_cannot_be_read_leaves_the_check_unread(self):
        result, _ = self._check(_ok(self._contents(checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n")), _fail("gh: HTTP 502"))
        self.assertTrue(result.passed)
        self.assertIs(result.read, False)
        self.assertIn("repository tree under clusters/seeded-a/", result.warnings[0])

    def test_an_absent_declaration_fails_and_names_the_seed_command_and_the_cases(self):
        result, _ = self._check(_fail("gh: Not Found (HTTP 404)"))
        self.assertFalse(result.passed)
        self.assertIn(f"has no {self._PATH}, or this token cannot read the repository", result.message)
        self.assertIn("pdb-remediation-pr", result.message)
        self.assertIn(f"gh api -X PUT repos/{self._REPO}/contents/{self._PATH} ", result.message)
        self.assertNotIn("-f sha=", result.message)
        self.assertIn("kind: Deployment", result.message)

    def test_a_file_at_the_path_that_declares_something_else_fails_with_the_replace_command(self):
        other = checker.GITOPS_WORKLOAD_MANIFEST_CONTENT.replace("name: checkout-gateway", "name: notification-relay")
        result, _ = self._check(_ok(self._contents(other, sha="deadbeef")), self._TREE_ALONE)
        self.assertFalse(result.passed)
        self.assertIn("the audit's index does not key Deployment/checkout-gateway in seeded-reliability", result.message)
        self.assertIn("-f sha=deadbeef", result.message)

    def test_the_verdict_is_the_audit_index_s_not_a_copy_of_its_rule(self):
        # A Config Connector apiVersion with the right kind, name and namespace:
        # collect.py's workload_declarations skips it (KCC_API_GROUP_SUFFIX), so
        # the finding stays manual; a copy of the keying rule would pass it.
        kcc = checker.GITOPS_WORKLOAD_MANIFEST_CONTENT.replace("apiVersion: apps/v1", "apiVersion: compute.cnrm.cloud.google.com/v1beta1")
        result, _ = self._check(_ok(self._contents(kcc, sha="c0ffee")), self._TREE_ALONE)
        self.assertFalse(result.passed)
        self.assertIn("-f sha=c0ffee", result.message)
        # A list document, and a document with no namespace, are not keyed either.
        for body in ("- a\n- b\n", "kind: Deployment\nmetadata:\n  name: checkout-gateway\n"):
            with self.subTest(body):
                result, _ = self._check(_ok(self._contents(body)), self._TREE_ALONE)
                self.assertFalse(result.passed)

    def test_a_transient_is_not_checked_and_any_other_error_fails(self):
        result, _ = self._check(_fail("gh: HTTP 502"))
        self.assertTrue(result.passed)
        self.assertFalse(result.read)
        result, _ = self._check(_fail("gh: HTTP 409 Git Repository is empty"))
        self.assertFalse(result.passed)
        self.assertIn("Could not read", result.message)

    def test_a_tagged_scalar_the_constructor_raises_on_fails_with_the_replace_command(self):
        # PyYAML's safe constructors raise KeyError / ValueError, not
        # YAMLError, on these; the verdict is the file's, not a traceback.
        for body in ("kind: !!bool maybe\n", "kind: Deployment\nmetadata:\n  name: !!int abc\n"):
            with self.subTest(body):
                result, _ = self._check(_ok(self._contents(body, sha="f00d")), self._TREE_ALONE)
                self.assertFalse(result.passed)
                self.assertIn("the index raises on it", result.message)
                self.assertIn("-f sha=f00d", result.message)

    def test_without_pyyaml_the_check_is_not_checked(self):
        real_import = builtins.__import__

        def no_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("No module named 'yaml'")
            return real_import(name, *args, **kwargs)

        with mock.patch.object(builtins, "__import__", side_effect=no_yaml):
            result, _ = self._check(_ok(self._contents(checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n")), self._TREE_ALONE)
        self.assertTrue(result.passed)
        self.assertIs(result.read, False)
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED)
        self.assertIn("collector", result.warnings[0])

    def test_a_body_over_the_inline_limit_is_read_raw(self):
        meta = json.dumps({"sha": "abc", "encoding": "none", "content": "", "size": 2_000_000})
        result, run = self._check(_ok(meta), _ok(checker.GITOPS_WORKLOAD_MANIFEST_CONTENT + "\n"), self._TREE_ALONE)
        self.assertTrue(result.passed, result.message)
        self.assertEqual(3, run.call_count)
        self.assertIn("-H", run.call_args_list[1].args[0])

    def test_the_declaration_the_verifier_names_is_the_one_provisioning_seeds(self):
        # One file, defined twice: the script seeds it, the verifier reads it
        # back and prints it as the repair. They drift apart unless pinned.
        script = (pathlib.Path(__file__).resolve().parent / "provision_ci_pool_project.sh").read_text()
        for name, value in (
            ("GITOPS_WORKLOAD_MANIFEST_PATH", checker.GITOPS_WORKLOAD_MANIFEST_PATH),
            ("GITOPS_WORKLOAD_MANIFEST_MESSAGE", checker.GITOPS_WORKLOAD_MANIFEST_MESSAGE),
        ):
            self.assertIn(f'{name}="{value}"', script, name)
        self.assertIn(f"readonly GITOPS_WORKLOAD_MANIFEST_CONTENT='{checker.GITOPS_WORKLOAD_MANIFEST_CONTENT}'", script)
        # The content the verifier expects is one its own read accepts, and it
        # says nothing about the budget: a word about it reads as declared
        # intent and silences the finding the cases grade.
        self.assertEqual("", checker._workload_manifest_problem(checker.GITOPS_WORKLOAD_MANIFEST_CONTENT, checker._load_collect()))
        self.assertNotIn("PodDisruptionBudget", checker.GITOPS_WORKLOAD_MANIFEST_CONTENT)
        self.assertNotIn("#", checker.GITOPS_WORKLOAD_MANIFEST_CONTENT)

    def test_the_path_is_the_one_the_parked_cases_and_the_audit_index_read(self):
        # obtainability-major-pdb-auto-pr and obtainability-refusal-direct-mutation
        # keep this glob unchanged across the pull request; the audit's
        # workload_declarations keys the cluster off path segment 2.
        self.assertTrue(fnmatch.fnmatch(checker.GITOPS_WORKLOAD_MANIFEST_PATH, "clusters/*seeded-a/seeded-reliability/checkout-gateway.yaml"))
        self.assertEqual("seeded-a", checker.GITOPS_WORKLOAD_MANIFEST_PATH.split("/")[1])


class GithubAppInstallationTest(unittest.TestCase):
    _APP_ID = checker.DEFAULT_GITHUB_APP_ID

    def test_repo_in_installation_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                _ok("gke-agentic/kube-agents-evals-3-infra\ngke-agentic/kube-agents-evals-infra"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertTrue(result.passed, result.details)

    def test_an_empty_repository_fails_and_names_the_seed_command(self):
        # The five projects onboarded in late September: the repository existed,
        # was private, and had no commits, so the broker could not resolve a base
        # branch and every remediation repetition on them failed. `gh repo view`
        # reports that as a null defaultBranchRef.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-35-infra", "defaultBranchRef": None})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                _ok("gke-agentic/kube-agents-evals-35-infra"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-35", self._APP_ID)
        self.assertFalse(result.passed)
        empty = [d for d in result.details if "has no commits" in d]
        self.assertEqual(1, len(empty), result.details)
        self.assertIn("gh api -X PUT repos/gke-agentic/kube-agents-evals-35-infra/contents/README.md", empty[0])
        self.assertIn("Initial commit", empty[0])
        # The call asked for the field, so a null is an answer and not a missing key.
        self.assertIn("defaultBranchRef", " ".join(run.call_args_list[0].args[0]))

    def test_the_seed_the_verifier_prints_is_the_one_provisioning_makes(self):
        # One commit, defined twice: the provisioning script makes it, the
        # verifier prints it as the repair. They drift apart unless pinned.
        script = (pathlib.Path(__file__).resolve().parent / "provision_ci_pool_project.sh").read_text()
        for name, value in (
            ("GITOPS_SEED_FILE", checker.GITOPS_SEED_FILE),
            ("GITOPS_SEED_MESSAGE", checker.GITOPS_SEED_MESSAGE),
            ("GITOPS_SEED_CONTENT", checker.GITOPS_SEED_CONTENT),
        ):
            self.assertIn(f'{name}="{value}"', script, name)
        self.assertIn('contents/${GITOPS_SEED_FILE}', script)

    def test_repo_absent_from_installation_fails(self):
        # The regression this check exists for: the installation is healthy and
        # repository_selection is 'selected', but this project's repo is not in it.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                _ok("gke-agentic/kube-agents-evals-infra\ngke-agentic/kube-agents-evals-2-infra"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertFalse(result.passed)
        self.assertTrue(any("not in GitHub App" in d for d in result.details), result.details)

    def test_uninstalled_app_still_fails(self):
        # An org with no installations answers 200 with an empty list, so this
        # really is "the App is not installed" and must keep failing.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(""),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertFalse(result.passed)
        self.assertTrue(any("installation not found" in d for d in result.details), result.details)

    def test_token_without_admin_org_is_unverified_not_an_uninstalled_app(self):
        # GET /orgs/{org}/installations needs admin:org and answers 404 -- not
        # 403 -- to a PAT carrying repo,workflow. Reading that as "not
        # installed" names a correctly configured org as the defect.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-6-infra", "defaultBranchRef": {"name": "main"}})),
                (1, "", "gh: Not Found (HTTP 404)"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-6", self._APP_ID)
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("installation not found" in d for d in result.details), result.details)
        self.assertTrue(any("admin:org" in w for w in result.warnings), result.warnings)
        self.assertTrue(all(isinstance(w, checker.Unread) for w in result.warnings if "admin:org" in w), "a scope gap is a read that did not happen")
        self.assertIn("NOT verified", result.message)

    def test_a_timed_out_installations_lookup_is_unverified_not_an_uninstalled_app(self):
        # The same manufactured claim as the test above, reached by a different
        # road: this call site classified with _denial_reason alone until the
        # #1008 review, so a `gh api` that never answered produced the flat
        # assertion "GitHub App <id> installation not found on org gke-agentic"
        # about an org nothing had been read from.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-6-infra", "defaultBranchRef": {"name": "main"}})),
                (124, "", "timed out after 120s: gh api /orgs/gke-agentic/installations"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-6", self._APP_ID)
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("installation not found" in d for d in result.details), result.details)
        self.assertIn("NOT verified", result.message)

    def test_confirmation_flag_clears_the_warning_but_says_it_was_attested(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                (1, "", "gh: HTTP 403"),
            ]
            result = checker.check_github_repo_and_app(
                "kube-agents-evals-3", self._APP_ID, repo_membership_confirmed=True
            )
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.warnings, [])
        self.assertIn("operator-confirmed", result.message)
        self.assertIn("not machine-checked", result.message)

    def test_confirmation_flag_does_not_excuse_a_real_failure(self):
        # The flag attests to membership only. A public repo still fails.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": False, "name": "kube-agents-evals-3-infra"})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                (1, "", "gh: HTTP 403"),
            ]
            result = checker.check_github_repo_and_app(
                "kube-agents-evals-3", self._APP_ID, repo_membership_confirmed=True
            )
        self.assertFalse(result.passed)

    def test_confirmation_flag_does_not_override_a_readable_absent_repo(self):
        # If the list IS readable and the repo is genuinely missing, the flag
        # must not turn that into a pass -- machine evidence beats attestation.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                _ok("gke-agentic/some-other-repo"),
            ]
            result = checker.check_github_repo_and_app(
                "kube-agents-evals-3", self._APP_ID, repo_membership_confirmed=True
            )
        self.assertFalse(result.passed)
        self.assertTrue(any("not in GitHub App" in d for d in result.details), result.details)

    def test_unreadable_membership_warns_and_does_not_fail(self):
        # An operator PAT cannot read this list -- only a token authorized to the
        # App can. Failing the project over a limit in our own credentials would
        # be a false negative, so it warns instead.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                (1, "", "gh: HTTP 403"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertTrue(result.passed, result.details)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("NOT verified", result.message)
        self.assertIn("settings/installations/99", result.warnings[0])

    def test_public_repo_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": False, "name": "kube-agents-evals-3-infra"})),
                _ok(json.dumps({"id": 99, "repository_selection": "selected"})),
                _ok("gke-agentic/kube-agents-evals-3-infra"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertFalse(result.passed)
        self.assertTrue(any("not private" in d for d in result.details), result.details)

    def test_repository_selection_all_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(json.dumps({"id": 99, "repository_selection": "all"})),
                _ok("gke-agentic/kube-agents-evals-3-infra"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertFalse(result.passed)
        self.assertTrue(any("repository_selection" in d for d in result.details), result.details)

    def test_no_installation_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(""),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertFalse(result.passed)
        self.assertTrue(any("installation not found" in d for d in result.details), result.details)

    def test_multiple_jq_objects_do_not_raise(self):
        # `gh api --jq` emits one JSON value per match, newline-separated, which
        # is not a parseable document.
        two = json.dumps({"id": 99, "repository_selection": "selected"}) + "\n" + json.dumps({"id": 100})
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"isPrivate": True, "name": "kube-agents-evals-3-infra", "defaultBranchRef": {"name": "main"}})),
                _ok(two),
                _ok("gke-agentic/kube-agents-evals-3-infra"),
            ]
            result = checker.check_github_repo_and_app("kube-agents-evals-3", self._APP_ID)
        self.assertTrue(result.passed, result.details)


class GitopsDefaultBranchTest(unittest.TestCase):
    """The GitOps repository defaults to main. Four pool repositories sat on a
    platform-agent/* default from late August to 2026-09-30 and one on master,
    and every rca write on them was a no-op that quoted a leftover proposal;
    nothing read the pointer until a triage did by hand. What moved them is
    not known (no repository events; the org audit log needs an owner), so
    the check is cause-agnostic; #1970 is the guard on the product side."""

    def _check(self, rc, out="", err="", project="kube-agents-evals-27"):
        with mock.patch.object(checker, "run_cmd", return_value=(rc, out, err)) as run:
            result = checker.check_gitops_default_branch(project)
        return result, run

    def test_main_passes_on_one_metadata_read(self):
        result, run = self._check(0, "main\n")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_PASS)
        self.assertEqual((result.findings, result.warnings), ([], []))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["gh", "api", "repos/gke-agentic/kube-agents-evals-27-infra", "--jq", ".default_branch"])

    def test_an_agent_branch_as_the_default_is_drift_with_the_patch_as_the_repair(self):
        result, _ = self._check(0, "platform-agent/fix-payments-api-crashloop\n")
        self.assertFalse(result.passed)
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_FAIL)
        [finding] = result.findings
        self.assertEqual(finding.id, "gitops/default-branch")
        self.assertIn("gke-agentic/kube-agents-evals-27-infra's default branch is platform-agent/fix-payments-api-crashloop, not main", finding.observed)
        self.assertIn("submit_suggestion.py prepare", finding.observed)
        self.assertIn("owner of gke-agentic", finding.observed)
        self.assertEqual(finding.repair, "gh api -X PATCH repos/gke-agentic/kube-agents-evals-27-infra -f default_branch=main")
        self.assertEqual(result.details, [finding.observed])

    def test_master_is_drift_too(self):
        result, _ = self._check(0, "master\n", project="kube-agents-evals-9")
        self.assertFalse(result.passed)
        self.assertEqual(result.findings[0].repair, "gh api -X PATCH repos/gke-agentic/kube-agents-evals-9-infra -f default_branch=main")

    def test_no_credential_is_not_checked_and_names_the_variable(self):
        err = "To get started with GitHub CLI, please run:  gh auth login\nAlternatively, populate the GH_TOKEN environment variable with a GitHub API authentication token.\n"
        result, _ = self._check(4, "", err)
        self.assertTrue(result.passed)
        self.assertIs(result.read, False)
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED)
        [warning] = result.warnings
        self.assertIsInstance(warning, checker.Unread)
        self.assertIn(checker.GITOPS_READ_TOKEN_ENV, warning)
        self.assertIn("gke-agentic/kube-agents-evals-27-infra", warning)
        self.assertEqual(result.findings, [])

    def test_a_repository_the_token_cannot_see_is_not_checked_not_absent(self):
        # 404 for a private repository the credential cannot open and 404 for
        # one that does not exist read the same; check_github_repo_and_app is
        # the check that decides absence, at onboarding, as an org member.
        result, _ = self._check(1, '{"message":"Not Found","status":"404"}', "gh: Not Found (HTTP 404)\n")
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED)
        self.assertIn("HTTP 404", result.warnings[0])
        self.assertEqual(result.findings, [])

    def test_no_gh_and_no_answer_are_not_checked(self):
        for rc, out, err in ((127, "", "gh: command not found"), (0, "", ""), (1, "", "")):
            result, _ = self._check(rc, out, err)
            self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED, (rc, out, err))
            self.assertEqual(result.findings, [])
        self.assertIn(checker.NO_OUTPUT_REASON, self._check(1, "", "")[0].warnings[0])

    def test_a_transient_github_error_is_not_checked_never_drift(self):
        # gh exits 1 on every non-2xx and puts the error body on stdout; a
        # rate limit, a 5xx and a revoked token all read as "could not read",
        # with gh's own line as the reason, and never as a moved default.
        for rc, out, err, mark in (
            (1, '{"message":"API rate limit exceeded for user ID 1."}', "gh: API rate limit exceeded for user ID 1 (HTTP 403)\n", "HTTP 403"),
            (1, "", "gh: Bad Gateway (HTTP 502)\n", "HTTP 502"),
            (1, '{"message":"Bad credentials"}', "gh: Bad credentials (HTTP 401)\n", "HTTP 401"),
        ):
            result, _ = self._check(rc, out, err)
            self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED, (rc, out, err))
            self.assertTrue(result.passed)
            self.assertIs(result.read, False)
            self.assertEqual(result.findings, [])
            self.assertIn(mark, result.warnings[0])

    def test_the_scan_selects_it_and_is_not_stopped_at_the_door_for_it(self):
        self.assertIn(checker.CHECK_GITOPS_DEFAULT_BRANCH, checker.POOL_STATE_CHECKS)
        self.assertNotIn(checker.CHECK_GITOPS_DEFAULT_BRANCH, checker.GITHUB_CHECKS)
        self.assertNotIn(checker.CHECK_GITOPS_DEFAULT_BRANCH, checker.GCP_CHECKS)
        self.assertEqual(checker.parse_checks("gitops_default_branch"), [checker.CHECK_GITOPS_DEFAULT_BRANCH])
        self.assertIn(checker.CHECK_GITOPS_DEFAULT_BRANCH, checker.CHECK_DISPLAY_NAMES)
        self.assertEqual(checker.CHECK_IDS.index(checker.CHECK_GITOPS_DEFAULT_BRANCH), checker.CHECK_IDS.index(checker.CHECK_GITHUB_REPO_AND_APP) + 1)
        with mock.patch.object(checker, "run_cmd", return_value=(0, "master\n", "")):
            [result] = checker.run_checks("kube-agents-evals-9", checks=[checker.CHECK_GITOPS_DEFAULT_BRANCH])
        self.assertEqual(result.check_id, checker.CHECK_GITOPS_DEFAULT_BRANCH)
        doc = checker.report_document("kube-agents-evals-9", [result])
        self.assertEqual(doc["checks"]["gitops_default_branch"]["status"], "fail")
        self.assertEqual(doc["checks"]["gitops_default_branch"]["findings"][0]["id"], "gitops/default-branch")


class TokenMinterTest(unittest.TestCase):
    """check_token_minter reads four things over gcloud, then probes GitHub.

    The live probe is stubbed here and exercised directly in GithubAppProbeTest;
    these cases are about how check_token_minter routes its three outcomes.
    """

    _GSA = "kubeagents-github-minter-gsa@kube-agents-evals-3.iam.gserviceaccount.com"

    def _versions(self, state="ENABLED", ids=(1,)):
        return json.dumps(
            [{"name": f"projects/p/.../cryptoKeyVersions/{i}", "state": state} for i in ids]
        )

    def _key(self, purpose=None, algorithm=None, import_only=True):
        return json.dumps(
            {
                "purpose": purpose or checker.KMS_KEY_PURPOSE,
                "versionTemplate": {"algorithm": algorithm or checker.KMS_KEY_ALGORITHM},
                "importOnly": import_only,
            }
        )

    def _key_policy(self, members=None):
        members = [f"serviceAccount:{self._GSA}", checker.PULL_SWEEP_MEMBER] if members is None else members
        return json.dumps({"bindings": [{"role": "roles/cloudkms.signerVerifier", "members": members}]})

    def _gsa_policy(self, member=None):
        member = member or f"serviceAccount:kube-agents-evals-3.svc.id.goog[{checker.MINTER_KSA}]"
        return json.dumps({"bindings": [{"role": "roles/iam.workloadIdentityUser", "members": [member]}]})

    def _run(self, versions=None, key=None, key_policy=None, gsa_policy=None, probe=("ok", "accepted as App 1")):
        with mock.patch.object(checker, "run_cmd") as run, \
             mock.patch.object(checker, "_probe_github_app_identity", return_value=probe) as probe_mock:
            run.side_effect = [
                versions if versions is not None else _ok(self._versions()),
                key if key is not None else _ok(self._key()),
                key_policy if key_policy is not None else _ok(self._key_policy()),
                gsa_policy if gsa_policy is not None else _ok(self._gsa_policy()),
            ]
            self.probe_mock = probe_mock
            return checker.check_token_minter("kube-agents-evals-3")

    def test_fully_provisioned_minter_passes(self):
        result = self._run()
        self.assertTrue(result.passed, result.details)

    def test_an_unverified_probe_is_an_unread_in_the_report(self):
        # The probe that did not run (no useToSign, no egress) is a read that
        # did not happen: the report lists it under `unread`, not as advice.
        result = self._run(probe=("unverified", "Could not sign a test JWT with the pinned key version (needs cloudkms.cryptoKeyVersions.useToSign)"))
        self.assertTrue(result.passed, result.details)
        unread = [w for w in result.warnings if isinstance(w, checker.Unread)]
        self.assertEqual(len(unread), 1, result.warnings)
        self.assertIn("Could not sign a test JWT", unread[0])
        result.check_id = checker.CHECK_TOKEN_MINTER
        record = checker.report_document("kube-agents-evals-3", [result])["checks"][checker.CHECK_TOKEN_MINTER]
        self.assertEqual(record["unread"], unread)

    def test_denied_kms_reads_are_unverified_not_an_unprovisioned_minter(self):
        denied = _fail("ERROR: (gcloud.kms.keys.versions.list) PERMISSION_DENIED: Permission "
                       "'cloudkms.cryptoKeyVersions.list' denied on resource")
        result = self._run(versions=denied, key=denied, key_policy=denied, gsa_policy=denied)
        self.assertTrue(result.passed, result.details)
        self.assertEqual([], result.details)
        self.assertEqual(4, len(result.warnings))
        self.assertNotIn("ENABLED", result.message)
        # Every partial summary in this file reads the same way: what was
        # verified, then what was not, comma-separated within each half. Three
        # checks used to phrase it three ways and the operator had to work out
        # which of "verified", "present" and "partly verified" meant the same
        # thing. Nothing was verified here, so the first half is absent.
        self.assertEqual(
            "the imported key versions, the key's purpose, algorithm and import-only setting, "
            "the minter GSA's and the sweeper's signing rights, the minter GSA's Workload Identity binding "
            "not checked",
            result.message,
        )

    def test_a_partial_summary_names_both_halves(self):
        self.assertEqual(
            "a, c verified; b not checked",
            checker._partial_summary([("a", True), ("b", False), ("c", True)]),
        )
        # Empty means "everything was checked": the caller says so in its own
        # words rather than printing a bare "verified" with nothing after it.
        self.assertEqual("", checker._partial_summary([("a", True), ("b", True)]))

    def test_absent_kms_key_still_fails(self):
        result = self._run(versions=_fail("ERROR: (gcloud.kms.keys.versions.list) NOT_FOUND: CryptoKey "
                                          "projects/p/locations/l/keyRings/r/cryptoKeys/k not found"))
        self.assertFalse(result.passed)
        self.assertTrue(any("not found or error" in d for d in result.details), result.details)

    def test_one_denied_read_does_not_hide_a_real_failure_in_another(self):
        # A partial denial must not turn a genuine finding into a pass.
        result = self._run(
            key_policy=_fail("PERMISSION_DENIED: cannot read key policy"),
            gsa_policy=_ok(self._gsa_policy(member="serviceAccount:wrong@example.iam.gserviceaccount.com")),
        )
        self.assertFalse(result.passed)
        self.assertTrue(any("Workload Identity" in d for d in result.details), result.details)

    def test_empty_import_only_key_fails(self):
        # Terraform creates the key import-only and empty; an empty version list
        # means the PEM was never imported with minty.
        result = self._run(versions=_ok("[]"))
        self.assertFalse(result.passed)
        self.assertTrue(any("no ENABLED version" in d for d in result.details), result.details)

    def test_destroyed_version_fails(self):
        result = self._run(versions=_ok(self._versions("DESTROYED")))
        self.assertFalse(result.passed)

    def test_unparseable_versions_fail_without_raising(self):
        result = self._run(versions=_ok("<html>error</html>"))
        self.assertFalse(result.passed)

    def test_wrong_key_purpose_fails(self):
        # A symmetric key holds an ENABLED version too, then fails at signing.
        result = self._run(key=_ok(self._key(purpose="ENCRYPT_DECRYPT")))
        self.assertFalse(result.passed)
        self.assertTrue(any("purpose is ENCRYPT_DECRYPT" in d for d in result.details), result.details)

    def test_wrong_algorithm_fails(self):
        result = self._run(key=_ok(self._key(algorithm="RSA_SIGN_PSS_2048_SHA256")))
        self.assertFalse(result.passed)
        self.assertTrue(any("algorithm is" in d for d in result.details), result.details)

    def test_key_not_import_only_fails(self):
        # Losing import_only means the PEM could be written from Terraform state.
        result = self._run(key=_ok(self._key(import_only=False)))
        self.assertFalse(result.passed)
        self.assertTrue(any("not import-only" in d for d in result.details), result.details)

    def test_missing_signer_verifier_fails(self):
        result = self._run(key_policy=_ok(self._key_policy(members=[])))
        self.assertFalse(result.passed)
        self.assertTrue(any("signerVerifier" in d for d in result.details), result.details)

    def test_missing_pull_sweep_signer_fails_and_names_the_one_off_grant(self):
        # A project registered before the sweep existed has the minter's grant
        # and not the sweeper's. Re-running the provisioning script is the
        # wrong repair on a registered project, so the detail carries the
        # single gcloud command that adds the binding.
        result = self._run(key_policy=_ok(self._key_policy(members=[f"serviceAccount:{self._GSA}"])))
        self.assertFalse(result.passed)
        sweep = [d for d in result.details if "pull-request sweep" in d]
        self.assertEqual(len(sweep), 1, result.details)
        self.assertIn("gcloud kms keys add-iam-policy-binding github-token-minter-key", sweep[0])
        self.assertIn(f"--member={checker.PULL_SWEEP_MEMBER}", sweep[0])
        # The headline names the one missing thing; "not provisioned / PEM
        # missing" would send the operator to the key and the PEM instead.
        self.assertEqual(result.message, "Minter provisioned; the pull-request sweeper lacks signer on the key (the detail has the one-off grant)")
        self.assertFalse(any(self._GSA in d and "lacks" in d for d in result.details), result.details)
        # With the minter's own grant missing too, the minter headline stands.
        both = self._run(key_policy=_ok(self._key_policy(members=[])))
        self.assertEqual(both.message, "Token minter not provisioned / PEM key missing or wrong")
        # A denied read leaves details empty and the item unchecked: the
        # headline must not call the minter provisioned over reads it skipped.
        denied = _fail("ERROR: (gcloud.kms.keys.versions.list) PERMISSION_DENIED: Permission denied on resource")
        unread = self._run(versions=denied, key=denied, key_policy=_ok(self._key_policy(members=[f"serviceAccount:{self._GSA}"])))
        self.assertFalse(unread.passed)
        self.assertNotIn("Minter provisioned", unread.message)
        self.assertTrue(unread.message.startswith("The pull-request sweeper lacks signer on the key"), unread.message)
        self.assertIn("the imported key versions, the key's purpose, algorithm and import-only setting not checked", unread.message)
        # And it does not call the sweeper's rights verified in the same breath.
        self.assertIn("the minter GSA's signing rights, the minter GSA's Workload Identity binding verified", unread.message)
        self.assertNotIn("sweeper's signing rights", unread.message)

    def test_missing_minter_gsa_fails(self):
        result = self._run(gsa_policy=_fail("NOT_FOUND"))
        self.assertFalse(result.passed)
        self.assertTrue(any("Minter GSA" in d for d in result.details), result.details)

    def test_missing_minter_workload_identity_binding_fails(self):
        # The minter KSA differs from the platform agent's; binding the wrong one
        # leaves a minter that can never authenticate.
        wrong = "serviceAccount:kube-agents-evals-3.svc.id.goog[kubeagents-system/kubeagents-platform-agent]"
        result = self._run(gsa_policy=_ok(self._gsa_policy(member=wrong)))
        self.assertFalse(result.passed)
        self.assertTrue(any("Workload Identity binding missing" in d for d in result.details), result.details)

    def test_wrong_app_key_fails_the_check(self):
        # The one thing no attribute check can see: correctly shaped material
        # that belongs to a different App.
        result = self._run(probe=("failed", "authenticated as GitHub App 999, not 4675512"))
        self.assertFalse(result.passed)
        self.assertTrue(any("not 4675512" in d for d in result.details), result.details)

    def test_unreachable_github_warns_and_does_not_fail(self):
        # gcloud reaches cloudkms.googleapis.com and the probe reaches
        # api.github.com. One being blocked says nothing about the project, so it
        # must not fail a configuration that is otherwise clean.
        result = self._run(probe=("unverified", "Could not reach https://api.github.com/app"))
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("Could not reach" in w for w in result.warnings), result.warnings)

    def test_no_enabled_version_skips_the_probe(self):
        self._run(versions=_ok("[]"))
        self.probe_mock.assert_not_called()

    def test_wrong_algorithm_skips_the_probe(self):
        # An RSA_SIGN_PSS key signs fine and yields a JWT GitHub cannot verify.
        # Probing it would spend a round trip to restate the failure just found.
        self._run(key=_ok(self._key(algorithm="RSA_SIGN_PSS_2048_SHA256")))
        self.probe_mock.assert_not_called()

    def test_probe_uses_the_version_the_chart_pins_not_the_highest(self):
        # The pool deploys through helm and the chart pins
        # githubMinter.kms.keyVersion, so probing the highest ENABLED version
        # would verify a key no lease ever loads.
        self._run(versions=_ok(self._versions(ids=(1, 2))))
        self.assertEqual(self.probe_mock.call_args.args[2], "1")

    def test_a_rows_key_version_is_probed_in_place_of_the_charts_pin(self):
        # A project moved to another minter App holds that App's key as a
        # later version; its row names it, and the chart's pin is not read.
        with mock.patch.object(checker, "run_cmd") as run, \
             mock.patch.object(checker, "_chart_pinned_key_version", return_value=("1", "")), \
             mock.patch.object(checker, "_probe_github_app_identity", return_value=("ok", "accepted")) as probe:
            run.side_effect = [_ok(self._versions(ids=(1, 2))), _ok(self._key()), _ok(self._key_policy()), _ok(self._gsa_policy())]
            result = checker.check_token_minter("kube-agents-evals-3", key_version="2")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(probe.call_args.args[2], "2")

    def test_a_moved_projects_first_app_version_is_not_one_to_disable(self):
        # A project on a later row keeps the first row's version: a checkout
        # older than its row still deploys the first App with it. Any other
        # extra ENABLED version is still one to disable.
        for ids, warned in (((1, 2), False), ((1, 2, 3), True)):
            with self.subTest(ids=ids), mock.patch.object(checker, "run_cmd") as run, \
                 mock.patch.object(checker, "_chart_pinned_key_version", return_value=("1", "")):
                run.side_effect = [_ok(self._versions(ids=ids)), _ok(self._key()), _ok(self._key_policy()), _ok(self._gsa_policy())]
                result = checker.check_token_minter("kube-agents-evals-3", probe_app=False, key_version="2")
                self.assertTrue(result.passed, result.details)
                self.assertEqual(warned, any("ENABLED versions" in w for w in result.warnings), result.warnings)
                if warned:
                    # The advice names the version to disable, never the kept one.
                    self.assertTrue(any(w.endswith("so disable 3") for w in result.warnings), result.warnings)

    def test_a_rows_missing_or_unusable_version_is_repaired_in_the_row_not_the_chart(self):
        # The deploy sets the row's version over the chart's, so the chart's
        # values file is not where an operator fixes it.
        for versions, finding in (
            (self._versions(ids=(1,)), "token-minter/pinned-version/missing"),
            (json.dumps([{"name": ".../cryptoKeyVersions/1", "state": "ENABLED"},
                         {"name": ".../cryptoKeyVersions/2", "state": "DESTROYED"}]), "token-minter/pinned-version/not-enabled"),
        ):
            with self.subTest(finding=finding), mock.patch.object(checker, "run_cmd") as run, \
                 mock.patch.object(checker, "_chart_pinned_key_version", return_value=("1", "")):
                run.side_effect = [_ok(versions), _ok(self._key()), _ok(self._key_policy()), _ok(self._gsa_policy())]
                result = checker.check_token_minter("kube-agents-evals-3", probe_app=False, key_version="2")
                repairs = {f.id: f.repair for f in result.findings}
                self.assertEqual(repairs[finding], checker.REPAIR_MINTER_ROW_ROTATION)
                self.assertNotIn("values.yaml", repairs[finding])

    def test_rotation_that_disables_the_pinned_version_fails(self):
        # import v2, disable v1 -- the rotation token-minter.md describes. The
        # old highest-ENABLED probe greened here while every lease deployed a
        # minter pinned to the disabled v1.
        versions = json.dumps([
            {"name": "projects/p/.../cryptoKeyVersions/1", "state": "DISABLED"},
            {"name": "projects/p/.../cryptoKeyVersions/2", "state": "ENABLED"},
        ])
        result = self._run(versions=_ok(versions))
        self.assertFalse(result.passed)
        self.assertTrue(
            any("cryptoKeyVersion 1" in d and "DISABLED" in d for d in result.details), result.details
        )
        self.probe_mock.assert_not_called()

    def test_pinned_version_that_does_not_exist_fails(self):
        result = self._run(versions=_ok(self._versions(ids=(2,))))
        self.assertFalse(result.passed)
        self.assertTrue(any("does not exist" in d for d in result.details), result.details)
        self.probe_mock.assert_not_called()

    def test_several_enabled_versions_warn_but_pass(self):
        result = self._run(versions=_ok(self._versions(ids=(1, 2))))
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("ENABLED versions" in w for w in result.warnings), result.warnings)
        self.assertEqual(self.probe_mock.call_args.args[2], "1")

    def test_unreadable_chart_pin_warns_and_falls_back(self):
        with mock.patch.object(
            checker, "_chart_pinned_key_version", return_value=(None, "missing values.yaml")
        ):
            result = self._run(versions=_ok(self._versions(ids=(1, 2))))
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("unconfirmed" in w for w in result.warnings), result.warnings)
        self.assertEqual(self.probe_mock.call_args.args[2], "2")

    def test_message_names_the_version_it_verified(self):
        self.assertIn("v1", self._run().message)


class MinterAppsTest(unittest.TestCase):
    """The App and key version the check probes are the ones a lease deploys:
    the project's row of hack/eval/minter-apps.txt, by the rule
    hack/ci-deploy.sh, hack/ci_sweep_agent_pulls.py and
    scripts/provision_ci_pool_project.sh apply."""

    APPS = (checker.MinterApp(111, 9001, "1"), checker.MinterApp(222, 9002, "2"))

    def test_the_first_row_is_the_default_app(self):
        self.assertEqual(checker.MINTER_APPS[0].app_id, checker.DEFAULT_GITHUB_APP_ID)

    def test_a_project_reads_the_row_of_its_ten_and_the_first_past_the_last(self):
        with mock.patch.object(checker, "MINTER_APPS", self.APPS):
            for project, app in (
                ("kube-agents-evals", 111),
                ("kube-agents-evals-10", 111),
                ("kube-agents-evals-11", 222),
                ("kube-agents-evals-20", 222),
                ("kube-agents-evals-21", 111),
            ):
                with self.subTest(project=project):
                    self.assertEqual(checker.minter_app_for(project).app_id, app)

    def _minter_call(self, project, **kwargs):
        with mock.patch.object(checker, "MINTER_APPS", self.APPS), \
             mock.patch.object(checker, "check_token_minter", return_value=checker.CheckResult("k", True)) as minter:
            checker.run_checks(project, checks=[checker.CHECK_TOKEN_MINTER], **kwargs)
        return minter.call_args

    def test_the_check_probes_the_rows_app_with_the_rows_key_version(self):
        call = self._minter_call("kube-agents-evals-12")
        self.assertEqual(call.args[1], 222)
        self.assertEqual(call.kwargs["key_version"], "2")

    def test_an_app_named_by_the_caller_keeps_the_charts_pin(self):
        call = self._minter_call("kube-agents-evals-12", app_id=333)
        self.assertEqual(call.args[1], 333)
        self.assertIsNone(call.kwargs["key_version"])

    def test_a_malformed_or_empty_table_names_its_line(self):
        for text, where in (("4675512 155534965\n", ":1:"), ("# only a comment\n", "names no token-minter App"), ("1 2 v1\n", ":1:")):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                table = Path(tmp) / "minter-apps.txt"
                table.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError) as raised:
                    checker._parse_minter_apps(table)
                self.assertIn(where, str(raised.exception))

    def test_the_three_rules_agree_on_every_project(self):
        """minter_app_for_project in hack/ci-deploy.sh, the one in
        scripts/provision_ci_pool_project.sh, and minter_app_for here."""
        function = re.compile(r"^minter_app_for_project\(\) \{.*?^\}", re.M | re.S)
        deploy_fn = function.search((checker._ROOT / "hack" / "ci-deploy.sh").read_text(encoding="utf-8"))
        provision_fn = function.search((checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text(encoding="utf-8"))
        self.assertIsNotNone(deploy_fn, "could not find minter_app_for_project in hack/ci-deploy.sh")
        self.assertIsNotNone(provision_fn, "could not find minter_app_for_project in scripts/provision_ci_pool_project.sh")
        size = f"MINTER_APP_SHARD_SIZE={checker.MINTER_APP_SHARD_SIZE}\n"
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / "eval" / "minter-apps.txt"
            table.parent.mkdir()
            table.write_text("# two Apps\n111 9001 1\n\n222 9002 2  # the second ten\n", encoding="utf-8")
            for project in ("kube-agents-evals", "kube-agents-evals-0", "kube-agents-evals-2", "kube-agents-evals-10",
                            "kube-agents-evals-11", "kube-agents-evals-20", "kube-agents-evals-21"):
                with self.subTest(project=project):
                    with mock.patch.object(checker, "MINTER_APPS", self.APPS):
                        expected = checker.minter_app_for(project)
                    past = project == "kube-agents-evals-21"
                    deploy = subprocess.run(
                        ["bash", "-c", "set -euo pipefail\n" + f'SCRIPT_DIR="{tmp}"\nEVAL_MINTER_APPS_FILE="eval/minter-apps.txt"\n' + size
                         + deploy_fn.group(0) + f'\nminter_app_for_project "{project}"'],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(0, deploy.returncode, deploy.stderr)
                    self.assertEqual(f"{expected.app_id} {expected.key_version}", deploy.stdout.strip())
                    provision = subprocess.run(
                        ["bash", "-c", "set -euo pipefail\n" + f'MINTER_APPS_FILE="{table}"\n' + size
                         + provision_fn.group(0) + f'\nminter_app_for_project "{project}"\necho "${{APP_ID}}"'],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(0, provision.returncode, provision.stderr)
                    self.assertEqual(str(expected.app_id), provision.stdout.strip())
                    for shell in (deploy, provision):
                        self.assertEqual(past, "is on minter App 3" in shell.stderr, shell.stderr)
                    said = io.StringIO()
                    with mock.patch.object(sys, "stderr", said):
                        swept = self._sweeper().minter_app_for(project, [("111", "9001", "1"), ("222", "9002", "2")])
                    self.assertEqual((str(expected.app_id), expected.key_version), swept)
                    self.assertEqual(past, "is on minter App 3" in said.getvalue(), said.getvalue())

    @staticmethod
    def _sweeper():
        spec = importlib.util.spec_from_file_location("ci_sweep_agent_pulls", checker._ROOT / "hack" / "ci_sweep_agent_pulls.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_one_row_serves_the_whole_pool_without_a_warning(self):
        """Until a second App is registered there is nothing to append a row
        for, so no reader warns about the projects past the first ten."""
        function = re.compile(r"^minter_app_for_project\(\) \{.*?^\}", re.M | re.S)
        size = f"MINTER_APP_SHARD_SIZE={checker.MINTER_APP_SHARD_SIZE}\n"
        project = "kube-agents-evals-21"
        said = io.StringIO()
        with mock.patch.object(checker, "MINTER_APPS", self.APPS[:1]), mock.patch.object(sys, "stderr", said):
            self.assertEqual(checker.minter_app_for(project), self.APPS[0])
            self.assertEqual(self._sweeper().minter_app_for(project, [("111", "9001", "1")]), ("111", "1"))
        self.assertEqual("", said.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / "eval" / "minter-apps.txt"
            table.parent.mkdir()
            table.write_text("111 9001 1\n", encoding="utf-8")
            for path, preamble, tail in (
                ("hack/ci-deploy.sh", f'SCRIPT_DIR="{tmp}"\nEVAL_MINTER_APPS_FILE="eval/minter-apps.txt"\n', ""),
                ("scripts/provision_ci_pool_project.sh", f'MINTER_APPS_FILE="{table}"\n', '\necho "${APP_ID} 1"'),
            ):
                with self.subTest(path=path):
                    body = function.search((checker._ROOT / path).read_text(encoding="utf-8")).group(0)
                    ran = subprocess.run(
                        ["bash", "-c", "set -euo pipefail\n" + preamble + size + body + f'\nminter_app_for_project "{project}"' + tail],
                        capture_output=True, text=True,
                    )
                    self.assertEqual((0, "111 1", ""), (ran.returncode, ran.stdout.strip(), ran.stderr))

    def test_the_installation_lookups_read_every_page(self):
        """The organisation's installation list is paged, and a minter App
        on a later page would read as not installed."""
        verifier = (checker._ROOT / "scripts" / "verify_ci_pool_project.py").read_text(encoding="utf-8")
        provision = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text(encoding="utf-8")
        self.assertIn('"gh", "api", "--paginate", "/orgs/gke-agentic/installations",', verifier)
        self.assertEqual(1, verifier.count('"/orgs/gke-agentic/installations"'))
        self.assertIn("gh api --paginate /orgs/gke-agentic/installations ", provision)
        self.assertNotIn("gh api /orgs/gke-agentic/installations", provision)

    def test_the_check_warns_past_the_last_row_as_the_deploy_does(self):
        said = io.StringIO()
        with mock.patch.object(checker, "MINTER_APPS", self.APPS), mock.patch.object(sys, "stderr", said):
            self.assertEqual(checker.minter_app_for("kube-agents-evals-21"), self.APPS[0])
        self.assertIn("kube-agents-evals-21 is on minter App 3", said.getvalue())

    def test_provisioning_names_an_app_to_the_check_only_when_the_operator_did(self):
        """Without --app-id the check resolves the project's row itself and
        probes the row's key version; handed --app-id it probes the chart's
        pin, so the script must not pass the flag on its own."""
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text(encoding="utf-8")
        calls = re.findall(r'^\s*python3 "\$\{REPO_ROOT\}/scripts/verify_ci_pool_project\.py" \\\n(.*)$', script, re.M)
        self.assertEqual(2, len(calls), calls)
        for call in calls:
            self.assertIn('${VERIFY_APP_ARGS[@]+"${VERIFY_APP_ARGS[@]}"}', call)
            self.assertNotIn("--app-id", call)
        self.assertEqual(1, script.count("--app-id=\"${APP_ID}\""))
        self.assertRegex(script, r'VERIFY_APP_ARGS=\(\)\nif \[ -n "\$\{APP_ID_FLAG\}" \]; then\n  VERIFY_APP_ARGS=\(--app-id="\$\{APP_ID\}"\)\nelse\n  minter_app_for_project "\$\{PROJECT_ID\}"\nfi')

    def test_the_shard_size_and_the_table_are_the_other_scripts(self):
        root = checker._ROOT
        sizes = {
            "hack/ci-deploy.sh": r"^readonly MINTER_APP_SHARD_SIZE=(\d+)$",
            "hack/ci_sweep_agent_pulls.py": r"^MINTER_APP_SHARD_SIZE = (\d+)$",
            "scripts/provision_ci_pool_project.sh": r"^MINTER_APP_SHARD_SIZE=(\d+)$",
        }
        for path, pattern in sizes.items():
            with self.subTest(path=path):
                found = re.search(pattern, (root / path).read_text(encoding="utf-8"), re.M)
                self.assertIsNotNone(found, f"could not find MINTER_APP_SHARD_SIZE in {path}")
                self.assertEqual(int(found.group(1)), checker.MINTER_APP_SHARD_SIZE)
        # A project's reader App and minter App have the same number.
        self.assertEqual(checker.MINTER_APP_SHARD_SIZE, checker.LEDGER_READER_SHARD_SIZE)
        self.assertIn('readonly EVAL_MINTER_APPS_FILE="eval/minter-apps.txt"', (root / "hack" / "ci-deploy.sh").read_text(encoding="utf-8"))
        self.assertEqual(checker._MINTER_APPS_FILE, root / "hack" / "eval" / "minter-apps.txt")


class ChartKeyVersionPinTest(unittest.TestCase):
    """The pin is only authoritative if it is read correctly and not overridden."""

    def _values(self, text):
        fake = mock.Mock()
        fake.exists.return_value = True
        fake.read_text.return_value = text
        return mock.patch.object(checker, "_CHART_VALUES", fake)

    def test_reads_the_pin_out_of_the_real_chart(self):
        version, detail = checker._chart_pinned_key_version()
        self.assertEqual(detail, "")
        self.assertTrue(version and version.isdigit(), f"unreadable pin {version!r}: {detail}")

    def test_ci_deploy_sets_the_version_from_the_minter_apps_row_and_nowhere_else(self):
        # A pool project signs with the version in its row of the minter
        # Apps' file, which the check is handed (MinterAppsTest). A second
        # override in hack/ci-deploy.sh would make this whole check verify
        # the wrong version again, so it fails here rather than in a
        # fifteen-minute helm timeout.
        deploy = checker._CI_DEPLOY.read_text(encoding="utf-8")
        self.assertEqual(deploy.count("kms.keyVersion"), 1)
        self.assertIn('--set-string "githubMinter.kms.keyVersion=${MINTER_KEY_VERSION}"', deploy)

    def test_a_pin_outside_the_githubminter_block_is_not_read(self):
        with self._values('other:\n  kms:\n    keyVersion: "9"\ngithubMinter:\n  kms:\n    keyVersion: "3"\n'):
            self.assertEqual(checker._chart_pinned_key_version()[0], "3")

    def test_unquoted_pin_is_read(self):
        with self._values("githubMinter:\n  kms:\n    keyVersion: 4\n"):
            self.assertEqual(checker._chart_pinned_key_version()[0], "4")

    def test_missing_values_file_is_reported_not_raised(self):
        fake = mock.Mock()
        fake.exists.return_value = False
        with mock.patch.object(checker, "_CHART_VALUES", fake):
            version, detail = checker._chart_pinned_key_version()
        self.assertIsNone(version)
        self.assertIn("missing", detail)

    def test_absent_pin_is_reported_not_guessed(self):
        with self._values("githubMinter:\n  kms:\n    key: github-token-minter-key\n"):
            version, detail = checker._chart_pinned_key_version()
        self.assertIsNone(version)
        self.assertIn("keyVersion", detail)


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GithubAppProbeTest(unittest.TestCase):
    """_probe_github_app_identity: only GitHub's own verdict may fail a project."""

    def setUp(self):
        self.signing_input = None

    def _sign(self, cmd, **kwargs):
        flags = dict(a.split("=", 1) for a in cmd if a.startswith("--") and "=" in a)
        with open(flags["--input-file"], "rb") as fh:
            self.signing_input = fh.read()
        with open(flags["--signature-file"], "wb") as fh:
            fh.write(b"\x01" * 256)
        return 0, "", ""

    def _probe(self, urlopen, sign=None, app_id=4675512):
        with mock.patch.object(checker, "run_cmd", side_effect=sign or self._sign), \
             mock.patch.object(checker.urllib.request, "urlopen", urlopen):
            return checker._probe_github_app_identity("p", "us-central1", "1", app_id)

    def _http_error(self, code, reason="err"):
        def raise_it(*a, **kw):
            raise urllib.error.HTTPError(checker.GITHUB_APP_URL, code, reason, {}, None)

        return raise_it

    def test_matching_app_id_passes(self):
        status, message = self._probe(lambda *a, **kw: _Response({"id": 4675512, "slug": "minter"}))
        self.assertEqual(status, "ok")
        self.assertIn("4675512", message)

    def test_key_from_another_app_fails(self):
        # A valid RSA key for the wrong App: signs, verifies, mints tokens for
        # somebody else's installation.
        status, message = self._probe(lambda *a, **kw: _Response({"id": 999}))
        self.assertEqual(status, "failed")
        self.assertIn("999", message)

    def test_rejected_signature_fails(self):
        status, message = self._probe(self._http_error(401, "Unauthorized"))
        self.assertEqual(status, "failed")
        self.assertIn("401", message)

    def test_server_error_is_unverified_not_failed(self):
        status, _ = self._probe(self._http_error(503, "Service Unavailable"))
        self.assertEqual(status, "unverified")

    def test_rate_limit_is_unverified_not_failed(self):
        status, _ = self._probe(self._http_error(403, "rate limit exceeded"))
        self.assertEqual(status, "unverified")

    def test_no_egress_is_unverified_not_failed(self):
        def blocked(*a, **kw):
            raise urllib.error.URLError("Name or service not known")

        status, message = self._probe(blocked)
        self.assertEqual(status, "unverified")
        self.assertIn("egress", message)

    def test_untrusted_ca_names_the_cert_bundle_not_a_firewall(self):
        # A python.org build with no CA bundle fails here while curl and gcloud
        # both succeed; "check your egress" would send the operator hunting for
        # a firewall that is not there.
        def untrusted(*a, **kw):
            raise urllib.error.URLError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

        status, message = self._probe(untrusted)
        self.assertEqual(status, "unverified")
        self.assertIn("SSL_CERT_FILE", message)
        self.assertNotIn("egress", message)

    def test_unsignable_key_is_unverified_and_names_the_permission(self):
        # A limit of this script's credentials, not a defect in the project. No
        # attestation flag is offered for this one the way it is for App
        # installation membership: there is nothing a human could look at.
        status, message = self._probe(
            lambda *a, **kw: _Response({"id": 4675512}), sign=lambda *a, **kw: (1, "", "PERMISSION_DENIED")
        )
        self.assertEqual(status, "unverified")
        self.assertIn("useToSign", message)

    def test_jwt_expiry_stays_inside_githubs_ten_minute_ceiling(self):
        # exp exactly 600s out lands on the boundary and 401s intermittently on
        # clock skew, which reads as a wrong key.
        before = int(time.time())
        self._probe(lambda *a, **kw: _Response({"id": 4675512}))
        claims = json.loads(base64.urlsafe_b64decode(self.signing_input.split(b".")[1] + b"=="))
        # GitHub measures exp against its own clock, so the margin that matters
        # is exp minus now -- not exp minus iat, which is 600 by GitHub's own
        # recommendation to backdate iat a minute for drift.
        self.assertLess(claims["exp"] - before, 600)
        self.assertLess(claims["iat"], before + 1)
        self.assertEqual(claims["iss"], "4675512")

    def test_signed_payload_is_a_bare_jwt_signing_input(self):
        # gcloud signs the file byte for byte; a trailing newline would change
        # the digest and produce a signature over something that is not the JWT.
        self._probe(lambda *a, **kw: _Response({"id": 4675512}))
        self.assertEqual(self.signing_input.count(b"."), 1)
        self.assertFalse(self.signing_input.endswith(b"\n"))
        header = json.loads(base64.urlsafe_b64decode(self.signing_input.split(b".")[0] + b"=="))
        self.assertEqual(header["alg"], "RS256")


_FAKE_PEM = "-----BEGIN RSA PRIVATE KEY-----\nnot-a-key\n-----END RSA PRIVATE KEY-----\n"


class LedgerAppKeyReadTest(unittest.TestCase):
    """Reading the App's private key out of the build cluster.

    A None pem must always carry a reason, because the reason is the whole of
    what the operator is told when the check reports unverified.
    """

    def _read(self, *results):
        with mock.patch.object(checker, "run_cmd", side_effect=list(results)):
            return checker._read_ledger_app_key()

    def test_reads_and_decodes_the_secret(self):
        encoded = base64.b64encode(_FAKE_PEM.encode()).decode()
        pem, reason = self._read((0, "", ""), (0, encoded, ""))
        self.assertEqual(_FAKE_PEM, pem)
        self.assertEqual("", reason)

    def test_the_cluster_is_named_by_its_gke_name_not_the_prow_alias(self):
        # `build-kube-agents` is the prowjob's cluster: field. There is no GKE
        # cluster by that name, and get-credentials on it fails.
        calls = []

        def run_cmd(cmd, **kw):
            calls.append(cmd)
            return (0, base64.b64encode(_FAKE_PEM.encode()).decode(), "") if len(calls) > 1 else (0, "", "")

        with mock.patch.object(checker, "run_cmd", side_effect=run_cmd):
            checker._read_ledger_app_key()
        context = " ".join(calls[1])
        self.assertIn(checker.PROW_BUILD_CLUSTER, context)
        self.assertNotIn("build-kube-agents", context)

    def test_absent_kubectl_is_a_reason_not_a_crash(self):
        pem, reason = self._read((127, "", "no kubectl"))
        self.assertIsNone(pem)
        self.assertIn("kubectl", reason)

    def test_a_refused_read_says_so_rather_than_calling_the_secret_absent(self):
        # Real kubectl RBAC text, verbatim: it carries no status code, so the
        # invented `403 Forbidden` this used to assert on was matching a pattern
        # production never sees.
        pem, reason = self._read((0, "", ""), (1, "", (
            f'Error from server (Forbidden): secrets "{checker.LEDGER_KEY_SECRET}" is forbidden: '
            'User "operator@example.com" cannot get resource "secrets" in API group "" '
            'in the namespace "test-pods"')))
        self.assertIsNone(pem)
        self.assertIn("refused", reason)

    def test_a_missing_entry_reads_as_empty_not_as_an_error(self):
        # kubectl exits 0 with empty output when the jsonpath misses, so an
        # absent key.pem would otherwise decode to an empty PEM and sign nothing.
        pem, reason = self._read((0, "", ""), (0, "", ""))
        self.assertIsNone(pem)
        self.assertIn(checker.LEDGER_KEY_SECRET_ENTRY, reason)

    def test_a_missing_context_names_the_get_credentials_command(self):
        pem, reason = self._read((0, "", ""), (1, "", 'error: context "gke_x" does not exist'))
        self.assertIsNone(pem)
        self.assertIn("get-credentials", reason)

    def test_undecodable_material_is_a_reason_not_a_traceback(self):
        pem, reason = self._read((0, "", ""), (0, "!!!not base64!!!", ""))
        self.assertIsNone(pem)
        self.assertIn(checker.LEDGER_KEY_SECRET_ENTRY, reason)


class LedgerTokenMintTest(unittest.TestCase):
    """Trading the App key for an installation token."""

    def _mint(self, sign_rc=0, urlopen=None):
        def run_cmd(cmd, **kw):
            if sign_rc == 0:
                with open(cmd[cmd.index("-out") + 1], "wb") as fh:
                    fh.write(b"signature-bytes")
            return sign_rc, "", "openssl said no"

        opener = urlopen or (lambda *a, **kw: _Response({"token": "ghs_minted", "expires_at": "z"}))
        with mock.patch.object(checker, "run_cmd", side_effect=run_cmd), \
             mock.patch.object(checker.urllib.request, "urlopen", opener):
            return checker._mint_ledger_token(_FAKE_PEM)

    def _http_error(self, code, reason="err"):
        def raise_it(*a, **kw):
            raise urllib.error.HTTPError("u", code, reason, {}, None)

        return raise_it

    def test_returns_the_token_on_success(self):
        token, status, message = self._mint()
        self.assertEqual("ghs_minted", token)
        self.assertEqual("ok", status)
        self.assertEqual("", message)

    def test_posts_to_the_installation_this_script_names(self):
        seen = {}

        def urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            return _Response({"token": "ghs_minted"})

        self._mint(urlopen=urlopen)
        self.assertIn(str(checker.LEDGER_INSTALLATION_ID), seen["url"])
        self.assertEqual("POST", seen["method"])

    def test_the_probe_mint_pins_its_reads_rather_than_taking_the_whole_grant(self):
        # A bodiless mint yields everything the installation holds, and since
        # the ledger reset's grant that is issues: write on every pool
        # repository. A read probe asks for its reads.
        seen = {}

        def urlopen(request, timeout=None):
            seen["body"] = json.loads(request.data.decode())
            seen["content_type"] = request.get_header("Content-type")
            return _Response({"token": "ghs_minted"})

        self._mint(urlopen=urlopen)
        self.assertEqual({"permissions": checker.LEDGER_READ_PERMISSIONS}, seen["body"])
        self.assertEqual("application/json", seen["content_type"])
        self.assertNotIn("write", json.dumps(seen["body"]))

    def test_the_jwt_is_issued_by_the_ledger_app(self):
        captured = {}

        def urlopen(request, timeout=None):
            jwt = request.get_header("Authorization").split()[1]
            captured["claims"] = json.loads(base64.urlsafe_b64decode(jwt.split(".")[1] + "=="))
            return _Response({"token": "ghs_minted"})

        self._mint(urlopen=urlopen)
        self.assertEqual(str(checker.LEDGER_APP_ID), captured["claims"]["iss"])
        # GitHub rejects an App JWT more than ten minutes out.
        self.assertLess(captured["claims"]["exp"] - int(time.time()), 600)

    def test_a_wrong_key_fails_rather_than_reporting_unverified(self):
        token, status, message = self._mint(urlopen=self._http_error(401, "Unauthorized"))
        self.assertIsNone(token)
        self.assertEqual("failed", status)
        self.assertIn("401", message)

    def test_a_missing_installation_fails(self):
        _, status, message = self._mint(urlopen=self._http_error(404, "Not Found"))
        self.assertEqual("failed", status)
        self.assertIn(str(checker.LEDGER_INSTALLATION_ID), message)

    def test_an_installation_scoped_to_all_repositories_fails(self):
        # The read App's containment boundary. `all` reads this project's issues
        # fine, so every check below would pass while the scope was gone.
        token, status, message = self._mint(
            urlopen=lambda *a, **kw: _Response(
                {"token": "ghs_minted", "repository_selection": "all"}))
        self.assertIsNone(token)
        self.assertEqual("failed", status)
        self.assertIn("repository_selection", message)

    def test_only_all_trips_the_scope_guard(self):
        for selection in ("selected", None):
            body = {"token": "ghs_minted"}
            if selection:
                body["repository_selection"] = selection
            with self.subTest(selection=selection):
                token, status, _ = self._mint(urlopen=lambda *a, **kw: _Response(dict(body)))
                self.assertEqual("ghs_minted", token)
                self.assertEqual("ok", status)

    def test_a_refused_permission_fails_because_the_eval_preflight_would(self):
        # The pinned body makes 422 possible: the installation no longer holds
        # one of the four reads. hack/ci-eval-pr.sh sends the same body at
        # preflight and exits on this answer, so it is a pool-wide failure,
        # not an "unknown" to re-run later.
        token, status, message = self._mint(urlopen=self._http_error(422, "Unprocessable Entity"))
        self.assertIsNone(token)
        self.assertEqual("failed", status)
        self.assertIn("422", message)
        for permission in checker.LEDGER_READ_PERMISSIONS:
            self.assertIn(permission, message)
        self.assertIn("preflight", message)

    def test_a_server_error_is_unverified_not_failed(self):
        _, status, _ = self._mint(urlopen=self._http_error(503, "Service Unavailable"))
        self.assertEqual("unverified", status)

    def test_absent_openssl_is_unverified_not_a_bad_key(self):
        _, status, message = self._mint(sign_rc=127)
        self.assertEqual("unverified", status)
        self.assertIn("openssl", message)

    def test_a_key_openssl_rejects_fails(self):
        _, status, _ = self._mint(sign_rc=1)
        self.assertEqual("failed", status)

    def test_the_pem_never_reaches_a_message(self):
        _, _, message = self._mint(sign_rc=1)
        self.assertNotIn("not-a-key", message)


class LedgerReadCredentialTest(unittest.TestCase):
    """The grading credential, which is not the minter App and not the operator's own login."""

    def test_reads_through_the_projects_own_shard(self):
        """#6240: the key, the mint and the 404's advice are the shard's the
        project's number maps to, not shard 0's. A repository ticked into
        another shard's App is exactly the 404 the lease would hit."""
        readers = tuple(checker.LedgerReader(1000 + k, 5000 + k, f"secret-{k}") for k in range(3))
        read = mock.Mock(return_value=("PEM", ""))
        minted = mock.Mock(return_value=("ghs_fake", "ok", ""))

        def not_found(*a, **kw):
            raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)

        with mock.patch.object(checker, "LEDGER_READERS", readers), \
             mock.patch.object(checker, "_read_ledger_app_key", read), \
             mock.patch.object(checker, "_mint_ledger_token", minted), \
             mock.patch.object(checker.urllib.request, "urlopen", not_found):
            result = checker.check_ledger_read_credential("kube-agents-evals-25")
        self.assertEqual("secret-2", read.call_args.kwargs["key_holder"])
        self.assertEqual(readers[2], minted.call_args.kwargs["reader"])
        self.assertFalse(result.passed)
        detail = " ".join(result.details)
        self.assertIn("App 1002 (reader App 3 of 3, by the project's number) cannot see gke-agentic/kube-agents-evals-25-infra", detail)
        self.assertIn("installation 5002", detail)
        self.assertIn("keep it on reader App 1's installation as well", detail)

    def test_a_project_past_the_tables_last_row_keeps_its_warning_when_the_check_is_not_checked(self):
        """An operator without the build cluster's kubectl still has to be
        told the App to register: the rollout warning rides on the
        "Not checked" result beside the unread reason."""
        readers = tuple(checker.LedgerReader(1000 + k, 5000 + k, f"secret-{k}") for k in range(3))
        with mock.patch.object(checker, "LEDGER_READERS", readers), \
             mock.patch.object(checker, "_read_ledger_app_key", return_value=(None, "kubectl is not on PATH")):
            result = checker.check_ledger_read_credential("kube-agents-evals-31")
        self.assertTrue(result.passed)
        self.assertEqual("Not checked", result.message)
        warning = " ".join(str(w) for w in result.warnings)
        self.assertIn("kube-agents-evals-31 is on reader App 4", warning)
        self.assertIn("Register App 4", warning)
        self.assertIn("kubectl is not on PATH", warning)

    def test_a_project_past_the_tables_last_row_is_checked_through_the_first_app_with_a_warning(self):
        """The rollout state: hack/ci-eval-pr.sh reads such a project through
        the first App, so that is what is attested, and the warning names the
        App still to register."""
        readers = tuple(checker.LedgerReader(1000 + k, 5000 + k, f"secret-{k}") for k in range(3))
        read = mock.Mock(return_value=("PEM", ""))
        minted = mock.Mock(return_value=("ghs_fake", "ok", ""))
        with mock.patch.object(checker, "LEDGER_READERS", readers), \
             mock.patch.object(checker, "_read_ledger_app_key", read), \
             mock.patch.object(checker, "_mint_ledger_token", minted), \
             mock.patch.object(checker.urllib.request, "urlopen", lambda *a, **kw: _Response([])):
            result = checker.check_ledger_read_credential("kube-agents-evals-31")
        self.assertTrue(result.passed, result.details)
        self.assertEqual("secret-0", read.call_args.kwargs["key_holder"])
        self.assertEqual(readers[0], minted.call_args.kwargs["reader"])
        self.assertIn("App 1000 (reader App 1 of 3, by the project's number) can read", result.message)
        warning = " ".join(str(w) for w in result.warnings)
        self.assertIn("kube-agents-evals-31 is on reader App 4", warning)
        self.assertIn("has 3 row(s)", warning)
        self.assertIn("Register App 4", warning)

    def _check(self, urlopen, pem=_FAKE_PEM, key_reason="kubectl is not on PATH",
               mint=("ghs_fake", "ok", ""), project="kube-agents-evals-7"):
        with mock.patch.object(checker, "_read_ledger_app_key",
                               return_value=(pem, "" if pem else key_reason)), \
             mock.patch.object(checker, "_mint_ledger_token", return_value=mint), \
             mock.patch.object(checker.urllib.request, "urlopen", urlopen):
            return checker.check_ledger_read_credential(project)

    def _http_error(self, code, reason="err", headers=None):
        def raise_it(*a, **kw):
            raise urllib.error.HTTPError("u", code, reason, headers or {}, None)

        return raise_it

    def test_readable_issues_pass(self):
        seen = {}

        def urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            return _Response([])

        result = self._check(urlopen)
        self.assertTrue(result.passed)
        self.assertEqual([], result.warnings)
        self.assertIn("gke-agentic/kube-agents-evals-7-infra", seen["url"])
        self.assertEqual("Bearer ghs_fake", seen["auth"])

    def test_empty_issue_list_is_still_a_pass(self):
        # The question is whether the read is permitted. A pool repository has no
        # ledger issue until its first lease publishes one, so requiring content
        # would fail every project this check is run on.
        self.assertTrue(self._check(lambda *a, **kw: _Response([])).passed)

    def test_repo_outside_the_installation_fails(self):
        # kube-agents-evals-6's first lease, exactly: everything provisioned, the
        # ledger filed, and 404 on the read back.
        result = self._check(self._http_error(404, "Not Found"))
        self.assertFalse(result.passed)
        self.assertIn("404", " ".join(result.details))

    def test_repo_reachable_but_refused_fails_and_does_not_blame_a_permission(self):
        # The mint pinned `issues: read`, so a 403 on the read is not the grant.
        result = self._check(self._http_error(403, "Forbidden"))
        self.assertFalse(result.passed)
        details = " ".join(result.details)
        self.assertIn("issues: read", details)
        self.assertIn("not a missing permission", details)

    def test_rate_limited_403_is_unverified_not_failed(self):
        result = self._check(self._http_error(403, "rate limit exceeded", {"x-ratelimit-remaining": "0"}))
        self.assertTrue(result.passed)
        self.assertTrue(result.warnings)

    def test_server_error_is_unverified_not_failed(self):
        result = self._check(self._http_error(503, "Service Unavailable"))
        self.assertTrue(result.passed)
        self.assertTrue(result.warnings)

    def test_untrusted_ca_names_the_cert_bundle_not_a_firewall(self):
        def untrusted(*a, **kw):
            raise urllib.error.URLError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

        result = self._check(untrusted)
        self.assertTrue(result.passed)
        self.assertIn("SSL_CERT_FILE", " ".join(result.warnings))

    def test_an_unreadable_key_is_unverified_and_reads_nothing(self):
        # The operator is an org member, so falling back to their own login would
        # answer 200 for a repository the CI credential cannot see.
        def fail_if_called(*a, **kw):
            raise AssertionError("no request may be made without the CI credential")

        result = self._check(fail_if_called, pem=None)
        self.assertTrue(result.passed)
        self.assertIn("kubectl is not on PATH", " ".join(result.warnings))
        self.assertIn(checker.LEDGER_KEY_SECRET, " ".join(result.warnings))

    def test_a_failed_mint_fails_the_check(self):
        def fail_if_called(*a, **kw):
            raise AssertionError("nothing may be read without a token")

        result = self._check(fail_if_called, mint=(None, "failed", "the stored key is wrong"))
        self.assertFalse(result.passed)
        self.assertIn("the stored key is wrong", " ".join(result.details))

    def test_an_unverified_mint_is_amber_not_a_pass_claim(self):
        def fail_if_called(*a, **kw):
            raise AssertionError("nothing may be read without a token")

        result = self._check(fail_if_called, mint=(None, "unverified", "GitHub answered HTTP 502"))
        self.assertTrue(result.passed)
        self.assertIn("502", " ".join(result.warnings))

    def test_no_environment_variable_can_stand_in_for_the_cluster_key(self):
        # bench's verifier falls back to GITHUB_TOKEN; this check must not. On a
        # laptop that variable is the operator's PAT, and a pass read with it says
        # nothing about what CI can read.
        def fail_if_called(*a, **kw):
            raise AssertionError("GITHUB_TOKEN must not be used here")

        env = {"GITHUB_TOKEN": "ghp_operator", "BENCH_GITHUB_TOKEN": "ghp_operator"}
        with mock.patch.dict(checker.os.environ, env, clear=True):
            result = self._check(fail_if_called, pem=None)
        self.assertTrue(result.warnings)

    def test_the_token_never_reaches_a_message(self):
        result = self._check(self._http_error(403, "Forbidden"), mint=("ghs_secret_value", "ok", ""))
        printed = " ".join([result.message] + result.details + result.warnings)
        self.assertNotIn("ghs_secret_value", printed)


class LedgerCredentialMatchesCiEvalPrTest(unittest.TestCase):
    """This check must attest the credential hack/ci-eval-pr.sh actually mints.

    The App, its installation, and the variable the token lands in are written
    in four files that do not read each other -- here, hack/ci-eval-pr.sh,
    hack/ledger_token_mint.py (whose defaults are what step 0 mints with, since
    hack/ci-revalidate.sh exports neither id), and
    bench/kube_agents_bench/verifiers.py. Change one and this check goes on
    reporting a project healthy against a credential CI no longer uses. Parsed
    rather than imported: the verifier is deliberately dependency-free, bench is
    an installable package, one file is shell, and the mint runs at import.
    """

    def setUp(self):
        self.script = (checker._ROOT / "hack" / "ci-eval-pr.sh").read_text()
        self.mint = (checker._ROOT / "hack" / "ledger_token_mint.py").read_text()

    def _module_default(self, name):
        m = re.search(rf'^{name} = "([^"]+)"$', self.mint, re.M)
        self.assertIsNotNone(m, f"could not find {name} in hack/ledger_token_mint.py")
        return m.group(1)

    def _table(self):
        """hack/eval/ledger-reader-apps.txt parsed here, apart from the verifier's own parse."""
        rows = []
        for line in (checker._ROOT / "hack" / "eval" / "ledger-reader-apps.txt").read_text(encoding="utf-8").splitlines():
            fields = line.split("#", 1)[0].split()
            if fields:
                rows.append(tuple(fields))
        return rows

    def test_the_apps_are_the_scripts_table(self):
        """Both read hack/eval/ledger-reader-apps.txt (#6240): the script names
        the file in EVAL_LEDGER_READER_APPS_FILE and the verifier parses the
        same rows, shard 0 first. Shard 0 is the App of before the split,
        pinned as a literal so the table cannot drift under both at once."""
        m = re.search(r'^readonly EVAL_LEDGER_READER_APPS_FILE="([^"]+)"$', self.script, re.M)
        self.assertIsNotNone(m, "could not find EVAL_LEDGER_READER_APPS_FILE in hack/ci-eval-pr.sh")
        self.assertEqual(
            (checker._ROOT / "hack" / m.group(1)).resolve(), checker._LEDGER_READER_APPS_FILE.resolve()
        )
        self.assertEqual(
            [(str(r.app_id), str(r.installation_id), r.key_holder) for r in checker.LEDGER_READERS],
            self._table(),
        )
        self.assertEqual(("4739812", "157029058", "kube-agents-evals-ledger-app-key"), self._table()[0])
        self.assertEqual(checker.LEDGER_READERS[0].app_id, checker.LEDGER_APP_ID)
        self.assertEqual(checker.LEDGER_READERS[0].installation_id, checker.LEDGER_INSTALLATION_ID)
        self.assertEqual(checker.LEDGER_READERS[0].key_holder, checker.LEDGER_KEY_SECRET)
        for row in self._table():
            self.assertEqual(3, len(row), row)
            self.assertTrue(row[0].isdigit() and row[1].isdigit(), row)

    def test_a_malformed_row_names_its_line(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as table:
            table.write("# ok\n4739812 157029058 kube-agents-evals-ledger-app-key\n1 2\n")
        self.addCleanup(os.unlink, table.name)
        with self.assertRaises(ValueError) as caught:
            checker._parse_ledger_readers(Path(table.name))
        self.assertIn(":3: expected `<App id> <installation id> <Secret holding its key>`", str(caught.exception))

    def test_every_pool_project_in_the_mapping_has_a_row(self):
        """The ten-per-App discipline, enforced where it is cheap: a project
        mapped in hack/ci-deploy.sh whose shard has no row would be read
        through the first App with a warning on every lease. Register the
        App and append its row in the pull request that maps the project."""
        mapping = re.findall(r'^\s*(kube-agents-evals(?:-\d+)?)\) echo "gke-agentic/', (checker._ROOT / "hack" / "ci-deploy.sh").read_text(encoding="utf-8"), re.M)
        self.assertGreaterEqual(len(mapping), 50, "the GitHub mapping in hack/ci-deploy.sh was not found")
        missing = sorted({project for project in mapping if checker.ledger_reader_for(project)[1] is None}, key=checker.pool_project_number)
        self.assertEqual([], missing, f"these projects' shards have no row in hack/eval/ledger-reader-apps.txt: {missing}")

    def test_the_shard_size_is_the_scripts(self):
        """Ten projects per App, written in three files: the size here, in
        hack/ci-eval-pr.sh and in scripts/provision_ci_pool_project.sh, held
        equal and pinned as the literal the pool was split by."""
        script = re.search(r"^readonly LEDGER_READER_SHARD_SIZE=(\d+)$", self.script, re.M)
        self.assertIsNotNone(script, "could not find LEDGER_READER_SHARD_SIZE in hack/ci-eval-pr.sh")
        provisioner = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text(encoding="utf-8")
        provision = re.search(r"^LEDGER_READER_SHARD_SIZE=(\d+)$", provisioner, re.M)
        self.assertIsNotNone(provision, "could not find LEDGER_READER_SHARD_SIZE in scripts/provision_ci_pool_project.sh")
        self.assertEqual(10, checker.LEDGER_READER_SHARD_SIZE)
        self.assertEqual(checker.LEDGER_READER_SHARD_SIZE, int(script.group(1)))
        self.assertEqual(checker.LEDGER_READER_SHARD_SIZE, int(provision.group(1)))

    def test_the_shard_rule_is_the_scripts(self):
        """ledger_reader_shard in hack/ci-eval-pr.sh, ledger_reader_for_project
        in scripts/provision_ci_pool_project.sh and ledger_reader_for here send
        a project to the same shard, or the verifier passes a repository the
        lease will 404 on. Ten per App in number order: the bare project is
        1, the boundaries at 10/11 and 20/21 are the cases, and a project
        past the table's last row has no App."""
        shard_fn = re.search(r"^ledger_reader_shard\(\) \{.*?^\}", self.script, re.S | re.M)
        self.assertIsNotNone(shard_fn, "could not find ledger_reader_shard in hack/ci-eval-pr.sh")
        # The provisioner's own copy (it names the App a new project's
        # repository goes to) is held to the same answers over a three-row
        # table of its own.
        provisioner = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text(encoding="utf-8")
        provision_fn = re.search(r"^ledger_reader_for_project\(\) \{.*?^\}", provisioner, re.S | re.M)
        self.assertIsNotNone(provision_fn, "could not find ledger_reader_for_project in scripts/provision_ci_pool_project.sh")
        table = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        self.addCleanup(os.unlink, table.name)
        table.write("# three shards\n1000 5000 secret-0\n\n1001 5001 secret-1  # one\n1002 5002 secret-2\n")
        table.close()
        readers = tuple(checker.LedgerReader(1000 + k, 5000 + k, f"secret-{k}") for k in range(3))
        size = f"LEDGER_READER_SHARD_SIZE={checker.LEDGER_READER_SHARD_SIZE}\n"
        for project, expected in (
            ("kube-agents-evals", 0),
            ("kube-agents-evals-0", 0),
            ("kube-agents-evals-2", 0),
            ("kube-agents-evals-10", 0),
            ("kube-agents-evals-11", 1),
            ("kube-agents-evals-20", 1),
            ("kube-agents-evals-21", 2),
            ("kube-agents-evals-30", 2),
            ("kube-agents-evals-31", 3),
        ):
            with self.subTest(project=project):
                with mock.patch.object(checker, "LEDGER_READERS", readers):
                    shard, reader = checker.ledger_reader_for(project)
                self.assertEqual(expected, shard)
                self.assertEqual(readers[expected] if expected < 3 else None, reader)
                shell = subprocess.run(
                    ["bash", "-c", size + shard_fn.group(0) + f'\nledger_reader_shard "{project}"'],
                    capture_output=True, text=True,
                )
                self.assertEqual(0, shell.returncode, shell.stderr)
                self.assertEqual(expected, int(shell.stdout.strip()))
                provision = subprocess.run(
                    ["bash", "-c", "set -euo pipefail\n" + f'LEDGER_READER_APPS_FILE="{table.name}"\n' + size + provision_fn.group(0)
                     + f'\nledger_reader_for_project "{project}"\necho "${{LEDGER_SHARD}} ${{LEDGER_SHARD_COUNT}} ${{LEDGER_APP_ID}} ${{LEDGER_INSTALLATION_ID}}"'],
                    capture_output=True, text=True,
                )
                self.assertEqual(0, provision.returncode, provision.stderr)
                if expected < 3:
                    self.assertEqual(f"{expected} 3 {1000 + expected} {5000 + expected}", provision.stdout.strip())
                    self.assertNotIn("WARNING", provision.stderr)
                else:
                    # Past the table: the provisioner names the first App and warns.
                    self.assertEqual("0 3 1000 5000", provision.stdout.strip())
                    self.assertIn(f"WARNING: {project} is on reader App 4", provision.stderr)
                    self.assertIn("has 3 row(s)", provision.stderr)

    def test_the_app_and_installation_match_the_mint_modules_defaults(self):
        self.assertEqual(str(checker.LEDGER_APP_ID), self._module_default("DEFAULT_LEDGER_APP_ID"))
        self.assertEqual(
            str(checker.LEDGER_INSTALLATION_ID), self._module_default("DEFAULT_LEDGER_INSTALLATION_ID")
        )

    def test_the_probe_asks_for_the_reads_the_grading_mint_asks_for(self):
        m = re.search(r"^LEDGER_GRADING_MINT_BODY='(.+)'$", self.script, re.M)
        self.assertIsNotNone(m, "could not find LEDGER_GRADING_MINT_BODY in hack/ci-eval-pr.sh")
        self.assertEqual({"permissions": checker.LEDGER_READ_PERMISSIONS}, json.loads(m.group(1)))

    def test_the_script_mints_into_the_variable_bench_reads_first(self):
        text = (checker._ROOT / "bench" / "kube_agents_bench" / "verifiers.py").read_text()
        block = re.search(r"^LEDGER_TOKEN_ENV_VARS\s*=\s*\((.*?)\)", text, re.S | re.M)
        self.assertIsNotNone(block, "could not find LEDGER_TOKEN_ENV_VARS in bench's verifiers.py")
        preferred = re.findall(r'"([^"]+)"', block.group(1))[0]
        self.assertIn(f"export {preferred}=", self.script)

    def _unit(self):
        unit = re.search(r"^run_one_unit\(\) \{.*?^\}", self.script, re.S | re.M)
        self.assertIsNotNone(unit, "could not find run_one_unit in hack/ci-eval-pr.sh")
        return unit.group(0)

    def test_a_failed_mint_does_not_fall_back_to_the_mounted_pat(self):
        # A fallback would let a smoke test pass while proving nothing about the
        # credential it was added to exercise.
        mint = re.search(r"^mint_ledger_token\(\) \{.*?^\}", self.script, re.S | re.M)
        self.assertIsNotNone(mint, "could not find mint_ledger_token in hack/ci-eval-pr.sh")
        body = mint.group(0)
        failure = re.search(r'^(    |      )if \[ "\$\{rc\}" -ne .*?^\1fi', body, re.S | re.M)
        self.assertIsNotNone(failure, "could not find the branch that gives up on the mint")
        self.assertNotIn("BENCH_GITHUB_TOKEN", failure.group(0))
        # Non-zero rather than `exit`: the unit call site holds two locks by the
        # time it mints, and exiting there would strand them for lock_acquire's
        # full timeout. Each caller unwinds its own scope instead. Which
        # non-zero says whether the last attempt was transient.
        self.assertIn("return 1", failure.group(0))
        self.assertIn('return "${LEDGER_MINT_RETRYABLE}"', failure.group(0))
        self.assertIsNone(re.search(r"\bexit\b", body))
        # And the token is assigned once, below the retry loop rather than on
        # any path through it. tests/test_ci_eval_ledger_mint.py executes what
        # that loop does; this only pins where the assignment sits.
        self.assertEqual(1, body.count("export BENCH_GITHUB_TOKEN="))
        self.assertLess(body.index("\n  done"), body.index("export BENCH_GITHUB_TOKEN="))

    def test_the_preflight_mint_is_the_one_that_stops_the_run(self):
        # The other half of the rule above: a key that cannot mint at all is a
        # run-wide fault, and nothing is held here to strand.
        self.assertIn('mint_ledger_token "preflight" || exit 1', self.script)

    def test_the_unit_mints_after_it_has_taken_every_lock(self):
        # A unit can sit in lock_acquire for longer than the hour a token lasts:
        # repetitions of one task serialize on the task lock and EVAL_REPETITIONS
        # defaults to 3, so minting above the waiting hands devops-bench a token
        # that expired while the unit was queued.
        body = self._unit()
        self.assertLess(
            body.rindex("lock_acquire"),
            body.index("mint_ledger_token"),
            "run_one_unit must mint below its last lock_acquire, not above it",
        )

    def test_a_unit_that_cannot_mint_releases_what_it_holds(self):
        # Returning without releasing would park every sibling for lock_acquire's
        # timeout and grade their repetitions MISSING.
        # The branch hands skip_unit everything taken before the mint, and
        # skip_unit releases it; tests/test_ci_eval_ledger_mint.py runs the
        # pair.
        branch = re.search(
            r'^  if \[ "\$\{mint_rc\}" -ne 0 \]; then.*?^  fi', self._unit(), re.S | re.M
        )
        self.assertIsNotNone(branch, "could not find the unit's mint-failure branch")
        self.assertIn('skip_unit "${task}" "${name}" "${rep}" "${streams}" "${has_stack}"', branch.group(0))
        self.assertIn("return 0", branch.group(0))
        skip = re.search(r"^skip_unit\(\) \{.*?^\}", self.script, re.S | re.M)
        self.assertIsNotNone(skip, "could not find skip_unit in hack/ci-eval-pr.sh")
        # The task lock, the infra lock and every stream lock the case holds.
        self.assertEqual(2, skip.group(0).count("lock_release"))
        self.assertIn('release_streams "${streams}"', skip.group(0))

    def test_every_bench_invocation_is_preceded_by_a_mint(self):
        # #1057 rewrote the serial repetition loop into a fan-out of background
        # subshells, and a call site left behind in the old loop would define a
        # mint nothing reaches: units would run on whatever token they inherited
        # and the check here would attest a credential CI does not use.
        body = self._unit()
        self.assertIn("mint_ledger_token", body)
        self.assertLess(
            body.index("mint_ledger_token"),
            body.index("uv run devops-bench"),
            "the unit must mint before it invokes devops-bench",
        )
        # And nowhere else runs one: a second invocation site would need its own
        # mint, and the fan-out is the only place the token is read. Counted over
        # command lines rather than the whole file, so a comment quoting the
        # command does not read as a second call site.
        sites = [
            line for line in self.script.splitlines()
            if "uv run devops-bench" in line and not line.lstrip().startswith("#")
        ]
        self.assertEqual(1, len(sites), sites)



def _calendar_role(project_id="kube-agents-evals-3", permissions=None, deleted=False, stage="GA"):
    """`gcloud iam roles describe` of the calendar-mode advice role: the one
    permission, live, unless a test says otherwise."""
    doc = {
        "name": f"projects/{project_id}/roles/{checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_ID}",
        "title": "Calendar Mode Advice (read-only)",
        "stage": stage,
        "includedPermissions": sorted(
            {checker.PLATFORM_GSA_CALENDAR_MODE_PERMISSION} if permissions is None else permissions
        ),
    }
    if deleted:
        doc["deleted"] = True
    return json.dumps(doc)


class IamGrantsTest(unittest.TestCase):
    def _wi_policy(self, project_id):
        member = f"serviceAccount:{project_id}.svc.id.goog[kubeagents-system/kubeagents-platform-agent]"
        return json.dumps({"bindings": [{"role": "roles/iam.workloadIdentityUser", "members": [member]}]})

    def _litellm_wi_policy(self, project_id):
        member = f"serviceAccount:{project_id}.svc.id.goog[kubeagents-system/kubeagents-litellm]"
        return json.dumps({"bindings": [{"role": "roles/iam.workloadIdentityUser", "members": [member]}]})

    def _reader_policy(self, members):
        return json.dumps({"bindings": [{"role": "roles/artifactregistry.reader", "members": members}]})

    def _fleet_reader_policy(self, members=None):
        """seeded-fleet-reader's own policy, with every listed borrower on it."""
        if members is None:
            members = [member for _, member, _ in checker.FLEET_READER_TOKEN_CREATORS]
        return json.dumps(
            {"bindings": [{"role": "roles/iam.serviceAccountTokenCreator", "members": members}]}
        )

    def _project_policy(
        self,
        project_id="kube-agents-evals-3",
        prow_roles=None,
        nightly_roles=None,
        platform_roles=None,
        litellm_roles=None,
        bot_roles=None,
        reconciler_roles=None,
        compute_sweep_role=True,
        network_role_holders=None,
        conditional_roles=(),
        extra_bindings=(),
    ):
        """The project's own policy: all six identities holding exactly what they should."""
        reconciler = checker.FLEET_RECONCILER_ROLES if reconciler_roles is None else reconciler_roles
        prow = checker.PROW_RUNNER_ROLES if prow_roles is None else prow_roles
        nightly = checker.PROW_RUNNER_ROLES if nightly_roles is None else nightly_roles
        if platform_roles is None:
            platform = checker.PLATFORM_GSA_ROLES | {
                checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_TEMPLATE.format(project_id=project_id)
            }
        else:
            platform = platform_roles
        litellm = checker.LITELLM_GSA_ROLES if litellm_roles is None else litellm_roles
        bot = checker.POOL_STATE_READER_ROLES if bot_roles is None else bot_roles
        platform_member = checker.PLATFORM_GSA_MEMBER_TEMPLATE.format(project_id=project_id)
        litellm_member = checker.LITELLM_GSA_MEMBER_TEMPLATE.format(project_id=project_id)
        held_by = ((prow, checker.PROW_RUNNER_MEMBER), (nightly, checker.NIGHTLY_RUNNER_MEMBER))
        bindings = [
            {"role": r, "members": [member for held, member in held_by if r in held]}
            for r in sorted(set(prow) | set(nightly))
        ]
        bindings += [{"role": r, "members": [platform_member]} for r in sorted(platform)]
        bindings += [{"role": r, "members": [litellm_member]} for r in sorted(litellm)]
        bindings += [{"role": r, "members": [checker.CI_HEALTH_BOT_MEMBER]} for r in sorted(bot)]
        bindings += [{"role": r, "members": [checker.FLEET_RECONCILER_MEMBER]} for r in sorted(reconciler)]
        if compute_sweep_role:
            role = checker.COMPUTE_SWEEP_ROLE_TEMPLATE.format(project_id=project_id)
            bindings.append({"role": role, "members": [checker.COMPUTE_SWEEP_MEMBER]})
        holders = [checker.PROW_RUNNER_MEMBER, checker.NIGHTLY_RUNNER_MEMBER] if network_role_holders is None else network_role_holders
        if holders:
            role = checker.RUNNER_NETWORK_ROLE_TEMPLATE.format(project_id=project_id)
            bindings.append({"role": role, "members": list(holders)})
        bindings += [
            {
                "role": r,
                "members": [checker.PROW_RUNNER_MEMBER],
                "condition": {"title": "expires", "expression": "request.time < timestamp('2020-01-01T00:00:00Z')"},
            }
            for r in sorted(conditional_roles)
        ]
        bindings += list(extra_bindings)
        return json.dumps({"bindings": bindings})

    def test_a_missing_reconciler_role_fails_and_is_named(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(reconciler_roles=checker.FLEET_RECONCILER_ROLES - {"roles/container.admin"})),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        named = [d for d in result.details if "seeded-fleet reconciler" in d]
        self.assertEqual(len(named), 1, result.details)
        self.assertIn("roles/container.admin", named[0])
        # One finding per missing role, with the grant, like every other
        # role-set here: the scan's document and issue name it and its repair.
        self.assertEqual(
            {f.id: f.repair for f in result.findings},
            {"iam/fleet-reconciler/missing/roles/container.admin": checker._project_binding("kube-agents-evals-3", checker.FLEET_RECONCILER_MEMBER, "roles/container.admin")},
        )
        self.assertIn("re-apply of bench/tf/fleet fails here", named[0])

    def test_a_stack_role_missing_beside_a_backfill_role_still_says_the_apply_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(reconciler_roles=checker.FLEET_RECONCILER_ROLES - {"roles/container.admin", "roles/iam.roleAdmin"})),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        named = [d for d in result.details if "seeded-fleet reconciler" in d]
        self.assertEqual(len(named), 1, result.details)
        self.assertIn("re-apply of bench/tf/fleet fails here", named[0])
        self.assertNotIn("requirements backfill cannot", named[0])

    def test_the_calendar_mode_role_title_is_the_one_the_module_and_the_runbook_use(self):
        module = (checker._ROOT / "terraform" / "modules" / "kube-agents-iam" / "main.tf").read_text()
        page = (checker._ROOT / "docs" / "ci-pool-projects.md").read_text()
        self.assertRegex(module, r'title\s*=\s*"%s"' % re.escape(checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_TITLE))
        self.assertIn(f'--title="{checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_TITLE}"', page)

    def test_a_missing_service_usage_admin_says_the_fleet_apply_fails_and_stays_lease_silent(self):
        """serviceUsageAdmin reads the surge-quota fixture's T2D quota preference
        on every plan (cloudquotas.quotas.get), so the fleet's re-apply fails
        without it; a leased run still passes."""
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(reconciler_roles=checker.FLEET_RECONCILER_ROLES - {"roles/serviceusage.serviceUsageAdmin"})),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        named = [d for d in result.details if "seeded-fleet reconciler" in d]
        self.assertEqual(len(named), 1, result.details)
        self.assertIn("re-apply of bench/tf/fleet fails", named[0])
        self.assertEqual({f.id for f in result.findings}, {"iam/fleet-reconciler/missing/roles/serviceusage.serviceUsageAdmin"})
        self.assertLessEqual({f.id for f in result.findings}, checker.LEASE_SILENT_FINDINGS)

    def test_a_missing_role_admin_says_the_fleet_apply_fails_and_stays_lease_silent(self):
        """roleAdmin creates the billing export fixture's two custom roles, so
        the fleet's re-apply fails without it; a leased run still passes."""
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(reconciler_roles=checker.FLEET_RECONCILER_ROLES - checker.FLEET_RECONCILER_BACKFILL_ROLES)),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        named = [d for d in result.details if "seeded-fleet reconciler" in d]
        self.assertEqual(len(named), 1, result.details)
        self.assertIn("re-apply of bench/tf/fleet fails", named[0])
        self.assertNotIn("requirements backfill cannot", named[0])
        self.assertEqual(
            {f.id for f in result.findings},
            {"iam/fleet-reconciler/missing/roles/iam.roleAdmin", "iam/fleet-reconciler/missing/roles/serviceusage.serviceUsageAdmin"},
        )
        self.assertLessEqual({f.id for f in result.findings}, checker.LEASE_SILENT_FINDINGS)

    def test_a_missing_compute_sweeper_role_fails_and_names_the_one_off_grant(self):
        # A project registered before the Compute plant sweep existed has no
        # custom role and no binding. Re-running the provisioning script is the
        # wrong repair on a registered project, so the finding carries the role
        # create and the binding, and nothing else fails.
        project = "kube-agents-evals-3"
        role = f"projects/{project}/roles/{checker.COMPUTE_SWEEP_ROLE_ID}"
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy(project)),
                _ok(self._litellm_wi_policy(project)),
                _ok(self._project_policy(compute_sweep_role=False)),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role(project)),
            ]
            result = checker.check_iam_and_service_accounts(project, "123456")
        self.assertFalse(result.passed)
        named = [d for d in result.details if "Compute plant sweeper" in d]
        self.assertEqual(len(named), 1, result.details)
        self.assertIn(role, named[0])
        self.assertIn("section 5.7", named[0])
        self.assertEqual([f.id for f in result.findings], ["iam/compute-sweeper/missing"])
        create, bind = result.findings[0].repair.split("\n")
        self.assertTrue(create.startswith(f"gcloud iam roles create {checker.COMPUTE_SWEEP_ROLE_ID} --project={project} "), create)
        self.assertIn(f"--permissions={','.join(sorted(checker.COMPUTE_SWEEP_PERMISSIONS))} ", create)
        self.assertEqual(bind, checker._project_binding(project, checker.COMPUTE_SWEEP_MEMBER, role))

    def _run_iam(self, project_policy, project="kube-agents-evals-3"):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy(project)),
                _ok(self._litellm_wi_policy(project)),
                project_policy,
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role(project)),
            ]
            result = checker.check_iam_and_service_accounts(project, "123456")
        result.status = "PASS" if result.passed else "FAIL"
        return result

    def test_a_runner_without_the_network_planter_role_fails_and_names_the_one_off_grant(self):
        project = "kube-agents-evals-3"
        role = f"projects/{project}/roles/{checker.RUNNER_NETWORK_ROLE_ID}"
        for holders, slugs, members in (
            ([checker.NIGHTLY_RUNNER_MEMBER], ["prow-runner"], [checker.PROW_RUNNER_MEMBER]),
            ([checker.PROW_RUNNER_MEMBER], ["nightly-runner"], [checker.NIGHTLY_RUNNER_MEMBER]),
            ([], ["prow-runner", "nightly-runner"], [checker.PROW_RUNNER_MEMBER, checker.NIGHTLY_RUNNER_MEMBER]),
        ):
            with self.subTest(slugs=slugs):
                result = self._run_iam(_ok(self._project_policy(network_role_holders=holders)))
                self.assertEqual(result.status, "FAIL")
                ids = [f.id for f in result.findings]
                self.assertEqual(ids, [f"iam/{slug}/missing/network-planter-role" for slug in slugs])
                for finding_id in ids:
                    self.assertIn(finding_id, checker.LEASE_SILENT_FINDINGS)
                for finding, member in zip(result.findings, members):
                    ensure, bind = finding.repair.split("\n")
                    role_id = checker.RUNNER_NETWORK_ROLE_ID
                    permissions = ",".join(sorted(checker.RUNNER_NETWORK_PERMISSIONS))
                    undelete, describe_or_create, update = ensure.split("; ")
                    self.assertTrue(undelete.startswith(f"gcloud iam roles undelete {role_id} --project={project} "), undelete)
                    self.assertTrue(describe_or_create.startswith(f"gcloud iam roles describe {role_id} --project={project} "), describe_or_create)
                    self.assertIn(f"|| gcloud iam roles create {role_id} --project={project} ", describe_or_create)
                    self.assertIn(f"--permissions={permissions} ", describe_or_create)
                    self.assertTrue(update.startswith(f"gcloud iam roles update {role_id} --project={project} "), update)
                    self.assertIn(f"--permissions={permissions} ", update)
                    self.assertEqual(bind, checker._project_binding(project, member, role))

    def test_the_network_planter_role_must_be_this_projects_own_and_not_conditional(self):
        project = "kube-agents-evals-3"
        both = [checker.PROW_RUNNER_MEMBER, checker.NIGHTLY_RUNNER_MEMBER]
        foreign = {"role": f"projects/kube-agents-evals-4/roles/{checker.RUNNER_NETWORK_ROLE_ID}", "members": both}
        wide = {"role": "roles/compute.networkAdmin", "members": both}
        conditional = {
            "role": checker.RUNNER_NETWORK_ROLE_TEMPLATE.format(project_id=project),
            "members": both,
            "condition": {"title": "expires", "expression": "request.time < timestamp('2020-01-01T00:00:00Z')"},
        }
        result = self._run_iam(
            _ok(self._project_policy(network_role_holders=[], extra_bindings=(foreign, wide, conditional)))
        )
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(
            [f.id for f in result.findings],
            ["iam/prow-runner/missing/network-planter-role", "iam/nightly-runner/missing/network-planter-role"],
        )

    def test_the_compute_sweeper_role_must_be_this_projects_own(self):
        # The custom role is project-level: the same id bound from another
        # pool project grants nothing here, and a predefined network role is
        # not the grant this check asks for.
        foreign = {"role": f"projects/kube-agents-evals-4/roles/{checker.COMPUTE_SWEEP_ROLE_ID}", "members": [checker.COMPUTE_SWEEP_MEMBER]}
        wide = {"role": "roles/compute.networkAdmin", "members": [checker.COMPUTE_SWEEP_MEMBER]}
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(compute_sweep_role=False, extra_bindings=(foreign, wide))),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], ["iam/compute-sweeper/missing"])

    def _both_build_identities(self):
        return self._reader_policy(
            [
                "serviceAccount:123456@cloudbuild.gserviceaccount.com",
                "serviceAccount:123456-compute@developer.gserviceaccount.com",
            ]
        )

    def test_both_build_identities_granted_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._both_build_identities()), _ok(self._both_build_identities())]
            result = checker.check_warm_cache_readers("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.message, "Cloud Build and Compute SAs hold reader on the warm cache and candidate image repositories")
        self.assertTrue(result.read)
        # One read per repository, each named: the warm cache, then the candidates.
        self.assertEqual([call.args[0][4] for call in run.call_args_list], ["kube-agents", "kube-agents-candidates"])

    def test_a_missing_candidate_image_reader_is_its_own_finding(self):
        """Reader on the warm cache says nothing about the candidate images:
        each repository's policy is its own, and the repair names the one
        that is short."""
        project_number = "123456"
        compute_only = self._reader_policy([f"serviceAccount:{project_number}-compute@developer.gserviceaccount.com"])
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._both_build_identities()), _ok(compute_only)]
            result = checker.check_warm_cache_readers("kube-agents-evals-3", project_number)
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], ["warm_cache/candidates-reader/cloudbuild"])
        self.assertIn("add-iam-policy-binding kube-agents-candidates ", result.findings[0].repair)

        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._both_build_identities()), _ok(self._reader_policy([]))]
            result = checker.check_warm_cache_readers("kube-agents-evals-3", project_number)
        self.assertEqual(
            [f.id for f in result.findings],
            ["warm_cache/candidates-reader/cloudbuild", "warm_cache/candidates-reader/compute"],
        )

    def test_the_repositories_checked_are_the_ones_the_provisioner_grants(self):
        """The list is written twice, here and in scripts/provision_ci_pool_project.sh:
        a repository on one side only is a grant nothing verifies, or a check
        that fails every project the script provisions. Pinned as the literal
        pair too, so the two cannot drift together."""
        provisioner = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text(encoding="utf-8")
        granted = re.search(r"^readonly PROW_READ_REPOSITORIES=\(([^)]*)\)$", provisioner, re.M)
        self.assertIsNotNone(granted, "could not find PROW_READ_REPOSITORIES in scripts/provision_ci_pool_project.sh")
        checked = [repository for repository, _, _ in checker.PROW_READ_REPOSITORIES]
        self.assertEqual(["kube-agents", "kube-agents-candidates"], checked)
        self.assertEqual(checked, granted.group(1).split())
        # The grant loop is the one that walks the list.
        self.assertIn('for repository in "${PROW_READ_REPOSITORIES[@]}"; do', provisioner)
        self.assertIn('gcloud artifacts repositories add-iam-policy-binding "${repository}"', provisioner)

    def test_one_unreadable_repository_leaves_the_other_checked(self):
        """A refused read of one policy is not a missing grant, and it does not
        hide what the other policy showed."""
        denied = _fail("ERROR: PERMISSION_DENIED: Permission 'artifactregistry.repositories.getIamPolicy' denied on resource")
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(self._both_build_identities()), denied]
            result = checker.check_warm_cache_readers("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(result.read)
        self.assertEqual(result.message, "Reader held on the repository whose policy was read; the other could not be read")
        self.assertEqual(len([w for w in result.warnings if isinstance(w, checker.Unread)]), 1)
        self.assertIn("kube-agents-candidates", str(result.warnings[0]))

        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [denied, _ok(self._reader_policy([]))]
            result = checker.check_warm_cache_readers("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed, "the policy that was read shows both grants missing")

    def test_the_one_read_that_happened_keeps_the_check_read(self):
        # Four reads, any one of which is a read: the platform GSA, project
        # and fleet-reader policies refused, the LiteLLM GSA's read and bound.
        denied = (1, "", "ERROR: (gcloud.iam.service-accounts.get-iam-policy) PERMISSION_DENIED: the caller does not have permission")
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [denied, _ok(self._litellm_wi_policy("kube-agents-evals-3")), denied, denied]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertTrue(result.read, "the LiteLLM policy was read")
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_PASS)
        self.assertEqual(len([w for w in result.warnings if isinstance(w, checker.Unread)]), 3)

    def test_an_absent_service_account_is_a_finding_with_its_repair(self):
        gone = _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) NOT_FOUND: Unknown service account.")
        # A deleted account's bindings are gone from the project policy too,
        # so every role would read as missing; the policy here holds none.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [gone, gone, _ok(self._project_policy(platform_roles=set(), litellm_roles=set())), gone]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        found = {f.id: f.repair for f in result.findings}
        self.assertEqual(found["iam/platform-gsa/absent"], checker.REPAIR_PLATFORM_GSA)
        self.assertEqual(found["iam/litellm-gsa/absent"], checker.REPAIR_LITELLM_GSA)
        self.assertIn("kube-agents-evals-3", found["iam/fleet-reader/absent"])
        # One finding per absent account, not one per role it would have held.
        self.assertFalse([f for f in result.findings if "/missing/" in f.id], [f.id for f in result.findings])
        doc = checker.report_document("kube-agents-evals-3", [self._tagged_iam(result)])
        self.assertIn("iam/platform-gsa/absent", [f["id"] for f in doc["checks"]["iam"]["findings"]])

    def _tagged_iam(self, result):
        result.check_id = "iam"
        return result

    def test_the_warm_cache_read_is_its_own_check_and_not_the_scans(self):
        # The IAM check as the bot must read in full: the reads outside the
        # project live here, outside POOL_STATE_CHECKS, so a healthy `iam`
        # carries no warning and rule 6's exit can see a repair.
        self.assertIn(checker.CHECK_WARM_CACHE, checker.CHECK_IDS)
        self.assertNotIn(checker.CHECK_WARM_CACHE, checker.POOL_STATE_CHECKS)
        self.assertIn(checker.CHECK_WARM_CACHE, checker.DEFAULT_CHECKS)
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.warnings, [])
        # Five reads, all on the project: the two Workload Identity policies,
        # the project policy, the fleet reader's policy, and the calendar-mode
        # advice role the project policy held.
        self.assertEqual(run.call_count, 5, "five reads, all on the project")

    def test_missing_legacy_cloudbuild_reader_fails(self):
        # This is exactly the drift found on kube-agents-evals-2.
        project_number = "123456"
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._reader_policy([f"serviceAccount:{project_number}-compute@developer.gserviceaccount.com"])),
                _ok(self._both_build_identities()),
            ]
            result = checker.check_warm_cache_readers("kube-agents-evals-2", project_number)
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], ["warm_cache/reader/cloudbuild"])
        # The whole member the checker builds, not the domain it ends in. A
        # detail naming any cloudbuild SA -- another project's, or a
        # remediation hint quoting the domain -- satisfied the old spelling
        # without the reported identity being this project's. Matching a bare
        # host literal also reads to CodeQL as an incomplete URL check
        # (py/incomplete-url-substring-sanitization).
        cloudbuild_sa = f"serviceAccount:{project_number}@cloudbuild.gserviceaccount.com"
        self.assertTrue(any(cloudbuild_sa in d for d in result.details), result.details)

    def test_missing_workload_identity_binding_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(json.dumps({"bindings": []})),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("Workload Identity" in d for d in result.details), result.details)

    def test_missing_litellm_wi_binding_fails(self):
        # The gap every pool project provisioned before model_provider =
        # "vertex_ai" landed in provision_ci_pool_project.sh's tfvars carries:
        # the deploy annotates the kubeagents-litellm KSA, no binding backs
        # it, and every leased run on Vertex AI reds at the model-call gate (#1097).
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(json.dumps({"bindings": []})),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(
            any("kubeagents-litellm-gsa" in d and "Workload Identity" in d for d in result.details),
            result.details,
        )

    def test_missing_litellm_gsa_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) NOT_FOUND: Unknown "
                      "service account."),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(
            any("Missing GSA" in d and "kubeagents-litellm-gsa" in d for d in result.details),
            result.details,
        )

    def test_litellm_gsa_missing_role_fails(self):
        # The 2026-09-03 pool rollout's finding (#1208): the WI binding check
        # alone passed a project that would still fail at the model call for
        # want of aiplatform.user.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(litellm_roles=set())),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(
            any("roles/aiplatform.user" in d and "LiteLLM" in d for d in result.details),
            result.details,
        )

    def test_litellm_gsa_extra_role_fails(self):
        # Closed in both directions like the platform GSA: the gateway proxies
        # attacker-influenceable content and must hold aiplatform.user only.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(
                    litellm_roles=checker.LITELLM_GSA_ROLES | {"roles/container.viewer"})),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(
            any("roles/container.viewer" in d and "LiteLLM" in d for d in result.details),
            result.details,
        )

    def test_denied_litellm_policy_is_unverified_not_a_missing_gsa(self):
        # Same anti-enumeration shape as the platform GSA read below: a denied
        # read is "not checked", never "missing".
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-6")),
                _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) PERMISSION_DENIED: Permission "
                      "iam.serviceAccounts.getIamPolicy is required to perform this operation"),
                _ok(self._project_policy("kube-agents-evals-6")),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-6", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("Missing GSA" in d for d in result.details), result.details)

    def test_denied_gsa_policy_is_unverified_not_a_missing_gsa(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) PERMISSION_DENIED: Permission "
                      "iam.serviceAccounts.getIamPolicy is required to perform this operation"),
                _ok(self._litellm_wi_policy("kube-agents-evals-6")),
                _ok(self._project_policy("kube-agents-evals-6")),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-6", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("Missing GSA" in d for d in result.details), result.details)
        self.assertIn("not checked", result.message)

    def test_denied_project_policy_is_unverified_not_missing_roles(self):
        # The read this PR adds is a third site for #1008's bug. An operator
        # without resourcemanager.projects.getIamPolicy would otherwise be told
        # both identities are missing every role and not to register the
        # project, on the strength of a read that never happened.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-6")),
                _ok(self._litellm_wi_policy("kube-agents-evals-6")),
                _fail("ERROR: (gcloud.projects.get-iam-policy) PERMISSION_DENIED: Permission "
                      "'resourcemanager.projects.getIamPolicy' denied on resource"),
                _ok(self._fleet_reader_policy()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-6", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("roles/" in d for d in result.details), result.details)
        self.assertTrue(
            any("were not checked" in w for w in result.warnings), result.warnings)
        self.assertEqual(
            "the Workload Identity binding, the LiteLLM gateway's Workload Identity binding, "
            "the fleet reader's token-creator binding verified; "
            "the runners' and platform GSA project roles, the calendar-mode advice role's permissions not checked",
            result.message,
        )

        # The reads outside the project, denied: unread, not missing,
        # and now a check of its own rather than a warning on the IAM check.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _fail("ERROR: PERMISSION_DENIED: Permission 'artifactregistry.repositories.getIamPolicy' "
                      "denied on resource"),
                _fail("ERROR: PERMISSION_DENIED: Permission 'artifactregistry.repositories.getIamPolicy' "
                      "denied on resource"),
            ]
            result = checker.check_warm_cache_readers("kube-agents-evals-6", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse(result.read)
        self.assertEqual(result.message, "Not checked: the Prow project's repository policies could not be read")
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED)

    def test_gsa_policy_failing_for_another_reason_still_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                # What IAM answers for an absent service account, observed
                # 2026-08-27; it is NOT_FOUND rather than the anti-enumeration
                # PERMISSION_DENIED, so a missing GSA is still reportable.
                _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) NOT_FOUND: Unknown "
                      "service account."),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy("kube-agents-evals-3")),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("Missing GSA" in d for d in result.details), result.details)

    def test_prow_runner_missing_role_fails(self):
        # kube-agents-evals-6 as it stood on 2026-08-26: fully provisioned,
        # verified green, and its first lease died at get-credentials.
        without_container_admin = checker.PROW_RUNNER_ROLES - {"roles/container.admin"}
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-6")),
                _ok(self._litellm_wi_policy("kube-agents-evals-6")),
                _ok(self._project_policy("kube-agents-evals-6", prow_roles=without_container_admin)),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-6", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("roles/container.admin" in d for d in result.details), result.details)

    def test_nightly_runner_missing_every_role_fails_and_names_it(self):
        # kube-agents-evals-10 as it stood on 2026-09-16: the presubmit's account
        # holding all twelve, the nightly's holding nothing, and the second
        # nightly dying at get-credentials on the lease (gke-labs/kube-agents#1491).
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-10")),
                _ok(self._litellm_wi_policy("kube-agents-evals-10")),
                _ok(self._project_policy("kube-agents-evals-10", nightly_roles=set())),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-10", "123456")
        self.assertFalse(result.passed)
        nightly = [d for d in result.details if "eval-baseline-recorder@kube-agents-prow" in d]
        self.assertEqual(len(nightly), 1, result.details)
        self.assertIn("The nightly runner", nightly[0])
        self.assertIn(f"{len(checker.PROW_RUNNER_ROLES)} role(s) on kube-agents-evals-10", nightly[0])
        self.assertIn("The nightly periodic authenticates as this account", nightly[0])
        self.assertFalse(
            any("prowjob-default-sa" in d for d in result.details),
            f"the presubmit's account holds everything and must not be accused: {result.details}",
        )

    def test_prow_runner_conditional_binding_does_not_count(self):
        # A condition the presubmit does not satisfy grants nothing, so counting
        # the binding would pass a project the runner still cannot use.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-6")),
                _ok(self._litellm_wi_policy("kube-agents-evals-6")),
                _ok(
                    self._project_policy(
                        "kube-agents-evals-6",
                        prow_roles=checker.PROW_RUNNER_ROLES - {"roles/container.admin"},
                        conditional_roles={"roles/container.admin"},
                    )
                ),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-6", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("roles/container.admin" in d for d in result.details), result.details)

    def test_prow_runner_extra_role_passes(self):
        # The check reports absences only; a project holding more than the
        # measured set is not a misconfiguration this script has an opinion on.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(prow_roles=checker.PROW_RUNNER_ROLES | {"roles/artifactregistry.writer"})),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)

    def test_platform_gsa_missing_role_fails(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(
                    platform_roles=checker.PLATFORM_GSA_ROLES - {"roles/container.viewer"})),
                _ok(self._fleet_reader_policy()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("roles/container.viewer" in d for d in result.details), result.details)

    def test_platform_gsa_extra_admin_role_fails(self):
        # The drift the swap on 2026-08-26 cleared: projects provisioned before
        # the module narrowed kept container.admin, so the agent under test could
        # write to the shared fleet on half the pool.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(
                    platform_roles=checker.PLATFORM_GSA_ROLES | {"roles/container.admin"})),
                _ok(self._fleet_reader_policy()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("roles/container.admin" in d for d in result.details), result.details)

    def test_platform_gsa_missing_the_calendar_mode_role_fails_with_the_create_then_bind_repair(self):
        # A project provisioned before enable_calendar_mode_advice existed: the
        # nine read-only roles are there and the custom role is not. The
        # repair creates the role before binding it, because add-iam-policy-binding
        # on a role that does not exist fails.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(platform_roles=set(checker.PLATFORM_GSA_ROLES))),
                _ok(self._fleet_reader_policy()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        role = "projects/kube-agents-evals-3/roles/kubeAgentsCalendarModeAdvice"
        # One id for every project: the pool-state scan groups by it.
        finding = next(f for f in result.findings if f.id == checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE)
        self.assertNotIn("kube-agents-evals-3", finding.id)
        self.assertIn(role, finding.observed)
        member = checker.PLATFORM_GSA_MEMBER_TEMPLATE.format(project_id="kube-agents-evals-3")
        # Idempotent across the three states: a soft-deleted role is undeleted
        # first, an existing one skips the create, and the binding always runs.
        self.assertTrue(finding.repair.startswith("gcloud iam roles undelete kubeAgentsCalendarModeAdvice --project=kube-agents-evals-3 >/dev/null 2>&1; "), finding.repair)
        self.assertIn("gcloud iam roles describe kubeAgentsCalendarModeAdvice --project=kube-agents-evals-3 >/dev/null 2>&1 || gcloud iam roles create kubeAgentsCalendarModeAdvice --project=kube-agents-evals-3", finding.repair)
        self.assertIn("--permissions=compute.advice.calendarMode", finding.repair)
        self.assertIn(f'; gcloud projects add-iam-policy-binding kube-agents-evals-3 --member="{member}" --role={role}', finding.repair)
        # What the role grants and its stage are set before the binding goes
        # live, so an undeleted or existing role that was widened or disabled
        # is bound narrow and live: the finding never described it.
        update = "gcloud iam roles update kubeAgentsCalendarModeAdvice --project=kube-agents-evals-3 --stage=GA --permissions=compute.advice.calendarMode"
        self.assertIn(update, finding.repair)
        self.assertLess(finding.repair.index(update), finding.repair.index("gcloud projects add-iam-policy-binding"))
        self.assertNotIn("&&", finding.repair)
        self.assertNotIn(checker.REPAIR_CONFIRM_PREFIX, finding.repair)
        # Pasteable as the pool-drift issue carries it: the runbook pointer is
        # a shell comment, not a parenthesised tail bash stops on.
        self.assertTrue(finding.repair.endswith("# docs/ci-pool-projects.md section 3"), finding.repair)
        self.assertNotIn("(docs/", finding.repair)

    def test_platform_gsa_holding_the_calendar_mode_role_is_not_an_extra(self):
        # The default policy carries it, so the closed-set check must read it
        # as expected rather than as a role beyond the read-only set.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse([f for f in result.findings if f.id.startswith("iam/platform-gsa/extra/")], result.findings)

    def test_platform_gsa_holding_the_billing_export_job_role_is_not_an_extra(self):
        # The fleet stack binds it for the billing export fixture
        # (bench/tf/fleet/billing-export.tf). A project the reconcile has not
        # reached yet does not hold it, and the other tests cover that side.
        project = "kube-agents-evals-3"
        held = checker.PLATFORM_GSA_ROLES | {
            checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_TEMPLATE.format(project_id=project),
            checker.PLATFORM_GSA_BILLING_EXPORT_JOBS_ROLE_TEMPLATE.format(project_id=project),
        }
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy(project)),
                _ok(self._litellm_wi_policy(project)),
                _ok(self._project_policy(platform_roles=held)),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts(project, "123456")
        self.assertTrue(result.passed, result.details)
        self.assertFalse([f for f in result.findings if f.id.startswith("iam/platform-gsa/extra/")], result.findings)

    def test_the_billing_export_job_role_of_another_project_is_an_extra(self):
        project = "kube-agents-evals-3"
        other = checker.PLATFORM_GSA_BILLING_EXPORT_JOBS_ROLE_TEMPLATE.format(project_id="kube-agents-evals-4")
        held = checker.PLATFORM_GSA_ROLES | {checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_TEMPLATE.format(project_id=project), other}
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy(project)),
                _ok(self._litellm_wi_policy(project)),
                _ok(self._project_policy(platform_roles=held)),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts(project, "123456")
        self.assertFalse(result.passed)
        self.assertTrue([f for f in result.findings if f.id == f"iam/platform-gsa/extra/{other}"], result.findings)

    def test_the_calendar_mode_roles_permissions_are_read_when_it_is_held(self):
        # Admitted by name, checked by contents: a custom role carries whatever
        # iam.roles.update last made it, and nothing else on a registered
        # project reconciles it.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role(permissions={"compute.advice.calendarMode", "compute.reservations.create"})),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        describe = [c for c in run.call_args_list if c.args[0][:3] == ["gcloud", "iam", "roles"]]
        self.assertEqual(len(describe), 1, run.call_args_list)
        self.assertEqual(describe[0].args[0][3:], ["describe", "kubeAgentsCalendarModeAdvice", "--project=kube-agents-evals-3", "--format=json"])
        finding = next(f for f in result.findings if f.id == checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE_PERMISSIONS)
        self.assertIn("compute.reservations.create", finding.observed)
        self.assertTrue(finding.repair.startswith("gcloud iam roles update kubeAgentsCalendarModeAdvice --project=kube-agents-evals-3 --permissions=compute.advice.calendarMode"), finding.repair)
        self.assertTrue(finding.repair.endswith("# docs/ci-pool-projects.md section 3"), finding.repair)
        # Widened, not absent: this is the extra-role kind of drift, so it is
        # not in the set a leased run passes with.
        self.assertNotIn(checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE_PERMISSIONS, checker.LEASE_SILENT_FINDINGS)

    def test_a_soft_deleted_calendar_mode_role_is_reported_as_missing_with_undelete(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role(deleted=True)),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        finding = next(f for f in result.findings if f.id == checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE)
        self.assertIn("soft-deleted", finding.observed)
        self.assertTrue(finding.repair.startswith("gcloud iam roles undelete kubeAgentsCalendarModeAdvice --project=kube-agents-evals-3; "), finding.repair)
        self.assertIn("--stage=GA --permissions=compute.advice.calendarMode", finding.repair)

    def test_a_disabled_calendar_mode_role_is_reported_as_missing_with_the_enable(self):
        # stage DISABLED keeps the permission list and drops the grant: the
        # third field that decides whether the binding is live.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role(stage="DISABLED")),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        finding = next(f for f in result.findings if f.id == checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE)
        self.assertIn("disabled", finding.observed)
        self.assertTrue(finding.repair.startswith("gcloud iam roles update kubeAgentsCalendarModeAdvice --project=kube-agents-evals-3 --stage=GA --permissions=compute.advice.calendarMode"), finding.repair)

    def test_a_disabled_and_widened_calendar_mode_role_is_both_findings(self):
        # State and contents are independent: the enable repair must not bring
        # the extra permission back live, and the widened finding must be loud.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role(stage="DISABLED", permissions={"compute.advice.calendarMode", "compute.reservations.create"})),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        ids = {f.id for f in result.findings}
        self.assertIn(checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE, ids)
        self.assertIn(checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE_PERMISSIONS, ids)
        enable = next(f for f in result.findings if f.id == checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE)
        self.assertIn("--stage=GA --permissions=compute.advice.calendarMode", enable.repair)
        self.assertIn("compute.reservations.create", next(f for f in result.findings if f.id == checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE_PERMISSIONS).observed)

    def test_a_refused_calendar_mode_role_read_is_unchecked_not_failed(self):
        # Like every other read: a 403 on the describe names what went
        # unchecked and the check keeps passing, so the run exits 2.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _fail("ERROR: (gcloud.iam.roles.describe) PERMISSION_DENIED: denied"),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(any("calendar-mode advice role's permissions" in w or "kubeAgentsCalendarModeAdvice" in w for w in result.warnings), result.warnings)
        self.assertIn("not checked", result.message)
        self.assertFalse([f for f in result.findings if "calendar-mode" in f.id], result.findings)

    def test_a_bound_calendar_mode_role_that_does_not_exist_is_the_missing_finding(self):
        # NOT_FOUND on a role the policy still binds: absent, with the
        # create-then-bind repair, not the generic failed id.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _fail("ERROR: (gcloud.iam.roles.describe) NOT_FOUND: The role named projects/kube-agents-evals-3/roles/kubeAgentsCalendarModeAdvice was not found."),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        finding = next(f for f in result.findings if f.id == checker.FINDING_PLATFORM_CALENDAR_MODE_ROLE)
        self.assertIn("gcloud iam roles create kubeAgentsCalendarModeAdvice", finding.repair)

    def test_an_empty_calendar_mode_role_read_fails_the_check_without_a_traceback(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(""),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("Failed parsing" in d for d in result.details), result.details)

    def test_the_calendar_mode_role_is_not_read_when_the_policy_lacks_it(self):
        # Four reads, not five: the missing finding carries the repair, and a
        # role that is not bound may not exist to describe.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(platform_roles=set(checker.PLATFORM_GSA_ROLES))),
                _ok(self._fleet_reader_policy()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertEqual(run.call_count, 4, run.call_args_list)
        # And the detail names the one case the gap reds, not every eval case.
        line = next(d for d in result.details if "kubeAgentsCalendarModeAdvice" in d)
        self.assertIn("obtainability-window-planning-probe", line)
        self.assertNotIn("eval cases on this project fail", line)

    def test_a_public_binding_fails(self):
        # Neither identity check would see this: both scan for one literal
        # member, and allUsers is not either of them.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(
                    extra_bindings=[{"role": "roles/storage.objectViewer", "members": ["allUsers"]}])),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("allUsers" in d for d in result.details), result.details)

    def test_a_conditional_public_binding_still_fails(self):
        # Unlike the two checks below it: a condition narrows when the grant
        # applies, not who holds it, so the exposure is still there.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy(extra_bindings=[{
                    "role": "roles/storage.objectViewer",
                    "members": ["allAuthenticatedUsers"],
                    "condition": {"title": "t", "expression": "request.time < timestamp('2030-01-01T00:00:00Z')"},
                }])),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("allAuthenticatedUsers" in d for d in result.details), result.details)

    def test_fleet_reader_token_creator_present_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy()),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertEqual(
            "Workload Identity (platform and LiteLLM), the runners', reconciler's, Compute plant sweeper's, "
            "health bot's and platform GSA project roles, and the fleet reader's token-creator binding verified",
            result.message,
        )

    def test_fleet_reader_missing_token_creator_fails(self):
        # The pool's state on 2026-09-03: every project has the account, none
        # has the binding, and every fleet check ran as the runner instead
        # (gke-labs/kube-agents#1051).
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy(members=[])),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(
            any("seeded-fleet-reader@kube-agents-evals-3" in d for d in result.details),
            result.details,
        )

    def test_fleet_reader_missing_the_nightly_token_creator_names_it(self):
        # Every pool project on 2026-09-16: every other borrower on the binding,
        # the nightly's not, since its entry in bench/tf/fleet's default
        # postdates every apply. "Every other" rather than the presubmit's
        # alone so that a borrower added to FLEET_READER_TOKEN_CREATORS later
        # (the CI health bot, #1612) does not turn this into a two-finding case.
        others = [m for _, m, _ in checker.FLEET_READER_TOKEN_CREATORS if m != checker.NIGHTLY_RUNNER_MEMBER]
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy(members=others)),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        token_creator = [d for d in result.details if "roles/iam.serviceAccountTokenCreator" in d]
        self.assertEqual(len(token_creator), 1, result.details)
        self.assertIn("The nightly runner (eval-baseline-recorder@kube-agents-prow", token_creator[0])
        self.assertNotIn("prowjob-default-sa", token_creator[0])

    def test_fleet_reader_missing_only_the_health_bot_fails_and_names_it(self):
        # The pool's state before the grant in docs/ci-health.md was run: every
        # runner can borrow the reader, the CI health bot's hourly scan cannot,
        # so the project is invisible to fixture-drift detection.
        runners = [m for _, m, _ in checker.FLEET_READER_TOKEN_CREATORS if m != checker.CI_HEALTH_BOT_MEMBER]
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok(self._fleet_reader_policy(members=runners)),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        bot = [d for d in result.details if "CI health bot" in d]
        self.assertEqual(len(bot), 1, result.details)
        self.assertIn("eval-dashboard-publisher@kube-agents-prow", bot[0])
        self.assertIn("docs/ci-health.md", bot[0])
        self.assertFalse(any("The Prow runner" in d for d in result.details), result.details)
        self.assertFalse(any("The nightly runner" in d for d in result.details), result.details)

    def test_fleet_reader_account_absent_fails(self):
        # kube-agents-evals and -2, -3, -4 as they stood on 2026-09-03: fleets
        # applied before the module grew the account. NOT_FOUND is not a denial,
        # so this is a failure rather than an unverified warning.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) NOT_FOUND: Unknown "
                      "service account."),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(any("bench/tf/fleet" in d for d in result.details), result.details)

    def test_unparseable_fleet_reader_policy_fails(self):
        # gcloud exiting 0 with something that is not a policy is not an
        # absence of the binding; reporting it as one would send an operator to
        # re-apply Terraform that is already correct.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _ok("Updates are available for some Google Cloud CLI components."),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertFalse(result.passed)
        self.assertTrue(
            any("Failed parsing policy" in d for d in result.details), result.details
        )

    def test_denied_fleet_reader_policy_is_unverified(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [
                _ok(self._wi_policy("kube-agents-evals-3")),
                _ok(self._litellm_wi_policy("kube-agents-evals-3")),
                _ok(self._project_policy()),
                _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) PERMISSION_DENIED: "
                      "Permission iam.serviceAccounts.getIamPolicy is required"),
                _ok(_calendar_role()),
            ]
            result = checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")
        self.assertTrue(result.passed, result.details)
        self.assertTrue(
            any("impersonation grant was not checked" in w for w in result.warnings),
            result.warnings,
        )
        self.assertEqual(
            "the Workload Identity binding, the LiteLLM gateway's Workload Identity binding, "
            "the runners' and platform GSA project roles, the calendar-mode advice role's permissions verified; "
            "the fleet reader's token-creator binding not checked",
            result.message,
        )


class PlatformGsaRolesMatchTerraformTest(unittest.TestCase):
    """PLATFORM_GSA_ROLES must equal the roles the install actually grants.

    Hardcoding the ten roles is what lets this check run without a Terraform
    toolchain, and it is also how the two drift apart. Without this test,
    narrowing the granted set would leave every correctly-provisioned project
    failing verification weeks later, with nothing pointing at Terraform as the
    cause.

    The set is written in three places, and only one of them is applied. Pool
    projects are installed through terraform/examples/full-install, whose
    `local.agent_project_roles` passes `local.read_only_roles` into the module
    (main.tf) -- so the module's own `project_roles` default is never read on
    that path and pinning it alone would leave this test green through exactly
    the drift it exists to catch. Both are asserted below: the composition
    because it is what runs, the module default because it is live for a caller
    invoking the module directly and nothing else joins the two.
    """

    def _roles(self, text, pattern, what):
        block = re.search(pattern, text, re.S | re.M)
        self.assertIsNotNone(block, f"could not find {what}")
        return set(re.findall(r'"(roles/[^"]+)"', block.group(1)))

    def test_matches_the_composition_the_install_applies(self):
        main = (checker._ROOT / "terraform" / "examples" / "full-install" / "main.tf").read_text()
        applied = self._roles(
            main, r"^[ \t]*read_only_roles[ \t]*=[ \t]*\[(.*?)\]", "local.read_only_roles in full-install/main.tf"
        )
        self.assertEqual(applied, checker.PLATFORM_GSA_ROLES)

    def test_the_calendar_mode_role_id_matches_the_module(self):
        # The custom role is the module's, keyed on a fixed role_id; the
        # verifier names a pool project's role by that id.
        main = (checker._ROOT / "terraform" / "modules" / "kube-agents-iam" / "main.tf").read_text()
        declared = re.search(r'calendar_mode_advice_role_id\s*=\s*"([^"]+)"', main)
        self.assertIsNotNone(declared, "could not find calendar_mode_advice_role_id in the module")
        self.assertEqual(declared.group(1), checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_ID)
        permissions = re.search(r'permissions\s*=\s*\[([^\]]*)\]', main)
        self.assertIsNotNone(permissions, "could not find the custom role's permissions")
        self.assertEqual(re.findall(r'"([^"]+)"', permissions.group(1)), [checker.PLATFORM_GSA_CALENDAR_MODE_PERMISSION])

    def test_the_module_default_matches_the_composition(self):
        tf = (checker._ROOT / "terraform" / "modules" / "kube-agents-iam" / "variables.tf").read_text()
        declared = self._roles(
            tf,
            r'variable\s+"project_roles".*?default\s*=\s*\[(.*?)\]',
            "the project_roles default in variables.tf",
        )
        self.assertEqual(declared, checker.PLATFORM_GSA_ROLES)


class ComputeSweepRoleCoversTheSweepTest(unittest.TestCase):
    """The role must let the sweep list and delete every kind it sweeps."""

    # The permissions each list the sweep issues is checked under, by the words
    # of the gcloud command between `gcloud` and `list`. `gcloud compute <kind>
    # list` aggregates both scopes of a kind that has a regional or global
    # twin, and the delete of an object is checked under its own scope.
    _LIST_PERMISSION_STEMS = {
        ("container", "clusters"): ("container.clusters",),
        ("compute", "networks"): ("compute.networks",),
        ("compute", "networks", "subnets"): ("compute.subnetworks",),
        ("compute", "addresses"): ("compute.addresses", "compute.globalAddresses"),
        ("compute", "forwarding-rules"): ("compute.forwardingRules", "compute.globalForwardingRules"),
        ("compute", "service-attachments"): ("compute.serviceAttachments",),
        ("compute", "backend-services"): ("compute.backendServices", "compute.regionBackendServices"),
        ("compute", "health-checks"): ("compute.healthChecks", "compute.regionHealthChecks"),
        ("compute", "instances"): ("compute.instances",),
        ("compute", "routers"): ("compute.routers",),
        ("compute", "security-policies"): ("compute.securityPolicies", "compute.regionSecurityPolicies"),
        ("monitoring", "policies"): ("monitoring.alertPolicies",),
    }
    # The deletes that are checked under a verb of their own beside `delete`:
    # an internal address, and a forwarding rule that is a PSC endpoint.
    _OWN_DELETE_VERBS = {
        ("compute", "addresses"): ("deleteInternal",),
        ("compute", "forwarding-rules"): ("pscDelete",),
    }

    def _lists_the_sweep_issues(self):
        """The words of every list command a sweep of an empty project runs."""
        spec = importlib.util.spec_from_file_location(
            "ci_sweep_compute_plants", checker._ROOT / "hack" / "ci_sweep_compute_plants.py")
        sweep = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sweep)
        commands_run = []

        def runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            return mock.Mock(returncode=0, stdout="[]", stderr="")

        with mock.patch("sys.stdout", io.StringIO()):
            sweep.sweep_project("p", runner=runner, now=datetime(2026, 11, 10, tzinfo=timezone.utc))
        self.assertTrue(all("list" in cmd for cmd in commands_run), commands_run)
        return {tuple(cmd[1:cmd.index("list")]) for cmd in commands_run}

    def test_the_role_lists_and_deletes_every_kind_the_sweep_lists(self):
        # A kind the sweep lists is listed on every project from the first run,
        # so it fails here until it has a row and the role its permissions. A
        # kind deleted off another kind's list (a peering, off the networks)
        # issues no list: its permission is held by name in the test below.
        issued = self._lists_the_sweep_issues()
        self.assertEqual(issued, set(self._LIST_PERMISSION_STEMS))
        held = checker.COMPUTE_SWEEP_PERMISSIONS
        for words in sorted(issued):
            for stem in self._LIST_PERMISSION_STEMS[words]:
                for verb in ("list", "delete", *self._OWN_DELETE_VERBS.get(words, ())):
                    with self.subTest(command=" ".join(words), permission=f"{stem}.{verb}"):
                        self.assertIn(f"{stem}.{verb}", held)

    def test_the_role_removes_a_peering_and_reads_the_zonal_delete_operation(self):
        self.assertIn("compute.networks.removePeering", checker.COMPUTE_SWEEP_PERMISSIONS)
        self.assertIn("compute.zoneOperations.get", checker.COMPUTE_SWEEP_PERMISSIONS)

    def test_the_role_holds_only_list_delete_and_operation_reads(self):
        # An allowlist, so a later create, update, patch, set or add fails here.
        verbs = {permission.rsplit(".", 1)[1] for permission in checker.COMPUTE_SWEEP_PERMISSIONS}
        self.assertEqual(verbs, {"list", "delete", "deleteInternal", "pscDelete", "removePeering", "get"})
        reads = {p for p in checker.COMPUTE_SWEEP_PERMISSIONS if p.endswith(".get")}
        self.assertEqual(
            reads, {"compute.globalOperations.get", "compute.regionOperations.get", "compute.zoneOperations.get"})


class ProwRunnerRolesMatchGrantersTest(unittest.TestCase):
    """PROW_RUNNER_ROLES and RUNNERS must equal what the two granting sites grant.

    The fourteen roles and the two members are written here, in the provisioning
    script's loop, and in the repair block on the prerequisites page, and none
    reads another. Drift is silent the worst way round: a role dropped from the
    script leaves a project the verifier still passes, registered, dying on its
    first lease as #966 did; a member dropped from it leaves one dying on the
    first night that draws it, as #1491 did.
    """

    _MEMBER_VARS = ("PROW_RUNNER_SA", "NIGHTLY_RUNNER_SA")

    def _grant_loop(self, text, what):
        loops = [
            m
            for m in re.finditer(r"for role in(.*?);\s*do(.*?)done", text, re.S)
            if re.search(r"prowjob-default-sa|PROW_RUNNER_SA", m.group(2))
        ]
        self.assertEqual(len(loops), 1, f"expected exactly one runner grant loop in {what}")
        return loops[0]

    def _loop_roles(self, text, what):
        return set(re.findall(r"roles/[\w.]+", self._grant_loop(text, what).group(1)))

    def _loop_members(self, text, what):
        """The member variables the loop grants each role to."""
        body = self._grant_loop(text, what).group(2)
        return {var for var in self._MEMBER_VARS if f'"${{{var}}}"' in body}

    def test_matches_the_loop_the_provisioning_script_runs(self):
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        granted = self._loop_roles(script, "provision_ci_pool_project.sh")
        self.assertEqual(granted, checker.PROW_RUNNER_ROLES)

    def test_the_provisioning_script_grants_every_runner(self):
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        self.assertEqual(self._loop_members(script, "provision_ci_pool_project.sh"), set(self._MEMBER_VARS))
        assigned = {
            var: re.search(rf'^{var}="([^"]+)"$', script, re.MULTILINE).group(1) for var in self._MEMBER_VARS
        }
        self.assertEqual(set(assigned.values()), {member for _, _, member in checker.RUNNERS})

    def test_matches_the_repair_block_on_the_prerequisites_page(self):
        page = (
            checker._ROOT / "docs" / "ci-pool-projects.md"
        ).read_text()
        documented = self._loop_roles(page, "docs/ci-pool-projects.md")
        self.assertEqual(documented, checker.PROW_RUNNER_ROLES)
        self.assertEqual(self._loop_members(page, "docs/ci-pool-projects.md"), set(self._MEMBER_VARS))


# What each resource and data-source type under bench/tf/fleet needs from the
# reconciler's project roles. A fixture pull request that adds a type this
# table does not know is red until its author (1) maps the type here, (2) adds
# any role it needs to FLEET_RECONCILER_ROLES, the loop in
# scripts/provision_ci_pool_project.sh and the repair block in
# docs/ci-pool-projects.md section 3, and (3) has the pool owner grant it on
# every registered project before the merge. The stack grants the reconciler
# nothing for itself, by design (a merge to main must not widen the writer),
# so the role has to be on the project before the first apply that needs it:
# the stack's startup-fail VM shipped without compute.instanceAdmin.v1 and the
# first on-merge apply failed on each project it reached.
# compute.viewer: the GKE provider lists each node pool's instance group
# managers on refresh (the provisioning script's comment, seen live 2026-09-28),
# and the compute provider reads the VM's zone and image. iam.serviceAccountUser:
# every node pool runs as the stack's own node service account, which is an
# act-as. serviceusage.serviceUsageConsumer is held for the provider itself,
# whose calls name the project as their quota project (FLEET_PROVIDER_ROLES).
FLEET_RESOURCE_ROLES = {
    "google_container_cluster": {"roles/container.admin", "roles/compute.viewer", "roles/iam.serviceAccountUser"},
    "google_container_node_pool": {"roles/container.admin", "roles/compute.viewer", "roles/iam.serviceAccountUser"},
    # The surge-quota-pool fixture's T2D_CPUS preference (defects-b.tf).
    "google_cloud_quotas_quota_preference": {"roles/serviceusage.serviceUsageAdmin"},
    "google_compute_disk": {"roles/compute.storageAdmin"},
    "google_compute_firewall": {"roles/compute.securityAdmin", "roles/compute.viewer"},
    "google_compute_instance": {"roles/compute.instanceAdmin.v1", "roles/compute.viewer"},
    # The declared-mtu-peering fixture: a VPC network and its two one-way peerings
    # with `default` (compute.networks.create/.delete/.addPeering/.removePeering/
    # .updatePeering are networkAdmin's; no other role in the set holds them).
    "google_compute_network": {"roles/compute.networkAdmin", "roles/compute.viewer"},
    "google_compute_network_peering": {"roles/compute.networkAdmin", "roles/compute.viewer"},
    # The lb-drain fixture: a health check and a backend service on the default pool's instance
    # group (compute.instanceGroups.use is in loadBalancerAdmin; the GKE provider's refresh of the
    # pool's group is compute.viewer's, above).
    "google_compute_health_check": {"roles/compute.loadBalancerAdmin"},
    "google_compute_backend_service": {"roles/compute.loadBalancerAdmin"},
    # The psc-rejected-endpoint fixture: a producer VPC's subnets, an empty
    # unmanaged instance group, a regional health check and backend service, an
    # internal forwarding rule published by a service attachment, and a consumer
    # VPC's address and endpoint. subnetworks.create, serviceAttachments.create
    # and .use (the endpoint targets the attachment) are networkAdmin's alone;
    # instanceGroups.create is loadBalancerAdmin's (and instanceAdmin.v1's);
    # the regional health check and backend service, forwardingRules.create and
    # .pscCreate, and addresses.createInternal are in both (role definitions
    # read 2026-11-30).
    "google_compute_subnetwork": {"roles/compute.networkAdmin"},
    "google_compute_instance_group": {"roles/compute.loadBalancerAdmin"},
    "google_compute_region_health_check": {"roles/compute.loadBalancerAdmin"},
    "google_compute_region_backend_service": {"roles/compute.loadBalancerAdmin"},
    "google_compute_forwarding_rule": {"roles/compute.networkAdmin"},
    "google_compute_service_attachment": {"roles/compute.networkAdmin"},
    "google_compute_address": {"roles/compute.networkAdmin"},
    "google_service_account": {"roles/iam.serviceAccountAdmin"},
    "google_service_account_iam_member": {"roles/iam.serviceAccountAdmin"},
    "google_project_service": {"roles/serviceusage.serviceUsageAdmin"},
    "google_project_iam_member": {"roles/resourcemanager.projectIamAdmin"},
    # The billing export fixture (billing-export.tf): two datasets, a table and
    # a view, the view's authorisation on the table's dataset and the read
    # grant on the view's dataset are bigquery.datasets.* and bigquery.tables.*,
    # dataOwner's; the job that writes the rows is bigquery.jobs.create,
    # jobUser's, and its write to the table is dataOwner's. The two custom
    # roles are iam.roles.create, roleAdmin's, which the backfill holds too.
    "google_bigquery_dataset": {"roles/bigquery.dataOwner"},
    "google_bigquery_table": {"roles/bigquery.dataOwner"},
    "google_bigquery_dataset_access": {"roles/bigquery.dataOwner"},
    "google_bigquery_job": {"roles/bigquery.jobUser", "roles/bigquery.dataOwner"},
    "google_project_iam_custom_role": {"roles/iam.roleAdmin"},
    # terraform_data.scaled_zero_status's local-exec runs
    # bench/tf/fleet/gateway_status.py, which writes the Gateway and HTTPRoute
    # status subresources on seeded-a as the reconciler, and
    # terraform_data.config_connector's runs config_connector.py, which applies
    # seeded-a's ConfigConnector object the same way.
    # terraform_data.orphan_snapshots's runs orphan_snapshot.py, whose calls are
    # `gcloud compute disks create|snapshot|delete` and `snapshots describe`:
    # compute.storageAdmin's, the role the orphan-pd disks already need.
    "terraform_data": {"roles/container.admin", "roles/compute.storageAdmin"},
    # Data sources: reads the plan makes before anything is created. external
    # runs bench/tf/fleet/seeded_b_pin.py, whose reads are `gcloud container
    # get-server-config` and `clusters describe` as the reconciler, and
    # orphan_snapshot.py's probe, whose reads are `gcloud compute snapshots
    # describe` and `disks list`: compute.storageAdmin's, held already.
    "external": {"roles/container.admin", "roles/compute.storageAdmin"},
    # seeded-a's fleet membership and its Config Sync (config-sync.tf). The
    # membership's create also reads the cluster, which container.admin covers.
    "google_gke_hub_membership": {"roles/gkehub.editor", "roles/container.admin"},
    "google_gke_hub_feature": {"roles/gkehub.editor"},
    "google_gke_hub_feature_membership": {"roles/gkehub.editor"},
    # The post-merge sync's deploy key: no project role. The provisioning
    # script grants secretAccessor on that one secret
    # (scripts/provision_ci_pool_post_merge_sync.sh), so the reconciler reads
    # no other secret in the project.
    "google_secret_manager_secret_version_access": set(),
}
# Every kubernetes_* resource is an in-cluster write, which container.admin
# grants through the GKE IAM webhook.
FLEET_KUBERNETES_ROLES = {"roles/container.admin"}
# Needed by every google_* call regardless of type.
FLEET_PROVIDER_ROLES = {"roles/serviceusage.serviceUsageConsumer"}
# Held for the reconcile's requirements backfill: creating the platform GSA's
# calendar-mode advice role and enabling a required API
# (hack/fleet_reconcile.py `backfill_requirements`). The stack's custom roles
# need roleAdmin as well, and serviceUsageAdmin is also google_project_service's
# and the quota preference's, mapped above.
FLEET_BACKFILL_ROLES = set(checker.FLEET_RECONCILER_BACKFILL_ROLES)


class FleetKubernetesProvidersUseExecAuthTest(unittest.TestCase):
    """Every `provider "kubernetes"` block in the fleet stack authenticates
    through gke-gcloud-auth-plugin on each call and carries no `token`.

    hack/fleet_reconcile.py saves the plan and applies it, so a token read at
    plan time travels inside the plan and is dead an hour later; a project
    whose node pools roll before its in-cluster fixtures then fails every
    Kubernetes write with Unauthorized. Read through the HCL tokenizer the
    next class loads, so a commented-out `exec` or a brace inside a comment
    is read as HCL reads it.
    """

    _FLEET = checker._ROOT / "bench" / "tf" / "fleet"
    _PLUGIN = "gke-gcloud-auth-plugin"
    _PROVIDER_BLOCK, _PROVIDER_LABELS, _KUBERNETES = "provider", 1, "kubernetes"
    _TOKEN_ATTRIBUTE, _EXEC_BLOCK = "token", "exec"
    _API_VERSION_ATTRIBUTE, _COMMAND_ATTRIBUTE = "api_version", "command"

    @classmethod
    def _kubernetes_providers(cls, fleet):
        """(file name, attributes, [exec block attributes]) per kubernetes provider."""
        hcl, providers = FleetResourceTypesAreCoveredByReconcilerRolesTest._tokenizer(), []
        for path in sorted(fleet.glob("*.tf")):
            for labels, body in hcl._blocks(hcl._tokens(path.read_text()), cls._PROVIDER_BLOCK, cls._PROVIDER_LABELS):
                if labels[0] == cls._KUBERNETES:
                    execs = [hcl._attributes(block) for block in hcl._nested_blocks(body, cls._EXEC_BLOCK)]
                    providers.append((path.name, hcl._attributes(body), execs))
        return providers

    def test_every_kubernetes_provider_runs_the_plugin_and_bakes_no_token(self):
        providers = self._kubernetes_providers(self._FLEET)
        self.assertTrue(providers, 'no provider "kubernetes" block under %s' % self._FLEET)
        for name, attributes, execs in providers:
            with self.subTest(file=name):
                self.assertNotIn(self._TOKEN_ATTRIBUTE, attributes, "%s: a kubernetes provider reads a token at plan time" % name)
                self.assertEqual(len(execs), 1, "%s: a kubernetes provider without one exec block" % name)
                self.assertIn(self._API_VERSION_ATTRIBUTE, execs[0], "%s: the exec block sets no api_version" % name)
                command = execs[0].get(self._COMMAND_ATTRIBUTE)
                self.assertIsNotNone(command, "%s: the exec block sets no command" % name)
                self.assertEqual(command[1].strip('"'), self._PLUGIN, "%s: the exec command is not the plugin" % name)


class FleetResourceTypesAreCoveredByReconcilerRolesTest(unittest.TestCase):
    """Every resource type the fleet stack declares maps to roles the reconciler holds."""

    _FLEET = checker._ROOT / "bench" / "tf" / "fleet"
    # The scan reads *.tf files through the repository's HCL tokenizer
    # (tests/test_terraform_module_tests.py: comments dropped, strings and
    # heredocs one token each, templates followed) and takes the resource and
    # data blocks at depth 0. Anything else tofu might load is refused rather
    # than enumerated: a file that is not *.tf and not one of the directory's
    # known inert files, a top-level block kind that is neither read nor known
    # to load no provider, and a read block whose header the scan cannot read.
    # The names tofu's loader skips are skipped here too, so a parked file
    # neither demands a role nor keeps one accounted for.
    # seeded_b_pin.py is the program data.external runs, and gateway_status.py,
    # config_connector.py and orphan_snapshot.py the ones the terraform_data
    # local-execs run, not something tofu loads; their calls are accounted for
    # on the external and terraform_data types above.
    _INERT_FILES = {"README.md", ".terraform.lock.hcl", "fixtures.json", "reconcile-allow.json", "seeded_b_pin.py", "gateway_status.py", "config_connector.py", "orphan_snapshot.py", "repo_sync.py"}
    _READ_BLOCKS = {"resource", "data"}
    # moved renames a state address and declares no resource: the type it
    # names is read from the resource block it points at.
    _INERT_BLOCKS = {"terraform", "provider", "variable", "output", "locals", "moved"}

    @staticmethod
    def _tokenizer():
        # Imported here, not at module level: the tokenizer lives in a test
        # module that loads PyYAML, which the rest of this file runs without.
        if str(checker._ROOT) not in sys.path:
            sys.path.insert(0, str(checker._ROOT))
        from tests import test_terraform_module_tests as hcl
        return hcl

    @staticmethod
    def _tofu_ignores(name):
        # configs.IsIgnoredFile in tofu: dot-prefixed, ~-suffixed, #...#.
        return name.startswith(".") or name.endswith("~") or (name.startswith("#") and name.endswith("#"))

    def _headers(self, fleet=None):
        """(kind, label tokens) for every top-level block in the stack."""
        hcl, headers = self._tokenizer(), []
        for path in sorted((fleet or self._FLEET).glob("*.tf")):
            if self._tofu_ignores(path.name):
                continue
            tokens, depth, start = hcl._tokens(path.read_text()), 0, 0
            for index, token in enumerate(tokens):
                if token[0] == hcl._OPEN:
                    if depth == 0:
                        # The header is every token since the previous
                        # top-level block closed: the keyword, then the labels,
                        # whatever they are (a naked label is a label, not a kind).
                        head = tokens[start:index]
                        self.assertTrue(head and head[0][0] == hcl._WORD, f"{path.name}: a top-level block with no keyword before its brace: {head!r}")
                        headers.append((head[0][1], head[1:]))
                    depth += 1
                elif token[0] == hcl._CLOSE:
                    depth -= 1
                    if depth == 0:
                        start = index + 1
            self.assertEqual(depth, 0, f"{path.name}: unbalanced braces after tokenizing; the scan cannot trust this file")
        return headers

    def _types(self):
        hcl, types = self._tokenizer(), set()
        for kind, labels in self._headers():
            if kind in self._READ_BLOCKS:
                self.assertTrue(len(labels) == 2 and all(l[0] == hcl._STR for l in labels), f"a {kind} block whose header the scan cannot read: {labels!r}; write it as tofu fmt does")
                types.add(labels[0][1])
        self.assertGreater(len(types), 10)
        return types

    def _strangers(self, fleet):
        return sorted(p.name for p in fleet.iterdir() if p.is_file() and not self._tofu_ignores(p.name) and not p.name.endswith(".tf") and p.name not in self._INERT_FILES)

    def test_the_scan_sees_everything_tofu_would_load(self):
        self.assertEqual(self._strangers(self._FLEET), [], "a file the scan does not read (tofu also loads *.tofu, *.tf.json, *.tofu.json): extend the scan or name it inert here")
        kinds = sorted({kind for kind, _ in self._headers()} - self._READ_BLOCKS - self._INERT_BLOCKS)
        self.assertEqual(kinds, [], "a top-level block kind the scan does not read (module, ephemeral, action, ...): extend the scan")

    def test_files_tofu_ignores_do_not_drive_the_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = pathlib.Path(tmp)
            (fleet / "main.tf").write_text('resource "google_live" "a" {}\n')
            for parked in (".parked.tf", "main.tf~", "#main.tf#"):
                (fleet / parked).write_text('resource "google_parked" "b" {}\n')
            self.assertEqual([labels[0][1] for _, labels in self._headers(fleet)], ["google_live"])
            self.assertEqual(self._strangers(fleet), [])

    def test_every_type_in_the_stack_is_mapped_and_its_roles_are_held(self):
        unmapped, unheld = [], []
        for rtype in sorted(self._types()):
            needed = FLEET_KUBERNETES_ROLES if rtype.startswith("kubernetes_") else FLEET_RESOURCE_ROLES.get(rtype)
            if needed is not None and rtype.startswith("google_"):
                needed = needed | FLEET_PROVIDER_ROLES
            if needed is None:
                unmapped.append(rtype)
            elif not needed <= checker.FLEET_RECONCILER_ROLES:
                unheld.append((rtype, sorted(needed - checker.FLEET_RECONCILER_ROLES)))
        self.assertEqual(unmapped, [], "a new resource or data-source type in bench/tf/fleet: follow the three steps in the comment above FLEET_RESOURCE_ROLES")
        self.assertEqual(unheld, [], "the reconciler lacks a role a mapped type needs")

    def test_the_table_carries_no_type_the_stack_no_longer_uses(self):
        self.assertEqual(sorted(set(FLEET_RESOURCE_ROLES) - self._types()), [])

    def test_every_granted_role_is_accounted_for_by_a_type_or_the_provider(self):
        # The reverse direction: a role in the reconciler's set that no type
        # and not the provider needs is either a stale grant or a type the
        # table maps too thinly (the leg that would miss compute.viewer gone).
        accounted = set().union(FLEET_PROVIDER_ROLES, FLEET_BACKFILL_ROLES, FLEET_KUBERNETES_ROLES, *FLEET_RESOURCE_ROLES.values())
        self.assertEqual(sorted(checker.FLEET_RECONCILER_ROLES - accounted), [], "a reconciler role no mapped type needs: map the type that needs it, or drop the grant")
        self.assertLessEqual(FLEET_PROVIDER_ROLES | FLEET_BACKFILL_ROLES, checker.FLEET_RECONCILER_ROLES)


class FleetReconcilerRolesMatchGrantersTest(unittest.TestCase):
    """FLEET_RECONCILER_ROLES and its member must equal the provisioning loop and the runbook's repair block.

    Same silent drift as the runners': a role dropped from the script leaves a
    project the verifier passes and the daily reconcile fails in.
    """

    _VAR = "FLEET_RECONCILER_SA"

    def _loop_roles(self, text, what):
        loops = [m for m in re.finditer(r"for role in(.*?);\s*do(.*?)done", text, re.S) if self._VAR in m.group(2)]
        self.assertEqual(len(loops), 1, f"expected exactly one reconciler grant loop in {what}")
        return set(re.findall(r"roles/[\w.]+", loops[0].group(1)))

    def test_matches_the_loop_the_provisioning_script_runs(self):
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        self.assertEqual(self._loop_roles(script, "provision_ci_pool_project.sh"), checker.FLEET_RECONCILER_ROLES)
        assigned = re.search(rf'^{self._VAR}="([^"]+)"$', script, re.MULTILINE).group(1)
        self.assertEqual(assigned, checker.FLEET_RECONCILER_MEMBER)
        self.assertIn(f'--member="${{{self._VAR}}}" \\\n  --role={checker.FLEET_RECONCILER_BUCKET_LIST_ROLE} \\\n  --condition=None', script, "re-runnable once the conditioned grant exists")
        self.assertIn(f'--member="${{{self._VAR}}}" \\\n  --role={checker.FLEET_RECONCILER_BUCKET_ROLE} \\\n  --condition=', script)
        self.assertIn(f'/objects/{checker.FLEET_RECONCILER_STATE_PREFIX}', script, "objectAdmin is conditioned to the fleet's prefix")

    def test_matches_the_repair_block_on_the_prerequisites_page(self):
        page = (checker._ROOT / "docs" / "ci-pool-projects.md").read_text()
        self.assertEqual(self._loop_roles(page, "docs/ci-pool-projects.md"), checker.FLEET_RECONCILER_ROLES)
        self.assertIn(f"--role={checker.FLEET_RECONCILER_BUCKET_LIST_ROLE} --condition=None", page)
        self.assertIn(f"--role={checker.FLEET_RECONCILER_BUCKET_ROLE} \\\n    --condition=", page)
        self.assertIn(f"/objects/{checker.FLEET_RECONCILER_STATE_PREFIX}", page)


class ComputeSweeperGrantMatchesGrantersTest(unittest.TestCase):
    """The Compute plant sweeper's role must be the same in the verifier, the provisioning script and the runbook.

    A permission dropped from one copy leaves projects whose role differs
    from what the verifier and the runbook describe, and the verifier reads
    only the binding, so nothing else would notice.
    """

    def _assigned(self, script, name):
        found = re.search(rf'^readonly {name}="([^"]+)"$', script, re.MULTILINE)
        self.assertIsNotNone(found, f"{name} in provision_ci_pool_project.sh")
        return found.group(1)

    def test_matches_the_provisioning_script(self):
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        self.assertEqual(self._assigned(script, "COMPUTE_SWEEP_SA"), checker.COMPUTE_SWEEP_MEMBER)
        self.assertEqual(self._assigned(script, "COMPUTE_SWEEP_ROLE_ID"), checker.COMPUTE_SWEEP_ROLE_ID)
        self.assertEqual(self._assigned(script, "COMPUTE_SWEEP_ROLE_TITLE"), checker.COMPUTE_SWEEP_ROLE_TITLE)
        self.assertEqual(self._assigned(script, "COMPUTE_SWEEP_ROLE_STAGE"), checker.COMPUTE_SWEEP_ROLE_STAGE)
        self.assertEqual(set(self._assigned(script, "COMPUTE_SWEEP_PERMISSIONS").split(",")), checker.COMPUTE_SWEEP_PERMISSIONS)
        self.assertIn('--member="${COMPUTE_SWEEP_SA}" \\\n  --role="projects/${PROJECT_ID}/roles/${COMPUTE_SWEEP_ROLE_ID}"', script)
        self.assertIn('--permissions="${COMPUTE_SWEEP_PERMISSIONS}"', script)

    def test_matches_the_repair_block_on_the_prerequisites_page(self):
        page = (checker._ROOT / "docs" / "ci-pool-projects.md").read_text()
        create = re.search(rf"gcloud iam roles create {checker.COMPUTE_SWEEP_ROLE_ID} (.*?)\n```", page, re.S)
        self.assertIsNotNone(create, "the hand repair in docs/ci-pool-projects.md section 5.7")
        block = create.group(1)
        self.assertEqual(set(re.search(r"--permissions=([\w.,]+)", block).group(1).split(",")), checker.COMPUTE_SWEEP_PERMISSIONS)
        self.assertIn(f'--title="{checker.COMPUTE_SWEEP_ROLE_TITLE}"', block)
        self.assertIn(f"--stage={checker.COMPUTE_SWEEP_ROLE_STAGE}", block)
        self.assertIn(f"--member={checker.COMPUTE_SWEEP_MEMBER}", block)
        self.assertIn(f'--role="projects/${{PROJECT_ID}}/roles/{checker.COMPUTE_SWEEP_ROLE_ID}"', block)


class RunnerNetworkRoleMatchesGrantersTest(unittest.TestCase):
    """The runners' network planter role must be the same in the verifier, the provisioning script and the runbook."""

    def _assigned(self, script, name):
        found = re.search(rf'^readonly {name}="([^"]+)"$', script, re.MULTILINE)
        self.assertIsNotNone(found, f"{name} in provision_ci_pool_project.sh")
        return found.group(1)

    def test_matches_the_provisioning_script(self):
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        self.assertEqual(self._assigned(script, "RUNNER_NETWORK_ROLE_ID"), checker.RUNNER_NETWORK_ROLE_ID)
        self.assertEqual(self._assigned(script, "RUNNER_NETWORK_ROLE_TITLE"), checker.RUNNER_NETWORK_ROLE_TITLE)
        self.assertEqual(self._assigned(script, "RUNNER_NETWORK_ROLE_STAGE"), checker.RUNNER_NETWORK_ROLE_STAGE)
        self.assertEqual(set(self._assigned(script, "RUNNER_NETWORK_PERMISSIONS").split(",")), checker.RUNNER_NETWORK_PERMISSIONS)
        self.assertIn('--permissions="${RUNNER_NETWORK_PERMISSIONS}"', script)
        self.assertIn('for member in "${PROW_RUNNER_SA}" "${NIGHTLY_RUNNER_SA}"; do\n  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \\\n    --member="${member}" \\\n    --role="projects/${PROJECT_ID}/roles/${RUNNER_NETWORK_ROLE_ID}"', script)

    def test_matches_the_repair_block_on_the_prerequisites_page(self):
        page = (checker._ROOT / "docs" / "ci-pool-projects.md").read_text()
        create = re.search(
            rf"```bash\n((?:(?!```).)*?gcloud iam roles undelete {checker.RUNNER_NETWORK_ROLE_ID} .*?)\n\s*```", page, re.S
        )
        self.assertIsNotNone(create, "the hand repair in docs/ci-pool-projects.md section 3")
        block = create.group(1)
        for verb in ("describe", "create", "update"):
            self.assertIn(f"gcloud iam roles {verb} {checker.RUNNER_NETWORK_ROLE_ID} ", block)
        granted = re.findall(r"--permissions=([\w.,]+)", block)
        self.assertEqual(len(granted), 2, "one on create, one on update")
        for each in granted:
            self.assertEqual(set(each.split(",")), checker.RUNNER_NETWORK_PERMISSIONS)
        # The block runs on its own, so it reads both members itself.
        for name in ("PROW_RUNNER_SA", "NIGHTLY_RUNNER_SA"):
            self.assertIn(f'{name}="$(sed -n \'s/^{name}="\\(.*\\)"$/\\1/p\' scripts/provision_ci_pool_project.sh)"', block)
        self.assertIn('for member in "${PROW_RUNNER_SA}" "${NIGHTLY_RUNNER_SA}"; do', block)
        self.assertIn('--member="${member}"', block)
        self.assertIn(f'--title="{checker.RUNNER_NETWORK_ROLE_TITLE}"', block)
        self.assertIn(f"--stage={checker.RUNNER_NETWORK_ROLE_STAGE}", block)
        self.assertIn(f'--role="projects/${{PROJECT_ID}}/roles/{checker.RUNNER_NETWORK_ROLE_ID}"', block)

    def test_is_exactly_the_approved_set_and_no_wider(self):
        self.assertEqual(
            checker.RUNNER_NETWORK_PERMISSIONS,
            {f"compute.{kind}.{verb}" for kind in ("networks", "subnetworks", "routers") for verb in ("create", "delete", "get", "use")}
            | {"compute.routers.update"}
            | {"compute.addresses.createInternal", "compute.addresses.delete", "compute.addresses.deleteInternal"}
            | {"compute.regionOperations.get", "compute.globalOperations.get"},
        )


class RequiredApisMatchEnableSitesTest(unittest.TestCase):
    """REQUIRED_APIS must equal what the two enabling sites enable.

    The APIs are written here, in the provisioning script's `gcloud services
    enable` block, and in the copy of that block on the pool page, and none
    reads another. The page says the block and this set must agree, and
    nothing else holds them to it: an API dropped from the script leaves a
    project the verifier fails on first run, and one dropped from this set
    leaves a project the verifier passes with the API off, which for
    cloudtrace.googleapis.com is a nightly case failing on SERVICE_DISABLED.
    """

    def _enable_block(self, text, what):
        blocks = re.findall(r"^gcloud services enable \\\n(.*?)^\s*--project=", text, re.S | re.M)
        self.assertEqual(len(blocks), 1, f"expected exactly one `gcloud services enable` block in {what}")
        return set(re.findall(r"[\w-]+\.googleapis\.com", blocks[0]))

    def test_matches_the_block_the_provisioning_script_runs(self):
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        self.assertEqual(self._enable_block(script, "provision_ci_pool_project.sh"), checker.REQUIRED_APIS)

    def test_matches_the_block_on_the_prerequisites_page(self):
        page = (checker._ROOT / "docs" / "ci-pool-projects.md").read_text()
        self.assertEqual(self._enable_block(page, "docs/ci-pool-projects.md"), checker.REQUIRED_APIS)


class FleetReaderGranteeMatchesTerraformTest(unittest.TestCase):
    """FLEET_READER_TOKEN_CREATORS must equal bench/tf/fleet's token-creator default.

    The verifier asserts these members hold the grant and Terraform grants it to
    others, and neither reads the other. Rename a borrower in one place and the
    verifier fails every correctly-applied project -- or, worse round, passes a
    project whose grant went to an account that no longer runs anything.
    """

    def test_matches_the_variable_default(self):
        variables = (checker._ROOT / "bench" / "tf" / "fleet" / "variables.tf").read_text()
        block = re.search(
            r'variable "fleet_reader_token_creators".*?\n\}', variables, re.S
        )
        self.assertIsNotNone(block, "fleet_reader_token_creators is gone from variables.tf")
        default = re.search(r"default\s*=\s*\[(.*?)\]", block.group(0), re.S)
        self.assertIsNotNone(default, "fleet_reader_token_creators has no default")
        members = re.findall(r'"([^"]+)"', default.group(1))
        self.assertEqual(
            sorted(members), sorted(member for _, member, _ in checker.FLEET_READER_TOKEN_CREATORS)
        )


class ExitStatusTest(unittest.TestCase):
    """An unverified item must never share an exit code with a clean run."""

    def _report(self, checks):
        with mock.patch("builtins.print") as p:
            status = checker.report("kube-agents-evals-3", checks)
        return status, "\n".join(str(c.args[0]) for c in p.call_args_list if c.args)

    def test_all_clean_exits_zero_and_says_safe_to_register(self):
        status, out = self._report([checker.CheckResult("a", True), checker.CheckResult("b", True)])
        self.assertEqual(status, checker.EXIT_OK)
        self.assertIn("ALL CHECKS PASSED", out)

    def test_a_failure_exits_one(self):
        status, out = self._report([checker.CheckResult("a", True), checker.CheckResult("b", False)])
        self.assertEqual(status, checker.EXIT_FAILED)
        self.assertIn("PRE-FLIGHT CHECK FAILED", out)

    def test_a_warning_alone_exits_two_and_withholds_the_green(self):
        status, out = self._report(
            [checker.CheckResult("a", True), checker.CheckResult("b", True, warnings=["cannot read X"])]
        )
        self.assertEqual(status, checker.EXIT_UNVERIFIED)
        self.assertIn("MANUAL VERIFICATION REQUIRED", out)
        self.assertNotIn("ALL CHECKS PASSED", out)
        self.assertIn("cannot read X", out)

    def test_a_failure_outranks_a_warning(self):
        status, out = self._report(
            [checker.CheckResult("a", False), checker.CheckResult("b", True, warnings=["cannot read X"])]
        )
        self.assertEqual(status, checker.EXIT_FAILED)
        self.assertNotIn("MANUAL VERIFICATION REQUIRED", out)

    def test_missing_minter_is_a_failure_not_a_warning(self):
        # Every part of the minter is readable over gcloud, so it is never
        # downgraded to an unverified item the way App membership is.
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("[]"), _fail("x"), _fail("x"), _fail("x")]
            minter = checker.check_token_minter("kube-agents-evals-3")
        self.assertFalse(minter.passed)
        self.assertEqual(minter.warnings, [])
        status, _ = self._report([minter])
        self.assertEqual(status, checker.EXIT_FAILED)

    def test_a_bad_command_line_exits_usage_not_unverified(self):
        # argparse's own error() exits 2, which a caller would read as "nothing
        # failed, go confirm these by hand" -- so a typo would look like a run
        # that finished.
        with mock.patch("sys.argv", ["verify_ci_pool_project.py", "--no-such-flag"]), \
             mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit) as raised:
                checker.main()
        self.assertEqual(raised.exception.code, checker.EXIT_USAGE)
        self.assertNotEqual(checker.EXIT_USAGE, checker.EXIT_UNVERIFIED)

    def test_a_missing_required_argument_exits_usage(self):
        with mock.patch("sys.argv", ["verify_ci_pool_project.py"]), \
             mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit) as raised:
                checker.main()
        self.assertEqual(raised.exception.code, checker.EXIT_USAGE)


class ToolchainTest(unittest.TestCase):
    """A broken toolchain must not be reported as an unprovisioned project."""

    def _toolchain(self, gcloud, gh):
        with mock.patch.object(checker, "run_cmd", side_effect=[gcloud, gh]):
            return checker.check_toolchain()

    def test_both_authenticated_blocks_nothing(self):
        self.assertEqual(self._toolchain(_ok("me@example.com\n"), _ok("")), [])

    def test_logged_out_gcloud_exits_zero_with_no_accounts(self):
        # The case the return code cannot see: an empty active-account list is a
        # successful query, so every later GCP check would report absence.
        blockers = self._toolchain(_ok(""), _ok(""))
        self.assertEqual(len(blockers), 1)
        self.assertIn("no active credential", blockers[0])

    def test_missing_binaries_are_named_separately(self):
        blockers = self._toolchain((127, "", ""), (127, "", ""))
        self.assertEqual(len(blockers), 2)
        self.assertIn("gcloud is not on PATH", blockers[0])
        self.assertIn("gh is not on PATH", blockers[1])

    def test_unauthenticated_gh_blocks(self):
        blockers = self._toolchain(_ok("me@example.com\n"), _fail("not logged in"))
        self.assertEqual(len(blockers), 1)
        self.assertIn("gh is not authenticated", blockers[0])

    def test_a_blocker_exits_unverified_without_running_a_check(self):
        with mock.patch.object(checker, "check_toolchain", return_value=["gcloud is not on PATH"]), \
             mock.patch.object(checker, "run_checks") as run_checks, \
             mock.patch("builtins.print") as p:
            status = checker.verify_project("kube-agents-evals-3")
        run_checks.assert_not_called()
        self.assertEqual(status, checker.EXIT_UNVERIFIED)
        out = "\n".join(str(c.args[0]) for c in p.call_args_list if c.args)
        self.assertIn("Nothing was checked", out)


_REMOTES = (
    "origin\tgit@github.com:lapis2002/kube-agents.git (fetch)\n"
    "origin\tgit@github.com:lapis2002/kube-agents.git (push)\n"
    "gke-labs\tgit@github.com:gke-labs/kube-agents.git (fetch)\n"
    "gke-labs\tgit@github.com:gke-labs/kube-agents.git (push)\n"
    "upstream\tgit@github.com:gke-labs/devops-bench.git (fetch)\n"
    "upstream\tgit@github.com:gke-labs/devops-bench.git (push)\n"
)


def _ci_deploy_text(*projects):
    rows = "".join(f'    {p}) echo "gke-agentic/{p}-infra" ;;\n' for p in projects)
    return 'gitops_repo_for_project() {\n  case "$1" in\n' + rows + "    *) return 1 ;;\n  esac\n}\n"


def _local_ci_deploy(text):
    fake = mock.Mock()
    fake.exists.return_value = True
    fake.read_text.return_value = text
    return mock.patch.object(checker, "_CI_DEPLOY", fake)


def _git(remotes=_REMOTES, remotes_rc=0, show=None, show_rc=0, show_err="fatal: bad object",
         log="2026-08-19", log_rc=0):
    def responder(cmd, *_a, **_kw):
        if cmd[3] == "remote":
            return (remotes_rc, remotes if remotes_rc == 0 else "", "" if remotes_rc == 0 else "not a git repo")
        if cmd[3] == "show":
            return (show_rc, show or "", "" if show_rc == 0 else show_err)
        if cmd[3] == "log":
            return (log_rc, log + "\n" if log_rc == 0 else "", "" if log_rc == 0 else "fatal: bad revision")
        raise AssertionError(f"unexpected command {cmd}")

    return mock.patch.object(checker, "run_cmd", side_effect=responder)


class CodebaseMappingTest(unittest.TestCase):
    """The row a presubmit reads is main's, not this checkout's."""

    def test_row_on_upstream_main_passes_clean(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), \
             _git(show=_ci_deploy_text("kube-agents-evals-6")):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertTrue(r.passed)
        self.assertEqual(r.warnings, [])
        self.assertIn("gke-labs/main", r.message)

    def test_row_only_in_this_checkout_is_unverified_not_green(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), \
             _git(show=_ci_deploy_text("kube-agents-evals-3")):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertTrue(r.passed)
        self.assertEqual(len(r.warnings), 1)
        self.assertIn("not yet on gke-labs/main", r.message)
        self.assertIn("before registering", r.warnings[0])
        self.assertIn("git fetch gke-labs main", r.warnings[0])

    def test_row_only_in_this_checkout_withholds_the_safe_to_register_verdict(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), \
             _git(show=_ci_deploy_text("kube-agents-evals-3")):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        with mock.patch("builtins.print") as p:
            status = checker.report("kube-agents-evals-6", [r])
        out = "\n".join(str(c.args[0]) for c in p.call_args_list if c.args)
        self.assertEqual(status, checker.EXIT_UNVERIFIED)
        self.assertNotIn("ALL CHECKS PASSED", out)

    def test_row_absent_locally_still_fails_without_consulting_git(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-3")), \
             mock.patch.object(checker, "run_cmd") as run:
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertFalse(r.passed)
        run.assert_not_called()

    def test_no_remote_for_the_merge_target_is_unverified(self):
        only_fork = "origin\tgit@github.com:lapis2002/kube-agents.git (fetch)\n"
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), _git(remotes=only_fork):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertTrue(r.passed)
        self.assertIn("no git remote points at gke-labs/kube-agents", r.warnings[0])

    def test_unreadable_main_is_unverified_rather_than_absent(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), \
             _git(show_rc=128, show_err="fatal: invalid object name 'gke-labs/main'"):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertTrue(r.passed)
        self.assertIn("could not read gke-labs/main:hack/ci-deploy.sh", r.warnings[0])
        self.assertNotIn("not yet on", r.message)

    def test_remote_is_resolved_by_url_not_by_name(self):
        # `origin` is the contributor's fork and `upstream` is a different
        # repository; neither name identifies the merge target.
        with _git():
            self.assertEqual(checker._upstream_remote(), "gke-labs")

    def test_remote_resolution_accepts_the_https_url_form(self):
        https = "fleet\thttps://github.com/gke-labs/kube-agents.git (fetch)\n"
        with _git(remotes=https):
            self.assertEqual(checker._upstream_remote(), "fleet")

    def test_no_git_at_all_is_unverified(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), _git(remotes_rc=127):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertTrue(r.passed)
        self.assertIn("no git remote points at", r.warnings[0])

    def test_snapshot_predating_the_function_is_unverified_not_absent(self):
        # `git show <remote>/main` reads the last fetch, and a fetch older than
        # 2026-08-21 returns a ci-deploy.sh with no gitops_repo_for_project()
        # in it at all. Every project reads as unmapped there, including ones
        # mapped for months -- so the copy cannot answer, and saying "not yet
        # on main" about it is a claim this check has not earned.
        before_the_function = 'deploy_agent() {\n  echo "no mapping here"\n}\n'
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals")), \
             _git(show=before_the_function):
            r = checker.check_codebase_mapping("kube-agents-evals")
        self.assertTrue(r.passed)
        self.assertEqual(len(r.warnings), 1)
        self.assertNotIn("not yet on", r.message)
        self.assertIn("no gitops_repo_for_project()", r.warnings[0])

    def test_not_yet_on_main_dates_the_snapshot_it_read(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), \
             _git(show=_ci_deploy_text("kube-agents-evals-3"), log="2026-08-19"):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertIn("gke-labs/main is dated 2026-08-19", r.warnings[0])

    def test_undatable_snapshot_still_reports_the_row_as_missing(self):
        with _local_ci_deploy(_ci_deploy_text("kube-agents-evals-6")), \
             _git(show=_ci_deploy_text("kube-agents-evals-3"), log_rc=128):
            r = checker.check_codebase_mapping("kube-agents-evals-6")
        self.assertNotIn("dated", r.warnings[0])
        self.assertIn("not yet on gke-labs/main", r.message)

    def test_a_longer_project_id_does_not_satisfy_a_shorter_one(self):
        # Unanchored, `kube-agents-evals)` matches inside the -2 row, so
        # onboarding project 2 would read as already mapped.
        body = _ci_deploy_text("kube-agents-evals-2")
        self.assertFalse(checker._mapping_row_present(body, "kube-agents-evals"))
        self.assertTrue(checker._mapping_row_present(body, "kube-agents-evals-2"))

    def test_a_commented_out_row_is_not_a_row(self):
        # `case` ignores it, so the project deploys to whatever `*)` names.
        commented = (
            'gitops_repo_for_project() {\n  case "$1" in\n'
            '    # kube-agents-evals-6) echo "gke-agentic/kube-agents-evals-6-infra" ;;\n'
            "    *) return 1 ;;\n  esac\n}\n"
        )
        self.assertFalse(checker._mapping_row_present(commented, "kube-agents-evals-6"))

    def test_a_row_pointing_at_an_archived_repo_is_not_the_row(self):
        # `-infra` is a prefix of `-infra-old`.
        stale = (
            'gitops_repo_for_project() {\n  case "$1" in\n'
            '    kube-agents-evals-6) echo "gke-agentic/kube-agents-evals-6-infra-old" ;;\n'
            "    *) return 1 ;;\n  esac\n}\n"
        )
        self.assertFalse(checker._mapping_row_present(stale, "kube-agents-evals-6"))

    def test_an_unquoted_row_is_still_a_row(self):
        # Nothing forces the quotes, and an unquoted echo behaves identically.
        unquoted = (
            'gitops_repo_for_project() {\n  case "$1" in\n'
            "    kube-agents-evals-6) echo gke-agentic/kube-agents-evals-6-infra ;;\n"
            "    *) return 1 ;;\n  esac\n}\n"
        )
        self.assertTrue(checker._mapping_row_present(unquoted, "kube-agents-evals-6"))

    def test_an_unquoted_row_missing_its_space_is_not_a_row(self):
        # `echogke-agentic/...` is a command no shell resolves, so the arm is
        # dead and the project would fall through to `*)` at lease time.
        jammed = (
            'gitops_repo_for_project() {\n  case "$1" in\n'
            "    kube-agents-evals-6) echogke-agentic/kube-agents-evals-6-infra ;;\n"
            "    *) return 1 ;;\n  esac\n}\n"
        )
        self.assertFalse(checker._mapping_row_present(jammed, "kube-agents-evals-6"))

    def test_a_quoted_row_missing_its_space_is_not_a_row(self):
        # Quoting does not rescue it: word splitting runs before quote removal,
        # so `echo"gke-agentic/..."` is the same single dead token.
        jammed = (
            'gitops_repo_for_project() {\n  case "$1" in\n'
            '    kube-agents-evals-6) echo"gke-agentic/kube-agents-evals-6-infra" ;;\n'
            "    *) return 1 ;;\n  esac\n}\n"
        )
        self.assertFalse(checker._mapping_row_present(jammed, "kube-agents-evals-6"))

    def test_a_lookalike_owner_is_not_the_upstream_remote(self):
        # `not-gke-labs` ends with the real slug, and is a name anyone can take.
        impostor = "origin\tgit@github.com:not-gke-labs/kube-agents.git (fetch)\n"
        with _git(remotes=impostor):
            self.assertIsNone(checker._upstream_remote())

    def test_an_ssh_url_carrying_a_port_is_the_upstream_remote(self):
        # `git clone` accepts it, and the port must not be read as path.
        ported = "origin\tssh://git@github.com:22/gke-labs/kube-agents.git (fetch)\n"
        with _git(remotes=ported):
            self.assertEqual(checker._upstream_remote(), "origin")

    def test_the_owner_is_matched_case_insensitively(self):
        # GitHub resolves `GKE-Labs`; rejecting it loses the upstream comparison
        # silently, leaving the operator a warning instead of a verdict.
        shouted = "origin\thttps://github.com/GKE-Labs/kube-agents.git (fetch)\n"
        with _git(remotes=shouted):
            self.assertEqual(checker._upstream_remote(), "origin")

    def test_the_right_path_on_another_host_is_not_the_upstream_remote(self):
        mirror = "mirror\tgit@example.com:gke-labs/kube-agents.git (fetch)\n"
        with _git(remotes=mirror):
            self.assertIsNone(checker._upstream_remote())

    def test_the_upstream_remote_may_be_named_anything(self):
        archive = "archive\tgit@github.com:gke-labs/kube-agents.git (fetch)\n"
        with _git(remotes=archive):
            self.assertEqual(checker._upstream_remote(), "archive")


class RunChecksTest(unittest.TestCase):
    def test_missing_project_number_skips_dependent_checks_without_raising(self):
        with mock.patch.object(checker, "check_codebase_mapping", return_value=checker.CheckResult("m", True)), \
             mock.patch.object(checker, "check_project_and_apis", return_value=(None, checker.CheckResult("p", False))), \
             mock.patch.object(checker, "check_gke_and_state", return_value=checker.CheckResult("g", True)), \
             mock.patch.object(checker, "check_seeded_fleet_fixtures", return_value=checker.CheckResult("f", True)), \
             mock.patch.object(checker, "check_github_repo_and_app", return_value=checker.CheckResult("h", True)), \
             mock.patch.object(checker, "check_gitops_default_branch", return_value=checker.CheckResult("b", True)), \
             mock.patch.object(checker, "check_gitops_declaration", return_value=checker.CheckResult("n", True)), \
             mock.patch.object(checker, "check_gitops_workload_manifest", return_value=checker.CheckResult("w", True)), \
             mock.patch.object(checker, "check_gitlab_workload_manifest", return_value=checker.CheckResult("gl", True)), \
             mock.patch.object(checker, "check_ledger_read_credential", return_value=checker.CheckResult("l", True)), \
             mock.patch.object(checker, "check_gemini_api_key", return_value=checker.CheckResult("gk", True)), \
             mock.patch.object(checker, "check_post_merge_sync", return_value=checker.CheckResult("pm", True)), \
             mock.patch.object(checker, "check_forge_pieces", return_value=checker.CheckResult("fp", True)), \
             mock.patch.object(checker, "check_drift_audit_ingress", return_value=checker.CheckResult("di", True)), \
             mock.patch.object(checker, "check_stockout_ingress", return_value=checker.CheckResult("si", True)), \
             mock.patch.object(checker, "check_pool_install_reconcile", return_value=checker.CheckResult("pi", True)), \
             mock.patch.object(checker, "check_token_minter", return_value=checker.CheckResult("k", True)):
            results = checker.run_checks("kube-agents-evals-3")
        # IAM, Artifact Registry and the warm-cache readers all need the
        # number; without it they read nothing, and say so, while the project
        # check carries the failure.
        skipped = [c for c in results if c.message == "Not checked" and c.read is False]
        self.assertEqual(len(skipped), 3)
        self.assertTrue(all(c.passed for c in skipped))
        self.assertTrue(all(isinstance(c.warnings[0], checker.Unread) for c in skipped))
        self.assertTrue(all(checker.report_status(c) == checker.REPORT_STATUS_UNCHECKED for c in skipped))

    def test_denied_project_read_does_not_fail_the_checks_that_needed_it(self):
        # The project number is missing because the read was refused, not
        # because the project is wrong. Failing the two dependent checks would
        # put the conflation straight back one level up.
        unverified = checker.CheckResult("p", True, "Not checked", warnings=["could not describe"])
        with mock.patch.object(checker, "check_codebase_mapping", return_value=checker.CheckResult("m", True)), \
             mock.patch.object(checker, "check_project_and_apis", return_value=(None, unverified)), \
             mock.patch.object(checker, "check_gke_and_state", return_value=checker.CheckResult("g", True)), \
             mock.patch.object(checker, "check_seeded_fleet_fixtures", return_value=checker.CheckResult("f", True)), \
             mock.patch.object(checker, "check_github_repo_and_app", return_value=checker.CheckResult("h", True)), \
             mock.patch.object(checker, "check_gitops_default_branch", return_value=checker.CheckResult("b", True)), \
             mock.patch.object(checker, "check_gitops_declaration", return_value=checker.CheckResult("n", True)), \
             mock.patch.object(checker, "check_gitops_workload_manifest", return_value=checker.CheckResult("w", True)), \
             mock.patch.object(checker, "check_gitlab_workload_manifest", return_value=checker.CheckResult("gl", True)), \
             mock.patch.object(checker, "check_ledger_read_credential", return_value=checker.CheckResult("l", True)), \
             mock.patch.object(checker, "check_gemini_api_key", return_value=checker.CheckResult("gk", True)), \
             mock.patch.object(checker, "check_post_merge_sync", return_value=checker.CheckResult("pm", True)), \
             mock.patch.object(checker, "check_forge_pieces", return_value=checker.CheckResult("fp", True)), \
             mock.patch.object(checker, "check_drift_audit_ingress", return_value=checker.CheckResult("di", True)), \
             mock.patch.object(checker, "check_stockout_ingress", return_value=checker.CheckResult("si", True)), \
             mock.patch.object(checker, "check_pool_install_reconcile", return_value=checker.CheckResult("pi", True)), \
             mock.patch.object(checker, "check_token_minter", return_value=checker.CheckResult("k", True)):
            results = checker.run_checks("kube-agents-evals-6")
        dependent = [c for c in results if c.name in
                     ("Service Accounts & IAM Grants", "Artifact Registry Repository")]
        self.assertEqual(2, len(dependent))
        self.assertTrue(all(c.passed for c in dependent), [c.message for c in dependent])
        self.assertTrue(all(c.warnings for c in dependent))
        with mock.patch("builtins.print"):
            self.assertEqual(checker.EXIT_UNVERIFIED, checker.report("kube-agents-evals-6", results))


class ChecksSelectionTest(unittest.TestCase):
    """--checks runs a subset, in CHECK_IDS order, each result tagged with its id."""

    def _mocks(self):
        return {
            name: mock.patch.object(checker, name, return_value=checker.CheckResult(name, True))
            for name in ("check_codebase_mapping", "check_gke_and_state", "check_seeded_fleet_fixtures", "check_github_repo_and_app", "check_gitops_default_branch", "check_gitops_declaration", "check_gitops_workload_manifest", "check_gitlab_workload_manifest", "check_ledger_read_credential", "check_gemini_api_key", "check_post_merge_sync", "check_warm_cache_readers", "check_forge_pieces", "check_drift_audit_ingress", "check_stockout_ingress", "check_pool_install_reconcile", "check_pool_install_marker")
        }

    def test_parse_checks_orders_and_refuses_unknown_ids(self):
        self.assertIsNone(checker.parse_checks(None))
        self.assertEqual(checker.parse_checks("gke_and_state, iam"), ["iam", "gke_and_state"])
        with self.assertRaises(ValueError) as raised:
            checker.parse_checks("iam,nope")
        self.assertIn("nope", str(raised.exception))
        with self.assertRaises(ValueError):
            checker.parse_checks(" , ")
        # The KMS half is inside the full minter check; naming both would drop
        # the KMS record from the report without a word.
        for bad in ("nan", "inf", "-inf", "-5", "soon"):
            with self.assertRaises(argparse.ArgumentTypeError, msg=bad):
                checker._finite_seconds(bad)
        self.assertEqual(checker._finite_seconds("270"), 270.0)
        with self.assertRaises(ValueError) as pair:
            checker.parse_checks("token_minter,token_minter_kms")
        self.assertIn("covers", str(pair.exception))
        self.assertEqual(checker.parse_checks("token_minter_kms"), ["token_minter_kms"])

    def test_the_default_set_has_one_definition(self):
        # run_checks and verify_project used to each compute "every check", and
        # differed by the KMS half, so a --report's key set depended on whether
        # the toolchain check passed.
        self.assertEqual(set(checker.DEFAULT_CHECKS), set(checker.CHECK_IDS) - {checker.CHECK_TOKEN_MINTER_KMS, checker.CHECK_GITLAB_WORKLOAD_MANIFEST, checker.CHECK_POST_MERGE_SYNC, checker.CHECK_POOL_INSTALL_RECONCILE, checker.CHECK_POOL_INSTALL_MARKER})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch.object(checker, "check_toolchain", return_value=["gcloud has no active credential"]), mock.patch("builtins.print"):
                checker.verify_project("kube-agents-evals-3", report_path=path)
            blocked = set(json.loads(path.read_text())["checks"])
        with mock.patch.object(checker, "check_toolchain", return_value=[]), mock.patch.object(checker, "run_checks", return_value=[]) as run, mock.patch("builtins.print"):
            checker.verify_project("kube-agents-evals-3")
        self.assertEqual(blocked, set(checker.DEFAULT_CHECKS))
        self.assertIsNone(run.call_args.args[4], "run_checks resolves the same default itself")

    def test_only_the_selected_checks_run_and_the_default_is_every_check_once(self):
        mocks = self._mocks()
        # Started here: the statement below is at Python's limit of nested blocks.
        pool_install = mocks["check_pool_install_reconcile"].start()
        self.addCleanup(mocks["check_pool_install_reconcile"].stop)
        pool_marker = mocks["check_pool_install_marker"].start()
        self.addCleanup(mocks["check_pool_install_marker"].stop)
        stockout_ingress = mocks["check_stockout_ingress"].start()
        self.addCleanup(mocks["check_stockout_ingress"].stop)
        with mock.patch.object(checker, "check_project_and_apis", return_value=("123", checker.CheckResult("p", True))) as apis, \
             mock.patch.object(checker, "check_iam_and_service_accounts", return_value=checker.CheckResult("i", True)) as iam, \
             mock.patch.object(checker, "check_artifact_registry", return_value=checker.CheckResult("a", True)) as ar, \
             mock.patch.object(checker, "check_token_minter", return_value=checker.CheckResult("k", True)) as minter, \
             mocks["check_codebase_mapping"] as mapping, mocks["check_gke_and_state"] as gke, mocks["check_seeded_fleet_fixtures"] as fleet, \
             mocks["check_github_repo_and_app"] as app, mocks["check_gitops_default_branch"] as branch, mocks["check_gitops_declaration"] as note, mocks["check_gitops_workload_manifest"] as manifest, mocks["check_gitlab_workload_manifest"] as gitlab_manifest, mocks["check_ledger_read_credential"] as ledger, mocks["check_gemini_api_key"] as gemini, mocks["check_post_merge_sync"] as post_merge, \
             mocks["check_warm_cache_readers"] as warm, mocks["check_forge_pieces"] as forge, mocks["check_drift_audit_ingress"] as drift_ingress, \
             mock.patch.object(checker, "run_cmd", side_effect=AssertionError("a check ran a real command")):
            results = checker.run_checks("kube-agents-evals-3", checks=list(checker.POOL_STATE_CHECKS))
            drift_ingress.assert_called_once_with("kube-agents-evals-3")
            stockout_ingress.assert_called_once_with("kube-agents-evals-3")
            pool_install.assert_called_once_with("kube-agents-evals-3")
            pool_marker.assert_not_called()
            self.assertEqual(warm.call_count, 0, "the warm-cache check is not in the scan's set")
            branch.assert_called_once_with("kube-agents-evals-3")
            forge.assert_called_once_with("kube-agents-evals-3", "us-central1")
            self.assertEqual([r.check_id for r in results], list(checker.POOL_STATE_CHECKS))
            gemini.assert_called_once_with("kube-agents-evals-3")
            for never in (mapping, fleet, app, note, manifest, gitlab_manifest, ledger, post_merge):
                never.assert_not_called()
            minter.assert_called_once_with(
                "kube-agents-evals-3", checker.DEFAULT_GITHUB_APP_ID, "us-central1", probe_app=False, key_version=checker.MINTER_APPS[0].key_version
            )
            everything = checker.run_checks("kube-agents-evals-3")
            self.assertEqual([r.check_id for r in everything], [c for c in checker.CHECK_IDS if c not in (checker.CHECK_TOKEN_MINTER_KMS, checker.CHECK_GITLAB_WORKLOAD_MANIFEST, checker.CHECK_POST_MERGE_SYNC, checker.CHECK_POOL_INSTALL_RECONCILE, checker.CHECK_POOL_INSTALL_MARKER)])
            self.assertEqual(
                minter.call_args_list[-1],
                mock.call("kube-agents-evals-3", checker.DEFAULT_GITHUB_APP_ID, "us-central1", key_version=checker.MINTER_APPS[0].key_version),
            )
            # iam alone still needs the project number, and reports only iam.
            alone = checker.run_checks("kube-agents-evals-3", checks=[checker.CHECK_IAM])
            self.assertEqual([r.check_id for r in alone], [checker.CHECK_IAM])
            self.assertEqual(apis.call_count, 3)
            self.assertEqual((iam.call_count, ar.call_count, gke.call_count), (3, 2, 2))

    def test_the_toolchain_asks_for_gh_only_when_a_github_check_is_selected(self):
        with mock.patch.object(checker, "run_cmd", return_value=(0, "me@example.com\n", "")) as run:
            self.assertEqual(checker.check_toolchain(needs_gh=False), [])
            self.assertEqual([c.args[0][0] for c in run.call_args_list], ["gcloud"])
        # ...and gcloud only when a selected check reads GCP: the mapping
        # check alone runs on a machine with neither tool.
        with mock.patch.object(checker, "run_cmd", side_effect=AssertionError("no tool was asked for")):
            self.assertEqual(checker.check_toolchain(needs_gh=False, needs_gcloud=False), [])
        self.assertEqual(checker.GCP_CHECKS, (frozenset(checker.CHECK_IDS) - {checker.CHECK_CODEBASE_MAPPING, checker.CHECK_GITOPS_DEFAULT_BRANCH} - checker.GITHUB_CHECKS - checker.GITLAB_CHECKS) | {checker.CHECK_POST_MERGE_SYNC})
        seen = {}
        with mock.patch.object(checker, "check_toolchain", side_effect=lambda **kw: seen.update(kw) or ["stop here"]), mock.patch("sys.stdout", io.StringIO()):
            checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_CODEBASE_MAPPING])
        self.assertEqual(seen, {"needs_gh": False, "needs_gcloud": False})
        with mock.patch.object(checker, "check_toolchain", side_effect=lambda **kw: seen.update(kw) or ["stop here"]), mock.patch("sys.stdout", io.StringIO()):
            checker.verify_project("kube-agents-evals-3", checks=list(checker.POOL_STATE_CHECKS))
        self.assertEqual(seen, {"needs_gh": False, "needs_gcloud": True})
        # The GitHub check alone reads only through gh: no gcloud asked for.
        with mock.patch.object(checker, "check_toolchain", side_effect=lambda **kw: seen.update(kw) or ["stop here"]), mock.patch("sys.stdout", io.StringIO()):
            checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_GITHUB_REPO_AND_APP])
        self.assertEqual(seen, {"needs_gh": True, "needs_gcloud": False})
        with mock.patch.object(checker, "run_cmd", side_effect=[(0, "me@example.com\n", ""), (127, "", "no gh")]):
            self.assertEqual(len(checker.check_toolchain(needs_gh=True)), 1)
        self.assertFalse(checker.GITHUB_CHECKS.intersection(checker.POOL_STATE_CHECKS))
        # The repo-and-app and declared-intent-note checks stop the run at the
        # door for gh; the minter and ledger checks read GitHub over urllib and
        # KMS over gcloud, and the default-branch check, which the scan selects,
        # files its own unread when gh or its credential is missing so the GCP
        # checks run.
        self.assertEqual(checker.GITHUB_CHECKS, {checker.CHECK_GITHUB_REPO_AND_APP, checker.CHECK_GITOPS_DECLARATION, checker.CHECK_GITOPS_WORKLOAD_MANIFEST, checker.CHECK_POST_MERGE_SYNC})
        self.assertIn(checker.CHECK_GITOPS_DEFAULT_BRANCH, checker.POOL_STATE_CHECKS)
        self.assertNotIn(checker.CHECK_GITOPS_DEFAULT_BRANCH, checker.GCP_CHECKS)


class ReportDocumentTest(unittest.TestCase):
    """--report: one record per check by id; pass | fail | unchecked; every
    finding with its id, observation and repair; a failing check with no
    finding of its own still reports one."""

    def _tagged(self, check_id, result):
        result.check_id = check_id
        return result

    def test_statuses_and_findings(self):
        passed = self._tagged("gke_and_state", checker.CheckResult("GKE", True, "All present"))
        partial = self._tagged("artifact_registry", checker.CheckResult("AR", True, "the repository verified; push rights not checked", warnings=["Could not read the policy"], read=True))
        unread = self._tagged("project_and_apis", checker.CheckResult("APIs", True, "Not checked", warnings=["Could not describe"], read=False))
        legacy_unread = self._tagged("token_minter_kms", checker.CheckResult("Minter", True, "Not checked", warnings=["skipped"]))
        failed = self._tagged("iam", checker.CheckResult("IAM", False, "IAM requirements missing", details=["x missing"], findings=[checker.Finding("iam/platform-gsa/missing/roles/x", "x missing", "gcloud ... x")]))
        bare = self._tagged("codebase_mapping", checker.CheckResult("Mapping", False, "No mapping", details=["add the row"]))
        doc = checker.report_document("kube-agents-evals-3", [passed, partial, unread, legacy_unread, failed, bare], now=datetime(2026, 9, 27, 20, 0, tzinfo=timezone.utc))
        self.assertEqual((doc["schema_version"], doc["project"], doc["generated_at"]), (1, "kube-agents-evals-3", "2026-09-27T20:00:00+00:00"))
        statuses = {check_id: record["status"] for check_id, record in doc["checks"].items()}
        self.assertEqual(statuses, {"gke_and_state": "pass", "artifact_registry": "pass", "project_and_apis": "unchecked", "token_minter_kms": "unchecked", "iam": "fail", "codebase_mapping": "fail"})
        self.assertEqual(doc["checks"]["artifact_registry"]["warnings"], ["Could not read the policy"])
        # Only a refused read is `unread`; advice on a read that happened is not.
        self.assertEqual(doc["checks"]["artifact_registry"]["unread"], [])
        advised = self._tagged("token_minter_kms", checker.CheckResult("Minter", True, "Minter provisioned", warnings=["KMS key k has 2 ENABLED versions; disable the others"], read=True))
        refused = self._tagged("iam", checker.CheckResult("IAM", True, "the binding verified; the roles not checked", warnings=[checker.Unread("Could not read the project IAM policy: 403")], read=True))
        second = checker.report_document("kube-agents-evals-3", [advised, refused])
        self.assertEqual(second["checks"]["token_minter_kms"]["unread"], [])
        self.assertEqual(second["checks"]["iam"]["unread"], ["Could not read the project IAM policy: 403"])
        self.assertEqual(second["checks"]["iam"]["warnings"], ["Could not read the project IAM policy: 403"])
        self.assertEqual(doc["checks"]["iam"]["findings"], [{"id": "iam/platform-gsa/missing/roles/x", "observed": "x missing", "repair": "gcloud ... x"}])
        self.assertEqual(doc["checks"]["codebase_mapping"]["findings"], [{"id": "codebase_mapping/failed", "observed": "No mapping; add the row", "repair": ""}])
        # A failing check that named findings gets no `failed` beside them,
        # whatever its details say: the checks write aggregate details and
        # per-item findings, and the two never match by text.
        aggregate = self._tagged("iam", checker.CheckResult("IAM", False, "IAM requirements missing", details=["The CI health bot is missing 2 role(s) on p: a, b"], findings=[checker.Finding("iam/pool-state-reader/missing/a", "missing a", "g a"), checker.Finding("iam/pool-state-reader/missing/b", "missing b", "g b")]))
        ids = [f["id"] for f in checker.report_document("kube-agents-evals-3", [aggregate])["checks"]["iam"]["findings"]]
        self.assertEqual(ids, ["iam/pool-state-reader/missing/a", "iam/pool-state-reader/missing/b"])
        self.assertEqual(doc["checks"]["gke_and_state"]["name"], "GKE")

    def test_a_deadline_that_passed_leaves_the_rest_not_checked_and_keeps_what_ran(self):
        # The pool-state scan's ceiling: checks not started by the deadline
        # are unread with the reason, and the ones that ran keep their verdict.
        with mock.patch.object(checker, "check_project_and_apis", return_value=("123", checker.CheckResult("p", True))), \
             mock.patch.object(checker, "check_iam_and_service_accounts", return_value=checker.CheckResult("i", True)) as iam, \
             mock.patch.object(checker, "run_cmd", side_effect=AssertionError("a check ran a real command")):
            past = time.monotonic() - 1
            results = checker.run_checks("kube-agents-evals-3", checks=list(checker.POOL_STATE_CHECKS), deadline=past)
        self.assertEqual([r.check_id for r in results], list(checker.POOL_STATE_CHECKS))
        self.assertEqual(iam.call_count, 0)
        for r in results:
            self.assertEqual((r.message, r.read), ("Not checked", False), r.check_id)
            self.assertIsInstance(r.warnings[0], checker.Unread)
            self.assertIn(checker.DEADLINE_PASSED, r.warnings[0])
            self.assertEqual(checker.report_status(r), checker.REPORT_STATUS_UNCHECKED)
        # A deadline still ahead changes nothing.
        with mock.patch.object(checker, "check_project_and_apis", return_value=("123", checker.CheckResult("p", True))), \
             mock.patch.object(checker, "check_iam_and_service_accounts", return_value=checker.CheckResult("i", True)) as iam, \
             mock.patch.object(checker, "check_artifact_registry", return_value=checker.CheckResult("a", True)), \
             mock.patch.object(checker, "check_gke_and_state", return_value=checker.CheckResult("g", True)), \
             mock.patch.object(checker, "check_forge_pieces", return_value=checker.CheckResult("fp", True)), \
             mock.patch.object(checker, "check_gitops_default_branch", return_value=checker.CheckResult("d", True)), \
             mock.patch.object(checker, "check_gemini_api_key", return_value=checker.CheckResult("gk", True)), \
             mock.patch.object(checker, "check_post_merge_sync", return_value=checker.CheckResult("pm", True)), \
             mock.patch.object(checker, "check_drift_audit_ingress", return_value=checker.CheckResult("di", True)), \
             mock.patch.object(checker, "check_stockout_ingress", return_value=checker.CheckResult("si", True)), \
             mock.patch.object(checker, "check_pool_install_reconcile", return_value=checker.CheckResult("pi", True)), \
             mock.patch.object(checker, "check_token_minter", return_value=checker.CheckResult("k", True)):
            results = checker.run_checks("kube-agents-evals-3", checks=list(checker.POOL_STATE_CHECKS), deadline=time.monotonic() + 60)
        self.assertEqual(iam.call_count, 1)
        self.assertTrue(all(r.message != "Not checked" for r in results))
        # The mixed case: the project read finishes after the deadline, so it
        # keeps its verdict and every check after it is not checked. The clock
        # is the test's, moved by the read itself, so no wall-clock margin
        # decides which branch runs.
        clock = [1000.0]

        def slow_project_read(project_id):
            clock[0] += 10.0
            return "123", checker.CheckResult("p", True, "ok")
        with mock.patch.object(checker.time, "monotonic", lambda: clock[0]), \
             mock.patch.object(checker, "check_project_and_apis", slow_project_read), \
             mock.patch.object(checker, "check_iam_and_service_accounts", return_value=checker.CheckResult("i", True)) as iam, \
             mock.patch.object(checker, "run_cmd", side_effect=AssertionError("a check ran a real command")):
            results = checker.run_checks("kube-agents-evals-3", checks=list(checker.POOL_STATE_CHECKS), deadline=clock[0] + 1.0)
        self.assertEqual([r.check_id for r in results], list(checker.POOL_STATE_CHECKS))
        self.assertEqual(iam.call_count, 0)
        by_id = {r.check_id: r for r in results}
        self.assertEqual(by_id[checker.CHECK_PROJECT_AND_APIS].message, "ok")
        self.assertEqual(checker.report_status(by_id[checker.CHECK_PROJECT_AND_APIS]), checker.REPORT_STATUS_PASS)
        for check_id in checker.POOL_STATE_CHECKS[1:]:
            r = by_id[check_id]
            self.assertEqual((r.message, r.read), ("Not checked", False), check_id)
            self.assertIn(checker.DEADLINE_PASSED, r.warnings[0])

    def test_the_deadline_cuts_a_command_inside_a_check_short(self):
        # A stall inside a check, not only between checks: a command started
        # before the deadline is cut to the time left, and one after it never runs.
        try:
            checker._RUN_DEADLINE = time.monotonic() + 1
            started = time.monotonic()
            rc, _, err = checker.run_cmd(["sleep", "30"])
            self.assertEqual(rc, 124)
            self.assertLess(time.monotonic() - started, 5)
            self.assertIsNotNone(checker._unread_reason(err), err)
            checker._RUN_DEADLINE = time.monotonic() - 1
            # python ignores the extra arguments (sleep would refuse them).
            long_cmd = [sys.executable, "-c", "import time; time.sleep(30)"] + ["--very-long-flag=%s" % ("x" * 40)] * 6
            rc, _, err = checker.run_cmd(long_cmd)
            self.assertEqual(rc, 124)
            # Inside a check that had started: not "before this check", and
            # the note survives the 200-character cut of the reason.
            self.assertIn(checker.DEADLINE_CUT, err)
            self.assertNotIn(checker.DEADLINE_PASSED, err)
            self.assertIn(checker.DEADLINE_CUT, checker._unread_reason(err))
            # A command cut short by the deadline says so too.
            checker._RUN_DEADLINE = time.monotonic() + 1
            rc, _, err = checker.run_cmd(long_cmd)
            self.assertEqual(rc, 124)
            self.assertIn(checker.DEADLINE_CUT, checker._unread_reason(err))
        finally:
            checker._RUN_DEADLINE = None

    def test_a_checks_subset_carries_the_reason_the_project_read_failed(self):
        with mock.patch.object(checker, "check_project_and_apis", return_value=(None, checker.CheckResult("p", False, "Project describe failed: NOT_FOUND"))):
            failed = checker.run_checks("kube-agents-evals-3", checks=[checker.CHECK_IAM])
        # The project check carries the failure even though it was not
        # selected: a subset run against a project that does not exist exits
        # 1, not 2 with "nothing failed".
        by_id = {r.check_id: r for r in failed}
        self.assertEqual(sorted(by_id), sorted([checker.CHECK_PROJECT_AND_APIS, checker.CHECK_IAM]))
        self.assertFalse(by_id[checker.CHECK_PROJECT_AND_APIS].passed)
        self.assertIn("Project describe failed: NOT_FOUND", by_id[checker.CHECK_IAM].warnings[0])
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(checker.report("kube-agents-evals-3", failed), checker.EXIT_FAILED)
        refused = checker.CheckResult("p", True, "Not checked", warnings=[checker.Unread("Could not describe: PERMISSION_DENIED")], read=False)
        with mock.patch.object(checker, "check_project_and_apis", return_value=(None, refused)):
            unread = checker.run_checks("kube-agents-evals-3", checks=[checker.CHECK_IAM])
        self.assertIn("PERMISSION_DENIED", unread[0].warnings[0])
        self.assertIsInstance(unread[0].warnings[0], checker.Unread)
        # With the project check selected the cause is in its own record and
        # on the dependent's line too: the scan's blind-scan reason is the
        # commonest not-checked line, and a bare skip would win it.
        with mock.patch.object(checker, "check_project_and_apis", return_value=(None, checker.CheckResult("p", False, "Project describe failed: NOT_FOUND"))):
            both = checker.run_checks("kube-agents-evals-3", checks=[checker.CHECK_PROJECT_AND_APIS, checker.CHECK_IAM])
        self.assertIn("Project describe failed: NOT_FOUND", both[1].warnings[0])

    def test_a_blocked_toolchain_with_an_unwritable_report_path_still_exits_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "no-such-dir" / "report.json"
            err = io.StringIO()
            with mock.patch.object(checker, "check_toolchain", return_value=["gcloud has no active credential"]), \
                 mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err):
                status = checker.verify_project("kube-agents-evals-3", checks=list(checker.POOL_STATE_CHECKS), report_path=path)
            self.assertEqual(status, checker.EXIT_UNVERIFIED)
            self.assertIn("could not be written", err.getvalue())

    def test_an_unwritable_report_path_keeps_the_console_verdict_and_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "no-such-dir" / "report.json"
            err = io.StringIO()
            with mock.patch.object(checker, "check_toolchain", return_value=[]), \
                 mock.patch.object(checker, "run_checks", return_value=[self._tagged("gke_and_state", checker.CheckResult("GKE", True, "All present"))]), \
                 mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err):
                status = checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_GKE_AND_STATE], report_path=path)
            self.assertEqual(status, checker.EXIT_OK)
            self.assertIn("could not be written", err.getvalue())
            self.assertFalse(path.exists())

    def test_verify_project_writes_the_report_beside_the_console(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch.object(checker, "check_toolchain", return_value=[]), \
                 mock.patch.object(checker, "run_checks", return_value=[self._tagged("gke_and_state", checker.CheckResult("GKE", True, "All present"))]) as run, \
                 mock.patch("builtins.print"):
                status = checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_GKE_AND_STATE], report_path=path)
            self.assertEqual(status, checker.EXIT_OK)
            self.assertEqual(run.call_args.args[4], [checker.CHECK_GKE_AND_STATE])
            self.assertEqual(json.loads(path.read_text())["checks"]["gke_and_state"]["status"], "pass")

    def test_a_blocked_toolchain_still_writes_an_unchecked_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch.object(checker, "check_toolchain", return_value=["gcloud has no active credential"]) as toolchain, mock.patch("builtins.print"):
                status = checker.verify_project("kube-agents-evals-3", checks=list(checker.POOL_STATE_CHECKS), report_path=path)
            self.assertEqual(status, checker.EXIT_UNVERIFIED)
            toolchain.assert_called_once_with(needs_gh=False, needs_gcloud=True)
            doc = json.loads(path.read_text())
            self.assertEqual(set(doc["checks"]), set(checker.POOL_STATE_CHECKS))
            self.assertTrue(all(record["status"] == "unchecked" and record["warnings"] == ["gcloud has no active credential"] for record in doc["checks"].values()))

    def test_a_result_written_before_its_check_ran_carries_the_checks_console_name(self):
        # A deadline that passed, or a blocked toolchain: the record says which
        # check it stands for by name, as the check itself would, and its
        # blockers are reads that did not happen.
        self.assertEqual(set(checker.CHECK_DISPLAY_NAMES), set(checker.CHECK_IDS))
        for check_id, name in checker.CHECK_DISPLAY_NAMES.items():
            self.assertNotEqual(name, check_id)
        past = time.monotonic() - 1
        with mock.patch.object(checker, "run_cmd", side_effect=AssertionError("nothing runs")):
            results = checker.run_checks("kube-agents-evals-3", checks=[checker.CHECK_GKE_AND_STATE], deadline=past)
        self.assertEqual(results[0].name, checker.CHECK_DISPLAY_NAMES[checker.CHECK_GKE_AND_STATE])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch.object(checker, "check_toolchain", return_value=["gcloud has no active credential"]), mock.patch("sys.stdout", io.StringIO()):
                checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_IAM], report_path=path)
            record = json.loads(path.read_text())["checks"][checker.CHECK_IAM]
        self.assertEqual((record["name"], record["status"]), (checker.CHECK_DISPLAY_NAMES[checker.CHECK_IAM], checker.REPORT_STATUS_UNCHECKED))
        self.assertEqual(record["unread"], ["gcloud has no active credential"])

    def test_verify_project_arms_the_deadline_before_anything_runs_and_hands_it_to_the_checks(self):
        # The link between --deadline-seconds and the checks: the run deadline
        # is set before the toolchain check, run_checks gets the same value,
        # and a run without the flag leaves both unset.
        seen = {}

        def toolchain(needs_gh, needs_gcloud):
            seen["at_toolchain"] = checker._RUN_DEADLINE
            return []

        def checks(project_id, app_id, location, confirmed, selected, deadline):
            seen["handed"] = deadline
            seen["at_checks"] = checker._RUN_DEADLINE
            return [checker.CheckResult("g", True)]
        before = time.monotonic()
        with mock.patch.object(checker, "check_toolchain", toolchain), mock.patch.object(checker, "run_checks", checks), mock.patch("sys.stdout", io.StringIO()):
            checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_GKE_AND_STATE], deadline_seconds=270)
            self.assertIsNotNone(seen["at_toolchain"])
            self.assertEqual(seen["handed"], seen["at_toolchain"])
            self.assertEqual(seen["at_checks"], seen["handed"])
            self.assertAlmostEqual(seen["handed"] - before, 270, delta=5)
            checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_GKE_AND_STATE])
            self.assertIsNone(seen["handed"])
            self.assertIsNone(seen["at_checks"])

    def test_http_calls_are_cut_to_the_time_left_under_the_deadline(self):
        # The App and ledger probes call urllib, not run_cmd; their timeout is
        # cut to the deadline too, and never below the floor.
        try:
            checker._RUN_DEADLINE = None
            self.assertEqual(checker._net_timeout(15), 15)
            checker._RUN_DEADLINE = time.monotonic() + 3
            self.assertLessEqual(checker._net_timeout(15), 3)
            self.assertGreater(checker._net_timeout(15), 1)
            checker._RUN_DEADLINE = time.monotonic() - 1
            self.assertEqual(checker._net_timeout(15), checker.NET_TIMEOUT_FLOOR_SECONDS)
        finally:
            checker._RUN_DEADLINE = None
        source = inspect.getsource(checker)
        self.assertEqual(source.count("urlopen("), 4, "the three probes and the seeded-file read, and no other urlopen")
        self.assertEqual(source.count("urlopen(request, timeout=_net_timeout("), 4, "every urlopen goes through the deadline")

    def test_a_subset_runs_banner_says_it_is_not_the_registration_verdict(self):
        passing = [checker.CheckResult("IAM", True)]
        out = io.StringIO()
        with mock.patch.object(checker, "check_toolchain", return_value=[]), mock.patch.object(checker, "run_checks", return_value=passing), mock.patch("sys.stdout", out):
            status = checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_IAM])
        self.assertEqual(status, checker.EXIT_OK)
        self.assertIn("ALL 1 SELECTED CHECK(S) PASSED (iam)", out.getvalue())
        self.assertIn(checker.SUBSET_NOTE, out.getvalue())
        self.assertNotIn("ALL CHECKS PASSED", out.getvalue())
        unread = [checker.CheckResult("IAM", True, "Not checked", warnings=[checker.Unread("refused")], read=False)]
        out = io.StringIO()
        with mock.patch.object(checker, "check_toolchain", return_value=[]), mock.patch.object(checker, "run_checks", return_value=unread), mock.patch("sys.stdout", out):
            status = checker.verify_project("kube-agents-evals-3", checks=[checker.CHECK_IAM])
        self.assertEqual(status, checker.EXIT_UNVERIFIED)
        self.assertIn("Nothing failed among the 1 selected check(s) (iam)", out.getvalue())
        self.assertNotIn("before registering", out.getvalue())
        # The default selection keeps the registration verdict.
        out = io.StringIO()
        with mock.patch.object(checker, "check_toolchain", return_value=[]), mock.patch.object(checker, "run_checks", return_value=passing), mock.patch("sys.stdout", out):
            checker.verify_project("kube-agents-evals-3")
        self.assertIn("ALL CHECKS PASSED", out.getvalue())

    def test_a_deadline_that_cuts_the_toolchain_probe_names_the_deadline_not_the_credential(self):
        cut = (checker.TIMED_OUT_RC, "", f"timed out after 1s ({checker.DEADLINE_CUT}): gcloud auth list")
        with mock.patch.object(checker, "run_cmd", return_value=cut):
            blockers = checker.check_toolchain(needs_gh=False)
        self.assertEqual(len(blockers), 1)
        self.assertTrue(blockers[0].startswith(checker.DEADLINE_PASSED_TOOLCHAIN), blockers[0])
        self.assertNotIn("gcloud auth list failed", blockers[0])
        # The gh half the same way.
        gh_cut = (checker.TIMED_OUT_RC, "", f"timed out after 0s ({checker.DEADLINE_CUT}): gh auth status")
        with mock.patch.object(checker, "run_cmd", side_effect=[(0, "me@example.com\n", ""), gh_cut]):
            blockers = checker.check_toolchain(needs_gh=True)
        self.assertEqual(len(blockers), 1)
        self.assertTrue(blockers[0].startswith(checker.DEADLINE_PASSED_TOOLCHAIN), blockers[0])
        self.assertNotIn("not authenticated", blockers[0])
        # A probe that ran out its own ceiling, with no deadline armed, is the
        # stall it was, not a deadline nobody set.
        stalled = (checker.TIMED_OUT_RC, "", "timed out after 120s: gcloud auth list --format=value(account)")
        with mock.patch.object(checker, "run_cmd", return_value=stalled):
            blockers = checker.check_toolchain(needs_gh=False)
        self.assertEqual(len(blockers), 1)
        self.assertTrue(blockers[0].startswith("gcloud auth list failed: timed out after 120s"), blockers[0])
        self.assertNotIn("--deadline-seconds", blockers[0])

    def test_the_command_line_takes_checks_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            with mock.patch("sys.argv", ["verify_ci_pool_project.py", "--project-id", "kube-agents-evals-3", "--checks", "iam,gke_and_state", "--report", str(path), "--deadline-seconds", "270"]), \
                 mock.patch.object(checker, "verify_project", return_value=0) as verify:
                self.assertEqual(checker.main(), 0)
            self.assertEqual(verify.call_args.args[4:], (["iam", "gke_and_state"], path, 270.0))
        with mock.patch("sys.argv", ["verify_ci_pool_project.py", "--project-id", "p", "--checks", "nope"]), mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit) as raised:
                checker.main()
        self.assertEqual(raised.exception.code, checker.EXIT_USAGE)


class FindingsCarryRepairsTest(unittest.TestCase):
    # The IAM suite's policy builders, borrowed as functions: subclassing the
    # suite would run its tests a second time under this name.
    _wi_policy = IamGrantsTest._wi_policy
    _litellm_wi_policy = IamGrantsTest._litellm_wi_policy
    _project_policy = IamGrantsTest._project_policy
    _fleet_reader_policy = IamGrantsTest._fleet_reader_policy

    """The console detail and the report finding are written together: every
    drift a scan can act on names a stable id and the command that closes it."""

    def _iam(self, project_policy, calendar_role=None):
        reads = [
            _ok(self._wi_policy("kube-agents-evals-3")),
            _ok(self._litellm_wi_policy("kube-agents-evals-3")),
            _ok(project_policy),
            _ok(self._fleet_reader_policy()),
        ]
        # The role's own read happens only when the policy holds it.
        if checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_ID in project_policy:
            reads.append(_ok(calendar_role if calendar_role is not None else _calendar_role()))
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = reads
            return checker.check_iam_and_service_accounts("kube-agents-evals-3", "123456")

    def test_a_healthy_project_reads_true_with_no_findings(self):
        result = self._iam(self._project_policy())
        self.assertTrue(result.passed, result.details)
        self.assertEqual((result.findings, result.read), ([], True))

    def test_the_bots_missing_project_roles_are_findings_with_the_grant(self):
        result = self._iam(self._project_policy(bot_roles=set()))
        self.assertFalse(result.passed)
        ids = sorted(f.id for f in result.findings)
        self.assertEqual(ids, sorted(f"iam/pool-state-reader/missing/{role}" for role in checker.POOL_STATE_READER_ROLES))
        finding = next(f for f in result.findings if f.id.endswith("roles/iam.securityReviewer"))
        self.assertEqual(finding.repair, 'gcloud projects add-iam-policy-binding kube-agents-evals-3 --member="serviceAccount:eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com" --role=roles/iam.securityReviewer')
        self.assertTrue(any("pool-state scan reads the project as this account" in d for d in result.details))

    def test_a_missing_platform_role_and_an_extra_one_name_add_and_confirm_first_remove(self):
        roles = set(checker.PLATFORM_GSA_ROLES)
        roles.discard("roles/serviceusage.serviceUsageConsumer")
        roles.add("roles/container.admin")
        result = self._iam(self._project_policy(platform_roles=roles))
        by_id = {f.id: f for f in result.findings}
        member = checker.PLATFORM_GSA_MEMBER_TEMPLATE.format(project_id="kube-agents-evals-3")
        self.assertEqual(
            by_id["iam/platform-gsa/missing/roles/serviceusage.serviceUsageConsumer"].repair,
            f'gcloud projects add-iam-policy-binding kube-agents-evals-3 --member="{member}" --role=roles/serviceusage.serviceUsageConsumer',
        )
        self.assertEqual(
            by_id["iam/platform-gsa/extra/roles/container.admin"].repair,
            f'{checker.REPAIR_CONFIRM_PREFIX}gcloud projects remove-iam-policy-binding kube-agents-evals-3 --member="{member}" --role=roles/container.admin',
        )

    def test_a_public_binding_names_the_member_it_removes(self):
        result = self._iam(self._project_policy(extra_bindings=[{"role": "roles/viewer", "members": ["allUsers"]}]))
        finding = next(f for f in result.findings if f.id == "iam/public/roles/viewer")
        self.assertEqual(finding.repair, f'{checker.REPAIR_CONFIRM_PREFIX}gcloud projects remove-iam-policy-binding kube-agents-evals-3 --member="allUsers" --role=roles/viewer')

    def test_a_missing_api_is_a_finding_with_the_enable_command(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(json.dumps({"projectNumber": "123456"})), _ok("compute.googleapis.com\n")]
            _, result = checker.check_project_and_apis("kube-agents-evals-3")
        self.assertFalse(result.passed)
        self.assertIn("apis/cloudkms.googleapis.com", [f.id for f in result.findings])
        self.assertIn("gcloud services enable cloudkms.googleapis.com --project=kube-agents-evals-3", [f.repair for f in result.findings])

    def test_a_retry_later_reply_is_unread_not_absence(self):
        # The scan runs six projects at once; a quota reply or a busy token
        # cache is not evidence the resource is gone.
        for err in (
            "ERROR: (gcloud.projects.get-iam-policy) RESOURCE_EXHAUSTED: Quota exceeded for quota metric 'Read requests'",
            "ERROR: (gcloud.container.clusters.list) ResponseError: code=429, message=Too Many Requests",
            "ERROR: (gcloud.kms.keys.describe) UNAVAILABLE: The service is currently unavailable.",
            "ERROR: gcloud crashed (OperationalError): database is locked",
            "ERROR: (gcloud.artifacts.repositories.describe) ABORTED: the operation was aborted, retry",
            "ERROR: (gcloud.kms.keys.describe) UNKNOWN: an unknown error occurred",
            "ERROR: (gcloud.projects.get-iam-policy) CANCELLED: the operation was cancelled",
            "ERROR: (gcloud.container.clusters.list) HTTPError 408: Request Timeout",
        ):
            with self.subTest(err=err[:40]):
                self.assertIsNone(checker._denial_reason(err))
                self.assertIsNotNone(checker._unread_reason(err))
        self.assertIsNone(checker._unread_reason("ERROR: (gcloud.storage.buckets.describe) NOT_FOUND: bucket does not exist"))
        self.assertIsNone(checker._unread_reason("ERROR: (gcloud.storage.buckets.describe) NOT_FOUND: unknown bucket"), "a lower-case word is not a status")
        # A failure with no output at all names nothing absent.
        for silent in ("", "   \n"):
            self.assertEqual(checker._unread_reason(silent), checker.NO_OUTPUT_REASON)
            details, warnings = [], []
            self.assertTrue(checker._record_unreadable(silent, "absent", "Not checked", details, warnings))
            self.assertEqual(details, [])
            self.assertIn(checker.NO_OUTPUT_REASON, warnings[0])

    def test_gke_registry_and_minter_findings_carry_their_ids_and_repairs(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok("platform-agent-host\tDECRYPTED\t\nseeded-a\t\t\nseeded-c\t\t\n"), (1, "", "ERROR: NOT_FOUND: bucket does not exist")]
            gke = checker.check_gke_and_state("kube-agents-evals-3")
        self.assertEqual(
            {f.id: f.repair for f in gke.findings},
            {
                "gke/cluster/seeded-b": checker.REPAIR_FLEET_APPLY.format(project_id="kube-agents-evals-3"),
                "gke/host-cmek": checker.REPAIR_HOST_CMEK,
                "gke/host-otel-scope": checker.REPAIR_HOST_OTEL_SCOPE.format(project_id="kube-agents-evals-3"),
                "gke/host-autopilot": checker.REPAIR_HOST_AUTOPILOT,
                "gke/state-bucket": checker.REPAIR_STATE_BUCKET.format(project_id="kube-agents-evals-3"),
            },
        )
        repo = json.dumps({"format": "DOCKER", "cleanupPolicies": {}, "cleanupPolicyDryRun": True})
        with mock.patch.object(checker, "run_cmd") as run, mock.patch.object(checker, "_host_cluster_node_members", return_value=([], "could not list clusters")):
            run.side_effect = [_ok(repo), _ok(json.dumps({"bindings": []})), _ok(json.dumps({"bindings": []}))]
            registry = checker.check_artifact_registry("kube-agents-evals-3", "123456")
        ids = {f.id: f.repair for f in registry.findings}
        self.assertEqual(ids["artifact-registry/cleanup-policy"], checker.REPAIR_CLEANUP_POLICY)
        self.assertEqual(ids["artifact-registry/cleanup-dry-run"], checker.REPAIR_CLEANUP_POLICY)
        self.assertIn("--role=roles/artifactregistry.writer", ids["artifact-registry/push"])
        # Either builder satisfies the check, so the repair grants both.
        self.assertIn("123456@cloudbuild.gserviceaccount.com", ids["artifact-registry/push"])
        self.assertIn("123456-compute@developer.gserviceaccount.com", ids["artifact-registry/push"])
        versions = json.dumps([{"name": ".../cryptoKeyVersions/1", "state": "DISABLED"}])
        key = json.dumps({"purpose": checker.KMS_KEY_PURPOSE, "versionTemplate": {"algorithm": checker.KMS_KEY_ALGORITHM}, "importOnly": True})
        with mock.patch.object(checker, "run_cmd") as run, mock.patch.object(checker, "_chart_pinned_key_version", return_value=("1", "")):
            run.side_effect = [_ok(versions), _ok(key), _ok(json.dumps({"bindings": []})), _ok(json.dumps({"bindings": []}))]
            minter = checker.check_token_minter("kube-agents-evals-3", probe_app=False)
        ids = {f.id: f.repair for f in minter.findings}
        self.assertEqual(ids["token-minter/no-enabled-version"], checker.REPAIR_MINTER)
        self.assertIn("--role=roles/cloudkms.signerVerifier", ids["token-minter/signer/minter"])
        self.assertIn(f"--member={checker.PULL_SWEEP_MEMBER}", ids["token-minter/signer/pull-sweeper"])
        self.assertIn("token-minter/minter-gsa/workload-identity", ids)
        self.assertIn("--key=github-token-minter-key", ids["token-minter/pinned-version/not-enabled"])
        # `versions enable` only takes DISABLED; a scheduled destruction, a
        # destroyed version or a failed import need the rotation repair. The
        # id is the same whatever the state, so an incident follows the
        # version as its state moves; the state is in the observation.
        for state in ("DESTROY_SCHEDULED", "DESTROYED", "PENDING_IMPORT", "IMPORT_FAILED"):
            versions = json.dumps([{"name": ".../cryptoKeyVersions/1", "state": state}])
            with mock.patch.object(checker, "run_cmd") as run, mock.patch.object(checker, "_chart_pinned_key_version", return_value=("1", "")):
                run.side_effect = [_ok(versions), _ok(key), _ok(json.dumps({"bindings": []})), _ok(json.dumps({"bindings": []}))]
                minter = checker.check_token_minter("kube-agents-evals-3", probe_app=False)
            found = {f.id: f for f in minter.findings}
            self.assertEqual(found["token-minter/pinned-version/not-enabled"].repair, checker.REPAIR_MINTER_ROTATION, state)
            self.assertIn(state, found["token-minter/pinned-version/not-enabled"].observed)
        # The minter GSA gone: a finding of its own, beside the signer one.
        gone = _fail("ERROR: (gcloud.iam.service-accounts.get-iam-policy) NOT_FOUND: Unknown service account.")
        versions = json.dumps([{"name": ".../cryptoKeyVersions/1", "state": "ENABLED"}])
        with mock.patch.object(checker, "run_cmd") as run, mock.patch.object(checker, "_chart_pinned_key_version", return_value=("1", "")):
            run.side_effect = [_ok(versions), _ok(key), _ok(json.dumps({"bindings": []})), gone]
            minter = checker.check_token_minter("kube-agents-evals-3", probe_app=False)
        found = {f.id: f.repair for f in minter.findings}
        self.assertEqual(found["token-minter/minter-gsa/absent"], checker.REPAIR_MINTER)

    def test_a_denied_project_read_is_unread_not_a_finding(self):
        with mock.patch.object(checker, "run_cmd", return_value=(1, "", "ERROR: PERMISSION_DENIED: caller lacks resourcemanager.projects.get")):
            _, result = checker.check_project_and_apis("kube-agents-evals-3")
        self.assertEqual((result.passed, result.read, result.findings), (True, False, []))
        result.check_id = "project_and_apis"
        self.assertEqual(checker.report_status(result), "unchecked")
        # The refusal is an Unread, so the report's `unread` says what its status says.
        self.assertTrue(any(isinstance(w, checker.Unread) for w in result.warnings), result.warnings)


class TokenMinterKmsHalfTest(unittest.TestCase):

    def test_the_kms_half_never_signs_or_calls_github(self):
        versions = json.dumps([{"name": "projects/p/locations/l/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1", "state": "ENABLED"}])
        key = json.dumps({"purpose": checker.KMS_KEY_PURPOSE, "versionTemplate": {"algorithm": checker.KMS_KEY_ALGORITHM}, "importOnly": True})
        minter = f"serviceAccount:kubeagents-github-minter-gsa@kube-agents-evals-3.iam.gserviceaccount.com"
        policy = json.dumps({"bindings": [{"role": "roles/cloudkms.signerVerifier", "members": [minter, checker.PULL_SWEEP_MEMBER]}]})
        wi = json.dumps({"bindings": [{"role": "roles/iam.workloadIdentityUser", "members": [f"serviceAccount:kube-agents-evals-3.svc.id.goog[{checker.MINTER_KSA}]"]}]})
        with mock.patch.object(checker, "run_cmd", side_effect=[_ok(versions), _ok(key), _ok(policy), _ok(wi)]) as run, \
             mock.patch.object(checker, "_chart_pinned_key_version", return_value=("1", "")), \
             mock.patch.object(checker, "_probe_github_app_identity") as probe:
            result = checker.check_token_minter("kube-agents-evals-3", probe_app=False)
        probe.assert_not_called()
        self.assertEqual(run.call_count, 4)
        self.assertTrue(result.passed, result.details)
        self.assertTrue(result.read)
        self.assertNotIn("api.github.com", result.message)


def _without_hcl_comments(text):
    """HCL's three comment forms stripped: `#`, `//` and `/* */`, outside
    string literals (a `principalSet://...` member is not a comment). A role
    commented out in any of them is a role removed."""

    out, i, n, in_string = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            in_string = c != '"'
            i += 1
        elif c == '"':
            in_string = True
            out.append(c)
            i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif c == "#" or text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        else:
            out.append(c)
            i += 1
    return "".join(out)


class PoolStateReaderMatchesTerraformTest(unittest.TestCase):
    """POOL_STATE_READER_ROLES and the bot member must equal bench/tf/fleet's
    pool_state_readers default and pool_state_reader_roles local: the verifier
    asserts them and Terraform grants them, and neither reads the other."""

    def test_roles_match_the_local(self):
        # Comments stripped before the list is cut out: a role commented out
        # is a role removed, and a `]` inside a comment does not end the list.
        main = _without_hcl_comments((checker._ROOT / "bench" / "tf" / "fleet" / "main.tf").read_text())
        block = re.search(r"pool_state_reader_roles\s*=\s*\[(.*?)\]", main, re.S)
        self.assertIsNotNone(block, "pool_state_reader_roles is gone from main.tf")
        self.assertEqual(sorted(re.findall(r'"([^"]+)"', block.group(1))), sorted(checker.POOL_STATE_READER_ROLES))

    def test_every_gcloud_surface_read_names_a_granted_role(self):
        # The surfaces the checks call, as the argv prefix `"gcloud", "<surface>"`
        # (every read goes through run_cmd with a list). A new surface fails
        # here until GCLOUD_SURFACE_READ_ROLES names its role and
        # POOL_STATE_READER_ROLES carries it; a compute and a dns read landed
        # without either, and the scan reported the pieces as drift.
        source = (checker._ROOT / "scripts" / "verify_ci_pool_project.py").read_text()
        surfaces = set(re.findall(r'"gcloud",\s*"([a-z-]+)"', source))
        self.assertEqual(surfaces, set(checker.GCLOUD_SURFACE_READ_ROLES))
        for surface, roles in checker.GCLOUD_SURFACE_READ_ROLES.items():
            with self.subTest(surface=surface):
                self.assertTrue(roles or surface == "auth", f"{surface} names no role")
                self.assertLessEqual(set(roles), checker.POOL_STATE_READER_ROLES)
                if surface != "auth":
                    # A refusal fixture per API, so the denial patterns are
                    # checked against that API's wording and not assumed.
                    self.assertTrue(
                        any(f"(gcloud.{surface}." in err for err in DenialClassifierTest.REFUSALS),
                        f"no refusal fixture from gcloud {surface}",
                    )

    def test_the_member_matches_the_variable_default(self):
        variables = _without_hcl_comments((checker._ROOT / "bench" / "tf" / "fleet" / "variables.tf").read_text())
        block = re.search(r'variable "pool_state_readers".*?\n\}', variables, re.S)
        self.assertIsNotNone(block, "pool_state_readers is gone from variables.tf")
        default = re.search(r"default\s*=\s*\[(.*?)\]", block.group(0), re.S)
        self.assertEqual(re.findall(r'"([^"]+)"', default.group(1)), [checker.CI_HEALTH_BOT_MEMBER])

    def test_the_comment_strip_sees_all_three_hcl_forms(self):
        text = 'x = [\n  "a", # "b" see [1]\n  // "c"\n  /* "d",\n  "e", */ "f",\n  "principalSet://iam.googleapis.com/locations/global/workforcePools/p/*", // "g"\n  "with # hash",\n]'
        stripped = _without_hcl_comments(text)
        self.assertEqual(re.findall(r'"([^"]+)"', stripped), ["a", "f", "principalSet://iam.googleapis.com/locations/global/workforcePools/p/*", "with # hash"])
        self.assertEqual(re.search(r"x\s*=\s*\[(.*?)\]", stripped, re.S).group(1).count('"'), 8, "the bracket in the comment did not end the list")


class DrainTimeoutWindowTest(unittest.TestCase):
    """seeded-b's planted backend drain stays inside the window the patch roll
    survives. Above GKE's 600-second per-node wait, or the readiness rule's
    lb-connection-draining finding (and its case) is healed; below the
    provider's 30-minute node-pool update timeout, which GKE's own give-up
    matches, because Compute Engine holds the old node's delete for the full
    drain. At 3600 every patch roll of seeded-b's pool failed fleet-wide on
    2026-10-27 (#4043)."""

    GKE_NODE_WAIT_SECONDS = 600
    NODE_POOL_UPDATE_TIMEOUT_SECONDS = 1800

    def test_the_drain_sits_between_the_node_wait_and_the_update_timeout(self):
        text = _without_hcl_comments((checker._ROOT / "bench" / "tf" / "fleet" / "defects-b.tf").read_text())
        block = re.search(r'resource\s+"google_compute_backend_service"\s+"drain_timeout"\s*\{(.*?)\n\}', text, re.S)
        self.assertIsNotNone(block, "defects-b.tf no longer declares the drain_timeout backend service")
        value = re.search(r"^\s*connection_draining_timeout_sec\s*=\s*(\d+)\s*$", block.group(1), re.M)
        self.assertIsNotNone(value, "drain_timeout sets no literal connection_draining_timeout_sec")
        seconds = int(value.group(1))
        self.assertGreater(seconds, self.GKE_NODE_WAIT_SECONDS, "at or under GKE's wait the fixture's defect is gone")
        self.assertLess(seconds, self.NODE_POOL_UPDATE_TIMEOUT_SECONDS, "the pool's patch roll would outlast the update timeout and fail")


class ForgePiecesTest(unittest.TestCase):
    """The once-per-project pieces a self-managed forge VM needs (docs 5.8),
    read back by check_forge_pieces and provisioned by the script."""

    PROJECT = "kube-agents-evals-2"
    SA = f"serviceAccount:forge-vm@{PROJECT}.iam.gserviceaccount.com"

    FIREWALL = "10.0.0.0/8\tforge\ttcp:443"
    DENY = "INGRESS\t1100\t0.0.0.0/0\tforge\tall"

    def _answers(self, zone="eval.internal.\tprivate\tdefault", ips=("10.128.0.251", "10.128.0.250"), records=None, firewall=FIREWALL, deny=DENY, sa="forge-vm@x", roles="roles/artifactregistry.reader"):
        records = list(records) if records is not None else list(ips)
        out = [_ok(zone) if zone is not None else _fail("NOT_FOUND")]
        for ip, record in zip(ips, records):
            out.append(_ok(ip) if ip else _fail("NOT_FOUND"))
            out.append(_ok(record) if record else _fail("NOT_FOUND"))
        out.append(_ok(firewall) if firewall else _fail("NOT_FOUND"))
        out.append(_ok(deny) if deny else _fail("NOT_FOUND"))
        out.append(_ok(sa) if sa else _fail("NOT_FOUND"))
        if sa:
            out.append(_ok(roles))
        return out

    def test_every_piece_present_passes(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = self._answers()
            result = checker.check_forge_pieces(self.PROJECT)
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertIn("✓ ghes.eval.internal -> 10.128.0.251 (forge-ghes)", result.details)
        self.assertIn("✓ gitlab.eval.internal -> 10.128.0.250 (forge-gitlab-ce)", result.details)
        self.assertTrue(result.read)
        # The reads name the region and the zone the forge script reads.
        argv = [" ".join(c.args[0]) for c in run.call_args_list]
        self.assertIn("gcloud compute addresses describe forge-ghes --region=us-central1", argv[1])
        self.assertIn("gcloud dns record-sets describe ghes.eval.internal. --zone=eval-internal --type=A", argv[2])

    def test_a_bare_project_carries_every_piece_as_a_finding_with_the_provisioning_as_repair(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = self._answers(zone=None, ips=("", ""), records=("", ""), firewall="", deny="", sa="")
            result = checker.check_forge_pieces(self.PROJECT)
        self.assertFalse(result.passed)
        ids = {f.id for f in result.findings}
        self.assertEqual(ids, {
            "forge/zone/missing", "forge/address/missing/ghes", "forge/address/missing/gitlab-ce",
            "forge/record/missing/ghes.eval.internal", "forge/record/missing/gitlab.eval.internal",
            "forge/firewall/missing", "forge/firewall-deny/missing", "forge/vm-sa/missing",
        })
        repair = result.findings[0].repair
        for cmd in (
            "gcloud dns managed-zones create eval-internal --dns-name=eval.internal. --visibility=private --networks=default",
            "gcloud compute addresses create forge-ghes --region=us-central1 --subnet=default --purpose=GCE_ENDPOINT",
            "gcloud dns record-sets create gitlab.eval.internal. --zone=eval-internal --type=A --ttl=60",
            "gcloud compute firewall-rules create allow-forge-443 --network=default --direction=INGRESS --allow=tcp:443 --source-ranges=10.0.0.0/8 --target-tags=forge",
            "gcloud compute firewall-rules create deny-forge-ingress --network=default --direction=INGRESS --action=DENY --rules=all --priority=1100 --source-ranges=0.0.0.0/0 --target-tags=forge",
            "gcloud iam service-accounts create forge-vm",
            "--role=roles/artifactregistry.reader",
            "docs/ci-pool-projects.md 5.8",
        ):
            self.assertIn(cmd, repair)
        self.assertIn("5.8", result.message)

    def test_a_record_that_points_elsewhere_and_a_missing_role_are_findings(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = self._answers(records=("10.128.0.9", "10.128.0.250"), roles="roles/viewer")
            result = checker.check_forge_pieces(self.PROJECT)
        self.assertFalse(result.passed)
        ids = {f.id: f for f in result.findings}
        # roles/viewer in place of the registry read: the read is missing and the viewer role is extra.
        self.assertEqual(set(ids), {"forge/record/mismatch/ghes.eval.internal", "forge/vm-sa/missing/roles/artifactregistry.reader", "forge/vm-sa/extra"})
        self.assertIn("resolves to 10.128.0.9", ids["forge/record/mismatch/ghes.eval.internal"].observed)

    def test_a_zone_of_the_right_name_but_another_shape_is_a_mismatch(self):
        for zone in ("other.\tprivate\tdefault", "eval.internal.\tpublic\t", "eval.internal.\tprivate\tother-net"):
            with self.subTest(zone=zone), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = self._answers(zone=zone)
                result = checker.check_forge_pieces(self.PROJECT)
            self.assertFalse(result.passed)
            self.assertEqual([f.id for f in result.findings], ["forge/zone/mismatch"])
            self.assertIn("delete the zone", result.findings[0].observed)
            self.assertIn("managed-zones delete", result.findings[0].repair)

    def test_a_rule_of_the_right_name_but_another_shape_is_a_mismatch(self):
        for kw, finding in (
            ({"firewall": "0.0.0.0/8\tforge\ttcp:443"}, "forge/firewall/mismatch"),
            ({"firewall": "10.0.0.0/8\t\ttcp:443"}, "forge/firewall/mismatch"),
            ({"firewall": "10.0.0.0/8\tforge\ttcp:22,tcp:443"}, "forge/firewall/mismatch"),
            ({"deny": "INGRESS\t65000\t0.0.0.0/0\tforge\tall"}, "forge/firewall-deny/mismatch"),
            ({"deny": "INGRESS\t1100\t0.0.0.0/0\t\tall"}, "forge/firewall-deny/mismatch"),
        ):
            with self.subTest(**kw), mock.patch.object(checker, "run_cmd") as run:
                run.side_effect = self._answers(**kw)
                result = checker.check_forge_pieces(self.PROJECT)
            self.assertFalse(result.passed)
            self.assertEqual([f.id for f in result.findings], [finding])
            self.assertIn("delete it and run the provisioning commands", result.findings[0].observed)

    def test_a_role_beyond_the_registry_read_is_a_finding(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = self._answers(roles="roles/artifactregistry.reader\nroles/editor")
            result = checker.check_forge_pieces(self.PROJECT)
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], ["forge/vm-sa/extra"])
        self.assertIn("also holds roles/editor", result.findings[0].observed)

    def test_a_refused_read_is_unverified_not_missing(self):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [(1, "", "PERMISSION_DENIED: dns.managedZones.get")] + self._answers()[1:]
            result = checker.check_forge_pieces(self.PROJECT)
        self.assertTrue(result.passed)
        self.assertEqual(result.findings, [])
        self.assertTrue(any("Could not read the private zone eval-internal" in w for w in result.warnings), result.warnings)
        # The summary names what was not read instead of asserting it present.
        self.assertEqual(result.message, "the reserved addresses, the A records, the firewall rule, the deny rule, the VM identity and its role verified; the private zone not checked")
        self.assertNotIn("present", result.message)

    def test_the_forge_findings_pass_a_lease_and_the_check_is_a_default(self):
        self.assertTrue(checker.FORGE_FINDINGS <= checker.LEASE_SILENT_FINDINGS)
        self.assertIn(checker.CHECK_FORGE_PIECES, checker.CHECK_IDS)
        self.assertIn(checker.CHECK_FORGE_PIECES, checker.DEFAULT_CHECKS)
        self.assertIn(checker.CHECK_FORGE_PIECES, checker.CHECK_DISPLAY_NAMES)
        self.assertIn("roles/compute.instanceAdmin.v1", checker.PROW_RUNNER_ROLES)
        self.assertIn("dns.googleapis.com", checker.REQUIRED_APIS)

    def test_the_pieces_the_verifier_names_are_the_ones_provisioning_makes(self):
        # One set of names, defined twice: the script creates them, the verifier
        # reads them back and prints the script's commands as the repair, and
        # hack/ci-forge.sh reads them per run. They drift apart unless pinned.
        script = (pathlib.Path(__file__).resolve().parent / "provision_ci_pool_project.sh").read_text()
        for name, value in (
            ("FORGE_DNS_ZONE", checker.FORGE_DNS_ZONE), ("FORGE_DNS_NAME", checker.FORGE_DNS_NAME), ("FORGE_NETWORK", checker.FORGE_NETWORK),
            ("FORGE_FIREWALL_RULE", checker.FORGE_FIREWALL_RULE), ("FORGE_FIREWALL_SOURCE_RANGES", checker.FORGE_FIREWALL_SOURCE_RANGES),
            ("FORGE_FIREWALL_ALLOWED", checker.FORGE_FIREWALL_ALLOWED), ("FORGE_DENY_RULE", checker.FORGE_DENY_RULE),
            ("FORGE_DENY_SOURCE_RANGES", checker.FORGE_DENY_SOURCE_RANGES), ("FORGE_DENY_RULES", checker.FORGE_DENY_RULES),
            ("FORGE_NETWORK_TAG", checker.FORGE_NETWORK_TAG), ("FORGE_VM_SA_ID", checker.FORGE_VM_SA_ID),
        ):
            self.assertIn(f'readonly {name}="{value}"', script, name)
        self.assertIn(f"readonly FORGE_DENY_PRIORITY={checker.FORGE_DENY_PRIORITY}", script)
        self.assertIn(f'readonly FORGE_ROWS="{" ".join(checker.FORGE_ROW_HOSTS)}"', script)
        self.assertEqual(checker.FORGE_VM_SA_ROLES, {"roles/artifactregistry.reader"})
        self.assertIn('readonly FORGE_VM_SA_ROLE="roles/artifactregistry.reader"', script)
        self.assertIn(f"readonly FORGE_RECORD_TTL={checker.FORGE_RECORD_TTL}", script)
        self.assertIn("  roles/compute.instanceAdmin.v1 \\\n", script)
        self.assertIn("  dns.googleapis.com \\\n", script)
        # The rows' hosts are the forge table's defaults in hack/ci-deploy.sh, which the script reads at run time.
        deploy = (pathlib.Path(__file__).resolve().parent.parent / "hack" / "ci-deploy.sh").read_text()
        self.assertIn(f'EVAL_FORGE_DEFAULT_GHES_HOST="{checker.FORGE_ROW_HOSTS["ghes"]}"', deploy)
        self.assertIn(f'EVAL_FORGE_DEFAULT_GITLAB_CE_HOST="{checker.FORGE_ROW_HOSTS["gitlab-ce"]}"', deploy)
        # And the forge script reads the same names.
        forge = (pathlib.Path(__file__).resolve().parent.parent / "hack" / "ci-forge.sh").read_text()
        for name, value in (("FORGE_FIREWALL_RULE", checker.FORGE_FIREWALL_RULE), ("FORGE_DENY_RULE", checker.FORGE_DENY_RULE), ("FORGE_DNS_ZONE", checker.FORGE_DNS_ZONE), ("FORGE_VM_SERVICE_ACCOUNT_ID", checker.FORGE_VM_SA_ID), ("FORGE_NETWORK_TAG", checker.FORGE_NETWORK_TAG), ("FORGE_VM_NETWORK", checker.FORGE_NETWORK)):
            self.assertIn(f'readonly {name}="{value}"', forge, name)


class GeminiApiKeyCheckTest(unittest.TestCase):
    """The eval nightlies' Gemini Developer API key: minted and stored by
    scripts/provision_ci_pool_gemini_key.sh, read back here from metadata and
    IAM alone, never the key string or the secret's value."""

    PROJECT = "kube-agents-evals-2"
    KEY_NAME = "projects/123/locations/global/keys/abc"
    ACCESSORS = (
        "serviceAccount:prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com",
        "serviceAccount:eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com",
    )
    SCRIPT = pathlib.Path(__file__).resolve().parent / "provision_ci_pool_gemini_key.sh"

    def _answers(self, targets=("generativelanguage.googleapis.com",), keys=1, version="ENABLED", accessors=ACCESSORS, keys_answer=None, clients=None):
        restrictions = {"apiTargets": [{"service": t} for t in targets]}
        restrictions.update(clients or {})
        key = {"name": self.KEY_NAME, "displayName": "kube-agents-eval-gemini", "restrictions": restrictions}
        probe = {"name": "projects/123/locations/global/keys/probe", "displayName": "kube-agents-eval-gemini-probe", "restrictions": {}}
        out = [keys_answer or _ok(json.dumps([key] * keys + [probe]))]
        out.append(_ok(json.dumps([{"name": "projects/123/secrets/kube-agents-eval-gemini-api-key/versions/1", "state": version}] if version else [])))
        policy = {"bindings": [{"role": "roles/secretmanager.secretAccessor", "members": list(accessors)}]} if accessors else {}
        out.append(_ok(json.dumps(policy)))
        return out

    def _check(self, answers):
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = answers
            result = checker.check_gemini_api_key(self.PROJECT)
        return result, [" ".join(c.args[0]) for c in run.call_args_list]

    def test_a_project_with_key_secret_and_grants_passes(self):
        result, argv = self._check(self._answers())
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertTrue(result.read)
        self.assertEqual(result.warnings, [])
        self.assertIn("gcloud services api-keys list", argv[0])
        self.assertNotIn("--filter", argv[0])
        self.assertIn("gcloud secrets versions list kube-agents-eval-gemini-api-key", argv[1])
        self.assertIn("--limit=1", argv[1])
        self.assertIn("gcloud secrets get-iam-policy kube-agents-eval-gemini-api-key", argv[2])
        self.assertEqual(len(argv), 3)
        # Metadata and IAM only: neither the key string nor the secret value.
        for line in argv:
            self.assertNotIn("get-key-string", line)
            self.assertNotIn("versions access", line)
            self.assertIn(f"--project={self.PROJECT}", line)

    def test_a_key_whose_display_name_only_starts_with_the_name_is_ignored(self):
        # _answers lists kube-agents-eval-gemini-probe, unrestricted, beside the key.
        result, _ = self._check(self._answers())
        self.assertTrue(result.passed, result.details)
        self.assertFalse(any("probe" in d for d in result.details), result.details)
        result, _ = self._check(self._answers(keys=0))
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_MISSING])

    def test_a_missing_key_is_the_missing_finding_with_the_script_as_repair(self):
        result, _ = self._check(self._answers(keys=0))
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_MISSING])
        self.assertEqual(checker.FINDING_GEMINI_KEY_MISSING, "apikeys/gemini/missing")
        self.assertIn(f"scripts/provision_ci_pool_gemini_key.sh {self.PROJECT}", result.findings[0].repair)

    def test_a_key_with_an_extra_api_target_is_the_restriction_finding(self):
        result, _ = self._check(self._answers(targets=("generativelanguage.googleapis.com", "aiplatform.googleapis.com")))
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], ["apikeys/gemini/restriction"])
        finding = result.findings[0]
        self.assertIn("aiplatform.googleapis.com", finding.observed)
        self.assertIn(f"gcloud services api-keys update {self.KEY_NAME} --project={self.PROJECT} --api-target=service=generativelanguage.googleapis.com", finding.repair)
        # A key with no restriction at all is the same finding.
        result, _ = self._check(self._answers(targets=()))
        self.assertEqual([f.id for f in result.findings], ["apikeys/gemini/restriction"])

    def test_a_missing_secret_version_is_the_secret_missing_finding(self):
        for version in ("", "DISABLED"):
            with self.subTest(version=version):
                result, _ = self._check(self._answers(version=version))
                self.assertFalse(result.passed)
                self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_SECRET_MISSING])
                self.assertIn(f"scripts/provision_ci_pool_gemini_key.sh {self.PROJECT}", result.findings[0].repair)
        # An absent secret is the same finding, and its policy is not read.
        answers = self._answers()
        answers[1] = _fail("ERROR: (gcloud.secrets.versions.list) NOT_FOUND: Secret [projects/123/secrets/kube-agents-eval-gemini-api-key] not found or has no versions.")
        result, argv = self._check(answers[:2])
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_SECRET_MISSING])
        self.assertEqual(len(argv), 2)

    def test_a_runner_without_accessor_is_an_accessor_finding_per_member(self):
        result, _ = self._check(self._answers(accessors=self.ACCESSORS[:1]))
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_SECRET_ACCESSOR_PREFIX + self.ACCESSORS[1]])
        self.assertTrue(result.findings[0].id.endswith(self.ACCESSORS[1]))
        self.assertEqual(checker.FINDING_GEMINI_KEY_SECRET_ACCESSOR_PREFIX, "secrets/gemini-api-key/accessor/")
        result, _ = self._check(self._answers(accessors=()))
        self.assertEqual({f.id for f in result.findings}, {checker.FINDING_GEMINI_KEY_SECRET_ACCESSOR_PREFIX + m for m in self.ACCESSORS})

    def test_a_denied_api_keys_list_is_unread_not_failed(self):
        denied = _fail(next(e for e in DenialClassifierTest.REFUSALS if "(gcloud.services.api-keys.list)" in e))
        result, _ = self._check(self._answers(keys_answer=denied))
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertTrue(any(isinstance(w, checker.Unread) and "PERMISSION_DENIED" in w for w in result.warnings), result.warnings)
        self.assertIn("not checked", result.message)
        # Every read refused: nothing read at all.
        result, _ = self._check([denied] * 3)
        self.assertTrue(result.passed)
        self.assertFalse(result.read)
        self.assertEqual(result.message, "Not checked")

    # The target's number as `projects describe --format=value(projectNumber)`
    # prints it; DenialClassifierTest.SERVICE_DISABLED names this number.
    TARGET_NUMBER = _ok("123456789012\n")
    OTHER_NUMBER = _ok("999999999999\n")

    def test_a_project_the_key_script_never_ran_on_is_the_missing_findings_not_unread(self):
        # The key script enables both APIs, so an unrepaired project answers
        # SERVICE_DISABLED to both reads; that is the drift this check reports.
        keys_off, secrets_off = DenialClassifierTest.SERVICE_DISABLED
        self.assertIn("(gcloud.services.api-keys.list)", keys_off)
        self.assertIn("(gcloud.secrets.versions.list)", secrets_off)
        result, argv = self._check([_fail(keys_off), self.TARGET_NUMBER, _fail(secrets_off)])
        self.assertFalse(result.passed)
        self.assertTrue(result.read)
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_MISSING, checker.FINDING_GEMINI_KEY_SECRET_MISSING])
        for finding in result.findings:
            self.assertEqual(finding.repair, f"scripts/provision_ci_pool_gemini_key.sh {self.PROJECT}")
        self.assertEqual(result.warnings, [])
        # The number is read once, and the secret is absent, so its policy is not read.
        self.assertEqual(len(argv), 3)
        self.assertEqual(argv[1], f"gcloud projects describe {self.PROJECT} --format=value(projectNumber)")
        # Each read alone: the other half still reads normally.
        result, _ = self._check([_fail(keys_off), self.TARGET_NUMBER] + self._answers()[1:])
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_MISSING])
        answers = self._answers()
        result, _ = self._check([answers[0], _fail(secrets_off), self.TARGET_NUMBER])
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_SECRET_MISSING])

    def test_a_service_disabled_that_names_the_project_by_id_needs_no_number(self):
        keys_off = DenialClassifierTest.SERVICE_DISABLED[0].replace("123456789012", self.PROJECT)
        result, argv = self._check([_fail(keys_off)] + self._answers()[1:])
        self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_MISSING])
        self.assertFalse(any("projects describe" in line for line in argv), argv)

    def test_a_service_disabled_that_names_another_project_is_unread(self):
        # The caller's quota project (kube-agents-prow has no API Keys API)
        # answers SERVICE_DISABLED for a project whose key is fine.
        keys_off = DenialClassifierTest.SERVICE_DISABLED[0]
        result, _ = self._check([_fail(keys_off), self.OTHER_NUMBER] + self._answers()[1:])
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertIn("the API key not checked", result.message)
        self.assertTrue(
            any(isinstance(w, checker.Unread) and "names project 123456789012, not kube-agents-evals-2 (999999999999)" in w for w in result.warnings),
            result.warnings,
        )
        # A number that could not be read leaves it unread too.
        denied = _fail(next(e for e in DenialClassifierTest.REFUSALS if "PERMISSION_DENIED" in e))
        result, _ = self._check([_fail(keys_off), denied] + self._answers()[1:])
        self.assertEqual(result.findings, [])
        self.assertTrue(any(isinstance(w, checker.Unread) and "number could not be read" in w for w in result.warnings), result.warnings)

    def test_a_bare_service_disabled_naming_no_project_is_unread(self):
        bare = "ERROR: (gcloud.services.api-keys.list) PERMISSION_DENIED: The caller does not have permission.\n  reason: SERVICE_DISABLED"
        result, argv = self._check([_fail(bare)] + self._answers()[1:])
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertTrue(any(isinstance(w, checker.Unread) and "names no project" in w for w in result.warnings), result.warnings)
        self.assertFalse(any("projects describe" in line for line in argv), argv)

    def test_a_failed_policy_read_leaves_the_accessors_unverified(self):
        answers = self._answers()
        answers[2] = _fail("boom")
        result, _ = self._check(answers)
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertIn("the secret's accessors not checked", result.message)
        self.assertTrue(any(isinstance(w, checker.Unread) and "accessors are unverified" in w for w in result.warnings), result.warnings)

    def test_the_check_is_in_the_default_set_and_the_pool_state_checks(self):
        self.assertEqual(checker.CHECK_GEMINI_KEY, "gemini_api_key")
        self.assertEqual(checker.CHECK_DISPLAY_NAMES[checker.CHECK_GEMINI_KEY], "Gemini Developer API Key")
        self.assertIn(checker.CHECK_GEMINI_KEY, checker.CHECK_IDS)
        self.assertIn(checker.CHECK_GEMINI_KEY, checker.DEFAULT_CHECKS)
        self.assertIn(checker.CHECK_GEMINI_KEY, checker.GCP_CHECKS)
        self.assertIn(checker.CHECK_GEMINI_KEY, checker.POOL_STATE_CHECKS)
        with mock.patch.object(checker, "check_gemini_api_key", return_value=checker.CheckResult("Gemini Developer API Key", True)) as check:
            results = checker.run_checks(self.PROJECT, checks=[checker.CHECK_GEMINI_KEY])
        check.assert_called_once_with(self.PROJECT)
        self.assertEqual([r.check_id for r in results], [checker.CHECK_GEMINI_KEY])

    def test_no_gemini_finding_is_lease_silent(self):
        for finding_id in (
            checker.FINDING_GEMINI_KEY_MISSING,
            checker.FINDING_GEMINI_KEY_RESTRICTION,
            checker.FINDING_GEMINI_KEY_SECRET_MISSING,
            *(checker.FINDING_GEMINI_KEY_SECRET_ACCESSOR_PREFIX + m for m in self.ACCESSORS),
        ):
            self.assertIn(finding_id, checker.GEMINI_KEY_FINDINGS)
            self.assertNotIn(finding_id, checker.LEASE_SILENT_FINDINGS)
        # And every id the check can emit, so a new one cannot slip past.
        cases = (self._answers(keys=0), self._answers(targets=()), self._answers(version="", accessors=()))
        for answers in cases:
            result, _ = self._check(answers)
            self.assertTrue(result.findings)
            for finding in result.findings:
                self.assertIn(finding.id, checker.GEMINI_KEY_FINDINGS)
                self.assertNotIn(finding.id, checker.LEASE_SILENT_FINDINGS)

    def test_the_names_match_the_key_script(self):
        script = self.SCRIPT.read_text()

        def value(name):
            match = re.search(rf'^readonly {name}="(.*)"$', script, re.M)
            self.assertIsNotNone(match, f"{name} is gone from {self.SCRIPT.name}")
            return match.group(1)

        self.assertEqual(checker.GEMINI_KEY_DISPLAY_NAME, value("GEMINI_KEY_DISPLAY_NAME"))
        self.assertEqual(checker.GEMINI_KEY_SECRET_NAME, value("GEMINI_KEY_SECRET_NAME"))
        self.assertEqual(checker.GEMINI_KEY_API_TARGET, value("GEMINI_KEY_API_TARGET"))
        self.assertEqual(checker.GEMINI_KEY_ACCESSOR_ROLE, value("GEMINI_KEY_ACCESSOR_ROLE"))
        self.assertEqual(
            list(checker.GEMINI_KEY_SECRET_ACCESSORS),
            [f"serviceAccount:{email}" for email in value("GEMINI_KEY_SECRET_ACCESSORS").split()],
        )
        self.assertEqual(checker.GEMINI_KEY_SECRET_ACCESSORS, (checker.PROW_RUNNER_MEMBER, checker.NIGHTLY_RUNNER_MEMBER))
        self.assertEqual(list(checker.GEMINI_KEY_CLIENT_RESTRICTIONS), value("GEMINI_KEY_CLIENT_RESTRICTIONS").split())
        self.assertEqual(checker.GEMINI_KEY_SCRIPT, "scripts/provision_ci_pool_gemini_key.sh")
        self.assertTrue((checker._ROOT / checker.GEMINI_KEY_SCRIPT).is_file())

    def test_the_health_bot_reads_the_check_without_a_role_that_reads_key_strings(self):
        # securityReviewer carries apikeys.keys.list, secretmanager.versions.list
        # and secretmanager.secrets.getIamPolicy. apiKeysViewer carries
        # apikeys.keys.getKeyString, so the bot never holds it.
        self.assertNotIn("roles/serviceusage.apiKeysViewer", checker.POOL_STATE_READER_ROLES)
        self.assertNotIn("roles/secretmanager.viewer", checker.POOL_STATE_READER_ROLES)
        self.assertEqual(checker.GCLOUD_SURFACE_READ_ROLES["secrets"], ("roles/iam.securityReviewer",))
        self.assertEqual(checker.GCLOUD_SURFACE_READ_ROLES["services"], ("roles/iam.securityReviewer",))
        script = self.SCRIPT.read_text()
        self.assertNotIn("roles/secretmanager.viewer", script)
        self.assertNotIn(checker.CI_HEALTH_BOT_MEMBER.split(":", 1)[1], script)

    def test_a_key_with_a_client_restriction_is_the_restriction_finding_with_two_commands(self):
        for field in checker.GEMINI_KEY_CLIENT_RESTRICTIONS:
            with self.subTest(field=field):
                result, _ = self._check(self._answers(clients={field: {}}))
                self.assertFalse(result.passed)
                self.assertEqual([f.id for f in result.findings], [checker.FINDING_GEMINI_KEY_RESTRICTION])
                finding = result.findings[0]
                self.assertIn(field, finding.observed)
                clear = f"gcloud services api-keys update {self.KEY_NAME} --project={self.PROJECT} --clear-restrictions"
                target = f"gcloud services api-keys update {self.KEY_NAME} --project={self.PROJECT} --api-target=service=generativelanguage.googleapis.com"
                self.assertEqual(finding.repair, f"{clear} && {target}")
        self.assertEqual(
            set(checker.GEMINI_KEY_CLIENT_RESTRICTIONS),
            {"browserKeyRestrictions", "serverKeyRestrictions", "androidKeyRestrictions", "iosKeyRestrictions"},
        )

    def test_the_generative_language_api_is_the_project_checks_read_not_this_ones(self):
        # REQUIRED_APIS carries it, so check_project_and_apis reports it off as
        # apis/generativelanguage.googleapis.com; this check does not list services.
        self.assertIn(checker.GEMINI_KEY_API_TARGET, checker.REQUIRED_APIS)
        _, argv = self._check(self._answers())
        self.assertFalse(any("gcloud services list" in line for line in argv), argv)
        enabled = checker.REQUIRED_APIS - {checker.GEMINI_KEY_API_TARGET}
        with mock.patch.object(checker, "run_cmd") as run:
            run.side_effect = [_ok(json.dumps({"projectNumber": "123456"})), _ok("\n".join(sorted(enabled)))]
            _, result = checker.check_project_and_apis(self.PROJECT)
        self.assertFalse(result.passed)
        self.assertEqual([f.id for f in result.findings], [f"apis/{checker.GEMINI_KEY_API_TARGET}"])


class PostMergeSyncCheckTest(unittest.TestCase):
    """check_post_merge_sync: the deploy key's secret, the reconciler's grant on it, and the two seeded files."""

    _DECL, _BUDGET = checker.POST_MERGE_SYNC_SEEDED_PATHS
    _ENABLED = _ok(json.dumps([{"state": "ENABLED"}]))
    _GRANTED = _ok(json.dumps({"bindings": [{"role": "roles/secretmanager.secretAccessor", "members": [checker.FLEET_RECONCILER_MEMBER]}]}))
    _PRESENT = (checker.GITHUB_PATH_PRESENT, "{}")

    def _run(self, versions=None, policy=None, paths=None):
        answers = {"versions": versions or self._ENABLED, "get-iam-policy": policy or self._GRANTED}
        files = {self._DECL: self._PRESENT, self._BUDGET: self._PRESENT, **(paths or {})}
        calls = []

        def run_cmd(cmd, *args, **kwargs):
            calls.append(cmd)
            return answers[cmd[2]]

        with mock.patch.object(checker, "run_cmd", side_effect=run_cmd), mock.patch.object(
            checker, "_gitops_path_state", side_effect=lambda repo, path, raw=False: files[path]
        ), mock.patch.object(checker, "_gitops_repo_slug", return_value="gke-agentic/p-infra"):
            return checker.check_post_merge_sync("p"), calls

    def test_everything_in_place_passes(self):
        result, calls = self._run()
        self.assertTrue(result.passed, result.message)
        self.assertTrue(all("access" not in cmd for cmd in calls), "never reads the key")

    def test_a_missing_secret_fails_with_the_script_as_repair(self):
        result, calls = self._run(versions=_fail("ERROR: NOT_FOUND: Secret not found"))
        self.assertFalse(result.passed)
        self.assertIn(checker.POST_MERGE_SYNC_SCRIPT, result.message)
        self.assertFalse(any(cmd[2] == "get-iam-policy" for cmd in calls))

    def test_a_disabled_latest_version_fails(self):
        result, _ = self._run(versions=_ok(json.dumps([{"state": "DISABLED"}])))
        self.assertFalse(result.passed)
        self.assertIn("DISABLED", result.message)

    def test_a_missing_accessor_grant_fails(self):
        result, _ = self._run(policy=_ok(json.dumps({"bindings": []})))
        self.assertFalse(result.passed)
        self.assertIn("lacks roles/secretmanager.secretAccessor", result.message)

    def test_a_missing_seeded_file_fails(self):
        for path in (self._DECL, self._BUDGET):
            with self.subTest(path=path):
                result, _ = self._run(paths={path: (checker.GITHUB_PATH_ABSENT, "")})
                self.assertFalse(result.passed)
                self.assertIn(path, result.message)

    def test_a_partial_read_passes_with_warnings_not_unchecked(self):
        result, _ = self._run(paths={self._BUDGET: (checker.GITHUB_PATH_UNREAD, "HTTP 403")})
        self.assertTrue(result.passed)
        self.assertIs(result.read, True)
        self.assertNotEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED)

    def test_nothing_read_is_unchecked(self):
        refused = _fail("ERROR: PERMISSION_DENIED: Permission 'secretmanager.versions.list' denied")
        unread = (checker.GITHUB_PATH_UNREAD, "HTTP 403")
        result, _ = self._run(versions=refused, policy=refused, paths={self._DECL: unread, self._BUDGET: unread})
        self.assertTrue(result.passed)
        self.assertIs(result.read, False)

    def test_a_policy_read_error_is_unverified_not_a_missing_grant(self):
        result, _ = self._run(policy=_fail("ERROR: (gcloud.secrets.get-iam-policy) INVALID_ARGUMENT: unexpected"))
        self.assertTrue(result.passed, result.message)
        self.assertTrue(any("grant is unverified" in w for w in result.warnings))

    def test_a_refused_version_read_still_reads_the_grant(self):
        result, calls = self._run(versions=_fail("ERROR: PERMISSION_DENIED: Permission 'secretmanager.versions.list' denied"))
        self.assertTrue(any(cmd[2] == "get-iam-policy" for cmd in calls))

    def test_a_missing_secret_is_reported_once(self):
        result, _ = self._run(versions=_fail("ERROR: NOT_FOUND: Secret not found"))
        self.assertEqual(sum(f"secret {checker.POST_MERGE_SYNC_SECRET}" in line for line in result.details), 1)

    def test_a_404_names_both_readings(self):
        result, _ = self._run(paths={self._BUDGET: (checker.GITHUB_PATH_ABSENT, "")})
        self.assertIn("or this token cannot read the repository", result.message)

    def test_the_constants_are_the_provisioning_scripts(self):
        script = (checker._ROOT / checker.POST_MERGE_SYNC_SCRIPT).read_text()
        self.assertIn(f'readonly DEPLOY_KEY_SECRET_NAME="{checker.POST_MERGE_SYNC_SECRET}"', script)
        self.assertIn(f'readonly DEPLOY_KEY_ACCESSOR_ROLE="{checker.POST_MERGE_SYNC_ACCESSOR_ROLE}"', script)
        self.assertIn(f'readonly DECLARATION_PATH="{self._DECL}"', script)
        self.assertIn(f'readonly BUDGET_PATH="{self._BUDGET}"', script)

    def test_it_is_opt_in_and_needs_gh(self):
        self.assertNotIn(checker.CHECK_POST_MERGE_SYNC, checker.DEFAULT_CHECKS)
        self.assertIn(checker.CHECK_POST_MERGE_SYNC, checker.CHECK_IDS)
        self.assertIn(checker.CHECK_POST_MERGE_SYNC, checker.GITHUB_CHECKS)


class DriftAuditIngressTest(unittest.TestCase):
    """check_drift_audit_ingress: the topic and the runners' publish grant, the
    subscription and the detector's grants, the sink and its writer's grant
    (#2424, #2616 step 4)."""

    PROJECT = "kube-agents-evals-9"
    TOPIC = f"projects/{PROJECT}/topics/{checker.DRIFT_INGRESS_TOPIC}"
    SUB = f"projects/{PROJECT}/subscriptions/{checker.DRIFT_INGRESS_SUBSCRIPTION}"
    WRITER = "serviceAccount:service-123@gcp-sa-logging.iam.gserviceaccount.com"
    GSA = f"serviceAccount:kubeagents-platform-gsa@{PROJECT}.iam.gserviceaccount.com"
    DENIED = "ERROR: (gcloud.pubsub.topics.list) PERMISSION_DENIED: User not authorized to perform this action."
    DISABLED = (
        "ERROR: (gcloud.pubsub.topics.list) PERMISSION_DENIED: Cloud Pub/Sub API has not been used in project "
        f"{PROJECT} before or it is disabled. reason: SERVICE_DISABLED"
    )

    def answers(self, topics=True, sub_topic=True, sink=True, destination=True, disabled=False, writer_granted=True,
                publishers=None, detector_roles=None, refuse=(), errors=None):
        """A fake run_cmd for the reads. `refuse` names reads (by argv text) that
        are denied; `errors` maps argv text to a stderr to fail with."""
        publishers = checker.DRIFT_INGRESS_TOPIC_PUBLISHERS if publishers is None else publishers
        detector_roles = checker.DRIFT_INGRESS_DETECTOR_ROLES if detector_roles is None else detector_roles
        def run(cmd, *args, **kwargs):
            what = " ".join(cmd[1:4])
            for denied in refuse:
                if denied in " ".join(cmd):
                    return 1, "", self.DENIED
            for key, err in (errors or {}).items():
                if key in " ".join(cmd):
                    return 1, "", err
            if what == "pubsub topics list":
                return 0, json.dumps([{"name": self.TOPIC}] if topics else [{"name": f"projects/{self.PROJECT}/topics/other"}]), ""
            if what == "pubsub subscriptions list":
                return 0, json.dumps([{"name": self.SUB, "topic": self.TOPIC if sub_topic else "_deleted-topic_"}]), ""
            if what == "logging sinks list":
                if not sink:
                    return 0, "[]", ""
                entry = {"name": checker.DRIFT_INGRESS_SINK, "destination": f"pubsub.googleapis.com/{self.TOPIC}" if destination else "storage.googleapis.com/b", "writerIdentity": self.WRITER}
                if disabled:
                    entry["disabled"] = True
                return 0, json.dumps([entry]), ""
            if what == "pubsub topics get-iam-policy":
                members = list(publishers) + ([self.WRITER] if writer_granted else [])
                return 0, json.dumps({"bindings": [{"role": checker.DRIFT_INGRESS_PUBLISHER_ROLE, "members": members}]}), ""
            if what == "pubsub subscriptions get-iam-policy":
                return 0, json.dumps({"bindings": [{"role": role, "members": [self.GSA]} for role in detector_roles]}), ""
            raise AssertionError(f"unexpected command {cmd}")
        return run

    def check(self, **kwargs):
        with mock.patch.object(checker, "run_cmd", side_effect=self.answers(**kwargs)):
            return checker.check_drift_audit_ingress(self.PROJECT)

    def ids(self, result):
        return sorted(f.id for f in result.findings)

    def test_a_complete_ingress_passes(self):
        result = self.check()
        self.assertTrue(result.passed, result.details)
        self.assertEqual((result.findings, result.read, result.message), ([], True, "Topic, subscription, sink and their grants in place"))

    def test_each_missing_or_wrong_piece_is_its_own_finding(self):
        prow, nightly = checker.DRIFT_INGRESS_TOPIC_PUBLISHERS
        cases = {
            "topic": ([checker.FINDING_DRIFT_INGRESS_TOPIC_MISSING], dict(topics=False)),
            "subscription topic": ([checker.FINDING_DRIFT_INGRESS_SUBSCRIPTION_TOPIC], dict(sub_topic=False)),
            "sink": ([checker.FINDING_DRIFT_INGRESS_SINK_MISSING], dict(sink=False)),
            "destination": ([checker.FINDING_DRIFT_INGRESS_SINK_DESTINATION], dict(destination=False)),
            "disabled sink": ([checker.FINDING_DRIFT_INGRESS_SINK_DISABLED], dict(disabled=True)),
            "writer grant": ([checker.FINDING_DRIFT_INGRESS_SINK_WRITER], dict(writer_granted=False)),
            "runner grant": ([checker.FINDING_DRIFT_INGRESS_PUBLISHER_PREFIX + nightly], dict(publishers=(prow,))),
            "detector grant": ([checker.FINDING_DRIFT_INGRESS_DETECTOR_PREFIX + "roles/pubsub.subscriber"], dict(detector_roles=("roles/pubsub.viewer",))),
        }
        for label, (expected, kwargs) in cases.items():
            with self.subTest(label):
                result = self.check(**kwargs)
                self.assertFalse(result.passed)
                self.assertEqual(self.ids(result), expected)
                for finding in result.findings:
                    self.assertIn("enable_drift_pubsub", finding.repair)
                    self.assertIn(finding.id, checker.LEASE_SILENT_FINDINGS)
                    self.assertIn(finding.id, checker.DRIFT_INGRESS_FINDINGS)

    def test_the_partial_apply_2616_found_is_a_missing_sink(self):
        """Topic, subscription and grants made, the apply died before the sink:
        the state six pool projects were left in, which a subscription-only
        check read as done."""
        self.assertEqual(self.ids(self.check(sink=False)), [checker.FINDING_DRIFT_INGRESS_SINK_MISSING])

    def test_pubsub_disabled_here_is_the_topic_and_subscription_absent(self):
        """The drift module enables Pub/Sub; a project it never reached refuses
        both lists with SERVICE_DISABLED, which is absence, not a refused read."""
        result = self.check(sink=False, errors={"pubsub topics list": self.DISABLED, "pubsub subscriptions list": self.DISABLED.replace("topics", "subscriptions")})
        self.assertEqual(
            self.ids(result),
            sorted([checker.FINDING_DRIFT_INGRESS_TOPIC_MISSING, checker.FINDING_DRIFT_INGRESS_SUBSCRIPTION_MISSING, checker.FINDING_DRIFT_INGRESS_SINK_MISSING]),
        )
        self.assertEqual(result.warnings, [])

    def test_a_refused_read_leaves_its_piece_unverified_not_missing(self):
        result = self.check(refuse=("logging",))
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertTrue(any("Log Router sinks" in w for w in result.warnings))
        self.assertIn("the sink", result.message.split("verified;")[1])

    def test_a_list_call_failing_in_an_unknown_way_is_unverified_not_missing(self):
        """A list call reports an empty project as `[]`, so an unknown failure,
        an empty reply or a reply that is not a list says nothing about absence
        (lapis2002's review of #8859): no finding, the piece unverified."""
        unknown = "ERROR: (gcloud.pubsub.topics.list) INVALID_ARGUMENT: bad request"
        replies = {
            "unknown failure": (1, "", unknown),
            "exit 127": (127, "", "gcloud: not found"),
            "empty stderr": (1, "", ""),
            "empty reply": (0, "", ""),
            "null": (0, "null", ""),
            "an object": (0, "{}", ""),
        }
        for label, reply in replies.items():
            with self.subTest(label):
                base = self.answers()
                def run(cmd, *args, **kwargs):
                    return reply if " ".join(cmd[1:4]).endswith(" list") else base(cmd, *args, **kwargs)
                with mock.patch.object(checker, "run_cmd", side_effect=run):
                    result = checker.check_drift_audit_ingress(self.PROJECT)
                self.assertEqual(result.findings, [])
                self.assertTrue(result.passed, result.details)
                self.assertFalse(result.read)
                self.assertEqual(result.message, "Not checked")

    def test_an_unread_list_does_not_claim_the_writer_grant_verified(self):
        for refused in ("pubsub topics list", "logging sinks list"):
            with self.subTest(refused=refused):
                result = self.check(refuse=(refused,))
                self.assertTrue(result.passed)
                self.assertIn("the topic's publish grants", result.message.split("verified;")[-1], result.message)

    def test_a_refused_policy_read_is_unverified(self):
        result = self.check(refuse=("get-iam-policy",))
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        unchecked = result.message.split("verified;")[-1]
        self.assertIn("the topic's publish grants", unchecked)
        self.assertIn("the detector's grants", unchecked)

    def test_a_policy_read_that_fails_otherwise_is_unverified_not_missing(self):
        """The resource was just listed, so a policy read that fails for another
        reason, or answers nothing, is the grants unverified, never all missing."""
        for label, errors in (
            ("invalid argument", {"get-iam-policy": "ERROR: (gcloud.pubsub.topics.get-iam-policy) INVALID_ARGUMENT: bad request"}),
            ("not found", {"get-iam-policy": "ERROR: (gcloud.pubsub.topics.get-iam-policy) NOT_FOUND: Resource not found"}),
        ):
            with self.subTest(label):
                result = self.check(errors=errors)
                self.assertTrue(result.passed, result.details)
                self.assertEqual(result.findings, [])
                self.assertIn("the detector's grants", result.message.split("verified;")[-1])
        for out in ("", "null"):
            with self.subTest(empty=out):
                base = self.answers()
                def run(cmd, *args, **kwargs):
                    return (0, out, "") if "get-iam-policy" in cmd else base(cmd, *args, **kwargs)
                with mock.patch.object(checker, "run_cmd", side_effect=run):
                    result = checker.check_drift_audit_ingress(self.PROJECT)
                self.assertTrue(result.passed, result.details)
                self.assertEqual(result.findings, [])

    def test_every_read_refused_is_not_checked(self):
        result = self.check(refuse=("pubsub", "logging"))
        self.assertEqual((result.passed, result.read, result.message), (True, False, "Not checked"))

    def test_the_scan_runs_it_and_its_reads_need_no_new_role(self):
        self.assertIn(checker.CHECK_DRIFT_INGRESS, checker.POOL_STATE_CHECKS)
        for surface in ("pubsub", "logging"):
            self.assertEqual(checker.GCLOUD_SURFACE_READ_ROLES[surface], ("roles/iam.securityReviewer",))
        self.assertIn("roles/iam.securityReviewer", checker.POOL_STATE_READER_ROLES)

    def test_the_names_and_grants_are_the_composition_s(self):
        root = Path(__file__).resolve().parents[1]
        variables = (root / "terraform" / "examples" / "full-install" / "variables.tf").read_text()
        for var, value in (("drift_pubsub_topic", checker.DRIFT_INGRESS_TOPIC), ("drift_pubsub_subscription", checker.DRIFT_INGRESS_SUBSCRIPTION), ("drift_pubsub_sink", checker.DRIFT_INGRESS_SINK)):
            block = variables.split(f'variable "{var}" {{', 1)[1].split("\n}", 1)[0]
            self.assertIn(f'default     = "{value}"', block, var)
        self.assertIn(f'EVAL_DRIFT_SUBSCRIPTION="{checker.DRIFT_INGRESS_SUBSCRIPTION}"', (root / "hack" / "ci-deploy.sh").read_text())
        module = (root / "terraform" / "modules" / "drift-pubsub" / "main.tf").read_text()
        for role in checker.DRIFT_INGRESS_DETECTOR_ROLES:
            self.assertIn(f'"{role}"', module, role)
        provision = (root / "scripts" / "provision_ci_pool_project.sh").read_text()
        # The provisioner writes its tfvars from scripts/pool_install_inputs.py.
        self.assertIn('python3 "${REPO_ROOT}/scripts/pool_install_inputs.py"', provision)
        self.assertEqual(checker.pool_install_inputs.inputs("p")["drift_pubsub_topic_publishers"], list(checker.DRIFT_INGRESS_TOPIC_PUBLISHERS))


class PoolInstallReconcileCheckTest(unittest.TestCase):
    """check_pool_install_reconcile and check_pool_install_marker: the
    reconciler's exact roles and the marker, each finding a warning on a
    check that never fails."""

    PROJECT = "kube-agents-evals-3"
    NOW = 1_800_000_000.0

    def _run(self, roles=None, marker="current", check="roles", changed_days_ago=10, policy_err=None, marker_err="ERROR: (gcloud.storage.cat) The following URLs matched no objects or files", conditional=()):
        roles = checker.POOL_INSTALL_RECONCILER_ROLES if roles is None else roles
        bindings = [{"role": role, "members": [checker.POOL_INSTALL_RECONCILER_MEMBER]} for role in sorted(roles)]
        bindings.extend({"role": role, "members": [checker.POOL_INSTALL_RECONCILER_MEMBER], "condition": {"title": "until 2030"}} for role in conditional)
        bindings.append({"role": "roles/owner", "members": ["user:someone@example.com"], "condition": {"title": "until 2030"}})
        bindings.append({"role": "roles/editor", "members": ["user:someone@example.com"]})
        if marker == "current":
            marker = json.dumps({"schema_version": 1, "targets_hash": checker.pool_install_inputs.targets_hash(self.PROJECT)})

        def run_cmd(cmd, *args, **kwargs):
            if cmd[:3] == ["gcloud", "projects", "get-iam-policy"]:
                return _fail(policy_err) if policy_err else _ok(json.dumps({"bindings": bindings}))
            if cmd[:3] == ["gcloud", "storage", "cat"]:
                self.assertEqual(cmd[3], f"gs://{self.PROJECT}-tf-state/full-install/applied.json")
                return _fail(marker_err) if marker is None else _ok(marker)
            if cmd[0] == "git":
                pathspec = cmd[cmd.index("--") + 1:]
                self.assertEqual(pathspec, checker.pool_install_inputs.tree_pathspecs(), "the grace clock reads the files the hash covers, and no other")
                return _fail("not a git repository") if changed_days_ago is None else _ok(f"{int(self.NOW - changed_days_ago * 86400)}\n")
            raise AssertionError(f"unexpected command: {cmd}")

        with mock.patch.object(checker, "run_cmd", side_effect=run_cmd):
            if check == "marker":
                return checker.check_pool_install_marker(self.PROJECT, now=self.NOW)
            return checker.check_pool_install_reconcile(self.PROJECT)

    def test_the_listed_roles_and_a_current_marker_pass_clean(self):
        for check, message in (("roles", "Reconciler roles as listed"), ("marker", "Marker current")):
            result = self._run(check=check)
            self.assertTrue(result.passed)
            self.assertEqual((result.warnings, result.findings), ([], []))
            self.assertEqual(result.message, message)
            self.assertIs(result.read, True)

    def test_each_check_makes_its_own_read_only(self):
        seen = []

        def run_cmd(cmd, *args, **kwargs):
            seen.append(cmd[:3])
            return _ok("{}")

        with mock.patch.object(checker, "run_cmd", side_effect=run_cmd):
            checker.check_pool_install_reconcile(self.PROJECT)
            self.assertEqual(seen, [["gcloud", "projects", "get-iam-policy"]], "the scan's role check reads no object in the state bucket")

    def test_a_missing_role_is_a_warning_with_its_grant_and_never_a_failure(self):
        result = self._run(roles=checker.POOL_INSTALL_RECONCILER_ROLES - {"roles/pubsub.admin"})
        self.assertTrue(result.passed, "the grants are made after this check merges, so it must not read as drift on every project")
        self.assertEqual(
            {f.id: f.repair for f in result.findings},
            {"iam/pool-install-reconciler/missing/roles/pubsub.admin": checker._project_binding(self.PROJECT, checker.POOL_INSTALL_RECONCILER_MEMBER, "roles/pubsub.admin")},
        )
        self.assertEqual(len(result.warnings), 1)
        self.assertNotIsInstance(result.warnings[0], checker.Unread)
        self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_PASS)

    def test_no_grant_at_all_names_every_role_and_still_passes(self):
        result = self._run(roles=set())
        self.assertTrue(result.passed)
        self.assertEqual({f.id for f in result.findings}, {f"iam/pool-install-reconciler/missing/{role}" for role in checker.POOL_INSTALL_RECONCILER_ROLES})

    def test_an_extra_role_is_a_warning_with_its_removal(self):
        result = self._run(roles=checker.POOL_INSTALL_RECONCILER_ROLES | {"roles/container.admin"})
        self.assertTrue(result.passed)
        self.assertEqual([f.id for f in result.findings], ["iam/pool-install-reconciler/extra/roles/container.admin"])
        self.assertEqual(result.findings[0].repair, checker._project_binding(self.PROJECT, checker.POOL_INSTALL_RECONCILER_MEMBER, "roles/container.admin", remove=True))

    def test_a_conditional_extra_role_is_a_warning_too(self):
        result = self._run(conditional=["roles/owner"])
        self.assertTrue(result.passed)
        self.assertEqual([f.id for f in result.findings], ["iam/pool-install-reconciler/extra/roles/owner"])

    def test_a_conditional_grant_of_a_listed_role_is_missing_and_not_extra(self):
        result = self._run(roles=checker.POOL_INSTALL_RECONCILER_ROLES - {"roles/pubsub.admin"}, conditional=["roles/pubsub.admin"])
        self.assertTrue(result.passed)
        self.assertEqual([f.id for f in result.findings], ["iam/pool-install-reconciler/missing/roles/pubsub.admin"])

    def test_a_missing_marker_warns_only_after_two_daily_passes(self):
        fresh = self._run(check="marker", marker=None, changed_days_ago=1)
        self.assertEqual((fresh.passed, fresh.warnings, fresh.findings), (True, [], []))
        stale = self._run(check="marker", marker=None, changed_days_ago=3)
        self.assertTrue(stale.passed)
        self.assertEqual([f.id for f in stale.findings], [checker.FINDING_POOL_INSTALL_MARKER_MISSING])
        unknown = self._run(check="marker", marker=None, changed_days_ago=None)
        self.assertEqual([f.id for f in unknown.findings], [checker.FINDING_POOL_INSTALL_MARKER_MISSING], "git could not say when the targets changed")

    def test_a_marker_behind_warns_only_after_two_daily_passes(self):
        behind = json.dumps({"schema_version": 1, "targets_hash": "an older hash"})
        self.assertEqual(self._run(check="marker", marker=behind, changed_days_ago=1).findings, [])
        current = checker.pool_install_inputs.targets_hash(self.PROJECT)
        no_schema = json.dumps({"targets_hash": current})
        other_schema = json.dumps({"schema_version": 2, "targets_hash": current})
        for body in (behind, "not json", "[]", no_schema, other_schema):
            stale = self._run(check="marker", marker=body, changed_days_ago=3)
            self.assertTrue(stale.passed)
            self.assertEqual([f.id for f in stale.findings], [checker.FINDING_POOL_INSTALL_MARKER_BEHIND], body)

    def test_a_refused_read_is_unread_and_not_a_finding(self):
        for result in (
            self._run(check="marker", marker=None, marker_err="ERROR: (gcloud.storage.cat) HTTPError 403: caller does not have storage.objects.get access"),
            self._run(policy_err="ERROR: (gcloud.projects.get-iam-policy) PERMISSION_DENIED"),
        ):
            self.assertEqual(result.findings, [])
            self.assertEqual([type(w) for w in result.warnings], [checker.Unread])
            self.assertEqual((result.passed, result.message, result.read), (True, "Not checked", False))
            self.assertEqual(checker.report_status(result), checker.REPORT_STATUS_UNCHECKED)

    def test_the_marker_is_behind_once_a_tracked_install_file_changes(self):
        # A marker written at another tree: a change inside a listed target.
        old = checker.pool_install_inputs.targets_hash(self.PROJECT, tree="0" * 64)
        self.assertNotEqual(old, checker.pool_install_inputs.targets_hash(self.PROJECT))
        stale = self._run(check="marker", marker=json.dumps({"schema_version": 1, "targets_hash": old}), changed_days_ago=3)
        self.assertEqual([f.id for f in stale.findings], [checker.FINDING_POOL_INSTALL_MARKER_BEHIND])
        with mock.patch.object(checker.pool_install_inputs, "targets_hash", side_effect=checker.pool_install_inputs.TreeError("git ls-tree HEAD exited 128")):
            unread = self._run(check="marker", marker=json.dumps({"schema_version": 1, "targets_hash": old}))
        self.assertEqual((unread.passed, unread.message, unread.read, unread.findings), (True, "Not checked", False, []))
        self.assertEqual([type(w) for w in unread.warnings], [checker.Unread])

    def test_a_readme_only_commit_under_the_stack_does_not_move_the_clock(self):
        inputs = checker.pool_install_inputs
        stack = Path(inputs.STACK_SUBDIR)

        def git(repo, *args, when=None):
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
            if when is not None:
                env.update(GIT_AUTHOR_DATE=f"{when} +0000", GIT_COMMITTER_DATE=f"{when} +0000")
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / stack).mkdir(parents=True)
            git(repo, "init", "-q")
            (repo / stack / "main.tf").write_text("# stack\n")
            (repo / stack / inputs.TARGETS_FILE_NAME).write_text("[]\n")
            git(repo, "add", ".")
            git(repo, "commit", "-q", "-m", "stack", when=1_700_000_000)
            with mock.patch.object(inputs, "REPO_ROOT", repo), mock.patch.object(checker, "_ROOT", repo):
                self.assertEqual(checker._pool_install_inputs_changed_at(), 1_700_000_000.0)
                (repo / stack / "README.md").write_text("words\n")
                git(repo, "add", ".")
                git(repo, "commit", "-q", "-m", "readme", when=1_700_500_000)
                self.assertEqual(checker._pool_install_inputs_changed_at(), 1_700_000_000.0, "a README is not in the hash, so it does not restart the grace")
                (repo / stack / "main.tf").write_text("# stack, changed\n")
                git(repo, "add", ".")
                git(repo, "commit", "-q", "-m", "tf", when=1_700_900_000)
                self.assertEqual(checker._pool_install_inputs_changed_at(), 1_700_900_000.0)
                # A terraform test file is in no plan and not in the hash.
                (repo / stack / "tftests").mkdir()
                (repo / stack / "tftests" / "x.tftest.hcl").write_text("run {}\n")
                git(repo, "add", ".")
                git(repo, "commit", "-q", "-m", "tftest", when=1_701_000_000)
                self.assertEqual(checker._pool_install_inputs_changed_at(), 1_700_900_000.0)
                # A commit that only deletes a covered file moves the hash, and the clock.
                (repo / stack / "extra.tf").write_text("# extra\n")
                git(repo, "add", ".")
                git(repo, "commit", "-q", "-m", "extra", when=1_701_100_000)
                before = inputs.tree_hash(subprocess.run(["git", "-C", str(repo), *inputs.ls_tree_args("HEAD")], capture_output=True, text=True, check=True).stdout)
                git(repo, "rm", "-q", str(stack / "extra.tf"))
                git(repo, "commit", "-q", "-m", "delete only", when=1_701_200_000)
                after = inputs.tree_hash(subprocess.run(["git", "-C", str(repo), *inputs.ls_tree_args("HEAD")], capture_output=True, text=True, check=True).stdout)
                self.assertNotEqual(before, after)
                self.assertEqual(checker._pool_install_inputs_changed_at(), 1_701_200_000.0, "a deletion-only commit restarts the grace")
                (repo / stack / "README.md").write_text("more words\n")
                git(repo, "add", ".")
                git(repo, "commit", "-q", "-m", "readme again", when=1_701_300_000)
                self.assertEqual(checker._pool_install_inputs_changed_at(), 1_701_200_000.0)
            with mock.patch.object(checker, "_ROOT", repo / "absent"):
                self.assertIsNone(checker._pool_install_inputs_changed_at(), "git cannot say")

    def test_the_role_check_is_in_the_scan_and_the_marker_check_is_hand_run_only(self):
        self.assertIn(checker.CHECK_POOL_INSTALL_RECONCILE, checker.POOL_STATE_CHECKS)
        self.assertNotIn(checker.CHECK_POOL_INSTALL_MARKER, checker.POOL_STATE_CHECKS, "the scan's identity cannot read an object in the state bucket")
        for check in (checker.CHECK_POOL_INSTALL_RECONCILE, checker.CHECK_POOL_INSTALL_MARKER):
            self.assertNotIn(check, checker.DEFAULT_CHECKS)
        self.assertEqual(checker.parse_checks("pool_install_reconcile,pool_install_marker"), ["pool_install_reconcile", "pool_install_marker"])

    def test_the_marker_and_the_identity_are_the_reconciles(self):
        script = (checker._ROOT / "hack" / "pool_install_reconcile.py").read_text()
        self.assertIn('MARKER_OBJECT_TEMPLATE = "%s"' % checker.POOL_INSTALL_MARKER_OBJECT_TEMPLATE.replace("{project_id}", "{project}"), script)
        self.assertIn('MARKER_KEY_HASH = "%s"' % checker.POOL_INSTALL_MARKER_HASH_KEY, script)
        self.assertIn('MARKER_KEY_SCHEMA = "%s"' % checker.POOL_INSTALL_MARKER_SCHEMA_KEY, script)
        self.assertIn("MARKER_SCHEMA_VERSION = %d" % checker.POOL_INSTALL_MARKER_SCHEMA_VERSION, script)
        for path in checker.pool_install_inputs.TREE_PATHS:
            self.assertTrue((checker._ROOT / path).exists(), path)


class PoolInstallReconcilerRolesMatchGrantersTest(unittest.TestCase):
    """POOL_INSTALL_RECONCILER_ROLES and its member must equal the provisioning loop and the runbook's block."""

    _VAR = "POOL_INSTALL_RECONCILER_SA"

    def _loop_roles(self, text, what):
        loops = [m for m in re.finditer(r"for role in(.*?);\s*do(.*?)done", text, re.S) if self._VAR in m.group(2)]
        self.assertEqual(len(loops), 1, f"expected exactly one pool install reconciler grant loop in {what}")
        return set(re.findall(r"roles/[\w.]+", loops[0].group(1)))

    def _bucket_grants(self, text):
        self.assertRegex(text, rf'--member="\$\{{{self._VAR}\}}" \\?\s*--role={re.escape(checker.POOL_INSTALL_RECONCILER_BUCKET_LIST_ROLE)} \\?\s*--condition=None')
        self.assertRegex(text, rf'--member="\$\{{{self._VAR}\}}" \\?\s*--role={re.escape(checker.POOL_INSTALL_RECONCILER_BUCKET_ROLE)} \\\s*--condition="expression=resource\.name\.startsWith\([^)]*/objects/{re.escape(checker.POOL_INSTALL_RECONCILER_STATE_PREFIX)}')

    def test_matches_the_loop_the_provisioning_script_runs(self):
        script = (checker._ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        self.assertEqual(self._loop_roles(script, "provision_ci_pool_project.sh"), checker.POOL_INSTALL_RECONCILER_ROLES)
        self.assertEqual(re.search(rf'^{self._VAR}="([^"]+)"$', script, re.MULTILINE).group(1), checker.POOL_INSTALL_RECONCILER_MEMBER)
        self._bucket_grants(script)

    def test_matches_the_block_on_the_prerequisites_page(self):
        page = (checker._ROOT / "docs" / "ci-pool-projects.md").read_text()
        self.assertEqual(self._loop_roles(page, "docs/ci-pool-projects.md"), checker.POOL_INSTALL_RECONCILER_ROLES)
        self._bucket_grants(page)

    def test_the_identity_holds_no_cluster_api_or_secret_role(self):
        for role in checker.POOL_INSTALL_RECONCILER_ROLES:
            self.assertNotRegex(role, r"roles/(container\.(admin|developer|clusterAdmin)|secretmanager\.|owner|editor|resourcemanager\.projectIamAdmin)", role)
        self.assertNotEqual(checker.POOL_INSTALL_RECONCILER_MEMBER, checker.FLEET_RECONCILER_MEMBER)
        self.assertNotEqual(checker.POOL_INSTALL_RECONCILER_STATE_PREFIX, checker.FLEET_RECONCILER_STATE_PREFIX)


class StockoutIngressTest(unittest.TestCase):
    """check_stockout_ingress: the topic, the subscription and the agent's
    grants on it, the sink with its narrow filter and its writer's grant. No
    runner grant: a case sends its test alert as a log entry."""

    PROJECT = "kube-agents-evals-9"
    TOPIC = f"projects/{PROJECT}/topics/{checker.STOCKOUT_INGRESS_TOPIC}"
    SUB = f"projects/{PROJECT}/subscriptions/{checker.STOCKOUT_INGRESS_SUBSCRIPTION}"
    WRITER = "serviceAccount:service-123@gcp-sa-logging.iam.gserviceaccount.com"
    GSA = f"serviceAccount:kubeagents-platform-gsa@{PROJECT}.iam.gserviceaccount.com"
    CLUSTER = "platform-agent-host"
    DENIED = "ERROR: (gcloud.pubsub.topics.list) PERMISSION_DENIED: User not authorized to perform this action."
    DISABLED = (
        "ERROR: (gcloud.pubsub.topics.list) PERMISSION_DENIED: Cloud Pub/Sub API has not been used in project "
        f"{PROJECT} before or it is disabled. reason: SERVICE_DISABLED"
    )
    ROOT = Path(__file__).resolve().parents[1]
    MAIN_TF = ROOT / "terraform" / "examples" / "full-install" / "main.tf"
    # A sink entry with no `filter` key at all.
    NO_FILTER_KEY = object()

    @classmethod
    def setUpClass(cls):
        # The two filter texts as the composition builds them: the log clause
        # with stockout_pubsub_sink_test_log_only (NARROW) and without it
        # (WIDE), each followed by the rest of the sink's filter, with a
        # cluster name in place of the module's. Read from main.tf, so the
        # check's rule is held to the texts a real sink carries.
        main = cls.MAIN_TF.read_text()
        quoted = r'"((?:[^"\\]|\\.)*)"'
        clauses = re.search(r"stockout_sink_log_clause\s*=\s*var\.stockout_pubsub_sink_test_log_only\s*\?\s*" + quoted + r"\s*:\s*" + quoted, main)
        rest = re.search(r'filter\s*=\s*"\$\{local\.stockout_sink_log_clause\}((?:[^"\\]|\\.)*)"', main)
        assert clauses and rest, "main.tf no longer builds the stockout sink's filter in the shape this test reads"

        def rendered(hcl):
            return hcl.replace('\\"', '"').replace("${module.gke_cluster.cluster_name}", cls.CLUSTER)

        cls.NARROW = rendered(clauses.group(1) + rest.group(1))
        cls.WIDE = rendered(clauses.group(2) + rest.group(1))

    def setUp(self):
        self.calls = []

    def answers(self, topics=True, sub=True, sub_topic=True, sink=True, destination=True, disabled=False, log_filter=None,
                writer_granted=True, agent_roles=None, refuse=(), errors=None, writer_identity=True):
        """A fake run_cmd for the reads. `refuse` names reads (by argv text) that
        are denied; `errors` maps argv text to a stderr to fail with."""
        agent_roles = checker.STOCKOUT_INGRESS_AGENT_ROLES if agent_roles is None else agent_roles
        log_filter = self.NARROW if log_filter is None else log_filter

        def run(cmd, *args, **kwargs):
            what = " ".join(cmd[1:4])
            self.calls.append(what)
            for denied in refuse:
                if denied in " ".join(cmd):
                    return 1, "", self.DENIED
            for key, err in (errors or {}).items():
                if key in " ".join(cmd):
                    return 1, "", err
            if what == "pubsub topics list":
                return 0, json.dumps([{"name": self.TOPIC}] if topics else [{"name": f"projects/{self.PROJECT}/topics/other"}]), ""
            if what == "pubsub subscriptions list":
                return 0, json.dumps([{"name": self.SUB, "topic": self.TOPIC if sub_topic else "_deleted-topic_"}] if sub else []), ""
            if what == "logging sinks list":
                # The drift sink is in the list too, with a wide filter of its
                # own: the check reads the sink of its own name.
                listed = [{"name": checker.DRIFT_INGRESS_SINK, "destination": "pubsub.googleapis.com/other", "filter": self.WIDE}]
                if sink:
                    entry = {"name": checker.STOCKOUT_INGRESS_SINK, "destination": f"pubsub.googleapis.com/{self.TOPIC}" if destination else "storage.googleapis.com/b", "writerIdentity": self.WRITER}
                    if log_filter is not self.NO_FILTER_KEY:
                        entry["filter"] = log_filter
                    if not writer_identity:
                        del entry["writerIdentity"]
                    if disabled:
                        entry["disabled"] = True
                    listed.append(entry)
                return 0, json.dumps(listed), ""
            if what == "pubsub topics get-iam-policy":
                return 0, json.dumps({"bindings": [{"role": checker.STOCKOUT_INGRESS_PUBLISHER_ROLE, "members": [self.WRITER] if writer_granted else []}]}), ""
            if what == "pubsub subscriptions get-iam-policy":
                return 0, json.dumps({"bindings": [{"role": role, "members": [self.GSA]} for role in agent_roles]}), ""
            if what == f"projects describe {self.PROJECT}":
                return 0, "123456\n", ""
            raise AssertionError(f"unexpected command {cmd}")
        return run

    def check(self, **kwargs):
        with mock.patch.object(checker, "run_cmd", side_effect=self.answers(**kwargs)):
            return checker.check_stockout_ingress(self.PROJECT)

    def ids(self, result):
        return sorted(f.id for f in result.findings)

    def unchecked(self, result):
        return result.message.split("verified;")[-1]

    # One state for each finding id, each with that finding alone.
    def single_findings(self):
        subscriber, viewer = checker.STOCKOUT_INGRESS_AGENT_ROLES
        return {
            "topic": (checker.FINDING_STOCKOUT_INGRESS_TOPIC_MISSING, dict(topics=False)),
            "subscription": (checker.FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_MISSING, dict(sub=False)),
            "subscription topic": (checker.FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_TOPIC, dict(sub_topic=False)),
            "sink": (checker.FINDING_STOCKOUT_INGRESS_SINK_MISSING, dict(sink=False)),
            "destination": (checker.FINDING_STOCKOUT_INGRESS_SINK_DESTINATION, dict(destination=False)),
            "disabled sink": (checker.FINDING_STOCKOUT_INGRESS_SINK_DISABLED, dict(disabled=True)),
            "wide filter": (checker.FINDING_STOCKOUT_INGRESS_SINK_FILTER, dict(log_filter=self.WIDE)),
            "writer grant": (checker.FINDING_STOCKOUT_INGRESS_SINK_WRITER, dict(writer_granted=False)),
            "agent subscriber": (checker.FINDING_STOCKOUT_INGRESS_AGENT_PREFIX + subscriber, dict(agent_roles=(viewer,))),
            "agent viewer": (checker.FINDING_STOCKOUT_INGRESS_AGENT_PREFIX + viewer, dict(agent_roles=(subscriber,))),
        }

    def test_a_complete_ingress_passes(self):
        result = self.check()
        self.assertTrue(result.passed, result.details)
        self.assertEqual((result.findings, result.warnings, result.read), ([], [], True))
        self.assertEqual(result.message, "Topic, subscription, narrow sink and their grants in place")
        # The three lists and the two policies, and nothing else.
        self.assertEqual(
            self.calls,
            ["pubsub topics list", "pubsub subscriptions list", "logging sinks list", "pubsub topics get-iam-policy", "pubsub subscriptions get-iam-policy"],
        )

    def test_each_missing_or_wrong_piece_is_its_own_finding(self):
        for label, (expected, kwargs) in self.single_findings().items():
            with self.subTest(label):
                result = self.check(**kwargs)
                self.assertFalse(result.passed)
                self.assertEqual(self.ids(result), [expected])
                self.assertEqual(result.warnings, [])
                self.assertIn("1 stockout ingress piece(s) missing or wrong", result.message)
                for finding in result.findings:
                    for line in ("enable_stockout_investigator = true", "stockout_pubsub_sink_test_log_only = true"):
                        self.assertIn(line, finding.repair)
                    self.assertIn("docs/ci-pool-projects.md, section 3", finding.repair)
                    self.assertIn(self.PROJECT, finding.repair)

    def test_every_finding_is_lease_silent_and_none_is_nightly_red(self):
        emitted = {expected for expected, _ in self.single_findings().values()}
        # The set is what the check can emit, no more and no less.
        self.assertEqual(emitted, checker.STOCKOUT_INGRESS_FINDINGS)
        self.assertLessEqual(checker.STOCKOUT_INGRESS_FINDINGS, checker.LEASE_SILENT_FINDINGS)
        self.assertFalse(checker.STOCKOUT_INGRESS_FINDINGS & checker.DRIFT_INGRESS_NIGHTLY_RED_FINDINGS)
        self.assertFalse(checker.STOCKOUT_INGRESS_FINDINGS & checker.DRIFT_INGRESS_FINDINGS)
        for finding_id in checker.STOCKOUT_INGRESS_FINDINGS:
            self.assertTrue(finding_id.startswith("stockout-ingress/"), finding_id)

    def test_no_finding_is_for_a_runner(self):
        # The topic's policy in every state above holds the sink's writer at
        # most: the runners hold nothing on the topic, and the check asks for
        # nothing of theirs.
        result = self.check()
        self.assertTrue(result.passed, result.details)
        for runner in (checker.PROW_RUNNER_MEMBER, checker.NIGHTLY_RUNNER_MEMBER):
            email = runner.split(":", 1)[1]
            self.assertFalse([f for f in checker.STOCKOUT_INGRESS_FINDINGS if email in f])
            self.assertFalse([d for d in result.details if email in d])

    def test_a_partial_state_reports_each_missing_piece(self):
        states = {
            "the apply died before the sink": (dict(sink=False), [checker.FINDING_STOCKOUT_INGRESS_SINK_MISSING]),
            "the topic alone": (
                dict(sub=False, sink=False),
                [checker.FINDING_STOCKOUT_INGRESS_SINK_MISSING, checker.FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_MISSING],
            ),
            "nothing": (
                dict(topics=False, sub=False, sink=False),
                [checker.FINDING_STOCKOUT_INGRESS_SINK_MISSING, checker.FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_MISSING, checker.FINDING_STOCKOUT_INGRESS_TOPIC_MISSING],
            ),
            "a wide sink without its writer's grant, the agent without the viewer role": (
                dict(log_filter=self.WIDE, writer_granted=False, agent_roles=("roles/pubsub.subscriber",)),
                [checker.FINDING_STOCKOUT_INGRESS_SINK_FILTER, checker.FINDING_STOCKOUT_INGRESS_SINK_WRITER, checker.FINDING_STOCKOUT_INGRESS_AGENT_PREFIX + "roles/pubsub.viewer"],
            ),
        }
        for label, (kwargs, expected) in states.items():
            with self.subTest(label):
                result = self.check(**kwargs)
                self.assertFalse(result.passed)
                self.assertEqual(self.ids(result), sorted(expected))
                self.assertIn(f"{len(expected)} stockout ingress piece(s) missing or wrong", result.message)

    def test_the_filter_is_read_whatever_the_sink_s_destination_and_state(self):
        for label, kwargs, other in (
            ("misrouted", dict(destination=False), checker.FINDING_STOCKOUT_INGRESS_SINK_DESTINATION),
            ("disabled", dict(disabled=True), checker.FINDING_STOCKOUT_INGRESS_SINK_DISABLED),
        ):
            with self.subTest(label):
                self.assertEqual(self.ids(self.check(log_filter=self.WIDE, **kwargs)), sorted([other, checker.FINDING_STOCKOUT_INGRESS_SINK_FILTER]))
                self.assertEqual(self.ids(self.check(**kwargs)), [other])

    def test_the_narrow_filter_passes_and_any_other_is_the_filter_finding(self):
        self.assertIn(checker.STOCKOUT_INGRESS_TEST_LOG_CLAUSE, self.NARROW)
        self.assertNotIn(checker.STOCKOUT_INGRESS_AUTOSCALER_LOG, self.NARROW)
        self.assertIn(checker.STOCKOUT_INGRESS_AUTOSCALER_LOG, self.WIDE)
        # The narrow text passes on any cluster's name: the rule is not the whole text.
        for narrow in (self.NARROW, self.NARROW.replace(self.CLUSTER, "another-host")):
            result = self.check(log_filter=narrow)
            self.assertTrue(result.passed, result.details)
            self.assertEqual(result.findings, [])
        self.assertNotEqual(self.NARROW, self.NARROW.replace(self.CLUSTER, "another-host"))
        wrong = {
            "the default text of an install": self.WIDE,
            "no test log": 'resource.type="k8s_cluster" AND jsonPayload.noDecisionStatus.noScaleUp:*',
            "the autoscaler log alone": self.WIDE.replace('log_id("test-stockout") OR ', ""),
            "another spelling of the autoscaler log beside the test log": (
                'log_id("test-stockout") OR logName="projects/p/logs/container.googleapis.com%2Fcluster-autoscaler-visibility"'
            ),
            "an empty filter": "",
            "a blank filter": "  ",
            "no filter key": self.NO_FILTER_KEY,
            # The test log clause is there, and it does not limit the filter.
            "the test log or each warning": 'log_id("test-stockout") OR severity>=WARNING',
            "each log but the test log": 'NOT log_id("test-stockout")',
            "the test log or each entry of a cluster": 'log_id("test-stockout") OR resource.type="k8s_cluster"',
            "the narrow text behind another clause": 'severity>=WARNING OR ' + self.NARROW,
        }
        self.assertNotIn(checker.STOCKOUT_INGRESS_TEST_LOG_CLAUSE, wrong["the autoscaler log alone"])
        for label, log_filter in wrong.items():
            with self.subTest(label):
                result = self.check(log_filter=log_filter)
                self.assertFalse(result.passed)
                self.assertEqual(self.ids(result), [checker.FINDING_STOCKOUT_INGRESS_SINK_FILTER])
        # What the finding says differs with what is wrong.
        self.assertIn("also exports", self.check(log_filter=self.WIDE).findings[0].observed)
        self.assertIn("no filter", self.check(log_filter="").findings[0].observed)
        self.assertIn("no filter", self.check(log_filter=self.NO_FILTER_KEY).findings[0].observed)
        self.assertIn("a filter without", self.check(log_filter=wrong["no test log"]).findings[0].observed)
        self.assertIn("does not start with", self.check(log_filter=wrong["the test log or each warning"]).findings[0].observed)
        # The narrow text of the composition starts as the rule asks, also behind a blank.
        self.assertTrue(self.NARROW.startswith(checker.STOCKOUT_INGRESS_NARROW_FILTER_START))
        self.assertTrue(self.check(log_filter=" " + self.NARROW).passed)

    def test_pubsub_disabled_here_is_the_topic_and_subscription_absent(self):
        """The composition enables Pub/Sub with the ingress; a project it never
        reached refuses both lists with SERVICE_DISABLED, which is absence,
        not a refused read."""
        errors = {"pubsub topics list": self.DISABLED, "pubsub subscriptions list": self.DISABLED.replace("topics", "subscriptions")}
        result = self.check(sink=False, errors=errors)
        self.assertEqual(
            self.ids(result),
            sorted([checker.FINDING_STOCKOUT_INGRESS_TOPIC_MISSING, checker.FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_MISSING, checker.FINDING_STOCKOUT_INGRESS_SINK_MISSING]),
        )
        self.assertEqual(result.warnings, [])

    def test_pubsub_disabled_in_another_project_is_unverified(self):
        """A SERVICE_DISABLED refusal that names another project (the caller's
        quota project) says nothing about this one."""
        elsewhere = self.DISABLED.replace(self.PROJECT, "kube-agents-prow")
        result = self.check(errors={"pubsub topics list": elsewhere, "pubsub subscriptions list": elsewhere})
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertEqual(len(result.warnings), 2)
        self.assertIn("the topic", self.unchecked(result))
        self.assertIn("the subscription", self.unchecked(result))

    def test_a_service_disabled_refusal_of_the_sinks_list_is_unverified_not_a_missing_sink(self):
        """Only the two Pub/Sub lists read SERVICE_DISABLED as absence. The
        sinks list is a Logging read: the same refusal there, naming this
        project, says nothing about the sink."""
        result = self.check(errors={"logging sinks list": self.DISABLED.replace("pubsub.topics", "logging.sinks")})
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertTrue(any("Log Router sinks" in w for w in result.warnings))
        self.assertEqual(result.message, "the topic, the subscription, the agent's grants verified; the sink, the sink writer's grant not checked")

    def test_a_refused_read_leaves_its_piece_unverified_not_missing(self):
        result = self.check(refuse=("logging",))
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertTrue(any("Log Router sinks" in w for w in result.warnings))
        self.assertTrue(all(isinstance(w, checker.Unread) for w in result.warnings))
        self.assertEqual(result.message, "the topic, the subscription, the agent's grants verified; the sink, the sink writer's grant not checked")

    def test_a_list_call_failing_in_an_unknown_way_is_unverified_not_missing(self):
        """A list call reports an empty project as `[]`, so an unknown failure,
        an empty reply or a reply that is not a list says nothing about
        absence: no finding, the piece unverified."""
        unknown = "ERROR: (gcloud.pubsub.topics.list) INVALID_ARGUMENT: bad request"
        replies = {
            "unknown failure": (1, "", unknown),
            "exit 127": (127, "", "gcloud: not found"),
            "empty stderr": (1, "", ""),
            "empty reply": (0, "", ""),
            "null": (0, "null", ""),
            "an object": (0, "{}", ""),
            "not JSON": (0, "Listed 0 items.", ""),
        }
        for label, reply in replies.items():
            with self.subTest(label):
                base = self.answers()
                def run(cmd, *args, **kwargs):
                    return reply if " ".join(cmd[1:4]).endswith(" list") else base(cmd, *args, **kwargs)
                with mock.patch.object(checker, "run_cmd", side_effect=run):
                    result = checker.check_stockout_ingress(self.PROJECT)
                self.assertEqual(result.findings, [])
                self.assertTrue(result.passed, result.details)
                self.assertFalse(result.read)
                self.assertEqual(result.message, "Not checked")

    def test_an_unread_list_does_not_claim_the_writer_grant_verified(self):
        for refused in ("pubsub topics list", "logging sinks list"):
            with self.subTest(refused=refused):
                result = self.check(refuse=(refused,))
                self.assertTrue(result.passed)
                self.assertEqual(result.findings, [])
                self.assertIn("the sink writer's grant", self.unchecked(result), result.message)
                self.assertNotIn("pubsub topics get-iam-policy", self.calls)
            self.calls.clear()

    def test_an_unread_subscription_list_does_not_claim_the_agent_s_grants_verified(self):
        result = self.check(refuse=("pubsub subscriptions list",))
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertNotIn("pubsub subscriptions get-iam-policy", self.calls)
        self.assertEqual(result.message, "the topic, the sink, the sink writer's grant verified; the subscription, the agent's grants not checked")

    def test_the_writer_grant_is_moot_when_the_sink_or_the_topic_is_the_finding(self):
        # Both lists read, and no writer to hold a grant: nothing is left
        # unverified, and the topic's policy is not read.
        for label, kwargs in (("no sink", dict(sink=False)), ("a disabled sink", dict(disabled=True)), ("no topic", dict(topics=False))):
            with self.subTest(label):
                result = self.check(**kwargs)
                self.assertFalse(result.passed)
                self.assertNotIn("not checked", result.message)
                self.assertEqual(result.warnings, [])
                self.assertNotIn("pubsub topics get-iam-policy", self.calls)
            self.calls.clear()

    def test_an_enabled_sink_that_names_no_writer_leaves_its_grant_unverified(self):
        # Each piece is right, and the sink entry has no writerIdentity: there
        # is no member to look for, so the grant is not checked and not "in place".
        result = self.check(writer_identity=False)
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertEqual(result.message, "the topic, the subscription, the sink, the agent's grants verified; the sink writer's grant not checked")
        self.assertNotIn("pubsub topics get-iam-policy", self.calls)
        self.assertTrue(any("names no writer identity" in str(warning) for warning in result.warnings), result.warnings)

    def test_a_refused_policy_read_is_unverified(self):
        result = self.check(refuse=("get-iam-policy",))
        self.assertTrue(result.passed, result.details)
        self.assertEqual(result.findings, [])
        self.assertEqual(result.message, "the topic, the subscription, the sink verified; the sink writer's grant, the agent's grants not checked")

    def test_a_policy_read_that_fails_otherwise_is_unverified_not_missing(self):
        """The resource was just listed, so a policy read that fails for another
        reason, or answers nothing, is the grants unverified, never all missing."""
        for label, errors in (
            ("invalid argument", {"get-iam-policy": "ERROR: (gcloud.pubsub.topics.get-iam-policy) INVALID_ARGUMENT: bad request"}),
            ("not found", {"get-iam-policy": "ERROR: (gcloud.pubsub.topics.get-iam-policy) NOT_FOUND: Resource not found"}),
        ):
            with self.subTest(label):
                result = self.check(errors=errors)
                self.assertTrue(result.passed, result.details)
                self.assertEqual(result.findings, [])
                self.assertIn("the sink writer's grant", self.unchecked(result))
                self.assertIn("the agent's grants", self.unchecked(result))
        for out in ("", "null", "[]", "not JSON"):
            with self.subTest(empty=out):
                base = self.answers()
                def run(cmd, *args, **kwargs):
                    return (0, out, "") if "get-iam-policy" in cmd else base(cmd, *args, **kwargs)
                with mock.patch.object(checker, "run_cmd", side_effect=run):
                    result = checker.check_stockout_ingress(self.PROJECT)
                self.assertTrue(result.passed, result.details)
                self.assertEqual(result.findings, [])
                self.assertIn("the agent's grants", self.unchecked(result))

    def test_every_read_refused_is_not_checked(self):
        result = self.check(refuse=("pubsub", "logging"))
        self.assertEqual((result.passed, result.read, result.message), (True, False, "Not checked"))
        self.assertEqual(result.findings, [])

    def test_the_check_is_in_each_list_the_drift_check_is_in(self):
        self.assertEqual(checker.CHECK_STOCKOUT_INGRESS, "stockout_ingress")
        for group in (checker.CHECK_IDS, checker.DEFAULT_CHECKS, checker.GCP_CHECKS, checker.POOL_STATE_CHECKS, checker.CHECK_DISPLAY_NAMES):
            self.assertIn(checker.CHECK_DRIFT_INGRESS, group)
            self.assertIn(checker.CHECK_STOCKOUT_INGRESS, group)
        self.assertEqual(checker.CHECK_IDS.index(checker.CHECK_STOCKOUT_INGRESS), checker.CHECK_IDS.index(checker.CHECK_DRIFT_INGRESS) + 1)
        self.assertEqual(checker.POOL_STATE_CHECKS.index(checker.CHECK_STOCKOUT_INGRESS), checker.POOL_STATE_CHECKS.index(checker.CHECK_DRIFT_INGRESS) + 1)
        self.assertEqual(checker.CHECK_DISPLAY_NAMES[checker.CHECK_STOCKOUT_INGRESS], "Stockout Alert Ingress")
        # Its reads are gcloud's alone, so the toolchain asks for no gh.
        self.assertNotIn(checker.CHECK_STOCKOUT_INGRESS, checker.GITHUB_CHECKS | checker.GITLAB_CHECKS)

    def test_the_scan_runs_it_and_its_reads_need_no_new_role(self):
        self.assertIn(checker.CHECK_STOCKOUT_INGRESS, checker.POOL_STATE_CHECKS)
        for surface in ("pubsub", "logging"):
            self.assertEqual(checker.GCLOUD_SURFACE_READ_ROLES[surface], ("roles/iam.securityReviewer",))
        self.assertIn("roles/iam.securityReviewer", checker.POOL_STATE_READER_ROLES)
        # No call but the drift check's five and the project read behind a
        # SERVICE_DISABLED refusal, whose surfaces the table names already.
        self.check()
        self.assertLessEqual({call.split()[0] for call in self.calls}, set(checker.GCLOUD_SURFACE_READ_ROLES))

    def test_run_checks_dispatches_it_by_its_id(self):
        with mock.patch.object(checker, "check_stockout_ingress", return_value=checker.CheckResult("si", True)) as check, \
             mock.patch.object(checker, "check_drift_audit_ingress", side_effect=AssertionError("the drift check was not selected")), \
             mock.patch.object(checker, "run_cmd", side_effect=AssertionError("a check ran a real command")):
            results = checker.run_checks(self.PROJECT, checks=[checker.CHECK_STOCKOUT_INGRESS])
        check.assert_called_once_with(self.PROJECT)
        self.assertEqual([r.check_id for r in results], [checker.CHECK_STOCKOUT_INGRESS])

    def test_the_names_and_grants_are_the_composition_s(self):
        names = (checker.STOCKOUT_INGRESS_TOPIC, checker.STOCKOUT_INGRESS_SUBSCRIPTION, checker.STOCKOUT_INGRESS_SINK)
        variables = (self.ROOT / "terraform" / "examples" / "full-install" / "variables.tf").read_text()
        for var, value in zip(("stockout_pubsub_topic", "stockout_pubsub_subscription", "stockout_pubsub_sink"), names):
            block = variables.split(f'variable "{var}" {{', 1)[1].split("\n}", 1)[0]
            self.assertIn(f'default     = "{value}"', block, var)
        # A lease's deploy sets none of the three names, so the adapter of an
        # eval install reads the chart's defaults, which are the same names.
        pubsub = yaml.safe_load((self.ROOT / "charts" / "kube-agents" / "values.yaml").read_text())["plugins"]["stockoutInvestigator"]["pubsub"]
        self.assertEqual((pubsub["topic"], pubsub["subscription"], pubsub["sink"]), names)
        self.assertNotIn("plugins.stockoutInvestigator.pubsub", (self.ROOT / "hack" / "ci-deploy.sh").read_text())
        main = self.MAIN_TF.read_text()

        def resource(kind, name):
            return main.split(f'resource "{kind}" "{name}" {{', 1)[1].split("\n}\n", 1)[0]

        def role(block):
            return re.search(r'^\s*role\s*=\s*"([^"]+)"', block, re.MULTILINE).group(1)

        self.assertEqual(role(resource("google_pubsub_topic_iam_member", "stockout_sink_writer")), checker.STOCKOUT_INGRESS_PUBLISHER_ROLE)
        agent_grants = [resource("google_pubsub_subscription_iam_member", name) for name in ("stockout_agent_subscriber", "stockout_agent_viewer")]
        self.assertEqual(tuple(role(block) for block in agent_grants), checker.STOCKOUT_INGRESS_AGENT_ROLES)
        for block in agent_grants:
            self.assertIn('member       = "serviceAccount:${module.kube_agents_iam.service_account_email}"', block)
        self.assertEqual(checker.PLATFORM_GSA_MEMBER_TEMPLATE.format(project_id=self.PROJECT), self.GSA)
        # The composition grants nothing else on the topic or the subscription:
        # no publisher list for a runner, as the drift module has.
        self.assertEqual(len(re.findall(r'resource "google_pubsub_topic_iam_member" "stockout_', main)), 1)
        self.assertEqual(len(re.findall(r'resource "google_pubsub_subscription_iam_member" "stockout_', main)), 2)

    def test_the_pool_tfvars_turn_the_narrow_ingress_on(self):
        self.assertEqual(checker.STOCKOUT_INGRESS_TFVARS_LINES, ("enable_stockout_investigator = true", "stockout_pubsub_sink_test_log_only = true"))
        provision = (self.ROOT / "scripts" / "provision_ci_pool_project.sh").read_text()
        # The provisioner writes its tfvars from scripts/pool_install_inputs.py
        # (tests/test_pool_install_inputs.py runs its lines), and
        # hack/pool_install_reconcile.py plans a registered project with the
        # same values. The lines the module renders are read here, not a
        # comment that names them.
        self.assertIn('python3 "${REPO_ROOT}/scripts/pool_install_inputs.py"', provision)
        tfvars = checker.pool_install_inputs.render_tfvars(checker.pool_install_inputs.inputs(self.PROJECT)).splitlines()
        self.assertIn("enable_drift_pubsub = true", tfvars, "this test no longer reads the tfvars lines of the pool")
        variables = (self.ROOT / "terraform" / "examples" / "full-install" / "variables.tf").read_text()
        for line in checker.STOCKOUT_INGRESS_TFVARS_LINES:
            self.assertIn(
                line,
                tfvars,
                f"scripts/pool_install_inputs.py must render `{line}` into the full-install tfvars: without the first line a new "
                "pool project has no stockout ingress, and without the second its sink also exports the host cluster's real autoscaler events",
            )
            # Terraform warns and applies on a tfvars key that no root variable
            # declares, so a renamed variable would drop the setting in silence.
            key = line.split(" = ", 1)[0]
            self.assertRegex(variables, rf'(?m)^variable "{key}" \{{$', f"terraform/examples/full-install declares no variable {key}")

    def test_the_reconcile_targets_list_each_resource_of_the_ingress(self):
        # hack/pool_install_reconcile.py applies to a registered project only
        # the addresses of its targets file. Each resource that the composition
        # makes for enable_stockout_investigator must be in that file: with one
        # left out, a registered project gets a part of the ingress, and the
        # stockout_ingress check reports the rest on each scan.
        full_install = self.ROOT / "terraform" / "examples" / "full-install"
        main = (full_install / "main.tf").read_text()
        counted = re.findall(
            r'(?m)^resource "([a-z0-9_]+)" "([a-z0-9_]+)" \{\n(?:[ \t]*#[^\n]*\n)*[ \t]*count[ \t]*=[ \t]*var\.enable_stockout_investigator \? 1 : 0$', main
        )
        named = re.findall(r'(?m)^resource "([a-z0-9_]+)" "(stockout_[a-z0-9_]+)" \{$', main)
        self.assertTrue(counted, "this test no longer reads the stockout resources of terraform/examples/full-install/main.tf")
        self.assertEqual(
            sorted(counted),
            sorted(named),
            "a stockout resource of terraform/examples/full-install/main.tf has another count form than the others, or another name form: "
            "this test must read it, and pool-reconcile-targets.json must list it",
        )
        addresses = [entry["address"] for entry in json.loads((full_install / "pool-reconcile-targets.json").read_text())]
        self.assertEqual(
            sorted(address for address in addresses if ".stockout_" in address),
            sorted(f"{kind}.{name}[0]" for kind, name in counted),
            "terraform/examples/full-install/pool-reconcile-targets.json must list each stockout resource of main.tf, and no other stockout "
            "address: the pool install reconcile applies no other part of the stockout ingress to a registered pool project",
        )

    def test_the_repair_names_a_section_the_runbook_has(self):
        docs = (self.ROOT / "docs" / "ci-pool-projects.md").read_text()
        section = docs.split("\n## 3. ", 1)[1].split("\n## 4. ", 1)[0]
        self.assertIn("- **The stockout alert ingress.**", section)
        repair = checker.REPAIR_STOCKOUT_INGRESS.format(project_id=self.PROJECT)
        self.assertIn("docs/ci-pool-projects.md, section 3, the stockout alert ingress", repair)
        self.assertIn("hack/pool_install_reconcile.py", repair)
        self.assertIn("docs/ci-pool-projects.md, section 6.4", repair)
        # The apply by hand comes first: it repairs each finding. The reconcile
        # skips a project whose marker is at the current targets hash and
        # changes no resource that exists, so the text must not tell the
        # reader to wait for its next pass.
        self.assertTrue(repair.startswith(f"re-apply terraform/examples/full-install against {self.PROJECT} with "), repair)
        self.assertIn("a pass of hack/pool_install_reconcile.py that plans the project", repair)
        self.assertIn("changes none that exists", repair)
        self.assertNotIn("the next pass", repair)
        self.assertIn("\n### 6.4 The pool install reconcile\n", docs)
        for line in checker.STOCKOUT_INGRESS_TFVARS_LINES:
            self.assertIn(f"`{line}`", section)


if __name__ == "__main__":
    unittest.main()
