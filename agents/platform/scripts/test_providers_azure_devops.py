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

    def test_proposal_tally_bounds_pagination(self) -> None:
        forge = self._build()
        call_count = 0

        def repeating_api(*_a, **_kw):
            nonlocal call_count
            call_count += 1
            return {"value": [{"pullRequestId": i} for i in range(100)]}

        tally = forge.proposal_tally(
            repeating_api,
            "myorg/myproj/infra",
            {"author": "agent@acme.example"},
        )
        self.assertEqual(tally, {"open": 1000, "merged": 1000, "closed": 1000})
        self.assertEqual(call_count, 30)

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
