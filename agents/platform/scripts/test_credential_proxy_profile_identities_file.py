"""The profile identity map read from a file the broker follows (#8155).

ProfileIdentities, the authenticator's per-audience caller table and its
per-request profile binding, ProfileTaskGate on a live map, the environment
build_authenticator reads, and the two metrics.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import credential_proxy
import task_credential

FIXTURES = Path(__file__).resolve().parents[3] / "a2a" / "taskcred" / "testdata" / "credential_proxy_fixtures.json"
DOC = json.loads(FIXTURES.read_text(encoding="utf-8"))
VALID = {case["name"]: case for case in DOC["cases"]}["valid"]

PROFILE_SA = "system:serviceaccount:kubeagents-profiles:agentprofile-auditor-read"
OTHER_SA = "system:serviceaccount:kubeagents-profiles:agentprofile-fixer-write"
AGENT = "system:serviceaccount:ns:agent"
POD = "auditor-read-x7k2p"
POD_UID = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
SHELL, CHAT, PROFILE = "aud-shell", "aud-chat", "aud-profile"


def entry(profile="auditor", tier="read"):
    return {"profile": profile, "tier": tier}


def doc(**users):
    return json.dumps(users)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _FileTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "identities.json"
        self.clock = _Clock()

    def write(self, content: str) -> None:
        """Rewrite the file and move its mtime on, so a same-size rewrite is seen."""
        before = self.path.stat().st_mtime_ns if self.path.exists() else 0
        self.path.write_text(content, encoding="utf-8")
        later = max(before + 1_000_000_000, self.path.stat().st_mtime_ns)
        os.utime(self.path, ns=(later, later))

    def source(self) -> credential_proxy.ProfileIdentities:
        return credential_proxy.ProfileIdentities.from_file(str(self.path), clock=self.clock)

    def tick(self, source: credential_proxy.ProfileIdentities) -> None:
        """Past the check interval, and read the map, which checks the file."""
        self.clock.now += credential_proxy.PROFILE_IDENTITIES_CHECK_SECONDS
        source.snapshot()


class ProfileIdentitiesTest(_FileTest):
    def test_follows_the_file(self):
        first = doc(**{PROFILE_SA: entry()})
        self.write(first)
        source = self.source()
        self.assertEqual(frozenset({PROFILE_SA}), source.callers())
        self.assertEqual(task_credential.ProfileIdentity("auditor", "read"), source.current()[PROFILE_SA])
        self.assertEqual((hashlib.sha256(first.encode()).hexdigest(), 0), source.reading())
        self.assertTrue(source.reports_generation)

        second = doc(**{OTHER_SA: entry("fixer", "write")})
        self.write(second)
        self.tick(source)
        self.assertEqual(frozenset({OTHER_SA}), source.callers())
        self.assertEqual(hashlib.sha256(second.encode()).hexdigest(), source.reading()[0])

    def test_checks_at_most_once_per_interval(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        source = self.source()
        self.write(doc(**{OTHER_SA: entry()}))
        self.clock.now += credential_proxy.PROFILE_IDENTITIES_CHECK_SECONDS / 2
        self.assertEqual(frozenset({PROFILE_SA}), source.callers())
        self.clock.now += credential_proxy.PROFILE_IDENTITIES_CHECK_SECONDS / 2
        self.assertEqual(frozenset({OTHER_SA}), source.callers())

    def test_a_bad_file_keeps_the_last_good_map(self):
        good = doc(**{PROFILE_SA: entry()})
        self.write(good)
        source = self.source()
        generation = source.reading()[0]
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            for bad in ("[]", "", "  \n", doc(**{PROFILE_SA: {"profile": ""}})):
                with self.subTest(bad=bad):
                    self.write(bad)
                    self.tick(source)
                    self.tick(source)
                    self.assertEqual(frozenset({PROFILE_SA}), source.callers())
                    self.assertEqual(generation, source.reading()[0])
            self.path.unlink()
            self.tick(source)
            self.assertEqual(frozenset({PROFILE_SA}), source.callers())
        # One per distinct failure, each checked twice: the two blank files fail
        # alike but are different bytes, so they count apart.
        self.assertEqual(5, source.reading()[1])
        self.assertEqual(5, len(logs.records))

        next_good = doc(**{OTHER_SA: entry()})
        self.write(next_good)
        self.tick(source)
        self.assertEqual(frozenset({OTHER_SA}), source.callers())

    def test_a_recovery_to_the_same_bytes_rearms_the_failure_count(self):
        good = doc(**{PROFILE_SA: entry()})
        self.write(good)
        source = self.source()
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            for outage in (1, 2):
                self.path.unlink()
                self.tick(source)
                self.assertEqual(outage, source.reading()[1])
                self.write(good)
                self.tick(source)

    def test_a_scrape_checks_the_file(self):
        """A replica no caller reaches still reports a new map once scraped."""
        self.write(doc(**{PROFILE_SA: entry()}))
        source = self.source()
        second = doc(**{OTHER_SA: entry()})
        self.write(second)
        self.clock.now += credential_proxy.PROFILE_IDENTITIES_CHECK_SECONDS
        self.assertEqual(hashlib.sha256(second.encode()).hexdigest(), source.reading()[0])

    def test_concurrent_readers_see_one_map_or_the_other(self):
        import threading

        first, second = doc(**{PROFILE_SA: entry()}), doc(**{OTHER_SA: entry()})
        self.write(first)
        source = credential_proxy.ProfileIdentities.from_file(str(self.path), check_seconds=0.0)
        seen, stop = set(), threading.Event()

        def read():
            while not stop.is_set():
                snap = source.snapshot()
                seen.add((snap.callers, snap.generation))

        threads = [threading.Thread(target=read) for _ in range(4)]
        for t in threads:
            t.start()
        for content in (second, first, second):
            self.write(content)
        stop.set()
        for t in threads:
            t.join()
        allowed = {
            (frozenset({PROFILE_SA}), hashlib.sha256(first.encode()).hexdigest()),
            (frozenset({OTHER_SA}), hashlib.sha256(second.encode()).hexdigest()),
        }
        self.assertLessEqual(seen, allowed)

    def test_missing_at_startup_is_no_workers_then_loads(self):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            source = self.source()
        self.assertEqual(frozenset(), source.callers())
        self.assertEqual(("", 1), source.reading())
        self.write(doc(**{PROFILE_SA: entry()}))
        self.tick(source)
        self.assertEqual(frozenset({PROFILE_SA}), source.callers())

    def test_a_volume_symlink_swap_is_seen(self):
        def version(name, content):
            (self.dir / name).mkdir()
            (self.dir / name / "identities.json").write_text(content, encoding="utf-8")
            tmp = self.dir / "..data_tmp"
            tmp.symlink_to(name)
            os.replace(tmp, self.dir / "..data")

        version("..v1", doc(**{PROFILE_SA: entry()}))
        self.path.symlink_to(Path("..data") / "identities.json")
        source = self.source()
        # Same length, so only the swap tells them apart.
        version("..v2", doc(**{PROFILE_SA: entry("auditor", "rite")}))
        self.tick(source)
        self.assertEqual("rite", source.current()[PROFILE_SA].tier)

    def test_fixed_and_unconfigured(self):
        fixed = credential_proxy.ProfileIdentities.fixed({PROFILE_SA: task_credential.ProfileIdentity("a", "b")})
        self.assertFalse(fixed.reports_generation)
        self.assertEqual(frozenset({PROFILE_SA}), fixed.callers())
        unconfigured = credential_proxy.ProfileIdentities.unconfigured()
        self.assertTrue(unconfigured.reports_generation)
        self.assertEqual((credential_proxy.PROFILE_GATE_UNCONFIGURED, 0), unconfigured.reading())
        self.assertEqual(frozenset(), unconfigured.callers())


class PinTest(_FileTest):
    """With the operator's hash pinned, only the operator's map loads."""

    def test_only_the_pinned_map_loads(self):
        operators = doc(**{PROFILE_SA: entry()})
        self.write(operators)
        pin = hashlib.sha256(operators.encode()).hexdigest().upper()
        source = credential_proxy.ProfileIdentities.from_file(str(self.path), pin=pin, clock=self.clock)
        self.assertEqual(frozenset({PROFILE_SA}), source.callers())
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.write(doc(**{PROFILE_SA: entry(), OTHER_SA: entry()}))
            self.tick(source)
        self.assertEqual(frozenset({PROFILE_SA}), source.callers())
        self.assertEqual((hashlib.sha256(operators.encode()).hexdigest(), 1), source.reading())
        self.write(operators)
        self.tick(source)
        self.assertEqual(frozenset({PROFILE_SA}), source.callers())

    def test_a_map_that_only_narrows_loads_past_the_pin(self):
        operators = doc(**{PROFILE_SA: entry(), OTHER_SA: entry()})
        self.write(operators)
        pin = hashlib.sha256(operators.encode()).hexdigest()
        source = credential_proxy.ProfileIdentities.from_file(str(self.path), pin=pin, clock=self.clock)
        # Re-scoping a worker is refused, as adding one is.
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            self.write(doc(**{PROFILE_SA: entry(tier="write"), OTHER_SA: entry()}))
            self.tick(source)
        self.assertEqual("read", source.current()[PROFILE_SA].tier)
        # Taking one away loads, so an unbind is not held to the roll.
        narrowed = doc(**{OTHER_SA: entry()})
        self.write(narrowed)
        self.tick(source)
        self.assertEqual(frozenset({OTHER_SA}), source.callers())
        self.assertEqual(hashlib.sha256(narrowed.encode()).hexdigest(), source.reading()[0])
        self.write("{}")
        self.tick(source)
        self.assertEqual(frozenset(), source.callers())

    def test_the_environment_pins_the_file(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        env = {
            **EnvironmentTest.BASE,
            "CREDENTIAL_PROXY_PROFILE_AUDIENCE": PROFILE,
            "CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE": str(self.path),
            "CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256": hashlib.sha256(b"something else").hexdigest(),
        }
        with mock.patch.dict(os.environ, env, clear=True), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            authenticator = credential_proxy.build_authenticator()
        self.assertEqual(frozenset(), authenticator.profile_callers)


class AuthenticatorTest(_FileTest):
    """The per-audience caller table, and the profile binding on every request."""

    def authenticator(self, source, allowed=frozenset({AGENT}), cache_seconds=0.0):
        return credential_proxy.ServiceAccountAuthenticator(
            audience_roles={
                SHELL: credential_proxy.CALLER_ROLE_SHELL,
                CHAT: credential_proxy.CALLER_ROLE_CHAT,
                PROFILE: credential_proxy.CALLER_ROLE_PROFILE,
            },
            allowed_callers=allowed,
            profile_identities=source,
            api_host="10.0.0.1", api_port="443", ca_file="", token_file="/nonexistent",
            cache_seconds=cache_seconds,
        )

    @staticmethod
    def review(username, audience):
        return {"status": {"authenticated": True, "audiences": [audience], "user": {"username": username, "uid": "u"}}}

    def test_a_profile_worker_needs_no_allowed_callers_entry(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        principal = self.authenticator(self.source())._principal_from(self.review(PROFILE_SA, PROFILE))
        self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE, principal.role)

    def test_a_profile_worker_presenting_another_audience_is_refused(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        source = self.source()
        # Named in the allowed callers too, as an older operator renders it.
        for allowed in (frozenset({AGENT}), frozenset({AGENT, PROFILE_SA})):
            for audience in (SHELL, CHAT):
                with self.subTest(allowed=sorted(allowed), audience=audience):
                    with self.assertRaises(credential_proxy.AuthenticationError):
                        self.authenticator(source, allowed)._principal_from(self.review(PROFILE_SA, audience))

    def test_a_caller_outside_the_map_presenting_the_profile_audience_is_refused(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "only for profile callers"):
            self.authenticator(self.source())._principal_from(self.review(AGENT, PROFILE))

    def test_the_allowed_callers_still_bind_every_other_audience(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        with self.assertRaisesRegex(credential_proxy.AuthenticationError, "not permitted"):
            self.authenticator(self.source())._principal_from(self.review(OTHER_SA, SHELL))

    def test_a_reload_binds_a_cached_review(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        source = self.source()
        authn = self.authenticator(source, cache_seconds=600.0)
        headers = {"Authorization": "Bearer t"}
        with mock.patch.object(authn, "_review", side_effect=lambda token: authn._principal_from(self.review(PROFILE_SA, PROFILE))) as review:
            self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE, authn.authenticate(headers).role)
            self.write(doc(**{OTHER_SA: entry()}))
            self.tick(source)
            with self.assertRaisesRegex(credential_proxy.AuthenticationError, "only for profile callers"):
                authn.authenticate(headers)
            self.assertEqual(1, review.call_count, "the refusal must come from the cached review")
            # Named again, the cached review admits it again.
            self.write(doc(**{PROFILE_SA: entry()}))
            self.tick(source)
            self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE, authn.authenticate(headers).role)

    def test_a_reload_that_adds_a_cached_caller_of_another_role_refuses_it(self):
        self.write(doc(**{OTHER_SA: entry()}))
        source = self.source()
        authn = self.authenticator(source, allowed=frozenset({AGENT, PROFILE_SA}), cache_seconds=600.0)
        headers = {"Authorization": "Bearer t"}
        with mock.patch.object(authn, "_review", side_effect=lambda token: authn._principal_from(self.review(PROFILE_SA, SHELL))):
            self.assertEqual(credential_proxy.CALLER_ROLE_SHELL, authn.authenticate(headers).role)
            self.write(doc(**{PROFILE_SA: entry()}))
            self.tick(source)
            with self.assertRaisesRegex(credential_proxy.AuthenticationError, "only the profile audience"):
                authn.authenticate(headers)


class ProfileTaskGateTest(_FileTest):
    def gate(self, source):
        return credential_proxy.ProfileTaskGate(
            trusted=tuple(DOC["trusted"]), identities=source, max_lifetime_raw="1h", clock=lambda: VALID["now"],
        )

    def principal(self, workload=PROFILE_SA):
        return credential_proxy.Principal(workload=workload, role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid=POD_UID)

    def test_the_profile_and_tier_come_from_the_callers_own_entry(self):
        self.write(doc(**{PROFILE_SA: entry("fixer", "write"), OTHER_SA: entry("auditor", "read")}))
        gate = self.gate(self.source())
        # The credential is for auditor/read: another ServiceAccount's entry
        # holding that pair lends it nothing.
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            gate.admit(self.principal(), VALID["token"])

    def test_a_caller_a_reload_removed_is_refused_without_a_credential(self):
        """A reload between authentication and the gate: no taskless profile request."""
        self.write(doc(**{PROFILE_SA: entry()}))
        source = self.source()
        gate = self.gate(source)
        self.assertEqual(self.principal(), gate.admit(self.principal(), None))
        self.write(doc(**{OTHER_SA: entry()}))
        self.tick(source)
        for token in (None, "", "  "):
            with self.subTest(token=token):
                with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "no longer a profile worker"):
                    gate.admit(self.principal(), token)

    def test_the_gate_follows_a_reload(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        source = self.source()
        gate = self.gate(source)
        self.assertIsNotNone(gate.admit(self.principal(), VALID["token"]).task)
        for changed in (doc(**{PROFILE_SA: entry("auditor", "write")}), doc(**{OTHER_SA: entry()})):
            with self.subTest(changed=changed):
                self.write(changed)
                self.tick(source)
                with self.assertRaises(credential_proxy.TaskCredentialRefused):
                    gate.admit(self.principal(), VALID["token"])


class EnvironmentTest(_FileTest):
    BASE = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": AGENT,
        "CREDENTIAL_PROXY_AUDIENCE": SHELL,
        "CREDENTIAL_PROXY_CHAT_AUDIENCE": CHAT,
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
    }

    def build(self, **env):
        with mock.patch.dict(os.environ, {**self.BASE, **env}, clear=True):
            authenticator = credential_proxy.build_authenticator()
            return authenticator, credential_proxy.build_profile_gate(authenticator)

    def test_the_file_is_the_only_source(self):
        self.write(doc(**{PROFILE_SA: entry()}))
        authenticator, gate = self.build(
            CREDENTIAL_PROXY_PROFILE_AUDIENCE=PROFILE,
            CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE=str(self.path),
            # Malformed, and naming another worker: never read with the file set.
            CREDENTIAL_PROXY_PROFILE_IDENTITIES="[]",
            A2A_TASK_SIGNING_PUBLIC_KEYS=DOC["trusted"][0],
        )
        self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE, authenticator.audience_roles[PROFILE])
        self.assertEqual(frozenset({PROFILE_SA}), authenticator.profile_callers)
        self.assertIs(authenticator.profile_source, gate._identities)
        self.assertTrue(authenticator.profile_source.reports_generation)

    def test_without_the_file_the_environment_is_read_as_before(self):
        authenticator, _ = self.build(
            CREDENTIAL_PROXY_PROFILE_AUDIENCE=PROFILE,
            CREDENTIAL_PROXY_PROFILE_IDENTITIES=doc(**{OTHER_SA: entry()}),
        )
        self.assertEqual(frozenset({OTHER_SA}), authenticator.profile_callers)
        self.assertFalse(authenticator.profile_source.reports_generation)

    def test_a_missing_file_starts_with_no_workers(self):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            authenticator, _ = self.build(
                CREDENTIAL_PROXY_PROFILE_AUDIENCE=PROFILE,
                CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE=str(self.dir / "absent.json"),
            )
        self.assertEqual(credential_proxy.CALLER_ROLE_PROFILE, authenticator.audience_roles[PROFILE])
        self.assertEqual(frozenset(), authenticator.profile_callers)

    def test_the_file_without_the_audience_serves_unconfigured(self):
        self.write("not json")
        for env in ({}, {"CREDENTIAL_PROXY_PROFILE_AUDIENCE": SHELL}):
            with self.subTest(env=env):
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    authenticator, gate = self.build(CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE=str(self.path), **env)
                self.assertNotIn(credential_proxy.CALLER_ROLE_PROFILE, authenticator.audience_roles.values())
                self.assertIsNone(gate)
                self.assertEqual((credential_proxy.PROFILE_GATE_UNCONFIGURED, 0), authenticator.profile_source.reading())


class MetricsTest(unittest.TestCase):
    def test_the_gate_series_render_only_with_a_reader(self):
        metrics = credential_proxy.ProxyMetrics()
        self.assertNotIn(credential_proxy.PROFILE_GATE_INFO_METRIC, metrics.render())
        metrics.set_profile_gate_reader(lambda: ("abc", 2))
        text = metrics.render()
        self.assertIn(f'{credential_proxy.PROFILE_GATE_INFO_METRIC}{{generation="abc"}} 1\n', text)
        self.assertIn(f"{credential_proxy.PROFILE_GATE_RELOAD_FAILURES_METRIC} 2\n", text)
        self.assertIn(f"# TYPE {credential_proxy.PROFILE_GATE_RELOAD_FAILURES_METRIC} counter\n", text)


if __name__ == "__main__":
    unittest.main()
