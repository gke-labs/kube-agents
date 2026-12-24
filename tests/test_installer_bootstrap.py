"""Tests for docs/site/install-bootstrap.sh (published at https://kubeagents.dev/install.sh).

Exercises the stamped bootstrapper with stubbed `curl` binaries on PATH and no
network access, including piped stdin execution (`bash -s --`) and both
`sha256sum` and `shasum -a 256` verification paths.

Run:
  python3 -m unittest tests.test_installer_bootstrap -v
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PATH = REPO_ROOT / "docs" / "site" / "install-bootstrap.sh"
DEFAULT_VERSION = "0.61.0"
OTHER_VERSION = "0.60.0"
PRERELEASE_VERSION = "0.60.0-rc.1"
COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"
DEFAULT_REPO = "gke-labs/kube-agents"
FORK_REPO = "contributor-fork/kube-agents"
RAW_HOST = "https://raw.githubusercontent.com"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sample_installer(marker: str = "ok", exit_code: int = 0) -> str:
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'script_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"\n'
        'if [ -n "$script_dir" ] && [ -f "${script_dir}/install.defaults.env" ]; then\n'
        '  source "${script_dir}/install.defaults.env"\n'
        "fi\n"
        'export BOOTSTRAP_TEST_BASH_SOURCE="${BASH_SOURCE[0]:-}"\n'
        "python3 - \"$@\" <<'PY'\n"
        "import json, os, sys\n"
        "record = {\n"
        f"    'marker': {marker!r},\n"
        "    'args': sys.argv[1:],\n"
        "    'image_tag': os.environ.get('IMAGE_TAG'),\n"
        "    'kube_agents_version': os.environ.get('KUBE_AGENTS_VERSION'),\n"
        "    'bash_source': os.environ.get('BOOTSTRAP_TEST_BASH_SOURCE'),\n"
        "    'planted_sourced': os.environ.get('PLANTED_SOURCED'),\n"
        "}\n"
        "path = os.environ['BOOTSTRAP_TEST_RESULT']\n"
        "with open(path, 'w', encoding='utf-8') as fh:\n"
        "    json.dump(record, fh)\n"
        "PY\n"
        f"exit {exit_code}\n"
    )


def _stamp_bootstrap(
    dest: Path,
    version: str = DEFAULT_VERSION,
    sha256: str = "",
    repo: str = DEFAULT_REPO,
) -> Path:
    text = BOOTSTRAP_PATH.read_text(encoding="utf-8")
    text = text.replace('BAKED_RELEASE_VERSION=""', f'BAKED_RELEASE_VERSION="{version}"', 1)
    text = text.replace('BAKED_INSTALLER_SHA256=""', f'BAKED_INSTALLER_SHA256="{sha256}"', 1)
    text = text.replace('BAKED_RELEASE_REPO=""', f'BAKED_RELEASE_REPO="{repo}"', 1)
    dest.write_text(text, encoding="utf-8")
    dest.chmod(0o755)
    return dest


def _install_fake_curl(bin_dir: Path, responses: dict[str, str | None], log_path: Path) -> None:
    """Writes a fake `curl` recording invocations and serving fixed payloads by URL."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    fixture_path = bin_dir / "curl_fixture.json"
    fixture_path.write_text(json.dumps(responses), encoding="utf-8")
    curl_bin = bin_dir / "curl"
    python_exe = shutil.which("python3") or "python3"
    curl_bin.write_text(
        f"#!{python_exe}\n"
        "import json, sys\n"
        f"responses = json.loads(open({str(fixture_path)!r}, encoding='utf-8').read())\n"
        f"log_path = {str(log_path)!r}\n"
        "args = sys.argv[1:]\n"
        "out_file = None\n"
        "url = None\n"
        "i = 0\n"
        "while i < len(args):\n"
        "    if args[i] == '-o':\n"
        "        out_file = args[i + 1]\n"
        "        i += 2\n"
        "    elif args[i] in ('--proto',):\n"
        "        i += 2\n"
        "    elif args[i].startswith('-'):\n"
        "        i += 1\n"
        "    else:\n"
        "        url = args[i]\n"
        "        i += 1\n"
        "entries = []\n"
        "try:\n"
        "    entries = json.loads(open(log_path, encoding='utf-8').read())\n"
        "except FileNotFoundError:\n"
        "    pass\n"
        "entries.append({'args': args, 'url': url, 'out_file': out_file})\n"
        "open(log_path, 'w', encoding='utf-8').write(json.dumps(entries))\n"
        "if url not in responses or responses[url] is None:\n"
        "    sys.stderr.write(f'curl: (22) HTTP 404 for {url}\\n')\n"
        "    sys.exit(22)\n"
        "body = responses[url]\n"
        "if out_file is None:\n"
        "    sys.stdout.write(body)\n"
        "else:\n"
        "    open(out_file, 'w', encoding='utf-8').write(body)\n",
        encoding="utf-8",
    )
    curl_bin.chmod(0o755)


def _symlink_commands(bin_dir: Path, names: tuple[str, ...]) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        target = shutil.which(name)
        if target is None:
            raise AssertionError(f"required test command {name!r} not found on PATH")
        link = bin_dir / name
        if not link.exists():
            link.symlink_to(target)


class InstallerBootstrapTest(unittest.TestCase):
    def _run_bootstrap(
        self,
        tmp_path: Path,
        script_path: Path,
        *,
        responses: dict[str, str | None] | None = None,
        args: tuple[str, ...] = (),
        extra_env: dict[str, str] | None = None,
        piped: bool = False,
        override_path: Path | None = None,
        tmpdir: str | None = None,
        cwd: Path | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[dict], dict | None]:
        bin_dir = override_path if override_path is not None else tmp_path / "bin"
        log_path = tmp_path / "curl_log.json"
        if log_path.exists():
            log_path.unlink()
        result_path = tmp_path / "result.json"
        if result_path.exists():
            result_path.unlink()
        _install_fake_curl(bin_dir, responses or {}, log_path)

        work_tmp = tmp_path / "worktmp"
        work_tmp.mkdir(exist_ok=True)
        env = {
            "PATH": str(bin_dir) if override_path is not None else f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "TMPDIR": tmpdir if tmpdir is not None else str(work_tmp),
            "BOOTSTRAP_TEST_RESULT": str(result_path),
            "HOME": str(tmp_path),
        }
        if extra_env:
            env.update(extra_env)

        bash_bin = shutil.which("bash") or "bash"
        if piped:
            cmd = [bash_bin, "-s", "--", *args] if args else [bash_bin]
            proc = subprocess.run(
                cmd,
                input=script_path.read_text(encoding="utf-8"),
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
            )
        else:
            proc = subprocess.run(
                [bash_bin, str(script_path), *args],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
            )

        calls = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
        result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else None
        return proc, calls, result

    def test_tracked_bootstrap_is_unstamped_and_valid_syntax(self) -> None:
        text = BOOTSTRAP_PATH.read_text(encoding="utf-8")
        self.assertIn('BAKED_RELEASE_VERSION=""\n', text)
        self.assertIn('BAKED_INSTALLER_SHA256=""\n', text)
        self.assertIn('BAKED_RELEASE_REPO=""\n', text)
        proc = subprocess.run(["bash", "-n", str(BOOTSTRAP_PATH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_default_fetches_baked_ga_tag_verifies_sha_and_forwards_args_when_piped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            payload = _sample_installer(marker="ga-default")
            expected_url = f"{RAW_HOST}/{DEFAULT_REPO}/refs/tags/{DEFAULT_VERSION}/install.sh"
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256(payload))

            proc, calls, result = self._run_bootstrap(
                tmp_path,
                script,
                responses={expected_url: payload},
                args=("--non-interactive", "--gcp-project-id", "my project", ""),
                piped=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn(f"Fetching kube-agents {DEFAULT_VERSION} (latest GA release)", proc.stderr)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["url"], expected_url)
            self.assertIn("--proto", calls[0]["args"])
            self.assertIn("=https", calls[0]["args"])
            self.assertIn("--tlsv1.2", calls[0]["args"])
            self.assertIsNotNone(result)
            self.assertEqual(result["marker"], "ga-default")
            self.assertEqual(result["args"], ["--non-interactive", "--gcp-project-id", "my project", ""])
            self.assertIsNone(result["image_tag"])
            self.assertEqual(result["bash_source"], "")
            self.assertIsNone(result["planted_sourced"])
            self.assertEqual(list((tmp_path / "worktmp").iterdir()), [])

    def test_planted_sibling_in_tmpdir_is_not_sourced_and_unusual_tmpdir_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            payload = _sample_installer(marker="isolated")
            expected_url = f"{RAW_HOST}/{DEFAULT_REPO}/refs/tags/{DEFAULT_VERSION}/install.sh"
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256(payload))

            for dirname, suffix, relative in (
                ("dir with spaces", "/", False),
                ("-leading-dash", "", True),
            ):
                with self.subTest(dirname=dirname, relative=relative):
                    custom_tmp = tmp_path / dirname
                    custom_tmp.mkdir()
                    planted = custom_tmp / "install.defaults.env"
                    planted.write_text("export PLANTED_SOURCED=yes\n", encoding="utf-8")
                    tmpdir_val = f"{dirname}{suffix}" if relative else f"{custom_tmp}{suffix}"
                    run_cwd = tmp_path if relative else None
                    proc, calls, result = self._run_bootstrap(
                        tmp_path,
                        script,
                        responses={expected_url: payload},
                        tmpdir=tmpdir_val,
                        cwd=run_cwd,
                        piped=True,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self.assertEqual(result["bash_source"], "")
                    self.assertIsNone(result["planted_sourced"])
                    # Download lands inside a private subdirectory of TMPDIR, not directly in TMPDIR.
                    raw_out = calls[0]["out_file"]
                    if relative:
                        self.assertTrue(raw_out.startswith(f"{dirname}/"), msg=raw_out)
                        out_path = tmp_path / raw_out
                    else:
                        out_path = Path(raw_out)
                    self.assertNotEqual(out_path.parent, custom_tmp)
                    self.assertEqual(out_path.parent.parent, custom_tmp)
                    self.assertEqual(list(custom_tmp.iterdir()), [planted])

    def test_default_with_zero_args_and_propagates_nonzero_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            payload = _sample_installer(marker="fail-rc", exit_code=17)
            expected_url = f"{RAW_HOST}/{DEFAULT_REPO}/refs/tags/{DEFAULT_VERSION}/install.sh"
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256(payload))

            proc, _, result = self._run_bootstrap(
                tmp_path,
                script,
                responses={expected_url: payload},
                piped=True,
            )
            self.assertEqual(proc.returncode, 17, msg=proc.stderr)
            self.assertEqual(result["args"], [])
            self.assertEqual(list((tmp_path / "worktmp").iterdir()), [])

    def test_version_override_fetches_requested_tag_and_prerelease_without_baked_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            default_payload = _sample_installer(marker="default")
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256(default_payload))

            for tag in (OTHER_VERSION, PRERELEASE_VERSION):
                with self.subTest(tag=tag):
                    override_payload = _sample_installer(marker=f"tag-{tag}")
                    url = f"{RAW_HOST}/{DEFAULT_REPO}/refs/tags/{tag}/install.sh"
                    proc, calls, result = self._run_bootstrap(
                        tmp_path,
                        script,
                        responses={url: override_payload},
                        extra_env={"KUBE_AGENTS_VERSION": tag},
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self.assertIn(f"Fetching kube-agents {tag} (KUBE_AGENTS_VERSION)", proc.stderr)
                    self.assertEqual([c["url"] for c in calls], [url])
                    self.assertEqual(result["marker"], f"tag-{tag}")
                    self.assertIsNone(result["image_tag"])

    def test_commit_sha_override_fetches_sha_path_and_exports_image_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256("other"))
            sha_payload = _sample_installer(marker="sha-run")
            url = f"{RAW_HOST}/{DEFAULT_REPO}/{COMMIT_SHA}/install.sh"

            proc, calls, result = self._run_bootstrap(
                tmp_path,
                script,
                responses={url: sha_payload},
                extra_env={"KUBE_AGENTS_VERSION": COMMIT_SHA},
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual([c["url"] for c in calls], [url])
            self.assertEqual(result["marker"], "sha-run")
            self.assertEqual(result["image_tag"], COMMIT_SHA)

    def test_matching_version_and_image_tag_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256("x"))
            for ref, ref_path in ((OTHER_VERSION, f"refs/tags/{OTHER_VERSION}"), (COMMIT_SHA, COMMIT_SHA)):
                with self.subTest(ref=ref):
                    url = f"{RAW_HOST}/{DEFAULT_REPO}/{ref_path}/install.sh"
                    proc, calls, result = self._run_bootstrap(
                        tmp_path,
                        script,
                        responses={url: _sample_installer(marker=ref)},
                        extra_env={"KUBE_AGENTS_VERSION": ref, "IMAGE_TAG": ref},
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self.assertEqual([c["url"] for c in calls], [url])
                    self.assertEqual(result["image_tag"], ref)

    def test_disagreeing_version_and_image_tag_fails_without_curl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256("x"))

            proc, calls, result = self._run_bootstrap(
                tmp_path,
                script,
                extra_env={"KUBE_AGENTS_VERSION": OTHER_VERSION, "IMAGE_TAG": DEFAULT_VERSION},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("disagree", proc.stderr)
            self.assertEqual(calls, [])
            self.assertIsNone(result)

    def test_invalid_or_mutable_versions_fail_without_curl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256("x"))

            cases = (
                ("latest", "mutable ref"),
                ("main", "mutable ref"),
                ("master", "mutable ref"),
                ("HEAD", "mutable ref"),
                (f"v{OTHER_VERSION}", f"use '{OTHER_VERSION}'"),
                ("0.60.0/evil", "invalid KUBE_AGENTS_VERSION"),
                ("0.60.0..1", "invalid KUBE_AGENTS_VERSION"),
                ("../main", "invalid KUBE_AGENTS_VERSION"),
                ("not-a-version", "invalid KUBE_AGENTS_VERSION"),
                ("0.60.0 ", "invalid KUBE_AGENTS_VERSION"),
                (f"{OTHER_VERSION}\n", "invalid KUBE_AGENTS_VERSION"),
                (f"v{OTHER_VERSION}/evil", "invalid KUBE_AGENTS_VERSION"),
            )
            for bad_ref, expected_msg in cases:
                with self.subTest(ref=bad_ref):
                    proc, calls, result = self._run_bootstrap(
                        tmp_path,
                        script,
                        extra_env={"KUBE_AGENTS_VERSION": bad_ref},
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn(expected_msg, proc.stderr)
                    if bad_ref == f"v{OTHER_VERSION}/evil":
                        self.assertNotIn("no leading 'v'", proc.stderr)
                    self.assertEqual(calls, [])
                    self.assertIsNone(result)

    def test_sha_mismatch_aborts_without_executing_for_default_and_matching_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            good_payload = _sample_installer(marker="good")
            tampered_payload = _sample_installer(marker="tampered")
            url = f"{RAW_HOST}/{DEFAULT_REPO}/refs/tags/{DEFAULT_VERSION}/install.sh"
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256(good_payload))

            for extra_env in ({}, {"KUBE_AGENTS_VERSION": DEFAULT_VERSION}):
                with self.subTest(extra_env=extra_env):
                    proc, calls, result = self._run_bootstrap(
                        tmp_path,
                        script,
                        responses={url: tampered_payload},
                        extra_env=extra_env,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("SHA-256 mismatch", proc.stderr)
                    self.assertEqual(len(calls), 1)
                    self.assertIsNone(result)
                    self.assertEqual(list((tmp_path / "worktmp").iterdir()), [])

    def test_unstamped_or_malformed_stamps_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            unstamped = _stamp_bootstrap(tmp_path / "unstamped.sh", version="", sha256="")
            proc, calls, _ = self._run_bootstrap(tmp_path, unstamped)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("unstamped", proc.stderr)
            self.assertEqual(calls, [])

            for bad_repo in ("../evil", "a/..", "./foo", "foo/.", "./.", "no-slash", "a/b/c"):
                with self.subTest(repo=bad_repo):
                    bad = _stamp_bootstrap(tmp_path / "bad_repo.sh", sha256=_sha256("x"), repo=bad_repo)
                    proc, calls, _ = self._run_bootstrap(tmp_path, bad)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("invalid stamped repository", proc.stderr)
                    self.assertEqual(calls, [])

            url = f"{RAW_HOST}/{DEFAULT_REPO}/refs/tags/{DEFAULT_VERSION}/install.sh"
            bad_sha = _stamp_bootstrap(tmp_path / "bad_sha.sh", sha256="not-a-digest")
            proc, calls, result = self._run_bootstrap(tmp_path, bad_sha, responses={url: _sample_installer()})
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("stamped SHA-256", proc.stderr)
            self.assertEqual(calls, [])
            self.assertIsNone(result)

    def test_empty_or_failed_download_aborts_and_cleans_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            url = f"{RAW_HOST}/{DEFAULT_REPO}/refs/tags/{DEFAULT_VERSION}/install.sh"
            script = _stamp_bootstrap(tmp_path / "install.sh", sha256=_sha256("expected"))

            proc_empty, _, result_empty = self._run_bootstrap(tmp_path, script, responses={url: ""})
            self.assertNotEqual(proc_empty.returncode, 0)
            self.assertIn("was empty", proc_empty.stderr)
            self.assertIsNone(result_empty)
            self.assertEqual(list((tmp_path / "worktmp").iterdir()), [])

            proc_404, _, result_404 = self._run_bootstrap(tmp_path, script, responses={})
            self.assertNotEqual(proc_404.returncode, 0)
            self.assertIn("failed to download", proc_404.stderr)
            self.assertIn(f"https://github.com/{DEFAULT_REPO}/releases", proc_404.stderr)
            self.assertIsNone(result_404)
            self.assertEqual(list((tmp_path / "worktmp").iterdir()), [])

    def test_fork_repo_and_shasum_fallback_and_missing_hasher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            payload = _sample_installer(marker="fork-ok")
            url = f"{RAW_HOST}/{FORK_REPO}/refs/tags/{DEFAULT_VERSION}/install.sh"
            script = _stamp_bootstrap(
                tmp_path / "install.sh",
                sha256=_sha256(payload),
                repo=FORK_REPO,
            )

            # Minimal PATH without sha256sum, with a fake `shasum -a 256` (macOS path).
            shasum_bin = tmp_path / "shasum_bin"
            _symlink_commands(shasum_bin, ("bash", "mktemp", "rm", "python3"))
            python_exe = shutil.which("python3") or "python3"
            shasum_exe = shasum_bin / "shasum"
            shasum_exe.write_text(
                f"#!{python_exe}\n"
                "import hashlib, sys\n"
                "assert sys.argv[1:] == ['-a', '256'], sys.argv[1:]\n"
                "digest = hashlib.sha256(sys.stdin.buffer.read()).hexdigest()\n"
                "print(f'{digest}  -')\n",
                encoding="utf-8",
            )
            shasum_exe.chmod(0o755)

            proc, calls, result = self._run_bootstrap(
                tmp_path,
                script,
                responses={url: payload},
                override_path=shasum_bin,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual([c["url"] for c in calls], [url])
            self.assertEqual(result["marker"], "fork-ok")

            # Remove shasum as well -> fail closed before invoking curl.
            shasum_exe.unlink()
            proc_no_hash, calls_no_hash, result_no_hash = self._run_bootstrap(
                tmp_path,
                script,
                responses={url: payload},
                override_path=shasum_bin,
            )
            self.assertNotEqual(proc_no_hash.returncode, 0)
            self.assertIn("sha256sum", proc_no_hash.stderr)
            self.assertEqual(calls_no_hash, [])
            self.assertIsNone(result_no_hash)


if __name__ == "__main__":
    unittest.main()
