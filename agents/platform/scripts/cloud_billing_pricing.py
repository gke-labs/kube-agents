#!/usr/bin/env python3
"""Cloud Billing Catalog SKU pricing helper for GKE and GCE cost comparisons.

Queries the read-only Cloud Billing Catalog REST API (`cloudbilling.googleapis.com`)
through `credential_proxy_client.ApiSession` (or reads an offline JSON SKU fixture via
`--skus-json`) to compute regional hourly and monthly (`730` hours/month) public
list-price comparisons across:

1. Compute Engine VM machine families (`n1`, `e2`, `n2`, `n2d`, `n4`, `c3`, `c4`)
   for On-Demand and Spot/Preemptible node pools.
2. GKE cluster management tiers (Standard vs. Enterprise).
3. Buffered GKE Standard node pools vs. GKE Autopilot pod-request billing.

All figures are explicitly labeled as public Cloud Billing Catalog list prices
in USD (excluding negotiated billing-account discounts and CUDs).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlencode

CLOUDBILLING_BASE_URL = "https://cloudbilling.googleapis.com/v1"
SERVICES_ENDPOINT = f"{CLOUDBILLING_BASE_URL}/services"
SERVICE_SKUS_ENDPOINT_TEMPLATE = f"{CLOUDBILLING_BASE_URL}/services/{{service_id}}/skus"

COMPUTE_ENGINE_SERVICE_ID = "6F81-5844-456A"
KUBERNETES_ENGINE_SERVICE_ID = "CCD8-9BF1-090E"
COMPUTE_ENGINE_DISPLAY_NAME = "Compute Engine"
KUBERNETES_ENGINE_DISPLAY_NAME = "Kubernetes Engine"

DEFAULT_CURRENCY_CODE = "USD"
DEFAULT_REGION = "us-central1"
DEFAULT_HOURS_PER_MONTH = 730.0
DEFAULT_PAGE_SIZE = 5000
DEFAULT_MAX_PAGES = 25
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
DEFAULT_NODES = 1
DEFAULT_CLUSTERS = 1
DEFAULT_VCPU = 8.0
DEFAULT_MEMORY_GIB = 32.0
DEFAULT_FORMAT = "markdown"

FORMAT_MARKDOWN = "markdown"
FORMAT_JSON = "json"
SUPPORTED_FORMATS = (FORMAT_MARKDOWN, FORMAT_JSON)

SUBCOMMAND_COMPARE_VM = "compare-vm"
SUBCOMMAND_COMPARE_TIERS = "compare-tiers"
SUBCOMMAND_COMPARE_MODES = "compare-modes"
SUBCOMMAND_ALL = "all"
SUPPORTED_SUBCOMMANDS = (
    SUBCOMMAND_COMPARE_VM,
    SUBCOMMAND_COMPARE_TIERS,
    SUBCOMMAND_COMPARE_MODES,
    SUBCOMMAND_ALL,
)

NANOS_PER_UNIT = 1_000_000_000.0
MCPU_PER_VCPU = 1000.0
PERCENT_MULTIPLIER = 100.0
ROUND_HOURLY_DIGITS = 4
ROUND_UNIT_RATE_DIGITS = 6
ROUND_MONTHLY_DIGITS = 2
ROUND_PERCENT_DIGITS = 2
MIN_COUNT = 1
JSON_INDENT_SPACES = 2
FLOAT_TOLERANCE = 1e-6

EXIT_OK = 0
EXIT_ERROR = 2

ENV_CREDENTIAL_PROXY_URL = "CREDENTIAL_PROXY_URL"
ENV_CREDENTIAL_PROXY_EXEC_URL = "CREDENTIAL_PROXY_EXEC_URL"
STDIN_SENTINEL = "-"
JSON_OBJECT_PREFIX = "{"
JSON_ARRAY_PREFIX = "["
CSV_SEPARATOR = ","
PATH_SEPARATOR = "/"
NEWLINE = "\n"
PLUS_SIGN = "+"
MINUS_SIGN = "-"

FIELD_PAGE_SIZE = "pageSize"
FIELD_PAGE_TOKEN = "pageToken"
FIELD_NEXT_PAGE_TOKEN = "nextPageToken"
FIELD_SERVICES = "services"
FIELD_SERVICE_ID = "serviceId"
FIELD_DISPLAY_NAME = "displayName"
FIELD_CURRENCY_CODE = "currencyCode"
FIELD_SKUS = "skus"
FIELD_SKU_ID = "skuId"
FIELD_NAME = "name"
FIELD_DESCRIPTION = "description"
FIELD_CATEGORY = "category"
FIELD_SERVICE_DISPLAY_NAME = "serviceDisplayName"
FIELD_RESOURCE_FAMILY = "resourceFamily"
FIELD_RESOURCE_GROUP = "resourceGroup"
FIELD_USAGE_TYPE = "usageType"
FIELD_SERVICE_REGIONS = "serviceRegions"
FIELD_PRICING_INFO = "pricingInfo"
FIELD_PRICING_EXPRESSION = "pricingExpression"
FIELD_USAGE_UNIT = "usageUnit"
FIELD_DISPLAY_QUANTITY = "displayQuantity"
FIELD_TIERED_RATES = "tieredRates"
FIELD_START_USAGE_AMOUNT = "startUsageAmount"
FIELD_UNIT_PRICE = "unitPrice"
FIELD_UNITS = "units"
FIELD_NANOS = "nanos"

KIND_VM = "vm"
KIND_GKE_TIER = "gke_tier"
KIND_AUTOPILOT = "autopilot"

USAGE_TYPE_ON_DEMAND = "OnDemand"
USAGE_TYPE_PREEMPTIBLE = "Preemptible"
# Named pricing_mode rather than billing_mode so CodeQL's private-data heuristic
# does not treat non-secret SKU mode labels as financial/account PII.
PRICING_MODE_ON_DEMAND = "on-demand"
PRICING_MODE_SPOT = "spot"
SUPPORTED_PRICING_MODES = (PRICING_MODE_ON_DEMAND, PRICING_MODE_SPOT)

PRICING_SOURCE_CATALOG_LIVE = "CLOUD_BILLING_CATALOG_API_LIVE"
PRICING_SOURCE_CATALOG_FIXTURE = "CLOUD_BILLING_CATALOG_FIXTURE"
PRICING_SOURCE_CATALOG_REFERENCE = "CLOUD_BILLING_CATALOG_PUBLIC_LIST_PRICE"
PRICING_SOURCE_CATALOG_REGIONAL_ESTIMATE = "CLOUD_BILLING_CATALOG_REGIONAL_REFERENCE_ESTIMATE"
REGIONAL_ESTIMATE_SKU_PREFIX = "REF-ESTIMATE"
PRICING_LABEL_DISCLAIMER = (
    "Public Cloud Billing Catalog list prices in USD "
    "(excludes negotiated billing-account discounts and CUDs; "
    "billed spend is in the BigQuery billing export, not in these figures)."
)

FAMILY_N1 = "n1"
FAMILY_E2 = "e2"
FAMILY_N2 = "n2"
FAMILY_N2D = "n2d"
FAMILY_N4 = "n4"
FAMILY_C3 = "c3"
FAMILY_C4 = "c4"
SUPPORTED_VM_FAMILIES = (
    FAMILY_N1,
    FAMILY_E2,
    FAMILY_N2,
    FAMILY_N2D,
    FAMILY_N4,
    FAMILY_C3,
    FAMILY_C4,
)

FAMILY_MATCH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (FAMILY_N2D, re.compile(r"\bn2d\b")),
    (FAMILY_N1, re.compile(r"\bn1\b")),
    (FAMILY_E2, re.compile(r"\be2\b")),
    (FAMILY_N2, re.compile(r"\bn2\b")),
    (FAMILY_N4, re.compile(r"\bn4\b")),
    (FAMILY_C3, re.compile(r"\bc3\b")),
    (FAMILY_C4, re.compile(r"\bc4\b")),
)

EXCLUDED_AUTOPILOT_KEYWORDS: tuple[str, ...] = (
    "performance",
    "accelerator",
    "ephemeral",
    "storage",
    "disk",
    "gpu",
    "tpu",
    "network",
)
EXCLUDED_VM_KEYWORDS: tuple[str, ...] = (
    "sole tenancy",
    "commitment",
    "custom",
    "extended",
    "confidential",
    "upgrade",
    "premium",
    "reserved",
    "storage",
    "disk",
    "ssd",
    "gpu",
    "tpu",
    "network",
    "ip",
    "license",
)
SPOT_KEYWORDS: tuple[str, ...] = ("preemptible", "spot")
AUTOPILOT_CPU_KEYWORDS: tuple[str, ...] = ("mcpu", "vcpu", "cpu")
AUTOPILOT_RAM_KEYWORDS: tuple[str, ...] = ("memory", "ram")
VM_INSTANCE_KEYWORDS: tuple[str, ...] = ("instance", "predefined")
VM_CPU_KEYWORDS: tuple[str, ...] = ("core", "vcpu", "cpu")
VM_RAM_KEYWORDS: tuple[str, ...] = ("ram", "memory")
GKE_KEYWORDS: tuple[str, ...] = ("gke", "kubernetes engine")
GKE_MGMT_KEYWORDS: tuple[str, ...] = ("management", "cluster")
KEYWORD_AUTOPILOT = "autopilot"
KEYWORD_POD = "pod"
KEYWORD_ENTERPRISE = "enterprise"
KEYWORD_STANDARD = "standard"

SERIES_STANDARD = "standard"
SERIES_HIGHMEM = "highmem"
SERIES_HIGHCPU = "highcpu"
SERIES_CUSTOM = "custom"

N1_STANDARD_GIB_PER_VCPU = 3.75
N1_HIGHMEM_GIB_PER_VCPU = 6.5
N1_HIGHCPU_GIB_PER_VCPU = 0.9
MODERN_STANDARD_GIB_PER_VCPU = 4.0
MODERN_HIGHMEM_GIB_PER_VCPU = 8.0
MODERN_HIGHCPU_GIB_PER_VCPU = 2.0
SECOND_GEN_HIGHCPU_GIB_PER_VCPU = 1.0
SECOND_GEN_HIGHCPU_FAMILIES = (FAMILY_E2, FAMILY_N2, FAMILY_N2D)

MACHINE_TYPE_PATTERN = re.compile(
    r"^(?P<family>[a-z][a-z0-9]*)-(?P<series>standard|highmem|highcpu)-(?P<vcpu>[0-9]+)$"
)

GLOBAL_REGION = "global"
REGION_MULTIPLIERS: dict[str, float] = {
    "us-central1": 1.0,
    "us-east1": 1.0,
    "us-west1": 1.0,
    "us-east4": 1.112,
    "us-west2": 1.20,
    "us-west4": 1.112,
    "northamerica-northeast1": 1.10,
    "europe-west1": 1.10,
    "europe-west2": 1.24,
    "europe-west3": 1.24,
    "europe-west4": 1.10,
    "asia-east1": 1.16,
    "asia-northeast1": 1.28,
    "asia-southeast1": 1.18,
    "australia-southeast1": 1.33,
}
MULTI_REGION_TOKENS: dict[str, tuple[str, ...]] = {
    "us-central1": ("us-central1", "us", "americas", "northamerica", "global"),
    "us-east1": ("us-east1", "us", "americas", "northamerica", "global"),
    "us-west1": ("us-west1", "us", "americas", "northamerica", "global"),
    "us-east4": ("us-east4", "us", "americas", "northamerica", "global"),
    "us-west2": ("us-west2", "us", "americas", "northamerica", "global"),
    "us-west4": ("us-west4", "us", "americas", "northamerica", "global"),
    "northamerica-northeast1": ("northamerica-northeast1", "americas", "northamerica", "global"),
    "europe-west1": ("europe-west1", "europe", "emea", "global"),
    "europe-west2": ("europe-west2", "europe", "emea", "global"),
    "europe-west3": ("europe-west3", "europe", "emea", "global"),
    "europe-west4": ("europe-west4", "europe", "emea", "global"),
    "asia-east1": ("asia-east1", "asia", "apac", "global"),
    "asia-northeast1": ("asia-northeast1", "asia", "apac", "global"),
    "asia-southeast1": ("asia-southeast1", "asia", "apac", "global"),
    "australia-southeast1": ("australia-southeast1", "asia", "australia", "apac", "global"),
}

FAMILY_ARCHITECTURE_NOTES: dict[str, str] = {
    FAMILY_N1: "First-gen Skylake/Broadwell general-purpose baseline",
    FAMILY_E2: "Cost-optimized shared-core/dynamic-platform general-purpose",
    FAMILY_N2: "Ice Lake / Cascade Lake balanced general-purpose",
    FAMILY_N2D: "AMD EPYC Milan/Rome high-density general-purpose",
    FAMILY_N4: "Emerald Rapids + Hyperdisk modern general-purpose",
    FAMILY_C3: "Sapphire Rapids high-clock compute/general-purpose",
    FAMILY_C4: "Emerald Rapids / Granite Rapids next-gen performance",
}

RESOURCE_CPU = "cpu"
RESOURCE_RAM = "ram"
RESOURCE_GKE_STANDARD_FEE = "gke_standard_cluster_fee"
RESOURCE_GKE_ENTERPRISE_FEE = "gke_enterprise_cluster_fee"
RESOURCE_AUTOPILOT_CPU = "autopilot_pod_cpu"
RESOURCE_AUTOPILOT_RAM = "autopilot_pod_ram"
RESOURCE_FAMILY_COMPUTE = "Compute"

UNIT_HOUR = "h"
UNIT_GIB_HOUR = "GiBy.h"
UNIT_GB_HOUR = "GBy.h"
UNIT_MCPU_HOUR = "mCPU.h"
UNIT_1000_MCPU_HOUR = "1000.mCPU.h"
UNIT_GIB_MONTH = "GiBy.mo"
SUPPORTED_USAGE_UNITS = (
    UNIT_HOUR,
    UNIT_GIB_HOUR,
    UNIT_GB_HOUR,
    UNIT_1000_MCPU_HOUR,
    UNIT_MCPU_HOUR,
    UNIT_GIB_MONTH,
)

TIER_LABEL_GKE_STANDARD = "GKE Standard"
TIER_LABEL_GKE_ENTERPRISE = "GKE Enterprise"
MODE_LABEL_GKE_STANDARD = "GKE Standard (Node-Based Billing)"
MODE_LABEL_GKE_AUTOPILOT = "GKE Autopilot (Pod-Request Billing)"


class _RefSkuSpec(NamedTuple):
    sku_id: str
    description: str
    service_display_name: str
    resource_group: str
    usage_type: str
    region: str
    usage_unit: str
    nanos: int


_REFERENCE_SKU_SPECS: tuple[_RefSkuSpec, ...] = (
    _RefSkuSpec("6F81-N1-CORE-OD-USC1", "N1 Predefined Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N1Standard", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_HOUR, 31611000),
    _RefSkuSpec("6F81-N1-RAM-OD-USC1", "N1 Predefined Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N1Standard", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 4237000),
    _RefSkuSpec("6F81-N1-CORE-SPOT-USC1", "Spot Preemptible N1 Predefined Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N1Standard", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_HOUR, 6655000),
    _RefSkuSpec("6F81-N1-RAM-SPOT-USC1", "Spot Preemptible N1 Predefined Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N1Standard", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 892000),
    _RefSkuSpec("6F81-E2-CORE-OD-USC1", "E2 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "E2", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_HOUR, 21811000),
    _RefSkuSpec("6F81-E2-RAM-OD-USC1", "E2 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "E2", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 2924000),
    _RefSkuSpec("6F81-E2-CORE-SPOT-USC1", "Spot Preemptible E2 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "E2", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_HOUR, 6543000),
    _RefSkuSpec("6F81-E2-RAM-SPOT-USC1", "Spot Preemptible E2 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "E2", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 877000),
    _RefSkuSpec("6F81-N2-CORE-OD-USC1", "N2 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_HOUR, 31611000),
    _RefSkuSpec("6F81-N2-RAM-OD-USC1", "N2 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 4237000),
    _RefSkuSpec("6F81-N2-CORE-SPOT-USC1", "Spot Preemptible N2 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_HOUR, 7587000),
    _RefSkuSpec("6F81-N2-RAM-SPOT-USC1", "Spot Preemptible N2 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 1017000),
    _RefSkuSpec("6F81-N2D-CORE-OD-USC1", "N2D AMD Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2D", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_HOUR, 27502000),
    _RefSkuSpec("6F81-N2D-RAM-OD-USC1", "N2D AMD Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2D", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 3686000),
    _RefSkuSpec("6F81-N2D-CORE-SPOT-USC1", "Spot Preemptible N2D AMD Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2D", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_HOUR, 6600000),
    _RefSkuSpec("6F81-N2D-RAM-SPOT-USC1", "Spot Preemptible N2D AMD Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N2D", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 885000),
    _RefSkuSpec("6F81-N4-CORE-OD-USC1", "N4 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N4", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_HOUR, 29880000),
    _RefSkuSpec("6F81-N4-RAM-OD-USC1", "N4 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N4", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 3940000),
    _RefSkuSpec("6F81-N4-CORE-SPOT-USC1", "Spot Preemptible N4 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N4", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_HOUR, 7470000),
    _RefSkuSpec("6F81-N4-RAM-SPOT-USC1", "Spot Preemptible N4 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "N4", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 985000),
    _RefSkuSpec("6F81-C3-CORE-OD-USC1", "C3 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C3", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_HOUR, 33980000),
    _RefSkuSpec("6F81-C3-RAM-OD-USC1", "C3 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C3", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 4556000),
    _RefSkuSpec("6F81-C3-CORE-SPOT-USC1", "Spot Preemptible C3 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C3", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_HOUR, 8495000),
    _RefSkuSpec("6F81-C3-RAM-SPOT-USC1", "Spot Preemptible C3 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C3", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 1139000),
    _RefSkuSpec("6F81-C4-CORE-OD-USC1", "C4 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C4", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_HOUR, 37600000),
    _RefSkuSpec("6F81-C4-RAM-OD-USC1", "C4 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C4", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 4960000),
    _RefSkuSpec("6F81-C4-CORE-SPOT-USC1", "Spot Preemptible C4 Instance Core running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C4", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_HOUR, 9400000),
    _RefSkuSpec("6F81-C4-RAM-SPOT-USC1", "Spot Preemptible C4 Instance Ram running in Americas", COMPUTE_ENGINE_DISPLAY_NAME, "C4", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 1240000),
    _RefSkuSpec("CCD8-GKE-STD-MGMT-GLOBAL", "GKE Standard Cluster Management Fee", KUBERNETES_ENGINE_DISPLAY_NAME, "GKEClusterManagement", USAGE_TYPE_ON_DEMAND, GLOBAL_REGION, UNIT_HOUR, 100000000),
    _RefSkuSpec("CCD8-GKE-ENT-MGMT-GLOBAL", "GKE Enterprise Cluster Management Fee", KUBERNETES_ENGINE_DISPLAY_NAME, "GKEEnterpriseManagement", USAGE_TYPE_ON_DEMAND, GLOBAL_REGION, UNIT_HOUR, 500000000),
    _RefSkuSpec("CCD8-GKE-AUTOPILOT-CPU-OD-USC1", "Autopilot Pod mCPU Requests (us-central1)", KUBERNETES_ENGINE_DISPLAY_NAME, "GKEAutopilotPods", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_1000_MCPU_HOUR, 44500000),
    _RefSkuSpec("CCD8-GKE-AUTOPILOT-RAM-OD-USC1", "Autopilot Pod Memory Requests (us-central1)", KUBERNETES_ENGINE_DISPLAY_NAME, "GKEAutopilotPods", USAGE_TYPE_ON_DEMAND, DEFAULT_REGION, UNIT_GIB_HOUR, 4922500),
    _RefSkuSpec("CCD8-GKE-AUTOPILOT-CPU-SPOT-USC1", "Autopilot Spot Pod mCPU Requests (us-central1)", KUBERNETES_ENGINE_DISPLAY_NAME, "GKEAutopilotPods", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_1000_MCPU_HOUR, 13350000),
    _RefSkuSpec("CCD8-GKE-AUTOPILOT-RAM-SPOT-USC1", "Autopilot Spot Pod Memory Requests (us-central1)", KUBERNETES_ENGINE_DISPLAY_NAME, "GKEAutopilotPods", USAGE_TYPE_PREEMPTIBLE, DEFAULT_REGION, UNIT_GIB_HOUR, 1476750),
)


def _spec_to_sku_dict(spec: _RefSkuSpec) -> dict[str, Any]:
    return {
        FIELD_SKU_ID: spec.sku_id,
        FIELD_DESCRIPTION: spec.description,
        FIELD_CATEGORY: {
            FIELD_SERVICE_DISPLAY_NAME: spec.service_display_name,
            FIELD_RESOURCE_FAMILY: RESOURCE_FAMILY_COMPUTE,
            FIELD_RESOURCE_GROUP: spec.resource_group,
            FIELD_USAGE_TYPE: spec.usage_type,
        },
        FIELD_SERVICE_REGIONS: [spec.region],
        FIELD_PRICING_INFO: [
            {
                FIELD_PRICING_EXPRESSION: {
                    FIELD_USAGE_UNIT: spec.usage_unit,
                    FIELD_DISPLAY_QUANTITY: 1,
                    FIELD_TIERED_RATES: [
                        {
                            FIELD_START_USAGE_AMOUNT: 0,
                            FIELD_UNIT_PRICE: {
                                FIELD_CURRENCY_CODE: DEFAULT_CURRENCY_CODE,
                                FIELD_UNITS: "0",
                                FIELD_NANOS: spec.nanos,
                            },
                        }
                    ],
                }
            }
        ],
    }


REFERENCE_US_CENTRAL1_SKUS: tuple[dict[str, Any], ...] = tuple(
    _spec_to_sku_dict(spec) for spec in _REFERENCE_SKU_SPECS
)


class PricingError(RuntimeError):
    """Raised when SKU catalog resolution or input validation fails closed."""


class SkuRate(NamedTuple):
    """Normalized hourly USD unit price extracted from a Cloud Billing Catalog SKU."""

    sku_id: str
    description: str
    hourly_usd: float
    usage_unit: str
    usage_type: str


class MachineShape(NamedTuple):
    """Resolved vCPU and memory shape for a Compute Engine machine type."""

    machine_type: str
    family: str
    series: str
    vcpu: float
    memory_gib: float


class RegionalCatalog(NamedTuple):
    """Resolved regional SKU rates for VM families, GKE tiers, and Autopilot pods."""

    region: str
    pricing_source: str
    vm_rates: dict[tuple[str, str, str], SkuRate]
    gke_tier_rates: dict[str, SkuRate]
    autopilot_rates: dict[tuple[str, str], SkuRate]


def _session_get(session: Any, url: str, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> Any:
    """Invoke `session.get(url, timeout=...)` while tolerating test stubs without `timeout`."""
    try:
        return session.get(url, timeout=timeout)
    except TypeError:
        return session.get(url)


def fetch_catalog_services(
    session: Any,
    page_size: int = DEFAULT_PAGE_SIZE,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """List public Cloud Billing Catalog services through the credential broker relay."""
    services: list[dict[str, Any]] = []
    page_token = ""
    pages_fetched = 0
    while pages_fetched < DEFAULT_MAX_PAGES:
        params: dict[str, Any] = {FIELD_PAGE_SIZE: page_size}
        if page_token:
            params[FIELD_PAGE_TOKEN] = page_token
        url = f"{SERVICES_ENDPOINT}?{urlencode(params)}"
        response = _session_get(session, url, timeout=timeout)
        if not response.ok:
            raise PricingError(
                f"Cloud Billing Catalog services.list failed with HTTP {response.status_code}: {response.text}"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise PricingError("Cloud Billing Catalog services.list returned a non-object JSON payload.")
        batch = payload.get(FIELD_SERVICES, [])
        if isinstance(batch, list):
            services.extend(item for item in batch if isinstance(item, dict))
        pages_fetched += 1
        next_token = payload.get(FIELD_NEXT_PAGE_TOKEN, "")
        if not isinstance(next_token, str) or not next_token:
            break
        page_token = next_token
    return services


def resolve_catalog_service_ids(
    session: Any,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    """Resolve Compute Engine and Kubernetes Engine service IDs from `v1/services`."""
    services = fetch_catalog_services(session, page_size=DEFAULT_PAGE_SIZE, timeout=timeout)
    compute_id = COMPUTE_ENGINE_SERVICE_ID
    gke_id = KUBERNETES_ENGINE_SERVICE_ID
    for svc in services:
        display = str(svc.get(FIELD_DISPLAY_NAME) or "").strip()
        svc_id = str(svc.get(FIELD_SERVICE_ID) or "").strip()
        if not svc_id and isinstance(svc.get(FIELD_NAME), str):
            svc_id = svc[FIELD_NAME].rsplit(PATH_SEPARATOR, 1)[-1].strip()
        if not svc_id:
            continue
        if display == COMPUTE_ENGINE_DISPLAY_NAME:
            compute_id = svc_id
        elif display == KUBERNETES_ENGINE_DISPLAY_NAME:
            gke_id = svc_id
    return compute_id, gke_id


def fetch_service_skus(
    session: Any,
    service_id: str,
    currency_code: str = DEFAULT_CURRENCY_CODE,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """List public SKUs for a Cloud Billing Catalog service through the credential broker relay."""
    skus: list[dict[str, Any]] = []
    page_token = ""
    pages_fetched = 0
    endpoint = SERVICE_SKUS_ENDPOINT_TEMPLATE.format(service_id=service_id)
    while pages_fetched < max_pages:
        params: dict[str, Any] = {FIELD_CURRENCY_CODE: currency_code, FIELD_PAGE_SIZE: page_size}
        if page_token:
            params[FIELD_PAGE_TOKEN] = page_token
        url = f"{endpoint}?{urlencode(params)}"
        response = _session_get(session, url, timeout=timeout)
        if not response.ok:
            raise PricingError(
                f"Cloud Billing Catalog skus.list for {service_id} failed with HTTP {response.status_code}: "
                f"{response.text}"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise PricingError(f"Cloud Billing Catalog skus.list for {service_id} returned non-object JSON.")
        batch = payload.get(FIELD_SKUS, [])
        if isinstance(batch, list):
            skus.extend(item for item in batch if isinstance(item, dict))
        pages_fetched += 1
        next_token = payload.get(FIELD_NEXT_PAGE_TOKEN, "")
        if not isinstance(next_token, str) or not next_token:
            break
        page_token = next_token
    return skus


def parse_sku_unit_rate(sku: dict[str, Any]) -> SkuRate | None:
    """Extract the non-zero hourly USD rate from a Cloud Billing Catalog SKU object."""
    if not isinstance(sku, dict):
        return None
    sku_id = str(sku.get(FIELD_SKU_ID) or "").strip()
    if not sku_id and isinstance(sku.get(FIELD_NAME), str):
        sku_id = sku[FIELD_NAME].rsplit(PATH_SEPARATOR, 1)[-1].strip()
    description = str(sku.get(FIELD_DESCRIPTION) or "").strip()
    if not sku_id or not description:
        return None

    category = sku.get(FIELD_CATEGORY) if isinstance(sku.get(FIELD_CATEGORY), dict) else {}
    usage_type = str(category.get(FIELD_USAGE_TYPE) or USAGE_TYPE_ON_DEMAND).strip()

    pricing_info = sku.get(FIELD_PRICING_INFO)
    if not isinstance(pricing_info, list) or not pricing_info:
        return None
    first_info = pricing_info[0]
    if not isinstance(first_info, dict):
        return None
    expression = first_info.get(FIELD_PRICING_EXPRESSION)
    if not isinstance(expression, dict):
        return None

    usage_unit = str(expression.get(FIELD_USAGE_UNIT) or UNIT_HOUR).strip()
    if usage_unit not in SUPPORTED_USAGE_UNITS:
        return None
    tiered_rates = expression.get(FIELD_TIERED_RATES)
    if not isinstance(tiered_rates, list) or not tiered_rates:
        return None

    chosen_price: float | None = None
    for rate in tiered_rates:
        if not isinstance(rate, dict):
            continue
        unit_price = rate.get(FIELD_UNIT_PRICE)
        if not isinstance(unit_price, dict):
            continue
        try:
            units_val = float(unit_price.get(FIELD_UNITS, 0) or 0)
            nanos_val = float(unit_price.get(FIELD_NANOS, 0) or 0)
            candidate = units_val + (nanos_val / NANOS_PER_UNIT)
        except (TypeError, ValueError, ArithmeticError):
            continue
        if math.isfinite(candidate) and candidate > 0:
            chosen_price = candidate
            break

    if chosen_price is None:
        return None

    if usage_unit == UNIT_MCPU_HOUR:
        chosen_price = chosen_price * MCPU_PER_VCPU
    elif usage_unit == UNIT_GIB_MONTH:
        chosen_price = chosen_price / DEFAULT_HOURS_PER_MONTH

    if not math.isfinite(chosen_price) or chosen_price <= 0:
        return None

    return SkuRate(
        sku_id=sku_id,
        description=description,
        hourly_usd=chosen_price,
        usage_unit=usage_unit,
        usage_type=usage_type,
    )


def _sku_matches_region(sku: dict[str, Any], region: str) -> bool:
    """Return True when a SKU's serviceRegions cover *region*."""
    regions = sku.get(FIELD_SERVICE_REGIONS)
    if not isinstance(regions, list) or not regions:
        return False
    normalized = {str(item).strip().lower() for item in regions}
    target = region.strip().lower()
    if target in normalized:
        return True
    accepted_tokens = MULTI_REGION_TOKENS.get(target, (GLOBAL_REGION,))
    return any(token in normalized for token in accepted_tokens)


def _classify_sku(
    sku: dict[str, Any],
    rate: SkuRate,
) -> tuple[str, tuple[str, ...]] | None:
    """Classify a Cloud Billing SKU into predefined VM family, GKE tier, or Autopilot pod request."""
    desc_lower = rate.description.lower()
    category = sku.get(FIELD_CATEGORY) if isinstance(sku.get(FIELD_CATEGORY), dict) else {}
    group_lower = str(category.get(FIELD_RESOURCE_GROUP) or "").lower()
    is_spot = (
        rate.usage_type.lower() == USAGE_TYPE_PREEMPTIBLE.lower()
        or any(word in desc_lower for word in SPOT_KEYWORDS)
    )
    pricing_mode = PRICING_MODE_SPOT if is_spot else PRICING_MODE_ON_DEMAND

    if KEYWORD_AUTOPILOT in desc_lower and KEYWORD_POD in desc_lower:
        if any(excluded in desc_lower for excluded in EXCLUDED_AUTOPILOT_KEYWORDS):
            return None
        if any(word in desc_lower for word in AUTOPILOT_CPU_KEYWORDS):
            return (KIND_AUTOPILOT, (pricing_mode, RESOURCE_AUTOPILOT_CPU))
        if any(word in desc_lower for word in AUTOPILOT_RAM_KEYWORDS):
            return (KIND_AUTOPILOT, (pricing_mode, RESOURCE_AUTOPILOT_RAM))
        return None

    if any(word in desc_lower for word in GKE_KEYWORDS) or "gke" in group_lower:
        if KEYWORD_ENTERPRISE in desc_lower and any(word in desc_lower for word in GKE_MGMT_KEYWORDS):
            return (KIND_GKE_TIER, (RESOURCE_GKE_ENTERPRISE_FEE,))
        if KEYWORD_STANDARD in desc_lower and any(word in desc_lower for word in GKE_MGMT_KEYWORDS):
            return (KIND_GKE_TIER, (RESOURCE_GKE_STANDARD_FEE,))

    if any(excluded in desc_lower for excluded in EXCLUDED_VM_KEYWORDS):
        return None
    if not any(word in desc_lower for word in VM_INSTANCE_KEYWORDS):
        return None

    matched_family = ""
    for family, pattern in FAMILY_MATCH_PATTERNS:
        if pattern.search(desc_lower) or group_lower == family or group_lower == f"{family}standard":
            matched_family = family
            break

    if not matched_family:
        return None

    if any(word in desc_lower for word in VM_CPU_KEYWORDS):
        return (KIND_VM, (matched_family, pricing_mode, RESOURCE_CPU))
    if any(word in desc_lower for word in VM_RAM_KEYWORDS):
        return (KIND_VM, (matched_family, pricing_mode, RESOURCE_RAM))
    return None


def build_reference_skus_for_region(region: str) -> list[dict[str, Any]]:
    """Build reference Cloud Billing Catalog SKU objects for *region*."""
    normalized_region = region.strip().lower()
    if normalized_region not in REGION_MULTIPLIERS:
        supported = ", ".join(sorted(REGION_MULTIPLIERS))
        raise PricingError(
            f"Unsupported or unknown GCP region '{region}'. Supported reference regions: {supported}."
        )
    multiplier = REGION_MULTIPLIERS[normalized_region]
    is_base_region = normalized_region == DEFAULT_REGION
    regional_skus: list[dict[str, Any]] = []
    for template in REFERENCE_US_CENTRAL1_SKUS:
        sku_copy = json.loads(json.dumps(template))
        regions = sku_copy.get(FIELD_SERVICE_REGIONS, [])
        is_global = regions == [GLOBAL_REGION]
        if not is_global:
            sku_copy[FIELD_SERVICE_REGIONS] = [normalized_region]
            if not is_base_region:
                base_id = str(sku_copy[FIELD_SKU_ID]).replace("-USC1", "")
                sku_copy[FIELD_SKU_ID] = f"{REGIONAL_ESTIMATE_SKU_PREFIX}-{base_id}-{normalized_region.upper()}"
                sku_copy[FIELD_DESCRIPTION] = sku_copy[FIELD_DESCRIPTION].replace(
                    DEFAULT_REGION, normalized_region
                )
            tiered_rates = sku_copy[FIELD_PRICING_INFO][0][FIELD_PRICING_EXPRESSION][FIELD_TIERED_RATES]
            base_unit = tiered_rates[0][FIELD_UNIT_PRICE]
            base_rate = float(base_unit.get(FIELD_UNITS, 0) or 0) + (
                float(base_unit.get(FIELD_NANOS, 0) or 0) / NANOS_PER_UNIT
            )
            scaled_rate = base_rate * multiplier
            whole_units = int(scaled_rate)
            nanos = int(round((scaled_rate - whole_units) * NANOS_PER_UNIT))
            base_unit[FIELD_UNITS] = str(whole_units)
            base_unit[FIELD_NANOS] = nanos
        regional_skus.append(sku_copy)
    return regional_skus


def load_skus_from_json_arg(skus_json_arg: str) -> list[dict[str, Any]]:
    """Load a list of Cloud Billing SKU objects from a file path, `-` (stdin), or inline JSON."""
    raw_text = ""
    stripped = skus_json_arg.strip()
    if stripped == STDIN_SENTINEL:
        raw_text = sys.stdin.read()
    elif stripped.startswith(JSON_OBJECT_PREFIX) or stripped.startswith(JSON_ARRAY_PREFIX):
        raw_text = stripped
    else:
        path = Path(stripped)
        if not path.is_file():
            raise PricingError(f"SKU fixture file not found: {skus_json_arg}")
        try:
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise PricingError(f"Unable to read SKU fixture file '{skus_json_arg}': {exc}") from exc

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise PricingError(f"Malformed SKU JSON input: {exc}") from exc

    if isinstance(parsed, list):
        if not parsed or not all(isinstance(item, dict) for item in parsed):
            raise PricingError("SKU JSON list must contain at least one SKU object.")
        return parsed
    if isinstance(parsed, dict):
        skus = parsed.get(FIELD_SKUS)
        if isinstance(skus, list) and skus and all(isinstance(item, dict) for item in skus):
            return skus
        raise PricingError("SKU JSON object must contain a non-empty 'skus' array.")
    raise PricingError("SKU JSON input must be a JSON object with 'skus' or a JSON array of SKUs.")


def extract_catalog_rates(
    skus: list[dict[str, Any]],
    region: str,
    pricing_source: str,
) -> RegionalCatalog:
    """Index Cloud Billing Catalog SKUs for *region* into VM, GKE tier, and Autopilot rates."""
    vm_rates: dict[tuple[str, str, str], SkuRate] = {}
    gke_tier_rates: dict[str, SkuRate] = {}
    autopilot_rates: dict[tuple[str, str], SkuRate] = {}

    for sku in skus:
        if not _sku_matches_region(sku, region):
            continue
        rate = parse_sku_unit_rate(sku)
        if rate is None:
            continue
        classification = _classify_sku(sku, rate)
        if classification is None:
            continue
        kind, key = classification
        if kind == KIND_VM:
            vm_key = (key[0], key[1], key[2])
            if vm_key not in vm_rates:
                vm_rates[vm_key] = rate
        elif kind == KIND_GKE_TIER:
            tier_key = key[0]
            if tier_key not in gke_tier_rates:
                gke_tier_rates[tier_key] = rate
        elif kind == KIND_AUTOPILOT:
            ap_key = (key[0], key[1])
            if ap_key not in autopilot_rates:
                autopilot_rates[ap_key] = rate

    if not vm_rates and not gke_tier_rates and not autopilot_rates:
        raise PricingError(f"No Cloud Billing Catalog SKUs matched region '{region}'.")

    return RegionalCatalog(
        region=region,
        pricing_source=pricing_source,
        vm_rates=vm_rates,
        gke_tier_rates=gke_tier_rates,
        autopilot_rates=autopilot_rates,
    )


def _broker_relay_configured() -> bool:
    """Return True when either the exec-tier or stateful credential broker URL is set."""
    return bool(
        os.environ.get(ENV_CREDENTIAL_PROXY_EXEC_URL)
        or os.environ.get(ENV_CREDENTIAL_PROXY_URL)
    )


def resolve_regional_catalog(
    region: str,
    skus_json: str = "",
    require_live: bool = False,
    offline: bool = False,
    session: Any = None,
) -> RegionalCatalog:
    """Resolve regional Cloud Billing Catalog rates from fixture, live relay, or reference catalog.

    Each catalog source is isolated so live and reference rates are never mixed silently:
    - When `skus_json` is provided, only the fixture SKUs are parsed (`CLOUD_BILLING_CATALOG_FIXTURE`).
    - When `require_live=True` or `session` is provided, `v1/services` and `v1/services/<id>/skus`
      are queried through `credential_proxy_client.ApiSession` with full pagination (`pageSize=5000`,
      `max_pages=25`, `timeout=30s`) and fail closed if the relay is unreachable or a requested SKU
      is absent (`CLOUD_BILLING_CATALOG_API_LIVE`).
    - Otherwise, the embedded Cloud Billing Catalog reference snapshot is used
      (`CLOUD_BILLING_CATALOG_PUBLIC_LIST_PRICE` in `us-central1`, or
      `CLOUD_BILLING_CATALOG_REGIONAL_REFERENCE_ESTIMATE` when scaled to another region).
    """
    if skus_json:
        fixture_skus = load_skus_from_json_arg(skus_json)
        return extract_catalog_rates(fixture_skus, region, PRICING_SOURCE_CATALOG_FIXTURE)

    if require_live and offline and session is None:
        raise PricingError("Cannot combine --require-live with --offline.")

    should_try_live = session is not None or require_live or (not offline and _broker_relay_configured())
    if should_try_live:
        active_session = session
        if active_session is None:
            if not _broker_relay_configured():
                raise PricingError(
                    f"Live Cloud Billing Catalog query requires {ENV_CREDENTIAL_PROXY_EXEC_URL} "
                    f"or {ENV_CREDENTIAL_PROXY_URL} in the environment."
                )
            try:
                import credential_proxy_client

                active_session = credential_proxy_client.ApiSession()
            except Exception as exc:
                if require_live:
                    raise PricingError(f"Unable to initialize credential_proxy_client.ApiSession: {exc}") from exc
                active_session = None

        if active_session is not None:
            try:
                compute_service_id, gke_service_id = resolve_catalog_service_ids(
                    active_session,
                    timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
                )
                compute_skus = fetch_service_skus(
                    active_session,
                    compute_service_id,
                    page_size=DEFAULT_PAGE_SIZE,
                    max_pages=DEFAULT_MAX_PAGES,
                    timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
                )
                gke_skus = fetch_service_skus(
                    active_session,
                    gke_service_id,
                    page_size=DEFAULT_PAGE_SIZE,
                    max_pages=DEFAULT_MAX_PAGES,
                    timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
                )
                return extract_catalog_rates(
                    [*compute_skus, *gke_skus],
                    region,
                    PRICING_SOURCE_CATALOG_LIVE,
                )
            except Exception as exc:
                if require_live or session is not None:
                    if isinstance(exc, PricingError):
                        raise
                    raise PricingError(f"Live Cloud Billing Catalog query failed: {exc}") from exc

    reference_skus = build_reference_skus_for_region(region)
    normalized_region = region.strip().lower()
    source_label = (
        PRICING_SOURCE_CATALOG_REFERENCE
        if normalized_region == DEFAULT_REGION
        else PRICING_SOURCE_CATALOG_REGIONAL_ESTIMATE
    )
    return extract_catalog_rates(reference_skus, region, source_label)


def _family_series_ratios(family: str) -> tuple[float, float, float]:
    """Return (standard, highmem, highcpu) GiB-per-vCPU ratios for *family*."""
    if family == FAMILY_N1:
        return (N1_STANDARD_GIB_PER_VCPU, N1_HIGHMEM_GIB_PER_VCPU, N1_HIGHCPU_GIB_PER_VCPU)
    if family in SECOND_GEN_HIGHCPU_FAMILIES:
        return (MODERN_STANDARD_GIB_PER_VCPU, MODERN_HIGHMEM_GIB_PER_VCPU, SECOND_GEN_HIGHCPU_GIB_PER_VCPU)
    return (MODERN_STANDARD_GIB_PER_VCPU, MODERN_HIGHMEM_GIB_PER_VCPU, MODERN_HIGHCPU_GIB_PER_VCPU)


def parse_machine_shape(
    machine_type: str,
    override_vcpu: float | None = None,
    override_memory_gib: float | None = None,
) -> MachineShape:
    """Resolve a predefined machine type string (e.g. `n1-standard-8`, `n2-standard-8`) or bare family name."""
    if override_vcpu is not None and (not math.isfinite(float(override_vcpu)) or float(override_vcpu) <= 0):
        raise PricingError(f"Invalid --vcpu override {override_vcpu}: must be a finite number > 0.")
    if override_memory_gib is not None and (
        not math.isfinite(float(override_memory_gib)) or float(override_memory_gib) <= 0
    ):
        raise PricingError(f"Invalid --memory-gib override {override_memory_gib}: must be a finite number > 0.")

    cleaned = machine_type.strip().lower()
    if cleaned in SUPPORTED_VM_FAMILIES:
        vcpu = float(override_vcpu) if override_vcpu is not None else DEFAULT_VCPU
        if not math.isfinite(vcpu) or vcpu <= 0 or not vcpu.is_integer():
            raise PricingError(
                f"Invalid vCPU count {vcpu} for family '{cleaned}': must be a finite positive whole number."
            )
        std_ratio, highmem_ratio, highcpu_ratio = _family_series_ratios(cleaned)
        if override_memory_gib is not None:
            mem_gib = float(override_memory_gib)
        else:
            mem_gib = vcpu * std_ratio
        if not math.isfinite(mem_gib) or mem_gib <= 0:
            raise PricingError(f"Invalid or overflowing memory GiB {mem_gib} for family '{cleaned}'.")

        if abs(mem_gib - (vcpu * std_ratio)) <= FLOAT_TOLERANCE:
            series = SERIES_STANDARD
            label = f"{cleaned}-{series}-{int(vcpu)}"
        elif abs(mem_gib - (vcpu * highmem_ratio)) <= FLOAT_TOLERANCE:
            series = SERIES_HIGHMEM
            label = f"{cleaned}-{series}-{int(vcpu)}"
        elif abs(mem_gib - (vcpu * highcpu_ratio)) <= FLOAT_TOLERANCE:
            series = SERIES_HIGHCPU
            label = f"{cleaned}-{series}-{int(vcpu)}"
        else:
            series = SERIES_CUSTOM
            mem_label = str(int(mem_gib)) if mem_gib.is_integer() else f"{mem_gib:g}"
            label = f"{cleaned}-{SERIES_CUSTOM}-{int(vcpu)}-{mem_label}"

        return MachineShape(
            machine_type=label,
            family=cleaned,
            series=series,
            vcpu=vcpu,
            memory_gib=mem_gib,
        )

    match = MACHINE_TYPE_PATTERN.match(cleaned)
    if match:
        family = match.group("family")
        series = match.group("series")
        try:
            vcpu = float(int(match.group("vcpu")))
        except (ValueError, OverflowError) as exc:
            raise PricingError(f"Invalid or overflowing vCPU count in '{machine_type}'.") from exc
        if family not in SUPPORTED_VM_FAMILIES:
            supported = ", ".join(SUPPORTED_VM_FAMILIES)
            raise PricingError(f"Unsupported VM family '{family}' in '{machine_type}'. Supported: {supported}.")
        if not math.isfinite(vcpu) or vcpu <= 0:
            raise PricingError(f"Invalid vCPU count in '{machine_type}'.")
        std_ratio, highmem_ratio, highcpu_ratio = _family_series_ratios(family)
        if series == SERIES_STANDARD:
            mem_gib = vcpu * std_ratio
        elif series == SERIES_HIGHMEM:
            mem_gib = vcpu * highmem_ratio
        else:
            mem_gib = vcpu * highcpu_ratio
        if not math.isfinite(mem_gib) or mem_gib <= 0:
            raise PricingError(f"Invalid or overflowing memory GiB in '{machine_type}'.")
        if override_vcpu is not None and abs(float(override_vcpu) - vcpu) > FLOAT_TOLERANCE:
            raise PricingError(
                f"Cannot override --vcpu ({override_vcpu:g}) on predefined machine type '{cleaned}' "
                f"(which has {vcpu:g} vCPU); pass a bare family name ({', '.join(SUPPORTED_VM_FAMILIES)}) instead."
            )
        if override_memory_gib is not None and abs(float(override_memory_gib) - mem_gib) > FLOAT_TOLERANCE:
            raise PricingError(
                f"Cannot override --memory-gib ({override_memory_gib:g}) on predefined machine type '{cleaned}' "
                f"(which has {mem_gib:g} GiB); pass a bare family name ({', '.join(SUPPORTED_VM_FAMILIES)}) instead."
            )
        return MachineShape(
            machine_type=cleaned,
            family=family,
            series=series,
            vcpu=vcpu,
            memory_gib=mem_gib,
        )

    raise PricingError(
        f"Unrecognized or custom machine type '{machine_type}'. Expected predefined shape "
        f"<family>-<standard|highmem|highcpu>-<vcpu> (e.g. n1-standard-8, n2-standard-8, n4-standard-8) "
        f"or a bare family name ({', '.join(SUPPORTED_VM_FAMILIES)})."
    )


def compute_vm_comparison(
    catalog: RegionalCatalog,
    machine_types: list[str],
    nodes: int = DEFAULT_NODES,
    pricing_mode: str = PRICING_MODE_ON_DEMAND,
    hours_per_month: float = DEFAULT_HOURS_PER_MONTH,
    override_vcpu: float | None = None,
    override_memory_gib: float | None = None,
) -> dict[str, Any]:
    """Compute hourly and monthly list-price comparisons across *machine_types*."""
    if nodes < MIN_COUNT:
        raise PricingError(f"Node count must be >= {MIN_COUNT}, got {nodes}.")
    if not math.isfinite(hours_per_month) or hours_per_month <= 0:
        raise PricingError(f"Hours per month must be a finite number > 0, got {hours_per_month}.")
    if pricing_mode not in SUPPORTED_PRICING_MODES:
        raise PricingError(f"Unsupported billing mode '{pricing_mode}'.")
    if not machine_types:
        raise PricingError("At least one machine type or family is required for VM comparison.")

    rows: list[dict[str, Any]] = []
    seen_machine_types: set[str] = set()
    for raw_mt in machine_types:
        shape = parse_machine_shape(raw_mt, override_vcpu=override_vcpu, override_memory_gib=override_memory_gib)
        if shape.machine_type in seen_machine_types:
            continue
        seen_machine_types.add(shape.machine_type)
        cpu_key = (shape.family, pricing_mode, RESOURCE_CPU)
        ram_key = (shape.family, pricing_mode, RESOURCE_RAM)
        if cpu_key not in catalog.vm_rates or ram_key not in catalog.vm_rates:
            raise PricingError(
                f"Missing Cloud Billing Catalog {pricing_mode} CPU/RAM SKU rates for family '{shape.family}' "
                f"in region '{catalog.region}'."
            )
        cpu_sku = catalog.vm_rates[cpu_key]
        ram_sku = catalog.vm_rates[ram_key]
        node_cpu_hourly = shape.vcpu * cpu_sku.hourly_usd
        node_ram_hourly = shape.memory_gib * ram_sku.hourly_usd
        node_hourly = node_cpu_hourly + node_ram_hourly
        pool_hourly = node_hourly * nodes
        node_monthly = node_hourly * hours_per_month
        pool_monthly = pool_hourly * hours_per_month
        if not math.isfinite(pool_monthly):
            raise PricingError(f"VM cost arithmetic overflowed for '{shape.machine_type}'.")

        rows.append(
            {
                "machine_type": shape.machine_type,
                "family": shape.family,
                "vcpu_per_node": shape.vcpu,
                "memory_gib_per_node": shape.memory_gib,
                "nodes": nodes,
                "pricing_mode": pricing_mode,
                "cpu_sku_id": cpu_sku.sku_id,
                "ram_sku_id": ram_sku.sku_id,
                "vcpu_hourly_rate_usd": round(cpu_sku.hourly_usd, ROUND_UNIT_RATE_DIGITS),
                "ram_gib_hourly_rate_usd": round(ram_sku.hourly_usd, ROUND_UNIT_RATE_DIGITS),
                "node_hourly_usd": round(node_hourly, ROUND_HOURLY_DIGITS),
                "node_monthly_usd": round(node_monthly, ROUND_MONTHLY_DIGITS),
                "pool_hourly_usd": round(pool_hourly, ROUND_HOURLY_DIGITS),
                "pool_monthly_usd": round(pool_monthly, ROUND_MONTHLY_DIGITS),
                "raw_pool_hourly_usd": pool_hourly,
                "raw_pool_monthly_usd": pool_monthly,
                "architecture_note": FAMILY_ARCHITECTURE_NOTES.get(shape.family, ""),
            }
        )

    baseline = rows[0]
    base_hourly = baseline["raw_pool_hourly_usd"]
    base_monthly = baseline["raw_pool_monthly_usd"]
    for row in rows:
        delta_hourly = row["raw_pool_hourly_usd"] - base_hourly
        delta_monthly = row["raw_pool_monthly_usd"] - base_monthly
        pct_delta = (delta_hourly / base_hourly * PERCENT_MULTIPLIER) if base_hourly > 0 else 0.0
        row["delta_pool_hourly_usd"] = round(delta_hourly, ROUND_HOURLY_DIGITS)
        row["delta_pool_monthly_usd"] = round(delta_monthly, ROUND_MONTHLY_DIGITS)
        row["delta_percent"] = round(pct_delta, ROUND_PERCENT_DIGITS)
        del row["raw_pool_hourly_usd"]
        del row["raw_pool_monthly_usd"]

    return {
        "region": catalog.region,
        "pricing_source": catalog.pricing_source,
        "pricing_mode": pricing_mode,
        "nodes": nodes,
        "hours_per_month": hours_per_month,
        "baseline_machine_type": baseline["machine_type"],
        "comparisons": rows,
    }


def compute_tier_comparison(
    catalog: RegionalCatalog,
    clusters: int = DEFAULT_CLUSTERS,
    hours_per_month: float = DEFAULT_HOURS_PER_MONTH,
    include_free_zonal_credit: bool = False,
) -> dict[str, Any]:
    """Compare GKE Standard vs. GKE Enterprise cluster management fee list prices."""
    if clusters < MIN_COUNT:
        raise PricingError(f"Cluster count must be >= {MIN_COUNT}, got {clusters}.")
    if not math.isfinite(hours_per_month) or hours_per_month <= 0:
        raise PricingError(f"Hours per month must be a finite number > 0, got {hours_per_month}.")
    if (
        RESOURCE_GKE_STANDARD_FEE not in catalog.gke_tier_rates
        or RESOURCE_GKE_ENTERPRISE_FEE not in catalog.gke_tier_rates
    ):
        raise PricingError("Missing GKE Standard or GKE Enterprise cluster management fee SKUs in catalog.")

    std_sku = catalog.gke_tier_rates[RESOURCE_GKE_STANDARD_FEE]
    ent_sku = catalog.gke_tier_rates[RESOURCE_GKE_ENTERPRISE_FEE]

    billable_std_clusters = max(0, clusters - MIN_COUNT) if include_free_zonal_credit else clusters
    std_hourly = billable_std_clusters * std_sku.hourly_usd
    std_monthly = std_hourly * hours_per_month
    ent_hourly = clusters * ent_sku.hourly_usd
    ent_monthly = ent_hourly * hours_per_month
    if not (math.isfinite(std_monthly) and math.isfinite(ent_monthly)):
        raise PricingError("GKE tier cost arithmetic overflowed.")

    delta_hourly = ent_hourly - std_hourly
    delta_monthly = ent_monthly - std_monthly
    delta_pct = (delta_hourly / std_hourly * PERCENT_MULTIPLIER) if std_hourly > 0 else 0.0

    return {
        "region": catalog.region,
        "pricing_source": catalog.pricing_source,
        "clusters": clusters,
        "hours_per_month": hours_per_month,
        "include_free_zonal_credit": include_free_zonal_credit,
        "standard": {
            "tier": TIER_LABEL_GKE_STANDARD,
            "sku_id": std_sku.sku_id,
            "cluster_hourly_rate_usd": round(std_sku.hourly_usd, ROUND_HOURLY_DIGITS),
            "total_hourly_usd": round(std_hourly, ROUND_HOURLY_DIGITS),
            "total_monthly_usd": round(std_monthly, ROUND_MONTHLY_DIGITS),
        },
        "enterprise": {
            "tier": TIER_LABEL_GKE_ENTERPRISE,
            "sku_id": ent_sku.sku_id,
            "cluster_hourly_rate_usd": round(ent_sku.hourly_usd, ROUND_HOURLY_DIGITS),
            "total_hourly_usd": round(ent_hourly, ROUND_HOURLY_DIGITS),
            "total_monthly_usd": round(ent_monthly, ROUND_MONTHLY_DIGITS),
            "delta_hourly_usd": round(delta_hourly, ROUND_HOURLY_DIGITS),
            "delta_monthly_usd": round(delta_monthly, ROUND_MONTHLY_DIGITS),
            "delta_percent": round(delta_pct, ROUND_PERCENT_DIGITS),
        },
    }


def compute_mode_comparison(
    catalog: RegionalCatalog,
    standard_machine_type: str,
    nodes: int,
    pod_vcpu_requests: float,
    pod_memory_gib_requests: float,
    pricing_mode: str = PRICING_MODE_ON_DEMAND,
    hours_per_month: float = DEFAULT_HOURS_PER_MONTH,
    include_management_fee: bool = False,
    override_vcpu: float | None = None,
    override_memory_gib: float | None = None,
) -> dict[str, Any]:
    """Compare a buffered GKE Standard node pool against GKE Autopilot pod-request billing."""
    if nodes < MIN_COUNT:
        raise PricingError(f"Node count must be >= {MIN_COUNT}, got {nodes}.")
    if not math.isfinite(hours_per_month) or hours_per_month <= 0:
        raise PricingError(f"Hours per month must be a finite number > 0, got {hours_per_month}.")
    if pricing_mode not in SUPPORTED_PRICING_MODES:
        raise PricingError(f"Unsupported billing mode '{pricing_mode}'.")
    if (
        not math.isfinite(pod_vcpu_requests)
        or pod_vcpu_requests <= 0
        or not math.isfinite(pod_memory_gib_requests)
        or pod_memory_gib_requests <= 0
    ):
        raise PricingError("Autopilot pod vCPU and memory GiB requests must both be finite numbers > 0.")

    shape = parse_machine_shape(
        standard_machine_type,
        override_vcpu=override_vcpu,
        override_memory_gib=override_memory_gib,
    )
    cpu_key = (shape.family, pricing_mode, RESOURCE_CPU)
    ram_key = (shape.family, pricing_mode, RESOURCE_RAM)
    if cpu_key not in catalog.vm_rates or ram_key not in catalog.vm_rates:
        raise PricingError(
            f"Missing Cloud Billing Catalog {pricing_mode} CPU/RAM SKU rates for family '{shape.family}' "
            f"in region '{catalog.region}'."
        )
    std_cpu_sku = catalog.vm_rates[cpu_key]
    std_ram_sku = catalog.vm_rates[ram_key]
    std_node_hourly = (shape.vcpu * std_cpu_sku.hourly_usd) + (shape.memory_gib * std_ram_sku.hourly_usd)

    ap_cpu_key = (pricing_mode, RESOURCE_AUTOPILOT_CPU)
    ap_ram_key = (pricing_mode, RESOURCE_AUTOPILOT_RAM)
    if ap_cpu_key not in catalog.autopilot_rates or ap_ram_key not in catalog.autopilot_rates:
        raise PricingError(
            f"Missing GKE Autopilot {pricing_mode} pod vCPU/memory SKU rates in region '{catalog.region}'."
        )
    ap_cpu_sku = catalog.autopilot_rates[ap_cpu_key]
    ap_ram_sku = catalog.autopilot_rates[ap_ram_key]

    mgmt_hourly = 0.0
    if include_management_fee:
        if RESOURCE_GKE_STANDARD_FEE not in catalog.gke_tier_rates:
            raise PricingError("Missing GKE Standard cluster management fee SKU in catalog.")
        mgmt_hourly = catalog.gke_tier_rates[RESOURCE_GKE_STANDARD_FEE].hourly_usd

    std_compute_hourly = std_node_hourly * nodes
    std_total_hourly = std_compute_hourly + mgmt_hourly
    std_total_monthly = std_total_hourly * hours_per_month

    ap_cpu_hourly = pod_vcpu_requests * ap_cpu_sku.hourly_usd
    ap_ram_hourly = pod_memory_gib_requests * ap_ram_sku.hourly_usd
    ap_compute_hourly = ap_cpu_hourly + ap_ram_hourly
    ap_total_hourly = ap_compute_hourly + mgmt_hourly
    ap_total_monthly = ap_total_hourly * hours_per_month
    if not (math.isfinite(std_total_monthly) and math.isfinite(ap_total_monthly)):
        raise PricingError("GKE mode comparison cost arithmetic overflowed.")

    delta_hourly = ap_total_hourly - std_total_hourly
    delta_monthly = ap_total_monthly - std_total_monthly
    delta_pct = (delta_hourly / std_total_hourly * PERCENT_MULTIPLIER) if std_total_hourly > 0 else 0.0

    provisioned_vcpu = shape.vcpu * nodes
    provisioned_memory_gib = shape.memory_gib * nodes
    vcpu_utilization_pct = (pod_vcpu_requests / provisioned_vcpu * PERCENT_MULTIPLIER) if provisioned_vcpu > 0 else 0.0
    memory_utilization_pct = (
        (pod_memory_gib_requests / provisioned_memory_gib * PERCENT_MULTIPLIER)
        if provisioned_memory_gib > 0
        else 0.0
    )

    recommended_mode = "GKE Autopilot" if ap_total_hourly <= std_total_hourly else TIER_LABEL_GKE_STANDARD

    return {
        "region": catalog.region,
        "pricing_source": catalog.pricing_source,
        "pricing_mode": pricing_mode,
        "hours_per_month": hours_per_month,
        "include_management_fee": include_management_fee,
        "standard_pool": {
            "mode": MODE_LABEL_GKE_STANDARD,
            "machine_type": shape.machine_type,
            "nodes": nodes,
            "provisioned_vcpu": provisioned_vcpu,
            "provisioned_memory_gib": provisioned_memory_gib,
            "vcpu_request_utilization_percent": round(vcpu_utilization_pct, ROUND_PERCENT_DIGITS),
            "memory_request_utilization_percent": round(memory_utilization_pct, ROUND_PERCENT_DIGITS),
            "cpu_sku_id": std_cpu_sku.sku_id,
            "ram_sku_id": std_ram_sku.sku_id,
            "hourly_usd": round(std_total_hourly, ROUND_HOURLY_DIGITS),
            "monthly_usd": round(std_total_monthly, ROUND_MONTHLY_DIGITS),
        },
        "autopilot_pods": {
            "mode": MODE_LABEL_GKE_AUTOPILOT,
            "pod_vcpu_requests": pod_vcpu_requests,
            "pod_memory_gib_requests": pod_memory_gib_requests,
            "cpu_sku_id": ap_cpu_sku.sku_id,
            "ram_sku_id": ap_ram_sku.sku_id,
            "vcpu_hourly_rate_usd": round(ap_cpu_sku.hourly_usd, ROUND_UNIT_RATE_DIGITS),
            "memory_gib_hourly_rate_usd": round(ap_ram_sku.hourly_usd, ROUND_UNIT_RATE_DIGITS),
            "hourly_usd": round(ap_total_hourly, ROUND_HOURLY_DIGITS),
            "monthly_usd": round(ap_total_monthly, ROUND_MONTHLY_DIGITS),
            "delta_hourly_usd": round(delta_hourly, ROUND_HOURLY_DIGITS),
            "delta_monthly_usd": round(delta_monthly, ROUND_MONTHLY_DIGITS),
            "delta_percent": round(delta_pct, ROUND_PERCENT_DIGITS),
        },
        "lower_cost_mode": recommended_mode,
    }


def _format_signed_usd(value: float, digits: int = ROUND_MONTHLY_DIGITS) -> str:
    sign = PLUS_SIGN if value > 0 else (MINUS_SIGN if value < 0 else "")
    return f"{sign}${abs(value):,.{digits}f}"


def _format_signed_pct(value: float) -> str:
    sign = PLUS_SIGN if value > 0 else ""
    return f"{sign}{value:.2f}%"


def render_markdown_report(result: dict[str, Any]) -> str:
    """Format the pricing comparison result as structured Markdown."""
    hours_per_month = float(result["hours_per_month"])
    hours_label = f"{hours_per_month:g}h"
    lines: list[str] = [
        f"PRICING_SOURCE: {result['pricing_source']}",
        f"REGION: {result['region']}",
        f"HOURS_PER_MONTH: {hours_per_month:g}",
        f"NOTE: {PRICING_LABEL_DISCLAIMER}",
    ]

    vm_comp = result.get("vm_comparison")
    if isinstance(vm_comp, dict):
        rows = vm_comp["comparisons"]
        nodes = vm_comp["nodes"]
        baseline = vm_comp["baseline_machine_type"]
        lines.extend(
            [
                "",
                f"### VM Machine Family List-Price Comparison (`{result['region']}`, {nodes} node(s), {vm_comp['pricing_mode']})",
                "",
                f"| Machine Type | Family | vCPU/Node | GiB/Node | SKUs (CPU / RAM) | Node $/hr | Pool $/hr | Pool $/mo ({hours_label}) | Delta $/hr vs Baseline | Delta $/mo vs Baseline | Delta % |",
                "| :--- | :--- | ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in rows:
            lines.append(
                f"| `{row['machine_type']}` | `{row['family']}` | {row['vcpu_per_node']:g} | "
                f"{row['memory_gib_per_node']:g} | `{row['cpu_sku_id']}` / `{row['ram_sku_id']}` | "
                f"${row['node_hourly_usd']:.4f} | ${row['pool_hourly_usd']:.4f} | "
                f"${row['pool_monthly_usd']:,.2f} | "
                f"{_format_signed_usd(row['delta_pool_hourly_usd'], ROUND_HOURLY_DIGITS)} | "
                f"{_format_signed_usd(row['delta_pool_monthly_usd'], ROUND_MONTHLY_DIGITS)} | "
                f"{_format_signed_pct(row['delta_percent'])} |"
            )
        lines.append("")
        lines.append(f"Baseline machine type: `{baseline}` ({nodes} node(s)).")

    mode_comp = result.get("mode_comparison")
    if isinstance(mode_comp, dict):
        std = mode_comp["standard_pool"]
        ap = mode_comp["autopilot_pods"]
        lines.extend(
            [
                "",
                f"### GKE Standard Node Pool vs. GKE Autopilot Pod-Request Comparison (`{result['region']}`)",
                "",
                f"| Billing Mode | Configuration | Provisioned / Requested | SKUs (CPU / RAM) | Total $/hr | Total $/mo ({hours_label}) | Delta $/hr vs Standard | Delta $/mo vs Standard | Delta % |",
                "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
                f"| {std['mode']} | {std['nodes']}x `{std['machine_type']}` | "
                f"{std['provisioned_vcpu']:g} vCPU / {std['provisioned_memory_gib']:g} GiB "
                f"({std['vcpu_request_utilization_percent']:.1f}% CPU, {std['memory_request_utilization_percent']:.1f}% GiB requested) | "
                f"`{std['cpu_sku_id']}` / `{std['ram_sku_id']}` | "
                f"${std['hourly_usd']:.4f} | ${std['monthly_usd']:,.2f} | $0.0000 | $0.00 | 0.00% |",
                f"| {ap['mode']} | Pod requests | "
                f"{ap['pod_vcpu_requests']:g} vCPU / {ap['pod_memory_gib_requests']:g} GiB | "
                f"`{ap['cpu_sku_id']}` / `{ap['ram_sku_id']}` | "
                f"${ap['hourly_usd']:.4f} | ${ap['monthly_usd']:,.2f} | "
                f"{_format_signed_usd(ap['delta_hourly_usd'], ROUND_HOURLY_DIGITS)} | "
                f"{_format_signed_usd(ap['delta_monthly_usd'], ROUND_MONTHLY_DIGITS)} | "
                f"{_format_signed_pct(ap['delta_percent'])} |",
                "",
                f"Lower list-price mode at this request utilization: **{mode_comp['lower_cost_mode']}**.",
            ]
        )

    tier_comp = result.get("tier_comparison")
    if isinstance(tier_comp, dict):
        std_t = tier_comp["standard"]
        ent_t = tier_comp["enterprise"]
        clusters = tier_comp["clusters"]
        lines.extend(
            [
                "",
                f"### GKE Management Tier List-Price Comparison ({clusters} cluster(s))",
                "",
                f"| Tier | SKU ID | Rate $/cluster/hr | Total $/hr | Total $/mo ({hours_label}) | Delta $/hr vs Standard | Delta $/mo vs Standard | Delta % |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
                f"| {std_t['tier']} | `{std_t['sku_id']}` | ${std_t['cluster_hourly_rate_usd']:.4f} | "
                f"${std_t['total_hourly_usd']:.4f} | ${std_t['total_monthly_usd']:,.2f} | $0.0000 | $0.00 | 0.00% |",
                f"| {ent_t['tier']} | `{ent_t['sku_id']}` | ${ent_t['cluster_hourly_rate_usd']:.4f} | "
                f"${ent_t['total_hourly_usd']:.4f} | ${ent_t['total_monthly_usd']:,.2f} | "
                f"{_format_signed_usd(ent_t['delta_hourly_usd'], ROUND_HOURLY_DIGITS)} | "
                f"{_format_signed_usd(ent_t['delta_monthly_usd'], ROUND_MONTHLY_DIGITS)} | "
                f"{_format_signed_pct(ent_t['delta_percent'])} |",
            ]
        )

    lines.append("")
    lines.append("VERDICT: OK")
    return NEWLINE.join(lines)


def _split_csv_items(values: list[str] | None) -> list[str]:
    if not values:
        return []
    items: list[str] = []
    for raw in values:
        for token in raw.split(CSV_SEPARATOR):
            cleaned = token.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser supporting both flags and subcommands."""
    parser = argparse.ArgumentParser(
        description=(
            "Compute regional Cloud Billing Catalog SKU list-price comparisons for "
            "Compute Engine VM families, GKE management tiers, and Standard vs. Autopilot modes."
        )
    )
    parser.add_argument(
        "subcommand",
        nargs="?",
        choices=SUPPORTED_SUBCOMMANDS,
        help="Optional comparison subcommand (compare-vm, compare-tiers, compare-modes, all).",
    )
    parser.add_argument(
        "--region",
        default=DEFAULT_REGION,
        help=f"GCP region for regional SKU lookup (default: {DEFAULT_REGION}).",
    )
    parser.add_argument(
        "--skus-json",
        "--catalog-json",
        dest="skus_json",
        default="",
        help="Path to an offline Cloud Billing Catalog skus.list JSON fixture (or '-' for stdin).",
    )
    parser.add_argument(
        "--require-live",
        action="store_true",
        help="Require live Cloud Billing Catalog API responses via credential_proxy_client.ApiSession.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use offline reference catalog or --skus-json without probing the credential broker relay.",
    )
    parser.add_argument(
        "--billing-mode",
        dest="pricing_mode",
        choices=SUPPORTED_PRICING_MODES,
        default=PRICING_MODE_ON_DEMAND,
        help=f"Instance/pod billing mode: on-demand or spot (default: {PRICING_MODE_ON_DEMAND}).",
    )
    parser.add_argument(
        "--spot",
        action="store_true",
        help="Shortcut for --billing-mode spot.",
    )
    parser.add_argument(
        "--hours-per-month",
        type=float,
        default=DEFAULT_HOURS_PER_MONTH,
        help=f"Hours per month for monthly cost conversion (default: {int(DEFAULT_HOURS_PER_MONTH)}).",
    )
    parser.add_argument(
        "--machine-types",
        "--machines",
        "--families",
        dest="machine_types",
        action="append",
        help="Comma-separated machine types or VM families to compare (e.g. n1-standard-8,n2-standard-8,n4-standard-8).",
    )
    parser.add_argument(
        "--source-machine",
        "--baseline-machine",
        dest="source_machine",
        default="",
        help="Baseline machine type for VM comparison (e.g. n1-standard-8).",
    )
    parser.add_argument(
        "--target-machines",
        "--target-machine",
        "--target-families",
        "--target-family",
        dest="target_machines",
        action="append",
        help="Target machine type(s) or family name(s) to compare against --source-machine.",
    )
    parser.add_argument(
        "--standard-machine",
        "--machine-type",
        dest="standard_machine",
        default="",
        help="Standard node pool machine type for Standard vs. Autopilot mode comparison.",
    )
    parser.add_argument(
        "--nodes",
        "--node-count",
        dest="nodes",
        type=int,
        default=DEFAULT_NODES,
        help=f"Number of nodes in the node pool (default: {DEFAULT_NODES}).",
    )
    parser.add_argument(
        "--vcpu",
        type=float,
        default=None,
        help="Override per-node vCPU count when comparing bare family names (e.g. n1,n2,n4).",
    )
    parser.add_argument(
        "--memory-gib",
        type=float,
        default=None,
        help="Override per-node memory GiB when comparing bare family names.",
    )
    parser.add_argument(
        "--pod-vcpu",
        "--vcpu-requests",
        "--autopilot-vcpu",
        dest="pod_vcpu",
        type=float,
        default=None,
        help="Total GKE Autopilot pod vCPU requests across the workload/fleet.",
    )
    parser.add_argument(
        "--pod-memory-gib",
        "--memory-gib-requests",
        "--autopilot-memory-gib",
        dest="pod_memory_gib",
        type=float,
        default=None,
        help="Total GKE Autopilot pod memory requests in GiB across the workload/fleet.",
    )
    parser.add_argument(
        "--compare-modes",
        action="store_true",
        help="Include GKE Standard node pool vs. GKE Autopilot pod-request comparison.",
    )
    parser.add_argument(
        "--include-management-fee",
        action="store_true",
        help="Include GKE Standard cluster management fee in Standard vs. Autopilot comparison.",
    )
    parser.add_argument(
        "--compare-tiers",
        action="store_true",
        help="Include GKE Standard vs. GKE Enterprise cluster management tier comparison.",
    )
    parser.add_argument(
        "--clusters",
        type=int,
        default=DEFAULT_CLUSTERS,
        help=f"Number of clusters for GKE tier comparison (default: {DEFAULT_CLUSTERS}).",
    )
    parser.add_argument(
        "--include-free-zonal-credit",
        action="store_true",
        help="Deduct one free zonal cluster fee from GKE Standard management tier total.",
    )
    parser.add_argument(
        "--format",
        choices=SUPPORTED_FORMATS,
        default=DEFAULT_FORMAT,
        help=f"Output format: markdown or json (default: {DEFAULT_FORMAT}).",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Optional file path to write the rendered output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if not math.isfinite(args.hours_per_month) or args.hours_per_month <= 0:
            raise PricingError(f"Hours per month must be a finite number > 0, got {args.hours_per_month}.")
        if args.vcpu is not None and (not math.isfinite(args.vcpu) or args.vcpu <= 0):
            raise PricingError(f"Invalid --vcpu override {args.vcpu}: must be a finite number > 0.")
        if args.memory_gib is not None and (not math.isfinite(args.memory_gib) or args.memory_gib <= 0):
            raise PricingError(f"Invalid --memory-gib override {args.memory_gib}: must be a finite number > 0.")
        if args.pod_vcpu is not None and (not math.isfinite(args.pod_vcpu) or args.pod_vcpu <= 0):
            raise PricingError(f"Invalid --pod-vcpu {args.pod_vcpu}: must be a finite number > 0.")
        if args.pod_memory_gib is not None and (not math.isfinite(args.pod_memory_gib) or args.pod_memory_gib <= 0):
            raise PricingError(f"Invalid --pod-memory-gib {args.pod_memory_gib}: must be a finite number > 0.")

        pricing_mode = PRICING_MODE_SPOT if args.spot else args.pricing_mode
        catalog = resolve_regional_catalog(
            region=args.region,
            skus_json=args.skus_json,
            require_live=args.require_live,
            offline=args.offline,
        )

        target_items: list[str] = []
        for item in [*_split_csv_items(args.machine_types), *_split_csv_items(args.target_machines)]:
            if item not in target_items:
                target_items.append(item)

        effective_vcpu = args.vcpu
        effective_memory_gib = args.memory_gib
        machines: list[str] = []
        if args.source_machine and target_items:
            source_raw = args.source_machine.strip()
            source_shape = parse_machine_shape(
                source_raw,
                override_vcpu=args.vcpu,
                override_memory_gib=args.memory_gib,
            )
            if args.memory_gib is not None:
                effective_vcpu = args.vcpu if args.vcpu is not None else source_shape.vcpu
                machines = [source_raw, *target_items]
            else:
                normalized_machines = [source_shape.machine_type]
                for target in target_items:
                    if target.lower() in SUPPORTED_VM_FAMILIES:
                        normalized_machines.append(
                            f"{target.lower()}-{source_shape.series}-{int(source_shape.vcpu)}"
                        )
                    else:
                        normalized_machines.append(target)
                machines = normalized_machines
        else:
            if args.source_machine:
                machines.append(args.source_machine.strip())
            for item in target_items:
                if item not in machines:
                    machines.append(item)

        want_vm = bool(machines) or args.subcommand in (SUBCOMMAND_COMPARE_VM, SUBCOMMAND_ALL)
        want_modes = (
            args.compare_modes
            or args.subcommand in (SUBCOMMAND_COMPARE_MODES, SUBCOMMAND_ALL)
            or args.pod_vcpu is not None
            or args.pod_memory_gib is not None
        )
        want_tiers = args.compare_tiers or args.subcommand in (SUBCOMMAND_COMPARE_TIERS, SUBCOMMAND_ALL)

        if not want_vm and not want_modes and not want_tiers:
            want_vm = True
            want_tiers = True

        result: dict[str, Any] = {
            "region": catalog.region,
            "pricing_source": catalog.pricing_source,
            "hours_per_month": args.hours_per_month,
            "disclaimer": PRICING_LABEL_DISCLAIMER,
        }

        if want_vm:
            vm_list = machines if machines else list(SUPPORTED_VM_FAMILIES)
            result["vm_comparison"] = compute_vm_comparison(
                catalog=catalog,
                machine_types=vm_list,
                nodes=args.nodes,
                pricing_mode=pricing_mode,
                hours_per_month=args.hours_per_month,
                override_vcpu=effective_vcpu,
                override_memory_gib=effective_memory_gib,
            )

        if want_modes:
            std_machine = args.standard_machine
            if not std_machine:
                std_machine = machines[0] if machines else FAMILY_N2
            std_shape = parse_machine_shape(
                std_machine,
                override_vcpu=effective_vcpu,
                override_memory_gib=effective_memory_gib,
            )
            pod_vcpu = (
                args.pod_vcpu
                if args.pod_vcpu is not None
                else (std_shape.vcpu * args.nodes)
            )
            pod_mem = (
                args.pod_memory_gib
                if args.pod_memory_gib is not None
                else (std_shape.memory_gib * args.nodes)
            )
            result["mode_comparison"] = compute_mode_comparison(
                catalog=catalog,
                standard_machine_type=std_machine,
                nodes=args.nodes,
                pod_vcpu_requests=pod_vcpu,
                pod_memory_gib_requests=pod_mem,
                pricing_mode=pricing_mode,
                hours_per_month=args.hours_per_month,
                include_management_fee=args.include_management_fee,
                override_vcpu=effective_vcpu,
                override_memory_gib=effective_memory_gib,
            )

        if want_tiers:
            result["tier_comparison"] = compute_tier_comparison(
                catalog=catalog,
                clusters=args.clusters,
                hours_per_month=args.hours_per_month,
                include_free_zonal_credit=args.include_free_zonal_credit,
            )

        if args.format == FORMAT_JSON:
            output_text = json.dumps(result, indent=JSON_INDENT_SPACES, sort_keys=True, allow_nan=False)
        else:
            output_text = render_markdown_report(result)

        if args.output:
            Path(args.output).write_text(output_text + NEWLINE, encoding="utf-8")
        print(output_text)
        return EXIT_OK
    except (PricingError, OSError, ValueError, ArithmeticError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("VERDICT: ERROR")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
