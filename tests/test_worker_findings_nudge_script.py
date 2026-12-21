"""The findings nudge in the worker image (#5622).

a2a/Dockerfile.worker copies agents/platform/scripts/findings_nudge.py and the
modules it imports into /opt/kube-agents/scripts/findings-nudge, flat, so the
script's own directory is where Python finds them. This holds the COPY to
exactly the script's import closure, and runs the script from one directory
holding only that copy, in script mode, without building the image.
"""

import ast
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
SCRIPTS = REPO_ROOT / "agents" / "platform" / "scripts"
DEST = "/opt/kube-agents/scripts/findings-nudge/"
SCRIPT = "findings_nudge"


# An import inside a function that the copy leaves out on purpose, by
# (importer, module), with why the nudge never reaches it. Every other import
# of a module under SCRIPTS, inside a function or not, is in the closure: a
# lazy import whose module is missing can fall back quietly, as
# slack_audit_report's install GitHub host did to github.com without
# gitops_workspace.
NOT_COPIED = {
    # record_kubectl_write_attempt: the kubectl wrapper's, and the nudge runs no kubectl.
    ("credential_proxy_client", "command_policy"),
    # _pinned_base: a repository's pinned base, for the GitOps refresh; github_host reads none.
    ("gitops_workspace", "vcs_client"),
    # The local checkout's repository, for the GitOps workspace; github_host reads none.
    ("gitops_workspace", "github_token_refresh"),
}


def imports(name: str, local: set[str]) -> set[str]:
    """The modules under SCRIPTS that `name` imports anywhere in its source."""
    found: set[str] = set()
    for node in ast.walk(ast.parse((SCRIPTS / f"{name}.py").read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
    return found & local


def closure(start: str) -> set[str]:
    """The modules under SCRIPTS that `start` imports, transitively, wherever
    the import is, less the NOT_COPIED ones."""
    local = {p.stem for p in SCRIPTS.glob("*.py")}
    seen: set[str] = set()
    todo = [start]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo += [module for module in imports(name, local) if (name, module) not in NOT_COPIED]
    return seen


def copies(dockerfile: str) -> dict[str, str]:
    """Each source the COPYs into DEST name, with its --chmod."""
    joined = re.sub(r"\\\n\s*", " ", dockerfile)
    found = {}
    for line in joined.splitlines():
        words = line.split()
        if words[:1] == ["COPY"] and words[-1] == DEST:
            mode = next((w.split("=", 1)[1] for w in words[1:-1] if w.startswith("--chmod=")), "")
            found.update({w: mode for w in words[1:-1] if not w.startswith("--")})
    return found


def copy_sources(dockerfile: str) -> list[str]:
    """The sources the COPYs into DEST name."""
    return list(copies(dockerfile))


def go_string_const(path: Path, name: str) -> str:
    m = re.search(r"^const " + re.escape(name) + r'\s*=\s*"([^"]+)"', path.read_text(), re.M)
    if not m:
        raise AssertionError(f"no const {name} in {path}")
    return m.group(1)


# Drives main() in script mode with the queue stubbed: the import is from the
# copy's directory alone, and nothing reaches a network.
RUN_STUBBED = """
import json, sys
from datetime import datetime, timezone
sys.path[:0] = ['.']
import findings_nudge as nudge

def fake_read(endpoint, route, query=None):
    assert endpoint == "http://broker.invalid", endpoint
    if route == "/v1/findings/ranked" and not query:
        return {"findings": json.loads(sys.argv[1])}
    if route == "/v1/findings/additions" and list(query or {}) == ["day"]:
        return {"critical": 0, "noncritical": 0}
    if route == "/v1/findings/publication/backlog" and not query:
        return {"target_ref": ""}
    raise AssertionError(route)

def no_session_kv(*args, **kwargs):
    raise AssertionError("a script run reached the Session KV server")

nudge.broker.findings_read = fake_read
nudge._request = no_session_kv
hour = int(sys.argv[2])
sys.exit(nudge.main([], clock=lambda: datetime(2026, 10, 6, hour, tzinfo=timezone.utc)))
"""


# One queued critical finding, as the queue's ranked read returns it.
ROW = json.dumps([{
    "id": "fnd_0001", "check_slug": "probes-readiness", "severity": "critical", "rank_score": 288,
    "rubric": {"B": 8, "L": 6, "detect": 3, "recover": 3, "C": 1.0}, "project": "", "cluster": "prod",
    "namespace": "payments", "object": "api", "title": "no readinessProbe on api",
    "recommendation": {"action": "add a readinessProbe", "rationale": "traffic", "risk": "5xx"},
    "state": "queued", "first_shown_at": None, "provider_managed": False, "actionable": True,
}])


class WorkerFindingsNudgeScriptTest(unittest.TestCase):
    def test_the_copy_names_exactly_the_closure(self):
        want = sorted(f"agents/platform/scripts/{m}.py" for m in closure(SCRIPT))
        self.assertEqual(sorted(copy_sources(WORKER_DOCKERFILE.read_text())), want)

    def test_the_install_github_host_module_is_in_the_copy(self):
        # slack_audit_report imports it inside _github_host; without it the
        # nudge would read every ledger link as github.com's.
        self.assertIn("agents/platform/scripts/gitops_workspace.py", copy_sources(WORKER_DOCKERFILE.read_text()))
        self.assertIn("gitops_workspace", imports("slack_audit_report", {"gitops_workspace"}))

    def test_every_left_out_import_is_still_one(self):
        # A NOT_COPIED entry whose import is gone says nothing; drop it.
        local = {p.stem for p in SCRIPTS.glob("*.py")}
        for importer, module in NOT_COPIED:
            self.assertIn(module, imports(importer, local), (importer, module))

    def test_only_the_entry_is_executable(self):
        # Script mode runs the entry by its path (a2a/worker-adapter/script.go),
        # which refuses a group- or world-writable file.
        modes = copies(WORKER_DOCKERFILE.read_text())
        entry = f"agents/platform/scripts/{SCRIPT}.py"
        self.assertEqual(modes.pop(entry), "0755")
        self.assertEqual(set(modes.values()), {"0644"})
        self.assertTrue((REPO_ROOT / entry).read_text().startswith("#!/usr/bin/env python3\n"))

    def test_the_directory_is_under_the_helper_script_root(self):
        for path, name in (
            (REPO_ROOT / "a2a" / "lib" / "dispatch.go", "ScriptRoot"),
            (REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "agentprofile_types.go", "AgentProfileScriptRoot"),
        ):
            root = go_string_const(path, name)
            self.assertTrue(DEST.startswith(root), f"{DEST} is not under {name} = {root!r}")

    def test_the_directory_exists_before_the_moded_copy(self):
        lines = [line.strip() for line in re.sub(r"\\\n\s*", " ", WORKER_DOCKERFILE.read_text()).splitlines()]
        copy_at = min(i for i, line in enumerate(lines) if line.split()[:1] == ["COPY"] and line.split()[-1] == DEST)
        self.assertIn("RUN mkdir -p " + DEST.rstrip("/"), lines[:copy_at])

    def run_copy(self, env_extra: dict, rows: str, hour: int) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / DEST.strip("/")
            d.mkdir(parents=True)
            for src in copy_sources(WORKER_DOCKERFILE.read_text()):
                shutil.copy(REPO_ROOT / src, d / Path(src).name)
            home = Path(tmp) / "home"
            home.mkdir()
            # The script runner's environment is PATH, HOME, the broker's
            # variables and the KA_PARAM_ parameters. HERMES_HOME is added
            # here to give the state file a scratch home: a profile pod has no
            # state home for it yet, and the queue is stubbed for the same
            # reason (neither is reachable from one today).
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(home),
                "HERMES_HOME": str(home),
                "PYTHONDONTWRITEBYTECODE": "1",
                "CREDENTIAL_PROXY_TASK_TOKEN_FILE": str(Path(tmp) / "token"),
                "CREDENTIAL_PROXY_URL": "http://broker.invalid",
                **env_extra,
            }
            done = subprocess.run(
                [sys.executable, "-I", "-c", RUN_STUBBED, rows, str(hour)],
                cwd=d, env=env, capture_output=True, text=True, timeout=60,
            )
            done.home_files = sorted(p.name for p in home.iterdir())
            return done

    def test_a_quiet_script_run_from_the_copy_prints_the_silent_marker(self):
        done = self.run_copy({"KA_PARAM_DRY_RUN": "true"}, ROW, 11)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "[SILENT]\n")

    def test_a_script_run_that_is_not_a_dry_run_fails_before_it_reads(self):
        # The broker has no write route to the queue (#6669): a live run would
        # post, mark nothing surfaced, and post the same findings next hour.
        done = self.run_copy({}, ROW, 12)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(done.stdout, "")
        self.assertIn("no write route to the findings queue", done.stderr)
        self.assertEqual(done.home_files, [])

    def test_a_script_run_without_the_broker_address_fails(self):
        done = self.run_copy({"KA_PARAM_DRY_RUN": "true", "CREDENTIAL_PROXY_URL": ""}, ROW, 12)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(done.stdout, "")
        self.assertIn("CREDENTIAL_PROXY_URL is unset", done.stderr)

    def test_a_dry_run_from_the_copy_writes_nothing(self):
        done = self.run_copy({"KA_PARAM_DRY_RUN": "true"}, ROW, 12)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "[SILENT]\n")
        self.assertIn("dry run: would add 1,", done.stderr)
        # Nothing written to the state home the run read from.
        self.assertEqual(done.home_files, [])


if __name__ == "__main__":
    unittest.main()
