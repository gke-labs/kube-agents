"""hack/install-opentofu.sh: the CI OpenTofu installer.

Its version and checksums must equal deploy/sandbox/Dockerfile's OPENTOFU_*
ARGs, so a pin bump that reads the Dockerfile moves both. The install path runs
offline against a stand-in curl on PATH that serves a local archive.
"""

import hashlib
import io
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _lift_shell import lift_constant  # noqa: E402
from test_third_party_download_retry import GITHUB_RELEASE_RETRY_FLOOR_SECONDS, curl_retry_seconds  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "hack" / "install-opentofu.sh"
_DOCKERFILE = _ROOT / "deploy" / "sandbox" / "Dockerfile"
_SCALE_NIGHTLY = _ROOT / "hack" / "ci-scale-nightly.sh"
# Seconds any one run of the installer may take.
_TIMEOUT_SECONDS = 60
# The script constant -> the Dockerfile ARG that must hold the same value.
_PINS = {
    "OPENTOFU_VERSION": "OPENTOFU_VERSION",
    "OPENTOFU_SHA256_LINUX_AMD64": "OPENTOFU_SHA256_AMD64",
    "OPENTOFU_SHA256_LINUX_ARM64": "OPENTOFU_SHA256_ARM64",
}
_FAKE_VERSION_LINE = "OpenTofu v-fake"
# A stand-in curl: appends its argv, one line per call, to FAKE_CURL_CALLS;
# exits with curl's "couldn't connect" status when FAKE_CURL_FAIL is set, as
# curl does once its retries are spent; otherwise copies FAKE_CURL_FIXTURE to
# the -o path.
_FAKE_CURL = textwrap.dedent("""\
    #!/usr/bin/env bash
    echo "$*" >>"$FAKE_CURL_CALLS"
    [ -z "${FAKE_CURL_FAIL:-}" ] || exit 7
    out=""
    while [ "$#" -gt 0 ]; do
      if [ "$1" = "-o" ]; then out="$2"; shift; fi
      shift
    done
    cp "$FAKE_CURL_FIXTURE" "$out"
""")


def _script_value(name: str, text: str) -> str:
    line = lift_constant(name, text, _SCRIPT)
    return line.split("=", 1)[1].strip().strip('"')


def _dockerfile_arg(name: str) -> str:
    match = re.search(rf"^ARG {re.escape(name)}=(\S+)$", _DOCKERFILE.read_text(), re.M)
    if match is None:
        raise AssertionError(f"{_DOCKERFILE} no longer declares ARG {name}")
    return match.group(1)


def _archive() -> bytes:
    """A release-shaped .tar.gz holding a `tofu` that prints a version line."""
    body = f"#!/bin/sh\necho '{_FAKE_VERSION_LINE}'\n".encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("tofu")
        info.size = len(body)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


class PinsMatchTheSandboxImage(unittest.TestCase):
    def test_version_and_checksums_equal_the_dockerfile_args(self):
        text = _SCRIPT.read_text()
        for constant, arg in _PINS.items():
            with self.subTest(constant=constant):
                self.assertEqual(_script_value(constant, text), _dockerfile_arg(arg))

    def test_scale_nightly_installs_through_the_script(self):
        text = _SCALE_NIGHTLY.read_text()
        self.assertIn('TOFU_INSTALLER="$REPO/hack/install-opentofu.sh"', text)
        # Run through bash, so a lost executable bit cannot break it, and a failed
        # OpenTofu install is a setup failure (2), not a red run (1).
        self.assertIn('bash "$TOFU_INSTALLER" >/dev/null || exit "$EXIT_SETUP"', text)
        self.assertNotIn("get.opentofu.org", text)


class InstallRuns(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "curl").write_text(_FAKE_CURL)
        (self.bin / "curl").chmod(0o755)
        self.fixture = self.tmp / "fixture.tar.gz"
        self.fixture.write_bytes(_archive())
        self.calls = self.tmp / "calls"
        self.calls.touch()
        self.install_dir = self.tmp / "install"
        self.text = _SCRIPT.read_text()
        self.retries = _script_value("DOWNLOAD_RETRIES", self.text)

    def _run(self, script: pathlib.Path = _SCRIPT, fail: bool = False, arch: str = "x86_64"):
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_CURL_CALLS": str(self.calls),
            "FAKE_CURL_FIXTURE": str(self.fixture),
            "FAKE_CURL_FAIL": "1" if fail else "",
            "OPENTOFU_INSTALL_DIR": str(self.install_dir),
            "OPENTOFU_OS": "Linux",
            "OPENTOFU_ARCH": arch,
        }
        return subprocess.run(
            ["bash", str(script)],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
        )

    def _script_pinned_to_fixture(self) -> pathlib.Path:
        """A copy of the script whose amd64 pin is the fixture's sha256."""
        digest = hashlib.sha256(self.fixture.read_bytes()).hexdigest()
        pinned = _script_value("OPENTOFU_SHA256_LINUX_AMD64", self.text)
        copy = self.tmp / "install-opentofu.sh"
        copy.write_text(self.text.replace(pinned, digest))
        return copy

    def _calls(self) -> list[str]:
        return self.calls.read_text().splitlines()

    def test_installs_the_release_archive_with_retries(self):
        result = self._run(self._script_pinned_to_fixture())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.access(self.install_dir / "tofu", os.X_OK))
        self.assertIn(_FAKE_VERSION_LINE, result.stdout)
        version = _script_value("OPENTOFU_VERSION", self.text)
        want = (
            f"https://github.com/opentofu/opentofu/releases/download/v{version}/tofu_{version}_linux_amd64.tar.gz"
        )
        (call,) = self._calls()
        self.assertTrue(call.endswith(f" {want}"), call)
        self.assertIn(f"--retry {self.retries} --retry-all-errors", call)
        # The retry window and the stall cut-off bound a stalled CDN.
        self.assertIn("--retry-max-time %s" % _script_value("RETRY_MAX_TIME_SECONDS", self.text), call)
        self.assertIn("--speed-limit %s" % _script_value("STALL_BYTES_PER_SECOND", self.text), call)
        self.assertIn("--speed-time %s" % _script_value("STALL_SECONDS", self.text), call)

    def test_retries_outlast_the_release_cdn_floor(self):
        """curl's backoff for DOWNLOAD_RETRIES meets the image builds' floor."""
        max_time = _script_value("RETRY_MAX_TIME_SECONDS", self.text)
        waited = curl_retry_seconds(f"--retry {self.retries} --retry-all-errors --retry-max-time {max_time}")
        self.assertGreaterEqual(waited, GITHUB_RELEASE_RETRY_FLOOR_SECONDS)

    def test_checksum_mismatch_installs_nothing(self):
        result = self._run()
        self.assertEqual(result.returncode, 1)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertFalse((self.install_dir / "tofu").exists())

    def test_exhausted_retries_install_nothing(self):
        result = self._run(self._script_pinned_to_fixture(), fail=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("curl gave up retrying", result.stderr)
        self.assertEqual(len(self._calls()), 1)
        self.assertFalse((self.install_dir / "tofu").exists())

    def test_unpinned_architecture_downloads_nothing(self):
        result = self._run(arch="riscv64")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no OpenTofu checksum pinned", result.stderr)
        self.assertEqual(self._calls(), [])


if __name__ == "__main__":
    unittest.main()
