"""Tests for package_release_bundle.sh verifying offline bundle and archive creation."""

import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile

from tests.testing.common import (
    INVALID_GA_RELEASE_TAGS,
    MOCK_DEFAULT_REGISTRY_PREFIX,
    create_minimal_tools_bin,
    get_isolated_test_env,
)
from tests.testing.release import (
    MOCK_RELEASE_BUNDLE_VERSION,
    MOCK_TARGET_RELEASE_VERSION,
    create_mock_docker_binary,
    create_mock_go_binary,
    create_mock_helm_binary,
    create_mock_syft_binary,
    empty_vex_statements_file,
    link_python3,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_PACKAGE_SCRIPT = _REPO_ROOT / "scripts" / "release" / "package_release_bundle.sh"


class PackageReleaseBundleTest(unittest.TestCase):
    def _run_script(self, args, env=None, bin_dir=None):
        env = {"VEX_STATEMENTS_FILE": empty_vex_statements_file(self), **(env or {})}
        full_env = get_isolated_test_env(overrides=env, bin_dir=bin_dir)
        return subprocess.run(
            ["bash", str(_PACKAGE_SCRIPT), *args],
            capture_output=True,
            text=True,
            env=full_env,
            cwd=str(_REPO_ROOT),
        )

    def test_missing_tag_fails(self):
        proc = self._run_script([])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("TAG_NAME must be specified", proc.stderr)

    def test_invalid_semver_fails(self):
        for bad_tag in INVALID_GA_RELEASE_TAGS:
            with self.subTest(bad_tag=bad_tag):
                proc = self._run_script([bad_tag])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("not a valid pure numeric SemVer", proc.stderr)

    def test_tar_missing_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = create_minimal_tools_bin(temp_dir, exclude=("tar",))
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_VERSION],
                env={"PATH": str(bin_dir)},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("'tar' CLI is required", proc.stderr)

    def test_zip_missing_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = create_minimal_tools_bin(temp_dir, exclude=("zip",))
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_VERSION],
                env={"PATH": str(bin_dir)},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("'zip' CLI is required", proc.stderr)

    def test_helm_missing_in_ci_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = create_minimal_tools_bin(temp_dir, exclude=("helm",))
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_VERSION],
                env={"CI": "true", "PATH": str(bin_dir)},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("'helm' CLI is mandatory in CI", proc.stderr)

    def test_unresolvable_commit_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
            proc = self._run_script(
                ["99.99.99"],
                env={"PATH": str(bin_dir), "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Cannot resolve valid Git commit for release tag '99.99.99'", proc.stderr)

    def test_invalid_target_commit_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_VERSION],
                env={
                    "TARGET_COMMIT": "not-a-valid-commit-hash",
                    "PATH": str(bin_dir),
                    "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
                },
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Explicit TARGET_COMMIT 'not-a-valid-commit-hash' is not a valid commit", proc.stderr)

    _VEX_STATEMENTS = {
        "statements": [
            {
                "vulnerability": "CVE-2026-33333",
                "images": ["k8s-operator"],
                "status": "affected",
                "action_statement": "No upstream fix exists.",
                "assessed": "2026-12-01",
                "applies_from": "0.1.0",
            }
        ]
    }
    _VEX_ASSET = f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.openvex.json"

    def _commit_carrying_statements(self, statements):
        """A commit like HEAD whose statements file holds `statements`, on no branch.

        The release keeps a statement only when the release commit's own copy
        of the file carries it. Built with plumbing and a throwaway index, so
        the working tree, the index and every ref of this checkout stay as
        they are; the commit is unreachable and git prunes it in time.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            env = {**os.environ, "GIT_INDEX_FILE": str(pathlib.Path(temp_dir) / "index")}
            env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com"})
            env.update({"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})

            def git(*args, stdin=None):
                return subprocess.run(
                    ["git", "-C", str(_REPO_ROOT), *args], input=stdin, env=env, check=True, capture_output=True, text=True
                ).stdout.strip()

            git("read-tree", "HEAD")
            blob = git("hash-object", "-w", "--stdin", stdin=json.dumps(statements))
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},scripts/release/openvex_statements.json")
            return git("commit-tree", git("write-tree"), "-p", "HEAD", "-m", "test: a candidate with a statement")

    def _package(self, temp_dir, statements, target_commit, with_docker=True):
        temp_path = pathlib.Path(temp_dir)
        bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
        create_mock_helm_binary(bin_dir)
        create_mock_syft_binary(bin_dir)
        create_mock_go_binary(bin_dir)
        if with_docker:
            create_mock_docker_binary(
                bin_dir,
                image_digests={
                    f"{MOCK_DEFAULT_REGISTRY_PREFIX}/k8s-operator:{MOCK_RELEASE_BUNDLE_VERSION}": "sha256:" + "e" * 64
                },
            )
        source = temp_path / "statements.json"
        source.write_text(statements if isinstance(statements, str) else json.dumps(statements))
        return self._run_script(
            [MOCK_RELEASE_BUNDLE_VERSION],
            env={
                "PATH": str(bin_dir),
                "DIST_DIR": str(temp_path / "dist"),
                "CI": "true",
                "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
                "TARGET_COMMIT": target_commit,
                "VEX_STATEMENTS_FILE": str(source),
            },
        )

    def _head(self):
        return subprocess.check_output(["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()

    def test_openvex_document_is_packaged_and_listed_in_the_checksums(self):
        """checksums.txt lists the document, so the checksum verification covers it beside its own signature."""
        with tempfile.TemporaryDirectory() as temp_dir:
            dist_dir = pathlib.Path(temp_dir) / "dist"
            proc = self._package(temp_dir, self._VEX_STATEMENTS, self._commit_carrying_statements(self._VEX_STATEMENTS))
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

            document = dist_dir / self._VEX_ASSET
            self.assertTrue(document.exists(), "OpenVEX document should exist")
            (statement,) = json.loads(document.read_text())["statements"]
            self.assertEqual(statement["vulnerability"]["name"], "CVE-2026-33333")
            self.assertIn("e" * 64, statement["products"][0]["@id"])
            listed = dict(
                reversed(line.split(maxsplit=1)) for line in (dist_dir / "checksums.txt").read_text().splitlines()
            )
            self.assertEqual(listed.get(self._VEX_ASSET), hashlib.sha256(document.read_bytes()).hexdigest())

    def test_statement_the_packaged_commit_does_not_carry_is_not_packaged(self):
        """The statement is in the checkout's file and not in the file of the commit being released."""
        with tempfile.TemporaryDirectory() as temp_dir:
            candidate = self._commit_carrying_statements({"statements": []})
            proc = self._package(temp_dir, self._VEX_STATEMENTS, candidate)
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertEqual(list((pathlib.Path(temp_dir) / "dist").glob("*.openvex.json")), [])

    def test_second_run_with_no_statement_removes_the_first_runs_document_and_signature(self):
        """Two runs for one version in one folder: the first run's document is not the second run's."""
        with tempfile.TemporaryDirectory() as temp_dir:
            dist_dir = pathlib.Path(temp_dir) / "dist"
            candidate = self._commit_carrying_statements(self._VEX_STATEMENTS)
            first = self._package(temp_dir, self._VEX_STATEMENTS, candidate)
            self.assertEqual(first.returncode, 0, f"STDOUT:\n{first.stdout}\nSTDERR:\n{first.stderr}")
            document = dist_dir / self._VEX_ASSET
            self.assertTrue(document.exists())
            # What the signing step leaves beside it.
            bundle = dist_dir / f"{self._VEX_ASSET}.bundle"
            bundle.write_text("signature of the first run's document")

            second = self._package(temp_dir, {"statements": []}, candidate)
            self.assertEqual(second.returncode, 0, f"STDOUT:\n{second.stdout}\nSTDERR:\n{second.stderr}")
            self.assertFalse(document.exists(), "the first run's document should be removed")
            self.assertFalse(bundle.exists(), "the first run's signature should be removed")
            self.assertNotIn("openvex", (dist_dir / "checksums.txt").read_text())

    def test_rerun_with_the_same_statement_drops_the_signature_of_the_earlier_document(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            dist_dir = pathlib.Path(temp_dir) / "dist"
            candidate = self._commit_carrying_statements(self._VEX_STATEMENTS)
            self.assertEqual(self._package(temp_dir, self._VEX_STATEMENTS, candidate).returncode, 0)
            bundle = dist_dir / f"{self._VEX_ASSET}.bundle"
            bundle.write_text("signature of the first run's document")
            self.assertEqual(self._package(temp_dir, self._VEX_STATEMENTS, candidate).returncode, 0)
            self.assertTrue((dist_dir / self._VEX_ASSET).exists())
            self.assertFalse(bundle.exists(), "the signing step makes the bundle again for the new document")

    def test_failed_openvex_generation_fails_the_bundle(self):
        """A source the generator refuses stops the release step; nothing is promoted."""
        with tempfile.TemporaryDirectory() as temp_dir:
            proc = self._package(temp_dir, '{"statements": [{}]}', self._head(), with_docker=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("ERROR: statements[0]", proc.stderr)
            self.assertFalse((pathlib.Path(temp_dir) / "dist" / "checksums.txt").exists())

    def test_no_openvex_document_is_packaged_when_no_statement_applies(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
            dist_dir = pathlib.Path(temp_dir) / "dist"
            create_mock_helm_binary(bin_dir)
            create_mock_syft_binary(bin_dir)
            create_mock_go_binary(bin_dir)
            head_commit = subprocess.check_output(["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()

            proc = self._run_script(
                [MOCK_RELEASE_BUNDLE_VERSION],
                env={
                    "PATH": str(bin_dir),
                    "DIST_DIR": str(dist_dir),
                    "CI": "true",
                    "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
                    "TARGET_COMMIT": head_commit,
                },
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertEqual(list(dist_dir.glob("*.openvex.json")), [])
            self.assertNotIn("openvex", (dist_dir / "checksums.txt").read_text())

    def test_successful_bundle_packaging(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = pathlib.Path(temp_dir)
            bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
            dist_dir = temp_path / "dist"

            create_mock_helm_binary(bin_dir)
            create_mock_syft_binary(bin_dir)
            create_mock_go_binary(bin_dir)

            head_commit = subprocess.check_output(
                ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True
            ).strip()

            proc = self._run_script(
                [MOCK_RELEASE_BUNDLE_VERSION],
                env={
                    "PATH": str(bin_dir),
                    "DIST_DIR": str(dist_dir),
                    "CI": "true",
                    "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
                    "TARGET_COMMIT": head_commit,
                },
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

            # Verify presence of expected artifacts in dist_dir
            tarball_path = dist_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.tar.gz"
            zip_path = dist_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.zip"
            chart_path = dist_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.tgz"
            spdx_fs = dist_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.spdx.json"
            cdx_fs = dist_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.cdx.json"
            checksums_path = dist_dir / "checksums.txt"

            self.assertTrue(tarball_path.exists(), "Tarball should exist")
            self.assertTrue(zip_path.exists(), "Zip archive should exist")
            self.assertTrue(chart_path.exists(), "Helm chart package should exist")
            self.assertTrue(spdx_fs.exists(), "SPDX SBOM should exist")
            self.assertTrue(cdx_fs.exists(), "CycloneDX SBOM should exist")
            self.assertTrue(checksums_path.exists(), "checksums.txt should exist")

            # Verify contents of unpacked tarball
            unpack_dir = temp_path / "unpacked"
            unpack_dir.mkdir()
            kwargs = {}
            if hasattr(tarfile, "data_filter"):
                kwargs["filter"] = "data"
            with tarfile.open(tarball_path, "r:gz") as tar:
                tar.extractall(unpack_dir, **kwargs)

            bundle_root = unpack_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}"
            self.assertTrue(bundle_root.exists(), "Unpacked bundle directory should exist")

            # Verify marker
            marker_file = bundle_root / ".release-bundle"
            self.assertTrue(marker_file.exists(), ".release-bundle marker should exist")
            marker_content = marker_file.read_text()
            self.assertIn("name=kube-agents", marker_content)
            self.assertIn(f"version={MOCK_RELEASE_BUNDLE_VERSION}", marker_content)
            self.assertIn(f"tag={MOCK_RELEASE_BUNDLE_VERSION}", marker_content)
            self.assertIn(f"commit={head_commit}", marker_content)

            # Verify BAKED_RELEASE_VERSION stamping
            stamped_install = (bundle_root / "install.sh").read_text()
            self.assertIn(f'BAKED_RELEASE_VERSION="{MOCK_RELEASE_BUNDLE_VERSION}"', stamped_install)

            # Verify Helm Chart.yaml stamping in bundle
            chart_yaml = (bundle_root / "charts" / "kube-agents" / "Chart.yaml").read_text()
            self.assertIn(f"version: {MOCK_RELEASE_BUNDLE_VERSION}", chart_yaml)
            self.assertIn(f'appVersion: "{MOCK_RELEASE_BUNDLE_VERSION}"', chart_yaml)

            # Verify Terraform variable stamping in bundle
            stamped_vars = (bundle_root / "terraform" / "examples" / "full-install" / "variables.tf").read_text()
            self.assertIn(f'default     = "{MOCK_RELEASE_BUNDLE_VERSION}"', stamped_vars)

            stamped_tfvars = (bundle_root / "terraform" / "examples" / "full-install" / "terraform.tfvars.example").read_text()
            self.assertIn(f'# image_tag = "{MOCK_RELEASE_BUNDLE_VERSION}"', stamped_tfvars)

            # Verify terraform/ directory exists in bundle and preserves tfvars examples
            self.assertTrue((bundle_root / "terraform").is_dir(), "terraform/ should be in bundle")
            self.assertTrue((bundle_root / "images.json").is_file(), "images.json should be in bundle")
            self.assertTrue((bundle_root / "install.defaults.env").is_file(), "install.defaults.env should be in bundle")
            self.assertTrue((bundle_root / "install.env.example").is_file(), "install.env.example should be in bundle")
            self.assertTrue((bundle_root / "Makefile").is_file(), "Makefile should be in bundle")
            self.assertTrue((bundle_root / "INSTALL.md").is_file(), "INSTALL.md should be in bundle")
            self.assertTrue(
                (bundle_root / "terraform" / "examples" / "full-install" / "terraform.tfvars.example").is_file(),
                "terraform.tfvars.example should be preserved in bundle",
            )
            self.assertTrue(
                (bundle_root / "terraform" / "examples" / "ci-pool-minter" / "terraform.tfvars.example").is_file(),
                "ci-pool-minter terraform.tfvars.example should be preserved in bundle",
            )
            self.assertFalse(
                (bundle_root / "terraform" / "examples" / "full-install" / "terraform.tfvars").exists(),
                "terraform.tfvars should be sanitized from bundle",
            )

            # Verify every path dereferenced by install.sh, upgrade.sh, and uninstall.sh
            # that exists in the committed repository is present in the release bundle.
            installer_files = ["install.sh", "upgrade.sh", "uninstall.sh"]
            path_pattern = re.compile(r"\$\{(?:repo_dir|script_dir)\}/([a-zA-Z0-9_./-]+)")
            dereferenced_paths = set()
            for fname in installer_files:
                content = (_REPO_ROOT / fname).read_text()
                for match in path_pattern.finditer(content):
                    dereferenced_paths.add(match.group(1).rstrip("\"'"))

            for rel_path in sorted(dereferenced_paths):
                # Only verify files/dirs tracked in the Git commit (skip dynamic runtime state files like vars.sh or install.env)
                is_committed = (
                    subprocess.run(
                        ["git", "-C", str(_REPO_ROOT), "cat-file", "-e", f"{head_commit}:{rel_path}"],
                        capture_output=True,
                    ).returncode
                    == 0
                )
                if is_committed:
                    bundle_item = bundle_root / rel_path
                    self.assertTrue(
                        bundle_item.exists(),
                        f"Installer dereferences '${{repo_dir}}/{rel_path}' which exists in repo commit {head_commit[:7]} but is missing from bundle!",
                    )

            # Verify checksums.txt covers all files and excludes itself
            checksums_content = checksums_path.read_text()
            self.assertIn(tarball_path.name, checksums_content)
            self.assertIn(zip_path.name, checksums_content)
            self.assertIn(chart_path.name, checksums_content)
            self.assertIn(spdx_fs.name, checksums_content)
            # The k8s-api-proxy archives are staged with the bundle, so the checksums cover them.
            proxy_archive = dist_dir / f"k8s-api-proxy_{MOCK_RELEASE_BUNDLE_VERSION}_linux_amd64.tar.gz"
            self.assertTrue(proxy_archive.exists(), f"{proxy_archive.name} missing from {dist_dir}")
            self.assertIn(proxy_archive.name, checksums_content)
            # So are the kube-agents-mcp archives.
            for mcp_archive_name in (
                f"kube-agents-mcp_{MOCK_RELEASE_BUNDLE_VERSION}_darwin_arm64.tar.gz",
                f"kube-agents-mcp_{MOCK_RELEASE_BUNDLE_VERSION}_linux_amd64.tar.gz",
            ):
                self.assertTrue((dist_dir / mcp_archive_name).exists(), f"{mcp_archive_name} missing from {dist_dir}")
                self.assertIn(mcp_archive_name, checksums_content)
            self.assertNotIn("checksums.txt", checksums_content)

    def test_failed_kube_agents_mcp_build_is_left_out_of_the_checksums(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = pathlib.Path(temp_dir)
            bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
            dist_dir = temp_path / "dist"

            create_mock_helm_binary(bin_dir)
            create_mock_syft_binary(bin_dir)
            create_mock_go_binary(bin_dir, fail_build_matching="linux/arm64*./cmd/kube-agents-mcp*")

            head_commit = subprocess.check_output(
                ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True
            ).strip()

            proc = self._run_script(
                [MOCK_RELEASE_BUNDLE_VERSION],
                env={
                    "PATH": str(bin_dir),
                    "DIST_DIR": str(dist_dir),
                    "CI": "true",
                    "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
                    "TARGET_COMMIT": head_commit,
                },
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("::warning::kube-agents-mcp", proc.stdout)
            checksums_content = (dist_dir / "checksums.txt").read_text()
            self.assertNotIn("kube-agents-mcp", checksums_content)
            self.assertEqual(list(dist_dir.glob("kube-agents-mcp_*")), [])
            self.assertIn(f"k8s-api-proxy_{MOCK_RELEASE_BUNDLE_VERSION}_linux_amd64.tar.gz", checksums_content)

    def test_idempotent_rerun(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = pathlib.Path(temp_dir)
            bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
            dist_dir = temp_path / "dist"

            create_mock_helm_binary(bin_dir)
            create_mock_syft_binary(bin_dir)
            create_mock_go_binary(bin_dir)

            head_commit = subprocess.check_output(
                ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True
            ).strip()

            env = {
                "PATH": str(bin_dir),
                "DIST_DIR": str(dist_dir),
                "CI": "true",
                "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
                "TARGET_COMMIT": head_commit,
            }

            proc1 = self._run_script([MOCK_RELEASE_BUNDLE_VERSION], env=env)
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            chk1 = (dist_dir / "checksums.txt").read_text()

            proc2 = self._run_script([MOCK_RELEASE_BUNDLE_VERSION], env=env)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            chk2 = (dist_dir / "checksums.txt").read_text()

            files1 = [line.split()[-1] for line in chk1.strip().splitlines()]
            files2 = [line.split()[-1] for line in chk2.strip().splitlines()]
            self.assertEqual(files1, files2, "Reruns should cover identical set of release artifacts")
            self.assertFalse((dist_dir / "checksums.tmp").exists(), "No temporary files should be left")

    def test_bundle_staged_from_commit_excludes_untracked_and_ignored_working_tree_files(self):
        """Verifies release bundle extracts strictly from git commit tree and ignores untracked files."""
        untracked_root_file = _REPO_ROOT / "test_untracked_leak.tmp"
        untracked_tf_file = _REPO_ROOT / "terraform" / "test_lifecycle_override.tf"

        def _cleanup():
            if untracked_root_file.exists():
                untracked_root_file.unlink()
            if untracked_tf_file.exists():
                untracked_tf_file.unlink()

        self.addCleanup(_cleanup)

        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                untracked_root_file.write_text("LEAK")
                untracked_tf_file.write_text("LEAK")

                temp_path = pathlib.Path(temp_dir)
                bin_dir = link_python3(create_minimal_tools_bin(temp_dir))
                dist_dir = temp_path / "dist"
                create_mock_helm_binary(bin_dir)
                create_mock_syft_binary(bin_dir)
                create_mock_go_binary(bin_dir)

                head_commit = subprocess.check_output(
                    ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True
                ).strip()

                proc = self._run_script(
                    [MOCK_RELEASE_BUNDLE_VERSION],
                    env={
                        "PATH": str(bin_dir),
                        "DIST_DIR": str(dist_dir),
                        "CI": "true",
                        "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
                        "TARGET_COMMIT": head_commit,
                    },
                )
                self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

                tarball_path = dist_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.tar.gz"
                unpack_dir = temp_path / "unpacked"
                unpack_dir.mkdir()
                kwargs = {}
                if hasattr(tarfile, "data_filter"):
                    kwargs["filter"] = "data"
                with tarfile.open(tarball_path, "r:gz") as tar:
                    tar.extractall(unpack_dir, **kwargs)

                bundle_root = unpack_dir / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}"
                self.assertFalse((bundle_root / "test_untracked_leak.tmp").exists(), "Untracked file must NOT be in bundle")
                self.assertFalse((bundle_root / "terraform" / "test_lifecycle_override.tf").exists(), "Override must NOT be in bundle")
                self.assertTrue((bundle_root / "install.sh").exists(), "Tracked install.sh must be in bundle")
            finally:
                _cleanup()

    def test_packager_script_uses_bash_32_guarded_array_syntax(self):
        """Verifies package_release_bundle.sh uses ${archive_paths[@]+"${archive_paths[@]}"} for macOS bash 3.2 safety."""
        content = _PACKAGE_SCRIPT.read_text()
        self.assertIn('${archive_paths[@]+"${archive_paths[@]}"}', content)


_LIST_ASSET = "validated-capabilities.json"
_PUBLISH_BUILDS = "kube-agents-evals-nightly-logs/logs/ci-kube-agents-validated-capabilities-publish"
_PUBLISHED_LIST = {"schema": 1, "release": "0.2.0", "commit": "6" * 40, "graded_release": "0.2.0", "cases": ["b", "a"]}


def _write_fake_gcloud(bin_dir, bucket_root, log):
    """gcloud storage ls/cp over a local directory standing in for gs://: no real bucket is read."""
    script = pathlib.Path(bin_dir) / "gcloud"
    script.write_text(
        f"""#!{shutil.which("python3")}
import pathlib, shutil, sys
root = pathlib.Path({str(bucket_root)!r})
with open({str(log)!r}, "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
verb, args = sys.argv[2], sys.argv[3:]
local = lambda url: root / url[len("gs://") :].rstrip("/")
if verb == "ls":
    path = local(args[0])
    if not path.is_dir() or not any(path.iterdir()):
        sys.exit("ERROR: One or more URLs matched no objects")
    for child in sorted(path.iterdir()):
        print(args[0].rstrip("/") + "/" + child.name + ("/" if child.is_dir() else ""))
elif verb == "cp":
    source = local(args[0])
    if not source.is_file():
        sys.exit("ERROR: One or more URLs matched no objects")
    shutil.copy(source, pathlib.Path(args[1]) / source.name)
else:
    sys.exit(f"fake gcloud: unexpected {{sys.argv[1:]}}")
"""
    )
    script.chmod(0o755)


# A commit id the checkout need not hold, for the release tag to name.
_UNPACKAGED_COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _write_tag_resolving_git(bin_dir, version, commit):
    """git as it is, except that refs/tags/<version> names `commit`: the checkout need hold no such tag."""
    real = pathlib.Path(bin_dir) / "git"
    target = os.path.realpath(real)
    real.unlink()
    real.write_text(
        f"""#!/bin/sh
if [ "$1" = "rev-parse" ] && [ "$2" = "--verify" ] && [ "$3" = "refs/tags/{version}^{{commit}}" ]; then
  echo "{commit}"
  exit 0
fi
exec "{target}" "$@"
"""
    )
    real.chmod(0o755)


class CarryValidatedListTest(unittest.TestCase):
    """The release carries the newest list the publish periodic wrote, and is never blocked by it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.dist = self.root / "dist"
        self.bucket = self.root / "bucket"
        self.bucket.mkdir()
        self.gcloud_log = self.root / "gcloud.log"
        self.head = subprocess.check_output(["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()
        # The tag names another commit than the one packaged, so the list's commit shows which was used.
        # A made-up one: CI's checkout has depth 1, so HEAD has no parent to name.
        self.tagged = _UNPACKAGED_COMMIT
        self.bin_dir = link_python3(create_minimal_tools_bin(self.root))
        create_mock_helm_binary(self.bin_dir)
        create_mock_syft_binary(self.bin_dir)
        create_mock_go_binary(self.bin_dir)
        _write_fake_gcloud(self.bin_dir, self.bucket, self.gcloud_log)
        _write_tag_resolving_git(self.bin_dir, MOCK_RELEASE_BUNDLE_VERSION, self.tagged)

    def publish_build(self, build, listed=_PUBLISHED_LIST, result="SUCCESS"):
        build_dir = self.bucket / _PUBLISH_BUILDS / str(build)
        (build_dir / "artifacts").mkdir(parents=True)
        (build_dir / "finished.json").write_text(json.dumps({"result": result}))
        if listed is not None:
            (build_dir / "artifacts" / _LIST_ASSET).write_text(json.dumps(listed))

    def package(self):
        env = {
            "VEX_STATEMENTS_FILE": empty_vex_statements_file(self),
            "PATH": str(self.bin_dir),
            "DIST_DIR": str(self.dist),
            "CI": "true",
            "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
            "TARGET_COMMIT": self.head,
        }
        proc = subprocess.run(
            ["bash", str(_PACKAGE_SCRIPT), MOCK_RELEASE_BUNDLE_VERSION],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(overrides=env),
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return proc

    def checksummed(self):
        lines = (self.dist / "checksums.txt").read_text().splitlines()
        return dict(reversed(line.split(maxsplit=1)) for line in lines)

    def test_the_carried_list_is_packaged_restamped_and_listed_in_the_checksums(self):
        self.publish_build(7)
        proc = self.package()
        listed = self.dist / _LIST_ASSET
        self.assertEqual(
            json.loads(listed.read_text()),
            {"schema": 1, "release": MOCK_RELEASE_BUNDLE_VERSION, "commit": self.tagged, "graded_release": "0.2.0", "cases": ["a", "b"]},
        )
        self.assertEqual(self.checksummed().get(_LIST_ASSET), hashlib.sha256(listed.read_bytes()).hexdigest())
        self.assertNotIn("::warning::", proc.stdout + proc.stderr)
        self.assertIn(f"gs://{_PUBLISH_BUILDS}/", self.gcloud_log.read_text())

    def test_no_list_to_carry_ships_the_release_with_a_warning_and_no_list(self):
        for builds in ({}, {7: "FAILURE"}):
            with self.subTest(builds=builds):
                shutil.rmtree(self.bucket)
                self.bucket.mkdir()
                for build, result in builds.items():
                    self.publish_build(build, result=result)
                proc = self.package()
                self.assertIn(f"::warning::No Validated Capabilities list carried into {MOCK_RELEASE_BUNDLE_VERSION}", proc.stdout)
                self.assertFalse((self.dist / _LIST_ASSET).exists())
                self.assertNotIn(_LIST_ASSET, self.checksummed())
                self.assertTrue((self.dist / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}.tar.gz").exists())

    def test_a_malformed_published_list_ships_the_release_with_a_warning_and_no_list(self):
        self.publish_build(7, {**_PUBLISHED_LIST, "graded_release": "0.1.0"})
        proc = self.package()
        self.assertIn("::warning::", proc.stdout)
        self.assertFalse((self.dist / _LIST_ASSET).exists())

    def test_an_unreachable_bucket_ships_the_release_with_a_warning_and_no_list(self):
        (self.bin_dir / "gcloud").unlink()
        proc = self.package()
        self.assertIn("::warning::", proc.stdout)
        self.assertFalse((self.dist / _LIST_ASSET).exists())

    def test_a_list_an_earlier_run_left_is_removed_when_none_is_carried(self):
        self.publish_build(7)
        self.package()
        self.assertTrue((self.dist / _LIST_ASSET).exists())
        shutil.rmtree(self.bucket / _PUBLISH_BUILDS)
        self.package()
        self.assertFalse((self.dist / _LIST_ASSET).exists(), "the earlier run's list should be removed")
        self.assertNotIn(_LIST_ASSET, self.checksummed())

    def test_a_run_failing_after_the_carry_leaves_the_earlier_runs_list_in_place(self):
        self.publish_build(7)
        self.package()
        earlier = (self.dist / _LIST_ASSET).read_bytes()
        create_mock_go_binary(self.bin_dir, fail_build=True)
        env = {
            "VEX_STATEMENTS_FILE": empty_vex_statements_file(self),
            "PATH": str(self.bin_dir),
            "DIST_DIR": str(self.dist),
            "CI": "true",
            "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
            "TARGET_COMMIT": self.head,
        }
        proc = subprocess.run(
            ["bash", str(_PACKAGE_SCRIPT), MOCK_RELEASE_BUNDLE_VERSION],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(overrides=env),
            cwd=str(_REPO_ROOT),
        )
        self.assertNotEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        listed = self.dist / _LIST_ASSET
        self.assertTrue(listed.exists(), "a run that failed before promotion removed the earlier run's list")
        self.assertEqual(listed.read_bytes(), earlier)


if __name__ == "__main__":
    unittest.main()
