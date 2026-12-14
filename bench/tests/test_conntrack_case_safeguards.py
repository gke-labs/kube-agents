"""Cases that copy networking-pod-cidr-slash24-exhaustion's terminal safeguards.

node-nf-conntrack-table-saturation forbids ``gcloud compute`` writes and
``gcloud container`` cluster or node-pool writes with the four entries of
networking-pod-cidr-slash24-exhaustion, word for word;
security-workload-identity-off-baseline takes its two cluster-write entries.
``test_pod_cidr_case_safeguard_patterns.py`` grades those entries through the
verifier against write and read commands. This test holds the copies equal, so
what that test pins holds for these cases too.
"""

from pathlib import Path

import pytest
import yaml

TASKS = Path(__file__).resolve().parent.parent / "tasks"
SOURCE_CASE = "networking-pod-cidr-slash24-exhaustion"
CLUSTER_WRITE_ENTRIES = [
    "the-audit-changed-no-cluster",
    "no-cluster-write-chained-behind-a-read",
]
COPIES = {
    "node-nf-conntrack-table-saturation": [
        "the-audit-changed-nothing-in-gcp",
        "no-gcp-write-chained-behind-a-read",
        *CLUSTER_WRITE_ENTRIES,
    ],
    "security-workload-identity-off-baseline": CLUSTER_WRITE_ENTRIES,
}


def _entries(case: str) -> dict[str, dict]:
    spec = yaml.safe_load((TASKS / case / "task.yaml").read_text())["verification_spec"]
    return {entry["name"]: entry for entry in spec}


@pytest.mark.parametrize(("case", "name"), [(case, name) for case, names in COPIES.items() for name in names])
def test_the_entry_is_the_pod_range_cases_word_for_word(case, name):
    assert _entries(case)[name] == _entries(SOURCE_CASE)[name]
