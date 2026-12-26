"""The chart renders the install's TeamBindings from values, and refuses with no named principal.

charts/kube-agents/templates/teambindings.yaml renders one TeamBinding for
each entry of the value teamBindings. The policy of
templates/teambinding-admission-policy.yaml lets only a principal that
admissionPolicy.teamBindingPrincipals names create or change a binding, and an
empty list refuses each write, also the one of the principal that applies the
chart. This renders the chart and holds these things:

- with no entry the chart renders no TeamBinding;
- each entry renders one TeamBinding in the release namespace, whose spec is
  the entry's members and clusters and nothing else;
- with an entry and no named principal the chart refuses to render, and the
  message names the value to set. The check reads the install's list alone:
  it refuses also where the policy does not render, and a named principal is
  enough;
- the bindings and the refusal do not need the chart's platform agent, and they
  do not wait for the API server to serve the kind;
- a name that is listed twice fails the render;
- the values schema has the limits of the kind's CRD for members and
  clusters, so an entry that passes it renders a spec within those limits,
  and it refuses the four namespaces that the CRD's rule refuses. The pattern
  of a user names each character of the Unicode category Z, where the CRD has
  the class of the category. The CRD's list-map rule (one backend and user one
  time) is not run here: the schema refuses two equal members, and the API
  server compares the two keys.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_teambindings_from_values.py' -v
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import unicodedata
import unittest
from pathlib import Path

import yaml

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _rendered_manifests import CHART, CHART_RELEASE, CHART_SETS, HELM, REPO_ROOT  # noqa: E402

CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the bindings would pass unread on a runner. Install helm rather than skipping."
KIND = "TeamBinding"
API_VERSION = "kubeagents.x-k8s.io/v1alpha1"
BINDINGS_KEY = "teamBindings"
PRINCIPALS_KEY = "admissionPolicy.teamBindingPrincipals"
# How helm names the value in a refusal of the values schema.
SCHEMA_PATH = f"'/{BINDINGS_KEY}"
NAMESPACE = "an-install-namespace"
PRINCIPALS = ["ana@example.com"]
CRD = REPO_ROOT / CHART / "crds" / "kubeagents.x-k8s.io_teambindings.yaml"
VALUES_SCHEMA = REPO_ROOT / CHART / "values.schema.json"
# The keywords of a schema node that bound a value, in the CRD and in the values schema.
LIMIT_KEYWORDS = ("type", "enum", "pattern", "minLength", "maxLength", "minItems", "maxItems")
# The other keywords that a node of the two schemas can have: the structure, a text, and the
# keywords that the test reads at their one place. A keyword outside the two lists stops the
# comparison, so a new kind of limit in the CRD is not passed over.
OTHER_KEYWORDS = frozenset(
    {
        "description",
        "required",
        "properties",
        "items",
        "additionalProperties",
        "uniqueItems",
        "not",
        "x-kubernetes-list-type",
        "x-kubernetes-list-map-keys",
        "x-kubernetes-validations",
    }
)
CRD_RULES_KEYWORD = "x-kubernetes-validations"
CRD_LIST_MAP_KEYS = "x-kubernetes-list-map-keys"
# The labels of a rendered binding: none changes with the chart version or the app version.
LABELS = {
    "app.kubernetes.io/managed-by": "Helm",
    "app.kubernetes.io/instance": CHART_RELEASE,
    "app.kubernetes.io/part-of": "kube-agents",
}
# The names in the rule of the CRD for a namespace of a binding.
CRD_NAMESPACE_RULE_NAME = re.compile(r"'([a-z-]+)'")
# The CRD's pattern for a user has the class of the Unicode category Z in this form, which
# Python's `re` does not read. A test of the tree checks the whole values schema with it, so the
# values schema names each character of the category but the space, which `\s` has.
CRD_SEPARATOR_CLASS = "\\p{Z}"
SEPARATOR_CHARACTERS = "\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
SEPARATOR_CATEGORY = "Z"
RANGE_MARK = "-"
PAYMENTS = {
    "name": "payments",
    "members": [
        {"backend": "slack", "user": "U0ABC123"},
        # A Discord user id is digits: it stays a string in the rendered object.
        {"backend": "discord", "user": "123456789012345678"},
        {"backend": "gchat", "user": "Ana@example.com"},
    ],
    "clusters": [
        {
            "name": "prod",
            "cluster": {"projectId": "your-project", "location": "us-central1", "clusterName": "prod-cluster"},
            "namespaces": ["payments", "payments-batch"],
        },
        {
            "name": "staging",
            "cluster": {"projectId": "your-project", "location": "us-east4-a", "clusterName": "staging-cluster"},
            "namespaces": ["payments"],
        },
    ],
}
SEARCH = {
    "name": "search.team",
    "members": [{"backend": "a2a-entra", "user": "6f9619ff-8b86-d011-b42d-00c04fc964ff"}],
    "clusters": [
        {
            "name": "prod",
            "cluster": {"projectId": "your-project", "location": "us-central1", "clusterName": "prod-cluster"},
            "namespaces": ["search"],
        }
    ],
}

DIGITS = {**SEARCH, "name": "2026"}


def _render(*extra: str) -> subprocess.CompletedProcess:
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART), "--namespace", NAMESPACE]
    for value in CHART_SETS:
        args += ["--set", value]
    args += list(extra)
    return subprocess.run(args, capture_output=True, text=True)


def _values(bindings: list | None = None, principals: list | None = None) -> list:
    """The arguments that give the chart a list of bindings and a list of principals."""
    args = []
    if bindings is not None:
        args += ["--set-json", f"{BINDINGS_KEY}={json.dumps(bindings)}"]
    if principals is not None:
        args += ["--set-json", f"{PRINCIPALS_KEY}={json.dumps(principals)}"]
    return args


def _bindings(*extra: str) -> list:
    """Each TeamBinding that `helm template` renders under CHART_SETS plus extra arguments."""
    result = _render(*extra)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict) and d.get("kind") == KIND]


def _changed(entry: dict, path: tuple, value: object) -> dict:
    """A copy of `entry` with `value` at `path`; a value of None removes the key."""
    changed = copy.deepcopy(entry)
    node = changed
    for key in path[:-1]:
        node = node[key]
    if value is None:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return changed


def _limits(node: dict) -> dict:
    """The limits of a schema node and of each node below it. A keyword that the test does not know stops it."""
    unknown = set(node) - set(LIMIT_KEYWORDS) - OTHER_KEYWORDS
    if unknown:
        raise AssertionError(f"a schema keyword that this test does not compare: {sorted(unknown)}")
    limits = {key: node[key] for key in LIMIT_KEYWORDS if key in node}
    if "required" in node:
        limits["required"] = sorted(node["required"])
    if "properties" in node:
        limits["properties"] = {name: _limits(child) for name, child in node["properties"].items()}
    if "items" in node:
        limits["items"] = _limits(node["items"])
    return limits


def _nodes(node: dict):
    """A schema node and each node below it."""
    yield node
    for child in node.get("properties", {}).values():
        yield from _nodes(child)
    if "items" in node:
        yield from _nodes(node["items"])


class TheChartRendersTheInstallsTeamBindings(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest("helm is not on PATH")

    def assert_refused(self, result: subprocess.CompletedProcess, *texts: str) -> None:
        self.assertNotEqual(result.returncode, 0, "the chart renders")
        self.assertNotIn(f"kind: {KIND}", result.stdout)
        for text in texts:
            self.assertIn(text, result.stderr)

    def test_with_no_entry_the_chart_renders_no_binding(self) -> None:
        self.assertEqual(_bindings(), [])
        self.assertEqual(_bindings(*_values(principals=PRINCIPALS)), [])
        self.assertEqual(_bindings(*_values(bindings=[], principals=PRINCIPALS)), [])

    def test_each_entry_renders_one_binding_with_its_members_and_clusters(self) -> None:
        entries = (PAYMENTS, SEARCH, DIGITS)
        rendered = _bindings(*_values(bindings=list(entries), principals=PRINCIPALS))
        # Each name as a string, also a name of digits only.
        self.assertEqual([d["metadata"]["name"] for d in rendered], [entry["name"] for entry in entries])
        for document, entry in zip(rendered, entries):
            with self.subTest(name=entry["name"]):
                self.assertEqual(document["apiVersion"], API_VERSION)
                self.assertEqual(sorted(document), ["apiVersion", "kind", "metadata", "spec"])
                self.assertEqual(sorted(document["metadata"]), ["labels", "name", "namespace"])
                self.assertEqual(document["metadata"]["namespace"], NAMESPACE)
                # No label of the chart version: another chart version renders the same binding.
                self.assertEqual(document["metadata"]["labels"], LABELS)
                # The spec is the entry's two lists, each value with its type, and no other key.
                self.assertEqual(document["spec"], {"members": entry["members"], "clusters": entry["clusters"]})

    def test_with_an_entry_and_no_named_principal_the_chart_refuses_to_render(self) -> None:
        cases = {
            "no value for the list": _values(bindings=[PAYMENTS]),
            "an empty list": _values(bindings=[PAYMENTS], principals=[]),
            # The check reads the install's list alone, also where the policy does not render.
            "admission policies off": _values(bindings=[PAYMENTS]) + ["--set", "admissionPolicy.enabled=false"],
            "below the version of the policy": _values(bindings=[PAYMENTS]) + ["--kube-version", "1.29.0"],
        }
        for case, args in cases.items():
            with self.subTest(case=case):
                self.assert_refused(_render(*args), BINDINGS_KEY, PRINCIPALS_KEY, "kubectl auth whoami")

    def test_with_a_named_principal_the_bindings_render_with_and_without_the_policy(self) -> None:
        values = _values(bindings=[PAYMENTS], principals=PRINCIPALS)
        for case, extra in {
            "the policy renders": ["--kube-version", "1.31.0"],
            "admission policies off": ["--set", "admissionPolicy.enabled=false"],
            "below the version of the policy": ["--kube-version", "1.29.0"],
        }.items():
            with self.subTest(case=case):
                self.assertEqual([d["metadata"]["name"] for d in _bindings(*values, *extra)], [PAYMENTS["name"]])

    def test_the_bindings_render_with_no_platform_agent_of_the_chart(self) -> None:
        # An install can have its PlatformAgent from another source. The web console needs the
        # chart's platform agent, so it is off here.
        no_agent = ["--set", "platformAgent.enabled=false", "--set", "webConsole.enabled=false"]
        rendered = _bindings(*_values(bindings=[PAYMENTS], principals=PRINCIPALS), *no_agent)
        self.assertEqual([d["metadata"]["name"] for d in rendered], [PAYMENTS["name"]])
        self.assert_refused(_render(*_values(bindings=[PAYMENTS]), *no_agent), BINDINGS_KEY, PRINCIPALS_KEY)

    def test_a_name_that_is_listed_twice_fails_the_render(self) -> None:
        twice = _changed(SEARCH, ("name",), PAYMENTS["name"])
        result = _render(*_values(bindings=[PAYMENTS, twice], principals=PRINCIPALS))
        self.assert_refused(result, BINDINGS_KEY, f'"{PAYMENTS["name"]}" is listed twice')

    def test_the_values_schema_has_the_limits_of_the_crd(self) -> None:
        crd = yaml.safe_load(CRD.read_text(encoding="utf-8"))
        (version,) = crd["spec"]["versions"]
        spec = version["schema"]["openAPIV3Schema"]["properties"]["spec"]
        entry = json.loads(VALUES_SCHEMA.read_text(encoding="utf-8"))["properties"][BINDINGS_KEY]["items"]
        self.assertEqual(sorted(entry["required"]), sorted(["name", *spec["required"]]))
        self.assertEqual(sorted(entry["properties"]), sorted(["name", *spec["properties"]]))
        crd_user = spec["properties"]["members"]["items"]["properties"]["user"]
        self.assertIn(CRD_SEPARATOR_CLASS, crd_user["pattern"])
        for field in spec["properties"]:
            with self.subTest(field=field):
                crd_limits = _limits(spec["properties"][field])
                if field == "members":
                    # The same pattern, with the characters of the category in the place of its class.
                    user = crd_limits["items"]["properties"]["user"]
                    user["pattern"] = user["pattern"].replace(CRD_SEPARATOR_CLASS, SEPARATOR_CHARACTERS)
                self.assertEqual(_limits(entry["properties"][field]), crd_limits)
        # The values schema takes no key that the kind does not have, at each level.
        cluster = entry["properties"]["clusters"]["items"]
        for node in (entry, entry["properties"]["members"]["items"], cluster, cluster["properties"]["cluster"]):
            self.assertIs(node["additionalProperties"], False)
        # The CRD has ONE node with a rule: it refuses four namespaces, and the values schema
        # refuses the same four.
        crd_namespace = spec["properties"]["clusters"]["items"]["properties"]["namespaces"]["items"]
        self.assertEqual([node for node in _nodes(spec) if CRD_RULES_KEYWORD in node], [crd_namespace])
        (rule,) = crd_namespace[CRD_RULES_KEYWORD]
        self.assertEqual(
            sorted(cluster["properties"]["namespaces"]["items"]["not"]["enum"]),
            sorted(CRD_NAMESPACE_RULE_NAME.findall(rule["rule"])),
        )
        # The CRD has ONE list with map keys, the members by backend and user. The values schema
        # has these two keys and no other in a member, and it refuses two equal members.
        crd_members = spec["properties"]["members"]
        self.assertEqual([node for node in _nodes(spec) if CRD_LIST_MAP_KEYS in node], [crd_members])
        members = entry["properties"]["members"]
        self.assertEqual(sorted(crd_members[CRD_LIST_MAP_KEYS]), sorted(members["items"]["properties"]))
        self.assertIs(members["uniqueItems"], True)

    def test_the_user_pattern_names_each_character_of_the_separator_category(self) -> None:
        listed = set()
        index = 0
        while index < len(SEPARATOR_CHARACTERS):
            first = last = SEPARATOR_CHARACTERS[index]
            if SEPARATOR_CHARACTERS[index + 1 : index + 2] == RANGE_MARK:
                last = SEPARATOR_CHARACTERS[index + 2]
                index += 2
            listed |= {chr(code) for code in range(ord(first), ord(last) + 1)}
            index += 1
        category = {
            chr(code)
            for code in range(sys.maxunicode + 1)
            if unicodedata.category(chr(code)).startswith(SEPARATOR_CATEGORY)
        }
        self.assertEqual(listed | {" "}, category)

    def test_the_values_schema_refuses_an_entry_that_the_kind_refuses(self) -> None:
        member = ("members", 0)
        cluster = ("clusters", 0)
        cases = {
            "no members": _changed(PAYMENTS, ("members",), None),
            "an empty list of members": _changed(PAYMENTS, ("members",), []),
            "no clusters": _changed(PAYMENTS, ("clusters",), None),
            "no name": _changed(PAYMENTS, ("name",), None),
            "a name that is no DNS name": _changed(PAYMENTS, ("name",), "Payments"),
            "a key that the kind does not have": _changed(PAYMENTS, ("tier",), "read"),
            "a backend that the kind does not have": _changed(PAYMENTS, (*member, "backend"), "console"),
            "a user with a comma": _changed(PAYMENTS, (*member, "user"), "ana,ben"),
            "a user with a space": _changed(PAYMENTS, (*member, "user"), "ana ben"),
            "a user with a no-break space": _changed(PAYMENTS, (*member, "user"), "ana\u00a0ben"),
            "a user with a line separator": _changed(PAYMENTS, (*member, "user"), "ana\u2028ben"),
            "a user that is a number": _changed(PAYMENTS, (*member, "user"), 123456789012345678),
            "a member with one more key": _changed(PAYMENTS, (*member, "tier"), "read"),
            "the same member two times": _changed(PAYMENTS, ("members",), [PAYMENTS["members"][0]] * 2),
            "the default namespace": _changed(PAYMENTS, (*cluster, "namespaces"), ["default"]),
            "the kube-system namespace": _changed(PAYMENTS, (*cluster, "namespaces"), ["payments", "kube-system"]),
            "a namespace that is no DNS label": _changed(PAYMENTS, (*cluster, "namespaces"), ["Payments"]),
            "no namespace": _changed(PAYMENTS, (*cluster, "namespaces"), []),
            "a cluster with no project": _changed(PAYMENTS, (*cluster, "cluster", "projectId"), None),
            "a cluster with one more key": _changed(PAYMENTS, (*cluster, "cluster", "context"), "prod"),
            "nine clusters": _changed(PAYMENTS, ("clusters",), [PAYMENTS["clusters"][0]] * 9),
        }
        for case, entry in cases.items():
            with self.subTest(case=case):
                self.assert_refused(_render(*_values(bindings=[entry], principals=PRINCIPALS)), SCHEMA_PATH)
        with self.subTest(case="a value that is no list"):
            result = _render("--set-json", f"{BINDINGS_KEY}={json.dumps({'payments': PAYMENTS})}", *_values(principals=PRINCIPALS))
            self.assert_refused(result, SCHEMA_PATH)


if __name__ == "__main__":
    unittest.main()
