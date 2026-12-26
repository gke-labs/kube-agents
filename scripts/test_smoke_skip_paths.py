#!/usr/bin/env python3
"""Guard for SMOKE_SKIP_RE: the smoke may skip a path only if the eval never reads it.

Run: cd scripts && python3 -m unittest test_smoke_skip_paths

A pull request that touches only skipped paths merges without the eval, so a
read path on the list lets a behaviour change merge ungraded. The list is a
deny-list on purpose: a new folder is not on it and runs the eval. This test
collects what the presubmit reads from the sources themselves and fails if
the list covers any of it:

  - the job's scripts, every hack/ script they run, source or import, and
    every tracked file those scripts name outside a comment;
  - every file the CI image build copies (deploy/docker/cloudbuild-ci.yaml
    and the Dockerfiles it names), and the ignore files that shape a build
    context;
  - the chart, the bench harness and the eval rosters, read whole.

A skipped file is also flagged when a read script or the harness names it,
which catches a path built from parts, such as
`Path(__file__).parents[3] / "scripts" / "x.py"`.

It also checks the list against Prow's copy, which merge_gate.py says to keep
identical: when Prow skips a path the gate does not, `Smoke gate` waits for a
status Prow never posts. `PROW_JOB_EXPECTED_MODE` records whether Prow is
expected to declare `skip_if_only_changed` (today's default) or run on-demand
(`always_run: false` with no `skip_if_only_changed`, `run_if_changed`, or YAML
merge key `<<:`); the network check accepts only the declared mode so an
unintentional removal of `skip_if_only_changed` still fails.
"""

import io
import os
import re
import subprocess
import sys
import unittest
import urllib.request
from collections import Counter
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
_TESTS_DIR = _HERE.parent / "tests"
for _dir in (_HERE, _TESTS_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import merge_gate as gate
from test_gcloudignore import gcloud_ignored, parse_gcloudignore
from test_images_ship_no_tests_or_lockfiles import (
    ignore_rules as dockerignore_rules,
    ignored as dockerignore_ignored,
)

ROOT = _HERE.parent
ROOT_DOCKERIGNORE = ".dockerignore"
ROOT_GCLOUDIGNORE = ".gcloudignore"
OWN_DOCKERIGNORE_SUFFIX = ".dockerignore"
AGENTS_PREFIX = "agents/"
#: Tracked trees under `agents/` that no image copies (contributor protocol only).
AGENTS_UNCOPIED_PREFIXES = ("agents/contributor/",)
#: Non-root persona sub-contexts built by `a2a/Dockerfile.persona-*` (never skipped).
AGENTS_PERSONA_RE = re.compile(r"^agents/[^/]+/persona/")
#: The steps of pull-kube-agents-smoke-test, in the order its command runs them.
JOB_SCRIPTS = (
    "hack/ci-revalidate.sh",
    "hack/ci-teardown.sh",
    "hack/ci-connection-test.sh",
    "hack/ci-deploy.sh",
    "hack/ci-eval-pr.sh",
)
CLOUDBUILD = "deploy/docker/cloudbuild-ci.yaml"
#: Read whole: helm installs the chart, `uv run` installs bench/ from its uv.lock and .python-version
#: and runs it, and the rosters pick the cases.
READ_TREES = ("charts/kube-agents/", "bench/", "hack/eval/")
#: Code the harness and the image entrypoints run, scanned for names of skipped files.
NAMING_TREES = ("bench/kube_agents_bench/", "deploy/")
#: Paths a job script names that the presubmit does not read, each with the reason.
NOT_READ = {
    "scripts/release/": "ci-deploy.sh sources common.sh only when RC_COMMIT_SHA is set, the release lane",
    "scripts/eval_dashboard/": "ci-eval-pr.sh skips the dashboard publish when PULL_NUMBER is set, so no presubmit runs it",
    "bench/cuj/": "manual critical user journeys; nothing in CI runs them (AGENTS.md)",
    "bench/dashboard/": "a SQL file for the dashboard; the harness does not read it",
    "bench/tests/": "the harness's unit tests, run by python-tests, not by the eval",
    "scripts/check_skill_size.py": "deploy/docker/skill_documents.py names it as one of its own readers",
    "scripts/check_prompt_assets.py": "deploy/docker/skill_documents.py names it as one of its own readers",
    "LICENSE": "ci-revalidate.sh names it in its inert-path regex",
    "OWNERS": "ci-revalidate.sh names it in its inert-path regex",
    "OWNERS_ALIASES": "ci-revalidate.sh names it in its inert-path regex",
    "terraform/examples/full-install/pool-reconcile-targets.json": "scripts/pool_install_inputs.py names it for the pool install reconcile and the verifier's opt-in marker check; no presubmit runs either",
    "terraform/examples/full-install/pool-reconcile-allow.json": "scripts/pool_install_inputs.py names it for the pool install reconcile and the verifier's opt-in marker check; no presubmit runs either",
}
#: `go build` never compiles these, and no Dockerfile the build names runs `go test`.
GO_TEST_RE = re.compile(r"_test\.go$")
#: Never read because a script names them: the eval runs no tests or workflows, and scripts name
#: those and the docs in prose. A Markdown file the eval reads reaches it through an image or a
#: read tree.
NOT_NAMED_RE = re.compile(r"(^|/)test_[^/]*\.py$|_test\.go$|\.md$|^\.github/")
#: Names too common to say which file a script means.
GENERIC_NAMES = {"README.md", "OWNERS", "LICENSE", "common.sh", "__init__.py", "conftest.py"}
# A build that runs `go test` on another project's module, fetched from the Go
# proxy: it compiles no `_test.go` file of this repository.
DOCKERFILES_THAT_TEST_ANOTHER_MODULE = {"deploy/github-token-minter/Dockerfile"}
DOCKERFILE_RE = re.compile(r"[\w./$-]*Dockerfile[\w.$-]*")
COPY_RE = re.compile(r"^\s*(?:COPY|ADD)\s+(.*)$", re.IGNORECASE)
PATH_TOKEN_RE = re.compile(r"(?:\$\{?SCRIPT_DIR\}?/)?(?:\.\./)*[\w.-]+(?:/[\w.-]+)*")
#: shellcheck's statement of what a `source` line resolves to, for paths built at run time.
SHELLCHECK_SOURCE_RE = re.compile(r"^\s*#\s*shellcheck\s+source=(\S+)", re.MULTILINE)
SOURCE_RE = re.compile(r"^\s*(?:source|\.)\s")
IMPORT_RE = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))")
IGNORE_FILE_RE = re.compile(r"(^|/)(\.dockerignore|\.gcloudignore|[^/]*\.dockerignore)$")
PROW_YAML_URL = (
    "https://raw.githubusercontent.com/GoogleCloudPlatform/oss-test-infra/master/"
    "prow/prowjobs/gke-labs/kube-agents/kube-agents-presubmits.yaml"
)
PROW_JOB = "pull-kube-agents-smoke-test"
PROW_MODE_SKIP_LIST = "skip_if_only_changed"
PROW_MODE_ON_DEMAND = "on_demand"
#: Expected trigger configuration for PROW_JOB in oss-test-infra. Keep set to
#: PROW_MODE_SKIP_LIST while Prow filters runs with `skip_if_only_changed`; flip
#: to PROW_MODE_ON_DEMAND alongside the oss-test-infra PR that removes
#: `skip_if_only_changed` (leaving `always_run: false` with no path trigger).
PROW_JOB_EXPECTED_MODE = PROW_MODE_SKIP_LIST
#: Prow's `skip_if_only_changed` before oss-test-infra takes the widened pattern.
#: It skips a strict subset of what `SMOKE_SKIP_RE` skips, so no pull request waits
#: on it while kube-agents lands ahead of oss-test-infra; delete this once Prow
#: carries the updated `SMOKE_SKIP_RE`.
PROW_BEFORE = (
    r"^(docs/|\.github/|\.agents/|\.claude/|examples/|tests/|admin_console/|terraform/"
    r"|agents/contributor/|bench/cuj/|bench/dashboard/|bench/tests/"
    r"|hack/slack-live-check/|scripts/dev/|scripts/eval_dashboard/|scripts/feedback_form/"
    r"|scripts/release/|scripts/testdata/)"
    r"|^scripts/test_[^/]+\.py$|_test\.go$|^[^/]+\.md$|^(hack|scripts)/[^/]+\.md$"
    r"|^hack/(ci-dashboard-refresh\.sh|conformance-mutations\.py|pool_pressure_cron\.sh"
    r"|slack-live-check-run\.sh)$"
    r"|^scripts/(case_owner|check_[a-z_]+|classify_risk|domain_allowlist|domain_coverage"
    r"|eval_rosters|generate_docs|github_api|hold_unresolved_threads|merge_gate"
    r"|notify_broken_main|notify_flaky_check|pool_pressure|request_reviewers|rerun_failed_checks"
    r"|skill_overlay|sync-upstream-skills)\.py$"
    r"|^scripts/installer/(README\.md|common\.sh|installer_common\.sh|min_versions\.sh"
    r"|print_instructions_[a-z]+\.sh)$"
    r"|^(LICENSE|OWNERS|OWNERS_ALIASES|\.gitignore|install\.sh|upgrade\.sh|uninstall\.sh"
    r"|install\.defaults\.env|install\.env\.example|requirements-test\.txt)$"
)
_PROW_JOB_START_RE = re.compile(rf"^(?P<indent> *)- name: {re.escape(PROW_JOB)}\s*(?:#.*)?$")
_PROW_SKIP_RE = re.compile(r"^skip_if_only_changed:\s*'((?:[^']|'')*)'\s*(?:#.*)?$")
_PROW_DISALLOWED_ONDEMAND_RE = re.compile(r"^(?:skip_if_only_changed|run_if_changed|<<)\s*:")
_PROW_ALWAYS_RUN_KEY_RE = re.compile(r"^always_run\s*:(.*)$")
_PROW_FALSE_VALUE_RE = re.compile(r"^\s*false\s*(?:#.*)?$")


def tracked():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return out.stdout.split()


def code_lines(path):
    """The lines of a script or module that are not whole-line comments."""
    text = (ROOT / path).read_text(errors="replace")
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def under(path, prefixes):
    return any(path.startswith(p) for p in prefixes)


def job_closure(files):
    """{path: the file that names it} for the job scripts and everything they name.

    Every path a hack/ script names counts. Past hack/ the scripts mention much they never
    run, so there only what they import or source counts.
    """
    named = {p: "the job" for p in JOB_SCRIPTS}
    queue = list(JOB_SCRIPTS)
    while queue:
        current = queue.pop()
        base = os.path.dirname(current)
        whole = current.startswith("hack/")
        directives = SHELLCHECK_SOURCE_RE.findall((ROOT / current).read_text(errors="replace"))
        for path in {os.path.normpath(p) for p in directives} - named.keys():
            if path in files and not NOT_NAMED_RE.search(path):
                named[path] = current
                if not under(path, NOT_READ):
                    queue.append(path)
        for line in code_lines(current):
            candidates = set()
            tokens = PATH_TOKEN_RE.findall(line) if whole or SOURCE_RE.match(line) else []
            for token in tokens:
                token = re.sub(r"^\$\{?SCRIPT_DIR\}?/", "", token).rstrip("/.")
                candidates.add(os.path.normpath(os.path.join(base, token)))
                candidates.add(os.path.normpath(token))
            module = imported_module(line) if current.endswith(".py") else None
            if module:
                candidates.add(os.path.join(base, module + ".py"))
            for path in candidates:
                if path not in files or path in named or NOT_NAMED_RE.search(path):
                    continue
                named[path] = current
                if path.endswith((".sh", ".py")) and not under(path, NOT_READ):
                    queue.append(path)
    return named


def imported_module(line):
    """The top-level module a Python import line names, or None."""
    match = IMPORT_RE.match(line)
    return (match.group(1) or match.group(2)).split(".")[0] if match else None


def build_dockerfiles():
    """Every Dockerfile cloudbuild-ci.yaml names; a shell variable in a name matches any text."""
    dockerfiles = set()
    for ref in DOCKERFILE_RE.findall((ROOT / CLOUDBUILD).read_text()):
        pattern = re.sub(r"\$\$?\{?\w+\}?", "*", ref)
        dockerfiles.update(str(p.relative_to(ROOT)) for p in ROOT.glob(pattern) if p.is_file())
    return sorted(dockerfiles)


def image_sources(files):
    """{path: the Dockerfile that copies it} for every image cloudbuild-ci.yaml builds.

    For root-context Dockerfiles without a sidecar `<Dockerfile>.dockerignore`,
    paths excluded by the root `.dockerignore` never enter the build context.
    """
    copied = {}
    root_rules = dockerignore_rules((ROOT / ROOT_DOCKERIGNORE).read_text(encoding="utf-8"))
    root_ignored_cache = {}
    for dockerfile in build_dockerfiles():
        joined = (ROOT / dockerfile).read_text().replace("\\\n", " ")
        sources = []
        for line in joined.splitlines():
            match = COPY_RE.match(line)
            if not match:
                continue
            if "--from" in match.group(1):
                continue
            words = [w for w in match.group(1).split() if not w.startswith("--")]
            sources.extend(w.strip('"') for w in words[:-1])
        named = [s for s in sources if s != "."]
        at_root = bool(named) and all((ROOT / s).exists() for s in named)
        context = "" if at_root else os.path.dirname(dockerfile)
        use_root_ignore = at_root and not (ROOT / (dockerfile + OWN_DOCKERIGNORE_SUFFIX)).is_file()
        for source in sources:
            prefix = os.path.normpath(os.path.join(context, source))
            prefix = "" if prefix == "." else prefix
            for path in files:
                if path == prefix or path.startswith(prefix + "/" if prefix else ""):
                    if use_root_ignore:
                        is_ignored = root_ignored_cache.get(path)
                        if is_ignored is None:
                            is_ignored = dockerignore_ignored(path, root_rules)
                            root_ignored_cache[path] = is_ignored
                        if is_ignored:
                            continue
                    copied.setdefault(path, dockerfile)
    return copied


def _prow_job_properties(yaml_text):
    """Top-level mapping lines of PROW_JOB, stripped of property indent, without a YAML parser."""
    lines = yaml_text.splitlines()
    start_idx = None
    indent_len = 0
    for idx, line in enumerate(lines):
        match = _PROW_JOB_START_RE.match(line)
        if match:
            start_idx = idx
            indent_len = len(match.group("indent"))
            break
    if start_idx is None:
        raise ValueError(f"{PROW_JOB} not found")
    prop_indent = " " * (indent_len + 2)
    props = []
    for line in lines[start_idx + 1 :]:
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        lead = len(line) - len(stripped)
        if lead <= indent_len:
            break
        if line.startswith(prop_indent) and stripped == line[len(prop_indent) :] and not stripped.startswith("\t"):
            props.append(stripped)
    return props


def prow_skip_pattern(yaml_text):
    """The skip_if_only_changed of PROW_JOB, read without a YAML parser."""
    for prop in _prow_job_properties(yaml_text):
        match = _PROW_SKIP_RE.match(prop)
        if match:
            return match.group(1).replace("''", "'")
    raise AttributeError(f"no single-quoted skip_if_only_changed for {PROW_JOB}")


def prow_is_on_demand(yaml_text):
    """Whether PROW_JOB is configured on-demand (explicit `always_run: false`, no path trigger or YAML merge)."""
    saw_always_run = False
    for prop in _prow_job_properties(yaml_text):
        if _PROW_DISALLOWED_ONDEMAND_RE.match(prop):
            return False
        match = _PROW_ALWAYS_RUN_KEY_RE.match(prop)
        if match:
            if not _PROW_FALSE_VALUE_RE.match(match.group(1)):
                return False
            saw_always_run = True
    return saw_always_run


class SkipListTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tracked()
        cls.fileset = set(cls.files)
        cls.closure = job_closure(cls.fileset)
        cls.copied = image_sources(cls.files)
        cls.skipped = [p for p in cls.files if gate.SMOKE_SKIP_RE.search(p)]

    def read_paths(self):
        """{path: why the presubmit reads it}."""
        read = {}
        for path, by in self.closure.items():
            read[path] = f"named by {by}"
        for path, dockerfile in self.copied.items():
            if not GO_TEST_RE.search(path):
                read.setdefault(path, f"copied by {dockerfile}")
        for path in self.files:
            if under(path, READ_TREES):
                read.setdefault(path, "in a tree the eval reads whole")
            if IGNORE_FILE_RE.search(path):
                read.setdefault(path, "shapes a build context")
        return {p: why for p, why in read.items() if not under(p, NOT_READ)}

    def test_no_path_the_presubmit_reads_is_skipped(self):
        read = self.read_paths()
        wrong = sorted(f"{p} ({read[p]})" for p in self.skipped if p in read)
        self.assertEqual(wrong, [], "SMOKE_SKIP_RE covers paths the eval reads; take them off the list")

    def test_no_skipped_file_is_named_by_code_the_eval_runs(self):
        readers = [p for p in self.closure if p.endswith((".sh", ".py"))]
        readers += [p for p in self.files if under(p, NAMING_TREES) and p.endswith((".sh", ".py"))]
        readers = [
            p for p in readers if not (under(p, NOT_READ) or gate.SMOKE_SKIP_RE.search(p) or NOT_NAMED_RE.search(p))
        ]
        counts = Counter(os.path.basename(p) for p in self.files)
        spellings = {}
        for path in self.skipped:
            name = os.path.basename(path)
            if under(path, NOT_READ) or counts[name] > 1 or name in GENERIC_NAMES or NOT_NAMED_RE.search(path):
                continue
            if re.search(r"[_-].*\.", name):
                spellings[name] = path
            elif "." in name:
                spellings[f'"{name}"'] = spellings[f"'{name}'"] = path
            if "/" in path:
                spellings[f"{os.path.basename(os.path.dirname(path))}/{name}"] = path
        pattern = re.compile(r"(?<![\w.-])(" + "|".join(re.escape(n) for n in spellings) + r")(?![\w-])")
        modules = {os.path.basename(p)[: -len(".py")]: p for p in self.skipped if p.endswith(".py")}
        wrong = set()
        for reader in sorted(set(readers)):
            for line in code_lines(reader):
                for match in pattern.finditer(line):
                    wrong.add(f"{spellings[match.group(1)]} (named in {reader})")
                module = imported_module(line) if reader.endswith(".py") else None
                if module in modules:
                    wrong.add(f"{modules[module]} (imported by {reader})")
        self.assertEqual(sorted(wrong), [], "code the eval runs names a skipped file")

    def test_not_read_entries_are_on_the_list(self):
        """An entry here that the list does not skip is stale, and hides nothing."""
        for prefix in NOT_READ:
            with self.subTest(prefix=prefix):
                inside = [p for p in self.files if p.startswith(prefix)]
                self.assertTrue(inside, f"{prefix} has no tracked file")
                self.assertTrue(any(gate.SMOKE_SKIP_RE.search(p) for p in inside))

    def test_the_collectors_find_what_the_eval_is_known_to_read(self):
        """If parsing drifts and these fall out, the first two tests would pass on nothing."""
        read = self.read_paths()
        for path in (
            "hack/ci-env.sh",
            "hack/ci-connection-test.sh",
            "hack/boskos_pool.py",
            "tags.env",
            "scripts/verify_ci_pool_project.py",
            "scripts/installer/gke_dns_endpoint.sh",
            "deploy/docker/patches/patchlib.py",
            "agents/platform/SOUL.md",
            "agents/platform/scripts/credential_proxy.py",
            "agents/platform/skills/fleet-audit/scripts/fixtures/dr_region_capacity_gap.json",
            "k8s-operator/.dockerignore",
            "k8s-api-proxy/go.mod",
            "charts/kube-agents/values.yaml",
            "bench/pyproject.toml",
        ):
            with self.subTest(path=path):
                self.assertIn(path, read)

    def test_an_import_names_its_module_file(self):
        """The name check reads `import github_api`, which never spells `github_api.py`."""
        for line in ("import github_api", "from github_api import GitHubAPI", "  import github_api.sub as g"):
            with self.subTest(line=line):
                self.assertEqual(imported_module(line), "github_api")
        self.assertIsNone(imported_module("github_api.call()"))

    def test_no_image_build_compiles_go_tests(self):
        """What makes `_test.go` safe to skip although the images copy it."""
        for dockerfile in build_dockerfiles():
            if dockerfile in DOCKERFILES_THAT_TEST_ANOTHER_MODULE:
                continue
            with self.subTest(dockerfile=dockerfile):
                self.assertNotRegex((ROOT / dockerfile).read_text(), r"\bgo\s+test\b")

    def test_agents_skipped_paths_are_excluded_from_images_and_uploads(self):
        """What makes skipped `agents/` paths safe: both .dockerignore and .gcloudignore drop them."""
        docker_rules = dockerignore_rules((ROOT / ROOT_DOCKERIGNORE).read_text(encoding="utf-8"))
        gcloud_rules = parse_gcloudignore((ROOT / ROOT_GCLOUDIGNORE).read_text(encoding="utf-8"))
        gcloud_cache = {}
        agents_skipped = [
            p
            for p in self.skipped
            if p.startswith(AGENTS_PREFIX) and not under(p, AGENTS_UNCOPIED_PREFIXES)
        ]
        self.assertGreater(len(agents_skipped), 100, "no skipped agents/ test paths found; pattern is stale")
        not_docker_ignored = [p for p in agents_skipped if not dockerignore_ignored(p, docker_rules)]
        not_gcloud_ignored = [
            p for p in agents_skipped if not gcloud_ignored(p, gcloud_rules, cache=gcloud_cache)
        ]
        in_persona = [p for p in agents_skipped if AGENTS_PERSONA_RE.match(p)]
        self.assertEqual(not_docker_ignored, [], "skipped agents/ path is not excluded by .dockerignore")
        self.assertEqual(not_gcloud_ignored, [], "skipped agents/ path is not excluded by .gcloudignore")
        self.assertEqual(in_persona, [], "skipped agents/ path lives inside a persona sub-context")

    def test_new_folders_run_the_eval(self):
        for path in ("newdir/x.py", "agents/newpersona/SOUL.md", "a2a/newsvc/main.go", "bench/newdir/x.py",
                     "hack/new_ci_step.sh", "scripts/new_tool.py", "scripts/installer/new.sh"):
            with self.subTest(path=path):
                self.assertTrue(gate.smoke_required([path]))


class ProwCopyParserTest(unittest.TestCase):
    """Offline tests for `prow_skip_pattern`, `prow_is_on_demand`, and `ProwCopyTest` dispatch."""

    def test_parses_single_quoted_skip_pattern_with_escaped_quotes(self):
        doc = f"  - name: {PROW_JOB}\n    skip_if_only_changed: '^(?:docs/|foo''bar)$'\n  - name: other\n"
        self.assertEqual(prow_skip_pattern(doc), "^(?:docs/|foo'bar)$")
        self.assertFalse(prow_is_on_demand(doc))

    def test_accepts_explicit_always_run_false_without_path_triggers(self):
        for indent in ("  ", "    "):
            prop = indent + "  "
            doc = (
                f"{indent}- name: {PROW_JOB}-gitlab\n"
                f"{prop}always_run: true\n"
                f"{indent}- name: {PROW_JOB}\n"
                f"{prop}always_run: false  # triggered on approval\n"
                f"{prop}optional: false\n"
                f"{indent}- name: other\n"
                f"{prop}run_if_changed: '^agents/'\n"
            )
            with self.subTest(indent=len(indent)):
                self.assertTrue(prow_is_on_demand(doc))

    def test_stops_at_sibling_section_and_ignores_nested_always_run(self):
        sibling_doc = (
            f"  - name: {PROW_JOB}\n"
            f"    optional: false\n"
            f"postsubmits:\n"
            f"  gke-labs/kube-agents:\n"
            f"    always_run: false\n"
        )
        self.assertFalse(prow_is_on_demand(sibling_doc))

        nested_doc = (
            f"  - name: {PROW_JOB}\n"
            f"    spec:\n"
            f"      args:\n"
            f"        - |\n"
            f"          always_run: false\n"
        )
        self.assertFalse(prow_is_on_demand(nested_doc))

    def test_rejects_missing_or_true_always_run_yaml_merges_and_malformed_triggers(self):
        cases = (
            f"  - name: {PROW_JOB}\n    always_run: true\n",
            f"  - name: {PROW_JOB}\n    always_run: false\n    always_run: true\n",
            f"  - name: {PROW_JOB}\n    always_run: false extra\n",
            f"  - name: {PROW_JOB}\n    optional: false\n",
            f"  - name: {PROW_JOB}\n    <<: *defaults\n    always_run: false\n",
            f'  - name: {PROW_JOB}\n    always_run: false\n    skip_if_only_changed: "^docs/"\n',
            f"  - name: {PROW_JOB}\n    always_run: false\n    run_if_changed: '^agents/'\n",
        )
        for doc in cases:
            with self.subTest(doc=doc):
                self.assertFalse(prow_is_on_demand(doc))

    def test_missing_job_raises(self):
        with self.assertRaises(ValueError):
            prow_is_on_demand("  - name: unrelated-job\n    always_run: false\n")

    def _run_prow_copy_with_doc(self, doc, expected_mode=PROW_MODE_SKIP_LIST):
        response = io.BytesIO(doc.encode("utf-8"))
        with (
            mock.patch.object(urllib.request, "urlopen", return_value=response),
            mock.patch.object(sys.modules[__name__], "PROW_JOB_EXPECTED_MODE", expected_mode),
        ):
            ProwCopyTest("test_prow_skips_the_same_paths").test_prow_skips_the_same_paths()

    def test_prow_copy_dispatch_offline(self):
        escaped = gate.SMOKE_SKIP_RE.pattern.replace("'", "''")
        before_escaped = PROW_BEFORE.replace("'", "''")
        skip_doc = f"  - name: {PROW_JOB}\n    skip_if_only_changed: '{escaped}'\n"
        before_doc = f"  - name: {PROW_JOB}\n    skip_if_only_changed: '{before_escaped}'\n"
        stale_other_doc = f"  - name: {PROW_JOB}\n    skip_if_only_changed: '^docs/'\n"
        on_demand_doc = f"  - name: {PROW_JOB}\n    always_run: false\n"
        missing_doc = "  - name: unrelated-job\n    always_run: false\n"
        malformed_doc = f'  - name: {PROW_JOB}\n    always_run: false\n    skip_if_only_changed: "^docs/"\n'
        run_if_doc = f"  - name: {PROW_JOB}\n    always_run: false\n    run_if_changed: '^agents/'\n"
        always_true_doc = f"  - name: {PROW_JOB}\n    always_run: true\n"
        yaml_merge_doc = f"  - name: {PROW_JOB}\n    <<: *base\n    always_run: false\n"

        # Default mode requires skip_if_only_changed, skips on exact PROW_BEFORE, and rejects other mismatches.
        self._run_prow_copy_with_doc(skip_doc, PROW_MODE_SKIP_LIST)
        with self.assertRaises(unittest.SkipTest):
            self._run_prow_copy_with_doc(before_doc, PROW_MODE_SKIP_LIST)
        with self.assertRaises(AssertionError):
            self._run_prow_copy_with_doc(stale_other_doc, PROW_MODE_SKIP_LIST)
        for label, doc, expected in (
            ("missing job", missing_doc, "not found"),
            ("on-demand while skip_list expected", on_demand_doc, "on_demand"),
            ("malformed trigger", malformed_doc, "no single-quoted skip_if_only_changed"),
            ("run_if_changed", run_if_doc, "no single-quoted skip_if_only_changed"),
            ("always_run true", always_true_doc, "no single-quoted skip_if_only_changed"),
            ("yaml merge", yaml_merge_doc, "no single-quoted skip_if_only_changed"),
        ):
            with self.subTest(mode=PROW_MODE_SKIP_LIST, label=label):
                with self.assertRaises(AssertionError) as ctx:
                    self._run_prow_copy_with_doc(doc, PROW_MODE_SKIP_LIST)
                self.assertIn(expected, str(ctx.exception))

        # On-demand mode accepts explicit always_run: false only, and rejects skip_if_only_changed or malformed configs.
        self._run_prow_copy_with_doc(on_demand_doc, PROW_MODE_ON_DEMAND)
        for label, doc, expected in (
            ("missing job", missing_doc, "not found"),
            ("skip_if_only_changed still present", skip_doc, "not configured on-demand"),
            ("PROW_BEFORE still present", before_doc, "not configured on-demand"),
            ("malformed trigger", malformed_doc, "not configured on-demand"),
            ("run_if_changed", run_if_doc, "not configured on-demand"),
            ("always_run true", always_true_doc, "not configured on-demand"),
            ("yaml merge", yaml_merge_doc, "not configured on-demand"),
        ):
            with self.subTest(mode=PROW_MODE_ON_DEMAND, label=label):
                with self.assertRaises(AssertionError) as ctx:
                    self._run_prow_copy_with_doc(doc, PROW_MODE_ON_DEMAND)
                self.assertIn(expected, str(ctx.exception))

        with self.assertRaises(AssertionError) as ctx:
            self._run_prow_copy_with_doc(skip_doc, "bogus")
        self.assertIn("unsupported PROW_JOB_EXPECTED_MODE", str(ctx.exception))


class ProwCopyTest(unittest.TestCase):
    """Needs the network, on purpose: Prow's copy of the skip pattern lives in another repository
    (PROW_YAML_URL), and only the live file shows that it matches PROW_JOB_EXPECTED_MODE (either
    an identical `skip_if_only_changed` regex or explicit on-demand `always_run: false` with no
    `skip_if_only_changed`, `run_if_changed`, or YAML merge key `<<:`). The read is one anonymous
    GET. Where the file cannot be read (the host is unreachable, or it answers with an error) the
    test is skipped, with the reason."""

    def test_prow_skips_the_same_paths(self):
        try:
            with urllib.request.urlopen(PROW_YAML_URL, timeout=20) as response:
                text = response.read().decode()
        except OSError as error:
            self.skipTest(f"oss-test-infra not reachable: {error}")
        if PROW_JOB_EXPECTED_MODE == PROW_MODE_SKIP_LIST:
            try:
                pattern = prow_skip_pattern(text)
            except ValueError:
                self.fail(f"{PROW_JOB} not found in {PROW_YAML_URL}; fix PROW_JOB or _prow_job_properties")
            except AttributeError:
                hint = (
                    f" (looks on-demand; if intentional, set PROW_JOB_EXPECTED_MODE = {PROW_MODE_ON_DEMAND!r})"
                    if prow_is_on_demand(text)
                    else ""
                )
                self.fail(f"{PROW_JOB} in {PROW_YAML_URL} has no single-quoted skip_if_only_changed{hint}")
            if pattern == PROW_BEFORE:
                self.skipTest("Prow still carries the list from before SMOKE_SKIP_RE widened")
            self.assertEqual(pattern, gate.SMOKE_SKIP_RE.pattern)
        elif PROW_JOB_EXPECTED_MODE == PROW_MODE_ON_DEMAND:
            try:
                on_demand = prow_is_on_demand(text)
            except ValueError:
                self.fail(f"{PROW_JOB} not found in {PROW_YAML_URL}; fix PROW_JOB or _prow_job_properties")
            self.assertTrue(
                on_demand,
                f"{PROW_JOB} in {PROW_YAML_URL} is not configured on-demand "
                f"(expected always_run: false with no skip_if_only_changed, run_if_changed, or YAML merge)",
            )
        else:
            self.fail(f"unsupported PROW_JOB_EXPECTED_MODE: {PROW_JOB_EXPECTED_MODE!r}")

    def test_prows_old_list_skips_nothing_the_gate_does_not(self):
        old = re.compile(PROW_BEFORE)
        files = tracked()
        self.assertEqual([p for p in files if old.search(p) and not gate.SMOKE_SKIP_RE.search(p)], [])


if __name__ == "__main__":
    unittest.main()
