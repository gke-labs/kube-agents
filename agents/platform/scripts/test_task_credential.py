"""The Python task-credential verifier against the Go one's golden fixtures."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import task_credential
from task_credential import TaskCredentialError

# Minted and verified by a2a/taskcred/proxy_fixtures_test.go, which says how to
# regenerate them. Read from the checkout: the file is the contract between the
# two verifiers, so there is one copy of it.
FIXTURES = Path(__file__).resolve().parents[3] / "a2a" / "taskcred" / "testdata" / "credential_proxy_fixtures.json"


def load_fixtures() -> dict:
    return json.loads(FIXTURES.read_text(encoding="utf-8"))


class GoldenFixtureTest(unittest.TestCase):
    """Each fixture's proxy verdict, and the claims an accepted one carries."""

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()

    def verify(self, case, **overrides):
        return task_credential.verify(
            case["token"],
            tuple(overrides.get("trusted", case.get("trusted") or self.doc["trusted"])),
            now=overrides.get("now", case["now"]),
            max_lifetime=self.doc["max_lifetime_seconds"],
            skew=self.doc["skew_seconds"],
        )

    def test_the_fixture_file_is_the_credential_proxy_audience(self):
        self.assertEqual(task_credential.AUDIENCE, self.doc["audience"])
        self.assertEqual(task_credential.SKEW_SECONDS, self.doc["skew_seconds"])
        self.assertGreater(len(self.doc["cases"]), 40)

    def test_every_case_gets_its_proxy_verdict(self):
        for case in self.doc["cases"]:
            with self.subTest(case=case["name"]):
                if case["proxy_ok"]:
                    claims = self.verify(case)
                    want = case["claims"]
                    self.assertEqual(want["task"], claims.task)
                    self.assertEqual(want["profile"], claims.profile)
                    self.assertEqual(want["tier"], claims.tier)
                    self.assertEqual(want["pod"], claims.pod)
                    self.assertEqual(want["pod_uid"], claims.pod_uid)
                    self.assertEqual(want["exp"], claims.expires)
                    self.assertEqual(
                        task_credential.TaskTarget(
                            want["target"]["project"], want["target"].get("location", ""), want["target"].get("cluster", "")
                        ) if want["target"] else None,
                        claims.target,
                    )
                    self.assertEqual(bool(want.get("report_only")), claims.report_only)
                    self.assertEqual(bool(want.get("claims_only")), claims.claims_only)
                    self.assertEqual(bool(want.get("repo_read_only")), claims.repo_read_only)
                    self.assertEqual(bool(want.get("repo_read")), claims.repo_read)
                    self.assertEqual(bool(want.get("audit_report_read_only")), claims.audit_report_read_only)
                    self.assertEqual(bool(want.get("audit_report_read")), claims.audit_report_read)
                    # A credential with no target is exactly one of the four.
                    shapes = [claims.report_only, claims.claims_only, claims.repo_read_only, claims.audit_report_read_only]
                    self.assertEqual(1 if want["target"] is None else 0, sum(shapes))
                    want_trigger = want.get("trigger")
                    self.assertEqual(
                        task_credential.TaskTrigger(**want_trigger) if want_trigger else None,
                        claims.trigger,
                    )
                    self.assertEqual(frozenset(want.get("permits") or ()), claims.permits)
                    want_requester = want.get("requester")
                    self.assertEqual(
                        task_credential.TaskRequester(**want_requester) if want_requester else None,
                        claims.requester,
                    )
                    self.assertEqual(bool(want.get("interactive")), claims.interactive)
                    want_run = want.get("scheduled_run")
                    self.assertEqual(
                        task_credential.TaskScheduledRun(**want_run) if want_run else None,
                        claims.scheduled_run,
                    )
                    self.assertEqual(want.get("child_script", ""), claims.child_script)
                    self.assertTrue(claims.jti)
                else:
                    with self.assertRaises(TaskCredentialError):
                        self.verify(case)

    def test_the_proxy_is_never_laxer_than_go(self):
        for case in self.doc["cases"]:
            with self.subTest(case=case["name"]):
                self.assertFalse(case["proxy_ok"] and not case["go_ok"])

    def test_the_named_negative_cases_are_present(self):
        # The cases the parity contract names; renaming one in the generator
        # without updating this list fails here rather than silently
        # dropping its coverage.
        names = {case["name"] for case in self.doc["cases"]}
        for name in (
            "tampered after signing",
            "signed by an untrusted key, naming it",
            "a valid token, verified by a verifier that trusts another key",
            "a v1 header, signed the v1 way",
            "a duplicate aud",
            "a duplicate nats key",
            "a case-variant AUD beside aud",
            "an unknown top-level claim",
            "no target",
            "a report credential: unattended, a builtin schedule trigger, no target",
            "a report credential: unattended, a collector trigger, no target",
            "no target, a trigger, at the read tier",
            "no target, unattended, no trigger",
            "a migrated schedule trigger at the read tier",
            "a migrated schedule trigger with a stream",
            "a migrated schedule trigger with a script",
            "a migrated trigger on a bare source",
            "no target, unattended, a migrated schedule trigger",
            "the unattended permit, a migrated schedule trigger",
            "a requester beside a migrated schedule trigger",
            "a null target, unattended, a trigger",
            "a non-canonical base64url signature",
            "expired a minute ago",
            "a span past the ceiling, with exp-now inside it",
            "expiry past the ceiling plus skew from now",
            "the nats audience",
            "a permit",
            "minted by taskcred.Mint with a permit",
            "an unknown permit",
            "permits on the nats audience",
            "permits as a bare string",
            "a number in permits",
            "an empty permits list",
            "a builtin schedule trigger",
            "an unknown trigger claim",
            "a case-variant trigger key",
            "a null trigger stream",
            "a trigger stream under another path",
            "a null trigger",
            "a trigger with a user origin",
            "a trigger naming another schedule's stream",
            "a trigger stream with a doubled user prefix",
            "a non-ASCII trigger name",
            "a trigger script that is a path",
            "a trigger script on a collector trigger",
            "an upper-case trigger script",
            "a dotted trigger script",
            "a non-ASCII trigger script",
            "an over-long trigger script",
            "a case-variant trigger script key",
            "a null trigger script",
            "the unattended permit, a builtin schedule trigger with a stream",
            "the unattended permit on a report credential",
            "the unattended permit, a schedule trigger with a stream and a script",
            "minted by taskcred.Mint with the unattended permit",
            "the confirmed permit beside a builtin schedule trigger with a stream",
            "the unattended permit and no trigger",
            "the unattended permit, a collector trigger",
            "the unattended permit, a schedule trigger with no stream",
            "the unattended permit, a schedule trigger with an explicit empty stream",
            "the unattended permit, a schedule trigger with a script and no stream",
            "the unattended permit on a report credential with a collector trigger",
            "both permits, the unattended one first",
            "both permits, the confirmed one first",
            "the unattended permit twice",
            "a case variant of the unattended permit",
            "the unattended permit on the nats audience",
            "the unattended permit, a trigger with a user origin",
            "the unattended permit and a null trigger",
            "the unattended permit and a null trigger stream",
            *RUN_CLAIM_ACCEPTED,
            *(name for name, _ in RUN_CLAIM_REFUSED),
            *CLAIMS_ONLY_ACCEPTED,
            *(name for name, _ in CLAIMS_ONLY_REFUSED),
            *REPO_READ_ACCEPTED,
            *(name for name, _ in REPO_READ_REFUSED),
            *AUDIT_REPORT_READ_ACCEPTED,
            *(name for name, _ in AUDIT_REPORT_READ_REFUSED),
            "an unknown nats claim",
            *(name for name, _ in NAMESPACE_TARGET_REFUSED),
            "a null requester",
            "a null scheduled run",
        ):
            with self.subTest(name=name):
                self.assertIn(name, names)

    def _case(self, name):
        return next(case for case in self.doc["cases"] if case["name"] == name)

    def test_a_permit_is_read_out(self):
        for name in ("a permit", "minted by taskcred.Mint with a permit"):
            with self.subTest(case=name):
                claims = self.verify(self._case(name))
                self.assertEqual(frozenset({task_credential.PERMIT_VCS_PROPOSAL_CREATE}), claims.permits)

    def test_no_permit_reads_as_none(self):
        self.assertEqual(frozenset(), self.verify(self._case("valid")).permits)

    def test_the_unattended_permit_is_read_out_with_its_trigger(self):
        for name in (
            "the unattended permit, a builtin schedule trigger with a stream",
            "the unattended permit on a report credential",
            "minted by taskcred.Mint with the unattended permit",
        ):
            with self.subTest(case=name):
                claims = self.verify(self._case(name))
                self.assertEqual(frozenset({task_credential.PERMIT_VCS_UNATTENDED_WRITE}), claims.permits)
                self.assertEqual("compliance-audit", claims.trigger.stream)

    def test_the_unattended_permit_is_refused_for_its_own_rule(self):
        # Each credential is valid without the permit, so these messages show
        # that the permit's rule is what refused it.
        for name in ("both permits, the unattended one first", "both permits, the confirmed one first"):
            with self.subTest(case=name), self.assertRaisesRegex(TaskCredentialError, "may not carry both"):
                self.verify(self._case(name))
        for name in (
            "the unattended permit and no trigger",
            "the unattended permit, a collector trigger",
            "the unattended permit, a schedule trigger with no stream",
            "the unattended permit, a schedule trigger with an explicit empty stream",
            "the unattended permit, a schedule trigger with a script and no stream",
            "the unattended permit on a report credential with a collector trigger",
        ):
            with self.subTest(case=name), self.assertRaisesRegex(TaskCredentialError, "needs a builtin schedule trigger"):
                self.verify(self._case(name))

    def test_the_unattended_trigger_rule_stands_without_the_trigger_shape_check(self):
        # _trigger refuses some of these shapes first today (another origin, a
        # stream that is not the schedule's own name), so only a direct call
        # shows that the permit's rule refuses them by itself.
        trigger = task_credential.TaskTrigger
        for name, value, want in (
            ("a builtin schedule trigger with its stream", trigger("schedule/nightly", "builtin", "nightly"), True),
            ("the same, naming a script", trigger("schedule/nightly", "builtin", "nightly", "nightly"), True),
            ("no trigger", None, False),
            ("no stream", trigger("schedule/nightly", "builtin"), False),
            ("no stream and an empty schedule name", trigger("schedule/", "builtin"), False),
            ("a user origin", trigger("schedule/nightly", "user", "nightly"), False),
            ("another schedule's stream", trigger("schedule/nightly", "builtin", "weekly"), False),
            ("a stream on another source", trigger("watch/nightly", "builtin", "nightly"), False),
            ("a stream on a bare source", trigger("nightly", "builtin", "nightly"), False),
        ):
            with self.subTest(case=name):
                self.assertEqual(want, task_credential._unattended_write_trigger(value))

    def test_permits_on_the_nats_audience_are_refused_for_the_permits(self):
        # The audience check would refuse this credential anyway; the
        # message pins that the permits rule is what refused it first, so
        # the rule is not resting on the audience check alone.
        with self.assertRaisesRegex(TaskCredentialError, "permits may appear only on"):
            self.verify(self._case("permits on the nats audience"))

    def test_an_unknown_permit_is_refused_by_name(self):
        for name in ("an unknown permit", "a known permit beside an unknown one", "a case variant of the permit"):
            with self.subTest(case=name):
                with self.assertRaisesRegex(TaskCredentialError, "is not one this verifier knows"):
                    self.verify(self._case(name))

    def test_a_malformed_permits_value_is_refused_by_shape(self):
        for name, pattern in (
            ("permits as a bare string", "not a non-empty list"),
            ("permits as an object", "not a non-empty list"),
            ("an empty permits list", "not a non-empty list"),
            ("a null permits", "not a non-empty list"),
            ("a number in permits", "not a string"),
            ("an object in permits", "not a string"),
            ("the permit twice", "appears twice"),
        ):
            with self.subTest(case=name):
                with self.assertRaisesRegex(TaskCredentialError, pattern):
                    self.verify(self._case(name))
    def test_a_verifier_without_the_trigger_claim_refuses_one(self):
        # Version skew fails closed: a broker older than the trigger claim
        # refuses a credential that carries one, rather than ignoring it,
        # because every nats key it doesn't know is refused. Pinned here so a
        # later loosening of the unknown-key rule is a visible test change.
        case = self._case("a builtin schedule trigger")
        old_shape = task_credential.NATS_CLAIMS - {"trigger"}
        original = task_credential.NATS_CLAIMS
        task_credential.NATS_CLAIMS = old_shape
        try:
            with self.assertRaisesRegex(TaskCredentialError, "unknown key 'trigger'"):
                self.verify(case)
        finally:
            task_credential.NATS_CLAIMS = original

    def test_a_valid_token_from_an_untrusted_key_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "not a trusted"):
            self.verify(self._case("valid"), trusted=[self.doc["untrusted"]])

    def test_a_valid_token_expires_with_the_clock(self):
        case = self._case("valid")
        self.verify(case)
        exp = case["claims"]["exp"]
        with self.assertRaisesRegex(TaskCredentialError, "expired"):
            self.verify(case, now=exp + self.doc["skew_seconds"])

    def test_a_valid_token_is_refused_by_a_shorter_ceiling(self):
        case = self._case("valid")
        with self.assertRaisesRegex(TaskCredentialError, "ceiling"):
            task_credential.verify(case["token"], tuple(self.doc["trusted"]), case["now"], max_lifetime=60, skew=30)


# The run-claim fixtures (#4685, Track 7) by name: those both verifiers
# accept, and those both refuse with the refusal this verifier names.
RUN_CLAIM_ACCEPTED = (
    "an interactive credential with its requester",
    "a requester alone",
    "a scheduled run alone",
    "a user scheduled run with its creator as requester",
    "run claims minted by taskcred.Mint",
)
RUN_CLAIM_REFUSED = (
    ("interactive with no requester", "interactive and names no requester"),
    ("interactive false", "present and not true"),
    ("interactive null", "present and not true"),
    ("interactive as a string", "present and not true"),
    ("interactive as a number", "present and not true"),
    ("interactive with a trigger", "interactive and names a trigger"),
    ("interactive with a scheduled run", "interactive and names a scheduled run"),
    ("a scheduled run with a trigger", "both a scheduled run and a trigger"),
    ("a requester with a raw user id", "requester subject"),
    ("a requester with uppercase hex", "requester subject"),
    ("a requester with 31 hex digits", "requester subject"),
    ("a requester with a dotted backend", "requester backend"),
    ("a requester with an uppercase backend", "requester backend"),
    ("a requester with no subject", "has no 'subject'"),
    ("a requester with an unknown key", "unknown key 'name'"),
    ("a requester with a case-variant key", "unknown key 'Backend'"),
    ("a requester that is a string", "requester is not an object"),
    ("a requester subject as a number", "subject is not a string"),
    ("a scheduled run with a builtin origin", "origin is not user"),
    ("a scheduled run with no namespace", "scheduled_run schedule"),
    ("a scheduled run with a dotted name", "scheduled_run schedule"),
    ("a scheduled run with three segments", "scheduled_run schedule"),
    ("a scheduled run with no origin", "has no 'origin'"),
    ("a scheduled run with an unknown key", "unknown key 'stream'"),
    ("a scheduled run with a case-variant key", "unknown key 'SCHEDULE'"),
    ("a case-variant scheduled_run claim", "unknown key 'Scheduled_Run'"),
    ("a camelCase scheduledRun claim", "unknown key 'scheduledRun'"),
    ("a duplicate requester", "appears twice"),
    ("interactive at the unattended tier", "at tier 'unattended'"),
    ("a scheduled run at the unattended tier", "at tier 'unattended'"),
    ("a requester on the nats audience", "may appear only on"),
    ("a scheduled run on the nats audience", "may appear only on"),
)

# The child script (#8282): each malformed shape and combination, by the
# fixture's name, with what the refusal names.
CHILD_SCRIPT_REFUSED = (
    ("an empty child script", "present but empty"),
    ("a null child script", "present but empty"),
    ("a child script with a trigger", "both a child script and a trigger|not 'read'"),
    ("a child script with interactive", "interactive and names a child script"),
    ("a child script with a report run", "unknown key 'report_run'"),
    ("a child script that is a path", "child script is not a dot-free"),
    ("a dotted child script", "child script is not a dot-free"),
    ("an uppercase child script", "child script is not a dot-free"),
    ("a child script that is a number", "not a string"),
    ("a child script that is an object", "not a string"),
    ("a case-variant child_script claim", "unknown key 'Child_Script'"),
    ("a camelCase childScript claim", "unknown key 'childScript'"),
    ("a duplicate child script", "appears twice"),
    ("a child script at the unattended tier", "not 'read'"),
    ("a child script on the nats audience", "may appear only on"),
    ("no target and a child script", "names no target"),
)


class ChildScriptTest(unittest.TestCase):
    """The child script (#8282): read when well formed, refused by name when not."""

    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads(FIXTURES.read_text())
        cls.cases = {c["name"]: c for c in cls.doc["cases"]}

    def verify(self, name):
        case = self.cases[name]
        return task_credential.verify(
            case["token"],
            trusted=tuple(case.get("trusted") or self.doc["trusted"]),
            now=case["now"],
            max_lifetime=self.doc["max_lifetime_seconds"],
            skew=self.doc["skew_seconds"],
        )

    def test_a_child_script_is_read_out(self):
        for name in ("a child script alone", "a child script minted by taskcred.Mint", "a child script with a requester"):
            with self.subTest(case=name):
                claims = self.verify(name)
                self.assertEqual("drift-record", claims.child_script)
                self.assertFalse(claims.claims_only)
                self.assertFalse(claims.report_only)
        self.assertEqual("", self.verify("valid").child_script)

    def test_each_malformed_child_script_is_refused_by_name(self):
        for name, pattern in CHILD_SCRIPT_REFUSED:
            with self.subTest(case=name), self.assertRaisesRegex(TaskCredentialError, pattern):
                self.verify(name)

    def test_a_verifier_without_the_child_script_refuses_it(self):
        # Why the child script's readers ship a release before anything mints
        # it (#8282): a broker older than the claim refuses the whole
        # credential carrying it, rather than ignoring the claim.
        original = task_credential.NATS_CLAIMS
        task_credential.NATS_CLAIMS = original - {"child_script"}
        try:
            with self.assertRaisesRegex(TaskCredentialError, "unknown key 'child_script'"):
                self.verify("a child script alone")
        finally:
            task_credential.NATS_CLAIMS = original


# The project-target fixtures (#6667, docs/designs/profile-reads-with-no-cluster.md
# row 2) by name: those both verifiers accept, and those both refuse with the
# refusal this verifier names.
PROJECT_TARGET_ACCEPTED = (
    "a project target",
    "a project target, unattended, a builtin schedule trigger",
    "a project target, a builtin schedule trigger naming a script",
)
PROJECT_TARGET_REFUSED = (
    ("a project target with a permit", "project target may not carry permits"),
    ("a project target with the unattended permit", "project target may not carry permits"),
    ("a project target with an empty location and cluster", "target location is empty"),
    ("a target with a location and no cluster", "one of location and cluster"),
    ("a target with a cluster and no location", "one of location and cluster"),
    ("a target with a location, an empty cluster key", "target cluster is empty"),
    ("a target with no project", "nats.target has no 'project'"),
    ("a project target with an empty project", "target project is empty"),
    ("an empty target object", "nats.target has no 'project'"),
    ("a project target with a null location", "one of location and cluster"),
    ("a project target on the nats audience", "is not for"),
)


class ProjectTargetTest(unittest.TestCase):
    """The project target (#6667): one more target shape, {project}."""

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.cases = {c["name"]: c for c in cls.doc["cases"]}

    def verify(self, name):
        case = self.cases[name]
        return task_credential.verify(
            case["token"], tuple(self.doc["trusted"]), now=case["now"],
            max_lifetime=self.doc["max_lifetime_seconds"], skew=self.doc["skew_seconds"],
        )

    def test_a_project_target_is_read_as_a_project_and_never_as_a_cluster(self):
        for name in PROJECT_TARGET_ACCEPTED:
            with self.subTest(case=name):
                target = self.verify(name).target
                self.assertEqual(task_credential.TaskTarget("proj-a", "", ""), target)
                self.assertTrue(target.is_project)
                self.assertFalse(target.is_cluster)

    def test_a_cluster_target_is_never_a_project(self):
        target = self.verify("valid").target
        self.assertTrue(target.is_cluster)
        self.assertFalse(target.is_project)

    def test_each_other_target_shape_is_refused_by_name(self):
        for name, message in PROJECT_TARGET_REFUSED:
            with self.subTest(case=name):
                self.assertFalse(self.cases[name]["go_ok"])
                with self.assertRaisesRegex(TaskCredentialError, message):
                    self.verify(name)

    def test_the_release_before_refuses_a_project_target(self):
        # Row 19: the readers know the shape one release before anything mints
        # it, and a reader that doesn't know it refuses the whole credential.
        # The release before required every key of TARGET_CLAIMS; with that
        # requirement back, each accepted project-target fixture is refused
        # by the whole verifier.
        original = task_credential.TARGET_REQUIRED
        task_credential.TARGET_REQUIRED = tuple(sorted(task_credential.TARGET_CLAIMS))
        try:
            for name in PROJECT_TARGET_ACCEPTED:
                with self.subTest(case=name):
                    self.assertTrue(self.cases[name]["proxy_ok"])
                    with self.assertRaisesRegex(TaskCredentialError, "has no '(cluster|location)'"):
                        self.verify(name)
        finally:
            task_credential.TARGET_REQUIRED = original


# The fixtures of a namespace target (#3009,
# docs/designs/profile-namespace-bound.md) by name: both verifiers refuse each,
# this one with the refusal named here.
NAMESPACE_TARGET_REFUSED = (
    ("a namespace target", "unknown key 'namespace'"),
    ("a namespace target with no location and no cluster", "unknown key 'namespace'"),
    ("a namespace target with an empty namespace", "unknown key 'namespace'"),
    ("a namespace target with a null namespace", "unknown key 'namespace'"),
    ("a namespace target with a case-variant namespace key", "unknown key 'Namespace'"),
    ("a namespace target with a duplicate namespace key", "key 'namespace' appears twice"),
    ("a namespace target, a builtin schedule trigger naming a script", "unknown key 'namespace'"),
)


class NamespaceTargetTest(unittest.TestCase):
    """A namespace target (#3009): no target key this verifier knows.

    This verifier's half of the state "The proxy or the broker is below A, and
    a bound credential exists" of docs/designs/profile-namespace-bound.md.
    """

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.cases = {c["name"]: c for c in cls.doc["cases"]}

    def test_each_target_with_a_namespace_key_is_refused_by_name(self):
        for name, message in NAMESPACE_TARGET_REFUSED:
            with self.subTest(case=name):
                case = self.cases[name]
                self.assertFalse(case["go_ok"])
                with self.assertRaisesRegex(TaskCredentialError, message):
                    task_credential.verify(
                        case["token"], tuple(self.doc["trusted"]), now=case["now"],
                        max_lifetime=self.doc["max_lifetime_seconds"], skew=self.doc["skew_seconds"],
                    )


class RunClaimsTest(unittest.TestCase):
    """The run claims (#4685, Track 7): read when well formed, refused by name when not."""

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.cases = {case["name"]: case for case in cls.doc["cases"]}

    def verify(self, name):
        case = self.cases[name]
        return task_credential.verify(
            case["token"], tuple(self.doc["trusted"]), case["now"], self.doc["max_lifetime_seconds"], self.doc["skew_seconds"]
        )

    def test_the_accepted_run_claims_are_read_out(self):
        requester = task_credential.TaskRequester("slack", "hmac:0123456789abcdef0123456789abcdef")
        run = task_credential.TaskScheduledRun("user", "kubeagents-system/daily-report")
        for name, want in (
            ("an interactive credential with its requester", (requester, True, None)),
            ("a requester alone", (requester, False, None)),
            ("a scheduled run alone", (None, False, run)),
            ("a user scheduled run with its creator as requester", (requester, False, run)),
            ("run claims minted by taskcred.Mint", (requester, True, None)),
        ):
            with self.subTest(case=name):
                claims = self.verify(name)
                self.assertEqual(want, (claims.requester, claims.interactive, claims.scheduled_run))

    def test_a_requester_never_implies_interactive(self):
        # Independent claims: a requester with no interactive claim reads as
        # not interactive, alone or beside a scheduled run.
        for name in ("a requester alone", "a user scheduled run with its creator as requester"):
            with self.subTest(case=name):
                claims = self.verify(name)
                self.assertIsNotNone(claims.requester)
                self.assertFalse(claims.interactive)

    def test_a_credential_without_run_claims_has_none(self):
        claims = self.verify("valid")
        self.assertEqual((None, False, None), (claims.requester, claims.interactive, claims.scheduled_run))

    def test_each_malformed_run_claim_is_refused_by_name(self):
        for name, pattern in RUN_CLAIM_REFUSED:
            with self.subTest(case=name), self.assertRaisesRegex(TaskCredentialError, pattern):
                self.verify(name)

    def test_a_null_run_claim_is_go_ok_and_proxy_refused(self):
        for name, pattern in (("a null requester", "requester is not an object"), ("a null scheduled run", "scheduled_run is not an object")):
            with self.subTest(case=name):
                self.assertTrue(self.cases[name]["go_ok"])
                self.assertFalse(self.cases[name]["proxy_ok"])
                with self.assertRaisesRegex(TaskCredentialError, pattern):
                    self.verify(name)

    def test_the_combination_rules_stand_on_their_own(self):
        # _run_claims directly, so each rule is seen refusing without the
        # shape checks or another rule refusing first.
        requester = {"backend": "slack", "subject": "hmac:0123456789abcdef0123456789abcdef"}
        run = {"origin": "user", "schedule": "ns/daily"}
        trigger = task_credential.TaskTrigger("schedule/a", "builtin", "a")
        for nats, trig, pattern in (
            ({"tier": "read", "interactive": True}, None, "names no requester"),
            ({"tier": "read", "requester": requester, "interactive": True}, trigger, "interactive and names a trigger"),
            ({"tier": "read", "requester": requester, "interactive": True, "scheduled_run": run}, None, "interactive and names a scheduled run"),
            ({"tier": "read", "scheduled_run": run}, trigger, "both a scheduled run and a trigger"),
            ({"tier": "unattended", "requester": requester, "interactive": True}, None, "at tier"),
            ({"tier": "unattended", "scheduled_run": run}, None, "at tier"),
            ({"tier": "read", "requester": requester, "interactive": False}, None, "present and not true"),
        ):
            with self.subTest(nats=nats, trigger=trig), self.assertRaisesRegex(TaskCredentialError, pattern):
                task_credential._run_claims(nats, trig)
        # Controls: requester alone, requester with a scheduled run, at any
        # tier but unattended, with no interactive.
        self.assertEqual(
            (task_credential.TaskRequester(**requester), False, task_credential.TaskScheduledRun(**run)),
            task_credential._run_claims({"tier": "read", "requester": requester, "scheduled_run": run}, None),
        )
        self.assertEqual(
            (task_credential.TaskRequester(**requester), False, None),
            task_credential._run_claims({"tier": "unattended", "requester": requester}, trigger),
        )

    def test_a_report_run_is_no_claim(self):
        # The report run (#7950) was read and never minted; the broker now
        # computes a run's declared-intent record itself. A credential
        # carrying the claim is refused as any unknown key is.
        for name in ("a report run alone", "a null report run", "a claims-only credential with a report run"):
            with self.subTest(case=name), self.assertRaisesRegex(TaskCredentialError, "unknown key 'report_run'"):
                self.verify(name)

    def test_a_verifier_without_the_run_claims_refuses_them(self):
        # The rollout this change exists for: a broker older than the claims
        # refuses a credential carrying one, so readers ship a release before
        # anything mints them.
        original = task_credential.NATS_CLAIMS
        task_credential.NATS_CLAIMS = original - {"requester", "interactive", "scheduled_run"}
        try:
            with self.assertRaisesRegex(TaskCredentialError, "unknown key 'interactive'"):
                self.verify("an interactive credential with its requester")
        finally:
            task_credential.NATS_CLAIMS = original


class StrictnessTest(unittest.TestCase):
    """The checks the fixtures exercise, one at a time, on a re-signed payload."""

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.valid = next(c for c in cls.doc["cases"] if c["name"] == "valid")

    def test_the_header_must_be_v2_nkey(self):
        head = base64.urlsafe_b64encode(json.dumps({"typ": "JWT", "alg": "ed25519"}).encode()).rstrip(b"=").decode()
        _, payload, signature = self.valid["token"].split(".")
        with self.assertRaisesRegex(TaskCredentialError, "header"):
            task_credential.verify(f"{head}.{payload}.{signature}", tuple(self.doc["trusted"]), self.valid["now"], 3600)

    def test_a_v1_header_is_refused_even_with_a_valid_signature(self):
        # Re-signed with the fixture's fixed test seed (0x11 * 32, see
        # proxy_fixtures_test.go), so the signature over header.payload
        # verifies and only the header check refuses it.
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.from_private_bytes(bytes([0x11]) * 32)
        _, payload, _ = self.valid["token"].split(".")
        for header in ({"typ": "JWT", "alg": "ed25519"}, {"typ": "JWS", "alg": "ed25519-nkey"}):
            with self.subTest(header=header):
                head = base64.urlsafe_b64encode(json.dumps(header).encode()).rstrip(b"=").decode()
                signature = base64.urlsafe_b64encode(key.sign(f"{head}.{payload}".encode())).rstrip(b"=").decode()
                with self.assertRaisesRegex(TaskCredentialError, "header"):
                    task_credential.verify(f"{head}.{payload}.{signature}", tuple(self.doc["trusted"]), self.valid["now"], 3600)
        # Control: the same re-signing under the v2 header verifies.
        head = self.valid["token"].split(".")[0]
        signature = base64.urlsafe_b64encode(key.sign(f"{head}.{payload}".encode())).rstrip(b"=").decode()
        task_credential.verify(f"{head}.{payload}.{signature}", tuple(self.doc["trusted"]), self.valid["now"], 3600)

    def test_padding_and_whitespace_are_refused(self):
        token = self.valid["token"]
        for bad in (token + "=", token.replace(".", ".\n", 1), " " + token):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(TaskCredentialError):
                    task_credential.verify(bad, tuple(self.doc["trusted"]), self.valid["now"], 3600)

    def test_a_non_canonical_signature_is_go_ok_and_proxy_refused(self):
        # Go's decoder ignores the signature's unused trailing bits; the
        # proxy re-encodes and refuses. The fixture pins both verdicts, and
        # this pins that the refusal is the canonical-encoding check rather
        # than some earlier one.
        case = next(c for c in self.doc["cases"] if c["name"] == "a non-canonical base64url signature")
        self.assertTrue(case["go_ok"])
        self.assertFalse(case["proxy_ok"])
        with self.assertRaisesRegex(TaskCredentialError, "not canonical base64url"):
            task_credential.verify(case["token"], tuple(self.doc["trusted"]), case["now"], 3600)

    def test_an_oversized_token_is_refused_before_decoding(self):
        with self.assertRaisesRegex(TaskCredentialError, "too long"):
            task_credential.verify("a" * (task_credential.MAX_TOKEN_BYTES + 1), tuple(self.doc["trusted"]), 0, 3600)

    def test_the_verifier_refuses_a_bad_configuration(self):
        token, trusted, now = self.valid["token"], tuple(self.doc["trusted"]), self.valid["now"]
        for kwargs in (
            {"trusted": ()},
            {"trusted": trusted * 3},
            {"trusted": ("CNOTAKEY",)},
            {"max_lifetime": 0},
            {"skew": -1},
        ):
            with self.subTest(kwargs=kwargs):
                args = {"trusted": trusted, "now": now, "max_lifetime": 3600, "skew": 30, **kwargs}
                with self.assertRaises(TaskCredentialError):
                    task_credential.verify(token, args["trusted"], args["now"], args["max_lifetime"], args["skew"])


class KeyDecodingTest(unittest.TestCase):
    def test_the_fixture_keys_decode(self):
        doc = load_fixtures()
        for key in (*doc["trusted"], doc["untrusted"]):
            self.assertEqual(32, len(task_credential.decode_cluster_public_key(key)))

    def test_a_flipped_character_fails_the_checksum(self):
        key = load_fixtures()["trusted"][0]
        flipped = key[:10] + ("A" if key[10] != "A" else "B") + key[11:]
        with self.assertRaisesRegex(TaskCredentialError, "checksum|cluster"):
            task_credential.decode_cluster_public_key(flipped)

    def test_another_key_type_is_refused(self):
        # An account key (A...) with a valid checksum: the right length and
        # alphabet, the wrong prefix.
        raw = bytes([0 << 3]) + bytes(32)
        crc = task_credential._crc16_xmodem(raw).to_bytes(2, "little")
        account = base64.b32encode(raw + crc).decode().rstrip("=")
        self.assertEqual(56, len(account))
        with self.assertRaisesRegex(TaskCredentialError, "cluster"):
            task_credential.decode_cluster_public_key(account)

    def test_the_key_list_is_one_or_two_keys(self):
        doc = load_fixtures()
        one, two = doc["trusted"][0], doc["untrusted"]
        self.assertEqual((), task_credential.parse_trusted_keys(""))
        self.assertEqual((one,), task_credential.parse_trusted_keys(f" {one} "))
        self.assertEqual((one, two), task_credential.parse_trusted_keys(f"{one},{two}"))
        for bad in (f"{one},", f"{one},{one}", f"{one},{two},{one}", "nope", f"{one},{two},C" + "A" * 55):
            with self.subTest(bad=bad[:30]):
                with self.assertRaises(TaskCredentialError):
                    task_credential.parse_trusted_keys(bad)

    def test_a_trusted_key_is_an_ed25519_cluster_key_only(self):
        # Go (nkeys v0.5) also takes an ML-DSA cluster key: `CPQ2`, `CPQ3` or `CPQ5`, then
        # 2108, 3132 or 4156 characters in all. This verifier refuses the key and a list with it.
        one = load_fixtures()["trusted"][0]
        for prefix, length in (("CPQ2", 2108), ("CPQ3", 3132), ("CPQ5", 4156)):
            long_key = prefix + "A" * (length - len(prefix))
            with self.subTest(prefix=prefix):
                with self.assertRaisesRegex(TaskCredentialError, "wrong length"):
                    task_credential.decode_cluster_public_key(long_key)
                for keys in (long_key, f"{one},{long_key}"):
                    with self.assertRaises(TaskCredentialError):
                        task_credential.parse_trusted_keys(keys)


class LifetimeTest(unittest.TestCase):
    def test_go_durations(self):
        for raw, seconds in (("6h0m0s", 21600), ("21600s", 21600), ("1h30m", 5400), ("1.5h", 5400), ("90m", 5400), ("500ms", 0.5)):
            with self.subTest(raw=raw):
                self.assertAlmostEqual(seconds, task_credential.parse_go_duration(raw))

    def test_the_lifetime_setting(self):
        self.assertEqual(task_credential.DEFAULT_MAX_LIFETIME_SECONDS, task_credential.max_lifetime_from_env(None))
        self.assertEqual(task_credential.DEFAULT_MAX_LIFETIME_SECONDS, task_credential.max_lifetime_from_env("  "))
        self.assertEqual(3600, task_credential.max_lifetime_from_env("1h"))
        for bad in ("6", "-1h", "0s", "169h", "1d", "h"):
            with self.subTest(bad=bad):
                with self.assertRaises(TaskCredentialError):
                    task_credential.max_lifetime_from_env(bad)


class IdentityMapTest(unittest.TestCase):
    SA = "system:serviceaccount:kubeagents-profiles:agentprofile-auditor-read"

    def test_a_rendered_map_parses(self):
        identities = task_credential.parse_identity_map(json.dumps({self.SA: {"profile": "auditor", "tier": "read"}}))
        self.assertEqual(task_credential.ProfileIdentity("auditor", "read"), identities[self.SA])
        self.assertEqual({}, task_credential.parse_identity_map(""))

    def test_a_malformed_map_is_refused(self):
        for raw in (
            "[]",
            json.dumps({"auditor": {"profile": "auditor", "tier": "read"}}),
            json.dumps({self.SA: {"profile": "auditor"}}),
            json.dumps({self.SA: {"profile": "auditor", "tier": "read", "extra": "x"}}),
            json.dumps({self.SA: {"profile": "Auditor", "tier": "read"}}),
            '{"%s": {"profile": "a", "tier": "read"}, "%s": {"profile": "b", "tier": "read"}}' % (self.SA, self.SA),
        ):
            with self.subTest(raw=raw[:60]):
                with self.assertRaises(TaskCredentialError):
                    task_credential.parse_identity_map(raw)


class BindingTest(unittest.TestCase):
    SA = "system:serviceaccount:kubeagents-profiles:agentprofile-auditor-read"

    def setUp(self):
        doc = load_fixtures()
        valid = next(c for c in doc["cases"] if c["name"] == "valid")
        self.claims = task_credential.verify(valid["token"], tuple(doc["trusted"]), valid["now"], 3600)
        self.identities = {self.SA: task_credential.ProfileIdentity("auditor", "read")}

    def bind(self, **overrides):
        args = {
            "workload": self.SA,
            "pod": "auditor-read-x7k2p",
            "pod_uid": "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0",
            "identities": self.identities,
            **overrides,
        }
        task_credential.bind(self.claims, **args)

    def test_the_attested_pod_binds(self):
        self.bind()

    def test_another_pod_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "another pod$"):
            self.bind(pod="auditor-read-other")

    def test_no_attested_pod_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "another pod$"):
            self.bind(pod="")

    def test_another_pod_uid_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "pod UID"):
            self.bind(pod_uid="11111111-2222-3333-4444-555555555555")

    def test_no_attested_pod_uid_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "pod UID"):
            self.bind(pod_uid="")

    def test_another_profile_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "profile"):
            self.bind(identities={self.SA: task_credential.ProfileIdentity("other", "read")})

    def test_another_tier_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "tier"):
            self.bind(identities={self.SA: task_credential.ProfileIdentity("auditor", "unattended")})

    def test_an_unmapped_service_account_is_refused(self):
        with self.assertRaisesRegex(TaskCredentialError, "no profile identity"):
            self.bind(workload="system:serviceaccount:kubeagents-profiles:someone-else")


if __name__ == "__main__":
    unittest.main()


# The claims-only fixtures (#5624) by name: a proxy credential with no target
# that carries a requester and interactive and nothing else.
CLAIMS_ONLY_ACCEPTED = (
    "a claims-only credential: a requester, interactive, no target",
    "a claims-only credential at a custom tier",
    "a claims-only credential minted by taskcred.Mint",
)
CLAIMS_ONLY_REFUSED = (
    ("no target, a requester and no interactive", "names no target"),
    ("no target, interactive and no requester", "interactive and names no requester"),
    ("no target, a scheduled run and its requester", "names no target"),
    ("a claims-only credential with a permit", "names no target"),
    ("a claims-only credential with a trigger", "interactive and names a trigger"),
    ("a claims-only credential with a scheduled run", "interactive and names a scheduled run"),
    ("a claims-only credential at the report tier", "at tier 'unattended'"),
    ("a claims-only credential at the report tier with a trigger", "interactive and names a trigger"),
    ("a claims-only credential on the nats audience", "may appear only on"),
)


REPO_READ_ACCEPTED = (
    "a repository-read credential: repo_read, no target",
    "a repository-read credential at a custom tier",
    "a repository-read credential with a requester",
    "a repository-read credential minted by taskcred.Mint",
)
REPO_READ_REFUSED = (
    ("a repository-read credential with a write permit", "carries a permit"),
    ("a repository-read credential with the unattended write permit", "needs a builtin schedule trigger"),
    ("a repository-read credential with a trigger", "names a trigger"),
    ("a repository-read credential with interactive", "is interactive"),
    ("a repository-read credential with a scheduled run", "names a scheduled run"),
    ("a repository-read credential with a report run", "unknown key 'report_run'"),
    ("a repository-read credential at the report tier", "at tier 'unattended'"),
    ("a repository-read credential at the report tier with a trigger", "names a trigger"),
    ("a repository-read credential with a target", "names a target"),
    ("repo_read false", "present and not true"),
    ("repo_read null", "present and not true"),
    ("repo_read as a string", "present and not true"),
    ("repo_read as a number", "present and not true"),
    ("a case-variant repo_read claim", ""),
    ("a camelCase repoRead claim", ""),
    ("a duplicate repo_read", ""),
    ("a repository-read credential on the nats audience", "may appear only on"),
    ("a claims-only credential claiming repo_read", "is interactive"),
)


class RepoReadTest(unittest.TestCase):
    """The repository-read credential (#8290): accepted in its one shape, never with a permit."""

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.cases = {case["name"]: case for case in cls.doc["cases"]}

    def verify(self, name):
        case = self.cases[name]
        return task_credential.verify(
            case["token"], tuple(self.doc["trusted"]), case["now"], self.doc["max_lifetime_seconds"], self.doc["skew_seconds"]
        )

    def test_a_repo_read_credential_is_accepted_and_is_no_other_shape(self):
        for name in REPO_READ_ACCEPTED:
            with self.subTest(case=name):
                self.assertTrue(self.cases[name]["go_ok"] and self.cases[name]["proxy_ok"])
                claims = self.verify(name)
                self.assertIsNone(claims.target)
                self.assertTrue(claims.repo_read and claims.repo_read_only)
                self.assertFalse(claims.permits)
                self.assertFalse(claims.claims_only or claims.report_only)

    def test_each_other_repo_read_shape_is_refused_by_name(self):
        for name, pattern in REPO_READ_REFUSED:
            with self.subTest(case=name):
                self.assertFalse(self.cases[name]["go_ok"])
                with self.assertRaisesRegex(TaskCredentialError, pattern):
                    self.verify(name)

    def test_the_property_states_the_whole_shape(self):
        # On TaskClaims directly, so each condition of repo_read_only is seen
        # on its own, without the verifier refusing first.
        requester = task_credential.TaskRequester("slack", "hmac:0123456789abcdef0123456789abcdef")
        trigger = task_credential.TaskTrigger("schedule/a", "builtin", "a")
        run = task_credential.TaskScheduledRun("user", "ns/daily")
        target = task_credential.TaskTarget("proj-a", "us-central1", "cluster-a")
        base = task_credential.TaskClaims(
            task="task-1", profile="auditor", tier="read", pod="auditor-read-x7k2p",
            pod_uid="0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", expires=2, issued_at=1, jti="j", issuer="i",
            target=None, repo_read=True,
        )
        self.assertTrue(base.repo_read_only)
        self.assertTrue(replace(base, requester=requester).repo_read_only)
        for name, edit in (
            ("no repo_read", {"repo_read": False}),
            ("a target", {"target": target}),
            ("a permit", {"permits": frozenset({task_credential.PERMIT_VCS_PROPOSAL_CREATE})}),
            ("a trigger", {"trigger": trigger}),
            ("interactive", {"requester": requester, "interactive": True}),
            ("a scheduled run", {"scheduled_run": run}),
            ("the report tier", {"tier": task_credential.REPORT_TIER}),
        ):
            with self.subTest(edit=name):
                self.assertFalse(replace(base, **edit).repo_read_only)
        # A report-tier credential with a trigger and repo_read is not a
        # report credential either.
        self.assertFalse(replace(base, tier=task_credential.REPORT_TIER, trigger=trigger).report_only)


# The audit-report-read fixtures (docs/designs/platform-as-profile-persona.md
# row 12) by name: the two that both verifiers take, and each other shape
# with a text of its refusal (empty where the refusal is the one of an
# unknown or doubled key). No case is minted by taskcred.Mint: Mint refuses
# the claim in this release.
AUDIT_REPORT_READ_ACCEPTED = (
    "an audit-report-read credential: audit_report_read, no target",
    "an audit-report-read credential with a requester",
)
AUDIT_REPORT_READ_REFUSED = (
    ("an audit-report-read credential at a custom tier", "is not at tier 'read'"),
    ("an audit-report-read credential at the report tier", "is not at tier 'read'"),
    ("an audit-report-read credential at the report tier with a trigger", "names a trigger"),
    ("an audit-report-read credential with a write permit", "carries a permit"),
    ("an audit-report-read credential with the unattended write permit", "needs a builtin schedule trigger"),
    ("an audit-report-read credential with a trigger", "names a trigger"),
    ("an audit-report-read credential with interactive", "is interactive"),
    ("an audit-report-read credential with a scheduled run", "names a scheduled run"),
    ("an audit-report-read credential with a report run", "unknown key 'report_run'"),
    ("an audit-report-read credential with a child script", "names both a child script and audit_report_read"),
    ("an audit-report-read credential claiming repo_read", "claims repo_read"),
    ("an audit-report-read credential with a target", "names a target"),
    ("a project target with audit_report_read", "names a target"),
    ("audit_report_read false", "present and not true"),
    ("audit_report_read null", "present and not true"),
    ("audit_report_read as a string", "present and not true"),
    ("audit_report_read as a number", "present and not true"),
    ("a case-variant audit_report_read claim", ""),
    ("a camelCase auditReportRead claim", ""),
    ("a duplicate audit_report_read", ""),
    ("an audit-report-read credential on the nats audience", "may appear only on"),
)


class AuditReportReadTest(unittest.TestCase):
    """The audit-report-read credential: accepted in its one shape, with no target and never a permit."""

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.cases = {case["name"]: case for case in cls.doc["cases"]}

    def verify(self, name):
        case = self.cases[name]
        return task_credential.verify(
            case["token"], tuple(self.doc["trusted"]), case["now"], self.doc["max_lifetime_seconds"], self.doc["skew_seconds"]
        )

    def test_an_audit_report_read_credential_is_accepted_and_is_no_other_shape(self):
        for name in AUDIT_REPORT_READ_ACCEPTED:
            with self.subTest(case=name):
                self.assertTrue(self.cases[name]["go_ok"] and self.cases[name]["proxy_ok"])
                claims = self.verify(name)
                self.assertIsNone(claims.target)
                self.assertTrue(claims.audit_report_read and claims.audit_report_read_only)
                self.assertEqual(task_credential.AUDIT_REPORT_READ_TIER, claims.tier)
                self.assertFalse(claims.permits)
                self.assertIsNone(claims.trigger)
                self.assertFalse(claims.claims_only or claims.report_only or claims.repo_read_only)

    def test_each_other_audit_report_read_shape_is_refused_by_name(self):
        for name, pattern in AUDIT_REPORT_READ_REFUSED:
            with self.subTest(case=name):
                self.assertFalse(self.cases[name]["go_ok"])
                self.assertFalse(self.cases[name]["proxy_ok"])
                with self.assertRaisesRegex(TaskCredentialError, pattern):
                    self.verify(name)

    def test_no_credential_of_another_shape_reads_as_one(self):
        # The old shapes show no change: none claims audit_report_read, and
        # none is an audit-report-read credential.
        seen = 0
        for case in self.doc["cases"]:
            if not case["proxy_ok"] or case["name"] in AUDIT_REPORT_READ_ACCEPTED:
                continue
            with self.subTest(case=case["name"]):
                claims = self.verify(case["name"])
                self.assertFalse(claims.audit_report_read)
                self.assertFalse(claims.audit_report_read_only)
                seen += 1
        # The file has more than 30 accepted cases of the other shapes; a
        # loop that sees few of them shows nothing.
        self.assertGreater(seen, 30)

    def test_a_verifier_without_the_claim_refuses_it(self):
        # A term of the credential: a verifier that does not know the claim
        # refuses it. A broker of the release before this one has no
        # audit_report_read in NATS_CLAIMS, and it refuses the whole
        # credential, rather than reading it without the claim.
        original = task_credential.NATS_CLAIMS
        task_credential.NATS_CLAIMS = original - {"audit_report_read"}
        try:
            for name in AUDIT_REPORT_READ_ACCEPTED:
                with self.subTest(case=name), self.assertRaisesRegex(TaskCredentialError, "unknown key 'audit_report_read'"):
                    self.verify(name)
        finally:
            task_credential.NATS_CLAIMS = original
        # And each verifier refuses a claim that neither knows.
        self.assertFalse(self.cases["an unknown nats claim"]["go_ok"])
        with self.assertRaisesRegex(TaskCredentialError, "unknown key"):
            self.verify("an unknown nats claim")

    def test_the_property_states_the_whole_shape(self):
        # On TaskClaims directly, so each condition of audit_report_read_only
        # is seen on its own, without the verifier refusing first.
        requester = task_credential.TaskRequester("slack", "hmac:0123456789abcdef0123456789abcdef")
        trigger = task_credential.TaskTrigger("schedule/a", "builtin", "a")
        run = task_credential.TaskScheduledRun("user", "ns/daily")
        target = task_credential.TaskTarget("proj-a", "us-central1", "cluster-a")
        base = task_credential.TaskClaims(
            task="task-1", profile="auditor", tier="read", pod="auditor-read-x7k2p",
            pod_uid="0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", expires=2, issued_at=1, jti="j", issuer="i",
            target=None, audit_report_read=True,
        )
        self.assertTrue(base.audit_report_read_only)
        self.assertTrue(replace(base, requester=requester).audit_report_read_only)
        for name, edit in (
            ("no audit_report_read", {"audit_report_read": False}),
            ("a target", {"target": target}),
            ("a project target", {"target": task_credential.TaskTarget("proj-a", "", "")}),
            ("a permit", {"permits": frozenset({task_credential.PERMIT_VCS_PROPOSAL_CREATE})}),
            ("a trigger", {"trigger": trigger}),
            ("interactive", {"requester": requester, "interactive": True}),
            ("a scheduled run", {"scheduled_run": run}),
            ("a child script", {"child_script": "drift-record"}),
            ("repo_read", {"repo_read": True}),
            ("a custom tier", {"tier": "nightly"}),
            ("the report tier", {"tier": task_credential.REPORT_TIER}),
        ):
            with self.subTest(edit=name):
                self.assertFalse(replace(base, **edit).audit_report_read_only)
        # The claim beside another shape makes that shape none too: no reader
        # takes such a credential for a report, claims-only or
        # repository-read one.
        self.assertFalse(replace(base, tier=task_credential.REPORT_TIER, trigger=trigger).report_only)
        self.assertFalse(replace(base, requester=requester, interactive=True).claims_only)
        self.assertFalse(replace(base, repo_read=True).repo_read_only)


class ClaimsOnlyTest(unittest.TestCase):
    """The claims-only credential (#5624): accepted in its one shape, never a report credential."""

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.cases = {case["name"]: case for case in cls.doc["cases"]}

    def verify(self, name):
        case = self.cases[name]
        return task_credential.verify(
            case["token"], tuple(self.doc["trusted"]), case["now"], self.doc["max_lifetime_seconds"], self.doc["skew_seconds"]
        )

    def test_a_claims_only_credential_is_accepted_and_is_not_a_report_credential(self):
        requester = task_credential.TaskRequester("slack", "hmac:0123456789abcdef0123456789abcdef")
        for name in CLAIMS_ONLY_ACCEPTED:
            with self.subTest(case=name):
                self.assertTrue(self.cases[name]["go_ok"] and self.cases[name]["proxy_ok"])
                claims = self.verify(name)
                self.assertIsNone(claims.target)
                self.assertEqual((requester, True), (claims.requester, claims.interactive))
                self.assertTrue(claims.claims_only)
                self.assertFalse(claims.report_only)

    def test_each_other_targetless_run_claim_shape_is_refused_by_name(self):
        for name, pattern in CLAIMS_ONLY_REFUSED:
            with self.subTest(case=name):
                self.assertFalse(self.cases[name]["go_ok"])
                with self.assertRaisesRegex(TaskCredentialError, pattern):
                    self.verify(name)

    def test_the_report_credential_is_still_report_only(self):
        for name in (
            "a report credential: unattended, a builtin schedule trigger, no target",
            "a report credential: unattended, a collector trigger, no target",
            "the unattended permit on a report credential",
        ):
            with self.subTest(case=name):
                claims = self.verify(name)
                self.assertTrue(claims.report_only)
                self.assertFalse(claims.claims_only)

    def test_the_properties_state_the_whole_shape(self):
        # On TaskClaims directly, so each condition of claims_only and
        # report_only is seen on its own, without the verifier refusing first.
        requester = task_credential.TaskRequester("slack", "hmac:0123456789abcdef0123456789abcdef")
        trigger = task_credential.TaskTrigger("schedule/a", "builtin", "a")
        run = task_credential.TaskScheduledRun("user", "ns/daily")
        target = task_credential.TaskTarget("proj-a", "us-central1", "cluster-a")
        base = task_credential.TaskClaims(
            task="task-1", profile="auditor", tier="read", pod="auditor-read-x7k2p",
            pod_uid="0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", expires=2, issued_at=1, jti="j", issuer="i",
            target=None, requester=requester, interactive=True,
        )
        self.assertTrue(base.claims_only)
        self.assertFalse(base.report_only)
        for name, edit in (
            ("a target", {"target": target}),
            ("no requester", {"requester": None}),
            ("not interactive", {"interactive": False}),
            ("a permit", {"permits": frozenset({task_credential.PERMIT_VCS_PROPOSAL_CREATE})}),
            ("a trigger", {"trigger": trigger}),
            ("a scheduled run", {"scheduled_run": run}),
            ("the report tier", {"tier": task_credential.REPORT_TIER}),
        ):
            with self.subTest(edit=name):
                self.assertFalse(replace(base, **edit).claims_only)
        report = replace(base, tier=task_credential.REPORT_TIER, trigger=trigger, requester=None, interactive=False)
        self.assertTrue(report.report_only)
        for name, edit in (
            ("a target", {"target": target}),
            ("no trigger", {"trigger": None}),
            ("the read tier", {"tier": "read"}),
        ):
            with self.subTest(edit=name):
                self.assertFalse(replace(report, **edit).report_only)


# The fixtures' signing key, taskcred's fixtureKey(t, 0x11): a raw Ed25519 seed
# of 32 0x11 bytes. Re-signing a fixture with it after an edit makes a token
# the file's trusted key verifies, for a shape the Go minter makes only with a
# tiers table it reads from its own config.
FIXTURE_SEED = bytes([0x11]) * 32
REPORT_FIXTURE = "a report credential: unattended, a builtin schedule trigger, no target"
INTERACTIVE_FIXTURE = "an interactive credential with its requester"
SCHEDULED_RUN_FIXTURE = "a scheduled run alone"
CLAIMS_ONLY_CUSTOM_FIXTURE = "a claims-only credential at a custom tier"
REPO_READ_CUSTOM_FIXTURE = "a repository-read credential at a custom tier"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def resigned(token: str, **nats_edits) -> str:
    """token with its nats claims edited, signed again with FIXTURE_SEED."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    header, payload, _ = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["nats"].update(nats_edits)
    body = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signature = Ed25519PrivateKey.from_private_bytes(FIXTURE_SEED).sign(f"{header}.{body}".encode("ascii"))
    return f"{header}.{body}.{_b64url(signature)}"


class ReportCredentialModeTest(unittest.TestCase):
    """The report credential and its negative guards key on the tier's mode.

    The mode comes from the tiers file A2A_TIERS_FILE names (tier_modes):
    a custom tier in unattended mode carries a report credential, and none
    of the shapes kept off the unattended tier; a tier the file doesn't
    define in that mode is treated as before.
    """

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.cases = {case["name"]: case for case in cls.doc["cases"]}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tiers_file = os.path.join(directory.name, "tiers.json")
        env = patch.dict(os.environ, {"A2A_TIERS_FILE": self.tiers_file})
        env.start()
        self.addCleanup(env.stop)

    def write_tiers(self, content: str) -> None:
        tmp = self.tiers_file + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, self.tiers_file)

    def define(self, *definitions: tuple[str, str]) -> None:
        self.write_tiers(json.dumps({"tiers": [{"name": n, "mode": m} for n, m in definitions]}))

    def verify(self, token: str, now: int | None = None):
        return task_credential.verify(
            token, tuple(self.doc["trusted"]), now if now is not None else self.cases[REPORT_FIXTURE]["now"],
            self.doc["max_lifetime_seconds"], self.doc["skew_seconds"],
        )

    def at(self, fixture: str, tier: str) -> str:
        return resigned(self.cases[fixture]["token"], tier=tier)

    def test_the_resigned_fixture_still_verifies(self):
        # The re-signing helper itself: an unedited re-sign is accepted, so a
        # refusal below is the edit's, not the signature's.
        claims = self.verify(self.at(REPORT_FIXTURE, "unattended"))
        self.assertTrue(claims.report_only)

    def test_a_custom_unattended_mode_tier_carries_a_report_credential(self):
        self.define(("nightly", "unattended"))
        claims = self.verify(self.at(REPORT_FIXTURE, "nightly"))
        self.assertEqual("nightly", claims.tier)
        self.assertIsNone(claims.target)
        self.assertTrue(claims.report_only)
        self.assertFalse(claims.claims_only or claims.repo_read_only)

    def test_a_tier_not_known_to_be_unattended_carries_none(self):
        for name, definitions, tier in (
            ("an unknown tier", [("nightly", "unattended")], "weekly"),
            ("a custom interactive tier", [("oncall", "interactive")], "oncall"),
            ("a redefined built-in", [("read", "unattended")], "read"),
            ("a bad mode", [("nightly", "batch")], "nightly"),
            ("a repeated definition", [("nightly", "interactive"), ("nightly", "unattended")], "nightly"),
            ("a skipped first definition", [("nightly", "Unattended"), ("nightly", "unattended")], "nightly"),
            ("a legacy tier", [("platform", "unattended")], "platform"),
        ):
            with self.subTest(case=name):
                self.define(*definitions)
                with self.assertRaisesRegex(TaskCredentialError, "names no target"):
                    self.verify(self.at(REPORT_FIXTURE, tier))

    def test_a_missing_or_unusable_file_admits_the_built_in_tier_alone(self):
        for name, write in (
            ("missing", None),
            ("not JSON", "tiers: [nightly]"),
            ("an unknown field", '{"tiers":[{"name":"nightly","mode":"unattended"}],"x":1}'),
            ("trailing data", '{"tiers":[{"name":"nightly","mode":"unattended"}]}{}'),
        ):
            with self.subTest(file=name):
                if os.path.exists(self.tiers_file):
                    os.remove(self.tiers_file)
                if write is not None:
                    self.write_tiers(write)
                self.assertTrue(self.verify(self.at(REPORT_FIXTURE, "unattended")).report_only)
                with self.assertRaisesRegex(TaskCredentialError, "names no target"):
                    self.verify(self.at(REPORT_FIXTURE, "nightly"))
        with patch.dict(os.environ, {"A2A_TIERS_FILE": ""}):
            self.assertTrue(self.verify(self.at(REPORT_FIXTURE, "unattended")).report_only)
            with self.assertRaisesRegex(TaskCredentialError, "names no target"):
                self.verify(self.at(REPORT_FIXTURE, "nightly"))

    def test_the_negative_guards_refuse_a_custom_unattended_mode_tier(self):
        self.define(("nightly", "unattended"))
        claims_only = self.cases[CLAIMS_ONLY_CUSTOM_FIXTURE]
        repo_read = self.cases[REPO_READ_CUSTOM_FIXTURE]
        for name, token, now, pattern in (
            # Interactive, so the run-claims guard refuses it before the
            # targetless check; claims_only's own guard is the property test's.
            ("claims-only", claims_only["token"], claims_only["now"], "interactive or names a scheduled run at tier 'nightly'"),
            ("repository-read", repo_read["token"], repo_read["now"], "repository-read task credential is at tier 'nightly'"),
            ("interactive", self.at(INTERACTIVE_FIXTURE, "nightly"), None, "interactive or names a scheduled run at tier 'nightly'"),
            ("a scheduled run", self.at(SCHEDULED_RUN_FIXTURE, "nightly"), None, "interactive or names a scheduled run at tier 'nightly'"),
        ):
            with self.subTest(shape=name), self.assertRaisesRegex(TaskCredentialError, pattern):
                self.verify(token, now)

    def test_the_negative_guards_let_other_tiers_through_as_before(self):
        # A custom interactive tier, and a tier with no known mode, pass every
        # guard as any custom tier did before the mode was read.
        claims_only = self.cases[CLAIMS_ONLY_CUSTOM_FIXTURE]
        repo_read = self.cases[REPO_READ_CUSTOM_FIXTURE]
        for definitions in ([("nightly", "interactive")], [("weekly", "unattended")]):
            with self.subTest(file=definitions):
                self.define(*definitions)
                self.assertTrue(self.verify(claims_only["token"], claims_only["now"]).claims_only)
                self.assertTrue(self.verify(repo_read["token"], repo_read["now"]).repo_read_only)
                self.assertTrue(self.verify(self.at(INTERACTIVE_FIXTURE, "nightly")).interactive)
                self.assertIsNotNone(self.verify(self.at(SCHEDULED_RUN_FIXTURE, "nightly")).scheduled_run)

    def test_the_properties_read_the_mode(self):
        # On TaskClaims directly, so each property's tier condition is seen
        # without the verifier refusing first.
        self.define(("nightly", "unattended"), ("oncall", "interactive"))
        requester = task_credential.TaskRequester("slack", "hmac:0123456789abcdef0123456789abcdef")
        trigger = task_credential.TaskTrigger("schedule/a", "builtin", "a")
        base = task_credential.TaskClaims(
            task="task-1", profile="auditor", tier="read", pod="auditor-read-x7k2p",
            pod_uid="0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", expires=2, issued_at=1, jti="j", issuer="i",
            target=None,
        )
        report = replace(base, trigger=trigger)
        claims_only = replace(base, requester=requester, interactive=True)
        repo_read = replace(base, repo_read=True)
        for tier, want_report, want_other in (
            ("unattended", True, False),
            ("nightly", True, False),
            ("oncall", False, True),
            ("weekly", False, True),
            ("read", False, True),
        ):
            with self.subTest(tier=tier):
                self.assertEqual(want_report, replace(report, tier=tier).report_only)
                self.assertEqual(want_other, replace(claims_only, tier=tier).claims_only)
                self.assertEqual(want_other, replace(repo_read, tier=tier).repo_read_only)

    def test_one_credential_is_classified_once_whatever_the_file_does_next(self):
        # Every check in one request reads the same answer: the tier's mode is
        # read when the claims are built, not on each property read, so a
        # tiers file swapped mid-request can't turn an admitted report
        # credential into a full task at a later gate.
        self.define(("nightly", "unattended"))
        trigger = task_credential.TaskTrigger("schedule/a", "builtin", "a")
        report = task_credential.TaskClaims(
            task="task-1", profile="auditor", tier="nightly", pod="auditor-nightly-x7k2p",
            pod_uid="0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", expires=2, issued_at=1, jti="j", issuer="i",
            target=None, trigger=trigger,
        )
        requester = task_credential.TaskRequester("slack", "hmac:0123456789abcdef0123456789abcdef")
        claims_only = replace(report, trigger=None, requester=requester, interactive=True)
        repo_read = replace(report, trigger=None, repo_read=True)
        # At an unattended-mode tier the guards keep both shapes off.
        self.assertFalse(claims_only.claims_only)
        self.assertFalse(repo_read.repo_read_only)
        self.assertTrue(report.report_only)
        with patch.object(task_credential.tier_modes, "tier_mode", side_effect=AssertionError("re-read")):
            self.assertTrue(report.report_only)
            self.assertFalse(report.claims_only)
            self.assertFalse(report.repo_read_only)
        self.define(("nightly", "interactive"))
        self.assertTrue(report.report_only, "the same claims, the same answer")
        self.assertFalse(claims_only.claims_only, "the guard keeps its answer too")
        self.assertFalse(repo_read.repo_read_only, "the guard keeps its answer too")
        # Claims built after the change, or rebuilt with another tier, read it.
        self.assertFalse(replace(report, tier="nightly").report_only)
        self.assertFalse(replace(report, tier="oncall").report_only)


class AuditReportReadTierModeTest(unittest.TestCase):
    """The audit-report-read credential stays at the tier ``read``, whatever the tiers file says.

    The tiers file A2A_TIERS_FILE names gives a custom tier a mode
    (tier_modes). Here it defines one custom tier of each mode. A credential
    with the claim is refused at each of the two tiers, and the same
    credential at ``read`` is accepted: the shape reads the name of the tier.
    """

    @classmethod
    def setUpClass(cls):
        cls.doc = load_fixtures()
        cls.case = {case["name"]: case for case in cls.doc["cases"]}[AUDIT_REPORT_READ_ACCEPTED[0]]

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tiers_file = os.path.join(directory.name, "tiers.json")
        with open(tiers_file, "w", encoding="utf-8") as f:
            json.dump({"tiers": [{"name": "oncall", "mode": "interactive"}, {"name": "nightly", "mode": "unattended"}]}, f)
        env = patch.dict(os.environ, {"A2A_TIERS_FILE": tiers_file})
        env.start()
        self.addCleanup(env.stop)

    def verify(self, tier: str):
        return task_credential.verify(
            resigned(self.case["token"], tier=tier), tuple(self.doc["trusted"]), self.case["now"],
            self.doc["max_lifetime_seconds"], self.doc["skew_seconds"],
        )

    def test_the_tiers_file_gives_each_custom_tier_its_mode(self):
        # So the refusals below are at a tier that the file defines, of each mode.
        self.assertEqual("interactive", task_credential.tier_modes.tier_mode("oncall"))
        self.assertEqual("unattended", task_credential.tier_modes.tier_mode("nightly"))
        self.assertTrue(task_credential.unattended("nightly"))
        self.assertFalse(task_credential.unattended("oncall"))

    def test_the_credential_at_read_is_accepted_beside_the_tiers_file(self):
        # The re-signing helper itself: an unedited tier is accepted, so a
        # refusal below is the tier's, not the signature's.
        claims = self.verify(task_credential.AUDIT_REPORT_READ_TIER)
        self.assertTrue(claims.audit_report_read_only)
        self.assertFalse(claims.report_only or claims.claims_only or claims.repo_read_only)

    def test_a_custom_tier_of_each_mode_refuses_the_claim(self):
        for mode, tier in (("interactive", "oncall"), ("unattended", "nightly")):
            with self.subTest(mode=mode), self.assertRaisesRegex(TaskCredentialError, "is not at tier 'read'"):
                self.verify(tier)
