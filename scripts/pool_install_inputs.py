#!/usr/bin/env python3
"""The inputs a pool project's install is applied with, in one place.

scripts/provision_ci_pool_project.sh (step 2.1) writes its terraform.tfvars
from this module, and hack/pool_install_reconcile.py plans with the same
values, so a later targeted apply sees the install the provisioner made
(docs/designs/pool-install-reconcile.md, section 2). `api_server_key` is not
here: each caller supplies its own.

    python3 scripts/pool_install_inputs.py --project-id P --cluster-name C --location L

prints the tfvars lines. `targets_hash` is what the reconcile's marker and the
verifier's marker finding compare; `tree_hash` is the hash of the tracked
install files in it, and the one `--stop-when-moved` compares.
"""

import argparse
import hashlib
import json
import functools
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
STACK_SUBDIR = "terraform/examples/full-install"
STACK_DIR = REPO_ROOT / STACK_SUBDIR
# What the reconcile may apply, and which in-place updates it may make; both
# reviewed with the change that needs them.
TARGETS_FILE_NAME = "pool-reconcile-targets.json"
ALLOW_FILE_NAME = "pool-reconcile-allow.json"
TARGETS_FILE = STACK_DIR / TARGETS_FILE_NAME
ALLOW_FILE = STACK_DIR / ALLOW_FILE_NAME

# Every pool project's host cluster and region (docs/ci-pool-projects.md,
# section 2).
HOST_CLUSTER_NAME = "platform-agent-host"
DEFAULT_LOCATION = "us-central1"
MODEL_PROVIDER = "vertex_ai"
# The two runners that publish synthetic records to the drift topic; the same
# members as PROW_RUNNER_SA and NIGHTLY_RUNNER_SA in the provisioner, held
# equal by tests/test_pool_install_inputs.py.
DRIFT_TOPIC_PUBLISHERS = (
    "serviceAccount:prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com",
    "serviceAccount:eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com",
)
KEY_API_SERVER_KEY = "api_server_key"
HASH_SEPARATOR = b"\0"
TEXT_ENCODING = "utf-8"

# The tracked files that change what a run applies: the stack, the modules it
# calls, the tool and this module. One definition, for the marker's hash and
# for the reconcile's `--stop-when-moved`.
MODULES_SUBDIR = "terraform/modules"
TREE_DIRS = (STACK_SUBDIR, MODULES_SUBDIR)
TREE_FILES = ("hack/pool_install_reconcile.py", "scripts/pool_install_inputs.py")
TREE_PATHS = TREE_DIRS + TREE_FILES
# What a plan loads: configuration in either syntax, .hcl, and the two scripts.
TREE_INPUT_SUFFIXES = (".tf", ".tf.json", ".hcl", ".py")
# Loaded by `terraform test` alone, never by a plan.
TREE_EXCLUDED_SUFFIXES = (".tftest.hcl",)
TREE_INPUT_NAMES = (TARGETS_FILE_NAME, ALLOW_FILE_NAME)
# git pathspecs for the same set, for a command that must see a deleted file.
PATHSPEC_GLOB = ":(glob)%s"
PATHSPEC_EXCLUDE_GLOB = ":(exclude,glob)%s"
PATHSPEC_ANY_DEPTH = "**/"
TREE_REV = "HEAD"
GIT_TIMEOUT_SECONDS = 60
# A path git prints arrives as the bytes it has.
GIT_TEXT_ERRORS = "surrogateescape"
LS_TREE_SEPARATOR = "\0"
LS_TREE_PATH_SEPARATOR = "\t"
# `git status --porcelain -z`: "XY path" entries; a rename or a copy is
# followed by one more entry, the path it came from.
STATUS_ARGS = ("status", "--porcelain", "-z", "--untracked-files=all", "--")
STATUS_PREFIX_CHARS = 3
STATUS_TWO_PATH_CODES = "RC"


class TreeError(OSError):
    """The install tree's hash could not be read from git."""


def inputs(project_id, cluster_name=HOST_CLUSTER_NAME, location=DEFAULT_LOCATION):
    """The install's variables for one pool project, without api_server_key.
    A feature flag a change adds for the pool goes here."""
    # enable_stockout_investigator provisions the stockout alert ingress: the
    # gke-stockout-alerts-topic topic, the gke-stockout-alerts-sub pull
    # subscription, the gke-stockout-alerts-sink Log Router sink with publisher
    # on the topic for the project's Logging service agent, and subscriber and
    # viewer on that subscription for kubeagents-platform-gsa. It is on for the
    # pool because the eval installs have no other path to it, for the reason
    # the comment on enable_drift_pubsub in scripts/provision_ci_pool_project.sh
    # gives for the drift ingress. A case sends its test alert as a
    # test-stockout log entry, which the sink exports to the topic: the runners
    # hold roles/logging.logWriter on the project already, so a case needs no
    # new grant and the runners get none on the topic. Unlike
    # enable_drift_pubsub, this value is the consumer's switch too: the
    # provisioner's apply also turns the Pub/Sub platform plugin and the
    # stockout investigator on in its Helm release, and each lease's deploy
    # sets those values again.
    #
    # stockout_pubsub_sink_test_log_only is the pool's departure from what an
    # install provisions here. The sink of an install also exports the real
    # cluster-autoscaler events of the install's cluster; on a pool project
    # such an event would start an investigation beside the cases of a lease,
    # and the subscription keeps its messages between leases. With the switch
    # the sink reads the test-stockout log alone. Both values go in together:
    # with the first alone the sink exports the real autoscaler events until a
    # second apply narrows it, and that apply changes a sink that exists. The
    # values turn the ingress on for a project the provisioner onboards.
    # hack/pool_install_reconcile.py plans a registered project with the same
    # two values and applies the resources of the ingress that its targets
    # file lists; the provisioner repairs no project already registered,
    # because section 8 of docs/ci-pool-projects.md forbids re-running it on
    # one. scripts/verify_ci_pool_project.py's stockout_ingress check, in the
    # hourly pool-state scan, is what reports a project with a missing piece.
    return {
        "project_id": project_id,
        "cluster_name": cluster_name,
        "location": location,
        "model_provider": MODEL_PROVIDER,
        "enable_drift_pubsub": True,
        "drift_pubsub_topic_publishers": list(DRIFT_TOPIC_PUBLISHERS),
        "enable_calendar_mode_advice": True,
        "enable_stockout_investigator": True,
        "stockout_pubsub_sink_test_log_only": True,
    }


def render_tfvars(values):
    """`values` as tfvars lines. JSON's spelling of a string, a boolean and a
    list of strings is also HCL's."""
    return "".join("%s = %s\n" % (key, json.dumps(value)) for key, value in values.items())


def is_tree_code(path):
    """A .tf, .tf.json, .hcl or .py file, a `terraform test` file excepted:
    what the plan reads from the working tree and the marker's hash reads
    from the commit."""
    name = path.rsplit("/", 1)[-1]
    return name.endswith(TREE_INPUT_SUFFIXES) and not name.endswith(TREE_EXCLUDED_SUFFIXES)


def is_tree_input(path):
    """A file the install tree's hash covers: under TREE_PATHS, a file
    `is_tree_code` takes, or one of the two JSON files."""
    return is_tree_code(path) or path.rsplit("/", 1)[-1] in TREE_INPUT_NAMES


def tree_pathspecs():
    """git pathspecs that match exactly the files `is_tree_input` takes under
    TREE_PATHS, whether or not they still exist: a commit that only deletes
    one matches. tests/test_pool_install_inputs.py holds the two equal."""
    specs = []
    for directory in TREE_DIRS:
        specs += [PATHSPEC_GLOB % ("%s/%s*%s" % (directory, PATHSPEC_ANY_DEPTH, suffix)) for suffix in TREE_INPUT_SUFFIXES]
        specs += [PATHSPEC_GLOB % ("%s/%s%s" % (directory, PATHSPEC_ANY_DEPTH, name)) for name in TREE_INPUT_NAMES]
    specs += [PATHSPEC_GLOB % path for path in TREE_FILES]
    specs += [PATHSPEC_EXCLUDE_GLOB % ("%s*%s" % (PATHSPEC_ANY_DEPTH, suffix)) for suffix in TREE_EXCLUDED_SUFFIXES]
    return specs


def ls_tree_args(rev):
    """The `git` arguments whose output `tree_hash` reads."""
    return ["ls-tree", "-r", "-z", "--full-tree", rev, "--"] + list(TREE_PATHS)


def tree_hash(listing):
    """A hash over the install files in a `git ls-tree -r -z` listing of
    TREE_PATHS: each one's mode, blob and path. None when it lists none."""
    lines = _tree_entries(listing)
    if not lines:
        return None
    return hashlib.sha256(LS_TREE_SEPARATOR.join(lines).encode(TEXT_ENCODING, GIT_TEXT_ERRORS)).hexdigest()


def _tree_entries(listing):
    """The listing's entries for the files the hash covers, sorted."""
    return sorted(
        entry for entry in listing.split(LS_TREE_SEPARATOR) if LS_TREE_PATH_SEPARATOR in entry and is_tree_input(entry.split(LS_TREE_PATH_SEPARATOR, 1)[1])
    )


def _git(args):
    """stdout of `git <args>` in the repository, decoded; TreeError on a failure."""
    try:
        result = subprocess.run(["git", "-C", str(REPO_ROOT)] + list(args), capture_output=True, timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TreeError("git %s: %s" % (args[0], type(exc).__name__))
    if result.returncode != 0:
        raise TreeError("git %s exited %d" % (args[0], result.returncode))
    return result.stdout.decode(TEXT_ENCODING, GIT_TEXT_ERRORS)


@functools.lru_cache(maxsize=None)
def install_tree(rev=TREE_REV):
    """`tree_hash` of this checkout at `rev`. TreeError when git cannot say
    or `rev` holds none of the files."""
    found = tree_hash(_git(ls_tree_args(rev)))
    if found is None:
        raise TreeError("no install inputs under %s at %s" % (", ".join(TREE_PATHS), rev))
    return found


def dirty_paths(porcelain):
    """The files `is_tree_input` takes that a `git status --porcelain -z`
    output names as modified, staged or untracked. The two JSON files are
    among them: an uncommitted edit to either would be applied unreviewed,
    under a marker that names HEAD."""
    entries = porcelain.split(LS_TREE_SEPARATOR)
    found, index = set(), 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) <= STATUS_PREFIX_CHARS:
            continue
        paths = [entry[STATUS_PREFIX_CHARS:]]
        if entry[0] in STATUS_TWO_PATH_CODES or entry[1] in STATUS_TWO_PATH_CODES:
            paths.append(entries[index] if index < len(entries) else "")
            index += 1
        found.update(path for path in paths if path and is_tree_input(path))
    return sorted(found)


def dirty_tree_files():
    """The files `is_tree_input` takes under TREE_PATHS that differ from HEAD
    in the working tree, an untracked one included (a gitignored one is not
    seen here; the reconcile looks for override files itself): the marker's hash reads HEAD and the plan
    reads the working tree. TreeError when git cannot say."""
    return dirty_paths(_git(list(STATUS_ARGS) + list(TREE_PATHS)))


def targets_hash(project_id, targets_file=None, allow_file=None, tree=None):
    """A hash of the targets file, the allow file, the project's inputs and
    the tracked install files (`install_tree`, unless `tree` is given): it
    moves when any of them does, a change inside an already-listed target
    included. OSError when a file or the tree cannot be read."""
    parts = [
        pathlib.Path(targets_file or TARGETS_FILE).read_bytes(),
        pathlib.Path(allow_file or ALLOW_FILE).read_bytes(),
        json.dumps(inputs(project_id), sort_keys=True).encode(TEXT_ENCODING),
        (install_tree() if tree is None else tree).encode(TEXT_ENCODING),
    ]
    return hashlib.sha256(HASH_SEPARATOR.join(parts)).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--cluster-name", default=HOST_CLUSTER_NAME)
    parser.add_argument("--location", default=DEFAULT_LOCATION)
    args = parser.parse_args(argv)
    sys.stdout.write(render_tfvars(inputs(args.project_id, args.cluster_name, args.location)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
