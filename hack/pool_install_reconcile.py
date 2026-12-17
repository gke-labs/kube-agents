#!/usr/bin/env python3
"""Apply the listed install resources to the registered pool projects.

scripts/provision_ci_pool_project.sh applies terraform/examples/full-install
to a pool project once and is never run on it again, so a later change to the
install does not reach a registered project. This script applies the addresses
terraform/examples/full-install/pool-reconcile-targets.json lists, and nothing
else (docs/designs/pool-install-reconcile.md; docs/ci-pool-projects.md,
section 6.4).

Per project: a marker in the state bucket at the current targets hash means
`unchanged`, with no lease and no plan. Otherwise the project is taken from
Boskos `free` into `install-reconciling`; the host cluster must be Autopilot;
the plan is targeted at the listed addresses and saved; its JSON is inspected;
the saved plan is applied; the marker is written; the project is released.

The plan guard judges targets and their dependencies alike. A create is
applied. An in-place update only on an address pool-reconcile-allow.json
lists. A delete or a replace never. Any change to a Helm release, a
Kubernetes resource, the host cluster or a node pool never, whatever the
allow file says.

The install's state holds secrets. Nothing from the state, the plan file or
the plan's JSON is printed or reported: only addresses, actions, outcomes and
reasons, and of the binary's error output only the `Error:` summary lines. Each plan
gets a fresh random `api_server_key`; the Helm release is never in a plan, so
the value is never applied.

The Boskos walk, the workers, the budget, the interruption handling and the
tofu runner are hack/fleet_reconcile.py's, imported. `--binary` names the
binary; `--state-bucket`, `--state-prefix` and `--inputs-file` are for trying
the tool on a dev install.
"""

import argparse
import atexit
import collections
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import boskos_pool  # noqa: E402
import fleet_reconcile as fleet  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import pool_install_inputs  # noqa: E402

STACK_DIR = pool_install_inputs.STACK_DIR
TARGETS_FILE = pool_install_inputs.TARGETS_FILE
ALLOW_FILE = pool_install_inputs.ALLOW_FILE
# The binary every init, state, plan, show and apply call runs; `--binary`
# chooses. Terraform by default, the binary the provisioner applied the
# install with and the one that wrote the states; the job installs it with
# hack/install-terraform.sh.
BINARY_TERRAFORM = "terraform"
BINARY_TOFU = fleet.TOFU
BINARIES = (BINARY_TERRAFORM, BINARY_TOFU)
DEFAULT_BINARY = BINARY_TERRAFORM
# Where the provisioner keeps the install's state (its step 2.1).
STATE_BUCKET_TEMPLATE = "{project}-tf-state"
STATE_PREFIX = "full-install/%s" % pool_install_inputs.HOST_CLUSTER_NAME
# A dry run on a state that still has the old release address plans against a
# copy: the state pulled into the project's private temp directory, renamed
# there, and planned from a copy of the stack that has no backend block, so
# `-state` applies. The copy is deleted before the project's outcome returns.
COPY_DIR = "state-copy"
COPY_STATE_FILE = "pulled.tfstate"
COPY_DATA_DIR = "data"
PRIVATE_DIR_MODE = 0o700
MODULES_SUBDIR = pool_install_inputs.MODULES_SUBDIR
# What the stack reads outside its own directory and its modules, by path in
# the repository: the image inventory and the chart (main.tf's `file` and
# `fileexists` calls). tests/test_pool_install_reconcile.py fails on a read
# this does not cover.
COPY_EXTRA_PATHS = ("images.json", "charts/kube-agents")
# Left out of the stack's copy: provider directories, any backend or other
# override, and state or variable files someone left beside the stack.
COPY_IGNORED = (".terraform", "*_override.tf", "*_override.tf.json", "*.tfstate", "*.tfstate.*", "*.tfvars", "*.tfvars.json")
# How --inputs-file names the host cluster the Autopilot check reads.
_INPUTS_CLUSTER_RE = re.compile(r'^\s*cluster_name\s*=\s*"([^"]+)"', re.M)
_INPUTS_LOCATION_RE = re.compile(r'^\s*location\s*=\s*"([^"]+)"', re.M)
# The stack ships no backend block. This file gives it an empty one for the
# run, filled per project by -backend-config; `*_override.tf` is gitignored.
# Removed when the run ends. It is the only override a run starts with: any
# other in the stack directory or under the modules, lifecycle.sh's
# backend_override.tf included, stops the run (OVERRIDE_FILE_GLOBS).
BACKEND_OVERRIDE_FILE = STACK_DIR / "pool_reconcile_backend_override.tf"
BACKEND_OVERRIDE_CONTENT = 'terraform {\n  backend "gcs" {}\n}\n'
_BACKEND_LOCK = threading.Lock()
_BACKEND_WRITTEN = []
# The four name forms of an override file, which the binary merges into the
# configuration without being asked. Looked for in the stack directory and at
# any depth under the modules, whether git ignores the file or not (it
# ignores `*_override.tf` alone): lifecycle.sh writes backend_override.tf and
# providers_lifecycle_override.tf in the stack directory and
# scope_resolver_lifecycle_override.tf in a module's.
OVERRIDE_FILE_GLOBS = ("override.tf", "override.tf.json", "*_override.tf", "*_override.tf.json")
# Variable files the binary loads from the stack directory without being asked. One
# of them would add inputs the provisioner never set.
AUTOLOADED_VAR_FILE_GLOBS = ("terraform.tfvars", "terraform.tfvars.json", "*.auto.tfvars", "*.auto.tfvars.json")
PLAN_FILE = "pool-install.tfplan"
VAR_FILE = "pool-install.tfvars"
KEY_VAR_FILE = "pool-install-key.tfvars"
PRIVATE_FILE_MODE = 0o600
API_SERVER_KEY_BYTES = 16
REDACTED = "<redacted>"

# The targets file: one entry per address the tool may apply.
TARGET_KEY_ADDRESS = "address"
TARGET_KEY_WHY = "why"
TARGET_KEY_CHANGE = "change"
TARGET_KEYS = (TARGET_KEY_ADDRESS, TARGET_KEY_WHY, TARGET_KEY_CHANGE)
Target = collections.namedtuple("Target", "address why change")
# The types this tool never changes, as a target or in a plan: the Helm
# release, Kubernetes resources, the host cluster and its node pools.
REFUSED_TYPES = frozenset({"helm_release", "google_container_cluster", "google_container_node_pool"})
REFUSED_TYPE_PREFIX = "kubernetes_"
# One step of a module path in an address, with its optional index.
_MODULE_STEP_RE = re.compile(r"module\.([A-Za-z0-9_-]+)(?:%s)?" % fleet.ALLOW_INDEX_RE)
DATA_PREFIX = "data."
# How a module's local source and a directory's resource types are read from
# its .tf files.
_MODULE_BLOCK_RE = re.compile(r'^module\s+"([^"]+)"\s*\{(.*?)^\}', re.S | re.M)
_SOURCE_RE = re.compile(r'^\s*source\s*=\s*"([^"]+)"', re.M)
_RESOURCE_RE = re.compile(r'^\s*resource\s+"([^"]+)"', re.M)
LOCAL_SOURCE_PREFIXES = ("./", "../")
TF_GLOB = "*.tf"

# The one-time state rename: since 2026-11-18 the stack names the release
# with an index, and a targeted plan is refused on a state with the old
# name. Removed once every project is renamed.
HELM_RELEASE_LEGACY_ADDRESS = "helm_release.kube_agents"
HELM_RELEASE_ADDRESS = "helm_release.kube_agents[0]"

# Boskos: this script's hold state and owner.
HOLD_STATE = "install-reconciling"
DEFAULT_OWNER = "pool-install-reconcile"
# The most one project may take, init through apply. A targeted plan measured
# 10 to 30 seconds on a dev install; the slow case is an apply that enables an
# API and waits out the stack's propagation timers. The stranded reset must
# outlast this plus the interrupt grace (fleet.INTERRUPT_GRACE_SECONDS).
PROJECT_TIMEOUT_SECONDS = 900
STRANDED_AFTER = "20m"
STRANDED_WHAT = "pool install reconcile"
# Init runs one project at a time, so workers share the plan and apply time.
DEFAULT_WORKERS_ALL = 4
DEFAULT_WORKERS_NAMED = 1
GCLOUD_TIMEOUT_SECONDS = fleet.GCLOUD_TIMEOUT_SECONDS
# The subprocess entry point for gcloud, as a module attribute so a test can
# stand in for it.
gcloud_runner = subprocess.run

# The marker each project keeps: which targets it is at, from which build.
MARKER_OBJECT_TEMPLATE = "gs://{project}-tf-state/full-install/applied.json"
# With --state-bucket or --state-prefix the marker sits in the state's bucket,
# under the given prefix (the pool's `full-install` when none is given).
MARKER_CUSTOM_TEMPLATE = "gs://{bucket}/{prefix}/applied.json"
MARKER_DEFAULT_PREFIX = "full-install"
MARKER_SCHEMA_VERSION = 1
MARKER_KEY_SCHEMA = "schema_version"
MARKER_KEY_HASH = "targets_hash"

REPORT_FILE = "pool-install-reconcile.json"
REPORT_SCHEMA_VERSION = 1
EXTRA_CHANGES = "changes"
EXTRA_RENAMED = "state_renamed"
CHANGE_KEY_ADDRESS = "address"
CHANGE_KEY_ACTIONS = "actions"
CHANGE_KEY_REFUSAL = "refused"

# The files that change what a run applies; `--stop-when-moved` hashes them.
TREE_PATHS = pool_install_inputs.TREE_PATHS

OUTCOME_APPLIED = fleet.OUTCOME_APPLIED
OUTCOME_UNCHANGED = fleet.OUTCOME_UNCHANGED
OUTCOME_PLANNED = fleet.OUTCOME_PLANNED
OUTCOME_BUSY = fleet.OUTCOME_BUSY
OUTCOME_REFUSED = fleet.OUTCOME_REFUSED
OUTCOME_FAILED = fleet.OUTCOME_FAILED
OUTCOME_INTERRUPTED = fleet.OUTCOME_INTERRUPTED
OUTCOME_NOT_REACHED = fleet.OUTCOME_NOT_REACHED
OUTCOMES = (OUTCOME_APPLIED, OUTCOME_UNCHANGED, OUTCOME_PLANNED, OUTCOME_BUSY, OUTCOME_REFUSED, OUTCOME_FAILED, OUTCOME_INTERRUPTED, OUTCOME_NOT_REACHED)
FAILING_OUTCOMES = frozenset({OUTCOME_REFUSED, OUTCOME_FAILED})
# The outcomes that get the marker: the project is at the current targets.
AT_TARGETS_OUTCOMES = frozenset({OUTCOME_APPLIED, OUTCOME_UNCHANGED})
NEVER_HELD_OUTCOMES = frozenset({OUTCOME_BUSY, OUTCOME_NOT_REACHED})

REASON_MARKER = "the marker is at the current targets hash; not leased, not planned"
REASON_NOTHING = "nothing to apply"
REASON_NOT_AUTOPILOT = "the host cluster %s is not an Autopilot cluster; this tool applies to Autopilot host clusters only"
REASON_CLUSTER_UNREAD = "could not read the host cluster %s: %s"
REASON_RENAME_BOTH = "the state holds both %s and %s; the rename is only made when the old address is there and the new one is not" % (HELM_RELEASE_LEGACY_ADDRESS, HELM_RELEASE_ADDRESS)
NOTE_RENAMED_COPY = "the state still names the release %s; this dry run renamed it to %s on a private local copy only, planned against that copy and deleted it; the bucket's state is untouched, and a run without --dry-run renames it there" % (HELM_RELEASE_LEGACY_ADDRESS, HELM_RELEASE_ADDRESS)
NOTE_RENAMED = "state address %s renamed to %s" % (HELM_RELEASE_LEGACY_ADDRESS, HELM_RELEASE_ADDRESS)
REASON_REFUSED = "%d change(s) refused, nothing applied: %s"
REFUSAL_TYPE = "a %s is never changed by this tool"
REFUSAL_UPDATE = "an in-place update is applied only on an address in %s" % pool_install_inputs.ALLOW_FILE_NAME
REFUSAL_DESTROY = "a delete or a replace is never applied"
REFUSAL_ACTION = "an action this tool does not know"
REFUSAL_ADDRESS = "an address this tool cannot read"
REASON_INTERRUPTED = "terminated (%s) while a command ran; an apply cut past its grace leaves the state locked, and the next run tells whether it needs force-unlock"
REASON_INTERRUPTED_BEFORE = "terminated (%s) before `%s` started; nothing was changed and nothing is locked"
REASON_CEILING = "did not finish within %ds; the command was interrupted, and killed if it did not stop within %ds, which leaves the state locked; the next run tells whether it needs force-unlock"
REASON_RUNNER = "could not run the binary (%s)"
REASON_TOFU = "%s %s exited %d: %s"
REASON_DIRTY_TREE = "the working tree differs from HEAD in %s; a marker would name a commit that is not what was planned. Commit or restore them, or pass --dry-run, which writes no marker"
REASON_OVERRIDES = "override files that would be merged into the plan's configuration: %s (looked for in %s and under %s); move them away for the run, put lifecycle.sh's backend_override.tf back afterwards, and delete a leftover *_lifecycle_override.tf, which lifecycle.sh removes itself unless it was killed"
NOTE_DIRTY_TREE = "dry run on a dirty tree: the plans read uncommitted edits (%s), so every project is planned and no marker is read"
REASON_INPUTS_FILE = "could not read the inputs file %s (%s)"
REASON_NO_ERROR_LINE = "no Error: line in its output"
REASON_VISITED_NONE = "held no project of the %d asked for: every one was busy for the whole budget or is not registered in Boskos under its mapped name"
REASON_MOVED = "not started: the install inputs on %s are now %s and this run applies %s; the next run takes it"
REASON_MOVED_AWAY = "not started: %s no longer holds the install inputs this run applies (%s); the next run takes it"
WARNING_MARKER = "applied.json not written: %s"
# The binary frames a diagnostic; its first line is `Error: <summary>`. Only those
# lines are kept from its output: the rest can quote configuration and values.
_ERROR_LINE_RE = re.compile(r"^[\s│|]*Error: (.+)$", re.M)
ERROR_LINES_KEPT = 3
ERROR_LINE_CHARS = 300
ACTION_SEPARATOR = "+"
MODE_PROJECT = "project"
MODE_ALL = "all"


class TargetsError(fleet.ReconcileError):
    """The targets file is not one this tool will plan from."""


class RenameRefused(Exception):
    """The state's release addresses are not a combination this tool renames."""


def split_address(address):
    """(module names, resource type) of an address; the type is None when the
    address names a module."""
    names, rest = [], address
    while True:
        step = _MODULE_STEP_RE.match(rest)
        if not step:
            break
        names.append(step.group(1))
        rest = rest[step.end():]
        if not rest:
            return names, None
        if not rest.startswith("."):
            raise TargetsError("%r is not a resource or module address" % address)
        rest = rest[1:]
    if rest.startswith(DATA_PREFIX):
        rest = rest[len(DATA_PREFIX):]
    return names, rest.split(".", 1)[0]


def is_refused_type(resource_type):
    return resource_type in REFUSED_TYPES or resource_type.startswith(REFUSED_TYPE_PREFIX)


def _tf_text(directory):
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(pathlib.Path(directory).glob(TF_GLOB)))


def _module_sources(directory):
    """{module name: its source directory} for the modules `directory` calls;
    None for a source that is not a local path."""
    sources = {}
    for name, body in _MODULE_BLOCK_RE.findall(_tf_text(directory)):
        source = _SOURCE_RE.search(body)
        local = source is not None and source.group(1).startswith(LOCAL_SOURCE_PREFIXES)
        sources[name] = (pathlib.Path(directory) / source.group(1)).resolve() if local else None
    return sources


def module_resource_types(directory, seen=None):
    """Every resource type a module directory declares, the modules it calls
    included. TargetsError when one of them cannot be read here."""
    seen = set() if seen is None else seen
    directory = pathlib.Path(directory)
    if directory in seen:
        return set()
    seen.add(directory)
    if not directory.is_dir():
        raise TargetsError("module directory %s does not exist" % directory)
    types = set(_RESOURCE_RE.findall(_tf_text(directory)))
    for name, source in sorted(_module_sources(directory).items()):
        if source is None:
            raise TargetsError("module %r in %s has a source that is not a local path, so its resource types cannot be read" % (name, directory))
        types |= module_resource_types(source, seen)
    return types


def refused_target_reason(address, stack_dir=None):
    """Why the address may not be a target, or None."""
    names, resource_type = split_address(address)
    if resource_type is not None:
        return REFUSAL_TYPE % resource_type if is_refused_type(resource_type) else None
    directory = pathlib.Path(stack_dir or STACK_DIR)
    for name in names:
        source = _module_sources(directory).get(name)
        if source is None:
            raise TargetsError("%r: module %r is not declared with a local source in %s" % (address, name, directory))
        directory = source
    refused = sorted(t for t in module_resource_types(directory) if is_refused_type(t))
    return "the module declares %s, and %s" % (", ".join(refused), REFUSAL_TYPE % refused[0]) if refused else None


def load_targets(path=None, stack_dir=None):
    """The targets file as [Target]. TargetsError unless it is a non-empty
    list of {address, why, change} objects whose addresses this tool may
    apply: with no target a plan would be the whole stack's."""
    path = pathlib.Path(path or TARGETS_FILE)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise TargetsError("could not read %s: %s" % (path, exc))
    except ValueError as exc:
        raise TargetsError("%s is not JSON: %s" % (path, exc))
    if not isinstance(document, list) or not document:
        raise TargetsError("%s must be a non-empty JSON list of {address, why, change} objects" % path)
    targets = []
    for item in document:
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str) and item[key] for key in TARGET_KEYS):
            raise TargetsError("%s: every entry needs a non-empty %s: %r" % (path, ", ".join(TARGET_KEYS), item))
        unknown = set(item) - set(TARGET_KEYS)
        if unknown:
            raise TargetsError("%s: entry %r has keys this script does not read: %s" % (path, item[TARGET_KEY_ADDRESS], ", ".join(sorted(unknown))))
        address = item[TARGET_KEY_ADDRESS]
        # The fleet reconcile's address grammar. It reads a module address as
        # type `module`, so `module.name[0]` passes it too.
        if not fleet.ALLOW_ADDRESS_RE.fullmatch(address):
            raise TargetsError("%s: %r is not a resource or module address" % (path, address))
        reason = refused_target_reason(address, stack_dir)
        if reason:
            raise TargetsError("%s: %r may not be a target: %s" % (path, address, reason))
        targets.append(Target(address, item[TARGET_KEY_WHY], item[TARGET_KEY_CHANGE]))
    return targets


Verdict = collections.namedtuple("Verdict", "address actions refusal")


def judge(changes, allowed=frozenset()):
    """[Verdict] for the plan's changes (fleet.plan_changes: no-ops and reads
    already dropped); `refusal` is None for a change that is applied."""
    verdicts = []
    for change in changes:
        refusal = None
        try:
            readable = bool(fleet.ALLOW_ADDRESS_RE.fullmatch(change.address))
            resource_type = split_address(change.address)[1] if readable else None
        except TargetsError:
            resource_type = None
        if resource_type is None:
            refusal = REFUSAL_ADDRESS
        elif is_refused_type(resource_type):
            refusal = REFUSAL_TYPE % resource_type
        elif change.actions == [fleet.ACTION_CREATE]:
            pass
        elif change.actions == [fleet.ACTION_UPDATE]:
            if not fleet._listed(change.address, allowed):
                refusal = REFUSAL_UPDATE
        elif change.actions == [fleet.ACTION_DELETE] or change.actions in fleet.REPLACE_ACTIONS:
            refusal = REFUSAL_DESTROY
        else:
            refusal = REFUSAL_ACTION
        verdicts.append(Verdict(change.address, list(change.actions), refusal))
    return verdicts


def _listing(verdicts):
    return ", ".join("%s %s" % (ACTION_SEPARATOR.join(v.actions), v.address) for v in verdicts)


def _changes_field(verdicts):
    return [dict({CHANGE_KEY_ADDRESS: v.address, CHANGE_KEY_ACTIONS: v.actions}, **({CHANGE_KEY_REFUSAL: v.refusal} if v.refusal else {})) for v in verdicts]


def _error_summary(stderr):
    """The `Error:` summary lines of the binary's error output, and nothing else of it."""
    lines = [line.strip()[:ERROR_LINE_CHARS] for line in _ERROR_LINE_RE.findall(stderr or "")]
    return "; ".join(lines[:ERROR_LINES_KEPT]) if lines else REASON_NO_ERROR_LINE


def _tofu(args, runner, deadline, env, ok=(0,), binary=DEFAULT_BINARY, cwd=None):
    """One command of the binary, in the stack directory unless `cwd` names
    the stack's copy. Its stdout is the caller's to read and never reaches a
    message."""
    if fleet.terminating():
        raise fleet.TerminatedBeforeTofu(args[0])
    timeout = max(1, deadline - fleet.clock())
    result = runner([binary] + list(args), cwd=str(cwd or STACK_DIR), env=env, timeout=timeout, capture_output=True, text=True)
    if result.returncode not in ok:
        raise fleet.ReconcileError(REASON_TOFU % (binary, args[0], result.returncode, _error_summary(result.stderr)))
    return result


def _init_args(backend=()):
    """`init`, as the provisioner's path runs it: the stack's lock file is
    not tracked, so there is none to hold read-only. `backend` is the
    -backend-config arguments, none for the stack's copy."""
    return ["init"] + (["-reconfigure"] if backend else []) + ["-input=false", "-no-color"] + list(backend)


def marker_object(project, state_bucket=None, state_prefix=None):
    """Where the project's marker is."""
    if state_bucket is None and state_prefix is None:
        return MARKER_OBJECT_TEMPLATE.format(project=project)
    return MARKER_CUSTOM_TEMPLATE.format(bucket=state_bucket or STATE_BUCKET_TEMPLATE.format(project=project), prefix=(state_prefix or MARKER_DEFAULT_PREFIX).strip("/"))


def _copy_stack(copy_dir):
    """The stack, the modules it calls and the files it reads, copied under
    `copy_dir` at their paths in the repository; returns the copied stack
    directory. The copy has no backend block, so it plans against a local
    state file."""
    ignore = shutil.ignore_patterns(*COPY_IGNORED)
    stack = pathlib.Path(copy_dir) / pool_install_inputs.STACK_SUBDIR
    shutil.copytree(STACK_DIR, stack, ignore=ignore)
    shutil.copytree(REPO_ROOT / MODULES_SUBDIR, pathlib.Path(copy_dir) / MODULES_SUBDIR, ignore=ignore)
    for path in COPY_EXTRA_PATHS:
        source, copied = REPO_ROOT / path, pathlib.Path(copy_dir) / path
        if source.is_dir():
            shutil.copytree(source, copied, ignore=ignore)
        else:
            copied.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, copied)
    return stack


def _ensure_backend_file():
    """The empty backend block, written once per run and removed at exit."""
    with _BACKEND_LOCK:
        if not _BACKEND_WRITTEN:
            BACKEND_OVERRIDE_FILE.write_text(BACKEND_OVERRIDE_CONTENT, encoding="utf-8")
            atexit.register(lambda: BACKEND_OVERRIDE_FILE.unlink(missing_ok=True))
            _BACKEND_WRITTEN.append(True)


def _write_private(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE), "w", encoding="utf-8") as handle:
        handle.write(text)


def host_is_autopilot(project, cluster=pool_install_inputs.HOST_CLUSTER_NAME, location=pool_install_inputs.DEFAULT_LOCATION):
    """(True, None) for an Autopilot host cluster; (False, why) for a
    Standard one; (None, why) when the cluster could not be read."""
    argv = ["gcloud", "container", "clusters", "describe", cluster, "--project=%s" % project, "--location=%s" % location, "--format=value(autopilot.enabled)"]
    try:
        result = gcloud_runner(argv, capture_output=True, text=True, timeout=GCLOUD_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, REASON_CLUSTER_UNREAD % (cluster, type(exc).__name__)
    if result.returncode != 0:
        return None, REASON_CLUSTER_UNREAD % (cluster, fleet._gcloud_error(result.stderr))
    if (result.stdout or "").strip().lower() == "true":
        return True, None
    return False, REASON_NOT_AUTOPILOT % cluster


def rename_needed(state_addresses):
    """True when the release is under its old address only, False when no
    rename is due; RenameRefused when the state holds both."""
    old = HELM_RELEASE_LEGACY_ADDRESS in state_addresses
    new = HELM_RELEASE_ADDRESS in state_addresses
    if old and new:
        raise RenameRefused(REASON_RENAME_BOTH)
    return old


def reconcile_install(
    project,
    targets,
    allowed=frozenset(),
    runner=fleet.tofu_runner,
    dry_run=False,
    timeout=PROJECT_TIMEOUT_SECONDS,
    extras=None,
    binary=DEFAULT_BINARY,
    state_bucket=None,
    state_prefix=None,
    inputs_file=None,
):
    """The Autopilot check, init, the state rename, the targeted plan, the
    guard, and the apply of the saved plan, under one deadline. Returns
    (outcome, detail); `extras` gets the plan's addresses with their actions
    and whether the state was renamed. `state_bucket`, `state_prefix` and
    `inputs_file` replace the pool's for a dev install."""
    extras = {} if extras is None else extras
    deadline = fleet.clock() + timeout
    cluster, location = pool_install_inputs.HOST_CLUSTER_NAME, pool_install_inputs.DEFAULT_LOCATION
    if inputs_file is not None:
        try:
            given = pathlib.Path(inputs_file).read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            return OUTCOME_FAILED, REASON_INPUTS_FILE % (inputs_file, type(exc).__name__)
        if str(inputs_file).endswith(".json"):
            # Terraform reads a .json var file as JSON; so does this.
            try:
                values = json.loads(given)
            except ValueError as exc:
                return OUTCOME_FAILED, REASON_INPUTS_FILE % (inputs_file, type(exc).__name__)
            if not isinstance(values, dict):
                return OUTCOME_FAILED, REASON_INPUTS_FILE % (inputs_file, "not a JSON object")
            named = [values.get(key) if isinstance(values.get(key), str) and values.get(key) else None for key in ("cluster_name", "location")]
        else:
            named = [found.group(1) if found else None for found in (_INPUTS_CLUSTER_RE.search(given), _INPUTS_LOCATION_RE.search(given))]
        cluster, location = named[0] or cluster, named[1] or location
    autopilot, why = host_is_autopilot(project, cluster, location)
    if autopilot is None:
        return OUTCOME_FAILED, why
    if not autopilot:
        return OUTCOME_REFUSED, why
    api_server_key = secrets.token_hex(API_SERVER_KEY_BYTES)

    def scrub(text):
        return text.replace(api_server_key, REDACTED)

    # mkdtemp's directory is the owner's alone; the plan file, the variables
    # file and a dry run's state copy are deleted with it.
    with tempfile.TemporaryDirectory(prefix="pool-install-reconcile-") as tmp:
        plan_path = os.path.join(tmp, PLAN_FILE)
        copy_dir = os.path.join(tmp, COPY_DIR)
        env = fleet._project_env(tmp)
        notes = []
        # Where the plan and its inspection run: the stack against the bucket,
        # or a dry run's copy against its local state file.
        where = {"env": env, "cwd": None}
        state_args = []
        on_copy = False

        def run(args, ok=(0,)):
            return _tofu(args, runner, deadline, where["env"], ok=ok, binary=binary, cwd=where["cwd"])

        try:
            key_values = {pool_install_inputs.KEY_API_SERVER_KEY: api_server_key}
            if inputs_file is None:
                var_paths = [os.path.join(tmp, VAR_FILE)]
                _write_private(var_paths[0], pool_install_inputs.render_tfvars(dict(pool_install_inputs.inputs(project), **key_values)))
            else:
                # The later file wins, so the given file's own key is never planned.
                var_paths = [os.path.abspath(inputs_file), os.path.join(tmp, KEY_VAR_FILE)]
                _write_private(var_paths[1], pool_install_inputs.render_tfvars(key_values))
            _ensure_backend_file()
            backend = [
                "-backend-config=bucket=%s" % (state_bucket or STATE_BUCKET_TEMPLATE.format(project=project)),
                "-backend-config=prefix=%s" % (state_prefix or STATE_PREFIX),
            ]
            with fleet._INIT_LOCK:
                run(_init_args(backend))
            listed = run(["state", "list"])
            if rename_needed(set((listed.stdout or "").split())):
                if dry_run:
                    # The bucket's state is read once and never written.
                    os.mkdir(copy_dir, PRIVATE_DIR_MODE)
                    state_path = os.path.join(copy_dir, COPY_STATE_FILE)
                    _write_private(state_path, run(["state", "pull"]).stdout or "")
                    where.update(cwd=_copy_stack(copy_dir), env=dict(env, TF_DATA_DIR=os.path.join(copy_dir, COPY_DATA_DIR)))
                    with fleet._INIT_LOCK:
                        run(_init_args())
                    run(["state", "mv", "-state=%s" % state_path, HELM_RELEASE_LEGACY_ADDRESS, HELM_RELEASE_ADDRESS])
                    state_args = ["-state=%s" % state_path]
                    on_copy = True
                    notes.append(NOTE_RENAMED_COPY)
                else:
                    run(["state", "mv", HELM_RELEASE_LEGACY_ADDRESS, HELM_RELEASE_ADDRESS])
                    extras[EXTRA_RENAMED] = True
                    notes.append(NOTE_RENAMED)
            planned = run(
                ["plan", "-input=false", "-no-color", "-detailed-exitcode"]
                + state_args
                + ["-var-file=%s" % path for path in var_paths]
                + ["-target=%s" % target.address for target in targets]
                + ["-out=%s" % plan_path],
                ok=(fleet.PLAN_NO_CHANGES, fleet.PLAN_HAS_CHANGES),
            )
            verdicts = []
            if planned.returncode == fleet.PLAN_HAS_CHANGES:
                shown = run(["show", "-json", plan_path])
                verdicts = judge(fleet.plan_changes(shown.stdout), allowed)
            extras[EXTRA_CHANGES] = _changes_field(verdicts)

            def detail(text):
                return "; ".join([text] + notes)

            if not verdicts:
                # A run without --dry-run would still rename the bucket's state.
                return (OUTCOME_PLANNED if on_copy else OUTCOME_UNCHANGED), detail(REASON_NOTHING)
            refused = [v for v in verdicts if v.refusal]
            if refused:
                return OUTCOME_REFUSED, detail(REASON_REFUSED % (len(refused), "; ".join("%s %s (%s)" % (ACTION_SEPARATOR.join(v.actions), v.address, v.refusal) for v in refused)))
            if dry_run:
                return OUTCOME_PLANNED, detail(_listing(verdicts))
            run(["apply", "-input=false", "-no-color", "-auto-approve", plan_path])
            return OUTCOME_APPLIED, detail(_listing(verdicts))
        except RenameRefused as exc:
            return OUTCOME_REFUSED, str(exc)
        except fleet.ReconcileError as exc:
            return OUTCOME_FAILED, scrub("; ".join([str(exc)] + notes))
        except subprocess.TimeoutExpired:
            return OUTCOME_FAILED, REASON_CEILING % (timeout, fleet.INTERRUPT_GRACE_SECONDS)
        except (OSError, subprocess.SubprocessError) as exc:
            return OUTCOME_FAILED, REASON_RUNNER % type(exc).__name__
        finally:
            # Before the outcome returns, on success, failure and interruption alike.
            shutil.rmtree(copy_dir, ignore_errors=True)


def marker_is_current(project, targets_hash, marker=None):
    """True when the project's marker names this schema and targets hash. A
    marker that is missing, unreadable or anything else is not current."""
    try:
        result = gcloud_runner(["gcloud", "storage", "cat", marker or marker_object(project)], capture_output=True, text=True, timeout=GCLOUD_TIMEOUT_SECONDS)
        if result.returncode != 0:
            return False
        marker = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return isinstance(marker, dict) and marker.get(MARKER_KEY_SCHEMA) == MARKER_SCHEMA_VERSION and bool(targets_hash) and marker.get(MARKER_KEY_HASH) == targets_hash


def write_marker(project, outcome, run):
    """Write the project's marker; a warning string when it could not be written, else None."""
    body = {
        MARKER_KEY_SCHEMA: MARKER_SCHEMA_VERSION,
        "project": project,
        "commit": run.commit,
        MARKER_KEY_HASH: run.targets_hash(project),
        "outcome": outcome,
        "finished_at": fleet._iso(time.time()),
        "build": run.build,
        "job": run.job,
    }
    try:
        result = gcloud_runner(["gcloud", "storage", "cp", "-", run.marker_object(project)], input=json.dumps(body, indent=2) + "\n", capture_output=True, text=True, timeout=GCLOUD_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return WARNING_MARKER % type(exc).__name__
    if result.returncode != 0:
        return WARNING_MARKER % fleet._gcloud_error(result.stderr)
    return None


def install_tree(rev):
    """The hash over the files that decide what a run applies, at `rev`:
    pool_install_inputs.tree_hash, the one the marker's hash folds in.
    NoStackError when `rev` holds none of them."""
    found = pool_install_inputs.tree_hash(fleet.git_output(pool_install_inputs.ls_tree_args(rev)))
    if found is None:
        raise fleet.NoStackError("no install inputs under %s at %s" % (", ".join(TREE_PATHS), rev))
    return found


class Run(fleet.Run):
    """The fleet reconcile's run, with this stack's inputs: the targets, the
    addresses the allow file lists, and the install tree `--stop-when-moved`
    compares."""

    reason_moved = REASON_MOVED
    reason_moved_away = REASON_MOVED_AWAY
    tree_name = "install inputs"

    def __init__(self, targets, allowed=frozenset(), binary=DEFAULT_BINARY, state_bucket=None, state_prefix=None, inputs_file=None, inputs_bytes=None, dirty_tree=(), **kwargs):
        kwargs.setdefault("ceiling_seconds", PROJECT_TIMEOUT_SECONDS)
        super().__init__(**kwargs)
        self.targets = list(targets)
        self.allowed = frozenset(allowed)
        self.binary = binary
        self.state_bucket = state_bucket
        self.state_prefix = state_prefix
        self.inputs_file = inputs_file
        self.inputs_bytes = inputs_bytes
        self.dirty_tree = list(dirty_tree)

    def tree_of(self, rev):
        return install_tree(rev)

    def targets_hash(self, project):
        pool = pool_install_inputs.targets_hash(project)
        if self.inputs_bytes is None:
            return pool
        # The given inputs replace the pool's, so they are part of what a marker stands for.
        return hashlib.sha256(pool.encode("ascii") + b"\0" + self.inputs_bytes).hexdigest()

    def marker_object(self, project):
        return marker_object(project, self.state_bucket, self.state_prefix)


def _record(project, outcomes, runner, dry_run, run):
    """reconcile_install with its outcome recorded and printed before the
    caller sees it, the project a termination landed in included."""
    extras = {}
    run.mark(project, started_at=fleet._iso(time.time()))
    try:
        outcome = reconcile_install(
            project,
            run.targets,
            run.allowed,
            runner=runner,
            dry_run=dry_run,
            timeout=run.ceiling,
            extras=extras,
            binary=run.binary,
            state_bucket=run.state_bucket,
            state_prefix=run.state_prefix,
            inputs_file=run.inputs_file,
        )
    except boskos_pool.Terminated as exc:
        before = isinstance(exc, fleet.TerminatedBeforeTofu)
        outcomes[project] = (OUTCOME_INTERRUPTED, REASON_INTERRUPTED_BEFORE % (exc, exc.step) if before else REASON_INTERRUPTED % exc)
        run.mark(project, finished_at=fleet._iso(time.time()), **extras)
        fleet._line(project, outcomes[project])
        raise
    if fleet.terminating() and outcome[0] == OUTCOME_FAILED:
        # A worker's command exited on the interrupt the main thread forwarded.
        outcome = (OUTCOME_INTERRUPTED, REASON_INTERRUPTED % "signal")
    # On the record before the marker is written: a termination during the
    # write must not drop a project whose apply just happened.
    outcomes[project] = outcome
    run.mark(project, finished_at=fleet._iso(time.time()), **extras)
    if outcome[0] in AT_TARGETS_OUTCOMES and not dry_run and run.publish:
        try:
            warning = write_marker(project, outcome[0], run)
        except boskos_pool.Terminated:
            outcomes[project] = (outcome[0], "%s; %s" % (outcome[1], WARNING_MARKER % "terminated during the write"))
            fleet._line(project, outcomes[project])
            raise
        if warning:
            outcomes[project] = (outcome[0], "%s; %s" % (outcome[1], warning))
    fleet._line(project, outcomes[project])


def skip_current(projects, outcomes, run):
    """The projects still to visit: each whose marker is at the current
    targets hash is recorded `unchanged` here, with no lease and no plan. On
    a dirty tree (a dry run; a real one does not start) no marker speaks for
    what the working tree would plan, so every project is visited."""
    if run.dirty_tree:
        return list(projects)
    remaining = []
    for index, project in enumerate(projects):
        try:
            current = marker_is_current(project, run.targets_hash(project), run.marker_object(project))
        except boskos_pool.Terminated:
            for rest in projects[index:]:
                outcomes[rest] = (OUTCOME_NOT_REACHED, fleet.REASON_NOT_REACHED_TERMINATED)
                fleet._line(rest, outcomes[rest])
            raise
        if current:
            outcomes[project] = (OUTCOME_UNCHANGED, REASON_MARKER)
            fleet._line(project, outcomes[project])
        else:
            remaining.append(project)
    return remaining


def summary(outcomes):
    """Print the run's counts; returns the projects whose outcome reds the job."""
    counts = ", ".join("%d %s" % (sum(1 for o, _ in outcomes.values() if o == outcome), outcome) for outcome in OUTCOMES)
    print("pool install reconcile, %d project(s): %s" % (len(outcomes), counts))
    return sorted(p for p, (outcome, _) in outcomes.items() if outcome in FAILING_OUTCOMES)


def write_report(path, args, outcomes, code, error, started, run=None):
    """The run's outcomes as one JSON document: per project the outcome, the
    reason, and the plan's addresses with their actions."""
    extras = run.extras if run else {}
    document = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "mode": MODE_PROJECT if args.project else MODE_ALL,
        "dry_run": bool(args.dry_run),
        "commit": run.commit if run else None,
        "install_tree": run.fleet_tree if run else None,
        # Not empty: a dry run whose plans read these uncommitted edits.
        "dirty_tree": list(run.dirty_tree) if run else None,
        "targets": [target.address for target in run.targets] if run else None,
        "build": run.build if run else None,
        "job": run.job if run else None,
        "workers": run.workers if run else None,
        "budget_seconds": run.budget if run else None,
        "ceiling_seconds": run.ceiling if run else None,
        "main_ref": run.main_ref if run else None,
        "main_check_error": run.main_check_error if run else None,
        "started_at": fleet._iso(started),
        "finished_at": fleet._iso(time.time()),
        "exit": fleet.EXIT_NAMES.get(code, fleet.EXIT_NAME_ERROR),
        "exit_code": code,
        "error": error,
        "renamed": sorted(project for project, fields in extras.items() if fields.get(EXTRA_RENAMED)),
        "outcomes": {
            project: dict({"outcome": outcome, "detail": detail}, **extras.get(project, {}))
            for project, (outcome, detail) in sorted(outcomes.items())
        },
        "summary": {outcome: sum(1 for o, _ in outcomes.values() if o == outcome) for outcome in OUTCOMES},
    }
    try:
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print("WARNING: could not write the report to %s (%s)" % (path, exc), file=sys.stderr)


def stray_override_files(stack_dir=None, modules_dir=None):
    """The override files in the stack directory, this tool's own excepted,
    by name, and those at any depth under the modules, by path from the
    modules' directory."""
    stack = pathlib.Path(stack_dir or STACK_DIR)
    modules = pathlib.Path(modules_dir or REPO_ROOT / MODULES_SUBDIR)
    in_stack = {path.name for pattern in OVERRIDE_FILE_GLOBS for path in stack.glob(pattern)} - {BACKEND_OVERRIDE_FILE.name}
    in_modules = {"%s/%s" % (MODULES_SUBDIR, path.relative_to(modules).as_posix()) for pattern in OVERRIDE_FILE_GLOBS for path in modules.rglob(pattern)}
    return sorted(in_stack) + sorted(in_modules)


def autoloaded_var_files(stack_dir=None):
    directory = pathlib.Path(stack_dir or STACK_DIR)
    return sorted(path.name for pattern in AUTOLOADED_VAR_FILE_GLOBS for path in directory.glob(pattern))


def _start(args, error):
    """The Run for these arguments. The two files are read whole first, so a
    malformed one stops the run before anything is leased."""
    try:
        targets = load_targets()
        allowed = fleet._allowed(fleet.load_allowlist(ALLOW_FILE))
        try:
            # The marker's hash folds this in; unreadable, no marker can be judged or written.
            tree = pool_install_inputs.install_tree()
            # A marker carries HEAD's tree hash, and the plan reads the working
            # tree; a dry run writes no marker, and plans every project.
            dirty = pool_install_inputs.dirty_tree_files()
        except pool_install_inputs.TreeError as exc:
            raise fleet.ReconcileError("could not hash the install files: %s" % exc)
        if dirty and not args.dry_run:
            raise fleet.ReconcileError(REASON_DIRTY_TREE % ", ".join(dirty))
        overrides = stray_override_files()
        if overrides:
            raise fleet.ReconcileError(REASON_OVERRIDES % (", ".join(overrides), pool_install_inputs.STACK_SUBDIR, MODULES_SUBDIR))
        stray = autoloaded_var_files()
        if stray:
            raise fleet.ReconcileError("%s holds %s, which would be loaded beside the pool's inputs; move it away first" % (STACK_DIR, ", ".join(stray)))
        try:
            commit = fleet.git_output(["rev-parse", "HEAD"])
        except fleet.ReconcileError as exc:
            print("WARNING: %s; the report and the markers carry no commit" % exc, file=sys.stderr)
            commit = None
        inputs_bytes = None
        if args.inputs_file is not None:
            try:
                inputs_bytes = pathlib.Path(args.inputs_file).read_bytes()
            except OSError as exc:
                raise fleet.ReconcileError(REASON_INPUTS_FILE % (args.inputs_file, type(exc).__name__))
        run = Run(
            targets,
            allowed,
            binary=args.binary,
            state_bucket=args.state_bucket,
            state_prefix=args.state_prefix,
            inputs_file=args.inputs_file,
            inputs_bytes=inputs_bytes,
            dirty_tree=dirty,
            budget_seconds=args.budget_seconds,
            ceiling_seconds=args.project_ceiling_seconds,
            main_ref=args.stop_when_moved,
            workers=args.workers,
            commit=commit,
            fleet_tree=tree,
            build=os.environ.get(fleet.BUILD_ID_ENV),
            job=os.environ.get(fleet.JOB_NAME_ENV),
            publish=True,
        )
        run.require_main_readable()
    except fleet.ReconcileError as exc:
        error.append(str(exc))
        print("ERROR: %s" % exc, file=sys.stderr)
        raise SystemExit(fleet.EXIT_FAILED)
    return run


def _terminated(exc, outcomes, error):
    summary(outcomes)
    interrupted = sorted(p for p, (o, _) in outcomes.items() if o == OUTCOME_INTERRUPTED)
    message = "terminated (%s)%s; held projects were released unless named above" % (exc, "; interrupted in %s" % ", ".join(interrupted) if interrupted else "")
    error.append(message)
    print("ERROR: %s" % message, file=sys.stderr)
    return boskos_pool.TERMINATED_EXIT_CODE


def _run(args, outcomes, error, run):
    """The walk; returns the exit code and records the run's error, if any."""
    lease = not args.no_lease
    try:
        if run.dirty_tree:
            print(NOTE_DIRTY_TREE % ", ".join(run.dirty_tree))
        if lease:
            boskos_pool.reset_stranded(args.boskos_server, HOLD_STATE, STRANDED_AFTER, STRANDED_WHAT)
        if args.project:
            projects = skip_current(list(args.project), outcomes, run)
            fleet.reconcile_named(projects, args.boskos_server, args.boskos_owner, lease=lease, dry_run=args.dry_run, outcomes=outcomes, run=run, hold_state=HOLD_STATE, record=_record)
        else:
            projects = skip_current(sorted(fleet.pool_projects()), outcomes, run)
            if projects:
                fleet.reconcile_pool(args.boskos_server, args.boskos_owner, dry_run=args.dry_run, known=set(projects), outcomes=outcomes, run=run, hold_state=HOLD_STATE, record=_record, stray_check=False)
        failing = summary(outcomes)
        if failing:
            error.append("%d project(s) refused or failed: %s" % (len(failing), ", ".join(failing)))
            print("ERROR: %s" % error[-1], file=sys.stderr)
            return fleet.EXIT_FAILED
        if args.all and outcomes and all(o in NEVER_HELD_OUTCOMES for o, _ in outcomes.values()) and not run.main_moved:
            # Nothing was planned today, and a green build would hide it.
            error.append(REASON_VISITED_NONE % len(outcomes))
            print("ERROR: %s" % error[-1], file=sys.stderr)
            return fleet.EXIT_FAILED
        return fleet.EXIT_OK
    except boskos_pool.Terminated as exc:
        return _terminated(exc, outcomes, error)
    except (fleet.ReconcileError, boskos_pool.BoskosError) as exc:
        summary(outcomes)
        error.append(str(exc))
        print("ERROR: %s" % exc, file=sys.stderr)
        return fleet.EXIT_FAILED
    except (subprocess.SubprocessError,) + boskos_pool.REACH_ERRORS as exc:
        summary(outcomes)
        error.append("could not run a command or reach a service (%s: %s)" % (type(exc).__name__, exc))
        print("ERROR: %s" % error[-1], file=sys.stderr)
        return fleet.EXIT_FAILED


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true", help="every mapped project, asked for by name; busy ones are asked again within the budget")
    mode.add_argument("--project", action="append", help="one project (repeatable)")
    parser.add_argument("--no-lease", action="store_true", help="with --project: do not ask Boskos (a dev project, which is not in Boskos)")
    parser.add_argument("--dry-run", action="store_true", help="plan and inspect; no apply, no marker, and the state rename only on a private local copy")
    parser.add_argument("--binary", choices=BINARIES, default=DEFAULT_BINARY, help="the binary every init, state, plan, show and apply call runs (default: %(default)s)")
    parser.add_argument("--state-bucket", help="with one --project and --no-lease: the bucket that holds the install's state, instead of <project>-tf-state")
    parser.add_argument("--state-prefix", help="with one --project and --no-lease: the state's prefix, instead of %s; the marker is then <prefix>/applied.json" % STATE_PREFIX)
    parser.add_argument("--inputs-file", metavar="PATH", help="with one --project and --no-lease: a tfvars file used instead of the pool's inputs; its api_server_key is replaced by a throwaway one")
    parser.add_argument("--budget-seconds", type=int, help="how long the whole run may take; no project starts with less than the ceiling left (default: unbounded)")
    parser.add_argument("--project-ceiling-seconds", type=int, default=PROJECT_TIMEOUT_SECONDS, help="the most one project may take, init through apply (default: %(default)s)")
    parser.add_argument("--workers", type=int, help="projects held at once, each under its own lease (default: %d with --all, %d with --project)" % (DEFAULT_WORKERS_ALL, DEFAULT_WORKERS_NAMED))
    parser.add_argument("--stop-when-moved", metavar="REMOTE/BRANCH", help="stop, with the rest not reached, once this ref's install inputs (a hash of %s) differ from the checkout's (the jobs pass origin/main)" % ", ".join(TREE_PATHS))
    parser.add_argument(
        "--report",
        default=os.path.join(os.environ[fleet.ARTIFACTS_ENV], REPORT_FILE) if os.environ.get(fleet.ARTIFACTS_ENV) else None,
        help="write the run's outcomes as JSON here (default: $%s/%s when ARTIFACTS is set)" % (fleet.ARTIFACTS_ENV, REPORT_FILE),
    )
    parser.add_argument("--boskos-server", default=os.environ.get("BOSKOS_SERVER", boskos_pool.DEFAULT_SERVER), help="Boskos endpoint (default: $BOSKOS_SERVER, else the in-cluster service)")
    parser.add_argument("--boskos-owner", default=os.environ.get("BOSKOS_OWNER") or DEFAULT_OWNER, help="owner name the acquisitions are recorded under")
    args = parser.parse_args(argv)
    if args.no_lease and not args.project:
        parser.error("--no-lease needs --project")
    for flag, value in (("--state-bucket", args.state_bucket), ("--state-prefix", args.state_prefix), ("--inputs-file", args.inputs_file)):
        if value is None:
            continue
        if not value:
            parser.error("%s takes a value" % flag)
        if not args.no_lease or len(args.project or ()) != 1:
            parser.error("%s is for a dev install: it needs --no-lease and exactly one --project" % flag)
    if args.workers is None:
        args.workers = DEFAULT_WORKERS_ALL if args.all else DEFAULT_WORKERS_NAMED
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.workers > 1 and not args.all:
        parser.error("--workers applies to --all; --project walks its list one at a time")
    if args.stop_when_moved is not None:
        remote, _, branch = args.stop_when_moved.partition("/")
        if not remote or not branch:
            parser.error("--stop-when-moved takes REMOTE/BRANCH, for example origin/main")
    if args.project_ceiling_seconds < 1:
        parser.error("--project-ceiling-seconds must be at least 1")
    if args.budget_seconds is not None and args.budget_seconds < args.project_ceiling_seconds:
        parser.error("--budget-seconds must be at least the per-project ceiling (%d)" % args.project_ceiling_seconds)
    for sig in boskos_pool.TERMINATION_SIGNALS:
        signal.signal(sig, boskos_pool.terminate)
    outcomes = {}
    started = time.time()
    error = []
    code = None
    run = None
    try:
        try:
            run = _start(args, error)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else fleet.EXIT_FAILED
            return code
        except boskos_pool.Terminated as exc:
            code = _terminated(exc, outcomes, error)
            return code
        code = _run(args, outcomes, error, run)
    except BaseException as exc:
        error.append("%s: %s" % (type(exc).__name__, exc))
        raise
    finally:
        if args.report:
            write_report(args.report, args, outcomes, code, error[0] if error else None, started, run)
    return code


if __name__ == "__main__":
    sys.exit(main())
