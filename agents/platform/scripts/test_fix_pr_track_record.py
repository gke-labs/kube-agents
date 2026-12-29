"""Tests for deterministic per-kind, per-repo track record stamping on fix PRs."""

import base64
import http.server
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clean_merges
import credential_proxy
import dial_state
import vcs_broker
from fix_recipes import registry

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
REPO_URL = "https://github.com/acme/fleet"
CLUSTER = "acme-prod-1/us-central1/fleet-1"
NS = "shop"
FID = "no-pdb.acme-prod-1-us-central1-fleet-1.shop.deployment-checkout"
FIX = registry.generator("no-pdb")
NAME, TEXT = FIX.generate(
    {"cluster": CLUSTER, "object": "Deployment/checkout", "namespace": NS, "pod_selector": {"matchLabels": {"app": "checkout"}}},
    FID,
)
PATH = f"clusters/fleet-1/{NS}/{NAME}.yaml"


def diff_adding(path: str, text: str) -> str:
    lines = text.split("\n")[:-1]
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..653b552\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
    )


NO_PDB_DIFF = diff_adding(PATH, TEXT)
OTHER_DIFF = diff_adding("README.md", "hello\n")


class _FakeForge:
    name = "github"
    hosts = ("github.com",)
    scheme = "https"
    ca_file = ""
    ca_source = ""
    labels = True
    text_sets_labels = False
    identity_required = False
    verbs = frozenset({"proposal-create", "proposal-list", "proposal-view", "proposal-update"})
    credential = types.SimpleNamespace(ensure=lambda repo: None, git_config=lambda repo: ())

    def refuse_labels(self, verb, payload):
        return None

    def whoami(self, api):
        return "kube-agents-bot"

    def __init__(self, diff: str = NO_PDB_DIFF, state: str = "open", clone_url_override: str = ""):
        self.diff = diff
        self.state = state
        self.body = ""
        self.source_revision = "a" * 40
        self.clone_url_override = clone_url_override
        self.calls: list[tuple[str, dict]] = []

    def clone_url(self, repo: str) -> str:
        return self.clone_url_override or f"https://github.com/{repo}.git"

    def proposal_list(self, api, repo, payload):
        self.calls.append(("proposal-list", dict(payload)))
        return {
            "proposals": [
                {
                    "number": 42,
                    "url": f"https://github.com/{repo}/pull/42",
                    "body": self.body,
                    "state": self.state,
                    "source": payload.get("source", "platform-agent/fix"),
                    "sourceRevision": self.source_revision,
                    "author": "kube-agents-bot",
                }
            ]
        }

    def proposal_create(self, api, repo, payload):
        self.calls.append(("proposal-create", dict(payload)))
        self.body = str(payload.get("body") or "")
        return {
            "proposal": {
                "number": 42,
                "url": f"https://github.com/{repo}/pull/42",
                "title": payload.get("title", ""),
                "body": self.body,
                "state": self.state,
                "source": payload.get("source", "platform-agent/fix"),
                "sourceRevision": self.source_revision,
            }
        }

    def proposal_view(self, api, repo, payload):
        self.calls.append(("proposal-view", dict(payload)))
        return {
            "proposal": {
                "number": payload["number"],
                "body": self.body,
                "state": self.state,
                "source": "platform-agent/fix",
                "sourceRevision": self.source_revision,
            },
            "diff": self.diff,
        }

    def proposal_update(self, api, repo, payload):
        self.calls.append(("proposal-update", dict(payload)))
        if "body" in payload:
            self.body = str(payload["body"])
        return {
            "proposal": {
                "number": payload["number"],
                "body": self.body,
                "state": self.state,
                "source": "platform-agent/fix",
                "sourceRevision": self.source_revision,
            }
        }


def _make_broker(tmp: str, forge: _FakeForge, reader) -> vcs_broker.VcsBroker:
    broker = vcs_broker.VcsBroker(
        Path(tmp) / "scratch",
        git_runner=mock.Mock(),
        track_record_reader=reader,
    )
    bound = vcs_broker.Binding(forge, "acme/fleet", lambda: mock.Mock(), mock.Mock())
    broker._bind = lambda payload: bound
    return broker


class TrackRecordStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_mem = vcs_broker._track_record
        vcs_broker._track_record = None
        self.state_file = Path(self._tmp.name) / "track-record.json"
        patcher = mock.patch.object(vcs_broker, "TRACK_RECORD_STATE_FILE", str(self.state_file))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._restore_mem)

    def _restore_mem(self):
        vcs_broker._track_record = self._orig_mem

    def test_missing_or_corrupt_store_returns_none(self):
        self.assertIsNone(vcs_broker.read_track_record(REPO_URL, "no-pdb"))
        self.state_file.write_text("{not json", encoding="utf-8")
        self.assertIsNone(vcs_broker.read_track_record(REPO_URL, "no-pdb"))

    def test_set_and_read_handles_zero_clean_and_reverted_counts_and_persists(self):
        vcs_broker.set_track_record([])
        self.assertEqual(vcs_broker.read_track_record(REPO_URL, "no-pdb"), (0, 0, 0))

        vcs_broker.set_track_record([
            {"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 12, "reverted": 0, "total": 12},
            {"repo_key": "github.com/acme/other", "kind": "no-pdb", "clean": 5, "reverted": 2, "total": 8},
            {"repo_key": "github.com/acme/soaking", "kind": "no-pdb", "clean": 0, "reverted": 0, "total": 3},
        ])
        self.assertEqual(vcs_broker.read_track_record("https://GitHub.com/acme/fleet.git", "no-pdb"), (12, 0, 12))
        self.assertEqual(vcs_broker.read_track_record("git@github.com:acme/other.git", "no-pdb"), (5, 2, 8))
        self.assertEqual(vcs_broker.read_track_record("https://github.com/acme/soaking", "no-pdb"), (0, 0, 3))
        self.assertEqual(vcs_broker.read_track_record("https://github.com/acme/unseen", "no-pdb"), (0, 0, 0))

        # Cold start from disk after memory reset.
        vcs_broker._track_record = None
        self.assertEqual(vcs_broker.read_track_record(REPO_URL, "no-pdb"), (12, 0, 12))
        self.assertEqual(vcs_broker.read_track_record("https://github.com/acme/soaking", "no-pdb"), (0, 0, 3))

    def test_set_track_record_rejects_bad_entries(self):
        for bad in (
            "not-a-list",
            [{"repo_key": "", "kind": "no-pdb", "clean": 1, "reverted": 0}],
            [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": True, "reverted": 0}],
            [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": -1, "reverted": 0}],
            [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 0, "reverted": 0, "total": -1}],
            [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 0, "reverted": 0, "total": True}],
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    vcs_broker.set_track_record(bad)


class BrokerTrackRecordStampingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_stamps_clean_merges_with_zero_reverts_beside_safety_checks(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (12, 0))
        body = "## Safety checks\n\n**Auto-merge:** eligible.\n\n<!-- automerge-safety: eligible -->\n\n---\n\nFooter"
        res = broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": body, "source": "platform-agent/fix", "target": "main"})
        expected = clean_merges.format_pr_track_record("no-pdb", 12, 0)
        self.assertIn(f"<!-- automerge-safety: eligible -->\n\n{expected}\n\n---", forge.body)
        # Stamped text stays on the forge PR body and is not echoed back to the model.
        self.assertEqual(res["proposal"]["body"], body)
        self.assertNotIn(clean_merges.TRACK_RECORD_MARKER, res["proposal"]["body"])

    def test_stamps_clean_merges_with_reverts(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (7, 2))
        broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": "## Files\n\n---\n\nFooter", "source": "platform-agent/fix", "target": "main"})
        self.assertIn("7 merged and verified after rollout, 2 reverted", forge.body)

    def test_stamps_first_fix_pr_when_zero_prior_merges(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (0, 0, 0))
        broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"})
        self.assertIn("no merged `no-pdb` fix PRs recorded in this repo yet", forge.body)

    def test_stamps_prior_recorded_when_earlier_prs_exist_but_none_clean_or_reverted(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (0, 0, 2))
        broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"})
        self.assertNotIn("no merged `no-pdb` fix PRs recorded", forge.body)
        self.assertIn("0 merged and verified after rollout, 0 reverted (2 prior recorded)", forge.body)

    def test_omits_line_and_succeeds_when_store_unavailable_or_raises(self):
        for reader in (lambda repo, kind: None, mock.Mock(side_effect=RuntimeError("db down"))):
            with self.subTest(reader=reader):
                forge = _FakeForge(NO_PDB_DIFF)
                broker = _make_broker(self._tmp.name, forge, reader)
                res = broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"})
                self.assertEqual(res["proposal"]["number"], 42)
                self.assertEqual(forge.body, "Adds PDB.")
                self.assertNotIn("proposal-update", [c[0] for c in forge.calls])

    def test_strips_spoofed_track_record_from_caller_body(self):
        for spoofed in (
            f"Body.\n\n**Track record (no-pdb in this repo):** 999 merged {clean_merges.TRACK_RECORD_MARKER}",
            "Body.\n\n**Track record (no-pdb in this repo):** 999 merged and verified after rollout, 0 reverted",
        ):
            with self.subTest(spoofed=spoofed):
                # Non-fix PR: spoofed line is stripped and never replaced.
                forge_other = _FakeForge(OTHER_DIFF)
                broker_other = _make_broker(self._tmp.name, forge_other, lambda repo, kind: (12, 0))
                broker_other.proposal_create({"repository": REPO_URL, "title": "docs", "body": spoofed, "source": "platform-agent/docs", "target": "main"})
                self.assertEqual(forge_other.body, "Body.")
                self.assertNotIn("999", forge_other.body)

                # Fix PR: spoofed count is replaced with broker's deterministic count.
                forge_fix = _FakeForge(NO_PDB_DIFF)
                broker_fix = _make_broker(self._tmp.name, forge_fix, lambda repo, kind: (3, 1))
                broker_fix.proposal_create({"repository": REPO_URL, "title": "fix", "body": spoofed, "source": "platform-agent/fix", "target": "main"})
                self.assertNotIn("999", forge_fix.body)
                self.assertIn("3 merged and verified after rollout, 1 reverted", forge_fix.body)

    def test_proposal_update_body_restamps_track_record(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (4, 0, 4))
        res = broker.proposal_update({"repository": REPO_URL, "number": 42, "body": "Refreshed body."})
        self.assertIn("4 merged and verified after rollout, 0 reverted", forge.body)
        self.assertEqual(res["proposal"]["body"], "Refreshed body.")

    def test_bitbucket_datacenter_looks_up_proposal_web_url(self):
        bb_clone = "https://bb.example.com/scm/KEY/slug.git"
        bb_pr = "https://bb.example.com/projects/KEY/repos/slug/pull-requests/5"
        bb_web = "https://bb.example.com/projects/KEY/repos/slug"
        forge = _FakeForge(NO_PDB_DIFF, clone_url_override=bb_clone)
        orig_create = forge.proposal_create
        orig_view = forge.proposal_view

        def bb_create(api, repo, payload):
            out = orig_create(api, repo, payload)
            out["proposal"]["url"] = bb_pr
            return out

        def bb_view(api, repo, payload):
            out = orig_view(api, repo, payload)
            out["proposal"]["url"] = bb_pr
            return out

        forge.proposal_create = bb_create
        forge.proposal_view = bb_view
        seen: list[tuple[str, str]] = []

        def reader(repo_url: str, kind: str):
            seen.append((repo_url, kind))
            if clean_merges.repo_key(repo_url) == clean_merges.repo_key(bb_web):
                return (6, 1, 7)
            return (0, 0, 0)

        broker = vcs_broker.VcsBroker(
            Path(self._tmp.name) / "scratch",
            git_runner=mock.Mock(),
            track_record_reader=reader,
        )
        bound = vcs_broker.Binding(forge, "KEY/slug", lambda: mock.Mock(), mock.Mock())
        broker._bind = lambda payload: bound

        broker.proposal_create(
            {"repository": bb_clone, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"}
        )
        self.assertEqual(seen, [(bb_web, "no-pdb")])
        self.assertIn("6 merged and verified after rollout, 1 reverted", forge.body)

    def _run_git(self, cwd: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
        )
        return res.stdout.strip()

    def _setup_publish_fixture(self, tmp: Path):
        remote = tmp / "remote.git"
        work = tmp / "work"
        remote.mkdir()
        self._run_git(remote, "init", "--bare", "-b", "main")
        self._run_git(tmp, "clone", str(remote), str(work))
        (work / "README.md").write_text("init\n", encoding="utf-8")
        self._run_git(work, "add", "README.md")
        self._run_git(work, "commit", "-m", "init")
        self._run_git(work, "push", "origin", "main")
        base_sha = self._run_git(work, "rev-parse", "HEAD")

        # Create the proposal branch with commit 1 and push it to remote.
        self._run_git(work, "checkout", "-b", "platform-agent/fix")
        (work / "pdb.yaml").write_text("kind: PodDisruptionBudget\n", encoding="utf-8")
        self._run_git(work, "add", "pdb.yaml")
        self._run_git(work, "commit", "-m", "add pdb")
        self._run_git(work, "push", "origin", "platform-agent/fix")

        # Add commit 2 locally and bundle it for publish --advance.
        (work / "unrelated.txt").write_text("extra change\n", encoding="utf-8")
        self._run_git(work, "add", "unrelated.txt")
        self._run_git(work, "commit", "-m", "unrelated change")
        tip_sha = self._run_git(work, "rev-parse", "HEAD")
        bundle_path = tmp / "advance.bundle"
        self._run_git(work, "bundle", "create", str(bundle_path), f"{base_sha}..platform-agent/fix")
        bundle_b64 = base64.b64encode(bundle_path.read_bytes()).decode("ascii")
        return remote, base_sha, tip_sha, bundle_b64

    def _real_git_runner(self, argv, cwd=None, check=True, config=(), **extra):
        res = subprocess.run(
            argv,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
        if check and res.returncode != 0:
            raise vcs_broker.WorkspaceError(res.stderr or res.stdout or "git failed", status=502)
        return res

    def test_publish_advance_strips_stale_banner_when_diff_leaves_recipe(self):
        tmp = Path(self._tmp.name)
        remote, base_sha, tip_sha, bundle_b64 = self._setup_publish_fixture(tmp)
        forge = _FakeForge(NO_PDB_DIFF, clone_url_override=str(remote))
        broker = vcs_broker.VcsBroker(
            tmp / "scratch",
            git_runner=self._real_git_runner,
            track_record_reader=lambda repo, kind: (8, 0, 8),
        )
        bound = vcs_broker.Binding(forge, "acme/fleet", lambda: mock.Mock(), broker._git_for(forge, "acme/fleet"))
        broker._bind = lambda payload: bound

        # Initial proposal_create stamps the banner for the valid no-pdb diff.
        created = broker.proposal_create(
            {"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"}
        )
        self.assertIn(clean_merges.TRACK_RECORD_MARKER, forge.body)
        self.assertNotIn(clean_merges.TRACK_RECORD_MARKER, created["proposal"]["body"])

        # After the push, the PR diff is no longer a recognized recipe.
        forge.diff = OTHER_DIFF
        forge.source_revision = tip_sha
        broker.publish(
            {
                "repository": REPO_URL,
                "branch": "platform-agent/fix",
                "target": "main",
                "clonedFrom": "platform-agent/fix",
                "advance": True,
                "baseRevision": base_sha,
                "bundleBase64": bundle_b64,
            }
        )
        # Banner must be stripped and not re-stamped.
        self.assertNotIn(clean_merges.TRACK_RECORD_MARKER, forge.body)
        self.assertEqual(forge.body, "Adds PDB.")

    def test_publish_advance_restamps_banner_when_diff_still_matches_recipe(self):
        tmp = Path(self._tmp.name)
        remote, base_sha, tip_sha, bundle_b64 = self._setup_publish_fixture(tmp)
        forge = _FakeForge(NO_PDB_DIFF, clone_url_override=str(remote))
        counts_box = [(8, 0, 8)]
        broker = vcs_broker.VcsBroker(
            tmp / "scratch",
            git_runner=self._real_git_runner,
            track_record_reader=lambda repo, kind: counts_box[0],
        )
        bound = vcs_broker.Binding(forge, "acme/fleet", lambda: mock.Mock(), broker._git_for(forge, "acme/fleet"))
        broker._bind = lambda payload: bound

        broker.proposal_create(
            {"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"}
        )
        self.assertIn("8 merged and verified after rollout, 0 reverted", forge.body)

        # Diff still matches no-pdb, and track record has incremented.
        counts_box[0] = (9, 0, 9)
        forge.source_revision = tip_sha
        broker.publish(
            {
                "repository": REPO_URL,
                "branch": "platform-agent/fix",
                "target": "main",
                "clonedFrom": "platform-agent/fix",
                "advance": True,
                "baseRevision": base_sha,
                "bundleBase64": bundle_b64,
            }
        )
        self.assertIn("9 merged and verified after rollout, 0 reverted", forge.body)
        self.assertNotIn("8 merged", forge.body)

    def test_publish_advance_leaves_banner_stripped_if_forge_head_sha_lags(self):
        tmp = Path(self._tmp.name)
        remote, base_sha, _tip_sha, bundle_b64 = self._setup_publish_fixture(tmp)
        forge = _FakeForge(NO_PDB_DIFF, clone_url_override=str(remote))
        broker = vcs_broker.VcsBroker(
            tmp / "scratch",
            git_runner=self._real_git_runner,
            track_record_reader=lambda repo, kind: (8, 0, 8),
        )
        bound = vcs_broker.Binding(forge, "acme/fleet", lambda: mock.Mock(), broker._git_for(forge, "acme/fleet"))
        broker._bind = lambda payload: bound

        broker.proposal_create(
            {"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"}
        )
        self.assertIn(clean_merges.TRACK_RECORD_MARKER, forge.body)

        # Forge still reports the pre-push sourceRevision; post-push re-stamp must fail closed.
        broker.publish(
            {
                "repository": REPO_URL,
                "branch": "platform-agent/fix",
                "target": "main",
                "clonedFrom": "platform-agent/fix",
                "advance": True,
                "baseRevision": base_sha,
                "bundleBase64": bundle_b64,
            }
        )
        self.assertNotIn(clean_merges.TRACK_RECORD_MARKER, forge.body)
        self.assertEqual(forge.body, "Adds PDB.")


class CredentialProxyTrackRecordRouteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_mem = vcs_broker._track_record
        vcs_broker._track_record = None
        patcher = mock.patch.object(
            vcs_broker, "TRACK_RECORD_STATE_FILE", str(Path(self._tmp.name) / "track-record.json")
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._restore_mem)

    def _restore_mem(self):
        vcs_broker._track_record = self._orig_mem

    def _post(self, role: str, payload: object) -> tuple[int, dict]:
        body = json.dumps(payload).encode()
        handler = credential_proxy.CredentialProxyHandler.__new__(credential_proxy.CredentialProxyHandler)
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.path = credential_proxy.TRACK_RECORD_PATH
        replies: list[tuple[int, dict]] = []
        handler._json = lambda status, data: replies.append((int(status), data))
        principal = credential_proxy.Principal(workload="w", uid="u", role=role, pod="p", pod_uid="u")
        handler._handle_track_record_post(principal)
        return replies[0]

    def test_only_the_chat_role_and_session_kvs_role_are_admitted(self):
        self.assertIn(
            (
                credential_proxy.TRACK_RECORD_PATH,
                (credential_proxy.CALLER_ROLE_CHAT, credential_proxy.CALLER_ROLE_SESSION_KV),
            ),
            credential_proxy.ROUTE_ROLES,
        )
        for role in ("", "shell", "mcp", "profile", "curator", "session"):
            with self.subTest(role=role):
                status, reply = self._post(role, {"counts": []})
                self.assertEqual(status, 403)
                self.assertEqual(reply["code"], "CALLER_ROLE_FORBIDDEN")

    def test_chat_role_stores_valid_counts_and_rejects_bad_payload(self):
        status, reply = self._post(
            credential_proxy.CALLER_ROLE_CHAT,
            {"counts": [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 9, "reverted": 1, "total": 11}]},
        )
        self.assertEqual((status, reply), (200, {"entries": 1}))
        self.assertEqual(vcs_broker.read_track_record(REPO_URL, "no-pdb"), (9, 1, 11))

        bad_status, _ = self._post(credential_proxy.CALLER_ROLE_CHAT, {"counts": "invalid"})
        self.assertEqual(bad_status, 400)

    def test_session_kvs_own_role_stores_valid_counts(self):
        status, reply = self._post(
            credential_proxy.CALLER_ROLE_SESSION_KV,
            {"counts": [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 4, "reverted": 0, "total": 5}]},
        )
        self.assertEqual((status, reply), (200, {"entries": 1}))
        self.assertEqual(vcs_broker.read_track_record(REPO_URL, "no-pdb"), (4, 0, 5))


class DialStateReportTrackRecordTest(unittest.TestCase):
    def test_reports_sqlite_summary_to_broker_and_handles_unreadable_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "session_kv.db"
            token_path = Path(tmp) / "token"
            token_path.write_text("chat-token\n", encoding="utf-8")
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    "CREATE TABLE post_merge_records (url TEXT PRIMARY KEY, repo TEXT, kind TEXT, "
                    "environment TEXT, outcome TEXT, merged_at TEXT, human_edited INTEGER, reverted_at TEXT)"
                )
                conn.execute(
                    "INSERT INTO post_merge_records VALUES (?, ?, 'no-pdb', 'dev', 'verified_fixed', ?, 0, NULL)",
                    ("https://github.com/acme/fleet/pull/1", REPO_URL, (NOW - timedelta(days=2)).isoformat()),
                )
                conn.execute(
                    "INSERT INTO post_merge_records VALUES (?, ?, 'no-pdb', 'dev', 'still_broken', ?, 0, ?)",
                    ("https://github.com/acme/fleet/pull/2", REPO_URL, (NOW - timedelta(days=1)).isoformat(), NOW.isoformat()),
                )
                conn.commit()

            seen: list[tuple[str, str, dict]] = []

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length))
                    seen.append((self.path, self.headers.get("Authorization", ""), body))
                    resp = json.dumps({"entries": len(body.get("counts", []))}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)

                def log_message(self, *args):
                    pass

            server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)

            env = {
                "CREDENTIAL_PROXY_URL": f"http://127.0.0.1:{server.server_port}",
                "CREDENTIAL_PROXY_TOKEN_FILE": str(token_path),
                "KUBEAGENTS_POST_MERGE_CHECK": "silent",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertTrue(dial_state.report_track_record(db_path=str(db_path), now=NOW))
                self.assertFalse(dial_state.report_track_record(db_path=str(Path(tmp) / "missing.db"), now=NOW))

            # When KUBEAGENTS_POST_MERGE_CHECK is off, nothing is reported so the broker omits the line.
            with mock.patch.dict(os.environ, {**env, "KUBEAGENTS_POST_MERGE_CHECK": "off"}, clear=False):
                self.assertFalse(dial_state.report_track_record(db_path=str(db_path), now=NOW))

            self.assertEqual(
                seen,
                [
                    (
                        "/v1/track-record",
                        "Bearer chat-token",
                        {"counts": [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 1, "reverted": 1, "total": 2}]},
                    )
                ],
            )


if __name__ == "__main__":
    unittest.main()
