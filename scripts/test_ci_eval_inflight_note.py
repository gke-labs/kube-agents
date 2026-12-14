"""The in-flight note release: a repetition that died mid-run does not refuse the next.

`audit_report.py start` leaves `/opt/data/scratch/inflight_<audit>.json` on the
sandbox pod and refuses while one younger than two hours exists; `finish`
removes it. A repetition whose worker died between the two leaves the note,
and the next repetition of the case (and, on a stream two cases share, the
sibling case's first) starts inside those two hours and is refused.
`hack/ci-eval-pr.sh` therefore releases that unit's stream's note before each
audit unit, from the same place the ledger reset runs, just before it. What
has to hold,
checked against the shell that ships (lifted out of the script) with
`kubectl` and `timeout` stubbed:

  - it reaches one pod only: the leased project's host-cluster context
    (AGENT_CLUSTER_CONTEXT, which names PROJECT_ID), the lease's namespace, the
    operator's `<agent>-shell` StatefulSet's one replica, container `shell`;
  - it removes two paths only: the stream's note under /opt/data/scratch and,
    after it, the stream's chat report (#9236), the audit id a bare label,
    both handed to the pod's shell as data rather than spliced into a command
    line; the `.lock` beside the note stays; a note it could not remove exits
    non-zero and warns, a chat report it could not remove is named only;
  - a note that is there is given the grace period to be released by its own
    run first, since a unit that ended on its ceiling may have left a live
    worker, and is removed only if it outlives that;
  - the exec is bounded outside kubectl, so a hung stream cannot hold the
    task and stream locks, and the lock deadline grants a unit its grace;
  - a release that cannot run says why and the unit goes on: no context, a
    context that is another project's, no kubectl, an exec that fails or
    times out;
  - it sits with the ledger reset: before it, so a `finish` the grace waits
    for lands in the ledger the reset then retires rather than opening a
    fresh one the next `start` would carry; before devops-bench, inside the
    task and stream locks, over the ledger stream of a case that writes one
    and over each declared stream of a case that grades from the report
    store; the reset alone stays gated on the ledger.
"""

import os
import pathlib
import re
import shlex
import subprocess
import tempfile
import textwrap
import threading
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
DEPLOY = REPO_ROOT / "hack" / "ci-deploy.sh"
OPERATOR_MANIFESTS = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "shell_sandbox_manifests.go"
AUDIT_REPORT = REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "audit_report.py"

PROJECT = "kube-agents-evals-2"
CONTEXT = f"gke_{PROJECT}_us-central1_platform-agent-host"
NAMESPACE = "kubeagents-system"
POD = "platform-agent-shell-0"
NOTE = "/opt/data/scratch/inflight_compliance-audit.json"
CHAT_REPORT = "/opt/data/scratch/chat_report_compliance-audit.json"

CONSTANT_LINES = [
    r"^readonly EVAL_SANDBOX_CONTAINER=.*$",
    r"^readonly EVAL_SANDBOX_SCRATCH_DIR=.*$",
    r"^readonly EVAL_SANDBOX_EXEC_TIMEOUT=.*$",
    r"^readonly EVAL_SANDBOX_EXEC_ROUND_TRIP_SECONDS=.*$",
    r"^readonly EVAL_INFLIGHT_GRACE_SECONDS=.*$",
    r"^readonly EVAL_INFLIGHT_POLL_STEP_SECONDS=.*$",
]


def lifted(name: str) -> str:
    src = SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{.*?^\}}$", src, re.DOTALL | re.MULTILINE)
    if match is None:  # pragma: no cover - a rename should say so loudly
        raise AssertionError(f"{name}() not found in {SCRIPT}")
    return match.group(0)


def lifted_line(pattern: str) -> str:
    match = re.search(pattern, SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, pattern
    return match.group(0)


def grace_seconds() -> int:
    return int(lifted_line(CONSTANT_LINES[4]).split("=", 1)[1])


def round_trip_seconds() -> int:
    return int(lifted_line(CONSTANT_LINES[3]).split("=", 1)[1])


def poll_step_seconds() -> int:
    return int(lifted_line(CONSTANT_LINES[5]).split("=", 1)[1])


def release_loop() -> str:
    """The release loop in run_one_unit, as shipped."""
    match = re.search(r"^  local note_stream\n  for note_stream in .*?\n  done\n", lifted("run_one_unit"), re.DOTALL | re.MULTILINE)
    assert match, "run_one_unit no longer releases the in-flight note in a note_stream loop"
    return match.group(0)


def pod_snippet() -> str:
    """The script the pod's shell runs, as shipped."""
    match = re.search(r"sh -c '(.*?)' sh \"\$\{note\}\"", lifted("release_inflight_note"), re.DOTALL)
    assert match, "the pod snippet is no longer a single-quoted sh -c body"
    return match.group(1)


def run_bash(body: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -uo pipefail\n" + body],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


# Records its argv NUL-separated (the pod snippet spans lines) and answers as
# told; kubectl itself is never run.
STUB_KUBECTL = textwrap.dedent(
    """\
    #!/bin/bash
    printf '%s\\0' "$@" > "${KUBECTL_ARGV_FILE}"
    printf '%s' "${KUBECTL_OUT:-}"
    exit "${KUBECTL_RC:-0}"
    """
)

# Records the bound it was asked for, then runs the command (or plays the
# real timeout's 124 when told to); shadows the system one on every platform.
STUB_TIMEOUT = textwrap.dedent(
    """\
    #!/bin/bash
    printf '%s\\n' "$1" "$2" > "${TIMEOUT_ARGV_FILE}"
    shift 2
    if [ -n "${TIMEOUT_FIRES:-}" ]; then exit 124; fi
    exec "$@"
    """
)


class ReleaseStepTest(unittest.TestCase):
    """release_inflight_note with kubectl and timeout stubbed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.dir / "empty").mkdir()
        for name, text in [("kubectl", STUB_KUBECTL), ("timeout", STUB_TIMEOUT)]:
            stub = self.bin / name
            stub.write_text(text)
            stub.chmod(0o755)
        self.argv_file = self.dir / "argv"
        self.timeout_file = self.dir / "timeout-argv"

    def run_step(
        self,
        label="compliance-rbac-overgrant rep 2",
        audit_id="compliance-audit",
        project=PROJECT,
        context=CONTEXT,
        namespace=NAMESPACE,
        kubectl=True,
        out=f"none at {NOTE}",
        rc=0,
        timeout_fires=False,
        extra="",
    ):
        path = f"{self.bin}:{os.environ.get('PATH', '')}" if kubectl else str(self.dir / "empty")
        body = "\n".join(
            [
                f'export PATH="{path}"',
                f'PROJECT_ID="{project}"; AGENT_CLUSTER_CONTEXT="{context}"; TARGET_NAMESPACE="{namespace}"',
                'AGENT_SERVICE_NAME="platform-agent"',
                extra,
                *(lifted_line(pattern) for pattern in CONSTANT_LINES),
                lifted("release_inflight_note"),
                f"release_inflight_note {shlex.quote(label)} {shlex.quote(audit_id)}",
                'echo "RC=$?"',
            ]
        )
        return run_bash(
            body,
            {
                "KUBECTL_ARGV_FILE": str(self.argv_file),
                "KUBECTL_OUT": out,
                "KUBECTL_RC": str(rc),
                "TIMEOUT_ARGV_FILE": str(self.timeout_file),
                "TIMEOUT_FIRES": "1" if timeout_fires else "",
            },
        )

    def argv(self):
        return self.argv_file.read_text().split("\0")[:-1]

    def test_the_unit_release_reaches_the_lease_pod_and_the_streams_note_only(self):
        result = self.run_step()
        self.assertIn("RC=0", result.stdout, result.stderr)
        argv = self.argv()
        self.assertEqual(
            argv[:12],
            ["--context", CONTEXT, "-n", NAMESPACE, "exec", POD, "-c", "shell", "--request-timeout=30s", "--", "sh", "-c"],
        )
        # The note, the grace, the poll step and the chat report are the
        # shell's positionals, never part of the -c script.
        self.assertEqual(argv[13:], ["sh", NOTE, str(grace_seconds()), str(poll_step_seconds()), CHAT_REPORT])
        self.assertIn('"$1"', argv[12])
        self.assertNotIn("compliance-audit", argv[12])
        self.assertNotIn(".lock", " ".join(argv))
        self.assertIn(f"In-flight note (compliance-rbac-overgrant rep 2): none at {NOTE}", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_the_exec_is_bounded_by_the_grace_plus_one_round_trip(self):
        # Outside kubectl, which cannot bound its own exec stream.
        self.run_step()
        self.assertEqual(self.timeout_file.read_text().splitlines(), ["--foreground", str(grace_seconds() + round_trip_seconds())])
        # And the bound sits outside kubectl: --request-timeout covers the
        # upgrade round trip only, not the exec stream.
        function = lifted("release_inflight_note")
        self.assertIn('bound=(timeout --foreground "${budget}")', function)
        self.assertIn("command -v timeout >/dev/null 2>&1 || bound=()", function)

    def test_a_timed_out_exec_warns_and_the_unit_goes_on(self):
        result = self.run_step(timeout_fires=True)
        self.assertIn(
            f"WARNING: In-flight note (compliance-rbac-overgrant rep 2): kubectl exec into {NAMESPACE}/{POD} exited 124 (timed out after {grace_seconds() + round_trip_seconds()}s; the loop left in the pod may still remove the note, and the chat report most likely stays for the next unit's release)",
            result.stderr,
        )
        self.assertFalse(self.argv_file.exists())
        self.assertIn("RC=0", result.stdout)

    def test_the_pods_shell_snippet_removes_the_streams_chat_report_after_the_note(self):
        """#9236: the stream's chat report goes; every other scratch file stays,
        the chat route's manifest included, and a snippet that found nothing, or
        could not remove the report, still exits 0 (a non-zero exec warns about
        the note)."""
        snippet = pod_snippet()
        note = self.dir / "inflight_compliance-audit.json"
        report = self.dir / "chat_report_compliance-audit.json"
        kept = [
            self.dir / "chat_manifest_compliance-audit.json",
            self.dir / "chat_report_other-audit.json",
            self.dir / "findings_compliance-audit.json",
            self.dir / "inflight_compliance-audit.json.lock",
            self.dir / "reply.md",
        ]
        for path in [report, *kept]:
            path.write_text("{}")

        def run(target):
            return subprocess.run(
                ["sh", "-c", snippet, "sh", str(note), "0", str(poll_step_seconds()), str(target)],
                capture_output=True,
                text=True,
                check=False,
            )

        result = run(report)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"removed {report}, an earlier run record", result.stdout)
        self.assertFalse(report.exists())
        self.assertTrue(all(path.exists() for path in kept))
        result = run(report)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"none at {note}"), result.stderr)
        # A report that cannot be removed (a non-empty directory here) is named; the exit stays 0.
        stuck = self.dir / "stuck"
        (stuck / "inner").mkdir(parents=True)
        result = run(stuck)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"could not remove {stuck}", result.stdout)

    def test_a_note_that_cannot_be_removed_still_exits_non_zero(self):
        """The exit status is the note's, so the caller's warning fires for it,
        whatever the chat report's removal did."""
        snippet = pod_snippet()
        note = self.dir / "inflight_compliance-audit.json"
        (note / "inner").mkdir(parents=True)  # rm -f cannot remove a non-empty directory
        report = self.dir / "chat_report_compliance-audit.json"
        report.write_text("{}")
        result = subprocess.run(
            ["sh", "-c", snippet, "sh", str(note), "0", str(poll_step_seconds()), str(report)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn(f"removed {note}", result.stdout)
        self.assertIn(f"removed {report}, an earlier run record", result.stdout)

    def test_a_dead_repetitions_verdict_is_inherited_until_the_report_goes(self):
        """The leak, against audit_report.py itself: a `finish` that died after
        saving its verdict leaves a record the next repetition's run adopts within
        the TTL, handing it that verdict as an earlier `finish` of its own run.
        Removing the report, as the release does, ends it."""
        import importlib.util
        from datetime import datetime, timedelta, timezone

        previous = os.environ.get("FLEET_AUDIT_SCRATCH_DIR")
        os.environ["FLEET_AUDIT_SCRATCH_DIR"] = str(self.dir)
        try:
            spec = importlib.util.spec_from_file_location("audit_report_9236", AUDIT_REPORT)
            audit = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(audit)
        finally:
            if previous is None:
                os.environ.pop("FLEET_AUDIT_SCRATCH_DIR", None)
            else:
                os.environ["FLEET_AUDIT_SCRATCH_DIR"] = previous
        self.assertEqual(audit.SCRATCH_DIR, str(self.dir))
        stream, repo = "compliance-audit", "acme/gitops"
        first = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        second = first + timedelta(minutes=30)

        audit.open_chat_report(stream, repo, first)
        audit.save_chat_verdict(stream, repo, False, [], first, news=True)  # then the worker died

        audit.open_chat_report(stream, repo, second)
        self.assertTrue(audit.silent_floor(audit.earlier_finish(stream, repo, second)))

        pathlib.Path(audit.chat_report_path_for(stream)).unlink()
        audit.open_chat_report(stream, repo, second)
        self.assertIsNone(audit.earlier_finish(stream, repo, second))

    def test_the_chat_report_name_is_the_one_audit_report_writes(self):
        source = AUDIT_REPORT.read_text(encoding="utf-8")
        self.assertIn('return f"{SCRATCH_DIR}/chat_report_{audit_id}.json"', source)
        self.assertIn('SCRATCH_DIR = os.environ.get("FLEET_AUDIT_SCRATCH_DIR") or "/opt/data/scratch"', source)
        function = lifted("release_inflight_note")
        self.assertIn('chat_report="${EVAL_SANDBOX_SCRATCH_DIR}/chat_report_${audit_id}.json"', function)
        # The chat route's manifest is a live chat-request case's, under no stream lock.
        self.assertNotIn('chat_manifest="', function)

    def test_the_pods_shell_snippet_removes_a_note_only_after_its_grace(self):
        # The snippet as shipped, run by a local sh against real files: with
        # no grace a note is removed at once; with a grace, a note its own run
        # releases in time is left to it; one that outlives the grace goes.
        # The lock beside the note is never touched. The poll step is the
        # named constant, handed in as the third positional.
        snippet = pod_snippet()
        self.assertIn('sleep "$3"; n=$((n + $3))', snippet)
        self.assertEqual(poll_step_seconds(), 5)
        lock = self.dir / "inflight_compliance-audit.json.lock"
        lock.touch()

        def run(note, grace):
            return subprocess.run(
                ["sh", "-c", snippet, "sh", str(note), str(grace), str(poll_step_seconds())], capture_output=True, text=True, check=False
            )

        note = self.dir / "inflight_compliance-audit.json"
        note.write_text('{"audit": "compliance-audit"}')
        result = run(note, 0)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"removed {note} after waiting 0s for its run"), result.stderr)
        self.assertFalse(note.exists())
        result = run(note, 0)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"none at {note}"), result.stderr)

        note.write_text('{"audit": "compliance-audit"}')
        releaser = threading.Timer(1.0, note.unlink)
        releaser.start()
        self.addCleanup(releaser.cancel)
        result = run(note, 5)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"released by its own run after 5s: {note}"), result.stderr)

        note.write_text('{"audit": "compliance-audit"}')
        started = time.monotonic()
        result = run(note, 5)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"removed {note} after waiting 5s for its run"), result.stderr)
        self.assertGreaterEqual(time.monotonic() - started, 5.0)
        self.assertFalse(note.exists())
        self.assertTrue(lock.exists())

    def test_the_pod_can_be_named_and_defaults_to_the_agents_shell(self):
        result = self.run_step(extra='EVAL_SANDBOX_POD="other-shell-0"')
        self.assertEqual(self.argv()[5], "other-shell-0")
        self.assertIn("RC=0", result.stdout)
        # AGENT_SERVICE_NAME is what the script exports for the agent; the
        # default pod is that name's StatefulSet, replica 0.
        self.assertIn('pod="${EVAL_SANDBOX_POD:-${AGENT_SERVICE_NAME}-shell-0}"', lifted("release_inflight_note"))

    def test_a_context_that_is_not_the_projects_is_refused_before_any_call(self):
        for context in [
            "gke_kube-agents-evals-3_us-central1_platform-agent-host",
            # The project's name as a prefix of another's: the underscore after
            # PROJECT_ID is part of the match.
            "gke_kube-agents-evals-22_us-central1_platform-agent-host",
            "kube-agents-evals-2",
            "gke_other_us-central1_kube-agents-evals-2",
        ]:
            with self.subTest(context=context):
                result = self.run_step(label="lease-x", context=context)
                self.assertIn(
                    f"WARNING: In-flight note (lease-x): skipped, AGENT_CLUSTER_CONTEXT={context} does not name PROJECT_ID={PROJECT}",
                    result.stderr,
                )
                self.assertFalse(self.argv_file.exists())
                self.assertIn("RC=0", result.stdout)

    def test_an_unset_project_context_or_namespace_skips_out_loud(self):
        for field in ["project", "context", "namespace"]:
            with self.subTest(field=field):
                result = self.run_step(**{field: ""})
                self.assertIn("skipped, PROJECT_ID, AGENT_CLUSTER_CONTEXT or TARGET_NAMESPACE is unset", result.stdout)
                self.assertIn("the compliance-audit stream keeps whatever note is on the sandbox", result.stdout)
                self.assertFalse(self.argv_file.exists())
                self.assertIn("RC=0", result.stdout)
                self.assertEqual(result.stderr, "")

    def test_an_audit_id_that_is_not_a_bare_label_is_refused_without_a_call(self):
        for audit_id in ["", "../etc", "a b", "x;y", "$(x)", "compliance audit", "a/b", "*"]:
            with self.subTest(audit_id=audit_id):
                result = self.run_step(audit_id=audit_id)
                self.assertIn(f"skipped, audit id '{audit_id}' is not a bare label", result.stdout)
                self.assertFalse(self.argv_file.exists())
                self.assertIn("RC=0", result.stdout)
        # The ids the cases carry are bare labels.
        for audit_id in ["compliance-audit", "fleet-consistency-drift", "security-patch-orchestrator", "ai-security-audit"]:
            with self.subTest(audit_id=audit_id):
                self.run_step(audit_id=audit_id)
                self.assertEqual(self.argv()[14], f"/opt/data/scratch/inflight_{audit_id}.json")

    def test_no_kubectl_on_path_skips_out_loud(self):
        result = self.run_step(kubectl=False)
        self.assertIn("In-flight note (compliance-rbac-overgrant rep 2): skipped, no kubectl on PATH", result.stdout)
        self.assertFalse(self.argv_file.exists())
        self.assertIn("RC=0", result.stdout)

    def test_a_failing_exec_warns_and_the_unit_goes_on(self):
        result = self.run_step(out="error: unable to upgrade connection: container not found", rc=1)
        self.assertIn(
            f"WARNING: In-flight note (compliance-rbac-overgrant rep 2): kubectl exec into {NAMESPACE}/{POD} exited 1 (error: unable to upgrade connection: container not found)",
            result.stderr,
        )
        self.assertIn("a repetition refused at start prints START REFUSED naming it", result.stderr)
        self.assertNotIn("removed", result.stdout)
        self.assertIn("RC=0", result.stdout)


class NamesTest(unittest.TestCase):
    """The pod, container, path and grace come from the code that defines them."""

    def test_the_pod_and_container_are_the_operators(self):
        manifests = OPERATOR_MANIFESTS.read_text(encoding="utf-8")
        self.assertIn('return agent.Name + "-shell"', manifests)
        self.assertRegex(manifests, r'shellSandboxContainerName\s*=\s*"shell"')
        self.assertRegex(manifests, r"Name:\s+shellSandboxContainerName,")
        self.assertIn("statefulset/platform-agent-shell", DEPLOY.read_text(encoding="utf-8"))
        self.assertEqual(lifted_line(CONSTANT_LINES[0]), 'readonly EVAL_SANDBOX_CONTAINER="shell"')

    def test_the_note_path_is_the_one_start_writes(self):
        self.assertEqual(lifted_line(CONSTANT_LINES[1]), 'readonly EVAL_SANDBOX_SCRATCH_DIR="/opt/data/scratch"')
        function = lifted("release_inflight_note")
        self.assertIn('note="${EVAL_SANDBOX_SCRATCH_DIR}/inflight_${audit_id}.json"', function)
        self.assertNotIn(".lock", function)
        script = AUDIT_REPORT.read_text(encoding="utf-8")
        if "def inflight_path_for" not in script:
            self.skipTest("audit_report.py carries no in-flight note on this tree; the path is pinned once the guard lands")
        self.assertIn('f"{SCRATCH_DIR}/inflight_{audit_id}.json"', script)
        self.assertIn('or "/opt/data/scratch"', script)

    def test_the_lock_deadline_grants_a_unit_its_grace_on_top_of_the_ceiling(self):
        # A same-task waiter's deadline is the holder's ceiling plus grading
        # and teardown; a holder that spends the grace before its run must
        # not push the waiter past it, so the grace is in the deadline.
        self.assertIn('lock_deadline="$(stream_lock_deadline "${name}" "${audit_id}" "${streams}")"', lifted("run_one_unit"))
        self.assertIn(
            "($(unit_delegation_timeout \"$1\") + UNIT_LOCK_ALLOWANCE_SECONDS + EVAL_INFLIGHT_GRACE_SECONDS * notes + run_wait)",
            lifted("stream_lock_deadline"),
        )
        self.assertEqual(grace_seconds(), 300)

    def deadline(self, audit_id: str, streams: str, matrix: tuple[str, ...]) -> int:
        # The deadline with every other term pinned, so the grace is what
        # moves; `matrix` is TASK_STREAMS, each entry one unit's declared streams.
        body = "\n".join(
            [
                "stream_case_count() { echo 1; }",
                "unit_delegation_timeout() { echo 1000; }",
                "stream_stack_wait() { echo 0; }",
                "UNIT_LOCK_ALLOWANCE_SECONDS=0; EVAL_INFLIGHT_GRACE_SECONDS=300; EVAL_PLATFORM_RUN_WAIT_SECONDS=0",
                "TASK_STREAMS=(" + " ".join(shlex.quote(entry) for entry in matrix) + ")",
                lifted("stream_note_count"),
                lifted("stream_lock_deadline"),
                f"stream_lock_deadline t {shlex.quote(audit_id)} {shlex.quote(streams)}",
            ]
        )
        result = run_bash(body)
        self.assertEqual(result.returncode, 0, result.stderr)
        return int(result.stdout.strip())

    def test_the_lock_deadline_grants_one_grace_per_note_the_holder_may_release(self):
        # A ledger case alone on its stream: one grace, as before.
        self.assertEqual(self.deadline("compliance-audit", "compliance-audit", ("compliance-audit", "")), 1300)
        # A case with no ledger: one grace per stream it declares.
        self.assertEqual(self.deadline("", "compliance-audit", ("compliance-audit",)), 1300)
        two = "compliance-audit security-patch-orchestrator"
        self.assertEqual(self.deadline("", two, (two,)), 1600)
        # A waiter on a stream a five-stream ledgerless unit also holds
        # outlasts that unit's five graces: the stream lock passes the stream
        # itself, the task lock of a ledger case its ledger id.
        five = "ai-security-audit compliance-audit fleet-consistency-drift obtainability-audit security-patch-orchestrator"
        self.assertEqual(self.deadline("compliance-audit", "compliance-audit", ("compliance-audit", five)), 2500)
        # The task lock of a case with no ledger passes an empty id and keeps
        # the single-unit figure, as stream_case_count does for it.
        self.assertEqual(self.deadline("", "compliance-audit", ("compliance-audit", five)), 1300)
        # Another stream's holders do not count, and a unit on no stream
        # keeps the single grace.
        self.assertEqual(self.deadline("compliance-audit", "compliance-audit", ("compliance-audit", "a b c")), 1300)
        self.assertEqual(self.deadline("", "", ("compliance-audit", five)), 1300)


class CallSiteTest(unittest.TestCase):
    """Where the release sits in run_one_unit, by its text."""

    def test_the_release_precedes_the_ledger_reset_inside_the_locks_before_devops_bench(self):
        # Release first: the grace may wait for a live worker's `finish`, and
        # that finish must land in the still-open ledger the reset then
        # retires. After the reset it would find no open ledger, open a fresh
        # one carrying the worker's findings, and this unit's `start` would
        # carry them into the repetition.
        unit = lifted("run_one_unit")
        stream_lock = unit.index('lock_acquire "${STATE_DIR}/lock-stream-${s}"')
        reset = unit.index('reset_audit_ledgers "${name} rep ${rep}" "${audit_id}"')
        release = unit.index('release_inflight_note "${name} rep ${rep}" "${note_stream}"')
        launch = unit.index("uv run devops-bench")
        stream_release = unit.index('release_streams "${streams}"', launch)
        self.assertLess(stream_lock, release)
        self.assertLess(release, reset)
        self.assertLess(reset, launch)
        self.assertLess(launch, stream_release)
        # The reset alone is gated on the case writing a ledger; the release
        # runs for every unit, over its ledger stream or its declared ones.
        block = re.search(r'  if \[ -n "\$\{audit_id\}" \]; then\n(.*?)\n  fi\n', unit, re.DOTALL).group(1)
        self.assertIn("reset_audit_ledgers", block)
        self.assertNotIn("release_inflight_note", block)
        self.assertIn('for note_stream in ${audit_id:-${streams}}; do', release_loop())

    def released(self, audit_id: str, streams: str) -> list[str]:
        # The loop as shipped, with the release stubbed to name its stream.
        body = "\n".join(
            [
                'release_inflight_note() { echo "RELEASE $2"; }',
                f"name=case; rep=1; audit_id={shlex.quote(audit_id)}; streams={shlex.quote(streams)}",
                release_loop(),
            ]
        )
        result = run_bash(body)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line.split(" ", 1)[1] for line in result.stdout.splitlines()]

    def test_a_unit_without_a_ledger_releases_each_declared_streams_note(self):
        # A ledger case releases its ledger stream's note, as before (#4268:
        # the reset is per stream, and that is the stream the case writes).
        self.assertEqual(self.released("compliance-audit", "compliance-audit"), ["compliance-audit"])
        # A report-store case (audit_report_stored, audit_streams:, no ledger
        # check) releases each stream it declares; before this it released
        # none, and the install's own cron run's note, left when a scope
        # patch rolled the gateway, refused every repetition inside two hours.
        self.assertEqual(self.released("", "compliance-audit"), ["compliance-audit"])
        self.assertEqual(
            self.released("", "ai-security-audit compliance-audit"),
            ["ai-security-audit", "compliance-audit"],
        )
        # A unit on no stream releases nothing.
        self.assertEqual(self.released("", ""), [])

    def test_the_release_runs_per_unit_and_nowhere_else(self):
        src = SCRIPT.read_text(encoding="utf-8")
        calls = re.findall(r"^\s*release_inflight_note .*$", src, re.MULTILINE)
        self.assertEqual(calls, ['    release_inflight_note "${name} rep ${rep}" "${note_stream}"'])
        # Defined after the ledger reset it sits beside, before the matrix;
        # its constants with the script's other readonly ones, above both.
        self.assertLess(src.index("reset_audit_ledgers() {"), src.index("release_inflight_note() {"))
        self.assertLess(src.index("release_inflight_note() {"), src.index("# 6. Task Matrix Execution Loop"))
        self.assertLess(src.index("readonly EVAL_INFLIGHT_GRACE_SECONDS="), src.index("reset_audit_ledgers() {"))


if __name__ == "__main__":
    unittest.main()
