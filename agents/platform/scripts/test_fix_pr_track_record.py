"""Tests for deterministic per-kind, per-repo track record stamping on fix PRs."""

import http.server
import io
import json
import os
import sqlite3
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
    labels = True
    text_sets_labels = False
    verbs = frozenset({"proposal-create", "proposal-view", "proposal-update"})
    credential = types.SimpleNamespace(ensure=lambda repo: None)

    def refuse_labels(self, verb, payload):
        return None

    def __init__(self, diff: str = NO_PDB_DIFF, state: str = "open"):
        self.diff = diff
        self.state = state
        self.body = ""
        self.calls: list[tuple[str, dict]] = []

    def clone_url(self, repo: str) -> str:
        return f"https://github.com/{repo}.git"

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
                "sourceRevision": "a" * 40,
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
                "sourceRevision": "a" * 40,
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
                "sourceRevision": "a" * 40,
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
        self.assertEqual(vcs_broker.read_track_record(REPO_URL, "no-pdb"), (0, 0))

        vcs_broker.set_track_record([
            {"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 12, "reverted": 0},
            {"repo_key": "github.com/acme/other", "kind": "no-pdb", "clean": 5, "reverted": 2},
        ])
        self.assertEqual(vcs_broker.read_track_record("https://GitHub.com/acme/fleet.git", "no-pdb"), (12, 0))
        self.assertEqual(vcs_broker.read_track_record("git@github.com:acme/other.git", "no-pdb"), (5, 2))
        self.assertEqual(vcs_broker.read_track_record("https://github.com/acme/unseen", "no-pdb"), (0, 0))

        # Cold start from disk after memory reset.
        vcs_broker._track_record = None
        self.assertEqual(vcs_broker.read_track_record(REPO_URL, "no-pdb"), (12, 0))

    def test_set_track_record_rejects_bad_entries(self):
        for bad in (
            "not-a-list",
            [{"repo_key": "", "kind": "no-pdb", "clean": 1, "reverted": 0}],
            [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": True, "reverted": 0}],
            [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": -1, "reverted": 0}],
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
        self.assertIn(f"<!-- automerge-safety: eligible -->\n\n{expected}\n\n---", res["proposal"]["body"])
        self.assertEqual(forge.body, res["proposal"]["body"])

    def test_stamps_clean_merges_with_reverts(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (7, 2))
        res = broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": "## Files\n\n---\n\nFooter", "source": "platform-agent/fix", "target": "main"})
        self.assertIn("7 merged and verified after rollout, 2 reverted", res["proposal"]["body"])

    def test_stamps_first_fix_pr_when_zero_prior_merges(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (0, 0))
        res = broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"})
        self.assertIn("first `no-pdb` fix PR in this repo", res["proposal"]["body"])

    def test_omits_line_and_succeeds_when_store_unavailable_or_raises(self):
        for reader in (lambda repo, kind: None, mock.Mock(side_effect=RuntimeError("db down"))):
            with self.subTest(reader=reader):
                forge = _FakeForge(NO_PDB_DIFF)
                broker = _make_broker(self._tmp.name, forge, reader)
                res = broker.proposal_create({"repository": REPO_URL, "title": "fix", "body": "Adds PDB.", "source": "platform-agent/fix", "target": "main"})
                self.assertEqual(res["proposal"]["number"], 42)
                self.assertEqual(res["proposal"]["body"], "Adds PDB.")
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
                res_other = broker_other.proposal_create({"repository": REPO_URL, "title": "docs", "body": spoofed, "source": "platform-agent/docs", "target": "main"})
                self.assertEqual(res_other["proposal"]["body"], "Body.")
                self.assertNotIn("999", res_other["proposal"]["body"])

                # Fix PR: spoofed count is replaced with broker's deterministic count.
                forge_fix = _FakeForge(NO_PDB_DIFF)
                broker_fix = _make_broker(self._tmp.name, forge_fix, lambda repo, kind: (3, 1))
                res_fix = broker_fix.proposal_create({"repository": REPO_URL, "title": "fix", "body": spoofed, "source": "platform-agent/fix", "target": "main"})
                self.assertNotIn("999", res_fix["proposal"]["body"])
                self.assertIn("3 merged and verified after rollout, 1 reverted", res_fix["proposal"]["body"])

    def test_proposal_update_body_restamps_track_record(self):
        forge = _FakeForge(NO_PDB_DIFF)
        broker = _make_broker(self._tmp.name, forge, lambda repo, kind: (4, 0))
        res = broker.proposal_update({"repository": REPO_URL, "number": 42, "body": "Refreshed body."})
        self.assertIn("4 merged and verified after rollout, 0 reverted", res["proposal"]["body"])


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

    def test_only_chat_role_is_admitted(self):
        self.assertIn(
            (credential_proxy.TRACK_RECORD_PATH, (credential_proxy.CALLER_ROLE_CHAT,)),
            credential_proxy.ROUTE_ROLES,
        )
        for role in ("", "shell", "mcp", "profile", "curator"):
            with self.subTest(role=role):
                status, reply = self._post(role, {"counts": []})
                self.assertEqual(status, 403)
                self.assertEqual(reply["code"], "CALLER_ROLE_FORBIDDEN")

    def test_chat_role_stores_valid_counts_and_rejects_bad_payload(self):
        status, reply = self._post(
            credential_proxy.CALLER_ROLE_CHAT,
            {"counts": [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 9, "reverted": 1}]},
        )
        self.assertEqual((status, reply), (200, {"entries": 1}))
        self.assertEqual(vcs_broker.read_track_record(REPO_URL, "no-pdb"), (9, 1))

        bad_status, _ = self._post(credential_proxy.CALLER_ROLE_CHAT, {"counts": "invalid"})
        self.assertEqual(bad_status, 400)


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
            thread = threading.Thread(target=server.serve_forever, daemon=True)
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
                        {"counts": [{"repo_key": "github.com/acme/fleet", "kind": "no-pdb", "clean": 1, "reverted": 1}]},
                    )
                ],
            )


if __name__ == "__main__":
    unittest.main()
