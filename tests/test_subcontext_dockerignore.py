"""Guard the `a2a/` and `k8s-operator/` subcontext `.dockerignore` files.

Both modules carry a `.dockerignore` read by Dockerfiles built with that
directory as context. These tests verify the rules keep every file required by
those builds (module manifests, `LICENSE`, helper scripts, and every
`//go:embed` target in non-test Go files) while excluding tests, fixtures, docs,
build-control files, and non-compiled operator manifests.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from test_images_ship_no_tests_or_lockfiles import _tracked, ignore_rules, ignored

_REPO = Path(__file__).resolve().parents[1]
_DOCKERIGNORE_NAME = ".dockerignore"
_GO_SUFFIX = ".go"
_GO_TEST_SUFFIX = "_test.go"
_GO_EMBED_DIRECTIVE = re.compile(r"^\s*//go:embed[ \t]+(.+)$")
_GO_EMBED_TOKEN = re.compile(r'`([^`]*)`|("(?:\\.|[^"\\])*")|(\S+)')
_EMBED_ALL_PREFIX = "all:"
_EMBED_HIDDEN_PREFIXES = (".", "_")
_SKIP_DIRS = frozenset({".git", "testdata"})
_ALL_GLOB = "*"

_A2A_DIR = "a2a"
_A2A_KEPT = (
    "LICENSE",
    "go.mod",
    "go.sum",
    "cmd/gateway/main.go",
)
_A2A_SKIP_PREFIXES = ("docs",)
_A2A_EXPECTED_EMBEDS = frozenset({
    "cmd/web-console/static/index.html",
})
_A2A_EXCLUDED = (
    "foo_test.go",
    "nested/bar_test.go",
    "testdata/fixture.json",
    "nested/testdata/fixture.json",
    "docs/x",
    "README.md",
    "a/b.md",
    "Dockerfile.gateway",
    ".dockerignore",
    "nested/.dockerignore",
    "cover.out",
    "x.test",
    ".DS_Store",
    "nested/.DS_Store",
)

_OPERATOR_DIR = "k8s-operator"
_OPERATOR_KEPT = (
    "LICENSE",
    "go.mod",
    "go.sum",
    "cmd/main.go",
    "hack/go_fetch_retry.sh",
    "config/admission/unattended_writes_policy.go",
)
# Synthetic paths checked only against `ignored()` (not `is_file()`), so nested
# `!config/admission/` retention is guarded without coupling to an uncompiled file.
_OPERATOR_SYNTHETIC_KEPT = ("config/admission/nested/policy.yaml",)
_OPERATOR_SKIP_PREFIXES = ("testing", "internal/testing", "examples")
_OPERATOR_EXPECTED_EMBEDS = frozenset({
    "config/admission/unattended-writes-policy.yaml",
    "internal/busmigrate/fresh_streams.json",
    "internal/controller/leader_elect.py",
    "internal/cronmigrate/builtin_jobs.json",
})
_OPERATOR_EXCLUDED = (
    ".git/config",
    "cover.out",
    "x.test",
    ".DS_Store",
    "nested/.DS_Store",
    "foo_test.go",
    "nested/bar_test.go",
    "testdata/fixture.json",
    "nested/testdata/fixture.json",
    "testing/helper.go",
    "internal/testing/helper.go",
    "test_root.py",
    "internal/controller/test_leader_elect.py",
    "__pycache__/entry",
    "internal/controller/__pycache__/entry",
    "x.pyc",
    "internal/x.pyc",
    ".pytest_cache/CACHEDIR.TAG",
    "README.md",
    "a/b.md",
    "examples/sample.yaml",
    "Makefile",
    "Dockerfile",
    ".dockerignore",
    "nested/.dockerignore",
    ".gcloudignore",
    "bin/manager",
    "config/top.yaml",
    "config/crd/x.yaml",
    "config/rbac/x.yaml",
    "config/new-dir/x.yaml",
    "config/admission-other/x.yaml",
    "config/admission/x_test.go",
    "config/admission/README.md",
)


def _split_embed_patterns(raw: str) -> list[str]:
    """Split a `//go:embed` argument list into unquoted patterns."""
    patterns: list[str] = []
    for raw_quoted, double_quoted, bare in _GO_EMBED_TOKEN.findall(raw):
        if double_quoted:
            patterns.append(ast.literal_eval(double_quoted))
        else:
            patterns.append(raw_quoted or bare)
    return patterns


def _embedded_files(
    subdir: str,
    context_dir: Path,
    skip_prefixes: tuple[str, ...],
) -> set[str]:
    """Return context-relative POSIX paths matched by `//go:embed` in tracked non-test Go files."""
    prefix = f"{subdir}/"
    tracked = {rel.removeprefix(prefix) for rel in _tracked([subdir]) if rel.startswith(prefix)}
    found: set[str] = set()
    for rel_go in sorted(tracked):
        if not rel_go.endswith(_GO_SUFFIX) or rel_go.endswith(_GO_TEST_SUFFIX):
            continue
        if any(rel_go == sp or rel_go.startswith(f"{sp}/") for sp in skip_prefixes):
            continue
        go_file = context_dir / rel_go
        rel_parts = Path(rel_go).parts
        if any(part in _SKIP_DIRS for part in rel_parts[:-1]):
            continue
        if not go_file.is_file():
            continue
        text = go_file.read_text(encoding="utf-8")
        for line in text.splitlines():
            match = _GO_EMBED_DIRECTIVE.match(line)
            if not match:
                continue
            for token in _split_embed_patterns(match.group(1)):
                include_hidden = token.startswith(_EMBED_ALL_PREFIX)
                pattern = (
                    token.removeprefix(_EMBED_ALL_PREFIX) if include_hidden else token
                )
                matched = False
                for entry in sorted(go_file.parent.glob(pattern)):
                    if entry.is_file():
                        entry_rel = entry.relative_to(context_dir).as_posix()
                        if entry_rel in tracked:
                            found.add(entry_rel)
                            matched = True
                    elif entry.is_dir():
                        for child in sorted(entry.rglob(_ALL_GLOB)):
                            if not child.is_file():
                                continue
                            child_rel = child.relative_to(entry).parts
                            if not include_hidden and any(
                                part.startswith(_EMBED_HIDDEN_PREFIXES)
                                for part in child_rel
                            ):
                                continue
                            child_ctx_rel = child.relative_to(context_dir).as_posix()
                            if child_ctx_rel in tracked:
                                found.add(child_ctx_rel)
                                matched = True
                if not matched:
                    raise AssertionError(
                        f"{go_file.relative_to(_REPO)}: //go:embed {token!r} matched no files"
                    )
    return found


class SubcontextDockerignoreTest(unittest.TestCase):
    def _check_context(
        self,
        subdir: str,
        kept: tuple[str, ...],
        expected_embeds: frozenset[str],
        excluded: tuple[str, ...],
        skip_prefixes: tuple[str, ...],
        synthetic_kept: tuple[str, ...] = (),
    ) -> None:
        context_dir = _REPO / subdir
        rules = ignore_rules((context_dir / _DOCKERIGNORE_NAME).read_text(encoding="utf-8"))

        embeds = _embedded_files(subdir, context_dir, skip_prefixes)
        self.assertTrue(
            expected_embeds <= embeds,
            f"{subdir}: missing expected //go:embed targets: "
            f"{sorted(expected_embeds - embeds)}",
        )

        for rel in (*kept, *sorted(embeds)):
            with self.subTest(subdir=subdir, kept=rel):
                self.assertTrue(
                    (context_dir / rel).is_file(),
                    f"{subdir}/{rel} does not exist on disk",
                )
                self.assertFalse(
                    ignored(rel, rules),
                    f"{subdir}/{_DOCKERIGNORE_NAME} must keep {rel}",
                )

        for rel in synthetic_kept:
            with self.subTest(subdir=subdir, synthetic_kept=rel):
                self.assertFalse(
                    ignored(rel, rules),
                    f"{subdir}/{_DOCKERIGNORE_NAME} must keep {rel}",
                )

        for rel in excluded:
            with self.subTest(subdir=subdir, excluded=rel):
                self.assertTrue(
                    ignored(rel, rules),
                    f"{subdir}/{_DOCKERIGNORE_NAME} must exclude {rel}",
                )

    def test_a2a_dockerignore(self) -> None:
        self._check_context(
            _A2A_DIR,
            _A2A_KEPT,
            _A2A_EXPECTED_EMBEDS,
            _A2A_EXCLUDED,
            _A2A_SKIP_PREFIXES,
        )

    def test_k8s_operator_dockerignore(self) -> None:
        self._check_context(
            _OPERATOR_DIR,
            _OPERATOR_KEPT,
            _OPERATOR_EXPECTED_EMBEDS,
            _OPERATOR_EXCLUDED,
            _OPERATOR_SKIP_PREFIXES,
            synthetic_kept=_OPERATOR_SYNTHETIC_KEPT,
        )


if __name__ == "__main__":
    unittest.main()
