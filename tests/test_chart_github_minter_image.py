"""The chart renders the GitHub token minter as an image this project builds.

The minter is abcxyz/github-token-minter compiled from source
(deploy/github-token-minter/Dockerfile) and published beside the other images
of a release. So its reference follows the rules of those images and not the
rules of an image the project does not build:

- the repository is the `images.json` entry's, and the tag is
  `githubMinter.image.tag`, else the operator image's tag, else the agent
  image's tag, else the chart's appVersion. The operator image's tag is
  first because a staged upgrade moves it with the chart, and the agent
  image's tag later: a release older than this image has no minter at the
  agent image's tag;
- `global.imageRegistry` moves it to the mirror under the entry's name, which
  is where `make mirror-images` writes it, and
  `global.thirdPartyImageRegistry` does not move it;
- a repository or a tag the install sets is rendered as written, an integer
  tag included (`--set` gives the template an int64 and a values file a
  float64), unless `global.imageRegistry` is set: the mirror then replaces
  the registry and path of a repository the install sets too, as it does for
  each image this project builds.

Run: python3 -m unittest discover -s tests -p 'test_chart_github_minter_image.py' -v
"""

import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_INVENTORY = _REPO_ROOT / "images.json"
_HELM = shutil.which("helm")

_ENTRY_NAME = "github-token-minter"
_FIRST_PARTY = "first-party"
_RELEASE_TAG_POLICY = "release"
_OVERRIDE = "GITHUB_MINTER_IMAGE"
_DEPLOYMENT = "github-token-minter"
_CONTAINER = "token-minter"
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    "--set", "githubMinter.enabled=true",
    "--set", "githubMinter.org=ci-org",
    "--set", "githubMinter.repo=ci-repo",
]
_MIRROR = "registry.example.invalid/mirror"
_THIRD_PARTY_MIRROR = "registry.example.invalid/third-party"
_OWN_REPOSITORY = "registry.example.invalid/own/minter"
_AGENT_TAG = "v7.7.7"
_OWN_TAG = "v9.9.9"
_OPERATOR_TAG = "v8.8.8"
# A digest of another image's manifest, and one of the minter's own.
_OTHER_IMAGE_DIGEST = "sha256:" + "a" * 64
_OWN_DIGEST = "sha256:" + "b" * 64
_INTEGER_TAG = 20261201


def _entry() -> dict:
    images = json.loads(_INVENTORY.read_text())["images"]
    return next(image for image in images if image["name"] == _ENTRY_NAME)


def _app_version() -> str:
    return str(yaml.safe_load((_CHART / "Chart.yaml").read_text())["appVersion"])


def _minter_image(*args) -> str:
    cmd = [_HELM, "template", "test-release", str(_CHART), *_REQUIRED, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"helm template failed with {args}:\n{proc.stderr}")
    images = []
    for doc in yaml.safe_load_all(proc.stdout):
        if not doc or doc.get("kind") != "Deployment" or doc["metadata"]["name"] != _DEPLOYMENT:
            continue
        images += [c["image"] for c in doc["spec"]["template"]["spec"]["containers"] if c["name"] == _CONTAINER]
    if len(images) != 1:
        raise AssertionError(f"expected one {_CONTAINER} container in Deployment/{_DEPLOYMENT}, got {images}")
    return images[0]


class InventoryEntryTest(unittest.TestCase):
    def test_the_entry_is_a_release_image_of_this_project(self):
        entry = _entry()
        self.assertEqual(entry["origin"], _FIRST_PARTY)
        self.assertEqual(entry["tagPolicy"], _RELEASE_TAG_POLICY)
        self.assertEqual(entry["override"], _OVERRIDE)
        self.assertNotIn("tag", entry)
        self.assertEqual(entry["repository"].rsplit("/", 1)[-1], _ENTRY_NAME)


@unittest.skipIf(_HELM is None, "helm is required for chart template rendering tests")
class GithubMinterImageTest(unittest.TestCase):
    def setUp(self):
        self.repository = _entry()["repository"]

    def test_default_render_is_the_inventory_repository_at_the_app_version(self):
        self.assertEqual(_minter_image(), f"{self.repository}:{_app_version()}")

    def test_the_tag_follows_the_agent_image(self):
        image = _minter_image("--set", f"platformAgent.deployment.image.tag={_AGENT_TAG}")
        self.assertEqual(image, f"{self.repository}:{_AGENT_TAG}")

    def test_the_operator_tag_wins_over_the_agent_image(self):
        """The state after `upgrade.sh --upgrade-mode=operator`: a new operator tag, the earlier agent tag."""
        image = _minter_image(
            "--set", f"operator.image.tag={_OPERATOR_TAG}",
            "--set", f"platformAgent.deployment.image.tag={_AGENT_TAG}",
        )
        self.assertEqual(image, f"{self.repository}:{_OPERATOR_TAG}")

    def test_a_digest_of_the_operator_image_does_not_come_with_its_tag(self):
        """The digest names the operator manifest: with it, each minter pod would fail its pull."""
        image = _minter_image(
            "--set", f"operator.image.tag={_OPERATOR_TAG}@{_OTHER_IMAGE_DIGEST}",
        )
        self.assertEqual(image, f"{self.repository}:{_OPERATOR_TAG}")

    def test_a_digest_of_the_agent_image_does_not_come_with_its_tag(self):
        image = _minter_image(
            "--set", f"platformAgent.deployment.image.tag={_AGENT_TAG}@{_OTHER_IMAGE_DIGEST}",
        )
        self.assertEqual(image, f"{self.repository}:{_AGENT_TAG}")

    def test_a_digest_in_its_own_tag_stays(self):
        image = _minter_image(
            "--set", f"operator.image.tag={_OPERATOR_TAG}@{_OTHER_IMAGE_DIGEST}",
            "--set", f"githubMinter.image.tag={_OWN_TAG}@{_OWN_DIGEST}",
        )
        self.assertEqual(image, f"{self.repository}:{_OWN_TAG}@{_OWN_DIGEST}")

    def test_its_own_tag_wins_over_the_operator_and_agent_images(self):
        image = _minter_image(
            "--set", f"operator.image.tag={_OPERATOR_TAG}",
            "--set", f"platformAgent.deployment.image.tag={_AGENT_TAG}",
            "--set", f"githubMinter.image.tag={_OWN_TAG}",
        )
        self.assertEqual(image, f"{self.repository}:{_OWN_TAG}")

    def test_its_own_tag_wins_over_the_agent_image(self):
        image = _minter_image(
            "--set", f"platformAgent.deployment.image.tag={_AGENT_TAG}",
            "--set", f"githubMinter.image.tag={_OWN_TAG}",
        )
        self.assertEqual(image, f"{self.repository}:{_OWN_TAG}")

    def test_the_image_registry_moves_it_to_the_mirror_under_the_entry_name(self):
        image = _minter_image("--set", f"global.imageRegistry={_MIRROR}")
        self.assertEqual(image, f"{_MIRROR}/{_ENTRY_NAME}:{_app_version()}")

    def test_the_third_party_registry_does_not_move_it(self):
        image = _minter_image("--set", f"global.thirdPartyImageRegistry={_THIRD_PARTY_MIRROR}")
        self.assertEqual(image, f"{self.repository}:{_app_version()}")

    def test_a_repository_and_tag_the_install_sets_are_rendered_as_written(self):
        image = _minter_image(
            "--set", f"githubMinter.image.repository={_OWN_REPOSITORY}",
            "--set", f"githubMinter.image.tag={_OWN_TAG}",
        )
        self.assertEqual(image, f"{_OWN_REPOSITORY}:{_OWN_TAG}")

    def test_the_image_registry_also_moves_a_repository_the_install_sets(self):
        image = _minter_image(
            "--set", f"githubMinter.image.repository={_OWN_REPOSITORY}",
            "--set", f"githubMinter.image.tag={_OWN_TAG}",
            "--set", f"global.imageRegistry={_MIRROR}",
        )
        self.assertEqual(image, f"{_MIRROR}/{_OWN_REPOSITORY.rsplit('/', 1)[-1]}:{_OWN_TAG}")

    def test_an_integer_tag_from_set_is_rendered_as_written(self):
        """`--set …tag=20261201` reaches the template as an int64."""
        image = _minter_image("--set", f"githubMinter.image.tag={_INTEGER_TAG}")
        self.assertEqual(image, f"{self.repository}:{_INTEGER_TAG}")

    def test_an_integer_tag_from_a_values_file_is_rendered_as_written(self):
        """A values file gives a float64; the tag must not come out as 2.0261201e+07."""
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "values.yaml"
            path.write_text(yaml.safe_dump({"githubMinter": {"image": {"tag": _INTEGER_TAG}}}))
            self.assertEqual(_minter_image("-f", str(path)), f"{self.repository}:{_INTEGER_TAG}")


if __name__ == "__main__":
    unittest.main()
