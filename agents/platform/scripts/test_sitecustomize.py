"""Tests for the deferred runtime-patch hook in sitecustomize.

The contract these pin down is a performance one with a correctness tail. The
operator puts this directory on ``PYTHONPATH`` for the agent container, so
``sitecustomize`` executes in every Python the pod starts — including the four
interpreters Hermes' environment probe spawns per session and the fresh
subprocess kanban spawns per card. Calling the ``install()`` hooks eagerly there
dragged ``slack_bolt`` and its transitive dependencies into all of them. So:
nothing heavy at startup, but each patch must still be in place before the
gateway reaches the thing it patches — a Slack adapter the gateway holds no real
bot token without, and the card-delivery path that would otherwise drop every
file the agent wrote inside the shell sandbox.
"""

import importlib
import importlib._bootstrap
import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

# How long the forced import race in FinderMustNotImportTest waits at each
# checkpoint and for the two threads to return. Under the old hook neither
# thread ever returns, so a genuine deadlock trips any finite deadline; a
# healthy run finishes in milliseconds. Sixty seconds rather than five or ten
# because the Python sweep runs one test process per core, and on a CI runner
# with four of them the shorter deadlines expired without a hang.
RACE_DEADLINE_SECONDS = 60
# The parent's cap on the race subprocess. The child can spend the full
# deadline at each of its three waits before it reports, so the cap sits
# above their sum: a cap that fires first kills the child before it prints
# which deadline passed and where the threads sat.
RACE_SUBPROCESS_TIMEOUT_SECONDS = 4 * RACE_DEADLINE_SECONDS
# How often the child looks at thread B while it decides which way the race
# went. Both outcomes are reached in microseconds, so this only bounds how
# long an answer sits unread.
RACE_POLL_SECONDS = 0.01

# The attribute name CPython gh-130094 left behind in ``_find_and_load_unlocked``
# -- 857bdba0ac on the 3.14 line, backported as b0a181d8fc and first released in
# 3.13.16. The change added:
#
#     if getattr(parent_spec, '_initializing', False):
#         _call_with_frames_removed(import_, parent)
#
# so importing ``pkg.sub`` while ``pkg`` is still executing its ``__init__``
# re-imports ``pkg`` and blocks on its module lock before any ``sys.meta_path``
# finder is consulted. 3.13.15, 3.12 and 3.11 consult the finder first.
INITIALIZING_PARENT_MARKER = "_initializing"

# Loaded by path rather than by name, because `import sitecustomize` cannot
# reach this one. CPython's `site.py` imports whatever `sitecustomize` it finds
# at interpreter startup, before any test code runs, so `sys.modules` is
# already bound by the time the `sys.path.insert` above happens. Debian and
# Ubuntu ship their own at `/usr/lib/python3.N/sitecustomize.py` — including on
# the Ubuntu runner where `.github/workflows/k8s-operator-test.yml` runs
# `make -C k8s-operator test` against the system interpreter with no
# `actions/setup-python` step. The plain import bound that module and every
# test here failed with `AttributeError: no attribute 'install_hook'`.
#
# Loading by path also removes the quieter half of the hazard: had the system
# module happened to export these names, the suite would have exercised the
# wrong module and passed.
_spec = importlib.util.spec_from_file_location(
    "_repo_sitecustomize", SCRIPTS_DIR / "sitecustomize.py"
)
sitecustomize = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sitecustomize)


def _waits_on_initializing_parent():
    """Does this interpreter carry gh-130094's wait on an initializing parent?

    Decides which of ``FinderMustNotImportTest``'s two orders is reachable.
    Asked of the running interpreter's own ``importlib`` rather than of a table
    of release numbers, because a distributor that backports the change into an
    older patch release leaves the version it came with: a table would answer
    for such an interpreter with its version's upstream behaviour instead of its
    own. ``getattr``'s argument reaches the code object as a constant rather
    than a name, but read both, so a rewrite to a plain ``parent_spec.``
    attribute access still counts.

    A wrong answer is loud rather than silent. Each of the two tests below
    expects the outcome the other one does, so a misread here reds with
    ``'RACED' != 'BLOCKED'`` rather than skipping the pair.
    """
    code = importlib._bootstrap._find_and_load_unlocked.__code__
    return INITIALIZING_PARENT_MARKER in code.co_consts + code.co_names


class InstallHookRegistrationTest(unittest.TestCase):
    """``install_hook`` defers the configured relays' patches, and the rest."""

    def test_no_relay_configured_still_defers_the_unconditional_patches(self):
        # These fix a gateway behaviour that has nothing to do with a relay, so
        # a direct-token install needs them as much as a proxied one does.
        meta_path = []
        finder = sitecustomize.install_hook(meta_path=meta_path, environ={})
        self.assertEqual(finder._module_names, sitecustomize.UNCONDITIONAL_PATCHES)
        self.assertIs(meta_path[0], finder)

    def test_empty_relay_url_is_not_configured(self):
        meta_path = []
        finder = sitecustomize.install_hook(
            meta_path=meta_path, environ={"SLACK_RELAY_URL": ""}
        )
        self.assertEqual(finder._module_names, sitecustomize.UNCONDITIONAL_PATCHES)

    def test_registers_only_the_configured_relay(self):
        meta_path = ["existing-finder"]
        finder = sitecustomize.install_hook(
            meta_path=meta_path, environ={"SLACK_RELAY_URL": "http://relay"}
        )
        self.assertIsInstance(finder, sitecustomize.PatchOnImport)
        self.assertEqual(
            finder._module_names,
            ("slack_relay_patch",) + sitecustomize.UNCONDITIONAL_PATCHES,
        )
        self.assertNotIn("google_chat_relay_patch", finder._module_names)
        # Ahead of the standard finders, so the loader wrap happens before the
        # module is handed to them.
        self.assertIs(meta_path[0], finder)

    def test_registers_both_relays_when_both_configured(self):
        meta_path = []
        finder = sitecustomize.install_hook(
            meta_path=meta_path,
            environ={
                "SLACK_RELAY_URL": "http://relay",
                "GOOGLE_CHAT_RELAY_URL": "http://relay",
            },
        )
        self.assertEqual(
            finder._module_names,
            ("google_chat_relay_patch", "slack_relay_patch")
            + sitecustomize.UNCONDITIONAL_PATCHES,
        )


class DeferredInstallTest(unittest.TestCase):
    """The patch fires on the trigger import, and not a moment sooner."""

    def setUp(self):
        self.calls = []
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        # test_slack_relay_patch stubs `gateway` into sys.modules and leaves it
        # there. A module already in sys.modules is returned without consulting
        # sys.meta_path at all, so without this the finder would never be asked
        # and every assertion below would pass or fail for the wrong reason.
        # Put the stubs back afterwards; they are not ours to delete.
        self._saved_modules = {
            name: sys.modules.pop(name)
            for name in list(sys.modules)
            if name == "gateway" or name.startswith("gateway.")
        }
        self.addCleanup(sys.modules.update, self._saved_modules)

        # A stand-in for gateway.platform_registry that records whether it
        # executed, so we can prove the wrap did not swallow the real import.
        root = Path(self.tmpdir.name)
        (root / "gateway").mkdir()
        (root / "gateway" / "__init__.py").write_text("")
        (root / "gateway" / "platform_registry.py").write_text(
            textwrap.dedent(
                """
                class PlatformRegistry:
                    pass

                EXECUTED = True
                """
            )
        )
        (root / "unrelated_module.py").write_text("VALUE = 1\n")

        sys.path.insert(0, str(root))
        self.addCleanup(sys.path.remove, str(root))
        importlib.invalidate_caches()

        fake_relay = types.ModuleType("fake_relay_patch")
        fake_relay.install = lambda: self.calls.append("installed")
        sys.modules["fake_relay_patch"] = fake_relay
        self.addCleanup(sys.modules.pop, "fake_relay_patch", None)

        self.finder = sitecustomize.PatchOnImport(["fake_relay_patch"])
        sys.meta_path.insert(0, self.finder)
        self.addCleanup(self._discard_finder)
        self.addCleanup(self._purge_gateway)

    def _discard_finder(self):
        if self.finder in sys.meta_path:
            sys.meta_path.remove(self.finder)

    def _purge_gateway(self):
        for name in ("gateway.platform_registry", "gateway", "unrelated_module"):
            sys.modules.pop(name, None)

    def test_unrelated_import_does_not_install(self):
        importlib.import_module("unrelated_module")
        self.assertEqual(self.calls, [])

    def test_trigger_import_installs_and_still_executes_the_module(self):
        self.assertEqual(self.calls, [])
        registry = importlib.import_module("gateway.platform_registry")
        self.assertEqual(self.calls, ["installed"])
        # The wrapped loader must run the real module body, not replace it.
        self.assertTrue(registry.EXECUTED)
        self.assertTrue(hasattr(registry, "PlatformRegistry"))

    def test_install_runs_after_the_registry_is_importable(self):
        # Each install() begins with `from gateway.platform_registry import
        # PlatformRegistry`. If the hook fired before the module body finished,
        # that import would fail or see a half-built module.
        seen = []
        sys.modules["fake_relay_patch"].install = lambda: seen.append(
            importlib.import_module("gateway.platform_registry").PlatformRegistry
        )
        importlib.import_module("gateway.platform_registry")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].__name__, "PlatformRegistry")

    def test_finder_latches_after_firing(self):
        importlib.import_module("gateway.platform_registry")
        self.assertEqual(self.calls, ["installed"])
        # Re-importing must not double-apply; the patches are not all
        # idempotent by construction, they rely on their own sentinel flags.
        self._purge_gateway()
        importlib.invalidate_caches()
        importlib.import_module("gateway.platform_registry")
        self.assertEqual(self.calls, ["installed"])

    def test_missing_gateway_package_is_tolerated(self):
        # Wrapper scripts run under the system Python, which sees this
        # directory through PYTHONPATH but not Hermes' venv.
        def explode():
            raise ModuleNotFoundError("No module named 'gateway'", name="gateway")

        sys.modules["fake_relay_patch"].install = explode
        importlib.import_module("gateway.platform_registry")  # must not raise

    def test_failed_trigger_load_rearms_the_finder(self):
        # An install() that raises fails the trigger import, and Python drops
        # the half-loaded registry. The next import runs a fresh one, which
        # must be patched too rather than load behind a latch that already
        # fired.
        def explode_once():
            sys.modules["fake_relay_patch"].install = lambda: self.calls.append("installed")
            raise RuntimeError("deadlock detected by _ModuleLock")

        sys.modules["fake_relay_patch"].install = explode_once
        with self.assertRaises(RuntimeError):
            importlib.import_module("gateway.platform_registry")
        self.assertNotIn("gateway.platform_registry", sys.modules)
        importlib.import_module("gateway.platform_registry")
        self.assertEqual(self.calls, ["installed"])

    def test_failed_registry_body_rearms_the_finder(self):
        # The same holds when the registry's own body raises, before any
        # install() runs: the retry executes a fresh registry and patches it.
        gate = types.ModuleType("_registry_gate")
        gate.fail = True
        sys.modules["_registry_gate"] = gate
        self.addCleanup(sys.modules.pop, "_registry_gate", None)
        registry = Path(self.tmpdir.name) / "gateway" / "platform_registry.py"
        registry.write_text(
            textwrap.dedent(
                """
                import _registry_gate

                if _registry_gate.fail:
                    _registry_gate.fail = False
                    raise RuntimeError("registry body failed")

                class PlatformRegistry:
                    pass
                """
            )
        )
        importlib.invalidate_caches()
        with self.assertRaises(RuntimeError):
            importlib.import_module("gateway.platform_registry")
        self.assertEqual(self.calls, [])
        importlib.import_module("gateway.platform_registry")
        self.assertEqual(self.calls, ["installed"])

    def test_unrelated_import_error_propagates(self):
        def explode():
            raise ModuleNotFoundError("No module named 'slack_bolt'", name="slack_bolt")

        sys.modules["fake_relay_patch"].install = explode
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("gateway.platform_registry")


class FinderMustNotImportTest(unittest.TestCase):
    """The finder answers without importing, because Python calls it with the
    global import lock held.

    ``importlib.util.find_spec`` imports the parent package to read its
    ``__path__``. In a kanban worker the main thread is importing ``gateway``
    at the same moment the plugin-discovery thread imports
    ``gateway.platform_registry``; the hook then waited for the main thread
    while holding the global import lock, and the main thread waited for the
    global import lock. Every such worker sat with an 83-byte transcript until
    the dispatcher's stale timer killed it.
    """

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        (self.root / "gateway").mkdir()
        (self.root / "gateway" / "__init__.py").write_text("")
        (self.root / "gateway" / "platform_registry.py").write_text("EXECUTED = True\n")
        sys.path.insert(0, str(self.root))
        self.addCleanup(sys.path.remove, str(self.root))
        importlib.invalidate_caches()
        self._saved_modules = {
            name: sys.modules.pop(name)
            for name in list(sys.modules)
            if name == "gateway" or name.startswith("gateway.")
        }
        self.addCleanup(sys.modules.update, self._saved_modules)
        self.addCleanup(self._purge_gateway)

    def _purge_gateway(self):
        for name in ("gateway.platform_registry", "gateway"):
            sys.modules.pop(name, None)

    def test_find_spec_does_not_import_the_parent_package(self):
        finder = sitecustomize.PatchOnImport([])
        spec = finder.find_spec(
            "gateway.platform_registry", [str(self.root / "gateway")], None
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        self.assertNotIn("gateway", sys.modules)

    def _run_forced_race(self):
        """Stage the losing order in a subprocess and report which way it went.

        Thread A sits inside ``gateway/__init__`` while thread B imports the
        trigger module, and A then needs the global import lock for a fresh
        module. The child prints ``RACED`` when B reached the hook while A held
        the package -- the order the old hook never returned from, measured on
        3.12 and on 3.13 before 3.13.16 -- and ``BLOCKED`` when the interpreter
        parked B on the package's module lock before any finder ran
        (gh-130094, see ``INITIALIZING_PARENT_MARKER``). Either way it goes on
        to release A and check that both threads return and that the trigger
        module executed, so only the two callers' expectation of which order
        was reachable differs.

        That shared tail runs everywhere but can only catch a deadlock on the
        interpreters that reach ``RACED``: where B parks on the package lock
        it never meets the hook, so there is nothing for any hook to hang on.
        On those, ``test_find_spec_does_not_import_the_parent_package`` is
        what rejects a hook that imports the parent.

        A subprocess rather than this process because under the old hook
        neither thread ever returns, and a deadline can end a child.
        """
        (self.root / "gateway" / "__init__.py").write_text(
            textwrap.dedent(
                """
                import sys
                ctl = sys.modules["_deadlock_ctl"]
                ctl.started.set()
                # No deadline: A may only go on once B is inside the hook, or
                # a slow B lets A finish before the race was forced and the
                # run passes vacuously. The main thread's checkpoint on B
                # bounds this wait and exits the process, taking this daemon
                # thread with it.
                ctl.go.wait()
                import gateway_helper  # a new module: needs the global import lock
                """
            )
        )
        (self.root / "gateway_helper.py").write_text("VALUE = 1\n")
        script = textwrap.dedent(
            f"""
            import faulthandler, importlib, importlib.util, sys, threading, time, traceback, types
            DEADLINE = {RACE_DEADLINE_SECONDS}
            POLL = {RACE_POLL_SECONDS}
            sys.path.insert(0, {str(self.root)!r})
            spec = importlib.util.spec_from_file_location(
                "_sc", {str(SCRIPTS_DIR / "sitecustomize.py")!r}
            )
            sc = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sc)
            sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "PatchOnImport"]
            ctl = types.ModuleType("_deadlock_ctl")
            ctl.started, ctl.go, ctl.in_finder = threading.Event(), threading.Event(), threading.Event()
            sys.modules["_deadlock_ctl"] = ctl

            def fail(phase):
                # Every thread's stack to stderr, which the parent appends to
                # its assertion message, so the log says where A and B sat
                # rather than only that a deadline passed.
                sys.stdout.flush()
                faulthandler.dump_traceback(all_threads=True)
                print("FAILED:", phase, flush=True)
                sys.exit(1)

            # Signals the moment thread B is inside the hook, so A is released
            # only then: the race is forced, not left to a sleep.
            class Signalling(sc.PatchOnImport):
                def find_spec(self, fullname, path=None, target=None):
                    if fullname == sc.TRIGGER_MODULE:
                        ctl.in_finder.set()
                    return super().find_spec(fullname, path, target)

            patch = types.ModuleType("fake_patch")
            patch.install = lambda: None
            sys.modules["fake_patch"] = patch
            sys.meta_path.insert(0, Signalling(["fake_patch"]))
            # A thread that dies with an exception is as "not alive" as one
            # that returned, so liveness alone would read a regression that
            # raises in the hook as a pass. Each thread keeps its traceback
            # for the verdict below.
            errors = {{}}

            def run(name, module):
                try:
                    importlib.import_module(module)
                except BaseException:
                    errors[name] = traceback.format_exc()

            def parked_on_the_package_lock(thread):
                # gh-130094's re-import of the initializing parent is the only
                # path that nests a module-lock acquire *inside*
                # _find_and_load_unlocked. Without it the only lock B takes is
                # the trigger module's own, in _find_and_load, before that
                # frame exists -- and the parent is already in sys.modules by
                # the time A signalled, so the older re-import of a missing
                # parent cannot produce the pair either. So the two frames
                # together say B is waiting on the package, not passing
                # through on its way to the hook.
                frame = sys._current_frames().get(thread.ident)
                names = set()
                while frame is not None:
                    names.add(frame.f_code.co_name)
                    frame = frame.f_back
                return {{"acquire", "_find_and_load_unlocked"}} <= names

            def settle():
                # Both outcomes arrive in microseconds; the deadline is only
                # so a child that reaches neither reports rather than hangs.
                # Checking the hook first keeps a B that is already through it
                # from being read as blocked on the way in.
                end = time.monotonic() + DEADLINE
                while time.monotonic() < end:
                    if ctl.in_finder.is_set():
                        return "RACED"
                    if parked_on_the_package_lock(b):
                        return "BLOCKED"
                    time.sleep(POLL)
                fail(
                    "thread B neither reached the hook nor parked on the package's "
                    "module lock within %ds" % DEADLINE
                )

            a = threading.Thread(name="A", target=run, args=("A", "gateway"), daemon=True)
            b = threading.Thread(
                name="B", target=run, args=("B", sc.TRIGGER_MODULE), daemon=True
            )
            a.start()
            if not ctl.started.wait(DEADLINE):
                fail("thread A never entered gateway/__init__ within %ds" % DEADLINE)
            b.start()
            outcome = settle()
            ctl.go.set()
            # One deadline for both joins: a deadlocked pair is reported after
            # DEADLINE, not after one per thread.
            end = time.monotonic() + DEADLINE
            for t in (a, b):
                t.join(max(0, end - time.monotonic()))
            alive = [t.name for t in (a, b) if t.is_alive()]
            if alive:
                fail(
                    "deadlock: thread %s still alive %ds after release"
                    % (" and ".join(alive), DEADLINE)
                )
            for name, tb in errors.items():
                sys.stderr.write("thread %s raised:\\n%s" % (name, tb))
            if errors:
                fail("thread %s raised instead of finishing" % " and ".join(sorted(errors)))
            # Both returned cleanly: the trigger module must also have run,
            # or the hook handed back a spec that loaded nothing.
            if not getattr(sys.modules.get(sc.TRIGGER_MODULE), "EXECUTED", False):
                fail("the trigger module did not execute")
            print(outcome, flush=True)
            """
        )
        return subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=RACE_SUBPROCESS_TIMEOUT_SECONDS,
        )

    @unittest.skipIf(
        _waits_on_initializing_parent(),
        "this interpreter parks the trigger import on the package's module lock before any "
        "finder runs, so the losing order cannot be staged on it and no hook can deadlock "
        "here; test_the_trigger_import_waits_for_the_package_before_any_finder pins that "
        "ordering, and test_find_spec_does_not_import_the_parent_package is what rejects a "
        "hook that imports the parent",
    )
    def test_two_threads_importing_the_package_and_the_trigger_both_finish(self):
        # The deadlock guard proper: B reaches the hook with A holding the
        # package, which is the order the old hook never returned from.
        result = self._run_forced_race()
        self.assertEqual(result.stdout.strip(), "RACED", result.stdout + result.stderr)

    @unittest.skipUnless(
        _waits_on_initializing_parent(),
        "only interpreters carrying gh-130094 wait on an initializing parent; the rest stage "
        "the race itself in test_two_threads_importing_the_package_and_the_trigger_both_finish",
    )
    def test_the_trigger_import_waits_for_the_package_before_any_finder(self):
        # The other half of the same subprocess, asserted the other way round.
        # Here the import system -- not the hook -- is what keeps B out while A
        # is inside gateway/__init__, so there is no order to force and nothing
        # the old hook could deadlock on. Pinning that keeps the pair honest:
        # an interpreter that drops gh-130094 lets B reach the hook, this test
        # reds, and the deadlock guard above becomes reachable again rather
        # than staying skipped on a stale read of the import system. Both
        # threads must still return and the trigger must still execute once A
        # is released, which is what the shared child also checks.
        result = self._run_forced_race()
        self.assertEqual(result.stdout.strip(), "BLOCKED", result.stdout + result.stderr)


class StartupCostTest(unittest.TestCase):
    """The regression guard: importing sitecustomize stays cheap."""

    def test_startup_does_not_import_the_relay_modules(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SCRIPTS_DIR)
        env["SLACK_RELAY_URL"] = "http://127.0.0.1:9/relay"
        env["GOOGLE_CHAT_RELAY_URL"] = "http://127.0.0.1:9/relay"
        # `-S` would skip site processing, and with it sitecustomize; this has
        # to be a normal interpreter start to measure what the pod measures.
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; print(sorted(m for m in sys.modules "
                "if m.split('.')[0] in {'slack_relay_patch', "
                "'google_chat_relay_patch', 'sandbox_artifact_patch', "
                "'sandbox_exec', 'yaml', 'slack_bolt', 'slack_sdk', "
                "'aiohttp', 'gateway'}))",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip(),
            "[]",
            "sitecustomize pulled relay machinery into a plain interpreter start: "
            + result.stdout,
        )

    def test_sitecustomize_is_actually_loaded_by_that_interpreter(self):
        # Guards the test above from passing for the wrong reason — an empty
        # module list means nothing if sitecustomize never ran at all.
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SCRIPTS_DIR)
        env["SLACK_RELAY_URL"] = "http://127.0.0.1:9/relay"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; f=[type(x).__name__ for x in sys.meta_path]; "
                "print('PatchOnImport' in f, 'sitecustomize' in sys.modules)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "True True")


if __name__ == "__main__":
    unittest.main()
