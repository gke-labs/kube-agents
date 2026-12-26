"""Unit tests for .github/scripts/cosign_retry.sh.

docker-publish-ghcr.yml and docker-publish-gcp.yml sign every image through it,
and the release scripts in scripts/release/ through cosign_with_retry in
scripts/release/common.sh.
It runs the cosign command again only when cosign's error line shows a transient
Sigstore failure (a 5xx, a reset connection, a timeout, an HTML or other
non-JSON body), at most 3 attempts in all, and never on an authentication,
permission, 4xx or verification error. A fake `cosign` on PATH plays each
outcome from a plan file, one line per call.
"""

import os
import re
import shlex
import pathlib
import subprocess
import tempfile
import textwrap
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / ".github" / "scripts" / "cosign_retry.sh"
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"
_SIGNING_WORKFLOWS = ("docker-publish-ghcr.yml", "docker-publish-gcp.yml")
_WRAPPED_SIGN = ".github/scripts/cosign_retry.sh cosign sign "
_RELEASE_SCRIPTS = _REPO_ROOT / "scripts" / "release"
_RELEASE_COMMON = _RELEASE_SCRIPTS / "common.sh"
# The cosign verbs that write a signature.
_SIGNING_VERBS = frozenset({"sign", "sign-blob", "attest", "attest-blob"})
# Tokens that end one simple command and start the next.
_COMMAND_SEPARATORS = frozenset({";", "&&", "||", "|", "&", ";;"})
# cosign named as a command: bare, quoted, by path, or through a COSIGN-style
# variable ($COSIGN, ${COSIGN_BIN}).
_COSIGN_COMMAND = re.compile(r"^(?:.*/)?cosign$|^\$\{?COSIGN\w*\}?$")

_REF = "us-docker.pkg.dev/kube-agents-prow/kube-agents-candidates/credential-proxy@sha256:8037f76f"
_PREFIX = f"signing [{_REF}]: signing digest: signing bundle: error signing bundle: "
_REKOR = 'Post "https://rekor.sigstore.dev/api/v1/log/entries": giving up after 2 attempt(s): '
# The two failures that left main unsigned, as cosign printed them.
_REKOR_500 = _REKOR + 'status 500: {"code":500,"message":"unexpected result from transparency log"}'
_REKOR_HTML_502 = _REKOR + "status 502: <html><head>\\n<title>502 Server Error</title>"
_RESET = 'Post "https://fulcio.sigstore.dev/api/v2/signingCert": read tcp 10.1.0.4:443: connection reset by peer'
_TIMEOUT = 'Post "https://rekor.sigstore.dev/api/v1/log/entries": dial tcp: i/o timeout'
_NON_JSON = "error decoding response: invalid character '<' looking for beginning of value"
# cosign 2.6's blob signing against a Rekor answering 502, as it printed it:
# its HTTP client gave up on its own retries and names no status.
_GAVE_UP = (
    'Post "http://127.0.0.1:18502/api/v1/log/entries": '
    "POST http://127.0.0.1:18502/api/v1/log/entries giving up after 4 attempt(s)"
)
_HTML_BODY = "unexpected response body: <html><body>try again later</body></html>"
_DOCTYPE_BODY = "unexpected response body: <!DOCTYPE html>"
_UNAUTHORIZED = "PUT https://us-docker.pkg.dev/v2/x/manifests/sha256-ab.sig: UNAUTHORIZED: authentication failed"
_FORBIDDEN_HTML = _REKOR + "status 403: <html><head><title>403 Forbidden</title>"
_VERIFY = "verifying SCT: no matching signatures"
_OIDC = "getting OIDC token: fetching ambient OIDC credentials: status 503"
_OPENAPI_403 = "[POST /api/v1/log/entries][403] createLogEntryDefault: invalid character '<' looking for beginning of value"
_OPENAPI_500 = "[POST /api/v1/log/entries][500] createLogEntryDefault  &{Code:500 Message:error}"
_REKOR_501 = _REKOR + "status 501: not implemented"
_REKOR_429 = _REKOR + "status 429: too many requests"
_OTHER = "accessing entity: GET https://us-docker.pkg.dev/v2/x/manifests/sha256:ab: MANIFEST_UNKNOWN"
_WARNING = "::warning title=cosign retried::"

# Each line of the plan is "<exit code> <error message>"; call N plays line N.
# Exit 0 prints a success line instead. cosign writes errors to stderr.
_FAKE_COSIGN = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    set -euo pipefail
    echo "$*" >> "$FAKE_CALLS"
    n=$(wc -l < "$FAKE_CALLS" | tr -d ' ')
    line=$(sed -n "${n}p" "$FAKE_PLAN")
    code=${line%% *}
    msg=${line#* }
    echo "Generating ephemeral keys..."
    echo "Successfully verified SCT..."
    if [[ "$code" == 0 ]]; then
      echo "tlog entry created with index: 1"
      exit 0
    fi
    printf 'Error: %b\\n' "$msg" >&2
    printf 'error during command execution: %b\\n' "$msg" >&2
    exit "$code"
    """
)


class FakeCosignMixin:
    def run_script(self, plan_lines, args=("cosign", "sign", "--yes", _REF), command=None):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            cosign = bin_dir / "cosign"
            cosign.write_text(_FAKE_COSIGN)
            cosign.chmod(0o755)
            plan = tmp_path / "plan"
            plan.write_text("".join(f"{line}\n" for line in plan_lines))
            calls = tmp_path / "calls"
            calls.write_text("")
            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
            env["FAKE_PLAN"] = str(plan)
            env["FAKE_CALLS"] = str(calls)
            env["COSIGN_RETRY_BASE_DELAY_SECONDS"] = "0"
            result = subprocess.run(
                command or ["bash", str(_SCRIPT), *args],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            return result, calls.read_text().splitlines()


class CosignRetryTest(FakeCosignMixin, unittest.TestCase):
    def test_a_signature_that_succeeds_runs_once(self):
        result, calls = self.run_script(["0 ok"])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(calls, [f"sign --yes {_REF}"])
        self.assertNotIn(_WARNING, result.stdout)

    def test_each_transient_shape_is_retried_and_the_retry_is_announced(self):
        for name, error in [
            ("rekor 500", _REKOR_500),
            ("rekor html 502", _REKOR_HTML_502),
            ("connection reset", _RESET),
            ("timeout", _TIMEOUT),
            ("non-JSON body", _NON_JSON),
            ("HTML body with no status", _HTML_BODY),
            ("client gave up, no status", _GAVE_UP),
            ("doctype body with no status", _DOCTYPE_BODY),
            ("bracketed 500 from the Rekor client", _OPENAPI_500),
        ]:
            with self.subTest(name):
                result, calls = self.run_script([f"1 {_PREFIX}{error}", "0 ok"])
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0], calls[1], "the retry runs the same command")
                self.assertIn(f"{_WARNING}attempt 1 of 3 failed on a transient Sigstore error (", result.stdout)

    def test_the_retry_reason_names_the_shape(self):
        result, _ = self.run_script([f"1 {_PREFIX}{_REKOR_500}", "0 ok"])
        self.assertIn("(status 500)", result.stdout)

    def test_three_transient_failures_give_up_with_cosigns_status(self):
        result, calls = self.run_script([f"7 {_PREFIX}{_REKOR_500}"] * 4)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(len(calls), 3)
        self.assertIn(f"{_WARNING}attempt 1 of 3", result.stdout)
        self.assertIn(f"{_WARNING}attempt 2 of 3", result.stdout)
        self.assertNotIn("attempt 3 of 3", result.stdout)

    def test_a_success_on_the_third_attempt_passes(self):
        result, calls = self.run_script([f"1 {_PREFIX}{_REKOR_500}", f"1 {_PREFIX}{_TIMEOUT}", "0 ok"])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(calls), 3)

    def test_auth_permission_and_verification_errors_are_never_retried(self):
        for name, error in [
            ("unauthorized", _UNAUTHORIZED),
            ("403 as an HTML page", _FORBIDDEN_HTML),
            ("verification", _VERIFY),
            ("OIDC token with a 503", _OIDC),
            ("403 in a bracketed client error", _OPENAPI_403),
            ("501 not implemented", _REKOR_501),
            ("429, refused as a 4xx", _REKOR_429),
        ]:
            with self.subTest(name):
                result, calls = self.run_script([f"1 {_PREFIX}{error}", "0 ok"])
                self.assertEqual(result.returncode, 1)
                self.assertEqual(len(calls), 1)
                self.assertNotIn(_WARNING, result.stdout)

    def test_an_unrecognised_failure_is_not_retried(self):
        result, calls = self.run_script([f"3 {_PREFIX}{_OTHER}", "0 ok"])
        self.assertEqual(result.returncode, 3)
        self.assertEqual(len(calls), 1)

    def test_an_image_name_does_not_decide_it(self):
        # a2a-verifier names "verif", and cosign prints a success line saying
        # "verified" before failing: neither may block a transient retry.
        ref = "us-docker.pkg.dev/p/r/a2a-verifier@sha256:ab12"
        result, calls = self.run_script(
            [f"1 signing [{ref}]: {_REKOR_500} for {ref}", "0 ok"],
            args=("cosign", "sign", "--yes", ref),
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(calls), 2)

    def test_a_resolved_reference_in_brackets_does_not_decide_it(self):
        # Signed by tag, cosign names the digest it resolved in brackets, which
        # is not among the arguments.
        tag_ref = "us-docker.pkg.dev/p/r/a2a-verifier:abc123"
        result, calls = self.run_script(
            [f"1 signing [us-docker.pkg.dev/p/r/a2a-verifier@sha256:ab12]: {_REKOR_500}", "0 ok"],
            args=("cosign", "sign", "--yes", tag_ref),
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(calls), 2)

    def test_cosigns_output_is_passed_through(self):
        result, _ = self.run_script([f"1 {_PREFIX}{_OTHER}"])
        self.assertIn("MANIFEST_UNKNOWN", result.stdout)

    def test_only_a_cosign_command_is_accepted(self):
        result, calls = self.run_script(["0 ok"], args=("gcloud", "version"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(calls, [])


class SigningWorkflowsUseTheRetryTest(unittest.TestCase):
    def test_every_cosign_sign_in_the_publish_workflows_goes_through_the_retry(self):
        for name in _SIGNING_WORKFLOWS:
            doc = yaml.safe_load((_WORKFLOWS / name).read_text())
            signed = 0
            for job_name, job in doc["jobs"].items():
                steps = job.get("steps") or []
                checkout = next(
                    (i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/checkout@")), None
                )
                for i, step in enumerate(steps):
                    for line in str(step.get("run", "")).splitlines():
                        if "cosign sign" not in line:
                            continue
                        signed += 1
                        with self.subTest(workflow=name, job=job_name, line=line.strip()):
                            self.assertTrue(line.strip().startswith(_WRAPPED_SIGN))
                            self.assertIsNotNone(checkout, "the script needs the repository checked out")
                            self.assertLess(checkout, i)
            with self.subTest(workflow=name):
                self.assertGreater(signed, 0, "no cosign sign found; the workflow moved")

    def test_the_script_is_executable(self):
        self.assertTrue(os.access(_SCRIPT, os.X_OK))


class ReleaseScriptsUseTheRetryTest(FakeCosignMixin, unittest.TestCase):
    """The release-time signatures go through the same retry as main's publish."""

    def test_every_cosign_signature_in_the_release_scripts_goes_through_the_retry(self):
        wrapped = 0
        for path in sorted(_RELEASE_SCRIPTS.rglob("*.sh")):
            for number, line in _logical_lines(path.read_text()):
                calls = _signing_calls(line)
                wrapped += calls.count("cosign_with_retry")
                with self.subTest(script=path.name, line=number):
                    self.assertNotIn("cosign", calls, f"cosign called directly: {line.strip()}")
        self.assertGreaterEqual(wrapped, 4, "fewer wrapped signatures than the release scripts write; one moved")

    def test_the_direct_call_check_sees_every_shape(self):
        for code in (
            'if ! cosign sign --yes "${ref}"; then',
            '"cosign" sign --yes x',
            '"${COSIGN}" sign-blob --bundle b f',
            "$COSIGN attest x",
            "/usr/local/bin/cosign sign x",
            "$(command -v cosign) sign x",
            "cosign --verbose sign x",
            "cosign --timeout 3m sign --yes x",
            "cosign --output-file out sign-blob f",
            "echo x; cosign sign y",
            'digest="$(cosign sign --yes x)"',
        ):
            with self.subTest(code=code):
                self.assertIn("cosign", _signing_calls(code))
        for code in (
            'cosign_with_retry sign --yes "${ref}"',
            "cosign version",
            "cosign verify x",
            "command -v cosign >/dev/null 2>&1",
            "echo \"❌ ERROR: Failed to sign '${f}' with cosign sign-blob!\" >&2",
            "cosign verify x; echo sign",
            "# cosign sign x",
        ):
            with self.subTest(code=code):
                self.assertNotIn("cosign", _signing_calls(code))

    def test_a_wrapped_call_split_over_lines_is_counted(self):
        text = 'a\nif ! cosign_with_retry \\\n    sign --yes "${ref}"; then\nb\ncosign \\\n  sign-blob f\n'
        lines = list(_logical_lines(text))
        self.assertEqual([number for number, _ in lines], [1, 2, 4, 5])
        self.assertEqual(_signing_calls(lines[1][1]), ["cosign_with_retry"])
        self.assertEqual(_signing_calls(lines[3][1]), ["cosign"])

    def test_cosign_with_retry_retries_a_transient_error(self):
        result, calls = self.run_script(
            [f"1 {_REKOR_HTML_502}", "0 ok"], command=self.release_command("sign-blob", "--yes", "f")
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["sign-blob --yes f", "sign-blob --yes f"])
        self.assertIn(_WARNING, result.stdout)

    def test_cosign_with_retry_returns_a_permanent_failure_at_once(self):
        result, calls = self.run_script(
            [f"1 {_UNAUTHORIZED}"], command=self.release_command("sign", "--yes", _REF)
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(calls, [f"sign --yes {_REF}"])
        self.assertNotIn(_WARNING, result.stdout)

    def test_cosign_with_retry_does_not_follow_a_moved_repo_root(self):
        # A script that reassigns REPO_ROOT after sourcing common.sh
        # (build_release_binaries.sh does) still signs through the script.
        result, calls = self.run_script(
            [f"1 {_TIMEOUT}", "0 ok"], command=self.release_command("sign", "--yes", _REF, repo_root="/nonexistent")
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 2)

    @staticmethod
    def release_command(*args, repo_root=None):
        moved = f'REPO_ROOT="{repo_root}"; ' if repo_root else ""
        script = f'source "{_RELEASE_COMMON}"; {moved}cosign_with_retry "$@"'
        return ["bash", "-c", script, "cosign_with_retry", *args]


def _logical_lines(text):
    """Yields (first line number, line) with backslash-continued lines joined."""
    pending, start = "", None
    for number, line in enumerate(text.splitlines(), 1):
        if start is None:
            start = number
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        yield start, pending + line
        pending, start = "", None
    if start is not None:
        yield start, pending


def _shell_tokens(code):
    lexer = shlex.shlex(code, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        return list(lexer)
    except ValueError:
        # A quote that closes on a later line: read the words as they are.
        return code.split("#", 1)[0].split()


def _signing_calls(code):
    """The command, cosign or cosign_with_retry, of each signing call on a line.

    A line is split into shell words, so a quoted message that names
    `cosign sign` is one word and not a call, and a flag's value is a word
    between cosign and its verb. A command substitution is read as a line of
    its own, also inside double quotes.
    """
    found = []
    command = None
    for token in _shell_tokens(code):
        if "$(" in token and token != "$(":
            found += _signing_calls(token.split("$(", 1)[1].rsplit(")", 1)[0])
        if token in _COMMAND_SEPARATORS:
            command = None
        elif token == "cosign_with_retry" or _COSIGN_COMMAND.match(token):
            command = "cosign_with_retry" if token == "cosign_with_retry" else "cosign"
        elif command and token in _SIGNING_VERBS:
            found.append(command)
            command = None
    return found


if __name__ == "__main__":
    unittest.main()
