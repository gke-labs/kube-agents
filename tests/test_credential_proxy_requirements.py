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
import dataclasses
import functools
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
# from this image (OPERATOR_JOB_ENTRY_MODULES), plus Session KV
# (SESSION_KV_ENTRY_MODULES). Nothing in this image starts Session KV: the agent
# container runs it. It is an entry so that its imports stay within what this
# image holds, and it can run from this image too. The import closure starts
# from these.
OPERATOR_JOB_ENTRY_MODULES = ("scope_publisher",)
SESSION_KV_ENTRY_MODULES = ("session_kv_server",)
ENTRY_MODULES = (
    "credential_proxy",
    "wif_credentials",
    "audit_report_store",
    "findings_key",
    "findings_listener",
    "github_token_refresh",
    "git_credential_token_file",
    *OPERATOR_JOB_ENTRY_MODULES,
    *SESSION_KV_ENTRY_MODULES,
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
# the publisher creates no profile. Session KV reaches three more files this way:
# kanban_block_recheck, of which kanban_board_health takes constants and
# plain_age, never the recheck that writes the board through Hermes;
# slack_relay_patch, of which slack_blocks_post takes relayed_slack_error, never
# install, which patches the Hermes gateway, nor is_silent_text; and stall_watch,
# of which it takes card_for_session and kanban (and that recheck the sandbox
# hop), never run_as_script, the helpers profile's script-run task: that imports
# helper_state, and with it report_status, two files a2a/Dockerfile.worker ships.
SCRIPTS = "agents/platform/scripts/"
UNTAKEN_IMPORTS = frozenset({
    ("fleet_scope_targets", SCRIPTS + "sa_role_watch.py"),
    ("report_status", SCRIPTS + "sa_role_watch.py"),
    ("otel_config", SCRIPTS + "cluster_agent_profile.py"),
    ("profile_overlay", SCRIPTS + "cluster_agent_profile.py"),
    ("profile_plugins", SCRIPTS + "cluster_agent_profile.py"),
    ("terminal_env_pin", SCRIPTS + "cluster_agent_profile.py"),
    ("hermes_cli", SCRIPTS + "kanban_block_recheck.py"),
    ("gateway", SCRIPTS + "slack_relay_patch.py"),
    ("plugins", SCRIPTS + "slack_relay_patch.py"),
    ("slack_bolt", SCRIPTS + "slack_relay_patch.py"),
    ("helper_state", SCRIPTS + "stall_watch.py"),
})
# The pairs whose proof is the broker's own use of sa_role_watch
# (test_the_broker_derivation_takes_no_untaken_path): the broker holds that
# module as a value, which the proof over the whole closure cannot follow.
BROKER_DERIVATION_PAIRS = frozenset({
    ("fleet_scope_targets", SCRIPTS + "sa_role_watch.py"),
    ("report_status", SCRIPTS + "sa_role_watch.py"),
})
# Each other pair, with the functions of its file that hold the import. No
# other place of the file may import the name, and no entry of the closure may
# run one of these functions (UntakenPlacesTest).
UNTAKEN_PLACES = {
    ("otel_config", SCRIPTS + "cluster_agent_profile.py"): ("_pin_otel_endpoint",),
    ("profile_overlay", SCRIPTS + "cluster_agent_profile.py"): ("_create_profile",),
    ("profile_plugins", SCRIPTS + "cluster_agent_profile.py"): ("_create_profile",),
    ("terminal_env_pin", SCRIPTS + "cluster_agent_profile.py"): ("_pin_terminal_env",),
    ("hermes_cli", SCRIPTS + "kanban_block_recheck.py"): (
        "_board_connect",
        "_default_append_event",
        "_default_unblock",
    ),
    ("gateway", SCRIPTS + "slack_relay_patch.py"): ("install",),
    ("plugins", SCRIPTS + "slack_relay_patch.py"): ("is_silent_text",),
    ("slack_bolt", SCRIPTS + "slack_relay_patch.py"): ("install",),
    ("helper_state", SCRIPTS + "stall_watch.py"): ("run_as_script",),
}

# Imports that a function of the closure does run, of a module this image does
# not hold, where the failed import is caught. Each entry is one place: the
# module as the import names it, the file, and the function that holds the
# import. An import of the same module at any other place of the closure is
# reported as any other import is. The value is how the place is proven
# (CallSiteGuardedImportsTest) and why the module is absent.
#   IN_A_TRY: the import statement is in a `try` that catches a failed import.
#   EACH_WAY_IN_A_TRY: every call of the function in the closure is in such a
#   `try`, or in a function of which the same holds.
IN_A_TRY = "in-a-try"
EACH_WAY_IN_A_TRY = "each-way-in-a-try"
# Why the image does not hold the module: it is a part of Hermes; it is loaded
# from the data volume at run time; it is a package the image does not install.
REASON_HERMES = "hermes"
REASON_DATA_VOLUME = "data-volume"
REASON_PACKAGE_NOT_INSTALLED = "package-not-installed"
CALL_SITE_GUARDED_IMPORTS = {
    ("dotenv", SCRIPTS + "session_kv_server.py", "_load_dotenv_ignoring_operator_switches"): (
        IN_A_TRY,
        REASON_PACKAGE_NOT_INSTALLED,
    ),
    ("hermes_cli", SCRIPTS + "session_kv_server.py", "_hermes_kanban"): (EACH_WAY_IN_A_TRY, REASON_HERMES),
    ("hermes_cli.sqlite_safe_read", SCRIPTS + "session_kv_server.py", "_hermes_kanban"): (IN_A_TRY, REASON_HERMES),
    ("hermes_constants", SCRIPTS + "session_kv_server.py", "_card_stop_state_db"): (IN_A_TRY, REASON_HERMES),
    ("hermes_cli.kanban", SCRIPTS + "stall_watch.py", "kanban"): (EACH_WAY_IN_A_TRY, REASON_HERMES),
    ("report_status", SCRIPTS + "board_snapshot.py", "_fleet_audit_modules"): (EACH_WAY_IN_A_TRY, REASON_DATA_VOLUME),
    ("audit_report", SCRIPTS + "board_snapshot.py", "_fleet_audit_modules"): (IN_A_TRY, REASON_DATA_VOLUME),
}
# The exceptions whose handler catches a failed import.
IMPORT_FAILURE_HANDLERS = frozenset({"ImportError", "ModuleNotFoundError", "Exception", "BaseException"})
MAIN_GUARD = "__main__"
# Raised in a handler, it is the answer of a route (FastAPI turns it into the
# status), not a failure that goes on to the caller.
ANSWERING_EXCEPTIONS = frozenset({"HTTPException"})
# What runs later than the place it stands at: the body of a function or of a
# lambda, and a generator expression.
_RUNS_LATER = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.GeneratorExp)
# The module itself, where a name of it is expected: it can reach each name.
WHOLE_MODULE = "*"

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


@dataclasses.dataclass(frozen=True)
class _Use:
    """One import, or one name or attribute that is read, with where it stands."""

    node: ast.AST
    # The innermost function around it; "" at module level and in a class body.
    function: str
    # The top-level definition around it; "" outside one.
    top: str
    # In the body of a `try`, of the same function, that catches a failed import.
    guarded: bool
    # It is what a call calls.
    called: bool
    # It is the object an attribute is read from (`value` in `value.attr`).
    owner: bool
    # The innermost `def` whose body holds it; "" where the import of the file runs it.
    scope: str = ""
    # How many bodies that run later are around it: 1 in the own body of a top-level function.
    depth: int = 0
    # A class body is around it: a method is no top-level function, whatever its name.
    in_class: bool = False


def _raises_on(handler: ast.ExceptHandler) -> bool:
    """Whether the handler's own body raises: the failure then goes on to the caller.

    A raise of ANSWERING_EXCEPTIONS is the answer of a route, not a failure
    that goes on; the read does not check that the function is a route. A
    raise in a function inside the handler does not count. A handler that
    ends the failure with no `raise` statement of its own, such as a call
    that raises or exits, reads as one that catches.
    """
    todo: list[ast.AST] = list(handler.body)
    while todo:
        node = todo.pop()
        if isinstance(node, _RUNS_LATER):
            continue
        if isinstance(node, ast.Raise):
            raised = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if not (isinstance(raised, ast.Name) and raised.id in ANSWERING_EXCEPTIONS):
                return True
        todo += list(ast.iter_child_nodes(node))
    return False


def _import_failure_handler(node: ast.Try) -> ast.ExceptHandler | None:
    """The handler that takes a failed import: the first one that names it."""
    for handler in node.handlers:
        kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        if any(kind is None or (isinstance(kind, ast.Name) and kind.id in IMPORT_FAILURE_HANDLERS) for kind in kinds):
            return handler
    return None


def _catches_a_failed_import(node: ast.Try) -> bool:
    """Whether the handler that takes a failed import ends it there."""
    handler = _import_failure_handler(node)
    return handler is not None and not _raises_on(handler)


@functools.cache
def _uses(tree: ast.Module) -> list[_Use]:
    """Every import, and every name or `name.attr` read, of one file.

    Only the body of a function runs later. Its decorators and its default
    values run where the definition stands, and so does a class body.
    """
    found: list[_Use] = []

    def visit(
        node: ast.AST,
        function: str,
        scope: str,
        depth: int,
        top: str,
        guarded: bool,
        called: bool,
        owner: bool,
        in_class: bool,
    ) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)) or (
            isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load)
        ):
            found.append(_Use(node, function, top, guarded, called, owner, scope, depth, in_class))
        later = isinstance(node, _RUNS_LATER)
        for field, value in ast.iter_fields(node):
            # A `try` around a definition does not guard its body, which runs later.
            inside = later and (field == "body" or isinstance(node, ast.GeneratorExp))
            child_guarded = guarded and not inside
            if isinstance(node, ast.Try) and field == "body":
                # The handler that takes the failure decides: it ends it, or
                # it raises, and then a `try` further out sees another failure.
                handler = _import_failure_handler(node)
                child_guarded = not _raises_on(handler) if handler is not None else child_guarded
            for child in value if isinstance(value, list) else [value]:
                if not isinstance(child, ast.AST):
                    continue
                visit(
                    child,
                    getattr(node, "name", f"<{type(node).__name__}>") if inside else function,
                    node.name if inside and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else scope,
                    depth + 1 if inside else depth,
                    top,
                    child_guarded,
                    isinstance(node, ast.Call) and field == "func",
                    isinstance(node, ast.Attribute) and field == "value",
                    in_class or (isinstance(node, ast.ClassDef) and field == "body"),
                )

    for statement in tree.body:
        name = statement.name if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else ""
        visit(statement, "", "", 0, name, False, False, False, False)
    return found


def _imported_at(tree: ast.Module, rel: str) -> list[tuple[str, int, str]]:
    """Each import of a file the walk follows or reports: the module, the line, the function.

    Left out: an untaken import, by the first part of its name and the file
    (UNTAKEN_IMPORTS), and a call-site guarded import, by its module, the file
    and the top-level function whose own body holds it
    (CALL_SITE_GUARDED_IMPORTS). The same import in a method or in a function
    inside that function is not left out.
    """
    found = []
    for use in _uses(tree):
        for module in _imported_modules(use.node):
            if (module.split(".")[0], rel) in UNTAKEN_IMPORTS:
                continue
            if (module, rel, use.function) in CALL_SITE_GUARDED_IMPORTS and _in_own_body_of_top_level(use):
                continue
            found.append((module, use.node.lineno, use.function))
    return found


def _in_own_body_of_top_level(use: _Use) -> bool:
    """In the own body of a top-level function: not in a method, nor in a function, a lambda or a generator in it.

    A class of the same name around a method of that name is no top-level function.
    """
    return use.depth == 1 and use.function == use.top == use.scope and not use.in_class


def _untaken_holders(tree: ast.Module, module: str) -> set[str]:
    """The top-level functions of one file whose own body holds an import of `module`, by the first part of its name.

    An import at any other place of the file (module level, a class body, a
    method, a function inside a function) gives "", which no pair names.
    """
    return {
        use.function if _in_own_body_of_top_level(use) else ""
        for use in _uses(tree)
        for name in _imported_modules(use.node)
        if name.split(".")[0] == module
    }


# A closure: each local module with its files, as (path from the repository
# root, parsed source).
Closure = dict[str, list[tuple[str, ast.Module]]]


@functools.cache
def _closure() -> Closure:
    """The local modules the entries import, at any depth, each parsed once."""
    local = _local_modules()
    closure: Closure = {}
    queue = list(ENTRY_MODULES)
    while queue:
        name = queue.pop()
        if name in closure or name not in local:
            continue
        closure[name] = [
            (path.relative_to(REPO_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
            for path in _module_files(local[name])
        ]
        for rel, tree in closure[name]:
            queue += [module.split(".")[0] for module, _, _ in _imported_at(tree, rel)]
    return closure


def _third_party_imports() -> dict[str, str]:
    """Every non-stdlib, non-local module the closure imports, with one site.

    Every import statement counts, at any depth: the broker imports its client
    libraries inside the functions that need them, so a module-level walk would
    see almost none of them.
    """
    local = _local_modules()
    found: dict[str, str] = {}
    for files in _closure().values():
        for rel, tree in files:
            for module, line, _ in _imported_at(tree, rel):
                top = module.split(".")[0]
                if top not in local and top not in sys.stdlib_module_names:
                    found.setdefault(module, f"{rel}:{line}")
    return found


def _top_level(tree: ast.Module) -> dict[str, ast.AST]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }


def _names_read(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _is_main_guard(node: ast.AST) -> bool:
    """`if __name__ == "__main__":`, whose body runs only when the file is the program."""
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        and len(node.test.ops) == 1
        and isinstance(node.test.ops[0], ast.Eq)
        and isinstance(node.test.comparators[0], ast.Constant)
        and node.test.comparators[0].value == MAIN_GUARD
    )


def _runs_its_body_later(node: ast.AST) -> bool:
    """A coroutine or a generator function: a call of it runs no line of its body."""
    if isinstance(node, ast.AsyncFunctionDef):
        return True
    todo = list(ast.iter_child_nodes(node))
    while todo:
        child = todo.pop()
        if isinstance(child, (ast.Yield, ast.YieldFrom)):
            return True
        if not isinstance(child, _RUNS_LATER + (ast.ClassDef,)):
            todo += list(ast.iter_child_nodes(child))
    return False


@functools.cache
def _bindings(tree: ast.Module, module: str) -> dict[str, tuple[dict[str, set[str]], set[str]]]:
    """How a file names `module`, by the top-level definition that holds the import ("" at module level).

    For each: the file's own name for the names it takes, and its names for
    the module itself. One own name can stand for more than one name of the
    module (two imports in the branches of an `if`): it is each of them. An
    import in a definition names the module there alone, unless a `global`
    statement of the definition names it; one at module level names it in
    the whole file. `from module import *` is read as the module itself.
    """
    found: dict[str, tuple[dict[str, set[str]], set[str]]] = {}
    for statement in tree.body:
        top = statement.name if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else ""
        shared = {name for node in ast.walk(statement) if isinstance(node, ast.Global) for name in node.names}
        for node in ast.walk(statement):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module:
                for alias in node.names:
                    own = alias.asname or alias.name
                    taken, aliases = found.setdefault("" if own in shared else top, ({}, set()))
                    if alias.name == WHOLE_MODULE:
                        aliases.add(WHOLE_MODULE)
                    else:
                        taken.setdefault(own, set()).add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == module:
                        own = alias.asname or alias.name
                        found.setdefault("" if own in shared else top, ({}, set()))[1].add(own)
    return found


def _direct_references(closure: Closure, module: str, names: frozenset[str]) -> list[tuple[str, str, _Use, str]]:
    """Each place of the closure that reads one of `names`, top-level names of `module`, by the module's own name.

    Each is (the module of the place, its file, the use, the name). In another
    file a name is found through the file's imports of `module`; the module
    held as a value, which can reach every name, is reported as WHOLE_MODULE.
    In the module's own file a name is found by itself.
    """
    found = []
    for reader, files in closure.items():
        for rel, tree in files:
            if reader == module:
                found += [
                    (reader, rel, use, use.node.id)
                    for use in _uses(tree)
                    if isinstance(use.node, ast.Name) and use.node.id in names
                ]
                continue
            bindings = _bindings(tree, module)
            if not bindings:
                continue
            for top, (_, aliases) in bindings.items():
                if WHOLE_MODULE in aliases:
                    found.append((reader, rel, _Use(tree, "", top, False, False, False), WHOLE_MODULE))
            file_taken, file_aliases = bindings.get("", ({}, set()))
            for use in _uses(tree):
                node = use.node
                if (
                    use.top
                    and not use.scope
                    and (
                        (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module)
                        or (isinstance(node, ast.Import) and any(alias.name == module for alias in node.names))
                    )
                ):
                    # An import in a class body: the name is read through the class.
                    found.append((reader, rel, use, WHOLE_MODULE))
                local_taken, local_aliases = bindings.get(use.top, ({}, set())) if use.top else ({}, set())
                aliases = file_aliases | local_aliases
                # The name of the file and the name of the definition: a read can be either.
                held = (
                    (file_taken.get(node.id, set()) | local_taken.get(node.id, set())) & names
                    if isinstance(node, ast.Name)
                    else set()
                )
                if held:
                    found += [(reader, rel, use, name) for name in sorted(held)]
                elif isinstance(node, ast.Name) and node.id in aliases and not use.owner:
                    found.append((reader, rel, use, WHOLE_MODULE))
                elif (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in aliases
                    and node.attr in names
                ):
                    found.append((reader, rel, use, node.attr))
    return found


def _references(
    closure: Closure, module: str, names: frozenset[str], seen: frozenset = frozenset()
) -> list[tuple[str, str, _Use, str]]:
    """Each place of the closure that reads one of `names` of `module`, also through a module that passes it on.

    A module passes a name on when it imports it at module level: another
    module can then take it from there. A module that imports `module` itself
    at module level passes the whole module on: a read of that name from
    another module is reported as WHOLE_MODULE. A module held as a value is
    taken to reach each name of that module, also a name it passes on, but
    not the modules it imports.
    """
    found = _direct_references(closure, module, names)
    if (module, names) in seen:
        return found
    seen = seen | {(module, names)}
    for other, files in closure.items():
        if other == module:
            continue
        for _, tree in files:
            taken, aliases = _bindings(tree, module).get("", ({}, set()))
            passed_on = {own: held & names for own, held in taken.items() if held & names}
            if passed_on:
                found += [
                    (reader, rel, use, name)
                    for reader, rel, use, own in _references(closure, other, frozenset(passed_on), seen)
                    if reader != other
                    for name in sorted(passed_on.get(own, {WHOLE_MODULE}))
                ]
            handles = frozenset(aliases - {WHOLE_MODULE})
            if handles:
                found += [
                    (reader, rel, use, WHOLE_MODULE)
                    for reader, rel, use, own in _references(closure, other, handles, seen)
                    if reader != other and own in handles
                ]
    return found


def _never_run_problems(
    closure: Closure, entries: tuple[str, ...], module: str, names: frozenset[str], seen: frozenset = frozenset()
) -> list[str]:
    """Why an entry of the closure can run one of `names`, top-level definitions of `module`; none when it cannot.

    A read by name. In the file, every definition that names one of them can
    run it. Nothing that runs at the import of a module may name one: a
    module-level statement, a class body, a decorator, a default value (the
    `__main__` guard aside: the file is no entry). A definition of another
    module that names one, also through a module that passes the name on, can
    run it in turn, and is held to the same, up to the entries. It does not
    see a call through an object, `getattr` or `importlib`, nor the file
    started as a program.
    """
    if (module, names) in seen:
        return []
    if module in entries:
        return [f"{module} is an entry of the closure, which runs {sorted(names)}"]
    if module not in closure or len(closure[module]) != 1:
        return [f"{module} is not one file of the closure"]
    rel, tree = closure[module][0]
    definitions = _top_level(tree)
    reached = set(names)
    grew = True
    while grew:
        grew = False
        for name, node in definitions.items():
            if name not in reached and _names_read(node) & reached:
                reached.add(name)
                grew = True
    under_main_guard = {
        id(n) for statement in tree.body if _is_main_guard(statement) for part in statement.body for n in ast.walk(part)
    }
    problems = []
    carried: dict[str, set[str]] = {}
    for reader, reader_rel, use, name in _references(closure, module, frozenset(reached)):
        where = f"{reader_rel}:{getattr(use.node, 'lineno', 0)}"
        if id(use.node) in under_main_guard:
            continue
        if not use.scope:
            problems.append(f"{where}: {name} of {module} is named where the import of the file runs it")
        elif not use.top:
            problems.append(f"{where}: {name} of {module} is named in a function below a module-level statement")
        elif reader != module:
            carried.setdefault(reader, set()).add(use.top)
    for reader, tops in sorted(carried.items()):
        problems += _never_run_problems(closure, entries, reader, frozenset(tops), seen | {(module, names)})
    return problems


def _open_ways(
    closure: Closure, entries: tuple[str, ...], module: str, function: str, trail: tuple = ()
) -> list[str]:
    """Each way to `function` of `module` on which a failed import in it is not caught; none when each is.

    A read by name, of a top-level function. A call of the function is fine in
    a `try` that catches a failed import; a call outside one is fine when each
    way to the top-level function that holds the call is. Not fine: a call
    where the import of a file runs it, a call in a method or in a function
    inside a function, a lambda or a generator (the read by name does not
    follow those), a function no
    place of the closure calls (a route, a thread's target), callers that
    form a cycle, a coroutine or a generator (its body runs where the result
    is used), the function passed as a value, and its module held as a value
    outside a definition that no entry can run.
    """
    if (module, function) in trail:
        return [f"{module}.{function} calls itself in a cycle"]
    definition = _top_level(closure[module][0][1]).get(function) if len(closure.get(module, [])) == 1 else None
    if not isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return [f"{module}.{function} is not a top-level function of one file of the closure"]
    if _runs_its_body_later(definition):
        return [f"{module}.{function} is a coroutine or a generator: a call in a try does not run its body there"]
    ways = []
    callers = 0
    for reader, rel, use, name in _references(closure, module, frozenset({function})):
        where = f"{rel}:{getattr(use.node, 'lineno', 0)}"
        if name == WHOLE_MODULE:
            if not _in_own_body_of_top_level(use) or _never_run_problems(
                closure, entries, reader, frozenset({use.top})
            ):
                ways.append(f"{where}: {module} is held as a value")
            continue
        if reader == module and use.called and use.function == function and _in_own_body_of_top_level(use):
            continue
        callers += 1
        if not use.called:
            ways.append(f"{where}: {function} is passed as a value")
        elif use.guarded:
            continue
        elif not use.depth:
            ways.append(f"{where}: {function} is called where the import of the file runs it, outside a try")
        elif not _in_own_body_of_top_level(use):
            ways.append(f"{where}: {function} is called outside a try in a method or in a function inside a function")
        else:
            ways += _open_ways(closure, entries, reader, use.function, trail + ((module, function),))
    if not callers:
        ways.append(f"{module}.{function} has no caller in the closure: something else runs it, outside a try")
    return ways


def _sample_closure(sources: dict[str, str]) -> Closure:
    """A closure of sample modules, each one file named after its module."""
    return {name: [(f"{name}.py", ast.parse(source))] for name, source in sources.items()}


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

    def test_the_closure_holds_session_kv_without_the_mcp_server_module(self) -> None:
        # agent_common_server makes the MCP server object, the session manager
        # and the agent opener at its import, and needs the MCP packages, which
        # this image does not hold. No module of the closure imports it or the
        # session manager's module, so no module Session KV imports uses them.
        self.assertLessEqual(set(SESSION_KV_ENTRY_MODULES), set(_closure()))
        self.assertIn("agent_common_env", _closure())
        self.assertFalse({"agent_common_server", "session_manager"} & set(_closure()))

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


class UntakenPlacesTest(unittest.TestCase):
    """No entry of the closure can run a function that holds an untaken import.

    Each proof is a read by name over every module of the closure. It does not
    see a call through an object, `getattr` or `importlib`, nor one of these
    files started as a program.
    """

    def test_every_pair_has_one_proof(self) -> None:
        self.assertEqual(UNTAKEN_IMPORTS, BROKER_DERIVATION_PAIRS | set(UNTAKEN_PLACES))
        self.assertFalse(BROKER_DERIVATION_PAIRS & set(UNTAKEN_PLACES))

    def test_every_untaken_import_is_in_a_function_its_pair_names(self) -> None:
        # A pair leaves out every import of its name in its file, so an import
        # at a new place of the file must fail here.
        for (module, rel), functions in sorted(UNTAKEN_PLACES.items()):
            with self.subTest(module=module, file=rel):
                tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
                self.assertLessEqual(set(functions), set(_top_level(tree)))
                self.assertEqual(_untaken_holders(tree, module), set(functions))

    def test_an_untaken_import_outside_the_own_body_of_a_top_level_function_is_another_place(self) -> None:
        self.assertEqual(_untaken_holders(ast.parse("def install():\n    import absent.part\n"), "absent"), {"install"})
        for name, source in (
            ("a method of the name", "class Helper:\n    def install(self):\n        import absent\n"),
            ("a function of the name inside a function", "def outer():\n    def install():\n        import absent\n"),
            ("a method of the name in a class of the name", "class install:\n    def install(self):\n        import absent\n"),
            ("a function of the name inside the function", "def install():\n    def install():\n        import absent\n"),
            ("module level", "import absent\n"),
            ("a class body", "class install:\n    import absent\n"),
        ):
            with self.subTest(case=name):
                self.assertNotIn("install", _untaken_holders(ast.parse(source), "absent"))

    def test_no_entry_can_run_a_function_that_holds_an_untaken_import(self) -> None:
        # The whole closure, for every entry: each module that imports the
        # file takes only names that cannot run the function, and a definition
        # that can run it is held to the same in the modules that import it.
        for (module, rel), functions in sorted(UNTAKEN_PLACES.items()):
            with self.subTest(module=module, file=rel):
                self.assertEqual(
                    _never_run_problems(_closure(), ENTRY_MODULES, Path(rel).stem, frozenset(functions)), []
                )

    # The samples below hold the proof itself: `seed` holds the import in
    # `_seed`, and `entry` is the one entry.
    SEED = "def _seed():\n    import absent\n\ndef plant():\n    _seed()\n\ndef name_of():\n    return 'x'\n"

    def _problems(self, **sources: str) -> list[str]:
        closure = _sample_closure({"seed": self.SEED, **sources})
        return _never_run_problems(closure, ("entry",), "seed", frozenset({"_seed"}))

    def test_an_entry_that_takes_a_name_that_cannot_run_it_passes(self) -> None:
        self.assertEqual(self._problems(entry="from seed import name_of\n\ndef serve():\n    return name_of()\n"), [])
        self.assertEqual(self._problems(entry="import seed\n\ndef serve():\n    return seed.name_of()\n"), [])

    def test_an_entry_that_takes_a_name_that_runs_it_fails(self) -> None:
        for source in (
            "from seed import plant\n\ndef serve():\n    plant()\n",
            "from seed import plant as p\n\ndef serve():\n    p()\n",
            "import seed as s\n\ndef serve():\n    s.plant()\n",
            "def serve():\n    import seed\n    seed._seed()\n",
        ):
            with self.subTest(source=source):
                self.assertTrue(self._problems(entry=source))

    def test_a_local_name_that_two_imports_give_is_each_of_the_two_names(self) -> None:
        # One local name for two names of the module: a read of it can be either.
        for name, source in (
            (
                "two imports in the branches of an if",
                "ON = True\nif ON:\n    from seed import plant as pick\nelse:\n    from seed import name_of as pick\n\n"
                "def serve():\n    pick()\n",
            ),
            (
                "the later import is the one that cannot run it",
                "from seed import plant as pick\nfrom seed import name_of as pick\n\ndef serve():\n    pick()\n",
            ),
            (
                "a method takes the name again, and another method reads the name of the file",
                "from seed import plant as pick\n\nclass Board:\n    def other(self):\n        from seed import name_of as pick\n"
                "        return pick()\n\n    def run(self):\n        pick()\n",
            ),
        ):
            with self.subTest(case=name):
                self.assertTrue(self._problems(entry=source))
        # Two names that both cannot run it stay fine.
        both_fine = "from seed import name_of as pick\n\ndef serve():\n    from seed import name_of as pick\n    pick()\n"
        self.assertEqual(self._problems(entry=both_fine), [])
        # The same through a module between them, which passes the local name on.
        between = "ON = True\nif ON:\n    from seed import plant as pick\nelse:\n    from seed import name_of as pick\n"
        self.assertTrue(self._problems(between=between, entry="from between import pick\n\ndef serve():\n    pick()\n"))

    def test_an_entry_that_holds_the_module_as_a_value_fails(self) -> None:
        self.assertTrue(self._problems(entry="import seed\n\ndef serve():\n    return seed\n"))
        self.assertTrue(self._problems(entry="from seed import *\n"))

    def test_a_module_between_them_carries_it_to_the_entry(self) -> None:
        # The module in between takes the name in a function, with an alias.
        between = "def lookup():\n    return 1\n\ndef make():\n    import seed as s\n    s.plant()\n"
        self.assertEqual(self._problems(between=between, entry="import between\n\ndef serve():\n    between.lookup()\n"), [])
        self.assertTrue(self._problems(between=between, entry="import between\n\ndef serve():\n    between.make()\n"))
        self.assertTrue(self._problems(between=between, entry="from between import make\n\ndef serve():\n    make()\n"))

    def test_a_module_level_statement_that_names_it_fails_but_for_the_main_guard(self) -> None:
        entry = "import seed\n"
        closure = _sample_closure({"seed": self.SEED + "plant()\n", "entry": entry})
        self.assertTrue(_never_run_problems(closure, ("entry",), "seed", frozenset({"_seed"})))
        closure = _sample_closure({"seed": self.SEED + 'if __name__ == "__main__":\n    plant()\n', "entry": entry})
        self.assertEqual(_never_run_problems(closure, ("entry",), "seed", frozenset({"_seed"})), [])
        self.assertTrue(self._problems(entry="from seed import plant\nplant()\n"))

    def test_an_entry_that_holds_the_import_fails(self) -> None:
        closure = _sample_closure({"entry": self.SEED})
        self.assertTrue(_never_run_problems(closure, ("entry",), "entry", frozenset({"_seed"})))

    def test_a_module_that_passes_the_name_on_carries_it_to_the_entry(self) -> None:
        # The module in between only imports the name, at module level; the
        # entry takes it from there.
        passes_on = "from seed import plant, name_of\n"
        for entry in (
            "from between import plant\n\ndef serve():\n    plant()\n",
            "import between\n\ndef serve():\n    between.plant()\n",
        ):
            with self.subTest(entry=entry):
                self.assertTrue(self._problems(between=passes_on, entry=entry))
        self.assertEqual(self._problems(between=passes_on, entry="from between import name_of\n\ndef serve():\n    name_of()\n"), [])
        # The module in between imports the module itself.
        holds = "import seed\n\ndef lookup():\n    return seed.name_of()\n"
        self.assertTrue(self._problems(between=holds, entry="import between\n\ndef serve():\n    between.seed.plant()\n"))
        self.assertTrue(self._problems(between=holds, entry="from between import seed\n\ndef serve():\n    seed.plant()\n"))
        self.assertEqual(self._problems(between=holds, entry="import between\n\ndef serve():\n    between.lookup()\n"), [])

    def test_a_name_passed_on_under_another_name_is_followed(self) -> None:
        passes_on = "from seed import plant as p\n"
        self.assertTrue(self._problems(between=passes_on, entry="from between import p\n\ndef serve():\n    p()\n"))
        self.assertTrue(self._problems(between=passes_on, entry="import between as b\n\ndef serve():\n    b.p()\n"))
        self.assertEqual(self._problems(between=passes_on, entry="import between as b\n\ndef serve():\n    b.q()\n"), [])
        # Two modules that pass the name to each other end the read.
        again = "from between import p\n"
        self.assertTrue(self._problems(between=passes_on + "from again import p as r\n", again=again, entry="from again import p\n\ndef serve():\n    p()\n"))

    def test_a_name_that_a_global_statement_shares_is_named_in_the_whole_file(self) -> None:
        shared = "def bind():\n    global plant\n    from seed import plant\n\ndef serve():\n    plant()\n"
        self.assertTrue(self._problems(entry=shared))
        self.assertEqual(self._problems(entry=shared.replace("    global plant\n", "")), [])

    def test_an_import_in_a_class_body_is_the_module_held_as_a_value(self) -> None:
        self.assertTrue(self._problems(entry="class Names:\n    from seed import plant\n\ndef serve():\n    Names.plant()\n"))

    def test_the_main_guard_is_set_aside_for_the_file_under_proof_alone(self) -> None:
        guard = 'if __name__ == "__main__":\n    plant()\n'
        between = "from seed import plant\n" + guard
        self.assertTrue(self._problems(between=between, entry="import between\n"))
        # Its `else` and another comparison are not the guard.
        entry = "import seed\n"
        for other in ('if __name__ != "__main__":\n    plant()\n', 'if __name__ == "__main__":\n    pass\nelse:\n    plant()\n'):
            with self.subTest(statement=other):
                closure = _sample_closure({"seed": self.SEED + other, "entry": entry})
                self.assertTrue(_never_run_problems(closure, ("entry",), "seed", frozenset({"_seed"})))

    def test_a_module_held_as_a_value_reaches_its_names_and_not_the_modules_it_imports(self) -> None:
        # The limit of the read by name, held here so that it is a known one.
        passes_on = "from seed import plant\n"
        self.assertTrue(self._problems(between=passes_on, entry="import between\n\ndef serve():\n    return between\n"))
        holds = "import seed\n"
        self.assertEqual(self._problems(between=holds, entry="import between\n\ndef serve():\n    return between\n"), [])

    def test_what_the_import_of_a_file_runs_counts_as_module_level(self) -> None:
        entry = "import seed\n"
        for name, addition in (
            ("a class body", "class Table:\n    rows = plant()\n"),
            ("a decorator", "@_seed\ndef decorated():\n    pass\n"),
            ("a default value", "def helper(value=plant()):\n    return value\n"),
            ("a default value of a method", "class Table:\n    def rows(self, value=plant()):\n        return value\n"),
            ("a generator in a class body", "class Table:\n    rows = list(plant() for _ in range(1))\n"),
            ("a lambda in a class body", "class Table:\n    rows = (lambda: plant())()\n"),
            ("a lambda at module level", "handler = lambda: plant()\n"),
            ("a function below a module-level statement", "if True:\n    def later():\n        plant()\n"),
        ):
            with self.subTest(case=name):
                closure = _sample_closure({"seed": self.SEED + addition, "entry": entry})
                self.assertTrue(_never_run_problems(closure, ("entry",), "seed", frozenset({"_seed"})))
        # The same in a module that takes the name.
        between = "from seed import plant\n\nclass Table:\n    rows = plant()\n"
        self.assertTrue(self._problems(between=between, entry="import between\n"))
        # A method body runs later, as a function body does.
        closure = _sample_closure({"seed": self.SEED + "class Table:\n    def rows(self):\n        return plant()\n", "entry": entry})
        self.assertEqual(_never_run_problems(closure, ("entry",), "seed", frozenset({"_seed"})), [])


class CallSiteGuardedImportsTest(unittest.TestCase):
    """A function of the closure runs each of these imports, and the failed import is caught.

    Each proof is a read by name over every module of the closure. It does not
    see a call through an object, `getattr` or `importlib`.
    """

    def test_every_entry_names_a_proof_and_a_reason(self) -> None:
        for place, (proof, reason) in sorted(CALL_SITE_GUARDED_IMPORTS.items()):
            with self.subTest(place=place):
                self.assertIn(proof, (IN_A_TRY, EACH_WAY_IN_A_TRY))
                self.assertIn(reason, (REASON_HERMES, REASON_DATA_VOLUME, REASON_PACKAGE_NOT_INSTALLED))

    def _imports(self, module: str, rel: str, function: str) -> list[_Use]:
        files = [tree for stem, parts in _closure().items() for path, tree in parts if path == rel]
        self.assertEqual(len(files), 1, f"{rel} is not a file of the closure")
        return [
            use
            for use in _uses(files[0])
            if use.function == function and module in _imported_modules(use.node)
        ]

    def test_every_place_holds_its_import_in_a_function(self) -> None:
        for module, rel, function in sorted(CALL_SITE_GUARDED_IMPORTS):
            with self.subTest(module=module, file=rel, function=function):
                self.assertTrue(function)
                self.assertTrue(self._imports(module, rel, function))

    def test_an_import_in_a_try_is_in_a_try_that_catches_it(self) -> None:
        for (module, rel, function), (proof, _) in sorted(CALL_SITE_GUARDED_IMPORTS.items()):
            if proof != IN_A_TRY:
                continue
            with self.subTest(module=module, file=rel, function=function):
                self.assertTrue(all(use.guarded for use in self._imports(module, rel, function)))

    def test_every_way_to_the_function_is_in_a_try_that_catches_it(self) -> None:
        for (module, rel, function), (proof, _) in sorted(CALL_SITE_GUARDED_IMPORTS.items()):
            if proof != EACH_WAY_IN_A_TRY:
                continue
            with self.subTest(module=module, file=rel, function=function):
                self.assertIn(function, _top_level(ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))))
                self.assertEqual(_open_ways(_closure(), ENTRY_MODULES, Path(rel).stem, function), [])

    def test_the_same_module_at_another_place_is_not_left_out(self) -> None:
        # An entry is one place. The walk still reports the module when another
        # function of the file, or another file, imports it.
        module, rel, function = "hermes_constants", SCRIPTS + "session_kv_server.py", "_card_stop_state_db"
        self.assertIn((module, rel, function), CALL_SITE_GUARDED_IMPORTS)
        source = f"def {function}():\n    import {module}\n\ndef other():\n    import {module}\n\nimport {module}\n"
        tree = ast.parse(source)
        self.assertEqual(_imported_at(tree, rel), [(module, 5, "other"), (module, 7, "")])
        self.assertEqual(len(_imported_at(tree, SCRIPTS + "stall_watch.py")), 3)

    def _guarded(self, source: str) -> list[bool]:
        return [use.guarded for use in _uses(ast.parse(source)) if isinstance(use.node, ast.Import)]

    def test_a_try_guards_its_body_when_a_handler_catches_a_failed_import(self) -> None:
        for handler in ("ImportError", "ModuleNotFoundError", "Exception", "(ValueError, ImportError)"):
            with self.subTest(handler=handler):
                self.assertEqual(self._guarded(f"try:\n    import a\nexcept {handler}:\n    pass\n"), [True])
        self.assertEqual(self._guarded("try:\n    import a\nexcept:\n    pass\n"), [True])
        self.assertEqual(self._guarded("try:\n    import a\nexcept ValueError:\n    pass\n"), [False])
        self.assertEqual(self._guarded("try:\n    import a\nfinally:\n    pass\n"), [False])

    def test_a_try_guards_neither_its_other_parts_nor_a_definition_in_it(self) -> None:
        source = (
            "try:\n    pass\nexcept ImportError:\n    import a\nelse:\n    import b\nfinally:\n    import c\n"
            "try:\n    def later():\n        import d\nexcept ImportError:\n    pass\n"
        )
        self.assertEqual(self._guarded(source), [False, False, False, False])

    def test_a_handler_that_raises_does_not_catch(self) -> None:
        for name, handler, guarded in (
            ("raises the failure again", "except ImportError:\n    raise\n", False),
            ("raises the failure by its name", "except ImportError as exc:\n    raise exc\n", False),
            ("raises another failure", "except ImportError:\n    raise RuntimeError('absent')\n", False),
            ("raises under a condition", "except ImportError:\n    if strict:\n        raise\n", False),
            ("answers as a route does", "except ImportError:\n    raise HTTPException(status_code=503)\n", True),
            ("a raise in a definition inside it", "except ImportError:\n    def later():\n        raise\n", True),
            ("the first handler that names it decides", "except ImportError:\n    raise\nexcept Exception:\n    pass\n", False),
            ("a handler in front that does not name it", "except ValueError:\n    raise\nexcept Exception:\n    pass\n", True),
        ):
            with self.subTest(case=name):
                self.assertEqual(self._guarded("try:\n    import a\n" + handler), [guarded])

    def test_an_excused_place_is_the_own_body_of_a_top_level_function(self) -> None:
        module, rel, function = "hermes_cli.kanban", SCRIPTS + "stall_watch.py", "kanban"
        self.assertIn((module, rel, function), CALL_SITE_GUARDED_IMPORTS)
        excused = f"def {function}():\n    from {module} import run\n"
        self.assertEqual(_imported_at(ast.parse(excused), rel), [])
        in_a_method = f"class Board:\n    def {function}(self):\n        from {module} import run\n"
        self.assertEqual(_imported_at(ast.parse(in_a_method), rel), [(module, 3, function)])
        inside = f"def outer():\n    def {function}():\n        from {module} import run\n"
        self.assertEqual(_imported_at(ast.parse(inside), rel), [(module, 3, function)])
        deeper = f"def {function}():\n    def later():\n        from {module} import run\n"
        self.assertEqual(_imported_at(ast.parse(deeper), rel), [(module, 3, "later")])
        same_name = f"def {function}():\n    def {function}():\n        from {module} import run\n"
        self.assertEqual(_imported_at(ast.parse(same_name), rel), [(module, 3, function)])
        class_of_the_name = f"class {function}:\n    def {function}(self):\n        from {module} import run\n"
        self.assertEqual(_imported_at(ast.parse(class_of_the_name), rel), [(module, 3, function)])

    # The samples below hold the proof of the ways: `held` holds the import in `load`.
    HELD = "def load():\n    import absent\n"

    def _ways(self, entry: str, **sources: str) -> list[str]:
        closure = _sample_closure({"held": self.HELD, "entry": entry, **sources})
        return _open_ways(closure, ("entry",), "held", "load")

    def test_a_call_in_a_try_is_a_closed_way(self) -> None:
        self.assertEqual(self._ways("import held\n\ndef route():\n    try:\n        held.load()\n    except ImportError:\n        pass\n"), [])

    def test_a_call_under_a_caller_in_a_try_is_a_closed_way(self) -> None:
        entry = (
            "from held import load\n\ndef step():\n    return load()\n\n"
            "def route():\n    try:\n        step()\n    except Exception:\n        pass\n"
        )
        self.assertEqual(self._ways(entry), [])

    def test_an_open_way_is_reported(self) -> None:
        for name, entry in (
            ("a route calls it outside a try", "from held import load\n\ndef route():\n    load()\n"),
            ("a try that does not catch it", "from held import load\n\ndef route():\n    try:\n        load()\n    except ValueError:\n        pass\n"),
            ("called at module level", "from held import load\nload()\n"),
            ("passed as a value", "from held import load\n\ndef route():\n    try:\n        run(load)\n    except Exception:\n        pass\n"),
            ("the module held as a value", "import held\n\ndef route():\n    return held\n"),
            ("one caller of two is open", "from held import load\n\ndef step():\n    load()\n\ndef route():\n    try:\n        step()\n    except Exception:\n        pass\n\ndef other():\n    step()\n"),
            ("nothing calls it", "import held\n"),
            ("a cycle", "from held import load\n\ndef a():\n    load()\n    b()\n\ndef b():\n    a()\n"),
            ("a handler that raises again", "from held import load\n\ndef route():\n    try:\n        load()\n    except ImportError:\n        raise\n"),
            ("a default value, with the function called in a try", "from held import load\n\ndef step(value=load()):\n    return value\n\ndef route():\n    try:\n        step()\n    except ImportError:\n        pass\n"),
            ("a call in a method", "from held import load\n\nclass Board:\n    def run(self):\n        load()\n\ndef route():\n    try:\n        run()\n    except ImportError:\n        pass\n"),
            ("a call in a function inside a function", "from held import load\n\ndef route():\n    def later():\n        load()\n    try:\n        later()\n    except ImportError:\n        pass\n"),
            ("a call in a generator expression", "from held import load\n\ndef route():\n    try:\n        return (load() for _ in range(1))\n    except ImportError:\n        pass\n"),
            ("a call in a lambda", "from held import load\n\ndef route():\n    try:\n        run(lambda: load())\n    except ImportError:\n        pass\n"),
            ("an inner handler that changes the failure", "from held import load\n\ndef route():\n    try:\n        try:\n            load()\n        except ImportError:\n            raise RuntimeError('absent')\n    except ImportError:\n        pass\n"),
            ("the function hands itself on as a value", "from held import load\n\ndef step():\n    schedule(step)\n    load()\n\ndef route():\n    try:\n        step()\n    except ImportError:\n        pass\n"),
            ("a raise in a class body of the handler", "from held import load\n\ndef route():\n    try:\n        load()\n    except ImportError:\n        class Failed:\n            raise RuntimeError('absent')\n"),
        ):
            with self.subTest(case=name):
                self.assertTrue(self._ways(entry))

    def test_a_way_is_read_for_a_top_level_function_alone(self) -> None:
        guarded = "import held\n\ndef route():\n    try:\n        held.Board().load()\n    except ImportError:\n        pass\n"
        closure = _sample_closure({"held": "class Board:\n    def load(self):\n        import absent\n", "entry": guarded})
        self.assertTrue(_open_ways(closure, ("entry",), "held", "load"))
        # A call in a function of the same name inside the function is not its own body.
        inside = "from held import load\n\ndef step():\n    def step():\n        load()\n    try:\n        step()\n    except ImportError:\n        pass\n\ndef route():\n    try:\n        step()\n    except ImportError:\n        pass\n"
        self.assertTrue(self._ways(inside))
        # Nor is a call in a method of the same name, in a class of the same name.
        in_a_class = "class load:\n    def load(self):\n        load()\n\ndef load():\n    import absent\n"
        caught = "from held import load\n\ndef route():\n    try:\n        load()\n    except ImportError:\n        pass\n"
        self.assertTrue(_open_ways(_sample_closure({"held": in_a_class, "entry": caught}), ("entry",), "held", "load"))

    def test_a_local_name_that_two_imports_give_is_a_way_for_each_of_the_two_names(self) -> None:
        caught = "from held import load\n\ndef route():\n    try:\n        load()\n    except ImportError:\n        pass\n\n"
        self.assertEqual(self._ways(caught), [])
        for name, more in (
            (
                "two imports in the branches of an if",
                "ON = True\nif ON:\n    from held import load as pick\nelse:\n    from held import other as pick\n\n"
                "def open_call():\n    pick()\n",
            ),
            (
                "a method takes the name again, and another method reads the name of the file",
                "from held import load as pick\n\nclass Board:\n    def other(self):\n        from held import other as pick\n"
                "        return pick\n\n    def run(self):\n        pick()\n",
            ),
        ):
            with self.subTest(case=name):
                self.assertTrue(self._ways(caught + more))
        # The same through a module between them, which passes the local name on.
        between = "ON = True\nif ON:\n    from held import load as pick\nelse:\n    from held import other as pick\n"
        through = caught + "from between import pick\n\ndef open_call():\n    pick()\n"
        self.assertTrue(self._ways(through, between=between))

    def test_a_call_through_a_module_that_passes_the_function_on_is_a_way(self) -> None:
        guarded = "from held import load\n\ndef route():\n    try:\n        load()\n    except ImportError:\n        pass\n"
        self.assertEqual(self._ways(guarded, between="from held import load\n"), [])
        for open_call in (
            "\nimport between\n\ndef other():\n    between.load()\n",
            "\nfrom between import load as again\n\ndef other():\n    again()\n",
        ):
            with self.subTest(call=open_call):
                self.assertTrue(self._ways(guarded + open_call, between="from held import load\n"))

    def test_a_coroutine_or_a_generator_is_an_open_way(self) -> None:
        guarded = "from held import load\n\ndef route():\n    try:\n        load()\n    except ImportError:\n        pass\n"
        for held in (
            "async def load():\n    import absent\n",
            "def load():\n    import absent\n    yield 1\n",
            "def load():\n    import absent\n    yield from ()\n",
        ):
            with self.subTest(held=held):
                closure = _sample_closure({"held": held, "entry": guarded})
                self.assertTrue(_open_ways(closure, ("entry",), "held", "load"))
        # The same for a function on the way.
        step = "from held import load\n\nasync def step():\n    load()\n\ndef route():\n    try:\n        step()\n    except ImportError:\n        pass\n"
        self.assertTrue(self._ways(step))

    def test_an_import_in_a_definition_names_the_function_there_alone(self) -> None:
        # Another definition's own variable of the same name is not the function.
        route = "def route():\n    from held import load\n    try:\n        load()\n    except ImportError:\n        pass\n\n"
        other = "def other(load):\n    return load\n"
        self.assertEqual(self._ways(route + other), [])
        # An import at module level names it in the whole file, so the read by
        # name takes the variable for the function.
        at_module_level = "from held import load\n\n" + route.replace("    from held import load\n", "")
        self.assertEqual(self._ways(at_module_level), [])
        self.assertTrue(self._ways(at_module_level + other))

    def test_the_module_held_as_a_value_is_fine_where_no_entry_can_run_it(self) -> None:
        between = "def lookup():\n    return 1\n\ndef loader():\n    import held\n    return held\n"
        guarded = "import held\nimport between\n\ndef route():\n    between.lookup()\n    try:\n        held.load()\n    except ImportError:\n        pass\n"
        self.assertEqual(self._ways(guarded, between=between), [])
        self.assertTrue(self._ways(guarded.replace("between.lookup()", "between.loader()"), between=between))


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
