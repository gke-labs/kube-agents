#!/usr/bin/env python3
"""Unit tests for agents/platform/scripts/cloud_billing_pricing.py."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cloud_billing_pricing as pricing


class FakeApiResponse:
    """Minimal ApiResponse stub matching credential_proxy_client.ApiResponse."""

    def __init__(self, status_code: int, payload: object, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload)

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> object:
        return self._payload


class FakeApiSession:
    """Stub ApiSession recording GET URLs and returning canned responses."""

    def __init__(self, responses: list[FakeApiResponse]) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []

    def get(self, url: str) -> FakeApiResponse:
        self.urls.append(url)
        if not self.responses:
            return FakeApiResponse(500, {"error": "exhausted responses"})
        return self.responses.pop(0)


class CloudBillingPricingUnitTest(unittest.TestCase):
    """Tests for Cloud Billing Catalog SKU parsing and cost comparison logic."""

    def test_parse_sku_unit_rate_converts_units_and_nanos(self) -> None:
        sku = {
            "skuId": "ABCD-1234-EFGH",
            "description": "N2 Instance Core running in Americas",
            "category": {
                "serviceDisplayName": "Compute Engine",
                "resourceFamily": "Compute",
                "resourceGroup": "N2",
                "usageType": "OnDemand",
            },
            "serviceRegions": ["us-central1"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnit": "h",
                        "displayQuantity": 1,
                        "tieredRates": [
                            {
                                "startUsageAmount": 0,
                                "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 0},
                            },
                            {
                                "startUsageAmount": 1,
                                "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 31611000},
                            },
                        ],
                    }
                }
            ],
        }
        rate = pricing.parse_sku_unit_rate(sku)
        self.assertIsNotNone(rate)
        assert rate is not None
        self.assertEqual("ABCD-1234-EFGH", rate.sku_id)
        self.assertAlmostEqual(0.031611, rate.hourly_usd, places=6)
        self.assertEqual("OnDemand", rate.usage_type)

    def test_parse_sku_unit_rate_normalizes_mcpu_and_monthly_units(self) -> None:
        mcpu_sku = {
            "skuId": "AP-MCPU-1",
            "description": "Autopilot Pod mCPU Requests",
            "category": {"usageType": "OnDemand"},
            "serviceRegions": ["us-central1"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnit": "mCPU.h",
                        "tieredRates": [
                            {
                                "startUsageAmount": 0,
                                "unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 44500},
                            }
                        ],
                    }
                }
            ],
        }
        mcpu_rate = pricing.parse_sku_unit_rate(mcpu_sku)
        self.assertIsNotNone(mcpu_rate)
        assert mcpu_rate is not None
        self.assertAlmostEqual(0.0445, mcpu_rate.hourly_usd, places=6)

        monthly_sku = {
            "skuId": "RAM-MO-1",
            "description": "N4 Instance Ram",
            "category": {"usageType": "OnDemand"},
            "serviceRegions": ["us-central1"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnit": "GiBy.mo",
                        "tieredRates": [
                            {
                                "startUsageAmount": 0,
                                "unitPrice": {"currencyCode": "USD", "units": "2", "nanos": 876200000},
                            }
                        ],
                    }
                }
            ],
        }
        monthly_rate = pricing.parse_sku_unit_rate(monthly_sku)
        self.assertIsNotNone(monthly_rate)
        assert monthly_rate is not None
        self.assertAlmostEqual(2.8762 / 730.0, monthly_rate.hourly_usd, places=6)

    def test_fetch_catalog_services_and_skus_paginate_over_api_session(self) -> None:
        session = FakeApiSession(
            [
                FakeApiResponse(
                    200,
                    {
                        "services": [{"serviceId": "6F81-5844-456A", "displayName": "Compute Engine"}],
                        "nextPageToken": "page-2",
                    },
                ),
                FakeApiResponse(
                    200,
                    {
                        "services": [{"serviceId": "CCD8-9BF1-090E", "displayName": "Kubernetes Engine"}],
                    },
                ),
                FakeApiResponse(
                    200,
                    {
                        "skus": [pricing.REFERENCE_US_CENTRAL1_SKUS[0]],
                        "nextPageToken": "sku-page-2",
                    },
                ),
                FakeApiResponse(
                    200,
                    {
                        "skus": [pricing.REFERENCE_US_CENTRAL1_SKUS[1]],
                    },
                ),
            ]
        )
        services = pricing.fetch_catalog_services(session, page_size=50)
        self.assertEqual(2, len(services))
        self.assertIn("https://cloudbilling.googleapis.com/v1/services?pageSize=50", session.urls[0])
        self.assertIn("pageToken=page-2", session.urls[1])

        skus = pricing.fetch_service_skus(session, "6F81-5844-456A", page_size=100, max_pages=2)
        self.assertEqual(2, len(skus))
        self.assertIn(
            "https://cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus?currencyCode=USD&pageSize=100",
            session.urls[2],
        )
        self.assertIn("pageToken=sku-page-2", session.urls[3])

    def test_fetch_service_skus_raises_pricing_error_on_broker_refusal(self) -> None:
        session = FakeApiSession(
            [FakeApiResponse(403, {"status": "blocked", "rule": "gcp.api.path"}, text="blocked by api_policy")]
        )
        with self.assertRaises(pricing.PricingError) as ctx:
            pricing.fetch_service_skus(session, "6F81-5844-456A")
        self.assertIn("HTTP 403", str(ctx.exception))

    def test_vm_family_comparison_across_all_supported_families(self) -> None:
        catalog = pricing.resolve_regional_catalog("us-central1", offline=True)
        vm_comp = pricing.compute_vm_comparison(
            catalog=catalog,
            machine_types=[
                "n1-standard-8",
                "e2-standard-8",
                "n2-standard-8",
                "n2d-standard-8",
                "n4-standard-8",
                "c3-standard-8",
                "c4-standard-8",
            ],
            nodes=4,
            billing_mode="on-demand",
        )
        rows = {row["family"]: row for row in vm_comp["comparisons"]}
        self.assertEqual(set(pricing.SUPPORTED_VM_FAMILIES), set(rows))

        # n1-standard-8: 8 vCPU * 0.031611 + 30 GiB * 0.004237 = 0.379998/node/hr -> 4 nodes = 1.519992/hr, $1109.59/mo
        self.assertEqual(30.0, rows["n1"]["memory_gib_per_node"])
        self.assertAlmostEqual(1.5200, rows["n1"]["pool_hourly_usd"], places=4)
        self.assertAlmostEqual(1109.59, rows["n1"]["pool_monthly_usd"], places=2)
        self.assertEqual(0.0, rows["n1"]["delta_percent"])

        # n2-standard-8: 8 vCPU * 0.031611 + 32 GiB * 0.004237 = 0.388472/node/hr -> 4 nodes = 1.553888/hr, $1134.34/mo (+2.23%)
        self.assertEqual(32.0, rows["n2"]["memory_gib_per_node"])
        self.assertAlmostEqual(1.5539, rows["n2"]["pool_hourly_usd"], places=4)
        self.assertAlmostEqual(1134.34, rows["n2"]["pool_monthly_usd"], places=2)
        self.assertAlmostEqual(24.74, rows["n2"]["delta_pool_monthly_usd"], places=2)
        self.assertAlmostEqual(2.23, rows["n2"]["delta_percent"], places=2)

        # n4-standard-8: 8 vCPU * 0.029880 + 32 GiB * 0.003940 = 0.365120/node/hr -> 4 nodes = 1.460480/hr, $1066.15/mo (-3.92%)
        self.assertAlmostEqual(1.4605, rows["n4"]["pool_hourly_usd"], places=4)
        self.assertAlmostEqual(1066.15, rows["n4"]["pool_monthly_usd"], places=2)
        self.assertAlmostEqual(-43.44, rows["n4"]["delta_pool_monthly_usd"], places=2)
        self.assertAlmostEqual(-3.92, rows["n4"]["delta_percent"], places=2)

        # e2-standard-8 and n2d-standard-8 are lower than n1-standard-8; c3 and c4 are higher.
        self.assertLess(rows["e2"]["pool_monthly_usd"], rows["n1"]["pool_monthly_usd"])
        self.assertLess(rows["n2d"]["pool_monthly_usd"], rows["n1"]["pool_monthly_usd"])
        self.assertGreater(rows["c3"]["pool_monthly_usd"], rows["n2"]["pool_monthly_usd"])
        self.assertGreater(rows["c4"]["pool_monthly_usd"], rows["c3"]["pool_monthly_usd"])

    def test_spot_vm_comparison_uses_preemptible_sku_rates(self) -> None:
        catalog = pricing.resolve_regional_catalog("us-central1", offline=True)
        spot_comp = pricing.compute_vm_comparison(
            catalog=catalog,
            machine_types=["n2-standard-8", "n4-standard-8"],
            nodes=2,
            billing_mode="spot",
        )
        rows = {row["family"]: row for row in spot_comp["comparisons"]}
        self.assertIn("SPOT", rows["n2"]["cpu_sku_id"])
        self.assertLess(rows["n2"]["node_hourly_usd"], 0.12)
        self.assertLess(rows["n4"]["node_hourly_usd"], rows["n2"]["node_hourly_usd"])

    def test_gke_tier_comparison_standard_vs_enterprise(self) -> None:
        catalog = pricing.resolve_regional_catalog("us-central1", offline=True)
        tier_comp = pricing.compute_tier_comparison(catalog=catalog, clusters=3)
        self.assertAlmostEqual(0.30, tier_comp["standard"]["total_hourly_usd"], places=4)
        self.assertAlmostEqual(219.00, tier_comp["standard"]["total_monthly_usd"], places=2)
        self.assertAlmostEqual(1.50, tier_comp["enterprise"]["total_hourly_usd"], places=4)
        self.assertAlmostEqual(1095.00, tier_comp["enterprise"]["total_monthly_usd"], places=2)
        self.assertAlmostEqual(876.00, tier_comp["enterprise"]["delta_monthly_usd"], places=2)
        self.assertAlmostEqual(400.0, tier_comp["enterprise"]["delta_percent"], places=2)

    def test_standard_vs_autopilot_mode_comparison(self) -> None:
        catalog = pricing.resolve_regional_catalog("us-central1", offline=True)
        # At 24 vCPU / 96 GiB requested on a 4-node n2-standard-8 pool (75% utilization), Autopilot is slightly cheaper.
        mode_75 = pricing.compute_mode_comparison(
            catalog=catalog,
            standard_machine_type="n2-standard-8",
            nodes=4,
            pod_vcpu_requests=24.0,
            pod_memory_gib_requests=96.0,
        )
        self.assertEqual("GKE Autopilot", mode_75["lower_cost_mode"])
        self.assertAlmostEqual(1134.34, mode_75["standard_pool"]["monthly_usd"], places=2)
        self.assertAlmostEqual(1124.61, mode_75["autopilot_pods"]["monthly_usd"], places=2)
        self.assertAlmostEqual(-9.73, mode_75["autopilot_pods"]["delta_monthly_usd"], places=2)
        self.assertAlmostEqual(-0.86, mode_75["autopilot_pods"]["delta_percent"], places=2)

        # At 30 vCPU / 120 GiB requested on a 4-node n2-standard-8 pool (93.75% utilization), Standard is cheaper.
        mode_94 = pricing.compute_mode_comparison(
            catalog=catalog,
            standard_machine_type="n2-standard-8",
            nodes=4,
            pod_vcpu_requests=30.0,
            pod_memory_gib_requests=120.0,
        )
        self.assertEqual("GKE Standard", mode_94["lower_cost_mode"])
        self.assertGreater(mode_94["autopilot_pods"]["monthly_usd"], mode_94["standard_pool"]["monthly_usd"])

    def test_cli_reads_skus_json_fixture_and_renders_markdown_and_json(self) -> None:
        fixture_payload = {"skus": list(pricing.REFERENCE_US_CENTRAL1_SKUS)}
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as tmp:
            json.dump(fixture_payload, tmp)
            tmp.flush()

            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                rc = pricing.main(
                    [
                        "--region",
                        "us-central1",
                        "--skus-json",
                        tmp.name,
                        "--source-machine",
                        "n1-standard-8",
                        "--target-families",
                        "n2,n4",
                        "--nodes",
                        "4",
                        "--standard-machine",
                        "n2-standard-8",
                        "--pod-vcpu",
                        "24",
                        "--pod-memory-gib",
                        "96",
                    ]
                )
            self.assertEqual(pricing.EXIT_OK, rc)
            md_out = stdout_buf.getvalue()
            self.assertIn("PRICING_SOURCE: CLOUD_BILLING_CATALOG_FIXTURE", md_out)
            self.assertIn("n1-standard-8", md_out)
            self.assertIn("n2-standard-8", md_out)
            self.assertIn("n4-standard-8", md_out)
            self.assertIn("$1,109.59", md_out)
            self.assertIn("$1,134.34", md_out)
            self.assertIn("$1,066.15", md_out)
            self.assertIn("$1,124.61", md_out)
            self.assertIn("VERDICT: OK", md_out)

            json_buf = io.StringIO()
            with redirect_stdout(json_buf):
                rc_json = pricing.main(
                    [
                        "--region",
                        "us-central1",
                        "--skus-json",
                        tmp.name,
                        "--machine-types",
                        "n1-standard-8,n2-standard-8",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(pricing.EXIT_OK, rc_json)
            parsed = json.loads(json_buf.getvalue())
            self.assertEqual("CLOUD_BILLING_CATALOG_FIXTURE", parsed["pricing_source"])
            self.assertEqual(2, len(parsed["vm_comparison"]["comparisons"]))

    def test_cli_fails_closed_on_missing_or_invalid_inputs(self) -> None:
        bad_cases = (
            ["--region", "mars-central9", "--offline"],
            ["--region", "us-central1", "--machine-types", "z9-standard-8", "--offline"],
            ["--region", "us-central1", "--skus-json", "/nonexistent/path/skus.json"],
            ["--region", "us-central1", "--skus-json", '{"skus": []}', "--machine-types", "n2-standard-8"],
        )
        for argv in bad_cases:
            with self.subTest(argv=argv):
                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()
                with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                    rc = pricing.main(argv)
                self.assertEqual(pricing.EXIT_ERROR, rc)
                self.assertIn("VERDICT: ERROR", stdout_buf.getvalue())
                self.assertIn("ERROR:", stderr_buf.getvalue())

    def test_require_live_uses_api_session_and_fails_closed_when_unavailable(self) -> None:
        fake_session = FakeApiSession(
            [
                FakeApiResponse(200, {"skus": list(pricing.REFERENCE_US_CENTRAL1_SKUS)}),
                FakeApiResponse(200, {"skus": list(pricing.REFERENCE_US_CENTRAL1_SKUS)}),
            ]
        )
        catalog = pricing.resolve_regional_catalog("us-central1", require_live=True, session=fake_session)
        self.assertEqual(pricing.PRICING_SOURCE_CATALOG_LIVE, catalog.pricing_source)
        self.assertEqual(2, len(fake_session.urls))

        failing_session = FakeApiSession([FakeApiResponse(503, {"error": "unavailable"})])
        with self.assertRaises(pricing.PricingError):
            pricing.resolve_regional_catalog("us-central1", require_live=True, session=failing_session)


if __name__ == "__main__":
    unittest.main()
