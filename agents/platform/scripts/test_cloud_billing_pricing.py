#!/usr/bin/env python3
"""Unit tests for agents/platform/scripts/cloud_billing_pricing.py."""

from __future__ import annotations

import io
import json
import os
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
    """Stub ApiSession recording GET URLs and timeouts and returning canned responses."""

    def __init__(self, responses: list[FakeApiResponse]) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []
        self.timeouts: list[float | None] = []

    def get(self, url: str, timeout: float | None = None) -> FakeApiResponse:
        self.urls.append(url)
        self.timeouts.append(timeout)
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

    def test_fetch_catalog_services_and_skus_paginate_over_api_session_with_timeout(self) -> None:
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
        services = pricing.fetch_catalog_services(session, page_size=50, timeout=15.0)
        self.assertEqual(2, len(services))
        self.assertIn("https://cloudbilling.googleapis.com/v1/services?pageSize=50", session.urls[0])
        self.assertIn("pageToken=page-2", session.urls[1])
        self.assertEqual([15.0, 15.0], session.timeouts[:2])

        skus = pricing.fetch_service_skus(session, "6F81-5844-456A", page_size=100, max_pages=2, timeout=20.0)
        self.assertEqual(2, len(skus))
        self.assertIn(
            "https://cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus?currencyCode=USD&pageSize=100",
            session.urls[2],
        )
        self.assertIn("pageToken=sku-page-2", session.urls[3])
        self.assertEqual([20.0, 20.0], session.timeouts[2:4])

    def test_fetch_service_skus_raises_pricing_error_on_broker_refusal(self) -> None:
        session = FakeApiSession(
            [FakeApiResponse(403, {"status": "blocked", "rule": "gcp.api.path"}, text="blocked by api_policy")]
        )
        with self.assertRaises(pricing.PricingError) as ctx:
            pricing.fetch_service_skus(session, "6F81-5844-456A")
        self.assertIn("HTTP 403", str(ctx.exception))

    def test_classify_sku_ignores_noisy_non_standard_catalog_skus(self) -> None:
        noise_skus = [
            {
                "skuId": "NOISE-EXT-RAM",
                "description": "N2 Extended Memory Ram running in Americas",
                "category": {"resourceGroup": "N2", "usageType": "OnDemand"},
                "serviceRegions": ["us-central1"],
                "pricingInfo": [
                    {
                        "pricingExpression": {
                            "usageUnit": "GiBy.h",
                            "tieredRates": [{"unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 99999000}}],
                        }
                    }
                ],
            },
            {
                "skuId": "NOISE-CONF-CPU",
                "description": "Confidential N2D AMD Instance Core running in Americas",
                "category": {"resourceGroup": "N2D", "usageType": "OnDemand"},
                "serviceRegions": ["us-central1"],
                "pricingInfo": [
                    {
                        "pricingExpression": {
                            "usageUnit": "h",
                            "tieredRates": [{"unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 88888000}}],
                        }
                    }
                ],
            },
            {
                "skuId": "NOISE-CUSTOM-CPU",
                "description": "N2 Custom Instance Core running in Americas",
                "category": {"resourceGroup": "N2", "usageType": "OnDemand"},
                "serviceRegions": ["us-central1"],
                "pricingInfo": [
                    {
                        "pricingExpression": {
                            "usageUnit": "h",
                            "tieredRates": [{"unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 77777000}}],
                        }
                    }
                ],
            },
            {
                "skuId": "NOISE-AP-PERF",
                "description": "Autopilot Performance Pod mCPU Requests (us-central1)",
                "category": {"resourceGroup": "GKEAutopilotPods", "usageType": "OnDemand"},
                "serviceRegions": ["us-central1"],
                "pricingInfo": [
                    {
                        "pricingExpression": {
                            "usageUnit": "1000.mCPU.h",
                            "tieredRates": [{"unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 99000000}}],
                        }
                    }
                ],
            },
            {
                "skuId": "NOISE-AP-STORAGE",
                "description": "Autopilot Pod Ephemeral Storage Requests (us-central1)",
                "category": {"resourceGroup": "GKEAutopilotPods", "usageType": "OnDemand"},
                "serviceRegions": ["us-central1"],
                "pricingInfo": [
                    {
                        "pricingExpression": {
                            "usageUnit": "GiBy.h",
                            "tieredRates": [{"unitPrice": {"currencyCode": "USD", "units": "0", "nanos": 55000000}}],
                        }
                    }
                ],
            },
        ]
        catalog = pricing.extract_catalog_rates(
            [*noise_skus, *pricing.REFERENCE_US_CENTRAL1_SKUS],
            "us-central1",
            pricing.PRICING_SOURCE_CATALOG_FIXTURE,
        )
        self.assertEqual("6F81-N2-RAM-OD-USC1", catalog.vm_rates[("n2", "on-demand", "ram")].sku_id)
        self.assertEqual("6F81-N2-CORE-OD-USC1", catalog.vm_rates[("n2", "on-demand", "cpu")].sku_id)
        self.assertEqual("6F81-N2D-CORE-OD-USC1", catalog.vm_rates[("n2d", "on-demand", "cpu")].sku_id)
        self.assertEqual(
            "CCD8-GKE-AUTOPILOT-CPU-OD-USC1",
            catalog.autopilot_rates[("on-demand", "autopilot_pod_cpu")].sku_id,
        )
        self.assertEqual(
            "CCD8-GKE-AUTOPILOT-RAM-OD-USC1",
            catalog.autopilot_rates[("on-demand", "autopilot_pod_ram")].sku_id,
        )

    def test_parse_machine_shape_rejects_conflicting_overrides_and_custom_shapes(self) -> None:
        with self.assertRaises(pricing.PricingError) as ctx_vcpu:
            pricing.parse_machine_shape("n2-standard-8", override_vcpu=16.0)
        self.assertIn("Cannot override --vcpu", str(ctx_vcpu.exception))

        with self.assertRaises(pricing.PricingError) as ctx_mem:
            pricing.parse_machine_shape("n2-standard-8", override_memory_gib=64.0)
        self.assertIn("Cannot override --memory-gib", str(ctx_mem.exception))

        with self.assertRaises(pricing.PricingError) as ctx_custom:
            pricing.parse_machine_shape("n2-custom-8-32768")
        self.assertIn("Unrecognized or custom machine type", str(ctx_custom.exception))

        bare_shape = pricing.parse_machine_shape("n2", override_vcpu=16.0)
        self.assertEqual("n2-standard-16", bare_shape.machine_type)
        self.assertEqual(16.0, bare_shape.vcpu)
        self.assertEqual(64.0, bare_shape.memory_gib)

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
            pricing_mode="on-demand",
        )
        rows = {row["family"]: row for row in vm_comp["comparisons"]}
        self.assertEqual(set(pricing.SUPPORTED_VM_FAMILIES), set(rows))

        self.assertEqual(30.0, rows["n1"]["memory_gib_per_node"])
        self.assertAlmostEqual(1.5200, rows["n1"]["pool_hourly_usd"], places=4)
        self.assertAlmostEqual(1109.59, rows["n1"]["pool_monthly_usd"], places=2)
        self.assertEqual(0.0, rows["n1"]["delta_percent"])

        self.assertEqual(32.0, rows["n2"]["memory_gib_per_node"])
        self.assertAlmostEqual(1.5539, rows["n2"]["pool_hourly_usd"], places=4)
        self.assertAlmostEqual(1134.34, rows["n2"]["pool_monthly_usd"], places=2)
        self.assertAlmostEqual(24.74, rows["n2"]["delta_pool_monthly_usd"], places=2)
        self.assertAlmostEqual(2.23, rows["n2"]["delta_percent"], places=2)

        self.assertAlmostEqual(1.4605, rows["n4"]["pool_hourly_usd"], places=4)
        self.assertAlmostEqual(1066.15, rows["n4"]["pool_monthly_usd"], places=2)
        self.assertAlmostEqual(-43.44, rows["n4"]["delta_pool_monthly_usd"], places=2)
        self.assertAlmostEqual(-3.92, rows["n4"]["delta_percent"], places=2)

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
            pricing_mode="spot",
        )
        rows = {row["family"]: row for row in spot_comp["comparisons"]}
        self.assertIn("SPOT", rows["n2"]["cpu_sku_id"])
        self.assertLess(rows["n2"]["node_hourly_usd"], 0.12)
        self.assertLess(rows["n4"]["node_hourly_usd"], rows["n2"]["node_hourly_usd"])

    def test_regional_reference_estimate_marks_source_and_sku_ids_distinctly(self) -> None:
        catalog = pricing.resolve_regional_catalog("europe-west1", offline=True)
        self.assertEqual(pricing.PRICING_SOURCE_CATALOG_REGIONAL_ESTIMATE, catalog.pricing_source)
        n2_cpu_sku = catalog.vm_rates[("n2", "on-demand", "cpu")]
        self.assertTrue(n2_cpu_sku.sku_id.startswith(pricing.REGIONAL_ESTIMATE_SKU_PREFIX))

    def test_gke_tier_comparison_standard_vs_enterprise(self) -> None:
        catalog = pricing.resolve_regional_catalog("us-central1", offline=True)
        tier_comp = pricing.compute_tier_comparison(catalog=catalog, clusters=3)
        self.assertAlmostEqual(0.30, tier_comp["standard"]["total_hourly_usd"], places=4)
        self.assertAlmostEqual(219.00, tier_comp["standard"]["total_monthly_usd"], places=2)
        self.assertAlmostEqual(1.50, tier_comp["enterprise"]["total_hourly_usd"], places=4)
        self.assertAlmostEqual(1095.00, tier_comp["enterprise"]["total_monthly_usd"], places=2)
        self.assertAlmostEqual(876.00, tier_comp["enterprise"]["delta_monthly_usd"], places=2)
        self.assertAlmostEqual(400.0, tier_comp["enterprise"]["delta_percent"], places=2)

    def test_standard_vs_autopilot_mode_comparison_and_missing_mgmt_fee_error(self) -> None:
        catalog = pricing.resolve_regional_catalog("us-central1", offline=True)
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

        mode_94 = pricing.compute_mode_comparison(
            catalog=catalog,
            standard_machine_type="n2-standard-8",
            nodes=4,
            pod_vcpu_requests=30.0,
            pod_memory_gib_requests=120.0,
        )
        self.assertEqual("GKE Standard", mode_94["lower_cost_mode"])
        self.assertGreater(mode_94["autopilot_pods"]["monthly_usd"], mode_94["standard_pool"]["monthly_usd"])

        catalog_without_mgmt = pricing.RegionalCatalog(
            region=catalog.region,
            pricing_source=catalog.pricing_source,
            vm_rates=catalog.vm_rates,
            gke_tier_rates={},
            autopilot_rates=catalog.autopilot_rates,
        )
        with self.assertRaises(pricing.PricingError) as ctx:
            pricing.compute_mode_comparison(
                catalog=catalog_without_mgmt,
                standard_machine_type="n2-standard-8",
                nodes=4,
                pod_vcpu_requests=24.0,
                pod_memory_gib_requests=96.0,
                include_management_fee=True,
            )
        self.assertIn("Missing GKE Standard cluster management fee SKU", str(ctx.exception))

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

    def test_require_live_resolves_services_and_skus_and_checks_exec_url(self) -> None:
        fake_session = FakeApiSession(
            [
                FakeApiResponse(
                    200,
                    {
                        "services": [
                            {"serviceId": "6F81-5844-456A", "displayName": "Compute Engine"},
                            {"serviceId": "CCD8-9BF1-090E", "displayName": "Kubernetes Engine"},
                        ]
                    },
                ),
                FakeApiResponse(200, {"skus": list(pricing.REFERENCE_US_CENTRAL1_SKUS)}),
                FakeApiResponse(200, {"skus": list(pricing.REFERENCE_US_CENTRAL1_SKUS)}),
            ]
        )
        catalog = pricing.resolve_regional_catalog("us-central1", require_live=True, session=fake_session)
        self.assertEqual(pricing.PRICING_SOURCE_CATALOG_LIVE, catalog.pricing_source)
        self.assertEqual(3, len(fake_session.urls))
        self.assertIn("/v1/services?pageSize=5000", fake_session.urls[0])
        self.assertIn("/v1/services/6F81-5844-456A/skus?currencyCode=USD&pageSize=5000", fake_session.urls[1])
        self.assertIn("/v1/services/CCD8-9BF1-090E/skus?currencyCode=USD&pageSize=5000", fake_session.urls[2])

        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": "http://127.0.0.1:8765"}, clear=True):
            self.assertTrue(pricing._broker_relay_configured())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(pricing._broker_relay_configured())
            with self.assertRaises(pricing.PricingError):
                pricing.resolve_regional_catalog("us-central1", require_live=True)

        failing_session = FakeApiSession([FakeApiResponse(503, {"error": "unavailable"})])
        with self.assertRaises(pricing.PricingError):
            pricing.resolve_regional_catalog("us-central1", require_live=True, session=failing_session)

    def test_vcpu_and_memory_overrides_propagate_to_mode_and_target_comparisons(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = pricing.main(
                [
                    "--offline",
                    "--machine-types",
                    "n2",
                    "--vcpu",
                    "16",
                    "--memory-gib",
                    "64",
                    "--nodes",
                    "2",
                    "--compare-modes",
                    "--format",
                    "json",
                ]
            )
        self.assertEqual(0, exit_code)
        payload = json.loads(buf.getvalue())
        self.assertEqual("n2-standard-16", payload["mode_comparison"]["standard_pool"]["machine_type"])
        self.assertEqual(32.0, payload["mode_comparison"]["standard_pool"]["provisioned_vcpu"])
        self.assertEqual(128.0, payload["mode_comparison"]["standard_pool"]["provisioned_memory_gib"])
        self.assertEqual(32.0, payload["mode_comparison"]["autopilot_pods"]["pod_vcpu_requests"])
        self.assertEqual(128.0, payload["mode_comparison"]["autopilot_pods"]["pod_memory_gib_requests"])

        buf_src = io.StringIO()
        with redirect_stdout(buf_src):
            exit_src = pricing.main(
                [
                    "--offline",
                    "--source-machine",
                    "n1",
                    "--target-machines",
                    "n2,n4",
                    "--vcpu",
                    "16",
                    "--format",
                    "json",
                ]
            )
        self.assertEqual(0, exit_src)
        src_payload = json.loads(buf_src.getvalue())
        families = [row["machine_type"] for row in src_payload["vm_comparison"]["comparisons"]]
        self.assertEqual(["n1-standard-16", "n2-standard-16", "n4-standard-16"], families)

    def test_hours_per_month_validation_and_dynamic_markdown_headers(self) -> None:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(pricing.EXIT_ERROR, pricing.main(["--offline", "--hours-per-month", "0"]))
            self.assertEqual(pricing.EXIT_ERROR, pricing.main(["--offline", "--hours-per-month", "-10"]))

        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = pricing.main(
                [
                    "--offline",
                    "--machine-types",
                    "n2-standard-8,n4-standard-8",
                    "--compare-modes",
                    "--compare-tiers",
                    "--hours-per-month",
                    "672",
                ]
            )
        self.assertEqual(0, exit_code)
        report = buf.getvalue()
        self.assertIn("HOURS_PER_MONTH: 672", report)
        self.assertIn("Pool $/mo (672h)", report)
        self.assertIn("Total $/mo (672h)", report)
        self.assertNotIn("(730h)", report)

    def test_default_live_probe_falls_back_to_reference_when_relay_fails(self) -> None:
        failing_session = FakeApiSession([FakeApiResponse(403, {"error": "forbidden"})])
        with (
            mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": "http://127.0.0.1:8765"}, clear=True),
            mock.patch.dict(sys.modules, {"credential_proxy_client": mock.MagicMock(ApiSession=lambda: failing_session)}),
        ):
            catalog = pricing.resolve_regional_catalog("us-central1", require_live=False, offline=False)
        self.assertEqual(pricing.PRICING_SOURCE_CATALOG_REFERENCE, catalog.pricing_source)

    def test_compare_modes_default_std_machine_accepts_vcpu_override_and_nan_guards(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = pricing.main(["--offline", "compare-modes", "--vcpu", "16", "--nodes", "4", "--format", "json"])
        self.assertEqual(0, exit_code)
        payload = json.loads(buf.getvalue())
        self.assertEqual("n2-standard-16", payload["mode_comparison"]["standard_pool"]["machine_type"])

        highmem_shape = pricing.parse_machine_shape("n2", override_vcpu=8, override_memory_gib=64)
        self.assertEqual("n2-highmem-8", highmem_shape.machine_type)
        custom_shape = pricing.parse_machine_shape("n2", override_vcpu=8, override_memory_gib=40)
        self.assertEqual("n2-custom-8-40", custom_shape.machine_type)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            for bad_args in (
                ["--offline", "--machine-types", "n2", "--vcpu", "nan"],
                ["--offline", "--machine-types", "n2", "--vcpu", "inf"],
                ["--offline", "--machine-types", "n2", "--vcpu", "0.5"],
                ["--offline", "--machine-types", "n2", "--vcpu", "1e308"],
                ["--offline", "--machine-types", "n2-standard-8", "--vcpu", "nan"],
                ["--offline", "--machine-types", "n2-standard-8", "--memory-gib", "nan"],
                ["--offline", "--machine-types", f"n2-standard-{'9' * 400}"],
                ["--offline", "--hours-per-month", "nan"],
                ["--offline", "--hours-per-month", "inf"],
                ["--offline", "--output", "/nonexistent_dir_xyz/out.md"],
            ):
                self.assertEqual(pricing.EXIT_ERROR, pricing.main(bad_args), bad_args)

        self.assertEqual(8.0, pricing.parse_machine_shape("n2-highcpu-8").memory_gib)
        self.assertEqual("n2-highcpu-8", pricing.parse_machine_shape("n2", override_vcpu=8, override_memory_gib=8).machine_type)
        self.assertEqual(16.0, pricing.parse_machine_shape("n4-highcpu-8").memory_gib)

        buf_mt = io.StringIO()
        with redirect_stdout(buf_mt):
            exit_mt = pricing.main(
                ["--offline", "--source-machine", "n1-standard-16", "--machine-types", "n2,n4", "--format", "json"]
            )
        self.assertEqual(0, exit_mt)
        mt_payload = json.loads(buf_mt.getvalue())
        self.assertEqual(
            ["n1-standard-16", "n2-standard-16", "n4-standard-16"],
            [row["machine_type"] for row in mt_payload["vm_comparison"]["comparisons"]],
        )

        zero_sku = {
            "skuId": "ZERO",
            "pricingInfo": [{"pricingExpression": {"usageUnit": "h", "tieredRates": [{"unitPrice": {"units": "0", "nanos": 0}}]}}],
        }
        self.assertIsNone(pricing.parse_sku_unit_rate(zero_sku))

        buf_pod = io.StringIO()
        with redirect_stdout(buf_pod):
            exit_pod = pricing.main(["--offline", "--pod-vcpu", "24", "--format", "json"])
        self.assertEqual(0, exit_pod)
        self.assertIn("mode_comparison", json.loads(buf_pod.getvalue()))

        buf_dup = io.StringIO()
        with redirect_stdout(buf_dup):
            exit_dup = pricing.main(
                ["--offline", "--source-machine", "n1", "--target-machines", "n1,n2,n4", "--format", "json"]
            )
        self.assertEqual(0, exit_dup)
        dup_rows = [row["machine_type"] for row in json.loads(buf_dup.getvalue())["vm_comparison"]["comparisons"]]
        self.assertEqual(["n1-standard-8", "n2-standard-8", "n4-standard-8"], dup_rows)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(pricing.EXIT_ERROR, pricing.main(["--offline", "--nodes", str(10**310)]))

        buf_mixed = io.StringIO()
        with redirect_stdout(buf_mixed):
            exit_mixed = pricing.main(
                ["--offline", "--machine-types", "n1,N1-STANDARD-8,n1-standard-8,n2", "--format", "json"]
            )
        self.assertEqual(0, exit_mixed)
        mixed_rows = [row["machine_type"] for row in json.loads(buf_mixed.getvalue())["vm_comparison"]["comparisons"]]
        self.assertEqual(["n1-standard-8", "n2-standard-8"], mixed_rows)

        buf_predef = io.StringIO()
        with redirect_stdout(buf_predef):
            exit_predef = pricing.main(
                [
                    "--offline",
                    "--source-machine",
                    "n1-standard-8",
                    "--target-machines",
                    "n2",
                    "--vcpu",
                    "8",
                    "--memory-gib",
                    "30",
                    "--format",
                    "json",
                ]
            )
        self.assertEqual(0, exit_predef)
        predef_rows = [row["machine_type"] for row in json.loads(buf_predef.getvalue())["vm_comparison"]["comparisons"]]
        self.assertEqual(["n1-standard-8", "n2-custom-8-30"], predef_rows)

        buf_mem16 = io.StringIO()
        with redirect_stdout(buf_mem16):
            exit_mem16 = pricing.main(
                ["--offline", "--source-machine", "n1-standard-16", "--target-machines", "n2,n4", "--memory-gib", "60", "--format", "json"]
            )
        self.assertEqual(0, exit_mem16)
        self.assertEqual(
            ["n1-standard-16", "n2-custom-16-60", "n4-custom-16-60"],
            [row["machine_type"] for row in json.loads(buf_mem16.getvalue())["vm_comparison"]["comparisons"]],
        )

        buf_hm = io.StringIO()
        with redirect_stdout(buf_hm):
            exit_hm = pricing.main(
                ["--offline", "--source-machine", "n1-highmem-8", "--target-machines", "n2,n4", "--vcpu", "8", "--format", "json"]
            )
        self.assertEqual(0, exit_hm)
        self.assertEqual(
            ["n1-highmem-8", "n2-highmem-8", "n4-highmem-8"],
            [row["machine_type"] for row in json.loads(buf_hm.getvalue())["vm_comparison"]["comparisons"]],
        )

        bad_unit_sku = {
            "skuId": "BADUNIT",
            "pricingInfo": [{"pricingExpression": {"usageUnit": "d", "tieredRates": [{"unitPrice": {"units": "1", "nanos": 0}}]}}],
        }
        self.assertIsNone(pricing.parse_sku_unit_rate(bad_unit_sku))
        overflow_mcpu_sku = {
            "skuId": "OVERFLOWMCPU",
            "pricingInfo": [{"pricingExpression": {"usageUnit": "mCPU.h", "tieredRates": [{"unitPrice": {"units": "1e306", "nanos": 0}}]}}],
        }
        self.assertIsNone(pricing.parse_sku_unit_rate(overflow_mcpu_sku))


if __name__ == "__main__":
    unittest.main()
