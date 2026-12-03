#!/usr/bin/env python3
"""Unit tests for mesh_skew_check.py (Part of #2797)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PLATFORM_SCRIPTS_DIR = SCRIPT_DIR.parents[2] / "scripts"
for _dir in (SCRIPT_DIR, PLATFORM_SCRIPTS_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import command_policy  # noqa: E402
import mesh_skew_check as msc  # noqa: E402


def _istiod_deployment(
    name: str = "istiod-asm-119-5",
    namespace: str = "istio-system",
    image: str = "gcr.io/gke-release/asm/pilot:1.19.5-asm.1",
    rev: str = "asm-119-5",
    replicas: int = 2,
) -> dict:
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"istio.io/rev": rev},
        },
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"name": "discovery", "image": image}]}},
        },
    }


def _sidecar_pod(
    name: str = "auth-gw-7f9b",
    namespace: str = "payments",
    image: str = "gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
    rev: str = "asm-120-4",
    *,
    phase: str = "Running",
    native_sidecar: bool = False,
    oom_killed: bool = False,
    restart_count: int = 0,
    proxy_state: dict | None = None,
    proxy_config: str | None = None,
    rev_annotation: str | None = None,
) -> dict:
    labels = {"istio.io/rev": rev} if rev else {}
    annotations = {}
    if rev_annotation is not None:
        annotations["istio.io/rev"] = rev_annotation
    if proxy_config is not None:
        annotations["proxy.istio.io/config"] = proxy_config
    proxy_container = {"name": "istio-proxy", "image": image}
    app_container = {"name": "app", "image": "example.invalid/app:1.0"}
    proxy_status: dict = {"name": "istio-proxy", "restartCount": restart_count}
    if proxy_state is not None:
        proxy_status["state"] = proxy_state
    if oom_killed:
        proxy_status["lastState"] = {"terminated": {"reason": "OOMKilled", "exitCode": 137}}
    spec: dict = {"containers": [app_container]}
    status: dict = {"phase": phase, "containerStatuses": []}
    if native_sidecar:
        spec["initContainers"] = [proxy_container]
        status["initContainerStatuses"] = [proxy_status]
    else:
        spec["containers"].append(proxy_container)
        status["containerStatuses"].append(proxy_status)
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": labels,
            "annotations": annotations,
        },
        "spec": spec,
        "status": status,
    }


class VersionParsingTest(unittest.TestCase):
    def test_parses_asm_proxy_and_pilot_images(self):
        self.assertEqual(msc.parse_version_minor("gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2")[0], (1, 20))
        self.assertEqual(msc.parse_version_minor("gcr.io/gke-release/asm/proxyv2:1.20.3-gke.1")[0], (1, 20))
        self.assertEqual(msc.parse_version_minor("docker.io/istio/proxyv2:1.20-distroless")[0], (1, 20))
        self.assertEqual(msc.parse_version_minor("docker.io/istio/proxyv2:v1.21.0")[0], (1, 21))
        self.assertEqual(msc.parse_version_minor("docker.io/istio/proxyv2:1.19.8-distroless@sha256:abc")[0], (1, 19))
        self.assertEqual(msc.parse_version_minor("asm-120-2")[0], (1, 20))
        self.assertEqual(msc.parse_version_minor("asm-120-5")[0], (1, 20))
        self.assertEqual(msc.parse_version_minor("asm-119-5")[0], (1, 19))
        self.assertEqual(msc.parse_version_minor("asm-1228-5")[0], (1, 22))
        self.assertEqual(msc.parse_version_minor("asm-11910-9")[0], (1, 19))
        self.assertEqual(msc.parse_version_minor("istiod-asm-1228-5")[0], (1, 22))
        self.assertEqual(msc.parse_version_minor("istio-sidecar-injector-asm-11910-9")[0], (1, 19))
        self.assertEqual(msc.parse_version_minor("asm-1-22-8")[0], (1, 22))
        self.assertEqual(msc.parse_version_minor("1-20-3")[0], (1, 20))
        self.assertEqual(msc.parse_version_minor("1-20-4")[0], (1, 20))
        self.assertEqual(msc.parse_version_minor("istiod-1-20-3")[0], (1, 20))
        self.assertIsNone(msc.parse_version_minor("gcr.io/gke-release/asm/proxyv2@sha256:abcdef123456")[0])
        self.assertIsNone(msc.parse_version_minor("my-rev-2026-11")[0])
        self.assertIsNone(msc.parse_version_minor("my-rev-2026-11-30")[0])
        self.assertIsNone(msc.parse_version_minor("canary-2026-05-01")[0])
        self.assertIsNone(msc.parse_version_minor("asm-2026-11")[0])
        self.assertIsNone(msc.parse_version_minor("my-rev-2026-1-30")[0])
        self.assertIsNone(msc.parse_version_minor("2026-11-30")[0])
        self.assertIsNone(msc.parse_version_minor("rev-1-2026")[0])
        self.assertIsNone(msc.parse_version_minor("gke.gcr.io/istio-proxy:2024.05.01")[0])
        self.assertIsNone(msc.parse_version_minor("gcr.io/gke-release/asm/proxyv2:2021.05.01")[0])
        self.assertIsNone(msc.parse_version_minor("proxyv2:2024.11.30")[0])
        self.assertIsNone(msc.parse_version_minor("proxyv2:build-1.20240501")[0])
        self.assertIsNone(msc.parse_version_minor("proxyv2:2024.1.15")[0])
        self.assertIsNone(msc.parse_version_minor("proxyv2:2025.1.30")[0])
        self.assertIsNone(msc.parse_version_minor("proxyv2:0.1.20")[0])
        self.assertIsNone(msc.parse_version_minor("proxyv2:1.20.3.4")[0])
        self.assertIsNone(msc.parse_version_minor("asm-managed-stable")[0])
        self.assertIsNone(msc.parse_version_minor("")[0])

    def test_parses_proxy_config_discovery_revision(self):
        cfg = "discoveryAddress: istiod-asm-119-5.istio-system.svc:15012"
        self.assertEqual(msc.parse_proxy_config_revision(cfg), "asm-119-5")
        self.assertEqual(msc.parse_proxy_config_revision("holdApplicationUntilProxyStarts: true"), "")


class AnalyzeMeshSkewTest(unittest.TestCase):
    def test_fsi_downgrade_scenario_joins_skew_nack_oom_and_503_uh(self):
        cps = msc.extract_control_plane_records(
            deployments=[_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1", rev="asm-119-5")],
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="auth-gw-1",
                    namespace="auth",
                    image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                    rev="asm-120-4",
                    oom_killed=True,
                    restart_count=7,
                    proxy_config="discoveryAddress: istiod-asm-119-5.istio-system.svc:15012",
                ),
                _sidecar_pod(
                    name="notify-gw-1",
                    namespace="notify",
                    image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                    rev="asm-120-4",
                    native_sidecar=True,
                    oom_killed=True,
                    restart_count=4,
                ),
            ]
        )
        self.assertEqual(sidecars[0].proxy_config_rev, "asm-119-5")
        self.assertEqual(sidecars[1].container_kind, "initContainer")

        xds = msc.scan_xds_signals(
            proxy_logs={
                "auth/auth-gw-1": (
                    "2026-10-01T10:00:01Z warning envoy config gRPC config for "
                    "type.googleapis.com/envoy.config.listener.v3.Listener rejected: "
                    "Error adding/updating listener(s) 0.0.0.0_8080: Didn't find a registered "
                    "implementation for 'istio_authn'\n"
                )
                * 3
            },
            istiod_logs={
                "istio-system/istiod-asm-119-5-abc": (
                    "2026-10-01T10:00:01Z warn ads ADS:LDS: ACK ERROR auth-gw-1.auth-1 "
                    "Internal:Error adding/updating listener(s) 0.0.0.0_8080: "
                    "Didn't find a registered implementation for 'istio_authn'\n"
                )
            },
        )
        gw = msc.scan_gateway_503_uh(
            {
                "istio-ingress/istio-ingressgateway-xyz": (
                    '{"response_code":503,"response_flag":"UH","response_details":"no_healthy_upstream"}\n'
                )
            }
        )

        report = msc.analyze_mesh_skew(
            control_planes=cps,
            sidecars=sidecars,
            xds_nacks=xds,
            gateway_503=gw,
        )
        self.assertEqual(report["status"], msc.STATUS_FINDINGS)
        by_check = {f["check"]: f for f in report["findings"]}
        self.assertIn(msc.CHECK_CP_OLDER_THAN_SIDECAR, by_check)
        self.assertIn(msc.CHECK_ENVOY_XDS_NACK_LOOP, by_check)

        skew = by_check[msc.CHECK_CP_OLDER_THAN_SIDECAR]
        self.assertEqual(skew["severity"], msc.SEVERITY_CRITICAL)
        self.assertIn("1.19", skew["summary"])
        self.assertIn("1.20", skew["summary"])
        self.assertIn("release channel", skew["cause"])
        self.assertIn("provisioning channel", skew["cause"])
        self.assertIn("Do not treat istio-proxy OOMKilled", skew["recommendation"])

        nack = by_check[msc.CHECK_ENVOY_XDS_NACK_LOOP]
        self.assertEqual(nack["severity"], msc.SEVERITY_CRITICAL)
        self.assertTrue(nack["evidence"]["istio_authn_seen"])
        self.assertEqual(nack["evidence"]["xds_types"], ["LDS"])
        self.assertEqual(nack["evidence"]["proxy_nack_count"], 3)
        self.assertEqual(nack["evidence"]["istiod_nack_count"], 1)
        self.assertEqual(nack["evidence"]["gateway_503_uh_count"], 1)
        self.assertEqual(len(nack["evidence"]["oom_sidecar_pods"]), 2)
        self.assertIn("release-channel", nack["cause"])

    def test_canary_upgrade_with_two_active_revisions_has_no_false_positive(self):
        cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-asm-119-5", image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1", rev="asm-119-5"
                ),
                _istiod_deployment(
                    name="istiod-asm-120-4", image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4"
                ),
            ]
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(name="old-1", namespace="ns-old", image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1", rev="asm-119-5"),
                _sidecar_pod(name="new-1", namespace="ns-new", image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4"),
            ]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

    def test_stale_webhook_does_not_override_active_deployment_control_plane(self):
        cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-asm-119-5", image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1", rev="asm-119-5", replicas=0
                ),
                _istiod_deployment(
                    name="istiod-asm-120-4", image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4", replicas=2
                ),
            ],
            mutating_webhooks=[
                {
                    "metadata": {
                        "name": "istio-sidecar-injector-asm-119-5",
                        "labels": {"istio.io/rev": "asm-119-5"},
                    }
                }
            ],
        )
        sidecars = msc.extract_sidecar_records(
            [_sidecar_pod(image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4")]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

    def test_scans_rds_cds_eds_and_prometheus_metrics(self):
        xds = msc.scan_xds_signals(
            proxy_logs={
                "app/p1": "\n".join(
                    [
                        "gRPC config for type.googleapis.com/envoy.config.route.v3.RouteConfiguration rejected: bad route",
                        "gRPC config for type.googleapis.com/envoy.config.cluster.v3.Cluster rejected: bad cluster",
                        "gRPC config for type.googleapis.com/envoy.config.endpoint.v3.ClusterLoadAssignment rejected: bad eds",
                    ]
                )
            },
            metrics_text=(
                "# TYPE pilot_total_xds_rejects counter\n"
                'pilot_total_xds_rejects{type="lds"} 12\n'
                'pilot_xds_pushes{type="rds_rejected"} 4\n'
                'pilot_xds_pushes{type="rds"} 99\n'
            ),
        )
        self.assertEqual(xds.proxy_nack_count, 3)
        self.assertEqual(xds.metric_reject_total, 16.0)
        self.assertEqual(xds.xds_types, ["CDS", "EDS", "LDS", "RDS"])

    def test_offline_logs_only_bundle_reports_nacks_instead_of_no_mesh(self):
        xds = msc.scan_xds_signals(
            proxy_logs={
                "auth/auth-1": (
                    "gRPC config for type.googleapis.com/envoy.config.listener.v3.Listener rejected: "
                    "Didn't find a registered implementation for 'istio_authn'\n"
                )
            }
        )
        report = msc.analyze_mesh_skew(control_planes=[], sidecars=[], xds_nacks=xds)
        self.assertEqual(report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(report["findings"][0]["check"], msc.CHECK_ENVOY_XDS_NACK_LOOP)

    def test_healthy_aligned_mesh_reports_ok(self):
        cps = msc.extract_control_plane_records(
            deployments=[_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4")]
        )
        sidecars = msc.extract_sidecar_records(
            [_sidecar_pod(image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4")]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

    def test_no_mesh_cluster_reports_no_mesh_detected(self):
        report = msc.analyze_mesh_skew(control_planes=[], sidecars=[])
        self.assertEqual(report["status"], msc.STATUS_NO_MESH)
        self.assertEqual(report["findings"], [])

    def test_sidecars_lagging_by_two_minors_and_mixed_revisions_flagged(self):
        cps = msc.extract_control_plane_records(
            deployments=[_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.21.1-asm.1", rev="asm-121-1")]
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(name="p-old", namespace="orders", image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1", rev="asm-119-5"),
                _sidecar_pod(name="p-new", namespace="orders", image="gcr.io/gke-release/asm/proxyv2:1.21.1-asm.1", rev="asm-121-1"),
            ]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        by_check = {f["check"]: f for f in report["findings"]}
        self.assertIn(msc.CHECK_SIDECAR_LAG_SKEW, by_check)
        self.assertEqual(by_check[msc.CHECK_SIDECAR_LAG_SKEW]["severity"], msc.SEVERITY_MAJOR)
        self.assertIn(msc.CHECK_MIXED_SIDECAR_REVISIONS, by_check)
        self.assertEqual(by_check[msc.CHECK_MIXED_SIDECAR_REVISIONS]["severity"], msc.SEVERITY_MINOR)

    def test_managed_channel_cpr_without_numeric_version_adds_operator_note(self):
        cps = msc.extract_control_plane_records(
            deployments=[],
            control_plane_revisions=[
                {
                    "metadata": {
                        "name": "asm-managed-stable",
                        "namespace": "istio-system",
                        "labels": {"mesh.cloud.google.com/managed-cpr": "true"},
                    },
                    "spec": {"channel": "STABLE"},
                }
            ],
        )
        sidecars = msc.extract_sidecar_records(
            [_sidecar_pod(image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-managed-stable")]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertTrue(any("gcloud container fleet mesh describe" in note for note in report["notes"]))

    def test_managed_channel_cpr_with_status_version_detects_downgrade(self):
        cps = msc.extract_control_plane_records(
            deployments=[],
            control_plane_revisions=[
                {
                    "metadata": {
                        "name": "asm-managed-stable",
                        "namespace": "istio-system",
                        "annotations": {"mesh.cloud.google.com/version": "1.19.6-asm.1"},
                    },
                    "spec": {"channel": "STABLE"},
                }
            ],
        )
        sidecars = msc.extract_sidecar_records(
            [_sidecar_pod(image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-managed-stable")]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(report["findings"][0]["check"], msc.CHECK_CP_OLDER_THAN_SIDECAR)

    def test_unread_errors_mark_partial_unread_instead_of_ok(self):
        report = msc.analyze_mesh_skew(
            control_planes=[],
            sidecars=[],
            unread=["pods: output truncated by credential proxy"],
        )
        self.assertEqual(report["status"], msc.STATUS_UNREAD)
        self.assertEqual(len(report["unread"]), 1)

    def test_compact_asm_revision_tags_do_not_false_positive_major_skew(self):
        # Regression for multi-digit patch suffixes (asm-1228-5 -> 1.22, asm-11910-9 -> 1.19)
        # with digest-pinned control plane / proxy images.
        cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-asm-1228-5",
                    image="gcr.io/gke-release/asm/pilot@sha256:deadbeef",
                    rev="asm-1228-5",
                )
            ]
        )
        self.assertEqual(cps[0].minor, (1, 22))
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="app-1",
                    namespace="prod",
                    image="gcr.io/gke-release/asm/proxyv2:1.22.8-asm.5",
                    rev="asm-1228-5",
                ),
                _sidecar_pod(
                    name="app-digest",
                    namespace="prod",
                    image="gcr.io/gke-release/asm/proxyv2@sha256:feedface",
                    rev="asm-1228-5",
                ),
            ]
        )
        self.assertEqual([sc.minor for sc in sidecars], [(1, 22), (1, 22)])
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

    def test_istiod_ack_error_matches_real_istiod_logs_and_ignores_normal_ack(self):
        xds = msc.scan_xds_signals(
            istiod_logs={
                "istio-system/istiod-1": "\n".join(
                    [
                        "2026-10-01T10:00:00Z info ads ADS:LDS: ACK auth-gw-1.auth-1 version:2026-10-01",
                        "2026-10-01T10:00:01Z warn ads ADS:LDS: ACK ERROR auth-gw-1.auth-1 Internal:Didn't find a registered implementation for 'istio_authn'",
                        "2026-10-01T10:00:02Z warn ads ADS:RDS: ACK ERROR app-1.prod-2 Internal:route error",
                        "2026-10-01T10:00:03Z warn ads ADS:CDS: ACK ERROR app-1.prod-2 Internal:cluster error",
                        "2026-10-01T10:00:04Z warn ads ADS:EDS: ACK ERROR app-1.prod-2 Internal:endpoint error",
                    ]
                )
            }
        )
        self.assertEqual(xds.istiod_nack_count, 4)
        self.assertTrue(xds.istio_authn_seen)
        self.assertEqual(xds.xds_types, ["CDS", "EDS", "LDS", "RDS"])

    def test_mixed_versioned_and_unversioned_control_planes_do_not_misbind_sidecars(self):
        # Regression for in-cluster-to-managed migration: versioned istiod-asm-119-5 alongside
        # unversioned managed ControlPlaneRevision asm-managed-rapid / asm-managed.
        cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-asm-119-5",
                    image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1",
                    rev="asm-119-5",
                )
            ],
            control_plane_revisions=[
                {
                    "metadata": {
                        "name": "asm-managed-rapid",
                        "namespace": "istio-system",
                        "labels": {"mesh.cloud.google.com/managed-cpr": "true"},
                    },
                    "spec": {"channel": "RAPID"},
                },
                {
                    "metadata": {
                        "name": "asm-managed",
                        "namespace": "istio-system",
                        "labels": {"mesh.cloud.google.com/managed-cpr": "true"},
                    },
                    "spec": {"channel": "REGULAR"},
                },
            ],
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="migrated-rapid",
                    namespace="ns-rapid",
                    image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                    rev="asm-managed-rapid",
                ),
                _sidecar_pod(
                    name="migrated-regular-alias",
                    namespace="ns-regular",
                    image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                    rev="asm-managed-regular",
                ),
                _sidecar_pod(
                    name="migrated-via-proxy-config",
                    namespace="ns-proxycfg",
                    image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                    rev="",
                    proxy_config="discoveryAddress: istiod-asm-managed-rapid.istio-system.svc:15012",
                ),
                _sidecar_pod(
                    name="still-in-cluster",
                    namespace="ns-legacy",
                    image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1",
                    rev="asm-119-5",
                ),
            ]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])
        self.assertTrue(any("gcloud container fleet mesh describe" in note for note in report["notes"]))

        # An orphaned sidecar pinned to a removed revision still falls back to the active
        # versioned control plane and flags skew.
        orphaned = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="orphaned-1",
                    namespace="ns-orphaned",
                    image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                    rev="asm-120-4",
                )
            ]
        )
        orphaned_report = msc.analyze_mesh_skew(control_planes=cps, sidecars=orphaned)
        self.assertEqual(orphaned_report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(orphaned_report["findings"][0]["check"], msc.CHECK_CP_OLDER_THAN_SIDECAR)

    def test_date_stamped_revision_labels_with_digest_images_do_not_false_positive(self):
        # Sidecar with digest-only image + date-stamped rev must not parse as (11, 30) and trigger skew.
        cps = msc.extract_control_plane_records(
            deployments=[_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1", rev="asm-119-5")]
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="app-digest",
                    namespace="prod",
                    image="gcr.io/gke-release/asm/proxyv2@sha256:abcdef",
                    rev="my-rev-2026-11-30",
                )
            ]
        )
        self.assertIsNone(sidecars[0].minor)
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

        # Control plane with digest-only image + date-stamped rev must not parse as (5, 1) or (2, 2).
        date_cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-canary-2026-05-01",
                    image="gcr.io/gke-release/asm/pilot@sha256:123456",
                    rev="canary-2026-05-01",
                ),
                _istiod_deployment(
                    name="istiod-asm-2026-11",
                    image="gcr.io/gke-release/asm/pilot@sha256:654321",
                    rev="asm-2026-11",
                ),
            ]
        )
        self.assertEqual([cp.minor for cp in date_cps], [None, None])

    def test_istiod_deployment_prefers_discovery_or_pilot_over_helper_container(self):
        helper = {"name": "kube-rbac-proxy", "image": "gcr.io/kubebuilder/kube-rbac-proxy:v0.14.0"}
        dep_discovery = {
            "metadata": {
                "name": "istiod-asm-120-4",
                "namespace": "istio-system",
                "labels": {"istio.io/rev": "asm-120-4"},
            },
            "spec": {
                "replicas": 2,
                "template": {
                    "spec": {
                        "containers": [
                            helper,
                            {"name": "discovery", "image": "gcr.io/gke-release/asm/pilot:1.20.4-asm.2"},
                        ]
                    }
                },
            },
        }
        dep_pilot_image = {
            "metadata": {
                "name": "istiod-asm-119-5",
                "namespace": "istio-system",
                "labels": {"istio.io/rev": "asm-119-5"},
            },
            "spec": {
                "replicas": 2,
                "template": {
                    "spec": {
                        "containers": [
                            helper,
                            {"name": "custom-cp", "image": "gcr.io/gke-release/asm/pilot:1.19.5-asm.1"},
                        ]
                    }
                },
            },
        }
        dep_digest_discovery = {
            "metadata": {
                "name": "istiod-asm-1228-5",
                "namespace": "istio-system",
                "labels": {"istio.io/rev": "asm-1228-5"},
            },
            "spec": {
                "replicas": 2,
                "template": {
                    "spec": {
                        "containers": [
                            helper,
                            {"name": "discovery", "image": "gcr.io/gke-release/asm/pilot@sha256:deadbeef"},
                        ]
                    }
                },
            },
        }
        cps = msc.extract_control_plane_records(
            deployments=[dep_discovery, dep_pilot_image, dep_digest_discovery]
        )
        self.assertEqual([cp.minor for cp in cps], [(1, 20), (1, 19), (1, 22)])

        # Against 1.20 sidecars on dep_discovery alone, no false control-plane-older-than-sidecar finding.
        single_cp = msc.extract_control_plane_records(deployments=[dep_discovery])
        sidecars = msc.extract_sidecar_records(
            [_sidecar_pod(image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4")]
        )
        report = msc.analyze_mesh_skew(control_planes=single_cp, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

    def test_terminal_and_pending_pods_skipped_in_extract_sidecar_records(self):
        pods = [
            _sidecar_pod(name="live-ok", namespace="prod", image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1", rev="asm-119-5", phase="Running"),
            _sidecar_pod(
                name="live-crashloop",
                namespace="prod",
                image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1",
                rev="asm-119-5",
                phase="Running",
                oom_killed=True,
                restart_count=3,
                proxy_state={"waiting": {"reason": "CrashLoopBackOff"}},
            ),
            _sidecar_pod(name="job-done", namespace="batch", image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4", phase="Succeeded"),
            _sidecar_pod(
                name="evicted-oom",
                namespace="prod",
                image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                rev="asm-120-4",
                phase="Failed",
                oom_killed=True,
                restart_count=50,
            ),
            _sidecar_pod(name="starting-pod", namespace="prod", image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4", phase="Pending"),
            _sidecar_pod(name="unknown-pod", namespace="prod", image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4", phase="Unknown"),
        ]
        sidecars = msc.extract_sidecar_records(pods)
        self.assertEqual([sc.pod for sc in sidecars], ["live-ok", "live-crashloop"])

    def test_prometheus_metrics_checks_type_label_only_and_accepts_timestamps(self):
        xds = msc.scan_xds_signals(
            metrics_text=(
                "# TYPE pilot_xds_pushes counter\n"
                'pilot_xds_pushes{namespace="rejected-orders",type="cds"} 50\n'
                'pilot_xds_pushes{app="rejected-orders",type="lds"} 120 1732989520000\n'
                'pilot_xds_pushes{workload_type="rds_rejected",type="rds"} 75\n'
                'pilot_xds_pushes{namespace="rejected-orders"} 42\n'
                'pilot_total_xds_rejects{type="lds"} 12 1732989520000\n'
                'pilot_xds_pushes{namespace="orders",type="rds_rejected"} 4 1732989520000\n'
                'envoy_cluster_update_rejected{cluster="outbound"} 3 1732989520000\n'
            )
        )
        self.assertEqual(xds.metric_reject_total, 19.0)
        self.assertEqual(xds.xds_types, ["LDS", "RDS"])

        # Normal push counters with "rejected" only in non-type labels must produce zero rejects.
        clean = msc.scan_xds_signals(
            metrics_text=(
                'pilot_xds_pushes{namespace="rejected-orders",type="cds"} 50 1732989520000\n'
                'pilot_xds_pushes{app="rejected-orders",type="lds"} 120\n'
            )
        )
        self.assertEqual(clean.metric_reject_total, 0.0)
        self.assertEqual(clean.xds_types, [])

    def test_ecds_prometheus_metrics_do_not_record_phantom_cds(self):
        xds = msc.scan_xds_signals(
            metrics_text=(
                'pilot_total_xds_rejects{type="ecds"} 4\n'
                'pilot_xds_pushes{type="ecds_rejected"} 2\n'
            )
        )
        self.assertEqual(xds.metric_reject_total, 6.0)
        self.assertEqual(xds.xds_types, ["ECDS"])

        cds = msc.scan_xds_signals(metrics_text='pilot_xds_pushes{type="cds_rejected"} 3\n')
        self.assertEqual(cds.metric_reject_total, 3.0)
        self.assertEqual(cds.xds_types, ["CDS"])

    def test_canary_rollback_prefers_pod_rev_annotation_over_relabelled_namespace_and_pod_label(self):
        cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-1-19", image="docker.io/istio/pilot:1.19.5", rev="1-19"
                ),
                _istiod_deployment(
                    name="istiod-1-20", image="docker.io/istio/pilot:1.20.3", rev="1-20"
                ),
            ]
        )
        # Operator relabelled namespace `prod` back to 1-19 during a canary rollback, while
        # existing pods still run 1.20.3 sidecars stamped with annotation `istio.io/rev: 1-20`.
        ns_revs = msc.extract_namespace_revisions(
            [{"metadata": {"name": "prod", "labels": {"istio.io/rev": "1-19"}}}]
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="app-no-pod-label",
                    namespace="prod",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="",
                    rev_annotation="1-20",
                ),
                _sidecar_pod(
                    name="app-conflicting-pod-label",
                    namespace="prod",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="1-19",
                    rev_annotation="1-20",
                ),
            ],
            namespace_revs=ns_revs,
        )
        self.assertEqual([sc.rev_label for sc in sidecars], ["1-20", "1-20"])
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

        # Without the pod annotation, the same 1.20 sidecar in the 1-19 namespace binds to 1-19
        # and reports CRITICAL control-plane-older-than-sidecar.
        unannotated = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="app-unannotated",
                    namespace="prod",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="",
                )
            ],
            namespace_revs=ns_revs,
        )
        self.assertEqual(unannotated[0].rev_label, "1-19")
        skew_report = msc.analyze_mesh_skew(control_planes=cps, sidecars=unannotated)
        self.assertEqual(skew_report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(skew_report["findings"][0]["check"], msc.CHECK_CP_OLDER_THAN_SIDECAR)

    def test_dual_labeled_namespace_prefers_istio_injection_over_rev_and_namespace_over_pod_label(self):
        # Namespace carries BOTH `istio-injection=enabled` and `istio.io/rev=1-19`.
        # Istio's webhook gives `istio-injection` precedence over `istio.io/rev` and namespace
        # labels precedence over pod labels.
        ns_revs = msc.extract_namespace_revisions(
            [
                {
                    "metadata": {
                        "name": "prod",
                        "labels": {"istio-injection": "enabled", "istio.io/rev": "1-19"},
                    }
                },
                {
                    "metadata": {
                        "name": "disabled-ns",
                        "labels": {"istio-injection": "disabled", "istio.io/rev": "1-19"},
                    }
                },
                {
                    "metadata": {
                        "name": "rev-only",
                        "labels": {"istio.io/rev": "1-20"},
                    }
                },
            ]
        )
        self.assertEqual(ns_revs, {"prod": "default", "rev-only": "1-20"})

        # Default revision 1.20 (`rev="default"`) + canary 1.19 (`rev="1-19"`): 1.20 sidecar in
        # dual-labeled `prod` binds to default 1.20 (even with a conflicting pod label) -> ok.
        cps_default_120 = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(name="istiod", image="docker.io/istio/pilot:1.20.3", rev="default"),
                _istiod_deployment(name="istiod-1-19", image="docker.io/istio/pilot:1.19.5", rev="1-19"),
            ]
        )
        sidecars_120 = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="svc-no-label",
                    namespace="prod",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="",
                ),
                _sidecar_pod(
                    name="svc-conflicting-pod-label",
                    namespace="prod",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="1-19",
                ),
            ],
            namespace_revs=ns_revs,
        )
        self.assertEqual([sc.rev_label for sc in sidecars_120], ["default", "default"])
        report_ok = msc.analyze_mesh_skew(control_planes=cps_default_120, sidecars=sidecars_120)
        self.assertEqual(report_ok["status"], msc.STATUS_OK)
        self.assertEqual(report_ok["findings"], [])

        # Bare default `istiod` Deployment (no `istio.io/rev` label) also binds to `default`.
        bare_default_dep = {
            "metadata": {"name": "istiod", "namespace": "istio-system", "labels": {}},
            "spec": {
                "replicas": 2,
                "template": {"spec": {"containers": [{"name": "discovery", "image": "docker.io/istio/pilot:1.20.3"}]}},
            },
        }
        cps_bare = msc.extract_control_plane_records(
            deployments=[
                bare_default_dep,
                _istiod_deployment(name="istiod-1-19", image="docker.io/istio/pilot:1.19.5", rev="1-19"),
            ]
        )
        report_bare = msc.analyze_mesh_skew(control_planes=cps_bare, sidecars=sidecars_120)
        self.assertEqual(report_bare["status"], msc.STATUS_OK)
        self.assertEqual(report_bare["findings"], [])

        # Inverse mutant killer: default revision is OLDER (1.19.5) while canary is NEWER (1.20.3).
        # Dual-labeled namespace (`istio-injection=enabled` + `istio.io/rev=1-20`) must bind to
        # default 1.19 (NOT 1-20 and NOT newest active minor), flagging CRITICAL skew on a 1.20 sidecar.
        ns_revs_inv = msc.extract_namespace_revisions(
            [
                {
                    "metadata": {
                        "name": "prod",
                        "labels": {"istio-injection": "enabled", "istio.io/rev": "1-20"},
                    }
                }
            ]
        )
        cps_default_119 = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(name="istiod", image="docker.io/istio/pilot:1.19.5", rev="default"),
                _istiod_deployment(name="istiod-1-20", image="docker.io/istio/pilot:1.20.3", rev="1-20"),
            ]
        )
        sidecars_inv = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="svc-skewed",
                    namespace="prod",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="",
                )
            ],
            namespace_revs=ns_revs_inv,
        )
        report_inv = msc.analyze_mesh_skew(control_planes=cps_default_119, sidecars=sidecars_inv)
        self.assertEqual(report_inv["status"], msc.STATUS_FINDINGS)
        self.assertEqual(report_inv["findings"][0]["check"], msc.CHECK_CP_OLDER_THAN_SIDECAR)

        # Bare default `istiod` (no `istio.io/rev` label) on OLDER 1.19.5 + canary 1.20.3:
        # kills mutants deleting the `ISTIOD_NAME_PREFIX in by_rev` fallback.
        bare_older_dep = {
            "metadata": {"name": "istiod", "namespace": "istio-system", "labels": {}},
            "spec": {
                "replicas": 2,
                "template": {"spec": {"containers": [{"name": "discovery", "image": "docker.io/istio/pilot:1.19.5"}]}},
            },
        }
        cps_bare_older = msc.extract_control_plane_records(
            deployments=[
                bare_older_dep,
                _istiod_deployment(name="istiod-1-20", image="docker.io/istio/pilot:1.20.3", rev="1-20"),
            ]
        )
        report_bare_older = msc.analyze_mesh_skew(control_planes=cps_bare_older, sidecars=sidecars_inv)
        self.assertEqual(report_bare_older["status"], msc.STATUS_FINDINGS)
        self.assertEqual(report_bare_older["findings"][0]["check"], msc.CHECK_CP_OLDER_THAN_SIDECAR)

        # Unversioned digest-pinned bare `istiod` + older versioned canary 1.19.5:
        # kills mutants deleting `ISTIOD_NAME_PREFIX in unversioned_revs`.
        bare_unversioned_dep = {
            "metadata": {"name": "istiod", "namespace": "istio-system", "labels": {}},
            "spec": {
                "replicas": 2,
                "template": {
                    "spec": {
                        "containers": [{"name": "discovery", "image": "docker.io/istio/pilot@sha256:deadbeef"}]
                    }
                },
            },
        }
        cps_bare_unversioned = msc.extract_control_plane_records(
            deployments=[
                bare_unversioned_dep,
                _istiod_deployment(name="istiod-1-19", image="docker.io/istio/pilot:1.19.5", rev="1-19"),
            ]
        )
        report_bare_unversioned = msc.analyze_mesh_skew(
            control_planes=cps_bare_unversioned, sidecars=sidecars_120
        )
        self.assertEqual(report_bare_unversioned["status"], msc.STATUS_OK)
        self.assertEqual(report_bare_unversioned["findings"], [])

        # Digest-pinned sidecar with non-numeric `rev_label="default"` preserves its image in `version_text`.
        digest_sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="svc-digest",
                    namespace="prod",
                    image="docker.io/istio/proxyv2@sha256:feedface",
                    rev="",
                )
            ],
            namespace_revs=ns_revs,
        )
        self.assertIsNone(digest_sidecars[0].minor)
        self.assertEqual(digest_sidecars[0].rev_label, "default")
        self.assertEqual(digest_sidecars[0].version_text, "proxyv2")

        # Namespace `istio.io/rev` beats conflicting pod label when pod has no annotation.
        cps_two = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(name="istiod-1-19", image="docker.io/istio/pilot:1.19.5", rev="1-19"),
                _istiod_deployment(name="istiod-1-20", image="docker.io/istio/pilot:1.20.3", rev="1-20"),
            ]
        )
        ns_beats_pod = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="svc-ns-wins",
                    namespace="rev-only",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="1-19",
                )
            ],
            namespace_revs=ns_revs,
        )
        self.assertEqual(ns_beats_pod[0].rev_label, "1-20")
        report_ns_wins = msc.analyze_mesh_skew(control_planes=cps_two, sidecars=ns_beats_pod)
        self.assertEqual(report_ns_wins["status"], msc.STATUS_OK)
        self.assertEqual(report_ns_wins["findings"], [])


class CollectAndCliTest(unittest.TestCase):
    def test_every_kubectl_command_is_admitted_by_command_policy(self):
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs) -> msc.Run:
            calls.append(argv)
            if argv[:4] == ["kubectl", "get", "deployments", "-n"]:
                ns = argv[4]
                if ns == "istio-system":
                    return msc.Run(argv, 0, json.dumps({"items": [_istiod_deployment()]}), "", 0.01)
                return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)
            if argv[:4] == ["kubectl", "get", msc.CPR_RESOURCE, "-n"]:
                return msc.Run(
                    argv, 1, "", "error: the server doesn't have a resource type \"controlplanerevisions\"", 0.01
                )
            if argv[:3] == ["kubectl", "get", "--raw"]:
                raw_path = argv[3]
                if raw_path.startswith("/apis/admissionregistration.k8s.io/"):
                    return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)
                if raw_path.startswith("/api/v1/namespaces"):
                    return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)
                if raw_path == "/api/v1/pods?limit=500":
                    return msc.Run(
                        argv,
                        0,
                        json.dumps(
                            {
                                "metadata": {"continue": "page2"},
                                "items": [_sidecar_pod(name="auth-1", namespace="auth", oom_killed=True, restart_count=3)],
                            }
                        ),
                        "",
                        0.01,
                    )
                if raw_path == "/api/v1/pods?limit=500&continue=page2":
                    gw_pod = {
                        "metadata": {
                            "name": "istio-ingressgateway-1",
                            "namespace": "istio-system",
                            "labels": {"istio": "ingressgateway"},
                        },
                        "spec": {
                            "initContainers": [
                                {"name": "istio-proxy", "image": "gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2"}
                            ],
                            "containers": [{"name": "app", "image": "example.invalid/gw:1"}],
                        },
                        "status": {
                            "phase": "Running",
                            "initContainerStatuses": [{"name": "istio-proxy", "restartCount": 0}],
                        },
                    }
                    return msc.Run(argv, 0, json.dumps({"metadata": {}, "items": [gw_pod]}), "", 0.01)
            if argv[:2] == ["kubectl", "logs"]:
                pod = argv[2]
                if pod == "auth-1" and "--previous" in argv:
                    return msc.Run(
                        argv,
                        0,
                        "gRPC config for type.googleapis.com/envoy.config.listener.v3.Listener rejected: "
                        "Didn't find a registered implementation for 'istio_authn'\n",
                        "",
                        0.01,
                    )
                if pod == "istio-ingressgateway-1":
                    return msc.Run(
                        argv, 0, "[2026-10-01] \"GET /login HTTP/1.1\" 503 UH no_healthy_upstream\n", "", 0.01
                    )
                return msc.Run(argv, 0, "", "", 0.01)
            return msc.Run(argv, 1, "", f"unexpected command: {argv}", 0.01)

        report = msc.collect_and_analyze(run=fake_run)
        self.assertEqual(report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(report["unread"], [])
        checks = {f["check"] for f in report["findings"]}
        self.assertEqual(checks, {msc.CHECK_CP_OLDER_THAN_SIDECAR, msc.CHECK_ENVOY_XDS_NACK_LOOP})
        # Every emitted kubectl command must be admitted by command_policy.
        for argv in calls:
            decision = command_policy.evaluate(argv)
            self.assertTrue(decision.allowed, f"command_policy refused {argv}: {decision}")
        # Gateway pod was already read in proxy_logs; it must NOT be fetched twice.
        gw_log_calls = [c for c in calls if c[:2] == ["kubectl", "logs"] and c[2] == "istio-ingressgateway-1"]
        self.assertEqual(len(gw_log_calls), 1)
        self.assertIn("istio-proxy", gw_log_calls[0])

    def test_collect_records_proxy_truncation_on_pods_and_previous_logs(self):
        def fake_run(argv: list[str], **_kwargs) -> msc.Run:
            if argv[:3] == ["kubectl", "get", "--raw"] and argv[3].startswith("/api/v1/pods"):
                return msc.Run(argv, 74, "", "credential proxy output truncated at 50KB", 0.01)
            return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)

        report = msc.collect_and_analyze(run=fake_run, skip_logs=True)
        self.assertEqual(report["status"], msc.STATUS_UNREAD)
        self.assertTrue(any("truncated" in err for err in report["unread"]))

        # Also verify truncation on --previous log read is recorded in unread.
        def fake_prev_truncated(argv: list[str], **_kwargs) -> msc.Run:
            if argv[:4] == ["kubectl", "get", "deployments", "-n"] and argv[4] == "istio-system":
                return msc.Run(argv, 0, json.dumps({"items": [_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4")]}), "", 0.01)
            if argv[:3] == ["kubectl", "get", "--raw"] and argv[3].startswith("/api/v1/pods"):
                return msc.Run(argv, 0, json.dumps({"items": [_sidecar_pod(name="p1", oom_killed=True, restart_count=2)]}), "", 0.01)
            if argv[:2] == ["kubectl", "logs"] and "--previous" in argv:
                return msc.Run(argv, 74, "", "credential proxy output truncated at 50KB", 0.01)
            if argv[:2] == ["kubectl", "logs"]:
                return msc.Run(argv, 0, "", "", 0.01)
            return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)

        prev_report = msc.collect_and_analyze(run=fake_prev_truncated)
        self.assertEqual(prev_report["status"], msc.STATUS_UNREAD)
        self.assertTrue(any("--previous" in err and "truncated" in err for err in prev_report["unread"]))

    def test_collect_skips_logs_for_non_running_and_waiting_pods_and_uses_discovery_container(self):
        log_calls: list[list[str]] = []
        pods = [
            _sidecar_pod(
                name="live-1",
                namespace="prod",
                image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                rev="asm-120-4",
                phase="Running",
                proxy_state={"running": {"startedAt": "2026-11-30T00:00:00Z"}},
            ),
            _sidecar_pod(
                name="creating-in-running",
                namespace="prod",
                image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                rev="asm-120-4",
                phase="Running",
                restart_count=0,
                proxy_state={"waiting": {"reason": "ContainerCreating"}},
            ),
            _sidecar_pod(name="job-succeeded", namespace="batch", image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1", rev="asm-119-5", phase="Succeeded"),
            _sidecar_pod(name="pod-failed", namespace="prod", image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1", rev="asm-119-5", phase="Failed", oom_killed=True, restart_count=9),
            _sidecar_pod(name="pod-pending", namespace="prod", image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4", phase="Pending"),
            {
                "metadata": {"name": "istiod-asm-120-4-pending", "namespace": "istio-system"},
                "spec": {"containers": [{"name": "discovery", "image": "gcr.io/gke-release/asm/pilot:1.20.4-asm.2"}]},
                "status": {"phase": "Pending"},
            },
            {
                "metadata": {"name": "istiod-asm-120-4-live", "namespace": "istio-system"},
                "spec": {
                    "containers": [
                        {"name": "kube-rbac-proxy", "image": "gcr.io/kubebuilder/kube-rbac-proxy:v0.14.0"},
                        {"name": "discovery", "image": "gcr.io/gke-release/asm/pilot:1.20.4-asm.2"},
                    ]
                },
                "status": {
                    "phase": "Running",
                    "containerStatuses": [
                        {"name": "kube-rbac-proxy", "restartCount": 0, "state": {"running": {}}},
                        {"name": "discovery", "restartCount": 0, "state": {"running": {}}},
                    ],
                },
            },
            {
                "metadata": {
                    "name": "istio-ingressgateway-pending",
                    "namespace": "istio-system",
                    "labels": {"istio": "ingressgateway"},
                },
                "spec": {"containers": [{"name": "istio-proxy", "image": "gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2"}]},
                "status": {"phase": "Pending"},
            },
            {
                "metadata": {
                    "name": "istio-ingressgateway-failed",
                    "namespace": "istio-system",
                    "labels": {"istio": "ingressgateway"},
                },
                "spec": {"containers": [{"name": "istio-proxy", "image": "gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2"}]},
                "status": {"phase": "Failed"},
            },
        ]

        def fake_run(argv: list[str], **_kwargs) -> msc.Run:
            if argv[:4] == ["kubectl", "get", "deployments", "-n"] and argv[4] == "istio-system":
                return msc.Run(
                    argv,
                    0,
                    json.dumps({"items": [_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4")]}),
                    "",
                    0.01,
                )
            if argv[:3] == ["kubectl", "get", "--raw"] and argv[3].startswith("/api/v1/pods"):
                return msc.Run(argv, 0, json.dumps({"items": pods}), "", 0.01)
            if argv[:2] == ["kubectl", "logs"]:
                log_calls.append(argv)
                decision = command_policy.evaluate(argv)
                self.assertTrue(decision.allowed, f"command_policy refused {argv}: {decision}")
                return msc.Run(argv, 0, "", "", 0.01)
            return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)

        report = msc.collect_and_analyze(run=fake_run)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["unread"], [])
        self.assertEqual(report["findings"], [])
        logged_pods = [argv[2] for argv in log_calls]
        self.assertEqual(logged_pods, ["live-1", "istiod-asm-120-4-live"])
        self.assertIn("discovery", log_calls[1])

    def test_cli_input_json_and_exit_codes(self):
        bundle = {
            "deployments": [_istiod_deployment()],
            "pods": [_sidecar_pod(oom_killed=True, restart_count=2)],
            "proxy_logs": {
                "payments/auth-gw-7f9b": (
                    "gRPC config for type.googleapis.com/envoy.config.listener.v3.Listener rejected: "
                    "Didn't find a registered implementation for 'istio_authn'\n"
                )
            },
            "gateway_logs": {"istio-system/gw-1": 'response_flag: "UH" no_healthy_upstream\n'},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bundle.json"
            path.write_text(json.dumps(bundle), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = msc.main(["--input-json", str(path), "--format", "json"])
            self.assertEqual(rc, msc.EXIT_FINDINGS)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], msc.STATUS_FINDINGS)

            text_buf = io.StringIO()
            with redirect_stdout(text_buf):
                rc_text = msc.main(["--input-json", str(path), "--format", "text"])
            self.assertEqual(rc_text, msc.EXIT_FINDINGS)
            self.assertIn("control-plane-older-than-sidecar", text_buf.getvalue())
            self.assertIn("envoy-xds-nack-loop", text_buf.getvalue())

    def test_parse_proxy_config_revision_handles_yaml_and_json_annotations(self):
        self.assertEqual(
            msc.parse_proxy_config_revision("discoveryAddress: istiod-asm-119-5.istio-system.svc:15012"),
            "asm-119-5",
        )
        self.assertEqual(
            msc.parse_proxy_config_revision('{"discoveryAddress":"istiod-asm-119-5.istio-system.svc:15012"}'),
            "asm-119-5",
        )
        self.assertEqual(
            msc.parse_proxy_config_revision("{'discoveryAddress': 'istiod-asm-120-4.asm-system.svc:15012'}"),
            "asm-120-4",
        )

    def test_dotted_date_image_tags_do_not_trigger_critical_skew(self):
        cps = msc.extract_control_plane_records(
            deployments=[_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.22.4-asm.1", rev="asm-122-4")]
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="date-tagged",
                    namespace="prod",
                    image="gke.gcr.io/istio-proxy:2024.05.01",
                    rev="custom-rev",
                )
            ]
        )
        self.assertIsNone(sidecars[0].minor)
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

    def test_ecds_ack_error_and_envoy_typed_extension_rejection_counted(self):
        xds = msc.scan_xds_signals(
            proxy_logs={
                "payments/app-1": (
                    "2026-12-01T10:00:00Z warning envoy config gRPC config for "
                    "type.googleapis.com/envoy.config.core.v3.TypedExtensionConfig rejected: "
                    "wasm plugin invalid\n"
                )
            },
            istiod_logs={
                "istio-system/istiod-1": (
                    "2026-12-01T10:00:01Z warn ads ADS:ECDS: ACK ERROR app-1.payments-1 "
                    "Internal:extension config rejected\n"
                )
            },
        )
        self.assertEqual(xds.proxy_nack_count, 1)
        self.assertEqual(xds.istiod_nack_count, 1)
        self.assertEqual(xds.xds_types, ["ECDS"])

    def test_gateway_plural_response_flags_json_detected(self):
        gw = msc.scan_gateway_503_uh(
            {
                "istio-system/gw-1": '{"response_code":503,"response_flags":"UH"}\n',
                "istio-system/gw-2": '{"response_code":503,"response_flags":"UH,UF"}\n',
                "istio-system/gw-3": '{"response_code":200,"response_flags":"-"}\n',
            }
        )
        self.assertEqual(gw.uh_503_count, 2)
        self.assertEqual(gw.affected_pods, ["istio-system/gw-1", "istio-system/gw-2"])

    def test_managed_mesh_proxy_log_istio_authn_without_incluster_istiod_is_critical(self):
        # On managed Cloud Service Mesh, ControlPlaneRevision carries no numeric version and
        # istiod pods do not exist in-cluster; istio_authn in proxy logs is the critical signal.
        cps = msc.extract_control_plane_records(
            deployments=[],
            control_plane_revisions=[
                {
                    "metadata": {"name": "asm-managed", "namespace": "istio-system"},
                    "spec": {"channel": "REGULAR"},
                }
            ],
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="payments-api-1",
                    namespace="payments",
                    image="gcr.io/gke-release/asm/proxyv2:1.21.2-asm.1",
                    rev="asm-managed",
                    oom_killed=True,
                    restart_count=5,
                )
            ]
        )
        xds = msc.scan_xds_signals(
            proxy_logs={
                "payments/payments-api-1": (
                    "2026-12-01T10:00:01Z warning envoy config gRPC config for "
                    "type.googleapis.com/envoy.config.listener.v3.Listener rejected: "
                    "Error adding/updating listener(s): Didn't find a registered "
                    "implementation for 'istio_authn'\n"
                )
            }
        )
        self.assertTrue(xds.istio_authn_seen)
        self.assertEqual(xds.proxy_nack_count, 1)
        self.assertEqual(xds.istiod_nack_count, 0)
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars, xds_nacks=xds)
        self.assertEqual(report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(len(report["findings"]), 1)
        finding = report["findings"][0]
        self.assertEqual(finding["check"], msc.CHECK_ENVOY_XDS_NACK_LOOP)
        self.assertEqual(finding["severity"], msc.SEVERITY_CRITICAL)
        self.assertTrue(finding["evidence"]["istio_authn_seen"])
        self.assertIn("istio_authn", finding["summary"])

        # Without NACK logs, OOMKilled sidecar beside unversioned managed CP still emits an explicit note.
        no_nack_report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertTrue(
            any("OOMKilled alongside an unversioned managed Cloud Service Mesh" in n for n in no_nack_report["notes"])
        )

    def test_namespace_rev_label_fallback_prevents_canary_misbinding(self):
        # Standard revision injection labels the namespace rather than copying istio.io/rev to pods.
        cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-asm-119-5", image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1", rev="asm-119-5"
                ),
                _istiod_deployment(
                    name="istiod-asm-121-1", image="gcr.io/gke-release/asm/pilot:1.21.1-asm.1", rev="asm-121-1"
                ),
            ]
        )
        ns_revs = msc.extract_namespace_revisions(
            [
                {"metadata": {"name": "ns-119", "labels": {"istio.io/rev": "asm-119-5"}}},
                {"metadata": {"name": "ns-121", "labels": {"istio.io/rev": "asm-121-1"}}},
            ]
        )
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="legacy-app",
                    namespace="ns-119",
                    image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1",
                    rev="",
                ),
                _sidecar_pod(
                    name="new-app",
                    namespace="ns-121",
                    image="gcr.io/gke-release/asm/proxyv2:1.21.1-asm.1",
                    rev="",
                ),
            ],
            namespace_revs=ns_revs,
        )
        self.assertEqual(sidecars[0].rev_label, "asm-119-5")
        self.assertEqual(sidecars[1].rev_label, "asm-121-1")
        # Without namespace fallback, legacy-app (1.19) would fall back to 1.21 and trigger 2-minor lag skew.
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

    def test_webhook_fallback_used_only_when_no_deployment_or_cpr_exists(self):
        mwc = [
            {
                "metadata": {
                    "name": "istio-sidecar-injector-asm-119-5",
                    "labels": {"istio.io/rev": "asm-119-5"},
                }
            }
        ]
        # No Deployment / CPR -> webhook is used as fallback and detects 1.19 CP < 1.20 sidecar.
        cps_fallback = msc.extract_control_plane_records(deployments=[], control_plane_revisions=[], mutating_webhooks=mwc)
        sidecars = msc.extract_sidecar_records(
            [_sidecar_pod(image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2", rev="asm-120-4")]
        )
        report = msc.analyze_mesh_skew(control_planes=cps_fallback, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(report["findings"][0]["check"], msc.CHECK_CP_OLDER_THAN_SIDECAR)

        # With authoritative 1.20 Deployment present -> 1.19 webhook is ignored.
        cps_auth = msc.extract_control_plane_records(
            deployments=[_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4")],
            mutating_webhooks=mwc,
        )
        report_auth = msc.analyze_mesh_skew(control_planes=cps_auth, sidecars=sidecars)
        self.assertEqual(report_auth["status"], msc.STATUS_OK)
        self.assertEqual(report_auth["findings"], [])

    def test_sidecar_binding_prefers_proxy_config_rev_over_rev_label(self):
        cps = msc.extract_control_plane_records(
            deployments=[
                _istiod_deployment(
                    name="istiod-asm-119-5", image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1", rev="asm-119-5"
                ),
                _istiod_deployment(
                    name="istiod-asm-120-4", image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4"
                ),
            ]
        )
        # Pod label says asm-120-4, but proxy.istio.io/config discoveryAddress points to 1.19!
        sidecars = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="mismatched-discovery",
                    namespace="payments",
                    image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                    rev="asm-120-4",
                    proxy_config="discoveryAddress: istiod-asm-119-5.istio-system.svc:15012",
                )
            ]
        )
        report = msc.analyze_mesh_skew(control_planes=cps, sidecars=sidecars)
        self.assertEqual(report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(report["findings"][0]["check"], msc.CHECK_CP_OLDER_THAN_SIDECAR)

    def test_context_and_tail_propagated_and_failed_previous_log_is_unread(self):
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs) -> msc.Run:
            calls.append(argv)
            if "--raw" in argv:
                raw_path = argv[argv.index("--raw") + 1]
                if raw_path.startswith("/api/v1/pods"):
                    return msc.Run(
                        argv,
                        0,
                        json.dumps(
                            {
                                "items": [
                                    _sidecar_pod(
                                        name="restarted-1",
                                        namespace="prod",
                                        image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
                                        rev="asm-120-4",
                                        restart_count=2,
                                    )
                                ]
                            }
                        ),
                        "",
                        0.01,
                    )
                return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)
            if "deployments" in argv and "istio-system" in argv:
                return msc.Run(
                    argv,
                    0,
                    json.dumps(
                        {"items": [_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.20.4-asm.2", rev="asm-120-4")]}
                    ),
                    "",
                    0.01,
                )
            if "logs" in argv and "--previous" in argv:
                return msc.Run(argv, 1, "", "Error from server (Forbidden): pods/log denied", 0.01)
            if "logs" in argv:
                return msc.Run(argv, 0, "", "", 0.01)
            return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)

        report = msc.collect_and_analyze(context="gke_proj_us-central1_c1", run=fake_run)
        # Context must be propagated to every kubectl invocation.
        for argv in calls:
            self.assertEqual(argv[:3], ["kubectl", "--context", "gke_proj_us-central1_c1"])
        # --tail=200 must be passed on every kubectl logs call.
        log_calls = [c for c in calls if "logs" in c]
        self.assertGreaterEqual(len(log_calls), 2)
        for lc in log_calls:
            self.assertIn(f"--tail={msc.LOG_TAIL_LINES}", lc)
        # Failed --previous read must surface in unread -> partial-unread (not silently ok).
        self.assertEqual(report["status"], msc.STATUS_UNREAD)
        self.assertTrue(any("--previous" in err and "Forbidden" in err for err in report["unread"]))

    def test_log_sampling_prioritizes_skewed_zero_restart_pods_ahead_of_alphabetical_healthy_pods(self):
        logged_pods: list[str] = []
        healthy_pods = [
            _sidecar_pod(
                name=f"healthy-{i:02d}",
                namespace="aaa-healthy",
                image="gcr.io/gke-release/asm/proxyv2:1.19.5-asm.1",
                rev="asm-119-5",
                restart_count=0,
            )
            for i in range(msc.MAX_SAMPLED_SIDECAR_LOG_PODS + 2)
        ]
        skewed_pod = _sidecar_pod(
            name="skewed-zero-restarts",
            namespace="zzz-payments",
            image="gcr.io/gke-release/asm/proxyv2:1.20.4-asm.2",
            rev="asm-119-5",
            restart_count=0,
            oom_killed=False,
        )

        def fake_run(argv: list[str], **_kwargs) -> msc.Run:
            if argv[:4] == ["kubectl", "get", "deployments", "-n"] and argv[4] == "istio-system":
                return msc.Run(
                    argv,
                    0,
                    json.dumps(
                        {"items": [_istiod_deployment(image="gcr.io/gke-release/asm/pilot:1.19.5-asm.1", rev="asm-119-5")]}
                    ),
                    "",
                    0.01,
                )
            if argv[:3] == ["kubectl", "get", "--raw"] and argv[3].startswith("/api/v1/pods"):
                return msc.Run(argv, 0, json.dumps({"items": [*healthy_pods, skewed_pod]}), "", 0.01)
            if argv[:2] == ["kubectl", "logs"]:
                logged_pods.append(argv[2])
                return msc.Run(argv, 0, "", "", 0.01)
            return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)

        msc.collect_and_analyze(run=fake_run)
        self.assertEqual(len(logged_pods), msc.MAX_SAMPLED_SIDECAR_LOG_PODS)
        self.assertEqual(logged_pods[0], "skewed-zero-restarts")

    def test_fail_closed_read_errors_and_cli_exit_code_2_and_text_preflight_warning(self):
        # Non-NotFound error and invalid JSON on namespaced reads must record unread.
        def fake_bad_reads(argv: list[str], **_kwargs) -> msc.Run:
            if argv[:4] == ["kubectl", "get", "deployments", "-n"] and argv[4] == "istio-system":
                return msc.Run(argv, 1, "", "Error from server (Forbidden): forbidden", 0.01)
            if argv[:4] == ["kubectl", "get", "deployments", "-n"] and argv[4] == "asm-system":
                return msc.Run(argv, 0, "{not-valid-json", "", 0.01)
            if argv[:4] == ["kubectl", "get", msc.CPR_RESOURCE, "-n"] and argv[4] == "istio-system":
                return msc.Run(argv, 0, "", "credential proxy output truncated at 50KB", 0.01)
            return msc.Run(argv, 0, json.dumps({"items": []}), "", 0.01)

        report = msc.collect_and_analyze(run=fake_bad_reads, skip_logs=True)
        self.assertEqual(report["status"], msc.STATUS_UNREAD)
        self.assertTrue(any("Forbidden" in e for e in report["unread"]))
        self.assertTrue(any("invalid JSON" in e for e in report["unread"]))
        self.assertTrue(any("truncated" in e for e in report["unread"]))

        # CLI returns exit code 2 for partial-unread and prints preflight warning in text mode.
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "unread.json"
            path.write_text(json.dumps({"unread": ["pods: paged read failed (rc=1): timeout"]}), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = msc.main(["--input-json", str(path), "--format", "text"])
            self.assertEqual(rc, msc.EXIT_READ_ERROR)
            text = buf.getvalue()
            self.assertIn("preflight warning:", text)
            self.assertIn("Changing release channels is not supported", text)
            self.assertNotIn("unless explicitly migrated via", text)

            ok_path = Path(tmpdir) / "empty.json"
            ok_path.write_text(json.dumps({}), encoding="utf-8")
            ok_buf = io.StringIO()
            with redirect_stdout(ok_buf):
                rc_ok = msc.main(["--input-json", str(ok_path), "--format", "text"])
            self.assertEqual(rc_ok, msc.EXIT_OK)
            self.assertIn("preflight warning:", ok_buf.getvalue())

    def test_proxy_config_bare_istiod_discovery_address_binds_to_default_revision(self):
        self.assertEqual(
            msc.parse_proxy_config_revision('{"discoveryAddress": "istiod.istio-system.svc:15012"}'),
            msc.DEFAULT_REVISION_NAME,
        )
        self.assertEqual(
            msc.parse_proxy_config_revision('{"discoveryAddress": "istiod.asm-system.svc.cluster.local:15012"}'),
            msc.DEFAULT_REVISION_NAME,
        )
        self.assertEqual(
            msc.parse_proxy_config_revision('{"discoveryAddress": "istiod-1-19.istio-system.svc:15012"}'),
            "1-19",
        )
        self.assertEqual(
            msc.parse_proxy_config_revision('{"discoveryAddress": "custom-istiod.istio-system.svc:15012"}'),
            "",
        )

        # Bare istiod upgraded in place to 1.20 alongside canary 1-19 (1.19);
        # namespace is labelled 1-19, but the 1.20 pod pins discoveryAddress to
        # bare istiod. Must bind to bare istiod (1.20) and stay ok.
        bare_120 = {
            "metadata": {"name": "istiod", "namespace": "istio-system", "labels": {}},
            "spec": {
                "replicas": 2,
                "template": {"spec": {"containers": [{"name": "discovery", "image": "docker.io/istio/pilot:1.20.3"}]}},
            },
        }
        cps_ok = msc.extract_control_plane_records(
            deployments=[
                bare_120,
                _istiod_deployment(name="istiod-1-19", image="docker.io/istio/pilot:1.19.5", rev="1-19"),
            ]
        )
        ns_revs_119 = msc.extract_namespace_revisions(
            [{"metadata": {"name": "payments", "labels": {"istio.io/rev": "1-19"}}}]
        )
        sidecars_ok = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="bare-pinned-pod",
                    namespace="payments",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="",
                    proxy_config='{"discoveryAddress": "istiod.istio-system.svc:15012"}',
                )
            ],
            namespace_revs=ns_revs_119,
        )
        self.assertEqual(sidecars_ok[0].proxy_config_rev, msc.DEFAULT_REVISION_NAME)
        report = msc.analyze_mesh_skew(control_planes=cps_ok, sidecars=sidecars_ok)
        self.assertEqual(report["status"], msc.STATUS_OK)
        self.assertEqual(report["findings"], [])

        # Reverse: bare istiod is 1.19 while namespace moved to 1-20 (1.20);
        # a 1.20 sidecar still pinned to bare istiod must report critical skew.
        bare_119 = {
            "metadata": {"name": "istiod", "namespace": "istio-system", "labels": {}},
            "spec": {
                "replicas": 2,
                "template": {"spec": {"containers": [{"name": "discovery", "image": "docker.io/istio/pilot:1.19.5"}]}},
            },
        }
        cps_rev = msc.extract_control_plane_records(
            deployments=[
                bare_119,
                _istiod_deployment(name="istiod-1-20", image="docker.io/istio/pilot:1.20.3", rev="1-20"),
            ]
        )
        ns_revs_120 = msc.extract_namespace_revisions(
            [{"metadata": {"name": "payments", "labels": {"istio.io/rev": "1-20"}}}]
        )
        sidecars_rev = msc.extract_sidecar_records(
            [
                _sidecar_pod(
                    name="bare-pinned-skewed",
                    namespace="payments",
                    image="docker.io/istio/proxyv2:1.20.3",
                    rev="",
                    proxy_config='{"discoveryAddress": "istiod.istio-system.svc:15012"}',
                )
            ],
            namespace_revs=ns_revs_120,
        )
        reverse_report = msc.analyze_mesh_skew(control_planes=cps_rev, sidecars=sidecars_rev)
        self.assertEqual(reverse_report["status"], msc.STATUS_FINDINGS)
        self.assertEqual(
            [f["check"] for f in reverse_report["findings"]],
            [msc.CHECK_CP_OLDER_THAN_SIDECAR],
        )


if __name__ == "__main__":
    unittest.main()
