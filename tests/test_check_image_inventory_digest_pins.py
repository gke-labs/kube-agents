"""`check_digest_pins` in hack/check-image-inventory.sh fails when an entry of
images.json whose origin is in DIGEST_PINNED_ORIGINS (third-party and
build-time) does not pin `tag@sha256:<digest>`.

CI only ever runs the script on a tree where the check passes, so the fail
path would otherwise execute nowhere. The function is lifted from the script's
own text and run under bash against synthetic inventories, so the assertions
are against the code that ships rather than a copy (the approach of
tests/test_check_image_inventory_cert_manager.py). The last class reads the
real inventory, so a new entry with no digest fails here by name as well as in
`make images-check`.
"""

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _lift_shell import lift_constant, lift_function  # noqa: E402

_REPO_ROOT = _HERE.parent
_SCRIPT = _REPO_ROOT / "hack" / "check-image-inventory.sh"
_INVENTORY = _REPO_ROOT / "images.json"

# The functions the check needs, each lifted by name. A rename fails here
# loudly instead of silently shrinking what is tested.
_LIFTED_FUNCTIONS = ("fail", "check_digest_pins")

# The constants the function reads, lifted by name for the same reason.
_LIFTED_CONSTANTS = ("DIGEST_PINNED_ORIGINS", "DIGEST_PIN_RE", "NO_FIELD")

# The call site, a whole line, asserted present because the lift below
# supplies its own: a function that is defined and never called keeps every
# gate green.
_CALL_SITE_PATTERN = r"^check_digest_pins$"

_DIGEST = "sha256:" + "a" * 64
_PINNED = f"1.2.3@{_DIGEST}"
_TAGS_FILE = "tags.env"
_TAGS_KEY = "BASE_TAG"


def _held_origins() -> list:
    text = _SCRIPT.read_text()
    return re.search(r'^readonly DIGEST_PINNED_ORIGINS="([^"]*)"$', text, re.MULTILINE).group(1).split()


def _entry(name: str, tag, origin: str) -> dict:
    entry = {"name": name, "origin": origin, "repository": f"registry.example/{name}"}
    if tag is not None:
        entry["tag"] = tag
    return entry


def _run_check(images: list, tags_env: str = "") -> subprocess.CompletedProcess:
    text = _SCRIPT.read_text()
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "images.json").write_text(json.dumps({"images": images}))
        (root / _TAGS_FILE).write_text(tags_env)
        script = (
            "set -u\nstatus=0\nINVENTORY=images.json\n"
            + "".join(lift_constant(name, text, _SCRIPT) for name in _LIFTED_CONSTANTS)
            + "".join(lift_function(name, text, _SCRIPT) for name in _LIFTED_FUNCTIONS)
            + "check_digest_pins\nexit $status\n"
        )
        return subprocess.run(
            ["bash", "-c", script], cwd=root, capture_output=True, text=True, check=False
        )


class CheckDigestPinsTest(unittest.TestCase):
    def setUp(self):
        self.origin = _held_origins()[0]

    def test_tag_and_digest_passes(self):
        result = _run_check([_entry("a", _PINNED, self.origin), _entry("b", f"v2-alpine@{_DIGEST}", self.origin)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_tag_alone_fails_and_names_the_entry(self):
        result = _run_check([_entry("a", _PINNED, self.origin), _entry("b", "1.2.3", self.origin)])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'b'", result.stderr)
        self.assertIn("is pinned at '1.2.3'", result.stderr)
        self.assertNotIn("'a'", result.stderr)

    def test_a_tag_alone_fails_in_each_held_origin(self):
        """A base or a builder with a tag alone fails as a third-party image
        does: the rule is one list of origins, and each one on it is held."""
        for origin in _held_origins():
            with self.subTest(origin=origin):
                result = _run_check([_entry("a", _PINNED, origin), _entry("b", "3.14-slim", origin)])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"'b' ({origin})", result.stderr)
                self.assertNotIn("'a'", result.stderr)
                self.assertEqual(_run_check([_entry("a", _PINNED, origin)]).returncode, 0)

    def test_each_form_that_is_not_a_tag_and_a_whole_digest_fails(self):
        forms = {
            "a digest with no tag": f"@{_DIGEST}",
            "a short digest": "1.2.3@sha256:" + "a" * 63,
            "a long digest": f"1.2.3@{_DIGEST}a",
            "an uppercase digest": "1.2.3@sha256:" + "A" * 64,
            "another algorithm": "1.2.3@sha512:" + "a" * 64,
            "a second digest": f"1.2.3@{_DIGEST}@{_DIGEST}",
            "a colon in the tag": f"host:1.2.3@{_DIGEST}",
        }
        for label, tag in forms.items():
            with self.subTest(form=label):
                result = _run_check([_entry("a", tag, self.origin)])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("'a'", result.stderr)

    def test_an_entry_with_no_name_fails(self):
        """An empty first field would shift the fields `read` splits, and the
        entry would pass as one of another origin."""
        for label, name in {"an empty name": "", "no name": None}.items():
            with self.subTest(entry=label):
                entry = _entry("unnamed", "1.2.3", self.origin)
                if name is None:
                    del entry["name"]
                else:
                    entry["name"] = name
                result = _run_check([_entry("a", _PINNED, self.origin), entry])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("has no name", result.stderr)
                self.assertIn("'1.2.3'", result.stderr)
                self.assertNotIn("'a'", result.stderr)

    def test_an_origin_that_is_not_held_passes_without_a_digest(self):
        images = [_entry("mine", None, "first-party") | {"tagPolicy": "release"}]
        result = _run_check(images)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_pin_in_another_file_is_read_there(self):
        entry = _entry("base", None, self.origin) | {"tagFrom": {"file": _TAGS_FILE, "key": _TAGS_KEY}}
        with self.subTest(pin="tag and digest"):
            result = _run_check([entry], f"OTHER=1\n{_TAGS_KEY}={_PINNED}\n")
            self.assertEqual(result.returncode, 0, result.stderr)
        with self.subTest(pin="tag alone"):
            result = _run_check([entry], f"{_TAGS_KEY}=1.2.3\n")
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("'base'", result.stderr)
        with self.subTest(pin="key not set"):
            result = _run_check([entry], "OTHER=1\n")
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("'base'", result.stderr)


class InventoryTest(unittest.TestCase):
    def test_the_script_holds_the_third_party_and_build_time_origins(self):
        self.assertEqual(sorted(_held_origins()), ["build-time", "third-party"])

    def test_every_held_entry_of_the_inventory_names_a_tag_and_a_digest(self):
        """The same rule over the real file, entry by entry, for a failure
        that names the entry in this suite too. An entry whose pin is in
        another file is the script's to read."""
        held = _held_origins()
        entries = [e for e in json.loads(_INVENTORY.read_text())["images"] if e["origin"] in held and "tag" in e]
        self.assertTrue(entries)
        for entry in entries:
            with self.subTest(name=entry["name"]):
                self.assertRegex(entry["tag"], r"^[^@:]+@sha256:[0-9a-f]{64}$")


class CallSiteTest(unittest.TestCase):
    def test_script_calls_the_check(self):
        self.assertRegex(_SCRIPT.read_text(), re.compile(_CALL_SITE_PATTERN, re.MULTILINE))


if __name__ == "__main__":
    unittest.main()
