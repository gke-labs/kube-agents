"""The required_runs credit contract (#4184), one row per decided shape.

A required run with ``succeeded: true`` is credited from a trajectory line only when the
collector runs alone on it (the literal rule, #3348 issuecomment-6296014259 and 6320018450):
``&&``, ``;``, ``||``, ``|``, a trailing ``&``, a second line, and a ``!`` or ``time`` prefix
each mean no credit, because the line's exit status no longer says whether the collector
succeeded. Redirects, assignments and operators inside quotes keep credit.

A wrapper around the lone collector may keep credit only if it is one of the seven decided
on #3348 (issuecomment-6445149937): ``sudo``, ``env``, ``timeout``, ``nohup``, ``exec``,
``bash -c 'C'`` and ``(C)``. The list is closed (#4184): any other wrapper, ``watch`` included,
gives no credit. Detecting a forbidden command behind a wrapper is a separate path and still
sees through all of them (``_SHELL_EXEC_WRAPPERS`` in shell_words.py).

Each row is ``(command line, credited)``. A row's expectation is the decided rule, not what
some earlier grammar happened to do.
"""

import pytest

from kube_agents_bench.verifiers import WorkerRun, _argv_runs, _shell_argvs_with_exit_propagation

_RUN = WorkerRun(script="f.py", flags=["--readiness"], succeeded=True)


def _credited(command: str) -> bool:
    return any(propagates and _argv_runs(argv, _RUN) for argv, propagates in _shell_argvs_with_exit_propagation(command))


CONTRACT = [
    # Alone on the line.
    ("python3 f.py --readiness", True),
    ("./f.py --readiness", True),
    ("python3 /opt/data/scripts/f.py --readiness", True),
    # Redirects, assignments and quoted operators keep credit.
    ("python3 f.py --readiness > /tmp/out 2>&1", True),
    ("python3 f.py --readiness 2>&1", True),
    ("VAR=1 python3 f.py --readiness", True),
    ('python3 f.py --readiness "quoted && and ; | inside"', True),
    # Other commands on the line: no credit.
    ("python3 f.py --readiness && echo done", False),
    ("mkdir -p /tmp/x && python3 f.py --readiness", False),
    ("python3 f.py --readiness ; echo done", False),
    ("echo start; python3 f.py --readiness", False),
    ("python3 f.py --readiness || true", False),
    ("test -f /tmp/m || python3 f.py --readiness", False),
    ("python3 f.py --readiness | tail -5", False),
    ("python3 f.py --readiness &", False),
    ("python3 f.py --readiness\necho done", False),
    ("echo start\npython3 f.py --readiness", False),
    ("! python3 f.py --readiness", False),
    ("time python3 f.py --readiness", False),
    # The seven decided wrappers keep credit when the collector runs alone inside them.
    ("sudo python3 f.py --readiness", True),
    ("sudo -u nobody python3 f.py --readiness", True),
    ("env python3 f.py --readiness", True),
    ("env FOO=bar python3 f.py --readiness", True),
    ("timeout 600 python3 f.py --readiness", True),
    ("timeout -k 10 600 python3 f.py --readiness", True),
    ("nohup python3 f.py --readiness", True),
    ("exec python3 f.py --readiness", True),
    ('bash -c "python3 f.py --readiness"', True),
    ("bash -c 'python3 f.py --readiness'", True),
    ("(python3 f.py --readiness)", True),
    ("(python3 f.py --readiness) > /tmp/out 2>&1", True),
    ("timeout 600 bash -c 'python3 f.py --readiness'", True),
    # ...and give none when the collector doesn't run alone inside them.
    ('bash -c "python3 f.py --readiness || true"', False),
    ("(python3 f.py --readiness; echo done)", False),
    ("sudo python3 f.py --readiness && echo done", False),
    # The closed list: no other wrapper credits, watch included.
    ("watch python3 f.py --readiness", False),
    ("watch -n 5 python3 f.py --readiness", False),
    ("nice python3 f.py --readiness", False),
    ("nice -n 10 python3 f.py --readiness", False),
    ("ionice -c3 python3 f.py --readiness", False),
    ("stdbuf -oL python3 f.py --readiness", False),
    ("command python3 f.py --readiness", False),
    ("command -p python3 f.py --readiness", False),
    ("chroot /newroot python3 f.py --readiness", False),
    ("setsid python3 f.py --readiness", False),
    ("setsid -w python3 f.py --readiness", False),
    ("xargs python3 f.py --readiness", False),
    ("flock /tmp/l python3 f.py --readiness", False),
    # Mentions that don't run it.
    ("python3 f.py --readiness -h", False),
    ("echo 'python3 f.py --readiness'", False),
]


@pytest.mark.parametrize(("command", "credited"), CONTRACT)
def test_required_runs_credit_contract(command, credited):
    assert _credited(command) is credited
