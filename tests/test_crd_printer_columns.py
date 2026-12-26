"""A printer column of a future time is not a `date` column (#8866).

kubectl renders a `date` printer column as an age, and a time in the future
has no age, so it prints `<invalid>`: AgentSchedule's NEXT column showed that
for every schedule. A column whose JSONPath names a next or future time is a
`string`, which prints the timestamp. Checked over every generated CRD and its
chart copy.
"""

from __future__ import annotations

import pathlib
import re
import unittest

import yaml

_REPO = pathlib.Path(__file__).resolve().parents[1]
_CRD_DIRS = (_REPO / "k8s-operator" / "config" / "crd" / "bases", _REPO / "charts" / "kube-agents" / "crds")
# A status field that holds a time still to come.
_FUTURE_FIELD = re.compile(r"\.(next[A-Za-z]*|[a-z]*Deadline|expir[a-z]*)$", re.IGNORECASE)


def _columns():
    for directory in _CRD_DIRS:
        for path in sorted(directory.glob("*.yaml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            for version in (doc or {}).get("spec", {}).get("versions", []):
                for column in version.get("additionalPrinterColumns", []) or []:
                    yield path, column


class FuturePrinterColumnsTest(unittest.TestCase):
    def test_a_column_of_a_future_time_is_not_a_date_column(self):
        seen = 0
        for path, column in _columns():
            if _FUTURE_FIELD.search(column.get("jsonPath", "")):
                seen += 1
                with self.subTest(crd=path.name, column=column.get("name")):
                    self.assertNotEqual(column.get("type"), "date", f"{path.name}: {column}")
        # AgentSchedule's NEXT column, in the generated CRD and the chart copy.
        self.assertGreaterEqual(seen, 2)

    def test_agentschedule_next_shows_the_timestamp(self):
        for directory in _CRD_DIRS:
            doc = yaml.safe_load((directory / "kubeagents.x-k8s.io_agentschedules.yaml").read_text(encoding="utf-8"))
            (column,) = [c for v in doc["spec"]["versions"] for c in v.get("additionalPrinterColumns", []) if c["name"] == "Next"]
            self.assertEqual(column["type"], "string", directory)


if __name__ == "__main__":
    unittest.main()
