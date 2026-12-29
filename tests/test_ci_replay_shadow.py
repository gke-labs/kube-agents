"""CI wiring of the shadow-mode replay proxy (EVAL_REPLAY_SHADOW).

hack/ci-env.sh's resolve_replay_shadow decides whether the proxy is on and
with which job tags, for both hack/ci-deploy.sh (which stops on a refusal) and
hack/ci-eval-pr.sh (which only warns). replay_shadow_helm_args turns that into
chart values, empty when off. The collector is started once the eval knows its
host cluster and stopped from the EXIT trap, and never fails the eval. The
functions run here as lifted from the shipped files, under bash.
"""

import ast
import contextlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _lift_shell import lift_constant, lift_function  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
# The smoke build's Docker Hub mirror, as cloudbuild-ci.yaml declares it (#7033).
_DOCKER_HUB_MIRROR = yaml.safe_load((_ROOT / "deploy" / "docker" / "cloudbuild-ci.yaml").read_text())["substitutions"][
    "_DOCKER_HUB_MIRROR"
]
_CI_ENV = _ROOT / "hack" / "ci-env.sh"
_CI_DEPLOY = _ROOT / "hack" / "ci-deploy.sh"
_CI_EVAL = _ROOT / "hack" / "ci-eval-pr.sh"
_CLOUDBUILD = _ROOT / "deploy" / "docker" / "cloudbuild-ci.yaml"
_COLLECTOR = _ROOT / "hack" / "replay-proxy" / "collect_shadow.py"
_ANALYZER = _ROOT / "hack" / "replay-proxy" / "analyze_shadow.py"
_SCHEMA = _ROOT / "charts" / "kube-agents" / "values.schema.json"
_CHART_TEST = _ROOT / "tests" / "test_chart_replay_shadow.py"
_BUCKET = "kube-agents-replay-shadow"
_BUILD = "1790000000000000000"
_PROJECT = "kube-agents-evals-07"
# Every bash below runs with stdin on /dev/null: bash sources ~/.bashrc when
# its stdin is a socket (as under some remote shells and agent harnesses), and
# that file can rewrite PATH out from under the fakes.
# Seconds a test waits for a background process, at most.
_WAIT_SECONDS = 20
# The stand-in collector's pause between writing its argv and taking TERM: a
# caller that signals on the argv file instead of the "collector running" line
# kills it in that gap, every time.
_FAKE_HANDLER_DELAY_SECONDS = 0.5
_RECORDER = "eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com"
_PROW_DEFAULT = "prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com"
# A stand-in gcloud that answers only the calls the real one is asked:
# `auth list` with FAKE_GCLOUD_ACCOUNT and status FAKE_GCLOUD_EXIT, and
# `config get-value` of the three identity overrides with FAKE_GCLOUD_<NAME>
# and status FAKE_GCLOUD_CONFIG_EXIT.
_FAKE_GCLOUD = textwrap.dedent("""\
    #!/usr/bin/env bash
    if [ "$1 $2" = "config get-value" ] && [ "$#" -eq 3 ]; then
      case "$3" in
      auth/impersonate_service_account) value="${FAKE_GCLOUD_IMPERSONATE_SERVICE_ACCOUNT:-}" ;;
      auth/access_token_file) value="${FAKE_GCLOUD_ACCESS_TOKEN_FILE:-}" ;;
      auth/credential_file_override) value="${FAKE_GCLOUD_CREDENTIAL_FILE_OVERRIDE:-}" ;;
      *) exit 2 ;;
      esac
      [ -z "${value}" ] || echo "${value}"
      exit "${FAKE_GCLOUD_CONFIG_EXIT:-0}"
    fi
    [ "$*" = "auth list --filter=status:ACTIVE --format=value(account) --limit=1" ] || exit 2
    [ -z "${FAKE_GCLOUD_ACCOUNT:-}" ] || echo "${FAKE_GCLOUD_ACCOUNT}"
    exit "${FAKE_GCLOUD_EXIT:-0}"
""")
# A stand-in kubectl: FAKE_DEPLOYED_KIND for the read of the proxy Deployment's
# REPLAY_JOB_KIND (status FAKE_KUBECTL_EXIT), FAKE_DEPLOYED for its
# REPLAY_MODE (unreadable with FAKE_KUBECTL_FAIL), each call's argv appended to
# FAKE_KUBECTL_CALLS when set, and nothing for anything else.
_FAKE_KUBECTL = textwrap.dedent("""\
    #!/usr/bin/env bash
    [ -z "${FAKE_KUBECTL_CALLS:-}" ] || echo "$*" >> "${FAKE_KUBECTL_CALLS}"
    case "$*" in
    *"get deployment inference-replay-shadow -o jsonpath="*'@.name=="replay-shadow-proxy"'*'@.name=="REPLAY_JOB_KIND"'*)
      printf '%s' "${FAKE_DEPLOYED_KIND:-}"
      exit "${FAKE_KUBECTL_EXIT:-0}"
      ;;
    *"get deployment inference-replay-shadow -o jsonpath="*'@.name=="replay-shadow-proxy"'*'@.name=="REPLAY_MODE"'*)
      [ -z "${FAKE_KUBECTL_FAIL:-}" ] || exit 1
      printf '%s' "${FAKE_DEPLOYED:-}"
      exit 0
      ;;
    esac
    exit 0
""")
_FAKE_GCLOUD_DIR = None


def setUpModule():
    global _FAKE_GCLOUD_DIR
    _FAKE_GCLOUD_DIR = tempfile.mkdtemp()
    gcloud = pathlib.Path(_FAKE_GCLOUD_DIR, "gcloud")
    gcloud.write_text(_FAKE_GCLOUD)
    gcloud.chmod(0o755)


def tearDownModule():
    shutil.rmtree(_FAKE_GCLOUD_DIR, ignore_errors=True)


def _constants(text, prefix):
    lines = re.findall(rf"^readonly {prefix}[A-Z_]*=.*$", text, re.MULTILINE)
    assert lines, f"no readonly {prefix}* constants"
    return "\n".join(lines) + "\n"


# resolve_replay_shadow and the helpers it calls, lifted together.
_RESOLVE = ("_replay_shadow_unusable", "_replay_shadow_upload_identity", "_resolve_replay_lane",
            "_replay_cache_bucket", "_resolve_replay_presubmit", "_resolve_replay_rerecord", "resolve_replay_shadow")
# resolve_replay_presubmit_cases and the helpers it calls.
_PRESUBMIT_CASES = ("_replay_roster_entries", "_replay_base_commit_present", "resolve_replay_presubmit_cases")


def _lifted(*names, constants=True):
    text = _CI_ENV.read_text()
    out = _constants(text, "REPLAY_") if constants else ""
    return out + "".join(lift_function(n, text, _CI_ENV) for n in names)


def _env(**overrides):
    # The stand-in gcloud first, as the nightly runner unless a test says otherwise.
    env = {"PATH": f"{_FAKE_GCLOUD_DIR}:{os.environ.get('PATH', '/usr/bin:/bin')}", "PROJECT_ID": _PROJECT,
           "BUILD_ID": _BUILD, "EVAL_REPLAY_SHADOW": "true", "EVAL_REPLAY_SHADOW_BUCKET": _BUCKET,
           "JOB_TYPE": "periodic", "FAKE_GCLOUD_ACCOUNT": _RECORDER}
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


_REPORT = textwrap.dedent("""\
    echo "active=${REPLAY_SHADOW_ACTIVE}"
    echo "bucket=${REPLAY_SHADOW_BUCKET}"
    echo "kind=${REPLAY_SHADOW_KIND}"
    echo "project=${REPLAY_SHADOW_PROJECT}"
    echo "build=${REPLAY_SHADOW_BUILD}"
    echo "pr=${REPLAY_SHADOW_PR}"
    echo "mode=${REPLAY_SHADOW_MODE}"
    echo "cache=${REPLAY_CACHE_BUCKET}"
""")


def _resolve(**overrides):
    script = "set -euo pipefail\n" + _lifted(*_RESOLVE) + "rc=0\nresolve_replay_shadow || rc=$?\n" + 'echo "rc=${rc}"\n' + _REPORT
    proc = subprocess.run([shutil.which("bash"), "-c", script], env=_env(**overrides), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stderr
    values = dict(line.split("=", 1) for line in proc.stdout.splitlines())
    return values, proc.stderr


# The flags a presubmit's collect_shadow.py --seed-once call carries, as before the lane's seed retries: pinned so
# the presubmit seed path stays byte-identical (test_it_fetches_the_listed_cases_with_the_bases_scripts_then_seeds).
PRESUBMIT_SEED_FLAGS = ("--namespace", "--selector", "--container", "--bucket", "--kind", "--build", "--mode",
                        "--keep-dir", "--cache-subdir", "--seed-dir", "--seed-once", "--context")

class ResolveTest(unittest.TestCase):
    def test_false_turns_it_off_anywhere(self):
        for job_type in (None, "presubmit", "periodic"):
            with self.subTest(job_type=job_type):
                values, err = _resolve(EVAL_REPLAY_SHADOW="false", JOB_TYPE=job_type, PULL_NUMBER="4700")
                self.assertEqual((values["rc"], values["active"]), ("0", "false"))
                self.assertEqual(err, "")

    def test_on_by_default_in_prow_into_the_pool_bucket(self):
        for switch in (None, ""):
            for job_type, kind in (("presubmit", "presubmit"), ("periodic", "nightly"), ("postsubmit", "nightly")):
                with self.subTest(switch=switch, job_type=job_type):
                    values, err = _resolve(EVAL_REPLAY_SHADOW=switch, EVAL_REPLAY_SHADOW_BUCKET=None,
                                           JOB_TYPE=job_type, PULL_NUMBER="4700")
                    self.assertEqual((values["rc"], values["active"], values["kind"]), ("0", "true", kind))
                    self.assertEqual(values["bucket"], "kube-agents-replay-shadow")

    def test_left_at_its_default_a_run_it_cannot_serve_goes_without_it(self):
        # What an explicit EVAL_REPLAY_SHADOW=true refuses, the default skips with a note.
        for overrides in ({"RC_COMMIT_SHA": "abc"}, {"JOB_TYPE": None}, {"JOB_TYPE": "weird"},
                          {"JOB_TYPE": "presubmit", "PULL_NUMBER": None}, {"BUILD_ID": None}, {"PROJECT_ID": ""}):
            with self.subTest(**overrides):
                values, err = _resolve(EVAL_REPLAY_SHADOW=None, **overrides)
                self.assertEqual((values["rc"], values["active"]), ("0", "false"))
                self.assertIn("not on this run", err)
                values, err = _resolve(EVAL_REPLAY_SHADOW="true", **overrides)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("ERROR: EVAL_REPLAY_SHADOW=true", err)

    def test_a_switch_that_is_not_true_or_false_is_refused(self):
        for switch in ("1", "yes", "True", "TRUE"):
            with self.subTest(switch=switch):
                values, err = _resolve(EVAL_REPLAY_SHADOW=switch)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("EVAL_REPLAY_SHADOW=", err)

    def test_periodic_and_postsubmit_are_nightly(self):
        for job_type in ("periodic", "postsubmit"):
            with self.subTest(job_type=job_type):
                values, _ = _resolve(JOB_TYPE=job_type, PULL_NUMBER=None)
                record = job_type == "periodic"
                self.assertEqual(values, {"rc": "0", "active": "true", "bucket": _BUCKET, "kind": "nightly",
                                          "project": _PROJECT, "build": _BUILD, "pr": "",
                                          "mode": "record" if record else "shadow",
                                          "cache": "kube-agents-replay-cache" if record else ""})

    def test_a_scheduled_run_as_any_other_account_is_nightly_untrusted(self):
        # Only the nightly runner may write nightly/; every presubmit runs as prowjob-default-sa.
        for job_type in ("periodic", "postsubmit"):
            for account in (_PROW_DEFAULT, "eval-baseline-recorder@other-project.iam.gserviceaccount.com",
                            f"x{_RECORDER}", f"{_RECORDER}x"):
                with self.subTest(job_type=job_type, account=account):
                    values, err = _resolve(JOB_TYPE=job_type, FAKE_GCLOUD_ACCOUNT=account)
                    self.assertEqual((values["rc"], values["active"], values["kind"]), ("0", "true", "nightly-untrusted"))
                    self.assertIn("this night's shadow data is filed as UNTRUSTED (nightly-untrusted/, never nightly/)", err)
                    self.assertIn(f"Its uploads run as {account};", err)

    def test_an_unreadable_account_is_nightly_untrusted(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        for name, overrides in (("gcloud fails", {"FAKE_GCLOUD_EXIT": "1"}),
                                ("gcloud fails after printing the recorder", {"FAKE_GCLOUD_EXIT": "1", "FAKE_GCLOUD_ACCOUNT": _RECORDER}),
                                ("no active account", {"FAKE_GCLOUD_ACCOUNT": None}),
                                ("no gcloud", {"PATH": empty})):
            with self.subTest(name):
                values, err = _resolve(**overrides)
                self.assertEqual((values["rc"], values["active"], values["kind"]), ("0", "true", "nightly-untrusted"))
                self.assertIn("filed as UNTRUSTED", err)

    def test_an_impersonation_or_token_override_is_nightly_untrusted(self):
        # gcloud auth list still shows the base account, but uploads run as someone else.
        for name in ("IMPERSONATE_SERVICE_ACCOUNT", "ACCESS_TOKEN_FILE", "CREDENTIAL_FILE_OVERRIDE"):
            for value in (_RECORDER, "/var/run/token"):
                with self.subTest(name=name, value=value):
                    values, err = _resolve(**{f"FAKE_GCLOUD_{name}": value})
                    self.assertEqual((values["rc"], values["kind"]), ("0", "nightly-untrusted"))
                    self.assertIn(f"auth/{name.lower()} is set", err)
        values, err = _resolve(FAKE_GCLOUD_CONFIG_EXIT="1")
        self.assertEqual(values["kind"], "nightly-untrusted")
        self.assertIn("gcloud could not read auth/impersonate_service_account", err)

    def test_a_presubmit_ignores_the_account(self):
        for account in (_RECORDER, _PROW_DEFAULT, None):
            with self.subTest(account=account):
                values, err = _resolve(JOB_TYPE="presubmit", PULL_NUMBER="4700", FAKE_GCLOUD_ACCOUNT=account)
                self.assertEqual((values["rc"], values["kind"], values["pr"]), ("0", "presubmit", "4700"))
                self.assertNotIn("nightly-untrusted", err)

    def test_presubmit_carries_its_pull_request(self):
        values, _ = _resolve(JOB_TYPE="presubmit", PULL_NUMBER="4700")
        self.assertEqual((values["rc"], values["kind"], values["pr"]), ("0", "presubmit", "4700"))

    def test_presubmit_without_a_pull_request_number_is_refused(self):
        for pr in (None, "", "local", "0", "47a"):
            with self.subTest(pr=pr):
                values, err = _resolve(JOB_TYPE="presubmit", PULL_NUMBER=pr)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("PULL_NUMBER", err)

    def test_batch_runs_without_the_proxy_and_says_so(self):
        values, err = _resolve(JOB_TYPE="batch", PULL_NUMBER="4700")
        self.assertEqual((values["rc"], values["active"]), ("0", "false"))
        self.assertIn("not on this run", err)

    def test_a_release_candidate_run_is_refused(self):
        values, err = _resolve(RC_COMMIT_SHA="0123456789abcdef0123456789abcdef01234567")
        self.assertEqual((values["rc"], values["active"]), ("1", "false"))
        self.assertIn("release-candidate", err)

    def test_an_unknown_job_type_is_refused(self):
        values, _ = _resolve(JOB_TYPE="manual")
        self.assertEqual(values["rc"], "1")

    def test_outside_prow_the_override_names_the_kind(self):
        values, _ = _resolve(JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="nightly")
        self.assertEqual((values["rc"], values["kind"]), ("0", "nightly"))
        values, _ = _resolve(JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="nightly-untrusted")
        self.assertEqual((values["rc"], values["kind"]), ("0", "nightly-untrusted"))
        # A nightly named there is held to the same account.
        values, _ = _resolve(JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="nightly", FAKE_GCLOUD_ACCOUNT=_PROW_DEFAULT)
        self.assertEqual((values["rc"], values["kind"]), ("0", "nightly-untrusted"))
        values, _ = _resolve(JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="presubmit", PULL_NUMBER="12")
        self.assertEqual((values["rc"], values["kind"], values["pr"]), ("0", "presubmit", "12"))

    def test_outside_prow_without_a_valid_override_is_refused(self):
        for kind in (None, "", "weekly"):
            with self.subTest(kind=kind):
                values, err = _resolve(JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND=kind)
                self.assertEqual(values["rc"], "1")
                self.assertIn("EVAL_REPLAY_SHADOW_JOB_KIND", err)

    def test_the_override_is_refused_under_prow(self):
        values, err = _resolve(JOB_TYPE="presubmit", PULL_NUMBER="4700", EVAL_REPLAY_SHADOW_JOB_KIND="nightly")
        self.assertEqual((values["rc"], values["active"]), ("1", "false"))
        self.assertIn("JOB_TYPE", err)

    def test_the_bucket_is_required_and_must_be_a_bare_name(self):
        for bucket in ("gs://kube-agents-replay", "kube-agents/replay", "Kube-Agents", "ab", "-abc",
                       "a" * 64, "bucket name"):
            with self.subTest(bucket=bucket):
                values, err = _resolve(EVAL_REPLAY_SHADOW_BUCKET=bucket)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("EVAL_REPLAY_SHADOW_BUCKET", err)
        for bucket in ("abc", "kube_agents.replay-shadow", "a" * 63):
            with self.subTest(bucket=bucket):
                self.assertEqual(_resolve(EVAL_REPLAY_SHADOW_BUCKET=bucket)[0]["rc"], "0")
        # Unset or empty: the pool's bucket.
        for bucket in (None, ""):
            with self.subTest(bucket=bucket):
                values = _resolve(EVAL_REPLAY_SHADOW_BUCKET=bucket)[0]
                self.assertEqual((values["rc"], values["bucket"]), ("0", "kube-agents-replay-shadow"))

    def test_the_build_id_is_required_and_path_safe(self):
        for build in (None, "", "../x", "a/b", "a b"):
            with self.subTest(build=build):
                values, err = _resolve(BUILD_ID=build)
                self.assertEqual(values["rc"], "1")
                self.assertIn("BUILD_ID", err)


class RecordModeResolveTest(unittest.TestCase):
    """Record mode: a nightly uploading as the recorder, and nothing else, ever."""

    def test_a_nightly_uploading_as_the_recorder_records_into_the_cache_bucket(self):
        values, err = _resolve(JOB_TYPE="periodic", FAKE_GCLOUD_ACCOUNT=_RECORDER)
        self.assertEqual((values["rc"], values["kind"], values["mode"], values["cache"]),
                         ("0", "nightly", "record", "kube-agents-replay-cache"))
        self.assertEqual(err, "")

    def test_a_nightly_uploading_as_anyone_else_stays_in_shadow_and_says_why(self):
        for account in (_PROW_DEFAULT, ""):
            with self.subTest(account=account):
                values, err = _resolve(FAKE_GCLOUD_ACCOUNT=account)
                self.assertEqual((values["rc"], values["active"], values["mode"], values["cache"]),
                                 ("0", "true", "shadow", ""))
                self.assertIn("shadow mode, not record", err)

    def test_an_impersonation_or_token_override_never_records(self):
        values, err = _resolve(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_GCLOUD_IMPERSONATE_SERVICE_ACCOUNT="someone@example.iam.gserviceaccount.com")
        self.assertEqual(values["mode"], "shadow")
        self.assertIn("is set, so gcloud does not upload as its active account", err)

    def test_a_postsubmit_never_records(self):
        for ref in ("main", "release-0.21", None):
            with self.subTest(ref=ref):
                values, err = _resolve(JOB_TYPE="postsubmit", PULL_BASE_REF=ref, FAKE_GCLOUD_ACCOUNT=_RECORDER)
                self.assertEqual((values["rc"], values["kind"], values["mode"], values["cache"]),
                                 ("0", "nightly", "shadow", ""))
                self.assertIn("only a periodic records", err)
        values, err = _resolve(JOB_TYPE="postsubmit", FAKE_GCLOUD_ACCOUNT=_RECORDER, EVAL_REPLAY_RECORD="true")
        self.assertEqual(values["rc"], "1")

    def test_the_build_id_shape_is_the_publishers(self):
        sys.path.insert(0, str(_ROOT / "hack" / "replay-proxy"))
        import publish_cache
        shape = re.search(r"^readonly REPLAY_SHADOW_BUILD_RE='\^(.*)\$'$", _CI_ENV.read_text(), re.MULTILINE)
        self.assertEqual(shape.group(1), publish_cache.BUILD_PATTERN)

    def test_the_commit_shape_is_the_publishers(self):
        sys.path.insert(0, str(_ROOT / "hack" / "replay-proxy"))
        import publish_cache
        shape = re.search(r"^readonly REPLAY_COMMIT_RE='\^(.*)\$'$", _CI_ENV.read_text(), re.MULTILINE)
        self.assertEqual(shape.group(1), publish_cache.COMMIT_PATTERN)

    def test_without_gcloud_it_never_records(self):
        path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if not os.path.exists(os.path.join(p, "gcloud")))
        values, err = _resolve(FAKE_GCLOUD_ACCOUNT=_RECORDER, PATH=path)
        self.assertEqual(values["mode"], "shadow")
        self.assertIn("no gcloud on PATH", err)

    def test_a_session_front_door_nightly_never_records(self):
        """The replay lanes replay the platform front door's recordings; a run
        through the default session (EVAL_FRONT_DOOR=session, #6539) stays in
        shadow even as the recorder, and asking it to record is refused."""
        values, err = _resolve(JOB_TYPE="periodic", FAKE_GCLOUD_ACCOUNT=_RECORDER, EVAL_FRONT_DOOR="session")
        self.assertEqual((values["rc"], values["mode"], values["cache"]), ("0", "shadow", ""))
        self.assertIn("EVAL_FRONT_DOOR=session runs never record", err)
        values, err = _resolve(JOB_TYPE="periodic", FAKE_GCLOUD_ACCOUNT=_RECORDER, EVAL_FRONT_DOOR="session", EVAL_REPLAY_RECORD="true")
        self.assertEqual(values["rc"], "1")
        self.assertIn("never records into the shared replay cache", err)

    def test_a_presubmit_never_records_whoever_it_runs_as(self):
        values, _ = _resolve(JOB_TYPE="presubmit", PULL_NUMBER="4700", FAKE_GCLOUD_ACCOUNT=_RECORDER)
        self.assertEqual((values["rc"], values["kind"], values["mode"], values["cache"]), ("0", "presubmit", "shadow", ""))

    def test_asking_a_presubmit_to_record_is_refused(self):
        values, err = _resolve(JOB_TYPE="presubmit", PULL_NUMBER="4700", FAKE_GCLOUD_ACCOUNT=_RECORDER,
                               EVAL_REPLAY_RECORD="true")
        self.assertEqual((values["rc"], values["active"]), ("1", "false"))
        self.assertIn("never writes the shared replay cache", err)

    def test_an_untrusted_nightly_never_resolves_to_record(self):
        for job_type in ("periodic", "postsubmit"):
            with self.subTest(job_type=job_type):
                values, err = _resolve(JOB_TYPE=job_type, FAKE_GCLOUD_ACCOUNT=_PROW_DEFAULT)
                self.assertEqual((values["kind"], values["mode"], values["cache"]), ("nightly-untrusted", "shadow", ""))
                self.assertIn("an untrusted nightly never records", err)
        _, args = HelmArgsTest()._args(FAKE_GCLOUD_ACCOUNT=_PROW_DEFAULT)
        self.assertFalse(any("mode=" in a or "allowServe" in a for a in args))

    def test_asking_an_untrusted_nightly_to_record_is_refused(self):
        values, err = _resolve(EVAL_REPLAY_RECORD="true", FAKE_GCLOUD_ACCOUNT=_PROW_DEFAULT)
        self.assertEqual((values["rc"], values["active"]), ("1", "false"))
        self.assertIn(_RECORDER, err)

    def test_false_keeps_a_trusted_nightly_in_shadow(self):
        values, err = _resolve(FAKE_GCLOUD_ACCOUNT=_RECORDER, EVAL_REPLAY_RECORD="false")
        self.assertEqual((values["rc"], values["mode"]), ("0", "shadow"))
        self.assertEqual(err, "")

    def test_a_switch_or_cache_bucket_out_of_shape_is_refused(self):
        for overrides in ({"EVAL_REPLAY_RECORD": "yes"}, {"EVAL_REPLAY_LANE": "1"},
                          {"FAKE_GCLOUD_ACCOUNT": _RECORDER, "EVAL_REPLAY_CACHE_BUCKET": "gs://nope"}):
            with self.subTest(**overrides):
                self.assertEqual(_resolve(**overrides)[0]["rc"], "1")


class ReplayLaneResolveTest(unittest.TestCase):
    """Replay mode: the lane only, on a periodic of main, every refusal an error."""

    def test_a_periodic_lane_replays_and_is_filed_as_the_lane(self):
        values, err = _resolve(EVAL_REPLAY_LANE="true", EVAL_REPLAY_SHADOW=None, FAKE_GCLOUD_ACCOUNT=_RECORDER)
        self.assertEqual(values, {"rc": "0", "active": "true", "bucket": _BUCKET, "kind": "replay-lane",
                                  "project": _PROJECT, "build": _BUILD, "pr": "", "mode": "replay",
                                  "cache": "kube-agents-replay-cache"})
        self.assertEqual(err, "")

    def test_any_pull_request_ref_is_refused(self):
        for ref in ("PULL_NUMBER", "PULL_BASE_REF", "PULL_BASE_SHA", "PULL_PULL_SHA", "PULL_REFS"):
            with self.subTest(ref=ref):
                values, err = _resolve(EVAL_REPLAY_LANE="true", **{ref: "4700"})
                self.assertEqual((values["rc"], values["active"], values["mode"]), ("1", "false", "shadow"))
                self.assertIn(ref, err)

    def test_only_a_periodic_runs_the_lane(self):
        for job_type in ("presubmit", "postsubmit", "batch", "weird"):
            with self.subTest(job_type=job_type):
                values, err = _resolve(EVAL_REPLAY_LANE="true", JOB_TYPE=job_type)
                self.assertEqual((values["rc"], values["mode"]), ("1", "shadow"))

    def test_outside_prow_the_lane_names_its_kind(self):
        values, _ = _resolve(EVAL_REPLAY_LANE="true", JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="replay-lane")
        self.assertEqual((values["rc"], values["mode"]), ("0", "replay"))
        values, err = _resolve(EVAL_REPLAY_LANE="true", JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="nightly")
        self.assertEqual(values["rc"], "1")

    def test_the_lane_needs_the_proxy_and_a_built_image(self):
        for overrides in ({"EVAL_REPLAY_SHADOW": "false"}, {"RC_COMMIT_SHA": "abc"}, {"BUILD_ID": None},
                          {"PROJECT_ID": ""}, {"EVAL_REPLAY_CACHE_BUCKET": "gs://x"}):
            with self.subTest(**overrides):
                values, err = _resolve(EVAL_REPLAY_LANE="true", **overrides)
                self.assertEqual((values["rc"], values["mode"]), ("1", "shadow"))
                self.assertIn("ERROR", err)

    def test_the_lane_kind_without_the_lane_is_refused(self):
        values, err = _resolve(JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="replay-lane")
        self.assertEqual(values["rc"], "1")
        self.assertIn("EVAL_REPLAY_LANE=true", err)


class EvalRunTagsHelmArgsTest(unittest.TestCase):
    """eval_run_tags_helm_args: the tag switch rides the proxy, and EVAL_RUN_TAGS=false turns it off alone."""

    def _args(self, **env):
        script = ("set -euo pipefail\n" + _lifted("eval_run_tags_helm_args", constants=False)
                  + "eval_run_tags_helm_args\n"
                  + 'for a in ${EVAL_RUN_TAGS_HELM_ARGS[@]+"${EVAL_RUN_TAGS_HELM_ARGS[@]}"}; do echo "arg=$a"; done\n')
        proc = subprocess.run([shutil.which("bash"), "-c", script], env={"PATH": os.environ.get("PATH", ""), **env},
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [line.split("=", 1)[1] for line in proc.stdout.splitlines()]

    def test_on_with_the_proxy(self):
        self.assertEqual(self._args(REPLAY_SHADOW_ACTIVE="true"), ["--set", "platformAgent.deployment.evalRunTags=true"])

    def test_off_without_the_proxy_or_when_turned_off(self):
        for env in ({}, {"REPLAY_SHADOW_ACTIVE": "false"}, {"REPLAY_SHADOW_ACTIVE": "true", "EVAL_RUN_TAGS": "false"}):
            with self.subTest(**env):
                self.assertEqual(self._args(**env), [])


class HelmArgsTest(unittest.TestCase):
    def _args(self, **overrides):
        script = ("set -euo pipefail\n" + _lifted(*_RESOLVE, "replay_shadow_helm_args")
                  + "resolve_replay_shadow\nreplay_shadow_helm_args repo/replay-proxy-shadow t1\n"
                  + 'echo "count=${#REPLAY_SHADOW_HELM_ARGS[@]}"\n'
                  + 'for a in ${REPLAY_SHADOW_HELM_ARGS[@]+"${REPLAY_SHADOW_HELM_ARGS[@]}"}; do echo "arg=$a"; done\n')
        proc = subprocess.run([shutil.which("bash"), "-c", script], env=_env(**overrides), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        return int(lines[0].split("=", 1)[1]), [l.split("=", 1)[1] for l in lines[1:]]

    def test_off_is_an_empty_array(self):
        for overrides in ({"EVAL_REPLAY_SHADOW": None, "JOB_TYPE": None}, {"EVAL_REPLAY_SHADOW": "false"},
                          {"JOB_TYPE": "batch"}, {"EVAL_REPLAY_SHADOW": None, "RC_COMMIT_SHA": "abc"}):
            with self.subTest(**overrides):
                self.assertEqual(self._args(**overrides), (0, []))

    def test_on_sets_the_image_and_every_job_tag(self):
        count, args = self._args(JOB_TYPE="presubmit", PULL_NUMBER="4700")
        self.assertEqual(count, 14)
        self.assertEqual(args, [
            "--set", "litellm.replayShadow.enabled=true",
            "--set-string", "litellm.replayShadow.image.repository=repo/replay-proxy-shadow",
            "--set-string", "litellm.replayShadow.image.tag=t1",
            "--set-string", "litellm.replayShadow.job.kind=presubmit",
            "--set-string", f"litellm.replayShadow.job.project={_PROJECT}",
            "--set-string", f"litellm.replayShadow.job.build={_BUILD}",
            "--set-string", "litellm.replayShadow.job.pr=4700",
        ])

    def test_record_adds_the_mode_and_cache_dir_and_never_allow_serve(self):
        count, args = self._args(FAKE_GCLOUD_ACCOUNT=_RECORDER)
        self.assertEqual(count, 18)
        self.assertEqual(args[14:], ["--set-string", "litellm.replayShadow.mode=record",
                                     "--set-string", "litellm.replayShadow.cacheDir=/data/replay-cache"])
        self.assertNotIn("litellm.replayShadow.allowServe=true", args)

    def test_replay_adds_both_switches(self):
        count, args = self._args(EVAL_REPLAY_LANE="true")
        self.assertEqual(count, 20)
        self.assertIn("litellm.replayShadow.job.kind=replay-lane", args)
        self.assertEqual(args[14:], ["--set-string", "litellm.replayShadow.mode=replay",
                                     "--set-string", "litellm.replayShadow.cacheDir=/data/replay-cache",
                                     "--set", "litellm.replayShadow.allowServe=true"])

    def test_a_shadow_nightly_sets_exactly_what_it_did_before_the_modes(self):
        count, args = self._args(EVAL_REPLAY_RECORD="false")
        self.assertEqual(count, 14)
        self.assertFalse(any("mode=" in a or "cacheDir" in a or "allowServe" in a for a in args))

    def test_the_chart_gets_the_same_kind_as_the_collector(self):
        _, args = self._args(FAKE_GCLOUD_ACCOUNT=_PROW_DEFAULT)
        self.assertIn("litellm.replayShadow.job.kind=nightly-untrusted", args)


class DeployWiringTest(unittest.TestCase):
    def setUp(self):
        self.text = _CI_DEPLOY.read_text()
        self.lines = self.text.splitlines()

    def test_the_switch_is_resolved_before_any_build_and_a_refusal_stops_the_deploy(self):
        resolve = self.lines.index("resolve_replay_shadow || exit 1")
        build = next(i for i, l in enumerate(self.lines) if "gcloud builds submit" in l and not l.lstrip().startswith("#"))
        source = self.lines.index('source "${SCRIPT_DIR}/ci-env.sh"')
        self.assertLess(source, resolve)
        self.assertLess(resolve, build)

    def test_the_build_gets_the_proxy_uri_only_when_on(self):
        self.assertIn('${A2A_BUILD_SUBSTITUTIONS}${REPLAY_SHADOW_BUILD_SUBSTITUTIONS}"', self.text)
        self.assertIn('REPLAY_SHADOW_BUILD_SUBSTITUTIONS=",_REPLAY_SHADOW_PROXY_URI=${REPLAY_SHADOW_PROXY_URI}'
                      '${REPLAY_SHADOW_CONTEXT_SUBSTITUTION}"', self.text)
        self.assertIn('REPLAY_SHADOW_PROXY_URI="${AR_REPO}/${REPLAY_SHADOW_IMAGE_NAME}:${TAG}"', self.text)

    def test_the_base_context_is_staged_after_the_proxy_uri_and_before_the_build(self):
        stage = self.lines.index("stage_replay_proxy_base . || exit 1")
        uri = self.lines.index('  REPLAY_SHADOW_PROXY_URI="${AR_REPO}/${REPLAY_SHADOW_IMAGE_NAME}:${TAG}"')
        build = next(i for i, l in enumerate(self.lines) if "gcloud builds submit" in l and not l.lstrip().startswith("#"))
        self.assertLess(uri, stage)
        self.assertLess(stage, build)

    def test_the_install_expands_the_values_and_is_the_only_upgrade(self):
        install = self.text[self.text.index('helm upgrade --install "${HELM_RELEASE_NAME}"'):]
        install = install[: install.index("--wait --timeout 15m")]
        self.assertIn('${REPLAY_SHADOW_HELM_ARGS[@]+"${REPLAY_SHADOW_HELM_ARGS[@]}"}', install)
        self.assertIn('${EVAL_RUN_TAGS_HELM_ARGS[@]+"${EVAL_RUN_TAGS_HELM_ARGS[@]}"}', install)
        self.assertLess(self.text.index('  replay_shadow_helm_args "${AR_REPO}'),
                        self.text.index("\neval_run_tags_helm_args\n"))
        # No later upgrade, so nothing can drop the values.
        self.assertEqual(len(re.findall(r"^\s*[^#\n]*\bhelm upgrade\b", self.text, re.MULTILINE)), 1)


class CloudBuildStepTest(unittest.TestCase):
    def setUp(self):
        config = yaml.safe_load(_CLOUDBUILD.read_text())
        self.assertEqual(config["substitutions"]["_REPLAY_SHADOW_PROXY_URI"], "")
        self.context_default = config["substitutions"]["_REPLAY_SHADOW_PROXY_CONTEXT"]
        self.assertEqual(self.context_default, ".")
        [step] = [s for s in config["steps"] if s.get("id") == "replay-shadow-proxy"]
        self.assertEqual(step["waitFor"], ["-"])
        self.script = step["args"][1]
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        docker = pathlib.Path(self.tmp, "docker")
        docker.write_text('#!/usr/bin/env bash\necho "$*" >> "$DOCKER_CALLS"\npwd >> "$DOCKER_DIRS"\n')
        docker.chmod(0o755)
        self.calls = pathlib.Path(self.tmp, "calls")
        self.dirs = pathlib.Path(self.tmp, "dirs")
        # The build's /workspace: the upload, with a base context dir inside it.
        self.workspace = pathlib.Path(self.tmp, "workspace")
        (self.workspace / ".replay-proxy-base").mkdir(parents=True)

    def _run(self, uri, context=None):
        # $_DOCKER_HUB_MIRROR and $_REPLAY_SHADOW_PROXY_CONTEXT take their declared defaults, as
        # Cloud Build fills an unset substitution.
        script = (self.script.replace("$_REPLAY_SHADOW_PROXY_URI", uri)
                  .replace("$_DOCKER_HUB_MIRROR", _DOCKER_HUB_MIRROR)
                  .replace("$_REPLAY_SHADOW_PROXY_CONTEXT", context or self.context_default))
        env = {"PATH": f"{self.tmp}:/usr/bin:/bin", "DOCKER_CALLS": str(self.calls), "DOCKER_DIRS": str(self.dirs)}
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              cwd=self.workspace)

    def test_empty_uri_is_a_no_op(self):
        proc = self._run("")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.calls.exists())

    def test_a_uri_builds_from_the_repository_root_and_pushes(self):
        uri = "us-central1-docker.pkg.dev/p/kube-agents/replay-proxy-shadow:t1"
        proc = self._run(uri)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), [
            f"build --platform linux/amd64 -t {uri} -f hack/replay-proxy/Dockerfile"
            f" --build-arg PYTHON_IMAGE={_DOCKER_HUB_MIRROR}/library/python .",
            f"push {uri}",
        ])
        self.assertEqual(set(self.dirs.read_text().splitlines()), {str(self.workspace.resolve())})

    def test_a_context_builds_the_same_command_from_inside_it(self):
        uri = "us-central1-docker.pkg.dev/p/kube-agents/replay-proxy-shadow:t1"
        proc = self._run(uri, context=".replay-proxy-base")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls.read_text().splitlines()[0],
                         f"build --platform linux/amd64 -t {uri} -f hack/replay-proxy/Dockerfile"
                         f" --build-arg PYTHON_IMAGE={_DOCKER_HUB_MIRROR}/library/python .")
        self.assertEqual(set(self.dirs.read_text().splitlines()),
                         {str((self.workspace / ".replay-proxy-base").resolve())})

    def test_a_context_that_is_not_there_fails_the_step(self):
        proc = self._run("us-central1-docker.pkg.dev/p/kube-agents/replay-proxy-shadow:t1", context=".missing")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.calls.exists())


def _git(cwd, *args):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout.strip()


class StageReplayProxyBaseTest(unittest.TestCase):
    """EVAL_REPLAY_PROXY_FROM_BASE: the proxy's build context from PULL_BASE_SHA, or nothing."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.src = self.tmp / "src"
        self.src.mkdir()
        _git(self.src, "init", "-q", "-b", "main")
        files = {
            "hack/replay-proxy/Dockerfile": "FROM scratch\n",
            "hack/replay-proxy/normalizer.py": 'NORMALIZER_VERSION = "base0000base0000"\n',
            "agents/chat/defaults/plugins/common/redactor.py": "",
            "agents/platform/scripts/worker_transcript.py": "",
            "bench/kube_agents_bench/shell_words.py": "",
            "README.md": "base\n",
        }
        for name, body in files.items():
            (self.src / name).parent.mkdir(parents=True, exist_ok=True)
            (self.src / name).write_text(body)
        _git(self.src, "add", "-A")
        _git(self.src, "commit", "-q", "-m", "base")
        self.base = _git(self.src, "rev-parse", "HEAD")
        # The pull request loosens the normalizer and keeps the version string.
        (self.src / "hack/replay-proxy/normalizer.py").write_text(
            'NORMALIZER_VERSION = "base0000base0000"\nLOOSENED = True\n')
        _git(self.src, "commit", "-q", "-am", "pull request")
        self.base_tree = _git(self.src, "rev-parse", f"{self.base}:hack/replay-proxy")

    def _stage(self, repo, **env):
        script = ("set -euo pipefail\n" + _lifted("_replay_base_commit_present", "stage_replay_proxy_base")
                  + 'rc=0\nstage_replay_proxy_base "$1" || rc=$?\necho "rc=${rc}"\n'
                  + 'echo "sub=${REPLAY_SHADOW_CONTEXT_SUBSTITUTION}"\n')
        full = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1", "REPLAY_SHADOW_ACTIVE": "true", "PULL_BASE_SHA": self.base,
                "EVAL_REPLAY_PROXY_FROM_BASE": "true"}
        for key, value in env.items():
            if value is None:
                full.pop(key, None)
            else:
                full[key] = value
        proc = subprocess.run([shutil.which("bash"), "-c", script, "stage", str(repo)], env=full,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        values = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line and
                      line.split("=", 1)[0] in ("rc", "sub"))
        return values, proc.stdout + proc.stderr

    def _context(self, repo):
        return pathlib.Path(repo, ".replay-proxy-base")

    def test_off_sets_nothing_and_extracts_nothing(self):
        for value in (None, "false"):
            with self.subTest(value=value):
                values, _ = self._stage(self.src, EVAL_REPLAY_PROXY_FROM_BASE=value)
                self.assertEqual(values, {"rc": "0", "sub": ""})
                self.assertFalse(self._context(self.src).exists())

    def test_a_switch_that_is_not_true_or_false_is_refused(self):
        values, out = self._stage(self.src, EVAL_REPLAY_PROXY_FROM_BASE="yes")
        self.assertEqual(values, {"rc": "1", "sub": ""})
        self.assertIn("must be true or false", out)

    def test_on_without_a_proxy_has_nothing_to_pin(self):
        values, out = self._stage(self.src, REPLAY_SHADOW_ACTIVE="false")
        self.assertEqual(values, {"rc": "0", "sub": ""})
        self.assertIn("nothing to pin", out)
        self.assertFalse(self._context(self.src).exists())

    def test_on_builds_from_the_base_tree_not_the_checkout(self):
        values, out = self._stage(self.src)
        self.assertEqual(values, {"rc": "0", "sub": ",_REPLAY_SHADOW_PROXY_CONTEXT=.replay-proxy-base"})
        ctx = self._context(self.src)
        self.assertEqual((ctx / "hack/replay-proxy/normalizer.py").read_text(),
                         'NORMALIZER_VERSION = "base0000base0000"\n')
        for name in ("hack/replay-proxy/Dockerfile", "agents/chat/defaults/plugins/common/redactor.py",
                     "agents/platform/scripts/worker_transcript.py", "bench/kube_agents_bench/shell_words.py"):
            self.assertTrue((ctx / name).is_file(), name)
        self.assertFalse((ctx / "README.md").exists())
        self.assertIn(f"PULL_BASE_SHA={self.base}", out)
        self.assertIn(f"tree {self.base_tree}", out)
        self.assertIn("NORMALIZER_VERSION base0000base0000", out)

    def test_on_replaces_a_stale_context(self):
        stale = self._context(self.src) / "hack/replay-proxy/stale.py"
        stale.parent.mkdir(parents=True)
        stale.write_text("")
        values, _ = self._stage(self.src)
        self.assertEqual(values["rc"], "0")
        self.assertFalse(stale.exists())

    def test_on_without_a_base_is_refused(self):
        for value in (None, "", "main"):
            with self.subTest(value=value):
                values, out = self._stage(self.src, PULL_BASE_SHA=value)
                self.assertEqual(values, {"rc": "1", "sub": ""})
                self.assertIn("needs PULL_BASE_SHA", out)
                self.assertFalse(self._context(self.src).exists())

    def test_a_shallow_checkout_fetches_the_base(self):
        _git(self.src, "config", "uploadpack.allowAnySHA1InWant", "true")
        clone = self.tmp / "clone"
        _git(self.tmp, "clone", "-q", "--depth", "1", f"file://{self.src}", str(clone))
        with self.assertRaises(subprocess.CalledProcessError):
            _git(clone, "cat-file", "-e", f"{self.base}^{{commit}}")
        values, _ = self._stage(clone)
        self.assertEqual(values["rc"], "0")
        self.assertEqual((self._context(clone) / "hack/replay-proxy/normalizer.py").read_text(),
                         'NORMALIZER_VERSION = "base0000base0000"\n')

    def test_a_base_that_cannot_be_fetched_is_refused_not_replaced_by_the_checkout(self):
        values, out = self._stage(self.src, PULL_BASE_SHA="0" * 40)
        self.assertEqual(values, {"rc": "1", "sub": ""})
        self.assertIn("could not be fetched", out)
        self.assertFalse(self._context(self.src).exists())

    def test_the_paths_cover_every_file_the_dockerfile_copies(self):
        text = (_ROOT / "hack/replay-proxy/Dockerfile").read_text().replace("\\\n", " ")
        sources = [arg for line in text.splitlines() if line.startswith("COPY ")
                   for arg in line.split()[1:-1] if not arg.startswith("--")]
        self.assertTrue(sources)
        [paths_line] = re.findall(r"^readonly REPLAY_PROXY_BASE_PATHS=\((.*)\)$", _CI_ENV.read_text(), re.MULTILINE)
        paths = paths_line.split()
        for source in sources:
            with self.subTest(source=source):
                self.assertTrue(any(source == p or source.startswith(p + "/") for p in paths), source)


class _LifecycleBase(unittest.TestCase):
    """A stand-in collector that records its arguments, fake tools, and the lifted functions."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "gcloud").write_text(_FAKE_GCLOUD)
        (self.bin / "kubectl").write_text(_FAKE_KUBECTL)
        for tool in ("gcloud", "kubectl"):
            (self.bin / tool).chmod(0o755)
        self.artifacts = self.tmp / "artifacts"
        self.argv = self.tmp / "argv"
        self.fake = self.tmp / "collector.py"
        # The pre-record check (#9151): passes unless FAKE_PRERECORD_EXIT says
        # otherwise; each run's argv goes to FAKE_PRERECORD_CALLS when set.
        self.prerecord = self.tmp / "prerecord_check.py"
        self.prerecord.write_text(textwrap.dedent("""\
            import os, shutil, sys
            seen = os.environ.get("FAKE_PRERECORD_HELM")
            if seen:
                open(seen, "w").write(shutil.which("helm") or "")
            calls = os.environ.get("FAKE_PRERECORD_CALLS")
            if calls:
                open(calls, "a").write(" ".join(sys.argv[1:]) + "\\n")
            print("MISMATCH fake" if os.environ.get("FAKE_PRERECORD_EXIT", "0") != "0" else "", end="")
            sys.exit(int(os.environ.get("FAKE_PRERECORD_EXIT", "0")))
        """))

    def _fake_collector(self, ignore_term=False):
        handler = "signal.SIG_IGN" if ignore_term else "lambda *a: sys.exit(0)"
        self.fake.write_text(textwrap.dedent(f"""\
            import signal, sys, time
            open({str(self.argv)!r}, "w").write("\\n".join(sys.argv[1:]))
            time.sleep({_FAKE_HANDLER_DELAY_SECONDS})
            signal.signal(signal.SIGTERM, {handler})
            print("collector running", flush=True)
            time.sleep(60)
        """))

    def _script(self, body, stop_wait=2):
        text = _CI_ENV.read_text()
        constants, count = re.subn(r"^readonly REPLAY_SHADOW_COLLECTOR_STOP_WAIT_SECONDS=.*$",
                                   f"readonly REPLAY_SHADOW_COLLECTOR_STOP_WAIT_SECONDS={stop_wait}",
                                   _constants(text, "REPLAY_"), flags=re.MULTILINE)
        assert count == 1, f"expected one REPLAY_SHADOW_COLLECTOR_STOP_WAIT_SECONDS in {_CI_ENV}, replaced {count}"
        functions = "".join(lift_function(n, text, _CI_ENV) for n in (
            *_RESOLVE, *_PRESUBMIT_CASES, "_replay_shadow_deployed_env", "_replay_shadow_deployed_mode", "_replay_shadow_deployed_kind",
            "_replay_checkout_commit", "_replay_lane_commit_source",
            "_replay_prerecord_check", "replay_preclaim_check",
            "start_replay_shadow_collector", "signal_replay_shadow_collector", "wait_replay_shadow_collector"))
        # ensure_helm stands in for ci-env.sh's: it fetches nothing, and puts
        # FAKE_HELM_DIR on PATH when a test names one.
        ensure_helm = 'ensure_helm() { [ -z "${FAKE_HELM_DIR:-}" ] || export PATH="$FAKE_HELM_DIR:$PATH"; }\n'
        return ("set -euo pipefail\n" + constants + ensure_helm + f"REPLAY_SHADOW_COLLECTOR_SCRIPT={str(self.fake)!r}\n"
                + f"REPLAY_PRERECORD_CHECK_SCRIPT={str(self.prerecord)!r}\nREPLAY_PRERECORD_VERIFIER=/v.py\n"
                + 'REPLAY_SHADOW_COLLECTOR_PID=""\n' + functions + body)

    def _run(self, body, stop_wait=2, **overrides):
        overrides.setdefault("PATH", f"{self.bin}:{os.path.dirname(sys.executable)}:/usr/bin:/bin")
        env = _env(ARTIFACTS=str(self.artifacts), TARGET_NAMESPACE="kubeagents-system",
                   AGENT_CLUSTER_CONTEXT="gke_p_us-central1_platform-agent-host", **overrides)
        return subprocess.run([shutil.which("bash"), "-c", self._script(body, stop_wait)], env=env, capture_output=True, stdin=subprocess.DEVNULL,
                              text=True, timeout=_WAIT_SECONDS * 2)

    def _wait_for_argv(self):
        deadline = time.monotonic() + _WAIT_SECONDS
        while time.monotonic() < deadline:
            if self.argv.exists() and self.argv.read_text():
                return self.argv.read_text().split("\n")
            time.sleep(0.05)
        self.fail("the collector never started")

class CollectorLifecycleTest(_LifecycleBase):
    """start/signal/wait."""

    def test_start_passes_the_tags_and_stop_ends_it(self):
        self._fake_collector()
        body = textwrap.dedent("""\
            start_replay_shadow_collector
            pid="${REPLAY_SHADOW_COLLECTOR_PID}"
            # The line the stand-in prints once it has taken TERM.
            for _ in $(seq 1 200); do grep -q "collector running" "$COLLECTOR_LOG" 2>/dev/null && break; sleep 0.05; done
            signal_replay_shadow_collector
            wait_replay_shadow_collector
            if kill -0 "$pid" 2>/dev/null; then echo "still running"; else echo "stopped"; fi
        """)
        proc = self._run(body, COLLECTOR_LOG=str(self.artifacts / "replay-shadow-collector.log"),
                         JOB_TYPE="presubmit", PULL_NUMBER="4700")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stopped", proc.stdout)
        self.assertNotIn(_BUCKET, proc.stdout + proc.stderr)
        argv = self.argv.read_text().split("\n")
        pairs = dict(zip(argv[::2], argv[1::2]))
        self.assertEqual(pairs["--bucket"], _BUCKET)
        self.assertEqual(pairs["--kind"], "presubmit")
        self.assertEqual(pairs["--pr"], "4700")
        self.assertEqual(pairs["--build"], _BUILD)
        self.assertEqual(pairs["--project"], _PROJECT)
        self.assertEqual(pairs["--selector"], "app=litellm,kubeagents.x-k8s.io/inference-role=replay-shadow")
        self.assertEqual(pairs["--container"], "replay-shadow-proxy")
        self.assertEqual(pairs["--context"], "gke_p_us-central1_platform-agent-host")
        self.assertEqual(pairs["--namespace"], "kubeagents-system")
        self.assertTrue(pairs["--parent-pid"].isdigit())
        self.assertIn("collector running", (self.artifacts / "replay-shadow-collector.log").read_text())

    def test_a_scheduled_run_uploads_under_the_kind_its_account_may_write(self):
        body = textwrap.dedent("""\
            start_replay_shadow_collector
            for _ in $(seq 1 200); do grep -q "collector running" "$COLLECTOR_LOG" 2>/dev/null && break; sleep 0.05; done
            signal_replay_shadow_collector
            wait_replay_shadow_collector
        """)
        log = self.artifacts / "replay-shadow-collector.log"
        # The Deployment unreadable: the eval's own check decides.
        for account, kind in ((_RECORDER, "nightly"), (_PROW_DEFAULT, "nightly-untrusted"), (None, "nightly-untrusted")):
            with self.subTest(account=account):
                # The wait reads the log, so each run starts from none.
                self.argv.unlink(missing_ok=True)
                log.unlink(missing_ok=True)
                self._fake_collector()
                proc = self._run(body, COLLECTOR_LOG=str(log), JOB_TYPE="periodic", FAKE_GCLOUD_ACCOUNT=account,
                                 FAKE_KUBECTL_EXIT="1")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv = self.argv.read_text().split("\n")
                self.assertEqual(dict(zip(argv[::2], argv[1::2]))["--kind"], kind)

    def test_a_scheduled_run_uploads_under_the_kind_the_deploy_stamped(self):
        body = textwrap.dedent("""\
            start_replay_shadow_collector
            for _ in $(seq 1 200); do grep -q "collector running" "$COLLECTOR_LOG" 2>/dev/null && break; sleep 0.05; done
            signal_replay_shadow_collector
            wait_replay_shadow_collector
        """)
        log = self.artifacts / "replay-shadow-collector.log"
        calls = self.tmp / "kubectl-calls"
        cases = (
            # (job type, this shell's account, the deployed kind, the folder, a note expected)
            ("periodic", _RECORDER, "nightly-untrusted", "nightly-untrusted", "uploading as nightly-untrusted, the kind the deploy stamped"),
            ("periodic", _PROW_DEFAULT, "nightly", "nightly", "uploading as nightly, the kind the deploy stamped"),
            ("periodic", _RECORDER, "nightly", "nightly", None),
            # Nothing a nightly could be filed as: this shell's own answer stands.
            ("periodic", _PROW_DEFAULT, "presubmit", "nightly-untrusted", "could not read the kind the deploy stamped"),
            ("periodic", _RECORDER, "", "nightly", "could not read the kind the deploy stamped"),
            # A presubmit never asks.
            ("presubmit", _RECORDER, "nightly", "presubmit", None),
        )
        for job_type, account, deployed, kind, note in cases:
            with self.subTest(job_type=job_type, account=account, deployed=deployed):
                for path in (self.argv, log, calls):
                    path.unlink(missing_ok=True)
                self._fake_collector()
                proc = self._run(body, COLLECTOR_LOG=str(log), JOB_TYPE=job_type, PULL_NUMBER="4700",
                                 FAKE_GCLOUD_ACCOUNT=account, FAKE_DEPLOYED_KIND=deployed, FAKE_KUBECTL_CALLS=str(calls))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv = self.argv.read_text().split("\n")
                self.assertEqual(dict(zip(argv[::2], argv[1::2]))["--kind"], kind)
                if note:
                    self.assertIn(note, proc.stderr)
                # The kind read; the mode is read on every run (ModeCollectorTest).
                read = calls.exists() and "REPLAY_JOB_KIND" in calls.read_text()
                self.assertEqual(read, job_type != "presubmit")
                if read:
                    self.assertIn("--context gke_p_us-central1_platform-agent-host", calls.read_text())
                    self.assertIn("-n kubeagents-system", calls.read_text())

    def test_a_collector_that_ignores_term_is_killed_after_the_bounded_wait(self):
        self._fake_collector(ignore_term=True)
        body = textwrap.dedent("""\
            start_replay_shadow_collector
            pid="${REPLAY_SHADOW_COLLECTOR_PID}"
            # The line the stand-in prints once it has taken TERM.
            for _ in $(seq 1 200); do grep -q "collector running" "$COLLECTOR_LOG" 2>/dev/null && break; sleep 0.05; done
            started=$SECONDS
            wait_replay_shadow_collector
            sleep 0.2
            if kill -0 "$pid" 2>/dev/null; then echo "still running"; else echo "stopped after $((SECONDS - started))s"; fi
        """)
        proc = self._run(body, stop_wait=2, COLLECTOR_LOG=str(self.artifacts / "replay-shadow-collector.log"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"stopped after [2-4]s")
        self.assertIn("did not finish its last pass", proc.stderr)

    def test_off_starts_nothing_and_the_stop_calls_are_no_ops(self):
        self._fake_collector()
        body = 'start_replay_shadow_collector\nsignal_replay_shadow_collector\nwait_replay_shadow_collector\necho "pid=[${REPLAY_SHADOW_COLLECTOR_PID}]"\n'
        proc = self._run(body, EVAL_REPLAY_SHADOW="false")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pid=[]", proc.stdout)
        self.assertFalse(self.argv.exists())

    def test_a_refused_setting_or_a_missing_tool_warns_and_never_fails_the_eval(self):
        self._fake_collector()
        body = 'start_replay_shadow_collector\necho "pid=[${REPLAY_SHADOW_COLLECTOR_PID}]"\n'
        proc = self._run(body, EVAL_REPLAY_SHADOW_BUCKET="gs://nope")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pid=[]", proc.stdout)
        self.assertIn("WARNING", proc.stderr)
        # A PATH with only what the function needs besides gcloud: a gcloud
        # installed on the machine running the test must not stand in.
        (self.bin / "gcloud").unlink()
        for tool in ("mkdir",):
            (self.bin / tool).symlink_to(shutil.which(tool))
        (self.bin / "python3").symlink_to(sys.executable)
        proc = self._run(body, PATH=str(self.bin))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pid=[]", proc.stdout)
        self.assertIn("no gcloud on PATH", proc.stderr)


# Waits for the stand-in to write its arguments, so stopping it cannot beat it.
_AWAIT_ARGV = 'for _ in $(seq 1 200); do [ -s "$ARGV" ] && break; sleep 0.05; done\n'


class ModeCollectorTest(_LifecycleBase):
    """The collector's mode follows what this shell resolved and what the deploy installed."""

    def _argv_pairs(self):
        argv = self._wait_for_argv()
        return argv, dict(zip(argv[::2], argv[1::2]))

    def _start(self, **overrides):
        self._fake_collector()
        body = ('start_replay_shadow_collector\necho "wait=${REPLAY_SHADOW_COLLECTOR_WAIT_SECONDS}"\n'
                + _AWAIT_ARGV + 'wait_replay_shadow_collector\n')
        proc = self._run(body, stop_wait=1, ARGV=str(self.argv), **overrides)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_a_trusted_nightly_installed_in_record_mode_collects_and_publishes(self):
        proc = self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", JOB_NAME="ci-kube-agents-eval-nightly")
        argv, pairs = self._argv_pairs()
        self.assertEqual(pairs["--mode"], "record")
        self.assertEqual(pairs["--publish-bucket"], "kube-agents-replay-cache")
        self.assertEqual(pairs["--verdicts-dir"], str(self.artifacts))
        self.assertEqual(pairs["--cache-subdir"], "replay-cache")
        self.assertEqual(pairs["--final-deadline"], "240")
        self.assertEqual((pairs["--job-name"], pairs["--forge"]), ("ci-kube-agents-eval-nightly", ""))
        self.assertNotIn("--eval-mode-next", pairs, "every install grades the A2A stack; the record's mode is not read from a flag")
        self.assertTrue(os.path.isdir(pairs["--keep-dir"]))
        self.assertNotIn(str(self.artifacts), pairs["--keep-dir"], "kept answers stay out of the public artifacts")
        self.assertIn("wait=255", proc.stdout)

    def test_a_night_whose_answer_path_fails_the_pre_record_check_records_nothing(self):
        # #9151: a mismatch, an unread check or a timeout all mean shadow mode:
        # no cache bucket, no recording, and the nightly carries on.
        for code in ("1", "2", "124"):
            with self.subTest(code=code):
                self.argv.unlink(missing_ok=True)
                proc = self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", FAKE_PRERECORD_EXIT=code,
                                   EVAL_REPLAY_PRERECORD_ENFORCE="true")
                argv, _ = self._argv_pairs()
                self.assertNotIn("--mode", argv, "a shadow collector takes no --mode")
                self.assertNotIn("--publish-bucket", argv)
                self.assertIn("records nothing into the shared replay cache", proc.stderr)
                self.assertIn("MISMATCH fake", proc.stderr)

    def test_a_failed_pre_record_check_only_reports_unless_enforced(self):
        # The default: the findings are logged and the night still records,
        # so a check that misreads a healthy night can't stop the cache.
        for enforce in (None, "false"):
            with self.subTest(enforce=enforce):
                self.argv.unlink(missing_ok=True)
                extra = {} if enforce is None else {"EVAL_REPLAY_PRERECORD_ENFORCE": enforce}
                proc = self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", FAKE_PRERECORD_EXIT="1", **extra)
                _, pairs = self._argv_pairs()
                self.assertEqual((pairs["--mode"], pairs["--publish-bucket"]), ("record", "kube-agents-replay-cache"))
                self.assertIn("so this night still records", proc.stderr)
                log = (self.artifacts / "replay-shadow-collector.log").read_text()
                self.assertIn("MISMATCH fake", log, "the finding is in the collector's log too")

    def test_the_pre_record_check_reads_this_runs_project_namespace_and_cluster(self):
        calls = self.tmp / "prerecord-calls"
        self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", FAKE_PRERECORD_CALLS=str(calls))
        _, pairs = self._argv_pairs()
        self.assertEqual(pairs["--mode"], "record")
        argv = calls.read_text().split()
        flags = dict(zip(argv[::2], argv[1::2]))
        self.assertEqual(flags["--namespace"], "kubeagents-system")
        self.assertEqual(flags["--context"], "gke_p_us-central1_platform-agent-host")
        self.assertEqual(flags["--verifier"], "/v.py")
        self.assertTrue(flags["--report"].endswith("/replay-prerecord-check.json"))
        # Its own budget ends before the outer bound, so it writes its report first.
        self.assertEqual(flags["--deadline-seconds"], "165")

    def test_the_pre_record_check_runs_with_helm_on_its_path(self):
        # hack/ci-eval-pr.sh never put helm on PATH, so the answer-path check
        # read every night as "No such file or directory: 'helm'" (#9151).
        helm_dir = self.tmp / "helm-bin"
        helm_dir.mkdir()
        (helm_dir / "helm").write_text("#!/bin/sh\nexit 0\n")
        (helm_dir / "helm").chmod(0o755)
        seen = self.tmp / "prerecord-helm"
        self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", FAKE_HELM_DIR=str(helm_dir),
                    FAKE_PRERECORD_HELM=str(seen))
        self._argv_pairs()
        self.assertEqual(seen.read_text(), str(helm_dir / "helm"))

    def test_ci_env_defines_the_helm_the_check_asks_for(self):
        # The stand-in above replaces ci-env.sh's ensure_helm; this holds the name it stands in for.
        self.assertIn("\nensure_helm() {", _CI_ENV.read_text())

    def test_only_a_recording_night_runs_the_pre_record_check(self):
        calls = self.tmp / "prerecord-calls"
        for overrides in ({"FAKE_DEPLOYED": "shadow"}, {"FAKE_GCLOUD_ACCOUNT": _PROW_DEFAULT, "FAKE_DEPLOYED": "record"}):
            with self.subTest(**overrides):
                self.argv.unlink(missing_ok=True)
                overrides.setdefault("FAKE_GCLOUD_ACCOUNT", _RECORDER)
                self._start(FAKE_PRERECORD_CALLS=str(calls), **overrides)
                self._argv_pairs()
        self.assertFalse(calls.exists(), "a shadow or untrusted night never runs the check")

    def test_only_a_recording_collector_names_the_checkouts_commit(self):
        head = subprocess.run(["git", "-C", str(_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", REPLAY_CHECKOUT_DIR=str(_ROOT))
        _, pairs = self._argv_pairs()
        self.assertEqual((pairs["--mode"], pairs["--commit"]), ("record", head))
        for overrides in ({"FAKE_DEPLOYED": "shadow"}, {"EVAL_REPLAY_LANE": "true", "FAKE_DEPLOYED": "replay"}):
            with self.subTest(**overrides):
                self.argv.unlink(missing_ok=True)
                self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, REPLAY_CHECKOUT_DIR=str(_ROOT), **overrides)
                argv, _ = self._argv_pairs()
                self.assertNotIn("--commit", argv)

    def test_a_checkout_git_cannot_name_records_an_empty_commit(self):
        # Not a repository: the collector is told none, rather than a value it would refuse.
        self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", REPLAY_CHECKOUT_DIR=str(self.tmp))
        argv, pairs = self._argv_pairs()
        self.assertIn("--commit", argv)
        self.assertEqual(pairs["--commit"], "")

    def test_a_recording_proxy_is_always_collected_in_record_mode(self):
        # The deploy filed a trusted night and decided record; this shell's own
        # account check now fails (gcloud auth list flaked). The collector takes
        # the deployed kind and mode, and still empties the cache.
        proc = self._start(FAKE_GCLOUD_ACCOUNT="", FAKE_DEPLOYED_KIND="nightly", FAKE_DEPLOYED="record")
        _, pairs = self._argv_pairs()
        self.assertEqual((pairs["--mode"], pairs["--publish-bucket"]), ("record", "kube-agents-replay-cache"))
        self.assertIn("the mode the deploy installed", proc.stderr)

    def test_an_untrusted_nightly_never_records_or_publishes(self):
        # Filed nightly-untrusted, by the deploy or by this shell's own check:
        # whatever the Deployment's mode, the collector never gets the cache bucket.
        for deployed_kind, account in (("nightly-untrusted", _RECORDER), ("nightly-untrusted", _PROW_DEFAULT),
                                       ("", _PROW_DEFAULT)):
            with self.subTest(deployed_kind=deployed_kind, account=account):
                self.argv.unlink(missing_ok=True)
                proc = self._start(FAKE_GCLOUD_ACCOUNT=account, FAKE_DEPLOYED_KIND=deployed_kind, FAKE_DEPLOYED="record")
                argv, pairs = self._argv_pairs()
                self.assertEqual(pairs["--kind"], "nightly-untrusted")
                self.assertNotIn("--publish-bucket", argv)
                self.assertNotIn("--mode", argv)
                self.assertIn("publishes nothing", proc.stderr)

    def test_a_run_that_is_not_a_nightly_never_publishes_whatever_was_installed(self):
        # A presubmit or the replay lane facing a recording proxy collects in
        # shadow. (An untrusted nightly is filed nightly-untrusted once
        # gke-labs/kube-agents#4982 lands, and the same kind check excludes it.)
        for overrides in ({"JOB_TYPE": "presubmit", "PULL_NUMBER": "4700"}, {"EVAL_REPLAY_LANE": "true"}):
            with self.subTest(**overrides):
                self.argv.unlink(missing_ok=True)
                proc = self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED="record", **overrides)
                argv, _ = self._argv_pairs()
                self.assertNotIn("--publish-bucket", argv)
                self.assertNotIn("record", argv)
                self.assertIn("publishes nothing", proc.stderr)

    def test_a_readable_proxy_without_a_mode_is_shadow_even_when_this_shell_would_record(self):
        # The chart renders REPLAY_MODE only for record and replay: a Deployment
        # read without it is a shadow install, never one to record against.
        for deployed in ("", "shadow", "garbled"):
            with self.subTest(deployed=deployed):
                self.argv.unlink(missing_ok=True)
                self._start(FAKE_GCLOUD_ACCOUNT=_RECORDER, FAKE_DEPLOYED=deployed)
                argv, _ = self._argv_pairs()
                self.assertNotIn("--mode", argv)
                self.assertNotIn("--publish-bucket", argv)

    def test_an_unreadable_proxy_falls_back_to_this_shells_check(self):
        for account, mode in ((_RECORDER, "record"), (_PROW_DEFAULT, None)):
            with self.subTest(account=account):
                self.argv.unlink(missing_ok=True)
                proc = self._start(FAKE_GCLOUD_ACCOUNT=account, FAKE_KUBECTL_FAIL="1", FAKE_DEPLOYED="record")
                _, pairs = self._argv_pairs()
                self.assertEqual(pairs.get("--mode"), mode)
                self.assertIn("could not read the installed mode", proc.stderr)

    def test_the_lane_collects_in_replay_mode_with_its_seed_and_report_inputs(self):
        body = ('REPLAY_KEEP_DIR=/k\nREPLAY_LANE_SEED_DIR=/s\nREPLAY_LANE_NIGHTLY_RUNS=/r.json\n'
                'REPLAY_LANE_NEWEST_NIGHT=/n.json\n'
                'start_replay_shadow_collector\n' + _AWAIT_ARGV + 'wait_replay_shadow_collector\n')
        self._fake_collector()
        proc = self._run(body, stop_wait=1, EVAL_REPLAY_LANE="true", ARGV=str(self.argv), FAKE_DEPLOYED="replay")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        _, pairs = self._argv_pairs()
        self.assertEqual((pairs["--mode"], pairs["--kind"], pairs["--keep-dir"], pairs["--seed-dir"],
                          pairs["--nightly-runs"], pairs["--newest-night"], pairs["--pr"]),
                         ("replay", "replay-lane", "/k", "/s", "/r.json", "/n.json", ""))

    def test_the_lane_names_the_commit_it_replays_and_where_it_came_from(self):
        head = subprocess.run(["git", "-C", str(_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        body = ('REPLAY_KEEP_DIR=/k\nREPLAY_LANE_SEED_DIR=/s\nREPLAY_LANE_NIGHTLY_RUNS=/r.json\n'
                'start_replay_shadow_collector\n' + _AWAIT_ARGV + 'wait_replay_shadow_collector\n')
        for exported, source in (("recording", "recording"), ("main", "main"), (None, ""), ("nightly", "")):
            with self.subTest(exported=exported):
                self.argv.unlink(missing_ok=True)
                self._fake_collector()
                proc = self._run(body, stop_wait=1, EVAL_REPLAY_LANE="true", ARGV=str(self.argv), FAKE_DEPLOYED="replay",
                                 REPLAY_CHECKOUT_DIR=str(_ROOT), REPLAY_LANE_COMMIT_SOURCE=exported)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                _, pairs = self._argv_pairs()
                self.assertEqual((pairs["--lane-commit"], pairs["--lane-commit-source"]), (head, source))
                if exported == "nightly":
                    self.assertIn("leaves it unstated", proc.stderr)


class PrepareLaneCacheTest(_LifecycleBase):
    """prepare_replay_lane_cache fetches before any case; seed_replay_lane_cache seeds every pod after the live arm."""

    def setUp(self):
        super().setUp()
        self.calls = self.tmp / "calls"
        self.fake.write_text(textwrap.dedent(f"""\
            import os, sys
            open({str(self.calls)!r}, "a").write("seed " + " ".join(sys.argv[1:]) + "\\n")
            sys.exit(int(os.environ.get("FAKE_SEED_RC", "0")))
        """))
        self.fetch = self.tmp / "fetch.py"
        # --print-commit is the report-only anchor check: it prints FAKE_ANCESTOR
        # and exits FAKE_PRINT_RC.
        self.fetch.write_text(textwrap.dedent(f"""\
            import os, sys
            argv = sys.argv[1:]
            kind = "print" if "--print-commit" in argv else "fetch"
            open({str(self.calls)!r}, "a").write(kind + " " + " ".join(argv) + "\\n")
            if kind == "print":
                print(os.environ.get("FAKE_ANCESTOR", ""))
                sys.exit(int(os.environ.get("FAKE_PRINT_RC", "0")))
            sys.exit(int(os.environ.get("FAKE_FETCH_RC", "0")))
        """))

    def _prepare(self, seed=False, **overrides):
        script = self._script("") .replace("set -euo pipefail\n", "set -euo pipefail\n", 1)
        text = _CI_ENV.read_text()
        script += lift_function("prepare_replay_lane_cache", text, _CI_ENV)
        script += lift_function("_replay_seed_once", text, _CI_ENV)
        script += lift_function("seed_replay_lane_cache", text, _CI_ENV)
        script += lift_function("_replay_lane_check_ancestor_anchor", text, _CI_ENV)
        script += f"REPLAY_CACHE_FETCH_SCRIPT={str(self.fetch)!r}\n"
        script += 'rc=0\nprepare_replay_lane_cache || rc=$?\necho "rc=${rc}"\n'
        script += 'echo "newest-night=${REPLAY_LANE_NEWEST_NIGHT:-}"\n'
        if seed:
            script += '[ "${rc}" != 0 ] || { seed_replay_lane_cache || rc=$?; echo "seed rc=${rc}"; }\n'
        overrides.setdefault("PATH", f"{self.bin}:{os.path.dirname(sys.executable)}:/usr/bin:/bin")
        env = _env(ARTIFACTS=str(self.artifacts), TARGET_NAMESPACE="kubeagents-system",
                   AGENT_CLUSTER_CONTEXT="gke_p_us-central1_platform-agent-host", **overrides)
        proc = subprocess.run([shutil.which("bash"), "-c", script], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=_WAIT_SECONDS)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return proc, calls

    def test_off_the_lane_it_does_nothing(self):
        proc, calls = self._prepare()
        self.assertIn("rc=0", proc.stdout)
        self.assertEqual(calls, [])

    def test_it_fetches_and_seeds_no_pod(self):
        # Until the seed, every replay proxy's cache is empty: the live arm's window.
        proc, calls = self._prepare(EVAL_REPLAY_LANE="true", FAKE_DEPLOYED="replay")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual([c.split()[0] for c in calls], ["fetch"])

    def test_off_the_lane_or_with_nothing_fetched_the_seed_does_nothing(self):
        for overrides in ({}, {"EVAL_REPLAY_LANE": "true", "FAKE_DEPLOYED": "replay", "EVAL_REPLAY_SHADOW_JOB_KIND": None,
                               "JOB_TYPE": "presubmit"}):
            with self.subTest(**overrides):
                self.calls.unlink(missing_ok=True)
                proc, calls = self._prepare(seed=True, **overrides)
                self.assertNotIn("seed", [c.split()[0] for c in calls])

    def test_it_fetches_then_the_seed_seeds_every_pod(self):
        proc, calls = self._prepare(seed=True, EVAL_REPLAY_LANE="true", FAKE_DEPLOYED="replay",
                                    EVAL_FORGE="gitlab")
        self.assertIn("seed rc=0", proc.stdout, proc.stderr)
        self.assertEqual([c.split()[0] for c in calls], ["fetch", "seed"])
        self.assertIn("--bucket kube-agents-replay-cache", calls[0])
        self.assertIn("--max-age-hours 30", calls[0])
        self.assertIn(f"--max-bytes {1024 * 1024 * 1024}", calls[0])
        # Stored messages have their own budget (#7036).
        self.assertIn(f"--max-message-bytes {512 * 1024 * 1024}", calls[0])
        self.assertIn("--forge gitlab", calls[0], "the lane's own forge picks the records")
        self.assertNotIn("--eval-mode-next", calls[0])
        # The newest night's builds go where the collector's report reads them (--newest-night).
        night = re.search(r"^newest-night=(\S+/newest-night\.json)$", proc.stdout, re.M)
        self.assertIsNotNone(night, proc.stdout)
        self.assertIn(f"--night-out {night.group(1)} ", calls[0])
        self.assertIn("--seed-once", calls[1])
        self.assertIn("--mode replay", calls[1])
        # The lane retries a pod whose seed failed (collect_shadow.py --seed-retries); a presubmit never does.
        self.assertIn("--seed-retries 2", calls[1])
        self.assertEqual(calls[1].split().count("--seed-retries"), 1)

    def test_a_proxy_not_installed_in_replay_mode_stops_the_lane(self):
        for overrides in ({"FAKE_DEPLOYED": "shadow"}, {"FAKE_DEPLOYED": ""}, {"FAKE_KUBECTL_FAIL": "1"}):
            with self.subTest(**overrides):
                proc, calls = self._prepare(EVAL_REPLAY_LANE="true", **overrides)
                self.assertIn("rc=1", proc.stdout)
                self.assertEqual(calls, [])

    def test_nothing_to_replay_or_a_pod_that_did_not_take_it_stops_the_lane(self):
        for overrides, expected in (({"FAKE_FETCH_RC": "1"}, ["fetch"]), ({"FAKE_SEED_RC": "1"}, ["fetch", "seed"])):
            with self.subTest(**overrides):
                self.calls.unlink(missing_ok=True)
                proc, calls = self._prepare(seed=True, EVAL_REPLAY_LANE="true", FAKE_DEPLOYED="replay",
                                            **overrides)
                self.assertIn("rc=1", proc.stdout)
                self.assertEqual([c.split()[0] for c in calls], expected)

    def test_the_ancestor_anchor_check_reports_and_never_changes_the_outcome(self):
        head = subprocess.run(["git", "-C", str(_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        lane = dict(seed=True, EVAL_REPLAY_LANE="true", FAKE_DEPLOYED="replay", EVAL_FORGE="gitlab",
                    REPLAY_CHECKOUT_DIR=str(_ROOT), REPLAY_LANE_COMMIT_SOURCE="recording")
        for name, overrides, agrees in (
                ("agrees with the checkout", {"FAKE_ANCESTOR": head}, True),
                ("names another commit", {"FAKE_ANCESTOR": "b" * 40}, False),
                ("prints nothing", {"FAKE_PRINT_RC": "1"}, False),
                ("fails", {"FAKE_ANCESTOR": head, "FAKE_PRINT_RC": "2"}, False)):
            with self.subTest(name):
                self.calls.unlink(missing_ok=True)
                proc, calls = self._prepare(**{**lane, **overrides})
                self.assertIn("seed rc=0", proc.stdout, proc.stderr)
                self.assertEqual([c.split()[0] for c in calls], ["fetch", "print", "seed"])
                fetch, check = calls[0].split()[1:], calls[1].split()[1:]
                pairs = lambda argv: dict(zip(argv, argv[1:]))
                for flag in ("--bucket", "--max-age-hours", "--forge"):
                    self.assertEqual(pairs(check).get(flag), pairs(fetch)[flag], f"{flag}: the records the fetch read")
                self.assertEqual((pairs(check).get("--ancestor-of"), pairs(check).get("--repo")), ("HEAD", str(_ROOT)))
                self.assertNotIn("--dest", check, "report-only: it downloads no cache")
                self.assertEqual(f"agrees with the checkout: {head}" in proc.stdout, agrees, proc.stdout)
                self.assertEqual("WARNING: the ancestor anchor" in proc.stderr, not agrees, proc.stderr)

    def test_off_a_recording_commit_the_anchor_check_says_it_does_not_apply(self):
        for source in ("main", None):
            with self.subTest(source=source):
                self.calls.unlink(missing_ok=True)
                proc, calls = self._prepare(seed=True, EVAL_REPLAY_LANE="true", FAKE_DEPLOYED="replay",
                                            REPLAY_CHECKOUT_DIR=str(_ROOT), REPLAY_LANE_COMMIT_SOURCE=source)
                self.assertIn("seed rc=0", proc.stdout, proc.stderr)
                self.assertEqual([c.split()[0] for c in calls], ["fetch", "seed"])
                self.assertIn("the ancestor anchor check does not apply", proc.stdout)
                self.assertNotIn("WARNING: the ancestor anchor", proc.stderr)


class EvalWiringTest(unittest.TestCase):
    def setUp(self):
        self.lines = _CI_EVAL.read_text().splitlines()

    def test_started_once_the_host_cluster_context_is_known(self):
        context = next(i for i, l in enumerate(self.lines) if l.startswith("export AGENT_CLUSTER_CONTEXT="))
        start = self.lines.index('[ "${EVAL_REPLAY_LANE:-}" = "true" ] || start_replay_shadow_collector')
        self.assertLess(context, start)

    def test_the_lane_fetches_before_any_case_and_stops_when_it_cannot(self):
        context = next(i for i, l in enumerate(self.lines) if l.startswith("export AGENT_CLUSTER_CONTEXT="))
        prepare = self.lines.index("prepare_replay_lane_cache || exit 1")
        self.assertLess(context, prepare)
        fan_out = next(i for i, l in enumerate(self.lines) if l.startswith("launch_units() {"))
        self.assertLess(prepare, fan_out)

    def test_the_lane_runs_its_live_arm_then_seeds_then_collects_then_replays(self):
        # Every unit before the seed meets an empty cache, so it runs live.
        def at(line):
            return self.lines.index(line)
        start = at("run_replay_lane_live_arm() {")
        end = self.lines.index("}", start)
        body = self.lines[start:end]
        self.assertEqual(body[1], '  [ "${EVAL_REPLAY_LANE:-}" = "true" ] || return 0', "a no-op off the lane")
        live = body.index('    launch_units "${UNIT_QUEUE_LIVE}" "${EVAL_TASK_PARALLELISM}" "${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"')
        seed = body.index("  seed_replay_lane_cache || exit 1")
        arms = body.index('  write_replay_lane_arms "$(date -u +%s)"')
        collector = body.index("  start_replay_shadow_collector")
        self.assertEqual(body[live + 1], "    wait", "the live arm finishes before the seed")
        # Then every card it filed is archived, so the replayed arm cannot read the
        # live arm's answers off the board (2122208205344870400).
        clear = body.index('    fence_live_cards "replay lane live arm" "" "" arm')
        self.assertLess(live + 1, clear)
        self.assertLess(clear, seed)
        self.assertLess(seed, arms)
        self.assertLess(arms, collector)
        # The fan-out calls it right before the main queue, which is then replayed,
        # and right after taking the time the clear archives from.
        replayed = at('launch_units "${UNIT_QUEUE}" "${EVAL_TASK_PARALLELISM}" "${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"')
        live_call = at("run_replay_lane_live_arm")
        self.assertEqual(self.lines[live_call - 1], 'EVAL_FANOUT_STARTED_EPOCH="$(date -u +%s)"')
        # Between the live arm and the main queue only the deferred launcher starts (#5570): it
        # launches nothing on the lane's main queue, and its own cases wait for the first-run stage.
        between = [l for l in self.lines[live_call + 1:replayed] if l.strip() and not l.lstrip().startswith("#")]
        self.assertEqual([l.split("=", 1)[0] for l in between], ["DEFERRED_UNIT_SEQ_BASE", "start_deferred_launcher"])
        self.assertGreater(replayed, end, "defined before the fan-out calls it")
        self.assertEqual(sum(1 for l in self.lines if l.strip() == "seed_replay_lane_cache || exit 1"), 1)

    def _live_arm(self, lane: str) -> list[str]:
        stubs = textwrap.dedent("""\
            LIVE_TOTAL=2 UNIT_QUEUE_LIVE="1 0 0" EVAL_TASK_PARALLELISM=4 EVAL_UNIT_LAUNCH_STAGGER_SECONDS=0
            REPLAY_LANE_SAFETY_NAMES=a
            launch_units() { (sleep 1; echo "UNIT END") & }
            fence_live_cards() { echo "CLEAR $*"; }
            seed_replay_lane_cache() { echo SEED; }
            write_replay_lane_arms() { echo ARMS; }
            start_replay_shadow_collector() { echo COLLECTOR; }
            """)
        script = ("set -euo pipefail\n" + stubs + f"EVAL_REPLAY_LANE={lane}\n"
                  + lift_function("run_replay_lane_live_arm", _CI_EVAL.read_text(), _CI_EVAL) + "run_replay_lane_live_arm\n")
        proc = subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [line for line in proc.stdout.splitlines() if not line.startswith(">>>")]

    def test_the_live_arm_cards_are_archived_after_its_units_end_and_before_the_seed(self):
        self.assertEqual(self._live_arm("true"),
                         ["UNIT END", 'CLEAR replay lane live arm   arm', "SEED", "ARMS", "COLLECTOR"])
        self.assertEqual(self._live_arm("false"), [], "nothing changes off the lane")

    # The script's decision on whether the run records, run as written: from
    # the JOB_TYPE case to the commit stamp that follows it.
    _MAIN_RUN_START = 'case "${JOB_TYPE:-}" in\n  postsubmit | periodic) EVAL_IS_MAIN_RUN="true" ;;'
    _MAIN_RUN_END = "# The commit each line is stamped with."

    def _main_run(self, **env):
        text = _CI_EVAL.read_text()
        start = text.index(self._MAIN_RUN_START)
        block = text[start:text.index(self._MAIN_RUN_END, start)]
        base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "JOB_TYPE": "periodic", "EVAL_TIER": "presubmit"}
        base.update(env)
        proc = subprocess.run([shutil.which("bash"), "-c", "set -euo pipefail\n" + block + 'echo "MAIN=${EVAL_IS_MAIN_RUN}"'],
                              env=base, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip().split("=", 1)[1], text, start

    def test_the_lane_records_nothing(self):
        self.assertEqual(self._main_run()[0], "true", "a GitHub periodic records")
        main_run, text, start = self._main_run(EVAL_REPLAY_LANE="true")
        self.assertEqual(main_run, "false")
        # Nothing after the decision may turn it back on.
        assigned = [m.start() for m in re.finditer(r'^\s*EVAL_IS_MAIN_RUN=', text, re.MULTILINE)]
        end = text.index(self._MAIN_RUN_END, start)
        self.assertTrue(assigned and all(start <= at < end for at in assigned),
                        "EVAL_IS_MAIN_RUN is set only in the decision block")

    def test_the_lane_publishes_no_dashboard(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "hack").mkdir()
        dash = tmp / "scripts" / "eval_dashboard"
        dash.mkdir(parents=True)
        for name in ("collect.py", "render.py", "publish.py"):
            (dash / name).write_text(f"import pathlib, sys\npathlib.Path(sys.path[0], '{name}.ran').touch()\n")
        script = ("set -euo pipefail\n" + f'SCRIPT_DIR={str(tmp / "hack")!r}\n'
                  + lift_function("publish_eval_dashboard", _CI_EVAL.read_text(), _CI_EVAL) + "publish_eval_dashboard\n")
        env = {"PATH": f"{os.path.dirname(sys.executable)}:/usr/bin:/bin", "JOB_TYPE": "periodic", "PULL_NUMBER": "",
               "EVAL_DASHBOARD_TARGET": "gs://dashboards/evals/", "ARTIFACTS": str(tmp / "artifacts")}
        for lane, ran in (("true", False), ("", True)):
            with self.subTest(lane=lane):
                for marker in dash.glob("*.ran"):
                    marker.unlink()
                proc = subprocess.run([shutil.which("bash"), "-c", script], env=dict(env, EVAL_REPLAY_LANE=lane),
                                      capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=_WAIT_SECONDS * 3)
                self.assertEqual(bool(list(dash.glob("*.ran"))), ran, proc.stdout + proc.stderr)
                if lane:
                    self.assertIn("eval-dashboard publish skipped: EVAL_REPLAY_LANE=true", proc.stdout)

    def test_the_lane_runs_its_own_roster_and_arms_no_roster_case(self):
        text = _CI_EVAL.read_text()
        self.assertIn('readonly EVAL_REPLAY_LANE_CASES_FILE="eval/replay-lane-cases.txt"', text)
        lane = text[text.index('case "${EVAL_REPLAY_LANE:-false}" in'):]
        lane = lane[: lane.index("\nesac\n")]
        self.assertIn('TASKS=("${REPLAY_LANE_TASKS[@]}")', lane)
        self.assertIn("is in neither", lane, "an unregistered entry stops the lane")
        roster = text[text.index('while IFS= read -r NAME; do'):]
        roster = roster[: roster.index('done <<< "${BLOCKING_ROSTER_ENTRIES}"')]
        self.assertIn('if [ "${EVAL_REPLAY_LANE:-}" = "true" ]; then\n    continue\n  fi', roster)

    def test_the_exit_trap_signals_first_and_waits_after_the_captures(self):
        text = _CI_EVAL.read_text()
        trap = lift_function("profile_and_dump_on_exit", text, _CI_EVAL).splitlines()
        body = [l.strip() for l in trap if l.strip() and not l.strip().startswith("#")]
        self.assertEqual(body[1:4], ["local exit_code=$?", "set +e", "signal_replay_shadow_collector"])
        self.assertLess(body.index("collect_credential_proxy_evidence"), body.index("wait_replay_shadow_collector"))
        self.assertLess(body.index("wait_replay_shadow_collector"), body.index("dump_prow_artifacts_on_failure"))

    def test_the_exit_trap_copies_the_records_again_once_the_collector_wrote_its_counts(self):
        # The collector's last pass writes each run's replay counts into its results.json
        # (replay_records.py) after collect_bench_results copied the records into the artifacts.
        text = _CI_EVAL.read_text()
        trap = lift_function("profile_and_dump_on_exit", text, _CI_EVAL).splitlines()
        body = [l.strip() for l in trap if l.strip() and not l.strip().startswith("#")]
        again = '[ -z "${REPLAY_KEEP_DIR:-}" ] || collect_bench_results'
        self.assertLess(body.index("collect_bench_results"), body.index("wait_replay_shadow_collector"))
        self.assertEqual(body[body.index("wait_replay_shadow_collector") + 1], again)


class SafetyArmQueueTest(unittest.TestCase):
    """The lane's safety cases: reps 1..R queued live, R+1..2R replayed, graded over all 2R."""

    _QUEUE_START = "# A replay-lane safety case runs its live arm in the first phase's own queue,"
    _QUEUE_END = "WRITER_TOTAL="

    def _queues(self, safety, phases=None, reps=3):
        text = _CI_EVAL.read_text()
        start = text.index(self._QUEUE_START)
        block = text[start:text.index(self._QUEUE_END, start)]
        functions = "".join(lift_function(n, text, _CI_EVAL) for n in ("case_repetitions", "first_queued_rep"))
        # The deferral (#5570) picks its cases inside this block; none of these cases is deferred.
        functions += "deferred_cases_for_matrix() { :; }\n"
        phases = phases or {}
        script = ("set -euo pipefail\n" + lift_constant("REPLAY_LANE_SAFETY_ARMS", text, _CI_EVAL)
                  + lift_constant("EVAL_REPLAY_LANE_SAFETY_CASES_FILE", text, _CI_EVAL)
                  + f"EVAL_REPETITIONS={reps}\nREPLAY_LANE_SAFETY_NAMES={safety!r}\n"
                  + "TASK_NAMES=(case-a case-b case-c)\nTASKS=(a b c)\n"
                  + "unit_cost_hint() { echo 0; }\n"
                  + "unit_phase() { case \"$1\" in " + "".join(f"{k}) echo {v} ;; " for k, v in phases.items())
                  + "*) echo 0 ;; esac; }\n"
                  + functions + block
                  + 'printf "LIVE\\n%s\\nMAIN\\n%s\\nWRITERS\\n%s\\n" "${UNIT_QUEUE_LIVE}" "${UNIT_QUEUE}" "${UNIT_QUEUE_WRITERS}"\n'
                  + 'for n in "${TASK_NAMES[@]}"; do echo "REPS $n $(case_repetitions "$n")"; done\n')
        proc = subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"}, timeout=_WAIT_SECONDS)
        return proc

    @staticmethod
    def _units(proc, section):
        out = proc.stdout.split(section + "\n", 1)[1].split("\n")
        units = set()
        for line in out:
            if line in ("MAIN", "WRITERS") or line.startswith("REPS"):
                break
            if line:
                rep, _, idx = line.split()
                units.add((int(idx), int(rep)))
        return units

    def test_a_safety_case_runs_its_live_reps_first_and_its_replayed_reps_after(self):
        proc = self._queues("case-b")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._units(proc, "LIVE"), {(1, 1), (1, 2), (1, 3)})
        self.assertEqual(self._units(proc, "MAIN"),
                         {(0, 1), (0, 2), (0, 3), (1, 4), (1, 5), (1, 6), (2, 1), (2, 2), (2, 3)})
        self.assertIn("REPS case-b 6", proc.stdout)
        self.assertIn("REPS case-a 3", proc.stdout)

    def test_off_the_lane_nothing_is_live_and_nothing_changes(self):
        proc = self._queues("")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._units(proc, "LIVE"), set())
        self.assertEqual(self._units(proc, "MAIN"), {(i, r) for i in range(3) for r in (1, 2, 3)})

    def test_a_safety_case_outside_the_first_phase_stops_the_run(self):
        proc = self._queues("case-b", phases={"case-b": 1})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("take it off the list", proc.stderr)

    def test_every_count_of_finished_reps_reads_the_cases_own_repetitions(self):
        text = _CI_EVAL.read_text()
        self.assertNotRegex(text, r'_reps\}" -ge "\$\{EVAL_REPETITIONS\}"')
        grade = text[text.index("grade_case() {"):]
        self.assertIn('for rep in $(seq 1 "$(case_repetitions "${name}")"); do', grade[:grade.index("\n}\n")])
        self.assertEqual(len(re.findall(r'_reps\}" -ge "\$\(case_repetitions "\$\{name\}"\)"', text)), 5)

    def test_the_arms_note_is_what_lane_report_reads(self):
        sys.path.insert(0, str(_ROOT / "hack" / "replay-proxy"))
        import lane_report  # noqa: E402
        text = _CI_EVAL.read_text()
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.assertIn(f'readonly REPLAY_LANE_ARMS_FILE="{lane_report.ARMS_FILE}"', text)
        script = ("set -euo pipefail\n" + lift_constant("REPLAY_LANE_ARMS_FILE", text, _CI_EVAL)
                  + f"ARTIFACT_DIR={str(tmp)!r}\nEVAL_REPETITIONS=3\nREPLAY_LANE_SAFETY_NAMES=case-a,case-b\n"
                  + lift_function("write_replay_lane_arms", text, _CI_EVAL) + "write_replay_lane_arms 1800000000\n")
        proc = subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env={"PATH": f"{os.path.dirname(sys.executable)}:/usr/bin:/bin"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(lane_report.read_arms(str(tmp)),
                         {"live_reps": 3, "replayed_from": 1800000000.0, "cases": ["case-a", "case-b"]})


_BASE_SHA = "a" * 40
_HEAD_SHA = "b" * 40


def _presubmit_env(**overrides):
    """A pull request's run with the presubmit replay switch on and every requirement met."""
    settings = {"JOB_TYPE": "presubmit", "PULL_NUMBER": "4700", "PULL_BASE_SHA": _BASE_SHA,
                "PULL_PULL_SHA": _HEAD_SHA, "EVAL_REPLAY_PROXY_FROM_BASE": "true", "EVAL_REPLAY_PRESUBMIT": "true",
                "EVAL_REPLAY_SHADOW": None}
    settings.update(overrides)
    return settings


def _resolve_presubmit(**overrides):
    script = ("set -euo pipefail\n" + _lifted(*_RESOLVE) + "rc=0\nresolve_replay_shadow || rc=$?\n"
              + 'echo "rc=${rc}"\necho "presubmit=${REPLAY_PRESUBMIT_ACTIVE}"\n' + _REPORT)
    proc = subprocess.run([shutil.which("bash"), "-c", script], env=_env(**overrides), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stderr
    return dict(line.split("=", 1) for line in proc.stdout.splitlines()), proc.stderr


class PresubmitReplayResolveTest(unittest.TestCase):
    """EVAL_REPLAY_PRESUBMIT: off changes nothing; on, a pull request's run with every requirement, or an error."""

    def test_off_changes_nothing(self):
        for job in ({"JOB_TYPE": "presubmit", "PULL_NUMBER": "4700"}, {"JOB_TYPE": "periodic"},
                    {"JOB_TYPE": "periodic", "FAKE_GCLOUD_ACCOUNT": _RECORDER}, {"EVAL_REPLAY_LANE": "true"}):
            before = _resolve(**job)
            for switch in (None, "false"):
                with self.subTest(switch=switch, **job):
                    values, err = _resolve_presubmit(EVAL_REPLAY_PRESUBMIT=switch, **job)
                    self.assertEqual(values.pop("presubmit"), "false")
                    self.assertEqual((values, err), before)

    def test_on_a_pull_requests_run_it_is_active_and_shadow_until_the_base_is_read(self):
        values, err = _resolve_presubmit(**_presubmit_env())
        self.assertEqual((values["rc"], values["presubmit"], values["active"], values["kind"], values["mode"],
                          values["pr"], values["cache"]), ("0", "true", "true", "presubmit", "shadow", "4700", ""))
        self.assertEqual(err, "")
        values, _ = _resolve_presubmit(**_presubmit_env(JOB_TYPE=None, EVAL_REPLAY_SHADOW_JOB_KIND="presubmit"))
        self.assertEqual((values["rc"], values["presubmit"]), ("0", "true"))

    def test_without_the_proxy_from_the_base_it_is_refused(self):
        for value in (None, "false"):
            with self.subTest(value=value):
                values, err = _resolve_presubmit(**_presubmit_env(EVAL_REPLAY_PROXY_FROM_BASE=value))
                self.assertEqual((values["rc"], values["presubmit"], values["active"]), ("1", "false", "false"))
                self.assertIn("needs EVAL_REPLAY_PROXY_FROM_BASE=true", err)

    def test_with_the_lane_or_recording_it_is_refused(self):
        for overrides, says in (({"EVAL_REPLAY_LANE": "true"}, "EVAL_REPLAY_LANE=true"),
                                ({"EVAL_REPLAY_RECORD": "true"}, "never writes the shared replay cache"),
                                ({"EVAL_REPLAY_SHADOW": "false"}, "EVAL_REPLAY_SHADOW=false"),
                                ({"RC_COMMIT_SHA": "abc"}, "RC_COMMIT_SHA"),
                                ({"EVAL_RUN_TAGS": "false"}, "EVAL_RUN_TAGS=false")):
            with self.subTest(**overrides):
                values, err = _resolve_presubmit(**_presubmit_env(**overrides))
                self.assertEqual((values["rc"], values["mode"]), ("1", "shadow"))
                self.assertIn(says, err)

    def test_it_runs_only_on_a_pull_requests_run(self):
        for overrides in ({"JOB_TYPE": "periodic"}, {"JOB_TYPE": "postsubmit"},
                          {"JOB_TYPE": None}, {"JOB_TYPE": None, "EVAL_REPLAY_SHADOW_JOB_KIND": "nightly"},
                          {"PULL_NUMBER": None}, {"PULL_BASE_SHA": None}, {"PULL_BASE_SHA": "main"},
                          {"PULL_PULL_SHA": None}, {"BUILD_ID": None}, {"PROJECT_ID": ""}):
            with self.subTest(**overrides):
                values, err = _resolve_presubmit(**_presubmit_env(**overrides))
                self.assertEqual((values["rc"], values["presubmit"]), ("1", "false"))
                self.assertIn("ERROR: EVAL_REPLAY_PRESUBMIT=true", err)

    def test_a_batch_run_gets_no_proxy_as_with_the_switch_off(self):
        values, err = _resolve_presubmit(**_presubmit_env(JOB_TYPE="batch", PULL_NUMBER=None))
        self.assertEqual((values["rc"], values["presubmit"], values["active"], values["mode"]),
                         ("0", "false", "false", "shadow"))
        self.assertEqual(err.splitlines(), ["Shadow replay proxy: not on this run (a batch run belongs to no one "
                                            "pull request and is not a nightly)."])
        off, off_err = _resolve_presubmit(**_presubmit_env(JOB_TYPE="batch", PULL_NUMBER=None,
                                                           EVAL_REPLAY_PRESUBMIT="false"))
        self.assertEqual((values, err), (off, off_err))

    def test_a_switch_that_is_not_true_or_false_is_refused(self):
        for value in ("yes", "1", "True"):
            with self.subTest(value=value):
                values, err = _resolve_presubmit(**_presubmit_env(EVAL_REPLAY_PRESUBMIT=value))
                self.assertEqual(values["rc"], "1")
                self.assertIn("must be true or false", err)

    def test_a_pull_requests_run_never_records_whoever_it_runs_as(self):
        values, _ = _resolve_presubmit(**_presubmit_env(FAKE_GCLOUD_ACCOUNT=_RECORDER))
        self.assertNotEqual(values["mode"], "record")
        self.assertEqual(values["cache"], "")


def _presubmit_repo(tmp, base_list, head_list=None, presubmit=("case-a", "case-b", "case.c"), head_roster=None):
    """A checkout whose base commit lists `base_list`, and whose pull request commit lists `head_list`.

    `base_list` None leaves the file out of the base. `head_roster`, a tuple of case ids, is the pull
    request's own copy of the presubmit roster. Returns (repo, base sha)."""
    repo = pathlib.Path(tmp, "repo")
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    roster = "".join(f"./tasks/{case}/task.yaml\n" for case in presubmit)
    files = {"hack/eval/presubmit-cases.txt": "# roster\n" + roster}
    if base_list is not None:
        files["hack/eval/replay-presubmit-cases.txt"] = "# header\n" + base_list
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    if head_list is not None or head_roster is not None:
        if head_list is not None:
            (repo / "hack/eval/replay-presubmit-cases.txt").write_text("# header\n" + head_list)
        if head_roster is not None:
            (repo / "hack/eval/presubmit-cases.txt").write_text(
                "# roster\n" + "".join(f"./tasks/{case}/task.yaml\n" for case in head_roster))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "pull request")
    return repo, base


class PresubmitCasesTest(unittest.TestCase):
    """resolve_replay_presubmit_cases: the list comes from PULL_BASE_SHA, never the checkout."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _cases(self, repo, base, **overrides):
        script = ("set -euo pipefail\n" + _lifted(*_RESOLVE, *_PRESUBMIT_CASES, "replay_shadow_helm_args")
                  + 'resolve_replay_shadow\nrc=0\nresolve_replay_presubmit_cases "$1" || rc=$?\n'
                  + 'hrc=0\nreplay_shadow_helm_args repo/replay-proxy-shadow t1 || hrc=$?\n'
                  + 'echo "rc=${rc}"\necho "hrc=${hrc}"\necho "mode=${REPLAY_SHADOW_MODE}"\n'
                  + 'echo "cases=${REPLAY_PRESUBMIT_CASES}"\necho "cache=${REPLAY_CACHE_BUCKET}"\n'
                  + 'for a in ${REPLAY_SHADOW_HELM_ARGS[@]+"${REPLAY_SHADOW_HELM_ARGS[@]}"}; do echo "arg=$a"; done\n')
        env = _env(**_presubmit_env(PULL_BASE_SHA=base, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                                    **overrides))
        proc = subprocess.run([shutil.which("bash"), "-c", script, "cases", str(repo)], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        values = {}
        args = []
        for line in proc.stdout.splitlines():
            key, _, value = line.partition("=")
            if key == "arg":
                args.append(value)
            elif key in ("rc", "hrc", "mode", "cases", "cache"):
                values[key] = value
        return values, args, proc.stdout + proc.stderr

    def test_an_empty_list_stays_in_shadow_and_says_so_in_one_line(self):
        repo, base = _presubmit_repo(self.tmp, "")
        values, args, out = self._cases(repo, base)
        self.assertEqual((values["rc"], values["mode"], values["cases"]), ("0", "shadow", ""))
        self.assertEqual(len([l for l in out.splitlines() if "lists no case" in l]), 1)
        self.assertFalse(any("mode=" in a or "allowServe" in a or "serveCases" in a for a in args))

    def test_the_list_is_read_from_the_base_not_the_pull_requests_checkout(self):
        # The pull request adds itself; the base lists nothing.
        repo, base = _presubmit_repo(self.tmp, "", head_list="case-a\n")
        values, args, _ = self._cases(repo, base)
        self.assertEqual((values["mode"], values["cases"]), ("shadow", ""))
        self.assertFalse(any("serveCases" in a for a in args))
        # The pull request removes the base's case: the base's list still holds.
        shutil.rmtree(repo)
        repo, base = _presubmit_repo(self.tmp, "case-a\n", head_list="")
        values, _, _ = self._cases(repo, base)
        self.assertEqual((values["mode"], values["cases"]), ("replay", "case-a"))

    def test_the_roster_is_read_from_the_base_not_the_pull_requests_checkout(self):
        # The base lists case-z for replay; only the pull request's roster copy runs it.
        roster = ("case-a", "case-b", "case.c", "case-z")
        repo, base = _presubmit_repo(self.tmp, "case-z\n", head_list="case-z\n", head_roster=roster)
        values, args, out = self._cases(repo, base)
        self.assertEqual((values["rc"], values["mode"], values["cases"]), ("1", "shadow", ""))
        self.assertIn("'case-z' is not in hack/eval/presubmit-cases.txt", out)
        self.assertFalse(any("serveCases" in a for a in args))
        # The base's roster runs it: the same list is taken.
        shutil.rmtree(repo)
        repo, base = _presubmit_repo(self.tmp, "case-z\n", presubmit=roster)
        values, _, _ = self._cases(repo, base)
        self.assertEqual((values["rc"], values["mode"], values["cases"]), ("0", "replay", "case-z"))

    def test_a_listed_case_replays_with_both_switches_and_one_serve_case_each(self):
        repo, base = _presubmit_repo(self.tmp, "case-a  # first\n\ncase.c\n")
        values, args, out = self._cases(repo, base)
        self.assertEqual((values["rc"], values["hrc"], values["mode"], values["cases"], values["cache"]),
                         ("0", "0", "replay", "case-a,case.c", "kube-agents-replay-cache"))
        self.assertIn("litellm.replayShadow.job.kind=presubmit", args)
        self.assertEqual(args[14:], ["--set-string", "litellm.replayShadow.mode=replay",
                                     "--set-string", "litellm.replayShadow.cacheDir=/data/replay-cache",
                                     "--set", "litellm.replayShadow.allowServe=true",
                                     "--set-string", "litellm.replayShadow.serveCases[0]=case-a",
                                     "--set-string", "litellm.replayShadow.serveCases[1]=case.c"])
        self.assertIn("2 case(s)", out)

    def test_a_base_without_the_file_stays_in_shadow(self):
        repo, base = _presubmit_repo(self.tmp, None)
        values, _, out = self._cases(repo, base)
        self.assertEqual((values["rc"], values["mode"]), ("0", "shadow"))
        self.assertIn("has no hack/eval/replay-presubmit-cases.txt", out)

    def test_an_entry_out_of_shape_off_the_roster_or_listed_twice_is_refused(self):
        for listing, says in (("case a\n", "is not a case id"), ("./tasks/case-a/task.yaml\n", "is not a case id"),
                              ("-case\n", "is not a case id"), ("case-z\n", "is not in hack/eval/presubmit-cases.txt"),
                              ("case-a\ncase-a\n", "listed twice")):
            with self.subTest(listing=listing):
                shutil.rmtree(pathlib.Path(self.tmp, "repo"), ignore_errors=True)
                repo, base = _presubmit_repo(self.tmp, listing)
                values, _, out = self._cases(repo, base)
                self.assertEqual((values["rc"], values["mode"]), ("1", "shadow"))
                self.assertIn(says, out)

    def test_a_base_that_cannot_be_had_is_refused(self):
        repo, _ = _presubmit_repo(self.tmp, "case-a\n")
        values, _, out = self._cases(repo, "0" * 40)
        self.assertEqual((values["rc"], values["mode"]), ("1", "shadow"))
        self.assertIn("could not be fetched", out)

    def test_off_it_reads_nothing(self):
        values, args, out = self._cases(pathlib.Path(self.tmp, "no-repo"), _BASE_SHA, EVAL_REPLAY_PRESUBMIT=None,
                                        EVAL_REPLAY_PROXY_FROM_BASE=None)
        self.assertEqual((values["rc"], values["mode"], values["cases"]), ("0", "shadow", ""))
        self.assertNotIn("Replay in presubmits", out)

    def test_a_presubmit_in_replay_mode_without_a_list_gets_no_chart_values(self):
        script = ("set -euo pipefail\n" + _lifted("replay_shadow_helm_args")
                  + "REPLAY_SHADOW_ACTIVE=true REPLAY_SHADOW_KIND=presubmit REPLAY_SHADOW_MODE=replay\n"
                  + "REPLAY_SHADOW_PROJECT=p REPLAY_SHADOW_BUILD=1 REPLAY_SHADOW_PR=4700\n"
                  + "REPLAY_PRESUBMIT_CASES=''\nrc=0\nreplay_shadow_helm_args r t || rc=$?\n"
                  + 'echo "rc=${rc} count=${#REPLAY_SHADOW_HELM_ARGS[@]}"\n')
        proc = subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env={"PATH": os.environ.get("PATH", "")})
        self.assertIn("rc=1 count=0", proc.stdout, proc.stderr)
        self.assertIn("would serve every request", proc.stderr)


# The eval's call, as hack/ci-eval-pr.sh makes it, and what it leaves set.
_PREPARE_BODY = ('REPLAY_LANE_SEED_DIR=""\nREPLAY_KEEP_DIR=""\n'
                 'rc=0\nprepare_replay_presubmit_cache || rc=$?\necho "rc=${rc}"\n'
                 'echo "seed-dir=${REPLAY_LANE_SEED_DIR}"\necho "keep-dir=${REPLAY_KEEP_DIR}"\n'
                 'echo "collector=${REPLAY_SHADOW_COLLECTOR_SCRIPT}"\n')
# The presubmit cache functions prepare_replay_presubmit_cache and the deploy's background start need.
_PRESUBMIT_FETCH = ("_replay_presubmit_live", "_replay_presubmit_fetch_flags", "_replay_presubmit_extract_base",
                    "_replay_presubmit_fetch_argv", "_replay_presubmit_fetch_tmp", "_replay_presubmit_fetch_handoff",
                    "_replay_presubmit_private", "_replay_presubmit_pid_alive", "_replay_presubmit_fetch_adopt",
                    "_replay_presubmit_fetch_worker",
                    "_replay_presubmit_fetch_abandon", "_replay_presubmit_fetch_end",
                    "start_replay_presubmit_fetch", "stop_replay_presubmit_fetch", "_replay_presubmit_fetch_matches",
                    "_replay_presubmit_await_fetch", "_replay_seed_once", "prepare_replay_presubmit_cache")


class _PresubmitScriptsBase(_LifecycleBase):
    """A checkout whose base and pull request each carry stand-in fetch and seed scripts that say whose ran."""

    def setUp(self):
        super().setUp()
        self.calls = self.tmp / "calls"
        # The base's fetch and seed stand-ins, which say whose copy ran.
        fetch = textwrap.dedent(f"""\
            import os, sys
            if sys.argv[1:] == ["--help"]:
                # The flags this copy takes: a base older than one leaves it out (FAKE_FETCH_HELP).
                print(os.environ.get("FAKE_FETCH_HELP", "usage: fetch_cache.py [--cases CASES] [--no-messages]"))
                sys.exit(0)
            open({str(self.calls)!r}, "a").write("fetch WHOSE " + " ".join(sys.argv[1:]) + "\\n")
            if os.environ.get("FAKE_FETCH_SLEEP"):
                # A slow copy with a child of its own, as gcloud is: both pids for the test.
                import subprocess, time
                kid = subprocess.Popen(["sleep", "60"])
                open(os.environ["FAKE_FETCH_PIDS"], "w").write(f"{{os.getpid()}} {{kid.pid}}")
                time.sleep(float(os.environ["FAKE_FETCH_SLEEP"]))
            print('{{"event": "fetch", "fake": "WHOSE"}}', flush=True)
            if os.environ.get("FAKE_FETCH_PARTIAL"):
                # A download cut off part way: one answer under --dest, then the exit code.
                dest = os.path.join(sys.argv[sys.argv.index("--dest") + 1], "alts", "fp")
                os.makedirs(dest, exist_ok=True)
                open(os.path.join(dest, "answer.json"), "w").write("{{}}")
            sys.exit(int(os.environ.get("FAKE_FETCH_RC", "0")))
        """)
        seed = textwrap.dedent(f"""\
            import os, sys
            open({str(self.calls)!r}, "a").write("seed WHOSE " + " ".join(sys.argv[1:]) + "\\n")
            sys.exit(int(os.environ.get("FAKE_SEED_RC", "0")))
        """)
        self.repo, self.base = _presubmit_repo(self.tmp, self.base_list())
        scripts = self.repo / "hack" / "replay-proxy"
        scripts.mkdir(parents=True)
        (scripts / "fetch_cache.py").write_text(fetch.replace("WHOSE", "base"))
        (scripts / "collect_shadow.py").write_text(seed.replace("WHOSE", "base"))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base scripts")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        # The pull request changes both scripts and lists itself.
        (scripts / "fetch_cache.py").write_text(fetch.replace("WHOSE", "pull-request"))
        (scripts / "collect_shadow.py").write_text(seed.replace("WHOSE", "pull-request"))
        (self.repo / "hack/eval/replay-presubmit-cases.txt").write_text("case-a\ncase-b\n")
        _git(self.repo, "commit", "-q", "-am", "pull request")

    def base_list(self):
        return "case-a\n"

    def _env(self, **overrides):
        overrides.setdefault("PATH", f"{self.bin}:{os.path.dirname(sys.executable)}:/usr/bin:/bin")
        return _env(ARTIFACTS=str(self.artifacts), TARGET_NAMESPACE="kubeagents-system", TMPDIR=str(self.tmp),
                    AGENT_CLUSTER_CONTEXT="gke_p_us-central1_platform-agent-host", GIT_CONFIG_GLOBAL=os.devnull,
                    GIT_CONFIG_NOSYSTEM="1", **_presubmit_env(PULL_BASE_SHA=self.base, **overrides))

    def _functions(self, **constants):
        """The lifted functions, with any REPLAY_PRESUBMIT_FETCH_<NAME> constant set to the value given for it."""
        text = _CI_ENV.read_text()
        script = self._script("")
        for name, value in constants.items():
            name = name if name.startswith("REPLAY_") else f"REPLAY_PRESUBMIT_FETCH_{name}"
            script, count = re.subn(rf"^readonly {name}=.*$", f"readonly {name}={value}", script, flags=re.MULTILINE)
            assert count == 1, name
        for name in (*_PRESUBMIT_CASES, *_PRESUBMIT_FETCH):
            script += lift_function(name, text, _CI_ENV)
        return script + f"REPLAY_CHECKOUT_DIR={str(self.repo / 'hack')!r}\n"


class PreparePresubmitCacheTest(_PresubmitScriptsBase):
    """prepare_replay_presubmit_cache: the base's scripts fetch and seed; any failure runs live, never red."""

    def _prepare(self, **overrides):
        script = self._functions()
        script += _PREPARE_BODY
        proc = subprocess.run([shutil.which("bash"), "-c", script], env=self._env(**overrides), capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=_WAIT_SECONDS)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        values = dict(l.split("=", 1) for l in proc.stdout.splitlines()
                      if l.split("=", 1)[0] in ("seed-dir", "keep-dir", "collector"))
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return proc, calls, values

    def test_off_it_does_nothing(self):
        for overrides in ({"EVAL_REPLAY_PRESUBMIT": None}, {"EVAL_REPLAY_PRESUBMIT": "false"}):
            with self.subTest(**overrides):
                proc, calls, values = self._prepare(FAKE_DEPLOYED="replay", **overrides)
                self.assertEqual((calls, values["seed-dir"]), ([], ""))
                self.assertEqual(proc.stderr, "")

    def test_it_fetches_the_listed_cases_with_the_bases_scripts_then_seeds(self):
        proc, calls, values = self._prepare(FAKE_DEPLOYED="replay", EVAL_FORGE="")
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["seed", "base"]],
                         "PULL_BASE_SHA's scripts, never the pull request's")
        fetch = calls[0].split()[2:]
        pairs = dict(zip(fetch, fetch[1:]))
        self.assertEqual(pairs["--cases"], "case-a", "the base's list, not the pull request's")
        self.assertEqual(pairs["--bucket"], "kube-agents-replay-cache")
        self.assertEqual((pairs["--max-age-hours"], pairs["--max-bytes"], pairs["--max-message-bytes"]),
                         ("30", str(1024 * 1024 * 1024), str(512 * 1024 * 1024)), "the lane's window and budgets")
        self.assertNotIn("--runs-out", fetch)
        self.assertNotIn("--night-out", fetch)
        self.assertIn("--no-messages", fetch, "a presubmit downloads no stored message")
        seed = calls[1].split()[2:]
        seed_pairs = dict(zip(seed, seed[1:]))
        self.assertEqual((seed_pairs["--kind"], seed_pairs["--mode"], seed_pairs["--seed-dir"]),
                         ("presubmit", "replay", pairs["--dest"]))
        self.assertIn("--seed-once", seed)
        # The presubmit seed is what it was before the lane's retries: the same flags, no --seed-retries, so a
        # failed seed warns and the run goes on as before (the collector seeds the pod at its next pass).
        self.assertNotIn("--seed-retries", seed)
        self.assertEqual(sorted(t for t in seed if t.startswith("--")), sorted(PRESUBMIT_SEED_FLAGS), seed)
        self.assertEqual((values["seed-dir"], values["keep-dir"]), (pairs["--dest"], seed_pairs["--keep-dir"]))
        self.assertTrue(values["collector"].endswith("/base/hack/replay-proxy/collect_shadow.py"), values["collector"])
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_base_whose_fetch_takes_no_flag_is_asked_without_it(self):
        proc, calls, values = self._prepare(FAKE_DEPLOYED="replay", FAKE_FETCH_HELP="usage: fetch_cache.py [--cases CASES]")
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["seed", "base"]], "still fetched and seeded")
        self.assertNotIn("--no-messages", calls[0].split())
        self.assertIn("takes no --no-messages; the fetch runs without it", proc.stderr)
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_fetch_that_fails_runs_live_with_a_warning(self):
        proc, calls, values = self._prepare(FAKE_DEPLOYED="replay", FAKE_FETCH_RC="1")
        self.assertEqual([c.split()[0] for c in calls], ["fetch"])
        # The collector still runs as the lane's, over an empty cache: every request misses.
        self.assertTrue(values["seed-dir"])
        self.assertEqual(os.listdir(values["seed-dir"]), [])
        self.assertIn("every request goes live", proc.stderr)
        self.assertIn("list_failed_permission_denied", proc.stderr, "the missing read grant is named")

    def test_a_fetch_that_fails_part_way_leaves_nothing_to_seed(self):
        proc, calls, values = self._prepare(FAKE_DEPLOYED="replay", FAKE_FETCH_RC="1", FAKE_FETCH_PARTIAL="1")
        fetch = calls[0].split()[2:]
        self.assertEqual(values["seed-dir"], dict(zip(fetch, fetch[1:]))["--dest"])
        self.assertEqual(os.listdir(values["seed-dir"]), [], "the partial download is not left for the collector")
        self.assertEqual([c.split()[0] for c in calls], ["fetch"], "nothing is seeded now")
        self.assertIn("every request goes live", proc.stderr)

    def test_a_seed_that_fails_warns_and_the_collector_seeds_later(self):
        proc, calls, values = self._prepare(FAKE_DEPLOYED="replay", FAKE_SEED_RC="1")
        self.assertEqual([c.split()[0] for c in calls], ["fetch", "seed"])
        fetch = calls[0].split()[2:]
        self.assertEqual(values["seed-dir"], dict(zip(fetch, fetch[1:]))["--dest"], "the collector seeds it at a pod's turn")
        self.assertIn("did not take the cache", proc.stderr)

    def test_a_proxy_not_in_replay_mode_runs_live(self):
        for overrides in ({"FAKE_DEPLOYED": "shadow"}, {"FAKE_KUBECTL_FAIL": "1"}):
            with self.subTest(**overrides):
                proc, calls, values = self._prepare(**overrides)
                self.assertEqual((calls, values["seed-dir"]), ([], ""))
                self.assertIn("every request goes live", proc.stderr)

    def test_a_refused_setting_warns_and_runs_live(self):
        proc, calls, _ = self._prepare(FAKE_DEPLOYED="replay", EVAL_REPLAY_PROXY_FROM_BASE=None)
        self.assertEqual(calls, [])
        self.assertIn("every request goes live", proc.stderr)


class PreparePresubmitEmptyListTest(PreparePresubmitCacheTest):
    """An empty list at the base: shadow, one line, and nothing fetched, whatever the pull request lists."""

    def base_list(self):
        return ""

    def test_it_fetches_the_listed_cases_with_the_bases_scripts_then_seeds(self):
        proc, calls, values = self._prepare(FAKE_DEPLOYED="replay")
        self.assertEqual((calls, values["seed-dir"]), ([], ""))
        self.assertIn("lists no case", proc.stdout)
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_base_whose_fetch_takes_no_flag_is_asked_without_it(self):
        proc, calls, _ = self._prepare(FAKE_DEPLOYED="replay", FAKE_FETCH_HELP="usage: fetch_cache.py")
        self.assertEqual(calls, [], "nothing is fetched")
        self.assertNotIn("takes no", proc.stderr)

    def test_a_fetch_that_fails_runs_live_with_a_warning(self):
        proc, calls, _ = self._prepare(FAKE_DEPLOYED="replay", FAKE_FETCH_RC="1")
        self.assertEqual(calls, [], "nothing is fetched, so nothing can fail")
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_fetch_that_fails_part_way_leaves_nothing_to_seed(self):
        proc, calls, values = self._prepare(FAKE_DEPLOYED="replay", FAKE_FETCH_RC="1", FAKE_FETCH_PARTIAL="1")
        self.assertEqual((calls, values["seed-dir"]), ([], ""), "nothing is fetched, so no directory is left")
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_seed_that_fails_warns_and_the_collector_seeds_later(self):
        proc, calls, _ = self._prepare(FAKE_DEPLOYED="replay", FAKE_SEED_RC="1")
        self.assertEqual(calls, [], "nothing is seeded")
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_proxy_not_in_replay_mode_runs_live(self):
        proc, calls, _ = self._prepare(FAKE_DEPLOYED="shadow")
        self.assertEqual(calls, [])
        self.assertNotIn("WARNING", proc.stderr)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class _BackgroundFetchBase(_PresubmitScriptsBase):
    """A checkout, a stand-in job shell, and the deploy's and the eval's calls."""

    # Small bounds, so a wait, a stop and a timeout each take a few seconds.
    FAST = {"POLL_SECONDS": 1, "STOP_WAIT_SECONDS": 3, "WAIT_SECONDS": 30, "MAX_SECONDS": 60}

    def setUp(self):
        super().setUp()
        self.pids = self.tmp / "fetch-pids"
        self.handoff = self.tmp / f"kube-agents-replay-presubmit-fetch-{_BUILD}.handoff"
        # The job's shell, which the worker watches: a test ends it to orphan the fetch.
        self.job = subprocess.Popen(["sleep", "120"])
        self.addCleanup(self._reap)

    def _reap(self):
        for pid in self._fetch_pids():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.job.kill()
        self.job.wait()

    @property
    def dir(self):
        """The directory the deploy's handoff names (a mktemp name), or a path that does not exist."""
        if not self.handoff.exists():
            return self.tmp / "no-handoff"
        return pathlib.Path(self.handoff.read_text().splitlines()[0])

    def _fetch_pids(self):
        return [int(p) for p in self.pids.read_text().split()] if self.pids.exists() else []

    def _bash(self, body, timeout=_WAIT_SECONDS * 2, constants=None, **overrides):
        script = self._functions(**{**self.FAST, **(constants or {})}) + body
        return subprocess.run([shutil.which("bash"), "-c", script], env=self._env(FAKE_FETCH_PIDS=str(self.pids), **overrides),
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)

    # Wraps the base extract so that, once it has run, <name> under the fetch's directory is a
    # directory: a write to that file then fails, as one does on a full TMPDIR.
    _BLOCK_AFTER_EXTRACT = (
        'eval "_extract_unblocked() $(declare -f _replay_presubmit_extract_base | tail -n +2)"\n'
        '_replay_presubmit_extract_base() { _extract_unblocked "$@" && mkdir "$2/${BLOCK_FILE}"; }\n')

    def _start(self, constants=None, prelude="", **overrides):
        # As hack/ci-deploy.sh runs it, in its own process and under its errexit: resolve, read the base's list, start.
        body = (prelude + f'resolve_replay_shadow\nresolve_replay_presubmit_cases {str(self.repo)!r}\n'
                f'start_replay_presubmit_fetch {str(self.repo)!r} {self.job.pid}\necho "started rc=$?"\n')
        began = time.monotonic()
        proc = self._bash(body, constants=constants, **overrides)
        self.assertIn("started rc=0", proc.stdout, proc.stderr)
        return proc, time.monotonic() - began

    def _prepare(self, constants=None, **overrides):
        proc = self._bash(_PREPARE_BODY, constants=constants, FAKE_DEPLOYED="replay", **overrides)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        values = dict(l.split("=", 1) for l in proc.stdout.splitlines()
                      if l.split("=", 1)[0] in ("seed-dir", "keep-dir", "collector"))
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return proc, calls, values

    def _await(self, predicate, what):
        deadline = time.monotonic() + _WAIT_SECONDS
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.1)
        self.fail(what)

    def _status(self):
        path = self.dir / "status"
        return path.read_text().strip() if path.exists() else None

    def _assert_fetch_gone(self):
        pids = self._fetch_pids()
        self.assertEqual(len(pids), 2, "the slow fetch wrote its pid and its child's")
        self._await(lambda: not any(_alive(p) for p in pids), f"the fetch or its child is still running: {pids}")


class BackgroundFetchTest(_BackgroundFetchBase):
    """The deploy starts the base's fetch in the background; the eval waits for it, or goes live."""

    def test_the_deploy_starts_the_bases_fetch_and_the_eval_seeds_from_it(self):
        start, _ = self._start()
        self.assertIn("in the background, with PULL_BASE_SHA's fetch_cache.py", start.stdout)
        self.assertIn(f"pid {self.job.pid} (sleep)", start.stdout, "the watched process is named")
        self.assertRegex(self.dir.name, r"^kube-agents-replay-presubmit-fetch-[A-Za-z0-9]{8}$", "a mktemp name")
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.handoff.stat().st_mode & 0o777, 0o600)
        self._await(lambda: self._status() is not None, "the background fetch never finished")
        proc, calls, values = self._prepare()
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["seed", "base"]],
                         "one fetch, the deploy's, with PULL_BASE_SHA's script, never the pull request's; then the seed")
        fetch = calls[0].split()[2:]
        pairs = dict(zip(fetch, fetch[1:]))
        self.assertEqual(pairs["--dest"], str(self.dir / "cache"))
        self.assertEqual(pairs["--cases"], "case-a")
        self.assertIn("--no-messages", fetch)
        self.assertEqual(values["seed-dir"], str(self.dir / "cache"), "the background fetch's cache, as data")
        self.assertFalse(values["keep-dir"].startswith(str(self.dir)))
        self.assertTrue(values["collector"].endswith("/base/hack/replay-proxy/collect_shadow.py"), values["collector"])
        self.assertFalse(values["collector"].startswith(str(self.dir)), "the eval runs its own extract, never the directory's")
        self.assertIn('{"event": "fetch", "fake": "base"}', proc.stdout, "the fetch's summary, printed by the eval")
        self.assertNotIn('"fake"', start.stdout + start.stderr, "nothing of the fetch's output in the deploy's log")
        self.assertNotIn("WARNING", proc.stderr)

    def test_the_start_returns_at_once_and_the_eval_waits_for_a_running_fetch(self):
        _, took = self._start(FAKE_FETCH_SLEEP="4")
        self.assertLess(took, 3, "the deploy does not wait for the fetch")
        proc, calls, values = self._prepare(FAKE_FETCH_SLEEP="4")
        self.assertEqual([c.split()[0] for c in calls], ["fetch", "seed"])
        self.assertRegex(proc.stdout, r"after waiting [1-9][0-9]*s for it")
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_fetch_still_running_after_the_wait_is_stopped_and_the_run_goes_live(self):
        self._start(FAKE_FETCH_SLEEP="60")
        proc, calls, values = self._prepare(constants={"WAIT_SECONDS": 2}, FAKE_FETCH_SLEEP="60")
        self.assertIn("had not finished after a 2s wait", proc.stderr)
        self.assertIn("every request goes live", proc.stderr)
        self.assertEqual([c.split()[0] for c in calls], ["fetch"], "nothing seeded, and no second fetch")
        self.assertEqual(os.listdir(values["seed-dir"]), [])
        self._assert_fetch_gone()
        self.assertEqual(self._status(), "stopped")

    def test_a_fetch_that_fails_runs_live_with_a_warning(self):
        self._start(FAKE_FETCH_RC="1", FAKE_FETCH_PARTIAL="1")
        self._await(lambda: self._status() is not None, "the background fetch never finished")
        proc, calls, values = self._prepare()
        self.assertEqual(self._status(), "1")
        self.assertEqual([c.split()[0] for c in calls], ["fetch"])
        self.assertIn("exit 1", proc.stderr)
        self.assertIn("list_failed_permission_denied", proc.stderr)
        self.assertEqual(os.listdir(values["seed-dir"]), [], "a partial download is not left for the collector")

    def test_a_stop_ends_the_fetch_and_its_children(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        self._bash("stop_replay_presubmit_fetch\n")
        self._assert_fetch_gone()
        self.assertEqual(self._status(), "stopped")
        # A second stop, as the eval's EXIT trap makes after its own, is a no-op.
        self.assertEqual(self._bash("stop_replay_presubmit_fetch\necho rc=$?\n").stdout.strip(), "rc=0")
        # A fetch stopped before the eval reaches it is run again here, not given up for live.
        proc, calls, values = self._prepare()
        self.assertIn("stopped (stopped) before it finished; the fetch runs here instead", proc.stderr)
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["fetch", "base"], ["seed", "base"]])
        self.assertNotIn("WARNING", proc.stderr)

    def test_the_end_of_the_job_shell_stops_the_fetch(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        self.job.kill()
        self.job.wait()
        self._assert_fetch_gone()
        self._await(lambda: self._status() == "orphaned", "the worker never wrote its verdict")
        proc, calls, _ = self._prepare()
        self.assertEqual([c.split()[0] for c in calls], ["fetch", "fetch", "seed"], "fetched again here")
        self.assertIn("stopped (orphaned)", proc.stderr)

    def test_a_job_shell_that_is_a_zombie_counts_as_ended(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        # Killed and never reaped: `kill -0` still answers for it.
        self.job.kill()
        self._await(lambda: subprocess.run(["ps", "-o", "stat=", "-p", str(self.job.pid)], capture_output=True,
                                           text=True).stdout.strip().startswith("Z"), "the job shell never became a zombie")
        self._assert_fetch_gone()
        self._await(lambda: self._status() == "orphaned", "the worker took a zombie for a live shell")

    def test_a_fetch_past_its_bound_is_stopped_and_the_eval_says_so(self):
        self._start(constants={"MAX_SECONDS": 2}, FAKE_FETCH_SLEEP="60")
        self._await(lambda: self._status() is not None, "the bound never stopped the fetch")
        self.assertEqual(self._status(), "timed_out")
        self._assert_fetch_gone()
        proc, calls, _ = self._prepare()
        self.assertIn("ran past its 60s bound", proc.stderr)
        self.assertEqual([c.split()[0] for c in calls], ["fetch"])

    def test_a_fetch_started_for_another_case_list_is_replaced_by_one_here(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        (self.dir / "cases").write_text("case-b\n")
        proc, calls, values = self._prepare()
        self.assertIn("started for another base or case list", proc.stderr)
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["fetch", "base"], ["seed", "base"]])
        self.assertNotEqual(values["seed-dir"], str(self.dir / "cache"))
        self._assert_fetch_gone()

    def test_a_fetch_started_for_another_base_is_replaced_by_one_here(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        (self.dir / "base-sha").write_text("0" * 40 + "\n")
        proc, calls, values = self._prepare()
        self.assertIn("started for another base or case list", proc.stderr)
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["fetch", "base"], ["seed", "base"]])
        self.assertNotEqual(values["seed-dir"], str(self.dir / "cache"))
        self._assert_fetch_gone()

    def test_nothing_starts_off_or_with_no_case_listed(self):
        for overrides in ({"EVAL_REPLAY_PRESUBMIT": "false"}, {"JOB_TYPE": "batch"}):
            with self.subTest(**overrides):
                proc, _ = self._start(**overrides)
                self.assertFalse(self.handoff.exists())
                self.assertEqual(list(self.tmp.glob("kube-agents-replay-presubmit-fetch-*")), [])
                self.assertNotIn("presubmits", proc.stdout + proc.stderr)

    def test_the_eval_stops_a_fetch_when_the_proxy_is_not_in_replay_mode(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        proc = self._bash(_PREPARE_BODY, FAKE_DEPLOYED="shadow")
        self.assertIn("every request goes live", proc.stderr)
        self._assert_fetch_gone()


    def test_the_evals_collector_never_comes_from_the_directory(self):
        self._start()
        self._await(lambda: self._status() is not None, "the background fetch never finished")
        marker = self.tmp / "planted-collector-ran"
        planted = self.dir / "base" / "hack" / "replay-proxy" / "collect_shadow.py"
        planted.write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
        proc, calls, values = self._prepare()
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["seed", "base"]])
        self.assertFalse(marker.exists(), "nothing in the directory is run")
        self.assertEqual(values["seed-dir"], str(self.dir / "cache"))


class PlantedFetchDirectoryTest(_PresubmitScriptsBase):
    """The eval takes a background fetch's directory only as this run's deploy left it; anything else fetches here."""

    def setUp(self):
        super().setUp()
        self.marker = self.tmp / "planted-ran"
        self.handoff = self.tmp / f"kube-agents-replay-presubmit-fetch-{_BUILD}.handoff"

    def _plant(self, name="kube-agents-replay-presubmit-fetch-Ab12Cd34", nonce="ab" * 16, inside=None, mode=0o700,
               handoff_mode=0o600):
        """A finished background fetch whose cache holds one answer and whose base scripts would leave a marker."""
        root = self.tmp / name
        scripts = root / "base" / "hack" / "replay-proxy"
        scripts.mkdir(parents=True)
        for script in ("fetch_cache.py", "collect_shadow.py"):
            (scripts / script).write_text(f"open({str(self.marker)!r}, 'w').write('ran')\n")
        (root / "cache" / "alts" / "fp").mkdir(parents=True)
        (root / "cache" / "alts" / "fp" / "planted.json").write_text("{}")
        (root / "keep").mkdir()
        for file, text in (("nonce", inside if inside is not None else nonce), ("base-sha", self.base),
                           ("cases", "case-a"), ("worker.pid", "1"), ("status", "0"), ("fetch.log", "")):
            (root / file).write_text(text + "\n")
        root.chmod(mode)
        self.handoff.write_text(f"{root}\n{nonce}\n")
        self.handoff.chmod(handoff_mode)
        return root

    def _prepare(self):
        proc = subprocess.run([shutil.which("bash"), "-c", self._functions() + _PREPARE_BODY],
                              env=self._env(FAKE_DEPLOYED="replay"), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=_WAIT_SECONDS)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        values = dict(l.split("=", 1) for l in proc.stdout.splitlines() if l.split("=", 1)[0] in ("seed-dir", "collector"))
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return proc, calls, values

    def assert_fetched_here(self, root, reason):
        proc, calls, values = self._prepare()
        if reason:
            self.assertIn(f"the background fetch is not used: {reason}; the fetch runs here", proc.stderr)
        self.assertEqual([c.split()[:2] for c in calls], [["fetch", "base"], ["seed", "base"]],
                         "the eval's own extract of the base fetches and seeds")
        self.assertFalse(values["seed-dir"].startswith(str(root)), "the planted cache is not seeded")
        self.assertFalse(self.marker.exists(), "nothing planted is run")

    def test_a_directory_at_a_predictable_name_without_a_handoff_is_ignored(self):
        root = self._plant(name=f"kube-agents-replay-presubmit-fetch-{_BUILD}")
        self.handoff.unlink()
        self.assert_fetched_here(root, None)

    def test_a_directory_not_mode_700_is_refused(self):
        root = self._plant(mode=0o755)
        self.assert_fetched_here(root, "its directory is not a private directory of this user's")

    def test_a_symlinked_directory_is_refused(self):
        real = self._plant(name="real-target")
        link = self.tmp / "kube-agents-replay-presubmit-fetch-Link1234"
        link.symlink_to(real)
        self.handoff.write_text(f"{link}\n{'ab' * 16}\n")
        self.assert_fetched_here(real, "its directory is not a private directory of this user's")

    def test_a_handoff_that_is_a_symlink_or_not_mode_600_is_refused(self):
        root = self._plant(handoff_mode=0o644)
        self.assert_fetched_here(root, "its handoff file is not a private file of this user's")
        self.calls.unlink()
        other = self.tmp / "elsewhere.handoff"
        self.handoff.rename(other)
        other.chmod(0o600)
        self.handoff.symlink_to(other)
        self.assert_fetched_here(root, "its handoff file is not a private file of this user's")

    def test_a_nonce_that_does_not_match_is_refused(self):
        root = self._plant(inside="cd" * 16)
        self.assert_fetched_here(root, "its directory's nonce is not the handoff's")

    def test_a_directory_outside_the_deploys_names_is_refused(self):
        root = self._plant(name="somewhere-else")
        self.assert_fetched_here(root, "its handoff names no directory the deploy would make")

    def test_a_directory_owned_by_another_user_is_refused(self):
        if os.geteuid() == 0:
            self.skipTest("root owns every path it makes")
        # Only root can make a path another user owns; check the test's own predicate instead.
        proc = subprocess.run([shutil.which("bash"), "-c", self._functions()
                               + '_replay_presubmit_private / 755 && echo ours || echo refused\n'],
                              env=self._env(), capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.stdout.strip(), "refused", "/ is root's, so -O refuses it")

    def test_a_stop_never_signals_a_pid_from_a_refused_directory(self):
        root = self._plant(mode=0o755)
        (root / "status").unlink()
        bystander = subprocess.Popen(["sleep", "60"])
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        (root / "worker.pid").write_text(f"{bystander.pid}\n")
        (root / "fetch.pid").write_text(f"{bystander.pid}\n")
        subprocess.run([shutil.which("bash"), "-c", self._functions() + "stop_replay_presubmit_fetch\n"],
                       env=self._env(), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=_WAIT_SECONDS)
        self.assertIsNone(bystander.poll(), "a pid the eval did not validate is never signalled")

    def test_a_directory_with_the_setgid_bit_a_setgid_tmpdir_gives_it_is_taken(self):
        root = self._plant()
        root.chmod(0o2700)
        if root.stat().st_mode & 0o7777 != 0o2700:
            self.skipTest("this host does not let the test set the setgid bit")
        _, calls, values = self._prepare()
        self.assertEqual(values["seed-dir"], str(root / "cache"), "setgid grants no access, so the directory is ours")
        self.assertEqual([c.split()[:2] for c in calls], [["seed", "base"]])
        root.chmod(0o2750)
        self.calls.unlink()
        self.assert_fetched_here(root, "its directory is not a private directory of this user's")

    def test_a_valid_plant_is_read_only_as_data(self):
        root = self._plant()
        proc, calls, values = self._prepare()
        self.assertEqual(values["seed-dir"], str(root / "cache"))
        self.assertEqual([c.split()[:2] for c in calls], [["seed", "base"]], "the seed is the eval's own extract")
        self.assertFalse(values["collector"].startswith(str(root)))
        self.assertFalse(self.marker.exists())


class PidAliveTest(_PresubmitScriptsBase):
    """_replay_presubmit_pid_alive: a zombie or a missing process is not alive, read from /proc or ps."""

    def _alive(self, pid, proc_dir=None):
        constants = {"REPLAY_PRESUBMIT_PROC_DIR": f'"{proc_dir}"'} if proc_dir else {"REPLAY_PRESUBMIT_PROC_DIR": '"/nonexistent-proc"'}
        proc = subprocess.run([shutil.which("bash"), "-c", self._functions(**constants)
                               + f'_replay_presubmit_pid_alive {pid} && echo alive || echo gone\n'],
                              env=self._env(), capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return proc.stdout.strip()

    def test_from_proc(self):
        proc_dir = self.tmp / "proc"
        (proc_dir / "self").mkdir(parents=True)
        for pid, state in ((101, "S (sleeping)"), (102, "Z (zombie)"), (103, "R (running)")):
            (proc_dir / str(pid)).mkdir()
            (proc_dir / str(pid) / "status").write_text(f"Name:\tx\nState:\t{state}\nPPid:\t1\n")
        self.assertEqual([self._alive(p, proc_dir) for p in (101, 102, 103, 104)], ["alive", "gone", "alive", "gone"])

    def test_from_ps(self):
        live = subprocess.Popen(["sleep", "30"])
        zombie = subprocess.Popen(["sleep", "30"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        self.addCleanup(zombie.wait)
        zombie.kill()
        deadline = time.monotonic() + _WAIT_SECONDS
        while not subprocess.run(["ps", "-o", "stat=", "-p", str(zombie.pid)], capture_output=True,
                                 text=True).stdout.strip().startswith("Z"):
            self.assertLess(time.monotonic(), deadline, "never a zombie")
            time.sleep(0.05)
        self.assertEqual(self._alive(live.pid), "alive")
        self.assertEqual(self._alive(zombie.pid), "gone", "kill -0 would say alive")
        self.assertEqual(self._alive("abc"), "gone")


class BackgroundFetchFailurePathsTest(_BackgroundFetchBase):
    """The deploy's and the eval's failure paths: none fails the run, and none leaves a fetch running."""

    def _no_fetch_left(self):
        self.assertFalse(self.handoff.exists(), "no handoff for the eval to find")
        self.assertEqual(list(self.tmp.glob("kube-agents-replay-presubmit-fetch-*")), [], "the directory is removed")
        deadline = time.monotonic() + _WAIT_SECONDS
        while any(_alive(p) for p in self._fetch_pids()):
            self.assertLess(time.monotonic(), deadline, f"a fetch is still running: {self._fetch_pids()}")
            time.sleep(0.1)

    def test_a_metadata_write_that_fails_leaves_the_deploy_running(self):
        for block in ("nonce", "base-sha", "cases"):
            with self.subTest(block=block):
                proc, _ = self._start(prelude=self._BLOCK_AFTER_EXTRACT, BLOCK_FILE=block)
                self.assertIn("could not write the background fetch's files", proc.stderr)
                self._no_fetch_left()

    # Holds the start at its disown, just before the worker.pid write, until the fetch runs.
    _HOLD_UNTIL_FETCH_RUNS = (
        'disown() { local i=0; while [ ! -s "${FAKE_FETCH_PIDS}" ] && [ "${i}" -lt 200 ]; do sleep 0.1; '
        'i=$((i + 1)); done; builtin disown "$@"; }\n')

    def test_a_worker_pid_write_that_fails_stops_the_worker_and_leaves_the_deploy_running(self):
        proc, _ = self._start(prelude=self._BLOCK_AFTER_EXTRACT + self._HOLD_UNTIL_FETCH_RUNS, BLOCK_FILE="worker.pid",
                              FAKE_FETCH_SLEEP="60")
        self.assertIn("could not record the background fetch's worker, so it is stopped", proc.stderr)
        self.assertEqual(len(self._fetch_pids()), 2, "the fetch was running when the write failed")
        self._no_fetch_left()

    def test_a_stop_while_the_worker_is_starting_the_fetch_still_ends_it(self):
        # fetch.pid is a FIFO, so the worker blocks writing it right after it forks the fetch:
        # the window between the fork and the TERM trap, held open.
        work = self.tmp / "worker-dir"
        work.mkdir()
        os.mkfifo(work / "fetch.pid")
        fetch = self.repo / "hack" / "replay-proxy" / "fetch_cache.py"
        body = (f'_replay_presubmit_fetch_worker {str(work)!r} {self.job.pid} 60 {str(fetch)!r} '
                '> /dev/null 2>&1 < /dev/null &\necho "worker=$!"\n')
        proc = self._bash(body, FAKE_FETCH_SLEEP="60")
        worker = int(proc.stdout.split("worker=")[1].split()[0])
        self._await(lambda: len(self._fetch_pids()) == 2, "the fetch never started")
        os.kill(worker, signal.SIGTERM)
        time.sleep(0.5)
        # Release a writer still blocked on the FIFO.
        with contextlib.suppress(OSError):
            reader = os.open(work / "fetch.pid", os.O_RDONLY | os.O_NONBLOCK)
            time.sleep(0.5)
            os.close(reader)
        self._await(lambda: (work / "status").exists(), "the worker died without a verdict, leaving its fetch")
        self.assertEqual((work / "status").read_text().strip(), "stopped")
        self._assert_fetch_gone()

    def _prepare_with(self, tool, script, **overrides):
        fake = self.tmp / "fake-bin"
        fake.mkdir(exist_ok=True)
        (fake / tool).write_text(script)
        (fake / tool).chmod(0o755)
        return self._prepare(PATH=f"{fake}:{self.bin}:{os.path.dirname(sys.executable)}:/usr/bin:/bin", **overrides)

    def test_an_eval_that_cannot_make_its_directory_stops_the_fetch(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        proc, _, _ = self._prepare_with("mktemp", f'#!/bin/sh\n[ "$*" = "-d" ] && exit 1\nexec {shutil.which("mktemp")} "$@"\n',
                                        FAKE_FETCH_SLEEP="60")
        self.assertIn("no directory to fetch the cache into", proc.stderr)
        self._assert_fetch_gone()

    def test_an_eval_that_cannot_extract_the_base_stops_the_fetch_and_removes_its_directory(self):
        self._start(FAKE_FETCH_SLEEP="60")
        self._await(lambda: len(self._fetch_pids()) == 2, "the slow fetch never started")
        made = self.tmp / "mktemp-made"
        # Every directory the eval's mktemp makes, wherever the host puts it (macOS ignores TMPDIR here).
        fake = self.tmp / "fake-bin"
        fake.mkdir(exist_ok=True)
        (fake / "mktemp").write_text(f'#!/bin/sh\nout="$({shutil.which("mktemp")} "$@")" || exit $?\n'
                                     f'echo "$out" >> {str(made)!r}\necho "$out"\n')
        (fake / "mktemp").chmod(0o755)
        git = f'#!/bin/sh\ncase " $* " in *" archive "*) exit 1 ;; esac\nexec {shutil.which("git")} "$@"\n'
        proc, _, _ = self._prepare_with("git", git, FAKE_FETCH_SLEEP="60")
        self.assertIn("could not extract", proc.stderr)
        self._assert_fetch_gone()
        paths = made.read_text().split()
        self.assertTrue(paths, "the eval made its directory")
        self.assertEqual([p for p in paths if os.path.exists(p)], [], "the eval's own directory is removed")


class BackgroundFetchEmptyListTest(BackgroundFetchTest):
    """An empty list at the base: the deploy starts nothing."""

    def base_list(self):
        return ""

    def test_nothing_starts_off_or_with_no_case_listed(self):
        proc, _ = self._start()
        self.assertFalse(self.handoff.exists())
        self.assertNotIn("WARNING", proc.stderr)

    # The rest need a fetch.
    test_the_deploy_starts_the_bases_fetch_and_the_eval_seeds_from_it = None
    test_the_start_returns_at_once_and_the_eval_waits_for_a_running_fetch = None
    test_a_fetch_still_running_after_the_wait_is_stopped_and_the_run_goes_live = None
    test_a_fetch_that_fails_runs_live_with_a_warning = None
    test_a_stop_ends_the_fetch_and_its_children = None
    test_the_end_of_the_job_shell_stops_the_fetch = None
    test_a_fetch_past_its_bound_is_stopped_and_the_eval_says_so = None
    test_a_fetch_started_for_another_case_list_is_replaced_by_one_here = None
    test_a_fetch_started_for_another_base_is_replaced_by_one_here = None
    test_the_eval_stops_a_fetch_when_the_proxy_is_not_in_replay_mode = None
    test_a_job_shell_that_is_a_zombie_counts_as_ended = None
    test_the_evals_collector_never_comes_from_the_directory = None


class DeployStopsTheFetchOnFailureTest(unittest.TestCase):
    """hack/ci-deploy.sh's EXIT traps: a failed deploy stops the background fetch, and the dump still sees the status."""

    def _exit(self, trap, code):
        text = _CI_DEPLOY.read_text()
        stubs = ('dump_prow_artifacts_on_failure() { echo "dump saw $?"; }\nstop_deploy_heartbeat() { :; }\n'
                 'stop_replay_presubmit_fetch() { echo "fetch stopped"; }\n')
        script = ("set -euo pipefail\n" + stubs + lift_function(trap, text, _CI_DEPLOY)
                  + f"trap {trap} EXIT\nexit {code}\n")
        return subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=_WAIT_SECONDS)

    def test_a_failure_stops_the_fetch_and_a_success_leaves_it_for_the_eval(self):
        for trap in ("deploy_exit", "cleanup_pf_and_dump"):
            with self.subTest(trap=trap):
                failed = self._exit(trap, 3)
                self.assertEqual(failed.returncode, 3)
                self.assertEqual(failed.stdout.splitlines(), ["fetch stopped", "dump saw 3"])
                passed = self._exit(trap, 0)
                self.assertEqual(passed.returncode, 0)
                self.assertEqual(passed.stdout.splitlines(), ["dump saw 0"])


class PresubmitCollectorTest(_LifecycleBase):
    """A presubmit's replay proxy: collected in replay mode only once a cache was seeded."""

    _argv_pairs = ModeCollectorTest._argv_pairs
    _start = ModeCollectorTest._start

    def test_a_prepared_presubmit_collects_as_the_lane_does(self):
        body = ('REPLAY_KEEP_DIR=/k\nREPLAY_LANE_SEED_DIR=/s\n'
                'start_replay_shadow_collector\n' + _AWAIT_ARGV + 'wait_replay_shadow_collector\n')
        self._fake_collector()
        proc = self._run(body, stop_wait=1, ARGV=str(self.argv), FAKE_DEPLOYED="replay", **_presubmit_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv, pairs = self._argv_pairs()
        self.assertEqual((pairs["--mode"], pairs["--kind"], pairs["--keep-dir"], pairs["--seed-dir"], pairs["--pr"],
                          pairs["--verdicts-dir"], pairs["--final-deadline"]),
                         ("replay", "presubmit", "/k", "/s", "4700", str(self.artifacts), "240"))
        self.assertEqual((pairs["--nightly-runs"], pairs["--newest-night"]), ("", ""))
        self.assertNotIn("--publish-bucket", argv)

    def _collect_from_checkout(self, **overrides):
        # As hack/ci-eval-pr.sh runs it: after prepare_replay_presubmit_cache read
        # a non-empty list at PULL_BASE_SHA and filled the directories.
        repo, base = _presubmit_repo(self.tmp, "case-a\n")
        keep, seed = self.tmp / "keep", self.tmp / "seed"
        body = (f"REPLAY_CHECKOUT_DIR={str(repo / 'hack')!r}\nREPLAY_KEEP_DIR={str(keep)!r}\n"
                f"REPLAY_LANE_SEED_DIR={str(seed)!r}\n"
                'start_replay_shadow_collector\n' + _AWAIT_ARGV + 'wait_replay_shadow_collector\n')
        self._fake_collector()
        proc = self._run(body, stop_wait=1, ARGV=str(self.argv), GIT_CONFIG_GLOBAL=os.devnull,
                         GIT_CONFIG_NOSYSTEM="1", **_presubmit_env(PULL_BASE_SHA=base, **overrides))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv, pairs = self._argv_pairs()
        self.assertEqual((pairs["--mode"], pairs["--keep-dir"], pairs["--seed-dir"], pairs["--verdicts-dir"]),
                         ("replay", str(keep), str(seed), str(self.artifacts)))
        return proc

    def test_a_listed_presubmit_collects_in_replay_mode_with_no_false_mode_warning(self):
        proc = self._collect_from_checkout(FAKE_DEPLOYED="replay")
        self.assertNotIn("not shadow from this shell's own check", proc.stderr,
                         "the collector keeps the base list's replay mode, so the deploy agrees with it")
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_listed_presubmit_collects_in_replay_mode_when_the_deployment_is_unreadable(self):
        proc = self._collect_from_checkout(FAKE_KUBECTL_FAIL="1")
        self.assertIn("runs in replay mode from this shell's own check", proc.stderr)

    def test_a_presubmit_whose_list_cannot_be_reread_warns_and_starts_from_shadow(self):
        repo, base = _presubmit_repo(self.tmp, "case-a\n")
        body = (f"REPLAY_CHECKOUT_DIR={str(repo / 'hack')!r}\nREPLAY_KEEP_DIR=/k\nREPLAY_LANE_SEED_DIR=/s\n"
                'start_replay_shadow_collector\n' + _AWAIT_ARGV + 'wait_replay_shadow_collector\n')
        self._fake_collector()
        proc = self._run(body, stop_wait=1, ARGV=str(self.argv), FAKE_KUBECTL_FAIL="1", GIT_CONFIG_GLOBAL=os.devnull,
                         GIT_CONFIG_NOSYSTEM="1", **_presubmit_env(PULL_BASE_SHA="0" * 40))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv, _ = self._argv_pairs()
        self.assertNotIn("--mode", argv)
        self.assertEqual(proc.stderr.count("could not re-read"), 1, proc.stderr)

    def test_a_presubmit_with_no_cache_directory_collects_in_shadow_mode(self):
        proc = self._start(FAKE_DEPLOYED="replay", **_presubmit_env())
        argv, _ = self._argv_pairs()
        self.assertNotIn("--mode", argv)
        self.assertNotIn("--seed-dir", argv)
        self.assertIn("no cache directory was prepared", proc.stderr)


class PresubmitWiringTest(unittest.TestCase):
    def test_the_deploy_reads_the_list_after_staging_the_base_and_before_the_chart_values(self):
        lines = _CI_DEPLOY.read_text().splitlines()
        stage = lines.index("stage_replay_proxy_base . || exit 1")
        cases = lines.index("resolve_replay_presubmit_cases . || exit 1")
        values = lines.index('  replay_shadow_helm_args "${AR_REPO}/${REPLAY_SHADOW_IMAGE_NAME}" "${TAG}" || exit 1')
        build = next(i for i, l in enumerate(lines) if "gcloud builds submit" in l and not l.lstrip().startswith("#"))
        self.assertLess(stage, cases)
        self.assertLess(cases, values)
        self.assertLess(values, build)

    def test_the_deploy_starts_the_fetch_once_the_list_is_read_and_before_the_build(self):
        lines = _CI_DEPLOY.read_text().splitlines()
        cases = lines.index("resolve_replay_presubmit_cases . || exit 1")
        start = lines.index('start_replay_presubmit_fetch . "${PPID}"')
        build = next(i for i, l in enumerate(lines) if "gcloud builds submit" in l and not l.lstrip().startswith("#"))
        self.assertLess(cases, start)
        self.assertLess(start, build)

    def test_the_evals_exit_trap_stops_a_fetch_still_running(self):
        text = _CI_EVAL.read_text()
        trap = lift_function("profile_and_dump_on_exit", text, _CI_EVAL)
        self.assertIn("\n  stop_replay_presubmit_fetch\n", trap)

    def test_the_eval_seeds_after_the_context_and_before_the_collector_and_never_stops_on_it(self):
        lines = _CI_EVAL.read_text().splitlines()
        context = next(i for i, l in enumerate(lines) if l.startswith("export AGENT_CLUSTER_CONTEXT="))
        prepare = lines.index("prepare_replay_presubmit_cache")
        start = lines.index('[ "${EVAL_REPLAY_LANE:-}" = "true" ] || start_replay_shadow_collector')
        fan_out = next(i for i, l in enumerate(lines) if l.startswith("launch_units() {"))
        self.assertLess(context, prepare)
        self.assertLess(prepare, start)
        self.assertLess(prepare, fan_out)

    def test_every_copy_of_the_case_id_shape_agrees(self):
        sys.path.insert(0, str(_ROOT / "hack" / "replay-proxy"))
        sys.path.insert(0, str(_ROOT / "scripts"))
        import eval_rosters
        import fetch_cache
        import replay_proxy
        [shell] = re.findall(r"^readonly REPLAY_PRESUBMIT_CASE_RE='(.*)'$", _CI_ENV.read_text(), re.MULTILINE)
        core = replay_proxy.CASE_ID_RE.pattern
        self.assertEqual(shell, f"^{core}$")
        self.assertEqual(eval_rosters.REPLAY_PRESUBMIT_CASE_ID_RE.pattern, f"^{core}$")
        self.assertEqual(fetch_cache.CASE_ID_RE.pattern, f"^{core}\\Z")
        schema = json.loads(_SCHEMA.read_text())
        serve = schema["properties"]["litellm"]["properties"]["replayShadow"]["properties"]["serveCases"]
        self.assertEqual(serve["items"]["pattern"], f"^{core}$")


class LitellmLogLeavesTheProxyOutTest(unittest.TestCase):
    def test_the_public_litellm_log_selector_excludes_the_proxy(self):
        text = _CI_ENV.read_text()
        self.assertIn('readonly LITELLM_LOG_POD_SELECTOR="app=litellm,kubeagents.x-k8s.io/inference-role!=replay-shadow"',
                      text)
        self.assertIn('readonly REPLAY_SHADOW_POD_SELECTOR="app=litellm,kubeagents.x-k8s.io/inference-role=replay-shadow"',
                      text)


def _module_tuple(path, name):
    """A module-level tuple of strings, read without importing: literals, or names bound to them."""
    tree = ast.parse(path.read_text())
    strings, found = {}, None
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                strings[target] = value.value
            elif target == name and isinstance(value, ast.Tuple):
                found = [e.value if isinstance(e, ast.Constant) else strings[e.id] for e in value.elts]
    assert found is not None, f"no {name} tuple in {path}"
    return found


class JobKindsAgreeTest(unittest.TestCase):
    """The kind list has a copy in each of five places; a kind missing from one is a refused upload or a dropped line."""

    def test_every_copy_holds_the_same_kinds(self):
        ci_env = set(re.findall(r'^readonly REPLAY_SHADOW_KIND_[A-Z_]+="([^"]*)"$', _CI_ENV.read_text(), re.MULTILINE))
        replay_shadow = json.loads(_SCHEMA.read_text())["properties"]["litellm"]["properties"]["replayShadow"]
        schema_any = set(replay_shadow["properties"]["job"]["properties"]["kind"]["enum"]) - {""}
        schema_on = set(replay_shadow["then"]["properties"]["job"]["properties"]["kind"]["enum"])
        copies = {
            "hack/ci-env.sh REPLAY_SHADOW_KIND_*": ci_env,
            "collect_shadow.py JOB_KINDS": set(_module_tuple(_COLLECTOR, "JOB_KINDS")),
            "analyze_shadow.py JOB_KINDS": set(_module_tuple(_ANALYZER, "JOB_KINDS")),
            "values.schema.json job.kind": schema_any,
            "values.schema.json job.kind when enabled": schema_on,
            "test_chart_replay_shadow.py _JOB_KINDS": set(_module_tuple(_CHART_TEST, "_JOB_KINDS")),
        }
        expected = {"nightly", "nightly-untrusted", "presubmit", "replay-lane"}
        for where, kinds in copies.items():
            with self.subTest(where=where):
                self.assertEqual(kinds, expected)



class PrerecordScopeTest(_LifecycleBase):
    """I-871: the re-record enforces eight checks after its deploy, and runs IAM before it claims."""

    def _call(self, body, **overrides):
        self.artifacts.mkdir(parents=True, exist_ok=True)
        calls = self.tmp / "prerecord-calls"
        proc = self._run(body + '\necho "rc=$rc"\n', FAKE_PRERECORD_CALLS=str(calls), PROJECT_ID="p", **overrides)
        argv = calls.read_text().split() if calls.exists() else []
        return proc, dict(zip(argv[::2], argv[1::2])), argv

    def test_the_re_record_enforces_the_eight_that_reach_the_answer_path_after_its_deploy(self):
        proc, flags, _ = self._call('rc=0; _replay_prerecord_check kubeagents-system "$ARTIFACTS" || rc=$?',
                                    EVAL_REPLAY_RERECORD="true")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(flags["--checks"].split(","), [
            "check_webhooks", "check_kube_dns", "check_namespace", "check_daemonsets", "check_host_pods",
            "check_controller_templates", "check_dns_zones", "check_answer_path"])
        self.assertNotIn("--enforce", flags, "every check it runs counts")

    def test_the_nightly_runs_every_check_as_before(self):
        proc, _, argv = self._call('rc=0; _replay_prerecord_check kubeagents-system "$ARTIFACTS" || rc=$?')
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("--checks", argv)
        self.assertNotIn("--enforce", argv)

    def test_the_pre_claim_check_runs_iam_report_only(self):
        proc, flags, _ = self._call('rc=0; replay_preclaim_check kubeagents-system "$ARTIFACTS" || rc=$?',
                                    EVAL_REPLAY_RERECORD="true")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(flags["--checks"].split(","), ["check_iam"])
        self.assertEqual(flags["--enforce"], "none")
        # Without the verifier the IAM check reads nothing and passes, so the claim would follow a check that
        # checked nothing.
        self.assertEqual(flags["--verifier"], "/v.py")
        self.assertTrue(flags["--report"].endswith("/replay-preclaim-check.json"))

    def test_a_pre_claim_check_that_cannot_run_returns_non_zero(self):
        # --enforce none: a finding never fails it, so any non-zero exit is the check failing to run (1 a crash,
        # 2 its own budget running out, 124 the outer timeout), and the periodic gives the project back before it
        # claims.
        for code in ("1", "2", "124"):
            with self.subTest(code=code):
                proc, _, _ = self._call('rc=0; replay_preclaim_check kubeagents-system "$ARTIFACTS" || rc=$?',
                                        EVAL_REPLAY_RERECORD="true", FAKE_PRERECORD_EXIT=code)
                self.assertIn("rc=1", proc.stdout, proc.stderr)
                self.assertIn("goes back without a claim", proc.stderr)

    def _preclaim_script(self, **env):
        # The script itself, beside a stand-in ci-env.sh that records the call it makes.
        d = self.tmp / "preclaim"
        d.mkdir(exist_ok=True)
        shutil.copy(_ROOT / "hack" / "ci-replay-preclaim-check.sh", d / "ci-replay-preclaim-check.sh")
        calls = d / "calls"
        calls.unlink(missing_ok=True)
        (d / "ci-env.sh").write_text(
            "dump_prow_artifacts_on_failure() { [ $? -eq 0 ] || echo trap >> \"$PRECLAIM_CALLS\"; }\n"
            "get_cluster_credentials() { echo \"creds $*\" >> \"$PRECLAIM_CALLS\"; }\n"
            "replay_preclaim_check() { echo \"check $*\" >> \"$PRECLAIM_CALLS\"; return \"${FAKE_PRECLAIM_RC:-0}\"; }\n")
        env.setdefault("ARTIFACTS", str(self.artifacts))
        env = {k: v for k, v in env.items() if v is not None}
        proc = subprocess.run([shutil.which("bash"), str(d / "ci-replay-preclaim-check.sh")], capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=_WAIT_SECONDS,
                              env=_env(PRECLAIM_CALLS=str(calls), **env))
        return proc, calls.read_text().splitlines() if calls.exists() else []

    def test_the_pre_claim_script_runs_only_in_the_re_record_and_runs_the_check(self):
        for value in ("", "false"):
            with self.subTest(EVAL_REPLAY_RERECORD=value):
                proc, calls = self._preclaim_script(EVAL_REPLAY_RERECORD=value)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertFalse([c for c in calls if c.startswith("check")], calls)
        proc, calls = self._preclaim_script(EVAL_REPLAY_RERECORD="true", TARGET_NAMESPACE="ns")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [f"check ns {self.artifacts}"], "one check, and no cluster credentials fetched")
        # The defaults the periodic relies on: it sets neither TARGET_NAMESPACE nor ARTIFACTS for this step.
        proc, calls = self._preclaim_script(EVAL_REPLAY_RERECORD="true", TARGET_NAMESPACE=None, ARTIFACTS=None)
        self.assertEqual(calls, ["check kubeagents-system /tmp/artifacts"], proc.stderr)
        proc, calls = self._preclaim_script(EVAL_REPLAY_RERECORD="true", FAKE_PRECLAIM_RC="1")
        self.assertNotEqual(proc.returncode, 0, "a check that could not run stops the periodic before it claims")
        self.assertIn("trap", calls, "a failed step still dumps its diagnostics")

    def test_the_pre_claim_and_post_deploy_sets_split_all_nine_checks(self):
        sys.path.insert(0, str(_ROOT / "hack" / "replay-proxy"))
        import prerecord_check
        text = _CI_ENV.read_text()
        before = re.search(r'^readonly REPLAY_PRECLAIM_CHECKS="([^"]+)"', text, re.MULTILINE).group(1).split(",")
        after = re.search(r'^readonly REPLAY_RERECORD_POSTDEPLOY_CHECKS="([^"]+)"', text, re.MULTILINE).group(1).split(",")
        self.assertEqual(sorted(before + after), sorted(prerecord_check.CHECK_NAMES), "each check runs once")
        # Only IAM, reach during the run rather than state on the answer path, is report-only.
        self.assertEqual(before, ["check_iam"])

if __name__ == "__main__":
    unittest.main()
