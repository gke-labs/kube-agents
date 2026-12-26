"""The CLI transport reads the request quota from the head `gh api --include` prints.

`gh api` prints the body alone unless it is passed `--include`, which puts the
answer's status line and headers before it. The forge that owns the binary
declares the argument (`Forge.cli_headers_args`); the CLI transport built for
it appends it, takes the head off what the CLI printed, and keeps the quota
the headers report. Everything a caller gets back (the parsed body, a raw
body, a refusal's status, code and text) is what it got without the argument.

    python3 -m pytest -q agents/platform/scripts/test_providers_cli_headers.py
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import providers
from providers import transport as transport_module
from workspace_paths import WorkspaceError

SCRIPTS = Path(__file__).resolve().parent
GitHubForge = next(forge for forge in providers.AVAILABLE if forge.name == "github")
HEADERS_FLAG = "--include"
FLAG_HOME = SCRIPTS / "providers" / "github" / "forge.py"
PATH = "repos/acme/infra/pulls/9"
DIFF_MEDIA_TYPE = "application/vnd.github.v3.diff"
RESET = 1_796_939_501


def head(status: str = "200 OK", resource: str = "core", remaining: int = 4928, limit: int = 5000, **extra) -> str:
    """The head as `gh` 2.106 prints it: a bare newline after the status line, CRLF after each header."""
    lines = {
        "Content-Type": "application/json; charset=utf-8",
        "X-Ratelimit-Limit": str(limit),
        "X-Ratelimit-Remaining": str(remaining),
        "X-Ratelimit-Reset": str(RESET),
        "X-Ratelimit-Resource": resource,
        **extra,
    }
    return f"HTTP/2.0 {status}\n" + "".join(f"{name}: {value}\r\n" for name, value in lines.items()) + "\r\n"


class Runner:
    """A stand-in for the runner: keeps each argv and answers what it is told to."""

    def __init__(self, stdout: str = "{}", returncode: int = 0, stderr: str = "") -> None:
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr
        self.calls: list[list[str]] = []
        self.stdin: list[str | None] = []

    def __call__(self, argv, stdin=None):
        self.calls.append(list(argv))
        self.stdin.append(stdin)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def transport_for(forge, runner, headers: bool = True):
    """The CLI transport as `VcsBroker._bare_transport` builds it; `headers=False` is the one before."""
    return providers.CliTransport(
        runner,
        forge.cli,
        forge.error_overrides,
        forge.cli_raw_read_args,
        headers_args=forge.cli_headers_args if headers else (),
        quota_from_headers=forge.quota_from_headers,
        resource_quota_from_headers=forge.resource_quota_from_headers,
    )


def outcome(transport, *args, **kwargs):
    """What a caller sees of one call: the answer, or everything the refusal carries."""
    try:
        return ("answer", transport.api(*args, **kwargs))
    except WorkspaceError as exc:
        return ("refusal", type(exc).__name__, str(exc), exc.status, dict(exc.fields))


class ArgumentTest(unittest.TestCase):
    def test_github_declares_the_argument_and_no_other_forge_does(self) -> None:
        self.assertEqual(providers.Forge.cli_headers_args, ())
        self.assertEqual(GitHubForge.cli_headers_args, (HEADERS_FLAG,))
        for forge_class in providers.AVAILABLE:
            if forge_class is not GitHubForge:
                with self.subTest(forge=forge_class.name):
                    self.assertEqual(forge_class.cli_headers_args, ())

    def test_it_is_the_last_argument_of_every_api_call_and_of_no_other(self) -> None:
        runner = Runner(head() + "{}")
        transport = transport_for(GitHubForge(), runner)
        transport.api("GET", PATH)
        transport.api("GET", "repos/acme/infra/issues", params={"state": "open"})
        transport.api("POST", "repos/acme/infra/issues", body={"title": "t"})
        transport.api("GET", PATH, raw=DIFF_MEDIA_TYPE)
        runner.stdout = "github.com\n  Logged in to github.com account bot (keyring)\n"
        transport.whoami()
        raw_flags = list(GitHubForge.cli_raw_read_args)
        self.assertEqual(
            runner.calls,
            [
                ["gh", "api", "--method", "GET", PATH, HEADERS_FLAG],
                ["gh", "api", "--method", "GET", "repos/acme/infra/issues?state=open", HEADERS_FLAG],
                ["gh", "api", "--method", "POST", "repos/acme/infra/issues", "--input", "-", HEADERS_FLAG],
                ["gh", "api", "--method", "GET", PATH, "-H", f"Accept: {DIFF_MEDIA_TYPE}", *raw_flags, HEADERS_FLAG],
                ["gh", "auth", "status"],
            ],
        )
        self.assertEqual(json.dumps({"title": "t"}), runner.stdin[2])

    def test_the_identity_lookup_of_gh_is_counted_on_the_graphql_quota(self) -> None:
        import forge_budget
        import vcs_broker
        from types import SimpleNamespace
        from unittest import mock

        runner = Runner("github.com\n  Logged in to github.com account bot (keyring)\n")
        forge = GitHubForge()
        bare = vcs_broker.VcsBroker._bare_transport(SimpleNamespace(_cli_runner=runner), forge, "acme/infra")
        self.assertEqual("graphql", forge.quota_resource(bare.whoami_path()))
        self.assertEqual("", providers.CliTransport(runner, "gh").whoami_path())
        budget = forge_budget.ForgeBudget()
        with mock.patch.object(budget, "admit", wraps=budget.admit) as admit:
            self.assertEqual("bot", forge_budget.metered(budget, bare, forge, "acme/infra").whoami())
        self.assertEqual("graphql", admit.call_args.args[0].resource)

    def test_a_transport_built_without_it_runs_the_command_lines_it_always_did(self) -> None:
        runner = Runner('{"n": 1}')
        transport = providers.CliTransport(runner, "gh")
        self.assertEqual({"n": 1}, transport.api("GET", PATH))
        self.assertEqual([["gh", "api", "--method", "GET", PATH]], runner.calls)
        self.assertIsNone(transport.quota())
        self.assertIsNone(transport.resource_quota())

    def test_no_other_script_spells_the_argument(self) -> None:
        spelled = [
            str(path.relative_to(SCRIPTS))
            for path in SCRIPTS.rglob("*.py")
            if not path.name.startswith("test_") and f'"{HEADERS_FLAG}"' in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(spelled, [str(FLAG_HOME.relative_to(SCRIPTS))])


class SameAnswerTest(unittest.TestCase):
    """With the head in front, a caller gets what it got from the body alone."""

    def both(self, body: str, *args, returncode: int = 0, stderr: str = "", status: str = "200 OK", **kwargs):
        before = outcome(transport_for(GitHubForge(), Runner(body, returncode, stderr), headers=False), *args, **kwargs)
        after = outcome(transport_for(GitHubForge(), Runner(head(status) + body, returncode, stderr)), *args, **kwargs)
        self.assertEqual(before, after)
        return after

    def test_json_bodies(self) -> None:
        for body in ('{"number": 9, "title": "HTTP/2.0 200 OK"}', "[1, 2]", '"text"', "null", ""):
            with self.subTest(body=body):
                self.assertEqual("answer", self.both(body, "GET", PATH)[0])

    def test_an_answer_with_no_body(self) -> None:
        self.assertEqual(("answer", None), self.both("", "DELETE", PATH, status="204 No Content"))

    def test_a_raw_body_is_returned_byte_for_byte(self) -> None:
        # A diff can open with blank lines, hold CRLF, escape bytes, and text that looks like a head.
        for body in (
            "diff --git a/x b/x\n+\x1b[31mred\x1b[0m\r\n",
            "\r\n\r\nHTTP/2.0 200 OK\nX-Ratelimit-Remaining: 0\r\n\r\nrest",
            "\n",
            "",
        ):
            with self.subTest(body=body):
                self.assertEqual(("answer", body), self.both(body, "GET", PATH, raw=DIFF_MEDIA_TYPE))

    def test_a_body_that_is_not_json_is_the_same_failure(self) -> None:
        for body in ("<html>", "  \n"):
            with self.subTest(body=body):
                self.assertEqual("refusal", self.both(body, "GET", PATH)[0])

    def test_refusals_keep_their_status_code_and_text(self) -> None:
        cases = [
            ('{"message": "Not Found", "status": "404"}', "gh: Not Found (HTTP 404)", "404 Not Found"),
            ('{"message": "API rate limit exceeded"}', "gh: API rate limit exceeded (HTTP 403)", "403 Forbidden"),
            ('{"message": "Validation Failed", "errors": [{"code": "custom"}]}', "gh: Validation Failed (HTTP 422)",
             "422 Unprocessable Entity"),
            ("", "gh: Bad credentials (HTTP 401)", "401 Unauthorized"),
            ("not json", "gh: Server Error (HTTP 502)", "502 Bad Gateway"),
        ]
        for body, stderr, status in cases:
            with self.subTest(status=status):
                self.assertEqual("refusal", self.both(body, "GET", PATH, returncode=1, stderr=stderr, status=status)[0])

    def test_a_call_that_never_reached_the_forge_prints_no_head_and_is_the_same_failure(self) -> None:
        runner = Runner("", 1, "error connecting to api.github.com")
        before = outcome(transport_for(GitHubForge(), Runner("", 1, runner.stderr), headers=False), "GET", PATH)
        self.assertEqual(before, outcome(transport_for(GitHubForge(), runner), "GET", PATH))

    def test_with_headers_is_still_refused_before_anything_runs(self) -> None:
        runner = Runner(head() + "{}")
        with self.assertRaises(providers.ForgeUnsupported):
            transport_for(GitHubForge(), runner).api("GET", PATH, with_headers=True)
        self.assertEqual([], runner.calls)


class UnreadableHeadTest(unittest.TestCase):
    """Output that does not open with a whole head is the body, as it was before."""

    UNREADABLE = (
        '{"n": 1}',  # a CLI that printed the body alone
        "HTTP/2.0 200 OK\n",  # a status line and nothing after it
        "HTTP/2.0 200 OK\nX-Ratelimit-Remaining: 7\r\n",  # no empty line ends the head
        'HTTP/2.0 200 OK\nnot a header line\r\n\r\n{"n": 1}',
        'HTTP/2.0 200 OK\n bad name: 1\r\n\r\n{"n": 1}',
        'HTTP 200 OK\nX-Ratelimit-Remaining: 7\r\n\r\n{"n": 1}',
        ' HTTP/2.0 200 OK\nX-Ratelimit-Remaining: 7\r\n\r\n{"n": 1}',
        'X-Ratelimit-Remaining: 7\r\n\r\n{"n": 1}',
    )

    def test_it_is_handed_on_whole_and_no_quota_is_read(self) -> None:
        for stdout in self.UNREADABLE:
            with self.subTest(stdout=stdout):
                self.assertEqual((None, stdout), transport_module.split_cli_head(stdout))
                before = outcome(transport_for(GitHubForge(), Runner(stdout), headers=False), "GET", PATH)
                reads = transport_for(GitHubForge(), Runner(stdout))
                self.assertEqual(before, outcome(reads, "GET", PATH))
                self.assertEqual(
                    ("answer", stdout), outcome(transport_for(GitHubForge(), Runner(stdout)), "GET", PATH, raw="x")
                )
                self.assertIsNone(reads.quota())
                self.assertIsNone(reads.resource_quota())

    def test_an_unreadable_head_keeps_the_reading_before_it(self) -> None:
        runner = Runner(head(remaining=40) + "{}")
        transport = transport_for(GitHubForge(), runner)
        transport.api("GET", PATH)
        kept = transport.quota()
        runner.stdout = '{"n": 1}'
        self.assertEqual({"n": 1}, transport.api("GET", PATH))
        self.assertIs(kept, transport.quota())

    def test_a_head_with_no_quota_headers_reads_nothing_and_fails_nothing(self) -> None:
        transport = transport_for(GitHubForge(), Runner('HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n{"n": 1}'))
        self.assertEqual({"n": 1}, transport.api("GET", PATH))
        self.assertIsNone(transport.quota())

    def test_a_reader_that_raises_never_fails_the_call(self) -> None:
        def broken(headers):
            raise KeyError("x")

        transport = providers.CliTransport(
            Runner(head() + '{"n": 1}'), "gh", headers_args=(HEADERS_FLAG,),
            quota_from_headers=broken, resource_quota_from_headers=broken,
        )
        self.assertEqual({"n": 1}, transport.api("GET", PATH))
        self.assertIsNone(transport.quota())
        self.assertIsNone(transport.resource_quota())


class QuotaTest(unittest.TestCase):
    def test_an_answer_reports_the_core_quota(self) -> None:
        transport = transport_for(GitHubForge(), Runner(head() + "{}"))
        transport.api("GET", PATH)
        expected = providers.QuotaReading(5000, 4928, float(RESET))
        self.assertEqual(expected, transport.quota())
        self.assertEqual(("core", expected), transport.resource_quota())

    def test_header_names_are_read_in_any_case_and_either_line_ending(self) -> None:
        stdout = "HTTP/1.1 200 OK\r\nx-ratelimit-limit:60\nX-RATELIMIT-REMAINING: 59 \r\nx-RateLimit-Reset: 1796939501\n\n{}"
        self.assertEqual(
            ({"x-ratelimit-limit": "60", "x-ratelimit-remaining": "59", "x-ratelimit-reset": "1796939501"}, "{}"),
            transport_module.split_cli_head(stdout),
        )
        transport = transport_for(GitHubForge(), Runner(stdout))
        transport.api("GET", PATH)
        self.assertEqual(providers.QuotaReading(60, 59, float(RESET)), transport.quota())

    def test_a_refusal_reports_the_quota_and_the_wait_it_named(self) -> None:
        runner = Runner(
            head("403 Forbidden", remaining=0, **{"Retry-After": "17"}) + '{"message": "API rate limit exceeded"}',
            1,
            "gh: API rate limit exceeded (HTTP 403)",
        )
        transport = transport_for(GitHubForge(), runner)
        with self.assertRaises(WorkspaceError):
            transport.api("GET", PATH)
        self.assertEqual(0, transport.quota().remaining)
        self.assertEqual(17.0, transport.retry_after())
        # The next call was not refused: the wait is gone, as on the HTTP transport.
        runner.stdout, runner.returncode, runner.stderr = head() + "{}", 0, ""
        transport.api("GET", PATH)
        self.assertIsNone(transport.retry_after())

    def test_a_search_answer_is_kept_under_its_own_name_and_leaves_core_alone(self) -> None:
        runner = Runner(head() + "{}")
        transport = transport_for(GitHubForge(), runner)
        transport.api("GET", PATH)
        core = transport.quota()
        runner.stdout = head(resource="search", remaining=28, limit=30) + "{}"
        transport.api("GET", "search/issues", params={"q": "is:pr"})
        self.assertIs(core, transport.quota())
        self.assertEqual(("search", providers.QuotaReading(30, 28, float(RESET))), transport.resource_quota())


if __name__ == "__main__":
    unittest.main()
