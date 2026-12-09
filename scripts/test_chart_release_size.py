"""Unit tests for chart_release_size.py's encoding, which needs no helm."""

import base64
import gzip
import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chart_release_size as crs  # noqa: E402


def decode(record: bytes) -> dict:
    return json.loads(gzip.decompress(base64.b64decode(record)))


class EncodingTest(unittest.TestCase):
    def test_json_is_compact_and_escaped_as_go_writes_it(self) -> None:
        # Go's encoding/json escapes <, > and & (and U+2028/U+2029) inside
        # strings; a manifest full of them stores a little larger.
        self.assertEqual(crs.go_json({"a": "<b> & c "}),
                         b'{"a":"\\u003cb\\u003e \\u0026 c\\u2028"}')

    def test_set_values_nest_and_booleans_parse(self) -> None:
        self.assertEqual(crs.nested({"a.b.c": "x", "a.d": "true", "e": "false"}),
                         {"a": {"b": {"c": "x"}, "d": True}, "e": False})

    def test_the_chart_splits_as_helms_loader_splits_it(self) -> None:
        files = {
            "Chart.yaml": b"name: x\n", "values.yaml": b"a: 1\n", "values.schema.json": b"{}",
            "templates/a.yaml": b"kind: A\n", "crds/c.yaml": b"kind: CRD\n", ".helmignore": b"README.md\n",
        }
        release = decode(crs.release_record(files, {"a": 1}, {"name": "x"}, "kind: A\n", {"k": "v"}))
        chart = release["chart"]
        self.assertEqual([t["name"] for t in chart["templates"]], ["templates/a.yaml"])
        # Everything that isn't the metadata, the values, the schema or a
        # template is one of the chart's files: CRDs included, which is most
        # of the record.
        self.assertEqual(sorted(f["name"] for f in chart["files"]), [".helmignore", "crds/c.yaml"])
        self.assertEqual(base64.b64decode(chart["files"][1]["data"]), b"kind: CRD\n")
        self.assertEqual(base64.b64decode(chart["schema"]), b"{}")
        self.assertEqual((chart["values"], chart["metadata"]), ({"a": 1}, {"name": "x"}))
        self.assertEqual((release["manifest"], release["config"]), ("kind: A\n", {"k": "v"}))

    def test_a_bigger_template_is_a_bigger_record(self) -> None:
        base = {"Chart.yaml": b"name: x\n", "templates/a.yaml": b"kind: A\n"}
        small = crs.release_record(base, {}, {}, "", {})
        # Incompressible bytes: a repeated pattern would gzip to almost
        # nothing, which is the point of measuring the stored size.
        noise = random.Random(8800).randbytes(16 * 1024)
        big = crs.release_record({**base, "templates/b.yaml": noise}, {}, {}, "", {})
        self.assertGreater(len(big), len(small) + 16 * 1024)

    def test_the_threshold_is_the_limit_less_the_margin(self) -> None:
        self.assertEqual(crs.RECORD_LIMIT, 1048576)
        self.assertEqual(crs.THRESHOLD, crs.RECORD_LIMIT - 96 * 1024)


if __name__ == "__main__":
    unittest.main()
