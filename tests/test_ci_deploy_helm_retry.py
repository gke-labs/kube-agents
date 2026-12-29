"""Tests for the Helm chart install retry on transient API-server 5xx errors (#2382).

The deploy script retries the `helm upgrade --install` call a bounded number
of times when the Kubernetes API server responds with a transient 5xx
(Internal error occurred:, the server is currently unable to handle the request,
the server was unable to return a response in the time allotted, etc.)
during control-plane scaling or cluster startup.

These tests pin:
* A successful Helm install completes on attempt 1 with no retry.
* Transient API-server 5xx errors (webhook InternalError, client-go 503/504 sentences,
  etcdserver errors, timeout phrases, and bounded 5xx codes) retry and proceed to evaluation.
* The retry log explicitly names the attempt and transient 5xx.
* Persistent 5xx errors exhaust the bounded retries and fail with the helm exit code.
* Non-5xx errors fail immediately on the first attempt without retrying.
"""

import json
import pathlib
import re
import stat
import subprocess
import tempfile
import unittest

from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"

_DEPLOY_START = "# ─── 5c. Deploy the chart"
_DEPLOY_END = "# ─── 6. Readiness Verification"

_NAMESPACE = "kubeagents-system"
_PROFILES_NAMESPACE = f"{_NAMESPACE}-profiles"
_PROFILES_NAMESPACE_TEMPLATE = _REPO_ROOT / "charts" / "kube-agents" / "templates" / "profiles-namespace.yaml"
# When the kubectl stand-in answers the profile namespace's read with a deletionTimestamp.
_DELETING_NEVER = "never"
_DELETING_AFTER_UNINSTALL = "after-uninstall"
_DELETING_FROM_THE_START = "from-the-start"
_DELETION_TIMESTAMP = "2026-11-20T01:43:05Z"
_POISONED_HISTORY = json.dumps([{"revision": 1, "status": "failed"}])
_TRANSIENT_5XX = "the server is currently unable to handle the request"
# What the kubectl stand-in answers when the namespace's conditions are read.
_NAMESPACE_CONDITIONS = "NamespaceContentRemaining=True SomeResourcesRemain: Some resources are remaining: pods. has 1 resource instances"


def _deploy_text():
    return _CI_DEPLOY.read_text(encoding="utf-8")


def _head_constants(text):
    """The file-head `readonly` declarations the deploy block reads."""
    return "\n".join(
        line for line in text.splitlines() if line.startswith("readonly ")
    )


def _heal_function(text):
    """The heal_poisoned_release_record helper defined in hack/ci-deploy.sh."""
    start = text.find("heal_poisoned_release_record() {")
    assert start != -1, "heal_poisoned_release_record() not found in hack/ci-deploy.sh"
    end = text.find("\n}\n", start)
    assert end != -1, "closing brace of heal_poisoned_release_record() not found"
    return text[start : end + 3]


def _chart_digest_helpers():
    """ci-env.sh's chart digest and its description prefix, as written: the block
    stamps the release with them, and ci-deploy.sh has them from sourcing ci-env.sh."""
    env = (_REPO_ROOT / "hack" / "ci-env.sh").read_text(encoding="utf-8")
    prefix = re.search(r"^readonly CHART_DIGEST_DESCRIPTION_PREFIX=.*$", env, re.MULTILINE)
    func = re.search(r"^chart_digest\(\) \{.*?^\}$", env, re.DOTALL | re.MULTILINE)
    assert prefix and func, "chart_digest or CHART_DIGEST_DESCRIPTION_PREFIX not found in hack/ci-env.sh"
    return prefix.group(0) + "\n" + func.group(0)


def _deploy_block(text):
    start = text.find(_DEPLOY_START)
    assert start != -1, f"{_DEPLOY_START!r} not found in hack/ci-deploy.sh"
    end = text.find(_DEPLOY_END, start)
    assert end != -1, f"{_DEPLOY_END!r} not found after {_DEPLOY_START!r}"
    return text[start:end]


class CiDeployHelmRetryTest(unittest.TestCase):
    maxDiff = None

    def _run_deploy_block(
        self,
        helm_responses,
        history_json="",
        history_exit=None,
        kubectl_delete_exit=0,
        history_responses=None,
        kubectl_readyz_exit=0,
        profiles_namespace_deleting=_DELETING_NEVER,
        profiles_namespace_read_exit=0,
        kubectl_wait_exit=0,
        helm_uninstall_exit=0,
        namespace_conditions_exit=0,
    ):
        """Run the lifted deploy block with recording stubs.

        helm_responses: list of (exit_code, stdout, stderr) tuples returned
                        sequentially on each `helm upgrade --install` call.
        history_json: default history JSON string if history_responses is omitted.
        history_exit: exit code for `helm history`. Defaults to 0 when history_json
                      is provided, or 1 (absent release) when empty.
        kubectl_delete_exit: exit code for `kubectl delete platformagent`.
        history_responses: list of (exit_code, stdout, stderr) tuples returned
                           sequentially on each `helm history` call.
        kubectl_readyz_exit: exit code for `kubectl get --raw /readyz`.
        profiles_namespace_deleting: when `kubectl get namespace` shows the profile
                        namespace with a deletionTimestamp: never, after a
                        `helm uninstall` call, or from the start.
        profiles_namespace_read_exit: exit code for that read.
        kubectl_wait_exit: exit code for `kubectl wait`.
        helm_uninstall_exit: exit code for `helm uninstall`.
        namespace_conditions_exit: exit code for the read of the namespace's conditions.
        """
        if history_responses is None:
            if history_exit is None:
                history_exit = 0 if history_json else 1
            stderr = "Error: release: not found\n" if history_exit != 0 else ""
            history_responses = [(history_exit, history_json, stderr)]

        text = _deploy_text()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            log = tmp_path / "calls.log"
            log.touch()

            # Store responses in a json file for the stub to consume
            responses_file = tmp_path / "responses.json"
            responses_file.write_text(json.dumps(helm_responses), encoding="utf-8")
            index_file = tmp_path / "call_index.txt"
            index_file.write_text("0", encoding="utf-8")

            history_responses_file = tmp_path / "history_responses.json"
            history_responses_file.write_text(json.dumps(history_responses), encoding="utf-8")
            history_index_file = tmp_path / "history_index.txt"
            history_index_file.write_text("0", encoding="utf-8")

            helm_stub = bin_dir / "helm"
            helm_stub.write_text(
                f"""#!/usr/bin/env bash
echo "helm $*" >> "{log}"
case "$1" in
  history)
    h_idx=$(cat "{history_index_file}")
    h_resp=$(python3 -c '
import json, sys
data = json.load(open("{history_responses_file}"))
idx = int(sys.argv[1])
if idx < len(data):
    code, out, err = data[idx]
else:
    code, out, err = data[-1]
if out: sys.stdout.write(out + "\\n")
if err: sys.stderr.write(err + "\\n")
sys.exit(code)
' "$h_idx")
    h_rc=$?
    echo $((h_idx + 1)) > "{history_index_file}"
    if [ -n "$h_resp" ]; then
        printf "%s\\n" "$h_resp"
    fi
    exit $h_rc
    ;;
  uninstall)
    exit {helm_uninstall_exit}
    ;;
  upgrade)
    idx=$(cat "{index_file}")
    resp=$(python3 -c '
import json, sys
data = json.load(open("{responses_file}"))
idx = int(sys.argv[1])
if idx < len(data):
    code, out, err = data[idx]
    if out: sys.stdout.write(out + "\\n")
    if err: sys.stderr.write(err + "\\n")
    sys.exit(code)
sys.exit(0)
' "$idx")
    rc=$?
    echo $((idx + 1)) > "{index_file}"
    echo "$resp"
    exit $rc
    ;;
  *)
    exit 0
    ;;
esac
""",
                encoding="utf-8",
            )

            kubectl_stub = bin_dir / "kubectl"
            kubectl_stub.write_text(
                f"""#!/usr/bin/env bash
echo "kubectl $*" >> "{log}"
case "$1" in
  delete)
    if [ "$2" = "platformagent" ]; then
      exit {kubectl_delete_exit}
    fi
    exit 0
    ;;
  get)
    if [ "$2" = "--raw" ] && [ "$3" = "/readyz" ]; then
      exit {kubectl_readyz_exit}
    fi
    if [ "$2" = "namespace" ]; then
      case "$*" in *conditions*) printf '%s\\n' "{_NAMESPACE_CONDITIONS}"; exit {namespace_conditions_exit} ;; esac
      case "{profiles_namespace_deleting}" in
        {_DELETING_FROM_THE_START}) printf '%s' "{_DELETION_TIMESTAMP}" ;;
        {_DELETING_AFTER_UNINSTALL}) if grep -q "^helm uninstall" "{log}"; then printf '%s' "{_DELETION_TIMESTAMP}"; fi ;;
      esac
      exit {profiles_namespace_read_exit}
    fi
    exit 0
    ;;
  wait)
    exit {kubectl_wait_exit}
    ;;
  *)
    exit 0
    ;;
esac
""",
                encoding="utf-8",
            )

            sleep_stub = bin_dir / "sleep"
            sleep_stub.write_text(
                f"""#!/usr/bin/env bash
echo "sleep $*" >> "{log}"
exit 0
""",
                encoding="utf-8",
            )

            for stub in (helm_stub, kubectl_stub, sleep_stub):
                stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

            sandbox_dir = tmp_path / "sandbox_keys"
            sandbox_dir.mkdir()
            (sandbox_dir / "id_sandbox").touch()
            (sandbox_dir / "id_sandbox.pub").touch()

            env_vars = {
                "NAMESPACE": _NAMESPACE,
                "CLUSTER_NAME": "test-cluster",
                "REGION": "us-central1",
                "PROJECT_ID": "test-project",
                "GSA_NAME": "test-gsa",
                "GITOPS_REPO": "test-repo",
                "API_SERVER_KEY": "test-key",
                "GEMINI_API_KEY": "test-gemini",
                "AGENT_GEMINI_API_KEY": "test-gemini",
                "SANDBOX_KEY_DIR": str(sandbox_dir),
                "MODEL_PROVIDER": "vertex_ai",
                "MODEL_DEFAULT_NAME": "gemini-2.5-flash",
                "LITELLM_GSA_NAME": "litellm-gsa",
            }

            sleep_func = ""
            if kubectl_readyz_exit != 0:
                sleep_func = f"""
sleep() {{
  echo "sleep $*" >> "{log}"
  if [ "$1" = "2" ]; then
    (( SECONDS += 35 ))
  fi
}}
"""
            # The block expands IMAGE_ARGS, GITHUB_MINTER_ARGS and FORGE_ARGS
            # bare, and the script never has one of them empty. Each gets one
            # pair as the script gives it: a bash before 4.4, such as the 3.2
            # of macOS, takes an empty array's "[@]" for an unbound variable
            # under `set -u` and stops the block there.
            preamble = f"""
STEP_START=$SECONDS
IMAGE_ARGS=(--set-string "operator.image.tag=test")
GITHUB_MINTER_ARGS=(--set "githubMinter.enabled=false")
FORGE_ARGS=(--set-string "platformAgent.integration.github.gitRepo=test-repo")
A2A_OPERATOR_ENV_ARGS=()
MODE_NEXT_MAX_SESSIONS=6
{_chart_digest_helpers()}
{sleep_func}
"""
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    "set -euo pipefail\n"
                    + _head_constants(text)
                    + "\n"
                    + _heal_function(text)
                    + "\n"
                    + preamble
                    + "\n"
                    + _deploy_block(text),
                ],
                capture_output=True,
                text=True,
                cwd=_REPO_ROOT,
                env=get_isolated_test_env(bin_dir=bin_dir, overrides=env_vars),
            )
            calls = log.read_text(encoding="utf-8").splitlines()
        return proc.returncode, calls, proc.stdout, proc.stderr

    def test_a_successful_helm_install_pays_one_call_and_no_retry(self):
        rc, calls, out, err = self._run_deploy_block([(0, "Release kube-agents installed", "")])
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 1, f"expected exactly 1 helm call: {calls}")
        self.assertNotIn("retrying", out)
        self.assertNotIn("retrying", err)

    def test_a_transient_api_server_internal_error_webhook_retries_and_succeeds(self):
        # Real webhook admission failure during fresh cluster setup (500 InternalError)
        # from bench/upgrade-scenarios/evidence/07/webhook.txt.
        err_msg = (
            'Error from server (InternalError): Internal error occurred: failed calling webhook '
            '"gate.scen.example.com": failed to call webhook: '
            'Post "https://absent-hook.scen.svc:443/validate?timeout=5s": no endpoints available for service "absent-hook"'
        )
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected 2 helm calls: {calls}")
        self.assertIn("hit a transient API-server 5xx, retrying", out)
        self.assertIn("attempt 1 of 3", out)

    def test_a_transient_unable_to_handle_request_retries_and_succeeds(self):
        # Exercises client-go 503 'the server is currently unable to handle the request'.
        err_msg = "Error from server (ServiceUnavailable): the server is currently unable to handle the request (post configmaps)"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected 2 helm calls: {calls}")
        self.assertIn("hit a transient API-server 5xx, retrying", out)

    def test_a_transient_server_unable_to_return_response_in_time_retries_and_succeeds(self):
        # Exercises client-go 504 'the server was unable to return a response in the time allotted, but may still be processing the request'.
        err_msg = (
            "Error from server (Timeout): the server was unable to return a response "
            "in the time allotted, but may still be processing the request (get deployments)"
        )
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected 2 helm calls: {calls}")
        self.assertIn("hit a transient API-server 5xx, retrying", out)

    def test_a_transient_an_error_on_the_server_retries_and_succeeds(self):
        # Exercises client-go 500/502/other when no Status body is returned.
        err_msg = 'an error on the server ("connection reset by peer") has prevented the request from succeeding (post configmaps)'
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected 2 helm calls: {calls}")
        self.assertIn("hit a transient API-server 5xx, retrying", out)

    def test_a_transient_etcdserver_timeout_retries_and_succeeds(self):
        # Exercises transient etcd control plane failure.
        err_msg = "etcdserver: leader changed while evaluating transaction"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected 2 helm calls: {calls}")
        self.assertIn("hit a transient API-server 5xx, retrying", out)

    def test_a_transient_server_responded_with_status_code_retries_and_succeeds(self):
        # Exercises client-go 'the server responded with the status code 50[0234]'.
        err_msg = "the server responded with the status code 502"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected 2 helm calls: {calls}")
        self.assertIn("hit a transient API-server 5xx, retrying", out)

    def test_a_transient_bounded_5xx_http_code_retries_and_succeeds(self):
        # Exercises bounded HTTP status code from upstream ingress or proxy.
        err_msg = "HTTP response status 502 from control plane load balancer"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected 2 helm calls: {calls}")
        self.assertIn("hit a transient API-server 5xx, retrying", out)

    def test_helm_api_server_5xx_regex_matches_all_alternations(self):
        # Pin that HELM_API_SERVER_5XX_RE matches every alternation and rejects non-5xx errors.
        import re

        text = _deploy_text()
        m = re.search(r'^readonly HELM_API_SERVER_5XX_RE=["\']([^"\']+)["\']', text, re.MULTILINE)
        self.assertIsNotNone(m, "HELM_API_SERVER_5XX_RE not found in hack/ci-deploy.sh")
        assert m is not None
        pattern = re.compile(m.group(1))

        # Each distinct alternation required by the regex:
        # 1. an error on the server (client-go 500/502/other when no Status body)
        # 2. the server is currently unable to handle the request (client-go 503)
        # 3. the server was unable to return a response in the time allotted (client-go 504)
        # 4. the server responded with the status code 50[0234] (client-go status sentence)
        # 5. Internal error occurred: (API server 500 / admission webhook failure)
        # 6. etcdserver: (etcd transient timeout / leader election)
        # 7. request did not complete within (API server request timeout)
        # 8. (HTTP( response status)?|status:)[: ]+50[0234]([^0-9]|$) (bounded 5xx HTTP/status codes)
        signatures = [
            'an error on the server ("connection reset") has prevented the request from succeeding',
            "the server is currently unable to handle the request (post configmaps)",
            "the server was unable to return a response in the time allotted, but may still be processing the request",
            "the server responded with the status code 502",
            "the server responded with the status code 503",
            "the server responded with the status code 504",
            "the server responded with the status code 500",
            'Error from server (InternalError): Internal error occurred: failed calling webhook "gate.example.com"',
            "etcdserver: request timed out",
            "Timeout: request did not complete within the allotted timeout",
            "HTTP response status 502 from control plane load balancer",
            "HTTP 500 Internal Server Error",
            "status: 504",
            "status: 503",
        ]
        for sig in signatures:
            with self.subTest(signature=sig):
                self.assertTrue(pattern.search(sig), f"pattern must match signature: {sig!r}")

        # Non-matching client errors, operational failures, line numbers, and resource quantities:
        non_5xx = [
            "release: already exists",
            "cannot re-use a name that is still in use",
            "timed out waiting for the condition",
            "404 Not Found",
            "401 Unauthorized",
            "403 Forbidden",
            "invalid chart values",
            "failed to connect to host:8502 connection refused",
            "exit status 5000",
            "replicaCount=2500",
            "execution error at (kube-agents/templates/_helpers.tpl:502:14)",
            "yaml: line 503:",
            "exceeded quota: requested: cpu=500m",
            "Invalid value: \"500m\"",
            "cpu: 500m",
            "requested: 500Mi",
            ":502:",
            "-c504f-",
            "504s",
            "pid 503",
        ]
        for non in non_5xx:
            with self.subTest(non_5xx=non):
                self.assertFalse(pattern.search(non), f"pattern must NOT match non-5xx: {non!r}")

    def test_dropping_any_single_alternation_fails_a_signature(self):
        # Verify that all 8 alternations are mutually independent: dropping any
        # single alternation causes at least one representative signature to fail.
        import re

        text = _deploy_text()
        m = re.search(r'^readonly HELM_API_SERVER_5XX_RE=["\']([^"\']+)["\']', text, re.MULTILINE)
        self.assertIsNotNone(m, "HELM_API_SERVER_5XX_RE not found in hack/ci-deploy.sh")
        assert m is not None

        # Split top-level alternations respecting parenthesis nesting
        alts = []
        current = []
        depth = 0
        for char in m.group(1):
            if char == "(":
                depth += 1
                current.append(char)
            elif char == ")":
                depth -= 1
                current.append(char)
            elif char == "|" and depth == 0:
                alts.append("".join(current))
                current = []
            else:
                current.append(char)
        if current:
            alts.append("".join(current))

        self.assertEqual(len(alts), 8, f"expected 8 alternations: {alts}")

        # Unique representative signature for each alternation:
        alt_signatures = [
            'an error on the server ("connection reset") has prevented the request from succeeding',
            "the server is currently unable to handle the request (post configmaps)",
            "the server was unable to return a response in the time allotted, but may still be processing the request",
            "the server responded with the status code 502",
            'Error from server (InternalError): Internal error occurred: failed calling webhook "gate.example.com"',
            "etcdserver: request timed out",
            "Timeout: request did not complete within the allotted timeout",
            "HTTP response status 502 from control plane load balancer",
        ]
        for i, alt in enumerate(alts):
            with self.subTest(dropped_alternation=alt):
                remaining_alts = [a for j, a in enumerate(alts) if j != i]
                reduced_pattern = re.compile("|".join(remaining_alts))
                self.assertFalse(
                    reduced_pattern.search(alt_signatures[i]),
                    f"dropping alternation {i} ({alt!r}) must fail to match {alt_signatures[i]!r}",
                )

    def test_persistent_5xx_exhausts_retries_and_fails(self):
        err_msg = "Timeout: request did not complete within the allotted timeout"
        responses = [
            (42, "", err_msg),
            (42, "", err_msg),
            (42, "", err_msg),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 42, f"persistent 5xx must fail with helm exit code: {rc}")
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 3, f"expected 3 helm calls: {calls}")
        self.assertIn("attempt 1 of 3 hit a transient API-server 5xx, retrying", out)
        self.assertIn("attempt 2 of 3 hit a transient API-server 5xx, retrying", out)
        sleep_calls = [c for c in calls if c.startswith("sleep")]
        self.assertEqual(sleep_calls, ["sleep 5", "sleep 10"], f"expected linear backoff delays: {calls}")
        readyz_calls = [c for c in calls if c.startswith("kubectl get --raw /readyz")]
        self.assertEqual(len(readyz_calls), 2, f"expected readyz checks before recovery: {calls}")
        self.assertIn("failed on all 3 attempts; giving up", err.lower())

    def test_transient_5xx_heals_poisoned_release_record_before_retry(self):
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_poisoned = json.dumps([{"revision": 1, "status": "failed"}])
        rc, calls, out, err = self._run_deploy_block(responses, history_json=history_poisoned, history_exit=0)
        self.assertEqual(rc, 0, err)
        cr_deletes = [c for c in calls if c.startswith("kubectl delete platformagent")]
        self.assertEqual(len(cr_deletes), 1, f"expected CR delete before uninstall: {calls}")
        self.assertIn("--wait", cr_deletes[0])
        self.assertIn("--ignore-not-found", cr_deletes[0])
        self.assertIn("--timeout=120s", cr_deletes[0])
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 1, f"expected poisoned record to be healed before retry: {calls}")
        # Verify CR delete precedes helm uninstall
        cr_idx = calls.index(cr_deletes[0])
        uninstall_idx = calls.index(uninstalls[0])
        self.assertLess(cr_idx, uninstall_idx, "CR delete must precede helm uninstall")
        readyz_calls = [c for c in calls if c.startswith("kubectl get --raw /readyz")]
        self.assertEqual(len(readyz_calls), 1, f"expected readyz check before recovery: {calls}")
        sleep_calls = [c for c in calls if c.startswith("sleep")]
        self.assertEqual(sleep_calls, ["sleep 5"])
        self.assertIn("record before retrying", out.lower())
        self.assertIn("cleared the poisoned", out.lower())

    # --- a profile namespace in Terminating is waited out before an install attempt (#6602) ---

    _PROFILES_NAMESPACE_WAIT = f"kubectl wait --for=delete namespace/{_PROFILES_NAMESPACE} --timeout=120s"

    def _installs_and_waits(self, calls):
        installs = [i for i, c in enumerate(calls) if c.startswith("helm upgrade")]
        waits = [i for i, c in enumerate(calls) if c.startswith("kubectl wait")]
        return installs, waits

    def test_a_retry_waits_for_the_profile_namespace_that_its_uninstall_put_in_terminating(self):
        # The retry's heal uninstalls with no wait; the next attempt started while the
        # namespace was Terminating and failed on it, which is not a retried error.
        rc, calls, out, err = self._run_deploy_block(
            [(1, "", _TRANSIENT_5XX), (0, "Release kube-agents installed", "")],
            history_json=_POISONED_HISTORY,
            history_exit=0,
            profiles_namespace_deleting=_DELETING_AFTER_UNINSTALL,
        )
        self.assertEqual(rc, 0, err)
        installs, waits = self._installs_and_waits(calls)
        self.assertEqual([calls[i] for i in waits], [self._PROFILES_NAMESPACE_WAIT], f"calls: {calls}")
        self.assertEqual(len(installs), 2, f"calls: {calls}")
        self.assertLess(installs[0], waits[0], "attempt 1 saw a live namespace and did not wait")
        self.assertLess(waits[0], installs[1], "the wait comes before attempt 2")

    def test_the_first_attempt_waits_for_a_profile_namespace_that_the_lease_time_heal_left_in_terminating(self):
        # Step 5a's heal uninstalls a few seconds before this block, with no wait.
        rc, calls, out, err = self._run_deploy_block(
            [(0, "Release kube-agents installed", "")],
            profiles_namespace_deleting=_DELETING_FROM_THE_START,
        )
        self.assertEqual(rc, 0, err)
        installs, waits = self._installs_and_waits(calls)
        self.assertEqual([calls[i] for i in waits], [self._PROFILES_NAMESPACE_WAIT], f"calls: {calls}")
        self.assertEqual(len(installs), 1, f"calls: {calls}")
        self.assertLess(waits[0], installs[0], "the wait comes before attempt 1")

    def test_a_retry_waits_after_a_failed_uninstall_that_started_the_namespace_delete(self):
        # The heal's fallback deletes the record's Secrets; the uninstall can have started
        # the namespace delete before it failed.
        rc, calls, out, err = self._run_deploy_block(
            [(1, "", _TRANSIENT_5XX), (0, "Release kube-agents installed", "")],
            history_json=_POISONED_HISTORY,
            history_exit=0,
            profiles_namespace_deleting=_DELETING_AFTER_UNINSTALL,
            helm_uninstall_exit=1,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(len([c for c in calls if c.startswith("kubectl delete secret")]), 1, f"calls: {calls}")
        installs, waits = self._installs_and_waits(calls)
        self.assertEqual([calls[i] for i in waits], [self._PROFILES_NAMESPACE_WAIT], f"calls: {calls}")
        self.assertLess(waits[0], installs[1], "the wait comes before attempt 2")

    def test_a_profile_namespace_that_is_live_or_absent_costs_one_read_for_each_attempt_and_no_wait(self):
        rc, calls, out, err = self._run_deploy_block(
            [(1, "", _TRANSIENT_5XX), (0, "Release kube-agents installed", "")],
            history_json=_POISONED_HISTORY,
            history_exit=0,
        )
        self.assertEqual(rc, 0, err)
        installs, waits = self._installs_and_waits(calls)
        self.assertEqual(waits, [], f"calls: {calls}")
        reads = [c for c in calls if c.startswith(f"kubectl get namespace {_PROFILES_NAMESPACE} ")]
        self.assertEqual(len(reads), len(installs), f"calls: {calls}")
        self.assertIn("--ignore-not-found", reads[0])

    def test_a_profile_namespace_that_does_not_go_stops_the_run_before_the_install(self):
        rc, calls, out, err = self._run_deploy_block(
            [(0, "Release kube-agents installed", "")],
            profiles_namespace_deleting=_DELETING_FROM_THE_START,
            kubectl_wait_exit=1,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual([c for c in calls if c.startswith("helm upgrade")], [], f"calls: {calls}")
        self.assertIn(f"the profile namespace {_PROFILES_NAMESPACE}", err)

    def test_a_failed_wait_prints_what_holds_the_profile_namespace(self):
        # The namespace's conditions name the kinds of objects and the finalizers that remain.
        rc, calls, out, err = self._run_deploy_block(
            [(0, "Release kube-agents installed", "")],
            profiles_namespace_deleting=_DELETING_FROM_THE_START,
            kubectl_wait_exit=1,
        )
        self.assertNotEqual(rc, 0)
        self.assertIn(_NAMESPACE_CONDITIONS, err)
        wait = next(i for i, c in enumerate(calls) if c.startswith("kubectl wait"))
        reads = [i for i, c in enumerate(calls) if c.startswith(f"kubectl get namespace {_PROFILES_NAMESPACE} ") and "conditions" in c]
        self.assertEqual(len(reads), 1, f"calls: {calls}")
        self.assertLess(wait, reads[0], "the conditions are read after the wait failed")

    def test_a_failed_read_of_the_conditions_does_not_change_the_stop(self):
        rc, calls, out, err = self._run_deploy_block(
            [(0, "Release kube-agents installed", "")],
            profiles_namespace_deleting=_DELETING_FROM_THE_START,
            kubectl_wait_exit=1,
            namespace_conditions_exit=7,
        )
        self.assertEqual(rc, 1, "the stop keeps its own status")
        self.assertEqual([c for c in calls if c.startswith("helm upgrade")], [], f"calls: {calls}")
        self.assertIn(f"the profile namespace {_PROFILES_NAMESPACE}", err)

    def test_a_wait_that_ends_reads_no_conditions(self):
        rc, calls, out, err = self._run_deploy_block(
            [(0, "Release kube-agents installed", "")],
            profiles_namespace_deleting=_DELETING_FROM_THE_START,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual([c for c in calls if "conditions" in c], [], f"calls: {calls}")

    def test_a_failed_read_of_the_profile_namespace_leaves_the_decision_to_the_install(self):
        rc, calls, out, err = self._run_deploy_block(
            [(0, "Release kube-agents installed", "")],
            profiles_namespace_deleting=_DELETING_FROM_THE_START,
            profiles_namespace_read_exit=1,
        )
        self.assertEqual(rc, 0, err)
        installs, waits = self._installs_and_waits(calls)
        self.assertEqual((len(installs), waits), (1, []), f"calls: {calls}")
        self.assertIn(f"WARNING: could not read the profile namespace {_PROFILES_NAMESPACE}", out)

    def test_the_chart_names_the_profile_namespace_as_the_script_does(self):
        template = _PROFILES_NAMESPACE_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn('printf "%s-profiles" .Release.Namespace', template)
        self.assertIn('readonly PROFILES_NAMESPACE_SUFFIX="-profiles"', _deploy_text())

    def test_transient_5xx_readyz_timeout_warns_and_proceeds_with_recovery(self):
        # When attempt 1 fails with 5xx and /readyz does not become ready within the
        # timeout window, the loop must warn on stderr and proceed with recovery calls (#2382).
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_poisoned = json.dumps([{"revision": 1, "status": "failed"}])
        rc, calls, out, err = self._run_deploy_block(
            responses,
            history_json=history_poisoned,
            history_exit=0,
            kubectl_readyz_exit=1,
        )
        self.assertEqual(rc, 0, err)
        readyz_calls = [c for c in calls if c.startswith("kubectl get --raw /readyz")]
        self.assertGreaterEqual(len(readyz_calls), 1, f"expected readyz check before recovery: {calls}")
        self.assertIn("warning: api server /readyz did not become ready within 30s; proceeding with recovery calls.", err.lower())
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 1, f"expected poisoned record to be healed even when readyz timed out: {calls}")

    def test_transient_5xx_probe_5xx_retries_and_heals_poisoned_release_record(self):
        # When attempt 1 fails with 5xx and the subsequent helm history probe also
        # experiences a transient 5xx, the probe must wait and re-probe rather than
        # treating the failure as an absent release (#2382).
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_poisoned = json.dumps([{"revision": 1, "status": "failed"}])
        history_responses = [
            (1, "", "Error: the server is currently unable to handle the request"),
            (0, history_poisoned, ""),
        ]
        rc, calls, out, err = self._run_deploy_block(
            responses,
            history_responses=history_responses,
        )
        self.assertEqual(rc, 0, err)
        cr_deletes = [c for c in calls if c.startswith("kubectl delete platformagent")]
        self.assertEqual(len(cr_deletes), 1, f"expected CR delete before uninstall: {calls}")
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 1, f"expected poisoned record to be healed before retry: {calls}")
        self.assertIn("probe attempt 1 failed", out.lower())
        self.assertIn("re-probing in 2s", out.lower())
        self.assertIn("cleared the poisoned", out.lower())

    def test_transient_5xx_persistent_probe_5xx_aborts_under_set_e(self):
        # When the helm history probe persistently fails with 5xx across re-probes,
        # heal_poisoned_release_record must stop under set -e and exit non-zero
        # rather than proceeding to attempt 2 and failing with 'has no deployed releases' (#2382).
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_responses = [
            (1, "", "Error: the server is currently unable to handle the request"),
            (1, "", "Error: the server is currently unable to handle the request"),
            (1, "", "Error: the server is currently unable to handle the request"),
        ]
        rc, calls, out, err = self._run_deploy_block(
            responses,
            history_responses=history_responses,
        )
        self.assertNotEqual(rc, 0, f"persistent probe 5xx must fail under set -e: {rc}")
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 1, f"must not issue attempt 2 when probe fails: {calls}")
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 0, f"must not issue uninstall when probe fails: {calls}")
        self.assertIn("helm history probe failed:", err)

    def test_transient_5xx_probe_cluster_unreachable_aborts_under_set_e(self):
        # When helm history probe fails with a connection error (e.g. cluster unreachable,
        # dial timeout) rather than "release: not found", retries are exhausted and set -e
        # stops the run loudly rather than skipping the heal and failing attempt 2 (#2382 bot review).
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_responses = [
            (1, "", 'Error: Kubernetes cluster unreachable: Get "https://10.0.0.1:443/version": dial tcp 10.0.0.1:443: i/o timeout\n'),
            (1, "", 'Error: Kubernetes cluster unreachable: Get "https://10.0.0.1:443/version": dial tcp 10.0.0.1:443: i/o timeout\n'),
            (1, "", 'Error: Kubernetes cluster unreachable: Get "https://10.0.0.1:443/version": dial tcp 10.0.0.1:443: i/o timeout\n'),
        ]
        rc, calls, out, err = self._run_deploy_block(
            responses,
            history_responses=history_responses,
        )
        self.assertNotEqual(rc, 0, f"persistent connection-error probe must fail under set -e: {rc}")
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 1, f"must not issue attempt 2 when probe fails: {calls}")
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 0, f"must not issue uninstall when probe fails: {calls}")
        self.assertIn("helm history probe failed:", err)
        self.assertIn("Kubernetes cluster unreachable", err)

    def test_transient_5xx_probe_cluster_unreachable_reprobes_and_heals_poisoned_release_record(self):
        # When probe attempt 1 hits a transient connection error but attempt 2 succeeds,
        # the retry loop heals the poisoned record and succeeds on attempt 2 (#2382 bot review).
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_poisoned = json.dumps([{"revision": 1, "status": "failed"}])
        history_responses = [
            (1, "", 'Error: Kubernetes cluster unreachable: Get "https://10.0.0.1:443/version": dial tcp 10.0.0.1:443: i/o timeout\n'),
            (0, history_poisoned, ""),
        ]
        rc, calls, out, err = self._run_deploy_block(
            responses,
            history_responses=history_responses,
        )
        self.assertEqual(rc, 0, err)
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 2, f"expected retry attempt 2: {calls}")
        history_calls = [c for c in calls if c.startswith("helm history")]
        self.assertEqual(len(history_calls), 2, f"expected re-probe on probe failure: {calls}")
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 1, f"expected poisoned record to be healed: {calls}")

    def test_transient_5xx_cr_delete_failure_aborts_without_uninstall(self):
        # When CR deletion fails or times out, set -e must stop the run immediately
        # without running helm uninstall --no-hooks (which would strand the CR) (#2382 bot review).
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_poisoned = json.dumps([{"revision": 1, "status": "failed"}])
        rc, calls, out, err = self._run_deploy_block(
            responses,
            history_json=history_poisoned,
            history_exit=0,
            kubectl_delete_exit=1,
        )
        self.assertNotEqual(rc, 0, f"failed CR delete must stop under set -e: {rc}")
        cr_deletes = [c for c in calls if c.startswith("kubectl delete platformagent")]
        self.assertEqual(len(cr_deletes), 1, f"expected CR delete attempt: {calls}")
        self.assertIn("--timeout=120s", cr_deletes[0])
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 0, f"no uninstall must occur if CR delete fails: {calls}")

    def test_transient_5xx_with_deployed_revision_does_not_heal_release_record(self):
        # A release with a deployed revision is healthy and must not be uninstalled (#2382 bot review).
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        history_healthy = json.dumps([{"revision": 1, "status": "deployed"}, {"revision": 2, "status": "failed"}])
        rc, calls, out, err = self._run_deploy_block(responses, history_json=history_healthy, history_exit=0)
        self.assertEqual(rc, 0, err)
        cr_deletes = [c for c in calls if c.startswith("kubectl delete platformagent")]
        self.assertEqual(len(cr_deletes), 0, f"healthy release must not delete CR: {calls}")
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 0, f"release with deployed revision must not be uninstalled: {calls}")
        self.assertNotIn("cleared the poisoned", out.lower())
        self.assertNotIn("exists with no deployed revision", out.lower())

    def test_transient_5xx_absent_release_does_not_heal_release_record(self):
        # When helm history exits 1 (fresh project or no release yet), heal must not fire.
        err_msg = "the server is currently unable to handle the request"
        responses = [
            (1, "", err_msg),
            (0, "Release kube-agents installed", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses, history_json="", history_exit=1)
        self.assertEqual(rc, 0, err)
        cr_deletes = [c for c in calls if c.startswith("kubectl delete platformagent")]
        self.assertEqual(len(cr_deletes), 0, f"absent release must not delete CR: {calls}")
        uninstalls = [c for c in calls if c.startswith("helm uninstall")]
        self.assertEqual(len(uninstalls), 0, f"absent release must not issue uninstall: {calls}")
        self.assertNotIn("cleared the poisoned", out.lower())
        self.assertNotIn("exists with no deployed revision", out.lower())

    def test_non_5xx_error_fails_immediately_without_retry(self):
        err_msg = "Error: execution error at (kube-agents/templates/deployment.yaml:10:14): invalid value"
        responses = [
            (17, "", err_msg),
            (0, "should not be reached", ""),
        ]
        rc, calls, out, err = self._run_deploy_block(responses)
        self.assertEqual(rc, 17, f"non-5xx must fail with helm exit code: {rc}")
        helm_upgrades = [c for c in calls if c.startswith("helm upgrade")]
        self.assertEqual(len(helm_upgrades), 1, f"non-5xx must not retry: {calls}")
        self.assertNotIn("retrying", out)
        self.assertIn("failed with an error that is not a transient api-server 5xx; it is not retried", err.lower())


if __name__ == "__main__":
    unittest.main()
