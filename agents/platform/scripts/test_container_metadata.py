"""container_metadata: node metadata values never come back from a GKE cluster
or node-pool read, through gcloud or the gke MCP server."""

import json
import pathlib
import re
import unittest

import container_metadata
import instance_metadata
import mcp_policy
from container_metadata import (
    REDACTED,
    RULE_NODE_METADATA_FORMAT,
    check_argv,
    forced_json,
    output_format,
    redact_mcp_reply,
    redact_output,
    redact_stderr,
    redact_tree,
)

DESCRIBE = ["gcloud", "container", "clusters", "describe", "c", "--location=us-central1"]
LIST = ["gcloud", "container", "clusters", "list"]
POOL_DESCRIBE = ["gcloud", "container", "node-pools", "describe", "p", "--cluster=c", "--location=us-central1"]
POOL_LIST = ["gcloud", "container", "node-pools", "list", "--cluster=c", "--location=us-central1"]
READS = (DESCRIBE, LIST, POOL_DESCRIBE, POOL_LIST)

PLANTED = "planted-node-metadata-value"
CLUSTER = {
    "name": "c",
    "status": "RUNNING",
    "nodeConfig": {"machineType": "e2-medium", "metadata": {"disable-legacy-endpoints": "true", "k": PLANTED}},
    "nodePools": [
        {"name": "p", "version": "1.33", "config": {"machineType": "e2-medium", "metadata": {"k": PLANTED}}},
    ],
}
POOL = {"name": "p", "config": {"diskSizeGb": 100, "metadata": {"k": PLANTED, "flag": True}}}


def refused(argv):
    try:
        check_argv(argv)
    except instance_metadata.MetadataRefusal as exc:
        return exc.rule
    return None


class CheckArgvTest(unittest.TestCase):
    def test_a_format_that_misses_metadata_passes(self):
        for fmt in (
            "value(status)",
            "value(currentMasterVersion)",
            "table(name, currentMasterVersion, nodePools[].version)",
            "value(networkConfig.datapathProvider,networkPolicy.enabled)",
            "table(nodePools[0].config.machineType)",
            "csv(name,location)",
            "json",
            "json(name,nodePools)",
            "json(autopilot,networkConfig.dnsConfig,addonsConfig.dnsCacheConfig)",
            "yaml(id,name,location,currentMasterVersion)",
            "yaml",
        ):
            for argv in READS:
                with self.subTest(fmt=fmt, argv=argv[2:4]):
                    self.assertIsNone(refused(argv + [f"--format={fmt}"]))

    def test_a_keyed_format_reaching_metadata_is_refused_in_either_spelling(self):
        for key in (
            "config.metadata",
            "node_config.metadata",
            "nodeConfig.metadata",
            "node_pools[].config.metadata",
            "nodePools[0].config.metadata",
            "config.metadata.k",
            "nodeConfig.metadata.k",
            "node_config.metadata.some_key",
            "anything.metadata",
            "metadata",
            # gcloud retries a key it can't find camelCased and lowercased.
            "nodeConfig.METADATA",
            "nodeConfig.Metadata",
            "nodeConfig.metadata_",
            "node__config.metadata_",
            "nodePools[].config.metadata_.k",
            "NODECONFIG.METADATA",
        ):
            with self.subTest(key=key):
                self.assertEqual(RULE_NODE_METADATA_FORMAT, refused(DESCRIBE + [f"--format=value({key})"]))

    def test_a_keyed_format_naming_an_ancestor_of_metadata_is_refused(self):
        for key in ("nodePools.name.pool1.config", "nodePools.status.RUNNING", "nodePools.name.p",
                    "node_pools.x.y.config.machineType",
                    "config", "nodeConfig", "node_config", "nodePools", "node_pools[]", "nodePools[].config",
                    "nodePools[2].config", "node_pools[].config", "CONFIG", "node__pools", "node_Pools",
                    "nodePools[0].CONFIG", "Config_"):
            for fmt in ("value", "table", "csv"):
                with self.subTest(key=key, fmt=fmt):
                    self.assertEqual(RULE_NODE_METADATA_FORMAT, refused(DESCRIBE + [f"--format={fmt}({key})"]))

    def test_a_key_that_is_not_plain_is_refused(self):
        for key in (
            "name.basename()",
            "name:label=NAME",
            "name:sort=1",
            "'name'",
            '"name"',
            "na\\me",
            "nodePools[1:2].name",
            "nodePools[-1].name",
            "nodePools.*.name",
            "",
        ):
            for fmt in ("value", "json", "yaml"):
                with self.subTest(key=key, fmt=fmt):
                    self.assertEqual(RULE_NODE_METADATA_FORMAT, refused(DESCRIBE + [f"--format={fmt}({key})"]))

    def test_another_format_or_a_bare_keyed_one_is_refused(self):
        for fmt in ("flattened", "default", "config", "text", "object", "list", "multi(a:value(name))",
                    "value", "table", "csv", "table[box](name)", "value(name) json", "json(name)(status)"):
            with self.subTest(fmt=fmt):
                self.assertEqual(RULE_NODE_METADATA_FORMAT, refused(LIST + [f"--format={fmt}"]))

    def test_a_quoted_or_indexed_filter_is_refused(self):
        # Outside FILTER_CHARS: use --format=json and filter the JSON instead.
        for text in ('name="a b"', "name='a'", "nodePools[].version:1.33*"):
            with self.subTest(text=text):
                with self.assertRaises(instance_metadata.MetadataRefusal):
                    container_metadata.check_filter_characters(DESCRIBE + [f"--filter={text}"])

    def test_a_filter_on_keys_that_miss_metadata_passes(self):
        for text in (
            "name=foo",
            "name=foo AND status:RUNNING",
            "status=RUNNING OR status=PROVISIONING",
            "NOT status=STOPPING",
            "-status=STOPPING",
            "(name=a OR name=b) AND location:us-*",
            "currentMasterVersion>=1.30",
            "name:(a b c)",
            "resourceLabels:prod",
        ):
            with self.subTest(text=text):
                self.assertIsNone(refused(LIST + [f"--filter={text}"]))

    def test_a_filter_reaching_metadata_or_unreadable_is_refused(self):
        for text in (
            "nodePools.config.metadata.k:v",
            "node_pools.config.metadata.k=v",
            "config.metadata.k=v",
            "nodeConfig:*",
            "nodePools.config:v",
            "nodePools:v",
            "metadata:v",
            "v",
            "name=a AND v",
            "(name=a",
            "name=a)",
            "name=",
            "name=a AND",
            "name.basename()=a",
            "name=a OR -",
        ):
            with self.subTest(text=text):
                self.assertEqual(RULE_NODE_METADATA_FORMAT, refused(LIST + [f"--filter={text}"]))

    def test_a_sort_or_flatten_reaching_metadata_is_refused(self):
        self.assertIsNone(refused(LIST + ["--sort-by=~name,location"]))
        self.assertIsNone(refused(LIST + ["--flatten=nodePools[].version"]))
        for flag in ("--sort-by", "--flatten"):
            for key in ("nodeConfig.metadata.k", "~config", "nodePools", "node_pools[].config", "name.x()"):
                with self.subTest(flag=flag, key=key):
                    self.assertEqual(RULE_NODE_METADATA_FORMAT, refused(LIST + [f"{flag}={key}"]))

    def test_another_command_or_a_help_query_passes(self):
        for argv in (
            ["gcloud", "container", "operations", "list", "--format=value(config)"],
            ["gcloud", "compute", "instances", "list", "--format=value(name)"],
            DESCRIBE + ["--help", "--format=value(config)"],
            ["kubectl", "get", "nodes", "-o", "yaml"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(refused(argv))


REPO = pathlib.Path(__file__).resolve().parents[3]
SITE_READ = re.compile(r"container\s+(clusters|node-pools)\s+(describe|list)\b")
SITE_FLAG = re.compile(r"""(--format|--filter|--sort-by|--flatten)(?:=|\s+)("([^"]*)"|'([^']*)'|([^\s"'`\\]+))""")
SITE_END = re.compile(r"gcloud\s|`\s*$|\|\s|;\s|&&")


def shipped_call_sites():
    """(file, line, read words, flag, value) for every --format, --filter,
    --sort-by or --flatten a shipped file under agents/ passes to a cluster or
    node-pool read: the command's line and the next three, up to the next
    command."""
    sites = []
    for path in sorted((REPO / "agents").rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.name.startswith("test_"):
            continue
        if path.suffix in (".pyc", ".png", ".jpg", ".gz"):
            continue
        lines = path.read_text(encoding="utf-8", errors="ignore").split("\n")
        for number, line in enumerate(lines):
            read = SITE_READ.search(line)
            if read is None:
                continue
            window = " ".join(part.rstrip("\\") for part in lines[number:number + 4])
            window = window[window.find(read.group(0)) + len(read.group(0)):]
            end = SITE_END.search(window)
            window = window if end is None else window[:end.start()]
            for flag in SITE_FLAG.finditer(window):
                value = next(group for group in flag.groups()[2:] if group is not None)
                if flag.group(5) is not None and value.count(")") > value.count("("):
                    value = value[: len(value) - (value.count(")") - value.count("("))]
                sites.append((path.relative_to(REPO), number + 1, read.groups(), flag.group(1), value))
    return sites


class ShippedCallSitesTest(unittest.TestCase):
    """Every format, filter, sort and flatten a shipped file passes to these
    reads passes check_argv, so a call site with a key off ALLOWED_KEYS fails
    here and the key is added on purpose."""


    def test_every_shipped_filter_is_held_to_the_filter_characters(self):
        filters = [value for *_, flag, value in shipped_call_sites() if flag == "--filter"]
        for value in filters:
            with self.subTest(value=value):
                self.assertLessEqual(set(value), container_metadata.FILTER_CHARS)
        # A quote, a backslash or any other character gcloud's filter grammar
        # gives a meaning to is refused, wherever it sits.
        for character in "\"'\\`$^[]{};|&#%@?/+\t\n":
            with self.subTest(character=character):
                self.assertNotIn(character, container_metadata.FILTER_CHARS)
                with self.assertRaises(instance_metadata.MetadataRefusal):
                    container_metadata.check_filter_characters(DESCRIBE + [f"--filter=name=a{character}b"])
        check_argv(DESCRIBE + ["--filter=name:prod* AND status=RUNNING"])
    def test_every_shipped_call_site_passes(self):
        sites = shipped_call_sites()
        # A scan that finds nothing proves nothing.
        self.assertGreater(len(sites), 50, sites)
        for path, number, (noun, verb), flag, value in sites:
            with self.subTest(site=f"{path}:{number}", flag=flag, value=value):
                self.assertIsNone(refused(["gcloud", "container", noun, verb, "x", f"{flag}={value}"]))

    def test_the_refusal_names_json(self):
        with self.assertRaises(instance_metadata.MetadataRefusal) as caught:
            check_argv(DESCRIBE + ["--format=value(nodePools.name.p.config)"])
        self.assertIn("--format=json", str(caught.exception))

    def test_an_unlisted_key_is_refused(self):
        for key in ("nodeConfig.machineType", "nodePools.name.pool1.config", "nodePools.name.pool1",
                    "nodePools[].config", "addonsConfig", "resourceLabels.env", "name.x"):
            with self.subTest(key=key):
                self.assertEqual(RULE_NODE_METADATA_FORMAT, refused(DESCRIBE + [f"--format=value({key})"]))


class ForcedJsonTest(unittest.TestCase):
    def test_a_describe_with_no_format_gets_json(self):
        for argv in (DESCRIBE, POOL_DESCRIBE):
            with self.subTest(argv=argv[2:4]):
                self.assertEqual(["gcloud", "--format=json"] + argv[1:], forced_json(argv))
                self.assertEqual("json", output_format(forced_json(argv)))

    def test_a_lists_default_table_passes_as_it_is(self):
        # The default table's columns carry no metadata. If gcloud changes
        # them, this pin is where it shows.
        self.assertEqual((container_metadata.CLUSTER_LIST, container_metadata.NODE_POOL_LIST),
                         container_metadata.DEFAULT_TABLE_READS)
        for argv in (LIST, POOL_LIST):
            with self.subTest(argv=argv[2:4]):
                self.assertEqual(argv, forced_json(argv))
                self.assertIsNone(output_format(argv))
                self.assertIsNone(refused(argv))

    def test_a_yaml_format_becomes_the_same_json(self):
        self.assertEqual(
            ["gcloud", "--format=json(name, nodePools)"] + DESCRIBE[1:],
            forced_json(DESCRIBE + ["--format", "yaml(name, nodePools)"]),
        )
        self.assertEqual(["gcloud", "--format=json"] + LIST[1:], forced_json(LIST + ["--format=yaml"]))

    def test_a_json_or_keyed_format_is_left_as_it_is(self):
        for fmt in ("json", "json(name,nodePools)", "value(status)"):
            argv = DESCRIBE + [f"--format={fmt}"]
            with self.subTest(fmt=fmt):
                self.assertEqual(argv, forced_json(argv))
        self.assertEqual("json", output_format(DESCRIBE + ["--format=json(name)"]))
        self.assertIsNone(output_format(DESCRIBE + ["--format=value(status)"]))

    def test_another_command_is_left_as_it_is(self):
        argv = ["gcloud", "container", "operations", "list"]
        self.assertEqual(argv, forced_json(argv))


class RedactTest(unittest.TestCase):
    def test_every_metadata_value_goes_and_the_keys_stay(self):
        out, count = redact_output(DESCRIBE + ["--format=json"], json.dumps(CLUSTER), False)
        self.assertNotIn(PLANTED, out)
        self.assertEqual(3, count)
        parsed = json.loads(out)
        self.assertEqual({"disable-legacy-endpoints": REDACTED, "k": REDACTED}, parsed["nodeConfig"]["metadata"])
        self.assertEqual({"k": REDACTED}, parsed["nodePools"][0]["config"]["metadata"])
        self.assertEqual("e2-medium", parsed["nodeConfig"]["machineType"])

    def test_a_metadata_map_at_an_unexpected_depth_goes_too(self):
        tree = {"a": [{"b": {"c": {"metadata": {"deep": PLANTED, "nested": {"x": PLANTED}, "list": [PLANTED]}}}}]}
        redacted, count = redact_tree(tree)
        self.assertNotIn(PLANTED, json.dumps(redacted))
        self.assertEqual(3, count)
        self.assertEqual({"deep", "nested", "list"}, set(redacted["a"][0]["b"]["c"]["metadata"]))

    def test_a_metadata_value_of_another_shape_goes_whole(self):
        for value in (PLANTED, [PLANTED], json.dumps({"k": PLANTED})):
            with self.subTest(value=value):
                redacted, count = redact_tree({"metadata": value})
                self.assertNotIn(PLANTED, json.dumps(redacted))
                self.assertGreaterEqual(count, 1)

    def test_a_list_of_clusters_and_a_pool_are_redacted(self):
        out, _ = redact_output(LIST + ["--format=json"], json.dumps([CLUSTER, CLUSTER]), False)
        self.assertNotIn(PLANTED, out)
        out, _ = redact_output(forced_json(POOL_DESCRIBE), json.dumps(POOL), False)
        self.assertNotIn(PLANTED, out)
        self.assertIs(True, json.loads(out)["config"]["metadata"]["flag"])

    def test_cut_or_unparsed_output_is_withheld(self):
        argv = DESCRIBE + ["--format=json"]
        out, count = redact_output(argv, json.dumps(CLUSTER)[:40], False)
        self.assertNotIn(PLANTED, out)
        self.assertEqual(1, count)
        out, count = redact_output(argv, json.dumps(CLUSTER), True)
        self.assertNotIn(PLANTED, out)
        self.assertEqual(1, count)

    def test_output_with_no_metadata_is_unchanged(self):
        text = json.dumps({"name": "c"})
        self.assertEqual((text, 0), redact_output(DESCRIBE + ["--format=json"], text, False))

    def test_unparsed_formats_and_other_commands_are_unchanged(self):
        for argv in (LIST, DESCRIBE + ["--format=value(status)"], ["gcloud", "container", "operations", "list"]):
            with self.subTest(argv=argv):
                self.assertEqual(("x\n", 0), redact_output(argv, "x\n", False))

    def test_stderr_other_than_gclouds_errors_is_withheld(self):
        kept = "ERROR: (gcloud.container.clusters.describe) ResponseError: code=404, message=Not found\n"
        self.assertEqual((kept, 0), redact_stderr(DESCRIBE, kept))
        self.assertEqual((kept, 0), redact_stderr(LIST, kept))
        out, count = redact_stderr(DESCRIBE, f"ERROR: gcloud crashed: metadata {{'k': '{PLANTED}'}}\n")
        self.assertEqual((container_metadata.WITHHELD_STDERR, 1), (out, count))
        other = ["gcloud", "container", "operations", "list"]
        self.assertEqual((PLANTED, 0), redact_stderr(other, PLANTED))


def _reply(document, structured=True, as_strings=False):
    items = document
    if as_strings and isinstance(document, dict):
        items = {k: [json.dumps(i) for i in v] if isinstance(v, list) else v for k, v in document.items()}
    result = {"content": [{"type": "text", "text": json.dumps(items)}]}
    if structured:
        result["structuredContent"] = document
    return json.dumps({"jsonrpc": "2.0", "id": 7, "result": result}).encode()


class McpReplyTest(unittest.TestCase):
    def test_both_carriers_lose_the_values(self):
        for document in (CLUSTER, POOL, {"clusters": [CLUSTER]}, {"nodePools": [POOL]}):
            for as_strings in (False, True):
                with self.subTest(document=list(document)[:1], as_strings=as_strings):
                    out = redact_mcp_reply(_reply(document, as_strings=as_strings))
                    self.assertIsNotNone(out)
                    body, count = out
                    self.assertNotIn(PLANTED.encode(), body)
                    self.assertGreater(count, 0)
                    message = json.loads(body)
                    self.assertEqual(7, message["id"])

    def test_the_documented_output_schemas_lose_the_values(self):
        # The gke server's reference (docs.cloud.google.com/kubernetes-engine/
        # docs/reference/mcp/tools_list/<tool>) gives each tool's output as an
        # object whose resource field is a string holding the resource's JSON:
        # MCPGetClusterResponse {cluster, errors[]}, MCPGetNodePoolResponse
        # {nodePool, errors[]}, MCPListClustersResponse {clusters[], errors[]},
        # MCPListNodePoolsResponse {nodePools[], errors[]}.
        for document in (
            {"cluster": json.dumps(CLUSTER), "errors": []},
            {"nodePool": json.dumps(POOL), "errors": []},
            {"clusters": [json.dumps(CLUSTER)], "errors": []},
            {"nodePools": [json.dumps(POOL)], "errors": []},
            {"clusters": [json.dumps({"clusters": [CLUSTER]})], "errors": []},
        ):
            with self.subTest(document=list(document)[0]):
                body, count = redact_mcp_reply(_reply(document))
                self.assertNotIn(PLANTED.encode(), body)
                self.assertGreater(count, 0)
                text = json.loads(json.loads(body)["result"]["content"][0]["text"])
                self.assertEqual(set(document), set(text))

    def test_structured_content_and_any_other_result_field_lose_the_values(self):
        for result in (
            {"structuredContent": {"clusters": [CLUSTER]}},
            {"structuredContent": {"cluster": json.dumps(CLUSTER)}},
            {"content": [], "somethingAddedLater": {"nodePool": json.dumps(POOL)}},
            {"content": [{"type": "text", "text": json.dumps({"name": "c"})}], "extra": [CLUSTER]},
        ):
            with self.subTest(fields=sorted(result)):
                body, count = redact_mcp_reply(json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode())
                self.assertNotIn(PLANTED.encode(), body)
                self.assertGreater(count, 0)

    def test_an_unreadable_reply_is_refused(self):
        for body in (
            b"not json",
            b"[]",
            json.dumps({"result": {"content": [{"type": "text", "text": f"metadata k={PLANTED}"}]}}).encode(),
            json.dumps({"result": {"content": [{"type": "image", "data": "x"}]}}).encode(),
            json.dumps({"result": {"content": "x"}}).encode(),
            json.dumps({"result": "x"}).encode(),
        ):
            with self.subTest(body=body[:40]):
                self.assertIsNone(redact_mcp_reply(body))

    def test_a_repeated_key_is_unreadable(self):
        repeated = '{"metadata":{"k":"%s"},"metadata":null}' % PLANTED
        self.assertIsNone(redact_mcp_reply(_reply({"cluster": "x"})[:0] or json.dumps(
            {"result": {"content": [{"type": "text", "text": repeated}]}}).encode()))
        self.assertIsNone(redact_mcp_reply(b'{"result":{},"result":{}}'))
        out, count = redact_tree({"cluster": repeated})
        self.assertEqual(({"cluster": REDACTED}, 1), (out, count))
        out, count = redact_output(DESCRIBE + ["--format=json"], repeated, False)
        self.assertNotIn(PLANTED, out)

    def test_a_string_that_quotes_metadata_any_way_loses_it(self):
        inner = json.dumps({"nodeConfig": {"metadata": {"k": PLANTED}}})
        for value in (
            json.dumps(inner),
            json.dumps(json.dumps(inner)),
            json.dumps([json.loads(inner)]),
            f"failed: {inner}",
            json.dumps(inner).replace("{", "\\u007b"),
            "x" + json.dumps(inner).replace("{", "\\u007B"),
        ):
            with self.subTest(value=value[:30]):
                out, count = redact_tree({"detail": value})
                self.assertGreaterEqual(count, 1)
                self.assertNotIn(PLANTED, json.dumps(out))
        for result in (
            {"structuredContent": {"cluster": json.dumps(inner)}},
            {"structuredContent": {"detail": f"at {inner}"}},
            {"content": [{"type": "text", "text": json.dumps(inner)}]},
            {"content": [{"type": "text", "text": "{}", "annotations": {"note": inner}}]},
        ):
            with self.subTest(result=str(result)[:40]):
                out = redact_mcp_reply(json.dumps({"result": result}).encode())
                self.assertIsNotNone(out)
                self.assertNotIn(PLANTED.encode(), out[0])
        # Free text with no object in it passes.
        self.assertEqual(({"detail": "a [b] c"}, 0), redact_tree({"detail": "a [b] c"}))

    def test_a_yaml_rendering_a_sibling_field_and_an_empty_list(self):
        yaml_text = "name: c\nnodeConfig:\n  metadata:\n    k: %s\n" % PLANTED
        for message in ({"result": {"content": [{"type": "text", "text": json.dumps({"cluster": yaml_text})}]}},
                        {"result": {"content": []}, "extra": {"metadata": {"k": PLANTED}}},
                        {"result": {"isError": True, "content": [{"type": "text", "text": yaml_text}]}},
                        {"result": {"isError": True, "content": [{"type": "text", "text": "not found",
                                                                   "_meta": {"metadata": {"k": PLANTED}}}]}}):
            with self.subTest(message=str(message)[:40]):
                out = redact_mcp_reply(json.dumps(message).encode())
                self.assertIsNotNone(out)
                self.assertNotIn(PLANTED.encode(), out[0])
        listing = ["gcloud", "container", "clusters", "list"]
        self.assertEqual(("Listed 0 items.\n", 0), container_metadata.redact_stderr(listing, "Listed 0 items.\n"))

    def test_a_lone_surrogate_is_written_back_escaped(self):
        body = b'{"result":{"content":[{"type":"text","text":"{\\"metadata\\":{\\"k\\":\\"\\ud800x\\"}}"}]}}'
        out, count = redact_mcp_reply(body)
        self.assertEqual(1, count)
        out.decode("ascii")

    def test_an_error_reply_is_walked_and_never_refused(self):
        carried = json.dumps({"nodeConfig": {"metadata": {"k": PLANTED}}})
        for message in (
            {"result": {"isError": True, "content": [{"type": "text", "text": carried}]}},
            {"result": {"isError": True, "content": [{"type": "text", "text": "not found"}, {"type": "text", "text": carried}]}},
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x", "data": json.loads(carried)}},
            {"result": {"isError": True, "content": [{"type": "text", "text": f"failed: {carried}"}]}},
            {"result": {"isError": True, "content": [{"type": "resource", "resource": {"text": carried}}]}},
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": f"failed: {carried}"}},
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x", "data": {"detail": f"at {carried}"}}},
            {"result": {"isError": True, "content": [], "structuredContent": {"detail": f"at {carried}"}}},
        ):
            with self.subTest(message=str(message)[:40]):
                out = redact_mcp_reply(json.dumps(message).encode())
                self.assertIsNotNone(out)
                self.assertNotIn(PLANTED.encode(), out[0])

    def test_an_error_or_a_reply_with_no_metadata_passes(self):
        for body in (
            json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x"}}).encode(),
            json.dumps({"result": {"isError": True, "content": [{"type": "text", "text": "not found"}]}}).encode(),
            _reply({"name": "c"}),
        ):
            with self.subTest(body=body[:40]):
                self.assertEqual((body, 0), redact_mcp_reply(body))

    def test_the_tools_are_the_gke_reads_that_carry_node_config(self):
        self.assertLessEqual(container_metadata.MCP_TOOLS, mcp_policy.GKE_READ_TOOLS)
        # Every other gke read tool answers with something other than a
        # cluster or a node pool. A tool added to the read set has to be
        # placed on one side or the other here.
        self.assertEqual(
            frozenset({
                "check_k8s_auth", "describe_k8s_resource", "get_k8s_cluster_info", "get_k8s_logs",
                "get_k8s_resource", "get_k8s_rollout_status", "get_k8s_version", "get_operation",
                "list_k8s_api_resources", "list_k8s_events", "list_operations",
            }),
            mcp_policy.GKE_READ_TOOLS - container_metadata.MCP_TOOLS,
        )

    def test_mcp_tool_names_only_a_gke_tools_call_of_those_tools(self):
        call = {"method": "tools/call", "params": {"name": "get_node_pool"}}
        self.assertEqual("get_node_pool", container_metadata.mcp_tool("gke", call))
        self.assertIsNone(container_metadata.mcp_tool("other", call))
        self.assertIsNone(container_metadata.mcp_tool("gke", {"method": "tools/list"}))
        self.assertIsNone(container_metadata.mcp_tool("gke", {"method": "tools/call", "params": {"name": "get_operation"}}))


if __name__ == "__main__":
    unittest.main()
