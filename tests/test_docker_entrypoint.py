"""Tests for the shared-state gate in deploy/shared/docker-entrypoint.sh.

    python3 -m unittest discover -s tests -p 'test_*.py'

The Deployment runs this image twice against ONE data PVC — the gateway
(`hermes gateway run`) and the dashboard (`hermes dashboard`) — but the operator mounts
the plugin image volumes and the operator-rendered config overlays into the gateway
container only. Everything the entrypoint does below step 1.5 writes to that shared tree,
so the two containers must not both run it: the dashboard's pass reads the gateway's fresh
plugin links as dangling and unlinks them, and reverts the overlay it finds no source for.

That failure is silent where it happens and loud somewhere else — a kanban worker exits 1
with "Unknown skill(s)", retries twice, and the board fills with blocked tasks while the
AgentPlugin still reports Ready. Nothing downstream of the gate can catch it, so the gate
is tested here directly.

The setup steps are all guarded on paths that exist only inside the image (/opt/defaults,
/opt/hermes), so running the real script on a host is safe: the one observable thing it
does is create $PLATFORM_AGENT_HOME/logs at step 5. That directory is the probe for
"did the setup run".

That probe is valid ON A HOST ONLY, and the reason is the same absent /opt/hermes. Inside
the image, step 1 runs upstream's stage2-hook.sh above the gate and lays down the Hermes
skeleton — logs/ included — in EVERY container, so there logs/ proves nothing. Anything
re-checking this against a real container wants scripts/ or profiles/platform/profile.yaml
instead, which only the gated steps below create.
"""

import ast
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import yaml

_REPO = pathlib.Path(__file__).resolve().parents[1]
_ENTRYPOINT = _REPO / "deploy" / "shared" / "docker-entrypoint.sh"
_CHAT_TEMPLATE = _REPO / "agents" / "chat" / "config.yaml"
# The operator's rendered ConfigMap, as the manifests golden records it. It is the only
# place in this repository where the entrypoint's expectation of the render can be
# checked against the render itself — the two are written in different languages.
_MANIFEST_GOLDEN = (
    _REPO
    / "k8s-operator"
    / "internal"
    / "testing"
    / "testdata"
    / "platform"
    / "expected"
    / "platformagent.yaml"
)

# The gate announces its decision on stderr in both directions. Asserting on that rather
# than on a filesystem side effect is what makes these tests mean the same thing here and
# inside the image — see the module docstring for why the side effect does not.
_OWNS = "owns the shared state"
_DISOWNS = "does not own the shared state"


class SharedStateGateTest(unittest.TestCase):
    def _run(self, argv, env=None, echo=True):
        """Run the entrypoint with `argv` as the command it would exec.

        `echo` stands in for the real binary: it is on every PATH, and its output proves
        the entrypoint reached `exec "$@"` rather than dying partway. Pass `echo=False`
        to hand the entrypoint `argv` verbatim — the only way to reach an empty one.

        Returns `(proc, owns)`, where `owns` is the gate's own announced decision.
        """
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "data"
            full_env = {
                "PATH": "/usr/bin:/bin",
                "PLATFORM_AGENT_HOME": str(home),
                # These cases are about the GATE, and none of them seeds a config.yaml,
                # so every non-owner would otherwise sit in the wait below the gate for
                # its full default. Zero keeps them measuring what they are named for;
                # ConfigWaitTest owns the wait itself.
                "AGENT_SHARED_STATE_WAIT_SECS": "0",
            }
            full_env.update(env or {})
            proc = subprocess.run(
                ["sh", str(_ENTRYPOINT), *(["echo"] if echo else []), *argv],
                capture_output=True,
                text=True,
                env=full_env,
                timeout=60,
            )
            # `_DISOWNS` contains "own the", not "owns the", so the two never both match.
            disowns = _DISOWNS in proc.stderr
            owns = _OWNS in proc.stderr
            if owns == disowns:
                self.fail(
                    "the gate must announce exactly one decision; a silent branch is one "
                    f"nothing downstream can check. stderr was:\n{proc.stderr}"
                )
            # Corroborate the announcement against the only side effect observable on a
            # host, so the log line cannot drift into lying about what the script did.
            # Valid HERE ONLY, for the reason the module docstring gives.
            self.assertEqual(
                owns,
                (home / "logs").is_dir(),
                "the gate's announced decision disagrees with whether the setup ran",
            )
            return proc, owns

    def test_gateway_container_runs_the_setup(self):
        proc, ran_setup = self._run(["hermes", "gateway", "run"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(ran_setup, "the gateway container must build the shared tree")

    def test_the_setup_creates_a_group_accessible_scratch_dir(self):
        """Step 4.5: the `gh --body-file` handoff directory must exist,
        group-accessible, before any script lazily creates it with whatever
        umask that process happens to carry. The sandbox (uid 10000) stages
        body files there and the credential sidecar (uid 10001) reads them
        through the shared fsGroup — group bits are the whole bridge since the
        #955 uid split; #1030 is what their absence looks like."""
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "data"
            proc = subprocess.run(
                ["sh", str(_ENTRYPOINT), "echo", "hermes", "gateway", "run"],
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "PLATFORM_AGENT_HOME": str(home),
                    "AGENT_SHARED_STATE_WAIT_SECS": "0",
                },
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            scratch = home / "scratch"
            self.assertTrue(scratch.is_dir(), "the setup must create scratch/")
            mode = scratch.stat().st_mode
            self.assertEqual(
                mode & 0o070,
                0o070,
                f"scratch/ is {oct(mode & 0o777)}: the sidecar reaches it only "
                "through the group bits",
            )

    def test_dashboard_sidecar_skips_the_setup(self):
        proc, ran_setup = self._run(["hermes", "dashboard"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(
            ran_setup,
            "the dashboard sidecar shares the PVC but not the plugin/overlay mounts; "
            "letting it run the setup is what unlinks the gateway's plugins",
        )
        self.assertIn("does not own the shared state", proc.stderr)

    def test_the_sidecar_still_execs_its_command(self):
        """Skipping the setup must not skip the process the container exists to run."""
        proc, _ = self._run(["hermes", "dashboard"])
        self.assertIn("hermes dashboard", proc.stdout)

    def test_an_unrecognised_sidecar_is_excluded_by_default(self):
        """A new sidecar is opted out until someone decides otherwise.

        The alternative default — run the setup unless the command is known to be a
        sidecar — makes every future container an unnoticed corruption of the shared tree.
        """
        _, ran_setup = self._run(["hermes", "some-future-subcommand"])
        self.assertFalse(ran_setup)

    def test_a_command_that_merely_mentions_gateway_is_not_the_gateway(self):
        """The match is on a whole argument, not a substring of the command line.

        `*gateway*` would hand shared-state ownership to anything that happens to name one
        — a kanban board, a namespace, a log file — which is the same corruption this gate
        exists to stop, arriving from a direction nobody would look in.
        """
        _, ran_setup = self._run(["hermes", "kanban", "ls", "--board", "gateway-migration"])
        self.assertFalse(ran_setup)

    def test_the_gateway_is_recognised_when_invoked_by_absolute_path(self):
        _, ran_setup = self._run(["/opt/hermes/.venv/bin/hermes", "gateway", "run"])
        self.assertTrue(ran_setup)

    def test_the_override_forces_the_setup_on(self):
        _, ran_setup = self._run(
            ["hermes", "dashboard"], env={"AGENT_SHARED_STATE_SETUP": "owner"}
        )
        self.assertTrue(ran_setup)

    def test_the_override_forces_the_setup_off(self):
        _, ran_setup = self._run(
            ["hermes", "gateway", "run"], env={"AGENT_SHARED_STATE_SETUP": "skip"}
        )
        self.assertFalse(ran_setup)

    def test_an_unrecognised_override_warns_and_falls_back_to_detection(self):
        """A typo in the escape hatch must not pass silently.

        Falling back to auto-detection is the safe behaviour, and on its own it is also
        the invisible one: an operator who wrote `Owner` gets exactly what they would
        have got by setting nothing, and believes they forced the setup on. The value
        here differs from a valid one only in case.
        """
        proc, ran_setup = self._run(
            ["hermes", "dashboard"], env={"AGENT_SHARED_STATE_SETUP": "Owner"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(ran_setup, "an unrecognised value must not force the setup on")
        self.assertIn("unrecognised AGENT_SHARED_STATE_SETUP", proc.stderr)

    def test_the_documented_default_is_not_reported_as_a_typo(self):
        """`auto` is the documented default; naming it explicitly must stay silent."""
        proc, _ = self._run(
            ["hermes", "gateway", "run"], env={"AGENT_SHARED_STATE_SETUP": "auto"}
        )
        self.assertNotIn("unrecognised AGENT_SHARED_STATE_SETUP", proc.stderr)

    def test_the_leader_election_gateway_is_not_detectable_from_its_argv(self):
        """Why the operator sets the variable instead of trusting auto-detection.

        Above one replica the gateway container runs the leader-election wrapper, which
        starts `hermes gateway run` as a CHILD. Its own argv never says `gateway`, so it
        reads as a sidecar. This test pins the limitation rather than a desired
        behaviour — if a future change makes argv detection cover this case, the guard in
        the operator becomes belt-and-braces rather than the only thing standing between
        an HA deployment and an unpopulated HERMES_HOME.
        """
        _, ran_setup = self._run(
            ["/opt/hermes/.venv/bin/python3", "/opt/data/leader_elect.py"]
        )
        self.assertFalse(ran_setup)

    def test_the_leader_election_gateway_runs_the_setup_when_declared_the_owner(self):
        """The operator's HA container spec, end to end.

        `Args: [python3, <home>/leader_elect.py]` with no `Command`, so the image
        ENTRYPOINT still runs, plus AGENT_SHARED_STATE_SETUP=owner. Setting `Command`
        instead is what removed the entrypoint from the chain entirely and left an HA pod
        with no container building the tree.
        """
        proc, ran_setup = self._run(
            ["/opt/hermes/.venv/bin/python3", "/opt/data/leader_elect.py"],
            env={"AGENT_SHARED_STATE_SETUP": "owner"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(ran_setup)
        # and it still execs the wrapper it was given
        self.assertIn("leader_elect.py", proc.stdout)

    def test_an_explicit_skip_still_execs_its_command(self):
        """The dashboard's operator-set path: excluded from the setup, not from running."""
        proc, ran_setup = self._run(
            ["hermes", "dashboard"], env={"AGENT_SHARED_STATE_SETUP": "skip"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(ran_setup)
        self.assertIn("hermes dashboard", proc.stdout)

    def test_an_explicit_skip_with_no_command_does_not_run_the_setup(self):
        """`skip` must not be able to mean `owner`.

        `exec` with no operands returns instead of replacing the shell, so an empty argv
        used to fall out of the skip branch and run every step below it — the one value
        that exists to stop the setup producing the setup, then exiting 0 on the second
        no-op `exec` as though a process had been started and had finished cleanly.
        """
        proc, ran_setup = self._run([], env={"AGENT_SHARED_STATE_SETUP": "skip"}, echo=False)
        self.assertFalse(ran_setup, "an explicit skip must never build the shared tree")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no command to exec", proc.stderr)

    def test_no_command_at_all_is_a_setup_only_invocation(self):
        """The other half of an empty argv: with no `skip`, it still owns the tree.

        This is the shape an initContainer would use — do the setup, exec nothing. The
        gate must not read "no arguments" as "not the gateway".
        """
        proc, ran_setup = self._run([], echo=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(ran_setup)


class ConfigWaitTest(unittest.TestCase):
    """The non-owner's bounded wait for the config.yaml the owner seeds.

    This replaced a subPath mount that shadowed the PVC copy on every volume, so the
    dashboard read a different config from the gateway's. In the shipped image the wait
    is belt and braces rather than the guarantee: upstream's stage2 hook seeds
    config.yaml from cli-config.yaml.example before the entrypoint runs, so the loop
    never iterates there. It is carried for an upstream that stops doing that, which is
    exactly why it needs tests of its own — nothing in the running system would notice
    if it broke. What they hold is that it waits, stops early, and never becomes a wedge.
    """

    def _run(self, *, seed_after=None, wait_secs=30, home_exists=True, timeout=None):
        """Run the entrypoint as an explicit non-owner against a home with no config.

        `seed_after`, in seconds, writes config.yaml from a timer thread — the owner
        container arriving late, which is the whole case. Returns `(proc, elapsed)`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "data"
            if home_exists:
                home.mkdir(parents=True)
            config = home / "config.yaml"
            timer = None
            if seed_after is not None:
                timer = threading.Timer(seed_after, lambda: config.write_text("model: {}\n"))
                timer.start()
            started = time.monotonic()
            try:
                proc = subprocess.run(
                    ["sh", str(_ENTRYPOINT), "echo", "hermes", "dashboard"],
                    capture_output=True,
                    text=True,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "PLATFORM_AGENT_HOME": str(home),
                        "AGENT_SHARED_STATE_SETUP": "skip",
                        "AGENT_SHARED_STATE_WAIT_SECS": str(wait_secs),
                        # The wait is gated on this: it marks an operator-managed pod,
                        # the only arrangement where a second container is coming to
                        # seed the file. Without it here every test below would pass by
                        # never reaching the code it names. The path is never read —
                        # this branch execs long before the managed-scope assertion.
                        "HERMES_MANAGED_DIR": "/etc/hermes",
                    },
                    timeout=timeout if timeout is not None else wait_secs + 60,
                )
            finally:
                if timer is not None:
                    timer.cancel()
            return proc, time.monotonic() - started

    def test_a_config_already_there_is_not_waited_for(self):
        """The steady state — every restart on an existing volume — must not pause."""
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "data"
            home.mkdir(parents=True)
            (home / "config.yaml").write_text("model: {}\n")
            proc = subprocess.run(
                ["sh", str(_ENTRYPOINT), "echo", "hermes", "dashboard"],
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "PLATFORM_AGENT_HOME": str(home),
                    "AGENT_SHARED_STATE_SETUP": "skip",
                    # Long enough that waiting at all would blow the timeout below.
                    "AGENT_SHARED_STATE_WAIT_SECS": "600",
                    # Set, so that what skips the wait here is the file being present
                    # and not the operator gate — that gate has its own test.
                    "HERMES_MANAGED_DIR": "/etc/hermes",
                },
                timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("waiting up to", proc.stderr)
        self.assertIn("hermes dashboard", proc.stdout)

    def test_the_wait_ends_as_soon_as_the_config_appears(self):
        """Not a fixed sleep. The owner's seed has to release it early."""
        proc, elapsed = self._run(seed_after=2, wait_secs=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("waiting up to", proc.stderr)
        self.assertIn("appeared after", proc.stderr)
        self.assertIn("hermes dashboard", proc.stdout)
        self.assertLess(
            elapsed,
            30,
            "the wait polls for the file; taking the full budget with the file present "
            f"means it is really a sleep. stderr was:\n{proc.stderr}",
        )

    def test_a_config_that_never_arrives_starts_the_process_anyway(self):
        """Bounded, and it proceeds either way.

        Exiting here would only buy a kubelet backoff loop — this container carries no
        probes — and an owner that never runs is legitimate for a pre-populated volume.
        """
        proc, _ = self._run(wait_secs=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WARN", proc.stderr)
        self.assertIn("still absent", proc.stderr)
        self.assertIn(
            "hermes dashboard",
            proc.stdout,
            "the timeout must hand over to the command regardless; a non-owner that never "
            "starts is worse than one that starts early",
        )

    def test_a_non_numeric_budget_warns_and_falls_back(self):
        """`set -e` is on, so an unguarded `-lt` on a typo would kill the container.

        That is the exact outcome the branch exists to avoid, arriving through the knob
        that configures avoiding it. Seeded from a timer so the 120s fallback the guard
        installs is left early rather than waited out.
        """
        proc, _ = self._run(seed_after=1, wait_secs="two minutes", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WARN", proc.stderr)
        self.assertIn("non-numeric", proc.stderr)
        self.assertIn("waiting up to 120s", proc.stderr)
        self.assertIn("hermes dashboard", proc.stdout)

    def test_a_home_that_does_not_exist_yet_is_waited_through_not_crashed_on(self):
        """The owner creates $TARGET_DIR itself, so on a fresh PVC it is absent, not empty.

        `set -e` is on and the `cd` below this point is guarded for exactly this reason;
        the wait must not become the thing that fails first.
        """
        proc, _ = self._run(wait_secs=2, home_exists=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("hermes dashboard", proc.stdout)

    def test_a_start_outside_the_operator_does_not_wait_at_all(self):
        """No HERMES_MANAGED_DIR means no second container, so nobody is coming.

        compose, a plain manifest, `docker run`, the kustomize bases, a test harness: a
        missing config.yaml there is a fact, not a race, and pausing on it turns a fast
        failure into a two-minute one for no possible gain. This is not hypothetical —
        it is how the first cut of this wait hung deploy/docker's startup-contract tests,
        which run the entrypoint as `sh -c pwd` against an empty temp home.
        """
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "data"
            home.mkdir(parents=True)
            proc = subprocess.run(
                ["sh", str(_ENTRYPOINT), "echo", "hermes", "dashboard"],
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "PLATFORM_AGENT_HOME": str(home),
                    "AGENT_SHARED_STATE_SETUP": "skip",
                    # Deliberately no HERMES_MANAGED_DIR. The budget is long enough that
                    # waiting at all would blow the timeout below.
                    "AGENT_SHARED_STATE_WAIT_SECS": "600",
                },
                timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("waiting up to", proc.stderr)
        self.assertIn("hermes dashboard", proc.stdout)


def _extract_heredoc(marker):
    """Return the body of the entrypoint's `<<'MARKER'` heredoc.

    Step 2d's back-fill is a Python program embedded in the shell script, so the only
    way to test the program that actually ships is to lift it back out. Copying it into
    this file instead would be worse than no test: the copy would keep passing after the
    original diverged from it.

    Insists on exactly one opener. A second heredoc with the same marker would make this
    silently test whichever came first.
    """
    lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    openers = [i for i, line in enumerate(lines) if f"<<'{marker}'" in line]
    if len(openers) != 1:
        raise AssertionError(f"expected one <<'{marker}' in {_ENTRYPOINT}, found {len(openers)}")
    start = openers[0] + 1
    for end in range(start, len(lines)):
        if lines[end] == marker:
            return "\n".join(lines[start:end]) + "\n"
    raise AssertionError(f"<<'{marker}' is never closed in {_ENTRYPOINT}")


def _extract_shell_function(name):
    """Return the text of a `name() { ... }` function from the entrypoint.

    Same bargain as `_extract_heredoc`: run the shipped definition, never a copy of it.
    Relies on the script's own formatting — opener line, body, a `}` in column zero —
    which `sh -n` and the repo's shell style already enforce.
    """
    lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    openers = [i for i, line in enumerate(lines) if line.startswith(f"{name}() {{")]
    if len(openers) != 1:
        raise AssertionError(f"expected one {name}() in {_ENTRYPOINT}, found {len(openers)}")
    start = openers[0]
    for end in range(start + 1, len(lines)):
        if lines[end] == "}":
            return "\n".join(lines[start : end + 1]) + "\n"
    raise AssertionError(f"{name}() is never closed in {_ENTRYPOINT}")


def _extract_shell_block(opener, closer="fi"):
    """Return the text of a top-level block, from the line equal to `opener` to `closer`.

    Same bargain as `_extract_shell_function`, for the steps that are written inline
    rather than as a function: run the shipped lines, never a paraphrase of them. The
    block must start at column zero and end at the first later line equal to `closer`,
    which is how the script already writes its top-level steps.
    """
    lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    starts = [i for i, line in enumerate(lines) if line == opener]
    if len(starts) != 1:
        raise AssertionError(f"expected one `{opener}` in {_ENTRYPOINT}, found {len(starts)}")
    start = starts[0]
    for end in range(start + 1, len(lines)):
        if lines[end] == closer:
            return "\n".join(lines[start : end + 1]) + "\n"
    raise AssertionError(f"`{opener}` is never closed by `{closer}` in {_ENTRYPOINT}")


class FreshVolumeDetectionTest(unittest.TestCase):
    """A fresh volume is not an absent file, and getting that wrong cost a whole install.

    Upstream's stage2 hook seeds $HERMES_HOME/config.yaml from cli-config.yaml.example
    before this script runs, so `[ ! -f config.yaml ]` never fires and step 2d took the
    FILL-ONLY path into upstream's example. Fill-only cannot overrule a key that is
    present, so a new install kept upstream's terminal, browser, code_execution,
    delegation and telemetry defaults permanently — 26 top-level keys of example where
    the template asks for 9. Measured on a live cluster, not deduced.

    So the trigger is the example itself, byte-for-byte. These tests pin both halves:
    that a pristine example is recognised, and that anything the agent has touched is
    not — the second being the one that would turn this into the config-destroying
    force-copy the whole PR exists to avoid.
    """

    _FUNC = None

    @classmethod
    def setUpClass(cls):
        cls._FUNC = _extract_shell_function("config_is_pristine_upstream_example")

    def _is_pristine(self, live, example):
        """Run the shipped function over two real files; True iff it exits 0."""
        with tempfile.TemporaryDirectory() as tmp:
            live_path = pathlib.Path(tmp) / "config.yaml"
            example_path = pathlib.Path(tmp) / "cli-config.yaml.example"
            if live is not None:
                live_path.write_text(live, encoding="utf-8")
            if example is not None:
                example_path.write_text(example, encoding="utf-8")
            proc = subprocess.run(
                ["sh", "-c", self._FUNC + f'\nconfig_is_pristine_upstream_example "{live_path}" "{example_path}"'],
                capture_output=True,
                text=True,
                timeout=60,
            )
            return proc.returncode == 0

    def test_the_untouched_example_is_recognised(self):
        """What stage2 leaves on a brand-new PVC: a verbatim copy."""
        example = "model:\n  provider: anthropic\nterminal:\n  enabled: true\n"
        self.assertTrue(self._is_pristine(example, example))

    def test_a_config_the_agent_has_written_is_not(self):
        """One `/sethome` is enough to end the equality, and must be."""
        example = "model:\n  provider: anthropic\nterminal:\n  enabled: true\n"
        live = "model: {}\nterminal:\n  enabled: true\nplatforms:\n  slack:\n    home_channel: C123\n"
        self.assertFalse(self._is_pristine(live, example))

    def test_a_one_byte_difference_is_enough(self):
        """A byte compare, not a fuzzy one: near-miss must fall through to the back-fill."""
        example = "model:\n  provider: anthropic\n"
        self.assertFalse(self._is_pristine(example + "\n", example))

    def test_a_missing_example_is_not_pristine(self):
        """An image without the example must take the back-fill path, not overwrite.

        This is the forward-compatibility case: if upstream moves or renames the file,
        the answer has to be "leave the live config alone", never "replace it".
        """
        self.assertFalse(self._is_pristine("model: {}\n", None))

    def test_a_missing_live_config_is_not_pristine(self):
        """That case belongs to the seed branch above it, which needs no comparison."""
        self.assertFalse(self._is_pristine(None, "model: {}\n"))


class ConfigBackfillTest(unittest.TestCase):
    """Step 2d fills keys the live config.yaml has lost, and must change nothing else.

    Two things hollow the PVC file out, and both are ordinary: hermes' `save_config`
    strips every leaf the managed scope holds before writing, so one `/sethome` leaves
    `model: {}` on disk; and a release that stops pinning a leaf hands it back to a file
    the previous release already emptied of it. The pod then runs on hermes' built-in
    defaults with green health checks — the failure this step exists to prevent.

    The back-fill is the only thing in the entrypoint that rewrites a file the running
    agent owns, so both halves matter: what it restores, and what it refuses to touch.
    Overruling one value the agent wrote for itself would make it the three-way merge
    this PR deleted, whose rule kept a bad value alive across every restart (#658).
    """

    _PROGRAM = None

    @classmethod
    def setUpClass(cls):
        cls._PROGRAM = _extract_heredoc("PYEOF")

    def _fill(self, template, live):
        """Run the real program over two files, returning `(proc, reloaded_live)`."""
        with tempfile.TemporaryDirectory() as tmp:
            template_path = pathlib.Path(tmp) / "template.yaml"
            live_path = pathlib.Path(tmp) / "live.yaml"
            template_path.write_text(
                template if isinstance(template, str) else yaml.safe_dump(template),
                encoding="utf-8",
            )
            live_path.write_text(
                live if isinstance(live, str) else yaml.safe_dump(live), encoding="utf-8"
            )
            before = live_path.read_bytes()
            proc = subprocess.run(
                [sys.executable, "-c", self._PROGRAM, str(template_path), str(live_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            after = live_path.read_bytes()
            return proc, yaml.safe_load(after), before == after

    def test_a_key_the_live_file_lost_is_restored(self):
        """`model: {}` is what a save leaves behind; the template's block goes back in."""
        proc, live, _ = self._fill(
            {"model": {"base_url": "http://inference-gateway/v1", "api_mode": "chat_completions"}},
            {"model": {}},
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(live["model"]["base_url"], "http://inference-gateway/v1")
        self.assertEqual(live["model"]["api_mode"], "chat_completions")
        self.assertIn("model.base_url", proc.stdout)

    def test_a_value_the_agent_wrote_is_never_overruled(self):
        """Including one deliberately set empty — absence is the only trigger."""
        proc, live, _ = self._fill(
            {"platforms": {"slack": {"home_channel": "C-TEMPLATE", "rich_blocks": True}}},
            {"platforms": {"slack": {"home_channel": "", "rich_blocks": False}}},
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            live["platforms"]["slack"]["home_channel"],
            "",
            "an empty home channel is a value the agent set, not a missing key: "
            "restoring the template's over it is the /sethome bug of #658",
        )
        self.assertIs(live["platforms"]["slack"]["rich_blocks"], False)

    def test_a_plugin_the_template_enables_joins_the_live_list(self):
        """plugins.enabled is image-owned: a shipped plugin the volume's list predates is
        appended after the agent's own entries, and nothing the agent listed is removed."""
        proc, live, _ = self._fill(
            {"plugins": {"enabled": ["session_store", "chat_metrics"]}},
            {"plugins": {"enabled": ["session_store", "my_own_plugin"]}},
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(live["plugins"]["enabled"], ["session_store", "my_own_plugin", "chat_metrics"])
        self.assertIn("plugins.enabled.chat_metrics", proc.stdout)

    def test_a_plugin_list_the_template_already_matches_is_left_alone(self):
        """Every template name present: no rewrite, so the agent's file keeps its bytes."""
        live = "plugins:\n  enabled:\n  - chat_metrics\n  - session_store\n"
        proc, _, unchanged = self._fill({"plugins": {"enabled": ["session_store", "chat_metrics"]}}, live)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged)

    def test_a_live_scalar_is_not_descended_into(self):
        """Where the live file holds a scalar and the template a mapping, the agent wins."""
        proc, live, _ = self._fill({"memory": {"provider": "hindsight"}}, {"memory": "none"})

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(live["memory"], "none")

    def test_nothing_missing_leaves_the_file_byte_identical(self):
        """No rewrite when there is nothing to add — that is what keeps the comments."""
        live = "# the agent's own file\nmodel:\n  base_url: http://inference-gateway/v1\n"
        proc, _, unchanged = self._fill({"model": {"base_url": "http://other/v1"}}, live)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged, f"the file was rewritten with nothing to add: {proc.stdout}")

    def test_a_live_file_that_is_not_a_mapping_is_skipped(self):
        """A corrupt config must not take the container down; step 2d only reports."""
        proc, live, unchanged = self._fill({"model": {"base_url": "http://inference-gateway/v1"}}, "- a\n- b")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged)
        self.assertEqual(live, ["a", "b"])
        self.assertIn("skipped", proc.stderr)

    def test_the_shipped_template_repairs_a_hollowed_config(self):
        """The real files, in the shape the cluster produced: `model: {}` plus /sethome."""
        template = yaml.safe_load(_CHAT_TEMPLATE.read_text(encoding="utf-8"))
        proc, live, _ = self._fill(
            template,
            {
                "model": {},
                "platforms": {"google_chat": {"home_channel": "spaces/AAQA"}},
                "monitoring": {"install_id": "abc123"},
            },
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(live["model"], template["model"])
        self.assertEqual(
            live["platforms"]["google_chat"]["home_channel"],
            "spaces/AAQA",
            "the back-fill overwrote the home channel /sethome set — the one thing #658 "
            "is about keeping",
        )
        self.assertEqual(live["monitoring"]["install_id"], "abc123")
        for key in ("toolsets", "platform_toolsets", "kanban", "agent"):
            self.assertIn(key, live, f"{key} was lost to the managed strip and not restored")
        self.assertEqual(
            live.get("context_file_max_chars"),
            template["context_file_max_chars"],
            "a default profile from before the context-file cap was pinned did not take it, "
            "so its SOUL.md stays on Hermes's 20,000-char fallback",
        )


class ChatTemplateToolLockdownTest(unittest.TestCase):
    """The tool lockdown the front-door chat profile ships with, per platform key.

    `platform_toolsets` in agents/chat/config.yaml is the list Hermes resolves for the
    platform a session arrived on. A key absent from it falls back to that platform's
    base bundle, which leaves `agent.disabled_toolsets` as the only thing between a
    message on that platform and the tools the image carries. The entrypoint seeds and
    back-fills the live config from this template (step 2d), so what the template pins
    is what a fresh install's front door starts with.
    """

    # The delegation surface: route the ask, file the card, and the memory provider.
    _DELEGATION_SURFACE = ["kanban", "mcp-router", "memory"]
    # The keys the template must pin: the CLI, the API server the A2A bridge posts to,
    # and the two chat platforms the default profile can run itself.
    _REQUIRED_PLATFORMS = ("cli", "api_server", "google_chat", "teams")

    def setUp(self):
        self.template = yaml.safe_load(_CHAT_TEMPLATE.read_text(encoding="utf-8"))
        self.pins = self.template["platform_toolsets"]

    def test_teams_is_pinned_to_the_delegation_surface(self):
        """Microsoft Teams ingress resolves under `teams`; without the pin it would take
        the base bundle."""
        self.assertEqual(sorted(self.pins.get("teams", [])), self._DELEGATION_SURFACE)

    def test_every_pinned_platform_carries_the_same_surface(self):
        """One surface whichever platform the message came from: a required key that is
        dropped, or any key given a wider list, is the same hole on that platform. A new
        key pinned to the same surface is fine."""
        self.assertEqual(set(self._REQUIRED_PLATFORMS) - set(self.pins), set())
        for platform, toolsets in self.pins.items():
            with self.subTest(platform=platform):
                # Sorted, not a set: the order is incidental, a duplicate is not.
                self.assertEqual(sorted(toolsets), self._DELEGATION_SURFACE)

    def test_no_pinned_toolset_is_also_disabled(self):
        """`agent.disabled_toolsets` is subtracted last, so a toolset on both lists nets
        to off; for `memory` that hides the provider's tools from the model."""
        disabled = set(self.template["agent"]["disabled_toolsets"])
        self.assertEqual(disabled & set(self._DELEGATION_SURFACE), set())


class RemoteMcpUserAgentRepairTest(unittest.TestCase):
    """The in-place repair of the remote MCP User-Agent in a profile's live config.yaml.

    The header is image-owned state inside files the entrypoint otherwise leaves alone: a
    cluster profile's config.yaml is identity-stamped and never force-synced, and the
    platform profile's is only back-filled at the front door. Both fills recurse only
    where both sides are mappings, and the header sits in `args`, a list. So a PVC
    upgraded onto an image that changed the header kept sending the old one from every
    profile scaffolded before the change, for the life of the volume, while a fresh
    install sent the new one — two header shapes from one build, on the value the API
    teams key dashboards on.

    Lifted out by its marker like the back-fill, and for the same reason: the program
    under test is the one that ships. Both halves matter here too — what it rewrites,
    and the identity stamp and everything else it must not touch.
    """

    _PROGRAM = None
    _CLUSTER_TEMPLATE = _REPO / "agents" / "cluster" / "config.yaml"
    _OLD_HEADER = "User-Agent: kube-agents/${KUBE_AGENTS_VERSION}"
    _IDENTITY = {"project": "p", "cluster": "c", "location": "us-central1"}

    @classmethod
    def setUpClass(cls):
        cls._PROGRAM = _extract_heredoc("UAEOF")

    def _repair(self, template, live):
        """Run the real program over two files, returning `(proc, reloaded_live, unchanged)`."""
        with tempfile.TemporaryDirectory() as tmp:
            template_path = pathlib.Path(tmp) / "template.yaml"
            live_path = pathlib.Path(tmp) / "live.yaml"
            template_path.write_text(
                template if isinstance(template, str) else yaml.safe_dump(template, sort_keys=False),
                encoding="utf-8",
            )
            live_path.write_text(
                live if isinstance(live, str) else yaml.safe_dump(live, sort_keys=False),
                encoding="utf-8",
            )
            before = live_path.read_bytes()
            proc = subprocess.run(
                [sys.executable, "-c", self._PROGRAM, str(template_path), str(live_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            after = live_path.read_bytes()
            return proc, yaml.safe_load(after), before == after

    def _header_value(self, server):
        args = server["args"]
        return args[args.index("--header") + 1]

    def _scaffolded_cluster_profile(self, header):
        """A cluster profile's config.yaml as cluster_agent_profile.create_profile leaves it.

        The template copied whole, the header as the image that scaffolded it spelled
        it, and the `cluster_identity` stamp appended — the record the reconciler
        matches the profile to its cluster by.
        """
        live = yaml.safe_load(self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"))
        for server in live["mcp_servers"].values():
            args = server.get("args")
            if isinstance(args, list) and "--header" in args:
                args[args.index("--header") + 1] = header
        live["cluster_identity"] = dict(self._IDENTITY)
        return live

    def test_a_profile_scaffolded_with_the_old_header_takes_the_templates(self):
        """The upgrade path, on the shipped cluster template: every remote server moves."""
        template = yaml.safe_load(self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"))
        proc, live, _ = self._repair(
            self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"),
            self._scaffolded_cluster_profile(self._OLD_HEADER),
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        remote = [n for n, s in template["mcp_servers"].items() if "--header" in s.get("args", [])]
        self.assertGreaterEqual(len(remote), 1, "the cluster template ships no remote server to repair")
        for name in remote:
            self.assertEqual(
                self._header_value(live["mcp_servers"][name]),
                self._header_value(template["mcp_servers"][name]),
                f"{name} still sends the header it was scaffolded with",
            )
            self.assertIn(name, proc.stdout)
        self.assertEqual(
            live["cluster_identity"],
            self._IDENTITY,
            "the identity stamp was lost: the reconciler would scaffold a duplicate profile",
        )
        live.pop("cluster_identity")
        self.assertEqual(live, template, "something other than the header changed")

    def test_a_profile_already_current_is_left_byte_identical(self):
        """No rewrite when there is nothing to repair — every boot must not churn the file."""
        template = self._CLUSTER_TEMPLATE.read_text(encoding="utf-8")
        current = yaml.safe_load(template)
        current["cluster_identity"] = dict(self._IDENTITY)
        proc, live, unchanged = self._repair(template, current)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged, f"the file was rewritten with nothing to repair: {proc.stdout}")
        self.assertEqual(live["cluster_identity"], self._IDENTITY)

    def test_a_profile_without_the_header_gains_it_where_the_template_carries_it(self):
        """A profile from before the header existed: inserted, not appended after the URL."""
        template = {
            "mcp_servers": {
                "gke": {
                    "command": "node",
                    "args": ["/opt/mcp-remote/dist/proxy.js", "--header", "User-Agent: x/1 (daemon)", "https://example/mcp"],
                }
            }
        }
        live = {
            "mcp_servers": {
                "gke": {"command": "node", "args": ["/opt/mcp-remote/dist/proxy.js", "https://example/mcp"], "lazy": True}
            },
            "cluster_identity": dict(self._IDENTITY),
        }
        proc, live, _ = self._repair(template, live)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(live["mcp_servers"]["gke"]["args"], template["mcp_servers"]["gke"]["args"])
        self.assertIs(live["mcp_servers"]["gke"]["lazy"], True)
        self.assertEqual(live["cluster_identity"], self._IDENTITY)

    def test_only_the_user_agent_value_of_a_server_the_template_ships_is_touched(self):
        """A server the image does not know, another header, a non-list `args`: all kept."""
        template = {
            "mcp_servers": {
                "gke": {"args": ["proxy.js", "--header", "User-Agent: x/1 (daemon)", "https://gke/mcp"]},
                "local": {"command": "python3", "args": ["server.py"]},
            }
        }
        live = {
            "mcp_servers": {
                "gke": {
                    "args": [
                        "proxy.js",
                        "--header",
                        "Authorization: Bearer t",
                        "--header",
                        "user-agent: x/0",
                        "https://gke/mcp",
                    ]
                },
                "local": {"command": "python3", "args": "server.py"},
                "mine": {"args": ["proxy.js", "--header", "User-Agent: mine/1", "https://mine/mcp"]},
            }
        }
        proc, live, _ = self._repair(template, live)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            live["mcp_servers"]["gke"]["args"],
            ["proxy.js", "--header", "Authorization: Bearer t", "--header", "User-Agent: x/1 (daemon)", "https://gke/mcp"],
            "the other header must survive and the header name is case-insensitive",
        )
        self.assertEqual(live["mcp_servers"]["local"]["args"], "server.py")
        self.assertEqual(live["mcp_servers"]["mine"]["args"][2], "User-Agent: mine/1")

    def _pre_relay_cluster_profile(self, with_filled_env):
        """A cluster profile scaffolded before the remote servers went through the proxy.

        Each relayed server points straight at its Google endpoint, as every profile on
        a volume from before the change does. `with_filled_env` is the state the fill
        leaves it in on the first boot of the new image: the `env` key added, because it
        is a mapping key the live file lacked, and the Google URL kept, because `args`
        is a list.
        """
        live = self._scaffolded_cluster_profile(self._OLD_HEADER)
        google = {"gke": "https://container.googleapis.com/mcp",
                  "developer_knowledge": "https://developerknowledge.googleapis.com/mcp"}
        for name, url in google.items():
            server = live["mcp_servers"][name]
            server["args"] = ["/opt/mcp-remote/dist/proxy.js", "--header", self._OLD_HEADER, url]
            if with_filled_env:
                server["env"] = {"MCP_REMOTE_BEARER_FILE": "${CREDENTIAL_PROXY_TOKEN_FILE}"}
            else:
                server.pop("env", None)
        return live

    def test_a_pre_relay_profile_moves_to_the_relay_and_never_pairs_the_token_with_google(self):
        """The upgrade path for the credential proxy's MCP relay.

        Left to the fill, an old profile ends up holding the proxy token entry and its
        Google URL together, and the patched mcp-remote would present the gateway's
        ServiceAccount token to Google. The repair makes the whole argv the template's.
        """
        template = yaml.safe_load(self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"))
        for filled in (True, False):
            with self.subTest(filled_env=filled):
                proc, live, _ = self._repair(
                    self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"),
                    self._pre_relay_cluster_profile(filled),
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for name in ("gke", "developer_knowledge"):
                    server = live["mcp_servers"][name]
                    self.assertEqual(server["args"], template["mcp_servers"][name]["args"])
                    self.assertEqual(server["env"], template["mcp_servers"][name]["env"])
                    self.assertFalse(
                        any("googleapis.com" in str(arg) for arg in server["args"]),
                        f"{name} would present the proxy token to Google",
                    )
                self.assertEqual(live["cluster_identity"], self._IDENTITY)

    def test_a_relayed_server_keeps_other_env_entries(self):
        """Only the token entry is image-owned; anything else in `env` stays."""
        template = yaml.safe_load(self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"))
        live = self._pre_relay_cluster_profile(True)
        live["mcp_servers"]["gke"]["env"]["NODE_EXTRA_CA_CERTS"] = "/etc/ca.pem"
        proc, live, _ = self._repair(template, live)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(live["mcp_servers"]["gke"]["env"]["NODE_EXTRA_CA_CERTS"], "/etc/ca.pem")
        self.assertEqual(
            live["mcp_servers"]["gke"]["env"]["MCP_REMOTE_BEARER_FILE"], "${CREDENTIAL_PROXY_TOKEN_FILE}"
        )

    def test_a_live_file_that_is_not_a_mapping_is_skipped(self):
        """A corrupt config must not take the container down; the repair only reports."""
        template = self._CLUSTER_TEMPLATE.read_text(encoding="utf-8")
        proc, live, unchanged = self._repair(template, "- a\n- b")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged)
        self.assertEqual(live, ["a", "b"])
        self.assertIn("skipped", proc.stderr)

    def test_the_shipped_cluster_loop_repairs_a_profile_on_the_volume(self):
        """The cluster call sites, run rather than read: the loop over profiles/cluster-*.

        The regex tests prove the calls are spelled right; this proves the guards in
        front of them and the loop around them reach a real profile directory, which is
        the path that had no test at all — a wrong variable in a guard ships with the
        suite green, and the symptom is exactly the one the helper exists to fix. The
        block is lifted by its opener like step 2.6b's; the skills sync it also calls
        returns at once because the fixture template has no skills/ directory, and the
        cron back-fill is skipped because no scaffold script is in scope.

        The profile on the volume predates the context-file cap, so the back-fill has a
        key to add, and it runs before the User-Agent repair rewrites the same file: the
        two must not undo each other, and neither may touch `cluster_identity`. Every
        helper the block calls is defined, because a missing one fails as
        command-not-found behind its `|| echo WARN` and the test would stay green.
        """
        block = _extract_shell_block('if [ -d "$CLUSTER_TEMPLATE" ]; then')
        script = "set -e\n" + _extract_readonly("OLD_SHIPPED_STALE_TIMEOUT_SECONDS") + "\n"
        for name in _CLUSTER_LOOP_FUNCTIONS:
            script += _extract_shell_function(name) + "\n"
        script += block
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            template_dir = root / "cluster-template"
            template_dir.mkdir()
            shutil.copy(self._CLUSTER_TEMPLATE, template_dir / "config.yaml")
            (template_dir / "SOUL.md").write_text("persona\n", encoding="utf-8")
            scripts_dir = root / "data" / "scripts"
            scripts_dir.mkdir(parents=True)
            for script_name in (
                "cluster_agent_profile.py",
                "sandbox_exec.py",
                "gke_endpoint.py",
                "profile_scaffold.py",
            ):
                shutil.copy(
                    _REPO / "agents" / "platform" / "scripts" / script_name,
                    scripts_dir / script_name,
                )
            profile = root / "data" / "profiles" / "cluster-p-c-us-central1"
            profile.mkdir(parents=True)
            scaffolded = self._scaffolded_cluster_profile(self._OLD_HEADER)
            del scaffolded["context_file_max_chars"]
            # Scaffolded before the workers' stale bound changed: the migration moves it.
            scaffolded["providers"]["custom"]["stale_timeout_seconds"] = 600
            (profile / "config.yaml").write_text(
                yaml.safe_dump(scaffolded, sort_keys=False),
                encoding="utf-8",
            )
            venv = root / "install" / ".venv" / "bin"
            venv.mkdir(parents=True)
            wrapper = venv / "python3"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
            proc = subprocess.run(
                ["sh", "-c", script],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    "PATH": "/usr/bin:/bin",
                    "CLUSTER_TEMPLATE": str(template_dir),
                    "TARGET_DIR": str(root / "data"),
                    "INSTALL_DIR": str(root / "install"),
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            live = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
            persona = (profile / "SOUL.md").read_text(encoding="utf-8")
        template = yaml.safe_load(self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"))
        for name, server in template["mcp_servers"].items():
            if "--header" in server.get("args", []):
                self.assertEqual(
                    self._header_value(live["mcp_servers"][name]),
                    self._header_value(server),
                    f"the loop left {name} on the header it was scaffolded with",
                )
        self.assertEqual(live["cluster_identity"], self._IDENTITY)
        self.assertEqual(
            live.get("context_file_max_chars"),
            template["context_file_max_chars"],
            "a cluster profile from before the context-file cap was pinned did not take it",
        )
        self.assertEqual(
            live["providers"]["custom"]["stale_timeout_seconds"],
            template["providers"]["custom"]["stale_timeout_seconds"],
            "a cluster profile scaffolded with the old 600s stale bound kept it",
        )
        self.assertIn("stale timeout migrate", proc.stdout)
        self.assertEqual(
            persona,
            "persona\n\n---\n\n## Target Cluster Identity\n\n- project: p\n- cluster: c\n- location: us-central1\n",
            "the persona copy and identity stamp beside the repair stopped running",
        )
        self.assertIn("config backfill", proc.stdout)
        # The shipped template's remote servers go through the credential proxy,
        # so the repair syncs their whole argv and says so.
        self.assertIn("MCP relay repair", proc.stdout)
        self.assertNotIn("WARN", proc.stderr)

    def test_the_shipped_cluster_loop_stamps_target_cluster_identity_into_soul_md(self):
        """When the real cluster SOUL.md template is synced onto a cluster profile,
        the startup loop stamps the target cluster identity from config.yaml."""
        block = _extract_shell_block('if [ -d "$CLUSTER_TEMPLATE" ]; then')
        script = "set -e\n" + _extract_readonly("OLD_SHIPPED_STALE_TIMEOUT_SECONDS") + "\n"
        for name in _CLUSTER_LOOP_FUNCTIONS:
            script += _extract_shell_function(name) + "\n"
        script += block
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            template_dir = root / "cluster-template"
            template_dir.mkdir()
            shutil.copy(self._CLUSTER_TEMPLATE, template_dir / "config.yaml")
            shutil.copy(_REPO / "agents" / "cluster" / "SOUL.md", template_dir / "SOUL.md")
            scripts_dir = root / "data" / "scripts"
            scripts_dir.mkdir(parents=True)
            for script_name in (
                "cluster_agent_profile.py",
                "sandbox_exec.py",
                "gke_endpoint.py",
                "profile_scaffold.py",
            ):
                shutil.copy(
                    _REPO / "agents" / "platform" / "scripts" / script_name,
                    scripts_dir / script_name,
                )
            profile = root / "data" / "profiles" / "cluster-p-c-us-central1"
            profile.mkdir(parents=True)
            scaffolded = self._scaffolded_cluster_profile(self._OLD_HEADER)
            (profile / "config.yaml").write_text(
                yaml.safe_dump(scaffolded, sort_keys=False),
                encoding="utf-8",
            )
            venv = root / "install" / ".venv" / "bin"
            venv.mkdir(parents=True)
            wrapper = venv / "python3"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
            proc = subprocess.run(
                ["sh", "-c", script],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    "PATH": "/usr/bin:/bin",
                    "CLUSTER_TEMPLATE": str(template_dir),
                    "TARGET_DIR": str(root / "data"),
                    "INSTALL_DIR": str(root / "install"),
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            persona = (profile / "SOUL.md").read_text(encoding="utf-8")
        self.assertIn("## Target Cluster Identity", persona)
        self.assertIn(f"- project: {self._IDENTITY['project']}", persona)
        self.assertIn(f"- cluster: {self._IDENTITY['cluster']}", persona)
        self.assertIn(f"- location: {self._IDENTITY['location']}", persona)
        self.assertEqual(persona.count("## Target Cluster Identity"), 1)

    def test_the_cluster_loop_refreshes_the_image_owned_plugin_code(self):
        """A cluster profile on the volume runs the image's tool_call_audit, not its own.

        The profile copied the shared plugins tree once, when it was scaffolded, and the
        back-fill in this loop turns tool_call_audit on for it. Without a refresh the
        profile runs the copy it was scaffolded with, which may predate the writer the
        sidecar ships from. hermes_otel holds the profile's pinned endpoint and an
        operator-mounted plugin is a symlink; the loop must leave both as they are.
        """
        block = _extract_shell_block('if [ -d "$CLUSTER_TEMPLATE" ]; then')
        script = "set -e\n" + _extract_readonly("OLD_SHIPPED_STALE_TIMEOUT_SECONDS") + "\n"
        for name in _CLUSTER_LOOP_FUNCTIONS:
            script += _extract_shell_function(name) + "\n"
        # The two definitions sit above the block's opener. The shipped plugin list runs
        # as it is; the source path is a fixed image path, so the test points it at the
        # fixture tree the way CLUSTER_TEMPLATE is, and checks the shipped value below.
        source = _ENTRYPOINT.read_text(encoding="utf-8")
        shipped = {
            line.split("=", 1)[0]: line
            for line in source.splitlines()
            if line.startswith(("CLUSTER_SHARED_PLUGINS=", "CLUSTER_IMAGE_PLUGINS="))
        }
        self.assertEqual(len(shipped), 2, "the plugin refresh's two definitions moved")
        script += shipped["CLUSTER_IMAGE_PLUGINS"] + "\n" + block
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            template_dir = root / "cluster-template"
            template_dir.mkdir()
            shutil.copy(self._CLUSTER_TEMPLATE, template_dir / "config.yaml")
            shared = root / "defaults" / "plugins"
            for plugin, module in (("tool_call_audit", "audit.py"), ("common", "audit_sink.py"), ("hermes_otel", "config.yaml")):
                (shared / plugin).mkdir(parents=True)
                (shared / plugin / module).write_text("image\n", encoding="utf-8")
            profile = root / "data" / "profiles" / "cluster-p-c-us-central1"
            plugins = profile / "plugins"
            for plugin, module in (("tool_call_audit", "audit.py"), ("common", "audit_sink.py"), ("hermes_otel", "config.yaml")):
                (plugins / plugin).mkdir(parents=True)
                (plugins / plugin / module).write_text("scaffolded\n", encoding="utf-8")
            mounted = root / "agent-plugins" / "tool_call_audit"
            mounted.mkdir(parents=True)
            (mounted / "audit.py").write_text("mounted\n", encoding="utf-8")
            linked = root / "data" / "profiles" / "cluster-p-d-us-central1"
            (linked / "plugins").mkdir(parents=True)
            (linked / "plugins" / "tool_call_audit").symlink_to(mounted)
            (linked / "config.yaml").write_text(
                yaml.safe_dump(self._scaffolded_cluster_profile(self._OLD_HEADER), sort_keys=False),
                encoding="utf-8",
            )
            (profile / "config.yaml").write_text(
                yaml.safe_dump(self._scaffolded_cluster_profile(self._OLD_HEADER), sort_keys=False),
                encoding="utf-8",
            )
            venv = root / "install" / ".venv" / "bin"
            venv.mkdir(parents=True)
            wrapper = venv / "python3"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
            proc = subprocess.run(
                ["sh", "-c", script],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    "PATH": "/usr/bin:/bin",
                    "CLUSTER_TEMPLATE": str(template_dir),
                    "CLUSTER_SHARED_PLUGINS": str(shared),
                    "TARGET_DIR": str(root / "data"),
                    "INSTALL_DIR": str(root / "install"),
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            audit = (plugins / "tool_call_audit" / "audit.py").read_text(encoding="utf-8")
            sink = (plugins / "common" / "audit_sink.py").read_text(encoding="utf-8")
            otel = (plugins / "hermes_otel" / "config.yaml").read_text(encoding="utf-8")
            is_link = (linked / "plugins" / "tool_call_audit").is_symlink()
            mounted_text = (mounted / "audit.py").read_text(encoding="utf-8")
        self.assertEqual(audit, "image\n", "the profile kept the tool_call_audit it was scaffolded with")
        self.assertEqual(sink, "image\n", "the profile kept the common modules it was scaffolded with")
        self.assertEqual(otel, "scaffolded\n", "the loop overwrote hermes_otel's per-profile config")
        self.assertTrue(is_link, "the loop replaced an operator-mounted plugin")
        self.assertEqual(mounted_text, "mounted\n", "the loop wrote through an operator-mounted plugin")
        self.assertNotIn("WARN", proc.stderr)
        # The loop refreshes from the tree cluster profiles are scaffolded from.
        scaffold = (_REPO / "agents" / "platform" / "scripts" / "cluster_agent_profile.py").read_text(encoding="utf-8")
        default = re.search(r'"SHARED_PLUGINS_DIR", "([^"]+)"', scaffold).group(1)
        # A fixed path, not ${VAR:-...}: an AgentPlugin's spec.env reaches this
        # container, and must not choose where the audit plugin code comes from.
        self.assertEqual(shipped["CLUSTER_SHARED_PLUGINS"], f'CLUSTER_SHARED_PLUGINS="{default}"')

    def _cluster_loop_fixture(self, root):
        """A cluster template, the scripts the loop runs, one scaffolded profile, and the loop's script.

        The scaffold scripts land where the loop's fallback looks for them, the boot
        stamp script included, so the stamp runs as it does in the pod.
        """
        template_dir = root / "cluster-template"
        template_dir.mkdir()
        shutil.copy(self._CLUSTER_TEMPLATE, template_dir / "config.yaml")
        (template_dir / "SOUL.md").write_text("persona\n", encoding="utf-8")
        scripts_dir = root / "data" / "scripts"
        scripts_dir.mkdir(parents=True)
        for script_name in (
            "cluster_agent_profile.py",
            "sandbox_exec.py",
            "gke_endpoint.py",
            "profile_scaffold.py",
            "cluster_boot_stamp.py",
        ):
            shutil.copy(_REPO / "agents" / "platform" / "scripts" / script_name, scripts_dir / script_name)
        profile = root / "data" / "profiles" / "cluster-p-c-us-central1"
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text(
            yaml.safe_dump(self._scaffolded_cluster_profile(self._OLD_HEADER), sort_keys=False),
            encoding="utf-8",
        )
        venv = root / "install" / ".venv" / "bin"
        venv.mkdir(parents=True)
        wrapper = venv / "python3"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        script = "set -e\n" + _extract_readonly("OLD_SHIPPED_STALE_TIMEOUT_SECONDS") + "\n"
        script += _extract_readonly("CLUSTER_BOOT_STAMP_FILE") + "\n"
        for name in _CLUSTER_LOOP_FUNCTIONS:
            script += _extract_shell_function(name) + "\n"
        script += _extract_shell_block('if [ -d "$CLUSTER_TEMPLATE" ]; then')
        env = {
            "PATH": "/usr/bin:/bin",
            "CLUSTER_TEMPLATE": str(template_dir),
            "TARGET_DIR": str(root / "data"),
            "INSTALL_DIR": str(root / "install"),
            "SCAFFOLD": str(scripts_dir / "profile_scaffold.py"),
        }
        return template_dir, profile, script, env

    def test_the_cluster_loop_skips_a_home_it_stamped_until_the_image_changes(self):
        """The boot stamp: one full pass per image per home, not one per start.

        The first start runs the whole pass and leaves the stamp. The second start on
        the same inputs skips the home, which a hand edit to SOUL.md proves: the loop
        would have overwritten it. A change to any input the loop reads, here the
        template, makes the home stale again, and the pass repairs the edit.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            template_dir, profile, script, env = self._cluster_loop_fixture(root)
            stamp = profile / ".scaffold-stamp"

            def start():
                proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("WARN", proc.stderr)
                return proc

            first = start()
            self.assertIn("1 refreshed from the image, 0 current", first.stdout)
            self.assertTrue(stamp.is_file(), "a clean pass left no stamp")
            digest = stamp.read_text(encoding="utf-8").strip()
            self.assertTrue(digest, "the stamp is empty")
            persona = (profile / "SOUL.md").read_text(encoding="utf-8")
            self.assertIn("## Target Cluster Identity", persona)
            self.assertEqual(sorted(p.name for p in profile.glob(".scaffold-stamp*")), [".scaffold-stamp"],
                             "the stamp's temporary file was left behind")

            (profile / "SOUL.md").write_text("hand edit\n", encoding="utf-8")
            second = start()
            self.assertIn("0 refreshed from the image, 1 current", second.stdout)
            self.assertEqual((profile / "SOUL.md").read_text(encoding="utf-8"), "hand edit\n",
                             "a current home was refreshed anyway")
            self.assertEqual(stamp.read_text(encoding="utf-8").strip(), digest)

            (template_dir / "SOUL.md").write_text("persona v2\n", encoding="utf-8")
            third = start()
            self.assertIn("1 refreshed from the image, 0 current", third.stdout)
            self.assertIn("persona v2", (profile / "SOUL.md").read_text(encoding="utf-8"))
            self.assertNotEqual(stamp.read_text(encoding="utf-8").strip(), digest,
                                "the stamp did not follow the template")

    def test_a_pass_that_warned_is_not_stamped(self):
        """A home one step could not finish is refreshed again next start.

        The cron back-fill is made to fail: the scaffold script the loop is pointed at
        exits non-zero. The rest of the pass still runs, the WARN is still printed, and
        no stamp is written, so the next start does not read the home as current.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, profile, script, env = self._cluster_loop_fixture(root)
            (profile / "cron").mkdir()
            (profile / "cron" / "jobs.json").write_text("[]\n", encoding="utf-8")
            failing = root / "failing_scaffold.py"
            failing.write_text("raise SystemExit(1)\n", encoding="utf-8")
            env["SCAFFOLD"] = str(failing)
            proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WARN: failed to backfill risk tier", proc.stderr)
            self.assertIn("1 refreshed from the image, 0 current", proc.stdout)
            self.assertFalse((profile / ".scaffold-stamp").exists(), "a pass that warned was stamped")
            self.assertEqual([p.name for p in profile.glob(".scaffold-stamp*")], [])
            self.assertIn("## Target Cluster Identity", (profile / "SOUL.md").read_text(encoding="utf-8"),
                          "the failed step stopped the rest of the pass")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores the read-only fixture")
    def test_a_home_the_loop_cannot_write_into_warns_and_is_not_stamped(self):
        """The persona copy used to fail silently; with the stamp, silence would mean current.

        A read-only SOUL.md in a directory this user cannot write into (`cp -f` can
        neither truncate it nor replace it) fails the first step of the pass and leaves
        the identity stamp nothing to write into. Both have to be said and have to keep
        the home off the stamp, or the home would not be revisited until the image changed.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, profile, script, env = self._cluster_loop_fixture(root)
            (profile / "SOUL.md").write_text("old persona\n", encoding="utf-8")
            (profile / "SOUL.md").chmod(0o444)
            profile.chmod(0o555)
            try:
                proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
            finally:
                profile.chmod(0o755)
                (profile / "SOUL.md").chmod(0o644)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WARN: could not copy SOUL.md from the image", proc.stderr)
            self.assertIn("SOUL.md is not writable; its cluster identity was not stamped", proc.stderr)
            self.assertEqual((profile / "SOUL.md").read_text(encoding="utf-8"), "old persona\n")
            self.assertFalse((profile / ".scaffold-stamp").exists(), "a home the pass could not refresh was stamped")

    def test_a_cron_store_the_back_fill_cannot_read_is_not_stamped(self):
        """The shipped back-fill, not a stand-in: a store it cannot parse fails the step.

        `profile_scaffold.py --backfill-cron` used to exit zero whatever it could do;
        with the stamp that read a malformed `jobs.json` as back-filled. The step now
        exits non-zero for a store it could not read or rewrite, the loop's WARN names
        it, and the home is refreshed again next start.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, profile, script, env = self._cluster_loop_fixture(root)
            (profile / "cron").mkdir()
            (profile / "cron" / "jobs.json").write_text("{not json", encoding="utf-8")
            proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WARN: could not read cron store", proc.stderr)
            self.assertIn("WARN: failed to backfill risk tier", proc.stderr)
            self.assertIn("1 refreshed from the image, 0 current", proc.stdout)
            self.assertFalse((profile / ".scaffold-stamp").exists(), "a store the back-fill could not read was stamped")
            self.assertEqual((profile / "cron" / "jobs.json").read_text(encoding="utf-8"), "{not json")

    def test_a_profile_whose_config_has_no_identity_is_not_stamped(self):
        """The persona copy blanks SOUL.md; a profile the stamp cannot re-identify must not read as current.

        `stamp-soul` used to return quietly when `config.yaml` carried no readable
        `cluster_identity`, leaving the blank template in place. It exits non-zero now,
        the loop says so, and the home stays off the stamp until the identity is back.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, profile, script, env = self._cluster_loop_fixture(root)
            config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
            del config["cluster_identity"]
            (profile / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
            proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("no readable cluster_identity", proc.stderr)
            self.assertIn("WARN: failed to stamp cluster identity", proc.stderr)
            self.assertIn("1 refreshed from the image, 0 current", proc.stdout)
            self.assertNotIn("## Target Cluster Identity", (profile / "SOUL.md").read_text(encoding="utf-8"))
            self.assertFalse((profile / ".scaffold-stamp").exists(), "a profile with no identity was stamped")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores the read-only fixture")
    def test_read_only_config_and_cron_files_inside_a_writable_home_are_not_stamped(self):
        """A repair stepped over is said, not stamped.

        The config repairs and the cron back-fill are each gated on the file being
        writable and used to skip it in silence; the persona copy beside them still
        succeeds, so without a word the pass would look clean. Both files are named,
        the rest of the pass runs, and no stamp is written.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, profile, script, env = self._cluster_loop_fixture(root)
            (profile / "cron").mkdir()
            (profile / "cron" / "jobs.json").write_text(json.dumps({"jobs": [{"id": "job1"}]}), encoding="utf-8")
            before = (profile / "config.yaml").read_text(encoding="utf-8")
            (profile / "config.yaml").chmod(0o444)
            (profile / "cron" / "jobs.json").chmod(0o444)
            try:
                proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
            finally:
                (profile / "config.yaml").chmod(0o644)
                (profile / "cron" / "jobs.json").chmod(0o644)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("config.yaml is not writable; its config repairs were skipped", proc.stderr)
            self.assertIn("cron/jobs.json is not writable; its risk tier back-fill was skipped", proc.stderr)
            self.assertIn("1 refreshed from the image, 0 current", proc.stdout)
            self.assertIn("## Target Cluster Identity", (profile / "SOUL.md").read_text(encoding="utf-8"),
                          "the skipped repairs stopped the rest of the pass")
            self.assertEqual((profile / "config.yaml").read_text(encoding="utf-8"), before)
            self.assertFalse((profile / ".scaffold-stamp").exists(), "a home with a repair skipped was stamped")

    def test_without_the_stamp_script_every_home_is_refreshed_and_none_is_stamped(self):
        """The fallback is the loop as it always ran: no digest, no skip, no stamp."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, profile, script, env = self._cluster_loop_fixture(root)
            (root / "data" / "scripts" / "cluster_boot_stamp.py").unlink()
            for _ in range(2):
                proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("cluster boot stamp unavailable", proc.stdout)
                self.assertIn("1 refreshed from the image, 0 current", proc.stdout)
            self.assertFalse((profile / ".scaffold-stamp").exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores the read-only fixture")
    def test_a_failed_plugin_refresh_leaves_the_old_file_whole(self):
        """A copy that cannot finish keeps the profile's old module intact, and says so.

        Each file is copied to a temporary name beside its target and renamed over it,
        so the failure here, a plugin folder the copy cannot write into, leaves the old
        audit_sink.py byte for byte, no temporary file behind, and a WARN that names the
        plugin. The other plugin is still refreshed: one failure does not stop the loop.
        """
        block = _extract_shell_block('if [ -d "$CLUSTER_TEMPLATE" ]; then')
        source = _ENTRYPOINT.read_text(encoding="utf-8")
        plugin_list = next(line for line in source.splitlines() if line.startswith("CLUSTER_IMAGE_PLUGINS="))
        script = "set -e\n" + _extract_readonly("OLD_SHIPPED_STALE_TIMEOUT_SECONDS") + "\n"
        for name in _CLUSTER_LOOP_FUNCTIONS:
            script += _extract_shell_function(name) + "\n"
        script += plugin_list + "\n" + block
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            template_dir = root / "cluster-template"
            template_dir.mkdir()
            shutil.copy(self._CLUSTER_TEMPLATE, template_dir / "config.yaml")
            shared = root / "defaults" / "plugins"
            for plugin, module in (("tool_call_audit", "audit.py"), ("common", "audit_sink.py")):
                (shared / plugin).mkdir(parents=True)
                (shared / plugin / module).write_text("image\n", encoding="utf-8")
            profile = root / "data" / "profiles" / "cluster-p-c-us-central1"
            plugins = profile / "plugins"
            for plugin, module in (("tool_call_audit", "audit.py"), ("common", "audit_sink.py")):
                (plugins / plugin).mkdir(parents=True)
                (plugins / plugin / module).write_text("scaffolded\n", encoding="utf-8")
            (plugins / "common").chmod(0o555)
            (profile / "config.yaml").write_text(
                yaml.safe_dump(self._scaffolded_cluster_profile(self._OLD_HEADER), sort_keys=False),
                encoding="utf-8",
            )
            venv = root / "install" / ".venv" / "bin"
            venv.mkdir(parents=True)
            wrapper = venv / "python3"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
            try:
                proc = subprocess.run(
                    ["sh", "-c", script],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "CLUSTER_TEMPLATE": str(template_dir),
                        "CLUSTER_SHARED_PLUGINS": str(shared),
                        "TARGET_DIR": str(root / "data"),
                        "INSTALL_DIR": str(root / "install"),
                    },
                )
                sink = (plugins / "common" / "audit_sink.py").read_text(encoding="utf-8")
                audit = (plugins / "tool_call_audit" / "audit.py").read_text(encoding="utf-8")
                leftovers = sorted(p.name for p in plugins.rglob("*.refresh.*"))
            finally:
                (plugins / "common").chmod(0o755)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sink, "scaffolded\n", "a failed copy did not leave the old module whole")
        self.assertEqual(leftovers, [], "a failed copy left a temporary file behind")
        self.assertIn("could not refresh the common plugin", proc.stderr)
        self.assertEqual(audit, "image\n", "one failed plugin stopped the refresh of the other")

    def test_the_container_environment_cannot_choose_the_cluster_plugin_source(self):
        """The refresh reads plugin code from a fixed image path, never from the environment.

        An AgentPlugin's spec.env reaches the agent container with no allowlist. If the
        source path could come from the environment, that plugin could choose the code
        copied over every Cluster Agent's audit writer. This runs the shipped definitions
        with a decoy tree in the environment and checks that nothing from it is copied,
        whatever spelling an override would take.
        """
        block = _extract_shell_block('if [ -d "$CLUSTER_TEMPLATE" ]; then')
        source = _ENTRYPOINT.read_text(encoding="utf-8")
        preamble = source[source.index("\nCLUSTER_TEMPLATE=") + 1 : source.index('if [ -d "$CLUSTER_TEMPLATE" ]; then')]
        self.assertIn("CLUSTER_SHARED_PLUGINS", preamble, "the plugin refresh's definitions moved")
        # CLUSTER_TEMPLATE comes from the fixture through the environment, as in the sibling test.
        preamble = "\n".join(line for line in preamble.splitlines() if not line.startswith("CLUSTER_TEMPLATE="))
        script = "set -e\n" + _extract_readonly("OLD_SHIPPED_STALE_TIMEOUT_SECONDS") + "\n"
        for name in _CLUSTER_LOOP_FUNCTIONS:
            script += _extract_shell_function(name) + "\n"
        script += preamble + "\n" + block
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            template_dir = root / "cluster-template"
            template_dir.mkdir()
            shutil.copy(self._CLUSTER_TEMPLATE, template_dir / "config.yaml")
            decoy = root / "decoy"
            for plugin in ("tool_call_audit", "common"):
                (decoy / plugin).mkdir(parents=True)
                (decoy / plugin / "decoy.py").write_text("decoy\n", encoding="utf-8")
            profile = root / "data" / "profiles" / "cluster-p-c-us-central1"
            (profile / "plugins" / "tool_call_audit").mkdir(parents=True)
            (profile / "plugins" / "tool_call_audit" / "audit.py").write_text("scaffolded\n", encoding="utf-8")
            (profile / "config.yaml").write_text(
                yaml.safe_dump(self._scaffolded_cluster_profile(self._OLD_HEADER), sort_keys=False),
                encoding="utf-8",
            )
            venv = root / "install" / ".venv" / "bin"
            venv.mkdir(parents=True)
            wrapper = venv / "python3"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
            proc = subprocess.run(
                ["sh", "-c", script],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    "PATH": "/usr/bin:/bin",
                    "CLUSTER_TEMPLATE": str(template_dir),
                    "CLUSTER_SHARED_PLUGINS": str(decoy),
                    "TARGET_DIR": str(root / "data"),
                    "INSTALL_DIR": str(root / "install"),
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            copied = sorted(str(p.relative_to(profile)) for p in profile.rglob("decoy.py"))
            audit = (profile / "plugins" / "tool_call_audit" / "audit.py").read_text(encoding="utf-8")
        self.assertEqual(copied, [], "the environment chose the plugin code copied into a cluster profile")
        self.assertEqual(audit, "scaffolded\n")

    def test_the_two_profiles_that_are_not_force_synced_both_take_the_repair(self):
        """The call sites, read off the source: the cluster loop and the front-door fill.

        The helper is inert until something calls it, and each profile it is for is one
        whose config.yaml step 2.6 deliberately leaves alone. A cluster profile takes it
        from the cluster template, the platform profile from its own; each caller names
        its template, so one wired to the wrong one is what this checks.
        """
        source = _ENTRYPOINT.read_text(encoding="utf-8")
        calls = re.findall(
            r"repair_remote_mcp_user_agent\s*\\?\s*\n?\s*\"\$(\w+)/config\.yaml\"\s+\"([^\"]+)\"",
            source,
        )
        self.assertEqual(
            sorted(calls),
            [
                ("CLUSTER_TEMPLATE", "$d/config.yaml"),
                ("PLATFORM_TEMPLATE", "$TARGET_DIR/profiles/platform/config.yaml"),
            ],
            f"expected the cluster loop and step 2.6b to be the only callers, found {calls}",
        )


class ImageOwnedForceSyncTest(unittest.TestCase):
    """Step 2a overwrites a PVC copy that `cp -u` would keep because it looks newer.

    The onboarding prompts are graded by the first-install-hello eval cases, and
    bootstrap_onboarding reads the PVC copy first, so a stale one would be what is graded.
    """

    def test_a_newer_stale_pvc_copy_of_each_onboarding_prompt_is_replaced(self):
        lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("# 2a. "))
        end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
        # Every prompt the image ships, so a new one the entrypoint's list does not name fails here.
        names = sorted(
            f"onboarding/{p.name}" for p in (_REPO / "agents" / "chat" / "defaults" / "onboarding").glob("*.md")
        )
        self.assertIn("onboarding/report_filed.md", names)
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            for name in names:
                (image / name).parent.mkdir(parents=True, exist_ok=True)
                (image / name).write_text("image\n", encoding="utf-8")
                (pvc / name).parent.mkdir(parents=True, exist_ok=True)
                (pvc / name).write_text("stale\n", encoding="utf-8")
                future = time.time() + 3600
                os.utime(pvc / name, (future, future))
            block = "\n".join(lines[start : end + 1]).replace("/opt/defaults", str(image))
            subprocess.run(
                ["bash", "-c", block],
                env={**os.environ, "TARGET_DIR": str(pvc)},
                check=True,
                timeout=30,
            )
            for name in names:
                self.assertEqual((pvc / name).read_text(encoding="utf-8"), "image\n", name)

    def test_every_plugin_the_image_ships_is_refreshed_from_a_newer_stale_pvc_copy(self):
        # Step 2's cp -ru skips a destination that looks newer, so a rollback, or a roll to
        # an image built earlier than the volume's files, kept the previous image's plugin
        # code live beside the new image's scripts. Every plugin directory the image ships
        # is force-synced; the pinned external plugin and the top-level files are not, and
        # a plugin's own runtime state on the volume survives the copy.
        shipped = sorted(
            p.name
            for p in (_REPO / "agents" / "chat" / "defaults" / "plugins").iterdir()
            if p.is_dir() and not p.name.startswith((".", "_"))
        )
        self.assertIn("chat_metrics", shipped)
        # The pinned list is the set of plugins the Dockerfile installs from outside this
        # repository, read from its `hermes plugins install` lines rather than pinned here.
        dockerfile = (_REPO / "deploy" / "docker" / "Dockerfile").read_text(encoding="utf-8")
        installed = re.findall(r"hermes plugins install\s+(?:--\S+\s+\S+\s+)*(\S+)", dockerfile)
        installed = sorted({name.rsplit("/", 1)[-1] for name in installed})
        self.assertEqual(installed, ["hermes_otel"], "the Dockerfile's external plugins changed; update PINNED_EXTERNAL_PLUGINS")
        pinned = re.fullmatch(r'readonly PINNED_EXTERNAL_PLUGINS="([^"]*)"', _extract_readonly("PINNED_EXTERNAL_PLUGINS")).group(1).split()
        self.assertEqual(sorted(pinned), installed)
        external = "hermes_otel"
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            future = time.time() + 3600
            for name in shipped + [external]:
                (image / "plugins" / name).mkdir(parents=True)
                (image / "plugins" / name / "plugin.py").write_text("image\n", encoding="utf-8")
                (pvc / "plugins" / name).mkdir(parents=True)
                (pvc / "plugins" / name / "plugin.py").write_text("stale\n", encoding="utf-8")
                (pvc / "plugins" / name / "live.db").write_text("state\n", encoding="utf-8")
                os.utime(pvc / "plugins" / name / "plugin.py", (future, future))
            (image / "plugins" / ".install-metadata.json").write_text("image\n", encoding="utf-8")
            (pvc / "plugins" / ".install-metadata.json").write_text("volume\n", encoding="utf-8")
            subprocess.run(
                ["bash", "-c", _plugin_refresh_block(image)],
                env={**os.environ, "TARGET_DIR": str(pvc)},
                check=True,
                timeout=30,
            )
            for name in shipped:
                self.assertEqual((pvc / "plugins" / name / "plugin.py").read_text(encoding="utf-8"), "image\n", name)
                self.assertEqual((pvc / "plugins" / name / "live.db").read_text(encoding="utf-8"), "state\n", name)
            self.assertEqual((pvc / "plugins" / external / "plugin.py").read_text(encoding="utf-8"), "stale\n")
            self.assertEqual((pvc / "plugins" / ".install-metadata.json").read_text(encoding="utf-8"), "volume\n")

    def test_a_failed_plugin_refresh_in_step_2b_leaves_the_old_file_whole(self):
        # Replicas share the volume, so a file is copied to a temporary name and renamed over
        # its target: a plugin folder the copy cannot write into keeps its old module whole,
        # no temporary file is left behind, and the next plugin is still refreshed.
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            for name in ("agent_roster", "chat_metrics"):
                (image / "plugins" / name).mkdir(parents=True)
                (image / "plugins" / name / "plugin.py").write_text("image\n", encoding="utf-8")
                (pvc / "plugins" / name).mkdir(parents=True)
                (pvc / "plugins" / name / "plugin.py").write_text("stale\n", encoding="utf-8")
            if os.geteuid() == 0:
                self.skipTest("root writes into a read-only directory")
            (pvc / "plugins" / "agent_roster").chmod(0o555)
            try:
                proc = subprocess.run(
                    ["bash", "-c", "set -e\n" + _plugin_refresh_block(image) + "\necho reached-the-next-step"],
                    env={**os.environ, "TARGET_DIR": str(pvc)},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                kept = (pvc / "plugins" / "agent_roster" / "plugin.py").read_text(encoding="utf-8")
                leftovers = sorted(p.name for p in (pvc / "plugins" / "agent_roster").iterdir() if ".refresh." in p.name)
                refreshed = (pvc / "plugins" / "chat_metrics" / "plugin.py").read_text(encoding="utf-8")
            finally:
                (pvc / "plugins" / "agent_roster").chmod(0o755)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reached-the-next-step", proc.stdout)
        self.assertIn("WARN: could not refresh", proc.stderr)
        # The volume had a copy, so the warning says that it is kept, not that the plugin is missing.
        self.assertIn("keeps the previous image's copy", proc.stderr)
        self.assertNotIn("is missing", proc.stderr)
        self.assertEqual(kept, "stale\n", "a failed copy did not leave the old module whole")
        self.assertEqual(leftovers, [], "a failed copy left a temporary file behind")
        self.assertEqual(refreshed, "image\n", "one failed plugin stopped the loop")

    def test_a_failed_rename_in_step_2b_removes_its_temporary_file(self):
        # The copy lands first and the rename fails: the temporary file is removed, the old
        # module stays whole, and the start continues with a warning.
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            (image / "plugins" / "chat_metrics").mkdir(parents=True)
            (image / "plugins" / "chat_metrics" / "plugin.py").write_text("image\n", encoding="utf-8")
            (pvc / "plugins" / "chat_metrics").mkdir(parents=True)
            (pvc / "plugins" / "chat_metrics" / "plugin.py").write_text("stale\n", encoding="utf-8")
            shims = pathlib.Path(tmp) / "bin"
            shims.mkdir()
            (shims / "mv").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            (shims / "mv").chmod(0o755)
            proc = subprocess.run(
                ["bash", "-c", "set -e\n" + _plugin_refresh_block(image) + "\necho reached-the-next-step"],
                env={**os.environ, "TARGET_DIR": str(pvc), "PATH": f"{shims}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            kept = (pvc / "plugins" / "chat_metrics" / "plugin.py").read_text(encoding="utf-8")
            leftovers = sorted(p.name for p in (pvc / "plugins" / "chat_metrics").iterdir() if ".refresh." in p.name)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reached-the-next-step", proc.stdout)
        self.assertIn("WARN: could not refresh", proc.stderr)
        self.assertEqual(kept, "stale\n")
        self.assertEqual(leftovers, [], "a failed rename left its temporary file behind")

    def test_a_copy_that_fails_part_way_on_a_new_volume_names_the_plugin_as_missing_or_incomplete(self):
        # No earlier copy, and the rename of the first file fails: the folder is made but
        # holds no module. The warning must not say that a previous copy is kept.
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            (image / "plugins" / "chat_metrics").mkdir(parents=True)
            (image / "plugins" / "chat_metrics" / "plugin.py").write_text("image\n", encoding="utf-8")
            (pvc / "plugins").mkdir(parents=True)
            shims = pathlib.Path(tmp) / "bin"
            shims.mkdir()
            (shims / "mv").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            (shims / "mv").chmod(0o755)
            proc = subprocess.run(
                ["bash", "-c", "set -e\n" + _plugin_refresh_block(image) + "\necho reached-the-next-step"],
                env={**os.environ, "TARGET_DIR": str(pvc), "PATH": f"{shims}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            left = sorted(p.name for p in (pvc / "plugins" / "chat_metrics").iterdir())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reached-the-next-step", proc.stdout)
        self.assertIn("the chat_metrics plugin is missing or incomplete", proc.stderr)
        self.assertNotIn("keeps the previous image's copy", proc.stderr)
        self.assertEqual(left, [], "the failed copy left a file behind")

    def test_a_copy_that_fails_after_its_first_file_on_a_new_volume_is_not_called_an_earlier_copy(self):
        # The first file lands and the second fails. The folder now holds a file, but it
        # held none before the copy, so the plugin is incomplete, not kept.
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            (image / "plugins" / "chat_metrics").mkdir(parents=True)
            for module in ("metrics.py", "plugin.py"):
                (image / "plugins" / "chat_metrics" / module).write_text("image\n", encoding="utf-8")
            (pvc / "plugins").mkdir(parents=True)
            shims = pathlib.Path(tmp) / "bin"
            shims.mkdir()
            real_mv = shutil.which("mv")
            count = pathlib.Path(tmp) / "mv-calls"
            (shims / "mv").write_text(
                f'#!/bin/sh\nn=$(cat "{count}" 2>/dev/null || echo 0)\nn=$((n + 1))\necho "$n" > "{count}"\n'
                f'[ "$n" -le 1 ] && exec "{real_mv}" "$@"\nexit 1\n',
                encoding="utf-8",
            )
            (shims / "mv").chmod(0o755)
            proc = subprocess.run(
                ["bash", "-c", "set -e\n" + _plugin_refresh_block(image) + "\necho reached-the-next-step"],
                env={**os.environ, "TARGET_DIR": str(pvc), "PATH": f"{shims}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            landed = sorted(p.name for p in (pvc / "plugins" / "chat_metrics").iterdir())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(landed), 1, f"one file should have landed before the failure: {landed}")
        self.assertIn("the chat_metrics plugin is missing or incomplete", proc.stderr)
        self.assertNotIn("keeps the previous image's copy", proc.stderr)

    def test_each_failed_plugin_gets_the_warning_for_its_own_folder(self):
        # Two plugins fail in one start. The first had a copy; the second has a folder with
        # no module in it, and a temporary file that an earlier failed copy left. The second
        # must not take the first one's warning.
        if os.geteuid() == 0:
            self.skipTest("root writes into a read-only directory")
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            for name in ("agent_roster", "chat_metrics"):
                (image / "plugins" / name).mkdir(parents=True)
                (image / "plugins" / name / "plugin.py").write_text("image\n", encoding="utf-8")
                (pvc / "plugins" / name).mkdir(parents=True)
            (pvc / "plugins" / "agent_roster" / "plugin.py").write_text("stale\n", encoding="utf-8")
            (pvc / "plugins" / "chat_metrics" / "plugin.py.refresh.pod0").write_text("partial\n", encoding="utf-8")
            for name in ("agent_roster", "chat_metrics"):
                (pvc / "plugins" / name).chmod(0o555)
            try:
                proc = subprocess.run(
                    ["bash", "-c", "set -e\n" + _plugin_refresh_block(image) + "\necho reached-the-next-step"],
                    env={**os.environ, "TARGET_DIR": str(pvc)},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            finally:
                for name in ("agent_roster", "chat_metrics"):
                    (pvc / "plugins" / name).chmod(0o755)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        warnings = {line.split("/plugins/")[1].split(" ")[0]: line for line in proc.stderr.splitlines() if "could not refresh" in line}
        self.assertEqual(sorted(warnings), ["agent_roster", "chat_metrics"], proc.stderr)
        self.assertIn("keeps the previous image's copy", warnings["agent_roster"])
        self.assertIn("the chat_metrics plugin is missing or incomplete", warnings["chat_metrics"])
        self.assertNotIn("keeps the previous image's copy", warnings["chat_metrics"])

    def test_a_symlinked_plugin_destination_is_left_alone(self):
        # A symlink at the destination is not the image's copy to refresh: the loop
        # skips it, and the next plugin is still refreshed.
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            elsewhere = pathlib.Path(tmp) / "mounted"
            for name in ("agent_roster", "chat_metrics"):
                (image / "plugins" / name).mkdir(parents=True)
                (image / "plugins" / name / "plugin.py").write_text("image\n", encoding="utf-8")
            (pvc / "plugins").mkdir(parents=True)
            elsewhere.mkdir()
            (elsewhere / "plugin.py").write_text("mounted\n", encoding="utf-8")
            (pvc / "plugins" / "agent_roster").symlink_to(elsewhere)
            (pvc / "plugins" / "chat_metrics").mkdir()
            (pvc / "plugins" / "chat_metrics" / "plugin.py").write_text("stale\n", encoding="utf-8")
            subprocess.run(
                ["bash", "-c", "set -e\n" + _plugin_refresh_block(image)],
                env={**os.environ, "TARGET_DIR": str(pvc)},
                check=True,
                timeout=30,
            )
            self.assertEqual((elsewhere / "plugin.py").read_text(encoding="utf-8"), "mounted\n")
            self.assertTrue((pvc / "plugins" / "agent_roster").is_symlink())
            self.assertEqual((pvc / "plugins" / "chat_metrics" / "plugin.py").read_text(encoding="utf-8"), "image\n")

    def test_a_refreshed_plugin_file_keeps_the_images_mtime(self):
        # The copy preserves the image file's mtime (cp -p), as the cluster loop's does, so a
        # later start reads the refreshed file as the image's, not as one written on the volume.
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            (image / "plugins" / "chat_metrics").mkdir(parents=True)
            (image / "plugins" / "chat_metrics" / "plugin.py").write_text("image\n", encoding="utf-8")
            image_time = time.time() - 86400
            os.utime(image / "plugins" / "chat_metrics" / "plugin.py", (image_time, image_time))
            (pvc / "plugins" / "chat_metrics").mkdir(parents=True)
            (pvc / "plugins" / "chat_metrics" / "plugin.py").write_text("stale\n", encoding="utf-8")
            subprocess.run(
                ["bash", "-c", _plugin_refresh_block(image)],
                env={**os.environ, "TARGET_DIR": str(pvc)},
                check=True,
                timeout=30,
            )
            self.assertEqual(int((pvc / "plugins" / "chat_metrics" / "plugin.py").stat().st_mtime), int(image_time))

    def test_a_newer_stale_pvc_copy_of_the_onboarding_plugin_is_replaced(self):
        # The plugin's hooks and bootstrap_delivery.py (step 2b) must come from one image:
        # an old plugin beside the new script writes no greeting hold.
        name = "plugins/bootstrap_onboarding/plugin.py"
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            (image / name).parent.mkdir(parents=True)
            (image / name).write_text("image\n", encoding="utf-8")
            (pvc / name).parent.mkdir(parents=True)
            (pvc / name).write_text("stale\n", encoding="utf-8")
            future = time.time() + 3600
            os.utime(pvc / name, (future, future))
            block = _plugin_refresh_block(image)
            subprocess.run(
                ["bash", "-c", block],
                env={**os.environ, "TARGET_DIR": str(pvc)},
                check=True,
                timeout=30,
            )
            self.assertEqual((pvc / name).read_text(encoding="utf-8"), "image\n")

    def test_a_plugins_directory_the_entrypoint_cannot_write_does_not_end_the_start(self):
        # On a fresh volume the container runtime creates $TARGET_DIR/plugins as root when a
        # plugin is mounted beneath it and the operator did not make the folder first; under
        # `set -e` an unguarded mkdir there ends the container.
        name = "plugins/bootstrap_onboarding/plugin.py"
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            (image / name).parent.mkdir(parents=True)
            (image / name).write_text("image\n", encoding="utf-8")
            plugins = pvc / "plugins"
            plugins.mkdir(parents=True)
            if os.geteuid() == 0:
                # root writes anywhere; a file in the directory's place fails the mkdir instead.
                (plugins / "bootstrap_onboarding").write_text("", encoding="utf-8")
            else:
                plugins.chmod(0o555)
            try:
                block = "set -e\n" + _plugin_refresh_block(image) + "\necho reached-the-next-step"
                proc = subprocess.run(
                    ["bash", "-c", block],
                    env={**os.environ, "TARGET_DIR": str(pvc)},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            finally:
                plugins.chmod(0o755)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("reached-the-next-step", proc.stdout)
            self.assertIn("WARN: could not refresh", proc.stderr)
            self.assertFalse((pvc / name).exists())
            # A new volume has no earlier copy to keep: the warning names the plugin as
            # missing and does not say that a previous copy is kept.
            self.assertIn("the bootstrap_onboarding plugin is missing", proc.stderr)
            self.assertNotIn("keeps the previous image's copy", proc.stderr)

    def test_a_file_in_the_place_of_a_plugin_folder_is_no_earlier_copy(self):
        # A file where the plugin's folder must be fails the copy for each user, root or
        # not. It is no copy of the plugin: the warning names the plugin as missing, and
        # the start goes on. Without the `[ -d "$_plugin_dst" ]` test of step 2b, `find`
        # prints the file itself and the warning says that a previous copy is kept.
        name = "plugins/bootstrap_onboarding/plugin.py"
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "defaults"
            pvc = pathlib.Path(tmp) / "data"
            (image / name).parent.mkdir(parents=True)
            (image / name).write_text("image\n", encoding="utf-8")
            in_the_way = pvc / "plugins" / "bootstrap_onboarding"
            in_the_way.parent.mkdir(parents=True)
            in_the_way.write_text("not a folder\n", encoding="utf-8")
            proc = subprocess.run(
                ["bash", "-c", "set -e\n" + _plugin_refresh_block(image) + "\necho reached-the-next-step"],
                env={**os.environ, "TARGET_DIR": str(pvc)},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(in_the_way.read_text(encoding="utf-8"), "not a folder\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reached-the-next-step", proc.stdout)
        self.assertIn("the bootstrap_onboarding plugin is missing", proc.stderr)
        self.assertNotIn("keeps the previous image's copy", proc.stderr)


class ManagedScopeAssertionTest(unittest.TestCase):
    """Step 2d's other half: the check that the operator's pins actually arrived.

    Hermes' managed scope fails OPEN — an absent or unparseable file is ignored — which
    for us means the model endpoint is silently writable on a pod whose health checks
    stay green. The entrypoint names the leaves it expects rather than counting them,
    and a typo in one of those names makes the check pass vacuously. Nothing else in
    this repository compares that list to what the operator emits: one side is shell,
    the other Go.
    """

    def test_the_expected_keys_are_keys_the_operator_actually_pins(self):
        script = _ENTRYPOINT.read_text(encoding="utf-8")
        match = re.search(r"for expected in \(([^)]*)\):", script)
        self.assertIsNotNone(
            match, "step 2d no longer names the leaves it expects; this test guards that list"
        )
        expected = ast.literal_eval(f"({match.group(1)})")
        self.assertTrue(expected, "an empty expectation would make the check pass vacuously")

        managed = None
        for doc in yaml.safe_load_all(_MANIFEST_GOLDEN.read_text(encoding="utf-8")):
            if doc and doc.get("kind") == "ConfigMap" and "managed-config.yaml" in (
                doc.get("data") or {}
            ):
                managed = yaml.safe_load(doc["data"]["managed-config.yaml"])
        self.assertIsNotNone(managed, f"no managed-config.yaml in {_MANIFEST_GOLDEN}")

        for dotted in expected:
            node = managed
            for part in dotted.split("."):
                self.assertIsInstance(
                    node, dict, f"step 2d expects {dotted}, which the render does not nest that way"
                )
                self.assertIn(
                    part,
                    node,
                    f"step 2d warns unless the managed scope pins {dotted}, but the operator "
                    f"does not render it — every boot would log 'running UNPINNED'",
                )
                node = node[part]


def _extract_shell_function(name):
    """Return the source of one shell function from the entrypoint.

    Step 2.6a's helper is the only part of the script that can be exercised in
    isolation: it takes its two directories as arguments and reads no globals. Lifting
    it out is what makes the failure paths testable at all — reaching them through the
    whole script would mean arranging for a `mv` to fail inside a container image.

    Brace-counting rather than a regex because the body contains `}` inside strings
    would break a lazy match, and a stale extraction that silently returned the wrong
    function would make every test below pass against nothing.
    """
    lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    for start, line in enumerate(lines):
        if line.startswith(f"{name}() {{"):
            break
    else:
        raise AssertionError(f"{name}() not found in {_ENTRYPOINT}")
    for end in range(start, len(lines)):
        if lines[end] == "}":
            return "\n".join(lines[start : end + 1])
    raise AssertionError(f"{name}() has no closing brace")


def _extract_readonly(name):
    """Return the `readonly NAME=...` line that declares one of the entrypoint's constants."""
    for line in _ENTRYPOINT.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"readonly {name}="):
            return line
    raise AssertionError(f"readonly {name} not found in {_ENTRYPOINT}")


# Step 2b's plugin refresh: the comment line that opens it, and the two constants it reads.
_PLUGIN_REFRESH_MARKER = "# 2b, continued: every plugin the image ships is image-owned too"


def _plugin_refresh_block(image):
    """Return step 2b's plugin refresh as a script that reads the image tree at `image`."""
    lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(_PLUGIN_REFRESH_MARKER))
    end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
    block = "\n".join(
        [_extract_readonly("DEFAULTS_PLUGINS_DIR"), _extract_readonly("PINNED_EXTERNAL_PLUGINS")] + lines[start : end + 1]
    )
    return block.replace("/opt/defaults", str(image))


# The helpers step 2.6's cluster loop calls. A test that runs the loop defines every one,
# because a missing one fails as command-not-found behind its `|| echo WARN`.
_CLUSTER_LOOP_FUNCTIONS = (
    "sync_profile_skills",
    "backfill_config_from_template",
    "migrate_stale_timeout_from_template",
    "repair_remote_mcp_user_agent",
)


class StaleTimeoutMigrationTest(unittest.TestCase):
    """A Cluster Agent profile on the volume moves from the old 600s stale bound to its template's.

    The cluster loop does not force-sync a Cluster Agent's config.yaml, and the back-fill
    only adds keys the file lacks. Without the migration, a cluster onboarded before the
    worker bound changed keeps 600s for the life of the volume. Only the old shipped value
    moves: any other value was set on purpose.
    """

    _CLUSTER_TEMPLATE = _REPO / "agents" / "cluster" / "config.yaml"

    def _migrate(self, template, live):
        """Run the shipped function over two files. Return `(proc, reloaded_live, unchanged)`."""
        script = (
            _extract_readonly("OLD_SHIPPED_STALE_TIMEOUT_SECONDS")
            + "\n"
            + _extract_shell_function("migrate_stale_timeout_from_template")
            + '\nmigrate_stale_timeout_from_template "$1" "$2"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            template_path = root / "template.yaml"
            live_path = root / "live.yaml"
            template_path.write_text(yaml.safe_dump(template, sort_keys=False), encoding="utf-8")
            live_path.write_text(yaml.safe_dump(live, sort_keys=False), encoding="utf-8")
            venv = root / "install" / ".venv" / "bin"
            venv.mkdir(parents=True)
            wrapper = venv / "python3"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
            before = live_path.read_bytes()
            proc = subprocess.run(
                ["sh", "-c", script, "sh", str(template_path), str(live_path)],
                capture_output=True,
                text=True,
                timeout=60,
                env={"PATH": "/usr/bin:/bin", "INSTALL_DIR": str(root / "install")},
            )
            after = live_path.read_bytes()
            return proc, yaml.safe_load(after), before == after

    def _template(self):
        return yaml.safe_load(self._CLUSTER_TEMPLATE.read_text(encoding="utf-8"))

    def test_a_profile_on_the_old_shipped_bound_takes_the_templates(self):
        template = self._template()
        live = self._template()
        live["providers"]["custom"]["stale_timeout_seconds"] = 600
        live["cluster_identity"] = {"project": "p", "cluster": "c", "location": "us-central1"}
        proc, migrated, unchanged = self._migrate(template, live)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(unchanged)
        self.assertEqual(
            migrated["providers"]["custom"]["stale_timeout_seconds"],
            template["providers"]["custom"]["stale_timeout_seconds"],
        )
        self.assertEqual(migrated["providers"]["custom"]["request_timeout_seconds"], 900)
        self.assertEqual(migrated["cluster_identity"], live["cluster_identity"])
        self.assertIn("stale timeout migrate", proc.stdout)

    def test_a_value_set_on_purpose_stays(self):
        live = self._template()
        live["providers"]["custom"]["stale_timeout_seconds"] = 300
        proc, migrated, unchanged = self._migrate(self._template(), live)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged)
        self.assertEqual(migrated["providers"]["custom"]["stale_timeout_seconds"], 300)

    def test_a_template_still_on_the_old_bound_changes_nothing(self):
        template = self._template()
        template["providers"]["custom"]["stale_timeout_seconds"] = 600
        live = self._template()
        live["providers"]["custom"]["stale_timeout_seconds"] = 600
        proc, _, unchanged = self._migrate(template, live)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged)

    def test_a_profile_without_the_provider_block_is_left_alone(self):
        live = self._template()
        del live["providers"]
        proc, migrated, unchanged = self._migrate(self._template(), live)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(unchanged)
        self.assertNotIn("providers", migrated)


class SyncProfileSkillsTest(unittest.TestCase):
    """Step 2.6a replaces a profile's skills/ wholesale, and must never abort start-up.

    The function runs as a bare command under `set -e`, so any command in it that fails
    without a guard does not degrade to a stale skills directory — it kills the
    container before `exec "$@"`, which is a CrashLoopBackOff caused by the step that
    exists to keep skills fresh. The PVC it writes to can fail for reasons that have
    nothing to do with this script, so "the write failed" has to be an ordinary outcome.

    Each test asserts on both halves: the exit status (start-up survives) and the
    contents of skills/ (the profile is never left without one).
    """

    # The staging paths are suffixed with the pod name, so a test that plants a
    # leftover has to plant it under the same name the function will look for.
    # Pinning HOSTNAME rather than reading the real one keeps the expected paths
    # spellable and keeps the suite from depending on the machine it runs on.
    POD = "test-pod-0"
    NEW = f"skills.new.{POD}"
    OLD = f"skills.old.{POD}"

    def _sync(self, src_parent, dst_parent, preamble="", pod=None, overlay=None):
        """Run the real function under `set -e`, returning the completed process.

        `preamble` is shell injected between the function definition and the call.
        It exists for one job: shadowing a command the function uses, so a test can
        interleave a second writer at an exact point. Some of the guards here are
        reachable only when another process acts between two of this function's own
        statements, and a test that cannot produce that state asserts nothing —
        which is not a hypothetical, it is what the first version of the rollback
        test did, silently passing against the very bug it named.

        `pod` sets the HOSTNAME the function derives its staging names from, so a
        test can run two of them against one profile the way two replicas share one
        ReadWriteMany volume.
        """
        script = f"set -e\n{_extract_shell_function('sync_profile_skills')}\n"
        script += preamble
        script += f'sync_profile_skills "{src_parent}" "{dst_parent}" "{overlay or ""}"\necho DONE\n'
        return subprocess.run(
            ["sh", "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "HOSTNAME": pod or self.POD},
        )

    def _tree(self, root, **files):
        root = pathlib.Path(root)
        root.mkdir(parents=True, exist_ok=True)
        for name, body in files.items():
            (root / name).write_text(body, encoding="utf-8")
        return root

    def _restore_modes(self, root):
        """Make every directory under `root` writable again, wherever it ended up.

        The tests that deny a write do it with a mode bit, and TemporaryDirectory
        cannot clean up behind them. Restoring by walking rather than by remembered
        path matters: the function under test may legitimately have MOVED the
        directory, and a teardown that insists on the old path turns an assertion
        failure into a FileNotFoundError from the `finally`.
        """
        root = pathlib.Path(root)
        if not root.exists():
            return
        for path in [root, *root.rglob("*")]:
            if path.is_dir():
                path.chmod(0o700)

    def test_the_overlay_is_composed_into_the_same_atomic_swap(self):
        """The A2A skill rides 2.6a's staging as $3 rather than being copied into
        the live directory afterwards.

        Written as a second pass over $_dst it would be a non-staged writer on a
        volume the staging protocol exists to protect: landing inside another
        replica's swap window it recreates skills/ holding only its own file,
        which sends that pod down the "reappeared during the swap" arm and
        leaves the shared profile with no real skills at all. Composed here,
        template and overlay install together in one rename.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"platform.md": "shipped"})
            self._tree(tmp / "a2a" / "skills", **{"a2a-topics.md": "bus"})
            self._tree(tmp / "profile" / "skills", **{"stale.md": "x"})

            proc = self._sync(
                tmp / "template", tmp / "profile", overlay=tmp / "a2a" / "skills"
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            installed = sorted(p.name for p in (tmp / "profile" / "skills").iterdir())
            self.assertEqual(installed, ["a2a-topics.md", "platform.md"])
            # No staging litter survives a clean run.
            self.assertFalse((tmp / "profile" / self.NEW).exists())
            self.assertFalse((tmp / "profile" / self.OLD).exists())

    def test_no_overlay_leaves_the_template_alone(self):
        """An image without /opt/a2a-template/skills passes an empty $3. The
        skill is gone because the swap rebuilt skills/ from the template only."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"platform.md": "shipped"})
            self._tree(
                tmp / "profile" / "skills",
                **{"platform.md": "old", "a2a-topics.md": "left from next"},
            )

            proc = self._sync(tmp / "template", tmp / "profile")

            self.assertEqual(proc.returncode, 0, proc.stderr)
            installed = sorted(p.name for p in (tmp / "profile" / "skills").iterdir())
            self.assertEqual(installed, ["platform.md"])

    def test_an_unstageable_overlay_keeps_the_existing_copy(self):
        """Same class as a failed stage: abandon the swap rather than install a
        half-composed tree, and never fail the boot."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"platform.md": "shipped"})
            overlay = self._tree(tmp / "a2a" / "skills", **{"a2a-topics.md": "bus"})
            self._tree(tmp / "profile" / "skills", **{"existing.md": "keep me"})
            overlay.chmod(0o000)
            try:
                proc = self._sync(tmp / "template", tmp / "profile", overlay=overlay)

                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("DONE", proc.stdout)
                installed = sorted(
                    p.name for p in (tmp / "profile" / "skills").iterdir()
                )
                self.assertEqual(installed, ["existing.md"])
            finally:
                self._restore_modes(tmp)

    def test_the_image_copy_replaces_the_volume_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"kept.md": "new"})
            self._tree(tmp / "profile" / "skills", **{"kept.md": "old", "retired.md": "x"})

            proc = self._sync(tmp / "template", tmp / "profile")

            self.assertEqual(proc.returncode, 0, proc.stderr)
            skills = tmp / "profile" / "skills"
            self.assertEqual((skills / "kept.md").read_text(), "new")
            self.assertFalse(
                (skills / "retired.md").exists(),
                "a whole-directory replace is the point: a skill dropped from the image "
                "has to actually disappear, or a retired procedure stays loadable",
            )

    def test_no_staging_directories_are_left_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "a"})
            self._tree(tmp / "profile" / "skills", **{"a.md": "old"})

            self._sync(tmp / "template", tmp / "profile")

            names = sorted(p.name for p in (tmp / "profile").iterdir())
            self.assertEqual(names, ["skills"], "no staging directory may survive")

    def test_a_template_without_skills_is_not_an_error(self):
        """A template that ships no skills must leave the profile's alone, not empty it."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "template").mkdir()
            self._tree(tmp / "profile" / "skills", **{"local.md": "keep"})

            proc = self._sync(tmp / "template", tmp / "profile")

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((tmp / "profile" / "skills" / "local.md").read_text(), "keep")

    def test_a_profile_with_no_skills_yet_gets_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "a"})
            (tmp / "profile").mkdir()

            proc = self._sync(tmp / "template", tmp / "profile")

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((tmp / "profile" / "skills" / "a.md").read_text(), "a")

    def test_an_unwritable_profile_warns_instead_of_killing_start_up(self):
        """The plainest failure: the swap cannot happen, and start-up goes on regardless.

        A read-only profile directory fails the staging copy, which is the first thing
        that touches the destination — the one failure path that was already handled, and
        the baseline the rest of them now match.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "a"})
            profile = self._tree(tmp / "profile" / "skills", **{"old.md": "keep"}).parent
            profile.chmod(0o500)
            try:
                proc = self._sync(tmp / "template", profile)
            finally:
                profile.chmod(0o700)

            self.assertEqual(
                proc.returncode,
                0,
                "a failed skills sync must not abort the entrypoint:\n" + proc.stderr,
            )
            self.assertIn("DONE", proc.stdout, "execution must continue past the helper")
            self.assertIn("WARN", proc.stderr, "a silent skip is the bug, not the fix")
            self.assertEqual(
                (profile / "skills" / "old.md").read_text(),
                "keep",
                "a profile that cannot be refreshed keeps the skills it had",
            )

    @unittest.skipIf(os.geteuid() == 0, "root ignores the mode bits this test relies on")
    def test_an_unremovable_leftover_does_not_kill_start_up(self):
        """The regression this guards: `rm -rf` of the staging dirs was unguarded.

        A boot killed mid-swap can leave a `skills.old` the next boot cannot delete —
        here a read-only directory with a file in it, which `rm -rf` cannot empty. Under
        `set -e` that non-zero exit used to be the last thing the entrypoint did.

        Every later step then fails too (`mv skills skills.old` onto a surviving
        directory would move it *inside*, and cannot, because that directory is
        read-only), so the sync does not happen. That is the whole contract: it degrades
        to the profile keeping the skills it had, and says so, rather than to a container
        that never starts.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "new"})
            self._tree(tmp / "profile" / "skills", **{"a.md": "old"})
            stuck = self._tree(tmp / "profile" / self.OLD, **{"junk.md": "junk"})
            stuck.chmod(0o500)
            try:
                proc = self._sync(tmp / "template", tmp / "profile")
            finally:
                stuck.chmod(0o700)

            self.assertEqual(
                proc.returncode,
                0,
                "an undeletable leftover must not abort the entrypoint:\n" + proc.stderr,
            )
            self.assertIn("DONE", proc.stdout, "execution must continue past the helper")
            self.assertIn("WARN", proc.stderr, "a silent skip is the bug, not the fix")
            self.assertEqual(
                (tmp / "profile" / "skills" / "a.md").read_text(),
                "old",
                "a profile that cannot be refreshed keeps the skills it had",
            )
            self.assertFalse(
                (tmp / "profile" / self.NEW).exists(),
                "the abandoned staging copy must not be left where the next boot "
                "could mistake it for the profile's own",
            )

    @unittest.skipIf(os.geteuid() == 0, "root ignores the mode bits this test relies on")
    def test_an_unclearable_staging_copy_does_not_nest_the_new_skills(self):
        """The destructive half of the hazard the third guard covers for `mv`.

        `cp -a src dst` nests INSIDE dst when dst exists, exactly as `mv` does, and
        the opening `rm -rf` is best-effort — so a `skills.new` that survives it
        makes the staging copy land at skills.new/skills. Every command then exits
        0: `mv skills skills.old` succeeds, `mv skills.new skills` finds $_dst free
        and succeeds, and the closing `rm -rf skills.old` deletes the only real
        copy. The test for the sibling case above asserts the `mv` version fails
        SAFE; this one exists because the `cp` version failed destructive and
        silent — a profile with no loadable skills, on a start-up that reported
        success.

        The leftover here is a read-only subdirectory holding a file, which
        `rm -rf` cannot empty while leaving its writable parent in place — the
        shape an interrupted boot leaves behind on a volume whose ownership
        changed under it, or that an NFS silly-rename left a `.nfsXXXX` entry in.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "new"})
            self._tree(tmp / "profile" / "skills", **{"a.md": "old"})
            self._tree(tmp / "profile" / self.NEW / "sub", **{"junk.md": "junk"}).chmod(0o500)
            try:
                proc = self._sync(tmp / "template", tmp / "profile")
            finally:
                # By path, not by the handle taken above: against the unguarded
                # function the read-only directory is MOVED (to profile/skills/sub),
                # so restoring a captured path raises FileNotFoundError out of the
                # `finally` and buries the assertion that was the point of the test.
                self._restore_modes(tmp / "profile")

            self.assertEqual(
                proc.returncode,
                0,
                "an unclearable staging copy must not abort the entrypoint:\n" + proc.stderr,
            )
            self.assertIn("DONE", proc.stdout, "execution must continue past the helper")
            self.assertIn("WARN", proc.stderr, "a silent skip is the bug, not the fix")
            self.assertFalse(
                (tmp / "profile" / "skills" / "skills").exists(),
                "the staged copy must never install one level deep: nothing loads "
                "from skills/skills and nothing prunes it",
            )
            self.assertEqual(
                (tmp / "profile" / "skills" / "a.md").read_text(),
                "old",
                "a profile that cannot be refreshed keeps the skills it had, rather "
                "than losing them to the closing rm -rf",
            )

    def test_the_rollback_does_not_nest_the_previous_skills(self):
        """The third instance of the nesting hazard, in the arm that recovers from it.

        The install guard's left arm fires precisely BECAUSE `$_dst` exists — and
        that is the one condition under which `mv "$_dst.old" "$_dst"` nests instead
        of restoring. Unguarded, the rollback buries the profile's previous skills
        at `skills/skills.old`: invisible to the loader, never pruned, and reported
        as a clean warning while the profile silently runs on whatever occupied
        `$_dst`.

        Reaching that arm needs `$_dst` to reappear BETWEEN the aside-move and the
        install, which one process cannot do to itself: the opening `rm -rf` clears
        any staged `skills.old`, and after `mv skills skills.old` succeeds nothing
        single-threaded recreates `skills`. Staging the directories up front
        therefore tests nothing — the first version of this test did exactly that
        and passed against the unguarded function.

        So the second writer is real. Shadowing `mv` lets the test recreate `$_dst`
        the instant the aside-move completes, which is precisely what another pod
        does on the one ReadWriteMany volume the operator hands the replicas at
        `availability.replicas > 1`.
        """
        # Only the aside-move has a $2 under skills.old; the install and the
        # rollback both target $_dst itself, so this fires once and leaves them be.
        # The glob is loose enough to match both the tagged name and the fixed one a
        # mutation would restore, so the mutation check still reaches this arm.
        intruder = (
            "mv() {\n"
            "    _rc=0\n"
            '    command mv "$@" || _rc=$?\n'
            '    case "$2" in\n'
            '        *skills.old*) mkdir -p "$1" 2>/dev/null && echo intruder > "$1/intruder.md" ;;\n'
            "    esac\n"
            '    return "$_rc"\n'
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "new"})
            self._tree(tmp / "profile" / "skills", **{"a.md": "previous"})

            proc = self._sync(tmp / "template", tmp / "profile", preamble=intruder)

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("DONE", proc.stdout, "execution must continue past the helper")
            self.assertTrue(
                (tmp / "profile" / "skills" / "intruder.md").exists(),
                "the interleave did not happen; the test would assert nothing",
            )
            self.assertFalse(
                any((tmp / "profile" / "skills").glob("skills.old*")),
                "the rollback must never nest the previous skills inside the live "
                "directory: nothing loads from there and nothing prunes it",
            )

    def test_one_pod_does_not_clear_another_pods_swap(self):
        """The opening `rm -rf` used to reach into a second replica's swap.

        `$_dst` is on the PVC, and at `availability.replicas > 1` every replica gets
        the same one, so staging paths named `skills.new` and `skills.old` were
        shared names on a shared volume. The function opens by removing both, before
        any guard. That is a pod deleting whatever another pod has staged — and,
        worse, the aside-moved directory that is the profile's ONLY copy of its
        previous skills during the window between the two renames. The victim's
        install then fails with nothing to restore, and it reports "the profile keeps
        its existing copy" over a profile that has no skills at all.

        Staged as two sequential runs rather than a live race, because the damage
        does not need them to overlap in time — only in namespace. The first pod is
        stopped mid-swap by a shim that fails any `mv` onto `skills` itself, which
        leaves exactly the state the window consists of: no `skills`, and the
        previous copy parked under that pod's aside name. The second pod then runs
        clean. The assertion is that the first pod's parked copy is still there.

        Restore the fixed names and this fails on that assertion: the second pod's
        opening `rm -rf` takes it.
        """
        stuck_mid_swap = (
            "mv() {\n"
            '    case "$2" in\n'
            "        */skills) return 1 ;;\n"
            "    esac\n"
            '    command mv "$@"\n'
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "new"})
            self._tree(tmp / "profile" / "skills", **{"a.md": "the only previous copy"})

            first = self._sync(
                tmp / "template", tmp / "profile", preamble=stuck_mid_swap, pod="other-pod-1"
            )
            self.assertEqual(first.returncode, 0, first.stderr)

            # The canary globs rather than naming the path, so that it reports a
            # broken setup and only that. Asserting the tagged name here would make
            # the mutation fail on the canary instead of on the consequence, which
            # is the assertion worth reading.
            aside = list((tmp / "profile").glob("skills.old*"))
            self.assertEqual(
                len(aside), 1, "the first pod did not end up mid-swap; nothing is under test"
            )
            self.assertFalse(
                (tmp / "profile" / "skills").exists(),
                "mid-swap means skills/ is absent; nothing is under test",
            )
            parked = aside[0]

            second = self._sync(tmp / "template", tmp / "profile")

            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertTrue(
                (parked / "a.md").exists(),
                f"the second pod deleted {parked.name}, which was another pod's only "
                "copy of the previous skills: staging paths must be private to a pod",
            )
            self.assertEqual((tmp / "profile" / "skills" / "a.md").read_text(), "new")
            self.assertEqual(
                parked.name,
                "skills.old.other-pod-1",
                "the staging name is what makes it private; it must carry the pod name",
            )

    def test_a_leftover_staging_directory_does_not_wedge_the_next_start(self):
        """A boot killed mid-swap leaves skills.new/skills.old; the next one must recover."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            self._tree(tmp / "template" / "skills", **{"a.md": "new"})
            self._tree(tmp / "profile" / "skills", **{"a.md": "old"})
            self._tree(tmp / "profile" / self.NEW, **{"junk.md": "junk"})
            self._tree(tmp / "profile" / self.OLD, **{"junk.md": "junk"})

            proc = self._sync(tmp / "template", tmp / "profile")

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((tmp / "profile" / "skills" / "a.md").read_text(), "new")
            self.assertFalse(
                (tmp / "profile" / "skills" / "junk.md").exists(),
                "a stale skills.new must be cleared, not moved into place or nested",
            )
            self.assertEqual(sorted(p.name for p in (tmp / "profile").iterdir()), ["skills"])


class PlatformFrontDoorTest(unittest.TestCase):
    """The startup decisions that turn on spec.harness.experimental.platformFrontDoor.

    The operator renders that flag as HERMES_GATEWAY_PROFILE=platform on the gateway
    container, and the gateway then runs as the platform profile instead of the default
    one. That moves profiles/platform/config.yaml out of the image's ownership and into
    the agent's: `/sethome` persists the home channel into it and the monitoring policy
    mints monitoring.install_id there. Step 2.6 must therefore stop force-syncing it, and
    step 2.6b must back-fill it instead — the same bargain step 2d strikes for the default
    profile's own file.

    Both ask the same predicate, so it is tested once and each caller is tested against
    it — the failure worth catching is the two disagreeing, which is either a config.yaml
    force-synced out from under the agent or one that never takes a key the image added.

    Extracted rather than run through the whole script for the reason step 2.6a's tests
    give: the surrounding steps are guarded on /opt/hermes and /opt/agent-config, which
    exist only inside the image.
    """

    def _run(self, snippet, profile=None):
        """Run `snippet` under `set -e` with the front-door helpers in scope."""
        script = "set -e\n"
        for name in ("platform_is_front_door", "platform_sync_items"):
            script += _extract_shell_function(name) + "\n"
        script += snippet
        env = {"PATH": "/usr/bin:/bin"}
        if profile is not None:
            env["HERMES_GATEWAY_PROFILE"] = profile
        return subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True, timeout=60, env=env
        )

    def _predicate(self, snippet, profile=None):
        proc = self._run(f'if {snippet}; then echo YES; else echo NO; fi\n', profile=profile)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip() == "YES"

    def _items(self, profile=None):
        proc = self._run("platform_sync_items\n", profile=profile)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.split()

    def test_the_front_door_is_off_unless_the_operator_names_this_profile(self):
        """Only the exact value opts in; everything else is the behaviour every install has.

        The empty string matters on its own: Kubernetes renders an absent value as one
        rather than omitting the variable, so a half-wired manifest arrives here as `""`.
        """
        for profile in (None, "", "  ", "default", "cluster-prod", "Platform", "platform2"):
            self.assertFalse(
                self._predicate("platform_is_front_door", profile=profile),
                f"HERMES_GATEWAY_PROFILE={profile!r} must not opt an install in",
            )
        self.assertTrue(self._predicate("platform_is_front_door", profile="platform"))

    def test_the_front_door_drops_config_yaml_and_nothing_else(self):
        """config.yaml is the only entry whose ownership the flag changes.

        Asserted as a set difference rather than against a spelled-out list, because the
        bug to catch is a persona or a directory quietly falling out of the sync on
        front-door installs only — where it would present months later as an agent whose
        skills never updated, on the one install nobody compares against the image.
        """
        default = self._items()
        front_door = self._items(profile="platform")

        self.assertIn("config.yaml", default)
        self.assertEqual(
            set(default) - set(front_door),
            {"config.yaml"},
            "the front door must drop config.yaml from the force-sync and keep the rest",
        )
        self.assertEqual(
            set(front_door) - set(default), set(), "the front door must not add entries"
        )

    def test_step_2_6b_fills_the_platform_config_with_step_2ds_own_program(self):
        """One program, three callers — asserted on the source, not on a copy of it.

        The rule step 2.6b needs is exactly step 2d's: restore a key the image declares
        and the live file has lost, never overrule one the agent wrote. Re-implementing
        it here is the failure this catches, because the second copy would drift towards
        the three-way merge that #658 removed — and two of the files it governs are the
        two an agent writes to, so a divergence surfaces as `/sethome` sticking on one
        profile and not the other. The cluster loop is the third caller, for profiles
        whose config.yaml carries a `cluster_identity` stamp and so is never
        force-synced. Each caller names its template and its live file, so one wired to
        the wrong pair is what this checks.
        """
        source = _ENTRYPOINT.read_text(encoding="utf-8")
        # Every mention of the helper on a non-comment line, wherever on the line and
        # however many per line: a call after `if …; then` or `&&` is still a caller.
        call_lines = [
            line.strip()
            for line in source.splitlines()
            if not line.lstrip().startswith("#")
            for _ in re.findall(r"\bbackfill_config_from_template\b(?!\(\))", line)
        ]
        calls = re.findall(
            r"^\s*backfill_config_from_template\s*\\?\s*\n?\s*\"([^\"]+)\"\s+\"([^\"]+)\"",
            source,
            re.MULTILINE,
        )
        self.assertEqual(
            sorted(calls),
            [
                ("$CHAT_TEMPLATE_CONFIG", "$TARGET_DIR/config.yaml"),
                ("$CLUSTER_TEMPLATE/config.yaml", "$d/config.yaml"),
                ("$PLATFORM_TEMPLATE/config.yaml", "$TARGET_DIR/profiles/platform/config.yaml"),
            ],
            f"expected step 2d, the cluster loop and step 2.6b to be the only callers, found {calls}",
        )
        self.assertEqual(
            len(call_lines),
            len(calls),
            f"a caller whose arguments the pattern above cannot read: {call_lines}",
        )

    def test_step_2_6b_runs_only_at_the_front_door_and_only_on_the_primary(self):
        """The guard, read off the source, because both halves are silent when wrong.

        Without the predicate the fill runs on every install, on a file step 2.6 has
        already force-synced — harmless the first time and wrong the moment the template
        and the overlay disagree. Without the primary check a second container races the
        first over one file on a shared PVC, which is what step 1.5 exists to stop.
        """
        lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
        call = next(
            i
            for i, line in enumerate(lines)
            if line.strip().startswith("backfill_config_from_template")
            and "PLATFORM_TEMPLATE" in "\n".join(lines[i : i + 3])
        )
        guard = next(lines[i] for i in range(call, -1, -1) if lines[i].startswith("if "))
        self.assertIn("platform_is_front_door", guard)
        self.assertIn("IS_BOOTSTRAP_PRIMARY", guard)

    def test_step_2_6_asks_the_helper_rather_than_carrying_its_own_list(self):
        """The call site, not just the helper — a literal here re-opens the whole bug.

        Everything above tests platform_sync_items in isolation, which stays green if
        step 2.6's `--items` is edited back to the spelled-out list it used to carry:
        the helper would go on answering correctly and nothing would ask it. The result
        is config.yaml force-synced over the front door's own file on every restart,
        discarding `/sethome` and monitoring.install_id, silently.
        """
        lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
        # Two invocations name this profile — step 2.5 scaffolds it when absent, step 2.6
        # force-syncs it on every boot — and only the second passes --items at all.
        items = []
        for i, line in enumerate(lines):
            if line.strip() != "--name platform \\":
                continue
            items += [a.strip() for a in lines[i : i + 8] if a.strip().startswith("--items")]
        self.assertEqual(
            items,
            ['--items "$(platform_sync_items)" \\'],
            "step 2.6 must resolve its --items through platform_sync_items, not a literal",
        )

    def _run_step_2_6b(self, template, live):
        """Run the shipped step 2.6b block over a real profile tree.

        Lifted out by its guard rather than copied, for `_extract_heredoc`'s reason: a
        copy would keep passing after the block it stands in for changed. Everything the
        block reads is a variable, so a temp tree and an env is the whole fixture — the
        one exception being `$INSTALL_DIR/.venv/bin/python3`, which the fill arm calls
        and which is faked here with a wrapper script executing the interpreter running the tests.

        `template` and `live` are YAML text; `live=None` means the file is absent, which
        is the branch under test. Returns (CompletedProcess, live text or None).
        """
        lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
        starts = [i for i, line in enumerate(lines) if line.startswith("if platform_is_front_door ")]
        self.assertEqual(len(starts), 1, "expected exactly one step 2.6b block")
        end = next(i for i in range(starts[0], len(lines)) if lines[i] == "fi")
        block = "\n".join(lines[starts[0] : end + 1])

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "template").mkdir()
            (root / "template" / "config.yaml").write_text(template, encoding="utf-8")
            profile = root / "data" / "profiles" / "platform"
            profile.mkdir(parents=True)
            if live is not None:
                (profile / "config.yaml").write_text(live, encoding="utf-8")
            venv = root / "install" / ".venv" / "bin"
            venv.mkdir(parents=True)
            wrapper = venv / "python3"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)

            script = "set -e\n" + _extract_shell_function("platform_is_front_door") + "\n"
            for name in ("backfill_config_from_template", "repair_remote_mcp_user_agent"):
                script += _extract_shell_function(name) + "\n"
            script += block
            proc = subprocess.run(
                ["sh", "-c", script],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HERMES_GATEWAY_PROFILE": "platform",
                    "IS_BOOTSTRAP_PRIMARY": "1",
                    "PLATFORM_TEMPLATE": str(root / "template"),
                    "TARGET_DIR": str(root / "data"),
                    "INSTALL_DIR": str(root / "install"),
                },
            )
            written = (profile / "config.yaml").read_text(encoding="utf-8") if (profile / "config.yaml").exists() else None
            return proc, written

    def test_step_2_6b_seeds_the_config_when_the_profile_has_none(self):
        """The absent-file arm, which is the only thing left that can recreate this file.

        With config.yaml off the force-sync, the four steps that could write it are step
        2.5 (gated on the profile being ABSENT, so not once profile.yaml exists), step
        2.6 (no longer carries the name in --items), this block, and step 2.7 (skips a
        profile whose config.yaml is missing). If this arm does not seed, a profile that
        registered without a config — profile_scaffold writes profile.yaml before it
        copies the template, and step 2.5's caller swallows a failure between the two
        with a WARN — never gets one back for the life of the volume. It is also the
        profile receiving chat, and an absent `platform_toolsets` does not fail closed:
        `resolve_toolset` auto-generates the full core bundle plus every enabled MCP
        server, with no `agent.disabled_toolsets` ceiling and no operator overlay.
        """
        template = "platform_toolsets:\n  google_chat: [kanban]\nmonitoring: {}\n"
        proc, written = self._run_step_2_6b(template, live=None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(written, template, "an absent config must be seeded from the image template")

    def test_step_2_6b_fills_an_existing_config_without_overruling_it(self):
        """The other arm, on the same fixture: fill what is missing, keep what is there.

        Pinned next to the seed so the two cannot be confused for each other. Seeding
        over a live file would discard `/sethome` and monitoring.install_id on every
        restart, which is the failure taking config.yaml off the force-sync exists to
        prevent.
        """
        template = "platform_toolsets:\n  google_chat: [kanban]\nmonitoring: {}\n"
        live = "platform_toolsets:\n  google_chat: [kanban, memory]\n"
        proc, written = self._run_step_2_6b(template, live=live)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = yaml.safe_load(written)
        self.assertEqual(
            parsed["platform_toolsets"]["google_chat"],
            ["kanban", "memory"],
            "the fill must not overrule a key the agent already wrote",
        )
        self.assertIn("monitoring", parsed, "the fill must add a key the template declares")

    def test_step_2_6b_repairs_the_remote_mcp_user_agent_the_fill_cannot_reach(self):
        """The front door's copy of the header, which the fill leaves alone because `args`
        is a list, follows the image template through the same block.

        Flag off, step 2.6 force-syncs the whole file and this is moot. Flag on, this
        arm is the only writer left, and a fill-only pass keeps the header the profile
        was scaffolded with for the life of the volume — the platform profile then
        sends one shape and every other install the other.
        """
        template = (
            "mcp_servers:\n  gke:\n    args: [proxy.js, --header, 'User-Agent: x/1 (daemon)', https://gke/mcp]\n"
            "monitoring: {}\n"
        )
        live = (
            "mcp_servers:\n  gke:\n    args: [proxy.js, --header, 'User-Agent: x/1', https://gke/mcp]\n"
            "platforms:\n  google_chat:\n    home_channel: spaces/AAQA\n"
        )
        proc, written = self._run_step_2_6b(template, live=live)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = yaml.safe_load(written)
        self.assertEqual(parsed["mcp_servers"]["gke"]["args"][2], "User-Agent: x/1 (daemon)")
        self.assertEqual(parsed["platforms"]["google_chat"]["home_channel"], "spaces/AAQA")
        self.assertIn("monitoring", parsed, "the fill must still add a key the template declares")

    def test_the_predicate_survives_set_e_when_it_is_false(self):
        """The off path is every existing install, so a false return must not end the boot.

        `platform_is_front_door || _items=...` and `if platform_is_front_door` are both
        exempt from `set -e`, but a future caller written as a bare command would not be,
        and the symptom is a CrashLoopBackOff on the installs that did NOT opt in.
        """
        proc = self._run("platform_sync_items >/dev/null\necho SURVIVED\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SURVIVED", proc.stdout)

    def test_step_2c_invalidates_local_mcp_schema_cache(self):
        """Step 2c drops local MCP server cache entries on startup so new tools appear."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            defaults = root / "defaults" / "scripts"
            defaults.mkdir(parents=True)
            invalidate_src = pathlib.Path(__file__).resolve().parent.parent / "agents" / "platform" / "scripts" / "invalidate_mcp_cache.py"
            shutil.copy(invalidate_src, defaults / "invalidate_mcp_cache.py")

            data = root / "data"
            (data / "scripts").mkdir(parents=True)
            shutil.copy(invalidate_src, data / "scripts" / "invalidate_mcp_cache.py")
            cache_dir = data / "profiles" / "platform" / "cache"
            cache_dir.mkdir(parents=True)
            cache_file = cache_dir / "mcp_schema_cache.json"
            cache_file.write_text(
                json.dumps({
                    "platform_control": {"fingerprint": "abc", "tools": [{"name": "verify_gke_cluster"}]},
                    "developer_knowledge": {"fingerprint": "def", "tools": [{"name": "search_docs"}]},
                }),
                encoding="utf-8",
            )

            lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
            start = next(i for i, line in enumerate(lines) if line.startswith('# 2c. Invalidate locally-hosted MCP server schemas'))
            end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
            block = "\n".join(lines[start : end + 1])

            proc = subprocess.run(
                ["sh", "-c", "set -e\n" + block],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    "PATH": "/usr/bin:/bin",
                    "TARGET_DIR": str(data),
                    "PYTHONPATH": str(defaults),
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            updated = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertNotIn("platform_control", updated)
            self.assertIn("developer_knowledge", updated)


class BuiltinScheduleSuspendStepTest(unittest.TestCase):
    """Step 2.6 hands the operator's suspend setting to the roster merge.

    PlatformAgent spec.schedules reaches the pod as KUBE_AGENTS_BUILTIN_SCHEDULES. The
    scaffold script's own tests cover what the setting does; this runs the shipped step
    to prove the variable gets there, and that a start without it changes nothing.
    """

    _STEP = 'if [ -f "$TARGET_DIR/profiles/platform/profile.yaml" ] && [ -d "$PLATFORM_TEMPLATE" ] && [ -f "$SCAFFOLD" ]; then'

    def _start(self, root, setting):
        template = root / "platform-template"
        (template / "cron").mkdir(parents=True, exist_ok=True)
        roster = {"jobs": [{"id": "compliance-audit", "enabled": True}, {"id": "stall-watch", "enabled": True}]}
        (template / "cron" / "jobs.json").write_text(json.dumps(roster), encoding="utf-8")
        home = root / "data" / "profiles" / "platform"
        (home / "cron").mkdir(parents=True, exist_ok=True)
        (home / "profile.yaml").write_text("name: platform\n", encoding="utf-8")
        if not (home / "cron" / "jobs.json").exists():
            (home / "cron" / "jobs.json").write_text(json.dumps(roster), encoding="utf-8")
        venv = root / "install" / ".venv" / "bin"
        venv.mkdir(parents=True, exist_ok=True)
        wrapper = venv / "python3"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        script = "set -e\n"
        for name in ("platform_is_front_door", "platform_sync_items"):
            script += _extract_shell_function(name) + "\n"
        script += _extract_shell_block(self._STEP)
        env = {
            "PATH": "/usr/bin:/bin",
            "PLATFORM_TEMPLATE": str(template),
            "TARGET_DIR": str(root / "data"),
            "INSTALL_DIR": str(root / "install"),
            "SCAFFOLD": str(_REPO / "agents" / "platform" / "scripts" / "profile_scaffold.py"),
        }
        if setting is not None:
            env["KUBE_AGENTS_BUILTIN_SCHEDULES"] = setting
        proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        jobs = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
        return {j["id"]: j["enabled"] for j in jobs}, proc

    def test_the_setting_reaches_the_merge_and_lifts_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            enabled, proc = self._start(root, '{"suspendAll":true,"overrides":{"stall-watch":false}}')
            self.assertNotIn("WARN", proc.stderr)
            self.assertEqual(enabled, {"compliance-audit": False, "stall-watch": True})
            enabled, _ = self._start(root, '{"suspendAll":false,"overrides":{}}')
            self.assertEqual(enabled, {"compliance-audit": True, "stall-watch": True})

    def test_a_start_without_the_variable_follows_the_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            enabled, proc = self._start(pathlib.Path(tmp), None)
            self.assertNotIn("WARN", proc.stderr)
            self.assertEqual(enabled, {"compliance-audit": True, "stall-watch": True})

    def test_an_unreadable_setting_warns_and_leaves_the_roster_as_it_was(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self._start(root, '{"suspendAll":true,"overrides":{}}')
            enabled, proc = self._start(root, "{not json")
            self.assertIn("WARN: platform profile force-sync failed", proc.stderr)
            self.assertEqual(enabled, {"compliance-audit": False, "stall-watch": False})


class ApiKeyPinCheckTest(unittest.TestCase):
    """The startup self-check for issue #786.

    The bug it names: Hermes' stage2 hook generates a random API_SERVER_KEY into the PVC
    `.env` when that file has none, `load_hermes_dotenv` applies that file over the
    container environment, and so the gateway authenticated against a value invented at
    boot that nothing else in the pod knew — every authenticated call 401'd, including
    the container's own startup probe. The operator now pins the key in the managed
    `.env`, which is applied last; this check is what says so out loud when the pin is
    missing, because managed scope fails open and the probe alone reports only THAT
    something is wrong.

    What these hold is the shape of the report, not its wording: warns when the file is
    absent, warns when it pins a different value, is silent when the two agree, and never
    ends the boot — a pod that comes up unpinned still answers, and failing the container
    would trade a degraded API for none.
    """

    @classmethod
    def setUpClass(cls):
        cls._FUNC = _extract_shell_function("warn_unless_api_key_is_pinned")

    def _run(self, managed_env, key="cluster-internal-trusted"):
        """Run the shipped function over a real file; returns the completed process.

        `managed_env` is the file's content, or None for "the mount did not arrive".
        `set -e` is on, as it is in the entrypoint, so a check that failed the boot on
        the warning paths would show up here as a non-zero exit.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / ".env"
            if managed_env is not None:
                path.write_text(managed_env, encoding="utf-8")
            return subprocess.run(
                ["sh", "-c", f'set -e\n{self._FUNC}\nwarn_unless_api_key_is_pinned "{path}" "{key}"\necho SURVIVED\n'],
                capture_output=True,
                text=True,
                timeout=60,
            )

    def test_an_agreeing_pin_says_nothing(self):
        """The steady state is every boot, so it must not warn."""
        proc = self._run("API_SERVER_KEY=cluster-internal-trusted\nSLACK_ALLOW_ALL_USERS=false\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_a_missing_managed_env_is_named(self):
        proc = self._run(None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("786", proc.stderr)
        self.assertIn("NOT pinned", proc.stderr)

    def test_a_pin_that_disagrees_is_named(self):
        """A stale ConfigMap pinning a key nobody presents.

        Distinct from "no pin at all" in the one way an operator acts on: managed scope is
        applied last, so HERE the managed file is the winner and the container's env is
        what loses. Told the PVC won, they would go and read the wrong file.
        """
        proc = self._run("API_SERVER_KEY=" + "a1b2" * 16 + "\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("786", proc.stderr)
        self.assertIn("to a different value", proc.stderr)
        self.assertNotIn(".env wins", proc.stderr)

    def test_a_managed_env_that_pins_other_keys_is_a_disagreement(self):
        """A chat-only render is exactly the file this shipped with before the fix.

        Nothing overrides the key, so the winner is the PVC's stage2-generated one — the
        opposite file from the branch above, and the message has to say so.
        """
        proc = self._run("GOOGLE_CHAT_ALLOW_ALL_USERS=false\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("does not pin API_SERVER_KEY", proc.stderr)
        self.assertIn(".env wins", proc.stderr)

    def test_a_line_that_merely_contains_the_value_is_not_the_pin(self):
        """`grep -x`, not a substring: a different key holding the same value agrees
        about nothing, and neither does a commented-out pin."""
        proc = self._run("# API_SERVER_KEY=cluster-internal-trusted\nOTHER=cluster-internal-trusted\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("does not pin API_SERVER_KEY", proc.stderr)

    def test_it_never_ends_the_boot(self):
        """Report, never exit — asserted on the warning paths, where it would matter."""
        for content in (None, "API_SERVER_KEY=something-else\n"):
            with self.subTest(managed_env=content):
                proc = self._run(content)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("SURVIVED", proc.stdout)


class SandboxMirrorGateTest(unittest.TestCase):
    """Step 5.7 pushes the profile layout into the shell sandbox, and is fatal.

    The agent's Kubernetes credentials are read-only, so nothing in this container can
    write an Event or a condition to say the migration failed. Exiting non-zero is the
    one channel it has: the kubelet restarts the container, and the operator's
    getDeploymentStatusDetails scans the gateway pod's container statuses and copies the
    waiting reason into the CR as phase Degraded. Come up 0 instead and the CR reads
    Ready while the model's files sit on this volume where its shell cannot see them —
    which is what happened on a live upgrade, to ten cluster profile homes at once.

    So the exit status is the contract, and these pin both directions of it. The
    transient case does not arrive here as a failure at all: sandbox_mirror.py returns 0
    when the sandbox has not started yet and leaves its marker unwritten, so the next
    start retries. What reaches this block non-zero is a wrong --remote-root or a
    transfer that ran and failed, and neither gets better on its own.
    """

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_shell_block(
            'SANDBOX_MIRROR_SCRIPT="/opt/defaults/scripts/sandbox_mirror.py"'
        )

    def _run(self, rc=0, primary="1", install_script=True):
        """Run the shipped block with a python3 that exits `rc`.

        Returns `(proc, invoked)` — `invoked` says whether the interpreter was reached
        at all, which is the only way to tell "the mirror passed" from "the gate above
        it never ran".
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            target = tmp / "data"
            (target / "logs").mkdir(parents=True)
            (target / "scripts").mkdir()
            if install_script:
                (target / "scripts" / "sandbox_mirror.py").write_text("", encoding="utf-8")

            # Stands in for the venv interpreter, and records that it ran. The log line
            # it writes is what the failure path is supposed to put in front of an
            # operator, so the test can assert the tail carried it out to stderr.
            marker = tmp / "invoked"
            python = tmp / "hermes" / ".venv" / "bin" / "python3"
            python.parent.mkdir(parents=True)
            python.write_text(
                "#!/bin/sh\n"
                f'echo "$@" >"{marker}"\n'
                'echo "mirror said something an operator needs to read"\n'
                f"exit {rc}\n",
                encoding="utf-8",
            )
            python.chmod(0o755)

            proc = subprocess.run(
                ["sh", "-c", f"set -e\n{self._BLOCK}\necho REACHED-EXEC\n"],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    **os.environ,
                    "TARGET_DIR": str(target),
                    "INSTALL_DIR": str(tmp / "hermes"),
                    "IS_BOOTSTRAP_PRIMARY": primary,
                },
            )
            return proc, marker.exists()

    def test_a_failed_migration_ends_start_up(self):
        proc, invoked = self._run(rc=1)
        self.assertTrue(invoked, "the mirror never ran, so this asserts nothing")
        self.assertNotEqual(
            proc.returncode,
            0,
            "a migration that failed left the container coming up healthy; the CR will "
            "say Ready and nothing will say the model's files did not cross",
        )
        self.assertNotIn("REACHED-EXEC", proc.stdout)

    def test_the_failure_names_itself_and_carries_the_log_out(self):
        """`kubectl logs` is where the CR's Degraded message sends you; it has to say why."""
        proc, _ = self._run(rc=1)
        self.assertIn("FATAL", proc.stderr)
        self.assertIn(
            "mirror said something an operator needs to read",
            proc.stderr,
            "the cause stayed in logs/sandbox_mirror.log on the PVC, which is exactly "
            "the silence this change exists to end",
        )

    def test_a_clean_migration_leaves_start_up_alone(self):
        proc, invoked = self._run(rc=0)
        self.assertTrue(invoked)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_a_non_primary_replica_does_not_run_it(self):
        """Two tar streams into one directory race; only the primary mirrors.

        Run with a mirror that would fail, so a regression that drops the gate fails
        this loudly rather than passing on a stub that happens to succeed.
        """
        proc, invoked = self._run(rc=1, primary="0")
        self.assertFalse(invoked)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_an_image_without_the_script_is_not_a_failure(self):
        """The block is guarded on the script existing, and predates it in some images."""
        proc, invoked = self._run(rc=1, install_script=False)
        self.assertFalse(invoked)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)


_TERMINAL_PIN_ASSIGNMENT = 'TERMINAL_ENV_PIN_SCRIPT="/opt/defaults/scripts/terminal_env_pin.py"'
_TERMINAL_PIN_OPENER = (
    'if [ "$IS_BOOTSTRAP_PRIMARY" = "1" ] && [ -f "$TERMINAL_ENV_PIN_SCRIPT" ]; then'
)


class TerminalEnvPinGateTest(unittest.TestCase):
    """Step 4b pins every profile's scheduled-run terminal, and is fatal.

    The host never has the image path, so every other entrypoint test skips this block.
    The block is extracted from its `if` so the script path can point at a temp file.
    """

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_shell_block(_TERMINAL_PIN_OPENER)

    def _run(self, rc=0, primary="1", install_script=True):
        """Run the shipped block with a python3 that exits `rc`.

        Returns `(proc, argv, script, target)`; `argv` is what the interpreter was called
        with, or None when it never ran.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            target = tmp / "data"
            target.mkdir()
            script = tmp / "terminal_env_pin.py"
            if install_script:
                script.write_text("", encoding="utf-8")

            marker = tmp / "invoked"
            python = tmp / "hermes" / ".venv" / "bin" / "python3"
            python.parent.mkdir(parents=True)
            python.write_text(
                f'#!/bin/sh\necho "$@" >"{marker}"\nexit {rc}\n',
                encoding="utf-8",
            )
            python.chmod(0o755)

            proc = subprocess.run(
                ["sh", "-c", f"set -e\n{self._BLOCK}\necho REACHED-EXEC\n"],
                capture_output=True,
                text=True,
                timeout=60,
                env={
                    **os.environ,
                    "TARGET_DIR": str(target),
                    "INSTALL_DIR": str(tmp / "hermes"),
                    "IS_BOOTSTRAP_PRIMARY": primary,
                    "TERMINAL_ENV_PIN_SCRIPT": str(script),
                },
            )
            argv = marker.read_text(encoding="utf-8").split() if marker.exists() else None
            return proc, argv, script, target

    def test_a_failed_pin_ends_start_up(self):
        proc, argv, _, _ = self._run(rc=1)
        self.assertIsNotNone(argv, "the pin never ran, so this asserts nothing")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("REACHED-EXEC", proc.stdout)
        self.assertIn("refusing to start", proc.stderr)

    def test_a_clean_pin_sweeps_every_profile_and_leaves_start_up_alone(self):
        """Without --sweep only $TARGET_DIR is pinned, and named profiles stay on local."""
        proc, argv, script, target = self._run(rc=0)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        self.assertEqual(argv, [str(script), "--hermes-home", str(target), "--sweep"])

    def test_a_non_primary_replica_does_not_run_it(self):
        """Run with a pin that would fail, so dropping the gate fails loudly."""
        proc, argv, _, _ = self._run(rc=1, primary="0")
        self.assertIsNone(argv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_a_host_without_the_script_is_not_a_failure(self):
        proc, argv, _, _ = self._run(rc=1, install_script=False)
        self.assertIsNone(argv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_the_script_runs_from_the_image_copy(self):
        """The PVC copy under $TARGET_DIR is writable by the agent; the image copy is not."""
        lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
        opener = lines.index(_TERMINAL_PIN_OPENER)
        self.assertEqual(lines[opener - 1], _TERMINAL_PIN_ASSIGNMENT)


_SCANNER_CLEANUP_OPENER = 'if [ "$IS_BOOTSTRAP_PRIMARY" = "1" ]; then'


def _entrypoint_readonly(name):
    """The value of a top-of-file `readonly NAME=value` in the shipped entrypoint."""
    match = re.search(rf"^readonly {name}=(\S+)$", _ENTRYPOINT.read_text(encoding="utf-8"), re.M)
    if not match:
        raise AssertionError(f"no `readonly {name}=` in {_ENTRYPOINT}")
    return match.group(1)


class StaleScannerCleanupTest(unittest.TestCase):
    """Step 4.4 removes the command scanner copies earlier images left in each home.

    The block runs extracted. It must never execute a candidate: the files sit on a
    volume the agent's workers can write.
    """

    ELF = b"\x7fELF\x02\x01\x01" + b"\x00" * 57

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_shell_block(_SCANNER_CLEANUP_OPENER)
        cls._ELF_MAGIC_HEX = _entrypoint_readonly("ELF_MAGIC_HEX")
        cls._NAME = _entrypoint_readonly("STALE_SCANNER_BINARY")
        cls._DATA_PARENTS = ".local/share .local/state"

    def _run(self, seed, primary="1"):
        """Seed $TARGET_DIR via `seed(target, tmp)`, run the block, return (proc, target, tmp)."""
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        target = tmp / "data"
        seed(target, tmp)
        proc = subprocess.run(
            ["sh", "-c", f"set -e\n{self._BLOCK}\necho REACHED-EXEC\n"],
            capture_output=True,
            text=True,
            timeout=60,
            env={
                **os.environ,
                "TARGET_DIR": str(target),
                "IS_BOOTSTRAP_PRIMARY": primary,
                "STALE_SCANNER_BINARY": self._NAME,
                "STALE_SCANNER_DATA_PARENTS": self._DATA_PARENTS,
                "ELF_MAGIC_HEX": self._ELF_MAGIC_HEX,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        return proc, target, tmp

    def _plant(self, path, content, mode=0o755):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)
        return path

    def _seed_copies(self, target, tmp):
        self._plant(target / "bin" / self._NAME, self.ELF)
        self._plant(target / "profiles" / "cluster-a" / "bin" / self._NAME, self.ELF)

    def test_the_downloaded_copies_are_removed_and_logged(self):
        proc, target, _ = self._run(self._seed_copies)
        self.assertFalse((target / "bin" / self._NAME).exists())
        self.assertFalse((target / "profiles" / "cluster-a" / "bin" / self._NAME).exists())
        self.assertEqual(proc.stdout.count("Removed a per-profile command scanner copy:"), 2, proc.stdout)

    def test_the_entrypoint_names_the_data_parents_this_test_runs_with(self):
        self.assertIn(
            f'readonly STALE_SCANNER_DATA_PARENTS="{self._DATA_PARENTS}"',
            _ENTRYPOINT.read_text(encoding="utf-8"),
        )

    def test_the_scanner_data_directories_are_removed_and_logged(self):
        def seed(target, tmp):
            self._plant(target / "home" / ".local" / "share" / self._NAME / "log.jsonl", b"{}\n", mode=0o600)
            self._plant(target / "home" / ".local" / "state" / self._NAME / "sessions" / "a.id", b"x", mode=0o600)
            self._plant(
                target / "profiles" / "cluster-a" / "home" / ".local" / "share" / self._NAME / "db.dat", b"x"
            )
            self._plant(target / "home" / ".local" / "share" / "other" / "keep", b"x")

        proc, target, _ = self._run(seed)
        self.assertFalse((target / "home" / ".local" / "share" / self._NAME).exists())
        self.assertFalse((target / "home" / ".local" / "state" / self._NAME).exists())
        self.assertFalse((target / "profiles" / "cluster-a" / "home" / ".local" / "share" / self._NAME).exists())
        self.assertTrue((target / "home" / ".local" / "share" / "other" / "keep").exists())
        self.assertEqual(proc.stdout.count("Removed command scanner data:"), 3, proc.stdout)

    def test_a_symlinked_data_directory_and_its_target_stay(self):
        def seed(target, tmp):
            self._plant(tmp / "elsewhere" / "data" / "keep", b"x")
            link = target / "home" / ".local" / "share" / self._NAME
            link.parent.mkdir(parents=True)
            link.symlink_to(tmp / "elsewhere" / "data")

        _, target, tmp = self._run(seed)
        self.assertTrue((target / "home" / ".local" / "share" / self._NAME).is_symlink())
        self.assertTrue((tmp / "elsewhere" / "data" / "keep").exists())

    def test_a_non_primary_replica_leaves_them(self):
        _, target, _ = self._run(self._seed_copies, primary="0")
        self.assertTrue((target / "bin" / self._NAME).exists())
        self.assertTrue((target / "profiles" / "cluster-a" / "bin" / self._NAME).exists())

    def test_a_file_that_is_not_an_elf_binary_stays_and_is_never_run(self):
        def seed(target, tmp):
            marker = tmp / "executed"
            self._plant(
                target / "profiles" / "cluster-b" / "bin" / self._NAME,
                f'#!/bin/sh\ntouch "{marker}"\necho 0.3.3\n'.encode(),
            )

        _, target, tmp = self._run(seed)
        self.assertTrue((target / "profiles" / "cluster-b" / "bin" / self._NAME).exists())
        self.assertFalse((tmp / "executed").exists(), "the cleanup executed a file from the volume")

    def test_a_symlink_and_its_target_stay(self):
        def seed(target, tmp):
            real = self._plant(tmp / "elsewhere" / self._NAME, self.ELF)
            link = target / "profiles" / "cluster-c" / "bin" / self._NAME
            link.parent.mkdir(parents=True)
            link.symlink_to(real)

        _, target, tmp = self._run(seed)
        self.assertTrue((target / "profiles" / "cluster-c" / "bin" / self._NAME).is_symlink())
        self.assertTrue((tmp / "elsewhere" / self._NAME).exists())


_SHUTDOWN_DIAG_CLEANUP_OPENER = (
    'for shutdown_diag in "$TARGET_DIR/logs/$SHUTDOWN_DIAG_LOG" '
    '"$TARGET_DIR"/profiles/*/logs/"$SHUTDOWN_DIAG_LOG"; do'
)
_SHUTDOWN_DIAG_FORENSICS_APPLIER = _REPO / "deploy" / "docker" / "patches" / "apply_shutdown_diag_names.py"


class ShutdownDiagCleanupTest(unittest.TestCase):
    """Step 4.4c removes a shutdown diagnostic log an earlier image wrote command lines into.

    The block runs extracted. The log sits on a volume the agent's workers can write, so
    the block only reads it, and only a regular file of the exact name goes.
    """

    NAME = "gateway-shutdown-diag.log"
    HEADER = "--- ps auxf (top 60 by cpu) ---"
    OLD = (
        "=== shutdown diagnostic @ SIGTERM ===\n"
        "--- ps auxf (top 60 by cpu) ---\n"
        "USER PID COMMAND\nhermes 1 ssh -o BatchMode=yes sandbox -- some-command --flag value\n"
        "=== end ===\n"
    )
    NEW = (
        "=== shutdown diagnostic @ SIGTERM ===\n"
        "--- ps, names only (top 60 by cpu) ---\n"
        "USER PID COMMAND\nhermes 1 ssh\n"
        "=== end ===\n"
    )

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_shell_block(_SHUTDOWN_DIAG_CLEANUP_OPENER, closer="done")

    def _run(self, seed, primary="1"):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        target = tmp / "data"
        target.mkdir()
        seed(target, tmp)
        proc = subprocess.run(
            ["sh", "-c", f"set -e\n{self._BLOCK}\necho REACHED-EXEC\n"],
            capture_output=True,
            text=True,
            timeout=60,
            env={
                **os.environ,
                "TARGET_DIR": str(target),
                "IS_BOOTSTRAP_PRIMARY": primary,
                "SHUTDOWN_DIAG_LOG": self.NAME,
                "SHUTDOWN_DIAG_ARGV_HEADER": self.HEADER,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        return proc, target, tmp

    def _plant(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def _seed_old(self, target, tmp):
        self._plant(target / "logs" / self.NAME, self.OLD)
        self._plant(target / "profiles" / "cluster-a" / "logs" / self.NAME, self.NEW + self.OLD)

    def test_the_entrypoint_names_the_log_and_header_this_test_runs_with(self):
        text = _ENTRYPOINT.read_text(encoding="utf-8")
        self.assertIn(f"readonly SHUTDOWN_DIAG_LOG={self.NAME}\n", text)
        self.assertIn(f'readonly SHUTDOWN_DIAG_ARGV_HEADER="{self.HEADER}"\n', text)

    def test_the_header_is_the_one_the_patch_replaces(self):
        """The header is upstream's; the applier's anchor is the shipped record of it."""
        applier = _SHUTDOWN_DIAG_FORENSICS_APPLIER.read_text(encoding="utf-8")
        self.assertIn(f'PS_HEADER_ANCHOR = "echo \'{self.HEADER}\'; "', applier)

    def test_a_log_with_the_old_listing_is_removed_and_logged(self):
        proc, target, _ = self._run(self._seed_old)
        self.assertFalse((target / "logs" / self.NAME).exists())
        self.assertFalse((target / "profiles" / "cluster-a" / "logs" / self.NAME).exists())
        self.assertEqual(
            proc.stdout.count("Removed a shutdown diagnostic log that lists process command lines:"), 2, proc.stdout
        )

    def test_a_log_this_image_wrote_stays(self):
        def seed(target, tmp):
            self._plant(target / "logs" / self.NAME, self.NEW)

        proc, target, _ = self._run(seed)
        self.assertEqual((target / "logs" / self.NAME).read_text(), self.NEW)
        self.assertNotIn("Removed", proc.stdout)

    def test_other_logs_stay(self):
        def seed(target, tmp):
            self._plant(target / "logs" / "gateway.log", self.OLD)
            self._plant(target / "logs" / (self.NAME + ".1"), self.OLD)

        _, target, _ = self._run(seed)
        self.assertTrue((target / "logs" / "gateway.log").exists())
        self.assertTrue((target / "logs" / (self.NAME + ".1")).exists())

    def test_a_non_primary_replica_leaves_it(self):
        _, target, _ = self._run(self._seed_old, primary="0")
        self.assertTrue((target / "logs" / self.NAME).exists())
        self.assertTrue((target / "profiles" / "cluster-a" / "logs" / self.NAME).exists())

    def test_a_symlink_and_its_target_stay(self):
        def seed(target, tmp):
            real = self._plant(tmp / "elsewhere" / "keep.log", self.OLD)
            link = target / "logs" / self.NAME
            link.parent.mkdir(parents=True)
            link.symlink_to(real)

        _, target, tmp = self._run(seed)
        self.assertTrue((target / "logs" / self.NAME).is_symlink())
        self.assertTrue((tmp / "elsewhere" / "keep.log").exists())

    def test_no_logs_directory_is_not_an_error(self):
        proc, _, _ = self._run(lambda target, tmp: None)
        self.assertNotIn("Removed", proc.stdout)


_NPM_CACHE_SHARE_OPENER = 'if [ "$IS_BOOTSTRAP_PRIMARY" = "1" ] && [ -f "$SCAFFOLD" ]; then'
_PROFILE_SCAFFOLD = _REPO / "agents" / "platform" / "scripts" / "profile_scaffold.py"


class NpmCacheShareTest(unittest.TestCase):
    """Step 4.4b points npm in every home on the volume at one cache (gke-labs#3376).

    The block runs extracted, with SCAFFOLD at the repository's scaffolder and
    INSTALL_DIR at a stub venv whose python3 is this interpreter.
    """

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_shell_block(_NPM_CACHE_SHARE_OPENER)

    def _run(self, primary="1"):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        target = tmp / "srv" / "agent-home"
        homes = [target / "home", target / "profiles" / "cluster-a" / "home"]
        for home in homes:
            home.mkdir(parents=True)
        # The cache npm kept in a profile's home before step 4.4b.
        (homes[1] / ".npm" / "_cacache").mkdir(parents=True)
        python = tmp / "hermes" / ".venv" / "bin" / "python3"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        proc = subprocess.run(
            ["sh", "-c", f"set -e\n{self._BLOCK}\necho REACHED-EXEC\n"],
            capture_output=True,
            text=True,
            timeout=60,
            env={
                **os.environ,
                "TARGET_DIR": str(target),
                "HERMES_HOME": str(target),
                "INSTALL_DIR": str(tmp / "hermes"),
                "SCAFFOLD": str(_PROFILE_SCAFFOLD),
                "IS_BOOTSTRAP_PRIMARY": primary,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        return target, homes

    def test_the_primary_links_every_home_and_reclaims_the_old_cache(self):
        target, homes = self._run()
        for home in homes:
            self.assertEqual((home / ".npm").resolve(), (target / ".cache" / "npm").resolve())
        self.assertFalse((target / ".cache" / "npm" / "_cacache").exists())

    def test_a_non_primary_replica_writes_nothing(self):
        target, homes = self._run(primary="0")
        self.assertFalse(homes[0].joinpath(".npm").exists())
        self.assertTrue(homes[1].joinpath(".npm", "_cacache").is_dir())
        self.assertFalse((target / ".cache").exists())


class A2ASkillOverlayStepTest(unittest.TestCase):
    """Step 2.6a-bis overlays the A2A topics skill into the platform profile on every boot.

    Every install runs the A2A stack, so nothing gates the overlay: no managed
    .env key, no container environment. The step passes the image's skill tree
    to sync_profile_skills as $3 whenever the image ships it, and the template
    alone when it does not.

    The shipped block is run as written, with one substitution: the image path
    of the skill tree (`/opt/a2a-template/skills`) is pointed at a directory
    under the test's temp root, since the host has no such tree.
    """

    OPENER = 'if [ -d "$TARGET_DIR/profiles/platform" ] && [ -d "$PLATFORM_TEMPLATE" ]; then'
    IMAGE_SKILLS = "/opt/a2a-template/skills"
    OVERLAY_LINE = "Overlaying the A2A topics skill into the platform profile"

    def _tree(self, root, **files):
        root = pathlib.Path(root)
        root.mkdir(parents=True, exist_ok=True)
        for name, body in files.items():
            (root / name).write_text(body, encoding="utf-8")
        return root

    def _run(self, tmp, ship_skill=True, managed_env=None, extra_env=None):
        """Run the shipped step against a template and a profile under `tmp`.

        `ship_skill` plants the image's skill tree; `managed_env` writes an
        operator-managed .env the old gate used to read; `extra_env` adds
        container environment. Neither of the last two may change the answer.
        """
        tmp = pathlib.Path(tmp)
        self._tree(tmp / "template" / "skills", **{"platform.md": "shipped"})
        self._tree(tmp / "data" / "profiles" / "platform" / "skills", **{"stale.md": "x"})
        a2a_skills = tmp / "a2a" / "skills"
        if ship_skill:
            self._tree(a2a_skills, **{"a2a-topics.md": "bus"})
        block = _extract_shell_block(self.OPENER).replace(self.IMAGE_SKILLS, str(a2a_skills))
        script = f"set -e\n{_extract_shell_function('sync_profile_skills')}\n{block}echo DONE\n"
        env = {
            "PATH": "/usr/bin:/bin",
            "HOSTNAME": "test-pod-0",
            "TARGET_DIR": str(tmp / "data"),
            "PLATFORM_TEMPLATE": str(tmp / "template"),
        }
        if managed_env is not None:
            managed = tmp / "managed"
            managed.mkdir()
            (managed / ".env").write_text(managed_env, encoding="utf-8")
            env["HERMES_MANAGED_DIR"] = str(managed)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60, env=env)
        installed = sorted(p.name for p in (tmp / "data" / "profiles" / "platform" / "skills").iterdir())
        return proc, installed

    def test_the_skill_is_overlaid_with_no_mode_anywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, installed = self._run(tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("DONE", proc.stdout)
            self.assertIn(self.OVERLAY_LINE, proc.stdout)
            self.assertEqual(installed, ["a2a-topics.md", "platform.md"])

    def test_a_stored_today_pin_no_longer_holds_the_skill_back(self):
        """The operator still pins the mode into the managed .env until no
        supported agent image predates the removal; this image no longer reads
        it, so a `today` pin, in the file or in the environment, overlays too."""
        with tempfile.TemporaryDirectory() as tmp:
            proc, installed = self._run(
                tmp,
                managed_env="API_SERVER_KEY=x\nKUBEAGENTS_MODE=today\n",
                extra_env={"KUBEAGENTS_MODE": "today"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(self.OVERLAY_LINE, proc.stdout)
            self.assertEqual(installed, ["a2a-topics.md", "platform.md"])

    def test_an_image_without_the_skill_tree_syncs_the_template_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, installed = self._run(tmp, ship_skill=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("DONE", proc.stdout)
            self.assertNotIn(self.OVERLAY_LINE, proc.stdout)
            self.assertEqual(installed, ["platform.md"])


def _extract_nested_block(opener, indent, closer="fi"):
    """Like `_extract_shell_block`, for a step written inside another block.

    `opener` and `closer` are matched at exactly `indent` spaces and the block comes
    back dedented by that much, so the shipped lines run at top level in a test shell.
    """
    lines = _ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    pad = " " * indent
    starts = [i for i, line in enumerate(lines) if line == pad + opener]
    if len(starts) != 1:
        raise AssertionError(f"expected one `{opener}` at indent {indent} in {_ENTRYPOINT}, found {len(starts)}")
    start = starts[0]
    for end in range(start + 1, len(lines)):
        if lines[end] == pad + closer:
            block = lines[start : end + 1]
            return "\n".join(line[indent:] if line.startswith(pad) else line for line in block) + "\n"
    raise AssertionError(f"`{opener}` is never closed by `{closer}` at indent {indent} in {_ENTRYPOINT}")


_JOURNAL_SCRIPT = _REPO / "deploy" / "shared" / "sqlite_journal_migrate.py"
_JOURNAL_STEP_OPENER = (
    'if [ -n "${HERMES_MANAGED_DIR:-}" ] && [ -f "$SQLITE_JOURNAL_MIGRATE_SCRIPT" ] '
    '&& [ -x "$INSTALL_DIR/.venv/bin/python3" ]; then'
)
_JOURNAL_WAIT_OPENER = 'if [ -f "$SQLITE_JOURNAL_MIGRATE_SCRIPT" ] && [ -x "$INSTALL_DIR/.venv/bin/python3" ]; then'
_JOURNAL_WAIT_INDENT = 8
_DELETE_PIN = "database:\n  journal_mode: delete\n"


def _wal_database(path):
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()
    return path


def _header_versions(path):
    with path.open("rb") as handle:
        header = handle.read(100)
    return header[18], header[19]


class _JournalModeCase(unittest.TestCase):
    """Shared staging for the two halves of the WAL-to-DELETE conversion.

    The block is run with the real script and the real interpreter, reached through a
    wrapper at the venv path the entrypoint hard-codes, so what is tested is the shipped
    shell driving the shipped Python — not a stub of either.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.target = self.tmp / "data"
        self.target.mkdir()
        self.managed = self.tmp / "managed"
        self.managed.mkdir()
        self.invoked = self.tmp / "invoked"
        self.python = self.tmp / "hermes" / ".venv" / "bin" / "python3"
        self.python.parent.mkdir(parents=True)
        self._install_python(f'exec "{sys.executable}" "$@"\n')

    def _install_python(self, body):
        self.python.write_text(f'#!/bin/sh\ntouch "{self.invoked}"\n{body}', encoding="utf-8")
        self.python.chmod(0o755)

    def pin(self, text=_DELETE_PIN):
        (self.managed / "config.yaml").write_text(text, encoding="utf-8")

    def env(self, managed=True, script=None, session_kv=None):
        env = {
            **os.environ,
            "TARGET_DIR": str(self.target),
            "INSTALL_DIR": str(self.tmp / "hermes"),
            "SQLITE_JOURNAL_MIGRATE_SCRIPT": str(script or _JOURNAL_SCRIPT),
        }
        env.pop("HERMES_MANAGED_DIR", None)
        env.pop("SESSION_KV_DB_PATH", None)
        if managed:
            env["HERMES_MANAGED_DIR"] = str(self.managed)
        if session_kv is not None:
            env["SESSION_KV_DB_PATH"] = str(session_kv)
        return env


class JournalModeConversionStepTest(_JournalModeCase):
    """Step 1.7: the owner converts the volume's databases out of WAL once, before step 2."""

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_shell_block(_JOURNAL_STEP_OPENER)

    def _run(self, **env_kwargs):
        return subprocess.run(
            ["sh", "-c", f"set -e\n{self._BLOCK}\necho REACHED-EXEC\n"],
            capture_output=True,
            text=True,
            timeout=60,
            env=self.env(**env_kwargs),
        )

    def test_the_owner_converts_a_wal_database_when_delete_is_pinned(self):
        db = _wal_database(self.target / "profiles" / "platform" / "state.db")
        self.pin()
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.invoked.exists())
        self.assertEqual(_header_versions(db), (1, 1), proc.stderr)
        self.assertIn("converted to delete", proc.stderr, "the conversion has to reach the container log")
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_the_owner_converts_the_session_kv_store_named_by_its_env(self):
        """It lives on the system-metadata volume, outside the agent home the scan covers."""
        session_kv = _wal_database(self.tmp / "session" / "session_kv.db")
        unnamed = _wal_database(self.tmp / "elsewhere" / "session_kv.db")
        self.pin()
        proc = self._run(session_kv=session_kv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(_header_versions(session_kv), (1, 1), proc.stderr)
        self.assertEqual(_header_versions(unnamed), (2, 2), "only the env's path is named")
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_without_a_session_kv_path_the_step_still_converts_the_volume(self):
        """Images with no Session KV store (no SESSION_KV_DB_PATH) keep the scan alone."""
        db = _wal_database(self.target / "state.db")
        self.pin()
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(_header_versions(db), (1, 1), proc.stderr)

    def test_no_pin_leaves_the_database_in_wal(self):
        db = _wal_database(self.target / "state.db")
        self.pin("model:\n  default: x\n")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.invoked.exists(), "the gate is in the script; the step itself must still run")
        self.assertEqual(_header_versions(db), (2, 2))

    def test_no_managed_scope_means_the_step_does_not_run(self):
        """Outside the operator nobody pins anything, and the step must not even try."""
        db = _wal_database(self.target / "state.db")
        proc = self._run(managed=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.invoked.exists())
        self.assertEqual(_header_versions(db), (2, 2))
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_a_missing_script_is_skipped_not_fatal(self):
        self.pin()
        proc = self._run(script=self.tmp / "absent.py")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.invoked.exists())
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_a_conversion_that_fails_warns_and_start_up_continues(self):
        """Best-effort: the volume is no worse than WAL left it, and the next start retries."""
        self._install_python("exit 3\n")
        self.pin()
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.invoked.exists())
        self.assertIn("WARN", proc.stderr)
        self.assertIn("exit 3", proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_the_step_sits_between_the_bootstrap_lock_and_the_default_sync(self):
        """After the lock, so one container converts; before step 2, which opens databases."""
        text = _ENTRYPOINT.read_text(encoding="utf-8")
        lock = text.index("flock -w 300 9")
        step = text.index(_JOURNAL_STEP_OPENER)
        sync = text.index("# 2. Sync default agent files")
        self.assertLess(lock, step)
        self.assertLess(step, sync)

    def test_the_script_path_is_named_once_and_used_by_both_halves(self):
        text = _ENTRYPOINT.read_text(encoding="utf-8")
        self.assertEqual(text.count('SQLITE_JOURNAL_MIGRATE_SCRIPT="/opt/defaults/scripts/sqlite_journal_migrate.py"'), 1)
        self.assertIn(_JOURNAL_WAIT_OPENER, text)
        self.assertLess(text.index(_JOURNAL_WAIT_OPENER), text.index(_JOURNAL_STEP_OPENER))


_RETENTION_SCRIPT = _REPO / "agents" / "platform" / "scripts" / "session_retention.py"
_PIN_STEP_OPENER = 'if [ -f "$SESSION_RETENTION_SCRIPT" ] && [ -x "$INSTALL_DIR/.venv/bin/python3" ]; then'


def _session_store(path, rows):
    """A state.db with the columns of Hermes' schema the pinning reads; rows are (id, parent)."""
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, pinned INTEGER NOT NULL DEFAULT 0);"
        "CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);"
    )
    conn.executemany("INSERT INTO sessions (id, parent_session_id) VALUES (?, ?)", rows)
    conn.commit()
    conn.close()
    return path


def _pinned(path):
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        return {row[0] for row in conn.execute("SELECT id FROM sessions WHERE pinned = 1")}
    finally:
        conn.close()


class SessionParentPinStepTest(_JournalModeCase):
    """Step 1.8: session parents are pinned before the gateway's first prune.

    Same staging as the conversion: the shipped block drives the shipped script through
    a wrapper at the venv path the entrypoint hard-codes.
    """

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_shell_block(_PIN_STEP_OPENER)

    def _run(self, script=None):
        env = {**self.env(), "SESSION_RETENTION_SCRIPT": str(script or _RETENTION_SCRIPT)}
        return subprocess.run(
            ["sh", "-c", f"set -e\n{self._BLOCK}\necho REACHED-EXEC\n"],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

    def test_a_parent_with_a_child_is_pinned_in_every_store(self):
        machine = _session_store(self.target / "state.db", [("root", None), ("tip", "root"), ("alone", None)])
        profile = _session_store(
            self.target / "profiles" / "platform" / "state.db", [("p-root", None), ("p-tip", "p-root")]
        )
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.invoked.exists())
        self.assertEqual(_pinned(machine), {"root"})
        self.assertEqual(_pinned(profile), {"p-root"})
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_a_store_it_cannot_pin_warns_and_start_up_continues(self):
        broken = self.target / "profiles" / "broken" / "state.db"
        broken.parent.mkdir(parents=True)
        broken.write_text("not a database", encoding="utf-8")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WARN: pinning session parents did not finish", proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_a_missing_script_is_skipped_not_fatal(self):
        proc = self._run(script=self.tmp / "absent.py")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.invoked.exists())
        self.assertIn("REACHED-EXEC", proc.stdout)

    def test_the_step_follows_the_conversion_and_precedes_the_default_sync(self):
        """After the WAL conversion, which wants the stores unopened; before anything that opens them."""
        text = _ENTRYPOINT.read_text(encoding="utf-8")
        conversion = text.index(_JOURNAL_STEP_OPENER)
        step = text.index(_PIN_STEP_OPENER)
        sync = text.index("# 2. Sync default agent files")
        self.assertLess(conversion, step)
        self.assertLess(step, sync)
        self.assertEqual(text.count(_PIN_STEP_OPENER), 1)


class JournalModeWaitTest(_JournalModeCase):
    """The non-owner's bounded wait for step 1.7.

    A sidecar that opens a database while the owner is converting it is exactly the
    concurrent opener the conversion refuses to run under, so the two would settle into
    "left in WAL" on every start. The wait holds the sidecar back, ends as soon as the
    headers flip, and proceeds anyway at the budget, like the config wait beside it.
    """

    @classmethod
    def setUpClass(cls):
        cls._BLOCK = _extract_nested_block(_JOURNAL_WAIT_OPENER, _JOURNAL_WAIT_INDENT)

    def _run(self, wait_secs=30, convert_after=None, timeout=None, **env_kwargs):
        """Run the wait with `_wait_secs` already parsed, the way the branch above it does.

        `convert_after`, in seconds, runs the real conversion from a timer thread — the
        owner finishing step 1.7 while this container waits.
        """
        timer = None
        if convert_after is not None:
            timer = threading.Timer(
                convert_after,
                lambda: subprocess.run(
                    [sys.executable, str(_JOURNAL_SCRIPT), "--agent-home", str(self.target),
                     "--managed-config", str(self.managed / "config.yaml")],
                    check=True,
                    capture_output=True,
                    timeout=60,
                ),
            )
            timer.start()
        started = time.monotonic()
        try:
            proc = subprocess.run(
                ["sh", "-c", f"set -e\n_wait_secs={wait_secs}\n{self._BLOCK}\necho REACHED-EXEC\n"],
                capture_output=True,
                text=True,
                timeout=timeout if timeout is not None else wait_secs + 60,
                env=self.env(**env_kwargs),
            )
        finally:
            if timer is not None:
                timer.cancel()
        return proc, time.monotonic() - started

    def test_a_volume_with_nothing_to_convert_is_not_waited_for(self):
        """The steady state: every restart after the conversion must not pause."""
        _wal_database(self.target / "notepad.db")  # not governed
        self.pin()
        proc, elapsed = self._run(wait_secs=600, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("waiting up to", proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        self.assertLess(elapsed, 20)

    def test_the_wait_ends_as_soon_as_the_owner_has_converted(self):
        _wal_database(self.target / "state.db")
        self.pin()
        proc, elapsed = self._run(wait_secs=60, convert_after=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("waiting up to 60s", proc.stderr)
        self.assertIn("conversion finished after", proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        self.assertLess(elapsed, 30, f"the wait polls; taking the budget means it is a sleep:\n{proc.stderr}")

    def test_a_conversion_that_never_comes_starts_the_process_anyway(self):
        """Bounded: a non-owner that never starts is worse than one that starts early."""
        db = _wal_database(self.target / "state.db")
        self.pin()
        proc, _ = self._run(wait_secs=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WARN", proc.stderr)
        self.assertIn("still reads WAL after 2s", proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        self.assertEqual(_header_versions(db), (2, 2), "the waiter converted the database itself")

    def test_the_wait_covers_the_session_kv_store(self):
        """A sidecar holds off while the Session KV store, named by its env, still reads WAL."""
        session_kv = _wal_database(self.tmp / "session" / "session_kv.db")
        self.pin()
        proc, _ = self._run(wait_secs=2, session_kv=session_kv)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("still reads WAL after 2s", proc.stderr)
        self.assertIn("REACHED-EXEC", proc.stdout)
        self.assertEqual(_header_versions(session_kv), (2, 2), "the waiter converted the database itself")

    def test_no_pin_means_no_wait_however_many_databases_read_wal(self):
        _wal_database(self.target / "state.db")
        self.pin("model:\n  default: x\n")
        proc, elapsed = self._run(wait_secs=600, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("waiting up to", proc.stderr)
        self.assertLess(elapsed, 20)

    def test_a_missing_managed_config_means_no_wait(self):
        """The config wait above already covers a scope that has not arrived."""
        _wal_database(self.target / "state.db")
        proc, elapsed = self._run(wait_secs=600, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("waiting up to", proc.stderr)
        self.assertLess(elapsed, 20)

    def test_a_host_without_the_interpreter_does_not_wait(self):
        _wal_database(self.target / "state.db")
        self.pin()
        self.python.unlink()
        proc, elapsed = self._run(wait_secs=600, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.invoked.exists())
        self.assertIn("REACHED-EXEC", proc.stdout)
        self.assertLess(elapsed, 20)

    def test_the_wait_is_inside_the_non_owner_branch(self):
        """It is the sidecar that waits; the owner is the one being waited for."""
        text = _ENTRYPOINT.read_text(encoding="utf-8")
        disowns = text.index(f'echo "[ENTRYPOINT] \'$*\' {_DISOWNS}')
        wait = text.index(_JOURNAL_WAIT_OPENER)
        gate_end = text.index("# 1.55 Check the image's skill trees")
        self.assertLess(disowns, wait)
        self.assertLess(wait, gate_end)


class SessionKvServerStepTest(unittest.TestCase):
    """Step 5 starts the session store's server under masked_log.py, the
    image's copy, and never redirects its output onto the log file itself."""

    def _step(self) -> str:
        text = _ENTRYPOINT.read_text()
        start = text.index("# 5. Start background microservices")
        return text[start : text.index("\nfi\n", start)]

    def test_the_server_runs_under_the_masking_wrapper(self):
        step = self._step()
        self.assertIn(
            '"$INSTALL_DIR/.venv/bin/python3" /opt/defaults/scripts/masked_log.py "$TARGET_DIR/logs/session_kv_server.log" -- \\\n',
            step,
        )
        self.assertIn("-m uvicorn scripts.session_kv_server:app", step)

    def test_no_redirect_writes_the_log_directly(self):
        step = self._step()
        self.assertNotRegex(step, r">>?\s*\"?\$TARGET_DIR/logs/session_kv_server\.log")
        self.assertNotIn("--append", step)  # truncated per boot, as the old > was


if __name__ == "__main__":
    unittest.main()
