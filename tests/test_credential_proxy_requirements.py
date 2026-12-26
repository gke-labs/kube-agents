"""The credential-proxy image declares what it runs on.

The image is built on the Ubuntu base, not on the Hermes image, so nothing
reaches it by inheritance: a Python package the broker imports is there only if
deploy/docker/credential-proxy-requirements.in names it, and the build installs
only what the lock beside that file pins by hash. While the image was built on
the Hermes venv a new import in credential_proxy.py worked by accident of what
Hermes depended on; here it is an ImportError in the one container every
agent's credentials go through, so these tests read the sources and fail first.

They read files only. Nothing here builds or runs the image.
"""

from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
SANDBOX_DOCKERFILE = REPO_ROOT / "deploy" / "sandbox" / "Dockerfile"
REQUIREMENTS_IN = REPO_ROOT / "deploy" / "docker" / "credential-proxy-requirements.in"
REQUIREMENTS_LOCK = (
    REPO_ROOT / "deploy" / "docker" / "credential-proxy-requirements.txt"
)
START_SERVICES = REPO_ROOT / "deploy" / "shared" / "start-services.sh"

# The stages the image is made of, and the ones it must not be built on: the
# Hermes image and everything derived from it.
PROXY_TARGET = "credential-proxy"
PROXY_TOOLS_STAGE = "proxy-tools"
HERMES_STAGES = frozenset(
    {"hermes-upstream", "hermes-pruned", "agent-base", "platform"}
)
UBUNTU_BASE = "${UBUNTU_IMAGE}:${UBUNTU_VERSION}"

# Where the image's /opt/defaults/scripts comes from (the COPY in the
# credential-proxy stage), in the order a flat copy lets a later name win.
SCRIPT_SOURCES = (
    REPO_ROOT / "agents" / "chat" / "scripts",
    REPO_ROOT / "agents" / "platform" / "scripts",
)
# The scripts start-services.sh runs, plus the two helpers the broker runs by
# path (credential_proxy.py FORGE_REFRESH_HELPER_DIR, providers/credentials.py
# TOKEN_FILE_HELPER), plus the scope publisher, which the operator's Job runs
# from this image (OPERATOR_JOB_ENTRY_MODULES). The import closure starts from
# these.
OPERATOR_JOB_ENTRY_MODULES = ("scope_publisher",)
ENTRY_MODULES = (
    "credential_proxy",
    "wif_credentials",
    "audit_report_store",
    "findings_key",
    "findings_listener",
    "github_token_refresh",
    "git_credential_token_file",
    *OPERATOR_JOB_ENTRY_MODULES,
)
# Where the operator names the command of the scope publisher Job: the
# interpreter and the script, both paths in this image.
SCOPE_PUBLISHER_GO = (
    REPO_ROOT
    / "k8s-operator"
    / "internal"
    / "controller"
    / "platformagent_scope_publisher.go"
)
SCOPE_PUBLISHER_PYTHON_RE = re.compile(r'^\s*scopePublisherPython\s*=\s*"([^"]+)"$', re.MULTILINE)
SCOPE_PUBLISHER_SCRIPT_RE = re.compile(r'^\s*scopePublisherScript\s*=\s*"([^"]+)"$', re.MULTILINE)
# The publisher, the module it takes its lookups from and the name it imports
# that module under, and the module whose profile seeding it must not reach.
SCOPE_PUBLISHER = REPO_ROOT / "agents" / "platform" / "scripts" / "scope_publisher.py"
RECONCILE = REPO_ROOT / "agents" / "platform" / "scripts" / "cluster_agent_reconcile.py"
RECONCILE_ALIAS = "rec"
PROFILE_MODULE = "cluster_agent_profile"
ENTRY_SCRIPT_RE = re.compile(r"/opt/defaults/scripts/(\w+)\.py")

# The package that provides each third-party module the closure imports, by the
# longest matching module prefix.
IMPORT_PROVIDERS = {
    "cryptography": "cryptography",
    "fastapi": "fastapi",
    "google.api_core": "google-api-core",
    "google.auth": "google-auth",
    "google.cloud.pubsub_v1": "google-cloud-pubsub",
    "google.oauth2": "google-auth",
    "google_auth_httplib2": "google-auth-httplib2",
    "googleapiclient": "google-api-python-client",
    "requests": "requests",
    "slack_sdk": "slack-sdk",
    "starlette": "starlette",
    "uvicorn": "uvicorn",
    "yaml": "pyyaml",
}
# Namespace packages: `from google.cloud import pubsub_v1` names the namespace
# as its module, so the package that provides it is found by the imported name,
# `google.cloud.pubsub_v1`. Another name from the same namespace is another
# package, and has to be declared on its own.
NAMESPACE_PACKAGES = frozenset({"google.cloud"})
# Imported inside a try/except in gitops_workspace.py, for the agent pod, where
# Hermes is; the broker takes the fallback. Not a requirement of this image.
GUARDED_ABSENT_IMPORTS = frozenset({"hermes_cli.kanban_db"})
# Imports the walk does not follow, keyed by the importing file: function-level
# imports on paths the broker never takes. The broker imports sa_role_watch for
# its derivation alone (credential_proxy._sa_role_watch_module, which calls
# read_platform_agent and management_watch). Its fleet-scope path imports
# fleet_scope_targets, which the agent pod runs, and its script mode imports
# report_status, which a2a/Dockerfile.worker ships beside it in the worker image.
# The scope publisher imports cluster_agent_reconcile for its lookups, and with
# it cluster_agent_profile, whose profile seeding imports four helpers of
# deploy/shared (one of them imports Hermes). The agent pod runs that seeding;
# the publisher creates no profile.
UNTAKEN_IMPORTS = frozenset({
    ("fleet_scope_targets", "agents/platform/scripts/sa_role_watch.py"),
    ("report_status", "agents/platform/scripts/sa_role_watch.py"),
    ("otel_config", "agents/platform/scripts/cluster_agent_profile.py"),
    ("profile_overlay", "agents/platform/scripts/cluster_agent_profile.py"),
    ("profile_plugins", "agents/platform/scripts/cluster_agent_profile.py"),
    ("terminal_env_pin", "agents/platform/scripts/cluster_agent_profile.py"),
})

# A pinned requirement: the name, then the version. pip-compile, which Dependabot
# recompiles the lock with, writes the extras a package was resolved with between
# the two (`google-api-core[grpc]==2.44.0`); uv writes the bare name. Both pin
# the same package, so the extras are matched and left out of the name.
PIN_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9._-]+(?:,[A-Za-z0-9._-]+)*\])?==(\S+)",
    re.MULTILINE,
)
HASH_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}")
RUN_RE = re.compile(r"^RUN (?:.*\\\n)*.*$", re.MULTILINE)
COPY_RE = re.compile(r"^COPY (?:.*\\\n)*.*$", re.MULTILINE)
# Where start-services.sh finds the programs it runs, and how it names one.
BIN_DIR = "/usr/local/bin"
PROGRAM_RE = re.compile(re.escape(BIN_DIR) + r"/([A-Za-z0-9_.-]+)")
# A download a RUN writes straight into that directory: `curl ... -o <path>`.
DOWNLOAD_RE = re.compile(r"-o\s+" + re.escape(BIN_DIR) + r"/([A-Za-z0-9_.-]+)")
# A symlink a RUN places in that directory: `ln ... <target> /usr/local/bin/<name>`.
# Require a non-option target so a flag like `-s` is never mistaken for the
# target of a symlink whose source happens to live in /usr/local/bin.
SYMLINK_RE = re.compile(
    r"\bln\s+(?:-\S+\s+)*[^-\s]\S*\s+"
    + re.escape(BIN_DIR)
    + r"/([A-Za-z0-9_.-]+)(?=\s|$)"
)
# The line that symlinks Ubuntu's /usr/bin/python3 into /usr/local/bin, for the
# test that takes it away.
PYTHON3_SYMLINK = "ln -sf /usr/bin/python3 /usr/local/bin/python3"
# Programs the image must carry whether or not start-services.sh names them on
# this tree: the A2A bus CLI, which a broker-side process started from
# start-services runs, and which the image used to get from the agent image.
REQUIRED_PROGRAMS = frozenset({"a2a"})
# The four the script has always run; a walk that finds fewer is stale.
KNOWN_PROGRAMS = frozenset({"envoy", "k8s-event-watcher", "drift-detector", "python3"})
# The line that copies the a2a binary, for the test that takes it away.
A2A_SOURCE = "/workspace/bin/a2a"
CONTINUATION = "\\\n"
FROM_RE = re.compile(
    r"^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?\s*$", re.MULTILINE | re.IGNORECASE
)
ARG_RE = r"^ARG {name}=(\S+)$"
KUBECTL_ARGS = ("KUBECTL_VERSION", "KUBECTL_SHA256_AMD64", "KUBECTL_SHA256_ARM64")
PROXY_CHECK = "httplib2.socks is not None"
PROXY_PACKAGE = "pysocks"
CLIENT_PACKAGE = "google-api-python-client"
LOCK_INSTALL_FLAG = "--require-hashes"
LOCK_NAME = REQUIREMENTS_LOCK.name
HERMES_VENV_PYTHON = "/opt/hermes/.venv/bin/python3"
# The line that makes that path a symlink to the image's interpreter, for the
# scope publisher Job, whose command names the path.
HERMES_VENV_SYMLINK = f"ln -s /usr/local/bin/python3 {HERMES_VENV_PYTHON}"


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pins(path: Path) -> dict[str, str]:
    return {
        _normalise(name): version
        for name, version in PIN_RE.findall(path.read_text(encoding="utf-8"))
    }


def _stage_parents(text: str) -> dict[str, str]:
    return {stage: base for base, stage in FROM_RE.findall(text) if stage}


def _stage_body(text: str, stage: str) -> str:
    """The instructions of one stage: from its FROM to the next."""
    starts = [(m.start(), m.group(2)) for m in FROM_RE.finditer(text)]
    for index, (start, name) in enumerate(starts):
        if name == stage:
            end = starts[index + 1][0] if index + 1 < len(starts) else len(text)
            return text[start:end]
    raise AssertionError(f"no stage named {stage}")


def _arg(text: str, name: str) -> str:
    match = re.search(ARG_RE.format(name=name), text, re.MULTILINE)
    assert match, f"no ARG {name}=<value>"
    return match.group(1)


def _local_modules() -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for directory in SCRIPT_SOURCES:
        for path in directory.iterdir():
            if path.suffix == ".py":
                modules[path.stem] = path
            elif (path / "__init__.py").is_file():
                modules[path.name] = path
    return modules


def _module_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    return [
        p
        for p in path.rglob("*.py")
        if not p.name.startswith("test_") and "tests" not in p.parts
    ]


def _third_party_imports() -> dict[str, str]:
    """Every non-stdlib, non-local module the closure imports, with one site.

    Every import statement counts, at any depth: the broker imports its client
    libraries inside the functions that need them, so a module-level walk would
    see almost none of them.
    """
    local = _local_modules()
    seen: set[str] = set()
    found: dict[str, str] = {}
    queue = list(ENTRY_MODULES)
    while queue:
        name = queue.pop()
        if name in seen or name not in local:
            continue
        seen.add(name)
        for path in _module_files(local[name]):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                for module in _imported_modules(node):
                    top = module.split(".")[0]
                    if (top, path.relative_to(REPO_ROOT).as_posix()) in UNTAKEN_IMPORTS:
                        continue
                    if top in local:
                        queue.append(top)
                    elif top not in sys.stdlib_module_names:
                        found.setdefault(
                            module, f"{path.relative_to(REPO_ROOT)}:{node.lineno}"
                        )
    return found


def _imported_modules(node: ast.AST) -> list[str]:
    """The absolute modules one import statement names; none for any other node."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        if node.module in NAMESPACE_PACKAGES:
            return [f"{node.module}.{alias.name}" for alias in node.names]
        return [node.module]
    return []


def _lock_entries(text: str) -> list[str]:
    """The requirement entries of a compiled lock, each with its hash lines.

    A block that holds only comments is not an entry: pip-compile, which
    Dependabot runs on this file, can put a header comment above the first one.
    """
    blocks = re.split(r"\n(?=[A-Za-z0-9])", text)
    return [
        block
        for block in blocks
        if any(
            line.strip() and not line.lstrip().startswith("#")
            for line in block.splitlines()
        )
    ]


def _provider(module: str) -> str | None:
    parts = module.split(".")
    for length in range(len(parts), 0, -1):
        provider = IMPORT_PROVIDERS.get(".".join(parts[:length]))
        if provider:
            return provider
    return None


class ImageIsNotBuiltOnHermesTest(unittest.TestCase):
    def test_no_stage_of_the_image_is_a_hermes_stage(self) -> None:
        parents = _stage_parents(DOCKERFILE.read_text(encoding="utf-8"))
        chain = []
        stage = PROXY_TARGET
        while stage in parents:
            chain.append(stage)
            stage = parents[stage]
        self.assertEqual(chain, [PROXY_TARGET, PROXY_TOOLS_STAGE])
        self.assertFalse(HERMES_STAGES & set(chain))
        self.assertEqual(stage, UBUNTU_BASE)

    def test_no_instruction_of_the_image_copies_from_a_hermes_stage(self) -> None:
        text = DOCKERFILE.read_text(encoding="utf-8")
        for stage in (PROXY_TOOLS_STAGE, PROXY_TARGET):
            body = _stage_body(text, stage)
            for hermes_stage in HERMES_STAGES:
                with self.subTest(stage=stage, source=hermes_stage):
                    self.assertNotRegex(
                        body,
                        rf"(?m)^(?:COPY|RUN)\b.*\bfrom={re.escape(hermes_stage)}\b",
                    )

    def test_start_services_does_not_default_to_the_hermes_venv(self) -> None:
        script = START_SERVICES.read_text(encoding="utf-8")
        self.assertNotIn(f"PROXY_PYTHON:-{HERMES_VENV_PYTHON}", script)
        self.assertIn('PROXY_PYTHON="${PROXY_PYTHON:-/usr/local/bin/python3}"', script)


class UntakenImportsTest(unittest.TestCase):
    def test_each_untaken_import_is_function_level_in_its_file(self) -> None:
        # A module-level import would run whenever the broker imports the
        # file, so it can't be left out of the walk.
        for module, rel in sorted(UNTAKEN_IMPORTS):
            with self.subTest(module=module, file=rel):
                tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
                top_level = {m.split(".")[0] for node in tree.body for m in _imported_modules(node)}
                anywhere = {m.split(".")[0] for node in ast.walk(tree) for m in _imported_modules(node)}
                self.assertIn(module, anywhere)
                self.assertNotIn(module, top_level)

    def test_the_broker_derivation_takes_no_untaken_path(self) -> None:
        source = (REPO_ROOT / "agents/platform/scripts/sa_role_watch.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        # What the broker calls, and every function of the file they call in turn.
        todo, reached = ["read_platform_agent", "management_watch"], set()
        while todo:
            name = todo.pop()
            if name in reached or name not in functions:
                continue
            reached.add(name)
            todo += [c.func.id for c in ast.walk(functions[name]) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)]
        for name in sorted(reached):
            imported = {m.split(".")[0] for node in ast.walk(functions[name]) for m in _imported_modules(node)}
            with self.subTest(function=name):
                self.assertFalse(imported & {m for m, _ in UNTAKEN_IMPORTS})


class RequirementsCoverTheImportsTest(unittest.TestCase):
    def test_the_closure_starts_from_every_script_start_services_runs(self) -> None:
        launched = set(
            ENTRY_SCRIPT_RE.findall(START_SERVICES.read_text(encoding="utf-8"))
        )
        self.assertTrue(
            launched, "start-services.sh names no script under /opt/defaults/scripts"
        )
        self.assertLessEqual(launched, set(ENTRY_MODULES))
        self.assertLessEqual(set(ENTRY_MODULES), set(_local_modules()))

    def test_the_closure_starts_from_the_script_the_scope_publisher_job_runs(self) -> None:
        # The operator runs the Job from this image, so the script it names is
        # an entry of the closure, and its interpreter is the one that holds
        # the packages of the lock.
        source = SCOPE_PUBLISHER_GO.read_text(encoding="utf-8")
        (script,) = SCOPE_PUBLISHER_SCRIPT_RE.findall(source)
        (python,) = SCOPE_PUBLISHER_PYTHON_RE.findall(source)
        self.assertEqual(ENTRY_SCRIPT_RE.findall(script), list(OPERATOR_JOB_ENTRY_MODULES))
        # The Job names the path every released image of this lineage has. In
        # this image it is the symlink the proxy-tools stage makes to the
        # interpreter that start-services uses.
        self.assertEqual(python, HERMES_VENV_PYTHON)
        tools = _stage_body(DOCKERFILE.read_text(encoding="utf-8"), PROXY_TOOLS_STAGE)
        self.assertIn(HERMES_VENV_SYMLINK, tools)
        self.assertIn(PYTHON3_SYMLINK, tools)

    def test_the_scope_publisher_reaches_no_profile_seeding(self) -> None:
        # The four untaken imports of cluster_agent_profile.py sit in its
        # profile seeding. The publisher reaches that module only through the
        # functions and classes of cluster_agent_reconcile it uses, so none of
        # them, nor one they use in turn, may name a symbol the reconcile
        # imports from it.
        publisher = ast.parse(SCOPE_PUBLISHER.read_text(encoding="utf-8"))
        reconcile = ast.parse(RECONCILE.read_text(encoding="utf-8"))
        definitions = {
            node.name: node
            for node in reconcile.body
            if isinstance(node, (ast.FunctionDef, ast.ClassDef))
        }
        profile_names = {
            alias.asname or alias.name
            for node in reconcile.body
            if isinstance(node, ast.ImportFrom) and node.module == PROFILE_MODULE
            for alias in node.names
        }
        self.assertTrue(profile_names, f"{RECONCILE.name} imports nothing from {PROFILE_MODULE}; the walk is stale")
        todo = [
            node.attr
            for node in ast.walk(publisher)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == RECONCILE_ALIAS
        ]
        self.assertTrue(
            set(todo) & set(definitions),
            f"the publisher uses no function of {RECONCILE.name} as `{RECONCILE_ALIAS}.<name>`; the walk is stale",
        )
        # The two direct ways, which the walk below does not see: a symbol of
        # the profile module taken through the reconcile's own namespace, and
        # an import of the profile module in the publisher itself.
        self.assertFalse(set(todo) & profile_names)
        self.assertNotIn(
            PROFILE_MODULE,
            {module.split(".")[0] for node in ast.walk(publisher) for module in _imported_modules(node)},
        )
        reached: set[str] = set()
        while todo:
            name = todo.pop()
            if name in reached or name not in definitions:
                continue
            reached.add(name)
            todo += [node.id for node in ast.walk(definitions[name]) if isinstance(node, ast.Name)]
        for name in sorted(reached):
            named = {node.id for node in ast.walk(definitions[name]) if isinstance(node, ast.Name)}
            with self.subTest(function=name):
                self.assertFalse(named & profile_names)

    def test_every_third_party_import_has_a_declared_package(self) -> None:
        declared = set(_pins(REQUIREMENTS_IN))
        imports = _third_party_imports()
        self.assertIn(
            "google.auth",
            imports,
            "the closure walk found no client-library import; it is stale",
        )
        missing = []
        for module, site in sorted(imports.items()):
            if module in GUARDED_ABSENT_IMPORTS:
                continue
            provider = _provider(module)
            if provider is None:
                missing.append(f"{module} ({site}): no entry in IMPORT_PROVIDERS")
            elif provider not in declared:
                missing.append(
                    f"{module} ({site}): {provider} is not in {REQUIREMENTS_IN.name}"
                )
        self.assertEqual(
            missing, [], "imports the credential-proxy image would not satisfy"
        )

    def test_every_declared_package_is_imported_or_is_the_proxy_support(self) -> None:
        used = {_provider(module) for module in _third_party_imports()}
        for package in _pins(REQUIREMENTS_IN):
            with self.subTest(package=package):
                self.assertTrue(
                    package in used or package == PROXY_PACKAGE,
                    f"{package} is declared but nothing imports it",
                )


class ImportWalkTest(unittest.TestCase):
    """The walk reports the module an import names, so a missing package shows."""

    @staticmethod
    def _modules(source: str) -> list[str]:
        return [
            name
            for node in ast.walk(ast.parse(source))
            for name in _imported_modules(node)
        ]

    def test_a_namespace_import_is_reported_by_the_name_it_imports(self) -> None:
        self.assertEqual(
            self._modules("from google.cloud import pubsub_v1"),
            ["google.cloud.pubsub_v1"],
        )
        self.assertEqual(_provider("google.cloud.pubsub_v1"), "google-cloud-pubsub")

    def test_another_name_from_the_namespace_has_no_provider_until_declared(
        self,
    ) -> None:
        modules = self._modules("from google.cloud import storage, pubsub_v1")
        self.assertEqual(modules, ["google.cloud.storage", "google.cloud.pubsub_v1"])
        self.assertIsNone(_provider("google.cloud.storage"))

    def test_other_import_forms_are_reported_by_their_module(self) -> None:
        self.assertEqual(
            self._modules("import yaml, requests.adapters"),
            ["yaml", "requests.adapters"],
        )
        self.assertEqual(
            self._modules("from google.auth import default"), ["google.auth"]
        )
        self.assertEqual(
            self._modules("from . import sibling\nfrom .pkg import thing"), []
        )


class LockTest(unittest.TestCase):
    def test_the_lock_pins_every_declared_package_at_the_declared_version(self) -> None:
        declared = _pins(REQUIREMENTS_IN)
        locked = _pins(REQUIREMENTS_LOCK)
        self.assertTrue(declared)
        for package, version in declared.items():
            with self.subTest(package=package):
                self.assertEqual(locked.get(package), version)

    def test_every_locked_requirement_is_pinned_and_hashed(self) -> None:
        entries = _lock_entries(REQUIREMENTS_LOCK.read_text(encoding="utf-8"))
        self.assertEqual(len(entries), len(_pins(REQUIREMENTS_LOCK)))
        for entry in entries:
            with self.subTest(requirement=entry.split()[0]):
                self.assertRegex(entry, PIN_RE)
                self.assertRegex(entry, HASH_RE)


class PinTest(unittest.TestCase):
    """A pin reads the same with and without the extras pip-compile writes."""

    def test_a_pin_with_extras_is_read_by_its_bare_name(self) -> None:
        self.assertEqual(
            PIN_RE.findall("google-api-core[grpc]==2.44.0 \\\npkg[a,b_c]==1.0\n"),
            [("google-api-core", "2.44.0"), ("pkg", "1.0")],
        )

    def test_a_pin_without_extras_reads_as_before(self) -> None:
        self.assertEqual(PIN_RE.findall("pkg==1.0 \\\n"), [("pkg", "1.0")])

    def test_a_line_that_is_not_a_pin_is_not_read(self) -> None:
        for line in (
            "pkg[]==1.0",
            "pkg[grpc==1.0",
            "pkg[a,]==1.0",
            "pkg[grpc]>=1.0",
            "pkg[grpc] ==1.0",
        ):
            with self.subTest(line=line):
                self.assertEqual(PIN_RE.findall(line + "\n"), [])


class LockEntriesTest(unittest.TestCase):
    """The lock reader takes a header comment, which a recompile can add."""

    ENTRY = "pkg==1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n    # via other\n"

    def test_a_header_comment_is_not_an_entry(self) -> None:
        header = "#\n# This file is autogenerated by pip-compile\n#    pip-compile --generate-hashes\n#\n"
        self.assertEqual(_lock_entries(header + self.ENTRY), _lock_entries(self.ENTRY))
        self.assertEqual(
            len(_lock_entries(header + self.ENTRY + self.ENTRY.replace("pkg", "two"))),
            2,
        )

    def test_an_entry_keeps_its_hash_and_comment_lines(self) -> None:
        (entry,) = _lock_entries(self.ENTRY)
        self.assertRegex(entry, PIN_RE)
        self.assertRegex(entry, HASH_RE)
        self.assertIn("# via other", entry)


class ImageInstallsTheLockTest(unittest.TestCase):
    def _install_step(self) -> str:
        body = _stage_body(DOCKERFILE.read_text(encoding="utf-8"), PROXY_TOOLS_STAGE)
        steps = [step for step in RUN_RE.findall(body) if "pip install" in step]
        self.assertEqual(
            len(steps),
            1,
            "the proxy-tools stage must install Python packages in exactly one RUN",
        )
        return steps[0]

    def test_the_only_install_is_the_hashed_lock(self) -> None:
        step = self._install_step()
        self.assertIn(LOCK_INSTALL_FLAG, step)
        self.assertIn(LOCK_NAME, step)
        clauses = [
            clause
            for clause in step.replace("\\\n", " ").split("&&")
            if "pip install" in clause
        ]
        self.assertEqual(
            len(clauses),
            1,
            "the proxy-tools stage must run pip install once in that RUN",
        )
        words = clauses[0].split("pip install", 1)[1].split()
        named = [
            word
            for index, word in enumerate(words)
            if not word.startswith("-")
            and words[index - 1] not in ("-r", "--only-binary")
        ]
        self.assertEqual(
            named, [], "packages named on the command line bypass the lock"
        )

    def test_the_broker_image_keeps_httplib2_proxy_support(self) -> None:
        # The broker's Google Chat client is google-api-python-client on
        # httplib2, which ignores HTTPS_PROXY unless PySocks is importable.
        declared = _pins(REQUIREMENTS_IN)
        self.assertIn(CLIENT_PACKAGE, declared)
        self.assertIn(PROXY_PACKAGE, declared)
        step = self._install_step()
        self.assertIn(PROXY_CHECK, step)
        self.assertIn(".isgood()", step)
        check = step[step.index(PROXY_CHECK) : step.index("compileall")]
        self.assertNotIn("||", check)
        self.assertNotIn("; true", check)


def _programs_run(script: str) -> set[str]:
    """Every `/usr/local/bin/<name>` a shell script names outside a comment line."""
    programs: set[str] = set()
    for line in script.splitlines():
        if line.lstrip().startswith("#"):
            continue
        programs.update(PROGRAM_RE.findall(line))
    return programs


def _programs_provided(stage_bodies: list[str]) -> set[str]:
    """Every name the given stages put into /usr/local/bin.

    A COPY whose destination is the directory provides each source under its
    own name; a COPY whose destination is a path in it provides that name; a
    RUN that downloads with `-o` or symlinks with `ln` to a path in it
    provides that name.
    """
    provided: set[str] = set()
    for body in stage_bodies:
        for instruction in COPY_RE.findall(body):
            words = [
                word
                for word in instruction.replace(CONTINUATION, " ").split()[1:]
                if not word.startswith("--")
            ]
            if len(words) < 2:
                continue
            *sources, destination = words
            if destination == BIN_DIR + "/":
                provided.update(
                    source.rstrip("/").rsplit("/", 1)[-1] for source in sources
                )
            elif destination.startswith(BIN_DIR + "/"):
                provided.add(destination[len(BIN_DIR) + 1 :])
        for instruction in RUN_RE.findall(body):
            provided.update(DOWNLOAD_RE.findall(instruction))
            provided.update(SYMLINK_RE.findall(instruction))
    return provided


def _proxy_stage_bodies() -> list[str]:
    text = DOCKERFILE.read_text(encoding="utf-8")
    return [_stage_body(text, PROXY_TOOLS_STAGE), _stage_body(text, PROXY_TARGET)]


class ImageCarriesWhatStartServicesRunsTest(unittest.TestCase):
    """start-services.sh runs programs by absolute path; the image must hold each.

    While the image was built on the agent image a program arrived by
    inheritance, so a line added to start-services.sh needed nothing in the
    Dockerfile. It needs a COPY or an install here now, and without one the
    container that holds the credentials exits 127 on that line.
    """

    def test_every_program_start_services_runs_is_put_into_the_image(self) -> None:
        run = _programs_run(START_SERVICES.read_text(encoding="utf-8"))
        self.assertLessEqual(
            KNOWN_PROGRAMS, run, "the walk of start-services.sh is stale"
        )
        provided = _programs_provided(_proxy_stage_bodies())
        self.assertEqual(
            sorted(run - provided),
            [],
            f"start-services.sh runs these from {BIN_DIR}, and no COPY, download or symlink in the "
            "proxy-tools or credential-proxy stage puts them there",
        )

    def test_the_image_carries_the_programs_it_must_whatever_the_script_names(
        self,
    ) -> None:
        self.assertLessEqual(
            REQUIRED_PROGRAMS, _programs_provided(_proxy_stage_bodies())
        )

    def test_the_script_walk_reads_a_bare_invocation_and_skips_comments(self) -> None:
        script = (
            "# /usr/local/bin/commented-out is prose\n"
            "      /usr/local/bin/a2a session-revocations || true\n"
            'PROXY_PYTHON="${PROXY_PYTHON:-/usr/local/bin/python3}"\n'
            "  /usr/local/bin/envoy --config-path x &\n"
        )
        self.assertEqual(_programs_run(script), {"a2a", "python3", "envoy"})

    def test_a_program_the_script_gains_fails_until_the_dockerfile_copies_it(
        self,
    ) -> None:
        # The proxy stages as they are, less the a2a COPY, against a script
        # that runs a2a: the first test's subtraction must name it.
        without = [
            "\n".join(line for line in body.splitlines() if A2A_SOURCE not in line)
            for body in _proxy_stage_bodies()
        ]
        self.assertNotIn("a2a", _programs_provided(without))
        run = _programs_run("/usr/local/bin/a2a session-revocations || true\n")
        self.assertEqual(run - _programs_provided(without), {"a2a"})
        self.assertEqual(run - _programs_provided(_proxy_stage_bodies()), set())
        # Removing the python3 compatibility symlink fails the same way.
        without_python = [
            "\n".join(line for line in body.splitlines() if PYTHON3_SYMLINK not in line)
            for body in _proxy_stage_bodies()
        ]
        self.assertNotIn("python3", _programs_provided(without_python))

    def test_the_dockerfile_walk_reads_each_form(self) -> None:
        body = (
            "COPY --from=builder --chmod=0755 /workspace/one /workspace/two /usr/local/bin/\n"
            "COPY --chmod=0755 deploy/shared/start-services.sh /usr/local/bin/start-services\n"
            "COPY --chmod=0644 deploy/x.yaml /etc/x/x.yaml\n"
            'RUN curl -fsSL -o /usr/local/bin/kubectl "https://example.invalid/kubectl" && \\\n'
            "    ln -sf /usr/bin/python3 /usr/local/bin/python3 && \\\n"
            "    ln -s /usr/local/bin/outbound-only /opt/other/outbound-only && \\\n"
            "    chmod 0755 /usr/local/bin/kubectl\n"
        )
        self.assertEqual(
            _programs_provided([body]),
            {"one", "two", "start-services", "kubectl", "python3"},
        )
        provided = _programs_provided(_proxy_stage_bodies())
        self.assertLessEqual(
            {
                "envoy",
                "k8s-event-watcher",
                "drift-detector",
                "start-services",
                "kubectl",
                "python3",
                "a2a",
            },
            provided,
        )
        # `curator` is copied into the agent image beside a2a, and not here.
        self.assertNotIn("curator", provided)


class KubectlPinTest(unittest.TestCase):
    def test_the_broker_and_the_sandbox_pin_the_same_kubectl(self) -> None:
        proxy = _stage_body(DOCKERFILE.read_text(encoding="utf-8"), PROXY_TOOLS_STAGE)
        sandbox = SANDBOX_DOCKERFILE.read_text(encoding="utf-8")
        for name in KUBECTL_ARGS:
            with self.subTest(arg=name):
                self.assertEqual(_arg(proxy, name), _arg(sandbox, name))


# The first Google Cloud CLI release whose Go binaries (gke-gcloud-auth-plugin,
# gcloud-crc32c) come from a Go release that has the correction for
# CVE-2026-97040. No scan in this repository reports that CVE, so this floor
# is the only check that fails when the pin moves back.
GCLOUD_VERSION_ARG = "GCLOUD_VERSION"
GCLOUD_VERSION_FLOOR = (595, 0, 0)


class GcloudPinTest(unittest.TestCase):
    def test_the_pin_is_at_or_above_the_go_toolchain_floor(self) -> None:
        proxy = _stage_body(DOCKERFILE.read_text(encoding="utf-8"), PROXY_TOOLS_STAGE)
        pin = tuple(int(part) for part in _arg(proxy, GCLOUD_VERSION_ARG).split("."))
        self.assertGreaterEqual(pin, GCLOUD_VERSION_FLOOR)


# The Ubuntu packages of the tools stage. `apt-get install` does not move a
# package the base already holds, so every persistent apt-install RUN must
# upgrade first, on the same package lists, and name DEBIAN_SNAPSHOT so a
# cached build rebuilds when the date moves. A RUN that installs only
# `python3-pip` and purges it with `--auto-remove` in the same RUN leaves no
# apt package behind and is exempt.
APT_UPDATE = "apt-get update"
APT_UPGRADE = "apt-get upgrade"
APT_INSTALL = "apt-get install"
# An install however its options are placed, an option with its argument as a
# second word included: `apt-get -o Key=Value install` is one too.
APT_INSTALL_RE = re.compile(r"apt-get(?:\s+[^&|;\s]+)*\s+install(?=\s|$)")
TRANSIENT_PIP_INSTALL_RE = re.compile(
    r"(?:^|&&\s*)(?:DEBIAN_FRONTEND=noninteractive\s+)?apt-get\s+install\s+-y\s+--no-install-recommends\s+python3-pip(?=\s*(?:&&|$))"
)
TRANSIENT_PIP_PURGE_RE = re.compile(
    r"(?:^|&&\s*)(?:DEBIAN_FRONTEND=noninteractive\s+)?apt-get\s+purge\s+-y\s+--auto-?remove\s+python3-pip(?=\s*(?:&&|$))"
)
STEP_END = " && \\\n"
# The upgrade as the RUN must write it: answered yes, and the next command
# only on its success.
APT_UPGRADE_STEP = (
    "DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends"
    + STEP_END
)
# `upgrade` leaves out a package on hold, and an update that needs a new
# package. The two commands after it fail the RUN on either, each in full: a
# guard that prints and does not exit holds nothing.
HOLD_CHECK = 'test -z "$(apt-mark showhold)"' + STEP_END
KEPT_BACK_CHECK = (
    'simulated="$(apt-get -s dist-upgrade)"' + STEP_END + "    "
    "if printf '%s\\n' \"${simulated}\" | grep -q '^Inst'; "
    'then echo "the upgrade kept a package back" >&2; exit 1; fi' + STEP_END
)
KEPT_BACK_EXIT = "exit 1; "
SNAPSHOT_ARG = "DEBIAN_SNAPSHOT"
SNAPSHOT_REFERENCE = "${" + SNAPSHOT_ARG + "}"
NOT_FOUND = -1
LAST_COMMAND = "mkdir -p /etc/envoy"
# The update before the RUN's second install, of the Google Cloud CLI.
SECOND_UPDATE = "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install"


def _is_transient_pip_install(run: str) -> bool:
    """True only when a RUN installs python3-pip alone and purges it with --auto-remove in the same RUN."""
    flat = re.sub(r"\s+", " ", run.replace(CONTINUATION, " "))
    installs = list(APT_INSTALL_RE.finditer(flat))
    if len(installs) != 1:
        return False
    pip_install = TRANSIENT_PIP_INSTALL_RE.search(flat)
    pip_purge = TRANSIENT_PIP_PURGE_RE.search(flat)
    return bool(pip_install and pip_purge and pip_install.end() < pip_purge.start())


def _apt_layer_problems(stage: str) -> list[str]:
    """What is wrong with the stage's apt RUNs; empty when each persistent install upgrades first."""
    runs = [
        run
        for run in RUN_RE.findall(stage)
        if APT_INSTALL_RE.search(run) and not _is_transient_pip_install(run)
    ]
    if not runs:
        return ["the stage has no RUN that installs packages with apt-get"]
    problems = []
    for run in runs:
        install = APT_INSTALL_RE.search(run).start()
        steps = [
            run.find(step)
            for step in (APT_UPDATE, APT_UPGRADE_STEP, HOLD_CHECK, KEPT_BACK_CHECK)
        ]
        if NOT_FOUND in steps or steps != sorted(steps) or steps[-1] > install:
            problems.append(
                "an apt-get install RUN does not update, upgrade, and fail on a"
                " held or kept-back package, in that order, before its first install"
            )
        if SNAPSHOT_REFERENCE not in run:
            problems.append(
                f"an apt-get install RUN does not name {SNAPSHOT_REFERENCE}"
            )
        declared = re.search(rf"^ARG {SNAPSHOT_ARG}$", stage, re.MULTILINE)
        if not declared or declared.start() > stage.find(run):
            problems.append(
                f"the stage does not declare ARG {SNAPSHOT_ARG} before the RUN"
            )
    return problems


class DebianUpgradeTest(unittest.TestCase):
    def _stage(self) -> str:
        return _stage_body(DOCKERFILE.read_text(encoding="utf-8"), PROXY_TOOLS_STAGE)

    def test_the_tools_stage_upgrades_before_it_installs(self) -> None:
        self.assertEqual(_apt_layer_problems(self._stage()), [])

    def test_the_check_fails_on_a_stage_that_breaks_it(self) -> None:
        stage = self._stage()
        guarded_upgrade = (
            APT_UPGRADE_STEP + "    " + HOLD_CHECK + "    " + KEPT_BACK_CHECK
        )
        self.assertIn(guarded_upgrade, stage)
        without_upgrade = stage.replace(guarded_upgrade + "    ", "")
        moved_to_the_end = without_upgrade.replace(
            LAST_COMMAND, guarded_upgrade + "    " + LAST_COMMAND
        )
        # After the first install, written with its options first, and before
        # the second: only a search that reads `apt-get -y install` as an
        # install sees that the upgrade is late.
        self.assertIn(SECOND_UPDATE, without_upgrade)
        moved_between_the_installs = without_upgrade.replace(
            APT_INSTALL + " -y", "apt-get -y install", 1
        ).replace(SECOND_UPDATE, guarded_upgrade + "    " + SECOND_UPDATE)
        broken = {
            "no upgrade": stage.replace(APT_UPGRADE, "apt-get check"),
            "upgrade after install": moved_to_the_end,
            "upgrade after a first install with its options first": moved_between_the_installs,
            "upgrade after a first install with a two-word option first": without_upgrade.replace(
                APT_INSTALL + " -y", "apt-get -o APT::Get::Assume-Yes=true install", 1
            ).replace(SECOND_UPDATE, guarded_upgrade + "    " + SECOND_UPDATE),
            "upgrade before the update": stage.replace(
                APT_UPDATE + STEP_END + "    " + APT_UPGRADE_STEP,
                APT_UPGRADE_STEP + "    " + APT_UPDATE + STEP_END,
            ),
            "hold check after the kept-back check": stage.replace(
                HOLD_CHECK + "    " + KEPT_BACK_CHECK,
                KEPT_BACK_CHECK + "    " + HOLD_CHECK,
            ),
            "upgrade that cannot fail the RUN": stage.replace(
                APT_UPGRADE_STEP, "{ apt-get upgrade -y || true; }" + STEP_END
            ),
            "simulated upgrade": stage.replace(
                APT_UPGRADE_STEP, "apt-get upgrade -s" + STEP_END
            ),
            "no hold check": stage.replace("    " + HOLD_CHECK, ""),
            "no kept-back check": stage.replace("    " + KEPT_BACK_CHECK, ""),
            "kept-back check that does not exit": stage.replace(KEPT_BACK_EXIT, ""),
            "no date in the RUN": stage.replace(SNAPSHOT_REFERENCE, "today"),
            "no ARG": stage.replace(f"ARG {SNAPSHOT_ARG}\n", ""),
            "ARG after the RUN": stage.replace(f"ARG {SNAPSHOT_ARG}\n", "")
            + f"ARG {SNAPSHOT_ARG}\n",
            "no install": stage.replace(APT_INSTALL, "apt-get check"),
            "transient pip RUN installs another package": stage.replace(
                "install -y --no-install-recommends python3-pip",
                "install -y --no-install-recommends python3-pip jq",
            ),
            "transient pip RUN does not purge pip": stage.replace(
                "apt-get purge -y --auto-remove python3-pip", "true"
            ),
            "transient pip RUN purges without auto-remove": stage.replace(
                "apt-get purge -y --auto-remove python3-pip",
                "apt-get purge -y python3-pip",
            ),
        }
        for name, text in broken.items():
            with self.subTest(name):
                self.assertNotEqual(stage, text)
                self.assertNotEqual(_apt_layer_problems(text), [])


# A download in the image's stages, as curl writes it, and the check that must
# follow it in the same RUN: the file's digest, read from a variable.
CURL_OUTPUT_RE = re.compile(r"\bcurl\b[^&|;]*?\s-o\s+(\S+)")
CHECKSUM_CHECK = r'echo\s+"\$\{{(\w+)\}}\s+{path}"\s*\|\s*sha256sum\s+-c\s+-'
SHA256_RE = re.compile(r"[0-9a-f]{64}")
# The one download with no digest: the key apt verifies the gcloud packages
# with. apt checks the packages against it; nothing pins the key itself.
DOWNLOADS_WITHOUT_A_DIGEST = frozenset({"/usr/share/keyrings/cloud.google.asc"})
# The binaries the image downloads, by the variable their check reads, and the
# architectures the build has a digest for.
CHECKED_DOWNLOADS = {
    "/usr/local/bin/kubectl": "KUBECTL_SHA256",
}
PINNED_ARCHES = ("amd64", "arm64")
ARCH_ARM = r"^\s*{arch}\)(.*?);;"
ROOT_USERS = frozenset({"root", "0"})
USER_RE = re.compile(r"^USER\s+(\S+)", re.MULTILINE)


def _downloads(stage: str) -> dict[str, str | None]:
    """Each file curl writes in a stage, with the variable its digest check reads.

    None when no `sha256sum -c` on that file follows the download in the same
    instruction: a check in a later RUN runs after the layer is written.
    """
    found: dict[str, str | None] = {}
    for instruction in re.split(
        r"^(?=[A-Z]+\s)", stage.replace("\\\n", " "), flags=re.MULTILINE
    ):
        for match in CURL_OUTPUT_RE.finditer(instruction):
            path = match.group(1)
            check = re.search(
                CHECKSUM_CHECK.format(path=re.escape(path)), instruction[match.end() :]
            )
            found[path] = check.group(1) if check else None
    return found


def _last_user(stage: str) -> str | None:
    users = USER_RE.findall(stage)
    return users[-1] if users else None


# curl is a build tool of the image. proxy-tools removes it, with the library
# that only curl uses, after a simulation that fails if a third package would
# go. The last RUN of the credential-proxy stage looks at the filesystem that
# ships, so a curl that comes back by any route after the removal stops the
# build; this file holds only that the two RUNs are there.
CURL_PURGE = "apt-get purge -y curl libcurl4t64"
CURL_PURGE_SIMULATION = "apt-get -s purge curl libcurl4t64"
CURL_PURGE_ONLY = 'if [ "${removed}" != "curl libcurl4t64 " ]; then'
GIT_TRANSPORT_CHECK = 'libraries="$(ldd /usr/lib/git-core/git-remote-https)"'
CURL_ABSENT_CHECK = (
    "if command -v curl >/dev/null 2>&1 || dpkg-query -W -f='${db:Status-Abbrev}${Package}\\n'"
    " | grep -E '^ii +(curl|libcurl4.*)$' >&2; then"
)
CONTINUATION = "\\\n"


def _last_run(stage: str) -> str:
    runs = RUN_RE.findall(stage)
    return re.sub(r"\s+", " ", runs[-1].replace(CONTINUATION, " ")) if runs else ""


def _curl_problems(tools: str, final: str) -> list[str]:
    """What lets curl stay in the image; empty when the stages remove it and look."""
    problems = []
    removal = _last_run(tools)
    steps = [removal.find(step) for step in (CURL_PURGE_SIMULATION, CURL_PURGE_ONLY, CURL_PURGE, GIT_TRANSPORT_CHECK)]
    if NOT_FOUND in steps or steps != sorted(steps):
        problems.append(
            "the last RUN of proxy-tools does not simulate the removal of curl, stop on a"
            " third package, remove curl, and check the HTTPS transport of git, in that order"
        )
    if CURL_ABSENT_CHECK not in _last_run(final):
        problems.append("the last RUN of credential-proxy does not fail on a curl in the image")
    return problems


class CurlLeavesTheImageTest(unittest.TestCase):
    """Nothing in the container runs curl, so the image does not keep it."""

    def setUp(self) -> None:
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.tools = _stage_body(text, PROXY_TOOLS_STAGE)
        self.final = _stage_body(text, PROXY_TARGET)

    def test_the_stages_remove_curl_and_look_at_the_image_that_ships(self) -> None:
        self.assertEqual(_curl_problems(self.tools, self.final), [])

    def test_the_check_reports_a_removal_or_a_look_that_is_gone(self) -> None:
        later = "RUN true\n"
        broken = {
            "no removal": (self.tools.replace(CURL_PURGE, "true"), self.final),
            "no simulation": (self.tools.replace(CURL_PURGE_SIMULATION, "true"), self.final),
            "a removal that can take a third package": (self.tools.replace(CURL_PURGE_ONLY, "if false; then"), self.final),
            "no check of git": (self.tools.replace(GIT_TRANSPORT_CHECK, 'libraries=""'), self.final),
            "a RUN after the removal": (self.tools + later, self.final),
            "no look at the image": (self.tools, self.final.replace(CURL_ABSENT_CHECK, "if false; then")),
            "a RUN after the look": (self.tools, self.final + later),
        }
        for name, (tools, final) in broken.items():
            with self.subTest(name):
                self.assertNotEqual((tools, final), (self.tools, self.final))
                self.assertNotEqual(_curl_problems(tools, final), [])


class DownloadsAreVerifiedTest(unittest.TestCase):
    """The image holds every credential: no binary reaches it unverified."""

    def setUp(self) -> None:
        self.tools = _stage_body(
            DOCKERFILE.read_text(encoding="utf-8"), PROXY_TOOLS_STAGE
        )
        self.final = _stage_body(DOCKERFILE.read_text(encoding="utf-8"), PROXY_TARGET)

    def test_every_download_is_checked_against_a_digest(self) -> None:
        downloads = {**_downloads(self.tools), **_downloads(self.final)}
        for path, variable in CHECKED_DOWNLOADS.items():
            with self.subTest(path=path):
                self.assertEqual(downloads.get(path), variable)
        unchecked = {path for path, variable in downloads.items() if variable is None}
        self.assertEqual(unchecked, set(DOWNLOADS_WITHOUT_A_DIGEST))

    def test_each_architecture_checks_against_its_own_pinned_digest(self) -> None:
        digests: dict[str, set[str]] = {}
        for variable in CHECKED_DOWNLOADS.values():
            for arch in PINNED_ARCHES:
                with self.subTest(variable=variable, arch=arch):
                    arg = f"{variable}_{arch.upper()}"
                    digest = _arg(self.tools, arg)
                    self.assertRegex(digest, f"^{SHA256_RE.pattern}$")
                    digests.setdefault(variable, set()).add(digest)
                    arm = re.search(
                        ARCH_ARM.format(arch=arch), self.tools, re.MULTILINE | re.DOTALL
                    )
                    self.assertIsNotNone(arm, f"no case arm for {arch}")
                    self.assertIn(f'{variable}="${{{arg}}}"', arm.group(1))
            self.assertEqual(
                len(digests[variable]),
                len(PINNED_ARCHES),
                f"{variable}: two architectures share a digest",
            )

    def test_an_architecture_without_a_digest_stops_the_build(self) -> None:
        self.assertRegex(self.tools, r"\*\)[^\n]*exit 1")

    def test_a_download_without_its_check_is_reported(self) -> None:
        stage = 'RUN curl -fsSL -o /usr/local/bin/tool "https://example.invalid/tool" && \\\n    chmod 0755 /usr/local/bin/tool\n'
        self.assertEqual(_downloads(stage), {"/usr/local/bin/tool": None})

    def test_a_check_in_a_later_instruction_does_not_count(self) -> None:
        stage = (
            'RUN curl -fsSL -o /tmp/tool "https://example.invalid/tool"\n'
            'RUN echo "${TOOL_SHA256}  /tmp/tool" | sha256sum -c -\n'
        )
        self.assertEqual(_downloads(stage), {"/tmp/tool": None})

    def test_a_check_on_another_file_does_not_count(self) -> None:
        stage = (
            'RUN curl -fsSL -o /tmp/a "https://example.invalid/a" && \\\n'
            '    curl -fsSL -o /tmp/b "https://example.invalid/b" && \\\n'
            '    echo "${B_SHA256}  /tmp/b" | sha256sum -c -\n'
        )
        self.assertEqual(_downloads(stage), {"/tmp/a": None, "/tmp/b": "B_SHA256"})


class ImageRunsAsNonRootTest(unittest.TestCase):
    def test_the_last_user_of_the_image_is_not_root(self) -> None:
        final = _stage_body(DOCKERFILE.read_text(encoding="utf-8"), PROXY_TARGET)
        user = _last_user(final)
        self.assertIsNotNone(
            user,
            "the credential-proxy stage sets no USER, so it runs as its base's root",
        )
        self.assertNotIn(user.split(":")[0], ROOT_USERS)

    def test_the_walk_reads_the_last_user_and_a_missing_one(self) -> None:
        self.assertEqual(_last_user("USER 10000:10000\nRUN true\nUSER root\n"), "root")
        self.assertIsNone(_last_user("RUN true\n"))


if __name__ == "__main__":
    unittest.main()
