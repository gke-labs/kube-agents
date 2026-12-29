"""The pool install reconcile applies the listed addresses and refuses the rest.

`hack/pool_install_reconcile.py` holds a write credential on every pool
project's install state, which carries secrets. These tests pin what bounds
it: the targets file's validators, the plan guard for every action kind with
and without an allow entry, the types it never changes, the conditions of the
one-time state rename, the marker skip, a dry run that changes nothing, the
outcome each path reports, and that nothing from a plan or a state reaches the
output or the report.

No test runs tofu, gcloud or Boskos: each is a stand-in.
"""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import unittest
import urllib.error
from unittest import mock

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE_PATH = _REPO_ROOT / "hack" / "pool_install_reconcile.py"

_spec = importlib.util.spec_from_file_location("pool_install_reconcile", _MODULE_PATH)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)
fleet = tool.fleet
boskos_pool = tool.boskos_pool

P7 = "kube-agents-evals-7"
P8 = "kube-agents-evals-8"
BOSKOS = "http://boskos.test"
SENTINEL = "sentinel-value-that-must-not-leak"
TARGET = "module.drift_pubsub[0]"
TOPIC = "module.drift_pubsub[0].google_pubsub_topic.drift_audit"
SINK = "module.drift_pubsub[0].google_logging_project_sink.drift_audit"
CLUSTER = "module.gke_cluster.google_container_cluster.autopilot[0]"
GATE = "module.gke_cluster.terraform_data.create_after"
OLD_RELEASE = "helm_release.kube_agents"
NEW_RELEASE = "helm_release.kube_agents[0]"
TARGETS = [tool.Target(TARGET, "why", "#1")]


def _plan(*changes):
    """A plan's JSON, every value in it the sentinel."""
    return json.dumps({
        "variables": {"api_server_key": {"value": SENTINEL}},
        "resource_changes": [
            {"address": address, "change": {"actions": list(actions), "before": {"value": SENTINEL}, "after": {"value": SENTINEL}}}
            for actions, address in changes
        ],
    })


def _change(actions, address):
    return fleet.Change(list(actions), address, None)


# Every function the stack can read a file with; a call of one is counted
# wherever it stands, and its path must be a string literal that starts at
# the module's directory, directly or through string locals.
_READ_FUNCTIONS = ("file", "fileexists", "fileset", "templatefile", "filebase64", "filemd5", "filesha1", "filesha256", "filesha512", "filebase64sha256", "filebase64sha512")
_READ_CALL_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:%s)\s*\(" % "|".join(_READ_FUNCTIONS))
_LITERAL_ARGUMENT_RE = re.compile(r'\s*"([^"]*)"')
_COMMENT_LINE_RE = re.compile(r"^\s*(#|//).*$", re.M)
_STRING_LOCAL_RE = re.compile(r'^\s*([a-z0-9_]+)\s*=\s*"([^"]*)"\s*$', re.M)
_LOCAL_REF_RE = re.compile(r"\$\{local\.([a-z0-9_]+)\}")
_PATH_MODULE = "${path.module}/"
# release-digests.yaml exists only in a released chart; `fileexists` answers
# for it either way.
_OPTIONAL_READS = ("release-digests.yaml",)


def _stack_reads(stack=None):
    """Every path the stack's .tf files read with a file-reading function,
    relative to the stack directory, locals resolved. Every call counts:
    AssertionError on one whose path is not a literal this can resolve
    (`file(local.x)`, `file(var.p)`), so a new shape of read fails here."""
    text = "\n".join(path.read_text() for path in sorted(pathlib.Path(stack or tool.STACK_DIR).glob("*.tf")))
    text = _COMMENT_LINE_RE.sub("", text)
    local_values = dict(_STRING_LOCAL_RE.findall(text))
    reads = []
    for call in _READ_CALL_RE.finditer(text):
        literal = _LITERAL_ARGUMENT_RE.match(text, call.end())
        if literal is None:
            raise AssertionError("a read whose path is not a string literal: %r" % text[call.start():call.end() + 40].splitlines()[0])
        argument = literal.group(1)
        for _ in range(len(local_values)):
            resolved = _LOCAL_REF_RE.sub(lambda match: local_values.get(match.group(1), match.group(0)), argument)
            if resolved == argument:
                break
            argument = resolved
        if not argument.startswith(_PATH_MODULE) or "${" in argument[len(_PATH_MODULE):]:
            raise AssertionError("a read the stack copy's test cannot resolve: %r" % argument)
        if not argument.endswith(_OPTIONAL_READS):
            reads.append(argument[len(_PATH_MODULE):])
    return sorted(set(reads))


class Tofu:
    """A stand-in for the tofu runner: records each command, answers by verb."""

    def __init__(self, plan_json=None, state=(NEW_RELEASE,), fail=None, stop_at=None):
        self.calls = []
        self.plan_json = plan_json
        self.state = list(state)
        self.fail = fail
        self.stop_at = stop_at
        self.var_files = []
        self.cwds = set()
        self.envs = []
        # What a `state mv -state=PATH` saw: the copy, its modes, its stack.
        self.copies = []

    def verbs(self):
        return [" ".join(argv[1:3]) if argv[1] == "state" else argv[1] for argv in self.calls]

    def __call__(self, argv, cwd=None, env=None, timeout=None, **_):
        self.calls.append(list(argv))
        self.cwds.add(cwd)
        self.envs.append(dict(env or {}))
        verb = argv[1]
        if self.stop_at == verb:
            raise boskos_pool.Terminated("signal 15")
        if self.fail == verb:
            return subprocess.CompletedProcess(argv, 1, "stdout %s" % SENTINEL, "╷\n│ Error: the summary line\n│ \n│   detail %s\n╵\n" % SENTINEL)
        if verb == "state" and argv[2] == "list":
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.state) + "\n", "")
        if verb == "state" and argv[2] == "pull":
            return subprocess.CompletedProcess(argv, 0, json.dumps({"resources": [{"name": OLD_RELEASE, "value": SENTINEL}]}), "")
        if verb == "state" and argv[2] == "mv" and argv[3].startswith("-state="):
            path = pathlib.Path(argv[3].split("=", 1)[1])
            self.copies.append({
                "path": path,
                "text": path.read_text(),
                "file_mode": stat.S_IMODE(path.stat().st_mode),
                "dir_mode": stat.S_IMODE(path.parent.stat().st_mode),
                "cwd": cwd,
                "stack_files": sorted(entry.name for entry in pathlib.Path(cwd).iterdir()),
                "modules": (pathlib.Path(cwd) / ".." / ".." / "modules" / "drift-pubsub").is_dir(),
                "missing_reads": [path for path in _stack_reads() if not (pathlib.Path(cwd) / path).exists()],
            })
            return subprocess.CompletedProcess(argv, 0, "moved %s" % SENTINEL, "")
        if verb == "plan":
            self.var_files += [pathlib.Path(arg.split("=", 1)[1]).read_text() for arg in argv if arg.startswith("-var-file=")]
            return subprocess.CompletedProcess(argv, 2 if self.plan_json else 0, "plan output %s" % SENTINEL, "")
        if verb == "show":
            return subprocess.CompletedProcess(argv, 0, self.plan_json, "")
        return subprocess.CompletedProcess(argv, 0, "output %s" % SENTINEL, "")


class Gcloud:
    """A stand-in for gcloud: the cluster describe, the marker read and write."""

    def __init__(self, autopilot="True", markers=None, describe_rc=0):
        self.autopilot = autopilot
        self.markers = dict(markers or {})
        self.describe_rc = describe_rc
        self.written = {}
        self.calls = []

    def __call__(self, argv, input=None, **_):
        self.calls.append(list(argv))
        if argv[1:4] == ["container", "clusters", "describe"]:
            return subprocess.CompletedProcess(argv, self.describe_rc, self.autopilot + "\n", "ERROR: (gcloud) refused\n" if self.describe_rc else "")
        if argv[1:3] == ["storage", "cat"]:
            body = self.markers.get(argv[3])
            return subprocess.CompletedProcess(argv, 0 if body is not None else 1, body or "", "" if body is not None else "ERROR: matched no objects\n")
        if argv[1:3] == ["storage", "cp"]:
            self.written[argv[4]] = json.loads(input)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError("unexpected gcloud call: %r" % (argv,))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.gcloud = Gcloud()
        for target, name, value in (
            (tool, "gcloud_runner", self.gcloud),
            (tool, "BACKEND_OVERRIDE_FILE", pathlib.Path(self.tmp.name) / "backend_override.tf"),
            (tool, "_BACKEND_WRITTEN", []),
            (fleet, "_plugin_cache", lambda: self.tmp.name),
            (tool.atexit, "register", lambda *a, **k: None),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def reconcile(self, tofu, dry_run=False, allowed=frozenset(), extras=None, **kwargs):
        return tool.reconcile_install(P7, TARGETS, allowed, runner=tofu, dry_run=dry_run, extras=extras, **kwargs)


class TargetsFileTest(Base):
    def _load(self, document, stack=None):
        path = pathlib.Path(self.tmp.name) / "targets.json"
        path.write_text(document if isinstance(document, str) else json.dumps(document))
        return tool.load_targets(path, stack)

    def _entry(self, address, **extra):
        return dict({"address": address, "why": "w", "change": "#1"}, **extra)

    def test_the_committed_files_load(self):
        targets = tool.load_targets()
        self.assertIn(TARGET, [t.address for t in targets])
        allow = fleet.load_allowlist(tool.ALLOW_FILE)
        self.assertEqual([(entry.address, entry.standing) for entry in allow], [(GATE, True), (SINK, True)], "the updates allowed until a change adds its entry")

    def test_a_resource_and_a_module_address_are_accepted(self):
        loaded = self._load([self._entry("google_pubsub_topic.stockout_alerts[0]"), self._entry(TARGET)])
        self.assertEqual([t.address for t in loaded], ["google_pubsub_topic.stockout_alerts[0]", TARGET])

    def test_a_file_that_is_not_a_list_of_whole_entries_is_refused(self):
        for bad in ("{", {}, [], [1], [{"address": TARGET}], [{"address": TARGET, "why": "w", "change": ""}], [self._entry(TARGET, extra="x")]):
            with self.assertRaises(tool.TargetsError, msg=repr(bad)):
                self._load(bad)

    def test_an_address_outside_the_grammar_is_refused(self):
        for bad in ("drift_pubsub", "module.drift_pubsub[*]", "google_pubsub_topic.x[01]", "data.google_project.x", "a.b c", "-target=x.y"):
            with self.assertRaises(tool.TargetsError, msg=bad):
                self._load([self._entry(bad)])

    def test_the_four_types_are_refused_as_targets(self):
        for bad in (
            "helm_release.kube_agents[0]",
            "helm_release.cert_manager[0]",
            "kubernetes_namespace.x",
            "kubernetes_manifest.y",
            "google_container_cluster.c",
            "google_container_node_pool.p",
            "module.gke_cluster.google_container_cluster.autopilot[0]",
            "module.gke_cluster.google_container_node_pool.gvisor[0]",
        ):
            with self.assertRaises(tool.TargetsError, msg=bad) as raised:
                self._load([self._entry(bad)])
            self.assertIn("may not be a target", str(raised.exception))

    def test_a_module_that_holds_one_is_refused(self):
        with self.assertRaises(tool.TargetsError) as raised:
            self._load([self._entry("module.gke_cluster")])
        self.assertIn("google_container_cluster", str(raised.exception))

    def test_a_module_is_read_through_the_modules_it_calls(self):
        stack = pathlib.Path(self.tmp.name) / "stack"
        (stack / "inner").mkdir(parents=True)
        (stack / "outer").mkdir()
        (stack / "main.tf").write_text('module "outer" {\n  source = "./outer"\n}\nmodule "remote" {\n  source = "hashicorp/x/y"\n}\nmodule "plain" {\n  source = "./inner"\n}\n')
        (stack / "outer" / "main.tf").write_text('resource "google_pubsub_topic" "t" {}\nmodule "inner" {\n  source = "../inner"\n}\n')
        (stack / "inner" / "main.tf").write_text('resource "kubernetes_namespace" "n" {}\n')
        for bad in ("module.outer", "module.plain", "module.outer.module.inner", "module.remote", "module.absent"):
            with self.assertRaises(tool.TargetsError, msg=bad):
                self._load([self._entry(bad)], stack)
        (stack / "inner" / "main.tf").write_text('resource "google_pubsub_subscription" "s" {}\n')
        self.assertEqual(len(self._load([self._entry("module.outer"), self._entry("module.outer.module.inner")], stack)), 2)

    def test_a_variables_file_tofu_would_load_unasked_is_named(self):
        stack = pathlib.Path(self.tmp.name)
        self.assertEqual(tool.autoloaded_var_files(stack), [])
        for name in ("terraform.tfvars", "x.auto.tfvars", "other.tfvars"):
            (stack / name).write_text("")
        self.assertEqual(tool.autoloaded_var_files(stack), ["terraform.tfvars", "x.auto.tfvars"])


class StrayOverrideTest(Base):
    def test_every_override_but_the_tools_own_is_named(self):
        stack = pathlib.Path(self.tmp.name) / "stack"
        stack.mkdir()
        modules = pathlib.Path(self.tmp.name) / "modules"
        (modules / "kube-agents-scope-resolver" / "nested").mkdir(parents=True)
        own = stack / "pool_reconcile_backend_override.tf"
        self.assertEqual(tool.stray_override_files(stack, modules), [])
        for name in (
            "main.tf",
            ".terraform.lock.hcl",
            "overrides_notes.tf",
            "backend_override.tf",
            "providers_lifecycle_override.tf",
            "x_override.tf.json",
            "override.tf",
            "override.tf.json",
            own.name,
        ):
            (stack / name).write_text("")
        with mock.patch.object(tool, "BACKEND_OVERRIDE_FILE", own):
            self.assertEqual(
                tool.stray_override_files(stack, modules),
                ["backend_override.tf", "override.tf", "override.tf.json", "providers_lifecycle_override.tf", "x_override.tf.json"],
                "lifecycle.sh's two files and any other; never the lock file or the tool's own",
            )
            for name in ("backend_override.tf", "override.tf", "override.tf.json", "providers_lifecycle_override.tf", "x_override.tf.json"):
                (stack / name).unlink()
            self.assertEqual(tool.stray_override_files(stack, modules), [], "the tool's own file from an earlier run does not stop the next")
            # Under the modules, at any depth, every form; the tool's own name is no exception there.
            resolver = modules / "kube-agents-scope-resolver"
            for path in (
                resolver / "main.tf",
                resolver / "scope_resolver_lifecycle_override.tf",
                resolver / "nested" / "override.tf.json",
                resolver / "nested" / "x_override.tf.json",
                modules / "override.tf",
                resolver / own.name,
            ):
                path.write_text("")
            self.assertEqual(
                tool.stray_override_files(stack, modules),
                [
                    "terraform/modules/kube-agents-scope-resolver/nested/override.tf.json",
                    "terraform/modules/kube-agents-scope-resolver/nested/x_override.tf.json",
                    "terraform/modules/kube-agents-scope-resolver/pool_reconcile_backend_override.tf",
                    "terraform/modules/kube-agents-scope-resolver/scope_resolver_lifecycle_override.tf",
                    "terraform/modules/override.tf",
                ],
            )
        self.assertEqual(pathlib.Path(tool.__file__).resolve().parents[1] / "terraform/examples/full-install", tool.STACK_DIR)
        default_modules = tool.REPO_ROOT / tool.MODULES_SUBDIR
        self.assertEqual(pathlib.Path(tool.__file__).resolve().parents[1] / "terraform/modules", default_modules.resolve())
        self.assertTrue(default_modules.is_dir(), "the directory stray_override_files() walks when given none")


class GuardTest(unittest.TestCase):
    def _refusals(self, actions, address, allowed=frozenset()):
        return [v.refusal for v in tool.judge([_change(actions, address)], allowed)]

    def test_a_create_is_applied(self):
        self.assertEqual(self._refusals(["create"], TOPIC), [None])
        self.assertEqual(self._refusals(["create"], TOPIC, {TOPIC}), [None])

    def test_an_update_needs_an_allow_entry(self):
        self.assertEqual(self._refusals(["update"], TOPIC), [tool.REFUSAL_UPDATE])
        self.assertEqual(self._refusals(["update"], TOPIC, {SINK}), [tool.REFUSAL_UPDATE])
        self.assertEqual(self._refusals(["update"], TOPIC, {TOPIC}), [None])
        indexed = 'google_project_service.required["pubsub.googleapis.com"]'
        self.assertEqual(self._refusals(["update"], indexed, {"google_project_service.required"}), [None], "an entry without an index covers every instance")

    def test_the_clusters_ordering_gate_is_updated_only_with_its_committed_entry(self):
        # It is in module.gke_cluster and a dependency of every target, but
        # it is no cluster: the refused types do not catch it.
        self.assertEqual(self._refusals(["update"], GATE), [tool.REFUSAL_UPDATE])
        committed = fleet._allowed(fleet.load_allowlist(tool.ALLOW_FILE))
        self.assertEqual(self._refusals(["update"], GATE, committed), [None])
        self.assertEqual(self._refusals(["update"], CLUSTER, committed), [tool.REFUSAL_TYPE % "google_container_cluster"])
        self.assertEqual(self._refusals(["delete", "create"], GATE, committed), [tool.REFUSAL_DESTROY])
        verdicts = tool.judge([_change(["create"], TOPIC), _change(["update"], GATE)], committed)
        self.assertEqual([v.refusal for v in verdicts], [None, None])

    def test_the_drift_audit_sink_is_updated_only_with_its_committed_entry(self):
        self.assertEqual(self._refusals(["update"], SINK), [tool.REFUSAL_UPDATE])
        committed = fleet._allowed(fleet.load_allowlist(tool.ALLOW_FILE))
        self.assertEqual(self._refusals(["update"], SINK, committed), [None])
        self.assertEqual(self._refusals(["update"], TOPIC, committed), [tool.REFUSAL_UPDATE])
        self.assertEqual(self._refusals(["delete", "create"], SINK, committed), [tool.REFUSAL_DESTROY])

    def test_a_delete_or_a_replace_is_refused_whatever_the_allow_file_says(self):
        for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
            for allowed in (frozenset(), frozenset({TOPIC})):
                self.assertEqual(self._refusals(actions, TOPIC, allowed), [tool.REFUSAL_DESTROY], (actions, allowed))

    def test_an_unknown_action_is_refused(self):
        for allowed in (frozenset(), frozenset({TOPIC})):
            self.assertEqual(self._refusals(["forget"], TOPIC, allowed), [tool.REFUSAL_ACTION])

    def test_any_change_to_the_four_types_is_refused_whatever_the_allow_file_says(self):
        for address in (NEW_RELEASE, "helm_release.cert_manager[0]", "kubernetes_namespace.x", CLUSTER, "module.gke_cluster.google_container_node_pool.gvisor[0]"):
            for actions in (["create"], ["update"], ["delete"], ["delete", "create"]):
                for allowed in (frozenset(), frozenset({address})):
                    refusal = self._refusals(actions, address, allowed)[0]
                    self.assertIsNotNone(refusal, (address, actions))
                    self.assertIn("never changed", refusal)

    def test_an_address_it_cannot_read_is_refused(self):
        self.assertEqual(self._refusals(["create"], "?"), [tool.REFUSAL_ADDRESS])

    def test_no_ops_and_reads_are_not_judged(self):
        changes = fleet.plan_changes(_plan((["no-op"], CLUSTER), (["read"], "data.google_project.drift_pubsub[0]"), (["create"], TOPIC)))
        self.assertEqual([(v.address, v.refusal) for v in tool.judge(changes)], [(TOPIC, None)])


class RenameTest(Base):
    def test_the_rename_is_due_only_for_the_old_address_alone(self):
        self.assertTrue(tool.rename_needed({OLD_RELEASE, TOPIC}))
        self.assertFalse(tool.rename_needed({NEW_RELEASE, TOPIC}))
        self.assertFalse(tool.rename_needed({TOPIC}))
        with self.assertRaises(tool.RenameRefused):
            tool.rename_needed({OLD_RELEASE, NEW_RELEASE})

    def test_the_old_address_alone_is_renamed_before_the_plan(self):
        tofu, extras = Tofu(state=(OLD_RELEASE, TOPIC)), {}
        outcome, detail = self.reconcile(tofu, extras=extras)
        self.assertEqual(outcome, tool.OUTCOME_UNCHANGED)
        self.assertEqual(tofu.verbs(), ["init", "state list", "state mv", "plan"])
        self.assertEqual(tofu.calls[2][1:], ["state", "mv", OLD_RELEASE, NEW_RELEASE])
        self.assertTrue(extras[tool.EXTRA_RENAMED])
        self.assertIn(tool.NOTE_RENAMED, detail)

    def test_the_new_address_or_neither_is_left_alone(self):
        for state in ((NEW_RELEASE, TOPIC), (TOPIC,)):
            tofu, extras = Tofu(state=state), {}
            self.assertEqual(self.reconcile(tofu, extras=extras)[0], tool.OUTCOME_UNCHANGED)
            self.assertNotIn("state mv", tofu.verbs())
            self.assertNotIn(tool.EXTRA_RENAMED, extras)

    def test_both_addresses_is_refused_and_nothing_is_planned(self):
        tofu = Tofu(state=(OLD_RELEASE, NEW_RELEASE))
        outcome, detail = self.reconcile(tofu)
        self.assertEqual((outcome, detail), (tool.OUTCOME_REFUSED, tool.REASON_RENAME_BOTH))
        self.assertEqual(tofu.verbs(), ["init", "state list"])

    def test_a_dry_run_renames_a_private_copy_and_plans_against_it(self):
        tofu, extras = Tofu(_plan((["create"], TOPIC)), state=(OLD_RELEASE,)), {}
        outcome, detail = self.reconcile(tofu, dry_run=True, extras=extras)
        self.assertEqual(outcome, tool.OUTCOME_PLANNED)
        self.assertEqual(detail, "create %s; %s" % (TOPIC, tool.NOTE_RENAMED_COPY))
        self.assertIn("local copy only", detail)
        self.assertEqual(tofu.verbs(), ["init", "state list", "state pull", "init", "state mv", "plan", "show"])
        first_init, pull, second_init, mv, plan = tofu.calls[0], tofu.calls[2], tofu.calls[3], tofu.calls[4], tofu.calls[5]
        self.assertEqual(pull[1:], ["state", "pull"])
        self.assertTrue([arg for arg in first_init if arg.startswith("-backend-config=")])
        self.assertFalse([arg for arg in second_init if arg.startswith("-backend-config=")], "the copy's init names no backend")
        (copy,) = tofu.copies
        self.assertEqual(mv[1:], ["state", "mv", "-state=%s" % copy["path"], OLD_RELEASE, NEW_RELEASE])
        self.assertIn("-state=%s" % copy["path"], plan)
        self.assertEqual((copy["file_mode"], copy["dir_mode"]), (0o600, 0o700))
        self.assertIn(SENTINEL, copy["text"], "the copy is the pulled state")
        # The copy's stack has no backend block, so -state applies; the
        # commands on it run there, with a data dir of their own.
        self.assertNotEqual(copy["cwd"], str(tool.STACK_DIR))
        self.assertIn("main.tf", copy["stack_files"])
        self.assertFalse([name for name in copy["stack_files"] if name.endswith("_override.tf") or name.endswith(".tfvars") or name == ".terraform"])
        self.assertTrue(copy["modules"], "the modules the stack calls are copied beside it")
        self.assertEqual(copy["missing_reads"], [], "every file the stack reads is in the copy")
        cwds = sorted(tofu.cwds - {str(tool.STACK_DIR)})
        self.assertEqual(cwds, [copy["cwd"]])
        self.assertNotEqual(tofu.envs[0]["TF_DATA_DIR"], tofu.envs[3]["TF_DATA_DIR"])
        self.assertEqual({env["TF_DATA_DIR"] for env in tofu.envs[3:]}, {tofu.envs[3]["TF_DATA_DIR"]})
        self.assertNotIn(tool.EXTRA_RENAMED, extras, "the bucket's state was not renamed")
        self.assertNotIn(SENTINEL, detail + json.dumps(extras))

    def test_every_file_the_stack_reads_is_copied(self):
        reads = _stack_reads()
        self.assertIn("../../../images.json", reads)
        self.assertIn("../../../charts/kube-agents/Chart.yaml", reads)
        copy_dir = pathlib.Path(self.tmp.name) / "copy"
        copy_dir.mkdir()
        stack = tool._copy_stack(copy_dir)
        for path in reads:
            copied = (stack / path).resolve()
            self.assertTrue(copied.is_file(), path)
            self.assertTrue(copied.is_relative_to(copy_dir.resolve()), "%s resolves outside the copy" % path)
            self.assertEqual(copied.read_bytes(), (tool.STACK_DIR / path).resolve().read_bytes())
        # A read the copy does not cover, and a shape the scan cannot resolve, both fail.
        other = pathlib.Path(self.tmp.name) / "other"
        other.mkdir()
        (other / "main.tf").write_text('locals {\n  x = file("${path.module}/../../../Makefile")\n}\n')
        self.assertEqual(_stack_reads(other), ["../../../Makefile"])
        self.assertFalse((stack / "../../../Makefile").exists())
        (other / "main.tf").write_text('locals {\n  x = file("${var.somewhere}/a")\n}\n')
        with self.assertRaises(AssertionError):
            _stack_reads(other)

    def test_the_read_scanner_counts_every_call_and_fails_on_one_it_cannot_resolve(self):
        other = pathlib.Path(self.tmp.name) / "scan"
        other.mkdir()

        def scan(body):
            (other / "main.tf").write_text("locals {\n%s\n}\n" % body)
            return _stack_reads(other)

        for unresolved in (
            "  x = file(local.x)",
            "  x = file(var.p)",
            '  x = jsondecode(file(format("%s/a", path.module)))',
            "  x = fileexists(local.p)",
            '  x = fileset(var.dir, "*.json")',
            "  x = templatefile(local.template, {})",
            "  x = filebase64(var.p)",
            "  x = filesha256(  local.p  )",
            '  x = file("${path.module}/${var.name}")',
            '  x = file("/etc/passwd")',
            '  d = "${path.module}/../x"\n  x = file("${local.missing}/a")',
        ):
            with self.assertRaises(AssertionError, msg=unresolved):
                scan(unresolved)
        self.assertEqual(
            scan(
                '  dir = "${path.module}/../../../charts"\n'
                '  a = file("${local.dir}/a.yaml")\n'
                '  b = templatefile("${path.module}/t.tpl", {})\n'
                '  c = fileset("${path.module}/files", "*.json")\n'
                '  d = yamldecode(file( "${path.module}/d.yaml" ))\n'
                "  # e = file(var.commented)\n"
                "  f = local.profile(1)\n"
                '  g = fileexists("${local.dir}/release-digests.yaml")'
            ),
            ["../../../charts/a.yaml", "d.yaml", "files", "t.tpl"],
        )
        calls = len(_READ_CALL_RE.findall(_COMMENT_LINE_RE.sub("", "\n".join(p.read_text() for p in sorted(tool.STACK_DIR.glob("*.tf"))))))
        self.assertGreaterEqual(calls, 4, "the stack's file, file, file and fileexists calls are all counted")

    def test_a_dry_run_never_writes_the_buckets_state(self):
        for plan_json in (None, _plan((["create"], TOPIC)), _plan((["delete"], TOPIC))):
            tofu = Tofu(plan_json, state=(OLD_RELEASE,))
            self.reconcile(tofu, dry_run=True)
            for argv in tofu.calls:
                self.assertNotEqual(argv[1:3], ["state", "push"])
                self.assertNotIn(argv[1], ("apply", "import"))
                if argv[1:3] == ["state", "mv"]:
                    self.assertTrue(argv[3].startswith("-state="), "the only rename is on the local file")
                    self.assertNotEqual(tofu.copies[0]["cwd"], str(tool.STACK_DIR))

    def test_a_dry_run_on_a_copy_is_planned_or_refused(self):
        tofu = Tofu(state=(OLD_RELEASE,))
        self.assertEqual(self.reconcile(tofu, dry_run=True), (tool.OUTCOME_PLANNED, "%s; %s" % (tool.REASON_NOTHING, tool.NOTE_RENAMED_COPY)), "a real run would still rename the state")
        tofu = Tofu(_plan((["update"], CLUSTER)), state=(OLD_RELEASE,))
        outcome, detail = self.reconcile(tofu, dry_run=True)
        self.assertEqual(outcome, tool.OUTCOME_REFUSED)
        self.assertIn(tool.NOTE_RENAMED_COPY, detail)

    def test_the_copy_is_deleted_on_success_failure_and_interruption(self):
        done = Tofu(_plan((["create"], TOPIC)), state=(OLD_RELEASE,))
        self.assertEqual(self.reconcile(done, dry_run=True)[0], tool.OUTCOME_PLANNED)
        failed = Tofu(_plan((["create"], TOPIC)), state=(OLD_RELEASE,), fail="plan")
        self.assertEqual(self.reconcile(failed, dry_run=True)[0], tool.OUTCOME_FAILED)
        stopped = Tofu(_plan((["create"], TOPIC)), state=(OLD_RELEASE,), stop_at="plan")
        with self.assertRaises(boskos_pool.Terminated):
            self.reconcile(stopped, dry_run=True)
        for tofu in (done, failed, stopped):
            (copy,) = tofu.copies
            self.assertFalse(copy["path"].exists())
            self.assertFalse(copy["path"].parent.exists(), "the copy's directory, the stack's copy in it")
            self.assertFalse(copy["path"].parent.parent.exists(), "the project's temp directory")

    def test_a_copy_that_cannot_be_made_is_failed_and_deleted(self):
        seen = []

        def refuse(copy_dir):
            seen.append(pathlib.Path(copy_dir))
            self.assertTrue((seen[0] / tool.COPY_STATE_FILE).is_file())
            raise OSError("no space")

        tofu = Tofu(state=(OLD_RELEASE,))
        with mock.patch.object(tool, "_copy_stack", refuse):
            self.assertEqual(self.reconcile(tofu, dry_run=True)[0], tool.OUTCOME_FAILED)
        self.assertFalse(seen[0].exists())
        self.assertEqual(tofu.verbs(), ["init", "state list", "state pull"])


class OutcomeTest(Base):
    def test_a_plan_with_no_changes_is_unchanged(self):
        tofu = Tofu()
        self.assertEqual(self.reconcile(tofu), (tool.OUTCOME_UNCHANGED, tool.REASON_NOTHING))
        self.assertEqual(tofu.verbs(), ["init", "state list", "plan"])

    def test_a_plan_of_no_ops_alone_is_unchanged_and_not_applied(self):
        tofu = Tofu(_plan((["no-op"], TOPIC), (["read"], "data.google_project.drift_pubsub[0]")))
        self.assertEqual(self.reconcile(tofu)[0], tool.OUTCOME_UNCHANGED)
        self.assertNotIn("apply", tofu.verbs())

    def test_creates_are_applied_from_the_saved_plan(self):
        tofu, extras = Tofu(_plan((["create"], TOPIC), (["create"], SINK), (["no-op"], CLUSTER))), {}
        outcome, detail = self.reconcile(tofu, extras=extras)
        self.assertEqual(outcome, tool.OUTCOME_APPLIED)
        self.assertEqual(detail, "create %s, create %s" % (TOPIC, SINK))
        self.assertEqual(tofu.verbs(), ["init", "state list", "plan", "show", "apply"])
        plan, show, apply = tofu.calls[2], tofu.calls[3], tofu.calls[4]
        out = [arg.split("=", 1)[1] for arg in plan if arg.startswith("-out=")]
        self.assertEqual(len(out), 1)
        self.assertEqual(show[-1], out[0])
        self.assertEqual(apply[-1], out[0], "what is applied is the plan that was inspected")
        self.assertNotIn("-target", " ".join(apply))
        self.assertFalse(os.path.exists(os.path.dirname(out[0])), "the plan file's directory is gone")
        self.assertEqual(extras[tool.EXTRA_CHANGES], [{"address": TOPIC, "actions": ["create"]}, {"address": SINK, "actions": ["create"]}])

    def test_the_plan_is_targeted_at_the_listed_addresses_under_the_state_lock(self):
        tofu = Tofu()
        tool.reconcile_install(P7, [tool.Target(TARGET, "w", "#1"), tool.Target("google_pubsub_topic.stockout_alerts[0]", "w", "#2")], runner=tofu)
        init, plan = tofu.calls[0], tofu.calls[2]
        self.assertEqual([arg for arg in plan if arg.startswith("-target=")], ["-target=%s" % TARGET, "-target=google_pubsub_topic.stockout_alerts[0]"])
        self.assertFalse([arg for arg in plan if arg.startswith("-lock")], "the state lock stays on")
        self.assertIn("-backend-config=bucket=%s-tf-state" % P7, init)
        self.assertIn("-backend-config=prefix=full-install/platform-agent-host", init)
        self.assertFalse([arg for arg in init if arg.startswith("-lockfile")], "the stack's lock file is not tracked: a plain init, as the provisioner's")
        self.assertEqual({argv[0] for argv in tofu.calls}, {"terraform"})
        self.assertEqual(tofu.cwds, {str(tool.STACK_DIR)})
        self.assertIn('backend "gcs"', tool.BACKEND_OVERRIDE_FILE.read_text())

    def test_the_named_binary_runs_every_command(self):
        self.assertEqual((tool.DEFAULT_BINARY, tool.BINARIES), ("terraform", ("terraform", "tofu")))
        for binary in ("terraform", "tofu"):
            real = Tofu(_plan((["create"], TOPIC)), state=(OLD_RELEASE,))
            self.assertEqual(self.reconcile(real, binary=binary)[0], tool.OUTCOME_APPLIED)
            self.assertEqual(real.verbs(), ["init", "state list", "state mv", "plan", "show", "apply"])
            dry = Tofu(_plan((["create"], TOPIC)), state=(OLD_RELEASE,))
            self.assertEqual(self.reconcile(dry, dry_run=True, binary=binary)[0], tool.OUTCOME_PLANNED)
            for stand_in, inits in ((real, 1), (dry, 2)):
                self.assertEqual({argv[0] for argv in stand_in.calls}, {binary})
                self.assertEqual([[arg for arg in argv if arg.startswith("-lockfile")] for argv in stand_in.calls if argv[1] == "init"], [[]] * inits, binary)
            failed = Tofu(fail="plan")
            self.assertEqual(self.reconcile(failed, binary=binary), (tool.OUTCOME_FAILED, "%s plan exited 1: the summary line" % binary))

    def test_a_dev_installs_bucket_prefix_and_inputs_replace_the_pools(self):
        inputs = pathlib.Path(self.tmp.name) / "dev.tfvars"
        inputs.write_text('project_id = "dev"\ncluster_name = "dev-host"\nlocation   = "europe-west4"\napi_server_key = "%s"\n' % SENTINEL)
        tofu = Tofu()
        outcome, detail = self.reconcile(tofu, state_bucket="dev-bucket", state_prefix="dev/prefix", inputs_file=str(inputs))
        self.assertEqual(outcome, tool.OUTCOME_UNCHANGED)
        init, plan = tofu.calls[0], tofu.calls[2]
        self.assertIn("-backend-config=bucket=dev-bucket", init)
        self.assertIn("-backend-config=prefix=dev/prefix", init)
        var_files = [arg.split("=", 1)[1] for arg in plan if arg.startswith("-var-file=")]
        self.assertEqual(var_files[0], str(inputs))
        self.assertEqual(len(var_files), 2)
        self.assertRegex(tofu.var_files[1], r'^api_server_key = "[0-9a-f]{32}"\n$', "the later file wins: the given file's key is never planned")
        self.assertFalse(os.path.exists(var_files[1]))
        describe = self.gcloud.calls[0]
        self.assertIn("dev-host", describe)
        self.assertIn("--location=europe-west4", describe)
        self.assertNotIn(SENTINEL, detail)
        missing = self.reconcile(Tofu(), inputs_file=str(inputs) + ".absent")
        self.assertEqual(missing[0], tool.OUTCOME_FAILED)

    def test_a_json_inputs_file_names_the_cluster_the_autopilot_check_reads(self):
        inputs = pathlib.Path(self.tmp.name) / "dev.tfvars.json"
        inputs.write_text(json.dumps({"project_id": "dev", "cluster_name": "dev-host", "location": "europe-west4", "api_server_key": SENTINEL}))
        tofu = Tofu()
        outcome, detail = self.reconcile(tofu, inputs_file=str(inputs))
        self.assertEqual(outcome, tool.OUTCOME_UNCHANGED)
        describe = self.gcloud.calls[0]
        self.assertIn("dev-host", describe)
        self.assertIn("--location=europe-west4", describe)
        self.assertNotIn(SENTINEL, detail)
        for body in ('{"cluster_name": "%s' % SENTINEL, json.dumps([SENTINEL])):
            with self.subTest(body=body[:12]):
                inputs.write_text(body)
                calls, refused = len(self.gcloud.calls), Tofu()
                outcome, detail = self.reconcile(refused, inputs_file=str(inputs))
                self.assertEqual(outcome, tool.OUTCOME_FAILED)
                self.assertIn(str(inputs), detail)
                self.assertNotIn(SENTINEL, detail)
                self.assertEqual((len(self.gcloud.calls), refused.calls), (calls, []), "no cluster read and no terraform call")

    def test_the_marker_follows_the_given_bucket_and_prefix(self):
        self.assertEqual(tool.marker_object(P7), "gs://%s-tf-state/full-install/applied.json" % P7)
        self.assertEqual(tool.marker_object(P7, "b", "x/y"), "gs://b/x/y/applied.json")
        self.assertEqual(tool.marker_object(P7, None, "x/y/"), "gs://%s-tf-state/x/y/applied.json" % P7)
        self.assertEqual(tool.marker_object(P7, "b", None), "gs://b/full-install/applied.json")

    def test_the_plan_gets_the_shared_inputs_and_a_fresh_key(self):
        first, second = Tofu(), Tofu()
        self.reconcile(first)
        self.reconcile(second)
        values = [dict(line.split(" = ", 1) for line in text.splitlines()) for text in (first.var_files[0], second.var_files[0])]
        keys = [json.loads(v.pop("api_server_key")) for v in values]
        self.assertRegex(keys[0], r"^[0-9a-f]{32}$")
        self.assertNotEqual(keys[0], keys[1])
        expected = {key: json.dumps(value) for key, value in tool.pool_install_inputs.inputs(P7).items()}
        self.assertEqual(values, [expected, expected])

    def test_a_refused_change_refuses_the_project_and_applies_nothing(self):
        tofu, extras = Tofu(_plan((["create"], TOPIC), (["update"], CLUSTER), (["delete", "create"], SINK))), {}
        outcome, detail = self.reconcile(tofu, extras=extras)
        self.assertEqual(outcome, tool.OUTCOME_REFUSED)
        self.assertNotIn("apply", tofu.verbs())
        self.assertIn("2 change(s) refused", detail)
        self.assertIn("update %s" % CLUSTER, detail)
        self.assertIn("delete+create %s" % SINK, detail)
        self.assertEqual([c.get("refused") is not None for c in extras[tool.EXTRA_CHANGES]], [False, True, True])

    def test_an_allowed_update_is_applied(self):
        tofu = Tofu(_plan((["update"], SINK)))
        self.assertEqual(self.reconcile(tofu)[0], tool.OUTCOME_REFUSED)
        tofu = Tofu(_plan((["update"], SINK)))
        self.assertEqual(self.reconcile(tofu, allowed=frozenset({SINK}))[0], tool.OUTCOME_APPLIED)
        self.assertIn("apply", tofu.verbs())

    def test_a_standard_host_cluster_is_refused_before_any_tofu(self):
        self.gcloud.autopilot = ""
        tofu = Tofu(_plan((["create"], TOPIC)))
        outcome, detail = self.reconcile(tofu)
        self.assertEqual(outcome, tool.OUTCOME_REFUSED)
        self.assertIn("not an Autopilot cluster", detail)
        self.assertEqual(tofu.calls, [])

    def test_a_cluster_that_cannot_be_read_is_failed(self):
        self.gcloud.describe_rc = 1
        tofu = Tofu()
        self.assertEqual(self.reconcile(tofu)[0], tool.OUTCOME_FAILED)
        self.assertEqual(tofu.calls, [])

    def test_a_failed_command_is_failed_with_its_error_line_only(self):
        for verb, after in (("init", ["init"]), ("plan", ["init", "state list", "plan"]), ("show", ["init", "state list", "plan", "show"]), ("apply", ["init", "state list", "plan", "show", "apply"])):
            tofu = Tofu(_plan((["create"], TOPIC)), fail=verb)
            outcome, detail = self.reconcile(tofu)
            self.assertEqual(outcome, tool.OUTCOME_FAILED, verb)
            self.assertEqual(detail, "terraform %s exited 1: the summary line" % verb)
            self.assertEqual(tofu.verbs(), after)

    def test_the_ceiling_is_a_failure_that_names_the_lock(self):
        def runner(argv, **_):
            raise subprocess.TimeoutExpired(argv, 1)

        outcome, detail = self.reconcile(runner)
        self.assertEqual(outcome, tool.OUTCOME_FAILED)
        self.assertIn("force-unlock", detail)


class DryRunTest(Base):
    def test_a_dry_run_plans_and_inspects_and_changes_nothing(self):
        tofu = Tofu(_plan((["create"], TOPIC)), state=(NEW_RELEASE,))
        self.assertEqual(self.reconcile(tofu, dry_run=True), (tool.OUTCOME_PLANNED, "create %s" % TOPIC))
        self.assertEqual(tofu.verbs(), ["init", "state list", "plan", "show"])

    def test_a_dry_run_still_refuses(self):
        tofu = Tofu(_plan((["delete"], TOPIC)))
        self.assertEqual(self.reconcile(tofu, dry_run=True)[0], tool.OUTCOME_REFUSED)


def _http_error(code, url):
    return urllib.error.HTTPError(url, code, "status %d" % code, {}, io.BytesIO(b""))


class Boskos:
    """A stand-in for boskos_pool._call: every named project free unless busy."""

    def __init__(self, busy=()):
        self.busy = set(busy)
        self.calls = []

    def __call__(self, server, action, params):
        self.calls.append((action, dict(params)))
        if action == "reset":
            return {}
        if action == "acquirebystate":
            if params["names"] in self.busy:
                raise _http_error(404, server)
            return [{"name": params["names"]}]
        return None


class RunTest(Base):
    """main(), end to end over the stand-ins."""

    def setUp(self):
        super().setUp()
        self.boskos = Boskos()
        self.tofu = Tofu()
        self.report = pathlib.Path(self.tmp.name) / "report.json"
        for target, name, value in (
            (boskos_pool, "_call", self.boskos),
            (boskos_pool, "pause", lambda seconds: None),
            (boskos_pool, "_hold_signals", lambda block: None),
            (fleet, "pool_projects", lambda *a, **k: {P7, P8}),
            (fleet, "git_output", lambda args: "c0ffee"),
            (tool.signal, "signal", lambda *a, **k: None),
            (tool, "autoloaded_var_files", lambda *a, **k: []),
            (tool.pool_install_inputs, "dirty_tree_files", lambda: []),
            (tool, "stray_override_files", lambda *a, **k: []),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        real = tool._tofu
        patcher = mock.patch.object(tool, "_tofu", lambda args, runner, deadline, env, ok=(0,), **kwargs: real(args, self.tofu, deadline, env, ok, **kwargs))
        patcher.start()
        self.addCleanup(patcher.stop)

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main(list(argv) + ["--boskos-server", BOSKOS, "--report", str(self.report)])
        self.output = out.getvalue() + err.getvalue()
        self.document = json.loads(self.report.read_text())
        return code

    def _marker(self, project):
        return "gs://%s-tf-state/full-install/applied.json" % project

    def _outcomes(self):
        return {project: entry["outcome"] for project, entry in self.document["outcomes"].items()}

    def test_an_applied_project_is_held_in_its_own_state_released_and_marked(self):
        self.tofu.plan_json = _plan((["create"], TOPIC))
        self.assertEqual(self.main("--project", P7), 0)
        self.assertEqual(self._outcomes(), {P7: "applied"})
        acquire = [params for action, params in self.boskos.calls if action == "acquirebystate"]
        self.assertEqual(acquire, [{"state": "free", "dest": "install-reconciling", "owner": "pool-install-reconcile", "names": P7}])
        self.assertIn(("release", {"name": P7, "dest": "free", "owner": "pool-install-reconcile"}), self.boskos.calls)
        self.assertEqual(self.boskos.calls[0][1]["state"], "install-reconciling", "the stranded reset is on this script's state")
        marker = self.gcloud.written[self._marker(P7)]
        self.assertEqual(marker["targets_hash"], tool.pool_install_inputs.targets_hash(P7))
        self.assertEqual((marker["schema_version"], marker["commit"], marker["project"]), (1, "c0ffee", P7))
        self.assertEqual(self.document["outcomes"][P7]["changes"], [{"address": TOPIC, "actions": ["create"]}])

    def test_a_marker_at_the_current_hash_skips_the_lease_and_the_plan(self):
        self.gcloud.markers[self._marker(P7)] = json.dumps({"schema_version": 1, "targets_hash": tool.pool_install_inputs.targets_hash(P7)})
        self.gcloud.markers[self._marker(P8)] = json.dumps({"schema_version": 1, "targets_hash": "an older hash"})
        self.assertEqual(self.main("--all"), 0)
        self.assertEqual(self._outcomes(), {P7: "unchanged", P8: "unchanged"})
        self.assertEqual(self.document["outcomes"][P7]["detail"], tool.REASON_MARKER)
        self.assertEqual([params["names"] for action, params in self.boskos.calls if action == "acquirebystate"], [P8])
        self.assertEqual(set(self.gcloud.written), {self._marker(P8)}, "the visited project gets its marker; the skipped one is not rewritten")
        self.assertFalse([argv for argv in self.gcloud.calls if P7 in " ".join(argv) and "describe" in argv])

    def test_a_marker_of_another_schema_or_shape_is_not_current(self):
        current = tool.pool_install_inputs.targets_hash(P7)
        for body in (None, "not json", "[]", json.dumps({"schema_version": 2, "targets_hash": current}), json.dumps({"schema_version": 1})):
            gcloud = Gcloud(markers={} if body is None else {self._marker(P7): body})
            with mock.patch.object(tool, "gcloud_runner", gcloud):
                self.assertFalse(tool.marker_is_current(P7, current), body)

    def test_a_dry_run_writes_no_marker_and_applies_nothing(self):
        self.tofu.plan_json = _plan((["create"], TOPIC))
        self.tofu.state = [OLD_RELEASE]
        self.assertEqual(self.main("--project", P7, "--dry-run"), 0)
        self.tofu.state = [NEW_RELEASE]
        self.assertEqual(self.main("--project", P8, "--dry-run"), 0)
        self.assertEqual(self._outcomes(), {P8: "planned"})
        self.assertEqual(self.gcloud.written, {})
        self.assertNotIn("apply", self.tofu.verbs())
        self.assertEqual([argv[3][:7] for argv in self.tofu.calls if argv[1:3] == ["state", "mv"]], ["-state="], "the one rename was the first project's local copy")
        self.assertTrue(self.document["dry_run"])
        self.assertEqual(self.document["renamed"], [])

    def test_nothing_from_a_dry_runs_state_copy_is_printed_or_reported(self):
        self.tofu.plan_json = _plan((["create"], TOPIC))
        self.tofu.state = [OLD_RELEASE]
        self.assertEqual(self.main("--project", P7, "--dry-run"), 0)
        self.assertEqual(self._outcomes(), {P7: "planned"})
        self.assertIn(SENTINEL, self.tofu.copies[0]["text"])
        self.assertNotIn(SENTINEL, self.output + self.report.read_text())
        self.assertIn("local copy only", self.document["outcomes"][P7]["detail"])
        self.assertFalse(self.tofu.copies[0]["path"].exists())

    def test_the_dev_flags_reach_the_plan_and_the_marker(self):
        inputs = pathlib.Path(self.tmp.name) / "dev.tfvars"
        inputs.write_text('project_id = "dev"\n')
        self.assertEqual(self.main("--project", "dev", "--no-lease", "--state-bucket", "dev-bucket", "--state-prefix", "dev/prefix", "--inputs-file", str(inputs), "--binary", "tofu"), 0)
        self.assertEqual(self._outcomes(), {"dev": "unchanged"})
        self.assertEqual({argv[0] for argv in self.tofu.calls}, {"tofu"})
        self.assertIn("-backend-config=bucket=dev-bucket", self.tofu.calls[0])
        self.assertEqual(set(self.gcloud.written), {"gs://dev-bucket/dev/prefix/applied.json"})
        written = self.gcloud.written["gs://dev-bucket/dev/prefix/applied.json"]["targets_hash"]
        self.assertNotEqual(written, tool.pool_install_inputs.targets_hash("dev"), "the given inputs are part of the hash")
        self.gcloud.markers["gs://dev-bucket/dev/prefix/applied.json"] = json.dumps({"schema_version": 1, "targets_hash": written})
        calls = len(self.tofu.calls)
        self.assertEqual(self.main("--project", "dev", "--no-lease", "--state-bucket", "dev-bucket", "--state-prefix", "dev/prefix", "--inputs-file", str(inputs)), 0)
        self.assertEqual(len(self.tofu.calls), calls, "the marker under the given prefix is the one read")
        self.assertEqual(self.main("--project", "dev", "--no-lease", "--inputs-file", str(inputs) + ".absent"), 1)
        self.assertIn("could not read the inputs file", self.document["error"])

    def test_an_unchanged_plan_writes_the_marker(self):
        self.assertEqual(self.main("--project", P7), 0)
        self.assertEqual(self._outcomes(), {P7: "unchanged"})
        self.assertEqual(self.gcloud.written[self._marker(P7)]["outcome"], "unchanged")

    def test_a_refused_project_reds_the_run_and_gets_no_marker(self):
        self.tofu.plan_json = _plan((["update"], CLUSTER))
        self.assertEqual(self.main("--all", "--workers", "2"), 1)
        self.assertEqual(self._outcomes(), {P7: "refused", P8: "refused"})
        self.assertEqual(self.gcloud.written, {})
        self.assertEqual(self.document["summary"]["refused"], 2)
        self.assertEqual(self.document["exit"], "failed")
        self.assertEqual(len([1 for action, _ in self.boskos.calls if action == "release"]), 2, "a refused project is still released")

    def test_a_failed_project_reds_the_run(self):
        self.tofu.fail = "plan"
        self.assertEqual(self.main("--project", P7), 1)
        self.assertEqual(self._outcomes(), {P7: "failed"})
        self.assertEqual(self.gcloud.written, {})

    def test_a_busy_project_is_busy_and_does_not_red_a_named_run(self):
        self.boskos.busy = {P7}
        self.assertEqual(self.main("--project", P7, "--project", P8), 0)
        self.assertEqual(self._outcomes(), {P7: "busy", P8: "unchanged"})

    def test_an_all_run_that_held_nothing_is_red(self):
        self.boskos.busy = {P7, P8}
        self.assertEqual(self.main("--all"), 1)
        self.assertEqual(self._outcomes(), {P7: "busy", P8: "busy"})

    def test_a_name_outside_the_mapping_is_failed_before_boskos(self):
        self.assertEqual(self.main("--project", "kube-agents-evals-typo"), 1)
        self.assertFalse([1 for action, _ in self.boskos.calls if action == "acquirebystate"])

    def test_no_lease_asks_boskos_for_nothing(self):
        self.assertEqual(self.main("--project", "a-dev-project", "--no-lease"), 0)
        self.assertEqual(self.boskos.calls, [])
        self.assertEqual(self._outcomes(), {"a-dev-project": "unchanged"})

    def test_the_report_names_each_renamed_project(self):
        self.tofu.state = [OLD_RELEASE]
        self.assertEqual(self.main("--project", P7), 0)
        self.assertEqual(self.document["renamed"], [P7])
        self.assertTrue(self.document["outcomes"][P7]["state_renamed"])

    def test_a_project_the_budget_cannot_fit_is_not_reached(self):
        ticks = iter(range(0, 100000, 400))
        with mock.patch.object(fleet, "clock", lambda: next(ticks)):
            self.assertEqual(self.main("--project", P7, "--project", P8, "--budget-seconds", "900"), 0)
        self.assertEqual(self._outcomes()[P8], "not_reached")

    def test_a_malformed_targets_file_stops_the_run_before_any_lease(self):
        with mock.patch.object(tool, "load_targets", side_effect=tool.TargetsError("bad targets")):
            self.assertEqual(self.main("--all"), 1)
        self.assertEqual(self.boskos.calls, [])
        self.assertEqual(self.document["error"], "bad targets")

    def test_a_dirty_install_tree_refuses_a_real_run_and_allows_a_dry_run(self):
        dirty = ["terraform/examples/full-install/main.tf", "terraform/modules/drift-pubsub/new.tf"]
        with mock.patch.object(tool.pool_install_inputs, "dirty_tree_files", lambda: dirty):
            self.assertEqual(self.main("--project", P7), 1)
            self.assertEqual(self.boskos.calls, [], "refused before any lease")
            self.assertEqual(self.tofu.calls, [])
            self.assertEqual(self.gcloud.written, {})
            for path in dirty:
                self.assertIn(path, self.document["error"])
            self.assertIn("--dry-run", self.document["error"])
            self.assertEqual(self.main("--all"), 1)
            self.assertEqual(self.boskos.calls, [])
            # A dry run writes no marker, so the tree it plans need not be a commit.
            self.assertEqual(self.main("--project", P7, "--dry-run"), 0)
            self.assertEqual(self._outcomes(), {P7: "unchanged"})
            self.assertEqual(self.gcloud.written, {})

    def test_a_dirty_targets_file_refuses_a_real_run_and_a_dry_run_plans_and_lists_it(self):
        targets = "terraform/examples/full-install/pool-reconcile-targets.json"
        self.assertEqual(tool.pool_install_inputs.dirty_paths(" M %s\0" % targets), [targets], "the real filter takes the file")
        self.gcloud.markers[self._marker(P7)] = json.dumps({"schema_version": 1, "targets_hash": tool.pool_install_inputs.targets_hash(P7)})
        self.tofu.plan_json = _plan((["create"], TOPIC))
        with mock.patch.object(tool.pool_install_inputs, "dirty_tree_files", lambda: [targets]):
            self.assertEqual(self.main("--project", P7), 1)
            self.assertEqual(self.boskos.calls, [], "refused before any lease")
            self.assertEqual(self.tofu.calls, [])
            self.assertEqual(self.gcloud.written, {})
            self.assertIn(targets, self.document["error"])
            self.assertEqual(self.main("--project", P7, "--dry-run"), 0)
            self.assertEqual(self._outcomes(), {P7: "planned"})
            self.assertEqual(self.document["dirty_tree"], [targets])
            self.assertEqual(self.gcloud.written, {})

    def test_a_dry_run_on_a_dirty_tree_plans_whatever_the_marker_says(self):
        current = json.dumps({"schema_version": 1, "targets_hash": tool.pool_install_inputs.targets_hash(P7)})
        self.gcloud.markers[self._marker(P7)] = current
        self.tofu.plan_json = _plan((["create"], TOPIC))
        self.assertEqual(self.main("--project", P7, "--dry-run"), 0)
        self.assertEqual(self._outcomes(), {P7: "unchanged"}, "a clean tree: the marker speaks for it")
        self.assertEqual(self.document["dirty_tree"], [])
        self.assertNotIn("dirty tree", self.output)
        self.assertEqual(self.tofu.calls, [])
        with mock.patch.object(tool.pool_install_inputs, "dirty_tree_files", lambda: ["terraform/modules/drift-pubsub/main.tf"]):
            self.assertEqual(self.main("--project", P7, "--dry-run"), 0)
            self.assertEqual(self._outcomes(), {P7: "planned"})
            self.assertEqual(self.tofu.verbs(), ["init", "state list", "plan", "show"])
            # On the record: a reader can tell the plan was made from uncommitted edits.
            self.assertEqual(self.document["dirty_tree"], ["terraform/modules/drift-pubsub/main.tf"])
            self.assertEqual([line for line in self.output.splitlines() if "dirty tree" in line], [tool.NOTE_DIRTY_TREE % "terraform/modules/drift-pubsub/main.tf"])
            self.assertEqual(self.gcloud.written, {})
            self.gcloud.markers[self._marker(P8)] = json.dumps({"schema_version": 1, "targets_hash": tool.pool_install_inputs.targets_hash(P8)})
            self.assertEqual(self.main("--all", "--dry-run"), 0)
            self.assertEqual(self._outcomes(), {P7: "planned", P8: "planned"})

    def test_a_stray_override_file_stops_a_real_run_and_a_dry_run(self):
        strays = ["backend_override.tf", "terraform/modules/kube-agents-scope-resolver/scope_resolver_lifecycle_override.tf"]
        with mock.patch.object(tool, "stray_override_files", lambda *a, **k: strays):
            for argv in (("--project", P7), ("--project", P7, "--dry-run"), ("--all",)):
                self.assertEqual(self.main(*argv), 1, argv)
                self.assertEqual(self.boskos.calls, [])
                self.assertEqual(self.tofu.calls, [])
                for name in strays:
                    self.assertIn(name, self.document["error"])
        self.assertEqual(self.main("--project", P7), 0)

    def test_a_clean_install_tree_runs_and_an_unreadable_one_stops(self):
        self.assertEqual(self.main("--project", P7), 0)
        self.assertEqual(set(self.gcloud.written), {self._marker(P7)})

        def unreadable():
            raise tool.pool_install_inputs.TreeError("git status exited 128")

        with mock.patch.object(tool.pool_install_inputs, "dirty_tree_files", unreadable):
            self.assertEqual(self.main("--project", P8), 1)
        self.assertIn("could not hash the install files", self.document["error"])

    def test_the_report_names_the_install_tree_without_stop_when_moved(self):
        with mock.patch.object(tool.pool_install_inputs, "install_tree", lambda *a, **k: "7ree"):
            self.assertEqual(self.main("--project", P7), 0)
        self.assertEqual(self.document["install_tree"], "7ree")

    def test_a_stray_variables_file_stops_the_run(self):
        with mock.patch.object(tool, "autoloaded_var_files", lambda *a, **k: ["terraform.tfvars"]):
            self.assertEqual(self.main("--all"), 1)
        self.assertEqual(self.boskos.calls, [])

    def test_a_termination_marks_the_project_interrupted_and_releases_it(self):
        def stopped(*a, **k):
            raise boskos_pool.Terminated("signal 15")

        with mock.patch.object(tool, "_tofu", stopped):
            self.assertEqual(self.main("--project", P7, "--project", P8), boskos_pool.TERMINATED_EXIT_CODE)
        self.assertEqual(self._outcomes(), {P7: "interrupted", P8: "not_reached"})
        self.assertIn(("release", {"name": P7, "dest": "free", "owner": "pool-install-reconcile"}), self.boskos.calls)

    def test_nothing_from_the_plan_the_state_or_the_key_is_printed_or_reported(self):
        # Every value in the plan's JSON, tofu's stdout and the body of its
        # error output is the sentinel; the key is read from the variables
        # file tofu was given.
        self.tofu.plan_json = _plan((["create"], TOPIC), (["update"], CLUSTER))
        self.assertEqual(self.main("--all", "--workers", "1"), 1)
        seen = self.output + self.report.read_text()
        self.tofu.plan_json = _plan((["create"], TOPIC))
        self.assertEqual(self.main("--project", P7), 0)
        seen += self.output + self.report.read_text()
        self.tofu.fail = "apply"
        self.assertEqual(self.main("--project", P8), 1)
        seen += self.output + self.report.read_text() + json.dumps(self.gcloud.written)
        self.assertNotIn(SENTINEL, seen)
        self.assertIn(TOPIC, seen)
        self.assertIn("the summary line", seen)
        keys = [json.loads(dict(line.split(" = ", 1) for line in text.splitlines())["api_server_key"]) for text in self.tofu.var_files]
        self.assertGreaterEqual(len(keys), 4)
        for key in keys:
            self.assertNotIn(key, seen)


class KeyScrubTest(Base):
    def test_an_error_line_that_carries_the_key_is_scrubbed(self):
        def leaky(argv, **_):
            if argv[1] == "plan":
                text = next(pathlib.Path(arg.split("=", 1)[1]).read_text() for arg in argv if arg.startswith("-var-file="))
                self.key = json.loads(dict(line.split(" = ", 1) for line in text.splitlines())["api_server_key"])
                return subprocess.CompletedProcess(argv, 1, "", "Error: bad value %s\n" % self.key)
            return subprocess.CompletedProcess(argv, 0, NEW_RELEASE, "")

        outcome, detail = self.reconcile(leaky)
        self.assertEqual(outcome, tool.OUTCOME_FAILED)
        self.assertNotIn(self.key, detail)
        self.assertIn(tool.REDACTED, detail)


class FlagsTest(Base):
    def _error(self, *argv):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            tool.main(list(argv))

    def test_the_flag_combinations_the_fleet_reconcile_refuses_are_refused(self):
        self._error()
        self._error("--all", "--project", P7)
        self._error("--all", "--no-lease")
        self._error("--project", P7, "--workers", "2")
        self._error("--all", "--workers", "0")
        self._error("--all", "--stop-when-moved", "main")
        self._error("--all", "--budget-seconds", "10")
        self._error("--all", "--project-ceiling-seconds", "0")
        self._error("--all", "--binary", "tofu2")

    def test_the_dev_flags_need_one_named_project_and_no_lease(self):
        for flag, value in (("--state-bucket", "b"), ("--state-prefix", "x/y"), ("--inputs-file", "dev.tfvars")):
            self._error("--all", flag, value)
            self._error("--project", P7, flag, value)
            self._error("--project", P7, "--project", P8, "--no-lease", flag, value)
            self._error("--project", P7, "--no-lease", flag, "")
            self._error("--project", P7, "--no-lease", flag)

    def test_the_hold_outlasts_the_ceiling_and_the_grace(self):
        self.assertEqual(tool.STRANDED_AFTER[-1], "m")
        self.assertGreater(int(tool.STRANDED_AFTER[:-1]) * 60, tool.PROJECT_TIMEOUT_SECONDS + fleet.INTERRUPT_GRACE_SECONDS)
        self.assertNotEqual(tool.HOLD_STATE, fleet.HOLD_STATE)

    def test_the_install_tree_moves_with_an_input_and_not_with_a_doc(self):
        def listing(files):
            return "\0".join("100644 blob %s\t%s" % (blob, path) for path, blob in files.items())

        files = {
            "terraform/examples/full-install/main.tf": "a1",
            "terraform/examples/full-install/pool-reconcile-targets.json": "a2",
            "terraform/examples/full-install/README.md": "d1",
            "terraform/modules/drift-pubsub/main.tf": "a3",
            "hack/pool_install_reconcile.py": "a4",
            "scripts/pool_install_inputs.py": "a5",
        }

        def tree(changed):
            with mock.patch.object(fleet, "git_output", lambda args: listing(dict(files, **changed))) as _:
                return tool.install_tree("HEAD")

        base = tree({})
        self.assertEqual(base, tree({"terraform/examples/full-install/README.md": "d2"}))
        for path in set(files) - {"terraform/examples/full-install/README.md"}:
            self.assertNotEqual(base, tree({path: "ff"}), path)
        with mock.patch.object(fleet, "git_output", lambda args: ""), self.assertRaises(fleet.NoStackError):
            tool.install_tree("HEAD")
        self.assertEqual(tool.Run(TARGETS).reason_moved, tool.REASON_MOVED)


if __name__ == "__main__":
    unittest.main()
