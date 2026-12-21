"""deploy/sandbox/check_kubectl_global_flags.py, which the image builds run
against the kubectl they install and the command policy they ship.

The build is where it meets a real kubectl. Here it meets stand-ins that print
what `kubectl options` prints: one whose flags the policy's tables all have,
one with a flag more (as `--proxy-url` was when kubectl 1.37 added it), and one
that errors. That pins the check itself: it passes the first, fails the second
with the name of each unknown flag, and fails a kubectl that errors. The policy
is the repository's own file, and a copy of it with a flag taken out of its
table shows that a flag the real tables lose is reported too.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
CHECK = REPO / "deploy" / "sandbox" / "check_kubectl_global_flags.py"
POLICY = REPO / "agents" / "platform" / "scripts" / "command_policy.py"
#: Each Dockerfile that runs the check, with the kubectl and the command_policy.py of its image.
BUILDS = {
    "deploy/sandbox/Dockerfile": ("/usr/local/libexec/kubectl", "/opt/defaults/scripts/command_policy.py"),
    "a2a/Dockerfile.worker": ("/usr/local/libexec/kubectl", "/opt/credential-proxy/libexec/command_policy.py"),
    "deploy/docker/Dockerfile": ("/usr/local/bin/kubectl", "/opt/defaults/scripts/command_policy.py"),
}
MOUNT = "RUN --mount=type=bind,source=deploy/sandbox/check_kubectl_global_flags.py,target=/tmp/check_kubectl_global_flags.py"

# The output of `kubectl options`, cut to one flag of each shape: a value, a
# list, a boolean, a short name beside the long one, and a default with no quotes.
OPTIONS = textwrap.dedent(
    """\
    The following options can be passed to any command:

        --as='':
    \tUsername to impersonate for the operation.

        --as-group=[]:
    \tGroup to impersonate for the operation, this flag can be repeated.

        --insecure-skip-tls-verify=false:
    \tIf true, the server's certificate will not be checked for validity.

        -n, --namespace='':
    \tIf present, the namespace scope for this CLI request

        -v, --v=0:
    \tnumber for the log level verbosity

        --vmodule=:
    \tcomma-separated list of pattern=N settings for file-filtered logging
    """
)
NEW_FLAGS = textwrap.dedent(
    """\

        --proxy-via='':
    \tA flag no table has. Its help names --server='' and -s, which are not flag lines.

        -Z, --zone-of-request='':
    \tAnother, with a short name.
    """
)

# The text that makes the stand-in print the two preferences variables it got and fail.
ENVIRONMENT_PROBE = "<environment>"

# A stand-in kubectl: prints the text for `options`, or fails as kubectl does.
FAKE = textwrap.dedent(
    """\
    #!{python}
    import sys
    if sys.argv[1:] != ["options"]:
        sys.stderr.write("unexpected arguments: %r\\n" % (sys.argv[1:],))
        sys.exit(64)
    if {text!r} == {probe!r}:
        import os
        sys.stderr.write("KUBERC=%r KUBECTL_KUBERC=%r\\n" % (os.environ.get("KUBERC"), os.environ.get("KUBECTL_KUBERC")))
        sys.exit(1)
    if {fail!r}:
        sys.stderr.write("error: unknown command \\"options\\" for \\"kubectl\\"\\n")
        sys.exit(1)
    sys.stdout.write({text!r})
    """
)


class CheckKubectlGlobalFlagsTest(unittest.TestCase):
    def _run(
        self, text: str = OPTIONS, fail: bool = False, policy: str | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            kubectl = pathlib.Path(tmp) / "kubectl"
            kubectl.write_text(FAKE.format(python=sys.executable, text=text, fail=fail, probe=ENVIRONMENT_PROBE), encoding="utf-8")
            kubectl.chmod(0o755)
            policy_path = POLICY
            if policy is not None:
                policy_path = pathlib.Path(tmp) / "command_policy.py"
                policy_path.write_text(policy, encoding="utf-8")
            return subprocess.run(
                [sys.executable, "-I", "-B", str(CHECK), str(kubectl), str(policy_path)],
                capture_output=True, text=True, timeout=60, check=False,
                env={**os.environ, **(env or {})},
            )

    def test_a_kubectl_whose_flags_the_policy_knows_passes(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        # Six long names and two short ones.
        self.assertIn("each of kubectl's 8 global flag names", result.stdout)

    def test_a_kubectl_with_a_flag_no_table_has_fails_naming_each(self):
        result = self._run(OPTIONS + NEW_FLAGS)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("does not know: --proxy-via, --zone-of-request, -Z.", result.stderr)
        self.assertIn("_KUBECTL_FLAGS_WITH_VALUE, _KUBECTL_BOOLEAN_FLAGS, _IMPERSONATION_FLAGS", result.stderr)

    def test_a_flag_the_table_loses_fails_naming_it(self):
        # The repository's policy, with one flag taken out of its table after the file has run.
        source = POLICY.read_text(encoding="utf-8") + '\n_KUBECTL_FLAGS_WITH_VALUE = _KUBECTL_FLAGS_WITH_VALUE - {"--vmodule"}\n'
        result = self._run(policy=source)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("does not know: --vmodule.", result.stderr)

    def test_a_value_flag_in_the_boolean_table_fails_naming_it(self):
        # kubectl prints a default that is not true or false: the flag takes a value.
        source = POLICY.read_text(encoding="utf-8") + (
            '\n_KUBECTL_FLAGS_WITH_VALUE = _KUBECTL_FLAGS_WITH_VALUE - {"--vmodule"}'
            '\n_KUBECTL_BOOLEAN_FLAGS = _KUBECTL_BOOLEAN_FLAGS | {"--vmodule"}\n'
        )
        result = self._run(policy=source)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("in the wrong table", result.stderr)
        self.assertIn(": --vmodule.", result.stderr)

    def test_a_boolean_flag_in_the_value_table_fails_naming_it(self):
        source = POLICY.read_text(encoding="utf-8") + (
            '\n_KUBECTL_BOOLEAN_FLAGS = _KUBECTL_BOOLEAN_FLAGS - {"--insecure-skip-tls-verify"}'
            '\n_KUBECTL_FLAGS_WITH_VALUE = _KUBECTL_FLAGS_WITH_VALUE | {"--insecure-skip-tls-verify"}\n'
        )
        result = self._run(policy=source)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(": --insecure-skip-tls-verify.", result.stderr)

    def test_a_flag_line_the_check_cannot_read_fails(self):
        # A name with a character the pattern does not have: not passed over.
        result = self._run(OPTIONS + "\n    --dotted.name='':\n\tA flag.\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("a flag line this check cannot read", result.stderr)
        self.assertIn("--dotted.name", result.stderr)

    def test_the_run_keeps_the_kuberc_flag_in_the_flag_set(self):
        # KUBECTL_KUBERC=false takes --kuberc out of the flags of a kubectl before 1.38. The
        # check does not set it, and it does not pass on one that its caller exports.
        for caller in ({}, {"KUBECTL_KUBERC": "false"}, {"KUBECTL_KUBERC": "false", "KUBERC": "/callers/file"}):
            with self.subTest(caller=caller):
                result = self._run(ENVIRONMENT_PROBE, env=caller)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("KUBERC='off' KUBECTL_KUBERC=None", result.stderr)

    def test_a_kubectl_that_errors_fails(self):
        result = self._run(fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kubectl options failed (1)", result.stderr)
        self.assertIn("unknown command", result.stderr)

    def test_a_kubectl_that_is_not_there_fails(self):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(CHECK), str(REPO / "no-such-kubectl"), str(POLICY)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kubectl options failed", result.stderr)

    def test_output_with_no_flag_line_fails(self):
        result = self._run("The following options can be passed to any command:\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("printed no flag this check can read", result.stderr)

    def test_a_policy_without_a_table_fails(self):
        result = self._run(policy="_KUBECTL_FLAGS_WITH_VALUE = frozenset({'--as'})\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("has no table _KUBECTL_BOOLEAN_FLAGS", result.stderr)

    def test_a_wrong_command_line_is_a_usage_error(self):
        result = subprocess.run([sys.executable, "-I", "-B", str(CHECK)], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)

    def test_each_image_runs_it_against_the_kubectl_and_the_policy_it_ships(self):
        for dockerfile, (kubectl, policy) in BUILDS.items():
            with self.subTest(dockerfile=dockerfile):
                text = (REPO / dockerfile).read_text(encoding="utf-8")
                run = f"{MOUNT} \\\n    python3 -I -B /tmp/check_kubectl_global_flags.py {kubectl} {policy}\n"
                # Once, and with the paths of this image. The build itself fails when a path is not there.
                self.assertEqual(text.count(run), 1)


if __name__ == "__main__":
    unittest.main()
