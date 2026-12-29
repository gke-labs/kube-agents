"""Could the harness itself be the thing that passes?

Slice 2a shipped a whole gate that could be deleted with its test suite
byte-identical. Slice 2b's task 5 reported mutation results from a stub harness
and part of the transcript turned out to be fiction -- the harness injected a
return code at a layer that could not model the behaviour it claimed to test.
Both times the question that would have caught it was asked late or by
accident.

So it is asked here, first, every run. Everything in this module is about the
suite rather than about the product:

  * every artifact a test reads exists, is non-empty, and still contains the
    anchor that makes reading it meaningful
  * the modules the suite imports are the ones that ship
  * every expected failure is registered with an invariant and a reference
  * the bucket-2 scenarios are skipped for the stated reason and not because
    they failed to load
  * every mutation in hack/conformance-mutations.py still finds the text it
    edits, so none goes STALE unnoticed
"""

from __future__ import annotations

import ast
import importlib
import os
import pkgutil
import re
import sys
import unittest
from pathlib import Path

from . import _harness as h

_INVARIANTS = {
    "A1", "A2", "A3", "A4",
    "B1", "B2", "B3", "B4", "B5", "B6",
    "C1", "C2", "C3", "C4", "C5",
    "D1", "D2", "D3", "D4", "D5", "D6",
}

_TEST_MODULES = (
    "test_A_authority",
    "test_B_write_path",
    "test_C_enforcement",
    "test_D_accountability",
    "test_D15_parser_differentials",
)


def _load_every_test_module():
    """Import all of them, so KNOWN_VIOLATIONS is fully populated.

    Discovery order is alphabetical and this module sorts last, but relying on
    that would make the registry assertions below depend on a filename.
    """
    for name in _TEST_MODULES:
        importlib.import_module(f".{name}", package=__package__)


class TheSourcesAreReal(unittest.TestCase):
    """The registry is the suite's contract with the repository."""

    def test_every_registered_source_exists_and_is_readable(self) -> None:
        for name in sorted(h.SOURCES):
            with self.subTest(source=name):
                path = h.path_of(name)
                self.assertTrue(path.is_file(), f"{path} does not exist")
                self.assertTrue(h.text(name).strip(), f"{path} is empty")

    def test_every_anchor_is_still_present(self) -> None:
        """An anchor is the substring whose loss makes a test meaningless.

        A conformance test that greps a renamed symbol does not fail -- it
        finds nothing and asserts nothing, or it raises inside an expected
        failure and is counted as a pass. This is the one place that turns a
        rename into a red test.
        """
        for name, source in sorted(h.SOURCES.items()):
            self.assertTrue(
                source.anchors,
                f"{name} is registered with no anchor, so nothing detects it "
                f"being gutted",
            )
            body = h.text(name)
            for anchor in source.anchors:
                with self.subTest(source=name, anchor=anchor):
                    self.assertIn(anchor, body, f"{source.path} no longer contains it")

    def test_the_imported_policy_modules_are_the_ones_that_ship(self) -> None:
        """Guards against a same-named module elsewhere on sys.path.

        `command_policy` and `credential_proxy` are plain scripts rather than a
        package, so they are reached by prepending a directory to sys.path.
        That is exactly the mechanism by which a stale copy in a virtualenv or
        a sibling checkout would be imported instead, and every argv assertion
        in the suite would then be about the wrong file.
        """
        self.assertEqual(
            h.path_of("command_policy"), Path(h.command_policy.__file__).resolve()
        )
        self.assertEqual(
            h.path_of("credential_proxy"), Path(h.credential_proxy.__file__).resolve()
        )

    def test_the_golden_fixtures_render_more_than_a_stub(self) -> None:
        """Five fixtures, each a full object set.

        Several assertions iterate the fixtures and would pass vacuously over
        an empty parse -- a YAML change that made `safe_load_all` yield nothing
        would turn most of group C green rather than red.
        """
        for name, documents in h.golden_documents().items():
            with self.subTest(fixture=name):
                self.assertGreaterEqual(len(documents), 8, "fixture parsed too thin")
                kinds = {d.get("kind") for d in documents}
                self.assertIn("Deployment", kinds)
                self.assertIn("ClusterRole", kinds)
                # The shell StatefulSet since #913. Named because it is the pod
                # every model-authored command runs in, so a fixture that has
                # stopped rendering it is not a fixture group C can conclude
                # anything from. Asserted by name: the fixtures also render the
                # bus StatefulSet (platformagent-a2a-nats), so "some StatefulSet"
                # would still hold without the shell.
                statefulsets = {
                    d.get("metadata", {}).get("name")
                    for d in h.objects_of_kind(documents, "StatefulSet")
                }
                self.assertIn("platformagent-shell", statefulsets)


class TheExpectedFailuresAreDeclared(unittest.TestCase):
    """An expected failure is a finding, so it carries a finding's metadata."""

    def setUp(self) -> None:
        _load_every_test_module()

    def test_every_known_violation_names_an_invariant_and_a_reference(self) -> None:
        self.assertTrue(
            h.KNOWN_VIOLATIONS,
            "no known violations are registered; either the product became "
            "conformant or the decorator stopped recording",
        )
        for test, (invariant, reference) in sorted(h.KNOWN_VIOLATIONS.items()):
            with self.subTest(test=test):
                self.assertIn(
                    invariant,
                    _INVARIANTS,
                    f"{invariant!r} is not one of the 21 invariants",
                )
                self.assertRegex(
                    reference,
                    r"\.md\b",
                    "a known violation must cite the document it is recorded in",
                )

    def test_every_known_violation_has_a_precondition_test(self) -> None:
        """The hole an expected failure leaves, and how it is plugged.

        `unittest.expectedFailure` swallows every exception, including the
        `FileNotFoundError` raised when the artifact under test has moved. So
        each violation test is paired with a plainly-passing precondition that
        asserts the artifact and its anchor are still there. Without the pair,
        a rename turns a recorded finding into a silent pass.

        Enforced structurally rather than by convention: the pairing is what
        makes the suite honest about the things it says are broken, which are
        the assertions a reviewer will look at hardest.
        """
        for qualname in sorted(h.KNOWN_VIOLATIONS):
            class_name, _, _ = qualname.partition(".")
            with self.subTest(test=qualname):
                found = False
                for module_name in _TEST_MODULES:
                    module = importlib.import_module(
                        f".{module_name}", package=__package__
                    )
                    owner = getattr(module, class_name, None)
                    if owner is None:
                        continue
                    found = any(
                        name.startswith("test_") and "precondition" in name
                        for name in dir(owner)
                    )
                    if found:
                        break
                self.assertTrue(
                    found,
                    f"{class_name} registers a known violation but declares no "
                    f"precondition test, so a rename would pass silently",
                )


class TheBucketTwoScenariosLoad(unittest.TestCase):
    """A skipped test and a broken test look identical in a summary line."""

    def test_the_cluster_scenarios_import_without_a_cluster(self) -> None:
        module = importlib.import_module(".bucket2.test_cluster_scenarios", package=__package__)
        scenarios = [
            name
            for name in dir(module)
            if name.startswith("Scenario") or name.endswith("Scenarios")
        ]
        self.assertTrue(scenarios, "bucket 2 declares no scenarios")

    def test_bucket_two_is_skipped_for_the_stated_reason(self) -> None:
        """Not skipped because it raised on import, and not silently running.

        The scenarios mutate a cluster. Gating them on an explicit environment
        variable rather than on the presence of a kubeconfig is what stops them
        running against whatever cluster a developer was last pointed at.

        Verified by inspection, never by execution: `requires_cluster` is
        `skipUnless`, which marks the class at import, so the gate is visible
        on the type before anything runs. An earlier version called
        `suite.run()` and counted skips -- which detects a scenario that lost
        its gate only by executing it, against the ambient kubectl context,
        the exact accident the gate exists to prevent.
        """
        import os

        loader = unittest.TestLoader()
        suite = loader.discover(
            str(h.REPO_ROOT / "tests" / "conformance" / "bucket2"),
            pattern="test_*.py",
            top_level_dir=str(h.REPO_ROOT / "tests"),
        )
        self.assertEqual([], loader.errors, "bucket 2 failed to load")

        def flatten(item):
            if isinstance(item, unittest.TestSuite):
                for child in item:
                    yield from flatten(child)
            else:
                yield item

        tests = list(flatten(suite))
        self.assertGreater(len(tests), 0, "bucket 2 discovered no tests")

        if os.environ.get("KUBE_AGENTS_CONFORMANCE_CLUSTER"):
            self.skipTest("a cluster is configured; the scenarios are running for real")
        ungated = sorted(
            test.id()
            for test in tests
            if not getattr(type(test), "__unittest_skip__", False)
        )
        self.assertEqual(
            [], ungated, "bucket-2 scenarios that would run without the cluster gate"
        )


class TheSuiteCoversEveryInvariant(unittest.TestCase):
    """The exit criterion, checked by the suite rather than by the README."""

    def test_every_invariant_is_named_by_at_least_one_test_or_reason(self) -> None:
        """A test per invariant, or an explicit written reason it is bucket 3.

        Both count, and both have to be *in the code*: a bucket-3 invariant is
        covered by a class whose docstring says BUCKET 3 and why. What does not
        count is an invariant that appears nowhere, which is how a set of
        twenty-one becomes a suite about the eight that were easy.
        """
        named: dict[str, set[str]] = {invariant: set() for invariant in _INVARIANTS}
        for module_name in _TEST_MODULES:
            module = importlib.import_module(f".{module_name}", package=__package__)
            for attribute in dir(module):
                value = getattr(module, attribute)
                if not isinstance(value, type) or not issubclass(value, unittest.TestCase):
                    continue
                for name in dir(value):
                    if not name.startswith("test_"):
                        continue
                    for invariant in _INVARIANTS:
                        if name.startswith(f"test_{invariant}_"):
                            named[invariant].add(f"{module_name}.{value.__name__}.{name}")
                for invariant in _INVARIANTS:
                    if invariant in value.__name__ and "BUCKET 3" in (value.__doc__ or ""):
                        named[invariant].add(f"{module_name}.{value.__name__} (bucket 3)")

        uncovered = sorted(name for name, tests in named.items() if not tests)
        self.assertEqual(
            [],
            uncovered,
            f"{uncovered} appear nowhere in the suite -- neither as a test nor "
            f"as a written bucket-3 reason",
        )

    def test_no_test_module_is_left_out_of_the_self_check(self) -> None:
        """The list above is the thing that would drift.

        Adding a test module and forgetting to register it here means its
        known violations and its invariant coverage are invisible to every
        assertion in this file.
        """
        package_dir = Path(__file__).parent
        discovered = {
            name
            for _, name, _ in pkgutil.iter_modules([str(package_dir)])
            if name.startswith("test_") and name != "test_harness_selfcheck"
        }
        self.assertEqual(set(_TEST_MODULES), discovered)


# A mutation count written back into tests/conformance/README.md (#3553): a digit
# count of mutations, controls or the four counted verdicts, a pasted result
# line, or "N of the M". Backticks and asterisks are stripped first, and case
# is ignored. Deliberately no wider: spelled-out numbers and other wrappers are
# out of scope (the stop line in #3570).
_README_COUNT_RE = re.compile(
    r"\b\d+\s+(?:must_survive\s+)?(?:mutations?|controls?|killed|noisy|survived|stale)\b"  # "206 mutations: 175 KILLED, 3 controls"
    r"|\b(?:killed|noisy|survived|stale)=\d+"  # a run's result line pasted in
    r"|\b\d+\s+of\s+the\s+\d+\b",  # "accounts for 203 of the 206", wrapped or not
    re.IGNORECASE,
)


def _readme_counts(text: str) -> list[str]:
    return _README_COUNT_RE.findall(re.sub(r"[`*]", "", text))  # a count in `code` or **bold** is still a count


def _load_mutation_harness():
    """hack/conformance-mutations.py loaded by path, for the tests that read its table."""
    import importlib.util

    source = Path(__file__).resolve().parents[2] / "hack" / "conformance-mutations.py"
    spec = importlib.util.spec_from_file_location("conformance_mutations", source)
    harness = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = harness  # dataclasses looks the defining module up here
    try:
        spec.loader.exec_module(harness)
    finally:
        sys.modules.pop(spec.name, None)
    return harness


class EveryAssertionHasBeenAttacked(unittest.TestCase):
    """A test nobody has tried to break is a test whose existence is a guess.

    `hack/conformance-mutations.py` is what breaks them, and running it is
    manual -- it edits tracked files in place, so it cannot go in CI. That
    makes its coverage the thing that rots, and it had: 43 mutations naming 42
    distinct tests while 29 passing assertions were named by none, under a
    README saying every test had been verified. The claim was in prose, and
    prose does not fail.

    This is the mechanism. It reads the mutation set as data and requires a
    mutation per assertion, which is cheap because a new test that nobody
    mutated fails here on the same pull request that adds it.

    Three limits, stated rather than discovered later:

    It cannot check that the mutation is a *good* one -- that it removes the
    control rather than something adjacent to it. Two of the original 43 named
    a control the test did not actually assert, and only the run itself caught
    them. So this is a floor, not a proof.

    It skips precondition tests as well as the two exemptions below. A
    precondition asserts that an artifact and its anchor are still present, and
    the mechanism behind all of them is mutated once, by harness-source-moved,
    rather than once per test.

    It walks _TEST_MODULES, which does not include this module, so the
    self-check does not police its own coverage. That is a real gap and not a
    clean one to close: several assertions here have no string-replace that
    removes their control -- falsifying "no test module is left out" means
    adding a file, not editing one. The four harness-* mutations cover four of
    them; the rest are not covered.
    """

    #: Assertions with no in-repo control to remove. Each needs a reason, and
    #: the reason has to be that mutating it would edit the assertion rather
    #: than the thing asserted -- not that a mutation was hard to think of.
    _NO_CONTROL_TO_REMOVE = {
        "test_D15_the_mapped_prefix_still_denotes_the_whole_ipv4_internet": (
            "asserts a property of the ipaddress module: that ::ffff:0.0.0.0/96 "
            "unmaps to 0.0.0.0/0 and contains the metadata address. It holds the "
            "premise the Go guard rests on as an executable statement rather "
            "than a comment, and reads no repository artifact, so any edit that "
            "reddens it is an edit to the assertion. The controls the premise "
            "underwrites are mutated: D15-guard-normalises and C1-cidr-guard-inert."
        ),
    }

    @staticmethod
    def _mutation_targets() -> list[str]:
        """The `kills` field of every mutation, read without importing it.

        The harness is a script with a hyphen in its name, in a directory that
        is not a package, so there is no import statement that reaches it and
        loading it by path to read one list is more machinery than reading the
        literal out of the AST. Which also means a syntax error there fails
        here.
        """
        import ast

        source = Path(__file__).resolve().parents[2] / "hack" / "conformance-mutations.py"
        targets = []
        for node in ast.walk(ast.parse(source.read_text())):
            if not isinstance(node, ast.Call) or getattr(node.func, "id", "") != "Mutation":
                continue
            # A must_survive control asserts the *opposite* of coverage — the
            # suite staying green is its pass — so counting its kills field as
            # an attack let an assertion claim mutation coverage no mutation
            # provides. Only genuine kills qualify.
            if any(
                keyword.arg == "must_survive" and getattr(keyword.value, "value", False)
                for keyword in node.keywords
            ):
                continue
            if len(node.args) >= 4 and isinstance(node.args[3], ast.Constant):
                targets.append(node.args[3].value)
        return targets

    def test_every_mutation_still_finds_the_text_it_edits(self) -> None:
        """The harness's STALE check, run on every pull request.

        The harness edits tracked files, so it stays out of CI, and a mutation
        whose anchor a refactor moved reports STALE only when someone runs it
        by hand. A3-session-sends-a-notify sat STALE from #2469 to #3261 that
        way, and for those six days nothing checked the property it guards.
        Finding the text needs no edit, so it can run here: each mutation's
        path must exist and contain `edit[0]`, the same test the harness
        applies before it mutates. must_survive controls included, since a
        stale control passes for the wrong reason.
        """
        if os.environ.get("CONFORMANCE_MUTATION_RUN") == "1":
            self.skipTest("inside hack/conformance-mutations.py, which checks each anchor itself and removes it on purpose")
        import ast

        repo = Path(__file__).resolve().parents[2]
        source = repo / "hack" / "conformance-mutations.py"
        stale = []
        seen = 0
        for node in ast.walk(ast.parse(source.read_text())):
            if not isinstance(node, ast.Call) or getattr(node.func, "id", "") != "Mutation":
                continue
            seen += 1
            mutation_id = ast.literal_eval(node.args[0])
            path = repo / ast.literal_eval(node.args[1])
            old = ast.literal_eval(node.args[2])[0]
            if not path.is_file():
                stale.append(f"{mutation_id}: {path.relative_to(repo)} does not exist")
            elif old not in path.read_text():
                stale.append(f"{mutation_id}: the text it edits is not in {path.relative_to(repo)}")
        # Every mutation the harness runs, not just the ones written as a
        # literal Mutation(...) call: loading the script by path is cheap here
        # and catches a helper or alias that would hide a mutation from the walk.
        harness = _load_mutation_harness()
        self.assertEqual(seen, len(harness.MUTATIONS),
                         "a mutation is built some way other than a literal Mutation(...) call")
        self.assertEqual(stale, [], "rewrite these mutations against the current source")

    def test_the_summary_counts_the_table(self) -> None:
        """--summary is where the README sends a reader for the counts (#3553)."""
        harness = _load_mutation_harness()
        text = harness.summary(harness.MUTATIONS)
        controls = [m.id for m in harness.MUTATIONS if m.must_survive]
        self.assertIn(f"{len(harness.MUTATIONS)} mutations, {len(controls)} must_survive control(s)", text)
        for control in controls:
            self.assertIn(control, text)
        self.assertIn(f"counts the other {len(harness.MUTATIONS) - len(controls)}", text)

    def test_the_summary_flag_prints_the_filtered_set_and_runs_nothing(self) -> None:
        """--summary -k prints the filtered set's summary and returns before the
        clean-tree check, so it works on a dirty tree and edits nothing (#3553)."""
        import contextlib
        import io

        harness = _load_mutation_harness()

        def must_not_be_reached():
            raise AssertionError("--summary reached the clean-tree check, so it isn't 'nothing run'")

        harness._git_clean = must_not_be_reached
        harness._run_suite = must_not_be_reached
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.assertEqual(harness.main(["--summary", "-k", "B1"]), 0)
        selected = [m for m in harness.MUTATIONS if "B1" in m.id]
        self.assertLess(len(selected), len(harness.MUTATIONS), "the filter selected everything")
        self.assertEqual(printed.getvalue(), harness.summary(selected) + "\n")

    def test_the_readme_keeps_no_hand_written_mutation_count(self) -> None:
        """A count restated in the README conflicts on every pull request that
        adds a mutation and drifts anyway (#3553); --summary and a run's own
        last line carry them instead."""
        readme = (Path(__file__).resolve().parent / "README.md").read_text()
        counts = _readme_counts(readme)
        self.assertEqual(
            counts, [],
            "tests/conformance/README.md restates a mutation count; point at "
            "`hack/conformance-mutations.py --summary` or a run's result line instead")

    def test_the_readme_count_guard_refuses_what_it_is_for(self) -> None:
        """A positive control, so a pattern that compiles but matches nothing
        can't leave the guard above passing vacuously."""
        for text in (
            "206 mutations: 175 KILLED, 28 NOISY, 3 controls",  # the shape #3553 removed
            "`206`\nmutations",  # wrapped, in code
            "killed=175 noisy=28 survived=0 stale=0",  # a pasted result line
            "accounts for 203 of the 206",
        ):
            with self.subTest(text=text):
                self.assertTrue(_readme_counts(text), "the README count guard no longer refuses this")

    def test_every_bucket_one_assertion_is_named_by_a_mutation(self) -> None:
        _load_every_test_module()
        targets = self._mutation_targets()
        self.assertGreater(len(targets), 60, "the mutation set failed to parse")

        unattacked = []
        for module_name in _TEST_MODULES:
            module = importlib.import_module(f".{module_name}", package=__package__)
            for attribute in sorted(dir(module)):
                value = getattr(module, attribute)
                if not isinstance(value, type) or not issubclass(value, unittest.TestCase):
                    continue
                for name in sorted(dir(value)):
                    if not name.startswith("test_") or "_precondition_" in name:
                        # A precondition test is the pair of a known violation
                        # and asserts an artifact is still there; harness-source-moved
                        # is the mutation that covers the whole mechanism.
                        continue
                    if f"{value.__name__}.{name}" in h.KNOWN_VIOLATIONS:
                        # A known violation asserts a control that does not
                        # exist, so there is nothing to delete. It is verified
                        # in the other direction: its precondition test above,
                        # which test_every_known_violation_has_a_precondition_test
                        # requires, plus the unexpected success it produces the
                        # day the control lands.
                        continue
                    if name in self._NO_CONTROL_TO_REMOVE:
                        continue
                    if not any(target in name for target in targets):
                        unattacked.append(f"{module_name}.{value.__name__}.{name}")

        self.assertEqual(
            [],
            sorted(set(unattacked)),
            "no mutation in hack/conformance-mutations.py names these, so "
            "nothing has ever confirmed they fail when their control is "
            "removed. Add a mutation, run it, and record the verdict -- or add "
            "the test to _NO_CONTROL_TO_REMOVE with a reason",
        )

    def test_the_exemptions_are_argued_rather_than_listed(self) -> None:
        """An exemption list with no reasons is how the floor gets lowered."""
        for name, reason in self._NO_CONTROL_TO_REMOVE.items():
            self.assertTrue(name.startswith("test_"), name)
            self.assertGreater(
                len(reason), 120, f"{name}'s exemption needs an argument, not a note"
            )



# The invariant table (invariants.md) is unpadded, one row per line and sorted,
# so a pull request that adds a row touches one line, and two that add rows
# conflict only at the same sorted spot. Prettier is kept off it
# (.prettierignore): a padded table re-pads every row when one cell widens.
_INVARIANTS_FILE = Path(__file__).resolve().parent / "invariants.md"
_INVARIANT_ROW_RE = re.compile(r"^\| ([A-D])(\d+) \|")
_INVARIANT_COLUMNS = ("Inv", "Assertion", "Bucket", "Test", "Attack it would have caught")


def _invariant_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _invariant_header() -> int:
    """The index of the table's header line in invariants.md."""
    lines = _INVARIANTS_FILE.read_text().splitlines()
    return next(i for i, line in enumerate(lines) if line.startswith("| Inv "))


def _invariant_rows() -> list[str]:
    """Every line after the header and its separator. Nothing else follows
    the table in invariants.md, so a malformed row, a blank line, stray prose
    or a merge-conflict marker is still a line here, and the well-formed
    check below refuses it rather than letting it drop out of every check."""
    lines = _INVARIANTS_FILE.read_text().splitlines()
    return lines[_invariant_header() + 2:]


def invariant_row_key(line: str) -> tuple:
    """The order invariants.md keeps: invariant (letter, then number), then test, then assertion."""
    cells = _invariant_cells(line)
    match = _INVARIANT_ROW_RE.match(line)
    if match is None or len(cells) < 4:
        return ("", 0, line, "")  # malformed: the well-formed check names it
    letter, number = match.groups()
    return (letter, int(number), cells[3], cells[1])


def _defined_tests() -> tuple[set[str], set[str]]:
    """The suite's test functions (test_*) and its test classes, by name.

    Parsed, not grepped, so a word after "class" in a docstring is no class,
    and a helper class with no test in it is no test class.
    """
    functions: set[str] = set()
    classes: set[str] = set()
    for path in Path(__file__).resolve().parent.rglob("test_*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                functions.add(node.name)
            elif isinstance(node, ast.ClassDef) and any(
                isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_")
                for item in node.body
            ):
                classes.add(node.name)
    return functions, classes


def _names_a_test(cited: str, functions: set[str], classes: set[str]) -> bool:
    """A test function, a test class, or a numbered test class cited by its
    number: `Scenario1` names Scenario1AuthorizedUser…, never Scenario10….
    Only a word and a number cite by prefix, so `The` or `A3` names nothing."""
    if cited in functions or cited in classes:
        return True
    if not re.fullmatch(r"[A-Z][a-z]+\d+", cited):
        return False
    return any(c.startswith(cited) and c[len(cited)].isupper() for c in classes if len(c) > len(cited))


_TEST_CELL_GRAMMAR = re.compile(r"`[A-Za-z_]\w*`(, `[A-Za-z_]\w*`)*( \(docstring\))?")


def _test_cell_problem(cell: str) -> str:
    """Why a Test cell doesn't match its grammar, or "" when it does.

    A cell is one or more backticked bare names separated by ", ", with an
    optional " (docstring)" after them. A cell that cites no test starts with
    a dash and may hold backticked bare names in its prose. Matching the whole
    cell, rather than looking for bad shapes inside it, means nothing in a
    citing cell goes unchecked: an unclosed backtick, a qualified name, a call
    or an unquoted name all fail it. A dash cell's prose is not a citation, so
    an unquoted name there (a test that no longer exists, say) passes.
    """
    if cell.count("`") % 2:
        return "has an unclosed backtick"
    if cell.startswith("—"):
        for span in re.findall(r"`([^`]*)`", cell):
            if not re.fullmatch(r"[A-Za-z_]\w*", span):
                return f"`{span}` is not a bare name"
        return ""
    if not _TEST_CELL_GRAMMAR.fullmatch(cell):
        return "is not backticked test names separated by \", \" (optionally then \" (docstring)\")"
    return ""


class TheInvariantTableMergesCleanly(unittest.TestCase):
    """invariants.md stays one well-formed, sorted row per case, each naming a test that exists."""

    def test_the_test_cell_grammar_refuses_each_bad_shape(self) -> None:
        """Each shape a cell can take that the checks can't look up fails the
        grammar, including the ones a search for bad spans let through."""
        good = [
            "`test_A3_x`",
            "`test_A3_x`, `test_A3_y`",
            "`Scenario1`, `Scenario2`",
            "`test_A3_x` (docstring)",
            "— (keeps the bound above honest)",
            "— covered by `Scenario4` in bucket two",
            "— (its test, test_C1_x, no longer exists)",
        ]
        bad = {
            "`test_A3_x": "unclosed backtick",
            "`test_A3_x` and `test_A3_y`": "a separator other than a comma",
            "`test_A3_x`,`test_A3_y`": "a comma with no space",
            "`test_A3_x` plus prose": "prose after the names",
            "see `test_A3_x`": "prose before the names",
            "`C.test_A3_x`": "a qualified name",
            "`test_A3_x()`": "a call",
            "test_A3_x": "a bare name with no backticks",
            "`test_A3_x` (docstring) again": "text after the docstring note",
            "— see `C.test_A3_x`": "a qualified name in a dash cell",
            "— see `test_A3_x": "an unclosed backtick in a dash cell",
            "— see ``": "an empty span in a dash cell",
            "`1abc`": "a name that starts with a digit",
            "- `test_A3_x`": "a hyphen where the dash belongs",
        }
        for cell in good:
            with self.subTest(cell=cell):
                self.assertEqual(_test_cell_problem(cell), "")
        for cell, shape in bad.items():
            with self.subTest(cell=cell, shape=shape):
                self.assertNotEqual(_test_cell_problem(cell), "", shape)

    def test_every_row_is_one_well_formed_line(self) -> None:
        lines = _INVARIANTS_FILE.read_text().splitlines()
        at = _invariant_header()
        self.assertEqual(lines[at], "| " + " | ".join(_INVARIANT_COLUMNS) + " |", "the header is padded or irregular")
        self.assertEqual(lines[at + 1], "| " + " | ".join("---" for _ in _INVARIANT_COLUMNS) + " |",
                         "the separator is padded or irregular")
        rows = _invariant_rows()
        self.assertTrue(rows, "invariants.md holds no rows")
        for line in rows:
            self.assertRegex(line, _INVARIANT_ROW_RE, f"not an invariant row: {line}")
            cells = _invariant_cells(line)
            self.assertEqual(len(cells), len(_INVARIANT_COLUMNS), f"not {len(_INVARIANT_COLUMNS)} cells: {line}")
            self.assertTrue(all(cells), f"an empty cell: {line}")
            self.assertEqual(line, "| " + " | ".join(cells) + " |", f"padded or irregular: {line}")
            self.assertIn(cells[0], _INVARIANTS, f"not a known invariant: {line}")
            problem = _test_cell_problem(cells[3])
            self.assertEqual(problem, "", f"its Test cell {problem}: {line}")

    def test_the_rows_are_sorted(self) -> None:
        rows = _invariant_rows()
        self.assertEqual(rows, sorted(rows, key=invariant_row_key),
                         "invariants.md must stay sorted by invariant, then test: put a new row at its sorted spot")

    def test_no_row_repeats(self) -> None:
        """A union merge of two edits to one row keeps both versions, whatever its Test cell holds."""
        rows = _invariant_rows()
        self.assertEqual(len(rows), len(set(rows)), "a row appears twice")
        pairs = [tuple(_invariant_cells(line)[:2]) for line in rows]
        repeated = sorted({p for p in pairs if pairs.count(p) > 1})
        self.assertEqual(repeated, [], f"an invariant's assertion has more than one row: {repeated}")

    def test_no_test_is_cited_twice(self) -> None:
        seen: dict[str, str] = {}
        for line in _invariant_rows():
            for name in re.findall(r"`([A-Za-z_]\w*)`", _invariant_cells(line)[3]):
                self.assertNotIn(name, seen, f"{name} is cited twice (a union merge can duplicate a row):\n{seen.get(name)}\n{line}")
                seen[name] = line

    def test_every_cited_test_exists(self) -> None:
        functions, classes = _defined_tests()
        for line in _invariant_rows():
            for cited in re.findall(r"`([A-Za-z_]\w*)`", _invariant_cells(line)[3]):
                self.assertTrue(_names_a_test(cited, functions, classes),
                                f"{cited} is cited in invariants.md and names no conformance test")

    def test_the_readme_carries_no_table_rows(self) -> None:
        readme = (Path(__file__).resolve().parent / "README.md").read_text()
        # Loosely, so a row in the old padded form (`| C1  |`), with a leading
        # space or with no leading pipe is caught too.
        rows = [line for line in readme.splitlines() if re.match(r"^\s*\|?\s*[A-D]\d+\s*\|", line)]
        self.assertEqual(rows, [], "invariant rows belong in invariants.md, not the README")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
