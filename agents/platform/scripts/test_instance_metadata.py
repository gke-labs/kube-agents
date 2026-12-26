"""instance_metadata: compute reads come back with metadata keys and no values."""

from __future__ import annotations

import json
import unittest

import yaml

import instance_metadata
from instance_metadata import MetadataRefusal, check_argv, redact_output, without_compute_audit_entries

F = instance_metadata.FORCED_FORMAT
VALUE = "c2NyaXB0LXZhbHVl"
INSTANCE = {
    "name": "gke-prod-pool-1-abcd1234-wxyz",
    "metadata": {
        "fingerprint": "fp",
        "kind": "compute#metadata",
        "items": [{"key": "startup-script", "value": VALUE}, {"key": "user-data", "value": VALUE}],
    },
    "labels": {"env": "prod"},
}
PROJECT = {"name": "p", "commonInstanceMetadata": {"items": [{"key": "ssh-keys", "value": VALUE}]}}


class CheckArgvTest(unittest.TestCase):
    def test_reads_without_a_filter_sort_or_flatten_pass_in_any_format(self):
        for argv in (
            ["gcloud", "compute", "instances", "describe", "n", "--zone=z"],
            ["gcloud", "compute", "instances", "describe", "n", "--format=flattened"],
            ["gcloud", "compute", "instances", "list", "--format=value(metadata.items[].value)"],
            ["gcloud", "compute", "instances", "list", "--format=json(name.format('{0}','metadata'))"],
            ["gcloud", "compute", "project-info", "describe", "--format=config"],
            ["gcloud", "compute", "instances", "list", "--limit=5", "--zones=z"],
        ):
            with self.subTest(argv=argv):
                check_argv(argv)

    def test_the_gce_audits_pinned_filters_pass_whole(self):
        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parent.parent / "skills/gce-compute-fleet-audit/scripts/compute_fleet_audit.py"
        spec = importlib.util.spec_from_file_location("compute_fleet_audit_pinned", path)
        audit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(audit)

        self.assertEqual(
            {audit.GKE_NODES_FILTER.removeprefix("--filter="), audit.SERIAL_LOGGING_FILTER.removeprefix("--filter=")},
            set(instance_metadata.PINNED_FILTERS),
        )
        for pinned in instance_metadata.PINNED_FILTERS:
            for argv in (
                ["gcloud", "compute", "instances", "list", "--project", "p", f"--filter={pinned}", "--format=json(name,zone)"],
                ["gcloud", "compute", "instances", "list", "--filter", pinned],
            ):
                with self.subTest(argv=argv):
                    check_argv(argv)

    def test_a_filter_sort_or_flatten_is_refused(self):
        serial = sorted(instance_metadata.PINNED_FILTERS)[1]
        for argv in (
            ["gcloud", "compute", "instances", "list", "--filter=name~gke"],
            ["gcloud", "compute", "instances", "list", "--filter=LS0tLS1"],
            ["gcloud", "compute", "instances", "list", "--filter="],
            # A one-character change to a pinned filter.
            ["gcloud", "compute", "instances", "list", f"--filter={serial[:-2]}x'"],
            ["gcloud", "compute", "instances", "list", f"--filter={serial} "],
            ["gcloud", "compute", "instances", "list", "--sort-by=name"],
            ["gcloud", "compute", "instances", "list", "--flatten=metadata.items[]"],
            ["gcloud", "compute", "project-info", "describe", "--flatten=quotas[]"],
            ["gcloud", "beta", "compute", "instances", "describe", "n", "--filter=name:x"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(MetadataRefusal) as caught:
                    check_argv(argv)
                self.assertEqual(instance_metadata.RULE_METADATA_FORMAT, caught.exception.rule)

    def test_the_networking_audits_template_tag_filter_passes_on_that_read_only(self):
        import command_policy

        tag = "gke-gone-abc-0badf00d-node"
        for value in (tag, f"({tag},gke-old-def-12345678-node)"):
            argv = ["gcloud", "compute", "instance-templates", "list", "--project=acme-prod",
                    f"--filter=properties.tags.items={value}"]
            with self.subTest(value=value):
                self.assertTrue(command_policy.evaluate(argv).allowed)
                check_argv(argv)
                self.assertIn(F, instance_metadata.forced_json(argv))
        for filter_text in (
            "properties.metadata.items.value~^K",
            "properties.metadata.items.key=kube-env",
            f"properties.tags.items={tag} AND properties.metadata.items.value~^K",
            f"properties.tags.items={tag} OR name:x",
            f"properties.tags.items=({tag},)",
            f"properties.tags.items:{tag}",
            "properties.tags.items=Bad_Tag",
        ):
            with self.subTest(filter_text=filter_text):
                with self.assertRaises(MetadataRefusal):
                    check_argv(["gcloud", "compute", "instance-templates", "list", f"--filter={filter_text}"])
        for argv in (
            ["gcloud", "compute", "instances", "list", f"--filter=properties.tags.items={tag}"],
            ["gcloud", "compute", "instance-templates", "list", f"--filter=properties.tags.items={tag}",
             "--sort-by=name"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(MetadataRefusal):
                    check_argv(argv)

    def test_other_commands_and_help_pass(self):
        for argv in (
            ["gcloud", "compute", "disks", "list", "--filter=name~x", "--sort-by=name"],
            ["gcloud", "compute", "instances", "list", "--filter=name~x", "--help"],
            ["kubectl", "get", "pods"],
        ):
            with self.subTest(argv=argv):
                check_argv(argv)

    CLAUSE = 'NOT name~"^gk[e3]-(scratch)-"'

    def test_the_brokers_own_listing_clause_is_set_aside(self):
        # The proxy passes the clause it ANDed on for an excluded cluster
        # (cluster_metadata_scope.listing_clause): alone, or after a pinned
        # filter of the caller's, the listing passes.
        pinned = sorted(instance_metadata.PINNED_FILTERS)[0]
        for words in (("instances", "list"), ("instance-groups", "managed", "list")):
            for value in (self.CLAUSE, f"({pinned}) AND {self.CLAUSE}"):
                with self.subTest(words=words, value=value):
                    check_argv(["gcloud", "compute", *words, f"--filter={value}"], self.CLAUSE)

    def test_only_the_recorded_clause_is_set_aside(self):
        # The same words written by the caller, a clause other than the one
        # the proxy recorded, or a caller filter ahead of the recorded clause
        # that isn't pinned, are all judged as the caller's filter.
        other = 'NOT name~"^gk[e3]-(other)-"'
        for value, recorded in (
            (self.CLAUSE, None),
            (f"(status=RUNNING) AND {self.CLAUSE}", None),
            (self.CLAUSE, other),
            (f"(status=RUNNING) AND {self.CLAUSE}", self.CLAUSE),
            (f"{self.CLAUSE} AND status=RUNNING", self.CLAUSE),
            (f"({self.CLAUSE}) AND {self.CLAUSE}", self.CLAUSE),
        ):
            with self.subTest(value=value, recorded=recorded):
                with self.assertRaises(MetadataRefusal):
                    check_argv(["gcloud", "compute", "instances", "list", f"--filter={value}"], recorded)


class ForcedJsonTest(unittest.TestCase):
    def test_a_callers_format_never_reaches_gcloud(self):
        for argv, want in (
            (["gcloud", "compute", "instances", "describe", "n", "--format", "yaml(metadata)", "--zone=z",
              "--format=flattened"],
             ["gcloud", F, "compute", "instances", "describe", "n", "--zone=z"]),
            (["gcloud", "compute", "instances", "list"], ["gcloud", F, "compute", "instances", "list"]),
            (["/usr/bin/gcloud", "beta", "compute", "project-info", "describe", "--format=value(name)"],
             ["/usr/bin/gcloud", F, "beta", "compute", "project-info", "describe"]),
            (["gcloud", "compute", "instances", "list", "-z", "z", "--format=table(name)", "--limit", "5"],
             ["gcloud", F, "compute", "instances", "list", "-z", "z", "--limit", "5"]),
        ):
            with self.subTest(argv=argv):
                got = instance_metadata.forced_json(argv)
                self.assertEqual(want, got)
                self.assertEqual([F], [token for token in got if token.startswith("--format")])

    def test_the_shipped_skills_pinned_formats_are_kept_whole(self):
        import importlib.util
        import sys
        from pathlib import Path

        skills = Path(__file__).resolve().parent.parent / "skills"
        wanted = {
            "gce-compute-fleet-audit/scripts/compute_fleet_audit.py":
                ("INSTANCES_FORMAT", "GKE_NODES_FORMAT", "SERIAL_LOGGING_FORMAT", "MIGS_FORMAT"),
            "fleet-upgrade-verification/scripts/fleet_upgrade_report.py": ("INSTANCES_FORMAT_FLAG",),
            "gcp-networking-fabric-audit/scripts/networking_audit.py": ("FIREWALL_INSTANCES_FORMAT",),
        }
        shipped = set()
        for relative, names in wanted.items():
            path = skills / relative
            sys.path.insert(0, str(path.parent))
            try:
                spec = importlib.util.spec_from_file_location(f"pinned_formats_{path.stem}", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            finally:
                sys.path.remove(str(path.parent))
            shipped |= {getattr(module, name).removeprefix("--format=") for name in names}
        self.assertEqual(shipped, set(instance_metadata.PINNED_FORMATS))
        for pinned in instance_metadata.PINNED_FORMATS:
            with self.subTest(pinned=pinned):
                got = instance_metadata.forced_json(["gcloud", "compute", "instances", "list", f"--format={pinned}"])
                self.assertEqual(["gcloud", f"--format={pinned}", "compute", "instances", "list"], got)
                # A one-character change is not pinned.
                got = instance_metadata.forced_json(["gcloud", "compute", "instances", "list", f"--format={pinned[:-1]},metadata)"])
                self.assertEqual(["gcloud", F, "compute", "instances", "list"], got)

    def test_the_other_skills_compute_formats_fit_the_brokers_projection(self):
        # A skill that asks one of these reads for a few fields gets JSON with
        # those fields: each one is in the broker's projection.
        import importlib.util
        import sys
        from pathlib import Path

        skills = Path(__file__).resolve().parent.parent / "skills"
        wanted = {
            "fleet-upgrade-verification/scripts/fleet_upgrade_report.py": ("INSTANCES_FORMAT_FLAG",),
            "gcp-networking-fabric-audit/scripts/networking_audit.py": ("FIREWALL_INSTANCES_FORMAT", "XPN_STATUS_FORMAT"),
        }
        for relative, names in wanted.items():
            path = skills / relative
            sys.path.insert(0, str(path.parent))
            try:
                spec = importlib.util.spec_from_file_location(f"skill_formats_{path.stem}", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            finally:
                sys.path.remove(str(path.parent))
            for name in names:
                with self.subTest(format=name):
                    fmt = getattr(module, name).removeprefix("--format=")
                    self.assertTrue(fmt.startswith("json(") and fmt.endswith(")"), fmt)
                    self.assertLessEqual(set(fmt[len("json("):-1].split(",")), set(instance_metadata.FORCED_FIELDS))

    def test_every_admitted_compute_read_that_carries_metadata_is_registered(self):
        # `instance-templates list` and `instance-groups managed list-instances`
        # are admitted, so both are on METADATA_READS and their non-metadata
        # fields are in the projection.
        import command_policy

        self.assertTrue(command_policy.evaluate(["gcloud", "compute", "instance-templates", "list"]).allowed)
        self.assertIn(("compute", "instance-templates", "list"), instance_metadata.METADATA_READS)
        self.assertTrue(
            command_policy.evaluate(
                ["gcloud", "compute", "instance-groups", "managed", "list-instances", "g", "--zone=z"]
            ).allowed
        )
        self.assertIn(("compute", "instance-groups", "managed", "list-instances"), instance_metadata.METADATA_READS)
        for field in (
            "name",
            "creationTimestamp",
            "reservationAffinity",
            "resourceStatus",
            "instance",
            "instanceStatus",
            "currentAction",
            "instanceHealth",
            "version",
            "lastAttempt",
            "properties.machineType",
            "properties.tags",
            "properties.metadata.items[].key",
        ):
            with self.subTest(field=field):
                self.assertIn(field, instance_metadata.FORCED_FIELDS)
        for excluded in ("preservedStateFromConfig", "preservedStateFromPolicy", "allInstancesConfig"):
            with self.subTest(excluded=excluded):
                self.assertNotIn(excluded, instance_metadata.FORCED_FIELDS)

    def test_mig_list_instances_redacts_preserved_state_metadata_and_refuses_filter(self):
        argv = ["gcloud", "compute", "instance-groups", "managed", "list-instances", "g", "--zone=z"]
        with self.assertRaises(MetadataRefusal):
            instance_metadata.check_argv(argv + ["--filter=instanceStatus=RUNNING"])
        out = json.dumps([{
            "instance": "https://www.googleapis.com/compute/v1/projects/p/zones/z/instances/vm-1",
            "instanceStatus": "RUNNING",
            "currentAction": "RECREATING",
            "preservedStateFromConfig": {"metadata": {"startup-script": "secret-config-val"}},
            "preservedStateFromPolicy": {"metadata": {"user-data": "secret-policy-val"}},
        }])
        got, count = instance_metadata.redact_output(argv, out, False)
        self.assertEqual(2, count)
        self.assertNotIn("secret-config-val", got)
        self.assertNotIn("secret-policy-val", got)
        parsed = json.loads(got)[0]
        self.assertEqual("RECREATING", parsed["currentAction"])
        self.assertEqual(instance_metadata.REDACTED, parsed["preservedStateFromConfig"]["metadata"]["startup-script"])
        self.assertEqual(instance_metadata.REDACTED, parsed["preservedStateFromPolicy"]["metadata"]["user-data"])

    def test_the_other_compute_reads_that_carry_metadata_stay_refused_by_the_read_only_policy(self):
        # These return metadata too, and METADATA_READS doesn't cover them,
        # because the read-only policy refuses them. Admitting one means
        # adding it to METADATA_READS (and its fields to the projection).
        import command_policy

        for argv in (
            ["gcloud", "compute", "instances", "export", "n", "--zone=z"],
            ["gcloud", "compute", "instance-templates", "describe", "t"],
            ["gcloud", "compute", "machine-images", "describe", "m"],
            ["gcloud", "compute", "machine-images", "list"],
            ["gcloud", "compute", "instance-groups", "managed", "instance-configs", "list", "g", "--zone=z"],
            ["gcloud", "compute", "instance-groups", "managed", "instance-configs", "describe", "g", "--instance=i", "--zone=z"],
            ["gcloud", "compute", "instances", "get-guest-attributes", "n", "--zone=z"],
        ):
            with self.subTest(argv=argv):
                self.assertFalse(command_policy.evaluate(argv).allowed)

    def test_only_the_item_list_schema_positions_keep_their_scalar(self):
        # A map-shaped block's keys are names its creator chose, so one named
        # key, kind or fingerprint is a value like any other; so is anything
        # nested under an item's value, and a top-level key in an item-list block.
        argv = ["gcloud", "compute", "instance-groups", "managed", "list"]
        for name in ("key", "kind", "fingerprint", "items"):
            with self.subTest(map_key=name):
                out = json.dumps([{"name": "g", "allInstancesConfig": {"properties": {"metadata": {name: "v-map"}}}}])
                got, count = instance_metadata.redact_output(argv, out, False)
                self.assertNotIn("v-map", got)
                self.assertEqual(1, count)
                self.assertIn(name, json.loads(got)[0]["allInstancesConfig"]["properties"]["metadata"])
        block = {"kind": "compute#metadata", "fingerprint": "f-1", "key": "v-top",
                 "items": [{"key": "startup-script", "value": {"key": "v-nested", "kind": "v-nested-2"}},
                           {"key": "user-data", "value": "v-item", "fingerprint": "v-item-2"}]}
        got, count = instance_metadata.redact_output(["gcloud", "compute", "instances", "describe", "n"],
                                                     json.dumps({"name": "n", "metadata": block}), False)
        metadata = json.loads(got)["metadata"]
        for value in ("v-top", "v-nested", "v-nested-2", "v-item", "v-item-2"):
            self.assertNotIn(value, got)
        self.assertEqual(5, count)
        self.assertEqual(("compute#metadata", "f-1"), (metadata["kind"], metadata["fingerprint"]))
        self.assertEqual(["startup-script", "user-data"], [item["key"] for item in metadata["items"]])

    def test_nested_instance_properties_metadata_is_redacted(self):
        out = json.dumps([{"name": "g", "properties": {"metadata": {"items": [{"key": "k", "value": "v-1"}]}},
                           "sourceInstanceProperties": {"metadata": {"items": [{"key": "k", "value": "v-2"}]}}}])
        got, count = instance_metadata.redact_output(["gcloud", "compute", "instance-groups", "managed", "list"], out, False)
        self.assertEqual(2, count)
        self.assertNotIn("v-1", got)
        self.assertNotIn("v-2", got)

    def test_the_brokers_projection_names_metadata_only_as_keys(self):
        self.assertEqual(f"--format=json({','.join(instance_metadata.FORCED_FIELDS)})", F)
        for field in instance_metadata.FORCED_FIELDS:
            with self.subTest(field=field):
                # A template's metadata sits under `properties`, so any
                # segment that names a metadata field counts.
                if set(field.split(".")) & set(instance_metadata.METADATA_FIELDS):
                    self.assertTrue(field.endswith(".items[].key"), field)
                else:
                    self.assertRegex(field, r"^[A-Za-z]+(?:\.[A-Za-z]+)?$")

    def test_other_commands_are_unchanged(self):
        for argv in (["gcloud", "compute", "disks", "list", "--format=yaml"], ["kubectl", "get", "pods", "-o", "yaml"],
                     ["gcloud", "compute", "instances", "list", "--help", "--format=yaml"]):
            with self.subTest(argv=argv):
                self.assertIs(argv, instance_metadata.forced_json(argv))


class RedactOutputTest(unittest.TestCase):
    def test_json_keeps_keys_and_drops_values(self):
        argv = ["gcloud", "--format=json", "compute", "instances", "list"]
        out, count = redact_output(argv, json.dumps([INSTANCE, INSTANCE]), cut=False)
        self.assertNotIn(VALUE, out)
        self.assertEqual(4, count)
        parsed = json.loads(out)
        self.assertEqual(["startup-script", "user-data"], [item["key"] for item in parsed[0]["metadata"]["items"]])
        self.assertEqual("fp", parsed[0]["metadata"]["fingerprint"])
        self.assertEqual({"env": "prod"}, parsed[0]["labels"])

    def test_a_project_is_redacted(self):
        out, count = redact_output(["gcloud", "--format=json", "compute", "project-info", "describe"],
                                   json.dumps(PROJECT), cut=False)
        self.assertNotIn(VALUE, out)
        self.assertEqual(1, count)
        self.assertIn("ssh-keys", out)

    def test_a_managed_groups_instance_properties_are_redacted(self):
        group = {"name": "g", "allInstancesConfig": {"properties": {"metadata": {"startup-script": VALUE}}}}
        for argv in (["gcloud", F, "compute", "instance-groups", "managed", "describe", "g", "--zone=z"],
                     ["gcloud", F, "compute", "instance-groups", "managed", "list"]):
            with self.subTest(argv=argv):
                out, count = redact_output(argv, json.dumps([group]), cut=False)
                self.assertNotIn(VALUE, out)
                self.assertEqual(1, count)
                self.assertIn("startup-script", out)
                self.assertIn(F, instance_metadata.forced_json(["gcloud", *argv[2:]]))

    def test_an_instance_templates_metadata_values_are_redacted(self):
        template = {"name": "gke-prod-pool-1-abcd1234", "creationTimestamp": "2026-01-01T00:00:00Z",
                    "properties": {"machineType": "e2-medium", "tags": {"items": ["gke-prod-0badf00d-node"]},
                                   "metadata": {"kind": "compute#metadata", "fingerprint": "fp", "items": [
                                       {"key": "kube-env", "value": VALUE}, {"key": "startup-script", "value": VALUE},
                                       {"key": "ssh-keys", "value": VALUE}]}}}
        argv = ["gcloud", "compute", "instance-templates", "list", "--project=acme-prod", "--format=json"]
        ran = instance_metadata.forced_json(argv)
        self.assertEqual([F], [arg for arg in ran if arg.startswith("--format")])
        out, count = redact_output(ran, json.dumps([template]), cut=False)
        self.assertNotIn(VALUE, out)
        self.assertEqual(3, count)
        parsed = json.loads(out)[0]
        self.assertEqual(["kube-env", "startup-script", "ssh-keys"],
                         [item["key"] for item in parsed["properties"]["metadata"]["items"]])
        self.assertEqual(["gke-prod-0badf00d-node"], parsed["properties"]["tags"]["items"])
        self.assertEqual("e2-medium", parsed["properties"]["machineType"])

    def test_cut_or_non_json_output_is_withheld(self):
        argv = ["gcloud", "--format=json", "compute", "instances", "describe", "n"]
        for text, cut in ((json.dumps(INSTANCE)[:40], False), (json.dumps(INSTANCE), True),
                          (yaml.safe_dump(INSTANCE), False), ("value: " + VALUE + "\n", False)):
            with self.subTest(cut=cut, text=text[:20]):
                out, count = redact_output(argv, text, cut=cut)
                self.assertNotIn(VALUE, out)
                self.assertIn("withheld", out)
                self.assertEqual(1, count)

    def test_other_reads_are_unchanged(self):
        text = json.dumps(INSTANCE)
        for argv in (
            ["gcloud", "compute", "disks", "list", "--format=json"],
            ["kubectl", "get", "nodes", "-o", "json"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual((text, 0), redact_output(argv, text, cut=False))
        self.assertEqual(("", 0), redact_output(["gcloud", "compute", "instances", "describe", "n"], "", cut=False))


class ComputeAuditClauseTest(unittest.TestCase):
    CLAUSE = instance_metadata.COMPUTE_AUDIT_CLAUSE

    def test_a_logging_read_gets_the_clause(self):
        for argv, want in (
            (["gcloud", "logging", "read", "severity>=ERROR"], f"(\nseverity>=ERROR\n) AND {self.CLAUSE}"),
            (["gcloud", "logging", "read", "--limit=5"], self.CLAUSE),
            (["gcloud", "beta", "logging", "read", "a=b", "--freshness=1d"], f"(\na=b\n) AND {self.CLAUSE}"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(want, without_compute_audit_entries(argv))

    def test_only_listed_compute_methods_come_back(self):
        service = instance_metadata.COMPUTE_SERVICE_TERM
        prefix = f"NOT ({service} AND NOT protoPayload.methodName=~"
        compute = instance_metadata._compute_audit_clause(instance_metadata.KEPT_COMPUTE_METHODS)
        self.assertTrue(self.CLAUSE.startswith(f"{compute} AND "), self.CLAUSE)
        self.assertTrue(compute.startswith(prefix), compute)
        pattern = compute[len(prefix):].removesuffix(")").strip('"')
        for method in instance_metadata.KEPT_COMPUTE_METHODS:
            with self.subTest(method=method):
                self.assertRegex(f"v1.compute.{method}", pattern)
                self.assertRegex(f"beta.compute.{method}", pattern)
        for method in ("v1.compute.instances.insert", "v1.compute.instances.setMetadata",
                       "v1.compute.projects.setCommonInstanceMetadata",
                       "v1.compute.instanceGroupManagers.createInstances",
                       "v1.compute.regionInstanceGroupManagers.resize", "v1.compute.instanceGroupManagers.resize",
                       "v1.compute.instances.setLabelsX",
                       "v1.compute.instances.aMethodAddedLater", "compute.instances.update", ""):
            with self.subTest(method=method):
                self.assertNotRegex(method, pattern)

    def test_only_listed_container_methods_come_back(self):
        service = instance_metadata.CONTAINER_SERVICE_TERM
        prefix = f"NOT ({service} AND NOT protoPayload.methodName=~"
        container = instance_metadata._container_audit_clause(instance_metadata.KEPT_CONTAINER_METHODS)
        self.assertTrue(self.CLAUSE.endswith(f" AND {container}"), self.CLAUSE)
        self.assertTrue(container.startswith(prefix), container)
        pattern = container[len(prefix):].removesuffix(")").strip('"')
        for method in instance_metadata.KEPT_CONTAINER_METHODS:
            with self.subTest(method=method):
                self.assertRegex(f"google.container.v1.ClusterManager.{method}", pattern)
                self.assertRegex(f"google.container.v1beta1.ClusterManager.{method}", pattern)
        for method in ("google.container.v1.ClusterManager.CreateCluster",
                       "google.container.v1.ClusterManager.CreateNodePool",
                       "google.container.v1.ClusterManager.UpdateCluster",
                       "google.container.v1.ClusterManager.UpdateNodePool",
                       "google.container.v1.ClusterManager.SetNodePoolSizeX",
                       "google.container.v1.ClusterManager.AMethodAddedLater", ""):
            with self.subTest(method=method):
                self.assertNotRegex(method, pattern)

    def test_an_empty_container_list_leaves_out_every_container_entry(self):
        self.assertEqual(f"NOT {instance_metadata.CONTAINER_SERVICE_TERM}", instance_metadata._container_audit_clause(()))

    def test_an_empty_list_leaves_out_every_compute_entry(self):
        self.assertEqual(f"NOT {instance_metadata.COMPUTE_SERVICE_TERM}", instance_metadata._compute_audit_clause(()))

    def test_a_metadata_reads_stderr_carrying_the_answer_is_withheld(self):
        argv = ["gcloud", "compute", "instances", "describe", "n", "--zone=z"]
        for stderr in (
            'ERROR: gcloud crashed (InvalidDataFromServerError): Error decoding response "{\"metadata\": {}}"\n',
            "ERROR: gcloud crashed: <Items key: 'k' value: 'v'>\n",
            "ERROR: (gcloud.compute.instances.describe) bad\nkey: k\nvalue: v\n",
            "ERROR: (gcloud.compute.instances.describe) " + "x" * instance_metadata.STDERR_KEPT_MAX + "\n",
            "WARNING: something\n",
            "WARNING: Some requests did not succeed:\nvalue: v\n",
            "\nERROR: (gcloud.compute.instances.describe) x\n",
            "ERROR: (gcloud.compute.instances.describe) answer {\n",
            " - " + "c2NyaXB0LXZhbHVl" * 4 + "\n",
            "ERROR: (gcloud.compute.instances.describe) x\n - detail\nvalue: v\n",
            "ERROR: (gcloud.compute.instances.describe) x\n - " + "y" * (instance_metadata.STDERR_DETAIL_MAX + 1) + "\n",
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual((instance_metadata.WITHHELD_STDERR, 1), instance_metadata.redact_stderr(argv, stderr))

    def test_other_stderr_is_unchanged(self):
        describe = ["gcloud", "compute", "instances", "describe", "n", "--zone=z"]
        not_found = "ERROR: (gcloud.compute.instances.describe) Could not fetch resource:\n - The resource was not found\n"
        denied = "ERROR: (gcloud.compute.instances.list) Some requests did not succeed:\n - Required 'compute.instances.list' permission\n"
        partial = "WARNING: Some requests did not succeed:\n - Invalid value for field 'zone': 'z'. Unknown zone.\n\n"
        for argv, stderr in (
            (describe, not_found),
            (describe, not_found + "\n"),
            (["gcloud", "compute", "instances", "list"], partial),
            (["gcloud", "compute", "instances", "list"], partial.replace(":\n", ".\n", 1)),
            (["gcloud", "compute", "instances", "list"], denied),
            (describe, ""),
            (["gcloud", "container", "clusters", "list"], '{"value": 1}'),
            (["kubectl", "get", "pods"], '{"value": 1}'),
        ):
            with self.subTest(argv=argv, stderr=stderr):
                self.assertEqual((stderr, 0), instance_metadata.redact_stderr(argv, stderr))

    def test_a_logging_read_it_cant_hold_is_refused(self):
        for argv in (
            ["gcloud", "logging", "read", 'a="open'],
            ["gcloud", "logging", "read", "a=b", "c=d"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(MetadataRefusal) as caught:
                    without_compute_audit_entries(argv)
                self.assertEqual(instance_metadata.RULE_METADATA_LOG_READ, caught.exception.rule)

    def test_a_logging_read_whose_flags_cant_be_walked_is_left_to_the_gates_then_refused(self):
        for argv in (
            ["gcloud", "logging", "read", "--no-such-flag"],
            ["gcloud", "logging", "--no-such-flag", "x", "read"],
        ):
            with self.subTest(argv=argv):
                self.assertIs(without_compute_audit_entries(argv), argv)
                with self.assertRaises(MetadataRefusal) as caught:
                    instance_metadata.check_log_read(argv)
                self.assertEqual(instance_metadata.RULE_METADATA_LOG_READ, caught.exception.rule)

    def test_the_check_after_the_gates_passes_what_could_be_walked_or_isnt_a_log_read(self):
        for argv in (
            without_compute_audit_entries(["gcloud", "logging", "read", "severity>=ERROR"]),
            ["gcloud", "logging", "read"],
            ["gcloud", "compute", "instances", "list", "--no-such-flag"],
            ["kubectl", "logs", "--no-such-flag", "read", "logging"],
            [],
        ):
            with self.subTest(argv=argv):
                instance_metadata.check_log_read(argv)

    def test_other_commands_are_unchanged(self):
        for argv in (["gcloud", "compute", "instances", "list"], ["kubectl", "logs", "p"], []):
            with self.subTest(argv=argv):
                self.assertIs(without_compute_audit_entries(argv), argv)

    def test_a_callers_relay_filter_gets_the_clause_or_is_refused(self):
        F = instance_metadata.filter_without_compute_audit_entries
        self.assertEqual(self.CLAUSE, F(""))
        self.assertEqual(self.CLAUSE, F("  "))
        self.assertEqual(f"(\na=b OR c=d\n) AND {self.CLAUSE}", F("a=b OR c=d"))
        for text in ('a="open', "a='b'", "a=b -- c", "(a=b"):
            with self.subTest(text=text):
                with self.assertRaises(MetadataRefusal) as caught:
                    F(text)
                self.assertEqual(instance_metadata.RULE_METADATA_LOG_READ, caught.exception.rule)

    def test_the_relay_filter_gets_the_clause_last(self):
        self.assertEqual(f"(\na=b\n) AND x AND {self.CLAUSE}", instance_metadata.with_compute_audit_clause("(\na=b\n) AND x"))

if __name__ == "__main__":
    unittest.main()
