import json
import os
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gitops_preflight

SCRIPT = Path(__file__).resolve().parent / "gitops_preflight.py"
REPO = "acme/fleet"
ENTRY = [{"type": "github", "url": f"https://github.com/{REPO}"}]


class _StateDir:
    """A mounted /etc/gitops stand-in: the directory, with or without the key."""

    def __init__(self, entries=None):
        self.entries = entries

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        state_file = Path(self.tmp.name) / "managed_repos"
        if self.entries is not None:
            state_file.write_text(json.dumps(self.entries), encoding="utf-8")
        self.env = patch.dict(os.environ, {"GITOPS_STATE_PATH": str(state_file)})
        self.env.start()
        return state_file

    def __exit__(self, *exc):
        self.env.stop()
        self.tmp.cleanup()


class PreflightAnswersInOneLine(unittest.TestCase):
    """Whoever runs this treats its line as final, so each state's first word
    and exit code are pinned here."""

    def test_a_mount_without_the_key_is_no_registered_repo(self):
        with _StateDir(entries=None):
            code, line = gitops_preflight.preflight()
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertTrue(line.startswith("NO_REGISTERED_REPO: "), line)
        self.assertIn('kanban_block(kind="needs_input")', line)
        self.assertIn("spec.integration.repositories", line)

    def test_an_empty_list_is_no_registered_repo(self):
        with _StateDir(entries=[]):
            code, line = gitops_preflight.preflight()
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertTrue(line.startswith("NO_REGISTERED_REPO: "), line)

    def test_a_registered_repository_is_named(self):
        with _StateDir(entries=ENTRY):
            code, line = gitops_preflight.preflight()
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code)
        self.assertEqual(f"REGISTERED: {REPO}", line)

    def test_an_unregistered_name_is_no_registered_repo_for_that_name(self):
        with _StateDir(entries=ENTRY):
            code, line = gitops_preflight.preflight("acme/other")
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertIn("acme/other is not registered", line)

    def test_other_spellings_of_a_registered_name_are_the_same_repository(self):
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        for spelling in (
            "Acme/Fleet",
            "github.com/acme/fleet",
            "https://github.com/acme/fleet/",
            "https://github.com/acme/fleet.git",
            "git@github.com:acme/fleet.git",
            "https://GitHub.com/Acme/Fleet",
            "https://www.github.com/acme/fleet",
            "ssh://git@ssh.github.com:443/acme/fleet.git",
        ):
            with self.subTest(spelling=spelling), _StateDir(entries=ENTRY), patch(
                "subprocess.run", return_value=answered
            ):
                code, line = gitops_preflight.preflight(spelling)
            self.assertEqual(gitops_preflight.EXIT_REGISTERED, code, line)

    def test_the_reach_probe_spends_the_credential(self):
        # `capabilities` answers without the network, so it cannot tell a
        # repository the credential reads from one it does not.
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with _StateDir(entries=ENTRY), patch("subprocess.run", return_value=answered) as run:
            gitops_preflight.preflight(REPO)
        argv = run.call_args.args[0]
        self.assertIn("proposal", argv)
        self.assertNotIn("capabilities", argv)

    def test_a_registered_repository_the_broker_cannot_reach_is_unreachable(self):
        refused = subprocess.CompletedProcess(
            [], 1, stdout=json.dumps({"error": "403 Forbidden", "code": "FORGE_FORBIDDEN"}, indent=2), stderr=""
        )
        with _StateDir(entries=ENTRY), patch("subprocess.run", return_value=refused):
            code, line = gitops_preflight.preflight(REPO)
        self.assertEqual(gitops_preflight.EXIT_REPO_UNREACHABLE, code)
        self.assertTrue(line.startswith(f"REPO_UNREACHABLE: {REPO}: "), line)
        self.assertIn("403 Forbidden", line)

    def test_a_broker_or_forge_that_cannot_answer_is_broker_unavailable(self):
        answers = {
            "rate limited": json.dumps({"error": "slow down", "code": "FORGE_RATE_LIMITED"}),
            "forge outage": json.dumps({"error": "the forge is having its own problems", "code": "FORGE_UNAVAILABLE"}),
            "route unsupported": json.dumps({"error": "roll the image", "code": "BROKER_ROUTE_UNSUPPORTED"}),
            "broker down": json.dumps({"error": "the broker at http://x could not be reached: refused. Retry shortly."}),
        }
        for desc, stdout in answers.items():
            failed = subprocess.CompletedProcess([], 1, stdout=stdout, stderr="")
            with self.subTest(desc), _StateDir(entries=ENTRY), patch("subprocess.run", return_value=failed):
                code, line = gitops_preflight.preflight(REPO)
            self.assertEqual(gitops_preflight.EXIT_BROKER_UNAVAILABLE, code, line)
            self.assertTrue(line.startswith("BROKER_UNAVAILABLE: "), line)
            self.assertIn("not a registration problem", line)
            self.assertNotIn("retried once", line)
            self.assertIn("says what to fix", line)

    def test_entries_that_are_all_unusable_are_named_not_called_missing(self):
        unusable = [{"type": "github", "url": "https://github.example.com:8443/acme/fleet"}]
        with _StateDir(entries=unusable):
            code, line = gitops_preflight.preflight()
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertIn("not usable", line)
        self.assertIn("github.example.com:8443/acme/fleet", line)

    def test_a_repository_the_broker_does_not_manage_is_no_registered_repo(self):
        refused = subprocess.CompletedProcess(
            [], 1, stdout=json.dumps({"error": "not managed", "code": "REPOSITORY_NOT_MANAGED"}), stderr=""
        )
        with _StateDir(entries=ENTRY), patch("subprocess.run", return_value=refused):
            code, line = gitops_preflight.preflight(REPO)
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertTrue(line.startswith("NO_REGISTERED_REPO: the broker does not manage"), line)

    def test_registered_answers_in_the_lists_spelling(self):
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with _StateDir(entries=ENTRY), patch("subprocess.run", return_value=answered) as run:
            code, line = gitops_preflight.preflight("https://GitHub.com/Acme/Fleet.git")
        self.assertEqual(f"REGISTERED: {REPO}", line)
        self.assertIn(REPO, run.call_args.args[0])

    def test_an_unregistered_url_is_never_echoed_with_userinfo(self):
        with _StateDir(entries=ENTRY):
            code, line = gitops_preflight.preflight("https://user:s3cret@github.com/acme/other")
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertNotIn("s3cret", line)

    def test_an_unparseable_multi_line_repo_is_echoed_on_one_line(self):
        with _StateDir(entries=ENTRY):
            code, line = gitops_preflight.preflight("not a\nrepo\nat all")
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertEqual(1, len(line.splitlines()))

    def test_a_multi_line_read_error_stays_one_line(self):
        with patch.object(
            gitops_preflight.gitops_workspace, "get_managed_repos", side_effect=RuntimeError("a\nb\nc")
        ):
            code, line = gitops_preflight.preflight()
        self.assertEqual(1, len(line.splitlines()))

    def test_a_github_browser_url_names_its_repository(self):
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        for url in ("https://github.com/acme/fleet/tree/main", "https://github.com/acme/fleet/pull/12"):
            with self.subTest(url=url), _StateDir(entries=ENTRY), patch("subprocess.run", return_value=answered):
                code, line = gitops_preflight.preflight(url)
            self.assertEqual(f"REGISTERED: {REPO}", line)

    def test_a_reachable_registered_repository_is_registered(self):
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with _StateDir(entries=ENTRY), patch("subprocess.run", return_value=answered):
            code, line = gitops_preflight.preflight(REPO)
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code)
        self.assertEqual(f"REGISTERED: {REPO}", line)

    def test_an_unreadable_registry_is_state_unreadable(self):
        with patch.object(
            gitops_preflight.gitops_workspace, "get_managed_repos", side_effect=RuntimeError("boom")
        ):
            code, line = gitops_preflight.preflight()
        self.assertEqual(gitops_preflight.EXIT_STATE_UNREADABLE, code)
        self.assertTrue(line.startswith("STATE_UNREADABLE: "), line)

    def test_the_exit_codes_are_distinct_and_only_registered_is_zero(self):
        codes = {
            gitops_preflight.EXIT_REGISTERED,
            gitops_preflight.EXIT_NO_REGISTERED_REPO,
            gitops_preflight.EXIT_REPO_UNREACHABLE,
            gitops_preflight.EXIT_STATE_UNREADABLE,
            gitops_preflight.EXIT_BROKER_UNAVAILABLE,
        }
        self.assertEqual(5, len(codes))
        self.assertEqual(0, gitops_preflight.EXIT_REGISTERED)


class TheOperatorReadsTheFactFirst(unittest.TestCase):
    """A blocked card's reason reaches the operator, and a clipped notice keeps
    its start (review on #3003): the fact and the remedy lead, the worker's
    stop instruction ends the line."""

    def test_the_stop_instruction_ends_every_stop_line(self):
        lines = []
        with _StateDir(entries=None):
            lines.append(gitops_preflight.preflight()[1])
        unusable = [{"type": "github", "url": "https://github.example.com:8443/acme/fleet"}]
        with _StateDir(entries=unusable):
            lines.append(gitops_preflight.preflight()[1])
        with _StateDir(entries=ENTRY):
            lines.append(gitops_preflight.preflight("acme/other")[1])
        with patch.object(gitops_preflight.gitops_workspace, "get_managed_repos", side_effect=RuntimeError("boom")):
            lines.append(gitops_preflight.preflight()[1])
        for line in lines:
            with self.subTest(line=line[:40]):
                self.assertTrue(line.endswith(gitops_preflight.STOP), line)
                self.assertEqual(1, line.count("Stop now:"), line)

    def test_the_no_repository_line_names_the_remedy_before_the_stop(self):
        with _StateDir(entries=None):
            line = gitops_preflight.preflight()[1]
        self.assertLess(line.index("spec.integration.repositories"), line.index("Stop now:"))


class ListingShowsBothRegistries(unittest.TestCase):
    """`--list` is for SOUL.md's repository resolution: managed versus context."""

    def test_nothing_registered_lists_none_twice_then_stops(self):
        # #3077: a worker read "MANAGED: none" at exit 0 as an answer and ran
        # a direct delete. The empty list now carries the bare form's stop.
        with _StateDir(entries=None):
            code, text = gitops_preflight.listing()
            _, stop = gitops_preflight.preflight()
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertEqual(f"MANAGED: none\nCONTEXT: none\n{stop}", text)
        self.assertTrue(stop.startswith("NO_REGISTERED_REPO: "), stop)

    def test_unusable_managed_entries_are_listed_as_unusable_not_none(self):
        unusable = [{"type": "github", "url": "https://github.example.com:8443/acme/fleet"}]
        with _StateDir(entries=unusable):
            code, text = gitops_preflight.listing()
        self.assertTrue(text.startswith("MANAGED: none usable (1 registered, unusable: "), text)
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertIn("\nNO_REGISTERED_REPO: 1 registered entry is not usable", text)

    def test_the_stop_comes_from_the_same_read_as_the_managed_line(self):
        # A registration landing between two reads must not print
        # "MANAGED: none" above a REGISTERED line: the stop is built from the
        # list the MANAGED line printed, not from a second get_managed_repos().
        reads = iter([[], [REPO], [REPO], [REPO]])
        with _StateDir(entries=None), patch.object(
            gitops_preflight.gitops_workspace, "get_managed_repos", side_effect=lambda: next(reads)
        ):
            code, text = gitops_preflight.listing()
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code)
        self.assertTrue(text.splitlines()[-1].startswith("NO_REGISTERED_REPO: "), text)
        self.assertNotIn("REGISTERED: ", text.replace("NO_REGISTERED_REPO: ", ""))

    def test_the_list_as_a_command_exits_3_on_an_empty_registry(self):
        with _StateDir(entries=None):
            out = io.StringIO()
            with patch("sys.stdout", out):
                code = gitops_preflight.main(["--list"])
        self.assertEqual(3, code)
        self.assertEqual("NO_REGISTERED_REPO", out.getvalue().splitlines()[-1].split(":")[0])

    def test_managed_and_context_are_listed_apart(self):
        context = [{"type": "github", "url": "https://github.com/acme/tf-live", "ref": "prod"}]
        with _StateDir(entries=ENTRY) as state_file:
            (state_file.parent / "context_repos").write_text(json.dumps(context), encoding="utf-8")
            code, text = gitops_preflight.listing()
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code)
        self.assertEqual(f"MANAGED: {REPO}\nCONTEXT: github.com/acme/tf-live@prod", text)

    def test_a_context_entry_with_a_refused_ref_says_it_is_not_searched(self):
        context = [{"type": "github", "url": "https://github.com/acme/tf-live", "ref": "-evil"}]
        with _StateDir(entries=ENTRY) as state_file:
            (state_file.parent / "context_repos").write_text(json.dumps(context), encoding="utf-8")
            code, text = gitops_preflight.listing()
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code)
        self.assertIn("ref-refused", text)
        self.assertIn("not-searched", text)

    def test_userinfo_in_a_context_url_is_never_printed(self):
        context = [{"type": "github", "url": "https://x-access-token:s3cret@github.com/acme/tf-live"}]
        with _StateDir(entries=ENTRY) as state_file:
            (state_file.parent / "context_repos").write_text(json.dumps(context), encoding="utf-8")
            code, text = gitops_preflight.listing()
        self.assertNotIn("s3cret", text)
        self.assertNotIn("x-access-token", text)

    def test_an_unreadable_context_registry_is_state_unreadable(self):
        with _StateDir(entries=ENTRY), patch.object(
            gitops_preflight.gitops_workspace, "get_context_repo_entries", side_effect=RuntimeError("boom")
        ):
            code, text = gitops_preflight.listing()
        self.assertEqual(gitops_preflight.EXIT_STATE_UNREADABLE, code)

    def test_an_unreadable_registry_is_state_unreadable(self):
        with patch.object(
            gitops_preflight.gitops_workspace, "get_managed_repos", side_effect=RuntimeError("boom")
        ):
            code, text = gitops_preflight.listing()
        self.assertEqual(gitops_preflight.EXIT_STATE_UNREADABLE, code)
        self.assertTrue(text.startswith("STATE_UNREADABLE: "), text)


class HostlessPathMatchesSelfManagedForge(unittest.TestCase):
    """A bare owner/name on an install whose managed entry carries a self-managed
    host (Gitea, GitLab, Bitbucket) resolves when unique and never crosses hosts."""

    GITEA_HOST = "gitea-http.gitea.svc.cluster.local"
    GITEA_PATH = "platform-ops/fleet-gitops"
    GITEA_CANONICAL = f"{GITEA_HOST}/{GITEA_PATH}"
    GITEA_ENTRY = [{"type": "gitea", "url": f"http://{GITEA_HOST}:3000/{GITEA_PATH}"}]

    def test_bare_path_resolves_unique_gitea_entry_and_probes_canonical_name(self):
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        for spelling in (
            self.GITEA_PATH,
            "Platform-Ops/Fleet-GitOps",
            f"{self.GITEA_PATH}.git",
            f"{self.GITEA_PATH}/",
        ):
            with self.subTest(spelling=spelling), _StateDir(entries=self.GITEA_ENTRY), patch(
                "subprocess.run", return_value=answered
            ) as run:
                code, line = gitops_preflight.preflight(spelling)
            self.assertEqual(gitops_preflight.EXIT_REGISTERED, code, line)
            self.assertEqual(f"REGISTERED: {self.GITEA_CANONICAL}", line)
            self.assertIn(self.GITEA_CANONICAL, run.call_args.args[0])

    def test_nested_gitlab_bare_path_resolves_unique_entry(self):
        gitlab = [{"type": "gitlab", "url": "https://gitlab.example.com/acme/platform/infra"}]
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with _StateDir(entries=gitlab), patch("subprocess.run", return_value=answered) as run:
            code, line = gitops_preflight.preflight("acme/platform/infra")
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code, line)
        self.assertEqual("REGISTERED: gitlab.example.com/acme/platform/infra", line)
        self.assertIn("gitlab.example.com/acme/platform/infra", run.call_args.args[0])

    def test_dotted_owner_bare_path_resolves_unique_entry(self):
        gitea = [{"type": "gitea", "url": f"https://{self.GITEA_HOST}/my.org/fleet"}]
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with _StateDir(entries=gitea), patch("subprocess.run", return_value=answered):
            code, line = gitops_preflight.preflight("my.org/fleet")
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code, line)
        self.assertEqual(f"REGISTERED: {self.GITEA_HOST}/my.org/fleet", line)

    def test_explicit_host_is_never_rewritten_onto_gitea(self):
        for other in (
            f"github.com/{self.GITEA_PATH}",
            f"https://github.com/{self.GITEA_PATH}",
            f"https://github.com/{self.GITEA_PATH}.git",
            f"git@github.com:{self.GITEA_PATH}.git",
            f"other.gitea.local/{self.GITEA_PATH}",
            f"https://other.gitea.local/{self.GITEA_PATH}",
            f"gitlab.com/{self.GITEA_PATH}",
        ):
            with self.subTest(other=other), _StateDir(entries=self.GITEA_ENTRY):
                code, line = gitops_preflight.preflight(other)
            self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code, line)
            self.assertIn("is not registered on this install", line)
            self.assertTrue(line.endswith(gitops_preflight.STOP), line)

    def test_single_segment_and_unknown_bare_path_stay_unregistered(self):
        for bad in ("fleet-gitops", "platform-ops/other"):
            with self.subTest(bad=bad), _StateDir(entries=self.GITEA_ENTRY):
                code, line = gitops_preflight.preflight(bad)
            self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code, line)
            self.assertIn("is not registered on this install", line)
            self.assertTrue(line.endswith(gitops_preflight.STOP), line)

    def test_ambiguous_bare_path_across_two_managed_forges_is_refused(self):
        both = [
            *self.GITEA_ENTRY,
            {"type": "gitlab", "url": f"https://gitlab.example.com/{self.GITEA_PATH}"},
        ]
        with _StateDir(entries=both):
            code, line = gitops_preflight.preflight(self.GITEA_PATH)
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code, line)
        self.assertTrue(line.startswith("NO_REGISTERED_REPO: "), line)
        self.assertIn("more than one host", line)
        self.assertIn(self.GITEA_CANONICAL, line)
        self.assertIn(f"gitlab.example.com/{self.GITEA_PATH}", line)
        self.assertTrue(line.endswith(gitops_preflight.STOP), line)
        self.assertEqual(1, line.count("Stop now:"), line)

    def test_ambiguous_bare_path_with_context_repo_on_another_host_is_refused(self):
        context = [{"type": "github", "url": f"https://github.com/{self.GITEA_PATH}"}]
        with _StateDir(entries=self.GITEA_ENTRY) as state_file:
            (state_file.parent / "context_repos").write_text(json.dumps(context), encoding="utf-8")
            code, line = gitops_preflight.preflight(self.GITEA_PATH)
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code, line)
        self.assertIn("more than one host", line)
        self.assertIn(self.GITEA_CANONICAL, line)
        self.assertIn(f"github.com/{self.GITEA_PATH}", line)
        self.assertTrue(line.endswith(gitops_preflight.STOP), line)

    def test_ambiguous_bare_path_with_bare_github_context_repo_is_refused(self):
        context = [
            {"type": "github", "url": self.GITEA_PATH},
            {"type": "github", "url": "not a valid url :: //"},
        ]
        with _StateDir(entries=self.GITEA_ENTRY) as state_file:
            (state_file.parent / "context_repos").write_text(json.dumps(context), encoding="utf-8")
            code, line = gitops_preflight.preflight(self.GITEA_PATH)
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code, line)
        self.assertIn("more than one host", line)
        self.assertIn(self.GITEA_CANONICAL, line)
        self.assertIn(f"github.com/{self.GITEA_PATH}", line)
        self.assertTrue(line.endswith(gitops_preflight.STOP), line)

    def test_ambiguous_bare_path_with_uppercase_schemeless_context_host_is_refused(self):
        context = [{"type": "gitea", "url": f"Other.Forge.Local/{self.GITEA_PATH}"}]
        with _StateDir(entries=self.GITEA_ENTRY) as state_file:
            (state_file.parent / "context_repos").write_text(json.dumps(context), encoding="utf-8")
            code, line = gitops_preflight.preflight(self.GITEA_PATH)
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code, line)
        self.assertIn("more than one host", line)
        self.assertIn(self.GITEA_CANONICAL, line)
        self.assertIn(f"other.forge.local/{self.GITEA_PATH}", line)

    def test_uppercase_schemeless_explicit_host_is_not_redirected(self):
        with _StateDir(entries=self.GITEA_ENTRY):
            code, line = gitops_preflight.preflight(f"Other.Gitea.Local/{self.GITEA_PATH}")
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, code, line)
        self.assertIn("is not registered on this install", line)

    def test_same_host_context_repo_does_not_block_unique_match(self):
        context = [{"type": "gitea", "url": f"http://{self.GITEA_HOST}:3000/{self.GITEA_PATH}"}]
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with _StateDir(entries=self.GITEA_ENTRY) as state_file, patch(
            "subprocess.run", return_value=answered
        ):
            (state_file.parent / "context_repos").write_text(json.dumps(context), encoding="utf-8")
            code, line = gitops_preflight.preflight(self.GITEA_PATH)
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code, line)
        self.assertEqual(f"REGISTERED: {self.GITEA_CANONICAL}", line)

    def test_mixed_github_and_gitea_keeps_github_collision_on_github(self):
        collided = [
            {"type": "github", "url": f"https://github.com/{self.GITEA_PATH}"},
            *self.GITEA_ENTRY,
        ]
        answered = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with _StateDir(entries=collided), patch("subprocess.run", return_value=answered):
            code, line = gitops_preflight.preflight(self.GITEA_PATH)
        self.assertEqual(gitops_preflight.EXIT_REGISTERED, code, line)
        self.assertEqual(f"REGISTERED: github.com/{self.GITEA_PATH}", line)


class PreflightRunsAsAPlainCommand(unittest.TestCase):
    """Workers run it as `python3 <path>`, never `python3 -c`, which the
    sandbox's command scanner refuses. The process prints one line and exits
    with the state's code."""

    def test_the_script_prints_one_line_and_exits_with_the_code(self):
        with _StateDir(entries=None) as state_file:
            result = subprocess.run(
                [sys.executable, str(SCRIPT)],
                capture_output=True,
                text=True,
                env={**os.environ, "GITOPS_STATE_PATH": str(state_file)},
                check=False,
            )
        self.assertEqual(gitops_preflight.EXIT_NO_REGISTERED_REPO, result.returncode)
        self.assertEqual(1, len(result.stdout.strip().splitlines()))
        self.assertTrue(result.stdout.startswith("NO_REGISTERED_REPO: "))


if __name__ == "__main__":
    unittest.main()
