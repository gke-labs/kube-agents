"""Unit tests for deterministic OKF guard evaluation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import okf_guard  # noqa: E402


class OkfGuardOversizeAndDecoyTest(unittest.TestCase):
    """Pin oversize lockfile exemptions and multi-doc guard evaluation."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_record(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_oversize_lockfile_exemption_boundaries(self) -> None:
        self._write_record(
            "knowledge/decisions/DEC-2026-003-resource-scoped.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-003\n"
            "title: Forbid hostNetwork on checkout\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  resources:\n"
            "    - Deployment/*/checkout\n"
            "guard:\n"
            "  rule: hostNetwork must be absent.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: \"**/*.yaml\"\n"
            "    path: spec.template.spec.hostNetwork\n"
            "    op: absent\n"
            "---\n\nNever enable hostNetwork on checkout.\n",
        )

        out_lock_named = okf_guard.check_changed_files(
            self.root,
            {"clusters/prod/checkout-lock.yaml": None},
            oversize_files={"clusters/prod/checkout-lock.yaml"},
        )
        self.assertEqual(out_lock_named["verdict"], "block")
        self.assertEqual(out_lock_named["findings"][0]["verdict"], "violates")

        out_cluster_pnpm = okf_guard.check_changed_files(
            self.root,
            {"clusters/prod/pnpm-lock.yaml": None},
            oversize_files={"clusters/prod/pnpm-lock.yaml"},
        )
        self.assertEqual(out_cluster_pnpm["verdict"], "block")
        self.assertEqual(out_cluster_pnpm["findings"][0]["verdict"], "violates")

        out_web_pnpm = okf_guard.check_changed_files(
            self.root,
            {
                "web/pnpm-lock.yaml": None,
                "clusters/prod/checkout.yaml": (
                    "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
                    "  template:\n    spec:\n      containers:\n      - name: checkout\n"
                    "        image: checkout:1.0\n"
                ),
            },
            oversize_files={"web/pnpm-lock.yaml"},
        )
        self.assertEqual(out_web_pnpm["verdict"], "ok")
        self.assertEqual(out_web_pnpm["findings"][0]["verdict"], "consistent")

    def test_oversize_lockfile_blocked_when_scope_paths_names_path(self) -> None:
        self._write_record(
            "knowledge/decisions/DEC-2026-004-web-scope.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-004\n"
            "title: Guard web yaml manifests\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - web/**\n"
            "guard:\n"
            "  rule: hostNetwork must be absent.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: \"**/*.yaml\"\n"
            "    path: spec.template.spec.hostNetwork\n"
            "    op: absent\n"
            "---\n\nGuard web manifests.\n",
        )

        out = okf_guard.check_changed_files(
            self.root,
            {"web/pnpm-lock.yaml": None},
            oversize_files={"web/pnpm-lock.yaml"},
        )
        self.assertEqual(out["verdict"], "block")
        self.assertEqual(out["findings"][0]["verdict"], "violates")

    def test_valueless_ops_and_fail_closed_none_parity(self) -> None:
        manifest = (
            "apiVersion: apps/v1\n"
            "kind: Deployment\n"
            "metadata:\n"
            "  name: checkout\n"
            "  namespace: payments\n"
            "spec:\n"
            "  replicas: 0\n"
            "  paused: false\n"
            "  note: \"\"\n"
            "  template:\n"
            "    spec:\n"
            "      containers:\n"
            "      - name: checkout\n"
            "        image: checkout:1.0\n"
        )
        files = {"clusters/prod/checkout.yaml": manifest}

        for op in ("==", "!=", "regex", ">=", ">", "<=", "<"):
            with self.subTest(compare_op=op):
                self.assertFalse(okf_guard.compare_values("None", op, None))
                self.assertFalse(okf_guard.compare_values(3, op, None))
                self.assertFalse(okf_guard.compare_values(None, op, "x"))

        for op in ("==", "!=", "regex"):
            for path_expr in ("$text", "spec.replicas"):
                for extra in ({}, {"value": None}):
                    with self.subTest(eval_op=op, path=path_expr, extra=extra):
                        exp = {"file": "clusters/*/checkout.yaml", "path": path_expr, "op": op, **extra}
                        res = okf_guard.evaluate_guard(exp, files)
                        self.assertEqual(len(res), 1)
                        self.assertFalse(res[0]["ok"])

        self.assertTrue(
            okf_guard.evaluate_guard(
                {"file": "clusters/*/checkout.yaml", "path": "spec.template.spec.hostNetwork", "op": "absent"},
                files,
            )[0]["ok"]
        )
        self.assertTrue(
            okf_guard.evaluate_guard(
                {"file": "clusters/*/checkout.yaml", "path": "$text", "op": "present"},
                files,
            )[0]["ok"]
        )
        for path_expr, expected in (("spec.replicas", 0), ("spec.paused", False), ("spec.note", "")):
            with self.subTest(falsy_path=path_expr, expected=expected):
                exp = {"file": "clusters/*/checkout.yaml", "path": path_expr, "op": "==", "value": expected}
                self.assertEqual(okf_guard.validate_guard_expect(exp), [])
                self.assertTrue(okf_guard.evaluate_guard(exp, files)[0]["ok"])

        self._write_record(
            "knowledge/decisions/DEC-2026-010-null-value.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-010\n"
            "title: Null value on value-requiring op fails validation\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/*/checkout.yaml\n"
            "guard:\n"
            "  rule: replicas must equal something.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/*/checkout.yaml\n"
            "    path: spec.replicas\n"
            "    op: \"==\"\n"
            "    value: null\n"
            "---\n\nInvalid null value.\n",
        )
        records, active_errors = okf_guard.load_okf_records(self.root)
        self.assertEqual(records, [])
        self.assertEqual(len(active_errors), 1)
        self.assertIn("guard.expect needs file, path, op, value", active_errors[0])

    def test_check_changed_files_parses_each_yaml_once_across_multiple_records(self) -> None:
        self._write_record(
            "knowledge/decisions/DEC-2026-020-broad.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-020\n"
            "title: Fleet replicas floor\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/*/apps.yaml\n"
            "  clusters:\n"
            "    - \"*\"\n"
            "guard:\n"
            "  rule: replicas >= 3\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/*/apps.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 3\n"
            "---\n\nKeep replicas >= 3.\n",
        )
        self._write_record(
            "knowledge/decisions/DEC-2026-021-narrow.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-021\n"
            "title: Canary checkout allows 1 replica\n"
            "status: active\n"
            "date: 2026-11-02\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/prod/apps.yaml\n"
            "  resources:\n"
            "    - Deployment/payments/checkout\n"
            "  clusters:\n"
            "    - prod\n"
            "guard:\n"
            "  rule: checkout replicas >= 1\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/*/apps.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 1\n"
            "---\n\nOverride checkout in prod.\n",
        )
        self._write_record(
            "knowledge/decisions/DEC-2026-022-hostnet.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-022\n"
            "title: Forbid hostNetwork\n"
            "status: active\n"
            "date: 2026-11-03\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/*/apps.yaml\n"
            "guard:\n"
            "  rule: hostNetwork must be absent\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/*/apps.yaml\n"
            "    path: spec.template.spec.hostNetwork\n"
            "    op: absent\n"
            "---\n\nNever set hostNetwork.\n",
        )
        multi_doc = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\n  namespace: payments\n"
            "spec:\n  replicas: 1\n  template:\n    spec:\n      containers:\n      - name: app\n        image: app:1\n"
            "---\n"
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: billing\n  namespace: payments\n"
            "spec:\n  replicas: 3\n  template:\n    spec:\n      containers:\n      - name: app\n        image: app:1\n"
        )
        with mock.patch("okf_guard.yaml.safe_load_all", wraps=yaml.safe_load_all) as load_all_spy:
            out = okf_guard.check_changed_files(self.root, {"clusters/prod/apps.yaml": multi_doc})
        self.assertEqual(out["verdict"], "ok")
        self.assertEqual(load_all_spy.call_count, 1)

    def test_precedence_excluded_resource_strips_text_guard_match(self) -> None:
        self._write_record(
            "knowledge/decisions/DEC-2026-030-broad-text.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-030\n"
            "title: Keep legacy token out of prod manifests\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/*/apps.yaml\n"
            "  clusters:\n"
            "    - \"*\"\n"
            "guard:\n"
            "  rule: image tag must match v2\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/*/apps.yaml\n"
            "    path: $text\n"
            "    op: regex\n"
            "    value: \"image: billing:v2\"\n"
            "---\n\nKeep billing on v2.\n",
        )
        self._write_record(
            "knowledge/decisions/DEC-2026-031-narrow-text.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-031\n"
            "title: Checkout exemption in prod\n"
            "status: active\n"
            "date: 2026-11-02\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/prod/apps.yaml\n"
            "  resources:\n"
            "    - Deployment/payments/checkout\n"
            "  clusters:\n"
            "    - prod\n"
            "guard:\n"
            "  rule: checkout may stay on v1\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/*/apps.yaml\n"
            "    path: $text\n"
            "    op: regex\n"
            "    value: \"image: checkout:v1\"\n"
            "---\n\nExempt checkout.\n",
        )
        # Only the excluded checkout doc mentions billing:v2 in an annotation; billing itself is on v1.
        multi_doc = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\n  namespace: payments\n"
            "  annotations:\n    note: \"image: billing:v2\"\n"
            "spec:\n  template:\n    spec:\n      containers:\n      - name: checkout\n        image: checkout:v1\n"
            "---\n"
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: billing\n  namespace: payments\n"
            "spec:\n  template:\n    spec:\n      containers:\n      - name: billing\n        image: billing:v1\n"
        )
        out = okf_guard.check_changed_files(self.root, {"clusters/prod/apps.yaml": multi_doc})
        self.assertEqual(out["verdict"], "block")
        broad = next(f for f in out["findings"] if f["id"] == "DEC-2026-030")
        self.assertEqual(broad["verdict"], "violates")


if __name__ == "__main__":
    unittest.main()
