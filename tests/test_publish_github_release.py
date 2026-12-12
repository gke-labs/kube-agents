"""Unit tests for scripts/release/publish_github_release.sh.

Tests argument validation, pure numeric SemVer enforcement, commit SHA resolution,
missing CLI handling in CI vs local environments, idempotent skip, and GitHub release creation.
"""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

from tests.testing.common import (
    create_minimal_tools_bin,
    create_mock_git_repo,
    get_isolated_test_env,
)
from tests.testing.release import (
    INVALID_GA_RELEASE_TAGS,
    MOCK_GH_TOKEN,
    MOCK_NONEXISTENT_TAG,
    MOCK_TARGET_RELEASE_TAG,
    create_mock_gh_binary,
    create_mock_git_binary,
    empty_vex_statements_file,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_PUBLISH_GITHUB_RELEASE_SH = _REPO_ROOT / "scripts" / "release" / "publish_github_release.sh"

MOCK_VEX_STATEMENTS_PATH = "scripts/release/openvex_statements.json"
MOCK_VEX_STATEMENT = {
    "vulnerability": "CVE-2026-22222",
    "images": ["platform-agent"],
    "status": "affected",
    "action_statement": "No upstream fix exists.",
    "assessed": "2026-12-01",
    "applies_from": "0.1.0",
}


class PublishGithubReleaseScriptTest(unittest.TestCase):
    def _run_script(self, args, env=None, bin_dir=None, cwd=None):
        env = {"VEX_STATEMENTS_FILE": empty_vex_statements_file(self), **(env or {})}
        # A value of None leaves the variable unset, as a release does.
        unset = tuple(key for key, value in env.items() if value is None)
        env = {key: value for key, value in env.items() if value is not None}
        full_env = get_isolated_test_env(overrides=env, bin_dir=bin_dir, absent=unset)
        return subprocess.run(
            ["bash", str(_PUBLISH_GITHUB_RELEASE_SH)] + args,
            capture_output=True,
            text=True,
            env=full_env,
            cwd=cwd or str(_REPO_ROOT),
        )

    def test_missing_arguments(self):
        proc = self._run_script([])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("RELEASE_VERSION is required as first argument or environment variable", proc.stderr)

    def test_invalid_tag_format(self):
        for bad_tag in INVALID_GA_RELEASE_TAGS:
            with self.subTest(bad_tag=bad_tag):
                proc = self._run_script([bad_tag])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("not a valid pure numeric SemVer", proc.stderr)

    def test_missing_gh_cli_in_ci(self):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            bin_dir = create_minimal_tools_bin(temp_dir.name, exclude=("gh",))
            create_mock_git_binary(bin_dir)
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG, "HEAD"],
                env={"CI": "true", "PATH": str(bin_dir)},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("'gh' CLI is mandatory in CI", proc.stderr)
        finally:
            temp_dir.cleanup()

    def test_idempotent_skip_when_release_exists(self):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_git_binary(bin_dir)
            create_mock_gh_binary(bin_dir, existing_releases=[MOCK_TARGET_RELEASE_TAG])

            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG, "HEAD"],
                bin_dir=str(bin_dir),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("already exists", proc.stdout)
            self.assertIn("Idempotent skip", proc.stdout)
        finally:
            temp_dir.cleanup()

    def test_local_dry_run_without_gh_token(self):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_git_binary(bin_dir)
            create_mock_gh_binary(bin_dir)

            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG, "HEAD"],
                bin_dir=str(bin_dir),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("Dry-run: GitHub release", proc.stdout)
            self.assertIn("creation skipped (runs only in CI)", proc.stdout)
        finally:
            temp_dir.cleanup()

    def test_local_dry_run_with_gh_token_set(self):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_git_binary(bin_dir)
            create_mock_gh_binary(bin_dir)

            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG, "HEAD"],
                env={"GH_TOKEN": "mock-token-123"},
                bin_dir=str(bin_dir),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("Dry-run: GitHub release", proc.stdout)
            self.assertIn("creation skipped (runs only in CI)", proc.stdout)
            gh_log = (bin_dir / "gh.log").read_text()
            self.assertNotIn("mock gh: release create", gh_log)
        finally:
            temp_dir.cleanup()

    def test_publish_execution_with_gh_token(self):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_git_binary(bin_dir)
            create_mock_gh_binary(bin_dir)

            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG, "HEAD"],
                env={"CI": "true", "GH_TOKEN": "mock-token-123"},
                bin_dir=str(bin_dir),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("PUBLISHING GITHUB RELEASE", proc.stdout)
            self.assertIn(f"Successfully published GitHub Release '{MOCK_TARGET_RELEASE_TAG}'", proc.stdout)
        finally:
            temp_dir.cleanup()

    def test_publish_execution_with_env_vars(self):
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_git_binary(bin_dir)
            create_mock_gh_binary(bin_dir)

            proc = self._run_script(
                [],
                env={
                    "RELEASE_VERSION": MOCK_TARGET_RELEASE_TAG,
                    "CI": "true",
                    "GH_TOKEN": "mock-token-123",
                },
                bin_dir=str(bin_dir),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("PUBLISHING GITHUB RELEASE", proc.stdout)
            self.assertIn(f"Successfully published GitHub Release '{MOCK_TARGET_RELEASE_TAG}'", proc.stdout)
        finally:
            temp_dir.cleanup()

    def test_publish_with_version_only_resolves_commit_from_git_tag(self):
        """Verifies publish_github_release resolves commit directly from tag when only version is passed."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_gh_binary(bin_dir)

            # Create a tag pointing to a specific commit
            dummy_file = pathlib.Path(repo_dir) / "version.txt"
            dummy_file.write_text("v0.2.0\n")
            git("add", "version.txt")
            git("commit", "-m", "chore: release 0.2.0")
            expected_tag_sha = git("rev-parse", "HEAD").stdout.strip()
            git("tag", MOCK_TARGET_RELEASE_TAG, expected_tag_sha)

            # Run with only the version argument (no commit argument)
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={"CI": "true", "GH_TOKEN": "mock-token-123"},
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("PUBLISHING GITHUB RELEASE", proc.stdout)
            self.assertIn(f"Release Commit:     {expected_tag_sha}", proc.stdout)
            self.assertIn(f"Successfully published GitHub Release '{MOCK_TARGET_RELEASE_TAG}'", proc.stdout)
        finally:
            temp_dir.cleanup()

    def test_publish_fails_if_tag_does_not_exist_and_no_commit_provided(self):
        """Verifies publish_github_release errors clearly if tag does not exist and no HEAD commit exists."""
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            repo_dir = pathlib.Path(temp_dir.name) / "empty_repo"
            repo_dir.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_gh_binary(bin_dir)

            proc = self._run_script(
                [MOCK_NONEXISTENT_TAG],
                env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN},
                bin_dir=str(bin_dir),
                cwd=str(repo_dir),
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(f"Cannot resolve valid Git commit for release tag '{MOCK_NONEXISTENT_TAG}'", proc.stderr)
        finally:
            temp_dir.cleanup()

    def test_publish_fails_if_tag_does_not_exist_even_when_head_commit_present(self):
        """Verifies publish_github_release fails and does NOT fall back to HEAD commit when tag is absent."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            create_mock_gh_binary(bin_dir)

            proc = self._run_script(
                [MOCK_NONEXISTENT_TAG],
                env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN},
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(f"Cannot resolve valid Git commit for release tag '{MOCK_NONEXISTENT_TAG}'", proc.stderr)
        finally:
            temp_dir.cleanup()

    def test_publish_attaches_distribution_artifacts_from_dist_dir(self):
        """Verifies publish_github_release finds and attaches all files from DIST_DIR to gh release create."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            _, gh_log = create_mock_gh_binary(bin_dir)

            dummy_file = pathlib.Path(repo_dir) / "version.txt"
            dummy_file.write_text("v0.2.0\n")
            git("add", "version.txt")
            git("commit", "-m", "chore: release 0.2.0")
            expected_tag_sha = git("rev-parse", "HEAD").stdout.strip()
            git("tag", MOCK_TARGET_RELEASE_TAG, expected_tag_sha)

            dist_dir = pathlib.Path(temp_dir.name) / "dist"
            dist_dir.mkdir()
            (dist_dir / f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.tar.gz").write_bytes(b"tarball")
            (dist_dir / f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.zip").write_bytes(b"zip")
            (dist_dir / f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.tgz").write_bytes(b"chart")
            (dist_dir / "checksums.txt").write_text("checksums")

            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={
                    "CI": "true",
                    "GH_TOKEN": "mock-token-123",
                    "DIST_DIR": str(dist_dir),
                },
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Release Artifacts: 4 files found to attach", proc.stdout)
            self.assertIn(f"Successfully published GitHub Release '{MOCK_TARGET_RELEASE_TAG}'", proc.stdout)

            gh_calls = gh_log.read_text()
            self.assertIn(f"release create {MOCK_TARGET_RELEASE_TAG}", gh_calls)
            self.assertIn(f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.tar.gz", gh_calls)
            self.assertIn(f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.zip", gh_calls)
            self.assertIn(f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.tgz", gh_calls)
            self.assertIn("checksums.txt", gh_calls)
        finally:
            temp_dir.cleanup()

    def test_existing_release_in_ci_uploads_artifacts_with_clobber(self):
        """Verifies publish_github_release in CI uploads missing artifacts via gh release upload --clobber when release exists."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            _, gh_log = create_mock_gh_binary(bin_dir, existing_releases=[MOCK_TARGET_RELEASE_TAG])

            dummy_file = pathlib.Path(repo_dir) / "version.txt"
            dummy_file.write_text("v0.2.0\n")
            git("add", "version.txt")
            git("commit", "-m", "chore: release 0.2.0")
            expected_tag_sha = git("rev-parse", "HEAD").stdout.strip()
            git("tag", MOCK_TARGET_RELEASE_TAG, expected_tag_sha)

            dist_dir = pathlib.Path(temp_dir.name) / "dist"
            dist_dir.mkdir()
            (dist_dir / f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.tar.gz").write_bytes(b"tarball")
            (dist_dir / "checksums.txt").write_text("checksums")

            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={
                    "CI": "true",
                    "GH_TOKEN": "mock-token-123",
                    "DIST_DIR": str(dist_dir),
                },
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"GitHub Release '{MOCK_TARGET_RELEASE_TAG}' already exists", proc.stdout)
            self.assertIn("Uploading/updating release assets to existing release", proc.stdout)
            self.assertIn(f"Successfully uploaded 2 artifacts to existing release '{MOCK_TARGET_RELEASE_TAG}'", proc.stdout)

            gh_calls = gh_log.read_text()
            self.assertIn(f"release upload {MOCK_TARGET_RELEASE_TAG}", gh_calls)
            self.assertIn("--clobber", gh_calls)
            self.assertIn(f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.tar.gz", gh_calls)
            self.assertIn("checksums.txt", gh_calls)
        finally:
            temp_dir.cleanup()

    def test_publish_without_dist_dir_uses_guarded_array_expansion_for_bash_32(self):
        """Verifies publish_github_release creates release cleanly when DIST_DIR is absent or empty (bash 3.2 guard)."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir = pathlib.Path(temp_dir.name) / "bin"
            _, gh_log = create_mock_gh_binary(bin_dir)

            dummy_file = pathlib.Path(repo_dir) / "version.txt"
            dummy_file.write_text("v0.2.0\n")
            git("add", "version.txt")
            git("commit", "-m", "chore: release 0.2.0")
            expected_tag_sha = git("rev-parse", "HEAD").stdout.strip()
            git("tag", MOCK_TARGET_RELEASE_TAG, expected_tag_sha)

            nonexistent_dist = pathlib.Path(temp_dir.name) / "nonexistent_dist"

            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={
                    "CI": "true",
                    "GH_TOKEN": "mock-token-123",
                    "DIST_DIR": str(nonexistent_dist),
                },
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Release Artifacts: None found", proc.stdout)
            self.assertIn(f"Successfully published GitHub Release '{MOCK_TARGET_RELEASE_TAG}'", proc.stdout)

            gh_calls = gh_log.read_text()
            self.assertIn(f"release create {MOCK_TARGET_RELEASE_TAG}", gh_calls)
        finally:
            temp_dir.cleanup()

    def _repo_with_release_tags(self, temp_dir, repo_dir, git, tags):
        """Tags the release commit with every tag in `tags` and returns the mock gh log path."""
        bin_dir = pathlib.Path(temp_dir.name) / "bin"
        _, gh_log = create_mock_gh_binary(bin_dir)
        dummy_file = pathlib.Path(repo_dir) / "version.txt"
        dummy_file.write_text(f"v{MOCK_TARGET_RELEASE_TAG}\n")
        git("add", "version.txt")
        git("commit", "-m", f"chore: release {MOCK_TARGET_RELEASE_TAG}")
        for tag in tags:
            git("tag", tag)
        return bin_dir, gh_log

    def _release_create_line(self, gh_log):
        lines = [line for line in gh_log.read_text().splitlines() if "release create" in line]
        self.assertEqual(len(lines), 1, gh_log.read_text())
        return lines[0]

    def test_publish_passes_the_previous_ga_tag_as_notes_start_tag(self):
        """The previous GA tag is named explicitly: GA tags sit on stamped commits off main, so GitHub's ancestry walk misses them."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir, gh_log = self._repo_with_release_tags(
                temp_dir, repo_dir, git, tags=["0.1.0", MOCK_TARGET_RELEASE_TAG]
            )
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN},
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Notes Start Tag:   0.1.0", proc.stdout)
            create_line = self._release_create_line(gh_log)
            self.assertIn("--generate-notes", create_line)
            self.assertIn("--notes-start-tag 0.1.0", create_line)
        finally:
            temp_dir.cleanup()

    def test_notes_start_from_the_release_commits_own_history_not_the_numerically_previous_tag(self):
        """A 0.1.7 cut on a release line is not where 0.2.0's notes start; 0.1.0 in its history is."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir, gh_log = self._repo_with_release_tags(
                temp_dir, repo_dir, git, tags=["0.1.0", MOCK_TARGET_RELEASE_TAG]
            )
            # A line off the previous release's history: 0.1.7's stamp descends from
            # a commit the release commit does not.
            git("switch", "-c", "release/0.1", "HEAD~1")
            (pathlib.Path(repo_dir) / "line.txt").write_text("line\n")
            git("add", "line.txt")
            git("commit", "-m", "fix: on the line")
            (pathlib.Path(repo_dir) / "stamp.txt").write_text("0.1.7\n")
            git("add", "stamp.txt")
            git("commit", "-m", "chore(release): stamp release version 0.1.7")
            git("tag", "0.1.7")
            git("switch", "main")
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN},
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Notes Start Tag:   0.1.0", proc.stdout)
            self.assertIn("--notes-start-tag 0.1.0", self._release_create_line(gh_log))
        finally:
            temp_dir.cleanup()

    def test_the_latest_mark_follows_the_numerically_highest_release(self):
        """A patch below the newest minor is published without the `latest` mark."""
        for higher_tag, expected in ((None, "--latest=true"), ("0.3.0", "--latest=false")):
            with self.subTest(higher_tag=higher_tag):
                temp_dir, repo_dir, git = create_mock_git_repo()
                try:
                    bin_dir, gh_log = self._repo_with_release_tags(
                        temp_dir, repo_dir, git, tags=["0.1.0", MOCK_TARGET_RELEASE_TAG]
                    )
                    if higher_tag:
                        git("tag", higher_tag, "HEAD~1")
                    proc = self._run_script(
                        [MOCK_TARGET_RELEASE_TAG],
                        env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN},
                        bin_dir=str(bin_dir),
                        cwd=repo_dir,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(expected, self._release_create_line(gh_log))
                finally:
                    temp_dir.cleanup()

    def test_publish_omits_notes_start_tag_for_the_first_release(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir, gh_log = self._repo_with_release_tags(temp_dir, repo_dir, git, tags=[MOCK_TARGET_RELEASE_TAG])
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN},
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Notes Start Tag:   none", proc.stdout)
            self.assertIn(f"No GA tag below '{MOCK_TARGET_RELEASE_TAG}' in this checkout", proc.stderr)
            create_line = self._release_create_line(gh_log)
            self.assertIn("--generate-notes", create_line)
            self.assertNotIn("--notes-start-tag", gh_log.read_text())
        finally:
            temp_dir.cleanup()

    def test_publish_honours_previous_version_from_the_environment(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            bin_dir, gh_log = self._repo_with_release_tags(
                temp_dir, repo_dir, git, tags=["0.1.0", MOCK_TARGET_RELEASE_TAG]
            )
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN, "PREVIOUS_VERSION": "0.1.5"},
                bin_dir=str(bin_dir),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Notes Start Tag:   0.1.5", proc.stdout)
            self.assertIn("--notes-start-tag 0.1.5", self._release_create_line(gh_log))
        finally:
            temp_dir.cleanup()

    def test_publish_rejects_a_previous_version_that_is_not_below_the_release(self):
        for previous_version in (MOCK_TARGET_RELEASE_TAG, "0.3.0", "v0.1.0", "0.1"):
            with self.subTest(previous_version=previous_version):
                temp_dir, repo_dir, git = create_mock_git_repo()
                try:
                    bin_dir, gh_log = self._repo_with_release_tags(
                        temp_dir, repo_dir, git, tags=["0.1.0", MOCK_TARGET_RELEASE_TAG]
                    )
                    proc = self._run_script(
                        [MOCK_TARGET_RELEASE_TAG],
                        env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN, "PREVIOUS_VERSION": previous_version},
                        bin_dir=str(bin_dir),
                        cwd=repo_dir,
                    )
                    self.assertEqual(proc.returncode, 1, proc.stdout)
                    self.assertIn(f"'{previous_version}'", proc.stderr)
                    self.assertFalse(gh_log.exists(), "no gh call is expected before the previous version is validated")
                finally:
                    temp_dir.cleanup()

    def _publish_with_statements(
        self, temp_dir, repo_dir, git, statements, dist_files=None, existing_releases=(), committed=None
    ):
        """Runs a CI publish of the target tag with a statements source; returns (proc, gh log, the notes gh was handed).

        The release commit carries the same statements unless `committed` names others.
        """
        temp = pathlib.Path(temp_dir.name)
        bin_dir = temp / "bin"
        notes_copy = temp / "notes.md"
        _, gh_log = create_mock_gh_binary(bin_dir, existing_releases=existing_releases, notes_copy=notes_copy)
        at_commit = statements if committed is None else committed
        if not isinstance(at_commit, str):
            path = pathlib.Path(repo_dir) / MOCK_VEX_STATEMENTS_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"statements": at_commit}))
            git("add", MOCK_VEX_STATEMENTS_PATH)
            git("commit", "-m", "chore: statements at the release commit")
        git("tag", MOCK_TARGET_RELEASE_TAG)
        source = temp / "statements.json"
        source.write_text(statements if isinstance(statements, str) else json.dumps({"statements": statements}))
        dist_dir = temp / "dist"
        dist_dir.mkdir()
        for name, content in (dist_files or {}).items():
            (dist_dir / name).write_text(content)
        proc = self._run_script(
            [MOCK_TARGET_RELEASE_TAG],
            env={
                "CI": "true",
                "GH_TOKEN": MOCK_GH_TOKEN,
                "DIST_DIR": str(dist_dir),
                "VEX_STATEMENTS_FILE": str(source),
            },
            bin_dir=str(bin_dir),
            cwd=repo_dir,
        )
        return proc, gh_log, notes_copy

    def test_release_notes_carry_the_security_section_and_say_when_no_statement_applies(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            sbom = f"k8s-operator-{MOCK_TARGET_RELEASE_TAG}.spdx.json"
            proc, gh_log, notes_copy = self._publish_with_statements(
                temp_dir, repo_dir, git, [], dist_files={sbom: "{}", "checksums.txt": "x", "checksums.txt.bundle": "x"}
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            create_line = self._release_create_line(gh_log)
            self.assertIn("--notes-file", create_line)
            self.assertIn("--generate-notes", create_line)
            notes = notes_copy.read_text()
            self.assertTrue(notes.startswith("## Known Issues & Security\n"))
            self.assertIn("No OpenVEX statement applies to the images of this release", notes)
            self.assertIn("### Known Issues\n", notes)
            base = f"https://github.com/gke-labs/kube-agents/releases/download/{MOCK_TARGET_RELEASE_TAG}/"
            self.assertIn(f"[`{sbom}`]({base}{sbom})", notes)
            self.assertIn(f"[`checksums.txt.bundle`]({base}checksums.txt.bundle)", notes)
        finally:
            temp_dir.cleanup()

    def test_release_notes_summarise_the_attached_openvex_document(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            asset = f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.openvex.json"
            purl = "pkg:oci/platform-agent@sha256%3A" + "a" * 64 + "?repository_url=ghcr.io/gke-labs/kube-agents/platform-agent"
            document = {
                "statements": [
                    {
                        "vulnerability": {"name": MOCK_VEX_STATEMENT["vulnerability"]},
                        "products": [{"@id": purl}],
                        "status": "affected",
                        "action_statement": MOCK_VEX_STATEMENT["action_statement"],
                    }
                ]
            }
            proc, gh_log, notes_copy = self._publish_with_statements(
                temp_dir,
                repo_dir,
                git,
                [MOCK_VEX_STATEMENT],
                dist_files={asset: json.dumps(document), f"{asset}.bundle": "signature"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # Both are attached: the document, and the signature made after checksums.txt was written.
            create_line = self._release_create_line(gh_log)
            self.assertIn(f"/{asset} ", create_line)
            self.assertIn(f"/{asset}.bundle ", create_line)
            notes = notes_copy.read_text()
            self.assertIn(
                f"[`{asset}.bundle`](https://github.com/gke-labs/kube-agents/releases/download/"
                f"{MOCK_TARGET_RELEASE_TAG}/{asset}.bundle) is its Cosign signature.",
                notes,
            )
            self.assertIn(
                f"[`{asset}`](https://github.com/gke-labs/kube-agents/releases/download/{MOCK_TARGET_RELEASE_TAG}/{asset})",
                notes,
            )
            self.assertIn(
                "- `CVE-2026-22222` in `platform-agent`: affected, no upstream fix.\n\n  No upstream fix exists.",
                notes,
            )
            self.assertNotIn("No OpenVEX statement applies", notes)
        finally:
            temp_dir.cleanup()

    def test_publish_fails_when_a_statement_applies_and_the_document_is_missing(self):
        """The notes would otherwise say no statement applies while the source holds one."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            proc, gh_log, _ = self._publish_with_statements(temp_dir, repo_dir, git, [MOCK_VEX_STATEMENT])
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("1 statement(s) apply to release", proc.stderr)
            self.assertNotIn("release create", gh_log.read_text())
        finally:
            temp_dir.cleanup()

    def test_publish_fails_when_the_openvex_document_has_no_signature(self):
        """A document whose .bundle is missing was not signed; the release must not publish it."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            asset = f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.openvex.json"
            document = {
                "statements": [
                    {
                        "vulnerability": {"name": MOCK_VEX_STATEMENT["vulnerability"]},
                        "products": [{"@id": "pkg:oci/platform-agent@sha256%3A" + "a" * 64}],
                        "status": "affected",
                        "action_statement": MOCK_VEX_STATEMENT["action_statement"],
                    }
                ]
            }
            proc, gh_log, _ = self._publish_with_statements(
                temp_dir, repo_dir, git, [MOCK_VEX_STATEMENT], dist_files={asset: json.dumps(document)}
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(f"its Cosign signature {asset}.bundle does not", proc.stderr)
            self.assertNotIn("release create", gh_log.read_text())
        finally:
            temp_dir.cleanup()

    def _vex_document(self):
        return json.dumps(
            {
                "statements": [
                    {
                        "vulnerability": {"name": MOCK_VEX_STATEMENT["vulnerability"]},
                        "products": [{"@id": "pkg:oci/platform-agent@sha256%3A" + "a" * 64}],
                        "status": "affected",
                        "action_statement": MOCK_VEX_STATEMENT["action_statement"],
                    }
                ]
            }
        )

    def test_publish_fails_on_a_document_the_release_commit_has_no_statement_for(self):
        """A document an earlier run left, or one for a statement newer than the release commit, is not published."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            asset = f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.openvex.json"
            proc, gh_log, _ = self._publish_with_statements(
                temp_dir,
                repo_dir,
                git,
                [MOCK_VEX_STATEMENT],
                committed=[],
                dist_files={asset: self._vex_document(), f"{asset}.bundle": "signature"},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(f"no statement applies to release {MOCK_TARGET_RELEASE_TAG} but", proc.stderr)
            self.assertNotIn("release create", gh_log.read_text())
        finally:
            temp_dir.cleanup()

    def test_statement_newer_than_the_release_commit_is_not_in_the_notes(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            proc, _, notes_copy = self._publish_with_statements(
                temp_dir, repo_dir, git, [MOCK_VEX_STATEMENT], committed=[]
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("No OpenVEX statement applies", notes_copy.read_text())
        finally:
            temp_dir.cleanup()

    def test_existing_release_refuses_an_unsigned_openvex_document_before_any_upload(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            asset = f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.openvex.json"
            proc, gh_log, _ = self._publish_with_statements(
                temp_dir,
                repo_dir,
                git,
                [MOCK_VEX_STATEMENT],
                dist_files={asset: self._vex_document(), "checksums.txt": "x"},
                existing_releases=[MOCK_TARGET_RELEASE_TAG],
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(f"its Cosign signature {asset}.bundle does not; nothing uploaded", proc.stderr)
            self.assertNotIn("release upload", gh_log.read_text())
        finally:
            temp_dir.cleanup()

    def test_existing_release_uploads_a_signed_openvex_document(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            asset = f"kube-agents-{MOCK_TARGET_RELEASE_TAG}.openvex.json"
            proc, gh_log, _ = self._publish_with_statements(
                temp_dir,
                repo_dir,
                git,
                [MOCK_VEX_STATEMENT],
                dist_files={asset: self._vex_document(), f"{asset}.bundle": "signature"},
                existing_releases=[MOCK_TARGET_RELEASE_TAG],
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            upload = [line for line in gh_log.read_text().splitlines() if "release upload" in line]
            self.assertEqual(len(upload), 1)
            self.assertIn(f"/{asset} ", upload[0])
            self.assertIn(f"/{asset}.bundle ", upload[0])
        finally:
            temp_dir.cleanup()

    def test_default_statements_file_is_the_committed_one(self):
        """A release sets no VEX_STATEMENTS_FILE; every other test here does."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            temp = pathlib.Path(temp_dir.name)
            notes_copy = temp / "notes.md"
            _, gh_log = create_mock_gh_binary(temp / "bin", notes_copy=notes_copy)
            git("tag", MOCK_TARGET_RELEASE_TAG)
            proc = self._run_script(
                [MOCK_TARGET_RELEASE_TAG],
                env={"CI": "true", "GH_TOKEN": MOCK_GH_TOKEN, "DIST_DIR": str(temp / "dist"), "VEX_STATEMENTS_FILE": None},
                bin_dir=str(temp / "bin"),
                cwd=repo_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("release create", gh_log.read_text())
            self.assertIn("## Known Issues & Security", notes_copy.read_text())
            self.assertTrue((_REPO_ROOT / MOCK_VEX_STATEMENTS_PATH).is_file())
        finally:
            temp_dir.cleanup()

    def test_publish_fails_on_a_malformed_statements_source(self):
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            proc, gh_log, _ = self._publish_with_statements(temp_dir, repo_dir, git, '{"statements": [{}]}')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("ERROR: statements[0]", proc.stderr)
            self.assertNotIn("release create", gh_log.read_text())
        finally:
            temp_dir.cleanup()

    def test_existing_release_keeps_its_notes(self):
        """Maintainers add known issues to a published release's body; a re-run uploads assets and writes no notes."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            proc, gh_log, notes_copy = self._publish_with_statements(
                temp_dir,
                repo_dir,
                git,
                [MOCK_VEX_STATEMENT],
                dist_files={"checksums.txt": "x"},
                existing_releases=[MOCK_TARGET_RELEASE_TAG],
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            gh_calls = gh_log.read_text()
            self.assertIn("release upload", gh_calls)
            self.assertNotIn("release create", gh_calls)
            self.assertNotIn("release edit", gh_calls)
            self.assertNotIn("--notes-file", gh_calls)
            self.assertFalse(notes_copy.exists())
        finally:
            temp_dir.cleanup()

    def test_publish_script_uses_bash_32_guarded_array_syntax(self):
        """Verifies publish_github_release.sh uses ${dist_files[@]+"${dist_files[@]}"} to avoid macOS bash 3.2 unbound variable."""
        content = _PUBLISH_GITHUB_RELEASE_SH.read_text()
        self.assertIn('${dist_files[@]+"${dist_files[@]}"}', content)
        for line in content.splitlines():
            if "gh release create" in line or "gh release upload" in line:
                self.assertIn('${dist_files[@]+"${dist_files[@]}"}', line)


if __name__ == "__main__":
    unittest.main()
