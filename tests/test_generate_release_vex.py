"""Unit tests for scripts/release/generate_release_vex.sh.

Tests argument validation, the release with no statement (no document, no
registry read), digest resolution in each release registry, the CI and local
handling of an image whose digest cannot be read, and a malformed source.
"""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

from tests.testing.common import (
    INVALID_GA_RELEASE_TAGS,
    MOCK_DEFAULT_REGISTRY_PREFIX,
    create_mock_git_repo,
    get_isolated_test_env,
)
from tests.testing.release import (
    MOCK_ADDITIONAL_RELEASE_REGISTRY_PREFIX,
    MOCK_CANDIDATE_RELEASE_IMAGES,
    MOCK_RELEASE_BUNDLE_VERSION,
    commit_required_release_images,
    create_mock_docker_binary,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_VEX_SCRIPT = _REPO_ROOT / "scripts" / "release" / "generate_release_vex.sh"
_COMMITTED_STATEMENTS = _REPO_ROOT / "scripts" / "release" / "openvex_statements.json"
STATEMENTS_PATH = "scripts/release/openvex_statements.json"
# A commit date well away from the day the tests run.
OLD_COMMIT_DATE = "2021-03-04T05:06:07Z"

VERSION = MOCK_RELEASE_BUNDLE_VERSION
VEX_ASSET = f"kube-agents-{VERSION}.openvex.json"
DIGEST = "sha256:" + "c" * 64
OTHER_DIGEST = "sha256:" + "d" * 64
BUILD_DATE = "2026-12-07T10:00:00Z"
STATEMENT = {
    "vulnerability": "CVE-2026-11111",
    "images": ["platform-agent"],
    "status": "not_affected",
    "justification": "vulnerable_code_not_in_execute_path",
    "impact_statement": "The image never starts the affected daemon.",
    "assessed": "2026-12-01",
    "applies_from": "0.1.0",
}


class GenerateReleaseVexTest(unittest.TestCase):
    def setUp(self):
        # A repository of its own: the script reads the release's image list at
        # the tag's commit, and this checkout carries real tags by these names.
        self.repo_temp_dir, self.repo_dir, self.git = create_mock_git_repo()
        self.addCleanup(self.repo_temp_dir.cleanup)
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp = pathlib.Path(temp_dir.name)
        self.bin_dir = self.temp / "bin"
        self.dist_dir = self.temp / "dist"
        self.statements = self.temp / "statements.json"
        self.output = self.dist_dir / VEX_ASSET

    def _write(self, *entries, committed=None):
        """Writes the checkout's statements and tags a release commit that carries `committed`.

        By default the release commit carries the same entries. `committed=()`
        is a release commit whose copy has no entry, and `committed=False` one
        with no statements file at all.
        """
        self.statements.write_text(json.dumps({"statements": list(entries)}))
        if committed is not False:
            path = pathlib.Path(self.repo_dir) / STATEMENTS_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"statements": list(entries if committed is None else committed)}))
            self.git("add", STATEMENTS_PATH)
            self.git("commit", "--allow-empty", "-m", "chore: statements at the release commit")
        self.git("tag", "-f", VERSION)

    def _docker(self, images):
        _, log_path = create_mock_docker_binary(self.bin_dir, image_digests=images)
        return log_path

    def _run_script(self, args=None, env=None):
        overrides = {
            "DIST_DIR": str(self.dist_dir),
            "VEX_STATEMENTS_FILE": str(self.statements),
            "REGISTRY_PREFIX": MOCK_DEFAULT_REGISTRY_PREFIX,
            "CI": "true",
            **(env or {}),
        }
        unset = tuple(key for key, value in overrides.items() if value is None)
        full_env = get_isolated_test_env(
            overrides={key: value for key, value in overrides.items() if value is not None},
            bin_dir=self.bin_dir,
            absent=("BUILD_DATE", "ADDITIONAL_RELEASE_REGISTRY_PREFIX", "GH_ORG", "GH_REPO", "RELEASE_COMMIT") + unset,
        )
        return subprocess.run(
            ["bash", str(_VEX_SCRIPT)] + (args if args is not None else [VERSION]),
            capture_output=True,
            text=True,
            env=full_env,
            cwd=self.repo_dir,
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

    def test_no_statement_writes_no_document_and_reads_no_registry(self):
        self._write()
        docker_log = self._docker({})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no OpenVEX document written", proc.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_statement_names_the_image_by_its_digest(self):
        self._write(STATEMENT)
        self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script(env={"BUILD_DATE": BUILD_DATE})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        document = json.loads(self.output.read_text())
        self.assertEqual(document["@context"], "https://openvex.dev/ns/v0.2.0")
        self.assertEqual(document["timestamp"], BUILD_DATE)
        self.assertEqual(
            document["@id"],
            f"https://github.com/gke-labs/kube-agents/releases/download/{VERSION}/{VEX_ASSET}",
        )
        (statement,) = document["statements"]
        self.assertEqual(
            [product["@id"] for product in statement["products"]],
            [
                "pkg:oci/platform-agent@sha256%3A"
                + "c" * 64
                + f"?repository_url={MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent"
            ],
        )

    def test_each_release_registry_is_a_product(self):
        self._write(STATEMENT)
        self._docker(
            {
                f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST,
                f"{MOCK_ADDITIONAL_RELEASE_REGISTRY_PREFIX}/platform-agent:{VERSION}": OTHER_DIGEST,
            }
        )
        proc = self._run_script(env={"ADDITIONAL_RELEASE_REGISTRY_PREFIX": MOCK_ADDITIONAL_RELEASE_REGISTRY_PREFIX})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (statement,) = json.loads(self.output.read_text())["statements"]
        self.assertEqual(
            [product["@id"] for product in statement["products"]],
            [
                "pkg:oci/platform-agent@sha256%3A"
                + "c" * 64
                + f"?repository_url={MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent",
                "pkg:oci/platform-agent@sha256%3A"
                + "d" * 64
                + f"?repository_url={MOCK_ADDITIONAL_RELEASE_REGISTRY_PREFIX}/platform-agent",
            ],
        )

    def test_document_time_is_the_release_commit_date_and_a_rerun_is_identical(self):
        self._write(STATEMENT)
        self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        # A release commit dated years before this run, so the run's own clock
        # cannot stand in for the commit's date.
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "chore: the release commit"],
            cwd=self.repo_dir,
            check=True,
            capture_output=True,
            env={**os.environ, "GIT_COMMITTER_DATE": OLD_COMMIT_DATE, "GIT_AUTHOR_DATE": OLD_COMMIT_DATE},
        )
        self.git("tag", "-f", VERSION)
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first = self.output.read_bytes()
        self.assertEqual(json.loads(first)["timestamp"], OLD_COMMIT_DATE)
        self.assertEqual(self._run_script().returncode, 0)
        self.assertEqual(self.output.read_bytes(), first)

    def test_candidate_older_than_the_statement_gets_no_document(self):
        # The reviewer's run: the statement is in the checkout, the release
        # commit's copy of the file is empty.
        self._write(STATEMENT, committed=())
        docker_log = self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no OpenVEX document written", proc.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_candidate_after_the_statement_gets_it(self):
        self._write(STATEMENT)
        # Two commits later the release commit still carries the entry.
        self.git("commit", "--allow-empty", "-m", "feat: later work")
        self.git("commit", "--allow-empty", "-m", "feat: more work")
        self.git("tag", "-f", VERSION)
        self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.output.exists())

    def test_statement_removed_from_the_checkout_is_dropped(self):
        self._write(committed=(STATEMENT,))
        docker_log = self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_older_line_without_the_statements_file_gets_no_document(self):
        self._write(STATEMENT, committed=False)
        docker_log = self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("is not readable at", proc.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_release_commit_named_by_the_caller_wins_over_the_tag(self):
        # The bundle step names the commit it packages.
        self._write(STATEMENT)
        with_entry = self.git("rev-parse", "HEAD").stdout.strip()
        (pathlib.Path(self.repo_dir) / STATEMENTS_PATH).write_text('{"statements": []}')
        self.git("commit", "-am", "chore: drop the statement")
        self.git("tag", "-f", VERSION)
        self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        self.assertEqual(self._run_script().returncode, 0)
        self.assertFalse(self.output.exists())
        proc = self._run_script(env={"RELEASE_COMMIT": with_entry})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.output.exists())

    def test_default_statements_file_is_the_committed_one(self):
        # A release sets no VEX_STATEMENTS_FILE; every other test here does.
        self.git("tag", "-f", VERSION)
        self._docker({})
        proc = self._run_script(env={"VEX_STATEMENTS_FILE": None})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"Statements:   {_COMMITTED_STATEMENTS}\n", proc.stdout)
        self.assertIn(f"{_COMMITTED_STATEMENTS}: ", proc.stdout)
        self.assertIn("statement(s), valid.", proc.stdout)

    def test_unresolved_digest_fails_in_ci(self):
        self._write(STATEMENT)
        self._docker({})
        proc = self._run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"Cannot resolve the digest of {MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}", proc.stderr)
        self.assertFalse(self.output.exists())

    def test_unresolved_digest_off_ci_warns_and_writes_nothing(self):
        self._write(STATEMENT)
        self._docker({})
        proc = self._run_script(env={"CI": ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Skipping local OpenVEX generation", proc.stderr)
        self.assertFalse(self.output.exists())

    def test_malformed_source_fails(self):
        self._write(dict(STATEMENT, status="fixed"))
        docker_log = self._docker({})
        proc = self._run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("'status' must be one of", proc.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_unknown_image_name_fails_at_release_time(self):
        # A name neither this checkout nor the release lists is a mistake, not an image to skip.
        self._write(dict(STATEMENT, images=["platfrom-agent"]))
        docker_log = self._docker({})
        proc = self._run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("'platfrom-agent' is not a release image", proc.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_statement_that_starts_at_a_later_release_is_left_out(self):
        # A patch of an older line: the statement on main is true from a later release on.
        self._write(dict(STATEMENT, applies_from="0.10.0"))
        docker_log = self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no OpenVEX document written", proc.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_statement_applies_at_its_first_release(self):
        self._write(dict(STATEMENT, applies_from=VERSION))
        self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.output.exists())

    def test_statement_at_or_above_applies_before_is_left_out(self):
        self._write(dict(STATEMENT, applies_from="0.1.0", applies_before=VERSION))
        docker_log = self._docker({f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": DIGEST})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no OpenVEX document written", proc.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_a_digest_the_registry_did_not_report_is_refused(self):
        # get_image_manifest_digest would hash this raw manifest text into a
        # digest of its own; a signed statement takes the registry's or none.
        for reported in ("", "<no value>", "sha256:abc"):
            with self.subTest(reported=reported):
                self._write(STATEMENT)
                self._docker(
                    {
                        f"{MOCK_DEFAULT_REGISTRY_PREFIX}/platform-agent:{VERSION}": {
                            "format": reported,
                            "raw": '{"mediaType":"application/vnd.oci.image.index.v1+json"}',
                        }
                    }
                )
                proc = self._run_script()
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("Cannot resolve the digest of", proc.stderr)
                self.assertFalse(self.output.exists())

    def test_statement_for_an_image_the_release_does_not_ship_is_left_out(self):
        # The release's own list, read at its tag: a line cut before an image
        # existed gets no statement about it.
        commit_required_release_images(self.repo_dir, self.git, MOCK_CANDIDATE_RELEASE_IMAGES)
        self._write(dict(STATEMENT, images=["web-console"]))
        docker_log = self._docker({})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no OpenVEX document written", proc.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())

    def test_statement_for_a_retired_release_image_is_accepted_and_left_out(self):
        # A historical statement naming a retired release image (in
        # RETIRED_RELEASE_IMAGES, absent from both main's and this release's
        # REQUIRED_RELEASE_IMAGES) still validates, skips registry lookup, and
        # writes no document for the release that does not ship it.
        commit_required_release_images(self.repo_dir, self.git, MOCK_CANDIDATE_RELEASE_IMAGES)
        self._write(dict(STATEMENT, images=["replay-proxy"], applies_from="0.1.0", applies_before="0.2.0"))
        docker_log = self._docker({})
        proc = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no OpenVEX document written", proc.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse(docker_log.exists())


if __name__ == "__main__":
    unittest.main()
