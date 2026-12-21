"""The staging workload bundle runs LiteLLM at the tag of the inventory pin.

`k8s-operator/testing/staging_workloads/charts/workload-bundle/values.yaml`
holds the LiteLLM tag with no digest, and no other check compares it with
`images.json`: a bump that misses the file leaves the staging fleet on the
earlier release, and every other pin check still passes.

Run: python3 -m unittest discover -s tests -p 'test_staging_bundle_litellm_tag.py' -v
"""

import json
import pathlib
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_INVENTORY = _REPO_ROOT / "images.json"
_BUNDLE_VALUES = (
    _REPO_ROOT / "k8s-operator" / "testing" / "staging_workloads" / "charts" / "workload-bundle" / "values.yaml"
)
_INVENTORY_NAME = "litellm"
_BUNDLE_KEY = "litellmGateway"
_DIGEST_MARK = "@sha256:"


def _inventory_entry() -> dict:
    images = json.loads(_INVENTORY.read_text())["images"]
    (entry,) = [image for image in images if image["name"] == _INVENTORY_NAME]
    return entry


def _bundle_image() -> dict:
    return yaml.safe_load(_BUNDLE_VALUES.read_text())[_BUNDLE_KEY]["image"]


class StagingBundleLitellmTagTest(unittest.TestCase):
    def test_the_bundle_runs_the_tag_of_the_inventory_pin(self):
        pin_tag = _inventory_entry()["tag"].split(_DIGEST_MARK)[0]
        self.assertEqual(
            _bundle_image()["tag"],
            pin_tag,
            f"{_BUNDLE_VALUES.relative_to(_REPO_ROOT)} has another LiteLLM tag than images.json;"
            " move both in one change",
        )

    def test_the_bundle_pulls_the_repository_of_the_inventory(self):
        self.assertEqual(_bundle_image()["repository"], _inventory_entry()["repository"])


if __name__ == "__main__":
    unittest.main()
