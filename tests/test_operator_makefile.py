"""Tests for the k8s-operator Makefile deploy contract and lazy variables (#526).

    python3 -m unittest discover -s tests -p 'test_*.py'

Stdlib unittest, no pytest, matching the other suites in this directory.

Covers three contracts in k8s-operator/Makefile:
- Deploy targets apply manifests as committed (`make -n` checks that install,
  deploy, and undeploy do not regenerate manifests and that `make deploy` pins
  the image in a throwaway copy of config/).
- `check-img` refuses floating or missing tags unless `ALLOW_MUTABLE_IMG=1`.
- Image pins, `GOBIN`, `PRETTIER`, and `LOCALBIN` resolve lazily and memoize
  without spawning `jq`, `go`, `pwd`, or a `prettier` lookup shell on unrelated
  targets, while preserving overrides (`env`, `CLI`, and `origin == file`) and
  literal `#`/`$` characters (verified via `make -n` and stubbed recipes).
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

#: Dry-run and stubbed recipe runs are fast, but the sweep this suite runs inside can be slow.
_MAKE_TIMEOUT_SECONDS = 60

_UTF8 = "utf-8"

_ENV_PATH = "PATH"
_ENV_LOCALBIN = "LOCALBIN"
_ENV_KUSTOMIZE = "KUSTOMIZE"
_ENV_KUSTOMIZE_VERSION = "KUSTOMIZE_VERSION"
_ENV_IMAGES_JSON = "IMAGES_JSON"
_ENV_PRETTIER = "PRETTIER"
_ENV_GOBIN = "GOBIN"
_ENV_VERSION = "VERSION"
_ENV_ALLOW_MUTABLE_IMG = "ALLOW_MUTABLE_IMG"
_ENV_MODEL_PROVIDER = "MODEL_PROVIDER"
_ENV_LITELLM_IMAGE = "LITELLM_IMAGE"
_ENV_GITHUB_MINTER_IMAGE = "GITHUB_MINTER_IMAGE"
_ENV_GITHUB_MINTER_REPOSITORY = "GITHUB_MINTER_REPOSITORY"
_ENV_HINDSIGHT_API_IMAGE = "HINDSIGHT_API_IMAGE"
_ENV_HINDSIGHT_POSTGRES_IMAGE = "HINDSIGHT_POSTGRES_IMAGE"

_STUB_SPAWN_LOG_ENV = "STUB_SPAWN_LOG"
_STUB_CAPTURE_FILE_ENV = "STUB_CAPTURE_FILE"
_STUB_GOBIN_ENV = "STUB_GOBIN"
_STUB_GOPATH_ENV = "STUB_GOPATH"

_IMAGE_ENV_VARS = (
    _ENV_LITELLM_IMAGE,
    _ENV_GITHUB_MINTER_IMAGE,
    _ENV_GITHUB_MINTER_REPOSITORY,
    _ENV_HINDSIGHT_API_IMAGE,
    _ENV_HINDSIGHT_POSTGRES_IMAGE,
)
_DROP_ENV_VARS = (
    *_IMAGE_ENV_VARS,
    _ENV_KUSTOMIZE,
    _ENV_IMAGES_JSON,
    _ENV_LOCALBIN,
    _ENV_PRETTIER,
    _ENV_GOBIN,
    _ENV_VERSION,
    _ENV_ALLOW_MUTABLE_IMG,
    _ENV_MODEL_PROVIDER,
)

_TOOL_JQ = "jq"
_TOOL_GO = "go"
_TOOL_PWD = "pwd"
_TOOL_BASH = "bash"
_TOOL_MAKE = "make"
_TOOL_ENVSUBST = "envsubst"
_TOOL_KUBECTL = "kubectl"
_TOOL_KUSTOMIZE = "kustomize"
_TOOL_PRETTIER = "prettier"
_DEFAULT_WRAP_TOOLS = (_TOOL_JQ, _TOOL_GO, _TOOL_PWD)
_DRY_RUN_WRAP_TOOLS = (_TOOL_JQ, _TOOL_GO, _TOOL_PWD, _TOOL_BASH)

_STUB_BIN_DIR_NAME = "bin"
_STUB_HASH_BIN_DIR_NAME = "bin#test"
_STUB_HASH_INVENTORY_DIR_NAME = "inv#dir"
_STUB_LOCALBIN_DIR_NAME = "localbin"
_STUB_SPAWN_LOG_NAME = "spawns.log"
_STUB_CAPTURE_FILE_NAME = "envsubst_env.json"
_STUB_WRAPPER_MK_NAME = "print.mk"
_STUB_IMAGES_JSON_NAME = "images.json"
_KUSTOMIZE_STUB_VERSION = "stub"
_RELEASE_VERSION = "v1.2.3"

_INVENTORY_IMAGES_KEY = "images"
_INVENTORY_NAME_KEY = "name"
_INVENTORY_REPO_KEY = "repository"
_INVENTORY_TAG_KEY = "tag"

_MAKE_SILENT_FLAG = "-s"
_MAKE_DRY_RUN_FLAG = "-n"
_MAKE_FILE_FLAG = "-f"

_TARGET_HELP = "help"
_TARGET_ENVTEST_K8S_VERSION = "envtest-k8s-version"
_UNRELATED_TARGETS = (_TARGET_HELP, _TARGET_ENVTEST_K8S_VERSION)
_TARGET_DEPLOY_LITELLM = "deploy-litellm"
_TARGET_UNDEPLOY_LITELLM = "undeploy-litellm"
_TARGET_DEPLOY_HINDSIGHT = "deploy-hindsight"
_TARGET_UNDEPLOY_HINDSIGHT = "undeploy-hindsight"
_TARGET_CHECK_GITHUB_MINTER = "check-github-minter-image"
_TARGET_DEPLOY_GITHUB = "deploy-github"
_TARGET_UNDEPLOY_GITHUB = "undeploy-github"
_TARGET_PRETTIER_CHECK = "prettier-check"
_TARGET_PRINT_VAR = "print-var"

_WRAPPER_PRINT_VAR_TEMPLATE = (
    "include Makefile\n"
    f"{_TARGET_PRINT_VAR}:\n"
    "\t@printf '%s\\n' '$({var})'\n"
    "\t@printf '%s\\n' '$({var})'\n"
)
_WRAPPER_FILE_OVERRIDE_TEMPLATE = "{var} = {value}\ninclude Makefile\n"

_ENVSUBST_STUB = f"""#!/usr/bin/env python3
import json
import os
import sys

keys = (
    "{_ENV_LITELLM_IMAGE}",
    "{_ENV_HINDSIGHT_API_IMAGE}",
    "{_ENV_HINDSIGHT_POSTGRES_IMAGE}",
    "{_ENV_GITHUB_MINTER_IMAGE}",
)
with open(os.environ["{_STUB_CAPTURE_FILE_ENV}"], "w", encoding="{_UTF8}") as fh:
    json.dump({{key: os.environ.get(key) for key in keys}}, fh)
sys.stdout.write(sys.stdin.read())
"""
_KUBECTL_STUB = "#!/bin/sh\ncat >/dev/null\n"
_KUSTOMIZE_STUB = "#!/bin/sh\necho 'kind: ConfigMap'\n"
_FAILING_JQ_STUB = (
    "#!/bin/sh\n"
    f'printf \'{_TOOL_JQ} %s\\n\' "$*" >> "${_STUB_SPAWN_LOG_ENV}"\n'
    "exit 127\n"
)
_GO_STUB = (
    "#!/bin/sh\n"
    f'printf \'{_TOOL_GO} %s\\n\' "$*" >> "${_STUB_SPAWN_LOG_ENV}"\n'
    'if [ "$1" = "env" ]; then\n'
    '  case "$2" in\n'
    f'    {_ENV_GOBIN}) printf \'%s\\n\' "${_STUB_GOBIN_ENV}" ;;\n'
    f'    GOPATH) printf \'%s\\n\' "${_STUB_GOPATH_ENV}" ;;\n'
    "    *) exit 1 ;;\n"
    "  esac\n"
    "  exit 0\n"
    "fi\n"
    "exit 1\n"
)
_PRETTIER_STUB = (
    "#!/bin/sh\n"
    f'printf \'{_TOOL_PRETTIER} %s\\n\' "$*" >> "${_STUB_SPAWN_LOG_ENV}"\n'
    'printf \'PRETTIER_STUB:%s\\n\' "$*"\n'
)
_WRAPPER_TEMPLATE = (
    "#!/bin/sh\n"
    f'printf \'{{tool}} %s\\n\' "$*" >> "${_STUB_SPAWN_LOG_ENV}"\n'
    'exec \'{real}\' "$@"\n'
)
_UNEXPECTED_CALL_TEMPLATE = (
    "#!/bin/sh\n"
    f'printf \'{{tool}} %s\\n\' "$*" >> "${_STUB_SPAWN_LOG_ENV}"\n'
    "exit 127\n"
)

_SPECIAL_CHARS_LITELLM_REPO = "reg.example/a#b/$(error BOOM)/litellm"
_SPECIAL_CHARS_LITELLM_TAG = "v1#$(shell echo PWNED)"
_SPECIAL_CHARS_HINDSIGHT_API_REPO = "reg.example/h#1/$(error BOOM)/api"
_SPECIAL_CHARS_HINDSIGHT_API_TAG = "v2#$(shell echo PWNED)"
_SPECIAL_CHARS_HINDSIGHT_PG_REPO = "reg.example/h#2/$(error BOOM)/pg"
_SPECIAL_CHARS_HINDSIGHT_PG_TAG = "v3#$(shell echo PWNED)"
_SPECIAL_CHARS_MINTER_REPO = "reg.example/m#1/$(error BOOM)/$(shell echo PWNED)/minter"
_SPECIAL_CHARS_GOBIN = "/tmp/a#b/$(error BOOM)/$(shell echo PWNED)/bin"
_SPECIAL_CHARS_GOPATH = "/tmp/gp#b/$(error BOOM)/$(shell echo PWNED)"

_SPECIAL_CHARS_INVENTORY = json.dumps(
    {
        _INVENTORY_IMAGES_KEY: [
            {
                _INVENTORY_NAME_KEY: "litellm",
                _INVENTORY_REPO_KEY: _SPECIAL_CHARS_LITELLM_REPO,
                _INVENTORY_TAG_KEY: _SPECIAL_CHARS_LITELLM_TAG,
            },
            {
                _INVENTORY_NAME_KEY: "hindsight-api",
                _INVENTORY_REPO_KEY: _SPECIAL_CHARS_HINDSIGHT_API_REPO,
                _INVENTORY_TAG_KEY: _SPECIAL_CHARS_HINDSIGHT_API_TAG,
            },
            {
                _INVENTORY_NAME_KEY: "hindsight-postgresql",
                _INVENTORY_REPO_KEY: _SPECIAL_CHARS_HINDSIGHT_PG_REPO,
                _INVENTORY_TAG_KEY: _SPECIAL_CHARS_HINDSIGHT_PG_TAG,
            },
            {
                _INVENTORY_NAME_KEY: "github-token-minter",
                _INVENTORY_REPO_KEY: _SPECIAL_CHARS_MINTER_REPO,
            },
        ]
    }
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
    data = json.loads(_IMAGES_JSON.read_text(encoding=_UTF8))
    return {entry[_INVENTORY_NAME_KEY]: entry for entry in data[_INVENTORY_IMAGES_KEY]}


def _write_executable(path, content):
    path.write_text(content, encoding=_UTF8)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _count_spawns(log_path):
    counts = {}
    if not log_path.exists():
        return counts
    for line in log_path.read_text(encoding=_UTF8).splitlines():
        tool = line.split(" ", 1)[0]
        counts[tool] = counts.get(tool, 0) + 1
    return counts


def _run_with_stubs(
    args,
    *,
    extra_env=None,
    omit_jq=False,
    wrap_tools=_DEFAULT_WRAP_TOOLS,
    custom_stubs=None,
    hash_dir_stubs=None,
    set_localbin=True,
    restrict_path=False,
    custom_images_json=None,
    wrapper_mk_text=None,
):
    """Run make in k8s-operator/ with PATH stubs recording spawns and envsubst env."""
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = pathlib.Path(raw_tmp).resolve()
        bin_dir = tmp / _STUB_BIN_DIR_NAME
        bin_dir.mkdir()
        localbin = tmp / _STUB_LOCALBIN_DIR_NAME
        localbin.mkdir()
        spawn_log = tmp / _STUB_SPAWN_LOG_NAME
        capture_file = tmp / _STUB_CAPTURE_FILE_NAME

        kustomize_ver = localbin / f"{_TOOL_KUSTOMIZE}-{_KUSTOMIZE_STUB_VERSION}"
        _write_executable(kustomize_ver, _KUSTOMIZE_STUB)
        (localbin / _TOOL_KUSTOMIZE).symlink_to(kustomize_ver)
        os.utime(localbin, (0, 0))

        _write_executable(bin_dir / _TOOL_ENVSUBST, _ENVSUBST_STUB)
        _write_executable(bin_dir / _TOOL_KUBECTL, _KUBECTL_STUB)

        stub_overrides = dict(custom_stubs or {})
        for tool in wrap_tools:
            if tool in stub_overrides:
                continue
            if tool == _TOOL_JQ and omit_jq:
                _write_executable(bin_dir / tool, _FAILING_JQ_STUB)
                continue
            real = shutil.which(tool)
            if real:
                script = _WRAPPER_TEMPLATE.format(tool=tool, real=real)
            else:
                script = _UNEXPECTED_CALL_TEMPLATE.format(tool=tool)
            _write_executable(bin_dir / tool, script)

        for tool, script in stub_overrides.items():
            _write_executable(bin_dir / tool, script)

        path_parts = [str(bin_dir)]
        hash_bin_dir = None
        if hash_dir_stubs:
            hash_bin_dir = tmp / _STUB_HASH_BIN_DIR_NAME
            hash_bin_dir.mkdir()
            for tool, script in hash_dir_stubs.items():
                _write_executable(hash_bin_dir / tool, script)
            path_parts.insert(0, str(hash_bin_dir))

        if restrict_path:
            real_make = shutil.which(_TOOL_MAKE)
            if real_make:
                (bin_dir / _TOOL_MAKE).symlink_to(real_make)
        else:
            path_parts.append(os.environ[_ENV_PATH])

        env = {
            _ENV_PATH: os.pathsep.join(path_parts),
            _ENV_KUSTOMIZE_VERSION: _KUSTOMIZE_STUB_VERSION,
            _STUB_SPAWN_LOG_ENV: str(spawn_log),
            _STUB_CAPTURE_FILE_ENV: str(capture_file),
        }
        if set_localbin:
            env[_ENV_LOCALBIN] = str(localbin)
        if custom_images_json is not None:
            inv_dir = tmp / _STUB_HASH_INVENTORY_DIR_NAME
            inv_dir.mkdir()
            images_file = inv_dir / _STUB_IMAGES_JSON_NAME
            images_file.write_text(custom_images_json, encoding=_UTF8)
            env[_ENV_IMAGES_JSON] = str(images_file)
        if extra_env:
            env.update(extra_env)

        make_args = list(args)
        if wrapper_mk_text is not None:
            wrapper_mk = tmp / _STUB_WRAPPER_MK_NAME
            wrapper_mk.write_text(wrapper_mk_text, encoding=_UTF8)
            make_args = [_MAKE_FILE_FLAG, str(wrapper_mk), *make_args]

        result = run_make(
            make_args,
            timeout=_MAKE_TIMEOUT_SECONDS,
            cwd=_OPERATOR_DIR,
            drop_env=_DROP_ENV_VARS,
            extra_env=env,
        )
        captured = (
            json.loads(capture_file.read_text(encoding=_UTF8))
            if capture_file.exists()
            else None
        )
        return result, _count_spawns(spawn_log), captured, hash_bin_dir


class LazyEvalAndExportTest(unittest.TestCase):
    """Image pins, GOBIN, PRETTIER, and LOCALBIN resolve lazily, memoize, and preserve overrides."""

    def test_unrelated_targets_spawn_no_jq_go_pwd_or_prettier(self):
        for target in _UNRELATED_TARGETS:
            with self.subTest(target=target, mode="run"):
                result, counts, _, _ = _run_with_stubs(
                    [_MAKE_SILENT_FLAG, target],
                    set_localbin=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(counts, {}, f"{target} spawned unexpected tools: {counts}")

            with self.subTest(target=target, mode="dry-run-shell-spawns"):
                result, counts, _, _ = _run_with_stubs(
                    [_MAKE_DRY_RUN_FLAG, target],
                    wrap_tools=_DRY_RUN_WRAP_TOOLS,
                    set_localbin=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(counts, {}, f"{target} spawned subshells during parse/expand: {counts}")

        # Even with GOBIN already set in the environment, make must not re-run `go env`.
        result, counts, _, _ = _run_with_stubs(
            [_MAKE_SILENT_FLAG, _TARGET_ENVTEST_K8S_VERSION],
            extra_env={_ENV_GOBIN: "/custom/gobin"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(counts, {}, f"GOBIN env triggered unexpected spawns: {counts}")

    def test_localbin_unset_defaults_to_operator_bin_without_pwd(self):
        result, counts, _, _ = _run_with_stubs(
            [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
            set_localbin=False,
            wrapper_mk_text=_WRAPPER_PRINT_VAR_TEMPLATE.format(var=_ENV_LOCALBIN),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = str(_OPERATOR_DIR / _STUB_BIN_DIR_NAME)
        self.assertEqual(result.stdout.splitlines(), [expected, expected])
        self.assertEqual(counts, {})

    @unittest.skipUnless(shutil.which(_TOOL_JQ), "jq is required to resolve images.json defaults")
    def test_litellm_targets_export_default_and_respect_overrides(self):
        entry = _inventory_entries()["litellm"]
        expected_default = f"{entry['repository']}:{entry['tag']}"

        for target in (_TARGET_DEPLOY_LITELLM, _TARGET_UNDEPLOY_LITELLM):
            with self.subTest(target=target, mode="default"):
                result, counts, captured, _ = _run_with_stubs([target])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_LITELLM_IMAGE], expected_default)
                self.assertIsNone(captured[_ENV_HINDSIGHT_API_IMAGE])
                self.assertIsNone(captured[_ENV_GITHUB_MINTER_IMAGE])
                self.assertEqual(counts, {_TOOL_JQ: 1})

            with self.subTest(target=target, mode="env"):
                result, counts, captured, _ = _run_with_stubs(
                    [target],
                    extra_env={_ENV_LITELLM_IMAGE: "mirror.example/litellm:env"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_LITELLM_IMAGE], "mirror.example/litellm:env")
                self.assertEqual(counts, {})

            with self.subTest(target=target, mode="cli"):
                result, counts, captured, _ = _run_with_stubs(
                    [target, f"{_ENV_LITELLM_IMAGE}=mirror.example/litellm:cli"],
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_LITELLM_IMAGE], "mirror.example/litellm:cli")
                self.assertEqual(counts, {})

            with self.subTest(target=target, mode="file-origin"):
                result, counts, captured, _ = _run_with_stubs(
                    [target],
                    wrapper_mk_text=_WRAPPER_FILE_OVERRIDE_TEMPLATE.format(
                        var=_ENV_LITELLM_IMAGE,
                        value="mirror.example/litellm:file",
                    ),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_LITELLM_IMAGE], "mirror.example/litellm:file")
                self.assertEqual(counts, {})

        with self.subTest(mode="empty-env"):
            result, counts, _, _ = _run_with_stubs(
                [_TARGET_DEPLOY_LITELLM],
                extra_env={_ENV_LITELLM_IMAGE: ""},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LITELLM_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {})

        with self.subTest(mode="empty-cli"):
            result, counts, _, _ = _run_with_stubs(
                [_TARGET_DEPLOY_LITELLM, f"{_ENV_LITELLM_IMAGE}="],
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LITELLM_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {})

        with self.subTest(mode="empty-file-origin"):
            result, counts, _, _ = _run_with_stubs(
                [_TARGET_DEPLOY_LITELLM],
                wrapper_mk_text=_WRAPPER_FILE_OVERRIDE_TEMPLATE.format(
                    var=_ENV_LITELLM_IMAGE,
                    value="",
                ),
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LITELLM_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {})

        with self.subTest(mode="file-origin-unrelated-target"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_ENVTEST_K8S_VERSION],
                wrapper_mk_text=_WRAPPER_FILE_OVERRIDE_TEMPLATE.format(
                    var=_ENV_LITELLM_IMAGE,
                    value="mirror.example/litellm:file",
                ),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(counts, {})

        with self.subTest(mode="missing-jq"):
            result, counts, _, _ = _run_with_stubs([_TARGET_DEPLOY_LITELLM], omit_jq=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("LITELLM_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {_TOOL_JQ: 1})

    @unittest.skipUnless(shutil.which(_TOOL_JQ), "jq is required to resolve images.json defaults")
    def test_hindsight_targets_export_both_images_and_respect_overrides(self):
        entries = _inventory_entries()
        expected_api = f"{entries['hindsight-api']['repository']}:{entries['hindsight-api']['tag']}"
        expected_pg = f"{entries['hindsight-postgresql']['repository']}:{entries['hindsight-postgresql']['tag']}"

        for target in (_TARGET_DEPLOY_HINDSIGHT, _TARGET_UNDEPLOY_HINDSIGHT):
            with self.subTest(target=target, mode="default"):
                result, counts, captured, _ = _run_with_stubs([target])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_HINDSIGHT_API_IMAGE], expected_api)
                self.assertEqual(captured[_ENV_HINDSIGHT_POSTGRES_IMAGE], expected_pg)
                self.assertIsNone(captured[_ENV_LITELLM_IMAGE])
                self.assertEqual(counts, {_TOOL_JQ: 2})

            with self.subTest(target=target, mode="partial-env"):
                result, counts, captured, _ = _run_with_stubs(
                    [target],
                    extra_env={_ENV_HINDSIGHT_API_IMAGE: "mirror.example/hindsight-api:env"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_HINDSIGHT_API_IMAGE], "mirror.example/hindsight-api:env")
                self.assertEqual(captured[_ENV_HINDSIGHT_POSTGRES_IMAGE], expected_pg)
                self.assertEqual(counts, {_TOOL_JQ: 1})

            with self.subTest(target=target, mode="partial-file-origin"):
                result, counts, captured, _ = _run_with_stubs(
                    [target],
                    wrapper_mk_text=_WRAPPER_FILE_OVERRIDE_TEMPLATE.format(
                        var=_ENV_HINDSIGHT_API_IMAGE,
                        value="mirror.example/hindsight-api:file",
                    ),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_HINDSIGHT_API_IMAGE], "mirror.example/hindsight-api:file")
                self.assertEqual(captured[_ENV_HINDSIGHT_POSTGRES_IMAGE], expected_pg)
                self.assertEqual(counts, {_TOOL_JQ: 1})

            with self.subTest(target=target, mode="cli"):
                result, counts, captured, _ = _run_with_stubs(
                    [
                        target,
                        f"{_ENV_HINDSIGHT_API_IMAGE}=mirror.example/hindsight-api:cli",
                        f"{_ENV_HINDSIGHT_POSTGRES_IMAGE}=mirror.example/hindsight-pg:cli",
                    ],
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(captured[_ENV_HINDSIGHT_API_IMAGE], "mirror.example/hindsight-api:cli")
                self.assertEqual(captured[_ENV_HINDSIGHT_POSTGRES_IMAGE], "mirror.example/hindsight-pg:cli")
                self.assertEqual(counts, {})

    @unittest.skipUnless(shutil.which(_TOOL_JQ), "jq is required to resolve images.json defaults")
    def test_github_minter_targets_export_default_and_respect_overrides(self):
        repo = _inventory_entries()["github-token-minter"]["repository"]

        with self.subTest(target=_TARGET_CHECK_GITHUB_MINTER, mode="default-latest"):
            result, counts, _, _ = _run_with_stubs([_TARGET_CHECK_GITHUB_MINTER])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("floating tag ':latest'", result.stderr)
            self.assertEqual(counts, {_TOOL_JQ: 1})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB, mode="version"):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_GITHUB, f"{_ENV_VERSION}={_RELEASE_VERSION}"],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], f"{repo}:{_RELEASE_VERSION}")
            self.assertEqual(counts, {_TOOL_JQ: 1})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB, mode="empty-repo-env"):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_GITHUB, f"{_ENV_VERSION}={_RELEASE_VERSION}"],
                extra_env={_ENV_GITHUB_MINTER_REPOSITORY: ""},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], f"{repo}:{_RELEASE_VERSION}")
            self.assertEqual(counts, {_TOOL_JQ: 1})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB, mode="empty-repo-cli"):
            result, counts, _, _ = _run_with_stubs(
                [
                    _TARGET_DEPLOY_GITHUB,
                    f"{_ENV_GITHUB_MINTER_REPOSITORY}=",
                    f"{_ENV_VERSION}={_RELEASE_VERSION}",
                ],
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("GITHUB_MINTER_IMAGE is not set", result.stderr)
            self.assertEqual(counts, {})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB, mode="env"):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_GITHUB],
                extra_env={_ENV_GITHUB_MINTER_IMAGE: "mirror.example/minter:v2.0.0"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], "mirror.example/minter:v2.0.0")
            self.assertEqual(counts, {})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB, mode="cli"):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_GITHUB, f"{_ENV_GITHUB_MINTER_IMAGE}=mirror.example/minter:v3.0.0"],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], "mirror.example/minter:v3.0.0")
            self.assertEqual(counts, {})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB, mode="file-origin"):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_GITHUB],
                wrapper_mk_text=_WRAPPER_FILE_OVERRIDE_TEMPLATE.format(
                    var=_ENV_GITHUB_MINTER_IMAGE,
                    value="mirror.example/minter:v4.0.0",
                ),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], "mirror.example/minter:v4.0.0")
            self.assertEqual(counts, {})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB, mode="repo-override"):
            result, counts, captured, _ = _run_with_stubs(
                [
                    _TARGET_DEPLOY_GITHUB,
                    f"{_ENV_GITHUB_MINTER_REPOSITORY}=mirror.example/minter",
                    f"{_ENV_VERSION}={_RELEASE_VERSION}",
                ],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], f"mirror.example/minter:{_RELEASE_VERSION}")
            self.assertEqual(counts, {})

        with self.subTest(target=_TARGET_UNDEPLOY_GITHUB, mode="default"):
            result, counts, captured, _ = _run_with_stubs([_TARGET_UNDEPLOY_GITHUB])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], f"{repo}:latest")
            self.assertEqual(counts, {_TOOL_JQ: 1})

    @unittest.skipUnless(shutil.which(_TOOL_JQ), "jq is required to resolve images.json defaults")
    def test_images_json_special_chars_preserved_and_memoized(self):
        expected_litellm = f"{_SPECIAL_CHARS_LITELLM_REPO}:{_SPECIAL_CHARS_LITELLM_TAG}"
        expected_api = f"{_SPECIAL_CHARS_HINDSIGHT_API_REPO}:{_SPECIAL_CHARS_HINDSIGHT_API_TAG}"
        expected_pg = f"{_SPECIAL_CHARS_HINDSIGHT_PG_REPO}:{_SPECIAL_CHARS_HINDSIGHT_PG_TAG}"
        expected_minter = f"{_SPECIAL_CHARS_MINTER_REPO}:{_RELEASE_VERSION}"

        with self.subTest(target=_TARGET_DEPLOY_LITELLM):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_LITELLM],
                custom_images_json=_SPECIAL_CHARS_INVENTORY,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_LITELLM_IMAGE], expected_litellm)
            self.assertEqual(counts, {_TOOL_JQ: 1})

        with self.subTest(target="litellm-double-expand"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
                custom_images_json=_SPECIAL_CHARS_INVENTORY,
                wrapper_mk_text=_WRAPPER_PRINT_VAR_TEMPLATE.format(var=_ENV_LITELLM_IMAGE),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), [expected_litellm, expected_litellm])
            self.assertEqual(counts, {_TOOL_JQ: 1})

        with self.subTest(target=_TARGET_DEPLOY_HINDSIGHT):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_HINDSIGHT],
                custom_images_json=_SPECIAL_CHARS_INVENTORY,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_HINDSIGHT_API_IMAGE], expected_api)
            self.assertEqual(captured[_ENV_HINDSIGHT_POSTGRES_IMAGE], expected_pg)
            self.assertEqual(counts, {_TOOL_JQ: 2})

        with self.subTest(target=_TARGET_DEPLOY_GITHUB):
            result, counts, captured, _ = _run_with_stubs(
                [_TARGET_DEPLOY_GITHUB, f"{_ENV_VERSION}={_RELEASE_VERSION}"],
                custom_images_json=_SPECIAL_CHARS_INVENTORY,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(captured[_ENV_GITHUB_MINTER_IMAGE], expected_minter)
            self.assertEqual(counts, {_TOOL_JQ: 1})

    def test_gobin_lazy_resolution_memoization_and_overrides(self):
        gobin_wrapper = _WRAPPER_PRINT_VAR_TEMPLATE.format(var=_ENV_GOBIN)
        go_stubs = {_TOOL_GO: _GO_STUB}

        with self.subTest(mode="env"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
                extra_env={_ENV_GOBIN: "/custom/gobin"},
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["/custom/gobin", "/custom/gobin"])
            self.assertEqual(counts, {})

        with self.subTest(mode="cli"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, f"{_ENV_GOBIN}=/cli/gobin", _TARGET_PRINT_VAR],
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["/cli/gobin", "/cli/gobin"])
            self.assertEqual(counts, {})

        with self.subTest(mode="empty-cli"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, f"{_ENV_GOBIN}=", _TARGET_PRINT_VAR],
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["", ""])
            self.assertEqual(counts, {})

        with self.subTest(mode="go-env-gobin-memoized"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
                extra_env={
                    _STUB_GOBIN_ENV: "/stub/gobin",
                    _STUB_GOPATH_ENV: "/stub/unused-gopath",
                },
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["/stub/gobin", "/stub/gobin"])
            self.assertEqual(counts, {_TOOL_GO: 1})

        with self.subTest(mode="go-env-gopath-fallback-memoized"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
                extra_env={
                    _STUB_GOBIN_ENV: "",
                    _STUB_GOPATH_ENV: "/stub/gopath",
                },
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["/stub/gopath/bin", "/stub/gopath/bin"])
            self.assertEqual(counts, {_TOOL_GO: 2})

        with self.subTest(mode="empty-env-falls-back"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
                extra_env={
                    _ENV_GOBIN: "",
                    _STUB_GOBIN_ENV: "/stub/from-empty-env",
                    _STUB_GOPATH_ENV: "/stub/unused-gopath",
                },
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.splitlines(),
                ["/stub/from-empty-env", "/stub/from-empty-env"],
            )
            self.assertEqual(counts, {_TOOL_GO: 1})

        with self.subTest(mode="special-chars-gobin-literal"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
                extra_env={
                    _STUB_GOBIN_ENV: _SPECIAL_CHARS_GOBIN,
                    _STUB_GOPATH_ENV: "/stub/unused-gopath",
                },
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.splitlines(),
                [_SPECIAL_CHARS_GOBIN, _SPECIAL_CHARS_GOBIN],
            )
            self.assertEqual(counts, {_TOOL_GO: 1})

        with self.subTest(mode="special-chars-gopath-literal"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_SILENT_FLAG, _TARGET_PRINT_VAR],
                extra_env={
                    _STUB_GOBIN_ENV: "",
                    _STUB_GOPATH_ENV: _SPECIAL_CHARS_GOPATH,
                },
                custom_stubs=go_stubs,
                wrapper_mk_text=gobin_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            expected_gopath_bin = f"{_SPECIAL_CHARS_GOPATH}/bin"
            self.assertEqual(
                result.stdout.splitlines(),
                [expected_gopath_bin, expected_gopath_bin],
            )
            self.assertEqual(counts, {_TOOL_GO: 2})

    def test_prettier_lazy_resolution_memoization_and_overrides(self):
        prettier_wrapper = _WRAPPER_PRINT_VAR_TEMPLATE.format(var=_ENV_PRETTIER)

        with self.subTest(mode="env"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_DRY_RUN_FLAG, _TARGET_PRETTIER_CHECK],
                extra_env={_ENV_PRETTIER: "/custom/prettier"},
                wrap_tools=_DRY_RUN_WRAP_TOOLS,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("/custom/prettier --check", result.stdout)
            self.assertEqual(counts, {})

        with self.subTest(mode="cli"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_DRY_RUN_FLAG, f"{_ENV_PRETTIER}=/cli/prettier", _TARGET_PRETTIER_CHECK],
                wrap_tools=_DRY_RUN_WRAP_TOOLS,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("/cli/prettier --check", result.stdout)
            self.assertEqual(counts, {})

        with self.subTest(mode="empty-cli"):
            result, counts, _, _ = _run_with_stubs(
                [_MAKE_DRY_RUN_FLAG, f"{_ENV_PRETTIER}=", _TARGET_PRINT_VAR],
                wrap_tools=_DRY_RUN_WRAP_TOOLS,
                wrapper_mk_text=prettier_wrapper,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.splitlines(),
                ["printf '%s\\n' ''", "printf '%s\\n' ''"],
            )
            self.assertEqual(counts, {})

        for mode, extra_env in (("unset-hash-path", None), ("empty-env-hash-path", {_ENV_PRETTIER: ""})):
            with self.subTest(mode=mode):
                result, counts, _, hash_bin_dir = _run_with_stubs(
                    [_MAKE_DRY_RUN_FLAG, _TARGET_PRINT_VAR],
                    extra_env=extra_env,
                    wrap_tools=_DRY_RUN_WRAP_TOOLS,
                    hash_dir_stubs={_TOOL_PRETTIER: _PRETTIER_STUB},
                    wrapper_mk_text=prettier_wrapper,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                expected_prettier = str(hash_bin_dir / _TOOL_PRETTIER)
                expected_line = f"printf '%s\\n' '{expected_prettier}'"
                self.assertEqual(result.stdout.splitlines(), [expected_line, expected_line])
                self.assertEqual(counts, {_TOOL_BASH: 1})

        with self.subTest(mode="empty-env-executes-prettier-check"):
            result, counts, _, _ = _run_with_stubs(
                [_TARGET_PRETTIER_CHECK],
                extra_env={_ENV_PRETTIER: ""},
                hash_dir_stubs={_TOOL_PRETTIER: _PRETTIER_STUB},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("PRETTIER_STUB:--check **/*.{md,yaml,yml}", result.stdout)
            self.assertEqual(counts, {_TOOL_PRETTIER: 1})

        for mode, extra_env in (("unset-npx-fallback", None), ("empty-env-npx-fallback", {_ENV_PRETTIER: ""})):
            with self.subTest(mode=mode):
                result, counts, _, _ = _run_with_stubs(
                    [_MAKE_DRY_RUN_FLAG, _TARGET_PRINT_VAR],
                    extra_env=extra_env,
                    wrap_tools=_DRY_RUN_WRAP_TOOLS,
                    restrict_path=True,
                    wrapper_mk_text=prettier_wrapper,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                expected_line = "printf '%s\\n' 'npx prettier'"
                self.assertEqual(result.stdout.splitlines(), [expected_line, expected_line])
                self.assertEqual(counts, {_TOOL_BASH: 1})


if __name__ == "__main__":
    unittest.main()
