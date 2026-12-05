"""Unit tests for mcp_policy: what the credential proxy relays to remote MCP servers."""

import json
import types
import unittest
from unittest import mock

import mcp_policy

# The server's own write tools, from the live `tools/list` of 2026-10-13: the
# eight of its 23 that are not annotated `readOnlyHint`. Each must be refused.
GKE_WRITE_TOOLS = (
    "apply_k8s_manifest",
    "cancel_operation",
    "create_cluster",
    "create_node_pool",
    "delete_k8s_resource",
    "patch_k8s_resource",
    "update_cluster",
    "update_node_pool",
)


def call(name, request_id=1, **extra):
    message = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
               "params": {"name": name, "arguments": {}}}
    message.update(extra)
    return message


class EvaluateTest(unittest.TestCase):
    def test_every_read_tool_is_allowed(self):
        for name in mcp_policy.GKE_READ_TOOLS:
            with self.subTest(name=name):
                self.assertTrue(mcp_policy.evaluate("gke", call(name)).allowed)

    def test_every_write_tool_is_refused(self):
        for name in GKE_WRITE_TOOLS:
            with self.subTest(name=name):
                decision = mcp_policy.evaluate("gke", call(name))
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.rule_id, mcp_policy.RULE_READ_ONLY)

    def test_the_read_set_and_the_write_set_are_the_whole_server(self):
        # 23 tools in the live list: 15 read, 8 write, none in both.
        self.assertEqual(len(mcp_policy.GKE_READ_TOOLS), 15)
        self.assertFalse(mcp_policy.GKE_READ_TOOLS & set(GKE_WRITE_TOOLS))
        self.assertEqual(len(mcp_policy.GKE_READ_TOOLS | set(GKE_WRITE_TOOLS)), 23)

    def test_an_unknown_tool_is_refused_the_same_way(self):
        decision = mcp_policy.evaluate("gke", call("get_cluster_and_also_delete_it"))
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.rule_id, mcp_policy.RULE_READ_ONLY)

    def test_a_tool_allowed_on_one_server_is_refused_on_another(self):
        decision = mcp_policy.evaluate("developer_knowledge", call("get_cluster"))
        self.assertEqual(decision.rule_id, mcp_policy.RULE_READ_ONLY)
        self.assertTrue(mcp_policy.evaluate("developer_knowledge", call("search_documents")).allowed)

    def test_a_missing_or_non_string_name_is_refused(self):
        for params in (None, {}, {"name": None}, {"name": ["get_cluster"]}, "get_cluster"):
            with self.subTest(params=params):
                message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
                self.assertEqual(mcp_policy.evaluate("gke", message).rule_id, mcp_policy.RULE_READ_ONLY)

    def test_an_unknown_server_is_refused_first(self):
        decision = mcp_policy.evaluate("gke/../secretmanager", call("get_cluster"))
        self.assertEqual(decision.rule_id, mcp_policy.RULE_SERVER)

    def test_methods_outside_the_set_are_refused(self):
        for method in ("resources/read", "prompts/get", "completion/complete", "logging/setLevel", "TOOLS/CALL"):
            with self.subTest(method=method):
                message = {"jsonrpc": "2.0", "id": 1, "method": method}
                self.assertEqual(mcp_policy.evaluate("gke", message).rule_id, mcp_policy.RULE_METHOD)

    def test_the_handshake_and_listing_are_allowed(self):
        for method in ("initialize", "notifications/initialized", "ping", "tools/list"):
            with self.subTest(method=method):
                self.assertTrue(mcp_policy.evaluate("gke", {"jsonrpc": "2.0", "method": method}).allowed)

    def test_no_refusal_repeats_caller_text(self):
        marker = "MARKER injected"
        for decision in (
            mcp_policy.evaluate(marker, call("get_cluster")),
            mcp_policy.evaluate("gke", None),
            mcp_policy.evaluate("gke", {"method": marker}),
            mcp_policy.evaluate("gke", call(marker)),
        ):
            with self.subTest(rule=decision.rule_id):
                self.assertFalse(decision.allowed)
                self.assertNotIn("MARKER", decision.message)
                self.assertNotIn("MARKER", decision.rule_id)
                self.assertRegex(decision.rule_id, r"^[a-z0-9]+(\.[a-z0-9-]+)+$")


class ParseTest(unittest.TestCase):
    def test_one_object_parses(self):
        self.assertEqual(mcp_policy.parse(b'{"method":"ping"}'), {"method": "ping"})

    def test_a_repeated_key_is_refused_at_any_depth(self):
        # Python keeps the last of two equal keys and other parsers keep the
        # first, so either order could smuggle a write past the check.
        for body in (
            b'{"method":"tools/call","params":{"name":"get_cluster","name":"patch_k8s_resource"}}',
            b'{"method":"tools/call","method":"ping"}',
        ):
            with self.subTest(body=body):
                self.assertIsNone(mcp_policy.parse(body))

    def test_a_batch_and_other_shapes_are_refused(self):
        for body in (b'[{"method":"ping"}]', b'"ping"', b"null", b"not json", b"\xff\xfe", b"[" * 100000):
            with self.subTest(body=body[:20]):
                self.assertIsNone(mcp_policy.parse(body))

    def test_an_escaped_name_is_judged_by_what_it_decodes_to(self):
        message = mcp_policy.parse(b'{"method":"tools/call","id":1,"params":{"name":"patch\\u005fk8s_resource"}}')
        self.assertEqual(mcp_policy.evaluate("gke", message).rule_id, mcp_policy.RULE_READ_ONLY)


class RefusalTest(unittest.TestCase):
    def test_a_refused_call_is_a_tool_result_the_model_reads(self):
        message = call("patch_k8s_resource", request_id=7)
        reply = mcp_policy.refusal(message, mcp_policy.evaluate("gke", message))
        self.assertEqual(reply["id"], 7)
        self.assertTrue(reply["result"]["isError"])
        text = reply["result"]["content"][0]["text"]
        self.assertTrue(text.startswith("SECURITY_POLICY_BLOCKED: "))
        self.assertTrue(text.endswith("\npolicy rule: gcp.mcp.read-only"))

    def test_a_refused_method_is_a_jsonrpc_error(self):
        message = {"jsonrpc": "2.0", "id": "a", "method": "resources/read"}
        reply = mcp_policy.refusal(message, mcp_policy.evaluate("gke", message))
        self.assertEqual(reply["error"]["code"], mcp_policy.JSONRPC_METHOD_NOT_FOUND)
        self.assertIn("policy rule: gcp.mcp.method", reply["error"]["message"])

    def test_an_unreadable_request_answers_with_a_null_id(self):
        reply = mcp_policy.refusal(None, mcp_policy.evaluate("gke", None))
        self.assertIsNone(reply["id"])
        self.assertEqual(reply["error"]["code"], mcp_policy.JSONRPC_INVALID_REQUEST)

    def test_a_refused_notification_gets_no_jsonrpc_reply(self):
        message = {"jsonrpc": "2.0", "method": "notifications/cancelled"}
        self.assertIsNone(mcp_policy.refusal(message, mcp_policy.evaluate("gke", message)))


class FilterToolsListTest(unittest.TestCase):
    def reply(self, names, **result):
        body = {"jsonrpc": "2.0", "id": 2,
                "result": {"tools": [{"name": name, "description": "d"} for name in names], **result}}
        return json.dumps(body).encode()

    def test_only_the_table_survives(self):
        names = sorted(mcp_policy.GKE_READ_TOOLS) + list(GKE_WRITE_TOOLS) + ["brand_new_tool"]
        filtered = json.loads(mcp_policy.filter_tools_list("gke", self.reply(names, nextCursor="c")))
        self.assertEqual({tool["name"] for tool in filtered["result"]["tools"]}, mcp_policy.GKE_READ_TOOLS)
        self.assertNotIn("nextCursor", filtered["result"])
        self.assertEqual(filtered["id"], 2)

    def test_a_tool_with_an_unhashable_name_is_dropped_not_raised_on(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [
            {"name": ["get_cluster"]}, {"name": {"x": 1}}, {"name": "get_cluster"}]}}).encode()
        filtered = json.loads(mcp_policy.filter_tools_list("gke", body))
        self.assertEqual([tool["name"] for tool in filtered["result"]["tools"]], ["get_cluster"])

    def test_an_error_reply_passes_unchanged(self):
        body = b'{"jsonrpc":"2.0","id":2,"error":{"code":-32603,"message":"x"}}'
        self.assertEqual(mcp_policy.filter_tools_list("gke", body), body)

    def test_an_unreadable_reply_is_none(self):
        for body in (b"", b"<html>", b'{"result":{}}', b'{"result":{"tools":"all"}}',
                     b'{"result":{"tools":[],"tools":[{"name":"patch_k8s_resource"}]}}'):
            with self.subTest(body=body):
                self.assertIsNone(mcp_policy.filter_tools_list("gke", body))




class ProfileNarrowingTest(unittest.TestCase):
    """mcp_policy.evaluate_for_profile and the profile tool-list filter (#3658)."""

    def _call(self, name):
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}}

    def test_the_profile_set_is_two_document_reads(self):
        self.assertEqual(
            {"developer_knowledge": frozenset({"get_documents", "search_documents"})},
            mcp_policy.PROFILE_SERVER_TOOLS,
        )

    def test_each_profile_tool_is_one_the_table_allows(self):
        for name, tools in mcp_policy.PROFILE_SERVER_TOOLS.items():
            self.assertLessEqual(tools, mcp_policy.server(name).tools)

    def test_decisions(self):
        cases = [
            ("developer_knowledge", self._call("search_documents"), True, "tools/call"),
            ("developer_knowledge", self._call("get_documents"), True, "tools/call"),
            ("developer_knowledge", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, True, "tools/list"),
            ("developer_knowledge", self._call("answer_query"), False, mcp_policy.RULE_PROFILE_TOOL),
            ("gke", self._call("get_cluster"), False, mcp_policy.RULE_PROFILE_SERVER),
            ("gke", {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, False, mcp_policy.RULE_PROFILE_SERVER),
            # The table's own refusals come first and read the same as anyone's.
            ("developer_knowledge", self._call("delete_everything"), False, mcp_policy.RULE_READ_ONLY),
            ("nope", self._call("x"), False, mcp_policy.RULE_SERVER),
            ("developer_knowledge", None, False, mcp_policy.RULE_UNREADABLE),
        ]
        for server, message, allowed, rule in cases:
            with self.subTest(server=server, message=message):
                decision = mcp_policy.evaluate_for_profile(server, message)
                self.assertEqual((allowed, rule), (decision.allowed, decision.rule_id))

    def test_the_tool_list_filter_narrows_to_the_profile_set(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [
            {"name": "answer_query"}, {"name": "get_documents"}, {"name": "search_documents"}]}}).encode()
        out = mcp_policy.filter_tools_list("developer_knowledge", body, mcp_policy.PROFILE_SERVER_TOOLS["developer_knowledge"])
        self.assertEqual(sorted(t["name"] for t in json.loads(out)["result"]["tools"]), ["get_documents", "search_documents"])
        out = mcp_policy.filter_tools_list("developer_knowledge", body)
        self.assertEqual(len(json.loads(out)["result"]["tools"]), 3)


# An external entry, built here: MCP_SERVERS holds none yet. Its values are of
# no vendor.
EXAMPLE_TOOLS = (
    mcp_policy.McpTool(
        "search_things",
        "Search things by a query.",
        {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    mcp_policy.McpTool("get_thing", "Read one thing by its id.", {"type": "object", "properties": {"id": {"type": "string"}}}),
)
EXAMPLE_SITE_HOSTS = (("example.com", "mcp.example.com"), ("example.eu", "mcp.example.eu"))


def external_entry(**changes):
    fields = dict(
        name="example",
        host="",
        path="/v1/mcp",
        tools=frozenset(tool.name for tool in EXAMPLE_TOOLS),
        credential_mode=mcp_policy.CREDENTIAL_STATIC_HEADER,
        site_hosts=EXAMPLE_SITE_HOSTS,
        query="toolsets=core,logs&omit_tools=write_thing",
        header="Authorization",
        header_value_prefix="Bearer ",
        protocol_version="2025-06-18",
        tool_specs=EXAMPLE_TOOLS,
    )
    fields.update(changes)
    return mcp_policy.McpServer(**fields)


class ExternalEntryFormTest(unittest.TestCase):
    """The import check: a table with an entry that cannot enforce what it says stops the import."""

    def check(self, entry):
        mcp_policy._validate_servers(mcp_policy.MCP_SERVERS + (entry,))

    def test_a_well_formed_external_entry_passes(self):
        self.check(external_entry())
        self.check(external_entry(query="", header_value_prefix=""))

    def test_a_host_that_only_looks_like_a_refused_name_passes(self):
        # The refusal is for a refused domain and the names under it, not for a name that
        # holds the same letters in another place.
        for host in ("mcp.notgoogle.com", "mygoogleapis.com", "internal.example.com", "svc.example.io",
                     "google.com.example.org", "local.example.net", "mcp.example.dev", "api.example-test.com"):
            with self.subTest(host=host):
                self.check(external_entry(site_hosts=(("example.com", host),)))
        for header in ("Authorization", "X-Api-Key", "Example-Key"):
            with self.subTest(header=header):
                self.check(external_entry(header=header))

    def test_each_refused_header_is_refused_in_each_case_of_its_letters(self):
        refused = ("accept", "connection", "content-length", "content-type", "cookie", "expect", "forwarded", "host",
                   "keep-alive", "mcp-protocol-version", "proxy-authorization", "proxy-connection", "te", "trailer",
                   "transfer-encoding", "upgrade", "user-agent", "x-goog-user-project")
        self.assertEqual(sorted(mcp_policy.EXTERNAL_HEADER_REFUSED), sorted(refused))
        for header in refused:
            for form in (header, header.upper(), header.title()):
                with self.subTest(header=form):
                    with self.assertRaisesRegex(ValueError, "the relay writes itself or a hop reads"):
                        self.check(external_entry(header=form))

    def test_the_shipped_table_holds_no_external_entry(self):
        # Until an entry is added by its own pull request, no install can reach
        # the code paths of an external entry.
        self.assertEqual([s.name for s in mcp_policy.MCP_SERVERS if mcp_policy.is_external(s)], [])

    def test_each_field_the_broker_would_send_or_serve_is_checked(self):
        tool = EXAMPLE_TOOLS[0]
        cases = [
            # A host of Google with a key of a vendor: the key would go to Google.
            (dict(site_hosts=(("example.com", "container.googleapis.com"),)), "is a Google API host"),
            (dict(site_hosts=(("example.com", "googleapis.com"),)), "is a Google API host"),
            # Other names of Google, and names that only resolve inside a cluster, a network or a machine.
            (dict(site_hosts=(("example.com", "metadata.google.internal"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "www.google.com"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "google.com"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "storage.googleusercontent.com"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "gcr.io"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "us-docker.pkg.dev"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "mcp.cloud.goog"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "kubernetes.default.svc"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "kubernetes.default.svc.cluster.local"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "db.corp.internal"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "mcp.localhost"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "1.0.0.127.in-addr.arpa"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "mcp.test"),)), "a name of Google or an internal name"),
            (dict(site_hosts=(("example.com", "mcp.invalid"),)), "a name of Google or an internal name"),
            # The hosts are the closed list, and `host` cannot name one beside it.
            (dict(host="mcp.example.com"), "not in host"),
            (dict(site_hosts=()), "needs a site"),
            (dict(site_hosts=(("example.com",),)), "pairs"),
            (dict(site_hosts=("example.com",)), "pairs"),
            (dict(site_hosts=EXAMPLE_SITE_HOSTS + (("example.com", "mcp2.example.com"),)), "is already used"),
            (dict(site_hosts=(("example.com", "MCP.example.com"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", "mcp.example.com/v2"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", "mcp.example.com:8443"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", "mcp.example.com."),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", "localhost"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", "169.254.169.254"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", "mcp.example.com\n"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", "a" * 64 + ".example.com"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", ".".join(["a" * 60] * 4) + ".example.com"),)), "lower-case DNS name"),
            (dict(site_hosts=(("Example.com", "mcp.example.com"),)), "lower-case DNS name"),
            (dict(site_hosts=(("example.com", None),)), "lower-case DNS name"),
            (dict(port=8443), "is not 443"),
            (dict(port=443.0), "is not 443"),
            (dict(port="443"), "is not 443"),
            (dict(path="v1/mcp"), "must start with /"),
            (dict(path="/v1/mcp?toolsets=all"), "hold no query"),
            (dict(path="/v1/mcp#x"), "hold no query"),
            (dict(path="/v1/mcp HTTP/1.1\r\nX: y"), "hold no query"),
            (dict(path="/v1/mcp\n"), "hold no query"),
            (dict(path="/v1/%2e%2e/mcp"), "hold no query"),
            (dict(path="//other.example.com/mcp"), "an empty or a dot segment"),
            (dict(path="/v1//mcp"), "an empty or a dot segment"),
            (dict(path="/v1/../mcp"), "an empty or a dot segment"),
            (dict(path="/v1/./mcp"), "an empty or a dot segment"),
            (dict(path="/v1/mcp/.."), "an empty or a dot segment"),
            (dict(query="?toolsets=core"), "a fixed query may not"),
            (dict(query="toolsets=core#x"), "a fixed query may not"),
            (dict(query="toolsets=core write"), "a fixed query may not"),
            (dict(query="toolsets=core\r\nX: y"), "a fixed query may not"),
            (dict(query="toolsets=core\n"), "a fixed query may not"),
            (dict(header=""), "is not one header name"),
            (dict(header="X Key"), "is not one header name"),
            (dict(header="Authorization:"), "is not one header name"),
            (dict(header="Authorization\r\nX: y"), "is not one header name"),
            (dict(header="Authorization\n"), "is not one header name"),
            # A header that the relay writes itself would go out two times, one time with the key.
            (dict(header="Host"), "the relay writes itself"),
            (dict(header="content-length"), "the relay writes itself"),
            (dict(header="Transfer-Encoding"), "the relay writes itself"),
            (dict(header="Content-Type"), "the relay writes itself"),
            (dict(header="User-Agent"), "the relay writes itself"),
            (dict(header="MCP-Protocol-Version"), "the relay writes itself"),
            (dict(header="X-Goog-User-Project"), "the relay writes itself"),
            (dict(header="Proxy-Authorization"), "or a hop reads"),
            (dict(header="Cookie"), "or a hop reads"),
            (dict(header="Upgrade"), "or a hop reads"),
            (dict(header="TE"), "or a hop reads"),
            (dict(header_value_prefix="Bearer"), "is not one word and a space"),
            (dict(header_value_prefix="Bearer \r\n"), "is not one word and a space"),
            (dict(header_value_prefix="Bearer \n"), "is not one word and a space"),
            (dict(protocol_version=""), "is not a date"),
            (dict(protocol_version="latest"), "is not a date"),
            (dict(protocol_version="2025-06-18\n"), "is not a date"),
            # The served list and the permitted set are one list.
            (dict(tool_specs=()), "each name in tools one time"),
            (dict(tool_specs=EXAMPLE_TOOLS[:1]), "each name in tools one time"),
            (dict(tool_specs=EXAMPLE_TOOLS + (tool,)), "each name in tools one time"),
            (dict(tools=frozenset({"search_things", "get_thing", "write_thing"})), "each name in tools one time"),
            (dict(tool_specs=EXAMPLE_TOOLS + (mcp_policy.McpTool("write_thing", "Write.", {"type": "object"}),)), "each name in tools one time"),
            (dict(tools=frozenset({"search_things", "get\nthing"}),
                  tool_specs=(tool, mcp_policy.McpTool("get\nthing", "Read.", {"type": "object"}))), "a tool name may not"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", {"type": "object", "required": {"query"}}), EXAMPLE_TOOLS[1])), "is not plain JSON"),
            # A number that is not finite has no JSON form: a strict parser refuses the served list.
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", {"type": "object", "maxProperties": float("inf")}), EXAMPLE_TOOLS[1])), "is not plain JSON"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", {"type": "object", "properties": {"n": {"minimum": float("-inf")}}}), EXAMPLE_TOOLS[1])), "is not plain JSON"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", {"type": "object", "maxProperties": float("nan")}), EXAMPLE_TOOLS[1])), "is not plain JSON"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", {"type": "object", "properties": types.MappingProxyType({})}), EXAMPLE_TOOLS[1])), "is not plain JSON"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", types.MappingProxyType({"type": "object"})), EXAMPLE_TOOLS[1])), "needs an input schema"),
            (dict(tools=frozenset()), "non-empty set of names"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, " ", tool.input_schema), EXAMPLE_TOOLS[1])), "needs a description"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, None, tool.input_schema), EXAMPLE_TOOLS[1])), "needs a description"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", {"type": "string"}), EXAMPLE_TOOLS[1])), "needs an input schema"),
            (dict(tool_specs=(mcp_policy.McpTool(tool.name, "Search.", None), EXAMPLE_TOOLS[1])), "needs an input schema"),
            (dict(credential_mode="oauth"), "is not one this module knows"),
            (dict(name="gke"), "is already used"),
        ]
        for changes, text in cases:
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, text):
                    self.check(external_entry(**changes))

    def test_a_google_entry_keeps_its_check_and_sets_no_external_field(self):
        tools = frozenset({"read_it"})
        cases = [
            (mcp_policy.McpServer("other", "mcp.example.com", "/mcp", tools), "is not a Google API host"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "mcp", tools), "must start with /"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools, port=8443), "is not 443"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools, header="Authorization"), "sets no field"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools, site_hosts=EXAMPLE_SITE_HOSTS), "sets no field"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools, query="a=b"), "sets no field"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools, tool_specs=EXAMPLE_TOOLS), "sets no field"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools, header_value_prefix="Bearer "), "sets no field"),
            (mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools, protocol_version="2025-06-18"), "sets no field"),
        ]
        for entry, text in cases:
            with self.subTest(entry=entry):
                with self.assertRaisesRegex(ValueError, text):
                    self.check(entry)
        self.check(mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", tools))


class ExternalEntryTest(unittest.TestCase):
    """What the module answers for an external entry. The table gets one for the time of a test."""

    def setUp(self):
        self.entry = external_entry()
        patcher = mock.patch.dict(mcp_policy._SERVERS_BY_NAME, {self.entry.name: self.entry})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_listed_tool_passes_and_each_other_tool_is_refused(self):
        for tool in EXAMPLE_TOOLS:
            self.assertTrue(mcp_policy.evaluate("example", call(tool.name)).allowed, tool.name)
        # A write tool of the server, a tool of another server, no name, a name that is not a string.
        for name in ("write_thing", "get_cluster", "", None, 7, ["search_things"]):
            decision = mcp_policy.evaluate("example", call(name))
            self.assertFalse(decision.allowed, name)
            self.assertEqual(decision.rule_id, "external.mcp.read-only")
        message = call("search_things")
        del message["params"]
        self.assertEqual(mcp_policy.evaluate("example", message).rule_id, "external.mcp.read-only")

    def test_the_refusal_text_is_its_own_and_names_no_cloud_resource(self):
        decision = mcp_policy.evaluate("example", call("write_thing"))
        self.assertIn("the example MCP server", decision.message)
        self.assertNotIn("cloud", decision.message)
        self.assertNotIn("pull request", decision.message)
        reply = mcp_policy.refusal(call("write_thing", request_id=9), decision)
        self.assertEqual(reply["id"], 9)
        self.assertTrue(reply["result"]["isError"])
        self.assertTrue(reply["result"]["content"][0]["text"].endswith("\npolicy rule: external.mcp.read-only"))

    def test_the_other_refusals_have_the_external_rule_ids(self):
        self.assertEqual(mcp_policy.evaluate("example", None).rule_id, "external.mcp.unreadable-request")
        self.assertEqual(mcp_policy.evaluate("example", {"method": 7}).rule_id, "external.mcp.unreadable-request")
        for method in ("resources/read", "prompts/list", "logging/setLevel", "notifications/cancelled"):
            self.assertEqual(mcp_policy.evaluate("example", {"jsonrpc": "2.0", "id": 1, "method": method}).rule_id, "external.mcp.method")
        for method in ("initialize", "notifications/initialized", "ping", "tools/list"):
            self.assertTrue(mcp_policy.evaluate("example", {"jsonrpc": "2.0", "id": 1, "method": method}).allowed)

    def test_a_google_entry_keeps_its_rule_ids(self):
        self.assertEqual(mcp_policy.evaluate("gke", call("patch_k8s_resource")).rule_id, "gcp.mcp.read-only")
        self.assertEqual(mcp_policy.evaluate("gke", None).rule_id, "gcp.mcp.unreadable-request")
        self.assertEqual(mcp_policy.evaluate("gke", {"method": "resources/read"}).rule_id, "gcp.mcp.method")
        # A tool of the external entry is no tool of a Google entry.
        self.assertEqual(mcp_policy.evaluate("gke", call("search_things")).rule_id, "gcp.mcp.read-only")

    def test_no_refusal_repeats_caller_text(self):
        marker = "zz-caller-marker-zz"
        for message in (call(marker), {"jsonrpc": "2.0", "id": 1, "method": marker}, {"method": 7, marker: marker}):
            decision = mcp_policy.evaluate("example", message)
            self.assertFalse(decision.allowed)
            self.assertNotIn(marker, json.dumps(mcp_policy.refusal(message, decision)))

    def test_a_custom_universe_domain_does_not_rewrite_an_external_entry(self):
        for universe in (mcp_policy.DEFAULT_UNIVERSE_DOMAIN, "example.sovereign"):
            self.assertIs(mcp_policy.server("example", universe_domain=universe), self.entry, universe)
        self.assertEqual(mcp_policy.server("gke", universe_domain="example.sovereign").host, "container.example.sovereign")
        # A universe domain that is not valid gives no entry, as for a Google entry.
        for universe in ("not a domain", "mtls.googleapis.com"):
            self.assertIsNone(mcp_policy.server("example", universe_domain=universe), universe)
            self.assertIsNone(mcp_policy.server("gke", universe_domain=universe), universe)

    def test_an_entry_of_a_mode_that_is_not_google_is_external(self):
        # The answer that keeps the Google token away, also for a mode that the import check refuses.
        self.assertTrue(mcp_policy.is_external(self.entry))
        self.assertTrue(mcp_policy.is_external(external_entry(credential_mode="oauth")))
        self.assertFalse(mcp_policy.is_external(mcp_policy.server("gke")))

    def test_a_google_entry_can_be_hashed_as_before(self):
        self.assertEqual(len({mcp_policy.server("gke"), mcp_policy.server("developer_knowledge")}), 2)

    def test_the_site_only_picks_a_host_of_the_entry(self):
        self.assertEqual(mcp_policy.at_site(self.entry, "example.eu").host, "mcp.example.eu")
        self.assertEqual(mcp_policy.at_site(self.entry, "example.com").host, "mcp.example.com")
        # Another site, a host in place of a site, a value that is no string, a site with other text.
        for site in ("example.org", "mcp.example.eu", "", None, 7, ["example.eu"], "example.eu.", "EXAMPLE.EU", "example.eu/x", "example.eu@evil.example"):
            self.assertIsNone(mcp_policy.at_site(self.entry, site), site)
        self.assertEqual(self.entry.host, "")
        self.assertIsNone(mcp_policy.at_site(mcp_policy.server("gke"), "example.eu"))
        # A Google entry never gets a host from a site, also one that names sites.
        google = mcp_policy.McpServer("other", "x.googleapis.com", "/mcp", frozenset({"read_it"}), site_hosts=EXAMPLE_SITE_HOSTS)
        self.assertIsNone(mcp_policy.at_site(google, "example.eu"))

    def test_the_request_target_is_the_path_and_the_fixed_query_of_the_entry(self):
        self.assertEqual(mcp_policy.request_target(self.entry), "/v1/mcp?toolsets=core,logs&omit_tools=write_thing")
        self.assertEqual(mcp_policy.request_target(mcp_policy.at_site(self.entry, "example.eu")), "/v1/mcp?toolsets=core,logs&omit_tools=write_thing")
        self.assertEqual(mcp_policy.request_target(external_entry(query="")), "/v1/mcp")
        self.assertEqual(mcp_policy.request_target(mcp_policy.server("gke")), "/mcp")

    def test_the_list_of_the_server_is_never_passed_on(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [
            {"name": "search_things", "description": "text of the server"}]}}).encode()
        self.assertIsNone(mcp_policy.filter_tools_list("example", body))
        self.assertIsNone(mcp_policy.filter_tools_list("example", body, frozenset({"search_things"})))


class ServedRepliesTest(unittest.TestCase):
    """`initialize` and `tools/list` of an external entry: the broker answers from the entry."""

    def setUp(self):
        self.entry = external_entry()

    def test_initialize_has_the_version_of_the_entry_and_no_text_of_a_server(self):
        message = {"jsonrpc": "2.0", "id": "init-1", "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "zz-client-zz", "version": "1"}}}
        reply = mcp_policy.served_initialize(self.entry, message)
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": "init-1", "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "example", "version": mcp_policy.SERVED_SERVER_VERSION},
        }})
        self.assertNotIn("instructions", reply["result"])

    def test_the_tool_list_is_the_reviewed_text_of_the_entry_in_its_order(self):
        reply = mcp_policy.served_tools_list(self.entry, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        self.assertEqual(reply["id"], 4)
        self.assertEqual(reply["result"], {"tools": [
            {"name": "search_things", "description": "Search things by a query.",
             "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
            {"name": "get_thing", "description": "Read one thing by its id.",
             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
        ]})
        # Each served name is a permitted name, and each permitted name is served.
        self.assertEqual({tool["name"] for tool in reply["result"]["tools"]}, self.entry.tools)

    def test_the_tool_list_can_be_narrowed_down_to_no_tool(self):
        message = {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}

        def names(allowed):
            return [tool["name"] for tool in mcp_policy.served_tools_list(self.entry, message, allowed)["result"]["tools"]]

        self.assertEqual(names(frozenset()), [])
        self.assertEqual(names(frozenset({"get_thing", "write_thing"})), ["get_thing"])
        self.assertEqual(names(None), ["search_things", "get_thing"])

    def test_a_change_of_a_reply_does_not_change_the_entry(self):
        message = {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}
        reply = mcp_policy.served_tools_list(self.entry, message)
        reply["result"]["tools"][0]["inputSchema"]["properties"]["query"]["type"] = "changed"
        again = mcp_policy.served_tools_list(self.entry, message)
        self.assertEqual(again["result"]["tools"][0]["inputSchema"]["properties"]["query"]["type"], "string")

    def test_only_a_request_of_that_method_to_an_external_entry_is_served(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        google = mcp_policy.server("gke")
        self.assertIsNone(mcp_policy.served_initialize(google, init))
        self.assertIsNone(mcp_policy.served_tools_list(google, listing))
        for message in (None, {}, listing, {"jsonrpc": "2.0", "method": "initialize"}, {"jsonrpc": "2.0", "id": None, "method": "initialize"}):
            self.assertIsNone(mcp_policy.served_initialize(self.entry, message), message)
        for message in (None, {}, init, {"jsonrpc": "2.0", "method": "tools/list"}, call("search_things")):
            self.assertIsNone(mcp_policy.served_tools_list(self.entry, message), message)


class ToolFailureTest(unittest.TestCase):
    """A `tools/call` to an external entry that failed: a tool result the model reads."""

    CODES = (
        "EXTERNAL_MCP_NO_CREDENTIAL",
        "EXTERNAL_MCP_CREDENTIAL_NOT_SENDABLE",
        "EXTERNAL_MCP_CREDENTIAL_REFUSED",
        "EXTERNAL_MCP_RATE_LIMITED",
        "EXTERNAL_MCP_BUSY",
        "EXTERNAL_MCP_UNREACHABLE",
    )

    def test_each_failure_is_a_tool_result_with_its_code_word_and_a_text(self):
        self.assertEqual(sorted(mcp_policy.FAILURE_TEXTS), sorted(self.CODES))
        texts = set()
        for code in self.CODES:
            reply = mcp_policy.tool_failure(call("search_things", request_id=12), code)
            self.assertEqual(reply["jsonrpc"], "2.0")
            self.assertEqual(reply["id"], 12)
            self.assertNotIn("error", reply)
            self.assertIs(reply["result"]["isError"], True)
            (content,) = reply["result"]["content"]
            self.assertEqual(content["type"], "text")
            self.assertTrue(content["text"].startswith(code + ": "), content["text"])
            self.assertGreater(len(content["text"]), len(code) + 40)
            texts.add(content["text"])
        self.assertEqual(len(texts), len(self.CODES))

    def test_no_failure_text_repeats_a_value_of_the_caller(self):
        marker = "zz-caller-marker-zz"
        message = call(marker, request_id=3)
        message["params"]["arguments"] = {"query": marker}
        for code in self.CODES:
            reply = mcp_policy.tool_failure(message, code)
            self.assertNotIn(marker, json.dumps(reply))
            self.assertNotIn("{", reply["result"]["content"][0]["text"])

    def test_a_code_that_is_not_one_of_the_six_raises(self):
        for code in ("", "EXTERNAL_MCP_OTHER", None):
            with self.assertRaises(KeyError):
                mcp_policy.tool_failure(call("search_things"), code)

    def test_only_a_tool_call_with_an_id_gets_a_reply(self):
        code = mcp_policy.FAILURE_UNREACHABLE
        notification = call("search_things")
        del notification["id"]
        for message in (None, {}, notification, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}):
            self.assertIsNone(mcp_policy.tool_failure(message, code), message)


if __name__ == "__main__":
    unittest.main()
