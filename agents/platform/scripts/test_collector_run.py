"""collector_run: the one owner of the collectors' subprocess plumbing, and the
check that no collector grows a copy of it back."""

import ast
import base64
import copy
import functools
import hashlib
import json
import os
import pathlib
import random
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import collector_run as cr  # noqa: E402
import credential_proxy_client as client  # noqa: E402
import command_policy  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[3]
# Every script under a skill's scripts/ tree, nested packages included.
SKILL_SCRIPTS = sorted(
    p for p in REPO.glob("agents/platform/skills/*/scripts/**/*.py") if not p.name.startswith("test_")
)
# The collectors that bind the shared names, with the timeout constant each binds.
COLLECTORS = {
    "collect": "DEFAULT_TIMEOUT_S",
    "fleet_waste": "DEFAULT_TIMEOUT_S",
    "fleet_stockout": "DEFAULT_TIMEOUT_S",
    "fleet_drift": "DEFAULT_TIMEOUT_S",
    "fleet_health": "DEFAULT_TIMEOUT_S",
    "patch_readiness": "DEFAULT_TIMEOUT_S",
    "upgrade_retrospective": "GCLOUD_TIMEOUT_S",
    "compute_fleet_audit": "DEFAULT_TIMEOUT_S",
}
OWNED_NAMES = ("Run", "default_run", "_text", "run_and_gate", "paged_dump", "Discovery")
# collect.py keeps its own run_and_gate: it adds the kubeconfig env and the
# `.items` gate, a different contract from the JSON gate here.
LOCAL_EXCEPTIONS = {("collect.py", "run_and_gate")}
TIMED_OUT = subprocess.TimeoutExpired(["gcloud"], 1, output=b"partial", stderr=b"WARNING: zone did not respond")


def load_collector(name):
    for path in SKILL_SCRIPTS:
        if path.stem == name:
            sys.path.insert(0, str(path.parent))
            try:
                return __import__(name)
            finally:
                sys.path.pop(0)
    raise AssertionError(f"no collector named {name}")


def _is_collector_run_attr(node, attr=None):
    return (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "collector_run" and (attr is None or node.attr == attr))


def binds_shared(value):
    """True for the two admitted binding shapes: `collector_run.<name>` and
    `functools.partial(collector_run.default_run, ...)`; any other call is a copy."""
    if _is_collector_run_attr(value):
        return True
    if isinstance(value, ast.Call) and value.args and _is_collector_run_attr(value.args[0], "default_run"):
        callee = value.func
        return ((isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
                 and callee.value.id == "functools" and callee.attr == "partial")
                or (isinstance(callee, ast.Name) and callee.id == "partial"))
    return False


def copies_in(paths, root=REPO):
    """Skill scripts that define an owned name: a `def`, a `class`, or an
    assignment such as `Run = namedtuple(...)` that does not bind the shared one."""
    copies = {}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        where = str(path.relative_to(root))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in OWNED_NAMES:
                if (path.name, node.name) not in LOCAL_EXCEPTIONS:
                    copies.setdefault(where, []).append(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in OWNED_NAMES and not binds_shared(node.value):
                        copies.setdefault(where, []).append(f"{target.id} = ...")
    return copies


def strays_in(paths, root=REPO):
    """Places that reach collector_run other than a module-level `import collector_run`
    and the module-level binding lines: a direct `collector_run.<name>` use, an aliased
    import, or a `from collector_run import ...` anywhere."""
    stray = {}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        where = str(path.relative_to(root))
        allowed = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                allowed.update(id(n) for n in ast.walk(node) if isinstance(n, ast.Attribute))
            if isinstance(node, ast.Import) and all(a.name == "collector_run" and a.asname is None for a in node.names):
                allowed.add(id(node))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id == "collector_run" and id(node) not in allowed):
                stray.setdefault(where, []).append(f"{node.lineno}:{node.attr}")
            elif isinstance(node, ast.Import) and id(node) not in allowed and any(a.name == "collector_run" for a in node.names):
                stray.setdefault(where, []).append(f"{node.lineno}:import collector_run outside the module-level plain import")
            elif isinstance(node, ast.ImportFrom) and node.module == "collector_run":
                stray.setdefault(where, []).append(f"{node.lineno}:from collector_run import ...")
    return stray


def bound_timeout_name(mod):
    """The constant the collector's `default_run = functools.partial(...)` line names."""
    tree = ast.parse(pathlib.Path(mod.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(x, ast.Name) and x.id == "default_run" for x in node.targets):
            for kw in getattr(node.value, "keywords", []):
                if kw.arg == "timeout" and isinstance(kw.value, ast.Name):
                    return kw.value.id
    return None


def paged_dump_over(legacy_run=None):
    """A `paged_dump` for a collector test whose fake `run` still answers the
    one-shot `kubectl get a,b,c -A -o json` dump. The real `collector_run.paged_dump`
    runs and issues its `--raw` page argvs; each page is answered from the
    fake's dump, asked for once per dump (so a fake counting calls sees one, as
    before), split by kind, with the `kind` and `apiVersion` a raw list omits
    removed so the stamping is exercised. A fake answering the raw argv itself
    (a `--raw` in argv) is left alone. Patched over the collector's own
    `paged_dump` binding by its test module; `run` is the fake the test passed."""

    def paged_dump(resources, *, run, query=None, namespace=None, **run_kwargs):
        resources = list(resources)
        ns_flags = ["-n", namespace] if namespace else ["-A"]
        legacy_argv = ["kubectl", "get", ",".join(resources), *ns_flags, "-o", "json"]
        answered = {}

        def raw_run(argv, **kwargs):
            if "dump" not in answered:
                answered["dump"] = run(legacy_argv, **kwargs)
            legacy = answered["dump"]
            try:
                parsed = json.loads(legacy.stdout) if legacy.rc == 0 and legacy.stdout.strip() else None
            except json.JSONDecodeError:
                parsed = None
            if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
                return legacy._replace(argv=argv)
            path = argv[3].partition("?")[0]
            listed = next(
                k for name, k in cr.LIST_KINDS.items() if cr.collection_path(name, namespace=namespace) == path
            )
            items = []
            for item in parsed["items"]:
                # A fake's item with no `kind` belongs to a single-kind read,
                # as a raw list's items do.
                if isinstance(item, dict) and (item.get("kind") == listed.kind or (len(resources) == 1 and "kind" not in item)):
                    item = copy.deepcopy(item)
                    item.pop("kind", None)
                    item.pop("apiVersion", None)
                    items.append(item)
            return cr.Run(argv, 0, json.dumps({"metadata": {}, "items": items}), legacy.stderr, legacy.duration_s)

        return cr.paged_dump(resources, run=raw_run, query=query, namespace=namespace, **run_kwargs)

    return paged_dump


def page(items, continue_token="", managed=False):
    """One raw list page as the API server returns it: no `kind` on the items,
    `managedFields` on each when asked, and a continue token in the metadata."""
    out = []
    for name in items:
        metadata = {"name": name, "namespace": "ns"}
        if managed:
            metadata["managedFields"] = [{"manager": "kubectl", "operation": "Apply"}]
        out.append({"metadata": metadata, "spec": {}})
    metadata = {"resourceVersion": "1"}
    if continue_token:
        metadata["continue"] = continue_token
    return json.dumps({"kind": "PodList", "apiVersion": "v1", "metadata": metadata, "items": out})


class PagedReadTest(unittest.TestCase):
    """`paged_dump`: one kind at a time, one page at a time, merged into the
    `List` shape the collectors parse, and closed on any page that fails."""

    def scripted(self, replies):
        """A `run` that answers each `--raw` argv from `replies` by its path and
        continue token, recording the argvs it was asked."""
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            path, _, query = argv[3].partition("?")
            params = dict(p.split("=", 1) for p in query.split("&"))
            key = (path, params.get("continue", ""))
            reply = replies[key]
            return reply if isinstance(reply, cr.Run) else cr.Run(argv, 0, reply, "", 0.01)

        return run, calls

    def test_pages_follow_continue_and_merge_in_order(self):
        run, calls = self.scripted({
            ("/api/v1/pods", ""): page(["a", "b"], continue_token="t1"),
            ("/api/v1/pods", "t1"): page(["c"], continue_token="t2"),
            ("/api/v1/pods", "t2"): page(["d"]),
        })
        parsed, result = cr.paged_dump(["pods"], run=run, env={"KUBECONFIG": "/k"})
        self.assertEqual([i["metadata"]["name"] for i in parsed["items"]], ["a", "b", "c", "d"])
        self.assertEqual(("List", "v1"), (parsed["kind"], parsed["apiVersion"]))
        self.assertEqual(
            [argv[3] for argv, _ in calls],
            ["/api/v1/pods?limit=500", "/api/v1/pods?limit=500&continue=t1", "/api/v1/pods?limit=500&continue=t2"],
        )
        # `env` and the rest of the caller's run keywords reach every page.
        self.assertTrue(all(kwargs == {"env": {"KUBECONFIG": "/k"}} for _, kwargs in calls))
        self.assertEqual((0, ["kubectl", "get", "--raw", "/api/v1/pods?limit=500"]), (result.rc, result.argv))
        self.assertIn("4 items in 3 pages; sha256 ", result.stdout)

    def test_items_are_stamped_with_kind_and_api_version_and_lose_managed_fields(self):
        run, _ = self.scripted({
            ("/apis/apps/v1/deployments", ""): page(["web"], managed=True),
            ("/api/v1/pods", ""): page(["web-1"], managed=True),
        })
        parsed, _ = cr.paged_dump(["deploy", "pod"], run=run)
        kinds = [(i["kind"], i["apiVersion"]) for i in parsed["items"]]
        self.assertEqual([("Deployment", "apps/v1"), ("Pod", "v1")], kinds)
        self.assertTrue(all("managedFields" not in i["metadata"] for i in parsed["items"]))

    def test_an_item_that_names_its_own_kind_keeps_it(self):
        run, _ = self.scripted({
            ("/api/v1/pods", ""): json.dumps({"items": [{"kind": "Pod", "apiVersion": "v1", "metadata": {"name": "x"}}]}),
        })
        parsed, _ = cr.paged_dump(["pods"], run=run)
        self.assertEqual([("Pod", "v1")], [(i["kind"], i["apiVersion"]) for i in parsed["items"]])

    def test_a_failed_middle_page_closes_the_whole_dump(self):
        cut = cr.Run(["kubectl"], 74, '{"items": [{"metadata": {"name": "c"', "credential proxy output truncated at 8388608 bytes (kept 8388608 bytes of stdout; exit 74)", 0.5)
        run, calls = self.scripted({
            ("/apis/apps/v1/deployments", ""): page(["web"]),
            ("/api/v1/pods", ""): page(["a"], continue_token="t1"),
            ("/api/v1/pods", "t1"): cut,
            ("/api/v1/pods", "t2"): page(["z"]),
        })
        parsed, result = cr.paged_dump(["deployments", "pods"], run=run)
        self.assertIsNone(parsed)
        self.assertEqual(74, result.rc)
        self.assertIn("credential proxy output truncated", result.stderr)
        # Nothing after the failed page is read.
        self.assertEqual(3, len(calls))

    def test_a_page_that_exited_non_zero_is_not_read_however_well_formed(self):
        # The exit code is judged before the body: a shim that exited 74 with a
        # whole-looking page, or a kubectl that failed after printing one, hands
        # back the page as it ran, with its own stderr and no helper text, and
        # nothing of it is merged.
        argv = cr.list_argv("pods")
        for rc, stderr in ((1, "error: the server was unable to return a response"), (74, "credential proxy output truncated at 8388608 bytes (kept 8388608 bytes of stdout; exit 74)")):
            with self.subTest(rc=rc):
                run, calls = self.scripted({
                    ("/api/v1/pods", ""): cr.Run(argv, rc, page(["a"], continue_token="t1"), stderr, 0.01),
                    ("/api/v1/pods", "t1"): page(["b"]),
                })
                parsed, result = cr.paged_dump(["pods"], run=run)
                self.assertIsNone(parsed)
                self.assertEqual((rc, stderr), (result.rc, result.stderr))
                self.assertEqual(page(["a"], continue_token="t1"), result.stdout)
                self.assertEqual(1, len(calls))

    def test_a_cut_page_from_an_older_shim_closes_the_dump_too(self):
        # rc 0 with a partial payload: the JSON gate, not the exit code, catches it, and the
        # failing page's stderr says so after whatever the page printed there (the marker).
        marker = "credential proxy output truncated at 8388608 bytes (kept 8388608 bytes of stdout; exit 0)"
        partial = '{"items": [{"metadata": {"name": "a'
        for stderr in ("", marker):
            with self.subTest(stderr=stderr):
                argv = cr.list_argv("pods")
                run, _ = self.scripted({("/api/v1/pods", ""): cr.Run(argv, 0, partial, stderr, 0.01)})
                parsed, result = cr.paged_dump(["pods"], run=run)
                self.assertIsNone(parsed)
                self.assertEqual(0, result.rc)
                self.assertEqual(f"{stderr}\n{cr.PAGE_NOT_JSON_TEXT}".strip(), result.stderr)

    def test_a_page_that_is_not_a_list_or_empty_closes_the_dump_and_says_which(self):
        for body in ('{"kind": "Status", "code": 403}', "[]", '"x"', "", "   "):
            with self.subTest(body=body):
                run, _ = self.scripted({("/api/v1/pods", ""): body})
                parsed, result = cr.paged_dump(["pods"], run=run)
                self.assertIsNone(parsed)
                self.assertEqual(cr.PAGE_NOT_A_LIST_TEXT if body.strip() else cr.PAGE_EMPTY_TEXT, result.stderr)

    def test_a_failed_pages_text_elides_the_continue_token_and_keeps_the_rest(self):
        """The server's token is base64 of a cursor, a hundred or more characters: named whole,
        the page's command alone passes a 160-character note. The first page's text is the
        command as run; a later page keeps its path and query and loses the token's value."""
        token = base64.urlsafe_b64encode(json.dumps({"v": "meta.k8s.io/v1", "rv": 123456789, "start": "shop/web-7d9f8c6b5-abcde\u0000"}).encode()).decode()
        self.assertGreaterEqual(len(token), 100, token)
        query = {"fieldSelector": "status.phase=Running"}
        first, later = cr.list_argv("pods", query=query), cr.list_argv("pods", continue_token=token, query=query)
        self.assertEqual(shlex.join(first), cr.failed_page_text(first))
        self.assertGreater(len(shlex.join(later)), 160)
        self.assertEqual(f"kubectl get --raw '/api/v1/pods?limit=500&fieldSelector=status.phase%3DRunning&continue={cr.CONTINUE_ELIDED}'", cr.failed_page_text(later))
        self.assertEqual("kubectl get node -o json", cr.failed_page_text(["kubectl", "get", "node", "-o", "json"]))

    def test_a_repeated_continue_token_ends_the_read_closed(self):
        run, calls = self.scripted({
            ("/api/v1/pods", ""): page(["a"], continue_token="t1"),
            ("/api/v1/pods", "t1"): page(["b"], continue_token="t1"),
        })
        parsed, result = cr.paged_dump(["pods"], run=run)
        self.assertIsNone(parsed)
        self.assertEqual(cr.PAGE_LOOP_TEXT, result.stderr)
        self.assertEqual(2, len(calls))

    def test_the_page_ceiling_ends_an_endless_server_closed(self):
        counter = {"n": 0}

        def run(argv, **kwargs):
            counter["n"] += 1
            return cr.Run(argv, 0, page(["x"], continue_token=f"t{counter['n']}"), "", 0.0)

        with mock.patch.object(cr, "MAX_PAGES", 5):
            parsed, result = cr.paged_dump(["pods"], run=run)
        self.assertIsNone(parsed)
        self.assertEqual(cr.PAGE_CEILING_TEXT, result.stderr)
        self.assertEqual(5, counter["n"])

    def test_a_callers_lower_ceiling_ends_the_read_closed_and_names_itself(self):
        """A caller that would rather not evaluate than read that much passes its own ceiling:
        the read stops there and its error names the caller's number, and a read that fits
        under the ceiling is returned whole."""
        ceiling = 2
        counter = {"n": 0}

        def endless(argv, **kwargs):
            counter["n"] += 1
            return cr.Run(argv, 0, page(["x"], continue_token=f"t{counter['n']}"), "", 0.0)

        parsed, result = cr.paged_dump(["pods"], run=endless, max_pages=ceiling)
        self.assertIsNone(parsed)
        self.assertEqual(cr.PAGE_CEILING_FORMAT.format(pages=ceiling), result.stderr)
        self.assertEqual(ceiling, counter["n"])
        run, _ = self.scripted({
            ("/api/v1/pods", ""): page(["a"], continue_token="t1"),
            ("/api/v1/pods", "t1"): page(["b"]),
        })
        parsed, _ = cr.paged_dump(["pods"], run=run, max_pages=ceiling)
        self.assertEqual(2, len(parsed["items"]))

    def test_the_summary_digest_follows_the_content(self):
        one, _ = self.scripted({("/api/v1/pods", ""): page(["a"])})
        same, _ = self.scripted({("/api/v1/pods", ""): page(["a"])})
        other, _ = self.scripted({("/api/v1/pods", ""): page(["b"])})
        digest = lambda run: cr.paged_dump(["pods"], run=run)[1].stdout.rsplit(" ", 1)[1]  # noqa: E731
        self.assertEqual(digest(one), digest(same))
        self.assertNotEqual(digest(one), digest(other))
        self.assertEqual(hashlib.sha256(page(["a"]).encode()).hexdigest(), digest(one))

    def test_a_query_rides_on_every_page_and_nodes_page_smaller(self):
        self.assertEqual(
            ["kubectl", "get", "--raw", "/api/v1/events?limit=500&fieldSelector=type%3DWarning&continue=T"],
            cr.list_argv("events", continue_token="T", query={"fieldSelector": "type=Warning"}),
        )
        self.assertEqual("/api/v1/nodes?limit=100", cr.list_argv("nodes")[3])
        self.assertEqual("/api/v1/nodes?limit=7", cr.list_argv("no", limit=7)[3])

    def test_a_query_rides_on_a_continue_page(self):
        run, calls = self.scripted({
            ("/api/v1/events", ""): page(["e1"], continue_token="t1"),
            ("/api/v1/events", "t1"): page(["e2"]),
        })
        parsed, _ = cr.paged_dump(["events"], run=run, query={"fieldSelector": "type=Warning"})
        self.assertEqual(["e1", "e2"], [i["metadata"]["name"] for i in parsed["items"]])
        self.assertEqual(
            ["/api/v1/events?limit=500&fieldSelector=type%3DWarning",
             "/api/v1/events?limit=500&fieldSelector=type%3DWarning&continue=t1"],
            [argv[3] for argv, _ in calls],
        )

    def test_every_kind_list_a_collector_pages_resolves(self):
        """The collectors' kind lists are constants; a misspelt one fails here,
        not inside a sweep."""
        lists = []
        for name in ("collect", "fleet_waste", "fleet_stockout", "upgrade_retrospective", "patch_readiness"):
            mod = load_collector(name)
            if name == "collect":
                lists += [mod.DUMP_COMMAND_KINDS, mod.COMPLIANCE_DUMP_KINDS, mod.RBAC_DUMP_KINDS,
                          mod.NETPOL_DUMP_KINDS, mod.SERVICE_DUMP_KINDS, mod.SERVICEACCOUNT_DUMP_KINDS]
            elif name == "fleet_waste":
                lists.append(mod.CLUSTER_DUMP_KINDS)
            elif name == "fleet_stockout":
                lists.append(",".join(mod.PAGED_DUMP_KINDS))
            elif name == "patch_readiness":
                lists.append(",".join(mod.SYSTEM_CRD_WEBHOOK_KINDS))
            else:
                lists += [kinds for _, kinds, _ in mod.KUBECTL_READS]
        report = load_collector("fleet_upgrade_report")
        lists += [report.KUBECTL_RESOURCES, report.KUBECTL_WEBHOOK_RESOURCES,
                  *(resources for _, resources, mode in report.LATER_READS if mode != report.READ_MODE_NODE_JSONPATH)]
        self.assertTrue(lists)
        for kinds in lists:
            for kind in kinds.split(","):
                with self.subTest(kind=kind):
                    self.assertIn(cr.canonical_resource(kind), cr.LIST_KINDS)

    def test_the_collectors_spellings_resolve_and_unknown_kinds_do_not(self):
        for spelled, canonical in (("deploy", "deployments"), ("sts", "statefulsets"), ("ds", "daemonsets"),
                                   ("cronjob", "cronjobs"), ("pod", "pods"), ("pdb", "poddisruptionbudgets"),
                                   ("svc", "services"), ("ns", "namespaces"), ("sa", "serviceaccounts"),
                                   ("pvc", "persistentvolumeclaims"), ("pv", "persistentvolumes"), ("hpa", "horizontalpodautoscalers"),
                                   ("netpol", "networkpolicies"), ("resourcequota", "resourcequotas"), ("limitrange", "limitranges"),
                                   ("ingress", "ingresses"), ("storageclass", "storageclasses"), ("node", "nodes"),
                                   ("daemonset", "daemonsets"), ("namespace", "namespaces"), ("networkpolicy", "networkpolicies"),
                                   ("statefulset", "statefulsets")):
            self.assertEqual(canonical, cr.canonical_resource(spelled))
        for unknown in ("secrets", "secret", "computeclasses", "gcp", "ccnp", "rootsyncs", "configmaps"):
            with self.subTest(unknown=unknown):
                with self.assertRaises(ValueError):
                    cr.canonical_resource(unknown)

    def test_the_command_text_names_each_kinds_first_page(self):
        # A chain exports the kubeconfig once, in a subshell, so every read
        # runs against the audited cluster when the line is pasted unchanged,
        # the pasting shell keeps its own context, and the path is spelled
        # once however many kinds the chain reads (the published command cap).
        self.assertEqual(
            "( export KUBECONFIG=/k/c; kubectl get --raw '/apis/apps/v1/deployments?limit=500'; kubectl get --raw '/api/v1/pods?limit=500' )",
            cr.paged_command_text(["deploy", "pods"], kubeconfig="/k/c"),
        )
        # One kind is one simple command, and a leading assignment scopes to it.
        self.assertEqual(
            "KUBECONFIG=/k/c kubectl get --raw '/api/v1/pods?limit=500'",
            cr.paged_command_text(["pods"], kubeconfig="/k/c"),
        )
        self.assertEqual(
            "kubectl get --raw '/apis/apps/v1/deployments?limit=500'; kubectl get --raw '/api/v1/pods?limit=500'",
            cr.paged_command_text(["deploy", "pods"]),
        )
        # A path the shell would split is quoted, in either form.
        self.assertEqual(
            "( export KUBECONFIG='/k dir/c'; kubectl get --raw '/apis/apps/v1/deployments?limit=500'; kubectl get --raw '/api/v1/pods?limit=500' )",
            cr.paged_command_text(["deploy", "pods"], kubeconfig="/k dir/c"),
        )

    def test_the_recorded_chain_runs_every_read_under_the_kubeconfig_and_leaves_the_shell_alone(self):
        """The chain as bash runs it: a fake kubectl prints the KUBECONFIG it saw, each read
        sees the recorded path, and the caller's own KUBECONFIG is what it was after."""
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "kubectl")
            with open(fake, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\necho \"$KUBECONFIG\"\n")
            os.chmod(fake, 0o755)
            line = cr.paged_command_text(["deploy", "pods", "nodes"], kubeconfig="/k/c")
            proc = subprocess.run(
                ["bash", "-c", line + "; echo \"after=$KUBECONFIG\""],
                capture_output=True, text=True, check=True,
                env={"PATH": tmp + os.pathsep + os.environ.get("PATH", ""), "KUBECONFIG": "outer"},
            )
        self.assertEqual(["/k/c", "/k/c", "/k/c", "after=outer"], proc.stdout.split())

    def test_the_legacy_dump_adapter_feeds_the_real_paging(self):
        calls = []

        def legacy(argv, **kwargs):
            calls.append(argv)
            items = [
                {"kind": "Deployment", "apiVersion": "apps/v1", "metadata": {"name": "web", "managedFields": [1]}},
                {"kind": "Pod", "apiVersion": "v1", "metadata": {"name": "web-1"}},
                {"kind": "ComputeClass", "metadata": {"name": "cc"}},
            ]
            return cr.Run(argv, 0, json.dumps({"kind": "List", "items": items}), "", 0.0)

        parsed, result = paged_dump_over()(["deploy", "pods"], run=legacy, env={"A": "b"})
        self.assertEqual([["kubectl", "get", "deploy,pods", "-A", "-o", "json"]], calls)
        self.assertEqual([("Deployment", "web"), ("Pod", "web-1")], [(i["kind"], i["metadata"]["name"]) for i in parsed["items"]])
        self.assertNotIn("managedFields", parsed["items"][0]["metadata"])
        self.assertEqual("--raw", result.argv[2])


class PagedReadsAreWithinThePolicyTest(unittest.TestCase):
    """The table here and the credential proxy's allowlist are one set, and
    every argv a paged read issues passes the policy as it stands."""

    def test_the_kind_table_is_the_policy_allowlist(self):
        self.assertEqual({k.path for k in cr.LIST_KINDS.values()}, command_policy.KUBECTL_RAW_COLLECTIONS)

    def test_every_page_argv_is_admitted(self):
        for resource in cr.LIST_KINDS:
            for argv in (
                cr.list_argv(resource),
                cr.list_argv(resource, continue_token="eyJ2IjoibWV0YS5rOHMuaW8vdjEiLCJydiI6MX0"),
                cr.list_argv(resource, query={"fieldSelector": "type=Warning", "labelSelector": "a.b/c!=d,e in (f,g)"}),
            ):
                with self.subTest(argv=argv):
                    decision = command_policy.evaluate(argv)
                    self.assertTrue(decision.allowed, decision.message)

    def test_secrets_are_in_neither_table(self):
        self.assertNotIn("secrets", cr.LIST_KINDS)
        self.assertNotIn("secrets", cr.RESOURCE_ALIASES.values())
        self.assertFalse(any(path.endswith("/secrets") for path in command_policy.KUBECTL_RAW_COLLECTIONS))

    def test_every_alias_names_a_listed_kind(self):
        for alias, canonical in cr.RESOURCE_ALIASES.items():
            self.assertIn(canonical, cr.LIST_KINDS, alias)


class DefaultRunTest(unittest.TestCase):
    def test_a_timeout_that_wrote_output_returns_text(self):
        with mock.patch.object(subprocess, "run", side_effect=TIMED_OUT):
            result = cr.default_run(["gcloud"], timeout=1)
        self.assertEqual((result.rc, result.stdout, result.stderr), (cr.TIMEOUT_RC, "partial", "WARNING: zone did not respond"))

    def test_a_timeout_that_wrote_nothing_returns_empty_text(self):
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(["gcloud"], 1)):
            result = cr.default_run(["gcloud"], timeout=1)
        self.assertEqual((result.rc, result.stdout, result.stderr), (cr.TIMEOUT_RC, "", ""))

    def test_a_completed_run_passes_its_text_through(self):
        done = subprocess.CompletedProcess(["gcloud"], 3, stdout="[]", stderr="warn")
        with mock.patch.object(subprocess, "run", return_value=done):
            result = cr.default_run(["gcloud"], timeout=5)
        self.assertEqual((result.rc, result.stdout, result.stderr), (3, "[]", "warn"))

    def test_a_missing_binary_is_a_failed_run_not_a_raise(self):
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError(2, "No such file", "gcloud")):
            result = cr.default_run(["gcloud"], timeout=5)
        self.assertEqual((result.rc, result.stdout), (-1, ""))
        self.assertIn("No such file", result.stderr)

    def test_env_and_timeout_reach_the_child(self):
        done = subprocess.CompletedProcess(["gcloud"], 0, stdout="", stderr="")
        given = {"KUBECONFIG": "/k"}
        with mock.patch.object(subprocess, "run", return_value=done) as run:
            cr.default_run(["gcloud"], env=given, timeout=7)
        self.assertEqual(run.call_args.kwargs["env"], {"KUBECONFIG": "/k", cr.SHIM_RETRY_DEADLINE_ENV: "0"})
        self.assertEqual(run.call_args.kwargs["timeout"], 7)
        self.assertEqual(given, {"KUBECONFIG": "/k"}, "the caller's dict was written to")

    def test_the_timeout_has_no_default(self):
        with self.assertRaises(TypeError):
            cr.default_run(["gcloud"])


class ShimDeadlineTest(unittest.TestCase):
    """Every child `default_run` starts is told the shim's retry deadline, derived from the
    cap: a read with no `env` inherits the process environment plus the variable, a read
    handed one gets its dict plus the variable, and a caller that named one keeps it."""

    NAME = cr.SHIM_RETRY_DEADLINE_ENV
    DONE = subprocess.CompletedProcess(["gcloud"], 0, stdout="", stderr="")

    def child_env_of(self, **kwargs):
        with mock.patch.object(subprocess, "run", return_value=self.DONE) as run:
            cr.default_run(["gcloud"], **kwargs)
        return run.call_args.kwargs["env"]

    def test_the_variable_is_the_shim_s(self):
        self.assertEqual(client.RETRY_DEADLINE_ENV, cr.SHIM_RETRY_DEADLINE_ENV)

    def test_the_deadline_is_the_cap_less_the_gcloud_run_bound_and_never_negative(self):
        self.assertEqual(300, cr.BROKER_GCLOUD_RUN_S)
        self.assertEqual([0, 0, 0, 100], [cr.shim_retry_deadline(t) for t in (60, 240, 300, 400)])
        self.assertEqual(cr.shim_retry_deadline(400), cr.shim_retry_deadline(400.9), "a float cap is read as its whole seconds")

    def test_a_read_with_no_env_inherits_the_process_environment_plus_the_deadline(self):
        with mock.patch.dict(os.environ, {"COLLECTOR_TEST_MARK": "1"}):
            os.environ.pop(self.NAME, None)
            env = self.child_env_of(timeout=120)
            self.assertNotIn(self.NAME, os.environ, "the process environment was written to")
            self.assertEqual({**os.environ, self.NAME: "0"}, env)
        self.assertEqual("1", env["COLLECTOR_TEST_MARK"])

    def test_a_read_handed_an_env_gets_it_plus_the_deadline(self):
        env = self.child_env_of(env={"KUBECONFIG": "/k", "PATH": "/bin"}, timeout=400)
        self.assertEqual({"KUBECONFIG": "/k", "PATH": "/bin", self.NAME: "100"}, env)

    def test_a_caller_s_own_deadline_is_kept(self):
        self.assertEqual("20", self.child_env_of(env={self.NAME: "20"}, timeout=60)[self.NAME])
        with mock.patch.dict(os.environ, {self.NAME: "20"}):
            self.assertEqual("20", self.child_env_of(timeout=60)[self.NAME])

    def test_no_retry_fits_under_the_deadline_of_any_collector_s_cap(self):
        shortest = client.BROKER_ADMISSION_WAIT_SECONDS + client.RETRY_JITTER_FLOOR * client.RETRY_BACKOFF_BASE_SECONDS
        for name, timeout_const in COLLECTORS.items():
            with self.subTest(collector=name):
                deadline = float(cr.shim_retry_deadline(getattr(load_collector(name), timeout_const)))
                self.assertGreater(shortest, deadline)
                self.assertIsNone(client.retry_wait(1, 0.0, None, random.Random(1), lambda: 0.0, deadline=deadline))
                self.assertIsNone(client.retry_wait(1, 0.0, "5", random.Random(1), lambda: 0.0, deadline=deadline), "the gate's shortest wait fits")


class ListedNodePoolsTest(unittest.TestCase):
    """A cluster's node pools come from the listing that discovered it, or the
    caller runs the per-cluster read (#4081)."""

    ARGV = ["gcloud", "container", "clusters", "list", "--project", "p", "--format", "json"]

    def test_listing_fields_keeps_absent_distinct_from_empty(self):
        self.assertNotIn(cr.LISTED_NODE_POOLS_KEY, cr.listing_fields({"name": "c"}, self.ARGV))
        self.assertEqual(cr.listing_fields({"name": "c", "nodePools": []}, self.ARGV)[cr.LISTED_NODE_POOLS_KEY], [])

    def test_listed_pools_read_as_a_successful_call_naming_the_listing(self):
        pools = [{"name": "b", "config": {"machineType": "e2"}}, {"name": "a"}]
        cluster = {"name": "c", **cr.listing_fields({"nodePools": pools}, self.ARGV)}
        result, why = cr.listed_node_pools(cluster)
        self.assertEqual(why, "")
        self.assertEqual((result.argv, result.rc, result.stderr), (self.ARGV, 0, ""))
        self.assertEqual(json.loads(result.stdout), pools)
        self.assertEqual(result.stdout, json.dumps(pools, sort_keys=True))

    def test_absent_or_non_list_pools_leave_the_read_to_the_caller(self):
        for cluster, why in (
            ({"name": "c", **cr.listing_fields({}, self.ARGV)}, "absent"),
            ({"name": "c", **cr.listing_fields({"nodePools": {"x": 1}}, self.ARGV)}, "dict, not a list"),
        ):
            with self.subTest(why=why):
                result, reason = cr.listed_node_pools(cluster)
                self.assertIsNone(result)
                self.assertIn(why, reason)


class RunAndGateTest(unittest.TestCase):
    def run_of(self, rc, stdout="", stderr=""):
        return cr.Run(["gcloud"], rc, stdout, stderr, 0.0)

    def test_a_failed_command_gates_closed(self):
        parsed, result = cr.run_and_gate(["gcloud"], run=lambda argv, **_: self.run_of(1, "[]"))
        self.assertEqual((parsed, result.rc), (None, 1))

    def test_empty_and_non_json_output_gate_closed(self):
        for stdout in ("", "   ", "not json"):
            parsed, _ = cr.run_and_gate(["gcloud"], run=lambda argv, **_: self.run_of(0, stdout))
            self.assertIsNone(parsed, stdout)

    def test_json_output_is_parsed(self):
        parsed, _ = cr.run_and_gate(["gcloud"], run=lambda argv, **_: self.run_of(0, '{"a": [1]}'))
        self.assertEqual(parsed, {"a": [1]})

    def test_env_is_passed_only_when_given(self):
        calls = []

        def run(argv, **kw):
            calls.append(kw)
            return self.run_of(0, "[]")

        cr.run_and_gate(["gcloud"], run=run)
        cr.run_and_gate(["gcloud"], run=run, env={"A": "1"})
        self.assertEqual(calls, [{}, {"env": {"A": "1"}}])


class CollectorsBindTheSharedNamesTest(unittest.TestCase):
    """Each collector addresses the shared plumbing through its own module name,
    so its tests and fakes keep working, and binds its own timeout."""

    def test_every_collector_binds_run_and_default_run(self):
        for name, timeout_const in COLLECTORS.items():
            with self.subTest(collector=name):
                mod = load_collector(name)
                self.assertIs(mod.Run, cr.Run)
                self.assertIsInstance(mod.default_run, functools.partial)
                self.assertIs(mod.default_run.func, cr.default_run)
                self.assertEqual(mod.default_run.keywords, {"timeout": getattr(mod, timeout_const)})
                self.assertEqual(bound_timeout_name(mod), timeout_const)
                if hasattr(mod, "Discovery"):
                    self.assertIs(mod.Discovery, cr.Discovery)
                if name != "collect" and hasattr(mod, "run_and_gate"):
                    self.assertIs(mod.run_and_gate, cr.run_and_gate)

    def test_no_skill_script_defines_a_copy_of_the_shared_names(self):
        self.assertTrue(any(p.parent.name != "scripts" for p in SKILL_SCRIPTS), "the scan does not reach nested packages")
        self.assertEqual({}, copies_in(SKILL_SCRIPTS), "these skill scripts grew a copy of a name collector_run owns")

    def test_collectors_reach_the_shared_names_only_through_their_bindings(self):
        """A body that reaches the module directly skips the collector's binding, so
        a test that patches `<collector>.default_run` would run the real subprocess
        and still pass."""
        self.assertEqual({}, strays_in(SKILL_SCRIPTS), "collector_run reached outside the module-level import and bindings")

    def test_the_guards_refuse_the_shapes_they_exist_for(self):
        """One planted file per hole: a copy in a nested package, a namedtuple copy,
        a wrapped binding that is not `functools.partial`, a from-import alias
        inside a function, and an aliased module import."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            nested = root / "skill" / "scripts" / "rules"
            nested.mkdir(parents=True)
            (nested / "deep.py").write_text("def default_run(argv, *, timeout=1):\n    return None\n")
            (root / "skill" / "scripts" / "tuple.py").write_text(
                "import collections\nRun = collections.namedtuple('Run', 'argv rc stdout stderr duration_s')\n")
            (root / "skill" / "scripts" / "fromimp.py").write_text(
                "def go(argv):\n    from collector_run import default_run as _r\n    return _r(argv, timeout=1)\n")
            (root / "skill" / "scripts" / "alias.py").write_text(
                "import collector_run as cr\n\n\ndef go(argv):\n    return cr.default_run(argv, timeout=1)\n")
            (root / "skill" / "scripts" / "wrapped.py").write_text(
                "import collector_run\ndefault_run = retrying(collector_run.default_run)\n")
            (root / "skill" / "scripts" / "fine.py").write_text(
                "import collector_run\nRun = collector_run.Run\n"
                "default_run = functools.partial(collector_run.default_run, timeout=5)\n")
            paths = sorted(root.glob("skill/scripts/**/*.py"))
            self.assertEqual(
                {"skill/scripts/rules/deep.py": ["default_run"], "skill/scripts/tuple.py": ["Run = ..."],
                 "skill/scripts/wrapped.py": ["default_run = ..."]},
                copies_in(paths, root=root))
            self.assertEqual(
                {"skill/scripts/alias.py": ["1:import collector_run outside the module-level plain import"],
                 "skill/scripts/fromimp.py": ["2:from collector_run import ..."]},
                strays_in(paths, root=root))


class SurgeQuotaHelperTest(unittest.TestCase):
    """Shared regional GCE quota fetcher and node-pool surge/blue-green headroom evaluator."""

    def _run_of(self, rc, stdout="", stderr=""):
        return cr.Run(["gcloud"], rc, stdout, stderr, 0.0)

    def test_region_of_strips_zone_suffix_and_preserves_region(self):
        self.assertEqual(cr.region_of("us-central1-a"), "us-central1")
        self.assertEqual(cr.region_of("us-central1"), "us-central1")
        self.assertEqual(cr.region_of("europe-west4-c"), "europe-west4")
        self.assertEqual(cr.region_of("northamerica-northeast1-b"), "northamerica-northeast1")
        self.assertEqual(cr.region_of(""), "")

    def test_fetch_region_quotas_handles_ok_and_failure_paths(self):
        quotas = [{"metric": "CPUS", "limit": 24.0, "usage": 10.0}]
        parsed, res, detail = cr.fetch_region_quotas(
            "acme", "us-central1",
            run=lambda argv, **_: self._run_of(0, json.dumps({"quotas": quotas})),
        )
        self.assertEqual((parsed, res.rc, detail), (quotas, 0, None))

        for case, result, expected in (
            ("rc-fail", self._run_of(1, "", "PERMISSION_DENIED: compute.regions.get"), "PERMISSION_DENIED"),
            ("bad-json", self._run_of(0, "not-json"), "no parseable output"),
            ("no-quotas-list", self._run_of(0, json.dumps({"name": "us-central1"})), "no quotas list"),
        ):
            with self.subTest(case=case):
                parsed, _, detail = cr.fetch_region_quotas("acme", "us-central1", run=lambda argv, **_: result)
                self.assertIsNone(parsed)
                self.assertIn(expected, detail)

    def test_machine_type_vcpus_and_family(self):
        for mt, expected_vcpus, expected_family in (
            ("c3-standard-176", 176, "c3"),
            ("c3-standard-176-lssd", 176, "c3"),
            ("n2-highmem-16", 16, "n2"),
            ("e2-custom-6-16384", 6, "e2"),
            ("n2d-custom-8-32768-ext", 8, "n2d"),
            ("custom-4-16384", 4, "n1"),
            ("a2-highgpu-4g", 48, "a2"),
            ("a3-highgpu-1g", 26, "a3"),
            ("a3-highgpu-2g", 52, "a3"),
            ("a3-highgpu-4g", 104, "a3"),
            ("a3-highgpu-8g", 208, "a3"),
            ("a4-highgpu-8g", 224, "a4"),
            ("c4d-standard-16", 16, "c4d"),
            ("n4d-highmem-32", 32, "n4d"),
            ("x4-megamem-960-metal", 960, "x4"),
            ("h4d-highmem-192", 192, "h4d"),
            ("g2-standard-24", 24, "g2"),
            ("e2-micro", None, "e2"),
            ("f1-micro", None, "n1"),
            ("", None, ""),
        ):
            with self.subTest(machine_type=mt):
                self.assertEqual(cr.machine_type_vcpus(mt), expected_vcpus)
                self.assertEqual(cr.machine_family(mt), expected_family)

    def test_pool_upgrade_settings_defaults_and_variants(self):
        self.assertEqual(cr.pool_upgrade_settings({}), {"strategy": "SURGE", "max_surge": 1, "max_unavailable": 0, "autoscaled_blue_green": False})
        self.assertEqual(cr.pool_upgrade_settings({"upgradeSettings": {}}), {"strategy": "SURGE", "max_surge": 1, "max_unavailable": 0, "autoscaled_blue_green": False})
        self.assertEqual(cr.pool_upgrade_settings({"upgradeSettings": {"maxSurge": 0, "maxUnavailable": 1}}), {"strategy": "SURGE", "max_surge": 0, "max_unavailable": 1, "autoscaled_blue_green": False})
        self.assertEqual(cr.pool_upgrade_settings({"upgradeSettings": {"maxSurge": 2, "maxUnavailable": 0}}), {"strategy": "SURGE", "max_surge": 2, "max_unavailable": 0, "autoscaled_blue_green": False})
        self.assertEqual(cr.pool_upgrade_settings({"upgradeSettings": {"strategy": "BLUE_GREEN"}}), {"strategy": "BLUE_GREEN", "max_surge": 1, "max_unavailable": 0, "autoscaled_blue_green": False})
        self.assertEqual(
            cr.pool_upgrade_settings({"upgradeSettings": {"strategy": "BLUE_GREEN", "blueGreenSettings": {"autoscaledRolloutPolicy": {}}}}),
            {"strategy": "BLUE_GREEN", "max_surge": 1, "max_unavailable": 0, "autoscaled_blue_green": True},
        )

    def test_pool_surge_nodes_needed_bounds_by_live_nodes_per_zone(self):
        cluster_zonal = {"location": "us-central1-a"}
        cluster_regional = {"location": "us-central1"}
        # Scale-to-zero pool with maxSurge=1 needs 0 surge nodes when MIG size is 0.
        url_a = "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instanceGroupManagers/gke-c-p1-grp"
        url_b = "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-b/instanceGroupManagers/gke-c-p1-grp"
        zero_pool = {"name": "scale-zero", "initialNodeCount": 3, "instanceGroupUrls": [url_a], "upgradeSettings": {"maxSurge": 1}}
        mig_zero = cr.parse_mig_sizes([{"selfLink": url_a, "targetSize": 0}])
        surge, live, settings = cr.pool_surge_nodes_needed(zero_pool, cluster_zonal, mig_sizes=mig_zero)
        self.assertEqual((surge, live, settings["strategy"]), (0, 0, "SURGE"))
        # Regional 2-zone pool with maxSurge=3 but only 2 live nodes per zone needs min(3, 2) * 2 = 4 surge nodes.
        reg_pool = {"name": "app", "locations": ["us-central1-a", "us-central1-b"], "instanceGroupUrls": [url_a, url_b], "upgradeSettings": {"maxSurge": 3}}
        mig_two = cr.parse_mig_sizes([{"selfLink": url_a, "targetSize": 2}, {"selfLink": url_b, "targetSize": 2}])
        surge, live, settings = cr.pool_surge_nodes_needed(reg_pool, cluster_regional, mig_sizes=mig_two)
        self.assertEqual((surge, live, settings["strategy"]), (4, 4, "SURGE"))
        # Standard blue-green duplicates the entire live pool across all zones.
        bg_pool = {"name": "bg", "instanceGroupUrls": [url_a, url_b], "upgradeSettings": {"strategy": "BLUE_GREEN"}}
        mig_bg = cr.parse_mig_sizes([{"selfLink": url_a, "targetSize": 3}, {"selfLink": url_b, "targetSize": 2}])
        surge, live, settings = cr.pool_surge_nodes_needed(bg_pool, cluster_regional, mig_sizes=mig_bg)
        self.assertEqual((surge, live, settings["strategy"]), (5, 5, "BLUE_GREEN"))
        # Autoscaled blue-green policy does not duplicate up front.
        bg_auto = {"name": "bg-auto", "instanceGroupUrls": [url_a], "upgradeSettings": {"strategy": "BLUE_GREEN", "blueGreenSettings": {"autoscaledRolloutPolicy": {}}}}
        mig_four = cr.parse_mig_sizes([{"selfLink": url_a, "targetSize": 4}])
        surge, live, settings = cr.pool_surge_nodes_needed(bg_auto, cluster_zonal, mig_sizes=mig_four)
        self.assertEqual((surge, live, settings["strategy"]), (0, 4, "BLUE_GREEN"))
        # Live nodes fallback when MIG sizes are absent.
        nodes = [
            {"metadata": {"labels": {"cloud.google.com/gke-nodepool": "app", "topology.kubernetes.io/zone": "us-central1-a"}}},
            {"metadata": {"labels": {"cloud.google.com/gke-nodepool": "app", "topology.kubernetes.io/zone": "us-central1-b"}}},
        ]
        surge, live, settings = cr.pool_surge_nodes_needed(reg_pool, cluster_regional, nodes=nodes)
        self.assertEqual((surge, live, settings["strategy"]), (2, 2, "SURGE"))

    def test_evaluate_pool_surge_quota_cpu_family_spot_gpu_disk_and_ip(self):
        cluster_pub = {"name": "c1", "location": "us-central1-a", "privateClusterConfig": {"enablePrivateNodes": False}}
        cluster_priv = {"name": "c2", "location": "us-central1-a", "privateClusterConfig": {"enablePrivateNodes": True}}
        # C3 surge shortfall: 1x c3-standard-176 needs 176 C3_CPUS, only 124 left (176/300 used).
        c3_pool = {
            "name": "surge-quota-pool",
            "initialNodeCount": 1,
            "config": {"machineType": "c3-standard-176", "diskType": "pd-balanced", "diskSizeGb": 100},
            "upgradeSettings": {"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
        }
        quotas = cr.index_region_quotas([
            {"metric": "CPUS", "limit": 1000.0, "usage": 176.0},
            {"metric": "C3_CPUS", "limit": 300.0, "usage": 176.0},
            {"metric": "DISKS_TOTAL_GB", "limit": 10000.0, "usage": 100.0},
            {"metric": "IN_USE_ADDRESSES", "limit": 50.0, "usage": 1.0},
        ])
        res = cr.evaluate_pool_surge_quota(c3_pool, cluster_pub, quotas)
        self.assertIsNotNone(res)
        self.assertEqual([s["metric"] for s in res["shortfalls"]], ["C3_CPUS"])
        self.assertEqual((res["shortfalls"][0]["needed"], res["shortfalls"][0]["headroom"]), (176.0, 124.0))
        self.assertIn("surge-quota-pool", cr.format_surge_quota_shortfall(res))
        self.assertIn("C3_CPUS", cr.format_surge_quota_shortfall(res))

        # Spot pool uses PREEMPTIBLE_CPUS when limit > 0, and falls back to CPUS when PREEMPTIBLE_CPUS limit is 0.
        spot_pool = {
            "name": "spot-pool",
            "initialNodeCount": 2,
            "config": {"machineType": "n2-standard-8", "spot": True, "diskType": "pd-ssd", "diskSizeGb": 200},
            "upgradeSettings": {"maxSurge": 2},
        }
        spot_quotas = cr.index_region_quotas([
            {"metric": "PREEMPTIBLE_CPUS", "limit": 24.0, "usage": 16.0},
            {"metric": "N2_CPUS", "limit": 200.0, "usage": 16.0},
            {"metric": "SSD_TOTAL_GB", "limit": 500.0, "usage": 400.0},
            {"metric": "IN_USE_ADDRESSES", "limit": 4.0, "usage": 3.0},
        ])
        spot_res = cr.evaluate_pool_surge_quota(spot_pool, cluster_pub, spot_quotas)
        self.assertEqual([s["metric"] for s in spot_res["shortfalls"]], ["PREEMPTIBLE_CPUS", "SSD_TOTAL_GB", "IN_USE_ADDRESSES"])
        # Private nodes skip IN_USE_ADDRESSES.
        priv_res = cr.evaluate_pool_surge_quota(spot_pool, cluster_priv, spot_quotas)
        self.assertEqual([s["metric"] for s in priv_res["shortfalls"]], ["PREEMPTIBLE_CPUS", "SSD_TOTAL_GB"])

        # GPU shortfall on NVIDIA_L4_GPUS.
        gpu_pool = {
            "name": "gpu-pool",
            "initialNodeCount": 2,
            "config": {
                "machineType": "g2-standard-8",
                "accelerators": [{"acceleratorType": "nvidia-l4", "acceleratorCount": "2"}],
            },
            "upgradeSettings": {"strategy": "BLUE_GREEN"},
        }
        gpu_quotas = cr.index_region_quotas([
            {"metric": "CPUS", "limit": 200.0, "usage": 16.0},
            {"metric": "NVIDIA_L4_GPUS", "limit": 6.0, "usage": 4.0},
        ])
        gpu_res = cr.evaluate_pool_surge_quota(gpu_pool, cluster_priv, gpu_quotas)
        self.assertEqual([s["metric"] for s in gpu_res["shortfalls"]], ["NVIDIA_L4_GPUS"])
        self.assertEqual((gpu_res["surge_nodes"], gpu_res["shortfalls"][0]["needed"]), (2, 4.0))

        # Autopilot cluster is always None.
        self.assertIsNone(cr.evaluate_pool_surge_quota(c3_pool, {**cluster_pub, "autopilot": {"enabled": True}}, quotas))

    def test_dedicated_family_does_not_draw_from_n1_e2_cpus_quota_and_respects_default_enable_private_nodes(self):
        # Dedicated family (c3-standard-176) with ample C3_CPUS headroom must NOT
        # fail against a small default N1/E2 CPUS quota (limit=24, usage=0).
        c3_pool = {
            "name": "c3-pool",
            "initialNodeCount": 1,
            "config": {"machineType": "c3-standard-176", "diskType": "pd-balanced", "diskSizeGb": 100},
            "upgradeSettings": {"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
        }
        default_net_private = {"name": "c-priv", "location": "us-central1-a", "networkConfig": {"defaultEnablePrivateNodes": True}}
        quotas = cr.index_region_quotas([
            {"metric": "CPUS", "limit": 24.0, "usage": 0.0},
            {"metric": "C3_CPUS", "limit": 500.0, "usage": 176.0},
            {"metric": "SSD_TOTAL_GB", "limit": 4096.0, "usage": 100.0},
            {"metric": "IN_USE_ADDRESSES", "limit": 1.0, "usage": 1.0},
        ])
        self.assertIsNone(cr.evaluate_pool_surge_quota(c3_pool, default_net_private, quotas))

        # Spot pool on a dedicated family (n2-standard-8) with PREEMPTIBLE_CPUS
        # limit=0 falls back to N2_CPUS, never N1/E2 CPUS.
        spot_n2 = {
            "name": "spot-n2",
            "initialNodeCount": 4,
            "config": {"machineType": "n2-standard-8", "spot": True, "diskType": "pd-balanced", "diskSizeGb": 100},
            "upgradeSettings": {"strategy": "BLUE_GREEN"},
        }
        spot_quotas = cr.index_region_quotas([
            {"metric": "CPUS", "limit": 8.0, "usage": 0.0},
            {"metric": "PREEMPTIBLE_CPUS", "limit": 0.0, "usage": 0.0},
            {"metric": "N2_CPUS", "limit": 200.0, "usage": 32.0},
            {"metric": "SSD_TOTAL_GB", "limit": 4096.0, "usage": 400.0},
        ])
        self.assertIsNone(cr.evaluate_pool_surge_quota(spot_n2, default_net_private, spot_quotas))

    def test_newer_dedicated_families_use_family_cpus_never_general_cpus(self):
        cluster_priv = {"name": "c-priv", "location": "us-central1-a", "privateClusterConfig": {"enablePrivateNodes": True}}
        for machine_type, expected_metric, vcpus in (
            ("c4d-standard-16", "C4D_CPUS", 16.0),
            ("n4d-highmem-32", "N4D_CPUS", 32.0),
            ("x4-megamem-960-metal", "X4_CPUS", 960.0),
            ("h4d-highmem-192", "H4D_CPUS", 192.0),
        ):
            pool = {
                "name": f"pool-{expected_metric.lower()}",
                "initialNodeCount": 1,
                "config": {"machineType": machine_type, "diskType": "pd-balanced", "diskSizeGb": 100},
                "upgradeSettings": {"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
            }
            with self.subTest(case="shortfall-on-family-metric", machine_type=machine_type):
                quotas = cr.index_region_quotas([
                    {"metric": "CPUS", "limit": 10000.0, "usage": 0.0},
                    {"metric": expected_metric, "limit": vcpus, "usage": vcpus},
                    {"metric": "SSD_TOTAL_GB", "limit": 10000.0, "usage": 100.0},
                ])
                res = cr.evaluate_pool_surge_quota(pool, cluster_priv, quotas)
                self.assertIsNotNone(res)
                self.assertEqual([s["metric"] for s in res["shortfalls"]], [expected_metric])
                self.assertEqual((res["shortfalls"][0]["needed"], res["shortfalls"][0]["headroom"]), (vcpus, 0.0))

            with self.subTest(case="no-fallback-to-general-cpus", machine_type=machine_type):
                # Even when regional CPUS is exhausted (24/24) and <FAMILY>_CPUS
                # is absent from the quota table, dedicated families must not
                # produce a false CPUS shortfall.
                quotas_without_family = cr.index_region_quotas([
                    {"metric": "CPUS", "limit": 24.0, "usage": 24.0},
                    {"metric": "SSD_TOTAL_GB", "limit": 10000.0, "usage": 100.0},
                ])
                self.assertIsNone(cr.evaluate_pool_surge_quota(pool, cluster_priv, quotas_without_family))

        # N1 (including custom-*) and E2 still charge regional CPUS.
        for machine_type, expected_needed in (
            ("e2-standard-8", 8.0),
            ("e2-custom-4-8192", 4.0),
            ("n1-standard-8", 8.0),
            ("custom-4-8192", 4.0),
        ):
            pool = {
                "name": "gen-pool",
                "initialNodeCount": 1,
                "config": {"machineType": machine_type, "diskType": "pd-balanced", "diskSizeGb": 100},
                "upgradeSettings": {"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
            }
            quotas = cr.index_region_quotas([
                {"metric": "CPUS", "limit": 24.0, "usage": 22.0},
                {"metric": "SSD_TOTAL_GB", "limit": 10000.0, "usage": 100.0},
            ])
            with self.subTest(case="general-cpus-family", machine_type=machine_type):
                res = cr.evaluate_pool_surge_quota(pool, cluster_priv, quotas)
                self.assertIsNotNone(res)
                self.assertEqual([s["metric"] for s in res["shortfalls"]], ["CPUS"])
                self.assertEqual(res["shortfalls"][0]["needed"], expected_needed)

    def test_sub_8_gpu_a3_highgpu_shapes_check_a3_cpus_quota(self):
        cluster_priv = {"name": "c-gpu", "location": "us-central1-a", "privateClusterConfig": {"enablePrivateNodes": True}}
        for machine_type, expected_vcpus, gpus in (
            ("a3-highgpu-1g", 26.0, 1),
            ("a3-highgpu-2g", 52.0, 2),
            ("a3-highgpu-4g", 104.0, 4),
        ):
            pool = {
                "name": f"pool-{machine_type}",
                "initialNodeCount": 1,
                "config": {
                    "machineType": machine_type,
                    "accelerators": [{"acceleratorType": "nvidia-h100-80gb", "acceleratorCount": str(gpus)}],
                    "diskType": "pd-balanced",
                    "diskSizeGb": 100,
                },
                "upgradeSettings": {"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
            }
            quotas = cr.index_region_quotas([
                {"metric": "A3_CPUS", "limit": expected_vcpus, "usage": expected_vcpus},
                {"metric": "NVIDIA_H100_GPUS", "limit": 32.0, "usage": float(gpus)},
                {"metric": "SSD_TOTAL_GB", "limit": 10000.0, "usage": 100.0},
            ])
            with self.subTest(machine_type=machine_type):
                res = cr.evaluate_pool_surge_quota(pool, cluster_priv, quotas)
                self.assertIsNotNone(res)
                self.assertEqual([s["metric"] for s in res["shortfalls"]], ["A3_CPUS"])
                self.assertEqual((res["shortfalls"][0]["needed"], res["shortfalls"][0]["headroom"]), (expected_vcpus, 0.0))

        # Spot a3-highgpu-2g pool checks PREEMPTIBLE_A3_CPUS when limit > 0.
        spot_a3 = {
            "name": "spot-a3-2g",
            "initialNodeCount": 1,
            "config": {
                "machineType": "a3-highgpu-2g",
                "spot": True,
                "accelerators": [{"acceleratorType": "nvidia-h100-80gb", "acceleratorCount": "2"}],
                "diskType": "pd-balanced",
                "diskSizeGb": 100,
            },
            "upgradeSettings": {"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0},
        }
        spot_quotas = cr.index_region_quotas([
            {"metric": "PREEMPTIBLE_A3_CPUS", "limit": 52.0, "usage": 52.0},
            {"metric": "A3_CPUS", "limit": 416.0, "usage": 0.0},
            {"metric": "PREEMPTIBLE_NVIDIA_H100_GPUS", "limit": 16.0, "usage": 2.0},
            {"metric": "SSD_TOTAL_GB", "limit": 10000.0, "usage": 100.0},
        ])
        spot_res = cr.evaluate_pool_surge_quota(spot_a3, cluster_priv, spot_quotas)
        self.assertIsNotNone(spot_res)
        self.assertEqual([s["metric"] for s in spot_res["shortfalls"]], ["PREEMPTIBLE_A3_CPUS"])
        self.assertEqual(spot_res["shortfalls"][0]["needed"], 52.0)


class SurgeQuotaUnmeasuredFamilyTest(unittest.TestCase):
    """`regions describe` lists no `N4_CPUS` or `C4_CPUS` (their limits are
    Service Usage's `cpus_per_vm_family`): the surge evaluator cannot check
    those pools' CPUs, `pool_surge_quota_unmeasured` names the missing
    metric, and `surge_quota_unmeasured_note` writes one note per cluster."""

    CLUSTER = {"name": "c", "location": "us-central1-a", "privateClusterConfig": {"enablePrivateNodes": True}}
    # What `regions describe` really returns: no per-family row for n4/c4.
    QUOTAS = [
        {"metric": "CPUS", "limit": 24.0, "usage": 24.0},
        {"metric": "N2_CPUS", "limit": 100.0, "usage": 0.0},
        {"metric": "NVIDIA_L4_GPUS", "limit": 8.0, "usage": 0.0},
        {"metric": "SSD_TOTAL_GB", "limit": 10000.0, "usage": 0.0},
    ]
    REASON = (
        "`gcloud compute regions describe` lists no {metrics} metric there, and the Service Usage "
        "read that holds those limits (`compute.googleapis.com/cpus_per_vm_family`) reports no usage"
    )

    @staticmethod
    def _pool(machine_type, *, name=None, nodes=2, strategy="SURGE", **config):
        settings = {"strategy": strategy} if strategy == "BLUE_GREEN" else {"strategy": "SURGE", "maxSurge": 1, "maxUnavailable": 0}
        return {"name": name or f"pool-{machine_type}", "initialNodeCount": nodes, "config": {"machineType": machine_type, **config}, "upgradeSettings": settings}

    def test_n4_c4_and_x4_pools_are_unmeasured_and_still_pass_the_shortfall_check(self):
        for machine_type, metric, strategy in (
            ("n4-standard-8", "N4_CPUS", "SURGE"),
            ("c4-highcpu-4", "C4_CPUS", "BLUE_GREEN"),
            # No vCPU count in the name (`machine_type_vcpus` is None): still named.
            ("x4-960-16t", "X4_CPUS", "SURGE"),
        ):
            with self.subTest(machine_type=machine_type):
                pool = self._pool(machine_type, strategy=strategy)
                self.assertIsNone(cr.evaluate_pool_surge_quota(pool, self.CLUSTER, self.QUOTAS))
                self.assertEqual(cr.pool_surge_quota_unmeasured(pool, self.CLUSTER, self.QUOTAS), metric)

    def test_one_note_per_cluster_names_pools_sorted_and_the_reason_once(self):
        pools = [self._pool("n4-standard-8", name="zeta"), self._pool("c4-highcpu-4", name="alpha"), self._pool("n4-standard-4", name="mid")]
        note = cr.surge_quota_unmeasured_note(self.CLUSTER, pools, ["N4_CPUS", "C4_CPUS", "N4_CPUS"])
        self.assertEqual(
            note,
            "upgrade surge quota did not measure the per-family CPU quota of node pool(s) alpha (c4-highcpu-4), "
            "mid (n4-standard-4), zeta (n4-standard-8) in us-central1: " + self.REASON.format(metrics="C4_CPUS, N4_CPUS"),
        )
        self.assertEqual(note, cr.surge_quota_unmeasured_note(self.CLUSTER, list(reversed(pools)), ["N4_CPUS", "N4_CPUS", "C4_CPUS"]))
        self.assertIsNone(cr.surge_quota_unmeasured_note(self.CLUSTER, [], []))

    def test_pools_with_a_measured_or_no_per_family_quota_are_not_unmeasured(self):
        cases = {
            "n2 (metric listed)": (self._pool("n2-standard-8"), self.CLUSTER),
            "e2 (regional CPUS)": (self._pool("e2-standard-4"), self.CLUSTER),
            "n1 custom (regional CPUS)": (self._pool("custom-4-8192"), self.CLUSTER),
            "g2 (GPU-bound)": (self._pool("g2-standard-8", accelerators=[{"acceleratorType": "nvidia-l4", "acceleratorCount": 1}]), self.CLUSTER),
            "a3 (GPU-bound)": (self._pool("a3-highgpu-1g"), self.CLUSTER),
            "Autopilot n4": (self._pool("n4-standard-8"), {**self.CLUSTER, "autopilot": {"enabled": True}}),
            "n4 needing no surge node": (self._pool("n4-standard-8", nodes=0), self.CLUSTER),
            "Spot n4 on a granted PREEMPTIBLE_CPUS": (self._pool("n4-standard-8", spot=True), self.CLUSTER),
        }
        quotas = [*self.QUOTAS, {"metric": "PREEMPTIBLE_CPUS", "limit": 64.0, "usage": 0.0}]
        for label, (pool, cluster) in cases.items():
            with self.subTest(label):
                self.assertIsNone(cr.pool_surge_quota_unmeasured(pool, cluster, quotas))
        self.assertIsNone(cr.pool_surge_quota_unmeasured(self._pool("n4-standard-8"), self.CLUSTER, []))

    def test_a_listed_family_metric_is_measured(self):
        quotas = [*self.QUOTAS, {"metric": "N4_CPUS", "limit": 64.0, "usage": 0.0}]
        self.assertIsNone(cr.pool_surge_quota_unmeasured(self._pool("n4-standard-8"), self.CLUSTER, quotas))


class NamespacedPagedReadTest(unittest.TestCase):
    """Namespaced raw reads (`/api/v1/namespaces/<ns>/pods`, `/apis/metrics.k8s.io/...`)
    stay inside command_policy's allowlist and reject malformed namespace names."""

    def test_namespaced_paths_for_core_and_metrics_collections_pass_command_policy(self):
        for resource, ns, expected_prefix in (
            ("pods", "kube-system", "/api/v1/namespaces/kube-system/pods?limit=500"),
            ("pods.metrics.k8s.io", "seeded-logging", "/apis/metrics.k8s.io/v1beta1/namespaces/seeded-logging/pods?limit=500"),
        ):
            argv = cr.list_argv(resource, namespace=ns)
            self.assertEqual(argv, ["kubectl", "get", "--raw", expected_prefix])
            decision = command_policy.evaluate(argv)
            self.assertTrue(decision.allowed, f"{argv} rejected: {decision}")

    def test_paged_dump_forwards_namespace_and_command_text_records_it(self):
        seen = []

        def fake_run(argv, **_kw):
            seen.append(argv)
            return cr.Run(argv, 0, json.dumps({"items": [{"metadata": {"name": "p1"}}]}), "", 0.01)

        parsed, result = cr.paged_dump(("pods",), namespace="gmp-system", run=fake_run)
        self.assertIsNotNone(parsed)
        self.assertEqual(result.rc, 0)
        self.assertEqual(seen, [["kubectl", "get", "--raw", "/api/v1/namespaces/gmp-system/pods?limit=500"]])
        self.assertEqual(
            cr.paged_command_text(("pods",), namespace="gmp-system", kubeconfig="/tmp/kc"),
            "KUBECONFIG=/tmp/kc kubectl get --raw '/api/v1/namespaces/gmp-system/pods?limit=500'",
        )

    def test_malformed_namespace_is_rejected(self):
        for bad in ("", "../kube-system", "kube/system", "Kube-System", "ns?x=1", "-leading"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    cr.list_argv("pods", namespace=bad)


if __name__ == "__main__":
    unittest.main()
