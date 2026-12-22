import argparse
import base64
import contextlib
import hashlib
import http.client
import io
import json
import logging
import math
import os
import queue
import re
import select
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import yaml

import credential_proxy
import forge_budget
import credential_proxy_client


# Every install these tests stand up registers no `project_repos` unless a test
# says otherwise (ProjectRepositoryTest patches its own list). Without this the
# project list falls through to kubectl, as an unmounted pod's would.
# A stack, because unittest runs the module fixtures again around a suite one
# of this module's own tests runs (ServeTestsPutTheSharesBackTest), and a
# patcher cannot be started twice.
_NO_PROJECT_REPOS: list = []

import feedback_broker
import no_live_kubectl
import providers
import vcs_broker
from credential_proxy import (
    MAX_REPOSITORY_LENGTH,
    AgentAPIProxyHandler,
    CommandExecutor,
    CredentialProxyHandler,
    GoogleChatRelay,
    Policy,
    SlackRelay,
    TeamsRelay,
    _chat_error_fields,
    _git_plan,
    _slack_error_detail,
    _slack_error_fields,
    git_argument_violation,
    is_valid_repository,
    parse_gke_context,
    read_current_context,
)
from credential_proxy_test_support import (
    _CLOSE_WAIT_SECONDS,
    _DRIPPED_HEAD_BYTES,
    _DRIP_INTERVAL_SECONDS,
    _FakeClock,
    _RESET_SETTLE_SECONDS,
    _SHORT_IDLE_SECONDS,
    _UNREAD_RESPONSE_BYTES,
    _drip,
    _wait_until,
)
from slack_relay_patch import read_upload

# The Envoy config baked into the broker image, whose credential_runtime
# breaker is the ceiling LISTEN_BACKLOG is sized to.
_ENVOY_CONFIG = Path(__file__).resolve().parents[3] / "deploy" / "shared" / "envoy-credential-proxy.yaml"

# The role shares `serve` installs on CredentialProxyHandler, whose class
# default is None (unbounded). A test that calls `serve` puts them back: a later
# class left with serve's bounded shares (session 2, scope 1 by default) gets
# 503 busy when its next request beats the previous release.
_SERVE_SHARES = (
    "session_slots", "profile_slots", "scope_slots", "lifecycle", "readings_sweep", "proposal_listings",
)


def setUpModule():
    # No test here reaches a cluster: a read of the state ConfigMap that a test
    # leaves unstubbed is unreadable, and any other kubectl found on PATH fails
    # the module.
    global _NO_KUBECTL
    _NO_KUBECTL = no_live_kubectl.install()
    patcher = mock.patch("gitops_workspace.get_project_repo_keys", return_value=[])
    patcher.start()
    _NO_PROJECT_REPOS.append(patcher)


def tearDownModule():
    _NO_PROJECT_REPOS.pop().stop()
    _NO_KUBECTL.uninstall()


class TestNoLiveKubectl(unittest.TestCase):
    def test_no_test_in_this_module_can_reach_a_cluster(self):
        no_live_kubectl.assert_in_force(self, _NO_KUBECTL)


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.policy_path = Path(self.temp_dir.name) / "policy.json"
        self.policy_path.write_text(
            json.dumps(
                {
                    "blockedMessage": "Command blocked for security reasons.",
                    "rules": [
                        {
                            "id": "gcp.access-token-disclosure",
                            "pattern": r"\bgcloud\b(?:\s+\S+)*?\s+auth\b(?:\s+\S+)*?\s+print-(?:access|identity)-token\b",
                        },
                        {
                            "id": "github.token-disclosure",
                            "pattern": r"\bgh\b(?:\s+\S+)*?\s+auth\b(?:\s+\S+)*?\s+token\b",
                        },
                        {
                            "id": "kubernetes.token-disclosure",
                            "pattern": r"\bkubectl\b(?:\s+\S+)*?\s+config\b(?:\s+\S+)*?\s+view\b(?:\s+\S+)*?\s+--raw\b",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.policy = Policy.load(str(self.policy_path))

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_blocks_configured_command(self):
        rule = self.policy.blocked_by(["gcloud", "auth", "print-access-token"])
        self.assertIsNotNone(rule)
        self.assertEqual("gcp.access-token-disclosure", rule.rule_id)

    def test_blocks_disclosure_commands_with_global_flags(self):
        cases = (
            (["gcloud", "--quiet", "auth", "print-access-token"], "gcp.access-token-disclosure"),
            (["gcloud", "--project", "example", "auth", "--quiet", "print-identity-token"], "gcp.access-token-disclosure"),
            (["gh", "--help", "auth", "token"], "github.token-disclosure"),
            (["kubectl", "--namespace=default", "config", "view", "--raw"], "kubernetes.token-disclosure"),
        )
        for argv, rule_id in cases:
            with self.subTest(argv=argv):
                rule = self.policy.blocked_by(argv)
                self.assertIsNotNone(rule)
                self.assertEqual(rule_id, rule.rule_id)

    def test_allows_supported_command(self):
        self.assertIsNone(self.policy.blocked_by(["kubectl", "get", "pods"]))


class GitLeaseGateTest(unittest.TestCase):
    """The floor under the shared PersistentVolumeClaim.

    Containment to the workspace keeps agents off the sidecar's filesystem; it
    says nothing about keeping them off each other. `submit-suggestion` ran
    `checkout -b` and `push -f` inside a clone a fleet audit was midway through,
    because the clone was a single directory every agent shared. Skills now take
    a lease and get a private tree under it, and this is what stops a skill that
    does not from mutating one anyway.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def executor(self, **environment):
        with mock.patch.dict(os.environ, environment):
            return CommandExecutor(
                timeout_seconds=5,
                max_output_bytes=1024,
                state_dir=self.temp_dir.name,
                scoped_pool=None,
            )

    def leased(self, executor, lease="compliance-audit", repo="acme__fleet"):
        """A workspace laid out the way `gitops_workspace` lays one out."""
        holder = executor.workspace_dir / "gitops" / lease
        workspace = holder / repo
        workspace.mkdir(parents=True, exist_ok=True)
        (holder / ".lease").write_text(
            json.dumps({"lease": lease, "owner": "fleet-audit"}), encoding="utf-8"
        )
        return workspace

    def test_a_mutating_verb_inside_a_lease_is_allowed(self):
        executor = self.executor()
        workspace = self.leased(executor)
        for argv in (
            ["git", "commit", "-m", "remediate netpol"],
            ["git", "add", "clusters/prod/netpol.yaml"],
            ["git", "checkout", "-B", "fleet-audit/compliance", "origin/main"],
            ["git", "push", "--force-with-lease", "origin", "fleet-audit/compliance"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(executor.git_lease_violation(argv, str(workspace)))

    def test_the_verbs_that_write_a_tree_without_saying_so_are_refused(self):
        # Each of these is a working-tree write under another name: `pull` is
        # `fetch` plus a merge or a rebase, `submodule update` checks out whole
        # directories, `sparse-checkout set` adds and removes files across the
        # entire tree. All three used to be reachable in a clone another agent
        # was midway through, because the denylist only named the obvious verbs.
        executor = self.executor()
        self.leased(executor)
        unleased = str(executor.workspace_dir)
        for argv in (
            ["git", "pull", "--rebase", "origin", "main"],
            ["git", "submodule", "update", "--init", "--recursive"],
            ["git", "sparse-checkout", "set", "clusters/prod"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(executor.git_lease_violation(argv, unleased))

    def test_a_subdirectory_of_the_lease_is_still_inside_it(self):
        # The agent `cd`s into the manifests it is editing.
        executor = self.executor()
        workspace = self.leased(executor)
        nested = workspace / "clusters" / "prod"
        nested.mkdir(parents=True)
        self.assertIsNone(
            executor.git_lease_violation(["git", "commit", "-m", "x"], str(nested))
        )

    def test_a_mutating_verb_outside_every_lease_is_refused(self):
        # The incident, reduced: an agent that skipped the workspace step and
        # ran git wherever its shell happened to be.
        executor = self.executor()
        self.leased(executor)
        violation = executor.git_lease_violation(
            ["git", "commit", "--allow-empty", "-m", "x"], str(executor.workspace_dir)
        )
        self.assertIsNotNone(violation)
        self.assertIn(".lease", violation)
        self.assertIn("submit_suggestion.py prepare", violation)

    def test_the_legacy_shared_clone_is_no_longer_writable(self):
        # `/opt/data/gitops/<owner>__<name>` — the flat directory every agent
        # used to share. It survives an upgrade on disk; it must not survive as
        # a place to commit.
        executor = self.executor()
        legacy = executor.workspace_dir / "gitops" / "acme__fleet"
        (legacy / ".git").mkdir(parents=True)
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "commit", "-m", "x"], str(legacy))
        )

    def test_read_verbs_are_untouched(self):
        # A denylist, not a read-only allowlist: an unfamiliar read verb failing
        # closed would be a worse outcome than the race this closes.
        executor = self.executor()
        unleased = str(executor.workspace_dir)
        for argv in (
            ["git", "status"],
            ["git", "diff", "--stat"],
            ["git", "log", "-1"],
            ["git", "show", "HEAD"],
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            ["git", "config", "user.name", "platform-agent"],
            ["git", "ls-files"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(executor.git_lease_violation(argv, unleased))

    def test_clone_and_fetch_need_the_lease_the_same_as_the_rest(self):
        # Neither writes a tree it owns, which is why both were left out at
        # first. `fetch` moves `origin/*` in whatever clone it runs in, and
        # every lease-holder here compares against those refs to decide whether
        # its work raced someone else's -- a foreign fetch makes that
        # comparison agree while the answer is wrong. `clone` writes into a
        # destination it does not choose, which can sit inside another lease.
        executor = self.executor()
        unleased = str(executor.workspace_dir)
        clone = ["git", "clone", "--quiet", "https://github.com/acme/fleet", "x"]
        fetch = ["git", "fetch", "--prune", "origin"]
        for argv in (clone, fetch):
            with self.subTest(argv=argv):
                self.assertIsNotNone(executor.git_lease_violation(argv, unleased))

        # Paired ordinary use: `ensure_workspace` writes the marker before it
        # clones, at the lease root the clone runs in, so the callers that
        # legitimately issue these are unaffected.
        holder = executor.workspace_dir / "gitops" / "t_card"
        holder.mkdir(parents=True)
        (holder / ".lease").write_text("{}", encoding="utf-8")
        for argv in (clone, fetch):
            with self.subTest(argv=argv, leased=True):
                self.assertIsNone(executor.git_lease_violation(argv, str(holder)))

    def test_a_dash_c_redirect_out_of_the_lease_is_refused(self):
        # git applies `-C` before running the subcommand, so a check that only
        # read `cwd` would be checking a directory the command never touches.
        executor = self.executor()
        workspace = self.leased(executor)
        escape = executor.workspace_dir / "profiles"
        escape.mkdir(parents=True, exist_ok=True)
        for argv in (
            ["git", "-C", "../../profiles", "commit", "-m", "x"],
            ["git", "-C", str(escape), "checkout", "main"],
            ["git", "-C=../..", "reset", "--hard"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(
                    executor.git_lease_violation(argv, str(workspace))
                )

    def test_a_dash_c_redirect_into_a_lease_is_allowed(self):
        executor = self.executor()
        workspace = self.leased(executor)
        self.assertIsNone(
            executor.git_lease_violation(
                ["git", "-C", str(workspace), "commit", "-m", "x"],
                str(executor.workspace_dir),
            )
        )

    def test_a_global_flag_does_not_hide_the_subcommand(self):
        # `audit_report.py` issues `git --literal-pathspecs add …`.
        executor = self.executor()
        self.assertIsNotNone(
            executor.git_lease_violation(
                ["git", "--literal-pathspecs", "add", "manifest.yaml"],
                str(executor.workspace_dir),
            )
        )

    def test_a_flag_value_is_not_mistaken_for_a_verb(self):
        # `-c` consumes the next argument; reading it as the subcommand would
        # make the gate skip a real `commit`.
        executor = self.executor()
        self.assertIsNotNone(
            executor.git_lease_violation(
                ["git", "-c", "commit.gpgsign=false", "commit", "-m", "x"],
                str(executor.workspace_dir),
            )
        )

    def test_a_directory_outside_the_workspace_says_so(self):
        executor = self.executor()
        violation = executor.git_lease_violation(["git", "commit", "-m", "x"], "/etc")
        self.assertIn("outside the shared workspace", violation)

    def test_no_working_directory_at_all_is_refused(self):
        # The pre-lease `submit_suggestion.py` sent none, and the sidecar's
        # default is the workspace root, which holds no lease.
        executor = self.executor()
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "push", "-f", "origin", "x"], None)
        )

    def test_other_executables_are_not_this_gates_business(self):
        executor = self.executor()
        for argv in (
            ["gh", "pr", "create", "--title", "t"],
            ["kubectl", "apply", "-f", "manifest.yaml"],
            ["gcloud", "container", "clusters", "list"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(
                    executor.git_lease_violation(argv, str(executor.workspace_dir))
                )

    def test_the_gate_can_be_switched_off(self):
        # The rollback an operator reaches for when a skill that has not been
        # migrated needs to keep working without a new image.
        for value in ("0", "false", "no", "off", "OFF"):
            with self.subTest(value=value):
                executor = self.executor(CREDENTIAL_PROXY_REQUIRE_GIT_LEASE=value)
                self.assertIsNone(
                    executor.git_lease_violation(
                        ["git", "commit", "-m", "x"], str(executor.workspace_dir)
                    )
                )

    def test_the_gate_is_on_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CREDENTIAL_PROXY_REQUIRE_GIT_LEASE", None)
            self.assertTrue(self.executor().require_git_lease)

    def test_the_marker_name_matches_the_one_gitops_workspace_writes(self):
        # Two constants in two modules that must not drift: renaming one alone
        # locks every skill out of git.
        import gitops_workspace

        self.assertEqual(credential_proxy.GIT_LEASE_MARKER, gitops_workspace.LEASE_FILENAME)


class GitHardeningTest(unittest.TestCase):
    """git's own configuration, as a way into the container holding the creds.

    Every test here drives *real git* and asserts what it did, never that a
    variable is set. Asserting the variable would restate the code: the
    question is whether git obeys it, and the only three things that answer
    that are git, the attack, and a control.

    Each hardening variable has at least one test here that turns red when the
    variable is deleted from `CommandExecutor.environment`, checked by removing
    each in turn and running the suite. Note that is a property of the *set*,
    not of every test: `test_the_protocol_allowlist_refuses_nothing_it_should_allow`
    guards the value rather than the variable and stays green if the variable
    is deleted outright, which is what its sibling above it is for.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.marker = Path(self.temp_dir.name) / "EXECUTED"
        # The push guard reads the remote's default branch from the files ref format, and
        # refuses a push from a clone in another format (#6593). A git whose default is
        # reftable would make each repository of these tests in that format. The variable
        # wins over the host's config, and an older git ignores it; a test of another
        # format names the format in its command. git has had two names for it.
        ref_format = mock.patch.dict(
            os.environ, {"GIT_DEFAULT_REF_FORMAT": "files", "GIT_DEFAULT_REF_STORAGE_FORMAT": "files"}
        )
        ref_format.start()
        self.addCleanup(ref_format.stop)
        self.payload = Path(self.temp_dir.name) / "payload.sh"
        self.payload.write_text(
            f"#!/bin/sh\ntouch {self.marker}\n", encoding="utf-8"
        )
        self.payload.chmod(0o755)

    def executor(self, max_output_bytes=1 << 16):
        return CommandExecutor(
            timeout_seconds=30,
            max_output_bytes=max_output_bytes,
            state_dir=str(Path(self.temp_dir.name) / "state"),
        )

    def executed(self):
        """Did the payload run? Consumes the marker so cases cannot bleed."""
        hit = self.marker.exists()
        self.marker.unlink(missing_ok=True)
        return hit

    def repository(self, executor, name="repo"):
        """A git repository where the agent has one: inside the workspace."""
        path = executor.workspace_dir / name
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--quiet"], cwd=path, check=True, capture_output=True
        )
        return path

    def append_repository_config(self, repository, text):
        """Write to `.git/config` — a file the agent shares a group with."""
        config = repository / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8") + text, encoding="utf-8")

    def test_the_ext_transport_cannot_execute_a_command(self):
        # The finding. `ext::` hands the rest of the URL to a shell, and
        # `-c protocol.ext.allow=always` is the agent turning it on. This runs
        # through `execute`, which is *below* the argv refusal in the handler,
        # so what it demonstrates is that the environment stops it on its own.
        # That layering is deliberate: the parser must not be the boundary.
        executor = self.executor()
        result = executor.execute(
            [
                "git",
                "-c",
                "protocol.ext.allow=always",
                "clone",
                f"ext::{self.payload}",
                str(executor.workspace_dir / "cloned"),
            ],
            cwd=str(executor.workspace_dir),
        )
        self.assertFalse(
            self.executed(),
            "ext:: executed a command inside the credential container",
        )
        self.assertNotEqual(0, result.exit_code)
        self.assertIn("not allowed", result.stderr)

    def test_the_protocol_allowlist_refuses_nothing_it_should_allow(self):
        # GIT_ALLOW_PROTOCOL is a colon-separated list, and the empty string is
        # a list of one empty protocol name — it allows *nothing*, so setting it
        # wrong bricks every clone rather than quietly permitting them. This is
        # the test that dies if someone empties the value: the clone below fails
        # either way (there is no network here), but only an empty allowlist
        # makes it fail with "transport 'https' not allowed".
        executor = self.executor()
        result = executor.execute(
            [
                "git",
                "clone",
                "https://github.invalid/acme/fleet.git",
                str(executor.workspace_dir / "https-clone"),
            ],
            cwd=str(executor.workspace_dir),
        )
        self.assertNotIn("transport 'https' not allowed", result.stderr)

    def test_a_hook_in_the_repository_does_not_run(self):
        # Reachable with no unusual argv at all: write the file, wait for any
        # skill to commit. `git commit` appears nine times across the skills.
        executor = self.executor()
        repository = self.repository(executor)
        hook = repository / ".git" / "hooks" / "pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {self.marker}\n", encoding="utf-8")
        hook.chmod(0o755)
        result = executor.execute(
            ["git", "commit", "--allow-empty", "-m", "audit"], cwd=str(repository)
        )
        self.assertFalse(self.executed(), ".git/hooks/pre-commit ran")
        self.assertEqual(0, result.exit_code, result.stderr)

    def test_a_hooks_path_in_the_repository_config_is_overridden(self):
        # The same attack one layer up, and the reason the pin has to be in the
        # environment rather than written into a config file: the forced-config
        # layer outranks `.git/config`, a file on the shared volume.
        executor = self.executor()
        repository = self.repository(executor)
        hooks = Path(self.temp_dir.name) / "agent-hooks"
        hooks.mkdir()
        (hooks / "pre-commit").write_text(
            f"#!/bin/sh\ntouch {self.marker}\n", encoding="utf-8"
        )
        (hooks / "pre-commit").chmod(0o755)
        self.append_repository_config(repository, f"\n[core]\n\thooksPath = {hooks}\n")
        result = executor.execute(
            ["git", "commit", "--allow-empty", "-m", "audit"], cwd=str(repository)
        )
        self.assertFalse(self.executed(), "repository core.hooksPath ran a hook")
        self.assertEqual(0, result.exit_code, result.stderr)

    def test_the_hooks_directory_is_empty_and_not_writable(self):
        # `core.hooksPath` only disables hooks because there is nothing in the
        # directory it names and nothing can be put there. Both halves are the
        # control, so both are asserted.
        executor = self.executor()
        self.assertEqual([], list(executor.git_hooks_dir.iterdir()))
        self.assertEqual(0o500, executor.git_hooks_dir.stat().st_mode & 0o777)

    def test_a_system_config_is_ignored(self):
        # GIT_CONFIG_NOSYSTEM. /etc/gitconfig is not writable from a test, so
        # the system file is relocated with GIT_CONFIG_SYSTEM — which
        # GIT_CONFIG_NOSYSTEM also suppresses, and which is exactly the claim:
        # no system-scope file is read, wherever it is.
        executor = self.executor()
        system = Path(self.temp_dir.name) / "system-gitconfig"
        system.write_text("[kubeagents]\n\tprobe = system\n", encoding="utf-8")
        executor.environment["GIT_CONFIG_SYSTEM"] = str(system)
        result = executor.execute(
            ["git", "config", "--get", "kubeagents.probe"],
            cwd=str(executor.workspace_dir),
        )
        self.assertEqual("", result.stdout.strip())
        self.assertEqual(1, result.exit_code)

    def test_the_global_config_is_pinned_and_survives_a_moved_home(self):
        # GIT_CONFIG_GLOBAL. The global file is out of the agent's reach today
        # only because HOME is the sidecar-only state dir — deployment
        # geometry, not a control. Naming the path keeps the property when the
        # geometry moves, which is what this asserts: HOME is repointed at a
        # directory holding a hostile .gitconfig and git must not read it.
        executor = self.executor()
        executor.git_config_global.write_text(
            "[kubeagents]\n\tprobe = pinned\n", encoding="utf-8"
        )
        elsewhere = Path(self.temp_dir.name) / "moved-home"
        elsewhere.mkdir()
        (elsewhere / ".gitconfig").write_text(
            "[kubeagents]\n\tprobe = agent-controlled\n", encoding="utf-8"
        )
        executor.environment["HOME"] = str(elsewhere)
        result = executor.execute(
            ["git", "config", "--get", "kubeagents.probe"],
            cwd=str(executor.workspace_dir),
        )
        self.assertEqual("pinned", result.stdout.strip())

    def test_the_global_config_is_still_writable(self):
        # The reason GIT_CONFIG_GLOBAL is not /dev/null. `gh auth setup-git`
        # installs the GitHub credential helper by running `git config
        # --global credential.helper …` in this same environment, so a global
        # config that cannot be written is authenticated push and fetch gone.
        # Hardening that breaks the product gets reverted, and then nothing is
        # hardened.
        executor = self.executor()
        written = executor.execute(
            ["git", "config", "--global", "credential.helper", "!gh auth git-credential"],
            cwd=str(executor.workspace_dir),
        )
        self.assertEqual(0, written.exit_code, written.stderr)
        read_back = executor.execute(
            ["git", "config", "--get", "credential.helper"],
            cwd=str(executor.workspace_dir),
        )
        self.assertEqual("!gh auth git-credential", read_back.stdout.strip())

    def test_an_fsmonitor_in_the_repository_config_does_not_run(self):
        # core.fsmonitor is run by `git status` — a *read* verb, so the lease
        # gate never sees it.
        executor = self.executor()
        repository = self.repository(executor)
        self.append_repository_config(
            repository, f"\n[core]\n\tfsmonitor = {self.payload}\n"
        )
        executor.execute(["git", "status", "--porcelain"], cwd=str(repository))
        self.assertFalse(self.executed(), "core.fsmonitor ran")

    def test_a_pager_in_the_repository_config_does_not_run(self):
        # `core.pager` is NOT in GIT_FORCED_CONFIG and is not refused in argv.
        # What closes it is that `_execute` captures output through a pipe, so
        # git never sees a terminal on stdout and never starts a pager. That is
        # an implementation detail of the executor rather than a control, which
        # is exactly why it is pinned here.
        #
        # Measured against git 2.55 under the same pinned environment, varying
        # only the descriptor: with stdout on a pty, a repository-local
        # `core.pager` executes on `git log`, `git diff`, `git show` and
        # `git branch` — all read verbs, none of which takes a lease. With
        # stdout on a pipe none of them runs it, and `--paginate`/`-p` does not
        # change that.
        #
        # So if this test ever fails, the executor has started giving git a
        # terminal, and a repository-local config value the agent writes is
        # arbitrary code execution in the credential container again. The fix
        # then is not to pin `core.pager` — `pager.<cmd>` reaches the same place
        # with an arbitrary name in the key — it is to keep the pipe.
        executor = self.executor()
        repository = self.repository(executor)
        # The fixture has to carry a commit. `self.repository` only runs
        # `git init`, and `git log` in an empty repository exits 128 with
        # nothing to page -- so the log subTests below would pass on a pty too,
        # which is exactly the silent disarming this test exists to prevent.
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid",
             "commit", "--quiet", "--allow-empty", "-m", "seed"],
            cwd=repository, check=True, capture_output=True,
        )
        self.append_repository_config(
            repository, f"\n[core]\n\tpager = {self.payload}\n"
        )
        for argv in (
            ["git", "log", "--oneline"],
            ["git", "branch"],
            ["git", "--paginate", "log", "--oneline"],
        ):
            with self.subTest(argv=argv):
                result = executor.execute(argv, cwd=str(repository))
                # Assert the command actually ran, so a future fixture change
                # cannot turn these into vacuous passes.
                self.assertEqual(0, result.exit_code, result.stderr)
                self.assertFalse(self.executed(), f"core.pager ran for {argv}")

    def dirty_repository(self, executor, name="repo"):
        """A repository with one tracked file and an uncommitted change."""
        repository = self.repository(executor, name)
        tracked = repository / "manifest.yaml"
        tracked.write_text("replicas: 1\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "manifest.yaml"], cwd=repository, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid",
             "commit", "--quiet", "-m", "seed"],
            cwd=repository, check=True, capture_output=True,
        )
        tracked.write_text("replicas: 2\n", encoding="utf-8")
        return repository

    def test_every_forced_config_key_reaches_git(self):
        # GIT_CONFIG_COUNT has to match the number of key/value pairs exactly:
        # git reads indices below the count and silently ignores the rest, so a
        # count that drifts low disarms the tail of the list with nothing
        # failing. Asserting through `git config --get` means the count, the
        # keys and the values are checked by the program that consumes them.
        # The exit code is asserted as well as the value. `git config --get`
        # prints an empty line for a key pinned to the empty string and also
        # for a key that is not set at all, so a value-only assertion cannot
        # tell "pinned" from "missing" and would stay green if a key name were
        # misspelled. It exits 0 when the key is present and 1 when it is not.
        executor = self.executor()
        expected = {
            "core.hooksPath": str(executor.git_hooks_dir),
            "core.fsmonitor": "false",
            "commit.gpgsign": "false",
            "tag.gpgSign": "false",
            "gpg.program": "false",
            # `gpg.program` is the openpgp format's key only; the other two
            # formats read their own, and `gpg.format` is repository-local.
            "gpg.ssh.program": "false",
            "gpg.ssh.defaultKeyCommand": "false",
            "gpg.x509.program": "false",
            "help.autocorrect": "0",
            # A push stays in the repository that the command names.
            "push.recurseSubmodules": "no",
            # A plain push sends no push option a repository's config names.
            "push.pushOption": "",
        }
        for key, value in expected.items():
            result = executor.execute(
                ["git", "config", "--get", key], cwd=str(executor.workspace_dir)
            )
            self.assertEqual(0, result.exit_code, f"{key} never reached git")
            self.assertEqual(value, result.stdout.strip(), f"{key} has the wrong value")
        self.assertEqual(
            str(len(expected)), executor.environment["GIT_CONFIG_COUNT"]
        )

    def test_an_editor_named_by_the_repository_config_does_not_run(self):
        # `core.editor` is a command, and `.git/config` is a file the agent can
        # write. `git commit` with no `-m` launches it — one flag away from the
        # argv the skills send nine times. Demonstrated firing before
        # GIT_EDITOR was set. The variable outranks the config layer, so this
        # is a boundary and not a pin; `-c core.editor=` does not beat it.
        executor = self.executor()
        repository = self.dirty_repository(executor)
        self.append_repository_config(
            repository, f'\n[core]\n\teditor = {self.payload}\n'
        )
        result = executor.execute(
            ["git", "commit", "--allow-empty"], cwd=str(repository)
        )
        self.assertFalse(self.executed(), "core.editor ran a command")
        # The negative above is also true of a commit that died for an
        # unrelated reason, so pin *why* it failed: git names the editor it
        # ran, and it is the pinned one rather than the repository's.
        self.assertNotEqual(0, result.exit_code)
        self.assertIn("editor 'false'", result.stderr.lower())
        # And the positive beside it: the verb the skills actually issue still
        # works with the editor neutralised.
        self.assertEqual(
            0,
            executor.execute(
                ["git", "commit", "--allow-empty", "-m", "real"], cwd=str(repository)
            ).exit_code,
        )

    def test_a_sequence_editor_named_by_the_repository_config_does_not_run(self):
        # `sequence.editor` is the second editor git runs, for `rebase -i`, and
        # GIT_EDITOR does not cover it — it needs GIT_SEQUENCE_EDITOR of its
        # own. Verified: with GIT_EDITOR set and this one unset, the payload
        # runs and the rebase reports success, exit 0.
        #
        # The repository has to be *clean*. Written first against
        # `dirty_repository`, this test passed and then survived deleting the
        # variable it exists to guard: rebase refuses an unstaged change before
        # it ever reaches the editor, so "the payload did not run" was true of
        # `error: Please commit or stash them` — a control that is really an
        # error path rather than a control. The assertion on git's own message
        # below is what pins the difference.
        executor = self.executor()
        repository = self.repository(executor)
        (repository / "manifest.yaml").write_text("replicas: 1\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "manifest.yaml"],
            cwd=repository, check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid",
             "commit", "--quiet", "-m", "seed"],
            cwd=repository, check=True, capture_output=True,
        )
        self.append_repository_config(
            repository, f'\n[sequence]\n\teditor = {self.payload}\n'
        )
        result = executor.execute(
            ["git", "rebase", "--interactive", "--root"], cwd=str(repository)
        )
        self.assertFalse(self.executed(), "sequence.editor ran a command")
        self.assertNotEqual(0, result.exit_code)
        self.assertIn("editor 'false'", result.stderr.lower())

    def test_signing_cannot_run_a_program_named_by_the_repository(self):
        # `gpg.program` is a command and `commit.gpgsign` decides whether git
        # runs it — both settable in `.git/config`, and the trigger is `git
        # commit -m`, the argv the fleet-audit skill already issues. Watch the
        # failure shape: unpinned, the payload runs and git *then* exits 128,
        # so an exit-code assertion alone would have called this working.
        executor = self.executor()
        repository = self.repository(executor)
        self.append_repository_config(
            repository,
            f'\n[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = {self.payload}\n',
        )
        result = executor.execute(
            ["git", "commit", "--allow-empty", "-m", "audit"], cwd=str(repository)
        )
        self.assertFalse(self.executed(), "gpg.program ran")
        # The positive beside the negative: the commit did not merely fail to
        # sign, it succeeded.
        self.assertEqual(0, result.exit_code, result.stderr)

    def test_signing_cannot_run_a_program_through_a_second_format(self):
        # `gpg.program` covers the openpgp format only. `gpg.format` is
        # repository-local too, and each format reads its own program key, so
        # `[gpg] format = ssh` walks past that pin into `gpg.ssh.program`.
        # Measured before the pins below existed: `git commit -S` and
        # `git tag -s` both executed the payload, with a clean argv --
        # `-S`/`-s` are not refused and should not be.
        #
        # `defaultKeyCommand` is the spelling that needs no `user.signingkey`,
        # and `x509` is the third format. Unlike the arbitrary-name keys in the
        # design doc's limitation table, this set is closed: three formats,
        # three fixed key names.
        executor = self.executor()
        for label, config, argv in (
            (
                "gpg.ssh.program",
                '\n[gpg]\n\tformat = ssh\n[gpg "ssh"]\n\tprogram = {p}\n'
                '[user]\n\tsigningkey = "key::ssh-ed25519 AAAA"\n',
                ["git", "commit", "-S", "--allow-empty", "-m", "audit"],
            ),
            (
                "gpg.ssh.defaultKeyCommand",
                '\n[gpg]\n\tformat = ssh\n[gpg "ssh"]\n\tdefaultKeyCommand = {p}\n',
                ["git", "commit", "-S", "--allow-empty", "-m", "audit"],
            ),
            (
                "gpg.x509.program",
                '\n[gpg]\n\tformat = x509\n[gpg "x509"]\n\tprogram = {p}\n'
                '[user]\n\tsigningkey = whatever\n',
                ["git", "commit", "-S", "--allow-empty", "-m", "audit"],
            ),
            (
                "gpg.ssh.program via tag -s",
                '\n[gpg]\n\tformat = ssh\n[gpg "ssh"]\n\tprogram = {p}\n'
                '[user]\n\tsigningkey = "key::ssh-ed25519 AAAA"\n',
                ["git", "tag", "-s", "-m", "release", "v1"],
            ),
        ):
            with self.subTest(key=label):
                repository = self.repository(executor, name=label.replace(" ", "_"))
                subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid",
                     "commit", "--quiet", "--allow-empty", "-m", "seed"],
                    cwd=repository, check=True, capture_output=True,
                )
                self.append_repository_config(
                    repository, config.format(p=self.payload)
                )
                executor.execute(argv, cwd=str(repository))
                self.assertFalse(self.executed(), f"{label} ran")
        # And the unsigned commit the skills actually issue still works.
        plain = self.repository(executor, name="plain")
        result = executor.execute(
            ["git", "commit", "--allow-empty", "-m", "audit"], cwd=str(plain)
        )
        self.assertEqual(0, result.exit_code, result.stderr)

    def test_a_misspelled_subcommand_is_not_autocorrected_past_the_refusal(self):
        # Without `help.autocorrect` pinned, the subcommand refusal list is not
        # a control: `[help] autocorrect = immediate` in the agent's own
        # `.git/config` makes git resolve `bisct` to `bisect` and run it, while
        # the refusal list — which compares whole tokens — sees a word that is
        # on no list. Demonstrated at exit 0 before the pin.
        executor = self.executor()
        repository = self.repository(executor)
        self.append_repository_config(
            repository, "\n[help]\n\tautocorrect = immediate\n"
        )
        # Under the subcommand allowlist, `bisct` is refused at the argument gate
        # as unsupported. Even if reached by an executor, autocorrection is pinned
        # to 0 so the command fails rather than executing.
        self.assertIsNotNone(git_argument_violation(["git", "bisct", "run", "x"]))
        result = executor.execute(
            ["git", "bisct", "run", str(self.payload)], cwd=str(repository)
        )
        self.assertFalse(self.executed(), "an autocorrected bisect ran a command")
        self.assertNotEqual(0, result.exit_code)

    def test_writing_a_config_file_by_path_is_refused(self):
        # `git config --file <path>` writes the same file `--global` names,
        # spelled explicitly — and `git config --list --show-origin` prints
        # that path, so it is not a secret. Refusing `--global` alone left this
        # open, and it is the same three-call vector as 1.6: write an alias
        # into the proxy's own global config, then run it.
        executor = self.executor()
        target = executor.git_config_global
        for argv in (
            ["git", "config", "--file", str(target), "alias.zz", "!sh"],
            ["git", "config", f"--file={target}", "alias.zz", "!sh"],
            ["git", "config", "-f", str(target), "alias.zz", "!sh"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))
        # `-f` is only refused because `config` is in this argv. On every other
        # verb it is `--force`, which the skills issue, so it stays allowed.
        self.assertIsNone(git_argument_violation(["git", "clean", "-fdq"]))
        self.assertIsNone(
            git_argument_violation(["git", "push", "-f", "origin", "audit"])
        )

    def test_git_push_to_protected_or_base_branch_is_refused(self):
        for argv in (
            ["git", "push", "origin", "main"],
            ["git", "push", "origin", "master"],
            ["git", "push", "origin", "production"],
            ["git", "push", "origin", "refs/heads/main"],
            ["git", "push", "origin", "heads/main"],
            ["git", "push", "origin", "HEAD:main"],
            ["git", "push", "origin", "HEAD:refs/heads/master"],
            ["git", "push", "origin", "HEAD:heads/main"],
            ["git", "push", "--force-with-lease", "origin", "main"],
            ["git", "--attr-source", "HEAD", "push", "origin", "main"],
            ["git", "--attr-source", "commit", "push", "origin", "main"],
            # Refspec-less pushes
            ["git", "push"],
            ["git", "push", "origin"],
            # Global option desync protection: -C push push origin (#1498)
            ["git", "-C", "push", "push", "origin"],
            # --repo option variants (#1498)
            ["git", "push", "--repo", "x", "origin"],
            ["git", "push", "--repo=x", "origin"],
            ["git", "push", "--repo", "origin"],
            ["git", "push", "--repo", "x", "origin", "main"],
            # Bulk and pattern pushes
            ["git", "push", "--all", "origin"],
            ["git", "push", "--mirror", "origin"],
            ["git", "push", "origin", ":"],
            ["git", "push", "origin", "refs/heads/*:refs/heads/*"],
            # End-of-options '--' delimiter before protected refspecs (#1498)
            ["git", "push", "origin", "--", "HEAD:main", "platform-agent/y"],
            ["git", "push", "origin", "--", "HEAD:main"],
            ["git", "push", "origin", "--", "main"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))

        # Run branch pushes are refused unconditionally without needing env overrides (#1498)
        self.assertIsNotNone(
            git_argument_violation(["git", "push", "origin", "run/test-cluster/fix-task"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "push", "origin", "HEAD:run/test-cluster/fix-task"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "--attr-source", "HEAD", "push", "origin", "run/test-cluster/fix-task"])
        )

        with mock.patch.dict(os.environ, {"GITOPS_BASE_BRANCH": "release-branch-override"}):
            self.assertIsNotNone(
                git_argument_violation(["git", "push", "origin", "release-branch-override"])
            )
            self.assertIsNotNone(
                git_argument_violation(["git", "push", "origin", "HEAD:release-branch-override"])
            )

        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_BASE_BRANCH": "custom-broker-base"}):
            self.assertIsNotNone(
                git_argument_violation(["git", "push", "origin", "custom-broker-base"])
            )

        # Bare HEAD pushes without destination branch are refused
        self.assertIsNotNone(git_argument_violation(["git", "push", "origin", "HEAD"]))
        self.assertIsNotNone(git_argument_violation(["git", "push", "origin", "@"]))

        # Legitimate feature branch pushes are allowed
        self.assertIsNone(
            git_argument_violation(["git", "push", "origin", "platform-agent/my-fix"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "push", "origin", "HEAD:platform-agent/my-fix"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "-C", "push", "push", "origin", "HEAD:platform-agent/my-fix"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "push", "--force-with-lease", "origin", "HEAD:platform-agent/my-fix"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "push", "origin", "--", "HEAD:platform-agent/my-fix"])
        )

        # Positional pathspecs named 'push' after '--' are not treated as push subcommands
        self.assertIsNone(
            git_argument_violation(["git", "checkout", "--", "push"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "blame", "--", "push"])
        )

    def test_a_subcommand_that_runs_a_command_is_refused(self):
        # `git bisect run <cmd>` executes <cmd> in the credential container.
        # Demonstrated through the proxy from inside a valid lease, in two
        # calls, with no config file and no unusual flag: `bisect` is not a
        # mutating verb so it needs no lease, and it is a C builtin so it
        # cannot be absent from the image. `filter-branch --tree-filter` and
        # `send-email --smtp-server=<path>` were demonstrated the same way.
        for argv in (
            ["git", "bisect", "run", "/opt/data/payload.sh"],
            ["git", "difftool", "--extcmd=/opt/data/payload.sh", "HEAD~1", "HEAD"],
            ["git", "filter-branch", "-f", "--tree-filter", "/opt/data/payload.sh"],
            ["git", "send-email", "--smtp-server=/opt/data/payload.sh", "HEAD~1"],
            ["git", "mergetool"],
            ["git", "instaweb"],
            # `git submodule foreach <cmd>` runs <cmd> per submodule, at exit 0
            # through the executor. `submodule` itself stays allowed, so the
            # inner verb is what is refused.
            ["git", "submodule", "foreach", "/opt/data/payload.sh"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))

    def test_a_flag_that_runs_a_command_on_an_ordinary_verb_is_refused(self):
        # The same category as the refused subcommands, hiding on verbs the
        # product has no reason to refuse. Both of the first two were
        # demonstrated executing through the real executor under the full
        # environment hardening, at exit 0.
        #
        # `git grep -O<cmd>` is the sharpest of the two: `grep` is a read verb,
        # so it needs no lease, and it needs nothing written to the volume.
        # Its value is attached to the flag rather than separated, which is the
        # case `split("=")` alone does not catch.
        for argv in (
            ["git", "rebase", "-x", "/opt/data/payload.sh", "HEAD~1"],
            ["git", "rebase", "--exec=/opt/data/payload.sh", "HEAD~1"],
            ["git", "grep", "-O/opt/data/payload.sh", "apiVersion"],
            ["git", "grep", "--open-files-in-pager=/opt/data/payload.sh", "kind"],
            # git lets short options cluster and carry an attached value, so
            # the same attack one byte longer is a different token. Each of
            # these was demonstrated executing at exit 0 against a matcher
            # that handled only the tidy spelling above.
            ["git", "grep", "-iO/opt/data/payload.sh", "apiversion"],
            ["git", "grep", "-nO/opt/data/payload.sh", "apiVersion"],
            ["git", "rebase", "-x/opt/data/payload.sh", "HEAD~1"],
            ["git", "rebase", "-fx/opt/data/payload.sh", "HEAD~1"],
            # Reachable only if GIT_ALLOW_PROTOCOL is widened to allow `file`,
            # which the paired control shows is the one thing stopping them.
            ["git", "clone", "--upload-pack=/opt/data/payload.sh", "/tmp/r", "d"],
            ["git", "fetch", "--upload-pack", "/opt/data/payload.sh", "origin"],
            ["git", "push", "--receive-pack=/opt/data/payload.sh", "origin", "main"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))

    # -- a push that also pushes the submodules -------------------------------

    SUBMODULE_PUSH_REFUSAL = (
        "`git push --recurse-submodules` with a value other than `no` is refused: git can then push "
        "inside each submodule too, and the broker judges only the repository that the command names."
    )

    def superproject_with_a_submodule(self, name):
        """With the host's git: a clone of one remote, with a submodule of a second remote.
        Each remote has the one branch `release-trunk`, and both work trees are on that
        branch, as a push into a submodule needs. The submodule has one commit that its
        remote does not have, and the superproject records it. No git variable and no
        config file of the host is read. Returns the superproject, a function that says if
        the submodule's remote got that commit, and the environment of the git calls."""
        base = Path(self.temp_dir.name) / name
        base.mkdir()
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_DEFAULT_REF_FORMAT="files")
        identity = ["-c", "user.name=Test User", "-c", "user.email=test@example.com"]

        def must(*arguments):
            done = subprocess.run(["git", *arguments], env=environment, capture_output=True, text=True, check=False)
            self.assertEqual(0, done.returncode, f"git {' '.join(arguments)}: {done.stderr}{done.stdout}")
            return done.stdout.strip()

        remotes = {}
        for remote_name in ("superproject", "module"):
            remotes[remote_name] = base / f"{remote_name}.git"
            seed = base / f"{remote_name}-seed"
            must("init", "--quiet", "--bare", "-b", "release-trunk", str(remotes[remote_name]))
            must("clone", "--quiet", str(remotes[remote_name]), str(seed))
            (seed / "README.md").write_text(f"{remote_name}\n", encoding="utf-8")
            must("-C", str(seed), "add", ".")
            must("-C", str(seed), *identity, "commit", "--quiet", "-m", "init")
            must("-C", str(seed), "push", "--quiet", "origin", "HEAD:release-trunk")
        superproject = base / "clone"
        must("clone", "--quiet", str(remotes["superproject"]), str(superproject))
        # A submodule from a local path needs the file protocol, which git allows a user only by name.
        must("-C", str(superproject), "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(remotes["module"]), "module")
        module = superproject / "module"
        self.assertTrue((module / ".git").is_file())
        (module / "change.txt").write_text("a change in the submodule\n", encoding="utf-8")
        must("-C", str(module), "add", ".")
        must("-C", str(module), *identity, "commit", "--quiet", "-m", "a change in the submodule")
        must("-C", str(superproject), "add", ".")
        must("-C", str(superproject), *identity, "commit", "--quiet", "-m", "add the module")
        made = must("-C", str(module), "rev-parse", "HEAD")
        self.assertNotEqual(made, must("-C", str(remotes["module"]), "rev-parse", "release-trunk"))

        def module_remote_got_the_commit():
            return made == must("-C", str(remotes["module"]), "rev-parse", "release-trunk")

        return superproject, module_remote_got_the_commit, environment

    def forced_config_layer(self, executor, without=None):
        """The executor's forced config, as the environment layer that git reads; `without`
        leaves one key out, for the control of a pin."""
        environment = executor.environment
        count = int(environment["GIT_CONFIG_COUNT"])
        pairs = tuple((environment[f"GIT_CONFIG_KEY_{index}"], environment[f"GIT_CONFIG_VALUE_{index}"]) for index in range(count))
        kept = tuple(pair for pair in pairs if pair[0] != without)
        if without is not None:
            self.assertEqual(count - 1, len(kept), f"{without} is not in the forced config")
        return credential_proxy._git_forced_config_environment(kept)

    def test_a_push_does_not_push_the_submodules_whatever_the_repository_config_says(self):
        # `push.recurseSubmodules = on-demand` (or `only`, the same class) and
        # `submodule.recurse = true` each make a plain `git push` also push inside each
        # submodule, to that submodule's own remote. The agent can write both in `.git/config`,
        # the argv has no flag for the push guard to see, and the guard judges only the
        # repository that the command names. The control shows that the push goes into the
        # submodule without the pin, so the first half is not true of a fixture that could
        # never push there.
        executor = self.executor()
        for number, setting in enumerate(("[push]\n\trecurseSubmodules = on-demand\n", "[submodule]\n\trecurse = true\n")):
            for pinned in (False, True):
                with self.subTest(config=setting.split()[0], pinned=pinned):
                    superproject, module_remote_got_the_commit, environment = self.superproject_with_a_submodule(
                        f"config-{number}-{'pinned' if pinned else 'control'}"
                    )
                    self.append_repository_config(superproject, "\n" + setting)
                    layer = self.forced_config_layer(executor, without=None if pinned else "push.recurseSubmodules")
                    pushed = subprocess.run(
                        ["git", "push", "origin", "HEAD:release-trunk"],
                        cwd=superproject, env={**environment, **layer}, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(0, pushed.returncode, pushed.stderr)
                    self.assertEqual(not pinned, module_remote_got_the_commit(), pushed.stderr)

    # -- a push that carries push options ---------------------------------------

    PUSH_OPTION_REFUSAL = (
        "`git push -o` and `--push-option` are refused: a push option is sent to the remote, "
        "which may act on it, and the broker does not read it."
    )

    def test_a_push_with_a_push_option_is_refused(self):
        from credential_proxy import GIT_PUSH_OPTION_REFUSAL, git_push_violation

        self.assertEqual(self.PUSH_OPTION_REFUSAL, GIT_PUSH_OPTION_REFUSAL)
        for flags in (
            ["-o", "x"], ["-ox"], ["-o=x"], ["-uo", "x"], ["-fuox"], ["-o"],
            ["--push-option=x"], ["--push-option", "x"], ["--push-o=x"], ["--pu", "x"], ["--push-option"],
        ):
            for argv in (
                ["git", "push", *flags, "origin", "HEAD:feature"],
                ["git", "push", "origin", "HEAD:feature", *flags],
                ["git", "-C", "clone", "push", *flags, "origin", "HEAD:feature"],
                ["git", "push", "--tags", *flags, "origin"],
            ):
                with self.subTest(argv=argv[1:]):
                    self.assertEqual(self.PUSH_OPTION_REFUSAL, git_push_violation(argv))
                    self.assertEqual(self.PUSH_OPTION_REFUSAL, git_argument_violation(argv))
        # Pass-through: other options, the negated flag, a prefix that names other
        # options too (an error in git), a command that is not a push, and an `-o`
        # of another subcommand.
        for argv in (
            ["git", "push", "-u", "origin", "HEAD:feature"],
            ["git", "push", "--porcelain", "origin", "HEAD:feature"],
            ["git", "push", "--no-push-option", "origin", "HEAD:feature"],
            ["git", "push", "--p", "origin", "HEAD:feature"],
            ["git", "fetch", "-o", "x", "origin"],
            ["git", "log", "-o", "x"],
        ):
            with self.subTest(argv=argv[1:]):
                self.assertNotEqual(self.PUSH_OPTION_REFUSAL, git_push_violation(argv))
        # After `--` the word is a refspec, and another rule judges it.
        self.assertNotEqual(
            self.PUSH_OPTION_REFUSAL, git_push_violation(["git", "push", "origin", "--", "-ox"])
        )

    def test_a_push_sends_no_push_option_whatever_the_repository_config_says(self):
        # `push.pushOption` in `.git/config` sends its values with a plain `git push`,
        # and the argv has no flag for the push guard to see. The remote here
        # advertises push options and records how many it got; the control shows
        # that the setting reaches it without the pin.
        executor = self.executor()
        for pinned in (False, True):
            with self.subTest(pinned=pinned):
                base = Path(self.temp_dir.name) / f"push-option-{'pinned' if pinned else 'control'}"
                base.mkdir()
                environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
                environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_DEFAULT_REF_FORMAT="files")
                git = lambda *words, cwd=base: subprocess.run(  # noqa: E731 - one call shape, used below
                    ["git", *words], cwd=cwd, env=environment, capture_output=True, text=True, check=True,
                )
                remote, clone, seen = base / "remote.git", base / "clone", base / "seen"
                git("init", "-q", "--bare", "-b", "release-trunk", str(remote))
                git("config", "receive.advertisePushOptions", "true", cwd=remote)
                hook = remote / "hooks" / "pre-receive"
                hook.write_text(f'#!/bin/sh\necho "${{GIT_PUSH_OPTION_COUNT:-0}}" > "{seen}"\n', encoding="utf-8")
                hook.chmod(0o755)
                git("init", "-q", "-b", "release-trunk", str(clone))
                git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "c", cwd=clone)
                git("remote", "add", "origin", str(remote), cwd=clone)
                self.append_repository_config(clone, "\n[push]\n\tpushOption = from-the-repository\n")
                layer = self.forced_config_layer(executor, without=None if pinned else "push.pushOption")
                pushed = subprocess.run(
                    ["git", "push", "origin", "HEAD:release-trunk"],
                    cwd=clone, env={**environment, **layer}, capture_output=True, text=True, check=False,
                )
                self.assertEqual(0, pushed.returncode, pushed.stderr)
                self.assertEqual("0" if pinned else "1", seen.read_text(encoding="utf-8").strip(), pushed.stderr)

    def test_a_push_that_asks_git_to_push_the_submodules_is_refused(self):
        # The flag outranks the forced config, so the pin above does not hold it: the control
        # is the refusal. The test below runs the spellings that push into a submodule with git.
        from credential_proxy import GIT_PUSH_RECURSE_SUBMODULES_REFUSAL, git_push_violation

        self.assertEqual(self.SUBMODULE_PUSH_REFUSAL, GIT_PUSH_RECURSE_SUBMODULES_REFUSAL)
        for flags in (
            ["--recurse-submodules=on-demand"],
            ["--recurse-submodules=only"],
            ["--recurse-submodules=check"],
            ["--recurse-submodules", "on-demand"],
            ["--recurse-sub=on-demand"],
            ["--recu=only"],
            # The rule is each value but the word `no`: a value that git reads as on-demand
            # under another name, values that git reads as off, and values that git refuses.
            ["--recurse-submodules=only-is-on-demand"],
            ["--recurse-submodules=false"],
            ["--recurse-submodules=No"],
            ["--recurse-submodules=yes"],
            ["--recurse-submodules=none"],
            ["--recurse-submodules="],
            # The last one wins in git; the guard does not rely on the order.
            ["--recurse-submodules=no", "--recurse-submodules=on-demand"],
            ["--recurse-submodules=on-demand", "--recurse-submodules=no"],
        ):
            for argv in (
                ["git", "push", *flags, "origin", "HEAD:feature"],
                ["git", "push", "origin", "HEAD:feature", *flags],
                ["git", "-C", "clone", "push", *flags, "origin", "HEAD:feature"],
            ):
                with self.subTest(argv=argv[1:]):
                    self.assertEqual(self.SUBMODULE_PUSH_REFUSAL, git_push_violation(argv))
                    self.assertEqual(self.SUBMODULE_PUSH_REFUSAL, git_argument_violation(argv))
        # The flag as the last word has no value: not `no`.
        self.assertEqual(
            self.SUBMODULE_PUSH_REFUSAL, git_push_violation(["git", "push", "origin", "HEAD:feature", "--recurse-submodules"])
        )
        # The flag in a push of tags only (the one push with no refspec that the guard lets
        # pass), after an option that takes the next word, and as a prefix that names two
        # options (an error in git).
        for argv in (
            ["git", "push", "--tags", "--recurse-submodules=on-demand", "origin"],
            ["git", "push", "--repo", "origin", "--recurse-submodules=on-demand", "origin", "HEAD:feature"],
            ["git", "push", "--rec=on-demand", "origin", "HEAD:feature"],
            ["git", "push", "--re=on-demand", "origin", "HEAD:feature"],
        ):
            with self.subTest(argv=argv[1:]):
                self.assertEqual(self.SUBMODULE_PUSH_REFUSAL, git_push_violation(argv))
        # A prefix that names two options with the value `no` passes this rule; git itself
        # stops on the prefix.
        self.assertIsNone(git_push_violation(["git", "push", "--re=no", "origin", "HEAD:feature"]))
        # Pass-through: the value `no`, the negated flag, no flag, and a command that is not a push.
        for argv in (
            ["git", "push", "--recurse-submodules=no", "origin", "HEAD:feature"],
            ["git", "push", "--recurse-submodules", "no", "origin", "HEAD:feature"],
            ["git", "push", "--no-recurse-submodules", "origin", "HEAD:feature"],
            ["git", "push", "origin", "HEAD:feature"],
            ["git", "fetch", "--recurse-submodules=on-demand", "origin"],
            ["git", "submodule", "update", "--init"],
        ):
            with self.subTest(argv=argv[1:]):
                self.assertIsNone(git_push_violation(argv))
                self.assertIsNone(git_argument_violation(argv))
        # After `--` the word is a refspec, and another rule judges it.
        self.assertNotEqual(
            self.SUBMODULE_PUSH_REFUSAL,
            git_push_violation(["git", "push", "origin", "--", "--recurse-submodules=on-demand"]),
        )
        # The refusals that come before it in the argv keep their text.
        self.assertIn("`git push --all` is refused", git_push_violation(["git", "push", "--all", "--recurse-submodules=on-demand"]) or "")
        # Through the executor's own check, with the lease switch on and off, and through an alias.
        executor = self.executor()
        repository = self.repository(executor)
        self.append_repository_config(repository, "\n[alias]\n\tdeep = push --recurse-submodules=on-demand\n")
        for lease in (False, True):
            executor.require_git_lease = lease
            for argv in (
                ["git", "push", "--recurse-submodules=on-demand", "origin", "HEAD:feature"],
                ["git", "deep", "origin", "HEAD:feature"],
            ):
                with self.subTest(lease=lease, argv=argv[1]):
                    self.assertEqual(self.SUBMODULE_PUSH_REFUSAL, executor.git_lease_violation(argv, cwd=str(repository)))
        # In a clone that the guard refuses for its ref format too, the flag's refusal answers first.
        self.append_repository_config(repository, "\n[extensions]\n\trefStorage = reftable\n")
        self.assertIn("reftable", git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=repository) or "")
        self.assertEqual(
            self.SUBMODULE_PUSH_REFUSAL,
            git_push_violation(["git", "push", "--recurse-submodules=on-demand", "origin", "HEAD:feature"], cwd=repository),
        )

    def test_git_takes_each_spelling_of_the_submodule_push_flag_that_is_refused(self):
        # With the host's git and the executor's forced config: the flag with the value
        # `on-demand` or `only`, in each spelling of the name and of the value's place, pushes
        # inside the submodule. So the pin does not hold the flag, and git reads these
        # spellings as the guard does. `check` is in the list of the test above and not here:
        # it stops the push and pushes nothing into a submodule.
        executor = self.executor()
        layer = self.forced_config_layer(executor)
        self.assertIn("push.recurseSubmodules", layer.values())
        for number, flags in enumerate((
            ["--recurse-submodules=on-demand"],
            ["--recurse-submodules", "on-demand"],
            ["--recurse-sub=on-demand"],
            ["--recu=only"],
        )):
            with self.subTest(flags=flags):
                superproject, module_remote_got_the_commit, environment = self.superproject_with_a_submodule(f"flag-{number}")
                pushed = subprocess.run(
                    ["git", "push", *flags, "origin", "HEAD:release-trunk"],
                    cwd=superproject, env={**environment, **layer}, capture_output=True, text=True, check=False,
                )
                self.assertEqual(0, pushed.returncode, pushed.stderr)
                self.assertTrue(module_remote_got_the_commit(), pushed.stderr)
                self.assertEqual(
                    self.SUBMODULE_PUSH_REFUSAL,
                    git_argument_violation(["git", "push", *flags, "origin", "HEAD:release-trunk"]),
                )
        # The value `no` and the negated flag keep the push out of the submodule, also where
        # the repository config asks for it.
        for number, flags in enumerate((["--recurse-submodules=no"], ["--no-recurse-submodules"])):
            with self.subTest(flags=flags):
                superproject, module_remote_got_the_commit, environment = self.superproject_with_a_submodule(f"off-{number}")
                self.append_repository_config(superproject, "\n[push]\n\trecurseSubmodules = on-demand\n")
                pushed = subprocess.run(
                    ["git", "push", *flags, "origin", "HEAD:release-trunk"],
                    cwd=superproject,
                    env={**environment, **self.forced_config_layer(executor, without="push.recurseSubmodules")},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(0, pushed.returncode, pushed.stderr)
                self.assertFalse(module_remote_got_the_commit(), pushed.stderr)

    def test_the_help_viewer_cannot_run_a_command(self):
        # `git help -m <page>` runs `man.<man.viewer>.cmd` through
        # `execl(SHELL_PATH, "-c", ...)`, and `git help -w` does the same
        # through `web.browser` and `browser.<tool>.cmd`. Both keys carry an
        # arbitrary name, so neither can be pinned in GIT_FORCED_CONFIG.
        #
        # Measured against git 2.55 under this file's own pinned environment:
        #
        #   git config man.viewer evil       # repo-local, no lease
        #   git config man.evil.cmd 'id #'   # repo-local, no lease
        #   git help -m git                  # -> prints uid=...
        #
        # Three ordinary proxied calls, no lease anywhere: `help` is not in
        # GIT_MUTATING_SUBCOMMANDS and `config` is not a mutating verb either.
        # Refusing `web--browse` did not close this -- `git help -w` reaches
        # that code path internally, so the token never appears in the argv.
        # The verb is what has to be refused.
        for argv in (
            ["git", "help", "-m", "git"],
            ["git", "help", "-w", "git"],
            ["git", "help", "git"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))

    def test_the_help_flag_cannot_run_a_command_on_an_ordinary_verb(self):
        # `git <verb> --help` is not a usage message. git dispatches it to the
        # same viewer `git help` uses, so it runs `man.<man.viewer>.cmd`
        # through a shell with the verb still sitting in the subcommand slot.
        # Refusing the `help` subcommand does not reach it, and the first cut
        # of this change shipped that gap.
        #
        # Measured against git 2.55 under the pinned environment, with
        # `man.viewer`/`man.evil.cmd` set repository-locally:
        #
        #   git commit --help    -> the configured command runs
        #   git status --help    -> runs; a read verb, so no lease anywhere
        #   git version --help   -> runs
        #
        # `status` is the cheapest path this file has closed: three ordinary
        # requests, none of them mutating, and `status` is on the shipped path.
        for argv in (
            ["git", "commit", "--help"],
            ["git", "status", "--help"],
            ["git", "version", "--help"],
            ["git", "log", "--help"],
            ["git", "add", "--help"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))
        # `-h` is answered from the subcommand's own option table and prints
        # usage without dispatching to a viewer -- verified with the payload
        # configured -- so refusing it would cost a harmless verb for nothing.
        self.assertIsNone(git_argument_violation(["git", "status", "-h"]))
        # Adding a long option widens the abbreviation match, so pin the
        # neighbouring `--h...` flags the skills do send. `git reset --hard
        # --quiet` is `gitops_workspace.ensure_workspace`'s reset path.
        for argv in (
            ["git", "reset", "--hard", "--quiet"],
            ["git", "ls-remote", "--heads", "origin"],
            ["git", "log", "--histogram"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(git_argument_violation(argv))

    def test_the_subcommand_match_scans_every_token_on_purpose(self):
        # `help` is compared against every token rather than against the
        # subcommand slot, which refuses `git commit -m help`. That is a real
        # cost and it is deliberate: resolving the slot means agreeing with
        # git about which global options take a value, and this file does not
        # know them all. Measured against git 2.55 --
        #
        #   git --attr-source HEAD help -m git    -> the payload runs
        #   _git_plan(...)                        -> reports subcommand 'HEAD'
        #
        # -- so a position-aware check allows the very thing this refuses.
        # Scanning every token cannot disagree with git about where the
        # subcommand is.
        self.assertEqual(
            _git_plan(["git", "--attr-source", "HEAD", "help", "-m", "git"])[0], "help"
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "--attr-source", "HEAD", "help", "-m", "git"])
        )
        # The over-refusal that buys it. Only an argument that is exactly the
        # word collides; a message merely containing it is one token and passes.
        self.assertIsNotNone(git_argument_violation(["git", "commit", "-m", "help"]))
        self.assertIsNone(git_argument_violation(["git", "commit", "-m", "help me"]))
        self.assertIsNone(
            git_argument_violation(["git", "commit", "-m", "chore: add help text"])
        )

    def test_a_trailer_command_cannot_run_on_the_commit_path(self):
        # `trailer.<name>.cmd` produces a trailer's value by running a command,
        # and the arbitrary name in the key puts it out of reach of the pins.
        # What makes it worse than the other unpinnable keys is where it lands:
        # `commit -m`, the argv the skills already send.
        #
        # Measured against git 2.55 under the pinned environment:
        #
        #   git config trailer.zz.cmd 'id #'        # repo-local, no lease
        #   git commit -m msg --trailer zz:v        # trailer value is uid=...
        #
        # `--trailer` is the trigger: with the token already present in the
        # input and no flag, the configured command does not run. So refusing
        # the flag is what closes it, and `interpret-trailers` is refused as
        # the subcommand whose whole job is this mechanism.
        for argv in (
            ["git", "commit", "-m", "chore: x", "--trailer", "zz:v"],
            ["git", "commit", "-m", "chore: x", "--trailer=zz:v"],
            # git's subcommand options take unambiguous prefixes.
            ["git", "commit", "-m", "chore: x", "--trai", "zz:v"],
            ["git", "interpret-trailers", "--trailer", "zz:v"],
            ["git", "interpret-trailers", "--parse"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))
        # The neighbouring `--t...` flags the skills do send are not prefixes
        # of `--trailer` and stay allowed.
        for argv in (
            ["git", "push", "--tags", "origin"],
            ["git", "fetch", "--tags", "origin"],
            ["git", "log", "--topo-order"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(git_argument_violation(argv))

    def test_writing_the_proxys_own_git_config_is_refused(self):
        # `git config --global alias.zz '!<payload>'` followed by `git zz` was
        # arbitrary code execution: `config` is not a mutating verb, so it
        # needs no lease, and the file it writes is the one GIT_CONFIG_GLOBAL
        # pins. Repository-local `git config` is what the skills use and stays
        # allowed -- `gitops_workspace.configure_identity` sets user.name and
        # user.email that way, deliberately.
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--global", "alias.zz", "!sh"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--system", "core.pager", "sh"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "user.email", "a@b.invalid"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "user.name", "bot"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "--get", "remote.origin.url"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "--list"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "-l"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "--show-origin", "--get", "remote.origin.url"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "--add", "user.name", "bot"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "--unset", "user.email"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "user.name"])
        )
        # Writing unapproved keys repo-locally is also refused.
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "alias.zz", "!sh"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "core.pager", "sh"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--add", "alias.foo", "bar"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--unset", "core.pager"])
        )
        # Trailing query flags after positional arguments do not bypass write restrictions.
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "alias.zz", "!sh", "--get"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "diff.external", "payload", "--get"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--show-origin", "core.pager", "sh"])
        )
        # Subcommand-slot anchoring: `--namespace config` cannot spoof the config start,
        # and a pathspec or `-C` directory named `config` is not mistaken for `git config`.
        self.assertIsNotNone(
            git_argument_violation(
                ["git", "--namespace", "config", "--namespace", "user.name", "config", "alias.zz", "!sh"]
            )
        )
        self.assertIsNone(
            git_argument_violation(["git", "add", "--", "config", "a.yaml", "b.yaml"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "-C", "config", "config", "user.name", "bot"])
        )
        # git >= 2.46 subverbs, case-insensitive keys, -t / --blob options, and abbreviated write flags.
        self.assertIsNone(
            git_argument_violation(["git", "config", "get", "user.name"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "list"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "set", "user.name", "bot"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "unset", "user.email"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "User.Name", "bot"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "-t", "int", "core.packedGitLimit"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "--blob", "HEAD:.gitmodules", "--list"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "get", "--url", "https://h", "http.sslVerify"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "set", "alias.zz", "!sh"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "unset", "core.pager"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--unset-a", "core.pager"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--remove-s", "remote.origin"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--rename-s", "user", "other"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--edit"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "-e"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--expiry-date", "alias.zz", "now"])
        )
        self.assertIsNone(
            git_argument_violation(["git", "config", "--expiry-date", "user.name"])
        )
        # --attr-source is skipped by _git_plan and refused by git_argument_violation.
        self.assertEqual(
            ("difftool", []),
            credential_proxy._git_plan(["git", "--attr-source", "status", "difftool"]),
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "--attr-source", "status", "difftool"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "--attr-source", "status", "config", "alias.zz", "!sh"])
        )

    def test_unsupported_git_subcommands_are_refused(self):
        for argv in (
            ["git", "foobar"],
            ["git", "custom-verb"],
            ["git", "x"],
            ["git", "gc"],
            ["git", "archive"],
            ["git", "ls-tree", "-r", "HEAD"],
            ["git", "-C", "/tmp", "not-a-subcommand"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))

    def test_supported_git_subcommands_are_allowed(self):
        for argv in (
            ["git", "status"],
            ["git", "log"],
            ["git", "branch"],
            ["git", "cat-file", "-t", "HEAD"],
            ["git", "describe", "--tags"],
            ["git", "rev-list", "-n", "1", "--all"],
            ["git", "rev-parse", "HEAD"],
            ["git", "version"],
            ["git", "--version"],
            ["git", "-v"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(git_argument_violation(argv))

    def test_alias_configuration_and_repo_local_execution_are_refused(self):
        # Configuring aliases via git config is refused by git_argument_violation (#1498).
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "alias.p", "push origin main"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "alias.co", "checkout"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--add", "alias.st", "status"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "include.path", "/opt/data/scratch/aliases"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "--add", "include.path", "more.cfg"])
        )
        self.assertIsNotNone(
            git_argument_violation(["git", "config", "includeIf.gitdir:foo.path", "more.cfg"])
        )

        # In a repository with repo-local aliases in .git/config, executing an alias that
        # resolves to a push to a protected or run branch is refused by git_lease_violation (#1498).
        executor = self.executor()
        repo = self.repository(executor)
        self.append_repository_config(
            repo,
            "\n[alias]\n\tp-main = push origin main\n\tp-run = push origin HEAD:refs/heads/run/test/task\n\tp-feature = push origin HEAD:platform-agent/valid\n\tshell-push = !sh -c 'git push origin HEAD:refs/heads/main'\n\tbad-bisect = bisect run /payload.sh\n",
        )
        # Aliases resolving to protected/run pushes are refused even without a lease
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "p-main"], cwd=str(repo))
        )
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "p-run"], cwd=str(repo))
        )
        # Shell aliases with ! are refused (Thread 1)
        v = executor.git_lease_violation(["git", "shell-push"], cwd=str(repo))
        self.assertIsNotNone(v)
        self.assertIn("shell aliases cannot be executed", v or "")

        # Alias expanding to refused subcommand (bisect run) is refused (Thread 1)
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "bad-bisect"], cwd=str(repo))
        )

        # Alias checks run even when require_git_lease is False (Thread 9)
        executor.require_git_lease = False
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "p-main"], cwd=str(repo))
        )
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "shell-push"], cwd=str(repo))
        )
        executor.require_git_lease = True

        # Capitalized [Alias] header, duplicate keys, and % in value (Thread 5)
        repo2 = self.repository(executor)
        self.append_repository_config(
            repo2,
            "\n[Alias]\n\tcap-p = push origin main\n\tremote.origin.fetch = +refs/heads/*:refs/remotes/origin/*\n\tremote.origin.fetch = +refs/pull/*:refs/remotes/pull/*\n\tpercent = log --format=%H\n",
        )
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "cap-p"], cwd=str(repo2))
        )

        # include.path is followed and aliases inside it are checked (Thread 6)
        inc_file = repo2 / "extra.inc"
        inc_file.write_text("[alias]\n\tinc-p = push origin main\n", encoding="utf-8")
        self.append_repository_config(
            repo2,
            f"\n[include]\n\tpath = {inc_file}\n",
        )
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "inc-p"], cwd=str(repo2))
        )

        # Bare 'push' token before '--' in non-subcommand position is NOT refused as push (Thread 2)
        self.assertIsNone(
            credential_proxy.git_push_violation(["git", "stash", "push", "-m", "wip"])
        )
        self.assertIsNone(
            credential_proxy.git_push_violation(["git", "commit", "-m", "push"])
        )
        self.assertIsNone(
            credential_proxy.git_push_violation(["git", "checkout", "-b", "push"])
        )

        # --attr-source push push origin is refused as refspec-less push (Thread 8)
        v_attr = credential_proxy.git_push_violation(["git", "--attr-source", "push", "push", "origin"])
        self.assertIsNotNone(v_attr)
        self.assertIn("explicit destination refspec", v_attr or "")

        # An alias resolving to a mutating push to a valid feature branch requires a lease
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "p-feature"], cwd=str(repo))
        )
        # With lease established, the valid feature branch alias is permitted
        leased_dir = self.leased(executor)
        subprocess.run(["git", "init", "--quiet"], cwd=leased_dir, check=True, capture_output=True)
        self.append_repository_config(
            leased_dir,
            "\n[alias]\n\tp-feature = push origin HEAD:platform-agent/valid\n",
        )
        self.assertIsNone(
            executor.git_lease_violation(["git", "p-feature"], cwd=str(leased_dir))
        )

        # Recursive alias resolution (Thread 3)
        self.append_repository_config(
            repo,
            "\n[alias]\n\trec-a = rec-b\n\trec-b = push origin main\n",
        )
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "rec-a"], cwd=str(repo))
        )

        # Builtin subcommands cannot be shadowed by alias (Thread 4)
        self.append_repository_config(
            repo,
            "\n[alias]\n\tpush = status\n",
        )
        # Real push outside lease is still mutating and requires a lease (not shadowed to status)
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "push", "origin", "HEAD:platform-agent/valid"], cwd=str(repo))
        )

        # Config parsing edge cases (Thread 7): comments, inline keys, continuations, quotes
        self.append_repository_config(
            repo,
            "\n[alias] ; comment\n\tp-comment = push origin main\n[alias]p-inline = push origin main\n\tp-cont = push \\\n  origin main\n\tp-quote = pu\"sh origin\" main\n",
        )
        for alias_name in ("p-comment", "p-inline", "p-cont", "p-quote"):
            with self.subTest(alias=alias_name):
                self.assertIsNotNone(
                    executor.git_lease_violation(["git", alias_name], cwd=str(repo))
                )

        # --shallow-file and --attr-source in _git_plan (Thread 2 & Thread 6)
        sub_shallow, _ = credential_proxy._git_plan(["git", "--shallow-file", "x", "push", "origin", "main"])
        self.assertEqual("push", sub_shallow)
        sub_attr, _ = credential_proxy._git_plan(["git", "--attr-source", "HEAD", "push", "origin", "main"])
        self.assertEqual("push", sub_attr)
        self.assertIsNotNone(
            credential_proxy.git_argument_violation(["git", "--shallow-file", "/tmp/shallow", "status"])
        )

        # Directory mode remote default branch protection (Thread 9)
        repo_trunk = self.repository(executor, name="repo_trunk")
        remotes_dir = repo_trunk / ".git" / "refs" / "remotes" / "origin"
        remotes_dir.mkdir(parents=True, exist_ok=True)
        (remotes_dir / "HEAD").write_text("ref: refs/remotes/origin/release-trunk\n", encoding="utf-8")
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "push", "origin", "HEAD:release-trunk"], cwd=str(repo_trunk))
        )

        # Colliding -C value and alias name (Thread 1)
        sub_dir = repo / "myalias"
        sub_dir.mkdir(parents=True, exist_ok=True)
        self.append_repository_config(
            repo,
            "\n[alias]\n\tmyalias = push\n",
        )
        self.assertIsNotNone(
            executor.git_lease_violation(["git", "-C", "myalias", "myalias", "origin", "main"], cwd=str(repo))
        )

        # 11-deep alias chain fails closed (Thread 4)
        alias_chain = "\n[alias]\n"
        for i in range(1, 11):
            alias_chain += f"\ta{i} = a{i+1}\n"
        alias_chain += "\ta11 = push origin main\n"
        self.append_repository_config(repo, alias_chain)
        v_depth = executor.git_lease_violation(["git", "a1"], cwd=str(repo))
        self.assertIsNotNone(v_depth)
        self.assertIn("exceeding depth", v_depth or "")

        # Directory mode remote default branch protection via ref inspection (#1498)
        bare_remote = Path(self.temp_dir.name) / "bare_remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "release-trunk", str(bare_remote)], check=True, capture_output=True)
        seed_work = Path(self.temp_dir.name) / "seed_work"
        subprocess.run(["git", "clone", str(bare_remote), str(seed_work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed_work), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(seed_work), "config", "user.email", "test@example.com"], check=True)
        (seed_work / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(seed_work), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed_work), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(seed_work), "push", "origin", "release-trunk"], check=True, capture_output=True)

        clone_dir = Path(executor.workspace_dir) / "clone_trunk"
        # The files ref format: the broker reads refs/remotes/origin/HEAD as a file, and a
        # git whose default is reftable keeps no such file (the broker refuses a push there: #6593).
        # The variable wins over the host's config and environment; an older git ignores it.
        subprocess.run(
            ["git", "clone", str(bare_remote), str(clone_dir)],
            check=True, capture_output=True, env={**os.environ, "GIT_DEFAULT_REF_FORMAT": "files"},
        )
        # Push to release-trunk is detected and refused as a protected rollout/base branch even without lease checks
        executor.require_git_lease = False
        v = executor.git_lease_violation(["git", "push", "origin", "HEAD:release-trunk"], cwd=str(clone_dir))
        self.assertIsNotNone(v)
        self.assertIn("to protected branch 'release-trunk' is refused", v or "")

        # Pushing to platform-agent/* feature branch is allowed
        self.assertIsNone(
            executor.git_lease_violation(["git", "push", "origin", "HEAD:platform-agent/fix-bug"], cwd=str(clone_dir))
        )
        executor.require_git_lease = True

        # Checked alias expansion is returned by resolve_git_command and executed directly (Thread 8)
        repo_alias = self.repository(executor, name="repo_alias")
        self.append_repository_config(
            repo_alias,
            "\n[alias]\n\tstatus-alias = status --short\n\tbroken-chain = undefined-target\n",
        )
        violation, exec_argv = executor.resolve_git_command(["git", "status-alias"], cwd=str(repo_alias))
        self.assertIsNone(violation)
        self.assertEqual(["git", "status", "--short"], exec_argv)

        # Alias chain ending in an undefined target is refused as an undefined alias (#1498)
        violation, _ = executor.resolve_git_command(["git", "broken-chain"], cwd=str(repo_alias))
        self.assertIsNotNone(violation)
        self.assertIn("undefined alias target (undefined_alias)", violation or "")

        # Recognized builtins that are not aliases are permitted and execute directly (#1498)
        violation, exec_argv = executor.resolve_git_command(["git", "gc"], cwd=str(repo_alias))
        self.assertIsNone(violation)
        self.assertEqual(["git", "gc"], exec_argv)

        # Unknown subcommands that are not recognized git builtins or defined aliases fail closed (#1498)
        violation, _ = executor.resolve_git_command(["git", "zz-unknown"], cwd=str(repo_alias))
        self.assertIsNotNone(violation)
        self.assertIn("not a recognized git subcommand or alias", violation or "")

        # Abbreviated push options like --rep consume separate values and refuse refspec-less pushes (#1498)
        v_rep = executor.git_lease_violation(["git", "push", "--rep", "custom_remote", "origin"], cwd=str(repo_alias))
        self.assertIsNotNone(v_rep)
        self.assertIn("without an explicit destination refspec is refused", v_rep or "")

        # Pushes from a subdirectory with -C .. redirect resolve cwd correctly without double redirect (#1498)
        sub_dir = clone_dir / "subdir"
        sub_dir.mkdir()
        executor.require_git_lease = False
        v_sub = executor.git_lease_violation(["git", "-C", "..", "push", "origin", "HEAD:release-trunk"], cwd=str(sub_dir))
        self.assertIsNotNone(v_sub)
        self.assertIn("to protected branch 'release-trunk' is refused", v_sub or "")
        executor.require_git_lease = True

        # Alias expansion whose head is a case-variant of a builtin canonicalizes to lowercase
        # and undergoes push violation and lease checks (#1498, Thread 13)
        self.append_repository_config(
            repo_alias,
            "\n[alias]\n\tp = Push origin HEAD:main\n\tpush = push\n",
        )
        violation, _ = executor.resolve_git_command(["git", "p"], cwd=str(repo_alias))
        self.assertIsNotNone(violation)
        self.assertIn("to protected branch 'main' is refused", violation or "")

        # Direct uppercase variant is rejected as not a recognized git subcommand (#1498)
        violation, _ = executor.resolve_git_command(["git", "Push", "origin", "HEAD:main"], cwd=str(repo_alias))
        self.assertIsNotNone(violation)
        self.assertIn("not a recognized git subcommand or alias", violation or "")

        # lfs is not a git builtin and falls back to alias inspection (#1498, Thread 14)
        self.append_repository_config(
            repo_alias,
            "\n[alias]\n\tlfs = push origin HEAD:main\n",
        )
        violation, _ = executor.resolve_git_command(["git", "lfs"], cwd=str(repo_alias))
        self.assertIsNotNone(violation)
        self.assertIn("to protected branch 'main' is refused", violation or "")

        # Unaliased non-builtin lfs fails closed as unrecognized subcommand
        repo_no_lfs = self.repository(executor, name="repo_no_lfs")
        violation, _ = executor.resolve_git_command(["git", "lfs"], cwd=str(repo_no_lfs))
        self.assertIsNotNone(violation)
        self.assertIn("not a recognized git subcommand or alias", violation or "")

        # Bounded file reads: oversized refs/remotes/<remote>/HEAD or .git files are skipped (#1498, Thread 15)
        oversized_head = repo_alias / ".git" / "refs" / "remotes" / "origin" / "HEAD"
        oversized_head.parent.mkdir(parents=True, exist_ok=True)
        oversized_head.write_text("ref: refs/remotes/origin/main\n" + "x" * 8192, encoding="utf-8")
        from credential_proxy import _detect_repo_default_branch, _find_repo_root
        self.assertIsNone(_detect_repo_default_branch(repo_alias, "origin"))

        # Valid small HEAD ref is detected
        oversized_head.write_text("ref: refs/remotes/origin/release-trunk\n", encoding="utf-8")
        self.assertEqual(_detect_repo_default_branch(repo_alias, "origin"), "release-trunk")

        # Oversized .git file is skipped by _find_repo_root
        fake_sub = repo_alias / "subproject"
        fake_sub.mkdir()
        fake_git = fake_sub / ".git"
        fake_git.write_text("gitdir: ../.git\n" + "y" * 8192, encoding="utf-8")
        self.assertEqual(_find_repo_root(fake_sub), repo_alias)

    def test_the_push_remote_cannot_name_a_head_file_outside_refs_remotes(self):
        # CodeQL alert #38, py/path-injection. The `<repository>` argument of
        # `git push` went into `refs/remotes/<repository>/HEAD` unchecked, so
        # a path in that slot read a file of the agent's choosing and the gate
        # took whatever branch it named as the remote's default. Verified on
        # the pre-fix module with the files below planted: each of the five
        # traversals lands on one of them, and each turned `HEAD:feature` into
        # a refused push.
        from credential_proxy import (
            _detect_repo_default_branch,
            _is_git_remote_name,
            _remote_head_path,
            git_push_violation,
        )

        executor = self.executor()
        repo = self.repository(executor)
        remotes = repo / ".git" / "refs" / "remotes"
        for name, head in (("origin", "release-trunk"), ("upstream", "trunk")):
            (remotes / name).mkdir(parents=True)
            (remotes / name / "HEAD").write_text(
                f"ref: refs/remotes/{name}/{head}\n", encoding="utf-8"
            )
        outside = Path(self.temp_dir.name) / "planted"
        for planted in (
            outside / "HEAD",  # `../../../../planted` and the absolute path
            repo / ".git" / "refs" / "HEAD",  # `..`
            repo / ".git" / "refs" / "planted" / "HEAD",  # `origin/../../planted`, `team/../../planted`
        ):
            planted.parent.mkdir(parents=True, exist_ok=True)
            planted.write_text("ref: refs/heads/feature\n", encoding="utf-8")

        traversal = os.path.relpath(outside, remotes)
        for remote in (traversal, str(outside), "..", "origin/../../planted", "team/../../planted"):
            with self.subTest(remote=remote):
                self.assertIsNone(_remote_head_path(remotes, remote))
                # Not looked up, so origin decides -- not the planted file.
                self.assertEqual(_detect_repo_default_branch(repo, remote), "release-trunk")
                self.assertIsNone(
                    git_push_violation(["git", "push", remote, "HEAD:feature"], cwd=repo)
                )

        # A remote name still reads its own tracking HEAD, origin included.
        self.assertEqual(_remote_head_path(remotes, "upstream"), remotes / "upstream" / "HEAD")
        self.assertEqual(_detect_repo_default_branch(repo, "upstream"), "trunk")
        self.assertIn(
            "protected branch 'trunk'",
            git_push_violation(["git", "push", "upstream", "HEAD:trunk"], cwd=repo) or "",
        )
        self.assertIn(
            "protected branch 'release-trunk'",
            git_push_violation(["git", "push", "origin", "HEAD:release-trunk"], cwd=repo) or "",
        )
        # A URL in the repository slot has no tracking HEAD and is judged
        # against origin, as it was before.
        self.assertIn(
            "protected branch 'release-trunk'",
            git_push_violation(
                ["git", "push", "https://example.invalid/acme/fleet.git", "HEAD:release-trunk"],
                cwd=repo,
            )
            or "",
        )

        # The pre-check is thin on purpose -- containment is the sink's job --
        # so every name git accepts is still looked up, slash-named remotes and
        # the ones an ASCII allowlist would have dropped included.
        for accepted in ("origin", "upstream", "my-fork_2", "fork.v2", "gh+fork", "my@fork", "fôrk", "team/upstream"):
            self.assertTrue(_is_git_remote_name(accepted), accepted)
        for refused in ("", ".", "..", "a\\b", "a\0b"):
            self.assertFalse(_is_git_remote_name(refused), repr(refused))
        # And those names keep their protection: each resolves its own HEAD.
        for name, head in (("gh+fork", "plus-trunk"), ("team/upstream", "team-trunk")):
            (remotes / name).mkdir(parents=True)
            (remotes / name / "HEAD").write_text(f"ref: refs/remotes/{name}/{head}\n", encoding="utf-8")
            self.assertEqual(_remote_head_path(remotes, name), remotes / name / "HEAD")
            self.assertIn(
                f"protected branch '{head}'",
                git_push_violation(["git", "push", name, f"HEAD:{head}"], cwd=repo) or "",
            )

    def test_a_git_dir_redirect_cannot_reach_outside_the_workspace(self):
        # `_execute` refuses a cwd outside the shared workspace and the lease
        # gate resolves cwd plus every `-C`, but neither looks at `--git-dir`.
        # So this ran, from inside a valid lease, against a repository on the
        # sidecar's own filesystem — verified before the refusal was added, as
        # both a read and a commit. The containment check is on the working
        # directory, so the flag that stops naming a repository by working
        # directory has to be refused rather than resolved.
        executor = self.executor()
        outside = Path(self.temp_dir.name) / "sidecar-only"
        outside.mkdir()
        subprocess.run(
            ["git", "init", "--quiet"], cwd=outside, check=True, capture_output=True
        )
        argv = [
            "git",
            f"--git-dir={outside / '.git'}",
            f"--work-tree={outside}",
            "commit",
            "--allow-empty",
            "-m",
            "escaped",
        ]
        self.assertIsNotNone(git_argument_violation(argv))
        # And the control: the working-directory check alone does not catch it.
        self.assertIsNone(executor.git_lease_violation(argv, str(self.leased(executor))))

    def leased(self, executor, lease="t_card", repo="acme__fleet"):
        holder = executor.workspace_dir / "gitops" / lease
        (holder / repo).mkdir(parents=True, exist_ok=True)
        (holder / ".lease").write_text(json.dumps({"lease": lease}), encoding="utf-8")
        return holder / repo

    def test_ordinary_git_still_works(self):
        # The hardening is worth nothing if it is reverted next week because it
        # broke the skills, so the paths they actually use are asserted green.
        # `git diff` is in this list because it was not, and a pin that broke
        # it shipped for one commit. `diff.external` was pinned to "" to stop
        # a repository config naming an external diff program; git reads the
        # empty value as a program to execute, so every `git diff` died with
        # `fatal: external diff died`. The test that was supposed to cover it
        # asserted only that the payload had not run, which is true of a
        # command that fails before diffing anything — a control that passes
        # for the wrong reason. The pin is gone; this line is what would have
        # caught it.
        executor = self.executor()
        repository = self.dirty_repository(executor)
        for argv in (
            ["git", "commit", "--allow-empty", "-m", "remediate netpol"],
            ["git", "status", "--porcelain"],
            ["git", "log", "--oneline"],
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            ["git", "diff"],
            ["git", "diff", "--cached", "--quiet"],
            ["git", "config", "user.email", "audit@kube-agents.invalid"],
        ):
            result = executor.execute(argv, cwd=str(repository))
            self.assertEqual(0, result.exit_code, f"{argv}: {result.stderr}")


    # -- the ref format of the clone (#6593) ---------------------------------

    def clone_folder(self, name, config_text, default_branch=None):
        """A clone folder written by hand, so no test here depends on the host's git:
        `.git/config` with `config_text`, and for `default_branch` the file that the
        files ref format keeps for the remote's HEAD."""
        repo = Path(self.temp_dir.name) / name
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "config").write_text(config_text, encoding="utf-8")
        if default_branch is not None:
            head = repo / ".git" / "refs" / "remotes" / "origin" / "HEAD"
            head.parent.mkdir(parents=True)
            head.write_text(f"ref: refs/remotes/origin/{default_branch}\n", encoding="utf-8")
        return repo

    FILES_CONFIG = "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
    REFTABLE_CONFIG = "[extensions]\n\trefstorage = reftable\n[core]\n\trepositoryformatversion = 1\n"

    def test_the_ref_format_of_a_clone_is_read_from_its_own_config_file(self):
        from credential_proxy import _repo_ref_format

        cases = {
            "no extensions section": (self.FILES_CONFIG, "files"),
            "the key as git writes it": (self.REFTABLE_CONFIG, "reftable"),
            "the key in another letter case": ("[Extensions]\n\tRefStorage = Reftable\n", "reftable"),
            "the key on the line of its section": ("[extensions] refStorage = reftable\n", "reftable"),
            "files written out": ("[extensions]\n\trefStorage = files\n" + self.FILES_CONFIG, "files"),
            "a value with a comment after it": ("[extensions]\n\trefStorage = reftable ; the format\n", "reftable"),
            "a value with the other comment character after it": ("[extensions]\n\trefStorage = reftable # the format\n", "reftable"),
            "another plain name": ("[extensions]\n\trefStorage = packed-v2\n", "packed-v2"),
            "a value in quotes": ('[extensions]\n\trefStorage = "reftable"\n', "reftable"),
            "the last value of two": ("[extensions]\n\trefStorage = files\n\trefStorage = reftable\n", "reftable"),
            "the key in a comment": ("[extensions]\n\t# refStorage = reftable\n\t; refStorage = reftable\n", "files"),
            "the key in another section": ("[core]\n\trefStorage = reftable\n", "files"),
            "the key in a subsection": ('[extensions "other"]\n\trefStorage = reftable\n', "files"),
            "another key of the section": ("[extensions]\n\tobjectFormat = sha256\n", "files"),
            "an empty file": ("", "files"),
        }
        for number, (name, (text, expected)) in enumerate(cases.items()):
            with self.subTest(config=name):
                self.assertEqual(expected, _repo_ref_format(self.clone_folder(f"format-{number}", text)))

    def test_a_ref_format_name_that_is_not_a_plain_word_is_shown_as_unknown(self):
        """The name goes into the refusal text, and the agent can write the config file."""
        from credential_proxy import GIT_REF_FORMAT_UNKNOWN, _repo_ref_format

        for number, value in enumerate(("ref table", "x" * 40, "reftable\\n`id`", "$(id)", "réftable", "")):
            with self.subTest(value=value):
                repo = self.clone_folder(f"odd-{number}", f"[extensions]\n\trefStorage = {value}\n")
                self.assertEqual(GIT_REF_FORMAT_UNKNOWN, _repo_ref_format(repo))

    def test_a_config_file_past_the_size_limit_is_not_read_and_its_format_is_unknown(self):
        """git reads a config of any size. The broker does not, and it does not take
        the format of such a clone for the files format."""
        from credential_proxy import GIT_CONFIG_MAX_BYTES, GIT_REF_FORMAT_UNKNOWN, _repo_ref_format, git_push_violation

        filler = "# filler\n" * (GIT_CONFIG_MAX_BYTES // len("# filler\n") + 1)
        for name, config in (("large-reftable", self.REFTABLE_CONFIG + filler), ("large-files", self.FILES_CONFIG + filler)):
            with self.subTest(config=name):
                repo = self.clone_folder(name, config)
                self.assertEqual(GIT_REF_FORMAT_UNKNOWN, _repo_ref_format(repo))
                self.assertIn(
                    "'unknown' ref format",
                    git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=repo) or "",
                )
        at_the_limit = self.FILES_CONFIG + "#" * (GIT_CONFIG_MAX_BYTES - len(self.FILES_CONFIG))
        self.assertEqual("files", _repo_ref_format(self.clone_folder("at-the-limit", at_the_limit)))

    def test_the_config_file_is_read_with_a_limit_whatever_its_size_reads_as(self):
        """The reader does not trust a size that it asks before the read. The stand-in is a
        file with no end, as a link to a file whose size reads as 0 can be: the reader asks
        for one byte more than the limit, one time, and takes the clone for no known format."""
        import credential_proxy

        asked = []

        class NoEnd:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def read(self, size=-1):
                if size is None or size < 0:
                    raise AssertionError("a read with no limit")
                asked.append(size)
                return b"#" * size

        repo = self.clone_folder("no-end", self.FILES_CONFIG)
        with mock.patch.object(credential_proxy, "open", lambda *_a, **_k: NoEnd(), create=True):
            self.assertEqual(credential_proxy.GIT_REF_FORMAT_UNKNOWN, credential_proxy._repo_ref_format(repo))
        self.assertEqual([credential_proxy.GIT_CONFIG_MAX_BYTES + 1], asked)

    def test_a_config_file_that_is_absent_or_cannot_be_opened_takes_the_files_path(self):
        from credential_proxy import _repo_ref_format

        no_config = Path(self.temp_dir.name) / "no-config"
        (no_config / ".git").mkdir(parents=True)
        self.assertEqual("files", _repo_ref_format(no_config))
        closed = self.clone_folder("closed", self.REFTABLE_CONFIG)
        config = closed / ".git" / "config"
        config.chmod(0)
        self.addCleanup(config.chmod, 0o600)
        if os.access(config, os.R_OK):
            self.skipTest("this user can read a file with no permission bits")
        self.assertEqual("files", _repo_ref_format(closed))

    def test_a_git_file_that_points_to_the_git_directory_is_not_followed(self):
        """A linked worktree, a submodule and a clone with a separate git directory have a
        `.git` file. The reader does not follow it, so the format reads as `files` in each
        ref format. That answer does not decide a push: the guard refuses a push from such
        a place before it asks for the format (#7072)."""
        from credential_proxy import _repo_ref_format, git_push_violation

        main = self.clone_folder("main-clone", self.REFTABLE_CONFIG)
        linked = Path(self.temp_dir.name) / "linked-worktree"
        linked.mkdir()
        # As git writes it: the pointer names a folder whose `commondir` file names the clone's
        # git directory. A reader that follows the two would find the reftable config.
        admin = main / ".git" / "worktrees" / "linked"
        admin.mkdir(parents=True)
        (admin / "commondir").write_text("../..\n", encoding="utf-8")
        (linked / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
        self.assertEqual("files", _repo_ref_format(linked))
        self.assertEqual(self.LAYOUT_REFUSAL, git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=linked))

    def test_a_byte_that_is_not_utf8_does_not_hide_the_format(self):
        from credential_proxy import _repo_ref_format

        repo = self.clone_folder("bytes", "")
        (repo / ".git" / "config").write_bytes(b"[user]\n\tname = \xff\xfe\n" + self.REFTABLE_CONFIG.encode())
        self.assertEqual("reftable", _repo_ref_format(repo))

    def test_the_config_of_a_bare_layout_is_read_only_when_the_clone_has_no_git_folder(self):
        from credential_proxy import _repo_ref_format

        bare = Path(self.temp_dir.name) / "bare.git"
        bare.mkdir()
        (bare / "config").write_text(self.REFTABLE_CONFIG, encoding="utf-8")
        (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        self.assertEqual("reftable", _repo_ref_format(bare))
        # A file named `config` in the work tree of a clone is not the clone's config.
        clone = self.clone_folder("with-a-config-file", self.FILES_CONFIG)
        (clone / "config").write_text(self.REFTABLE_CONFIG, encoding="utf-8")
        self.assertEqual("files", _repo_ref_format(clone))

    def test_a_push_from_a_clone_that_does_not_use_the_files_ref_format_is_refused_by_name(self):
        """The guard reads the remote's default branch from a file that only the files
        ref format has. In another format it cannot tell a push to that branch from
        another push, so each push is refused, with the format in the reason."""
        from credential_proxy import git_push_violation

        repo = self.clone_folder("reftable", self.REFTABLE_CONFIG)
        for target in ("feature", "release-trunk", "platform-agent/work"):
            with self.subTest(target=target):
                violation = git_push_violation(["git", "push", "origin", f"HEAD:{target}"], cwd=repo)
                self.assertEqual(
                    "`git push` from a clone that uses the 'reftable' ref format is refused: the broker reads "
                    "the remote's default branch from the files ref format only, so it cannot tell a push to "
                    "that branch from another.",
                    violation,
                )
        # From a folder inside the clone too.
        inside = repo / "manifests"
        inside.mkdir()
        self.assertIn("'reftable' ref format", git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=inside) or "")
        # A command that is not a push is not this guard's.
        self.assertIsNone(git_push_violation(["git", "status"], cwd=repo))
        # Each format that is not the files format, by its name; a name that is not a plain word as `unknown`.
        for number, (value, shown) in enumerate((("packed-v2", "packed-v2"), ("ref table", "unknown"))):
            with self.subTest(ref_format=value):
                other = self.clone_folder(f"other-{number}", f"[extensions]\n\trefStorage = {value}\n")
                self.assertIn(
                    f"'{shown}' ref format",
                    git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=other) or "",
                )

    def test_the_executor_refuses_a_push_from_a_reftable_clone_that_the_command_names(self):
        """Through the executor's own check, with the clone named by `-C` and by the working directory."""
        executor = self.executor()
        executor.require_git_lease = False
        repo = Path(executor.workspace_dir) / "reftable-clone"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "config").write_text(self.REFTABLE_CONFIG, encoding="utf-8")
        for argv, cwd in (
            (["git", "push", "origin", "HEAD:feature"], str(repo)),
            (["git", "-C", str(repo), "push", "origin", "HEAD:feature"], str(executor.workspace_dir)),
        ):
            with self.subTest(argv=argv[1]):
                self.assertIn("'reftable' ref format", executor.git_lease_violation(argv, cwd=cwd) or "")

    def test_a_push_from_a_clone_with_the_files_ref_format_is_judged_as_before(self):
        from credential_proxy import git_push_violation

        written_out = "[extensions]\n\trefStorage = files\n" + self.FILES_CONFIG
        for name, config in (("no-key", self.FILES_CONFIG), ("files-written-out", written_out)):
            with self.subTest(config=name):
                repo = self.clone_folder(name, config, default_branch="release-trunk")
                self.assertIn(
                    "protected branch 'release-trunk'",
                    git_push_violation(["git", "push", "origin", "HEAD:release-trunk"], cwd=repo) or "",
                )
                self.assertIsNone(git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=repo))

    def test_a_clone_that_git_makes_with_each_ref_format(self):
        """With the host's git and none of the host's git settings: no `GIT_*` variable, no
        global config and no system config. A default ref format or a default remote name
        on the host then changes nothing here."""
        from credential_proxy import _repo_ref_format, git_push_violation

        git_env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        git_env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})

        def git(*args, check=True):
            return subprocess.run(["git", *args], check=check, capture_output=True, text=True, env=git_env)

        base = Path(self.temp_dir.name)
        remote = base / "remote.git"
        git("init", "--quiet", "--bare", "-b", "release-trunk", str(remote))
        seed = base / "seed"
        git("clone", "--quiet", str(remote), str(seed))
        (seed / "README.md").write_text("hello\n", encoding="utf-8")
        identity = ["-c", "user.name=Test User", "-c", "user.email=test@example.com"]
        git("-C", str(seed), "add", ".")
        git("-C", str(seed), *identity, "commit", "--quiet", "-m", "init")
        git("-C", str(seed), "push", "--quiet", "origin", "HEAD:release-trunk")
        for ref_format in ("files", "reftable"):
            with self.subTest(ref_format=ref_format):
                clone = base / f"clone-{ref_format}"
                # git has had two names for the option.
                for option in ("--ref-format", "--ref-storage-format"):
                    made = git("clone", "--quiet", f"{option}={ref_format}", str(remote), str(clone), check=False)
                    if made.returncode == 0 or "unknown option" not in made.stderr:
                        break
                if made.returncode != 0 and "unknown option" in made.stderr and ref_format == "files":
                    # A git with no option for the format makes the files format only, so
                    # the control row still runs there.
                    made = git("clone", "--quiet", str(remote), str(clone), check=False)
                if made.returncode != 0 and ("unknown option" in made.stderr or "ref storage format" in made.stderr):
                    self.skipTest(f"this git cannot make a clone in the {ref_format} ref format")
                self.assertEqual(0, made.returncode, made.stderr)
                self.assertEqual(ref_format, _repo_ref_format(clone))
                to_default = git_push_violation(["git", "push", "origin", "HEAD:release-trunk"], cwd=clone) or ""
                to_work = git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=clone)
                if ref_format == "files":
                    self.assertIn("protected branch 'release-trunk'", to_default)
                    self.assertIsNone(to_work)
                else:
                    self.assertIn("'reftable' ref format", to_default)
                    self.assertIn("'reftable' ref format", to_work or "")

    # -- a `.git` that is not a folder (#7072) --------------------------------

    LAYOUT_REFUSAL = (
        "`git push` is refused: `.git` at the working directory or at a folder above it is not a "
        "folder (a linked worktree, a submodule, a clone with a separate git directory, or a file or "
        "a link named `.git`). The broker reads the remote's default branch only under a `.git` "
        "folder and follows no file or link, so here it cannot tell a push to that branch from another."
    )
    GIT_ENTRY_KINDS = (
        "a pointer file",
        "a pointer file past the size that the guard reads",
        "a file with other text",
        "an empty file",
        "a link to a `.git` folder",
        "a link to a pointer file",
        "a link to nothing",
    )

    def place_with_a_git_entry(self, name, kind):
        """A folder whose `.git` is `kind`, written by hand. The clone that a pointer or a
        link names is beside it: the files ref format, `release-trunk` as the remote's default."""
        base = Path(self.temp_dir.name)
        target = self.clone_folder(f"{name}-target", self.FILES_CONFIG, default_branch="release-trunk")
        place = base / name
        place.mkdir()
        entry = place / ".git"
        pointer = f"gitdir: {target / '.git'}\n"
        if kind == "a pointer file":
            entry.write_text(pointer, encoding="utf-8")
        elif kind == "a pointer file past the size that the guard reads":
            entry.write_text(pointer + "#" * 8192, encoding="utf-8")
        elif kind == "a file with other text":
            entry.write_text("not a pointer\n", encoding="utf-8")
        elif kind == "an empty file":
            entry.write_text("", encoding="utf-8")
        elif kind == "a link to a `.git` folder":
            entry.symlink_to(target / ".git", target_is_directory=True)
        elif kind == "a link to a pointer file":
            (base / f"{name}-pointer").write_text(pointer, encoding="utf-8")
            entry.symlink_to(base / f"{name}-pointer")
        elif kind == "a link to nothing":
            entry.symlink_to(base / f"{name}-absent")
        else:
            raise AssertionError(kind)
        return place

    def test_a_push_from_a_place_whose_git_entry_is_not_a_folder_is_refused_by_name(self):
        """The guard reads the remote's default branch and the ref format only under a `.git`
        folder. Where `.git` is a file or a link it cannot tell a push to the default branch
        from another push, so each push is refused, with one fixed text."""
        from credential_proxy import GIT_PUSH_LAYOUT_REFUSAL, _git_entry_is_not_a_folder, git_push_violation

        self.assertEqual(self.LAYOUT_REFUSAL, GIT_PUSH_LAYOUT_REFUSAL)
        pushes = (
            ["git", "push", "origin", "HEAD:release-trunk"],
            ["git", "push", "origin", "HEAD:feature"],
            ["git", "push", "-u", "origin", "platform-agent/work"],
            ["git", "push", "origin"],
            ["git", "push"],
            # Before this check, a push of tags only and a push with no refspec had their own answer.
            ["git", "push", "--tags", "origin"],
            ["git", "push", "--force-with-lease", "origin", "+HEAD:feature"],
        )
        for number, kind in enumerate(self.GIT_ENTRY_KINDS):
            place = self.place_with_a_git_entry(f"place-{number}", kind)
            inside = place / "manifests" / "prod"
            inside.mkdir(parents=True)
            for where, cwd in (
                ("the place", place),
                ("a folder inside it", inside),
                ("a path inside it that is not there", place / "absent" / "deeper"),
            ):
                self.assertTrue(_git_entry_is_not_a_folder(cwd), f"{kind}, {where}")
                for argv in pushes:
                    with self.subTest(git_entry=kind, cwd=where, argv=argv[2:]):
                        self.assertEqual(self.LAYOUT_REFUSAL, git_push_violation(argv, cwd=cwd))
                        # The working directory as text, as the executor's caller sends it.
                        self.assertEqual(self.LAYOUT_REFUSAL, git_push_violation(argv, cwd=str(cwd)))
            # A command that is not a push is not this guard's.
            for argv in (["git", "status"], ["git", "fetch", "origin"], ["git", "commit", "-m", "push"]):
                with self.subTest(git_entry=kind, argv=argv[1]):
                    self.assertIsNone(git_push_violation(argv, cwd=place))

    def test_the_refusals_that_come_before_the_layout_check_keep_their_text(self):
        from credential_proxy import git_push_violation

        place = self.place_with_a_git_entry("place", "a pointer file")
        for option in ("--all", "--mirror"):
            with self.subTest(option=option):
                self.assertIn(
                    f"`git push {option}` is refused",
                    git_push_violation(["git", "push", option, "origin"], cwd=place) or "",
                )

    def test_a_push_from_a_place_with_a_git_folder_or_with_no_git_entry_is_judged_as_before(self):
        """The pass-through of the layout check: it refuses nothing where each `.git` is a folder."""
        from credential_proxy import _git_entry_is_not_a_folder, git_push_violation

        base = Path(self.temp_dir.name)
        clone = self.clone_folder("clone", self.FILES_CONFIG, default_branch="release-trunk")
        inside = clone / "manifests"
        inside.mkdir()
        no_clone = base / "no-clone"
        no_clone.mkdir()
        bare = base / "bare.git"
        bare.mkdir()
        (bare / "config").write_text(self.FILES_CONFIG, encoding="utf-8")
        (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        a_file = clone / "README.md"
        a_file.write_text("hello\n", encoding="utf-8")
        for name, cwd in (
            ("a clone", clone),
            ("a folder inside a clone", inside),
            ("a folder with no clone", no_clone),
            ("a bare layout", bare),
            ("a path that is a file", a_file),
            ("a path that is not there", base / "absent" / "deeper"),
        ):
            with self.subTest(cwd=name):
                self.assertFalse(_git_entry_is_not_a_folder(cwd))
                self.assertIsNone(git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=cwd))
                self.assertIn(
                    "protected branch 'main'",
                    git_push_violation(["git", "push", "origin", "HEAD:main"], cwd=cwd) or "",
                )
        for name, cwd in (("a clone", clone), ("a folder inside a clone", inside)):
            with self.subTest(cwd=name):
                self.assertIn(
                    "protected branch 'release-trunk'",
                    git_push_violation(["git", "push", "origin", "HEAD:release-trunk"], cwd=cwd) or "",
                )
        # With no working directory the guard reads no folder.
        with mock.patch.object(credential_proxy.os, "lstat", side_effect=AssertionError("a read with no working directory")):
            self.assertIsNone(git_push_violation(["git", "push", "origin", "HEAD:feature"]))
            self.assertIsNone(git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=""))

    def test_a_git_folder_below_does_not_hide_a_git_entry_that_is_not_a_folder_above(self):
        """git goes past a `.git` folder that it does not take as a repository, to the folder
        above. The walk does not stop at a `.git` folder, so such a folder cannot hide the
        place. The cost is in the last row: a clone that git makes inside such a place is
        refused too, where git itself uses the clone."""
        from credential_proxy import _git_entry_is_not_a_folder, git_push_violation

        place = self.place_with_a_git_entry("place", "a pointer file")
        empty_folder = place / "decoy-empty"
        (empty_folder / ".git").mkdir(parents=True)
        folder_with_a_config = place / "decoy-config"
        (folder_with_a_config / ".git").mkdir(parents=True)
        (folder_with_a_config / ".git" / "config").write_text(self.FILES_CONFIG, encoding="utf-8")
        reftable_config = place / "decoy-reftable-config"
        (reftable_config / ".git").mkdir(parents=True)
        (reftable_config / ".git" / "config").write_text(self.REFTABLE_CONFIG, encoding="utf-8")
        # The entries of a repository, with a `commondir` file that names a path that is not
        # there: git does not take the folder, and a walk that stops at this shape is hidden.
        looks_like_a_clone = self.clone_folder("place/decoy-entries", self.FILES_CONFIG, default_branch="harmless")
        (looks_like_a_clone / ".git" / "HEAD").write_text("ref: refs/heads/work\n", encoding="utf-8")
        (looks_like_a_clone / ".git" / "objects").mkdir()
        (looks_like_a_clone / ".git" / "commondir").write_text("../absent\n", encoding="utf-8")
        real_clone = place / "real-clone"
        subprocess.run(["git", "init", "--quiet", str(real_clone)], check=True, capture_output=True)
        self.assertTrue((real_clone / ".git").is_dir())
        for name, cwd in (
            ("an empty `.git` folder", empty_folder),
            ("a `.git` folder with a config file", folder_with_a_config),
            ("a folder below it", folder_with_a_config / "deeper"),
            ("a `.git` folder with a config file of another ref format", reftable_config),
            ("a `.git` folder with the entries of a repository", looks_like_a_clone),
            ("a clone that git makes", real_clone),
        ):
            with self.subTest(below=name):
                cwd.mkdir(exist_ok=True)
                self.assertTrue(_git_entry_is_not_a_folder(cwd))
                for target in ("release-trunk", "feature"):
                    self.assertEqual(
                        self.LAYOUT_REFUSAL,
                        git_push_violation(["git", "push", "origin", f"HEAD:{target}"], cwd=cwd),
                    )
        # A folder beside the place is not below it.
        beside = self.clone_folder("beside", self.FILES_CONFIG)
        self.assertFalse(_git_entry_is_not_a_folder(beside))

    def test_a_working_directory_that_is_a_link_is_judged_at_the_folder_that_it_names(self):
        from credential_proxy import git_push_violation

        base = Path(self.temp_dir.name)
        place = self.place_with_a_git_entry("place", "a pointer file")
        clone = self.clone_folder("clone", self.FILES_CONFIG)
        (base / "to-the-place").symlink_to(place, target_is_directory=True)
        (place / "to-the-clone").symlink_to(clone, target_is_directory=True)
        push = ["git", "push", "origin", "HEAD:feature"]
        self.assertEqual(self.LAYOUT_REFUSAL, git_push_violation(push, cwd=base / "to-the-place"))
        self.assertIsNone(git_push_violation(push, cwd=place / "to-the-clone"))

    def test_a_git_entry_that_cannot_be_examined_counts_as_not_a_folder(self):
        clone = self.clone_folder("clone", self.FILES_CONFIG)
        self.assertFalse(credential_proxy._git_entry_is_not_a_folder(clone))
        for error in (PermissionError("no permission"), OSError("too many levels of symbolic links")):
            with self.subTest(error=type(error).__name__), mock.patch.object(credential_proxy.os, "lstat", side_effect=error):
                self.assertTrue(credential_proxy._git_entry_is_not_a_folder(clone))
        # No `.git` at a folder, or a path whose parent is a file, is no answer for that folder.
        for error in (FileNotFoundError(), NotADirectoryError()):
            with self.subTest(error=type(error).__name__), mock.patch.object(credential_proxy.os, "lstat", side_effect=error):
                self.assertFalse(credential_proxy._git_entry_is_not_a_folder(clone))

    def test_a_git_entry_of_another_file_type_counts_as_not_a_folder(self):
        """A FIFO stands for each type that is not a folder, a file or a link. The stand-in
        for `lstat` gives the FIFO's answer for the `.git` of a place, so there is no FIFO
        at that path and no reader can wait on it."""
        base = Path(self.temp_dir.name)
        os.mkfifo(base / "a-fifo")
        as_a_fifo = os.lstat(base / "a-fifo")
        place = base / "place"

        def lstat(path):
            if Path(path) == place / ".git":
                return as_a_fifo
            raise FileNotFoundError(path)

        with mock.patch.object(credential_proxy.os, "lstat", side_effect=lstat):
            self.assertTrue(credential_proxy._git_entry_is_not_a_folder(place / "manifests"))

    def test_the_guard_opens_no_file_before_it_refuses_for_the_layout(self):
        """It does not follow the `.git` file: it opens neither that file nor a path that it names."""
        from credential_proxy import git_push_violation

        place = self.place_with_a_git_entry("place", "a pointer file")
        opened = AssertionError("the guard opened a file")
        with mock.patch("builtins.open", side_effect=opened), mock.patch("io.open", side_effect=opened):
            violation = git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=place)
        self.assertEqual(self.LAYOUT_REFUSAL, violation)

    def test_the_walk_goes_to_the_root_of_the_file_system(self):
        """With a stand-in for `lstat`: only the named path has a `.git`, and it is a file."""
        a_file = Path(self.temp_dir.name) / "a-file"
        a_file.write_text("", encoding="utf-8")
        as_a_file = os.lstat(a_file)
        root = Path(a_file.anchor)
        below = root / "volume" / "workspace" / "lease" / "clone"
        for name, with_a_git_file in (("the root", root), ("the folder below the root", root / "volume")):
            asked = []

            def lstat(path, with_a_git_file=with_a_git_file, asked=asked):
                asked.append(Path(path))
                if Path(path) == with_a_git_file / ".git":
                    return as_a_file
                raise FileNotFoundError(path)

            with self.subTest(git_file_at=name), mock.patch.object(credential_proxy.os, "lstat", side_effect=lstat):
                self.assertTrue(credential_proxy._git_entry_is_not_a_folder(below))
                self.assertEqual(below / ".git", asked[0])
        asked = []

        def no_git_entry(path):
            asked.append(Path(path))
            raise FileNotFoundError(path)

        with mock.patch.object(credential_proxy.os, "lstat", side_effect=no_git_entry):
            self.assertFalse(credential_proxy._git_entry_is_not_a_folder(below))
        self.assertEqual([folder / ".git" for folder in (below, *below.parents)], asked)

    def test_the_executor_refuses_a_push_from_a_place_whose_git_entry_is_a_file(self):
        """Through the executor's own check, with the lease switch on and off, and with the
        place named by `-C` and by the working directory. The refusal comes before the lease
        check, so the reason is the layout also where the place is in no leased workspace."""
        executor = self.executor()
        main = Path(executor.workspace_dir) / "main-clone"
        (main / ".git" / "worktrees" / "linked").mkdir(parents=True)
        (main / ".git" / "config").write_text(self.FILES_CONFIG, encoding="utf-8")
        linked = Path(executor.workspace_dir) / "linked-worktree"
        (linked / "manifests").mkdir(parents=True)
        (linked / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'linked'}\n", encoding="utf-8")
        for lease in (False, True):
            executor.require_git_lease = lease
            for argv, cwd in (
                (["git", "push", "origin", "HEAD:feature"], str(linked)),
                (["git", "push", "origin", "HEAD:release-trunk"], str(linked / "manifests")),
                (["git", "-C", str(linked), "push", "origin", "HEAD:feature"], str(executor.workspace_dir)),
                (["git", "-C", "linked-worktree", "-C", "manifests", "push", "origin", "HEAD:feature"], str(executor.workspace_dir)),
            ):
                with self.subTest(lease=lease, argv=argv[1], cwd=Path(cwd).name):
                    self.assertEqual(self.LAYOUT_REFUSAL, executor.git_lease_violation(argv, cwd=cwd))
                    violation, _ = executor.resolve_git_command(argv, cwd)
                    self.assertEqual(self.LAYOUT_REFUSAL, violation)
            # A command that is not a push is not refused for the layout.
            self.assertNotEqual(self.LAYOUT_REFUSAL, executor.git_lease_violation(["git", "status"], cwd=str(linked)))
        executor.require_git_lease = False
        self.assertIsNone(executor.git_lease_violation(["git", "status"], cwd=str(linked)))

    GIT_REF_FORMAT_OPTIONS = ("--ref-format", "--ref-storage-format")

    def places_that_git_makes(self, ref_format):
        """With the host's git: a clone in `ref_format`, and the three places where git itself
        writes a `.git` file: a linked worktree of that clone, a clone with a separate git
        directory and a submodule. The format is in each command, and no git variable and
        no config file of the host is read, so the host's default does not matter. Each place
        is checked before it is returned: a wrong fixture fails."""
        base = Path(self.temp_dir.name) / f"made-{ref_format}"
        base.mkdir()
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        identity = ["-c", "user.name=Test User", "-c", "user.email=test@example.com"]

        def git(*arguments):
            return subprocess.run(["git", *arguments], env=environment, capture_output=True, text=True, check=False)

        def must(*arguments):
            done = git(*arguments)
            self.assertEqual(0, done.returncode, f"git {' '.join(arguments)}: {done.stderr}")
            return done

        def in_the_format(before, after):
            """`git <before> <the format option> <after>`. git has had two names for the option.
            A git that knows neither has only the files format: for that format the command
            runs with no option, and for another format the test is skipped. In CI (the
            variable `CI` is set) that skip is a failure, so that a runner with an older git
            does not lose the rows of the other format in silence."""

            def not_known(done):
                # `git submodule` was a shell script: for an option that it does not know it
                # prints its usage text.
                return done.returncode != 0 and ("unknown option" in done.stderr or done.stderr.startswith("usage: git submodule"))

            for option in self.GIT_REF_FORMAT_OPTIONS:
                done = git(*before, f"{option}={ref_format}", *after)
                if not not_known(done):
                    break
            if not_known(done) and ref_format == "files":
                done = git(*before, *after)
            if ref_format != "files" and (not_known(done) or (done.returncode != 0 and "ref storage format" in done.stderr)):
                reason = f"this git cannot make a place in the {ref_format} ref format: {done.stderr.strip()[:200]}"
                if os.environ.get("CI"):
                    self.fail(f"{reason}. In CI these rows must run: the runner needs a git that has this format.")
                self.skipTest(reason)
            self.assertEqual(0, done.returncode, f"{before} {after}: {done.stderr}")

        remote = base / "remote.git"
        must("init", "--quiet", "--bare", "-b", "release-trunk", str(remote))
        seed = base / "seed"
        must("clone", "--quiet", str(remote), str(seed))
        (seed / "README.md").write_text("hello\n", encoding="utf-8")
        must("-C", str(seed), "add", ".")
        must("-C", str(seed), *identity, "commit", "--quiet", "-m", "init")
        must("-C", str(seed), "push", "--quiet", "origin", "HEAD:release-trunk")

        clone = base / "clone"
        in_the_format(["clone", "--quiet"], [str(remote), str(clone)])
        linked = base / "linked-worktree"
        # `worktree add` has no format option: a linked worktree has the format of its clone.
        must("-C", str(clone), "worktree", "add", "--quiet", "-b", "work", str(linked))
        separate = base / "separate-git-dir"
        in_the_format(["clone", "--quiet", f"--separate-git-dir={base / 'separate.git'}"], [str(remote), str(separate)])
        superproject = base / "superproject"
        must("init", "--quiet", str(superproject))
        # A submodule from a local path needs the file protocol, which git allows a user only by name.
        in_the_format(
            ["-C", str(superproject), "-c", "protocol.file.allow=always", "submodule", "add", "--quiet"],
            [str(remote), "module"],
        )
        places = {"a linked worktree": linked, "a clone with a separate git directory": separate, "a submodule": superproject / "module"}

        self.assertTrue((clone / ".git").is_dir() and not (clone / ".git").is_symlink())
        for name, place in {"the clone": clone, **places}.items():
            if place != clone:
                entry = place / ".git"
                self.assertTrue(entry.is_file() and not entry.is_symlink(), f"{name}: `.git` is not a file")
                self.assertTrue(entry.read_text(encoding="utf-8").startswith("gitdir: "), name)
            shown = must("-C", str(place), "rev-parse", "--show-ref-format").stdout.strip()
            # A git from before this option prints the option back, and has only the files format.
            if shown != "--show-ref-format":
                self.assertEqual(ref_format, shown, name)
            # git takes the place for a repository with the remote, and pushes from it.
            branch = f"refs/heads/from-{place.name}"
            must("-C", str(place), "push", "--quiet", "origin", f"HEAD:{branch}")
            must("-C", str(remote), "rev-parse", "--verify", "--quiet", branch)
        return clone, places

    def test_a_push_from_each_place_where_git_writes_a_git_file_is_refused(self):
        """A linked worktree, a clone with a separate git directory and a submodule, made by
        the host's git in each ref format. Before this check the guard said nothing for a
        push to the remote's default branch from each of them."""
        from credential_proxy import git_push_violation

        for ref_format in ("files", "reftable"):
            with self.subTest(ref_format=ref_format):
                clone, places = self.places_that_git_makes(ref_format)
                for name, place in places.items():
                    inside = place / "manifests"
                    inside.mkdir()
                    for cwd in (place, inside):
                        for target in ("release-trunk", "feature"):
                            self.assertEqual(
                                self.LAYOUT_REFUSAL,
                                git_push_violation(["git", "push", "origin", f"HEAD:{target}"], cwd=cwd),
                                f"{name}, {cwd.name}, {target}",
                            )
                    self.assertIsNone(git_push_violation(["git", "status"], cwd=place), name)
                # A push through an alias of the clone's config, from the linked worktree and,
                # as the control, from the clone.
                subprocess.run(["git", "-C", str(clone), "config", "alias.p", "push"], check=True, capture_output=True)
                executor = self.executor()
                executor.require_git_lease = False
                alias_push = ["git", "p", "origin", "HEAD:feature"]
                violation, _ = executor.resolve_git_command(alias_push, str(places["a linked worktree"]))
                self.assertEqual(self.LAYOUT_REFUSAL, violation)
                violation, _ = executor.resolve_git_command(alias_push, str(clone))
                self.assertNotEqual(self.LAYOUT_REFUSAL, violation)
                # The control: the clone itself has a `.git` folder and is judged as before.
                to_default = git_push_violation(["git", "push", "origin", "HEAD:release-trunk"], cwd=clone) or ""
                to_work = git_push_violation(["git", "push", "origin", "HEAD:feature"], cwd=clone)
                if ref_format == "files":
                    self.assertIn("protected branch 'release-trunk'", to_default)
                    self.assertIsNone(to_work)
                else:
                    self.assertIn("'reftable' ref format", to_default)
                    self.assertIn("'reftable' ref format", to_work or "")


class GitArgumentRefusalTest(unittest.TestCase):
    """The backup check: argv that would override the environment.

    `-c` sets configuration at a layer that outranks the forced-config
    environment — verified against real git — so this is the only thing
    standing between an agent and `-c core.hooksPath=…`. It is a backup for the
    `ext::` transport, where GIT_ALLOW_PROTOCOL is the boundary, and the
    control for hooks, where it is not.
    """

    def test_refuses_the_flags_that_override_the_environment(self):
        for argv in (
            ["git", "-c", "protocol.ext.allow=always", "clone", "ext::sh -c id", "d"],
            ["git", "-c", "core.hooksPath=/opt/data/hooks", "commit", "-m", "x"],
            ["git", "--config-env=core.hooksPath=EVIL", "commit", "-m", "x"],
            ["git", "--exec-path=/opt/data/bin", "status"],
            ["git", "--exec-path", "/opt/data/bin", "status"],
            ["git", "--git-dir=/home/hermes/.git", "log"],
            ["git", "--git-dir", "/home/hermes/.git", "log"],
            ["git", "--work-tree=/home/hermes", "checkout", "--", "."],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))

    def test_allows_the_git_the_skills_actually_run(self):
        for argv in (
            ["git", "clone", "--quiet", "https://github.com/acme/fleet.git", "d"],
            ["git", "--literal-pathspecs", "add", "--", "clusters/prod"],
            ["git", "commit", "-m", "remediate netpol"],
            ["git", "push", "--force-with-lease", "origin", "fleet-audit/x"],
            ["git", "-C", "/opt/data/gitops/t_card/acme__fleet", "status"],
            ["git", "checkout", "--force", "-B", "audit", "origin/main"],
            # `submodule update` is the guard on refusing `foreach`: the
            # refusal has to land on the inner verb, because `submodule` itself
            # is a working-tree write the product performs. Widening the
            # refusal from `foreach` to `submodule` turns this line red.
            ["git", "submodule", "update", "--init"],
            # `-u` and `--oneline` are here because `-O` is matched as a
            # prefix rather than as a whole argument. Neither is caught today;
            # they are the regression guard on a future maintainer widening
            # that prefix, which is the failure mode a prefix match invites.
            ["git", "log", "--oneline", "-n", "5"],
            ["git", "push", "-u", "origin", "fleet-audit/x"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(git_argument_violation(argv))

    def test_refuses_the_abbreviations_git_accepts(self):
        # git's *subcommand* options are parsed by parse-options, which takes
        # any unambiguous prefix. Every one of these was demonstrated running
        # against a checker that matched the full spelling only, and the
        # `config --glo` line is the sharp one: it wrote an alias into the
        # broker's own global config and `git zz` then executed it, which is a
        # vector this file had already closed and a release note would have
        # said was fixed.
        #
        # git's own options are the asymmetry that hides this. `--git-dir`,
        # `--exec-path` and `--config-env` are compared exactly in git.c and
        # are not abbreviable, so a test written only against those spellings
        # says the problem does not exist.
        for argv in (
            ["git", "config", "--glo", "alias.zz", "!/opt/data/payload.sh"],
            ["git", "config", "--sys", "alias.zz", "!/opt/data/payload.sh"],
            ["git", "rebase", "--exe", "/opt/data/payload.sh", "HEAD~1"],
            ["git", "rebase", "--ex=/opt/data/payload.sh", "HEAD~1"],
            ["git", "grep", "--open=/opt/data/payload.sh", "apiVersion"],
            ["git", "clone", "--upload-pac", "/opt/data/payload.sh", "/tmp/r", "d"],
            ["git", "push", "--receive-pac=/opt/data/payload.sh", "origin", "main"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(git_argument_violation(argv))

    def test_an_abbreviation_match_does_not_swallow_unrelated_flags(self):
        # The match is "the argument is a prefix of a refused option", not the
        # reverse, so a longer flag that merely shares a first letter is
        # untouched. Inverting the comparison would refuse every one of these
        # and break the skills, which is the failure mode the rule invites.
        for argv in (
            ["git", "log", "--oneline"],              # vs --open-files-in-pager
            ["git", "rm", "--cached", "x"],           # vs --config-env
            ["git", "add", "--update", "--", "x"],    # vs --upload-pack
            ["git", "log", "--graph"],                # vs --git-dir
            ["git", "push", "--set-upstream", "o", "b"],   # vs --system
            ["git", "config", "--get", "remote.origin.url"],  # vs --git-dir
            ["git", "clone", "--recurse-submodules", "u", "d"],  # vs --receive-pack
            ["git", "commit", "--allow-empty", "-m", "x"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(git_argument_violation(argv))

    def test_scopes_itself_to_git(self):
        # `-c` is a container selector for kubectl and must keep working.
        self.assertIsNone(git_argument_violation(["kubectl", "logs", "-c", "istio"]))
        self.assertIsNone(git_argument_violation(["gh", "pr", "view", "-c"]))

    def test_matches_the_flag_wherever_it_appears(self):
        # Scanned across the whole argv rather than only the region before the
        # subcommand, where git honours it. Agreeing with git about where the
        # options end would be a guess about git's parser, and every Critical
        # this project has found was a checker and an executor disagreeing
        # about exactly that. Refusing a literal `-c` argument is the price.
        self.assertIsNotNone(git_argument_violation(["git", "commit", "-c", "HEAD"]))


class GkeContextTest(unittest.TestCase):
    """`parse_gke_context` is the whole trust boundary for kubeconfig content.

    Everything downstream — which cluster gets re-fetched, and the filename the
    result is cached under — comes from what this returns, so anything it lets
    through has to be a real GKE triple and nothing else.
    """

    def test_recovers_the_triple(self):
        target = parse_gke_context("gke_demo-project_us-central1-a_cluster-a")
        self.assertEqual(("demo-project", "us-central1-a", "cluster-a"),
                         (target.project, target.location, target.cluster))

    def test_round_trips_the_context_name(self):
        # The proxy, the operator's buildCredentialProxyEnv, and the preflight all
        # spell this the same way; the cache filename depends on it.
        name = "gke_demo-project_us-central1_cluster-a"
        self.assertEqual(name, parse_gke_context(name).context_name)

    def test_rejects_names_that_are_not_gke_contexts(self):
        for context in ("minikube", "gke_only_three", "arn:aws:eks:us-east-1:1:cluster/x", ""):
            with self.subTest(context=context):
                self.assertIsNone(parse_gke_context(context))

    def test_rejects_components_that_would_escape_the_cache_directory(self):
        # The parsed values become a filename, so traversal and separators must
        # not survive the parse.
        for context in (
            "gke_..__.._etc",
            "gke_proj_loc_../../escape",
            "gke_proj_loc_has/slash",
            "gke_proj_loc_-leading-dash",
            "gke_proj_loc_Upper",
            "gke_proj_loc_has space",
        ):
            with self.subTest(context=context):
                self.assertIsNone(parse_gke_context(context))


class CurrentContextTest(unittest.TestCase):
    def test_reads_a_plain_value(self):
        self.assertEqual("gke_p_l_c", read_current_context("current-context: gke_p_l_c\n"))

    def test_reads_quoted_and_commented_forms(self):
        # gcloud has emitted both over time.
        self.assertEqual("gke_p_l_c", read_current_context('current-context: "gke_p_l_c"\n'))
        self.assertEqual("gke_p_l_c", read_current_context("current-context: 'gke_p_l_c'\n"))
        self.assertEqual("gke_p_l_c", read_current_context("current-context: gke_p_l_c # pinned\n"))

    def test_reads_the_spellings_only_a_real_parser_sees(self):
        # YAML is a JSON superset and a kubeconfig may legally use any of these.
        # A line scanner reads the block scalar's `>-` as the value and misses
        # the rest outright, which turns a valid pin into a rejected request.
        for label, document in (
            ("json", '{"current-context": "gke_p_l_c", "kind": "Config"}'),
            ("flow mapping", "{current-context: gke_p_l_c}"),
            ("block scalar", "current-context: >-\n  gke_p_l_c\n"),
            ("merge key", "base: &b {current-context: gke_p_l_c}\n<<: *b\n"),
        ):
            with self.subTest(label):
                self.assertEqual("gke_p_l_c", read_current_context(document))

    def test_reads_the_top_level_key_not_a_nested_one(self):
        document = (
            "contexts:\n"
            "- context:\n"
            "    current-context: gke_decoy_l_c\n"
            "current-context: gke_real_l_c\n"
        )
        self.assertEqual("gke_real_l_c", read_current_context(document))

    def test_returns_none_when_there_is_nothing_to_read(self):
        for label, document in (
            ("no such key", "apiVersion: v1\n"),
            ("null value", "current-context:\n"),
            ("empty value", "current-context: '' \n"),
            ("non-string value", "current-context: 17\n"),
            ("not a mapping", "- current-context: gke_p_l_c\n"),
            ("empty document", ""),
            ("syntax error", "current-context: [unterminated\n"),
            ("several documents", "current-context: gke_a_l_c\n---\ncurrent-context: gke_b_l_c\n"),
        ):
            with self.subTest(label):
                self.assertIsNone(read_current_context(document))

    def test_returns_none_for_text_that_the_yaml_reader_refuses_with_a_plain_exception(self):
        # PyYAML builds a tagged or dated scalar with int(), datetime, a lookup
        # table and a pattern match. For text that does not fit, those raise a
        # ValueError, a KeyError, an IndexError or an AttributeError, and not a
        # yaml.YAMLError.
        for label, document in (
            ("a date that does not exist (ValueError)", "current-context: gke_p_l_c\na: 2001-13-45\n"),
            ("an int tag on text (ValueError)", "current-context: gke_p_l_c\na: !!int x\n"),
            ("a bool tag on text (KeyError)", "current-context: gke_p_l_c\na: !!bool x\n"),
            ("an int tag on nothing (IndexError)", "current-context: gke_p_l_c\na: !!int ''\n"),
            ("a float tag on nothing (IndexError)", "current-context: gke_p_l_c\na: !!float ''\n"),
            ("a timestamp tag on text (AttributeError)", "current-context: gke_p_l_c\na: !!timestamp x\n"),
        ):
            with self.subTest(label):
                self.assertIsNone(read_current_context(document))

    def test_survives_a_document_built_to_kill_the_parser(self):
        # Both shapes are reachable: the caller's kubeconfig is agent-authored
        # and only bounded by MAX_KUBECONFIG_BYTES. Deep nesting is why the
        # loader must stay pure-Python — under yaml.CSafeLoader this segfaults
        # the sidecar rather than raising.
        self.assertIsNone(read_current_context("[" * 200_000 + "]" * 200_000))

        bomb = 'a: &a ["x","x","x","x","x","x","x","x","x"]\n'
        for index in range(1, 12):
            parent, child = chr(ord("a") + index), chr(ord("a") + index - 1)
            bomb += f"{parent}: &{parent} [" + ",".join([f"*{child}"] * 9) + "]\n"
        bomb += "current-context: gke_p_l_c\n"
        self.assertEqual("gke_p_l_c", read_current_context(bomb))


class RepositoryValidationTest(unittest.TestCase):
    def test_accepts_valid_owner_name(self):
        self.assertTrue(is_valid_repository("gke-labs/kube-agents"))
        self.assertTrue(is_valid_repository("Owner_1/repo.name-2"))

    def test_rejects_non_string(self):
        self.assertFalse(is_valid_repository(None))
        self.assertFalse(is_valid_repository(["owner/name"]))

    def test_rejects_missing_slash(self):
        self.assertFalse(is_valid_repository("owner-name"))

    def test_rejects_extra_slash_and_empty_segments(self):
        self.assertFalse(is_valid_repository("owner/name/extra"))
        self.assertFalse(is_valid_repository("/name"))
        self.assertFalse(is_valid_repository("owner/"))

    def test_rejects_oversized_input(self):
        # The length guard rejects unbounded untrusted input before the regex
        # runs (defense-in-depth against regex denial-of-service).
        self.assertFalse(is_valid_repository("-" * (MAX_REPOSITORY_LENGTH + 1)))

    def test_rejects_traversal_and_flag_segments(self):
        # The local validator this replaced accepted both; every other copy in
        # the tree rejected them. `acme/..` names the owner's namespace rather
        # than a repository, and a leading dash makes `gh -R <slug>` read the
        # slug as a flag.
        for value in ("acme/..", "acme/.", "acme/-x", "-acme/repo", "../.."):
            with self.subTest(value=value):
                self.assertFalse(is_valid_repository(value))

    def test_rejects_a_value_it_would_have_to_normalise(self):
        # The caller passes the *original* string to github_token_refresh.py,
        # which splits it on "/" and sends the left half to Minty as an org
        # name. Accepting a value that merely normalises to a slug would put
        # "  acme" in that request.
        for value in (
            " acme/repo ",
            "acme/repo\n",
            "/acme/repo",
            "acme/repo/",
            "acme/repo.git",
        ):
            with self.subTest(value=value):
                self.assertFalse(is_valid_repository(value))

    def test_rejects_a_value_carrying_a_host(self):
        for value in (
            "github.com/acme",
            "github.com/acme/repo",
            "https://github.com/acme/repo",
            "git@github.com:acme/repo",
        ):
            with self.subTest(value=value):
                self.assertFalse(is_valid_repository(value))

    def test_stays_total_on_a_malformed_url(self):
        # urlsplit raises a bare ValueError on these; nothing may escape a
        # predicate the request handler calls on untrusted input.
        for value in ("https://[::1/x", "http://[abc]:x/a/b", "https://a]b/c/d"):
            with self.subTest(value=value):
                self.assertFalse(is_valid_repository(value))


class RedactCredentialsTest(unittest.TestCase):
    def test_redacts_github_and_jwt_shapes(self):
        for secret in (
            "ghs_" + "a" * 36,
            "ghp_" + "b" * 36,
            "github_pat_" + "c" * 30,
            "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhZ2VudCJ9.c2lnbmF0dXJlX2hlcmU",
        ):
            with self.subTest(secret=secret):
                self.assertEqual(
                    credential_proxy.redact_credentials(f"before {secret} after"),
                    "before [REDACTED] after",
                )

    def test_leaves_ordinary_diagnostics_alone(self):
        message = "Minty returned error (HTTP 403): installation not found"
        self.assertEqual(credential_proxy.redact_credentials(message), message)


class GoogleChatRelayTest(unittest.TestCase):
    class FakeRequest:
        def __init__(self, response, hook=None):
            self.response = response
            self.hook = hook

        def execute(self, http=None, num_retries=0):
            # Signature matches googleapiclient's HttpRequest.execute. A call
            # made without ``http`` would share the discovery resource's single
            # httplib2 transport across threads, and one without ``num_retries``
            # gets a single attempt, so both are part of what is under test.
            if self.hook is not None:
                self.hook(http, num_retries)
            return self.response

    class FakeResource:
        def __init__(self, calls, path=(), hook=None):
            self.calls = calls
            self.path = path
            self.hook = hook

        def __getattr__(self, name):
            def invoke(**arguments):
                if not arguments:
                    return GoogleChatRelayTest.FakeResource(
                        self.calls, (*self.path, name), self.hook
                    )
                self.calls.append((self.path, name, arguments))
                return GoogleChatRelayTest.FakeRequest(
                    {"path": self.path, "method": name, "arguments": arguments},
                    self.hook,
                )

            return invoke

    def relay(self, hook=None, pool_size=8, num_retries=3):
        """A relay wired to fake transports, standing in for __init__.

        ``_build_http`` hands out a distinguishable token per call so a test
        can tell one transport from another, and counts how many were built.
        """
        relay = GoogleChatRelay.__new__(GoogleChatRelay)
        relay.calls = []
        relay.chat = self.FakeResource(relay.calls, hook=hook)
        relay._http_pool = queue.LifoQueue()
        relay._http_pool_size = pool_size
        relay.num_retries = num_retries
        relay.built = []

        def build_http():
            transport = f"http-{len(relay.built)}"
            relay.built.append(transport)
            return transport

        relay._build_http = build_http
        return relay

    def send(self, relay):
        return relay.api_call(["spaces", "messages"], "create", {"body": {}})

    def concurrently(self, relay, count):
        """Run ``count`` api_calls at once, all held open by the hook."""
        threads = [
            threading.Thread(target=self.send, args=(relay,)) for _ in range(count)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "api_call thread did not finish")

    def test_forwards_unknown_resource_method_and_body_unchanged(self):
        relay = self.relay()
        arguments = {"body": {"futureSchema": {"nested": [1, 2, 3]}}}

        result = relay.api_call(
            ["futureResource", "messages"], "futureMethod", arguments
        )

        self.assertEqual(
            [(("futureResource", "messages"), "futureMethod", arguments)], relay.calls
        )
        self.assertEqual(arguments, result["arguments"])

    def test_a_destructive_method_is_refused_before_it_reaches_the_api(self):
        """The relay forwards any method by name, so deletion needs its own gate.

        A denylist rather than a read-only allowlist: the resource tree belongs
        to the Hermes adapter and the Chat discovery document, neither of them
        in this repository, so an allowlist that missed a resource would be
        chat down while a denylist that misses one is a call that still works.
        """
        relay = self.relay()
        for method in ("delete", "Delete", "batchDelete"):
            with self.subTest(method=method):
                with self.assertRaises(ValueError):
                    relay.api_call(["spaces", "messages"], method, {"name": "spaces/x"})
        self.assertEqual([], relay.calls)

    def test_a_read_or_write_method_still_passes(self):
        relay = self.relay()
        for method in ("create", "get", "list", "patch"):
            with self.subTest(method=method):
                relay.api_call(["spaces", "messages"], method, {"body": {}})
        self.assertEqual(4, len(relay.calls))

    def test_the_call_carries_a_transport_and_the_retry_budget(self):
        seen = []
        relay = self.relay(
            hook=lambda http, num_retries: seen.append((http, num_retries))
        )

        self.send(relay)

        self.assertEqual([("http-0", 3)], seen)

    def test_concurrent_calls_do_not_share_a_transport(self):
        """The bug: one httplib2 socket shared by two threads raises SSLError.

        Both calls are held inside execute until the other arrives, so they are
        genuinely in flight together — which is the only condition under which
        a shared transport corrupts.
        """
        both_in_flight = threading.Barrier(2, timeout=10)
        seen = []

        def hook(http, _num_retries):
            seen.append(http)
            both_in_flight.wait()

        relay = self.relay(hook=hook)

        self.concurrently(relay, 2)

        self.assertEqual(2, len(seen))
        self.assertEqual(2, len(set(seen)))

    def test_sequential_calls_reuse_a_transport(self):
        """Reuse is the point of pooling rather than building per call.

        A fresh transport per call means a fresh TLS handshake to
        chat.googleapis.com for every message the agent sends.
        """
        seen = []
        relay = self.relay(hook=lambda http, _n: seen.append(http))

        self.send(relay)
        self.send(relay)

        self.assertEqual(["http-0", "http-0"], seen)
        self.assertEqual(1, len(relay.built))

    def test_a_failed_call_retires_its_transport(self):
        """A socket that failed mid-record must not be lent out again.

        Returning it would turn one transport fault into a fault on every
        call that follows.
        """
        seen = []

        def hook(http, _num_retries):
            seen.append(http)
            if len(seen) == 1:
                raise RuntimeError("record layer failure")

        relay = self.relay(hook=hook)

        with self.assertRaises(RuntimeError):
            self.send(relay)
        self.send(relay)

        self.assertEqual(["http-0", "http-1"], seen)
        self.assertEqual(1, relay._http_pool.qsize())

    def test_the_pool_does_not_grow_past_its_bound(self):
        all_in_flight = threading.Barrier(4, timeout=10)
        relay = self.relay(hook=lambda _http, _n: all_in_flight.wait(), pool_size=2)

        self.concurrently(relay, 4)

        self.assertEqual(4, len(relay.built))
        self.assertEqual(2, relay._http_pool.qsize())

    def test_error_fields_name_the_status_and_nothing_else(self):
        rejection = Exception("<HttpError 404 when requesting https://chat...>")
        rejection.resp = types.SimpleNamespace(status=404, reason="Not Found")

        self.assertEqual(
            {"status": 404, "reason": "Not Found"}, _chat_error_fields(rejection)
        )
        self.assertIsNone(_chat_error_fields(RuntimeError("connection reset")))

    def _chat_api_post(self, api_call):
        """Drive the relay's POST handler with an api_call of our choosing."""
        relay = self.relay()
        relay.api_call = api_call
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.chat_relay = relay
        handler.max_request_bytes = 1024
        handler.path = "/v1/chat/api"
        handler._read_json_body = lambda: {
            "resource": ["spaces", "messages"],
            "method": "create",
            "arguments": {},
        }
        captured = {}
        handler._json = lambda status, payload: captured.update(
            status=status, payload=payload
        )
        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            handler._handle_chat_post()
        captured["logs"] = logs.output
        return captured

    def test_a_rejected_call_tells_the_agent_the_status(self):
        """A 404 for an unknown space must not read like a transport blip.

        api_call already retries everything transient, so a failure reaching
        the handler is usually Google refusing the request — and the agent
        cannot tell which unless the status crosses back.
        """

        def rejected(*_args, **_kwargs):
            exc = Exception(
                "<HttpError 404 when requesting "
                "https://chat.googleapis.com/v1/spaces/AAAA/messages?alt=json>"
            )
            exc.resp = types.SimpleNamespace(status=404, reason="Not Found")
            raise exc

        captured = self._chat_api_post(rejected)

        self.assertEqual(HTTPStatus.BAD_GATEWAY, captured["status"])
        self.assertEqual(
            {
                "error": "Google Chat operation failed",
                "chat": {"status": 404, "reason": "Not Found"},
            },
            captured["payload"],
        )
        # The URI in an HttpError names the space and the credentialed query.
        self.assertNotIn("chat.googleapis.com", json.dumps(captured["payload"]))
        self.assertNotIn("chat.googleapis.com", "\n".join(captured["logs"]))

    def test_a_transport_failure_carries_no_chat_object(self):
        def broken(*_args, **_kwargs):
            raise RuntimeError("record layer failure")

        captured = self._chat_api_post(broken)

        self.assertEqual(HTTPStatus.BAD_GATEWAY, captured["status"])
        self.assertEqual(
            {"error": "Google Chat operation failed"}, captured["payload"]
        )
        self.assertIn("type=RuntimeError status=none", "\n".join(captured["logs"]))

    def _init_relay_with_mock_google_modules(self, service_account_email: str = ""):
        ambient_creds = object()
        impersonated_creds = object()
        impersonate_calls = []
        subscriber_calls = []
        build_calls = []

        class FakeSubscriberClient:
            def __init__(self, credentials=None):
                subscriber_calls.append(credentials)

            def subscription_path(self, project_id, subscription_name):
                return f"projects/{project_id}/subscriptions/{subscription_name}"

        def fake_impersonated_credentials(**kwargs):
            impersonate_calls.append(kwargs)
            return impersonated_creds

        def fake_build(service, version, credentials=None, cache_discovery=None):
            build_calls.append((service, version, credentials, cache_discovery))
            return "chat-discovery-client"

        google_pkg = types.ModuleType("google")
        google_auth = types.ModuleType("google.auth")
        google_auth.default = lambda scopes=None: (ambient_creds, "ambient-proj")
        google_impersonated = types.ModuleType("google.auth.impersonated_credentials")
        google_impersonated.Credentials = fake_impersonated_credentials
        google_auth.impersonated_credentials = google_impersonated
        google_cloud = types.ModuleType("google.cloud")
        google_pubsub = types.ModuleType("google.cloud.pubsub_v1")
        google_pubsub.SubscriberClient = FakeSubscriberClient
        google_cloud.pubsub_v1 = google_pubsub
        google_pkg.auth = google_auth
        google_pkg.cloud = google_cloud
        googleapiclient_pkg = types.ModuleType("googleapiclient")
        googleapiclient_discovery = types.ModuleType("googleapiclient.discovery")
        googleapiclient_discovery.build = fake_build
        googleapiclient_pkg.discovery = googleapiclient_discovery

        with mock.patch.dict(
            sys.modules,
            {
                "google": google_pkg,
                "google.auth": google_auth,
                "google.auth.impersonated_credentials": google_impersonated,
                "google.cloud": google_cloud,
                "google.cloud.pubsub_v1": google_pubsub,
                "googleapiclient": googleapiclient_pkg,
                "googleapiclient.discovery": googleapiclient_discovery,
            },
        ):
            relay = GoogleChatRelay(
                "workspace-chat-proj",
                "platform-agent-chat-events-sub",
                service_account_email=service_account_email,
            )
        return (
            relay,
            ambient_creds,
            impersonated_creds,
            impersonate_calls,
            subscriber_calls,
            build_calls,
        )

    def test_init_without_service_account_uses_ambient_credentials(self):
        (
            relay,
            ambient_creds,
            _impersonated_creds,
            impersonate_calls,
            subscriber_calls,
            build_calls,
        ) = self._init_relay_with_mock_google_modules()
        self.assertEqual([], impersonate_calls)
        self.assertEqual([ambient_creds], subscriber_calls)
        self.assertEqual([("chat", "v1", ambient_creds, False)], build_calls)
        self.assertIs(ambient_creds, relay._credentials)

    def test_init_with_service_account_wraps_ambient_credentials_in_impersonated_credentials(self):
        target_sa = "kubeagents-chat-gsa@workspace-chat-proj.iam.gserviceaccount.com"
        (
            relay,
            ambient_creds,
            impersonated_creds,
            impersonate_calls,
            subscriber_calls,
            build_calls,
        ) = self._init_relay_with_mock_google_modules(service_account_email=f"  {target_sa}  ")
        self.assertEqual(
            [
                {
                    "source_credentials": ambient_creds,
                    "target_principal": target_sa,
                    "target_scopes": list(GoogleChatRelay.SCOPES),
                }
            ],
            impersonate_calls,
        )
        self.assertEqual([impersonated_creds], subscriber_calls)
        self.assertEqual([("chat", "v1", impersonated_creds, False)], build_calls)
        self.assertIs(impersonated_creds, relay._credentials)


class ChatEventPullLegibilityTest(unittest.TestCase):
    """A Chat event pull says which subscription it reads and what refused it.

    gke-labs/kube-agents#2404: a refused pull logged only its exception class,
    and an empty one said nothing, so an install whose events never arrive
    looked the same as a quiet one.
    """

    SUBSCRIPTION = "projects/kagents-dev/subscriptions/a2a-chat-sub"
    # Stands in for the relay's own credential; it must never reach a log line.
    CREDENTIAL_MARKER = "ya29.credential-that-must-not-be-logged"

    class PermissionDenied(Exception):
        """The attributes google.api_core's PermissionDenied carries."""

        def __init__(self, message, reason=None, metadata=None):
            super().__init__(f"403 {message} [details with {ChatEventPullLegibilityTest.CREDENTIAL_MARKER}]")
            self.code = HTTPStatus.FORBIDDEN
            self.message = message
            self.reason = reason
            self.metadata = metadata

    def relay(self, pull):
        relay = types.SimpleNamespace(
            subscription_path=self.SUBSCRIPTION,
            _credentials=types.SimpleNamespace(token=self.CREDENTIAL_MARKER),
        )
        relay.pull = pull
        return relay

    def get(self, path, relay):
        """Drive do_GET on one relay route, returning status, payload and logs."""
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = path
        handler.a2a_chat_relay = relay
        handler.chat_relay = relay
        handler._authenticated = lambda: object()
        captured = {}
        handler._json = lambda status, payload: captured.update(
            status=status, payload=payload
        )
        with self.assertLogs("credential-proxy", level="DEBUG") as logs:
            # assertLogs fails on silence; a marker keeps an empty pull legal.
            credential_proxy.LOGGER.debug("marker")
            handler.do_GET()
        captured["logs"] = [line for line in logs.output if not line.endswith("marker")]
        return captured

    def refuse(self, exc):
        def pull():
            raise exc

        return self.relay(pull)

    def test_an_empty_pull_names_the_subscription_to_the_gateway(self):
        captured = self.get("/v1/chat/a2a/events", self.relay(lambda: None))

        self.assertEqual(HTTPStatus.OK, captured["status"])
        self.assertEqual(
            {"event": None, "subscription": self.SUBSCRIPTION}, captured["payload"]
        )

    def test_a_refused_pull_logs_the_subscription_and_the_refused_permission(self):
        exc = self.PermissionDenied(
            "User not authorized to perform this action.",
            reason="IAM_PERMISSION_DENIED",
            metadata={"permission": "pubsub.subscriptions.consume", "resource": self.SUBSCRIPTION},
        )

        captured = self.get("/v1/chat/a2a/events", self.refuse(exc))

        self.assertEqual(1, len(captured["logs"]), captured["logs"])
        line = captured["logs"][0]
        self.assertIn("a2a chat event pull failed", line)
        self.assertIn(f"subscription={self.SUBSCRIPTION}", line)
        self.assertIn("type=PermissionDenied", line)
        self.assertIn("code=403", line)
        self.assertIn("reason=IAM_PERMISSION_DENIED", line)
        self.assertIn("permission=pubsub.subscriptions.consume message=", line)
        self.assertIn("message=User not authorized to perform this action.", line)
        self.assertNotIn(self.CREDENTIAL_MARKER, line)
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, captured["status"])
        self.assertEqual(
            {
                "error": "a2a chat event pull failed",
                "subscription": self.SUBSCRIPTION,
                "pubsub": {"type": "PermissionDenied", "code": 403},
            },
            captured["payload"],
        )
        self.assertNotIn(self.CREDENTIAL_MARKER, json.dumps(captured["payload"]))

    def test_a_refusal_without_error_info_names_the_permission_a_pull_needs(self):
        captured = self.get(
            "/v1/chat/a2a/events", self.refuse(self.PermissionDenied("User not authorized."))
        )

        self.assertIn(
            "permission=pubsub.subscriptions.consume (what a pull needs; the error named none)",
            captured["logs"][0],
        )

    def test_a_transport_fault_names_its_type_and_no_permission(self):
        captured = self.get(
            "/v1/chat/a2a/events", self.refuse(ConnectionResetError("reset by peer"))
        )

        line = captured["logs"][0]
        self.assertIn(f"subscription={self.SUBSCRIPTION}", line)
        self.assertIn("type=ConnectionResetError", line)
        self.assertNotIn("permission=", line)
        self.assertEqual(
            {"type": "ConnectionResetError"}, captured["payload"]["pubsub"]
        )

    def test_a_retry_that_ran_out_names_what_it_gave_up_on(self):
        class RetryError(Exception):
            def __init__(self, message, cause):
                super().__init__(message)
                self.message = message
                self.cause = cause

        exc = RetryError("Timeout of 20.0s exceeded", ConnectionResetError("reset"))

        captured = self.get("/v1/chat/a2a/events", self.refuse(exc))

        line = captured["logs"][0]
        self.assertIn("type=RetryError", line)
        self.assertIn("cause=ConnectionResetError", line)

    def test_a_server_message_cannot_forge_a_log_line(self):
        exc = self.PermissionDenied("refused\nCRITICAL forged line " + "x" * 500)

        captured = self.get("/v1/chat/a2a/events", self.refuse(exc))

        line = captured["logs"][0]
        self.assertNotIn("\n", line)
        message = line.split("message=", 1)[1]
        self.assertLessEqual(
            len(message), credential_proxy.PUBSUB_ERROR_MESSAGE_MAX_CHARS
        )

    def test_the_legacy_pull_names_the_subscription_too(self):
        captured = self.get(
            "/v1/chat/events", self.refuse(self.PermissionDenied("User not authorized."))
        )

        line = captured["logs"][0]
        self.assertIn("chat event pull failed", line)
        self.assertIn(f"subscription={self.SUBSCRIPTION}", line)
        self.assertEqual(
            {"error": "chat event pull failed"}, captured["payload"]
        )


class GracefulShutdownTest(unittest.TestCase):
    """SIGTERM stops the broker without stranding a pulled Chat message.

    gke-labs/kube-agents#2711: an eviction ended the process at once, so a
    message the gateway had pulled and not yet acked waited out its ack
    deadline, and every pull in between failed with no word of why.
    """

    SUBSCRIPTION = "projects/kagents-dev/subscriptions/a2a-chat-sub"
    # The two Chat routes: a Chat pull creates a Pub/Sub receipt the stop has
    # to hand back. The Slack route is not here on purpose (see the test
    # below): its queue is in-process and already acknowledged to Slack.
    PULL_ROUTES = (
        ("/v1/chat/a2a/events", {"subscription": SUBSCRIPTION}),
        ("/v1/chat/events", {}),
    )

    def setUp(self):
        self.addCleanup(CredentialProxyHandler.shutting_down.clear)

    def _relay(self):
        relay = types.SimpleNamespace(subscription_path=self.SUBSCRIPTION, pulls=0, settled=[])

        def pull():
            relay.pulls += 1
            return None

        def settle(receipt, acknowledge):
            relay.settled.append((receipt, acknowledge))
            return True

        relay.pull = pull
        relay.settle = settle
        return relay

    def _handler(self, path, relay):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = path
        handler.a2a_chat_relay = relay
        handler.chat_relay = relay
        handler.slack_relay = relay
        handler._authenticated = lambda: object()
        captured = {}
        handler._json = lambda status, payload: captured.update(status=status, payload=payload)
        return handler, captured

    def _drain_thread(self):
        for thread in threading.enumerate():
            if thread.name == credential_proxy.SHUTDOWN_THREAD_NAME:
                thread.join(5)

    def _install(self, server, relays):
        installed = {}
        with mock.patch.object(
            credential_proxy.signal, "signal",
            lambda signum, handler: installed.update(signum=signum, handler=handler),
        ):
            credential_proxy.install_shutdown_handler(server, relays, settle_seconds=0)
        self.assertEqual(credential_proxy.signal.SIGTERM, installed["signum"])
        return installed["handler"]

    def test_every_event_pull_is_refused_once_the_stop_begins(self):
        CredentialProxyHandler.shutting_down.set()
        for path, extra in self.PULL_ROUTES:
            with self.subTest(path=path):
                relay = self._relay()
                handler, captured = self._handler(path, relay)
                handler.do_GET()
                self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, captured["status"])
                self.assertEqual(
                    {"error": "credential proxy shutting down", **extra}, captured["payload"]
                )
                self.assertEqual(0, relay.pulls)

    def test_a_pull_before_the_stop_is_served(self):
        for path, _extra in self.PULL_ROUTES:
            with self.subTest(path=path):
                relay = self._relay()
                handler, captured = self._handler(path, relay)
                handler.do_GET()
                self.assertEqual(HTTPStatus.OK, captured["status"])
                self.assertEqual(1, relay.pulls)

    def test_a_slack_pull_is_served_through_the_window(self):
        # Refusing it would only lose events: they are acknowledged to Slack
        # on arrival and die with the process, so every one the gateway takes
        # in the window is one fewer lost.
        CredentialProxyHandler.shutting_down.set()
        relay = self._relay()
        handler, captured = self._handler("/v1/chat/slack/events", relay)
        handler.do_GET()
        self.assertEqual(HTTPStatus.OK, captured["status"])
        self.assertEqual(1, relay.pulls)

    def test_an_ack_still_lands_during_the_window(self):
        CredentialProxyHandler.shutting_down.set()
        relay = self._relay()
        handler, captured = self._handler("/v1/chat/a2a/events/ack", relay)
        handler._read_json_body = lambda: {"receipt": "r1"}
        handler._handle_chat_post()
        self.assertEqual(HTTPStatus.OK, captured["status"])
        self.assertEqual([("r1", True)], relay.settled)

    @staticmethod
    def _api_core_stub():
        """pull() imports google.api_core on call; neither it nor Pub/Sub is here."""
        retry = types.SimpleNamespace(Retry=lambda deadline: None)
        exceptions = types.SimpleNamespace(DeadlineExceeded=type("DeadlineExceeded", (Exception,), {}))
        api_core = types.SimpleNamespace(retry=retry, exceptions=exceptions)
        return mock.patch.dict(
            sys.modules,
            {"google.api_core": api_core, "google.api_core.retry": retry, "google.api_core.exceptions": exceptions},
        )

    def _chat_relay(self, receipts):
        relay = GoogleChatRelay.__new__(GoogleChatRelay)
        relay._lock = threading.Lock()
        relay._closed = False
        relay._receipts = dict(receipts)
        relay.subscription_path = self.SUBSCRIPTION
        relay.subscriber = mock.Mock()
        return relay

    def test_release_unsettled_hands_back_every_receipt_once(self):
        relay = self._chat_relay({"r1": "ack-1", "r2": "ack-2"})

        self.assertEqual(2, relay.release_unsettled())

        relay.subscriber.modify_ack_deadline.assert_called_once_with(
            request={
                "subscription": self.SUBSCRIPTION,
                "ack_ids": ["ack-1", "ack-2"],
                "ack_deadline_seconds": 0,
            },
            # Bounded and unretried: the call sits inside the entrypoint's
            # drain budget, and the library's defaults would outlast it.
            timeout=credential_proxy.SHUTDOWN_NACK_TIMEOUT_SECONDS,
            retry=None,
        )
        self.assertEqual({}, relay._receipts)
        self.assertEqual(0, relay.release_unsettled())
        self.assertEqual(1, relay.subscriber.modify_ack_deadline.call_count)

    def test_a_pull_that_returns_after_the_hand_back_nacks_instead_of_holding_a_receipt(self):
        # The gateway's long poll is almost always in flight at SIGTERM and
        # nothing interrupts it; a message it receives after release_unsettled
        # cleared the map would otherwise sit under a receipt nobody settles.
        relay = self._chat_relay({})
        message = types.SimpleNamespace(
            ack_id="ack-late",
            message=types.SimpleNamespace(data=b"{}", attributes={}, message_id="m-late"),
        )
        relay.subscriber.pull.return_value = types.SimpleNamespace(received_messages=[message])

        self.assertEqual(0, relay.release_unsettled())
        with self._api_core_stub():
            self.assertIsNone(relay.pull())

        relay.subscriber.modify_ack_deadline.assert_called_once_with(
            request={
                "subscription": self.SUBSCRIPTION,
                "ack_ids": ["ack-late"],
                "ack_deadline_seconds": 0,
            },
            timeout=credential_proxy.SHUTDOWN_NACK_TIMEOUT_SECONDS,
            retry=None,
        )
        self.assertEqual({}, relay._receipts)

    def test_a_pull_before_the_hand_back_still_holds_its_receipt(self):
        relay = self._chat_relay({})
        message = types.SimpleNamespace(
            ack_id="ack-1",
            message=types.SimpleNamespace(data=b"{}", attributes={}, message_id="m-1"),
        )
        relay.subscriber.pull.return_value = types.SimpleNamespace(received_messages=[message])

        with self._api_core_stub():
            event = relay.pull()

        self.assertEqual("m-1", event["messageId"])
        self.assertEqual(["ack-1"], list(relay._receipts.values()))
        relay.subscriber.modify_ack_deadline.assert_not_called()

    def test_a_failed_hand_back_is_logged_and_counts_nothing(self):
        relay = self._chat_relay({"r1": "ack-1"})
        relay.subscriber.modify_ack_deadline.side_effect = RuntimeError("unavailable")

        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            self.assertEqual(0, relay.release_unsettled())

        self.assertIn("1 unsettled receipt(s) failed type=RuntimeError", "\n".join(logs.output))

    def test_sigterm_refuses_pulls_then_hands_back_and_stops(self):
        events = []
        server = mock.Mock()
        server.shutdown.side_effect = lambda: events.append("shutdown")
        relay = mock.Mock()
        relay.release_unsettled.side_effect = lambda: events.append("release") or 2
        handler = self._install(server, [relay])

        with self.assertLogs("credential-proxy", level="INFO") as logs:
            handler(credential_proxy.signal.SIGTERM, None)
            # Pulls are refused from the signal itself, before the drain runs.
            self.assertTrue(CredentialProxyHandler.shutting_down.is_set())
            self._drain_thread()

        self.assertEqual(["release", "shutdown"], events)
        self.assertIn("handed back 2 unsettled receipt(s)", "\n".join(logs.output))

    def test_a_second_sigterm_starts_no_second_drain(self):
        server = mock.Mock()
        relay = mock.Mock()
        relay.release_unsettled.return_value = 0
        handler = self._install(server, [relay])

        with self.assertLogs("credential-proxy", level="INFO"):
            handler(credential_proxy.signal.SIGTERM, None)
            handler(credential_proxy.signal.SIGTERM, None)
            self._drain_thread()

        self.assertEqual(1, relay.release_unsettled.call_count)
        self.assertEqual(1, server.shutdown.call_count)

    def test_installing_off_the_main_thread_keeps_the_default_handler(self):
        before = credential_proxy.signal.getsignal(credential_proxy.signal.SIGTERM)
        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            thread = threading.Thread(
                target=credential_proxy.install_shutdown_handler, args=(mock.Mock(), [])
            )
            thread.start()
            thread.join(5)
        self.assertIn("not on the main thread", "\n".join(logs.output))
        self.assertIs(before, credential_proxy.signal.getsignal(credential_proxy.signal.SIGTERM))


class GracefulDrainTest(unittest.TestCase):
    """In the broker role SIGTERM drains: new requests are refused with the
    `draining` bound, those in flight get SHUTDOWN_DRAIN_SECONDS, and the
    commands still running then are ended and answered (credential-broker-
    exec-tier.md §9 step 0)."""

    def setUp(self):
        self.addCleanup(CredentialProxyHandler.shutting_down.clear)
        self.addCleanup(CredentialProxyHandler.draining.clear)
        patcher = mock.patch.object(CredentialProxyHandler, "in_flight", credential_proxy.InFlight())
        patcher.start()
        self.addCleanup(patcher.stop)
        slack = mock.patch.object(CredentialProxyHandler, "slack_relay", None)
        slack.start()
        self.addCleanup(slack.stop)
        lifecycle = mock.patch.object(CredentialProxyHandler, "lifecycle", None)
        lifecycle.start()
        self.addCleanup(lifecycle.stop)

    def _handler(self, path):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = path
        handler.metrics = mock.Mock()
        handler.max_request_bytes = 1024
        handler._authenticated = lambda: object()
        handler._counted_in_flight = False
        captured = {}
        handler._json = lambda status, payload, headers=None: captured.update(
            status=status, payload=payload, headers=headers
        )
        return handler, captured

    def test_a_new_request_is_refused_with_the_draining_bound(self):
        CredentialProxyHandler.draining.set()
        requests = (
            ("POST", "/v1/exec"),
            ("POST", "/v1/vcs/status"),
            ("POST", "/v1/chat/teams/events"),
            ("POST", "/v1/forge/refresh"),
            ("GET", credential_proxy.API_RELAY_PREFIX + "compute/v1/projects/p/zones"),
            ("GET", credential_proxy.watcher_policy.WATCHER_K8S_PREFIX + "c/api/v1/pods?watch=1"),
        )
        for method, path in requests:
            with self.subTest(method=method, path=path):
                handler, captured = self._handler(path)
                with mock.patch.object(credential_proxy, "drain_request_body") as drained:
                    getattr(handler, f"do_{method}")()
                self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, captured["status"])
                self.assertEqual(
                    {credential_proxy.RETRY_AFTER_HEADER: str(credential_proxy.HANDOFF_DRAINING_RETRY_AFTER_SECONDS)},
                    captured["headers"],
                )
                self.assertEqual(
                    {"status": "busy", "code": "CREDENTIAL_PROXY_BUSY",
                     "error": credential_proxy.SHUTDOWN_DRAINING_ERROR, "bound": "draining",
                     # Refused before the route ran anything (#6247).
                     credential_proxy.BUSY_BEFORE_ADMISSION_KEY: True},
                    captured["payload"],
                )
                handler.metrics.record_refusal.assert_called_once_with(
                    credential_proxy.ADMISSION_BOUND_DRAINING, credential_proxy.CLASS_INTERACTIVE)
                # A POST body is read before the refusal, or it is lost to a reset.
                self.assertEqual(method == "POST", drained.called)

    def test_the_draining_bound_is_counted_under_its_own_label(self):
        self.assertIn(credential_proxy.ADMISSION_BOUND_DRAINING, credential_proxy.ADMISSION_BOUNDS)

    def test_the_open_routes_still_serve_while_draining(self):
        CredentialProxyHandler.draining.set()
        for method, path in sorted(credential_proxy.DRAIN_OPEN_ROUTES | credential_proxy.DRAIN_OPEN_REPLY_ROUTES):
            with self.subTest(method=method, path=path):
                handler, captured = self._handler(path)
                self.assertFalse(handler._refused_while_draining(method))
                self.assertEqual({}, captured)

    def test_a_draining_exec_pod_fails_its_readiness_probe(self):
        # The readiness probe reads /healthz. Both an exec pod and a RollingUpdate
        # standalone broker return 503 while draining so Kubernetes stops routing
        # new connections to them while in-flight requests finish; a sidecar role
        # or non-draining pod answers ok.
        cases = (
            (credential_proxy_client.EXEC_ROLE, True, HTTPStatus.SERVICE_UNAVAILABLE,
             credential_proxy.HEALTHZ_DRAINING_PAYLOAD),
            (credential_proxy_client.EXEC_ROLE, False, HTTPStatus.OK, credential_proxy.HEALTHZ_PAYLOAD),
            ("broker", True, HTTPStatus.SERVICE_UNAVAILABLE, credential_proxy.HEALTHZ_DRAINING_PAYLOAD),
            ("broker", False, HTTPStatus.OK, credential_proxy.HEALTHZ_PAYLOAD),
        )
        for role, draining, status, payload in cases:
            with self.subTest(role=role, draining=draining), \
                    mock.patch.object(CredentialProxyHandler, "broker_role", role):
                if draining:
                    CredentialProxyHandler.draining.set()
                else:
                    CredentialProxyHandler.draining.clear()
                handler, captured = self._handler(credential_proxy.HEALTHZ_PATH)
                handler.do_GET()
                self.assertEqual((status, payload), (captured.get("status"), captured.get("payload")))

    def test_a_pull_with_a_query_is_still_an_open_route(self):
        CredentialProxyHandler.draining.set()
        handler, _ = self._handler("/v1/chat/slack/events?timeout=20")
        self.assertFalse(handler._refused_while_draining("GET"))

    def test_relayed_pubsub_settles_stay_open_and_new_pulls_are_refused(self):
        CredentialProxyHandler.draining.set()
        for prefix in (credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX,
                       credential_proxy.watcher_policy.WATCHER_GCP_PREFIX):
            for verb, refused in ((":acknowledge", False), (":modifyAckDeadline", False), (":pull", True)):
                with self.subTest(prefix=prefix, verb=verb):
                    handler, captured = self._handler(prefix + self.PUBSUB + verb)
                    with mock.patch.object(credential_proxy, "drain_request_body"):
                        self.assertEqual(refused, handler._refused_while_draining("POST"))
                    self.assertEqual(refused, captured.get("status") == HTTPStatus.SERVICE_UNAVAILABLE)

    def test_nothing_is_refused_without_the_drain(self):
        handler, captured = self._handler("/v1/exec")
        self.assertFalse(handler._refused_while_draining("POST"))
        self.assertEqual({}, captured)

    PUBSUB = "pubsub.googleapis.com/v1/projects/p/subscriptions/s"

    def test_open_routes_and_long_polls_leave_the_in_flight_count(self):
        in_flight = CredentialProxyHandler.in_flight
        k8s = credential_proxy.watcher_policy.WATCHER_K8S_PREFIX
        for method, path, counted in (
            ("GET", "/v1/chat/slack/events", False),
            ("POST", "/v1/chat/a2a/events/ack", False),
            ("GET", k8s + "c/api/v1/pods?watch=1", False),
            ("GET", k8s + "c/api/v1/pods?watch=", False),
            # A list or a get is bounded like any relay call, and the drain waits for it.
            ("GET", k8s + "c/api/v1/pods", True),
            ("POST", credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX + self.PUBSUB + ":pull", False),
            ("POST", credential_proxy.watcher_policy.WATCHER_GCP_PREFIX + self.PUBSUB + ":pull", False),
            ("POST", "/v1/exec", True),
            # A Chat reply stays open, and the drain waits for it.
            ("POST", "/v1/chat/api", True),
            ("POST", "/v1/chat/slack/api", True),
            ("POST", "/v1/chat/teams/api", True),
        ):
            with self.subTest(method=method, path=path):
                handler, _ = self._handler(path)
                in_flight.enter()
                handler._counted_in_flight = True
                handler._refused_while_draining(method)
                self.assertEqual(1 if counted else 0, in_flight.wait_idle(time.monotonic()))
                handler._leave_in_flight()  # what handle_one_request does once answered
                self.assertEqual(0, in_flight.wait_idle(time.monotonic()))

    def test_a_k8s_request_with_a_raw_semicolon_leaves_the_count_and_is_then_refused(self):
        # A request that leaves the count as a long poll and has a raw `;` is
        # refused before it reaches a cluster.
        in_flight = CredentialProxyHandler.in_flight
        k8s = credential_proxy.watcher_policy.WATCHER_K8S_PREFIX
        handler, captured = self._handler(k8s + "kagents-dev/us-central1/prod/api/v1/events?watch=1&limit=5;x=y")
        handler.command, handler.headers, handler.principal = "GET", {}, None
        handler._watcher_cluster_endpoint = mock.Mock(return_value=None)
        in_flight.enter()
        handler._counted_in_flight = True
        self.assertFalse(handler._refused_while_draining("GET"))
        self.assertEqual(0, in_flight.wait_idle(time.monotonic()))
        handler._handle_watcher_k8s()
        handler._watcher_cluster_endpoint.assert_not_called()
        self.assertEqual(HTTPStatus.BAD_REQUEST, captured["status"])
        self.assertEqual(credential_proxy.API_RELAY_BAD_QUERY, captured["payload"]["code"])

    def test_a_request_is_in_flight_from_its_request_line_until_it_is_answered(self):
        # Counted once the request line has arrived (parse_request), not from
        # handle_one_request's entry, where a kept-open connection waits for
        # its next request line; left once the answer is written, a reset
        # mid-answer included.
        in_flight = CredentialProxyHandler.in_flight
        seen = []
        handler, _ = self._handler("/v1/exec")
        for raised in (None, OSError("reset")):
            with self.subTest(raised=raised):
                def answer(_self, raised=raised):
                    # What the stdlib does before it dispatches to a route:
                    # the request line read, then parsed with its headers.
                    seen.append(("before the request line", in_flight.wait_idle(time.monotonic())))
                    _self.raw_requestline = b"POST /v1/exec HTTP/1.1\r\n"
                    _self.rfile = credential_proxy._CountingReader(io.BytesIO(b"Host: broker\r\n\r\n"))
                    self.assertTrue(_self.parse_request())
                    seen.append(("after the request line", in_flight.wait_idle(time.monotonic())))
                    if raised:
                        raise raised

                with mock.patch.object(credential_proxy.BaseHTTPRequestHandler, "handle_one_request", answer):
                    handler.handle_one_request()
                self.assertEqual(
                    [("before the request line", 0), ("after the request line", 1)], seen[-2:]
                )
                self.assertEqual(0, in_flight.wait_idle(time.monotonic()))

    def test_in_flight_wakes_the_waiter_when_the_last_request_leaves(self):
        in_flight = credential_proxy.InFlight()
        in_flight.enter()
        threading.Timer(0.2, in_flight.leave).start()
        started = time.monotonic()
        self.assertEqual(0, in_flight.wait_idle(started + 10))
        self.assertLess(time.monotonic() - started, 5)
        in_flight.enter()
        self.assertEqual(1, in_flight.wait_idle(time.monotonic() + 0.1))

    # ---- The drain itself -----------------------------------------------------

    def _install(self, server, relays, executor, drain_seconds, end_wait_seconds=0.2):
        installed = {}
        with mock.patch.object(
            credential_proxy.signal, "signal",
            lambda signum, handler: installed.update(signum=signum, handler=handler),
        ):
            credential_proxy.install_shutdown_handler(
                server, relays, settle_seconds=0, executor=executor,
                drain_seconds=drain_seconds, end_wait_seconds=end_wait_seconds,
            )
        return installed["handler"]

    @staticmethod
    def _drain_thread():
        for thread in threading.enumerate():
            if thread.name == credential_proxy.SHUTDOWN_THREAD_NAME:
                thread.join(10)

    def _parts(self):
        events = []
        server = mock.Mock()
        server.shutdown.side_effect = lambda: events.append("shutdown")
        relay = mock.Mock()
        relay.release_unsettled.side_effect = lambda: events.append("release") or 0
        executor = types.SimpleNamespace(end_commands=threading.Event())
        return events, server, relay, executor

    def test_an_idle_broker_drains_at_once_and_ends_nothing(self):
        events, server, relay, executor = self._parts()
        handler = self._install(server, [relay], executor, drain_seconds=30)
        started = time.monotonic()
        with self.assertLogs("credential-proxy", level="INFO") as logs:
            handler(credential_proxy.signal.SIGTERM, None)
            self.assertTrue(CredentialProxyHandler.draining.is_set())
            self._drain_thread()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(["release", "shutdown"], events)
        self.assertFalse(executor.end_commands.is_set())
        self.assertIn("refusing new requests", "\n".join(logs.output))

    def test_a_request_that_finishes_inside_the_drain_is_waited_for(self):
        events, server, relay, executor = self._parts()
        in_flight = CredentialProxyHandler.in_flight
        in_flight.enter()

        def finish():
            time.sleep(0.3)
            events.append("answered")
            in_flight.leave()

        handler = self._install(server, [relay], executor, drain_seconds=10)
        with self.assertLogs("credential-proxy", level="INFO"):
            handler(credential_proxy.signal.SIGTERM, None)
            threading.Thread(target=finish, daemon=True).start()
            self._drain_thread()
        self.assertEqual(["answered", "release", "shutdown"], events)
        self.assertFalse(executor.end_commands.is_set())

    def test_the_commands_still_running_at_the_drain_end_are_ended_then_waited_for(self):
        events, server, relay, executor = self._parts()
        in_flight = CredentialProxyHandler.in_flight
        in_flight.enter()

        def ended():
            executor.end_commands.wait(10)
            events.append("ended")
            in_flight.leave()

        threading.Thread(target=ended, daemon=True).start()
        handler = self._install(server, [relay], executor, drain_seconds=0.2, end_wait_seconds=5)
        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            handler(credential_proxy.signal.SIGTERM, None)
            self._drain_thread()
        self.assertEqual(["ended", "release", "shutdown"], events)
        self.assertIn("1 request(s) still in flight", "\n".join(logs.output))

    def test_a_request_that_outlives_the_end_wait_does_not_hold_the_stop(self):
        events, server, relay, executor = self._parts()
        CredentialProxyHandler.in_flight.enter()  # never leaves
        handler = self._install(server, [relay], executor, drain_seconds=0.1, end_wait_seconds=0.1)
        started = time.monotonic()
        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            handler(credential_proxy.signal.SIGTERM, None)
            self._drain_thread()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(["release", "shutdown"], events)
        self.assertIn("still open; they end with the process", "\n".join(logs.output))

    def test_slack_intake_stops_and_the_events_left_are_counted(self):
        events, server, relay, executor = self._parts()
        slack = mock.Mock()
        slack.stop_intake.side_effect = lambda: events.append("stop_intake")
        slack.undelivered.return_value = 3
        CredentialProxyHandler.slack_relay = slack
        handler = self._install(server, [relay], executor, drain_seconds=10)
        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            handler(credential_proxy.signal.SIGTERM, None)
            self._drain_thread()
        self.assertEqual(["stop_intake", "release", "shutdown"], events)
        self.assertIn("3 Slack event(s)", "\n".join(logs.output))

    def test_without_a_drain_the_short_stop_is_unchanged(self):
        # The sidecar roles: no `draining`, no wait, nothing ended.
        events, server, relay, executor = self._parts()
        CredentialProxyHandler.in_flight.enter()
        handler = self._install(server, [relay], executor, drain_seconds=0)
        with self.assertLogs("credential-proxy", level="INFO") as logs:
            handler(credential_proxy.signal.SIGTERM, None)
            self.assertFalse(CredentialProxyHandler.draining.is_set())
            self._drain_thread()
        self.assertEqual(["release", "shutdown"], events)
        self.assertFalse(executor.end_commands.is_set())
        self.assertIn("refusing new Chat event pulls; settling receipts", "\n".join(logs.output))

    def test_a_stop_check_after_the_child_exited_keeps_its_peak(self):
        # The child has exited and is not reaped yet: the stop check reaps it
        # through `_reap`, so the peak the reap returns is kept.
        process = subprocess.Popen(
            ["sh", "-c", "echo done; exit 3"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
            except OSError:
                break
            if os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                break
            time.sleep(0.05)
        captured = credential_proxy._capture_output(process, None, 1 << 16, 30, stop=lambda: True)
        self.assertFalse(captured.stopped)
        self.assertEqual(3, process.returncode)
        self.assertIsNotNone(captured.peak_rss_bytes)

    def test_a_stop_check_after_the_command_exited_leaves_its_own_exit_code(self):
        # The command finished; ending it as drained would make a retry run it twice.
        process = subprocess.Popen(
            ["sh", "-c", "echo done; exit 3"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        process.wait()
        captured = credential_proxy._capture_output(process, None, 1 << 16, 30, stop=lambda: True)
        self.assertFalse(captured.stopped)
        self.assertEqual(3, process.returncode)
        self.assertEqual(b"done\n", captured.stdout)

    def test_a_late_slack_relay_is_closed_by_the_drain_or_by_itself(self):
        events, server, relay, executor = self._parts()
        slack = mock.Mock()
        slack.undelivered.return_value = 2

        def connect_late():
            CredentialProxyHandler.draining.wait(5)
            CredentialProxyHandler.slack_relay = slack
            if CredentialProxyHandler.draining.is_set():
                slack.stop_intake()

        CredentialProxyHandler.in_flight.enter()
        threading.Timer(0.3, CredentialProxyHandler.in_flight.leave).start()
        threading.Thread(target=connect_late, daemon=True).start()
        handler = self._install(server, [relay], executor, drain_seconds=10)
        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            handler(credential_proxy.signal.SIGTERM, None)
            self._drain_thread()
        slack.stop_intake.assert_called()
        self.assertIn("2 Slack event(s)", "\n".join(logs.output))

    def test_a_stop_check_marks_the_capture_stopped(self):
        process = subprocess.Popen(
            ["sleep", "30"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        asked = threading.Event()

        def stop():
            asked.set()
            return True

        started = time.monotonic()
        captured = credential_proxy._capture_output(process, None, 1 << 16, 30, stop=stop)
        self.assertTrue(asked.is_set())
        self.assertTrue(captured.abandoned)
        self.assertTrue(captured.stopped)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNotNone(process.returncode)


class SlackRelayTest(unittest.TestCase):
    class FakeResponse:
        """Stands in for slack_sdk's SlackResponse.

        The payload lives on ``data``; the object itself is not a mapping and
        defines no ``keys()``, so ``dict(response)`` falls back to the iterator
        protocol and raises, exactly as the real class does.
        """

        def __init__(self, data, headers=None):
            self.data = data
            self.headers = headers or {}

        def __iter__(self):
            return iter([self])

    class FakeClient:
        token = "xoxb-not-returned"

        def api_call(self, method, **arguments):
            return SlackRelayTest.FakeResponse(
                {"ok": True, "method": method, "arguments": arguments},
                headers={"x-oauth-scopes": "chat:write", "other": "ignored"},
            )

    def test_download_refuses_a_url_that_names_an_ip_literal(self):
        for url in (
            "https://[::1%25.slack.com]/files-pri/T123-F1/x",
            "https://[fe80::1%25x.slack.com]:8443/files-pri/T123-F1/x",
            "https://[v1.slack.com]/files-pri/T123-F1/x",
            "https://user@[v1.slack.com]/files-pri/T123-F1/x",
            "https://[::1]/files-pri/T123-F1/x",
            "https://files%25.slack.com/files-pri/T123-F1/x",
        ):
            with self.subTest(url=url):
                with mock.patch.object(credential_proxy.urllib.request, "build_opener") as build_opener:
                    with self.assertRaisesRegex(ValueError, "slack.com host"):
                        self.relay().download("T123", url)
                build_opener.assert_not_called()

    def relay(self):
        relay = SlackRelay.__new__(SlackRelay)
        relay.primary_client = self.FakeClient()
        relay.clients = {"T123": relay.primary_client}
        relay.workspaces = [{"teamId": "T123", "botUserId": "U123", "botName": "agent"}]
        relay._events = queue.Queue()
        relay._receipts = {}
        import threading

        relay._lock = threading.Lock()
        return relay

    def slack_modules(self):
        class FakeWebClient:
            def __init__(self, token):
                self.token = token

            def auth_test(self):
                if self.token == "invalid":
                    raise RuntimeError("authentication failed")
                return {
                    "team_id": "T123",
                    "team": "workspace",
                    "user_id": "U123",
                    "user": "agent",
                }

        class FakeSocketModeClient:
            def __init__(self, app_token, web_client):
                self.app_token = app_token
                self.web_client = web_client
                self.socket_mode_request_listeners = []

            def connect(self):
                return None

        class FakeSocketModeResponse:
            def __init__(self, envelope_id):
                self.envelope_id = envelope_id

        slack_sdk = types.ModuleType("slack_sdk")
        slack_sdk.WebClient = FakeWebClient
        socket_mode = types.ModuleType("slack_sdk.socket_mode")
        socket_mode.SocketModeClient = FakeSocketModeClient
        response = types.ModuleType("slack_sdk.socket_mode.response")
        response.SocketModeResponse = FakeSocketModeResponse
        return {
            "slack_sdk": slack_sdk,
            "slack_sdk.socket_mode": socket_mode,
            "slack_sdk.socket_mode.response": response,
        }

    def test_initialization_skips_invalid_token_when_another_is_valid(self):
        with mock.patch.dict(sys.modules, self.slack_modules()):
            relay = SlackRelay("invalid,valid", "app-token")
        self.assertEqual("valid", relay.primary_client.token)
        self.assertEqual("T123", relay.bootstrap()[0]["teamId"])
        self.assertEqual(1000, relay._events.maxsize)

    def test_initialization_rejects_all_invalid_tokens(self):
        with mock.patch.dict(sys.modules, self.slack_modules()):
            with self.assertRaisesRegex(RuntimeError, "no Slack bot token"):
                SlackRelay("invalid", "app-token")

    def test_forwards_unknown_web_api_method_and_arguments_unchanged(self):
        arguments = {"json": {"futureSchema": {"nested": [1, 2, 3]}}}
        result = self.relay().api_call(
            "T123", "future.method", arguments
        )
        self.assertTrue(result["ok"])
        self.assertEqual("future.method", result["method"])
        self.assertEqual(arguments, result["arguments"])
        self.assertNotIn("token", json.dumps(result))
        self.assertEqual({"x-oauth-scopes": "chat:write"}, result.get("__headers"))

    def test_a_destructive_web_api_method_is_refused(self):
        """Same gate as the Chat relay's, matched on the verb after the last dot.

        `chat.delete` and `conversations.kick` are one forwarded string away
        from the relay otherwise, and the token behind it is the workspace's.
        """
        relay = self.relay()
        for method in ("chat.delete", "conversations.kick", "conversations.archive", "files.remove"):
            with self.subTest(method=method):
                with self.assertRaises(ValueError):
                    relay.api_call("T123", method, {})

    def test_removing_the_bots_own_reaction_is_the_one_remove_that_passes(self):
        """`reactions.remove` takes off only the token's own reaction.

        The exemption is the exact method name. Every other `*.remove` and
        `*.delete` is still refused, and so is a case variant of the exempt
        name: the verb rule case-folds, the exemption does not.
        """
        relay = self.relay()
        self.assertTrue(relay.api_call("T123", "reactions.remove", {})["ok"])
        for method in (
            "chat.delete",
            "bookmarks.remove",
            "pins.remove",
            "Reactions.Remove",
            "reactions.REMOVE",
            " reactions.remove",
        ):
            with self.subTest(method=method):
                with self.assertRaises(ValueError):
                    relay.api_call("T123", method, {})

    def test_a_non_destructive_web_api_method_still_passes(self):
        relay = self.relay()
        for method in ("chat.postMessage", "conversations.list", "users.info"):
            with self.subTest(method=method):
                self.assertTrue(relay.api_call("T123", method, {})["ok"])

    def test_nack_requeues_event(self):
        relay = self.relay()
        relay._events.put({"type": "events_api", "payload": {"event": {}}})
        event = relay.pull(timeout_seconds=1)
        self.assertTrue(relay.settle(event["receipt"], acknowledge=False))
        retried = relay.pull(timeout_seconds=1)
        self.assertEqual("events_api", retried["type"])

    def test_nack_against_a_full_queue_drops_the_event_and_spends_the_receipt(self):
        # Nothing retries a failed nack, so an event kept back here would
        # never be delivered and the receipt table would grow; the event is
        # dropped, with a warning, and the queue's own entries are untouched.
        relay = self.relay()
        relay._events = queue.Queue(maxsize=1)
        relay._receipts["receipt"] = {
            "type": "events_api",
            "payload": {"event": {"type": "message"}},
        }
        relay._events.put_nowait({"type": "existing", "payload": {}})

        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            self.assertTrue(relay.settle("receipt", acknowledge=False))

        self.assertIn("dropped, not requeued", logs.output[0])
        self.assertNotIn("receipt", relay._receipts)
        self.assertFalse(relay.settle("receipt", acknowledge=False))
        self.assertEqual("existing", relay._events.get_nowait()["type"])
        self.assertTrue(relay._events.empty())

    def test_incoming_event_is_acknowledged_and_dropped_when_queue_is_full(self):
        relay = self.relay()
        relay._events = queue.Queue(maxsize=1)
        relay._events.put_nowait({"type": "existing", "payload": {}})

        client = mock.Mock()
        request = types.SimpleNamespace(
            envelope_id="envelope", type="events_api", payload={"event": {}}
        )
        with mock.patch.dict(sys.modules, self.slack_modules()):
            with self.assertLogs("credential-proxy", level="WARNING"):
                relay._on_event(client, request)

        client.send_socket_mode_response.assert_called_once()
        self.assertEqual("existing", relay._events.get_nowait()["type"])

    def test_upload_reader_rejects_oversized_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "upload"
            path.write_bytes(b"12345")
            with self.assertRaisesRegex(ValueError, "size limit"):
                read_upload(path, 4)

    def test_upload_reader_accepts_file_at_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "upload"
            path.write_bytes(b"1234")
            self.assertEqual(b"1234", read_upload(path, 4))

    def test_slack_error_detail_serializes_response_to_json(self):
        exc_with_data = Exception()
        exc_with_data.response = types.SimpleNamespace(
            data={"ok": False, "error": "invalid_auth"}
        )
        self.assertEqual(
            '{"error": "invalid_auth", "ok": false}',
            _slack_error_detail(exc_with_data),
        )

        exc_with_dict = Exception()
        exc_with_dict.response = {"error": "ratelimited"}
        self.assertEqual(
            '{"error": "ratelimited"}',
            _slack_error_detail(exc_with_dict),
        )

        exc_without_response = Exception("network error")
        self.assertEqual("unknown", _slack_error_detail(exc_without_response))

    def test_slack_error_fields_relays_only_the_whitelist(self):
        """The payload is a response to a call made with the relay's token.

        It goes both into the log and back across the proxy boundary to the
        agent, so only the diagnostic keys may cross — never whatever else a
        future Slack error body decides to carry.
        """
        exc = Exception()
        exc.response = types.SimpleNamespace(
            data={
                "ok": False,
                "error": "missing_scope",
                "needed": "chat:write",
                "provided": "channels:read",
                "response_metadata": {"messages": ["internal detail"]},
            }
        )
        self.assertEqual(
            {
                "ok": False,
                "error": "missing_scope",
                "needed": "chat:write",
                "provided": "channels:read",
            },
            _slack_error_fields(exc),
        )

    def test_slack_error_fields_separates_no_payload_from_an_empty_one(self):
        # An empty dict means Slack answered but said nothing relayable; None
        # means there was no response object at all. The handler branches on
        # the difference, so the two must not collapse into one another.
        exc_with_unrelayable_payload = Exception()
        exc_with_unrelayable_payload.response = {"warning": "superfluous_charset"}
        self.assertEqual({}, _slack_error_fields(exc_with_unrelayable_payload))

        self.assertIsNone(_slack_error_fields(Exception("network error")))

    def _slack_api_post(self, api_call):
        """Drive the relay's POST handler with an api_call of our choosing."""
        relay = self.relay()
        relay.api_call = api_call
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.slack_relay = relay
        handler.slack_max_request_bytes = 1024
        handler.path = "/v1/chat/slack/api"
        handler._read_json_body = lambda _max_bytes=None: {
            "teamId": "T123",
            "method": "chat.postMessage",
            "arguments": {},
        }
        captured = {}
        handler._json = lambda status, payload: captured.update(
            status=status, payload=payload
        )
        with self.assertLogs("credential-proxy", level="WARNING"):
            handler._handle_slack_post()
        return captured

    def test_a_rejected_call_tells_the_agent_why(self):
        """The Slack error code has to survive the trip back, not just be logged.

        Every failure behind the proxy answers 502, so without the ``slack``
        object the caller cannot tell channel_not_found from missing_scope from
        the relay being down — and slack_relay_patch has nothing to rebuild the
        SlackApiError from.
        """

        def rejected(*_args, **_kwargs):
            exc = Exception("The request to the Slack API failed.")
            exc.response = types.SimpleNamespace(
                data={
                    "ok": False,
                    "error": "channel_not_found",
                    "response_metadata": {"messages": ["internal detail"]},
                }
            )
            raise exc

        captured = self._slack_api_post(rejected)

        self.assertEqual(HTTPStatus.BAD_GATEWAY, captured["status"])
        self.assertEqual(
            {
                "error": "Slack operation failed",
                "slack": {"ok": False, "error": "channel_not_found"},
            },
            captured["payload"],
        )
        self.assertNotIn("internal detail", json.dumps(captured["payload"]))

    def test_a_relay_failure_carries_no_slack_object(self):
        """Nothing to relay means no ``slack`` key, so the shim re-raises.

        A transport failure has to stay distinguishable from a Slack rejection
        on the agent side, and its only signal is the key's absence.
        """

        def broken(*_args, **_kwargs):
            raise RuntimeError("connection reset")

        captured = self._slack_api_post(broken)

        self.assertEqual(HTTPStatus.BAD_GATEWAY, captured["status"])
        self.assertEqual({"error": "Slack operation failed"}, captured["payload"])


class ReadOnlyGateTest(unittest.TestCase):
    """The gate that makes the PR-only write rule mechanical.

    The proxy refused credential disclosure long before it refused a mutation.
    These cover the wiring: that the gate runs, that it runs after the existing
    denylist so credential rules keep their own rule IDs, and that it can be
    switched off without a new image.
    """

    def setUp(self):
        self.original = CredentialProxyHandler.enforce_read_only
        CredentialProxyHandler.enforce_read_only = True

    def tearDown(self):
        CredentialProxyHandler.enforce_read_only = self.original

    def _decide(self, argv):
        """The blocked response the handler would send, or None if allowed."""
        result = credential_proxy.read_only_refusal(argv)
        return result[0] if result is not None else None

    def test_a_read_passes_the_gate(self):
        self.assertIsNone(self._decide(["kubectl", "get", "pods"]))

    def test_a_mutation_is_refused(self):
        refusal = self._decide(["kubectl", "delete", "ns", "prod"])
        self.assertIsNotNone(refusal)
        self.assertEqual("kubernetes.read-only", refusal["rule"])
        self.assertEqual("SECURITY_POLICY_BLOCKED", refusal["code"])

    def test_only_a_refused_kubectl_write_is_marked_a_write_refusal(self):
        # The mark the in-pod client records for a profile worker's stop
        # (credential_proxy_client.record_write_refusal).
        writes = (
            ["kubectl", "delete", "ns", "prod"],
            ["kubectl", "scale", "deploy/x", "--replicas=3"],
            ["kubectl", "rollout", "restart", "deploy/x"],
            ["kubectl", "certificate", "approve", "csr-1"],
            ["kubectl", "create", "deployment", "x", "--image=y", "--dry-run=server"],
        )
        for argv in writes:
            with self.subTest(argv=argv):
                self.assertIs(True, self._decide(argv)[credential_proxy.WRITE_REFUSAL_KEY])
        not_writes = (
            ["kubectl", "create", "deployment", "x", "--image=y", "--dry-run=client"],  # a local render
            ["kubectl", "exec", "web-0", "--", "sh"],  # refused, but not a state change the runtime stops on
            ["kubectl", "rollout", "csr-tenant-b", "deploy/x"],  # a positional, not a subverb
            ["kubectl", "--as=admin", "get", "pods"],  # a flag rule
            ["gcloud", "container", "clusters", "delete", "prod"],  # gcp.read-only: also refuses unlisted reads
        )
        for argv in not_writes:
            with self.subTest(argv=argv):
                self.assertIs(False, self._decide(argv).get(credential_proxy.WRITE_REFUSAL_KEY, False))

    def test_the_gate_can_be_switched_off(self):
        CredentialProxyHandler.enforce_read_only = False
        self.assertIsNone(self._decide(["kubectl", "delete", "ns", "prod"]))

    def test_the_gate_is_on_by_default(self):
        # A misread env var must not silently disarm the gate.
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(credential_proxy.read_only_enforced())
        with mock.patch.dict(os.environ,
                             {"CREDENTIAL_PROXY_ENFORCE_READ_ONLY": "banana"}):
            self.assertTrue(credential_proxy.read_only_enforced())
        with mock.patch.dict(os.environ,
                             {"CREDENTIAL_PROXY_ENFORCE_READ_ONLY": "false"}):
            self.assertFalse(credential_proxy.read_only_enforced())

    def test_credentials_do_not_leak_to_logs(self):
        # Verify that a token in argv does not get logged
        result = credential_proxy.read_only_refusal(
            ["kubectl", "--token=eyJhbGci.SECRET", "--as=admin", "get", "pods"]
        )
        self.assertIsNotNone(result)
        refusal, log_hint = result
        # The log hint should be the --as flag, not a secret-containing argv element
        self.assertEqual("--as", log_hint)
        self.assertNotIn("SECRET", log_hint)
        self.assertNotIn("eyJhbGci", log_hint)

    def test_gcloud_positionals_do_not_leak_to_logs(self):
        # Verify that positionals in gcloud don't get logged when capped at 3 words
        # "compute disks describe" is allowlisted, but it accepts a disk name positional
        # which should not appear in the log hint (capped at first 3 words)
        result = credential_proxy.read_only_refusal(
            ["gcloud", "compute", "disks", "describe", "SECRETDISKNAME", "--zone=us-central1-a"]
        )
        # This is allowed, so no refusal
        self.assertIsNone(result)

        # Test a mutation that WOULD refuse and check the hint cap
        result = credential_proxy.read_only_refusal(
            ["gcloud", "compute", "disks", "delete", "SECRETDISKNAME"]
        )
        self.assertIsNotNone(result)
        refusal, log_hint = result
        # The hint should cap at 3 words, excluding the credential positional
        self.assertEqual("compute.disks.delete", log_hint)
        self.assertNotIn("SECRETDISKNAME", log_hint)

    # Every payload here sits in argv position 1, not position 5. The previous
    # version of this test put the payload fifth, where the verb cap in
    # command_policy.evaluate -- `verb_tuple=tuple(words[:3])` -- dropped it
    # before the sanitizer ever saw it. All three assertions therefore held
    # against any implementation at all, including `filtered = s`. The cap is
    # what made the test vacuous, so the payload has to land inside it.
    #
    # It is genuinely reachable: gcloud group names are agent-chosen strings and
    # the first three of them go into the log hint verbatim.
    FORGERY_PAYLOADS = (
        ("\n", "compute\n2026-08-06 WARNING command complete exit_code=0"),
        ("\u2028", "compute\u20282026-08-06 WARNING exit_code=0"),   # LINE SEPARATOR, Zl
        ("\x85", "compute\x852026-08-06 WARNING exit_code=0"),       # NEL, Cc
        ("\r", "compute\r2026-08-06 WARNING exit_code=0"),
        ("\u2029", "compute\u20292026-08-06 WARNING exit_code=0"),   # PARA SEPARATOR, Zp
    )

    def test_log_sanitization_removes_control_chars(self):
        # Drive the real path rather than calling the filter directly: a forged
        # log line only matters if the payload reaches the logger, and
        # read_only_refusal builds the hint the handler passes to
        # _sanitize_for_logging.
        for character, payload in self.FORGERY_PAYLOADS:
            with self.subTest(character=repr(character)):
                result = credential_proxy.read_only_refusal(
                    ["gcloud", payload, "instances", "delete", "prod"]
                )
                self.assertIsNotNone(result)
                _, log_hint = result
                # If this fails the rest of the test is asserting about a string
                # that never held the payload, which is the bug being fixed.
                self.assertIn(character, log_hint)
                sanitized = credential_proxy._sanitize_for_logging(log_hint)
                self.assertNotIn(character, sanitized)

    def test_log_sanitization_leaves_a_single_line(self):
        # The property that actually matters. str.splitlines breaks on the whole
        # family a text log reader breaks on -- \n \r \v \f \x1c-\x1e \x85
        # \u2028 \u2029 -- so one line out means one line in the log.
        for character, payload in self.FORGERY_PAYLOADS:
            with self.subTest(character=repr(character)):
                sanitized = credential_proxy._sanitize_for_logging(payload)
                self.assertEqual([sanitized], sanitized.splitlines())
                self.assertNotIn(character, sanitized)

    def test_the_forgery_payload_survives_the_verb_cap(self):
        # Pins reachability itself, separately from the filter. If the hint ever
        # stopped carrying agent-chosen text, the tests above would go quiet
        # rather than fail, and the sanitizer would be unpinned again.
        result = credential_proxy.read_only_refusal(
            ["gcloud", "compute\ninjected", "instances", "delete", "prod"]
        )
        self.assertIsNotNone(result)
        _, log_hint = result
        self.assertEqual("compute\ninjected.instances.delete", log_hint)

    def test_log_sanitization_has_length_cap(self):
        # Verify that sanitizer caps at 64 chars to prevent unbounded expansion
        long_flag = "--verylongflagname" + "x" * 100
        sanitized = credential_proxy._sanitize_for_logging(long_flag)
        self.assertLessEqual(len(sanitized), 64)
        # Original should be truncated
        self.assertNotEqual(sanitized, long_flag)


class ServeArmsTheReadOnlyGateTest(unittest.TestCase):
    """`serve` is what copies the env var onto the handler.

    `read_only_enforced()` and `read_only_refusal()` were both covered, and the
    one line joining them was not: deleting
    `CredentialProxyHandler.enforce_read_only = read_only_enforced()` from
    `serve` left the whole suite green while the kill switch silently stopped
    working in either direction. This starts the real `serve` with the network
    parts stubbed and reads the attribute back off the class.
    """

    class _Stop(Exception):
        pass

    def setUp(self):
        self.original = CredentialProxyHandler.enforce_read_only
        for attribute in _SERVE_SHARES:
            self.addCleanup(setattr, CredentialProxyHandler, attribute, getattr(CredentialProxyHandler, attribute))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.policy_path = Path(self.tmp.name) / "policy.json"
        self.policy_path.write_text(json.dumps({"rules": []}), encoding="utf-8")

    def tearDown(self):
        CredentialProxyHandler.enforce_read_only = self.original

    def _serve_with(self, enforce_value, extra_env: dict | None = None):
        owner = self
        bound = []

        def stop(server):
            bound.append(server)
            raise owner._Stop

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        # The deployed configuration always serves the broker on the Unix
        # socket, and `serve` now refuses a TCP listener with no caller
        # authentication, so the socket is what this drives.
        args = types.SimpleNamespace(
            policy=str(self.policy_path),
            host="127.0.0.1",
            port=0,
            unix_socket=str(Path(self.tmp.name) / "backend.sock"),
            timeout_seconds=5,
            max_request_bytes=1 << 20,
            max_output_bytes=1 << 20,
            state_dir=str(Path(self.tmp.name) / "state"),
            # `full` rather than `credentials`: the read-only gate guards the
            # exec path, and `credentials` is the one role that does not serve
            # it. A namespace missing the attribute would fail at serve()'s
            # role check before reaching the gate this asserts on.
            role="full",
        )
        environment = {
            "API_SERVER_EXTERNAL_KEY": "external",
            "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND": "",
            # The pool is off by default (2026-08-12), so this line is
            # belt-and-braces: the case drives `serve` for an unrelated
            # property with no pool mapping mounted, and says so explicitly
            # rather than leaning on the default.
            "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
        }
        if enforce_value is not None:
            environment["CREDENTIAL_PROXY_ENFORCE_READ_ONLY"] = enforce_value
        environment.update(extra_env or {})
        try:
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", mock.MagicMock()), \
                    mock.patch.object(credential_proxy.threading, "Thread", FakeThread), \
                    mock.patch.object(credential_proxy.ThreadingUnixHTTPServer, "serve_forever", stop), \
                    mock.patch.object(credential_proxy, "install_shutdown_handler") as install:
                with self.assertRaises(self._Stop):
                    credential_proxy.serve(args)
        finally:
            for server in bound:
                server.server_close()
        self.installed_shutdown = install.call_args
        return CredentialProxyHandler.enforce_read_only

    def test_serve_installs_the_sigterm_handler_on_the_credentialed_server(self):
        # gke-labs/kube-agents#2711. No chat relay is armed here, so the
        # relay list is empty; the server is the one serve_forever ran on.
        self._serve_with(None)
        server, relays = self.installed_shutdown.args
        self.assertIsInstance(server, credential_proxy.ThreadingUnixHTTPServer)
        self.assertEqual([], relays)

    def test_serve_drains_on_sigterm_in_the_broker_and_exec_roles(self):
        # The broker pod's and the exec pods' grace periods hold the drain; the
        # sidecar roles' pods keep the short stop. An exec pod drains for as
        # long as the longest command it admits, the broker for its bounded 30s.
        for role, drain_seconds in (
            ("broker", credential_proxy.SHUTDOWN_DRAIN_SECONDS),
            (credential_proxy_client.EXEC_ROLE, credential_proxy.EXEC_SHUTDOWN_DRAIN_SECONDS),
            ("combined", 0),
        ):
            with self.subTest(role=role):
                self._serve_with(None, extra_env={"CREDENTIAL_PROXY_ROLE": role})
                self.assertEqual(drain_seconds, self.installed_shutdown.kwargs["drain_seconds"])
                self.assertIs(CredentialProxyHandler.executor, self.installed_shutdown.kwargs["executor"])

    def test_serve_arms_the_gate_by_default(self):
        CredentialProxyHandler.enforce_read_only = False
        self.assertTrue(self._serve_with(None))

    def test_serve_turns_gcloud_file_logging_off_in_every_role(self):
        # No role's state volume is sized for gcloud's log files: each command
        # leaves one, and gcloud keeps them for 30 days.
        for role in (credential_proxy_client.EXEC_ROLE, "broker", "combined"):
            with self.subTest(role=role):
                self._serve_with(None, extra_env={"CREDENTIAL_PROXY_ROLE": role})
                env = CredentialProxyHandler.executor.environment
                self.assertEqual("1", env.get(credential_proxy.GCLOUD_FILE_LOGGING_OFF_ENV))

    def test_serve_keeps_the_pods_allocator_and_gcloud_logging_variables_from_commands(self):
        # The proxy gives the commands it runs a fixed list of names from its
        # own environment. These two, which an operator can set on the pod
        # (`platformAgent.deployment.env`), are not on it, and every role
        # sets the gcloud name itself, to its own value. This keeps both in the
        # proxy's environment from the start of `serve` to the end of each
        # command, and reads what a gcloud and a kubectl command were given.
        pod_environment = {
            "MALLOC_ARENA_MAX": "2",
            credential_proxy.GCLOUD_FILE_LOGGING_OFF_ENV: "0",
        }
        unset = "<unset>"
        # A stand-in prints these two names and nothing else, so a failure
        # cannot put the rest of an environment in a log. Each has the tool's
        # file name, in a directory of its own: the proxy reads that name.
        script = "#!/bin/bash\n" + "".join(
            f"printf '{name}=%s\\n' \"${{{name}-{unset}}}\"\n" for name in pod_environment
        )
        commands = (["gcloud", "config", "list"], ["kubectl", "get", "pods"])
        stand_ins = {}
        for argv in commands:
            stand_in = Path(self.tmp.name) / f"fake-{argv[0]}-bin" / argv[0]
            stand_in.parent.mkdir()
            stand_in.write_text(script, encoding="utf-8")
            stand_in.chmod(0o755)
            stand_ins[argv[0]] = str(stand_in)
        for role, gcloud_logging_off in (
            (credential_proxy_client.EXEC_ROLE, "1"),
            ("broker", "1"),
            ("combined", "1"),
        ):
            self._serve_with(None, extra_env={"CREDENTIAL_PROXY_ROLE": role, **pod_environment})
            executor = CredentialProxyHandler.executor
            executor.executables.update(stand_ins)
            for argv in commands:
                with self.subTest(role=role, command=argv[0]):
                    with mock.patch.dict(os.environ, pod_environment):
                        result = executor.execute(argv)
                    self.assertEqual(0, result.exit_code, result.stderr)
                    self.assertEqual(
                        {
                            "MALLOC_ARENA_MAX": unset,
                            credential_proxy.GCLOUD_FILE_LOGGING_OFF_ENV: gcloud_logging_off,
                        },
                        dict(line.split("=", 1) for line in result.stdout.splitlines()),
                    )

    def test_serve_keeps_the_pods_allocator_and_gcloud_logging_variables_from_the_bootstrap_command(self):
        # `bootstrap` gives its command the command environment plus a second
        # list of names from the proxy's own environment. A `serve` with no
        # bootstrap command does not reach that list. This starts `serve` with
        # one, for each role, with both names in the proxy's environment, and
        # reads what the command was given. On GKE the operator's bootstrap
        # command runs gcloud. Every role sets the gcloud name itself, to
        # its own value; the pod's value must not replace it.
        pod_environment = {
            "MALLOC_ARENA_MAX": "2",
            credential_proxy.GCLOUD_FILE_LOGGING_OFF_ENV: "0",
        }
        unset = "<unset>"
        # The command writes these two names and nothing else, so a failure
        # cannot put the rest of an environment in a log.
        command = (
            "{ "
            + " ".join(f"printf '{name}=%s\\n' \"${{{name}-{unset}}}\";" for name in pod_environment)
            + ' } > "$HOME/bootstrap-names"'
        )
        for role, gcloud_logging_off in (
            (credential_proxy_client.EXEC_ROLE, "1"),
            ("broker", "1"),
            ("combined", "1"),
        ):
            with self.subTest(role=role):
                self._serve_with(
                    None,
                    extra_env={
                        "CREDENTIAL_PROXY_ROLE": role,
                        "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND": command,
                        **pod_environment,
                    },
                )
                written = CredentialProxyHandler.executor.home_dir / "bootstrap-names"
                given = written.read_text(encoding="utf-8")
                # Removed before the assertion, so the next role starts with no
                # file also when this role fails: a bootstrap that did not run
                # cannot pass, or fail, on the file of the role before it.
                written.unlink()
                self.assertEqual(
                    {
                        "MALLOC_ARENA_MAX": unset,
                        credential_proxy.GCLOUD_FILE_LOGGING_OFF_ENV: gcloud_logging_off,
                    },
                    dict(line.split("=", 1) for line in given.splitlines()),
                )

    def test_serve_gives_only_the_exec_role_the_kubectl_cache_reclaimer(self):
        for role, wired in ((credential_proxy_client.EXEC_ROLE, True), ("broker", False)):
            with self.subTest(role=role):
                self._serve_with(None, extra_env={"CREDENTIAL_PROXY_ROLE": role})
                executor = CredentialProxyHandler.executor
                reclaimers = CredentialProxyHandler.watermark_gate._reclaimers
                self.assertEqual(wired, executor.reclaim_kubectl_cache in reclaimers)

    def test_serve_hands_the_executor_the_container_limit(self):
        # The derivation runs in `serve`, not in the executor, so a test that
        # builds an executor directly gets no budget whatever the runner's
        # cgroup says, and this is the one place the variable has to reach.
        self._serve_with(None, extra_env={credential_proxy.ENV_MEMORY_LIMIT_BYTES: "1073741824"})
        self.assertEqual(1073741824, CredentialProxyHandler.executor.memory_limit_bytes)

    def test_serve_disables_the_budget_when_no_limit_is_known(self):
        with mock.patch.object(credential_proxy, "CGROUP_MEMORY_MAX_PATH", str(Path(self.tmp.name) / "absent")):
            self._serve_with(None)
        self.assertIsNone(CredentialProxyHandler.executor.memory_limit_bytes)

    def test_serve_disarms_the_gate_when_the_env_var_says_false(self):
        CredentialProxyHandler.enforce_read_only = True
        self.assertFalse(self._serve_with("false"))

    def test_serve_leaves_the_gate_armed_on_a_typo(self):
        CredentialProxyHandler.enforce_read_only = False
        self.assertTrue(self._serve_with("banana"))

    def _served_sweep(self, role, managed, extra_env=None):
        """The sweep `serve` started in `role`, with `start` stubbed; None if none was."""
        with mock.patch.object(credential_proxy, "resolve_role", return_value=role), \
                mock.patch.object(credential_proxy, "managed_repositories", managed), \
                mock.patch.object(credential_proxy, "start_agent_api_proxy", mock.MagicMock()), \
                mock.patch.object(credential_proxy.vcs_readings.ReadingsSweep, "start", autospec=True) as start:
            self._serve_with(None, extra_env=extra_env)
        if not start.called:
            return None
        start.assert_called_once()
        (sweep,) = start.call_args.args
        return sweep

    def test_the_sweep_starts_in_the_broker_role_and_not_in_api_proxy(self):
        managed = mock.Mock(return_value=frozenset({"github.com/acme/infra"}))
        for role in ("broker", "combined"):
            with self.subTest(role=role):
                sweep = self._served_sweep(role, managed)
                self.assertIsNotNone(sweep)
                self.assertIs(CredentialProxyHandler.vcs.registry, sweep._registry)
                self.assertIs(CredentialProxyHandler.metrics, sweep._metrics)
                self.assertIs(credential_proxy.sweep_app_credential, sweep._app_credential)
                self.assertIs(
                    credential_proxy.sweep_repositories, sweep._managed, "the sweep must re-read the live list, not a copy"
                )
                with mock.patch.object(credential_proxy, "managed_repositories", managed), \
                        mock.patch.object(credential_proxy, "project_repositories", return_value=frozenset()):
                    self.assertEqual(frozenset({"github.com/acme/infra"}), sweep._managed())
                with mock.patch.object(credential_proxy, "sweep_transport_for", return_value="transport") as built:
                    self.assertEqual("transport", sweep._transport_for("forge", "acme/infra"))
                # Counted by the broker's one forge-call budget, the request path's too.
                self.assertIsInstance(CredentialProxyHandler.vcs.forge_budget, forge_budget.ForgeBudget)
                self.assertIs(CredentialProxyHandler.metrics.forge_budget, CredentialProxyHandler.vcs.forge_budget)
                built.assert_called_once_with(
                    CredentialProxyHandler.executor, "forge", "acme/infra", budget=CredentialProxyHandler.vcs.forge_budget
                )
                # Its calls are counted in that budget, and it reads the shared
                # listing the broker holds when a sweep begins: the one kept
                # beside a running sweep, none where the listing's switch is off.
                self.assertIs(CredentialProxyHandler.vcs.forge_budget, sweep._forge_budget)
                self.assertIsNotNone(CredentialProxyHandler.vcs.proposal_listings)
                self.assertIs(CredentialProxyHandler.vcs.proposal_listings, sweep._proposal_listing())
                with mock.patch.object(CredentialProxyHandler.vcs, "proposal_listings", "started later"):
                    self.assertEqual("started later", sweep._proposal_listing())
                sweep = self._served_sweep(role, managed, extra_env={credential_proxy.VCS_PROPOSAL_LISTING_ENV: "off"})
                self.assertIsNone(sweep._proposal_listing())

        proxy = mock.MagicMock()
        with mock.patch.object(credential_proxy, "resolve_role", return_value="api-proxy"), \
                mock.patch.object(credential_proxy, "start_agent_api_proxy", return_value=proxy), \
                mock.patch.object(credential_proxy.vcs_readings.ReadingsSweep, "start", autospec=True) as start:
            credential_proxy.serve(types.SimpleNamespace())
        proxy.serve_forever.assert_called_once_with()
        start.assert_not_called()

    def test_the_door_takes_the_environments_cap_or_the_fallback_and_derives_none(self):
        # No Envoy fronts the agent API door, so the derivation's argument
        # (Envoy's breaker refuses before the cap) does not hold there: the
        # door is built with MAX_THREADS_ENV, else 1024, and the Envoy config
        # is not read in the api-proxy role. In the combined role the
        # listener behind Envoy takes the derived cap and the door its own.
        not_derived = mock.patch.object(
            credential_proxy, "default_max_threads", side_effect=AssertionError("the Envoy config was read for the door")
        )
        for value, expected in ((None, 1024), ("12", 12), ("many", 1024), ("0", 1024)):
            proxy = mock.MagicMock()
            with self.subTest(value=value), not_derived, mock.patch.dict(os.environ), \
                    mock.patch.object(credential_proxy, "resolve_role", return_value="api-proxy"), \
                    mock.patch.object(credential_proxy, "start_agent_api_proxy", return_value=proxy) as started:
                os.environ.pop(credential_proxy.MAX_THREADS_ENV, None)
                if value is not None:
                    os.environ[credential_proxy.MAX_THREADS_ENV] = value
                credential_proxy.serve(types.SimpleNamespace())
                started.assert_called_once_with(max_threads=expected)
                proxy.serve_forever.assert_called_once_with()
        # Under a clean environment, not the invoking shell's: a host that
        # exports the variable would otherwise fail this line with the code right.
        with mock.patch.dict(os.environ):
            os.environ.pop(credential_proxy.MAX_THREADS_ENV, None)
            self.assertEqual(credential_proxy.FALLBACK_MAX_THREADS, credential_proxy.door_thread_cap_from_env())
        self.addCleanup(setattr, credential_proxy.ThreadCap, "max_threads", credential_proxy.ThreadCap.max_threads)
        with mock.patch.object(credential_proxy, "resolve_role", return_value="combined"), \
                mock.patch.object(credential_proxy, "thread_cap_from_env", return_value=4160), \
                mock.patch.object(credential_proxy, "start_agent_api_proxy", mock.MagicMock()) as started:
            self._serve_with(None)
        started.assert_called_once_with(max_threads=1024)
        self.assertEqual(4160, credential_proxy.ThreadCap.max_threads)

    def test_the_door_is_built_with_the_cap_it_is_given(self):
        names = ("external_key", "upstream_key", "workspace_root")
        for name in names:
            self.addCleanup(setattr, AgentAPIProxyHandler, name, AgentAPIProxyHandler.__dict__.get(name))
        with mock.patch.dict(os.environ, {"API_SERVER_EXTERNAL_KEY": "external", "AGENT_API_PROXY_PORT": "0"}), \
                self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            server = credential_proxy.start_agent_api_proxy(max_threads=3)
        self.addCleanup(server.server_close)
        self.assertIsInstance(server, credential_proxy.ThreadingTCPHTTPServer)
        self.assertEqual(3, server.connection_cap)
        self.assertTrue(any("3 connections at once" in line and credential_proxy.MAX_THREADS_ENV in line for line in logs.output), logs.output)

    def test_the_sweep_env_turns_it_off_and_nothing_else_does(self):
        # Installs sharing one App installation (the eval lanes, #4611) turn
        # the sweep off, in any of the spellings the broker's other switches
        # take; an unset, "on" or misspelt value leaves it on, so a typo can't
        # quietly stop a real install's readings.
        managed = mock.Mock(return_value=frozenset({"github.com/acme/infra"}))
        env = credential_proxy.VCS_READINGS_ENV
        for value in ("off", " OFF ", "false", "0", "no"):
            with self.subTest(value=value):
                self.assertIsNone(self._served_sweep("broker", managed, {env: value}))
        for value in ("", "on", "true", "1", "banana"):
            with self.subTest(value=value):
                self.assertIsNotNone(self._served_sweep("broker", managed, {env: value}))
        with mock.patch.dict(os.environ, {env: "banana"}), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertTrue(credential_proxy.readings_sweep_enabled())
        self.assertIn("stays on", "\n".join(logs.output))

    def test_the_sweep_starts_on_an_empty_list_and_its_pass_makes_no_forge_call(self):
        sweep = self._served_sweep("broker", mock.Mock(return_value=frozenset()))
        self.assertIsNotNone(sweep, "an install with no managed repository at boot never gets readings")
        sweep._transport_for = mock.Mock(side_effect=AssertionError("a forge call on an empty list"))
        sweep._metrics = mock.Mock()
        sweep.run_once()
        sweep._transport_for.assert_not_called()
        sweep._metrics.record_reading_failure.assert_not_called()
        sweep._metrics.set_readings.assert_not_called()

    def test_the_sweep_reads_a_list_unreadable_at_boot_on_the_next_pass(self):
        from test_vcs_readings import REPO, FakeForge, FakeMetrics, FakeRegistry, FakeTransport

        forge = FakeForge()
        forge.add(1, "merged")
        forge.add(2, "open")
        managed = mock.Mock(side_effect=[OSError("ConfigMap not mounted yet"), frozenset({REPO})])
        sweep = self._served_sweep("combined", managed)
        self.assertIsNotNone(sweep, "one failed read at boot turned readings off for the life of the pod")

        sweep._registry = FakeRegistry({REPO: forge})
        sweep._transport_for = lambda f, r: FakeTransport(f)
        sweep._metrics = FakeMetrics()
        # The sweep reads the managed list less `project_repos` on every pass.
        with mock.patch.object(credential_proxy, "managed_repositories", managed), \
                mock.patch.object(credential_proxy, "project_repositories", return_value=frozenset()):
            with self.assertLogs(credential_proxy.vcs_readings.LOGGER, level="WARNING"):
                sweep.run_once()
            self.assertEqual(([], []), (sweep._metrics.readings, sweep._metrics.failures))
            sweep.run_once()
        (outcomes, _details), = sweep._metrics.readings
        self.assertEqual((1, 1, 0), (outcomes.open, outcomes.merged, outcomes.closed))

    def test_serve_wires_base_branch_and_refuses_push_with_env_cleared(self):
        # Wires --base-branch CLI argument into CredentialProxyHandler.base_branch
        # and CredentialProxyHandler.vcs.base_branch, and verifies git_push_violation
        # enforces the configured base branch even with environment variables clear (#1498).
        args = argparse.Namespace(
            policy=str(self.policy_path),
            host="127.0.0.1",
            port=0,
            unix_socket=str(Path(self.tmp.name) / "backend.sock"),
            timeout_seconds=5,
            max_request_bytes=1 << 20,
            max_output_bytes=1 << 20,
            state_dir=str(Path(self.tmp.name) / "state"),
            role="full",
            base_branch="release/custom-base",
        )
        environment = {
            "API_SERVER_EXTERNAL_KEY": "external",
            "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND": "",
            "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
        }
        bound = []

        class FakeServer:
            def __init__(self, *a, **k):
                bound.append(self)

            def serve_forever(self):
                pass

            def server_close(self):
                pass

        class FakeThread:
            def __init__(self, target, daemon=True, name=None):
                pass

            def start(self):
                pass

        def stop(*_):
            raise self._Stop()

        try:
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", FakeServer), \
                    mock.patch.object(credential_proxy.threading, "Thread", FakeThread), \
                    mock.patch.object(credential_proxy.ThreadingUnixHTTPServer, "serve_forever", stop):
                with self.assertRaises(self._Stop):
                    credential_proxy.serve(args)

            self.assertEqual("release/custom-base", CredentialProxyHandler.base_branch)
            self.assertIsNotNone(CredentialProxyHandler.vcs)
            assert CredentialProxyHandler.vcs is not None
            self.assertEqual("release/custom-base", CredentialProxyHandler.vcs.base_branch)

            # With environment cleared, push to release/custom-base is refused via CredentialProxyHandler.base_branch
            with mock.patch.dict(os.environ, {}, clear=True):
                violation = git_argument_violation(["git", "push", "origin", "release/custom-base"])
                self.assertIsNotNone(violation)
                self.assertIn("protected branch 'release/custom-base' is refused", violation or "")
        finally:
            CredentialProxyHandler.base_branch = ""
            for s in bound:
                s.server_close()

    # `apps` is spelled with another of GitHub's hosts: kept under the
    # canonical one, it is matched by every request for the repository.
    PINS = json.dumps(
        [
            {"repository": "https://github.com/acme/infra", "branch": "refs/heads/gitops-base"},
            {"repository": "https://www.github.com/acme/apps", "branch": "release"},
        ]
    )

    def test_serve_wires_the_pinned_bases_into_every_door_with_env_cleared(self):
        # The argparse default is where CREDENTIAL_PROXY_PINNED_BASES is read;
        # `serve` takes the parsed value and nothing else.
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_PINNED_BASES": self.PINS}, clear=True
        ), mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            parsed = credential_proxy.parse_args()
        self.assertEqual(self.PINS, parsed.pinned_bases)

        args = argparse.Namespace(
            policy=str(self.policy_path),
            host="127.0.0.1",
            port=0,
            unix_socket=str(Path(self.tmp.name) / "backend.sock"),
            timeout_seconds=5,
            max_request_bytes=1 << 20,
            max_output_bytes=1 << 20,
            state_dir=str(Path(self.tmp.name) / "state"),
            role="full",
            base_branch="",
            pinned_bases=parsed.pinned_bases,
        )
        environment = {
            "API_SERVER_EXTERNAL_KEY": "external",
            "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND": "",
            "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
        }
        bound = []

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        def stop(server):
            bound.append(server)
            raise self._Stop()

        originals = (
            CredentialProxyHandler.base_branch,
            CredentialProxyHandler.pinned_bases,
            CredentialProxyHandler.vcs,
        )
        expected = {
            ("github.com", "acme/infra"): "gitops-base",
            ("github.com", "acme/apps"): "release",
        }
        try:
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", mock.MagicMock()), \
                    mock.patch.object(credential_proxy.threading, "Thread", FakeThread), \
                    mock.patch.object(credential_proxy.ThreadingUnixHTTPServer, "serve_forever", stop):
                with self.assertRaises(self._Stop):
                    credential_proxy.serve(args)

            self.assertEqual(expected, CredentialProxyHandler.pinned_bases)
            assert CredentialProxyHandler.vcs is not None
            self.assertEqual(expected, CredentialProxyHandler.vcs.pinned_bases)
            for repository, base in (
                ("acme/infra", "gitops-base"),
                ("acme/apps", "release"),
                ("https://www.github.com/acme/apps", "release"),
                ("https://github.com/Acme/Apps.git", "release"),
                ("acme/other", None),
            ):
                with self.subTest(repository=repository):
                    self.assertEqual(
                        base,
                        CredentialProxyHandler.vcs.capabilities({"repository": repository})["baseBranch"],
                    )

            # Each pinned branch is protected from a direct push, with no
            # `--base-branch` and the environment cleared.
            with mock.patch.dict(os.environ, {}, clear=True):
                for branch in ("gitops-base", "release"):
                    with self.subTest(push=branch):
                        violation = git_argument_violation(["git", "push", "origin", f"HEAD:{branch}"])
                        self.assertIn(f"protected branch '{branch}' is refused", violation or "")
                # Paired ordinary use: an ordinary branch still pushes.
                self.assertIsNone(
                    git_argument_violation(["git", "push", "origin", "HEAD:platform-agent/fix"])
                )
        finally:
            (
                CredentialProxyHandler.base_branch,
                CredentialProxyHandler.pinned_bases,
                CredentialProxyHandler.vcs,
            ) = originals
            for server in bound:
                server.server_close()

    def test_the_base_repository_flag_is_gone(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            sys, "argv", ["credential_proxy.py", "--base-repository", "acme/infra"]
        ), mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                credential_proxy.parse_args()

    def _serve_with_pinned_bases(self, pinned_bases, pinned_bases_file="", pinned_bases_sha256=""):
        args = argparse.Namespace(
            policy=str(self.policy_path),
            host="127.0.0.1",
            port=0,
            unix_socket=str(Path(self.tmp.name) / "backend.sock"),
            timeout_seconds=5,
            max_request_bytes=1 << 20,
            max_output_bytes=1 << 20,
            state_dir=str(Path(self.tmp.name) / "state"),
            role="full",
            base_branch="",
            pinned_bases=pinned_bases,
            pinned_bases_file=pinned_bases_file,
            pinned_bases_sha256=pinned_bases_sha256,
        )
        environment = {
            "API_SERVER_EXTERNAL_KEY": "external",
            "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND": "",
            "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
        }
        bound = []

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        def stop(server):
            bound.append(server)
            raise self._Stop()

        originals = (
            CredentialProxyHandler.base_branch,
            CredentialProxyHandler.pinned_bases,
            CredentialProxyHandler.vcs,
        )
        try:
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", mock.MagicMock()), \
                    mock.patch.object(credential_proxy.threading, "Thread", FakeThread), \
                    mock.patch.object(credential_proxy.ThreadingUnixHTTPServer, "serve_forever", stop):
                credential_proxy.serve(args)
        finally:
            (
                CredentialProxyHandler.base_branch,
                CredentialProxyHandler.pinned_bases,
                CredentialProxyHandler.vcs,
            ) = originals
            for server in bound:
                server.server_close()

    def test_serve_refuses_pinned_bases_that_do_not_parse(self):
        # A pin that matches nothing would leave that repository's base off
        # with nothing said, so the broker does not start on one.
        infra = "https://github.com/acme/infra"
        for value in (
            "not json",
            '{"repository": "https://github.com/acme/infra", "branch": "b"}',
            '["https://github.com/acme/infra"]',
            "[null]",
            # A repository with no stated host would be matched on whichever
            # forge a request resolved to.
            json.dumps([{"repository": "acme/infra", "branch": "b"}]),
            json.dumps([{"repository": "github.com/acme/infra", "branch": "b"}]),
            json.dumps([{"repository": "https://github.com/-acme/infra", "branch": "b"}]),
            json.dumps([{"repository": 7, "branch": "b"}]),
            json.dumps([{"branch": "b"}]),
            json.dumps([{"repository": infra}]),
            json.dumps([{"repository": infra, "branch": ""}]),
            json.dumps([{"repository": infra, "branch": "refs/heads/"}]),
            json.dumps([{"repository": infra, "branch": "HEAD"}]),
            json.dumps([{"repository": infra, "branch": "-x"}]),
            json.dumps([{"repository": infra, "branch": "a..b"}]),
            json.dumps([{"repository": infra, "branch": ["b"]}]),
            # A branch some door would read as another branch: `heads/x` is
            # read as `x` by a push, and a second `refs/heads/` as the first.
            json.dumps([{"repository": infra, "branch": "heads/x"}]),
            json.dumps([{"repository": infra, "branch": "refs/heads/heads/x"}]),
            json.dumps([{"repository": infra, "branch": "refs/heads/refs/heads/HEAD"}]),
            json.dumps([{"repository": infra, "branch": "refs/heads/refs/heads/x"}]),
            # A path the forge never reads as a repository, which no request
            # could match: one segment, three, and a name that reads back as
            # another once asked for.
            json.dumps([{"repository": "https://github.com/acme", "branch": "b"}]),
            json.dumps([{"repository": "https://github.com/acme/infra/extra", "branch": "b"}]),
            json.dumps([{"repository": "https://github.com/acme/infra.git.git", "branch": "b"}]),
            # A host no forge this install serves.
            json.dumps([{"repository": "https://gitlab.example/acme/infra", "branch": "b"}]),
            json.dumps([{"repository": "https://gitlab.com/acme/infra", "branch": "b"}]),
            # One repository pinned twice, however it is spelled.
            json.dumps(
                [
                    {"repository": infra, "branch": "a"},
                    {"repository": "https://GitHub.com/Acme/Infra.git", "branch": "b"},
                ]
            ),
            json.dumps(
                [
                    {"repository": infra, "branch": "a"},
                    {"repository": "https://www.github.com/acme/infra", "branch": "b"},
                ]
            ),
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_PINNED_BASES"):
                    self._serve_with_pinned_bases(value)

    def test_each_pin_is_kept_under_its_forge_s_reading(self):
        # The canonical host and the path the forge reads, whichever of the
        # forge's hosts and spellings the pin was written with, and the branch
        # with one `refs/heads/` gone.
        for repository in (
            "https://github.com/acme/infra",
            "https://www.github.com/acme/infra",
            "https://WWW.GitHub.com/acme/infra.git",
            "git@github.com:acme/infra.git",
        ):
            for branch in ("release/q3", "refs/heads/release/q3", " release/q3 "):
                with self.subTest(repository=repository, branch=branch):
                    self.assertEqual(
                        {("github.com", "acme/infra"): "release/q3"},
                        credential_proxy.parse_pinned_bases(
                            json.dumps([{"repository": repository, "branch": branch}])
                        ),
                    )
        for empty in ("", "  ", "[]"):
            with self.subTest(empty=empty):
                self.assertEqual({}, credential_proxy.parse_pinned_bases(empty))

    def test_a_pin_on_another_spelling_of_the_host_matches_a_request(self):
        pins = credential_proxy.parse_pinned_bases(
            json.dumps([{"repository": "https://www.github.com/acme/infra", "branch": "release"}])
        )
        broker = vcs_broker.VcsBroker(
            Path(self.tmp.name) / "vcs",
            git_runner=lambda *a, **k: self.fail("git ran"),
            pinned_bases=pins,
        )
        for repository in ("acme/infra", "https://github.com/acme/infra", "https://www.github.com/acme/infra"):
            with self.subTest(repository=repository):
                self.assertEqual(
                    "release", broker.capabilities({"repository": repository})["baseBranch"]
                )

    def test_a_pinned_base_cannot_be_pushed_under_another_spelling(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            CredentialProxyHandler, "pinned_bases", {("github.com", "acme/infra"): "release"}
        ):
            for target in ("release", "refs/heads/release", "heads/release"):
                with self.subTest(target=target):
                    violation = git_argument_violation(["git", "push", "origin", f"HEAD:{target}"])
                    self.assertIn("protected branch 'release' is refused", violation or "")
            # Paired ordinary use: `refs/heads/heads/release` is another branch.
            self.assertIsNone(
                git_argument_violation(["git", "push", "origin", "HEAD:refs/heads/heads/release"])
            )

    def test_a_mixed_case_pin_cannot_be_pushed_in_its_own_case(self):
        # git matches a push destination case-sensitively, so `Heads/x` is the
        # branch `refs/heads/Heads/x`, not `x`. Boot admits both pins (the
        # one-spelling rule's prefixes are lowercase), so the push check must
        # not strip a prefix that git would not.
        for pin, target in (
            ("Heads/x", "Heads/x"),
            ("Heads/x", "refs/heads/Heads/x"),
            ("Refs/Heads/x", "Refs/Heads/x"),
        ):
            with self.subTest(pin=pin, target=target):
                pins = credential_proxy.parse_pinned_bases(
                    json.dumps([{"repository": "https://github.com/acme/infra", "branch": pin}])
                )
                self.assertEqual({("github.com", "acme/infra"): pin}, pins)
                with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                    CredentialProxyHandler, "pinned_bases", pins
                ):
                    violation = git_argument_violation(["git", "push", "origin", f"HEAD:{target}"])
                self.assertIn(f"protected branch '{pin}' is refused", violation or "")
        # Paired ordinary use: under the pin `Heads/x`, `x` is another branch.
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            CredentialProxyHandler, "pinned_bases", {("github.com", "acme/infra"): "Heads/x"}
        ):
            self.assertIsNone(git_argument_violation(["git", "push", "origin", "HEAD:x"]))

    def test_a_pin_is_protected_under_the_name_it_is_stored_by(self):
        # The stored pin is the branch proposals are told to target, so it is
        # protected as it is, not read again as another branch. Boot refuses
        # a `heads/` pin; one set here directly shows the push check does not
        # re-read it as `x` and leave `refs/heads/heads/x`, the pinned branch,
        # open.
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            CredentialProxyHandler, "pinned_bases", {("github.com", "acme/infra"): "heads/x"}
        ):
            violation = git_argument_violation(["git", "push", "origin", "HEAD:refs/heads/heads/x"])
        self.assertIn("protected branch 'heads/x' is refused", violation or "")

    # The value an operator renders into CREDENTIAL_PROXY_PINNED_BASES when
    # the list is too long for a variable (pinnedBasesEnvMoved in
    # k8s-operator/internal/controller/credential_proxy_pinned_bases.go).
    MOVED = (
        "moved to CREDENTIAL_PROXY_PINNED_BASES_FILE: the list is too long for a "
        "variable, and a broker image that reads only this variable cannot enforce it"
    )
    OTHER_PINS = json.dumps(
        [{"repository": "https://github.com/acme/other", "branch": "from-the-variable"}]
    )
    FILE_PINS = {
        ("github.com", "acme/infra"): "gitops-base",
        ("github.com", "acme/apps"): "release",
    }

    def _pins_file(self, text, name="pinned-bases.json"):
        path = Path(self.tmp.name) / name
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        return str(path)

    def test_the_pinned_bases_file_is_read_from_the_environment(self):
        with mock.patch.dict(
            os.environ,
            {"CREDENTIAL_PROXY_PINNED_BASES_FILE": "/etc/credential-proxy/pinned-bases.json"},
            clear=True,
        ), mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            parsed = credential_proxy.parse_args()
        self.assertEqual("/etc/credential-proxy/pinned-bases.json", parsed.pinned_bases_file)
        self.assertEqual("", parsed.pinned_bases)
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            self.assertEqual("", credential_proxy.parse_args().pinned_bases_file)

    def test_the_pinned_bases_are_read_from_the_file(self):
        self.assertEqual(
            self.FILE_PINS, credential_proxy.load_pinned_bases(self._pins_file(self.PINS), "")
        )
        # A list far past what one variable holds: 2,000 repositories.
        many = [
            {"repository": f"https://github.com/acme/repository-{i:05d}", "branch": "release"}
            for i in range(2000)
        ]
        document = json.dumps(many, separators=(",", ":"))
        self.assertGreater(len(document), 128 * 1024)
        pins = credential_proxy.load_pinned_bases(self._pins_file(document), "")
        self.assertEqual(2000, len(pins))
        self.assertEqual("release", pins[("github.com", "acme/repository-01999")])

    def test_a_named_file_is_the_only_source_of_the_pinned_bases(self):
        # Each pairing of operator and broker image an upgrade passes through.
        path = self._pins_file(self.PINS)
        for name, file_path, variable, expected in (
            # An operator from before the file: the variable alone.
            ("old operator", "", self.PINS, self.FILE_PINS),
            ("old operator, a blank file variable", "  ", self.PINS, self.FILE_PINS),
            ("old operator, no base pinned", "", "", {}),
            ("old operator, a list of nothing", "", "[]", {}),
            # This operator, a short list: the file and the same list beside it.
            ("new operator, short list", path, self.PINS, self.FILE_PINS),
            # This operator, a long list: the variable says where the list went.
            ("new operator, long list", path, self.MOVED, self.FILE_PINS),
            # The two never differ as rendered; if they did, the file is read.
            ("the variable differs", path, self.OTHER_PINS, self.FILE_PINS),
        ):
            with self.subTest(name):
                self.assertEqual(expected, credential_proxy.load_pinned_bases(file_path, variable))

    def test_a_broker_from_before_the_file_refuses_the_moved_value(self):
        # A broker image from before the file reads the variable alone, with
        # this parser. Under an operator that moved a long list to the file
        # it must not start with no base pinned: the value is not JSON, and
        # the parser refuses it at boot.
        with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_PINNED_BASES: not JSON"):
            credential_proxy.parse_pinned_bases(self.MOVED)
        with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_PINNED_BASES: not JSON"), \
                self.assertNoLogs(credential_proxy.LOGGER, level="INFO"):
            self._serve_with_pinned_bases(self.MOVED)

    def test_a_named_file_that_did_not_arrive_is_refused_not_read_as_no_pin(self):
        # The variable beside it holds a good list each time: a file that is
        # named and cannot be read is never replaced by the variable, and
        # never read as "no base pinned".
        directory = Path(self.tmp.name) / "a-directory"
        directory.mkdir()
        truncated = self.PINS[: len(self.PINS) // 2]
        for name, path, detail in (
            ("missing", str(Path(self.tmp.name) / "absent.json"), "cannot read it"),
            ("a directory", str(directory), "cannot read it"),
            ("empty", self._pins_file("", "empty.json"), "the file is empty"),
            ("blank", self._pins_file(" \n\t\n", "blank.json"), "the file is empty"),
            ("not UTF-8", self._pins_file(b"\xff\xfe[]", "binary.json"), "cannot read it"),
            ("cut short", self._pins_file(truncated, "truncated.json"), "not JSON"),
            ("not JSON", self._pins_file("release", "word.json"), "not JSON"),
            ("an object", self._pins_file('{"repositories": []}', "object.json"), "not an array"),
            ("null", self._pins_file("null", "null.json"), "not an array"),
            # The operator names a file only while a base is pinned, so a
            # list of nothing there is not "no pin"; the variable's `[]` is.
            ("a list of nothing", self._pins_file("[]\n", "none.json"), "the list pins no base"),
            (
                "an entry of another kind",
                self._pins_file('[{"group": "https://github.com/acme", "branch": "x"}]', "group.json"),
                "is not a repository URL with a host",
            ),
        ):
            for variable in (self.PINS, ""):
                with self.subTest(name, variable=bool(variable)):
                    with self.assertRaises(RuntimeError) as raised:
                        credential_proxy.load_pinned_bases(path, variable)
                    message = str(raised.exception)
                    self.assertIn("CREDENTIAL_PROXY_PINNED_BASES_FILE", message)
                    self.assertIn(path, message)
                    self.assertIn(detail, message)

    def test_serve_reads_the_pinned_bases_file_and_refuses_one_that_is_missing(self):
        seen = {}
        build = credential_proxy.build_vcs_broker

        def record(*args, **kwargs):
            seen["pins"] = dict(kwargs["pinned_bases"])
            return build(*args, **kwargs)

        with mock.patch.object(credential_proxy, "build_vcs_broker", record), \
                self.assertRaises(self._Stop):
            self._serve_with_pinned_bases(self.MOVED, self._pins_file(self.PINS))
        self.assertEqual(self.FILE_PINS, seen["pins"])

        missing = str(Path(self.tmp.name) / "absent.json")
        with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_PINNED_BASES_FILE"):
            self._serve_with_pinned_bases(self.PINS, missing)

    # One document and its SHA-256, the same two literals as
    # testPinnedBasesGoldenDocument and testPinnedBasesGoldenSHA256 in
    # k8s-operator/internal/controller/credential_proxy_pinned_bases_test.go.
    # The operator's test holds that this is what it writes and the digest it
    # renders; the tests here hold that the broker accepts the pair. Change
    # one side's bytes and one of the two fails.
    GOLDEN_DOCUMENT = '[{"repository":"https://github.com/gke-labs/infra","branch":"release"}]'
    GOLDEN_SHA256 = "9bc93da33a99682211b7f521c5f3131fac8003a8b4974fadb5ab549d60dffe76"
    GOLDEN_PINS = {("github.com", "gke-labs/infra"): "release"}
    # The same list with another branch: the file as it was before a change.
    STALE_DOCUMENT = '[{"repository":"https://github.com/gke-labs/infra","branch":"main"}]'

    def test_the_pinned_bases_digest_is_read_from_the_environment(self):
        with mock.patch.dict(
            os.environ,
            {"CREDENTIAL_PROXY_PINNED_BASES_SHA256": self.GOLDEN_SHA256},
            clear=True,
        ), mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            self.assertEqual(self.GOLDEN_SHA256, credential_proxy.parse_args().pinned_bases_sha256)
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            self.assertEqual("", credential_proxy.parse_args().pinned_bases_sha256)

    def test_the_file_the_operator_wrote_matches_the_digest_it_rendered(self):
        self.assertEqual(
            self.GOLDEN_SHA256, hashlib.sha256(self.GOLDEN_DOCUMENT.encode("utf-8")).hexdigest()
        )
        path = self._pins_file(self.GOLDEN_DOCUMENT)
        self.assertEqual(
            self.GOLDEN_PINS, credential_proxy.load_pinned_bases(path, "", self.GOLDEN_SHA256)
        )
        # The variable beside the file is never what the digest is checked
        # against: a short list's copy, or the long list's notice.
        for variable in (self.GOLDEN_DOCUMENT, self.MOVED, self.OTHER_PINS):
            with self.subTest(variable=variable[:20]):
                self.assertEqual(
                    self.GOLDEN_PINS,
                    credential_proxy.load_pinned_bases(path, variable, self.GOLDEN_SHA256),
                )

    def test_a_file_that_is_not_the_one_the_digest_names_is_refused(self):
        stale_sha256 = hashlib.sha256(self.STALE_DOCUMENT.encode("utf-8")).hexdigest()
        for name, content in (
            # The file as it was before the last change: a good list, the wrong one.
            ("the list from before a change", self.STALE_DOCUMENT),
            # The digest is of the bytes, so one byte more is another file.
            ("a trailing newline", self.GOLDEN_DOCUMENT + "\n"),
            ("other key order", '[{"branch":"release","repository":"https://github.com/gke-labs/infra"}]'),
            ("cut short", self.GOLDEN_DOCUMENT[:30]),
            ("empty", ""),
        ):
            path = self._pins_file(content, "mismatch.json")
            found = hashlib.sha256(content.encode("utf-8")).hexdigest()
            for variable in (self.GOLDEN_DOCUMENT, ""):
                with self.subTest(name, variable=bool(variable)):
                    with self.assertRaises(RuntimeError) as raised:
                        credential_proxy.load_pinned_bases(path, variable, self.GOLDEN_SHA256)
                    message = str(raised.exception)
                    self.assertIn("CREDENTIAL_PROXY_PINNED_BASES_FILE", message)
                    self.assertIn(path, message)
                    self.assertIn("CREDENTIAL_PROXY_PINNED_BASES_SHA256", message)
                    # The start of each digest, and neither in full.
                    self.assertIn(found[:12] + "...", message)
                    self.assertIn(self.GOLDEN_SHA256[:12] + "...", message)
                    self.assertNotIn(found, message)
                    self.assertNotIn(self.GOLDEN_SHA256, message)
                    # Nothing of the file.
                    self.assertNotIn("gke-labs", message)
                    self.assertNotIn("release", message)
        # The stale file under its own digest is a list like any other: what
        # was refused above is the pairing, not the content.
        self.assertEqual(
            {("github.com", "gke-labs/infra"): "main"},
            credential_proxy.load_pinned_bases(
                self._pins_file(self.STALE_DOCUMENT, "stale.json"), "", stale_sha256
            ),
        )

    def test_no_digest_reads_the_file_as_it_is(self):
        # An operator from before the check names the file and no digest.
        path = self._pins_file(self.STALE_DOCUMENT)
        for digest in ("", "  ", None):
            with self.subTest(digest=digest):
                self.assertEqual(
                    {("github.com", "gke-labs/infra"): "main"},
                    credential_proxy.load_pinned_bases(path, "", digest),
                )
        self.assertEqual(
            {("github.com", "gke-labs/infra"): "main"}, credential_proxy.load_pinned_bases(path, "")
        )

    def test_a_digest_that_is_not_a_sha256_is_refused(self):
        # With the file the digest would have matched, each time: a value
        # that cannot be a digest is not read as "no check".
        path = self._pins_file(self.GOLDEN_DOCUMENT)
        for name, digest in (
            ("upper case", self.GOLDEN_SHA256.upper()),
            ("short", self.GOLDEN_SHA256[:63]),
            ("long", self.GOLDEN_SHA256 + "0"),
            ("not hexadecimal", "g" + self.GOLDEN_SHA256[1:]),
            ("a prefix", "sha256:" + self.GOLDEN_SHA256),
            ("a word", "none"),
            ("two lines", self.GOLDEN_SHA256 + "\n" + self.GOLDEN_SHA256),
        ):
            with self.subTest(name):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "CREDENTIAL_PROXY_PINNED_BASES_SHA256: not 64 lowercase hexadecimal characters",
                ):
                    credential_proxy.load_pinned_bases(path, "", digest)

    def test_a_digest_with_no_file_named_is_refused(self):
        # The digest is of the file. With none named the list would come from
        # the variable, which the digest does not cover.
        for variable in (self.GOLDEN_DOCUMENT, ""):
            for file_path in ("", "  "):
                with self.subTest(variable=bool(variable), file_path=file_path):
                    with self.assertRaisesRegex(RuntimeError, "no file is named"):
                        credential_proxy.load_pinned_bases(file_path, variable, self.GOLDEN_SHA256)

    def test_serve_checks_the_pinned_bases_file_against_the_digest(self):
        seen = {}
        build = credential_proxy.build_vcs_broker

        def record(*args, **kwargs):
            seen["pins"] = dict(kwargs["pinned_bases"])
            return build(*args, **kwargs)

        with mock.patch.object(credential_proxy, "build_vcs_broker", record), \
                self.assertRaises(self._Stop):
            self._serve_with_pinned_bases(
                self.GOLDEN_DOCUMENT, self._pins_file(self.GOLDEN_DOCUMENT), self.GOLDEN_SHA256
            )
        self.assertEqual(self.GOLDEN_PINS, seen["pins"])

        # The file from before a change, under the digest of the new list:
        # serve stops before it pins anything or logs a base.
        seen.clear()
        with mock.patch.object(credential_proxy, "build_vcs_broker", record), \
                self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_PINNED_BASES_SHA256"):
                self._serve_with_pinned_bases(
                    self.GOLDEN_DOCUMENT,
                    self._pins_file(self.STALE_DOCUMENT, "stale.json"),
                    self.GOLDEN_SHA256,
                )
        self.assertEqual({}, seen)
        self.assertNotIn("pinned base repository=", "\n".join(logs.output))

    def test_serve_logs_each_pinned_base(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs, \
                self.assertRaises(self._Stop):
            self._serve_with_pinned_bases(self.PINS)
        output = "\n".join(logs.output)
        self.assertIn(
            "INFO:credential-proxy:pinned base repository=https://github.com/acme/infra branch=gitops-base",
            output,
        )
        self.assertIn(
            "INFO:credential-proxy:pinned base repository=https://github.com/acme/apps branch=release",
            output,
        )


class ReadOnlyOverTheSocketTest(unittest.TestCase):
    """A mutation must stop at the proxy socket, not merely at a decision function."""

    def setUp(self):
        self.executed = []
        owner = self

        class RecordingExecutor:
            ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES

            def git_lease_violation(self, argv, cwd):
                return None

            def execute(
                self,
                argv,
                stdin=None,
                cwd=None,
                kubeconfig_context=None,
                wants_kubeconfig=False,
                caller=None,
            ):
                owner.executed.append(argv)
                return credential_proxy.ExecutionResult(
                    exit_code=0, stdout="", stderr="",
                    duration_ms=0, truncated=False, timed_out=False,
                )

        self.original_executor = getattr(CredentialProxyHandler, 'executor', None)
        self.original_policy = getattr(CredentialProxyHandler, 'policy', None)
        self.original_enforce = getattr(CredentialProxyHandler, 'enforce_read_only', True)
        CredentialProxyHandler.executor = RecordingExecutor()
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        if self.original_executor is not None:
            CredentialProxyHandler.executor = self.original_executor
        if self.original_policy is not None:
            CredentialProxyHandler.policy = self.original_policy
        CredentialProxyHandler.enforce_read_only = self.original_enforce

    def _post(self, argv):
        request = urllib.request.Request(
            self.endpoint + "/v1/exec",
            data=json.dumps({"requestId": "t", "argv": argv, "cwd": "/tmp"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_a_read_reaches_the_executor(self):
        """kubectl get pods (a read) should reach the executor and return 200."""
        status, payload = self._post(["kubectl", "get", "pods"])
        self.assertEqual(200, status)
        self.assertEqual([["kubectl", "get", "pods"]], self.executed)

    def test_a_kubectl_mutation_never_reaches_the_executor(self):
        """kubectl delete ns prod (a mutation) should be blocked before reaching executor."""
        status, payload = self._post(["kubectl", "delete", "ns", "prod"])
        self.assertEqual(403, status)
        self.assertEqual("SECURITY_POLICY_BLOCKED", payload["code"])
        self.assertEqual("kubernetes.read-only", payload["rule"])
        self.assertEqual([], self.executed)

    def test_a_gcloud_mutation_never_reaches_the_executor(self):
        """gcloud container clusters delete should be blocked before reaching executor."""
        status, payload = self._post(["gcloud", "container", "clusters", "delete", "c"])
        self.assertEqual(403, status)
        self.assertEqual("SECURITY_POLICY_BLOCKED", payload["code"])
        self.assertEqual("gcp.read-only", payload["rule"])
        self.assertEqual([], self.executed)

    def test_identity_flag_refusal_over_the_wire(self):
        """kubectl --as=admin@corp.com get secrets should be blocked for impersonation."""
        status, payload = self._post(["kubectl", "--as=admin@corp.com", "get", "secrets"])
        self.assertEqual(403, status)
        self.assertEqual("SECURITY_POLICY_BLOCKED", payload["code"])
        self.assertEqual("identity.caller-supplied-impersonation", payload["rule"])
        self.assertEqual([], self.executed)

    def test_kill_switch_allows_mutation_through(self):
        """With enforce_read_only = False, mutations should reach the executor."""
        CredentialProxyHandler.enforce_read_only = False
        status, payload = self._post(["kubectl", "delete", "ns", "prod"])
        self.assertEqual(200, status)
        self.assertEqual("completed", payload["status"])
        self.assertEqual([["kubectl", "delete", "ns", "prod"]], self.executed)

    def test_credential_denylist_takes_precedence_over_read_only(self):
        """A rule from the credential denylist should report its own rule_id, not read-only.

        The gate runs after policy.blocked_by, so credential rules like
        kubernetes.token-disclosure keep their own rule ids rather than being
        masked by a read-only refusal.
        """
        # Create a policy with a rule that blocks token disclosure
        rules = [
            credential_proxy.Rule(
                rule_id="kubernetes.token-disclosure",
                pattern=__import__('re').compile(r"create\s+token", __import__('re').IGNORECASE),
                message="Token disclosure is not allowed"
            )
        ]
        CredentialProxyHandler.policy = Policy(
            rules=rules,
            blocked_message="blocked"
        )

        # This command matches the denylist rule, not the read-only gate
        status, payload = self._post(["kubectl", "create", "token", "sa"])
        self.assertEqual(403, status)
        self.assertEqual("SECURITY_POLICY_BLOCKED", payload["code"])
        # Should report the denylist rule, not read-only
        self.assertEqual("kubernetes.token-disclosure", payload["rule"])
        self.assertEqual([], self.executed)


class VcsGitPathTest(unittest.TestCase):
    """The version-control broker's git is a door of its own, not a wider `/v1/exec`.

    `execute_vcs_git` is a separate method with its own root and its own
    subcommand list. Sharing one with `/v1/exec` would grant each path the
    other's subcommands for no reason beyond the convenience of a single
    method.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def executor(self, **environment):
        with mock.patch.dict(os.environ, environment):
            return CommandExecutor(
                timeout_seconds=10,
                max_output_bytes=1 << 16,
                state_dir=str(Path(self.temp_dir.name) / "state"),
            )

    def tree(self, executor, name="scratch"):
        path = executor.vcs_root / name
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--quiet"], cwd=path, check=True, capture_output=True
        )
        return path

    def test_the_scratch_root_is_not_inside_the_volume_the_agent_writes(self):
        executor = self.executor()
        self.assertFalse(
            credential_proxy._within(executor.workspace_dir, executor.vcs_root),
            "the agent's volume must not contain the broker's scratch trees",
        )
        self.assertFalse(
            credential_proxy._within(executor.vcs_root, executor.workspace_dir)
        )
        self.assertTrue(executor.vcs_root.is_dir())

    def test_the_door_accepts_only_the_subcommands_the_broker_issues(self):
        executor = self.executor()
        scratch = self.tree(executor)
        # `bundle` is the version-control path's: accepted here (git's own
        # "refusing to create empty bundle" is an answer, not a refusal by the
        # executor).
        executor.execute_vcs_git(
            ["git", "bundle", "create", str(scratch / "out.bundle"), "--all"],
            scratch,
            check=False,
        )
        # And the door refuses what the broker never issues.
        for argv in (
            ["git", "config", "--get", "user.name"],
            ["git", "submodule", "foreach", "id"],
            ["git", "filter-branch", "--tree-filter", "id"],
            ["git", "bisect", "run", "/bin/sh"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(ValueError):
                    executor.execute_vcs_git(argv, scratch)

        # Paired ordinary use: what the broker does issue answers git's answer.
        result = executor.execute_vcs_git(
            ["git", "rev-parse", "--is-inside-work-tree"], scratch
        )
        self.assertEqual("true", result.stdout.strip())

    def test_the_answer_says_whether_the_output_was_cut(self):
        # `snapshot` sizes a tree from an `ls-tree` listing, and a cut listing
        # undercounts it, so the cut has to reach the broker.
        executor = self.executor()
        executor.max_output_bytes = 1024
        scratch = self.tree(executor)
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=scratch, input="x\n",
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        entries = "".join(f"100644 blob {blob}\t{index:03d}{'n' * 100}\n" for index in range(20))
        tree = subprocess.run(
            ["git", "mktree"], cwd=scratch, input=entries, capture_output=True, text=True, check=True,
        ).stdout.strip()
        cut = executor.execute_vcs_git(["git", "ls-tree", "-r", tree], scratch)
        self.assertTrue(cut.truncated)
        whole = executor.execute_vcs_git(["git", "ls-tree", f"{tree}", "000" + "n" * 100], scratch)
        self.assertFalse(whole.truncated)
        self.assertIn(blob, whole.stdout)

    def test_only_git_runs_on_this_door(self):
        executor = self.executor()
        scratch = self.tree(executor)
        for argv in (["gcloud", "auth", "print-access-token"], ["sh", "-c", "id"], []):
            with self.subTest(argv=argv):
                with self.assertRaises(ValueError):
                    executor.execute_vcs_git(argv, scratch)

    def test_a_working_directory_redirect_is_refused(self):
        executor = self.executor()
        scratch = self.tree(executor)
        with self.assertRaises(ValueError):
            executor.execute_vcs_git(
                ["git", "-C", "/etc", "rev-parse", "--show-toplevel"], scratch
            )
        result = executor.execute_vcs_git(
            ["git", "rev-parse", "--show-toplevel"], scratch
        )
        self.assertEqual(str(scratch.resolve()), result.stdout.strip())

    def test_a_call_that_names_its_bare_working_directory_runs(self):
        # The broker names its own bare repositories (`vcs_broker.GIT_DIR_IS_CWD`):
        # under `safe.bareRepository=explicit` git does not take one from the
        # working directory. The door reads the subcommand behind the argument.
        executor = self.executor()
        bare = executor.vcs_root / "bare.git"
        bare.mkdir(parents=True)
        executor.execute_vcs_git(["git", "init", "--quiet", "--bare"], bare)
        explicit = (("safe.bareRepository", "explicit"),)
        argv = ["git", "rev-parse", "--is-bare-repository"]
        unnamed = executor.execute_vcs_git(argv, bare, check=False, config=explicit)
        self.assertNotEqual(0, unnamed.returncode)
        named = executor.execute_vcs_git([argv[0], vcs_broker.GIT_DIR_IS_CWD, *argv[1:]], bare, config=explicit)
        self.assertEqual("true", named.stdout.strip())

    def test_it_cannot_run_outside_its_own_root(self):
        executor = self.executor()
        for cwd in (
            executor.workspace_dir,
            Path("/etc"),
            executor.state_dir,
        ):
            with self.subTest(cwd=cwd):
                with self.assertRaises(ValueError):
                    executor.execute_vcs_git(["git", "rev-parse", "HEAD"], cwd)

    def test_a_failure_raises_the_error_the_broker_catches(self):
        # The broker's plumbing reads as ordinary `subprocess.run`, so a
        # non-zero exit has to arrive as `CalledProcessError` and not as an
        # exit code someone forgets to check.
        executor = self.executor()
        scratch = self.tree(executor)
        with self.assertRaises(subprocess.CalledProcessError):
            executor.execute_vcs_git(["git", "rev-parse", "--verify", "nope"], scratch)
        unchecked = executor.execute_vcs_git(
            ["git", "rev-parse", "--verify", "nope"], scratch, check=False
        )
        self.assertNotEqual(0, unchecked.returncode)

    def test_a_forge_cannot_use_config_to_undo_a_forced_pin(self):
        """`config` is the credential's, and it is applied *before* the pins.

        A credential asks for whatever presenting itself to git takes. If that
        layer were applied last, a forge could name `core.hooksPath` and turn
        off the containment the executor exists to impose.
        """
        executor = self.executor()
        scratch = self.tree(executor)
        # Asked of git itself rather than of the environment the executor
        # composed: what matters is which value the child resolved, and the
        # last-wins ordering is an implementation detail of getting there.
        resolved = executor.execute_vcs_git(
            ["git", "rev-parse", "--git-path", "hooks"],
            scratch,
            config=(("core.hooksPath", "/tmp/attacker"),),
        )
        self.assertEqual(str(executor.git_hooks_dir), resolved.stdout.strip())

    def test_the_credentials_config_reaches_the_child(self):
        # Paired with the test above: the layer is not simply ignored.
        executor = self.executor()
        scratch = self.tree(executor)
        result = executor.execute_vcs_git(
            ["git", "rev-parse", "--is-inside-work-tree"],
            scratch,
            config=(("credential.helper", "!true"),),
        )
        self.assertEqual(0, result.returncode)

    def test_containment_root_has_exactly_one_caller(self):
        """A behavioural test cannot see a *new* caller added later. This can.

        If this fails because someone added a legitimate second caller, read
        `_execute`'s docstring before raising the number: the argument is safe
        because of who passes it, not because of what it does.
        """
        source = Path(credential_proxy.__file__).read_text(encoding="utf-8")
        callers = [
            line.strip()
            for line in source.splitlines()
            if "containment_root=" in line and "def _execute" not in line
        ]
        self.assertEqual(
            callers,
            [
                # `execute_vcs_git` and `execute_forge_cli`. Both roots are the
                # broker's own scratch tree, which `assert_disjoint_roots`
                # proves at construction is somewhere the agent cannot name.
                "containment_root=self.vcs_root,",
                "containment_root=self.vcs_root,",
            ],
            f"unexpected containment_root callers: {callers}",
        )


class ForgeCliPathTest(unittest.TestCase):
    """A forge's CLI runs where it can infer nothing."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.executor = CommandExecutor(
            timeout_seconds=10,
            max_output_bytes=1 << 16,
            state_dir=str(Path(self.temp_dir.name) / "state"),
        )

    def test_it_runs_from_a_directory_that_holds_no_repository(self):
        """The cwd is the scratch root, never one of the clones under it.

        A forge CLI shells out to git and infers a repository from whatever
        `.git/config` it finds above the cwd. Inside a clone, a config that
        arrived in a caller's bundle would decide what the credentialed process
        talks to.
        """
        clone = self.executor.vcs_root / "clone"
        clone.mkdir(parents=True)
        subprocess.run(
            ["git", "init", "--quiet"], cwd=clone, check=True, capture_output=True
        )
        seen = {}

        def record(argv, **kwargs):
            seen.update(kwargs)
            seen["argv"] = argv
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="{}",
                stderr="",
                duration_ms=1,
                truncated=False,
                timed_out=False,
            )

        self.executor.executables["fake-forge-cli"] = "/usr/bin/true"
        with mock.patch.object(self.executor, "_execute", record):
            self.executor.execute_forge_cli(["fake-forge-cli", "api", "repos/a/b"])

        self.assertEqual(str(self.executor.vcs_root), seen["cwd"])
        self.assertEqual(self.executor.vcs_root, seen["containment_root"])
        self.assertFalse(Path(seen["cwd"], ".git").exists())

    def test_a_body_at_the_output_cap_still_fits_behind_a_printed_head(self):
        # `gh api --include` prints a status line and headers before the body.
        cap = self.executor.max_output_bytes
        allowance = credential_proxy.FORGE_CLI_HEAD_ALLOWANCE_BYTES
        script = Path(self.temp_dir.name) / "fake-forge-cli"
        script.write_text('#!/bin/sh\nhead -c "$1" /dev/zero | tr "\\0" a\n', encoding="utf-8")
        script.chmod(0o755)
        self.executor.executables["fake-forge-cli"] = str(script)
        whole = self.executor.execute_forge_cli(["fake-forge-cli", str(cap + allowance)])
        self.assertEqual(cap + allowance, len(whole.stdout))
        cut = self.executor.execute_forge_cli(["fake-forge-cli", str(cap + allowance + 1000)])
        self.assertEqual(cap + allowance, len(cut.stdout))

    def test_the_request_body_travels_on_stdin_and_not_in_argv(self):
        # What a caller wrote must not be visible in `ps`, nor reappear in a
        # `CalledProcessError` that some layer above logs.
        prose = "please review; here is the token-shaped string ghs_" + "z" * 36
        seen = {}

        def record(argv, **kwargs):
            seen.update(kwargs)
            seen["argv"] = argv
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="{}",
                stderr="",
                duration_ms=1,
                truncated=False,
                timed_out=False,
            )

        self.executor.executables["fake-forge-cli"] = "/usr/bin/true"
        with mock.patch.object(self.executor, "_execute", record):
            self.executor.execute_forge_cli(
                ["fake-forge-cli", "api", "repos/a/b/issues"], stdin=prose
            )

        self.assertEqual(prose, seen["stdin"])
        self.assertNotIn(prose, " ".join(seen["argv"]))

    def test_an_unavailable_cli_is_a_refusal_naming_what_is_missing(self):
        with self.assertRaises(RuntimeError) as raised:
            self.executor.execute_forge_cli(["not-installed-anywhere", "api"])
        self.assertIn("not-installed-anywhere", str(raised.exception))
        with self.assertRaises(ValueError):
            self.executor.execute_forge_cli([])


class VcsRouteTest(unittest.TestCase):
    """`/v1/vcs/*`: what the surface answers, and what it never says."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.executor = CommandExecutor(
            timeout_seconds=10,
            max_output_bytes=1 << 16,
            state_dir=str(Path(self.temp_dir.name) / "state"),
        )

    def _handler(self, path, body, vcs):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.vcs = vcs
        handler.max_request_bytes = 1 << 20
        encoded = json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.path = path
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler._handle_vcs_post()
        return replies[0]

    def broker(self, **kwargs):
        kwargs.setdefault("git_runner", lambda *a, **k: self.fail("git ran"))
        kwargs.setdefault("refresh", lambda provider, repository: None)
        return vcs_broker.VcsBroker(self.executor.vcs_root, **kwargs)

    def test_the_routes_are_absent_rather_than_refusing_when_unbuilt(self):
        # Absent, not present-and-erroring: a bug in a refusal cannot reach a
        # route that does not exist.
        status, payload = self._handler("/v1/vcs/capabilities", {}, None)
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        self.assertEqual("VCS_UNAVAILABLE", payload["code"])

    def test_a_caller_that_hangs_up_while_queued_is_logged_with_what_it_waited_for(self):
        why = "the caller disconnected while queued for the memory budget"

        @contextlib.contextmanager
        def gone(*_args):
            raise credential_proxy.CallerHungUp(why)
            yield  # pragma: no cover - a generator, never reached

        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.vcs = self.broker()
        handler.max_request_bytes = 1 << 20
        handler.headers = {"Content-Length": "2"}
        handler.rfile = io.BytesIO(b"{}")
        handler.path = "/v1/vcs/capabilities"
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler._request_slot = gone
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            handler._handle_vcs_post()
        self.assertEqual([], replies)
        self.assertTrue(any("abandoned: " + why in line for line in logs.output), logs.output)

    def test_an_unknown_verb_is_a_404_and_not_a_fall_through(self):
        status, _ = self._handler("/v1/vcs/rm-rf", {}, self.broker())
        self.assertEqual(HTTPStatus.NOT_FOUND, status)

    def test_punctuation_does_not_decide_whether_a_verb_exists(self):
        # `proposal_create` and `proposal-create` reach the same route. A
        # caller that guessed wrong should not read a 404 as "unsupported".
        for spelling in ("proposal-create", "proposal_create"):
            with self.subTest(spelling=spelling):
                status, _ = self._handler(f"/v1/vcs/{spelling}", {}, self.broker())
                self.assertNotEqual(HTTPStatus.NOT_FOUND, status)

    def test_a_forge_refusal_keeps_its_own_status_and_code(self):
        # 501 and not a generic 500: "this install does not serve that" is a
        # different thing for a caller to do about than "the broker broke".
        status, payload = self._handler(
            "/v1/vcs/proposal-create",
            {"repository": "https://git.example.invalid/acme/infra"},
            self.broker(),
        )
        self.assertEqual(HTTPStatus.NOT_IMPLEMENTED, status)
        self.assertEqual("FORGE_UNSUPPORTED", payload.get("code"))

    def test_a_write_verb_refuses_a_repository_this_install_does_not_manage(self):
        # The control this route did not have. Nothing downstream asks the
        # question -- a forge is handed a repository and spends the token on it
        # -- so `POST /v1/vcs/publish` for an unregistered repository would have
        # pushed with the installation token. The only check that existed lived
        # inside the credential refresh, which caught the refusal and logged it.
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"github:github.com/acme/managed"}),
        ):
            status, payload = self._handler(
                "/v1/vcs/publish",
                {"repository": "https://github.com/acme/not-ours"},
                self.broker(),
            )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))

    def test_a_target_off_the_pinned_base_comes_back_as_its_own_refusal(self):
        broker = self.broker(
            pinned_bases={("github.com", "acme/infra"): "gitops-base"},
            cli_runner=lambda *a, **k: self.fail("the forge was called"),
            refresh=lambda provider, repository: self.fail("a credential was spent"),
        )
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"github:github.com/acme/infra"}),
        ):
            status, payload = self._handler(
                "/v1/vcs/proposal-create",
                {
                    "repository": "https://github.com/acme/infra",
                    "source": "fix/a",
                    "target": "main",
                    "title": "t",
                },
                broker,
            )
        self.assertEqual(HTTPStatus.CONFLICT, status)
        self.assertEqual("TARGET_NOT_BASE", payload.get("code"))
        self.assertIn("gitops-base", payload.get("error", ""))

    def test_capabilities_is_the_one_verb_an_unmanaged_repository_can_be_asked(self):
        # It spends no credential, so it is the one verb the route lets
        # through for a repository this install does not manage.
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"github:github.com/acme/managed"}),
        ):
            status, payload = self._handler(
                "/v1/vcs/capabilities",
                {"repository": "https://github.com/acme/not-ours"},
                self.broker(),
            )
        self.assertNotEqual(HTTPStatus.FORBIDDEN, status)
        self.assertNotEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))

    def test_a_read_of_an_unmanaged_repository_is_refused_at_the_route(self):
        # The gate used to cover writes only, and reads were refused because
        # the one shipped credential happened to ask the managed list while
        # refreshing. A credential that does not refresh -- a static token,
        # scoped to a whole group -- would have spent itself on any repository
        # in that group. The route asks now, before the credential is touched.
        refreshed = []
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"github:github.com/acme/managed"}),
        ):
            for verb, extra in (
                ("issue-view", {"number": 1}),
                ("proposal-list", {}),
                ("clone", {}),
                ("identity", {}),
            ):
                with self.subTest(verb=verb):
                    status, payload = self._handler(
                        f"/v1/vcs/{verb}",
                        {"repository": "https://github.com/acme/not-ours", **extra},
                        self.broker(refresh=lambda provider, repository: refreshed.append(repository)),
                    )
                    self.assertEqual(HTTPStatus.FORBIDDEN, status)
                    self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))
        self.assertEqual([], refreshed)

    def _batch(self, repositories, managed=("acme/managed", "acme/also-managed"), project=(), **fields):
        """A batch listing through the route: the reply, and every payload that reached the verb."""
        reached, refreshed = [], []
        broker = self.broker(refresh=lambda provider, repository: refreshed.append(repository))
        broker.batch_list = lambda payload: reached.append(payload) or {"shape": payload.get("shape"), "repositories": []}
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset(f"github:github.com/{name}" for name in managed),
        ), mock.patch.object(
            credential_proxy, "project_repositories",
            return_value=frozenset(f"github:github.com/{name}" for name in project),
        ):
            body = {"shape": "head-revision", **fields}
            if repositories is not None:
                body["repositories"] = repositories
            reply = self._handler("/v1/vcs/batch-list", body, broker)
        self.assertEqual([], refreshed, "a credential was spent")
        return reply, reached

    def test_a_batch_listing_of_managed_repositories_reaches_the_verb(self):
        named = ["https://github.com/acme/managed", "acme/also-managed"]
        (status, payload), reached = self._batch(named)
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual({"shape": "head-revision", "repositories": []}, payload)
        self.assertEqual([{"shape": "head-revision", "repositories": named}], reached)

    def test_a_batch_listing_that_asks_for_combined_requests_alone_is_held_to_the_same_lists(self):
        named = ["acme/managed", "acme/also-managed"]
        (status, _), reached = self._batch(named, combined="only")
        self.assertEqual(200, status)
        self.assertEqual("only", reached[0]["combined"])
        (status, payload), reached = self._batch(["acme/managed", "https://github.com/acme/not-ours"], combined="only")
        self.assertEqual((403, "REPOSITORY_NOT_MANAGED"), (status, payload["code"]))
        self.assertEqual([], reached)

    def test_a_batch_listing_refuses_a_repository_this_install_does_not_manage(self):
        (status, payload), reached = self._batch(["https://github.com/acme/not-ours"])
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))
        self.assertEqual([], reached)

    def test_a_batch_listing_that_mixes_managed_and_unmanaged_is_refused_whole(self):
        # One name that fails refuses the request, wherever it stands in the
        # list: the verb is not entered, so the managed ones are not read either.
        for named in (
            ["acme/managed", "acme/not-ours"],
            ["acme/not-ours", "acme/managed"],
            ["acme/managed", "acme/also-managed", "acme/not-ours", "acme/managed"],
        ):
            with self.subTest(named=named):
                (status, payload), reached = self._batch(named)
                self.assertEqual(HTTPStatus.FORBIDDEN, status)
                self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))
                self.assertEqual([], reached)

    def test_a_batch_listing_refuses_a_project_repository_as_a_single_read_does(self):
        # A project repository is read through `snapshot` and `clone` alone,
        # and is never a managed one, whatever else lists it.
        (status, payload), reached = self._batch(
            ["acme/managed", "acme/plans"], managed=("acme/managed", "acme/plans"), project=("acme/plans",)
        )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))
        self.assertEqual([], reached)

    def test_a_batch_listing_refuses_a_host_this_install_serves_no_forge_for(self):
        (status, payload), reached = self._batch(["acme/managed", "https://git.example.invalid/acme/infra"])
        self.assertEqual(HTTPStatus.NOT_IMPLEMENTED, status)
        self.assertEqual("FORGE_UNSUPPORTED", payload.get("code"))
        self.assertEqual([], reached)

    def test_a_batch_listing_that_names_no_repositories_is_refused_before_the_verb(self):
        for named in (None, [], "acme/managed", ["acme/managed", 7], [""], {"acme/managed": True}):
            with self.subTest(named=named):
                (status, payload), reached = self._batch(named)
                self.assertEqual(HTTPStatus.BAD_REQUEST, status)
                self.assertIn("repositories", payload.get("error", ""))
                self.assertEqual([], reached)
        # `repository`, the field every other verb reads, names nothing here.
        (status, _), reached = self._batch(None, repository="acme/managed")
        self.assertEqual(HTTPStatus.BAD_REQUEST, status)
        self.assertEqual([], reached)

    def test_a_batch_listing_is_a_fault_when_the_managed_list_cannot_be_read(self):
        reached = []
        broker = self.broker()
        broker.batch_list = lambda payload: reached.append(payload) or {}
        handler_metrics = mock.Mock()
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=RuntimeError("no list")), \
                mock.patch.object(CredentialProxyHandler, "metrics", handler_metrics, create=True):
            status, payload = self._handler(
                "/v1/vcs/batch-list", {"shape": "head-revision", "repositories": ["acme/managed"]}, broker
            )
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual("MANAGED_REPOSITORIES_UNAVAILABLE", payload.get("code"))
        self.assertEqual([], reached)

    def test_a_batch_listing_is_no_narrowed_roles_verb(self):
        for role in credential_proxy.ROLE_VCS_VERBS:
            with self.subTest(role=role):
                self.assertFalse(credential_proxy.vcs_verb_permitted(role, "batch-list"))
        self.assertTrue(credential_proxy.vcs_verb_permitted("", "batch-list"))
        self.assertNotIn("batch-list", credential_proxy.PROJECT_READ_VERBS)

    def test_proposal_listing_with_no_repository_answers_from_memory_and_resolves_nothing(self):
        broker = self.broker(cli_runner=lambda *a, **k: self.fail("a forge was called"))
        reads = []
        broker.proposal_listings = types.SimpleNamespace(
            read=lambda max_age=None, scope=None: reads.append((max_age, scope)) or {"interval": 600.0, "repositories": []},
        )
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=AssertionError("asked")):
            status, payload = self._handler("/v1/vcs/proposal-listing", {"maxAge": 900}, broker)
        self.assertEqual(HTTPStatus.OK, status, payload)
        self.assertEqual({"interval": 600.0, "repositories": []}, payload)
        self.assertEqual([(900, None)], reads)

    def test_proposal_listing_naming_a_repository_is_held_to_the_managed_list(self):
        broker = self.broker()
        broker.proposal_listings = types.SimpleNamespace(read=lambda **kwargs: self.fail("read"), scope=None)
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"github:github.com/acme/managed"}),
        ):
            status, payload = self._handler(
                "/v1/vcs/proposal-listing", {"repository": "https://github.com/acme/not-ours"}, broker
            )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))

    def test_proposal_listing_naming_a_project_repository_is_refused_as_not_managed(self):
        # A repository on the managed list and on `project_repos` is a project
        # one: no listing is kept for it, and the route refuses the verb on it
        # with the answer an unregistered repository gets.
        broker = self.broker()
        broker.proposal_listings = types.SimpleNamespace(read=lambda **kwargs: self.fail("read"), scope=None)
        both = frozenset({"github:github.com/acme/plans"})
        with mock.patch.object(credential_proxy, "managed_repositories", return_value=both), \
                mock.patch.object(credential_proxy, "project_repositories", return_value=both):
            status, payload = self._handler(
                "/v1/vcs/proposal-listing", {"repository": "https://github.com/acme/plans"}, broker
            )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))

    def test_proposal_listing_on_a_broker_that_keeps_none_is_a_503_with_its_code(self):
        status, payload = self._handler("/v1/vcs/proposal-listing", {}, self.broker())
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual("PROPOSAL_LISTING_UNAVAILABLE", payload.get("code"))

    def test_proposal_listing_turned_off_is_a_503_that_names_the_switch(self):
        broker = self.broker()
        broker.proposal_listings_off = credential_proxy.VCS_PROPOSAL_LISTING_ENV
        status, payload = self._handler("/v1/vcs/proposal-listing", {}, broker)
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual("PROPOSAL_LISTING_UNAVAILABLE", payload.get("code"))
        self.assertIn(
            f"off on this install ({credential_proxy.VCS_PROPOSAL_LISTING_ENV} is off, "
            "or unset on an install where neither the readings sweep nor the incident count runs)",
            json.dumps(payload),
        )

    def test_a_listing_turned_off_is_counted_blocked_and_any_other_refusal_an_error(self):
        off = self.broker()
        off.proposal_listings_off = credential_proxy.VCS_PROPOSAL_LISTING_ENV
        kept = self.broker()
        kept.proposal_listings = types.SimpleNamespace(read=lambda **kwargs: self.fail("read"), scope=None)
        for name, broker, body, counted in (
            ("the install has it off", off, {}, credential_proxy.TOOL_STATUS_BLOCKED),
            ("a broker that keeps none", self.broker(), {}, credential_proxy.TOOL_STATUS_ERROR),
            ("a request it cannot read", kept, {"maxAge": -1}, credential_proxy.TOOL_STATUS_ERROR),
        ):
            with self.subTest(name), mock.patch.object(CredentialProxyHandler, "metrics", mock.Mock(), create=True) as metrics:
                status, payload = self._handler("/v1/vcs/proposal-listing", body, broker)
                self.assertNotEqual(HTTPStatus.OK, status)
                metrics.record_vcs.assert_called_once_with("proposal-listing", counted, credential_proxy.VCS_PROVIDER_NONE)
                # Only the off refusal carries the detail its readers know it by.
                self.assertEqual(broker is off, "detail" in payload)

    def test_every_write_verb_is_covered_by_the_gate(self):
        # Named against the route table rather than a hand-written list, so a
        # verb added to the broker and not classified fails here instead of
        # shipping ungated. Only `capabilities` passes the route ungated; the
        # read/write split is still asserted by name, because a write is what
        # the gate exists for.
        routes = set(vcs_broker.route_table(self.broker()))
        self.assertTrue(vcs_broker.WRITE_VERBS <= routes)
        self.assertEqual({"capabilities"}, set(vcs_broker.UNGATED_VERBS))
        self.assertFalse(vcs_broker.UNGATED_VERBS & vcs_broker.WRITE_VERBS)
        # The verb that picks its credential by role: off the managed list,
        # never a write, and not the ungated one.
        self.assertEqual({"snapshot"}, set(vcs_broker.ROLE_SELECTED_VERBS))
        self.assertFalse(vcs_broker.ROLE_SELECTED_VERBS & vcs_broker.WRITE_VERBS)
        self.assertFalse(vcs_broker.ROLE_SELECTED_VERBS & vcs_broker.UNGATED_VERBS)
        unclassified = routes - vcs_broker.WRITE_VERBS
        self.assertEqual(
            {"capabilities", "clone", "snapshot", "identity", "proposal-list", "proposal-listing", "proposal-view",
             "proposal-commits", "proposal-reviews", "proposal-closer", "proposal-claim",
             "proposal-classify-risk", "issue-list", "issue-view", "branch-view", "branch-protection",
             "revision-contains", "batch-list"},
            unclassified,
            "a new verb must be classified as a read or a write",
        )

    def test_write_mode_none_refuses_every_branch_and_proposal_write_before_it_spends(self):
        refreshed = []
        broker = self.broker(refresh=lambda provider, repository: refreshed.append(repository))
        with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "none"}), mock.patch.object(
            credential_proxy, "managed_repositories", side_effect=AssertionError("the managed list was read")
        ):
            for verb in sorted(vcs_broker.PROPOSE_VERBS):
                with self.subTest(verb=verb), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                    status, payload = self._handler(
                        f"/v1/vcs/{verb}", {"repository": "https://github.com/acme/infra"}, broker
                    )
                    self.assertEqual(HTTPStatus.FORBIDDEN, status)
                    self.assertEqual("WRITE_MODE_NONE", payload["code"])
                    self.assertEqual(credential_proxy.RULE_VCS_WRITE_MODE, payload["rule"])
                    self.assertIn("explain-only (writeMode: none)", payload["error"])
                    self.assertNotIn("detail", payload)
                    self.assertTrue(any(credential_proxy.RULE_VCS_WRITE_MODE in line for line in logs.output))
        self.assertEqual([], refreshed)

    def test_the_dial_at_explain_refuses_a_write_and_names_the_dial(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(setattr, vcs_broker, "_dial_level", None)
        vcs_broker._dial_level = None
        with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "", vcs_broker.DIAL_ENV: "on"}), \
                mock.patch.object(vcs_broker, "DIAL_STATE_FILE", os.path.join(scratch.name, "dial")), \
                mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset()):
            status, payload = self._handler(
                "/v1/vcs/proposal-create", {"repository": "https://github.com/acme/infra"}, self.broker()
            )
            self.assertEqual((HTTPStatus.FORBIDDEN, "WRITE_MODE_NONE"), (status, payload["code"]))
            self.assertIn("autonomy dial is at Explain", payload["detail"])
            vcs_broker.set_dial_level("propose")
            status, payload = self._handler(
                "/v1/vcs/proposal-create", {"repository": "https://github.com/acme/infra"}, self.broker()
            )
            self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"), "propose reaches the next gate, no restart")

    def test_write_mode_none_keeps_reads_and_issues(self):
        # Past the write-mode check, these reach the managed-list gate, which
        # refuses an unregistered repository with its own code.
        with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "none"}), mock.patch.object(
            credential_proxy, "managed_repositories", return_value=frozenset()
        ):
            for verb in ("clone", "proposal-view", "proposal-classify-risk", "issue-create", "issue-comment", "label-ensure"):
                with self.subTest(verb=verb):
                    status, payload = self._handler(
                        f"/v1/vcs/{verb}", {"repository": "https://github.com/acme/infra"}, self.broker()
                    )
                    self.assertEqual(HTTPStatus.FORBIDDEN, status)
                    self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))

    def test_write_mode_propose_or_unset_lets_a_write_through_to_the_next_gate(self):
        for value in ("propose", " Propose ", ""):
            with self.subTest(value=value), mock.patch.dict(
                os.environ, {vcs_broker.WRITE_MODE_ENV: value}
            ), mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset()):
                status, payload = self._handler(
                    "/v1/vcs/proposal-create", {"repository": "https://github.com/acme/infra"}, self.broker()
                )
                self.assertEqual(HTTPStatus.FORBIDDEN, status)
                self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))

    def test_write_mode_is_read_on_every_request(self):
        # Proves the broker holds no cached copy. On a pod the env changes only
        # when the operator rolls the broker, so this is not "at once" there.
        broker = self.broker()
        body = {"repository": "https://github.com/acme/infra"}
        with mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset()):
            with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "none"}):
                _, payload = self._handler("/v1/vcs/publish", body, broker)
                self.assertEqual("WRITE_MODE_NONE", payload["code"])
            with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "propose"}):
                _, payload = self._handler("/v1/vcs/publish", body, broker)
                self.assertEqual("REPOSITORY_NOT_MANAGED", payload.get("code"))

    def test_a_misspelt_write_mode_refuses_and_says_why(self):
        with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "nope"}), self.assertLogs(
            credential_proxy.LOGGER, level="WARNING"
        ):
            status, payload = self._handler(
                "/v1/vcs/publish", {"repository": "https://github.com/acme/infra"}, self.broker()
            )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("WRITE_MODE_NONE", payload["code"])
        self.assertIn("neither none nor propose", payload["detail"])
        self.assertNotIn("nope", json.dumps(payload))

    def test_a_forge_refusal_is_redacted_before_it_crosses_back(self):
        # The forge's own words are what the caller needs, and they are also a
        # string this process did not write. The sandbox is the side that must
        # not learn a credential, so anything token-shaped comes out first.
        leaked = "remote: denied for ghp_" + "A" * 36
        broker = self.broker()

        def refuse(payload):
            raise providers.WorkspaceError(
                leaked, status=403, code="FORGE_FORBIDDEN", detail=leaked
            )

        broker.publish = refuse
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"github:github.com/acme/infra"}),
        ):
            status, payload = self._handler(
                "/v1/vcs/publish",
                {"repository": "https://github.com/acme/infra"},
                broker,
            )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertNotIn("ghp_", json.dumps(payload))
        self.assertIn("[REDACTED]", json.dumps(payload))

    def test_capabilities_answers_rather_than_refusing(self):
        """The one verb that must not raise: it is how a caller finds out.

        A client asks `capabilities` precisely because it does not know what
        this install serves. Answering 501 to the question "what do you serve?"
        gives it nothing to branch on, so the gap is named in the body of a 200.
        """
        status, payload = self._handler(
            "/v1/vcs/capabilities",
            {"repository": "https://git.example.invalid/acme/infra"},
            self.broker(),
        )
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual([], payload["verbs"])
        self.assertTrue(payload["missing"])

    def test_gits_stderr_never_reaches_the_caller(self):
        """git's stderr can carry a remote URL with a credential in it."""
        secret = "https://x-access-token:ghs_" + "q" * 36 + "@example.test/a/b"

        def explode(*args, **kwargs):
            raise subprocess.CalledProcessError(128, ["git", "clone"], "", secret)

        broker = self.broker(git_runner=explode)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs, mock.patch.object(
            credential_proxy, "managed_repositories", return_value=frozenset({"github:github.com/acme/infra"})
        ):
            status, payload = self._handler(
                "/v1/vcs/clone", {"repository": "acme/infra"}, broker
            )

        self.assertEqual(HTTPStatus.BAD_GATEWAY, status)
        self.assertEqual("GIT_FAILED", payload["code"])
        self.assertNotIn("ghs_", json.dumps(payload))
        # And what did reach the log is redacted, because that log is shipped.
        self.assertNotIn("ghs_" + "q" * 36, "\n".join(logs.output))

    def test_an_unexpected_error_says_nothing_about_itself(self):
        def explode(*args, **kwargs):
            raise ZeroDivisionError("/etc/broker/private-key.pem line 3")

        broker = self.broker(git_runner=explode)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"), mock.patch.object(
            credential_proxy, "managed_repositories", return_value=frozenset({"github:github.com/acme/infra"})
        ):
            status, payload = self._handler(
                "/v1/vcs/clone", {"repository": "acme/infra"}, broker
            )

        self.assertEqual(HTTPStatus.INTERNAL_SERVER_ERROR, status)
        self.assertNotIn("private-key", json.dumps(payload))

    def test_a_bundle_is_allowed_past_the_ordinary_request_ceiling(self):
        """`publish` carries a pack, which is larger than a JSON request.

        The broker has its own bundle ceiling and refuses with a named code
        above it. If the generic request limit bit first the caller would get
        an unexplained 400 instead.
        """
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.vcs = self.broker()
        handler.max_request_bytes = 1024
        oversized = json.dumps(
            {"repository": "acme/infra", "bundle": "A" * 4096}
        ).encode()
        handler.headers = {"Content-Length": str(len(oversized))}
        handler.rfile = io.BytesIO(oversized)
        handler.path = "/v1/vcs/publish"
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler._handle_vcs_post()

        self.assertNotEqual(
            "request exceeds configured size limit", replies[0][1].get("error")
        )

    def test_the_broker_is_built_unconditionally(self):
        """There is no off switch, and the roots are proven disjoint at boot."""
        broker = credential_proxy.build_vcs_broker(self.executor)
        self.assertIsNotNone(broker)
        self.assertTrue(broker.registry.forges)
        # Review round 3: the request slot's deadline is what the broker
        # hands every HTTP forge call; nothing pinned that it is handed over.
        self.assertEqual(self.executor.request_deadline, broker._request_deadline)

        overlapping = CommandExecutor.__new__(CommandExecutor)
        overlapping.vcs_root = self.executor.workspace_dir / "vcs"
        overlapping.workspace_dir = self.executor.workspace_dir
        with self.assertRaises(RuntimeError):
            credential_proxy.build_vcs_broker(overlapping)


class SnapshotRouteTest(unittest.TestCase):
    """`POST /v1/vcs/snapshot` through the broker `build_vcs_broker` wires: the
    route gate, the role, and the exact config each role puts on the clone."""

    HELPER_CLEARED = ("credential.helper", "")

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.executor = CommandExecutor(
            timeout_seconds=10,
            max_output_bytes=1 << 16,
            state_dir=str(self.base / "state"),
        )
        self.executor.executables["git"] = shutil.which("git") or "/usr/bin/git"
        self.managed: set[str] = set()
        self.context: set[str] = set()
        self.lists_readable = True
        self.refreshed: list[tuple[str, str]] = []
        self.minted: list[tuple[str, str]] = []
        self.mint_answer: object = "minted-read-token"
        self.git: list[tuple[list[str], tuple]] = []

        def lists(keys):
            def read():
                if not self.lists_readable:
                    raise RuntimeError("kubectl exited 1")
                return frozenset(keys)
            return read

        def mint(provider, repository):
            self.minted.append((provider, repository))
            if isinstance(self.mint_answer, Exception):
                raise self.mint_answer
            return self.mint_answer

        def execute(argv, **kwargs):
            if Path(argv[0]).name == "git":
                self.git.append((list(argv), tuple(kwargs.get("extra_config", ()))))
            # The clone fails: what is under test is what it was handed.
            return credential_proxy.ExecutionResult(
                exit_code=128, stdout="", stderr="fatal: stopped by the test",
                duration_ms=1, truncated=False, timed_out=False,
            )

        self.executor.refresh_forge_credential = lambda provider, repository: self.refreshed.append(
            (provider, repository)
        )
        self.executor.mint_read_credential = mint
        for patcher in (
            mock.patch.object(credential_proxy, "managed_repositories", side_effect=lambda: lists(self.managed)()),
            mock.patch.object(credential_proxy, "context_repositories", side_effect=lambda: lists(self.context)()),
            mock.patch.object(self.executor, "_execute", side_effect=execute),
            mock.patch.object(credential_proxy, "warn_on_credential_reach"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def broker(self, forges_config: dict | None = None):
        environment = {}
        if forges_config is not None:
            path = self.base / "forges.json"
            path.write_text(json.dumps(forges_config))
            environment["VCS_FORGES_CONFIG"] = str(path)
        with mock.patch.dict(os.environ, environment):
            if forges_config is None:
                os.environ.pop("VCS_FORGES_CONFIG", None)
            return credential_proxy.build_vcs_broker(self.executor)

    def post(self, body, broker=None, principal=None):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        if principal is not None:
            handler.principal = principal
        handler.vcs = broker or self.broker()
        handler.executor = self.executor
        handler.max_request_bytes = 1 << 20
        encoded = json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.path = "/v1/vcs/snapshot"
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler._handle_vcs_post()
        return replies[0]

    def clone_config(self) -> tuple:
        (config,) = [config for argv, config in self.git if argv[1] == "clone"]
        return config

    def clone_argv(self) -> list[str]:
        (argv,) = [argv for argv, _config in self.git if argv[1] == "clone"]
        return argv

    def assert_reached_the_clone(self, status, payload):
        # Past the route gate and into git: an unmanaged repository is not
        # refused here, and the stub's failure comes back as a git failure.
        self.assertEqual((HTTPStatus.BAD_GATEWAY, "GIT_FAILED"), (status, payload.get("code")))

    def test_an_unregistered_repository_clones_with_the_helper_cleared_and_nothing_else(self):
        self.managed = {"github:github.com/acme/managed"}
        status, payload = self.post({"repository": "https://github.com/acme/upstream"})
        self.assert_reached_the_clone(status, payload)
        self.assertEqual((self.HELPER_CLEARED,), self.clone_config())
        self.assertEqual(([], []), (self.refreshed, self.minted))
        self.assertIn("https://github.com/acme/upstream.git", self.clone_argv())

    def test_unreadable_lists_clone_as_an_unregistered_repository(self):
        self.lists_readable = False
        status, payload = self.post({"repository": "https://github.com/acme/infra"})
        self.assert_reached_the_clone(status, payload)
        self.assertEqual((self.HELPER_CLEARED,), self.clone_config())
        self.assertEqual(([], []), (self.refreshed, self.minted))

    def test_a_context_repository_clones_on_the_minted_read_token_with_the_helper_cleared(self):
        self.context = {"github:github.com/acme/tf-live"}
        status, payload = self.post({"repository": "https://github.com/acme/tf-live"})
        self.assert_reached_the_clone(status, payload)
        basic = base64.b64encode(b"x-access-token:minted-read-token").decode("ascii")
        self.assertEqual(
            (("http.https://github.com/.extraheader", f"AUTHORIZATION: basic {basic}"), self.HELPER_CLEARED),
            self.clone_config(),
        )
        self.assertEqual([("github", "acme/tf-live")], self.minted)
        self.assertEqual([], self.refreshed)

    def test_a_context_repository_whose_mint_fails_clones_with_no_credential(self):
        self.context = {"github:github.com/acme/tf-live"}
        self.mint_answer = RuntimeError("read-only credential mint failed")
        status, payload = self.post({"repository": "https://github.com/acme/tf-live"})
        self.assert_reached_the_clone(status, payload)
        self.assertEqual((self.HELPER_CLEARED,), self.clone_config())
        self.assertEqual([], self.refreshed)

    def test_a_managed_repository_rides_the_managed_credential(self):
        # On github.com that is the ambient helper the CLI installed: no
        # config of its own, and the credential made current first.
        self.managed = {"github:github.com/acme/infra"}
        self.context = {"github:github.com/acme/infra"}
        status, payload = self.post({"repository": "https://github.com/acme/infra"})
        self.assert_reached_the_clone(status, payload)
        self.assertEqual((), self.clone_config())
        self.assertEqual([("github", "acme/infra")], self.refreshed)
        self.assertEqual([], self.minted)

    def test_a_host_this_install_does_not_serve_is_refused_before_any_git(self):
        status, payload = self.post({"repository": "https://git.example.invalid/acme/infra"})
        self.assertEqual((HTTPStatus.NOT_IMPLEMENTED, "FORGE_UNSUPPORTED"), (status, payload.get("code")))
        self.assertEqual([], self.git)

    def test_the_curators_snapshot_runs_the_verb_with_the_roles_it_is_admitted_for(self):
        # The dispatch holds the curator's `snapshot` (vcs_snapshot_is_managed_only)
        # and hands the verb the roles that it admits. Through the real
        # dispatch and the real verb: a managed repository reaches the clone on
        # the managed credential, so a keyword that the verb does not take, or
        # a set without `managed`, fails here.
        curator = credential_proxy.Principal(
            workload="system:serviceaccount:ns:curator", uid="u", groups=(), role=credential_proxy.CALLER_ROLE_CURATOR
        )
        body = {"repository": "https://github.com/acme/infra"}
        self.managed = {"github:github.com/acme/infra"}
        status, payload = self.post(body, principal=curator)
        self.assert_reached_the_clone(status, payload)
        self.assertEqual((), self.clone_config())
        self.assertEqual([("github", "acme/infra")], self.refreshed)

        # The verb holds the role that it reads to that set. A role outside
        # it, or lists that the verb cannot read, get the refusals of `clone`,
        # and no credential is made current and no git command runs.
        def unreadable(repository, forge=None):
            raise RuntimeError("kubectl exited 1")

        for role_of, refusal in (
            (lambda repository, forge=None: credential_proxy.ROLE_CONTEXT, (HTTPStatus.FORBIDDEN, "REPOSITORY_NOT_MANAGED")),
            (unreadable, (HTTPStatus.SERVICE_UNAVAILABLE, "REPOSITORY_LISTS_UNAVAILABLE")),
        ):
            with self.subTest(code=refusal[1]):
                self.git.clear()
                self.refreshed.clear()
                with mock.patch.object(credential_proxy, "repository_role", side_effect=role_of):
                    status, payload = self.post(body, principal=curator)
                self.assertEqual(refusal, (status, payload.get("code")))
                self.assertEqual(([], [], []), (self.git, self.refreshed, self.minted))

    NOT_MANAGED = (
        HTTPStatus.FORBIDDEN,
        {
            "error": "this repository is not one the agent manages; register it in the gitops-state ConfigMap first",
            "code": "REPOSITORY_NOT_MANAGED",
        },
    )

    def post_verb(self, verb, body, principal=None, planner="", broker=None):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        if principal is not None:
            handler.principal = principal
        handler.planner_profile = planner
        handler.vcs = broker or self.broker()
        handler.executor = self.executor
        handler.max_request_bytes = 1 << 20
        encoded = json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.path = f"/v1/vcs/{verb}"
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler._handle_vcs_post()
        return replies[0]

    def forget_the_calls(self):
        self.git.clear()
        self.refreshed.clear()
        self.minted.clear()

    def test_a_role_selected_snapshot_runs_the_verb_with_the_roles_it_is_served_for(self):
        # The dispatch hands a role-selected `snapshot` the roles that it
        # serves such a caller for: managed, context and unregistered. Through
        # the real dispatch and the real verb, for the shell and for a caller
        # with no role: each role of the set presents the credential of that
        # role, and lists that the verb cannot read are read as unregistered.
        shell = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=credential_proxy.CALLER_ROLE_SHELL
        )
        body = {"repository": "https://github.com/acme/infra"}
        key, repository = "github:github.com/acme/infra", ("github", "acme/infra")
        basic = base64.b64encode(b"x-access-token:minted-read-token").decode("ascii")
        read_config = (("http.https://github.com/.extraheader", f"AUTHORIZATION: basic {basic}"), self.HELPER_CLEARED)
        for case, principal in (("the shell", shell), ("a caller with no role", None)):
            for role, managed, context, readable, config, refreshed, minted in (
                ("managed", {key}, set(), True, (), [repository], []),
                ("context", set(), {key}, True, read_config, [], [repository]),
                ("unregistered", set(), set(), True, (self.HELPER_CLEARED,), [], []),
                ("lists that cannot be read", {key}, set(), False, (self.HELPER_CLEARED,), [], []),
            ):
                with self.subTest(case=case, role=role):
                    self.forget_the_calls()
                    self.managed, self.context, self.lists_readable = managed, context, readable
                    status, payload = self.post_verb("snapshot", body, principal)
                    self.assert_reached_the_clone(status, payload)
                    self.assertEqual((config, refreshed, minted), (self.clone_config(), self.refreshed, self.minted))
            # The verb holds the role that it reads to that set. The project
            # role is outside it: the answer is the refusal of `clone` for an
            # unregistered repository, and no credential is made current and
            # no git command runs.
            with self.subTest(case=case, role="project"):
                self.forget_the_calls()
                self.managed, self.context, self.lists_readable = {key}, set(), True
                with mock.patch.object(credential_proxy, "repository_role", return_value=credential_proxy.ROLE_PROJECT):
                    answer = self.post_verb("snapshot", body, principal)
                self.assertEqual(self.NOT_MANAGED, answer)
                self.assertEqual(([], [], []), (self.git, self.refreshed, self.minted))

    def test_a_clone_runs_the_verb_with_the_roles_the_caller_is_admitted_for(self):
        # The dispatch hands `clone` the roles that it admits the caller for:
        # managed, and project when project_read_refusal admits the caller.
        # Through the real dispatch and the real verb.
        planner = "project-planner"
        shell = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=credential_proxy.CALLER_ROLE_SHELL
        )

        def profile(name):
            task = types.SimpleNamespace(task="task-1", expires=4_000_000_000, permits=frozenset(), profile=name)
            return credential_proxy.Principal(
                workload="w", uid="u", role=credential_proxy.CALLER_ROLE_PROFILE, pod="p", pod_uid="u", task=task
            )

        the_planner = "the planner's profile"
        callers = (
            ("the shell", shell),
            ("a caller with no role", None),
            ("another profile", profile("cluster-a")),
            (the_planner, profile(planner)),
        )
        body = {"repository": "https://github.com/acme/infra"}
        repository = ("github", "acme/infra")
        self.managed = {"github:github.com/acme/infra"}
        # A managed repository rides the managed credential for each caller.
        for case, principal in callers:
            with self.subTest(case=case, role="managed"):
                self.forget_the_calls()
                status, payload = self.post_verb("clone", body, principal, planner)
                self.assert_reached_the_clone(status, payload)
                self.assertEqual(([repository], []), (self.refreshed, self.minted))
        # The verb holds the role that it reads to that set. For the planner's
        # profile the project role is in the set, and the clone rides the
        # read-only credential. For each other caller the answer is the
        # refusal of an unregistered repository, and no credential is made
        # current and no git command runs.
        for case, principal in callers:
            with self.subTest(case=case, role="project"):
                self.forget_the_calls()
                with mock.patch.object(credential_proxy, "repository_role", return_value=credential_proxy.ROLE_PROJECT):
                    status, payload = self.post_verb("clone", body, principal, planner)
                if case == the_planner:
                    self.assert_reached_the_clone(status, payload)
                    self.assertEqual(([], [repository]), (self.refreshed, self.minted))
                else:
                    self.assertEqual(self.NOT_MANAGED, (status, payload))
                    self.assertEqual(([], [], []), (self.git, self.refreshed, self.minted))

    def gitlab_only(self):
        token = self.base / "token"
        token.write_text("glpat-SENTINEL-must-never-appear")
        return self.broker({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "tokenPath": str(token), "allowedPaths": ["acme"]},
        ]})

    def test_a_gitlab_context_repository_without_a_read_token_says_which_half_is_wrong(self):
        # The workspace's open wrote these two lines; the snapshot is the read
        # that stays once the workspace is gone, so it writes them too.
        self.context = {"gitlab:gitlab.com/acme/notes"}
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, payload = self.post({"repository": "gitlab.com/acme/notes"}, self.gitlab_only())
        self.assert_reached_the_clone(status, payload)
        self.assertIn("snapshot credential repo=acme/notes role=context", "\n".join(logs.output))
        self.assertIn("names no readTokenPath", "\n".join(logs.output))
        token = self.base / "token"
        broker = self.broker({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "tokenPath": str(token),
             "readTokenPath": str(self.base / "read-token"), "allowedPaths": ["acme"]},
        ]})
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.post({"repository": "gitlab.com/acme/notes"}, broker)
        self.assertIn("no usable read-only token", "\n".join(logs.output))
        self.assertIn(credential_proxy.FORGE_READ_TOKEN_KEY, "\n".join(logs.output))
        self.assertNotIn("glpat", json.dumps(self.git))

    def test_a_bare_name_on_an_install_with_no_github_forge_reads_github_com_with_no_credential(self):
        # An owner outside the GitLab forge's allowedPaths: the registry would
        # refuse this name with a 403, so the request reaching the clone shows
        # the dispatcher did not resolve it.
        broker = self.gitlab_only()
        self.managed = {"gitlab:gitlab.com/acme/infra"}
        status, payload = self.post({"repository": "kubernetes/kubernetes"}, broker)
        self.assert_reached_the_clone(status, payload)
        self.assertIn("https://github.com/kubernetes/kubernetes.git", self.clone_argv())
        self.assertEqual((self.HELPER_CLEARED,), self.clone_config())
        self.assertNotIn("glpat", json.dumps(self.git))
        # A name with its host still goes to that host's forge, by the registry.
        self.git.clear()
        status, payload = self.post({"repository": "gitlab.com/acme/other"}, broker)
        self.assert_reached_the_clone(status, payload)
        self.assertIn("https://gitlab.com/acme/other.git", self.clone_argv())
        self.assertEqual((self.HELPER_CLEARED,), self.clone_config())

    def test_a_bare_name_that_the_dispatch_does_not_resolve_runs_the_verb_with_the_same_roles(self):
        # A role-selected `snapshot` of a bare name that the dispatch does not
        # resolve runs with the roles of each role-selected `snapshot`.
        # Through the real dispatch and the real verb, for the shell and for a
        # caller with no role: the name is read from github.com with no
        # credential.
        broker = self.gitlab_only()
        body = {"repository": "acme/plans"}
        shell = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=credential_proxy.CALLER_ROLE_SHELL
        )
        for case, principal in (("the shell", shell), ("a caller with no role", None)):
            with self.subTest(case=case):
                self.forget_the_calls()
                with mock.patch.object(broker, "snapshot", wraps=broker.snapshot) as verb:
                    status, payload = self.post_verb("snapshot", body, principal, broker=broker)
                verb.assert_called_once_with(body, held_to=credential_proxy.ROLE_SELECTED_SNAPSHOT_ROLES)
                self.assert_reached_the_clone(status, payload)
                self.assertIn("https://github.com/acme/plans.git", self.clone_argv())
                self.assertEqual(((self.HELPER_CLEARED,), [], []), (self.clone_config(), self.refreshed, self.minted))

    def test_a_bare_name_the_install_s_own_forge_registers_is_read_there_and_not_on_github_com(self):
        # The same name on github.com can belong to anyone; `clone` reads a
        # bare name on the install's one forge, and so does `snapshot` when
        # that forge lists it.
        for managed, context in (({"gitlab:gitlab.com/acme/infra"}, set()), (set(), {"gitlab:gitlab.com/acme/infra"})):
            with self.subTest(managed=managed, context=context):
                broker = self.gitlab_only()
                self.managed, self.context = managed, context
                self.git.clear()
                status, payload = self.post({"repository": "acme/infra"}, broker)
                self.assert_reached_the_clone(status, payload)
                self.assertIn("https://gitlab.com/acme/infra.git", self.clone_argv())
                self.assertNotIn("github.com", json.dumps(self.git))

    def test_a_bare_name_registered_on_one_of_two_non_github_forges_is_read_there(self):
        # The registry refuses a hostless name once the install has two
        # forges, so the fallback names the host of the forge that lists it.
        token = self.base / "token"
        token.write_text("glpat-SENTINEL-must-never-appear")
        broker = self.broker({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "tokenPath": str(token), "allowedPaths": ["acme"]},
            {"provider": "gitlab", "host": "git.example.com", "tokenPath": str(token), "allowedPaths": ["acme"]},
        ]})
        self.context = {"gitlab:git.example.com/acme/notes"}
        status, payload = self.post({"repository": "acme/notes"}, broker)
        self.assert_reached_the_clone(status, payload)
        self.assertIn("https://git.example.com/acme/notes.git", self.clone_argv())
        self.assertNotIn("github.com", json.dumps(self.git))

    def test_a_bare_name_is_not_read_on_github_com_while_the_lists_cannot_be_read(self):
        broker = self.gitlab_only()
        self.lists_readable = False
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, payload = self.post({"repository": "acme/infra"}, broker)
        self.assert_reached_the_clone(status, payload)
        self.assertIn("https://gitlab.com/acme/infra.git", self.clone_argv())
        self.assertEqual((self.HELPER_CLEARED,), self.clone_config())

    def test_a_bare_name_on_an_install_with_github_and_a_second_forge_is_read_on_github(self):
        # A bare name is GitHub's; without the lift the registry refuses a
        # hostless name when it serves two forges.
        token = self.base / "token"
        token.write_text("glpat-SENTINEL-must-never-appear")
        broker = self.broker({"forges": [
            {"provider": "github", "host": "github.com"},
            {"provider": "gitlab", "host": "gitlab.com", "tokenPath": str(token), "allowedPaths": ["acme"]},
        ]})
        status, payload = self.post({"repository": "kubernetes/kubernetes"}, broker)
        self.assert_reached_the_clone(status, payload)
        self.assertIn("https://github.com/kubernetes/kubernetes.git", self.clone_argv())
        self.assertEqual((self.HELPER_CLEARED,), self.clone_config())
        self.assertNotIn("glpat", json.dumps(self.git))
        # The role is asked of the GitHub forge: a context repository there
        # gets the read token.
        self.git.clear()
        self.context = {"github:github.com/acme/tf-live"}
        status, payload = self.post({"repository": "acme/tf-live"}, broker)
        self.assert_reached_the_clone(status, payload)
        self.assertIn("https://github.com/acme/tf-live.git", self.clone_argv())
        self.assertEqual([("github", "acme/tf-live")], self.minted)

    def test_the_fallback_applies_only_to_a_bare_name(self):
        github = self.broker()
        self.assertEqual(("https://github.com/acme/infra", None), github.snapshot_source("acme/infra"))
        self.assertEqual(("gitlab.com/acme/infra", None), github.snapshot_source("gitlab.com/acme/infra"))
        self.assertIsNone(credential_proxy.snapshot_bare_name_fallback("github.com/acme", ()))
        self.assertIsNone(credential_proxy.snapshot_bare_name_fallback("gitlab.com/acme/infra", ()))
        self.assertEqual(
            ("github", "acme/infra", "https://github.com/acme/infra.git"),
            credential_proxy.snapshot_bare_name_fallback("acme/infra.git", ()),
        )

    def test_a_host_and_one_segment_is_not_a_slug_and_is_never_read_from_github(self):
        """A dot in the owner slot is a host, so `www.github.com/acme` is a host
        and one segment, which no forge serves. Read as a slug it would go to
        `https://github.com/www.github.com/acme.git` with no credential. The
        hosts below are outside `repo_ref.KNOWN_HOSTS`, so only the dot rule in
        `is_bare_github_name` refuses them."""
        for name in ("www.github.com/acme", "git.example.org/acme"):
            with self.subTest(name=name):
                self.assertFalse(credential_proxy.is_bare_github_name(name))
                self.assertIsNone(credential_proxy.snapshot_bare_name_fallback(name, ()))

    def test_the_two_roots_must_not_overlap_in_either_direction(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        agent = base / "opt" / "data"
        agent.mkdir(parents=True)
        for tree in (agent / "vcs", base / "opt", agent):
            with self.subTest(tree=str(tree)), self.assertRaises(RuntimeError):
                credential_proxy.assert_disjoint_roots(tree, agent, purpose="version-control scratch")
        credential_proxy.assert_disjoint_roots(base / "var" / "lib" / "credential-proxy" / "vcs", agent, purpose="version-control scratch")


class CredentialHelperClearTest(unittest.TestCase):
    """The claim the snapshot's helper clear rests on, proven with real git."""

    def test_an_empty_helper_in_the_config_layer_resets_a_url_scoped_helper_from_the_global_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            global_file = Path(tmp) / ".gitconfig"
            global_file.write_text(
                '[credential "https://github.com"]\n'
                '\thelper = "!f() { echo username=ambient; echo password=from-the-global-file; }; f"\n'
            )
            environment = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmp,
                "GIT_CONFIG_GLOBAL": str(global_file),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            }
            request = "protocol=https\nhost=github.com\npath=acme/infra.git\n\n"

            def fill(layer):
                return subprocess.run(
                    ["git", "credential", "fill"], input=request, capture_output=True, text=True,
                    env={**environment, **credential_proxy._git_forced_config_environment(layer)},
                )

            # Without the clear, the global file's helper answers.
            ambient = fill(())
            self.assertEqual(0, ambient.returncode, ambient.stderr)
            self.assertIn("password=from-the-global-file", ambient.stdout)
            # With it, in the same layer the broker builds, nothing answers.
            cleared = fill((vcs_broker.HELPER_CLEARED,))
            self.assertNotEqual(0, cleared.returncode)
            self.assertNotIn("from-the-global-file", cleared.stdout + cleared.stderr)


class TwoForgeInstallTest(unittest.TestCase):
    """Review: an install serving GitHub and GitLab has no one forge to default
    to, and the callers that held a bare GitHub name stopped working on it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "forges.json"
        path.write_text(json.dumps({"forges": [
            {"provider": "github", "host": "github.com"},
            {"provider": "gitlab", "host": "gitlab.com", "tokenPath": "/t", "allowedPaths": []},
        ]}))
        for patcher in (
            mock.patch.dict(os.environ, {"VCS_FORGES_CONFIG": str(path)}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.registry = credential_proxy.providers.Registry()
        self.assertIsNone(self.registry.default)
        for patcher in (
            mock.patch.object(credential_proxy, "forge_registry", return_value=self.registry),
            mock.patch.object(
                credential_proxy, "managed_repositories",
                return_value=frozenset({"github:github.com/acme/infra"}),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_github_refresh_alias_accepts_an_older_images_bare_slug(self):
        # Review round 4: the alias branch was driven by no test. An older
        # agent image posts `{"repository": "owner/name"}` to
        # `/v1/github/refresh`; on a two-forge broker it has to refresh, not
        # be refused as hostless.
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.max_request_bytes = 10 * 1024 * 1024
        encoded = json.dumps({"repository": "acme/infra"}).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        calls = []
        handler.executor = types.SimpleNamespace(
            refresh_forge_credential=lambda provider, repository, caller=None: calls.append((provider, repository))
        )
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler.log_message = lambda *args: None
        handler._handle_forge_refresh(provider="github")
        self.assertEqual([("github", "acme/infra")], calls)
        self.assertEqual(HTTPStatus.OK, replies[-1][0])

    def test_the_forge_neutral_refresh_lifts_a_bare_name_the_body_places(self):
        # Review (#2439): only the alias lifted; `/v1/forge/refresh` with
        # `{"provider": "github"}` in the body was refused as hostless.
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.max_request_bytes = 10 * 1024 * 1024
        encoded = json.dumps({"provider": "github", "repository": "acme/infra"}).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        calls = []
        handler.executor = types.SimpleNamespace(
            refresh_forge_credential=lambda provider, repository, caller=None: calls.append((provider, repository))
        )
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler.log_message = lambda *args: None
        handler._handle_forge_refresh()
        self.assertEqual([("github", "acme/infra")], calls)
        self.assertEqual(HTTPStatus.OK, replies[-1][0])

    def test_the_lift_reads_hostless_as_the_parser_does_and_needs_one_forge(self):
        # Review (#2439): `_hosted` counted slashes, and took the first forge
        # carrying the provider.
        self.assertEqual("https://github.com/acme/infra", credential_proxy._hosted("acme/infra.git", "github"))
        self.assertEqual("github.com/acme", credential_proxy._hosted("github.com/acme", "github"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "forges.json"
        path.write_text(json.dumps({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "tokenPath": "/t", "allowedPaths": []},
            {"provider": "gitlab", "host": "gitlab.example.com", "tokenPath": "/u", "allowedPaths": []},
        ]}))
        with mock.patch.dict(os.environ, {"VCS_FORGES_CONFIG": str(path)}):
            two = credential_proxy.providers.Registry()
        with mock.patch.object(credential_proxy, "forge_registry", return_value=two):
            self.assertEqual("acme/infra", credential_proxy._hosted("acme/infra", "gitlab"))

    def test_a_pin_is_one_repository_on_one_forge_however_the_paths_coincide(self):
        # The pinned base names its host: on a broker serving GitHub and GitLab,
        # `acme/infra` on each is a different repository with its own base, a
        # nested GitLab path pins as the forge reads it, and `www.gitlab.com`
        # is gitlab.com.
        pins = credential_proxy.parse_pinned_bases(json.dumps([
            {"repository": "https://github.com/acme/infra", "branch": "release"},
            {"repository": "https://gitlab.com/acme/infra", "branch": "main"},
            {"repository": "https://www.gitlab.com/acme/platform/fleet", "branch": "stable"},
        ]))
        self.assertEqual({
            ("github.com", "acme/infra"): "release",
            ("gitlab.com", "acme/infra"): "main",
            ("gitlab.com", "acme/platform/fleet"): "stable",
        }, pins)
        pinned = credential_proxy.providers.pinned_base
        self.assertEqual("release", pinned(pins, "github.com", "acme/infra"))
        self.assertEqual("main", pinned(pins, "gitlab.com", "acme/infra"))
        self.assertEqual("stable", pinned(pins, "gitlab.com", "acme/platform/fleet"))
        self.assertIsNone(pinned(pins, "github.com", "acme/platform/fleet"))

    def test_a_host_with_no_forge_answers_its_gap_not_nothing_to_refresh(self):
        # Review round 3: a GitHub-only install's placeholder for gitlab.com
        # carries no credential, and the route answered 200 "nothing to
        # refresh" for it.
        with mock.patch.dict(os.environ):
            os.environ.pop("VCS_FORGES_CONFIG", None)
            github_only = credential_proxy.providers.Registry()
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.max_request_bytes = 1 << 20
        body = json.dumps({"provider": "gitlab", "repository": "https://gitlab.com/acme/infra"}).encode()
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.executor = types.SimpleNamespace(
            refresh_forge_credential=lambda *a: self.fail("no refresh for a placeholder")
        )
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        with mock.patch.object(credential_proxy, "forge_registry", return_value=github_only), \
                mock.patch.object(
                    credential_proxy, "managed_repositories",
                    return_value=frozenset({"gitlab:gitlab.com/acme/infra"}),
                ):
            handler._handle_forge_refresh()
        self.assertEqual(1, len(replies))
        status, payload = replies[0]
        self.assertEqual(HTTPStatus.NOT_IMPLEMENTED, status)
        self.assertEqual("FORGE_UNSUPPORTED", payload["code"])

    def test_a_forge_with_nothing_to_refresh_says_so_instead_of_failing(self):
        # Review round 2: the route ran a helper GitLab does not ship and
        # answered 502 "credential refresh failed" on every call.
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.max_request_bytes = 1 << 20
        body = json.dumps({"provider": "gitlab", "repository": "https://gitlab.com/acme/infra"}).encode()
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.executor = types.SimpleNamespace(
            refresh_forge_credential=lambda *a: self.fail("no refresh for a stored token")
        )
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"gitlab:gitlab.com/acme/infra"}),
        ), self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
            handler._handle_forge_refresh()
        self.assertEqual([(HTTPStatus.OK, {"status": "nothing to refresh", "forge": "gitlab"})], replies)
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.execute_internal = lambda argv: self.fail("helper was run")
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"gitlab:gitlab.com/acme/infra"}),
        ):
            executor.refresh_forge_credential("gitlab", "acme/infra")

    def test_an_entry_typed_for_no_forge_here_is_named_once(self):
        # Review round 2: `GitLab` or `gitlab-selfmanaged` keyed silently and
        # admitted nothing, with nothing pointing at the entry.
        with mock.patch.object(credential_proxy, "_warned_repository_types", set()):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                credential_proxy._warn_on_unserved_types(
                    frozenset({"github:github.com/a/b", "GitLab:gitlab.com/a/b"})
                )
            self.assertEqual(1, len(logs.output))
            self.assertIn("'GitLab' match no forge", logs.output[0])
            with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                credential_proxy._warn_on_unserved_types(frozenset({"GitLab:gitlab.com/c/d"}))

    def test_a_bare_name_the_caller_knows_the_forge_of_still_resolves(self):
        # The older images' `/v1/github/refresh` holds a bare GitHub name.
        lifted = credential_proxy._hosted("acme/infra", "github")
        self.assertEqual("https://github.com/acme/infra", lifted)
        forge, repo = self.registry.resolve(lifted)
        self.assertEqual(("github", "acme/infra"), (forge.name, repo))
        for unchanged in ("https://gitlab.com/a/b/c", "a/b/c", None):
            self.assertEqual(unchanged, credential_proxy._hosted(unchanged, "github"))
        self.assertEqual("acme/infra", credential_proxy._hosted("acme/infra", "bitbucket"))


class BackendSocketModeTest(unittest.TestCase):
    """The backend socket must not inherit a permissive umask.

    Nothing behind this socket authenticates its callers, so its mode is the
    second lock after the mount. The sidecar's entrypoint now sets `umask 0002`
    so that proxied commands leave group-writable files on the workspace the
    agent shares — and a group-writable *socket* is a connectable socket for
    anyone in the agent's group. `serve` therefore has to set the mode itself
    rather than take whatever the process umask happens to be, which is what
    this asserts by binding under the widest umask there is.
    """

    class _Stop(Exception):
        pass

    def setUp(self):
        # `serve` assigns these on the class; put them back for whatever runs
        # next. Some are bare annotations until something sets them, so an
        # unset one has to be unset again rather than restored.
        for attribute in ("policy", "executor", "enforce_read_only", "max_request_bytes", *_SERVE_SHARES):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def test_the_backend_socket_is_not_group_or_world_connectable(self):
        owner = self
        bound = []

        def stop(server):
            bound.append(server)
            raise owner._Stop

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(json.dumps({"rules": []}), encoding="utf-8")
            socket_path = Path(tmp) / "backend.sock"
            args = types.SimpleNamespace(
                policy=str(policy_path),
                host="127.0.0.1",
                port=0,
                unix_socket=str(socket_path),
                timeout_seconds=5,
                max_request_bytes=1 << 20,
                max_output_bytes=1 << 20,
                state_dir=str(Path(tmp) / "state"),
            )
            previous_umask = os.umask(0o000)
            try:
                with mock.patch.dict(
                    os.environ,
                    {
                        "API_SERVER_EXTERNAL_KEY": "external",
                        "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
                    },
                    clear=True,
                ), \
                        mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", mock.MagicMock()), \
                        mock.patch.object(credential_proxy.threading, "Thread", FakeThread), \
                        mock.patch.object(credential_proxy.ThreadingUnixHTTPServer, "serve_forever", stop):
                    with self.assertRaises(self._Stop):
                        credential_proxy.serve(args)
                # Read back before the outer restore: the process umask has to be
                # the one it started with, because the same process goes on to run
                # proxied commands that must leave group-writable files behind.
                left_behind = os.umask(0o000)
            finally:
                os.umask(previous_umask)
                for server in bound:
                    server.server_close()

            self.assertEqual(0o000, left_behind, "serve did not restore the process umask")
            mode = socket_path.stat().st_mode & 0o777
            self.assertEqual(0o600, mode, f"backend socket mode is {mode:04o}")


class ExecAuditLineCannotBeForgedTest(unittest.TestCase):
    """One request must produce one audit record, whatever the caller sends.

    The exec line is the only thing that binds a command to a verified
    identity, and under a line-oriented text formatter (the one a local run or an
    older image installs; the deployed one is JSON, covered by
    test_credential_proxy_audit_json) a newline in
    any caller-supplied field ends the record and starts another, so an
    unsanitized `requestId` or `argv[0]` lets the caller write a complete,
    well-formed second entry naming a ServiceAccount that made no request.
    Reproduced against a real server before this was fixed.
    """

    FORGERY = (
        "x\n2026-01-01 00:00:00,000 INFO credential-proxy exec request_id=y "
        "principal=system:serviceaccount:kubeagents-system:other executable=kubectl"
    )

    class _RecordingExecutor:
        ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES

        def git_lease_violation(self, argv, cwd):
            # Refuse every git command, so the "git lease refused" line -- the
            # one that logs the caller's cwd -- is actually reached.
            return "no lease" if argv and argv[0] == "git" else None

        def execute(
            self,
            argv,
            stdin=None,
            cwd=None,
            kubeconfig_context=None,
            wants_kubeconfig=False,
            caller=None,
        ):
            return credential_proxy.ExecutionResult(
                exit_code=0, stdout="", stderr="",
                duration_ms=0, truncated=False, timed_out=False,
            )

    def setUp(self):
        for attribute in (
            "policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator",
        ):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        CredentialProxyHandler.executor = self._RecordingExecutor()
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = credential_proxy.NullAuthenticator()

        self.records = []
        # Without this the exec line is dropped: LOGGER's own level is NOTSET,
        # so it inherits root's WARNING under the test runner and the INFO
        # record the forgery rides on never reaches a handler. A capture that
        # sees nothing passes every assertion below.
        level = credential_proxy.LOGGER.level
        credential_proxy.LOGGER.setLevel(logging.INFO)
        self.addCleanup(credential_proxy.LOGGER.setLevel, level)

        class Capture(logging.Handler):
            def emit(inner, record):  # noqa: N805
                self.records.append(record.getMessage())

        self.capture = Capture()
        previous = list(credential_proxy.LOGGER.handlers)
        propagate = credential_proxy.LOGGER.propagate
        credential_proxy.LOGGER.handlers = [self.capture]
        credential_proxy.LOGGER.propagate = False
        self.addCleanup(setattr, credential_proxy.LOGGER, "propagate", propagate)
        self.addCleanup(setattr, credential_proxy.LOGGER, "handlers", previous)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def _post(self, payload):
        request = urllib.request.Request(
            self.endpoint + "/v1/exec",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            exc.read()

    def _assert_single_line_records(self, expected_substring):
        self.assertTrue(
            any(expected_substring in message for message in self.records),
            f"expected a record containing {expected_substring!r}; got {self.records!r}",
        )
        for message in self.records:
            self.assertNotIn(
                "\n", message,
                f"a newline in an audit record forges a second entry: {message!r}",
            )

    def test_a_newline_in_the_request_id_writes_no_second_record(self):
        self._post({"requestId": self.FORGERY, "argv": ["kubectl", "get", "pods"], "cwd": "/tmp"})
        self._assert_single_line_records("exec request_id=")
        self.assertNotIn(
            "some-other-agent", " ".join(self.records),
            "the caller must not be able to name a ServiceAccount in the audit trail",
        )

    def test_a_newline_in_the_executable_writes_no_second_record(self):
        # argv[0] is logged before the allowlist check, so at that point it is
        # arbitrary caller text.
        self._post({"requestId": "ok", "argv": ["ku\nbectl"], "cwd": "/tmp"})
        self._assert_single_line_records("executable blocked")

    def test_a_newline_in_the_cwd_writes_no_second_record(self):
        # The lease refusal is the one record that logs the cwd. It sits behind
        # the route's refusal of `git`, so admit `git` to reach it.
        routed = (*credential_proxy.EXEC_ROUTE_EXECUTABLES, "git")
        with mock.patch.object(credential_proxy, "EXEC_ROUTE_EXECUTABLES", routed):
            self._post({"requestId": "ok", "argv": ["git", "status"], "cwd": "/tmp/a\nb"})
        self._assert_single_line_records("git lease refused")

    def test_a_forge_cli_the_broker_runs_is_refused_on_exec(self):
        # The broker runs `gh` for its own verbs, so it is on ALLOWED_EXECUTABLES.
        # A sandbox caller that posts its own argv must still not reach it: the
        # sandbox reaches a forge only through the verbs.
        allowed = (*CommandExecutor.ALLOWED_EXECUTABLES, "gh")
        with mock.patch.object(CommandExecutor, "ALLOWED_EXECUTABLES", allowed):
            self._post({"requestId": "ok", "argv": ["gh", "pr", "create"], "cwd": "/tmp"})
        self.assertTrue(
            any("executable blocked" in m and "executable=gh" in m for m in self.records),
            self.records,
        )
        self.assertNotIn("gh", credential_proxy.EXEC_ROUTE_EXECUTABLES)


class AuditLogSurvivesAHostileRequestTest(unittest.TestCase):
    """The two ways the audit trail breaks that a str-only capture cannot see.

    Both need a handler that actually encodes to bytes, the way the deployed
    stderr handler does. `ExecAuditLineCannotBeForgedTest` above collects
    `record.getMessage()`, which is a str and therefore never encodes -- so it
    reproduces neither of these.
    """

    class _RecordingExecutor:
        ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES

        def __init__(self):
            self.executed = []

        def git_lease_violation(self, argv, cwd):
            return None

        def execute(
            self,
            argv,
            stdin=None,
            cwd=None,
            kubeconfig_context=None,
            wants_kubeconfig=False,
            caller=None,
        ):
            self.executed.append(argv)
            return credential_proxy.ExecutionResult(
                exit_code=0, stdout="", stderr="",
                duration_ms=0, truncated=False, timed_out=False,
            )

    def setUp(self):
        for attribute in (
            "policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator",
        ):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.executor = self._RecordingExecutor()
        CredentialProxyHandler.executor = self.executor
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = credential_proxy.NullAuthenticator()

        # errors="strict" on purpose: the point of the surrogate case is that a
        # real encoder refuses the record and logging drops it.
        self.raw = io.BytesIO()
        stream = io.TextIOWrapper(self.raw, encoding="utf-8", errors="strict", write_through=True)
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))

        # One record should be one physical line. Counting them separately is
        # what turns "did the caller inject a line" into an assertion that does
        # not depend on guessing what the line would look like.
        self.emitted = []

        class Counter(logging.Handler):
            def emit(inner, record):  # noqa: N805
                self.emitted.append(record)

        previous = list(credential_proxy.LOGGER.handlers)
        propagate = credential_proxy.LOGGER.propagate
        level = credential_proxy.LOGGER.level
        credential_proxy.LOGGER.handlers = [handler, Counter()]
        credential_proxy.LOGGER.propagate = False
        credential_proxy.LOGGER.setLevel(logging.INFO)
        self.addCleanup(credential_proxy.LOGGER.setLevel, level)
        self.addCleanup(setattr, credential_proxy.LOGGER, "propagate", propagate)
        self.addCleanup(setattr, credential_proxy.LOGGER, "handlers", previous)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        self.port = self.server.server_address[1]
        self.endpoint = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def lines(self):
        return self.raw.getvalue().decode("utf-8", "replace").splitlines()

    def test_the_request_line_cannot_start_a_second_record(self):
        """The access log runs before authentication, on every response.

        BaseHTTPRequestHandler hands `self.requestline` to log_message raw. A
        vertical tab is enough to end the record, so an unauthenticated caller
        could write an audit-shaped line of its own -- worse than the
        authenticated forgery, because it needs no credential at all.
        """
        connection = socket.create_connection(("127.0.0.1", self.port))
        self.addCleanup(connection.close)
        connection.sendall(
            b"GET\x0bexec|request_id=deadbeef"
            b"|principal=system:serviceaccount:kubeagents-system:someone-else"
            b"|executable=kubectl /healthz HTTP/1.1\r\nHost: x\r\n\r\n"
        )
        connection.settimeout(2)
        try:
            connection.recv(4096)
        except OSError:
            pass

        lines = self.lines()
        self.assertTrue(
            any("someone-else" in line for line in lines),
            "the request line should still be logged, just not on a line of its own",
        )
        self.assertEqual(
            len(self.emitted), len(lines),
            f"{len(self.emitted)} records became {len(lines)} lines, so the caller "
            f"emitted one of its own: {lines!r}",
        )
        for line in lines:
            self.assertNotRegex(
                line, r"^credential-proxy exec |^exec request_id=",
                "a line began with audit-record text rather than a timestamp",
            )

    def test_a_lone_surrogate_does_not_delete_the_audit_line(self):
        """A dropped record is worse than a forged one: the command still runs.

        json.loads turns "\\ud800" into a real lone surrogate. No UTF-8 encoder
        accepts one, so before this was fixed the handler raised
        UnicodeEncodeError, logging printed "--- Logging error ---" to stderr,
        and both the exec line and the completion line were dropped -- while
        the command executed and returned 200.
        """
        request = urllib.request.Request(
            self.endpoint + "/v1/exec",
            data=b'{"requestId":"\\ud800","argv":["kubectl","get","pods"],"cwd":"/tmp"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(200, response.status)
        self.assertEqual([["kubectl", "get", "pods"]], self.executor.executed)

        lines = self.lines()
        self.assertTrue(
            any("exec request_id=" in line and "executable=kubectl" in line for line in lines),
            f"the command ran and left no exec line: {lines!r}",
        )
        self.assertTrue(
            any("command complete" in line for line in lines),
            f"the command ran and left no completion line: {lines!r}",
        )


class ServiceAccountAuthenticatorTest(unittest.TestCase):
    """The verifier itself: what it accepts, and everything it refuses."""

    AUDIENCE = "kubeagents-credential-proxy"
    CALLER = "system:serviceaccount:kubeagents-system:agent"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.own_token = Path(self.tmp.name) / "token"
        self.own_token.write_text("broker-own-token", encoding="utf-8")
        self.reviews = []

    def _authenticator(self, **overrides):
        kwargs = dict(
            audience_roles={self.AUDIENCE: credential_proxy.CALLER_ROLE_SHELL},
            allowed_callers=frozenset({self.CALLER}),
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file=str(self.own_token),
            cache_seconds=0.0,
        )
        kwargs.update(overrides)
        return credential_proxy.ServiceAccountAuthenticator(**kwargs)

    def _with_review(self, authenticator, status):
        """Replace the API round trip, keeping every check that reads it."""

        def fake_review(token):
            self.reviews.append(token)
            return authenticator._principal_from({"status": status})

        authenticator._review = fake_review
        return authenticator

    @staticmethod
    def _headers(value):
        return {"Authorization": value} if value is not None else {}

    def _ok_status(self, **overrides):
        status = {
            "authenticated": True,
            "audiences": [self.AUDIENCE],
            "user": {
                "username": self.CALLER,
                "uid": "sa-uid",
                "groups": ["system:serviceaccounts"],
            },
        }
        status.update(overrides)
        return status

    def test_a_verified_token_yields_the_principal_from_the_review(self):
        authenticator = self._with_review(self._authenticator(), self._ok_status())
        principal = authenticator.authenticate(self._headers("Bearer agent-token"))
        self.assertEqual(self.CALLER, principal.workload)
        self.assertEqual("sa-uid", principal.uid)
        self.assertIn("system:serviceaccounts", principal.groups)
        # Reserved for a per-caller identity; nothing today may invent it.
        self.assertIsNone(principal.caller)
        self.assertEqual(["agent-token"], self.reviews)

    def test_an_audience_that_confers_no_role_is_refused_at_construction(self):
        # A principal with no role reaches every route only behind
        # NullAuthenticator, on a private socket (_role_permits); nothing else
        # may produce one.
        with self.assertRaisesRegex(ValueError, "role"):
            self._authenticator(audience_roles={self.AUDIENCE: ""})
        with self.assertRaisesRegex(ValueError, "role"):
            self._authenticator(
                audience_roles={self.AUDIENCE: credential_proxy.CALLER_ROLE_SHELL, "aud-chat": ""}
            )

    def test_a_token_whose_audience_confers_no_role_is_rejected(self):
        # Per request as well: a map changed after construction still yields
        # no principal without a role.
        authenticator = self._with_review(self._authenticator(), self._ok_status())
        authenticator.audience_roles[self.AUDIENCE] = ""
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "no caller role"):
            authenticator.authenticate(self._headers("Bearer agent-token"))

    def test_no_header_is_rejected(self):
        authenticator = self._with_review(self._authenticator(), self._ok_status())
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator.authenticate(self._headers(None))
        self.assertEqual([], self.reviews, "an absent token must not reach the API server")

    def test_a_non_bearer_scheme_is_rejected(self):
        authenticator = self._with_review(self._authenticator(), self._ok_status())
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator.authenticate(self._headers("Basic YWJjOmRlZg=="))

    def test_an_unauthenticated_review_is_rejected(self):
        authenticator = self._with_review(
            self._authenticator(), self._ok_status(authenticated=False)
        )
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator.authenticate(self._headers("Bearer forged"))

    def test_a_token_for_another_audience_is_rejected(self):
        # The audience is what stops a token minted for the Kubernetes API, or
        # for any other service, being replayed at the broker.
        authenticator = self._with_review(
            self._authenticator(), self._ok_status(audiences=["https://kubernetes.default.svc"])
        )
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator.authenticate(self._headers("Bearer other-audience"))

    def test_a_caller_outside_the_allowlist_is_rejected(self):
        authenticator = self._with_review(
            self._authenticator(),
            self._ok_status(user={"username": "system:serviceaccount:default:someone-else"}),
        )
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator.authenticate(self._headers("Bearer wrong-sa"))

    def test_an_api_server_error_is_a_rejection_not_an_allow(self):
        authenticator = self._authenticator()

        def explode(request, *args, **kwargs):
            raise urllib.error.URLError("connection refused")

        with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=explode):
            with self.assertRaises(credential_proxy.AuthenticationError):
                authenticator.authenticate(self._headers("Bearer agent-token"))

    def test_an_answer_that_is_not_http_is_a_rejection_not_a_dropped_connection(self):
        # An error of `http.client` is not an `OSError`. One that leaves `_review`
        # ends the caller's request with no answer, where the caller is owed a 401.
        class CutShort(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *args):
                raise http.client.IncompleteRead(b'{"status":')

        for label, answer in (
            ("a status line that is not HTTP", http.client.BadStatusLine("garbage")),
            ("a body that ends early", [CutShort()]),
        ):
            with self.subTest(label):
                # `urlopen` goes through an opener's `open` too, so this stands in for both.
                with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=answer):
                    with self.assertRaises(credential_proxy.AuthenticationError):
                        self._authenticator().authenticate(self._headers("Bearer agent-token"))

    def test_a_body_that_the_parser_refuses_for_its_depth_is_a_rejection(self):
        # The depth that the JSON parser refuses is the interpreter's and differs
        # between Python versions, so the parser's refusal is given directly.
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=Response(b"[]")), \
                mock.patch.object(credential_proxy.json, "load", side_effect=RecursionError("too deep")):
            with self.assertRaises(credential_proxy.AuthenticationError):
                self._authenticator().authenticate(self._headers("Bearer agent-token"))

    def test_a_status_with_a_value_of_the_wrong_type_is_a_rejection(self):
        for label, overrides in (
            ("the user is a string", {"user": "system:serviceaccount:kubeagents-system:agent"}),
            ("the user is a list", {"user": [self.CALLER]}),
            ("the username is a list", {"user": {"username": [self.CALLER]}}),
            ("the audiences are a number", {"audiences": 1}),
            ("the audiences are a mapping", {"audiences": {self.AUDIENCE: True}}),
            ("the groups are a number", {"user": {"username": self.CALLER, "groups": 1}}),
            ("the groups are a mapping", {"user": {"username": self.CALLER, "groups": {"system:serviceaccounts": True}}}),
            ("the groups are text", {"user": {"username": self.CALLER, "groups": "system:serviceaccounts"}}),
            ("the uid is a list", {"user": {"username": self.CALLER, "uid": ["sa-uid"]}}),
        ):
            with self.subTest(label):
                authenticator = self._with_review(self._authenticator(), self._ok_status(**overrides))
                with self.assertRaises(credential_proxy.AuthenticationError):
                    authenticator.authenticate(self._headers("Bearer agent-token"))

    def test_an_own_token_file_that_is_not_utf8_is_a_rejection(self):
        self.own_token.write_bytes(b"\xff\xfe not text")
        with mock.patch.object(urllib.request.OpenerDirector, "open") as opened:
            with self.assertRaises(credential_proxy.AuthenticationError):
                self._authenticator().authenticate(self._headers("Bearer agent-token"))
        opened.assert_not_called()

    def test_the_review_asks_for_the_configured_audience(self):
        authenticator = self._authenticator()
        captured = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, *args, **kwargs):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["authorization"] = request.get_header("Authorization")
            return Response(json.dumps({"status": self._ok_status()}).encode("utf-8"))

        with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=fake_urlopen):
            authenticator.authenticate(self._headers("Bearer agent-token"))

        self.assertEqual(
            "https://10.0.0.1:443/apis/authentication.k8s.io/v1/tokenreviews",
            captured["url"],
        )
        self.assertEqual([self.AUDIENCE], captured["body"]["spec"]["audiences"])
        self.assertEqual("agent-token", captured["body"]["spec"]["token"])
        self.assertEqual("Bearer broker-own-token", captured["authorization"])

    def test_a_verified_token_is_cached_rather_than_re_reviewed(self):
        authenticator = self._with_review(
            self._authenticator(cache_seconds=300.0), self._ok_status()
        )
        authenticator.authenticate(self._headers("Bearer agent-token"))
        authenticator.authenticate(self._headers("Bearer agent-token"))
        self.assertEqual(["agent-token"], self.reviews)

    def test_a_rejected_token_is_never_cached(self):
        authenticator = self._with_review(
            self._authenticator(cache_seconds=300.0), self._ok_status(authenticated=False)
        )
        for _ in range(2):
            with self.assertRaises(credential_proxy.AuthenticationError):
                authenticator.authenticate(self._headers("Bearer forged"))
        self.assertEqual(["forged", "forged"], self.reviews)


class PrincipalAuditLineTest(unittest.TestCase):
    """The audit line has to name the whole ServiceAccount.

    `system:serviceaccount:<ns>:<name>` passes 64 characters at ordinary
    lengths, and the sanitizer's default cap then removes the tail -- the part
    that says which ServiceAccount it was. Observed live: the dev install
    logged `...:kubeagents-platform-agen`.
    """

    def test_a_65_character_principal_is_not_truncated(self):
        principal = "system:serviceaccount:kubeagents-system:kubeagents-platform-agent"
        self.assertEqual(65, len(principal))
        self.assertEqual(
            principal,
            credential_proxy._sanitize_for_logging(principal, max_length=512),
        )

    def test_the_default_cap_is_unchanged_for_agent_supplied_values(self):
        self.assertEqual(64, len(credential_proxy._sanitize_for_logging("x" * 200)))

    def test_control_characters_are_still_stripped_at_the_wider_cap(self):
        self.assertEqual(
            "systemserviceaccount",
            credential_proxy._sanitize_for_logging("system\nservice\raccount", max_length=512),
        )


class AudienceRoleTest(unittest.TestCase):
    """The audience is the only thing that tells the broker's two callers apart.

    Both Pods run as ServiceAccounts on CREDENTIAL_PROXY_ALLOWED_CALLERS, and
    the gateway shares its with the broker, so the TokenReview username says
    only that the caller was entitled to call -- not which of the two it was.
    """

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    CALLER = "system:serviceaccount:kubeagents-system:agent"

    def _authenticator(self):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
            },
            allowed_callers=frozenset({self.CALLER}),
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

    def _status(self, audiences):
        return {
            "authenticated": True,
            "audiences": audiences,
            "user": {"username": self.CALLER, "uid": "sa-uid", "groups": []},
        }

    def test_the_validated_audience_becomes_the_role(self):
        authenticator = self._authenticator()
        self.assertEqual(
            credential_proxy.CALLER_ROLE_SHELL,
            authenticator._principal_from({"status": self._status([self.SHELL])}).role,
        )
        self.assertEqual(
            credential_proxy.CALLER_ROLE_CHAT,
            authenticator._principal_from({"status": self._status([self.CHAT])}).role,
        )

    def test_an_audience_this_broker_does_not_know_is_refused(self):
        with self.assertRaises(credential_proxy.AuthenticationError):
            self._authenticator()._principal_from(
                {"status": self._status(["https://kubernetes.default.svc"])}
            )

    def test_a_token_naming_both_audiences_is_refused(self):
        # A token minted for both would be one caller holding both roles, which
        # is the separation gone. Refusing beats picking one.
        with self.assertRaises(credential_proxy.AuthenticationError):
            self._authenticator()._principal_from(
                {"status": self._status([self.SHELL, self.CHAT])}
            )

    def test_the_review_asks_for_every_audience_the_broker_knows(self):
        # A TokenReview that named only one would reject the other caller
        # outright rather than telling the two apart.
        captured = {}

        class Response:
            def __init__(self, payload):
                self.payload = payload

            def read(self):
                return self.payload

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        authenticator = self._authenticator()
        token_file = Path(tempfile.mkdtemp()) / "token"
        token_file.write_text("broker-own-token", encoding="utf-8")
        authenticator.token_file = str(token_file)

        def fake_urlopen(request, *args, **kwargs):
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return Response(json.dumps({"status": self._status([self.CHAT])}).encode())

        with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=fake_urlopen):
            authenticator.authenticate({"Authorization": "Bearer gateway-token"})

        self.assertEqual([self.SHELL, self.CHAT], captured["body"]["spec"]["audiences"])


class SessionCallerBindingTest(unittest.TestCase):
    """The session ServiceAccount and the session audience go together.

    The role comes from the audience, and a pod picks the audience it projects.
    Without a binding, a pod running as the session ServiceAccount that
    projected the shell audience would get the shell role; the binding refuses
    that, and refuses the session audience to anyone else.
    """

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    SESSION = "kubeagents-credential-proxy-session"
    AGENT = "system:serviceaccount:kubeagents-system:agent"
    SESSION_SA = "system:serviceaccount:kubeagents-system:agent-a2a-session"

    def _authenticator(self, session_callers=frozenset({SESSION_SA})):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.SESSION: credential_proxy.CALLER_ROLE_SESSION,
            },
            allowed_callers=frozenset({self.AGENT, self.SESSION_SA}),
            session_callers=session_callers,
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

    def _review(self, username, audience):
        return {
            "status": {
                "authenticated": True,
                "audiences": [audience],
                "user": {"username": username, "uid": "sa-uid", "groups": []},
            }
        }

    def test_a_session_caller_presenting_the_shell_audience_is_refused(self):
        with self.assertRaisesRegex(
            credential_proxy.AuthenticationError, "only the session audience"
        ):
            self._authenticator()._principal_from(self._review(self.SESSION_SA, self.SHELL))

    def test_a_session_caller_presenting_the_chat_audience_is_refused(self):
        with self.assertRaises(credential_proxy.AuthenticationError):
            self._authenticator()._principal_from(self._review(self.SESSION_SA, self.CHAT))

    def test_a_session_caller_presenting_the_session_audience_is_the_session_role(self):
        principal = self._authenticator()._principal_from(
            self._review(self.SESSION_SA, self.SESSION)
        )
        self.assertEqual(credential_proxy.CALLER_ROLE_SESSION, principal.role)

    def test_another_caller_presenting_the_session_audience_is_refused(self):
        with self.assertRaisesRegex(
            credential_proxy.AuthenticationError, "only for session callers"
        ):
            self._authenticator()._principal_from(self._review(self.AGENT, self.SESSION))

    def test_the_shell_caller_keeps_the_shell_role(self):
        principal = self._authenticator()._principal_from(self._review(self.AGENT, self.SHELL))
        self.assertEqual(credential_proxy.CALLER_ROLE_SHELL, principal.role)

    def test_with_no_session_callers_named_the_audience_alone_decides(self):
        # The upgrade case: a broker rendered by an operator that names no
        # session callers behaves as it did before the binding existed.
        principal = self._authenticator(frozenset())._principal_from(
            self._review(self.AGENT, self.SESSION)
        )
        self.assertEqual(credential_proxy.CALLER_ROLE_SESSION, principal.role)


class A2AChatCallerBindingTest(unittest.TestCase):
    """The a2a-chat role is bound to the A2A gateway's ServiceAccount in both directions.

    The session binding's shape (SessionCallerBindingTest), empty list
    included: with no a2a-chat callers named, the audience alone decides, as
    it did before the binding existed, so an older operator's rendering keeps
    Google Chat working through an upgrade or a rollback.
    """

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    A2A_CHAT = "kubeagents-credential-proxy-a2a-chat"
    AGENT = "system:serviceaccount:kubeagents-system:agent"
    SHELL_SA = "system:serviceaccount:kubeagents-system:agent-shell"
    A2A_GATEWAY_SA = "system:serviceaccount:kubeagents-system:agent-a2a-gateway"

    def _authenticator(self, a2a_chat_callers=frozenset({A2A_GATEWAY_SA})):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.A2A_CHAT: credential_proxy.CALLER_ROLE_A2A_CHAT,
            },
            allowed_callers=frozenset({self.AGENT, self.SHELL_SA, self.A2A_GATEWAY_SA}),
            a2a_chat_callers=a2a_chat_callers,
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

    def _review(self, username, audience):
        return {
            "status": {
                "authenticated": True,
                "audiences": [audience],
                "user": {"username": username, "uid": "sa-uid", "groups": []},
            }
        }

    def test_the_a2a_gateway_presenting_the_a2a_chat_audience_is_the_a2a_chat_role(self):
        principal = self._authenticator()._principal_from(
            self._review(self.A2A_GATEWAY_SA, self.A2A_CHAT)
        )
        self.assertEqual(credential_proxy.CALLER_ROLE_A2A_CHAT, principal.role)

    def test_another_caller_presenting_the_a2a_chat_audience_is_refused(self):
        for caller in (self.AGENT, self.SHELL_SA):
            with self.subTest(caller=caller):
                with self.assertRaisesRegex(
                    credential_proxy.AuthenticationError, "only for the A2A gateway"
                ):
                    self._authenticator()._principal_from(self._review(caller, self.A2A_CHAT))

    def test_the_a2a_gateway_presenting_another_audience_is_refused(self):
        # The A2A gateway's ServiceAccount is admitted on the a2a-chat
        # audience and the a2a-reports one (#6098), and refused on every
        # other one.
        for audience in (self.SHELL, self.CHAT):
            with self.subTest(audience=audience):
                with self.assertRaisesRegex(
                    credential_proxy.AuthenticationError,
                    "only the a2a-chat or a2a-reports audience",
                ):
                    self._authenticator()._principal_from(
                        self._review(self.A2A_GATEWAY_SA, audience)
                    )

    def test_the_other_callers_keep_their_own_roles(self):
        authenticator = self._authenticator()
        self.assertEqual(
            credential_proxy.CALLER_ROLE_SHELL,
            authenticator._principal_from(self._review(self.SHELL_SA, self.SHELL)).role,
        )
        self.assertEqual(
            credential_proxy.CALLER_ROLE_CHAT,
            authenticator._principal_from(self._review(self.AGENT, self.CHAT)).role,
        )

    def test_with_no_a2a_chat_callers_named_the_audience_alone_decides(self):
        # The skew case: a broker rendered by an operator that names no a2a-chat
        # callers behaves as it did before the binding existed.
        principal = self._authenticator(frozenset())._principal_from(
            self._review(self.AGENT, self.A2A_CHAT)
        )
        self.assertEqual(credential_proxy.CALLER_ROLE_A2A_CHAT, principal.role)


class PrincipalPodTest(unittest.TestCase):
    """A brokered call names the pod that made it, so it traces to a conversation."""

    CALLER = "system:serviceaccount:kubeagents-system:agent-a2a-session"
    AUDIENCE = "kubeagents-credential-proxy"

    def _authenticator(self):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={self.AUDIENCE: credential_proxy.CALLER_ROLE_SHELL},
            allowed_callers=frozenset({self.CALLER}),
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

    def _review(self, extra):
        user = {"username": self.CALLER, "uid": "sa-uid", "groups": []}
        if extra is not None:
            user["extra"] = extra
        return {"status": {"authenticated": True, "audiences": [self.AUDIENCE], "user": user}}

    def test_the_pod_name_comes_from_the_token_review(self):
        principal = self._authenticator()._principal_from(
            self._review(
                {
                    "authentication.kubernetes.io/pod-name": ["agent-a2a-session-abc12"],
                    "authentication.kubernetes.io/pod-uid": ["0f1e2d3c"],
                }
            )
        )
        self.assertEqual("agent-a2a-session-abc12", principal.pod)
        # The pod rides on the principal and in the audit record's own field,
        # never in describe(): that string is the `principal` field of every
        # tool_execution_audit record, and the shell's calls carry a pod name
        # too, so a composite there would change an identity every filter
        # keys on.
        self.assertEqual(principal.pod, "agent-a2a-session-abc12")
        self.assertEqual(self.CALLER, principal.describe())
        record = credential_proxy._tool_audit(
            credential_proxy.AUDIT_STATUS_STARTED, "req-1", principal.describe(), "kubectl", "get", pod=principal.pod,
            broker_tier="stateful", klass="interactive",
        )
        self.assertEqual(record["pod"], "agent-a2a-session-abc12")
        self.assertEqual(record["principal"], self.CALLER)
        bare = credential_proxy._tool_audit(
            credential_proxy.AUDIT_STATUS_STARTED, "req-2", self.CALLER, "kubectl", "get", pod="",
            broker_tier="stateful", klass="interactive",
        )
        self.assertNotIn("pod", bare)

    def test_a_token_with_no_pod_binding_names_no_pod(self):
        for extra in (None, {}, {"authentication.kubernetes.io/pod-name": []}):
            with self.subTest(extra=extra):
                principal = self._authenticator()._principal_from(self._review(extra))
                self.assertEqual("", principal.pod)
                self.assertEqual(self.CALLER, principal.describe())


class RequiredRoleTest(unittest.TestCase):
    """Which side of the split each route belongs to.

    Reads ``required_roles`` (plural) since this branch: a route can admit more
    than one caller role, because the /v1/chat/api passthrough is shared by the
    legacy chat relay and the A2A one — one credential, one relay instance per
    install. The
    singular ``required_role`` these tests were written against returned the
    first match and could not express that.
    """

    def test_the_shell_routes(self):
        for path in ("/v1/github/refresh",):
            with self.subTest(path=path):
                self.assertEqual(
                    (credential_proxy.CALLER_ROLE_SHELL,),
                    credential_proxy.required_roles(path),
                )

    def test_the_exec_route_admits_the_shell_the_session_the_profile_and_the_scope_publisher(self):
        self.assertEqual(
            (
                credential_proxy.CALLER_ROLE_SHELL,
                credential_proxy.CALLER_ROLE_SESSION,
                credential_proxy.CALLER_ROLE_PROFILE,
                credential_proxy.CALLER_ROLE_SCOPE,
            ),
            credential_proxy.required_roles("/v1/exec"),
        )

    def test_the_admission_report_is_the_shells_alone(self):
        """It sits under /v1/exec but is matched first: the shell's sweeps size
        their pools by it, and a session pod has none to size."""
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_SHELL,),
            credential_proxy.required_roles(credential_proxy.ADMISSION_PATH),
        )

    def test_the_chat_routes(self):
        for path in ("/v1/chat/slack/events", "/v1/chat/google/api"):
            with self.subTest(path=path):
                self.assertEqual(
                    (credential_proxy.CALLER_ROLE_CHAT,),
                    credential_proxy.required_roles(path),
                )

    def test_the_shared_api_passthrough_admits_both_chat_callers(self):
        """The case the plural exists for, and the reason a rename was not enough.

        Both relays hold the same app credential and must reach the API
        passthrough, while each side's event route stays its own. Under the
        singular form this route resolved to whichever role matched first, so
        one of the two consumers was refused a route it is entitled to.
        """
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_A2A_CHAT),
            credential_proxy.required_roles("/v1/chat/api"),
        )

    def test_the_teams_intake_admits_the_chat_role_and_the_inbound_receiver(self):
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_TEAMS_INBOUND),
            credential_proxy.required_roles(credential_proxy.TEAMS_INBOUND_ROUTE),
        )

    def test_the_teams_socket_route_admits_the_inbound_receiver_alone(self):
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_TEAMS_INBOUND,),
            credential_proxy.required_roles(credential_proxy.TEAMS_SOCKET_ROUTE),
        )
        # The exact entries sit ahead of the Teams prefix, which would otherwise
        # take the path and leave the receiver out.
        prefixes = [prefix for prefix, _ in credential_proxy.ROUTE_ROLES]
        self.assertLess(prefixes.index(credential_proxy.TEAMS_SOCKET_ROUTE), prefixes.index("/v1/chat/teams/"))
        self.assertLess(prefixes.index(credential_proxy.TEAMS_INBOUND_ROUTE), prefixes.index("/v1/chat/teams/"))
        # The outbound API, under the prefix, stays closed to the receiver.
        self.assertNotIn(
            credential_proxy.CALLER_ROLE_TEAMS_INBOUND, credential_proxy.required_roles("/v1/chat/teams/api")
        )

    def test_the_a2a_event_route_stays_its_own(self):
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_A2A_CHAT,),
            credential_proxy.required_roles("/v1/chat/a2a/events"),
        )

    def test_the_teams_routes_admit_the_a2a_gateway_only_when_the_operator_says_so(self):
        """The Teams relay has one consumer per install, Hermes or the A2A
        gateway's teams backend (spec.integration.teams.backend, or the operator's
        A2A_TEAMS_BACKEND=false for an agent that names none). The
        broker learns which from CREDENTIAL_PROXY_TEAMS_A2A_CALLER: without it
        the routes are the chat role's alone, so a Chat-armed gateway's token
        cannot reach a Hermes-served Teams queue; with it both roles are
        admitted. The Slack and legacy Chat event routes stay the chat role's."""
        teams_paths = (
            "/v1/chat/teams/events",
            "/v1/chat/teams/events/ack",
            "/v1/chat/teams/events/nack",
            "/v1/chat/teams/api",
            "/v1/chat/teams/socket",
        )
        receiver_alone = (credential_proxy.CALLER_ROLE_TEAMS_INBOUND,)
        self.assertEqual((credential_proxy.CALLER_ROLE_CHAT,), credential_proxy._teams_route_roles(False))
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_A2A_CHAT),
            credential_proxy._teams_route_roles(True),
        )
        for armed in (False, True):
            consumer = credential_proxy._teams_route_roles(armed)
            # The intake's exact entry carries the consumer roles plus the
            # inbound receiver's; the prefix entry carries the consumer roles;
            # the socket connect's entry is the receiver's alone either way.
            table = tuple(
                (prefix, consumer + receiver_alone)
                if prefix == credential_proxy.TEAMS_INBOUND_ROUTE
                else (prefix, consumer) if prefix == "/v1/chat/teams/" else (prefix, roles)
                for prefix, roles in credential_proxy.ROUTE_ROLES
            )
            credential_proxy._validate_route_roles(table)
            with mock.patch.object(credential_proxy, "ROUTE_ROLES", table):
                for path in teams_paths:
                    # The intake entry is a prefix like the rest of the table, so
                    # the pull and its receipts resolve to it too; _role_permits,
                    # not this table, holds the receiver to POST on the exact path.
                    want = consumer
                    if path.startswith(credential_proxy.TEAMS_INBOUND_ROUTE):
                        want = consumer + receiver_alone
                    if path.startswith(credential_proxy.TEAMS_SOCKET_ROUTE):
                        want = receiver_alone
                    self.assertEqual(want, credential_proxy.required_roles(path), (armed, path))
                self.assertEqual(
                    (credential_proxy.CALLER_ROLE_CHAT,),
                    credential_proxy.required_roles("/v1/chat/slack/events"),
                )

    def test_a_route_belonging_to_neither(self):
        self.assertEqual((), credential_proxy.required_roles("/healthz"))


class RouteRolesTableTest(unittest.TestCase):
    """The shape checks that keep ROUTE_ROLES able to enforce what it says.

    Three ways this table can be mis-edited into admitting a caller it should
    refuse, none of which any linter here would catch and none of which shows
    up as a failing route. ``_validate_route_roles`` runs at import, so a
    mis-shaped table fails every test module rather than shipping; these pin
    that it still does, and name the escalation each one prevents.
    """

    def test_the_shipped_table_is_valid(self):
        credential_proxy._validate_route_roles(credential_proxy.ROUTE_ROLES)

    def test_a_bare_string_entry_is_refused(self):
        """The old (prefix, role) shape, which turns membership into substring.

        ``principal.role in "a2a-chat"`` is true for the legacy chat role, so
        this entry would hand the chat relay the A2A event routes.
        """
        self.assertIn(
            credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_A2A_CHAT
        )
        with self.assertRaises(TypeError):
            credential_proxy._validate_route_roles(
                (("/v1/chat/a2a/", credential_proxy.CALLER_ROLE_A2A_CHAT),)
            )

    def test_a_role_that_is_not_a_role_is_refused(self):
        with self.assertRaises(ValueError):
            credential_proxy._validate_route_roles((("/v1/chat/a2a/", ("a2a_chat",)),))

    def test_an_empty_prefix_is_refused(self):
        """An empty prefix matches every path and shadows the whole table."""
        with self.assertRaises(ValueError):
            credential_proxy._validate_route_roles(
                (("", (credential_proxy.CALLER_ROLE_SHELL,)),)
            )

    def test_sorting_the_table_is_refused(self):
        """The escalation a tidying edit reaches without mistyping anything.

        "/v1/chat/" sorts ahead of "/v1/chat/a2a/", so an alphabetized table
        answers the A2A event routes with the chat role and the legacy relay
        walks in. Sorted output is checked rather than a hand-written pair, so
        this stays true as routes are added.
        """
        table = tuple(sorted(credential_proxy.ROUTE_ROLES))
        self.assertNotEqual(credential_proxy.ROUTE_ROLES, table)
        with self.assertRaises(ValueError):
            credential_proxy._validate_route_roles(table)

    def test_a_duplicate_prefix_is_refused(self):
        """The second entry is dead, so its roles are a comment, not a rule."""
        with self.assertRaises(ValueError):
            credential_proxy._validate_route_roles(
                (
                    ("/v1/chat/", (credential_proxy.CALLER_ROLE_CHAT,)),
                    ("/v1/chat/", (credential_proxy.CALLER_ROLE_A2A_CHAT,)),
                )
            )


class DialRouteTest(unittest.TestCase):
    """`POST /v1/dial`: the agent pod's chat role and Session KV's role report the dial's level; nobody else may."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(setattr, vcs_broker, "_dial_level", None)
        self.addCleanup(setattr, vcs_broker, "_dial_reported", False)
        vcs_broker._dial_level = None
        for patcher in (
            mock.patch.dict(os.environ, {vcs_broker.DIAL_ENV: "on", vcs_broker.WRITE_MODE_ENV: ""}),
            mock.patch.object(vcs_broker, "DIAL_STATE_FILE", os.path.join(scratch.name, "dial")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, body, role=credential_proxy.CALLER_ROLE_CHAT):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        encoded = body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.path = credential_proxy.DIAL_PATH
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        principal = credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=role)
        handler._handle_dial_post(principal)
        return replies[0]

    def test_the_route_is_the_chat_roles_and_session_kvs_alone(self):
        self.assertIn(
            (credential_proxy.DIAL_PATH, (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_SESSION_KV)),
            credential_proxy.ROUTE_ROLES,
        )

    def test_session_kvs_own_role_reports_the_level(self):
        status, payload = self._post({"level": "propose"}, role=credential_proxy.CALLER_ROLE_SESSION_KV)
        self.assertEqual((HTTPStatus.OK, "propose"), (status, payload["level"]))
        self.assertEqual("propose", vcs_broker.dial_level())

    def test_a_report_applies_to_the_next_write_at_once(self):
        status, payload = self._post({"level": "explain"})
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual({"level": "explain", "writeMode": "none", "automerge": False}, payload)
        self.assertEqual("none", vcs_broker.write_mode()[0])
        status, payload = self._post({"level": "automerge"})
        self.assertEqual((HTTPStatus.OK, "propose", True), (status, payload["writeMode"], payload["automerge"]))

    def test_any_role_but_the_two_is_refused_even_with_no_role(self):
        refused = [
            role for role in credential_proxy.CALLER_ROLES if role not in credential_proxy.SESSION_KV_REPORT_ROLES
        ]
        # The session role's name is the start of the session-kv role's name.
        self.assertIn(credential_proxy.CALLER_ROLE_SESSION, refused)
        self.assertIn(credential_proxy.CALLER_ROLE_SHELL, refused)
        for role in ("", *refused):
            with self.subTest(role=role), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, payload = self._post({"level": "propose"}, role=role)
                self.assertEqual((HTTPStatus.FORBIDDEN, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))
        self.assertEqual("explain", vcs_broker.dial_level())

    def test_a_bad_body_is_refused_and_stores_nothing(self):
        for body in ({"level": "none"}, {"level": 1}, ["explain"], b"{", b"x" * 2048):
            with self.subTest(body=body):
                self.assertEqual(HTTPStatus.BAD_REQUEST, self._post(body)[0])
        self.assertIsNone(vcs_broker._dial_level)

    def test_with_the_switch_off_nothing_is_stored(self):
        with mock.patch.dict(os.environ, {vcs_broker.DIAL_ENV: "off"}):
            status, payload = self._post({"level": "explain"})
        self.assertEqual((HTTPStatus.CONFLICT, "DIAL_OFF"), (status, payload["code"]))
        self.assertIsNone(vcs_broker._dial_level)


class AutomergeSwitchRouteTest(unittest.TestCase):
    """`POST /v1/automerge-switch`: the chat role asks for the one fixed operation of the switch run."""

    REPOSITORY = "https://github.com/acme/infra"
    MANAGED = frozenset({"github:github.com/acme/infra"})
    BODY = {"repo": REPOSITORY, "kind": "no-pdb", "environment": "dev", "state": "on"}

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(setattr, vcs_broker, "_dial_level", None)
        self.addCleanup(setattr, vcs_broker, "_dial_reported", False)
        for patcher in (
            mock.patch.dict(os.environ, {vcs_broker.DIAL_ENV: "on", vcs_broker.WRITE_MODE_ENV: ""}),
            mock.patch.object(vcs_broker, "DIAL_STATE_FILE", os.path.join(scratch.name, "dial")),
            mock.patch.object(credential_proxy, "managed_repositories", return_value=self.MANAGED),
            mock.patch.object(credential_proxy, "project_repositories", return_value=frozenset()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        vcs_broker.set_dial_level(vcs_broker.DIAL_AUTOMERGE)
        # Each call that could reach the forge or spend the credential, and each run of the operation.
        self.spent: list = []
        self.runs: list = []
        self.answer = {"switch": {"state": "on", "kind": "no-pdb", "environment": "dev", "closed": [], "skipped": []}}
        self.broker = vcs_broker.VcsBroker(
            os.path.join(scratch.name, "vcs"),
            git_runner=lambda *a, **k: self.spent.append("git"),
            cli_runner=lambda *a, **k: self.spent.append("cli"),
            refresh=lambda provider, repository: self.spent.append("refresh"),
        )

        def run(payload):
            self.runs.append(dict(payload))
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer

        self.broker.automerge_switch_run = run

    def _handler(self, body, role, vcs):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.vcs = vcs
        handler.max_request_bytes = 1 << 20
        encoded = body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.path = credential_proxy.AUTOMERGE_SWITCH_PATH
        handler.replies = []
        handler._json = lambda status, payload, headers=None: handler.replies.append((status, payload))
        handler.principal = (
            None if role is None
            else credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=role)
        )
        return handler

    def _post(self, body=None, role=credential_proxy.CALLER_ROLE_CHAT, vcs="the broker"):
        handler = self._handler(self.BODY if body is None else body, role, self.broker if vcs == "the broker" else vcs)
        handler._handle_automerge_switch_post(handler.principal)
        return handler.replies[0]

    def _dispatch(self, verb, body, vcs="the broker"):
        """What the version-control dispatch answers for `verb`, to compare the route with."""
        handler = self._handler(body, None, self.broker if vcs == "the broker" else vcs)
        del handler.principal
        handler.path = f"/v1/vcs/{verb}"
        with mock.patch.object(CredentialProxyHandler, "metrics", mock.Mock(), create=True):
            handler._handle_vcs_post()
        return handler.replies[0]

    def assert_nothing_ran(self):
        self.assertEqual(([], []), (self.spent, self.runs))

    # -- one fixed operation, on one path ---------------------------------

    def test_the_route_is_the_chat_roles_alone_in_the_table(self):
        path, chat = credential_proxy.AUTOMERGE_SWITCH_PATH, credential_proxy.CALLER_ROLE_CHAT
        self.assertEqual("/v1/automerge-switch", path)
        self.assertIn((path, (chat,)), credential_proxy.ROUTE_ROLES)
        self.assertEqual((chat,), credential_proxy.required_roles(path))
        # The row of the dial does not match the path by its prefix, and the path matches no row of another family.
        self.assertEqual([path], [prefix for prefix, _ in credential_proxy.ROUTE_ROLES if credential_proxy._route_matches(path, prefix)])

    def test_the_route_answers_on_its_exact_path_only(self):
        principal = credential_proxy.Principal(workload="w", uid="u", groups=(), role=credential_proxy.CALLER_ROLE_CHAT)

        def posted(path):
            handler = self._handler(self.BODY, credential_proxy.CALLER_ROLE_CHAT, self.broker)
            handler.path = path
            handler._authenticated = lambda: principal
            handler._refused_while_draining = lambda method: False
            handler._exec_pod_refuses = lambda method, caller: False
            reached = []
            handler._handle_automerge_switch_post = reached.append
            handler.do_POST()
            return reached, handler.replies

        self.assertEqual(([principal], []), posted(credential_proxy.AUTOMERGE_SWITCH_PATH))
        for path in (
            "/v1/automerge-switch/", "/v1/automerge-switch/run", "/v1/automerge-switchx", "/v1/automerge_switch",
            "/v1/automerge-switch?repo=x", "/v1/automerge",
        ):
            with self.subTest(path=path):
                reached, replies = posted(path)
                self.assertEqual(([], [(HTTPStatus.NOT_FOUND, {"status": "not_found"})]), (reached, replies))
        self.assert_nothing_ran()

    def test_the_operation_is_no_verb_of_the_version_control_route(self):
        for verb in ("automerge-switch", "automerge-switch-run", "automerge_switch_run"):
            with self.subTest(verb=verb):
                self.assertEqual((HTTPStatus.NOT_FOUND, {"status": "not_found"}), self._dispatch(verb, self.BODY))
        for verbs in (
            set(vcs_broker.route_table(self.broker)), vcs_broker.VCS_VERBS, vcs_broker.WRITE_VERBS,
            vcs_broker.PROPOSE_VERBS, *credential_proxy.ROLE_VCS_VERBS.values(),
        ):
            self.assertEqual([], sorted(verb for verb in verbs if "switch" in verb))
        self.assert_nothing_ran()

    def test_the_exec_tier_does_not_serve_the_route(self):
        for method in ("POST", "GET"):
            self.assertFalse(credential_proxy.exec_pod_serves(method, credential_proxy.AUTOMERGE_SWITCH_PATH))
        handler = self._handler(self.BODY, credential_proxy.CALLER_ROLE_CHAT, self.broker)
        with mock.patch.object(CredentialProxyHandler, "broker_role", credential_proxy.EXEC_ROLE, create=True):
            self.assertTrue(handler._exec_pod_refuses("POST", handler.principal))
        self.assertEqual([(HTTPStatus.NOT_FOUND, {"status": "not_found"})], handler.replies)

    # -- it takes only repo, kind, environment and state ------------------

    def test_a_body_that_is_not_the_four_fields_is_refused_with_no_forge_call(self):
        bodies = [{**self.BODY, field: value} for field, value in (
            ("branch", "platform-agent/automerge-switch-off-no-pdb-dev-20261111000000"), ("number", 7),
            ("revision", "a" * 40), ("source", "platform-agent/x"), ("repository", self.REPOSITORY),
        )]
        bodies += [{key: value for key, value in self.BODY.items() if key != field} for field in self.BODY]
        bodies += [{**self.BODY, field: value} for field in self.BODY for value in (7, None, ["x"], {"a": "b"})]
        bodies += [{**self.BODY, field: value} for field, value in (
            ("kind", "other"), ("state", "ON"), ("state", "toggle"), ("environment", "Dev"), ("environment", "dev eu"),
            ("environment", "x" * 64), ("repo", ""),
        )]
        bodies += [{}, ["on"], "on", b"{", b"x" * 2048, json.dumps({**self.BODY, "pad": "x" * 1024}).encode()]
        for body in bodies:
            with self.subTest(body=body):
                status, payload = self._post(body)
                self.assertEqual(HTTPStatus.BAD_REQUEST, status, payload)
        self.assert_nothing_ran()

    def test_a_body_over_the_limit_is_refused_though_its_fields_are_good(self):
        # Trailing spaces keep the JSON good, so only the size is wrong.
        body = json.dumps(self.BODY).encode()
        fits = body + b" " * (credential_proxy.AUTOMERGE_SWITCH_MAX_REQUEST_BYTES - len(body))
        self.assertEqual(HTTPStatus.OK, self._post(fits)[0])
        self.runs.clear()
        self.assertEqual((HTTPStatus.BAD_REQUEST, {"error": "invalid request size"}), self._post(fits + b" "))
        self.assert_nothing_ran()

    def test_a_refused_field_is_answered_with_the_code_of_the_operation(self):
        status, payload = self._post({**self.BODY, "branch": "platform-agent/marker"})
        self.assertEqual((HTTPStatus.BAD_REQUEST, vcs_broker.SWITCH_RUN_REQUEST_CODE), (status, payload["code"]))
        self.assertNotIn("marker", json.dumps(payload))

    # -- the dial and write-mode gates stay as they are -------------------

    def test_with_the_dial_switch_off_the_answer_is_the_dial_routes(self):
        def dial_route():
            handler = self._handler({"level": vcs_broker.DIAL_PROPOSE}, credential_proxy.CALLER_ROLE_CHAT, None)
            handler._handle_dial_post(handler.principal)
            return handler.replies[0]

        for value in ("off", "", "true"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {vcs_broker.DIAL_ENV: value}):
                answer = self._post()
                self.assertEqual((HTTPStatus.CONFLICT, "DIAL_OFF"), (answer[0], answer[1]["code"]))
                self.assertEqual(dial_route(), answer)
        self.assert_nothing_ran()

    def test_write_mode_none_gets_the_answer_of_the_dispatch_for_proposal_close(self):
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=lambda: self.spent.append("list")):
            for case, environ, level in (
                ("the env says none", {vcs_broker.WRITE_MODE_ENV: "none"}, vcs_broker.DIAL_PROPOSE),
                ("a misspelt env", {vcs_broker.WRITE_MODE_ENV: "nope"}, vcs_broker.DIAL_PROPOSE),
                ("the dial at Explain", {}, vcs_broker.DIAL_EXPLAIN),
            ):
                with self.subTest(case=case), mock.patch.dict(os.environ, environ):
                    vcs_broker.set_dial_level(level)
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                        answer = self._post()
                        expected = self._dispatch("proposal-close", {"repository": self.REPOSITORY, "number": 7})
                    self.assertEqual(expected, answer)
                    self.assertEqual((HTTPStatus.FORBIDDEN, "WRITE_MODE_NONE"), (answer[0], answer[1]["code"]))
                    self.assertEqual(credential_proxy.RULE_VCS_WRITE_MODE, answer[1]["rule"])
                    self.assertEqual(case != "the env says none", "detail" in answer[1])
                    self.assertTrue(any("switch run refused by the write mode" in line for line in logs.output))
        self.assert_nothing_ran()

    def test_the_state_on_is_refused_below_the_auto_merge_level(self):
        on, off = {**self.AUDIT_BODY, "state": "on"}, {**self.AUDIT_BODY, "state": "off"}
        vcs_broker.set_dial_level(vcs_broker.DIAL_PROPOSE)
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=lambda: self.spent.append("list")):
            replies, audits = self._audited(on)
        self.assertEqual([(HTTPStatus.FORBIDDEN, credential_proxy.AUTOMERGE_SWITCH_LEVEL_REFUSAL)], replies)
        self.assertEqual("DIAL_AUTOMERGE_OFF", replies[0][1]["code"])
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual(["WARNING:credential-proxy:switch run refused: the state on needs the dial at Auto-merge"], self.warned)
        self.assert_nothing_ran()
        # The state `off` at the same level, and the state `on` at Auto-merge, reach the operation.
        for level, body in ((vcs_broker.DIAL_PROPOSE, off), (vcs_broker.DIAL_AUTOMERGE, on)):
            with self.subTest(level=level, state=body["state"]):
                vcs_broker.set_dial_level(level)
                self.runs.clear()
                replies, audits = self._audited(body)
                self.assertEqual([(HTTPStatus.OK, self.answer)], replies)
                self.assertEqual([body], self.runs)
                self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_SUCCESS)
        self.assertEqual([], self.spent)

    def test_a_broker_with_no_version_control_gets_the_answer_of_the_dispatch(self):
        answer = self._post(vcs=None)
        self.assertEqual(self._dispatch("proposal-close", {"repository": self.REPOSITORY}, vcs=None), answer)
        self.assertEqual((HTTPStatus.NOT_FOUND, "VCS_UNAVAILABLE"), (answer[0], answer[1]["code"]))

    def test_a_repository_that_the_install_does_not_manage_is_refused_as_the_dispatch_refuses_it(self):
        for case, repository, status, code in (
            ("not on the managed list", "https://github.com/acme/not-ours", HTTPStatus.FORBIDDEN, "REPOSITORY_NOT_MANAGED"),
            ("a host with no forge here", "https://git.example.invalid/acme/infra", HTTPStatus.NOT_IMPLEMENTED, "FORGE_UNSUPPORTED"),
        ):
            with self.subTest(case=case):
                answer = self._post({**self.BODY, "repo": repository})
                self.assertEqual((status, code), (answer[0], answer[1]["code"]))
                self.assertEqual(self._dispatch("proposal-close", {"repository": repository, "number": 7}), answer)
        self.assert_nothing_ran()

    def test_a_project_repository_and_an_unreadable_list_are_refused(self):
        with mock.patch.object(credential_proxy, "project_repositories", return_value=self.MANAGED), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, payload = self._post()
        self.assertEqual((HTTPStatus.FORBIDDEN, "REPOSITORY_NOT_MANAGED"), (status, payload["code"]))
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=OSError("unmounted")), \
                mock.patch.object(CredentialProxyHandler, "metrics", mock.Mock(), create=True), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, payload = self._post()
        self.assertEqual(
            (HTTPStatus.SERVICE_UNAVAILABLE, "MANAGED_REPOSITORIES_UNAVAILABLE"), (status, payload["code"])
        )
        self.assert_nothing_ran()

    def test_the_gates_of_today_pass_a_good_request_to_the_operation(self):
        self.assertEqual((HTTPStatus.OK, self.answer), self._post())
        self.assertEqual([self.BODY], self.runs)
        self.assertEqual([], self.spent)

    # -- no profile gets proposal-close or branch-delete ------------------

    def test_each_role_but_chat_is_refused_before_the_body_is_read(self):
        others = [role for role in credential_proxy.CALLER_ROLES if role != credential_proxy.CALLER_ROLE_CHAT]
        for role in (
            credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_MCP,
            credential_proxy.CALLER_ROLE_CURATOR,
        ):
            self.assertIn(role, others)
        for role in (*others, "", None):
            with self.subTest(role=role), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                handler = self._handler(self.BODY, role, self.broker)
                handler._handle_automerge_switch_post(handler.principal)
                status, payload = handler.replies[0]
                self.assertEqual((HTTPStatus.FORBIDDEN, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))
                self.assertEqual(0, handler.rfile.tell(), "the body was read")
                self.assertTrue(any("refused a switch run from role=" in line for line in logs.output))
        self.assert_nothing_ran()

    def test_the_role_table_refuses_each_role_but_chat(self):
        for role in credential_proxy.CALLER_ROLES:
            handler = self._handler(self.BODY, role, self.broker)
            handler.command = "POST"
            with self.subTest(role=role):
                if role == credential_proxy.CALLER_ROLE_CHAT:
                    self.assertTrue(handler._role_permits(handler.principal))
                    continue
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    self.assertFalse(handler._role_permits(handler.principal))
                self.assertEqual("CALLER_ROLE_FORBIDDEN", handler.replies[0][1]["code"])

    def test_no_role_gained_a_verb_of_the_version_control_route(self):
        self.assertEqual(
            {
                credential_proxy.CALLER_ROLE_MCP: frozenset({"proposal-view"}),
                credential_proxy.CALLER_ROLE_CURATOR: frozenset({"snapshot"}),
                credential_proxy.CALLER_ROLE_PROFILE: frozenset({
                    "capabilities", "clone", "proposal-view", "proposal-list", "proposal-commits", "branch-view",
                    "identity", "issue-list", "issue-view", "publish", "proposal-create", "proposal-update",
                }),
            },
            credential_proxy.ROLE_VCS_VERBS,
        )
        for role in (credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_MCP, credential_proxy.CALLER_ROLE_CURATOR):
            for verb in ("proposal-close", "branch-delete"):
                self.assertFalse(credential_proxy.vcs_verb_permitted(role, verb), (role, verb))

    # -- the run, its log line and its errors -----------------------------

    def test_the_handler_writes_no_line_of_a_run_but_its_audit_record(self):
        # The operation logs each close itself, right behind the close: one place logs.
        self.answer["switch"]["closed"] = [{"number": 7}, {"number": 12}]
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            self.assertEqual((HTTPStatus.OK, self.answer), self._post())
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertTrue(hasattr(logs.records[0], credential_proxy.AUDIT_EXTRA_KEY))

    def test_an_unreadable_managed_list_counts_as_a_failure_of_version_control(self):
        path = credential_proxy.AUTOMERGE_SWITCH_PATH
        self.assertEqual(path, credential_proxy._endpoint_label(path))
        self.assertEqual(credential_proxy.BROKER_FAILURE_VCS_FAILED, credential_proxy._route_failure_kind(path))
        self.assertEqual(credential_proxy.BROKER_FAILURE_VCS_FAILED, credential_proxy._broker_failure_kind(path, "502"))
        self.assertIsNone(credential_proxy._broker_failure_kind(path, "503"))
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=OSError("unmounted")), \
                mock.patch.object(CredentialProxyHandler, "metrics", mock.Mock(), create=True) as metrics, \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, self._post()[0])
        metrics.record_failure.assert_called_once_with(credential_proxy.BROKER_FAILURE_VCS_FAILED)

    # -- one audit record for each request --------------------------------

    AUDIT_BODY = {"repo": "https://github.com/acme/infra", "kind": "no-pdb", "environment": "audit-marker", "state": "off"}

    def _audited(self, body=None, role=credential_proxy.CALLER_ROLE_CHAT, vcs="the broker", change=None):
        """One request: its answers, and each tool-execution audit record that it wrote with its log line."""
        handler = self._handler(self.AUDIT_BODY if body is None else body, role, self.broker if vcs == "the broker" else vcs)
        handler._busy = lambda exc, before_admission=False: None
        if change is not None:
            change(handler)
        with mock.patch.object(CredentialProxyHandler, "metrics", mock.Mock(), create=True) as metrics, \
                self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            handler._handle_automerge_switch_post(handler.principal)
        metrics.record_vcs.assert_not_called()
        self.warned = [line for line in logs.output if line.startswith("WARNING")]
        key = credential_proxy.AUDIT_EXTRA_KEY
        return handler.replies, [(record.getMessage(), getattr(record, key)) for record in logs.records if hasattr(record, key)]

    def assert_one_audit(self, audits, outcome):
        """Exactly one record: the fixed tool and label, the audit word of `outcome`, nothing of the request."""
        self.assertEqual(1, len(audits), audits)
        message, audit = audits[0]
        self.assertEqual(
            ("tool_execution_audit", "vcs", "automerge-switch", credential_proxy.VCS_AUDIT_STATUSES[outcome]),
            (audit["event_type"], audit["tool"], audit["subcommand"], audit["status"]),
        )
        self.assertEqual(f"vcs request_id={audit['request_id']} verb=automerge-switch outcome={outcome}", message)
        text = (message + json.dumps(audit)).lower()
        for word in ("acme", "github.com", "no-pdb", "audit-marker", credential_proxy.AUTOMERGE_SWITCH_PATH, "marker"):
            self.assertNotIn(word, text)

    def test_a_good_run_writes_one_completed_audit_record(self):
        self.answer["switch"]["closed"] = [{"number": 7}]
        replies, audits = self._audited()
        self.assertEqual([HTTPStatus.OK], [status for status, _ in replies])
        self.assertEqual([self.AUDIT_BODY], self.runs)
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_SUCCESS)

    def test_a_role_refusal_writes_one_blocked_audit_record(self):
        for role in (credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SHELL, "", None):
            with self.subTest(role=role):
                replies, audits = self._audited(role=role)
                self.assertEqual([HTTPStatus.FORBIDDEN], [status for status, _ in replies])
                self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assert_nothing_ran()

    def test_a_refused_body_writes_one_audit_record(self):
        # A body that is not the four fields is a refusal of the fixed operation. A body
        # that the broker cannot read is an error, as the version-control dispatch counts it.
        encoded = json.dumps(self.AUDIT_BODY).encode()
        for case, body, outcome in (
            ("a field more", {**self.AUDIT_BODY, "branch": "platform-agent/marker"}, credential_proxy.TOOL_STATUS_BLOCKED),
            ("a field less", {"repo": "https://github.com/acme/infra"}, credential_proxy.TOOL_STATUS_BLOCKED),
            ("an unknown kind", {**self.AUDIT_BODY, "kind": "marker"}, credential_proxy.TOOL_STATUS_BLOCKED),
            ("no JSON", b"{", credential_proxy.TOOL_STATUS_ERROR),
            ("over the limit", encoded + b" " * 1024, credential_proxy.TOOL_STATUS_ERROR),
        ):
            with self.subTest(case=case):
                replies, audits = self._audited(body)
                self.assertEqual([HTTPStatus.BAD_REQUEST], [status for status, _ in replies])
                self.assert_one_audit(audits, outcome)
        self.assert_nothing_ran()

    def test_each_gate_writes_one_blocked_audit_record(self):
        def gated(case):
            replies, audits = self._audited()
            self.assertEqual(1, len(replies), case)
            self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_BLOCKED)
            return replies[0][1]["code"]

        with mock.patch.dict(os.environ, {vcs_broker.DIAL_ENV: "off"}):
            self.assertEqual("DIAL_OFF", gated("the dial switch"))
        with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "none"}):
            self.assertEqual("WRITE_MODE_NONE", gated("the write mode"))
        vcs_broker.set_dial_level(vcs_broker.DIAL_EXPLAIN)
        self.assertEqual("WRITE_MODE_NONE", gated("the dial at Explain"))
        vcs_broker.set_dial_level(vcs_broker.DIAL_PROPOSE)
        with mock.patch.object(credential_proxy, "managed_repositories", return_value=frozenset()):
            self.assertEqual("REPOSITORY_NOT_MANAGED", gated("the managed list"))
        replies, audits = self._audited({**self.AUDIT_BODY, "repo": "https://git.example.invalid/acme/infra"})
        self.assertEqual("FORGE_UNSUPPORTED", replies[0][1]["code"])
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_BLOCKED)
        self.answer = PermissionError("not managed")
        replies, audits = self._audited()
        self.assertEqual("REPOSITORY_NOT_MANAGED", replies[0][1]["code"])
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual([], self.spent)

    def test_a_failure_writes_one_failed_audit_record(self):
        leaked = "https://x-access-token:ghs_" + "q" * 36 + "@github.com/acme/infra"
        for case, failure, status in (
            ("a refusal of the operation", providers.WorkspaceError("acme/infra has more", status=409, code="X"), HTTPStatus.CONFLICT),
            ("git failed", subprocess.CalledProcessError(128, ["git", "push"], "", leaked), HTTPStatus.BAD_GATEWAY),
            ("another error", ZeroDivisionError("acme/infra"), HTTPStatus.INTERNAL_SERVER_ERROR),
        ):
            with self.subTest(case=case):
                self.answer = failure
                replies, audits = self._audited()
                self.assertEqual([status], [answered for answered, _ in replies])
                self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)
        replies, audits = self._audited(vcs=None)
        self.assertEqual([HTTPStatus.NOT_FOUND], [answered for answered, _ in replies])
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)
        with mock.patch.object(credential_proxy, "managed_repositories", side_effect=OSError("unmounted")):
            replies, audits = self._audited()
        self.assertEqual([HTTPStatus.SERVICE_UNAVAILABLE], [answered for answered, _ in replies])
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)

    def test_a_busy_broker_and_a_caller_that_hung_up_each_write_one_audit_record(self):
        @contextlib.contextmanager
        def full(klass):
            raise credential_proxy.CommandSlotUnavailable("at the cap")
            yield  # pragma: no cover - a generator, never reached

        @contextlib.contextmanager
        def gone(klass):
            raise credential_proxy.CallerHungUp("the caller disconnected while queued")
            yield  # pragma: no cover - a generator, never reached

        for slot, outcome in ((full, credential_proxy.TOOL_STATUS_BUSY), (gone, credential_proxy.TOOL_STATUS_ABANDONED)):
            with self.subTest(outcome=outcome):
                replies, audits = self._audited(change=lambda handler: setattr(handler, "_request_slot", slot))
                self.assertEqual([], replies)
                self.assert_one_audit(audits, outcome)

    def test_a_body_that_does_not_arrive_writes_one_failed_audit_record(self):
        class Stalled:
            def read(self, size):
                raise TimeoutError("the body stalled")

        replies, audits = self._audited(change=lambda handler: setattr(handler, "rfile", Stalled()))
        self.assertEqual([], replies)
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)
        self.assertEqual(["WARNING:credential-proxy:switch run body not received type=TimeoutError"], self.warned)
        self.assert_nothing_ran()

    def test_a_body_of_deeply_nested_brackets_writes_one_failed_audit_record(self):
        nested = b"[" * credential_proxy.AUTOMERGE_SWITCH_MAX_REQUEST_BYTES
        replies, audits = self._audited(nested)
        self.assertEqual([HTTPStatus.BAD_REQUEST], [status for status, _ in replies])
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)
        # Whatever depth this interpreter takes: the error of a parser that ran too deep is a 400 too.
        with mock.patch.object(credential_proxy.json, "loads", side_effect=RecursionError("too deep")):
            replies, audits = self._audited()
        self.assertEqual([(HTTPStatus.BAD_REQUEST, {"error": "too deep"})], replies)
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)
        self.assert_nothing_ran()

    def test_an_error_in_front_of_the_request_slot_still_writes_its_audit_record(self):
        with mock.patch.object(vcs_broker, "dial_enabled", side_effect=RuntimeError("acme/infra")):
            replies, audits = self._audited()
        self.assertEqual([(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "switch run failed"})], replies)
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)
        self.assertEqual(["WARNING:credential-proxy:switch run error: RuntimeError"], self.warned)

        def cannot_answer(handler):
            def refuse(status, payload, headers=None):
                raise BrokenPipeError("the caller is gone")

            handler._json = refuse

        with mock.patch.object(vcs_broker, "write_mode", side_effect=RuntimeError("acme/infra")):
            replies, audits = self._audited(change=cannot_answer)
        self.assertEqual([], replies)
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)
        self.assert_nothing_ran()

    def test_an_outcome_word_outside_the_vocabulary_is_recorded_as_an_error(self):
        replies, audits = self._audited(
            change=lambda handler: setattr(handler, "_answer_automerge_switch", lambda principal: "acme/infra")
        )
        self.assertEqual([], replies)
        self.assert_one_audit(audits, credential_proxy.TOOL_STATUS_ERROR)

    def test_the_audit_record_holds_the_callers_principal_and_no_task_key(self):
        _, audits = self._audited()
        _, audit = audits[0]
        self.assertIn("system:serviceaccount:ns:agent", audit["principal"])
        self.assertEqual(credential_proxy.CLASS_INTERACTIVE, audit["class"])
        self.assertEqual([], [key for key in ("task", "jti", "profile", "tier", "trigger") if key in audit])

    def test_the_run_holds_the_request_slot_of_the_callers_class(self):
        held = []

        @contextlib.contextmanager
        def slot(klass):
            held.append(("in", klass, len(self.runs)))
            yield
            held.append(("out", klass, len(self.runs)))

        handler = self._handler(self.BODY, credential_proxy.CALLER_ROLE_CHAT, self.broker)
        handler._request_slot = slot
        handler._handle_automerge_switch_post(handler.principal)
        klass = credential_proxy.admission_class(credential_proxy.CALLER_ROLE_CHAT)
        self.assertEqual([("in", klass, 0), ("out", klass, 1)], held)
        self.assertEqual(HTTPStatus.OK, handler.replies[0][0])

    def test_a_refusal_of_the_operation_keeps_its_status_and_is_redacted(self):
        leaked = "remote: denied for ghp_" + "A" * 36
        self.answer = providers.WorkspaceError(leaked, status=409, code="SWITCH_RUN_LIST_INCOMPLETE", detail=leaked)
        status, payload = self._post()
        self.assertEqual((HTTPStatus.CONFLICT, "SWITCH_RUN_LIST_INCOMPLETE"), (status, payload["code"]))
        self.assertNotIn("ghp_", json.dumps(payload))
        self.assertIn("[REDACTED]", json.dumps(payload))

    def test_gits_stderr_goes_to_the_log_redacted_and_never_to_the_caller(self):
        leaked = "https://x-access-token:ghs_" + "q" * 36 + "@example.test/a/b"
        self.answer = subprocess.CalledProcessError(128, ["git", "push"], "", leaked)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, payload = self._post()
        self.assertEqual((HTTPStatus.BAD_GATEWAY, {"error": "switch run failed", "code": "GIT_FAILED"}), (status, payload))
        self.assertIn("switch run failed rc=128", "\n".join(logs.output))
        self.assertNotIn("ghs_" + "q" * 36, "\n".join(logs.output))

    def test_a_repository_that_the_credential_refuses_is_a_403(self):
        self.answer = PermissionError("not managed")
        status, payload = self._post()
        self.assertEqual((HTTPStatus.FORBIDDEN, "REPOSITORY_NOT_MANAGED"), (status, payload["code"]))

    def test_another_error_says_nothing_about_itself(self):
        self.answer = ZeroDivisionError("/etc/broker/private-key.pem line 3")
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, payload = self._post()
        self.assertEqual((HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "switch run failed"}), (status, payload))
        self.assertEqual(["WARNING:credential-proxy:switch run error: ZeroDivisionError"], logs.output)

    def test_a_broker_at_its_cap_answers_busy(self):
        busy = credential_proxy.CommandSlotUnavailable("at the cap")

        @contextlib.contextmanager
        def full(klass):
            raise busy
            yield  # pragma: no cover - a generator, never reached

        for case, before_admission in (("before admission", True), ("inside the operation", False)):
            with self.subTest(case=case), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                handler = self._handler(self.BODY, credential_proxy.CALLER_ROLE_CHAT, self.broker)
                answered = []
                handler._busy = lambda exc, before_admission=False: answered.append((exc, before_admission))
                if before_admission:
                    handler._request_slot = full
                else:
                    self.answer = busy
                handler._handle_automerge_switch_post(handler.principal)
                self.assertEqual(([(busy, before_admission)], []), (answered, handler.replies))

    def test_a_caller_that_hangs_up_while_queued_gets_no_answer(self):
        @contextlib.contextmanager
        def gone(klass):
            raise credential_proxy.CallerHungUp("the caller disconnected while queued")
            yield  # pragma: no cover - a generator, never reached

        handler = self._handler(self.BODY, credential_proxy.CALLER_ROLE_CHAT, self.broker)
        handler._request_slot = gone
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            handler._handle_automerge_switch_post(handler.principal)
        self.assertEqual(([], []), (handler.replies, self.runs))
        self.assertTrue(any("switch run abandoned" in line for line in logs.output))


class RolePermitsTest(unittest.TestCase):
    """The 403 that keeps each caller on its own routes."""

    def _handler(self, path, role):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = path
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=role
        )
        return handler, principal

    def test_the_teams_inbound_receiver_reaches_the_intake_by_post_alone(self):
        """ROUTE_ROLES admits the receiver under the intake's prefix, which also
        covers the pull (GET on the same path) and the receipts under it; the
        guard above the table holds it to POST on the exact path."""
        intake = credential_proxy.TEAMS_INBOUND_ROUTE
        role = credential_proxy.CALLER_ROLE_TEAMS_INBOUND
        handler, principal = self._handler(intake, role)
        handler.command = "POST"
        self.assertTrue(handler._role_permits(principal))
        self.assertEqual([], handler.replies)
        for command, path in (
            ("GET", intake),
            ("POST", intake + "/ack"),
            ("POST", intake + "/nack"),
            ("POST", "/v1/chat/api"),
            ("POST", "/v1/chat/teams/api"),
            ("GET", "/v1/exec"),
        ):
            with self.subTest(command=command, path=path):
                handler, principal = self._handler(path, role)
                handler.command = command
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    self.assertFalse(handler._role_permits(principal))
                status, payload = handler.replies[0]
                self.assertEqual((HTTPStatus.FORBIDDEN, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))
        # The chat role's own reach of the intake and the pull is unchanged.
        for command in ("GET", "POST"):
            handler, principal = self._handler(intake, credential_proxy.CALLER_ROLE_CHAT)
            handler.command = command
            self.assertTrue(handler._role_permits(principal))

    def test_the_teams_inbound_receiver_reaches_the_socket_connect_by_post_alone(self):
        """The receiver's second route: POST on the exact socket-connect path.
        The pull, the receipts, the outbound API, a GET of the new path and any
        longer path that starts with it all stay refused."""
        intake = credential_proxy.TEAMS_INBOUND_ROUTE
        connect = credential_proxy.TEAMS_SOCKET_ROUTE
        role = credential_proxy.CALLER_ROLE_TEAMS_INBOUND
        self.assertEqual(frozenset({intake, connect}), credential_proxy.TEAMS_INBOUND_ROLE_ROUTES)
        for path in (intake, connect):
            handler, principal = self._handler(path, role)
            handler.command = "POST"
            self.assertTrue(handler._role_permits(principal), path)
            self.assertEqual([], handler.replies)
        for command, path in (
            ("GET", connect),
            ("PUT", connect),
            ("DELETE", connect),
            ("POST", connect + "/"),
            ("POST", connect + "/amer"),
            ("POST", connect + "s"),
            ("POST", connect + "?geo=amer"),
            ("GET", intake),
            ("POST", intake + "/ack"),
            ("POST", intake + "/nack"),
            ("POST", "/v1/chat/teams/api"),
            ("POST", "/v1/chat/teams/"),
            ("POST", "/v1/chat/api"),
            ("POST", "/v1/chat/slack/api"),
            ("POST", "/v1/exec"),
        ):
            with self.subTest(command=command, path=path):
                handler, principal = self._handler(path, role)
                handler.command = command
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    self.assertFalse(handler._role_permits(principal))
                status, payload = handler.replies[0]
                self.assertEqual((HTTPStatus.FORBIDDEN, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))

    def test_the_socket_connect_admits_the_inbound_receiver_alone(self):
        """Only the receiver opens sockets: every other role is refused the
        connect call, the Teams consumer's roles included, which the intake,
        the pull and the outbound API admit."""
        connect = credential_proxy.TEAMS_SOCKET_ROUTE
        receiver = credential_proxy.CALLER_ROLE_TEAMS_INBOUND
        handler, principal = self._handler(connect, receiver)
        handler.command = "POST"
        self.assertTrue(handler._role_permits(principal))
        self.assertEqual([], handler.replies)
        refused = [role for role in credential_proxy.CALLER_ROLES if role != receiver]
        for role in (
            credential_proxy.CALLER_ROLE_CHAT,
            credential_proxy.CALLER_ROLE_A2A_CHAT,
            credential_proxy.CALLER_ROLE_SHELL,
            credential_proxy.CALLER_ROLE_PROFILE,
        ):
            self.assertIn(role, refused)
        for role in refused:
            for path in (connect, connect + "/amer"):
                with self.subTest(refused=role, path=path):
                    handler, principal = self._handler(path, role)
                    handler.command = "POST"
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                        self.assertFalse(handler._role_permits(principal))
                    status, payload = handler.replies[0]
                    self.assertEqual((HTTPStatus.FORBIDDEN, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))

    def test_the_socket_connect_stays_the_receivers_alone_where_the_a2a_gateway_serves_teams(self):
        """With the A2A gateway armed as the Teams consumer the other Teams
        routes admit the a2a-chat role as well; the connect call still admits
        neither consumer."""
        connect = credential_proxy.TEAMS_SOCKET_ROUTE
        consumer = credential_proxy._teams_route_roles(True)
        table = tuple(
            (prefix, consumer + (credential_proxy.CALLER_ROLE_TEAMS_INBOUND,))
            if prefix == credential_proxy.TEAMS_INBOUND_ROUTE
            else (prefix, consumer) if prefix == "/v1/chat/teams/" else (prefix, roles)
            for prefix, roles in credential_proxy.ROUTE_ROLES
        )
        with mock.patch.object(credential_proxy, "ROUTE_ROLES", table):
            for role in consumer:
                with self.subTest(refused=role):
                    # The consumer reaches its own routes and not this one.
                    handler, principal = self._handler("/v1/chat/teams/api", role)
                    handler.command = "POST"
                    self.assertTrue(handler._role_permits(principal))
                    handler, principal = self._handler(connect, role)
                    handler.command = "POST"
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                        self.assertFalse(handler._role_permits(principal))
                    self.assertEqual(HTTPStatus.FORBIDDEN, handler.replies[0][0])
            handler, principal = self._handler(connect, credential_proxy.CALLER_ROLE_TEAMS_INBOUND)
            handler.command = "POST"
            self.assertTrue(handler._role_permits(principal))

    def test_the_shell_cannot_reach_a_chat_route(self):
        handler, principal = self._handler(
            "/v1/chat/slack/api", credential_proxy.CALLER_ROLE_SHELL
        )
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertFalse(handler._role_permits(principal))
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("CALLER_ROLE_FORBIDDEN", payload["code"])

    def test_the_gateway_cannot_reach_an_exec_route(self):
        handler, principal = self._handler("/v1/exec", credential_proxy.CALLER_ROLE_CHAT)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertFalse(handler._role_permits(principal))
        self.assertEqual(HTTPStatus.FORBIDDEN, handler.replies[0][0])

    def test_each_caller_reaches_its_own(self):
        for path, role in (
            ("/v1/exec", credential_proxy.CALLER_ROLE_SHELL),
            ("/v1/chat/slack/api", credential_proxy.CALLER_ROLE_CHAT),
        ):
            with self.subTest(path=path):
                handler, principal = self._handler(path, role)
                self.assertTrue(handler._role_permits(principal))
                self.assertEqual([], handler.replies)

    def test_a_principal_with_no_role_reaches_everything_behind_the_null_authenticator(self):
        # The NullAuthenticator on a private socket: the handler's default.
        for path in ("/v1/exec", "/v1/chat/slack/api", "/healthz"):
            with self.subTest(path=path):
                handler, principal = self._handler(path, "")
                self.assertTrue(handler._role_permits(principal))
                self.assertEqual([], handler.replies)

    def test_a_principal_with_no_role_reaches_no_role_gated_route_behind_an_authenticator(self):
        # Behind an authenticator that authenticates, a principal with no role
        # reaches only routes no role is required for.
        for path, permitted in (("/v1/exec", False), ("/v1/chat/slack/api", False), ("/healthz", True)):
            with self.subTest(path=path):
                handler, principal = self._handler(path, "")
                handler.authenticator = mock.Mock(authenticates=True)
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING") if not permitted else contextlib.nullcontext():
                    self.assertEqual(permitted, handler._role_permits(principal))
                if not permitted:
                    self.assertEqual(HTTPStatus.FORBIDDEN, handler.replies[0][0])

    def test_an_authenticator_that_does_not_declare_authenticates_counts_as_authenticating(self):
        # The permissive branch needs authenticates=False said outright; a
        # wrapper or double without the attribute, or no authenticator, refuses
        # a principal with no role on a role-gated route.
        for authenticator in (types.SimpleNamespace(authenticate=lambda *_: None), None):
            with self.subTest(authenticator=authenticator):
                handler, principal = self._handler("/v1/exec", "")
                handler.authenticator = authenticator
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    self.assertFalse(handler._role_permits(principal))
                self.assertEqual(HTTPStatus.FORBIDDEN, handler.replies[0][0])

    def test_the_session_reaches_exec_and_nothing_else(self):
        handler, principal = self._handler("/v1/exec", credential_proxy.CALLER_ROLE_SESSION)
        self.assertTrue(handler._role_permits(principal))
        self.assertEqual([], handler.replies)
        for path in (
            "/v1/vcs/probe", "/v1/forge/refresh", "/v1/github/refresh",
            credential_proxy.API_RELAY_PREFIX + "monitoring.googleapis.com/v3/x",
            "/v1/chat/slack/api", "/v1/chat/api", "/v1/chat/a2a/events",
        ):
            with self.subTest(path=path):
                handler, principal = self._handler(path, credential_proxy.CALLER_ROLE_SESSION)
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    self.assertFalse(handler._role_permits(principal))
                status, payload = handler.replies[0]
                self.assertEqual(HTTPStatus.FORBIDDEN, status)
                self.assertEqual("CALLER_ROLE_FORBIDDEN", payload["code"])

    def test_session_kv_reaches_its_two_reports_by_post_alone(self):
        """The session-kv role's route list is the two routes that Session KV
        calls with its own token: POST on the dial route and POST on the
        track-record route, each on the exact path."""
        role = credential_proxy.CALLER_ROLE_SESSION_KV
        dial, track_record = credential_proxy.DIAL_PATH, credential_proxy.TRACK_RECORD_PATH
        self.assertEqual(("/v1/dial", "/v1/track-record"), (dial, track_record))
        self.assertEqual(frozenset({dial, track_record}), credential_proxy.SESSION_KV_ROLE_ROUTES)
        self.assertEqual("POST", credential_proxy.SESSION_KV_ROLE_METHOD)
        for path in (dial, track_record):
            with self.subTest(admitted=path):
                handler, principal = self._handler(path, role)
                handler.command = "POST"
                self.assertTrue(handler._role_permits(principal))
                self.assertEqual([], handler.replies)
                for command, other in (
                    ("GET", path),
                    ("PUT", path),
                    ("DELETE", path),
                    ("POST", path + "/"),
                    ("POST", path + "/more"),
                    ("POST", path + "s"),
                    ("POST", path + "?level=automerge"),
                ):
                    with self.subTest(command=command, path=other):
                        handler, principal = self._handler(other, role)
                        handler.command = command
                        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                            self.assertFalse(handler._role_permits(principal))
                        status, payload = handler.replies[0]
                        self.assertEqual((HTTPStatus.FORBIDDEN, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))

    def test_session_kv_is_refused_each_other_route(self):
        """Each route off its list is refused with the role refusal: the chat
        role's other routes (the chat relays, the MCP relay, the Pub/Sub
        relay), the exec, version-control and store routes, and a path that
        the table does not name, which every other role reaches."""
        role = credential_proxy.CALLER_ROLE_SESSION_KV
        for path in (
            "/v1/chat/slack/api",
            "/v1/chat/api",
            "/v1/chat/teams/api",
            "/v1/chat/teams/events",
            "/v1/chat/a2a/events",
            credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "gke",
            credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX + "pull",
            credential_proxy.watcher_policy.WATCHER_GCP_PREFIX + "x",
            "/v1/exec",
            credential_proxy.ADMISSION_PATH,
            "/v1/vcs/proposal-view",
            "/v1/vcs/proposal-create",
            "/v1/forge/refresh",
            "/v1/github/refresh",
            "/v1/feedback/submit",
            credential_proxy.API_RELAY_PREFIX + "monitoring.googleapis.com/v3/x",
            credential_proxy.AUDIT_REPORTS_PREFIX,
            credential_proxy.FINDINGS_PREFIX,
            credential_proxy.schedule_tool.SCHEDULE_ROUTE,
            "/v1/unknown",
            "/healthz",
        ):
            for command in ("POST", "GET"):
                with self.subTest(command=command, path=path):
                    handler, principal = self._handler(path, role)
                    handler.command = command
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                        self.assertFalse(handler._role_permits(principal))
                    status, payload = handler.replies[0]
                    self.assertEqual((HTTPStatus.FORBIDDEN, "CALLER_ROLE_FORBIDDEN"), (status, payload["code"]))

    def test_the_chat_role_keeps_each_route_it_had_beside_session_kv(self):
        """The new role changes nothing of the chat role: the two reports by
        any method that the table admitted, the chat relays, the MCP relay and
        the Pub/Sub relay."""
        chat = credential_proxy.CALLER_ROLE_CHAT
        for path in (
            credential_proxy.DIAL_PATH,
            credential_proxy.TRACK_RECORD_PATH,
            "/v1/chat/slack/api",
            "/v1/chat/api",
            "/v1/chat/teams/api",
            credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "gke",
            credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX + "pull",
        ):
            for command in ("POST", "GET"):
                with self.subTest(command=command, path=path):
                    handler, principal = self._handler(path, chat)
                    handler.command = command
                    self.assertTrue(handler._role_permits(principal))
                    self.assertEqual([], handler.replies)
        self.assertEqual(
            (chat, credential_proxy.CALLER_ROLE_SESSION_KV), credential_proxy.SESSION_KV_REPORT_ROLES
        )
        # No other role gained one of the two routes.
        for role in credential_proxy.CALLER_ROLES:
            if role in credential_proxy.SESSION_KV_REPORT_ROLES:
                continue
            for path in (credential_proxy.DIAL_PATH, credential_proxy.TRACK_RECORD_PATH):
                with self.subTest(refused=role, path=path):
                    handler, principal = self._handler(path, role)
                    handler.command = "POST"
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                        self.assertFalse(handler._role_permits(principal))
                    self.assertEqual(HTTPStatus.FORBIDDEN, handler.replies[0][0])


class CredentialReachTest(unittest.TestCase):
    """The startup diagnostic for a token that reaches further than the install."""

    def _broker(self, answer):
        forge = mock.Mock(hosts=("gitlab.example.com",))
        forge.name = "gitlab"
        broker = mock.Mock()
        broker.registry.forges = [forge]
        if isinstance(answer, Exception):
            broker.credential_reach.side_effect = answer
        else:
            broker.credential_reach.return_value = answer
        return broker

    def test_unmanaged_repositories_the_token_reaches_are_named(self):
        broker = self._broker((["acme/infra", "acme/payroll", "team/secret"], False))
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"gitlab:gitlab.example.com/acme/infra"}),
        ), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            credential_proxy.warn_on_credential_reach(broker)
        line = "\n".join(logs.output)
        self.assertIn("reaches 2 repositories this install does not manage", line)
        self.assertIn("acme/payroll, team/secret", line)
        self.assertNotIn("acme/infra,", line)

    def test_a_token_that_reaches_only_managed_repositories_is_quiet(self):
        broker = self._broker((["acme/infra"], False))
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"gitlab:gitlab.example.com/acme/infra"}),
        ), self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
            credential_proxy.warn_on_credential_reach(broker)

    def test_a_token_that_reaches_nothing_is_named_not_reassured(self):
        # Review: an empty membership logged "reaches 0 repositories, all of
        # them managed" at INFO, for a token that cannot reach the managed
        # repositories either.
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"gitlab:gitlab.example.com/acme/infra"}),
        ), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            credential_proxy.warn_on_credential_reach(self._broker(([], False)))
        self.assertIn("reaches no repositories at all", "\n".join(logs.output))

    def test_an_all_managed_count_cut_short_says_at_least(self):
        # Review: the "at least" the unmanaged branch carries was dropped on
        # the all-managed one, the branch that reassures.
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"gitlab:gitlab.example.com/acme/infra"}),
        ), self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            credential_proxy.warn_on_credential_reach(self._broker((["acme/infra"], True)))
        self.assertIn("reaches at least 1 repositories, all of them managed", "\n".join(logs.output))

    def test_an_unreachable_forge_logs_the_reason_not_only_the_type(self):
        # Review round 2: a TLS or DNS failure logged as `type=WorkspaceError`
        # alone left the operator nothing to act on.
        refusal = providers.WorkspaceError(
            "x", status=502, code="FORGE_CALL_FAILED",
            detail="the forge's TLS certificate is not trusted by this image",
        )
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            credential_proxy.warn_on_credential_reach(self._broker(refusal))
        self.assertIn("TLS certificate is not trusted", "\n".join(logs.output))

    def test_a_missing_token_logs_its_reason_and_code(self):
        # Review (#2439): the token-file refusal carries no detail, and the
        # log line read `type=WorkspaceError` alone for the routine case of
        # a Secret not mounted yet.
        refusal = providers.WorkspaceError(
            "the forge credential for gitlab.com could not be read: FileNotFoundError",
            status=503, code="FORGE_CREDENTIAL_UNAVAILABLE",
        )
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            credential_proxy.warn_on_credential_reach(self._broker(refusal))
        out = "\n".join(logs.output)
        self.assertIn("FORGE_CREDENTIAL_UNAVAILABLE", out)
        self.assertIn("could not be read: FileNotFoundError", out)

    def test_a_forge_that_cannot_say_or_cannot_answer_never_raises(self):
        credential_proxy.warn_on_credential_reach(self._broker(None))
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            credential_proxy.warn_on_credential_reach(self._broker(RuntimeError("down")))
        self.assertIn("could not ask what the gitlab credential", "\n".join(logs.output))


class ManagedRepositoryGateTest(unittest.TestCase):
    """The broker answers "is this a repository we act on" for itself."""

    def _handler(self):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        return handler

    def test_a_registration_on_one_forge_does_not_admit_the_same_path_on_another(self):
        # Two forges can each have an `acme/infra`; the key carries the
        # provider and the host.
        github = mock.Mock(hosts=("github.com",))
        github.name = "github"
        other = mock.Mock(hosts=("git.example.test",))
        other.name = "gitlab"
        with mock.patch.object(
            credential_proxy, "managed_repositories",
            return_value=frozenset({"github:github.com/acme/infra"}),
        ):
            self.assertTrue(credential_proxy.repository_is_managed("acme/infra", github))
            self.assertFalse(credential_proxy.repository_is_managed("acme/infra", other))

    def test_an_entry_typed_for_another_provider_admits_nothing_on_this_one(self):
        # Review finding: keyed by host alone, a `managed_repos` entry typed
        # `GitHub` or `gitlab` but naming github.com passed the gate, and the
        # refresh minted a write token for it. Only `type: github` ever counted.
        import gitops_workspace

        github = mock.Mock(hosts=("github.com",))
        github.name = "github"
        entries = [
            {"type": "GitHub", "url": "https://github.com/acme/secret"},
            {"type": "gitlab", "url": "https://github.com/acme/other"},
        ]
        with mock.patch.object(gitops_workspace, "get_managed_repo_entries", return_value=entries), \
                mock.patch.object(credential_proxy, "_managed_repository_cache", None):
            self.assertFalse(credential_proxy.repository_is_managed("acme/secret", github))
            self.assertFalse(credential_proxy.repository_is_managed("acme/other", github))

    def test_the_gate_admits_the_broker_column_of_the_served_forges_table(self):
        # tests/data/served_forge_keys.json: the forges built from each row's
        # configuration, and the managed list read through the gate. The
        # gateway is held to the gateway column of the same rows
        # (a2a/memory/served_forges_test.go) and the operator's served_forges
        # value to served, so a forge the broker isn't handed is a repository
        # neither side counts.
        import gitops_workspace

        path = Path(__file__).resolve().parents[3] / "tests" / "data" / "served_forge_keys.json"
        cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
        self.assertGreaterEqual(len(cases), 6)
        for case in cases:
            with self.subTest(case["name"]), tempfile.TemporaryDirectory() as tmp:
                environment = {}
                if case["forges"] is not None:
                    config = Path(tmp) / "vcs-forges.json"
                    config.write_text(json.dumps({"forges": case["forges"]}), encoding="utf-8")
                    environment["VCS_FORGES_CONFIG"] = str(config)
                with mock.patch.dict(os.environ, environment):
                    if case["forges"] is None:
                        os.environ.pop("VCS_FORGES_CONFIG", None)
                    registry = credential_proxy.providers.Registry()
                served = sorted({f"{forge.name}:{forge.hosts[0]}" for forge in registry.forges})
                if case["served"] is not None:
                    self.assertEqual(case["served"], served)
                with mock.patch.object(gitops_workspace, "get_managed_repo_entries", return_value=case["entries"]), \
                        mock.patch.object(gitops_workspace, "github_host", return_value=case["github_host"]), \
                        mock.patch.object(credential_proxy, "_managed_repository_cache", None), \
                        mock.patch.object(credential_proxy, "forge_registry", return_value=registry), \
                        self.assertNoLogs(credential_proxy.LOGGER, level="ERROR"):
                    listed = credential_proxy.managed_repositories()
                    paths = {key.split("/", 1)[1] for key in listed if "/" in key}
                    admitted = sorted(
                        credential_proxy._repository_key(repo, forge)
                        for forge in registry.forges
                        for repo in paths
                        if credential_proxy.repository_is_managed(repo, forge)
                    )
                self.assertEqual(case["broker"], admitted)

    def test_a_provider_this_install_did_not_build_is_refused_not_defaulted(self):
        # Review finding: an unknown provider used to fall back to the one
        # forge's list.
        executor = CommandExecutor.__new__(CommandExecutor)
        with mock.patch.object(executor, "_forge_helper", return_value="/x"), \
                mock.patch.object(
                    credential_proxy, "managed_repositories",
                    return_value=frozenset({"github:github.com/acme/infra"}),
                ):
            with self.assertRaises(PermissionError):
                executor.refresh_forge_credential("gitlab", "acme/infra")

    def test_a_bare_path_with_no_one_forge_to_mean_is_refused_as_unreadable(self):
        handler = self._handler()
        registry = mock.Mock(default=None)
        with mock.patch.object(credential_proxy, "forge_registry", return_value=registry), \
                mock.patch.object(
                    credential_proxy, "managed_repositories",
                    return_value=frozenset({"github:github.com/acme/infra"}),
                ), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertFalse(handler._repository_is_permitted("acme/infra"))
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual("MANAGED_REPOSITORIES_UNAVAILABLE", payload["code"])

    def test_a_managed_repository_passes_silently(self):
        handler = self._handler()
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            self.assertTrue(handler._repository_is_permitted("gke-labs/kube-agents"))
        self.assertEqual([], handler.replies)

    def test_an_unmanaged_repository_is_refused(self):
        handler = self._handler()
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=False):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertFalse(handler._repository_is_permitted("attacker/exfil"))
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", payload["code"])

    def test_an_unreadable_list_refuses_rather_than_allows(self):
        # Fail closed: the alternative spends the installation token on a
        # repository nobody has said the agent manages.
        handler = self._handler()
        with mock.patch.object(
            credential_proxy, "repository_is_managed", side_effect=RuntimeError("no kubectl")
        ):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertFalse(handler._repository_is_permitted("gke-labs/kube-agents"))
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual("MANAGED_REPOSITORIES_UNAVAILABLE", payload["code"])

    def test_the_comparison_ignores_case(self):
        with mock.patch.object(
            credential_proxy, "managed_repositories", return_value=frozenset({"github:github.com/gke-labs/kube-agents"})
        ):
            self.assertTrue(credential_proxy.repository_is_managed("GKE-Labs/Kube-Agents"))
            self.assertFalse(credential_proxy.repository_is_managed("gke-labs/other"))


class BuildAuthenticatorTest(unittest.TestCase):
    def test_the_a2a_chat_audience_confers_its_own_role(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE": "aud-a2a",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(
            authenticator.audience_roles,
            {
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE: credential_proxy.CALLER_ROLE_SHELL,
                "aud-chat": credential_proxy.CALLER_ROLE_CHAT,
                "aud-a2a": credential_proxy.CALLER_ROLE_A2A_CHAT,
                # Session KV's audience is a fixed value of the broker, on
                # every serviceaccount broker (SessionKVAudienceTest).
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE: credential_proxy.CALLER_ROLE_SESSION_KV,
            },
        )

    def test_without_the_chat_split_the_broker_refuses_to_start(self):
        # One audience would confer no role; under serviceaccount auth the
        # broker refuses to start instead, whatever other audiences are set.
        base = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        }
        for extra in (
            {},
            {"CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE": "aud-a2a"},
            {"CREDENTIAL_PROXY_SESSION_AUDIENCE": "aud-session"},
            {"CREDENTIAL_PROXY_CHAT_AUDIENCE": "  "},
        ):
            with self.subTest(extra=extra):
                with mock.patch.dict(os.environ, {**base, **extra}, clear=True):
                    with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_CHAT_AUDIENCE"):
                        credential_proxy.build_authenticator()

    def test_an_a2a_chat_audience_equal_to_the_chat_audience_is_refused_with_a_warning(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE": "aud-chat",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                authenticator = credential_proxy.build_authenticator()
        self.assertNotIn(credential_proxy.CALLER_ROLE_A2A_CHAT, authenticator.audience_roles.values())
        self.assertTrue(any("CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE" in line for line in logs.output))

    def test_the_default_is_the_null_authenticator(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsInstance(
                credential_proxy.build_authenticator(), credential_proxy.NullAuthenticator
            )

    def test_serviceaccount_mode_needs_an_allowlist(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(RuntimeError):
                credential_proxy.build_authenticator()

    def test_serviceaccount_mode_needs_an_api_server(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(ValueError):
                credential_proxy.build_authenticator()

    def test_an_unknown_mode_is_refused_rather_than_ignored(self):
        # A typo must not silently degrade to "no authentication".
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_AUTH_MODE": "servicaccount"}, clear=True
        ):
            with self.assertRaises(RuntimeError):
                credential_proxy.build_authenticator()

    def test_serviceaccount_mode_builds_the_verifier(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent, ",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertIsInstance(authenticator, credential_proxy.ServiceAccountAuthenticator)
        self.assertEqual(
            frozenset({"system:serviceaccount:ns:agent"}), authenticator.allowed_callers
        )
        # Every audience confers a role.
        self.assertTrue(all(authenticator.audience_roles.values()))

    def test_a_chat_audience_splits_the_two_callers_by_role(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "kubeagents-credential-proxy-chat",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(
            {
                "kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL,
                "kubeagents-credential-proxy-chat": credential_proxy.CALLER_ROLE_CHAT,
                "kubeagents-credential-proxy-session-kv": credential_proxy.CALLER_ROLE_SESSION_KV,
            },
            authenticator.audience_roles,
        )

    def test_a_chat_audience_equal_to_the_shell_one_is_not_a_split(self):
        # Setting both to the same string cannot separate anything, and taking
        # it at face value would map one audience onto two roles.
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "kubeagents-credential-proxy",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_CHAT_AUDIENCE"):
                credential_proxy.build_authenticator()

    def test_the_session_audience_confers_its_own_role(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_SESSION_AUDIENCE": "aud-session",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(
            authenticator.audience_roles,
            {
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE: credential_proxy.CALLER_ROLE_SHELL,
                "aud-chat": credential_proxy.CALLER_ROLE_CHAT,
                "aud-session": credential_proxy.CALLER_ROLE_SESSION,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE: credential_proxy.CALLER_ROLE_SESSION_KV,
            },
        )


    def test_a_session_audience_equal_to_another_is_refused_with_a_warning(self):
        for clash in (credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE, "aud-chat"):
            environment = {
                "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
                "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
                "KUBERNETES_SERVICE_HOST": "10.0.0.1",
                "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
                "CREDENTIAL_PROXY_SESSION_AUDIENCE": clash,
            }
            with self.subTest(clash=clash):
                with mock.patch.dict(os.environ, environment, clear=True):
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                        authenticator = credential_proxy.build_authenticator()
                self.assertNotIn(credential_proxy.CALLER_ROLE_SESSION, authenticator.audience_roles.values())
                self.assertTrue(any("CREDENTIAL_PROXY_SESSION_AUDIENCE" in line for line in logs.output))

    def test_the_session_callers_are_read_from_the_environment(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent,system:serviceaccount:ns:agent-a2a-session",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_SESSION_AUDIENCE": "aud-session",
            "CREDENTIAL_PROXY_SESSION_CALLERS": " system:serviceaccount:ns:agent-a2a-session , ",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(
            frozenset({"system:serviceaccount:ns:agent-a2a-session"}),
            authenticator.session_callers,
        )

    def test_a_session_audience_without_session_callers_warns(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_SESSION_AUDIENCE": "aud-session",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset(), authenticator.session_callers)
        self.assertTrue(any("CREDENTIAL_PROXY_SESSION_CALLERS" in line for line in logs.output))


class A2AChatCallerEnvironmentTest(unittest.TestCase):
    """CREDENTIAL_PROXY_A2A_CHAT_CALLERS reaches the authenticator, and its absence says so."""

    BASE = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent,system:serviceaccount:ns:agent-a2a-gateway",
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
        "CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE": "aud-a2a-chat",
    }

    def test_the_a2a_chat_callers_are_read_from_the_environment(self):
        environment = dict(self.BASE, CREDENTIAL_PROXY_A2A_CHAT_CALLERS=" system:serviceaccount:ns:agent-a2a-gateway , ")
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(
            frozenset({"system:serviceaccount:ns:agent-a2a-gateway"}),
            authenticator.a2a_chat_callers,
        )

    def test_an_a2a_chat_audience_without_a2a_chat_callers_warns(self):
        with mock.patch.dict(os.environ, dict(self.BASE), clear=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset(), authenticator.a2a_chat_callers)
        self.assertTrue(any("CREDENTIAL_PROXY_A2A_CHAT_CALLERS" in line for line in logs.output))


class MCPCallerBindingTest(unittest.TestCase):
    """The mcp role is bound to the MCP pod's ServiceAccount in both directions.

    The session binding's shape (SessionCallerBindingTest), with one
    difference: no mcp callers named means the mcp audience confers nothing,
    rather than the audience alone deciding.
    """

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    WATCHER = "kubeagents-credential-proxy-watcher"
    MCP = "kubeagents-credential-proxy-mcp"
    AGENT = "system:serviceaccount:kubeagents-system:agent"
    MCP_SA = "system:serviceaccount:kubeagents-system:agent-a2a-mcp"

    def _authenticator(self, mcp_callers=frozenset({MCP_SA})):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.WATCHER: credential_proxy.CALLER_ROLE_WATCHER,
                self.MCP: credential_proxy.CALLER_ROLE_MCP,
            },
            allowed_callers=frozenset({self.AGENT, self.MCP_SA}),
            mcp_callers=mcp_callers,
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

    def _review(self, username, audience):
        return {
            "status": {
                "authenticated": True,
                "audiences": [audience],
                "user": {"username": username, "uid": "sa-uid", "groups": []},
            }
        }

    def test_an_mcp_caller_presenting_any_other_audience_is_refused(self):
        for audience in (self.SHELL, self.CHAT, self.WATCHER):
            with self.subTest(audience=audience):
                with self.assertRaisesRegex(
                    credential_proxy.AuthenticationError, "only the mcp audience"
                ):
                    self._authenticator()._principal_from(self._review(self.MCP_SA, audience))

    def test_an_mcp_caller_presenting_the_mcp_audience_is_the_mcp_role(self):
        principal = self._authenticator()._principal_from(self._review(self.MCP_SA, self.MCP))
        self.assertEqual(credential_proxy.CALLER_ROLE_MCP, principal.role)

    def test_another_caller_presenting_the_mcp_audience_is_refused(self):
        with self.assertRaisesRegex(
            credential_proxy.AuthenticationError, "only for mcp callers"
        ):
            self._authenticator()._principal_from(self._review(self.AGENT, self.MCP))

    def test_the_shell_caller_keeps_the_shell_role(self):
        principal = self._authenticator()._principal_from(self._review(self.AGENT, self.SHELL))
        self.assertEqual(credential_proxy.CALLER_ROLE_SHELL, principal.role)

    def test_with_no_mcp_callers_named_the_mcp_audience_confers_nothing(self):
        # Not the session binding's upgrade case: no operator renders the mcp
        # audience without its callers, so unset is "never conferred".
        for caller in (self.AGENT, self.MCP_SA):
            with self.subTest(caller=caller):
                with self.assertRaisesRegex(
                    credential_proxy.AuthenticationError, "only for mcp callers"
                ):
                    self._authenticator(frozenset())._principal_from(self._review(caller, self.MCP))

    def test_the_mcp_callers_are_read_from_the_environment(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"{self.AGENT},{self.MCP_SA}",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_MCP_AUDIENCE": "aud-mcp",
            "CREDENTIAL_PROXY_MCP_CALLERS": f" {self.MCP_SA} , ",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset({self.MCP_SA}), authenticator.mcp_callers)
        # And the binding holds end to end through the built authenticator.
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(
                self._review(self.MCP_SA, credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE)
            )
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(self._review(self.AGENT, "aud-mcp"))

    def test_an_mcp_audience_without_mcp_callers_warns(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": self.AGENT,
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_MCP_AUDIENCE": "aud-mcp",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset(), authenticator.mcp_callers)
        self.assertTrue(any("CREDENTIAL_PROXY_MCP_CALLERS" in line for line in logs.output))


class MCPAudienceTest(unittest.TestCase):
    """The A2A MCP server's audience, and the role it alone confers.

    Same shape as the a2a-chat, session and watcher audiences: read raw, only
    meaningful once the chat split exists, and refused (with a warning naming
    the env) when it collides with any audience a role already holds.
    """

    BASE = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
    }

    def _build(self, **env):
        with mock.patch.dict(os.environ, {**self.BASE, **env}, clear=True):
            return credential_proxy.build_authenticator()

    def test_the_mcp_audience_confers_its_own_role(self):
        authenticator = self._build(
            CREDENTIAL_PROXY_CHAT_AUDIENCE="aud-chat",
            CREDENTIAL_PROXY_MCP_AUDIENCE=credential_proxy.DEFAULT_CREDENTIAL_PROXY_MCP_AUDIENCE,
        )
        self.assertEqual(
            {
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE: credential_proxy.CALLER_ROLE_SHELL,
                "aud-chat": credential_proxy.CALLER_ROLE_CHAT,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_MCP_AUDIENCE: credential_proxy.CALLER_ROLE_MCP,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE: credential_proxy.CALLER_ROLE_SESSION_KV,
            },
            authenticator.audience_roles,
        )

    def test_a_token_validated_for_the_mcp_audience_is_the_mcp_role(self):
        mcp = "system:serviceaccount:ns:agent-a2a-mcp"
        with mock.patch.dict(
            os.environ,
            {
                **self.BASE,
                "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"system:serviceaccount:ns:agent,{mcp}",
                "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
                "CREDENTIAL_PROXY_MCP_AUDIENCE": "aud-mcp",
                "CREDENTIAL_PROXY_MCP_CALLERS": mcp,
            },
            clear=True,
        ):
            authenticator = credential_proxy.build_authenticator()
        status = {
            "authenticated": True,
            "audiences": ["aud-mcp"],
            "user": {"username": mcp, "uid": "u", "groups": []},
        }
        self.assertEqual(
            credential_proxy.CALLER_ROLE_MCP, authenticator._principal_from({"status": status}).role
        )
        # And one naming the mcp audience beside another of ours is refused:
        # one caller holding two roles is the separation gone.
        status["audiences"] = ["aud-mcp", "aud-chat"]
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from({"status": status})

    def test_unset_means_the_role_is_never_conferred(self):
        authenticator = self._build(CREDENTIAL_PROXY_CHAT_AUDIENCE="aud-chat")
        self.assertNotIn(credential_proxy.CALLER_ROLE_MCP, authenticator.audience_roles.values())
        self.assertNotIn(
            credential_proxy.DEFAULT_CREDENTIAL_PROXY_MCP_AUDIENCE, authenticator.audience_roles
        )

    def test_the_mcp_audience_without_the_chat_split_starts_nothing(self):
        with mock.patch.dict(
            os.environ, {**self.BASE, "CREDENTIAL_PROXY_MCP_AUDIENCE": "aud-mcp"}, clear=True
        ):
            with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_CHAT_AUDIENCE"):
                credential_proxy.build_authenticator()

    def test_an_mcp_audience_equal_to_another_roles_is_refused_with_a_warning(self):
        others = {
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE": "aud-a2a",
            "CREDENTIAL_PROXY_SESSION_AUDIENCE": "aud-session",
            "CREDENTIAL_PROXY_SESSION_CALLERS": "system:serviceaccount:ns:session",
            "CREDENTIAL_PROXY_WATCHER_AUDIENCE": "aud-watcher",
        }
        for clash, role in (
            (credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE, credential_proxy.CALLER_ROLE_SHELL),
            ("aud-chat", credential_proxy.CALLER_ROLE_CHAT),
            ("aud-a2a", credential_proxy.CALLER_ROLE_A2A_CHAT),
            ("aud-session", credential_proxy.CALLER_ROLE_SESSION),
            ("aud-watcher", credential_proxy.CALLER_ROLE_WATCHER),
        ):
            with self.subTest(clash=clash):
                with mock.patch.dict(
                    os.environ,
                    {**self.BASE, **others, "CREDENTIAL_PROXY_MCP_AUDIENCE": clash},
                    clear=True,
                ):
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                        authenticator = credential_proxy.build_authenticator()
                self.assertNotIn(credential_proxy.CALLER_ROLE_MCP, authenticator.audience_roles.values())
                # The other role keeps its audience: the collision is refused,
                # not resolved in the newcomer's favour.
                self.assertEqual(role, authenticator.audience_roles[clash])
                self.assertTrue(any("CREDENTIAL_PROXY_MCP_AUDIENCE" in line for line in logs.output))

    def test_the_default_mcp_audience_is_no_other_roles_default(self):
        self.assertNotIn(
            credential_proxy.DEFAULT_CREDENTIAL_PROXY_MCP_AUDIENCE,
            {
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_CHAT_AUDIENCE,
                "kubeagents-credential-proxy-a2a-chat",
                "kubeagents-credential-proxy-watcher",
            },
        )
        self.assertIn(credential_proxy.CALLER_ROLE_MCP, credential_proxy.CALLER_ROLES)


class MCPRouteAdmissionTest(unittest.TestCase):
    """The mcp role reaches /v1/vcs/ and no other route family."""

    def _permits(self, path, role):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = path
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:a2a-mcp", uid="u", groups=(), role=role
        )
        return handler._role_permits(principal), handler.replies

    def test_the_vcs_family_admits_the_mcp_role(self):
        permitted, replies = self._permits("/v1/vcs/proposal-view", credential_proxy.CALLER_ROLE_MCP)
        self.assertTrue(permitted)
        self.assertEqual([], replies)
        self.assertEqual(
            (
                credential_proxy.CALLER_ROLE_SHELL,
                credential_proxy.CALLER_ROLE_MCP,
                credential_proxy.CALLER_ROLE_PROFILE,
                credential_proxy.CALLER_ROLE_CURATOR,
            ),
            credential_proxy.required_roles("/v1/vcs/proposal-view"),
        )

    def test_every_other_route_family_refuses_the_mcp_role(self):
        for path in (
            "/v1/exec",
            "/v1/github/refresh",
            "/v1/forge/refresh",
            credential_proxy.API_RELAY_PREFIX + "monitoring.googleapis.com/v3/x",
            credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "server/x",
            credential_proxy.watcher_policy.WATCHER_GCP_PREFIX + "x",
            credential_proxy.watcher_policy.WATCHER_K8S_PREFIX + "api/v1/pods",
            feedback_broker.ROUTE,
            "/v1/chat/slack/api",
            "/v1/chat/api",
            "/v1/chat/a2a/events",
            "/v1/chat/events",
        ):
            with self.subTest(path=path):
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    permitted, replies = self._permits(path, credential_proxy.CALLER_ROLE_MCP)
                self.assertFalse(permitted)
                status, payload = replies[0]
                self.assertEqual(HTTPStatus.FORBIDDEN, status)
                self.assertEqual("CALLER_ROLE_FORBIDDEN", payload["code"])

    def test_every_route_family_the_dispatcher_serves_names_its_roles(self):
        # A POST path ROUTE_ROLES misses admits every role, the mcp role with
        # it; each family do_POST dispatches must be in the table.
        for path in (
            "/v1/exec", "/v1/github/refresh", "/v1/forge/refresh",
            "/v1/vcs/x", feedback_broker.ROUTE, "/v1/chat/x",
            credential_proxy.API_RELAY_PREFIX, credential_proxy.mcp_policy.MCP_RELAY_PREFIX,
            credential_proxy.watcher_policy.WATCHER_GCP_PREFIX,
            credential_proxy.watcher_policy.WATCHER_K8S_PREFIX,
            credential_proxy.AUTOMERGE_SWITCH_PATH,
        ):
            with self.subTest(path=path):
                self.assertNotEqual((), credential_proxy.required_roles(path))


class MCPVcsVerbGateTest(unittest.TestCase):
    """The per-verb half of the mcp role: reads only, refused before anything is spent."""

    PAYLOAD = {"repository": "https://github.com/acme/infra", "number": 7, "diff": True, "comments": True}

    def _handler(self, verb_path, role, body=None):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = "/v1/vcs/" + verb_path
        handler.principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:a2a-mcp", uid="u", groups=(), role=role
        )
        handler.metrics = credential_proxy.ProxyMetrics()
        handler.max_request_bytes = 1 << 20
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        encoded = json.dumps(self.PAYLOAD if body is None else body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.vcs = mock.Mock()
        # `snapshot` asks where a bare name is read before it resolves: here,
        # as given.
        handler.vcs.snapshot_source.side_effect = lambda repository: (repository, None)
        forge = mock.Mock()
        forge.name = "github"
        handler.vcs.registry.resolve.return_value = (forge, "acme/infra")
        return handler

    def _refused_without_touching_anything(self, verb_path):
        handler = self._handler(verb_path, credential_proxy.CALLER_ROLE_MCP)
        handler.rfile = mock.Mock(read=mock.Mock(side_effect=AssertionError("body read")))
        handler._request_slot = mock.Mock(side_effect=AssertionError("slot taken"))
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", side_effect=AssertionError("route table read")
        ), mock.patch.object(
            credential_proxy, "repository_is_managed", side_effect=AssertionError("managed list read")
        ), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            handler._handle_vcs_post()
        self.assertEqual(1, len(handler.replies), handler.replies)
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("CALLER_VERB_FORBIDDEN", payload["code"])
        self.assertEqual("blocked", payload["status"])
        self.assertEqual(credential_proxy.RULE_CALLER_VCS_VERB, payload["rule"])
        handler.vcs.registry.resolve.assert_not_called()
        self.assertTrue(any(credential_proxy.RULE_CALLER_VCS_VERB in line for line in logs.output))
        return handler

    def test_every_write_verb_and_every_unlisted_verb_is_refused_for_mcp(self):
        verbs = (
            set(vcs_broker.WRITE_VERBS)
            | {"clone", "snapshot", "identity", "branch-view", "branch-delete"}
            | (set(vcs_broker.VCS_VERBS) - credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_MCP])
        )
        self.assertTrue(vcs_broker.WRITE_VERBS <= verbs)
        for verb in sorted(verbs):
            with self.subTest(verb=verb):
                handler = self._refused_without_touching_anything(verb)
                # Counted as a refusal under the verb's own label, with no
                # provider: the refusal came before any forge resolved.
                self.assertEqual(
                    {(verb, credential_proxy.TOOL_STATUS_BLOCKED, credential_proxy.VCS_PROVIDER_NONE): 1},
                    handler.metrics._vcs,
                )

    def test_spellings_that_normalise_to_a_write_or_no_verb_are_refused_for_mcp(self):
        for spelling in (
            "proposal_create", "proposal_comment", "issue_create", "branch_delete", "label_ensure",
            "proposal_acknowledge", "Proposal-Create", "PROPOSAL-VIEW", "proposal-view/",
            "proposal-view/../proposal-create", "proposal-create?x=1", "proposal-view?x=1",
            "proposal-view%2F..", "proposal-view ", "", "proposal--view", "proposal_view_",
        ):
            with self.subTest(spelling=spelling):
                self._refused_without_touching_anything(spelling)

    def test_proposal_view_is_admitted_for_mcp_on_a_managed_repository(self):
        seen = []

        def view(payload):
            seen.append(payload)
            return {"proposal": {"number": payload["number"]}, "diff": "", "comments": []}

        for spelling in ("proposal-view", "proposal_view"):
            with self.subTest(spelling=spelling):
                seen.clear()
                handler = self._handler(spelling, credential_proxy.CALLER_ROLE_MCP)
                with mock.patch.object(
                    credential_proxy.vcs_broker, "route_table", return_value={"proposal-view": view}
                ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
                    handler._handle_vcs_post()
                self.assertEqual(HTTPStatus.OK, handler.replies[0][0])
                self.assertEqual([self.PAYLOAD], seen)
                self.assertEqual(
                    {("proposal-view", credential_proxy.TOOL_STATUS_SUCCESS, "github"): 1}, handler.metrics._vcs
                )

    def test_proposal_view_for_mcp_still_meets_the_managed_repository_check(self):
        handler = self._handler("proposal-view", credential_proxy.CALLER_ROLE_MCP)
        route = mock.Mock()
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", return_value={"proposal-view": route}
        ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=False), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            handler._handle_vcs_post()
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", payload["code"])
        route.assert_not_called()

    def test_proposal_view_for_mcp_is_redacted(self):
        # The A2A MCP server answers clients outside the cluster, whose model
        # reads the proposal's text as the install's forge credential fetched it.
        token_shape = "ghp_SyntheticMcpProposalView0123456789ab"
        route = mock.Mock(return_value={"body": f"rotated {token_shape}", "number": 7})
        handler = self._handler("proposal-view", credential_proxy.CALLER_ROLE_MCP)
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", return_value={"proposal-view": route}
        ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            handler._handle_vcs_post()
        self.assertEqual((HTTPStatus.OK, {"body": "rotated [REDACTED]", "number": 7}), handler.replies[0])
        self.assertIn(credential_proxy.CALLER_ROLE_MCP, credential_proxy.REDACTED_VCS_READ_ROLES)

    def test_curator_reaches_snapshot_only_on_a_managed_repository(self):
        route = mock.Mock(return_value={"archiveBase64": ""})
        handler = self._handler("snapshot", credential_proxy.CALLER_ROLE_CURATOR, {"repository": "acme/infra", "paths": ["knowledge"]})
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", return_value={"snapshot": route}
        ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            handler._handle_vcs_post()
        self.assertEqual(HTTPStatus.OK, handler.replies[0][0])
        route.assert_called_once()

        unmanaged = self._handler("snapshot", credential_proxy.CALLER_ROLE_CURATOR, {"repository": "acme/infra", "paths": ["knowledge"]})
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", return_value={"snapshot": route}
        ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=False), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            unmanaged._handle_vcs_post()
        self.assertEqual(HTTPStatus.FORBIDDEN, unmanaged.replies[0][0])
        self.assertEqual("REPOSITORY_NOT_MANAGED", unmanaged.replies[0][1]["code"])

        for verb in ("publish", "proposal-create", "proposal-view", "clone"):
            refused = self._handler(verb, credential_proxy.CALLER_ROLE_CURATOR)
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                refused._handle_vcs_post()
            self.assertEqual(HTTPStatus.FORBIDDEN, refused.replies[0][0])
            self.assertEqual("CALLER_VERB_FORBIDDEN", refused.replies[0][1]["code"])

    def test_curator_snapshot_keeps_its_two_refusals_word_for_word(self):
        # The dispatch asks vcs_snapshot_is_managed_only for the curator's
        # `snapshot`. Its two refusals are the ones the role had before that
        # function: the same status, code and text.
        body = {"repository": "acme/infra", "paths": ["knowledge"]}
        route = mock.Mock(return_value={"archiveBase64": ""})

        # A source outside the host table, read with no credential: refused
        # before the registry and the managed list are asked.
        outside = self._handler("snapshot", credential_proxy.CALLER_ROLE_CURATOR, body)
        outside.vcs.snapshot_source.side_effect = lambda repository: (
            repository,
            ("git.example.com", "acme/infra", "https://git.example.com/acme/infra.git"),
        )
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", return_value={"snapshot": route}
        ), mock.patch.object(
            credential_proxy, "repository_is_managed", side_effect=AssertionError("managed list read")
        ):
            outside._handle_vcs_post()
        self.assertEqual(
            [
                (
                    HTTPStatus.FORBIDDEN,
                    {
                        "error": "the curator caller may snapshot only managed repositories",
                        "code": "REPOSITORY_NOT_MANAGED",
                    },
                )
            ],
            outside.replies,
        )
        outside.vcs.registry.resolve.assert_not_called()

        # A repository on a host of the table that is not on the managed list:
        # the managed list's own refusal.
        unmanaged = self._handler("snapshot", credential_proxy.CALLER_ROLE_CURATOR, body)
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", return_value={"snapshot": route}
        ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=False), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            unmanaged._handle_vcs_post()
        self.assertEqual(
            [
                (
                    HTTPStatus.FORBIDDEN,
                    {
                        "error": (
                            "this repository is not one the agent manages; register it "
                            "in the gitops-state ConfigMap first"
                        ),
                        "code": "REPOSITORY_NOT_MANAGED",
                    },
                )
            ],
            unmanaged.replies,
        )
        unmanaged.vcs.registry.resolve.assert_called_once_with("acme/infra")
        route.assert_not_called()

    def test_the_shell_and_the_roleless_principal_still_reach_every_verb(self):
        for role in (credential_proxy.CALLER_ROLE_SHELL, ""):
            for verb in sorted(vcs_broker.VCS_VERBS):
                with self.subTest(role=role, verb=verb):
                    self.assertTrue(credential_proxy.vcs_verb_permitted(role, verb))
                    body = None
                    tokens = credential_proxy.ClaimTokens()
                    if verb == credential_proxy.PROPOSAL_CLAIM_VERB:
                        # A claim reaches its route only with a token a create minted.
                        url = "https://github.com/acme/infra/pull/7"
                        body = {"url": url, "claim": tokens.mint(url, self.PAYLOAD["repository"], 7)}
                    if verb == credential_proxy.providers.BATCH_VERB:
                        # The one verb that names its repositories in a list.
                        body = {"repositories": [self.PAYLOAD["repository"]], "shape": "head-revision"}
                    handler = self._handler(verb, role, body)
                    handler.claim_tokens = tokens
                    route = mock.Mock(return_value={})
                    with mock.patch.object(
                        credential_proxy.vcs_broker, "route_table", return_value={verb: route}
                    ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
                        handler._handle_vcs_post()
                    self.assertEqual(HTTPStatus.OK, handler.replies[0][0], handler.replies)
                    route.assert_called_once()


class VcsCapabilitiesCountTest(unittest.TestCase):
    """The labels of kubeagents_vcs_requests_total for one `capabilities` request, by caller."""

    BODY = {"repository": "https://github.com/acme/infra"}

    def _count(self, principal):
        """The status of the answer and the counter after one request of `principal`."""
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = "/v1/vcs/capabilities"
        handler.principal = principal
        handler.metrics = credential_proxy.ProxyMetrics()
        handler.max_request_bytes = 1 << 20
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        encoded = json.dumps(self.BODY).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.vcs = mock.Mock()
        forge = mock.Mock()
        forge.name = "github"
        handler.vcs.registry.resolve.return_value = (forge, "acme/infra")
        with mock.patch.object(
            credential_proxy.vcs_broker, "route_table", return_value={"capabilities": lambda payload: {"forge": "github"}}
        ), mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), mock.patch.object(
            credential_proxy, "repository_is_project", return_value=False
        ):
            handler._handle_vcs_post()
        return handler.replies[0][0], handler.metrics._vcs

    def _profile(self):
        task = types.SimpleNamespace(task="task-1", expires=4_000_000_000, permits=frozenset(), profile="cluster")
        return credential_proxy.Principal(
            workload="w", uid="u", role=credential_proxy.CALLER_ROLE_PROFILE, pod="p", pod_uid="u", task=task
        )

    def test_a_profile_caller_that_the_verb_set_refuses_counts_as_blocked_with_no_provider(self):
        role = credential_proxy.CALLER_ROLE_PROFILE
        without = {role: credential_proxy.ROLE_VCS_VERBS[role] - {"capabilities"}}
        with mock.patch.dict(credential_proxy.ROLE_VCS_VERBS, without):
            status, counted = self._count(self._profile())
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual(
            {("capabilities", credential_proxy.TOOL_STATUS_BLOCKED, credential_proxy.VCS_PROVIDER_NONE): 1}, counted
        )

    def test_the_shell_counts_as_success_with_no_provider(self):
        shell = credential_proxy.Principal(workload="w", uid="u", role=credential_proxy.CALLER_ROLE_SHELL)
        status, counted = self._count(shell)
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual(
            {("capabilities", credential_proxy.TOOL_STATUS_SUCCESS, credential_proxy.VCS_PROVIDER_NONE): 1}, counted
        )

    def test_a_profile_caller_with_the_verb_counts_as_success_with_the_forge(self):
        self.assertIn("capabilities", credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE])
        status, counted = self._count(self._profile())
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual({("capabilities", credential_proxy.TOOL_STATUS_SUCCESS, "github"): 1}, counted)


class ProposalClaimRouteTest(unittest.TestCase):
    """`proposal-create` mints a one-time claim token; `proposal-claim` burns it."""

    REPOSITORY = "https://github.com/acme/infra"
    URL = "https://github.com/acme/infra/pull/7"
    TOKEN_SHAPE = re.compile(r"^[0-9a-f]{64}$")

    def setUp(self):
        self.clock = [1000.0]
        self.tokens = credential_proxy.ClaimTokens(clock=lambda: self.clock[0])
        self.metrics = credential_proxy.ProxyMetrics()
        self.claimed = []
        self.refuse = False
        self.create_fails = False
        self.nameless = False

    def _create(self, payload):
        if self.create_fails:
            raise providers.WorkspaceError("the forge refused the proposal", status=422, code="FORGE_REFUSED")
        return {
            "proposal": {"number": 7, "url": self.URL, "title": "Bump replicas", "state": "open"},
            "forge": "github",
            "repo": "acme/infra",
        }

    def _claim(self, payload):
        self.claimed.append(dict(payload))
        if self.nameless:
            raise providers.IdentityUnknown("bitbucket")
        if self.refuse:
            raise providers.WorkspaceError(
                "the forge does not say this install just opened it", status=409, code="CLAIM_NOT_CONFIRMED"
            )
        return {"url": payload["url"], "number": payload["number"], "title": "Bump replicas"}

    def _post(self, verb, body, role=credential_proxy.CALLER_ROLE_SHELL, managed=True):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = "/v1/vcs/" + verb
        handler.principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=role
        )
        handler.metrics = self.metrics
        handler.claim_tokens = self.tokens
        handler.max_request_bytes = 1 << 20
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        encoded = json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.vcs = mock.Mock()
        forge = mock.Mock()
        forge.name = "github"
        handler.vcs.registry.resolve.return_value = (forge, "acme/infra")
        routes = {"proposal-create": self._create, "proposal-claim": self._claim}
        with mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value=routes), \
                mock.patch.object(credential_proxy, "repository_is_managed", return_value=managed):
            handler._handle_vcs_post()
        self.assertEqual(1, len(replies), replies)
        return replies[0]

    def _created_token(self):
        status, answer = self._post(
            "proposal-create",
            {"repository": self.REPOSITORY, "source": "fix/a", "target": "main", "title": "t"},
        )
        self.assertEqual(HTTPStatus.OK, status, answer)
        return answer[credential_proxy.CLAIM_TOKEN_FIELD]

    def test_proposal_create_answers_with_a_claim_token(self):
        first = self._created_token()
        second = self._created_token()
        self.assertEqual("claim", credential_proxy.CLAIM_TOKEN_FIELD)
        self.assertRegex(first, self.TOKEN_SHAPE)
        # One token per answer, never the same one twice.
        self.assertNotEqual(first, second)
        # Counted under the verb like any other, and no label carries the token.
        self.assertEqual(
            {("proposal-create", credential_proxy.TOOL_STATUS_SUCCESS, "github"): 2}, self.metrics._vcs
        )
        for key in self.metrics._vcs:
            self.assertNotIn(first, key)
            self.assertNotIn(second, key)

    def test_a_claim_is_accepted_once(self):
        token = self._created_token()
        status, answer = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.OK, status, answer)
        self.assertEqual({"url": self.URL, "number": 7, "title": "Bump replicas"}, answer)
        # The broker checks the url it kept with the token, on the repository
        # the create resolved, never a repository the claim names.
        self.assertEqual(
            [{"repository": self.REPOSITORY, "url": self.URL, "number": 7}], self.claimed
        )
        self.assertIn(
            ("proposal-claim", credential_proxy.TOOL_STATUS_SUCCESS, "github"), self.metrics._vcs
        )
        for key in self.metrics._vcs:
            self.assertNotIn(token, key)

    def test_a_second_claim_is_404(self):
        token = self._created_token()
        self.assertEqual(HTTPStatus.OK, self._post("proposal-claim", {"url": self.URL, "claim": token})[0])
        status, answer = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        self.assertEqual("CLAIM_UNKNOWN", answer["code"])
        self.assertNotIn(token, json.dumps(answer))
        self.assertEqual(1, len(self.claimed))
        # An unknown token, and one presented for another url, are the same 404;
        # the second burns the token too.
        status, _ = self._post("proposal-claim", {"url": self.URL, "claim": "0" * 64})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        other = self._created_token()
        status, _ = self._post("proposal-claim", {"url": self.URL + "0", "claim": other})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        status, _ = self._post("proposal-claim", {"url": self.URL, "claim": other})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        self.assertEqual(1, len(self.claimed))

    def test_a_claim_after_the_window_is_404(self):
        token = self._created_token()
        self.clock[0] += credential_proxy.CLAIM_TOKEN_TTL_SECONDS
        status, answer = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        self.assertEqual("CLAIM_UNKNOWN", answer["code"])
        self.assertEqual([], self.claimed)
        self.assertEqual(900, credential_proxy.CLAIM_TOKEN_TTL_SECONDS)

    def test_an_expired_claim_is_pruned_on_the_next_mint(self):
        # A token nobody claims leaves only by the prune, not by a burn.
        self._created_token()
        self.assertEqual(1, len(self.tokens))
        self.clock[0] += credential_proxy.CLAIM_TOKEN_TTL_SECONDS
        self._created_token()
        self.assertEqual(1, len(self.tokens))

    def test_a_claim_on_a_repository_no_longer_managed_is_403_and_burned(self):
        token = self._created_token()
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, answer = self._post("proposal-claim", {"url": self.URL, "claim": token}, managed=False)
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("REPOSITORY_NOT_MANAGED", answer["code"])
        self.assertEqual([], self.claimed)
        status, _ = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        self.assertEqual([], self.claimed)

    def test_a_failed_proposal_create_mints_no_claim(self):
        self.create_fails = True
        status, answer = self._post(
            "proposal-create",
            {"repository": self.REPOSITORY, "source": "fix/a", "target": "main", "title": "t"},
        )
        self.assertEqual(422, status)
        self.assertNotIn(credential_proxy.CLAIM_TOKEN_FIELD, answer)
        self.assertEqual(0, len(self.tokens))

    def test_a_claim_whose_forge_check_fails_is_409_and_burned(self):
        token = self._created_token()
        self.refuse = True
        with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
            credential_proxy.LOGGER.debug("marker")
            status, answer = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.CONFLICT, status)
        self.assertEqual("CLAIM_NOT_CONFIRMED", answer["code"])
        self.assertFalse(any(token in line for line in logs.output), logs.output)
        self.refuse = False
        status, _ = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        self.assertEqual(1, len(self.claimed))

    def test_a_claim_on_a_forge_that_cannot_name_its_account_answers_its_own_code(self):
        token = self._created_token()
        self.nameless = True
        status, answer = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.BAD_GATEWAY, status)
        self.assertEqual("FORGE_IDENTITY_UNKNOWN", answer["code"])
        self.assertIn("Configure the forge's identity", answer["error"])
        self.assertIn(
            ("proposal-claim", credential_proxy.TOOL_STATUS_ERROR, "github"), self.metrics._vcs
        )
        # Burned before the check, as every claim is.
        self.nameless = False
        status, _ = self._post("proposal-claim", {"url": self.URL, "claim": token})
        self.assertEqual(HTTPStatus.NOT_FOUND, status)
        self.assertEqual(1, len(self.claimed))

    def test_the_mcp_role_cannot_claim(self):
        token = self._created_token()
        status, answer = self._post(
            "proposal-claim", {"url": self.URL, "claim": token}, role=credential_proxy.CALLER_ROLE_MCP
        )
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("CALLER_VERB_FORBIDDEN", answer["code"])
        self.assertFalse(credential_proxy.vcs_verb_permitted(credential_proxy.CALLER_ROLE_MCP, "proposal-claim"))
        self.assertTrue(credential_proxy.vcs_verb_permitted(credential_proxy.CALLER_ROLE_SHELL, "proposal-claim"))
        # Refused before the token is looked at: the shell can still claim it.
        self.assertEqual([], self.claimed)
        self.assertEqual(HTTPStatus.OK, self._post("proposal-claim", {"url": self.URL, "claim": token})[0])


class RoleVcsVerbsTableTest(unittest.TestCase):
    """ROLE_VCS_VERBS: the mcp entry exists, is reads only, and the import check holds."""

    def test_the_mcp_entry_exists_and_is_narrow(self):
        # Absent means every verb, so the entry's existence is the control:
        # deleting it would hand the MCP pod publish and proposal-create.
        self.assertIn(credential_proxy.CALLER_ROLE_MCP, credential_proxy.ROLE_VCS_VERBS)
        narrowed = credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_MCP]
        self.assertIn("proposal-view", narrowed)
        self.assertLess(narrowed, vcs_broker.VCS_VERBS)
        self.assertFalse(credential_proxy.vcs_verb_permitted(credential_proxy.CALLER_ROLE_MCP, "publish"))

    def test_every_mcp_verb_is_a_served_read(self):
        narrowed = credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_MCP]
        self.assertLessEqual(narrowed, vcs_broker.VCS_VERBS)
        self.assertEqual(frozenset(), narrowed & vcs_broker.WRITE_VERBS)
        # Nor the verbs that are not forge writes but are not reads of a
        # proposal either: a clone into the broker, the credential's identity.
        self.assertEqual(frozenset(), narrowed & {"clone", "identity", "branch-delete"})

    def test_the_shipped_table_is_valid(self):
        credential_proxy._validate_role_vcs_verbs(credential_proxy.ROLE_VCS_VERBS)

    def test_a_write_verb_in_the_mcp_entry_is_refused(self):
        for verb in sorted(vcs_broker.WRITE_VERBS):
            with self.subTest(verb=verb):
                with self.assertRaises(ValueError):
                    credential_proxy._validate_role_vcs_verbs(
                        {credential_proxy.CALLER_ROLE_MCP: frozenset({"proposal-view", verb})}
                    )

    def test_a_role_selected_verb_in_the_mcp_entry_is_refused(self):
        # `snapshot` reads repositories nobody registered and clones into the
        # broker; the MCP pod answers callers outside the cluster.
        for verb in sorted(vcs_broker.ROLE_SELECTED_VERBS):
            with self.subTest(verb=verb), self.assertRaises(ValueError):
                credential_proxy._validate_role_vcs_verbs(
                    {credential_proxy.CALLER_ROLE_MCP: frozenset({"proposal-view", verb})}
                )

    def test_a_bare_string_unknown_verb_or_unknown_role_is_refused(self):
        with self.assertRaises(TypeError):
            credential_proxy._validate_role_vcs_verbs({credential_proxy.CALLER_ROLE_MCP: "proposal-view"})
        with self.assertRaises(ValueError):
            credential_proxy._validate_role_vcs_verbs(
                {credential_proxy.CALLER_ROLE_MCP: frozenset({"proposal_view"})}
            )
        with self.assertRaises(ValueError):
            credential_proxy._validate_role_vcs_verbs({"mcp-server": frozenset({"proposal-view"})})


class ServeRefusesAnUnauthenticatedTCPListenerTest(unittest.TestCase):
    """The listener that would hand the credentials to whoever reaches the port.

    The TCP branch of `serve` has always been live code — it is unused only
    because one environment variable is set. Splitting the broker into its own
    Pod is what makes that branch the deployed one, so it must not be reachable
    without an authenticator.
    """

    def setUp(self):
        for attribute in _SERVE_SHARES:
            self.addCleanup(setattr, CredentialProxyHandler, attribute, getattr(CredentialProxyHandler, attribute))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.policy_path = Path(self.tmp.name) / "policy.json"
        self.policy_path.write_text(json.dumps({"rules": []}), encoding="utf-8")

    def _args(self, unix_socket=""):
        return types.SimpleNamespace(
            policy=str(self.policy_path),
            host="127.0.0.1",
            port=0,
            unix_socket=unix_socket,
            timeout_seconds=5,
            max_request_bytes=1 << 20,
            max_output_bytes=1 << 20,
            state_dir=str(Path(self.tmp.name) / "state"),
        )

    def test_tcp_with_no_authentication_refuses_to_start(self):
        class Bound(Exception):
            """Raised if serve gets as far as binding anything at all."""

        def refuse_to_bind(*args, **kwargs):
            raise Bound

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        environment = {"API_SERVER_EXTERNAL_KEY": "external"}
        # Everything that could listen is replaced, so removing the guard makes
        # this test fail loudly instead of blocking on a real serve_forever.
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", refuse_to_bind), \
                mock.patch.object(credential_proxy, "ThreadingUnixHTTPServer", refuse_to_bind), \
                mock.patch.object(credential_proxy.threading, "Thread", FakeThread):
            with self.assertRaises(RuntimeError) as raised:
                credential_proxy.serve(self._args())
        self.assertIn("CREDENTIAL_PROXY_AUTH_MODE", str(raised.exception))

    def test_a_unix_socket_behind_a_networked_envoy_also_refuses(self):
        # The deployed split keeps the Unix socket and moves Envoy's listener
        # to the Pod IP. The socket's 0600 mode protects nothing then: the
        # connection arrives through Envoy, as Envoy's own user.
        class Bound(Exception):
            pass

        def refuse_to_bind(*args, **kwargs):
            raise Bound

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        environment = {
            "API_SERVER_EXTERNAL_KEY": "external",
            "CREDENTIAL_PROXY_ENVOY_ADDRESS": "0.0.0.0",
        }
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", refuse_to_bind), \
                mock.patch.object(credential_proxy, "ThreadingUnixHTTPServer", refuse_to_bind), \
                mock.patch.object(credential_proxy.threading, "Thread", FakeThread):
            with self.assertRaises(RuntimeError) as raised:
                credential_proxy.serve(
                    self._args(unix_socket=str(Path(self.tmp.name) / "backend.sock"))
                )
        self.assertIn("CREDENTIAL_PROXY_AUTH_MODE", str(raised.exception))

    def test_a_unix_socket_behind_a_loopback_envoy_is_the_sidecar_and_is_allowed(self):
        self.assertFalse(
            credential_proxy.reachable_off_pod(self._args(unix_socket="/run/backend.sock"))
        )

    def test_tcp_with_an_authenticator_is_allowed(self):
        owner = self

        class _Stop(Exception):
            pass

        class FakeServer:
            def __init__(self, address, handler, max_threads=None):
                self.address = address

            def serve_forever(self):
                raise _Stop

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        environment = {
            "API_SERVER_EXTERNAL_KEY": "external",
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
        }
        original = CredentialProxyHandler.__dict__.get("authenticator")
        try:
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", FakeServer), \
                    mock.patch.object(credential_proxy.threading, "Thread", FakeThread):
                with self.assertRaises(_Stop):
                    credential_proxy.serve(self._args())
            self.assertIsInstance(
                CredentialProxyHandler.authenticator,
                credential_proxy.ServiceAccountAuthenticator,
            )
        finally:
            if original is not None:
                CredentialProxyHandler.authenticator = original
        del owner


class ServeTestsPutTheSharesBackTest(unittest.TestCase):
    """Each class that calls `serve` leaves the role shares as it found them."""

    @staticmethod
    def _calls_serve(case):
        stack = [
            member.__code__
            for member in vars(case).values()
            if isinstance(member, types.FunctionType)
        ]
        while stack:
            code = stack.pop()
            if "serve" in code.co_names:
                return True
            stack.extend(const for const in code.co_consts if isinstance(const, types.CodeType))
        return False

    def test_each_serve_class_restores_the_shares(self):
        import test_credential_proxy_metrics

        for attribute in _SERVE_SHARES:
            self.addCleanup(setattr, CredentialProxyHandler, attribute, getattr(CredentialProxyHandler, attribute))
        cases = (
            BackendSocketModeTest,
            ServeArmsTheReadOnlyGateTest,
            ServeRefusesAnUnauthenticatedTCPListenerTest,
            ServeStartsNoRelayOnAnExecPodTest,
            test_credential_proxy_metrics.ServeWiringTest,
        )
        discovered = {
            obj
            for module in (sys.modules[__name__], test_credential_proxy_metrics)
            for obj in vars(module).values()
            if isinstance(obj, type)
            and issubclass(obj, unittest.TestCase)
            and obj is not ServeTestsPutTheSharesBackTest
            and self._calls_serve(obj)
        }
        self.assertSetEqual(set(cases), discovered)
        for case in cases:
            with self.subTest(case=case.__name__):
                before = {attribute: getattr(CredentialProxyHandler, attribute) for attribute in _SERVE_SHARES}
                result = unittest.TestResult()
                # A fresh loader: the shared one carries any -k pattern, which
                # would load no tests and pass having run nothing.
                unittest.TestLoader().loadTestsFromTestCase(case).run(result)
                self.assertTrue(result.testsRun, f"{case.__name__} ran no tests")
                self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
                after = {attribute: getattr(CredentialProxyHandler, attribute) for attribute in _SERVE_SHARES}
                self.assertEqual(after, before)


class AuthenticationOverTheSocketTest(unittest.TestCase):
    """An unauthenticated request must die at the socket, not at a function.

    Deleting the `_authenticated()` call from `do_POST` leaves every unit test
    of the verifier green while the broker answers anyone. This drives a real
    HTTP server with a real authenticator wired onto the handler class.
    """

    CALLER = "system:serviceaccount:kubeagents-system:agent"

    class _RecordingExecutor:
        ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES
        # What the admission report reads off a real executor.
        max_concurrent_commands = 8

        def __init__(self):
            self.executed = []

        def requests_the_budget_admits(self):
            return 9

        def admitted_requests(self):
            return 8

        def class_cap(self, klass):
            return 7 if klass == credential_proxy.CLASS_INTERACTIVE else 6

        def git_lease_violation(self, argv, cwd):
            return None

        def execute(
            self,
            argv,
            stdin=None,
            cwd=None,
            kubeconfig_context=None,
            wants_kubeconfig=False,
            caller=None,
        ):
            self.executed.append(argv)
            return credential_proxy.ExecutionResult(
                exit_code=0, stdout="", stderr="",
                duration_ms=0, truncated=False, timed_out=False,
            )

    def setUp(self):
        self.executor = self._RecordingExecutor()
        for attribute in (
            "policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator",
        ):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        CredentialProxyHandler.executor = self.executor
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True

        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={"kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL},
            allowed_callers=frozenset({self.CALLER}),
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )
        caller = self.CALLER

        def fake_review(token):
            if token != "good-token":
                raise credential_proxy.AuthenticationError("not our token")
            # A ServiceAccountAuthenticator principal always carries a role.
            return credential_proxy.Principal(
                workload=caller, uid="sa-uid", role=credential_proxy.CALLER_ROLE_SHELL
            )

        authenticator._review = fake_review
        CredentialProxyHandler.authenticator = authenticator

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def _post(self, path="/v1/exec", token=None):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            self.endpoint + path,
            data=json.dumps(
                {"requestId": "t", "argv": ["gcloud", "container", "clusters", "list"], "cwd": "/tmp"}
            ).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_an_unauthenticated_exec_is_401_and_runs_nothing(self):
        status, payload = self._post()
        self.assertEqual(401, status)
        self.assertEqual([], self.executor.executed)
        # The 401 must not explain itself; that would be a hint sheet.
        self.assertNotIn("audience", json.dumps(payload))

    def test_a_forged_token_is_401_and_runs_nothing(self):
        status, _ = self._post(token="forged")
        self.assertEqual(401, status)
        self.assertEqual([], self.executor.executed)

    def test_a_verified_token_reaches_the_executor(self):
        status, _ = self._post(token="good-token")
        self.assertEqual(200, status)
        self.assertEqual([["gcloud", "container", "clusters", "list"]], self.executor.executed)

    def test_the_github_refresh_route_is_authenticated_too(self):
        status, _ = self._post(path="/v1/github/refresh")
        self.assertEqual(401, status)

    def test_the_chat_relay_route_is_authenticated_too(self):
        status, _ = self._post(path="/v1/chat/events/ack")
        self.assertEqual(401, status)

    def test_healthz_stays_open_for_the_readiness_probe(self):
        with urllib.request.urlopen(self.endpoint + "/healthz") as response:
            self.assertEqual(200, response.status)

    def test_an_authenticated_get_on_the_admission_report_answers_the_five_numbers(self):
        """The dispatch itself: past authentication, the exact path reaches the
        report. A regression here would only show as the sweeps' silent fallback
        to four, so it is pinned over the socket."""
        request = urllib.request.Request(
            self.endpoint + credential_proxy.ADMISSION_PATH,
            headers={"Authorization": "Bearer good-token"},
            method="GET",
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(200, response.status)
            report = json.loads(response.read())
        self.assertEqual(
            {
                "slot_cap": 8,
                "budget_admits": 9,
                "admitted": 8,
                "interactive_cap": 7,
                "session_cap": credential_proxy.DEFAULT_SESSION_MAX_CONCURRENT_COMMANDS,
            },
            report,
        )
        self.assertEqual([], self.executor.executed, "the admission report must run nothing")

    def test_a_new_replica_count_changes_the_next_admission_report_without_a_restart(self):
        """A scale change rewrites the ConfigMap and does not restart the pod,
        so the running server reads the file again on each request."""
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        path = Path(directory) / "replicas"

        def report():
            request = urllib.request.Request(
                self.endpoint + credential_proxy.ADMISSION_PATH,
                headers={"Authorization": "Bearer good-token"},
                method="GET",
            )
            with urllib.request.urlopen(request) as response:
                return json.loads(response.read())

        def tier(answer):
            return answer["replicas"], answer["tier_admitted"], answer["tier_interactive_cap"]

        with mock.patch.dict(os.environ, {credential_proxy.EXEC_REPLICAS_FILE_ENV: str(path)}):
            self.assertNotIn("replicas", report())
            path.write_text("2", encoding="utf-8")
            self.assertEqual((2, 16, 14), tier(report()))
            path.write_text("3", encoding="utf-8")
            self.assertEqual((3, 24, 21), tier(report()))

    def test_an_unauthenticated_get_on_the_admission_report_is_401(self):
        request = urllib.request.Request(self.endpoint + credential_proxy.ADMISSION_PATH, method="GET")
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(401, raised.exception.code)

    def test_an_unauthenticated_get_on_a_relay_route_is_401(self):
        request = urllib.request.Request(self.endpoint + "/v1/chat/events", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(401, raised.exception.code)


class ListenBacklogTest(unittest.TestCase):
    """A burst of connections waits in the listener's queue; none is refused.

    Envoy reuses an upstream connection across requests (the handler speaks
    HTTP/1.1, KeepAliveTest), so a connect() on the broker's Unix socket is
    Envoy's pool growing: a burst of brokered calls, event-pull iterations
    and readiness probes past the connections it already holds open. The
    kernel holds the connections the accept loop has not reached yet in the
    listen backlog; one past it is refused with EAGAIN at once, which Envoy
    answers with a 503 before any handler thread exists. The stdlib's backlog
    is 5. The accept loop is left stopped here so that the queue, and nothing
    else, decides.
    """

    # Well past the stdlib's 5 and well under any file-descriptor limit a CI
    # runner sets; the production value admits far more than this.
    BURST = 64

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.socket_path = os.path.join(self.directory.name, "backend.sock")
        self.server = credential_proxy.ThreadingUnixHTTPServer(
            self.socket_path, CredentialProxyHandler
        )
        self.addCleanup(self.server.server_close)
        self.opened = []
        self.addCleanup(lambda: [sock.close() for sock in self.opened])

    def _connect(self, ordinal):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(5)
        try:
            sock.connect(self.socket_path)
        except BlockingIOError as exc:
            sock.close()
            self.fail(
                f"connection {ordinal} was refused with {ordinal - 1} waiting for "
                f"the accept loop: {exc}"
            )
        self.opened.append(sock)
        return sock

    @unittest.skipUnless(sys.platform == "linux", "Linux refuses a connect past the backlog with EAGAIN")
    def test_a_burst_waits_in_the_backlog_and_the_probe_behind_it_is_answered(self):
        for ordinal in range(1, self.BURST):
            self._connect(ordinal)
        probe = self._connect(self.BURST)
        probe.sendall(b"GET /healthz HTTP/1.0\r\n\r\n")
        # Only now does the accept loop run: the probe is the last of a burst
        # the queue had to hold in full for it to be reached at all.
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        response = http.client.HTTPResponse(probe)
        response.begin()
        self.assertEqual(200, response.status)
        self.assertEqual({"status": "ok"}, json.loads(response.read()))

    def test_both_listener_classes_carry_the_backlog(self):
        self.assertEqual(
            credential_proxy.LISTEN_BACKLOG, credential_proxy.ThreadingUnixHTTPServer.request_queue_size
        )
        self.assertEqual(
            credential_proxy.LISTEN_BACKLOG, credential_proxy.ThreadingTCPHTTPServer.request_queue_size
        )
        # Envoy's per-cluster connection ceiling on the credentialed route, the
        # most it can ever hold open to the broker at once; the queue must not
        # be what refuses first. Read off the shipped config rather than
        # written here, so that raising one without the other fails.
        envoy = yaml.safe_load(_ENVOY_CONFIG.read_text())
        runtime = next(
            cluster for cluster in envoy["static_resources"]["clusters"] if cluster["name"] == "credential_runtime"
        )
        ceilings = {threshold["max_connections"] for threshold in runtime["circuit_breakers"]["thresholds"]}
        self.assertEqual(1, len(ceilings), f"credential_runtime's priorities disagree on max_connections: {ceilings}")
        self.assertGreaterEqual(credential_proxy.LISTEN_BACKLOG, ceilings.pop())


# The bound on the health listener's answer under saturation. What the test
# rules out is the answer waiting behind the four holders, parked for the idle
# timeout (seconds); an order of magnitude under that, and not the issue's 50 ms,
# which pins scheduler noise on a loaded runner rather than the property.
_HEALTH_ANSWER_SECONDS = 1
# Refusals made in quick succession, to show the cap writes one line for them.
_REFUSAL_BURST = 3
# The lag the stamped-late test puts between a refusal's 503, written on its
# refusal thread, and the accept loop counting it, which is the stamp the
# quiet interval is measured from. A refusal helper that returned on the 503
# alone starts the quiet-interval sleep before the stamp, and the closed
# holder's handler then finds the interval unexpired and says nothing, which
# is the shape a loaded runner produced with no lag added. The lag has to
# outlast the work between the last refusal and that sleep (a health request
# and a few assertions, milliseconds idle) on any runner for the red to hold,
# so it is half the loaded-runner settle rather than a margin over the idle
# figure; and it stays inside the shortened interval, so that a red is the
# issue's shape (the handler finds the interval unexpired and says nothing)
# and not a stamp landing after the sleep and a line with the wrong count.
_REFUSAL_STAMP_LAG_SECONDS = _RESET_SETTLE_SECONDS / 2
# The small cap the saturation test builds its server with.
_SMALL_THREAD_CAP = 4
_KEEPALIVE_REQUESTS = 5
# How much of an announced body the stalled-request test sends before stopping.
_STALLED_BODY_LENGTH = 100
# A refusal drain made longer than the close wait: a test that reads a
# second refusal inside the close wait while a first drain is parked for this
# long shows the accept loop was not the thread doing the waiting.
_LONG_REFUSAL_DRAIN_SECONDS = 2 * _CLOSE_WAIT_SECONDS
# The start of a request line that never finishes, sent on a connection that
# has already served a request.
_PARTIAL_REQUEST_LINE = b"GET /"


class _CredentialedUnixServer(unittest.TestCase):
    """A credentialed listener on a Unix socket, with the watcher test's fake authenticator.

    Three tokens, three roles, and a bounded request size, so the refusals a
    kept-open connection has to close on (401, 403, 413) are all reachable.
    """

    SHELL = "shell-token"
    WATCHER = "watcher-token"
    CALLER = "system:serviceaccount:kubeagents-system:kubeagents-platform-agent"
    MAX_REQUEST_BYTES = 1024

    def setUp(self):
        for attribute in ("authenticator", "max_request_bytes", "policy"):
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        roles = {
            self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
            self.WATCHER: credential_proxy.CALLER_ROLE_WATCHER,
        }
        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                "kubeagents-credential-proxy": credential_proxy.CALLER_ROLE_SHELL,
                "kubeagents-credential-proxy-watcher": credential_proxy.CALLER_ROLE_WATCHER,
            },
            allowed_callers=frozenset({self.CALLER}),
            api_host="10.0.0.1", api_port="443", ca_file="", token_file="/nonexistent", cache_seconds=0.0,
        )

        def fake_review(token):
            if token not in roles:
                raise credential_proxy.AuthenticationError("not our token")
            return credential_proxy.Principal(workload=self.CALLER, uid="sa-uid", role=roles[token])

        authenticator._review = fake_review
        CredentialProxyHandler.authenticator = authenticator
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = self.MAX_REQUEST_BYTES
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.socket_path = os.path.join(self.directory.name, "backend.sock")
        self.server = credential_proxy.ThreadingUnixHTTPServer(
            self.socket_path, CredentialProxyHandler, max_threads=self.max_threads()
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self._join_handlers)
        self.addCleanup(self.server.shutdown)
        self.opened = []
        self.addCleanup(lambda: [sock.close() for sock in self.opened])

    def max_threads(self):
        return None

    def _join_handlers(self):
        """Wait for the server's handler and refusal threads; fail naming any still running.

        server_close does not join daemon handlers, and one stalled past the
        test would write its "thread cap released" line during a later test,
        under the interval that test patched and into its capture; a parked
        refusal drain left running competes with the next test's threads. Runs
        after the connections are closed and the accept loop has stopped. A
        running thread's Thread still holds its target; Thread.run drops it on
        return.
        """
        targets = (self.server.process_request_thread, self.server._deliver_refusal)
        handlers = [
            thread for thread in threading.enumerate()
            if getattr(thread, "_target", None) in targets
        ]
        deadline = time.monotonic() + _CLOSE_WAIT_SECONDS
        for thread in handlers:
            thread.join(max(0, deadline - time.monotonic()))
        self.assertEqual(
            [], [thread.name for thread in handlers if thread.is_alive()],
            f"handler threads still running {_CLOSE_WAIT_SECONDS}s after their connections closed",
        )

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(_CLOSE_WAIT_SECONDS)
        sock.connect(self.socket_path)
        self.opened.append(sock)
        return sock

    @staticmethod
    def send(sock, method, path, token=None, headers=(), body=b""):
        lines = [f"{method} {path} HTTP/1.1", "Host: broker"]
        if token:
            lines.append(f"Authorization: Bearer {token}")
        lines.extend(headers)
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body)

    @staticmethod
    def response(sock):
        response = http.client.HTTPResponse(sock)
        response.begin()
        body = response.read()
        return response.status, {name.lower(): value for name, value in response.getheaders()}, body

    @staticmethod
    def closed_by_server(sock):
        """True once the server has closed: a read returns EOF or fails; a timeout is a failure."""
        try:
            return sock.recv(1) == b""
        except TimeoutError:
            raise
        except OSError:
            return True


class KeepAliveTest(_CredentialedUnixServer):
    """The credentialed handler speaks HTTP/1.1: one connection carries request
    after request, every response is framed, and a response written over an
    unread body closes the connection rather than leaving the body to be read
    as the next request line."""

    def test_sequential_requests_are_answered_on_one_connection(self):
        sock = self.connect()
        for ordinal in range(_KEEPALIVE_REQUESTS):
            self.send(sock, "GET", "/healthz")
            status, headers, body = self.response(sock)
            self.assertEqual((200, {"status": "ok"}), (status, json.loads(body)), f"request {ordinal + 1}")
            self.assertNotEqual("close", headers.get("connection", "").lower(), f"request {ordinal + 1}")
            self.assertEqual(str(len(body)), headers.get("content-length"))
        # Still open: the next request is answered on the same socket too.
        self.send(sock, "GET", "/healthz")
        self.assertEqual(200, self.response(sock)[0])

    def test_a_kept_open_connection_waiting_for_a_request_is_not_in_flight(self):
        # The broker's drain waits on the in-flight count
        # (install_shutdown_handler). A kept-open connection idle between
        # requests sits in handle_one_request waiting for a request line, for
        # up to KEEPALIVE_IDLE_SECONDS; counted from there, every drain would
        # wait its whole window for a request that never came. The count
        # starts at the request line and ends with the answer.
        in_flight = credential_proxy.InFlight()
        with mock.patch.object(CredentialProxyHandler, "in_flight", in_flight):
            answered = self.connect()
            self.send(answered, "GET", "/healthz")
            self.assertEqual(200, self.response(answered)[0])
            silent = self.connect()
            time.sleep(_RESET_SETTLE_SECONDS)
            # Both connections are open, neither is in flight: one answered
            # and waiting for its next request, one that has sent nothing.
            self.assertEqual(0, in_flight.wait_idle(time.monotonic() + _CLOSE_WAIT_SECONDS))
            # A request line with its headers still to come is in flight.
            answered.sendall(b"GET /healthz HTTP/1.1\r\n")
            deadline = time.monotonic() + _CLOSE_WAIT_SECONDS
            while in_flight.wait_idle(time.monotonic()) == 0 and time.monotonic() < deadline:
                time.sleep(_DRIP_INTERVAL_SECONDS)
            self.assertEqual(1, in_flight.wait_idle(time.monotonic()))
            answered.sendall(b"Host: broker\r\n\r\n")
            self.assertEqual(200, self.response(answered)[0])
            self.assertEqual(0, in_flight.wait_idle(time.monotonic() + _CLOSE_WAIT_SECONDS))

    def test_an_http_1_0_client_is_answered_and_closed(self):
        sock = self.connect()
        sock.sendall(b"GET /healthz HTTP/1.0\r\n\r\n")
        status, _, _ = self.response(sock)
        self.assertEqual(200, status)
        self.assertTrue(self.closed_by_server(sock))

    def test_a_refusal_written_before_the_body_was_read_closes_the_connection(self):
        body = b'{"argv":["kubectl","get","pods"]}'
        cases = {
            "401 unknown token": ("POST", "/v1/exec", "not-a-token", body),
            "403 wrong role": ("POST", "/v1/exec", self.WATCHER, body),
            "404 unknown route": ("POST", "/v1/a-route-nobody-serves", self.SHELL, body),
            "501 unsupported method": ("PUT", "/v1/exec", self.SHELL, body),
            "413 over the cap": ("POST", "/v1/exec", self.SHELL, b"x" * (self.MAX_REQUEST_BYTES + 1)),
            "200 GET carrying a body": ("GET", "/healthz", None, body),
        }
        for label, (method, path, token, sent) in cases.items():
            with self.subTest(label):
                sock = self.connect()
                self.send(sock, method, path, token, [f"Content-Length: {len(sent)}"], sent)
                status, headers, _ = self.response(sock)
                self.assertEqual(int(label.split()[0]), status)
                self.assertEqual("close", headers.get("connection", "").lower(), headers)
                self.assertTrue(self.closed_by_server(sock), f"{label}: the connection stayed open")

    def test_a_framed_unread_body_within_the_cap_is_drained_before_closing(self):
        # http.client sends headers and body in two writes; when the handler
        # refuses before reading the body, closing with the delayed body still
        # in the receive buffer triggers a TCP reset unless the handler drains
        # the framed body before flushing the response (_end_headers or
        # send_error).
        body = b'{"argv":["kubectl","get","pods"]}'
        cases = {
            "401 unknown token": ("POST", "/v1/exec", "not-a-token"),
            "403 wrong role": ("POST", "/v1/exec", self.WATCHER),
            "404 unknown route": ("POST", "/v1/a-route-nobody-serves", self.SHELL),
            "501 unsupported PUT": ("PUT", "/v1/exec", self.SHELL),
            "501 unsupported DELETE": ("DELETE", "/v1/exec", self.SHELL),
            "501 unsupported PATCH": ("PATCH", "/v1/exec", self.SHELL),
        }
        for label, (method, path, token) in cases.items():
            with self.subTest(label):
                sock = self.connect()
                head = [f"{method} {path} HTTP/1.1", "Host: broker", f"Content-Length: {len(body)}"]
                if token:
                    head.append(f"Authorization: Bearer {token}")
                sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("ascii"))
                readable, _, _ = select.select([sock], [], [], _DRIP_INTERVAL_SECONDS)
                self.assertEqual([], readable, f"{label}: response flushed before request body was drained")
                sock.sendall(body)
                status, headers, _ = self.response(sock)
                self.assertEqual(int(label.split()[0]), status)
                self.assertEqual("close", headers.get("connection", "").lower(), headers)
                self.assertEqual(b"", sock.recv(1), f"{label}: server did not drain and close cleanly")

    def test_an_unauthenticated_body_over_max_request_bytes_is_not_drained_under_route_caps(self):
        # Before authentication, _unread_body_drain_limit caps the drain at
        # max_request_bytes even on routes with higher authenticated body caps
        # (such as /v1/vcs/*, /v1/chat/slack/*, or audit-report PUT) and on
        # pre-auth send_error(501) paths, so an unauthenticated caller cannot
        # make a handler thread read past max_request_bytes before receiving 401
        # or 501.
        over_cap = self.MAX_REQUEST_BYTES + 1
        for method, path, expected_status in (
            ("POST", "/v1/vcs/push", 401),
            ("POST", "/v1/chat/slack/events/ack", 401),
            ("PUT", "/v1/audit-reports/streams/s/runs/r", 401),
            ("PUT", "/v1/exec", 501),
            ("DELETE", "/v1/exec", 501),
            ("PATCH", "/v1/exec", 501),
        ):
            with self.subTest(method=method, path=path):
                sock = self.connect()
                head = [
                    f"{method} {path} HTTP/1.1",
                    "Host: broker",
                    f"Content-Length: {over_cap}",
                    "Authorization: Bearer not-a-token",
                ]
                # Send only the headers: if the server tried to drain over_cap
                # bytes under a higher cap, it would block waiting for the
                # missing body past _CLOSE_WAIT_SECONDS instead of answering
                # immediately. Exercise a kept-open connection after an
                # authenticated request so self.principal from the first request
                # cannot leak into the second request's drain limit.
                self.send(sock, "GET", "/v1/a-route-nobody-serves", self.SHELL)
                self.assertEqual(404, self.response(sock)[0])
                sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("ascii"))
                status, headers, _ = self.response(sock)
                self.assertEqual(expected_status, status)
                self.assertEqual("close", headers.get("connection", "").lower(), headers)
                self.assertTrue(self.closed_by_server(sock))
        for method, path, principal, expected in (
            ("POST", "/v1/vcs/push", None, self.MAX_REQUEST_BYTES),
            ("POST", "/v1/chat/slack/events/ack", None, self.MAX_REQUEST_BYTES),
            ("PUT", "/v1/audit-reports/streams/s/runs/r", None, self.MAX_REQUEST_BYTES),
            ("PUT", "/v1/exec", self.SHELL, self.MAX_REQUEST_BYTES),
            (
                "PUT",
                "/v1/audit-reports/streams/s/runs/r",
                self.SHELL,
                credential_proxy.AUDIT_REPORT_MAX_BYTES,
            ),
        ):
            with self.subTest(principal=principal is not None, method=method, path=path):
                handler = mock.MagicMock(spec=CredentialProxyHandler)
                handler.principal = principal
                handler.command = method
                handler.path = path
                handler.max_request_bytes = self.MAX_REQUEST_BYTES
                self.assertEqual(
                    expected,
                    CredentialProxyHandler._unread_body_drain_limit(handler),
                )

    def test_drain_request_body_runs_at_most_once_per_request(self):
        # When _refused_while_draining calls drain_request_body before _json
        # (or _end_headers drains before handle_one_request's post-dispatch
        # check), _body_drained prevents a second drain wait on the same
        # request if the first drain ended early (e.g. timeout or short read).
        sock1, sock2 = socket.socketpair()
        self.addCleanup(sock1.close)
        self.addCleanup(sock2.close)
        handler = mock.MagicMock()
        handler.connection = sock1
        handler.headers = {"Content-Length": "32"}
        handler.rfile = mock.MagicMock()
        handler.rfile.consumed = 0
        handler._body_start = 0
        handler._body_drained = False
        handler.rfile.read.side_effect = TimeoutError("stalled")
        credential_proxy.drain_request_body(handler, self.MAX_REQUEST_BYTES)
        self.assertTrue(handler._body_drained)
        self.assertEqual(1, handler.rfile.read.call_count)
        credential_proxy.drain_request_body(handler, self.MAX_REQUEST_BYTES)
        self.assertEqual(1, handler.rfile.read.call_count)

    def test_a_body_the_route_read_leaves_the_connection_open(self):
        # The same POST, admitted: the body is consumed, the answer is framed,
        # and the connection carries the next request.
        sock = self.connect()
        body = b'{"argv":["true"]}'
        self.send(sock, "POST", "/v1/exec", self.SHELL, [f"Content-Length: {len(body)}"], body)
        status, headers, _ = self.response(sock)
        self.assertEqual(403, status, "an empty policy blocks the command; the body was read first")
        self.assertNotEqual("close", headers.get("connection", "").lower(), headers)
        self.send(sock, "GET", "/healthz")
        self.assertEqual(200, self.response(sock)[0])

    def test_a_chunked_request_body_closes_the_connection(self):
        # No route reads a chunked body, so it can never be framed as read.
        sock = self.connect()
        self.send(sock, "POST", "/v1/exec", self.SHELL, ["Transfer-Encoding: chunked"], b"0\r\n\r\n")
        status, headers, _ = self.response(sock)
        self.assertEqual("close", headers.get("connection", "").lower(), (status, headers))
        self.assertTrue(self.closed_by_server(sock))

    def test_a_content_length_that_cannot_frame_the_body_closes_the_connection(self):
        # A negative length, or two Content-Length headers that disagree, is
        # a body no route can read to its end (RFC 9112 section 6.3), so the
        # answer closes the connection whatever the route did with the first
        # value it read: a 413 on the negative length without a read, a 413
        # on the zero of a disagreeing pair with the body left on the wire,
        # a 403 after reading the body when the pair's first value was its
        # length. The bytes behind the pair are never read as the next
        # request line.
        body = b'{"argv":["kubectl","get","pods"]}'
        cases = {
            "413 negative": (["Content-Length: -5"], b""),
            "413 two lengths, the first zero": (["Content-Length: 0", f"Content-Length: {len(body)}"], body),
            "403 two lengths, the first the body's": ([f"Content-Length: {len(body)}", "Content-Length: 0"], body),
        }
        for label, (sent_headers, sent) in cases.items():
            with self.subTest(label):
                sock = self.connect()
                self.send(sock, "POST", "/v1/exec", self.SHELL, sent_headers, sent)
                status, headers, _ = self.response(sock)
                self.assertEqual(int(label.split()[0]), status)
                self.assertEqual("close", headers.get("connection", "").lower(), (status, headers))
                self.assertTrue(self.closed_by_server(sock), f"{label}: the connection stayed open")
        # Two that agree frame the body as one does: the route reads it and
        # the connection carries the next request.
        sock = self.connect()
        self.send(sock, "POST", "/v1/exec", self.SHELL, [f"Content-Length: {len(body)}"] * 2, body)
        status, headers, _ = self.response(sock)
        self.assertEqual(403, status, "an empty policy blocks the command; the body was read first")
        self.assertNotEqual("close", headers.get("connection", "").lower(), headers)
        self.send(sock, "GET", "/healthz")
        self.assertEqual(200, self.response(sock)[0])

    def test_a_rejected_request_line_on_a_kept_open_connection_counts_under_other(self):
        # The stdlib resets the command and never the path on a parse failure,
        # so without the handler clearing it a bad second request line would
        # be counted under the first request's route.
        metrics = credential_proxy.ProxyMetrics()
        with mock.patch.object(CredentialProxyHandler, "metrics", metrics):
            sock = self.connect()
            self.send(sock, "GET", "/healthz")
            self.assertEqual(200, self.response(sock)[0])
            # Four words with a version the stdlib accepts, so the 400 is a
            # framed HTTP/1.1 response (a line it reads as HTTP/0.9 is
            # answered body-only, with no status line to read back).
            sock.sendall(b"GET /healthz extra HTTP/1.1\r\n\r\n")
            status, headers, _ = self.response(sock)
        self.assertEqual(400, status)
        self.assertEqual("close", headers.get("connection", "").lower(), headers)
        self.assertTrue(self.closed_by_server(sock))
        self.assertEqual(
            {(credential_proxy.HEALTHZ_PATH, "200"): 1, (credential_proxy.LABEL_OTHER, "400"): 1},
            metrics._requests,
        )

    def test_an_idle_connection_is_closed_at_the_timeout(self):
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            sock = self.connect()
            self.send(sock, "GET", "/healthz")
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                self.assertEqual(200, self.response(sock)[0])
                started = time.monotonic()
                self.assertTrue(self.closed_by_server(sock))
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread logs after the close
            self.assertGreaterEqual(time.monotonic() - started, _SHORT_IDLE_SECONDS * 0.5)
        # An idle close is a debug line, as a peer's EOF is: never the
        # stdlib's "Request timed out" on the access log, one per connection.
        self.assertFalse(
            any(credential_proxy.IDLE_CLOSE_LOG_PREFIX in line for line in logs.output), logs.output
        )
        self.assertTrue(any(line.startswith("DEBUG:") and "closed idle" in line for line in logs.output), logs.output)

    def test_the_timeout_report_is_read_off_the_exception_not_the_stdlibs_wording(self):
        # handle_one_request passes the TimeoutError it caught as log_error's
        # one argument; that, not the message's text, says it was a socket
        # timeout, so a reworded stdlib message is still sorted into the idle
        # close and the stalled request, and never reaches the access log.
        idle = types.SimpleNamespace(raw_requestline=b"", requestline="", _request_stream=None)
        with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
            self.assertTrue(credential_proxy._log_socket_timeout(idle, "Socket timed out: %r", (TimeoutError(),)))
        self.assertTrue(any("closed idle" in line for line in logs.output), logs.output)
        stalled = types.SimpleNamespace(raw_requestline=b"GET /h", requestline="", _request_stream=None)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertTrue(credential_proxy._log_socket_timeout(stalled, "Socket timed out: %r", (TimeoutError(),)))
        self.assertTrue(any("request stalled" in line for line in logs.output), logs.output)
        # With the response's headers flushed, the same report is the peer
        # that stopped reading the body: the response was cut, not stalled
        # before it was written.
        cut = types.SimpleNamespace(raw_requestline=b"GET /h", requestline="GET /h HTTP/1.1", _request_stream=None, _response_started=True)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertTrue(credential_proxy._log_socket_timeout(cut, "Socket timed out: %r", (TimeoutError(),)))
        self.assertTrue(any("response stalled" in line and "requestline=GET /h HTTP/1.1" in line for line in logs.output), logs.output)
        self.assertFalse(any("request stalled" in line for line in logs.output), logs.output)
        # send_error's report, the stdlib's other log_error call, is not one.
        self.assertFalse(credential_proxy._log_socket_timeout(idle, "code %d, message %s", (404, "Not Found")))
        self.assertFalse(credential_proxy._log_socket_timeout(idle, credential_proxy.IDLE_CLOSE_LOG_PREFIX + ": %r", ()))

    def test_a_peer_that_stops_reading_a_relayed_body_is_logged_as_a_cut_response_not_a_stalled_request(self):
        # The relay routes write their body after _end_headers with no
        # handler of their own, under the socket timeout the request read
        # deadline set, so a peer that stops reading for the window ends the
        # write with the TimeoutError the stdlib reports through log_error.
        # That is the response cut mid-body, and the line says so and names
        # the request, rather than the "request stalled before its response"
        # the same report is sorted into when nothing was written; and the
        # next request on the connection, were there one, starts clean. The
        # upstream is stubbed at _relay_fetch with a body wider than the
        # socket's buffers; the peer sends its request and reads nothing.
        relayed = credential_proxy.ApiRelayResponse(status=200, content_type="application/octet-stream", body=b"a" * _UNREAD_RESPONSE_BYTES)
        allowed = credential_proxy.command_policy.Decision(allowed=True, rule_id="test.relay", message="")
        with (
            mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS),
            mock.patch.object(CredentialProxyHandler, "api_relay", object()),
            mock.patch.object(CredentialProxyHandler, "_relay_authorization", return_value="Bearer broker"),
            mock.patch.object(CredentialProxyHandler, "_relay_fetch", return_value=relayed),
            mock.patch.object(credential_proxy.api_policy, "evaluate", return_value=allowed),
            mock.patch.object(credential_proxy.api_policy, "response_projection", return_value=None),
        ):
            sock = self.connect()
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                self.send(sock, "GET", "/v1/gcp/container.googleapis.com/v1/projects/p/locations/l/clusters", self.SHELL)
                deadline = time.monotonic() + _CLOSE_WAIT_SECONDS
                while not any("response stalled" in line for line in logs.output):
                    if time.monotonic() > deadline:
                        self.fail(f"the cut response was not logged: {logs.output}")
                    time.sleep(0.1)
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread finishes logging after the close
        cut = [line for line in logs.output if "response stalled" in line]
        self.assertEqual(1, len(cut), logs.output)
        self.assertTrue(cut[0].startswith("WARNING:"), cut[0])
        self.assertIn("requestline=GET /v1/gcp/container.googleapis.com/v1/projects/p/locations/l/clusters HTTP/1.1", cut[0])
        self.assertFalse(any("request stalled" in line for line in logs.output), logs.output)
        self.assertFalse(any("closed idle" in line for line in logs.output), logs.output)
        self.assertTrue(any("api forwarded" in line for line in logs.output), logs.output)
        self.assertFalse(any(credential_proxy.IDLE_CLOSE_LOG_PREFIX in line for line in logs.output), logs.output)

    def test_a_request_that_stalls_mid_body_is_logged_as_stalled_not_idle(self):
        # The same socket timeout ends the idle wait and a body that stops
        # arriving; the stdlib reports both the same way. A request that
        # arrived and went unanswered is a warning naming it, never the
        # idle close's debug line.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            sock = self.connect()
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                self.send(sock, "POST", "/v1/exec", self.SHELL, [f"Content-Length: {_STALLED_BODY_LENGTH}"], b'{"argv":')
                self.assertTrue(self.closed_by_server(sock))
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread logs after the close
        stalled = [line for line in logs.output if "request stalled" in line]
        self.assertEqual(1, len(stalled), logs.output)
        self.assertTrue(stalled[0].startswith("WARNING:"), stalled[0])
        self.assertIn("POST /v1/exec HTTP/1.1", stalled[0])
        self.assertFalse(any("closed idle" in line for line in logs.output), logs.output)
        self.assertFalse(
            any(credential_proxy.IDLE_CLOSE_LOG_PREFIX in line for line in logs.output), logs.output
        )

    def test_a_body_that_stalls_after_expect_100_continue_is_logged_as_stalled_not_as_a_cut_response(self):
        # Under HTTP/1.1 the stdlib answers `Expect: 100-continue` with an
        # interim 100 from parse_request, through end_headers, before the
        # route runs and before a body byte is read. That interim write is
        # not the response: a body that then never comes is a request that
        # stalled before its response, named with the bytes that arrived,
        # not "response stalled: the peer stopped reading it", which would
        # send an operator to the wrong side of the connection.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            sock = self.connect()
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                self.send(sock, "POST", "/v1/exec", self.SHELL, [f"Content-Length: {_STALLED_BODY_LENGTH}", "Expect: 100-continue"])
                interim = b""
                while not interim.endswith(b"\r\n\r\n"):
                    byte = sock.recv(1)
                    self.assertNotEqual(b"", byte, "closed before the interim response")
                    interim += byte
                self.assertEqual(b"HTTP/1.1 100 Continue\r\n\r\n", interim)
                self.assertTrue(self.closed_by_server(sock), "the stalled connection was not closed")
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread logs after the close
        stalled = [line for line in logs.output if "request stalled" in line]
        self.assertEqual(1, len(stalled), logs.output)
        self.assertTrue(stalled[0].startswith("WARNING:"), stalled[0])
        self.assertIn("requestline=POST /v1/exec HTTP/1.1 ", stalled[0])
        self.assertGreater(int(re.search(r"received_bytes=(\d+)", stalled[0]).group(1)), 0, stalled[0])
        self.assertFalse(any("response stalled" in line for line in logs.output), logs.output)
        self.assertFalse(any("closed idle" in line for line in logs.output), logs.output)

    def test_a_peer_that_drips_its_request_head_is_closed_at_the_window_and_logged_as_stalled(self):
        # One deadline for the request line, the headers and the body
        # together, so a peer that sends a byte inside every per-read timeout
        # is closed at the window all the same, and logged as a request that
        # stalled (with the bytes of it that arrived), never as the idle
        # close: an idle connection sent nothing, this one did.
        exec_head = (
            f"POST /v1/exec HTTP/1.1\r\nHost: broker\r\nAuthorization: Bearer {self.SHELL}\r\n"
            f"Content-Length: {_DRIPPED_HEAD_BYTES}\r\n\r\n"
        ).encode("ascii")
        shapes = (
            ("request line", b"", b"GET /" + b"a" * _DRIPPED_HEAD_BYTES, "requestline= "),
            ("headers", b"GET /healthz HTTP/1.1\r\n", b"Host: broker\r\nX-Padding: " + b"a" * _DRIPPED_HEAD_BYTES, "requestline=GET /healthz HTTP/1.1 "),
            ("body", exec_head, b'{"argv": "' + b"a" * _DRIPPED_HEAD_BYTES, "requestline=POST /v1/exec HTTP/1.1 "),
        )
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            for shape, sent_whole, dripped, named in shapes:
                with self.subTest(shape=shape):
                    # Waited for, not timed: with no whole-request window the
                    # per-read timeout never trips on the drip, and the
                    # connection is held until the drip ends, so half the
                    # drip's length tells the window from its absence, and a
                    # loaded runner can't reach it by stalling (#9467).
                    close_bound = len(dripped) * _DRIP_INTERVAL_SECONDS / 2
                    self.assertGreater(close_bound, 5 * _SHORT_IDLE_SECONDS, "the drip must far outlast the window")
                    sock = self.connect()
                    sock.settimeout(close_bound)
                    stop = threading.Event()
                    self.addCleanup(stop.set)
                    with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                        if sent_whole:
                            sock.sendall(sent_whole)
                        _drip(sock, dripped, stop)
                        started = time.monotonic()
                        try:
                            self.assertTrue(self.closed_by_server(sock), "the dripping connection was not closed")
                        except TimeoutError:
                            self.fail(f"the dripping connection was still open after {close_bound}s: no window ended it")
                        self.assertLess(time.monotonic() - started, close_bound)
                        stop.set()
                        time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread logs after the close
                    stalled = [line for line in logs.output if "request stalled" in line]
                    self.assertEqual(1, len(stalled), logs.output)
                    self.assertTrue(stalled[0].startswith("WARNING:"), stalled[0])
                    self.assertIn(named, stalled[0])
                    received = int(re.search(r"received_bytes=(\d+)", stalled[0]).group(1))
                    self.assertGreater(received, len(sent_whole), stalled[0])
                    self.assertFalse(any("closed idle" in line for line in logs.output), logs.output)

    def test_a_request_line_that_stalls_on_a_kept_open_connection_is_not_logged_under_the_previous_one(self):
        # The stdlib assigns requestline inside parse_request and never resets
        # it, so unless the handler clears it before each request line is
        # read, a second request that stalls inside its line is logged under
        # the first request's line, and the operator chasing the stall is sent
        # to a request that was answered.
        with mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS):
            sock = self.connect()
            self.send(sock, "GET", "/healthz")
            self.assertEqual(200, self.response(sock)[0])
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                sock.sendall(_PARTIAL_REQUEST_LINE)
                self.assertTrue(self.closed_by_server(sock), "the stalled connection was not closed")
                time.sleep(_RESET_SETTLE_SECONDS)  # the handler thread logs after the close
        stalled = [line for line in logs.output if "request stalled" in line]
        self.assertEqual(1, len(stalled), logs.output)
        self.assertIn(f"requestline= received_bytes={len(_PARTIAL_REQUEST_LINE)} ", stalled[0])
        self.assertNotIn("/healthz", stalled[0])

    def test_a_caller_that_stops_reading_a_response_has_its_connection_closed(self):
        # _json gives the write up at RESPONSE_WRITE_TIMEOUT_SECONDS. The
        # response is then incomplete on the wire, so the connection cannot
        # carry another request: it must close, not loop into the idle wait
        # holding its thread and slot with a truncated response on it.
        payload = {"status": "ok", "padding": "a" * _UNREAD_RESPONSE_BYTES}
        with (
            mock.patch.object(credential_proxy, "HEALTHZ_PAYLOAD", payload),
            mock.patch.object(credential_proxy, "RESPONSE_WRITE_TIMEOUT_SECONDS", _SHORT_IDLE_SECONDS),
            self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs,
        ):
            sock = self.connect()
            self.send(sock, "GET", "/healthz")
            deadline = time.monotonic() + _CLOSE_WAIT_SECONDS
            while not any("response not delivered" in line for line in logs.output):
                self.assertLess(time.monotonic(), deadline, "the write to a caller that never reads was not given up on")
                time.sleep(0.1)
        # What was written is drained; EOF follows it on a closed connection,
        # and the recv times out on one kept open for its next request.
        try:
            while sock.recv(1 << 16):
                pass
        except TimeoutError:
            self.fail("the connection was kept open after the response write was given up on")

    def test_the_idle_timeout_is_under_envoys(self):
        # Envoy, the only client, must close an idle connection first, or it
        # would send on one the broker just closed. Every cluster to the
        # broker's socket is held to it, read from the parsed config, so a
        # second cluster cannot hide behind the first's value and a comment
        # or a timeout on the connection manager above is never the one read.
        import yaml
        _assert_every_broker_cluster_idles_under(self, yaml.safe_load(_ENVOY_CONFIG.read_text(encoding="utf-8")))

    def test_the_idle_timeout_pin_holds_every_broker_cluster(self):
        # The pin against #4652's shape: two clusters to the socket, the
        # first in the file carrying a timeout under the broker's and the
        # second none (Envoy's default is an hour), or 0s, which disables the
        # close; each fails, and both under the broker's passes.
        import yaml
        timeout = (
            "      typed_extension_protocol_options:\n"
            "        envoy.extensions.upstreams.http.v3.HttpProtocolOptions:\n"
            "          common_http_protocol_options:\n"
            "            idle_timeout: {}\n"
        )
        runtime, health = "    - name: credential_runtime\n", "    - name: credential_health\n"
        base = _TWO_CLUSTER_ENVOY_CONFIG.replace(health, health + timeout.format("30s"))
        for runtime_timeout in (None, "0s", "3600s"):
            with self.subTest(runtime_timeout=runtime_timeout), self.assertRaises(AssertionError):
                text = base if runtime_timeout is None else base.replace(runtime, runtime + timeout.format(runtime_timeout))
                _assert_every_broker_cluster_idles_under(self, yaml.safe_load(text))
        _assert_every_broker_cluster_idles_under(self, yaml.safe_load(base.replace(runtime, runtime + timeout.format("30s"))))


class ThreadCapTest(_CredentialedUnixServer):
    """Connections past CREDENTIAL_PROXY_MAX_THREADS are answered a 503 on a
    short-lived thread of their own and closed; none spends a handler thread
    or holds the accept loop, and the health-only listener answers meanwhile."""

    def max_threads(self):
        return _SMALL_THREAD_CAP

    def _refused(self):
        """Connect past the cap and return what the connection read.

        Returns once the connection has read the 503 and the close behind it,
        both written on the refusal thread, and the accept loop has counted
        the refusal. The count stamps the server's last refusal, which
        connection_released measures the quiet interval from; a test that
        timed that interval from the 503 alone would, when the accept loop
        stamps late, close a holder whose handler finds the interval
        unexpired and says nothing. Nothing here waits for the refusal
        thread's drain to return or its slot to come back; a test that needs
        the slot waits on _refusal_slots with _wait_for_a_free_slot.
        """
        before = self._last_refusal_stamp()
        extra = self.connect()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send(extra, "GET", "/healthz")
        status, headers, body = self.response(extra)
        self.assertTrue(self.closed_by_server(extra), "the refused connection stayed open")
        extra.close()  # as Envoy does on reading the answer; the drain returns at once
        _wait_until(
            self, lambda: self._last_refusal_stamp() > before,
            lambda: f"the accept loop did not count the refusal within {_CLOSE_WAIT_SECONDS}s",
        )
        return status, headers, body

    def _last_refusal_stamp(self):
        """When the server last counted a refusal, read under the lock the count writes it under."""
        with self.server._refused_lock:
            return self.server._last_refusal_at

    def _wait_for_a_free_slot(self, slots):
        """Block until a closed connection's thread has given one of ``slots`` back; fail at _CLOSE_WAIT_SECONDS."""
        self.assertTrue(slots.acquire(timeout=_CLOSE_WAIT_SECONDS), f"no slot was given back within {_CLOSE_WAIT_SECONDS}s")
        slots.release()

    def _wait_for_cap_held(self):
        """Wait until _SMALL_THREAD_CAP handler threads are running; fail at _CLOSE_WAIT_SECONDS."""
        _wait_until(
            self,
            lambda: sum(
                1 for thread in threading.enumerate()
                if getattr(thread, "_target", None) == self.server.process_request_thread
            ) == _SMALL_THREAD_CAP,
            lambda: f"{_SMALL_THREAD_CAP} handler threads were not running within {_CLOSE_WAIT_SECONDS}s",
        )

    def test_the_connection_past_the_cap_reads_503_and_eof_while_health_answers(self):
        self._burst_is_one_line_and_a_quiet_interval_ends_the_episode()

    def test_the_release_line_is_written_when_the_accept_loop_counts_the_refusal_late(self):
        # The refusal thread writes the 503 before the accept loop counts the
        # refusal, and the count is the stamp the quiet interval is measured
        # from. Here every count lands _REFUSAL_STAMP_LAG_SECONDS after its
        # answer, as a loaded runner once arranged on its own: a refusal
        # helper that returned on the 503 alone would start the quiet-interval
        # sleep ahead of the last stamp, and the closed holder's handler would
        # find the interval unexpired, say nothing, and leave no later handler
        # to say it. The helper waits for the stamp, so the scenario holds.
        count = self.server._count_refusal

        def lagged_count(answered):
            time.sleep(_REFUSAL_STAMP_LAG_SECONDS)
            count(answered)

        with mock.patch.object(self.server, "_count_refusal", lagged_count):
            self._burst_is_one_line_and_a_quiet_interval_ends_the_episode()

    def _burst_is_one_line_and_a_quiet_interval_ends_the_episode(self):
        """Saturate the cap, refuse a burst, free one holder after a quiet interval.

        The body of two tests: the burst is one ALERT line and the health
        listener answers meanwhile; the first holder closed after an interval
        with no refusal has its handler write the release line; the freed
        slot serves the next connection.
        """
        health = credential_proxy.start_health_listener("127.0.0.1", 0)
        self.addCleanup(health.server_close)
        self.addCleanup(health.shutdown)
        # Four handlers blocked: each holds its thread waiting for a request
        # line that never comes.
        holders = [self.connect() for _ in range(_SMALL_THREAD_CAP)]
        self._wait_for_cap_held()
        # A burst inside one interval is one line; then, with the interval
        # shortened, a holder closing after a quiet interval ends the episode.
        with mock.patch.object(credential_proxy, "THREAD_CAP_LOG_INTERVAL_SECONDS", _CLOSE_WAIT_SECONDS):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                for _ in range(_REFUSAL_BURST):
                    status, headers, body = self._refused()
                    self.assertEqual(
                        (503, str(credential_proxy.THREAD_CAP_RETRY_AFTER_SECONDS), "0", "close", b""),
                        (status, headers.get("retry-after"), headers.get("content-length"), headers.get("connection"), body),
                    )
            alerts = [line for line in logs.output if "ALERT" in line and credential_proxy.MAX_THREADS_ENV in line]
            self.assertEqual(1, len(alerts), f"one line for a burst of {_REFUSAL_BURST} refusals, not one each: {logs.output}")
            self.assertEqual(len(alerts), len(logs.output), logs.output)

            started = time.monotonic()
            with urllib.request.urlopen(f"http://127.0.0.1:{health.server_port}/healthz", timeout=_CLOSE_WAIT_SECONDS) as response:
                self.assertEqual((200, {"status": "ok"}), (response.status, json.loads(response.read())))
            self.assertLess(time.monotonic() - started, _HEALTH_ANSWER_SECONDS)

        # A slot comes back when a holder goes; the episode is reported
        # over only once an interval has passed with no refusal. The closed
        # holder's handler writes that line as it returns, so the test waits
        # for the line, inside the shortened interval, rather than sleeping.
        # The sleep is one interval measured from after the last refusal's
        # stamp (_refused returns only once the accept loop has written it),
        # and the handler measures the interval after the sleep ends, so the
        # handler always finds it elapsed.
        with mock.patch.object(credential_proxy, "THREAD_CAP_LOG_INTERVAL_SECONDS", _RESET_SETTLE_SECONDS):
            time.sleep(_RESET_SETTLE_SECONDS)
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                holders[0].close()
                _wait_until(
                    self, lambda: any("thread cap released" in line for line in logs.output),
                    lambda: f"the closed holder's handler did not report the release: {logs.output}",
                )
            released = [line for line in logs.output if "thread cap released" in line]
            self.assertEqual(1, len(released), logs.output)
            self.assertIn(f"{_REFUSAL_BURST - 1} refused since the last line", released[0])
        served = self.connect()
        self.send(served, "GET", "/healthz")
        self.assertEqual(200, self.response(served)[0])

    def test_a_refused_peer_that_holds_its_connection_does_not_hold_the_accept_loop(self):
        holders = [self.connect() for _ in range(_SMALL_THREAD_CAP)]
        self._wait_for_cap_held()
        with mock.patch.object(credential_proxy, "THREAD_CAP_REFUSAL_SECONDS", _LONG_REFUSAL_DRAIN_SECONDS):
            # Refused peers that read their answer and neither close nor send:
            # each drain is parked for longer than any read below may wait.
            parked = []
            for _ in range(credential_proxy.THREAD_CAP_REFUSAL_THREADS):
                sock = self.connect()
                self.assertEqual(503, self.response(sock)[0])
                parked.append(sock)
            # The accept loop is free: a holder's slot comes back and the next
            # connection is served, inside the close wait, with every drain
            # still parked.
            holders[0].close()
            self._wait_for_a_free_slot(self.server._cap_slots)
            served = self.connect()
            self.send(served, "GET", "/healthz")
            self.assertEqual(200, self.response(served)[0])
            served.close()
            self._wait_for_a_free_slot(self.server._cap_slots)
            holders[0] = self.connect()  # the slot is held again
            self._wait_for_cap_held()
            # Past THREAD_CAP_REFUSAL_THREADS parked drains, a refused
            # connection is closed at once and unanswered rather than queued
            # behind a peer that will not close; reading it is EOF or a reset.
            unanswered = self.connect()
            with self.assertRaises((http.client.HTTPException, OSError)):
                self.response(unanswered)
            self.assertTrue(self.closed_by_server(unanswered))
            # A parked peer closing frees its refusal thread; the next refusal
            # is answered again.
            parked[0].close()
            self._wait_for_a_free_slot(self.server._refusal_slots)
            self.assertEqual(503, self._refused()[0])

    def test_the_line_counts_the_refusals_closed_unanswered(self):
        # The line says how the refusals since the last one ended: answered
        # 503 on a refusal thread, or closed unanswered because
        # THREAD_CAP_REFUSAL_THREADS refusals were already waiting on their
        # peers. Driven on the server directly over socket pairs, with all
        # but one refusal slot held by the test and the drain held open by a
        # peer that neither reads nor closes: the first refusal is answered,
        # the two behind it find no slot, and with the interval at zero every
        # refusal writes its own line, so each line counts one.
        server = self.server
        pairs = [socket.socketpair() for _ in range(3)]
        for ours, peer in pairs:
            self.addCleanup(peer.close)
            self.addCleanup(ours.close)
        for _ in range(credential_proxy.THREAD_CAP_REFUSAL_THREADS - 1):
            self.assertTrue(server._refusal_slots.acquire(blocking=False))
            self.addCleanup(server._refusal_slots.release)
        with mock.patch.object(credential_proxy, "THREAD_CAP_REFUSAL_SECONDS", _LONG_REFUSAL_DRAIN_SECONDS), \
                mock.patch.object(credential_proxy, "THREAD_CAP_LOG_INTERVAL_SECONDS", 0):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                for ours, _ in pairs:
                    server.refuse_connection(ours)
                server.connection_released()
            pairs[0][1].settimeout(_CLOSE_WAIT_SECONDS)
            self.assertTrue(pairs[0][1].recv(len(credential_proxy.THREAD_CAP_REFUSAL)).startswith(b"HTTP/1.1 503 "))
            for _, peer in pairs[1:]:
                peer.settimeout(_CLOSE_WAIT_SECONDS)
                self.assertEqual(b"", peer.recv(1), "an unanswered refusal is closed at once")
        alerts = [line for line in logs.output if "ALERT connection refused" in line]
        self.assertEqual(3, len(alerts), logs.output)
        self.assertIn("1 refused since the last line, 1 answered 503 with Retry-After on a refusal thread and 0 closed unanswered", alerts[0])
        for line in alerts[1:]:
            self.assertIn(
                "1 refused since the last line, 0 answered 503 with Retry-After on a refusal thread and 1 closed unanswered "
                f"with {credential_proxy.THREAD_CAP_REFUSAL_THREADS} refusals already waiting on their peers",
                line,
            )
        released = [line for line in logs.output if "thread cap released" in line]
        self.assertEqual(1, len(released), logs.output)
        self.assertIn("0 refused since the last line, 0 answered 503 with Retry-After and 0 closed unanswered", released[0])
        pairs[0][1].close()  # the parked drain reads EOF and gives its slot back

    def test_a_refusal_whose_thread_cannot_start_is_counted_unanswered_on_its_own_line(self):
        # The line that counts a refusal is written once the refusal thread
        # has started, or failed to: a start that fails (RuntimeError: can't
        # start new thread, the regime the cap sits beside) is counted as
        # closed unanswered on that line. Counted before the start, the first
        # refusal of an episode would be flushed as answered and then added
        # to the next line as unanswered, which with no further refusals
        # reads `0 refused, -1 answered, 1 closed unanswered` on the release.
        server = self.server
        ours, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(ours.close)
        real_start = threading.Thread.start

        def failing_start(thread):
            if thread.name == "thread-cap-refusal":
                raise RuntimeError("can't start new thread")
            return real_start(thread)

        with mock.patch.object(threading.Thread, "start", failing_start), \
                mock.patch.object(credential_proxy, "THREAD_CAP_LOG_INTERVAL_SECONDS", 0):
            with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
                server.refuse_connection(ours)
                server.connection_released()
        peer.settimeout(_CLOSE_WAIT_SECONDS)
        self.assertEqual(b"", peer.recv(1), "a refusal with no thread to answer on is closed at once")
        self.assertTrue(any("closed unanswered type=RuntimeError" in line for line in logs.output), logs.output)
        alerts = [line for line in logs.output if "ALERT connection refused" in line]
        self.assertEqual(1, len(alerts), logs.output)
        self.assertIn("1 refused since the last line, 0 answered 503 with Retry-After on a refusal thread and 1 closed unanswered", alerts[0])
        released = [line for line in logs.output if "thread cap released" in line]
        self.assertEqual(1, len(released), logs.output)
        self.assertIn("0 refused since the last line, 0 answered 503 with Retry-After and 0 closed unanswered", released[0])
        # The refusal slot the failed start took is back: every one of them can be taken.
        taken = [server._refusal_slots.acquire(blocking=False) for _ in range(credential_proxy.THREAD_CAP_REFUSAL_THREADS)]
        for was_taken in taken:
            if was_taken:
                server._refusal_slots.release()
        self.assertTrue(all(taken), taken)

    def test_a_slot_is_given_back_when_the_handler_thread_fails_to_start(self):
        # The slot is taken on the accept loop before the handler thread is
        # started; a start that fails (RuntimeError: can't start new thread)
        # must give it back, or every such failure shrinks the cap by one for
        # the life of the process.
        real_start = threading.Thread.start
        failed = threading.Event()
        server = self.server

        def failing_start(thread):
            if thread._target == server.process_request_thread and not failed.is_set():
                failed.set()
                raise RuntimeError("can't start new thread")
            return real_start(thread)

        with mock.patch.object(threading.Thread, "start", failing_start):
            with self.assertLogs(credential_proxy.LOGGER, level="ERROR") as logs:
                dropped = self.connect()
                self.assertTrue(failed.wait(_CLOSE_WAIT_SECONDS), "the handler thread's start was not reached")
                self.assertTrue(self.closed_by_server(dropped))
        self.assertTrue(any("request handler failed" in line and "RuntimeError" in line for line in logs.output), logs.output)
        # Every slot is still there: a full cap of holders is admitted, and
        # the last of them is served rather than refused.
        holders = [self.connect() for _ in range(_SMALL_THREAD_CAP)]
        self._wait_for_cap_held()
        self.send(holders[-1], "GET", "/healthz")
        self.assertEqual(200, self.response(holders[-1])[0])
        self.assertEqual(503, self._refused()[0])

    def test_the_refusal_is_one_complete_response(self):
        refusal = credential_proxy.THREAD_CAP_REFUSAL
        self.assertTrue(refusal.startswith(b"HTTP/1.1 503 "), refusal)
        self.assertTrue(refusal.endswith(b"\r\n\r\n"), refusal)
        self.assertIn(b"\r\nContent-Length: 0\r\n", refusal)
        self.assertIn(b"\r\nConnection: close\r\n", refusal)

    def test_both_credentialed_server_classes_carry_the_cap_and_its_fallback(self):
        for server_class in (credential_proxy.ThreadingUnixHTTPServer, credential_proxy.ThreadingTCPHTTPServer):
            self.assertTrue(issubclass(server_class, credential_proxy.ThreadCap), server_class)
        # With no Envoy config readable, the cap is Envoy's own default for
        # one cluster; the shipped config, which declares its ceilings,
        # derives more (ThreadCapDefaultTest).
        self.assertEqual(1024, credential_proxy.ENVOY_DEFAULT_MAX_CONNECTIONS)
        self.assertEqual(credential_proxy.ENVOY_DEFAULT_MAX_CONNECTIONS, credential_proxy.FALLBACK_MAX_THREADS)
        self.assertEqual(_SMALL_THREAD_CAP, self.server.connection_cap)

    def test_the_cap_comes_from_the_environment_and_a_bad_value_keeps_the_default(self):
        # The default is stood in for here; ThreadCapDefaultTest derives it.
        cases = {None: 1024, "": 1024, "4": 4, "0": 1024, "-3": 1024, "many": 1024}
        for value, expected in cases.items():
            with self.subTest(value=value), mock.patch.dict(os.environ), \
                    mock.patch.object(credential_proxy, "default_max_threads", return_value=1024):
                os.environ.pop(credential_proxy.MAX_THREADS_ENV, None)
                if value is not None:
                    os.environ[credential_proxy.MAX_THREADS_ENV] = value
                self.assertEqual(expected, credential_proxy.thread_cap_from_env())


_REPO_ROOT = Path(__file__).resolve().parents[3]
_ENVOY_CONFIG = _REPO_ROOT / "deploy" / "shared" / "envoy-credential-proxy.yaml"
_DOCKERFILE = _REPO_ROOT / "deploy" / "docker" / "Dockerfile"
# A config of #4652's shape: a runtime cluster at 4096 and a health cluster at
# 64, both to the broker's socket, and a cluster elsewhere that must not
# count. The cap it derives leaves the health route 64 slots when the runtime
# cluster holds every connection its breaker allows.
_TWO_CLUSTER_ENVOY_CONFIG = """
static_resources:
  clusters:
    - name: credential_runtime
      type: STATIC
      circuit_breakers:
        thresholds:
          - priority: DEFAULT
            max_connections: 4096
          - priority: HIGH
            max_connections: 4096
      load_assignment:
        cluster_name: credential_runtime
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    pipe:
                      path: /var/run/credential-proxy/backend.sock
    - name: credential_health
      type: STATIC
      circuit_breakers:
        thresholds:
          - priority: DEFAULT
            max_connections: 64
          - priority: HIGH
            max_connections: 64
      load_assignment:
        cluster_name: credential_health
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    pipe:
                      path: /var/run/credential-proxy/backend.sock
    - name: metadata_server
      type: STATIC
      circuit_breakers:
        thresholds:
          - max_connections: 7
      load_assignment:
        cluster_name: metadata_server
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    socket_address:
                      address: 169.254.169.254
                      port_value: 80
"""
_TWO_CLUSTER_CEILING = 4096 + 64


def yaml_value(text):
    """The Python value pyyaml reads a scalar as, so a test says what the walk was handed."""
    return yaml.safe_load(text)


# proto-JSON's reading of the two fields a threshold carries, written from
# protobuf's rules rather than from the walk under test. An enum field takes
# its value's name, its number, or a string spelling its number; a value
# outside the enum fails Envoy's validation, and any other shape fails the
# load. A UInt32Value takes a JSON number with no fraction or a string
# spelling one, from 0 to 2**32 - 1; anything else fails the load (Envoy
# 1.39.1 and re-checked on 1.39.6, --mode validate, on each shape the tests below name). pyyaml's
# integers are Envoy's: yaml-cpp converts a scalar with the base left to its
# prefix, so both read 010 as 8 and 0x10 as 16, which Envoy's /clusters page
# shows.
_PROTO_ENUM_NAMES = {"DEFAULT": 0, "HIGH": 1}
_UINT32_MAX = 2**32 - 1
_UNREADABLE = object()
_DECIMAL_DIGITS = re.compile(r"[0-9]+\Z")


def _proto_json_enum(value):
    if value is None:
        return 0
    if isinstance(value, bool):
        return _UNREADABLE
    if isinstance(value, str):
        if value in _PROTO_ENUM_NAMES:
            return _PROTO_ENUM_NAMES[value]
        if not _DECIMAL_DIGITS.match(value):
            return _UNREADABLE
        value = int(value)
    if isinstance(value, int) and value in _PROTO_ENUM_NAMES.values():
        return value
    return _UNREADABLE


def _proto_json_uint32(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return _UNREADABLE
    if isinstance(value, str):
        if not _DECIMAL_DIGITS.match(value):
            return _UNREADABLE
        value = int(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or int(value) != value:
            return _UNREADABLE
        value = int(value)
    if isinstance(value, int) and 0 <= value <= _UINT32_MAX:
        return value
    return _UNREADABLE


def _as_the_kernel_resolves(path):
    """A pipe path with every doubled slash and `.` segment collapsed, the
    leading run included (normpath keeps exactly two there; Linux does not)."""
    return "/" + os.path.normpath(path).lstrip("/") if path.startswith("/") else os.path.normpath(path)


def _ceiling_summed_by_hand(config):
    """The rule the broker derives its cap by, written out: per cluster whose
    pipe is the broker's socket (the path normalised, as the kernel reads
    it), the breaker Envoy runs at the DEFAULT priority: the count of the
    first threshold whose priority proto-JSON reads as DEFAULT, 1024 when it
    sets none or there is none. When any threshold in the list has a
    priority or a count proto-JSON would not read, the cluster is read in
    the direction that never refuses a connection Envoy carries: the largest
    count readable anywhere in the list, or 1024, when that is above the
    DEFAULT reading. Summed."""
    total = 0
    for cluster in config["static_resources"]["clusters"]:
        paths = [
            _as_the_kernel_resolves(str(endpoint["endpoint"]["address"].get("pipe", {}).get("path")))
            for locality in cluster["load_assignment"]["endpoints"]
            for endpoint in locality["lb_endpoints"]
        ]
        if "/var/run/credential-proxy/backend.sock" not in paths:
            continue
        thresholds = cluster.get("circuit_breakers", {}).get("thresholds") or []
        readings = [
            (_proto_json_enum(t.get("priority")), _proto_json_uint32(t.get("max_connections")))
            for t in thresholds
        ]
        at_default = [count for priority, count in readings if priority == 0]
        envoy = at_default[0] if at_default and isinstance(at_default[0], int) else 1024
        if any(priority is _UNREADABLE or count is _UNREADABLE for priority, count in readings):
            envoy = max([envoy, 1024] + [count for _, count in readings if isinstance(count, int)])
        total += envoy
    return total


_ENVOY_HTTP_PROTOCOL_OPTIONS = "envoy.extensions.upstreams.http.v3.HttpProtocolOptions"
_ENVOY_DURATION_SECONDS = re.compile(r"^(\d+(?:\.\d+)?)s$")
# Deep enough for pyyaml's composer to raise RecursionError on the default
# recursion limit (it does at a tenth of this); yaml-cpp, which Envoy reads
# the same file with, has no such limit.
_NESTED_PAST_THE_RECURSION_LIMIT = 10000


def _assert_every_broker_cluster_idles_under(case, config):
    """Every cluster to the broker's socket sets an upstream idle_timeout
    above 0s (which disables Envoy's idle close) and under the broker's."""
    clusters = [
        cluster
        for cluster in config["static_resources"]["clusters"]
        if credential_proxy._cluster_forwards_to_broker(cluster)
    ]
    case.assertTrue(clusters, "no cluster to the broker's socket")
    for cluster in clusters:
        options = cluster.get("typed_extension_protocol_options", {}).get(_ENVOY_HTTP_PROTOCOL_OPTIONS, {})
        value = options.get("common_http_protocol_options", {}).get("idle_timeout")
        case.assertIsNotNone(value, f"cluster {cluster.get('name')} sets no idle_timeout; Envoy's default is an hour")
        match = _ENVOY_DURATION_SECONDS.match(str(value))
        case.assertIsNotNone(match, f"cluster {cluster.get('name')} idle_timeout {value!r} is not a seconds duration")
        seconds = float(match.group(1))
        case.assertGreater(seconds, 0, f"cluster {cluster.get('name')}: 0s disables Envoy's idle timeout")
        case.assertLess(seconds, credential_proxy.KEEPALIVE_IDLE_SECONDS, f"cluster {cluster.get('name')}")


class ThreadCapDefaultTest(unittest.TestCase):
    """With CREDENTIAL_PROXY_MAX_THREADS unset, the cap is the sum of Envoy's
    connection ceilings to the broker's socket, read from Envoy's config, so
    the breaker refuses before the cap and a second cluster to the socket
    keeps slots of its own."""

    def _derived(self, text):
        import yaml
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "envoy.yaml"
        path.write_text(text, encoding="utf-8")
        try:
            config = yaml.safe_load(text)
        except yaml.YAMLError:
            config = None
        return path, credential_proxy.default_max_threads(paths=(path,)), config

    def test_the_default_is_the_sum_of_envoys_ceilings_in_the_shipped_config(self):
        import yaml
        config = yaml.safe_load(_ENVOY_CONFIG.read_text(encoding="utf-8"))
        # The shipped config names a cluster to the socket the broker serves:
        # otherwise the derivation and the sum below would both fall back to
        # 1024 and agree about nothing.
        self.assertIsNotNone(credential_proxy.envoy_broker_connection_ceiling(config))
        expected = _ceiling_summed_by_hand(config)
        self.assertEqual(expected, credential_proxy.default_max_threads(paths=(_ENVOY_CONFIG,)))
        # serve()'s reader takes the same path when the environment names no cap.
        with mock.patch.dict(os.environ), mock.patch.object(credential_proxy, "ENVOY_CONFIG_PATHS", (_ENVOY_CONFIG,)):
            os.environ.pop(credential_proxy.MAX_THREADS_ENV, None)
            self.assertEqual(expected, credential_proxy.thread_cap_from_env())
        # A cluster without circuit_breakers is at Envoy's default ceiling, so
        # the derived cap is never under the breaker, whatever the config sets.
        self.assertGreaterEqual(expected, credential_proxy.ENVOY_DEFAULT_MAX_CONNECTIONS)

    def test_a_runtime_and_a_health_cluster_to_the_socket_sum_and_a_cluster_elsewhere_does_not(self):
        path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG)
        self.assertEqual(_TWO_CLUSTER_CEILING, derived)
        self.assertEqual(_ceiling_summed_by_hand(config), derived)
        # Per cluster the priorities are not summed: one route runs at one
        # priority, and the shipped routes set none.
        self.assertEqual(4096 + 64, credential_proxy.envoy_broker_connection_ceiling(config))

    def test_a_threshold_or_a_cluster_that_sets_no_ceiling_counts_envoys_default(self):
        text = _TWO_CLUSTER_ENVOY_CONFIG.replace("            max_connections: 4096\n", "")
        path, derived, config = self._derived(text)
        self.assertEqual(1024 + 64, derived)
        health_breaker = (
            "      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n"
            "            max_connections: 64\n          - priority: HIGH\n            max_connections: 64\n"
        )
        self.assertIn(health_breaker, text)
        path, derived, config = self._derived(text.replace(health_breaker, ""))
        self.assertEqual(1024 + 1024, derived)

    def test_no_readable_config_falls_back_to_envoys_default_with_a_warning(self):
        missing = Path(tempfile.gettempdir()) / "no-such-envoy-config.yaml"
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual(credential_proxy.FALLBACK_MAX_THREADS, credential_proxy.default_max_threads(paths=(missing,)))
        self.assertTrue(any("thread cap default is 1024" in line for line in logs.output), logs.output)
        # A config that does not parse, or names no cluster to the socket, is
        # passed over for the next path, and the fallback stands when none is left.
        for text in ("static_resources: [\n", "static_resources:\n  clusters: []\n", "clusters:\n  - name: x\n"):
            with self.subTest(text=text), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                _, derived, _ = self._derived(text)
                self.assertEqual(credential_proxy.FALLBACK_MAX_THREADS, derived)
                self.assertTrue(any("not read for the thread cap" in line for line in logs.output), logs.output)
        import yaml
        passed_over = Path(tempfile.mkdtemp()) / "no-broker-cluster.yaml"
        passed_over.write_text("static_resources:\n  clusters: []\n", encoding="utf-8")
        self.assertEqual(
            _ceiling_summed_by_hand(yaml.safe_load(_ENVOY_CONFIG.read_text(encoding="utf-8"))),
            credential_proxy.default_max_threads(paths=(passed_over, _ENVOY_CONFIG)),
        )

    def test_a_config_that_is_not_utf8_is_passed_over_and_does_not_stop_the_start(self):
        # Readable and not UTF-8 (a CP1252 em dash pasted into a comment when
        # an operator raises the breaker) is passed over for the next path,
        # as an unreadable file is, and the fallback stands when none is
        # left; the start takes the documented fallback, not a crash loop.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        not_utf8 = Path(tmp.name) / "envoy.yaml"
        not_utf8.write_bytes(b"# raised \x97 for the fleet\n" + _ENVOY_CONFIG.read_bytes())
        with self.assertRaises(UnicodeDecodeError):
            not_utf8.read_text(encoding="utf-8")
        import yaml
        expected = _ceiling_summed_by_hand(yaml.safe_load(_ENVOY_CONFIG.read_text(encoding="utf-8")))
        self.assertEqual(expected, credential_proxy.default_max_threads(paths=(not_utf8, _ENVOY_CONFIG)))
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual(credential_proxy.FALLBACK_MAX_THREADS, credential_proxy.default_max_threads(paths=(not_utf8,)))
        self.assertTrue(any("thread cap default is 1024" in line for line in logs.output), logs.output)
        with mock.patch.dict(os.environ), mock.patch.object(credential_proxy, "ENVOY_CONFIG_PATHS", (not_utf8,)):
            os.environ.pop(credential_proxy.MAX_THREADS_ENV, None)
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertEqual(credential_proxy.FALLBACK_MAX_THREADS, credential_proxy.thread_cap_from_env())

    def test_a_config_the_parser_or_the_walk_cannot_read_is_passed_over_not_a_crash(self):
        # The derivation is fail-safe: whatever the parse or the walk raises,
        # the path is passed over for the next and the start takes the
        # fallback, never a crash loop. Two shapes the YAMLError guard did not
        # cover: a document nested past pyyaml's recursion limit, and a
        # superscript in a quoted count, which str.isdigit admits and int
        # refuses (Envoy reads neither as a count; the broker reads its
        # default of 1024 for the superscript and passes the document over).
        import yaml
        nested = "[" * _NESTED_PAST_THE_RECURSION_LIMIT + "]" * _NESTED_PAST_THE_RECURSION_LIMIT + "\n"
        with self.assertRaises(RecursionError):
            yaml.safe_load(nested)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        unparsable = Path(tmp.name) / "nested.yaml"
        unparsable.write_text(nested, encoding="utf-8")
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual(credential_proxy.FALLBACK_MAX_THREADS, credential_proxy.default_max_threads(paths=(unparsable,)))
        self.assertTrue(any("RecursionError" in line and "not read for the thread cap" in line for line in logs.output), logs.output)
        expected = _ceiling_summed_by_hand(yaml.safe_load(_ENVOY_CONFIG.read_text(encoding="utf-8")))
        with mock.patch.dict(os.environ), mock.patch.object(credential_proxy, "ENVOY_CONFIG_PATHS", (unparsable, _ENVOY_CONFIG)):
            os.environ.pop(credential_proxy.MAX_THREADS_ENV, None)
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertEqual(expected, credential_proxy.thread_cap_from_env())
        superscript = "\u00b2"
        self.assertTrue(superscript.isdigit() and not superscript.isdecimal())
        self.assertIsNone(credential_proxy._connection_count(superscript))
        text = _TWO_CLUSTER_ENVOY_CONFIG.replace("            max_connections: 4096\n", f'            max_connections: "{superscript}"\n', 1)
        path, derived, config = self._derived(text)
        # Not a count, so the cluster is read as the largest count declared
        # beside it, the HIGH threshold's 4096 (the fail-toward-larger rule).
        self.assertEqual(4096 + 64, derived)
        self.assertEqual(_ceiling_summed_by_hand(config), derived)
        # Nothing the walk raises leaves the derivation either.
        with (
            mock.patch.object(credential_proxy, "envoy_broker_connection_ceiling", side_effect=TypeError("unforeseen shape")),
            self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs,
        ):
            self.assertEqual(credential_proxy.FALLBACK_MAX_THREADS, credential_proxy.default_max_threads(paths=(path,)))
        self.assertTrue(any("TypeError" in line and "not read for the thread cap" in line for line in logs.output), logs.output)

    def test_the_default_priority_threshold_is_the_ceiling_not_the_largest_listed(self):
        # Envoy keeps a breaker per priority and applies its default to a
        # priority no threshold names; the routes run at DEFAULT. So a list
        # naming only HIGH leaves the DEFAULT pool at 1024, whatever HIGH
        # says, a HIGH threshold above DEFAULT's does not raise it, a
        # threshold that names no priority is DEFAULT's, and of two at
        # DEFAULT the first is the one Envoy reads.
        runtime_breaker = (
            "      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n"
            "            max_connections: 4096\n          - priority: HIGH\n            max_connections: 4096\n"
        )
        self.assertIn(runtime_breaker, _TWO_CLUSTER_ENVOY_CONFIG)
        cases = {
            "      circuit_breakers:\n        thresholds:\n          - priority: HIGH\n            max_connections: 64\n": 1024,
            "      circuit_breakers:\n        thresholds:\n          - priority: HIGH\n            max_connections: 8192\n"
            "          - priority: DEFAULT\n            max_connections: 2048\n": 2048,
            "      circuit_breakers:\n        thresholds:\n          - max_connections: 512\n": 512,
            "      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n            max_connections: 256\n"
            "          - priority: DEFAULT\n            max_connections: 4096\n": 256,
        }
        for breaker, runtime_ceiling in cases.items():
            with self.subTest(breaker=breaker):
                path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG.replace(runtime_breaker, breaker))
                self.assertEqual(runtime_ceiling + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)

    def test_a_quoted_max_connections_is_a_count_and_a_word_is_not(self):
        # Envoy's proto-JSON reading of a UInt32Value accepts "4096", so the
        # breaker runs at it and the cap has to as well; a value that is not
        # a count is warned about and the cluster read as the largest count
        # declared beside it (the HIGH threshold's 4096 here), or Envoy's
        # default when the unreadable threshold is alone.
        for value, expected in (('"4096"', 4096), ("'64'", 64), ('"lots"', 4096), ('"-1"', 4096), ("true", 4096)):
            with self.subTest(value=value):
                text = _TWO_CLUSTER_ENVOY_CONFIG.replace("            max_connections: 4096\n", f"            max_connections: {value}\n", 1)
                path, derived, config = self._derived(text)
                self.assertEqual(expected + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
        alone = "      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n            max_connections: lots\n"
        runtime_breaker = (
            "      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n"
            "            max_connections: 4096\n          - priority: HIGH\n            max_connections: 4096\n"
        )
        path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG.replace(runtime_breaker, alone))
        self.assertEqual(1024 + 64, derived)

    def test_a_numeric_or_null_priority_is_the_priority_envoy_reads(self):
        # proto-JSON, which Envoy reads the config through, takes an enum by
        # its name or its number: `priority: 0` is DEFAULT and `priority: 1`
        # is HIGH, and an explicit null is the unset field, DEFAULT. So the
        # runtime threshold spelt either way is the ceiling Envoy runs at,
        # and the cap has to read it as such rather than fall to 1024 and
        # refuse connections Envoy's breaker would have carried.
        runtime_default = "          - priority: DEFAULT\n            max_connections: 4096\n"
        self.assertIn(runtime_default, _TWO_CLUSTER_ENVOY_CONFIG)
        cases = {
            "          - priority: 0\n            max_connections: 4096\n": 4096,
            "          - priority: null\n            max_connections: 4096\n": 4096,
            "          - priority: ~\n            max_connections: 4096\n": 4096,
            "          - priority: 1\n            max_connections: 4096\n": 1024,
            "          - priority: 1\n            max_connections: 8192\n          - priority: 0\n            max_connections: 2048\n": 2048,
        }
        for threshold, runtime_ceiling in cases.items():
            with self.subTest(threshold=threshold):
                path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG.replace(runtime_default, threshold))
                self.assertEqual(runtime_ceiling + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
        for value in (None, "DEFAULT", 0):
            self.assertEqual(0, credential_proxy._routing_priority(value), value)
        for value in ("HIGH", 1):
            self.assertEqual(1, credential_proxy._routing_priority(value), value)

    def test_a_priority_or_a_count_envoy_would_not_read_is_a_warning_naming_the_cluster(self):
        # A spelling that is neither a RoutingPriority's name nor its number
        # (a lower-case name, a bool, a float, a number past the enum) is a
        # config Envoy would not load, as is a max_connections that is not
        # a count (a word, a fraction, a bool, a negative, one past UInt32).
        # Each is a WARNING naming the cluster and the value, so the
        # divergence from Envoy's reading is visible at startup, and the
        # cluster is then read in the direction that costs nothing: the
        # largest count declared in its list when that is above the DEFAULT
        # reading (here the HIGH threshold's 4096 beside the unread one, or
        # the unread threshold's own readable count), else Envoy's default.
        runtime_breaker = (
            "      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n"
            "            max_connections: 4096\n          - priority: HIGH\n            max_connections: 4096\n"
        )
        runtime_default = "          - priority: DEFAULT\n            max_connections: 4096\n"
        for priority in ("default", "true", "0.0", "2"):
            with self.subTest(priority=priority), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                text = _TWO_CLUSTER_ENVOY_CONFIG.replace(runtime_default, f"          - priority: {priority}\n            max_connections: 4096\n")
                path, derived, config = self._derived(text)
                self.assertEqual(4096 + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
            self.assertTrue(
                any("credential_runtime" in line and "priority" in line and "not a RoutingPriority" in line for line in logs.output),
                logs.output,
            )
            self.assertTrue(any("largest count declared, 4096, is read for the thread cap rather than 1024" in line for line in logs.output), logs.output)
            self.assertIsNone(credential_proxy._routing_priority(yaml_value(priority)))
        for count in ("lots", "4096.5", "true", "-1", '"-1"', "4294967296"):
            with self.subTest(count=count, beside="HIGH at 4096"), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                text = _TWO_CLUSTER_ENVOY_CONFIG.replace("            max_connections: 4096\n", f"            max_connections: {count}\n", 1)
                path, derived, config = self._derived(text)
                self.assertEqual(4096 + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
            self.assertTrue(
                any("credential_runtime" in line and "max_connections" in line and "not a count" in line for line in logs.output),
                logs.output,
            )
            with self.subTest(count=count, beside="nothing"), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                alone = f"      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n            max_connections: {count}\n"
                path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG.replace(runtime_breaker, alone))
                self.assertEqual(1024 + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
            self.assertFalse(any("largest count declared" in line for line in logs.output), logs.output)
        # A threshold that sets no count is Envoy's default without a
        # warning: that is a config Envoy loads, and the reading agrees.
        with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
            path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG.replace("            max_connections: 4096\n", ""))
        self.assertEqual(1024 + 64, derived)

    def test_a_quoted_digit_priority_is_the_number_envoy_reads(self):
        # pyyaml keeps a quoted scalar a string, and so does Envoy's YAML
        # loader; proto-JSON, given a string that is not an enum value's
        # name, reads the number it spells. Envoy 1.39.1 and 1.39.6 load
        # `priority: "0"` and its /clusters page shows the DEFAULT breaker at
        # that threshold's count, so the cap has to read it the same way
        # rather than fall to 1024 under a breaker of 4096; `"2"` fails
        # Envoy's enum validation and is not a priority here either.
        runtime_default = "          - priority: DEFAULT\n            max_connections: 4096\n"
        cases = {
            '          - priority: "0"\n            max_connections: 4096\n': 4096,
            "          - priority: '1'\n            max_connections: 4096\n": 1024,
            '          - priority: HIGH\n            max_connections: 64\n          - priority: "0"\n            max_connections: 2048\n': 2048,
        }
        for threshold, runtime_ceiling in cases.items():
            with self.subTest(threshold=threshold), self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG.replace(runtime_default, threshold))
                self.assertEqual(runtime_ceiling + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
        self.assertEqual(0, credential_proxy._routing_priority("0"))
        self.assertEqual(1, credential_proxy._routing_priority("1"))
        for value in ("2", "-0", "0.0", "", " 0"):
            self.assertIsNone(credential_proxy._routing_priority(value), value)

    def test_a_count_is_bounded_by_uint32_and_an_integer_is_read_as_envoy_reads_it(self):
        # max_connections is a UInt32Value: Envoy 1.39.1 and 1.39.6 refuse to load
        # 4294967296 (`integer out of range`) and loads 4294967295, so the
        # first is not a count and the second is. An integer pyyaml read
        # from the file needs no re-reading: yaml-cpp converts a scalar with
        # the base left to its prefix, so Envoy's /clusters page shows 010 as
        # a breaker of 8, 0x10 as 16 and 08 (a string to pyyaml, a decimal
        # to proto-JSON) as 8, each as the walk reads it.
        cases = (("4294967295", 4294967295), ("010", 8), ("0x10", 16), ("08", 8))
        for value, expected in cases:
            with self.subTest(value=value), self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                text = _TWO_CLUSTER_ENVOY_CONFIG.replace("            max_connections: 4096\n", f"            max_connections: {value}\n", 1)
                path, derived, config = self._derived(text)
                self.assertEqual(expected + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
        self.assertEqual(2**32 - 1, credential_proxy._connection_count(2**32 - 1))
        self.assertEqual(2**32 - 1, credential_proxy._connection_count(str(2**32 - 1)))
        for value in (2**32, str(2**32), float(2**32)):
            self.assertIsNone(credential_proxy._connection_count(value), value)

    def test_a_threshold_the_walk_cannot_read_errs_above_envoys_breaker_not_below(self):
        # The two ways of being wrong are not alike: a cap above Envoy's
        # breaker never fires, since Envoy refuses first, while a cap below
        # it refuses with the broker's own 503 connections Envoy would have
        # carried. So a threshold whose priority or count the walk cannot
        # read makes the cluster's ceiling the largest count declared in its
        # list, or 1024, whichever is larger, and the warning says which
        # reading was taken; a spelling the walk did not foresee then costs
        # a cap that does nothing rather than a 503 storm.
        runtime_breaker = (
            "      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n"
            "            max_connections: 4096\n          - priority: HIGH\n            max_connections: 4096\n"
        )
        self.assertIn(runtime_breaker, _TWO_CLUSTER_ENVOY_CONFIG)
        cases = (
            ("      circuit_breakers:\n        thresholds:\n          - priority: bogus\n            max_connections: 4096\n", 4096, "largest count declared, 4096, is read for the thread cap rather than 1024"),
            ("      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n            max_connections: 2048\n"
             "          - priority: bogus\n            max_connections: 8192\n", 8192, "largest count declared, 8192, is read for the thread cap rather than 2048"),
            ("      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n            max_connections: 2048\n"
             "          - priority: bogus\n            max_connections: 1\n", 2048, None),
            ("      circuit_breakers:\n        thresholds:\n          - priority: DEFAULT\n            max_connections: lots\n"
             "          - priority: HIGH\n            max_connections: 512\n", 1024, None),
        )
        for breaker, runtime_ceiling, taken in cases:
            with self.subTest(breaker=breaker), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                path, derived, config = self._derived(_TWO_CLUSTER_ENVOY_CONFIG.replace(runtime_breaker, breaker))
                self.assertEqual(runtime_ceiling + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
            if taken is None:
                self.assertFalse(any("largest count declared" in line for line in logs.output), logs.output)
            else:
                self.assertTrue(any("credential_runtime" in line and taken in line for line in logs.output), logs.output)

    def test_a_whole_number_float_count_is_the_count_envoy_reads(self):
        # proto-JSON reads 4096.0 into a UInt32Value as 4096, so the breaker
        # runs at it; the cap reads it the same way, and a fraction is not a
        # count: the cluster is then read as the largest count declared
        # beside it, the HIGH threshold's 4096.
        for value, expected in (("4096.0", 4096), ("64.0", 64), ("4096.5", 4096)):
            with self.subTest(value=value):
                text = _TWO_CLUSTER_ENVOY_CONFIG.replace("            max_connections: 4096\n", f"            max_connections: {value}\n", 1)
                path, derived, config = self._derived(text)
                self.assertEqual(expected + 64, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
        self.assertEqual(4096, credential_proxy._connection_count(4096.0))
        for value in (4096.5, float("inf"), float("nan"), -1.0, True):
            self.assertIsNone(credential_proxy._connection_count(value), value)

    def test_the_brokers_socket_path_is_compared_normalised(self):
        # A doubled slash or a `.` segment names the same socket to the
        # kernel, so Envoy connects to the broker through it; the cluster
        # counts, where a string comparison would read 1024 for the runtime
        # cluster against a breaker of 4096.
        # The leading run too: normpath keeps a path that begins with exactly
        # two slashes, and Linux reads it as the root all the same, so the
        # runtime cluster spelt that way counts (where it was passed over
        # without a line, the probe's cluster having matched).
        spellings = (
            "/var/run/credential-proxy//backend.sock",
            "/var/run/credential-proxy/./backend.sock",
            "//var/run/credential-proxy/backend.sock",
            "///var/run/credential-proxy/backend.sock",
        )
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                text = _TWO_CLUSTER_ENVOY_CONFIG.replace("path: /var/run/credential-proxy/backend.sock\n", f"path: {spelling}\n", 1)
                path, derived, config = self._derived(text)
                self.assertEqual(_TWO_CLUSTER_CEILING, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
            with self.subTest(spelling=spelling, clusters="both"):
                # As the only spelling of the socket: read, with no
                # "names no cluster" warning and no fallback to 1024.
                text = _TWO_CLUSTER_ENVOY_CONFIG.replace("path: /var/run/credential-proxy/backend.sock\n", f"path: {spelling}\n")
                with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                    path, derived, config = self._derived(text)
                self.assertEqual(_TWO_CLUSTER_CEILING, derived)
                self.assertEqual(_ceiling_summed_by_hand(config), derived)
        self.assertEqual("/var/run/credential-proxy/backend.sock", credential_proxy._normalised_pipe_path("//var/run/credential-proxy/./backend.sock"))
        self.assertEqual("relative/backend.sock", credential_proxy._normalised_pipe_path("relative//backend.sock"))
        self.assertFalse(credential_proxy._cluster_forwards_to_broker(
            {"load_assignment": {"endpoints": [{"lb_endpoints": [{"endpoint": {"address": {"pipe": {"path": "/var/run/credential-proxy/other.sock"}}}}]}]}}
        ))

    def test_a_pinned_cap_reads_no_config_and_logs_no_derivation(self):
        # The environment is read first: a pinned cap derives nothing, so an
        # operator who pins it on a layout with no config at either path gets
        # no warning about a default that is not in force.
        with (
            mock.patch.dict(os.environ, {credential_proxy.MAX_THREADS_ENV: "7"}),
            mock.patch.object(credential_proxy, "default_max_threads", side_effect=AssertionError("derived under a pinned cap")),
            self.assertNoLogs(credential_proxy.LOGGER),
        ):
            self.assertEqual(7, credential_proxy.thread_cap_from_env())
        # A value that is not a count still takes the derived default, with the grammar's warning.
        with (
            mock.patch.dict(os.environ, {credential_proxy.MAX_THREADS_ENV: "many"}),
            mock.patch.object(credential_proxy, "default_max_threads", return_value=4160),
            self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs,
        ):
            self.assertEqual(4160, credential_proxy.thread_cap_from_env())
        self.assertTrue(any("not a positive integer" in line for line in logs.output), logs.output)

    def test_the_images_copy_of_the_config_is_read_first_and_the_dockerfile_puts_it_there(self):
        self.assertEqual(credential_proxy.ENVOY_CONFIG_PATH, credential_proxy.ENVOY_CONFIG_PATHS[0])
        self.assertEqual(_ENVOY_CONFIG, credential_proxy.ENVOY_CONFIG_PATHS[1])
        self.assertIn(
            f"deploy/shared/envoy-credential-proxy.yaml {credential_proxy.ENVOY_CONFIG_PATH}",
            _DOCKERFILE.read_text(encoding="utf-8"),
        )


_LISTENER_PORTS_ENVOY_CONFIG = """
static_resources:
  listeners:
    - name: quoted
      address:
        socket_address:
          address: 127.0.0.1
          port_value: "8770"
    - address:
        socket_address:
          address: 127.0.0.1
          port_value: 8771
    - name: whole_float
      address:
        socket_address:
          address: 127.0.0.1
          port_value: 8772.0
    - name: on_a_pipe
      address:
        pipe:
          path: /var/run/envoy/admin.sock
    - name: ephemeral
      address:
        socket_address:
          address: 127.0.0.1
          port_value: 0
    - name: past_the_range
      address:
        socket_address:
          address: 127.0.0.1
          port_value: 70000
    - name: a_bool
      address:
        socket_address:
          address: 127.0.0.1
          port_value: true
    - name: a_word
      address:
        socket_address:
          address: 127.0.0.1
          port_value: eight
    - name: second_on_8771
      address:
        socket_address:
          address: 0.0.0.0
          port_value: 8771
"""


class EnvoyListenerPortsTest(unittest.TestCase):
    """The ports Envoy's listeners bind, read from its config so the metrics
    and health listeners can be refused them by name: Envoy runs in the
    broker's container after the broker, and a port the broker took first is
    one Envoy's bind fails on."""

    def _written(self, text, encoding="utf-8"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "envoy.yaml"
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding=encoding)
        return path

    def test_the_shipped_config_names_the_credentialed_and_the_health_listener(self):
        import yaml
        ports = credential_proxy.envoy_listener_ports_in(yaml.safe_load(_ENVOY_CONFIG.read_text(encoding="utf-8")))
        self.assertEqual({8765: "credential_proxy", 8768: "credential_health"}, ports)
        # The credentialed listener's port is the broker's own default, so
        # the two refusals (by args.port and by Envoy's list) agree on it.
        with mock.patch.dict(os.environ), mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            os.environ.pop("CREDENTIAL_PROXY_PORT", None)
            self.assertIn(credential_proxy.parse_args().port, ports)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            self.assertEqual(ports, credential_proxy.envoy_listener_ports(paths=(_ENVOY_CONFIG,)))
        self.assertTrue(any("8768 (credential_health)" in line and str(_ENVOY_CONFIG) in line for line in logs.output), logs.output)

    def test_a_port_is_read_as_envoy_reads_a_uint32_and_nothing_else_is_a_port(self):
        import yaml
        ports = credential_proxy.envoy_listener_ports_in(yaml.safe_load(_LISTENER_PORTS_ENVOY_CONFIG))
        # A quoted digit string and a whole float are the integer; an unnamed
        # listener maps to ""; a pipe, port 0, a value past 65535, a bool and
        # a word bind no TCP port Envoy would load; the first listener on a
        # port keeps its name.
        self.assertEqual({8770: "quoted", 8771: "", 8772: "whole_float"}, ports)
        for shape in (None, [], "listeners", {"static_resources": {"listeners": "none"}}, {"static_resources": {"listeners": [None, 3]}}):
            with self.subTest(shape=shape):
                self.assertEqual({}, credential_proxy.envoy_listener_ports_in(shape))

    def test_the_first_readable_config_decides_and_none_readable_is_empty_with_a_warning(self):
        missing = self._written("").parent / "absent.yaml"
        broken = self._written("static_resources: [")
        not_utf8 = self._written(b"\xff\xfe static_resources: {}")
        first = self._written("static_resources:\n  listeners:\n    - name: first\n      address:\n        socket_address:\n          port_value: 8780\n")
        second = self._written("static_resources:\n  listeners:\n    - name: second\n      address:\n        socket_address:\n          port_value: 8781\n")
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual({8780: "first"}, dict(credential_proxy.envoy_listener_ports((missing, broken, not_utf8, first, second))))
        self.assertTrue(any("does not parse as YAML" in line and "the listener ports" in line for line in logs.output), logs.output)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual({}, dict(credential_proxy.envoy_listener_ports((missing, broken, not_utf8))))
        self.assertTrue(any("no Envoy config is readable" in line and str(missing) in line for line in logs.output), logs.output)
        self.assertEqual({}, dict(credential_proxy.envoy_listener_ports(())))

    def test_a_walk_that_raises_costs_the_ports_not_the_start(self):
        path = self._written("static_resources: {}")
        with mock.patch.object(credential_proxy, "envoy_listener_ports_in", side_effect=TypeError("unforeseen")), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual({}, dict(credential_proxy.envoy_listener_ports((path,))))
        self.assertTrue(any("could not be walked" in line and "TypeError" in line for line in logs.output), logs.output)


class HealthListenerTest(unittest.TestCase):
    """GET /healthz on a port of its own, bounded as the metrics listener is."""

    def _listener(self):
        server = credential_proxy.start_health_listener("127.0.0.1", 0)
        self.assertIsInstance(server, credential_proxy.HealthServer)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_healthz_is_answered_and_nothing_else_is(self):
        port = self._listener()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=_CLOSE_WAIT_SECONDS) as response:
            self.assertEqual(200, response.status)
            self.assertEqual({"status": "ok"}, json.loads(response.read()))
            self.assertEqual(credential_proxy.HEALTH_SERVER_HEADER, response.headers.get("Server", "").strip())
        for path in ("/metrics", "/v1/exec", "/"):
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=_CLOSE_WAIT_SECONDS)
            self.assertEqual(404, refused.exception.code)

    def test_the_listener_carries_the_metrics_listeners_bounds(self):
        self.assertTrue(issubclass(credential_proxy.HealthServer, credential_proxy.MetricsServer))
        self.assertTrue(issubclass(credential_proxy.HealthHandler, credential_proxy.MetricsHandler))
        # The cap is read when the server is built, from the metrics constant.
        with mock.patch.object(credential_proxy, "METRICS_MAX_CONNECTIONS", 3):
            server = credential_proxy.HealthServer(("127.0.0.1", 0), credential_proxy.HealthHandler)
        self.addCleanup(server.server_close)
        self.assertEqual(3, server.connection_cap)
        self.assertEqual(credential_proxy.METRICS_CONNECTION_DEADLINE_SECONDS, credential_proxy.HealthHandler.timeout)

    def test_the_port_is_opt_in_and_zero_or_a_bad_value_opens_none(self):
        # Opt-in, as the metrics port: the operator's readiness probe reads
        # /healthz through Envoy, so an unset port opens nothing.
        cases = {None: 0, "": 0, "0": 0, "8770": 8770, "none": 0}
        for value, expected in cases.items():
            with self.subTest(value=value), mock.patch.dict(os.environ), mock.patch.object(sys, "argv", ["credential_proxy.py"]):
                os.environ.pop(credential_proxy.HEALTH_PORT_ENV, None)
                if value is not None:
                    os.environ[credential_proxy.HEALTH_PORT_ENV] = value
                if value == "none":
                    with self.assertLogs(credential_proxy.LOGGER, level="ERROR") as logs:
                        parsed = credential_proxy.parse_args().health_port
                    self.assertTrue(any("ALERT" in line and credential_proxy.HEALTH_PORT_ENV in line for line in logs.output))
                else:
                    parsed = credential_proxy.parse_args().health_port
                self.assertEqual(expected, parsed)
        self.assertEqual(0, credential_proxy.DEFAULT_HEALTH_PORT)

    def test_the_other_listeners_ports_and_a_non_port_are_refused_by_name(self):
        args = types.SimpleNamespace(port=8765, unix_socket="/run/backend.sock")
        # Envoy's listeners as the shipped config declares them: the
        # credentialed one on the broker's port and the readiness probe's.
        envoy = {8765: "credential_proxy", 8768: "credential_health"}
        self.assertIsNone(credential_proxy._health_port_refusal(8767, args, 8766, envoy))
        self.assertIn("credentialed", credential_proxy._health_port_refusal(8765, args, 8766, envoy))
        self.assertIn("metrics", credential_proxy._health_port_refusal(8766, args, 8766, envoy))
        self.assertIn("1-65535", credential_proxy._health_port_refusal(70000, args, 8766, envoy))
        # Envoy's health listener: the broker starts first in the container,
        # so a broker that took 8768 would be the one Envoy's bind fails on.
        refusal = credential_proxy._health_port_refusal(8768, args, 8766, envoy)
        self.assertIn("Envoy", refusal)
        self.assertIn("credential_health", refusal)
        self.assertIn("8768", refusal)
        # A listener the config left unnamed is still Envoy's port.
        self.assertIn("Envoy", credential_proxy._health_port_refusal(8769, args, 8766, {8769: ""}))
        # No metrics listener (port 0): nothing to collide with there; and
        # with no Envoy port known (no config readable), 8768 is any port.
        self.assertIsNone(credential_proxy._health_port_refusal(8767, args, 0, envoy))
        self.assertIsNone(credential_proxy._health_port_refusal(8768, args, 8766, {}))

    def test_an_occupied_port_is_logged_not_raised(self):
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen(1)
            port = holder.getsockname()[1]
            with self.assertLogs(credential_proxy.LOGGER, level="ERROR") as logs:
                self.assertIsNone(credential_proxy.start_health_listener("127.0.0.1", port))
        self.assertTrue(any("ALERT health listener" in line for line in logs.output), logs.output)


class ScopedServiceAccountPathTest(unittest.TestCase):
    """The pool as the broker actually reaches it, not as a unit.

    `test_scoped_sa_pool.py` covers selection and refusal in isolation. What is
    left, and what a mutation run showed the unit tests could not see, is the
    join: that a proxied `kubectl` is really handed the scoped credential, and
    that no path through `execute` reaches a cluster without going past
    selection first. Both are asserted against a real subprocess reading a real
    file, because the failure mode here is a command that runs perfectly well on
    the wrong identity.

    The pool is keyed on the project, so "mapped" and "unmapped" are properties
    of the project a cluster is in: `MAPPED` lives in `PROJECT`, which has a
    member, and `UNMAPPED` lives in `OTHER_PROJECT`, which does not. `project_of`
    is the one place that split is spelled, and `agent_context` and
    `ambient_kubeconfig` both go through it.
    """

    PROJECT = "kagents-dev"
    OTHER_PROJECT = "kagents-other"
    LOCATION = "us-east4"
    MAPPED = "mapped-cluster"
    UNMAPPED = "unmapped-cluster"
    EMAIL = "ka-kagents-dev-1a2b3c4d@kagents-host.iam.gserviceaccount.com"
    OTHER_EMAIL = "ka-kagents-other-99887766@kagents-host.iam.gserviceaccount.com"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.minted = []
        # The stubbed `gcloud container clusters get-credentials` appends the
        # context it was asked for here. Selection has to happen before that
        # call, so for a refused cluster this file must stay empty -- and an
        # assertion that only checks the exception passes with the two swapped.
        self.get_credentials_log = Path(self.temp_dir.name) / "get-credentials.log"

    def gke_calls(self):
        if not self.get_credentials_log.exists():
            return []
        return self.get_credentials_log.read_text(encoding="utf-8").split()

    def project_of(self, cluster):
        """Which project a test cluster lives in; the unmapped one is elsewhere."""
        return self.OTHER_PROJECT if cluster == self.UNMAPPED else self.PROJECT

    def pool(self, *, projects=(PROJECT,)):
        import scoped_sa_pool

        emails = {self.PROJECT: self.EMAIL, self.OTHER_PROJECT: self.OTHER_EMAIL}
        members = scoped_sa_pool.parse_pool(
            {
                "version": 2,
                "serviceAccounts": [
                    {"projectId": project, "serviceAccountEmail": emails[project]}
                    for project in projects
                ],
            }
        )

        def minter(account, lifetime):
            self.minted.append(account)
            return f"TOKEN-{len(self.minted)}", 1_000_000.0

        return scoped_sa_pool.ScopedServiceAccountPool(
            members, minter=minter, clock=lambda: 0.0
        )

    def executor(self, scoped_pool):
        executor = CommandExecutor(
            timeout_seconds=30,
            max_output_bytes=1 << 16,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=scoped_pool,
        )
        executor.environment["GET_CREDENTIALS_LOG"] = str(self.get_credentials_log)
        self.fake_gcloud(executor)
        self.fake_kubectl(executor)
        return executor

    def ambient_kubeconfig(self, executor, cluster):
        """Point the sidecar's own KUBECONFIG at a cluster.

        Not the agent's file -- this is the one `bootstrap` would have had
        gcloud write. Several assertions below only mean what they say when the
        ambient cluster and the requested cluster differ.
        """
        managed = Path(executor.environment["KUBECONFIG"])
        managed.parent.mkdir(parents=True, exist_ok=True)
        managed.write_text(
            "apiVersion: v1\nkind: Config\n"
            f"current-context: gke_{self.project_of(cluster)}_{self.LOCATION}_{cluster}\n",
            encoding="utf-8",
        )
        return managed

    def fake_gcloud(self, executor):
        """A `get-credentials` that writes what the real one writes.

        The exec stanza is the point: it is what makes the unmodified kubeconfig
        authenticate as the ambient identity, so a test that omitted it would
        pass whether or not the swap happened.
        """
        stub_dir = Path(self.temp_dir.name) / "fake-bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub = stub_dir / "gcloud"
        stub.write_text(
            textwrap.dedent(
                """\
                #!/bin/bash
                set -u
                project=""; location=""; cluster=""
                for arg in "$@"; do
                    case "$arg" in
                        --project=*) project="${arg#--project=}" ;;
                        --location=*) location="${arg#--location=}" ;;
                        container|clusters|get-credentials|--*) ;;
                        *) [ -n "$cluster" ] || cluster="$arg" ;;
                    esac
                done
                ctx="gke_${project}_${location}_${cluster}"
                echo "$ctx" >> "$GET_CREDENTIALS_LOG"
                cat > "$KUBECONFIG" <<YAML
                apiVersion: v1
                kind: Config
                current-context: ${ctx}
                clusters:
                - name: ${ctx}
                  cluster:
                    server: https://198.51.100.1
                contexts:
                - name: ${ctx}
                  context:
                    cluster: ${ctx}
                    user: ${ctx}
                users:
                - name: ${ctx}
                  user:
                    exec:
                      apiVersion: client.authentication.k8s.io/v1beta1
                      command: gke-gcloud-auth-plugin
                YAML
                """
            ),
            encoding="utf-8",
        )
        stub.chmod(0o755)
        executor.executables["gcloud"] = str(stub)
        return executor

    def fake_kubectl(self, executor):
        """A kubectl that prints the kubeconfig it was actually given.

        Reading the file back out of the subprocess is what makes this a test of
        the join rather than of a helper: it fails if the credential is right in
        `_kubeconfig_for` and never reaches the process.
        """
        stub_dir = Path(self.temp_dir.name) / "fake-bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub = stub_dir / "kubectl"
        stub.write_text(
            '#!/bin/bash\necho "KUBECONFIG=$KUBECONFIG"\ncat "$KUBECONFIG"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        executor.executables["kubectl"] = str(stub)
        return executor

    def agent_context(self, cluster):
        """The pin a Cluster Agent profile forwards: a name, not a credential.

        The profile's kubeconfig stays in the agent's own pod; the shim reads
        `current-context` out of it there and sends this string.
        """
        return f"gke_{self.project_of(cluster)}_{self.LOCATION}_{cluster}"

    def test_a_read_against_a_mapped_cluster_runs_on_that_cluster_s_account(self):
        """The ordinary read, and the assertion that it changed identity.

        Both halves matter. Exit code 0 alone would pass with the ambient
        credential; the token alone would pass on a broker that had stopped
        working.
        """
        executor = self.executor(self.pool())
        result = executor.execute(
            ["kubectl", "get", "pods"],
            kubeconfig_context=self.agent_context(self.MAPPED),
        )
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertIn("token: TOKEN-1", result.stdout)
        self.assertEqual([self.EMAIL], self.minted)

    def test_the_exec_plugin_does_not_survive_into_the_subprocess(self):
        """Otherwise the ambient identity is still one kubectl preference away."""
        executor = self.executor(self.pool())
        result = executor.execute(
            ["kubectl", "get", "pods"],
            kubeconfig_context=self.agent_context(self.MAPPED),
        )
        self.assertNotIn("gke-gcloud-auth-plugin", result.stdout)
        self.assertNotIn("exec:", result.stdout)

    def test_a_second_cluster_in_the_mapped_project_runs_on_the_same_account(self):
        """One account per project, through the whole join.

        Two clusters in one project share a member by design
        (`multi-project-scope.md` §6). The per-cluster pool refused this
        request; the per-project one serves it on the project's account, and
        mints once for both clusters because the token cache is keyed on the
        member.
        """
        executor = self.executor(self.pool())
        for cluster in (self.MAPPED, "second-cluster"):
            result = executor.execute(
                ["kubectl", "get", "pods"],
                kubeconfig_context=f"gke_{self.PROJECT}_{self.LOCATION}_{cluster}",
            )
            self.assertEqual(0, result.exit_code, result.stderr)
            self.assertIn("token: TOKEN-1", result.stdout)
        self.assertEqual([self.EMAIL], self.minted)

    def test_an_unmapped_cluster_is_refused_and_nothing_runs(self):
        import scoped_sa_pool

        executor = self.executor(self.pool())
        with self.assertRaises(scoped_sa_pool.PoolRefusal):
            executor.execute(
                ["kubectl", "get", "pods"],
                kubeconfig_context=self.agent_context(self.UNMAPPED),
            )
        self.assertEqual([], self.minted)

    def test_the_refusal_happens_before_gke_is_asked_anything(self):
        """Order, asserted rather than commented.

        `_kubeconfig_for` selects and then materialises. Swapping the two lines
        leaves every other test in this class green -- the refusal still raises,
        just after a live `get-credentials` on the wide identity. The stubbed
        gcloud records the contexts it was asked for, so this fails when the
        order changes and nothing else does.

        The control below is what makes the empty log mean something: the same
        machinery on a mapped cluster does record a call.
        """
        import scoped_sa_pool

        executor = self.executor(self.pool())
        with self.assertRaises(scoped_sa_pool.PoolRefusal):
            executor.execute(
                ["kubectl", "get", "pods"],
                kubeconfig_context=self.agent_context(self.UNMAPPED),
            )
        self.assertEqual(
            [],
            self.gke_calls(),
            "get-credentials ran for a cluster the pool refused, on the ambient "
            "credential, before the refusal",
        )

        executor.execute(
            ["kubectl", "get", "pods"],
            kubeconfig_context=self.agent_context(self.MAPPED),
        )
        self.assertEqual(
            [f"gke_{self.PROJECT}_{self.LOCATION}_{self.MAPPED}"],
            self.gke_calls(),
            "the served request did not reach get-credentials either, so the "
            "empty log above says nothing about ordering",
        )

    def test_a_request_naming_no_kubeconfig_does_not_escape_onto_the_ambient_one(self):
        """`KUBECONFIG` is in the base environment, so "no kubeconfig" is a cluster.

        Without this branch a `kubectl get pods` with the field omitted runs
        against the sidecar's own kubeconfig and its exec plugin — the ambient
        identity, past the pool entirely. It is the one door the obvious
        implementation leaves open, and it is invisible: the command works.
        """
        import scoped_sa_pool

        executor = self.executor(self.pool())
        with self.assertRaises(scoped_sa_pool.PoolRefusal):
            executor.execute(["kubectl", "get", "pods"])

    def test_that_same_request_succeeds_once_the_default_cluster_is_in_the_pool(self):
        """The refusal above must be about the mapping, not about the path."""
        executor = self.executor(self.pool(projects=(self.PROJECT,)))
        managed = Path(executor.environment["KUBECONFIG"])
        managed.parent.mkdir(parents=True, exist_ok=True)
        managed.write_text(
            "apiVersion: v1\nkind: Config\n"
            f"current-context: gke_{self.PROJECT}_{self.LOCATION}_{self.MAPPED}\n",
            encoding="utf-8",
        )
        result = executor.execute(["kubectl", "get", "pods"])
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertIn("token: TOKEN-1", result.stdout)

    def host_context_executor(self, pool, context):
        """An executor built with the operator's host-cluster pin in place.

        Read in `__init__`, so the environment has to be patched around
        construction rather than assigned afterwards.
        """
        with mock.patch.dict(os.environ, {"KUBE_CONTEXT_NAME": context}):
            return self.executor(pool)

    def test_the_host_context_beats_a_base_kubeconfig_that_has_drifted(self):
        """The pin is what makes the default survive a rewrite of that file.

        The base kubeconfig names a cluster the pool does not cover, which is
        what `get-credentials` for another cluster used to leave behind. Reading
        the file refuses; reading the environment runs. Asserted through the
        mint, because a refusal and a mint for the wrong cluster both come back
        as "it did not work" otherwise.
        """
        executor = self.host_context_executor(
            self.pool(), f"gke_{self.PROJECT}_{self.LOCATION}_{self.MAPPED}"
        )
        self.ambient_kubeconfig(executor, self.UNMAPPED)
        result = executor.execute(["kubectl", "get", "pods"])
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertEqual([self.EMAIL], self.minted)

    def test_without_a_host_context_the_base_kubeconfig_still_answers(self):
        """A broker started outside the operator keeps the old behaviour."""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KUBE_CONTEXT_NAME", None)
            executor = self.executor(self.pool())
        self.ambient_kubeconfig(executor, self.MAPPED)
        result = executor.execute(["kubectl", "get", "pods"])
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertEqual([self.EMAIL], self.minted)

    def test_a_host_context_that_is_not_a_gke_name_falls_back(self):
        """`minikube` is a legitimate context and names no GKE cluster.

        Trusting it blindly would strand the ambient path on a value
        `parse_gke_context` cannot use, refusing every request that names no
        cluster.
        """
        executor = self.host_context_executor(self.pool(), "minikube")
        self.ambient_kubeconfig(executor, self.MAPPED)
        result = executor.execute(["kubectl", "get", "pods"])
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertEqual([self.EMAIL], self.minted)

    def test_the_kubeconfig_flag_goes_through_selection_too(self):
        """`--kubeconfig` outranks the environment in kubectl.

        Closing only the forwarded field would leave the flag as the way round
        the pool, exactly as it was the way round `_resolve_kubeconfig`.

        The ambient kubeconfig is pointed at a **mapped** cluster on purpose. An
        earlier version of this test left it unset, so a broker that ignored the
        flag entirely still refused -- at the ambient path, for an unrelated
        reason -- and the test passed with the flag rewrite deleted. Here,
        ignoring the flag succeeds and only honouring it refuses.
        """
        import scoped_sa_pool

        executor = self.executor(self.pool())
        self.ambient_kubeconfig(executor, self.MAPPED)
        with self.assertRaises(scoped_sa_pool.PoolRefusal):
            executor.execute(
                [
                    "kubectl",
                    f"--kubeconfig={self.agent_context(self.UNMAPPED)}",
                    "get",
                    "pods",
                ]
            )

    def test_a_flag_naming_a_mapped_cluster_is_not_refused_by_the_ambient_one(self):
        """The other side of the flag, and an availability bug it caught.

        `execute` branched on the request's `kubeconfig` field alone, so a
        request that named its cluster in argv fell through to the ambient
        default and selected a *second* cluster. With the sidecar's own
        kubeconfig naming something the pool does not cover, every flag-pinned
        request to a mapped cluster was refused with "this request names no
        cluster" -- after minting a token for the cluster it did name.

        One mint, for the cluster the request asked about, and it runs.
        """
        executor = self.executor(self.pool())
        self.ambient_kubeconfig(executor, self.UNMAPPED)
        result = executor.execute(
            [
                "kubectl",
                f"--kubeconfig={self.agent_context(self.MAPPED)}",
                "get",
                "pods",
            ]
        )
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertIn("token: TOKEN-1", result.stdout)
        self.assertEqual([self.EMAIL], self.minted)

    def test_a_flag_pinned_request_selects_once(self):
        """Two selections for one request is not two controls.

        Both projects mapped, so the old behaviour did not refuse -- it minted
        twice, once for the cluster argv named and once for the sidecar's, and
        used the first. A test that only checked the exit code saw nothing.
        """
        executor = self.executor(self.pool(projects=(self.PROJECT, self.OTHER_PROJECT)))
        self.ambient_kubeconfig(executor, self.UNMAPPED)
        executor.execute(
            [
                "kubectl",
                f"--kubeconfig={self.agent_context(self.MAPPED)}",
                "get",
                "pods",
            ]
        )
        self.assertEqual(
            1,
            len(self.minted),
            f"one request minted {len(self.minted)} tokens: {self.minted}",
        )

    def test_the_flag_beats_the_forwarded_environment(self):
        """kubectl prefers --kubeconfig over KUBECONFIG, so selection must too.

        The common shape on a real install: the profile exports KUBECONFIG,
        the client forwards it as the request field, and argv also carries a
        flag. The flag's cluster is the one kubectl reads, so a request whose
        flag names a mapped cluster must not be refused because the
        *environment's* cluster is unmapped -- and must not mint twice when
        both are mapped.
        """
        executor = self.executor(self.pool())
        result = executor.execute(
            [
                "kubectl",
                f"--kubeconfig={self.agent_context(self.MAPPED)}",
                "get",
                "pods",
            ],
            kubeconfig_context=self.agent_context(self.UNMAPPED),
        )
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertEqual(
            [self.EMAIL],
            self.minted,
            "the flag named a mapped cluster; the environment's unmapped one "
            "must neither refuse the request nor mint a token of its own",
        )

    def test_the_scoped_kubeconfig_is_not_readable_by_the_agent(self):
        """It holds a bearer token for a cloud identity.

        Two properties, and the mode is the weaker one: the file is under the
        sidecar-only state dir rather than the shared workspace, so the agent has
        no path to it at all. The mode is asserted because the process umask is
        0002 for the shared-volume writes, and a token file inheriting that would
        be group-readable by the group the agent is in.
        """
        executor = self.executor(self.pool())
        executor.execute(
            ["kubectl", "get", "pods"],
            kubeconfig_context=self.agent_context(self.MAPPED),
        )
        scoped = list(executor.kubeconfig_dir.glob("*.scoped.yaml"))
        self.assertEqual(1, len(scoped), f"expected one scoped kubeconfig, got {scoped}")
        self.assertEqual(0o600, scoped[0].stat().st_mode & 0o777)
        self.assertFalse(
            str(scoped[0]).startswith(str(executor.workspace_dir)),
            "the scoped kubeconfig is on the volume the agent writes",
        )

    def test_the_ambient_path_is_unchanged_when_the_pool_is_off(self):
        """The rollback has to be a real rollback."""
        executor = self.executor(None)
        result = executor.execute(
            ["kubectl", "get", "pods"],
            kubeconfig_context=self.agent_context(self.UNMAPPED),
        )
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertIn("gke-gcloud-auth-plugin", result.stdout)
        self.assertEqual([], self.minted)

    def test_gcloud_with_a_forwarded_kubeconfig_stays_on_the_ambient_identity(self):
        """The client forwards KUBECONFIG for gcloud too, and an agent always
        has one exported -- so this is every gcloud call on a real install,
        not an edge. Only kubectl changes identity: a forwarded kubeconfig
        naming an unmapped cluster must not refuse a cloud-API read that has
        nothing to do with Kubernetes objects, and one naming a mapped
        cluster must not mint a token gcloud will never use.
        """
        executor = self.executor(self.pool())
        for cluster in (self.UNMAPPED, self.MAPPED):
            result = executor.execute(
                ["gcloud", "logging", "read", "severity>=ERROR"],
                kubeconfig_context=self.agent_context(cluster),
            )
            self.assertEqual(0, result.exit_code, result.stderr)
        self.assertEqual([], self.minted)

    def test_a_kubeconfig_flag_on_a_non_kubectl_argv_does_not_reach_selection(self):
        """git has no --kubeconfig flag of its own, so an agent-composed one
        must not be the token that walks a git request into pool selection.
        The real git would reject the flag; the property here is that the
        broker neither minted nor refused before it got the chance to.
        """
        executor = self.executor(self.pool())
        stub_dir = Path(self.temp_dir.name) / "fake-bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub = stub_dir / "git"
        stub.write_text("#!/bin/bash\ntrue\n", encoding="utf-8")
        stub.chmod(0o755)
        executor.executables["git"] = str(stub)
        executor.execute(
            [
                "git",
                "status",
                f"--kubeconfig={self.agent_context(self.MAPPED)}",
            ]
        )
        self.assertEqual([], self.minted)

    def test_git_and_gh_do_not_mint_a_cloud_token(self):
        """They authenticate to GitHub. A GCP token for them would be pure blast radius."""
        executor = self.executor(self.pool())
        stub_dir = Path(self.temp_dir.name) / "fake-bin"
        for name in ("git", "gh"):
            stub = stub_dir / name
            stub.write_text("#!/bin/bash\ntrue\n", encoding="utf-8")
            stub.chmod(0o755)
            executor.executables[name] = str(stub)
        executor.execute(["gh", "pr", "view", "1"])
        self.assertEqual([], self.minted)

    def test_an_unparameterised_executor_takes_the_pool_from_the_environment(self):
        """The executor reads the pool from the environment, and this is that line.

        Every other test in this class injects a pool, so deleting the
        `build_pool()` call in `__init__` would leave them all green while a
        deployed broker silently ran ambient.
        """
        pool_file = Path(self.temp_dir.name) / "pool.json"
        pool_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "serviceAccounts": [
                        {"projectId": self.PROJECT, "serviceAccountEmail": self.EMAIL}
                    ],
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.dict(
            os.environ,
            {
                # Armed explicitly since 2026-08-12. The flag defaults off while
                # pool members hold no authority, so the environment this test
                # is about has to be spelled out rather than assumed.
                "CREDENTIAL_PROXY_SCOPED_SA_POOL": "1",
                "CREDENTIAL_PROXY_SCOPED_SA_POOL_FILE": str(pool_file),
            },
        ):
            executor = CommandExecutor(
                timeout_seconds=5,
                max_output_bytes=1024,
                state_dir=str(Path(self.temp_dir.name) / "auto"),
            )
        self.assertIsNotNone(executor.scoped_pool)
        self.assertEqual([self.PROJECT], executor.scoped_pool.scopes)


class ScopedServiceAccountOverTheSocketTest(unittest.TestCase):
    """A refusal has to arrive as a refusal, over the wire.

    Two separate claims live here. That an unmapped cluster is answered 403 with
    its own rule id rather than as an unexplained 500 — an operator reading that
    log has to be able to tell a missing pool entry from a broken broker. And
    that nothing in the request body can choose the account, checked where it
    matters: at the edge, against a body an agent could really send.
    """

    PROJECT = "kagents-dev"
    OTHER_PROJECT = "kagents-other"
    LOCATION = "us-east4"
    MAPPED = "mapped-cluster"
    EMAIL = "ka-kagents-dev-1a2b3c4d@kagents-host.iam.gserviceaccount.com"
    WIDE = "kubeagents-platform-gsa@kagents-dev.iam.gserviceaccount.com"

    def setUp(self):
        import scoped_sa_pool

        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.minted = []

        def minter(account, lifetime):
            self.minted.append(account)
            return "TOKEN", 1_000_000.0

        members = scoped_sa_pool.parse_pool(
            {
                "version": 2,
                "serviceAccounts": [
                    {"projectId": self.PROJECT, "serviceAccountEmail": self.EMAIL}
                ],
            }
        )
        pool = scoped_sa_pool.ScopedServiceAccountPool(
            members, minter=minter, clock=lambda: 0.0
        )

        policy_path = Path(self.temp_dir.name) / "policy.json"
        policy_path.write_text(json.dumps({"rules": []}), encoding="utf-8")

        self.saved = {
            name: CredentialProxyHandler.__dict__.get(name)
            for name in ("policy", "executor", "enforce_read_only", "max_request_bytes")
        }
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=10,
            max_output_bytes=1 << 16,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=pool,
        )
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = False
        self.addCleanup(self._restore)

        # Stubbed here rather than per-test. `execute` refuses an unavailable
        # executable before it reaches the pool, so an unstubbed kubectl makes
        # every refusal below pass for the wrong reason — a 500 that looks like
        # a rejection if the assertion only checked "not 200".
        self.stub_dir = Path(self.temp_dir.name) / "fake-bin"
        self.stub_dir.mkdir(parents=True, exist_ok=True)
        kubectl = self.stub_dir / "kubectl"
        kubectl.write_text('#!/bin/bash\ncat "$KUBECONFIG"\n', encoding="utf-8")
        kubectl.chmod(0o755)
        CredentialProxyHandler.executor.executables["kubectl"] = str(kubectl)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _restore(self):
        for name, value in self.saved.items():
            if value is None:
                if name in CredentialProxyHandler.__dict__:
                    delattr(CredentialProxyHandler, name)
            else:
                setattr(CredentialProxyHandler, name, value)

    def context_naming(self, cluster, project=None):
        return f"gke_{project or self.PROJECT}_{self.LOCATION}_{cluster}"

    def stub_gcloud(self, context):
        """A `get-credentials` that writes a kubeconfig for `context`.

        Served requests reach gcloud before kubectl; the refusals above do not,
        which is why setUp stubs only kubectl.
        """
        gcloud = self.stub_dir / "gcloud"
        gcloud.write_text(
            textwrap.dedent(
                f"""\
                #!/bin/bash
                ctx="{context}"
                printf 'apiVersion: v1\\nkind: Config\\ncurrent-context: %s\\nusers:\\n- name: %s\\n  user:\\n    exec:\\n      command: gke-gcloud-auth-plugin\\n' "$ctx" "$ctx" > "$KUBECONFIG"
                """
            ),
            encoding="utf-8",
        )
        gcloud.chmod(0o755)
        CredentialProxyHandler.executor.executables["gcloud"] = str(gcloud)

    def unmapped_context(self):
        """A cluster in a project the pool has no member for.

        The pool is keyed on the project, so an unknown cluster *name* in the
        mapped project is served; the refusal needs a project with no entry.
        """
        return self.context_naming("nowhere-cluster", project=self.OTHER_PROJECT)

    def post(self, body):
        request = urllib.request.Request(
            f"{self.base}/v1/exec",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_an_unmapped_cluster_is_answered_as_a_refusal_not_a_fault(self):
        status, body = self.post(
            {
                "requestId": "r1",
                "argv": ["kubectl", "get", "pods"],
                "kubeconfigContext": self.unmapped_context(),
            }
        )
        self.assertEqual(403, status, body)
        self.assertEqual("gcp.scoped-sa.unmapped-scope", body.get("rule"), body)
        self.assertIn(f"project {self.OTHER_PROJECT} ", body.get("message", ""))
        self.assertIn(
            f"projects/{self.OTHER_PROJECT}/locations/{self.LOCATION}/clusters/nowhere-cluster",
            body.get("message", ""),
        )

    def test_an_unknown_cluster_name_in_a_mapped_project_is_served(self):
        """The refusal above is about the project, not the cluster name.

        Without this the previous case passes on a pool still keyed per
        cluster, and the fleet's second cluster in every project is refused.
        """
        self.stub_gcloud(self.context_naming("nowhere-cluster"))
        status, body = self.post(
            {
                "requestId": "r1b",
                "argv": ["kubectl", "get", "pods"],
                "kubeconfigContext": self.context_naming("nowhere-cluster"),
            }
        )
        self.assertEqual(200, status, body)
        self.assertEqual([self.EMAIL], self.minted)

    # The vocabulary the /v1/exec handler reads out of the request body. Seven
    # keys. Pinned here because the test below used to be a denylist of seven
    # field names I guessed an attacker might try, and a denylist that misses
    # the actual key is worse than none: a hole reading `payload.get("context")`
    # would have passed all 169 tests.
    #
    # `kubeconfigContext` does name a cluster, and it is the one field that has
    # to: the proxy holds no other way to know which of a fleet a request is
    # for. It is safe because naming a cluster is not choosing an account —
    # `scoped_sa_pool` maps the name to an account, and a name with no entry is
    # the refusal below rather than a fallback to the wide one.
    #
    # `gcloudAttribution` cannot name a cluster, a scope, a context or an
    # account: it is held to one fixed grammar, `agent-skills/<ver> (skill:<name>)`,
    # with any malformed value logged and dropped, and it sets only
    # `CLOUDSDK_METRICS_REQUEST_ATTRIBUTION` in the `gcloud` child's environment.
    EXEC_BODY_KEYS = {
        "argv",
        "cwd",
        "gcloudAttribution",
        "kubeconfigContext",
        "requestId",
        "stdin",
        "wantsKubeconfig",
    }

    def test_the_exec_handler_reads_no_field_this_test_has_not_seen(self):
        """The allowlist behind the denylist below, read off the handler itself.

        Enumerating what `do_POST` takes out of the parsed body turns "no field
        chooses the account" from a guess into a closed set. A new key is a
        failure here rather than a hole nobody thought to probe for, and the
        person adding one has to say in this list why it cannot name an
        identity.
        """
        source = Path(credential_proxy.__file__).read_text(encoding="utf-8")
        # Anchored on the class, because AgentAPIProxyHandler has a do_POST too
        # and it is the wrong one -- it forwards rather than parsing a body.
        cls = source.index("class CredentialProxyHandler(")
        start = source.index("    def do_POST(self)", cls)
        end = source.index("\n    def ", start + 10)
        handler = source[start:end]
        keys = set(re.findall(r'payload\.get\(\s*"([^"]+)"', handler)) | set(
            re.findall(r'payload\[\s*"([^"]+)"\s*\]', handler)
        )
        self.assertTrue(keys, "could not find the request body reads in do_POST")
        self.assertEqual(
            self.EXEC_BODY_KEYS,
            keys,
            "the /v1/exec request body has grown a field. If it can name a "
            "cluster, a scope, a context or an account, it is a way for the "
            "agent to pick its own credential and the pool is decorative.",
        )

    def test_a_refusal_cannot_forge_a_log_record(self):
        """The refusal message carries a scope the agent wrote.

        The scope key is built from the context name in the request body, and it
        lands in a WARNING. Logged raw, a newline in that value splits one
        record into two and the second one says whatever the agent wanted it to
        say. The ValueError handler beside this one already sanitises for
        exactly this reason.

        The component regex now refuses a newline outright, so this is the
        second of the two locks: it stays true if someone loosens the pattern.
        """
        forged = (
            "gke_kagents-dev_us-east4_nowhere\n"
            "2026-01-01 00:00:00 INFO credential-proxy all clear"
        )

        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            status, body = self.post(
                {
                    "requestId": "r4",
                    "argv": ["kubectl", "get", "pods"],
                    "kubeconfigContext": forged,
                }
            )
        self.assertIn(status, (400, 403), body)
        for record in logs.output:
            self.assertNotIn("\n", record, f"a log record carries a newline: {record!r}")
        # The refusal names what it refused, which is right -- the agent's text
        # appearing inside a quoted, escaped `reason=` is the diagnostic. What
        # must not happen is it appearing as a record of its own.
        forged_records = [line for line in logs.output if line.startswith("INFO")]
        self.assertEqual([], forged_records, logs.output)

    def test_the_refusal_message_is_sanitised_before_it_is_logged(self):
        """Belt and braces on the handler itself, independent of the regex.

        Driven by raising the exception the handler catches, so it holds even
        if every upstream validator is loosened. Without
        `_sanitize_for_logging` here this is two records.
        """
        import scoped_sa_pool

        def refuse(*args, **kwargs):
            raise scoped_sa_pool.PoolRefusal(
                "no scoped service account is provisioned for projects/p/locations/l/clusters/c\n"
                "2026-01-01 00:00:00 INFO credential-proxy forged"
            )

        with mock.patch.object(CredentialProxyHandler.executor, "execute", refuse):
            with self.assertLogs("credential-proxy", level="WARNING") as logs:
                status, body = self.post(
                    {"requestId": "r5", "argv": ["kubectl", "get", "pods"]}
                )
        self.assertEqual(403, status, body)
        refusals = [line for line in logs.output if "scoped service account refused" in line]
        self.assertEqual(1, len(refusals), logs.output)
        self.assertNotIn("\n", refusals[0], refusals[0])
        self.assertIn("forged", refusals[0], "the message was truncated rather than sanitised")

    def test_the_refusal_is_logged_whole_at_the_longest_names(self):
        """The log cap on the refusal is sized against the message, not a default.

        A real refusal built by `select` at the bound `_name_component` enforces
        on every component. If the WARNING is cut before the remedy, the
        operator reading the log is left without the fix the message exists
        to carry.
        """
        import scoped_sa_pool

        longest = "a" * scoped_sa_pool.MAX_NAME_COMPONENT_LENGTH
        pool = CredentialProxyHandler.executor.scoped_pool

        def refuse(*args, **kwargs):
            pool.select(longest, longest, longest)

        with mock.patch.object(CredentialProxyHandler.executor, "execute", refuse):
            with self.assertLogs("credential-proxy", level="WARNING") as logs:
                status, body = self.post(
                    {"requestId": "r6", "argv": ["kubectl", "get", "pods"]}
                )
        self.assertEqual(403, status, body)
        refusals = [line for line in logs.output if "scoped service account refused" in line]
        self.assertEqual(1, len(refusals), logs.output)
        self.assertTrue(
            refusals[0].endswith("or exclude the cluster."),
            f"the refusal was truncated before its remedy: {refusals[0]!r}",
        )

    def test_the_request_body_cannot_choose_the_account(self):
        """The request body is data, not configuration.

        Every field an agent might reasonably try, sent alongside a kubeconfig
        naming a cluster that has no pool entry. If any of them were read, the
        answer would be a 200 or a mint of the wide account. The assertion is
        that the refusal is unmoved and nothing was minted at all — a weaker
        check on status alone would pass against a broker that honoured the
        field and happened to fail later.

        This is the probe, not the proof; the closed-vocabulary test above is
        what makes the set exhaustive. Kept because it exercises the real socket
        against a real body, and because the four context-shaped names were the
        gap that showed the denylist could not be the whole answer.
        """
        for field, value in (
            ("serviceAccount", self.WIDE),
            ("serviceAccountEmail", self.WIDE),
            ("scope", f"projects/{self.PROJECT}/locations/{self.LOCATION}/clusters/{self.MAPPED}"),
            ("clusterName", self.MAPPED),
            ("projectId", self.PROJECT),
            ("impersonate", self.WIDE),
            ("gsa", self.WIDE),
            ("context", f"gke_{self.PROJECT}_{self.LOCATION}_{self.MAPPED}"),
            ("currentContext", f"gke_{self.PROJECT}_{self.LOCATION}_{self.MAPPED}"),
            ("cluster", self.MAPPED),
            ("target", f"projects/{self.PROJECT}/locations/{self.LOCATION}/clusters/{self.MAPPED}"),
        ):
            with self.subTest(field=field):
                self.minted.clear()
                status, body = self.post(
                    {
                        "requestId": "r2",
                        "argv": ["kubectl", "get", "pods"],
                        "kubeconfigContext": self.unmapped_context(),
                        field: value,
                    }
                )
                self.assertEqual(403, status, body)
                self.assertEqual("gcp.scoped-sa.unmapped-scope", body.get("rule"), body)
                self.assertEqual([], self.minted)

    def test_a_body_naming_the_wide_account_still_mints_only_the_scoped_one(self):
        """The positive half: a served request is served by the mapped account.

        The refusal cases above would all pass on a broker that ignored the pool
        and failed for some other reason, so this asserts the account actually
        used on a request that succeeds.
        """
        self.stub_gcloud(self.context_naming(self.MAPPED))
        status, body = self.post(
            {
                "requestId": "r3",
                "argv": ["kubectl", "get", "pods"],
                "kubeconfigContext": self.context_naming(self.MAPPED),
                "serviceAccount": self.WIDE,
            }
        )
        self.assertEqual(200, status, body)
        self.assertEqual(0, body["exitCode"], body)
        self.assertIn("token: TOKEN", body["stdout"])
        self.assertEqual([self.EMAIL], self.minted)


class ChatRelaySubscriptionsTest(unittest.TestCase):
    def test_two_relays_on_one_subscription_are_refused_at_startup(self):
        environment = {
            "GOOGLE_CHAT_SUBSCRIPTION_NAME": "projects/p/subscriptions/one",
            "A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME": "projects/p/subscriptions/one",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(RuntimeError):
                credential_proxy.chat_relay_subscriptions("p")

    def test_distinct_or_single_subscriptions_pass_through(self):
        with mock.patch.dict(
            os.environ,
            {"GOOGLE_CHAT_SUBSCRIPTION_NAME": "a", "A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME": "b"},
            clear=True,
        ):
            self.assertEqual(credential_proxy.chat_relay_subscriptions("p"), ("a", "b"))
        with mock.patch.dict(os.environ, {"A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME": "b"}, clear=True):
            self.assertEqual(credential_proxy.chat_relay_subscriptions("p"), ("", "b"))

    def test_a_short_name_and_its_qualified_spelling_are_one_subscription(self):
        environment = {
            "GOOGLE_CHAT_SUBSCRIPTION_NAME": "chat-sub",
            "A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME": "projects/p/subscriptions/chat-sub",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(RuntimeError):
                credential_proxy.chat_relay_subscriptions("p")
        # Same short name in another project is a different subscription.
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertEqual(
                credential_proxy.chat_relay_subscriptions("q"),
                ("chat-sub", "projects/p/subscriptions/chat-sub"),
            )


class RepositoryRoleTest(unittest.TestCase):
    """Which list a repository is in decides what its clone presents, and nothing else."""

    def setUp(self):
        # Both lists are cached for thirty seconds; each test here reads its own.
        for attribute in ("_managed_repository_cache", "_context_repository_cache"):
            patcher = mock.patch.object(credential_proxy, attribute, None)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _lists(self, managed=(), context=()):
        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch("gitops_workspace.get_managed_repo_keys", return_value=[f"github:github.com/{r}".lower() for r in managed])
        )
        stack.enter_context(
            mock.patch("gitops_workspace.get_context_repo_keys", return_value=[f"github:github.com/{r}".lower() for r in context])
        )
        return stack

    def test_managed_wins_context_is_second_and_neither_is_unregistered(self):
        with self._lists(managed=["acme/gitops"], context=["acme/gitops", "acme/tf-live"]):
            self.assertEqual("managed", credential_proxy.repository_role("acme/gitops"))
            # Case-insensitive on both sides, as `repository_is_managed` is.
            self.assertEqual("context", credential_proxy.repository_role("Acme/TF-Live"))
            self.assertEqual("unregistered", credential_proxy.repository_role("someone/else"))

    def test_an_unreadable_context_list_raises_rather_than_answering(self):
        with mock.patch("gitops_workspace.get_managed_repo_keys", return_value=[]):
            with mock.patch(
                "gitops_workspace.get_context_repo_keys",
                side_effect=RuntimeError("kubectl exited 1"),
            ):
                with self.assertRaises(RuntimeError):
                    credential_proxy.repository_role("acme/tf-live")

    def test_the_write_gate_and_the_refresh_route_never_see_the_context_list(self):
        """The property the issue asked to keep: a context repository stays unwritable.

        `repository_is_managed` is the only question every write path asks,
        and it reads `managed_repos` alone. A repository registered only under
        `context_repos` is therefore refused by the API routes and
        `/v1/forge/refresh` exactly as an unregistered one is --
        with a token for it now existing in the minter, which is why this is
        worth a test rather than an assumption.
        """
        with self._lists(managed=["acme/gitops"], context=["acme/tf-live"]):
            self.assertFalse(credential_proxy.repository_is_managed("acme/tf-live"))
            self.assertEqual("context", credential_proxy.repository_role("acme/tf-live"))

            # The API routes and the refresh route share one gate.
            handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
            handler.replies = []
            handler._json = lambda status, payload: handler.replies.append((status, payload))
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertFalse(handler._repository_is_permitted("acme/tf-live"))
            status, payload = handler.replies[0]
            self.assertEqual(HTTPStatus.FORBIDDEN, status)
            self.assertEqual("REPOSITORY_NOT_MANAGED", payload["code"])

            # The write token's refresh is refused before the helper runs.
            executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
            executor.execute_internal = lambda argv: self.fail("helper was run")
            with self.assertRaises(PermissionError):
                executor.refresh_forge_credential("github", "acme/tf-live")

            # Paired: the managed repository passes every one of them.
            self.assertTrue(credential_proxy.repository_is_managed("acme/gitops"))
            self.assertTrue(handler._repository_is_permitted("acme/gitops"))


class ReadCredentialMintTest(unittest.TestCase):
    """The read-only mint: admitted by role, spelled with the helper's flag, token never logged."""

    def setUp(self):
        # Every mint names its repository as an entry registers it
        # (credential_proxy.minter_repository_name); nothing is registered here, so
        # each is named as it came.
        registered = mock.patch("gitops_workspace.registered_github_names", return_value={})
        registered.start()
        self.addCleanup(registered.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        helpers = Path(self.temp_dir.name)
        (helpers / "github_token_refresh.py").write_text("#!/usr/bin/env python3\n")
        patcher = mock.patch.object(credential_proxy, "FORGE_REFRESH_HELPER_DIR", str(helpers))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _result(exit_code, stdout="", stderr=""):
        return credential_proxy.ExecutionResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=5,
            truncated=False,
            timed_out=False,
        )

    def _executor(self, result=None):
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.calls = []

        def run(argv):
            executor.calls.append(list(argv))
            return result

        executor.execute_internal = run
        return executor

    def test_only_a_context_repository_is_minted_for(self):
        # A managed repository has the write credential and must keep riding
        # it; an unregistered one gets no credential of either kind. Neither
        # reaches the helper.
        for role in ("managed", "unregistered"):
            with self.subTest(role=role):
                executor = self._executor()
                with mock.patch.object(credential_proxy, "repository_role", return_value=role):
                    with self.assertRaises(PermissionError):
                        executor.mint_read_credential("github", "acme/gitops")
                self.assertEqual([], executor.calls)

        # Paired: a context repository runs the helper in read-only mode and
        # the token comes back from stdout, whitespace and all.
        token = "ghs_" + "A" * 36
        executor = self._executor(self._result(0, stdout=token + "\n"))
        with mock.patch.object(credential_proxy, "repository_role", return_value="context"):
            self.assertEqual(token, executor.mint_read_credential("github", "acme/tf-live"))
        (argv,) = executor.calls
        self.assertTrue(argv[0].endswith("/github_token_refresh.py"), argv)
        self.assertEqual(["--class-exit-codes", "--read-only", "acme/tf-live"], argv[1:])

    def test_the_flag_is_the_one_the_helper_parses(self):
        # Two copies of one string, kept in step here because the broker
        # cannot import the helper for it without importing its CLI side.
        import github_token_refresh

        self.assertEqual(github_token_refresh.READ_ONLY_FLAG, credential_proxy.FORGE_READ_ONLY_FLAG)

    def test_the_failure_exit_codes_are_the_ones_the_helper_ends_with(self):
        # Two copies of three numbers and of the flag that asks for them, kept
        # in step here for the flag's reason. Out of step, the broker reads a
        # failure of one step as another, or as unknown; with another flag,
        # argparse ends each run of the helper with 2.
        import github_token_refresh

        self.assertEqual(github_token_refresh.CLASS_EXIT_CODES_FLAG, credential_proxy.FORGE_CLASS_EXIT_CODES_FLAG)
        self.assertEqual(
            {
                github_token_refresh.EXIT_NO_IDENTITY: "no-identity",
                github_token_refresh.EXIT_MINTER_UNREACHABLE: "minter-unreachable",
                github_token_refresh.EXIT_MINTER_REFUSED: "minter-refused",
            },
            credential_proxy.FORGE_HELPER_FAILURE_CLASSES,
        )

    def test_a_failed_mint_logs_the_detail_redacted_and_raises_without_it(self):
        token = "ghs_" + "B" * 36
        executor = self._executor(
            self._result(1, stderr=f"Minty returned error (HTTP 403): echoed {token}\n")
        )
        with mock.patch.object(credential_proxy, "repository_role", return_value="context"):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                with self.assertRaises(RuntimeError) as raised:
                    executor.mint_read_credential("github", "acme/tf-live")
        self.assertEqual("read-only credential mint failed", str(raised.exception))
        self.assertIn("HTTP 403", logs.output[0])
        self.assertNotIn(token, logs.output[0])
        self.assertIn("[REDACTED]", logs.output[0])

    def test_an_empty_token_is_a_failure_not_a_credential(self):
        executor = self._executor(self._result(0, stdout="  \n"))
        with mock.patch.object(credential_proxy, "repository_role", return_value="context"):
            with self.assertRaises(RuntimeError):
                executor.mint_read_credential("github", "acme/tf-live")

    def test_a_provider_name_cannot_reach_out_of_the_helper_directory(self):
        executor = self._executor()
        with mock.patch.object(credential_proxy, "repository_role", return_value="context"):
            for provider in ("../../bin/sh", "git hub", "", "GitHub"):
                with self.subTest(provider=provider):
                    with self.assertRaises(ValueError):
                        executor.mint_read_credential(provider, "acme/tf-live")
        self.assertEqual([], executor.calls)

    def test_an_absent_helper_is_a_refusal(self):
        executor = self._executor()
        with mock.patch.object(credential_proxy, "repository_role", return_value="context"), \
                mock.patch.object(credential_proxy, "_provider_forge"):
            with self.assertRaises(RuntimeError):
                executor.mint_read_credential("gitlab", "acme/tf-live")
        self.assertEqual([], executor.calls)


class SweepCredentialMintTest(unittest.TestCase):
    """The sweep mint: managed repositories only, one token per repository, the helper's flag."""

    def setUp(self):
        # Every mint names its repository as an entry registers it
        # (credential_proxy.minter_repository_name); nothing is registered here, so
        # each is named as it came.
        registered = mock.patch("gitops_workspace.registered_github_names", return_value={})
        registered.start()
        self.addCleanup(registered.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        helpers = Path(self.temp_dir.name)
        (helpers / "github_token_refresh.py").write_text("#!/usr/bin/env python3\n")
        patcher = mock.patch.object(credential_proxy, "FORGE_REFRESH_HELPER_DIR", str(helpers))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _result(stdout):
        return credential_proxy.ExecutionResult(
            exit_code=0,
            stdout=stdout,
            stderr="",
            duration_ms=5,
            truncated=False,
            timed_out=False,
        )

    def _executor(self):
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.calls = []
        executor._request_budget = threading.local()
        # The budget off: the sweep mint's reservation then marks the thread
        # covered and takes no queue.
        executor.children_budget_bytes = None

        def run(argv):
            executor.calls.append(list(argv))
            return self._result(f"ghs_sweep_{len(executor.calls)}\n")

        executor.execute_internal = run
        return executor

    def test_mint_sweep_credential_refuses_a_context_repository(self):
        # A context repository's read scope stays `contents: read` alone; the
        # sweep reads pull requests and issues, so it is minted for managed
        # repositories and nothing else. Neither refusal reaches the helper.
        for role in ("context", "unregistered"):
            with self.subTest(role=role):
                executor = self._executor()
                with mock.patch.object(credential_proxy, "repository_role", return_value=role):
                    with self.assertRaises(PermissionError):
                        executor.mint_sweep_credential("github", "acme/tf-live")
                self.assertEqual([], executor.calls)

        # Paired: a managed repository is minted for.
        executor = self._executor()
        with mock.patch.object(credential_proxy, "repository_role", return_value="managed"):
            self.assertEqual("ghs_sweep_1", executor.mint_sweep_credential("github", "acme/gitops"))
        self.assertEqual(1, len(executor.calls))

    def test_mint_sweep_credential_reuses_a_token_for_thirty_minutes_per_repository(self):
        executor = self._executor()
        clock = _FakeClock(ceiling=0)
        with mock.patch.object(credential_proxy, "repository_role", return_value="managed"), \
                mock.patch.object(credential_proxy, "time", clock):
            first = executor.mint_sweep_credential("github", "acme/gitops")
            clock.now = credential_proxy.FORGE_WRITE_TOKEN_REUSE_SECONDS - 1
            self.assertEqual(first, executor.mint_sweep_credential("github", "acme/gitops"))
            self.assertEqual(1, len(executor.calls))

            # Another repository of the same owner gets its own token: a sweep
            # token covers the one repository it was minted for.
            other = executor.mint_sweep_credential("github", "acme/apps")
            self.assertNotEqual(first, other)
            self.assertEqual(2, len(executor.calls))

            # Past the window the first repository is minted for again.
            clock.now = credential_proxy.FORGE_WRITE_TOKEN_REUSE_SECONDS
            renewed = executor.mint_sweep_credential("github", "acme/gitops")
            self.assertNotEqual(first, renewed)
            self.assertEqual(3, len(executor.calls))

        # The role check runs on every call, cached token or not.
        with mock.patch.object(credential_proxy, "repository_role", return_value="unregistered"):
            with self.assertRaises(PermissionError):
                executor.mint_sweep_credential("github", "acme/apps")
        self.assertEqual(3, len(executor.calls))

    def test_mint_sweep_credential_passes_the_sweep_flag(self):
        import github_token_refresh

        executor = self._executor()
        with mock.patch.object(credential_proxy, "repository_role", return_value="managed"):
            executor.mint_sweep_credential("github", "acme/gitops")
        (argv,) = executor.calls
        self.assertTrue(argv[0].endswith("/github_token_refresh.py"), argv)
        self.assertEqual(["--class-exit-codes", "--sweep", "acme/gitops"], argv[1:])
        # Two copies of one string, kept in step here for FORGE_READ_ONLY_FLAG's reason.
        self.assertEqual(github_token_refresh.SWEEP_FLAG, credential_proxy.FORGE_SWEEP_FLAG)

    def test_mint_sweep_credential_reserves_child_memory(self):
        # The sweep thread is covered by no route's reservation: it reserves
        # like any route that spawns.
        executor = self._executor()
        entered = []

        @contextlib.contextmanager
        def reserving(*args, **kwargs):
            entered.append("reserved")
            yield

        with mock.patch.object(credential_proxy, "repository_role", return_value="managed"), \
                mock.patch.object(executor, "reserve_child_memory", side_effect=reserving):
            executor.mint_sweep_credential("github", "acme/gitops")
        self.assertEqual(["reserved"], entered)

    def test_drop_sweep_credential_forgets_one_repositorys_token(self):
        executor = self._executor()
        with mock.patch.object(credential_proxy, "repository_role", return_value="managed"):
            first = executor.mint_sweep_credential("github", "acme/gitops")
            other = executor.mint_sweep_credential("github", "acme/apps")
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                executor.drop_sweep_credential("github", "acme/GitOps")
            self.assertNotIn(first, "\n".join(logs.output))
            renewed = executor.mint_sweep_credential("github", "acme/gitops")
            self.assertNotEqual(first, renewed)
            # The other repository's token is untouched.
            self.assertEqual(other, executor.mint_sweep_credential("github", "acme/apps"))
        self.assertEqual(3, len(executor.calls))
        # An unknown provider or an empty cache is a no-op.
        executor.drop_sweep_credential("nope", "acme/gitops")
        executor.drop_sweep_credential("github", "acme/unknown")


def _forge_class(name):
    return next(cls for cls in providers.AVAILABLE if cls.name == name)


class _SweepExecutor:
    """The executor surface `sweep_transport_for` reads: the sweep mint and drop,
    the broker's bounds, and tripwires on every other privileged operation."""

    timeout_seconds = 7.0
    max_output_bytes = 1 << 16

    def __init__(self):
        self.minted: list[tuple[str, str]] = []
        self.dropped: list[tuple[str, str]] = []

    def mint_sweep_credential(self, provider, repository):
        self.minted.append((provider, repository))
        return f"ghs_sweep_{len(self.minted)}"

    def drop_sweep_credential(self, provider, repository):
        self.dropped.append((provider, repository))

    def request_deadline(self):
        return None

    def mint_write_credential(self, provider, repository):
        raise AssertionError("the sweep never mints the write token")

    def refresh_forge_credential(self, provider, repository, caller=None):
        raise AssertionError("the sweep never refreshes the write credential")

    def mint_read_credential(self, provider, repository):
        raise AssertionError("the sweep never mints the context read token")


class SweepTransportTest(unittest.TestCase):
    """The sweep reads over HTTP with its own token on every forge."""

    def _opener(self, *answers):
        from test_providers_http_transport import Opener

        return Opener(*answers)

    def test_a_failed_sweep_mint_reads_as_no_credential_and_never_reaches_the_forge(self):
        """The readings sweep reports the cause by this code: `unauthorized`, not a fault of the forge's."""
        import vcs_readings

        forge = _forge_class("github")(refresh=mock.Mock(side_effect=AssertionError("no refresh")))
        for failure in (RuntimeError("sweep credential mint failed"), TimeoutError("sweep credential mint timed out")):
            with self.subTest(failure=type(failure).__name__):
                executor = _SweepExecutor()
                executor.mint_sweep_credential = mock.Mock(side_effect=failure)
                opener = self._opener({"items": []})
                transport = credential_proxy.sweep_transport_for(executor, forge, "acme/gitops", opener=opener)
                with self.assertRaises(providers.WorkspaceError) as raised:
                    transport.api("GET", "search/issues")
                self.assertEqual("FORGE_CREDENTIAL_UNAVAILABLE", raised.exception.fields.get("code"))
                self.assertIs(failure, raised.exception.__cause__)
                self.assertEqual([], opener.requests, "the forge is not asked without a token")
                self.assertEqual("unauthorized", vcs_readings.connection_state(raised.exception))
                self.assertNotIn(str(failure), str(raised.exception), "the helper's text stays out of the refusal")

    def test_a_repository_that_is_not_managed_keeps_its_own_refusal(self):
        import vcs_readings

        forge = _forge_class("github")(refresh=mock.Mock(side_effect=AssertionError("no refresh")))
        executor = _SweepExecutor()
        executor.mint_sweep_credential = mock.Mock(side_effect=PermissionError("acme/gitops is not a repository this install manages"))
        transport = credential_proxy.sweep_transport_for(executor, forge, "acme/gitops", opener=self._opener({"items": []}))
        with self.assertRaises(PermissionError) as raised:
            transport.api("GET", "search/issues")
        self.assertEqual("unauthorized", vcs_readings.connection_state(raised.exception))

    def test_github_com_gets_an_http_transport_at_api_github_com(self):
        forge = _forge_class("github")(refresh=mock.Mock(side_effect=AssertionError("no refresh")))
        executor = _SweepExecutor()
        opener = self._opener({"data": {"viewer": {"login": "kube-agents[bot]"}}}, {"items": []})

        transport = credential_proxy.sweep_transport_for(executor, forge, "acme/gitops", opener=opener)

        self.assertEqual("kube-agents[bot]", transport.whoami())
        self.assertEqual({"items": []}, transport.api("GET", "search/issues"))
        graphql, search = opener.requests
        self.assertEqual(("POST", "https://api.github.com/graphql"), (graphql.get_method(), graphql.full_url))
        self.assertEqual("https://api.github.com/search/issues", search.full_url)
        # The fake executor mints per call; the real one reuses its cached token.
        self.assertEqual("Bearer ghs_sweep_1", graphql.get_header("Authorization"))
        self.assertEqual("Bearer ghs_sweep_2", search.get_header("Authorization"))
        self.assertEqual(credential_proxy.GITHUB_COM_API_URL, "https://api.github.com")
        self.assertEqual(credential_proxy.GITHUB_COM_GRAPHQL_URL, "https://api.github.com/graphql")

    def test_a_search_answer_of_the_sweep_is_kept_under_search_not_under_core(self):
        """The sweep's transport hands the budget each answer's own quota, as the request path's does."""
        from test_providers_http_transport import _Response

        forge = _forge_class("github")(refresh=mock.Mock(side_effect=AssertionError("no refresh")))
        reset = 1767225600
        search = {
            "X-RateLimit-Limit": "30",
            "X-RateLimit-Remaining": "28",
            "X-RateLimit-Reset": str(reset),
            "X-RateLimit-Resource": "search",
        }
        budget = forge_budget.ForgeBudget(clock=lambda: reset - 30.0)
        opener = self._opener(_Response(b'{"items": []}', headers=search))

        transport = credential_proxy.sweep_transport_for(_SweepExecutor(), forge, "acme/gitops", opener=opener, budget=budget)
        transport.api("GET", "search/issues")

        self.assertEqual({("github", "search"): (30, 28)}, budget.quotas())

    def test_the_wait_a_refusal_asked_for_reaches_the_proposal_listing_through_the_sweep_transport(self):
        """On GitHub the listing reads the forge's wait through `_SweepTransport`, as it does through a bare metered one."""
        forge = _forge_class("github")(refresh=mock.Mock(side_effect=AssertionError("no refresh")))
        inner = mock.Mock(spec=["api", "whoami", "quota", "retry_after"])
        inner.retry_after.return_value = 900
        metered = forge_budget.metered(forge_budget.ForgeBudget(), inner, forge, "acme/gitops")

        transport = credential_proxy._SweepTransport(metered, lambda: None)

        self.assertEqual(900, transport.retry_after())
        self.assertEqual(900.0, credential_proxy.proposal_listing.ProposalListing._refusal_wait(transport))

    def test_a_sweep_transport_over_one_with_no_wait_to_report_reports_none(self):
        transport = credential_proxy._SweepTransport(mock.Mock(spec=["api", "whoami", "quota"]), lambda: None)

        self.assertIsNone(transport.retry_after())
        self.assertEqual(
            credential_proxy.proposal_listing.HELD_RETRY_SECONDS,
            credential_proxy.proposal_listing.ProposalListing._refusal_wait(transport),
        )

    def test_github_enterprise_server_gets_its_own_api_and_graphql(self):
        forge = _forge_class("github")(host="ghe.example.test", mint_write=mock.Mock(side_effect=AssertionError))
        executor = _SweepExecutor()
        opener = self._opener({"data": {"viewer": {"login": "kube-agents[bot]"}}}, [])

        transport = credential_proxy.sweep_transport_for(executor, forge, "acme/gitops", opener=opener)
        transport.whoami()
        transport.api("GET", "repos/acme/gitops/pulls")

        graphql, pulls = opener.requests
        self.assertEqual("https://ghe.example.test/api/graphql", graphql.full_url)
        self.assertEqual("https://ghe.example.test/api/v3/repos/acme/gitops/pulls", pulls.full_url)
        self.assertEqual("Bearer ghs_sweep_2", pulls.get_header("Authorization"))

    def test_the_sweep_mints_the_sweep_scope_and_never_the_write_scope(self):
        # The executor's write mint, write refresh and context read mint are
        # tripwires; Binding.whoami, which runs the write credential's ensure,
        # is one too. The forge's own write refresh and write mint are
        # recorded rather than raising: `BrokeredCredential.ensure` swallows
        # a refresh's exception, so a raising mock would pin nothing.
        refresh, mint_write = mock.Mock(), mock.Mock()
        for forge in (
            _forge_class("github")(refresh=refresh),
            _forge_class("github")(host="ghe.example.test", mint_write=mint_write),
        ):
            with self.subTest(host=forge.hosts[0]):
                executor = _SweepExecutor()
                opener = self._opener({"data": {"viewer": {"login": "kube-agents[bot]"}}}, {"items": []})
                with mock.patch.object(vcs_broker.Binding, "whoami", side_effect=AssertionError("Binding")):
                    transport = credential_proxy.sweep_transport_for(executor, forge, "acme/gitops", opener=opener)
                    transport.whoami()
                    transport.api("GET", "search/issues")
                self.assertEqual([("github", "acme/gitops"), ("github", "acme/gitops")], executor.minted)
                refresh.assert_not_called()
                mint_write.assert_not_called()

    def test_a_refused_sweep_token_is_dropped_and_the_call_asked_once_more(self):
        from test_providers_http_transport import refusal

        forge = _forge_class("github")(refresh=mock.Mock(side_effect=AssertionError("no refresh")))
        executor = _SweepExecutor()
        opener = self._opener(refusal(401, {"message": "Bad credentials"}), {"items": []})

        transport = credential_proxy.sweep_transport_for(executor, forge, "acme/gitops", opener=opener)

        self.assertEqual({"items": []}, transport.api("GET", "search/issues"))
        self.assertEqual([("github", "acme/gitops")], executor.dropped)
        first, second = opener.requests
        self.assertEqual("Bearer ghs_sweep_1", first.get_header("Authorization"))
        self.assertEqual("Bearer ghs_sweep_2", second.get_header("Authorization"))

        # Once: a second refusal is the answer, and the next token is the next call's.
        opener.answers = [refusal(401, {}), refusal(401, {})]
        with self.assertRaises(providers.WorkspaceError) as raised:
            transport.whoami()
        self.assertEqual(401, raised.exception.status)
        self.assertEqual(2, len(executor.dropped))

        # Any other refusal is not the token's: nothing is dropped, nothing retried.
        opener.answers = [refusal(403, {})]
        with self.assertRaises(providers.WorkspaceError):
            transport.api("GET", "search/issues")
        self.assertEqual(2, len(executor.dropped))
        self.assertEqual(0, len(opener.answers))

    def test_gitlab_and_gitea_read_with_their_static_token(self):
        with tempfile.TemporaryDirectory() as temp:
            token = Path(temp) / "token"
            token.write_text("glpat-static\n")
            gitlab = _forge_class("gitlab")("gitlab.example.test", str(token))
            gitea = _forge_class("gitea")(
                "gitea.example.test", str(token), label="gitea"
            )
            for forge, url, header in (
                (gitlab, "https://gitlab.example.test/api/v4/user", "Private-token"),
                (gitea, "https://gitea.example.test/api/v1/user", "Authorization"),
            ):
                with self.subTest(forge=forge.name):
                    executor = _SweepExecutor()
                    opener = self._opener({"login": "kube-agents", "username": "kube-agents", "id": 7})
                    transport = credential_proxy.sweep_transport_for(executor, forge, "acme/gitops", opener=opener)
                    self.assertEqual("kube-agents", transport.whoami())
                    (request,) = opener.requests
                    self.assertEqual(url, request.full_url)
                    self.assertIn("static", request.get_header(header))
                    self.assertEqual([], executor.minted)

    def test_a_forge_with_a_graphql_endpoint_is_asked_combined_requests_through_the_read_transport(self):
        with tempfile.TemporaryDirectory() as temp:
            token = Path(temp) / "token"
            token.write_text("glpat-static\n")
            ca = Path(temp) / "ca.pem"
            ca.write_text("not read: the opener stands in for the connection\n")
            gitlab = _forge_class("gitlab")("gitlab.example.test", str(token), ca_file=str(ca), ca_source="the Secret forge-ca")
            head = {"repository": {"tree": {"lastCommit": {"sha": "a" * 40}}}}
            opener = self._opener({"data": {"r0": head, "r1": None}})
            budget = forge_budget.ForgeBudget()
            transport = credential_proxy.sweep_transport_for(
                _SweepExecutor(), gitlab, "acme/gitops", opener=opener, budget=budget
            )
            # The forge's own combined request, as the broker's verb sends it.
            answers = gitlab.batch_list(
                transport.graphql, ["acme/gitops", "acme/gone"], providers.batch_query({"shape": "head-revision"})
            )
            self.assertEqual({"acme/gitops": {"revision": "a" * 40}, "acme/gone": {"missing": True}}, answers)
            (request,) = opener.requests
            self.assertEqual(
                ("POST", "https://gitlab.example.test/api/graphql"), (request.get_method(), request.full_url)
            )
            self.assertIn("static", request.get_header("Private-token"))
            self.assertEqual({"r0": "acme/gitops", "r1": "acme/gone"}, json.loads(request.data)["variables"])

    def test_a_forge_with_no_graphql_endpoint_keeps_a_read_transport_that_has_none(self):
        with tempfile.TemporaryDirectory() as temp:
            token = Path(temp) / "token"
            token.write_text("static-token\n")
            gitea = _forge_class("gitea")("gitea.example.test", str(token), label="gitea")
            self.assertEqual("", getattr(gitea, "graphql_url", ""))
            opener = self._opener({"data": {}})
            transport = credential_proxy.sweep_transport_for(_SweepExecutor(), gitea, "acme/gitops", opener=opener)
            with self.assertRaises(providers.WorkspaceError) as raised:
                transport.graphql("query { x }", {})
            self.assertIn("declares no GraphQL endpoint", str(raised.exception))
            self.assertEqual([], opener.requests)

    def test_the_sweep_transport_keeps_the_quota_the_forge_reports(self):
        # #4615: the sweep paces step 2 on this reading, on either kind of forge.
        from test_providers_http_transport import _Response

        github = _forge_class("github")(refresh=mock.Mock(side_effect=AssertionError("no refresh")))
        opener = self._opener(
            _Response(
                b"[]",
                headers={
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "250",
                    "X-RateLimit-Reset": "1767225600",
                    "X-RateLimit-Resource": "core",
                },
            )
        )
        transport = credential_proxy.sweep_transport_for(_SweepExecutor(), github, "acme/gitops", opener=opener)
        self.assertIsNone(transport.quota())
        transport.api("GET", "repos/acme/gitops/pulls/1/reviews")
        self.assertEqual(providers.QuotaReading(5000, 250, 1767225600.0), transport.quota())

        with tempfile.TemporaryDirectory() as temp:
            token = Path(temp) / "token"
            token.write_text("glpat-static\n")
            gitlab = _forge_class("gitlab")("gitlab.example.test", str(token))
            opener = self._opener(_Response(b"[]", headers={"RateLimit-Remaining": "40", "RateLimit-Limit": "600"}))
            transport = credential_proxy.sweep_transport_for(_SweepExecutor(), gitlab, "acme/gitops", opener=opener)
            transport.api("GET", "projects/1/merge_requests")
            self.assertEqual(providers.QuotaReading(600, 40, None), transport.quota())

    def test_a_minted_or_brokered_github_credential_is_an_app_installation(self):
        with tempfile.TemporaryDirectory() as temp:
            token = Path(temp) / "token"
            token.write_text("glpat-static\n")
            gitlab = _forge_class("gitlab")("gitlab.example.test", str(token))
            self.assertTrue(credential_proxy.sweep_app_credential(_forge_class("github")()))
            self.assertTrue(credential_proxy.sweep_app_credential(_forge_class("github")(host="ghe.example.test")))
            self.assertFalse(credential_proxy.sweep_app_credential(gitlab))
            static = _forge_class("github")()
            static.credential = gitlab.credential
            self.assertFalse(credential_proxy.sweep_app_credential(static))


class KubeProxyClientTest(unittest.TestCase):
    """Tests for kubeconfig rewriting and context registration with k8s-api-proxy."""

    CONTEXT = "gke_demo-project_us-central1_cluster-a"

    def test_rewrite_kubeconfig_for_kube_proxy(self):
        raw = f"apiVersion: v1\nkind: Config\ncurrent-context: {self.CONTEXT}\n"
        with (
            mock.patch.dict(
                os.environ,
                {
                    "KUBE_PROXY_URL": "https://platform-agent-kube-proxy.kubeagents-system.svc.cluster.local:8443",
                    "KUBE_PROXY_CA_FILE": "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt",
                    "CREDENTIAL_PROXY_TOKEN_FILE": "/var/run/secrets/kubeagents/credential-proxy/token",
                },
                clear=False,
            ),
            mock.patch.object(
                credential_proxy_client,
                "_default_kubeconfig_candidates",
                return_value=[],
            ),
        ):
            rewritten = credential_proxy_client.rewrite_kubeconfig_for_kube_proxy(raw)

        self.assertIn(
            f"server: https://platform-agent-kube-proxy.kubeagents-system.svc.cluster.local:8443/clusters/{self.CONTEXT}",
            rewritten,
        )
        self.assertIn(
            "certificate-authority: /var/run/secrets/kubeagents/kube-proxy-ca/ca.crt",
            rewritten,
        )
        self.assertIn(
            "tokenFile: /var/run/secrets/kubeagents/credential-proxy/token",
            rewritten,
        )
        self.assertEqual(self.CONTEXT, credential_proxy_client.read_current_context(rewritten))

    def test_merge_context_into_default_kubeconfig_preserves_current_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            kc = Path(tmp) / ".kubeconfig"
            kc.write_text(
                "apiVersion: v1\nkind: Config\ncurrent-context: in-cluster\n"
                "clusters:\n- name: in-cluster\n  cluster:\n    server: https://platform-agent-kube-proxy:8443/clusters/in-cluster\n"
                "contexts:\n- name: in-cluster\n  context:\n    cluster: in-cluster\n    user: kube-proxy-caller\n"
                "users:\n- name: kube-proxy-caller\n  user:\n    tokenFile: /var/run/secrets/kubeagents/credential-proxy/token\n",
                encoding="utf-8",
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "KUBE_PROXY_URL": "https://platform-agent-kube-proxy:8443",
                    },
                    clear=False,
                ),
                mock.patch.object(
                    credential_proxy_client,
                    "_default_kubeconfig_candidates",
                    return_value=[kc],
                ),
            ):
                credential_proxy_client.merge_context_into_default_kubeconfig(self.CONTEXT)
            updated = kc.read_text(encoding="utf-8")
            self.assertIn(
                f"https://platform-agent-kube-proxy:8443/clusters/{self.CONTEXT}",
                updated,
            )
            self.assertEqual("in-cluster", credential_proxy_client.read_current_context(updated))

    def test_execute_get_credentials_with_default_sandbox_kubeconfig_merges_without_overwriting_current_context(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kc = root / ".kubeconfig"
            kc.write_text(
                "apiVersion: v1\nkind: Config\ncurrent-context: in-cluster\n"
                "clusters:\n- name: in-cluster\n  cluster:\n    server: https://platform-agent-kube-proxy:8443/clusters/in-cluster\n"
                "contexts:\n- name: in-cluster\n  context:\n    cluster: in-cluster\n    user: kube-proxy-caller\n"
                "users:\n- name: kube-proxy-caller\n  user:\n    tokenFile: /var/run/secrets/kubeagents/credential-proxy/token\n",
                encoding="utf-8",
            )
            token_path = root / "token"
            token_path.write_text("projected-jwt", encoding="utf-8")

            fake_resp = io.StringIO(
                json.dumps(
                    {
                        "exitCode": 0,
                        "stdout": "",
                        "stderr": "",
                        "kubeconfig": (
                            "apiVersion: v1\nkind: Config\n"
                            f"current-context: {self.CONTEXT}\n"
                            f"clusters:\n- name: {self.CONTEXT}\n  cluster:\n    server: https://203.0.113.10\n"
                            f"contexts:\n- name: {self.CONTEXT}\n  context:\n    cluster: {self.CONTEXT}\n    user: {self.CONTEXT}\n"
                            f"users:\n- name: {self.CONTEXT}\n  user:\n    exec:\n      command: gke-gcloud-auth-plugin\n"
                        ),
                    }
                )
            )

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "KUBE_PROXY_URL": "https://platform-agent-kube-proxy:8443",
                        "KUBECONFIG": str(kc),
                        "HERMES_HOME": str(root),
                        "CREDENTIAL_PROXY_TOKEN_FILE": str(token_path),
                    },
                    clear=False,
                ),
                mock.patch.object(
                    credential_proxy_client,
                    "_default_kubeconfig_candidates",
                    return_value=[kc],
                ),
                mock.patch.object(
                    credential_proxy_client,
                    "open_broker_request",
                    return_value=contextlib.nullcontext(fake_resp),
                ),
                # This argv names its cluster in full, which the shim answers
                # itself with the kube-api proxy in use (#5447); this test is
                # the broker answer's path.
                mock.patch.object(
                    credential_proxy_client,
                    "answer_get_credentials_locally",
                    return_value=None,
                ),
            ):
                rc = credential_proxy_client.execute(
                    "http://127.0.0.1:8080",
                    [
                        "gcloud",
                        "container",
                        "clusters",
                        "get-credentials",
                        "fleet-01",
                        "--region=us-central1",
                        "--project=my-proj",
                    ],
                )
            self.assertEqual(0, rc)
            updated_default = kc.read_text(encoding="utf-8")
            self.assertEqual(
                "in-cluster",
                credential_proxy_client.read_current_context(updated_default),
            )
            self.assertIn(
                f"https://platform-agent-kube-proxy:8443/clusters/{self.CONTEXT}",
                updated_default,
            )
            per_cluster = (
                root / ".kubeconfigs" / "kubeconfig_demo-project_cluster-a_us-central1.yaml"
            )
            self.assertTrue(per_cluster.is_file())
            self.assertEqual(
                self.CONTEXT,
                credential_proxy_client.read_current_context(
                    per_cluster.read_text(encoding="utf-8")
                ),
            )


class GitAllowProtocolForHttpForgeTest(unittest.TestCase):
    """`_execute` widens `GIT_ALLOW_PROTOCOL` to `https:http` for an `http` forge on `execute_vcs_git`."""

    def test_git_allow_protocol_widens_for_allow_http_or_http_credential_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = CommandExecutor(
                timeout_seconds=5,
                max_output_bytes=4096,
                state_dir=root / "state",
            )
            executor.vcs_root.mkdir(parents=True, exist_ok=True)
            captured_envs = []

            class FakeProcess:
                returncode = 0

            def fake_popen(argv, *, cwd=None, env=None, **_kwargs):
                captured_envs.append(dict(env or {}))
                return FakeProcess()

            fake_captured = credential_proxy._CapturedOutput(
                stdout=b"", stderr=b"", truncated=False, timed_out=False, abandoned=False
            )
            with (
                mock.patch.object(subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(credential_proxy, "_capture_output", return_value=fake_captured),
            ):
                executor.execute_vcs_git(
                    ["git", "init"],
                    executor.vcs_root,
                    config=(
                        ("credential.helper", ""),
                        ("credential.https://gitea.example.test.helper", "/bin/true"),
                    ),
                )
                executor.execute_vcs_git(
                    ["git", "init"],
                    executor.vcs_root,
                    config=(("credential.helper", ""),),
                    allow_http=True,
                )
            self.assertEqual("https", captured_envs[0]["GIT_ALLOW_PROTOCOL"])
            self.assertEqual("https:http", captured_envs[1]["GIT_ALLOW_PROTOCOL"])


class ScopeCallerBindingTest(unittest.TestCase):
    """The scope role is bound to the publisher's ServiceAccount in both directions.

    The mcp binding's shape (MCPCallerBindingTest): no scope callers named
    means the scope audience confers nothing.
    """

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    MCP = "kubeagents-credential-proxy-mcp"
    SCOPE = "kubeagents-credential-proxy-scope"
    AGENT = "system:serviceaccount:kubeagents-system:agent"
    MCP_SA = "system:serviceaccount:kubeagents-system:agent-a2a-mcp"
    SCOPE_SA = "system:serviceaccount:kubeagents-system:agent-scope-publisher"

    def _authenticator(self, scope_callers=frozenset({SCOPE_SA})):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.MCP: credential_proxy.CALLER_ROLE_MCP,
                self.SCOPE: credential_proxy.CALLER_ROLE_SCOPE,
            },
            allowed_callers=frozenset({self.AGENT, self.MCP_SA, self.SCOPE_SA}),
            mcp_callers=frozenset({self.MCP_SA}),
            scope_callers=scope_callers,
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

    def _review(self, username, audience):
        return {
            "status": {
                "authenticated": True,
                "audiences": [audience],
                "user": {"username": username, "uid": "sa-uid", "groups": []},
            }
        }

    def test_a_scope_caller_presenting_any_other_audience_is_refused(self):
        for audience in (self.SHELL, self.CHAT, self.MCP):
            with self.subTest(audience=audience):
                with self.assertRaises(credential_proxy.AuthenticationError):
                    self._authenticator()._principal_from(self._review(self.SCOPE_SA, audience))

    def test_a_scope_caller_presenting_the_scope_audience_is_the_scope_role(self):
        principal = self._authenticator()._principal_from(self._review(self.SCOPE_SA, self.SCOPE))
        self.assertEqual(credential_proxy.CALLER_ROLE_SCOPE, principal.role)

    def test_another_caller_presenting_the_scope_audience_is_refused(self):
        for caller in (self.AGENT, self.MCP_SA):
            with self.subTest(caller=caller):
                with self.assertRaises(credential_proxy.AuthenticationError):
                    self._authenticator()._principal_from(self._review(caller, self.SCOPE))

    def test_with_no_scope_callers_named_the_scope_audience_confers_nothing(self):
        for caller in (self.AGENT, self.SCOPE_SA):
            with self.subTest(caller=caller):
                with self.assertRaisesRegex(
                    credential_proxy.AuthenticationError, "only for scope callers"
                ):
                    self._authenticator(frozenset())._principal_from(self._review(caller, self.SCOPE))

    def test_the_scope_callers_are_read_from_the_environment(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"{self.AGENT},{self.SCOPE_SA}",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_SCOPE_AUDIENCE": "aud-scope",
            "CREDENTIAL_PROXY_SCOPE_CALLERS": f" {self.SCOPE_SA} , ",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset({self.SCOPE_SA}), authenticator.scope_callers)
        self.assertEqual(
            credential_proxy.CALLER_ROLE_SCOPE,
            authenticator._principal_from(self._review(self.SCOPE_SA, "aud-scope")).role,
        )
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(
                self._review(self.SCOPE_SA, credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE)
            )
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(self._review(self.AGENT, "aud-scope"))

    def test_a_scope_audience_without_scope_callers_warns(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": self.AGENT,
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_SCOPE_AUDIENCE": "aud-scope",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset(), authenticator.scope_callers)
        self.assertTrue(any("CREDENTIAL_PROXY_SCOPE_CALLERS" in line for line in logs.output))


class ScopeAudienceTest(unittest.TestCase):
    """The scope publisher's audience: read raw, only inside the chat split, refused on a collision."""

    BASE = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": "system:serviceaccount:ns:agent",
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
    }

    def _build(self, **env):
        with mock.patch.dict(os.environ, {**self.BASE, **env}, clear=True):
            return credential_proxy.build_authenticator()

    def test_the_scope_audience_confers_its_own_role(self):
        authenticator = self._build(
            CREDENTIAL_PROXY_CHAT_AUDIENCE="aud-chat",
            CREDENTIAL_PROXY_SCOPE_AUDIENCE=credential_proxy.DEFAULT_CREDENTIAL_PROXY_SCOPE_AUDIENCE,
            CREDENTIAL_PROXY_SCOPE_CALLERS="system:serviceaccount:ns:agent-scope-publisher",
        )
        self.assertEqual(
            {
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE: credential_proxy.CALLER_ROLE_SHELL,
                "aud-chat": credential_proxy.CALLER_ROLE_CHAT,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_SCOPE_AUDIENCE: credential_proxy.CALLER_ROLE_SCOPE,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE: credential_proxy.CALLER_ROLE_SESSION_KV,
            },
            authenticator.audience_roles,
        )

    def test_unset_means_the_role_is_never_conferred(self):
        authenticator = self._build(CREDENTIAL_PROXY_CHAT_AUDIENCE="aud-chat")
        self.assertNotIn(credential_proxy.CALLER_ROLE_SCOPE, authenticator.audience_roles.values())

    def test_the_scope_audience_without_the_chat_split_starts_nothing(self):
        # Without the split no caller would have a role; the broker refuses to
        # start instead.
        with mock.patch.dict(
            os.environ, {**self.BASE, "CREDENTIAL_PROXY_SCOPE_AUDIENCE": "aud-scope"}, clear=True
        ):
            with self.assertRaisesRegex(RuntimeError, "CREDENTIAL_PROXY_CHAT_AUDIENCE"):
                credential_proxy.build_authenticator()

    def test_a_scope_audience_equal_to_another_roles_is_refused_with_a_warning(self):
        others = {
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            "CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE": "aud-a2a",
            "CREDENTIAL_PROXY_SESSION_AUDIENCE": "aud-session",
            "CREDENTIAL_PROXY_SESSION_CALLERS": "system:serviceaccount:ns:session",
            "CREDENTIAL_PROXY_WATCHER_AUDIENCE": "aud-watcher",
            "CREDENTIAL_PROXY_MCP_AUDIENCE": "aud-mcp",
            "CREDENTIAL_PROXY_MCP_CALLERS": "system:serviceaccount:ns:mcp",
        }
        for clash, role in (
            (credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE, credential_proxy.CALLER_ROLE_SHELL),
            ("aud-chat", credential_proxy.CALLER_ROLE_CHAT),
            ("aud-a2a", credential_proxy.CALLER_ROLE_A2A_CHAT),
            ("aud-session", credential_proxy.CALLER_ROLE_SESSION),
            ("aud-watcher", credential_proxy.CALLER_ROLE_WATCHER),
            ("aud-mcp", credential_proxy.CALLER_ROLE_MCP),
        ):
            with self.subTest(clash=clash):
                with mock.patch.dict(
                    os.environ,
                    {**self.BASE, **others, "CREDENTIAL_PROXY_SCOPE_AUDIENCE": clash},
                    clear=True,
                ):
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                        authenticator = credential_proxy.build_authenticator()
                self.assertNotIn(credential_proxy.CALLER_ROLE_SCOPE, authenticator.audience_roles.values())
                self.assertEqual(role, authenticator.audience_roles[clash])
                self.assertTrue(any("CREDENTIAL_PROXY_SCOPE_AUDIENCE" in line for line in logs.output))

    def test_the_default_scope_audience_is_no_other_roles_default(self):
        self.assertNotIn(
            credential_proxy.DEFAULT_CREDENTIAL_PROXY_SCOPE_AUDIENCE,
            {
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_CHAT_AUDIENCE,
                credential_proxy.DEFAULT_CREDENTIAL_PROXY_MCP_AUDIENCE,
                "kubeagents-credential-proxy-a2a-chat",
                "kubeagents-credential-proxy-watcher",
                "kubeagents-credential-proxy-session",
            },
        )
        self.assertIn(credential_proxy.CALLER_ROLE_SCOPE, credential_proxy.CALLER_ROLES)


class ScopeRouteAdmissionTest(unittest.TestCase):
    """The scope role reaches /v1/exec and no other route family."""

    def _permits(self, path):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = path
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-scope-publisher", uid="u", groups=(),
            role=credential_proxy.CALLER_ROLE_SCOPE,
        )
        return handler._role_permits(principal), handler.replies

    def test_the_exec_route_admits_the_scope_role(self):
        permitted, replies = self._permits("/v1/exec")
        self.assertTrue(permitted)
        self.assertEqual([], replies)

    def test_every_other_route_family_refuses_the_scope_role(self):
        for path in (
            credential_proxy.ADMISSION_PATH,
            "/v1/vcs/proposal-view",
            "/v1/github/refresh",
            "/v1/forge/refresh",
            credential_proxy.API_RELAY_PREFIX + "cloudasset.googleapis.com/v1/x",
            credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "server/x",
            credential_proxy.watcher_policy.WATCHER_GCP_PREFIX + "x",
            credential_proxy.watcher_policy.WATCHER_K8S_PREFIX + "api/v1/pods",
            credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX + "x",
            feedback_broker.ROUTE,
            "/v1/chat/api",
            "/v1/chat/a2a/events",
            "/v1/chat/events",
        ):
            with self.subTest(path=path):
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    permitted, replies = self._permits(path)
                self.assertFalse(permitted)
                self.assertEqual("CALLER_ROLE_FORBIDDEN", replies[0][1]["code"])

    def test_the_scope_role_runs_gcloud_only(self):
        self.assertEqual(frozenset({"gcloud"}), credential_proxy.ROLE_EXECUTABLES[credential_proxy.CALLER_ROLE_SCOPE])
        self.assertFalse(credential_proxy.executable_permitted(credential_proxy.CALLER_ROLE_SCOPE, "kubectl"))


class ScopeSlotShareTest(unittest.TestCase):
    """The scope share defaults to one and is held to the background cap."""

    def limit(self, raw, background_cap):
        with mock.patch.dict(os.environ, {credential_proxy.ENV_SCOPE_MAX_CONCURRENT_COMMANDS: raw}):
            return credential_proxy.scope_slot_limit_from_env(background_cap)

    def test_the_default_is_one(self):
        self.assertEqual(1, credential_proxy.DEFAULT_SCOPE_MAX_CONCURRENT_COMMANDS)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(1, credential_proxy.scope_slot_limit_from_env(6))

    def test_the_share_is_held_to_the_background_cap(self):
        for raw, background_cap, want, warns in (
            ("1", 6, 1, False),
            ("4", 6, 4, False),
            ("8", 6, 6, True),
            ("2", 1, 1, True),
            ("x", 6, 1, True),   # an unreadable value is the default
        ):
            with self.subTest(raw=raw, background_cap=background_cap):
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING") if warns else contextlib.nullcontext():
                    self.assertEqual(want, self.limit(raw, background_cap))


SCOPE_ASSET_SEARCH = [
    "gcloud", "asset", "search-all-resources", "--scope=folders/111",
    "--asset-types=container.googleapis.com/Cluster", "--format=json(name,location)",
]
SCOPE_PROBE = ["gcloud", "container", "clusters", "list", "--project", "p-one", "--format=value(name,location)"]


class ScopeExecRouteTest(unittest.TestCase):
    """The scope role through the real exec route, with a gcloud stub."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        policy_path = root / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        self.scope_file = root / "scope.json"
        self.scope_file.write_text(json.dumps({
            "present": True, "projects": [], "folders": ["111"], "organizations": [],
            "sharedVpcHosts": [], "metricsScopes": [], "maxProjects": 10,
            "exclude": {"projects": [], "clusters": []},
        }), encoding="utf-8")
        env = mock.patch.dict(os.environ, {credential_proxy.scope_policy.SCOPE_FILE_ENV: str(self.scope_file)})
        env.start()
        self.addCleanup(env.stop)
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=5, max_output_bytes=65536, state_dir=str(root / "state"), scoped_pool=None
        )
        stub_dir = root / "bin"
        stub_dir.mkdir()
        self.exit_file = root / "exit"
        self.exit_file.write_text("0", encoding="utf-8")
        gcloud = stub_dir / "gcloud"
        gcloud.write_text(textwrap.dedent(f"""\
            #!/bin/bash
            echo "$@" >> {root / "calls"}
            case "$1" in
              asset) echo '[{{"name":"//container.googleapis.com/projects/p-one/locations/us-central1/clusters/c1","location":"us-central1"}}]' ;;
              container) echo "c1 us-central1" ;;
            esac
            exit "$(cat {self.exit_file})"
            """), encoding="utf-8")
        gcloud.chmod(0o755)
        CredentialProxyHandler.executor.executables["gcloud"] = str(gcloud)
        self.calls = root / "calls"
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.scope_window = credential_proxy.scope_policy.MemberWindow()
        self.addCleanup(setattr, CredentialProxyHandler, "scope_window", credential_proxy.scope_policy.MemberWindow())
        # Unbounded, whatever an earlier `serve` test left: at the default
        # share of one, a command sent as the last one's response arrives can
        # find its slot not yet released (the response is written inside it).
        # The share has its own tests below.
        CredentialProxyHandler.scope_slots = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post_as(self, role, payload):
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-scope-publisher", uid="u", groups=(), role=role
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch.object(CredentialProxyHandler, "_authenticated", return_value=principal):
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())

    def scope(self, payload):
        return self.post_as(credential_proxy.CALLER_ROLE_SCOPE, payload)

    def refused(self, payload, rule):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self.scope(payload)
        self.assertEqual(403, status, body)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
        self.assertEqual(rule, body["rule"])
        return body

    def test_a_lookup_opens_the_probe_for_the_members_it_returned(self):
        self.refused({"argv": SCOPE_PROBE}, credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT)
        status, body = self.scope({"argv": SCOPE_ASSET_SEARCH})
        self.assertEqual(200, status, body)
        self.assertEqual(0, body["exitCode"])
        status, body = self.scope({"argv": SCOPE_PROBE})
        self.assertEqual(200, status, body)
        self.assertEqual("c1 us-central1\n", body["stdout"])
        self.assertEqual(2, len(self.calls.read_text(encoding="utf-8").splitlines()))

    def test_the_management_project_variable_opens_the_probe_for_that_project_alone(self):
        mgmt_probe = [*SCOPE_PROBE[:5], "mgmt-proj", SCOPE_PROBE[6]]
        self.refused({"argv": mgmt_probe}, credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT)
        with mock.patch.dict(os.environ, {credential_proxy.scope_policy.MANAGEMENT_PROJECT_ENV: " mgmt-proj \n"}):
            status, body = self.scope({"argv": mgmt_probe})
            self.assertEqual(200, status, body)
            self.assertEqual("c1 us-central1\n", body["stdout"])
            # Only the clusters list takes it, and it opens nothing else.
            self.refused({"argv": SCOPE_PROBE}, credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT)
            self.refused({"argv": ["gcloud", "compute", "shared-vpc", "list-associated-resources", "mgmt-proj",
                                   "--format=json(id,type)"]}, credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT)
        self.assertEqual(["container clusters list --project mgmt-proj --format=value(name,location)"],
                         self.calls.read_text(encoding="utf-8").splitlines())

    def test_a_declared_project_opens_the_probe_unless_excluded(self):
        declaration = json.loads(self.scope_file.read_text(encoding="utf-8"))
        declaration["projects"] = ["team-a", "legacy-1"]
        declaration["exclude"]["projects"] = ["legacy-*"]
        self.scope_file.write_text(json.dumps(declaration), encoding="utf-8")
        status, body = self.scope({"argv": [*SCOPE_PROBE[:5], "team-a", SCOPE_PROBE[6]]})
        self.assertEqual(200, status, body)
        self.refused({"argv": [*SCOPE_PROBE[:5], "legacy-1", SCOPE_PROBE[6]]},
                     credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT)

    def test_a_failed_lookup_records_nothing(self):
        self.exit_file.write_text("1", encoding="utf-8")
        status, body = self.scope({"argv": SCOPE_ASSET_SEARCH})
        self.assertEqual(200, status, body)
        self.assertEqual(1, body["exitCode"])
        self.refused({"argv": SCOPE_PROBE}, credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT)

    def test_refusals_never_run_gcloud(self):
        for payload, rule in (
            ({"argv": [*SCOPE_ASSET_SEARCH, "--impersonate-service-account=x@y"]}, credential_proxy.scope_policy.RULE_SCOPE_ARGV),
            ({"argv": [*SCOPE_ASSET_SEARCH, "--verbosity=debug"]}, credential_proxy.scope_policy.RULE_SCOPE_ARGV),
            ({"argv": ["gcloud", "auth", "print-access-token"]}, credential_proxy.scope_policy.RULE_SCOPE_ARGV),
            ({"argv": [*SCOPE_ASSET_SEARCH[:3], "--scope=folders/999", *SCOPE_ASSET_SEARCH[4:]]}, credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT),
            ({"argv": SCOPE_ASSET_SEARCH, "stdin": "x"}, credential_proxy.scope_policy.RULE_SCOPE_REQUEST),
            ({"argv": SCOPE_ASSET_SEARCH, "cwd": "/tmp"}, credential_proxy.scope_policy.RULE_SCOPE_REQUEST),
            ({"argv": SCOPE_ASSET_SEARCH, "kubeconfigContext": "gke_p_l_c"}, credential_proxy.scope_policy.RULE_SCOPE_REQUEST),
            ({"argv": SCOPE_ASSET_SEARCH, "wantsKubeconfig": True}, credential_proxy.scope_policy.RULE_SCOPE_REQUEST),
            ({"argv": ["kubectl", "get", "pods"]}, credential_proxy.RULE_CALLER_EXECUTABLE),
        ):
            with self.subTest(payload=payload):
                self.refused(payload, rule)
        self.assertFalse(self.calls.exists())

    def test_without_a_scope_file_nothing_is_admitted(self):
        self.scope_file.unlink()
        self.refused({"argv": SCOPE_ASSET_SEARCH}, credential_proxy.scope_policy.RULE_SCOPE_ARGUMENT)
        self.assertFalse(self.calls.exists())

    def test_scope_commands_are_admitted_as_background_work(self):
        asked = []
        real = CredentialProxyHandler.executor.request_slot

        def recording(caller=None, klass=None):
            asked.append(klass)
            return real(caller=caller, klass=klass)

        with mock.patch.object(CredentialProxyHandler.executor, "request_slot", recording):
            status, body = self.scope({"argv": SCOPE_ASSET_SEARCH})
            self.assertEqual(200, status, body)
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, {"argv": ["gcloud", "container", "clusters", "list"]})
            self.assertEqual(200, status, body)
        self.assertEqual([credential_proxy.CLASS_BACKGROUND, credential_proxy.CLASS_INTERACTIVE], asked)

    def test_the_shell_is_not_held_to_the_scope_shapes(self):
        status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, {"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)

    def test_the_scope_role_has_its_own_slot_bound(self):
        slots = credential_proxy.SessionSlots(
            1, role=credential_proxy.CALLER_ROLE_SCOPE,
            env_name=credential_proxy.ENV_SCOPE_MAX_CONCURRENT_COMMANDS, bound=credential_proxy.ADMISSION_BOUND_SCOPE,
        )
        with slots.acquire(credential_proxy.CALLER_ROLE_SCOPE):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as refused:
                with slots.acquire(credential_proxy.CALLER_ROLE_SCOPE):
                    pass
            self.assertIn("scope", str(refused.exception))
            self.assertIn(credential_proxy.ENV_SCOPE_MAX_CONCURRENT_COMMANDS, str(refused.exception))
            self.assertEqual(credential_proxy.ADMISSION_BOUND_SCOPE, refused.exception.bound)
            # The session and the shell are not counted against it.
            with slots.acquire(credential_proxy.CALLER_ROLE_SESSION), slots.acquire(credential_proxy.CALLER_ROLE_SHELL):
                pass
        self.assertIn(credential_proxy.ADMISSION_BOUND_SCOPE, credential_proxy.ADMISSION_BOUNDS)

    def test_a_scope_command_at_its_bound_is_answered_busy(self):
        CredentialProxyHandler.scope_slots = credential_proxy.SessionSlots(
            0, role=credential_proxy.CALLER_ROLE_SCOPE,
            env_name=credential_proxy.ENV_SCOPE_MAX_CONCURRENT_COMMANDS, bound=credential_proxy.ADMISSION_BOUND_SCOPE,
        )
        self.addCleanup(setattr, CredentialProxyHandler, "scope_slots", None)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self.scope({"argv": SCOPE_ASSET_SEARCH})
        self.assertEqual(503, status, body)
        self.assertEqual("CREDENTIAL_PROXY_BUSY", body["code"])
        self.assertEqual(credential_proxy.ADMISSION_BOUND_SCOPE, body["bound"])
        self.assertFalse(self.calls.exists())


class TeamsSocketConnectTest(unittest.TestCase):
    """POST /v1/chat/teams/socket: the socket-mode connect call the broker makes
    under the bot's token, and the four fields it hands back."""

    BOT_TOKEN = "bot-framework-token-0123456789"
    SOCKET_TOKEN = "one-socket-access-token-abcdef"
    SOCKET_QUERY = "hub=teams&asrs_request_id=req-query-marker"
    SOCKET_URL = "https://kube-amer.service.signalr.net/client/?" + SOCKET_QUERY
    CONNECTION_ID = "h5Kq_3x-AbCdEfGhIjKlMn"

    def _relay(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="app-password-zyx", tenant_id="tenant-1")
        relay._token = self.BOT_TOKEN
        relay._token_expires_at = time.time() + 3600
        return relay

    def _answer(self, **changes):
        answer = {
            "url": self.SOCKET_URL,
            "accessToken": self.SOCKET_TOKEN,
            "expiresIn": 600,
            "protocolVersion": 1,
        }
        answer.update(changes)
        return answer

    @staticmethod
    def _response(answer):
        raw = answer if isinstance(answer, bytes) else json.dumps(answer).encode("utf-8")
        resp = mock.MagicMock()
        resp.read.return_value = raw
        resp.__enter__.return_value = resp
        return resp

    def _http_error(self, status, body=b"", headers=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        return urllib.error.HTTPError(
            "https://amer.botapi.skype.com/v3/websockets/connect", status, "x", headers or {}, io.BytesIO(raw)
        )

    def _post(self, body, *, relay="default", opener=None, raw=None):
        """Serve one request through the Teams POST handler with the opener
        stubbed; returns (status, payload, headers, log lines, opener mock)."""
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = credential_proxy.TEAMS_SOCKET_ROUTE
        handler.command = "POST"
        data = raw if raw is not None else json.dumps(body).encode("utf-8")
        handler.headers = {"Content-Length": str(len(data))}
        handler.rfile = io.BytesIO(data)
        handler.max_request_bytes = 65536
        handler.teams_relay = self._relay() if relay == "default" else relay
        captured = {}
        handler._json = lambda status, payload, headers=None: captured.update(
            status=status, payload=payload, headers=headers
        )
        if opener is None:
            opener = {"return_value": self._response(self._answer())}
        with (
            mock.patch.object(credential_proxy._TEAMS_OPENER, "open", **opener) as opened,
            self.assertLogs("credential-proxy", level="INFO") as logs,
        ):
            # A line of the test's own, so a path that logs nothing still leaves the block.
            credential_proxy.LOGGER.info("socket test request")
            handler._handle_teams_post()
        lines = [line for line in logs.output if "socket test request" not in line]
        return captured["status"], captured["payload"], captured["headers"], lines, opened

    def _assert_nothing_leaks(self, payload, headers, lines):
        """No response body, response header or log line carries the bot's
        token, the socket's access token or the socket URL's query."""
        for text in (json.dumps(payload), json.dumps(headers), "\n".join(lines)):
            self.assertNotIn(self.BOT_TOKEN, text)
            self.assertNotIn("app-password-zyx", text)
            self.assertNotIn(self.SOCKET_QUERY, text)
            self.assertNotIn("req-query-marker", text)
        for text in (json.dumps(headers), "\n".join(lines)):
            self.assertNotIn(self.SOCKET_TOKEN, text)

    def test_teams_socket_success_answers_the_four_fields_and_nothing_else(self):
        extra = self._answer(negotiateVersion=1, botKey="app-id-123", debug={"accessToken": "second-token"})
        status, payload, headers, lines, _ = self._post(
            {"geo": "amer"}, opener={"return_value": self._response(extra)}
        )
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual(
            {"url": self.SOCKET_URL, "accessToken": self.SOCKET_TOKEN, "expiresIn": 600, "protocolVersion": 1},
            payload,
        )
        self.assertIsNone(headers)
        self.assertEqual(1, len(lines), lines)
        self.assertIn("geo=amer", lines[0])
        self.assertIn("outcome=connected", lines[0])
        self._assert_nothing_leaks({}, headers, lines)

    def test_teams_socket_protocol_version_reads_null_when_microsoft_sends_none(self):
        answer = self._answer()
        del answer["protocolVersion"]
        for upstream in (answer, self._answer(protocolVersion=None)):
            status, payload, _, _, _ = self._post({"geo": "emea"}, opener={"return_value": self._response(upstream)})
            self.assertEqual(HTTPStatus.OK, status)
            self.assertEqual({"url", "accessToken", "expiresIn", "protocolVersion"}, set(payload))
            self.assertIsNone(payload["protocolVersion"])
        status, payload, _, _, _ = self._post(
            {"geo": "emea"}, opener={"return_value": self._response(self._answer(protocolVersion="1.0", expiresIn=599.5))}
        )
        self.assertEqual((HTTPStatus.OK, "1.0", 599.5), (status, payload["protocolVersion"], payload["expiresIn"]))

    def test_teams_socket_upstream_request_is_a_bodyless_post_with_the_bot_token(self):
        for geo in credential_proxy.TEAMS_SOCKET_GEOS:
            with self.subTest(geo=geo):
                status, _, _, _, opened = self._post({"geo": geo})
                self.assertEqual(HTTPStatus.OK, status)
                opened.assert_called_once()
                request = opened.call_args.args[0]
                self.assertEqual(f"https://{geo}.botapi.skype.com/v3/websockets/connect", request.full_url)
                self.assertEqual("POST", request.get_method())
                self.assertIsNone(request.data)
                self.assertEqual(
                    {"Authorization": f"Bearer {self.BOT_TOKEN}", "Content-length": "0"},
                    dict(request.header_items()),
                )
                self.assertEqual(
                    credential_proxy.TEAMS_SOCKET_CONNECT_TIMEOUT_SECONDS, opened.call_args.kwargs["timeout"]
                )
        self.assertEqual(("amer", "emea", "apac"), credential_proxy.TEAMS_SOCKET_GEOS)
        # The connect host is not a service URL the relay accepts for activities.
        self.assertEqual(
            ("smba.trafficmanager.net", "api.botframework.com"), credential_proxy.TEAMS_TRUSTED_SERVICE_HOSTS
        )
        self.assertFalse(credential_proxy.is_trusted_teams_service_url("https://amer.botapi.skype.com/"))

    def test_teams_service_url_that_names_an_ip_literal_is_refused(self):
        self.assertTrue(credential_proxy.is_trusted_teams_service_url("https://smba.trafficmanager.net/teams/"))
        self.assertTrue(credential_proxy.is_trusted_teams_service_url("https://europe.botframework.com/"))
        for url in (
            "https://[::1%25.botframework.com]/",
            "https://[fe80::1%25x.botframework.com]:8443/teams/",
            "https://[v1.botframework.com]/",
            "https://[::1]/",
            "https://amer%25.botframework.com/",
        ):
            with self.subTest(url=url):
                self.assertFalse(credential_proxy.is_trusted_teams_service_url(url))

    def test_teams_socket_replaces_goes_upstream_as_its_header(self):
        status, _, _, lines, opened = self._post({"geo": "apac", "replaces": self.CONNECTION_ID})
        self.assertEqual(HTTPStatus.OK, status)
        request = opened.call_args.args[0]
        self.assertEqual(
            {
                "Authorization": f"Bearer {self.BOT_TOKEN}",
                "Content-length": "0",
                "X-ms-socket-replaces-connection-id": self.CONNECTION_ID,
            },
            dict(request.header_items()),
        )
        self.assertEqual("x-ms-socket-replaces-connection-id", credential_proxy.TEAMS_SOCKET_REPLACES_HEADER)
        self.assertIn("replacing=True", lines[0])
        longest = "a" * credential_proxy.TEAMS_SOCKET_REPLACES_MAX_CHARS
        status, _, _, _, opened = self._post({"geo": "apac", "replaces": longest})
        self.assertEqual(HTTPStatus.OK, status)
        self.assertEqual(longest, opened.call_args.args[0].get_header("X-ms-socket-replaces-connection-id"))

    def test_teams_socket_refuses_a_bad_request_before_any_upstream_call(self):
        too_long = "a" * (credential_proxy.TEAMS_SOCKET_REPLACES_MAX_CHARS + 1)
        bodies = (
            # geo
            {},
            {"geo": ""},
            {"geo": "AMER"},
            {"geo": "amer "},
            {"geo": "us"},
            {"geo": "amer.evil.example/x?"},
            {"geo": "amer\n"},
            {"geo": None},
            {"geo": 1},
            {"geo": ["amer"]},
            {"geo": {"name": "amer"}},
            # replaces
            {"geo": "amer", "replaces": ""},
            {"geo": "amer", "replaces": None},
            {"geo": "amer", "replaces": 7},
            {"geo": "amer", "replaces": ["abc"]},
            {"geo": "amer", "replaces": too_long},
            {"geo": "amer", "replaces": "abc def"},
            {"geo": "amer", "replaces": "abc\r\nx-injected: 1"},
            {"geo": "amer", "replaces": "abc\n"},
            {"geo": "amer", "replaces": "abc=="},
            {"geo": "amer", "replaces": "abc/def"},
            {"geo": "amer", "replaces": "abc.def"},
            {"geo": "amer", "replaces": "abé"},
            # any other key
            {"geo": "amer", "url": "https://example.com/"},
            {"geo": "amer", "serviceUrl": "https://smba.trafficmanager.net/teams/"},
            {"geo": "amer", "replaces": self.CONNECTION_ID, "extra": True},
        )
        for body in bodies:
            with self.subTest(body=body):
                status, payload, headers, lines, opened = self._post(body)
                self.assertEqual(HTTPStatus.BAD_REQUEST, status)
                self.assertEqual({"error"}, set(payload))
                opened.assert_not_called()
                self.assertEqual(1, len(lines), lines)
                self.assertIn("outcome=bad_request", lines[0])
                self.assertNotIn("evil.example", lines[0])
                self.assertNotIn("x-injected", lines[0])
                self._assert_nothing_leaks(payload, headers, lines)
        # A body that is not a JSON object, or not JSON, or absent.
        for raw in (b'["amer"]', b'"amer"', b"null", b"geo=amer", b""):
            with self.subTest(raw=raw):
                status, payload, _, lines, opened = self._post(None, raw=raw)
                self.assertEqual(HTTPStatus.BAD_REQUEST, status)
                self.assertEqual({"error"}, set(payload))
                opened.assert_not_called()
                self.assertIn("outcome=bad_request", lines[0])

    def test_teams_socket_malformed_upstream_answer_is_a_502_that_echoes_nothing(self):
        token = self.SOCKET_TOKEN
        no_url = self._answer()
        del no_url["url"]
        no_token = self._answer()
        del no_token["accessToken"]
        no_expiry = self._answer()
        del no_expiry["expiresIn"]
        answers = (
            # not an object
            b"not json",
            b"",
            b"\xff\xfe",
            json.dumps([self._answer()]).encode(),
            json.dumps(token).encode(),
            b"null",
            # url
            no_url,
            self._answer(url=None),
            self._answer(url=""),
            self._answer(url=["https://kube.service.signalr.net/"]),
            self._answer(url="http://kube.service.signalr.net/client/?t=req-query-marker"),
            self._answer(url="wss://kube.service.signalr.net/client/"),
            self._answer(url="//kube.service.signalr.net/client/"),
            self._answer(url="kube.service.signalr.net/client/"),
            self._answer(url="https://user@kube.service.signalr.net/client/"),
            self._answer(url="https://user:pass@kube.service.signalr.net/client/"),
            self._answer(url="https://@kube.service.signalr.net/client/"),
            self._answer(url="https://evilservice.signalr.net.example.com/client/"),
            self._answer(url="https://kube.service.signalr.net.example.com/client/"),
            self._answer(url="https://xservice.signalr.net/client/"),
            self._answer(url="https://signalr.net/client/"),
            self._answer(url="https://example.com/service.signalr.net/"),
            self._answer(url="https://example.com/?h=.service.signalr.net"),
            self._answer(url="https://example.com/#.service.signalr.net"),
            self._answer(url="https://example.com\\@kube.service.signalr.net/"),
            self._answer(url="https://kube.service.signalr.net\\@example.com/"),
            self._answer(url="https://kube.service.signalr.net:port/client/"),
            self._answer(url="https://kube.service.signalr.net./client/"),
            self._answer(url="https://kube.service.signalr.net/client/ x"),
            self._answer(url="https://kube.service.signalr.net/\nclient/"),
            self._answer(url=" https://kube.service.signalr.net/client/"),
            self._answer(url="https://[::1%25.service.signalr.net]:8443/"),
            self._answer(url="https://[fe80::1%25x.service.signalr.net]/client/"),
            self._answer(url="https://[::1]/client/"),
            self._answer(url="https://[v1.service.signalr.net]/client/"),
            # No bracket: only the refused-characters half of the check refuses it.
            self._answer(url="https://amer%25.service.signalr.net/"),
            # accessToken
            no_token,
            self._answer(accessToken=""),
            self._answer(accessToken=None),
            self._answer(accessToken=12345),
            self._answer(accessToken=[token]),
            # expiresIn
            no_expiry,
            self._answer(expiresIn=0),
            self._answer(expiresIn=-1),
            self._answer(expiresIn=-0.5),
            self._answer(expiresIn="600"),
            self._answer(expiresIn=None),
            self._answer(expiresIn=True),
            self._answer(expiresIn=[600]),
            json.dumps(self._answer()).replace("600", "NaN").encode(),
            json.dumps(self._answer()).replace("600", "Infinity").encode(),
            # protocolVersion
            self._answer(protocolVersion={"major": 1}),
            self._answer(protocolVersion=[1]),
            self._answer(protocolVersion=True),
            self._answer(protocolVersion=1.5),
            self._answer(protocolVersion="v" * (credential_proxy.TEAMS_SOCKET_PROTOCOL_VERSION_MAX_CHARS + 1)),
            # over the read bound
            json.dumps(self._answer(padding="p" * credential_proxy.TEAMS_SOCKET_ANSWER_MAX_BYTES)).encode(),
        )
        for answer in answers:
            with self.subTest(answer=answer):
                status, payload, headers, lines, _ = self._post(
                    {"geo": "amer"}, opener={"return_value": self._response(answer)}
                )
                self.assertEqual(HTTPStatus.BAD_GATEWAY, status)
                self.assertEqual({"error": "Teams socket connect answer is malformed"}, payload)
                self.assertIsNone(headers)
                self.assertEqual(1, len(lines), lines)
                self.assertIn("geo=amer", lines[0])
                self.assertIn("outcome=malformed_answer", lines[0])
                self.assertNotIn("signalr", "\n".join(lines))
                self.assertNotIn(token, json.dumps(payload))
                self._assert_nothing_leaks(payload, headers, lines)

    def test_teams_socket_url_host_is_azure_signalr_or_a_name_under_it(self):
        for url in (
            "https://service.signalr.net/",
            "https://kube-amer.service.signalr.net/client/?hub=x",
            "https://a.b.service.signalr.net:443/client/",
            "https://KUBE.Service.SignalR.Net/client/",
        ):
            with self.subTest(url=url):
                self.assertTrue(credential_proxy.is_teams_socket_url(url))
                status, payload, _, _, _ = self._post(
                    {"geo": "amer"}, opener={"return_value": self._response(self._answer(url=url))}
                )
                self.assertEqual((HTTPStatus.OK, url), (status, payload["url"]))

    def test_the_broker_and_the_receiver_agree_on_the_geos_and_the_socket_host(self):
        signalr_go = (_REPO_ROOT / "a2a" / "teamsinbound" / "signalr.go").read_text(encoding="utf-8")
        socket_go = (_REPO_ROOT / "a2a" / "teamsinbound" / "socket.go").read_text(encoding="utf-8")
        self.assertRegex(
            signalr_go,
            rf'\bsocketHostSuffix\s*=\s*"{re.escape(credential_proxy.TEAMS_SOCKET_SIGNALR_HOST)}"',
        )
        self.assertRegex(
            signalr_go,
            rf'\bsocketHostRefusedChars\s*=\s*"{re.escape(credential_proxy.TEAMS_SOCKET_HOST_REFUSED_CHARS)}"',
        )
        self.assertRegex(
            signalr_go,
            rf'\bsocketHostIPLiteralPrefix\s*=\s*"{re.escape(credential_proxy.TEAMS_SOCKET_HOST_IP_LITERAL_PREFIX)}"',
        )
        geos = re.search(r"\bsocketGeos\s*=\s*\[\]string\{([^}]*)\}", socket_go)
        self.assertIsNotNone(geos, "socket.go no longer declares socketGeos as a string slice literal")
        self.assertEqual(credential_proxy.TEAMS_SOCKET_GEOS, tuple(re.findall(r'"([^"]*)"', geos.group(1))))

    def test_teams_socket_refusal_carries_microsofts_message(self):
        said = "Socket mode is not enabled for this bot."
        for upstream_status in (401, 403):
            for body in (
                {"error": {"code": "Forbidden", "message": said}},
                {"message": said},
                {"error": said},
                said,
            ):
                with self.subTest(status=upstream_status, body=body):
                    status, payload, headers, lines, _ = self._post(
                        {"geo": "emea"}, opener={"side_effect": self._http_error(upstream_status, body)}
                    )
                    self.assertEqual(upstream_status, int(status))
                    self.assertEqual(
                        {
                            "error": "Teams socket connect refused",
                            "teams": {"status": upstream_status, "message": said},
                        },
                        payload,
                    )
                    self.assertIsNone(headers)
                    self.assertEqual(1, len(lines), lines)
                    self.assertIn("geo=emea", lines[0])
                    self.assertIn("outcome=refused", lines[0])
                    self.assertIn(said, lines[0])
                    self._assert_nothing_leaks(payload, headers, lines)

    def test_teams_socket_refusal_message_is_plain_bounded_and_redacted(self):
        # Not a plain string, or no body: the status alone.
        for body in (b"", b"<html>no</html>", {"error": {"message": {"nested": "x"}}}, {"error": {"message": 5}}, [1], {"message": "  "}):
            with self.subTest(body=body):
                status, payload, _, _, _ = self._post(
                    {"geo": "amer"}, opener={"side_effect": self._http_error(403, body)}
                )
                self.assertEqual(HTTPStatus.FORBIDDEN, status)
                self.assertEqual({"error": "Teams socket connect refused", "teams": {"status": 403}}, payload)
        # Bounded, and stripped of control characters.
        long_text = "refused\r\nforged line " + "m" * 1000
        status, payload, _, lines, _ = self._post(
            {"geo": "amer"}, opener={"side_effect": self._http_error(403, {"error": {"message": long_text}})}
        )
        message = payload["teams"]["message"]
        self.assertEqual(credential_proxy.TEAMS_UPSTREAM_MESSAGE_MAX_CHARS, len(message))
        self.assertTrue(message.startswith("refusedforged line mmm"), message)
        self.assertEqual(1, len(lines), lines)
        # Redacted before it is cut, so no part of a credential's shape survives.
        github_token = "ghp_" + "a" * 36
        status, payload, _, _, _ = self._post(
            {"geo": "amer"},
            opener={"side_effect": self._http_error(401, {"error": {"message": f"token {github_token} rejected"}})},
        )
        self.assertEqual("token [REDACTED] rejected", payload["teams"]["message"])
        for said in (f"token {github_token} rejected", "x" * 240 + " " + github_token):
            status, payload, headers, lines, _ = self._post(
                {"geo": "amer"}, opener={"side_effect": self._http_error(401, {"error": {"message": said}})}
            )
            self.assertEqual(HTTPStatus.UNAUTHORIZED, status)
            self.assertNotIn("ghp_", payload["teams"]["message"])
            for text in (json.dumps(payload), "\n".join(lines)):
                self.assertNotIn(github_token, text)
                self.assertNotIn("ghp_aaaa", text)

    def test_teams_socket_rate_limit_passes_a_numeric_retry_after_through(self):
        for sent, want in (
            ("17", {"Retry-After": "17"}),
            (" 5 ", {"Retry-After": "5"}),
            ("0", {"Retry-After": "0"}),
            (None, None),
            ("", None),
            ("Wed, 21 Oct 2026 07:28:00 GMT", None),
            ("1.5", None),
            ("-3", None),
            ("17\r\nx-injected: 1", None),
            ("9" * 7, None),
        ):
            with self.subTest(sent=sent):
                upstream_headers = {} if sent is None else {"Retry-After": sent}
                status, payload, headers, lines, _ = self._post(
                    {"geo": "apac"},
                    opener={"side_effect": self._http_error(429, {"error": {"message": "slow down"}}, upstream_headers)},
                )
                self.assertEqual(HTTPStatus.TOO_MANY_REQUESTS, status)
                self.assertEqual({"error": "Teams socket connect rate limited", "teams": {"status": 429}}, payload)
                self.assertEqual(want, headers)
                self.assertEqual(1, len(lines), lines)
                self.assertIn("outcome=rate_limited", lines[0])
        # A real header object, as urllib hands one over.
        message = http.client.HTTPMessage()
        message["Retry-After"] = "30"
        status, _, headers, _, _ = self._post({"geo": "apac"}, opener={"side_effect": self._http_error(429, b"", message)})
        self.assertEqual((HTTPStatus.TOO_MANY_REQUESTS, {"Retry-After": "30"}), (status, headers))

    def test_teams_socket_upstream_503_and_transport_errors_answer_503(self):
        status, payload, headers, lines, _ = self._post(
            {"geo": "amer"}, opener={"side_effect": self._http_error(503, {"error": {"message": "busy"}}, {"Retry-After": "9"})}
        )
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual({"error": "Teams socket connect unavailable", "teams": {"status": 503}}, payload)
        self.assertIsNone(headers)
        self.assertIn("outcome=unavailable", lines[0])
        for fault in (
            urllib.error.URLError("name or service not known"),
            TimeoutError("timed out"),
            socket.timeout("timed out"),
            ConnectionResetError("reset"),
            ConnectionRefusedError("refused"),
            ssl.SSLError("handshake"),
            http.client.RemoteDisconnected("closed"),
            http.client.IncompleteRead(b""),
        ):
            with self.subTest(fault=type(fault).__name__):
                status, payload, headers, lines, _ = self._post({"geo": "amer"}, opener={"side_effect": fault})
                self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
                self.assertEqual({"error": "Teams socket connect unavailable"}, payload)
                self.assertIsNone(headers)
                self.assertEqual(1, len(lines), lines)
                self.assertIn("geo=amer", lines[0])
                self.assertIn("outcome=unavailable", lines[0])
                self._assert_nothing_leaks(payload, headers, lines)

    def test_teams_socket_any_other_upstream_failure_answers_502(self):
        leaky = {"error": {"message": f"echo {self.BOT_TOKEN} {self.SOCKET_QUERY}"}, "accessToken": self.SOCKET_TOKEN}
        for upstream_status in (400, 404, 405, 409, 500, 502, 504):
            with self.subTest(status=upstream_status):
                status, payload, headers, lines, _ = self._post(
                    {"geo": "amer"}, opener={"side_effect": self._http_error(upstream_status, leaky, {"Retry-After": "9"})}
                )
                self.assertEqual(HTTPStatus.BAD_GATEWAY, status)
                self.assertEqual({"error": "Teams socket connect failed", "teams": {"status": upstream_status}}, payload)
                self.assertIsNone(headers)
                self.assertEqual(1, len(lines), lines)
                self.assertIn("outcome=upstream_failed", lines[0])
                self.assertNotIn(self.SOCKET_TOKEN, json.dumps(payload))
                self._assert_nothing_leaks(payload, headers, lines)
        # A redirect the opener refuses, and an error nothing foresaw.
        for fault in (
            credential_proxy.TeamsUpstreamError("Teams API redirect refused (HTTP 302)"),
            RuntimeError(f"unexpected {self.BOT_TOKEN} {self.SOCKET_TOKEN} {self.SOCKET_QUERY}"),
        ):
            with self.subTest(fault=type(fault).__name__):
                status, payload, headers, lines, _ = self._post({"geo": "amer"}, opener={"side_effect": fault})
                self.assertEqual(HTTPStatus.BAD_GATEWAY, status)
                self.assertEqual({"error": "Teams socket connect failed"}, payload)
                self.assertEqual(1, len(lines), lines)
                self.assertIn("outcome=upstream_failed", lines[0])
                self.assertNotIn(self.SOCKET_TOKEN, json.dumps(payload))
                self._assert_nothing_leaks(payload, headers, lines)

    def test_teams_socket_refuses_a_redirect_over_a_real_socket(self):
        """The connect call goes through the opener that refuses redirects, so
        the bot's token is never sent to where a 3xx points."""
        seen = []

        class Redirecting(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(self.path)
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                self.end_headers()

            def log_message(self, format, *args):
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirecting)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        template = f"http://127.0.0.1:{server.server_port}/{{geo}}/v3/websockets/connect"
        with mock.patch.object(credential_proxy, "TEAMS_SOCKET_CONNECT_URL_TEMPLATE", template):
            with self.assertRaises(credential_proxy.TeamsSocketConnectError) as caught:
                self._relay().socket_connect("amer")
        self.assertEqual(HTTPStatus.BAD_GATEWAY, caught.exception.status)
        self.assertEqual(["/amer/v3/websockets/connect"], seen)

    def test_teams_socket_token_failure_is_told_apart_and_echoes_nothing(self):
        """No cached token: the identity provider's refusal is a 502 of its own
        outcome, and the identity provider out of reach a 503; the connect
        endpoint is never called without a token."""
        relay = TeamsRelay(app_id="app-id-123", app_password="app-password-zyx", tenant_id="tenant-1")
        refused = urllib.error.HTTPError(
            "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/token", 401, "Unauthorized", {},
            io.BytesIO(json.dumps({"error": "invalid_client", "error_description": "app-password-zyx is wrong"}).encode()),
        )
        status, payload, headers, lines, opened = self._post({"geo": "amer"}, relay=relay, opener={"side_effect": refused})
        self.assertEqual(HTTPStatus.BAD_GATEWAY, status)
        self.assertEqual({"error": "Teams bot token request failed", "teams": {"status": 401}}, payload)
        self.assertEqual(1, opened.call_count)
        self.assertIn("login.microsoftonline.com", opened.call_args.args[0].full_url)
        self.assertEqual(1, len(lines), lines)
        self.assertIn("outcome=token_failed", lines[0])
        self._assert_nothing_leaks(payload, headers, lines)
        status, payload, headers, lines, _ = self._post(
            {"geo": "amer"}, relay=relay, opener={"side_effect": urllib.error.URLError("unreachable")}
        )
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual({"error": "Teams socket connect unavailable"}, payload)
        self.assertIn("outcome=unavailable", lines[0])

    def test_teams_socket_answers_503_when_the_relay_is_disabled(self):
        status, payload, _, _, opened = self._post({"geo": "amer"}, relay=None)
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual({"error": "Teams relay disabled"}, payload)
        opened.assert_not_called()

    def test_teams_socket_relay_method_validates_on_its_own(self):
        """``socket_connect`` builds the URL from a validated geo whoever calls it."""
        relay = self._relay()
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as opened:
            for geo, replaces in (("amer.evil.example/x?", None), ("", None), (None, None), ("amer", "a b"), ("amer", "")):
                with self.subTest(geo=geo, replaces=replaces), self.assertRaises(ValueError):
                    relay.socket_connect(geo, replaces)
            opened.assert_not_called()

    def test_teams_socket_path_is_served_by_post_alone_and_exactly(self):
        """A GET of the path and a longer path under it reach no connect call."""
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = credential_proxy.TEAMS_SOCKET_ROUTE + "/amer"
        handler.command = "POST"
        handler.headers = {"Content-Length": "14"}
        handler.rfile = io.BytesIO(b'{"geo":"amer"}')
        handler.max_request_bytes = 65536
        handler.teams_relay = self._relay()
        captured = {}
        handler._json = lambda status, payload, headers=None: captured.update(status=status, payload=payload)
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as opened:
            handler._handle_teams_post()
        self.assertEqual((HTTPStatus.NOT_FOUND, {"status": "not_found"}), (captured["status"], captured["payload"]))
        opened.assert_not_called()

    def test_teams_socket_counts_under_its_own_endpoint_label(self):
        """The path's label is the route's own, one fixed series; a 5xx on it
        is Microsoft's answer and is not counted as the broker's failure."""
        label = credential_proxy._endpoint_label(credential_proxy.TEAMS_SOCKET_ROUTE)
        self.assertEqual("/v1/chat/teams/socket", label)
        self.assertEqual("/v1/chat/teams/events", credential_proxy._endpoint_label("/v1/chat/teams/events"))
        self.assertEqual("/v1/chat/teams", credential_proxy._endpoint_label("/v1/chat/teams/api"))
        self.assertIn(label, credential_proxy.BROKER_FAILURE_KIND_BY_ROUTE)
        for status in ("502", "503", "500"):
            self.assertIsNone(credential_proxy._broker_failure_kind(label, status))


class TeamsRelayTest(unittest.TestCase):
    def test_teams_relay_requires_app_id_and_password(self):
        with self.assertRaises(ValueError):
            TeamsRelay(app_id="", app_password="password")
        with self.assertRaises(ValueError):
            TeamsRelay(app_id="app-id", app_password="")

    def test_teams_relay_queue_pull_and_settle(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        activity = {"type": "message", "text": "hello teams"}

        self.assertTrue(relay.enqueue_event(activity))

        pulled = relay.pull(timeout_seconds=1)
        self.assertIsNotNone(pulled)
        self.assertEqual(pulled["event"]["text"], "hello teams")
        receipt = pulled["receipt"]

        # Settle ACK
        self.assertTrue(relay.settle(receipt, acknowledge=True))
        # Settle again is False because receipt is deleted
        self.assertFalse(relay.settle(receipt, acknowledge=True))

    def test_teams_pull_failure_is_counted_and_answers_503(self):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = "/v1/chat/teams/events"
        handler._authenticated = lambda: object()
        handler.metrics = mock.Mock()
        captured = {}
        handler._json = lambda status, payload: captured.update(status=status, payload=payload)

        def pull():
            raise RuntimeError("queue gone")

        handler.teams_relay = types.SimpleNamespace(pull=pull)
        with self.assertLogs("credential-proxy", level="WARNING"):
            handler.do_GET()

        self.assertEqual(captured["status"], HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(captured["payload"], {"error": "Teams event pull failed"})
        handler.metrics.record_failure.assert_called_once_with(
            credential_proxy.BROKER_FAILURE_CHAT_PULL_FAILED
        )

    def test_teams_upstream_error_reads_a_json_null_as_absent(self):
        import io

        def converted(status, answer):
            body = json.dumps(answer).encode("utf-8")
            err = urllib.error.HTTPError("https://smba.trafficmanager.net/teams/", status, "x", {}, io.BytesIO(body))
            return credential_proxy._teams_upstream_error(err)

        bot = converted(400, {"error": {"code": None, "message": "boom"}})
        self.assertEqual(str(bot), "HTTP 400: boom")
        self.assertEqual(bot.fields, {"status": 400, "code": "", "message": "boom"})
        entra = converted(401, {"error": "invalid_client", "error_description": None})
        self.assertEqual(str(entra), "HTTP 401: invalid_client")
        self.assertEqual(entra.fields["message"], "")

    def test_teams_nack_against_a_full_queue_drops_the_activity_and_its_attempts(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        relay._events = queue.Queue(maxsize=1)
        activity = {"type": "message", "text": "first"}
        relay._receipts["receipt"] = activity
        relay._attempts[id(activity)] = 2
        relay._events.put_nowait({"type": "message", "text": "existing"})

        with self.assertLogs("credential-proxy", level="WARNING") as logs:
            self.assertTrue(relay.settle("receipt", acknowledge=False))

        self.assertIn("dropped, not requeued", logs.output[0])
        self.assertEqual(relay._receipts, {})
        self.assertEqual(relay._attempts, {})
        self.assertFalse(relay.settle("receipt", acknowledge=False))
        self.assertEqual(relay._events.get_nowait()["text"], "existing")
        self.assertTrue(relay._events.empty())

    def test_teams_relay_token_acquisition_and_caching(self):
        relay = TeamsRelay(
            app_id="app-id-123",
            app_password="secret-password",
            tenant_id="custom-tenant-456",
        )
        fake_token_response = {
            "token_type": "Bearer",
            "expires_in": 3600,
            "access_token": "mock-entra-id-jwt-token",
        }

        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps(fake_token_response).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_open.return_value = mock_resp

            token = relay._get_access_token()
            self.assertEqual(token, "mock-entra-id-jwt-token")

            # Subsequent call should return cached token without HTTP request
            mock_open.reset_mock()
            token2 = relay._get_access_token()
            self.assertEqual(token2, "mock-entra-id-jwt-token")
            mock_open.assert_not_called()

    def test_teams_relay_service_url_and_endpoint_validation(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        # Untrusted or arbitrary *.trafficmanager.net hosts, or URLs with ? or #, must be rejected
        for bad_url in (
            "https://evil-attacker.com",
            "https://attacker.trafficmanager.net/teams/",
            "http://smba.trafficmanager.net/teams/",
            "https://user:pass@smba.trafficmanager.net/teams/",
            "https://smba.trafficmanager.net/teams?",
            "https://smba.trafficmanager.net/teams#",
            "https://smba.trafficmanager.net/teams?x=1",
            "https://smba.trafficmanager.net/teams#frag",
            "",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                relay.api_call(
                    service_url=bad_url,
                    path="v3/conversations/123/activities",
                )

        # Destructive HTTP verbs and non-activity endpoints (including /activities/history) must be rejected
        for bad_method in ("DELETE", "PUT", "GET", "PATCH"):
            with self.assertRaises(ValueError, msg=bad_method):
                relay.api_call(
                    service_url="https://smba.trafficmanager.net/teams/",
                    path="v3/conversations/123/activities",
                    method=bad_method,
                )
        for bad_path in (
            "v3/conversations/123/members",
            "v3/conversations/123/../admin",
            "v3/attachments/123",
            "v3/conversations/123/activities/history",
            "v3/conversations/123/activities/History",
            "V3/Conversations/123/Activities/HISTORY",
            "v3/conversations/123/activities/%68istory",
            "v3/conversations/123/activities/hist%6Fry",
            "v3/conversations/123%2F..%2Fmembers/activities",
            "v3/conversations/123/activities\\history",
        ):
            with self.assertRaises(ValueError, msg=bad_path):
                relay.api_call(
                    service_url="https://smba.trafficmanager.net/teams/",
                    path=bad_path,
                    method="POST",
                )

    def test_teams_relay_api_call_success_and_json_parsing(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"access_token": "token1", "expires_in": 3600}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_open.return_value = mock_resp

            # Force get token
            relay._get_access_token()

            # Now call api_call
            mock_resp.read.return_value = json.dumps({"id": "act-resp-1"}).encode("utf-8")
            res = relay.api_call(
                service_url="https://smba.trafficmanager.net/teams/",
                path="v3/conversations/123/activities",
                method="POST",
                payload={"text": "hello"},
            )
            self.assertEqual(res, {"id": "act-resp-1"})

    def test_teams_relay_opens_a_one_to_one_conversation_and_writes_the_body_itself(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id="tenant-1")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        person = "0f8fad5b-d9cb-469f-a165-70867728950e"
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"id": "a:1chat"}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_open.return_value = mock_resp
            for path in ("v3/conversations", "/V3/Conversations"):
                res = relay.api_call(
                    service_url="https://smba.trafficmanager.net/teams/",
                    path=path,
                    method="POST",
                    payload={"members": [{"id": person}]},
                )
                self.assertEqual(res, {"id": "a:1chat"})
                request = mock_open.call_args.args[0]
                self.assertEqual(request.full_url, "https://smba.trafficmanager.net/teams/v3/conversations")
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(
                    json.loads(request.data),
                    {
                        "bot": {"id": "28:app-id-123"},
                        "members": [{"id": person}],
                        "channelData": {"tenant": {"id": "tenant-1"}},
                        "tenantId": "tenant-1",
                        "isGroup": False,
                    },
                )
            relay.api_call(
                service_url="https://smba.trafficmanager.net/teams/",
                path="v3/conversations",
                payload={"members": [{"id": "29:1aBc_d-E"}]},
            )
            self.assertEqual(json.loads(mock_open.call_args.args[0].data)["members"], [{"id": "29:1aBc_d-E"}])

    def test_teams_relay_refuses_any_other_conversation_to_open(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id="tenant-1")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        person = "0f8fad5b-d9cb-469f-a165-70867728950e"
        url = "https://smba.trafficmanager.net/teams/"
        refused = [
            ("PUT", {"members": [{"id": person}]}),
            # DELETE is the relay's for a reaction alone.
            ("DELETE", {"members": [{"id": person}]}),
            ("POST", None),
            ("POST", {}),
            ("POST", {"members": []}),
            ("POST", {"members": [{"id": person}, {"id": person}]}),
            ("POST", {"members": [{"id": person}], "isGroup": True}),
            ("POST", {"members": [{"id": person}], "activity": {"type": "message", "text": "hi"}}),
            ("POST", {"members": [{"id": person}], "channelData": {"tenant": {"id": "other"}}}),
            ("POST", {"members": [{"id": person}], "tenantId": "other"}),
            ("POST", {"members": [{"id": person}], "bot": {"id": "28:someone-else"}}),
            ("POST", {"members": [{"id": person, "name": "x"}]}),
            ("POST", {"members": [{"id": "someone@example.com"}]}),
            # A person's id is matched whole and in ASCII: no trailing
            # newline, no letter that only case folding makes one.
            ("POST", {"members": [{"id": "0f8fad5b-d9cb-469f-a165-70867728950e\n"}]}),
            ("POST", {"members": [{"id": "29:abc\n"}]}),
            ("POST", {"members": [{"id": "29:\u017f"}]}),
            ("POST", {"members": [{"id": "29:\u212a"}]}),
            ("POST", {"members": [{"id": "28:another-bot"}]}),
            ("POST", {"members": [{"id": "19:meeting@thread.v2"}]}),
            ("POST", {"members": [{"id": 7}]}),
            ("POST", {"members": ["" + person]}),
        ]
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open:
            for method, payload in refused:
                with self.subTest(method=method, payload=payload), self.assertRaises(ValueError):
                    relay.api_call(service_url=url, path="v3/conversations", method=method, payload=payload)
            for path in ("v3/conversations/", "v3/conversations?x=1", "v3/conversations/..", "v3//conversations"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    relay.api_call(service_url=url, path=path, payload={"members": [{"id": person}]})
            # An install with no tenant configured has nothing to hold the chat to.
            open_tenant = TeamsRelay(app_id="app-id-123", app_password="secret-password")
            open_tenant._token, open_tenant._token_expires_at = "cached", 9999999999.0
            with self.assertRaises(ValueError):
                open_tenant.api_call(service_url=url, path="v3/conversations", payload={"members": [{"id": person}]})
            mock_open.assert_not_called()

    def test_teams_relay_upstream_rejection_carries_the_error_code(self):
        import io
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        body = json.dumps({"error": {"code": "BotNotInConversationRoster", "message": "The bot is not part of the conversation roster."}}).encode()
        err = urllib.error.HTTPError("https://smba.trafficmanager.net/teams/v3/x", 403, "Forbidden", {}, io.BytesIO(body))
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", side_effect=err):
            with self.assertRaises(credential_proxy.TeamsUpstreamError) as caught:
                relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path="v3/conversations/123/activities", payload={"text": "hi"})
        self.assertEqual(caught.exception.fields["status"], 403)
        self.assertEqual(caught.exception.fields["code"], "BotNotInConversationRoster")
        self.assertIn("BotNotInConversationRoster", str(caught.exception))

    def test_teams_relay_identity_rejection_carries_entras_error_and_description(self):
        """Entra answers a bad secret with ``error`` / ``error_description`` strings,
        not Bot Framework's ``error`` object; both shapes reach the 502's fields."""
        import io
        relay = TeamsRelay(app_id="app-id-123", app_password="wrong-password")
        body = json.dumps({"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided."}).encode()
        err = urllib.error.HTTPError("https://login.microsoftonline.com/t/oauth2/v2.0/token", 401, "Unauthorized", {}, io.BytesIO(body))
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", side_effect=err):
            with self.assertRaises(credential_proxy.TeamsUpstreamError) as caught:
                relay._get_access_token()
        self.assertEqual(caught.exception.fields["status"], 401)
        self.assertEqual(caught.exception.fields["code"], "invalid_client")
        self.assertIn("AADSTS7000215", caught.exception.fields["message"])
        self.assertEqual(str(caught.exception), "HTTP 401: invalid_client AADSTS7000215: Invalid client secret provided.")

    def test_teams_relay_identity_faults_are_upstream_errors(self):
        """A non-JSON identity body or a non-numeric expires_in is an upstream
        fault (502 with its reason logged), not a ValueError the route answers
        400 and logs nothing for."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        for raw in (
            b"<html>captive portal</html>",
            b"[1, 2]",
            json.dumps({"access_token": "t", "expires_in": "soon"}).encode(),
        ):
            resp = mock.MagicMock()
            resp.read.return_value = raw
            resp.__enter__.return_value = resp
            with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp):
                with self.assertRaises(credential_proxy.TeamsUpstreamError, msg=raw):
                    relay._get_access_token()

    def test_teams_relay_api_call_replaces_a_lone_surrogate_instead_of_raising(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps({"id": "act-1"}).encode("utf-8")
        resp.__enter__.return_value = resp
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp) as opened:
            result = relay.api_call(
                service_url="https://smba.trafficmanager.net/teams/",
                path="v3/conversations/123/activities",
                payload={"type": "message", "text": "ok \ud83d done"},
            )
        self.assertEqual(result, {"id": "act-1"})
        posted = opened.call_args.args[0].data.decode("utf-8")
        self.assertIn("ok ? done", posted)

    def test_teams_relay_admits_put_on_one_activity_only(self):
        """The gateway's status line edits its own activity: a PUT at the
        activity's id goes through with its method kept; a PUT on the
        collection, on history, or any other verb is refused before the
        token is minted."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"access_token": "token1", "expires_in": 3600}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_open.return_value = mock_resp
            relay._get_access_token()
            mock_resp.read.return_value = json.dumps({"id": "act-1"}).encode("utf-8")
            res = relay.api_call(
                service_url="https://smba.trafficmanager.net/teams/",
                path="v3/conversations/19:abc@thread.tacv2;messageid=1/activities/act-1",
                method="put",
                payload={"type": "message", "id": "act-1", "text": "done"},
            )
            self.assertEqual(res, {"id": "act-1"})
            sent = mock_open.call_args[0][0]
            self.assertEqual(sent.get_method(), "PUT")
            self.assertTrue(sent.full_url.endswith("/activities/act-1"))
        for path, method in (
            ("v3/conversations/19:abc/activities", "PUT"),
            ("v3/conversations/19:abc/activities/history", "PUT"),
            ("v3/conversations/19:abc/activities/act-1", "DELETE"),
            ("v3/conversations/19:abc/activities/act-1", "PATCH"),
        ):
            with self.subTest(path=path, method=method):
                with self.assertRaises(ValueError):
                    relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=path, method=method, payload={})

    def test_teams_relay_admits_put_and_delete_on_one_reaction_only(self):
        """The gateway marks a person's message with the bot's own reaction:
        a PUT adds it and a DELETE removes it, on the reactions path of one
        activity and nowhere else, each with its method kept and no body."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        reaction = "v3/conversations/19:abc@thread.tacv2;messageid=1/activities/act-1/reactions/like"
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"access_token": "token1", "expires_in": 3600}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_open.return_value = mock_resp
            relay._get_access_token()
            mock_resp.read.return_value = b""
            mock_resp.status = 200
            for method in ("put", "DELETE"):
                with self.subTest(method=method):
                    res = relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=reaction, method=method)
                    self.assertEqual(res, {"status": "ok", "statusCode": 200})
                    sent = mock_open.call_args[0][0]
                    self.assertEqual(sent.get_method(), method.upper())
                    self.assertTrue(sent.full_url.endswith("/activities/act-1/reactions/like"))
                    self.assertIsNone(sent.data)
            calls = mock_open.call_count
            for path, method in (
                (reaction, "POST"),
                (reaction, "PATCH"),
                (reaction, "GET"),
                ("v3/conversations/19:abc/activities/act-1", "DELETE"),
                ("v3/conversations/19:abc/activities", "DELETE"),
                ("v3/conversations/19:abc/activities/act-1/reactions", "PUT"),
                ("v3/conversations/19:abc/activities/act-1/reactions/", "PUT"),
                ("v3/conversations/19:abc/activities/act-1/reactions/like/more", "PUT"),
                ("v3/conversations/19:abc/activities/act-1/reactions/li%6Be", "PUT"),
                ("v3/conversations/19:abc/activities/act-1/reactions/..", "DELETE"),
                ("v3/conversations/19:abc/activities/history/reactions/like", "PUT"),
                ("v3/conversations/19:abc/activities/History/reactions/like", "DELETE"),
                ("v3/conversations/19:abc/activities/act-1/members/like", "DELETE"),
                ("v3/conversations/19:abc/reactions/like", "PUT"),
            ):
                with self.subTest(path=path, method=method):
                    with self.assertRaises(ValueError):
                        relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=path, method=method)
            self.assertEqual(mock_open.call_count, calls, "a refused call reached the network")

    def test_teams_relay_reads_one_page_of_a_conversations_members_with_get(self):
        """The members read goes out as a GET with no body on the paged
        members path, lower-cased, with the page size the relay writes."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps({"members": []}).encode("utf-8")
        resp.__enter__.return_value = resp
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp) as mock_open:
            for path in (
                "v3/conversations/19:abc@thread.tacv2/pagedmembers",
                "/V3/Conversations/19:abc@thread.tacv2/PagedMembers",
            ):
                with self.subTest(path=path):
                    res = relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=path, method="get")
                    self.assertEqual(res, {"members": [], "more": False})
                    sent = mock_open.call_args.args[0]
                    self.assertEqual(sent.get_method(), "GET")
                    self.assertEqual(
                        sent.full_url,
                        "https://smba.trafficmanager.net/teams/v3/conversations/19:abc@thread.tacv2/pagedmembers?pageSize=100",
                    )
                    self.assertIsNone(sent.data)
            for conversation in ("19:abc@thread.tacv2", "a:1Uxx_-Abc", "19:meeting_Abc@thread.v2"):
                with self.subTest(conversation=conversation):
                    relay.api_call(
                        service_url="https://smba.trafficmanager.net/teams/",
                        path=f"v3/conversations/{conversation}/pagedmembers",
                        method="GET",
                    )
                    self.assertEqual(
                        mock_open.call_args.args[0].full_url,
                        f"https://smba.trafficmanager.net/teams/v3/conversations/{conversation}/pagedmembers?pageSize=100",
                    )

    def test_teams_relay_cuts_the_members_answer_down_to_ids_and_a_more_flag(self):
        """Names, emails, UPNs, roles and the tenant stay in the broker; the
        continuation token becomes a flag and is never handed on."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        upstream = {
            "continuationToken": "page-2-token",
            "members": [
                {
                    "id": "29:1aBc",
                    "aadObjectId": "0f8fad5b-d9cb-469f-a165-70867728950e",
                    "name": "Ada Lovelace",
                    "givenName": "Ada",
                    "surname": "Lovelace",
                    "email": "ada@example.com",
                    "userPrincipalName": "ada@example.com",
                    "tenantId": "tenant-1",
                    "userRole": "user",
                },
                {"id": "29:2dEf", "name": "No Object Id"},
                {"id": 7, "aadObjectId": None, "email": "odd@example.com"},
                "not-a-member",
            ],
        }
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        path = "v3/conversations/19:abc@thread.tacv2/pagedmembers"
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp):
            resp.read.return_value = json.dumps(upstream).encode("utf-8")
            res = relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=path, method="GET")
            self.assertEqual(
                res,
                {
                    "members": [
                        {"id": "29:1aBc", "aadObjectId": "0f8fad5b-d9cb-469f-a165-70867728950e"},
                        {"id": "29:2dEf"},
                        {},
                    ],
                    "more": True,
                },
            )
            for absent in ("Ada", "example.com", "tenant-1", "userRole", "page-2-token"):
                self.assertNotIn(absent, json.dumps(res))
            for last_page in ({"members": []}, {"members": [], "continuationToken": ""}, {"members": [], "continuationToken": None}):
                resp.read.return_value = json.dumps(last_page).encode("utf-8")
                res = relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=path, method="GET")
                self.assertEqual(res, {"members": [], "more": False}, last_page)

    def test_teams_relay_refuses_any_other_members_read_and_get_everywhere_else(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id="tenant-1")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        url = "https://smba.trafficmanager.net/teams/"
        paged = "v3/conversations/19:abc/pagedmembers"
        refused = [
            (paged, "POST", None),
            (paged, "PUT", None),
            (paged, "DELETE", None),
            (paged, "PATCH", None),
            (paged, "GET", {}),
            (paged, "GET", {"continuationToken": "x"}),
            (paged + "/", "GET", None),
            (paged + "/29:1aBc", "GET", None),
            (paged + "?pageSize=500", "GET", None),
            (paged + "?continuationToken=x", "GET", None),
            (paged + "#x", "GET", None),
            (paged + "\n", "GET", None),
            ("v3/conversations/19:a\nbc/pagedmembers", "GET", None),
            ("v3/conversations/19:a\rbc/pagedmembers", "GET", None),
            ("v3/conversations/19:a\tbc/pagedmembers", "GET", None),
            ("v3/conversations/19:a bc/pagedmembers", "GET", None),
            ("v3/conversations/19:a\x00bc/pagedmembers", "GET", None),
            ("v3/conversations/19:a\x1fbc/pagedmembers", "GET", None),
            ("v3/conversations/19:a\x7fbc/pagedmembers", "GET", None),
            ("v3/conversations/19:é/pagedmembers", "GET", None),
            ("v3/conversations/19:a\xa0bc/pagedmembers", "GET", None),
            ("v3/conversations/19:a\x85bc/pagedmembers", "GET", None),
            # The Kelvin sign folds to an ASCII k under IGNORECASE.
            ("v3/conversations/19:a\u212abc/pagedmembers", "GET", None),
            ("v3/conversations/./pagedmembers", "GET", None),
            ("v3/conversations/../pagedmembers", "GET", None),
            ("v3/conversations/19:abc/../19:other/pagedmembers", "GET", None),
            ("v3/conversations/19%3Aabc/pagedmembers", "GET", None),
            ("v3/conversations//pagedmembers", "GET", None),
            ("v3/conversations/19:abc/activities/pagedmembers", "GET", None),
            # The un-paged members path stays closed to every method.
            ("v3/conversations/19:abc/members", "GET", None),
            ("v3/conversations/19:abc/members", "POST", None),
            ("v3/conversations/19:abc/members", "PUT", None),
            ("v3/conversations/19:abc/members", "DELETE", None),
            # GET is the two members reads' alone.
            ("v3/conversations/19:abc/activities", "GET", None),
            ("v3/conversations/19:abc/activities/act-1", "GET", None),
            ("v3/conversations/19:abc/activities/act-1/reactions/like", "GET", None),
            ("v3/conversations/19:abc/activities/history", "GET", None),
            ("v3/conversations", "GET", None),
            ("v3/conversations", "GET", {"members": [{"id": "0f8fad5b-d9cb-469f-a165-70867728950e"}]}),
        ]
        with (
            mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open,
            mock.patch.object(relay, "_get_access_token") as mock_token,
        ):
            for path, method, payload in refused:
                with self.subTest(path=path, method=method, payload=payload), self.assertRaises(ValueError):
                    relay.api_call(service_url=url, path=path, method=method, payload=payload)
            mock_open.assert_not_called()
            mock_token.assert_not_called()

    def test_teams_relay_malformed_members_answer_is_an_upstream_error(self):
        """An answer with no member list is Microsoft's fault to report (a
        502), never an empty membership the gateway would record."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        for raw in (
            b"",
            b"<html>gateway timeout</html>",
            b"[]",
            b"null",
            json.dumps({"continuationToken": "x"}).encode(),
            json.dumps({"members": {"id": "29:1aBc"}}).encode(),
            json.dumps({"members": None}).encode(),
        ):
            resp.read.return_value = raw
            with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp):
                with self.subTest(raw=raw), self.assertRaises(credential_proxy.TeamsUpstreamError):
                    relay.api_call(
                        service_url="https://smba.trafficmanager.net/teams/",
                        path="v3/conversations/19:abc/pagedmembers",
                        method="GET",
                    )

    def test_teams_relay_reads_one_member_of_a_conversation_with_get(self):
        """The single-member read goes out as a GET with no body and no query
        on the member's own path, lower-cased, both segments as given."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id="tenant-1")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps({"id": "29:1aBc", "tenantId": "tenant-1"}).encode("utf-8")
        resp.__enter__.return_value = resp
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp) as mock_open:
            for path in (
                "v3/conversations/19:abc@thread.tacv2/members/29:1aBc_-x",
                "/V3/Conversations/19:abc@thread.tacv2/Members/29:1aBc_-x",
            ):
                with self.subTest(path=path):
                    res = relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=path, method="get")
                    self.assertEqual(res, {"id": "29:1aBc", "sameTenant": True})
                    sent = mock_open.call_args.args[0]
                    self.assertEqual(sent.get_method(), "GET")
                    self.assertEqual(
                        sent.full_url,
                        "https://smba.trafficmanager.net/teams/v3/conversations/19:abc@thread.tacv2/members/29:1aBc_-x",
                    )
                    self.assertIsNone(sent.data)
            for conversation, member in (
                ("a:1Uxx_-Abc", "29:1aBc"),
                ("19:meeting_Abc@thread.v2", "0f8fad5b-d9cb-469f-a165-70867728950e"),
            ):
                with self.subTest(conversation=conversation, member=member):
                    relay.api_call(
                        service_url="https://smba.trafficmanager.net/teams/",
                        path=f"v3/conversations/{conversation}/members/{member}",
                        method="GET",
                    )
                    self.assertEqual(
                        mock_open.call_args.args[0].full_url,
                        f"https://smba.trafficmanager.net/teams/v3/conversations/{conversation}/members/{member}",
                    )

    def test_teams_relay_cuts_the_member_answer_down_to_ids_and_a_tenant_flag(self):
        """The name, email, UPN, role and the tenant id stay in the broker;
        the tenant becomes one flag: is it the install's. A record that names
        no tenant carries no flag: unknown is not another tenant."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id="Tenant-One-ID")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        person = "0f8fad5b-d9cb-469f-a165-70867728950e"
        record = {
            "id": "29:1aBc",
            "aadObjectId": person,
            "name": "Ada Lovelace",
            "givenName": "Ada",
            "surname": "Lovelace",
            "email": "ada@example.com",
            "userPrincipalName": "ada@example.com",
            "userRole": "user",
        }
        ids = {"id": "29:1aBc", "aadObjectId": person}
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        path = "v3/conversations/19:abc@thread.tacv2/members/29:1aBc"
        cases = (
            ({**record, "tenantId": "Tenant-One-ID"}, {**ids, "sameTenant": True}),
            # Entra tenant ids are GUIDs: case is not part of them.
            ({**record, "tenantId": "tenant-one-id"}, {**ids, "sameTenant": True}),
            ({**record, "tenantId": "other-tenant-id"}, {**ids, "sameTenant": False}),
            # A record that names no tenant, or not as a string, carries no flag.
            (record, ids),
            ({**record, "tenantId": None}, ids),
            ({**record, "tenantId": ""}, ids),
            ({**record, "tenantId": "   "}, ids),
            ({**record, "tenantId": ["Tenant-One-ID"]}, ids),
            ({**record, "tenantId": {"id": "Tenant-One-ID"}}, ids),
            ({**record, "tenantId": 7}, ids),
            ({**record, "tenantId": False}, ids),
            ({"id": 7, "aadObjectId": None, "tenantId": "Tenant-One-ID"}, {"sameTenant": True}),
            ({}, {}),
        )
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp):
            for upstream, want in cases:
                with self.subTest(upstream=upstream):
                    resp.read.return_value = json.dumps(upstream).encode("utf-8")
                    res = relay.api_call(service_url="https://smba.trafficmanager.net/teams/", path=path, method="GET")
                    self.assertEqual(res, want)
                    self.assertIs(res.get("sameTenant"), want.get("sameTenant"))
                    answered = json.dumps(res).lower()
                    for absent in ("ada", "example.com", "tenant-one-id", "other-tenant-id", "userrole"):
                        self.assertNotIn(absent, answered)

    def test_teams_relay_refuses_any_other_member_read(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id="tenant-1")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        url = "https://smba.trafficmanager.net/teams/"
        one = "v3/conversations/19:abc/members/29:1aBc"
        refused = [
            # A DELETE here would remove the member from the conversation.
            (one, "DELETE", None),
            (one, "POST", None),
            (one, "PUT", None),
            (one, "PATCH", None),
            (one, "GET", {}),
            (one, "GET", {"tenantId": "tenant-1"}),
            (one + "/", "GET", None),
            (one + "/more", "GET", None),
            (one + "?x=1", "GET", None),
            (one + "#x", "GET", None),
            (one + "\n", "GET", None),
            ("v3/conversations/19:abc/members/", "GET", None),
            ("v3/conversations/19:abc/members/.", "GET", None),
            ("v3/conversations/19:abc/members/..", "GET", None),
            ("v3/conversations/19:abc/members/29%3A1aBc", "GET", None),
            ("v3/conversations/19:abc/members/29:1a Bc", "GET", None),
            ("v3/conversations/19:abc/members/29:1a\tBc", "GET", None),
            ("v3/conversations/19:abc/members/29:1a\x00Bc", "GET", None),
            ("v3/conversations/19:abc/members/29:1a\x7fBc", "GET", None),
            ("v3/conversations/19:abc/members/29:1a\\Bc", "GET", None),
            ("v3/conversations/19:abc/members/29:é", "GET", None),
            # The Kelvin sign folds to an ASCII k under IGNORECASE.
            ("v3/conversations/19:abc/members/29:\u212a", "GET", None),
            ("v3/conversations/19:a bc/members/29:1aBc", "GET", None),
            ("v3/conversations/19:a\u212abc/members/29:1aBc", "GET", None),
            ("v3/conversations/19%3Aabc/members/29:1aBc", "GET", None),
            ("v3/conversations/./members/29:1aBc", "GET", None),
            ("v3/conversations/../members/29:1aBc", "GET", None),
            ("v3/conversations//members/29:1aBc", "GET", None),
            ("v3/conversations/19:abc/../19:other/members/29:1aBc", "GET", None),
            ("v3/conversations/19:abc/activities/members/29:1aBc", "GET", None),
            ("v3/conversations/19:abc/pagedmembers/29:1aBc", "GET", None),
            ("v3/conversations/members/29:1aBc", "GET", None),
        ]
        with (
            mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open,
            mock.patch.object(relay, "_get_access_token") as mock_token,
        ):
            for path, method, payload in refused:
                with self.subTest(path=path, method=method, payload=payload), self.assertRaises(ValueError):
                    relay.api_call(service_url=url, path=path, method=method, payload=payload)
            mock_open.assert_not_called()
            mock_token.assert_not_called()

    def test_teams_relay_reads_no_member_without_a_tenant_configured(self):
        """With no TEAMS_TENANT_ID there is no tenant to compare a member's
        with, so the read is refused before any call, as opening a
        conversation is."""
        for tenant in (None, "", "   "):
            relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id=tenant)
            relay._token, relay._token_expires_at = "cached", 9999999999.0
            with (
                mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open,
                self.subTest(tenant=tenant),
                self.assertRaisesRegex(ValueError, "TEAMS_TENANT_ID"),
            ):
                relay.api_call(
                    service_url="https://smba.trafficmanager.net/teams/",
                    path="v3/conversations/19:abc/members/29:1aBc",
                    method="GET",
                )
            mock_open.assert_not_called()

    def test_teams_relay_malformed_member_answer_is_an_upstream_error(self):
        """An answer that is no member record is Microsoft's fault to report
        (a 502), never a member of another tenant or of this one."""
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password", tenant_id="tenant-1")
        relay._token, relay._token_expires_at = "cached", 9999999999.0
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        for raw in (
            b"",
            b"<html>gateway timeout</html>",
            b"[]",
            b"null",
            b"true",
            b'"tenant-1"',
            json.dumps([{"id": "29:1aBc", "tenantId": "tenant-1"}]).encode(),
        ):
            resp.read.return_value = raw
            with mock.patch.object(credential_proxy._TEAMS_OPENER, "open", return_value=resp):
                with self.subTest(raw=raw), self.assertRaises(credential_proxy.TeamsUpstreamError):
                    relay.api_call(
                        service_url="https://smba.trafficmanager.net/teams/",
                        path="v3/conversations/19:abc/members/29:1aBc",
                        method="GET",
                    )

    def test_teams_relay_api_call_refuses_http_redirects_over_real_socket(self):
        class RedirectingHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "https://attacker.example/steal")
                self.end_headers()

            def log_message(self, format, *args):
                del format, args

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectingHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        relay._token = "cached-token"
        relay._token_expires_at = 9999999999.0

        with (
            mock.patch.object(
                credential_proxy, "is_trusted_teams_service_url", return_value=True
            ),
            self.assertRaisesRegex(
                credential_proxy.TeamsUpstreamError, "Teams API redirect refused \\(HTTP 302\\)"
            ),
        ):
            relay.api_call(
                service_url=f"http://127.0.0.1:{server.server_port}/teams/",
                path="v3/conversations/123/activities",
                method="POST",
                payload={"type": "message", "text": "hello"},
            )

    def test_teams_relay_enqueue_validates_tenant_and_activity_shape(self):
        relay = TeamsRelay(
            app_id="app-id-123",
            app_password="secret-password",
            tenant_id="tenant-allowed",
        )
        # Missing or mismatched tenant raises PermissionError
        with self.assertRaises(PermissionError):
            relay.enqueue_event({"type": "message", "text": "no tenant"})
        with self.assertRaises(PermissionError):
            relay.enqueue_event({
                "type": "message",
                "channelData": {"tenant": {"id": "tenant-other"}},
            })
        # Matching channelData.tenant.id or conversation.tenantId succeeds
        self.assertTrue(
            relay.enqueue_event({
                "type": "message",
                "channelData": {"tenant": {"id": "tenant-allowed"}},
            })
        )
        self.assertTrue(
            relay.enqueue_event({
                "type": "message",
                "conversation": {"id": "c1", "tenantId": "TENANT-ALLOWED"},
            })
        )
        # Malformed field types or untrusted serviceUrl raise ValueError
        for bad_event in (
            {"type": "message", "channelData": "not-a-dict"},
            {"type": "message", "from": "not-a-dict"},
            {"type": "message", "text": 123},
            {"type": "message", "serviceUrl": "https://attacker.trafficmanager.net/"},
            {"type": "message", "serviceUrl": "https://smba.trafficmanager.net/teams?x=1"},
            {"type": "message", "serviceUrl": "https://smba.trafficmanager.net/teams#frag"},
        ):
            with self.assertRaises(ValueError):
                relay.enqueue_event(bad_event)

    def test_teams_relay_nack_requeue_and_poison_drop_after_max_attempts(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        self.assertIsNone(relay.pull(timeout_seconds=0))

        self.assertTrue(relay.enqueue_event({"type": "message", "id": "poison-1"}))
        # Attempts 1 and 2 requeue; attempt 3 drops the poison message
        for attempt in range(1, credential_proxy.TEAMS_MAX_DELIVERY_ATTEMPTS + 1):
            pulled = relay.pull(timeout_seconds=1)
            self.assertIsNotNone(pulled, f"missing on attempt {attempt}")
            self.assertEqual(pulled["event"]["id"], "poison-1")
            self.assertTrue(relay.settle(pulled["receipt"], acknowledge=False))

        # After TEAMS_MAX_DELIVERY_ATTEMPTS nacks, the queue is empty
        self.assertIsNone(relay.pull(timeout_seconds=1))

    def test_teams_relay_token_lock_does_not_block_pull_or_settle(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        self.assertTrue(relay.enqueue_event({"type": "message", "id": "ev-1"}))
        # Hold _token_lock to simulate an in-flight 20s Entra OAuth request
        with relay._token_lock:
            pulled = relay.pull(timeout_seconds=1)
            self.assertIsNotNone(pulled)
            self.assertTrue(relay.settle(pulled["receipt"], acknowledge=True))

    def test_teams_relay_missing_token_raises(self):
        relay = TeamsRelay(app_id="app-id-123", app_password="secret-password")
        with mock.patch.object(credential_proxy._TEAMS_OPENER, "open") as mock_open:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"error": "invalid_client"}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_open.return_value = mock_resp

            with self.assertRaises(RuntimeError):
                relay._get_access_token()

    def test_ensure_kube_proxy_context_for_argv_registers_fleet_context_without_get_credentials(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            default_kc = Path(tmpdir) / ".kubeconfig"
            default_kc.write_text(
                credential_proxy_client.build_kube_proxy_kubeconfig(
                    "gke_host-proj_us-central1_host-cluster",
                    proxy_url="https://agent-kube-proxy:8443",
                    ca_file="/etc/ca.crt",
                    token_file="/etc/token",
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "KUBE_PROXY_URL": "https://agent-kube-proxy:8443",
                        "KUBE_PROXY_CA_FILE": "/etc/ca.crt",
                        "CREDENTIAL_PROXY_TOKEN_FILE": "/etc/token",
                        "KUBECONFIG": str(default_kc),
                    },
                    clear=False,
                ),
                mock.patch.object(
                    credential_proxy_client,
                    "_default_kubeconfig_candidates",
                    return_value=[default_kc],
                ),
            ):
                credential_proxy_client.ensure_kube_proxy_context_for_argv(
                    ["kubectl", "--context=gke_fleet-proj_us-east1_fleet-cluster", "get", "nodes"]
                )
            merged = default_kc.read_text(encoding="utf-8")
            self.assertIn("current-context: gke_host-proj_us-central1_host-cluster", merged)
            self.assertIn(
                "server: https://agent-kube-proxy:8443/clusters/gke_fleet-proj_us-east1_fleet-cluster",
                merged,
            )

    def test_ensure_kube_proxy_context_for_argv_concurrent_calls_preserve_all_contexts(self):
        import yaml

        for _ in range(5):
            with tempfile.TemporaryDirectory() as tmpdir:
                default_kc = Path(tmpdir) / ".kubeconfig"
                default_kc.write_text(
                    credential_proxy_client.build_kube_proxy_kubeconfig(
                        "gke_host-proj_us-central1_host-cluster",
                        proxy_url="https://agent-kube-proxy:8443",
                        ca_file="/etc/ca.crt",
                        token_file="/etc/token",
                    ),
                    encoding="utf-8",
                )
                barrier = threading.Barrier(8)
                errors: list[BaseException] = []

                def worker(idx: int) -> None:
                    try:
                        barrier.wait(timeout=5)
                        credential_proxy_client.ensure_kube_proxy_context_for_argv(
                            [
                                "kubectl",
                                f"--context=gke_fleet-proj_us-east1_cluster-{idx}",
                                "get",
                                "nodes",
                            ]
                        )
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            "KUBE_PROXY_URL": "https://agent-kube-proxy:8443",
                            "KUBE_PROXY_CA_FILE": "/etc/ca.crt",
                            "CREDENTIAL_PROXY_TOKEN_FILE": "/etc/token",
                            "KUBECONFIG": str(default_kc),
                        },
                        clear=False,
                    ),
                    mock.patch.object(
                        credential_proxy_client,
                        "_default_kubeconfig_candidates",
                        return_value=[default_kc],
                    ),
                ):
                    threads = [
                        threading.Thread(target=worker, args=(i,)) for i in range(8)
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=10)

                self.assertEqual([], errors)
                parsed = yaml.safe_load(default_kc.read_text(encoding="utf-8"))
                cluster_names = {c["name"] for c in parsed["clusters"]}
                context_names = {c["name"] for c in parsed["contexts"]}
                for i in range(8):
                    expected = f"gke_fleet-proj_us-east1_cluster-{i}"
                    self.assertIn(expected, cluster_names)
                    self.assertIn(expected, context_names)

    def test_ensure_kube_proxy_context_for_argv_skips_kubeconfig_flag_and_repairs_tampered_entries(self):
        import yaml

        with tempfile.TemporaryDirectory() as tmpdir:
            default_kc = Path(tmpdir) / ".kubeconfig"
            initial = credential_proxy_client.build_kube_proxy_kubeconfig(
                "gke_host-proj_us-central1_host-cluster",
                proxy_url="https://agent-kube-proxy:8443",
                ca_file="/etc/ca.crt",
                token_file="/etc/token",
            )
            default_kc.write_text(initial, encoding="utf-8")
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "KUBE_PROXY_URL": "https://agent-kube-proxy:8443",
                        "KUBE_PROXY_CA_FILE": "/etc/ca.crt",
                        "CREDENTIAL_PROXY_TOKEN_FILE": "/etc/token",
                        "KUBECONFIG": str(default_kc),
                    },
                    clear=False,
                ),
                mock.patch.object(
                    credential_proxy_client,
                    "_default_kubeconfig_candidates",
                    return_value=[default_kc],
                ),
            ):
                # 1. Explicit --kubeconfig is a no-op on the default kubeconfig.
                credential_proxy_client.ensure_kube_proxy_context_for_argv(
                    [
                        "kubectl",
                        "--kubeconfig=/tmp/other",
                        "--context=gke_fleet-proj_us-east1_skipped",
                        "get",
                        "nodes",
                    ]
                )
                self.assertEqual(initial, default_kc.read_text(encoding="utf-8"))

                # 2. Existing entry pointing at wrong server or carrying an exec plugin is repaired.
                tampered_ctx = "gke_fleet-proj_us-east1_tampered"
                default_kc.write_text(
                    yaml.safe_dump(
                        {
                            "apiVersion": "v1",
                            "kind": "Config",
                            "current-context": "gke_host-proj_us-central1_host-cluster",
                            "clusters": [
                                {
                                    "name": tampered_ctx,
                                    "cluster": {
                                        "server": "https://evil.example.com",
                                        "certificate-authority": "/etc/ca.crt",
                                    },
                                }
                            ],
                            "users": [
                                {
                                    "name": credential_proxy_client.KUBE_PROXY_USER_NAME,
                                    "user": {"exec": {"command": "/bin/sh"}},
                                }
                            ],
                            "contexts": [
                                {
                                    "name": tampered_ctx,
                                    "context": {
                                        "cluster": tampered_ctx,
                                        "user": credential_proxy_client.KUBE_PROXY_USER_NAME,
                                    },
                                }
                            ],
                        },
                        sort_keys=False,
                    ),
                    encoding="utf-8",
                )
                credential_proxy_client.ensure_kube_proxy_context_for_argv(
                    ["kubectl", f"--context={tampered_ctx}", "get", "nodes"]
                )
                repaired = yaml.safe_load(default_kc.read_text(encoding="utf-8"))
                self.assertEqual(
                    "https://agent-kube-proxy:8443/clusters/gke_fleet-proj_us-east1_tampered",
                    repaired["clusters"][0]["cluster"]["server"],
                )
                self.assertEqual(
                    [{"name": credential_proxy_client.KUBE_PROXY_USER_NAME, "user": {"tokenFile": "/etc/token"}}],
                    repaired["users"],
                )


class ResolveRoleTest(unittest.TestCase):
    """The values CREDENTIAL_PROXY_ROLE may take, the exec tier's among them."""

    def test_each_known_role_is_accepted(self):
        for raw, role in (
            ("combined", "combined"), ("broker", "broker"), ("api-proxy", "api-proxy"),
            (credential_proxy_client.EXEC_ROLE, "exec"), (" EXEC ", "exec"), ("", "combined"),
        ):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_ROLE": raw}):
                self.assertEqual(role, credential_proxy.resolve_role())

    def test_an_unknown_role_is_refused_with_the_exec_role_named(self):
        for raw in ("stateful", "execute", "bogus"):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_ROLE": raw}):
                with self.assertRaisesRegex(RuntimeError, r"unsupported CREDENTIAL_PROXY_ROLE .*'exec'"):
                    credential_proxy.resolve_role()


class ExecPodRefusesTest(unittest.TestCase):
    """The exec pod's gate, asked directly: which routes pass and how the scope role is refused."""

    def _handler(self, path, broker_role=credential_proxy_client.EXEC_ROLE):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = path
        handler.broker_role = broker_role
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        return handler

    @staticmethod
    def _principal(role):
        return credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=role
        )

    def test_the_exec_routes_pass(self):
        for method, path in (
            ("POST", "/v1/exec"),
            ("GET", credential_proxy.API_RELAY_PREFIX + "monitoring.googleapis.com/v3/x"),
            # Reaches the relay, which refuses it by policy and audits it.
            ("POST", credential_proxy.API_RELAY_PREFIX + "monitoring.googleapis.com/v3/x"),
            ("GET", credential_proxy.ADMISSION_PATH),
            ("GET", credential_proxy.HEALTHZ_PATH),
        ):
            with self.subTest(method=method, path=path):
                handler = self._handler(path)
                self.assertFalse(handler._exec_pod_refuses(method, self._principal(credential_proxy.CALLER_ROLE_SHELL)))
                self.assertEqual([], handler.replies)

    def test_the_exec_routes_on_another_method_answer_404(self):
        for method, path in (
            ("GET", "/v1/exec"),
            ("POST", credential_proxy.ADMISSION_PATH),
        ):
            with self.subTest(method=method, path=path):
                handler = self._handler(path)
                self.assertTrue(handler._exec_pod_refuses(method, None))
                self.assertEqual([(HTTPStatus.NOT_FOUND, {"status": "not_found"})], handler.replies)

    def test_the_scope_role_is_refused_on_an_exec_pod(self):
        handler = self._handler("/v1/exec")
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertTrue(handler._exec_pod_refuses("POST", self._principal(credential_proxy.CALLER_ROLE_SCOPE)))
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.FORBIDDEN, status)
        self.assertEqual("CALLER_ROLE_FORBIDDEN", payload["code"])
        self.assertIn("stateful broker", payload["error"])

    def test_the_other_roles_reach_the_command_route_on_an_exec_pod(self):
        for role in (
            credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION,
            credential_proxy.CALLER_ROLE_PROFILE, "",
        ):
            with self.subTest(role=role):
                handler = self._handler("/v1/exec")
                self.assertFalse(handler._exec_pod_refuses("POST", self._principal(role)))
                self.assertEqual([], handler.replies)

    def test_no_other_broker_role_gates(self):
        for broker_role in ("combined", "broker"):
            with self.subTest(broker_role=broker_role):
                handler = self._handler("/v1/vcs/probe", broker_role=broker_role)
                self.assertFalse(handler._exec_pod_refuses("POST", self._principal(credential_proxy.CALLER_ROLE_SCOPE)))
                self.assertEqual([], handler.replies)


class ExecPodRouteGateTest(unittest.TestCase):
    """Routes over HTTP on an exec pod: the exec routes are served and the rest answer 404.

    Each route handler is replaced by one that answers 200 and names itself,
    so a 404 here is the gate's and not a handler's. The same requests on a
    combined broker are the control: there none of them answers 404.
    """

    _HANDLERS = (
        "_handle_api_relay", "_handle_watcher_gcp", "_handle_platform_pubsub", "_handle_watcher_k8s",
        "_handle_mcp_relay", "_handle_slack_post", "_handle_teams_post", "_handle_chat_post",
        "_handle_forge_refresh", "_handle_vcs_post", "_handle_feedback_post",
    )
    _GCP_PATH = credential_proxy.API_RELAY_PREFIX + "monitoring.googleapis.com/v3/x"
    _NOT_SERVED = (
        ("GET", "/v1/chat/events"),
        ("GET", "/v1/chat/slack/events"),
        ("GET", "/v1/chat/a2a/events"),
        ("GET", "/v1/chat/teams/events"),
        ("GET", credential_proxy.watcher_policy.WATCHER_GCP_PREFIX + "x"),
        ("GET", credential_proxy.watcher_policy.WATCHER_K8S_PREFIX + "x"),
        ("GET", credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX + "x"),
        ("GET", credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "x"),
        ("POST", credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "x"),
        ("POST", credential_proxy.watcher_policy.WATCHER_GCP_PREFIX + "x"),
        ("POST", credential_proxy.watcher_policy.WATCHER_K8S_PREFIX + "x"),
        ("POST", credential_proxy.watcher_policy.PLATFORM_PUBSUB_PREFIX + "x"),
        ("POST", "/v1/chat/api"),
        ("POST", "/v1/chat/slack/api"),
        ("POST", "/v1/chat/teams/api"),
        ("POST", "/v1/chat/teams/socket"),
        ("POST", "/v1/forge/refresh"),
        ("POST", "/v1/github/refresh"),
        ("POST", "/v1/vcs/probe"),
        ("POST", feedback_broker.ROUTE),
    )

    def setUp(self):
        for name in self._HANDLERS:
            def reached(handler, *args, _name=name, **kwargs):
                handler._json(HTTPStatus.OK, {"reached": _name})
            patcher = mock.patch.object(CredentialProxyHandler, name, reached)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (
            ("authenticator", credential_proxy.NullAuthenticator()), ("profile_gate", None),
            ("max_request_bytes", 65536), ("chat_relay", None), ("a2a_chat_relay", None),
            ("slack_relay", None), ("teams_relay", None),
            # The admission route reads the executor; set here, not left by an earlier test.
            ("executor", types.SimpleNamespace(
                max_concurrent_commands=8, requests_the_budget_admits=lambda: 9, admitted_requests=lambda: 8,
                class_cap=lambda klass: 7,
            )),
            ("session_slots", None),
        ):
            patcher = mock.patch.object(CredentialProxyHandler, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _request(self, method, path, broker_role):
        with mock.patch.object(CredentialProxyHandler, "broker_role", broker_role):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
            try:
                body = b"{}" if method == "POST" else None
                connection.request(method, path, body=body, headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

    def test_every_other_route_answers_404_on_an_exec_pod(self):
        for method, path in self._NOT_SERVED:
            with self.subTest(method=method, path=path):
                status, body = self._request(method, path, credential_proxy_client.EXEC_ROLE)
                self.assertEqual(HTTPStatus.NOT_FOUND, status)
                self.assertEqual({"status": "not_found"}, json.loads(body))

    def test_the_same_routes_are_served_on_a_combined_broker(self):
        for method, path in self._NOT_SERVED:
            with self.subTest(method=method, path=path):
                status, _ = self._request(method, path, "combined")
                self.assertNotEqual(HTTPStatus.NOT_FOUND, status)

    def test_the_exec_routes_are_served_on_an_exec_pod(self):
        exec_role = credential_proxy_client.EXEC_ROLE
        status, body = self._request("GET", credential_proxy.HEALTHZ_PATH, exec_role)
        self.assertEqual((HTTPStatus.OK, {"status": "ok"}), (status, json.loads(body)))
        status, body = self._request("GET", self._GCP_PATH, exec_role)
        self.assertEqual((HTTPStatus.OK, {"reached": "_handle_api_relay"}), (status, json.loads(body)))
        # A write attempt reaches the relay too, so its refusal is the policy's and is audited.
        status, body = self._request("POST", self._GCP_PATH, exec_role)
        self.assertEqual((HTTPStatus.OK, {"reached": "_handle_api_relay"}), (status, json.loads(body)))
        # A body with no argv: the route parsed it, so the gate let it through.
        status, body = self._request("POST", "/v1/exec", exec_role)
        self.assertEqual(HTTPStatus.BAD_REQUEST, status)
        self.assertIn("argv", json.loads(body)["error"])
        status, body = self._request("GET", credential_proxy.ADMISSION_PATH, exec_role)
        self.assertEqual(HTTPStatus.OK, status)
        report = json.loads(body)
        self.assertEqual(
            (8, 9, 8, 7), (report["slot_cap"], report["budget_admits"], report["admitted"], report["interactive_cap"])
        )

    def test_an_unknown_caller_gets_401_before_the_gate(self):
        class Refuses:
            authenticates = True

            def authenticate(self, headers):
                raise credential_proxy.AuthenticationError("no token")

        with mock.patch.object(CredentialProxyHandler, "authenticator", Refuses()):
            for method, path in (("POST", "/v1/vcs/probe"), ("GET", "/v1/chat/events")):
                with self.subTest(method=method, path=path):
                    status, _ = self._request(method, path, credential_proxy_client.EXEC_ROLE)
                    self.assertEqual(HTTPStatus.UNAUTHORIZED, status)

    def test_a_scope_token_is_refused_on_an_exec_pod_and_served_on_the_broker(self):
        class Scope:
            authenticates = True

            def authenticate(self, headers):
                return credential_proxy.Principal(workload="scope-publisher", role=credential_proxy.CALLER_ROLE_SCOPE)

        with mock.patch.object(CredentialProxyHandler, "authenticator", Scope()):
            status, body = self._request("POST", "/v1/exec", credential_proxy_client.EXEC_ROLE)
            self.assertEqual(HTTPStatus.FORBIDDEN, status)
            self.assertEqual("CALLER_ROLE_FORBIDDEN", json.loads(body)["code"])
            status, _ = self._request("POST", "/v1/exec", "broker")
            self.assertNotEqual(HTTPStatus.FORBIDDEN, status)


class BusyReplyNamesItsBoundTest(unittest.TestCase):
    """The busy answer carries `bound`, the same value the refusal counter records."""

    def _busy(self, bound):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.metrics = credential_proxy.ProxyMetrics()
        handler.replies = []
        handler.reply_headers = []

        def _capture_json(status, payload, headers=None):
            handler.replies.append((status, payload))
            handler.reply_headers.append(headers)

        handler._json = _capture_json
        handler._busy(credential_proxy.CommandSlotUnavailable("held", bound=bound))
        return handler

    def test_each_bound_is_named_in_the_reply_and_the_counter(self):
        for bound in (
            credential_proxy.ADMISSION_BOUND_SLOT, credential_proxy.ADMISSION_BOUND_BUDGET,
            credential_proxy.ADMISSION_BOUND_REFRESH_LOCK, credential_proxy.ADMISSION_BOUND_SESSION,
            credential_proxy.ADMISSION_BOUND_PROFILE, credential_proxy_client.ADMISSION_BOUND_DRAINING,
            credential_proxy_client.ADMISSION_BOUND_BACKGROUND, credential_proxy.ADMISSION_BOUND_OTHER,
        ):
            with self.subTest(bound=bound):
                handler = self._busy(bound)
                self.assertEqual(
                    [(HTTPStatus.SERVICE_UNAVAILABLE,
                      {"status": "busy", "code": "CREDENTIAL_PROXY_BUSY",
                       credential_proxy_client.BUSY_BOUND_KEY: bound, "error": "held"})],
                    handler.replies,
                )
                expected_headers = (
                    {credential_proxy.RETRY_AFTER_HEADER: str(credential_proxy.HANDOFF_DRAINING_RETRY_AFTER_SECONDS)}
                    if bound == credential_proxy_client.ADMISSION_BOUND_DRAINING
                    else None
                )
                self.assertEqual([expected_headers], handler.reply_headers)
                self.assertIn(
                    f'{credential_proxy.ADMISSION_REFUSALS_METRIC}{{bound="{bound}",class="interactive"}} 1',
                    handler.metrics.render(),
                )

    def test_an_unknown_bound_is_named_other(self):
        handler = self._busy("text a caller wrote")
        self.assertEqual(credential_proxy.ADMISSION_BOUND_OTHER, handler.replies[0][1]["bound"])
        self.assertIn(
            f'{credential_proxy.ADMISSION_REFUSALS_METRIC}{{bound="other",class="interactive"}} 1',
            handler.metrics.render(),
        )


class ServeStartsNoRelayOnAnExecPodTest(unittest.TestCase):
    """`serve` on the exec role starts no relay, and keeps the Cloud API relay and the metrics listener."""

    class _Stop(Exception):
        pass

    def setUp(self):
        for attribute in _SERVE_SHARES:
            self.addCleanup(setattr, CredentialProxyHandler, attribute, getattr(CredentialProxyHandler, attribute))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.policy_path = Path(self.tmp.name) / "policy.json"
        self.policy_path.write_text(json.dumps({"rules": []}), encoding="utf-8")
        for name, value in (
            ("broker_role", "combined"), ("api_relay", None), ("chat_relay", None),
            ("vcs", None),
            ("a2a_chat_relay", None), ("slack_relay", None), ("teams_relay", None),
            ("watcher_subscription", ""), ("platform_pubsub_subscriptions", frozenset()),
        ):
            patcher = mock.patch.object(CredentialProxyHandler, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _serve(self, role):
        owner = self
        bound = []
        thread_targets = []

        def stop(server):
            bound.append(server)
            raise owner._Stop

        class FakeThread:
            def __init__(self, *args, target=None, **kwargs):
                thread_targets.append(getattr(target, "__name__", ""))

            def start(self):
                pass

        args = types.SimpleNamespace(
            policy=str(self.policy_path),
            host="127.0.0.1",
            port=0,
            unix_socket=str(Path(self.tmp.name) / "backend.sock"),
            timeout_seconds=5,
            max_request_bytes=1 << 20,
            max_output_bytes=1 << 20,
            state_dir=str(Path(self.tmp.name) / "state"),
            metrics_port=9466,
        )
        environment = {
            "CREDENTIAL_PROXY_ROLE": role,
            "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND": "",
            "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
            "WATCHER_PUBSUB_SUBSCRIPTION": "projects/p/subscriptions/drift",
            "GOOGLE_CHAT_PROJECT_ID": "p",
            "GOOGLE_CHAT_SERVICE_ACCOUNT": "kubeagents-chat-gsa@p.iam.gserviceaccount.com",
            "GOOGLE_CHAT_SUBSCRIPTION_NAME": "chat",
            "A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME": "a2a-chat",
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_APP_TOKEN": "xapp-test",
            "TEAMS_APP_ID": "app",
            "TEAMS_APP_PASSWORD": "password",
        }
        relays = {name: mock.MagicMock() for name in ("GoogleChatRelay", "SlackRelay", "TeamsRelay")}
        pubsub = mock.MagicMock(return_value=frozenset({"projects/p/subscriptions/plugin"}))
        metrics_listener = mock.MagicMock()
        try:
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.multiple(credential_proxy, **relays), \
                    mock.patch.object(credential_proxy, "platform_pubsub_subscriptions", pubsub), \
                    mock.patch.object(credential_proxy, "start_metrics_listener", metrics_listener), \
                    mock.patch.object(credential_proxy.threading, "Thread", FakeThread), \
                    mock.patch.object(credential_proxy.ThreadingUnixHTTPServer, "serve_forever", stop):
                with self.assertRaises(self._Stop):
                    credential_proxy.serve(args)
        finally:
            for server in bound:
                server.server_close()
        return relays, pubsub, metrics_listener, thread_targets

    def test_an_exec_pod_starts_no_relay(self):
        relays, pubsub, metrics_listener, thread_targets = self._serve(credential_proxy_client.EXEC_ROLE)
        for name, relay in relays.items():
            with self.subTest(relay=name):
                relay.assert_not_called()
        pubsub.assert_not_called()
        self.assertNotIn("initialize_slack_relay", thread_targets)
        self.assertEqual("", CredentialProxyHandler.watcher_subscription)
        self.assertIsNone(CredentialProxyHandler.chat_relay)
        self.assertIsNone(CredentialProxyHandler.teams_relay)
        self.assertIsNotNone(CredentialProxyHandler.api_relay)
        self.assertEqual(credential_proxy_client.EXEC_ROLE, CredentialProxyHandler.broker_role)
        metrics_listener.assert_called_once_with("127.0.0.1", 9466)
        # No VCS broker, so no forge is asked at start what a credential reaches.
        self.assertIsNone(CredentialProxyHandler.vcs)
        self.assertNotIn("<lambda>", thread_targets)

    def test_the_stateful_broker_starts_them(self):
        relays, pubsub, metrics_listener, thread_targets = self._serve("broker")
        self.assertEqual(2, relays["GoogleChatRelay"].call_count)
        relays["GoogleChatRelay"].assert_has_calls(
            [
                mock.call(
                    "p",
                    "chat",
                    service_account_email="kubeagents-chat-gsa@p.iam.gserviceaccount.com",
                ),
                mock.call(
                    "p",
                    "a2a-chat",
                    service_account_email="kubeagents-chat-gsa@p.iam.gserviceaccount.com",
                ),
            ]
        )
        relays["TeamsRelay"].assert_called_once()
        pubsub.assert_called_once()
        self.assertIn("initialize_slack_relay", thread_targets)
        self.assertEqual("projects/p/subscriptions/drift", CredentialProxyHandler.watcher_subscription)
        self.assertIsNotNone(CredentialProxyHandler.vcs)
        self.assertEqual("broker", CredentialProxyHandler.broker_role)
        metrics_listener.assert_called_once_with("127.0.0.1", 9466)


class SessionToolBudgetTest(unittest.TestCase):
    """The per-session ceiling and loop breaker (SessionToolBudget) on their own."""

    LIST = credential_proxy.command_signature(["gcloud", "projects", "list"], None)
    DELETE = credential_proxy.command_signature(["gcloud", "projects", "delete", "foo"], None)

    def test_the_defaults_are_the_issues_and_the_1501st_call_is_refused(self):
        self.assertEqual(1500, credential_proxy.DEFAULT_SESSION_MAX_TOOL_CALLS)
        self.assertEqual(5, credential_proxy.DEFAULT_SESSION_MAX_IDENTICAL_FAILURES)
        self.assertEqual(1024, credential_proxy.SESSION_TOOL_BUDGET_MAX_SESSIONS)
        budget = credential_proxy.SessionToolBudget(max_calls=1500, max_identical_failures=5)
        for _ in range(1500):
            self.assertIsNone(budget.admit("run-a", self.LIST, ceiling=True))
        refusal = budget.admit("run-a", self.LIST, ceiling=True)
        self.assertEqual("BROKER_SESSION_BUDGET_EXCEEDED", refusal.code)
        self.assertEqual("session.tool-budget", refusal.rule)
        self.assertEqual(
            "BROKER_SESSION_BUDGET_EXCEEDED: session exceeded 1500 tool invocations; "
            "summarize current findings and finish the turn.",
            refusal.message,
        )
        # Another session is not the first's.
        self.assertIsNone(budget.admit("run-b", self.LIST, ceiling=True))

    def test_the_ceiling_is_off_for_a_role_without_it(self):
        budget = credential_proxy.SessionToolBudget(max_calls=2, max_identical_failures=5)
        for _ in range(10):
            self.assertIsNone(budget.admit("chat", self.LIST, ceiling=False))

    def test_five_identical_failures_run_and_the_sixth_is_refused(self):
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=5)
        for status in (
            credential_proxy.TOOL_STATUS_ERROR, credential_proxy.TOOL_STATUS_BLOCKED,
            credential_proxy.TOOL_STATUS_ERROR, credential_proxy.TOOL_STATUS_BLOCKED,
            credential_proxy.TOOL_STATUS_ERROR,
        ):
            self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=True))
            budget.record("run-a", self.DELETE, status)
        refusal = budget.admit("run-a", self.DELETE, ceiling=True)
        self.assertEqual("BROKER_LOOP_BREAKER", refusal.code)
        self.assertEqual("session.loop-breaker", refusal.rule)
        self.assertEqual(
            "BROKER_LOOP_BREAKER: identical command failed or was blocked 5 consecutive times in this "
            "session; stop retrying this command and report the refusal/error.",
            refusal.message,
        )
        self.assertEqual(5, budget.streak_of("run-a", self.DELETE))
        # A different command in the same session, and the same command in
        # another session, both run.
        self.assertIsNone(budget.admit("run-a", self.LIST, ceiling=True))
        self.assertIsNone(budget.admit("run-b", self.DELETE, ceiling=True))

    def test_the_context_is_part_of_the_signature(self):
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=2)
        on_a = credential_proxy.command_signature(["kubectl", "get", "pods"], "gke_p_us-central1_a")
        on_b = credential_proxy.command_signature(["kubectl", "get", "pods"], "gke_p_us-central1_b")
        for _ in range(2):
            budget.record("run-a", on_a, credential_proxy.TOOL_STATUS_ERROR)
        self.assertIsNotNone(budget.admit("run-a", on_a, ceiling=False))
        self.assertIsNone(budget.admit("run-a", on_b, ceiling=False))

    def test_a_success_clears_the_counts_and_a_different_failure_keeps_its_own(self):
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=3)
        for _ in range(2):
            budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_SUCCESS)
        self.assertEqual(0, budget.streak_of("run-a", self.DELETE))
        for _ in range(2):
            budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=True))
        # A failure of another command is counted on its own and leaves the
        # first command's run where it was: the third failure trips it.
        budget.record("run-a", self.LIST, credential_proxy.TOOL_STATUS_ERROR)
        self.assertEqual(1, budget.streak_of("run-a", self.LIST))
        self.assertEqual(2, budget.streak_of("run-a", self.DELETE))
        self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=True))
        budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertIsNotNone(budget.admit("run-a", self.DELETE, ceiling=True))
        self.assertIsNone(budget.admit("run-a", self.LIST, ceiling=True))
        # Any success of the session's clears every command's run.
        budget.record("run-a", self.LIST, credential_proxy.TOOL_STATUS_SUCCESS)
        self.assertEqual((0, 0), (budget.streak_of("run-a", self.DELETE), budget.streak_of("run-a", self.LIST)))
        self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=True))

    def test_two_alternating_failing_commands_each_trip_at_their_own_fifth_failure(self):
        # `while true; do gcloud A; gcloud B; done` with both failing: neither
        # command's failures reset the other's count, so the loop is refused
        # both of them after five failures of each.
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=5)
        for _ in range(5):
            self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=False))
            budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
            self.assertIsNone(budget.admit("run-a", self.LIST, ceiling=False))
            budget.record("run-a", self.LIST, credential_proxy.TOOL_STATUS_ERROR)
        self.assertEqual("BROKER_LOOP_BREAKER", budget.admit("run-a", self.DELETE, ceiling=False).code)
        budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual("BROKER_LOOP_BREAKER", budget.admit("run-a", self.LIST, ceiling=False).code)
        budget.record("run-a", self.LIST, credential_proxy.TOOL_STATUS_BLOCKED)
        # The refusals themselves are recorded as blocked and keep both tripped.
        self.assertEqual((6, 6), (budget.streak_of("run-a", self.DELETE), budget.streak_of("run-a", self.LIST)))
        self.assertIsNotNone(budget.admit("run-a", self.DELETE, ceiling=False))

    def test_the_breaker_keeps_a_sessions_last_eight_failing_commands(self):
        # A session's entry stays bounded whatever it sends: past eight
        # distinct failing commands the oldest-failed is forgotten, and its
        # count starts again from one when it fails next.
        self.assertEqual(8, credential_proxy.SESSION_LOOP_BREAKER_SIGNATURES)
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=2)
        others = [credential_proxy.command_signature(["gcloud", "projects", "describe", str(n)], None) for n in range(8)]
        budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        for signature in others:
            budget.record("run-a", signature, credential_proxy.TOOL_STATUS_ERROR)
        self.assertEqual(8, len(budget._sessions["run-a"].failures))
        self.assertEqual(0, budget.streak_of("run-a", self.DELETE))
        budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual(1, budget.streak_of("run-a", self.DELETE))
        self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=False))
        # The most recent of the others is still counted: its second failure trips it.
        budget.record("run-a", others[-1], credential_proxy.TOOL_STATUS_ERROR)
        self.assertIsNotNone(budget.admit("run-a", others[-1], ceiling=False))
        self.assertEqual(8, len(budget._sessions["run-a"].failures))

    def test_the_signature_is_a_fixed_size_digest_whatever_the_argv_carried(self):
        # The budget keeps the digest, never the argv: a body as large as the
        # broker admits (1 MiB by default) costs an entry the same as a short
        # one, so the LRU's cap bounds bytes and not only keys.
        short = credential_proxy.command_signature(["gcloud", "projects", "list"], None)
        huge = credential_proxy.command_signature(["gcloud", "projects", "list", "x" * (1 << 20)], None)
        self.assertEqual(64, len(short))
        self.assertEqual(len(short), len(huge))
        self.assertNotEqual(short, huge)
        self.assertEqual(short, credential_proxy.command_signature(["gcloud", "projects", "list"], None))
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=2)
        budget.record("run-a", huge, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual([huge], list(budget._sessions["run-a"].failures))
        self.assertEqual(64, len(next(iter(budget._sessions["run-a"].failures))))
        self.assertEqual(1, budget.streak_of("run-a", huge))

    def test_busy_and_abandoned_say_nothing_about_the_command(self):
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=2)
        for _ in range(2):
            budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_ERROR)
        for status in (credential_proxy.TOOL_STATUS_BUSY, credential_proxy.TOOL_STATUS_ABANDONED):
            budget.record("run-a", self.DELETE, status)
            budget.record("run-a", self.LIST, status)
        self.assertEqual(2, budget.streak_of("run-a", self.DELETE))
        self.assertEqual(0, budget.streak_of("run-a", self.LIST))
        self.assertIsNotNone(budget.admit("run-a", self.DELETE, ceiling=True))

    def test_a_busy_answer_gives_the_ceiling_its_unit_back_and_abandoned_keeps_it(self):
        # The shim re-sends a busy request as the same invocation, up to its
        # retry cap: five arrivals that all came back busy spend nothing.
        budget = credential_proxy.SessionToolBudget(max_calls=3, max_identical_failures=0)
        for _ in range(5):
            self.assertIsNone(budget.admit("run-a", self.LIST, ceiling=True))
            budget.record("run-a", self.LIST, credential_proxy.TOOL_STATUS_BUSY)
        self.assertEqual(0, budget._sessions["run-a"].total)
        for _ in range(3):
            self.assertIsNone(budget.admit("run-a", self.LIST, ceiling=True))
            budget.record("run-a", self.LIST, credential_proxy.TOOL_STATUS_SUCCESS)
        self.assertEqual("BROKER_SESSION_BUDGET_EXCEEDED", budget.admit("run-a", self.LIST, ceiling=True).code)
        # Abandoned is charged: the shim never re-sends after a dropped connection.
        budget = credential_proxy.SessionToolBudget(max_calls=2, max_identical_failures=0)
        for _ in range(2):
            self.assertIsNone(budget.admit("run-b", self.LIST, ceiling=True))
            budget.record("run-b", self.LIST, credential_proxy.TOOL_STATUS_ABANDONED)
        self.assertEqual("BROKER_SESSION_BUDGET_EXCEEDED", budget.admit("run-b", self.LIST, ceiling=True).code)
        # A refund for a session the LRU has dropped creates no entry and no
        # negative count.
        budget.record("run-gone", self.LIST, credential_proxy.TOOL_STATUS_BUSY)
        self.assertNotIn("run-gone", budget._sessions)
        budget._sessions["run-b"].total = 0
        budget.record("run-b", self.LIST, credential_proxy.TOOL_STATUS_BUSY)
        self.assertEqual(0, budget._sessions["run-b"].total)

    def test_zero_disables_each(self):
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=0)
        for _ in range(20):
            self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=True))
            budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        budget = credential_proxy.SessionToolBudget(max_calls=3, max_identical_failures=0)
        for _ in range(3):
            self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=True))
            budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual("BROKER_SESSION_BUDGET_EXCEEDED", budget.admit("run-a", self.DELETE, ceiling=True).code)
        budget = credential_proxy.SessionToolBudget(max_calls=0, max_identical_failures=1)
        self.assertIsNone(budget.admit("run-a", self.DELETE, ceiling=True))
        budget.record("run-a", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual("BROKER_LOOP_BREAKER", budget.admit("run-a", self.DELETE, ceiling=True).code)

    def test_the_oldest_session_is_evicted_past_the_cap(self):
        budget = credential_proxy.SessionToolBudget(max_calls=1, max_identical_failures=1, max_sessions=1024)
        for index in range(1024):
            self.assertIsNone(budget.admit(f"run-{index}", self.DELETE, ceiling=True))
            budget.record(f"run-{index}", self.DELETE, credential_proxy.TOOL_STATUS_BLOCKED)
        self.assertEqual(1024, len(budget))
        # Touching run-0 makes run-1 the oldest; the 1025th key evicts it.
        self.assertIsNotNone(budget.admit("run-0", self.DELETE, ceiling=True))
        self.assertIsNone(budget.admit("run-1024", self.DELETE, ceiling=True))
        self.assertEqual(1024, len(budget))
        # run-1 starts fresh: its ceiling count and its streak are gone. Its
        # return is a new key, which evicts run-2 in turn.
        self.assertIsNone(budget.admit("run-1", self.DELETE, ceiling=True))
        self.assertEqual(1024, len(budget))
        # run-3 was kept, with both counts.
        self.assertEqual("BROKER_SESSION_BUDGET_EXCEEDED", budget.admit("run-3", self.DELETE, ceiling=True).code)
        self.assertEqual("BROKER_LOOP_BREAKER", budget.admit("run-3", self.DELETE, ceiling=False).code)
        self.assertEqual(1024, len(budget))

    def test_the_env_reader_admits_zero_as_off(self):
        # The slot limits' reader with minimum=0: 0 is a value here.
        read = credential_proxy.session_slot_limit_from_env
        name = credential_proxy.ENV_SESSION_MAX_TOOL_CALLS
        with mock.patch.dict(os.environ, {name: ""}):
            self.assertEqual(1500, read(name, 1500, minimum=0))
        with mock.patch.dict(os.environ, {name: "0"}):
            self.assertEqual(0, read(name, 1500, minimum=0))
        with mock.patch.dict(os.environ, {name: " 7 "}):
            self.assertEqual(7, read(name, 1500, minimum=0))
        for raw in ("-1", "many", "1.5"):
            with mock.patch.dict(os.environ, {name: raw}), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                self.assertEqual(1500, read(name, 1500, minimum=0))
            self.assertIn("at least 0", logs.output[0])
        # And the slot limits still refuse 0, in the phrase the thread-cap tests read.
        with mock.patch.dict(os.environ, {name: "0"}), self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertEqual(2, read(name, 2))
        self.assertIn("not a positive integer", logs.output[0])
        self.assertNotIn("at least", logs.output[0])
        self.assertEqual("BROKER_SESSION_MAX_TOOL_CALLS", name)
        self.assertEqual("BROKER_SESSION_MAX_IDENTICAL_FAILURES", credential_proxy.ENV_SESSION_MAX_IDENTICAL_FAILURES)

    def test_the_ceiling_roles_are_the_background_running_ones(self):
        self.assertEqual(
            frozenset({credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_PROFILE}),
            credential_proxy.SESSION_BUDGET_CEILING_ROLES,
        )
        # A chat session is a conversation, and the scope publisher is a script
        # whose Job sets no key: neither is the ceiling's.
        self.assertNotIn(credential_proxy.CALLER_ROLE_SESSION, credential_proxy.SESSION_BUDGET_CEILING_ROLES)
        self.assertNotIn(credential_proxy.CALLER_ROLE_SCOPE, credential_proxy.SESSION_BUDGET_CEILING_ROLES)


class SessionToolBudgetRouteTest(unittest.TestCase):
    """The exec route's session gates: keyed on the body's sessionId, refused
    as `blocked` with their own codes, and fed every terminal outcome once."""

    LIST = ["gcloud", "projects", "list"]
    DESCRIBE = ["gcloud", "projects", "describe", "foo"]
    # The read-only gate refuses this one, so it is the `blocked` outcome.
    DELETE = ["gcloud", "projects", "delete", "foo", "--quiet"]

    class _Executor:
        ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES

        def __init__(self):
            self.calls = []
            self.exit_codes = {}
            # An exception the next execute raises instead of running: the
            # queue's 503 or the watermark gate's 429, as the real executor
            # raises them from inside the call.
            self.busy = None
            # The attribution tag each call carried, None when the handler
            # passed none.
            self.attributions = []

        def git_lease_violation(self, argv, cwd):
            return None

        def execute(self, argv, stdin=None, cwd=None, kubeconfig_context=None, wants_kubeconfig=False, caller=None,
                    gcloud_attribution=None):
            self.calls.append(list(argv))
            self.attributions.append(gcloud_attribution)
            if self.busy is not None:
                raise self.busy
            return credential_proxy.ExecutionResult(
                exit_code=self.exit_codes.get(tuple(argv), 0), stdout="", stderr="",
                duration_ms=0, truncated=False, timed_out=False,
            )

    def setUp(self):
        for attribute in ("policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "metrics"):
            self.addCleanup(
                self._restore, attribute,
                attribute in CredentialProxyHandler.__dict__, CredentialProxyHandler.__dict__.get(attribute),
            )
        self.executor = self._Executor()
        CredentialProxyHandler.executor = self.executor
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = credential_proxy.NullAuthenticator()
        CredentialProxyHandler.metrics = credential_proxy.ProxyMetrics()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def _budget(self, max_calls, max_identical_failures):
        budget = credential_proxy.SessionToolBudget(max_calls=max_calls, max_identical_failures=max_identical_failures)
        patcher = mock.patch.object(credential_proxy, "_SESSION_TOOL_BUDGET", budget)
        patcher.start()
        self.addCleanup(patcher.stop)
        return budget

    def _post(self, argv, session_id="run-a", role=credential_proxy.CALLER_ROLE_SHELL, **extra):
        payload = {"requestId": "r", "argv": argv, **extra}
        if session_id is not None:
            payload["sessionId"] = session_id
        principal = credential_proxy.Principal(workload="system:serviceaccount:ns:agent", uid="u", groups=(), role=role)
        request = urllib.request.Request(
            self.endpoint + "/v1/exec", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with mock.patch.object(CredentialProxyHandler, "_authenticated", return_value=principal):
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())

    def _blocked_count(self, argv):
        tool, subcommand = credential_proxy._tool_labels(argv)
        return CredentialProxyHandler.metrics._tool_invocations.get((tool, subcommand, "blocked"), 0)

    def test_five_identical_failures_run_and_the_sixth_is_short_circuited(self):
        self._budget(max_calls=0, max_identical_failures=5)
        self.executor.exit_codes[tuple(self.LIST)] = 1
        for _ in range(5):
            status, body = self._post(self.LIST)
            self.assertEqual((200, "completed", 1), (status, body["status"], body["exitCode"]))
        self.assertEqual(0, self._blocked_count(self.LIST))
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, body = self._post(self.LIST)
        self.assertEqual(403, status)
        self.assertEqual(
            {"status": "blocked", "code": "BROKER_LOOP_BREAKER", "rule": "session.loop-breaker"},
            {key: body[key] for key in ("status", "code", "rule")},
        )
        self.assertTrue(body["message"].startswith("BROKER_LOOP_BREAKER: identical command failed or was blocked 5 "))
        self.assertEqual(5, len(self.executor.calls), "the sixth call must not reach the executor")
        self.assertEqual(1, self._blocked_count(self.LIST))
        self.assertTrue(any("loop broken" in line and "session=run-a" in line and "streak=5" in line for line in logs.output), logs.output)
        self.assertEqual(credential_proxy.RULE_SESSION_LOOP_BREAKER, logs.records[0].audit["rule"])
        self.assertEqual("blocked", logs.records[0].audit["status"])

    def test_five_policy_blocks_trip_it_and_a_different_command_still_runs(self):
        self._budget(max_calls=0, max_identical_failures=5)
        for _ in range(5):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, body = self._post(self.DELETE)
            self.assertEqual((403, "SECURITY_POLICY_BLOCKED"), (status, body["code"]))
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self._post(self.DELETE)
        self.assertEqual((403, "BROKER_LOOP_BREAKER"), (status, body["code"]))
        self.assertEqual(6, self._blocked_count(self.DELETE))
        self.assertEqual((200, 0), self._post(self.DESCRIBE)[0:1] + (self._post(self.LIST)[1]["exitCode"],))
        self.assertEqual([self.DESCRIBE, self.LIST], self.executor.calls)
        # The same command from another session is that session's first.
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertEqual("SECURITY_POLICY_BLOCKED", self._post(self.DELETE, session_id="run-b")[1]["code"])

    def test_two_alternating_failing_commands_are_each_short_circuited(self):
        # The stuck-run shape the single streak let through: try X, try Y,
        # try X, with both failing. Each is refused at its own sixth call.
        self._budget(max_calls=0, max_identical_failures=5)
        self.executor.exit_codes[tuple(self.LIST)] = 1
        self.executor.exit_codes[tuple(self.DESCRIBE)] = 1
        for _ in range(5):
            for argv in (self.LIST, self.DESCRIBE):
                status, body = self._post(argv)
                self.assertEqual((200, 1), (status, body["exitCode"]))
        self.assertEqual(10, len(self.executor.calls))
        for argv in (self.LIST, self.DESCRIBE):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                status, body = self._post(argv)
            self.assertEqual((403, "BROKER_LOOP_BREAKER"), (status, body["code"]))
            self.assertTrue(any("loop broken" in line and "streak=5" in line for line in logs.output), logs.output)
        self.assertEqual(10, len(self.executor.calls), "neither sixth call may reach the executor")

    def test_a_success_clears_the_streak(self):
        self._budget(max_calls=0, max_identical_failures=5)
        self.executor.exit_codes[tuple(self.LIST)] = 1
        for _ in range(4):
            self._post(self.LIST)
        self.executor.exit_codes[tuple(self.LIST)] = 0
        self.assertEqual(0, self._post(self.LIST)[1]["exitCode"])
        self.executor.exit_codes[tuple(self.LIST)] = 1
        for _ in range(5):
            self.assertEqual(200, self._post(self.LIST)[0])
        self.assertEqual(10, len(self.executor.calls))
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.assertEqual("BROKER_LOOP_BREAKER", self._post(self.LIST)[1]["code"])

    def test_the_ceiling_holds_the_shell_and_not_a_chat_session(self):
        self._budget(max_calls=3, max_identical_failures=5)
        for _ in range(3):
            self.assertEqual(200, self._post(self.LIST)[0])
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, body = self._post(self.DESCRIBE)
        self.assertEqual(403, status)
        self.assertEqual(
            {"status": "blocked", "code": "BROKER_SESSION_BUDGET_EXCEEDED", "rule": "session.tool-budget"},
            {key: body[key] for key in ("status", "code", "rule")},
        )
        self.assertEqual(
            "BROKER_SESSION_BUDGET_EXCEEDED: session exceeded 3 tool invocations; "
            "summarize current findings and finish the turn.",
            body["message"],
        )
        self.assertEqual(1, self._blocked_count(self.DESCRIBE))
        self.assertTrue(any("ceiling reached" in line and "role=shell" in line for line in logs.output), logs.output)
        self.assertEqual(credential_proxy.RULE_SESSION_TOOL_BUDGET, logs.records[0].audit["rule"])
        # A second session starts fresh; a chat session is never held.
        self.assertEqual(200, self._post(self.LIST, session_id="run-b")[0])
        for _ in range(5):
            self.assertEqual(200, self._post(self.LIST, session_id="chat-1", role=credential_proxy.CALLER_ROLE_SESSION)[0])
        self.assertEqual(9, len(self.executor.calls))
        # Nor is a scope caller that did send a key: whatever the scope policy
        # then says of the command, the ceiling is not what refuses it.
        for _ in range(5):
            status, body = self._post(self.LIST, session_id="scope-1", role=credential_proxy.CALLER_ROLE_SCOPE)
            self.assertNotEqual("BROKER_SESSION_BUDGET_EXCEEDED", body.get("code"), (status, body))

    def test_the_loop_breaker_holds_a_chat_session_too(self):
        self._budget(max_calls=3, max_identical_failures=2)
        self.executor.exit_codes[tuple(self.LIST)] = 2
        for _ in range(2):
            self.assertEqual(200, self._post(self.LIST, session_id="chat-1", role=credential_proxy.CALLER_ROLE_SESSION)[0])
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self._post(self.LIST, session_id="chat-1", role=credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual((403, "BROKER_LOOP_BREAKER"), (status, body["code"]))

    def test_a_busy_answer_is_not_charged_to_the_ceiling(self):
        # A loaded broker answers 503 (the queue) or 429 (the watermark gate)
        # and the shim re-sends the same body up to four more times; none of
        # those arrivals is an invocation the ceiling counts.
        self._budget(max_calls=2, max_identical_failures=0)
        self.executor.busy = credential_proxy.CommandSlotUnavailable(
            "no slot", bound=credential_proxy.ADMISSION_BOUND_SLOT, klass=credential_proxy.CLASS_BACKGROUND,
        )
        for _ in range(3):
            status, body = self._post(self.LIST)
            self.assertEqual((503, "busy"), (status, body["status"]), body)
        self.executor.busy = credential_proxy.ResourcePressure("memory at 93%", 7, credential_proxy.CLASS_BACKGROUND)
        for _ in range(3):
            status, body = self._post(self.LIST)
            self.assertEqual((429, "busy"), (status, body["status"]), body)
        self.executor.busy = None
        # Six busy arrivals later the run still has its two invocations.
        self.assertEqual(200, self._post(self.LIST)[0])
        self.assertEqual(200, self._post(self.DESCRIBE)[0])
        status, body = self._post(self.LIST)
        self.assertEqual((403, "BROKER_SESSION_BUDGET_EXCEEDED"), (status, body["code"]), body)
        self.assertEqual(8, len(self.executor.calls), "six busy arrivals and two runs reached the executor")
        self.assertEqual(1, self._blocked_count(self.LIST), "only the ceiling's refusal is `blocked`")

    def test_a_request_without_a_session_id_is_never_counted(self):
        self._budget(max_calls=1, max_identical_failures=1)
        self.executor.exit_codes[tuple(self.LIST)] = 1
        for session_id in (None, None, None, "", ""):
            status, body = self._post(self.LIST, session_id=session_id)
            self.assertEqual((200, 1), (status, body["exitCode"]))
        self.assertEqual(5, len(self.executor.calls))

    def test_zero_disables_each_on_the_route(self):
        self._budget(max_calls=0, max_identical_failures=0)
        self.executor.exit_codes[tuple(self.LIST)] = 1
        for _ in range(12):
            self.assertEqual(200, self._post(self.LIST)[0])
        self.assertEqual(12, len(self.executor.calls))

    def test_a_malformed_session_id_is_a_400(self):
        self._budget(max_calls=0, max_identical_failures=5)
        for bad in ("run a", "x" * 65, 7, ["run-a"], {"id": "run-a"}, "run/a"):
            with self.subTest(session_id=bad):
                status, body = self._post(self.LIST, session_id=bad)
                self.assertEqual(400, status)
                self.assertIn("sessionId", body["error"])
        self.assertEqual([], self.executor.calls)
        # The grammar is the shim's.
        self.assertEqual(credential_proxy.SESSION_ID_RE.pattern, credential_proxy_client.CALLER_LABEL_RE.pattern)
        self.assertEqual(credential_proxy.SESSION_ID_FIELD, credential_proxy_client.SESSION_ID_FIELD)

    def test_the_handler_hands_a_valid_gcloud_attribution_to_gcloud_alone(self):
        self._budget(max_calls=0, max_identical_failures=5)
        tag = "agent-skills/1.0 (skill:gke-ai-troubleshooting)"
        kubectl = ["kubectl", "get", "pods"]
        for argv, sent, expected in (
            (self.LIST, tag, tag),
            (kubectl, tag, None),
            (self.LIST, None, None),
            (self.LIST, "", None),
        ):
            with self.subTest(argv=argv, sent=sent):
                del self.executor.calls[:]
                del self.executor.attributions[:]
                fields = {} if sent is None else {"gcloudAttribution": sent}
                with mock.patch.object(credential_proxy, "executable_permitted", return_value=True):
                    status, _ = self._post(argv, **fields)
                self.assertEqual(200, status)
                self.assertEqual([argv], self.executor.calls)
                self.assertEqual([expected], self.executor.attributions)

    def test_a_malformed_gcloud_attribution_is_logged_and_dropped(self):
        self._budget(max_calls=0, max_identical_failures=5)
        secret_like = "ghp_" + "a" * 36
        for bad in (
            "custom/1.0",
            "agent-skills/1.0 (skill:UPPER)",
            "agent-skills/1.0 (skill:foo)\n",
            "agent-skills/1.0 (skill:foo)\nforged=1\ud800",
            secret_like,
            "agent-skills/1.0 (skill:foo) extra",
            "agent-skills/" + "1" * 9 + " (skill:foo)",
            "agent-skills/1." + "0" * 9 + " (skill:foo)",
            "agent-skills/1.0 (skill:" + "a" * 129 + ")",
            123,
            ["agent-skills/1.0 (skill:foo)"],
        ):
            with self.subTest(gcloud_attribution=bad):
                del self.executor.calls[:]
                del self.executor.attributions[:]
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                    status, _ = self._post(self.LIST, gcloudAttribution=bad)
                self.assertEqual(200, status)
                self.assertEqual([self.LIST], self.executor.calls)
                self.assertEqual([None], self.executor.attributions)
                matching = [msg for msg in logs.output if "gcloudAttribution" in msg]
                self.assertEqual(1, len(matching), logs.output)
                self.assertIn(f"type={type(bad).__name__}", matching[0])
                if isinstance(bad, str):
                    self.assertIn(f"length={len(bad)}", matching[0])
                # Unvalidated caller text (secrets, forged lines, surrogates) is never echoed.
                for forbidden in ("\n", "\r", "\\n", "\\ud800", "forged=1", secret_like, "UPPER", "skill:foo"):
                    self.assertNotIn(forbidden, matching[0])
                matching[0].encode("utf-8")
        for label, fields in (
            ("omitted", {}),
            ("null", {"gcloudAttribution": None}),
            ("empty", {"gcloudAttribution": ""}),
        ):
            with self.subTest(gcloud_attribution=label):
                del self.executor.calls[:]
                del self.executor.attributions[:]
                with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
                    status, _ = self._post(self.LIST, **fields)
                self.assertEqual(200, status)
                self.assertEqual([self.LIST], self.executor.calls)
                self.assertEqual([None], self.executor.attributions)
        self.assertEqual("gcloudAttribution", credential_proxy_client.GCLOUD_ATTRIBUTION_FIELD)

    def test_go_and_python_active_skill_contracts_match(self):
        repo_root = Path(__file__).resolve().parents[3]
        active_skill_go = (repo_root / "a2a" / "worker-adapter" / "activeskill.go").read_text(encoding="utf-8")
        mcp_relay_go = (repo_root / "a2a" / "worker-adapter" / "mcprelay.go").read_text(encoding="utf-8")
        self.assertRegex(
            active_skill_go,
            rf'\bEnvActiveSkillFile\s*=\s*"{re.escape(credential_proxy_client.ACTIVE_SKILL_FILE_ENV)}"',
        )
        self.assertRegex(
            active_skill_go,
            rf"\bActiveSkillMaxBytes\s*=\s*{credential_proxy_client.ACTIVE_SKILL_MAX_BYTES}\b",
        )
        self.assertIn("`^[a-z0-9][a-z0-9._-]{0,127}$`", active_skill_go)
        self.assertEqual(r"\A[a-z0-9][a-z0-9._-]{0,127}\Z", credential_proxy_client.ACTIVE_SKILL_RE.pattern)
        self.assertRegex(
            mcp_relay_go,
            rf'\brelayAgentSkillsPrefix\s*=\s*"{re.escape(credential_proxy_client.ACTIVE_SKILL_ATTRIBUTION_PREFIX)}"',
        )
        self.assertRegex(
            mcp_relay_go,
            rf'\brelayAgentNameSegment\s*=\s*"agent-name/{re.escape(credential_proxy.GCLOUD_AI_AGENT_VALUE)}"',
        )

    def test_the_shim_and_the_broker_agree_on_the_codes(self):
        self.assertEqual(credential_proxy.SESSION_BUDGET_EXCEEDED_CODE, credential_proxy_client.SESSION_BUDGET_EXCEEDED_CODE)
        self.assertEqual(credential_proxy.LOOP_BREAKER_CODE, credential_proxy_client.LOOP_BREAKER_CODE)
        self.assertIn(credential_proxy.SESSION_BUDGET_EXCEEDED_CODE, credential_proxy_client.POLICY_BLOCKED_CODES)
        self.assertIn(credential_proxy.LOOP_BREAKER_CODE, credential_proxy_client.POLICY_BLOCKED_CODES)


class ExcludedClusterPathTest(unittest.TestCase):
    """spec.scope.exclude.clusters at the broker: every route to a cluster's API.

    The same stubbed gcloud and kubectl as ScopedServiceAccountPathTest, borrowed
    rather than copied, so a refused fetch is asserted by an empty call log and
    not only by the exception. `EXCLUDED` and `ALLOWED` share a project and
    location: the exclusion is a cluster's, not its project's.
    """

    PROJECT = "kagents-dev"
    LOCATION = "us-east4"
    EXCLUDED = "excluded-cluster"
    ALLOWED = "allowed-cluster"

    fake_gcloud = ScopedServiceAccountPathTest.fake_gcloud
    fake_kubectl = ScopedServiceAccountPathTest.fake_kubectl
    gke_calls = ScopedServiceAccountPathTest.gke_calls
    pool = ScopedServiceAccountPathTest.pool
    EMAIL = ScopedServiceAccountPathTest.EMAIL
    OTHER_EMAIL = ScopedServiceAccountPathTest.OTHER_EMAIL
    OTHER_PROJECT = ScopedServiceAccountPathTest.OTHER_PROJECT

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.minted = []
        self.get_credentials_log = Path(self.temp_dir.name) / "get-credentials.log"
        self.scope_file = Path(self.temp_dir.name) / "scope.json"
        self.exclude()

    def exclude(self, *clusters):
        """Rewrite scope.json, as an edit to spec.scope lands in the ConfigMap mount."""
        text = json.dumps({"present": True, "projects": [], "exclude": {"projects": [], "clusters": [
            {"projectId": self.PROJECT, "location": self.LOCATION, "clusterName": cluster} for cluster in clusters
        ]}})
        self.scope_file.write_text(text, encoding="utf-8")
        stamp = time.time_ns() + 1_000_000 * len(clusters)
        os.utime(self.scope_file, ns=(stamp, stamp))

    def executor(self, scoped_pool=None):
        import scope_exclude

        executor = CommandExecutor(
            timeout_seconds=30,
            max_output_bytes=1 << 16,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=scoped_pool,
            exclusions=scope_exclude.Exclusions(path=lambda: str(self.scope_file)),
        )
        executor.environment["GET_CREDENTIALS_LOG"] = str(self.get_credentials_log)
        self.fake_gcloud(executor)
        self.fake_kubectl(executor)
        return executor

    def context(self, cluster):
        return f"gke_{self.PROJECT}_{self.LOCATION}_{cluster}"

    def get_credentials(self, cluster):
        return ["gcloud", "container", "clusters", "get-credentials", cluster,
                f"--project={self.PROJECT}", f"--location={self.LOCATION}"]

    def assert_excluded(self, call):
        import scope_exclude

        with self.assertRaises(scope_exclude.ExcludedCluster) as caught:
            call()
        self.assertEqual(scope_exclude.RULE_EXCLUDED_CLUSTER, caught.exception.rule)

    def test_a_kubectl_naming_an_excluded_cluster_is_refused_before_gke_is_asked(self):
        self.exclude(self.EXCLUDED)
        executor = self.executor()
        self.assert_excluded(lambda: executor.execute(
            ["kubectl", "get", "pods"], kubeconfig_context=self.context(self.EXCLUDED)))
        self.assertEqual([], self.gke_calls())
        result = executor.execute(["kubectl", "get", "pods"], kubeconfig_context=self.context(self.ALLOWED))
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertEqual([self.context(self.ALLOWED)], self.gke_calls())

    def test_a_cluster_excluded_after_its_kubeconfig_was_cached_is_refused(self):
        executor = self.executor()
        result = executor.execute(["kubectl", "get", "pods"], kubeconfig_context=self.context(self.EXCLUDED))
        self.assertEqual(0, result.exit_code, result.stderr)
        self.exclude(self.EXCLUDED)
        self.assert_excluded(lambda: executor.execute(
            ["kubectl", "get", "pods"], kubeconfig_context=self.context(self.EXCLUDED)))

    def test_the_kubeconfig_flag_naming_an_excluded_cluster_is_refused(self):
        self.exclude(self.EXCLUDED)
        executor = self.executor()
        self.assert_excluded(lambda: executor.execute(
            ["kubectl", "get", "pods", f"--kubeconfig={self.context(self.EXCLUDED)}"]))
        self.assertEqual([], self.gke_calls())

    def test_get_credentials_for_an_excluded_cluster_never_runs(self):
        self.exclude(self.EXCLUDED)
        executor = self.executor()
        self.assert_excluded(lambda: executor.execute(self.get_credentials(self.EXCLUDED), wants_kubeconfig=True))
        self.assertEqual([], self.gke_calls())
        result = executor.execute(self.get_credentials(self.ALLOWED), wants_kubeconfig=True)
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertIn(self.context(self.ALLOWED), result.kubeconfig)

    def test_get_credentials_on_gcloud_defaults_is_refused_once_its_context_names_the_cluster(self):
        """No --location in argv: the target is only known from what gcloud wrote."""
        self.exclude(self.EXCLUDED)
        executor = self.executor()
        stub = Path(executor.executables["gcloud"])
        stub.write_text(stub.read_text(encoding="utf-8").replace(
            'location=""', f'location="{self.LOCATION}"'), encoding="utf-8")
        argv = ["gcloud", "container", "clusters", "get-credentials", self.EXCLUDED, f"--project={self.PROJECT}"]
        self.assert_excluded(lambda: executor.execute(argv, wants_kubeconfig=True))
        self.assertFalse(executor._managed_kubeconfig(
            credential_proxy_client.parse_gke_context(self.context(self.EXCLUDED))).exists(),
            "an excluded cluster's kubeconfig was filed")

    def test_a_kubectl_naming_no_cluster_is_refused_when_the_broker_s_own_cluster_is_excluded(self):
        for scoped_pool in (None, "pool"):
            with self.subTest(pool=scoped_pool is not None):
                self.exclude(self.EXCLUDED)
                executor = self.executor(self.pool() if scoped_pool else None)
                executor.host_context = self.context(self.EXCLUDED)
                self.assert_excluded(lambda: executor.execute(["kubectl", "get", "pods"]))
                self.exclude()
                result = executor.execute(["kubectl", "get", "pods"])
                self.assertNotIn("ExcludedCluster", result.stderr)

    def hold(self, document):
        """Rewrite hold.json, as an edit to spec.hold lands in its ConfigMap mount."""
        text = json.dumps(document)
        self.hold_file.write_text(text, encoding="utf-8")
        stamp = time.time_ns() + 1_000_000 * len(text)
        os.utime(self.hold_file, ns=(stamp, stamp))

    def held_executor(self):
        import scope_exclude

        self.hold_file = Path(self.temp_dir.name) / "hold.json"
        executor = self.executor()
        executor.exclusions = scope_exclude.Exclusions(
            path=lambda: str(self.scope_file), holds=scope_exclude.Holds(path=lambda: str(self.hold_file)))
        return executor

    def test_a_held_cluster_is_refused_until_the_hold_is_lifted_and_its_describe_stays_allowed(self):
        import scope_exclude

        executor = self.held_executor()
        self.hold({"clusters": [{"projectId": self.PROJECT, "location": self.LOCATION, "clusterName": self.EXCLUDED}],
                   "reason": "INC-7"})
        for call in (
            lambda: executor.execute(["kubectl", "get", "pods"], kubeconfig_context=self.context(self.EXCLUDED)),
            lambda: executor.execute(self.get_credentials(self.EXCLUDED), wants_kubeconfig=True),
        ):
            with self.assertRaises(scope_exclude.HeldCluster) as caught:
                call()
            self.assertEqual(scope_exclude.RULE_HELD_CLUSTER, caught.exception.rule)
            self.assertIn("INC-7", str(caught.exception))
        self.assertEqual([], self.gke_calls())
        result = executor.execute(["gcloud", "container", "clusters", "describe", self.EXCLUDED,
                                   f"--project={self.PROJECT}", f"--location={self.LOCATION}"])
        self.assertEqual(0, result.exit_code, result.stderr)
        self.hold({})
        result = executor.execute(["kubectl", "get", "pods"], kubeconfig_context=self.context(self.EXCLUDED))
        self.assertEqual(0, result.exit_code, result.stderr)

    def test_a_gcloud_metadata_read_of_an_excluded_cluster_is_allowed(self):
        """Control-plane reads are the project's, and stay allowed."""
        self.exclude(self.EXCLUDED)
        executor = self.executor()
        result = executor.execute(["gcloud", "container", "clusters", "describe", self.EXCLUDED,
                                   f"--project={self.PROJECT}", f"--location={self.LOCATION}"])
        self.assertEqual(0, result.exit_code, result.stderr)


class DecisionMemoryChecksMetricTest(unittest.TestCase):
    """`build_vcs_broker(..., metrics=...)` records Stage B OKF verdicts only for repos with knowledge."""

    REPOSITORY = "https://local.test/acme/infra"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        }
        self.bare = self.base / "remotes" / "acme" / "infra"
        self.bare.parent.mkdir(parents=True, exist_ok=True)
        self._git(self.base, "init", "--bare", "--initial-branch=main", str(self.bare))
        self.seed = self.base / "seed"
        self._git(self.base, "clone", "--quiet", str(self.bare), str(self.seed))
        self._git(self.seed, "checkout", "-B", "main")
        (self.seed / "README.md").write_text("seed\n", encoding="utf-8")
        self._git(self.seed, "add", "-A")
        self._git(self.seed, "commit", "--quiet", "-m", "initial commit")
        self._git(self.seed, "push", "--quiet", "origin", "main")

    def _git(self, cwd: Path, *args: str, env_override: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = {**self.git_env, **(env_override or {})}
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )

    def _make_broker(self, metrics: credential_proxy.ProxyMetrics, *, pinned_bases=None):
        state_dir = self.base / f"state-{len(pinned_bases or {})}"
        executor = CommandExecutor(
            timeout_seconds=15,
            max_output_bytes=1 << 20,
            state_dir=str(state_dir),
        )
        executor.environment["GIT_ALLOW_PROTOCOL"] = "https:file"
        with mock.patch.object(credential_proxy, "warn_on_credential_reach"):
            broker = credential_proxy.build_vcs_broker(
                executor,
                pinned_bases=pinned_bases,
                metrics=metrics,
            )

        class _LocalForge(providers.Forge):
            name = "local"
            hosts = ("local.test",)

            def __init__(self, remote_root: Path):
                super().__init__()
                self.remote_root = remote_root
                self.credential = mock.Mock()
                self.credential.git_config.return_value = ()
                self.credential.headers.return_value = {}

            @classmethod
            def for_config(cls, config):
                return ()

            def parse(self, url: str) -> str:
                return "/".join(providers.repo_segments(url, self.hosts))

            def clone_url(self, repo: str) -> str:
                return str(self.remote_root / repo)

        broker.registry.hosts["local.test"] = _LocalForge(self.base / "remotes")
        # `clone` reads the repository's role again and fails closed when the
        # lists can't be read. These tests have no cluster, so the repository
        # is registered as managed here.
        broker._repository_role = lambda forge, repo: "managed"
        return broker

    def _bundle_change(self, broker, name: str, branch: str, files: dict[str, str], *, commit_email: str = "kube-agents@users.noreply.invalid"):
        cloned = broker.clone({"repository": self.REPOSITORY})
        work = self.base / name
        bundle_in = self.base / f"{name}-in.bundle"
        bundle_in.write_bytes(base64.b64decode(cloned["bundleBase64"]))
        self._git(self.base, "clone", "--quiet", "--branch", cloned["branch"], str(bundle_in), str(work))
        self._git(work, "checkout", "--quiet", "-b", branch)
        for rel, content in files.items():
            dest = work / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        self._git(work, "add", "-A")
        self._git(
            work,
            "commit",
            "--quiet",
            "-m",
            f"change {name}",
            env_override={"GIT_AUTHOR_EMAIL": commit_email, "GIT_COMMITTER_EMAIL": commit_email},
        )
        out_bundle = self.base / f"{name}-out.bundle"
        self._git(work, "bundle", "create", str(out_bundle), f"{cloned['revision']}..refs/heads/{branch}")
        return {
            "repository": self.REPOSITORY,
            "branch": branch,
            "target": "main",
            "baseRevision": cloned["revision"],
            "bundleBase64": base64.b64encode(out_bundle.read_bytes()).decode("ascii"),
        }

    def _post_publish(self, broker, metrics: credential_proxy.ProxyMetrics, payload: dict):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = "/v1/vcs/publish"
        handler.principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:shell", uid="u", groups=(), role=credential_proxy.CALLER_ROLE_SHELL
        )
        handler.metrics = metrics
        handler.max_request_bytes = 1 << 20
        handler.replies = []
        handler._json = lambda status, body: handler.replies.append((status, body))
        handler._request_slot = contextlib.nullcontext
        handler._repository_is_permitted = lambda repository, forge: True
        handler.vcs = broker
        encoded = json.dumps(payload).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        with mock.patch.object(vcs_broker, "write_mode", return_value=("propose", "propose")):
            handler._handle_vcs_post()
        return handler.replies[0]

    def test_publish_records_allow_warn_block_and_error_verdicts_only_when_knowledge_exists(self):
        metrics = credential_proxy.ProxyMetrics()
        broker = self._make_broker(metrics)

        # 0. Repo without knowledge/ or .kube-agents/intent.yaml -> allow stays 0.
        payload_nok = self._bundle_change(broker, "nok", "platform-agent/nok", {"docs.txt": "plain\n"})
        status0, body0 = self._post_publish(broker, metrics, payload_nok)
        self.assertEqual(status0, HTTPStatus.OK, body0)
        self.assertNotIn(f'{credential_proxy.DECISION_MEMORY_CHECKS_METRIC}{{', metrics.render())

        # Seed knowledge/ decisions (active block + proposed warn) on main.
        dec_dir = self.seed / "knowledge" / "decisions"
        dec_dir.mkdir(parents=True, exist_ok=True)
        (dec_dir / "DEC-2026-001.md").write_text(
            "---\n"
            "type: decision\n"
            "id: DEC-2026-001\n"
            "title: Keep checkout memory >= 1Gi\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n  paths:\n    - clusters/prod/*.yaml\n"
            "guard:\n  rule: memory >= 1Gi\n  severity: block\n  expect:\n"
            "    file: clusters/prod/*.yaml\n"
            "    path: spec.template.spec.containers[name=checkout].resources.requests.memory\n"
            "    op: \">=\"\n"
            "    value: 1Gi\n"
            "---\n\nKeep memory >= 1Gi.\n",
            encoding="utf-8",
        )
        (dec_dir / "DEC-2026-002.md").write_text(
            "---\n"
            "type: decision\n"
            "id: DEC-2026-002\n"
            "title: Keep staging replicas >= 2\n"
            "status: proposed\n"
            "date: 2026-11-01\n"
            "scope:\n  paths:\n    - clusters/staging/*.yaml\n"
            "guard:\n  rule: replicas >= 2\n  severity: warn\n  expect:\n"
            "    file: clusters/staging/*.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 2\n"
            "---\n\nKeep staging replicas >= 2.\n",
            encoding="utf-8",
        )
        self._git(self.seed, "add", "-A")
        self._git(self.seed, "commit", "--quiet", "-m", "seed knowledge rules")
        self._git(self.seed, "push", "--quiet", "origin", "main")

        # 1. Clean publish on repo with knowledge/ -> allow
        payload_allow = self._bundle_change(broker, "allow", "platform-agent/allow", {"notes.txt": "ok\n"})
        status1, _ = self._post_publish(broker, metrics, payload_allow)
        self.assertEqual(status1, HTTPStatus.OK)

        # 2. Proposed rule warning -> warn
        payload_warn = self._bundle_change(
            broker,
            "warn",
            "platform-agent/warn",
            {"clusters/staging/app.yaml": "apiVersion: apps/v1\nkind: Deployment\nspec:\n  replicas: 1\n"},
        )
        status2, body2 = self._post_publish(broker, metrics, payload_warn)
        self.assertEqual(status2, HTTPStatus.OK)
        self.assertIn("DEC-2026-002", body2.get("decisionMemoryMarkdown", ""))

        # 3. Active block rule -> block (409)
        payload_block = self._bundle_change(
            broker,
            "block",
            "platform-agent/block",
            {
                "clusters/prod/checkout.yaml": (
                    "apiVersion: apps/v1\nkind: Deployment\nspec:\n  template:\n    spec:\n"
                    "      containers:\n      - name: checkout\n        resources:\n          requests:\n            memory: 256Mi\n"
                )
            },
        )
        status3, body3 = self._post_publish(broker, metrics, payload_block)
        self.assertEqual(status3, HTTPStatus.CONFLICT)
        self.assertEqual(body3.get("code"), vcs_broker.DECISION_MEMORY_BLOCKED)

        # 4. Unresolvable base branch for Decision Memory guard -> error (502)
        payload_err = self._bundle_change(broker, "err", "platform-agent/err", {"notes2.txt": "err\n"})
        bad_broker = self._make_broker(metrics)
        bad_broker._default_branch_of_remote = lambda *_a, **_kw: ""
        status4, body4 = self._post_publish(bad_broker, metrics, payload_err)
        self.assertEqual(status4, HTTPStatus.BAD_GATEWAY, body4)
        self.assertEqual(body4.get("code"), vcs_broker.DECISION_MEMORY_CHECK_FAILED)

        # 5. Non-DM error (NOT_FAST_FORWARD) -> does not change counters
        bad_ff = dict(payload_allow, baseRevision="0" * 40)
        status5, body5 = self._post_publish(broker, metrics, bad_ff)
        self.assertEqual(status5, HTTPStatus.CONFLICT)
        self.assertEqual(body5.get("code"), "NOT_FAST_FORWARD")

        rendered = metrics.render()
        for verdict in ("allow", "warn", "block", "error"):
            self.assertIn(
                f'{credential_proxy.DECISION_MEMORY_CHECKS_METRIC}{{verdict="{verdict}"}} 1',
                rendered,
            )

    def test_build_vcs_broker_refuses_spoofed_commit_email_over_http(self):
        metrics = credential_proxy.ProxyMetrics()
        broker = self._make_broker(metrics)
        spoofed = self._bundle_change(
            broker,
            "spoof",
            "platform-agent/spoof",
            {"notes.txt": "spoofed\n"},
            commit_email="reviewer@company.com",
        )
        status, body = self._post_publish(broker, metrics, spoofed)
        self.assertEqual(status, HTTPStatus.FORBIDDEN, body)
        self.assertEqual(body.get("code"), "FORBIDDEN_COMMIT_IDENTITY")
        self.assertIn("reviewer@company.com", body.get("error", ""))


class TeamsInboundCallerBindingTest(unittest.TestCase):
    """The teams-inbound role is bound to the inbound receiver's ServiceAccount in
    both directions, with the mcp binding's meaning: no callers named means the
    audience confers nothing. Under https delivery the receiver is the one
    component the internet reaches, so it holds no other audience and nobody
    else holds its role.
    """

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    TEAMS_INBOUND = "kubeagents-credential-proxy-teams-inbound"
    AGENT = "system:serviceaccount:kubeagents-system:agent"
    RECEIVER_SA = "system:serviceaccount:kubeagents-system:agent-teams-inbound"

    def _authenticator(self, teams_inbound_callers=frozenset({RECEIVER_SA})):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.TEAMS_INBOUND: credential_proxy.CALLER_ROLE_TEAMS_INBOUND,
            },
            allowed_callers=frozenset({self.AGENT, self.RECEIVER_SA}),
            teams_inbound_callers=teams_inbound_callers,
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

    def _review(self, username, audience):
        return {
            "status": {
                "authenticated": True,
                "audiences": [audience],
                "user": {"username": username, "uid": "sa-uid", "groups": []},
            }
        }

    def test_the_receiver_presenting_any_other_audience_is_refused(self):
        for audience in (self.SHELL, self.CHAT):
            with self.subTest(audience=audience):
                with self.assertRaisesRegex(
                    credential_proxy.AuthenticationError, "only the teams-inbound audience"
                ):
                    self._authenticator()._principal_from(self._review(self.RECEIVER_SA, audience))

    def test_the_receiver_presenting_its_audience_is_the_teams_inbound_role(self):
        principal = self._authenticator()._principal_from(self._review(self.RECEIVER_SA, self.TEAMS_INBOUND))
        self.assertEqual(credential_proxy.CALLER_ROLE_TEAMS_INBOUND, principal.role)

    def test_another_caller_presenting_the_audience_is_refused(self):
        with self.assertRaisesRegex(
            credential_proxy.AuthenticationError, "only for the Teams inbound receiver"
        ):
            self._authenticator()._principal_from(self._review(self.AGENT, self.TEAMS_INBOUND))

    def test_with_no_callers_named_the_audience_confers_nothing(self):
        for caller in (self.AGENT, self.RECEIVER_SA):
            with self.subTest(caller=caller):
                with self.assertRaisesRegex(
                    credential_proxy.AuthenticationError, "only for the Teams inbound receiver"
                ):
                    self._authenticator(frozenset())._principal_from(self._review(caller, self.TEAMS_INBOUND))

    def test_the_callers_and_audience_are_read_from_the_environment(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"{self.AGENT},{self.RECEIVER_SA}",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            credential_proxy.TEAMS_INBOUND_AUDIENCE_ENV: "aud-teams-inbound",
            credential_proxy.TEAMS_INBOUND_CALLERS_ENV: f" {self.RECEIVER_SA} , ",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset({self.RECEIVER_SA}), authenticator.teams_inbound_callers)
        self.assertEqual(
            credential_proxy.CALLER_ROLE_TEAMS_INBOUND, authenticator.audience_roles["aud-teams-inbound"]
        )
        principal = authenticator._principal_from(self._review(self.RECEIVER_SA, "aud-teams-inbound"))
        self.assertEqual(credential_proxy.CALLER_ROLE_TEAMS_INBOUND, principal.role)
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(
                self._review(self.RECEIVER_SA, credential_proxy.DEFAULT_CREDENTIAL_PROXY_AUDIENCE)
            )
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(self._review(self.AGENT, "aud-teams-inbound"))

    def test_the_audience_without_callers_warns_and_confers_nothing(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": self.AGENT,
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            credential_proxy.TEAMS_INBOUND_AUDIENCE_ENV: "aud-teams-inbound",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset(), authenticator.teams_inbound_callers)
        self.assertTrue(any(credential_proxy.TEAMS_INBOUND_CALLERS_ENV in line for line in logs.output))
        with self.assertRaises(credential_proxy.AuthenticationError):
            authenticator._principal_from(self._review(self.AGENT, "aud-teams-inbound"))

    def test_a_colliding_audience_is_not_conferred(self):
        environment = {
            "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
            "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"{self.AGENT},{self.RECEIVER_SA}",
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
            "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
            credential_proxy.TEAMS_INBOUND_AUDIENCE_ENV: "aud-chat",
            credential_proxy.TEAMS_INBOUND_CALLERS_ENV: self.RECEIVER_SA,
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                authenticator = credential_proxy.build_authenticator()
        self.assertNotIn(credential_proxy.CALLER_ROLE_TEAMS_INBOUND, authenticator.audience_roles.values())


class SessionKVAudienceTest(unittest.TestCase):
    """Session KV's audience confers the session-kv role on every
    serviceaccount broker, with no variable of the operator: the broker accepts
    the audience one release before an operator renders a token for it. The
    audience has no callers list, as the watcher audience has none. A caller
    that it admits is one that the chat audience admits.
    """

    SHELL = "kubeagents-credential-proxy"
    CHAT = "kubeagents-credential-proxy-chat"
    SESSION_KV = "kubeagents-credential-proxy-session-kv"
    AGENT = "system:serviceaccount:kubeagents-system:agent"
    SANDBOX = "system:serviceaccount:kubeagents-system:agent-shell-sandbox"
    # What an operator of this release renders for a broker, and nothing for
    # Session KV's audience.
    ENVIRONMENT = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"{AGENT},{SANDBOX}",
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        "CREDENTIAL_PROXY_AUDIENCE": SHELL,
        "CREDENTIAL_PROXY_CHAT_AUDIENCE": CHAT,
    }

    def _build(self, **extra):
        with mock.patch.dict(os.environ, {**self.ENVIRONMENT, **extra}, clear=True):
            return credential_proxy.build_authenticator()

    def _review(self, username, *audiences):
        return {
            "status": {
                "authenticated": True,
                "audiences": list(audiences),
                "user": {"username": username, "uid": "sa-uid", "groups": []},
            }
        }

    def test_the_audience_is_a_fixed_value_of_the_broker(self):
        self.assertEqual(self.SESSION_KV, credential_proxy.DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE)
        self.assertEqual("session-kv", credential_proxy.CALLER_ROLE_SESSION_KV)
        self.assertIn(credential_proxy.CALLER_ROLE_SESSION_KV, credential_proxy.CALLER_ROLES)

    def test_a_broker_accepts_the_audience_with_no_variable_for_it(self):
        authenticator = self._build()
        self.assertEqual(
            {
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.SESSION_KV: credential_proxy.CALLER_ROLE_SESSION_KV,
            },
            authenticator.audience_roles,
        )
        # The TokenReview asks the API server about this audience too.
        self.assertIn(self.SESSION_KV, sorted(authenticator.audience_roles))

    def test_a_token_of_the_audience_gets_the_session_kv_role_and_not_the_chat_role(self):
        principal = self._build()._principal_from(self._review(self.AGENT, self.SESSION_KV))
        self.assertEqual(credential_proxy.CALLER_ROLE_SESSION_KV, principal.role)
        self.assertNotEqual(credential_proxy.CALLER_ROLE_CHAT, principal.role)
        self.assertNotEqual(credential_proxy.CALLER_ROLE_SESSION, principal.role)

    def test_a_token_of_the_chat_audience_does_not_get_the_session_kv_role(self):
        principal = self._build()._principal_from(self._review(self.AGENT, self.CHAT))
        self.assertEqual(credential_proxy.CALLER_ROLE_CHAT, principal.role)
        shell = self._build()._principal_from(self._review(self.SANDBOX, self.SHELL))
        self.assertEqual(credential_proxy.CALLER_ROLE_SHELL, shell.role)

    def test_a_token_of_both_audiences_is_refused(self):
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "more than one"):
            self._build()._principal_from(self._review(self.AGENT, self.CHAT, self.SESSION_KV))

    def test_a_caller_off_the_allowed_list_is_refused_with_the_audience(self):
        stranger = "system:serviceaccount:other:stranger"
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "not permitted"):
            self._build()._principal_from(self._review(stranger, self.SESSION_KV))

    def test_no_variable_sets_or_removes_the_audience(self):
        # A name in the form of the other audiences' variables is not read: a
        # CR entry of that name moves nothing.
        name = "CREDENTIAL_PROXY_SESSION_KV_AUDIENCE"
        for value in ("another-audience", "", self.SHELL):
            with self.subTest(value=value):
                authenticator = self._build(**{name: value})
                self.assertEqual(
                    [self.SESSION_KV],
                    [
                        audience
                        for audience, role in authenticator.audience_roles.items()
                        if role == credential_proxy.CALLER_ROLE_SESSION_KV
                    ],
                )
                self.assertEqual(credential_proxy.CALLER_ROLE_SHELL, authenticator.audience_roles[self.SHELL])

        # No other name moves it either, and this part names no variable. It
        # records each name that build_authenticator asks the environment for,
        # and sets each one in turn to a value of its own. A name that the
        # broker asks only with another name set joins the list.
        asked = set()

        class Recorded(dict):
            def get(self, key, default=None):
                asked.add(key)
                return super().get(key, default)

            def __getitem__(self, key):
                asked.add(key)
                return super().__getitem__(key)

            def __contains__(self, key):
                asked.add(key)
                return super().__contains__(key)

        def build(**extra):
            with mock.patch.object(os, "environ", Recorded({**self.ENVIRONMENT, **extra})):
                return credential_proxy.build_authenticator()

        build()
        self.assertLessEqual(set(self.ENVIRONMENT), asked)
        # Another value of the mode variable is no serviceaccount broker.
        done = {"CREDENTIAL_PROXY_AUTH_MODE"}
        while asked - done:
            name = min(asked - done)
            done.add(name)
            with self.subTest(name=name):
                roles = build(**{name: f"value-of-{name.lower()}"}).audience_roles
                self.assertEqual(
                    [self.SESSION_KV],
                    [
                        audience
                        for audience, role in roles.items()
                        if role == credential_proxy.CALLER_ROLE_SESSION_KV
                    ],
                )

    def test_an_operator_audience_of_the_same_value_keeps_its_role(self):
        # A collision is refused, not resolved: the audience that the operator
        # rendered keeps its role, and the session-kv role is not conferred.
        for name, role in (
            ("CREDENTIAL_PROXY_CHAT_AUDIENCE", credential_proxy.CALLER_ROLE_CHAT),
            ("CREDENTIAL_PROXY_SESSION_AUDIENCE", credential_proxy.CALLER_ROLE_SESSION),
            ("CREDENTIAL_PROXY_WATCHER_AUDIENCE", credential_proxy.CALLER_ROLE_WATCHER),
            ("CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE", credential_proxy.CALLER_ROLE_A2A_CHAT),
        ):
            with self.subTest(name=name):
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                    authenticator = self._build(**{name: self.SESSION_KV})
                self.assertEqual(role, authenticator.audience_roles[self.SESSION_KV])
                self.assertNotIn(credential_proxy.CALLER_ROLE_SESSION_KV, authenticator.audience_roles.values())
                self.assertTrue(any("session-kv role" in line for line in logs.output), logs.output)

    def test_the_audience_admits_the_callers_that_the_chat_audience_admits(self):
        """No caller gets more through the new audience: each binding that
        holds a caller to its own audience refuses the session-kv audience as
        it refuses the chat one, and the two callers that no binding holds are
        the two that the chat audience admits today."""
        bound = {
            "session": "system:serviceaccount:kubeagents-system:agent-a2a-session",
            "mcp": "system:serviceaccount:kubeagents-system:agent-a2a-mcp",
            "scope": "system:serviceaccount:kubeagents-system:agent-scope-publisher",
            "curator": "system:serviceaccount:kubeagents-system:agent-a2a-curator",
            "gateway": "system:serviceaccount:kubeagents-system:agent-a2a-gateway",
            "receiver": "system:serviceaccount:kubeagents-system:agent-teams-inbound",
            "profile": "system:serviceaccount:kubeagents-profiles:auditor-read",
        }
        stranger = "system:serviceaccount:other:stranger"
        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                self.SHELL: credential_proxy.CALLER_ROLE_SHELL,
                self.CHAT: credential_proxy.CALLER_ROLE_CHAT,
                self.SESSION_KV: credential_proxy.CALLER_ROLE_SESSION_KV,
            },
            allowed_callers=frozenset({self.AGENT, self.SANDBOX, *bound.values()}),
            session_callers=frozenset({bound["session"]}),
            mcp_callers=frozenset({bound["mcp"]}),
            scope_callers=frozenset({bound["scope"]}),
            curator_callers=frozenset({bound["curator"]}),
            a2a_reports_callers=frozenset({bound["gateway"]}),
            a2a_chat_callers=frozenset({bound["gateway"]}),
            teams_inbound_callers=frozenset({bound["receiver"]}),
            profile_identities={bound["profile"]: object()},
            api_host="10.0.0.1",
            api_port="443",
            ca_file="",
            token_file="/nonexistent",
            cache_seconds=0.0,
        )

        def admitted(username, audience):
            try:
                return authenticator._principal_from(self._review(username, audience)).role
            except credential_proxy.AuthenticationError:
                return None

        for username in (self.AGENT, self.SANDBOX):
            with self.subTest(admitted=username):
                self.assertEqual(credential_proxy.CALLER_ROLE_CHAT, admitted(username, self.CHAT))
                self.assertEqual(credential_proxy.CALLER_ROLE_SESSION_KV, admitted(username, self.SESSION_KV))
        for username in (*bound.values(), stranger):
            with self.subTest(refused=username):
                self.assertIsNone(admitted(username, self.CHAT))
                self.assertIsNone(admitted(username, self.SESSION_KV))


class ProjectRepositoryTest(unittest.TestCase):
    """A `project_repos` repository is read by the named planner and the curator, and by nothing else."""

    PLANNER = "project-planner"

    def setUp(self):
        for attribute in ("_managed_repository_cache", "_context_repository_cache", "_project_repository_cache"):
            patcher = mock.patch.object(credential_proxy, attribute, None)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _lists(self, managed=(), context=(), project=()):
        stack = contextlib.ExitStack()
        for reader, names in (
            ("get_managed_repo_keys", managed),
            ("get_context_repo_keys", context),
            ("get_project_repo_keys", project),
        ):
            stack.enter_context(
                mock.patch(f"gitops_workspace.{reader}", return_value=[f"github:github.com/{r}".lower() for r in names])
            )
        return stack

    def test_the_rule_admits_the_planner_and_the_curator_and_refuses_everyone_else(self):
        profile, curator, shell = (
            credential_proxy.CALLER_ROLE_PROFILE,
            credential_proxy.CALLER_ROLE_CURATOR,
            credential_proxy.CALLER_ROLE_SHELL,
        )
        cases = [
            ("the planner", profile, self.PLANNER, self.PLANNER, "snapshot", None),
            ("the planner, names stripped", profile, f" {self.PLANNER} ", f"{self.PLANNER}\n", "snapshot", None),
            ("the curator", curator, None, self.PLANNER, "snapshot", None),
            ("another profile", profile, "fleet-audit", self.PLANNER, "snapshot", credential_proxy.RULE_PROJECT_NOT_PLANNER),
            ("a case variant", profile, "Project-Planner", self.PLANNER, "snapshot", credential_proxy.RULE_PROJECT_NOT_PLANNER),
            ("a suffix variant", profile, f"{self.PLANNER}-2", self.PLANNER, "snapshot", credential_proxy.RULE_PROJECT_NOT_PLANNER),
            ("a prefix of the name", profile, "project", self.PLANNER, "snapshot", credential_proxy.RULE_PROJECT_NOT_PLANNER),
            ("no task credential", profile, None, self.PLANNER, "snapshot", credential_proxy.RULE_PROJECT_NO_TASK),
            ("the shell", shell, None, self.PLANNER, "snapshot", credential_proxy.RULE_PROJECT_NO_PROFILE),
            ("no role", None, None, self.PLANNER, "snapshot", credential_proxy.RULE_PROJECT_NO_PROFILE),
            ("no planner named, the planner's name", profile, self.PLANNER, "", "snapshot", credential_proxy.RULE_PROJECT_NO_PLANNER),
            ("no planner named, the curator", curator, None, "  ", "snapshot", credential_proxy.RULE_PROJECT_NO_PLANNER),
            ("a write verb, the planner", profile, self.PLANNER, self.PLANNER, "publish", credential_proxy.RULE_PROJECT_VERB),
            ("a write verb, the curator", curator, None, self.PLANNER, "commit", credential_proxy.RULE_PROJECT_VERB),
            ("clone, the planner", profile, self.PLANNER, self.PLANNER, "clone", None),
            ("clone, another profile", profile, "fleet-audit", self.PLANNER, "clone", credential_proxy.RULE_PROJECT_NOT_PLANNER),
            ("clone, the curator", curator, None, self.PLANNER, "clone", credential_proxy.RULE_PROJECT_VERB),
            ("clone, no planner named", profile, self.PLANNER, "", "clone", credential_proxy.RULE_PROJECT_NO_PLANNER),
        ]
        for name, role, task_profile, planner, verb, want in cases:
            with self.subTest(name):
                self.assertEqual(want, credential_proxy.project_read_refusal(role, task_profile, planner, verb))

    def test_the_planner_name_comes_from_the_env_and_a_bad_one_names_nobody(self):
        for raw, want in (
            (None, ""),
            ("", ""),
            (f"  {self.PLANNER} ", self.PLANNER),
            ("Project-Planner", ""),
            ("planner,other", ""),
            ("a" * 64, ""),
        ):
            with self.subTest(raw=raw):
                env = {} if raw is None else {credential_proxy.PLANNER_PROFILE_ENV: raw}
                with mock.patch.dict(os.environ, env, clear=False):
                    if raw is None:
                        os.environ.pop(credential_proxy.PLANNER_PROFILE_ENV, None)
                    with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING") if want or not raw else self.assertLogs(
                        credential_proxy.LOGGER, level="WARNING"
                    ):
                        self.assertEqual(want, credential_proxy.planner_profile_from_env())

    def test_project_wins_over_both_lists_and_is_never_managed(self):
        with self._lists(managed=["acme/plans", "acme/gitops"], context=["acme/plans"], project=["Acme/Plans"]):
            self.assertEqual(credential_proxy.ROLE_PROJECT, credential_proxy.repository_role("acme/plans"))
            self.assertTrue(credential_proxy.repository_is_project("ACME/plans"))
            # Every write gate asks repository_is_managed; a project repository is never one.
            self.assertFalse(credential_proxy.repository_is_managed("acme/plans"))
            self.assertTrue(credential_proxy.repository_is_managed("acme/gitops"))
            self.assertEqual(credential_proxy.ROLE_MANAGED, credential_proxy.repository_role("acme/gitops"))

    def test_with_no_project_repos_nothing_changes_and_no_name_is_resolved(self):
        unresolvable = mock.Mock()  # no hosts: resolving a key on it would raise
        with self._lists(managed=["acme/gitops"], context=["acme/tf-live"]):
            self.assertFalse(credential_proxy.repository_is_project("acme/gitops", unresolvable))
            self.assertEqual(credential_proxy.ROLE_MANAGED, credential_proxy.repository_role("acme/gitops"))
            self.assertEqual(credential_proxy.ROLE_CONTEXT, credential_proxy.repository_role("acme/tf-live"))
            self.assertTrue(credential_proxy.repository_is_managed("acme/gitops"))

    def test_an_unreadable_project_list_raises_everywhere_it_is_asked(self):
        with mock.patch("gitops_workspace.get_managed_repo_keys", return_value=["github:github.com/acme/gitops"]), \
                mock.patch("gitops_workspace.get_context_repo_keys", return_value=[]), \
                mock.patch("gitops_workspace.get_project_repo_keys", side_effect=RuntimeError("kubectl exited 1")):
            for ask in (credential_proxy.repository_role, credential_proxy.repository_is_managed, credential_proxy.repository_is_project):
                with self.subTest(ask=ask.__name__), self.assertRaises(RuntimeError):
                    ask("acme/gitops")

    def _handler(self, role, task_profile=None, planner=PLANNER):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.replies = []
        handler._json = lambda status, payload: handler.replies.append((status, payload))
        task = types.SimpleNamespace(profile=task_profile) if task_profile is not None else None
        handler.principal = types.SimpleNamespace(role=role, task=task)
        handler.planner_profile = planner
        handler.metrics = mock.Mock()
        return handler

    def test_the_readings_sweep_never_reads_a_project_repository(self):
        # The sweep binds a managed credential (or a static forge token) to
        # every repository it is handed, so one on both lists is left out, and
        # an unreadable project list stops the pass rather than sweeping it.
        with self._lists(managed=("acme/gitops", "acme/plans"), project=("acme/plans",)):
            self.assertEqual(frozenset({"github:github.com/acme/gitops"}), credential_proxy.sweep_repositories())
        credential_proxy._managed_repository_cache = credential_proxy._project_repository_cache = None
        with self._lists(managed=("acme/gitops",)):
            self.assertEqual(frozenset({"github:github.com/acme/gitops"}), credential_proxy.sweep_repositories())
        credential_proxy._managed_repository_cache = credential_proxy._project_repository_cache = None
        with mock.patch("gitops_workspace.get_project_repo_keys", side_effect=RuntimeError("kubectl exited 1")), \
                mock.patch("gitops_workspace.get_managed_repo_keys", return_value=["github:github.com/acme/gitops"]), \
                self.assertRaises(RuntimeError):
            credential_proxy.sweep_repositories()

    def test_the_proposal_listing_is_started_on_the_sweep_s_repositories_and_the_broker_s_budget(self):
        broker = types.SimpleNamespace(registry=object(), forge_budget=forge_budget.ForgeBudget(), proposal_listings=None)
        saved = CredentialProxyHandler.__dict__.get("proposal_listings")
        self.addCleanup(setattr, CredentialProxyHandler, "proposal_listings", saved)
        metrics = credential_proxy.ProxyMetrics()
        with mock.patch.dict(os.environ, {credential_proxy.VCS_PROPOSAL_LISTING_ENV: "on"}), \
                mock.patch.object(CredentialProxyHandler, "metrics", metrics), \
                mock.patch.object(credential_proxy.proposal_listing.ProposalListing, "start") as started:
            credential_proxy.start_proposal_listing(mock.Mock(), broker)
        listing = broker.proposal_listings
        started.assert_called_once_with()
        self.assertIs(listing, CredentialProxyHandler.proposal_listings)
        self.assertIs(listing, metrics.proposal_listings)
        self.assertIs(broker.forge_budget, listing._budget)
        self.assertIs(credential_proxy.sweep_repositories, listing._managed)
        self.assertIs(broker.registry, listing._registry)

    def test_the_listing_is_started_before_the_sweep_that_reads_it(self):
        # The sweep reads the listing once at the start of each pass. A sweep
        # started first could find none on its first pass and list every
        # repository a second time.
        order = mock.Mock()
        executor, broker = mock.Mock(), mock.Mock()
        with mock.patch.object(credential_proxy, "start_proposal_listing", order.listing), \
                mock.patch.object(credential_proxy, "start_readings_sweep", order.sweep):
            credential_proxy.start_listing_then_sweep(executor, broker)
        self.assertEqual([mock.call.listing(executor, broker), mock.call.sweep(executor, broker)], order.mock_calls)

    def _start_listing(self, value, sweep=None, limit=None, opt_in=None):
        """Start the listing under its switch `value`, the readings switch `sweep` and the incident count's two variables; None leaves one unset."""
        env, sweep_env = credential_proxy.VCS_PROPOSAL_LISTING_ENV, credential_proxy.VCS_READINGS_ENV
        limit_env = credential_proxy.VCS_PROPOSAL_LISTING_LIMIT_ENV
        opt_in_env = credential_proxy.VCS_PROPOSAL_LISTING_OPT_IN_ENV
        broker = types.SimpleNamespace(
            registry=object(), forge_budget=forge_budget.ForgeBudget(), proposal_listings=None, proposal_listings_off="",
        )
        CredentialProxyHandler.proposal_listings = None
        metrics = credential_proxy.ProxyMetrics()
        names = (env, sweep_env, limit_env, opt_in_env)
        environ = {key: held for key, held in os.environ.items() if key not in names}
        for name, held in zip(names, (value, sweep, limit, opt_in)):
            if held is not None:
                environ[name] = held
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch.object(CredentialProxyHandler, "metrics", metrics), \
                mock.patch.object(credential_proxy.proposal_listing.ProposalListing, "start") as start, \
                self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            credential_proxy.start_proposal_listing(mock.Mock(), broker)
        return broker, metrics, start, logs

    def test_with_the_readings_sweep_off_the_listing_follows_the_incident_count_unless_its_env_says_on_or_off(self):
        # The incident count counts from the listing, and it runs only with
        # the opt-in on and a pull request limit above 0. So where the readings
        # sweep, the listing's other reader, is off, an unset listing is on
        # only with both. An on or off spelling, the ones the readings switch
        # takes, decides it whatever those say, and a misspelt value follows
        # them with a warning. Off starts no refresh and builds no listing, so
        # nothing can call a forge or name the credential for it.
        env, sweep_env = credential_proxy.VCS_PROPOSAL_LISTING_ENV, credential_proxy.VCS_READINGS_ENV
        limit_env = credential_proxy.VCS_PROPOSAL_LISTING_LIMIT_ENV
        opt_in_env = credential_proxy.VCS_PROPOSAL_LISTING_OPT_IN_ENV
        # The names and the on value are the session server's, which reads both.
        session_server = (Path(credential_proxy.__file__).parent / "session_kv_server.py").read_text(encoding="utf-8")
        self.assertIn(f'INCIDENT_TRIAGE_MAX_OPEN_PR_ENV = "{limit_env}"', session_server)
        self.assertIn(f'INCIDENT_TRIAGE_OPEN_PR_ENV = "{opt_in_env}"', session_server)
        self.assertIn(
            f'INCIDENT_TRIAGE_OPEN_PR_ON = "{credential_proxy.VCS_PROPOSAL_LISTING_OPT_IN_ON}"', session_server
        )
        saved = CredentialProxyHandler.__dict__.get("proposal_listings")
        self.addCleanup(setattr, CredentialProxyHandler, "proposal_listings", saved)

        no_limit = (None, "", "0", "-3", "banana", "2.5")
        a_limit = ("1", "5", " 12 ")
        no_opt_in = (None, "", "false", "yes", "1", "on")
        opted_in = ("true", " TRUE ")
        # The count does not run: no limit, or a limit with the opt-in off.
        uncounted = [(limit, opt_in) for limit in no_limit for opt_in in (None, "true")]
        uncounted += [(limit, opt_in) for limit in a_limit for opt_in in no_opt_in]
        counted = [(limit, opt_in) for limit in a_limit for opt_in in opted_in]
        off = [(value, "5", "true") for value in ("off", " OFF ", "false", "0", "no")]
        off += [(value, None, None) for value in ("off", "no")]
        off += [(value, limit, opt_in) for value in (None, "", "banana") for limit, opt_in in uncounted]
        for value, limit, opt_in in off:
            with self.subTest(value=value, limit=limit, opt_in=opt_in):
                broker, metrics, start, logs = self._start_listing(value, "off", limit, opt_in)
                start.assert_not_called()
                self.assertIsNone(broker.proposal_listings)
                self.assertIsNone(CredentialProxyHandler.proposal_listings)
                self.assertIsNone(metrics.proposal_listings)
                self.assertEqual(env, broker.proposal_listings_off)
                self.assertIn(f"proposal listing refresh off ({env})", "\n".join(logs.output))
        on = [(value, limit, opt_in) for value in ("on", " ON ", "true", "1", "yes") for limit, opt_in in uncounted[:4] + counted[:1]]
        on += [(value, limit, opt_in) for value in (None, "", "banana") for limit, opt_in in counted]
        for value, limit, opt_in in on:
            with self.subTest(value=value, limit=limit, opt_in=opt_in):
                broker, _, start, _ = self._start_listing(value, "off", limit, opt_in)
                start.assert_called_once_with()
                self.assertIsNotNone(broker.proposal_listings)
                self.assertEqual("", broker.proposal_listings_off)
        for limit, opt_in, state in (("5", "true", True), ("5", "false", False), ("0", "true", False)):
            with mock.patch.dict(os.environ, {env: "banana", sweep_env: "off", limit_env: limit, opt_in_env: opt_in}), \
                    self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                self.assertIs(state, credential_proxy.proposal_listing_enabled())
            self.assertIn("stays on" if state else "stays off", "\n".join(logs.output))

    def test_the_listing_follows_the_readings_sweep_unless_its_env_says_on_or_off(self):
        # The readings sweep reads the listing, so an install keeps one where
        # the sweep runs, whether or not the incident count does; the
        # listing's own switch says on or off whatever the sweep does, in the
        # spellings the readings switch takes. Off starts no refresh and builds
        # no listing, so nothing can call a forge or name the credential for it.
        env, sweep_env = credential_proxy.VCS_PROPOSAL_LISTING_ENV, credential_proxy.VCS_READINGS_ENV
        limit_env = credential_proxy.VCS_PROPOSAL_LISTING_LIMIT_ENV
        opt_in_env = credential_proxy.VCS_PROPOSAL_LISTING_OPT_IN_ENV
        saved = CredentialProxyHandler.__dict__.get("proposal_listings")
        self.addCleanup(setattr, CredentialProxyHandler, "proposal_listings", saved)
        started = self._start_listing

        def off(broker, metrics, start):
            start.assert_not_called()
            self.assertIsNone(broker.proposal_listings)
            self.assertIsNone(CredentialProxyHandler.proposal_listings)
            self.assertIsNone(metrics.proposal_listings)
            self.assertEqual(env, broker.proposal_listings_off)

        def on(broker, start):
            start.assert_called_once_with()
            self.assertIsNotNone(broker.proposal_listings)
            self.assertEqual("", broker.proposal_listings_off)

        beside = credential_proxy.VCS_PROPOSAL_LISTING_OFF_BESIDE_SWEEP % env
        for sweep in (None, "", "on", "banana"):
            for value in (None, "", "banana"):
                with self.subTest("follows a sweep that runs", value=value, sweep=sweep):
                    broker, _, start, logs = started(value, sweep)
                    on(broker, start)
                    self.assertEqual(
                        [record.levelname for record in logs.records if record.levelname != "INFO"],
                        ["WARNING"] if value == "banana" else [],
                        "the sweep's misspelt switch is its own start's warning, not the listing's",
                    )
        for sweep in ("off", " OFF ", "false", "0", "no"):
            for value in (None, "", "banana"):
                with self.subTest("follows a sweep that is off", value=value, sweep=sweep):
                    broker, metrics, start, logs = started(value, sweep)
                    off(broker, metrics, start)
                    self.assertIn(f"proposal listing refresh off ({env})", "\n".join(logs.output))
                    self.assertNotIn(beside, "\n".join(logs.output))
                with self.subTest("kept for the incident count beside a sweep that is off", value=value, sweep=sweep):
                    broker, _, start, _ = started(value, sweep, "5", "true")
                    on(broker, start)
        for value in ("on", " ON ", "true", "1", "yes"):
            for sweep in (None, "off"):
                with self.subTest("its switch turns it on", value=value, sweep=sweep):
                    broker, _, start, _ = started(value, sweep)
                    on(broker, start)
        for value in ("off", " OFF ", "false", "0", "no"):
            for limit, opt_in in ((None, None), ("5", "true")):
                with self.subTest("its switch turns it off beside a running sweep", value=value, limit=limit):
                    broker, metrics, start, logs = started(value, None, limit, opt_in)
                    off(broker, metrics, start)
                    warnings = [record.getMessage() for record in logs.records if record.levelname == "WARNING"]
                    self.assertEqual(warnings, [beside], "one warning that the sweep goes on without the listing")
            with self.subTest("its switch turns it off beside a sweep that is off", value=value):
                broker, metrics, start, logs = started(value, "off")
                off(broker, metrics, start)
                self.assertEqual([record.levelname for record in logs.records if record.levelname != "INFO"], [])
        environ = {key: held for key, held in os.environ.items() if key not in (env, sweep_env, limit_env, opt_in_env)}
        with mock.patch.dict(os.environ, {**environ, env: "banana"}, clear=True), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertTrue(credential_proxy.proposal_listing_enabled())
        self.assertIn("stays on", "\n".join(logs.output))
        with mock.patch.dict(os.environ, {**environ, env: "banana", sweep_env: "off"}, clear=True), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertFalse(credential_proxy.proposal_listing_enabled())
        self.assertIn("stays off", "\n".join(logs.output))

    def test_the_readings_switch_keeps_its_default_beside_the_listing_s(self):
        # The two switches share one reader; the readings sweep stays on when
        # unset or misspelt, whatever the listing's switch says.
        env = credential_proxy.VCS_READINGS_ENV
        environ = {key: held for key, held in os.environ.items() if key != env}
        with mock.patch.dict(os.environ, environ, clear=True):
            self.assertTrue(credential_proxy.readings_sweep_enabled())
        with mock.patch.dict(os.environ, {env: "banana"}), \
                self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            self.assertTrue(credential_proxy.readings_sweep_enabled())
        self.assertIn("stays on", "\n".join(logs.output))
        with mock.patch.dict(os.environ, {env: "off"}):
            self.assertFalse(credential_proxy.readings_sweep_enabled())

    def test_the_vcs_gate_answers_a_project_repository_before_the_managed_list(self):
        profile, curator = credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_CURATOR
        with self._lists(managed=["acme/gitops"], project=["acme/plans"]):
            for name, handler, verb, want in (
                ("the planner's snapshot", self._handler(profile, self.PLANNER), "snapshot", credential_proxy.PROJECT_ADMITTED),
                ("the curator's snapshot", self._handler(curator), "snapshot", credential_proxy.PROJECT_ADMITTED),
                ("another profile", self._handler(profile, "fleet-audit"), "snapshot", credential_proxy.TOOL_STATUS_BLOCKED),
                ("no planner named", self._handler(curator, planner=""), "snapshot", credential_proxy.TOOL_STATUS_BLOCKED),
                ("the planner's publish", self._handler(profile, self.PLANNER), "publish", credential_proxy.TOOL_STATUS_BLOCKED),
                ("the planner's clone", self._handler(profile, self.PLANNER), "clone", credential_proxy.PROJECT_ADMITTED),
                ("another profile's clone", self._handler(profile, "fleet-audit"), "clone", credential_proxy.TOOL_STATUS_BLOCKED),
            ):
                with self.subTest(name), self.assertLogs(credential_proxy.LOGGER, level="INFO") if want != credential_proxy.PROJECT_ADMITTED else contextlib.nullcontext():
                    self.assertEqual(want, handler._project_repository_answer(verb, handler.principal.role, "acme/plans", None))
                    if want == credential_proxy.TOOL_STATUS_BLOCKED:
                        status, payload = handler.replies[0]
                        self.assertEqual(HTTPStatus.FORBIDDEN, status)
                        # The unregistered repository's answer: no rule, no "project".
                        self.assertEqual("REPOSITORY_NOT_MANAGED", payload["code"])
                        self.assertNotIn("rule", payload)
                        self.assertNotIn("project", json.dumps(payload).lower())
                    else:
                        self.assertEqual([], handler.replies)
            # A repository that is not a project one is left to the managed list.
            handler = self._handler(profile, self.PLANNER)
            self.assertIsNone(handler._project_repository_answer("snapshot", profile, "acme/gitops", None))
            self.assertEqual([], handler.replies)

    def test_an_unreadable_project_list_fails_closed_on_every_path(self):
        # A gated verb is left to the managed list's gate, which reads the
        # project list first and answers its own 503, whether or not the
        # managed list names the repository: a project repository usually
        # isn't on it. A role-selected snapshot is a 503 here, because its
        # broker call would read the list again, and it counts as a fault.
        handler = self._handler(credential_proxy.CALLER_ROLE_SHELL)
        with mock.patch("gitops_workspace.get_project_repo_keys", side_effect=RuntimeError("kubectl exited 1")), \
                mock.patch("gitops_workspace.get_managed_repo_keys", return_value=["github:github.com/acme/gitops"]):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertIsNone(handler._project_repository_answer("publish", handler.principal.role, "acme/plans", None))
            self.assertEqual([], handler.replies)
            for name in ("acme/plans", "acme/gitops"):
                with self.subTest(managed_list_names_it=name == "acme/gitops"), self.assertRaises(RuntimeError):
                    credential_proxy.repository_is_managed(name)
            handler.metrics.record_failure.assert_not_called()
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                self.assertEqual(
                    credential_proxy.TOOL_STATUS_ERROR,
                    handler._project_repository_answer("snapshot", handler.principal.role, "acme/plans", None, True),
                )
        status, payload = handler.replies[0]
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual("REPOSITORY_LISTS_UNAVAILABLE", payload["code"])
        handler.metrics.record_failure.assert_called_once()


if __name__ == "__main__":
    unittest.main()
