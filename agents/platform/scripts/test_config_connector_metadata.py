"""config_connector_metadata: the gke k8s-resource reads of Config Connector clusters and node pools."""

import json
import unittest

import yaml

import config_connector_metadata as ccm

PLANTED = "planted-node-metadata-value"

CLUSTER = {
    "apiVersion": "container.cnrm.cloud.google.com/v1beta1",
    "kind": "ContainerCluster",
    "metadata": {
        "name": "c",
        "namespace": "infra",
        "annotations": {
            "kubectl.kubernetes.io/last-applied-configuration": json.dumps(
                {"spec": {"nodeConfig": {"metadata": {"k": PLANTED}}}}),
            "cnrm.cloud.google.com/mutable-but-unreadable-fields": PLANTED,
            "cnrm.cloud.google.com/project-id": "p",
            "cnrm.cloud.google.com/deletion-policy": "abandon",
        },
    },
    "spec": {"location": "us-central1", "nodeConfig": {"machineType": "e2-medium",
                                                         "metadata": {"startup-script": PLANTED, "k": PLANTED}}},
}
POOL = {
    "apiVersion": "container.cnrm.cloud.google.com/v1beta1",
    "kind": "ContainerNodePool",
    "metadata": {"name": "np"},
    "spec": {"nodeConfig": {"metadata": {"pool-key": PLANTED}}},
}
POD = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "web", "annotations": {"a": "b"}}}


def call(tool=ccm.GET_TOOL, **arguments):
    arguments.setdefault("parent", "projects/p/locations/l/clusters/c")
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


def reply(response, is_error=False, carriers=("content", "structuredContent")):
    result = {}
    if "content" in carriers:
        result["content"] = [{"type": "text", "text": json.dumps(response)}]
    if "structuredContent" in carriers:
        result["structuredContent"] = response
    if is_error:
        result["isError"] = True
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()


def carried(body):
    """Both carriers' response documents."""
    result = json.loads(body)["result"]
    return json.loads(result["content"][0]["text"]), result["structuredContent"]


class ReachTest(unittest.TestCase):
    def test_every_spelling_that_resolves_to_the_two_crds_reaches_them(self):
        for value in (
            "containercluster", "ContainerCluster", "containerclusters", "gcpcontainercluster",
            "containernodepool", "ContainerNodePools", "gcpcontainernodepools",
            "containercluster.container.cnrm.cloud.google.com",
            "containercluster.v1beta1.container.cnrm.cloud.google.com",
            "gcp", "all", "pod,containernodepool", " containercluster ", "containercluster/c",
        ):
            with self.subTest(value=value):
                self.assertTrue(ccm.reaches_by_arguments(ccm._arguments({"resourceType": value})))

    def test_other_kinds_dont_and_an_unreadable_value_does(self):
        for value in ("pod", "deployment", "containerattachedcluster", "sqlinstance", "node"):
            with self.subTest(value=value):
                self.assertFalse(ccm.reaches_by_arguments(ccm._arguments({"resourceType": value})))
        for arguments in ({}, {"resourceType": ["containercluster"]}, {"resourceType": None}):
            with self.subTest(arguments=arguments):
                self.assertTrue(ccm.reaches_by_arguments(ccm._arguments(arguments)))


class CheckCallTest(unittest.TestCase):
    def test_describe_and_custom_columns_are_refused_for_the_two_kinds(self):
        self.assertEqual(ccm.check_call("gke", call(ccm.DESCRIBE_TOOL, resourceType="containercluster", name="c")),
                         ccm.REFUSED_DESCRIBE)
        self.assertEqual(ccm.check_call("gke", call(resourceType="gcp", customColumns="spec.nodeConfig")),
                         ccm.REFUSED_COLUMNS)

    def test_argument_names_are_read_in_every_spelling_the_server_may_take(self):
        for arguments in ({"ResourceType": "containercluster", "name": "c"},
                          {"resource_type": "containernodepool"},
                          {"RESOURCETYPE": "gcp"}):
            with self.subTest(arguments=arguments):
                self.assertEqual(ccm.check_call("gke", call(ccm.DESCRIBE_TOOL, **arguments)), ccm.REFUSED_DESCRIBE)
        for arguments in ({"resourceType": "containercluster", "CustomColumns": "X:.spec"},
                          {"resourceType": "containercluster", "custom_columns": "X:.spec"}):
            with self.subTest(arguments=arguments):
                self.assertEqual(ccm.check_call("gke", call(**arguments)), ccm.REFUSED_COLUMNS)
        # A key the server may read as resourceType, beside one the broker reads.
        for arguments in ({"resourceType": "pod", "resource_type": "containercluster"},
                          {"resourceType": "pod", "ResourceType": "containercluster"},
                          {"outputFormat": "yaml", "output_format": "jsonpath={.spec}"}):
            with self.subTest(arguments=arguments):
                self.assertEqual(ccm.check_call("gke", call(**arguments)), ccm.REFUSED_ARGUMENTS)
                self.assertIsNone(ccm.redact_reply("gke", call(**arguments), reply({"output": ""})))
        self.assertIsNone(ccm.check_call("gke", call(resourceType="pod", Output_Format="YAML")))
        # Go folds the long s onto s; any key outside ASCII is refused.
        for arguments in ({"resourceType": "containercluster", "cu\u017ftomColumns": "X:.spec"},
                          {"re\u017fourceType": "pod"}):
            with self.subTest(arguments=arguments):
                self.assertEqual(ccm.check_call("gke", call(**arguments)), ccm.REFUSED_ARGUMENTS)

    def test_a_resource_type_outside_ascii_reaches_the_two_kinds(self):
        # Go lowercases U+0130 to i, so a RESTMapper resolves this to containerclusters.
        for value in ("conta\u0130nerclusters", "gcpconta\u0130nernodepool", "pod\u212a"):
            with self.subTest(value=value):
                self.assertTrue(ccm.reaches_by_arguments(ccm._arguments({"resourceType": value})))
        self.assertEqual(ccm.check_call("gke", call(resourceType="conta\u0130nerclusters", customColumns="M:.spec")),
                         ccm.REFUSED_COLUMNS)

    def test_an_output_format_outside_the_four_is_refused_for_any_kind(self):
        for fmt in ("jsonpath={.spec.nodeConfig.metadata}", "go-template={{.spec}}", "custom-columns=X:.spec", "name", 7):
            with self.subTest(fmt=fmt):
                self.assertEqual(ccm.check_call("gke", call(resourceType="pod", outputFormat=fmt)), ccm.REFUSED_FORMAT)
        for fmt in ("", "table", "Wide", "YAML", "json"):
            with self.subTest(fmt=fmt):
                self.assertIsNone(ccm.check_call("gke", call(resourceType="pod", outputFormat=fmt)))

    def test_other_calls_pass(self):
        for server, message in (
            ("gke", call(resourceType="containercluster", outputFormat="yaml")),
            ("gke", call(resourceType="containercluster")),
            ("gke", call(ccm.DESCRIBE_TOOL, resourceType="pod", name="web")),
            ("gke", call(resourceType="pod", customColumns="metadata.name")),
            ("other", call(ccm.DESCRIBE_TOOL, resourceType="containercluster")),
            ("gke", call("get_cluster", name="projects/p/locations/l/clusters/c")),
        ):
            with self.subTest(message=message):
                self.assertIsNone(ccm.check_call(server, message))


class RedactReplyTest(unittest.TestCase):
    def redacted(self, message, response, **kwargs):
        out = ccm.redact_reply("gke", message, reply(response, **kwargs))
        self.assertIsNotNone(out, "refused")
        body, reached = out
        self.assertTrue(reached)
        self.assertNotIn(PLANTED.encode(), body)
        return body

    def test_a_yaml_get_keeps_keys_and_settings_and_loses_values(self):
        body = self.redacted(call(resourceType="containercluster", outputFormat="yaml"),
                             {"output": yaml.safe_dump(CLUSTER)})
        for response in carried(body):
            obj = yaml.safe_load(response["output"])
            self.assertEqual(obj["spec"]["nodeConfig"]["metadata"], {"startup-script": ccm.REDACTED, "k": ccm.REDACTED})
            annotations = obj["metadata"]["annotations"]
            self.assertEqual(annotations["cnrm.cloud.google.com/project-id"], "p")
            self.assertEqual(annotations["cnrm.cloud.google.com/deletion-policy"], "abandon")
            self.assertEqual(annotations["kubectl.kubernetes.io/last-applied-configuration"], ccm.REDACTED)
            self.assertEqual(annotations[ccm.REDACTED_ANNOTATION], ccm.REDACTED_ANNOTATION_TEXT)
            self.assertEqual(obj["spec"]["nodeConfig"]["machineType"], "e2-medium")

    def test_a_json_list_a_yaml_stream_and_a_mixed_list(self):
        self.redacted(call(resourceType="containernodepools", outputFormat="json"),
                      {"output": json.dumps({"apiVersion": "v1", "kind": "List", "items": [POOL, POOL]})})
        self.redacted(call(resourceType="containercluster", outputFormat="yaml"),
                      {"output": yaml.safe_dump_all([CLUSTER, POOL])})
        body = self.redacted(call(resourceType="gcp", outputFormat="json"),
                             {"output": json.dumps({"apiVersion": "v1", "kind": "List", "items": [POD, CLUSTER]})})
        pod = json.loads(carried(body)[0]["output"])["items"][0]
        self.assertEqual(pod, POD)

    def test_the_bookmark_marker_is_kept_only_as_true(self):
        for value, want in (("true", "true"), (PLANTED, ccm.REDACTED)):
            bookmark = {"apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": "ContainerCluster",
                        "metadata": {"annotations": {ccm.INITIAL_EVENTS_END: value}}}
            out, _ = ccm.redact_reply("gke", call(resourceType="containercluster", outputFormat="json"),
                                      reply({"output": json.dumps(bookmark)}))
            got = json.loads(carried(out)[0]["output"])["metadata"]["annotations"][ccm.INITIAL_EVENTS_END]
            self.assertEqual(got, want)

    def test_a_table_of_the_two_kinds_passes_with_the_printer_columns(self):
        table = ("NAME   AGE   READY   STATUS     STATUS AGE\n"
                 "c      5m    True    UpToDate   5m\n")
        for fmt in ("", "table", "wide", None):
            arguments = {"resourceType": "containercluster"}
            if fmt is not None:
                arguments["outputFormat"] = fmt
            with self.subTest(fmt=fmt):
                body = self.redacted(call(**arguments), {"output": table})
                self.assertEqual(carried(body)[0]["output"], table)

    def test_a_table_with_another_column_is_refused(self):
        table = "NAME   AGE   STARTUP\nc      5m    " + PLANTED + "\n"
        self.assertIsNone(ccm.redact_reply("gke", call(resourceType="containercluster"), reply({"output": table})))

    def test_a_table_row_with_a_cell_outside_the_columns_is_refused(self):
        header = "NAME   AGE   READY   STATUS     STATUS AGE\n"
        for row in (
            "c      5m    True    UpToDate   5m           " + PLANTED,  # past the last column
            "c      5m                       5m           " + PLANTED,  # with empty cells, so the count still fits
            "c      5m  " + PLANTED + "     UpToDate   5m",              # between two columns
            "c      5m    True    UpToDate " + PLANTED + " 5m",          # a cell run into the next column
            "c      5m    True    UpToDate   5m " + PLANTED,             # a second word in the last column
            "c" + PLANTED + "   5m    True    UpToDate   5m",          # one word run past its column
            "c      5m    True    UpToDate   5m\t" + PLANTED,            # a tab
        ):
            with self.subTest(row=row.replace(PLANTED, "<planted>")):
                self.assertIsNone(ccm.redact_reply("gke", call(resourceType="containercluster"),
                                                   reply({"output": header + row + "\n"})))
        # An empty cell only makes the row shorter, and it passes.
        short = ("NAME   AGE   READY   STATUS     STATUS AGE\n"
                 "c      5m                       5m\n")
        body = self.redacted(call(resourceType="containercluster"), {"output": short})
        self.assertEqual(carried(body)[0]["output"], short)

    def test_a_mixed_listing_judges_only_the_sections_that_may_list_the_two_kinds(self):
        good = ("NAME                         READY   STATUS    RESTARTS   AGE\n"
                "pod/web-1                    1/1     Running   0          1d\n"
                "\n"
                "NAME                                                 AGE   READY   STATUS     STATUS AGE\n"
                "containercluster.container.cnrm.cloud.google.com/c   5m    True    UpToDate   5m\n"
                "\n"
                "NAME                     TYPE        CLUSTER-IP   EXTERNAL-IP   PORT(S)   AGE\n"
                "service/kubernetes       ClusterIP   10.0.0.1     <none>        443/TCP   9d\n")
        for resource_type in ("all", "gcp"):
            with self.subTest(resource_type=resource_type):
                self.redacted(call(resourceType=resource_type), {"output": good})
        bad = good.replace("AGE   READY   STATUS     STATUS AGE", "AGE   READY   STARTUP    STATUS AGE")
        self.assertIsNone(ccm.redact_reply("gke", call(resourceType="all"), reply({"output": bad})))

    def test_errors_and_error_results_are_withheld(self):
        body = self.redacted(call(resourceType="containercluster", outputFormat="json"),
                             {"output": "", "errors": [{"code": 5, "message": "quoting " + PLANTED, "details": [{"x": PLANTED}]}]})
        for response in carried(body):
            self.assertEqual(response["errors"], [{"code": 5, "message": ccm.WITHHELD_ERROR}])
        self.redacted(call(resourceType="containercluster"), {"output": PLANTED}, is_error=True)

    def test_a_reply_that_names_the_group_is_redacted_whatever_the_spelling(self):
        body = self.redacted(call(resourceType="cc-unknown-alias", outputFormat="yaml"), {"output": yaml.safe_dump(POOL)})
        self.assertIn(ccm.REDACTED.encode(), body)
        described = ("Name:         np\nAPI Version:  container.cnrm.cloud.google.com/v1beta1\n"
                     "Kind:         ContainerNodePool\nSpec:\n  Node Config:\n    Metadata:\n      k:  " + PLANTED + "\n")
        self.assertIsNone(ccm.redact_reply("gke", call(ccm.DESCRIBE_TOOL, resourceType="cc-unknown-alias"),
                                           reply({"description": described})))
        table = "NAME   " + PLANTED + "\nnp     x\n"
        self.assertIsNone(ccm.redact_reply(
            "gke", call(resourceType="cc-unknown-alias", customColumns="X:.spec"),
            reply({"output": table, "errors": [{"code": 3, "message": ccm.GROUP}]})))

    def test_a_reply_about_something_else_that_names_the_group_passes(self):
        # The CRDs themselves, and a role whose rules name the group.
        crd_table = ("NAME                                                CREATED AT\n"
                     "containerclusters.container.cnrm.cloud.google.com   2026-12-01T00:00:00Z\n")
        crd_described = ("Name:         containerclusters.container.cnrm.cloud.google.com\n"
                         "API Version:  apiextensions.k8s.io/v1\nKind:         CustomResourceDefinition\n"
                         "Spec:\n  Group:  container.cnrm.cloud.google.com\n  Names:\n    Kind:  ContainerCluster\n")
        role_yaml = yaml.safe_dump({"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
                                    "metadata": {"name": "r"},
                                    "rules": [{"apiGroups": [ccm.GROUP], "resources": ["*"], "verbs": ["get"]}]})
        for message, response in (
            (call(resourceType="crd"), {"output": crd_table}),
            (call(resourceType="customresourcedefinition", outputFormat="wide"), {"output": crd_table}),
            (call(ccm.DESCRIBE_TOOL, resourceType="crd", name="containerclusters.container.cnrm.cloud.google.com"),
             {"description": crd_described}),
            (call(resourceType="clusterrole", outputFormat="yaml"), {"output": role_yaml}),
        ):
            with self.subTest(message=message):
                out = ccm.redact_reply("gke", message, reply(response))
                self.assertIsNotNone(out, "refused")
                self.assertEqual(carried(out[0]), (response, response))

    def test_output_with_none_of_the_two_kinds_passes_as_it_came(self):
        pods = "apiVersion: v1\nitems:\n- apiVersion: v1\n  kind: Pod\n  metadata: {name: web}\nkind: List\n"
        for fmt, output in (("yaml", pods), ("json", '{"kind":"List","apiVersion":"v1","items":[]}')):
            with self.subTest(fmt=fmt):
                body = self.redacted(call(resourceType="all", outputFormat=fmt), {"output": output})
                self.assertEqual(carried(body)[0]["output"], output)

    def test_replies_it_cant_read_are_refused(self):
        message = call(resourceType="containercluster", outputFormat="yaml")
        for body in (
            b"not json",
            reply({"output": "spec: [unclosed"}),
            reply({"output": yaml.safe_dump({**CLUSTER, "spec": {"nodeConfig": {"metadata": PLANTED}}})}),
            reply({"output": yaml.safe_dump({**CLUSTER, "spec": {"nodeConfig": [PLANTED]}})}),
            reply({"output": yaml.safe_dump({**CLUSTER, "spec": PLANTED})}),
            reply({"output": yaml.safe_dump({"apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": "Other"})}),
            reply({"output": "- " + PLANTED}),
            reply({"output": 7}),
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": PLANTED}]}}).encode(),
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode(),
            # A batch, a text that isn't a string, nesting too deep, and repeated keys.
            json.dumps([json.loads(reply({"output": yaml.safe_dump(CLUSTER)}))]).encode(),
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": 7}]}}).encode(),
            b'{"jsonrpc": "2.0", "id": 1, "result": ' + b"[" * 100000 + b"]" * 100000 + b"}",
            reply({"output": "[" * 100000 + "]" * 100000}),
            reply({"output": json.dumps(CLUSTER)[:-1] + ', "apiVersion": "v1"}'}),
            reply({"output": yaml.safe_dump(CLUSTER) + "apiVersion: v1\n"}),
            b'{"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"output": "a"}, "structuredContent": {"output": "b"}}}',
        ):
            with self.subTest(body=body):
                self.assertIsNone(ccm.redact_reply("gke", message, body))
        self.assertIsNone(ccm.redact_reply("gke", call(resourceType="containercluster", outputFormat="csv"),
                                           reply({"output": PLANTED})))

    def test_other_calls_pass_byte_for_byte(self):
        for server, message, body in (
            ("gke", call(resourceType="pod", outputFormat="yaml"), reply({"output": yaml.safe_dump(POD)})),
            ("gke", call("get_cluster"), reply({"cluster": json.dumps({"name": "c"})})),
            ("other", call(resourceType="containercluster"), b"anything"),
        ):
            with self.subTest(message=message):
                self.assertEqual(ccm.redact_reply(server, message, body), (body, False))

    def test_no_resources_passes_and_a_json_rpc_error_keeps_its_code_alone(self):
        message = call(resourceType="containercluster", outputFormat="json")
        self.redacted(message, {"output": "No resources found in infra namespace."})
        self.redacted(call(resourceType="containercluster"), {"output": "No resources found"})
        error = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": PLANTED,
                                                                  "data": PLANTED}}).encode()
        out, reached = ccm.redact_reply("gke", message, error)
        self.assertTrue(reached)
        self.assertEqual(json.loads(out), {"jsonrpc": "2.0", "id": 1,
                                           "error": {"code": -32000, "message": ccm.WITHHELD_ERROR}})

    def test_keys_it_doesnt_know_are_dropped(self):
        response = {"output": yaml.safe_dump(CLUSTER), "raw": {"k": PLANTED}}
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "extra": PLANTED, "result": {
            "content": [{"type": "text", "text": json.dumps(response), "annotations": {"x": PLANTED}}],
            "structuredContent": response, "_meta": {"raw": PLANTED}}}).encode()
        out, _ = ccm.redact_reply("gke", call(resourceType="containercluster", outputFormat="yaml"), body)
        self.assertNotIn(PLANTED.encode(), out)
        reply_ = json.loads(out)
        self.assertEqual(set(reply_), {"jsonrpc", "id", "result"})
        self.assertEqual(set(reply_["result"]), {"content", "structuredContent"})
        self.assertEqual(set(reply_["result"]["structuredContent"]), {"output"})

    def test_an_all_namespaces_table_passes(self):
        table = ("NAMESPACE   NAME   AGE   READY   STATUS     STATUS AGE\n"
                 "infra       c      5m    True    UpToDate   5m\n")
        self.redacted(call(resourceType="containercluster"), {"output": table})

    def test_a_versioned_row_prefix_is_judged(self):
        table = ("NAME                                                          AGE   STARTUP\n"
                 "containercluster.v1beta1.container.cnrm.cloud.google.com/c   5m    " + PLANTED + "\n")
        self.assertIsNone(ccm.redact_reply("gke", call(resourceType="all"), reply({"output": table})))


if __name__ == "__main__":
    unittest.main()
