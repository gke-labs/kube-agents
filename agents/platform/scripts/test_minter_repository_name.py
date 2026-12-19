"""A mint names its repository as the entry that admitted it registers it.

The GitHub minter reads its policy at `<org>/<repo>.yaml`, which the operator
writes from the entry. Each mint door hands the helper the name as registered.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import credential_proxy
import gitops_workspace
import providers

MANAGED = [
    {"type": "github", "url": "https://github.com/Acme/Infra"},
    {"type": "gitlab", "url": "https://gitlab.com/Acme/Infra"},
]
CONTEXT = [{"type": "github", "url": "https://github.com/Acme/Docs"}]
PROJECT = [{"type": "github", "url": "https://github.com/Acme/Plans"}]


def _result(stdout="ghs_token"):
    return credential_proxy.ExecutionResult(
        exit_code=0, stdout=stdout, stderr="", duration_ms=1, truncated=False, timed_out=False
    )


class RegisteredNamesTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("GITHUB_ORG", None)

    def _names(self, *lists, host="github.com", managed=MANAGED, context=CONTEXT, project=PROJECT, bound=None):
        env = {"GITHUB_ORG": bound} if bound is not None else {}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(gitops_workspace, "github_host", return_value=host), \
                mock.patch.object(gitops_workspace, "get_managed_repo_entries", return_value=managed), \
                mock.patch.object(gitops_workspace, "get_context_repo_entries", return_value=context), \
                mock.patch.object(gitops_workspace, "get_project_repo_entries", return_value=project):
            return gitops_workspace.registered_github_names(*lists)

    def test_each_github_entry_maps_its_key_to_its_name_as_registered(self):
        self.assertEqual(
            {"github:github.com/acme/infra": "Acme/Infra"},
            self._names(gitops_workspace.MANAGED_REPOS_KEY),
        )
        self.assertEqual(
            {"github:github.com/acme/docs": "Acme/Docs", "github:github.com/acme/plans": "Acme/Plans"},
            self._names(gitops_workspace.CONTEXT_REPOS_KEY, gitops_workspace.PROJECT_REPOS_KEY),
        )

    def test_only_the_lists_named_are_read(self):
        def unreadable():
            raise RuntimeError("Could not read the repository list")

        with mock.patch.object(gitops_workspace, "github_host", return_value="github.com"), \
                mock.patch.object(gitops_workspace, "get_managed_repo_entries", return_value=MANAGED), \
                mock.patch.object(gitops_workspace, "get_context_repo_entries", side_effect=unreadable), \
                mock.patch.object(gitops_workspace, "get_project_repo_entries", side_effect=unreadable):
            self.assertEqual(
                {"github:github.com/acme/infra": "Acme/Infra"},
                gitops_workspace.registered_github_names(gitops_workspace.MANAGED_REPOS_KEY),
            )

    def test_an_enterprise_entry_is_keyed_under_its_host_and_a_github_com_one_is_skipped(self):
        managed = [
            {"type": "github", "url": "https://ghe.example.com/Acme/Infra"},
            {"type": "github", "url": "https://github.com/Acme/Web"},
        ]
        self.assertEqual(
            {"github:ghe.example.com/acme/infra": "Acme/Infra"},
            self._names(gitops_workspace.MANAGED_REPOS_KEY, host="ghe.example.com", managed=managed),
        )

    def test_the_owner_is_named_as_bound_to_the_minter(self):
        managed = [{"type": "github", "url": "https://github.com/acme/Infra"}]
        for host, url in (("github.com", "https://github.com/acme/Infra"),
                          ("ghe.example.com", "https://ghe.example.com/acme/Infra")):
            key = f"github:{host}/acme/infra"
            with self.subTest(host=host):
                self.assertEqual(
                    {key: "Acme/Infra"},
                    self._names(gitops_workspace.MANAGED_REPOS_KEY, host=host,
                                managed=[{"type": "github", "url": url}], bound="Acme"),
                )
        self.assertEqual(
            {"github:github.com/acme/infra": "acme/Infra"},
            self._names(gitops_workspace.MANAGED_REPOS_KEY, managed=managed),
        )

    def test_an_owner_the_minter_is_not_bound_to_is_kept_as_registered(self):
        managed = [{"type": "github", "url": "https://github.com/other/Infra"}]
        for bound in ("Acme", "", "acme/platform"):
            with self.subTest(bound=bound):
                self.assertEqual(
                    {"github:github.com/other/infra": "other/Infra"},
                    self._names(gitops_workspace.MANAGED_REPOS_KEY, managed=managed, bound=bound),
                )

    def test_the_first_entry_of_a_repository_wins(self):
        managed = [
            {"type": "github", "url": "https://github.com/Acme/Infra"},
            {"type": "github", "url": "https://github.com/ACME/INFRA"},
        ]
        self.assertEqual(
            {"github:github.com/acme/infra": "Acme/Infra"},
            self._names(gitops_workspace.MANAGED_REPOS_KEY, managed=managed),
        )


class MintDoorRegisteredNameTest(unittest.TestCase):
    """Every door that runs the mint helper names the repository as registered."""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        helpers = Path(temp_dir.name)
        (helpers / "github_token_refresh.py").write_text("#!/usr/bin/env python3\n")
        patches = [
            mock.patch.object(credential_proxy, "FORGE_REFRESH_HELPER_DIR", str(helpers)),
            mock.patch.object(gitops_workspace, "github_host", return_value="github.com"),
            mock.patch.object(gitops_workspace, "get_managed_repo_entries", return_value=MANAGED),
            mock.patch.object(gitops_workspace, "get_context_repo_entries", return_value=CONTEXT),
            mock.patch.object(gitops_workspace, "get_project_repo_entries", return_value=PROJECT),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        self.executor.calls = []
        self.executor._request_budget = threading.local()
        # The budget off: the sweep mint's reservation then takes no queue.
        self.executor.children_budget_bytes = None

        def run(argv):
            self.executor.calls.append(list(argv))
            return _result()

        self.executor.execute_internal = run

    def _named(self):
        (argv,) = self.executor.calls
        return argv[-1]

    def test_the_write_refresh_names_the_managed_repository_as_registered(self):
        # The `gh` refresh route calls this with the name the caller sent.
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            self.executor.refresh_forge_credential("github", "acme/INFRA")
        self.assertEqual("Acme/Infra", self._named())

    def test_a_vcs_verbs_credential_refresh_names_the_managed_repository_as_registered(self):
        # A vcs verb's bound credential asks through `ensure`, with the name the
        # request resolved to.
        credential = providers.BrokeredCredential("github", self.executor.refresh_forge_credential)
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            credential.ensure("ACME/infra")
        self.assertEqual("Acme/Infra", self._named())

    def test_the_read_mint_names_the_context_repository_as_registered(self):
        with mock.patch.object(credential_proxy, "repository_role", return_value="context"):
            self.executor.mint_read_credential("github", "acme/docs")
        self.assertEqual(
            [credential_proxy.FORGE_CLASS_EXIT_CODES_FLAG, credential_proxy.FORGE_READ_ONLY_FLAG, "Acme/Docs"],
            self.executor.calls[0][1:],
        )

    def test_the_read_mint_names_the_project_repository_as_registered(self):
        with mock.patch.object(credential_proxy, "repository_role", return_value="project"):
            self.executor.mint_read_credential("github", "ACME/PLANS")
        self.assertEqual("Acme/Plans", self._named())

    def test_the_sweep_mint_names_the_managed_repository_as_registered(self):
        with mock.patch.object(credential_proxy, "repository_role", return_value="managed"):
            self.executor.mint_sweep_credential("github", "acme/infra")
        self.assertEqual(
            [credential_proxy.FORGE_CLASS_EXIT_CODES_FLAG, credential_proxy.FORGE_SWEEP_FLAG, "Acme/Infra"],
            self.executor.calls[0][1:],
        )

    def test_a_repository_no_github_entry_names_is_passed_as_it_came(self):
        # Paired with the tests above: with no entry for it the name is
        # passed through, as every mint did before.
        with mock.patch.object(gitops_workspace, "get_managed_repo_entries", return_value=[]), \
                mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            self.executor.refresh_forge_credential("github", "acme/INFRA")
        self.assertEqual("acme/INFRA", self._named())


if __name__ == "__main__":
    unittest.main()
