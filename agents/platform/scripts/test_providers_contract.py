"""One suite, run against every forge this install has, not one file per forge.

Each forge ships a directory of recorded API responses under
`testdata/providers/<forge name>/` -- the JSON its host actually returns for each
verb it claims to serve -- and this suite reads them. Test input lives with the
tests, not inside the package the images ship. The assertions are about the *neutral* shape: that a proposal
has three states rather than one forge's two-plus-a-timestamp, that a listing
says when it is truncated, that a verb a forge does not serve refuses by name.

The point of the inversion is where the cost of a second forge falls. A file
per forge means holding a new one to the same assertions is a shared-test edit
somebody has to remember; here a new forge adds its recordings under `testdata/`
and this file does not change.

Fixtures rather than a live API because CI has no credential and no egress, and
recorded rather than invented because an invented fixture encodes what its
author believed the API returns, which is the belief the test was supposed to
be checking.
"""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from providers import (
    AVAILABLE,
    BATCH_COMBINED_SHAPES,
    BATCH_HEAD_REVISION,
    BATCH_ISSUE_SHAPES,
    BATCH_MISSING,
    BATCH_MISSING_CODES,
    BATCH_ROW_FIELDS,
    BATCH_ROWS_KEY,
    BATCH_ROWS_MAX,
    BATCH_SHAPES,
    BATCH_VERB,
    COLLABORATION_VERBS,
    ISSUE_VERBS,
    LABEL_FIELDS,
    Forge,
    ForgeUnsupported,
    LabelsUnsupported,
    ProposalStateUnread,
    batch_missing,
    batch_query,
)
from providers.credentials import (
    BrokeredCredential,
    MintedReadCredential,
    NoCredential,
    StaticFileCredential,
)
from providers.base import newest_update_first
from providers.errors import forge_error
from providers.validate import MAX_PAGE_SIZE, SHA_RE
from workspace_paths import WorkspaceError

SCRIPTS = Path(__file__).resolve().parent

# What each verb's answer is keyed by, and which concept that key holds. Derived
# from the verb name because the naming is the contract: `issue-list` returns
# `issues`, and a forge that returned something else has not implemented the
# verb the caller asked for.
CONCEPTS = {"proposal": "proposal", "issue": "issue", "label": "label"}

# The fields a caller may rely on, per concept. A forge may not omit one and may
# not add its own vocabulary alongside them -- the second is the failure that
# matters, because a caller that finds `head.ref` in the answer starts using it.
SHAPES: dict[str, frozenset[str]] = {
    # `sourceRepo` and `sourceRevision` sit beside `source` because a branch
    # name alone answers neither "whose branch is this" nor "what is on it now".
    # `mergeCommit` is null unless merged; then it is the merge or squash
    # commit, or after a rebase or fast-forward merge the target's tip, which
    # may not hold the whole change -- a revert must check. GitLab answers null
    # for a fast-forward merge. Bitbucket Cloud answers a 12-character
    # abbreviation, so compare it with git's full id as a prefix; Bitbucket Data
    # Center may answer null for a merged pull request.
    "proposal": frozenset(
        {
            "number",
            "title",
            "state",
            "draft",
            "author",
            "labels",
            "source",
            "sourceRepo",
            "sourceRevision",
            "target",
            "url",
            "created",
            "updated",
            "closed",
            "mergeCommit",
            "body",
        }
    ),
    "issue": frozenset(
        {
            "number",
            "title",
            "state",
            "author",
            "labels",
            "assignees",
            "url",
            "created",
            "updated",
            "body",
        }
    ),
    # `id` and `kind` are what `proposal-acknowledge` takes back; `ref` is the
    # two together, and the only one of the three unique across endpoints.
    # `path` and `line` are empty except on an inline review comment.
    # `bot` is the forge's own answer about the author, carried beside `author`
    # because it cannot be read off it: every login is normalised on the way
    # through (GitHub's `[bot]` suffix is stripped), so the spelling a caller
    # sees no longer says what the forge said.
    "comment": frozenset(
        {"id", "ref", "kind", "author", "bot", "created", "body", "url", "path", "line"}
    ),
    # `email` is the git author email and `bot` whether the linked account is
    # an automation: the install's own commits carry an address no forge links
    # to an account, so a login alone cannot tell them from a person's.
    "commit": frozenset({"sha", "author", "email", "bot", "committed", "message", "url"}),
    "label": frozenset({"name", "color", "description"}),
}
COMMENT_KINDS = frozenset({"issue", "review_comment", "review"})

PROPOSAL_STATES = frozenset({"open", "closed", "merged"})

# The two reads that the rule of an unattended write asks of an adapter
# (docs/designs/unattended-write-permit.md, row 8). Not verbs, and no reading
# of the sweep: a forge builds them or refuses.
PROPOSAL_STATE_READS = ("branch_proposals", "proposal_armed_states")
# Each (forge, read) that an adapter builds. Each other pair refuses.
PROPOSAL_STATE_READS_BUILT: frozenset[tuple[str, str]] = frozenset(
    {("github", "branch_proposals"), ("github", "proposal_armed_states")}
)

# The readings a sweep takes of a forge. Not agent verbs, so no forge lists
# them in `verbs`, and every forge here ships a recording for each.
READING_VERBS = (
    "proposal-list-by-author",
    "proposal-tally",
    "proposal-reviews",
    "proposal-closer",
)
AUTHORED_SHAPE = frozenset(
    {"number", "state", "author", "authorBot", "created", "updated", "closed"}
)
REVIEW_SHAPE = frozenset({"id", "state", "author", "bot", "created"})
REVIEW_STATES = frozenset({"approved", "changes_requested", "commented", "dismissed"})
# What every recording of `proposal-list-by-author` and `proposal-tally` says
# the forge counted, and who closed the proposal in `proposal-closer`.
RECORDED_TOTAL = 8
# Forges whose listing gives no count of the query, so `total` is None.
FORGES_WITHOUT_A_COUNT = frozenset({"bitbucket-datacenter", "azure-devops"})
# Forges whose author filter cannot find the install's account, so the forge
# reads the repository's proposals and keeps the author's itself.
FORGES_THAT_FILTER_THE_AUTHOR_HERE = frozenset({"bitbucket-datacenter"})
# How a merged proposal's `mergeCommit` reads, per forge, where it is not the
# full 40-character sha: Bitbucket Cloud abbreviates it to 12. Data Center may
# leave it out -- the recorded listings do -- so None is allowed there too.
MERGE_COMMIT_PATTERN = {"bitbucket": r"^[0-9a-f]{12}$"}
FORGES_THAT_MAY_OMIT_THE_MERGE_COMMIT = frozenset({"bitbucket-datacenter"})
RECORDED_TALLY = {"open": 2, "merged": 5, "closed": 1}
RECORDED_CLOSER = {"actor": "example-maintainer", "bot": False}
# The address the broker stamps the install's proxied commits with. No forge
# links it to an account, so each recording carries one such commit.
INSTALL_COMMIT_EMAIL = "platform-agent@kube-agents.invalid"
INSTALL_COMMIT_NAME = "platform-agent"

# Payload fields that hold text a caller wrote, as opposed to an identifier or
# an enumerated value the protocol fixed. These are what must never reach a
# path, a query string or an argv.
PROSE_FIELDS = ("title", "body", "comment", "description")

# The write verbs that carry none of it. Named, because "the fixture has no
# prose in it" is otherwise indistinguishable from "the fixture forgot to put
# any in", and the second is how the check above goes quiet. `issue-close`'s
# `reason` is on this side of the line: the forge takes two fixed words for it,
# so it is an enumeration spelled in letters rather than something a caller
# wrote.
PROSELESS_WRITES = frozenset({"proposal-close", "issue-close"})


TESTDATA = Path(__file__).resolve().parent / "testdata" / "providers"

# How the fixtures' repository, `acme/infra`, appears in a forge's API path.
REPOSITORY_IN_PATH = ("acme/infra", "acme%2Finfra", "acme/repos/infra")


def strings_in(value: Any) -> list[str]:
    """Every string in a request body, at any depth.

    A forge's API may nest the text a caller wrote -- Bitbucket Cloud takes a
    comment as `{"content": {"raw": ...}}` -- and it is still in the body, not
    in the path or the query.
    """
    if isinstance(value, dict):
        return [text for item in value.values() for text in strings_in(item)]
    if isinstance(value, list):
        return [text for item in value for text in strings_in(item)]
    return [str(value)]


def fixtures_dir(forge_class: type) -> Path:
    """Where this forge's recordings live: keyed by its `name`, never by module.

    A forge that ships none fails here by name rather than being skipped."""
    return TESTDATA / forge_class.name


class Recorded:
    """The transport's `api`, answering from a fixture instead of the network.

    `repeat`, when given, answers every call past the recorded ones: the
    probe below uses it to say "the forge holds more of the same" to a forge
    that reads on past a full page.


    A response recorded as `{"__headers__": {...}, "__body__": ...}` is one
    whose headers the forge reads: a call that asks `with_headers` gets
    `(body, headers)` back, as the HTTP transport answers it, and a call
    asking for headers the recording does not hold fails.
    """

    def __init__(self, responses: list, repeat: Any = None) -> None:
        self.responses = list(responses)
        self.repeat = repeat
        self.calls: list[tuple] = []
        self.with_headers: list[bool] = []

    def __call__(
        self, method, path, *, params=None, body=None, raw=None, with_headers=False
    ) -> Any:
        self.calls.append((method, path, params, body, raw))
        self.with_headers.append(with_headers)
        if raw:
            # A raw request asks for a media type rather than JSON; no fixture
            # models a diff, and none needs to -- it is returned unparsed.
            return "diff --git a/x b/x\n"
        if not self.responses:
            if self.repeat is not None:
                return self.repeat
            raise AssertionError(f"the forge made an unfixtured call: {method} {path}")
        answer = self.responses.pop(0)
        # A recorded *refusal*: `{"__status__": 404}` is what the transport
        # would have raised for that call, so a verb whose logic turns on one
        # (label-ensure's read-then-create) can be pinned by a fixture too.
        if isinstance(answer, dict) and "__status__" in answer:
            raise WorkspaceError(
                answer.get("__detail__") or "recorded refusal",
                status=int(answer["__status__"]),
                code="FORGE_CALL_FAILED",
            )
        if isinstance(answer, dict) and "__headers__" in answer:
            if with_headers:
                return answer["__body__"], dict(answer["__headers__"])
            return answer["__body__"]
        if with_headers:
            raise AssertionError(f"the forge asked for headers the recording lacks: {method} {path}")
        return answer


def forge_cases() -> list[tuple[str, type]]:
    return sorted(((cls.name, cls) for cls in AVAILABLE), key=lambda pair: pair[0])


class ContractTest(unittest.TestCase):
    """Written as one test per property, subtesting over forges and verbs.

    The other arrangement -- a generated TestCase per forge -- reads better in
    a runner and hides which property failed behind a forge's name. What a
    reviewer needs from a failure here is the property.
    """

    def instances(self) -> list[tuple[str, Any, Path]]:
        built = []
        for name, cls in forge_cases():
            # A forge configured per host builds nothing from an empty
            # configuration -- by design, since an install that never set it up
            # must not grow a second forge -- so it ships the configuration it
            # is tested under beside its recordings, in the shape the registry
            # hands `for_config`. A forge that needs none ships none.
            config_file = fixtures_dir(cls) / "config.json"
            config = json.loads(config_file.read_text()) if config_file.is_file() else {}
            from_this = list(cls.for_config(config))
            # Per forge, not on the whole list: one forge building is no
            # evidence that another did, and a forge that built nothing would
            # drop out of every property below without a failure.
            self.assertTrue(
                from_this,
                f"{name} built no instance from "
                f"{'its config.json' if config_file.is_file() else 'an empty configuration and ships no config.json'}",
            )
            for forge in from_this:
                built.append((name, forge, fixtures_dir(cls)))
        return built

    def load(self, directory: Path, verb: str) -> dict:
        return json.loads((directory / f"{verb}.json").read_text())

    def invoke(self, forge, verb: str, fixture: dict, repeat: Any = None) -> tuple[Any, Recorded]:
        api = Recorded(fixture["responses"], repeat)
        method = getattr(forge, verb.replace("-", "_"))
        return method(api, "acme/infra", dict(fixture["payload"])), api

    # -- coverage -----------------------------------------------------------

    def test_a_forge_ships_a_fixture_for_every_verb_it_claims(self):
        # The check that keeps the rest of this file from passing vacuously: a
        # forge could claim every verb it serves and be tested on none. No
        # count here on purpose -- the number has changed with each slice of
        # the migration, and a comment carrying it goes stale the next time.
        for name, forge, directory in self.instances():
            for verb in forge.verbs:
                with self.subTest(forge=name, verb=verb):
                    self.assertTrue(
                        (directory / f"{verb}.json").is_file(),
                        f"{name} claims `{verb}` and ships no recorded response",
                    )

    def test_a_forge_claims_only_verbs_that_exist(self):
        for name, forge, _ in self.instances():
            for verb in forge.verbs:
                with self.subTest(forge=name, verb=verb):
                    self.assertIn(verb, COLLABORATION_VERBS)

    def test_a_verb_a_forge_does_not_serve_refuses_by_name(self):
        # An install that cannot do something should say so in a form the agent
        # can report and route around. A `NotImplementedError` in the process
        # holding the credential is not one.
        for name, forge, _ in self.instances():
            for verb in COLLABORATION_VERBS:
                if verb in forge.verbs:
                    continue
                with self.subTest(forge=name, verb=verb):
                    with self.assertRaises(ForgeUnsupported) as caught:
                        self.invoke(forge, verb, {"payload": {}, "responses": []})
                    self.assertEqual(caught.exception.status, 501)
                    self.assertIn(verb, str(caught.exception))

    # -- the neutral shape --------------------------------------------------

    def test_every_verb_answers_in_the_shape_its_name_promises(self):
        for name, forge, directory in self.instances():
            for verb in forge.verbs:
                concept, _, action = verb.partition("-")
                fixture = self.load(directory, verb)
                with self.subTest(forge=name, verb=verb):
                    answer, _ = self.invoke(forge, verb, fixture)
                    if action == "comment":
                        self.assertEqual(
                            set(answer["comment"]), SHAPES["comment"]
                        )
                        self.assertIn(answer["comment"]["kind"], COMMENT_KINDS)
                    elif action == "commits":
                        self.assertEqual(
                            sorted(answer), sorted(["commits", "count", "truncated"])
                        )
                        self.assertEqual(answer["count"], len(answer["commits"]))
                        for item in answer["commits"]:
                            self.assertEqual(set(item), SHAPES["commit"])
                    elif action == "acknowledge":
                        self.assertEqual(set(answer), {"acknowledged"})
                        self.assertIsInstance(answer["acknowledged"], bool)
                    elif action == "list":
                        key = f"{concept}s"
                        self.assertEqual(
                            sorted(answer), sorted([key, "count", "truncated"])
                        )
                        self.assertEqual(answer["count"], len(answer[key]))
                        self.assertIsInstance(answer["truncated"], bool)
                        for item in answer[key]:
                            self.assertEqual(set(item), SHAPES[CONCEPTS[concept]])
                    else:
                        self.assertEqual(
                            set(answer[concept]), SHAPES[CONCEPTS[concept]]
                        )

    def test_a_proposal_has_three_states_everywhere(self):
        # Closed and merged are different outcomes on every forge. Where one
        # encodes the difference outside its `state` field, the translation is
        # what hides that, and this is the assertion that it did.
        for name, forge, directory in self.instances():
            for verb in ("proposal-view", "proposal-list", "proposal-create"):
                if verb not in forge.verbs:
                    continue
                fixture = self.load(directory, verb)
                with self.subTest(forge=name, verb=verb):
                    answer, _ = self.invoke(forge, verb, fixture)
                    items = answer.get("proposals") or [answer["proposal"]]
                    for item in items:
                        self.assertIn(item["state"], PROPOSAL_STATES)

    def test_only_a_merged_proposal_names_its_merge_commit(self):
        # GitHub answers `merge_commit_sha` on an open pull request too, with a
        # test merge nobody can revert; a caller that read it would act on a
        # commit that is on no branch. The listings carry a merged proposal
        # on every forge, so each one is checked in both directions.
        for name, forge, directory in self.instances():
            if "proposal-list" not in forge.verbs:
                continue
            fixture = self.load(directory, "proposal-list")
            with self.subTest(forge=name):
                answer, _ = self.invoke(forge, "proposal-list", fixture)
                states = {item["state"] for item in answer["proposals"]}
                self.assertIn("merged", states)
                for item in answer["proposals"]:
                    if item["state"] != "merged":
                        self.assertIsNone(item["mergeCommit"])
                    elif item["mergeCommit"] is None and name in FORGES_THAT_MAY_OMIT_THE_MERGE_COMMIT:
                        continue
                    else:
                        pattern = MERGE_COMMIT_PATTERN.get(name, r"^[0-9a-f]{40}$")
                        self.assertRegex(item["mergeCommit"], pattern)

    def test_an_unmerged_proposal_view_names_no_merge_commit(self):
        # The recorded open pull request carries GitHub's test-merge sha; the
        # Bitbucket recordings view a declined one.
        for name, forge, directory in self.instances():
            if "proposal-view" not in forge.verbs:
                continue
            fixture = self.load(directory, "proposal-view")
            with self.subTest(forge=name):
                answer, _ = self.invoke(forge, "proposal-view", fixture)
                self.assertNotEqual(answer["proposal"]["state"], "merged")
                self.assertIsNone(answer["proposal"]["mergeCommit"])

    def test_a_listing_declares_itself_truncated_against_the_limit(self):
        for name, forge, directory in self.instances():
            for verb in ("proposal-list", "issue-list"):
                if verb not in forge.verbs:
                    continue
                fixture = self.load(directory, verb)
                key = f"{verb.partition('-')[0]}s"
                with self.subTest(forge=name, verb=verb):
                    payload = dict(fixture["payload"], limit=1)
                    answer, _ = self.invoke(
                        forge, verb, {**fixture, "payload": payload}
                    )
                    self.assertTrue(answer["truncated"])
                    self.assertGreaterEqual(len(answer[key]), 1)

    def test_reading_comments_returns_them_in_the_comment_shape(self):
        for name, forge, directory in self.instances():
            for verb in ("proposal-view", "issue-view"):
                if verb not in forge.verbs:
                    continue
                fixture = self.load(directory, verb)
                if not fixture["payload"].get("comments"):
                    continue
                with self.subTest(forge=name, verb=verb):
                    answer, _ = self.invoke(forge, verb, fixture)
                    self.assertTrue(answer["comments"])
                    for item in answer["comments"]:
                        self.assertEqual(set(item), SHAPES["comment"])
                        self.assertIn(item["kind"], COMMENT_KINDS)
                    if verb == "proposal-view":
                        # A proposal's discussion spans every kind a forge
                        # has; the recording carries all three so a forge that
                        # read only the conversation would be caught here.
                        self.assertGreaterEqual(len({c["kind"] for c in answer["comments"]}), 2)
                        created = [c["created"] for c in answer["comments"]]
                        self.assertEqual(created, sorted(created))

    def test_a_read_conversation_declares_itself_truncated(self):
        """The one sub-listing, held to the same promise as the listings.

        A conversation read short is worse than a listing read short. The
        caller that reads one is working out which requests it already
        answered, by looking for its own markers in the list it got back: a
        marker past the ceiling is a request that reads as unanswered, and
        answering it again writes another comment that lands past the ceiling
        too. `forge.BrokerProvider.list_comments` refuses on this flag, and it
        can only refuse if every forge sets it.
        """
        for name, forge, directory in self.instances():
            for verb in ("proposal-view", "issue-view"):
                if verb not in forge.verbs:
                    continue
                fixture = self.load(directory, verb)
                if not fixture["payload"].get("comments"):
                    continue
                with self.subTest(forge=name, verb=verb):
                    full, _ = self.invoke(forge, verb, fixture)
                    self.assertEqual(full["commentCount"], len(full["comments"]))
                    self.assertIsInstance(full["commentsTruncated"], bool)

                    payload = dict(fixture["payload"], limit=1)
                    short, _ = self.invoke(forge, verb, {**fixture, "payload": payload})
                    self.assertTrue(short["commentsTruncated"])
                    self.assertGreaterEqual(len(short["comments"]), 1)

    def test_any_one_page_of_a_conversation_filling_truncates_it(self):
        """Each page in turn, because one forge's conversation is several.

        The test above cannot see which page the flag came from: at `limit=1`
        every recorded page fills, so a forge that judged only the first of
        them passes. GitHub splits a proposal's conversation across three
        endpoints and a reviewer picks one of them blind, so a flag taken from
        one page is a conversation that reads as complete while an arbitrary
        number of requests sit past the ceiling -- the caller then answers the
        same request on every tick forever.

        So: for each recorded page, replay the verb with `limit` set to that
        page's length and every *other* page trimmed below it. Only the chosen
        page fills, and the flag has to come from it. A forge that dropped any
        page from the judgement fails on that page's turn, and one that judged
        a page after filtering its rows -- a bodiless review is not an
        utterance, but it is still a row the forge sent -- fails on the page
        that holds one.

        A forge may read on past a full page whose rows were not utterances --
        GitLab's bookkeeping notes fill most of a long merge request's pages.
        One that does is answered with the filled page again, the forge holding
        more of the same, and the flag still has to be set.
        """
        for name, forge, directory in self.instances():
            for verb in ("proposal-view", "issue-view"):
                if verb not in forge.verbs:
                    continue
                fixture = self.load(directory, verb)
                if not fixture["payload"].get("comments"):
                    continue
                pages = [
                    index
                    for index, answer in enumerate(fixture["responses"])
                    if isinstance(answer, list) and answer
                ]
                for filled in pages:
                    limit = len(fixture["responses"][filled])
                    responses = [
                        answer[: limit - 1]
                        if isinstance(answer, list) and index != filled
                        else answer
                        for index, answer in enumerate(fixture["responses"])
                    ]
                    with self.subTest(forge=name, verb=verb, page=filled):
                        answer, _ = self.invoke(
                            forge,
                            verb,
                            {
                                "payload": dict(fixture["payload"], limit=limit),
                                "responses": responses,
                            },
                            repeat=fixture["responses"][filled],
                        )
                        self.assertTrue(answer["commentsTruncated"])

    # -- what the forge asked for -------------------------------------------

    def test_a_forge_composes_a_request_and_not_a_url(self):
        # The transport owns the host. A forge that returned an absolute URL
        # would be choosing where the credential is presented, which is the one
        # decision the host allowlist exists to keep away from it.
        #
        # `assertIn("acme/infra", path)` is the fixtures' repository, and it is
        # why the route a filtered `issue-list` takes is not covered here: with
        # a `query` or an `excludeLabels` GitHub's module leaves the listing
        # endpoint for `search/issues`, which carries the repository as a `q`
        # qualifier rather than in the path. The fixtures hold the unfiltered
        # request, and a contract shared by every forge cannot prescribe one
        # forge's search grammar. That route is pinned per forge instead --
        # `test_vcs_broker.py`'s `test_issue_list_with_a_query_goes_through_search`
        # and `test_issue_list_excludes_labels_at_the_forge_not_on_the_page`.
        for name, forge, directory in self.instances():
            for verb in forge.verbs:
                fixture = self.load(directory, verb)
                with self.subTest(forge=name, verb=verb):
                    _, api = self.invoke(forge, verb, fixture)
                    self.assertTrue(api.calls)
                    for method, path, params, body, _raw in api.calls:
                        self.assertIn(method, {"GET", "POST", "PATCH", "PUT", "DELETE"})
                        self.assertNotIn("://", path)
                        self.assertFalse(path.startswith("/"))
                        # The repository, in the form the forge's API keys
                        # it by: GitLab's takes the whole path as one
                        # URL-encoded segment, and Bitbucket Data Center's
                        # puts `repos` between the project and the slug.
                        self.assertTrue(
                            any(spelling in path for spelling in REPOSITORY_IN_PATH),
                            f"{path} does not name the repository",
                        )
                        self.assertIsInstance(params, (dict, type(None)))
                        self.assertIsInstance(body, (dict, type(None)))

    def test_a_write_verb_sends_its_prose_in_a_body(self):
        # Not in a path and not in a query. What a caller wrote must not end up
        # in an argv, in `ps`, or in a `CalledProcessError` some layer logs.
        #
        # Every free-text field, not just `body`. Reading only `body` made this
        # vacuous for most of the write verbs -- `issue-update` carries a title,
        # `label-ensure` a description, and neither was checked -- and a
        # fixture that happens to omit the one field the test reads is exactly
        # how a contract stops holding without anyone noticing. The verbs that
        # carry no prose at all are named below rather than left to be inferred
        # from a fixture.
        for name, forge, directory in self.instances():
            for verb in forge.verbs:
                if not verb.endswith(("-create", "-comment", "-update", "-close", "-ensure")):
                    continue
                fixture = self.load(directory, verb)
                prose = [
                    value
                    for field in PROSE_FIELDS
                    for value in [fixture["payload"].get(field)]
                    if isinstance(value, str) and value.strip()
                ]
                with self.subTest(forge=name, verb=verb):
                    if verb in PROSELESS_WRITES:
                        self.assertEqual(
                            prose, [], f"{verb} is listed as carrying no prose"
                        )
                    else:
                        self.assertTrue(
                            prose,
                            f"{verb}'s fixture carries no free text, so this "
                            "verb is not covered by the contract at all",
                        )
                    _, api = self.invoke(forge, verb, fixture)
                    writes = [c for c in api.calls if c[0] in {"POST", "PATCH", "PUT"}]
                    self.assertTrue(writes, "no write was made")
                    for text in prose or [None]:
                        # The call that carried it is not always the first
                        # write: an update applies its labels before it patches
                        # the text, and a create-or-update may precede both with
                        # a read. So take the write the text is actually in, and
                        # fall back to the first only for a verb with no prose.
                        carrying = [
                            c
                            for c in writes
                            if text and text in strings_in(c[3] or {})
                        ]
                        method, path, params, body, _raw = (carrying or writes)[0]
                        self.assertIn(method, {"POST", "PATCH", "PUT"})
                        self.assertIsInstance(body, dict)
                        if text:
                            self.assertIn(text, strings_in(body))
                            self.assertNotIn(text, path)
                            self.assertNotIn(
                                text, [str(value) for value in (params or {}).values()]
                            )

    def test_the_shared_validators_reject_the_same_inputs_for_every_forge(self):
        # Validation is a property of the caller's request, not of a forge's
        # API, so a forge that reimplemented it looser would be the one an
        # attacker picks. These are refused before any call is made.
        bad = {
            "proposal-view": {"number": "3"},
            "issue-view": {"number": 0},
            "proposal-comment": {"number": 1, "body": "   "},
            "issue-comment": {"number": True, "body": "hi"},
            "proposal-create": {"title": "t", "source": "--upload-pack=x", "target": "main"},
            "issue-create": {"title": "", "body": "b"},
            "issue-list": {"labels": "bug"},
            "proposal-list": [{"state": "merged"}, {"page": 0}],
            "proposal-update": {"number": 4321, "labelsAdd": ["ok", ""]},
            "proposal-close": {"number": -1},
            "proposal-commits": [{"number": "x"}, {"number": 1, "page": "2"}],
            # Two, because this verb carries two identifiers and a forge that
            # checked only the one it happens to use would refuse a different
            # set of requests from its neighbours.
            "proposal-acknowledge": [
                {"number": 0, "comment": {"id": 9, "kind": "issue"}},
                {"number": 1, "comment": {"id": "9", "kind": "issue"}},
            ],
            "issue-update": {"number": 1, "title": "   "},
            "issue-close": {"number": 1, "reason": "wontfix"},
            "label-ensure": {"name": ""},
        }
        for name, forge, _ in self.instances():
            for verb, payloads in bad.items():
                if verb not in forge.verbs:
                    continue
                if isinstance(payloads, dict):
                    payloads = [payloads]
                for payload in payloads:
                    with self.subTest(forge=name, verb=verb, payload=payload):
                        api = Recorded([])
                        method = getattr(forge, verb.replace("-", "_"))
                        with self.assertRaises(WorkspaceError):
                            method(api, "acme/infra", payload)
                        self.assertEqual(api.calls, [])

    # -- the sweep's readings -----------------------------------------------

    def test_no_forge_lists_a_reading_as_a_verb(self):
        # The sweep reads these through the forge directly; an agent never
        # asks for one, so none is routed or advertised.
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                self.assertFalse(set(READING_VERBS) & set(forge.verbs))
                self.assertFalse(set(READING_VERBS) & set(COLLABORATION_VERBS))

    def test_a_forge_that_serves_no_reading_refuses_it_by_name(self):
        for verb in READING_VERBS:
            with self.subTest(verb=verb):
                with self.assertRaises(ForgeUnsupported) as caught:
                    getattr(Forge(), verb.replace("-", "_"))(Recorded([]), "acme/infra", {})
                self.assertEqual(caught.exception.status, 501)
                self.assertIn(verb, str(caught.exception))

    def test_a_forge_that_does_not_read_a_proposals_states_refuses_and_gives_no_default(self):
        from providers.base import PROPOSAL_STATE_UNREAD_CODE, StubForge

        stub = StubForge("gitlab", ("gitlab.com",), "merge request", ["no token"])
        forges = [("the base class", Forge()), ("a stub", stub)]
        forges += [(name, forge) for name, forge, _directory in self.instances()]
        # A pair of the list names an adapter of the image and one of the two
        # reads, so no other pair drops out of the loop below.
        for name, read in PROPOSAL_STATE_READS_BUILT:
            self.assertIn(name, {cls.name for cls in AVAILABLE})
            self.assertIn(read, PROPOSAL_STATE_READS)
        for read in PROPOSAL_STATE_READS:
            for name, forge in forges:
                if (name, read) in PROPOSAL_STATE_READS_BUILT:
                    continue
                with self.subTest(read=read, forge=name):
                    api = Recorded([])
                    with self.assertRaises(ProposalStateUnread) as caught:
                        getattr(forge, read)(api, "acme/infra", {"branch": "feature/x", "number": 7})
                    # Not the class that a caller reads as "this forge has
                    # nowhere to ask": a state that is not read is a refusal.
                    self.assertNotIsInstance(caught.exception, ForgeUnsupported)
                    self.assertEqual(403, caught.exception.status)
                    self.assertEqual(PROPOSAL_STATE_UNREAD_CODE, caught.exception.fields["code"])
                    self.assertIn(forge.name, str(caught.exception))
                    # The refusal comes with no call to the forge.
                    self.assertEqual([], api.calls)

    def test_the_reads_of_a_proposals_states_are_no_verbs(self):
        from providers.base import BROKER_VERBS, LIBRARY_VERBS

        for read in PROPOSAL_STATE_READS:
            verb = read.replace("_", "-")
            with self.subTest(read=read):
                for verbs in (READING_VERBS, COLLABORATION_VERBS, ISSUE_VERBS, BROKER_VERBS, LIBRARY_VERBS):
                    self.assertNotIn(verb, verbs)
                for name, forge, _directory in self.instances():
                    self.assertNotIn(verb, forge.verbs, name)
                    self.assertNotIn(verb, forge.capabilities("acme/infra")["verbs"], name)

    def test_proposal_list_by_author_returns_state_author_and_total(self):
        for name, forge, directory in self.instances():
            fixture = self.load(directory, "proposal-list-by-author")
            with self.subTest(forge=name):
                answer, api = self.invoke(forge, "proposal-list-by-author", fixture)
                self.assertEqual(set(answer), {"proposals", "count", "truncated", "total"})
                self.assertEqual(answer["count"], len(answer["proposals"]))
                self.assertIsInstance(answer["truncated"], bool)
                if name in FORGES_WITHOUT_A_COUNT:
                    # The forge pages by position and counts no query.
                    self.assertIsNone(answer["total"])
                else:
                    self.assertEqual(RECORDED_TOTAL, answer["total"])
                self.assertTrue(answer["proposals"])
                for item in answer["proposals"]:
                    self.assertEqual(set(item), AUTHORED_SHAPE)
                    self.assertIn(item["state"], PROPOSAL_STATES)
                    self.assertIsInstance(item["authorBot"], bool)
                    self.assertTrue(item["author"])
                # Each recording holds one proposal in each state, so a forge
                # that told merged from closed wrongly fails here.
                self.assertEqual(PROPOSAL_STATES, {item["state"] for item in answer["proposals"]})
                # Filtered at the forge, on the author the payload names; a
                # forge whose filter cannot find the author filters its one
                # read itself.
                self.assertEqual(1, len(api.calls))
                method, _path, params, _body, _raw = api.calls[0]
                self.assertEqual("GET", method)
                if name in FORGES_THAT_FILTER_THE_AUTHOR_HERE:
                    continue
                wanted = {str(fixture["payload"]["author"]), str(fixture["payload"].get("authorId"))}
                self.assertTrue(
                    any(token in str(value) for value in params.values() for token in wanted),
                    f"{params} does not filter on the author",
                )

    def test_an_author_that_could_widen_the_query_is_refused(self):
        # GitHub's search reads `author:` from inside a query string, where a
        # space or a second qualifier would ask about another repository.
        for name, forge, _ in self.instances():
            for verb in ("proposal-list-by-author", "proposal-tally"):
                for author in ("a repo:other/x", "a:b", "", None, 7):
                    with self.subTest(forge=name, verb=verb, author=author):
                        api = Recorded([])
                        with self.assertRaises(WorkspaceError):
                            getattr(forge, verb.replace("-", "_"))(
                                api, "acme/infra", {"author": author, "authorId": 7}
                            )
                        self.assertEqual(api.calls, [])

    def test_an_incomplete_github_search_is_never_a_whole_listing_or_a_count(self):
        # GitHub sets `incomplete_results` when the search timed out, and then
        # its items and its count may both be short.
        for name, forge, directory in self.instances():
            if name != "github":
                continue
            listing = self.load(directory, "proposal-list-by-author")
            listing["responses"][0]["incomplete_results"] = True
            with self.subTest(forge=name, verb="proposal-list-by-author"):
                answer, _ = self.invoke(forge, "proposal-list-by-author", listing)
                self.assertTrue(answer["truncated"])
                self.assertIs(True, answer["incomplete"])
            tally = self.load(directory, "proposal-tally")
            for response in tally["responses"]:
                response["incomplete_results"] = True
            with self.subTest(forge=name, verb="proposal-tally"):
                with self.assertRaises(WorkspaceError) as caught:
                    self.invoke(forge, "proposal-tally", tally)
                self.assertEqual("FORGE_CALL_FAILED", caught.exception.fields.get("code"))

    def test_proposal_tally_counts_by_state(self):
        for name, forge, directory in self.instances():
            fixture = self.load(directory, "proposal-tally")
            with self.subTest(forge=name):
                answer, _ = self.invoke(forge, "proposal-tally", fixture)
                if name == "gitea":
                    # Gitea's `state` is open or closed and merged is a flag on
                    # the item, so no header total splits the closed ones.
                    self.assertEqual(
                        {"open": RECORDED_TALLY["open"], "merged": None, "closed": None}, answer
                    )
                elif name in ("github", "gitlab"):
                    # The states are separate requests; these two also answer
                    # the one count of every state, which the sweep sums the
                    # states to, and derive `open` from it.
                    self.assertEqual({**RECORDED_TALLY, "total": RECORDED_TOTAL}, answer)
                else:
                    self.assertEqual(RECORDED_TALLY, answer)

    def test_proposal_reviews_keep_bodiless_approvals(self):
        for name, forge, directory in self.instances():
            fixture = self.load(directory, "proposal-reviews")
            with self.subTest(forge=name):
                answer, _ = self.invoke(forge, "proposal-reviews", fixture)
                self.assertEqual(set(answer), {"reviews", "count", "truncated"})
                self.assertEqual(answer["count"], len(answer["reviews"]))
                self.assertIsInstance(answer["truncated"], bool)
                for review in answer["reviews"]:
                    self.assertEqual(set(review), REVIEW_SHAPE)
                    self.assertIn(review["state"], REVIEW_STATES)
                    self.assertIsInstance(review["bot"], bool)
                approved = {r["id"] for r in answer["reviews"] if r["state"] == "approved"}
                self.assertTrue(approved, "no approval survived")
                rows = fixture["responses"][0]
                if isinstance(rows, list):
                    bodiless = {
                        row["id"]
                        for row in rows
                        if row.get("state") == "APPROVED"
                        and not row.get("dismissed")
                        and not (row.get("body") or "").strip()
                    }
                    self.assertTrue(bodiless, "the recording holds no bodiless approval")
                    self.assertLessEqual(bodiless, approved)

    def test_proposal_closer_names_the_closer(self):
        for name, forge, directory in self.instances():
            fixture = self.load(directory, "proposal-closer")
            with self.subTest(forge=name):
                answer, _ = self.invoke(forge, "proposal-closer", fixture)
                self.assertEqual(RECORDED_CLOSER, answer)

    def test_commit_translation_carries_email_and_bot(self):
        for name, forge, directory in self.instances():
            fixture = self.load(directory, "proposal-commits")
            with self.subTest(forge=name):
                answer, _ = self.invoke(forge, "proposal-commits", fixture)
                for item in answer["commits"]:
                    self.assertEqual(set(item), SHAPES["commit"])
                    self.assertIsInstance(item["email"], str)
                    self.assertIsInstance(item["bot"], bool)
                # The install's own commit is linked to no account: its author
                # is the git name, and only the email says whose it is.
                own = [c for c in answer["commits"] if c["email"] == INSTALL_COMMIT_EMAIL]
                self.assertEqual(1, len(own), "the recording holds no unlinked install commit")
                self.assertEqual(INSTALL_COMMIT_NAME, own[0]["author"])
                self.assertFalse(own[0]["bot"])
                if name == "github":
                    linked = [c for c in answer["commits"] if c["email"] != INSTALL_COMMIT_EMAIL]
                    self.assertTrue(linked and all(c["bot"] for c in linked))

    def _github(self):
        (found,) = [(forge, directory) for name, forge, directory in self.instances() if name == "github"]
        return found

    def _github_answer_with(self, verb: str, changed: dict) -> dict:
        """The answer of `verb` from its recording, with `changed` put over the first recorded
        object that has a `title` or a `body` (the pull request, the issue or the comment)."""
        forge, directory = self._github()
        fixture = self.load(directory, verb)
        (node,) = [r for r in fixture["responses"] if isinstance(r, dict) and ("title" in r or "body" in r)][:1]
        node.update(changed)
        answer, _ = self.invoke(forge, verb, fixture)
        return answer

    def test_a_github_title_or_number_of_another_type_reads_as_an_absent_one_and_such_a_body_as_none(self):
        """A forge answer is another party's text. A `title` that is not a text is `""`, and a
        `number` that is not an integer is `None`: what an absent field gives. A `body` that is
        not a text is `None`, which is not the empty text: an empty body is one that a caller
        can write over, and `None` is a body that did not arrive. A nested value stops at the
        translation and does not go on to a caller that prints it."""
        deep = [[[["nested"]]]]
        for value in (deep, {"a": {"b": "c"}}, 7, 1.5, True, False, [], {}, 0):
            with self.subTest(text=value):
                changed = {"title": value, "body": value}
                proposal = self._github_answer_with("proposal-view", changed)["proposal"]
                self.assertEqual(("", None), (proposal["title"], proposal["body"]))
                issue = self._github_answer_with("issue-view", changed)["issue"]
                self.assertEqual(("", None), (issue["title"], issue["body"]))
                self.assertIsNone(self._github_answer_with("issue-comment", {"body": value})["comment"]["body"])
        for value in ("7", deep, {"n": 7}, 7.0, True, False, None):
            with self.subTest(number=value):
                changed = {"number": value}
                self.assertIsNone(self._github_answer_with("proposal-view", changed)["proposal"]["number"])
                self.assertIsNone(self._github_answer_with("issue-view", changed)["issue"]["number"])

    def test_a_github_body_that_is_null_is_an_empty_body(self):
        """GitHub sends `null` for a body with no text. That is a real empty body, as before."""
        changed = {"title": None, "body": None}
        proposal = self._github_answer_with("proposal-view", changed)["proposal"]
        self.assertEqual(("", ""), (proposal["title"], proposal["body"]))
        issue = self._github_answer_with("issue-view", changed)["issue"]
        self.assertEqual(("", ""), (issue["title"], issue["body"]))
        self.assertEqual("", self._github_answer_with("issue-comment", {"body": None})["comment"]["body"])

    def test_a_github_search_hit_with_a_number_of_another_type_has_no_number(self):
        forge, directory = self._github()
        for value in ("7", [[7]], {"n": 7}, 7.0, True, False, None):
            with self.subTest(number=value):
                fixture = self.load(directory, "proposal-list-by-author")
                (found,) = [r for r in fixture["responses"] if isinstance(r, dict) and "items" in r][:1]
                found["items"][0]["number"] = value
                answer, _ = self.invoke(forge, "proposal-list-by-author", fixture)
                self.assertIsNone(answer["proposals"][0]["number"])

    def test_the_title_body_and_number_that_github_sends_pass_as_they_are(self):
        """The control for the two tests above, on the same recordings."""
        changed = {"number": 12, "title": "Scale web", "body": "Two replicas."}
        proposal = self._github_answer_with("proposal-view", changed)["proposal"]
        self.assertEqual((12, "Scale web", "Two replicas."), (proposal["number"], proposal["title"], proposal["body"]))
        issue = self._github_answer_with("issue-view", changed)["issue"]
        self.assertEqual((12, "Scale web", "Two replicas."), (issue["number"], issue["title"], issue["body"]))
        self.assertEqual("Two replicas.", self._github_answer_with("issue-comment", {"body": "Two replicas."})["comment"]["body"])
        self.assertEqual(0, self._github_answer_with("issue-view", {"number": 0})["issue"]["number"])
        forge, directory = self._github()
        fixture = self.load(directory, "proposal-list-by-author")
        (found,) = [r for r in fixture["responses"] if isinstance(r, dict) and "items" in r][:1]
        recorded = found["items"][0]["number"]
        self.assertIsInstance(recorded, int)
        answer, _ = self.invoke(forge, "proposal-list-by-author", fixture)
        self.assertEqual(recorded, answer["proposals"][0]["number"])

    def test_github_proposal_commits_makes_one_call_at_the_callers_page_size(self):
        # Every caller page is one call at the caller's own size, the default
        # size included: no full-page read behind it, no re-read of page 1.
        for name, forge, directory in self.instances():
            if name != "github":
                continue
            row = self.load(directory, "proposal-commits")["responses"][0][0]
            cap = forge.COMMIT_CAP
            rows = [dict(row, sha=f"{index:040x}") for index in range(cap)]

            class Pager:
                def __init__(self):
                    self.calls = []

                def __call__(self, method, path, params=None, **kwargs):
                    self.calls.append(dict(params or {}))
                    size, number = params["per_page"], int(params.get("page", 1))
                    return rows[(number - 1) * size : number * size]

            for limit, page in ((MAX_PAGE_SIZE, 1), (MAX_PAGE_SIZE, 3), (30, 1), (30, 4), (30, 9), (60, 4)):
                with self.subTest(limit=limit, page=page):
                    api = Pager()
                    answer = forge.proposal_commits(api, "acme/infra", {"number": 4321, "limit": limit, "page": page})
                    expected = {"per_page": limit} if page == 1 else {"per_page": limit, "page": page}
                    self.assertEqual([expected], api.calls)
                    self.assertEqual(rows[(page - 1) * limit]["sha"], answer["commits"][0]["sha"])
                    # The page that straddles the cap holds what GitHub serves up to it,
                    # and says `truncated` though it is short: (100, 3) and (30, 9).
                    self.assertEqual(min(limit, cap - (page - 1) * limit), answer["count"])
                    self.assertTrue(answer["truncated"], "a full page, or the page that reaches the cap")

    def test_github_proposal_commits_pages_to_the_cap_and_reports_truncated(self):
        for name, forge, directory in self.instances():
            if name != "github":
                continue
            row = self.load(directory, "proposal-commits")["responses"][0][0]
            cap = forge.COMMIT_CAP
            rows = [dict(row, sha=f"{index:040x}") for index in range(cap)]
            pages = [rows[start : start + MAX_PAGE_SIZE] for start in range(0, cap, MAX_PAGE_SIZE)]
            limit = 50
            with self.subTest(case="the page that reaches the cap"):
                # GitHub serves exactly up to the cap: a page whose window
                # straddles it comes back that long and says `truncated`.
                answer, api = self.invoke(
                    forge,
                    "proposal-commits",
                    {"payload": {"number": 4321, "limit": limit, "page": cap // limit}, "responses": [rows[cap - limit :]]},
                )
                self.assertEqual(limit, answer["count"])
                self.assertEqual(rows[-1]["sha"], answer["commits"][-1]["sha"])
                self.assertTrue(answer["truncated"])
                self.assertEqual(1, len(api.calls))
                self.assertEqual([(limit, cap // limit)], [(params["per_page"], params["page"]) for _, _, params, _, _ in api.calls])
            with self.subTest(case="a short page under the cap is the end of the branch"):
                answer, _ = self.invoke(
                    forge,
                    "proposal-commits",
                    {"payload": {"number": 4321, "limit": limit, "page": 2}, "responses": [rows[limit : limit + 7]]},
                )
                self.assertEqual(7, answer["count"])
                self.assertFalse(answer["truncated"])
            with self.subTest(case="a page past the cap ends a walk"):
                answer, _ = self.invoke(
                    forge,
                    "proposal-commits",
                    {"payload": {"number": 4321, "limit": limit, "page": cap // limit + 1}, "responses": pages},
                )
                self.assertEqual([], answer["commits"])
                self.assertFalse(answer["truncated"])
            with self.subTest(case="a short last page under the cap"):
                answer, _ = self.invoke(
                    forge,
                    "proposal-commits",
                    {"payload": {"number": 4321, "limit": limit, "page": 2}, "responses": [rows[limit:70]]},
                )
                self.assertEqual(
                    [r["sha"] for r in rows[limit:70]], [c["sha"] for c in answer["commits"]]
                )
                self.assertFalse(answer["truncated"])
            with self.subTest(case="a full page with more behind it"):
                answer, _ = self.invoke(
                    forge,
                    "proposal-commits",
                    {"payload": {"number": 4321, "limit": limit}, "responses": [rows[:limit]]},
                )
                self.assertEqual(limit, answer["count"])
                self.assertTrue(answer["truncated"])

    # -- the prohibition ----------------------------------------------------

    # -- the batch listing ----------------------------------------------------

    def batch_shapes(self, forge) -> list[str]:
        """The shapes a forge answers: every one, less the issue shapes where it has no issue tracker."""
        tracker = bool(set(ISSUE_VERBS) & set(forge.verbs))
        return [
            shape
            for shape in BATCH_SHAPES
            if (tracker or shape not in BATCH_ISSUE_SHAPES)
            # A shape only a combined request answers, on a forge that has one for it.
            and (shape not in BATCH_COMBINED_SHAPES or forge.batch_sizes.get(shape))
        ]

    def batch(self, forge, recorded: dict, **changed: Any) -> tuple[dict, list]:
        """One repository's answer to a recorded batch query, and the requests it took.

        Through the combined request where the forge declares a size for the
        shape, and through the per-repository call everywhere else, which is
        how the broker chooses.
        """
        query = {**recorded["query"], **changed}
        if forge.batch_sizes.get(query["shape"]):
            sent: list = []

            def graphql(document, variables):
                sent.append((document, variables))
                return recorded["responses"][len(sent) - 1]

            return forge.batch_list(graphql, ["acme/infra"], query)["acme/infra"], sent
        api = Recorded(recorded["responses"])
        return forge.batch_rows(api, "acme/infra", query), api.calls

    def test_a_forge_ships_a_recording_for_every_batch_shape_it_answers(self):
        for name, forge, directory in self.instances():
            recorded = self.load(directory, BATCH_VERB)
            with self.subTest(forge=name):
                self.assertEqual(set(self.batch_shapes(forge)), set(recorded))

    def test_no_forge_lists_the_batch_listing_as_a_verb(self):
        # It is the broker's: it names several repositories, and no forge verb does.
        self.assertNotIn(BATCH_VERB, COLLABORATION_VERBS)
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                self.assertNotIn(BATCH_VERB, forge.verbs)

    def test_a_batch_listing_answers_rows_and_whether_they_are_all_in_one_request(self):
        for name, forge, directory in self.instances():
            recorded = self.load(directory, BATCH_VERB)
            for shape in self.batch_shapes(forge):
                if shape == BATCH_HEAD_REVISION:
                    continue
                key = BATCH_ROWS_KEY[shape]
                with self.subTest(forge=name, shape=shape):
                    answer, requests = self.batch(forge, recorded[shape])
                    self.assertEqual({key, "complete"}, set(answer))
                    # One request, whichever path: a call per repository, or the combined one.
                    self.assertEqual(1, len(requests))
                    rows = answer[key]
                    self.assertTrue(rows, "the recording holds no row, so the shape is not exercised")
                    for row in rows:
                        self.assertTrue(set(BATCH_ROW_FIELDS[key]) <= set(row), row)
                        self.assertIsInstance(row["number"], int)
                        self.assertIsInstance(row["labels"], list)
                        self.assertTrue(row["updated"])
                    self.assertEqual(rows, newest_update_first(rows), "not most recently updated first")
                    # Fewer rows than asked is the whole answer; exactly as many may not be.
                    self.assertLess(len(rows), recorded[shape]["query"]["rows"])
                    self.assertIs(True, answer["complete"])
                    full, _ = self.batch(forge, recorded[shape], rows=len(rows))
                    self.assertIs(False, full["complete"])
                    self.assertEqual(len(rows), len(full[key]))

    def test_a_batch_listing_of_open_proposals_holds_open_ones_with_their_author(self):
        for name, forge, directory in self.instances():
            recorded = self.load(directory, BATCH_VERB)["proposals-open"]
            with self.subTest(forge=name):
                answer, _ = self.batch(forge, recorded)
                for row in answer["proposals"]:
                    # The broker keeps the install's own by this field.
                    self.assertTrue(row["author"])
                    self.assertIn("sourceRepo", row)
                    self.assertTrue(row["source"])
                    self.assertIn(row.get("state", "open"), {"open"})

    def test_the_head_revision_is_one_commit_id_from_one_request(self):
        for name, forge, directory in self.instances():
            recorded = self.load(directory, BATCH_VERB)[BATCH_HEAD_REVISION]
            with self.subTest(forge=name):
                answer, requests = self.batch(forge, recorded)
                self.assertEqual({"revision"}, set(answer))
                self.assertRegex(answer["revision"], SHA_RE.pattern)
                self.assertEqual(1, len(requests))

    def test_a_per_repository_batch_call_asks_the_forge_for_the_filter_and_the_order(self):
        # What each forge is asked, for the forges with no combined request:
        # the route and the parameters that carry the filter, the order and
        # the row count. A filter applied only here would answer a page of
        # the wrong rows.
        since, label = "2026-01-01T00:00:00Z", None
        asked = {
            "github": {
                "issues-updated": ("repos/acme/infra/issues", {"state": "all", "since": since, "sort": "updated", "direction": "desc", "per_page": 5}),
                "issues-labelled": ("repos/acme/infra/issues", {"state": "open", "labels": label, "sort": "updated", "direction": "desc", "per_page": 5}),
                "proposals-open": ("repos/acme/infra/pulls", {"state": "open", "sort": "updated", "direction": "desc", "per_page": 5}),
                "head-revision": ("repos/acme/infra/commits", {"per_page": 1}),
            },
            "gitea": {
                "issues-updated": ("repos/acme/infra/issues", {"type": "issues", "state": "all", "since": since, "limit": 5}),
                "issues-labelled": ("repos/acme/infra/issues", {"type": "issues", "state": "open", "labels": label, "limit": 5}),
                "proposals-open": ("repos/acme/infra/pulls", {"state": "open", "sort": "recentupdate", "limit": 5}),
                "head-revision": ("repos/acme/infra/commits", {"limit": 1}),
            },
            "bitbucket": {
                "proposals-open": ("repositories/acme/infra/pullrequests", {"state": ["OPEN"], "sort": "-updated_on", "pagelen": 5}),
                # The main branch's head: the commit listing is of every branch.
                "head-revision": ("repositories/acme/infra/commit/HEAD", None),
            },
            "bitbucket-datacenter": {
                "proposals-open": ("rest/api/latest/projects/acme/repos/infra/pull-requests", {"state": "OPEN", "order": "NEWEST", "limit": 5}),
                "head-revision": ("rest/api/latest/projects/acme/repos/infra/commits", {"limit": 1}),
            },
            "azure-devops": {
                "proposals-open": ("acme/infra/_apis/git/repositories/infra/pullrequests", {"api-version": "7.1", "searchCriteria.status": "active", "$top": 5}),
                "head-revision": ("acme/infra/_apis/git/repositories/infra/commits", {"api-version": "7.1", "$top": 1}),
            },
        }
        checked = set()
        for name, forge, directory in self.instances():
            recorded = self.load(directory, BATCH_VERB)
            for shape in self.batch_shapes(forge):
                if forge.batch_sizes.get(shape):
                    continue
                with self.subTest(forge=name, shape=shape):
                    _, requests = self.batch(forge, recorded[shape])
                    method, path, params, body, _raw = requests[0]
                    route, wanted = asked[name][shape]
                    if wanted is not None:
                        wanted = {key: recorded[shape]["query"]["label"] if key == "labels" else value for key, value in wanted.items()}
                    self.assertEqual(("GET", route, wanted, None), (method, path, params, body))
                    checked.add(name)
        # Every forge without a combined request is in the table above.
        self.assertEqual(set(asked), checked)

    def test_the_head_revision_of_an_empty_repository_is_no_revision(self):
        # github.com and gitea.com answer the commit listing of an empty
        # repository with 409 and these words, read on public repositories.
        empty = "Git Repository is empty."
        checked = set()
        for name, forge, _ in self.instances():
            if name not in {"github", "gitea"}:
                continue
            overrides = type(forge).error_overrides
            for said, status in ((empty, 409), ("the branch moved", 409), (empty, 404)):
                with self.subTest(forge=name, said=said, status=status):
                    calls = []

                    def api(*call, **named):
                        calls.append(call)
                        raise forge_error(status, said, overrides, message=json.dumps({"message": said}))

                    query = {"shape": BATCH_HEAD_REVISION}
                    if (said, status) == (empty, 409):
                        self.assertEqual({"revision": ""}, forge.batch_rows(api, "acme/infra", query))
                    else:
                        # Any other refusal is still the forge's refusal.
                        with self.assertRaises(WorkspaceError) as caught:
                            forge.batch_rows(api, "acme/infra", query)
                        self.assertEqual(status, caught.exception.status)
                    self.assertEqual(1, len(calls))
            checked.add(name)
        self.assertEqual({"github", "gitea"}, checked)

    def test_a_forge_with_no_issue_tracker_refuses_the_issue_shapes_by_name(self):
        # And every forge refuses, by name and with no call, the per-repository
        # call of a shape that only a combined request answers.
        refused = set()
        for name, forge, _ in self.instances():
            for shape in sorted((BATCH_ISSUE_SHAPES - set(self.batch_shapes(forge))) | BATCH_COMBINED_SHAPES):
                with self.subTest(forge=name, shape=shape):
                    api = Recorded([])
                    refused.add((name, shape))
                    with self.assertRaises(ForgeUnsupported) as caught:
                        forge.batch_rows(api, "acme/infra", {"shape": shape, "rows": 5, "excludeLabels": ["x"]})
                    self.assertEqual(caught.exception.status, 501)
                    self.assertIn(shape, str(caught.exception))
                    self.assertEqual([], api.calls)
        for shape in BATCH_COMBINED_SHAPES:
            self.assertEqual({name for name, _, _ in self.instances()}, {name for name, asked in refused if asked == shape})

    def test_a_forge_that_serves_no_batch_listing_refuses_it_by_name(self):
        for call in ("batch_rows", "batch_list"):
            with self.subTest(call=call):
                with self.assertRaises(ForgeUnsupported) as caught:
                    getattr(Forge(), call)(Recorded([]), "acme/infra", {"shape": BATCH_HEAD_REVISION})
                self.assertEqual(caught.exception.status, 501)
                self.assertIn(BATCH_VERB, str(caught.exception))

    def test_a_forge_declares_a_batch_size_only_with_an_endpoint_and_one_shared_credential(self):
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                self.assertTrue(set(forge.batch_sizes) <= set(BATCH_SHAPES))
                for shape, size in forge.batch_sizes.items():
                    self.assertIsInstance(size, int)
                    self.assertGreater(size, 0, shape)
                if not forge.batch_sizes:
                    continue
                # A combined request goes to the forge's own host, and one
                # stored token reads every repository in it.
                self.assertTrue(forge.graphql_url.startswith(f"https://{forge.hosts[0]}/"))
                self.assertIsInstance(forge.credential, StaticFileCredential)

    def test_a_combined_request_names_each_repository_as_a_variable(self):
        # A repository's name never becomes part of the document, so a name
        # cannot change what the request asks.
        hostile = 'acme/infra") { id } evil: project(fullPath: "other/secret'
        for name, forge, directory in self.instances():
            recorded = self.load(directory, BATCH_VERB)
            for shape in forge.batch_sizes:
                with self.subTest(forge=name, shape=shape):
                    sent: list = []

                    def graphql(document, variables):
                        sent.append((document, variables))
                        return {"r0": recorded[shape]["responses"][0]["r0"], "r1": recorded[shape]["responses"][0]["r0"]}

                    answers = forge.batch_list(graphql, ["acme/infra", hostile], dict(recorded[shape]["query"]))
                    self.assertEqual({"acme/infra", hostile}, set(answers))
                    document, variables = sent[0]
                    self.assertNotIn("acme/infra", document)
                    self.assertNotIn("secret", document)
                    self.assertIn(hostile, variables.values())

    def test_a_combined_request_answers_missing_for_a_repository_the_forge_has_none_for(self):
        # The forge's answer for a repository that is gone or that the
        # credential cannot read is that repository's alone: the one beside
        # it in the same request answers as it does on its own.
        for name, forge, directory in self.instances():
            recorded = self.load(directory, BATCH_VERB)
            for shape in forge.batch_sizes:
                with self.subTest(forge=name, shape=shape):
                    alone, _ = self.batch(forge, recorded[shape])

                    def graphql(document, variables):
                        return {"r0": None, "r1": recorded[shape]["responses"][0]["r0"]}

                    answers = forge.batch_list(graphql, ["acme/gone", "acme/infra"], dict(recorded[shape]["query"]))
                    self.assertEqual({BATCH_MISSING: True}, answers["acme/gone"])
                    self.assertEqual(alone, answers["acme/infra"])

    def test_the_refusals_that_are_a_missing_answer_are_not_found_and_forbidden(self):
        said = {status: forge_error(status, "said").fields["code"] for status in (401, 403, 404, 409, 422, 429, 500, 502, 503)}
        self.assertEqual({403, 404}, {status for status, code in said.items() if code in BATCH_MISSING_CODES})
        for name, forge, _ in self.instances():
            overrides = type(forge).error_overrides
            for status in (401, 429, 500, 503):
                with self.subTest(forge=name, status=status):
                    self.assertFalse(batch_missing(forge_error(status, "said", overrides)))
            with self.subTest(forge=name):
                self.assertTrue(batch_missing(forge_error(404, "Not Found", overrides)))
        # A forge that spends 403 on a throttle says so in words, and that is no missing repository.
        github = next(forge for name, forge, _ in self.instances() if name == "github")
        throttled = forge_error(403, "API rate limit exceeded", type(github).error_overrides)
        self.assertFalse(batch_missing(throttled))
        self.assertFalse(batch_missing(ForgeUnsupported("no such shape")))

    def test_the_rows_a_request_may_ask_stay_inside_what_the_sizes_were_set_for(self):
        self.assertEqual(BATCH_ROWS_MAX, batch_query({"shape": "proposals-open", "rows": BATCH_ROWS_MAX})["rows"])
        for rows in (0, BATCH_ROWS_MAX + 1, True, "5"):
            with self.subTest(rows=rows), self.assertRaises(WorkspaceError):
                batch_query({"shape": "proposals-open", "rows": rows})

    def test_no_forge_runs_a_subprocess(self):
        # A forge package is ordinary Python inside the process that holds the
        # token, so nothing at the language level stops it from shelling out --
        # which is why this is a test rather than an assumption. Every control
        # on an executed command lives in one executor, and a forge that ran
        # its own command would be a second path past all of them with none of
        # them reporting that they had been skipped.
        for name, forge, directory in self.instances():
            for verb in forge.verbs:
                fixture = self.load(directory, verb)
                with self.subTest(forge=name, verb=verb):
                    with mock.patch.object(
                        subprocess, "run", side_effect=AssertionError("ran a command")
                    ), mock.patch.object(
                        subprocess, "Popen", side_effect=AssertionError("ran a command")
                    ):
                        self.invoke(forge, verb, fixture)

    def test_a_clone_url_is_composed_and_points_at_the_forge_s_own_host(self):
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                self.assertTrue(forge.hosts)
                sample = (
                    f"https://{forge.hosts[0]}/acme/infra/_git/infra.git"
                    if name == "azure-devops"
                    else f"https://{forge.hosts[0]}/acme/infra.git"
                )
                repo = forge.parse(sample)
                url = forge.clone_url(repo)
                self.assertTrue(url.startswith("https://"))
                self.assertIn(forge.hosts[0], url)
                self.assertNotIn("@", url)

    def test_a_forge_declares_a_cli_only_when_it_is_reached_through_one(self):
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                self.assertIn(forge.transport, {"cli", "http"})
                if forge.transport == "http":
                    self.assertEqual(forge.cli, "")
                else:
                    self.assertTrue(forge.cli)

    def test_capabilities_costs_nothing(self):
        # It is the call an agent makes to find out what it can do, so it must
        # not be the call that spends a token discovering it cannot.
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                answer = forge.capabilities("acme/infra")
                self.assertEqual(answer["forge"], name)
                self.assertEqual(answer["repo"], "acme/infra")
                self.assertTrue(answer["proposalNoun"])
                for verb in forge.verbs:
                    self.assertIn(verb, answer["verbs"])

    def test_capabilities_say_whether_labels_work(self):
        # Label fields ride on other verbs, so `verbs` cannot say this; a
        # caller that keeps its items apart by label reads it here.
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                self.assertIs(forge.capabilities("acme/infra")["labels"], forge.labels)

    def test_a_forge_declares_labels_exactly_when_it_serves_label_ensure(self):
        # The two say one thing. A forge that served `label-ensure` and
        # declared no labels would refuse every label it had just created.
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                self.assertEqual(forge.labels, "label-ensure" in forge.verbs)

    def test_a_forge_with_labels_lets_every_label_field_through(self):
        for name, forge, _ in self.instances():
            if not forge.labels:
                continue
            with self.subTest(forge=name):
                for field in LABEL_FIELDS:
                    forge.refuse_labels("proposal-list", {field: ["x"]})
                forge.refuse_labels("label-ensure", {"name": "x"})

    def test_a_forge_serves_the_issue_verbs_all_together_or_not_at_all(self):
        # A ledger kept in issues reads their absence to keep it elsewhere; a
        # forge with half of them would send it to a refusal halfway through.
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                served = [verb for verb in ISSUE_VERBS if verb in forge.verbs]
                self.assertIn(served, ([], list(ISSUE_VERBS)))

    def test_a_forge_with_no_labels_refuses_every_label_field_by_name(self):
        # No forge in this install has no labels yet, so the property is held
        # on the base class every forge inherits it from.
        class NoLabels(Forge):
            name = "no-labels"
            verbs = ("proposal-list",)

        forge = NoLabels()
        for field in LABEL_FIELDS:
            with self.subTest(field=field):
                with self.assertRaises(LabelsUnsupported) as caught:
                    forge.refuse_labels("proposal-list", {field: ["x"]})
                self.assertEqual(caught.exception.status, 501)
                self.assertEqual(caught.exception.fields.get("code"), "LABELS_UNSUPPORTED")
                self.assertIn(field, str(caught.exception))
        with self.assertRaises(LabelsUnsupported):
            forge.refuse_labels("label-ensure", {"name": "x"})
        forge.refuse_labels("proposal-list", {"labels": [], "excludeLabels": None})
        self.assertIs(forge.capabilities("acme/infra")["labels"], False)

    def test_a_file_url_is_composed_on_the_forge_s_own_host(self):
        # A link in an issue must open the file on this forge, and the sandbox
        # builds no forge URL, so capabilities carries the template.
        for name, forge, _ in self.instances():
            with self.subTest(forge=name):
                sample = (
                    f"https://{forge.hosts[0]}/acme/infra/_git/infra.git"
                    if name == "azure-devops"
                    else f"https://{forge.hosts[0]}/acme/infra.git"
                )
                repo = forge.parse(sample)
                if forge.file_url(repo) is None:
                    # A forge with no file page answers no `fileUrl`; the
                    # property is about the forges that give one.
                    continue
                url = forge.capabilities(repo)["fileUrl"]
                self.assertTrue(url.startswith(f"https://{forge.hosts[0]}/"), url)
                # The repository's own page: its path names the repository,
                # however the forge lays the page out around it.
                self.assertTrue(
                    any(f"/{spelling}/" in url for spelling in REPOSITORY_IN_PATH), url
                )
                self.assertIn("{ref}", url)
                self.assertIn("{path}", url)
                self.assertNotIn("@", url)

    def test_a_github_file_url_is_exactly_the_blob_page(self):
        # Review: the property above checks a prefix only, so a wrong page
        # passed. `www.github.com` parses as github.com, and the link names one.
        github = next(forge for name, forge, _ in self.instances() if name == "github")
        for spec in ("https://github.com/acme/infra.git", "https://www.github.com/acme/infra"):
            with self.subTest(spec=spec):
                self.assertEqual(
                    "https://github.com/acme/infra/blob/{ref}/{path}",
                    github.capabilities(github.parse(spec))["fileUrl"],
                )

    def test_a_forge_this_install_does_not_serve_gives_no_file_url(self):
        from providers.base import StubForge

        stub = StubForge("gitlab", ("gitlab.com",), "merge request", ["no token"])
        self.assertNotIn("fileUrl", stub.capabilities("acme/infra"))


class BrokeredCredentialTest(unittest.TestCase):
    """The one refusal `ensure` must not swallow."""

    def test_a_transient_refresh_failure_is_swallowed(self):
        # The behaviour the class is built around: the broker may already hold
        # a valid token, in which case a failed re-acquisition is the only
        # thing that failed and the verb should still run.
        def blow_up(provider, repo):
            raise RuntimeError("the helper is not there")

        BrokeredCredential("acme", blow_up).ensure("acme/infra")

    def test_an_authorization_refusal_is_not(self):
        # `refresh_forge_credential` asks the managed-repository list and
        # raises `PermissionError` when the answer is no. Swallowed, that let
        # the verb proceed against a repository that had just been refused --
        # on a token that was perfectly valid, which is why nothing downstream
        # would have stopped it.
        def refuse(provider, repo):
            raise PermissionError(f"{repo} is not one this install manages")

        with self.assertRaises(PermissionError):
            BrokeredCredential("acme", refuse).ensure("acme/not-ours")


class ReadCredentialTest(unittest.TestCase):
    """The read-only credential: per clone, presented to git, never installed."""

    def test_every_forge_defaults_to_no_read_credential(self):
        # Without a mint operation there is nothing to present, on every forge
        # and on every stub: a context repository is then cloned with no
        # credential, which is what every forge did before this existed.
        from providers import Registry

        registry = Registry({})
        for forge in (*registry.forges, *registry.stubs):
            with self.subTest(forge=forge.name):
                self.assertIsInstance(forge.read_credential("acme/infra"), NoCredential)

    def test_a_forge_with_a_stored_token_defaults_to_no_read_credential(self):
        # GitLab with no read-only token configured, or with its path
        # configured and the Secret lacking the key, reads as before.
        from providers import Registry

        with tempfile.TemporaryDirectory() as tmp:
            for extra in ({}, {"read_token_path": f"{tmp}/read-token"}):
                with self.subTest(extra=extra):
                    registry = Registry({"forges": [
                        {"provider": "gitlab", "host": "gitlab.com", "token_path": f"{tmp}/token",
                         "allowed_paths": (), **extra},
                    ]})
                    self.assertIsInstance(registry.default.read_credential("acme/infra"), NoCredential)

    def test_a_forge_with_a_stored_read_token_answers_it_per_call(self):
        from providers import Registry

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "read-token").write_text("glpat-read\n")
            registry = Registry({"forges": [
                {"provider": "gitlab", "host": "gitlab.com", "token_path": f"{tmp}/token",
                 "read_token_path": f"{tmp}/read-token", "allowed_paths": ()},
            ]})
            forge = registry.default
            first = forge.read_credential("acme/infra")
            self.assertIsInstance(first, StaticFileCredential)
            self.assertIsNot(first, forge.read_credential("acme/infra"))
            self.assertEqual({"PRIVATE-TOKEN": "glpat-read"}, first.headers("acme/infra"))
            self.assertIsNot(forge.credential, first)

    def test_a_forge_built_with_a_mint_answers_a_fresh_credential_per_call(self):
        from providers import Registry

        registry = Registry({"mint": lambda provider, repo: "token"})
        forge = registry.default
        first = forge.read_credential("acme/infra")
        second = forge.read_credential("acme/infra")
        self.assertIsInstance(first, MintedReadCredential)
        self.assertIsNot(first, second, "scoped to one clone, so one object per clone")
        # The write credential is untouched by the read one existing.
        self.assertIsInstance(forge.credential, BrokeredCredential)

    def test_the_credential_reaches_git_as_a_header_and_nothing_else(self):
        minted = []

        def mint(provider, repo):
            minted.append((provider, repo))
            return "s3cret\n"

        credential = MintedReadCredential("acme", mint, "acme.example")
        # No token to present before it is made current; the helper is
        # cleared regardless, because this is a context repository's layer.
        self.assertEqual((("credential.helper", ""),), credential.git_config("acme/infra"))
        credential.ensure("acme/infra")
        self.assertEqual([("acme", "acme/infra")], minted)

        config = credential.git_config("acme/infra")
        self.assertEqual(
            ("http.https://acme.example/.extraheader", "http.https://acme.example/.followRedirects",
             "credential.helper"),
            tuple(key for key, _ in config),
        )
        # A redirect is refused on a host other than github.com, so it never
        # carries the header to a host the redirect names.
        self.assertEqual("false", dict(config)["http.https://acme.example/.followRedirects"])
        header = dict(config)["http.https://acme.example/.extraheader"]
        self.assertTrue(header.startswith("AUTHORIZATION: basic "), header)
        self.assertEqual(
            "x-access-token:s3cret",
            base64.b64decode(header.split()[-1]).decode("utf-8"),
        )
        self.assertNotIn("s3cret", header)
        # The empty helper is what keeps a 401 on this token from falling back
        # to whatever helper the ambient write credential installed.
        self.assertEqual("", dict(config)["credential.helper"])
        # The API side is not part of the read path.
        self.assertEqual({}, credential.headers("acme/infra"))

    def test_a_failed_mint_including_a_refusal_is_swallowed_into_a_credential_less_clone(self):
        # The asymmetry with `BrokeredCredential`: there is no token when the
        # mint is refused, so proceeding is a credential-less clone, not a
        # verb running on a token that was just refused. Credential-less means
        # the helper the write token lives in is cleared too: a Minty outage
        # must not turn a context read into a read on the write token.
        for failure in (RuntimeError("the minter is down"), PermissionError("not a context repository")):
            with self.subTest(failure=type(failure).__name__):

                def mint(provider, repo, failure=failure):
                    raise failure

                credential = MintedReadCredential("acme", mint, "acme.example")
                with self.assertLogs("credential-proxy.vcs", level="WARNING") as logs:
                    credential.ensure("acme/infra")
                self.assertEqual(
                    (("credential.helper", ""),), credential.git_config("acme/infra")
                )
                self.assertNotIn("not a context", "\n".join(logs.output), "no detail crosses")

    def test_no_mint_operation_means_no_token_and_the_helper_still_cleared(self):
        credential = MintedReadCredential("acme", None, "acme.example")
        credential.ensure("acme/infra")
        self.assertEqual((("credential.helper", ""),), credential.git_config("acme/infra"))

    def test_a_second_ensure_replaces_the_token_rather_than_keeping_a_stale_one(self):
        tokens = iter(["first", "second"])
        credential = MintedReadCredential("acme", lambda p, r: next(tokens), "acme.example")
        credential.ensure("acme/infra")
        before = dict(credential.git_config("acme/infra"))
        credential.ensure("acme/infra")
        after = dict(credential.git_config("acme/infra"))
        self.assertNotEqual(before, after)

if __name__ == "__main__":
    unittest.main()
