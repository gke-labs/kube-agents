"""Tests for hack/strip_yaml_comments.py.

Run:
  python3 -m unittest discover -s hack -p 'test_strip_yaml_comments.py' -v
"""

from __future__ import annotations

import builtins
import io
import pathlib
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout

import yaml

import strip_yaml_comments as syc

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
ADMISSION_DIR = REPO_ROOT / "k8s-operator" / "config" / "admission"
CHART_TEMPLATES_DIR = REPO_ROOT / "charts" / "kube-agents" / "templates"
MODULE_PATH = pathlib.Path(__file__).resolve().with_name("strip_yaml_comments.py")

# Chart-native admission policies that have no source under k8s-operator/config/admission/.
CHART_NATIVE_POLICIES = frozenset({
    "fleet-audit-admission-policy.yaml",
    "helpers-script-paths-admission-policy.yaml",
})


class StripYamlCommentsTest(unittest.TestCase):
    def _assert_same_yaml(self, source: str, expected_text: str | None = None) -> str:
        stripped = syc.strip_yaml_comments(source)
        self.assertEqual(
            list(yaml.safe_load_all(stripped)),
            list(yaml.safe_load_all(source)),
            f"parsed YAML changed after stripping comments:\n{stripped}",
        )
        if expected_text is not None:
            self.assertEqual(stripped, expected_text)
        return stripped

    def test_strips_full_line_and_inline_comments_while_preserving_formatting(self) -> None:
        source = (
            "# Top-level header\n"
            "# Second line\n"
            "apiVersion: admissionregistration.k8s.io/v1\n"
            "kind: ValidatingAdmissionPolicyBinding # inline comment\n"
            "spec:\n"
            "  # Indented comment\n"
            '  validationActions: ["Deny"]  # preserve flow list formatting\n'
            "---\n"
            "# Second document comment\n"
            "kind: ValidatingAdmissionPolicy\n"
        )
        expected = (
            "apiVersion: admissionregistration.k8s.io/v1\n"
            "kind: ValidatingAdmissionPolicyBinding\n"
            "spec:\n"
            '  validationActions: ["Deny"]\n'
            "---\n"
            "kind: ValidatingAdmissionPolicy\n"
        )
        self._assert_same_yaml(source, expected)

    def test_preserves_hash_inside_single_and_double_quoted_strings(self) -> None:
        source = (
            "singleLineDouble: \"value with # hash\" # real comment\n"
            "singleLineSingle: 'value with # hash' # real comment\n"
            "multiDouble: \"line 1\n"
            "  # literal hash inside double quotes\n"
            '  escaped \\" # still inside"\n'
            'escapedBackslash: "trailing backslash \\\\" # real comment\n'
            "multiSingle: 'line 1\n"
            "  # literal hash inside single quotes\n"
            "  it''s # still inside' # real comment\n"
        )
        expected = (
            "singleLineDouble: \"value with # hash\"\n"
            "singleLineSingle: 'value with # hash'\n"
            "multiDouble: \"line 1\n"
            "  # literal hash inside double quotes\n"
            '  escaped \\" # still inside"\n'
            'escapedBackslash: "trailing backslash \\\\"\n'
            "multiSingle: 'line 1\n"
            "  # literal hash inside single quotes\n"
            "  it''s # still inside'\n"
        )
        self._assert_same_yaml(source, expected)

    def test_preserves_hash_inside_block_scalars_and_strips_header_comment(self) -> None:
        source = (
            "validations:\n"
            "  # CEL expression with folded block scalar and header comment\n"
            "  - expression: >- # header comment\n"
            "      # first line starting with hash inside block scalar\n"
            "      !object.metadata.name.startsWith('#tmp') &&\n"
            '      object.metadata.annotations[\'k\'] != "#v"\n'
            "    # comment immediately after block scalar\n"
            '    message: "cannot start with \'#tmp\'"\n'
            "  - literal: |2 # explicit indent header comment\n"
            "      # inside explicit indent block\n"
            "      line 2\n"
            "  # comment after literal\n"
            "  - keepBefore: |+\n"
            "      kept\n"
            "\n"
            "    # trailing comment after kept blank\n"
            "\n"
            "  - keepAfter: |+\n"
            "      one-newline\n"
            "    # comment stops keep before the blank line below\n"
            "\n"
            "  - emptyBlock: |\n"
            "    # comment ends empty block\n"
            "    other: 1\n"
        )
        stripped = self._assert_same_yaml(source)
        self.assertIn("      # first line starting with hash inside block scalar\n", stripped)
        self.assertIn("      # inside explicit indent block\n", stripped)
        self.assertNotIn("header comment", stripped)
        self.assertNotIn("comment immediately after", stripped)
        self.assertNotIn("comment stops keep", stripped)

    def test_preserves_hash_and_apostrophe_in_plain_scalars(self) -> None:
        source = (
            "url: https://example.com/path#fragment\n"
            "tag: foo#bar # trailing comment\n"
            "note: the operator's ServiceAccount # apostrophe in plain scalar\n"
        )
        expected = (
            "url: https://example.com/path#fragment\n"
            "tag: foo#bar\n"
            "note: the operator's ServiceAccount\n"
        )
        self._assert_same_yaml(source, expected)

    def test_strips_comments_inside_flow_collections_preserving_quoted_hashes(self) -> None:
        source = (
            "items: [\n"
            '  "a#b", # comment 1\n'
            "  # comment 2\n"
            "  'c#d'\n"
            "]\n"
            "mapping: {\n"
            "  # map comment\n"
            "  a: 'x # y', # inline\n"
            '  b: "p # q" # inline 2\n'
            "}\n"
        )
        expected = (
            "items: [\n"
            '  "a#b",\n'
            "  'c#d'\n"
            "]\n"
            "mapping: {\n"
            "  a: 'x # y',\n"
            '  b: "p # q"\n'
            "}\n"
        )
        self._assert_same_yaml(source, expected)

    def test_handles_empty_comment_only_crlf_anchors_and_eof_without_newline(self) -> None:
        self.assertEqual(syc.strip_yaml_comments(""), "")
        self.assertEqual(syc.strip_yaml_comments("# only a comment\n# two\n"), "")
        self.assertEqual(syc.strip_yaml_comments("# no newline"), "")
        self._assert_same_yaml("a: 1 # eof without newline", "a: 1")
        self._assert_same_yaml(
            "# crlf\r\na: 1 # inline\r\nb: |-\r\n  # keep\r\n  hi\r\n",
            "a: 1\r\nb: |-\r\n  # keep\r\n  hi\r\n",
        )
        self._assert_same_yaml(
            "a: &ref !!str >- # hdr\n  # inside\n  val\nb: *ref # alias\n... # end\n# eof\n",
            "a: &ref !!str >-\n  # inside\n  val\nb: *ref\n...\n",
        )

    def test_invalid_yaml_raises_yaml_error(self) -> None:
        with self.assertRaises(yaml.YAMLError):
            syc.strip_yaml_comments('key: "unterminated string\n')

    def test_all_admission_policy_sources_strip_cleanly_without_changing_parsed_yaml(self) -> None:
        sources = sorted(ADMISSION_DIR.rglob("*.yaml"))
        self.assertGreaterEqual(len(sources), 12)
        for path in sources:
            with self.subTest(policy=str(path.relative_to(REPO_ROOT))):
                original = path.read_text(encoding="utf-8")
                stripped = self._assert_same_yaml(original)
                self.assertLess(len(stripped), len(original))
                comment_lines = [line for line in stripped.splitlines() if line.lstrip().startswith("#")]
                self.assertEqual(comment_lines, [])

    def test_synced_chart_admission_policies_contain_only_generated_header_comment(self) -> None:
        templates = sorted(
            p for p in CHART_TEMPLATES_DIR.glob("*-admission-policy.yaml")
            if p.name not in CHART_NATIVE_POLICIES
        )
        self.assertGreaterEqual(len(templates), 12)
        for path in templates:
            with self.subTest(template=path.name):
                comment_lines = [
                    line for line in path.read_text(encoding="utf-8").splitlines()
                    if line.lstrip().startswith("#")
                ]
                self.assertEqual(len(comment_lines), 1, f"unexpected comment lines in {path.name}: {comment_lines}")
                self.assertTrue(
                    comment_lines[0].startswith("# GENERATED from k8s-operator/config/admission/"),
                    f"unexpected header in {path.name}: {comment_lines[0]}",
                )

    def test_cli_reads_file_and_stdin_and_reports_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = pathlib.Path(tmp) / "policy.yaml"
            sample.write_text("# drop me\nkind: Test\n", encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = syc.main([str(sample)])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(out.getvalue(), "kind: Test\n")

            out, err = io.StringIO(), io.StringIO()
            with unittest.mock.patch.object(syc.sys, "stdin", io.StringIO("# drop\nx: '#keep'\n")):
                with redirect_stdout(out), redirect_stderr(err):
                    rc = syc.main([])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(out.getvalue(), "x: '#keep'\n")

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = syc.main([str(pathlib.Path(tmp) / "missing.yaml")])
            self.assertEqual(rc, syc._EXIT_ERROR)
            self.assertIn("strip_yaml_comments:", err.getvalue())

            bad = pathlib.Path(tmp) / "bad.yaml"
            bad.write_text('key: "unterminated\n', encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = syc.main([str(bad)])
            self.assertEqual(rc, syc._EXIT_ERROR)
            self.assertIn("strip_yaml_comments:", err.getvalue())

    def test_missing_pyyaml_exits_with_cannot_run_code(self) -> None:
        real_import = builtins.__import__

        def refuse_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("no module named yaml")
            return real_import(name, *args, **kwargs)

        err = io.StringIO()
        with unittest.mock.patch.object(builtins, "__import__", refuse_yaml):
            with self.assertRaises(SystemExit) as caught:
                with redirect_stderr(err):
                    exec(  # noqa: S102 - exercises the module's import guard directly
                        compile(MODULE_PATH.read_text(encoding="utf-8"), str(MODULE_PATH), "exec"),
                        {"__name__": "strip_yaml_comments_without_yaml"},
                    )
        self.assertEqual(caught.exception.code, syc._EXIT_CANNOT_RUN)
        self.assertIn("PyYAML", err.getvalue())


if __name__ == "__main__":
    unittest.main()
