"""Unit tests for apply_api_error_header_ctrl.py and its verifier.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches

The applier's contract against a miniature soft-partial tail of the
chat-completions handler, and the verifier's statement check against the same
stub patched and unpatched. The verifier's handler check needs Hermes and aiohttp,
so it runs in the image build only.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import verify_api_error_header_ctrl as verify
from apply_api_error_header_ctrl import ERROR_HEADER_ANCHOR, MARKER, ROUTES_RELATIVE, apply

# The shape of the soft-partial tail of the non-streaming handler at v2026.9.14.
ROUTES_STUB = '''import re


class Routes:
    async def handle(self, err_msg, response_headers):
        if err_msg:
            if True:
                response_headers["X-Hermes-Error"] = _redact_api_error_text(err_msg, limit=200)
        return response_headers
'''


def stage(source=ROUTES_STUB):
    root = Path(tempfile.mkdtemp())
    path = root / ROUTES_RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    return root


def run_verifier(root):
    with mock.patch.object(verify, "HERMES", root), mock.patch.object(verify, "FAILURES", []):
        rc = verify.main(handler=False)
        return rc, list(verify.FAILURES)


class ApplyTest(unittest.TestCase):
    def test_the_stub_carries_the_anchor_once(self):
        self.assertEqual(ROUTES_STUB.count(ERROR_HEADER_ANCHOR), 1)

    def test_apply_marks_the_header_write(self):
        root = stage()
        apply(root)
        patched = (root / ROUTES_RELATIVE).read_text()
        self.assertIn(MARKER, patched)
        self.assertNotIn(ERROR_HEADER_ANCHOR, patched)

    def test_a_second_apply_refuses(self):
        root = stage()
        apply(root)
        with self.assertRaises(SystemExit):
            apply(root)

    def test_a_missing_anchor_fails_the_build(self):
        root = stage(ROUTES_STUB.replace("limit=200", "limit=300"))
        with self.assertRaises(SystemExit):
            apply(root)


class VerifyTest(unittest.TestCase):
    def test_the_patched_tree_passes(self):
        root = stage()
        apply(root)
        rc, failures = run_verifier(root)
        self.assertEqual((rc, failures), (0, []))

    def test_the_unpatched_tree_fails(self):
        rc, failures = run_verifier(stage())
        self.assertEqual(rc, 1)
        self.assertTrue(any("marker" in f for f in failures), failures)

    def test_a_marker_without_the_fold_fails(self):
        # The marker alone proves nothing: the statement must fold the text.
        source = ROUTES_STUB.replace("limit=200)\n", f"limit=200)  # {MARKER}\n")
        rc, failures = run_verifier(stage(source))
        self.assertEqual(rc, 1)
        self.assertTrue(any("control character" in f for f in failures), failures)

    def test_a_fold_of_line_breaks_only_fails(self):
        # aiohttp refuses ESC and DEL too, so a fold of CR/LF/NUL alone is not enough.
        root = stage()
        apply(root)
        path = root / ROUTES_RELATIVE
        source = path.read_text()
        weakened = source.replace('r"[\\x00-\\x1f\\x7f]+"', 'r"[\\n\\r\\x00]+"')
        self.assertNotEqual(weakened, source, "the replace no longer matches the applier's regex")
        path.write_text(weakened)
        rc, failures = run_verifier(root)
        self.assertEqual(rc, 1)
        self.assertTrue(any("control character" in f for f in failures), failures)

    def test_a_fold_without_the_trim_fails(self):
        root = stage()
        apply(root)
        path = root / ROUTES_RELATIVE
        source = path.read_text()
        weakened = source.replace("limit=200)).strip()", "limit=200))")
        self.assertNotEqual(weakened, source, "the replace no longer matches the applier's output")
        path.write_text(weakened)
        rc, failures = run_verifier(root)
        self.assertEqual(rc, 1)
        self.assertTrue(any("did not trim" in f for f in failures), failures)

    def test_a_fold_that_drops_the_text_fails(self):
        root = stage()
        apply(root)
        path = root / ROUTES_RELATIVE
        source = path.read_text()
        weakened = source.replace('r"[\\x00-\\x1f\\x7f]+", " "', 'r"[\\s\\S]+", " "')
        self.assertNotEqual(weakened, source, "the replace no longer matches the applier's regex")
        path.write_text(weakened)
        rc, failures = run_verifier(root)
        self.assertEqual(rc, 1)
        self.assertTrue(any("lost the error text" in f for f in failures), failures)


if __name__ == "__main__":
    unittest.main()
