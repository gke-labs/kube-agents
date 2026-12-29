"""The broker's log and metrics are captured on every eval run, bounded, and never fail the run.

`hack/ci-env.sh`'s `collect_credential_proxy_evidence` runs from the eval
script's EXIT trap on green and red exits alike, beside `collect_gateway_log`
and `collect_litellm_log`. The broker's admission queue is in its log and its
Prometheus listener alone: the log used to be taken by the failure dump only
and nothing in the job read the listener, so a green run kept no record of the
queue it built up. These tests run the real function, lifted from the real file
with the byte-cap helper and constants it reads, under bash with `kubectl` and
`timeout` stubs on PATH, so the bounds it applies and the exit status it leaves
behind are the ones the script has.

The log artifact is the end of the log. `keep_credential_proxy_event_lines`
keeps the lines of one broker event whole in an artifact of their own, from
the read each repetition makes as it finishes and from the trap's, so a line
written early in a long run outlives the two cuts.
"""

import fcntl
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
ENV_SCRIPT = REPO_ROOT / "hack" / "ci-env.sh"
EVAL_SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
FUNCTION = "collect_credential_proxy_evidence"
# The byte cap the function bounds the log with (hack/ci-env.sh, "Byte caps").
HELPER = "last_bytes"
LOG_ARTIFACT = "envoy-credential-proxy.log"
METRICS_ARTIFACT = "credential-proxy-metrics.prom"
DEPLOYMENT = "deployment/platform-agent-credential-proxy"
CONTAINER = "envoy-credential-proxy"
# The series the scrape exists to keep (agents/platform/scripts/credential_proxy.py).
HISTOGRAM = "kubeagents_credential_proxy_admission_wait_seconds"
BROKER = REPO_ROOT / "agents" / "platform" / "scripts" / "credential_proxy.py"
KEEP = "keep_credential_proxy_event_lines"
EVENT_LINES_ARTIFACT = "credential-proxy-event-lines.jsonl"
EVENT_FIELD = "event_type"
KEPT_EVENT = "profile_vcs_write"
# How long the lock test holds the artifact before it lets go: many times what
# a keep takes, so a keep that did not wait has finished well inside it. And a
# far backstop for the keep to finish once the lock is free.
LOCK_HELD_SECONDS = 3
BACKSTOP_SECONDS = 120

# A kubectl that answers `get` for the Deployment (or refuses it with NotFound
# when STUB_NO_DEPLOYMENT is set, or fails outright when STUB_FAIL is), answers
# `logs` with its arguments on one line, then STUB_EVENT_LINE when that is set
# (a line the broker wrote before the rest) and then STUB_LINES lines of
# STUB_LINE_BYTES each, cut to its last `--tail` lines as kubectl cuts it, and
# answers `exec` by printing its arguments and a
# metrics body, as the container's python would. STUB_FAIL_VERB fails that
# one verb alone, so the `logs` and `exec` failure paths are reached with the
# `get` probe intact.
KUBECTL_STUB = """#!/usr/bin/env bash
if [ -n "${STUB_FAIL:-}" ]; then
  echo "error: unable to reach the cluster" >&2
  exit 1
fi
for arg in "$@"; do
  if [ "$arg" = "${STUB_FAIL_VERB:-}" ]; then
    echo "error: $arg refused by the stub" >&2
    exit 1
  fi
  case "$arg" in get|logs|exec) break ;; esac
done
verb=""
for arg in "$@"; do
  case "$arg" in
    get)
      if [ -n "${STUB_NO_DEPLOYMENT:-}" ]; then
        echo "Error from server (NotFound): deployments.apps \\"platform-agent-credential-proxy\\" not found (args: $*)" >&2
        exit 1
      fi
      echo "deployment.apps/platform-agent-credential-proxy"
      exit 0
      ;;
    logs|exec) verb="$arg"; break ;;
  esac
done
if [ "$verb" = "exec" ]; then
  echo "ARGS: $*"
  echo "# HELP kubeagents_credential_proxy_admission_wait_seconds how long admission waited"
  echo "kubeagents_credential_proxy_admission_wait_seconds_count{bound=\\"slot\\"} 40"
  exit 0
fi
tail_lines=""
for arg in "$@"; do
  case "$arg" in --tail=*) tail_lines="${arg#--tail=}" ;; esac
done
{
  echo "ARGS: $*"
  [ -z "${STUB_EVENT_LINE:-}" ] || printf '%s\\n' "${STUB_EVENT_LINE}"
  line=$(head -c "${STUB_LINE_BYTES:-100}" /dev/zero | tr '\\0' 'a')
  for _ in $(seq 1 "${STUB_LINES:-3}"); do echo "$line"; done
} | /usr/bin/tail -n "${tail_lines:-+1}"
"""

# A timeout(1) that records its arguments to STUB_TIMEOUT_ARGS and then runs
# the command, or, when STUB_TIMEOUT_EXPIRES is set, exits with timeout's own
# status without running it, as the real one does after sending TERM.
TIMEOUT_STUB = """#!/usr/bin/env bash
echo "$*" >> "${STUB_TIMEOUT_ARGS}"
if [ -n "${STUB_TIMEOUT_EXPIRES:-}" ]; then
  exit 124
fi
while [ "$#" -gt 0 ]; do
  case "$1" in
    --foreground) shift ;;
    *) break ;;
  esac
done
shift  # the duration
exec "$@"
"""


def lifted() -> str:
    """The function, the byte-cap helper it bounds the log with, and the
    constants it reads, as written in ci-env.sh."""
    src = ENV_SCRIPT.read_text(encoding="utf-8")
    constants = re.findall(r"^readonly CREDENTIAL_PROXY_[A-Z_]+=.*$", src, re.MULTILINE)
    if len(constants) < 8:  # pragma: no cover - a rename should say so loudly
        raise AssertionError(f"expected the CREDENTIAL_PROXY_ constants in {ENV_SCRIPT}, found {constants}")
    functions = []
    for name in (HELPER, KEEP, FUNCTION):
        match = re.search(rf"^{name}\(\) \{{\n.*?^\}}$", src, re.DOTALL | re.MULTILINE)
        if match is None:  # pragma: no cover
            raise AssertionError(f"{name}() not found in {ENV_SCRIPT}")
        functions.append(match.group(0))
    return "\n".join([*constants, *functions])


def constant(name: str) -> int:
    src = ENV_SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^readonly {name}=(.+)$", src, re.MULTILINE)
    assert match is not None, name
    value = match.group(1).strip()
    if value.startswith("$(("):
        return int(eval(value[3:-2]))
    return int(value)


def event_line(task: str = "t_0123456789ab", event: str = KEPT_EVENT) -> str:
    """A broker line that carries an event, as JsonLineFormatter and
    _log_profile_write write the profile task's write (credential_proxy.py)."""
    record = {"verb": "proposal-create", "task": task, "jti": "c0ffee", "repository": "evals-a", "number": 7}
    message = "profile vcs write " + " ".join(f"{key}={value}" for key, value in record.items())
    payload = {"severity": "INFO", "timestamp": "2026-12-04T20:37:10.000Z", "logger": "credential-proxy", "message": message}
    return json.dumps({**payload, EVENT_FIELD: event, **record}, separators=(",", ":"))


def run_collect(
    *then: str, before: tuple[str, ...] = (), reads: dict[str, str] | None = None, **stub_env: str
) -> tuple[subprocess.CompletedProcess, pathlib.Path]:
    """Run each line of `before`, the lifted function once, then each line of
    `then`, in the same bash. `reads` are files written first, under ${READS}:
    what a read of the broker's log earlier in the run returned."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="proxyev-"))
    reads_dir = tmp / "reads"
    reads_dir.mkdir()
    for name, text in (reads or {}).items():
        (reads_dir / name).write_text(text, encoding="utf-8")
    stubs = tmp / "bin"
    stubs.mkdir()
    kubectl = stubs / "kubectl"
    kubectl.write_text(KUBECTL_STUB, encoding="utf-8")
    kubectl.chmod(kubectl.stat().st_mode | stat.S_IXUSR)
    timeout_stub = stubs / "timeout"
    timeout_stub.write_text(TIMEOUT_STUB, encoding="utf-8")
    timeout_stub.chmod(timeout_stub.stat().st_mode | stat.S_IXUSR)
    tail = stubs / "tail"
    tail.write_text(
        '#!/usr/bin/env bash\nif [ "${1:-}" = "-c" ] && [ "$#" -eq 2 ]; then /usr/bin/tail "$@"; printf "uutils-pipe-overrun"; exit 0; fi\nexec /usr/bin/tail "$@"\n',
        encoding="utf-8",
    )
    tail.chmod(tail.stat().st_mode | stat.S_IXUSR)
    artifacts = tmp / "artifacts"
    script = "\n".join(
        [
            "set -euo pipefail",
            lifted(),
            *before,
            f"{FUNCTION}",
            'echo "STATUS AFTER: $?"',
            *then,
        ]
    )
    env = dict(
        os.environ,
        PATH=f"{stubs}:{os.environ['PATH']}",
        ARTIFACTS=str(artifacts),
        READS=str(reads_dir),
        TARGET_NAMESPACE="test-ns",
        STUB_TIMEOUT_ARGS=str(tmp / "timeout-args"),
        **stub_env,
    )
    if "AGENT_CLUSTER_CONTEXT" not in stub_env:
        # A pin in the caller's environment would leak into every case.
        env.pop("AGENT_CLUSTER_CONTEXT", None)
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False, env=env)
    return proc, artifacts


class CredentialProxyEvidenceTest(unittest.TestCase):
    def test_the_log_is_written_from_the_bounded_tail_of_the_broker_container(self):
        proc, artifacts = run_collect(STUB_LINES="3")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first = (artifacts / LOG_ARTIFACT).read_text(encoding="utf-8").splitlines()[0]
        self.assertIn(f"logs {DEPLOYMENT} -c {CONTAINER} -n test-ns", first)
        self.assertIn(f"--tail={constant('CREDENTIAL_PROXY_LOG_TAIL_LINES')}", first)

    def test_the_metrics_are_scraped_inside_the_broker_container_by_its_own_python(self):
        """The listener binds the container's port, so the scrape runs where
        the port is, and reads the port from the env the operator sets rather
        than from a copy here."""
        proc, artifacts = run_collect()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = (artifacts / METRICS_ARTIFACT).read_text(encoding="utf-8")
        # The stub echoes its arguments first; the scrape program is one of
        # them and spans lines, so the echo is read as a whole.
        args, _, scraped = body.partition(HISTOGRAM)
        self.assertTrue(args.startswith(f"ARGS: exec {DEPLOYMENT} -c {CONTAINER} -n test-ns"), args)
        self.assertIn("-- python3 -c", args)
        self.assertIn("CREDENTIAL_PROXY_METRICS_PORT", args)
        self.assertIn("/metrics", args)
        self.assertIn("_count", scraped)

    def test_the_byte_cap_holds_whatever_the_lines_carry(self):
        cap = constant("CREDENTIAL_PROXY_LOG_MAX_BYTES")
        proc, artifacts = run_collect(STUB_LINES="200", STUB_LINE_BYTES=str(cap // 100))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((artifacts / LOG_ARTIFACT).stat().st_size, cap)

    def test_a_missing_deployment_is_a_note_not_a_failure(self):
        proc, artifacts = run_collect(STUB_NO_DEPLOYMENT="1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS AFTER: 0", proc.stdout)
        note = (artifacts / LOG_ARTIFACT).read_text(encoding="utf-8")
        self.assertIn("note: no credential-proxy evidence for this run", note)
        self.assertIn("NotFound", note)
        self.assertFalse((artifacts / METRICS_ARTIFACT).exists(), "no Deployment, no scrape")

    def test_a_kubectl_that_fails_leaves_the_status_alone(self):
        """The trap reads `$?` for the dumper after this runs, and a cluster
        that cannot be reached must cost the run its evidence and nothing else."""
        proc, artifacts = run_collect(STUB_FAIL="1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS AFTER: 0", proc.stdout)
        self.assertTrue((artifacts / LOG_ARTIFACT).is_file())

    def test_a_failed_log_read_or_scrape_leaves_the_status_alone_and_the_other_artifact_intact(self):
        """Each of the three commands fails on its own `|| true`: a refused
        `logs` still scrapes, and a refused `exec` keeps the log and writes
        the refusal into the metrics file with a note."""
        proc, artifacts = run_collect(STUB_FAIL_VERB="logs")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS AFTER: 0", proc.stdout)
        self.assertIn(HISTOGRAM, (artifacts / METRICS_ARTIFACT).read_text(encoding="utf-8"))
        proc, artifacts = run_collect(STUB_FAIL_VERB="exec", STUB_LINES="3")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS AFTER: 0", proc.stdout)
        self.assertEqual(len((artifacts / LOG_ARTIFACT).read_text(encoding="utf-8").splitlines()), 4)
        metrics = (artifacts / METRICS_ARTIFACT).read_text(encoding="utf-8")
        self.assertIn("exec refused by the stub", metrics)
        self.assertIn("note: the metrics scrape exited 1", metrics)

    def test_the_scrape_runs_under_the_timeout_bound(self):
        """kubectl's --request-timeout does not bound an exec upgrade, so
        the bound is timeout(1)'s, with the value the constant declares."""
        proc, artifacts = run_collect()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recorded = (artifacts.parent / "timeout-args").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(recorded), 1, recorded)
        self.assertTrue(recorded[0].startswith(f"--foreground {constant('CREDENTIAL_PROXY_SCRAPE_BOUND_SECONDS')} kubectl exec {DEPLOYMENT}"), recorded[0])

    def test_a_scrape_the_bound_stopped_writes_a_note_naming_the_bound(self):
        """timeout prints nothing when it stops a command and kubectl writes
        nothing on TERM, so without the note the artifact would be an empty
        file indistinguishable from an empty body."""
        proc, artifacts = run_collect(STUB_TIMEOUT_EXPIRES="1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS AFTER: 0", proc.stdout)
        metrics = (artifacts / METRICS_ARTIFACT).read_text(encoding="utf-8")
        self.assertIn(f"timed out after {constant('CREDENTIAL_PROXY_SCRAPE_BOUND_SECONDS')}s", metrics)
        self.assertNotIn(HISTOGRAM, metrics)

    def test_the_reads_are_pinned_to_the_agent_cluster_when_the_pin_is_known(self):
        proc, artifacts = run_collect(AGENT_CLUSTER_CONTEXT="gke_proj_region_host")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for artifact in (LOG_ARTIFACT, METRICS_ARTIFACT):
            first = (artifacts / artifact).read_text(encoding="utf-8").splitlines()[0]
            self.assertTrue(first.startswith("ARGS: --context gke_proj_region_host "), first)
        proc, artifacts = run_collect(AGENT_CLUSTER_CONTEXT="")
        first = (artifacts / LOG_ARTIFACT).read_text(encoding="utf-8").splitlines()[0]
        self.assertNotIn("--context", first)

    def test_a_second_call_in_the_same_process_keeps_the_first_capture(self):
        """ci-eval-pr.sh takes the evidence once; a later call in the same
        process must not overwrite the eval's capture with a replacement pod's."""
        proc, artifacts = run_collect(f"STUB_LINES=7 {FUNCTION}", 'echo "SECOND STATUS: $?"', STUB_LINES="3")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SECOND STATUS: 0", proc.stdout)
        self.assertEqual(len((artifacts / LOG_ARTIFACT).read_text(encoding="utf-8").splitlines()), 4)

    def test_the_eval_trap_and_the_failure_dumper_both_call_it(self):
        env_src = ENV_SCRIPT.read_text(encoding="utf-8")
        eval_src = EVAL_SCRIPT.read_text(encoding="utf-8")
        dumper = re.search(r"^dump_prow_artifacts_on_failure\(\) \{\n.*?^\}$", env_src, re.DOTALL | re.MULTILINE)
        trap = re.search(r"^profile_and_dump_on_exit\(\) \{\n.*?^\}$", eval_src, re.DOTALL | re.MULTILINE)
        self.assertIsNotNone(dumper)
        self.assertIsNotNone(trap)
        self.assertIn(f"    {FUNCTION}\n", dumper.group(0))
        self.assertIn(f"  {FUNCTION}\n", trap.group(0))
        # The dumper's own tail of the same file is gone: it would overwrite
        # the every-run capture with a later pod's on a red run.
        self.assertNotIn(f"> \"${{artifact_dir}}/{LOG_ARTIFACT}\"", dumper.group(0))


class CredentialProxyEventLinesTest(unittest.TestCase):
    """The lines of the kept event that a read of the log still held."""

    # What a repetition's read returned while the event was still in the log.
    EARLY = event_line("t_early_case")
    REP_READ = {"rep": "listening\n" + EARLY + "\n"}
    KEEP_REP_READ = (f'{KEEP} "${{READS}}/rep"',)

    def kept(self, artifacts: pathlib.Path) -> list[str]:
        return (artifacts / EVENT_LINES_ARTIFACT).read_text(encoding="utf-8").splitlines()

    def test_an_early_event_line_outlives_the_line_tail(self):
        """More lines after the event than kubectl's tail keeps: the log
        artifact no longer has the line, and the event artifact does."""
        lines = constant("CREDENTIAL_PROXY_LOG_TAIL_LINES") + 1
        proc, artifacts = run_collect(
            before=self.KEEP_REP_READ, reads=self.REP_READ, STUB_EVENT_LINE=self.EARLY, STUB_LINES=str(lines), STUB_LINE_BYTES="10"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log = (artifacts / LOG_ARTIFACT).read_text(encoding="utf-8")
        self.assertEqual(len(log.splitlines()), lines - 1)
        self.assertNotIn(KEPT_EVENT, log)
        self.assertEqual(self.kept(artifacts), [self.EARLY])

    def test_an_early_event_line_outlives_the_byte_cap(self):
        """Fewer lines than the tail keeps, and more bytes after the event
        than the cap: the same."""
        cap = constant("CREDENTIAL_PROXY_LOG_MAX_BYTES")
        proc, artifacts = run_collect(
            before=self.KEEP_REP_READ, reads=self.REP_READ, STUB_EVENT_LINE=self.EARLY, STUB_LINES="200", STUB_LINE_BYTES=str(cap // 100)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((artifacts / LOG_ARTIFACT).stat().st_size, cap)
        self.assertNotIn(KEPT_EVENT, (artifacts / LOG_ARTIFACT).read_text(encoding="utf-8"))
        self.assertEqual(self.kept(artifacts), [self.EARLY])

    def test_the_trap_read_adds_the_event_lines_its_tail_still_holds(self):
        """A write after the last repetition's read is in no earlier read; the
        trap's tail has it."""
        late = event_line("t_late_case")
        proc, artifacts = run_collect(before=self.KEEP_REP_READ, reads=self.REP_READ, STUB_EVENT_LINE=late)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.kept(artifacts), [self.EARLY, late])
        self.assertIn(late, (artifacts / LOG_ARTIFACT).read_text(encoding="utf-8"))

    def test_a_line_more_than_one_read_saw_is_kept_once(self):
        proc, artifacts = run_collect(before=self.KEEP_REP_READ * 2, reads=self.REP_READ, STUB_EVENT_LINE=self.EARLY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.kept(artifacts), [self.EARLY])
        self.assertEqual(proc.stdout.count("credential-proxy event lines: added=1 left_out_of_this_read=0"), 1, proc.stdout)

    def test_a_keep_waits_for_the_lock_on_the_artifact(self):
        """The read and the append are one step under a lock on the artifact:
        while another holder has it, a keep adds nothing, and it adds its line
        once the holder lets go."""
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="proxyev-lock-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        artifacts = tmp / "artifacts"
        artifacts.mkdir()
        read = tmp / "rep"
        read.write_text(self.EARLY + "\n", encoding="utf-8")
        artifact = artifacts / EVENT_LINES_ARTIFACT
        script = "\n".join(["set -euo pipefail", lifted(), f'{KEEP} "{read}"'])
        with open(artifact, "a+", encoding="utf-8") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            keep = subprocess.Popen(["bash", "-c", script], env=dict(os.environ, ARTIFACTS=str(artifacts)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                with self.assertRaises(subprocess.TimeoutExpired, msg="the keep finished while another holder had the lock"):
                    keep.wait(timeout=LOCK_HELD_SECONDS)
                self.assertEqual(artifact.read_text(encoding="utf-8"), "")
                fcntl.flock(holder, fcntl.LOCK_UN)
                out, err = keep.communicate(timeout=BACKSTOP_SECONDS)
            finally:
                if keep.poll() is None:
                    keep.kill()
                    keep.communicate()
        self.assertEqual(keep.returncode, 0, err)
        self.assertIn("added=1", out)
        self.assertEqual(self.kept(artifacts), [self.EARLY])

    def test_a_cut_last_line_of_the_artifact_is_closed_before_the_next_line(self):
        """A writer that stopped mid-line leaves no line end; the next line
        must not be joined to the fragment."""
        cut = self.EARLY[:30]
        leave_cut = (f'mkdir -p "${{ARTIFACTS}}"', f"printf '%s' '{cut}' > \"${{ARTIFACTS}}/{EVENT_LINES_ARTIFACT}\"")
        proc, artifacts = run_collect(before=(*leave_cut, *self.KEEP_REP_READ), reads=self.REP_READ)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.kept(artifacts), [cut, self.EARLY])

    def test_reads_that_overlap_at_the_same_time_lose_no_line_and_repeat_none(self):
        """Units run in parallel against one broker, so two reads can hold the
        same lines and reach the artifact together."""
        every = [event_line(f"t_case_{number:03d}") for number in range(300)]
        reads = {f"read{start}": "".join(line + "\n" for line in every[start : start + 200]) for start in (0, 50, 100)}
        before = tuple(f'{KEEP} "${{READS}}/read{start}" &' for start in (0, 50, 100) for _ in range(4)) + ("wait",)
        proc, artifacts = run_collect(before=before, reads=reads)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kept = self.kept(artifacts)
        self.assertEqual(len(kept), len(set(kept)))
        self.assertEqual(sorted(kept), sorted(every))

    def test_only_whole_lines_of_the_kept_event_are_kept(self):
        """Another event, the event's name in another line's text, a value
        that is not an object, and a line a read cut in two are all left out."""
        whole = event_line("t_whole")
        other = [
            event_line("t_other_event", event="tool_execution"),
            json.dumps({"severity": "INFO", "message": f"saw {KEPT_EVENT} in a caller's text"}),
            json.dumps([KEPT_EVENT]),
            json.dumps({EVENT_FIELD: [KEPT_EVENT]}),
            f"not json {KEPT_EVENT}",
            whole[: len(whole) // 2],
        ]
        proc, artifacts = run_collect(before=(f'{KEEP} "${{READS}}/mixed"',), reads={"mixed": "\n".join([*other, whole]) + "\n"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.kept(artifacts), [whole])

    def test_a_run_without_the_event_keeps_no_event_artifact(self):
        proc, artifacts = run_collect(before=(f'{KEEP} "${{READS}}/quiet"', f'{KEEP} "${{READS}}/missing"'), reads={"quiet": "listening\n"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((artifacts / EVENT_LINES_ARTIFACT).exists())
        self.assertNotIn("credential-proxy event lines", proc.stdout)

    def test_the_artifact_stops_at_its_cap_and_says_what_it_left_out(self):
        cap = constant("CREDENTIAL_PROXY_EVENT_LINES_MAX")
        every = [event_line(f"t_case_{number:05d}") for number in range(cap + 3)]
        reads = {"first": "".join(line + "\n" for line in every[:-1]), "second": every[-1] + "\n"}
        proc, artifacts = run_collect(before=(f'{KEEP} "${{READS}}/first"', f'{KEEP} "${{READS}}/second"'), reads=reads)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.kept(artifacts), every[:cap])
        self.assertIn(f"credential-proxy event lines: added={cap} left_out_of_this_read=2", proc.stdout)
        self.assertIn("credential-proxy event lines: added=0 left_out_of_this_read=1", proc.stdout)

    def test_a_keep_that_fails_leaves_the_status_alone_and_the_log_intact(self):
        """The artifact's name taken by a directory: the keep says so on
        stderr and the trap goes on to the log and the scrape."""
        block = f'mkdir -p "${{ARTIFACTS}}/{EVENT_LINES_ARTIFACT}"'
        proc, artifacts = run_collect(before=(block, f'{KEEP} "${{READS}}/rep"', 'echo "STATUS OF THE KEEP: $?"'), reads=self.REP_READ, STUB_EVENT_LINE=self.EARLY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STATUS OF THE KEEP: 0", proc.stdout)
        self.assertIn("STATUS AFTER: 0", proc.stdout)
        self.assertIn("note: no credential-proxy event lines kept from this read", proc.stderr)
        self.assertIn(self.EARLY, (artifacts / LOG_ARTIFACT).read_text(encoding="utf-8"))
        self.assertIn(HISTOGRAM, (artifacts / METRICS_ARTIFACT).read_text(encoding="utf-8"))

    def test_the_event_and_its_field_are_the_ones_the_broker_writes(self):
        """ci-env.sh holds a copy of two names of credential_proxy.py; a
        rename there must fail here, not empty the artifact."""
        env_src = ENV_SCRIPT.read_text(encoding="utf-8")
        broker_src = BROKER.read_text(encoding="utf-8")
        for shell_name, broker_name, value in (
            ("CREDENTIAL_PROXY_EVENT_FIELD", "PROFILE_WRITE_EVENT_FIELD", EVENT_FIELD),
            ("CREDENTIAL_PROXY_KEPT_EVENT", "PROFILE_VCS_WRITE_EVENT", KEPT_EVENT),
        ):
            with self.subTest(name=shell_name):
                self.assertIn(f'\nreadonly {shell_name}="{value}"\n', env_src)
                self.assertIn(f'\n{broker_name} = "{value}"\n', broker_src)
        self.assertIn(f'\nreadonly CREDENTIAL_PROXY_EVENT_LINES_ARTIFACT="{EVENT_LINES_ARTIFACT}"\n', env_src)

    def test_the_repetition_read_and_the_trap_read_both_feed_it(self):
        env_src = ENV_SCRIPT.read_text(encoding="utf-8")
        for name, call in (("extract_rep_forge_rate_limits", f'{KEEP} "${{logs}}"'), (FUNCTION, f'{KEEP} "${{log}}"')):
            with self.subTest(function=name):
                body = re.search(rf"^{name}\(\) \{{\n.*?^\}}$", env_src, re.DOTALL | re.MULTILINE)
                self.assertIsNotNone(body)
                self.assertIn(call, body.group(0))


if __name__ == "__main__":
    unittest.main()
