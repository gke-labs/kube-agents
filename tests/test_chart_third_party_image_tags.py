"""The chart renders LiteLLM, fluent-bit and the GitHub token minter through
`kube-agents.thirdPartyImage`: the inventory's pin (tag@sha256:<digest>) on the
upstream registry, the tag alone under `global.thirdPartyImageRegistry`, and a
tag the install sets as it is written, an integer included.

`values.schema.json` allows an integer `tag` for each of the three. `--set`
gives the template an int64 and a values file a float64, and neither may reach
`printf "%s"` or `splitList` as a number: the first writes `%!s(int64=5)` and
the second fails the render.

Run: python3 -m unittest discover -s tests -p 'test_chart_third_party_image_tags.py' -v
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

_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    "--set", "githubMinter.enabled=true",
    "--set", "githubMinter.org=ci-org",
    "--set", "githubMinter.repo=ci-repo",
]
_MIRROR = "registry.example.invalid/mirror"
_MIRRORED = ["--set", f"global.imageRegistry={_MIRROR},global.thirdPartyImageRegistry={_MIRROR}"]

# The three images, by images.json entry name: the values key of each, and
# where its reference is in the render.
_VALUES_KEYS = {
    "litellm": "litellm.image",
    "fluent-bit": "fluentBit.image",
    "github-token-minter-server": "githubMinter.image",
}
_LITELLM_DEPLOYMENT = "litellm"
_OPERATOR_CONTAINER = "manager"
_FLUENT_BIT_ENV = "FLUENT_BIT_IMAGE"
_REPLAY_ENV = "REPLAY_LITELLM_IMAGE"
_DIGEST_MARK = "@sha256:"


def _inventory() -> dict:
    images = json.loads(_INVENTORY.read_text())["images"]
    return {image["name"]: image for image in images if image["name"] in _VALUES_KEYS}


def _render(*args) -> list:
    cmd = [_HELM, "template", "test-release", str(_CHART), *_REQUIRED, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"helm template failed with {args}:\n{proc.stderr}")
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc is not None]


def _pod_specs(docs: list):
    for doc in docs:
        spec = (doc.get("spec") or {}).get("template", {}).get("spec")
        if spec:
            yield doc, spec


def _references(docs: list) -> dict:
    """Every reference the render holds for each of the three images, by entry name."""
    found = {name: set() for name in _VALUES_KEYS}
    for doc, spec in _pod_specs(docs):
        for container in (spec.get("initContainers") or []) + (spec.get("containers") or []):
            image = container.get("image", "")
            if doc["metadata"]["name"] == _LITELLM_DEPLOYMENT and doc["kind"] == "Deployment":
                found["litellm"].add(image)
            if "github-token-minter-server" in image:
                found["github-token-minter-server"].add(image)
            for env in container.get("env") or []:
                if env.get("name") == _FLUENT_BIT_ENV and container.get("name") == _OPERATOR_CONTAINER:
                    found["fluent-bit"].add(env["value"])
                if env.get("name") == _REPLAY_ENV:
                    found["litellm"].add(env["value"])
    return found


def _sets(key: str, value) -> list:
    return [arg for name in _VALUES_KEYS.values() for arg in ("--set", f"{name}.{key}={value}")]


@unittest.skipIf(_HELM is None, "helm is required for chart template rendering tests")
class ThirdPartyImageTagsTest(unittest.TestCase):
    def setUp(self):
        self.inventory = _inventory()
        self.assertEqual(set(self.inventory), set(_VALUES_KEYS))

    def _assert_each(self, found: dict, expected: dict):
        for name, want in expected.items():
            with self.subTest(image=name):
                self.assertEqual(found[name], {want})

    def test_default_render_pulls_the_inventory_pin(self):
        expected = {name: f"{image['repository']}:{image['tag']}" for name, image in self.inventory.items()}
        for want in expected.values():
            self.assertIn(_DIGEST_MARK, want)
        self._assert_each(_references(_render()), expected)

    def test_mirrored_render_pulls_the_tag_alone(self):
        expected = {name: f"{_MIRROR}/{name}:{image['tag'].split('@')[0]}" for name, image in self.inventory.items()}
        self._assert_each(_references(_render(*_MIRRORED)), expected)

    def test_an_integer_tag_from_set_is_rendered_as_written(self):
        """`--set …tag=5` reaches the template as an int64."""
        with self.subTest(install="upstream"):
            expected = {name: f"{image['repository']}:5" for name, image in self.inventory.items()}
            self._assert_each(_references(_render(*_sets("tag", 5))), expected)
        with self.subTest(install="mirrored"):
            expected = {name: f"{_MIRROR}/{name}:5" for name in self.inventory}
            self._assert_each(_references(_render(*_sets("tag", 5), *_MIRRORED)), expected)

    def test_an_integer_tag_from_a_values_file_is_rendered_as_written(self):
        """A values file gives a float64; a date-like tag must not come out as 2.0261201e+07."""
        values = {}
        for key in _VALUES_KEYS.values():
            section = key.split(".")[0]
            values[section] = {"image": {"tag": 20261201}}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "values.yaml"
            path.write_text(yaml.safe_dump(values))
            with self.subTest(install="upstream"):
                expected = {name: f"{image['repository']}:20261201" for name, image in self.inventory.items()}
                self._assert_each(_references(_render("-f", str(path))), expected)
            with self.subTest(install="mirrored"):
                expected = {name: f"{_MIRROR}/{name}:20261201" for name in self.inventory}
                self._assert_each(_references(_render("-f", str(path), *_MIRRORED)), expected)

    def test_a_tag_the_install_sets_replaces_the_digest(self):
        expected = {name: f"{image['repository']}:v9.9.9" for name, image in self.inventory.items()}
        self._assert_each(_references(_render(*_sets("tag", "v9.9.9"))), expected)

    def test_a_repository_alone_keeps_the_default_tag_and_its_digest(self):
        """The README says so: an install that names only a repository of its
        own holds a copy with the upstream digest, or sets a tag too."""
        args = []
        for name, key in _VALUES_KEYS.items():
            args += ["--set", f"{key}.repository=registry.example.invalid/own/{name}"]
        expected = {
            name: f"registry.example.invalid/own/{name}:{image['tag']}" for name, image in self.inventory.items()
        }
        self._assert_each(_references(_render(*args)), expected)


if __name__ == "__main__":
    unittest.main()
