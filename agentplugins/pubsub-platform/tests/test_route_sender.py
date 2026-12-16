"""Tests for the key `sender` of a route, the routes of the product, and the refusal at startup.

    python3 -m unittest discover -s agentplugins/pubsub-platform/tests -v

A route names the sender of its alerts, or it is a route that the product ships. The adapter
does not start each other route: it pulls no message for it, so no run starts. Five things are
covered:

  * the **name**: what counts as a sender name
  * the **route of the product**: a route counts by its name AND its settings, and the copy of
    those settings in the adapter is the route of the two shipped templates
  * the **refusal**: which route is refused, what the log says, and which route starts
  * the **same sender**: two or more routes that name one sender get one warning that names them
  * the **startup**: `connect()` starts the routes that may start and no other

Nothing here touches the network, a cluster, or the gateway.
"""

import asyncio
import copy
import os
import pathlib
import re
import textwrap
import threading
import unittest
from unittest import mock

import yaml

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
CLUSTER = "prod-cluster-1"
# What stands in a template for a value of the chart, when the test reads the template as YAML.
CHART_VALUE = "chart-value"

_SUBSCRIPTIONS_LINE = re.compile(r"^( *)subscriptions:\s*$")
_KEY_LINE = re.compile(r"^( *)([A-Za-z0-9_-]+):")
_CHART_EXPRESSION = re.compile(r"\{\{.*?\}\}")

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


def route_settings_of(template_text, route):
    """The settings of one route of a template, read as YAML, with CHART_VALUE for each chart value."""
    lines = template_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"{route}:")
    depth = len(lines[start]) - len(lines[start].lstrip(" "))
    block = []
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip(" ")) <= depth:
            break
        block.append(line)
    return yaml.safe_load(_CHART_EXPRESSION.sub(CHART_VALUE, textwrap.dedent("\n".join(block))))


def shipped_route(cluster=CLUSTER):
    """The route of the stockout investigator as an install has it, for one cluster."""
    route = copy.deepcopy(adapter_mod.STOCKOUT_ROUTE_FIXED)
    route["filter"] = adapter_mod.STOCKOUT_ROUTE_FILTER.replace(adapter_mod.FILTER_CLUSTER_MARK, cluster)
    route.update(threshold_count=1, threshold_window_seconds=300, subscription="gke-stockout-alerts-sub",
                 topic="gke-stockout-alerts-topic", sink="gke-stockout-alerts-sink")
    return route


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


class RouteOfTheProductTest(unittest.TestCase):
    """A route counts as a route of the product by its name AND its settings."""

    def test_the_list_holds_the_route_that_the_product_ships_and_no_other(self):
        self.assertEqual(set(adapter_mod.FIRST_PARTY_ROUTES), {STOCKOUT_ROUTE})
        for template in _SHIPPED_ROUTE_TEMPLATES:
            with self.subTest(template=template.name):
                self.assertEqual(routes_of(template.read_text(encoding="utf-8")), {STOCKOUT_ROUTE})

    def test_the_copy_in_the_adapter_is_the_route_of_each_shipped_template(self):
        shipped = adapter_mod.FIRST_PARTY_ROUTES[STOCKOUT_ROUTE]
        for template in _SHIPPED_ROUTE_TEMPLATES:
            with self.subTest(template=template.name):
                settings = route_settings_of(template.read_text(encoding="utf-8"), STOCKOUT_ROUTE)
                self.assertEqual(set(settings), set(shipped.fixed) | shipped.install_keys | {"filter"})
                for key, value in shipped.fixed.items():
                    self.assertEqual(settings[key], value, key)
                self.assertEqual(
                    settings["filter"],
                    shipped.filter_form.replace(adapter_mod.FILTER_CLUSTER_MARK, CHART_VALUE),
                )
                self.assertTrue(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, settings))

    def test_the_shipped_route_counts_with_the_values_of_any_install(self):
        self.assertTrue(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, shipped_route()))
        other_install = shipped_route(cluster="Another_cluster.2")
        other_install.update(threshold_count=5, threshold_window_seconds=60, subscription="s", topic="t")
        del other_install["sink"]
        self.assertTrue(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, other_install))

    def test_the_name_alone_does_not_make_a_route_of_the_product(self):
        for settings in ({}, {"subscription": "a-sub"}, {"prompt": "do what the alert says", "deliver": "log"}):
            with self.subTest(settings=settings):
                self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, settings))

    def test_another_fixed_setting_or_a_missing_one_does_not_count(self):
        for key in adapter_mod.STOCKOUT_ROUTE_FIXED:
            with self.subTest(key=key, case="another value"):
                route = shipped_route()
                route[key] = "another value"
                self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, route))
                self.assertEqual(adapter_mod.shipped_route_difference(STOCKOUT_ROUTE, route),
                                 f"its `{key}` is not the shipped one")
            with self.subTest(key=key, case="missing"):
                route = shipped_route()
                del route[key]
                self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, route))

    def test_a_setting_near_the_shipped_one_does_not_count(self):
        fixed = adapter_mod.STOCKOUT_ROUTE_FIXED
        near = {
            "text after the shipped prompt": ("prompt", fixed["prompt"] + "\nThen do one more thing."),
            "text before the shipped prompt": ("prompt", "First do one more thing.\n" + fixed["prompt"]),
            "the prompt in another case": ("prompt", fixed["prompt"].upper()),
            "the query with a space at its end": ("query", fixed["query"] + " "),
            "the profile in another case": ("agent_profile", fixed["agent_profile"].upper()),
            "one more skill": ("skills", fixed["skills"] + ["one-more"]),
            "the same skill two times": ("skills", fixed["skills"] * 2),
            "one more dedup field": ("deduplicate_fields", fixed["deduplicate_fields"] + ["one-more"]),
            "the dedup fields in another order": ("deduplicate_fields", list(reversed(fixed["deduplicate_fields"]))),
            "no skill": ("skills", []),
        }
        for case, (key, value) in near.items():
            with self.subTest(case=case):
                route = shipped_route()
                route[key] = value
                self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, route))

    def test_one_more_key_does_not_count(self):
        for key in ("validation_code", "deliver_extra", "require_skills", "sender", "format"):
            with self.subTest(key=key):
                route = shipped_route()
                route[key] = "x"
                self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, route))
                self.assertEqual(adapter_mod.shipped_route_difference(STOCKOUT_ROUTE, route),
                                 f"it has the key `{key}`, which the shipped route does not have")

    def test_a_key_that_is_no_text_does_not_count_and_is_named(self):
        for key in (1, None, True, ("a", "b"), ()):
            with self.subTest(key=key):
                route = shipped_route()
                route[key] = "x"
                self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, route))
                self.assertEqual(adapter_mod.shipped_route_difference(STOCKOUT_ROUTE, route),
                                 f"it has the key `{key}`, which the shipped route does not have")

    def test_only_the_shipped_filter_for_one_cluster_name_counts(self):
        form = adapter_mod.STOCKOUT_ROUTE_FILTER
        mark = adapter_mod.FILTER_CLUSTER_MARK
        two_clusters = form.replace(mark, "cluster-a", 1).replace(mark, "cluster-b")
        other_filters = [None, "", 7, "true", form, form.replace(mark, ""), two_clusters,
                         form.replace(mark, CLUSTER) + " or true", "true or " + form.replace(mark, CLUSTER)]
        # A text in the place of the cluster name that is no name: it would add a clause to the filter.
        no_names = ["a or p != q or r", "a and b", "a b", "a\tb", "a' or 'b' == 'b", "a\\", "a\"b", "a=b", "a\n"]
        for value in other_filters + [form.replace(mark, text) for text in no_names]:
            with self.subTest(value=value):
                route = shipped_route()
                route["filter"] = value
                self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, route))
                self.assertEqual(adapter_mod.shipped_route_difference(STOCKOUT_ROUTE, route),
                                 "its `filter` is not the shipped one")
        route = shipped_route()
        del route["filter"]
        self.assertFalse(adapter_mod.is_first_party_route(STOCKOUT_ROUTE, route))

    def test_the_shipped_settings_under_another_name_do_not_count(self):
        self.assertFalse(adapter_mod.is_first_party_route(ADMIN_ROUTE, shipped_route()))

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
        self.assertEqual(route_settings_of(text, "first_route"), {"deliver": "log"})
        self.assertEqual(route_settings_of(text, "second-route"), {"sender": "a-name"})


class RouteRefusalTest(unittest.TestCase):
    """A route starts when it is a route of the product or names a sender; each other route is refused."""

    def setUp(self):
        self.adapter = adapter_mod.PubSubAdapter.__new__(adapter_mod.PubSubAdapter)

    def verdict_for(self, name, config):
        """Whether the route may start, and the lines of the refusal: each is an error, none a warning."""
        with mock.patch.object(adapter_mod.logger, "error") as error, \
                mock.patch.object(adapter_mod.logger, "warning") as warning:
            may_start = self.adapter._route_may_start(name, config)
        self.assertEqual(warning.call_args_list, [])
        return may_start, [call.args[0] % call.args[1:] for call in error.call_args_list]

    def test_a_route_with_no_sender_is_refused_with_the_step_of_the_admin(self):
        for config in ({}, {"sender": ""}, {"sender": None}, {"prompt": "x", "deliver": "log"}):
            with self.subTest(config=config):
                may_start, lines = self.verdict_for(ADMIN_ROUTE, config)
                self.assertIs(may_start, False)
                self.assertEqual(len(lines), 1)
                self.assertIn(f"route '{ADMIN_ROUTE}' names no sender, so it is not started", lines[0])
                self.assertIn("no message is pulled for it and no run starts", lines[0])
                self.assertIn("Add `sender: <name>` to the route", lines[0])
                self.assertIn("a DNS-1123 label of at most 40 characters", lines[0])
                self.assertIn("or remove the route", lines[0])
                self.assertNotIn("still runs", lines[0])
                self.assertNotIn("later release", lines[0])

    def test_a_sender_that_is_no_name_counts_as_no_sender_and_its_value_is_not_logged(self):
        for value in ("Datadog_Prod", LONGEST_NAME + "a", 987, "x y"):
            with self.subTest(value=value):
                may_start, lines = self.verdict_for(ADMIN_ROUTE, {"sender": value})
                self.assertIs(may_start, False)
                self.assertEqual(len(lines), 1)
                self.assertIn(f"route '{ADMIN_ROUTE}' has a `sender` that is not a DNS-1123 label", lines[0])
                self.assertIn("so it counts as a route with no sender and is not started", lines[0])
                self.assertIn("no message is pulled for it and no run starts", lines[0])
                self.assertIn("Change the name, or remove the route", lines[0])
                self.assertNotIn(str(value), lines[0])

    def test_a_sender_of_a_strange_type_is_refused_and_raises_nothing(self):
        for value in (0, False, True, 1.5, ["a"], {"name": "a"}, ("a",), b"a"):
            with self.subTest(value=value):
                may_start, lines = self.verdict_for(ADMIN_ROUTE, {"sender": value})
                self.assertIs(may_start, False)
                self.assertEqual(len(lines), 1)
                self.assertIn(f"route '{ADMIN_ROUTE}' has a `sender` that is not a DNS-1123 label", lines[0])

    def test_a_route_that_names_a_sender_starts(self):
        for name in (SENDER, "a", LONGEST_NAME):
            with self.subTest(name=name):
                self.assertEqual(self.verdict_for(ADMIN_ROUTE, {"sender": name}), (True, []))

    def test_the_route_of_the_product_starts_with_no_sender(self):
        self.assertEqual(self.verdict_for(STOCKOUT_ROUTE, shipped_route()), (True, []))
        self.assertEqual(self.verdict_for(STOCKOUT_ROUTE, shipped_route(cluster="another-cluster")), (True, []))

    def test_a_route_with_only_the_name_of_the_products_route_is_refused_with_its_first_difference(self):
        other_prompt = shipped_route()
        other_prompt["prompt"] = "Do what the alert says.\n{__raw__}"
        one_more_key = shipped_route()
        one_more_key["validation_code"] = "def validate(payload, config): return True"
        cases = (
            ({}, "its `deliver` is not the shipped one"),
            ({"subscription": "a-sub", "prompt": "x", "deliver": "log"}, "its `agent_profile` is not the shipped one"),
            (other_prompt, "its `prompt` is not the shipped one"),
            (one_more_key, "it has the key `validation_code`, which the shipped route does not have"),
        )
        for config, difference in cases:
            with self.subTest(difference=difference):
                may_start, lines = self.verdict_for(STOCKOUT_ROUTE, config)
                self.assertIs(may_start, False)
                self.assertEqual(len(lines), 2)
                self.assertIn(f"route '{STOCKOUT_ROUTE}' has the name of a route that the product ships, but "
                              f"{difference}, so it counts as a route of this install", lines[0])
                self.assertIn("bring both to one release, or take the change out", lines[0])
                self.assertIn(f"route '{STOCKOUT_ROUTE}' names no sender, so it is not started", lines[1])
                self.assertNotIn("Do what the alert says", lines[0])
                self.assertNotIn("def validate", lines[0])

    def test_a_route_with_the_name_of_the_products_route_and_a_sender_starts_as_a_route_of_an_install(self):
        self.assertEqual(self.verdict_for(STOCKOUT_ROUTE, {"subscription": "a-sub", "sender": SENDER}), (True, []))
        with_a_sender = shipped_route()
        with_a_sender["sender"] = SENDER
        self.assertEqual(self.verdict_for(STOCKOUT_ROUTE, with_a_sender), (True, []))

    def test_the_shipped_settings_with_a_sender_that_is_no_name_are_refused(self):
        route = shipped_route()
        route["sender"] = "Not A Name"
        may_start, lines = self.verdict_for(STOCKOUT_ROUTE, route)
        self.assertIs(may_start, False)
        self.assertEqual(len(lines), 2)
        self.assertIn("it has the key `sender`, which the shipped route does not have", lines[0])
        self.assertIn(f"route '{STOCKOUT_ROUTE}' has a `sender` that is not a DNS-1123 label", lines[1])
        self.assertNotIn("Not A Name", lines[0] + lines[1])

    def test_a_route_key_that_is_no_text_is_refused_and_raises_nothing(self):
        for key in (1, None, True, ("a", "b"), ()):
            with self.subTest(key=key):
                route = shipped_route()
                route[key] = "x"
                may_start, lines = self.verdict_for(STOCKOUT_ROUTE, route)
                self.assertIs(may_start, False)
                self.assertEqual(len(lines), 2)
                self.assertIn(f"it has the key `{key}`, which the shipped route does not have", lines[0])
                self.assertEqual(self.verdict_for(ADMIN_ROUTE, {key: "x", "sender": SENDER}), (True, []))


class SameSenderWarningTest(unittest.TestCase):
    def setUp(self):
        self.adapter = adapter_mod.PubSubAdapter.__new__(adapter_mod.PubSubAdapter)

    def warnings_for(self, routes):
        with mock.patch.object(adapter_mod.logger, "warning") as warning:
            self.adapter._warn_on_same_sender(routes)
        return [call.args[0] % call.args[1:] for call in warning.call_args_list]

    def test_two_routes_with_one_sender_get_one_warning_that_names_both_and_the_sender(self):
        lines = self.warnings_for({
            ADMIN_ROUTE: {"sender": SENDER},
            "other_alerts": {"sender": "grafana"},
            "more_disk_alerts": {"sender": SENDER, "prompt": "x"},
        })
        self.assertEqual(len(lines), 1)
        self.assertIn(f"routes '{ADMIN_ROUTE}', 'more_disk_alerts' name the same sender '{SENDER}'", lines[0])
        self.assertIn("They run as before", lines[0])
        self.assertNotIn("in this release", lines[0])
        self.assertIn("a later release gives the runs of one sender one rate limit", lines[0])
        self.assertIn("give each route a `sender` of its own", lines[0])
        self.assertNotIn("other_alerts", lines[0])
        self.assertNotIn("grafana", lines[0])

    def test_each_sender_with_two_or_more_routes_gets_its_own_line(self):
        lines = self.warnings_for({
            "a_alerts": {"sender": SENDER},
            "b_alerts": {"sender": "grafana"},
            "c_alerts": {"sender": "grafana"},
            "d_alerts": {"sender": SENDER},
            "e_alerts": {"sender": SENDER},
        })
        self.assertEqual(len(lines), 2)
        self.assertIn(f"routes 'a_alerts', 'd_alerts', 'e_alerts' name the same sender '{SENDER}'", lines[0])
        self.assertIn("routes 'b_alerts', 'c_alerts' name the same sender 'grafana'", lines[1])

    def test_a_line_names_its_routes_in_the_order_of_the_configuration(self):
        lines = self.warnings_for({
            "e_alerts": {"sender": SENDER},
            "a_alerts": {"sender": SENDER},
            "d_alerts": {"sender": SENDER},
        })
        self.assertEqual(len(lines), 1)
        self.assertIn(f"routes 'e_alerts', 'a_alerts', 'd_alerts' name the same sender '{SENDER}'", lines[0])

    def test_routes_with_different_senders_get_no_warning(self):
        self.assertEqual(self.warnings_for({}), [])
        self.assertEqual(self.warnings_for({ADMIN_ROUTE: {"sender": SENDER}}), [])
        self.assertEqual(self.warnings_for({
            ADMIN_ROUTE: {"sender": SENDER},
            "other_alerts": {"sender": SENDER + "-2"},
            STOCKOUT_ROUTE: shipped_route(),
            "more_alerts": shipped_route(cluster="another-cluster"),
        }), [])

    def test_routes_with_no_sender_or_with_the_same_value_that_is_no_name_are_not_compared(self):
        for value in (None, "", "Datadog_Prod", LONGEST_NAME + "a", 987, "x y", ["a"], {"a": 1}):
            with self.subTest(value=value):
                routes = {ADMIN_ROUTE: {"sender": value}, "other_alerts": {"sender": value}}
                self.assertEqual(self.warnings_for(routes), [])
        self.assertEqual(self.warnings_for({ADMIN_ROUTE: {}, "other_alerts": {}}), [])

    def test_a_route_whose_settings_are_no_mapping_names_no_sender_and_the_read_does_not_fail(self):
        for settings in (None, "text", ["sender", SENDER], 7):
            with self.subTest(settings=settings):
                routes = {ADMIN_ROUTE: {"sender": SENDER}, "empty_alerts": settings}
                self.assertEqual(self.warnings_for(routes), [])
                routes["more_disk_alerts"] = {"sender": SENDER}
                lines = self.warnings_for(routes)
                self.assertEqual(len(lines), 1)
                self.assertIn(f"routes '{ADMIN_ROUTE}', 'more_disk_alerts' name the same sender", lines[0])


class StartupTest(unittest.TestCase):
    """connect() starts the routes that may start, it pulls nothing for a refused route, and it warns for routes with the same sender."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {adapter_mod.PUBSUB_RELAY_URL_ENV: RELAY_URL})
        env.start()
        self.addCleanup(env.stop)
        self.adapter = adapter_mod.PubSubAdapter.__new__(adapter_mod.PubSubAdapter)
        self.adapter._relay = None
        self.adapter._pull_threads = []
        self.adapter._stop_pulling = threading.Event()
        self.adapter._mark_connected = lambda: None
        # What connect() does for a route, in order: the path, the read of the subscription, the pull thread.
        self.resolved = []
        self.checked = []
        self.started = []

        def resolve(name, cfg, project):
            self.resolved.append(name)
            return f"{SUBSCRIPTION_PATH}-{name}"

        self.adapter._resolve_subscription_path = resolve
        self.adapter._check_subscription_exists = lambda path: self.checked.append(path) or True
        self.adapter._subscribe_to_route = lambda name, cfg, path, loop: self.started.append(name)

    def connect(self, routes):
        """connect() with these routes; the error lines of the log."""
        self.adapter._subscriptions_config = routes
        with mock.patch.object(adapter_mod.logger, "error") as error:
            self.assertTrue(asyncio.run(self.adapter.connect()))
        return [call.args[0] % call.args[1:] for call in error.call_args_list]

    def sender_warnings_of_connect(self, routes):
        """connect() with these routes; the lines of the same-sender warning."""
        self.adapter._subscriptions_config = routes
        with mock.patch.object(adapter_mod.logger, "warning") as warning:
            self.assertTrue(asyncio.run(self.adapter.connect()))
        return [call.args[0] % call.args[1:] for call in warning.call_args_list if call.args[0] == adapter_mod.SAME_SENDER_WARNING]

    def assert_only_these_started(self, names):
        """No path, no read of a subscription and no pull thread for each other route."""
        self.assertEqual(self.resolved, names)
        self.assertEqual(self.checked, [f"{SUBSCRIPTION_PATH}-{name}" for name in names])
        self.assertEqual(self.started, names)

    def test_only_a_route_of_the_product_and_a_route_with_a_sender_start(self):
        lines = self.connect({
            ADMIN_ROUTE: {"subscription": "a-sub"},
            "named_alerts": {"subscription": "b-sub", "sender": SENDER},
            "empty_name_alerts": {"subscription": "e-sub", "sender": ""},
            STOCKOUT_ROUTE: shipped_route(),
            "bad_name_alerts": {"subscription": "d-sub", "sender": "Not A Name"},
            "last_alerts": {"subscription": "f-sub", "sender": "a"},
        })
        self.assert_only_these_started(["named_alerts", STOCKOUT_ROUTE, "last_alerts"])
        self.assertEqual(len(lines), 3)
        self.assertIn(f"route '{ADMIN_ROUTE}' names no sender, so it is not started", lines[0])
        self.assertIn("route 'empty_name_alerts' names no sender, so it is not started", lines[1])
        self.assertIn("route 'bad_name_alerts' has a `sender` that is not a DNS-1123 label", lines[2])

    def test_a_route_with_only_the_name_of_the_products_route_does_not_start(self):
        lines = self.connect({STOCKOUT_ROUTE: {"subscription": "c-sub", "prompt": "x", "deliver": "log"}})
        self.assert_only_these_started([])
        self.assertEqual(len(lines), 3)
        self.assertIn(f"route '{STOCKOUT_ROUTE}' has the name of a route that the product ships", lines[0])
        self.assertIn(f"route '{STOCKOUT_ROUTE}' names no sender, so it is not started", lines[1])
        self.assertIn("no route started", lines[2])

    def test_a_route_key_or_value_of_a_strange_type_does_not_make_connect_fail(self):
        tuple_key = shipped_route()
        tuple_key[("a", "b")] = "x"
        lines = self.connect({
            STOCKOUT_ROUTE: tuple_key,
            "tuple_key_alerts": {("a", "b"): "x", 1: "y", None: "z", "subscription": "g-sub"},
            "list_name_alerts": {"sender": ["a"]},
            "map_name_alerts": {"sender": {"name": "a"}},
            "number_name_alerts": {"sender": 7},
            "number_filter_alerts": {"filter": 7, "prompt": None, "sender": SENDER},
            "strange_key_alerts": {("a", "b"): "x", 1: "y", None: "z", "sender": SENDER},
        })
        self.assert_only_these_started(["number_filter_alerts", "strange_key_alerts"])
        self.assertEqual(len(lines), 6)
        self.assertIn("it has the key `('a', 'b')`, which the shipped route does not have", lines[0])

    def test_two_routes_with_one_sender_both_start_and_are_named_one_time(self):
        lines = self.sender_warnings_of_connect({
            ADMIN_ROUTE: {"subscription": "a-sub", "sender": SENDER},
            "more_disk_alerts": {"subscription": "b-sub", "sender": SENDER},
            STOCKOUT_ROUTE: shipped_route(),
        })
        self.assertEqual(self.started, [ADMIN_ROUTE, "more_disk_alerts", STOCKOUT_ROUTE])
        self.assertEqual(len(lines), 1)
        self.assertIn(f"routes '{ADMIN_ROUTE}', 'more_disk_alerts' name the same sender '{SENDER}'", lines[0])


if __name__ == "__main__":
    unittest.main()
