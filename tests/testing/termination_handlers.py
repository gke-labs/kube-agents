"""Test support: keep a test module from leaving the Boskos pool's signal handlers installed.

`hack/boskos_pool.py` turns SIGTERM and SIGINT into a `Terminated` raise
(`terminate`), and holds them back inside its critical regions (`_defer`). The
pool sweeps install `terminate` in their `main()`
(`hack/ci_sweep_agent_pulls.py`, `hack/ci_sweep_compute_plants.py`) and the
reconcile's hold swaps in `_defer` (`hack/fleet_reconcile.py`). A test that
reaches one of those without mocking `signal.signal` leaves the handler on the
process. Every later test in the same process then sees a different
`_defer_terminations`: it finds `terminate` installed and calls
`signal.signal` again, and a suite that counts those calls fails, though it
passes on its own (#9604).

`install()` records the handlers when a module's tests start, and
`Guard.uninstall()`, at the module's end, puts them back. It raises when a test
left a `boskos_pool` handler installed, naming the signal and the handler, so
the module that leaked fails rather than the suites that run after it.
"""

from __future__ import annotations

import signal

# hack/boskos_pool.py's TERMINATION_SIGNALS, repeated so this module imports
# nothing from hack/; tests/test_termination_handlers_guard.py holds the two equal.
TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGINT)
# The module the handlers come from: hack/ is put on sys.path and the pool
# module imported by its bare name, by the scripts and by their tests.
BOSKOS_POOL_MODULE = "boskos_pool"


class TerminationHandlerLeak(AssertionError):
    """A test left a boskos_pool signal handler installed on the process."""


class Guard:
    def __init__(self, saved: dict):
        self.saved = saved

    def uninstall(self) -> None:
        """Put each signal's handler back as `install()` found it, and raise
        TerminationHandlerLeak when one of them was a boskos_pool handler."""
        leaked = []
        for sig, before in self.saved.items():
            now = signal.getsignal(sig)
            if now is not before and getattr(now, "__module__", None) == BOSKOS_POOL_MODULE:
                leaked.append(f"{signal.Signals(sig).name} -> {BOSKOS_POOL_MODULE}.{getattr(now, '__name__', now)}")
            # None: a handler not installed from Python, which cannot be put back.
            if before is not None:
                signal.signal(sig, before)
        if leaked:
            raise TerminationHandlerLeak(
                "a test in this module left the Boskos pool's handler installed ("
                + ", ".join(leaked)
                + "); mock signal.signal around the main() it calls, as the sweep suites do"
            )


def install() -> Guard:
    """Record the termination signals' handlers; call `uninstall()` on the result at the module's end."""
    return Guard({sig: signal.getsignal(sig) for sig in TERMINATION_SIGNALS})
