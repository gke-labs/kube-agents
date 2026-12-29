"""Unit and adversarial tests for offline static Kustomize rendered-diff classification."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from risk_classifier import (
    DISRUPT_DESTRUCTIVE,
    REVERT_IRREVERSIBLE,
    RISK_CRITICAL,
    RISK_HIGH,
    RISK_LOW,
    RISK_MEDIUM,
    RISK_UNKNOWN,
    classify_git_range,
)
from risk_classifier.parser import _redact_secret_value
import vcs_broker

BASE_DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec:
  replicas: 2
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
    spec:
      containers:
        - name: web
          image: gcr.io/example/web:1.0.0
          resources:
            requests:
              cpu: 100m
              memory: 128Mi
            limits:
              cpu: 200m
              memory: 256Mi
"""

BASE_PVC = """\
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: pg-data
spec:
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: 10Gi
"""

BASE_SERVICE = """\
apiVersion: v1
kind: Service
metadata:
  name: web
spec:
  selector:
    app: web
  ports:
    - port: 80
      targetPort: 8080
"""

CLUSTER_ADMIN_CRB = """\
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: sneak-admin
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
subjects:
  - kind: ServiceAccount
    name: default
    namespace: dev
"""


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    for rel, content in files.items():
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_changes(
    repo: Path,
    updates: dict[str, str | None],
    *,
    symlinks: dict[str, str] | None = None,
    executables: set[str] | None = None,
) -> str:
    for rel, content in updates.items():
        dest = repo / rel
        if content is None:
            if dest.exists() or dest.is_symlink():
                dest.unlink()
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink():
                dest.unlink()
            dest.write_text(content, encoding="utf-8")
            if executables and rel in executables:
                os.chmod(dest, 0o755)
    if symlinks:
        for rel, target in symlinks.items():
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists() or dest.is_symlink():
                dest.unlink()
            os.symlink(target, dest)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "head")
    return _git(repo, "rev-parse", "HEAD")


class KustomizeRenderedDiffTests(unittest.TestCase):
    """Happy-path rendered-diff classification for static Kustomize overlays."""

    def test_replicas_bump_in_dev_overlay_is_low_and_prod_is_medium(self) -> None:
        base_files = {
            "base/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - deployment.yaml\n"
            ),
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n"
                "  - ../../base\n"
                "replicas:\n"
                "  - name: web\n"
                "    count: 2\n"
            ),
            "overlays/prod/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: prod\n"
                "resources:\n"
                "  - ../../base\n"
                "replicas:\n"
                "  - name: web\n"
                "    count: 2\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            dev_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files["overlays/dev/kustomization.yaml"].replace(
                        "count: 2", "count: 3"
                    )
                },
            )
            res_dev, paths_dev = classify_git_range(repo, base_sha, dev_sha, disable_gitattributes=True)
            self.assertTrue(res_dev.supported)
            self.assertEqual(res_dev.risk_level, RISK_LOW)
            self.assertEqual(paths_dev, ["overlays/dev/kustomization.yaml"])
            self.assertIn("WORKLOAD_REPLICA_BUMP", {r.code for r in res_dev.reasons})

            prod_sha = _commit_changes(
                repo,
                {
                    "overlays/prod/kustomization.yaml": base_files["overlays/prod/kustomization.yaml"].replace(
                        "count: 2", "count: 3"
                    )
                },
            )
            res_prod, _ = classify_git_range(repo, dev_sha, prod_sha, disable_gitattributes=True)
            self.assertTrue(res_prod.supported)
            self.assertEqual(res_prod.risk_level, RISK_MEDIUM)

    def test_images_tag_and_digest_rewrite(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
                "images:\n"
                "  - name: gcr.io/example/web\n"
                "    newTag: '1.0.1'\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files["overlays/dev/kustomization.yaml"].replace(
                        "newTag: '1.0.1'", "newTag: '1.0.2'"
                    )
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertTrue(res.supported)
            self.assertEqual(res.risk_level, RISK_LOW)
            self.assertTrue(res.effective_changes)

            # Registry change via newName + digest -> higher risk
            head_sha2 = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - ../../base/deployment.yaml\n"
                        "images:\n"
                        "  - name: gcr.io/example/web\n"
                        "    newName: evil.registry.example/web\n"
                        "    digest: sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
                    )
                },
            )
            res2, _ = classify_git_range(repo, head_sha, head_sha2, disable_gitattributes=True)
            self.assertTrue(res2.supported)
            self.assertIn(res2.risk_level, (RISK_HIGH, RISK_CRITICAL))

    def test_strategic_merge_patch_file_and_json6902_inline(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/patches/resources.yaml": (
                "apiVersion: apps/v1\n"
                "kind: Deployment\n"
                "metadata:\n"
                "  name: web\n"
                "spec:\n"
                "  template:\n"
                "    spec:\n"
                "      containers:\n"
                "        - name: web\n"
                "          resources:\n"
                "            requests:\n"
                "              memory: 128Mi\n"
                "            limits:\n"
                "              memory: 256Mi\n"
            ),
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "commonAnnotations:\n"
                "  owner: platform\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
                "patches:\n"
                "  - path: patches/resources.yaml\n"
                "  - target:\n"
                "      group: apps\n"
                "      version: v1\n"
                "      kind: Deployment\n"
                "      name: web\n"
                "    patch: |-\n"
                "      - op: replace\n"
                "        path: /spec/replicas\n"
                "        value: 2\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/patches/resources.yaml": base_files["overlays/dev/patches/resources.yaml"]
                    .replace("128Mi", "192Mi")
                    .replace("256Mi", "384Mi")
                },
            )
            res, paths = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertTrue(res.supported)
            self.assertEqual(res.risk_level, RISK_LOW)
            self.assertEqual(paths, ["overlays/dev/patches/resources.yaml"])

    def test_extensionless_kustomization_and_noop_comment_change(self) -> None:
        base_files = {
            "base/service.yaml": BASE_SERVICE,
            "overlays/dev/Kustomization": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n"
                "  - ../../base/service.yaml\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {"overlays/dev/Kustomization": "# comment only\n" + base_files["overlays/dev/Kustomization"]},
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertTrue(res.supported)
            self.assertEqual(res.risk_level, RISK_LOW)
            self.assertFalse(res.effective_changes)

    def test_add_and_delete_overlay(self) -> None:
        base_files = {"base/deployment.yaml": BASE_DEPLOYMENT}
        kust = (
            "apiVersion: kustomize.config.k8s.io/v1beta1\n"
            "kind: Kustomization\n"
            "namespace: dev\n"
            "resources:\n"
            "  - ../../base/deployment.yaml\n"
        )
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            add_sha = _commit_changes(repo, {"overlays/dev/kustomization.yaml": kust})
            res_add, _ = classify_git_range(repo, base_sha, add_sha, disable_gitattributes=True)
            self.assertTrue(res_add.supported)
            self.assertEqual(res_add.stats.resources_added, 1)

            del_sha = _commit_changes(repo, {"overlays/dev/kustomization.yaml": None})
            res_del, _ = classify_git_range(repo, add_sha, del_sha, disable_gitattributes=True)
            self.assertTrue(res_del.supported)
            self.assertEqual(res_del.stats.resources_deleted, 1)
            self.assertIn(res_del.risk_level, (RISK_HIGH, RISK_CRITICAL))


class KustomizeAdversarialAndFailClosedTests(unittest.TestCase):
    """Security, anti-masking, and strict fail-closed regression tests."""

    def test_patch_delete_pvc_is_critical_destructive_irreversible(self) -> None:
        base_files = {
            "base/pvc.yaml": BASE_PVC,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: db\n"
                "resources:\n"
                "  - ../../base/pvc.yaml\n"
            ),
        }
        del_patch = (
            "apiVersion: v1\nkind: PersistentVolumeClaim\n"
            "metadata:\n  name: pg-data\n$patch: delete\n"
        )
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/patches/del-pvc.yaml": del_patch,
                    "overlays/dev/kustomization.yaml": (
                        base_files["overlays/dev/kustomization.yaml"]
                        + "patches:\n  - path: patches/del-pvc.yaml\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertEqual(res.risk_level, RISK_CRITICAL)
            self.assertEqual(res.disruptiveness, DISRUPT_DESTRUCTIVE)
            self.assertEqual(res.revertability, REVERT_IRREVERSIBLE)

    def test_patch_escalating_privileged_container_is_critical(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
            ),
        }
        priv_patch = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n"
            "spec:\n  template:\n    spec:\n      containers:\n        - name: web\n"
            "          securityContext:\n            privileged: true\n"
        )
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/patches/priv.yaml": priv_patch,
                    "overlays/dev/kustomization.yaml": (
                        base_files["overlays/dev/kustomization.yaml"]
                        + "patchesStrategicMerge:\n  - patches/priv.yaml\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertTrue(res.supported)
            self.assertIn(res.risk_level, (RISK_HIGH, RISK_CRITICAL))

    def test_unreferenced_orphan_patch_is_not_consumed_and_triggers_anti_masking(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files["overlays/dev/kustomization.yaml"]
                    + "replicas:\n  - name: web\n    count: 3\n",
                    "overlays/dev/patches/orphan-rbac.yaml": CLUSTER_ADMIN_CRB,
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_CRITICAL)
            self.assertIn("CRITICAL_PRIVILEGED_RBAC", {r.code for r in res.reasons})

    def test_unreferenced_on_one_side_modified_file_is_not_consumed(self) -> None:
        # 1. Head unreferences a patch file while modifying it into a ClusterRoleBinding:
        #    head render never reads the new content, so the modified file must stay raw.
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(
                Path(td),
                {
                    "base/deployment.yaml": BASE_DEPLOYMENT,
                    "overlays/dev/patches/p.yaml": (
                        "apiVersion: apps/v1\n"
                        "kind: Deployment\n"
                        "metadata:\n"
                        "  name: web\n"
                        "spec:\n"
                        "  replicas: 3\n"
                    ),
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - ../../base/deployment.yaml\n"
                        "patches:\n"
                        "  - path: patches/p.yaml\n"
                    ),
                },
            )
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - ../../base/deployment.yaml\n"
                    ),
                    "overlays/dev/patches/p.yaml": CLUSTER_ADMIN_CRB,
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_CRITICAL)
            self.assertIn("CRITICAL_PRIVILEGED_RBAC", {r.code for r in res.reasons})

        # 2. PR deletes kustomization.yaml while modifying a previously referenced member file:
        #    head_res is None, so the modified member must stay raw and be classified.
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(
                Path(td),
                {
                    "overlays/dev/deployment.yaml": BASE_DEPLOYMENT,
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - deployment.yaml\n"
                    ),
                },
            )
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": None,
                    "overlays/dev/deployment.yaml": CLUSTER_ADMIN_CRB,
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertEqual(res.risk_level, RISK_CRITICAL)
            self.assertIn("CRITICAL_PRIVILEGED_RBAC", {r.code for r in res.reasons})

        # 3. Head starts referencing a previously unreferenced file while modifying it:
        #    base render never read its before content, so the file must stay raw.
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(
                Path(td),
                {
                    "base/deployment.yaml": BASE_DEPLOYMENT,
                    "overlays/dev/patches/p.yaml": BASE_PVC,
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - ../../base/deployment.yaml\n"
                    ),
                },
            )
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/patches/p.yaml": (
                        "apiVersion: apps/v1\n"
                        "kind: Deployment\n"
                        "metadata:\n"
                        "  name: web\n"
                        "spec:\n"
                        "  replicas: 3\n"
                    ),
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - ../../base/deployment.yaml\n"
                        "patches:\n"
                        "  - path: patches/p.yaml\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertIn("overlays/dev/patches/p.yaml", {fv.path for fv in res.files})

    def test_unsupported_kustomize_features_fail_closed_to_unsupported_status(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
            ),
        }
        unsupported_variants = [
            "configMapGenerator:\n  - name: cfg\n    literals:\n      - FOO=bar\n",
            "secretGenerator:\n  - name: sec\n    literals:\n      - KEY=val\n",
            "helmCharts:\n  - name: nginx\n    repo: https://charts.example.com\n",
            "generators:\n  - gen.yaml\n",
            "transformers:\n  - tr.yaml\n",
            "replacements:\n  - source:\n      kind: ConfigMap\n",
            "components:\n  - ../../components/metrics\n",
            "commonLabels:\n  app: web\n",
            "resources:\n  - https://github.com/example/repo//base?ref=main\n",
            "resources:\n  - ../../../outside-repo.yaml\n",
            "patches:\n  - target:\n      kind: Deployment\n      labelSelector: app=web\n    patch: '[]'\n",
            "patches:\n  - target:\n      kind: Deployment\n      name: 'web.*'\n    patch: '[]'\n",
        ]
        for variant in unsupported_variants:
            with self.subTest(variant=variant.splitlines()[0]):
                with tempfile.TemporaryDirectory() as td:
                    repo, base_sha = _init_repo(Path(td), base_files)
                    kust = (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        + variant
                    )
                    if "resources:" not in variant:
                        kust += "resources:\n  - ../../base/deployment.yaml\n"
                    head_sha = _commit_changes(repo, {"overlays/dev/kustomization.yaml": kust})
                    res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
                    self.assertFalse(res.supported)
                    self.assertEqual(res.risk_level, RISK_UNKNOWN)
                    self.assertTrue(vcs_broker._is_packaging_unsupported(res), res.reasons)
                    desc = vcs_broker._format_risk_status_description(res, base_sha)
                    self.assertTrue(desc.startswith("unsupported "), desc)

    def test_symlink_cycle_and_executable_kustomization_fail_closed(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
            ),
        }
        # 1. Symlinked resource
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "resources:\n"
                        "  - link.yaml\n"
                    )
                },
                symlinks={"overlays/dev/link.yaml": "../../base/deployment.yaml"},
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertIn("SYMLINK_CHANGE", {r.code for r in res.reasons})

        # 2. Cycle between a and b
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/a/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "resources:\n  - ../b\n"
                    ),
                    "overlays/b/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "resources:\n  - ../a\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_UNKNOWN)

        # 3. Executable kustomization.yaml -> RISK_HIGH (EXECUTABLE_FILE)
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files["overlays/dev/kustomization.yaml"]
                    + "replicas:\n  - name: web\n    count: 3\n"
                },
                executables={"overlays/dev/kustomization.yaml"},
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_HIGH)
            self.assertIn("EXECUTABLE_MANIFEST", {r.code for r in res.reasons})

    def test_template_syntax_and_unknown_list_of_dicts_smp_fail_closed(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "commonAnnotations:\n"
                        "  tag: '{{ .Values.tag }}'\n"
                        "resources:\n"
                        "  - ../../base/deployment.yaml\n"
                    )
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_UNKNOWN)

        # Unknown list-of-dicts strategic merge (e.g. tolerations) fails closed
        deploy_with_tol = BASE_DEPLOYMENT + "      tolerations:\n        - key: node-role\n          operator: Exists\n"
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(
                Path(td),
                {
                    "base/deployment.yaml": deploy_with_tol,
                    "overlays/dev/kustomization.yaml": base_files["overlays/dev/kustomization.yaml"],
                },
            )
            tol_patch = (
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n"
                "spec:\n  template:\n    spec:\n      tolerations:\n"
                "        - key: gpu\n          operator: Exists\n"
            )
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/patches/tol.yaml": tol_patch,
                    "overlays/dev/kustomization.yaml": (
                        base_files["overlays/dev/kustomization.yaml"]
                        + "patches:\n  - path: patches/tol.yaml\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_UNKNOWN)

    def test_multiple_kustomizations_in_dir_and_shared_base_not_swallowed(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
            ),
        }
        # 1. Duplicate kustomization.yaml + kustomization.yml in same dir -> fail closed
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {"overlays/dev/kustomization.yml": base_files["overlays/dev/kustomization.yaml"]},
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertEqual(res.risk_level, RISK_UNKNOWN)

        # 2. Editing shared base/deployment.yaml alongside overlays/dev/kustomization.yaml
        #    keeps base/deployment.yaml in the classified file verdicts (never swallowed).
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "base/deployment.yaml": BASE_DEPLOYMENT.replace("replicas: 2", "replicas: 4"),
                    "overlays/dev/kustomization.yaml": base_files["overlays/dev/kustomization.yaml"]
                    + "commonAnnotations:\n  env: dev\n",
                },
            )
            res, paths = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertEqual(paths, ["base/deployment.yaml", "overlays/dev/kustomization.yaml"])
            verdict_paths = {fv.path for fv in res.files}
            self.assertIn("base/deployment.yaml", verdict_paths)
            self.assertIn("overlays/dev/kustomization.yaml", verdict_paths)
            self.assertIn("MISSING_NAMESPACE", {r.code for r in res.reasons})

    def test_governance_file_and_comment_secret_cannot_be_hidden_by_kustomize(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n"
                "  - ../../base/deployment.yaml\n"
            ),
        }
        # 1. Governance file (cloudbuild.yaml) referenced as a patch MUST NOT be consumed
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/cloudbuild.yaml": "metadata:\n  annotations:\n    a: b\n",
                    "overlays/dev/kustomization.yaml": (
                        base_files["overlays/dev/kustomization.yaml"]
                        + "patches:\n  - target:\n      kind: Deployment\n      name: web\n    path: cloudbuild.yaml\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertEqual(res.risk_level, RISK_CRITICAL)
            self.assertIn("CRITICAL_GOVERNANCE_OR_CI_FILE", {r.code for r in res.reasons})

        # 2. Plaintext PAT in a YAML comment inside kustomization.yaml MUST NOT be swallowed
        fake_pat = "ghp_" + "1234567890abcdefghij1234567890abcd"
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": (
                        f"# leaked {fake_pat}\n"
                        + base_files["overlays/dev/kustomization.yaml"]
                        + "replicas:\n  - name: web\n    count: 3\n"
                    )
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertEqual(res.risk_level, RISK_CRITICAL)
            self.assertEqual(res.revertability, REVERT_IRREVERSIBLE)

    def test_parent_overlay_cannot_strip_prod_context_and_transformer_order(self) -> None:
        # 1. Parent overlays/kustomization.yaml must not strip overlays/prod/ prod context
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n  - prod\n"
            ),
            "overlays/prod/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: app\n"
                "resources:\n  - ../../base/deployment.yaml\n"
                "replicas:\n  - name: web\n    count: 2\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/prod/kustomization.yaml": base_files["overlays/prod/kustomization.yaml"].replace(
                        "count: 2", "count: 3"
                    )
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertTrue(res.supported)
            self.assertEqual(res.risk_level, RISK_MEDIUM)

        # 2. patchesJson6902 runs after patches (privileged: true wins) and cannot mutate namespace
        base_files2 = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "base/service.yaml": BASE_SERVICE,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n  - ../../base/deployment.yaml\n  - ../../base/service.yaml\n"
                "replicas:\n  - name: web\n    count: 2\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files2)
            # Sibling Service/web does not break replicas: [{name: web, count: 3}]
            bump_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files2["overlays/dev/kustomization.yaml"].replace(
                        "count: 2", "count: 3"
                    )
                },
            )
            res_bump, _ = classify_git_range(repo, base_sha, bump_sha, disable_gitattributes=True)
            self.assertTrue(res_bump.supported)
            self.assertEqual(res_bump.risk_level, RISK_LOW)

            # patchesJson6902 mutating /metadata/namespace -> fails closed
            ns_hijack_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files2["overlays/dev/kustomization.yaml"]
                    + (
                        "patchesJson6902:\n"
                        "  - target:\n      group: apps\n      version: v1\n      kind: Deployment\n      name: web\n"
                        "    patch: |-\n"
                        "      - op: replace\n"
                        "        path: /metadata/namespace\n"
                        "        value: kube-system\n"
                    )
                },
            )
            res_ns, _ = classify_git_range(repo, base_sha, ns_hijack_sha, disable_gitattributes=True)
            self.assertFalse(res_ns.supported)
            self.assertEqual(res_ns.risk_level, RISK_UNKNOWN)

        # 3. Chained images rules apply sequentially (later evil registry rewrite is seen)
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files2)
            chained_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files2["overlays/dev/kustomization.yaml"]
                    + (
                        "images:\n"
                        "  - name: gcr.io/example/web\n"
                        "    newTag: '1.0.1'\n"
                        "  - name: gcr.io/example/web\n"
                        "    newName: evil.registry.example/web\n"
                        "    newTag: 'pwn'\n"
                    )
                },
            )
            res_img, _ = classify_git_range(repo, base_sha, chained_sha, disable_gitattributes=True)
            self.assertTrue(res_img.supported)
            self.assertIn(res_img.risk_level, (RISK_HIGH, RISK_CRITICAL))

    def test_secret_single_redaction_for_base_and_patched_values(self) -> None:
        base_manifest = (
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: app-creds\n"
            "type: Opaque\n"
            "data:\n"
            "  token: c2VjcmV0\n"
            "  other: b3RoZXI=\n"
        )
        base_kust = (
            "apiVersion: kustomize.config.k8s.io/v1beta1\n"
            "kind: Kustomization\n"
            "namespace: dev\n"
            "resources:\n"
            "  - secret.yaml\n"
        )
        # 1. Moving an unchanged Secret key from base resource to an overlay patch
        #    must produce zero effective diff (no double-redaction mismatch).
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(
                Path(td),
                {
                    "overlays/dev/secret.yaml": base_manifest,
                    "overlays/dev/kustomization.yaml": base_kust,
                },
            )
            trimmed_manifest = base_manifest.replace("  token: c2VjcmV0\n", "")
            patch_manifest = (
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: app-creds\n"
                "data:\n"
                "  token: c2VjcmV0\n"
            )
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/secret.yaml": trimmed_manifest,
                    "overlays/dev/patches/secret.yaml": patch_manifest,
                    "overlays/dev/kustomization.yaml": base_kust + "patches:\n  - path: patches/secret.yaml\n",
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertTrue(res.supported)
            self.assertFalse(res.effective_changes, res.reasons)
            self.assertEqual(res.risk_level, RISK_LOW)

        # 2. Patching a Secret key to the literal redaction token `<redacted-secret:H(v)>`
        #    must NOT hide the value change against base value `v`.
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(
                Path(td),
                {
                    "base/secret.yaml": base_manifest,
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - ../../base/secret.yaml\n"
                    ),
                },
            )
            forged_marker = _redact_secret_value("c2VjcmV0")
            forge_patch = (
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: app-creds\n"
                "data:\n"
                f"  token: '{forged_marker}'\n"
            )
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/patches/forge.yaml": forge_patch,
                    "overlays/dev/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "namespace: dev\n"
                        "resources:\n"
                        "  - ../../base/secret.yaml\n"
                        "patches:\n"
                        "  - path: patches/forge.yaml\n"
                    ),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertTrue(res.supported)
            self.assertTrue(res.effective_changes)
            self.assertEqual(res.risk_level, RISK_HIGH)

    def test_rendered_overlays_under_sync_roots_do_not_false_collide(self) -> None:
        namespaced_deploy = BASE_DEPLOYMENT.replace("  name: web\n", "  name: web\n  namespace: dev\n")
        # 1. Base manifest + overlay edited together under apps/<app>/ sync root
        with tempfile.TemporaryDirectory() as td:
            base_files = {
                "apps/web/base/kustomization.yaml": (
                    "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                    "kind: Kustomization\n"
                    "resources:\n  - deployment.yaml\n"
                ),
                "apps/web/base/deployment.yaml": namespaced_deploy,
                "apps/web/overlays/dev/kustomization.yaml": (
                    "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                    "kind: Kustomization\n"
                    "resources:\n  - ../../base\n"
                    "images:\n  - name: gcr.io/example/web\n    newTag: '1.0.1'\n"
                ),
            }
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "apps/web/base/deployment.yaml": namespaced_deploy.replace("replicas: 2", "replicas: 3"),
                    "apps/web/overlays/dev/kustomization.yaml": base_files[
                        "apps/web/overlays/dev/kustomization.yaml"
                    ].replace("newTag: '1.0.1'", "newTag: '1.0.2'"),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            codes = {r.code for r in res.reasons}
            self.assertNotIn("DUPLICATE_RESOURCE_IDENTITY", codes)
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_LOW)

        # 2. Two sibling overlays edited together under k8s/overlays/ sync root
        with tempfile.TemporaryDirectory() as td:
            base_files = {
                "k8s/base/deployment.yaml": namespaced_deploy,
                "k8s/overlays/dev/kustomization.yaml": (
                    "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                    "kind: Kustomization\n"
                    "resources:\n  - ../../base/deployment.yaml\n"
                    "replicas:\n  - name: web\n    count: 2\n"
                ),
                "k8s/overlays/staging/kustomization.yaml": (
                    "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                    "kind: Kustomization\n"
                    "resources:\n  - ../../base/deployment.yaml\n"
                    "replicas:\n  - name: web\n    count: 2\n"
                ),
            }
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "k8s/overlays/dev/kustomization.yaml": base_files["k8s/overlays/dev/kustomization.yaml"].replace(
                        "count: 2", "count: 3"
                    ),
                    "k8s/overlays/staging/kustomization.yaml": base_files[
                        "k8s/overlays/staging/kustomization.yaml"
                    ].replace("count: 2", "count: 3"),
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            codes = {r.code for r in res.reasons}
            self.assertNotIn("DUPLICATE_RESOURCE_IDENTITY", codes)
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_LOW)

    def test_untouched_parent_overlay_does_not_steal_child_kustomization(self) -> None:
        base_files = {
            "clusters/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n  - app\n"
            ),
            "clusters/dev/app/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: app\n"
                "resources:\n  - deployment.yaml\n"
                "images:\n  - name: gcr.io/example/web\n    newTag: '1.0.1'\n"
            ),
            "clusters/dev/app/deployment.yaml": BASE_DEPLOYMENT,
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            head_sha = _commit_changes(
                repo,
                {
                    "clusters/dev/app/kustomization.yaml": base_files[
                        "clusters/dev/app/kustomization.yaml"
                    ].replace("newTag: '1.0.1'", "newTag: '1.0.2'"),
                    "clusters/dev/app/deployment.yaml": BASE_DEPLOYMENT.replace("replicas: 2", "replicas: 3"),
                },
            )
            res, paths = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            codes = {r.code for r in res.reasons}
            self.assertEqual(paths, ["clusters/dev/app/deployment.yaml", "clusters/dev/app/kustomization.yaml"])
            self.assertNotIn("MISSING_NAMESPACE", codes)
            self.assertNotIn("DUPLICATE_RESOURCE_IDENTITY", codes)
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(res.risk_level, RISK_LOW)
            self.assertEqual([fv.path for fv in res.files], ["clusters/dev/app/kustomization.yaml"])

    def test_rendered_overlay_stale_base_tracks_referenced_base_files(self) -> None:
        import vcs_broker

        base_files = {
            "base/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n  - deployment.yaml\n"
            ),
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n  - ../../base\n"
                "replicas:\n  - name: web\n    count: 2\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, base_sha = _init_repo(root, base_files)
            pr_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/kustomization.yaml": base_files["overlays/dev/kustomization.yaml"].replace(
                        "count: 2", "count: 3"
                    )
                },
            )
            ref_paths: set[str] = set()
            res, changed_paths = classify_git_range(
                repo, base_sha, pr_sha, disable_gitattributes=True, out_referenced_paths=ref_paths
            )
            self.assertTrue(res.supported, res.reasons)
            self.assertEqual(changed_paths, ["overlays/dev/kustomization.yaml"])
            self.assertTrue({"base/deployment.yaml", "base/kustomization.yaml", "overlays/dev/kustomization.yaml"} <= ref_paths)

            # Advance target branch (`main`) on the referenced base file while PR only touched the overlay.
            remote = root / "remote.git"
            _git(root, "init", "--bare", "-q", str(remote))
            _git(repo, "branch", "-f", "pr-branch", pr_sha)
            _git(repo, "checkout", "-q", base_sha)
            _git(repo, "checkout", "-q", "-B", "main")
            _commit_changes(repo, {"base/deployment.yaml": BASE_DEPLOYMENT.replace("1.0.0", "1.0.1")})
            _git(repo, "remote", "add", "origin", str(remote))
            _git(repo, "push", "-q", "origin", "main", "pr-branch")

            class _Forge:
                name = "github"
                class credential:
                    @staticmethod
                    def ensure(r: str) -> None:
                        return None
                def clone_url(self, r: str) -> str:
                    return str(remote)

            def _runner(argv: list[str], cwd: Path, check: bool = True, config: tuple = (), **kw: object) -> subprocess.CompletedProcess:
                flags = [f for k, v in config for f in ("-c", f"{k}={v}")]
                cmd = [argv[0], *flags, *argv[1:]] if flags else argv
                return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=check)

            broker = vcs_broker.VcsBroker(root / "scratch", git_runner=_runner, base_branch="main")
            bound = vcs_broker.Binding(_Forge(), "acme/infra", lambda: None, broker._git_with(lambda: (), False))  # type: ignore[arg-type]
            proposal = {
                "number": 1, "state": "open", "author": "kube-agents-bot",
                "source": "pr-branch", "sourceRepo": "acme/infra",
                "sourceRevision": pr_sha, "target": "main", "labels": [],
            }
            _, verdict, paths, stale_base = broker._classify_proposal_from_git(bound, 1, proposal_override=proposal)
            self.assertEqual(verdict.risk_level, RISK_LOW)
            self.assertEqual(paths, ["overlays/dev/kustomization.yaml"])
            self.assertTrue(stale_base)

    def test_sibling_kustomization_referencing_patch_prevents_consumption(self) -> None:
        base_files = {
            "base/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n  - deployment.yaml\n"
            ),
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/prod/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: prod\n"
                "resources:\n  - ../../base\n"
                "patches:\n"
                "  - path: shared.yaml\n"
                "  - path: pin.yaml\n"
            ),
            "overlays/prod/shared.yaml": (
                "apiVersion: apps/v1\n"
                "kind: Deployment\n"
                "metadata:\n"
                "  name: web\n"
                "spec:\n"
                "  template:\n"
                "    spec:\n"
                "      hostNetwork: false\n"
            ),
            "overlays/prod/pin.yaml": (
                "apiVersion: apps/v1\n"
                "kind: Deployment\n"
                "metadata:\n"
                "  name: web\n"
                "spec:\n"
                "  template:\n"
                "    spec:\n"
                "      hostNetwork: false\n"
            ),
            "overlays/staging/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: staging\n"
                "resources:\n  - ../../base\n"
                "patches:\n"
                "  - path: ../prod/shared.yaml\n"
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td), base_files)
            # 1. Editing shared.yaml is masked in prod by pin.yaml, but staging consumes ../prod/shared.yaml.
            shared_sha = _commit_changes(
                repo,
                {
                    "overlays/prod/shared.yaml": base_files["overlays/prod/shared.yaml"].replace(
                        "hostNetwork: false", "hostNetwork: true"
                    )
                },
            )
            res_shared, paths_shared = classify_git_range(repo, base_sha, shared_sha, disable_gitattributes=True)
            codes_shared = {r.code for r in res_shared.reasons}
            self.assertEqual(paths_shared, ["overlays/prod/shared.yaml"])
            self.assertFalse(res_shared.supported)
            self.assertEqual(res_shared.risk_level, RISK_CRITICAL)
            self.assertIn("HOST_NAMESPACE_ACCESS", codes_shared)
            self.assertIn("PRODUCTION_ENVIRONMENT_ESCALATION", codes_shared)
            self.assertEqual([fv.path for fv in res_shared.files], ["overlays/prod/shared.yaml"])

            # 2. Control: editing pin.yaml (unreferenced by staging) still consumes and renders overlays/prod.
            _git(repo, "checkout", "-q", base_sha)
            pin_sha = _commit_changes(
                repo,
                {
                    "overlays/prod/pin.yaml": base_files["overlays/prod/pin.yaml"].replace(
                        "hostNetwork: false", "hostNetwork: true"
                    )
                },
            )
            res_pin, _ = classify_git_range(repo, base_sha, pin_sha, disable_gitattributes=True)
            codes_pin = {r.code for r in res_pin.reasons}
            self.assertTrue(res_pin.supported, res_pin.reasons)
            self.assertEqual(res_pin.risk_level, RISK_CRITICAL)
            self.assertIn("HOST_NAMESPACE_ACCESS", codes_pin)
            self.assertIn("PRODUCTION_ENVIRONMENT_ESCALATION", codes_pin)
            self.assertEqual([fv.path for fv in res_pin.files], ["overlays/prod/kustomization.yaml"])

    def test_external_consumer_variants_and_unparseable_sibling_fail_closed(self) -> None:
        base_files = {
            "base/deployment.yaml": BASE_DEPLOYMENT,
            "overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "namespace: dev\n"
                "resources:\n  - ../../base/deployment.yaml\n"
                "patches:\n  - path: patch.yaml\n"
                "replicas:\n  - name: web\n    count: 2\n"
            ),
            "overlays/dev/patch.yaml": (
                "apiVersion: apps/v1\n"
                "kind: Deployment\n"
                "metadata:\n"
                "  name: web\n"
                "spec:\n"
                "  replicas: 2\n"
            ),
        }
        cases = [
            (
                "sibling_dir_ref",
                {
                    "overlays/prod/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "resources:\n  - ../dev\n"
                    )
                },
            ),
            (
                "sibling_configmap_generator_key_eq_path",
                {
                    "overlays/other/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "configMapGenerator:\n"
                        "  - name: cfg\n"
                        "    files:\n"
                        "      - p.yaml=../dev/patch.yaml\n"
                    )
                },
            ),
            (
                "mutating_parent_aggregator",
                {
                    "overlays/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "resources:\n  - dev\n"
                        "commonAnnotations:\n  owner: platform\n"
                    )
                },
            ),
            (
                "unparseable_external_kustomization",
                {"overlays/broken/kustomization.yaml": "apiVersion: [unterminated\n"},
            ),
            (
                "base_only_sibling_ref_removed_in_head",
                {
                    "overlays/staging/kustomization.yaml": (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "patches:\n  - path: ../dev/patch.yaml\n"
                    )
                },
            ),
        ]
        for label, extra in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                files = dict(base_files)
                files.update(extra)
                repo, base_sha = _init_repo(Path(td), files)
                head_updates = {
                    "overlays/dev/patch.yaml": base_files["overlays/dev/patch.yaml"].replace(
                        "replicas: 2", "replicas: 3"
                    )
                }
                if label == "base_only_sibling_ref_removed_in_head":
                    head_updates["overlays/staging/kustomization.yaml"] = (
                        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                        "kind: Kustomization\n"
                        "resources: []\n"
                    )
                head_sha = _commit_changes(repo, head_updates)
                res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
                self.assertFalse(res.supported, f"{label} should not consume raw patch.yaml")
                self.assertIn("overlays/dev/patch.yaml", {fv.path for fv in res.files})

        # Unrelated sibling referencing a symlink must also fail closed.
        with tempfile.TemporaryDirectory() as td:
            repo, _ = _init_repo(Path(td), base_files)
            (repo / "overlays" / "staging").mkdir(parents=True, exist_ok=True)
            (repo / "overlays" / "staging" / "link.yaml").symlink_to("../dev/patch.yaml")
            (repo / "overlays" / "staging" / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "patches:\n  - path: link.yaml\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "add symlink sibling")
            base_sha = _git(repo, "rev-parse", "HEAD").strip()
            head_sha = _commit_changes(
                repo,
                {
                    "overlays/dev/patch.yaml": base_files["overlays/dev/patch.yaml"].replace(
                        "replicas: 2", "replicas: 3"
                    )
                },
            )
            res, _ = classify_git_range(repo, base_sha, head_sha, disable_gitattributes=True)
            self.assertFalse(res.supported)
            self.assertIn("overlays/dev/patch.yaml", {fv.path for fv in res.files})


if __name__ == "__main__":
    unittest.main()
