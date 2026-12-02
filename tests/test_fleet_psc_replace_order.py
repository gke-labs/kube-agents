"""The seeded fleet's rejected PSC endpoint replaces its in-use dependents together.

GCP refuses to delete an object that a live service attachment or backend
service still names (resourceInUseByAnotherResource). A plan that replaces the
producer's forwarding rule, NAT subnet, instance group or health check while it
updates the attachment or backend service in place therefore fails half-way:
the old object cannot go. The `replace_triggered_by` blocks in
bench/tf/fleet/main.tf make each such replace carry the dependents with it,
and OpenTofu destroys a dependent before what it depends on. A plan on a dev
project that holds the objects shows the effect (`-replace=` each producer
object); this test pins the blocks themselves. EXPECTED_TRIGGERS is kept by
hand: a new reference among the psc_* objects that GCP updates in place needs
its trigger in main.tf and its entry here.
"""

import pathlib
import re
import unittest

MAIN_TF = pathlib.Path(__file__).resolve().parent.parent / "bench" / "tf" / "fleet" / "main.tf"
# A resource block runs from its header to the first line that is a lone `}`.
BLOCK_END = "\n}\n"
TRIGGERS_RE = re.compile(r"lifecycle\s*\{\s*replace_triggered_by\s*=\s*\[(?P<refs>[^\]]*)\]", re.S)

# Each dependent, and the producer objects whose replace must replace it.
EXPECTED_TRIGGERS = {
    ("google_compute_region_backend_service", "psc_producer"): {
        "google_compute_instance_group.psc_producer.id",
        "google_compute_region_health_check.psc_producer.id",
    },
    ("google_compute_service_attachment", "psc_producer"): {
        "google_compute_forwarding_rule.psc_producer.id",
        "google_compute_subnetwork.psc_nat.id",
    },
    ("google_compute_forwarding_rule", "psc_endpoint"): {
        "google_compute_service_attachment.psc_producer.id",
    },
}


def resource_block(text: str, kind: str, name: str) -> str:
    header = f'resource "{kind}" "{name}" {{'
    start = text.index(header)
    return text[start : text.index(BLOCK_END, start)]


def triggers(block: str) -> set[str]:
    match = TRIGGERS_RE.search(block)
    if not match:
        return set()
    return {ref.strip() for ref in match.group("refs").split(",") if ref.strip()}


class PscReplaceOrderTest(unittest.TestCase):
    def test_each_in_use_dependent_is_replaced_with_what_it_names(self):
        text = MAIN_TF.read_text()
        for (kind, name), expected in EXPECTED_TRIGGERS.items():
            with self.subTest(resource=f"{kind}.{name}"):
                self.assertEqual(triggers(resource_block(text, kind, name)), expected)

    def test_a_trigger_names_an_object_the_dependent_references(self):
        # A trigger on an object the resource does not name would replace it
        # for nothing; one it names but does not list is the failure above.
        text = MAIN_TF.read_text()
        for (kind, name), expected in EXPECTED_TRIGGERS.items():
            block = resource_block(text, kind, name)
            body = TRIGGERS_RE.sub("", block)
            for ref in expected:
                with self.subTest(resource=f"{kind}.{name}", ref=ref):
                    self.assertIn(ref, body)


if __name__ == "__main__":
    unittest.main()
