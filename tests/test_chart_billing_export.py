"""`platformAgent.integration.billingExport`: the chart value, its schema and the CR it renders.

The setting names the Cloud Billing export tables the credential broker may run
its catalogue of cost queries against (docs/designs/billing-export-queries.md).
The chart renders it as written, so what holds a bad value back is the values
schema here and the CRD's schema on the API server; this file pins the first and
that the two agree on what a value looks like.
"""

import json
import pathlib
import shutil
import subprocess
import unittest

import jsonschema
import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_TEMPLATE = "templates/platform-agent-cr.yaml"
_CRD = _CHART / "crds" / "kubeagents.x-k8s.io_platformagents.yaml"
_SCHEMA_FILE = _CHART / "values.schema.json"
_KEY = "platformAgent.integration.billingExport"
_STANDARD = "finops-prod.billing.gcp_billing_export_v1_0123AB_456CDE_789F01"
_DETAILED = "finops-prod.billing.gcp_billing_export_resource_v1_0123AB_456CDE_789F01"
_VIEW = "finops-views.agent.billing_standard"
_PARTITION_COLUMN = "export_partition_time"
_BASE = (
    "platformAgent.harness.projectId=p",
    "platformAgent.harness.clusterName=c",
    "platformAgent.harness.location=us-central1",
)
# The raw export, acknowledged: the smallest setting both schemas admit.
_RAW = (
    f"{_KEY}.jobProject=finops-queries",
    f"{_KEY}.location=EU",
    f"{_KEY}.standardTable.table={_STANDARD}",
    f"{_KEY}.maxBytesBilledPerQuery=10Gi",
    f"{_KEY}.maxBytesBilledPerDay=200Gi",
    f"{_KEY}.acknowledgeWholeAccount=true",
)
_VIEWS = (
    f"{_KEY}.jobProject=example.com:finops-queries",
    f"{_KEY}.location=europe-west4",
    f"{_KEY}.standardTable.table={_VIEW}",
    f"{_KEY}.standardTable.viewSources[0]={_STANDARD}",
    f"{_KEY}.standardTable.partitionColumn={_PARTITION_COLUMN}",
    f"{_KEY}.detailedTable.table=finops-views.agent.billing_detailed",
    f"{_KEY}.detailedTable.viewSources[0]={_DETAILED}",
    f"{_KEY}.detailedTable.partitionColumn={_PARTITION_COLUMN}",
    f"{_KEY}.maxBytesBilledPerQuery=10Gi",
    f"{_KEY}.maxBytesBilledPerDay=200Gi",
)


def _render(*sets: str, strings: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    args = ["helm", "template", "t", str(_CHART), "--show-only", _TEMPLATE]
    for value in _BASE + sets:
        args += ["--set", value]
    for value in strings:
        args += ["--set-string", value]
    return subprocess.run(args, capture_output=True, text=True)


def _spec(*sets: str, strings: tuple[str, ...] = ()) -> dict:
    result = _render(*sets, strings=strings)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    documents = [d for d in yaml.safe_load_all(result.stdout) if d and d.get("kind") == "PlatformAgent"]
    if len(documents) != 1:
        raise AssertionError(f"want one PlatformAgent, got {len(documents)}")
    return documents[0]["spec"]


def _closed(schema: dict) -> dict:
    """The CRD's schema with unknown fields refused, as strict field validation refuses them."""
    if not isinstance(schema, dict):
        return schema
    out = {k: v for k, v in schema.items() if not k.startswith("x-kubernetes-")}
    if "properties" in out:
        out["properties"] = {name: _closed(child) for name, child in out["properties"].items()}
        out.setdefault("additionalProperties", False)
    if "items" in out:
        out["items"] = _closed(out["items"])
    return out


def _crd_billing_schema() -> dict:
    crd = yaml.safe_load(_CRD.read_text())
    spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
    return _closed(spec["properties"]["integration"]["properties"]["billingExport"])


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class BillingExportRenderTest(unittest.TestCase):
    def test_unset_renders_no_billing_export(self) -> None:
        self.assertNotIn("billingExport", json.dumps(_spec()))

    def test_alone_it_renders_the_integration_block(self) -> None:
        # No forge and no chat platform: the block must not depend on another
        # integration being set for `integration:` to render at all.
        integration = _spec(*_RAW)["integration"]
        self.assertEqual(list(integration), ["billingExport"])
        self.assertEqual(
            integration["billingExport"],
            {
                "jobProject": "finops-queries",
                "location": "EU",
                "standardTable": {"table": _STANDARD},
                "maxBytesBilledPerQuery": "10Gi",
                "maxBytesBilledPerDay": "200Gi",
                "acknowledgeWholeAccount": True,
            },
        )

    def test_views_render_with_their_sources_and_partition_column(self) -> None:
        billing = _spec(*_VIEWS)["integration"]["billingExport"]
        self.assertEqual(billing["jobProject"], "example.com:finops-queries")
        self.assertEqual(
            billing["standardTable"],
            {"table": _VIEW, "viewSources": [_STANDARD], "partitionColumn": _PARTITION_COLUMN},
        )
        self.assertEqual(billing["detailedTable"]["viewSources"], [_DETAILED])
        self.assertNotIn("acknowledgeWholeAccount", billing)

    def test_it_renders_beside_a_chat_platform(self) -> None:
        integration = _spec(*_RAW, "platformAgent.integration.slack.enabled=true")["integration"]
        self.assertIn("slack", integration)
        self.assertEqual(integration["billingExport"]["jobProject"], "finops-queries")

    def test_what_renders_is_what_the_crd_admits(self) -> None:
        # The chart's schema and the CRD's are two files; a value the first
        # admits and the second drops would vanish with only a warning.
        schema = _crd_billing_schema()
        for name, sets in (("raw", _RAW), ("views", _VIEWS)):
            with self.subTest(name):
                jsonschema.validate(_spec(*sets)["integration"]["billingExport"], schema)

    def test_a_byte_limit_written_as_a_number_stays_a_string(self) -> None:
        # The CRD field is a string; a bare number in the values would render
        # as an integer and the API server would refuse the object.
        sets = tuple(s for s in _RAW if "maxBytesBilled" not in s)
        billing = _spec(
            *sets, strings=(f"{_KEY}.maxBytesBilledPerQuery=10485760", f"{_KEY}.maxBytesBilledPerDay=104857600")
        )["integration"]["billingExport"]
        self.assertEqual(billing["maxBytesBilledPerQuery"], "10485760")
        result = _render(*sets, f"{_KEY}.maxBytesBilledPerQuery=10485760", f"{_KEY}.maxBytesBilledPerDay=104857600")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("maxBytesBilledPerQuery", result.stderr)

    def test_a_partial_or_malformed_setting_fails_the_values_check(self) -> None:
        without = lambda key: tuple(s for s in _RAW if not s.startswith(f"{_KEY}.{key}"))  # noqa: E731
        cases = {
            "only-one-key": ((f"{_KEY}.jobProject=finops-queries",), "billingExport"),
            "no-daily-limit": (without("maxBytesBilledPerDay"), "maxBytesBilledPerDay"),
            "unknown-key": (_RAW + (f"{_KEY}.query=SELECT 1",), "billingExport"),
            "wildcard-table": (without("standardTable") + (f"{_KEY}.standardTable.table=finops-prod.billing.t*",), "standardTable"),
            "backtick-table": (without("standardTable") + (f"{_KEY}.standardTable.table=finops-prod.billing.t`",), "standardTable"),
            "project-number": (without("standardTable") + (f"{_KEY}.standardTable.table=123456789012.billing.t",), "standardTable"),
            "two-part-table": (without("standardTable") + (f"{_KEY}.standardTable.table=billing.t",), "standardTable"),
            "job-project-number": (without("jobProject") + (f"{_KEY}.jobProject=123456789012",), "jobProject"),
            "location-with-a-space": (without("location") + (f"{_KEY}.location=EU west",), "location"),
            "limit-not-a-quantity": (without("maxBytesBilledPerQuery") + (f"{_KEY}.maxBytesBilledPerQuery=lots",), "maxBytesBilledPerQuery"),
            "partition-column-not-a-name": (
                _RAW + (f"{_KEY}.standardTable.partitionColumn=t; DROP",),
                "partitionColumn",
            ),
            "view-source-with-a-wildcard": (
                _RAW + (f"{_KEY}.standardTable.viewSources[0]=finops-prod.billing.*",),
                "viewSources",
            ),
        }
        for name, (sets, mention) in cases.items():
            with self.subTest(name):
                result = _render(*sets)
                self.assertNotEqual(result.returncode, 0, result.stdout[-300:])
                self.assertIn(mention, result.stderr)


class BillingExportStaticTest(unittest.TestCase):
    def test_the_field_is_guarded_against_an_older_installed_crd(self) -> None:
        # helm upgrade does not update CRDs, and a PlatformAgent CRD from
        # before this field drops the block with only a warning: the install
        # would believe billing queries are on. `lookup` is empty under
        # `helm template`, so the guard's call is pinned as text.
        template = (_CHART / _TEMPLATE).read_text(encoding="utf-8")
        self.assertRegex(
            template,
            r'\{\{- include "kube-agents\.crdFieldGuard" \(dict "value" "platformAgent\.integration\.billingExport" '
            r'"path" \(list "integration"\) "field" "billingExport"\) \}\}\n\s*billingExport:',
        )

    def test_the_two_schemas_hold_a_table_name_to_the_same_pattern(self) -> None:
        values = json.loads(_SCHEMA_FILE.read_text(encoding="utf-8"))
        chart = values["properties"]["platformAgent"]["properties"]["integration"]["properties"]["billingExport"]
        crd = _crd_billing_schema()
        for path in (
            ("jobProject",),
            ("location",),
            ("maxBytesBilledPerQuery",),
            ("maxBytesBilledPerDay",),
            ("standardTable", "table"),
            ("standardTable", "partitionColumn"),
            ("detailedTable", "table"),
        ):
            with self.subTest(".".join(path)):
                left, right = chart, crd
                for part in path:
                    left, right = left["properties"][part], right["properties"][part]
                self.assertEqual(left["pattern"], right["pattern"])
                self.assertEqual(left["maxLength"], right["maxLength"])
        for table in ("standardTable", "detailedTable"):
            with self.subTest(f"{table}.viewSources"):
                left = chart["properties"][table]["properties"]["viewSources"]
                right = crd["properties"][table]["properties"]["viewSources"]
                self.assertEqual(left["maxItems"], right["maxItems"])
                self.assertEqual(left["items"]["pattern"], right["items"]["pattern"])
        self.assertEqual(set(chart["properties"]), set(crd["properties"]))

    def test_the_web_console_cannot_write_it(self) -> None:
        # The admission policy that bounds the web console lists the keys of
        # spec.integration it may change; nothing running inside the install
        # may turn billing queries on or point them at another table.
        policy = (_CHART / "templates" / "web-console-cr-admission-policy.yaml").read_text(encoding="utf-8")
        self.assertIn("['forges', 'repositories', 'github']", policy)
        self.assertNotIn("billingExport", policy)


if __name__ == "__main__":
    unittest.main()
