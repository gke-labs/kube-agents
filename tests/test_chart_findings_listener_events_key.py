"""No rendered object of the chart carries the findings listener's events key or its record insert key (#10605, #6673).

The events key opens `GET /v1/events` of Session KV, the read of the events
ledger. The record insert key opens `POST /v1/post-merge/records`, the insert
of one post-merge record. Until the broker has a route of its own in front of
a key, the only process that may hold that key is the findings listener, which
gets it from its start (`findings_key.py` run as a program, from
start-services.sh), never from a manifest. So a default install and a fully
enabled one render neither the variable's name nor a value derived as that key
from any string of the render: not in a container's `env`, not in a Secret or
ConfigMap that an `envFrom` could read, not in the PlatformAgent's
`spec.deployment.env`.

The operator renders the pods; the conformance row
`test_C1_the_findings_listener_is_off_and_its_names_are_reserved` holds its
goldens to no name of the listener, and the operator reserves each name
(`findingsListenerEnvNames`), so `spec.deployment.env` cannot set it either.

Run: python3 -m unittest discover -s tests -p 'test_chart_findings_listener_events_key.py' -v
"""

import base64
import binascii
import importlib.util
import pathlib
import shutil
import sys
import unittest

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_chart_no_duplicate_keys as chart  # noqa: E402

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_FINDINGS_KEY_SOURCE = _REPO_ROOT / "agents" / "platform" / "scripts" / "findings_key.py"
_RENDERS = ("defaults", "gitlab, teams, plugins, profiles, tiers, health rules and monitoring")


def _findings_key_module():
    spec = importlib.util.spec_from_file_location("chart_test_findings_key", _FINDINGS_KEY_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _strings(node):
    """Every string of a parsed document, keys included, with a Secret's data decoded as well."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)
    elif isinstance(node, str):
        yield node
        try:
            yield base64.b64decode(node, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            pass


def _env_lists(node):
    """Every `env` list in a document: a container's, an init container's, or a CR's `spec.deployment.env`."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "env" and isinstance(value, list):
                yield value
            yield from _env_lists(value)
    elif isinstance(node, list):
        for item in node:
            yield from _env_lists(item)


class _KeyIsNotRendered:
    """The three tests of one derived key of the listener. A subclass names the key."""

    # The attribute of findings_key.py that holds the variable's name, that name, and the derive function.
    NAME_ATTRIBUTE = ""
    EXPECTED_NAME = ""
    DERIVE = ""

    @classmethod
    def setUpClass(cls):
        cls.module = _findings_key_module()
        cls.name = getattr(cls.module, cls.NAME_ATTRIBUTE)
        cls.derive = staticmethod(getattr(cls.module, cls.DERIVE))

    def test_the_name_is_the_listeners(self):
        self.assertEqual(self.name, self.EXPECTED_NAME)

    def test_no_render_names_the_key(self):
        for render in _RENDERS:
            with self.subTest(render=render):
                text = chart._render(chart._VALUE_SETS[render])
                self.assertNotIn(self.name, text)
                documents = [d for d in yaml.safe_load_all(text) if d]
                names = [
                    entry.get("name") for d in documents for env in _env_lists(d) for entry in env
                    if isinstance(entry, dict)
                ]
                self.assertTrue(names, "the render has no env list, so this check reads nothing")
                self.assertNotIn(self.name, names)

    def test_no_render_carries_a_key_derived_from_its_own_strings(self):
        for render in _RENDERS:
            with self.subTest(render=render):
                documents = [d for d in yaml.safe_load_all(chart._render(chart._VALUE_SETS[render])) if d]
                strings = {s for d in documents for s in _strings(d)}
                derived = {self.derive(s) for s in strings} - {""}
                self.assertTrue(derived)
                self.assertEqual(strings & derived, set())


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class EventsKeyIsNotRenderedTest(_KeyIsNotRendered, unittest.TestCase):
    NAME_ATTRIBUTE = "LISTENER_EVENTS_KEY_ENV"
    EXPECTED_NAME = "FINDINGS_LISTENER_EVENTS_API_KEY"
    DERIVE = "derive_events"


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class RecordInsertKeyIsNotRenderedTest(_KeyIsNotRendered, unittest.TestCase):
    NAME_ATTRIBUTE = "LISTENER_RECORD_INSERT_KEY_ENV"
    EXPECTED_NAME = "FINDINGS_LISTENER_RECORD_INSERT_API_KEY"
    DERIVE = "derive_record_insert"


if __name__ == "__main__":
    unittest.main()
