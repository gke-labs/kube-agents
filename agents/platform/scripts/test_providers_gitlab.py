#!/usr/bin/env python3
"""What GitLab's forge does that the shared contract cannot see.

    python3 -m pytest -q agents/platform/scripts/test_providers_gitlab.py

`test_providers_contract.py` holds GitLab to the shapes every forge answers in.
These pin the GitLab-specific decisions behind those shapes: the encoded
project path, nested groups and `allowedPaths`, the state vocabulary in both
directions, drafts, notes, the diff fallback, and how write access is asked.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import providers
from providers import registry as registry_module
from providers.base import ForgeUnsupported
from workspace_paths import WorkspaceError

GitLabForge = next(cls for cls in providers.AVAILABLE if cls.name == "gitlab")


def forge(host="gitlab.com", allowed=()):
    return GitLabForge(host, "/var/run/forge/token", allowed)


class Api:
    """Answers each call with the next response; records every call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.with_headers = []

    def __call__(self, method, path, *, params=None, body=None, raw=None, with_headers=False):
        self.calls.append((method, path, params or {}, body, raw))
        self.with_headers.append(with_headers)
        answer = self.responses.pop(0)
        if isinstance(answer, WorkspaceError):
            raise answer
        return answer


def mr(iid=1, state="opened", source_project=1001, target_project=1001, **extra):
    node = {
        "id": 50000000 + iid, "iid": iid, "state": state, "title": f"mr {iid}",
        "source_branch": "platform-agent/x", "target_branch": "main",
        "source_project_id": source_project, "target_project_id": target_project,
        "labels": [], "author": {"username": "u"}, "sha": "a" * 40,
    }
    node.update(extra)
    return node


class IdentityTest(unittest.TestCase):
    def test_a_project_is_one_encoded_segment_at_any_depth(self):
        # The default `quote` leaves `/` alone, which GitLab reads as another
        # route and answers with a 404 that looks like a permissions problem.
        api = Api(mr())
        forge().proposal_view(api, "acme/platform/infra", {"number": 1})
        self.assertEqual("projects/acme%2Fplatform%2Finfra/merge_requests/1", api.calls[0][1])

    def test_nested_groups_parse_and_a_lone_segment_does_not(self):
        self.assertEqual("acme/platform/infra", forge().parse("https://gitlab.com/acme/platform/infra.git"))
        self.assertEqual("acme/infra", forge().parse("gitlab.com/acme/infra"))
        with self.assertRaises(WorkspaceError):
            forge().parse("https://gitlab.com/acme")

    def test_another_host_is_not_this_forges_repository(self):
        with self.assertRaises(WorkspaceError):
            forge().parse("https://gitlab.example.com/acme/infra")

    def test_allowed_paths_match_whole_segments(self):
        # `acme/infra-secret` starts with the string `acme/infra`.
        scoped = forge(allowed=("acme/infra", "Platform"))
        self.assertEqual("acme/infra", scoped.parse("acme/infra"))
        self.assertEqual("platform/team/x", scoped.parse("platform/team/x"))
        with self.assertRaises(WorkspaceError) as caught:
            scoped.parse("acme/infra-secret")
        self.assertEqual(403, caught.exception.status)
        self.assertEqual("REPOSITORY_NOT_ALLOWED", caught.exception.fields["code"])

    def test_clone_url_and_api_root_are_the_configured_hosts(self):
        self_managed = forge("gitlab.example.com")
        self.assertEqual("https://gitlab.example.com/acme/infra.git", self_managed.clone_url("acme/infra"))
        self.assertEqual("https://gitlab.example.com/api/v4", self_managed.api_url)
        self.assertEqual(("user", "username"), self_managed.whoami_route)


class FileUrlTest(unittest.TestCase):
    def test_a_nested_project_on_a_self_managed_host(self):
        url = forge("gitlab.example.com").capabilities("platform/infra/gitops")["fileUrl"]
        self.assertEqual(
            "https://gitlab.example.com/platform/infra/gitops/-/blob/{ref}/{path}", url
        )
        self.assertEqual(
            "https://gitlab.example.com/platform/infra/gitops/-/blob/main/a%20b/c.yaml",
            url.format(ref="main", path="a%20b/c.yaml"),
        )

    def test_gitlab_com_uses_its_canonical_host(self):
        # `www.gitlab.com` parses as gitlab.com, and the link names one host.
        self.assertEqual(
            "https://gitlab.com/acme/infra/-/blob/{ref}/{path}",
            forge().capabilities(forge().parse("https://www.gitlab.com/acme/infra"))["fileUrl"],
        )


class ConfigurationTest(unittest.TestCase):
    def test_nothing_is_built_unless_configured(self):
        self.assertEqual((), tuple(GitLabForge.for_config({})))
        self.assertEqual((), tuple(GitLabForge.for_config({"forges": None})))

    def test_one_instance_per_configured_host(self):
        built = GitLabForge.for_config({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "token_path": "/t/a", "allowed_paths": ("acme",)},
            {"provider": "gitlab", "host": "gitlab.example.com", "token_path": "/t/b", "allowed_paths": ()},
            {"provider": "github", "host": "github.com"},
        ]})
        self.assertEqual([("gitlab.com", "www.gitlab.com"), ("gitlab.example.com",)], [f.hosts for f in built])

    def test_an_entry_without_a_token_path_stops_the_build(self):
        with self.assertRaises(ValueError):
            GitLabForge.for_config({"forges": [{"provider": "gitlab", "host": "gitlab.com"}]})

    def test_www_gitlab_com_is_gitlab_com(self):
        # Review (#2439): the operator folds `www.gitlab.com` onto gitlab.com;
        # the broker refused a URL written that way.
        built = forge()
        self.assertEqual("gitlab.com", built.hosts[0])
        self.assertEqual("acme/infra", built.parse("https://www.gitlab.com/acme/infra"))
        self.assertEqual(("gitlab.example.com",), GitLabForge("gitlab.example.com", "/t").hosts)

    def test_ready_draft_and_title_are_declared_as_commands_text_can_run(self):
        # The broker's draft mode refuses text that carries one (`vcs_broker.refuse_draft_quick_actions`).
        # `/title` too: the draft marker is the title's prefix.
        self.assertEqual(("ready", "draft", "title"), GitLabForge.draft_quick_actions)
        self.assertEqual(("ready", "draft", "title"), forge().draft_quick_actions)

    def test_the_whole_host_is_allowed_only_when_asked_for(self):
        # Review: omitting allowedPaths silently granted the whole host.
        with self.assertRaises(ValueError) as caught:
            GitLabForge.for_config({"forges": [{"provider": "gitlab", "host": "gitlab.com", "token_path": "/t"}]})
        self.assertIn("[] for the whole host", str(caught.exception))
        whole = GitLabForge.for_config({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "token_path": "/t", "allowed_paths": ()},
        ]})
        self.assertEqual((), whole[0].allowed_paths)

    def test_an_allowed_path_naming_the_host_itself_stops_the_build(self):
        # Review round 4: `gitlab.com` built a prefix no parsed repository
        # can start with, refusing every repository on the host.
        for bad in ("gitlab.com", "gitlab.com/", "/gitlab.com", "GitLab.com"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as caught:
                    GitLabForge("gitlab.com", "/t", (bad,))
                self.assertIn("[] for the whole host", str(caught.exception))

    def test_an_allowed_path_no_repository_can_have_stops_the_build(self):
        # Review: `acme//infra` or ` acme` matched nothing and refused every
        # repository on the host, one request at a time.
        # Review round 2: and the segments `parse` refuses -- `.`, `..`,
        # `.git`, a leading dash -- which `SEGMENT_RE` alone admitted.
        for bad in ("acme//infra", " acme", "acme/in fra", "acme/..", ".", "-acme", "acme/.git"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    GitLabForge("gitlab.com", "/t", (bad,))

    def test_an_allowed_path_is_read_as_parse_reads_a_repository(self):
        # Review round 3: `acme/infra.git` (a clone URL's tail) and
        # `gitlab.com/acme` (the host-led shorthand) built, and `parse`
        # strips the one and lifts the other, so neither ever matched.
        for written, prefix in (
            ("acme/infra.git", ("acme", "infra")),
            ("gitlab.com/acme", ("acme",)),
            ("https://gitlab.com/Acme/Platform", ("acme", "platform")),
        ):
            with self.subTest(written=written):
                built = GitLabForge("gitlab.com", "/t", (written,))
                self.assertEqual((prefix,), built.allowed_paths)
        built = GitLabForge("gitlab.com", "/t", ("acme/infra.git",))
        self.assertEqual("acme/infra", built.parse("https://gitlab.com/acme/infra.git"))
        with self.assertRaises(ValueError):
            GitLabForge("gitlab.com", "/t", ("https://github.com/acme",))

    def test_an_allowed_path_that_names_no_namespace_is_refused_not_dropped(self):
        # Review round 2: `[""]`, `["/"]` and `["//"]` trimmed to nothing and
        # left the list empty -- the whole host.
        for bad in ("", "/", "//"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as caught:
                    GitLabForge("gitlab.com", "/t", (bad,))
                self.assertIn("names no namespace", str(caught.exception))
        self.assertEqual((("acme",),), GitLabForge("gitlab.com", "/t", ("/acme/",)).allowed_paths)

    def test_the_token_is_read_from_the_file_into_private_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "token"
            token.write_text("glpat-x\n")
            built = GitLabForge("gitlab.com", str(token))
            self.assertEqual({"PRIVATE-TOKEN": "glpat-x"}, built.credential.headers("acme/infra"))
            self.assertEqual(
                f"credential.https://gitlab.com.helper",
                built.credential.git_config("acme/infra")[1][0],
            )


class ReadCredentialTest(unittest.TestCase):
    """The optional read-only token a context repository clones with."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.token = self.dir / "token"
        self.token.write_text("glpat-write\n")
        self.read = self.dir / "read-token"

    def built(self, read_token_path=None):
        path = str(self.read) if read_token_path is None else read_token_path
        return GitLabForge("gitlab.com", str(self.token), read_token_path=path)

    def test_no_read_token_path_is_no_credential(self):
        built = GitLabForge("gitlab.com", str(self.token))
        self.assertIsInstance(built.read_credential("acme/notes"), providers.NoCredential)

    def test_a_missing_or_empty_file_is_no_credential(self):
        # The Secret may lack the key: the operator's projection is optional,
        # so the file is absent and the clone keeps today's behaviour.
        built = self.built()
        self.assertIsInstance(built.read_credential("acme/notes"), providers.NoCredential)
        for empty in ("", "\n", "  \n"):
            with self.subTest(empty=empty):
                self.read.write_text(empty)
                self.assertIsInstance(built.read_credential("acme/notes"), providers.NoCredential)

    def test_a_malformed_read_token_is_no_credential(self):
        # The git helper drops a token that is not one line of printable ASCII
        # in silence; the forge refuses it first, by the same rule, so the
        # broker's "presents none" warning names the key.
        built = self.built()
        for bad in ("glpat read\n", "\ufeffglpat-read\n", "glpat-read\nsecond-line\n"):
            with self.subTest(bad=bad):
                self.read.write_text(bad, encoding="utf-8")
                self.assertIsInstance(built.read_credential("acme/notes"), providers.NoCredential)
        self.read.write_bytes("glpat-read".encode("utf-16"))
        self.assertIsInstance(built.read_credential("acme/notes"), providers.NoCredential)

    def test_a_stored_read_token_is_presented_as_the_write_token_is_and_never_is_it(self):
        self.read.write_text("glpat-read\n")
        built = self.built()
        first = built.read_credential("acme/notes")
        self.assertIsInstance(first, providers.StaticFileCredential)
        self.assertIsNot(first, built.read_credential("acme/notes"), "one object per clone")
        self.assertEqual({"PRIVATE-TOKEN": "glpat-read"}, first.headers("acme/notes"))
        config = dict(first.git_config("acme/notes"))
        self.assertEqual("", config["credential.helper"])
        helper = config["credential.https://gitlab.com.helper"].split()
        self.assertEqual([str(self.read), "oauth2"], helper[1:])
        # The write credential is untouched by the read one existing.
        self.assertEqual({"PRIVATE-TOKEN": "glpat-write"}, built.credential.headers("acme/infra"))
        self.assertEqual(
            str(self.token),
            dict(built.credential.git_config("acme/infra"))["credential.https://gitlab.com.helper"].split()[1],
        )

    def test_a_key_added_after_start_is_read_with_no_restart(self):
        built = self.built()
        self.assertIsInstance(built.read_credential("acme/notes"), providers.NoCredential)
        self.read.write_text("glpat-read")
        self.assertIsInstance(built.read_credential("acme/notes"), providers.StaticFileCredential)
        self.read.unlink()
        self.assertIsInstance(built.read_credential("acme/notes"), providers.NoCredential)

    def test_a_read_token_path_git_may_not_be_handed_stops_the_build(self):
        for bad in ("relative/read-token", "/t/../read-token", "/t/read token"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.built(bad)

    def test_the_configuration_carries_the_read_token_path(self):
        [built] = GitLabForge.for_config({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "token_path": str(self.token),
             "read_token_path": str(self.read), "allowed_paths": ()},
        ]})
        self.assertEqual(str(self.read), built.read_token_path)
        [plain] = GitLabForge.for_config({"forges": [
            {"provider": "gitlab", "host": "gitlab.com", "token_path": str(self.token), "allowed_paths": ()},
        ]})
        self.assertEqual("", plain.read_token_path)


class ProposalTest(unittest.TestCase):
    def test_a_draft_is_a_title_prefix_and_never_doubled(self):
        # The `draft` field is accepted and ignored on create.
        for title, sent in (
            ("Pin the image", "Draft: Pin the image"),
            ("Draft: Pin", "Draft: Pin"),
            ("draft: Pin", "draft: Pin"),  # GitLab matches the prefix case-blind
            ("WIP: Pin", "Draft: WIP: Pin"),  # GitLab stopped reading WIP in 16.0
        ):
            with self.subTest(title=title):
                api = Api(mr(title=sent, draft=True))
                forge().proposal_create(api, "acme/infra", {
                    "title": title, "source": "platform-agent/x", "target": "main", "draft": True,
                })
                self.assertEqual(sent, api.calls[0][3]["title"])
                self.assertNotIn("draft", api.calls[0][3])

    def test_closed_includes_merged_as_it_does_everywhere(self):
        api = Api([mr(1, "opened"), mr(2, "merged", merged_at="2026-10-01T00:00:00Z"), mr(3, "closed")])
        answer = forge().proposal_list(api, "acme/infra", {"state": "closed", "limit": 3})
        self.assertEqual("all", api.calls[0][2]["state"])
        self.assertEqual([2, 3], [p["number"] for p in answer["proposals"]])
        self.assertTrue(answer["truncated"])

    def test_a_forks_branch_of_the_same_name_does_not_answer_for_ours(self):
        api = Api([mr(1, source_project=2002), mr(2)])
        answer = forge().proposal_list(api, "acme/infra", {"source": "platform-agent/x", "state": "open"})
        self.assertEqual("platform-agent/x", api.calls[0][2]["source_branch"])
        self.assertEqual([2], [p["number"] for p in answer["proposals"]])
        self.assertEqual("acme/infra", answer["proposals"][0]["sourceRepo"])

    def test_forks_of_the_same_branch_name_cannot_crowd_ours_off_the_page(self):
        # Review (#2437): with limit 1, a fork's same-named branch filled the
        # page and the filter then left nothing.
        api = Api([mr(1, source_project=2002), mr(2, source_project=2003), mr(3)])
        answer = forge().proposal_list(
            api, "acme/infra", {"source": "platform-agent/x", "state": "open", "limit": 1}
        )
        self.assertEqual(100, api.calls[0][2]["per_page"])
        self.assertEqual([3], [p["number"] for p in answer["proposals"]])
        self.assertFalse(answer["truncated"])

    def test_page_two_of_a_source_filtered_listing_continues_page_one(self):
        # Review: page 1 came from 100-row pages and page 2 from GitLab's own
        # `limit`-row pages, so the two overlapped.
        rows = []
        for i in range(1, 9):
            rows += [mr(100 + i, source_project=2002), mr(i)]  # forks interleaved with ours
        pages = []
        for page in (1, 2, 3):
            api = Api(list(rows))
            answer = forge().proposal_list(
                api, "acme/infra", {"source": "platform-agent/x", "state": "open", "limit": 3, "page": page}
            )
            self.assertEqual((100, 1), (api.calls[0][2]["per_page"], api.calls[0][2]["page"]))
            pages.append(([p["number"] for p in answer["proposals"]], answer["truncated"]))
        self.assertEqual([([1, 2, 3], True), ([4, 5, 6], True), ([7, 8], False)], pages)

    def test_the_diff_falls_back_to_the_json_diffs_until_gitlab_has_computed_it(self):
        api = Api(
            mr(),
            WorkspaceError("not ready", status=502, code="FORGE_UNAVAILABLE"),
            [{"old_path": "a.yaml", "new_path": "a.yaml", "diff": "@@ -1 +1 @@\n-x\n+y\n"}],
        )
        answer = forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})
        self.assertIn("diff --git a/a.yaml b/a.yaml\n--- a/a.yaml\n+++ b/a.yaml\n@@ -1 +1 @@", answer["diff"])
        self.assertEqual("text/plain", api.calls[1][4])

    def test_a_diff_refused_for_a_reason_other_than_not_ready_is_not_hidden(self):
        api = Api(mr(), WorkspaceError("forbidden", status=403))
        with self.assertRaises(WorkspaceError):
            forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})

    def test_the_brokers_own_refusal_of_a_diff_is_not_refetched_page_by_page(self):
        # Review: a raw diff over the ceiling (or past the deadline) is a 502
        # the transport made, and the fallback fetched the same diff again.
        for code in ("FORGE_RESPONSE_TOO_LARGE", "FORGE_CALL_FAILED"):
            with self.subTest(code=code):
                api = Api(mr(), WorkspaceError("refused", status=502, code=code))
                with self.assertRaises(WorkspaceError):
                    forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})
                self.assertEqual(2, len(api.calls))

    def test_the_assembled_fallback_stops_at_its_own_ceiling(self):
        big = [{"old_path": f"f{i}", "new_path": f"f{i}", "diff": "x" * 50_000} for i in range(100)]
        api = Api(mr(), WorkspaceError("not ready", status=502, code="FORGE_UNAVAILABLE"), big)
        with mock.patch.object(GitLabForge, "DIFF_FALLBACK_CHARS", 1_000_000):
            diff = forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})["diff"]
        self.assertIn("diff cut short: stopped after", diff)
        self.assertEqual(3, len(api.calls))

    def test_a_label_gitlab_reads_as_a_keyword_is_refused_in_a_filter(self):
        # Review: `labels=None` lists unlabelled items, the wrong set, silently.
        for verb, field in (("issue_list", "labels"), ("issue_list", "excludeLabels"), ("proposal_list", "labels")):
            for name in ("None", "any"):
                with self.subTest(verb=verb, field=field, name=name):
                    with self.assertRaises(WorkspaceError):
                        getattr(forge(), verb)(Api(), "acme/infra", {field: [name]})

    def test_an_instance_older_than_raw_diffs_falls_back_and_a_missing_mr_still_fails(self):
        files = [{"old_path": "a.yaml", "new_path": "a.yaml", "diff": "@@ -1 +1 @@\n-x\n+y\n"}]
        answer = forge().proposal_view(
            Api(mr(), WorkspaceError("no route", status=404), files), "acme/infra", {"number": 1, "diff": True}
        )
        self.assertIn("diff --git a/a.yaml b/a.yaml", answer["diff"])
        gone = Api(mr(), WorkspaceError("no route", status=404), WorkspaceError("no mr", status=404))
        with self.assertRaises(WorkspaceError):
            forge().proposal_view(gone, "acme/infra", {"number": 1, "diff": True})

    def test_the_diff_fallback_reads_every_page_and_names_what_it_left_out(self):
        page = [{"old_path": f"f{i}", "new_path": f"f{i}", "diff": "@@\n"} for i in range(100)]
        big = [{"old_path": "huge.bin", "new_path": "huge.bin", "diff": "", "too_large": True}]
        api = Api(mr(), WorkspaceError("not ready", status=502, code="FORGE_UNAVAILABLE"), page, big)
        diff = forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})["diff"]
        self.assertEqual([1, 2], [call[2]["page"] for call in api.calls[2:]])
        self.assertIn("diff --git a/f99 b/f99", diff)
        self.assertIn("did not include the changes to huge.bin", diff)
        capped = Api(mr(), WorkspaceError("not ready", status=502, code="FORGE_UNAVAILABLE"), *([page] * GitLabForge.DIFF_PAGES))
        self.assertIn("diff cut short", forge().proposal_view(capped, "acme/infra", {"number": 1, "diff": True})["diff"])

    def test_gitlab_16_diffs_are_read_without_per_page(self):
        # Live test on GitLab CE 16.11: no `raw_diffs` (404), and `diffs`
        # answers 500 to every request that sets `per_page`. The fallback asks
        # again without it, and pages at the size GitLab chooses.
        page = [{"old_path": f"f{i}", "new_path": f"f{i}", "diff": "@@\n"} for i in range(20)]
        last = [{"old_path": "z", "new_path": "z", "diff": "@@ -1 +1 @@\n"}]
        api = Api(
            mr(), WorkspaceError("no route", status=404),
            WorkspaceError("500", status=502, code="FORGE_UNAVAILABLE"), page, last,
        )
        diff = forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})["diff"]
        self.assertEqual(
            [{"per_page": 100, "page": 1}, {"page": 1}, {"page": 2}],
            [call[2] for call in api.calls[2:]],
        )
        self.assertIn("diff --git a/f19 b/f19", diff)
        self.assertIn("diff --git a/z b/z", diff)
        self.assertNotIn("cut short", diff)

    def test_a_failure_after_the_first_diff_page_is_not_retried(self):
        page = [{"old_path": f"f{i}", "new_path": f"f{i}", "diff": "@@\n"} for i in range(100)]
        api = Api(
            mr(), WorkspaceError("no route", status=404), page,
            WorkspaceError("500", status=502, code="FORGE_UNAVAILABLE"),
        )
        with self.assertRaises(WorkspaceError):
            forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})
        self.assertEqual(4, len(api.calls))

    def test_the_unsized_fallback_reads_the_same_number_of_pages(self):
        # Review: up to 50 calls against one broker deadline. The unsized path
        # reads at most DIFF_PAGES pages, and says how many files it showed.
        page = [{"old_path": f"f{i}", "new_path": f"f{i}", "diff": "@@\n"} for i in range(30)]
        pages = [[dict(item, new_path=f"p{n}-{item['new_path']}") for item in page]
                 for n in range(GitLabForge.DIFF_PAGES)]
        api = Api(
            mr(), WorkspaceError("no route", status=404),
            WorkspaceError("500", status=502, code="FORGE_UNAVAILABLE"), *pages,
        )
        diff = forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})["diff"]
        self.assertIn(f"only the first {GitLabForge.DIFF_PAGES * 30} files are shown", diff)
        self.assertEqual(3 + GitLabForge.DIFF_PAGES, len(api.calls))

    def test_the_unsized_fallback_takes_the_page_size_from_gitlab(self):
        # Review: the page size without `per_page` is GitLab's choice (it
        # can be 30, not 20). A full first page sets it; a shorter page ends.
        first = [{"old_path": f"a{i}", "new_path": f"a{i}", "diff": "@@\n"} for i in range(30)]
        second = [{"old_path": f"b{i}", "new_path": f"b{i}", "diff": "@@\n"} for i in range(29)]
        api = Api(
            mr(), WorkspaceError("no route", status=404),
            WorkspaceError("500", status=502, code="FORGE_UNAVAILABLE"), first, second,
        )
        diff = forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})["diff"]
        self.assertIn("diff --git a/b28 b/b28", diff)
        self.assertNotIn("cut short", diff)
        self.assertEqual(5, len(api.calls))

    def test_an_instance_that_ignores_page_gives_no_duplicates(self):
        page = [{"old_path": f"f{i}", "new_path": f"f{i}", "diff": "@@\n"} for i in range(20)]
        api = Api(
            mr(), WorkspaceError("no route", status=404),
            WorkspaceError("500", status=502, code="FORGE_UNAVAILABLE"), page, page,
        )
        diff = forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})["diff"]
        self.assertEqual(1, diff.count("diff --git a/f0 b/f0"))
        self.assertEqual(5, len(api.calls))
        # Review: the stop must say that files past the repeat are not shown.
        self.assertIn("GitLab sent page 1 again when asked for page 2", diff)
        self.assertIn("files after the first 20, if any, are not shown", diff)

    def test_a_first_diff_page_refused_by_the_broker_is_not_retried(self):
        # The broker's own refusals (a ceiling, a deadline) are 502 too, but
        # not FORGE_UNAVAILABLE; asking again would fetch the same answer.
        for code in ("FORGE_RESPONSE_TOO_LARGE", "FORGE_CALL_FAILED"):
            with self.subTest(code=code):
                api = Api(
                    mr(), WorkspaceError("no route", status=404),
                    WorkspaceError("refused", status=502, code=code),
                )
                with self.assertRaises(WorkspaceError):
                    forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})
                self.assertEqual(3, len(api.calls))

    def test_a_retry_without_per_page_that_fails_is_not_tried_again(self):
        api = Api(
            mr(), WorkspaceError("no route", status=404),
            WorkspaceError("500", status=502, code="FORGE_UNAVAILABLE"),
            WorkspaceError("500", status=502, code="FORGE_UNAVAILABLE"),
        )
        with self.assertRaises(WorkspaceError):
            forge().proposal_view(api, "acme/infra", {"number": 1, "diff": True})
        self.assertEqual(4, len(api.calls))

    def test_an_update_that_changes_nothing_reads_instead_of_writing(self):
        # GitLab answers 400 for an update with no parameters.
        api = Api(mr())
        forge().proposal_update(api, "acme/infra", {"number": 1})
        self.assertEqual("GET", api.calls[0][0])

    def test_labels_travel_in_the_same_update_as_the_text(self):
        api = Api(mr(), mr())
        forge().proposal_update(api, "acme/infra", {
            "number": 1, "title": "t", "labelsAdd": ["a", "b"], "labelsRemove": ["c"],
        })
        self.assertEqual(
            {"title": "t", "add_labels": "a,b", "remove_labels": "c"}, api.calls[1][3]
        )

    def test_a_new_title_keeps_a_draft_a_draft(self):
        # Review round 3: on GitLab the marker is the title, which this forge
        # may have written on create; a re-title without it marked the merge
        # request ready, where GitHub leaves `draft` alone.
        api = Api(mr(draft=True, title="Draft: Pin"), mr(draft=True))
        forge().proposal_update(api, "acme/infra", {"number": 1, "title": "Pin to v2"})
        self.assertEqual(("GET", "PUT"), (api.calls[0][0], api.calls[1][0]))
        self.assertEqual("Draft: Pin to v2", api.calls[1][3]["title"])
        ready = Api(mr(draft=False), mr())
        forge().proposal_update(ready, "acme/infra", {"number": 1, "title": "Pin to v2"})
        self.assertEqual("Pin to v2", ready.calls[1][3]["title"])
        own = Api(mr())
        forge().proposal_update(own, "acme/infra", {"number": 1, "title": "Draft: mine"})
        self.assertEqual(("PUT", "Draft: mine"), (own.calls[0][0], own.calls[0][3]["title"]))

    def test_commits_come_back_oldest_first(self):
        api = Api([
            {"id": "new", "committed_date": "2026-10-02T00:00:00Z"},
            {"id": "old", "committed_date": "2026-10-01T00:00:00Z"},
        ])
        answer = forge().proposal_commits(api, "acme/infra", {"number": 1})
        self.assertEqual(["old", "new"], [c["sha"] for c in answer["commits"]])

    def test_page_one_holds_the_oldest_commits_however_long_the_mr(self):
        # 150 commits, which GitLab serves newest first: c150..c51, then c50..c1.
        newest_first = [{"id": f"c{n}"} for n in range(150, 0, -1)]
        first = forge().proposal_commits(
            Api(newest_first[:100], newest_first[100:]), "acme/infra", {"number": 1, "limit": 100}
        )
        self.assertEqual(("c1", "c100"), (first["commits"][0]["sha"], first["commits"][-1]["sha"]))
        self.assertTrue(first["truncated"])
        second = forge().proposal_commits(
            Api(newest_first[:100], newest_first[100:]), "acme/infra", {"number": 1, "limit": 100, "page": 2}
        )
        self.assertEqual(["c101", "c150"], [second["commits"][0]["sha"], second["commits"][-1]["sha"]])
        self.assertFalse(second["truncated"])

    def test_list_by_author_reads_the_total_header(self):
        bot = {"username": "project_1001_bot_3f2a9c"}
        api = Api(([mr(4, state="merged", merged_at="2026-10-03T00:00:00Z", author=bot)], {"x-total": "41"}))
        answer = forge().proposal_list_by_author(
            api, "acme/infra", {"author": "project_1001_bot_3f2a9c", "authorId": 7, "page": 2, "limit": 1}
        )
        self.assertEqual([True], api.with_headers)
        self.assertEqual(41, answer["total"])
        self.assertEqual(["merged"], [p["state"] for p in answer["proposals"]])
        self.assertTrue(answer["proposals"][0]["authorBot"])
        self.assertTrue(answer["truncated"])
        self.assertEqual("projects/acme%2Finfra/merge_requests", api.calls[0][1])
        self.assertEqual(
            {
                "author_username": "project_1001_bot_3f2a9c",
                "state": "all",
                "order_by": "updated_at",
                "sort": "desc",
                "per_page": 1,
                "page": 2,
            },
            api.calls[0][2],
        )
        # GitLab leaves the header off past ten thousand rows; that is no count.
        missing = forge().proposal_list_by_author(
            Api(([], {})), "acme/infra", {"author": "u", "authorId": 7}
        )
        self.assertIsNone(missing["total"])

    def test_tally_reads_one_total_per_state_and_refuses_a_missing_one(self):
        # Merged, closed and every state together; open is the difference,
        # since the three counts are separate requests, not one snapshot.
        api = Api(([], {"x-total": "5"}), ([], {"x-total": "1"}), ([], {"x-total": "8"}))
        answer = forge().proposal_tally(api, "acme/infra", {"author": "u", "authorId": 7})
        self.assertEqual({"open": 2, "merged": 5, "closed": 1, "total": 8}, answer)
        self.assertEqual(["merged", "closed", "all"], [call[2]["state"] for call in api.calls])
        self.assertEqual({1}, {call[2]["per_page"] for call in api.calls})
        with self.assertRaises(WorkspaceError):
            forge().proposal_tally(Api(([], {})), "acme/infra", {"author": "u", "authorId": 7})

    def test_the_closer_of_a_merged_request_is_unknown(self):
        answer = forge().proposal_closer(Api(mr(3, state="merged", closed_by=None)), "acme/infra", {"number": 3})
        self.assertEqual({"actor": "", "bot": False}, answer)

    def test_any_note_takes_an_award_and_already_awarded_is_fine(self):
        api = Api({"id": 1})
        answer = forge().proposal_acknowledge(api, "acme/infra", {"number": 1, "comment": {"id": 9, "kind": "review_comment"}})
        self.assertTrue(answer["acknowledged"])
        self.assertEqual("projects/acme%2Finfra/merge_requests/1/notes/9/award_emoji", api.calls[0][1])
        self.assertEqual({"name": "eyes"}, api.calls[0][3])
        # GitLab answers a second award with a 404 carrying the validation error.
        again = Api(WorkspaceError("not found", status=404, detail="404 Award Emoji Name has already been taken Not Found"))
        self.assertTrue(forge().proposal_acknowledge(again, "acme/infra", {"number": 1, "comment": {"id": 9, "kind": "issue"}})["acknowledged"])
        missing = Api(WorkspaceError("not found", status=404, detail="404 Note Not Found"))
        with self.assertRaises(WorkspaceError):
            forge().proposal_acknowledge(missing, "acme/infra", {"number": 1, "comment": {"id": 9, "kind": "issue"}})
        self.assertFalse(forge().proposal_acknowledge(Api(), "acme/infra", {"number": 1, "comment": {"id": 9, "kind": "review"}})["acknowledged"])


class IssueTest(unittest.TestCase):
    def test_both_halves_of_the_filter_are_listing_parameters(self):
        api = Api([])
        forge().issue_list(api, "acme/infra", {
            "state": "open", "labels": ["a"], "excludeLabels": ["status:claimed"], "query": "drift",
        })
        params = api.calls[0][2]
        self.assertEqual("opened", params["state"])
        self.assertEqual("a", params["labels"])
        self.assertEqual("status:claimed", params["not[labels]"])
        self.assertEqual("drift", params["search"])
        self.assertEqual("projects/acme%2Finfra/issues", api.calls[0][1])

    def test_close_sends_the_state_event_and_accepts_the_shared_reasons(self):
        api = Api({"iid": 4, "state": "closed"})
        answer = forge().issue_close(api, "acme/infra", {"number": 4, "reason": "not-planned"})
        self.assertEqual({"state_event": "close"}, api.calls[0][3])
        self.assertEqual("closed", answer["issue"]["state"])
        with self.assertRaises(WorkspaceError):
            forge().issue_close(Api(), "acme/infra", {"number": 4, "reason": "duplicate"})


class LabelTest(unittest.TestCase):
    def test_a_created_label_gets_a_colour_with_its_hash(self):
        api = Api(WorkspaceError("404 Label Not Found", status=404), {"name": "x", "color": "#6699cc"})
        answer = forge().label_ensure(api, "acme/infra", {"name": "x"})
        self.assertEqual("#6699cc", api.calls[1][3]["color"])
        self.assertEqual("6699cc", answer["label"]["color"])
        api = Api(WorkspaceError("404", status=404), {"name": "x", "color": "#fbca04"})
        forge().label_ensure(api, "acme/infra", {"name": "x", "color": "fbca04"})
        self.assertEqual("#fbca04", api.calls[1][3]["color"])

    def test_an_unchanged_label_is_not_written(self):
        held = {"name": "x", "color": "#FBCA04", "description": "d"}
        api = Api(held)
        answer = forge().label_ensure(api, "acme/infra", {"name": "x", "color": "fbca04", "description": "d"})
        self.assertEqual(["GET"], [call[0] for call in api.calls])
        self.assertEqual("FBCA04", answer["label"]["color"])

    def test_only_a_changed_field_is_written(self):
        api = Api({"name": "x", "color": "#fbca04", "description": "old"}, {"name": "x"})
        forge().label_ensure(api, "acme/infra", {"name": "x", "color": "fbca04", "description": "new"})
        self.assertEqual(["GET", "PUT"], [call[0] for call in api.calls])
        self.assertEqual({"description": "new"}, api.calls[1][3])

    def test_a_label_name_is_encoded_in_its_path(self):
        api = Api({"name": "status:in progress", "color": "#000000"})
        forge().label_ensure(api, "acme/infra", {"name": "status:in progress"})
        self.assertEqual("projects/acme%2Finfra/labels/status%3Ain%20progress", api.calls[0][1])


class WriteAccessTest(unittest.TestCase):
    def test_developer_and_above_may_write(self):
        for level, expected in ((30, True), (40, True), (20, False)):
            with self.subTest(level=level):
                api = Api([{"id": 7, "username": "dev", "bot": False}], {"access_level": level})
                self.assertIs(expected, forge().can_write(api, "acme/infra", "dev"))
                self.assertEqual("projects/acme%2Finfra/members/all/7", api.calls[1][1])

    def test_a_stranger_is_no_and_a_failed_lookup_is_not_an_answer(self):
        person = {"id": 7, "bot": False}
        self.assertIs(False, forge().can_write(Api([]), "acme/infra", "nobody"))
        self.assertIs(False, forge().can_write(Api([person], WorkspaceError("x", status=404)), "acme/infra", "dev"))
        self.assertIsNone(forge().can_write(Api([person], WorkspaceError("x", status=502)), "acme/infra", "dev"))
        self.assertIsNone(forge().can_write(Api(WorkspaceError("x", status=502)), "acme/infra", "dev"))

    def test_an_author_the_caller_marks_as_a_bot_is_no_without_a_lookup(self):
        # Review (#2437): `bot=True` from the broker was discarded and the
        # answer re-derived with up to two user lookups.
        api = Api()
        self.assertIs(False, forge().can_write(api, "acme/infra", "project_1_bot_ab", bot=True))
        self.assertEqual([], api.calls)

    def test_an_automation_is_never_a_writer_whatever_its_name_or_role(self):
        # Review round 3: a service account named like a person, holding
        # Developer, read as a person and its comments became requests.
        # The username search may leave `bot` out (a non-admin token): then
        # the user itself is read.
        listed = Api([{"id": 7, "username": "ci-deployer", "bot": True}])
        self.assertIs(False, forge().can_write(listed, "acme/infra", "ci-deployer"))
        self.assertEqual(1, len(listed.calls))
        asked = Api([{"id": 7, "username": "ci-deployer"}], {"id": 7, "bot": True})
        self.assertIs(False, forge().can_write(asked, "acme/infra", "ci-deployer"))
        self.assertEqual("users/7", asked.calls[1][1])
        person = Api([{"id": 8, "username": "dev"}], {"id": 8, "bot": False}, {"access_level": 30})
        self.assertIs(True, forge().can_write(person, "acme/infra", "dev"))
        unread = Api([{"id": 7, "username": "x"}], WorkspaceError("x", status=502))
        self.assertIsNone(forge().can_write(unread, "acme/infra", "x"))


class TranslationTest(unittest.TestCase):
    def test_bookkeeping_rows_do_not_crowd_comments_out_of_the_limit(self):
        # Review round 4: a merge request's notes are mostly GitLab's own
        # bookkeeping, and counting those rows against `limit` reported a
        # short conversation truncated -- which the sweep refuses.
        def note(i, system):
            return {"id": i, "body": f"n{i}", "system": system, "author": {"username": "dev"}, "created_at": str(i)}

        api = Api(
            {"iid": 1, "state": "opened"},
            [note(1, True), note(2, True), note(3, False)],
            [note(4, False), note(5, False)],
        )
        answer = forge().issue_view(api, "acme/infra", {"number": 1, "comments": True, "limit": 3})
        self.assertEqual([3, 4, 5], [c["id"] for c in answer["comments"]])
        self.assertFalse(answer["commentsTruncated"])
        self.assertEqual(2, api.calls[2][2]["page"])

    def test_bookkeeping_notes_are_not_comments_and_diff_notes_are_review_comments(self):
        api = Api({"iid": 1, "state": "opened"}, [
            {"id": 1, "body": "please fix", "system": False, "author": {"username": "dev"}, "created_at": "1"},
            {"id": 2, "body": "changed the description", "system": True, "author": {"username": "dev"}, "created_at": "2"},
            {"id": 3, "body": "this line", "system": False, "author": {"username": "dev"}, "created_at": "3",
             "position": {"new_path": "a.yaml", "new_line": 4}},
        ])
        answer = forge().issue_view(api, "acme/infra", {"number": 1, "comments": True})
        self.assertEqual([("issue", 1), ("review_comment", 3)], [(c["kind"], c["id"]) for c in answer["comments"]])
        self.assertEqual(("a.yaml", 4), (answer["comments"][1]["path"], answer["comments"][1]["line"]))
        self.assertEqual("issue-1", answer["comments"][0]["ref"])

    def test_a_token_bot_user_is_recognised_as_automation(self):
        # Through a verb, as every caller sees it: the boundary test keeps the
        # forge's modules behind the package surface.
        notes = [
            {"id": i, "body": "x", "system": False, "author": author, "created_at": str(i)}
            for i, author in enumerate([
                {"username": "project_1001_bot_3f2a"},
                {"username": "group_42_bot"},
                {"username": "project_1001_bot2"},  # an older instance's numbering
                {"username": "x", "bot": True},
                # Review round 2: service accounts and GitLab's own bots.
                {"username": "service_account_group_42_a1b2"},
                {"username": "Support-Bot"},
                {"username": "GitLab-Security-Bot"},
                # Review round 3: names a person can also choose are people
                # here; an automation behind one is refused by the write check.
                {"username": "kube-agents-eval-bot"},
                {"username": "duo-arch"},
                {"username": "service_account_fan"},
                {"username": "ghost"},
            ])
        ]
        answer = forge().issue_view(Api({"iid": 1, "state": "opened"}, notes), "acme/infra", {"number": 1, "comments": True})
        self.assertEqual([True] * 7 + [False] * 4, [c["bot"] for c in answer["comments"]])

    def test_states_and_iids(self):
        cases = (
            ({"state": "opened", "iid": 3, "id": 999}, "open", 3, ""),
            ({"state": "locked", "iid": 3, "id": 999}, "open", 3, ""),  # being merged
            ({"state": "closed", "iid": 3, "closed_at": "2026-10-02"}, "closed", 3, "2026-10-02"),
            ({"state": "merged", "iid": 3, "merged_at": "2026-10-01", "closed_at": None}, "merged", 3, "2026-10-01"),
        )
        for node, state, number, closed in cases:
            with self.subTest(state=node["state"]):
                proposal = forge().proposal_view(Api(node), "acme/infra", {"number": 3})["proposal"]
                self.assertEqual((state, number, closed), (proposal["state"], proposal["number"], proposal["closed"]))
        issue = forge().issue_view(Api({"state": "opened", "iid": 2}), "acme/infra", {"number": 2})["issue"]
        self.assertEqual("open", issue["state"])

    def test_merge_commit_prefers_the_merge_then_the_squash(self):
        merge, squash = "a" * 40, "b" * 40
        cases = (
            ({"state": "merged", "merge_commit_sha": merge, "squash_commit_sha": squash}, merge),
            ({"state": "merged", "merge_commit_sha": None, "squash_commit_sha": squash}, squash),
            # A fast-forward merge leaves no single commit to name.
            ({"state": "merged", "merge_commit_sha": None, "squash_commit_sha": None}, None),
            ({"state": "opened", "merge_commit_sha": merge}, None),
        )
        for node, expected in cases:
            with self.subTest(node=node):
                proposal = forge().proposal_view(Api(dict(node, iid=3)), "acme/infra", {"number": 3})["proposal"]
                self.assertEqual(expected, proposal["mergeCommit"])


class ReachTest(unittest.TestCase):
    def test_reach_lists_every_project_the_tokens_account_belongs_to(self):
        page = [{"path_with_namespace": f"acme/p{i}"} for i in range(100)]
        api = Api(page, [{"path_with_namespace": "other/x"}])
        paths, cut_short = forge().reach(api)
        self.assertEqual(101, len(paths))
        self.assertFalse(cut_short)
        self.assertEqual({"membership": "true", "simple": "true", "per_page": 100, "page": 1}, api.calls[0][2])
        self.assertEqual("projects", api.calls[0][1])

    def test_reach_says_when_it_stopped_short(self):
        page = [{"path_with_namespace": "acme/p"}] * 100
        api = Api(*([page] * GitLabForge.REACH_PAGES))
        _, cut_short = forge().reach(api)
        self.assertTrue(cut_short)


class ErrorsTest(unittest.TestCase):
    def test_a_refused_token_names_the_secret(self):
        error = providers.forge_error(401, "401 Unauthorized", forge().error_overrides)
        self.assertEqual("FORGE_UNAUTHENTICATED", error.fields["code"])
        self.assertIn("credentialsRef", str(error))

    def test_a_validation_failure_is_a_bad_argument_not_a_retry(self):
        # Recorded live: a merge request from a branch that was never pushed.
        error = providers.forge_error(
            400, "source_branch: does not exist", forge().error_overrides
        )
        self.assertEqual("FORGE_REJECTED", error.fields["code"])


class RegistryTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def configure(self, forges):
        path = self.dir / "forges.json"
        path.write_text(json.dumps({"forges": forges}))
        os.environ[registry_module.FORGES_CONFIG_ENV] = str(path)

    def test_an_unconfigured_gitlab_com_is_a_named_gap_not_a_forge(self):
        os.environ.pop(registry_module.FORGES_CONFIG_ENV, None)
        forge_, _ = providers.Registry().resolve("https://gitlab.com/acme/infra")
        self.assertEqual("gitlab", forge_.name)
        with self.assertRaises(ForgeUnsupported) as caught:
            forge_.clone_url("acme/infra")
        self.assertIn("no credential is configured for gitlab.com", str(caught.exception))

    def test_a_configured_self_managed_gitlab_leaves_gitlab_com_a_gap(self):
        self.configure([{"provider": "gitlab", "host": "gitlab.example.com", "tokenPath": "/t", "allowedPaths": []}])
        registry = providers.Registry()
        self.assertEqual(1, len(registry.forges))
        stub, _ = registry.resolve("https://gitlab.com/acme/infra")
        with self.assertRaises(ForgeUnsupported):
            stub.clone_url("acme/infra")

    def test_github_and_gitlab_resolve_by_host_and_a_bare_name_by_neither(self):
        self.configure([
            {"provider": "github", "host": "github.com"},
            {"provider": "gitlab", "host": "gitlab.example.com", "tokenPath": "/t", "allowedPaths": []},
        ])
        registry = providers.Registry()
        self.assertEqual("gitlab", registry.resolve("https://gitlab.example.com/acme/infra")[0].name)
        self.assertEqual("gitlab", registry.resolve("gitlab.example.com/acme/sub/infra")[0].name)
        self.assertEqual("github", registry.resolve("https://github.com/acme/infra")[0].name)
        with self.assertRaises(ForgeUnsupported):
            registry.resolve("acme/infra")

    def test_a_gitlab_only_install_keeps_the_bare_name(self):
        self.configure([{"provider": "gitlab", "host": "gitlab.com", "tokenPath": "/t", "allowedPaths": []}])
        forge_, repo = providers.Registry().resolve("acme/infra")
        self.assertEqual(("gitlab", "acme/infra"), (forge_.name, repo))


class QuickActionLineTest(unittest.TestCase):
    """A line that starts with `/` in a note or a description is a quick action
    GitLab runs; every text this forge posts has such lines moved one space in."""

    @staticmethod
    def plain(text):
        """What an issue description of `text` is posted as."""
        api = Api({"iid": 3, "state": "opened"})
        forge().issue_create(api, "acme/infra", {"title": "t", "body": text})
        return api.calls[0][3]["description"]

    TEXT = "Pin the chart.\n/label ~x\nsee a/b and /etc at the end"
    POSTED = "Pin the chart.\n /label ~x\nsee a/b and /etc at the end"

    def test_lines_that_start_with_a_slash_are_moved_in(self):
        plain = self.plain
        for text, want in (
            ("/merge", " /merge"),
            ("a\n/approve", "a\n /approve"),
            ("a\r\n/approve\r\n", "a\r\n /approve\r\n"),
            ("a\r/close", "a\r /close"),
            ("a\n\n/x\n/y", "a\n\n /x\n /y"),
            ("a\n//two", "a\n //two"),
            ("```\n/in a fence\n```", "```\n /in a fence\n```"),
        ):
            with self.subTest(text=text):
                self.assertEqual(want, plain(text))

    def test_other_slashes_are_left_alone(self):
        plain = self.plain
        for text in ("", "a/b", "see /etc/hosts", " /already in", "\t/tabbed", "a\n x /y"):
            with self.subTest(text=text):
                self.assertEqual(text, plain(text))

    def test_a_merge_request_description_on_create(self):
        api = Api(mr())
        forge().proposal_create(api, "acme/infra", {
            "title": "t", "body": self.TEXT, "source": "platform-agent/x", "target": "main",
        })
        self.assertEqual(self.POSTED, api.calls[0][3]["description"])

    def test_a_merge_request_description_on_update(self):
        api = Api(mr())
        forge().proposal_update(api, "acme/infra", {"number": 1, "body": self.TEXT})
        self.assertEqual(("PUT", self.POSTED), (api.calls[0][0], api.calls[0][3]["description"]))

    def test_a_merge_request_note(self):
        api = Api({"id": 9, "body": self.POSTED, "author": {"username": "u"}})
        forge().proposal_comment(api, "acme/infra", {"number": 1, "body": self.TEXT})
        self.assertEqual({"body": self.POSTED}, api.calls[0][3])

    def test_an_issue_description_on_create(self):
        api = Api({"iid": 3, "state": "opened"})
        forge().issue_create(api, "acme/infra", {"title": "t", "body": self.TEXT})
        self.assertEqual(self.POSTED, api.calls[0][3]["description"])

    def test_an_issue_description_on_update(self):
        api = Api({"iid": 3, "state": "opened"})
        forge().issue_update(api, "acme/infra", {"number": 3, "body": self.TEXT})
        self.assertEqual(self.POSTED, api.calls[0][3]["description"])

    def test_an_issue_note(self):
        api = Api({"id": 9, "body": self.POSTED, "author": {"username": "u"}})
        forge().issue_comment(api, "acme/infra", {"number": 3, "body": self.TEXT})
        self.assertEqual({"body": self.POSTED}, api.calls[0][3])


# GitLab's score for one combined request, measured on gitlab.com at
# `BATCH_ROWS_MAX` rows with the documents `BATCH_SELECTIONS` builds: a fixed
# part, and a part for each project by shape. A request that scores over the
# cut-off is refused and still costs a call.
MEASURED_SCORE_FIXED = 3
MEASURED_SCORE_PER_PROJECT = {
    "issues-updated": 16, "issues-labelled": 16, "issues-unlabelled": 16, "proposals-open": 19, "head-revision": 15,
}
SCORE_CUT_OFF = 250


class Graphql:
    """Answers each combined request with the next `data`; records the document and variables."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent = []

    def __call__(self, document, variables):
        self.sent.append((document, variables))
        answer = self.answers.pop(0)
        if isinstance(answer, WorkspaceError):
            raise answer
        return answer


def issue_node(iid, **extra):
    node = {"iid": str(iid), "title": f"issue {iid}", "state": "opened", "updatedAt": "2026-10-01T00:00:00Z",
            "labels": {"nodes": [{"title": "status:in-progress"}]}}
    node.update(extra)
    return node


def mr_node(iid, source=1001, target=1001):
    return {"iid": str(iid), "updatedAt": "2026-10-02T00:00:00Z", "sourceBranch": f"platform-agent/fix-{iid}",
            "sourceProjectId": source, "targetProjectId": target, "labels": {"nodes": []}}


class BatchListTest(unittest.TestCase):
    """The batch listing on GitLab: one GraphQL request for several projects."""

    def query(self, shape, **fields):
        return providers.batch_query({"shape": shape, **fields})

    def test_every_size_keeps_a_request_under_the_score_gitlab_refuses(self):
        self.assertEqual(set(providers.BATCH_SHAPES), set(GitLabForge.batch_sizes))
        for shape, size in GitLabForge.batch_sizes.items():
            with self.subTest(shape=shape):
                score = MEASURED_SCORE_FIXED + size * MEASURED_SCORE_PER_PROJECT[shape]
                self.assertLess(score, SCORE_CUT_OFF)
        # The negated label filter scores as the other issue shapes do, so it takes their size.
        self.assertEqual(13, GitLabForge.batch_sizes["issues-unlabelled"])

    def test_the_endpoint_is_the_configured_hosts_own(self):
        self.assertEqual("https://gitlab.com/api/graphql", forge().graphql_url)
        self.assertEqual("https://gitlab.example.com/api/graphql", forge("gitlab.example.com").graphql_url)

    def test_one_request_asks_every_project_under_its_own_alias_and_variable(self):
        graphql = Graphql({"r0": {"issues": {"nodes": [issue_node(7)]}}, "r1": {"issues": {"nodes": []}}})
        answers = forge().batch_list(
            graphql, ["acme/infra", "acme/sub/tools"], self.query("issues-updated", since="2026-09-30T22:00:00-02:00")
        )
        self.assertEqual(1, len(graphql.sent))
        document, variables = graphql.sent[0]
        self.assertEqual(
            {"since": "2026-10-01T00:00:00Z", "rows": 5, "r0": "acme/infra", "r1": "acme/sub/tools"}, variables
        )
        self.assertTrue(document.startswith("query($since: Time, $rows: Int, $r0: ID!, $r1: ID!) {"))
        self.assertIn("r0: project(fullPath: $r0) { issues(updatedAfter: $since, sort: UPDATED_DESC, first: $rows)", document)
        self.assertIn("r1: project(fullPath: $r1)", document)
        # Any state: a closed issue was updated too.
        self.assertNotIn("state:", document)
        self.assertEqual(
            {
                "acme/infra": {
                    "issues": [
                        {"number": 7, "title": "issue 7", "state": "open", "labels": ["status:in-progress"],
                         "updated": "2026-10-01T00:00:00Z"}
                    ],
                    "complete": True,
                },
                "acme/sub/tools": {"issues": [], "complete": True},
            },
            answers,
        )

    def test_labelled_issues_are_open_ones_with_the_label_as_a_variable(self):
        graphql = Graphql({"r0": {"issues": {"nodes": [issue_node(1), issue_node(2, state="closed")]}}})
        answer = forge().batch_list(graphql, ["acme/infra"], self.query("issues-labelled", label="status:in-progress", rows=2))
        document, variables = graphql.sent[0]
        self.assertIn("issues(state: opened, labelName: $label, sort: UPDATED_DESC, first: $rows)", document)
        self.assertEqual({"label": ["status:in-progress"], "rows": 2, "r0": "acme/infra"}, variables)
        self.assertNotIn("status:in-progress", document)
        # Two rows asked and two sent: GitLab may hold more.
        self.assertIs(False, answer["acme/infra"]["complete"])
        self.assertEqual(["open", "closed"], [row["state"] for row in answer["acme/infra"]["issues"]])

    SKIPPED = ["status:in-progress", "agent:ignore", 'x"] }) { id } evil: project(fullPath: "other/secret']

    def test_unlabelled_issues_are_open_ones_with_the_names_as_one_variable(self):
        graphql = Graphql({"r0": {"issues": {"nodes": [issue_node(4, labels={"nodes": []}), issue_node(3)]}}, "r1": None})
        answers = forge().batch_list(
            graphql, ["acme/infra", "acme/gone"], self.query("issues-unlabelled", excludeLabels=self.SKIPPED, rows=2)
        )
        document, variables = graphql.sent[0]
        self.assertEqual("query($labels: [String!], $rows: Int, $r0: ID!, $r1: ID!) {", document[: document.index("{") + 1])
        self.assertIn(
            "r0: project(fullPath: $r0) { issues(state: opened, not: {labelName: $labels}, sort: UPDATED_DESC, first: $rows)",
            document,
        )
        self.assertEqual({"labels": self.SKIPPED, "rows": 2, "r0": "acme/infra", "r1": "acme/gone"}, variables)
        # A name is data: none of them is part of the document.
        for name in self.SKIPPED:
            self.assertNotIn(name, document)
        self.assertNotIn("secret", document)
        self.assertEqual([4, 3], [row["number"] for row in answers["acme/infra"]["issues"]])
        # Two rows asked and two sent: GitLab may hold more.
        self.assertIs(False, answers["acme/infra"]["complete"])
        self.assertEqual({"missing": True}, answers["acme/gone"])

    def test_a_keyword_among_the_unlabelled_names_is_refused_before_the_request(self):
        for label in ("None", "any"):
            graphql = Graphql()
            with self.subTest(label=label), self.assertRaises(WorkspaceError):
                forge().batch_list(graphql, ["acme/infra"], self.query("issues-unlabelled", excludeLabels=["x", label]))
            self.assertEqual([], graphql.sent)

    def through_the_transport(self, shape, answer, **fields):
        """`batch_list` over the HTTP transport, with the forge's GraphQL endpoint answering `answer`."""
        from test_providers_http_transport import Opener

        gitlab = forge()
        opener = Opener(answer)
        transport = providers.HttpTransport(
            gitlab.api_url, lambda: {"PRIVATE-TOKEN": "t"}, timeout=5, max_bytes=1 << 16,
            graphql_url=gitlab.graphql_url, opener=opener,
        )
        return lambda: gitlab.batch_list(transport.graphql, ["acme/infra", "acme/tools"], self.query(shape, **fields)), opener

    # What gitlab.com's GraphQL validation answers, status 200, for an argument,
    # an input field and a variable type it does not have: whole error objects,
    # in the layout read on gitlab.com.
    NO_SUCH_FILTER = {
        "no `not` argument": {
            "message": "Field 'issues' doesn't accept argument 'not'",
            "locations": [{"line": 1, "column": 90}],
            "path": ["query", "r0", "issues", "not"],
            "extensions": {"code": "argumentNotAccepted", "name": "issues", "typeName": "Field", "argumentName": "not"},
        },
        "no `labelName` in it": {
            "message": "InputObject 'NegatedIssueFilterInput' doesn't accept argument 'labelName'",
            "locations": [{"line": 1, "column": 96}],
            "path": ["query", "r0", "issues", "not", "labelName"],
            "extensions": {
                "code": "argumentNotAccepted", "name": "NegatedIssueFilterInput", "typeName": "InputObject",
                "argumentName": "labelName",
            },
        },
        "another type for it": {
            "message": "Nullability mismatch on variable $labels and argument labelName ([String!] / [String])",
            "locations": [{"line": 1, "column": 95}],
            "path": ["query", "r0", "issues", "not", "labelName"],
            "extensions": {
                "code": "variableMismatch", "variableName": "labels", "typeName": "[String!]",
                "argumentName": "labelName", "errorMessage": "Nullability mismatch",
            },
        },
    }
    # The error gitlab.com adds when the refused argument was the variable's one use.
    UNUSED_VARIABLE = {
        "message": "Variable $labels is declared by anonymous query but not used",
        "locations": [{"line": 1, "column": 1}],
        "path": ["query"],
        "extensions": {"code": "variableNotUsed", "variableName": "labels"},
    }

    def test_a_gitlab_without_the_unlabelled_filter_refuses_the_request_under_its_own_code(self):
        for case, error in self.NO_SUCH_FILTER.items():
            # In the order gitlab.com gave them, and with the other error first.
            for order, errors in (("as read", [error, self.UNUSED_VARIABLE]), ("reversed", [self.UNUSED_VARIABLE, error])):
                with self.subTest(case=case, order=order):
                    ask, opener = self.through_the_transport(
                        "issues-unlabelled", {"errors": errors}, excludeLabels=["status:in-progress"]
                    )
                    with self.assertRaises(WorkspaceError) as caught:
                        ask()
                    refused = caught.exception
                    self.assertEqual((501, "FORGE_FILTER_UNSUPPORTED"), (refused.status, refused.fields["code"]))
                    self.assertEqual("issues-unlabelled", refused.fields["shape"])
                    self.assertNotIsInstance(refused, ForgeUnsupported)
                    self.assertFalse(providers.batch_missing(refused))
                    # One request: the refusal is of the document, not of a project.
                    self.assertEqual(1, len(opener.requests))

    def test_a_filter_refusal_behind_the_error_strings_the_transport_keeps_is_a_generic_fault(self):
        # The transport keeps the first five strings of the forge's errors. A
        # filter error after them is not seen, and the request fails as any
        # refused combined request does: still the whole request, never an answer.
        ahead = [self.UNUSED_VARIABLE, self.UNUSED_VARIABLE]
        ask, _ = self.through_the_transport(
            "issues-unlabelled", {"errors": ahead + [self.NO_SUCH_FILTER["no `not` argument"]]}, excludeLabels=["x"]
        )
        with self.assertRaises(WorkspaceError) as caught:
            ask()
        self.assertEqual((502, "FORGE_CALL_FAILED"), (caught.exception.status, caught.exception.fields["code"]))

    def test_any_other_refusal_of_the_unlabelled_request_keeps_its_own_code(self):
        too_costly = {"errors": [{"message": "Query has complexity of 300, which exceeds max complexity of 250"}]}
        ask, _ = self.through_the_transport("issues-unlabelled", too_costly, excludeLabels=["x"])
        with self.assertRaises(WorkspaceError) as caught:
            ask()
        self.assertEqual((502, "FORGE_CALL_FAILED"), (caught.exception.status, caught.exception.fields["code"]))
        for status, code in ((429, "FORGE_RATE_LIMITED"), (401, "FORGE_UNAUTHENTICATED")):
            refused = WorkspaceError("doesn't accept argument", status=status, code=code)
            with self.subTest(code=code), self.assertRaises(WorkspaceError) as caught:
                forge().batch_list(Graphql(refused), ["acme/infra"], self.query("issues-unlabelled", excludeLabels=["x"]))
            self.assertIs(refused, caught.exception)
        # The same words about another shape's document are a fault of that request.
        ask, _ = self.through_the_transport(
            "issues-labelled", {"errors": [self.NO_SUCH_FILTER["no `not` argument"]]}, label="x"
        )
        with self.assertRaises(WorkspaceError) as caught:
            ask()
        self.assertEqual((502, "FORGE_CALL_FAILED"), (caught.exception.status, caught.exception.fields["code"]))

    def test_a_label_gitlab_reads_as_a_keyword_is_refused_before_the_request(self):
        for label in ("None", "any"):
            graphql = Graphql()
            with self.subTest(label=label), self.assertRaises(WorkspaceError):
                forge().batch_list(graphql, ["acme/infra"], self.query("issues-labelled", label=label))
            self.assertEqual([], graphql.sent)

    def test_open_proposals_are_filtered_on_the_author_by_gitlab(self):
        graphql = Graphql({"r0": {"mergeRequests": {"nodes": [mr_node(3), mr_node(4, source=2002)]}}})
        query = {**self.query("proposals-open"), "author": "project_1001_bot_3f2a9c"}
        answer = forge().batch_list(graphql, ["acme/infra"], query)
        document, variables = graphql.sent[0]
        self.assertIn("mergeRequests(state: opened, authorUsername: $author, sort: UPDATED_DESC, first: $rows)", document)
        self.assertEqual("project_1001_bot_3f2a9c", variables["author"])
        rows = answer["acme/infra"]["proposals"]
        self.assertEqual(
            {"number": 3, "source": "platform-agent/fix-3", "sourceRepo": "acme/infra", "labels": [],
             "updated": "2026-10-02T00:00:00Z", "author": "project_1001_bot_3f2a9c"},
            rows[0],
        )
        # A merge request from a fork is not from this repository.
        self.assertEqual("", rows[1]["sourceRepo"])

    def test_an_author_that_is_no_account_name_is_refused_before_the_request(self):
        for author in ("", None, 'x" OR "1', "a b"):
            graphql = Graphql()
            with self.subTest(author=author), self.assertRaises(WorkspaceError):
                forge().batch_list(graphql, ["acme/infra"], {**self.query("proposals-open"), "author": author})
            self.assertEqual([], graphql.sent)

    def test_the_head_revision_is_the_last_commit_of_the_default_branch(self):
        graphql = Graphql({
            "r0": {"repository": {"tree": {"lastCommit": {"sha": "a" * 40}}}},
            "r1": {"repository": {"tree": None}},
        })
        answers = forge().batch_list(graphql, ["acme/infra", "acme/empty"], self.query("head-revision"))
        document, variables = graphql.sent[0]
        self.assertEqual("query($r0: ID!, $r1: ID!) {", document[: document.index("{") + 1])
        self.assertEqual({"r0": "acme/infra", "r1": "acme/empty"}, variables)
        self.assertEqual({"revision": "a" * 40}, answers["acme/infra"])
        # A project with no commit yet has no head.
        self.assertEqual({"revision": ""}, answers["acme/empty"])

    def test_a_project_gitlab_answers_null_for_is_missing_and_the_others_answer(self):
        # Null is GitLab's answer for a project that is gone and for one the token cannot read.
        head = {"repository": {"tree": {"lastCommit": {"sha": "a" * 40}}}}
        graphql = Graphql({"r0": head, "r1": None, "r2": head})
        answers = forge().batch_list(graphql, ["acme/infra", "acme/gone", "acme/tools"], self.query("head-revision"))
        self.assertEqual(
            {"acme/infra": {"revision": "a" * 40}, "acme/gone": {"missing": True}, "acme/tools": {"revision": "a" * 40}},
            answers,
        )
        self.assertEqual(1, len(graphql.sent))
        # A listing shape too: no rows and no `complete`, so it is not read as an empty project.
        graphql = Graphql({"r0": None, "r1": {"issues": {"nodes": [issue_node(7)]}}})
        answers = forge().batch_list(graphql, ["acme/gone", "acme/infra"], self.query("issues-labelled", label="x"))
        self.assertEqual({"missing": True}, answers["acme/gone"])
        self.assertEqual([7], [row["number"] for row in answers["acme/infra"]["issues"]])

    def test_an_answer_that_leaves_an_alias_out_or_holds_no_project_under_it_is_a_fault(self):
        # Only a null under the alias is GitLab saying it has no such project.
        head = {"repository": {"tree": {"lastCommit": {"sha": "a" * 40}}}}
        for data in ({"r0": head}, {"r0": head, "r1": "acme/gone"}, {"r0": head, "r1": []}, {"r0": head, "r1": False}):
            with self.subTest(data=data), self.assertRaises(WorkspaceError) as caught:
                forge().batch_list(Graphql(data), ["acme/infra", "acme/gone"], self.query("head-revision"))
            self.assertEqual((502, "FORGE_CALL_FAILED"), (caught.exception.status, caught.exception.fields["code"]))

    def test_a_key_the_answer_carries_beside_the_aliases_is_never_read(self):
        graphql = Graphql({
            "r0": {"repository": {"tree": {"lastCommit": {"sha": "a" * 40}}}},
            "r9": {"repository": {"tree": {"lastCommit": {"sha": "b" * 40}}}},
            "other/project": {"repository": {"tree": {"lastCommit": {"sha": "c" * 40}}}},
        })
        self.assertEqual(
            {"acme/infra": {"revision": "a" * 40}},
            forge().batch_list(graphql, ["acme/infra"], self.query("head-revision")),
        )

    def test_a_number_arrives_as_text_and_leaves_as_a_number(self):
        graphql = Graphql({"r0": {"issues": {"nodes": [issue_node(12), issue_node("x12"), {"iid": 5, "labels": None}]}}})
        rows = forge().batch_list(graphql, ["acme/infra"], self.query("issues-labelled", label="x"))["acme/infra"]["issues"]
        self.assertEqual([12, None, 5], [row["number"] for row in rows])
        self.assertEqual([], rows[2]["labels"])

    def test_a_refusal_of_the_combined_request_is_passed_on(self):
        refused = WorkspaceError("the forge refused a combined request", status=502, code="FORGE_CALL_FAILED")
        with self.assertRaises(WorkspaceError) as caught:
            forge().batch_list(Graphql(refused), ["acme/infra"], self.query("head-revision"))
        self.assertIs(refused, caught.exception)


class QuotaWindowTest(unittest.TestCase):
    def test_the_limit_gitlab_reports_is_a_minutes(self):
        # `RateLimit-Limit` is the quota of the current minute, so the budget
        # spreads it over one.
        self.assertEqual(60.0, GitLabForge.quota_window_seconds)
        self.assertEqual({}, dict(GitLabForge.quota_windows))
        self.assertEqual("core", GitLabForge.quota_resource("https://gitlab.com/api/graphql"))


if __name__ == "__main__":
    unittest.main()
