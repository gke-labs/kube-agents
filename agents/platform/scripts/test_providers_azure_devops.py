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

    def test_repo_ref_knows_dev_azure_com(self) -> None:
        ref = repo_ref.parse("dev.azure.com/myorg/myproj/_git/infra")
        self.assertEqual(ref.host, "dev.azure.com")
        self.assertTrue(ref.host_inferred)
        self.assertEqual(ref.path, "myorg/myproj/_git/infra")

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
        import github_scan_gate
        import post_merge_check

        forge = self._build()

        def fake_api(_method, path, *, params=None, **_kw):
            if path.endswith("/pullrequests/42"):
                return {
                    "pullRequestId": 42,
                    "title": "Update manifests",
                    "status": "active",
                    "lastMergeTargetCommit": {"commitId": "a" * 40},
                    "lastMergeSourceCommit": {"commitId": "b" * 40},
                }
            return {
                "changes": [
                    {"changeType": "edit", "item": {"path": "/clusters/prod/deploy.yaml"}},
                    {"changeType": "add", "item": {"path": "/clusters/prod/pdb.yaml"}},
                    {"changeType": "delete", "item": {"path": "/clusters/prod/old.yaml"}},
                    {
                        "changeType": "rename",
                        "sourceServerItem": "/clusters/prod/before.yaml",
                        "item": {"path": "/clusters/prod/after.yaml"},
                    },
                    {"changeType": "edit", "item": {"path": "/clusters/prod", "isFolder": True}},
                ]
            }

        diff_text = forge.proposal_view(fake_api, "myorg/myproj/infra", {"number": 42, "diff": True})["diff"]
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

    def test_unconfigured_dev_azure_com_yields_stub(self) -> None:
        registry = providers.Registry({"forges": []})
        forge, repo = registry.resolve("https://dev.azure.com/myorg/myproj/_git/infra")
        self.assertEqual(forge.name, "azure-devops")
        self.assertEqual(repo, "myorg/myproj/_git/infra")
        self.assertTrue(forge.capabilities(repo)["missing"])


if __name__ == "__main__":
    unittest.main()
