"""Opt-in scope ConfigMap discovery flag passthrough in deploy/shared/start-services.sh.

Verifies that start_event_watcher is 100% inert when the scope ConfigMap env
vars are unset, passes the three scope flags (plus management project and
cluster location when set) when all three are present, and warns without
passing partial flags when only a subset of the three is set.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPT = _REPO_ROOT / "deploy" / "shared" / "start-services.sh"
_FUNC_START = "\nstart_event_watcher() {\n"
_FUNC_END = "\n  watcher_pid=$!\n}\n"


def _extract_start_event_watcher(text: str) -> str:
    begin = text.index(_FUNC_START)
    end = text.index(_FUNC_END, begin) + len(_FUNC_END)
    return text[begin:end]


def _run_start_event_watcher(extra_env: dict[str, str]) -> tuple[list[str], str]:
    text = _SCRIPT.read_text()
    func_src = _extract_start_event_watcher(text)

    with tempfile.TemporaryDirectory() as tmp:
        args_file = pathlib.Path(tmp) / "watcher_args.txt"
        stub = pathlib.Path(tmp) / "k8s-event-watcher"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$@" > "{args_file}"\n'
            "exit 0\n"
        )
        stub.chmod(0o755)
        func_src = func_src.replace("/usr/local/bin/k8s-event-watcher", str(stub))
        # Break out of the supervisor retry loop after the first invocation.
        func_src = func_src.replace('sleep "${delay}"', "break")

        program = "\n".join(
            [
                "set -euo pipefail",
                "event_watcher_disabled() { return 1; }",
                "watcher_pid=''",
                "KV_DAEMON_URL='http://127.0.0.1:8699'",
                "AGENT_GATEWAY_URL='http://127.0.0.1:8642'",
                "EVENT_WATCHER_REASONS='BackOff'",
                "WATCHER_DEDUP_WINDOW='24h'",
                f"WATCHER_DEDUP_DIR='{tmp}/dedup'",
                "WATCHER_BACKOFF_MIN_COUNT='3'",
                "WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT='3'",
                "WATCHER_FAILEDSCHEDULING_MIN_COUNT='5'",
                "WATCHER_FAILEDSCHEDULING_MIN_SPAN='2m'",
                "WATCHER_SCALEUP_HOLD='15m'",
                "WATCHER_SETTLE='2m'",
                "WATCHER_QUIET_AFTER='15m'",
                "WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD='true'",
                "WATCHER_ALERT_EXCLUDE=''",
                "WATCHER_ALERT_EXCLUDE_FILE=''",
                "WATCHER_RETRY_MIN_SECONDS='1'",
                "WATCHER_RETRY_MAX_SECONDS='2'",
                "WATCHER_HEALTHY_RUN_SECONDS='60'",
                f"CREDENTIAL_PROXY_WORKSPACE_ROOT='{tmp}/data'",
                func_src,
                "start_event_watcher",
                'wait "${watcher_pid}" || true',
            ]
        )
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "EVENT_WATCHER_CLUSTER_NAME": "host"}
        env.update(extra_env)
        proc = subprocess.run(
            ["bash", "-c", program],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        if proc.returncode != 0:
            raise AssertionError(f"bash exited {proc.returncode}: {proc.stderr}")
        argv = args_file.read_text().splitlines() if args_file.exists() else []
        return argv, proc.stderr


class StartServicesScopeDiscoveryTest(unittest.TestCase):
    def test_inert_by_default_when_scope_env_unset(self) -> None:
        argv, stderr = _run_start_event_watcher({})
        for flag in (
            "--scope-file=",
            "--resolved-scope-file=",
            "--scope-clusters-file=",
            "--management-project=",
            "--cluster-location=",
        ):
            self.assertFalse(
                any(arg.startswith(flag) for arg in argv),
                f"unexpected {flag} in default argv: {argv}",
            )
        self.assertNotIn("partial scope ConfigMap env", stderr)

    def test_passes_all_scope_flags_and_direct_identity_when_set(self) -> None:
        argv, stderr = _run_start_event_watcher(
            {
                "KUBEAGENTS_SCOPE_FILE": "/etc/kube-agents/scope.json",
                "KUBEAGENTS_RESOLVED_SCOPE_FILE": "/etc/kube-agents-resolved/resolved-scope.json",
                "KUBEAGENTS_SCOPE_CLUSTERS_FILE": "/etc/kube-agents-scope-clusters/scope-clusters.json.gz",
                "KUBEAGENTS_MANAGEMENT_PROJECT": "mgmt-proj",
                "EVENT_WATCHER_CLUSTER_LOCATION": "us-central1",
            }
        )
        for expected in (
            "--scope-file=/etc/kube-agents/scope.json",
            "--resolved-scope-file=/etc/kube-agents-resolved/resolved-scope.json",
            "--scope-clusters-file=/etc/kube-agents-scope-clusters/scope-clusters.json.gz",
            "--management-project=mgmt-proj",
            "--cluster-location=us-central1",
        ):
            self.assertIn(expected, argv)
        self.assertNotIn("partial scope ConfigMap env", stderr)

    def test_partial_scope_env_warns_and_passes_no_scope_flags(self) -> None:
        all_three = {
            "KUBEAGENTS_SCOPE_FILE": "/etc/kube-agents/scope.json",
            "KUBEAGENTS_RESOLVED_SCOPE_FILE": "/etc/kube-agents-resolved/resolved-scope.json",
            "KUBEAGENTS_SCOPE_CLUSTERS_FILE": "/etc/kube-agents-scope-clusters/scope-clusters.json.gz",
        }
        keys = list(all_three)
        # All 6 non-empty proper subsets of the 3 env vars.
        for mask in range(1, (1 << len(keys)) - 1):
            partial = {keys[i]: all_three[keys[i]] for i in range(len(keys)) if mask & (1 << i)}
            with self.subTest(partial=sorted(partial)):
                argv, stderr = _run_start_event_watcher(partial)
                self.assertIn("partial scope ConfigMap env", stderr)
                for flag in ("--scope-file=", "--resolved-scope-file=", "--scope-clusters-file="):
                    self.assertFalse(any(arg.startswith(flag) for arg in argv), argv)

    def test_cluster_location_omitted_without_management_project(self) -> None:
        argv, _ = _run_start_event_watcher({"EVENT_WATCHER_CLUSTER_LOCATION": "us-central1"})
        self.assertFalse(any(arg.startswith("--cluster-location=") for arg in argv), argv)

    def test_cluster_location_omitted_without_cluster_name(self) -> None:
        argv, _ = _run_start_event_watcher(
            {
                "KUBEAGENTS_MANAGEMENT_PROJECT": "mgmt-proj",
                "EVENT_WATCHER_CLUSTER_LOCATION": "us-central1",
                "EVENT_WATCHER_CLUSTER_NAME": "",
            }
        )
        self.assertIn("--management-project=mgmt-proj", argv)
        self.assertFalse(any(arg.startswith("--cluster-location=") for arg in argv), argv)


if __name__ == "__main__":
    unittest.main()
