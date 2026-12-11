"""Tests for the copy of the third-party images into the scan repository.

mirror-third-party-images.yml reads the images.json of a branch or a tag with
scripts/release/read_scan_image_inventory.sh, then runs
scripts/mirror_images.sh on it with the `third-party` origin and a destination
that a repository variable names. The first class runs the mirror script with
a mock `crane` that records each call; the second runs the inventory script
against a local bare repository; the third holds the workflow's wiring.
"""

import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

from tests.testing.common import create_minimal_tools_bin, get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "mirror_images.sh"
_INVENTORY_SCRIPT = _REPO_ROOT / "scripts" / "release" / "read_scan_image_inventory.sh"
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "mirror-third-party-images.yml"
_INVENTORY = _REPO_ROOT / "images.json"
_TAGS_ENV = _REPO_ROOT / "tags.env"

_PREFIX = "us-docker.pkg.dev/mock-project/mock-scan"
_HUB_MIRROR = "mirror.example.com"
_HUB = "docker.io/"
_THIRD_PARTY = "third-party"
_BUILD_TIME_ORIGIN = "build-time"
_DIGEST = "sha256:" + "a" * 64
# What the mock registry answers for the digest of a tag.
_TAG_DIGEST = "sha256:" + "b" * 64

_PINNED_HUB = {"name": "hub-pinned", "repository": "docker.io/library/nats", "tag": f"2.14.10-alpine@{_DIGEST}"}
_TAGGED_HUB = {"name": "hub-tagged", "repository": "docker.io/fluent/fluent-bit", "tag": "5.2.1"}
_PINNED_OTHER = {"name": "other-pinned", "repository": "ghcr.io/vectorize-io/hindsight-api", "tag": f"0.10.3@{_DIGEST}"}
_FIRST_PARTY = {"name": "platform-agent", "repository": "ghcr.io/gke-labs/kube-agents/platform-agent"}
_BUILD_TIME = {"name": "envoy", "repository": "docker.io/envoyproxy/envoy", "tag": "v1.39.6"}

# Records each call as `<verb> <arguments>` and fails a call whose verb and
# first argument the FAILS file names. `digest` prints the digest of a tag.
_MOCK_CRANE = """#!/bin/bash
echo "$*" >> "{log}"
if grep -qxF -- "$1 $2" "{fails}"; then exit 1; fi
case "$1" in
  copy | manifest) exit 0 ;;
  digest) echo "{tag_digest}" ;;
  *) exit 2 ;;
esac
"""
_COPY = "copy"
_DIGEST_VERB = "digest"
_MANIFEST = "manifest"


def _source(entry):
    return f"{entry['repository']}:{entry['tag']}"


def _destination(entry):
    return f"{_PREFIX}/{entry['name']}:{entry['tag'].split('@')[0]}"


def _mirrored(entry):
    """The reference in the mirror: the pin's digest, or the one the tag resolves to."""
    source = _source(entry)[len(_HUB) :]
    if "@" in source:
        return f"{_HUB_MIRROR}/{source}"
    return f"{_HUB_MIRROR}/{source.rsplit(':', 1)[0]}@{_TAG_DIGEST}"


class MirrorThirdPartyImagesScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.bin_dir = create_minimal_tools_bin(self.root)
        (self.bin_dir / "jq").symlink_to(shutil.which("jq"))
        self.log = self.root / "crane.log"
        self.log.write_text("")
        self.fails = self.root / "fails"
        self.fails.write_text("")
        crane = self.bin_dir / "crane"
        crane.write_text(_MOCK_CRANE.format(log=self.log, fails=self.fails, tag_digest=_TAG_DIGEST))
        crane.chmod(0o755)
        self.inventory = self.root / "images.json"
        self._inventory(
            {**_PINNED_HUB, "origin": _THIRD_PARTY},
            {**_TAGGED_HUB, "origin": _THIRD_PARTY},
            {**_PINNED_OTHER, "origin": _THIRD_PARTY},
            {**_FIRST_PARTY, "origin": "first-party", "tagPolicy": "release"},
            {**_BUILD_TIME, "origin": _BUILD_TIME_ORIGIN},
        )

    def _inventory(self, *entries):
        self.inventory.write_text(json.dumps({"images": list(entries)}))

    def _fail(self, verb, reference):
        with self.fails.open("a") as fails:
            fails.write(f"{verb} {reference}\n")

    def _run(self, *args, **env):
        overrides = {
            "PATH": str(self.bin_dir),
            "IMAGES_JSON": str(self.inventory),
            "MIRROR_PREFIX": _PREFIX,
            "INCLUDE": _THIRD_PARTY,
        }
        overrides.update(env)
        return subprocess.run(
            ["bash", str(_SCRIPT), *args],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(
                overrides=overrides,
                absent=("DOCKER_HUB_MIRROR", "DRY_RUN", "MIRROR_THIRD_PARTY_PREFIX", "IMAGE_TAG"),
            ),
            cwd=str(_REPO_ROOT),
        )

    def _calls(self, verb):
        calls = [line.split(" ") for line in self.log.read_text().splitlines()]
        return [tuple(call[1:]) for call in calls if call[0] == verb]

    def _copies(self):
        return self._calls(_COPY)

    def test_only_the_third_party_images_are_copied_under_their_names(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._copies(),
            [(_source(entry), _destination(entry)) for entry in (_PINNED_HUB, _TAGGED_HUB, _PINNED_OTHER)],
        )
        self.assertEqual(self._calls(_DIGEST_VERB), [])
        self.assertEqual(self._calls(_MANIFEST), [])

    def test_a_docker_hub_image_is_read_from_the_mirror_by_digest(self):
        """The pin's digest, or for a tag the digest Docker Hub gives for it:
        a tag in the mirror can be days old. No image of another registry."""
        proc = self._run(DOCKER_HUB_MIRROR=_HUB_MIRROR)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._copies(),
            [
                (_mirrored(_PINNED_HUB), _destination(_PINNED_HUB)),
                (_mirrored(_TAGGED_HUB), _destination(_TAGGED_HUB)),
                (_source(_PINNED_OTHER), _destination(_PINNED_OTHER)),
            ],
        )
        self.assertEqual(self._calls(_DIGEST_VERB), [(_source(_TAGGED_HUB),)])

    def test_a_tag_whose_digest_docker_hub_does_not_give_is_read_from_docker_hub(self):
        self._fail(_DIGEST_VERB, _source(_TAGGED_HUB))
        proc = self._run(DOCKER_HUB_MIRROR=_HUB_MIRROR)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._copies()[1], (_source(_TAGGED_HUB), _destination(_TAGGED_HUB)))

    def test_an_image_the_mirror_cannot_serve_is_read_from_docker_hub(self):
        self._fail(_COPY, _mirrored(_PINNED_HUB))
        self._fail(_COPY, _mirrored(_TAGGED_HUB))
        proc = self._run(DOCKER_HUB_MIRROR=_HUB_MIRROR + "/")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._copies()[:4],
            [
                (_mirrored(_PINNED_HUB), _destination(_PINNED_HUB)),
                (_source(_PINNED_HUB), _destination(_PINNED_HUB)),
                (_mirrored(_TAGGED_HUB), _destination(_TAGGED_HUB)),
                (_source(_TAGGED_HUB), _destination(_TAGGED_HUB)),
            ],
        )

    def test_a_copy_that_fails_fails_the_run_after_the_other_copies(self):
        self._fail(_COPY, _source(_PINNED_HUB))
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        self.assertIn(_PINNED_HUB["name"], proc.stderr)
        self.assertEqual(len(self._copies()), 3)

    def test_read_back_reads_the_manifest_of_each_destination(self):
        """A copy of an image that is already there reads nothing; this does."""
        proc = self._run("--read-back")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._calls(_MANIFEST),
            [(_destination(entry),) for entry in (_PINNED_HUB, _TAGGED_HUB, _PINNED_OTHER)],
        )

    def test_a_destination_that_cannot_be_read_back_fails_the_run(self):
        self._fail(_MANIFEST, _destination(_TAGGED_HUB))
        proc = self._run("--read-back")
        self.assertEqual(proc.returncode, 1)
        self.assertIn(_TAGGED_HUB["name"], proc.stderr)
        self.assertEqual(len(self._calls(_MANIFEST)), 3)

    def test_a_copy_that_fails_is_not_read_back(self):
        self._fail(_COPY, _source(_PINNED_HUB))
        proc = self._run("--read-back")
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn((_destination(_PINNED_HUB),), self._calls(_MANIFEST))

    def test_a_dry_run_copies_nothing(self):
        proc = self._run("--dry-run", "--read-back", DOCKER_HUB_MIRROR=_HUB_MIRROR)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.log.read_text(), "")
        self.assertIn(_destination(_PINNED_HUB), proc.stdout)

    def test_a_name_that_is_not_one_path_segment_is_refused(self):
        """`../../other/repo` would put the copy in another repository."""
        for name in ("../../other/repo", "other/repo", "..", "Upper", "-flag", ""):
            with self.subTest(name=name):
                self.log.write_text("")
                self._inventory(
                    {**_PINNED_OTHER, "name": name, "origin": _THIRD_PARTY},
                    {**_TAGGED_HUB, "origin": _THIRD_PARTY},
                )
                proc = self._run()
                self.assertEqual(proc.returncode, 1)
                self.assertIn("is not an image name", proc.stderr)
                self.assertEqual(self._copies(), [(_source(_TAGGED_HUB), _destination(_TAGGED_HUB))])

    def _tag_from(self, file, key):
        self._inventory({"name": "base", "repository": "docker.io/library/base", "origin": _BUILD_TIME_ORIGIN, "tagFrom": {"file": file, "key": key}})
        return self._run(INCLUDE=_BUILD_TIME_ORIGIN)

    def test_a_tag_from_key_is_text_and_never_a_program(self):
        """GNU sed runs a command for `e`; the key went into a sed program."""
        marker = self.root / "ran"
        for key in (f"x/y/;1e touch {marker};s/a", "HERMES_AGENT_TAG=", "A B", "", "1KEY"):
            with self.subTest(key=key):
                proc = self._tag_from("tags.env", key)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("is not a variable name", proc.stderr)
                self.assertFalse(marker.exists())
                self.assertEqual(self._copies(), [])

    def test_a_tag_from_file_outside_the_repository_is_refused(self):
        outside = self.root / "outside.env"
        outside.write_text("KEY=stolen\n")
        for file in (f"../{self.root.name}/outside.env", str(outside), "a/../../x", "..", "a b"):
            with self.subTest(file=file):
                proc = self._tag_from(file, "KEY")
                self.assertEqual(proc.returncode, 1)
                self.assertIn("is not a path inside the repository", proc.stderr)
                self.assertNotIn("stolen", proc.stdout + proc.stderr)
                self.assertEqual(self._copies(), [])

    def test_the_tag_from_of_the_tree_still_resolves(self):
        """The Hermes pin of tags.env: the last line of the key, whole."""
        pins = [line.split("=", 1)[1] for line in _TAGS_ENV.read_text().splitlines() if line.startswith("HERMES_AGENT_TAG=")]
        proc = self._run("--dry-run", IMAGES_JSON=str(_INVENTORY), INCLUDE=_BUILD_TIME_ORIGIN)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"docker.io/nousresearch/hermes-agent:{pins[-1]}\n", proc.stdout)

    def test_the_inventory_of_the_tree_gives_one_destination_for_each_third_party_entry(self):
        """Two entries with one destination would overwrite each other's tag."""
        entries = [e for e in json.loads(_INVENTORY.read_text())["images"] if e["origin"] == _THIRD_PARTY]
        self.assertTrue(entries)
        proc = self._run("--dry-run", IMAGES_JSON=str(_INVENTORY))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        destinations = [line.split()[1] for line in proc.stdout.splitlines() if line.strip().startswith("-> ")]
        self.assertEqual(sorted(destinations), sorted(_destination(entry) for entry in entries))
        self.assertEqual(len(set(destinations)), len(entries))


_MOCK_GH = """#!/bin/bash
[ -n "{newest}" ] || exit 1
echo "{newest}"
"""
_RELEASE = "1.2.3"
_BRANCH = "main"
_SIDE_BRANCH = "release/1.2"
_PULL_REF = "refs/pull/1/head"


def _inventory_json(*names, **extra):
    return json.dumps({"images": [{"name": name, "origin": _THIRD_PARTY, "repository": f"quay.io/x/{name}", "tag": "v1", **extra} for name in names]})


class ReadScanImageInventoryTest(unittest.TestCase):
    """The inventory comes from a branch or a tag of the remote, and from nothing else."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.bin_dir = create_minimal_tools_bin(self.root)
        (self.bin_dir / "jq").symlink_to(shutil.which("jq"))
        self.env = get_isolated_test_env(
            overrides={"PATH": str(self.bin_dir)}, absent=("INVENTORY_REF", "PUBLISHED_RELEASE", "INVENTORY_REMOTE", "INCLUDE")
        )
        self.remote = self.root / "remote.git"
        self.seed = self.root / "seed"
        self._git(self.root, "init", "--quiet", "--bare", "--initial-branch", _BRANCH, str(self.remote))
        self._git(self.root, "init", "--quiet", "--initial-branch", _BRANCH, str(self.seed))
        self._git(self.seed, "remote", "add", "origin", str(self.remote))
        # The release, then the head of the branch, then a line, then a commit
        # that only a pull request ref and its SHA reach.
        self._commit(_inventory_json("from-release"))
        self._git(self.seed, "tag", _RELEASE)
        self._commit(_inventory_json("from-branch"))
        self._git(self.seed, "push", "--quiet", "origin", _BRANCH, _RELEASE)
        self._commit(_inventory_json("from-line"))
        self._git(self.seed, "push", "--quiet", "origin", f"HEAD:refs/heads/{_SIDE_BRANCH}")
        self.fork_sha = self._commit(_inventory_json("from-fork"))
        self._git(self.seed, "push", "--quiet", "origin", f"HEAD:{_PULL_REF}")
        self.work = self.root / "work"
        self._git(self.root, "clone", "--quiet", "--depth", "1", f"file://{self.remote}", str(self.work))
        self.output = self.root / "out" / "images.json"
        self.output.parent.mkdir()
        self.github_env = self.root / "github_env"

    def _git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=str(cwd), env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def _commit(self, inventory):
        (self.seed / "images.json").write_text(inventory)
        self._git(self.seed, "add", "images.json")
        self._git(self.seed, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "inventory")
        return self._git(self.seed, "rev-parse", "HEAD")

    def _push_inventory(self, inventory, ref):
        self._commit(inventory)
        self._git(self.seed, "push", "--quiet", "--force", "origin", f"HEAD:{ref}")

    def _read(self, ref=None, release=None, newest="", include=_THIRD_PARTY):
        gh = self.bin_dir / "gh"
        gh.write_text(_MOCK_GH.format(newest=newest))
        gh.chmod(0o755)
        env = dict(self.env, GITHUB_ENV=str(self.github_env), GITHUB_REPOSITORY="gke-labs/kube-agents")
        if include is not None:
            env["INCLUDE"] = include
        if ref is not None:
            env["INVENTORY_REF"] = ref
        if release is not None:
            env["PUBLISHED_RELEASE"] = release
        self.github_env.write_text("")
        if self.output.exists():
            self.output.unlink()
        return subprocess.run(["bash", str(_INVENTORY_SCRIPT), str(self.output)], cwd=str(self.work), env=env, capture_output=True, text=True)

    def _names(self):
        return [entry["name"] for entry in json.loads(self.output.read_text())["images"]]

    def test_the_tag_of_a_published_release(self):
        proc = self._read(release=_RELEASE, newest="9.9.9")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._names(), ["from-release"])
        self.assertEqual(self.github_env.read_text(), f"IMAGES_JSON={self.output}\n")

    def test_the_input_of_a_dispatch_wins_and_can_be_a_branch(self):
        for ref, name in ((_BRANCH, "from-branch"), (_SIDE_BRANCH, "from-line"), (_RELEASE, "from-release")):
            with self.subTest(ref=ref):
                proc = self._read(ref=ref, release=_RELEASE)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self._names(), [name])

    def test_no_ref_reads_the_newest_release(self):
        proc = self._read(ref="", release="", newest=_RELEASE)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._names(), ["from-release"])

    def test_no_ref_and_no_answer_from_github_fails(self):
        proc = self._read()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("newest release", proc.stdout)
        self.assertFalse(self.output.exists())

    def test_a_ref_that_is_no_branch_and_no_tag_is_refused(self):
        """A pull request head and a commit can hold the commit of a fork."""
        refused = (_PULL_REF, "pull/1/head", self.fork_sha, self.fork_sha[:12], "-main", "--upload-pack=x", "HEAD", "ma*", "main:main", "+main", "main x", "no-such-branch")
        for ref in refused:
            with self.subTest(ref=ref):
                proc = self._read(ref=ref)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("::error title=Image inventory not read::", proc.stdout)
                self.assertFalse(self.output.exists())
                self.assertEqual(self.github_env.read_text(), "")

    def test_a_ref_that_is_not_a_name_is_refused_before_the_remote_is_asked(self):
        for ref in ("-main", "--upload-pack=x", "ma*", "main:main", "+main", "main x", "refs/heads/../main;x"):
            with self.subTest(ref=ref):
                proc = self._read(ref=ref)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("is not the name of a branch or a tag", proc.stdout)

    def test_the_newest_release_goes_through_the_same_check(self):
        proc = self._read(newest=_PULL_REF)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(self.output.exists())

    def test_a_name_that_is_a_branch_and_a_tag_is_refused(self):
        self._git(self.seed, "push", "--quiet", "origin", f"HEAD:refs/heads/{_RELEASE}")
        proc = self._read(ref=_RELEASE)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("a branch and a tag", proc.stdout)

    def test_a_ref_under_another_namespace_that_ends_the_same_way_is_not_taken(self):
        """`git ls-remote` matches the end of a name: refs/pull/refs/heads/x is no branch."""
        self._git(self.seed, "push", "--quiet", "origin", "HEAD:refs/pull/refs/heads/hidden")
        proc = self._read(ref="hidden")
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(self.output.exists())

    def test_an_entry_that_can_change_what_the_copy_does_is_refused(self):
        cases = {
            "tagFrom": _inventory_json("a", tagFrom={"file": "tags.env", "key": "K"}),
            "name with a path": _inventory_json("../../other/repo"),
            "name with a slash": _inventory_json("a/b"),
            "no tag": json.dumps({"images": [{"name": "a", "origin": _THIRD_PARTY, "repository": "quay.io/x/a"}]}),
            "no repository": json.dumps({"images": [{"name": "a", "origin": _THIRD_PARTY, "tag": "v1"}]}),
            "no entry of the origin": json.dumps({"images": [{"name": "a", "origin": "first-party"}]}),
        }
        for label, inventory in cases.items():
            with self.subTest(label):
                self._push_inventory(inventory, "refs/heads/bad")
                proc = self._read(ref="bad")
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertFalse(self.output.exists())
                self.assertEqual(self.github_env.read_text(), "")

    def test_an_entry_of_an_origin_that_is_not_copied_is_not_checked(self):
        inventory = json.loads(_inventory_json("a"))
        inventory["images"].append({"name": "base", "origin": _BUILD_TIME_ORIGIN, "repository": "docker.io/x/base", "tagFrom": {"file": "tags.env", "key": "K"}})
        self._push_inventory(json.dumps(inventory), "refs/heads/good")
        proc = self._read(ref="good")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_inventory_of_the_tree_passes_the_entry_rules(self):
        self._push_inventory(_INVENTORY.read_text(), "refs/heads/tree")
        proc = self._read(ref="tree")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_origins_to_copy_are_required(self):
        proc = self._read(ref=_BRANCH, include=None)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(self.output.exists())


class MirrorThirdPartyImagesWorkflowTest(unittest.TestCase):
    """mirror-third-party-images.yml: when it runs, as what, and what it runs."""

    _PREFIX_VARIABLE = "vars.THIRD_PARTY_SCAN_REGISTRY_PREFIX"
    _PREFIX_EXPRESSION = "${{ vars.THIRD_PARTY_SCAN_REGISTRY_PREFIX }}"
    _HOST_EXPRESSION = "${{ steps.registry.outputs.third_party_scan }}"
    _RELEASE_WORKFLOW = "release-publish.yml"

    @classmethod
    def setUpClass(cls):
        import yaml

        cls.text = _WORKFLOW.read_text()
        cls.doc = yaml.safe_load(cls.text)
        cls.on = cls.doc.get("on", cls.doc.get(True))
        cls.job = cls.doc["jobs"]["mirror"]
        cls.steps = {step["name"]: step for step in cls.job["steps"]}
        cls.release = (_WORKFLOW.parent / cls._RELEASE_WORKFLOW).read_text()

    def test_a_release_a_schedule_and_a_dispatch_start_it(self):
        self.assertEqual(sorted(self.on), ["release", "schedule", "workflow_dispatch"])
        self.assertEqual(self.on["release"]["types"], ["published"])

    def test_no_release_step_waits_for_it(self):
        """A copy that fails stops no release: the release workflow does not name this one."""
        self.assertNotIn(_WORKFLOW.name, self.release)
        self.assertNotIn("THIRD_PARTY_SCAN_REGISTRY_PREFIX", self.release)

    def test_it_runs_in_this_repository_and_only_with_a_destination(self):
        condition = self.job["if"]
        self.assertIn("github.repository == 'gke-labs/kube-agents'", condition)
        self.assertIn(f"{self._PREFIX_VARIABLE} != ''", condition)
        self.assertNotIn("||", condition)

    def test_the_destination_is_the_variable_and_nothing_in_the_file(self):
        """The file names the Docker Hub cache and no destination registry."""
        copy = self.steps["Copy the images"]
        self.assertEqual(copy["env"]["MIRROR_PREFIX"], self._PREFIX_EXPRESSION)
        self.assertNotIn("MIRROR_THIRD_PARTY_PREFIX", self.text)
        self.assertNotIn("pkg.dev/", self.text.replace("<location>-docker.pkg.dev/<project>", ""))

    def test_it_copies_the_third_party_origin_with_the_mirror_script(self):
        copy = self.steps["Copy the images"]
        self.assertEqual(copy["run"].strip(), "./scripts/mirror_images.sh --read-back")
        self.assertEqual(copy["env"]["INCLUDE"], "${{ env.MIRRORED_ORIGINS }}")
        self.assertEqual(self.doc["env"]["MIRRORED_ORIGINS"], _THIRD_PARTY)

    def test_crane_is_installed_before_the_copy(self):
        """Without crane the script takes docker, which copies one platform."""
        names = list(self.steps)
        self.assertLess(names.index("Install crane"), names.index("Copy the images"))
        self.assertIn("sha256sum -c", self.steps["Install crane"]["run"])

    def test_the_login_goes_to_the_host_the_script_checked(self):
        login = self.steps["Log in to Google Artifact Registry"]
        self.assertEqual(login["with"]["registry"], self._HOST_EXPRESSION)
        resolve = self.steps["Resolve the Artifact Registry host"]
        self.assertEqual(resolve["id"], "registry")
        self.assertIn("./scripts/release/resolve_artifact_registry_hosts.sh", resolve["run"])
        self.assertEqual(self.job["env"]["THIRD_PARTY_SCAN_REGISTRY_PREFIX"], self._PREFIX_EXPRESSION)

    def test_docker_hub_is_read_through_the_mirror(self):
        self.assertEqual(self.doc["env"]["DOCKER_HUB_MIRROR"], "mirror.gcr.io")

    def test_each_inventory_is_its_own_group_and_no_running_copy_is_cancelled(self):
        """One group for all would keep one queued run: of two releases
        published during a run, the first would lose its copy."""
        concurrency = self.doc["concurrency"]
        self.assertEqual(
            concurrency["group"],
            "${{ github.workflow }}-${{ github.event.release.tag_name || inputs.inventory_ref || 'newest' }}",
        )
        self.assertIs(concurrency["cancel-in-progress"], False)

    def test_the_job_can_get_a_google_token_and_nothing_more(self):
        self.assertEqual(self.job["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        auth = self.steps["Authenticate to Google Cloud"]
        self.assertEqual(auth["id"], "auth")
        self.assertEqual(auth["with"]["token_format"], "access_token")
        login = self.steps["Log in to Google Artifact Registry"]
        self.assertEqual(login["with"]["password"], "${{ steps.auth.outputs.access_token }}")

    def test_the_steps_run_in_the_order_the_copy_needs(self):
        """The host is checked before the login that sends a token to it, and
        the inventory, crane and the login are there before the copy."""
        names = list(self.steps)
        order = [
            "Checkout code",
            "Resolve the Artifact Registry host",
            "Authenticate to Google Cloud",
            "Log in to Google Artifact Registry",
            "Copy the images",
        ]
        self.assertEqual([name for name in names if name in order], order)
        self.assertLess(names.index("Read the image inventory"), names.index("Copy the images"))
        self.assertEqual(names[-1], "Copy the images")

    def test_the_checkout_keeps_no_credential(self):
        self.assertIs(self.steps["Checkout code"]["with"]["persist-credentials"], False)
        self.assertNotIn("ref", self.steps["Checkout code"]["with"])

    def test_a_registry_that_is_not_artifact_registry_fails_the_run(self):
        """The script writes nothing for another kind of registry; this workflow has no other destination."""
        run = self.steps["Resolve the Artifact Registry host"]["run"]
        lines = [line.strip() for line in run.splitlines()]
        check = lines.index("if ! grep -q '^third_party_scan=' \"${GITHUB_OUTPUT}\"; then")
        self.assertLess(lines.index("./scripts/release/resolve_artifact_registry_hosts.sh"), check)
        self.assertEqual(lines[check + 2 : check + 4], ["exit 1", "fi"])

    def test_the_inventory_step_is_the_script_with_the_event_values_as_environment(self):
        step = self.steps["Read the image inventory"]
        self.assertEqual(step["run"].strip(), './scripts/release/read_scan_image_inventory.sh "${RUNNER_TEMP}/images.json"')
        self.assertEqual(
            step["env"],
            {
                "GH_TOKEN": "${{ github.token }}",
                "PUBLISHED_RELEASE": "${{ github.event.release.tag_name }}",
                "INVENTORY_REF": "${{ inputs.inventory_ref }}",
                "INCLUDE": "${{ env.MIRRORED_ORIGINS }}",
            },
        )

    def test_no_command_holds_a_value_of_the_event(self):
        """A value of a dispatch or of a release in a `run:` is a command of whoever wrote it."""
        for name, step in self.steps.items():
            with self.subTest(step=name):
                self.assertNotIn("${{", step.get("run", ""))


if __name__ == "__main__":
    unittest.main()
