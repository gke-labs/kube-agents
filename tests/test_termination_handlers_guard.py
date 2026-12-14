"""Tests for tests/testing/termination_handlers.py, the guard against a test
leaving the Boskos pool's signal handlers installed (#9604)."""

import importlib.util
import pathlib
import re
import signal
import sys
import types
import unittest

from tests.testing import termination_handlers

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BOSKOS_POOL = _REPO_ROOT / "hack" / "boskos_pool.py"

# The suites that drive a sweep's main() or the reconcile's hold, each of
# which installs a boskos_pool handler when signal.signal is not mocked.
_GUARDED_MODULES = (
    "scripts/test_ci_gitlab_forge.py",
    "tests/test_ci_sweep_agent_pulls.py",
    "tests/test_ci_sweep_compute_plants.py",
    "tests/test_fleet_reconcile.py",
)


def _handler(name, module):
    """A function that reads as `module.name` to the guard."""
    fn = types.FunctionType((lambda signum, frame: None).__code__, {}, name)
    fn.__module__ = module
    return fn


class GuardTest(unittest.TestCase):
    def setUp(self):
        saved = {sig: signal.getsignal(sig) for sig in termination_handlers.TERMINATION_SIGNALS}
        self.addCleanup(lambda: [signal.signal(sig, h) for sig, h in saved.items() if h is not None])

    def test_a_leaked_boskos_pool_handler_raises_and_is_put_back(self):
        before = signal.getsignal(signal.SIGTERM)
        guard = termination_handlers.install()
        signal.signal(signal.SIGTERM, _handler("terminate", termination_handlers.BOSKOS_POOL_MODULE))
        with self.assertRaisesRegex(termination_handlers.TerminationHandlerLeak, r"SIGTERM -> boskos_pool\.terminate"):
            guard.uninstall()
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_every_leaked_signal_is_named(self):
        guard = termination_handlers.install()
        signal.signal(signal.SIGTERM, _handler("_defer", "boskos_pool"))
        signal.signal(signal.SIGINT, _handler("terminate", "boskos_pool"))
        with self.assertRaises(termination_handlers.TerminationHandlerLeak) as caught:
            guard.uninstall()
        self.assertIn("SIGTERM -> boskos_pool._defer", str(caught.exception))
        self.assertIn("SIGINT -> boskos_pool.terminate", str(caught.exception))

    def test_an_unchanged_handler_passes(self):
        termination_handlers.install().uninstall()

    def test_another_modules_handler_is_put_back_without_raising(self):
        before = signal.getsignal(signal.SIGTERM)
        guard = termination_handlers.install()
        signal.signal(signal.SIGTERM, _handler("on_term", "collect_shadow"))
        guard.uninstall()
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_a_boskos_pool_handler_there_at_install_is_not_a_leak(self):
        installed = _handler("terminate", "boskos_pool")
        signal.signal(signal.SIGTERM, installed)
        termination_handlers.install().uninstall()
        self.assertIs(signal.getsignal(signal.SIGTERM), installed)


class WiringTest(unittest.TestCase):
    def test_the_signals_are_the_pools(self):
        spec = importlib.util.spec_from_file_location("boskos_pool_for_guard_test", _BOSKOS_POOL)
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(_BOSKOS_POOL.parent))
        try:
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(_BOSKOS_POOL.parent))
        self.assertEqual(termination_handlers.TERMINATION_SIGNALS, module.TERMINATION_SIGNALS)
        # A handler's __module__ is the name its module was loaded under, so
        # the guard sees the pool's handlers only when the pool is imported as
        # boskos_pool: test_the_pool_scripts_imports_are_by_bare_name pins that.
        self.assertEqual(module.terminate.__module__, "boskos_pool_for_guard_test")

    def test_each_suite_that_reaches_the_pool_installs_the_guard(self):
        for path in _GUARDED_MODULES:
            with self.subTest(path=path):
                text = (_REPO_ROOT / path).read_text(encoding="utf-8")
                self.assertRegex(text, r"(?m)^def setUpModule\(\):\n(?:    .*\n)*?    _TERMINATION_HANDLERS = termination_handlers\.install\(\)")
                self.assertRegex(text, r"(?m)^def tearDownModule\(\):\n(?:    .*\n)*?        _TERMINATION_HANDLERS\.uninstall\(\)|^def tearDownModule\(\):\n    _TERMINATION_HANDLERS\.uninstall\(\)")

    def test_the_pool_scripts_imports_are_by_bare_name(self):
        # The guard matches __module__ == "boskos_pool": the scripts import it by that name.
        for script in ("ci_sweep_agent_pulls.py", "ci_sweep_compute_plants.py", "fleet_reconcile.py"):
            with self.subTest(script=script):
                self.assertRegex((_REPO_ROOT / "hack" / script).read_text(encoding="utf-8"), r"(?m)^import boskos_pool\b")


if __name__ == "__main__":
    unittest.main()
