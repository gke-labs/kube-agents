"""ensure_helm (hack/ci-env.sh) never puts an unverified helm on PATH.

The pre-record check calls it as `ensure_helm >&2 || true`, which turns errexit
off inside the function, so each step has to be checked by the function itself.
These tests run the real function against a fake download: a tarball whose
checksum does not match must leave no binary, no cache directory and nothing on
PATH, whatever the caller's set -e; one that matches is unpacked and used.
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
from _lift_shell import lift_function  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_ENV = _ROOT / "hack" / "ci-env.sh"

# Stand-ins on PATH: uname says Linux x86_64, curl copies FAKE_TARBALL to its -o
# target, and sha256sum checks "<sha>  <file>" from stdin, as `sha256sum -c -`.
_FAKES = {
    "uname": '#!/bin/sh\ncase "$1" in -s) echo Linux ;; -m) echo x86_64 ;; *) echo Linux ;; esac\n',
    "curl": textwrap.dedent("""\
        #!/bin/sh
        out=""
        while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done
        cp "$FAKE_TARBALL" "$out"
        """),
    "sha256sum": textwrap.dedent(f"""\
        #!{sys.executable}
        import hashlib, sys
        want, path = sys.stdin.read().split()
        sys.exit(0 if hashlib.sha256(open(path, "rb").read()).hexdigest() == want else 1)
        """),
}


def _tarball(path: pathlib.Path) -> str:
    """A helm-release-shaped tarball holding linux-amd64/helm; returns its sha256."""
    body = b"#!/bin/sh\necho fake-helm\n"
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo("linux-amd64/helm")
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

    def _run(self, sha: str, errexit: bool) -> subprocess.CompletedProcess:
        script = (
            ("set -euo pipefail\n" if errexit else "")
            + f'HELM_VERSION="{self.version}"\nHELM_SHA256_LINUX_AMD64="{sha}"\n'
            + 'HELM_SHA256_LINUX_ARM64="unused"\nHELM_DOWNLOAD_RETRIES=1\n'
            + lift_function("ensure_helm", _CI_ENV.read_text(), _CI_ENV)
            # The pre-record check's own call shape.
            + '\nensure_helm >&2 || echo "ensure_helm failed"\n'
            + 'command -v helm || echo "no helm"\n'
        )
        # No directory that might hold a real helm: the fakes, then the system's.
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_TARBALL": str(self.tarball), "HOME": str(self.tmp)}
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)

    def test_a_bad_checksum_leaves_no_helm_anywhere(self):
        for errexit in (True, False):
            with self.subTest(errexit=errexit):
                result = self._run("0" * 64, errexit)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("ensure_helm failed", result.stdout)
                self.assertIn("no helm", result.stdout)
                self.assertIn("failed its checksum", result.stderr)
                self.assertFalse(self.cache.exists(), "the unverified download was left in the cache")

    def test_a_matching_checksum_is_unpacked_and_used(self):
        result = self._run(self.sha, errexit=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ensure_helm failed", result.stdout)
        self.assertIn(str(self.cache / "helm"), result.stdout)
        self.assertFalse((self.cache / "helm.tar.gz").exists())


if __name__ == "__main__":
    unittest.main()
