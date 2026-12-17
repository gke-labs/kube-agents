"""ensure_helm (hack/ci-env.sh) never puts an unverified helm on PATH.

The pre-record check calls it as `ensure_helm >&2 || true`, which turns errexit
off inside the function, so each step has to be checked by the function itself.
These tests run the real function against a fake download: a tarball whose
checksum does not match must leave no helm in the cache, no staging directory
and nothing on PATH, whatever the caller's set -e; one that matches is unpacked
and used.
"""

from __future__ import annotations

import hashlib
import io
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _lift_shell import lift_constant, lift_function  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_ENV = _ROOT / "hack" / "ci-env.sh"

# Stand-ins on PATH: uname says Linux x86_64, curl copies FAKE_TARBALL to its -o
# target, and sha256sum checks "<sha>  <file>" from stdin, as `sha256sum -c -`.
_FAKES = {
    "uname": '#!/bin/sh\ncase "$1" in -s) echo Linux ;; -m) echo x86_64 ;; *) echo Linux ;; esac\n',
    "curl": textwrap.dedent("""\
        #!/bin/sh
        out=""
        [ -z "${FAKE_CURL_ARGS:-}" ] || echo "$*" > "$FAKE_CURL_ARGS"
        while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done
        cp "$FAKE_TARBALL" "$out"
        """),
    # tar passes through to the system's, unless FAKE_TAR_KILL is set: then it
    # writes an executable partial helm where it was told to unpack and kills
    # the shell that called it, as a job killed mid-unpack would be.
    "tar": textwrap.dedent("""\
        #!/bin/sh
        if [ -n "${FAKE_TAR_KILL:-}" ]; then
          dest=""; prev=""
          for a in "$@"; do [ "$prev" = "-C" ] && dest="$a"; prev="$a"; done
          printf '#!/bin/sh\\necho partial\\n' > "$dest/helm"; chmod 755 "$dest/helm"
          kill -9 "$PPID"
          exit 1
        fi
        exec /usr/bin/tar "$@"
        """),
    "sha256sum": textwrap.dedent(f"""\
        #!{sys.executable}
        import hashlib, sys
        want, path = sys.stdin.read().split()
        sys.exit(0 if hashlib.sha256(open(path, "rb").read()).hexdigest() == want else 1)
        """),
}


def _tarball(path: pathlib.Path, member: str = "linux-amd64/helm") -> str:
    """A helm-release-shaped tarball holding member; returns its sha256."""
    body = b"#!/bin/sh\necho fake-helm\n"
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size, info.mode = len(body), 0o755
        tar.addfile(info, io.BytesIO(body))
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(shutil.which("tar"), "tar is required")
class EnsureHelmVerifiesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, text in _FAKES.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.tarball = self.tmp / "helm.tar.gz"
        self.sha = _tarball(self.tarball)
        # A version of its own, so the cache directory is this test's alone.
        self.version = f"v0.0.0-test-{uuid.uuid4().hex[:8]}"
        self.cache = pathlib.Path(f"/tmp/kube-agents-helm-{self.version}-amd64")
        self.addCleanup(shutil.rmtree, self.cache, True)
        # A call killed mid-unpack leaves its staging directory, as a killed job would.
        self.addCleanup(self._remove_staging)

    def _remove_staging(self):
        for stage in self.cache.parent.glob(self.cache.name + ".stage.*"):
            shutil.rmtree(stage, True)

    def _run(self, sha: str, errexit: bool, kill_in_tar: bool = False) -> subprocess.CompletedProcess:
        script = (
            ("set -euo pipefail\n" if errexit else "")
            + f'HELM_VERSION="{self.version}"\nHELM_SHA256_LINUX_AMD64="{sha}"\n'
            + 'HELM_SHA256_LINUX_ARM64="unused"\nHELM_DOWNLOAD_RETRIES=1\n'
            # The time bounds as ci-env.sh declares them, so a change there reaches the test.
            + lift_constant("HELM_DOWNLOAD_CONNECT_TIMEOUT", _CI_ENV.read_text(), _CI_ENV)
            + lift_constant("HELM_DOWNLOAD_MAX_SECONDS", _CI_ENV.read_text(), _CI_ENV)
            + lift_function("ensure_helm", _CI_ENV.read_text(), _CI_ENV)
            # The pre-record check's own call shape.
            + '\nensure_helm >&2 || echo "ensure_helm failed"\n'
            + 'command -v helm || echo "no helm"\n'
        )
        # No directory that might hold a real helm: the fakes, then the system's.
        self.curl_args = self.tmp / "curl-args"
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_TARBALL": str(self.tarball), "HOME": str(self.tmp),
               "FAKE_CURL_ARGS": str(self.curl_args)}
        if kill_in_tar:
            env["FAKE_TAR_KILL"] = "1"
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)

    def test_a_bad_checksum_leaves_no_helm_anywhere(self):
        for errexit in (True, False):
            with self.subTest(errexit=errexit):
                result = self._run("0" * 64, errexit)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("ensure_helm failed", result.stdout)
                self.assertIn("no helm", result.stdout)
                self.assertIn("failed its checksum", result.stderr)
                self.assertFalse((self.cache / "helm").exists(), "the unverified download reached the cache")
                self._assert_no_staging()

    def _assert_no_staging(self):
        left = list(self.cache.parent.glob(self.cache.name + ".stage.*"))
        self.assertEqual(left, [], "a staging directory was left behind")

    def test_a_failed_call_never_removes_what_another_job_put_in_the_cache(self):
        # Two jobs sharing /tmp: one call's failure must not delete the cache
        # directory another call is filling or has filled.
        self.cache.mkdir()
        (self.cache / "other-job").write_text("x")
        result = self._run("0" * 64, errexit=False)
        self.assertIn("ensure_helm failed", result.stdout)
        self.assertTrue((self.cache / "other-job").exists(), "the failing call removed the shared cache")
        self._assert_no_staging()

    def test_an_unpack_failure_leaves_no_executable_helm(self):
        # A tarball without linux-amd64/helm: tar fails, and nothing executable
        # reaches the cache, so no later call trusts a half-written binary.
        self.sha = _tarball(self.tarball, member="linux-arm64/helm")
        result = self._run(self.sha, errexit=False)
        self.assertIn("ensure_helm failed", result.stdout)
        self.assertIn("could not unpack", result.stderr)
        self.assertFalse((self.cache / "helm").exists())
        self._assert_no_staging()

    def test_a_call_killed_mid_unpack_leaves_nothing_the_next_call_trusts(self):
        killed = self._run(self.sha, errexit=True, kill_in_tar=True)
        self.assertNotEqual(killed.returncode, 0, "the fake tar killed the calling shell")
        self.assertFalse((self.cache / "helm").exists(), "a half-written helm reached the cache")
        # The partial stayed in the killed call's staging directory; drop it so the
        # next call's no-staging check reads only what that call leaves.
        stages = list(self.cache.parent.glob(self.cache.name + ".stage.*"))
        self.assertEqual(len(stages), 1, "the partial helm should be in the killed call's staging")
        self._remove_staging()
        # The next call downloads and verifies again, and uses the real binary.
        result = self._run(self.sha, errexit=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        helm = result.stdout.split()[-1]
        self.assertEqual(subprocess.run([helm], capture_output=True, text=True).stdout.strip(), "fake-helm")

    def test_the_download_is_time_bounded(self):
        self._run(self.sha, errexit=True)
        args = self.curl_args.read_text().split()
        # Positive bounds: curl reads 0 as "no limit".
        self.assertGreater(int(args[args.index("--max-time") + 1]), 0)
        self.assertGreater(int(args[args.index("--connect-timeout") + 1]), 0)

    def test_a_matching_checksum_is_unpacked_and_used(self):
        result = self._run(self.sha, errexit=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ensure_helm failed", result.stdout)
        self.assertIn(str(self.cache / "helm"), result.stdout)
        self.assertFalse((self.cache / "helm.tar.gz").exists())
        self._assert_no_staging()


if __name__ == "__main__":
    unittest.main()
