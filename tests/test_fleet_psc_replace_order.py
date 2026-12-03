"""The seeded fleet's backend services and PSC attachment replace with what they name.

GCP refuses to delete an object that a live service attachment or backend
service still names (resourceInUseByAnotherResource). A plan that replaces the
producer's forwarding rule, NAT subnet, instance group or health check while it
updates the attachment or backend service in place therefore fails half-way:
the old object cannot go. The `replace_triggered_by` blocks in
bench/tf/fleet/main.tf and defects-b.tf make each such replace carry the dependents with it,
and OpenTofu destroys a dependent before what it depends on. A plan on a dev
project that holds the objects shows the effect (`-replace=` each producer
object); this test pins the blocks themselves. EXPECTED_TRIGGERS is kept by
hand: a new reference among the psc_* and drain_timeout objects that GCP updates in place needs
its trigger and its entry here.
"""

import pathlib
import re
import unittest

FLEET = pathlib.Path(__file__).resolve().parent.parent / "bench" / "tf" / "fleet"
# A resource block runs from its header to the first line that is a lone `}`.
BLOCK_END = "\n}\n"
ID_SUFFIX = ".id"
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
    # The lb-drain fixture (defects-b.tf): a health check of the stack's, and
    # the instance group of seeded-b's default node pool.
    ("google_compute_backend_service", "drain_timeout"): {
        "google_compute_health_check.drain_timeout.id",
        "google_container_node_pool.seeded_b_default.id",
    },
}


def resource_block(kind: str, name: str) -> str:
    header = f'resource "{kind}" "{name}" {{'
    for path in sorted(FLEET.glob("*.tf")):
        text = path.read_text()
        if header in text:
            start = text.index(header)
            return text[start : text.index(BLOCK_END, start)]
    raise AssertionError(f"no {kind}.{name} under {FLEET}")


def triggers(block: str) -> set[str]:
    match = TRIGGERS_RE.search(block)
    if not match:
        return set()
    return {ref.strip() for ref in match.group("refs").split(",") if ref.strip()}


class PscReplaceOrderTest(unittest.TestCase):
    def test_each_in_use_dependent_is_replaced_with_what_it_names(self):
        for (kind, name), expected in EXPECTED_TRIGGERS.items():
            with self.subTest(resource=f"{kind}.{name}"):
                self.assertEqual(triggers(resource_block(kind, name)), expected)

    def test_a_trigger_names_an_object_the_dependent_references(self):
        # A trigger on an object the resource does not name would replace it
        # for nothing; one it names but does not list is the failure above.
        for (kind, name), expected in EXPECTED_TRIGGERS.items():
            block = resource_block(kind, name)
            body = TRIGGERS_RE.sub("", block)
            for ref in expected:
                # The trigger names the object's id; the body may name any of
                # its attributes (the lb-drain backend names the node pool's
                # managed_instance_group_urls).
                address = ref.removesuffix(ID_SUFFIX)
                with self.subTest(resource=f"{kind}.{name}", ref=ref):
                    self.assertIn(f"{address}.", body)


if __name__ == "__main__":
    unittest.main()
