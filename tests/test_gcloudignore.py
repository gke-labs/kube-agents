"""Guard root `.gcloudignore` semantics, credential exclusion, and parity.

`.gcloudignore` is parsed by Google Cloud SDK's `gcloudignore` matcher rather
than `git` or Docker. Two quirks of that matcher (Cloud SDK 596.0.1,
`googlecloudsdk/command_lib/util/gcloudignore.py` and `glob.py`) matter for
this repository:

1. Matching walks path segments right-to-left and does not anchor a pattern
   containing a non-trailing `/` (such as `bench/*`) unless it starts with `/`
   (or contains `**`). Unanchored rules would silently drop nested paths such
   as `agents/platform/scripts/`, `hack/licenses/envoy/third_party/`, or
   `.replay-proxy-base/bench/kube_agents_bench/shell_words.py`.
2. Once a directory prefix is ignored (for example `/bench/`), none of its
   descendants can be re-included with `!`. Selective keeps must ignore
   children (`/*`) and un-ignore each parent directory along the way.

This test implements that matcher with the Python standard library alone (never
invoking `gcloud`, which the test sweep replaces with a failing stand-in) and
holds:

- `gha-creds-*.json` stays excluded (protecting `docker-publish-gcp.yml`);
- every tracked file has the same keep/ignore decision under `.gcloudignore`
  and `.dockerignore`, alongside key synthetic untracked paths;
- every tracked file under `agents/*/persona/` stays included so Cloud Build
  cannot drop a file hashed in `skills_manifest.sha256`;
- the `bench/` and `scripts/` carve-outs and every non-wildcard `.evals/list`
  prebuild input stay included (with no wildcard entry targeting an excluded
  root tree or ignored prefix), every rule in the root-exclusion section is
  root-anchored, and every concrete `!` rule stays un-ignored.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import posixpath
import re
import subprocess
import sys
import typing
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

import test_images_ship_no_tests_or_lockfiles as dockerignore_guard  # noqa: E402

_REPO_ROOT = _TESTS_DIR.parent
_DOCKERIGNORE = _REPO_ROOT / ".dockerignore"
_GCLOUDIGNORE = _REPO_ROOT / ".gcloudignore"
_EVALS_LIST = _REPO_ROOT / ".evals" / "list"
_DOCKER_PUBLISH_GCP = _REPO_ROOT / ".github" / "workflows" / "docker-publish-gcp.yml"

_UTF8 = "utf-8"
_COMMENT_PREFIX = "#"
_INCLUDE_DIRECTIVE = "!include:"
_NEGATION_PREFIX = "!"
_SLASH = "/"
_BACKSLASH = "\\"
_SPACE = " "
_WILDCARD = "*"
_GLOBSTAR = "**"
_GLOB_MAGIC_CHARS = frozenset("*?[")
_ODD_TRAILING_BACKSLASHES_RE = re.compile(r"(?<!\\)\\(\\\\)*\Z")
_ESCAPED_CHAR_RE = re.compile(r"\\([^\\])")

# Credentials file pattern written by google-github-actions/auth.
_AUTH_CREDENTIALS_FILE_PATTERN = "gha-creds-*.json"
_AUTH_ACTION_PREFIX = "google-github-actions/auth@"
_STALE_SHARED_ENV_LINE = "!agents/shared/defaults/.env"

# Section header introducing the root-anchored repository-tree exclusions.
_ROOT_EXCLUSION_HEADER = "# Repository trees no root-context Cloud Build config reads."

# Single files retained from otherwise-excluded top-level trees.
_CARVE_OUT_FILES = (
    "bench/kube_agents_bench/shell_words.py",
    "scripts/generate_sop_geography.py",
)

# Non-root persona sub-contexts uploaded for deploy/docker/cloudbuild-ci.yaml.
_PERSONA_PATH_RE = re.compile(r"^agents/[^/]+/persona/")
_SKILLS_MANIFEST_NAME = "skills_manifest.sha256"

# Keys inside `.evals/list`'s `manifest` literal holding prebuild input paths.
_EVALS_MANIFEST_VAR = "manifest"
_EVALS_PREBUILDS_KEY = "prebuilds"
_EVALS_IMAGES_KEY = "kube-agents-images"
_EVALS_PATHS_KEY = "paths"

# Synthetic untracked (and representative) paths where .dockerignore and
# .gcloudignore must both agree and produce the expected `ignored` verdict.
_SYNTHETIC_PARITY_CASES: tuple[tuple[str, bool], ...] = (
    ("gha-creds-foo.json", True),
    (".coverage-data/x", True),
    ("coverage.xml", True),
    ("coverage-go.xml", True),
    ("k8s-operator/bin/manager", True),
    ("hack/gosec/bin/gosec", True),
    ("agents/test_top.py", True),
    ("agents/platform/scripts/test_x.py", True),
    ("agents/platform/skills/x/scripts/conftest.py", True),
    ("agents/platform/skills/x/tests/data.json", True),
    ("agents/chat/plugins/x/__tests__/x.test.ts", True),
    ("agents/platform/skills/x/scripts/testdata/a.json", True),
    ("agents/platform/scripts/x.py.fixture", True),
    ("agents/platform/scripts/chat_cases.py", True),
    ("agents/platform/scripts/credential_proxy_test_support.py", True),
    ("agents/platform/scripts/no_live_google_auth.py", True),
    ("agents/platform/scripts/no_live_kubectl.py", True),
    (".replay-proxy-base/agents/platform/scripts/chat_cases.py", False),
    (".replay-proxy-base/bench/kube_agents_bench/shell_words.py", False),
    ("agents/platform/docs/x.md", False),
    ("hack/licenses/envoy/third_party/x", False),
    ("agents/platform/scripts/x.py", False),
    ("bench/kube_agents_bench/shell_words.py", False),
    ("bench/kube_agents_bench/other.py", True),
    ("bench/other.py", True),
    ("bench/.gitignore", True),
    ("scripts/generate_sop_geography.py", False),
    ("scripts/other.py", True),
    ("scripts/installer/.gitignore", True),
    ("agents/platform/skills/fleet-audit/scripts/fixtures/dr_region_capacity_gap.json", False),
    ("mocks/fleet/main.go", False),
    ("mocks/llm/server.py", False),
    ("agentplugins/pubsub-platform/Dockerfile", False),
    (".dockerignore", False),
)

_IGNORED_WALK_DIRS = frozenset({
    ".claude", ".coverage-data", ".git", ".pytest_cache",
    ".terraform", ".venv", "__pycache__", "node_modules", "venv",
})


class GcloudRule(typing.NamedTuple):
    """One parsed pattern line from a `.gcloudignore` file."""

    parts: tuple[str, ...]
    negated: bool
    must_be_dir: bool


def _strip_unescaped_trailing_spaces(line: str) -> str:
    tokens: list[str] = []
    index = 0
    while index < len(line):
        char = line[index]
        if char == _BACKSLASH and index + 1 < len(line):
            tokens.append(char + line[index + 1])
            index += 2
        else:
            tokens.append(char)
            index += 1
    while tokens and tokens[-1] == _SPACE:
        tokens.pop()
    return "".join(tokens)


def _unescape(line: str) -> str:
    return _ESCAPED_CHAR_RE.sub(r"\1", line).replace(_BACKSLASH * 2, _BACKSLASH)


def parse_gcloudignore(text: str) -> tuple[GcloudRule, ...]:
    """Parse `.gcloudignore` text into rules matching Cloud SDK's FileChooser."""
    rules: list[GcloudRule] = []
    for raw in text.splitlines():
        if raw.startswith(_COMMENT_PREFIX):
            if raw[1:].lstrip().startswith(_INCLUDE_DIRECTIVE):
                raise ValueError(f"unsupported {_INCLUDE_DIRECTIVE!r} directive: {raw!r}")
            continue
        negated = raw.startswith(_NEGATION_PREFIX)
        line = raw[1:] if negated else raw
        must_be_dir = line.endswith(_SLASH)
        if must_be_dir:
            line = line[:-1]
        line = _strip_unescaped_trailing_spaces(line).replace(_BACKSLASH + _SPACE, _SPACE)
        if _ODD_TRAILING_BACKSLASHES_RE.search(line):
            continue
        line = _unescape(line)
        if not line:
            continue
        rules.append(GcloudRule(tuple(line.split(_SLASH)), negated, must_be_dir))
    return tuple(rules)


def _path_prefixes(path: str) -> list[str]:
    """Return `['', 'a', 'a/b']` for `'a/b'`, matching `glob.GetPathPrefixes`."""
    prefixes = [path]
    remainder = "x"
    while path and remainder:
        path, remainder = posixpath.split(path)
        prefixes.insert(0, path)
    return prefixes


def _matches_parts(pattern_parts: tuple[str, ...], path: str | None) -> bool:
    """Right-to-left match equivalent to Cloud SDK's `glob.Glob._MatchesHelper`."""
    if not pattern_parts:
        return True
    if path is None:
        return False
    pattern_part = pattern_parts[-1]
    remaining_pattern = pattern_parts[:-1]
    if path:
        path = posixpath.normpath(path)
    remaining_path: str | None
    remaining_path, path_part = posixpath.split(path)
    if not path_part:
        remaining_path = None
    if pattern_part == _GLOBSTAR:
        if not (remaining_pattern and remaining_pattern[0] == ""):
            remaining_pattern = ("",) + remaining_pattern
        return any(_matches_parts(remaining_pattern, prefix) for prefix in _path_prefixes(path))
    if pattern_part == _WILDCARD and not remaining_pattern:
        if remaining_path and len(remaining_path) > 1:
            return False
    if not fnmatch.fnmatchcase(path_part, pattern_part):
        return False
    return _matches_parts(remaining_pattern, remaining_path)


def _prefix_is_ignored(prefix: str, is_dir: bool, rules: tuple[GcloudRule, ...]) -> bool:
    ignored: bool | None = None
    for rule in rules:
        if rule.must_be_dir and not is_dir:
            continue
        if _matches_parts(rule.parts, prefix):
            ignored = not rule.negated
    return ignored is True


def gcloud_ignored(
    path: str,
    rules: tuple[GcloudRule, ...],
    *,
    is_dir: bool = False,
    cache: dict[tuple[str, bool], bool] | None = None,
) -> bool:
    """Return whether Cloud SDK's `FileChooser` excludes `path` from upload."""
    for prefix in _path_prefixes(path)[1:]:
        is_prefix_dir = prefix != path or is_dir
        key = (prefix, is_prefix_dir)
        if cache is not None and key in cache:
            skipped = cache[key]
        else:
            skipped = _prefix_is_ignored(prefix, is_prefix_dir, rules)
            if cache is not None:
                cache[key] = skipped
        if skipped:
            return True
    return False


def _tracked_files() -> list[str]:
    try:
        listed = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "ls-files"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        listed = []
    if listed:
        return listed
    files: list[str] = []
    for root, dirs, names in os.walk(_REPO_ROOT):
        dirs[:] = [name for name in dirs if name not in _IGNORED_WALK_DIRS]
        root_path = Path(root)
        for name in names:
            path = root_path / name
            if path.is_file():
                files.append(path.relative_to(_REPO_ROOT).as_posix())
    return sorted(files)


def _dict_lookup(node: ast.AST, key: str) -> ast.AST:
    if not isinstance(node, ast.Dict):
        raise AssertionError(f"expected dict literal when looking up {key!r}")
    for k_node, v_node in zip(node.keys, node.values):
        if isinstance(k_node, ast.Constant) and k_node.value == key:
            return v_node
    raise AssertionError(f"key {key!r} not found in dict literal")


def _evals_prebuild_paths() -> list[str]:
    tree = ast.parse(_EVALS_LIST.read_text(encoding=_UTF8), filename=str(_EVALS_LIST))
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == _EVALS_MANIFEST_VAR
        ):
            prebuilds = _dict_lookup(stmt.value, _EVALS_PREBUILDS_KEY)
            images = _dict_lookup(prebuilds, _EVALS_IMAGES_KEY)
            paths_node = _dict_lookup(images, _EVALS_PATHS_KEY)
            paths = ast.literal_eval(paths_node)
            if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                raise AssertionError("prebuild paths in .evals/list must be a list of strings")
            return paths
    raise AssertionError(f"{_EVALS_LIST} no longer assigns {_EVALS_MANIFEST_VAR!r}")


def _root_exclusion_lines(text: str) -> list[str]:
    lines = text.splitlines()
    start = next(
        (idx for idx, line in enumerate(lines) if line.startswith(_ROOT_EXCLUSION_HEADER)),
        None,
    )
    if start is None:
        raise AssertionError(f"{_GCLOUDIGNORE} missing section header {_ROOT_EXCLUSION_HEADER!r}")
    section: list[str] = []
    after_blank = False
    for line in lines[start + 1 :]:
        if not line.strip():
            after_blank = True
            continue
        if line.startswith(_COMMENT_PREFIX):
            if after_blank:
                break
            continue
        after_blank = False
        section.append(line)
    return section


def _has_glob_magic(pattern: str) -> bool:
    return any(char in _GLOB_MAGIC_CHARS for char in pattern)


def _literal_glob_prefix(pattern: str) -> str:
    prefix_parts: list[str] = []
    for part in pattern.split(_SLASH):
        if _has_glob_magic(part):
            break
        prefix_parts.append(part)
    return _SLASH.join(prefix_parts).lstrip(_SLASH)


class GcloudignoreMatcherTest(unittest.TestCase):
    """Verify the local matcher reproduces Cloud SDK's quirks."""

    def test_unanchored_slash_matches_nested_while_leading_slash_anchors(self) -> None:
        unanchored = parse_gcloudignore("bench/*\nscripts/\nthird_party/\n")
        self.assertTrue(gcloud_ignored(".replay-proxy-base/bench/kube_agents_bench/shell_words.py", unanchored))
        self.assertTrue(gcloud_ignored("agents/platform/scripts/x.py", unanchored))
        self.assertTrue(gcloud_ignored("hack/licenses/envoy/third_party/x", unanchored))

        anchored = parse_gcloudignore("/bench/*\n/scripts/\n/third_party/\n")
        self.assertFalse(gcloud_ignored(".replay-proxy-base/bench/kube_agents_bench/shell_words.py", anchored))
        self.assertFalse(gcloud_ignored("agents/platform/scripts/x.py", anchored))
        self.assertFalse(gcloud_ignored("hack/licenses/envoy/third_party/x", anchored))
        self.assertTrue(gcloud_ignored("bench/x", anchored))
        self.assertTrue(gcloud_ignored("scripts/x.py", anchored))
        self.assertTrue(gcloud_ignored("third_party/x", anchored))

    def test_ignored_directory_blocks_descendant_negation_unlike_star_carve_out(self) -> None:
        blocked = parse_gcloudignore("/bench/\n!/bench/kube_agents_bench/shell_words.py\n")
        self.assertTrue(gcloud_ignored("bench/kube_agents_bench/shell_words.py", blocked))

        carved = parse_gcloudignore(
            "/bench/*\n"
            "!/bench/kube_agents_bench/\n"
            "/bench/kube_agents_bench/*\n"
            "!/bench/kube_agents_bench/shell_words.py\n"
        )
        self.assertFalse(gcloud_ignored("bench/kube_agents_bench/shell_words.py", carved))
        self.assertTrue(gcloud_ignored("bench/kube_agents_bench/other.py", carved))
        self.assertTrue(gcloud_ignored("bench/.gitignore", carved))

    def test_globstar_matches_zero_or_more_segments_and_stays_root_anchored(self) -> None:
        rules = parse_gcloudignore("/agents/**/test_*.py\n")
        self.assertTrue(gcloud_ignored("agents/test_a.py", rules))
        self.assertTrue(gcloud_ignored("agents/a/b/test_a.py", rules))
        self.assertFalse(gcloud_ignored(".replay-proxy-base/agents/test_a.py", rules))

    def test_include_directive_is_rejected(self) -> None:
        for line in ("#!include:.gitignore", "#   !include: other"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_gcloudignore(line)
        self.assertEqual((), parse_gcloudignore("# plain comment\n#!not-an-include\n"))

    def test_escaped_spaces_match_cloud_sdk(self) -> None:
        rules = parse_gcloudignore("foo\\ a\nbar\\\\ a\nbaz\\   \n")
        self.assertTrue(gcloud_ignored("foo a", rules))
        self.assertFalse(gcloud_ignored("foo\\ a", rules))
        self.assertTrue(gcloud_ignored("bar a", rules))
        self.assertFalse(gcloud_ignored("bar\\ a", rules))
        self.assertTrue(gcloud_ignored("baz ", rules))
        self.assertFalse(gcloud_ignored("baz", rules))


class GcloudignoreContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.docker_text = _DOCKERIGNORE.read_text(encoding=_UTF8)
        cls.gcloud_text = _GCLOUDIGNORE.read_text(encoding=_UTF8)
        cls.docker_rules = dockerignore_guard.ignore_rules(cls.docker_text)
        cls.gcloud_rules = parse_gcloudignore(cls.gcloud_text)
        cls.tracked = _tracked_files()
        cls.gcloud_cache: dict[tuple[str, bool], bool] = {}

    def test_google_credentials_file_is_excluded(self) -> None:
        self.assertIn(_AUTH_ACTION_PREFIX, _DOCKER_PUBLISH_GCP.read_text(encoding=_UTF8))
        self.assertIn(_AUTH_CREDENTIALS_FILE_PATTERN, self.gcloud_text.splitlines())
        self.assertTrue(gcloud_ignored("gha-creds-foo.json", self.gcloud_rules))
        self.assertTrue(gcloud_ignored("nested/gha-creds-foo.json", self.gcloud_rules))
        dropped = self.gcloud_text.replace(f"{_AUTH_CREDENTIALS_FILE_PATTERN}\n", "", 1)
        self.assertNotEqual(dropped, self.gcloud_text)
        self.assertFalse(gcloud_ignored("gha-creds-foo.json", parse_gcloudignore(dropped)))

    def test_stale_shared_env_negation_is_absent(self) -> None:
        self.assertNotIn(_STALE_SHARED_ENV_LINE, self.docker_text.splitlines())
        self.assertNotIn(_STALE_SHARED_ENV_LINE, self.gcloud_text.splitlines())

    def test_tracked_files_match_dockerignore(self) -> None:
        self.assertGreater(len(self.tracked), 1000)
        diffs: list[str] = []
        for path in self.tracked:
            in_docker = not dockerignore_guard.ignored(path, self.docker_rules)
            in_gcloud = not gcloud_ignored(path, self.gcloud_rules, cache=self.gcloud_cache)
            if in_docker != in_gcloud:
                diffs.append(f"{path}: docker_kept={in_docker}, gcloud_kept={in_gcloud}")
        self.assertEqual([], diffs[:20], f"{len(diffs)} tracked parity mismatch(es)")

    def test_synthetic_paths_match_dockerignore_and_expectations(self) -> None:
        for path, want_ignored in _SYNTHETIC_PARITY_CASES:
            with self.subTest(path=path):
                got_docker = dockerignore_guard.ignored(path, self.docker_rules)
                got_gcloud = gcloud_ignored(path, self.gcloud_rules)
                self.assertEqual(want_ignored, got_docker, f".dockerignore: {path}")
                self.assertEqual(want_ignored, got_gcloud, f".gcloudignore: {path}")

    def test_every_tracked_persona_file_is_kept(self) -> None:
        persona_files = [path for path in self.tracked if _PERSONA_PATH_RE.match(path)]
        self.assertTrue(persona_files, "no tracked files found under agents/*/persona/")
        manifests = [path for path in persona_files if posixpath.basename(path) == _SKILLS_MANIFEST_NAME]
        self.assertTrue(manifests, f"no {_SKILLS_MANIFEST_NAME} found under agents/*/persona/")
        dropped = [
            path
            for path in persona_files
            if gcloud_ignored(path, self.gcloud_rules, cache=self.gcloud_cache)
        ]
        self.assertEqual([], dropped)

    def test_carve_outs_are_kept_and_root_exclusions_are_anchored(self) -> None:
        for path in _CARVE_OUT_FILES:
            with self.subTest(path=path):
                self.assertTrue((_REPO_ROOT / path).is_file(), path)
                self.assertFalse(gcloud_ignored(path, self.gcloud_rules, cache=self.gcloud_cache))
                self.assertFalse(dockerignore_guard.ignored(path, self.docker_rules))

        section = _root_exclusion_lines(self.gcloud_text)
        self.assertTrue(section)
        seen: list[str] = []
        for line in section:
            negated = line.startswith(_NEGATION_PREFIX)
            body = line[1:] if negated else line
            self.assertTrue(
                body.startswith(_SLASH),
                f"{line!r} in .gcloudignore root-exclusion section must start with {_SLASH!r}",
            )
            if negated:
                parts = body.strip(_SLASH).split(_SLASH)
                for depth in range(1, len(parts)):
                    ancestor = _SLASH + _SLASH.join(parts[:depth])
                    for blocked in (ancestor, ancestor + _SLASH):
                        self.assertNotIn(
                            blocked,
                            seen,
                            f"{blocked!r} precedes {line!r}; use {ancestor + '/*'!r} so gcloud descends",
                        )
            seen.append(line)

        for rule in self.gcloud_rules:
            if not rule.negated:
                continue
            body = _SLASH.join(rule.parts)
            target = body.lstrip(_SLASH)
            if not target or _has_glob_magic(target):
                continue
            rendered = _NEGATION_PREFIX + body + (_SLASH if rule.must_be_dir else "")
            self.assertFalse(
                gcloud_ignored(target, self.gcloud_rules, is_dir=rule.must_be_dir, cache=self.gcloud_cache),
                f"{rendered!r} stays ignored by an ancestor or later rule",
            )

    def test_evals_list_prebuild_paths_stay_kept(self) -> None:
        paths = _evals_prebuild_paths()
        self.assertTrue(paths, ".evals/list lists no prebuild paths")
        excluded_roots = {
            line.lstrip(_SLASH).split(_SLASH, 1)[0]
            for line in _root_exclusion_lines(self.gcloud_text)
            if not line.startswith(_NEGATION_PREFIX)
        }
        literal_count = 0
        for entry in paths:
            with self.subTest(entry=entry):
                if _has_glob_magic(entry):
                    prefix = _literal_glob_prefix(entry)
                    self.assertTrue(prefix, f"wildcard {entry!r} has no literal prefix")
                    root = prefix.split(_SLASH, 1)[0]
                    self.assertNotIn(
                        root, excluded_roots, f"wildcard {entry!r} targets excluded root tree {root!r}",
                    )
                    self.assertFalse(
                        gcloud_ignored(prefix, self.gcloud_rules, is_dir=True, cache=self.gcloud_cache),
                        f".gcloudignore excludes wildcard prefix {prefix!r}",
                    )
                    self.assertFalse(
                        dockerignore_guard.ignored(prefix, self.docker_rules),
                        f".dockerignore excludes wildcard prefix {prefix!r}",
                    )
                else:
                    literal_count += 1
                    self.assertTrue((_REPO_ROOT / entry).is_file(), entry)
                    self.assertFalse(gcloud_ignored(entry, self.gcloud_rules, cache=self.gcloud_cache))
                    self.assertFalse(dockerignore_guard.ignored(entry, self.docker_rules))
        self.assertGreater(literal_count, 0, ".evals/list lists no literal prebuild paths")


if __name__ == "__main__":
    unittest.main()
