"""The Python shards' setup on the self-hosted pool restores Python and retries.

    python3 -m unittest tests.test_python_toolcache_retry

The pool's image has no Python in its toolcache, so `setup-python` downloaded
it from GitHub's releases on every shard, and GitHub's rate limit and stalled
downloads failed shards and ejected merge-queue entries (#10568). The
`test-shard` job restores the toolcache's Python from the Actions cache on the
pool, and retries a failed setup once after a pause. Deleting either fails no
run and reports green until the next bad minute, so this holds the shape, read
from the parsed YAML:

- the first `setup-python` step has an `id` and continues on error only on the
  pool (`runner.environment == 'self-hosted'`), so a hosted failure still fails
  the job at once;
- the next step is a pause gated on that id's failure, which warns and sleeps;
- the step after is the same action with the same inputs on the same gate, with
  no `continue-on-error`, so a second failure fails the job;
- the toolcache restore before the setup and the save after it run only on the
  pool and use one key, and the save's gate is a plain `&&` of the pool, a push
and main (no `||`, no `!`), so it runs only on a push to main: a pull
  request's run (code nobody has reviewed yet) never writes the cache that later
  jobs execute Python from.

The synthetic cases hold each way the shape can break, so a walk that matches
nothing cannot pass.
"""

import copy
import pathlib
import re
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "python-tests.yml"
_JOB = "test-shard"
_SETUP = "actions/setup-python@"
_POOL = "runner.environment == 'self-hosted'"


def _conjuncts(gate: str):
    """The `&&`-joined clauses of an `if:`, or None if it has `||` or a `!` negation.

    A clause found only as a substring could sit under `||` or `!` and gate
    nothing, so the save's gate must be a plain conjunction of exact clauses.
    """
    gate = " ".join(gate.split())
    if gate.startswith("${{") and gate.endswith("}}"):
        gate = gate[3:-2]
    if "||" in gate or re.search(r"!(?!=)", gate):
        return None
    return [c.strip() for c in gate.split("&&")]


def _steps(doc: dict) -> list:
    return doc["jobs"][_JOB]["steps"]


def _problems(doc: dict) -> list:
    """Each way the job's Python setup misses the shape, or [] when it holds."""
    steps = _steps(doc)
    setups = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith(_SETUP)]
    if len(setups) != 2:
        return [f"want two {_SETUP} steps (the setup and its second try), found {len(setups)}"]
    first, retry = setups
    problems = []
    step = steps[first]
    sid = step.get("id")
    if not sid:
        return ["the first setup-python step has no id to gate its retry on"]
    if step.get("continue-on-error") != "${{ " + _POOL + " }}":
        problems.append(f"the first setup-python step's continue-on-error is {step.get('continue-on-error')!r}, not the pool-only expression")
    gate = f"steps.{sid}.outcome == 'failure'"
    if retry != first + 2:
        problems.append("the second try is not two steps after the first, with the pause between")
    else:
        pause = steps[first + 1]
        run = str(pause.get("run", ""))
        if pause.get("if") != gate or "::warning::" not in run or "sleep " not in run:
            problems.append("the step after the first setup is not a pause on its failure that warns and sleeps")
    second = steps[retry]
    if second.get("if") != gate:
        problems.append(f"the second try's gate is {second.get('if')!r}, not {gate!r}")
    if "continue-on-error" in second:
        problems.append("the second try continues on error, so a second failure would not fail the job")
    if second.get("uses") != step.get("uses") or second.get("with") != step.get("with"):
        problems.append("the second try is not the same action with the same inputs")
    restores = [s for s in steps[:first] if str(s.get("uses", "")).startswith("actions/cache/restore@")]
    saves = [s for s in steps[retry + 1 :] if str(s.get("uses", "")).startswith("actions/cache/save@")]
    if len(restores) != 1 or len(saves) != 1:
        problems.append("want one toolcache restore before the setup and one save after it")
    else:
        restore, save = restores[0], saves[0]
        if restore.get("if") != _POOL:
            problems.append(f"the toolcache restore runs on {restore.get('if')!r}, not only on the pool")
        conjuncts = _conjuncts(str(save.get("if", "")))
        if conjuncts is None:
            problems.append("the toolcache save's gate uses || or a ! negation, so its clauses may not all hold")
        else:
            for part in (_POOL, "github.event_name == 'push'", "github.ref == 'refs/heads/main'"):
                if part not in conjuncts:
                    problems.append(f"the toolcache save's gate lacks the clause {part!r}: a pull request's or the merge queue's run could write the Python later jobs run")
        if restore.get("with") != save.get("with"):
            problems.append("the toolcache restore and save differ in path or key")
    return problems


class PythonToolcacheRetryTest(unittest.TestCase):
    def setUp(self):
        self.doc = yaml.safe_load(_WORKFLOW.read_text())

    def test_the_shards_restore_python_and_retry_on_the_pool(self):
        self.assertEqual([], _problems(self.doc))

    def test_each_way_the_shape_breaks_is_caught(self):
        def first_setup(doc):
            return next(s for s in _steps(doc) if str(s.get("uses", "")).startswith(_SETUP))

        def drop(name):
            def f(doc):
                steps = _steps(doc)
                steps[:] = [s for s in steps if s.get("name") != name]
            return f

        def set_on_first(key, value):
            def f(doc):
                first_setup(doc)[key] = value
            return f

        def second_continues(doc):
            setups = [s for s in _steps(doc) if str(s.get("uses", "")).startswith(_SETUP)]
            setups[1]["continue-on-error"] = True

        def restore_everywhere(doc):
            next(s for s in _steps(doc) if str(s.get("uses", "")).startswith("actions/cache/restore@")).pop("if")

        def save(doc):
            return next(s for s in _steps(doc) if str(s.get("uses", "")).startswith("actions/cache/save@"))

        def save_gate_without(part):
            def f(doc):
                save(doc)["if"] = str(save(doc)["if"]).replace(part, "true")
            return f

        def save_gate(wrap):
            def f(doc):
                save(doc)["if"] = wrap(" ".join(str(save(doc)["if"]).split()))
            return f

        breaks = {
            "a save on any event": save_gate_without("github.event_name == 'push'"),
            "a save from any ref": save_gate_without("github.ref == 'refs/heads/main'"),
            "a save on every runner": save_gate_without(_POOL),
            "a save gate under ||": save_gate(lambda g: f"true || ({g})"),
            "a save gate with an || clause": save_gate(lambda g: g.replace(" && github.event_name", " || github.event_name")),
            "a negated save gate": save_gate(lambda g: f"!({g})"),
            "no second try": drop("Set up Python, second try"),
            "no pause": drop("Wait before retrying the Python download"),
            "continue-on-error on every runner": set_on_first("continue-on-error", True),
            "no continue-on-error": set_on_first("continue-on-error", False),
            "a second try that continues on error": second_continues,
            "a restore on every runner": restore_everywhere,
            "no save": drop("Save the pool's Python toolcache"),
        }
        for name, mutate in breaks.items():
            with self.subTest(name):
                doc = copy.deepcopy(self.doc)
                mutate(doc)
                self.assertNotEqual([], _problems(doc), f"{name} reads as the right shape")


if __name__ == "__main__":
    unittest.main()
