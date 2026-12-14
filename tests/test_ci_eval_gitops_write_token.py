"""Tests for the GitOps write token hack/ci-eval-pr.sh gives a writing stack.

A stack that declares the marker `variable "bench_gitops_write_token_file"`
plants a file in the leased GitOps repository at apply and removes it at
destroy. run_one_unit mints it the ledger App's token, narrowed to that one
repository and to contents, pull requests and issues write, writes it to a
0600 file, exports the file's name as TF_VAR_bench_gitops_write_token_file,
renews it while devops-bench runs, and removes it after. Only such a unit
also gets TF_VAR_gitops_repo and the TF_VAR_kcc_* inputs; no other stack
sees a new TF_VAR_. These run the real functions with the mint stubbed.
"""

import json
import pathlib
import re
import subprocess
import tempfile
import textwrap
import time
import unittest

from tests.testing.common import (
    RENEWAL_AFTER_STALL_SECONDS,
    RENEWAL_NAP_SETTLE_SECONDS,
    RENEWAL_NAP_STOP_BOUND_SECONDS,
    RENEWAL_NAP_TICK_SECONDS,
    RENEWAL_WRITE_STALL_SECONDS,
    STALLED_RENEWAL_WRITE,
    find_renewal_trap_offenders,
    get_isolated_test_env,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_EVAL_PR = _REPO_ROOT / "hack" / "ci-eval-pr.sh"
_REPO = "gke-agentic/kube-agents-evals-2-infra"


def _extract(pattern, what):
    text = _CI_EVAL_PR.read_text(encoding="utf-8")
    match = re.search(pattern, text, re.S | re.M)
    assert match, f"could not find {what} in hack/ci-eval-pr.sh"
    return match.group(0)


def _function(name):
    return _extract(rf"^{name}\(\) \{{.*?^\}}", name)


def _constant(name):
    return _extract(rf"^{name}=[^\n]*$", name)


class _Harness(unittest.TestCase):
    """The extracted functions, with the mint stubbed."""

    maxDiff = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.key = self.tmp / "ledger.pem"
        self.key.write_text("not a real key -- the mint itself is stubbed\n")

    def _run(self, body, **env):
        script = "\n".join(
            [
                "set -euo pipefail",
                _constant("LEDGER_MINT_RETRYABLE"),
                _constant("LEDGER_RESET_MINT_ATTEMPTS"),
                _constant("LEDGER_RESET_MINT_RETRY_DELAY"),
                _constant("AGENT_PULLS_RESET_PERMISSIONS"),
                _constant("BENCH_GITOPS_WRITE_VARIABLE"),
                _constant("BENCH_GITOPS_WRITE_MARKER_RE"),
                _constant("KCC_FLEET_SLOT"),
                _constant("KCC_EVAL_CONTEXT_ACCOUNT"),
                _function("fleet_context_value"),
                _function("export_writing_stack_inputs"),
                _function("unset_writing_stack_inputs"),
                _function("task_stack"),
                _function("ledger_reset_token"),
                _function("forge_write_token"),
                _constant("PROJECT_REPO_WRITE_VARIABLE"),
                _constant("PROJECT_REPO_WRITE_MARKER_RE"),
                _constant("PROJECT_REPO_WRITE_PERMISSIONS"),
                _function("stack_writes_gitops"),
                _function("stack_writes_project_repo"),
                _function("write_token_renewer"),
                _function("start_gitops_write_token"),
                _function("stop_gitops_write_token"),
                _function("start_project_write_token"),
                _function("stop_project_write_token"),
                # Seconds rather than forty minutes, so the renewal is observable.
                "LEDGER_TOKEN_RENEW_SECONDS=1",
                "LEDGER_TOKEN_RENEW_TICK_SECONDS=1",
                "LEDGER_TOKEN_RENEW_RETRY_SECONDS=1",
                "sleep() { command sleep 0.2; }",
                # Records each body it is asked for; answers by MINT, and
                # numbers the tokens so a renewal shows as a new one.
                'echo 0 > "${COUNT_FILE}"',
                "_ledger_token_mint() {",
                '  printf "%s\\n" "${LEDGER_MINT_BODY}" >> "${BODY_FILE}"',
                '  local n=$(( $(cat "${COUNT_FILE}") + 1 ))',
                '  echo "${n}" > "${COUNT_FILE}"',
                '  case "${MINT:-ok}" in',
                '    ok) echo "tok-write-${n} 2026-11-03T18:00:00Z" ;;',
                '    transient) echo "GitHub answered HTTP 500 minting" >&2; return "${LEDGER_MINT_RETRYABLE}" ;;',
                '    *) echo "GitHub answered HTTP 422 minting" >&2; return 1 ;;',
                "  esac",
                "}",
                textwrap.dedent(body),
            ]
        )
        overrides = {
            "EVAL_LEDGER_APP_KEY_FILE": str(self.key),
            "EVAL_LEDGER_APP_ID": "4739812",
            "EVAL_LEDGER_REPO": _REPO,
            "PROJECT_ID": "kube-agents-evals-2",
            "BENCH_DIR": str(self.tmp),
            "TOKEN_FILE": str(self.tmp / "unit.gitops-token"),
            "COUNT_FILE": str(self.tmp / "mint-count"),
            "BODY_FILE": str(self.tmp / "mint-bodies"),
        }
        overrides.update(env)
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            env=get_isolated_test_env(overrides=overrides),
        )

    def _bodies(self):
        path = self.tmp / "mint-bodies"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []



class GitopsWriteTokenTest(_Harness):
    def test_the_token_is_narrowed_written_exported_renewed_and_removed(self):
        proc = self._run(
            """\
            rc=0
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "EXPORTED=${TF_VAR_bench_gitops_write_token_file}"
            echo "AT_LAUNCH=$(cat "${TOKEN_FILE}")"
            echo "MODE=$(stat -c %a "${TOKEN_FILE}" 2>/dev/null || stat -f %Lp "${TOKEN_FILE}")"
            # One read per poll, reported as read: the renewer keeps renewing on
            # the harness's short interval, so a second read could see a later token.
            renewed=""
            for _ in $(seq 1 50); do renewed="$(cat "${TOKEN_FILE}")"; [ "${renewed}" != "tok-write-1" ] && break; command sleep 0.2; done
            echo "RENEWED=${renewed}"
            renewer="${GITOPS_WRITE_TOKEN_RENEWER}"
            stop_gitops_write_token "${TOKEN_FILE}"
            kill -0 "${renewer}" 2>/dev/null && echo "RENEWER=alive" || echo "RENEWER=gone"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
            echo "UNSET=${TF_VAR_bench_gitops_write_token_file:-}"
            """
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        out = proc.stdout
        self.assertIn("RC=0", out)
        self.assertIn(f"EXPORTED={self.tmp / 'unit.gitops-token'}", out)
        self.assertIn("AT_LAUNCH=tok-write-1", out)
        self.assertIn("MODE=600", out)
        # A renewal happened, whatever count the renewer reached before the read.
        self.assertRegex(out, r"RENEWED=tok-write-([2-9]|[1-9][0-9]+)\n")
        self.assertIn("RENEWER=gone", out)
        self.assertIn("FILE=removed", out)
        self.assertIn("UNSET=\n", out + "\n")
        self.assertNotIn("tok-write", proc.stderr, "the token is never printed")
        self.assertNotIn("tok-write-1", out.split("AT_LAUNCH=")[0], "the token is never printed")
        body = self._bodies()[0]
        self.assertEqual(body["repositories"], ["kube-agents-evals-2-infra"])
        self.assertEqual(body["permissions"], {"pull_requests": "write", "contents": "write", "issues": "write"})

    def test_a_stop_during_a_nap_returns_at_once_and_leaves_no_nap(self):
        # With the real sleep and a long tick: a stop that waited the nap out,
        # or a nap left running with the run's output open, takes the tick.
        began = time.monotonic()
        proc = self._run(
            """\
            unset -f sleep
            LEDGER_TOKEN_RENEW_TICK_SECONDS="${NAP_TICK_SECONDS}"
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" >/dev/null
            sleep "${NAP_SETTLE_SECONDS}"
            stop_gitops_write_token "${TOKEN_FILE}"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
            """,
            NAP_TICK_SECONDS=str(RENEWAL_NAP_TICK_SECONDS),
            NAP_SETTLE_SECONDS=str(RENEWAL_NAP_SETTLE_SECONDS),
        )
        elapsed = time.monotonic() - began
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("FILE=removed", proc.stdout)
        self.assertLess(elapsed, RENEWAL_NAP_STOP_BOUND_SECONDS)

    def test_a_stop_during_a_renewal_write_leaves_no_token_behind(self):
        # The stop used to kill the renewer outright: its write went on without
        # it and left a live token in the .next file after the stop's rm.
        proc = self._run(
            STALLED_RENEWAL_WRITE
            + textwrap.dedent(
                """\
                start_gitops_write_token "case rep 1" "${TOKEN_FILE}" >/dev/null
                : > "${STALL}"
                for _ in $(seq 1 50); do [ -e "${STALLED}" ] && break; command sleep 0.2; done
                [ -e "${STALLED}" ] && echo "WRITE=stalled" || echo "WRITE=never"
                stop_gitops_write_token "${TOKEN_FILE}"
                command sleep "${AFTER_STALL_SECONDS}"
                [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
                [ -e "${TOKEN_FILE}.next" ] && echo "NEXT=left" || echo "NEXT=removed"
                """
            ),
            STALL=str(self.tmp / "stall"),
            STALLED=str(self.tmp / "stalled"),
            WRITE_STALL_SECONDS=str(RENEWAL_WRITE_STALL_SECONDS),
            AFTER_STALL_SECONDS=str(RENEWAL_AFTER_STALL_SECONDS),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("WRITE=stalled", proc.stdout)
        self.assertIn("FILE=removed", proc.stdout)
        self.assertIn("NEXT=removed", proc.stdout)

    def test_a_stop_during_a_renewal_mint_leaves_no_scratch_token_behind(self):
        # A SIGTERM that arrives while _ledger_token_mint is running triggers the
        # renewer's TERM trap as soon as _ledger_token_mint returns, before
        # ledger_reset_token reaches its own rm -rf "${scratch}".
        proc = self._run(
            """\
            _ledger_token_mint() {
              local n=$(( $(cat "${COUNT_FILE}") + 1 ))
              echo "${n}" > "${COUNT_FILE}"
              if [ -e "${STALL}" ]; then
                : > "${STALLED}"
                command sleep "${WRITE_STALL_SECONDS}"
              fi
              echo "tok-write-${n} 2026-11-03T18:00:00Z"
            }
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" >/dev/null
            : > "${STALL}"
            for _ in $(seq 1 50); do [ -e "${STALLED}" ] && break; command sleep 0.2; done
            [ -e "${STALLED}" ] && echo "MINT=stalled" || echo "MINT=never"
            stop_gitops_write_token "${TOKEN_FILE}"
            command sleep "${AFTER_STALL_SECONDS}"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
            [ -e "${TOKEN_FILE}.next" ] && echo "NEXT=left" || echo "NEXT=removed"
            [ -e "${TOKEN_FILE}.mint" ] && echo "SCRATCH=left" || echo "SCRATCH=removed"
            """,
            STALL=str(self.tmp / "stall"),
            STALLED=str(self.tmp / "stalled"),
            WRITE_STALL_SECONDS=str(RENEWAL_WRITE_STALL_SECONDS),
            AFTER_STALL_SECONDS=str(RENEWAL_AFTER_STALL_SECONDS),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("MINT=stalled", proc.stdout)
        self.assertIn("FILE=removed", proc.stdout)
        self.assertIn("NEXT=removed", proc.stdout)
        self.assertIn("SCRATCH=removed", proc.stdout)

    def test_a_refused_mint_writes_nothing_and_says_so(self):
        proc = self._run(
            """\
            rc=0
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "EXPORTED=${TF_VAR_bench_gitops_write_token_file:-}"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=written" || echo "FILE=none"
            """,
            MINT="refused",
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("EXPORTED=\n", proc.stdout)
        self.assertIn("FILE=none", proc.stdout)
        self.assertIn("A 422 above means", proc.stderr)

    def test_a_transient_mint_returns_the_retryable_code_and_its_last_line(self):
        proc = self._run(
            """\
            rc=0
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "LAST=${GITOPS_WRITE_TOKEN_LAST_FAILURE}"
            """,
            MINT="transient",
        )
        retryable = _constant("LEDGER_MINT_RETRYABLE").split("=", 1)[1]
        self.assertIn(f"RC={retryable}", proc.stdout)
        self.assertIn("LAST=GitHub answered HTTP 500 minting", proc.stdout)

    def test_without_the_app_key_a_token_file_the_environment_names_is_kept(self):
        own = self.tmp / "mine"
        own.write_text("a developer's token\n")
        proc = self._run(
            """\
            rc=0
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            stop_gitops_write_token "${TOKEN_FILE}"
            echo "STILL=${TF_VAR_bench_gitops_write_token_file}"
            [ -e "${TF_VAR_bench_gitops_write_token_file}" ] && echo "OWN=kept" || echo "OWN=removed"
            """,
            EVAL_LEDGER_APP_KEY_FILE="",
            TF_VAR_bench_gitops_write_token_file=str(own),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn(f"STILL={own}", proc.stdout)
        self.assertIn("OWN=kept", proc.stdout)
        self.assertEqual(self._bodies(), [])

    def test_without_the_app_key_or_a_file_the_unit_does_not_run(self):
        proc = self._run(
            """\
            rc=0
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            """,
            EVAL_LEDGER_APP_KEY_FILE="",
        )
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("has no token to write", proc.stderr)

    def test_a_gitlab_run_does_not_mint_for_a_github_stack(self):
        proc = self._run(
            """\
            rc=0
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            """,
            EVAL_FORGE_KIND="gitlab",
        )
        self.assertIn("RC=1", proc.stdout)
        self.assertEqual(self._bodies(), [])

    def _task(self, name, stack, variables):
        task = self.tmp / "tasks" / name / "task.yaml"
        task.parent.mkdir(parents=True)
        task.write_text(f'infrastructure:\n  deployer: "tofu"\n  stack: "{stack}"\n' if stack else "infrastructure:\n  deployer: noop\n")
        if stack:
            (self.tmp / "tf" / stack).mkdir(parents=True, exist_ok=True)
            (self.tmp / "tf" / stack / "variables.tf").write_text(variables)
        return f"./tasks/{name}/task.yaml"

    def test_only_a_stack_that_declares_the_variable_writes(self):
        writer = self._task("writer", "prebuilt/writer", 'variable "bench_gitops_write_token_file" {\n  type = string\n}\n')
        reader = self._task("reader", "prebuilt/reader", 'variable "gitops_repo" {\n  type = string\n}\n')
        # gitops-fix-cycle's own variable, with another contract: not the marker.
        other = self._task("other", "prebuilt/other", 'variable "gitops_token_file" {\n  type = string\n}\n')
        # A comment that quotes the marker declares nothing.
        quoted = self._task("quoted", "prebuilt/quoted", '# Unlike a writing stack, this one has no\n# variable "bench_gitops_write_token_file" {}\nvariable "gitops_repo" {\n  type = string\n}\n')
        # An indented declaration still counts.
        indented = self._task("indented", "prebuilt/indented", '  variable  "bench_gitops_write_token_file"{\n  type = string\n}\n')
        noop = self._task("noop", "", "")
        proc = self._run(
            f"""\
            stack_writes_gitops "{writer}" && echo "WRITER=yes" || echo "WRITER=no"
            stack_writes_gitops "{reader}" && echo "READER=yes" || echo "READER=no"
            stack_writes_gitops "{noop}" && echo "NOOP=yes" || echo "NOOP=no"
            stack_writes_gitops "{other}" && echo "OTHER=yes" || echo "OTHER=no"
            stack_writes_gitops "{quoted}" && echo "QUOTED=yes" || echo "QUOTED=no"
            stack_writes_gitops "{indented}" && echo "INDENTED=yes" || echo "INDENTED=no"
            """
        )
        self.assertIn("OTHER=no", proc.stdout)
        self.assertIn("QUOTED=no", proc.stdout)
        self.assertIn("INDENTED=yes", proc.stdout)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("WRITER=yes", proc.stdout)
        self.assertIn("READER=no", proc.stdout)
        self.assertIn("NOOP=no", proc.stdout)

    def test_no_command_substitution_or_loop_jump_while_the_trap_is_armed(self):
        # bash 5.2 can drop a trapped signal during a loop jump (`continue` /
        # `break`) or re-enter the parser when a signal lands inside `$(...)`,
        # leaving `stop_gitops_write_token`'s `wait` blocked forever.
        # Both write tokens' renewers are this one function, started with `&`.
        for start in ("start_gitops_write_token", "start_project_write_token"):
            with self.subTest(start=start):
                self.assertRegex(_function(start), r"\n  write_token_renewer [^\n]* &\n")
                self.assertNotRegex(_function(start), r"\n  \(\n", "a renewer subshell of its own")
        offenders = find_renewal_trap_offenders(
            (
                ("write_token_renewer", _function("write_token_renewer")),
                ("forge_write_token", _function("forge_write_token")),
                ("ledger_reset_token", _function("ledger_reset_token")),
                ("_ledger_token_mint", _function("_ledger_token_mint")),
            )
        )
        self.assertEqual(offenders, [], "unsafe construct under an armed trap:\n" + "\n".join(offenders))

    def test_stop_returns_promptly_when_sleep_is_a_noop(self):
        proc = self._run(
            """\
            [ -n "${BASHPID:-}" ] || { echo "SKIP=no BASHPID"; exit 0; }
            sleep() { :; }
            for _ in $(seq 1 20); do
              start_gitops_write_token "case rep 1" "${TOKEN_FILE}" >/dev/null
              stop_gitops_write_token "${TOKEN_FILE}"
            done
            echo "STOPPED=ok"
            """
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        if "SKIP=" in proc.stdout:
            self.skipTest("this bash has no BASHPID; the Prow image's does")
        self.assertIn("STOPPED=ok", proc.stdout)


_PROJECT_REPO = "gke-agentic/kube-agents-evals-2-project"


class ProjectWriteTokenTest(_Harness):
    """The project repository's token: its own repository by name, contents: write only."""

    _task = GitopsWriteTokenTest._task

    def test_the_token_is_narrowed_to_the_project_repository_and_contents_write(self):
        proc = self._run(
            """\
            rc=0
            start_project_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "EXPORTED=${TF_VAR_project_repo_write_token_file}"
            echo "REPO=${TF_VAR_project_repo}"
            echo "AT_LAUNCH=$(cat "${TOKEN_FILE}")"
            echo "MODE=$(stat -c %a "${TOKEN_FILE}" 2>/dev/null || stat -f %Lp "${TOKEN_FILE}")"
            renewed=""
            for _ in $(seq 1 50); do renewed="$(cat "${TOKEN_FILE}")"; [ "${renewed}" != "tok-write-1" ] && break; command sleep 0.2; done
            echo "RENEWED=${renewed}"
            renewer="${PROJECT_WRITE_TOKEN_RENEWER}"
            stop_project_write_token "${TOKEN_FILE}"
            kill -0 "${renewer}" 2>/dev/null && echo "RENEWER=alive" || echo "RENEWER=gone"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
            echo "UNSET=${TF_VAR_project_repo_write_token_file:-}${TF_VAR_project_repo:-}"
            """,
            EVAL_PROJECT_REPO=_PROJECT_REPO,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        out = proc.stdout
        self.assertIn("RC=0", out)
        self.assertIn(f"EXPORTED={self.tmp / 'unit.gitops-token'}", out)
        self.assertIn(f"REPO={_PROJECT_REPO}\n", out)
        self.assertIn("AT_LAUNCH=tok-write-1", out)
        self.assertIn("MODE=600", out)
        self.assertRegex(out, r"RENEWED=tok-write-([2-9]|[1-9][0-9]+)\n")
        self.assertIn("RENEWER=gone", out)
        self.assertIn("FILE=removed", out)
        self.assertIn("UNSET=\n", out)
        self.assertNotIn("tok-write", proc.stderr, "the token is never printed")
        self.assertNotIn("tok-write-1", out.split("AT_LAUNCH=")[0], "the token is never printed")
        bodies = self._bodies()
        self.assertGreaterEqual(len(bodies), 2, "the launch mint and at least one renewal")
        for body in bodies:
            self.assertEqual(body, {"repositories": ["kube-agents-evals-2-project"], "permissions": {"contents": "write"}})

    def test_each_token_reaches_only_its_own_repository(self):
        proc = self._run(
            """\
            start_gitops_write_token "case rep 1" "${TOKEN_FILE}"
            start_project_write_token "case rep 1" "${TOKEN_FILE}.project"
            echo "GITOPS=$(cat "${TOKEN_FILE}")"
            echo "PROJECT=$(cat "${TOKEN_FILE}.project")"
            command sleep 2
            stop_project_write_token "${TOKEN_FILE}.project"
            stop_gitops_write_token "${TOKEN_FILE}"
            """,
            EVAL_PROJECT_REPO=_PROJECT_REPO,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        # Two mints at launch, each to its own file: the tokens differ.
        self.assertIn("GITOPS=tok-write-1", proc.stdout)
        self.assertIn("PROJECT=tok-write-2", proc.stdout)
        gitops_permissions = {"pull_requests": "write", "contents": "write", "issues": "write"}
        seen = set()
        for body in self._bodies():
            self.assertEqual(len(body["repositories"]), 1, f"a mint names one repository: {body}")
            repo = body["repositories"][0]
            want = {"kube-agents-evals-2-infra": gitops_permissions, "kube-agents-evals-2-project": {"contents": "write"}}
            self.assertIn(repo, want)
            self.assertEqual(body["permissions"], want[repo], repo)
            seen.add(repo)
        self.assertEqual(seen, {"kube-agents-evals-2-infra", "kube-agents-evals-2-project"})

    def test_without_a_project_repository_nothing_is_minted_and_the_unit_runs(self):
        proc = self._run(
            """\
            rc=0
            start_project_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "EXPORTED=${TF_VAR_project_repo_write_token_file:-}${TF_VAR_project_repo:-}"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=written" || echo "FILE=none"
            stop_project_write_token "${TOKEN_FILE}"
            """,
            EVAL_PROJECT_REPO="",
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("EXPORTED=\n", proc.stdout)
        self.assertIn("FILE=none", proc.stdout)
        self.assertIn("has no project repository on this install", proc.stdout)
        self.assertEqual(self._bodies(), [])

    def test_a_refused_mint_writes_nothing_and_says_so(self):
        proc = self._run(
            """\
            rc=0
            start_project_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "EXPORTED=${TF_VAR_project_repo_write_token_file:-}${TF_VAR_project_repo:-}"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=written" || echo "FILE=none"
            """,
            MINT="refused",
            EVAL_PROJECT_REPO=_PROJECT_REPO,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("EXPORTED=\n", proc.stdout)
        self.assertIn("FILE=none", proc.stdout)
        self.assertIn("does not hold that repository", proc.stderr)

    def test_a_transient_mint_returns_the_retryable_code_and_its_last_line(self):
        proc = self._run(
            """\
            rc=0
            start_project_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "LAST=${PROJECT_WRITE_TOKEN_LAST_FAILURE}"
            """,
            MINT="transient",
            EVAL_PROJECT_REPO=_PROJECT_REPO,
        )
        retryable = _constant("LEDGER_MINT_RETRYABLE").split("=", 1)[1]
        self.assertIn(f"RC={retryable}", proc.stdout)
        self.assertIn("LAST=GitHub answered HTTP 500 minting", proc.stdout)

    def test_without_the_app_key_a_token_file_the_environment_names_is_kept(self):
        own = self.tmp / "mine"
        own.write_text("a developer's token\n")
        proc = self._run(
            """\
            rc=0
            start_project_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            echo "REPO=${TF_VAR_project_repo}"
            stop_project_write_token "${TOKEN_FILE}"
            echo "STILL=${TF_VAR_project_repo_write_token_file}"
            [ -e "${TF_VAR_project_repo_write_token_file}" ] && echo "OWN=kept" || echo "OWN=removed"
            """,
            EVAL_LEDGER_APP_KEY_FILE="",
            EVAL_PROJECT_REPO=_PROJECT_REPO,
            TF_VAR_project_repo_write_token_file=str(own),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn(f"REPO={_PROJECT_REPO}\n", proc.stdout)
        self.assertIn(f"STILL={own}", proc.stdout)
        self.assertIn("OWN=kept", proc.stdout)
        self.assertEqual(self._bodies(), [])

    def test_without_the_app_key_or_a_file_the_unit_does_not_run(self):
        proc = self._run(
            """\
            rc=0
            start_project_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            """,
            EVAL_LEDGER_APP_KEY_FILE="",
            EVAL_PROJECT_REPO=_PROJECT_REPO,
        )
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("has no token to write", proc.stderr)

    def test_a_gitlab_run_never_mints_a_project_token(self):
        proc = self._run(
            """\
            rc=0
            start_project_write_token "case rep 1" "${TOKEN_FILE}" || rc=$?
            echo "RC=${rc}"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=written" || echo "FILE=none"
            """,
            EVAL_FORGE_KIND="gitlab",
            EVAL_PROJECT_REPO=_PROJECT_REPO,
            # In hand, so only the guard keeps it out of the file.
            EVAL_GITLAB_AGENT_TOKEN="fake-gitlab-agent-token",
        )
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("FILE=none", proc.stdout)
        self.assertNotIn("fake-gitlab-agent-token", proc.stdout + proc.stderr)

    def test_only_a_stack_that_declares_the_variable_writes_to_the_project_repository(self):
        writer = self._task("writer", "prebuilt/writer", 'variable "project_repo_write_token_file" {\n  type = string\n}\n')
        reader = self._task("reader", "prebuilt/reader", 'variable "project_repo" {\n  type = string\n}\n')
        gitops = self._task("gitops", "prebuilt/gitops", 'variable "bench_gitops_write_token_file" {\n  type = string\n}\n')
        quoted = self._task("quoted", "prebuilt/quoted", '# variable "project_repo_write_token_file" {}\n')
        noop = self._task("noop", "", "")
        proc = self._run(
            f"""\
            for t in writer:{writer} reader:{reader} gitops:{gitops} quoted:{quoted} noop:{noop}; do
              stack_writes_project_repo "${{t#*:}}" && echo "${{t%%:*}}=yes" || echo "${{t%%:*}}=no"
            done
            stack_writes_gitops "{writer}" && echo "AS_GITOPS=yes" || echo "AS_GITOPS=no"
            """
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        for line in ("writer=yes", "reader=no", "gitops=no", "quoted=no", "noop=no", "AS_GITOPS=no"):
            self.assertIn(line, proc.stdout)


class WritingStackInputsTest(_Harness):
    def _fleet(self, lines):
        fleet = self.tmp / "fleet"
        fleet.mkdir(exist_ok=True)
        (fleet / ".fleet-context").write_text("".join(f"{line}\n" for line in lines))
        return str(fleet)

    def test_the_inputs_are_exported_and_unset_again(self):
        fleet = self._fleet(["project=kube-agents-evals-2", "cluster.a=seeded-a", "location.a=us-central1-a"])
        proc = self._run(
            """\
            export_writing_stack_inputs "case rep 1"
            echo "REPO=${TF_VAR_gitops_repo}"
            echo "NAME=${TF_VAR_kcc_cluster_name}"
            echo "LOC=${TF_VAR_kcc_cluster_location}"
            echo "SA=${TF_VAR_kcc_google_service_account}"
            unset_writing_stack_inputs
            echo "AFTER=${TF_VAR_gitops_repo:-}${TF_VAR_kcc_cluster_name:-}${TF_VAR_kcc_cluster_location:-}${TF_VAR_kcc_google_service_account:-}"
            """,
            BENCH_FLEET_KUBECONFIG_DIR=fleet,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn(f"REPO={_REPO}\n", proc.stdout)
        self.assertIn("NAME=seeded-a\n", proc.stdout)
        self.assertIn("LOC=us-central1-a\n", proc.stdout)
        self.assertIn("SA=kcc-eval-context@kube-agents-evals-2.iam.gserviceaccount.com\n", proc.stdout)
        self.assertIn("AFTER=\n", proc.stdout)
        self.assertEqual("", proc.stderr)

    def test_a_missing_slot_warns_in_the_unit_and_leaves_the_cluster_unset(self):
        fleet = self._fleet(["project=kube-agents-evals-2", "cluster.b=seeded-b", "location.b=us-central1-a"])
        proc = self._run(
            """\
            export_writing_stack_inputs "case rep 1"
            echo "NAME=${TF_VAR_kcc_cluster_name:-unset}"
            echo "REPO=${TF_VAR_gitops_repo}"
            """,
            BENCH_FLEET_KUBECONFIG_DIR=fleet,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("NAME=unset\n", proc.stdout)
        self.assertIn(f"REPO={_REPO}\n", proc.stdout)
        self.assertIn("WARNING: case rep 1: no cluster for seeded slot a", proc.stderr)


class CallSiteTest(unittest.TestCase):
    def test_run_one_unit_holds_the_token_around_devops_bench(self):
        unit = _function("run_one_unit")
        writes = unit.index('if stack_writes_gitops "${task}"; then')
        start = unit.index('start_gitops_write_token "${name} rep ${rep}" "${gitops_token_file}"')
        skip = unit.index('"did not run: no GitOps write token for its stack"')
        bench = unit.index("uv run devops-bench")
        # The last stop: a project token that fails stops this one first, before the skip.
        stop = unit.rindex('stop_gitops_write_token "${gitops_token_file}"')
        self.assertLess(unit.index('mint_ledger_token "${name} rep ${rep}"'), writes)
        self.assertLess(writes, start)
        self.assertLess(start, skip)
        self.assertLess(skip, bench)
        self.assertLess(bench, stop)

    def test_run_one_unit_holds_the_project_token_around_devops_bench(self):
        unit = _function("run_one_unit")
        writes = unit.index('if stack_writes_project_repo "${task}"; then')
        start = unit.index('start_project_write_token "${name} rep ${rep}" "${project_token_file}"')
        skip = unit.index('"did not run: no project repo write token for its stack"')
        bench = unit.index("uv run devops-bench")
        stop = unit.rindex('stop_project_write_token "${project_token_file}"')
        self.assertLess(unit.index('export_writing_stack_inputs "${name} rep ${rep}"'), writes)
        self.assertLess(writes, start)
        self.assertLess(start, skip)
        self.assertLess(skip, bench)
        self.assertLess(bench, stop)
        # A refused project token releases the GitOps one before the skip.
        failure = unit[start:skip]
        self.assertIn('stop_project_write_token "${project_token_file}"', failure)
        self.assertIn('stop_gitops_write_token "${gitops_token_file}"', failure)
        self.assertIn("unset_writing_stack_inputs", failure)

    def test_a_stack_without_the_project_marker_runs_as_before(self):
        # Every project-token step in the unit sits behind the marker gate: a
        # stack that does not declare project_repo_write_token_file mints
        # nothing, can't be skipped for want of a project token, and stops
        # nothing, listed project or not.
        unit = "\n".join(line for line in _function("run_one_unit").splitlines() if not line.lstrip().startswith("#"))
        gate_open = unit.index('if stack_writes_project_repo "${task}"; then')
        gate_close = unit.index("\n  fi\n", gate_open)
        gated = unit[gate_open:gate_close]
        outside = unit[:gate_open] + unit[gate_close:]
        for step in ("start_project_write_token", "project_rc", "no project repo write token", 'project_writer="yes"'):
            with self.subTest(step=step):
                self.assertIn(step, gated)
                self.assertNotIn(step, outside)
        # The one call outside the gate is the stop, and it runs only when the gate set project_writer.
        self.assertIn('if [ -n "${project_writer}" ]; then\n    stop_project_write_token "${project_token_file}"\n  fi', outside)
        self.assertEqual(outside.count("stop_project_write_token"), 1)
        self.assertIn('project_writer=""', unit[:gate_open])

    def test_the_project_inputs_are_exported_by_the_project_token_only(self):
        text = _CI_EVAL_PR.read_text(encoding="utf-8")
        outside = text.replace(_function("start_project_write_token"), "")
        for name in ("TF_VAR_project_repo", "TF_VAR_project_repo_write_token_file"):
            with self.subTest(name=name):
                self.assertNotRegex(outside, rf"export [^\n]*\b{name}=")

    def test_the_writing_stack_inputs_are_exported_per_unit_only(self):
        # No run-wide export: stale-audit-ledger, unread-target-ledger and
        # gitops-fix-cycle declare gitops_repo with other contracts, and must
        # see no new TF_VAR_. The exports live in the marker unit's function.
        text = _CI_EVAL_PR.read_text(encoding="utf-8")
        inside = _function("export_writing_stack_inputs")
        outside = text.replace(inside, "")
        for name in ("TF_VAR_gitops_repo", "TF_VAR_kcc_cluster_name", "TF_VAR_kcc_cluster_location", "TF_VAR_kcc_google_service_account", "TF_VAR_bench_gitops_write_token_file"):
            with self.subTest(name=name):
                self.assertNotRegex(outside.replace(_function("start_gitops_write_token"), ""), rf"export [^\n]*\b{name}=")
        unit = _function("run_one_unit")
        self.assertLess(unit.index('start_gitops_write_token "${name} rep ${rep}"'), unit.index('export_writing_stack_inputs "${name} rep ${rep}"'))
        self.assertLess(unit.index('export_writing_stack_inputs "${name} rep ${rep}"'), unit.index("uv run devops-bench"))

    def test_the_account_is_the_one_the_fleet_creates(self):
        account = _constant("KCC_EVAL_CONTEXT_ACCOUNT").split("=", 1)[1].strip('"')
        stack = (_REPO_ROOT / "bench" / "tf" / "fleet" / "config-connector.tf").read_text(encoding="utf-8")
        self.assertIn(f'kcc_eval_context_account = "{account}"', stack)

    def test_fleet_context_value_reads_one_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / ".fleet-context").write_text("project=p\ncluster.a=seeded-a\nlocation.a=us-central1-a\ncluster.b=seeded-b\n")
            script = "\n".join(
                [
                    "set -euo pipefail",
                    _function("fleet_context_value"),
                    'echo "A=$(fleet_context_value cluster.a)"',
                    'echo "LOC=$(fleet_context_value location.a)"',
                    'echo "NONE=$(fleet_context_value cluster.z)"',
                    'BENCH_FLEET_KUBECONFIG_DIR="" ; echo "UNSET=$(fleet_context_value cluster.a)"',
                ]
            )
            proc = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, timeout=30,
                env=get_isolated_test_env(overrides={"BENCH_FLEET_KUBECONFIG_DIR": tmp}),
            )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("A=seeded-a\n", proc.stdout)
        self.assertIn("LOC=us-central1-a\n", proc.stdout)
        self.assertIn("NONE=\n", proc.stdout)
        self.assertIn("UNSET=\n", proc.stdout)


if __name__ == "__main__":
    unittest.main()
