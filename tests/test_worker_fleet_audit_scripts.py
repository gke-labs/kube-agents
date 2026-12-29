"""The fleet-audit report scripts and the compliance collector in the worker image (#5623).

a2a/Dockerfile.worker copies the fleet-audit AgentProfile's report scripts, and
the compliance audit's collector with its closure, into
/opt/kube-agents/scripts/fleet-audit from their sources at build time, flat, so a script's
own directory is where Python finds the modules it imports. This holds the COPY
to exactly that set of sources, and checks the set imports from one directory
alone, as the image's build-time check does, without building the image.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_DOCKERFILE = REPO_ROOT / "a2a" / "Dockerfile.worker"
DEST = "/opt/kube-agents/scripts/fleet-audit/"

# audit_report.py and the modules its finish paths import, and collect.py and
# the modules its compliance-audit path imports: the closures a profile worker
# needs, and no more.
SOURCES = (
    "agents/platform/skills/fleet-audit/scripts/audit_report.py",
    "agents/platform/skills/fleet-audit/scripts/report_status.py",
    "agents/platform/skills/fleet-audit/scripts/manifest_delta.py",
    "agents/platform/scripts/gitops_workspace.py",
    "agents/platform/scripts/repo_ref.py",
    "agents/platform/scripts/gitops_preflight.py",
    "agents/platform/scripts/credential_proxy_client.py",
    "agents/platform/scripts/vcs_client.py",
    # The compliance audit's collector and its closure (#5623).
    "agents/platform/skills/fleet-audit/scripts/collect.py",
    "agents/platform/skills/fleet-audit/scripts/kcc_health.py",
    "agents/platform/scripts/fleet_scope_args.py",
    "agents/platform/scripts/collector_run.py",
    "agents/platform/scripts/broker_admission.py",
    "agents/platform/scripts/declared_intent_search.py",
    # The fleet consistency drift collector (#5620): collect.py's closure.
    "agents/platform/skills/fleet-audit/scripts/fleet_drift.py",
    # The upgrade retrospective's collector (#5620) and the Monitoring
    # session it shares with the waste collector.
    "agents/platform/skills/fleet-audit/scripts/upgrade_retrospective.py",
    "agents/platform/skills/fleet-audit/scripts/fleet_waste.py",
    # The security-patch audit's collector (#10244): collect.py's closure and
    # the readiness modules below, which it imports at load, and the reader
    # of the scope's cluster set its merge takes (--cluster-set).
    "agents/platform/skills/fleet-audit/scripts/patch_readiness.py",
    "agents/platform/skills/fleet-audit/scripts/cluster_set.py",
    # The weekly brief's queue read (#10246), which the brief's turn on
    # fleet-audit runs first, and the queue module it imports. It reads through
    # the broker client above and never imports the weekly review.
    "agents/platform/scripts/upgrade_readiness_brief_queue.py",
    "agents/platform/scripts/findings_queue.py",
    # The onboarding task's per-cluster inventory collector (#5623):
    # collect.py's closure.
    "agents/platform/skills/fleet-audit/scripts/cluster_inventory_collect.py",
    # The stockout audit's collector (#10269) and its Cloud Logging reads.
    "agents/platform/skills/fleet-audit/scripts/fleet_stockout.py",
    "agents/platform/scripts/logging_reads.py",
)

# The readiness modules collect.py's webhook check imports, copied to the path
# it derives from its own: parents[2]/fleet-upgrade-verification/scripts.
READINESS_SRC = REPO_ROOT / "agents/platform/skills/fleet-upgrade-verification/scripts"
READINESS_DEST = "/opt/kube-agents/fleet-upgrade-verification/scripts/"
READINESS_FILES = ("upgrade_readiness.py", "upgrade_shape_tables.py", "known_issues.json", "removed_apis.json")


def scripts_dir(tmp: str) -> Path:
    """The image's own layout under tmp, <tmp>/opt/kube-agents/scripts/fleet-audit:
    audit_report.py reads Path(__file__).parents[3] at import, which a
    shallow directory doesn't have."""
    d = Path(tmp) / DEST.strip("/")
    d.mkdir(parents=True)
    return d


def readiness_dir(tmp: str) -> Path:
    """The readiness modules at READINESS_DEST under tmp, where the image puts
    them and collect.py and patch_readiness.py look for them."""
    readiness = Path(tmp) / READINESS_DEST.strip("/")
    readiness.mkdir(parents=True)
    for name in READINESS_FILES:
        shutil.copy(READINESS_SRC / name, readiness / name)
    shutil.copytree(READINESS_SRC / "readiness_rules", readiness / "readiness_rules")
    return readiness


def copy_sources(dockerfile: str) -> list[str]:
    """The sources of the COPY whose destination is DEST."""
    joined = re.sub(r"\\\n\s*", " ", dockerfile)
    for line in joined.splitlines():
        words = line.split()
        if words[:1] == ["COPY"] and words[-1] == DEST:
            return [w for w in words[1:-1] if not w.startswith("--")]
    return []


DISPATCH_GO = REPO_ROOT / "a2a" / "lib" / "dispatch.go"
AGENTPROFILE_TYPES_GO = REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "agentprofile_types.go"


def go_string_const(path: Path, name: str) -> str:
    m = re.search(r"^const " + re.escape(name) + r'\s*=\s*"([^"]+)"', path.read_text(), re.M)
    if not m:
        raise AssertionError(f"no const {name} in {path}")
    return m.group(1)


VERBATIM_SRC = REPO_ROOT / "agents/platform/skills/fleet-audit/scripts/verbatim-results.json"
VERBATIM_GO = REPO_ROOT / "a2a" / "worker-adapter" / "verbatimresult.go"


class WorkerFleetAuditScriptsTest(unittest.TestCase):
    def test_the_verbatim_allowlist_ships_where_the_worker_reads_it(self):
        """The image copies the allowlist to the path the worker's default
        names, read-only, under the script root its file check requires."""
        m = re.search(r'DefaultVerbatimResultsFile\s*=\s*lib\.ScriptRoot \+ "([^"]+)"', VERBATIM_GO.read_text())
        self.assertTrue(m, "no DefaultVerbatimResultsFile in verbatimresult.go")
        dest = go_string_const(DISPATCH_GO, "ScriptRoot") + m.group(1)
        joined = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        copies = [line.split() for line in joined.splitlines() if line.split()[-1:] == [dest]]
        self.assertEqual(len(copies), 1, f"want one COPY to {dest}")
        self.assertEqual(copies[0], ["COPY", "--chmod=0644", str(VERBATIM_SRC.relative_to(REPO_ROOT)), dest])

    def test_each_verbatim_entry_is_a_shipped_collector_its_flag_and_its_record_prefix(self):
        """Every entry names a collector this image ships, a flag that
        collector takes, and the prefix of the record line that flag prints,
        as the collector spells it."""
        entries = json.loads(VERBATIM_SRC.read_text())["commands"]
        self.assertTrue(entries)
        shipped = {DEST + Path(s).name: REPO_ROOT / s for s in SOURCES}
        for e in entries:
            with self.subTest(script=e["script"]):
                # `args`, optional, pins the arguments after the script (the
                # worker anchors it); an entry with one still names its flag.
                # `file`, optional, is the fixed path the command writes its
                # whole record to (#9795); its args pattern names it.
                self.assertIn(
                    sorted(e),
                    (["flag", "prefix", "script"], ["args", "flag", "prefix", "script"], ["args", "file", "flag", "prefix", "script"]),
                )
                if "args" in e:
                    re.compile(e["args"])
                    self.assertIn(e["flag"], e["args"].split())
                if "file" in e:
                    self.assertIn(e["file"].replace(".", "\\."), e["args"])  # Go's regexp.QuoteMeta
                    code = shipped[e["script"]].read_text()
                    self.assertIn(
                        e["prefix"].strip() + "_FILE sha256:", code,
                        "the entry's collector prints no digest line for its file",
                    )
                self.assertIn(e["script"], shipped, "an entry names a script the image doesn't ship")
                code = shipped[e["script"]].read_text()
                self.assertRegex(code, r'add_argument\(\s*' + re.escape(json.dumps(e["flag"])))
                self.assertRegex(code, r'(?m)^[A-Z_]+_PREFIX = ' + re.escape(json.dumps(e["prefix"])) + "$")

    def test_the_scripts_are_under_the_helper_script_root(self):
        """A script row (spec.scripts[].path) may name only a path under the one
        helper script root: lib.ScriptRoot for the dispatcher and the worker, and
        AgentProfileScriptRoot for the CRD's validation. The scripts' directory
        stays under both, so the two can't drift apart."""
        for path, name in ((DISPATCH_GO, "ScriptRoot"), (AGENTPROFILE_TYPES_GO, "AgentProfileScriptRoot")):
            root = go_string_const(path, name)
            self.assertTrue(root.endswith("/"), f"{name} = {root!r}")
            self.assertTrue(DEST.startswith(root), f"{DEST} is not under {name} = {root!r}")

    def test_the_directories_exist_before_the_moded_copy(self):
        # A COPY --chmod creates each missing directory on its destination
        # path with the files' mode, 0644, which the worker's user can't
        # enter (buildx; Cloud Build's docker build doesn't). A mkdir -p of
        # the destination before it makes them 0755 instead.
        lines = [line.strip() for line in re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text()).splitlines()]
        copy_at = next(i for i, line in enumerate(lines) if line.split()[:1] == ["COPY"] and line.split()[-1] == DEST)
        mkdir_at = [i for i, line in enumerate(lines[:copy_at]) if line == "RUN mkdir -p " + DEST.rstrip("/")]
        self.assertTrue(mkdir_at, f"no `RUN mkdir -p {DEST.rstrip('/')}` before the COPY into it")

    def test_the_copy_names_exactly_the_closure(self):
        self.assertEqual(sorted(copy_sources(WORKER_DOCKERFILE.read_text())), sorted(SOURCES))

    def test_the_closure_imports_from_one_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            readiness_dir(tmp)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            modules = [Path(s).stem for s in SOURCES]
            subprocess.run(
                [sys.executable, "-c", "import sys; sys.path[:0] = ['.']; [__import__(m) for m in sys.argv[1:]]", *modules],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
            out = subprocess.run(
                [sys.executable, "audit_report.py", "finish", "--help"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
            self.assertIn("--dry-run", out.stdout)

    def test_the_readiness_copy_is_exactly_its_sources(self):
        """The worker copies the readiness files and the whole readiness_rules
        package to READINESS_DEST, the path collect.py derives from its own
        place, and nothing from the skill's tests or testdata."""
        text = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        files = rules = None
        for line in text.splitlines():
            words = line.split()
            if words[:1] == ["COPY"] and words[-1] == READINESS_DEST:
                files = [w for w in words[1:-1] if not w.startswith("--")]
            if words[:1] == ["COPY"] and words[-1] == READINESS_DEST + "readiness_rules/":
                rules = [w for w in words[1:-1] if not w.startswith("--")]
        self.assertEqual(sorted(files or []), sorted(str((READINESS_SRC / f).relative_to(REPO_ROOT)) for f in READINESS_FILES))
        self.assertEqual(rules, [str((READINESS_SRC / "readiness_rules").relative_to(REPO_ROOT)) + "/"])
        # The whole directory is copied, so it may hold modules alone: no
        # tests, testdata, conftest or data files that would ship with it.
        entries = list((READINESS_SRC / "readiness_rules").iterdir())
        stray = [e.name for e in entries if e.name != "__pycache__" and (not e.is_file() or e.suffix != ".py" or e.name.startswith("test_") or e.name == "conftest.py")]
        self.assertEqual(stray, [], "readiness_rules/ holds files the whole-directory copy would ship")
        # And no --chmod on that copy, which would set the directories' mode too.
        rules_copy = next(line for line in text.splitlines() if line.split()[:1] == ["COPY"] and line.split()[-1] == READINESS_DEST + "readiness_rules/")
        self.assertNotIn("--chmod", rules_copy)
        self.assertEqual(
            Path(DEST).parents[1] / "fleet-upgrade-verification" / "scripts",
            Path(READINESS_DEST),
            "the readiness destination is not where collect.py looks (parents[2] of the script)",
        )

    def test_the_collector_runs_from_the_image_layout(self):
        """collect.py imports from the flat directory, finds the readiness
        modules where the image puts them, and answers --help."""
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            readiness_dir(tmp)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            subprocess.run(
                [sys.executable, "-c", "import sys; sys.path[:0] = ['.']; import collect; assert collect._upgrade_readiness() is not None"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
            out = subprocess.run([sys.executable, "collect.py", "--help"], cwd=d, env=env, check=True, capture_output=True, text=True)
            self.assertIn("compliance-audit", out.stdout)

    def test_the_patch_collector_s_parent_steps_run_from_the_image_layout(self):
        """patch_readiness.py from the flat directory, with no gcloud: it
        answers --help, orders a cluster never served first, and merges a
        child that returned nothing into that cluster's gate-failed row."""
        target = "acme/us-central1/c0"
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            readiness_dir(tmp)
            scratch = Path(tmp) / "scratch"
            scratch.mkdir()
            env = {"PATH": "/nonexistent", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1", "FLEET_AUDIT_SCRATCH_DIR": str(scratch)}
            out = subprocess.run([sys.executable, "patch_readiness.py", "--help"], cwd=d, env=env, check=True, capture_output=True, text=True)
            self.assertIn("--merge-records", out.stdout)
            out = subprocess.run(
                [sys.executable, "patch_readiness.py", "--delegation-order", target],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
            self.assertEqual(out.stdout, target + "\n")
            out = subprocess.run(
                [sys.executable, "patch_readiness.py", "--scope-projects", "acme", "--merge-records", f"{target}=/dev/null", "--cluster-set", str(Path(tmp) / "scope-cluster-set.json")],
                cwd=d, env=env, capture_output=True, text=True,
            )
        manifest = json.loads(out.stdout)
        self.assertEqual([(e["name"], e["outcome"]) for e in manifest["clusters"]], [(target, "gate-failed")])

    def test_the_retrospective_hands_out_slices_from_the_image_layout(self):
        """The parent's first step, from the flat directory with no gcloud:
        one slice line per cluster, over an empty file store."""
        target = "acme/us-central1/c0"
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            store = Path(tmp) / "store"
            store.mkdir()
            env = {"PATH": "/nonexistent", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1", "HERMES_HOME": str(store), "UPGRADE_RETROSPECTIVE_HOME": str(store)}
            out = subprocess.run([sys.executable, "upgrade_retrospective.py", "--help"], cwd=d, env=env, check=True, capture_output=True, text=True)
            self.assertIn("--merge-reviews", out.stdout)
            out = subprocess.run(
                [sys.executable, "upgrade_retrospective.py", "--scope-projects", "acme", "--full", "--slices", target],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
        name, line = out.stdout.strip().split(" ", 1)
        self.assertEqual(name, target)
        self.assertTrue(line.startswith("UPGRADE_RETROSPECTIVE_SLICE "), line[:80])

    def test_the_retrospective_task_files_run_from_the_image_layout(self):
        """The canary's slices command on a worker that names its delegate
        task directory (#9058), from the flat
        directory: one private task file per cluster in the delegate task
        directory, carrying the slice, and its path printed."""
        target = "acme/us-central1/c0"
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            store = Path(tmp) / "store"
            store.mkdir()
            task_dir = Path(tmp) / "delegate-tasks"
            env = {"PATH": "/nonexistent", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1", "HERMES_HOME": str(store), "UPGRADE_RETROSPECTIVE_HOME": str(store), "A2A_DELEGATE_TASK_DIR": str(task_dir)}
            out = subprocess.run(
                [sys.executable, "upgrade_retrospective.py", "--scope-projects", "acme", "--full", "--slices", target],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
            lines = out.stdout.strip().splitlines()
            self.assertEqual(len(lines), 2, lines)
            name, path = lines[0].split(" ", 1)
            self.assertEqual(name, target)
            self.assertEqual(Path(path).parent, task_dir)
            self.assertIn("\nUPGRADE_RETROSPECTIVE_SLICE ", Path(path).read_text())
            self.assertTrue(lines[1].startswith("NEXT STEP:"), lines[1])

    def test_the_drift_vote_runs_from_the_image_layout(self):
        """A parent's vote over a child's record, from the flat directory,
        with no gcloud: the record made by the repository's own collector
        (the same file, so the same revision)."""
        scripts = REPO_ROOT / "agents/platform/skills/fleet-audit/scripts"
        sys.path.insert(0, str(scripts))
        try:
            import fleet_drift  # noqa: PLC0415
            import test_fleet_drift  # noqa: PLC0415
        finally:
            sys.path.pop(0)
        listing = json.dumps([test_fleet_drift.cluster("c0")])

        def run(argv, **kwargs):
            if "list" in argv and "clusters" in argv:
                return test_fleet_drift.run_of(0, listing)
            return test_fleet_drift.run_of(0)

        body, _ = fleet_drift.cluster_record("acme", "us-central1", "c0", run=run)
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            records = Path(tmp) / "results.txt"
            records.write_text("the child said:\n" + fleet_drift.seal_record(body) + "\n")
            env = {"PATH": "/nonexistent", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            out = subprocess.run(
                [sys.executable, "fleet_drift.py", "--vote-records", f"acme/us-central1/c0={records}"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
        manifest = json.loads(out.stdout)
        self.assertEqual([(e["name"], e["outcome"]) for e in manifest["clusters"]], [("acme/us-central1/c0", "collected")])

    def test_the_drift_vote_reads_a_verbatim_result_like_a_model_reply(self):
        """Upgrade order: a child on a worker that returns its record verbatim
        (verbatimresult.go: the record, the worker's note, then the model's
        reply with its copy of the record replaced) is voted on like one whose
        model returned the line. The parent's collector is the same either way,
        so pods of either version can roll first."""
        go = VERBATIM_GO.read_text()
        consts = {n: re.search(n + r'\s*=\s*"([^"]+)"', go).group(1) for n in ("verbatimNote", "verbatimDropped")}
        scripts = REPO_ROOT / "agents/platform/skills/fleet-audit/scripts"
        sys.path.insert(0, str(scripts))
        try:
            import fleet_drift  # noqa: PLC0415
            import test_fleet_drift  # noqa: PLC0415
        finally:
            sys.path.pop(0)
        listing = json.dumps([test_fleet_drift.cluster("c0")])

        def run(argv, **kwargs):
            if "list" in argv and "clusters" in argv:
                return test_fleet_drift.run_of(0, listing)
            return test_fleet_drift.run_of(0)

        body, _ = fleet_drift.cluster_record("acme", "us-central1", "c0", run=run)
        record = fleet_drift.seal_record(body)
        composed = record + "\n\n" + consts["verbatimNote"] + "\n\nDone.\n" + consts["verbatimDropped"]
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            records = Path(tmp) / "results.txt"
            records.write_text(composed)
            env = {"PATH": "/nonexistent", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            out = subprocess.run(
                [sys.executable, "fleet_drift.py", "--vote-records", f"acme/us-central1/c0={records}"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
        manifest = json.loads(out.stdout)
        self.assertEqual([(e["name"], e["outcome"]) for e in manifest["clusters"]], [("acme/us-central1/c0", "collected")])

    def _stockout_record(self):
        """One child's sealed record, made by the repository's own collector
        (the same file, so the same revision) over its tests' fleet."""
        scripts = REPO_ROOT / "agents/platform/skills/fleet-audit/scripts"
        sys.path.insert(0, str(scripts))
        try:
            import fleet_stockout  # noqa: PLC0415
            import test_fleet_stockout  # noqa: PLC0415
        finally:
            sys.path.pop(0)
        fleet = test_fleet_stockout.SplitFleet({"acme": [{"name": "c0", "location": "us-central1", "status": "RUNNING"}]})
        return fleet_stockout.seal_record(fleet.record("acme/us-central1/c0", project_reads=True))

    def _stockout_merge(self, result: str) -> dict:
        """The parent's merge over one child's result, from the flat
        directory, with no gcloud."""
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            records = Path(tmp) / "results.txt"
            records.write_text(result)
            env = {"PATH": "/nonexistent", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            out = subprocess.run([sys.executable, "fleet_stockout.py", "--help"], cwd=d, env=env, check=True, capture_output=True, text=True)
            self.assertIn("--merge-records", out.stdout)
            out = subprocess.run(
                [sys.executable, "fleet_stockout.py", "--merge-records", f"acme/us-central1/c0={records}"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
        return json.loads(out.stdout)

    def test_the_stockout_merge_runs_from_the_image_layout(self):
        """A parent's merge over a child's record, from the flat directory."""
        manifest = self._stockout_merge("the child said:\n" + self._stockout_record() + "\n")
        self.assertEqual(manifest["audit"], "stockout-prevention")
        entries = {e["name"]: e["outcome"] for e in manifest["clusters"]}
        self.assertEqual(entries["acme/us-central1/c0"], "collected")

    def test_the_stockout_merge_reads_a_verbatim_result_like_a_model_reply(self):
        """A child whose worker returns its record verbatim (verbatimresult.go)
        is merged like one whose model returned the line."""
        go = VERBATIM_GO.read_text()
        consts = {n: re.search(n + r'\s*=\s*"([^"]+)"', go).group(1) for n in ("verbatimNote", "verbatimDropped")}
        composed = self._stockout_record() + "\n\n" + consts["verbatimNote"] + "\n\nDone.\n" + consts["verbatimDropped"]
        manifest = self._stockout_merge(composed)
        entries = {e["name"]: e["outcome"] for e in manifest["clusters"]}
        self.assertEqual(entries["acme/us-central1/c0"], "collected")

    def test_the_waste_merge_runs_from_the_image_layout(self):
        """A parent's merge of a child's waste record, from the flat directory,
        with no gcloud: the record made by the repository's own collector (the
        same file, so the same revision), carrying its project's reads."""
        scripts = REPO_ROOT / "agents/platform/skills/fleet-audit/scripts"
        sys.path.insert(0, str(scripts))
        try:
            import fleet_waste  # noqa: PLC0415
        finally:
            sys.path.pop(0)
        listing = json.dumps([{"name": "c0", "location": "us-central1", "status": "RUNNING", "autopilot": {"enabled": False}}])

        def run(argv, **kwargs):
            if argv[:4] == ["gcloud", "container", "clusters", "list"]:
                return fleet_waste.Run(argv, 0, listing, "", 0.0)
            if argv[:3] == ["kubectl", "get", "--raw"]:
                return fleet_waste.Run(argv, 0, json.dumps({"metadata": {}, "items": []}), "", 0.0)
            if argv[:2] in (["gcloud", "compute"], ["gcloud", "artifacts"]) or argv[:3] == ["gcloud", "recommender", "recommendations"]:
                return fleet_waste.Run(argv, 0, "[]", "", 0.0)
            return fleet_waste.Run(argv, 0, "", "", 0.0)

        with tempfile.TemporaryDirectory() as tmp:
            kubeconfigs = Path(tmp) / "kubeconfigs"
            kubeconfigs.mkdir()
            original = fleet_waste.KUBECONFIG_DIR
            fleet_waste.KUBECONFIG_DIR = kubeconfigs
            try:
                body = fleet_waste.cluster_record("acme", "us-central1", "c0", run=run, project_reads=True)
            finally:
                fleet_waste.KUBECONFIG_DIR = original
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            records = Path(tmp) / "results.txt"
            records.write_text("the child said:\n" + fleet_waste.seal_record(body) + "\n")
            env = {"PATH": "/nonexistent", "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            out = subprocess.run(
                [sys.executable, "fleet_waste.py", "--merge-records", f"acme/us-central1/c0={records}", "--scope-projects", "acme"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
        manifest = json.loads(out.stdout)
        self.assertEqual(
            [(e["name"], e["outcome"]) for e in manifest["clusters"]],
            [("acme/us-central1/c0", "collected"), ("project/acme", "collected")],
        )

    def test_a_dry_run_finish_completes_from_one_directory(self):
        # A real finish on the --dry-run path, which reaches the lazy imports
        # an import or --help never does: a document from the platform tests'
        # own builder, so it's one finish accepts.
        sys.path.insert(0, str(REPO_ROOT / "agents/platform/skills/fleet-audit/scripts"))
        try:
            import test_audit_report  # noqa: PLC0415
        finally:
            sys.path.pop(0)
        document = test_audit_report.make_doc()
        with tempfile.TemporaryDirectory() as tmp:
            d = scripts_dir(tmp)
            for src in SOURCES:
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            findings = Path(tmp) / "findings.json"
            findings.write_text(json.dumps(document))
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1",
                   "FLEET_AUDIT_SCRATCH_DIR": str(Path(tmp) / "scratch"), "FLEET_AUDIT_REPORTS_DIR": str(Path(tmp) / "reports")}
            run = subprocess.run(
                [sys.executable, "audit_report.py", "finish", "--audit", test_audit_report.AUDIT,
                 "--findings-file", str(findings), "--no-collector-manifest", "test", "--dry-run"],
                cwd=d, env=env, capture_output=True, text=True,
            )
            self.assertNotIn("ModuleNotFoundError", run.stderr)
            self.assertEqual(run.returncode, 0, run.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
