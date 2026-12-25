"""The release stamp records the shipped profile images' digests in the stamped
release commit (stamp_release_image_digests), and the verify step checks them
against the promoted images (verify_release_image_digests).

A fake `docker` on PATH answers `docker buildx imagetools inspect` with a digest
derived from the image's name, so the candidate's and the promoted image of one
name agree unless FAKE_DOCKER_SALT moves the promoted side.
"""

from __future__ import annotations

import pathlib
import re
import stat
import subprocess
import tempfile
import unittest

from tests.testing.common import create_mock_git_repo, get_isolated_test_env
from tests.testing.release import (
    MOCK_REQUIRED_RELEASE_IMAGES,
    MOCK_TARGET_RELEASE_TAG,
    populate_mock_release_files,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_TAG_GA_RELEASE_SH = _REPO_ROOT / "scripts" / "release" / "tag_ga_release.sh"
_COMMON_SH = _REPO_ROOT / "scripts" / "release" / "common.sh"
_DIGESTS_FILE = "charts/kube-agents/release-digests.yaml"
_STAMPED_IMAGES = re.findall(
    r'"([a-z0-9-]+)"', re.search(r"RELEASE_PROFILE_DIGEST_IMAGES=\(\n(.*?)\n\)", _COMMON_SH.read_text(), re.S).group(1)
)

_FAKE_DOCKER = r"""#!/usr/bin/env bash
img="${!#}"
name="${img##*/}"
name="${name%%:*}"
case "${img}" in
  *":${FAKE_DOCKER_PROMOTED_TAG:-__none__}") salt="${FAKE_DOCKER_SALT:-}" ;;
  *) salt="" ;;
esac
if [ -n "${FAKE_DOCKER_SALT_PREFIX:-}" ]; then
  case "${img}" in
    "${FAKE_DOCKER_SALT_PREFIX}"/*) salt="-other-registry" ;;
    *) salt="" ;;
  esac
fi
case " ${FAKE_DOCKER_FAIL:-} " in
  *" ${name} "*) exit 1 ;;
esac
hash_of() { python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())' "$1"; }
digest="sha256:$(hash_of "${name}${salt}")"
case " $* " in
  *" --raw "*)
    if [ -n "${FAKE_DOCKER_INDEX:-}" ]; then
      printf '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[{"digest":"sha256:%s"}]}' "$(hash_of "${name}")"
    else
      printf '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"%s"}}' "${digest}"
    fi ;;
  *)
    [ -n "${FAKE_DOCKER_NO_FORMAT:-}" ] && exit 1
    if [ "${name}" = "${FAKE_DOCKER_SHORT:-}" ]; then echo "sha256:abc"
    elif [ "${name}" = "${FAKE_DOCKER_TWO_LINES:-}" ]; then printf '%s\nsha256:not-a-digest\n' "${digest}"
    else echo "${digest}"; fi ;;
esac
"""

# get_image_manifest_digest's fallbacks hash the raw manifest; a sha256sum on
# every host keeps that path reachable, so the primary-only test means the same
# on macOS as on Linux CI.
_FAKE_SHA256SUM = r"""#!/usr/bin/env bash
python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest() + "  -")'
"""

# The next patch on MOCK_TARGET_RELEASE_TAG's line.
_PATCH_VERSION = ".".join(MOCK_TARGET_RELEASE_TAG.split(".")[:2] + [str(int(MOCK_TARGET_RELEASE_TAG.split(".")[2]) + 1)])

# What a release line cut before two of the newer profile images carries in its
# own common.sh: the profile images it publishes, without those two.
_OLDER_LINE_UNPUBLISHED = ("persona-helpers-cluster", "persona-project-planner")


def _expected_digest(name):
    import hashlib

    return "sha256:" + hashlib.sha256(name.encode()).hexdigest()


class ReleaseImageDigestsTest(unittest.TestCase):
    def setUp(self):
        self._bin = tempfile.TemporaryDirectory()
        docker = pathlib.Path(self._bin.name) / "docker"
        docker.write_text(_FAKE_DOCKER)
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
        sha256sum = pathlib.Path(self._bin.name) / "sha256sum"
        sha256sum.write_text(_FAKE_SHA256SUM)
        sha256sum.chmod(sha256sum.stat().st_mode | stat.S_IEXEC)
        self.temp_dir, self.repo_dir, self.git = create_mock_git_repo()
        populate_mock_release_files(self.repo_dir)
        self.git("add", ".")
        self.git("commit", "-m", "feat: populate release files")
        self.head = self.git("rev-parse", "HEAD").stdout.strip()

    def tearDown(self):
        self.temp_dir.cleanup()
        self._bin.cleanup()

    def _env(self, **overrides):
        return get_isolated_test_env(overrides=overrides, bin_dir=self._bin.name)

    def _tag(self, version=MOCK_TARGET_RELEASE_TAG, commit=None, **env):
        return subprocess.run(
            ["bash", str(_TAG_GA_RELEASE_SH), version, commit or self.head],
            capture_output=True, text=True, cwd=self.repo_dir, env=self._env(**env),
        )

    def _verify(self, release_commit, version=MOCK_TARGET_RELEASE_TAG, **env):
        script = f'source "{_COMMON_SH}"; verify_release_image_digests "{version}" "{release_commit}"'
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=self.repo_dir, env=self._env(**env))

    def test_the_release_commit_records_each_profile_image_digest(self):
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recorded = self.git("show", f"{MOCK_TARGET_RELEASE_TAG}:{_DIGESTS_FILE}").stdout
        self.assertIn(f'appVersion: "{MOCK_TARGET_RELEASE_TAG}"', recorded)
        self.assertEqual(8, len(_STAMPED_IMAGES))
        for img in _STAMPED_IMAGES:
            self.assertIn(f"  {img}: {_expected_digest(img)}\n", recorded, img)
        # main keeps no digest file: a checkout of main renders by tag.
        self.assertFalse((pathlib.Path(self.repo_dir) / _DIGESTS_FILE).exists())

    def test_without_the_switch_the_stamp_records_no_digests(self):
        proc = self._tag()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        listed = self.git("ls-tree", "-r", "--name-only", MOCK_TARGET_RELEASE_TAG).stdout.split()
        self.assertNotIn(_DIGESTS_FILE, listed)

    def test_a_digest_that_cannot_be_read_fails_the_stamp(self):
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true", FAKE_DOCKER_FAIL="persona-tse")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Failed to read the digest", proc.stderr)
        self.assertNotIn(MOCK_TARGET_RELEASE_TAG, self.git("tag", "--list").stdout.split())

    def test_the_verify_step_passes_when_the_promoted_images_match(self):
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        commit = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        proc = self._verify(commit)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_the_verify_step_fails_when_a_promoted_image_differs(self):
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        commit = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        proc = self._verify(commit, FAKE_DOCKER_PROMOTED_TAG=MOCK_TARGET_RELEASE_TAG, FAKE_DOCKER_SALT="-rebuilt")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not the recorded", proc.stderr)

    def test_a_digest_of_another_shape_fails_the_stamp(self):
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true", FAKE_DOCKER_SHORT="persona-tse")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("which is not sha256:<64 hex>", proc.stderr)
        self.assertNotIn(MOCK_TARGET_RELEASE_TAG, self.git("tag", "--list").stdout.split())

    def test_a_lookup_with_a_valid_first_line_and_more_fails_the_stamp(self):
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true", FAKE_DOCKER_TWO_LINES="persona-tse")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("which is not sha256:<64 hex>", proc.stderr)
        self.assertNotIn(MOCK_TARGET_RELEASE_TAG, self.git("tag", "--list").stdout.split())

    def test_a_resumed_release_reuses_a_tag_that_carries_the_digests(self):
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        first = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(first, self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip())

    def test_a_resumed_release_refuses_a_stamped_tag_without_digests(self):
        # A release tagged before the stamp recorded digests, resumed after.
        self.assertEqual(self._tag().returncode, 0)
        stale = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("stale tag", proc.stderr)
        # The next version on this same candidate is refused too (the eligibility
        # check's collision scenario), so the advice is a new commit on the line.
        self.assertIn("from a new commit on its line", proc.stderr)
        self.assertNotIn("Release the next version instead", proc.stderr)
        self.assertEqual(stale, self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip())

    def test_a_resumed_release_refuses_a_tag_on_the_candidate_without_digests(self):
        self.git("tag", MOCK_TARGET_RELEASE_TAG, self.head)
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("stale tag", proc.stderr)

    def test_a_stamp_whose_commit_fails_tags_nothing_and_leaves_nothing_behind(self):
        """A failed release commit fails the tag run instead of tagging the unstamped
        candidate, and the digest file the stamp wrote, new to that commit's tree,
        is removed with the rest, so the next run isn't refused for a dirty tree."""
        hook = pathlib.Path(self.repo_dir) / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
        branch = self.git("symbolic-ref", "--short", "HEAD").stdout.strip()
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn(MOCK_TARGET_RELEASE_TAG, self.git("tag", "--list").stdout.split())
        self.assertFalse((pathlib.Path(self.repo_dir) / _DIGESTS_FILE).exists(), "the stamp's digest file was left behind")
        self.assertEqual("", self.git("status", "--porcelain").stdout)
        self.assertEqual(branch, self.git("symbolic-ref", "--short", "HEAD").stdout.strip())
        hook.unlink()
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_reusing_a_valid_tag_reads_the_given_repo_not_the_working_directory(self):
        """create_stamped_release_commit checks an existing tag in repo_dir, as it
        does everything else, wherever it is called from."""
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        elsewhere = tempfile.TemporaryDirectory()
        self.addCleanup(elsewhere.cleanup)
        script = (f'source "{_COMMON_SH}"; '
                  f'create_stamped_release_commit "{MOCK_TARGET_RELEASE_TAG}" "{self.head}" "{self.repo_dir}"')
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=elsewhere.name,
                              env=self._env(RELEASE_STAMP_IMAGE_DIGESTS="true"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Reusing existing release commit", proc.stderr)

    def _line_commit_after_release(self):
        """Releases MOCK_TARGET_RELEASE_TAG with digests, then adds one commit to
        its release line, as a merge there would."""
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        line_branch = "release/" + ".".join(MOCK_TARGET_RELEASE_TAG.split(".")[:2])
        self.git("checkout", "-q", line_branch)
        (pathlib.Path(self.repo_dir) / "LINE_FIX.md").write_text("a fix on the line\n")
        self.git("add", "LINE_FIX.md")
        self.git("commit", "-q", "-m", "fix: a fix on the release line")
        line = self.git("rev-parse", "HEAD").stdout.strip()
        # The release scripts refuse to release from a checked-out line.
        self.git("checkout", "-q", "--detach", line)
        return line

    def test_a_patch_on_a_line_that_tracks_the_file_records_its_own_digests(self):
        line = self._line_commit_after_release()
        proc = self._tag(_PATCH_VERSION, line, RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        patch = self.git("rev-parse", f"{_PATCH_VERSION}^{{commit}}").stdout.strip()
        recorded = self.git("show", f"{patch}:{_DIGESTS_FILE}").stdout
        self.assertIn(f'appVersion: "{_PATCH_VERSION}"', recorded)
        self.assertNotIn(f'appVersion: "{MOCK_TARGET_RELEASE_TAG}"', recorded)
        verify = self._verify(patch, _PATCH_VERSION)
        self.assertEqual(verify.returncode, 0, verify.stderr)

    def test_a_resumed_release_refuses_a_line_tag_carrying_the_previous_releases_digests(self):
        line = self._line_commit_after_release()
        self.git("tag", _PATCH_VERSION, line)
        proc = self._tag(_PATCH_VERSION, line, RELEASE_STAMP_IMAGE_DIGESTS="true")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("stale tag", proc.stderr)
        self.assertIn(f"is not for {_PATCH_VERSION}", proc.stderr)

    def test_the_verify_step_fails_when_the_file_lacks_a_listed_image(self):
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        release = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        self.git("checkout", "-q", "--detach", release)
        path = pathlib.Path(self.repo_dir) / _DIGESTS_FILE
        path.write_text("".join(l for l in path.read_text().splitlines(True) if not l.startswith("  persona-tse:")))
        self.git("commit", "-q", "-am", "chore: drop one digest")
        proc = self._verify(self.git("rev-parse", "HEAD").stdout.strip())
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("records no digest for persona-tse", proc.stderr)

    def test_without_the_switch_a_tag_without_digests_is_still_reused(self):
        self.assertEqual(self._tag().returncode, 0)
        proc = self._tag()
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_the_stamp_takes_only_the_registry_named_digest(self):
        # The registry answers the raw manifest but not .Manifest.Digest: a hash
        # of the raw text may name nothing pullable, so the stamp refuses.
        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true", FAKE_DOCKER_NO_FORMAT="1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Failed to read the digest", proc.stderr)

    def test_a_line_that_publishes_fewer_profile_images_records_only_those(self):
        common = pathlib.Path(self.repo_dir) / "scripts" / "release" / "common.sh"
        common.parent.mkdir(parents=True, exist_ok=True)
        listed = [img for img in MOCK_REQUIRED_RELEASE_IMAGES if img not in _OLDER_LINE_UNPUBLISHED]
        common.write_text("REQUIRED_RELEASE_IMAGES=(\n" + "".join(f'  "{img}"\n' for img in listed) + ")\n")
        self.git("add", ".")
        self.git("commit", "-m", "chore: an older line's image list")
        self.head = self.git("rev-parse", "HEAD").stdout.strip()
        unpublished = " ".join(_OLDER_LINE_UNPUBLISHED)

        proc = self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true", FAKE_DOCKER_FAIL=unpublished)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recorded = self.git("show", f"{MOCK_TARGET_RELEASE_TAG}:{_DIGESTS_FILE}").stdout
        for img in _STAMPED_IMAGES:
            if img in _OLDER_LINE_UNPUBLISHED:
                self.assertNotIn(f"  {img}:", recorded, img)
            else:
                self.assertIn(f"  {img}: {_expected_digest(img)}\n", recorded, img)
        commit = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        proc = self._verify(commit, FAKE_DOCKER_FAIL=unpublished)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_the_verify_step_accepts_an_index_that_lists_the_recorded_digest(self):
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        commit = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        proc = self._verify(
            commit, FAKE_DOCKER_PROMOTED_TAG=MOCK_TARGET_RELEASE_TAG, FAKE_DOCKER_SALT="-index", FAKE_DOCKER_INDEX="1"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("lists sha256:", proc.stdout)

    def test_the_verify_step_checks_every_release_registry(self):
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        commit = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        extra = "registry.example.test/kube-agents"
        same = self._verify(commit, ADDITIONAL_RELEASE_REGISTRY_PREFIX=extra)
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertIn(f"{extra}/a2a-worker:{MOCK_TARGET_RELEASE_TAG} is sha256:", same.stdout)
        moved = self._verify(commit, ADDITIONAL_RELEASE_REGISTRY_PREFIX=extra, FAKE_DOCKER_SALT_PREFIX=extra)
        self.assertNotEqual(moved.returncode, 0)
        self.assertIn(f"{extra}/a2a-worker:{MOCK_TARGET_RELEASE_TAG} is 'sha256:", moved.stderr)

    def test_the_verify_step_fails_for_another_versions_digest_file(self):
        self.assertEqual(self._tag(RELEASE_STAMP_IMAGE_DIGESTS="true").returncode, 0)
        commit = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        script = f'source "{_COMMON_SH}"; verify_release_image_digests "9.9.9" "{commit}"'
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=self.repo_dir, env=self._env())
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("is not for 9.9.9", proc.stderr)

    def test_the_verify_step_fails_without_a_digest_file(self):
        self.assertEqual(self._tag().returncode, 0)
        commit = self.git("rev-parse", f"{MOCK_TARGET_RELEASE_TAG}^{{commit}}").stdout.strip()
        proc = self._verify(commit)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("carries no", proc.stderr)


if __name__ == "__main__":
    unittest.main()
