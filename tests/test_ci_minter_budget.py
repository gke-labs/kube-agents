"""The minter App's hourly budget: who reads it, what is published, and the pause.

Every pool project mints the eval agent's tokens from one GitHub App
installation, and concurrent runs exhaust its hourly budget (#8457). A main-only
periodic (hack/ci_minter_budget.py, as the pull sweep's identity) publishes the
budget as numbers, and hack/ci-eval-pr.sh (minter_budget_pause) reads it before
each unit and waits for the reset when it is low.

Pinned here: the publisher's token is narrowed to one repository and
`metadata: read`, is never printed, and is revoked; the document holds numbers
only, in the keys the shell reads; the pause waits only on a fresh, low
reading, caps its wait, never fails the unit, and sits before the unit's locks.
"""

import email
import http.server
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

from tests.testing.common import get_isolated_test_env

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_EVAL_PR = _ROOT / "hack" / "ci-eval-pr.sh"
sys.path.insert(0, str(_ROOT / "hack"))
import ci_minter_budget as budget  # noqa: E402

_TOKEN = "ghs_metadata_only_secret"
_JWT = "jwt.header.sig"
_GCLOUD_TOKEN = "ya29.gcloud-access"


def _parts(headers, body):
    """The upload's two JSON parts (the object's metadata, the document)."""
    message = email.message_from_bytes(b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body)
    return [json.loads(part.get_payload()) for part in message.get_payload()]


def _text():
    return _CI_EVAL_PR.read_text(encoding="utf-8")


def _lift(pattern, what, flags=re.MULTILINE):
    match = re.search(pattern, _text(), flags)
    assert match, f"could not find {what} in hack/ci-eval-pr.sh"
    return match.group(0)


class FakeGitHub:
    """Records every call; answers the installation lookup, the mint, the
    budget read and the revoke."""

    def __init__(self, core=None, mint_fails_for=()):
        self.calls = []
        self.core = core or {"limit": 15000, "used": 1200, "remaining": 13800, "reset": 2000000000}
        self.mint_fails_for = set(mint_fails_for)

    def api(self, method, path, authorization, body=None, limit_as_error=False):
        self.calls.append((method, path, authorization, body))
        if path.startswith("/repos/"):
            # Each repository's installation, so each App's token differs.
            return {"id": 4242 + (1 if "-12-" in path else 0)}
        if path.endswith("/access_tokens"):
            installation = path.split("/")[3]
            token = _TOKEN if installation == "4242" else _TOKEN + "-" + installation
            return {"token": token, "expires_at": "2030-01-01T00:00:00Z"}
        if path == "/rate_limit":
            return {"resources": {"core": dict(self.core)}}
        if path == "/installation/token" and method == "DELETE":
            return None
        raise AssertionError(f"unexpected call {method} {path}")


class PublisherTest(unittest.TestCase):
    MAPPING = {"kube-agents-evals-2": "gke-agentic/kube-agents-evals-2-infra", "kube-agents-evals": "gke-agentic/kube-agents-evals-infra"}

    # One row: every project on minter App 1, as before the pool was sharded.
    APPS = [("4675512", "155534965", "1")]

    def _run(self, fake, duration=0, interval=60, publish="gs://bucket/evals/minter-budget.json", jwt=None, gcloud_rc=0, apps=None, upload_fault=None, gcloud_stdout=None):
        gcloud_calls = []

        def runner(argv, **kwargs):
            gcloud_calls.append(list(argv))
            stdout = _GCLOUD_TOKEN.encode() + b"\n" if gcloud_stdout is None else gcloud_stdout
            return subprocess.CompletedProcess(argv, gcloud_rc, b"" if gcloud_rc else stdout, b"denied" if gcloud_rc else b"")

        def upload(url, headers, body):
            self.uploads.append((url, headers, body))
            if upload_fault:
                raise upload_fault
            self.published.append(_parts(headers, body)[1])

        self.published = []
        self.uploads = []
        clock = [1_900_000_000.0]
        args = mock.Mock(app_id=None, publish=publish, duration=duration, interval=interval)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(budget.sweep, "api", fake.api), mock.patch.object(
            budget.sweep, "app_jwt", jwt or (lambda app_id, project, runner, key_version="1": _JWT)
        ), mock.patch.object(budget, "upload", upload), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err), mock.patch.dict(
            "os.environ", {"ARTIFACTS": self.artifacts}
        ):
            published, self.unread = budget.run(
                args,
                runner=runner,
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                now=lambda: clock[0],
                mapping=self.MAPPING,
                apps=apps or self.APPS,
            )
        return published, out.getvalue(), err.getvalue(), gcloud_calls

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.artifacts = tmp.name

    def test_token_is_narrowed_to_one_repository_and_metadata_read(self):
        fake = FakeGitHub()
        self._run(fake)
        mint = [c for c in fake.calls if c[1].endswith("/access_tokens")]
        self.assertEqual(1, len(mint))
        self.assertEqual({"repositories": ["kube-agents-evals-infra"], "permissions": {"metadata": "read"}}, mint[0][3])
        self.assertEqual("/app/installations/4242/access_tokens", mint[0][1])

    def test_token_is_used_only_for_the_budget_read_and_revoked(self):
        fake = FakeGitHub()
        self._run(fake, duration=120)
        with_token = [(m, p) for m, p, auth, _ in fake.calls if auth == "Bearer " + _TOKEN]
        self.assertEqual({("GET", "/rate_limit"), ("DELETE", "/installation/token")}, set(with_token))
        self.assertEqual(("DELETE", "/installation/token"), with_token[-1])

    def test_token_and_jwt_are_never_printed_or_published(self):
        fake = FakeGitHub()
        _, out, err, gcloud_calls = self._run(fake, duration=60)
        artifact = pathlib.Path(self.artifacts, budget.ARTIFACT_FILE).read_text()
        for secret in (_TOKEN, _JWT, _GCLOUD_TOKEN):
            for where in (out, err, artifact, json.dumps(self.published), json.dumps(gcloud_calls)):
                self.assertNotIn(secret, where)

    def test_document_is_numbers_in_the_keys_the_shell_reads(self):
        fake = FakeGitHub()
        self._run(fake)
        doc = self.published[0]
        self.assertEqual(
            {"schema": 2, "apps": {"4675512": {"installation_id": 4242, "limit": 15000, "used": 1200, "remaining": 13800, "reset": 2000000000, "read_at": 1900000000}}},
            doc,
        )
        # The shell's reader lists the five keys it needs; each must be in an entry.
        reader = _lift(r'^minter_budget_pause\(\) \{.*?^\}', "minter_budget_pause", re.DOTALL | re.MULTILINE)
        self.assertIn('d["apps"].get(app)', reader)
        for key in ("limit", "used", "remaining", "reset", "read_at"):
            self.assertIn(f'"{key}"', reader)
            self.assertIn(key, doc["apps"]["4675512"])

    def test_reads_every_interval_until_the_duration(self):
        fake = FakeGitHub()
        published, out, _, _ = self._run(fake, duration=240, interval=60)
        self.assertEqual(5, published)
        self.assertEqual(5, len(self.published))
        self.assertIn("minter budget: App 4675512: 13800 of 15000 left on installation 4242 (1200 used)", out)

    def test_published_without_cache_in_one_upload_and_no_lookup(self):
        """The publisher's grant is on the one object's name: any gcloud
        storage command looks the destination up first and is refused while
        the object does not exist, so the write is one insert call."""
        fake = FakeGitHub()
        _, _, _, gcloud_calls = self._run(fake)
        self.assertEqual([["gcloud", "auth", "print-access-token"]], gcloud_calls)
        self.assertEqual(1, len(self.uploads))
        url, headers, body = self.uploads[0]
        self.assertEqual("https://storage.googleapis.com/upload/storage/v1/b/bucket/o?uploadType=multipart", url)
        self.assertEqual("Bearer " + _GCLOUD_TOKEN, headers["Authorization"])
        metadata, document = _parts(headers, body)
        self.assertEqual({"name": "evals/minter-budget.json", "cacheControl": "no-cache", "contentType": "application/json"}, metadata)
        # Cloud Storage answers 400 when a part's Content-Type differs from
        # the metadata's contentType, a charset parameter included.
        message = email.message_from_bytes(b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        self.assertEqual([metadata["contentType"]] * 2, [part["Content-Type"] for part in message.get_payload()])
        self.assertEqual(self.published[0], document)

    def test_a_refused_upload_is_no_reading_and_says_why_without_the_token(self):
        fake = FakeGitHub()
        refusal = urllib.error.HTTPError("https://storage.googleapis.com/", 403, "Forbidden", {}, io.BytesIO(b"does not have storage.objects.create access"))
        published, out, err, _ = self._run(fake, upload_fault=refusal)
        self.assertEqual(0, published)
        self.assertIn("reading not published: Cloud Storage refused the write of gs://bucket/evals/minter-budget.json: HTTP 403", err)
        self.assertIn("storage.objects.create", err)
        self.assertNotIn(_GCLOUD_TOKEN, out + err)

    def test_gcloud_output_that_is_not_one_token_is_no_reading_and_is_not_printed(self):
        """http.client refuses a header value with a newline in an error that
        quotes it; that error must never be reached."""
        for stdout in (b"WARNING: something\n" + _GCLOUD_TOKEN.encode() + b"\n", b"", b"\xff\n", "ya29.\u00e9\n".encode()):
            with self.subTest(stdout=stdout):
                fake = FakeGitHub()
                published, out, err, _ = self._run(fake, gcloud_stdout=stdout)
                self.assertEqual(0, published)
                self.assertEqual([], self.uploads)
                self.assertIn("reading not published: gcloud could not write gs://bucket/evals/minter-budget.json: its access token output is not one token", err)
                self.assertNotIn(_GCLOUD_TOKEN, out + err)

    def test_an_unreachable_cloud_storage_is_no_reading_and_names_the_target(self):
        fake = FakeGitHub()
        published, _, err, _ = self._run(fake, upload_fault=urllib.error.URLError("Connection refused"))
        self.assertEqual(0, published)
        self.assertIn("reading not published: Cloud Storage was not reached to write gs://bucket/evals/minter-budget.json", err)

    def test_the_upload_is_one_post_and_a_refusal_keeps_its_answer(self):
        """upload() itself, against a server on loopback."""
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, self.headers["Authorization"], body))
                refused = self.path.startswith("/refused")
                self.send_response(403 if refused else 200)
                self.end_headers()
                self.wfile.write(b"no storage.objects.create" if refused else b"{}")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = "http://127.0.0.1:%d" % server.server_address[1]
            budget.upload(base + "/ok", {"Authorization": "Bearer t"}, b"body")
            self.assertEqual([("/ok", "Bearer t", b"body")], seen)
            with self.assertRaises(urllib.error.HTTPError) as refused:
                budget.upload(base + "/refused", {"Authorization": "Bearer t"}, b"body")
            self.assertEqual(403, refused.exception.code)
            self.assertEqual(b"no storage.objects.create", refused.exception.read())
        finally:
            server.shutdown()
            server.server_close()

    def test_a_target_that_is_not_an_object_is_refused_before_any_call(self):
        for target in ("bucket/evals/minter-budget.json", "gs://bucket", "gs://bucket/"):
            with self.assertRaises(budget.BudgetError):
                budget.publish({}, target, runner=None)

    def test_a_key_that_will_not_sign_moves_to_the_next_project(self):
        fake = FakeGitHub()

        def jwt(app_id, project, runner, key_version="1"):
            if project == "kube-agents-evals":
                raise budget.sweep.SweepError("gcloud could not sign with kube-agents-evals's key: PERMISSION_DENIED")
            return _JWT

        published, _, err, _ = self._run(fake, jwt=jwt)
        self.assertEqual(1, published)
        self.assertIn("could not mint through kube-agents-evals", err)
        mint = [c for c in fake.calls if c[1].endswith("/access_tokens")]
        self.assertEqual(["kube-agents-evals-2-infra"], mint[0][3]["repositories"])

    def test_a_failed_publish_counts_as_no_reading(self):
        fake = FakeGitHub()
        published, _, err, _ = self._run(fake, gcloud_rc=1)
        self.assertEqual(0, published)
        self.assertIn("reading not published", err)
        self.assertIn(("DELETE", "/installation/token"), [(m, p) for m, p, _, _ in fake.calls])

    def test_a_publish_that_hangs_is_no_reading_and_the_token_is_revoked(self):
        fake = FakeGitHub()

        def runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

        args = mock.Mock(app_id=None, publish="gs://b/o.json", duration=0, interval=60)
        err = io.StringIO()
        with mock.patch.object(budget.sweep, "api", fake.api), mock.patch.object(
            budget.sweep, "app_jwt", lambda app_id, project, runner, key_version="1": _JWT
        ), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err):
            published, _ = budget.run(args, runner=runner, sleep=lambda s: None, now=lambda: 0.0, mapping=self.MAPPING, apps=self.APPS)
        self.assertEqual(0, published)
        self.assertIn("gcloud did not give an access token to write gs://b/o.json", err.getvalue())
        self.assertEqual(("DELETE", "/installation/token"), fake.calls[-1][:2])

    def test_error_paths_print_no_credential(self):
        class Failing(FakeGitHub):
            def api(self, method, path, authorization, body=None, limit_as_error=False):
                if path == "/rate_limit":
                    raise budget.sweep.SweepError("GitHub answered GET /rate_limit with a body that is not JSON")
                if path == "/installation/token":
                    raise OSError("reset")
                return super().api(method, path, authorization, body)

        _, out, err, _ = self._run(Failing())
        for secret in (_TOKEN, _JWT):
            self.assertNotIn(secret, out + err)
        self.assertIn("could not revoke", err)

    def test_a_signing_timeout_moves_to_the_next_project(self):
        fake = FakeGitHub()

        def jwt(app_id, project, runner, key_version="1"):
            if project == "kube-agents-evals":
                raise subprocess.TimeoutExpired(["gcloud", "kms", "asymmetric-sign"], 60)
            return _JWT

        published, _, err, _ = self._run(fake, jwt=jwt)
        self.assertEqual(1, published)
        self.assertIn("could not mint through kube-agents-evals", err)

    def test_a_broken_response_on_a_later_read_costs_that_read_only(self):
        import http.client

        class Broken(FakeGitHub):
            reads = 0

            def api(self, method, path, authorization, body=None, limit_as_error=False):
                if path == "/rate_limit":
                    Broken.reads += 1
                    if Broken.reads == 2:
                        raise http.client.IncompleteRead(b"")
                return super().api(method, path, authorization, body)

        published, _, err, _ = self._run(Broken(), duration=120)
        self.assertEqual(2, published)
        self.assertIn("App 4675512 not read", err)
        self.assertTrue(pathlib.Path(self.artifacts, budget.ARTIFACT_FILE).exists())

    def test_each_app_is_read_through_its_own_row_and_key_version(self):
        fake = FakeGitHub()
        signed = []

        def jwt(app_id, project, runner, key_version="1"):
            signed.append((app_id, project, key_version))
            return _JWT

        mapping = {"kube-agents-evals": "o/kube-agents-evals-infra", "kube-agents-evals-12": "o/kube-agents-evals-12-infra"}
        apps = [("4675512", "155534965", "1"), ("6110676", "190321951", "2")]
        with mock.patch.object(self, "MAPPING", mapping):
            self._run(fake, jwt=jwt, apps=apps)
        self.assertEqual([("4675512", "kube-agents-evals", "1"), ("6110676", "kube-agents-evals-12", "2")], signed)
        mints = [c[3]["repositories"] for c in fake.calls if c[1].endswith("/access_tokens")]
        self.assertEqual([["kube-agents-evals-infra"], ["kube-agents-evals-12-infra"]], mints)
        self.assertEqual({"4675512", "6110676"}, set(self.published[0]["apps"]))
        revoked = {c[2] for c in fake.calls if c[1] == "/installation/token"}
        self.assertEqual({"Bearer " + _TOKEN, "Bearer " + _TOKEN + "-4243"}, revoked)
        self.assertEqual([], self.unread)

    def test_a_mint_that_dies_still_revokes_the_tokens_minted_before_it(self):
        fake = FakeGitHub()

        def jwt(app_id, project, runner, key_version="1"):
            if app_id == "6110676":
                raise KeyboardInterrupt
            return _JWT

        mapping = {"kube-agents-evals": "o/kube-agents-evals-infra", "kube-agents-evals-12": "o/kube-agents-evals-12-infra"}
        apps = [("4675512", "155534965", "1"), ("6110676", "190321951", "2")]
        with mock.patch.object(self, "MAPPING", mapping), self.assertRaises(KeyboardInterrupt):
            self._run(fake, jwt=jwt, apps=apps)
        self.assertIn(("DELETE", "/installation/token", "Bearer " + _TOKEN), [c[:3] for c in fake.calls])

    def test_main_exits_2_when_an_app_was_never_read(self):
        with mock.patch.object(budget, "run", return_value=(3, ["6110676"])), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(2, budget.main([]))
        with mock.patch.object(budget, "run", return_value=(3, [])):
            self.assertEqual(0, budget.main([]))
        with mock.patch.object(budget, "run", return_value=(0, ["4675512"])):
            self.assertEqual(1, budget.main([]))

    def test_an_app_whose_key_will_not_sign_is_left_out_and_the_rest_are_read(self):
        fake = FakeGitHub()

        def jwt(app_id, project, runner, key_version="1"):
            if app_id == "6110676":
                raise budget.sweep.SweepError("gcloud could not sign: PERMISSION_DENIED")
            return _JWT

        mapping = {"kube-agents-evals": "o/kube-agents-evals-infra", "kube-agents-evals-12": "o/kube-agents-evals-12-infra"}
        apps = [("4675512", "155534965", "1"), ("6110676", "190321951", "2")]
        with mock.patch.object(self, "MAPPING", mapping):
            published, _, err, _ = self._run(fake, jwt=jwt, apps=apps)
        self.assertEqual(1, published)
        self.assertEqual({"4675512"}, set(self.published[0]["apps"]))
        self.assertIn("App 6110676", err)
        self.assertEqual(["6110676"], self.unread)

    def test_app_id_reads_one_row(self):
        fake = FakeGitHub()
        mapping = {"kube-agents-evals": "o/kube-agents-evals-infra", "kube-agents-evals-12": "o/kube-agents-evals-12-infra"}
        apps = [("4675512", "155534965", "1"), ("6110676", "190321951", "2")]
        rows = budget.app_rows(mapping, "6110676", apps)
        self.assertEqual([("6110676", "2", {"kube-agents-evals-12": "o/kube-agents-evals-12-infra"})], rows)

    def test_no_key_signs(self):
        fake = FakeGitHub()

        def jwt(app_id, project, runner, key_version="1"):
            raise budget.sweep.SweepError("no signer")

        with self.assertRaises(budget.BudgetError):
            self._run(fake, jwt=jwt)


class PauseTest(unittest.TestCase):
    """minter_budget_pause, lifted out of hack/ci-eval-pr.sh with gcloud and
    sleep stubbed."""

    def _pause(self, doc=None, gcloud_ok=True, forge_kind="github", app_id="4675512", percent=None, waited=0, twice=False, leased_app="4675512"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        doc_file = pathlib.Path(tmp.name, "doc.json")
        slept_file = pathlib.Path(tmp.name, "slept")
        doc_file.write_text(doc if isinstance(doc, str) else json.dumps(doc or {}))
        script = "\n".join(
            [
                "set -euo pipefail",
                _lift(r"^readonly EVAL_MINTER_BUDGET_PUBLISHED=.*$", "EVAL_MINTER_BUDGET_PUBLISHED"),
                _lift(r"^EVAL_MINTER_BUDGET_MIN_PERCENT=.*$", "EVAL_MINTER_BUDGET_MIN_PERCENT"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_STALE_SECONDS=.*$", "EVAL_MINTER_BUDGET_STALE_SECONDS"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_JITTER_SECONDS=.*$", "EVAL_MINTER_BUDGET_JITTER_SECONDS"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_MAX_WAIT_SECONDS=.*$", "EVAL_MINTER_BUDGET_MAX_WAIT_SECONDS"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_RUN_MAX_WAIT_SECONDS=.*$", "EVAL_MINTER_BUDGET_RUN_MAX_WAIT_SECONDS"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_READ_TIMEOUT_SECONDS=.*$", "EVAL_MINTER_BUDGET_READ_TIMEOUT_SECONDS"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_DEFAULT_PERCENT=.*$", "EVAL_MINTER_BUDGET_DEFAULT_PERCENT"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_CLOCK_SKEW_SECONDS=.*$", "EVAL_MINTER_BUDGET_CLOCK_SKEW_SECONDS"),
                _lift(r"^MINTER_BUDGET_WAITED=.*$", "MINTER_BUDGET_WAITED"),
                f"MINTER_BUDGET_WAITED={waited}",
                _lift(r"^MINTER_BUDGET_APP_ID=.*$", "MINTER_BUDGET_APP_ID"),
                f"MINTER_BUDGET_APP_ID={leased_app}",
                # Stands in for the lifted deploy table (MinterBudgetAppTest pins the real one).
                'minter_budget_app() { echo ""; }',
                # The pause's sleep runs off stdout, so the stub records to a file.
                f'sleep() {{ echo "slept $1" >> {slept_file}; }}',
                _lift(r"^minter_budget_pause\(\) \{.*?^\}", "minter_budget_pause", re.DOTALL | re.MULTILINE),
                'minter_budget_pause "case-a rep 1"',
                *(['minter_budget_pause "case-a rep 2"'] if twice else []),
                'echo "waited=${MINTER_BUDGET_WAITED}"',
                'echo "survived"',
            ]
        )
        # An executable, not a shell function: the read runs under timeout(1).
        bin_dir = pathlib.Path(tmp.name, "bin")
        bin_dir.mkdir()
        gcloud = bin_dir / "gcloud"
        gcloud.write_text("#!/bin/sh\n" + (f"cat {doc_file}\n" if gcloud_ok else "exit 1\n"))
        gcloud.chmod(0o755)
        overrides = {"EVAL_FORGE_KIND": forge_kind, "EVAL_GITHUB_APP_ID": app_id, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
        if percent is not None:
            overrides["EVAL_MINTER_BUDGET_MIN_PERCENT"] = percent
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=get_isolated_test_env(overrides=overrides), check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("survived", proc.stdout, "the pause never fails the run")
        slept = slept_file.read_text() if slept_file.exists() else ""
        return proc.stdout + proc.stderr + slept

    @staticmethod
    def _doc(remaining, limit=15000, reset_in=600, age=30):
        now = int(time.time())
        entry = {"installation_id": 1, "limit": limit, "used": limit - remaining, "remaining": remaining, "reset": now + reset_in, "read_at": now - age}
        return {"schema": 2, "apps": {"4675512": entry}}

    def _slept(self, out):
        match = re.search(r"^slept (\d+)$", out, re.MULTILINE)
        return int(match.group(1)) if match else None

    def _all_slept(self, out):
        return [int(m) for m in re.findall(r"^slept (\d+)$", out, re.MULTILINE)]

    def test_plenty_left_logs_and_goes_on(self):
        out = self._pause(self._doc(remaining=9000))
        self.assertIn("Minter budget (case-a rep 1): App 4675512: 9000 of 15000 left, 6000 used", out)
        self.assertIsNone(self._slept(out))

    def test_below_the_threshold_waits_for_the_reset_plus_jitter(self):
        out = self._pause(self._doc(remaining=2999, reset_in=600))
        slept = self._slept(out)
        self.assertIsNotNone(slept, out)
        self.assertGreaterEqual(slept, 598)
        self.assertLessEqual(slept, 600 + 90)
        self.assertIn("below 20% (3000)", out)

    def test_exactly_at_the_threshold_does_not_wait(self):
        self.assertIsNone(self._slept(self._pause(self._doc(remaining=3000))))

    def test_threshold_is_configurable(self):
        self.assertIsNotNone(self._slept(self._pause(self._doc(remaining=4000), percent="30")))

    def test_wait_is_capped(self):
        # The reset 3590 s out plus up to 90 s of jitter passes the cap at most draws.
        slept = [self._slept(self._pause(self._doc(remaining=10, reset_in=3590, age=0))) for _ in range(3)]
        self.assertTrue(all(3588 <= s <= 3600 for s in slept), slept)

    def test_run_waits_are_capped_together(self):
        out = self._pause(self._doc(remaining=10, reset_in=2000), waited=3000)
        self.assertEqual(600, self._slept(out))
        out = self._pause(self._doc(remaining=10, reset_in=2000), twice=True)
        self.assertEqual(2, len(self._all_slept(out)))
        self.assertLessEqual(sum(self._all_slept(out)), 3600)
        self.assertIn("waited=3600", out)

    def test_cap_used_up_does_not_wait(self):
        out = self._pause(self._doc(remaining=10), waited=3600)
        self.assertIn("its cap; not pausing", out)
        self.assertIsNone(self._slept(out))

    def test_a_threshold_that_is_not_a_whole_percentage_falls_back(self):
        for bad in ("12.5", "20%", "abc", "101", "08", "020"):
            out = self._pause(self._doc(remaining=2999), percent=bad)
            self.assertIn("is not a whole percentage", out)
            self.assertIn("below 20% (3000)", out)
            self.assertIsNotNone(self._slept(out))

    def test_the_leased_projects_app_entry_is_the_one_read(self):
        doc = self._doc(remaining=9000)
        doc["apps"]["6110676"] = dict(doc["apps"]["4675512"], remaining=10, used=14990)
        self.assertIsNotNone(self._slept(self._pause(doc, leased_app="6110676")))
        self.assertIsNone(self._slept(self._pause(doc, leased_app="4675512")))

    def test_no_entry_for_the_leased_app_does_not_wait(self):
        out = self._pause(self._doc(remaining=10), leased_app="6110676")
        self.assertIn("has no reading for App 6110676; not pausing", out)
        self.assertIsNone(self._slept(out))

    def test_a_schema_1_document_counts_only_for_the_app_it_names(self):
        entry = self._doc(remaining=10)["apps"]["4675512"]
        old = dict(entry, schema=1, app_id="4675512")
        self.assertIsNotNone(self._slept(self._pause(old, leased_app="4675512")))
        out = self._pause(old, leased_app="6110676")
        self.assertIn("has no reading for App 6110676; not pausing", out)
        self.assertIsNone(self._slept(out))

    def test_no_known_app_does_not_wait(self):
        out = self._pause(self._doc(remaining=10), leased_app="")
        self.assertIn("no minter App is known", out)
        self.assertIsNone(self._slept(out))

    def test_stale_reading_does_not_wait(self):
        out = self._pause(self._doc(remaining=10, age=301))
        self.assertIn("older than 300s; not pausing", out)
        self.assertIsNone(self._slept(out))

    def test_missing_or_unreadable_document_does_not_wait(self):
        for kwargs in ({"gcloud_ok": False}, {"doc": "not json"}, {"doc": {"limit": 5000}}):
            out = self._pause(**kwargs)
            self.assertIn("not read; not pausing", out)
            self.assertIsNone(self._slept(out))

    def test_another_schema_is_unreadable(self):
        doc = self._doc(remaining=10)
        doc["schema"] = 3
        out = self._pause(doc)
        self.assertIn("not read; not pausing", out)
        self.assertIsNone(self._slept(out))

    def test_a_reading_from_the_future_or_a_far_reset_does_not_wait(self):
        for doc in (self._doc(remaining=10, age=-120), self._doc(remaining=10, reset_in=3700, age=0)):
            out = self._pause(doc)
            self.assertIn("from the future or a reset over an hour past it; not pausing", out)
            self.assertIsNone(self._slept(out))

    def test_past_reset_does_not_wait(self):
        self.assertIsNone(self._slept(self._pause(self._doc(remaining=10, reset_in=-5))))

    def test_gitlab_or_minter_off_skips_the_read(self):
        for kwargs in ({"forge_kind": "gitlab"}, {"app_id": ""}):
            out = self._pause(self._doc(remaining=10), **kwargs)
            self.assertNotIn("Minter budget", out)
            self.assertIsNone(self._slept(out))


class MinterBudgetAppTest(unittest.TestCase):
    """minter_budget_app reads hack/ci-deploy.sh's own table, so the pause
    reads the App the deploy gave the leased project's minter."""

    def _app(self, project, gitops_repo="", app_id="4675512"):
        script = "\n".join(["set -euo pipefail", _lift(r"^minter_budget_app\(\) \{.*?^\}", "minter_budget_app", re.DOTALL | re.MULTILINE), "minter_budget_app"])
        env = get_isolated_test_env(overrides={"SCRIPT_DIR": str(_ROOT / "hack"), "PROJECT_ID": project, "EVAL_GITOPS_REPO": gitops_repo, "EVAL_GITHUB_APP_ID": app_id})
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc.stdout.strip()

    def test_matches_the_deploys_row_for_each_shard(self):
        rows = [line.split()[0] for line in (_ROOT / "hack" / "eval" / "minter-apps.txt").read_text().splitlines() if line.split("#", 1)[0].strip()]
        self.assertEqual(rows[0], self._app("kube-agents-evals"))
        self.assertEqual(rows[0], self._app("kube-agents-evals-10"))
        if len(rows) > 1:
            self.assertEqual(rows[1], self._app("kube-agents-evals-11"))
        self.assertEqual(rows[min(2, len(rows) - 1)], self._app("kube-agents-evals-23"))

    def test_no_project_names_no_app(self):
        self.assertEqual("", self._app(""))

    def test_a_developers_gitops_repo_uses_the_app_as_given(self):
        self.assertEqual("999", self._app("kube-agents-evals-23", gitops_repo="me/repo", app_id="999"))


class PlacementTest(unittest.TestCase):
    def test_pause_is_in_the_launcher_before_the_fence_the_settle_and_the_unit(self):
        launcher = _lift(r"^launch_units\(\) \{.*?^\}", "launch_units", re.DOTALL | re.MULTILINE)
        pause = launcher.index('minter_budget_pause "${TASK_NAMES[IDX]} rep ${REP}"')
        self.assertLess(pause, launcher.index("fence_live_cards"))
        self.assertLess(pause, launcher.index('sleep "${pause}"'))
        self.assertLess(pause, launcher.index("run_one_unit "))
        # Inside the drifted-fixture guard: a unit that runs nothing reads nothing.
        self.assertLess(launcher.index("FIXTURE_DRIFT_DIR"), pause)
        unit = _lift(r"^run_one_unit\(\) \{.*?^\}", "run_one_unit", re.DOTALL | re.MULTILINE)
        self.assertNotIn("minter_budget_pause", unit, "a pause inside the unit would hold its locks")

    def test_the_sleep_is_waited_on_by_pid(self):
        reader = _lift(r"^minter_budget_pause\(\) \{.*?^\}", "minter_budget_pause", re.DOTALL | re.MULTILINE)
        self.assertIn('sleep "${wait}" >/dev/null 2>&1 &', reader)
        self.assertIn('wait "${pid}"', reader)
        self.assertIn('MINTER_BUDGET_SLEEP_PID="${pid}"', reader)

    def test_the_exit_trap_kills_a_pause_left_sleeping(self):
        on_exit = _lift(r"^profile_and_dump_on_exit\(\) \{.*?^\}", "profile_and_dump_on_exit", re.DOTALL | re.MULTILINE)
        self.assertIn('kill "${MINTER_BUDGET_SLEEP_PID}"', on_exit)


if __name__ == "__main__":
    unittest.main()
