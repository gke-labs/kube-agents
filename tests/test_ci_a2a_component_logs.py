"""The lane keeps the logs of every A2A component pod, previous instance included.

A `spec.mode: next` deploy that fails because an A2A pod crash-loops used to
leave `describe` output and nothing else: "exit code 1", with the reason in a
container log no step collected (ci-kube-agents-eval-next build
2108361692286029824, the auth callout). hack/ci-env.sh's
collect_agent_pod_diagnostics, which both the eval's exit trap and the failure
dumper call, now reads every pod carrying the operator's A2A component label,
and every session pod the gateway spawned, and writes
a2a-<component>-<pod>.log plus a2a-<component>-<pod>-previous.log for one
with a restarted container. For each bus server it also reads the server's
/jsz, /routez and /varz from inside the pod, each under a `timeout` bound, and
records the bus pods' images (a2a-nats-images.txt). In the profiles namespace
it reads every AgentProfile worker pod still there, pool pod or a Job's pod
inside its TTL, as a2a-profile-<profile>-<pod>.log (#8622).

ci-env.sh is sourced whole and the real collector runs, with `kubectl` on PATH
replaced by a stub that answers the pod listings from fixtures and the log
reads with text naming the pod and whether it was the previous instance.
"""

import pathlib
import stat
import subprocess
import tempfile
import textwrap
import unittest

from tests._lift_shell import lift_constant
from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_ENV = _REPO_ROOT / "hack" / "ci-env.sh"

_NS = "kubeagents-system"
_CONTEXT = "gke_p_r_host"
_COMPONENT_SELECTOR = "kubeagents.x-k8s.io/a2a-component"
_SESSION_SELECTOR = "app.kubernetes.io/component=a2a-session"

_CRASHING = "platform-agent-a2a-callout-75b57d6cc9-ckj2k"
_READY = "platform-agent-a2a-callout-75b57d6cc9-qhr2l"
_NATS = "platform-agent-a2a-nats-0"
_SESSION = "a2a-session-7f3k2"
_PROFILES_NS = f"{_NS}-profiles"
_PROFILE_SELECTOR = "kubeagents.x-k8s.io/agentprofile"
_PARENT = "fleet-audit-unattended-run-8k2x1-q7z4p"
_CHILD = "cluster-read-pool-0"

# The listings, in the shape A2A_DIAG_PODS_JSONPATH prints: name, component
# label, each container's restart count. The session pod has no component
# label and two containers, the second restarted.
_COMPONENT_LISTING = f"{_CRASHING}\tcallout\t6\n{_READY}\tcallout\t0\n{_NATS}\tnats\t0\n"
_SESSION_LISTING = f"{_SESSION}\t\t0 2\n"
# The profiles namespace, in the shape A2A_DIAG_PROFILE_PODS_JSONPATH prints:
# name, profile label, restarts. A finished Job's pod, and a pool pod whose
# container restarted once.
_PROFILE_LISTING = f"{_PARENT}\tfleet-audit\t0\n{_CHILD}\tcluster\t1\n"

_KUBECTL_STUB = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    # Every call is logged, one line, so a test can pin the flags a read used.
    echo "$*" >> "${KUBECTL_CALL_LOG}"
    args=" $* "
    case "${args}" in
      *" get pods "*)
        if [ -n "${KUBECTL_LIST_FAILS:-}" ]; then
          echo "Unable to connect to the server: dial tcp: i/o timeout" >&2
          exit 1
        fi
        case "${args}" in
          *" -l kubeagents.x-k8s.io/a2a-component "*) cat "${KUBECTL_COMPONENT_LISTING}" ;;
          *" -l kubeagents.x-k8s.io/a2a-component=nats "*) printf '%s\tnats=docker.io/library/nats@sha256:aaa reloader=docker.io/natsio/r@sha256:bbb \n' platform-agent-a2a-nats-0 ;;
          *" -l app.kubernetes.io/component=a2a-session "*) cat "${KUBECTL_SESSION_LISTING}" ;;
          *" -l kubeagents.x-k8s.io/agentprofile "*) cat "${KUBECTL_PROFILE_LISTING}" ;;
          # The agent diagnostics' own namespace-wide pod status read.
          *) : ;;
        esac
        ;;
      *" exec pod/"*)
        pod="${args#* exec pod/}"
        pod="${pod%% *}"
        url="${args% }"
        url="${url##* }"
        if [ -n "${KUBECTL_EXEC_FAILS:-}" ]; then
          echo "error: unable to upgrade connection: container not found" >&2
          exit 1
        fi
        printf '{"pod":"%s","url":"%s"}\n' "${pod}" "${url}"
        ;;
      *" logs pod/"*)
        pod="${args#* logs pod/}"
        pod="${pod%% *}"
        case "${args}" in
          *" --previous "*) echo "PREVIOUS ${pod}: auth callout exiting" ;;
          *" --limit-bytes="*) echo "${KUBECTL_HEAD_TEXT:-HEAD ${pod}: Starting nats-server}" ;;
          *) echo "CURRENT ${pod}" ;;
        esac
        ;;
      *) : ;;
    esac
    exit 0
    """
)


# A `timeout` that logs its bound and runs the command, so a test can pin that
# every exec runs under it.
_TIMEOUT_STUB = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    echo "timeout $*" >> "${KUBECTL_CALL_LOG}"
    [ "$1" = "--foreground" ] && shift
    shift
    exec "$@"
    """
)


class A2AComponentLogsTest(unittest.TestCase):
    def collect(self, *, component_listing=_COMPONENT_LISTING, session_listing=_SESSION_LISTING, profile_listing=_PROFILE_LISTING, list_fails=False, prefix="", exec_fails=False, head_text=""):
        """Runs collect_agent_pod_diagnostics under `set -euo pipefail`, as the
        eval's trap does. Returns the result, the artifacts dir and the calls."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        kubectl = bin_dir / "kubectl"
        kubectl.write_text(_KUBECTL_STUB)
        kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
        timeout = bin_dir / "timeout"
        timeout.write_text(_TIMEOUT_STUB)
        timeout.chmod(timeout.stat().st_mode | stat.S_IEXEC)
        artifacts = root / "artifacts"
        calls = root / "calls.log"
        calls.touch()
        (root / "component.txt").write_text(component_listing)
        (root / "session.txt").write_text(session_listing)
        (root / "profile.txt").write_text(profile_listing)
        env = get_isolated_test_env(
            overrides={
                "ARTIFACTS": str(artifacts),
                "KUBECTL_CALL_LOG": str(calls),
                "KUBECTL_COMPONENT_LISTING": str(root / "component.txt"),
                "KUBECTL_SESSION_LISTING": str(root / "session.txt"),
                "KUBECTL_PROFILE_LISTING": str(root / "profile.txt"),
                "AGENT_CLUSTER_CONTEXT": _CONTEXT,
                "KUBECTL_LIST_FAILS": "1" if list_fails else "",
                "KUBECTL_EXEC_FAILS": "1" if exec_fails else "",
                "KUBECTL_HEAD_TEXT": head_text,
            },
            bin_dir=str(bin_dir),
            absent=("TARGET_NAMESPACE", "NAMESPACE"),
        )
        script = textwrap.dedent(
            f"""\
            set -euo pipefail
            source {_CI_ENV}
            AGENT_DIAG_PREFIX={prefix!r}
            collect_agent_pod_diagnostics
            echo "collector returned=$?"
            """
        )
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, check=False, env=env)
        return result, artifacts, calls.read_text().splitlines()

    def logs_calls(self, calls, pod):
        return [c for c in calls if f" logs pod/{pod} " in f" {c} "]

    def test_a_crash_looping_callout_gets_its_current_and_previous_log(self) -> None:
        result, artifacts, calls = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("collector returned=0", result.stdout)
        self.assertEqual((artifacts / f"a2a-callout-{_CRASHING}.log").read_text(), f"CURRENT {_CRASHING}\n")
        self.assertEqual(
            (artifacts / f"a2a-callout-{_CRASHING}-previous.log").read_text(),
            f"PREVIOUS {_CRASHING}: auth callout exiting\n",
        )
        reads = self.logs_calls(calls, _CRASHING)
        self.assertEqual(len(reads), 2, reads)
        for read in reads:
            self.assertIn(f"--context {_CONTEXT}", read)
            self.assertIn(f"-n {_NS}", read)
            self.assertIn("--all-containers", read)
            self.assertIn("--ignore-errors", read)
            self.assertIn("--prefix", read)
            self.assertIn("--tail=", read)
        self.assertEqual(sum("--previous" in r for r in reads), 1, reads)

    def test_a_pod_that_never_restarted_gets_no_previous_read(self) -> None:
        result, artifacts, calls = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        for component, pod in (("callout", _READY), ("nats", _NATS)):
            with self.subTest(pod=pod):
                self.assertEqual((artifacts / f"a2a-{component}-{pod}.log").read_text(), f"CURRENT {pod}\n")
                self.assertFalse((artifacts / f"a2a-{component}-{pod}-previous.log").exists())
                self.assertFalse(any("--previous" in c for c in self.logs_calls(calls, pod)))

    def test_a_session_pod_is_named_worker_and_any_restarted_container_counts(self) -> None:
        result, artifacts, calls = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((artifacts / f"a2a-worker-{_SESSION}.log").exists())
        self.assertTrue((artifacts / f"a2a-worker-{_SESSION}-previous.log").exists())
        selectors = [c for c in calls if " get pods " in f" {c} " and " -l " in f" {c} "]
        self.assertTrue(any(f"-l {_COMPONENT_SELECTOR} " in f"{c} " for c in selectors), selectors)
        self.assertTrue(any(f"-l {_SESSION_SELECTOR} " in f"{c} " for c in selectors), selectors)

    def test_a_prefix_reaches_the_file_names(self) -> None:
        result, artifacts, _ = self.collect(prefix="rearmed-")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((artifacts / f"rearmed-a2a-callout-{_CRASHING}-previous.log").exists())
        self.assertTrue((artifacts / "rearmed-a2a-component-pods.txt").exists())
        self.assertFalse((artifacts / f"a2a-callout-{_CRASHING}.log").exists())

    def test_an_install_with_no_a2a_pods_gains_no_log_files(self) -> None:
        result, artifacts, calls = self.collect(component_listing="", session_listing="", profile_listing="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.name for p in artifacts.glob("a2a-*.log")), [])
        self.assertEqual([c for c in calls if " logs pod/" in f" {c}"], [])

    def test_a_failed_listing_is_on_record_and_does_not_fail_the_step(self) -> None:
        result, artifacts, calls = self.collect(list_fails=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("collector returned=0", result.stdout)
        self.assertIn("Unable to connect to the server", (artifacts / "a2a-component-pods.txt").read_text())
        self.assertEqual(sorted(p.name for p in artifacts.glob("a2a-*.log")), [])
        self.assertEqual([c for c in calls if " logs pod/" in f" {c}"], [])

    def test_the_pod_count_is_bounded(self) -> None:
        many = "".join(f"platform-agent-a2a-x-{i:03d}\tverifier\t1\n" for i in range(60))
        result, artifacts, _ = self.collect(component_listing=many, session_listing="")
        self.assertEqual(result.returncode, 0, result.stderr)
        current = [p for p in artifacts.glob("a2a-verifier-*.log") if not p.name.endswith("-previous.log")]
        bound = int(lift_constant("A2A_DIAG_MAX_PODS", _CI_ENV.read_text(), _CI_ENV).split("=", 1)[1])
        self.assertLess(bound, 60)
        self.assertEqual(len(current), bound)
        self.assertIn(f"truncated: read the first {bound} pods", (artifacts / "a2a-component-pods.txt").read_text())


    def test_a_bus_server_gets_its_monitoring_views_and_the_images_on_record(self) -> None:
        # The meta cluster's peer state (/jsz), the routes and the build:
        # what a "no suitable peers for placement" on three serving servers
        # needs (#5644's today smoke run), read from inside each server's pod.
        result, artifacts, calls = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in ("jsz", "routez", "varz"):
            with self.subTest(path=path):
                dump = (artifacts / f"a2a-nats-{_NATS}-{path}.json").read_text()
                self.assertIn(f'"pod":"{_NATS}"', dump)
                self.assertIn(f"http://127.0.0.1:8222/{path}", dump)
        execs = [c for c in calls if " exec pod/" in f" {c}" and not c.startswith("timeout ")]
        self.assertEqual(len(execs), 3, execs)
        bound = lift_constant("A2A_DIAG_NATS_EXEC_BOUND_SECONDS", _CI_ENV.read_text(), _CI_ENV).split("=", 1)[1].strip()
        bounded = [c for c in calls if c.startswith(f"timeout --foreground {bound} kubectl ") and f" exec pod/{_NATS} " in c]
        self.assertEqual(len(bounded), 3, calls)
        for read in execs:
            self.assertIn(f"exec pod/{_NATS} ", read)
            self.assertIn(f"--context {_CONTEXT}", read)
            self.assertIn(f"-n {_NS}", read)
            self.assertIn("-c nats", read)
            self.assertIn("wget -qO- -T ", read)
        images = (artifacts / "a2a-nats-images.txt").read_text()
        self.assertIn("nats=docker.io/library/nats@sha256:aaa", images)

    def test_a_bus_server_gets_the_head_of_its_log(self) -> None:
        # The bring-up, where the meta group forms, is at the start of a log a
        # long debug-level run pushes out of the tail (#5708).
        result, artifacts, calls = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"HEAD {_NATS}: Starting nats-server", (artifacts / f"a2a-nats-{_NATS}-head.log").read_text())
        limit = lift_constant("A2A_DIAG_NATS_HEAD_MAX_BYTES", _CI_ENV.read_text(), _CI_ENV).split("=", 1)[1].strip()
        heads = [c for c in self.logs_calls(calls, _NATS) if "--limit-bytes=" in c]
        self.assertEqual(len(heads), 1, calls)
        self.assertIn("-c nats", heads[0])
        self.assertIn(f"--context {_CONTEXT}", heads[0])
        self.assertIn("--limit-bytes=2097152", heads[0], limit)
        self.assertNotIn("not the server's bring-up", (artifacts / f"a2a-nats-{_NATS}-head.log").read_text())
        # Only bus servers get a head read.
        for pod in (_CRASHING, _READY, _SESSION):
            self.assertFalse([c for c in self.logs_calls(calls, pod) if "--limit-bytes=" in c])

    def test_a_head_without_the_bring_up_says_so(self) -> None:
        # A rotated log (or a failed read) has no "Starting nats-server" at its
        # start; the file says it isn't the bring-up rather than pass for one.
        result, artifacts, _ = self.collect(head_text="[DBG] Client Ping Timer")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not the server's bring-up", (artifacts / f"a2a-nats-{_NATS}-head.log").read_text())

    def test_the_rollback_prefix_reaches_the_bus_server_files(self) -> None:
        result, artifacts, _ = self.collect(prefix="rollback-")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((artifacts / f"rollback-a2a-nats-{_NATS}-jsz.json").exists())
        self.assertTrue((artifacts / f"rollback-a2a-nats-{_NATS}-head.log").exists())
        self.assertTrue((artifacts / "rollback-a2a-nats-images.txt").exists())
        self.assertFalse((artifacts / f"a2a-nats-{_NATS}-jsz.json").exists())

    def test_only_bus_servers_are_read_from_inside(self) -> None:
        _, _, calls = self.collect()
        for pod in (_CRASHING, _READY, _SESSION):
            with self.subTest(pod=pod):
                self.assertFalse(any(f" exec pod/{pod} " in f" {c} " for c in calls))

    def test_a_server_that_does_not_answer_leaves_the_error_and_does_not_fail_the_step(self) -> None:
        result, artifacts, _ = self.collect(exec_fails=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("collector returned=0", result.stdout)
        self.assertIn("unable to upgrade connection", (artifacts / f"a2a-nats-{_NATS}-jsz.json").read_text())

    def test_a_profile_worker_pod_gets_its_log_from_the_profiles_namespace(self) -> None:
        # A profile task's worker runs in <release namespace>-profiles; a Job's
        # pod is gone a few minutes after its task, so the dump keeps what is
        # still there (#8622).
        result, artifacts, calls = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((artifacts / f"a2a-profile-fleet-audit-{_PARENT}.log").read_text(), f"CURRENT {_PARENT}\n")
        self.assertFalse((artifacts / f"a2a-profile-fleet-audit-{_PARENT}-previous.log").exists())
        self.assertTrue((artifacts / f"a2a-profile-cluster-{_CHILD}-previous.log").exists())
        listings = [c for c in calls if f"-l {_PROFILE_SELECTOR} " in f"{c} "]
        self.assertEqual(len(listings), 1, calls)
        self.assertIn(f"-n {_PROFILES_NS} ", f"{listings[0]} ")
        self.assertIn(f"--context {_CONTEXT}", listings[0])
        for pod in (_PARENT, _CHILD):
            for read in self.logs_calls(calls, pod):
                with self.subTest(pod=pod, read=read):
                    self.assertIn(f"-n {_PROFILES_NS} ", f"{read} ")
                    self.assertIn(f"--context {_CONTEXT}", read)
                    self.assertIn("--all-containers", read)
                    self.assertIn("--ignore-errors", read)
                    self.assertIn("--tail=", read)
        self.assertIn(_PARENT, (artifacts / "a2a-profile-pods.txt").read_text())

    def test_a_prefix_reaches_the_profile_files(self) -> None:
        result, artifacts, _ = self.collect(prefix="rearmed-")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((artifacts / f"rearmed-a2a-profile-fleet-audit-{_PARENT}.log").exists())
        self.assertTrue((artifacts / "rearmed-a2a-profile-pods.txt").exists())
        self.assertFalse((artifacts / f"a2a-profile-fleet-audit-{_PARENT}.log").exists())

    def test_a_failed_profile_listing_is_on_record(self) -> None:
        result, artifacts, _ = self.collect(list_fails=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Unable to connect to the server", (artifacts / "a2a-profile-pods.txt").read_text())

    def test_the_profile_pod_count_has_its_own_bound(self) -> None:
        many = "".join(f"cluster-read-pool-{i:03d}\tcluster\t0\n" for i in range(60))
        result, artifacts, _ = self.collect(profile_listing=many)
        self.assertEqual(result.returncode, 0, result.stderr)
        bound = int(lift_constant("A2A_DIAG_MAX_PROFILE_PODS", _CI_ENV.read_text(), _CI_ENV).split("=", 1)[1])
        self.assertLess(bound, 60)
        self.assertEqual(len(list(artifacts.glob("a2a-profile-cluster-*.log"))), bound)
        self.assertIn(f"truncated: read the first {bound} pods", (artifacts / "a2a-profile-pods.txt").read_text())
        # The component pods are read in full beside it.
        self.assertTrue((artifacts / f"a2a-callout-{_CRASHING}.log").exists())

    def test_no_bus_server_means_no_image_listing(self) -> None:
        result, artifacts, calls = self.collect(component_listing=f"{_READY}\tcallout\t0\n", session_listing="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((artifacts / "a2a-nats-images.txt").exists())
        self.assertEqual([c for c in calls if " exec pod/" in f" {c}"], [])


if __name__ == "__main__":
    unittest.main()
