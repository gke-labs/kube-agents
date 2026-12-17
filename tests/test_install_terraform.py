"""hack/install-terraform.sh: the CI Terraform installer.

Its version must equal the `terraform_version` the workflows pin, so a pin
bump that reads the workflows moves both. The install path runs offline
against a stand-in curl on PATH that serves a local archive.
"""

import hashlib
import io
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _lift_shell import lift_constant  # noqa: E402
from test_third_party_download_retry import GITHUB_RELEASE_RETRY_FLOOR_SECONDS, curl_retry_seconds  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "hack" / "install-terraform.sh"
_OPENTOFU_SCRIPT = _ROOT / "hack" / "install-opentofu.sh"
_WORKFLOWS = _ROOT / ".github" / "workflows"
_RECONCILE = _ROOT / "hack" / "pool_install_reconcile.py"
# A workflow's literal pin; validate.yml's matrix reference is not one.
_WORKFLOW_PIN_RE = re.compile(r"""^\s*terraform_version:\s*["']?([0-9][^"'\s#]*)["']?\s*(?:#.*)?$""", re.M)
# Seconds any one run of the installer may take.
_TIMEOUT_SECONDS = 60
_FAKE_VERSION_LINE = "Terraform v-fake"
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


def _workflow_pins() -> dict:
    """{workflow file name: the versions it pins} for the workflows that pin one."""
    pins = {}
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        found = set(_WORKFLOW_PIN_RE.findall(path.read_text()))
        if found:
            pins[path.name] = found
    return pins


def _archive() -> bytes:
    """A release-shaped .zip holding a `terraform` that prints a version line."""
    body = f"#!/bin/sh\necho '{_FAKE_VERSION_LINE}'\n".encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("LICENSE.txt", "license\n")
        info = zipfile.ZipInfo("terraform")
        info.external_attr = 0o755 << 16
        archive.writestr(info, body)
    return buf.getvalue()


class PinsMatchTheWorkflows(unittest.TestCase):
    def test_version_equals_the_workflows_terraform_version(self):
        version = _script_value("TERRAFORM_VERSION", _SCRIPT.read_text())
        pins = _workflow_pins()
        self.assertTrue(pins, "no workflow pins terraform_version any more")
        for name, found in pins.items():
            with self.subTest(workflow=name):
                self.assertEqual(found, {version})

    def test_a_pin_is_read_in_any_yaml_form_and_a_matrix_reference_is_not(self):
        text = "\n".join([
            '  terraform_version: "1.1.0"',
            "  terraform_version: 1.2.0",
            "  terraform_version: '1.3.0'",
            '  terraform_version: "1.4.0" # bump',
            "  terraform_version: 1.5.0  # bump",
            "  terraform_version: ${{ matrix.terraform }}",
            "",
        ])
        self.assertEqual(_WORKFLOW_PIN_RE.findall(text), ["1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"])

    def test_the_script_follows_the_opentofu_installer(self):
        """The same download bounds as the installer it is modelled on."""
        ours, theirs = _SCRIPT.read_text(), _OPENTOFU_SCRIPT.read_text()
        for constant in ("DOWNLOAD_RETRIES", "CONNECT_TIMEOUT_SECONDS", "DOWNLOAD_TIMEOUT_SECONDS", "STALL_BYTES_PER_SECOND", "STALL_SECONDS", "RETRY_MAX_TIME_SECONDS", "BINARY_MODE"):
            with self.subTest(constant=constant):
                self.assertEqual(_script_value(constant, ours), lift_constant(constant, theirs, _OPENTOFU_SCRIPT).split("=", 1)[1].strip().strip('"'))

    def test_the_reconcile_runs_the_binary_this_installs_by_default(self):
        text = _RECONCILE.read_text()
        self.assertIn('BINARY_TERRAFORM = "%s"' % _script_value("BINARY_NAME", _SCRIPT.read_text()), text)
        self.assertIn("DEFAULT_BINARY = BINARY_TERRAFORM", text)


class InstallRuns(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "curl").write_text(_FAKE_CURL)
        (self.bin / "curl").chmod(0o755)
        self.fixture = self.tmp / "fixture.zip"
        self.fixture.write_bytes(_archive())
        self.calls = self.tmp / "calls"
        self.calls.touch()
        self.install_dir = self.tmp / "install"
        self.text = _SCRIPT.read_text()
        self.retries = _script_value("DOWNLOAD_RETRIES", self.text)

    def _run(self, script: pathlib.Path = _SCRIPT, fail: bool = False, arch: str = "x86_64", path: str = ""):
        env = {
            **os.environ,
            "PATH": path or f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_CURL_CALLS": str(self.calls),
            "FAKE_CURL_FIXTURE": str(self.fixture),
            "FAKE_CURL_FAIL": "1" if fail else "",
            "TERRAFORM_INSTALL_DIR": str(self.install_dir),
            "TERRAFORM_OS": "Linux",
            "TERRAFORM_ARCH": arch,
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
        pinned = _script_value("TERRAFORM_SHA256_LINUX_AMD64", self.text)
        copy = self.tmp / "install-terraform.sh"
        copy.write_text(self.text.replace(pinned, digest))
        return copy

    def _calls(self) -> list[str]:
        return self.calls.read_text().splitlines()

    def test_the_archive_is_unpacked_without_unzip(self):
        self.assertIn('python3 -m zipfile -e "${work}/${archive}" "$work"', self.text)
        code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"\bunzip\b")
        # With no unzip on PATH at all the install still works.
        for name in ("bash", "python3", "mktemp", "rm", "cut", "sha256sum", "mkdir", "install", "uname", "cp", "sh"):
            target = shutil.which(name)
            self.assertIsNotNone(target, name)
            os.symlink(target, self.bin / name)
        result = self._run(self._script_pinned_to_fixture(), path=str(self.bin))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(shutil.which("unzip", path=str(self.bin)))
        self.assertTrue(os.access(self.install_dir / "terraform", os.X_OK))
        self.assertIn(_FAKE_VERSION_LINE, result.stdout)

    def test_installs_the_release_archive_with_retries(self):
        result = self._run(self._script_pinned_to_fixture())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.access(self.install_dir / "terraform", os.X_OK))
        self.assertIn(_FAKE_VERSION_LINE, result.stdout)
        version = _script_value("TERRAFORM_VERSION", self.text)
        want = f"https://releases.hashicorp.com/terraform/{version}/terraform_{version}_linux_amd64.zip"
        (call,) = self._calls()
        self.assertTrue(call.endswith(f" {want}"), call)
        self.assertIn(f"--retry {self.retries} --retry-all-errors", call)
        # The retry window and the stall cut-off bound a stalled CDN.
        self.assertIn("--retry-max-time %s" % _script_value("RETRY_MAX_TIME_SECONDS", self.text), call)
        self.assertIn("--speed-limit %s" % _script_value("STALL_BYTES_PER_SECOND", self.text), call)
        self.assertIn("--speed-time %s" % _script_value("STALL_SECONDS", self.text), call)

    def test_the_arm64_archive_is_checked_against_its_own_pin(self):
        result = self._run(self._script_pinned_to_fixture(), arch="aarch64")
        self.assertEqual(result.returncode, 1)
        self.assertIn("checksum mismatch for terraform_%s_linux_arm64.zip" % _script_value("TERRAFORM_VERSION", self.text), result.stderr)
        self.assertRegex(_script_value("TERRAFORM_SHA256_LINUX_ARM64", self.text), r"^[0-9a-f]{64}$")

    def test_retries_outlast_the_release_cdn_floor(self):
        """curl's backoff for DOWNLOAD_RETRIES meets the image builds' floor."""
        max_time = _script_value("RETRY_MAX_TIME_SECONDS", self.text)
        waited = curl_retry_seconds(f"--retry {self.retries} --retry-all-errors --retry-max-time {max_time}")
        self.assertGreaterEqual(waited, GITHUB_RELEASE_RETRY_FLOOR_SECONDS)

    def test_checksum_mismatch_installs_nothing(self):
        result = self._run()
        self.assertEqual(result.returncode, 1)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertFalse((self.install_dir / "terraform").exists())

    def test_exhausted_retries_install_nothing(self):
        result = self._run(self._script_pinned_to_fixture(), fail=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("curl gave up retrying", result.stderr)
        self.assertEqual(len(self._calls()), 1)
        self.assertFalse((self.install_dir / "terraform").exists())

    def test_unpinned_architecture_downloads_nothing(self):
        result = self._run(arch="riscv64")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no Terraform checksum pinned", result.stderr)
        self.assertEqual(self._calls(), [])


if __name__ == "__main__":
    unittest.main()
