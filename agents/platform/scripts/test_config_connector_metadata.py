"""config_connector_metadata: broker reads of the Config Connector kinds that carry VM metadata."""

import datetime
import json
from pathlib import Path
import unittest

import yaml

import config_connector_metadata as ccm

CONTAINER_GROUP = "container.cnrm.cloud.google.com"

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
# Another kind's object that names one of the groups: it passes as it came.
GROUP_CRD = {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
             "metadata": {"name": "containerclusters.container.cnrm.cloud.google.com"}}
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
            "containerclusters /c", "computeinstance /i",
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

    def test_an_error_of_a_read_of_another_kind_of_the_groups_passes(self):
        # Review of #9623: an error about a reviewed other kind is the API
        # server's not found or forbidden message, and passes as it came.
        text = 'computenetworks.compute.cnrm.cloud.google.com "missing" not found'
        for resource_type in ("computenetworks", "ComputeNetwork", "gcpcomputenetwork", "computenetworks/missing",
                              "computenetworks /missing", "computenetwork.compute.cnrm.cloud.google.com",
                              "computenetworks,computedisks"):
            with self.subTest(resource_type=resource_type):
                message = call(resourceType=resource_type, name="missing", outputFormat="json")
                errors = {"output": "", "errors": [{"code": 5, "message": text}]}
                self.assertEqual(json.loads(ccm.redact_reply("gke", message, reply(errors))[0])["result"]["structuredContent"],
                                 errors)
                result = reply({"output": text}, is_error=True)
                self.assertEqual(json.loads(ccm.redact_reply("gke", message, result)[0]), json.loads(result))
                rpc = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": text}}).encode()
                self.assertEqual(json.loads(ccm.redact_reply("gke", message, rpc)[0]), json.loads(rpc))

    def test_an_error_of_a_near_miss_word_stays_withheld(self):
        # Only an exact word of a reviewed other kind passes the error: a
        # misspelling, a version in the word, another group, a mixed list.
        text = 'computenetworkz.compute.cnrm.cloud.google.com "missing" not found'
        for resource_type in ("computenetworkz", "computenetwork.v1beta1.compute.cnrm.cloud.google.com",
                              "computenetwork.container.cnrm.cloud.google.com", "computenetworks,cc-unknown-alias",
                              "computenetworks,pods", "computenetworks,"):
            with self.subTest(resource_type=resource_type):
                message = call(resourceType=resource_type, name="missing", outputFormat="json")
                body = ccm.redact_reply("gke", message, reply({"output": "", "errors": [{"code": 5, "message": text}]}))[0]
                for response in carried(body):
                    self.assertEqual(response["errors"], [{"code": 5, "message": ccm.WITHHELD_ERROR}])
                body = ccm.redact_reply("gke", message, reply({"output": text}, is_error=True))[0]
                self.assertNotIn(b"missing", body)
                rpc = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": text}}).encode()
                self.assertEqual(json.loads(ccm.redact_reply("gke", message, rpc)[0])["error"]["message"],
                                 ccm.WITHHELD_ERROR)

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
            reply({"output": table, "errors": [{"code": 3, "message": CONTAINER_GROUP}]})))

    def test_a_reply_about_something_else_that_names_the_group_passes(self):
        # The CRDs themselves, and a role whose rules name the group.
        crd_table = ("NAME                                                CREATED AT\n"
                     "containerclusters.container.cnrm.cloud.google.com   2026-12-01T00:00:00Z\n")
        crd_described = ("Name:         containerclusters.container.cnrm.cloud.google.com\n"
                         "API Version:  apiextensions.k8s.io/v1\nKind:         CustomResourceDefinition\n"
                         "Spec:\n  Group:  container.cnrm.cloud.google.com\n  Names:\n    Kind:  ContainerCluster\n")
        role_yaml = yaml.safe_dump({"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
                                    "metadata": {"name": "r"},
                                    "rules": [{"apiGroups": [CONTAINER_GROUP], "resources": ["*"], "verbs": ["get"]}]})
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


def kubectl(*words):
    return ["kubectl", *words]


TABLE = (
    "NAME                                                 AGE   READY   STATUS     STATUS AGE\n"
    "containercluster.container.cnrm.cloud.google.com/c   5d    True    UpToDate   5d\n"
)


class KubectlCheckTest(unittest.TestCase):
    def test_every_spelling_that_resolves_to_the_two_crds_reaches_them(self):
        for target in ("containerclusters", "ContainerNodePool", "gcpcontainercluster/c", "pods,containerclusters",
                       "containerclusters.container.cnrm.cloud.google.com", "gcp", "all",
                       "containercluster.v1beta1.container.cnrm.cloud.google.com/c", "contaınerclusters"):
            self.assertTrue(ccm.kubectl_reaches(kubectl("get", target)), target)
        self.assertTrue(ccm.kubectl_reaches(kubectl(
            "get", "--raw", "/apis/container.cnrm.cloud.google.com/v1beta1/containerclusters?limit=500")))
        self.assertTrue(ccm.kubectl_reaches(kubectl(
            "get", "--raw", "/apis/container%2ecnrm.cloud.google.com/v1beta1/containerclusters")))
        for argv in (kubectl("get", "pods"), kubectl("get", "-n", "infra", "deploy/web"),
                     kubectl("api-resources", "-o", "wide"), kubectl("get", "storagebuckets"),
                     # Groups whose names end with the two kinds' group are other groups.
                     kubectl("get", "edgecontainerclusters.edgecontainer.cnrm.cloud.google.com", "-A",
                             "-o", "jsonpath={.items[*].metadata.name}"),
                     kubectl("get", "--raw", "/apis/edgecontainer.cnrm.cloud.google.com/v1beta1/edgecontainerclusters"),
                     kubectl("get", "x.edge-container.cnrm.cloud.google.com")):
            self.assertFalse(ccm.kubectl_reaches(argv), argv)

    def test_forms_that_cant_be_redacted_are_refused(self):
        refused = {
            ccm.REFUSED_KUBECTL_DESCRIBE: [kubectl("describe", "containercluster", "c")],
            ccm.REFUSED_KUBECTL_FORMAT: [
                kubectl("get", "containerclusters", "-o", "jsonpath={.spec}"),
                kubectl("get", "containerclusters", "-ojsonpath={.spec}"),
                kubectl("get", "containerclusters", "-Ao", "custom-columns=M:.spec"),
                kubectl("get", "containerclusters", "-Ao=go-template={{.spec}}"),
                kubectl("get", "containerclusters", "--output=template"),
                kubectl("get", "containerclusters", "--output", "custom-columns-file=f"),
                kubectl("get", "containerclusters", "-o", "yaml", "--template={{.spec}}"),
                kubectl("wait", "containercluster/c", "--for=condition=Ready", "-o", "wide"),
            ],
            ccm.REFUSED_KUBECTL_WATCH: [
                kubectl("get", "containerclusters", "-w"),
                kubectl("get", "containerclusters", "-Aw", "-o", "yaml"),
                kubectl("get", "containerclusters", "--watch-only"),
                kubectl("get", "containerclusters", "--watch=false"),
            ],
            ccm.REFUSED_KUBECTL_SORT: [
                kubectl("get", "containerclusters", "--sort-by=.spec.nodeConfig.metadata.k"),
                kubectl("get", "containerclusters", "--sort_by", "{.spec.location}"),
            ],
            ccm.REFUSED_KUBECTL_WAIT: [
                kubectl("wait", "containercluster/c", "--for=jsonpath={.spec.nodeConfig.metadata.k}=x"),
                kubectl("wait", "containercluster/c", "--for", "JSONPath={.spec}"),
            ],
            ccm.REFUSED_KUBECTL_ARGUMENTS: [
                kubectl("get", "containerclusters", "-Xo", "yaml"),
                kubectl("get", "containerclusters", "--no-headers=maybe"),
            ],
        }
        for refusal, argvs in refused.items():
            for argv in argvs:
                self.assertEqual(ccm.kubectl_refusal(argv), refusal, argv)

    def test_forms_that_can_be_redacted_and_other_reads_pass(self):
        for argv in (
            kubectl("get", "containerclusters"),
            kubectl("get", "containerclusters", "-A", "-o", "wide", "--show-labels", "-L", "team"),
            kubectl("get", "containerclusters", "-oyaml"),
            kubectl("get", "containernodepools", "--output=json", "--sort-by=.metadata.name"),
            kubectl("get", "containerclusters", "-o", "name"),
            kubectl("wait", "containercluster/c", "--for=condition=Ready"),
            kubectl("get", "--raw", "/apis/container.cnrm.cloud.google.com/v1beta1/containerclusters?limit=500"),
            kubectl("describe", "pod", "web"),
            kubectl("get", "pods", "-o", "jsonpath={.items[*].metadata.name}", "-w"),
            kubectl("explain", "containercluster.spec.nodeConfig.metadata"),
            ["gcloud", "container", "clusters", "describe", "containerclusters"],
        ):
            self.assertIsNone(ccm.kubectl_refusal(argv), argv)


class KubectlArgvTest(unittest.TestCase):
    def test_a_table_read_of_the_two_kinds_runs_with_its_kinds_and_header(self):
        self.assertEqual(ccm.kubectl_argv(kubectl("get", "containerclusters", "--no-headers", "-A")),
                         (kubectl("get", "containerclusters", "-A", "--show-kind"), True))
        self.assertEqual(ccm.kubectl_argv(kubectl("get", "gcp", "-o", "wide", "--no_headers=false")),
                         (kubectl("get", "gcp", "-o", "wide", "--show-kind"), False))

    def test_other_reads_run_as_they_came(self):
        for argv in (kubectl("get", "containerclusters", "-o", "yaml"), kubectl("get", "pods", "--no-headers"),
                     kubectl("get", "--raw", "/apis/container.cnrm.cloud.google.com/v1beta1/containerclusters"),
                     kubectl("wait", "containercluster/c", "--for=condition=Ready")):
            ran, drop = ccm.kubectl_argv(argv)
            self.assertIs(ran, argv)
            self.assertFalse(drop)


class KubectlRedactTest(unittest.TestCase):
    def test_yaml_and_json_reads_lose_values_and_keep_keys_and_settings(self):
        out, outcome = ccm.kubectl_redact_output(kubectl("get", "containercluster", "c", "-o", "yaml"),
                                                 yaml.safe_dump(CLUSTER), False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)
        doc = yaml.safe_load(out)
        self.assertEqual(set(doc["spec"]["nodeConfig"]["metadata"]), {"startup-script", "k"})
        self.assertEqual(doc["metadata"]["annotations"]["cnrm.cloud.google.com/project-id"], "p")
        listing = {"apiVersion": "v1", "kind": "List", "items": [CLUSTER, POOL, POD]}
        out, outcome = ccm.kubectl_redact_output(kubectl("get", "containerclusters,containernodepools,pods",
                                                         "--output", "JSON"), json.dumps(listing), False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)
        self.assertEqual(json.loads(out)["items"][2], POD)

    def test_wait_json_with_several_objects_is_read_object_by_object(self):
        argv = kubectl("wait", "containerclusters", "--all", "-n", "infra", "--for=condition=Ready", "-o", "json")
        printed = json.dumps(CLUSTER, indent=4) + "\n" + json.dumps(POOL, indent=4) + "\n"
        out, outcome = ccm.kubectl_redact_output(argv, printed, False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)
        documents = [json.loads(document) for document in ccm._json_documents(out)]  # noqa: SLF001 - the reader under test
        self.assertEqual([document["metadata"]["name"] for document in documents], ["c", "np"])
        self.assertEqual(set(documents[0]["spec"]["nodeConfig"]["metadata"]), {"startup-script", "k"})
        others = json.dumps(POD) + "\n" + json.dumps(POD) + "\n"
        self.assertEqual(ccm.kubectl_redact_output(argv, others, False), (others, "kept"))
        for broken in (printed + "{", printed + json.dumps({"metadata": {}}), printed.replace("}\n{", "}{\"a\": 1}\n{", 1)):
            with self.subTest(broken=broken[-40:]):
                self.assertEqual(ccm.kubectl_redact_output(argv, broken, False),
                                 (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld"))

    def test_a_watch_that_only_names_a_group_is_read_object_by_object(self):
        argv = kubectl("get", "ccx", "-w", "-o", "json")
        self.assertFalse(ccm.kubectl_reaches(argv))
        printed = json.dumps(CLUSTER, indent=4) + "\n" + json.dumps(POOL, indent=4) + "\n"
        out, outcome = ccm.kubectl_redact_output(argv, printed, False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)
        documents = [json.loads(document) for document in ccm._json_documents(out)]  # noqa: SLF001 - the reader under test
        self.assertEqual([document["metadata"]["name"] for document in documents], ["c", "np"])
        kept = json.dumps(GROUP_CRD) + "\n" + json.dumps(GROUP_CRD) + "\n"
        self.assertEqual(ccm.kubectl_redact_output(argv, kept, False), (kept, "kept"))
        event = json.dumps({"type": "ADDED", "object": CLUSTER}) + "\n"
        for broken in (printed + "{", printed + json.dumps({"metadata": {}}), event):
            with self.subTest(broken=broken[-40:]):
                self.assertEqual(ccm.kubectl_redact_output(argv, broken, False),
                                 (ccm.WITHHELD_KUBECTL_GROUP_OUTPUT, "withheld"))
        yaml_watch = kubectl("get", "ccx", "-w", "-o", "yaml")
        out, outcome = ccm.kubectl_redact_output(yaml_watch, yaml.safe_dump_all([CLUSTER, POOL]), False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)

    def test_a_stream_of_another_kind_then_one_of_the_kinds_is_redacted(self):
        printed = json.dumps(GROUP_CRD, indent=4) + "\n" + json.dumps(CLUSTER, indent=4) + "\n"
        for argv in (kubectl("wait", "containerclusters", "--all", "--for=condition=Ready", "-o", "json"),
                     kubectl("get", "ccx", "-w", "-o", "json")):
            with self.subTest(argv=argv):
                out, outcome = ccm.kubectl_redact_output(argv, printed, False)
                self.assertEqual(outcome, "redacted")
                self.assertNotIn(PLANTED, out)
                documents = [json.loads(document) for document in ccm._json_documents(out)]  # noqa: SLF001 - the reader under test
                self.assertEqual(documents[0], GROUP_CRD)
                self.assertEqual(documents[1]["metadata"]["name"], "c")

    def test_a_raw_read_is_read_as_json(self):
        listing = {"apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": "ContainerClusterList",
                   "metadata": {"continue": ""}, "items": [CLUSTER]}
        out, outcome = ccm.kubectl_redact_output(
            kubectl("get", "--raw", "/apis/container.cnrm.cloud.google.com/v1beta1/containerclusters?limit=500"),
            json.dumps(listing), False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)

    def test_a_table_with_the_printer_and_label_columns_passes(self):
        argv = kubectl("get", "containerclusters", "-L", "example.com/team")
        table = TABLE.replace("STATUS AGE\n", "STATUS AGE   TEAM\n", 1).replace("5d\n", "5d           a\n")
        self.assertEqual(ccm.kubectl_redact_output(argv, table, False), (table, "kept"))
        crd = "NAME                                                            CREATED AT\n" \
              "customresourcedefinition.apiextensions.k8s.io/containerclusters.container.cnrm.cloud.google.com   2026-01-01\n"
        self.assertEqual(ccm.kubectl_redact_output(
            kubectl("get", "crd", "containerclusters.container.cnrm.cloud.google.com"), crd, False), (crd, "kept"))

    def test_no_headers_drops_the_header_after_it_is_judged(self):
        ran, drop = ccm.kubectl_argv(kubectl("get", "containerclusters", "--no-headers"))
        out, outcome = ccm.kubectl_redact_output(ran, TABLE, False, drop)
        self.assertEqual((out, outcome), (TABLE.split("\n", 1)[1], "kept"))
        # The pool's name is a character longer, so its NAME column is too.
        pools = TABLE.replace("containercluster.", "containernodepool.").replace("NAME ", "NAME  ", 1)
        two = TABLE + "\n" + pools
        out, _ = ccm.kubectl_redact_output(ran, two, False, True)
        self.assertEqual(out, TABLE.split("\n", 1)[1] + "\n" + pools.split("\n", 1)[1])

    def test_output_it_cant_read_is_withheld(self):
        withheld = (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld")
        spec_column = TABLE.replace("STATUS AGE", "STARTUP", 1)
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "containerclusters"), spec_column, False), withheld)
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "containerclusters", "-o", "json"),
                                                   json.dumps(CLUSTER)[:40], False), withheld)
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "containerclusters", "-o", "yaml"),
                                                   yaml.safe_dump(CLUSTER), True), withheld)
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "containerclusters", "-o", "json"),
                                                   '{"kind": "List", "kind": "List"}', False), withheld)

    def test_names_waits_and_other_reads_pass_as_they_came(self):
        for argv, out in (
            (kubectl("get", "containerclusters", "-o", "name"), "containercluster.container.cnrm.cloud.google.com/c\n"),
            (kubectl("wait", "containercluster/c", "--for=condition=Ready"), "containercluster/c condition met\n"),
            (kubectl("get", "pods", "-o", "yaml"), yaml.safe_dump(POD)),
        ):
            got, outcome = ccm.kubectl_redact_output(argv, out, False)
            self.assertEqual(got, out)
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "pods", "-o", "yaml"), "x", True), ("x", None))


class KubectlRawTest(unittest.TestCase):
    RAW = kubectl("get", "--raw", "/apis/container.cnrm.cloud.google.com/v1beta1/containerclusters?limit=500")

    def test_a_typed_lists_items_are_its_kind_whether_or_not_they_name_it(self):
        bare = {key: value for key, value in CLUSTER.items() if key not in ("apiVersion", "kind")}
        listing = {"apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": "ContainerClusterList", "items": [bare]}
        out, outcome = ccm.kubectl_redact_output(self.RAW, json.dumps(listing), False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)

    def test_a_raw_answer_that_names_no_kind_is_withheld(self):
        self.assertEqual(ccm.kubectl_redact_output(self.RAW, json.dumps({"items": [CLUSTER]}), False),
                         (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld"))

    def test_discovery_of_the_group_passes(self):
        discovery = json.dumps({"apiVersion": "v1", "kind": "APIResourceList",
                                "groupVersion": "container.cnrm.cloud.google.com/v1beta1", "resources": []})
        argv = kubectl("get", "--raw", "/apis/container.cnrm.cloud.google.com/v1beta1")
        self.assertEqual(ccm.kubectl_redact_output(argv, discovery, False), (discovery, "kept"))


class KccHealthReadsTest(unittest.TestCase):
    """fleet-audit's Config Connector read (kcc_health.read_objects) through
    the broker's kubectl filter: none of its commands is refused or rewritten,
    discovery and the namespaces come back as they came, and a redacted page
    of clusters and node pools gives the same findings as the page itself.
    (The broker's raw-path rule refuses those pages today, before this
    filter; this holds if it ever admits them.)"""

    def setUp(self):
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts"))
        self.addCleanup(sys.path.pop, 0)
        import kcc_health

        self.kcc = kcc_health

    def objects(self):
        def unready(obj, why):
            obj = json.loads(json.dumps(obj))
            obj.setdefault("status", {})["conditions"] = [
                {"type": "Ready", "status": "False", "reason": "DependencyNotReady", "message": why}]
            return obj

        cluster = unready(CLUSTER, "waiting on a topic")
        cluster["spec"]["resourceID"] = "real-c"
        pool = unready(POOL, "waiting on the cluster")
        pool["metadata"]["namespace"] = "infra"
        pool["spec"].update(clusterRef={"name": "c"}, location="us-central1",
                            projectRef={"external": "projects/p2"})
        return {"containerclusters": [cluster], "containernodepools": [pool]}

    def read(self, filtered):
        lines = "\n".join(
            f"{plural:<20} gcp{kind.lower()}   container.cnrm.cloud.google.com/v1beta1   true   {kind}   "
            "get,list,watch   gcp"
            for plural, kind in (("containerclusters", "ContainerCluster"), ("containernodepools", "ContainerNodePool"))
        ) + "\n"
        objects = self.objects()
        seen = []

        def run(argv, *, env=None, timeout=None):
            if argv[1] == "api-resources":
                out = lines
            else:
                plural = argv[3].split("?", 1)[0].rsplit("/", 1)[-1]
                kind = {"containerclusters": "ContainerClusterList", "containernodepools": "ContainerNodePoolList"}[plural]
                out = json.dumps({"apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": kind,
                                  "metadata": {"continue": ""}, "items": objects[plural]})
            if filtered:
                self.assertIsNone(ccm.kubectl_refusal(argv), argv)
                ran, drop = ccm.kubectl_argv(argv)
                self.assertEqual((ran, drop), (argv, False))
                filtered_out, outcome = ccm.kubectl_redact_output(argv, out, False, drop)
                seen.append((argv[1], outcome))
                if argv[1] == "api-resources":
                    self.assertEqual(filtered_out, out)
                else:
                    self.assertEqual(outcome, "redacted")
                    self.assertNotIn(PLANTED, filtered_out)
                out = filtered_out
            return self.kcc.Result(0, out, "")

        import time
        from pathlib import Path

        read = self.kcc.read_objects(Path("k"), run=run, deadline=time.monotonic() + 60, workers=1,
                                     kinds=self.kcc.CONTAINER_KINDS)
        return self.kcc.read_fields(read), seen

    def test_the_redacted_read_gives_the_same_findings(self):
        plain, _ = self.read(filtered=False)
        redacted, seen = self.read(filtered=True)
        self.assertEqual(redacted, plain)
        records = plain[self.kcc.UNREADY_FIELD]
        self.assertEqual({r["kind"] for r in records}, {"ContainerCluster", "ContainerNodePool"})
        cluster = next(r for r in records if r["kind"] == "ContainerCluster")
        self.assertEqual((cluster["project"], cluster["resource"]), ("p", "real-c"))
        self.assertEqual(sorted(seen), [("api-resources", None), ("get", "redacted"), ("get", "redacted")])

    def test_the_namespace_read_passes_as_it_came(self):
        argv = ["kubectl", "get", "namespaces", "-o", "json"]
        out = json.dumps({"apiVersion": "v1", "kind": "List", "items": [
            {"apiVersion": "v1", "kind": "Namespace",
             "metadata": {"name": "infra", "annotations": {"cnrm.cloud.google.com/project-id": "p"}}}]})
        self.assertIsNone(ccm.kubectl_refusal(argv))
        self.assertEqual(ccm.kubectl_redact_output(argv, out, False), (out, None))


class KubectlReviewFixesTest(unittest.TestCase):
    def test_yaml_cut_inside_a_lists_items_is_withheld(self):
        whole = yaml.safe_dump({"apiVersion": "v1", "items": [CLUSTER, POD], "kind": "List"})
        cut = whole[:whole.index("- apiVersion: v1")]
        argv = kubectl("get", "containerclusters,pods", "-o", "yaml")
        self.assertEqual(ccm.kubectl_redact_output(argv, cut, False), (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld"))
        self.assertEqual(ccm.kubectl_redact_output(argv, whole, False)[1], "redacted")

    def test_an_all_namespaces_listing_judges_only_the_two_kinds_sections(self):
        pods = "NAMESPACE   NAME      READY   STATUS    RESTARTS   AGE\ninfra       pod/web   1/1     Running   0          5m\n"
        clusters = ("NAMESPACE   NAME                                                 AGE   READY   STATUS     STATUS AGE\n"
                    "infra       containercluster.container.cnrm.cloud.google.com/c   5d    True    UpToDate   5d\n")
        argv = kubectl("get", "all,containerclusters", "--all-namespaces", "--show-kind")
        out = pods + "\n" + clusters
        self.assertEqual(ccm.kubectl_redact_output(argv, out, False), (out, "kept"))
        bad = pods + "\n" + clusters.replace("STATUS AGE", "STARTUP", 1)
        self.assertEqual(ccm.kubectl_redact_output(argv, bad, False)[1], "withheld")

    def test_show_kind_goes_before_an_end_of_flags(self):
        self.assertEqual(ccm.kubectl_argv(kubectl("get", "--", "containerclusters"))[0],
                         kubectl("get", "--show-kind", "--", "containerclusters"))

    def test_show_kind_skips_a_flag_value_spelled_as_end_of_flags(self):
        # `-L --` takes `--` as the label column; the flags end at the next `--`, or at the end.
        self.assertEqual(ccm.kubectl_argv(kubectl("get", "containerclusters", "-L", "--"))[0],
                         kubectl("get", "containerclusters", "-L", "--", "--show-kind"))
        self.assertEqual(ccm.kubectl_argv(kubectl("get", "-L", "--", "--", "containerclusters"))[0],
                         kubectl("get", "-L", "--", "--show-kind", "--", "containerclusters"))
        self.assertEqual(ccm.kubectl_argv(kubectl("get", "--no-headers", "-L", "--", "--", "containerclusters")),
                         (kubectl("get", "-L", "--", "--show-kind", "--", "containerclusters"), True))

    def test_a_bare_equals_value_is_read_as_a_string(self):
        obj = json.loads(json.dumps(CLUSTER))
        obj["metadata"]["annotations"]["note"] = "="
        out, outcome = ccm.kubectl_redact_output(kubectl("get", "containercluster", "c", "-o", "yaml"),
                                                 yaml.safe_dump(obj).replace("note: '='", "note: ="), False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)

    def test_sort_keys_without_a_leading_dot_pass(self):
        for key in ("metadata.name", "{metadata.name}", ".metadata.creationTimestamp"):
            self.assertIsNone(ccm.kubectl_refusal(kubectl("get", "containerclusters", "--sort-by", key)), key)



class KubectlFlagWalkTest(unittest.TestCase):
    """The argv is read as pflag reads it (review round 1 on the first commit)."""

    def test_a_detached_value_spelled_like_an_output_flag_is_the_value(self):
        for argv in (
            kubectl("get", "containerclusters", "-o", "jsonpath={.spec.nodeConfig.metadata}", "-n", "-oname", "-A"),
            kubectl("get", "containerclusters", "-o", "jsonpath={.spec}", "-L", "-oname"),
            kubectl("get", "containerclusters", "-o", "jsonpath={.spec}", "--namespace", "-oname"),
            kubectl("get", "containerclusters", "-o", "jsonpath={.spec}", "-l", "--output=name"),
        ):
            self.assertEqual(ccm.kubectl_refusal(argv), ccm.REFUSED_KUBECTL_FORMAT, argv)
        for argv in (kubectl("get", "containerclusters", "-o", "yaml", "-n", "-oname", "-A"),
                     kubectl("get", "containercluster", "c", "-o", "yaml", "--ignore-not-found", "--", "-oname")):
            self.assertIsNone(ccm.kubectl_refusal(argv), argv)
            out, outcome = ccm.kubectl_redact_output(argv, yaml.safe_dump(CLUSTER), False)
            self.assertEqual(outcome, "redacted", argv)
            self.assertNotIn(PLANTED, out)

    def test_two_output_formats_and_unknown_flags_are_refused(self):
        for argv in (kubectl("get", "containerclusters", "-o", "name", "-o", "jsonpath={.spec}"),
                     kubectl("get", "containerclusters", "-oname", "--output=yaml"),
                     kubectl("get", "containerclusters", "--frobnicate", "-o", "yaml"),
                     kubectl("get", "containerclusters", "-o", "yaml", "-n")):
            self.assertEqual(ccm.kubectl_refusal(argv), ccm.REFUSED_KUBECTL_ARGUMENTS, argv)

    def test_a_no_headers_value_is_left_where_it_is(self):
        argv = kubectl("get", "containerclusters", "-L", "--no-headers")
        self.assertEqual(ccm.kubectl_argv(argv), (argv + ["--show-kind"], False))
        argv = kubectl("get", "containerclusters", "--no-headers", "-L", "--no-headers")
        self.assertEqual(ccm.kubectl_argv(argv),
                         (kubectl("get", "containerclusters", "-L", "--no-headers", "--show-kind"), True))

    def test_verbosity_is_refused_and_a_verbose_read_withheld(self):
        for words in (["-v=8"], ["-v8"], ["-v", "8"], ["--v=8"], ["--v", "9"], ["--vmodule=round_trippers=9"],
                      ["-Av8"], ["-o", "yaml", "-v9"]):
            argv = kubectl("get", "containercluster", "c", *words)
            self.assertEqual(ccm.kubectl_refusal(argv), ccm.REFUSED_KUBECTL_VERBOSITY, argv)
            self.assertEqual(ccm.kubectl_argv(argv), (argv, False))
            self.assertEqual(ccm.kubectl_redact_output(argv, yaml.safe_dump(CLUSTER), False)[1], "withheld")
        self.assertIsNone(ccm.kubectl_refusal(kubectl("get", "pods", "-v=8")))

    def test_help_passes_as_it_came(self):
        usage = "Display one or many resources.\n\nUsage:\n  kubectl get [flags]\n"
        for argv in (kubectl("describe", "containercluster", "--help"), kubectl("get", "containerclusters", "-h"),
                     kubectl("get", "containerclusters", "-o", "yaml", "--help")):
            self.assertIsNone(ccm.kubectl_refusal(argv), argv)
            self.assertEqual(ccm.kubectl_argv(argv), (argv, False))
        for argv in (kubectl("get", "containerclusters", "-h"), kubectl("get", "containerclusters", "-o", "yaml", "--help")):
            self.assertEqual(ccm.kubectl_redact_output(argv, usage, False), (usage, "kept"), argv)
        # A help flag pflag takes as another flag's value is no help.
        self.assertEqual(ccm.kubectl_refusal(kubectl("describe", "containercluster", "-n", "--help")),
                         ccm.REFUSED_KUBECTL_DESCRIBE)
        self.assertEqual(ccm.kubectl_refusal(kubectl("describe", "containercluster", "--help=false")),
                         ccm.REFUSED_KUBECTL_DESCRIBE)


# Tables printed by kubectl's own table printer (k8s.io/cli-runtime v0.37.2 printers.NewTablePrinter,
# with --show-kind as the broker runs it) from the ContainerCluster CRD's columns, with invented values:
# empty READY and STATUS cells, labels, <none>, and the padding kubectl leaves at the end of a row.
KUBECTL_PRINTER_TABLES = {
    'default': (kubectl("get", "containerclusters"), "NAME                                                             AGE   READY   STATUS               STATUS AGE\ncontainercluster.container.cnrm.cloud.google.com/prod-cluster    5d    True    UpToDate             5d\ncontainercluster.container.cnrm.cloud.google.com/c               12m   False   DependencyNotReady   3m\ncontainercluster.container.cnrm.cloud.google.com/no-status-yet   40s                                \n"),
    'all-namespaces': (kubectl("get", "containerclusters", "-A"), "NAMESPACE   NAME                                                             AGE   READY   STATUS               STATUS AGE\ninfra       containercluster.container.cnrm.cloud.google.com/prod-cluster    5d    True    UpToDate             5d\ninfra       containercluster.container.cnrm.cloud.google.com/c               12m   False   DependencyNotReady   3m\napps        containercluster.container.cnrm.cloud.google.com/no-status-yet   40s                                \n"),
    'label-column': (kubectl("get", "containerclusters", "-L", "team", "-L", "example.com/owner"), "NAME                                                             AGE   READY   STATUS               STATUS AGE   TEAM   OWNER\ncontainercluster.container.cnrm.cloud.google.com/prod-cluster    5d    True    UpToDate             5d           sre    \ncontainercluster.container.cnrm.cloud.google.com/c               12m   False   DependencyNotReady   3m                  \ncontainercluster.container.cnrm.cloud.google.com/no-status-yet   40s                                                    \n"),
    'show-labels': (kubectl("get", "containerclusters", "--show-labels"), "NAME                                                             AGE   READY   STATUS               STATUS AGE   LABELS\ncontainercluster.container.cnrm.cloud.google.com/prod-cluster    5d    True    UpToDate             5d           team=sre\ncontainercluster.container.cnrm.cloud.google.com/c               12m   False   DependencyNotReady   3m           <none>\ncontainercluster.container.cnrm.cloud.google.com/no-status-yet   40s                                             <none>\n"),
    'wide': (kubectl("get", "containerclusters", "-o", "wide"), "NAME                                                             AGE   READY   STATUS               STATUS AGE\ncontainercluster.container.cnrm.cloud.google.com/prod-cluster    5d    True    UpToDate             5d\ncontainercluster.container.cnrm.cloud.google.com/c               12m   False   DependencyNotReady   3m\ncontainercluster.container.cnrm.cloud.google.com/no-status-yet   40s                                \n"),
}


class KubectlPrinterTablesTest(unittest.TestCase):
    def test_tables_kubectls_printer_writes_pass_as_they_came(self):
        for name, (argv, table) in KUBECTL_PRINTER_TABLES.items():
            with self.subTest(name=name):
                self.assertEqual(ccm.kubectl_redact_output(argv, table, False), (table, "kept"))

    def test_a_second_word_in_a_printed_cell_is_withheld(self):
        argv, table = KUBECTL_PRINTER_TABLES["default"]
        bad = table.replace("DependencyNotReady   3m", "DependencyNotReady   3m x", 1)
        self.assertEqual(ccm.kubectl_redact_output(argv, bad, False), (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld"))


RECORD = Path(__file__).resolve().parents[3] / "k8s-api-proxy" / "pkg" / "k8sapiproxy" / "testdata" / "kcc-instance-metadata.json"
JSONPATH = "jsonpath={.items[*].metadata.name}"


def planted_object(group, kind, paths, value=PLANTED):
    """An object of kind with value at each of its metadata paths, under the key `k`."""
    obj = {"apiVersion": f"{group}/v1beta1", "kind": kind, "metadata": {"name": "o", "namespace": "infra"}}
    for path, shape in paths:
        node = obj
        steps = path.split(".")
        for step in steps[:-1]:
            if step.endswith(ccm.EACH_ITEM):
                item = {}
                node.setdefault(step[: -len(ccm.EACH_ITEM)], []).append(item)
                node = item
            else:
                node = node.setdefault(step, {})
        leaf = {ccm.SHAPE_MAP: {"k": value}, ccm.SHAPE_PAIRS: [{"key": "k", "value": value}],
                ccm.SHAPE_STRING: value, ccm.SHAPE_STRINGS: [value, value]}[shape]
        node[steps[-1]] = leaf
    return obj


class AllKindsTest(unittest.TestCase):
    """#9201: every kind in the instance metadata table, and the other kinds of their groups."""

    def test_the_tables_are_the_reviewed_record(self):
        record = json.loads(RECORD.read_text(encoding="utf-8"))
        self.assertEqual(
            ccm.METADATA_KINDS,
            {(k["group"], k["kind"]): (k["resource"], tuple((p["path"], p["shape"]) for p in k["paths"]))
             for k in record["kinds"]},
        )
        uncovered = {}
        for k in record["uncovered_kinds"]:
            uncovered.setdefault(k["group"], []).append((k["kind"], k["resource"], tuple(k["short_names"])))
        self.assertEqual({g: set(v) for g, v in ccm.UNCOVERED_KINDS.items()}, {g: set(v) for g, v in uncovered.items()})

    def test_every_word_for_every_kind_reaches_it(self):
        for (group, kind), (plural, _paths) in ccm.METADATA_KINDS.items():
            singular = kind.lower()
            for word in (kind, singular, plural, "gcp" + singular, "gcp" + plural, f"{plural}.{group}",
                         f"{singular}.v1beta1.{group}", f"{plural}.{group}/o", f"pods,{plural}", plural.upper()):
                with self.subTest(word=word):
                    self.assertTrue(ccm.reaches_by_arguments(ccm._arguments({"resourceType": word})))
                    self.assertEqual(ccm.kubectl_refusal(kubectl("get", word, "-o", JSONPATH)),
                                     ccm.REFUSED_KUBECTL_FORMAT)
            with self.subTest(raw=plural):
                self.assertTrue(ccm.kubectl_reaches(kubectl("get", "--raw", f"/apis/{group}/v1beta1/{plural}")))
                self.assertTrue(ccm.kubectl_reaches(
                    kubectl("get", "--raw", f"/apis/{group}/v1/namespaces/infra/{plural}?limit=5")))

    def test_the_other_kinds_of_the_groups_pass_by_every_name(self):
        for group, kinds in ccm.UNCOVERED_KINDS.items():
            for kind, plural, short_names in kinds:
                for word in (kind.lower(), plural, f"{plural}.{group}", f"{kind.lower()}.v1beta1.{group}/o",
                             *short_names):
                    with self.subTest(word=word):
                        self.assertFalse(ccm.reaches_by_arguments(ccm._arguments({"resourceType": word})))
                        self.assertIsNone(ccm.kubectl_refusal(kubectl("get", word, "-A", "-o", JSONPATH)))
                with self.subTest(raw=plural):
                    self.assertFalse(ccm.kubectl_reaches(
                        kubectl("get", "--raw", f"/apis/{group}/v1beta1/{plural}?limit=5")))

    def test_a_word_in_a_group_of_the_kinds_that_names_no_known_kind_reaches(self):
        for argv in (
            kubectl("get", "computenewthings.compute.cnrm.cloud.google.com", "-o", JSONPATH),
            kubectl("get", "computedisks.compute.cnrm.cloud.google.com,x.compute.cnrm.cloud.google.com"),
            kubectl("get", "--raw", "/apis/compute.cnrm.cloud.google.com/v1beta1/computenewthings"),
            # Discovery, and a dot segment kubectl cleans away before it sends the path.
            kubectl("get", "--raw", "/apis/compute.cnrm.cloud.google.com/v1beta1"),
            kubectl("get", "--raw", "/apis/compute.cnrm.cloud.google.com/v1beta1/computedisks/../computeinstances"),
            kubectl("get", "--raw", "/apis/compute.cnrm.cloud.google.com/v1beta1/./computeinstances"),
        ):
            with self.subTest(argv=argv):
                self.assertTrue(ccm.kubectl_reaches(argv))
        self.assertTrue(ccm.reaches_by_arguments(
            ccm._arguments({"resourceType": "computenewthings.compute.cnrm.cloud.google.com"})))
        doc = {"apiVersion": "compute.cnrm.cloud.google.com/v1beta1", "kind": "ComputeNewThing",
               "metadata": {"name": "o"}, "spec": {"metadata": {"k": PLANTED}}}
        self.assertEqual(
            ccm.kubectl_redact_output(kubectl("get", "computenewthings.compute.cnrm.cloud.google.com", "-o", "json"),
                                      json.dumps(doc), False),
            (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld"),
        )

    def test_every_kinds_values_are_redacted_in_yaml_and_json(self):
        for (group, kind), (plural, paths) in ccm.METADATA_KINDS.items():
            obj = planted_object(group, kind, paths)
            for output_format, text in (("yaml", yaml.safe_dump(obj)), ("json", json.dumps(obj))):
                with self.subTest(kind=kind, output_format=output_format):
                    out, outcome = ccm.kubectl_redact_output(kubectl("get", plural, "-o", output_format), text, False)
                    self.assertEqual(outcome, "redacted")
                    self.assertNotIn(PLANTED, out)
                    self.assertIn(ccm.REDACTED, out)
                    if any(shape in (ccm.SHAPE_MAP, ccm.SHAPE_PAIRS) for _path, shape in paths):
                        parsed = yaml.safe_load(out) if output_format == "yaml" else json.loads(out)
                        self.assertIn('"k"', json.dumps(parsed))

    def test_a_file_or_kustomize_source_reaches(self):
        for argv in (kubectl("get", "-f", "objects.yaml", "-o", JSONPATH),
                     kubectl("get", "--filename=objects.yaml", "-o", JSONPATH),
                     kubectl("get", "-k", "dir", "-o", JSONPATH),
                     kubectl("get", "-Af", "objects.yaml", "-o", JSONPATH)):
            with self.subTest(argv=argv):
                self.assertEqual(ccm.kubectl_refusal(argv), ccm.REFUSED_KUBECTL_FORMAT)

    def test_a_flags_value_is_not_a_resource_word(self):
        for argv in (kubectl("get", "pods", "-n", "gcp", "-o", JSONPATH),
                     kubectl("get", "pods", "--namespace", "all", "-o", JSONPATH),
                     kubectl("get", "pods", "-l", "gcp", "-o", JSONPATH),
                     kubectl("get", "pods", "-o", "jsonpath={.items[*].metadata.name} \u2192 {.kind}"),
                     kubectl("describe", "pods", "-n", "gcp")):
            with self.subTest(argv=argv):
                self.assertFalse(ccm.kubectl_reaches(argv))
                self.assertIsNone(ccm.kubectl_refusal(argv))
        argv = kubectl("get", "pods", "-n", "gcp", "--no-headers")
        self.assertEqual(ccm.kubectl_argv(argv), (argv, False))
        rows = "web-1   1/1   Running   0   1d\n"
        self.assertEqual(ccm.kubectl_redact_output(argv, rows, False, False), (rows, None))

    def test_label_columns_are_judged_after_the_printer_columns_in_order(self):
        argv = kubectl("get", "containerclusters", "-L", "team,startup", "--show-labels")
        good = ("NAME   AGE   READY   STATUS     STATUS AGE   TEAM   STARTUP   LABELS\n"
                "c      1d    True    UpToDate   1d           a      b         x=y\n")
        self.assertEqual(ccm.kubectl_redact_output(argv, good, False), (good, "kept"))
        for header, row in (
            # A printer column the CRD adds later, named like a label column.
            ("NAME   STARTUP   AGE   READY   STATUS     STATUS AGE   TEAM   STARTUP   LABELS",
             "c      v         1d    True    UpToDate   1d           a      b         x=y"),
            ("NAME   AGE   READY   STATUS     STATUS AGE   STARTUP   TEAM   LABELS",
             "c      1d    True    UpToDate   1d           b         a      x=y"),
            ("NAME   AGE   READY   STATUS     STATUS AGE   TEAM   STARTUP   STARTUP   LABELS",
             "c      1d    True    UpToDate   1d           a      b         v         x=y"),
            ("NAME   AGE   READY   STATUS     STATUS AGE   LABELS   TEAM   STARTUP",
             "c      1d    True    UpToDate   1d           x=y      a      b"),
        ):
            with self.subTest(header=header):
                self.assertEqual(ccm.kubectl_redact_output(argv, f"{header}\n{row}\n", False),
                                 (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld"))
        age = kubectl("get", "containerclusters", "-L", "age")
        table = ("NAME   AGE   READY   STATUS     STATUS AGE   AGE\n"
                 "c      1d    True    UpToDate   1d           x\n")
        self.assertEqual(ccm.kubectl_redact_output(age, table, False), (table, "kept"))

    def test_json_or_yaml_naming_a_group_is_redacted_whatever_the_word(self):
        obj = planted_object(*next(iter(ccm.METADATA_KINDS.items()))[0],
                             next(iter(ccm.METADATA_KINDS.values()))[1])
        for output_format, text in (("yaml", yaml.safe_dump(obj)), ("json", json.dumps(obj))):
            for argv in (kubectl("get", "ccx", "-o", output_format),
                         kubectl("wait", "ccx/o", "--for=condition=Ready", "-o", output_format)):
                with self.subTest(argv=argv):
                    self.assertFalse(ccm.kubectl_reaches(argv))
                    out, outcome = ccm.kubectl_redact_output(argv, text, False)
                    self.assertEqual(outcome, "redacted")
                    self.assertNotIn(PLANTED, out)
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "ccx", "-o", "yaml"), "x: [\n", True),
                         ("x: [\n", None))
        pods = yaml.safe_dump(POD)
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "pods", "-o", "yaml"), pods, False), (pods, None))
        crd = yaml.safe_dump({"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
                              "metadata": {"name": "computeinstances.compute.cnrm.cloud.google.com"}})
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "crd", "-o", "yaml"), crd, False), (crd, "kept"))
        self.assertEqual(
            ccm.kubectl_redact_output(kubectl("get", "crd", "-o", "yaml"), crd.replace("kind:", "kind: ["), False),
            (ccm.WITHHELD_KUBECTL_GROUP_OUTPUT, "withheld"),
        )

    def test_a_withheld_read_that_only_names_a_group_says_so(self):
        broken = json.dumps(CLUSTER)[:-1]
        for argv, note in (
            (kubectl("get", "containerclusters", "-o", "json"), ccm.WITHHELD_KUBECTL_OUTPUT),
            (kubectl("get", "ccx", "-o", "json"), ccm.WITHHELD_KUBECTL_GROUP_OUTPUT),
            (kubectl("get", "--raw", "/apis/example.com/v1/things"), ccm.WITHHELD_KUBECTL_GROUP_OUTPUT),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(ccm.kubectl_redact_output(argv, broken, False), (note, "withheld"))
                self.assertEqual(ccm.kubectl_redact_output(argv, json.dumps(CLUSTER), True), (note, "withheld"))
        self.assertNotEqual(ccm.WITHHELD_KUBECTL_OUTPUT, ccm.WITHHELD_KUBECTL_GROUP_OUTPUT)

    def test_a_scalar_shaped_like_a_date_or_number_that_isnt_one_is_a_string(self):
        argv = kubectl("get", "ccx", "-o", "yaml")
        self.assertFalse(ccm.kubectl_reaches(argv))
        for scalar in ("2001-99-99", "0b_", "0x_", "-0b_"):
            with self.subTest(scalar=scalar):
                kept = yaml.safe_dump(GROUP_CRD).replace("metadata:\n", f"metadata:\n  note: {scalar}\n", 1)
                self.assertIn(f"note: {scalar}\n", kept)
                self.assertEqual(ccm.kubectl_redact_output(argv, kept, False), (kept, "kept"))
        numbers = yaml.safe_dump(GROUP_CRD).replace("metadata:\n", "metadata:\n  a: 0x1f\n  b: 1_000\n", 1)
        self.assertEqual(ccm.kubectl_redact_output(argv, numbers, False), (numbers, "kept"))
        self.assertEqual(ccm._parsed_documents(numbers, "yaml")[0]["metadata"]["a"], 31)  # noqa: SLF001 - the reader under test
        planted = yaml.safe_dump(CLUSTER).replace("metadata:\n", "metadata:\n  note: 2001-99-99\n  day: 2001-02-03\n", 1)
        out, outcome = ccm.kubectl_redact_output(argv, planted, False)
        self.assertEqual(outcome, "redacted")
        self.assertNotIn(PLANTED, out)
        self.assertEqual(yaml.safe_load(out)["metadata"]["note"], "2001-99-99")
        self.assertEqual(yaml.safe_load(out)["metadata"]["day"], datetime.date(2001, 2, 3))

    def test_a_list_of_scripts_is_replaced_item_by_item_and_any_other_item_withheld(self):
        group, kind = "hypercomputecluster.cnrm.cloud.google.com", "HypercomputeClusterCluster"
        argv = kubectl("get", "hypercomputeclusterclusters", "-o", "json")
        obj = {"apiVersion": f"{group}/v1alpha1", "kind": kind, "metadata": {"name": "c"},
               "spec": {"orchestrator": {"slurm": {"prologBashScripts": [PLANTED, PLANTED], "epilogBashScripts": []}}}}
        out, outcome = ccm.kubectl_redact_output(argv, json.dumps(obj), False)
        self.assertEqual("redacted", outcome)
        self.assertEqual([ccm.REDACTED, ccm.REDACTED], json.loads(out)["spec"]["orchestrator"]["slurm"]["prologBashScripts"])
        for bad in ([PLANTED, {"script": PLANTED}], [None], PLANTED):
            obj["spec"]["orchestrator"]["slurm"]["prologBashScripts"] = bad
            with self.subTest(bad=bad):
                self.assertEqual(ccm.kubectl_redact_output(argv, json.dumps(obj), False),
                                 (ccm.WITHHELD_KUBECTL_OUTPUT, "withheld"))

    def test_a_bare_merge_key_value_is_read_as_a_string(self):
        out = ("apiVersion: v1\nkind: List\nitems:\n- apiVersion: v1\n  kind: Pod\n  metadata:\n"
               "    name: web\n    annotations:\n      example.com/note: <<\n")
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "all", "-o", "yaml"), out, False), (out, "kept"))


class SecondReviewFixesTest(unittest.TestCase):
    def test_a_raw_read_outside_the_api_passes_as_it_came(self):
        metrics = ('# TYPE apiserver_request_total counter\n'
                   'apiserver_request_total{group="compute.cnrm.cloud.google.com",resource="computeinstances"} 3\n')
        self.assertEqual(ccm.kubectl_redact_output(kubectl("get", "--raw", "/metrics"), metrics, False), (metrics, None))
        # A raw read under the API that names a group is still read as JSON.
        api = kubectl("get", "--raw", "/api/v1/namespaces/default/configmaps")
        self.assertEqual(ccm.kubectl_redact_output(api, metrics, False)[1], "withheld")

    def test_an_mcp_yaml_reply_with_a_document_that_names_no_kind_is_refused(self):
        item = {"apiVersion": "compute.cnrm.cloud.google.com/v1beta1", "kind": "ComputeInstance",
                "metadata": {"name": "vm"}, "spec": {"metadataStartupScript": PLANTED}}
        for doc in ({"apiVersion": "v1", "items": [item]}, {"items": [item]}):
            with self.subTest(doc=doc):
                body = reply({"output": yaml.safe_dump(doc)})
                self.assertIsNone(ccm.redact_reply("gke", call(resourceType="computeinstances", outputFormat="yaml"), body))

    def test_a_table_row_of_an_unknown_kind_in_a_group_of_the_kinds_is_judged(self):
        argv = kubectl("get", "computefuture.compute.cnrm.cloud.google.com", "--show-kind")
        bad = "NAME                                              STARTUP\ncomputefuture.compute.cnrm.cloud.google.com/x   " + PLANTED + "\n"
        self.assertEqual(ccm.kubectl_redact_output(argv, bad, False)[1], "withheld")
        # A reviewed other kind of the group still passes as it came.
        other = kubectl("get", "computenetworks,computeinstances", "--show-kind")
        net = "NAME                                             AGE\ncomputenetwork.compute.cnrm.cloud.google.com/n   5d\n"
        self.assertEqual(ccm.kubectl_redact_output(other, net, False), (net, "kept"))


class ThirdReviewFixesTest(unittest.TestCase):
    """Review of #9623 (Fuxiao-Gao): each part a test now holds."""

    INSTANCE = {"apiVersion": "compute.cnrm.cloud.google.com/v1beta1", "kind": "ComputeInstance",
                "metadata": {"name": "vm"}}

    def test_a_shape_of_the_wrong_type_is_unreadable(self):
        tpu = {"apiVersion": "tpu.cnrm.cloud.google.com/v1alpha1", "kind": "TPUQueuedResource",
               "metadata": {"name": "q"}, "spec": {"tpu": {"nodeSpec": {"node": {"metadata": {"k": PLANTED}}}}}}
        for doc in (
            dict(self.INSTANCE, spec={"metadata": {"k": PLANTED}}),
            dict(self.INSTANCE, spec={"metadata": [{"key": "k", "value": PLANTED, "note": PLANTED}]}),
            tpu,
        ):
            with self.subTest(doc=doc):
                with self.assertRaises(ccm.Unreadable):
                    ccm.redact_document(json.loads(json.dumps(doc)))

    def test_the_short_names_of_the_other_kinds_dont_reach(self):
        for word in ("gcpcomputenetwork", "gcpcomputedisks"):
            with self.subTest(word=word):
                self.assertFalse(ccm.reaches_by_arguments(ccm._arguments({"resourceType": word})))
                self.assertFalse(ccm.kubectl_reaches(kubectl("get", word)))

    def test_a_raw_value_that_isnt_a_path_from_the_root_reaches_and_is_read(self):
        page = json.dumps({"apiVersion": "compute.cnrm.cloud.google.com/v1beta1", "kind": "ComputeInstanceList",
                           "items": [dict(self.INSTANCE, spec={"metadataStartupScript": PLANTED})]})
        argv = kubectl("get", "--raw", "computenetworks.x:/apis/compute.cnrm.cloud.google.com/v1beta1/computeinstances")
        self.assertTrue(ccm.kubectl_reaches(argv))
        out, outcome = ccm.kubectl_redact_output(argv, page, False)
        self.assertIn(outcome, ("redacted", "withheld"))
        self.assertNotIn(PLANTED, out)

    def test_output_of_an_argv_whose_flags_cant_be_read_is_read(self):
        page = json.dumps({"apiVersion": "compute.cnrm.cloud.google.com/v1beta1", "kind": "ComputeInstanceList",
                           "items": [dict(self.INSTANCE, spec={"metadataStartupScript": PLANTED})]})
        argv = kubectl("get", "-A=false", "--raw=/apis/compute.cnrm.cloud.google.com/v1beta1/computeinstances?limit=500")
        with self.assertRaises(ccm.Unreadable):
            ccm.KubectlFlags(argv)
        out, outcome = ccm.kubectl_redact_output(argv, page, False)
        self.assertIsNotNone(outcome)
        self.assertNotIn(PLANTED, out)

if __name__ == "__main__":
    unittest.main()
