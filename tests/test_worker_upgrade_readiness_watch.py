"""The worker image's copy of the upgrade-readiness watch (#5622): the script,
its closure flat beside it, and the report script beside the readiness modules,
held to a2a/Dockerfile.worker; run from that layout, it imports, answers
--help, and grades a version table in script mode."""

from __future__ import annotations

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
HELPERS = "/opt/kube-agents/scripts/helpers/"
SKILL = "/opt/kube-agents/fleet-upgrade-verification/scripts/"
SCRIPT = "agents/platform/scripts/upgrade_readiness_watch.py"
SCRIPT_DEST = HELPERS + "upgrade_readiness_watch.py"
MODULES = (
    "agents/platform/scripts/cron_schedule.py",
    "agents/platform/scripts/fleet_scope_args.py",
    "agents/platform/scripts/fleet_scope_targets.py",
    "agents/platform/scripts/sandbox_exec.py",
    "agents/platform/scripts/script_log.py",
    "agents/platform/scripts/collector_run.py",
)
# What sa_role_watch's copy already puts in the same directory, which this script imports too.
SHARED = (
    "agents/platform/skills/fleet-audit/scripts/report_status.py",
    "agents/platform/scripts/credential_proxy_client.py",
    "agents/platform/scripts/gitops_workspace.py",
    "agents/platform/scripts/repo_ref.py",
)
REPORT = "agents/platform/skills/fleet-upgrade-verification/scripts/fleet_upgrade_report.py"
SKILL_SOURCE = REPO_ROOT / "agents" / "platform" / "skills" / "fleet-upgrade-verification" / "scripts"
POLICY = REPO_ROOT / "charts" / "kube-agents" / "templates" / "helpers-script-paths-admission-policy.yaml"
HELPERS_TPL = REPO_ROOT / "charts" / "kube-agents" / "templates" / "_helpers.tpl"
PROFILES = REPO_ROOT / "charts" / "kube-agents" / "templates" / "profiles.yaml"
SOURCE_SHEBANG = "#!/usr/bin/env python3"
IMAGE_SHEBANG = "#!/usr/bin/python3 -sE"


def copies(dockerfile: str) -> list[list[str]]:
    joined = re.sub(r"\\\n\s*", " ", dockerfile)
    return [line.split() for line in joined.splitlines() if line.split()[:1] == ["COPY"]]


def image_layout(tmp: str) -> tuple[Path, Path]:
    """The two image directories under ``tmp``, filled as the Dockerfile fills them."""
    helpers = Path(tmp) / HELPERS.strip("/")
    skill = Path(tmp) / SKILL.strip("/")
    helpers.mkdir(parents=True)
    skill.mkdir(parents=True)
    source = (REPO_ROOT / SCRIPT).read_text()
    (helpers / "upgrade_readiness_watch.py").write_text(f"#!{sys.executable} -sE" + source[len(SOURCE_SHEBANG):])
    (helpers / "upgrade_readiness_watch.py").chmod(0o755)
    for module in MODULES + SHARED:
        shutil.copy(REPO_ROOT / module, helpers)
    for name in ("fleet_upgrade_report.py", "upgrade_readiness.py", "upgrade_shape_tables.py", "known_issues.json", "removed_apis.json"):
        shutil.copy(SKILL_SOURCE / name, skill)
    shutil.copytree(SKILL_SOURCE / "readiness_rules", skill / "readiness_rules", ignore=shutil.ignore_patterns("test_*", "__pycache__"))
    return helpers, skill


class WorkerUpgradeReadinessWatchTest(unittest.TestCase):
    def test_the_copies_name_exactly_the_script_its_closure_and_the_report(self):
        found = copies(WORKER_DOCKERFILE.read_text())
        self.assertEqual([["COPY", "--chmod=0755", SCRIPT, SCRIPT_DEST]], [c for c in found if c[-1] == SCRIPT_DEST])
        closure = [c for c in found if c[-1] == HELPERS and set(MODULES) & set(c[1:-1])]
        self.assertEqual(1, len(closure))
        self.assertEqual(["--chmod=0644"], [w for w in closure[0][1:-1] if w.startswith("--")])
        self.assertEqual(sorted(MODULES), sorted(w for w in closure[0][1:-1] if not w.startswith("--")))
        shared = [c for c in found if c[-1] == HELPERS and set(SHARED) <= set(c[1:-1])]
        self.assertEqual(1, len(shared), "the shared modules the script also imports are copied")
        self.assertEqual([["COPY", "--chmod=0644", REPORT, SKILL]], [c for c in found if REPORT in c])

    def test_the_image_names_the_interpreter_by_absolute_path(self):
        joined = re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text())
        self.assertIn(f"sed -i '1s|^{SOURCE_SHEBANG}$|{IMAGE_SHEBANG}|' upgrade_readiness_watch.py", joined)
        self.assertIn(f"test \"$(head -n 1 upgrade_readiness_watch.py)\" = '{IMAGE_SHEBANG}'", joined)
        self.assertTrue((REPO_ROOT / SCRIPT).read_text().startswith(SOURCE_SHEBANG + "\n"))

    def test_the_path_is_the_profiles_and_the_policys(self):
        # The path is written once, in kube-agents.helpersScriptPaths; the policy's pins and
        # the profile's entry both render from it (the render itself is checked in
        # test_chart_helpers_script_paths_policy.py).
        m = re.search(r'define "kube-agents\.helpersScriptPaths" -\}\}\n(\{.*\})\n', HELPERS_TPL.read_text())
        self.assertTrue(m)
        self.assertEqual(SCRIPT_DEST, json.loads(m.group(1))["upgrade-readiness-watch"])
        self.assertIn('include "kube-agents.helpersScriptPaths"', POLICY.read_text())
        self.assertRegex(PROFILES.read_text(), r'- name: upgrade-readiness-watch\n\s+path: \{\{ index \(include "kube-agents\.helpersScriptPaths" \. \| fromJson\) "upgrade-readiness-watch" \}\}\n')

    def test_the_layout_imports_answers_help_and_grades_in_script_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            helpers, skill = image_layout(tmp)
            env = {"PATH": "/usr/bin:/bin", "UPGRADE_READINESS_SKILL_SCRIPTS": str(skill), "PYTHONDONTWRITEBYTECODE": "1"}
            run = subprocess.run([str(helpers / "upgrade_readiness_watch.py"), "--help"], cwd=helpers, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertIn("--dry-run", run.stdout)
            cluster = {"name": "c1", "location": "us-east4", "status": "RUNNING", "currentMasterVersion": "1.30.5-gke.200",
                       "releaseChannel": {"channel": "REGULAR"}, "nodePools": [{"name": "np", "version": "1.30.5-gke.200", "status": "RUNNING"}]}
            config = {"channels": [{"channel": "REGULAR", "defaultVersion": "1.31.1-gke.100", "validVersions": ["1.31.1-gke.100"]}]}
            program = (
                "import sys, json; sys.path[:0] = ['.']\n"
                "import upgrade_readiness_watch as w\n"
                "class B:\n"
                f"    def versions(self, p): return {{'project': p, 'clusters': [{json.dumps(cluster)}], 'locations': {{'us-east4': {json.dumps(config)}}}}}\n"
                "e = w.run_report_from_routes(['proj-a'], B())\n"
                "print(json.dumps([(m['cluster'], m['target_version']) for m in e['report']['members']]))\n"
                f"assert w.report_module().__file__.startswith({json.dumps(str(skill))})\n"
            )
            run = subprocess.run([sys.executable, "-sE", "-c", program], cwd=helpers, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertEqual([["c1", "1.31.1-gke.100"]], json.loads(run.stdout.strip().splitlines()[-1]))


if __name__ == "__main__":
    unittest.main()
