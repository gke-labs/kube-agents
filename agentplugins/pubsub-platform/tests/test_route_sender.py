"""Tests for the key `sender` of a route and the startup warning for a route with no sender.

    python3 -m unittest discover -s agentplugins/pubsub-platform/tests -v

A route names the sender of its alerts, or it is a route that the product ships. In this
release a route with no sender still runs, and the adapter warns for it at startup. Three
things are covered:

  * the **name**: what counts as a sender name
  * the **warning**: which route gets one, what it says, and that a route of the product gets none
  * the **startup**: each route still starts, with or without a sender

Nothing here touches the network, a cluster, or the gateway.
"""

import asyncio
import os
import pathlib
import re
import threading
import unittest
from unittest import mock

import test_dedup

_REPO = pathlib.Path(__file__).resolve().parents[3]
# The two templates that ship the route of the stockout investigator.
_SHIPPED_ROUTE_TEMPLATES = (
    _REPO / "agentplugins" / "gke-stockout-investigator" / "templates" / "agentplugin.yaml",
    _REPO / "charts" / "kube-agents" / "templates" / "plugins.yaml",
)
STOCKOUT_ROUTE = "gke_stockout_alerts"
ADMIN_ROUTE = "disk_alerts"
SENDER = "datadog-prod"
LONGEST_NAME = "a" * 40
RELAY_URL = "http://127.0.0.1:1"
SUBSCRIPTION_PATH = "projects/example-project/subscriptions/example-sub"

_SUBSCRIPTIONS_LINE = re.compile(r"^( *)subscriptions:\s*$")
_KEY_LINE = re.compile(r"^( *)([A-Za-z0-9_-]+):")

adapter_mod = None
_put_back = None


def routes_of(template_text):
    """The names of the routes below each `subscriptions:` line of a template, in any indentation."""
    routes = set()
    block_depth = route_depth = None
    for line in template_text.splitlines():
        if block_depth is None:
            found = _SUBSCRIPTIONS_LINE.match(line)
            if found:
                block_depth, route_depth = len(found.group(1)), None
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        depth = len(line) - len(line.lstrip(" "))
        if depth <= block_depth:
            block_depth = None
            continue
        if route_depth is None:
            route_depth = depth
        key = _KEY_LINE.match(line)
        if key and depth == route_depth:
            routes.add(key.group(2))
    return routes


def setUpModule():
    """This file's own load of the adapter; what it changes in the process is put back after."""
    global adapter_mod, _put_back
    adapter_mod, _put_back = test_dedup.load_adapter_for_a_test_file()


def tearDownModule():
    _put_back()


class SenderNameTest(unittest.TestCase):
    def test_a_dns_label_of_at_most_40_characters_is_a_sender_name(self):
        for name in (SENDER, "a", "a1", "1a", "a-b-c", LONGEST_NAME):
            with self.subTest(name=name):
                self.assertTrue(adapter_mod.is_sender_name(name))

    def test_each_other_value_is_no_sender_name(self):
        for value in ("", "A", "Datadog-prod", "-a", "a-", "a_b", "a.b", "a b", " a", "a\n",
                      LONGEST_NAME + "a", None, 5, True, ["a"], {"name": "a"}):
            with self.subTest(value=value):
                self.assertFalse(adapter_mod.is_sender_name(value))


class RouteSenderWarningTest(unittest.TestCase):
    def setUp(self):
        self.adapter = adapter_mod.PubSubAdapter.__new__(adapter_mod.PubSubAdapter)

    def warnings_for(self, name, config):
        with mock.patch.object(adapter_mod.logger, "warning") as warning:
            self.adapter._warn_on_route_sender(name, config)
        return [call.args[0] % call.args[1:] for call in warning.call_args_list]

    def test_a_route_with_no_sender_gets_one_warning_with_the_step_of_the_admin(self):
        for config in ({}, {"sender": ""}, {"sender": None}, {"prompt": "x", "deliver": "log"}):
            with self.subTest(config=config):
                lines = self.warnings_for(ADMIN_ROUTE, config)
                self.assertEqual(len(lines), 1)
                self.assertIn(f"route '{ADMIN_ROUTE}' names no sender", lines[0])
                self.assertIn("It still runs in this release", lines[0])
                self.assertIn("A later release starts no run for a route that names no sender", lines[0])
                self.assertIn("add `sender: <name>` to the route", lines[0])
                self.assertIn("a DNS-1123 label of at most 40 characters", lines[0])
                self.assertIn("or remove the route", lines[0])

    def test_a_sender_that_is_no_name_counts_as_no_sender_and_its_value_is_not_logged(self):
        for value in ("Datadog_Prod", LONGEST_NAME + "a", 987, "x y"):
            with self.subTest(value=value):
                lines = self.warnings_for(ADMIN_ROUTE, {"sender": value})
                self.assertEqual(len(lines), 1)
                self.assertIn(f"route '{ADMIN_ROUTE}' has a `sender` that is not a DNS-1123 label", lines[0])
                self.assertIn("so it counts as a route with no sender", lines[0])
                self.assertIn("A later release starts no run for it", lines[0])
                self.assertIn("change the name, or remove the route", lines[0])
                self.assertNotIn(str(value), lines[0])

    def test_a_route_that_names_a_sender_gets_no_warning(self):
        for name in (SENDER, "a", LONGEST_NAME):
            with self.subTest(name=name):
                self.assertEqual(self.warnings_for(ADMIN_ROUTE, {"sender": name}), [])

    def test_a_route_of_the_product_gets_no_warning(self):
        self.assertEqual(self.warnings_for(STOCKOUT_ROUTE, {}), [])
        self.assertEqual(self.warnings_for(STOCKOUT_ROUTE, {"sender": "Not A Name"}), [])

    def test_the_list_holds_the_route_that_the_product_ships_and_no_other(self):
        self.assertEqual(adapter_mod.FIRST_PARTY_ROUTES, frozenset({STOCKOUT_ROUTE}))
        for template in _SHIPPED_ROUTE_TEMPLATES:
            with self.subTest(template=template.name):
                self.assertEqual(routes_of(template.read_text(encoding="utf-8")), {STOCKOUT_ROUTE})

    def test_the_read_of_a_template_finds_each_route_and_no_key_of_a_route(self):
        text = (
            "config: |\n"
            "    subscriptions:\n"
            "        first_route:\n"
            "            deliver: log\n"
            "            # a_comment:\n"
            "\n"
            "        second-route:\n"
            "            sender: a-name\n"
            "    other_block:\n"
            "        no_route:\n"
        )
        self.assertEqual(routes_of(text), {"first_route", "second-route"})


class StartupTest(unittest.TestCase):
    """connect() warns for the route with no sender, and each route still starts."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {adapter_mod.PUBSUB_RELAY_URL_ENV: RELAY_URL})
        env.start()
        self.addCleanup(env.stop)
        self.adapter = adapter_mod.PubSubAdapter.__new__(adapter_mod.PubSubAdapter)
        self.adapter._subscriptions_config = {
            ADMIN_ROUTE: {"subscription": "a-sub"},
            "named_alerts": {"subscription": "b-sub", "sender": SENDER},
            STOCKOUT_ROUTE: {"subscription": "c-sub"},
        }
        self.adapter._relay = None
        self.adapter._pull_threads = []
        self.adapter._stop_pulling = threading.Event()
        self.adapter._mark_connected = lambda: None
        self.started = []
        self.adapter._resolve_subscription_path = lambda name, cfg, project: SUBSCRIPTION_PATH
        self.adapter._check_subscription_exists = lambda path: True
        self.adapter._subscribe_to_route = lambda name, cfg, path, loop: self.started.append(name)

    def test_each_route_starts_and_only_the_route_with_no_sender_is_named(self):
        with mock.patch.object(adapter_mod.logger, "warning") as warning:
            self.assertTrue(asyncio.run(self.adapter.connect()))
        self.assertEqual(self.started, [ADMIN_ROUTE, "named_alerts", STOCKOUT_ROUTE])
        sender_lines = [
            call.args[0] % call.args[1:] for call in warning.call_args_list
            if call.args[0] in (adapter_mod.NO_SENDER_WARNING, adapter_mod.INVALID_SENDER_WARNING)
        ]
        self.assertEqual(len(sender_lines), 1)
        self.assertIn(f"route '{ADMIN_ROUTE}' names no sender", sender_lines[0])


if __name__ == "__main__":
    unittest.main()
