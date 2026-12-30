#!/usr/bin/env python3
"""Unit tests for the Azure DevOps Repos broker provider."""

from __future__ import annotations

import os
import tempfile
import unittest

import providers
import repo_ref
from providers.credentials import NoCredential, StaticFileCredential
from workspace_paths import WorkspaceError


def _forge_cls():
    return next(cls for cls in providers.AVAILABLE if cls.name == "azure-devops")


class AzureDevOpsForgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.token_path = os.path.join(self.tmpdir.name, "token")
        self.read_token_path = os.path.join(self.tmpdir.name, "read-token")
        with open(self.token_path, "w", encoding="utf-8") as handle:
            handle.write("ado-pat-secret-value\n")

    def _build(
        self,
        *,
        host: str = "dev.azure.com",
        allowed_paths: tuple[str, ...] = ("myorg/myproj",),
        read_token_path: str = "",
        ca_file: str = "",
        identity: str = "",
    ):
        cls = _forge_cls()
        entries = list(
            cls.for_config(
                {
                    "forges": [
                        {
                            "provider": "azure-devops",
                            "host": host,
                            "token_path": self.token_path,
                            "read_token_path": read_token_path,
                            "allowed_paths": allowed_paths,
                            "ca_file": ca_file,
                            "identity": identity,
                        }
                    ]
                }
            )
        )
        self.assertEqual(len(entries), 1)
        return entries[0]

    def test_for_config_validation(self) -> None:
        cls = _forge_cls()
        with self.assertRaises(ValueError):
            cls.for_config(
                {
                    "forges": [
                        {
                            "provider": "azure-devops",
                            "host": "dev.azure.com",
                            "token_path": self.token_path,
                            "allowed_paths": [],
                            "ca_file": "/etc/ssl/ca.crt",
                        }
                    ]
                }
            )
        with self.assertRaises(ValueError):
            cls.for_config(
                {
                    "forges": [
                        {
                            "provider": "azure-devops",
                            "host": "dev.azure.com",
                            "token_path": self.token_path,
                            "allowed_paths": None,
                        }
                    ]
                }
            )
        server = self._build(
            host="ado.example.com",
            allowed_paths=("DefaultCollection",),
            ca_file="/etc/ssl/ado-ca.crt",
        )
        self.assertEqual(server.api_url, "https://ado.example.com")
        self.assertEqual(server.ca_file, "/etc/ssl/ado-ca.crt")

    def test_parse_and_clone_url(self) -> None:
        forge = self._build(allowed_paths=("myorg/myproj",))
        for raw in (
            "https://dev.azure.com/myorg/myproj/_git/infra",
            "https://dev.azure.com/myorg/myproj/_git/infra.git",
            "https://myorg@dev.azure.com/myorg/myproj/_git/infra",
            "dev.azure.com/myorg/myproj/_git/infra",
            "myorg/myproj/infra",
            "myorg/myproj/_git/infra",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(forge.parse(raw), "myorg/myproj/infra")
        self.assertEqual(
            forge.clone_url("myorg/myproj/infra"),
            "https://dev.azure.com/myorg/myproj/_git/infra",
        )
        # Default repo shorthand <org>/_git/<project> -> <org>/<project>/<project>
        self.assertEqual(
            forge.parse("https://dev.azure.com/myorg/_git/myproj"),
            "myorg/myproj/myproj",
        )
        self.assertEqual(
            forge.parse("myorg/_git/myproj"),
            "myorg/myproj/myproj",
        )
        # Double `/_git/` and trailing `_git` segments must not be collapsed twice or accepted.
        server_forge = self._build(host="ado.example.com", allowed_paths=("myorg",))
        for bad_url in (
            "https://dev.azure.com/myorg/_git/_git/infra",
            "dev.azure.com/myorg/_git/_git/infra",
            "https://dev.azure.com/myorg/_git/_git",
            "myorg/_git/_git",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(WorkspaceError):
                    forge.parse(bad_url)
        with self.assertRaises(WorkspaceError):
            server_forge.parse("https://ado.example.com/myorg/_git/_git/infra")
        # Reserved `_git` segments in allowed_paths are rejected at construction so
        # allowedPaths stays aligned with parse() and operator namespace validation.
        for bad_allowed in ("_git", "myorg/_git", "myorg/_GIT"):
            with self.subTest(bad_allowed=bad_allowed):
                with self.assertRaises(ValueError):
                    self._build(allowed_paths=(bad_allowed,))
        # Braced GUIDs and braced logins are rejected at forge construction so
        # ownership checks and readings sweeps never see an unusable identity.
        for bad_identity in ("{0f3b2c1d-aaaa-bbbb-cccc-0123456789ab}", "user{1}"):
            with self.subTest(bad_identity=bad_identity):
                with self.assertRaises(ValueError):
                    self._build(identity=bad_identity)
        bare_guid_forge = self._build(identity="0f3b2c1d-aaaa-bbbb-cccc-0123456789ab")
        self.assertEqual(bare_guid_forge.identity, "0f3b2c1d-aaaa-bbbb-cccc-0123456789ab")
        # Disallowed project
        with self.assertRaises(WorkspaceError) as caught:
            forge.parse("https://dev.azure.com/myorg/otherproj/_git/infra")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.fields.get("code"), "REPOSITORY_NOT_ALLOWED")
        # Org-level allowed_paths allows any project in that org
        org_forge = self._build(allowed_paths=("myorg",))
        self.assertEqual(
            org_forge.parse("https://dev.azure.com/myorg/otherproj/_git/infra"),
            "myorg/otherproj/infra",
        )
        # Two-segment input without _git is rejected by parse
        with self.assertRaises(WorkspaceError):
            org_forge.parse("https://dev.azure.com/myorg/infra")

    def test_repo_ref_knows_dev_azure_com_and_normalizes_git_segment(self) -> None:
        import clean_merges
        import github_scan_gate

        ref = repo_ref.parse("dev.azure.com/myorg/myproj/_git/infra")
        self.assertEqual(ref.host, "dev.azure.com")
        self.assertTrue(ref.host_inferred)
        self.assertEqual(ref.path, "myorg/myproj/infra")

        default_ref = repo_ref.parse("https://dev.azure.com/myorg/_git/myproj")
        self.assertEqual(default_ref.host, "dev.azure.com")
        self.assertEqual(default_ref.path, "myorg/myproj/myproj")

        self.assertEqual(
            clean_merges.repo_key("https://dev.azure.com/myorg/myproj/_git/infra"),
            clean_merges.repo_key("https://dev.azure.com/myorg/myproj/infra"),
        )
        self.assertEqual(
            clean_merges.repo_key("https://dev.azure.com/myorg/myproj/_git/infra"),
            "dev.azure.com/myorg/myproj/infra",
        )
        # Non-dev.azure.com hosts are not rewritten without provider context
        # (so self-hosted GitLab `_git` subgroups stay intact); AzureDevOpsForge.parse
        # collapses `/_git/` for custom Azure DevOps Server hosts.
        self.assertEqual(
            clean_merges.repo_key("https://ado.example.com/DefaultCollection/myproj/_git/infra"),
            "ado.example.com/defaultcollection/myproj/_git/infra",
        )
        server_forge = self._build(host="ado.example.com", allowed_paths=("DefaultCollection",))
        self.assertEqual(
            server_forge.parse("https://ado.example.com/DefaultCollection/myproj/_git/infra"),
            "DefaultCollection/myproj/infra",
        )
        self.assertEqual(
            github_scan_gate._resolve_record_repo(
                {"pull_request": "https://dev.azure.com/myorg/myproj/_git/infra/pullrequest/42"},
                "default/repo",
                ["https://dev.azure.com/myorg/myproj/infra"],
            ),
            "https://dev.azure.com/myorg/myproj/infra",
        )

    def test_read_credential_uses_optional_read_token(self) -> None:
        forge = self._build(read_token_path=self.read_token_path)
        self.assertIsInstance(forge.read_credential("myorg/myproj/infra"), NoCredential)
        with open(self.read_token_path, "w", encoding="utf-8") as handle:
            handle.write("ado-readonly-token\n")
        cred = forge.read_credential("myorg/myproj/infra")
        self.assertIsInstance(cred, StaticFileCredential)
        self.assertEqual(
            cred.headers("myorg/myproj/infra"),
            {"Authorization": "Bearer ado-readonly-token"},
        )

    def test_whoami_configured_and_connection_data(self) -> None:
        configured = self._build(identity="agent@example.com")
        self.assertEqual(configured.whoami(lambda *_a, **_kw: {}), "agent@example.com")

        dynamic = self._build(allowed_paths=("myorg/myproj",))
        calls = []

        def fake_api(method, path, *, params=None, **_kw):
            calls.append((method, path, params))
            return {
                "authenticatedUser": {
                    "id": "11111111-2222-3333-4444-555555555555",
                    "providerDisplayName": "Agent Bot",
                    "properties": {"Account": {"$value": "agent@acme.example"}},
                }
            }

        self.assertEqual(dynamic.whoami(fake_api), "agent@acme.example")
        self.assertEqual(calls[0][1], "myorg/_apis/connectionData")

        # When properties.Account is absent, fall back to `id` (not providerDisplayName)
        # so the login stays compatible with translate.actor() and _AUTHOR_RE.
        self.assertEqual(
            dynamic.whoami(
                lambda *_a, **_kw: {
                    "authenticatedUser": {
                        "id": "11111111-2222-3333-4444-555555555555",
                        "providerDisplayName": "Agent Bot",
                    }
                }
            ),
            "11111111-2222-3333-4444-555555555555",
        )

        def refused_api(*_a, **_kw):
            raise WorkspaceError("unauthorized", status=401)

        self.assertEqual(dynamic.whoami(refused_api), "")

    def test_proposal_handles_null_last_merge_source_commit(self) -> None:
        forge = self._build()
        answer = forge.proposal_view(
            lambda *_a, **_kw: {
                "pullRequestId": 7,
                "title": "Draft",
                "status": "active",
                "creationDate": "2026-10-01T12:00:00Z",
                "lastMergeSourceCommit": None,
                "sourceRefName": "refs/heads/fix",
                "targetRefName": "refs/heads/main",
            },
            "myorg/myproj/infra",
            {"number": 7},
        )
        self.assertEqual(answer["proposal"]["updated"], "2026-10-01T12:00:00Z")
        self.assertEqual(answer["proposal"]["sourceRevision"], "")

    def test_proposal_tally_refuses_past_ceiling(self) -> None:
        forge = self._build()
        guid = "11111111-2222-3333-4444-555555555555"

        def repeating_api(*_a, **_kw):
            return {"value": [{"pullRequestId": i} for i in range(100)]}

        with self.assertRaises(WorkspaceError) as caught:
            forge.proposal_tally(
                repeating_api,
                "myorg/myproj/infra",
                {"author": "agent@acme.example", "authorId": guid},
            )
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_CALL_FAILED")

    def test_author_readings_use_guid_from_whoami_or_filter_client_side(self) -> None:
        guid = "11111111-2222-3333-4444-555555555555"
        # 1. After whoami() resolves connectionData, readings send the GUID as creatorId.
        forge = self._build(allowed_paths=("myorg/myproj",))
        self.assertEqual(
            forge.whoami(
                lambda *_a, **_kw: {
                    "authenticatedUser": {
                        "id": guid,
                        "properties": {"Account": {"$value": "agent@acme.example"}},
                    }
                }
            ),
            "agent@acme.example",
        )
        seen_params = []

        def guid_api(_method, _path, *, params=None, **_kw):
            seen_params.append(dict(params or {}))
            return {
                "value": [
                    {
                        "pullRequestId": 7,
                        "status": "active",
                        "createdBy": {"id": guid, "uniqueName": "agent@acme.example"},
                    }
                ]
            }

        listed = forge.proposal_list_by_author(
            guid_api, "myorg/myproj/infra", {"author": "agent@acme.example", "limit": 10, "page": 1}
        )
        self.assertEqual(listed["count"], 1)
        self.assertEqual(seen_params[-1].get("searchCriteria.creatorId"), guid)
        tally = forge.proposal_tally(guid_api, "myorg/myproj/infra", {"author": "agent@acme.example"})
        self.assertEqual(tally, {"open": 1, "merged": 1, "closed": 1})
        self.assertTrue(all(p.get("searchCriteria.creatorId") == guid for p in seen_params))

        # 2. Without a GUID (e.g., configured UPN identity), readings never pass an
        # email to searchCriteria.creatorId and instead filter client-side.
        configured = self._build(identity="agent@acme.example")
        client_params = []

        def client_api(_method, _path, *, params=None, **_kw):
            client_params.append(dict(params or {}))
            return {
                "value": [
                    {
                        "pullRequestId": 10,
                        "status": "active",
                        "createdBy": {"id": guid, "uniqueName": "agent@acme.example"},
                    },
                    {
                        "pullRequestId": 11,
                        "status": "active",
                        "createdBy": {"id": "22222222-2222-3333-4444-555555555555", "uniqueName": "other@acme.example"},
                    },
                ]
            }

        listed_client = configured.proposal_list_by_author(
            client_api, "myorg/myproj/infra", {"author": "agent@acme.example", "limit": 10, "page": 1}
        )
        self.assertEqual([p["number"] for p in listed_client["proposals"]], [10])
        self.assertNotIn("searchCriteria.creatorId", client_params[-1])
        tally_client = configured.proposal_tally(
            client_api, "myorg/myproj/infra", {"author": "agent@acme.example"}
        )
        self.assertEqual(tally_client, {"open": 1, "merged": 1, "closed": 1})
        self.assertTrue(all("searchCriteria.creatorId" not in p for p in client_params))

    def test_diff_emits_unified_headers_for_downstream_parsers(self) -> None:
        import automerge_edit
        import automerge_eligibility
        import github_scan_gate
        import post_merge_check

        forge = self._build()
        base_sha = "a" * 40
        head_sha = "b" * 40
        files = {
            (base_sha, "/clusters/prod/deploy.yaml"): "replicas: 1\n",
            (head_sha, "/clusters/prod/deploy.yaml"): "replicas: 2\n",
            (head_sha, "/clusters/prod/pdb.yaml"): "apiVersion: policy/v1\nkind: PodDisruptionBudget\n",
            (base_sha, "/clusters/prod/old.yaml"): "obsolete: true\n",
            (base_sha, "/clusters/prod/before.yaml"): "name: app\n",
            (head_sha, "/clusters/prod/after.yaml"): "name: app-v2\n",
        }

        def fake_api(_method, path, *, params=None, **_kw):
            if path.endswith("/pullrequests/42"):
                return {
                    "pullRequestId": 42,
                    "title": "Update manifests",
                    "status": "active",
                    "lastMergeTargetCommit": {"commitId": base_sha},
                    "lastMergeSourceCommit": {"commitId": head_sha},
                }
            if path.endswith("/items"):
                key = (params["versionDescriptor.version"], params["path"])
                return files[key]
            return {
                "allChangesIncluded": True,
                "changes": [
                    {"changeType": "edit", "item": {"path": "/clusters/prod/deploy.yaml"}},
                    {"changeType": "add, edit", "item": {"path": "/clusters/prod/pdb.yaml"}},
                    {"changeType": "delete", "item": {"path": "/clusters/prod/old.yaml"}},
                    {
                        "changeType": "edit, rename",
                        "sourceServerItem": "/clusters/prod/before.yaml",
                        "item": {"path": "/clusters/prod/after.yaml"},
                    },
                    {"changeType": "edit", "item": {"path": "/clusters/prod", "isFolder": True}},
                ],
            }

        diff_text = forge.proposal_view(fake_api, "myorg/myproj/infra", {"number": 42, "diff": True})["diff"]
        self.assertIn("@@ -1 +1 @@\n-replicas: 1\n+replicas: 2", diff_text)
        self.assertIn("new file mode 100644\n", diff_text)
        self.assertEqual(
            github_scan_gate._files_from_diff_text(diff_text),
            [
                "clusters/prod/deploy.yaml",
                "clusters/prod/pdb.yaml",
                "clusters/prod/after.yaml",
            ],
        )
        self.assertEqual(
            post_merge_check.diff_paths(diff_text),
            [
                "clusters/prod/deploy.yaml",
                "clusters/prod/pdb.yaml",
                "clusters/prod/old.yaml",
                "clusters/prod/before.yaml",
                "clusters/prod/after.yaml",
            ],
        )

        # Single added file with combined "add, edit" changeType parses for add-manifest recipes.
        def add_api(_method, path, *, params=None, **_kw):
            if path.endswith("/pullrequests/43"):
                return {
                    "pullRequestId": 43,
                    "status": "active",
                    "lastMergeTargetCommit": {"commitId": base_sha},
                    "lastMergeSourceCommit": {"commitId": head_sha},
                }
            if path.endswith("/items"):
                return "apiVersion: policy/v1\nkind: PodDisruptionBudget\n"
            return {
                "allChangesIncluded": True,
                "changes": [{"changeType": "add, edit", "item": {"path": "/clusters/prod/pdb.yaml"}}],
            }

        add_diff = forge.proposal_view(add_api, "myorg/myproj/infra", {"number": 43, "diff": True})["diff"]
        self.assertEqual(
            automerge_eligibility.added_file_from_diff(add_diff),
            ("clusters/prod/pdb.yaml", "apiVersion: policy/v1\nkind: PodDisruptionBudget\n"),
        )

        # Single modified file parses for edit-manifest recipes (with index blob id + hunks).
        def edit_api(_method, path, *, params=None, **_kw):
            if path.endswith("/pullrequests/44"):
                return {
                    "pullRequestId": 44,
                    "status": "active",
                    "lastMergeTargetCommit": {"commitId": base_sha},
                    "lastMergeSourceCommit": {"commitId": head_sha},
                }
            if path.endswith("/items"):
                return "replicas: 1\n" if params["versionDescriptor.version"] == base_sha else "replicas: 2\n"
            return {
                "allChangesIncluded": True,
                "changes": [{"changeType": "edit", "item": {"path": "/clusters/prod/deploy.yaml"}}],
            }

        edit_diff = forge.proposal_view(edit_api, "myorg/myproj/infra", {"number": 44, "diff": True})["diff"]
        parsed_edit = automerge_edit.modified_file_from_diff(edit_diff)
        self.assertIsNotNone(parsed_edit)
        self.assertEqual(parsed_edit[0], "clusters/prod/deploy.yaml")
        self.assertEqual(parsed_edit[2], automerge_edit.git_blob_id("replicas: 1\n"))

        # Truncated diffs/commits listing (allChangesIncluded=False with empty next page) emits a `#` marker.
        def truncated_api(_method, path, *, params=None, **_kw):
            if path.endswith("/pullrequests/45"):
                return {
                    "pullRequestId": 45,
                    "status": "active",
                    "lastMergeTargetCommit": {"commitId": base_sha},
                    "lastMergeSourceCommit": {"commitId": head_sha},
                }
            if path.endswith("/items"):
                return "replicas: 1\n" if params["versionDescriptor.version"] == base_sha else "replicas: 2\n"
            if int((params or {}).get("$skip", 0)) == 0:
                return {
                    "allChangesIncluded": False,
                    "changes": [{"changeType": "edit", "item": {"path": "/clusters/prod/deploy.yaml"}}],
                }
            return {"allChangesIncluded": False, "changes": []}

        trunc_diff = forge.proposal_view(truncated_api, "myorg/myproj/infra", {"number": 45, "diff": True})["diff"]
        self.assertTrue(any(line.startswith("# diff cut short:") for line in trunc_diff.split("\n")))

        # git apply --reverse --index cleanly reverses the generated unified diff (post-merge step-down path).
        from pathlib import Path
        import subprocess
        with tempfile.TemporaryDirectory() as repo_dir:
            root = Path(repo_dir)
            subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
            (root / "clusters" / "prod").mkdir(parents=True)
            (root / "clusters" / "prod" / "deploy.yaml").write_text("replicas: 2\n", encoding="utf-8")
            (root / "clusters" / "prod" / "pdb.yaml").write_text(
                "apiVersion: policy/v1\nkind: PodDisruptionBudget\n", encoding="utf-8"
            )
            (root / "clusters" / "prod" / "after.yaml").write_text("name: app-v2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            diff_file = root / "pr.diff"
            diff_file.write_text(diff_text, encoding="utf-8")
            applied = subprocess.run(
                ["git", "apply", "--reverse", "--index", str(diff_file)],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertEqual((root / "clusters" / "prod" / "deploy.yaml").read_text(encoding="utf-8"), "replicas: 1\n")
            self.assertFalse((root / "clusters" / "prod" / "pdb.yaml").exists())
            self.assertEqual((root / "clusters" / "prod" / "old.yaml").read_text(encoding="utf-8"), "obsolete: true\n")
            self.assertEqual((root / "clusters" / "prod" / "before.yaml").read_text(encoding="utf-8"), "name: app\n")
            self.assertFalse((root / "clusters" / "prod" / "after.yaml").exists())

    def test_guid_identity_matches_emitted_proposal_author(self) -> None:
        guid = "11111111-2222-3333-4444-555555555555"
        other_guid = "22222222-2222-3333-4444-555555555555"
        own_pr = {
            "pullRequestId": 10,
            "status": "active",
            "createdBy": {"id": guid, "uniqueName": "agent@acme.example"},
            "closedBy": {"id": guid, "uniqueName": "agent@acme.example"},
        }
        foreign_pr = {
            "pullRequestId": 11,
            "status": "active",
            "createdBy": {"id": other_guid, "uniqueName": "other@acme.example"},
        }

        # 1. Configured GUID identity emits the GUID for the install's own PRs, UPN for foreign PRs.
        configured = self._build(identity=guid)
        self.assertEqual(configured.whoami(lambda *_a, **_kw: {}), guid)
        viewed = configured.proposal_view(lambda *_a, **_kw: own_pr, "myorg/myproj/infra", {"number": 10})
        self.assertEqual(viewed["proposal"]["author"], guid)
        listed = configured.proposal_list_by_author(
            lambda *_a, **_kw: {"value": [own_pr]},
            "myorg/myproj/infra",
            {"author": guid, "limit": 10, "page": 1},
        )
        self.assertEqual(listed["proposals"][0]["author"], guid)
        foreign_view = configured.proposal_view(lambda *_a, **_kw: foreign_pr, "myorg/myproj/infra", {"number": 11})
        self.assertEqual(foreign_view["proposal"]["author"], "other@acme.example")

        # 2. connectionData without Account.$value resolves to GUID and aligns proposal/closer authors.
        dynamic = self._build(allowed_paths=("myorg/myproj",))
        self.assertEqual(
            dynamic.whoami(lambda *_a, **_kw: {"authenticatedUser": {"id": guid}}),
            guid,
        )
        closer = dynamic.proposal_closer(lambda *_a, **_kw: own_pr, "myorg/myproj/infra", {"number": 10})
        self.assertEqual(closer["actor"], guid)

    def test_proposal_list_closed_refuses_when_scan_limit_reached_with_more_rows(self) -> None:
        forge = self._build()

        def all_active_api(_method, _path, *, params=None, **_kw):
            skip = int((params or {}).get("$skip", 0))
            top = int((params or {}).get("$top", 100))
            return {
                "value": [
                    {"pullRequestId": skip + i + 1, "status": "active", "title": f"PR {skip + i + 1}"}
                    for i in range(top)
                ]
            }

        with self.assertRaises(WorkspaceError) as caught:
            forge.proposal_list(all_active_api, "myorg/myproj/infra", {"state": "closed", "limit": 30, "page": 1})
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_CALL_FAILED")

    def test_proposal_list_closed_pages_past_1000_without_empty_truncated_pages(self) -> None:
        forge = self._build()
        # 1,050 closed PRs (more than MAX_CONVERSATION_SIZE=1000).
        all_rows = [
            {"pullRequestId": i, "status": "completed", "title": f"PR {i}"}
            for i in range(1, 1051)
        ]

        def paged_api(_method, _path, *, params=None, **_kw):
            skip = int((params or {}).get("$skip", 0))
            top = int((params or {}).get("$top", 100))
            return {"value": all_rows[skip : skip + top]}

        page_11 = forge.proposal_list(paged_api, "myorg/myproj/infra", {"state": "closed", "limit": 100, "page": 11})
        self.assertEqual(page_11["count"], 50)
        self.assertEqual(page_11["proposals"][0]["number"], 1001)
        self.assertFalse(page_11["truncated"])

        page_12 = forge.proposal_list(paged_api, "myorg/myproj/infra", {"state": "closed", "limit": 100, "page": 12})
        self.assertEqual(page_12["count"], 0)
        self.assertFalse(page_12["truncated"])

    def test_file_url_is_omitted_from_capabilities(self) -> None:
        forge = self._build()
        self.assertIsNone(forge.file_url("myorg/myproj/infra"))
        self.assertNotIn("fileUrl", forge.capabilities("myorg/myproj/infra"))

    def test_commit_status_get_maps_states(self) -> None:
        forge = self._build()
        sha = "a" * 40
        for ado_state, want in (
            ("succeeded", "success"),
            ("pending", "pending"),
            ("failed", "failure"),
            ("error", "failure"),
        ):
            answer = forge.commit_status_get(
                lambda *_a, **_kw: {
                    "value": [
                        {
                            "state": ado_state,
                            "description": "check result",
                            "creationDate": "2026-10-01T12:00:00Z",
                            "context": {"name": "kube-agents/risk", "genre": "kube-agents"},
                        }
                    ]
                },
                "myorg/myproj/infra",
                {"revision": sha, "context": "kube-agents/risk"},
            )
            self.assertEqual(answer["status"]["state"], want)

        # Foreign genres (or genre=None) with the same context name are ignored.
        ignored = forge.commit_status_get(
            lambda *_a, **_kw: {
                "value": [
                    {
                        "state": "succeeded",
                        "description": "broker green",
                        "creationDate": "2026-10-01T12:00:00Z",
                        "context": {"name": "kube-agents/automerge", "genre": "kube-agents"},
                    },
                    {
                        "state": "failed",
                        "description": "foreign pipeline",
                        "creationDate": "2026-10-01T12:05:00Z",
                        "context": {"name": "kube-agents/automerge", "genre": "other-tool"},
                    },
                    {
                        "state": "pending",
                        "description": "no genre",
                        "creationDate": "2026-10-01T12:10:00Z",
                        "context": {"name": "kube-agents/automerge", "genre": None},
                    },
                ]
            },
            "myorg/myproj/infra",
            {"revision": sha, "context": "kube-agents/automerge"},
        )
        self.assertEqual(ignored["status"]["state"], "success")
        self.assertEqual(ignored["status"]["description"], "broker green")

        foreign_only = forge.commit_status_get(
            lambda *_a, **_kw: {
                "value": [
                    {
                        "state": "succeeded",
                        "description": "foreign only",
                        "creationDate": "2026-10-01T12:05:00Z",
                        "context": {"name": "kube-agents/automerge", "genre": "other-tool"},
                    }
                ]
            },
            "myorg/myproj/infra",
            {"revision": sha, "context": "kube-agents/automerge"},
        )
        self.assertIsNone(foreign_only["status"])

    def test_capabilities_omit_issues_and_labels(self) -> None:
        forge = self._build()
        caps = forge.capabilities("myorg/myproj/infra")
        self.assertEqual(caps["forge"], "azure-devops")
        self.assertEqual(caps["proposalNoun"], "pull request")
        self.assertIs(caps["labels"], False)
        self.assertIs(caps["acknowledge"], False)
        for verb in providers.ISSUE_VERBS:
            self.assertNotIn(verb, caps["verbs"])
        self.assertNotIn("label-ensure", caps["verbs"])
        self.assertIn("proposal-create", caps["verbs"])

    def test_proposal_url_matchers_accept_azure_devops_pullrequest(self) -> None:
        import dial_state
        import github_scan_gate
        import vcs_broker

        url = "https://dev.azure.com/myorg/myproj/_git/infra/pullrequest/42"
        self.assertEqual(github_scan_gate._parse_pr_number(url), 42)
        self.assertEqual(
            github_scan_gate._repo_from_pr_ref(url),
            "https://dev.azure.com/myorg/myproj/_git/infra",
        )
        match = dial_state._PULL_NUMBER.search(url)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "42")
        self.assertEqual(
            vcs_broker._proposal_repo_url(url),
            "https://dev.azure.com/myorg/myproj/_git/infra",
        )

    def test_unconfigured_dev_azure_com_yields_stub(self) -> None:
        registry = providers.Registry({"forges": []})
        forge, repo = registry.resolve("https://dev.azure.com/myorg/myproj/_git/infra")
        self.assertEqual(forge.name, "azure-devops")
        self.assertEqual(repo, "myorg/myproj/infra")
        self.assertTrue(forge.capabilities(repo)["missing"])

    def test_cold_start_proposal_view_resolves_guid_identity_before_whoami(self) -> None:
        guid = "11111111-2222-3333-4444-555555555555"
        own_pr = {
            "pullRequestId": 10,
            "status": "active",
            "createdBy": {"id": guid, "uniqueName": "agent@acme.example"},
        }
        connection_calls = 0

        def cold_api(_method, path, **_kw):
            nonlocal connection_calls
            if path.endswith("_apis/connectionData"):
                connection_calls += 1
                return {"authenticatedUser": {"id": guid}}
            return own_pr

        # Cold-start forge with no configured identity: proposal_view runs before whoami().
        forge = self._build(allowed_paths=("myorg/myproj",))
        first = forge.proposal_view(cold_api, "myorg/myproj/infra", {"number": 10})
        self.assertEqual(first["proposal"]["author"], guid)
        self.assertEqual(connection_calls, 1)
        # Second proposal_view does not re-probe connectionData.
        second = forge.proposal_view(cold_api, "myorg/myproj/infra", {"number": 10})
        self.assertEqual(second["proposal"]["author"], guid)
        self.assertEqual(connection_calls, 1)
        # Explicit whoami() agrees with proposal_view().
        self.assertEqual(forge.whoami(cold_api), guid)

    def test_unified_hunks_preserves_no_newline_marker_on_double_dash_or_plus_lines(self) -> None:
        import subprocess
        from pathlib import Path

        forge = self._build(identity="agent@acme.example")
        old_text = "select 1;\n-- end"
        new_text = "select 1;\n++ end"

        def fake_api(_method, path, **kw):
            if path.endswith("/pullrequests/42"):
                return {
                    "pullRequestId": 42,
                    "status": "active",
                    "lastMergeTargetCommit": {"commitId": "aaaa111"},
                    "lastMergeSourceCommit": {"commitId": "bbbb222"},
                }
            if path.endswith("/diffs/commits"):
                return {
                    "allChangesIncluded": True,
                    "commonCommit": "aaaa111",
                    "changes": [{"changeType": "edit", "item": {"path": "/query.sql"}}],
                }
            if path.endswith("/items"):
                params = kw.get("params") or {}
                if params.get("versionDescriptor.version") == "aaaa111":
                    return old_text
                if params.get("versionDescriptor.version") == "bbbb222":
                    return new_text
            return {}

        viewed = forge.proposal_view(fake_api, "myorg/myproj/infra", {"number": 42, "diff": True})
        patch = viewed["diff"]
        diff_lines = patch.splitlines()
        self.assertIn("--- end", diff_lines)
        self.assertIn("+++ end", diff_lines)
        self.assertEqual(diff_lines.count("\\ No newline at end of file"), 2)

        with tempfile.TemporaryDirectory() as repo_dir:
            root = Path(repo_dir)
            subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
            (root / "query.sql").write_text(new_text, encoding="utf-8")
            subprocess.run(["git", "add", "query.sql"], cwd=root, check=True)
            diff_file = root / "pr.diff"
            diff_file.write_text(patch, encoding="utf-8")
            applied = subprocess.run(
                ["git", "apply", "--reverse", "--index", str(diff_file)],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertEqual((root / "query.sql").read_text(encoding="utf-8"), old_text)

    def test_proposal_diff_uses_common_commit_when_target_branch_advanced(self) -> None:
        forge = self._build(identity="agent@acme.example")
        commit_a = "aaaa111111111111111111111111111111111111"
        commit_b = "bbbb222222222222222222222222222222222222"
        commit_c = "cccc333333333333333333333333333333333333"
        diff_params_seen: list[dict] = []
        item_versions_seen: list[str] = []

        files_by_commit = {
            commit_a: "replicas: 1\nenv: prod\n",
            commit_b: "replicas: 1\nenv: prod\nmain-only: true\n",
            commit_c: "replicas: 2\nenv: prod\n",
        }

        def fake_api(_method, path, **kw):
            params = kw.get("params") or {}
            if path.endswith("/pullrequests/55"):
                return {
                    "pullRequestId": 55,
                    "status": "active",
                    "lastMergeTargetCommit": {"commitId": commit_b},
                    "lastMergeSourceCommit": {"commitId": commit_c},
                }
            if path.endswith("/diffs/commits"):
                diff_params_seen.append(dict(params))
                return {
                    "allChangesIncluded": True,
                    "baseCommit": commit_b,
                    "commonCommit": commit_a,
                    "targetCommit": commit_c,
                    "changes": [{"changeType": "edit", "item": {"path": "/apps/x.yaml"}}],
                }
            if path.endswith("/items"):
                version = params.get("versionDescriptor.version")
                item_versions_seen.append(version)
                return files_by_commit[version]
            return {}

        viewed = forge.proposal_view(fake_api, "myorg/myproj/infra", {"number": 55, "diff": True})
        diff = viewed["diff"]
        self.assertEqual(len(diff_params_seen), 1)
        self.assertEqual(diff_params_seen[0].get("diffCommonCommit"), "true")
        self.assertEqual(item_versions_seen, [commit_a, commit_c])
        self.assertIn("-replicas: 1", diff)
        self.assertIn("+replicas: 2", diff)
        self.assertNotIn("main-only", diff)

    def test_vcs_readings_rereads_open_azure_devops_pr_when_updated_unchanged(self) -> None:
        import vcs_readings

        forge = self._build(identity="agent@acme.example")
        self.assertFalse(forge.proposal_updated_tracks_activity)

        reviews_by_sweep = [
            [],
            [{"id": "reviewer-1", "uniqueName": "human@acme.example", "vote": 10}],
        ]
        detail_calls = {"open": 0, "merged": 0}
        sweep_index = {"n": 0}

        def fake_api(_method, path, **_kw):
            if path.endswith("/pullrequests/42/reviewers"):
                detail_calls["open"] += 1
                return {"value": reviews_by_sweep[sweep_index["n"]]}
            if path.endswith("/pullrequests/42/threads"):
                return {"value": []}
            if path.endswith("/pullrequests/42/commits"):
                return {"value": []}
            if path.endswith("/pullrequests/42"):
                return {
                    "pullRequestId": 42,
                    "status": "active",
                    "sourceRefName": "refs/heads/fix",
                    "targetRefName": "refs/heads/main",
                }
            if path.endswith("/pullrequests/41/reviewers"):
                detail_calls["merged"] += 1
                return {"value": []}
            if path.endswith("/pullrequests/41/threads"):
                return {"value": []}
            if path.endswith("/pullrequests/41/commits"):
                return {"value": []}
            if path.endswith("/pullrequests/41"):
                return {
                    "pullRequestId": 41,
                    "status": "completed",
                    "sourceRefName": "refs/heads/old",
                    "targetRefName": "refs/heads/main",
                }
            return {"value": []}

        readings = vcs_readings.ReadingsSweep(
            registry=providers.Registry({"forges": []}),
            transport_for=lambda _f, _p: None,
            metrics=None,
            managed_repositories=lambda: frozenset({"https://dev.azure.com/myorg/myproj/infra"}),
        )
        repo_key = "https://dev.azure.com/myorg/myproj/infra"
        readings._bound[repo_key] = vcs_readings._Repository(
            key=repo_key,
            forge=forge,
            path="myorg/myproj/infra",
            host="dev.azure.com",
            transport=None,
            api=fake_api,
        )
        readings._logins[repo_key] = "agent@acme.example"
        readings._emails[repo_key] = frozenset()
        readings._budget = 100

        proposals = [
            {
                "number": 42,
                "state": "open",
                "updated": "2026-10-01T12:00:00Z",
                "created": "2026-10-01T12:00:00Z",
            },
            {
                "number": 41,
                "state": "merged",
                "updated": "2026-09-20T12:00:00Z",
                "created": "2026-09-19T12:00:00Z",
            },
        ]

        # Sweep 1: both open and merged PRs are read.
        readings._refresh_candidates = []
        readings._warm(repo_key, proposals)
        readings._refresh_open_proposals(None)
        open_key = ("dev.azure.com", "myorg/myproj/infra", 42)
        self.assertEqual(detail_calls["open"], 1)
        self.assertEqual(detail_calls["merged"], 1)
        self.assertEqual(readings._cache[open_key].touches, {})

        # Sweep 2: same `updated` timestamp; open PR is re-read via refresh and picks up the new vote,
        # while the merged PR stays cached.
        sweep_index["n"] = 1
        readings._refresh_candidates = []
        unread = readings._warm(repo_key, proposals)
        self.assertEqual(unread, "")
        readings._refresh_open_proposals(None)
        self.assertEqual(detail_calls["open"], 2)
        self.assertEqual(detail_calls["merged"], 1)
        self.assertEqual(
            readings._cache[open_key].touches.get(
                vcs_readings.Touch(vcs_readings.KIND_REVIEW_APPROVED, vcs_readings.ACTOR_HUMAN)
            ),
            1,
        )

    def test_vcs_readings_open_pr_refresh_budget_rotates_and_does_not_starve(self) -> None:
        import vcs_readings

        forge = self._build(identity="agent@acme.example")
        reads_per_pr: dict[int, int] = {n: 0 for n in range(1, 7)}
        repo2_reads: dict[int, int] = {101: 0}

        def make_api(counter: dict[int, int], readings_ref: list):
            def fake_api(_method, path, **_kw):
                readings_ref[0]._calls += 1
                parts = path.rstrip("/").split("/")
                # .../pullrequests/<num> or .../pullrequests/<num>/<subresource>
                pr_idx = parts.index("pullrequests") + 1
                num = int(parts[pr_idx])
                if path.endswith("/reviewers"):
                    counter[num] += 1
                    return {"value": []}
                if path.endswith("/threads") or path.endswith("/commits"):
                    return {"value": []}
                return {
                    "pullRequestId": num,
                    "status": "active",
                    "sourceRefName": f"refs/heads/fix-{num}",
                    "targetRefName": "refs/heads/main",
                }
            return fake_api

        readings_box: list = []
        readings = vcs_readings.ReadingsSweep(
            registry=providers.Registry({"forges": []}),
            transport_for=lambda _f, _p: None,
            metrics=None,
            managed_repositories=lambda: frozenset(),
        )
        readings_box.append(readings)
        repo1 = "https://dev.azure.com/myorg/myproj/repo1"
        repo2 = "https://dev.azure.com/myorg/myproj/repo2"
        readings._bound[repo1] = vcs_readings._Repository(
            key=repo1, forge=forge, path="myorg/myproj/repo1", host="dev.azure.com",
            transport=None, api=make_api(reads_per_pr, readings_box),
        )
        readings._bound[repo2] = vcs_readings._Repository(
            key=repo2, forge=forge, path="myorg/myproj/repo2", host="dev.azure.com",
            transport=None, api=make_api(repo2_reads, readings_box),
        )
        for rk in (repo1, repo2):
            readings._logins[rk] = "agent@acme.example"
            readings._emails[rk] = frozenset()

        repo1_proposals = [
            {"number": n, "state": "open", "updated": "2026-10-01T12:00:00Z", "created": "2026-10-01T12:00:00Z"}
            for n in range(1, 7)
        ]
        repo2_proposals = [
            {"number": 101, "state": "open", "updated": "2026-10-01T12:00:00Z", "created": "2026-10-01T12:00:00Z"}
        ]

        # Each PR detail read takes 4 API calls (reviewers, view, threads, commits).
        # Give a budget of 16 calls per sweep (4 PRs), smaller than the 6 open PRs in repo1.
        # Pass 1: repo1 reads PRs 1..4 (16 calls), PRs 5..6 hit budget -> warming.
        readings._budget = 16
        readings._refresh_candidates = []
        self.assertEqual(readings._warm(repo1, repo1_proposals), vcs_readings.REASON_WARMING)
        self.assertEqual(readings._warm(repo2, repo2_proposals), vcs_readings.REASON_WARMING)
        readings._refresh_open_proposals(None)
        self.assertEqual([reads_per_pr[n] for n in range(1, 7)], [1, 1, 1, 1, 0, 0])
        self.assertEqual(repo2_reads[101], 0)

        # Pass 2: repo1 reads unread PRs 5..6 (8 calls), repo2 reads unread PR 101 (4 calls)
        # BEFORE repo1 refreshes any cached PR! Remaining 4 calls refresh PR 1 (oldest).
        readings._budget = 16
        readings._refresh_candidates = []
        self.assertEqual(readings._warm(repo1, repo1_proposals), "")
        self.assertEqual(readings._warm(repo2, repo2_proposals), "")
        readings._refresh_open_proposals(None)
        self.assertEqual([reads_per_pr[n] for n in range(1, 7)], [2, 1, 1, 1, 1, 1])
        self.assertEqual(repo2_reads[101], 1)

        # Pass 3: all PRs cached (no warming); remaining budget refreshes the next 4 least-recently
        # refreshed PRs (2, 3, 4, 5), advancing rotation past the head of the list.
        readings._budget = 16
        readings._refresh_candidates = []
        self.assertEqual(readings._warm(repo1, repo1_proposals), "")
        self.assertEqual(readings._warm(repo2, repo2_proposals), "")
        readings._refresh_open_proposals(None)
        self.assertEqual([reads_per_pr[n] for n in range(1, 7)], [2, 2, 2, 2, 2, 1])

        # Pass 4: rotation reaches PR 6 and repo2's PR 101, then wraps around.
        readings._budget = 16
        readings._refresh_candidates = []
        self.assertEqual(readings._warm(repo1, repo1_proposals), "")
        self.assertEqual(readings._warm(repo2, repo2_proposals), "")
        readings._refresh_open_proposals(None)
        self.assertGreaterEqual(reads_per_pr[6], 2)
        self.assertGreaterEqual(repo2_reads[101], 2)

    def test_schemeless_self_hosted_default_repo_and_gitlab_git_subgroup(self) -> None:
        import repo_ref

        # Schemeless self-hosted Azure DevOps Server default-repo shorthand reaches the forge intact.
        ref = repo_ref.parse("ado.example.com/myorg/_git/myproj")
        self.assertEqual(ref.host, "")
        self.assertEqual(ref.path, "ado.example.com/myorg/_git/myproj")

        server_forge = self._build(host="ado.example.com", identity="agent@acme.example")
        self.assertEqual(server_forge.parse("ado.example.com/myorg/_git/myproj"), "myorg/myproj/myproj")

        # GitLab repositories with a `_git` subgroup are not rewritten by repo_ref.parse
        # on either gitlab.com or a self-hosted GitLab instance.
        for host in ("gitlab.com", "gitlab.example.com"):
            gl_ref_4 = repo_ref.parse(f"https://{host}/acme/sub/_git/infra")
            self.assertEqual(gl_ref_4.host, host)
            self.assertEqual(gl_ref_4.path, "acme/sub/_git/infra")
            gl_ref_3 = repo_ref.parse(f"https://{host}/acme/_git/infra")
            self.assertEqual(gl_ref_3.host, host)
            self.assertEqual(gl_ref_3.path, "acme/_git/infra")

        gitlab_cls = next(cls for cls in providers.AVAILABLE if cls.name == "gitlab")
        gitlab_forge = list(
            gitlab_cls.for_config(
                {
                    "forges": [
                        {
                            "provider": "gitlab",
                            "host": "gitlab.example.com",
                            "token_path": str(self.token_path),
                            "allowed_paths": ["acme/sub/_git"],
                        }
                    ]
                }
            )
        )[0]
        self.assertEqual(
            gitlab_forge.parse("https://gitlab.example.com/acme/sub/_git/infra"),
            "acme/sub/_git/infra",
        )
        self.assertEqual(
            gitlab_forge.clone_url("acme/sub/_git/infra"),
            "https://gitlab.example.com/acme/sub/_git/infra.git",
        )

    def test_diff_fetch_item_re_raises_transient_and_auth_errors_and_handles_404(self) -> None:
        forge = self._build(identity="agent@acme.example")
        pr_node = {
            "pullRequestId": 42,
            "title": "Edit two files",
            "status": "active",
            "createdBy": {"id": "11111111-1111-1111-1111-111111111111", "uniqueName": "agent@acme.example"},
            "creationDate": "2026-04-01T10:00:00Z",
            "sourceRefName": "refs/heads/fix",
            "targetRefName": "refs/heads/main",
            "lastMergeTargetCommit": {"commitId": "base111"},
            "lastMergeSourceCommit": {"commitId": "head222"},
        }
        diff_answer = {
            "allChangesIncluded": True,
            "commonCommit": "base111",
            "changes": [
                {"changeType": "edit", "item": {"path": "/a.yaml"}},
                {"changeType": "edit", "item": {"path": "/b.yaml"}},
            ],
        }

        # 404 on /items falls back to the hunkless stub comment.
        def api_404(method: str, path: str, *, params=None, body=None, raw=None):
            if path.endswith("/pullrequests/42"):
                return pr_node
            if path.endswith("/threads") or path.endswith("/reviewers"):
                return {"value": []}
            if path.endswith("/diffs/commits"):
                return diff_answer
            if path.endswith("/items"):
                if params.get("path") == "/a.yaml":
                    raise WorkspaceError("not found", status=404, code="FORGE_NOT_FOUND")
                return "old\n" if params.get("versionDescriptor.version") == "base111" else "new\n"
            raise AssertionError(f"unexpected call {method} {path}")

        view = forge.proposal_view(api_404, "myorg/myproj/infra", {"number": 42, "diff": True})
        self.assertIn("# Azure DevOps did not include the changes to a.yaml: file content unavailable or binary", view["diff"])
        self.assertIn("@@ -1 +1 @@", view["diff"])

        # 401, 429, and 502 propagate and abort the loop before fetching later files.
        for status, code in (
            (401, "FORGE_UNAUTHENTICATED"),
            (429, "FORGE_RATE_LIMITED"),
            (502, "FORGE_CALL_FAILED"),
        ):
            item_calls = 0

            def api_fail(method: str, path: str, *, params=None, body=None, raw=None, _s=status, _c=code):
                nonlocal item_calls
                if path.endswith("/pullrequests/42"):
                    return pr_node
                if path.endswith("/threads") or path.endswith("/reviewers"):
                    return {"value": []}
                if path.endswith("/diffs/commits"):
                    return diff_answer
                if path.endswith("/items"):
                    item_calls += 1
                    raise WorkspaceError(f"failed {_s}", status=_s, code=_c)
                raise AssertionError(f"unexpected call {method} {path}")

            with self.assertRaises(WorkspaceError) as ctx:
                forge.proposal_view(api_fail, "myorg/myproj/infra", {"number": 42, "diff": True})
            self.assertEqual(ctx.exception.status, status)
            self.assertEqual(ctx.exception.fields.get("code"), code)
            self.assertEqual(item_calls, 1)


if __name__ == "__main__":
    unittest.main()
