"""Unit tests for scripts/smoke_trigger.py."""

from __future__ import annotations

import pathlib
import sys
import unittest
import urllib.error

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from merge_gate import SMOKE_CONTEXT  # noqa: E402
import smoke_trigger as st  # noqa: E402


def _pull(**overrides):
    base = {
        "number": 123,
        "sha": "abcdef1234567890",
        "draft": False,
        "labels": set(),
        "statuses": {},
        "author_association": "MEMBER",
        "unresolved_threads": 0,
    }
    base.update(overrides)
    return base


class _FakeAPI:
    def __init__(self, comments=()):
        self.repo = "gke-labs/kube-agents"
        self.comments = list(comments)
        self.get_calls = []
        self.posts = []

    def get_all(self, path):
        self.get_calls.append(path)
        return list(self.comments)

    def post(self, path, payload):
        self.posts.append((path, payload))
        return {}


class TriggerConfigTest(unittest.TestCase):
    def test_defaults_and_whitespace_mode_are_disabled(self):
        for env in ({}, {st.MODE_ENV: ""}, {st.MODE_ENV: "   \t  "}):
            with self.subTest(env=env):
                cfg = st.TriggerConfig.from_env(env)
                self.assertEqual((cfg.mode, cfg.sample_pct, cfg.eager_re), (st.MODE_OFF, 0, None))

    def test_valid_env_parsing(self):
        cfg = st.TriggerConfig.from_env({
            st.MODE_ENV: " APPROVAL ",
            st.SAMPLE_PCT_ENV: "10",
            st.EAGER_RE_ENV: r"^a2a/gateway/",
        })
        self.assertEqual((cfg.mode, cfg.sample_pct), (st.MODE_APPROVAL, 10))
        self.assertIsNotNone(cfg.eager_re)
        self.assertIsNotNone(cfg.eager_re.search("a2a/gateway/inject.go"))

    def test_invalid_env_values_raise(self):
        for env in (
            {st.MODE_ENV: "always"},
            {st.SAMPLE_PCT_ENV: "ten"},
            {st.SAMPLE_PCT_ENV: "-1"},
            {st.SAMPLE_PCT_ENV: "101"},
            {st.EAGER_RE_ENV: "[unclosed"},
        ):
            with self.subTest(env=env):
                with self.assertRaises(ValueError):
                    st.TriggerConfig.from_env(env)

    def test_direct_construction_validates_fields(self):
        for kwargs in (
            {"mode": "disabled"},
            {"mode": ""},
            {"sample_pct": True},
            {"sample_pct": False},
            {"sample_pct": -1},
            {"sample_pct": 101},
            {"eager_re": "^a2a/"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    st.TriggerConfig(**kwargs)


class TrustAndSampleTest(unittest.TestCase):
    def test_trust_gate_fails_closed_for_external_or_needs_ok_to_test(self):
        self.assertTrue(st.is_trusted_pull(_pull(author_association="OWNER")))
        self.assertTrue(st.is_trusted_pull(_pull(author_association="MEMBER")))
        self.assertTrue(st.is_trusted_pull(_pull(author_association="NONE", labels={"ok-to-test"})))
        self.assertFalse(st.is_trusted_pull(_pull(author_association="NONE")))
        self.assertFalse(st.is_trusted_pull(_pull(author_association="CONTRIBUTOR")))
        self.assertFalse(st.is_trusted_pull(_pull(author_association="COLLABORATOR")))
        self.assertFalse(st.is_trusted_pull(_pull(author_association="MEMBER", labels={"needs-ok-to-test"})))
        self.assertFalse(st.is_trusted_pull(_pull(author_association="NONE", labels={"ok-to-test", "needs-ok-to-test"})))

    def test_in_sample_bounds_and_determinism(self):
        self.assertFalse(st.in_sample(1, "abcdef1", 0))
        self.assertTrue(st.in_sample(1, "abcdef1", 100))
        first = st.in_sample(42, "deadbeef", 10)
        self.assertEqual(first, st.in_sample(42, "deadbeef", 10))
        hits = sum(st.in_sample(n, "deadbeef", 10) for n in range(1000))
        self.assertTrue(60 <= hits <= 140, f"expected ~100/1000 hits, got {hits}")


class DecideAndMaybeTriggerTest(unittest.TestCase):
    def test_off_mode_never_triggers_or_reads_files(self):
        called = False

        def files_fn():
            nonlocal called
            called = True
            return ["a2a/gateway/main.go"]

        api = _FakeAPI()
        pull = _pull(labels={"lgtm", "approved"})
        self.assertIsNone(st.maybe_trigger(api, pull, files_fn, st.TriggerConfig()))
        self.assertFalse(called)
        self.assertEqual((api.get_calls, api.posts), ([], []))

    def test_invalid_number_or_sha_fails_closed(self):
        cfg = st.TriggerConfig(mode=st.MODE_APPROVAL)
        code = ["a2a/gateway/main.go"]
        for bad_number in (None, 0, -5, True, False, "123"):
            with self.subTest(bad_number=bad_number):
                pull = _pull(number=bad_number, labels={"lgtm", "approved"})
                self.assertEqual(st.decide_trigger(pull, code, cfg), (False, "invalid pull request number"))
        for bad_sha in (None, "", "abc", "not-a-hex-sha", "abcdef1\n", "a" * 65, 1234567):
            with self.subTest(bad_sha=bad_sha):
                pull = _pull(sha=bad_sha, labels={"lgtm", "approved"})
                self.assertEqual(st.decide_trigger(pull, code, cfg), (False, "invalid head sha"))

    def test_approval_mode_requires_labels_no_hold_zero_threads_and_no_existing_status(self):
        cfg = st.TriggerConfig(mode=st.MODE_APPROVAL)
        code = ["a2a/gateway/main.go"]
        # Unapproved stays quiet.
        self.assertEqual(st.decide_trigger(_pull(labels={"lgtm"}), code, cfg), (False, "awaiting approval"))
        # Draft stays quiet.
        self.assertEqual(st.decide_trigger(_pull(draft=True, labels={"lgtm", "approved"}), code, cfg), (False, "draft"))
        # Unresolved, negative, bool, string, or unknown thread count fails closed.
        self.assertEqual(
            st.decide_trigger(_pull(labels={"lgtm", "approved"}, unresolved_threads=None), code, cfg),
            (False, "unresolved thread count unknown"),
        )
        for bad_threads in (1, -1, True, False, "0"):
            with self.subTest(bad_threads=bad_threads):
                pull = _pull(labels={"lgtm", "approved"}, unresolved_threads=bad_threads)
                self.assertEqual(st.decide_trigger(pull, code, cfg), (False, "unresolved review threads"))
        # Any already-reported status (lowercase, matching merge_gate.rollup_statuses) suppresses re-trigger.
        for state in ("pending", "success", "failure", "error"):
            with self.subTest(state=state):
                p = _pull(labels={"lgtm", "approved"}, statuses={SMOKE_CONTEXT: (state, "x")})
                self.assertFalse(st.decide_trigger(p, code, cfg)[0])
        # Skipped paths only stay quiet.
        self.assertEqual(
            st.decide_trigger(_pull(labels={"lgtm", "approved"}), ["docs/README.md"], cfg),
            (False, "only skipped paths"),
        )
        # Approved member PR triggers.
        self.assertEqual(st.decide_trigger(_pull(labels={"lgtm", "approved"}), code, cfg), (True, "approved"))

    def test_held_pull_never_falls_through_to_eager_or_sample(self):
        cfg = st.TriggerConfig.from_env({
            st.MODE_ENV: "approval",
            st.SAMPLE_PCT_ENV: "100",
            st.EAGER_RE_ENV: r"^a2a/gateway/",
        })
        code = ["a2a/gateway/inject.go"]
        for hold in ("do-not-merge", "do-not-merge/hold", "do-not-merge/work-in-progress"):
            with self.subTest(hold=hold):
                approved_held = _pull(labels={"lgtm", "approved", hold}, unresolved_threads=1)
                self.assertEqual(st.decide_trigger(approved_held, code, cfg), (False, "held"))
                unapproved_held = _pull(labels={hold})
                self.assertEqual(st.decide_trigger(unapproved_held, code, cfg), (False, "held"))

    def test_approved_external_pull_requires_ok_to_test_unless_poster_trusted(self):
        cfg = st.TriggerConfig(mode=st.MODE_APPROVAL)
        code = ["a2a/gateway/main.go"]
        ext = _pull(author_association="NONE", labels={"lgtm", "approved"})
        self.assertEqual(st.decide_trigger(ext, code, cfg), (False, "approved pull request awaits ok-to-test"))
        self.assertEqual(
            st.decide_trigger(ext, code, cfg, poster_can_trigger_external=True),
            (True, "approved"),
        )
        ext_ok = _pull(author_association="NONE", labels={"lgtm", "approved", "ok-to-test"})
        self.assertEqual(st.decide_trigger(ext_ok, code, cfg), (True, "approved"))

    def test_push_sample_and_eager_paths_require_trusted_pull_and_fall_through(self):
        code = ["a2a/gateway/inject.go"]
        push_cfg = st.TriggerConfig(mode=st.MODE_PUSH)
        self.assertEqual(st.decide_trigger(_pull(author_association="MEMBER"), code, push_cfg), (True, "push"))
        self.assertEqual(st.decide_trigger(_pull(author_association="NONE"), code, push_cfg), (False, "untrusted pull request"))

        eager_cfg = st.TriggerConfig.from_env({st.MODE_ENV: "approval", st.EAGER_RE_ENV: r"^a2a/gateway/"})
        self.assertEqual(st.decide_trigger(_pull(author_association="MEMBER"), code, eager_cfg), (True, "eager-path"))
        self.assertEqual(st.decide_trigger(_pull(author_association="MEMBER"), ["agents/foo.py"], eager_cfg), (False, "awaiting approval"))
        self.assertEqual(st.decide_trigger(_pull(author_association="NONE"), code, eager_cfg), (False, "awaiting approval (untrusted)"))

        # Eager miss falls through to deterministic sample bucket.
        both_cfg = st.TriggerConfig.from_env({
            st.MODE_ENV: "approval",
            st.EAGER_RE_ENV: r"^a2a/gateway/",
            st.SAMPLE_PCT_ENV: "100",
        })
        self.assertEqual(st.decide_trigger(_pull(author_association="MEMBER"), ["agents/foo.py"], both_cfg), (True, "sample-100pct"))
        self.assertEqual(st.decide_trigger(_pull(author_association="MEMBER"), code, both_cfg), (True, "eager-path"))

        sample_cfg = st.TriggerConfig(mode=st.MODE_APPROVAL, sample_pct=100)
        self.assertEqual(st.decide_trigger(_pull(author_association="MEMBER"), code, sample_cfg), (True, "sample-100pct"))
        self.assertEqual(st.decide_trigger(_pull(author_association="NONE"), code, sample_cfg), (False, "awaiting approval (untrusted)"))

    def test_maybe_trigger_uses_poster_dedupes_forwards_since_and_defaults_to_api(self):
        cfg = st.TriggerConfig(mode=st.MODE_APPROVAL)
        pull = _pull(number=77, sha="1234567890abcdef", labels={"lgtm", "approved"})
        reader, poster = _FakeAPI(), _FakeAPI()

        dry = st.maybe_trigger(
            reader,
            pull,
            lambda: ["a2a/main.go"],
            cfg,
            poster=poster,
            since="2026-12-01T00:00:00Z",
            dry_run=True,
        )
        self.assertIn("would post /test pull-kube-agents-smoke-test (approved)", dry)
        self.assertEqual(reader.get_calls, ["/repos/gke-labs/kube-agents/issues/77/comments?since=2026-12-01T00:00:00Z"])
        self.assertEqual(poster.posts, [])

        posted = st.maybe_trigger(reader, pull, lambda: ["a2a/main.go"], cfg, poster=poster)
        self.assertIn("posted /test pull-kube-agents-smoke-test (approved)", posted)
        self.assertEqual(reader.posts, [])
        self.assertEqual(len(poster.posts), 1)
        path, payload = poster.posts[0]
        self.assertEqual(path, "/repos/gke-labs/kube-agents/issues/77/comments")
        body = payload["body"]
        self.assertTrue(body.startswith("<!-- smoke-trigger 1234567890abcdef -->\n"))
        self.assertIn("\n/test pull-kube-agents-smoke-test\n", body)

        # Second call sees the marker and does not re-post.
        reader.comments.append({"body": body})
        again = st.maybe_trigger(reader, pull, lambda: ["a2a/main.go"], cfg, poster=poster)
        self.assertIn("already posted for 1234567890ab", again)
        self.assertEqual(len(poster.posts), 1)

        # Omitting `poster` posts through `api`.
        direct_api = _FakeAPI()
        direct = st.maybe_trigger(direct_api, pull, lambda: ["a2a/main.go"], cfg)
        self.assertIn("posted /test pull-kube-agents-smoke-test (approved)", direct)
        self.assertEqual(len(direct_api.posts), 1)

    def test_maybe_trigger_skips_comment_read_for_skipped_paths(self):
        cfg = st.TriggerConfig(mode=st.MODE_APPROVAL)
        api = _FakeAPI()
        pull = _pull(labels={"lgtm", "approved"})
        self.assertIsNone(st.maybe_trigger(api, pull, lambda: ["docs/README.md"], cfg))
        self.assertEqual((api.get_calls, api.posts), ([], []))

    def test_maybe_trigger_skips_files_call_when_unapproved_and_no_eager_or_sample(self):
        cfg = st.TriggerConfig(mode=st.MODE_APPROVAL)

        def boom():
            raise AssertionError("files_fn should not be called")

        api = _FakeAPI()
        self.assertIsNone(st.maybe_trigger(api, _pull(labels={"lgtm"}), boom, cfg))
        self.assertEqual(api.get_calls, [])

    def test_confirm_head_fn_aborts_on_sha_or_label_drift_and_allows_unchanged(self):
        cfg = st.TriggerConfig(mode=st.MODE_APPROVAL)
        sha = "1234567890abcdef"
        pull = _pull(number=88, sha=sha, labels={"lgtm", "approved"})

        cases = (
            (None, {"lgtm", "approved"}, "no longer eligible before posting"),
            ("fedcba0987654321", {"lgtm", "approved"}, "head moved before posting"),
            (sha, {"lgtm", "approved", "do-not-merge"}, "held"),
            (sha, {"lgtm"}, "no longer approved"),
        )
        for cur_sha, cur_labels, expected in cases:
            with self.subTest(expected=expected):
                api = _FakeAPI()
                msg = st.maybe_trigger(
                    api,
                    pull,
                    lambda: ["a2a/main.go"],
                    cfg,
                    confirm_head_fn=lambda s=cur_sha, lb=cur_labels: (s, lb),
                )
                self.assertIn(expected, msg)
                self.assertEqual(api.posts, [])

        # External PR losing ok-to-test mid-flight aborts when poster_can_trigger_external=False.
        ext_api = _FakeAPI()
        ext_pull = _pull(number=89, sha=sha, author_association="NONE", labels={"lgtm", "approved", "ok-to-test"})
        msg = st.maybe_trigger(
            ext_api,
            ext_pull,
            lambda: ["a2a/main.go"],
            cfg,
            confirm_head_fn=lambda: (sha, {"lgtm", "approved"}),
        )
        self.assertIn("awaits ok-to-test", msg)
        self.assertEqual(ext_api.posts, [])

        # Push mode gaining needs-ok-to-test mid-flight aborts.
        push_api = _FakeAPI()
        push_pull = _pull(number=90, sha=sha, author_association="MEMBER")
        msg = st.maybe_trigger(
            push_api,
            push_pull,
            lambda: ["a2a/main.go"],
            st.TriggerConfig(mode=st.MODE_PUSH),
            confirm_head_fn=lambda: (sha, {"needs-ok-to-test"}),
        )
        self.assertIn("untrusted", msg)
        self.assertEqual(push_api.posts, [])

        # Unchanged head + labels proceeds to post.
        ok_api = _FakeAPI()
        msg = st.maybe_trigger(
            ok_api,
            pull,
            lambda: ["a2a/main.go"],
            cfg,
            confirm_head_fn=lambda: (sha, {"lgtm", "approved"}),
        )
        self.assertIn("posted /test pull-kube-agents-smoke-test (approved)", msg)
        self.assertEqual(len(ok_api.posts), 1)


class _TestCommentAPI:
    """A reader or poster for `post_test_comment`; `error` is raised by every call."""

    def __init__(self, pull=None, error=None):
        self.repo = "gke-labs/kube-agents"
        self.pull = pull
        self.error = error
        self.gets = []
        self.posts = []

    def get(self, path):
        self.gets.append(path)
        if self.error is not None:
            raise self.error
        return self.pull

    def post(self, path, payload):
        if self.error is not None:
            raise self.error
        self.posts.append((path, payload))
        return {}


def _open_pull(login="octocat", state="open"):
    return {"state": state, "user": {"login": login}}


def _http_error(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "refused", {}, None)


class PostTestCommentTest(unittest.TestCase):
    def test_body_has_no_line_prow_reads_as_a_command(self):
        for line in st.TEST_COMMENT_BODY.splitlines():
            self.assertFalse(line.lstrip().startswith("/"), line)
        self.assertFalse(st.has_command_line(st.TEST_COMMENT_BODY))
        self.assertNotIn(SMOKE_CONTEXT, st.TEST_COMMENT_BODY)
        self.assertNotIn("<!--", st.TEST_COMMENT_BODY)

    def test_has_command_line_sees_a_slash_at_any_line_start(self):
        for body in ("/test all", "fine\n/retest", "fine\r\n  /hold", "\t/lgtm"):
            with self.subTest(body=body):
                self.assertTrue(st.has_command_line(body))
        for body in ("", "a path like a/b", "see https://example.com/x\nnot a /command"):
            with self.subTest(body=body):
                self.assertFalse(st.has_command_line(body))

    def test_a_body_with_a_command_line_is_refused_before_any_call(self):
        api, poster = _TestCommentAPI(pull=_open_pull()), _TestCommentAPI()
        original = st.TEST_COMMENT_BODY
        st.TEST_COMMENT_BODY = "a test\n/test all"
        try:
            line, ok = st.post_test_comment(api, poster, "7", "octocat")
        finally:
            st.TEST_COMMENT_BODY = original
        self.assertFalse(ok)
        self.assertIn("#7: refused", line)
        self.assertEqual((api.gets, poster.posts), ([], []))

    def test_number_must_be_a_positive_integer(self):
        for raw in ("", " ", "0", "-5", "+5", "1.0", "07", "12a", "1 2", "#12", "１２", "/test", None):
            with self.subTest(raw=raw):
                api, poster = _TestCommentAPI(pull=_open_pull()), _TestCommentAPI()
                line, ok = st.post_test_comment(api, poster, raw, "octocat")
                self.assertFalse(ok)
                self.assertIn("must be a positive integer", line)
                self.assertEqual((api.gets, poster.posts), ([], []))

    def test_unknown_actor_is_refused_before_any_call(self):
        for actor in ("", "  ", None):
            with self.subTest(actor=actor):
                api, poster = _TestCommentAPI(pull=_open_pull("")), _TestCommentAPI()
                line, ok = st.post_test_comment(api, poster, "7", actor)
                self.assertFalse(ok)
                self.assertIn("#7: refused", line)
                self.assertEqual((api.gets, poster.posts), ([], []))

    def test_closed_missing_or_someone_elses_pull_request_is_refused(self):
        for label, pull, expected in (
            ("closed", _open_pull(state="closed"), "is not open"),
            ("no payload", None, "is not open"),
            ("another author", _open_pull("someone-else"), "author is 'someone-else', not 'octocat'"),
            ("no author", {"state": "open", "user": None}, "author is ''"),
        ):
            with self.subTest(label=label):
                api, poster = _TestCommentAPI(pull=pull), _TestCommentAPI()
                line, ok = st.post_test_comment(api, poster, "7", "octocat")
                self.assertFalse(ok)
                self.assertIn("#7: refused", line)
                self.assertIn(expected, line)
                self.assertEqual(poster.posts, [])

    def test_posts_once_with_the_poster_and_never_with_the_reader(self):
        api, poster = _TestCommentAPI(pull=_open_pull("OctoCat")), _TestCommentAPI()
        line, ok = st.post_test_comment(api, poster, " 7 ", "octocat")
        self.assertEqual((line, ok), ("#7: posted the smoke-trigger test comment", True))
        self.assertEqual(api.gets, ["/repos/gke-labs/kube-agents/pulls/7"])
        self.assertEqual(api.posts, [])
        self.assertEqual(
            poster.posts,
            [("/repos/gke-labs/kube-agents/issues/7/comments", {"body": st.TEST_COMMENT_BODY})],
        )
        self.assertEqual(poster.gets, [])

    def test_dry_run_logs_the_body_and_posts_nothing(self):
        for poster in (_TestCommentAPI(), None):
            with self.subTest(poster=poster):
                api = _TestCommentAPI(pull=_open_pull())
                line, ok = st.post_test_comment(api, poster, "7", "octocat", dry_run=True)
                self.assertTrue(ok)
                self.assertIn("#7: would post the smoke-trigger test comment", line)
                self.assertIn(st.TEST_COMMENT_BODY, line)
                self.assertEqual(api.posts, [])
                if poster is not None:
                    self.assertEqual(poster.posts, [])
        # The guards hold on a dry run too.
        api = _TestCommentAPI(pull=_open_pull("someone-else"))
        self.assertFalse(st.post_test_comment(api, None, "7", "octocat", dry_run=True)[1])

    def test_missing_token_is_refused(self):
        api = _TestCommentAPI(pull=_open_pull())
        line, ok = st.post_test_comment(api, None, "7", "octocat")
        self.assertFalse(ok)
        self.assertIn("SMOKE_TRIGGER_TOKEN is required", line)
        self.assertEqual(api.posts, [])

    def test_github_refusals_are_reported_not_raised(self):
        for code in (403, 404, 422):
            with self.subTest(code=code, call="post"):
                api, poster = _TestCommentAPI(pull=_open_pull()), _TestCommentAPI(error=_http_error(code))
                line, ok = st.post_test_comment(api, poster, "7", "octocat")
                self.assertFalse(ok)
                self.assertIn(f"posting the smoke-trigger test comment failed (HTTP {code})", line)
            with self.subTest(code=code, call="read"):
                api, poster = _TestCommentAPI(error=_http_error(code)), _TestCommentAPI()
                line, ok = st.post_test_comment(api, poster, "7", "octocat")
                self.assertFalse(ok)
                self.assertIn(f"reading the pull request failed (HTTP {code})", line)
                self.assertEqual(poster.posts, [])
        api, poster = _TestCommentAPI(pull=_open_pull()), _TestCommentAPI(error=OSError("connection reset"))
        line, ok = st.post_test_comment(api, poster, "7", "octocat")
        self.assertFalse(ok)
        self.assertIn("connection reset", line)


if __name__ == "__main__":
    unittest.main()
