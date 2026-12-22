"""Tests for the k8s-operator Makefile deploy contract (#526).

    python3 -m unittest discover -s tests -p 'test_*.py'

Stdlib unittest, no pytest, matching the other suites in this directory.

The deploy targets promise two things: they apply the manifests as committed
(no regeneration during install/deploy), and `make deploy` pins the image in a
throwaway copy of config/ rather than rewriting the tracked
config/manager/kustomization.yaml. Both revert silently — re-adding a
`manifests` dependency or simplifying the recipe back to an in-tree
`kustomize edit` fails no build, and the symptom is a dirty working tree
noticed some time later. `make -n` prints the recipe without a cluster, so
assert on that.
"""

import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _run_make import REPO_ROOT, run_make  # noqa: E402

_OPERATOR_DIR = _HERE.parent / "k8s-operator"
_IMAGES_JSON = REPO_ROOT / "images.json"

#: These recipes only print, but the sweep this suite runs inside can be slow.
_MAKE_TIMEOUT_SECONDS = 60

_IMAGE_ENV_VARS = (
    "LITELLM_IMAGE",
    "GITHUB_MINTER_IMAGE",
    "GITHUB_MINTER_REPOSITORY",
    "HINDSIGHT_API_IMAGE",
    "HINDSIGHT_POSTGRES_IMAGE",
)
_DROP_ENV_VARS = (
    *_IMAGE_ENV_VARS,
    "PRETTIER",
    "GOBIN",
    "VERSION",
    "ALLOW_MUTABLE_IMG",
    "MODEL_PROVIDER",
)
_KUSTOMIZE_STUB_VERSION = "stub"
_RELEASE_VERSION = "v1.2.3"
_ENVSUBST_STUB = """#!/usr/bin/env python3
import json
import os
import sys

keys = (
    "LITELLM_IMAGE",
    "HINDSIGHT_API_IMAGE",
    "HINDSIGHT_POSTGRES_IMAGE",
    "GITHUB_MINTER_IMAGE",
)
with open(os.environ["STUB_CAPTURE_FILE"], "w", encoding="utf-8") as fh:
    json.dump({key: os.environ.get(key) for key in keys}, fh)
sys.stdout.write(sys.stdin.read())
"""
_KUBECTL_STUB = "#!/bin/sh\ncat >/dev/null\n"
_KUSTOMIZE_STUB = "#!/bin/sh\necho 'kind: ConfigMap'\n"
_FAILING_JQ_STUB = "#!/bin/sh\nprintf 'jq %s\\n' \"$*\" >> \"$STUB_SPAWN_LOG\"\nexit 127\n"
_WRAPPER_TEMPLATE = (
    "#!/bin/sh\n"
    "printf '{tool} %s\\n' \"$*\" >> \"$STUB_SPAWN_LOG\"\n"
    "exec '{real}' \"$@\"\n"
)
_UNEXPECTED_CALL_TEMPLATE = (
    "#!/bin/sh\n"
    "printf '{tool} %s\\n' \"$*\" >> \"$STUB_SPAWN_LOG\"\n"
    "exit 127\n"
)


def _make_n(target):
    result = run_make(
        ["-n", target, "IMG=example.com/operator:test"],
        timeout=_MAKE_TIMEOUT_SECONDS,
        cwd=_OPERATOR_DIR,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"make -n {target} failed ({result.returncode}):\n{result.stderr}"
        )
    return result.stdout


class DeployContractTest(unittest.TestCase):
    def test_deploy_does_not_rewrite_tracked_kustomization(self):
        recipe = _make_n("deploy")
        # The old recipe was `cd config/manager && kustomize edit set image`,
        # which dirties the tracked kustomization.yaml on every deploy. The
        # temp-copy recipe cds into "$tmp/config/manager" instead, which this
        # assertion deliberately does not match.
        self.assertNotRegex(recipe, r"cd config/manager")
        self.assertIn("mktemp", recipe, "deploy should pin the image in a throwaway copy of config/")

    def test_deploy_does_not_regenerate_manifests(self):
        self.assertNotIn("controller-gen", _make_n("deploy"))

    def test_install_does_not_regenerate_manifests(self):
        recipe = _make_n("install")
        self.assertNotIn("controller-gen", recipe)
        self.assertNotIn("prettier --write", recipe)

    def test_uninstall_does_not_regenerate_manifests(self):
        self.assertNotIn("controller-gen", _make_n("uninstall"))

    def test_dev_rebuild_agent_points_at_a_script_that_exists(self):
        """The helpers moved to the repository root's scripts/dev/, and this
        target ran ./scripts/dev/... relative to k8s-operator/ — a path that
        stopped existing with the move. `make -n` still prints a recipe for a
        missing script, so resolve what it names against the filesystem.
        """
        recipe = _make_n("dev-rebuild-agent")
        script = "scripts/dev/dev_rebuild_agent.sh"
        self.assertIn(script, recipe)
        repo_root = _OPERATOR_DIR.parent
        self.assertTrue(
            (repo_root / script).is_file(),
            f"{script} must resolve from the repository root, not {_OPERATOR_DIR}",
        )
        self.assertFalse(
            (_OPERATOR_DIR / script).exists(),
            "k8s-operator/scripts/ is gone; the recipe must not resolve there",
        )

    def test_images_check_delegates_to_parent_makefile(self):
        """images-check delegates to the root Makefile target; verify that
        `make -n images-check` invokes make -C .. images-check.
        """
        recipe = _make_n("images-check")
        self.assertIn("-C .. images-check", recipe)


def _check_img(img, env=None):
    """Run the real check-img target (no cluster needed) and return the result."""
    return run_make(
        ["-s", "check-img", f"IMG={img}", *(env or [])],
        timeout=_MAKE_TIMEOUT_SECONDS,
        cwd=_OPERATOR_DIR,
    )


class MutableImageGuardTest(unittest.TestCase):
    """`make deploy` refuses a floating tag (#1009).

    A controller deployed from `:latest` is upgraded on its next pod reschedule
    while the ClusterRole applied with it stays put, and the first verb the
    newer controller needs that the older role lacks fails every reconcile.
    The guard is a prerequisite of `deploy`, so a reordered prerequisite or a
    broken `case` pattern would let the floating tag through with no build
    failing; run the target itself, which touches no cluster.
    """

    def test_deploy_depends_on_the_guard(self):
        # `make -n` prints the prerequisites' recipes too, so the guard's
        # refusal text appearing here proves deploy still depends on it.
        self.assertIn("ALLOW_MUTABLE_IMG", _make_n("deploy"))

    def test_floating_and_missing_tags_are_refused(self):
        for img in (
            "example.com/operator:latest",
            "example.com/operator:main",
            "example.com/operator:dev",
            "example.com/operator",
            "registry.example.com:5000/operator",
        ):
            with self.subTest(img=img):
                result = _check_img(img)
                self.assertNotEqual(result.returncode, 0, f"{img} should be refused")
                self.assertIn("#1009", result.stderr)
                self.assertIn("ALLOW_MUTABLE_IMG=1", result.stderr)

    def test_immutable_references_pass(self):
        for img in (
            "example.com/operator:0.1.0",
            "example.com/operator:" + "a" * 40,
            "registry.example.com:5000/operator:abc123",
            "example.com/operator@sha256:" + "a" * 64,
        ):
            with self.subTest(img=img):
                result = _check_img(img)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_override_lets_a_floating_tag_through(self):
        result = _check_img("example.com/operator:latest", ["ALLOW_MUTABLE_IMG=1"])
        self.assertEqual(result.returncode, 0, result.stderr)


def _inventory_entries():
    data = json.loads(_IMAGES_JSON.read_text(encoding="utf-8"))
    return {entry["name"]: entry for entry in data["images"]}


def _write_executable(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _count_spawns(log_path):
    counts = {}
    if not log_path.exists():
        return counts
    for line in log_path.read_text(encoding="utf-8").splitlines():
        tool = line.split(" ", 1)[0]
        counts[tool] = counts.get(tool, 0) + 1
    return counts


def _run_with_stubs(args, extra_env=None, omit_jq=False, wrap_tools=("jq", "go")):
    """Run make in k8s-operator/ with PATH wrappers recording tool spawns and envsubst env."""
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = pathlib.Path(raw_tmp).resolve()
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        localbin = tmp / "localbin"
        localbin.mkdir()
        spawn_log = tmp / "spawns.log"
        capture_file = tmp / "envsubst_env.json"

        kustomize_ver = localbin / f"kustomize-{_KUSTOMIZE_STUB_VERSION}"
        _write_executable(kustomize_ver, _KUSTOMIZE_STUB)
        (localbin / "kustomize").symlink_to(kustomize_ver)
        os.utime(localbin, (0, 0))

        _write_executable(bin_dir / "envsubst", _ENVSUBST_STUB)
        _write_executable(bin_dir / "kubectl", _KUBECTL_STUB)

        for tool in wrap_tools:
            if tool == "jq" and omit_jq:
                _write_executable(bin_dir / tool, _FAILING_JQ_STUB)
                continue
            real = shutil.which(tool)
            if real:
                script = _WRAPPER_TEMPLATE.format(tool=tool, real=real)
            else:
                script = _UNEXPECTED_CALL_TEMPLATE.format(tool=tool)
            _write_executable(bin_dir / tool, script)

        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "LOCALBIN": str(localbin),
            "KUSTOMIZE_VERSION": _KUSTOMIZE_STUB_VERSION,
            "STUB_SPAWN_LOG": str(spawn_log),
            "STUB_CAPTURE_FILE": str(capture_file),
        }
        if extra_env:
            env.update(extra_env)

        result = run_make(
            list(args),
            timeout=_MAKE_TIMEOUT_SECONDS,
            cwd=_OPERATOR_DIR,
            drop_env=_DROP_ENV_VARS,
            extra_env=env,
        )
        captured = (
            json.loads(capture_file.read_text(encoding="utf-8"))
            if capture_file.exists()
            else None
        )
        return result, _count_spawns(spawn_log), captured


class LazyEvalAndExportTest(unittest.TestCase):
    """Image pins, GOBIN, and PRETTIER resolve lazily without eager jq/go spawns."""

    def test_unrelated_targets_spawn_no_jq_or_go(self):
        for target in ("help", "envtest-k8s-version"):
            with self.subTest(target=target):
                result, counts, _ = _run_with_stubs(["-s", target])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(counts, {}, f"{target} spawned unexpected tools: {counts}")

        # Even with GOBIN already set in the environment, make must not re-run `go env`.
        result, counts, _ = _run_with_stubs(
            ["-s", "envtest-k8s-version"],
            extra_env={"GOBIN": "/custom/gobin"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(counts, {}, f"GOBIN env triggered unexpected spawns: {counts}")

    @unittest.skipUnless(shutil.which("jq"), "jq is required to resolve images.json defaults")
    def test_litellm_targets_export_default_and_respect_overrides(self):
        entry = _inventory_entries()["litellm"]
        expected_default = f"{entry['repository']}:{entry['tag']}"

        for target in ("deploy-litellm", "undeploy-litellm"):
            with self.subTest(target=target, mode="default"):
                result, counts, captured = _run_with_stubs([target])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured["LITELLM_IMAGE"], expected_default)
                self.assertIsNone(captured["HINDSIGHT_API_IMAGE"])
                self.assertIsNone(captured["GITHUB_MINTER_IMAGE"])
                self.assertEqual(counts, {"jq": 1})

            with self.subTest(target=target, mode="env"):
                result, counts, captured = _run_with_stubs(
                    [target],
                    extra_env={"LITELLM_IMAGE": "mirror.example/litellm:env"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured["LITELLM_IMAGE"], "mirror.example/litellm:env")
                self.assertEqual(counts, {})

            with self.subTest(target=target, mode="cli"):
                result, counts, captured = _run_with_stubs(
                    [target, "LITELLM_IMAGE=mirror.example/litellm:cli"],
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured["LITELLM_IMAGE"], "mirror.example/litellm:cli")
                self.assertEqual(counts, {})

        with self.subTest(mode="empty-env"):
            result, counts, _ = _run_with_stubs(
                ["deploy-litellm"],
                extra_env={"LITELLM_IMAGE": ""},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LITELLM_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {})

        with self.subTest(mode="empty-cli"):
            result, counts, _ = _run_with_stubs(["deploy-litellm", "LITELLM_IMAGE="])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LITELLM_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {})

        with self.subTest(mode="missing-jq"):
            result, counts, _ = _run_with_stubs(["deploy-litellm"], omit_jq=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LITELLM_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {"jq": 1})

    @unittest.skipUnless(shutil.which("jq"), "jq is required to resolve images.json defaults")
    def test_hindsight_targets_export_both_images_and_respect_overrides(self):
        entries = _inventory_entries()
        expected_api = f"{entries['hindsight-api']['repository']}:{entries['hindsight-api']['tag']}"
        expected_pg = f"{entries['hindsight-postgresql']['repository']}:{entries['hindsight-postgresql']['tag']}"

        for target in ("deploy-hindsight", "undeploy-hindsight"):
            with self.subTest(target=target, mode="default"):
                result, counts, captured = _run_with_stubs([target])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured["HINDSIGHT_API_IMAGE"], expected_api)
                self.assertEqual(captured["HINDSIGHT_POSTGRES_IMAGE"], expected_pg)
                self.assertIsNone(captured["LITELLM_IMAGE"])
                self.assertEqual(counts, {"jq": 2})

            with self.subTest(target=target, mode="partial-env"):
                result, counts, captured = _run_with_stubs(
                    [target],
                    extra_env={"HINDSIGHT_API_IMAGE": "mirror.example/hindsight-api:env"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured["HINDSIGHT_API_IMAGE"], "mirror.example/hindsight-api:env")
                self.assertEqual(captured["HINDSIGHT_POSTGRES_IMAGE"], expected_pg)
                self.assertEqual(counts, {"jq": 1})

            with self.subTest(target=target, mode="cli"):
                result, counts, captured = _run_with_stubs(
                    [
                        target,
                        "HINDSIGHT_API_IMAGE=mirror.example/hindsight-api:cli",
                        "HINDSIGHT_POSTGRES_IMAGE=mirror.example/hindsight-pg:cli",
                    ],
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured["HINDSIGHT_API_IMAGE"], "mirror.example/hindsight-api:cli")
                self.assertEqual(captured["HINDSIGHT_POSTGRES_IMAGE"], "mirror.example/hindsight-pg:cli")
                self.assertEqual(counts, {})

    @unittest.skipUnless(shutil.which("jq"), "jq is required to resolve images.json defaults")
    def test_github_minter_targets_export_default_and_respect_overrides(self):
        repo = _inventory_entries()["github-token-minter"]["repository"]

        with self.subTest(target="check-github-minter-image", mode="default-latest"):
            result, counts, _ = _run_with_stubs(["check-github-minter-image"])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("floating tag ':latest'", result.stderr)
            self.assertEqual(counts, {"jq": 1})

        with self.subTest(target="deploy-github", mode="version"):
            result, counts, captured = _run_with_stubs(
                ["deploy-github", f"VERSION={_RELEASE_VERSION}"],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured["GITHUB_MINTER_IMAGE"], f"{repo}:{_RELEASE_VERSION}")
            self.assertEqual(counts, {"jq": 1})

        with self.subTest(target="deploy-github", mode="env"):
            result, counts, captured = _run_with_stubs(
                ["deploy-github"],
                extra_env={"GITHUB_MINTER_IMAGE": "mirror.example/minter:v2.0.0"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured["GITHUB_MINTER_IMAGE"], "mirror.example/minter:v2.0.0")
            self.assertEqual(counts, {})

        with self.subTest(target="deploy-github", mode="cli"):
            result, counts, captured = _run_with_stubs(
                ["deploy-github", "GITHUB_MINTER_IMAGE=mirror.example/minter:v3.0.0"],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured["GITHUB_MINTER_IMAGE"], "mirror.example/minter:v3.0.0")
            self.assertEqual(counts, {})

        with self.subTest(target="deploy-github", mode="repo-override"):
            result, counts, captured = _run_with_stubs(
                [
                    "deploy-github",
                    "GITHUB_MINTER_REPOSITORY=mirror.example/minter",
                    f"VERSION={_RELEASE_VERSION}",
                ],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured["GITHUB_MINTER_IMAGE"], f"mirror.example/minter:{_RELEASE_VERSION}")
            self.assertEqual(counts, {})

        with self.subTest(target="undeploy-github", mode="default"):
            result, counts, captured = _run_with_stubs(["undeploy-github"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured["GITHUB_MINTER_IMAGE"], f"{repo}:latest")
            self.assertEqual(counts, {"jq": 1})

    def test_prettier_and_gobin_respect_overrides(self):
        with self.subTest(var="PRETTIER", mode="env"):
            result, counts, _ = _run_with_stubs(
                ["-n", "prettier-check"],
                extra_env={"PRETTIER": "/custom/prettier"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("/custom/prettier --check", result.stdout)
            self.assertEqual(counts, {})

        with self.subTest(var="PRETTIER", mode="cli"):
            result, counts, _ = _run_with_stubs(
                ["-n", "PRETTIER=/cli/prettier", "prettier-check"],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("/cli/prettier --check", result.stdout)
            self.assertEqual(counts, {})

        with self.subTest(var="GOBIN", mode="env"):
            with tempfile.TemporaryDirectory() as raw_tmp:
                wrapper_mk = pathlib.Path(raw_tmp) / "print.mk"
                wrapper_mk.write_text(
                    "include Makefile\nprint-gobin:\n\t@echo '$(GOBIN)'\n\t@echo '$(GOBIN)'\n",
                    encoding="utf-8",
                )
                result, counts, _ = _run_with_stubs(
                    ["-s", "-f", str(wrapper_mk), "print-gobin"],
                    extra_env={"GOBIN": "/custom/gobin"},
                )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["/custom/gobin", "/custom/gobin"])
            self.assertEqual(counts, {})

        if shutil.which("go"):
            with self.subTest(var="GOBIN", mode="unset-lazy-memoized"):
                with tempfile.TemporaryDirectory() as raw_tmp:
                    wrapper_mk = pathlib.Path(raw_tmp) / "print.mk"
                    wrapper_mk.write_text(
                        "include Makefile\nprint-gobin:\n\t@echo '$(GOBIN)'\n\t@echo '$(GOBIN)'\n",
                        encoding="utf-8",
                    )
                    result, counts, _ = _run_with_stubs(
                        ["-s", "-f", str(wrapper_mk), "print-gobin"],
                    )
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertEqual(len(lines), 2)
                self.assertTrue(lines[0], "GOBIN should resolve when referenced")
                self.assertEqual(lines[0], lines[1])
                # At most two `go env` calls (`GOBIN`, then `GOPATH`), memoized across both lines.
                self.assertLessEqual(counts.get("go", 0), 2)
                self.assertGreaterEqual(counts.get("go", 0), 1)
                self.assertEqual(counts.get("jq", 0), 0)


if __name__ == "__main__":
    unittest.main()
