"""Unit tests for vnext optional AgentProfile scaffolding and Helm templating."""

from __future__ import annotations

import os
import re
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

_HERE = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_ENTRYPOINT = _REPO_ROOT / "deploy" / "shared" / "docker-entrypoint.sh"
_PROJECT_PLANNER_PERSONA = (
    _REPO_ROOT / "agents" / "project-planner" / "persona" / "persona.yaml"
)
_A2A_PAYLOAD_GO = _REPO_ROOT / "a2a" / "lib" / "payload.go"
_DELEGATE_TARGET_DESCRIPTION_MAX_RE = re.compile(
    r"^\s*DelegateTargetDescriptionMax\s*=\s*(\d+)\b",
    re.MULTILINE,
)

sys.path.insert(0, str(_HERE))
from _lift_shell import lift_constant, lift_function  # noqa: E402


def _delegate_target_description_max() -> int:
    text = _A2A_PAYLOAD_GO.read_text(encoding="utf-8")
    match = _DELEGATE_TARGET_DESCRIPTION_MAX_RE.search(text)
    if match is None:
        raise AssertionError(
            f"DelegateTargetDescriptionMax not found in {_A2A_PAYLOAD_GO}"
        )
    return int(match.group(1))


class EntrypointOptionalProfilesTest(unittest.TestCase):
    def _run_reconcile(
        self,
        target_dir: pathlib.Path,
        install_dir: pathlib.Path,
        tse_template_dir: pathlib.Path,
        enabled_profiles: str,
        *,
        cwd: pathlib.Path | None = None,
    ) -> subprocess.CompletedProcess:
        entrypoint_text = _ENTRYPOINT.read_text(encoding="utf-8")
        plugins_dir = _REPO_ROOT / "agents" / "chat" / "defaults" / "plugins"
        lifted_reconcile = lift_function(
            "reconcile_optional_profiles", entrypoint_text, _ENTRYPOINT
        )
        script = (
            "set -e\n"
            f'readonly TSE_TEMPLATE="{tse_template_dir}"\n'
            f'readonly DEFAULTS_PLUGINS_DIR="{plugins_dir}"\n'
            + lift_constant("OPTIONAL_PROFILE_STAMP", entrypoint_text, _ENTRYPOINT)
            + lift_constant("DELETED_PROFILES_DIR", entrypoint_text, _ENTRYPOINT)
            + lift_constant("OPTIONAL_SYNC_ITEMS", entrypoint_text, _ENTRYPOINT)
            + lift_function("sync_profile_skills", entrypoint_text, _ENTRYPOINT)
            + "\n"
            + lifted_reconcile
            + "\nreconcile_optional_profiles\n"
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "TARGET_DIR": str(target_dir),
            "INSTALL_DIR": str(install_dir),
            "HERMES_BIN": str(install_dir / ".venv" / "bin" / "hermes"),
            "SCAFFOLD": str(
                _REPO_ROOT / "agents" / "platform" / "scripts" / "profile_scaffold.py"
            ),
            "KUBE_AGENTS_ENABLED_PROFILES": enabled_profiles,
        }
        return subprocess.run(
            ["sh", "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(cwd) if cwd else None,
            timeout=60,
        )

    def _setup_fixture(self, root: pathlib.Path):
        target_dir = root / "data"
        (target_dir / "scripts").mkdir(parents=True)
        (target_dir / "profiles" / "platform").mkdir(parents=True)
        (target_dir / "profiles" / "platform" / "SOUL.md").write_text(
            "platform\n", encoding="utf-8"
        )

        install_dir = root / "install"
        venv_bin = install_dir / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        py_wrapper = venv_bin / "python3"
        py_wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8"
        )
        py_wrapper.chmod(0o755)
        hermes_stub = venv_bin / "hermes"
        hermes_stub.write_text(
            '#!/bin/sh\nmkdir -p "$HERMES_HOME/profiles/$3"\nprintf "name: %s\\n" "$3" > "$HERMES_HOME/profiles/$3/profile.yaml"\n',
            encoding="utf-8",
        )
        hermes_stub.chmod(0o755)

        tse_tpl = root / "opt" / "tse-template"
        shutil.copytree(_REPO_ROOT / "agents" / "tse", tse_tpl)
        return target_dir, install_dir, tse_tpl, hermes_stub

    def test_enable_disable_and_restore_optional_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target_dir, install_dir, tse_tpl, _ = self._setup_fixture(root)

            # 1. Enable built-in `tse` while passing unsupported `chat` and `auditor` names.
            proc = self._run_reconcile(
                target_dir,
                install_dir,
                tse_tpl,
                "tse,chat,auditor",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("ignoring unsupported or reserved optional profile name 'chat'", proc.stderr)
            self.assertFalse((target_dir / "profiles" / "chat").exists())
            self.assertTrue((target_dir / "profiles" / "tse" / "profile.yaml").is_file())
            self.assertTrue((target_dir / "profiles" / "tse" / ".optional-profile").is_file())
            self.assertTrue(
                (
                    target_dir
                    / "profiles"
                    / "tse"
                    / "skills"
                    / "support-escalation-bundle"
                    / "SKILL.md"
                ).is_file()
            )
            self.assertTrue((target_dir / "profiles" / "tse" / "scripts").is_symlink())

            # Write a session artifact inside `tse` to verify archive/restore preserves state.
            sessions_dir = target_dir / "profiles" / "tse" / "sessions"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            marker = sessions_dir / "session-1.json"
            marker.write_text('{"id": "session-1"}\n', encoding="utf-8")

            # 2. Disable `tse`.
            proc = self._run_reconcile(target_dir, install_dir, tse_tpl, "")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((target_dir / "profiles" / "tse").exists())
            self.assertTrue(
                (target_dir / "profiles" / ".deleted" / "tse" / "sessions" / "session-1.json").is_file()
            )
            # `platform` (non-optional) remains intact.
            self.assertTrue((target_dir / "profiles" / "platform" / "SOUL.md").is_file())

            # 3. Re-enable `tse` -> restored from `.deleted/tse` with session state intact.
            proc = self._run_reconcile(target_dir, install_dir, tse_tpl, "tse")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(
                (target_dir / "profiles" / "tse" / "sessions" / "session-1.json").is_file()
            )

    def test_coexisting_live_and_archived_profile_preserves_prior_archive_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target_dir, install_dir, tse_tpl, _ = self._setup_fixture(root)

            # 1. Enable `tse`, write session-old, and disable so `.deleted/tse` holds session-old.
            proc = self._run_reconcile(target_dir, install_dir, tse_tpl, "tse")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            old_sessions = target_dir / "profiles" / "tse" / "sessions"
            old_sessions.mkdir(parents=True, exist_ok=True)
            (old_sessions / "session-old.json").write_text('{"id": "old"}\n', encoding="utf-8")

            proc_dis1 = self._run_reconcile(target_dir, install_dir, tse_tpl, "")
            self.assertEqual(proc_dis1.returncode, 0, proc_dis1.stderr)
            self.assertTrue(
                (target_dir / "profiles" / ".deleted" / "tse" / "sessions" / "session-old.json").is_file()
            )

            # 2. Simulate an operator recreating `profiles/tse` beside the existing `.deleted/tse` archive.
            live_tse = target_dir / "profiles" / "tse"
            (live_tse / "sessions").mkdir(parents=True, exist_ok=True)
            (live_tse / "profile.yaml").write_text("name: tse\n", encoding="utf-8")
            (live_tse / ".optional-profile").write_text("", encoding="utf-8")
            (live_tse / "sessions" / "session-new.json").write_text('{"id": "new"}\n', encoding="utf-8")

            # 3. Disable `tse` while both `profiles/tse` and `profiles/.deleted/tse` exist:
            # prior `.deleted/tse` must be rotated to `.deleted/tse-*` (never `rm -rf`'d),
            # and `profiles/tse` moves to `.deleted/tse`.
            proc_dis2 = self._run_reconcile(target_dir, install_dir, tse_tpl, "")
            self.assertEqual(proc_dis2.returncode, 0, proc_dis2.stderr)
            self.assertFalse(live_tse.exists())
            self.assertTrue(
                (target_dir / "profiles" / ".deleted" / "tse" / "sessions" / "session-new.json").is_file()
            )
            rotated = list((target_dir / "profiles" / ".deleted").glob("tse-*"))
            self.assertEqual(len(rotated), 1, f"expected 1 rotated archive, got {rotated}")
            self.assertTrue((rotated[0] / "sessions" / "session-old.json").is_file())

    def test_failed_first_scaffold_leaves_clean_home_for_next_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target_dir, install_dir, tse_tpl, hermes_stub = self._setup_fixture(root)

            # Simulate `hermes profile create` failing on first boot.
            hermes_stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            proc = self._run_reconcile(target_dir, install_dir, tse_tpl, "tse")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("has no profile.yaml after scaffold; skipping sync", proc.stderr)
            self.assertFalse((target_dir / "profiles" / "tse" / ".optional-profile").exists())
            self.assertFalse((target_dir / "profiles" / "tse" / "SOUL.md").exists())
            self.assertFalse((target_dir / "profiles" / "tse" / "scripts").exists())

            # Restore working `hermes` stub on next boot -> cleanly registers profile.yaml!
            hermes_stub.write_text(
                '#!/bin/sh\nmkdir -p "$HERMES_HOME/profiles/$3"\nprintf "name: %s\\n" "$3" > "$HERMES_HOME/profiles/$3/profile.yaml"\n',
                encoding="utf-8",
            )
            proc2 = self._run_reconcile(target_dir, install_dir, tse_tpl, "tse")
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertTrue((target_dir / "profiles" / "tse" / "profile.yaml").is_file())
            self.assertTrue((target_dir / "profiles" / "tse" / "SOUL.md").is_file())

    def test_glob_metacharacters_do_not_expand(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target_dir, install_dir, tse_tpl, _ = self._setup_fixture(root)
            cwd_dir = root / "cwd"
            cwd_dir.mkdir()
            (cwd_dir / "tse").write_text("decoy\n", encoding="utf-8")
            (cwd_dir / "other-file").write_text("decoy\n", encoding="utf-8")

            # Glob `*` in cwd containing a file named `tse` must NOT expand to `tse`!
            proc = self._run_reconcile(
                target_dir, install_dir, tse_tpl, "*,tse?,[a-z]*", cwd=cwd_dir
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((target_dir / "profiles" / "tse").exists())
            self.assertIn("ignoring unsupported or reserved optional profile name '*'", proc.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root ignores the mode bits this test relies on")
    def test_readonly_stamp_and_archive_do_not_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target_dir, install_dir, tse_tpl, _ = self._setup_fixture(root)

            # 1. Pre-registered `profiles/tse/profile.yaml` inside a 0o500 directory without `.optional-profile`:
            # `touch` must not kill `/bin/sh` (`dash`) under `set -e`.
            tse_home = target_dir / "profiles" / "tse"
            tse_home.mkdir(parents=True)
            (tse_home / "profile.yaml").write_text("name: tse\n", encoding="utf-8")
            tse_home.chmod(0o500)
            try:
                proc_stamp = self._run_reconcile(target_dir, install_dir, tse_tpl, "tse")
                self.assertEqual(proc_stamp.returncode, 0, proc_stamp.stderr)
            finally:
                tse_home.chmod(0o755)

            # 2. Enable `tse`, then make `profiles` read-only and disable `tse`: must warn and exit 0 under `set -e`.
            proc_en = self._run_reconcile(target_dir, install_dir, tse_tpl, "tse")
            self.assertEqual(proc_en.returncode, 0, proc_en.stderr)
            profiles_dir = target_dir / "profiles"
            profiles_dir.chmod(0o500)
            try:
                proc_ro = self._run_reconcile(target_dir, install_dir, tse_tpl, "")
                self.assertEqual(proc_ro.returncode, 0, proc_ro.stderr)
                self.assertIn("WARN:", proc_ro.stderr)
            finally:
                profiles_dir.chmod(0o755)


class HelmProfilesTemplatingTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_profiles_disabled_by_default(self):
        cmd = [
            "helm",
            "template",
            "test-release",
            str(_CHART),
            "--set",
            "platformAgent.harness.clusterName=ci-cluster",
            "--set",
            "platformAgent.harness.location=us-central1",
            "--set",
            "platformAgent.harness.projectId=ci-project",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        self.assertNotIn("kind: AgentProfile", proc.stdout)
        self.assertIn('resources: ["platformagents", "agentprofiles"]', proc.stdout)
        self.assertIn("kubectl delete agentprofile --all", proc.stdout)
        self.assertIn("--timeout=30s", proc.stdout)
        self.assertIn("--timeout=120s", proc.stdout)
        self.assertLess(
            proc.stdout.index("kubectl delete agentprofile --all"),
            proc.stdout.index("kubectl delete platformagent"),
        )

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_tse_profile_enabled_and_mirrored(self):
        cmd = [
            "helm",
            "template",
            "test-release",
            str(_CHART),
            "--set",
            "platformAgent.harness.clusterName=ci-cluster",
            "--set",
            "platformAgent.harness.location=us-central1",
            "--set",
            "platformAgent.harness.projectId=ci-project",
            "--set",
            "profiles.tse.enabled=true",
            "--set",
            "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror",
            "--set",
            "platformAgent.deployment.image.tag=v2026.10.20",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        self.assertIn("kind: AgentProfile", proc.stdout)
        self.assertIn('name: "tse"', proc.stdout)
        self.assertIn(
            'image: "us-docker.pkg.dev/my-proj/my-mirror/persona-tse:v2026.10.20"',
            proc.stdout,
        )
        self.assertIn(
            'image: "us-docker.pkg.dev/my-proj/my-mirror/a2a-worker:v2026.10.20"',
            proc.stdout,
        )
        # A specialist: a tse task for a pinned cluster stays tse (#5435).
        tse = [d for d in yaml.safe_load_all(proc.stdout)
               if d and d.get("kind") == "AgentProfile" and d["metadata"]["name"] == "tse"]
        self.assertEqual(len(tse), 1)
        self.assertNotIn("yieldToPinned", tse[0]["spec"])
        self.assertIn('resources: ["platformagents", "agentprofiles"]', proc.stdout)
        self.assertIn("kubectl delete agentprofile --all", proc.stdout)
        self.assertIn("--timeout=30s", proc.stdout)
        self.assertIn("--timeout=120s", proc.stdout)
        self.assertLess(
            proc.stdout.index("kubectl delete agentprofile --all"),
            proc.stdout.index("kubectl delete platformagent"),
        )

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_tse_profile_not_rendered_when_platform_agent_disabled(self):
        cmd = [
            "helm",
            "template",
            "test-release",
            str(_CHART),
            "--set",
            "platformAgent.enabled=false",
            "--set",
            "profiles.tse.enabled=true",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        self.assertNotIn("kind: AgentProfile", proc.stdout)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_tse_profile_preserves_zero_max_turns_and_ttl(self):
        cmd = [
            "helm",
            "template",
            "test-release",
            str(_CHART),
            "--set",
            "platformAgent.harness.clusterName=ci-cluster",
            "--set",
            "platformAgent.harness.location=us-central1",
            "--set",
            "platformAgent.harness.projectId=ci-project",
            "--set",
            "profiles.tse.enabled=true",
            "--set",
            "profiles.tse.harness.image.tag=2026",
            "--set",
            "profiles.tse.harness.maxTurns=0",
            "--set",
            "profiles.tse.lifecycle.ttlSecondsAfterFinished=0",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        self.assertIn("maxTurns: 0", proc.stdout)
        self.assertIn("ttlSecondsAfterFinished: 0", proc.stdout)
        self.assertIn("a2a-worker:2026", proc.stdout)
        self.assertNotIn("%!s(", proc.stdout)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_tse_parameters_are_the_personas(self):
        # As for the cluster profile: the chart's fixed list is the persona's
        # own, in its order, and without it the gateway refuses a task that
        # names a cluster for tse.
        persona = yaml.safe_load(_TSE_PERSONA.read_text(encoding="utf-8"))
        want = [(p["name"], bool(p.get("required", False))) for p in persona["parameters"]]
        self.assertTrue(want, "the tse persona declares no parameters")
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, "--set", "profiles.tse.enabled=true"],
            capture_output=True, text=True, check=True,
        )
        found = [
            doc
            for doc in yaml.safe_load_all(proc.stdout)
            if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "tse"
        ]
        self.assertEqual(len(found), 1, "expected exactly one AgentProfile/tse")
        got = [(p["name"], bool(p.get("required", False))) for p in found[0]["spec"]["parameters"]]
        self.assertEqual(got, want)


_CLUSTER_PERSONA = _REPO_ROOT / "agents" / "cluster" / "persona" / "persona.yaml"
_TSE_PERSONA = _REPO_ROOT / "agents" / "tse" / "persona" / "persona.yaml"
_CHART_CLUSTER_SETS = [
    "--set",
    "platformAgent.harness.clusterName=ci-cluster",
    "--set",
    "platformAgent.harness.location=us-central1",
    "--set",
    "platformAgent.harness.projectId=ci-project",
]


class HelmClusterProfileTest(unittest.TestCase):
    """The generic cluster agent's AgentProfile (#3658)."""

    def _render(self, *extra: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        return subprocess.run(cmd, capture_output=True, text=True, check=check)

    def _cluster_profile(self, stdout: str) -> dict:
        found = [
            doc
            for doc in yaml.safe_load_all(stdout)
            if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "cluster"
        ]
        self.assertEqual(len(found), 1, "expected exactly one AgentProfile/cluster")
        return found[0]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_by_default(self):
        proc = self._render()
        self.assertNotIn('name: "cluster"', proc.stdout)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_when_platform_agent_disabled(self):
        proc = subprocess.run(
            [
                "helm", "template", "test-release", str(_CHART),
                "--set", "platformAgent.enabled=false",
                "--set", "profiles.cluster.enabled=true",
            ],
            capture_output=True, text=True, check=True,
        )
        self.assertNotIn("kind: AgentProfile", proc.stdout)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_enabled_renders_the_persona_image_mirrored(self):
        proc = self._render(
            "--set", "profiles.cluster.enabled=true",
            "--set", "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror",
            "--set", "platformAgent.deployment.image.tag=v2026.11.02",
        )
        spec = self._cluster_profile(proc.stdout)["spec"]
        self.assertEqual(
            spec["persona"]["image"],
            "us-docker.pkg.dev/my-proj/my-mirror/persona-cluster:v2026.11.02",
        )
        self.assertEqual(
            spec["harness"]["image"],
            "us-docker.pkg.dev/my-proj/my-mirror/a2a-worker:v2026.11.02",
        )
        self.assertEqual(spec["allowedTiers"], ["read"])
        self.assertNotIn("clusterRef", spec)
        self.assertNotIn("bus", spec)
        # Its pinned profiles are its per-cluster variants, so they take its tasks.
        self.assertIs(spec["yieldToPinned"], True)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_parameters_are_the_personas(self):
        # Nothing compares the CR's parameters with the persona's at run time,
        # so this holds the chart's fixed list to the persona's own, in its
        # order.
        persona = yaml.safe_load(_CLUSTER_PERSONA.read_text(encoding="utf-8"))
        want = [(p["name"], bool(p.get("required", False))) for p in persona["parameters"]]
        self.assertTrue(want, "the cluster persona declares no parameters")
        spec = self._cluster_profile(self._render("--set", "profiles.cluster.enabled=true").stdout)["spec"]
        got = [(p["name"], bool(p.get("required", False))) for p in spec["parameters"]]
        self.assertEqual(got, want)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_schema_refuses_an_unknown_tier(self):
        proc = self._render(
            "--set", "profiles.cluster.enabled=true",
            "--set", "profiles.cluster.allowedTiers={write}",
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("allowedTiers", proc.stderr)


class AgentProfileFieldGuardTest(unittest.TestCase):
    """helm upgrade doesn't apply crds/, so an AgentProfile CRD from before
    yieldToPinned would prune it and the generic cluster profile would stop
    handing pinned clusters' tasks to their pinned profiles, with no error.
    `lookup` is empty under `helm template`, so the guard is pinned as text, as
    CrdGuardTest pins kube-agents.crdFieldGuard."""

    def setUp(self):
        self.template = (_CHART / "templates" / "profiles.yaml").read_text()
        helpers = (_CHART / "templates" / "_helpers.tpl").read_text()
        body = re.search(r'\{\{- define "kube-agents.agentProfileFieldGuard" -\}\}\n(.*?)\n\{\{- end \}\}', helpers, re.DOTALL)
        self.assertIsNotNone(body, "kube-agents.agentProfileFieldGuard is missing from _helpers.tpl")
        self.guard = body.group(1)

    def test_the_cluster_profile_guards_yield_to_pinned(self):
        self.assertRegex(
            self.template,
            r'\{\{- include "kube-agents.agentProfileFieldGuard" \(dict "value" "profiles.cluster.enabled" "field" "yieldToPinned"\) \}\}\n\s*yieldToPinned: true',
        )

    def test_the_fleet_audit_profile_guards_delegates(self):
        # Only true is guarded: an older CRD dropping false changes nothing.
        self.assertRegex(
            self.template,
            r'\{\{- if \$fa\.delegates \}\}\n\s*\{\{- include "kube-agents.agentProfileFieldGuard" \(dict "value" "profiles.fleetAudit.enabled" "field" "delegates"\) \}\}\n\s*\{\{- end \}\}\n\s*delegates: \{\{ \$fa\.delegates \}\}',
        )

    def test_the_helpers_cluster_profile_guards_scripts_only(self):
        # An older CRD would prune scriptsOnly and the profile would take
        # prompt tasks, so the render fails there instead.
        self.assertRegex(
            self.template,
            r'\{\{- include "kube-agents.agentProfileFieldGuard" \(dict "value" "profiles.helpersCluster.enabled" "field" "scriptsOnly"\) \}\}\n\s*scriptsOnly: true',
        )

    def test_the_project_planner_profile_guards_repository_reads(self):
        # Only true is guarded: an older CRD dropping false changes nothing.
        self.assertRegex(
            self.template,
            r'\{\{- if \$pp\.repositoryReads \}\}\n\s*\{\{- include "kube-agents.agentProfileFieldGuard" \(dict "value" "profiles.projectPlanner.enabled" "field" "repositoryReads"\) \}\}\n\s*\{\{- end \}\}\n\s*repositoryReads: \{\{ \$pp\.repositoryReads \}\}',
        )

    def test_the_helpers_profile_guards_scripts_only(self):
        # An older CRD would prune scriptsOnly and the profile would take
        # prompt tasks again, so the render fails there instead.
        self.assertRegex(
            self.template,
            r'\{\{- include "kube-agents.agentProfileFieldGuard" \(dict "value" "profiles.helpers.enabled" "field" "scriptsOnly"\) \}\}\n\s*scriptsOnly: true',
        )

    def test_the_helpers_profile_guards_scripts(self):
        # An older CRD would prune spec.scripts and the profile would run no
        # scripts, so its built-in script rows would be refused; the render fails there instead.
        self.assertRegex(
            self.template,
            r'\{\{- include "kube-agents.agentProfileFieldGuard" \(dict "value" "profiles.helpers.enabled" "field" "scripts"\) \}\}\n\s*scripts:\n',
        )

    def test_the_guard_reads_the_installed_agentprofile_crd(self):
        self.assertIn('lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "agentprofiles.kubeagents.x-k8s.io"', self.guard)
        self.assertIn("{{- if .storage -}}", self.guard)
        self.assertIn('{{- if not (hasKey $props .field) -}}', self.guard)
        for want in ("installed AgentProfile CRD predates it", "helm upgrade does not update CRDs",
                     "charts/kube-agents/crds/", "upgrade.sh", "prunes the field silently"):
            self.assertIn(want, self.guard)



_FLEET_AUDIT_PERSONA = _REPO_ROOT / "agents" / "fleet-audit" / "persona" / "persona.yaml"


class HelmFleetAuditProfileTest(unittest.TestCase):
    """The fleet-audit AgentProfile (#5623): the fleet-wide audits' parent."""

    def _render(self, *extra: str) -> subprocess.CompletedProcess:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        return subprocess.run(cmd, capture_output=True, text=True, check=True)

    def _profile(self, stdout: str) -> dict:
        found = [
            doc
            for doc in yaml.safe_load_all(stdout)
            if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "fleet-audit"
        ]
        self.assertEqual(len(found), 1, "expected exactly one AgentProfile/fleet-audit")
        return found[0]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_by_default(self):
        self.assertNotIn('name: "fleet-audit"', self._render().stdout)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_enabled_renders_the_persona_mirrored_at_read_and_unattended(self):
        proc = self._render(
            "--set", "profiles.fleetAudit.enabled=true",
            "--set", "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror",
            "--set", "platformAgent.deployment.image.tag=v2026.11.02",
        )
        spec = self._profile(proc.stdout)["spec"]
        self.assertEqual(spec["persona"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/persona-fleet-audit:v2026.11.02")
        self.assertEqual(spec["harness"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/a2a-worker:v2026.11.02")
        # Unattended alone: a read tier would make it a chat session's
        # delegate target before the persona can do an on-demand run.
        self.assertEqual(spec["allowedTiers"], ["unattended"])
        # The broker's report-store allowlist names this profile, so its name is fixed.
        self.assertEqual(self._profile(proc.stdout)["metadata"]["name"], "fleet-audit")
        self.assertNotIn("yieldToPinned", spec)
        self.assertNotIn("clusterRef", spec)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_its_parameters_are_the_personas(self):
        # Nothing compares the CR's parameters with the persona's at run time,
        # so this test holds the chart's list to the persona's own (dry_run,
        # and report_only, #11071).
        persona = yaml.safe_load(_FLEET_AUDIT_PERSONA.read_text(encoding="utf-8"))
        want = [(p["name"], bool(p.get("required", False))) for p in persona["parameters"]]
        self.assertEqual(want, [("dry_run", False), ("report_only", False)])
        spec = self._profile(self._render("--set", "profiles.fleetAudit.enabled=true").stdout)["spec"]
        got = [(p["name"], bool(p.get("required", False))) for p in spec["parameters"]]
        self.assertEqual(got, want)


_FLEET_AUDIT_PROJECT_PERSONA = _REPO_ROOT / "agents" / "fleet-audit-project" / "persona" / "persona.yaml"


class HelmFleetAuditProjectProfileTest(unittest.TestCase):
    """The fleet-audit-project AgentProfile (#6667): one project's built-in audit."""

    def _render(self, *extra: str) -> str:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout

    def _profile(self, stdout: str) -> dict:
        found = [
            doc
            for doc in yaml.safe_load_all(stdout)
            if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "fleet-audit-project"
        ]
        self.assertEqual(len(found), 1, "expected exactly one AgentProfile/fleet-audit-project")
        return found[0]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_by_default(self):
        self.assertNotIn('name: "fleet-audit-project"', self._render())

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_enabled_renders_a_project_shaped_card_mirrored(self):
        spec = self._profile(self._render(
            "--set", "profiles.fleetAuditProject.enabled=true",
            "--set", "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror",
            "--set", "platformAgent.deployment.image.tag=v2026.12.17",
        ))["spec"]
        self.assertEqual(spec["persona"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/persona-fleet-audit-project:v2026.12.17")
        self.assertEqual(spec["harness"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/a2a-worker:v2026.12.17")
        # Row 10: read and unattended.
        self.assertEqual(spec["allowedTiers"], ["read", "unattended"])
        # Row 4's project shape: project required, neither location nor
        # cluster, and not pinned, or it takes no project target.
        names = {p["name"]: bool(p.get("required", False)) for p in spec["parameters"]}
        self.assertEqual(names, {"project": True, "dry_run": False})
        for key in ("clusterRef", "yieldToPinned", "delegates", "repositoryReads", "tools", "scripts"):
            self.assertNotIn(key, spec, f"the fleet-audit-project card renders {key}")

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_large_integers_render_as_integers(self):
        # A date tag or a million-second deadline: a JSON round trip of the
        # values would print them in exponent form.
        stdout = self._render(
            "--set", "profiles.fleetAuditProject.enabled=true",
            "--set", "profiles.fleetAuditProject.persona.image.tag=20261222",
            "--set", "profiles.fleetAuditProject.lifecycle.activeDeadlineSeconds=1000000",
        )
        self.assertNotIn("e+0", stdout)
        spec = self._profile(stdout)["spec"]
        self.assertTrue(spec["persona"]["image"].endswith("persona-fleet-audit-project:20261222"), spec["persona"]["image"])
        self.assertEqual(spec["lifecycle"]["activeDeadlineSeconds"], 1000000)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_delegates_and_repository_reads_are_not_values(self):
        # Neither can be switched on through values: the template never
        # renders them, and the schema refuses them.
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
             "--set", "profiles.fleetAuditProject.enabled=true", "--set", "profiles.fleetAuditProject.delegates=true"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0, "the schema admitted profiles.fleetAuditProject.delegates")

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_its_parameters_are_the_personas(self):
        persona = yaml.safe_load(_FLEET_AUDIT_PROJECT_PERSONA.read_text(encoding="utf-8"))
        want = [(p["name"], bool(p.get("required", False))) for p in persona["parameters"]]
        self.assertEqual(want, [("project", True), ("dry_run", False)])
        spec = self._profile(self._render("--set", "profiles.fleetAuditProject.enabled=true"))["spec"]
        self.assertEqual([(p["name"], bool(p.get("required", False))) for p in spec["parameters"]], want)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_it_is_never_rendered_where_its_admission_policy_does_not_ship(self):
        # Its policy pins the profile a project credential is minted for, so
        # enabling it where the policy can't ship fails the render.
        for extra in (("--kube-version", "1.29.0"), ("--set", "admissionPolicy.enabled=false")):
            with self.subTest(extra=extra):
                proc = subprocess.run(
                    ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
                     "--set", "profiles.fleetAuditProject.enabled=true", *extra],
                    capture_output=True, text=True,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("isn't rendered unpinned", proc.stderr)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_with_it_off_a_render_without_its_policy_still_succeeds(self):
        # The gate is on enabling it alone: the default (off) renders on
        # Kubernetes before 1.30 and with admission policies off, as before.
        for extra in (("--kube-version", "1.29.0"), ("--set", "admissionPolicy.enabled=false")):
            with self.subTest(extra=extra):
                proc = subprocess.run(
                    ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn('name: "fleet-audit-project"', proc.stdout)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_a_custom_profile_cannot_take_its_name(self):
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
             "--set", "profiles.custom[0].name=fleet-audit-project",
             "--set", "profiles.custom[0].description=x",
             "--set", "profiles.custom[0].persona.image=registry.example/p:1"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('the name "fleet-audit-project" is reserved', proc.stderr)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_only_enabled_set_renders_the_same_spec_as_the_defaults(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text(encoding="utf-8"))
        nulls = []
        for key in values["profiles"]["fleetAuditProject"]:
            if key != "enabled":
                nulls += ["--set", f"profiles.fleetAuditProject.{key}=null"]
        stripped = self._profile(self._render("--set", "profiles.fleetAuditProject.enabled=true", *nulls))["spec"]
        defaults = self._profile(self._render("--set", "profiles.fleetAuditProject.enabled=true"))["spec"]
        self.assertEqual(stripped, defaults)


_FLEET_AUDIT_NO_CHILD_WARNING = "WARNING: profiles.fleetAudit is enabled, but no cluster profile takes a"


class HelmFleetAuditNoScheduledChildNoteTest(unittest.TestCase):
    """A scheduled fleet audit delegates to the cluster profile, and the gateway
    offers a scheduled run only profiles that list unattended (#6744), so an
    install with fleetAudit on and cluster off, or at read alone, has audits
    that can delegate to nobody (#8398). The chart warns rather than fails:
    an existing install in that shape must still upgrade."""

    def _notes(self, *extra: str) -> str | None:
        # `helm template` never renders NOTES.txt; `helm install
        # --dry-run=client` does, without a cluster on Helm 4. Only the text
        # after the NOTES: header is kept.
        proc = subprocess.run(
            ["helm", "install", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
             "--dry-run=client", "--namespace", "kubeagents-system", *extra],
            capture_output=True, text=True, env={**os.environ, "KUBECONFIG": os.devnull},
        )
        if proc.returncode != 0 and "cluster unreachable" in proc.stderr:
            return None
        proc.check_returncode()
        _, sep, notes = proc.stdout.partition("\nNOTES:\n")
        self.assertTrue(sep, "the dry-run printed no NOTES section")
        return notes

    def _check(self, want_warning: bool, *extra: str) -> None:
        notes = self._notes(*extra)
        if notes is None:
            self.skipTest("this helm asks a cluster for its version before rendering NOTES")
        if want_warning:
            self.assertIn(_FLEET_AUDIT_NO_CHILD_WARNING, notes)
        else:
            self.assertNotIn(_FLEET_AUDIT_NO_CHILD_WARNING, notes)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_fleet_audit_with_the_cluster_profile_off_warns(self):
        self._check(True, "--set", "profiles.fleetAudit.enabled=true")

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_fleet_audit_with_the_cluster_profile_at_read_alone_warns(self):
        # The cluster profile's default tiers.
        self._check(True, "--set", "profiles.fleetAudit.enabled=true", "--set", "profiles.cluster.enabled=true")

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_fleet_audit_with_the_cluster_profile_at_unattended_alone_warns(self):
        # A scheduled run's child runs at read, which this card refuses.
        self._check(
            True,
            "--set", "profiles.fleetAudit.enabled=true",
            "--set", "profiles.cluster.enabled=true",
            "--set", "profiles.cluster.allowedTiers={unattended}",
        )

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_fleet_audit_with_the_cluster_profile_at_unattended_does_not_warn(self):
        self._check(
            False,
            "--set", "profiles.fleetAudit.enabled=true",
            "--set", "profiles.cluster.enabled=true",
            "--set", "profiles.cluster.allowedTiers={read,unattended}",
        )

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_no_fleet_audit_does_not_warn(self):
        self._check(False)


class HelmFleetAuditProfileReuseValuesTest(unittest.TestCase):
    """`helm upgrade --reuse-values` from a release before profiles.fleetAudit
    carries only what the install sets, so the template falls back to its own
    copy of the defaults, which must equal values.yaml's."""

    def _render(self, *extra: str) -> dict:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        found = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "AgentProfile" and d["metadata"]["name"] == "fleet-audit"]
        self.assertEqual(len(found), 1)
        return found[0]["spec"]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_only_enabled_set_renders_the_same_spec_as_the_defaults(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text(encoding="utf-8"))
        nulls = []
        for key in values["profiles"]["fleetAudit"]:
            if key != "enabled":
                nulls += ["--set", f"profiles.fleetAudit.{key}=null"]
        stripped = self._render("--set", "profiles.fleetAudit.enabled=true", *nulls)
        defaults = self._render("--set", "profiles.fleetAudit.enabled=true")
        self.assertEqual(stripped, defaults)



_HELPERS_PERSONA = _REPO_ROOT / "agents" / "helpers" / "persona" / "persona.yaml"


def _helpers_profile(testcase: unittest.TestCase, stdout: str) -> dict:
    found = [
        doc
        for doc in yaml.safe_load_all(stdout)
        if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "helpers"
    ]
    testcase.assertEqual(len(found), 1, "expected exactly one AgentProfile/helpers")
    return found[0]


class HelmHelpersProfileTest(unittest.TestCase):
    """The helpers AgentProfile (#5622): the deterministic helper scripts' runner."""

    def _render(self, *extra: str) -> subprocess.CompletedProcess:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        return subprocess.run(cmd, capture_output=True, text=True, check=True)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_by_default(self):
        found = [
            doc
            for doc in yaml.safe_load_all(self._render().stdout)
            if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "helpers"
        ]
        self.assertEqual(found, [])

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_enabled_renders_the_persona_mirrored_at_unattended_with_its_scripts(self):
        proc = self._render(
            "--set", "profiles.helpers.enabled=true",
            "--set", "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror",
            "--set", "platformAgent.deployment.image.tag=v2026.12.04",
        )
        spec = _helpers_profile(self, proc.stdout)["spec"]
        self.assertEqual(spec["persona"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/persona-helpers:v2026.12.04")
        self.assertEqual(spec["harness"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/a2a-worker:v2026.12.04")
        # Unattended alone: a read tier would make it a chat session's delegate target.
        self.assertEqual(spec["allowedTiers"], ["unattended"])
        # Its allowlist is each ported helper's entry, which a built-in
        # schedule runs, at the path a2a/Dockerfile.worker copies it to
        # (tests/test_worker_helper_scripts.py holds the copies of sa-role-watch
        # and eod-event-watcher-daily-report and the admission policy's pins;
        # tests/test_worker_helper_listing_none_watch.py holds listing-none-watch's).
        self.assertEqual(spec["scripts"], [
            {"name": "feedback-prompt", "path": "/opt/kube-agents/scripts/helpers/feedback_prompt_row.py", "timeoutSeconds": 300},
            {"name": "memory-dream", "path": "/opt/kube-agents/scripts/helpers/memory_dream_row.py", "timeoutSeconds": 300},
            {"name": "sa-role-watch", "path": "/opt/kube-agents/scripts/helpers/sa_role_watch.py", "timeoutSeconds": 600},
            {"name": "listing-none-watch", "path": "/opt/kube-agents/scripts/helpers/listing_none_watch.py", "timeoutSeconds": 600},
            {"name": "eod-event-watcher-daily-report", "path": "/opt/kube-agents/scripts/helpers/eod_report_generator.py", "timeoutSeconds": 300},
        ])
        dockerfile = (_REPO_ROOT / "a2a" / "Dockerfile.worker").read_text(encoding="utf-8")
        for script in spec["scripts"]:
            self.assertIn(f"COPY --chmod=0755 agents/platform/scripts/{pathlib.PurePosixPath(script['path']).name} {pathlib.PurePosixPath(script['path']).parent}/", dockerfile)
            self.assertLessEqual(script["timeoutSeconds"], spec["lifecycle"]["activeDeadlineSeconds"])
        # No target, and the persona's non-target parameters, all optional, in
        # its order: the gateway refuses a parameter the card doesn't declare.
        persona = yaml.safe_load(_HELPERS_PERSONA.read_text(encoding="utf-8"))
        self.assertEqual(spec["parameters"], [{"name": p["name"], "required": False} for p in persona["parameters"]])
        names = {p["name"] for p in spec["parameters"]}
        self.assertFalse(names & {"project", "location", "cluster"}, "a helper task takes no target, and a lone project is half of one")
        # The weekday recap's canary passes cluster_name (platformagent_builtin_eod_report.go):
        # undeclared, the gateway would refuse every run of it.
        self.assertIn("cluster_name", names)
        self.assertNotIn("delegates", spec)
        self.assertNotIn("clusterRef", spec)

    def test_the_worker_image_ships_the_curator_client_for_bus_scripts(self):
        # A helpers script whose entry opts in to the bus (spec.scripts[].bus,
        # #9951) runs the curator client from the worker's PATH: the tools
        # image's a2a/cmd/curator, built in the worker's build stage, copied
        # root-owned, and covered by the image's license notices.
        dockerfile = (_REPO_ROOT / "a2a" / "Dockerfile.worker").read_text(encoding="utf-8")
        self.assertIn('go build -trimpath -ldflags="-w -s" -o /out/curator ./cmd/curator', dockerfile)
        self.assertIn("COPY --from=build /out/curator /usr/local/bin/curator\n", dockerfile)
        self.assertRegex(dockerfile, r"notices\.sh save \. /out/licenses [^\n]*\./cmd/curator")

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_enabled_sets_scripts_only_and_no_value_turns_it_off(self):
        # scriptsOnly makes the gateway refuse a prompt task (a chat turn, a
        # delegation, a schedule's prompt run), so the profile never takes a
        # model turn. It's what the profile is, not a value.
        spec = _helpers_profile(self, self._render("--set", "profiles.helpers.enabled=true").stdout)["spec"]
        self.assertIs(spec["scriptsOnly"], True)
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
               "--set", "profiles.helpers.enabled=true", "--set", "profiles.helpers.scriptsOnly=false"]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("scriptsOnly", proc.stderr)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_the_design_values(self):
        # A script run is one exec with no model turn, bounded by the longest
        # helper script's run (leeway-watch, under 3000 s); each script's own
        # timeoutSeconds bounds it below that. Concurrency follows the
        # dispatcher's default script share (2, #9351), which holds helper
        # script runs outside the ceiling. Pinned here so a change to these
        # in both values.yaml and the template's defaults is a deliberate one.
        spec = _helpers_profile(self, self._render("--set", "profiles.helpers.enabled=true").stdout)["spec"]
        self.assertEqual(spec["harness"]["maxTurns"], 1)
        self.assertEqual(spec["harness"]["model"], "model-default")
        self.assertEqual(spec["lifecycle"], {"activeDeadlineSeconds": 3000, "ttlSecondsAfterFinished": 600})
        self.assertEqual(spec["concurrency"], 2)
        self.assertEqual(spec["resources"], {
            "requests": {"cpu": "100m", "memory": "256Mi"},
            "limits": {"cpu": "500m", "memory": "512Mi"},
        })

    def test_the_persona_grants_no_tools(self):
        persona = yaml.safe_load(_HELPERS_PERSONA.read_text(encoding="utf-8"))
        self.assertEqual(persona["name"], "helpers")
        self.assertFalse(persona.get("tools"))
        persona_dir = _HELPERS_PERSONA.parent
        self.assertFalse((persona_dir / "skills").exists())
        self.assertFalse((persona_dir / "mcp.yaml").exists())

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_a_custom_profile_may_not_take_its_name(self):
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
               "--set", "profiles.custom[0].name=helpers",
               "--set", "profiles.custom[0].description=x",
               "--set", "profiles.custom[0].persona.image=example.com/p:1"]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('the name "helpers" is reserved', proc.stderr)


class HelmHelpersProfileReuseValuesTest(unittest.TestCase):
    """`helm upgrade --reuse-values` from a release before profiles.helpers
    carries only what the install sets, so the template falls back to its own
    copy of the defaults, which must equal values.yaml's."""

    def _render(self, *extra: str) -> dict:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        return _helpers_profile(self, out)["spec"]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_only_enabled_set_renders_the_same_spec_as_the_defaults(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text(encoding="utf-8"))
        nulls = []
        for key in values["profiles"]["helpers"]:
            if key != "enabled":
                nulls += ["--set", f"profiles.helpers.{key}=null"]
        stripped = self._render("--set", "profiles.helpers.enabled=true", *nulls)
        defaults = self._render("--set", "profiles.helpers.enabled=true")
        self.assertEqual(stripped, defaults)


_HELPERS_CLUSTER_PERSONA = _REPO_ROOT / "agents" / "helpers-cluster" / "persona" / "persona.yaml"


def _helpers_cluster_profiles(stdout: str) -> list:
    return [
        doc
        for doc in yaml.safe_load_all(stdout)
        if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "helpers-cluster"
    ]


class HelmHelpersClusterProfileTest(unittest.TestCase):
    """The helpers-cluster AgentProfile (#5622): helper scripts that read one
    target cluster, one task per cluster."""

    def _render(self, *extra: str) -> subprocess.CompletedProcess:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        return subprocess.run(cmd, capture_output=True, text=True, check=True)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_by_default(self):
        self.assertEqual(_helpers_cluster_profiles(self._render().stdout), [])

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_the_limit_lets_the_kubectl_admission_take_an_unlisted_cluster_read(self):
        # A helpers-cluster script reads its target through the worker's kubectl
        # admission (deploy/sandbox/kubectl-admit.py, run by session-kubectl.sh),
        # which refuses at once (exit 3) a cluster-wide read whose charge is over
        # the memory guard's watermark less SHELL_FLOOR_BYTES. A kind the cost
        # table doesn't list (any CRD) is charged the tier's `other` figure. The
        # rendered limit must leave room for that charge on every tier, on gVisor
        # with a working set of processes, or a script's CRD read is refused
        # before it reaches the API server. The request is not what the guard
        # reads, so it stays the shared helpers default.
        import importlib.util
        import json

        def load(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        sandbox = _REPO_ROOT / "deploy" / "sandbox"
        guard = load("shell_memory_guard_for_limit", sandbox / "shell-memory-guard.py")
        admit = load("kubectl_admit_for_limit", sandbox / "kubectl-admit.py")
        table = json.loads((sandbox / "kubectl-costs.json").read_text(encoding="utf-8"))
        found = _helpers_cluster_profiles(self._render("--set", "profiles.helpersCluster.enabled=true").stdout)
        resources = found[0]["spec"]["resources"]
        self.assertEqual(resources["requests"], {"cpu": "100m", "memory": "256Mi"})
        limit = resources["limits"]["memory"]
        self.assertRegex(limit, r"\A[0-9]+(Mi|Gi)\Z")
        limit_bytes = int(limit[:-2]) * (1024 if limit.endswith("Gi") else 1) * admit.MIB
        processes = 30  # a worker's adapter, the script, leeway or kubectl, and their children
        cap = guard.effective_watermark(limit_bytes, True, processes) - admit.SHELL_FLOOR_BYTES
        for tier, column in table["tiers"].items():
            other = int(column["other"]["peak_mib"]) * admit.MIB
            self.assertGreaterEqual(cap, other, f"tier {tier}: an unlisted cluster read is refused at {limit}")

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_enabled_renders_a_scripts_only_read_profile_on_the_cluster_target(self):
        proc = self._render(
            "--set", "profiles.helpersCluster.enabled=true",
            "--set", "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror",
            "--set", "platformAgent.deployment.image.tag=v2026.12.04",
        )
        found = _helpers_cluster_profiles(proc.stdout)
        self.assertEqual(len(found), 1, "expected exactly one AgentProfile/helpers-cluster")
        spec = found[0]["spec"]
        self.assertEqual(spec["persona"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/persona-helpers-cluster:v2026.12.04")
        self.assertEqual(spec["harness"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/a2a-worker:v2026.12.04")
        # Read and unattended, and script runs alone: the gateway refuses a
        # prompt task on it, and no chat session sees it as a delegate target.
        # Unattended lets a scheduled run hand it a child; the CRD refuses
        # that tier on it without scriptsOnly.
        self.assertEqual(spec["allowedTiers"], ["read", "unattended"])
        self.assertIs(spec["scriptsOnly"], True)
        # It ships with an empty allowlist.
        self.assertNotIn("scripts", spec)
        # The cluster target, all required, then the optional start_namespace,
        # in the persona's order and with its required flags: nothing at run
        # time compares the profile's parameters with its persona's.
        persona = yaml.safe_load(_HELPERS_CLUSTER_PERSONA.read_text(encoding="utf-8"))
        self.assertEqual(spec["parameters"], [{"name": p["name"], "required": p["required"]} for p in persona["parameters"]])
        self.assertEqual(
            spec["parameters"],
            [
                {"name": "project", "required": True},
                {"name": "cluster", "required": True},
                {"name": "location", "required": True},
                {"name": "start_namespace", "required": False},
            ],
        )
        self.assertNotIn("delegates", spec)
        self.assertNotIn("clusterRef", spec)
        self.assertNotIn("tools", spec)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_the_tier_and_scripts_only_are_not_values(self):
        for flag in ("profiles.helpersCluster.allowedTiers={unattended}", "profiles.helpersCluster.scriptsOnly=false"):
            cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
                   "--set", "profiles.helpersCluster.enabled=true", "--set", flag]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0, flag)
            self.assertIn("additional properties", proc.stderr.lower(), flag)

    def test_the_persona_grants_no_tools(self):
        persona = yaml.safe_load(_HELPERS_CLUSTER_PERSONA.read_text(encoding="utf-8"))
        self.assertEqual(persona["name"], "helpers-cluster")
        self.assertFalse(persona.get("tools"))
        persona_dir = _HELPERS_CLUSTER_PERSONA.parent
        self.assertFalse((persona_dir / "skills").exists())
        self.assertFalse((persona_dir / "mcp.yaml").exists())

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_a_custom_profile_may_not_take_its_name(self):
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
               "--set", "profiles.custom[0].name=helpers-cluster",
               "--set", "profiles.custom[0].description=x",
               "--set", "profiles.custom[0].persona.image=example.com/p:1"]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('the name "helpers-cluster" is reserved', proc.stderr)


class HelmHelpersClusterProfileReuseValuesTest(unittest.TestCase):
    """--reuse-values from a release before profiles.helpersCluster: the
    template's copy of the defaults must equal values.yaml's."""

    def _render(self, *extra: str) -> dict:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        found = _helpers_cluster_profiles(out)
        self.assertEqual(len(found), 1)
        return found[0]["spec"]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_only_enabled_set_renders_the_same_spec_as_the_defaults(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text(encoding="utf-8"))
        nulls = []
        for key in values["profiles"]["helpersCluster"]:
            if key != "enabled":
                nulls += ["--set", f"profiles.helpersCluster.{key}=null"]
        stripped = self._render("--set", "profiles.helpersCluster.enabled=true", *nulls)
        defaults = self._render("--set", "profiles.helpersCluster.enabled=true")
        self.assertEqual(stripped, defaults)


class HelmProjectPlannerProfileTest(unittest.TestCase):
    """The project planner's AgentProfile (#8279): read-only repository and
    reviewed decision/lesson history, with repository reads and no cluster."""

    def _render(self, *extra: str) -> subprocess.CompletedProcess:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        return subprocess.run(cmd, capture_output=True, text=True, check=True)

    def _profiles(self, stdout: str) -> list:
        return [
            doc
            for doc in yaml.safe_load_all(stdout)
            if doc and doc.get("kind") == "AgentProfile" and doc["metadata"]["name"] == "project-planner"
        ]

    def _profile(self, stdout: str) -> dict:
        found = self._profiles(stdout)
        self.assertEqual(len(found), 1, "expected exactly one AgentProfile/project-planner")
        return found[0]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_by_default(self):
        self.assertEqual(self._profiles(self._render().stdout), [])

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_not_rendered_when_platform_agent_disabled(self):
        proc = self._render("--set", "profiles.projectPlanner.enabled=true", "--set", "platformAgent.enabled=false")
        self.assertEqual(self._profiles(proc.stdout), [])

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_enabled_renders_a_read_profile_with_repository_reads_and_no_cluster(self):
        proc = self._render(
            "--set", "profiles.projectPlanner.enabled=true",
            "--set", "global.imageRegistry=us-docker.pkg.dev/my-proj/my-mirror",
            "--set", "platformAgent.deployment.image.tag=v2026.12.07",
        )
        spec = self._profile(proc.stdout)["spec"]
        self.assertEqual(spec["persona"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/persona-project-planner:v2026.12.07")
        self.assertEqual(spec["harness"]["image"], "us-docker.pkg.dev/my-proj/my-mirror/a2a-worker:v2026.12.07")
        # The dispatcher mints the repository-read credential only for the read tier.
        self.assertEqual(spec["allowedTiers"], ["read"])
        self.assertIs(spec["repositoryReads"], True)
        # Nothing that would aim it at a cluster or let it hand work on.
        for absent in ("clusterRef", "yieldToPinned", "delegates", "parameters", "scripts", "scriptsOnly"):
            self.assertNotIn(absent, spec)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_repository_reads_off_renders_false(self):
        proc = self._render("--set", "profiles.projectPlanner.enabled=true", "--set", "profiles.projectPlanner.repositoryReads=false")
        self.assertIs(self._profile(proc.stdout)["spec"]["repositoryReads"], False)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_a_custom_profile_cannot_take_its_name(self):
        proc = subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS,
             "--set", "profiles.custom[0].name=project-planner",
             "--set", "profiles.custom[0].description=x",
             "--set", "profiles.custom[0].persona.image=registry.example/p:1"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('the name "project-planner" is reserved', proc.stderr)

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_description_fits_delegate_target_cap_and_matches_persona(self):
        persona = yaml.safe_load(_PROJECT_PLANNER_PERSONA.read_text(encoding="utf-8"))
        values = yaml.safe_load((_CHART / "values.yaml").read_text(encoding="utf-8"))
        rendered = self._profile(
            self._render("--set", "profiles.projectPlanner.enabled=true").stdout
        )["spec"]["description"]

        persona_desc = " ".join(persona["description"].split())
        values_desc = " ".join(values["profiles"]["projectPlanner"]["description"].split())
        rendered_desc = " ".join(rendered.split())

        max_bytes = _delegate_target_description_max()
        self.assertEqual(values_desc, persona_desc)
        self.assertEqual(rendered_desc, persona_desc)
        self.assertLessEqual(
            len(rendered_desc.encode("utf-8")),
            max_bytes,
            f"project-planner description exceeds {max_bytes} bytes: {rendered_desc!r}",
        )
        for required in ("managed repositories'", "alert history", "onboarding", "fleet-audit reports"):
            self.assertIn(required, rendered_desc)


class HelmProjectPlannerProfileReuseValuesTest(unittest.TestCase):
    """`helm upgrade --reuse-values` from a release before
    profiles.projectPlanner carries only what the install sets, so the template
    falls back to its own copy of the defaults, which must equal values.yaml's."""

    def _render(self, *extra: str) -> dict:
        cmd = ["helm", "template", "test-release", str(_CHART), *_CHART_CLUSTER_SETS, *extra]
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        found = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "AgentProfile" and d["metadata"]["name"] == "project-planner"]
        self.assertEqual(len(found), 1)
        return found[0]["spec"]

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_only_enabled_set_renders_the_same_spec_as_the_defaults(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text(encoding="utf-8"))
        nulls = []
        for key in values["profiles"]["projectPlanner"]:
            if key != "enabled":
                nulls += ["--set", f"profiles.projectPlanner.{key}=null"]
        stripped = self._render("--set", "profiles.projectPlanner.enabled=true", *nulls)
        defaults = self._render("--set", "profiles.projectPlanner.enabled=true")
        self.assertEqual(stripped, defaults)


if __name__ == "__main__":
    unittest.main()
