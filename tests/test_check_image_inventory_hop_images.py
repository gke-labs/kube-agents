"""Check 3e in hack/check-image-inventory.sh holds A2A_NATS_HOP_IMAGES to the
inventory's hop entries (#8267), and pin_of_repo keeps those entries out of the
bus image's one pin.

CI only runs the script on a tree where the check passes, so the fail paths are
exercised here: the functions are lifted from the script's own text and run
under bash against a synthetic inventory and rendered env, the approach of
tests/test_check_image_inventory_chart_images.py.
"""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
from _lift_shell import lift_constant, lift_function  # noqa: E402

_REPO_ROOT = _HERE.parent
_SCRIPT = _REPO_ROOT / "hack" / "check-image-inventory.sh"
_TEXT = _SCRIPT.read_text()

_FUNCTIONS = ("fail", "image_env_refs", "hop_pairs", "check_hop_images", "pin_of_repo")
_CONSTANTS = ("HOP_OVERRIDE", "HOP_ENV_NAME_RE", "VALUE_FIELD_RE")

# The four renders check 3e reads, each wired to its label and mirroring.
_CALL_SITES = (
    'check_hop_images "$LABEL_DEFAULT" "$default_render" 0',
    'check_hop_images "$LABEL_MIRRORED" "$mirrored_render" 1',
    'check_hop_images "$LABEL_REUSED" "$reused_render" 0',
    'check_hop_images "$LABEL_REUSED_MIRRORED" "$mirrored_reused_render" 1',
)

_MIRROR = "registry.example.invalid/mirror"
_D1 = "sha256:" + "1" * 64
_D2 = "sha256:" + "2" * 64
_D0 = "sha256:" + "0" * 64

_INVENTORY = {
    "images": [
        {"name": "nats", "repository": "docker.io/library/nats", "tag": f"2.10.29-alpine@{_D0}", "override": "A2A_NATS_IMAGE"},
        {"name": "nats-hop-2-12-15", "repository": "docker.io/library/nats", "tag": f"2.12.15-alpine@{_D1}", "override": "A2A_NATS_HOP_IMAGES"},
        {"name": "nats-hop-2-14-10", "repository": "docker.io/library/nats", "tag": f"2.14.10-alpine@{_D2}", "override": "A2A_NATS_HOP_IMAGES"},
    ]
}

_GOOD = (
    f"2.12.15=docker.io/library/nats:2.12.15-alpine@{_D1},"
    f"2.14.10=docker.io/library/nats:2.14.10-alpine@{_D2}"
)
_GOOD_MIRRORED = (
    f"2.12.15={_MIRROR}/nats-hop-2-12-15:2.12.15-alpine,"
    f"2.14.10={_MIRROR}/nats-hop-2-14-10:2.14.10-alpine"
)


def _render(value: str | None) -> str:
    env = "            - name: A2A_NATS_IMAGE\n              value: \"x\"\n"
    if value is not None:
        env += f"            - name: A2A_NATS_HOP_IMAGES\n              value: \"{value}\"\n"
    return "spec:\n  containers:\n    - name: manager\n      env:\n" + env


def _run(script_tail: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as tmp:
        inventory = pathlib.Path(tmp) / "images.json"
        inventory.write_text(json.dumps(_INVENTORY))
        lifted = "".join(lift_constant(c, _TEXT, _SCRIPT) for c in _CONSTANTS)
        lifted += "\n".join(lift_function(f, _TEXT, _SCRIPT) for f in _FUNCTIONS)
        script = (
            "set -uo pipefail\nstatus=0\n"
            f"INVENTORY={inventory}\nMIRROR={_MIRROR}\n"
            + lifted + "\n" + script_tail + '\nexit "$status"\n'
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


def _check(value: str | None, mirrored: int = 0) -> subprocess.CompletedProcess:
    render = _render(value).replace("'", "'\\''")
    return _run(f"check_hop_images 'a render' '{render}' {mirrored}")


class HopImagesCheckTest(unittest.TestCase):
    def test_the_check_runs_on_all_four_renders(self):
        for site in _CALL_SITES:
            with self.subTest(site=site):
                self.assertIn(site, _TEXT)

    def test_the_inventory_pins_pass(self):
        for value, mirrored in ((_GOOD, 0), (_GOOD_MIRRORED, 1)):
            with self.subTest(mirrored=mirrored):
                result = _check(value, mirrored)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")

    def test_a_drifted_digest_is_reported(self):
        result = _check(_GOOD.replace(_D2, "sha256:" + "9" * 64))
        self.assertEqual(result.returncode, 1)
        self.assertIn("lists hop image 'nats-hop-2-14-10'", result.stderr)

    def test_a_missing_render_is_reported(self):
        result = _check(None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("renders no A2A_NATS_HOP_IMAGES", result.stderr)

    def test_a_hop_the_inventory_lacks_is_reported(self):
        result = _check(_GOOD + ",2.13.0=docker.io/library/nats:2.13.0-alpine")
        self.assertEqual(result.returncode, 1)
        self.assertIn("carries '2.13.0=docker.io/library/nats:2.13.0-alpine', which is not a hop", result.stderr)

    def test_an_extra_pair_reusing_a_pinned_version_is_reported(self):
        """Every pinned pair is present, so only the whole-pair check and the
        duplicate check can catch an extra one at a pinned version."""
        for value, mirrored, extra in (
            (_GOOD, 0, "2.12.15=docker.io/library/nats:2.12.15-alpine"),
            (_GOOD_MIRRORED, 1, f"2.12.15={_MIRROR}/nats:2.12.15-alpine"),
        ):
            with self.subTest(mirrored=mirrored):
                result = _check(f"{value},{extra}", mirrored)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"carries '{extra}', which is not a hop", result.stderr)
                self.assertIn("lists hop 2.12.15 more than once", result.stderr)

    def test_a_pair_without_a_version_is_reported(self):
        result = _check(_GOOD + ",docker.io/library/nats:2.13.0-alpine")
        self.assertEqual(result.returncode, 1)
        self.assertIn("which is not a version=image pair", result.stderr)

    def test_a_mirrored_hop_under_the_repository_name_is_reported(self):
        """Mirrored, the copy is at the entry's name; <prefix>/nats:<tag> was
        never pushed."""
        result = _check(_GOOD_MIRRORED.replace("/nats-hop-2-12-15:", "/nats:"), 1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("lists hop image 'nats-hop-2-12-15'", result.stderr)

    def test_the_bus_repository_keeps_its_one_pin(self):
        result = _run("pin_of_repo docker.io/library/nats")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"2.10.29-alpine@{_D0}")


if __name__ == "__main__":
    unittest.main()
