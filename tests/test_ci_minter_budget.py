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

import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.testing.common import get_isolated_test_env

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_EVAL_PR = _ROOT / "hack" / "ci-eval-pr.sh"
sys.path.insert(0, str(_ROOT / "hack"))
import ci_minter_budget as budget  # noqa: E402

_TOKEN = "ghs_metadata_only_secret"
_JWT = "jwt.header.sig"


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
            return {"id": 4242}
        if path.endswith("/access_tokens"):
            return {"token": _TOKEN, "expires_at": "2030-01-01T00:00:00Z"}
        if path == "/rate_limit":
            return {"resources": {"core": dict(self.core)}}
        if path == "/installation/token" and method == "DELETE":
            return None
        raise AssertionError(f"unexpected call {method} {path}")


class PublisherTest(unittest.TestCase):
    MAPPING = {"kube-agents-evals-2": "gke-agentic/kube-agents-evals-2-infra", "kube-agents-evals": "gke-agentic/kube-agents-evals-infra"}

    def _run(self, fake, duration=0, interval=60, publish="gs://bucket/evals/minter-budget.json", jwt=None, gcloud_rc=0):
        gcloud_calls = []

        def runner(argv, **kwargs):
            gcloud_calls.append(list(argv))
            if argv[:3] == ["gcloud", "storage", "cp"]:
                self.published.append(json.loads(pathlib.Path(argv[-2]).read_text()))
            return subprocess.CompletedProcess(argv, gcloud_rc, b"", b"denied" if gcloud_rc else b"")

        self.published = []
        clock = [1_900_000_000.0]
        args = mock.Mock(app_id="4675512", publish=publish, duration=duration, interval=interval)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(budget.sweep, "api", fake.api), mock.patch.object(
            budget.sweep, "app_jwt", jwt or (lambda app_id, project, runner: _JWT)
        ), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err), mock.patch.dict(
            "os.environ", {"ARTIFACTS": self.artifacts}
        ):
            published = budget.run(
                args,
                runner=runner,
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                now=lambda: clock[0],
                mapping=self.MAPPING,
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
        for secret in (_TOKEN, _JWT):
            for where in (out, err, artifact, json.dumps(self.published), json.dumps(gcloud_calls)):
                self.assertNotIn(secret, where)

    def test_document_is_numbers_in_the_keys_the_shell_reads(self):
        fake = FakeGitHub()
        self._run(fake)
        doc = self.published[0]
        self.assertEqual(
            {"schema": 1, "app_id": "4675512", "installation_id": 4242, "limit": 15000, "used": 1200, "remaining": 13800, "reset": 2000000000, "read_at": 1900000000},
            doc,
        )
        # The shell's reader lists the five keys it needs; each must be here.
        reader = _lift(r'^minter_budget_pause\(\) \{.*?^\}', "minter_budget_pause", re.DOTALL | re.MULTILINE)
        for key in ("limit", "used", "remaining", "reset", "read_at"):
            self.assertIn(f'"{key}"', reader)
            self.assertIn(key, doc)

    def test_reads_every_interval_until_the_duration(self):
        fake = FakeGitHub()
        published, out, _, _ = self._run(fake, duration=240, interval=60)
        self.assertEqual(5, published)
        self.assertEqual(5, len(self.published))
        self.assertIn("minter budget: 13800 of 15000 left on installation 4242 (1200 used)", out)

    def test_published_without_cache(self):
        fake = FakeGitHub()
        _, _, _, gcloud_calls = self._run(fake)
        cp = [c for c in gcloud_calls if c[:3] == ["gcloud", "storage", "cp"]]
        self.assertEqual(1, len(cp))
        self.assertIn("--cache-control=no-cache", cp[0])
        self.assertEqual("gs://bucket/evals/minter-budget.json", cp[0][-1])

    def test_a_key_that_will_not_sign_moves_to_the_next_project(self):
        fake = FakeGitHub()

        def jwt(app_id, project, runner):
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

    def test_no_key_signs(self):
        fake = FakeGitHub()

        def jwt(app_id, project, runner):
            raise budget.sweep.SweepError("no signer")

        with self.assertRaises(budget.BudgetError):
            self._run(fake, jwt=jwt)


class PauseTest(unittest.TestCase):
    """minter_budget_pause, lifted out of hack/ci-eval-pr.sh with gcloud and
    sleep stubbed."""

    def _pause(self, doc=None, gcloud_ok=True, forge_kind="github", app_id="4675512", percent=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        doc_file = pathlib.Path(tmp.name, "doc.json")
        doc_file.write_text(doc if isinstance(doc, str) else json.dumps(doc or {}))
        script = "\n".join(
            [
                "set -euo pipefail",
                _lift(r"^readonly EVAL_MINTER_BUDGET_PUBLISHED=.*$", "EVAL_MINTER_BUDGET_PUBLISHED"),
                _lift(r"^EVAL_MINTER_BUDGET_MIN_PERCENT=.*$", "EVAL_MINTER_BUDGET_MIN_PERCENT"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_STALE_SECONDS=.*$", "EVAL_MINTER_BUDGET_STALE_SECONDS"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_JITTER_SECONDS=.*$", "EVAL_MINTER_BUDGET_JITTER_SECONDS"),
                _lift(r"^readonly EVAL_MINTER_BUDGET_MAX_WAIT_SECONDS=.*$", "EVAL_MINTER_BUDGET_MAX_WAIT_SECONDS"),
                f'gcloud() {{ {"cat " + str(doc_file) if gcloud_ok else "return 1"}; }}',
                'sleep() { echo "slept $1"; }',
                _lift(r"^minter_budget_pause\(\) \{.*?^\}", "minter_budget_pause", re.DOTALL | re.MULTILINE),
                'minter_budget_pause "case-a rep 1"',
                'echo "survived"',
            ]
        )
        overrides = {"EVAL_FORGE_KIND": forge_kind, "EVAL_GITHUB_APP_ID": app_id}
        if percent is not None:
            overrides["EVAL_MINTER_BUDGET_MIN_PERCENT"] = percent
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=get_isolated_test_env(overrides=overrides), check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("survived", proc.stdout, "the pause never fails the unit")
        return proc.stdout

    @staticmethod
    def _doc(remaining, limit=15000, reset_in=600, age=30):
        now = int(time.time())
        return {"schema": 1, "limit": limit, "used": limit - remaining, "remaining": remaining, "reset": now + reset_in, "read_at": now - age}

    def _slept(self, out):
        match = re.search(r"^slept (\d+)$", out, re.MULTILINE)
        return int(match.group(1)) if match else None

    def test_plenty_left_logs_and_goes_on(self):
        out = self._pause(self._doc(remaining=9000))
        self.assertIn("Minter budget (case-a rep 1): 9000 of 15000 left, 6000 used", out)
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
        out = self._pause(self._doc(remaining=10, reset_in=7200))
        self.assertEqual(3600, self._slept(out))

    def test_stale_reading_does_not_wait(self):
        out = self._pause(self._doc(remaining=10, age=301))
        self.assertIn("older than 300s; not pausing", out)
        self.assertIsNone(self._slept(out))

    def test_missing_or_unreadable_document_does_not_wait(self):
        for kwargs in ({"gcloud_ok": False}, {"doc": "not json"}, {"doc": {"limit": 5000}}):
            out = self._pause(**kwargs)
            self.assertIn("not read; not pausing", out)
            self.assertIsNone(self._slept(out))

    def test_past_reset_does_not_wait(self):
        self.assertIsNone(self._slept(self._pause(self._doc(remaining=10, reset_in=-5))))

    def test_gitlab_or_minter_off_skips_the_read(self):
        for kwargs in ({"forge_kind": "gitlab"}, {"app_id": ""}):
            out = self._pause(self._doc(remaining=10), **kwargs)
            self.assertNotIn("Minter budget", out)
            self.assertIsNone(self._slept(out))


class PlacementTest(unittest.TestCase):
    def test_pause_comes_before_the_units_first_lock_and_its_start(self):
        body = _lift(r"^run_one_unit\(\) \{.*?^\}", "run_one_unit", re.DOTALL | re.MULTILINE)
        pause = body.index('minter_budget_pause "${name} rep ${rep}"')
        self.assertLess(pause, body.index("lock_acquire"))
        self.assertLess(pause, body.index('start="$(_now_ms)"'))


if __name__ == "__main__":
    unittest.main()
