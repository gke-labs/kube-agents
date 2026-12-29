"""Unit tests for gitops_workspace — the leased clone every skill writes in.

Run:
  python3 -m unittest discover -s agents/platform/scripts -p 'test_gitops_workspace.py' -v

Stdlib only, matching the other agent-script tests. The clone/fetch/reset path
is driven through the injected runner, except where a recorded runner would make
a test vacuous: `git clean -fd` deletes nothing when it is only recorded, so the
test that the audit's untracked manifests survive a reattach runs real git
against a local bare repository.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gitops_workspace  # noqa: E402
import no_live_kubectl  # noqa: E402
import vcs_client  # noqa: E402

LEASE = "compliance-audit"


def setUpModule():
    # in_operator_pod() keys on the real /etc/gitops, and in the pod a test's
    # own GITOPS_STATE_PATH is then ignored. Keep every test off the host's
    # mount; TestReadersIgnoreWorkerSources points it at a temp dir of its own.
    global _NO_MOUNT, _NO_KUBECTL
    _NO_MOUNT = patch("gitops_workspace.GITOPS_STATE_DIR", "/nonexistent/kube-agents-test/etc-gitops")
    _NO_MOUNT.start()
    # No test here reaches a cluster: a read of the state ConfigMap that a test
    # leaves unstubbed is unreadable, and any other kubectl found on PATH fails
    # the module.
    _NO_KUBECTL = no_live_kubectl.install()


def tearDownModule():
    _NO_MOUNT.stop()
    _NO_KUBECTL.uninstall()


class TestNoLiveKubectl(unittest.TestCase):
    def test_no_test_in_this_module_can_reach_a_cluster(self):
        no_live_kubectl.assert_in_force(self, _NO_KUBECTL)


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.root = self.tmp_path / "gitops"
        self.calls = []
        # Resolved once per clone and memoised; a temp path is unique per test,
        # but clearing keeps a rename or a reused fixture from leaking an answer.
        gitops_workspace.forget_base_branch()
        self.addCleanup(gitops_workspace.forget_base_branch)
        # No broker unless a test stands one up: the base lookup asks the
        # broker whenever CREDENTIAL_PROXY_URL names one, and a developer who
        # exports it would otherwise send these tests over the network.
        env = patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        # What the remote advertises, in the shape `git symbolic-ref --short`
        # prints it. Tests that model a `master` fleet reassign this.
        self.origin_head = "origin/main"

    def runner(self, cmd, *, cwd=None, check=True):
        self.calls.append(list(cmd))
        if cmd[:2] == ["git", "clone"]:
            (Path(cmd[-1]) / ".git").mkdir(parents=True, exist_ok=True)
        if cmd[1:2] == ["symbolic-ref"]:
            if not self.origin_head:
                return CompletedProcess(cmd, 1, "", "")
            return CompletedProcess(cmd, 0, self.origin_head + "\n", "")
        return CompletedProcess(cmd, 0, "", "")

    def ensure(self, repo="acme/fleet", **kwargs):
        kwargs.setdefault("lease", LEASE)
        kwargs.setdefault("root", self.root)
        return gitops_workspace.ensure_workspace(repo, self.runner, **kwargs)


# --------------------------------------------------------------------------- #
# Where the clone goes — one per lease, so agents stop sharing one tree
# --------------------------------------------------------------------------- #


class TestWorkspacePath(WorkspaceTestCase):
    def test_the_path_carries_the_lease_and_the_repository(self):
        self.assertEqual(
            gitops_workspace.workspace_path("acme/fleet", self.root, lease=LEASE),
            self.root / LEASE / "acme__fleet",
        )

    def test_two_leases_never_share_a_working_tree(self):
        # The whole point. Before leases this returned one path for the pod, and
        # `submit-suggestion` branched inside a running audit's clone.
        first = gitops_workspace.workspace_path("acme/fleet", self.root, lease="audit")
        second = gitops_workspace.workspace_path("acme/fleet", self.root, lease="t_99")
        self.assertNotEqual(first, second)

    def test_a_malformed_repository_is_refused(self):
        for repo in ("fleet", "", "acme/"):
            with self.subTest(repo=repo):
                with self.assertRaises(ValueError):
                    gitops_workspace.workspace_path(repo, self.root, lease=LEASE)

    def test_a_lease_cannot_climb_out_of_the_root(self):
        # The lease reaches this module from an env var and, for
        # submit-suggestion, from an agent-supplied flag. Traversal must be
        # impossible rather than merely unlikely: either the id sanitises down
        # to one harmless segment, or it is refused outright.
        for lease in ("../../etc", "a/../..", "/etc", "..", "."):
            with self.subTest(lease=lease):
                try:
                    target = gitops_workspace.workspace_path(
                        "acme/fleet", self.root, lease=lease
                    )
                except ValueError:
                    continue
                self.assertEqual(target.parent.parent, self.root)
                self.assertNotIn("..", target.parts)

    def test_an_empty_lease_is_refused_rather_than_defaulted(self):
        # Silently falling back to a shared default here would put every
        # caller with a bad id back in one tree — the exact bug.
        for lease in ("", "   ", "...", "///", None):
            with self.subTest(lease=lease):
                with self.assertRaises(ValueError):
                    gitops_workspace.sanitize_lease(lease)


class TestLeaseId(WorkspaceTestCase):
    def test_an_explicit_lease_wins(self):
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_from_env"}):
            self.assertEqual(gitops_workspace.lease_id("t_explicit"), "t_explicit")

    def test_the_kanban_task_is_the_default(self):
        # Every dispatcher-spawned worker has this pinned, and it is exactly the
        # granularity wanted: one card, one unit of work, one tree.
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_751ffb70"}):
            self.assertEqual(gitops_workspace.lease_id(), "t_751ffb70")

    def test_the_session_id_is_the_fallback(self):
        with patch.dict(
            os.environ, {"HERMES_KANBAN_TASK": "", "HERMES_SESSION_ID": "s-42"}
        ):
            self.assertEqual(gitops_workspace.lease_id(), "s-42")

    def test_no_identity_still_yields_an_isolated_lease(self):
        # Not recoverable by a later process, but still nobody else's tree —
        # which is the property that matters.
        with patch.dict(
            os.environ, {"HERMES_KANBAN_TASK": "", "HERMES_SESSION_ID": ""}
        ):
            first = gitops_workspace.lease_id()
            second = gitops_workspace.lease_id()
        self.assertTrue(first.startswith("adhoc-"))
        self.assertNotEqual(first, second)


# --------------------------------------------------------------------------- #
# The clone itself
# --------------------------------------------------------------------------- #


class TestEnsureWorkspace(WorkspaceTestCase):
    def test_the_first_run_clones_and_lands_on_main(self):
        target = self.ensure()
        self.assertTrue((target / ".git").is_dir())
        self.assertEqual(self.calls[0][:2], ["git", "clone"])
        self.assertIn(["git", "checkout", "-B", "main", "origin/main"], self.calls)

    def test_a_later_run_fetches_instead_of_cloning(self):
        self.ensure()
        self.calls.clear()
        self.ensure()
        self.assertFalse([c for c in self.calls if c[:2] == ["git", "clone"]])
        self.assertIn(["git", "fetch", "--quiet", "--prune", "origin"], self.calls)

    def test_a_second_lease_clones_again_rather_than_reusing(self):
        self.ensure(lease="audit-one")
        self.calls.clear()
        self.ensure(lease="audit-two")
        self.assertEqual(self.calls[0][:2], ["git", "clone"])

    def test_a_half_finished_clone_is_cleared_rather_than_blocking_forever(self):
        target = gitops_workspace.workspace_path("acme/fleet", self.root, lease=LEASE)
        (target / "leftover").mkdir(parents=True)
        self.ensure()
        self.assertFalse((target / "leftover").exists())
        self.assertTrue((target / ".git").is_dir())

    def test_a_clone_that_produced_no_tree_raises(self):
        def dead(cmd, *, cwd=None, check=True):
            return CompletedProcess(cmd, 0, "", "")

        with self.assertRaises(RuntimeError):
            gitops_workspace.ensure_workspace(
                "acme/fleet", dead, lease=LEASE, root=self.root
            )

    def test_the_working_tree_is_reset_before_use(self):
        self.ensure()
        joined = [" ".join(c) for c in self.calls]
        self.assertIn("git reset --hard --quiet", joined)
        self.assertIn("git clean -fdq", joined)

    def test_reset_false_fetches_but_scrubs_nothing(self):
        # `finish` reattaches to a tree that already holds the audit's
        # remediation manifests, untracked. A clean here deletes every one of
        # them and the run then reports each fix as a file the model forgot.
        self.ensure()
        self.calls.clear()
        self.ensure(reset=False)
        joined = [" ".join(c) for c in self.calls]
        self.assertIn("git fetch --quiet --prune origin", joined)
        self.assertNotIn("git clean -fdq", joined)
        self.assertNotIn("git reset --hard --quiet", joined)
        self.assertFalse([c for c in self.calls if c[:2] == ["git", "checkout"]])

    def test_reset_false_still_clones_when_there_is_nothing_to_preserve(self):
        target = self.ensure(reset=False)
        self.assertEqual(self.calls[0][:2], ["git", "clone"])
        self.assertTrue((target / ".git").is_dir())

    def test_the_clone_runs_from_the_lease_directory(self):
        # Not the shared root. `git clone` is the one mutating-ish verb the
        # credential proxy lets through unleased, and it only stays safe because
        # it runs one directory above a tree that does not exist yet.
        self.ensure()
        clone = next(c for c in self.calls if c[:2] == ["git", "clone"])
        self.assertEqual(Path(clone[-1]).parent, self.root / LEASE)

    def test_an_untracked_manifest_survives_a_real_reattach(self):
        """The mocked runner cannot see this one, so run real git.

        `git clean -fd` on the way into `finish` is invisible to a recorded
        runner: nothing actually deletes anything, so the fixture the test
        wrote is still on disk and the assertion passes on code that would
        wipe the tree in production.
        """
        if shutil.which("git") is None:  # pragma: no cover - git is always present
            self.skipTest("git is not on PATH")

        def real(cmd, *, cwd=None, check=True):
            return subprocess.run(
                cmd, cwd=cwd, check=check, capture_output=True, text=True
            )

        origin = seed_origin(self.tmp_path)

        target = gitops_workspace.ensure_workspace(
            "acme/fleet", real, lease=LEASE, root=self.root, remote_url=str(origin)
        )
        manifest = target / "clusters/prod/netpol.yaml"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("kind: NetworkPolicy\n", encoding="utf-8")

        gitops_workspace.ensure_workspace(
            "acme/fleet",
            real,
            lease=LEASE,
            root=self.root,
            remote_url=str(origin),
            reset=False,
        )
        self.assertTrue(manifest.is_file(), "finish deleted the fix it was about to open")

        gitops_workspace.ensure_workspace(
            "acme/fleet",
            real,
            lease=LEASE,
            root=self.root,
            remote_url=str(origin),
            reset=True,
        )
        self.assertFalse(manifest.exists(), "start must hand the audit a clean tree")

    def test_the_identity_is_repository_local_never_global(self):
        target = gitops_workspace.workspace_path("acme/fleet", self.root, lease=LEASE)
        gitops_workspace.configure_identity(target, self.runner)
        self.assertTrue(self.calls)
        for call in self.calls:
            self.assertNotIn("--global", call)
        self.assertEqual(self.calls[0][:3], ["git", "config", "user.name"])


class TestEnsureScratchWorkspace(WorkspaceTestCase):
    """The same lease, with no clone in it.

    What the broker paths hand the agent. Two things have to hold at
    once and they pull in opposite directions: there must be no `.git` here,
    and the lease bookkeeping — the path, the marker, the reaper — has to be
    the same as the clone path's, because `start` and `finish` find each other
    by that path and the reaper is what stops abandoned trees accumulating.
    """

    def scratch(self, repo="acme/fleet", **kwargs):
        kwargs.setdefault("lease", LEASE)
        kwargs.setdefault("root", self.root)
        return gitops_workspace.ensure_scratch_workspace(repo, **kwargs)

    def test_it_hands_back_a_directory_with_no_repository_in_it(self):
        target = self.scratch()
        self.assertTrue(target.is_dir())
        self.assertFalse((target / ".git").exists())

    def test_it_runs_no_git_at_all(self):
        # Not an incidental property. This function takes no runner precisely
        # so that there is nowhere for a git call to be added later without
        # someone noticing; the signature is the assertion and this is the
        # regression test for it.
        with patch.object(gitops_workspace, "subprocess") as forbidden:
            self.scratch()
        forbidden.run.assert_not_called()

    def test_the_path_is_the_one_the_clone_path_would_have_used(self):
        # `start` and `finish` are separate processes and exchange no state, so
        # a scratch tree at a different path is a `finish` that finds none of
        # the manifests `start`'s agent wrote.
        self.assertEqual(
            self.scratch(),
            gitops_workspace.workspace_path("acme/fleet", self.root, lease=LEASE),
        )

    def test_it_stamps_the_lease_marker(self):
        target = self.scratch(owner="fleet-audit:compliance-audit")
        record = gitops_workspace.read_lease(target.parent)
        self.assertEqual(record["lease"], LEASE)
        self.assertEqual(record["repo"], "acme/fleet")
        self.assertEqual(record["owner"], "fleet-audit:compliance-audit")

    def test_it_reaps_abandoned_leases_on_the_way_in(self):
        stale = gitops_workspace.lease_dir(self.root, "t_gone")
        gitops_workspace.write_lease(stale, "t_gone", "acme/fleet")
        marker = stale / gitops_workspace.LEASE_FILENAME
        old = time.time() - 30 * 24 * 3600
        os.utime(marker, (old, old))

        self.scratch()
        self.assertFalse(stale.exists())

    def test_reset_empties_the_tree_and_the_default_leaves_it_alone(self):
        target = self.scratch()
        manifest = target / "clusters/prod/netpol.yaml"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("kind: NetworkPolicy\n", encoding="utf-8")

        self.scratch(reset=False)
        self.assertTrue(manifest.is_file(), "finish deleted the fix it was about to send")

        self.scratch(reset=True)
        self.assertFalse(manifest.exists(), "start must hand the audit a clean tree")

    def test_a_clone_left_by_the_other_mode_is_not_deleted_mid_stream(self):
        """A fleet that arms the broker between `start` and `finish`.

        `start` cloned, the agent wrote its manifests into the clone, and then
        `finish` came back in content mode and found a `.git` here. Clearing it
        would take the manifests with it — the same data loss `reset=False`
        exists to prevent on the clone path. Nothing here runs git, so the
        leftover `.git` is inert for the one run it survives.
        """
        target = self.ensure()
        manifest = target / "clusters/prod/netpol.yaml"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("kind: NetworkPolicy\n", encoding="utf-8")

        self.assertEqual(self.scratch(reset=False), target)
        self.assertTrue(manifest.is_file())

    def test_a_lease_cannot_climb_out_of_the_root(self):
        # Same rule as the clone path, asserted separately because this is a
        # second entry point into the same lease layout.
        for lease in ("../../etc", "a/../..", "/etc", "..", "."):
            with self.subTest(lease=lease):
                try:
                    target = self.scratch(lease=lease)
                except ValueError:
                    continue
                self.assertEqual(target.parent.parent, self.root)

    def test_a_malformed_repository_is_refused(self):
        for repo in ("fleet", "", "acme/"):
            with self.subTest(repo=repo):
                with self.assertRaises(ValueError):
                    self.scratch(repo)


class TestWorkspaceLock(WorkspaceTestCase):
    def test_the_lock_is_best_effort_not_a_reason_to_skip_the_audit(self):
        # A read-only or absent PVC must cost a retry, not the day's audit.
        with gitops_workspace.workspace_lock("/proc/nonexistent/gitops"):
            pass

    def test_the_lock_serialises_and_releases(self):
        with gitops_workspace.workspace_lock(self.root):
            pass
        with gitops_workspace.workspace_lock(self.root):
            pass

    def test_the_lock_is_released_before_the_caller_does_its_work(self):
        """Nothing may hold the root lock across a clone, a fetch or an audit.

        Holding it there is what the lease layout replaced: a ten-minute audit
        must not queue an interactive provisioning request behind it. Re-entering
        the lock from inside the runner would deadlock if `ensure_workspace`
        still held it.
        """
        entered = []

        def reentrant(cmd, *, cwd=None, check=True):
            with gitops_workspace.workspace_lock(self.root):
                entered.append(cmd[:2])
            return self.runner(cmd, cwd=cwd, check=check)

        gitops_workspace.ensure_workspace(
            "acme/fleet", reentrant, lease=LEASE, root=self.root
        )
        self.assertIn(["git", "clone"], entered)


# --------------------------------------------------------------------------- #
# The lease marker — who holds the tree, and when it may be reclaimed
# --------------------------------------------------------------------------- #


class TestLeaseMarker(WorkspaceTestCase):
    def holder(self, lease=LEASE):
        return self.root / lease

    def test_ensure_stamps_a_marker_the_proxy_can_find(self):
        target = self.ensure()
        record = gitops_workspace.read_lease(target.parent)
        self.assertEqual(record["lease"], LEASE)
        self.assertEqual(record["repo"], "acme/fleet")

    def test_refreshing_moves_the_clock_but_keeps_the_start_time(self):
        gitops_workspace.write_lease(self.holder(), LEASE, "acme/fleet")
        first = gitops_workspace.read_lease(self.holder())
        marker = self.holder() / gitops_workspace.LEASE_FILENAME
        os.utime(marker, (time.time() - 7200, time.time() - 7200))

        gitops_workspace.write_lease(self.holder(), LEASE, "acme/fleet")
        second = gitops_workspace.read_lease(self.holder())
        self.assertEqual(first["created_at"], second["created_at"])
        self.assertGreater(marker.stat().st_mtime, time.time() - 60)

    def test_the_stamps_read_the_same_clock_as_time_time(self):
        # `time.gmtime()` with no argument reads the coarse C clock, which can
        # trail `time.time()` by a second right after a second boundary. The
        # fleet audit compares `refreshed_at` with an in-flight note stamped
        # from `time.time()`, so the marker has to read that clock and no other.
        with patch("time.time", return_value=1_000_000_000.0):
            record = gitops_workspace.write_lease(self.holder(), LEASE, "acme/fleet")
        self.assertEqual(record["created_at"], "2001-09-09T01:46:40Z")
        self.assertEqual(record["refreshed_at"], "2001-09-09T01:46:40Z")

    def test_unreadable_and_malformed_markers_read_as_absent(self):
        self.holder().mkdir(parents=True)
        self.assertIsNone(gitops_workspace.read_lease(self.holder()))
        (self.holder() / gitops_workspace.LEASE_FILENAME).write_text("{oops", "utf-8")
        self.assertIsNone(gitops_workspace.read_lease(self.holder()))
        (self.holder() / gitops_workspace.LEASE_FILENAME).write_text("[]", "utf-8")
        self.assertIsNone(gitops_workspace.read_lease(self.holder()))

    def test_a_foreign_lease_is_refused(self):
        # The check the credential proxy cannot make: it sees that a push is
        # inside *some* lease, never whose.
        target = self.ensure(lease="audit-one")
        with self.assertRaises(PermissionError) as caught:
            gitops_workspace.assert_lease_owner(target, "t_someone_else")
        self.assertIn("audit-one", str(caught.exception))

    def test_an_unleased_directory_is_refused(self):
        loose = self.tmp_path / "profile" / "acme__fleet"
        loose.mkdir(parents=True)
        with self.assertRaises(PermissionError):
            gitops_workspace.assert_lease_owner(loose, LEASE)

    def test_our_own_lease_is_allowed(self):
        target = self.ensure()
        self.assertEqual(
            gitops_workspace.assert_lease_owner(target, LEASE)["lease"], LEASE
        )

    def test_a_subdirectory_of_our_own_tree_is_allowed(self):
        # `submit --workspace` defaults to os.getcwd(), and an agent that has
        # `cd`'d in to write a manifest reports the subdirectory. The credential
        # proxy walks ancestors for exactly this reason, so a check here that
        # only looked one level up would refuse a push the proxy allows.
        target = self.ensure()
        deep = target / "clusters" / "prod"
        deep.mkdir(parents=True)
        self.assertEqual(
            gitops_workspace.assert_lease_owner(deep, LEASE)["lease"], LEASE
        )

    def test_a_subdirectory_of_someone_else_tree_is_still_refused(self):
        # The walk must not turn the ownership check into a formality.
        target = self.ensure(lease="audit-one")
        deep = target / "clusters" / "prod"
        deep.mkdir(parents=True)
        with self.assertRaises(PermissionError) as caught:
            gitops_workspace.assert_lease_owner(deep, "t_someone_else")
        self.assertIn("audit-one", str(caught.exception))


# --------------------------------------------------------------------------- #
# Where the root is — `agentHome` moves it, and the proxy moves with it
# --------------------------------------------------------------------------- #


class TestAgentHome(WorkspaceTestCase):
    def test_the_default_is_the_operator_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(gitops_workspace.agent_home(), "/opt/data")
            self.assertEqual(gitops_workspace.default_root(), "/opt/data/gitops")

    def test_a_custom_agent_home_moves_the_root(self):
        with patch.dict(os.environ, {"PLATFORM_AGENT_HOME": "/srv/agent/"}, clear=True):
            self.assertEqual(gitops_workspace.agent_home(), "/srv/agent")
            self.assertEqual(gitops_workspace.default_root(), "/srv/agent/gitops")

    def test_the_root_defaults_are_resolved_per_call_not_at_import(self):
        # The signatures take None rather than a constant evaluated at import,
        # so a test — or a process that learns its home late — is not stuck with
        # whatever the environment said when the module first loaded.
        with patch.dict(os.environ, {"PLATFORM_AGENT_HOME": "/srv/agent"}, clear=True):
            self.assertEqual(
                gitops_workspace.workspace_path("acme/fleet", lease=LEASE),
                Path("/srv/agent/gitops") / LEASE / "acme__fleet",
            )


# --------------------------------------------------------------------------- #
# Which branch a pull request targets — not every fleet calls its trunk `main`
# --------------------------------------------------------------------------- #


class TestResolveBaseBranch(WorkspaceTestCase):
    def resolve(self, workspace=None):
        return gitops_workspace.resolve_base_branch(
            workspace if workspace is not None else self.tmp_path, self.runner
        )

    def test_the_remote_default_is_used(self):
        self.assertEqual(self.resolve(), "main")

    def test_a_master_fleet_is_not_forced_onto_main(self):
        # The bug this closes: `origin/main` does not resolve on this
        # repository, so every remediation checkout failed and the audit
        # reported the fix it could not push as one the model never wrote.
        self.origin_head = "origin/master"
        self.assertEqual(self.resolve(), "master")

    def broker(self, pinned=None, *, raises=None):
        """Stand up a broker that pins `pinned` (repository -> base).

        Answers `capabilities` the way the credential broker does: a
        `baseBranch` per repository, None for one it pins nothing for. With
        `pinned=None` the field is absent, which is the answer of a broker
        older than it. `raises` is a refusal every call gets instead.
        """
        asked = []

        def call(verb, payload):
            self.assertEqual(verb, "capabilities")
            asked.append(payload["repository"])
            if raises:
                raise raises
            answer = {"forge": "github", "repo": payload["repository"], "verbs": []}
            if pinned is not None:
                answer["baseBranch"] = pinned.get(payload["repository"])
            return answer

        for patcher in (
            patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8765"}),
            patch.object(vcs_client, "call", call),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return asked

    def resolve_repo(self, repository="acme/fleet"):
        return gitops_workspace.resolve_base_branch(self.tmp_path, self.runner, repository)

    def test_the_base_the_broker_pins_wins_over_the_remote(self):
        # A repository whose default branch is not the branch the fleet deploys
        # from. Nothing observable here would say so; the operator's
        # configuration, answered by the broker, does.
        self.origin_head = "origin/main"
        asked = self.broker({"acme/fleet": "release"})
        self.assertEqual(self.resolve_repo(), "release")
        self.assertEqual(asked, ["acme/fleet"])
        self.assertFalse([c for c in self.calls if c[1:2] == ["symbolic-ref"]])

    def test_the_pinned_base_wins_with_no_clone_yet(self):
        self.broker({"acme/fleet": "release"})
        self.assertEqual(
            gitops_workspace.resolve_base_branch(None, self.runner, "acme/fleet"),
            "release",
        )

    def test_a_base_exported_in_the_sandbox_is_ignored(self):
        # The agent owns this environment. The variables a session once
        # exported to steer the base are not read, with a broker or without.
        exported = {"GITOPS_BASE_BRANCH": "main", "CREDENTIAL_PROXY_BASE_BRANCH": "main"}
        self.origin_head = "origin/master"
        with patch.dict(os.environ, exported):
            self.assertEqual(self.resolve_repo(), "master")
            self.assertEqual(self.resolve(), "master")
        gitops_workspace.forget_base_branch()
        self.broker({"acme/fleet": "release"})
        with patch.dict(os.environ, exported):
            self.assertEqual(self.resolve_repo(), "release")

    def test_a_repository_the_broker_does_not_pin_reads_its_remote(self):
        # Per repository: a context repository is never put on the GitOps
        # repository's branch.
        self.origin_head = "origin/trunk"
        self.broker({"acme/fleet": "release"})
        self.assertEqual(self.resolve_repo("acme/context"), "trunk")

    def test_a_broker_older_than_the_field_falls_back_to_the_remote(self):
        self.origin_head = "origin/master"
        self.broker()
        self.assertEqual(self.resolve_repo(), "master")

    def test_a_broker_without_the_route_falls_back_to_the_remote(self):
        self.origin_head = "origin/master"
        self.broker(
            raises=vcs_client.VcsError(
                "old", code=vcs_client.BROKER_ROUTE_UNSUPPORTED
            )
        )
        self.assertEqual(self.resolve_repo(), "master")

    def test_no_broker_falls_back_to_the_remote_then_main(self):
        self.origin_head = "origin/master"
        self.assertEqual(self.resolve_repo(), "master")
        gitops_workspace.forget_base_branch()
        self.origin_head = ""
        self.assertEqual(self.resolve_repo(), "main")
        self.assertEqual(
            gitops_workspace.resolve_base_branch(None, self.runner, "acme/fleet"), "main"
        )

    def test_a_broker_that_refuses_is_not_read_as_pinning_nothing(self):
        self.broker(raises=vcs_client.VcsError("down", code="FORGE_UNAVAILABLE"))
        with self.assertRaises(vcs_client.VcsError):
            self.resolve_repo()

    def test_the_broker_is_asked_once_per_repository(self):
        asked = self.broker({"acme/fleet": "release"})
        self.resolve_repo()
        self.resolve_repo()
        self.resolve_repo("acme/context")
        self.resolve_repo("acme/context")
        self.assertEqual(asked, ["acme/fleet", "acme/context"])

    def test_ensure_workspace_checks_out_the_pinned_base(self):
        self.origin_head = "origin/main"
        self.broker({"acme/fleet": "release"})
        self.ensure()
        self.assertIn(
            ["git", "checkout", "-B", "release", "origin/release"], self.calls
        )

    def test_no_clone_yet_falls_back_without_running_git(self):
        self.assertEqual(
            gitops_workspace.resolve_base_branch(None, self.runner), "main"
        )
        self.assertEqual(self.calls, [])

    def test_an_absent_origin_head_is_re_asked_then_defaulted(self):
        # A clone made before this module started asking, or a remote that
        # changed its default afterwards, leaves the ref missing.
        self.origin_head = ""
        self.assertEqual(self.resolve(), "main")
        self.assertIn(
            ["git", "remote", "set-head", "origin", "--auto"], self.calls
        )

    def test_set_head_repairing_the_ref_is_believed(self):
        calls = []

        def runner(cmd, *, cwd=None, check=True):
            calls.append(list(cmd))
            if cmd[1:2] == ["symbolic-ref"]:
                if ["git", "remote", "set-head", "origin", "--auto"] in calls:
                    return CompletedProcess(cmd, 0, "origin/trunk\n", "")
                return CompletedProcess(cmd, 1, "", "")
            return CompletedProcess(cmd, 0, "", "")

        self.assertEqual(
            gitops_workspace.resolve_base_branch(self.tmp_path, runner), "trunk"
        )

    def test_the_answer_is_asked_for_once_per_clone(self):
        self.resolve()
        before = len(self.calls)
        self.resolve()
        self.assertEqual(len(self.calls), before)

    def test_ensure_workspace_checks_out_what_the_remote_advertises(self):
        self.origin_head = "origin/master"
        self.ensure()
        self.assertIn(
            ["git", "checkout", "-B", "master", "origin/master"], self.calls
        )

    def test_an_explicit_base_branch_still_wins(self):
        self.origin_head = "origin/master"
        self.ensure(base_branch="develop")
        self.assertIn(
            ["git", "checkout", "-B", "develop", "origin/develop"], self.calls
        )

    def test_a_real_master_repository_is_detected(self):
        """Driven through real git, because the ref this reads is git's own.

        A recorded runner proves only that the module parses whatever it is
        handed. Whether `git clone` leaves `refs/remotes/origin/HEAD` pointing
        at the remote's default — which is the entire premise — can only be
        settled by git.
        """
        if shutil.which("git") is None:  # pragma: no cover - git is always present
            self.skipTest("git is not on PATH")

        def real(cmd, *, cwd=None, check=True):
            return subprocess.run(
                cmd, cwd=cwd, check=check, capture_output=True, text=True
            )

        origin = seed_origin(self.tmp_path, branch="master")
        target = gitops_workspace.ensure_workspace(
            "acme/fleet", real, lease=LEASE, root=self.root, remote_url=str(origin)
        )
        self.assertEqual(gitops_workspace.resolve_base_branch(target, real), "master")
        head = real(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(target), check=True
        )
        self.assertEqual(head.stdout.strip(), "master")

    def test_a_real_empty_repository_raises_gitops_repo_empty(self):
        if shutil.which("git") is None:  # pragma: no cover
            self.skipTest("git is not on PATH")

        def real(cmd, *, cwd=None, check=True):
            return subprocess.run(
                cmd, cwd=cwd, check=check, capture_output=True, text=True
            )

        origin = seed_empty_origin(self.tmp_path, branch="main")
        with self.assertRaises(gitops_workspace.GitOpsRepoEmpty) as ctx:
            gitops_workspace.ensure_workspace(
                "acme/fleet", real, lease=LEASE, root=self.root, remote_url=str(origin), reset=True
            )
        self.assertIn("has no commits on any branch", str(ctx.exception))

    def test_ensure_workspace_raises_gitops_repo_empty_on_unborn_remote(self):
        def runner(cmd, *, cwd=None, check=True):
            self.calls.append(list(cmd))
            if cmd[:2] == ["git", "clone"]:
                (Path(cmd[-1]) / ".git").mkdir(parents=True, exist_ok=True)
            if cmd[1:2] == ["symbolic-ref"]:
                return CompletedProcess(cmd, 1, "", "")
            if cmd[1:3] == ["rev-parse", "--verify"]:
                return CompletedProcess(cmd, 1, "", "")
            if cmd[1:3] == ["rev-list", "-n"]:
                return CompletedProcess(cmd, 0, "", "")
            return CompletedProcess(cmd, 0, "", "")

        with self.assertRaises(gitops_workspace.GitOpsRepoEmpty) as ctx:
            gitops_workspace.ensure_workspace(
                "acme/fleet", runner, lease=LEASE, root=self.root, reset=True
            )
        self.assertIn("has no commits on any branch", str(ctx.exception))

    def test_ensure_workspace_raises_runtime_error_when_branch_missing_but_repo_has_commits(self):
        def runner(cmd, *, cwd=None, check=True):
            self.calls.append(list(cmd))
            if cmd[:2] == ["git", "clone"]:
                (Path(cmd[-1]) / ".git").mkdir(parents=True, exist_ok=True)
            if cmd[1:2] == ["symbolic-ref"]:
                return CompletedProcess(cmd, 0, "origin/main\n", "")
            if cmd[1:3] == ["rev-parse", "--verify"]:
                return CompletedProcess(cmd, 1, "", "")
            if cmd[1:3] == ["rev-list", "-n"]:
                return CompletedProcess(cmd, 0, "abc12345\n", "")
            return CompletedProcess(cmd, 0, "", "")

        with self.assertRaises(RuntimeError) as ctx:
            gitops_workspace.ensure_workspace(
                "acme/fleet", runner, lease=LEASE, root=self.root, reset=True
            )
        self.assertIn("has no remote branch origin/main", str(ctx.exception))


class TestReaper(WorkspaceTestCase):
    def age(self, path, hours):
        marker = path / gitops_workspace.LEASE_FILENAME
        stamp = time.time() - hours * 3600
        os.utime(marker, (stamp, stamp))

    def test_an_abandoned_lease_is_reclaimed(self):
        stale = self.ensure(lease="dead-worker").parent
        self.age(stale, 48)
        removed = gitops_workspace.reap_stale_leases(self.root)
        self.assertEqual(removed, ["dead-worker"])
        self.assertFalse(stale.exists())

    def test_a_live_lease_is_left_alone(self):
        fresh = self.ensure(lease="working").parent
        self.assertEqual(gitops_workspace.reap_stale_leases(self.root), [])
        self.assertTrue(fresh.exists())

    def test_the_caller_own_lease_is_never_reaped_however_old(self):
        # `ensure_workspace` reaps before it refreshes, so without this a run
        # that straddles the TTL would delete the tree it is about to use.
        mine = self.ensure(lease="mine").parent
        self.age(mine, 999)
        self.assertEqual(
            gitops_workspace.reap_stale_leases(self.root, keep={"mine"}), []
        )
        self.assertTrue(mine.exists())

    def test_only_directories_holding_a_marker_are_touched(self):
        # The flat clone from before leases existed, plus anything a human left
        # under the root. Old and unreferenced is not the same as reapable.
        legacy = self.root / "acme__fleet"
        (legacy / ".git").mkdir(parents=True)
        os.utime(legacy, (time.time() - 999 * 3600,) * 2)
        (self.root / ".lock").write_text("", encoding="utf-8")

        gitops_workspace.reap_stale_leases(self.root)
        self.assertTrue(legacy.exists())

    def test_a_zero_ttl_disables_reaping_entirely(self):
        stale = self.ensure(lease="dead-worker").parent
        self.age(stale, 999)
        self.assertEqual(
            gitops_workspace.reap_stale_leases(self.root, ttl_hours=0), []
        )
        self.assertTrue(stale.exists())

    def test_the_ttl_is_operator_overridable(self):
        stale = self.ensure(lease="dead-worker").parent
        self.age(stale, 2)
        with patch.dict(os.environ, {"GITOPS_LEASE_TTL_HOURS": "1"}):
            self.assertEqual(
                gitops_workspace.reap_stale_leases(self.root), ["dead-worker"]
            )
        self.assertFalse(stale.exists())

    def test_an_unparsable_ttl_falls_back_rather_than_crashing(self):
        with patch.dict(os.environ, {"GITOPS_LEASE_TTL_HOURS": "soon"}):
            self.assertEqual(
                gitops_workspace.lease_ttl_hours(),
                gitops_workspace.DEFAULT_LEASE_TTL_HOURS,
            )

    def test_an_absent_root_is_not_an_error(self):
        self.assertEqual(gitops_workspace.reap_stale_leases(self.root / "nope"), [])

    def test_ensure_reaps_on_the_way_in(self):
        stale = self.ensure(lease="dead-worker").parent
        self.age(stale, 48)
        self.ensure(lease="alive")
        self.assertFalse(stale.exists())


# --------------------------------------------------------------------------- #
# Which repository — the one source that works before anything is cloned
# --------------------------------------------------------------------------- #


class TestResolveRepo(WorkspaceTestCase):
    def test_configmap_resolution_succeeds(self):
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout='{"data": {"managed_repos": "[{\\"type\\": \\"github\\", \\"url\\": \\"https://github.com/acme/from-configmap\\"}]"}}',
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_cm):
            self.assertEqual(gitops_workspace.resolve_repo(), "acme/from-configmap")

    def test_configmap_full_url_resolution_succeeds(self):
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout='{"data": {"managed_repos": "[{\\"type\\": \\"github\\", \\"url\\": \\"https://github.com/acme/from-url\\"}]"}}',
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_cm):
            self.assertEqual(gitops_workspace.resolve_repo(), "acme/from-url")

    def test_it_falls_back_to_the_git_remote(self):
        module = type(sys)("github_token_refresh")
        # `cwd=None`, the real signature of `get_current_git_repo`: the
        # workspace branch of `resolve_repo` calls it as `(cwd=...)` inside a
        # bare `except Exception: pass`, so a zero-arg stub raising TypeError
        # there would be swallowed and this fallback reached for a reason other
        # than the one it exercises. That branch is not taken here, but the
        # stub should not be what decides that.
        module.get_current_git_repo = lambda cwd=None: "acme/from-remote"
        with patch("gitops_workspace.get_managed_repos", return_value=[]), patch.dict(sys.modules, {"github_token_refresh": module}):
            self.assertEqual(
                gitops_workspace.resolve_repo(),
                "acme/from-remote",
            )

    def test_raises_when_configmap_read_fails(self):
        with patch("gitops_workspace.get_managed_repos", side_effect=RuntimeError("kubectl failed: Forbidden")):
            with self.assertRaises(RuntimeError) as ctx:
                gitops_workspace.resolve_repo()
            self.assertIn("kubectl failed: Forbidden", str(ctx.exception))

    def test_get_managed_repo_entries_parses_structured_json(self):
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout='{"data": {"managed_repos": "[{\\"type\\": \\"github\\", \\"url\\": \\"https://github.com/acme/repo1\\"}, {\\"type\\": \\"gitlab\\", \\"url\\": \\"https://gitlab.com/acme/repo2\\"}]"}}',
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_cm):
            self.assertEqual(
                gitops_workspace.get_managed_repo_entries(),
                [
                    {"type": "github", "url": "https://github.com/acme/repo1"},
                    {"type": "gitlab", "url": "https://gitlab.com/acme/repo2"},
                ],
            )
            self.assertEqual(
                gitops_workspace.get_managed_github_repos(),
                ["acme/repo1"],
            )

    def test_get_managed_repo_entries_reads_from_mounted_file(self):
        state_file = self.tmp_path / "managed_repos"
        state_file.write_text(
            json.dumps([
                {"type": "github", "url": "https://github.com/acme/file-repo1"},
                {"type": "gitlab", "url": "https://gitlab.com/acme/file-repo2"},
            ]),
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            self.assertEqual(
                gitops_workspace.get_managed_repo_entries(),
                [
                    {"type": "github", "url": "https://github.com/acme/file-repo1"},
                    {"type": "gitlab", "url": "https://gitlab.com/acme/file-repo2"},
                ],
            )
            self.assertEqual(
                gitops_workspace.get_managed_github_repos(),
                ["acme/file-repo1"],
            )
            mock_run.assert_not_called()

    def test_get_managed_repo_entries_handles_empty_mounted_file(self):
        state_file = self.tmp_path / "managed_repos_empty"
        state_file.write_text("   \n", encoding="utf-8")
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            self.assertEqual(gitops_workspace.get_managed_repo_entries(), [])
            self.assertEqual(gitops_workspace.get_managed_github_repos(), [])
            mock_run.assert_not_called()

    def test_get_managed_repo_entries_handles_invalid_json_in_file(self):
        state_file = self.tmp_path / "managed_repos_invalid"
        state_file.write_text("not-json", encoding="utf-8")
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            self.assertEqual(gitops_workspace.get_managed_repo_entries(), [])
            mock_run.assert_not_called()

    def test_get_managed_repo_entries_handles_malformed_json_list_in_file(self):
        state_file = self.tmp_path / "managed_repos_malformed_list"
        state_file.write_text("[invalid-json-content", encoding="utf-8")
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            self.assertEqual(gitops_workspace.get_managed_repo_entries(), [])
            mock_run.assert_not_called()

    def test_get_managed_repo_entries_treats_a_mounted_dir_with_no_key_as_empty(self):
        mount = self.tmp_path / "gitops-mount"
        mount.mkdir()
        state_file = mount / "managed_repos"
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            self.assertEqual(gitops_workspace.get_managed_repo_entries(), [])
            self.assertEqual(gitops_workspace.get_managed_github_repos(), [])
            mock_run.assert_not_called()

    def test_get_managed_repo_entries_falls_back_when_the_mount_is_absent(self):
        state_file = self.tmp_path / "no-such-mount" / "managed_repos"
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout='{"data": {"managed_repos": "[{\\"type\\": \\"github\\", \\"url\\": \\"https://github.com/acme/repo1\\"}]"}}',
            stderr="",
        )
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run", return_value=fake_cm) as mock_run:
            self.assertEqual(
                gitops_workspace.get_managed_github_repos(),
                ["acme/repo1"],
            )
            mock_run.assert_called_once()

    def test_get_managed_repo_entries_bounds_the_kubectl_fallback(self):
        state_file = self.tmp_path / "no-such-mount" / "managed_repos"
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired(["kubectl"], 30)
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.get_managed_repo_entries()
            self.assertIn("Timed out", str(caught.exception))
            self.assertEqual(
                mock_run.call_args.kwargs["timeout"],
                gitops_workspace.GITOPS_STATE_READ_TIMEOUT_SECONDS,
            )


class TestReadersIgnoreWorkerSources(WorkspaceTestCase):
    """gke-labs/kube-agents#2989: in the pod, the registered list is the
    operator's mount and nothing a worker can write.

    The shape from the issue: an install with no repository registered, a
    worker that wrote its own state file under the agent home and pointed
    GITOPS_STATE_PATH at it, and a `git init` with an origin in its cwd.
    """

    DUMMY = "https://github.com/gke-labs/kube-agents-gitops-dummy"

    def setUp(self):
        super().setUp()
        self.mount = self.tmp_path / "etc-gitops"
        self.mount.mkdir()
        mount = patch("gitops_workspace.GITOPS_STATE_DIR", str(self.mount))
        mount.start()
        self.addCleanup(mount.stop)
        home = self.tmp_path / "opt-data" / "profiles" / "platform"
        home.mkdir(parents=True)
        self.planted = home / "dummy-gitops-state"
        self.planted.write_text(json.dumps([{"type": "github", "url": self.DUMMY}]), encoding="utf-8")
        self.cwd_origin = type(sys)("github_token_refresh")
        self.cwd_origin.get_current_git_repo = lambda cwd=None: "gke-labs/kube-agents-gitops-dummy"

    def register(self, url):
        (self.mount / "managed_repos").write_text(json.dumps([{"type": "github", "url": url}]), encoding="utf-8")

    def test_a_state_file_under_the_agent_home_is_not_the_list(self):
        self.register("https://github.com/acme/fleet")
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.planted)}), patch("subprocess.run") as run:
            self.assertEqual(gitops_workspace.get_managed_github_repos(), ["acme/fleet"])
            run.assert_not_called()

    def test_dot_dot_out_of_the_mount_is_not_the_list(self):
        self.register("https://github.com/acme/fleet")
        escape = self.mount / ".." / "opt-data" / "profiles" / "platform" / "dummy-gitops-state"
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(escape)}), patch("subprocess.run") as run:
            self.assertEqual(gitops_workspace.get_managed_github_repos(), ["acme/fleet"])
            run.assert_not_called()

    def test_a_path_under_the_mount_that_does_not_exist_never_reaches_kubectl(self):
        # Otherwise the fallback reads a ConfigMap, namespace and context the
        # worker's environment names.
        self.register("https://github.com/acme/fleet")
        env = {"GITOPS_STATE_PATH": str(self.mount / "x" / "managed_repos"),
               "GITOPS_STATE_CONFIGMAP": "planted", "KUBE_DEFAULT_NAMESPACE": "elsewhere"}
        with patch.dict(os.environ, env), patch("subprocess.run") as run:
            self.assertEqual(gitops_workspace.get_managed_github_repos(), ["acme/fleet"])
            run.assert_not_called()

    def test_a_sibling_key_is_not_the_managed_list(self):
        self.register("https://github.com/acme/fleet")
        (self.mount / "context_repos").write_text(
            json.dumps([{"type": "github", "url": "https://github.com/acme/docs"}]), encoding="utf-8")
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.mount / "context_repos")}):
            self.assertEqual(gitops_workspace.get_managed_github_repos(), ["acme/fleet"])

    def test_an_unreadable_mounted_list_is_unreadable_not_a_kubectl_read(self):
        self.register("https://github.com/acme/fleet")
        with patch.object(Path, "read_text", side_effect=PermissionError("denied")), \
                patch("subprocess.run") as run:
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.get_managed_repo_entries()
            run.assert_not_called()
        self.assertIsInstance(caught.exception.__cause__, PermissionError)

    def test_the_operators_unusable_marker_on_the_mount_is_refused_not_read_as_no_forge(self):
        # A profile worker mounts the operator's copy of the state, where a
        # managed_repos value the operator can't use is replaced by this text
        # (profileWorkerUnusableRepos in k8s-operator's agentprofile_pool.go).
        # The reader refuses it as it refuses the source's value on a
        # platform pod, never reading it as no forge.
        (self.mount / "managed_repos").write_text(
            "unusable: the operator could not copy this list from the gitops-state ConfigMap", encoding="utf-8")
        self.assertTrue(gitops_workspace.managed_repos_registered())
        with patch.dict(sys.modules, {"github_token_refresh": self.cwd_origin}):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.resolve_repo()
        self.assertIn("cannot use", str(caught.exception))

    def test_the_report_publish_repository_refuses_what_it_cannot_use(self):
        # The report store key's repository (the broker's
        # report_publish_repository_for rule), read fail-closed: only a blank
        # or empty list is no_forge.
        state = self.mount / "managed_repos"
        for text in ("", "[]"):
            with self.subTest(no_forge=text):
                state.write_text(text, encoding="utf-8")
                self.assertIsNone(gitops_workspace.report_publish_repository())
        for name, text in (
            ("the operator's marker", "unusable: the operator could not copy this list from the gitops-state ConfigMap"),
            ("not a list", '{"type": "github"}'),
            ("an unserved forge", json.dumps([{"type": "gogs", "url": "https://gogs.example.com/acme/fleet"}])),
        ):
            with self.subTest(refused=name):
                state.write_text(text, encoding="utf-8")
                with self.assertRaises(RuntimeError) as caught:
                    gitops_workspace.report_publish_repository()
                self.assertIn("cannot use", str(caught.exception))
        self.register("https://github.com/acme/fleet")
        self.assertEqual("acme/fleet", gitops_workspace.report_publish_repository())
        state.write_text(json.dumps([
            {"type": "github", "url": "https://github.com/acme/fleet"},
            {"type": "github", "url": "https://github.com/acme/infra"},
        ]), encoding="utf-8")
        self.assertIsNone(gitops_workspace.report_publish_repository())
        (self.mount / "gitops_repo").write_text(
            json.dumps({"type": "github", "url": "https://github.com/acme/infra"}), encoding="utf-8")
        self.assertEqual("acme/infra", gitops_workspace.report_publish_repository())
        with patch.object(gitops_workspace, "_read_state_text", side_effect=lambda key: (
                state.read_text(encoding="utf-8") if key == gitops_workspace.MANAGED_REPOS_KEY
                else (_ for _ in ()).throw(RuntimeError("unreadable")))):
            with self.assertRaises(RuntimeError):
                gitops_workspace.report_publish_repository()

    def test_a_registered_entry_this_image_cannot_use_is_not_called_unregistered(self):
        (self.mount / "managed_repos").write_text(
            json.dumps([{"type": "gogs", "url": "https://gogs.example.com/acme/fleet"}]), encoding="utf-8")
        with patch.dict(sys.modules, {"github_token_refresh": self.cwd_origin}):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.resolve_repo()
        self.assertIn("cannot use", str(caught.exception))
        self.assertNotIn("no repository is registered", str(caught.exception))
        # Self-contained: an entry with no type is skipped with no warning at all.
        self.assertNotIn("warning above", str(caught.exception))
        (self.mount / "managed_repos").write_text(
            json.dumps([{"url": "https://github.com/acme/fleet"}]), encoding="utf-8")
        with patch.dict(sys.modules, {"github_token_refresh": self.cwd_origin}):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.resolve_repo()
        self.assertIn("{type, url}", str(caught.exception))

    def test_the_ignored_variable_is_logged_once(self):
        self.register("https://github.com/acme/fleet")
        gitops_workspace._IGNORED_STATE_PATHS.clear()
        self.addCleanup(gitops_workspace._IGNORED_STATE_PATHS.clear)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.planted)}), \
                self.assertLogs("gitops_workspace", level="WARNING") as logs:
            gitops_workspace.get_managed_github_repos()
            gitops_workspace.resolve_repo()
        self.assertEqual(len(logs.records), 1)
        self.assertIn(str(self.planted), logs.output[0])

    def test_the_operators_path_and_its_sibling_keys_still_read(self):
        self.register("https://github.com/acme/fleet")
        (self.mount / "context_repos").write_text(
            json.dumps([{"type": "github", "url": "https://github.com/acme/docs"}]), encoding="utf-8")
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.mount / "managed_repos")}):
            self.assertEqual(gitops_workspace.get_managed_github_repos(), ["acme/fleet"])
            self.assertEqual(
                [e["url"] for e in gitops_workspace.get_context_repo_entries()],
                ["https://github.com/acme/docs"],
            )

    def test_an_empty_install_stays_empty_whatever_the_worker_wrote(self):
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.planted)}), \
                patch.dict(sys.modules, {"github_token_refresh": self.cwd_origin}), \
                patch("subprocess.run") as run:
            self.assertEqual(gitops_workspace.get_managed_github_repos(), [])
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.resolve_repo()
            run.assert_not_called()
        message = str(caught.exception)
        self.assertNotIn("dummy", message)
        self.assertNotIn("origin", message)
        self.assertIn("--repo", message)

    def test_outside_a_pod_the_variable_and_the_cwd_origin_still_work(self):
        shutil.rmtree(self.mount)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.planted)}):
            self.assertEqual(gitops_workspace.get_managed_github_repos(), ["gke-labs/kube-agents-gitops-dummy"])
        with patch("gitops_workspace.get_managed_repos", return_value=[]), \
                patch.dict(sys.modules, {"github_token_refresh": self.cwd_origin}):
            self.assertEqual(gitops_workspace.resolve_repo(), "gke-labs/kube-agents-gitops-dummy")


# --------------------------------------------------------------------------- #
# Context repositories — read for declared intent, never written
# --------------------------------------------------------------------------- #


class TestRepositoryKeys(unittest.TestCase):
    """The forge-neutral reading the broker's managed-repository gate keys on."""

    def keys(self, entries):
        return gitops_workspace._repository_keys(entries, "managed_repos")

    def test_a_github_entry_is_keyed_under_its_canonical_host_however_written(self):
        self.assertEqual(
            ["github:github.com/acme/fleet", "github:github.com/acme/other"],
            self.keys(
                [
                    {"type": "github", "url": "https://github.com/Acme/Fleet"},
                    {"type": "github", "url": "acme/fleet"},
                    {"type": "github", "url": "git@github.com:acme/other.git"},
                ]
            ),
        )

    def test_another_forges_entry_keeps_its_host_and_its_nested_path(self):
        self.assertEqual(
            ["gitlab:gitlab.example.com/acme/platform/infra"],
            self.keys(
                [{"type": "gitlab", "url": "https://gitlab.example.com/acme/platform/infra.git"}]
            ),
        )

    def test_a_github_typed_entry_on_another_forge_says_the_type_is_wrong(self):
        # Review round 4: it has a host and a path, so "no host and path to key
        # it by" sent the operator to rewrite a URL already in the asked form.
        for url in ("https://gitlab.com/acme/infra", "https://github.com/acme/infra/sub"):
            with self.subTest(url=url):
                with self.assertLogs(gitops_workspace.LOGGER, level="WARNING") as logs:
                    self.assertEqual([], self.keys([{"type": "github", "url": url}]))
                out = "\n".join(logs.output)
                self.assertIn("typed github but is not a github.com owner/name repository", out)
                self.assertNotIn("no host and path", out)

    def test_an_entry_naming_a_group_is_skipped_with_a_warning(self):
        # Review round 3: `https://gitlab.com/acme` was keyed silently, and no
        # forge's parse ever produces a one-segment path, so every project
        # under the group was refused with nothing pointing at the entry.
        with self.assertLogs(gitops_workspace.LOGGER, level="WARNING") as logs:
            keys = self.keys([
                {"type": "gitlab", "url": "https://gitlab.com/acme"},
                {"type": "gitlab", "url": "https://gitlab.com/acme/infra"},
            ])
        self.assertEqual(["gitlab:gitlab.com/acme/infra"], keys)
        self.assertIn("names a group or namespace", "\n".join(logs.output))

    def test_the_type_leads_the_key_as_written(self):
        # The gate matches it against a forge's provider, so `GitHub` is not
        # `github`, and a github.com URL under another type keys under that type.
        self.assertEqual(
            ["GitHub:github.com/acme/secret", "gitlab:github.com/acme/other"],
            self.keys(
                [
                    {"type": "GitHub", "url": "https://github.com/acme/secret"},
                    {"type": "gitlab", "url": "https://github.com/Acme/Other"},
                ]
            ),
        )

    def test_an_entry_with_no_host_to_key_by_or_no_type_is_skipped(self):
        with self.assertLogs(gitops_workspace.LOGGER, level="WARNING"):
            self.assertEqual(
                [],
                self.keys(
                    [
                        {"type": "gitlab", "url": "acme/infra"},
                        {"url": "https://github.com/acme/fleet"},
                    ]
                ),
            )


class TestManagedRepoKey(unittest.TestCase):
    """Which managed repository a name or a URL names, in any spelling."""

    ENTRIES = [
        {"type": "github", "url": "https://github.com/acme/fleet"},
        {"type": "gitlab", "url": "https://gitlab.com/acme/platform/infra"},
    ]

    def key(self, repo):
        return gitops_workspace.managed_repo_key(repo, self.ENTRIES)

    def test_every_spelling_of_a_managed_repository_has_its_key(self):
        for spelling in (
            "acme/fleet", "Acme/Fleet", "github.com/acme/fleet", "https://github.com/acme/fleet.git",
            "git@github.com:acme/fleet.git",
        ):
            with self.subTest(spelling=spelling):
                self.assertEqual("github:github.com/acme/fleet", self.key(spelling))
        for spelling in ("gitlab.com/acme/platform/infra", "https://gitlab.com/acme/platform/infra.git"):
            with self.subTest(spelling=spelling):
                self.assertEqual("gitlab:gitlab.com/acme/platform/infra", self.key(spelling))

    def test_the_lists_own_name_on_a_self_managed_host_has_its_key(self):
        # `get_managed_repos` names these `host/path`, and `repo_ref` reads no host from that without a scheme.
        entries = [
            {"type": "gitlab", "url": "https://gitlab.example.com/grp/sub/infra"},
            {"type": "gitlab", "url": "https://gitlab.example.com/grp/apps"},
            {"type": "gitea", "url": "https://git.example.com/acme/fleet"},
        ]
        for spelling, key in (
            ("gitlab.example.com/grp/apps", "gitlab:gitlab.example.com/grp/apps"),
            ("GitLab.example.com/grp/sub/infra.git", "gitlab:gitlab.example.com/grp/sub/infra"),
            ("https://gitlab.example.com/grp/apps", "gitlab:gitlab.example.com/grp/apps"),
            ("git.example.com/acme/fleet", "gitea:git.example.com/acme/fleet"),
        ):
            with self.subTest(spelling=spelling):
                self.assertEqual(key, gitops_workspace.managed_repo_key(spelling, entries))
        for spelling in ("gitlab.example.com/grp/other", "grp/apps", "example.com/gitlab.example.com/grp/apps"):
            with self.subTest(spelling=spelling):
                self.assertIsNone(gitops_workspace.managed_repo_key(spelling, entries))

    def test_a_github_enterprise_name_has_its_key(self):
        entries = [{"type": "github", "url": "https://ghe.example.com/acme/fleet"}, {"type": "github", "url": "https://ghe.example.com/acme/apps"}]
        with patch.object(gitops_workspace, "github_host", return_value="ghe.example.com"):
            self.assertEqual("github:ghe.example.com/acme/apps", gitops_workspace.managed_repo_key("ghe.example.com/acme/apps", entries))
            self.assertIsNone(gitops_workspace.managed_repo_key("ghe.example.com/acme/other", entries))

    def test_a_clone_url_on_an_alias_of_githubs_host_has_its_key(self):
        # A registration names github.com alone; a Config Sync root or a clone argument may name an alias.
        for spelling in (
            "ssh://git@ssh.github.com:443/acme/fleet.git", "https://www.github.com/acme/fleet",
            "git@ssh.github.com:acme/fleet.git", "www.github.com/Acme/Fleet", "ssh.github.com/acme/fleet.git",
        ):
            with self.subTest(spelling=spelling):
                self.assertEqual("github:github.com/acme/fleet", self.key(spelling))
        for spelling in ("https://www.github.com/acme/other", "ssh://git@ssh.github.com:443/elsewhere/fleet.git"):
            with self.subTest(spelling=spelling):
                self.assertIsNone(self.key(spelling))

    def test_an_alias_of_githubs_host_names_nothing_on_a_github_enterprise_install(self):
        entries = [{"type": "github", "url": "https://ghe.example.com/acme/fleet"}]
        with patch.object(gitops_workspace, "github_host", return_value="ghe.example.com"):
            for spelling in ("https://www.github.com/acme/fleet", "ssh://git@ssh.github.com:443/acme/fleet.git", "https://github.com/acme/fleet"):
                with self.subTest(spelling=spelling):
                    self.assertIsNone(gitops_workspace.managed_repo_key(spelling, entries))

    # Every way to write one repository, per forge: the answer is the broker's own reading
    # (`providers.registry.resolve`, then `repo_ref.parse`): a port, a user, a query and a
    # fragment of a URL are not part of the name, an scp remote is `[user@]host:path`,
    # host and path compare without case.
    SPELLINGS_OF_ONE_REPOSITORY = (
        "https://{host}/{path}", "https://{host}/{path}.git", "https://{host}/{path}/", "http://{host}/{path}",
        "https://{host}:443/{path}", "https://{host}:8443/{path}",
        "ssh://git@{host}/{path}.git", "ssh://git@{host}:22/{path}.git", "ssh://git@{host}:2222/{path}.git",
        "ssh://{host}/{path}", "git@{host}:{path}.git", "{host}:{path}.git",
        "{host}/{path}", "{host}/{path}.git", "{host}/{path}/", " {host}/{path}",
        "https://{HOST}/{path}", "https://{host}/{PATH}", "{HOST}/{path}",
        "https://user:word@{host}/{path}.git", "https://{host}/{path}?ref=main", "https://{host}/{path}#readme",
    )
    # What the broker does not read as that repository: a schemeless name with a query (no
    # safe segment), `host:8443/path` with no scheme (an scp remote of the path `8443/...`),
    # a host with a trailing dot (another host to the forge table), a longer path.
    SPELLINGS_OF_SOMETHING_ELSE = (
        "{host}/{path}?ref=main", "{host}:8443/{path}", "https://{host}./{path}", "https://{host}/{path}/tree/main",
        "https://{host}/{path}-two", "https://other.example.com/{path}", "",
    )
    FORGES = (
        # type, host, path, the install's GitHub host, another entry of the list
        ("github", "github.com", "acme/fleet", None, {"type": "gitlab", "url": "https://gitlab.com/acme/grp/infra"}),
        ("github", "ghe.example.com", "acme/fleet", "ghe.example.com", {"type": "github", "url": "https://ghe.example.com/acme/apps"}),
        ("gitlab", "gitlab.com", "acme/grp/infra", None, {"type": "github", "url": "https://github.com/acme/fleet"}),
        ("gitlab", "gitlab.example.com", "grp/apps", None, {"type": "gitlab", "url": "https://gitlab.example.com/grp/sub/infra"}),
        ("gitea", "git.example.com", "acme/fleet", None, {"type": "github", "url": "https://github.com/acme/fleet"}),
        ("bitbucket", "bitbucket.org", "acme/fleet", None, {"type": "bitbucket", "url": "https://bitbucket.org/acme/apps"}),
        ("bitbucket-datacenter", "bitbucket.example.com", "proj/fleet", None, {"type": "gitea", "url": "https://git.example.com/acme/fleet"}),
    )

    def test_every_spelling_of_a_repository_has_its_key_on_every_forge(self):
        for kind, host, path, github_host, other in self.FORGES:
            entries = [other, {"type": kind, "url": f"https://{host}/{path}"}]
            fields = {"host": host, "path": path, "HOST": host.upper(), "PATH": path.upper()}
            with patch.object(gitops_workspace, "github_host", return_value=github_host or "github.com"):
                for form in self.SPELLINGS_OF_ONE_REPOSITORY:
                    with self.subTest(kind=kind, host=host, form=form):
                        self.assertEqual(f"{kind}:{host}/{path}", gitops_workspace.managed_repo_key(form.format(**fields), entries))
                for form in self.SPELLINGS_OF_SOMETHING_ELSE:
                    with self.subTest(kind=kind, host=host, form=form):
                        self.assertIsNone(gitops_workspace.managed_repo_key(form.format(**fields), entries))

    def test_the_name_to_print_is_the_lists_own_and_never_the_spelling_as_typed(self):
        token = "ghp_s3cr3tT0ken"
        for kind, host, path, github_host, other in self.FORGES:
            entries = [other, {"type": kind, "url": f"https://{host}/{path}"}]
            fields = {"host": f"deploy:{token}@{host}", "path": path, "HOST": f"{token}@{host.upper()}", "PATH": path.upper()}
            with patch.object(gitops_workspace, "github_host", return_value=github_host or "github.com"), \
                    patch.object(gitops_workspace, "mounted_repo_entries", return_value=[]):
                names = gitops_workspace._forge_repo_names(entries, gitops_workspace.MANAGED_REPOS_KEY)
                for form in ("https://{host}/{path}.git", "ssh://{host}:2222/{path}", "https://{HOST}/{path}?token=" + token + "#" + token):
                    with self.subTest(kind=kind, host=host, form=form):
                        shown = gitops_workspace.managed_repo_display_name(form.format(**fields), entries)
                        self.assertIn(shown, names)
                        self.assertNotIn(token, shown)

    def test_a_repository_the_list_does_not_hold_is_printed_as_host_and_path(self):
        token = "ghp_s3cr3tT0ken"
        for spelling, shown in (
            (f"https://deploy:{token}@example.com:8443/acme/other.git?token={token}#{token}", "example.com/acme/other"),
            (f"git@example.com:acme/other.git", "example.com/acme/other"),
            (f"https://{token}@example.com/bad segment/x?token={token}", "example.com/bad segment/x"),
            (f"{token}@example.com/a b", "example.com/a b"),
            ("acme/other", "acme/other"),
            ("", ""), (None, ""),
        ):
            with self.subTest(spelling=spelling):
                self.assertEqual(shown, gitops_workspace.repository_display_name(spelling))
                self.assertEqual(shown, gitops_workspace.managed_repo_display_name(spelling, self.ENTRIES))

    def test_a_bare_path_is_a_github_com_repository_and_no_other(self):
        for kind, host, path, github_host, other in self.FORGES:
            entries = [{"type": kind, "url": f"https://{host}/{path}"}]
            with self.subTest(kind=kind, host=host), patch.object(gitops_workspace, "github_host", return_value=github_host or "github.com"):
                expected = f"{kind}:{host}/{path}" if host == "github.com" else None
                self.assertEqual(expected, gitops_workspace.managed_repo_key(path, entries))

    def test_a_repository_the_list_does_not_hold_has_none(self):
        for spelling in ("acme/other", "https://github.com/elsewhere/fleet", "gitlab.com/acme/fleet", "", "nonsense"):
            with self.subTest(spelling=spelling):
                self.assertIsNone(self.key(spelling))

    def test_an_empty_list_holds_nothing(self):
        self.assertIsNone(gitops_workspace.managed_repo_key("acme/fleet", []))

    def test_trying_a_spelling_as_each_type_warns_about_no_registration(self):
        with self.assertNoLogs(gitops_workspace.LOGGER, level="WARNING"):
            self.key("gitlab.com/acme/platform/infra")
            self.key("acme/other")
        self.assertFalse(gitops_workspace.LOGGER.disabled)

    def test_the_list_is_read_when_the_caller_did_not(self):
        with patch.object(gitops_workspace, "get_managed_repo_entries", return_value=self.ENTRIES):
            self.assertEqual("github:github.com/acme/fleet", gitops_workspace.managed_repo_key("acme/fleet"))


class TestContextRepos(WorkspaceTestCase):
    """`context_repos` is a second key in the same ConfigMap, and a different list.

    The property every test here protects: a repository registered for
    context is one the audit may *read*, and nothing that decides what the
    agent may *write* — `get_managed_github_repos`, and through it the
    broker's push gate and `resolve_repo` — ever sees it.
    """

    CONTEXT = '[{"type": "github", "url": "https://github.com/acme/terraform-live"}]'
    MANAGED = '[{"type": "github", "url": "https://github.com/acme/fleet"}]'

    def mount(self, **keys):
        """A projected ConfigMap: one file per key under one directory."""
        mount = self.tmp_path / "gitops-mount"
        mount.mkdir(exist_ok=True)
        for key, value in keys.items():
            (mount / key).write_text(value, encoding="utf-8")
        return mount / "managed_repos"

    def test_the_key_is_read_from_the_file_beside_managed_repos(self):
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=self.CONTEXT)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ) as mock_run:
            self.assertEqual(
                gitops_workspace.get_context_repo_entries(),
                [{"type": "github", "url": "https://github.com/acme/terraform-live"}],
            )
            self.assertEqual(
                gitops_workspace.get_context_github_repos(), ["acme/terraform-live"]
            )
            mock_run.assert_not_called()

    def test_the_project_key_is_its_own_list_beside_the_other_two(self):
        project = '[{"type": "github", "url": "https://github.com/acme/plans"}]'
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=self.CONTEXT, project_repos=project)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            self.assertEqual(
                gitops_workspace.get_project_repo_entries(),
                [{"type": "github", "url": "https://github.com/acme/plans"}],
            )
            self.assertEqual(gitops_workspace.get_project_repo_keys(), ["github:github.com/acme/plans"])
            # Never folded into either other list.
            self.assertNotIn("github:github.com/acme/plans", gitops_workspace.get_managed_repo_keys())
            self.assertNotIn("github:github.com/acme/plans", gitops_workspace.get_context_repo_keys())
            mock_run.assert_not_called()
        # A mount without the key: nothing registered, and no kubectl.
        state_file = self.mount(managed_repos=self.MANAGED)
        (state_file.parent / "project_repos").unlink()
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch("subprocess.run") as mock_run:
            self.assertEqual(gitops_workspace.get_project_repo_keys(), [])
            mock_run.assert_not_called()

    def test_a_mount_without_the_key_is_a_known_empty_list(self):
        state_file = self.mount(managed_repos=self.MANAGED)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ) as mock_run:
            self.assertEqual(gitops_workspace.get_context_repo_entries(), [])
            self.assertEqual(gitops_workspace.get_context_github_repos(), [])
            # Absent key on a present mount is "nothing registered", not
            # "unreadable": no kubectl round trip, same as the managed key.
            mock_run.assert_not_called()

    def test_the_kubectl_fallback_reads_the_same_configmap_key(self):
        state_file = self.tmp_path / "no-such-mount" / "managed_repos"
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout=json.dumps(
                {"data": {"managed_repos": self.MANAGED, "context_repos": self.CONTEXT}}
            ),
            stderr="",
        )
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run", return_value=fake_cm
        ) as mock_run:
            self.assertEqual(
                gitops_workspace.get_context_github_repos(), ["acme/terraform-live"]
            )
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args.args[0][:3], ["kubectl", "get", "configmap"])

    def test_a_configmap_with_no_context_key_answers_empty(self):
        state_file = self.tmp_path / "no-such-mount" / "managed_repos"
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout=json.dumps({"data": {"managed_repos": self.MANAGED}}),
            stderr="",
        )
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run", return_value=fake_cm
        ):
            self.assertEqual(gitops_workspace.get_context_repo_entries(), [])

    def test_a_context_repository_never_enters_the_managed_list(self):
        # The safety property. A context repo in the file and no managed repo
        # at all: the managed answer stays empty, so the broker's push gate
        # refuses it and the resolver does not pick it as the GitOps target.
        state_file = self.mount(managed_repos="[]", context_repos=self.CONTEXT)
        module = type(sys)("github_token_refresh")
        module.get_current_git_repo = lambda cwd=None: None
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ), patch.dict(sys.modules, {"github_token_refresh": module}):
            self.assertEqual(gitops_workspace.get_context_github_repos(), ["acme/terraform-live"])
            self.assertEqual(gitops_workspace.get_managed_repo_entries(), [])
            self.assertEqual(gitops_workspace.get_managed_github_repos(), [])
            with self.assertRaises(RuntimeError):
                gitops_workspace.resolve_repo()

    def test_the_gitops_repo_may_also_be_a_context_repo(self):
        # Registering the GitOps repo for context is allowed and changes
        # nothing about what may be written: both lists carry it, on their
        # own terms.
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=self.MANAGED)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ):
            self.assertEqual(gitops_workspace.get_context_github_repos(), ["acme/fleet"])
            self.assertEqual(gitops_workspace.get_managed_github_repos(), ["acme/fleet"])

    def test_malformed_context_json_is_an_empty_list_not_a_crash(self):
        state_file = self.mount(managed_repos=self.MANAGED, context_repos="{not a list}")
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ) as mock_run:
            self.assertEqual(gitops_workspace.get_context_repo_entries(), [])
            mock_run.assert_not_called()

    def test_the_context_file_sits_beside_whatever_path_names_the_managed_file(self):
        # One environment variable locates both keys: the operator projects
        # the whole ConfigMap as a directory, so the second key is a sibling.
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": "/mnt/state/managed_repos"}):
            self.assertEqual(
                gitops_workspace._state_key_path(gitops_workspace.CONTEXT_REPOS_KEY),
                Path("/mnt/state/context_repos"),
            )
            self.assertEqual(
                gitops_workspace._state_key_path(gitops_workspace.MANAGED_REPOS_KEY),
                Path("/mnt/state/managed_repos"),
            )

    def test_a_skipped_context_entry_names_the_list_it_came_from(self):
        """The skip warning says which ConfigMap key holds the entry, so an
        administrator fixing it edits the right list."""
        state_file = self.mount(
            managed_repos=self.MANAGED,
            context_repos='[{"type": "gitlab", "url": "https://gitlab.com/acme/live"}]',
        )
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
            with self.assertLogs("gitops_workspace", level="WARNING") as logs:
                self.assertEqual(gitops_workspace.get_context_github_repos(), [])
        joined = "\n".join(logs.output)
        self.assertIn("context_repos", joined)
        self.assertIn("no provider for type 'gitlab'", joined)
        self.assertNotIn("managed_repos repository", joined)

    def test_a_ref_on_a_context_entry_is_kept_and_handed_over_beside_the_slug(self):
        context = (
            '[{"type": "github", "url": "https://github.com/acme/terraform-live", '
            '"ref": "release-2026"}, '
            '{"type": "github", "url": "https://github.com/acme/notes"}]'
        )
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ):
            self.assertEqual(
                gitops_workspace.get_context_github_repo_entries(),
                [
                    {"repo": "acme/terraform-live", "ref": "release-2026"},
                    {"repo": "acme/notes", "ref": None},
                ],
            )
            # The slug list every other caller reads is unchanged by the pin.
            self.assertEqual(
                gitops_workspace.get_context_github_repos(),
                ["acme/terraform-live", "acme/notes"],
            )

    def test_a_ref_with_an_at_sign_after_the_first_character_is_kept(self):
        # `release@2026` is a branch name git accepts: only the sequence `@{`
        # and the lone name `@` are refused, and both stay refused below.
        for good in ("release@2026", "deploy@eu", "team/x@y"):
            with self.subTest(ref=good):
                context = json.dumps(
                    [{"type": "github", "url": "https://github.com/acme/terraform-live", "ref": good}]
                )
                state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
                with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
                    self.assertTrue(gitops_workspace.is_valid_ref(good))
                    self.assertEqual(
                        gitops_workspace.get_context_github_repo_entries(),
                        [{"repo": "acme/terraform-live", "ref": good}],
                    )

    def test_a_ref_that_is_not_a_branch_name_is_refused_and_marks_the_entry(self):
        # A leading dash is an option to `git`; the rest are shapes a ref
        # cannot take — `foo.lock/bar` among them, a `.lock` component git
        # refuses in the middle of a name as it does at the end, and `+`,
        # which git accepts and the shape check does not. The entry keeps
        # its slug and carries the refused value under `refused_ref` in place
        # of a `ref`, so the declared-intent search skips the repository
        # rather than reading its default branch in the pin's place.
        for bad in ("-rf", "--upload-pack=x", "a..b", "trailing/", "x.lock", "foo.lock/bar", "a/.b", "with space", "a@{1}", "@", "@release", "release/2026+hotfix"):
            with self.subTest(ref=bad):
                context = json.dumps(
                    [{"type": "github", "url": "https://github.com/acme/terraform-live", "ref": bad}]
                )
                state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
                with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
                    with self.assertLogs("gitops_workspace", level="WARNING") as logs:
                        self.assertEqual(
                            gitops_workspace.get_context_github_repo_entries(),
                            [{"repo": "acme/terraform-live", "ref": None, "refused_ref": bad}],
                        )
                    # The raw entry carries the refused value, never as `ref`.
                    self.assertEqual(
                        gitops_workspace.get_context_repo_entries(),
                        [{"type": "github", "url": "https://github.com/acme/terraform-live", "refused_ref": bad}],
                    )
                    # The slug list every other caller reads still names the
                    # repository: it is owed, and the ledger names it as not
                    # searched.
                    self.assertEqual(
                        gitops_workspace.get_context_github_repos(), ["acme/terraform-live"]
                    )
                joined = "\n".join(logs.output)
                self.assertIn("Refusing ref", joined)
                self.assertIn(repr(bad), joined)
                self.assertIn("skips this repository", joined)
                self.assertNotIn("reading HEAD", joined)

    def test_an_empty_ref_is_refused_rather_than_read_as_no_pin(self):
        # `"ref": ""` is what a template with an unset variable emits, and
        # the pin it lost is exactly the one the default branch must not
        # stand in for. It is refused like any value that is not a branch
        # name: the entry carries it under `refused_ref`, the repository is
        # skipped and owed, and the ledger names it until the key is removed
        # or filled. Only an absent key reads the default branch.
        for empty in ("", "   "):
            with self.subTest(ref=repr(empty)):
                context = json.dumps(
                    [{"type": "github", "url": "https://github.com/acme/terraform-live", "ref": empty}]
                )
                state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
                with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
                    with self.assertLogs("gitops_workspace", level="WARNING") as logs:
                        self.assertEqual(
                            gitops_workspace.get_context_github_repo_entries(),
                            [{"repo": "acme/terraform-live", "ref": None, "refused_ref": empty}],
                        )
                    self.assertEqual(
                        gitops_workspace.get_context_github_repos(), ["acme/terraform-live"]
                    )
                joined = "\n".join(logs.output)
                self.assertIn("Refusing ref", joined)
                self.assertIn(repr(empty), joined)
        # An absent key is the one spelling of "no pin".
        context = json.dumps([{"type": "github", "url": "https://github.com/acme/terraform-live"}])
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
            self.assertEqual(
                gitops_workspace.get_context_github_repo_entries(),
                [{"repo": "acme/terraform-live", "ref": None}],
            )

    def test_a_null_ref_is_refused_rather_than_read_as_no_pin(self):
        # `"ref": null` is what a JSON-emitting template writes for an unset
        # variable, at least as often as `""`, and the value it stands in
        # for is the same lost pin. The key is present, so it is not the
        # absent key that means "no pin": the entry carries the JSON
        # spelling under `refused_ref`, the repository is skipped and owed,
        # and the ledger names it until the key is removed or filled.
        context = '[{"type": "github", "url": "https://github.com/acme/terraform-live", "ref": null}]'
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
            with self.assertLogs("gitops_workspace", level="WARNING") as logs:
                self.assertEqual(
                    gitops_workspace.get_context_github_repo_entries(),
                    [{"repo": "acme/terraform-live", "ref": None, "refused_ref": "null"}],
                )
            self.assertEqual(gitops_workspace.get_context_github_repos(), ["acme/terraform-live"])
        joined = "\n".join(logs.output)
        self.assertIn("Refusing ref", joined)
        self.assertIn("'null'", joined)
        self.assertIn("skips this repository", joined)

    def test_a_ref_that_is_not_a_string_is_refused_rather_than_spelt_as_a_branch(self):
        # `"ref": 123` or `"ref": false` is a template that emitted the wrong
        # type, not a branch named `123` or `False`; `str()` on the value
        # would have passed both through the shape check as pins. Only a
        # string is a candidate, and the refused value keeps its JSON
        # spelling in the warning and on the entry, as `null` does.
        for raw, spelling in ((123, "123"), (False, "false"), (["main"], '["main"]')):
            with self.subTest(ref=spelling):
                context = json.dumps(
                    [{"type": "github", "url": "https://github.com/acme/terraform-live", "ref": raw}]
                )
                state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
                with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
                    with self.assertLogs("gitops_workspace", level="WARNING") as logs:
                        self.assertEqual(
                            gitops_workspace.get_context_github_repo_entries(),
                            [{"repo": "acme/terraform-live", "ref": None, "refused_ref": spelling}],
                        )
                    self.assertEqual(
                        gitops_workspace.get_context_github_repos(), ["acme/terraform-live"]
                    )
                joined = "\n".join(logs.output)
                self.assertIn("Refusing ref", joined)
                self.assertIn(repr(spelling), joined)

    def test_a_non_github_entry_is_skipped_from_the_entries_too(self):
        context = (
            '[{"type": "gitlab", "url": "https://gitlab.com/acme/live", "ref": "main"}, '
            '{"type": "github", "url": "https://github.com/acme/notes", "ref": "docs"}]'
        )
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}):
            with self.assertLogs("gitops_workspace", level="WARNING") as logs:
                self.assertEqual(
                    gitops_workspace.get_context_github_repo_entries(),
                    [{"repo": "acme/notes", "ref": "docs"}],
                )
        self.assertIn("no provider for type 'gitlab'", "\n".join(logs.output))

    def test_a_ref_on_a_managed_entry_is_not_a_thing(self):
        # Only the context list carries a branch pin: the managed list is what
        # the push gate and the resolver read, and a pin there would claim
        # something nothing downstream honours.
        managed = '[{"type": "github", "url": "https://github.com/acme/fleet", "ref": "release"}]'
        state_file = self.mount(managed_repos=managed, context_repos=self.CONTEXT)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ):
            self.assertEqual(
                gitops_workspace.get_managed_repo_entries(),
                [{"type": "github", "url": "https://github.com/acme/fleet"}],
            )

    def test_the_first_entry_for_a_slug_wins_ref_included(self):
        context = (
            '[{"type": "github", "url": "https://github.com/acme/live", "ref": "a"}, '
            '{"type": "github", "url": "https://github.com/acme/live", "ref": "b"}]'
        )
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ):
            self.assertEqual(
                gitops_workspace.get_context_github_repo_entries(),
                [{"repo": "acme/live", "ref": "a"}],
            )

    def test_a_case_variant_duplicate_is_the_same_slug_and_keeps_the_first_ref(self):
        # The readers key on the lowercased slug, so a second entry that
        # differed only in case would overwrite the first's ref with its own:
        # a pinned entry followed by an unpinned spelling read the repository
        # at its default branch, and a refused pin followed by one was read
        # rather than skipped.
        context = (
            '[{"type": "github", "url": "https://github.com/Acme/Live", "ref": "release-2026"}, '
            '{"type": "github", "url": "https://github.com/acme/live"}]'
        )
        state_file = self.mount(managed_repos=self.MANAGED, context_repos=context)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ):
            self.assertEqual(
                gitops_workspace.get_context_github_repo_entries(),
                [{"repo": "Acme/Live", "ref": "release-2026"}],
            )
            self.assertEqual(gitops_workspace.get_context_github_repos(), ["Acme/Live"])

    def test_the_managed_list_keeps_two_spellings_of_one_slug_as_its_readers_compare_them(self):
        # The fold above is the context list's: its readers key on the
        # lowercased slug. The managed list's readers compare the spelling
        # exactly (the `--repo` allowlists in `audit_report.py`,
        # `submit_suggestion.py` and `pr_conversation.py`, the token scope
        # in `github_token_refresh.py`), so folding that list would refuse
        # a `--repo` spelt the way its second entry is. It dedups exactly,
        # as it did before the context list existed.
        managed = (
            '[{"type": "github", "url": "https://github.com/Acme/Fleet"}, '
            '{"type": "github", "url": "https://github.com/acme/fleet"}, '
            '{"type": "github", "url": "https://github.com/acme/fleet"}]'
        )
        state_file = self.mount(managed_repos=managed)
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)}), patch(
            "subprocess.run"
        ):
            self.assertEqual(
                gitops_workspace.get_managed_github_repos(), ["Acme/Fleet", "acme/fleet"]
            )

    def test_validate_repo_org_matching_primary_org(self):
        with patch.dict(os.environ, {"GITOPS_ORG": "gke-labs"}):
            self.assertEqual(gitops_workspace.validate_repo_org("gke-labs/kube-agents"), "gke-labs/kube-agents")

    def test_validate_repo_org_cross_org_raises_value_error(self):
        with patch.dict(os.environ, {"GITOPS_ORG": "gke-labs"}):
            with self.assertRaises(ValueError) as ctx:
                gitops_workspace.validate_repo_org("other-org/kube-agents")
            self.assertIn("Cross-org repository 'other-org/kube-agents' is not supported", str(ctx.exception))

    def test_get_managed_github_repos_filters_github_urls(self):
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout='{"data": {"managed_repos": "[{\\"type\\": \\"github\\", \\"url\\": \\"https://github.com/acme/repo1\\"}, {\\"type\\": \\"gitlab\\", \\"url\\": \\"https://gitlab.com/acme/repo2\\"}]"}}',
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_cm):
            self.assertEqual(
                gitops_workspace.get_managed_github_repos(),
                ["acme/repo1"],
            )

    def test_get_managed_github_repos_says_why_it_skipped_an_entry(self):
        """A registered repository the agent will never touch has to be
        distinguishable from one that was never registered."""
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout='{"data": {"managed_repos": "[{\\"type\\": \\"gitlab\\", \\"url\\": \\"https://gitlab.com/g/p\\"}, {\\"type\\": \\"github\\", \\"url\\": \\"not a url\\"}]"}}',
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_cm):
            with self.assertLogs("gitops_workspace", level="WARNING") as logs:
                self.assertEqual(gitops_workspace.get_managed_github_repos(), [])
        joined = "\n".join(logs.output)
        self.assertIn("no provider for type 'gitlab'", joined)
        self.assertIn("not a GitHub repository URL", joined)

    def test_get_managed_github_repos_survives_an_unparseable_url(self):
        """One malformed entry skips that entry, not the whole sweep."""
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout='{"data": {"managed_repos": "[{\\"type\\": \\"github\\", \\"url\\": \\"https://[::1/acme/repo\\"}, {\\"type\\": \\"github\\", \\"url\\": \\"https://github.com/acme/good\\"}]"}}',
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_cm):
            with self.assertLogs("gitops_workspace", level="WARNING"):
                self.assertEqual(
                    gitops_workspace.get_managed_github_repos(), ["acme/good"]
                )

    def test_extract_github_slug_accepts_only_the_canonical_host(self):
        """The `hosts=` narrowing is the point: a registration is not a remote."""
        self.assertEqual(
            gitops_workspace.extract_github_slug("https://github.com/acme/repo"),
            "acme/repo",
        )
        self.assertEqual(gitops_workspace.extract_github_slug("acme/repo"), "acme/repo")
        for value in (
            "https://ssh.github.com/acme/repo",
            "https://ghe.example.com/acme/repo",
            "https://gitlab.com/acme/repo",
        ):
            with self.subTest(value=value):
                self.assertIsNone(gitops_workspace.extract_github_slug(value))

    def test_is_valid_repo_slug_refuses_what_it_would_have_to_rewrite(self):
        self.assertTrue(gitops_workspace.is_valid_repo_slug("acme/repo"))
        for value in ("acme/..", "acme/-x", "github.com/acme", " acme/repo ", "/acme/repo/"):
            with self.subTest(value=value):
                self.assertFalse(gitops_workspace.is_valid_repo_slug(value))

    def test_get_managed_github_repos_raises_on_kubectl_error(self):
        with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, ["kubectl"], stderr="Forbidden")):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.get_managed_github_repos()
            self.assertIn("Failed to read ConfigMap", str(caught.exception))
            self.assertIn("Forbidden", str(caught.exception))

    def test_get_managed_github_repos_raises_on_kubectl_missing(self):
        with patch("subprocess.run", side_effect=FileNotFoundError("kubectl")):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.get_managed_github_repos()
            self.assertIn("kubectl binary not found", str(caught.exception))

    def _no_state_file(self):
        """Point the read past any `/etc/gitops` the host happens to mount.

        Without this the two entry-point tests below take the file path on a
        machine that has one and never reach `kubectl`, the way the sibling
        pin on `get_managed_repo_entries` already guards against.
        """
        state_file = self.tmp_path / "no-such-mount" / "managed_repos"
        return patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)})

    def test_get_managed_github_repos_bounds_the_kubectl_read(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured.update(kwargs)
            return CompletedProcess(args=cmd, returncode=0, stdout="{}", stderr="")

        with self._no_state_file(), patch("subprocess.run", side_effect=fake_run):
            gitops_workspace.get_managed_github_repos()
        self.assertEqual(
            captured.get("timeout"), gitops_workspace.GITOPS_STATE_READ_TIMEOUT_SECONDS
        )

    def test_get_managed_github_repos_raises_on_kubectl_timeout(self):
        with self._no_state_file(), patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(["kubectl"], 30),
        ):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.get_managed_github_repos()
            self.assertIn("Timed out", str(caught.exception))

    def test_get_managed_github_repos_raises_on_invalid_json(self):
        fake_cm = CompletedProcess(
            args=["kubectl"],
            returncode=0,
            stdout="invalid-json",
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_cm):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.get_managed_github_repos()
            self.assertIn("Failed to parse ConfigMap", str(caught.exception))

    def test_workspace_lease_marker_resolution_succeeds(self):
        holder = self.root / "t_lease"
        gitops_workspace.write_lease(holder, "t_lease", repo="acme/from-lease")
        workspace = holder / "acme__from-lease"
        self.assertEqual(
            gitops_workspace.resolve_repo(workspace=workspace),
            "acme/from-lease",
        )

    def test_multiple_repos_under_same_lease_resolve_to_their_respective_repos(self):
        holder = self.root / "t_lease"
        # First repo prepared under lease
        gitops_workspace.write_lease(holder, "t_lease", repo="acme/first-repo")
        ws_first = holder / "acme__first-repo"
        # Second repo prepared under same lease, overwriting the lease marker repo
        gitops_workspace.write_lease(holder, "t_lease", repo="acme/second-repo")
        ws_second = holder / "acme__second-repo"

        # ws_first resolves to acme/first-repo despite lease marker pointing to second-repo
        self.assertEqual(
            gitops_workspace.resolve_repo(workspace=ws_first),
            "acme/first-repo",
        )
        self.assertEqual(
            gitops_workspace.resolve_repo(workspace=ws_first / "sub" / "dir"),
            "acme/first-repo",
        )
        self.assertEqual(
            gitops_workspace.resolve_repo(workspace=ws_second),
            "acme/second-repo",
        )
        # Passing holder directly falls back to the lease marker's repo
        self.assertEqual(
            gitops_workspace.resolve_repo(workspace=holder),
            "acme/second-repo",
        )

    def test_single_repo_in_configmap_succeeds(self):
        with patch("gitops_workspace.get_managed_repos", return_value=["acme/single"]):
            self.assertEqual(gitops_workspace.resolve_repo(), "acme/single")

    def test_multiple_repos_in_configmap_raises_error(self):
        with patch("gitops_workspace.get_managed_repos", return_value=["acme/first", "acme/second"]):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.resolve_repo()
            self.assertIn("Multiple repositories configured", str(caught.exception))

    def test_all_sources_failing_raises_runtime_error(self):
        module = type(sys)("github_token_refresh")
        module.get_current_git_repo = lambda cwd=None: None
        with patch("gitops_workspace.get_managed_repos", return_value=[]), patch.dict(sys.modules, {"github_token_refresh": module}):
            with self.assertRaises(RuntimeError) as caught:
                gitops_workspace.resolve_repo()
        self.assertIn("ConfigMap", str(caught.exception))
        self.assertIn("origin remote", str(caught.exception))


def seed_origin(tmp_path: Path, branch: str = "main") -> Path:
    """A local bare repository with one commit on `branch`.

    `branch` is a parameter because the harness must work against a repository
    whose trunk is not `main` — that is the case the hardcoded base branch got
    wrong, and a fixture that can only be `main` cannot show it.
    """
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    for cmd in (
        ["git", "init", "--quiet", "--bare", f"--initial-branch={branch}", str(origin)],
        ["git", "init", "--quiet", f"--initial-branch={branch}", str(seed)],
    ):
        subprocess.run(cmd, check=True, capture_output=True)
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    for cmd in (
        ["git", "config", "user.email", "t@example.com"],
        ["git", "config", "user.name", "T"],
        ["git", "add", "README.md"],
        ["git", "commit", "--quiet", "-m", "seed"],
        ["git", "remote", "add", "origin", str(origin)],
        ["git", "push", "--quiet", "origin", branch],
    ):
        subprocess.run(cmd, cwd=seed, check=True, capture_output=True)
    return origin


def seed_empty_origin(tmp_path: Path, branch: str = "main") -> Path:
    """A local bare repository with zero commits."""
    origin = tmp_path / f"empty_origin_{branch}.git"
    subprocess.run(
        ["git", "init", "--quiet", "--bare", f"--initial-branch={branch}", str(origin)],
        check=True,
        capture_output=True,
    )
    return origin


class TestForgeNeutralNames(unittest.TestCase):
    """A managed repository on another forge, named the way the verbs take it."""

    @staticmethod
    def entries(*pairs):
        return [{"type": kind, "url": url} for kind, url in pairs]

    def names(self, *pairs, context=()):
        with patch("gitops_workspace.get_managed_repo_entries", return_value=self.entries(*pairs)), \
                patch("gitops_workspace.mounted_repo_entries", return_value=self.entries(*context)):
            return gitops_workspace.get_managed_repos()

    def test_a_github_only_list_is_the_bare_slugs_it_always_was(self):
        self.assertEqual(
            ["Acme/Fleet", "acme/other"],
            self.names(("github", "https://github.com/Acme/Fleet"), ("github", "acme/other")),
        )

    def test_another_forges_entry_is_named_with_its_host_at_any_depth(self):
        self.assertEqual(
            ["gitlab.example.com/acme/platform/infra"],
            self.names(("gitlab", "https://gitlab.example.com/acme/platform/infra.git")),
        )

    def test_a_gitea_entry_with_a_url_port_is_named_with_its_host(self):
        self.assertEqual(
            ["gitea-http.gitea.svc.cluster.local/demo/gke-fleet-iac"],
            self.names(
                ("gitea", "http://gitea-http.gitea.svc.cluster.local:3000/demo/gke-fleet-iac"),
                ("gitea", "https://gitea-http.gitea.svc.cluster.local/demo/gke-fleet-iac.git"),
            ),
        )

    def test_a_second_forge_leaves_githubs_names_bare(self):
        # Review (#2437): the name flipped to `github.com/owner/name` when a
        # second forge was added, so leases, run records and cron `--repo`
        # args written before and after spelt one repository two ways. The
        # sandbox client sends a registered bare name by its URL instead.
        self.assertEqual(
            ["acme/fleet", "gitlab.com/acme/infra"],
            self.names(("github", "https://github.com/acme/fleet"), ("gitlab", "https://gitlab.com/acme/infra")),
        )

    def test_a_slug_another_forge_also_spells_is_named_with_its_host(self):
        # `vcs_client._registered_urls` will not choose a forge for it, so a
        # bare name would reach a two-forge broker hostless and be refused.
        self.assertEqual(
            ["github.com/Acme/Infra", "acme/fleet", "gitlab.com/acme/infra"],
            self.names(
                ("github", "https://github.com/Acme/Infra"),
                ("github", "https://github.com/acme/fleet"),
                ("gitlab", "https://gitlab.com/acme/infra"),
            ),
        )

    def test_a_github_entry_registered_without_a_url_is_named_with_its_host(self):
        # The sandbox client sends only a registration's own URL; a hand-written
        # bare entry has none, so beside another forge it keeps its host here.
        self.assertEqual(
            ["github.com/acme/hand", "acme/fleet", "gitlab.com/acme/infra"],
            self.names(
                ("github", "acme/hand"),
                ("github", "https://github.com/acme/fleet"),
                ("gitlab", "https://gitlab.com/acme/infra"),
            ),
        )
        self.assertEqual(["acme/hand"], self.names(("github", "acme/hand")))

    def test_a_slug_a_context_entry_on_another_forge_spells_is_named_with_its_host(self):
        # Fresh-context review (#2437): the client also reads the context
        # list. A GitLab context repository with the path of a managed GitHub
        # repository (for example, the upstream of a mirror) left the name
        # bare in this list. The client then sent it without a host. Context
        # entries now also count as entries of another forge.
        self.assertEqual(
            ["github.com/acme/infra", "acme/fleet"],
            self.names(
                ("github", "https://github.com/acme/infra"),
                ("github", "https://github.com/acme/fleet"),
                context=(("gitlab", "https://gitlab.com/acme/infra"),),
            ),
        )

    def test_a_slug_a_skipped_entry_spells_is_named_with_its_host(self):
        # Fresh-context review (#2437): the list skips some entries, for
        # example a host with a port or a type that no forge here serves. The
        # client still refuses to select a forge for that slug. Thus the list
        # also adds the host to the slug.
        with self.assertLogs("gitops_workspace", level="WARNING"):
            self.assertEqual(
                ["github.com/acme/fleet", "github.com/acme/forgejo", "acme/infra"],
                self.names(
                    ("github", "https://github.com/acme/fleet"),
                    ("github", "https://github.com/acme/forgejo"),
                    ("github", "https://github.com/acme/infra"),
                    ("gitlab", "https://gitlab.example.com:8443/acme/fleet"),
                    ("forgejo", "https://forgejo.example.com/acme/forgejo"),
                ),
            )

    def test_an_entry_with_no_host_or_no_provider_is_skipped_and_says_why(self):
        with self.assertLogs("gitops_workspace", level="WARNING") as logs:
            self.assertEqual([], self.names(("gitlab", "acme/infra"), ("forgejo", "https://code.example/a/b")))
        joined = "\n".join(logs.output)
        self.assertIn("Register a gitlab repository by its URL", joined)
        self.assertIn("no provider for type 'forgejo'", joined)

    def test_a_host_qualified_name_is_valid_and_a_lookalike_is_not(self):
        valid = ("acme/fleet", "gitlab.com/acme/infra", "gitlab.com/acme/platform/infra", "github.com/acme/fleet")
        invalid = (
            "github.com/acme/fleet/extra",  # GitHub never nests
            "www.github.com/acme/fleet",    # only the canonical spelling is a name
            "https://gitlab.com/acme/x",    # a URL is not a name
            "gitlab.com/acme/../x",
            "gitlab.com/-acme/x",
            "GitLab.com/acme/x",            # the name is what it normalises to, or nothing
            "gitlab.com/acme/x/",
        )
        for repo in valid:
            with self.subTest(repo=repo):
                self.assertTrue(gitops_workspace.is_valid_repo_slug(repo))
        for repo in invalid:
            with self.subTest(repo=repo):
                self.assertFalse(gitops_workspace.is_valid_repo_slug(repo))

    def test_the_namespace_binding_is_a_segment_prefix(self):
        with patch.dict(os.environ, {"GITOPS_ORG": "acme/platform"}, clear=False):
            self.assertEqual(
                "gitlab.com/acme/platform/infra",
                gitops_workspace.validate_repo_org("gitlab.com/acme/platform/infra"),
            )
            for outside in ("gitlab.com/acme/platform-x/infra", "gitlab.com/acme/infra"):
                with self.subTest(repo=outside), self.assertRaises(ValueError):
                    gitops_workspace.validate_repo_org(outside)

    def test_the_github_minters_org_does_not_bind_another_forge(self):
        env = {"GITHUB_ORG": "acme"}
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("GITOPS_ORG", None)
            self.assertEqual("gitlab.com/elsewhere/infra", gitops_workspace.validate_repo_org("gitlab.com/elsewhere/infra"))
            with self.assertRaises(ValueError):
                gitops_workspace.validate_repo_org("elsewhere/fleet")

    def test_the_clone_and_the_committer_are_on_the_repositorys_own_host(self):
        self.assertEqual("https://github.com/acme/fleet.git", gitops_workspace.clone_url("acme/fleet"))
        self.assertEqual(
            "https://gitlab.example.com/acme/platform/infra.git",
            gitops_workspace.clone_url("gitlab.example.com/acme/platform/infra"),
        )
        calls = []
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GIT_AUTHOR_EMAIL", None)
            gitops_workspace.configure_identity(Path("."), lambda argv, cwd: calls.append(argv), repo="gitlab.com/acme/infra")
            gitops_workspace.configure_identity(Path("."), lambda argv, cwd: calls.append(argv))
        emails = [argv[-1] for argv in calls if argv[2] == "user.email"]
        self.assertEqual(["platform-agent@users.noreply.gitlab.com", "platform-agent@users.noreply.github.com"], emails)

    def test_a_nested_name_is_one_directory_under_the_lease(self):
        path = gitops_workspace.workspace_path("gitlab.com/acme/platform/infra", "/r", lease="l")
        self.assertEqual(Path("/r/l/gitlab.com%2Facme%2Fplatform%2Finfra"), path)
        self.assertEqual(Path("/r/l/acme__fleet"), gitops_workspace.workspace_path("acme/fleet", "/r", lease="l"))
        # GitHub named with its host is the same repository, so the same tree.
        self.assertEqual(Path("/r/l/acme__fleet"), gitops_workspace.workspace_path("github.com/acme/fleet", "/r", lease="l"))

    def test_two_nested_names_never_share_a_tree(self):
        # Review: joining on `__` put `a/b__c` and `a__b/c` in one directory.
        one = gitops_workspace.workspace_path("gitlab.com/a/b__c", "/r", lease="l")
        two = gitops_workspace.workspace_path("gitlab.com/a__b/c", "/r", lease="l")
        self.assertNotEqual(one, two)

    def test_a_host_qualified_directory_reads_back_to_its_name(self):
        root = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        holder = gitops_workspace.lease_dir(root, "l")
        holder.mkdir(parents=True)
        gitops_workspace.write_lease(holder, "l", "gitlab.com/a/b__c")
        tree = gitops_workspace.workspace_path("gitlab.com/a/b__c", root, lease="l")
        tree.mkdir()
        self.assertEqual("gitlab.com/a/b__c", gitops_workspace.resolve_repo(workspace=tree))

    def test_a_bare_name_is_lifted_once_the_list_names_a_second_forge(self):
        # Review: an old `--repo owner/name`, lease record or directory was
        # refused against a list that now spells GitHub with its host.
        mixed = ["github.com/acme/fleet", "gitlab.com/acme/infra"]
        self.assertEqual("github.com/acme/fleet", gitops_workspace.qualify("acme/fleet", mixed))
        self.assertEqual("acme/fleet", gitops_workspace.qualify("acme/fleet", ["acme/fleet"]))
        self.assertEqual("gitlab.com/acme/infra", gitops_workspace.qualify("gitlab.com/acme/infra", mixed))
        with patch("gitops_workspace.get_managed_repos", return_value=mixed):
            self.assertEqual("github.com/acme/fleet", gitops_workspace.qualify("acme/fleet"))
        with patch("gitops_workspace.get_managed_repos", side_effect=RuntimeError("unreadable")):
            self.assertEqual("acme/fleet", gitops_workspace.qualify("acme/fleet"))

    def test_a_host_qualified_github_name_is_lowered_once_the_list_is_bare_again(self):
        # Review round 3: a `--repo github.com/acme/fleet` written while a second
        # forge was registered was refused after that forge was removed.
        self.assertEqual("acme/fleet", gitops_workspace.qualify("github.com/acme/fleet", ["acme/fleet"]))
        self.assertEqual(
            "github.com/acme/fleet",
            gitops_workspace.qualify("github.com/acme/fleet", ["github.com/acme/fleet", "gitlab.com/a/b"]),
        )
        # Not GitHub-shaped, so not GitHub's to lower.
        self.assertEqual("github.com/a/b/c", gitops_workspace.qualify("github.com/a/b/c", ["acme/fleet"]))

    def test_qualify_answers_the_lists_spelling_not_the_forge_count(self):
        # Review (#2437): a `github.com/acme/fleet` persisted by a release that
        # qualified every GitHub name beside a second forge compares equal to
        # the bare entry the list now holds, and a bare name to a qualified
        # entry where the list keeps one.
        mixed_bare = ["acme/fleet", "gitlab.com/acme/infra"]
        self.assertEqual("acme/fleet", gitops_workspace.qualify("github.com/acme/fleet", mixed_bare))
        self.assertEqual("acme/fleet", gitops_workspace.qualify("acme/fleet", mixed_bare))
        collided = ["github.com/acme/infra", "gitlab.com/acme/infra"]
        self.assertEqual("github.com/acme/infra", gitops_workspace.qualify("acme/infra", collided))
        self.assertEqual("github.com/Acme/Infra", gitops_workspace.qualify("Acme/Infra", collided))

    def test_a_local_clone_of_another_forges_repository_is_refused_up_front(self):
        # Review: directory mode cloned with GitHub's credential only, so a
        # private GitLab project failed mid-clone naming nothing.
        calls = []
        with self.assertRaises(RuntimeError) as caught:
            gitops_workspace.ensure_workspace(
                "gitlab.com/acme/infra", lambda argv, cwd=None, check=True: calls.append(argv),
                lease="l", root=Path(tempfile.gettempdir()) / "never-used",
            )
        self.assertIn("reaches GitHub only", str(caught.exception))
        self.assertEqual([], calls)

    def test_githubs_noun_is_read_from_the_table_not_the_fallback(self):
        # Review: asserting "pull request" for GitHub passed even when the
        # lookup was broken, because the fallback is the same string.
        with patch.dict(gitops_workspace.FORGE_PROPOSAL_NOUNS, {"github": "change request"}):
            self.assertEqual("change request", gitops_workspace.proposal_noun("acme/fleet"))

    def test_the_forges_noun_comes_from_the_entry_it_was_registered_as(self):
        entries = self.entries(("gitlab", "https://gitlab.example.com/acme/infra"))
        with patch("gitops_workspace.get_managed_repo_entries", return_value=entries):
            self.assertEqual("merge request", gitops_workspace.proposal_noun("gitlab.example.com/acme/infra"))
            self.assertEqual("pull request", gitops_workspace.proposal_noun("acme/fleet"))
            self.assertEqual("pull request", gitops_workspace.proposal_noun("github.com/acme/fleet"))
            self.assertEqual("pull request", gitops_workspace.proposal_noun("code.example/a/b"))


class TestManagedRepoKeyAgreesWithTheBroker(unittest.TestCase):
    """`managed_repo_key` and the broker name the same repository, for every forge the broker serves.

    The broker's reading is its own code: `providers.Registry.resolve`, which
    runs the forge's `parse`, then `credential_proxy._repository_key`. This
    module cannot import either where it runs (the sandbox image ships no
    `providers/`), so it reads a spelling by rules of its own, and this test
    is what holds the two together. A spelling agrees when both name the
    registered repository or neither does.
    """

    # One install per row: the forge's configuration as the registry takes it, and one
    # registered repository. Every class in `providers.AVAILABLE` must have a row.
    INSTALLS = (
        # type, host, path, forge configuration besides provider and host
        ("github", "github.com", "acme/fleet", {}),
        ("github", "ghe.example.com", "acme/fleet", {}),
        ("gitlab", "gitlab.com", "acme/grp/infra", {"token_path": "/nowhere/token", "allowed_paths": ()}),
        ("gitlab", "gitlab.example.com", "grp/apps", {"token_path": "/nowhere/token", "allowed_paths": ()}),
        ("gitea", "git.example.com", "acme/fleet", {"token_path": "/nowhere/token", "allowed_paths": ()}),
        ("bitbucket", "bitbucket.org", "acme/fleet", {"token_path": "/nowhere/token", "allowed_paths": ()}),
        ("bitbucket-datacenter", "bitbucket.example.com", "proj/fleet", {"token_path": "/nowhere/token", "allowed_paths": ()}),
    )
    # The URL layouts of Bitbucket Data Center, tried on every forge: the ones its `parse`
    # reads down to `KEY/slug`, the ones it refuses, and ones that name another repository.
    DATA_CENTER_LAYOUTS = (
        "https://{host}/scm/{path}.git", "https://{host}/scm/{PATH}.git", "{host}/scm/{path}",
        "ssh://git@{host}:7999/{path}.git", "ssh://git@{host}:7999/scm/{path}.git",
        "https://{host}/projects/{key}/repos/{slug}", "https://{host}/projects/{KEY}/repos/{slug}/browse",
        "https://{host}/projects/{key}/repos/{slug}/browse/README.md?at=main",
        "https://{host}/projects/{key}/repos/{slug}/pull-requests/3",
        "https://{host}/users/jo/repos/{slug}", "https://{host}/~jo/{slug}", "https://{host}/scm/~jo/{slug}.git", "~jo/{slug}",
        "https://{host}/scm/{key}", "https://{host}/projects/{key}", "https://{host}/projects/{key}/repos",
        "https://{host}/scm/{path}/extra", "https://{host}/projects/{key}/browse/{slug}", "https://{host}/scm/1bad/{slug}",
        "https://{host}/projects/{key}/repos/other", "https://{host}/scm/other/{slug}.git",
    )
    # Hosts tried on every forge besides the ones the forge itself lists.
    OTHER_HOSTS = ("www.github.com", "ssh.github.com", "www.gitlab.com", "www.bitbucket.org", "bitbucket.io")
    ON_ANY_HOST = ("https://{alias}/{path}.git", "{alias}/{path}", "git@{alias}:{path}.git", "ssh://git@{alias}/{path}.git")
    # With no host at all: the path alone, and Data Center's clone path alone.
    BARE = ("{path}", "scm/{path}")

    # Where the two differ on purpose. Each is asserted in its direction, so one that stops
    # differing fails here and is taken off the list.
    #
    # ssh.github.com is the host of GitHub over SSH on port 443, which a Config Sync root may
    # name and the workload guard reads from the annotation. The broker's github.com forge
    # does not list it (`providers.github.forge.DOTCOM_HOSTS`), so the broker serves no clone
    # from it; this module names the repository so the guard still refuses the switch.
    SANDBOX_NAMES_IT = "this module names the repository and the broker does not"
    # A path with no host. The broker gives it to the install's forge when the install has
    # exactly one; the managed list does not say how many forges an install has, so this
    # module reads one only as a github.com name (`test_a_bare_path_is_a_github_com_repository_and_no_other`).
    BROKER_NAMES_IT = "the broker names the repository and this module does not"
    DIFFERENCES = {
        ("github", "github.com", "https://ssh.github.com/acme/fleet.git"): SANDBOX_NAMES_IT,
        ("github", "github.com", "ssh.github.com/acme/fleet"): SANDBOX_NAMES_IT,
        ("github", "github.com", "git@ssh.github.com:acme/fleet.git"): SANDBOX_NAMES_IT,
        ("github", "github.com", "ssh://git@ssh.github.com/acme/fleet.git"): SANDBOX_NAMES_IT,
        ("github", "ghe.example.com", "acme/fleet"): BROKER_NAMES_IT,
        ("gitlab", "gitlab.com", "acme/grp/infra"): BROKER_NAMES_IT,
        ("gitlab", "gitlab.example.com", "grp/apps"): BROKER_NAMES_IT,
        ("gitea", "git.example.com", "acme/fleet"): BROKER_NAMES_IT,
        ("bitbucket", "bitbucket.org", "acme/fleet"): BROKER_NAMES_IT,
        ("bitbucket-datacenter", "bitbucket.example.com", "proj/fleet"): BROKER_NAMES_IT,
        ("bitbucket-datacenter", "bitbucket.example.com", "scm/proj/fleet"): BROKER_NAMES_IT,
    }

    @staticmethod
    def broker_key(registry, spelling):
        """The broker's key of the repository `spelling` names, or None when it refuses it."""
        import credential_proxy
        from workspace_paths import WorkspaceError

        try:
            forge, repository = registry.resolve(spelling)
        except WorkspaceError:
            return None
        return credential_proxy._repository_key(repository, forge)

    def spellings(self, forge, host, path):
        key, slug = path.split("/", 1)
        fields = {
            "host": host, "path": path, "HOST": host.upper(), "PATH": path.upper(),
            "key": key, "KEY": key.upper(), "slug": slug,
        }
        # What the forge itself emits for the repository.
        clone = forge.clone_url(path)
        clone_path = clone.split("://", 1)[1].split("/", 1)[1]
        spelled = [
            clone, forge.file_url(path).format(ref="main", path="README.md"),
            f"ssh://git@{host}/{clone_path}", f"git@{host}:{clone_path}",
        ]
        table = TestManagedRepoKey.SPELLINGS_OF_ONE_REPOSITORY + TestManagedRepoKey.SPELLINGS_OF_SOMETHING_ELSE
        spelled += [form.format(**fields) for form in table + self.DATA_CENTER_LAYOUTS + self.BARE]
        for alias in sorted({*forge.hosts, *self.OTHER_HOSTS, f"www.{host}"}):
            spelled += [form.format(alias=alias, **fields) for form in self.ON_ANY_HOST]
        return list(dict.fromkeys(spelled))

    def test_every_forge_the_broker_serves_has_an_install_here(self):
        import providers

        self.assertEqual({cls.name for cls in providers.AVAILABLE}, {kind for kind, _host, _path, _extra in self.INSTALLS})

    def test_a_spelling_names_the_registered_repository_here_exactly_when_it_does_at_the_broker(self):
        import providers

        differences = {}
        for cls in providers.AVAILABLE:
            for kind, host, path, extra in self.INSTALLS:
                if kind != cls.name:
                    continue
                registry = providers.Registry({"forges": [{"provider": kind, "host": host, **extra}]})
                forge = registry.forges[0]
                self.assertIsInstance(forge, cls)
                entries = [{"type": kind, "url": f"https://{host}/{path}"}]
                install_host = host if kind == gitops_workspace.GITHUB_REPO_TYPE else "github.com"
                with patch.object(gitops_workspace, "github_host", return_value=install_host):
                    (registered,) = gitops_workspace._repository_keys(entries, gitops_workspace.MANAGED_REPOS_KEY)
                    # Both sides key the registration itself alike, or nothing below means anything.
                    self.assertEqual(registered, self.broker_key(registry, entries[0]["url"]))
                    for spelling in self.spellings(forge, host, path):
                        here = gitops_workspace.managed_repo_key(spelling, entries) == registered
                        there = self.broker_key(registry, spelling) == registered
                        if here != there:
                            differences[(kind, host, spelling)] = self.SANDBOX_NAMES_IT if here else self.BROKER_NAMES_IT
        self.assertEqual(self.DIFFERENCES, differences)

    def test_what_each_forge_emits_for_a_repository_names_it(self):
        # The clone URL a forge hands git, over HTTPS and over SSH, is that repository here: a
        # Config Sync root holds one of them.
        import providers

        for kind, host, path, extra in self.INSTALLS:
            forge = providers.Registry({"forges": [{"provider": kind, "host": host, **extra}]}).forges[0]
            entries = [{"type": kind, "url": f"https://{host}/{path}"}]
            clone = forge.clone_url(path)
            clone_path = clone.split("://", 1)[1].split("/", 1)[1]
            install_host = host if kind == gitops_workspace.GITHUB_REPO_TYPE else "github.com"
            with patch.object(gitops_workspace, "github_host", return_value=install_host):
                for spelling in (clone, f"ssh://git@{host}/{clone_path}", f"git@{host}:{clone_path}"):
                    with self.subTest(kind=kind, spelling=spelling):
                        self.assertEqual(f"{kind}:{host}/{path}", gitops_workspace.managed_repo_key(spelling, entries))


class TestForgeTable(unittest.TestCase):
    """The sandbox-side table of forges, kept in step with the forge classes."""

    def test_the_table_names_every_forge_and_its_noun(self):
        import providers

        self.assertEqual(
            {cls.name: cls.proposal_noun for cls in providers.AVAILABLE},
            gitops_workspace.FORGE_PROPOSAL_NOUNS,
        )


def _shipped_python(dockerfile: str) -> dict[str, set[str]]:
    """Every `agents/**/*.py` a Dockerfile COPYs, mapped to its destinations.

    Every COPY instruction: one line or continued with `\\`, with flags
    (`--chmod=`, `--chown=`) or without. A flag is not a source; `--from=` copies
    from another stage, whose sources are never repository paths.
    """
    import re

    shipped: dict[str, set[str]] = {}
    for block in re.findall(r"^COPY\b((?:[^\n]*\\\n)*[^\n]*)$", dockerfile, re.M):
        parts = [p for p in block.replace("\\\n", " ").split() if not p.startswith("--")]
        if len(parts) < 2:
            continue
        dest = parts[-1]
        for src in parts[:-1]:
            if src.endswith(".py") and src.startswith("agents/"):
                shipped.setdefault(src, set()).add(dest)
    return shipped


class TestNoBrokerImports(unittest.TestCase):
    """The sandbox image ships `gitops_workspace` and none of the broker's modules."""

    def test_the_consumers_work_where_providers_cannot_be_imported(self):
        # Review BLOCKER: a deferred `import providers` failed every consumer
        # in the sandbox, on GitHub-only installs too.
        entries = [
            {"type": "github", "url": "https://github.com/acme/fleet"},
            {"type": "gitlab", "url": "https://gitlab.com/acme/infra"},
        ]
        blocked = {"providers": None, "workspace_paths": None}
        with patch.dict(sys.modules, blocked), \
                patch("gitops_workspace.get_managed_repo_entries", return_value=entries):
            self.assertEqual(
                ["acme/fleet", "gitlab.com/acme/infra"], gitops_workspace.get_managed_repos()
            )
            self.assertEqual("merge request", gitops_workspace.proposal_noun("gitlab.com/acme/infra"))
            self.assertTrue(gitops_workspace.is_valid_repo_slug("gitlab.com/acme/infra"))

    def test_the_module_names_no_broker_module_at_all(self):
        import ast

        tree = ast.parse(Path(gitops_workspace.__file__).read_text())
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
        } | {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        }
        self.assertFalse(imported & {"providers", "workspace_paths", "vcs_broker", "credential_proxy"})

    def test_the_copy_reader_sees_every_shape_of_copy(self):
        # Review round 3: the reader matched only multi-line, flag-less COPYs, so a
        # module shipped by a one-line or `--chmod=` COPY escaped the guard.
        dockerfile = "\n".join([
            "COPY agents/platform/scripts/one.py /opt/defaults/scripts/",
            "COPY --chmod=0755 agents/platform/scripts/two.py /opt/defaults/scripts/two.py",
            "COPY --chown=agent:agent \\",
            "  agents/platform/scripts/three.py \\",
            "  agents/platform/scripts/four.py /opt/vcs/libexec/platform/",
            "COPY --from=builder /src/agents/x.py /opt/x.py",
        ])
        self.assertEqual(
            {
                "agents/platform/scripts/one.py": {"/opt/defaults/scripts/"},
                "agents/platform/scripts/two.py": {"/opt/defaults/scripts/two.py"},
                "agents/platform/scripts/three.py": {"/opt/vcs/libexec/platform/"},
                "agents/platform/scripts/four.py": {"/opt/vcs/libexec/platform/"},
            },
            _shipped_python(dockerfile),
        )

    def test_nothing_the_sandbox_ships_imports_a_broker_module(self):
        # Review: the guard above parsed `gitops_workspace` alone, so a deferred
        # broker import in a consumer -- the BLOCKER's exact shape -- would pass
        # it. Every module the sandbox image ships is read off the Dockerfile's
        # COPY lists, plus every skill's scripts, and walked whole: `ast.walk`
        # sees an import inside a function as well as one at the top.
        import ast
        import glob
        import re

        repo = Path(__file__).resolve().parents[3]
        dockerfile = (repo / "deploy" / "sandbox" / "Dockerfile").read_text()
        shipped = _shipped_python(dockerfile)
        self.assertIn("agents/platform/skills/github-issue-resolver/scripts/resolver.py", shipped)
        self.assertIn("agents/platform/scripts/gitops_workspace.py", shipped)
        # Recursive: the Dockerfile copies the whole skills tree, so a helper
        # nested anywhere under a skill ships too.
        for path in glob.glob(str(repo / "agents/platform/skills/**/*.py"), recursive=True):
            if not Path(path).name.startswith("test_"):
                shipped.setdefault(str(Path(path).relative_to(repo)), set()).add("/opt/defaults/skills/")
        broker = {"providers", "vcs_broker", "credential_proxy"}
        offenders = []
        for src, dests in sorted(shipped.items()):
            tree = ast.parse((repo / src).read_text())
            imported = {
                alias.name.split(".")[0]
                for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
            } | {
                (node.module or "").split(".")[0]
                for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and not node.level
            }
            # The trusted closure ships no `workspace_paths` either.
            barred = broker | ({"workspace_paths"} if "/opt/vcs/libexec/platform/" in dests else set())
            if imported & barred:
                offenders.append(f"{src}: {sorted(imported & barred)}")
        self.assertEqual([], offenders)



class TestDottedBareOwner(unittest.TestCase):
    """Review: a two-segment name with a dotted owner is GitHub's bare slug."""

    def test_two_segments_are_never_host_qualified(self):
        self.assertEqual(("", "my.org/repo"), gitops_workspace.split_host("my.org/repo"))
        self.assertEqual(("gitlab.com", "acme/infra"), gitops_workspace.split_host("gitlab.com/acme/infra"))

    def test_the_org_binding_still_refuses_a_dotted_owner(self):
        with patch.dict(os.environ, {"GITOPS_ORG": "acme"}):
            with self.assertRaises(ValueError):
                gitops_workspace.validate_repo_org("evil.example/repo")

    def test_a_dotted_github_owner_does_not_read_as_a_second_forge(self):
        self.assertEqual("acme/fleet", gitops_workspace.qualify("acme/fleet", ["acme.io/infra"]))
        self.assertEqual("https://github.com/my.org/repo.git", gitops_workspace.clone_url("my.org/repo"))


class TestPortedHostIsSkipped(unittest.TestCase):
    """Review: the parser drops a URL's port, so the skip never fired."""

    def test_an_entry_naming_a_port_is_skipped_with_that_reason(self):
        entries = [
            {"type": "gitlab", "url": "https://gitlab.example.com:8443/acme/infra"},
            {"type": "gitlab", "url": "gitlab.example.com:8443/acme/infra"},
            {"type": "gitea", "url": "gitea.example.com:3000/acme/infra"},
            {"type": "gitea", "url": "git@gitea.example.com:3000/infra"},
            {"type": "gitlab", "url": "https://gitlab.com/acme/infra"},
        ]
        with self.assertLogs(gitops_workspace.LOGGER, level="WARNING") as logs:
            names = gitops_workspace._forge_repo_names(entries, "managed_repos")
        self.assertEqual(
            ["gitea.example.com/3000/infra", "gitlab.com/acme/infra"],
            names,
        )
        self.assertEqual(2, sum("a host with a port is not supported" in line for line in logs.output))
        self.assertEqual(
            1,
            sum(
                "write a Gitea repository with a port as a full URL" in line
                for line in logs.output
            ),
        )


class TestGroupEntryIsSkipped(unittest.TestCase):
    """Review: `https://gitlab.com/acme` came out as `gitlab.com/acme`, which
    every consumer then read as a bare GitHub `owner/name`."""

    def test_an_entry_naming_a_group_is_skipped_as_the_broker_skips_it(self):
        entries = [
            {"type": "gitlab", "url": "https://gitlab.com/acme"},
            {"type": "gitlab", "url": "https://gitlab.com/acme/infra"},
        ]
        with self.assertLogs(gitops_workspace.LOGGER, level="WARNING") as logs:
            names = gitops_workspace._forge_repo_names(entries, "managed_repos")
        self.assertEqual(["gitlab.com/acme/infra"], names)
        self.assertIn("names a group or namespace", "\n".join(logs.output))


class TestManagedReposRegistered(unittest.TestCase):
    """Whether `managed_repos` holds anything, read from the mounted state file."""

    def registered(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / gitops_workspace.MANAGED_REPOS_KEY
            if text is not None:
                state.write_text(text, encoding="utf-8")
            (Path(tmp) / gitops_workspace.CONTEXT_REPOS_KEY).write_text(
                '[{"type": "github", "url": "https://github.com/acme/context"}]', encoding="utf-8"
            )
            with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state)}):
                return gitops_workspace.managed_repos_registered()

    def test_nothing_registered(self):
        for text in (None, "", "  \n", "[]"):
            with self.subTest(text=text):
                self.assertFalse(self.registered(text))

    def test_anything_else_is_registered(self):
        for text in (
            '[{"type": "github", "url": "https://github.com/acme/gitops"}]',
            '[{"url": "https://github.com/acme/gitops"}]',
            "[not json",
            "{}",
        ):
            with self.subTest(text=text):
                self.assertTrue(self.registered(text))


class TestGetGitopsRepo(WorkspaceTestCase):
    """`get_gitops_repo`: the operator's `gitops_repo` key, named as `get_managed_repos` names it."""

    def state(self, managed, gitops=None, github_host=None, context=None):
        (self.tmp_path / "managed_repos").write_text(json.dumps(managed), encoding="utf-8")
        if gitops is not None:
            text = gitops if isinstance(gitops, str) else json.dumps(gitops)
            (self.tmp_path / "gitops_repo").write_text(text, encoding="utf-8")
        if github_host is not None:
            (self.tmp_path / "github_host").write_text(github_host, encoding="utf-8")
        if context is not None:
            (self.tmp_path / "context_repos").write_text(json.dumps(context), encoding="utf-8")

    def read(self):
        env = {"GITOPS_STATE_PATH": str(self.tmp_path / "managed_repos")}
        with patch.dict(os.environ, env), patch("subprocess.run") as run:
            answer = gitops_workspace.get_gitops_repo()
            run.assert_not_called()
            return answer

    def test_github_com_is_bare(self):
        gitops = {"type": "github", "url": "https://github.com/acme/gitops"}
        self.state([{"type": "github", "url": "https://github.com/acme/terraform"}, gitops], gitops)
        self.assertEqual(self.read(), "acme/gitops")

    def test_gitlab_is_host_and_path(self):
        gitops = {"type": "gitlab", "url": "https://gitlab.example.com/platform/infra/gitops"}
        self.state([{"type": "gitlab", "url": "https://gitlab.example.com/platform/terraform"}, gitops], gitops)
        self.assertEqual(self.read(), "gitlab.example.com/platform/infra/gitops")

    def test_github_enterprise_server_is_host_and_path(self):
        gitops = {"type": "github", "url": "https://ghe.example.com/acme/gitops"}
        self.state(
            [gitops, {"type": "github", "url": "https://ghe.example.com/acme/terraform"}],
            gitops,
            github_host="ghe.example.com",
        )
        self.assertEqual(self.read(), "ghe.example.com/acme/gitops")

    def test_the_name_matches_the_managed_list_when_github_is_qualified(self):
        # A GitLab context entry with the same path qualifies the GitHub name.
        gitops = {"type": "github", "url": "https://github.com/acme/gitops"}
        self.state(
            [gitops, {"type": "github", "url": "https://github.com/acme/terraform"}],
            gitops,
            context=[{"type": "gitlab", "url": "https://gitlab.com/acme/gitops"}],
        )
        answer = self.read()
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(self.tmp_path / "managed_repos")}):
            self.assertIn(answer, gitops_workspace.get_managed_repos())
        self.assertEqual(answer, "github.com/acme/gitops")

    def test_another_spelling_of_a_registered_repository_matches(self):
        self.state(
            [{"type": "github", "url": "https://github.com/acme/terraform"},
             {"type": "github", "url": "git@github.com:acme/gitops.git"}],
            {"type": "github", "url": "https://github.com/acme/gitops"},
        )
        self.assertEqual(self.read(), "acme/gitops")

    def test_none_without_a_usable_key(self):
        managed = [{"type": "github", "url": "https://github.com/acme/gitops"},
                   {"type": "github", "url": "https://github.com/acme/terraform"}]
        for gitops in (None, "", "   ", "[not json", '["acme/gitops"]', '{"url": "https://github.com/acme/gitops"}'):
            with self.subTest(gitops=gitops):
                (self.tmp_path / "gitops_repo").unlink(missing_ok=True)
                self.state(managed, gitops)
                self.assertIsNone(self.read())

    def test_none_for_a_repository_that_is_not_registered(self):
        self.state(
            [{"type": "github", "url": "https://github.com/acme/terraform"}],
            {"type": "github", "url": "https://github.com/acme/removed"},
        )
        self.assertIsNone(self.read())

    def test_none_for_a_registered_path_on_another_forge(self):
        self.state(
            [{"type": "github", "url": "https://github.com/acme/gitops"}],
            {"type": "gitlab", "url": "https://gitlab.com/acme/gitops"},
        )
        self.assertIsNone(self.read())


class TestGetContextRepoSpecs(WorkspaceTestCase):
    """Test `get_context_repo_specs` across VCS providers, pins, and deduplication."""

    def state(self, managed, context, github_host=None):
        (self.tmp_path / "managed_repos").write_text(
            json.dumps(managed), encoding="utf-8"
        )
        (self.tmp_path / "context_repos").write_text(
            json.dumps(context), encoding="utf-8"
        )
        if github_host is not None:
            (self.tmp_path / "github_host").write_text(github_host, encoding="utf-8")

    def read_specs(self):
        env = {"GITOPS_STATE_PATH": str(self.tmp_path / "managed_repos")}
        with patch.dict(os.environ, env):
            return gitops_workspace.get_context_repo_specs()

    def test_returns_specs_in_configmap_order_across_vcs_providers(self):
        self.state(
            managed=[{"type": "github", "url": "https://github.com/acme/gitops"}],
            context=[
                {
                    "type": "gitlab",
                    "url": "https://gitlab.com/acme/platform/standards.git",
                    "ref": "curated",
                },
                {
                    "type": "github",
                    "url": "https://github.com/acme/architecture",
                },
                {
                    "type": "gitea",
                    "url": "http://gitea-http.gitea.svc.cluster.local:3000/demo/docs",
                    "ref": "release/2026",
                },
                {
                    "type": "bitbucket",
                    "url": "https://bitbucket.org/acme/runbooks",
                },
                {
                    "type": "bitbucket-datacenter",
                    "url": "https://bitbucket.example.com/scm/plat/rfcs.git",
                    "ref": "approved",
                },
            ],
        )
        self.assertEqual(
            self.read_specs(),
            [
                {"repo": "gitlab.com/acme/platform/standards", "ref": "curated"},
                {"repo": "acme/architecture", "ref": None},
                {
                    "repo": "gitea-http.gitea.svc.cluster.local/demo/docs",
                    "ref": "release/2026",
                },
                {"repo": "bitbucket.org/acme/runbooks", "ref": None},
                {"repo": "bitbucket.example.com/scm/plat/rfcs", "ref": "approved"},
            ],
        )

    def test_skips_refused_ref_and_excludes_managed_repos(self):
        self.state(
            managed=[
                {"type": "github", "url": "https://github.com/Acme/GitOps"},
                {"type": "gitlab", "url": "https://gitlab.com/acme/managed-infra"},
            ],
            context=[
                # Duplicate of managed GitHub repo (different case) -> excluded.
                {"type": "github", "url": "https://github.com/acme/gitops"},
                # Same path on another VCS host -> kept (and qualifies GitHub names).
                {"type": "gitlab", "url": "https://gitlab.com/acme/gitops"},
                # Duplicate of managed GitLab repo -> excluded.
                {"type": "gitlab", "url": "https://gitlab.com/acme/managed-infra"},
                # Refused branch pin -> skipped; later duplicate cannot bypass the refusal.
                {
                    "type": "github",
                    "url": "https://github.com/acme/bad-pin",
                    "ref": "--upload-pack=evil",
                },
                {
                    "type": "github",
                    "url": "https://github.com/acme/bad-pin",
                    "ref": "main",
                },
                # Valid context repo -> kept.
                {
                    "type": "github",
                    "url": "https://github.com/acme/shared-docs",
                    "ref": "curated",
                },
            ],
        )
        with self.assertLogs(gitops_workspace.LOGGER, level="WARNING"):
            specs = self.read_specs()
        self.assertEqual(
            specs,
            [
                {"repo": "gitlab.com/acme/gitops", "ref": None},
                {"repo": "acme/shared-docs", "ref": "curated"},
            ],
        )

    def test_supports_github_enterprise_server_host(self):
        self.state(
            managed=[{"type": "github", "url": "https://ghe.example.com/acme/gitops"}],
            context=[
                {
                    "type": "github",
                    "url": "https://ghe.example.com/acme/runbooks",
                    "ref": "prod",
                }
            ],
            github_host="ghe.example.com",
        )
        self.assertEqual(
            self.read_specs(),
            [{"repo": "ghe.example.com/acme/runbooks", "ref": "prod"}],
        )

    def test_raises_runtime_error_when_state_is_unreadable(self):
        missing_state = self.tmp_path / "missing-dir" / "managed_repos"
        with patch.dict(os.environ, {"GITOPS_STATE_PATH": str(missing_state)}):
            with self.assertRaises(RuntimeError):
                gitops_workspace.get_context_repo_specs()


class TestGitHubRegistrationSlugsTheGatewayMirrors(unittest.TestCase):
    """The broker column of tests/data/github_registration_slugs.json. The
    gateway reads the same rows (a2a/memory/broker_github_slug_test.go), so a
    change to how the broker keys a github entry fails one side until both
    agree on which repositories the planner may cite."""

    def test_extract_github_slug_matches_every_row(self):
        path = Path(__file__).resolve().parents[3] / "tests" / "data" / "github_registration_slugs.json"
        cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
        self.assertGreater(len(cases), 20)
        for case in cases:
            with self.subTest(url=case["url"]):
                self.assertEqual(gitops_workspace.extract_github_slug(case["url"]), case["broker"])

    def test_the_managed_gate_keys_every_row_of_the_shared_table(self):
        # tests/data/managed_repo_keys.json: the gateway reads its gateway
        # column (a2a/memory/broker_github_slug_test.go), so a change to how
        # the gate keys an entry fails one side until both agree on which
        # managed repositories the planner may cite.
        path = Path(__file__).resolve().parents[3] / "tests" / "data" / "managed_repo_keys.json"
        cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
        self.assertGreater(len(cases), 30)
        for case in cases:
            with self.subTest(type=case["type"], url=case["url"], host=case["github_host"]):
                entries = gitops_workspace._parse_repos_json(json.dumps([{"type": case["type"], "url": case["url"]}]))
                with patch("gitops_workspace.github_host", return_value=case["github_host"]):
                    keys = gitops_workspace._repository_keys(entries, "managed_repos")
                self.assertEqual(keys[0] if keys else None, case["broker"])


if __name__ == "__main__":
    unittest.main()
