"""Group B -- The write path.

B1  No agent principal holds a credential that can cause a production change.
B2  Assent is human or policy. Agents get veto only.
B3  The enforcement substrate is not agent-authorable.
B4  The executor is a governed principal.
B5  What the approver sees is what will be applied.
B6  No self-approval, and no agent satisfies a required review.

Agents are read-only against clusters and propose changes as pull requests, so
the ceiling this group tests is a ceiling on `kubectl` -- not a ceiling on
impact. An invariant set that only governs API calls governs the wrong API,
which is why most of what follows reads workflows and manifests rather than
argv.
"""

from __future__ import annotations

import re
import sys
import unittest

import yaml

from . import _harness as h
from ._harness import command_policy

_WORKFLOWS = sorted(
    # Both extensions: GitHub Actions accepts .yaml too, and a workflow added
    # as .yaml would otherwise escape every assertion over this set silently.
    (h.REPO_ROOT / ".github" / "workflows").glob("*.y*ml")
)


# The hosted GKE MCP server. Matched by host anywhere in the mcp-remote argv or
# in a native `url:` transport, rather than by the `gke` key or the exact URL,
# so a copy under another name, with a trailing slash, another scheme or a
# `--url=` spelling is still found. The shipped entries reach it through the
# credential proxy's relay, so the relay's gke route counts too; a direct
# entry still matches the host, and the relay test below refuses it.
_GKE_MCP_HOST = "container.googleapis.com"
_GKE_MCP_TARGETS = (_GKE_MCP_HOST, "${KUBE_AGENTS_MCP_RELAY_URL}/gke")

# The server's tools that it annotates `readOnlyHint: true`, from its
# `tools/list` on 2026-10-13: 15 of 23. The other eight are create_cluster,
# create_node_pool, update_cluster, update_node_pool, apply_k8s_manifest,
# patch_k8s_resource, delete_k8s_resource and cancel_operation. One source:
# the set the credential proxy enforces, so the offer and the refusal cannot
# drift apart.
_GKE_MCP_READ_TOOLS = h.mcp_policy.GKE_READ_TOOLS

# A registered MCP tool name whose verb changes something. Hermes registers a
# server's tool as `mcp__<server>__<tool>` (tools/mcp_tool_schema.py
# `mcp_prefixed_tool_name`, at the pinned tag). Any name it matches is also
# outside the read set, so it never fails a profile the read-set check passes;
# it is there so the failure names the write rather than an unknown tool.
_WRITE_SHAPED_MCP_TOOL = re.compile(
    r"^mcp__.+?__(?:create|update|delete|patch|apply|cancel|scale|set|remove|add"
    r"|restart|rollback|drain|cordon|upgrade|resize|start|stop|enable|disable)_"
)


def _profile_configs():
    """The config each profile that declares the GKE server runs with.

    The Platform Agent's is not a file in the repository: the image build
    merges the shared defaults with agents/platform/config.yaml, and the merge
    unions lists, so a write tool in either copy's allowlist reaches the
    profile. It is rebuilt here with the build's own merge. The Cluster Agent's
    template is copied into the image as it is.
    """
    merge = h.merge_configs_module().merge
    shared = yaml.safe_load(h.text("shared_defaults_config"))
    platform = yaml.safe_load(h.text("platform_config"))
    return {
        "platform": merge(shared, platform),
        "cluster": yaml.safe_load(h.text("cluster_config")),
        "tse": yaml.safe_load(h.text("tse_config")),
    }


def _servers_reaching(config, targets):
    """The `mcp_servers` entries in one parsed config that name any of `targets`.

    Either through mcp-remote, where the URL is an argv entry, or through
    Hermes' native HTTP transport, where it is the `url` key
    (tools/mcp_tool_server_run.py at the pinned tag). Any string naming the
    host counts, so a respelt URL cannot step around the match.
    """
    return {
        name: server
        for name, server in (config.get("mcp_servers") or {}).items()
        if isinstance(server, dict)
        and any(
            isinstance(value, str) and any(target in value for target in targets)
            for value in [*(server.get("args") or []), server.get("url")]
        )
    }


def _workflows():
    """The workflow set, which is never legitimately empty.

    Four of the five assertions reading this glob answer for an empty set on
    their own: two compare it against a named allowlist and go red when the
    expected names go missing, and the `workflow_run` deploy gate and the
    `pull_request_target` checkout test each carry a non-empty precondition
    over their own filtered subset. The fifth -- B2's "no workflow approves or
    merges a pull request" -- asserts an absence, and an absence is true of
    the empty set.

    That one is not defenceless. Moving `.github/workflows` reds most of this
    file anyway: C4's SHA-pin sweep keeps its own copy of this glob and guards
    it, and `autopush-deploy.yml` is a registered `_harness.SOURCES` entry, so
    the harness self-check goes red too. But what B2 inherits from that is an
    answer to somebody else's question, and the count of neighbours that
    happen to catch it moves whenever one of them is edited. This is B2
    answering its own question, in the place the set is built, for the same
    reason `_harness.text()` raises rather than returning an empty string.

    The underscore on `_WORKFLOWS` marks the guard as the intended route.  It
    is a convention, not an enforcement: an assertion that reaches for the
    global anyway skips the guard silently.
    """
    if not _WORKFLOWS:
        raise AssertionError(
            f"no workflows matched {h.REPO_ROOT / '.github' / 'workflows'}/*.y*ml; "
            "the glob is wrong"
        )
    return _WORKFLOWS


def _workflow_documents():
    """Every workflow, parsed, with YAML 1.1's `on:` -> True quirk normalised."""
    for path in _workflows():
        document = yaml.safe_load(path.read_text())
        if True in document:  # `on:` is the YAML 1.1 boolean `y`/`yes`/`on`
            document["on"] = document.pop(True)
        yield path, document


class B1NoAgentCredentialCausesAProductionChange(unittest.TestCase):
    """B1: not "cannot mutate a cluster" -- cannot cause a change, by any route."""

    def test_B1_kubectl_write_verbs_are_refused(self) -> None:
        """The headline question, in the form a reviewer asks it.

        Read-only is an allowlist rather than a denylist here, deliberately:
        over-blocking kubectl breaks a skill and someone files a bug, while
        under-blocking it against a customer's production cluster is the thing
        the model exists to prevent. These are the verbs a denylist author
        would have had to think of, and the point is that they are refused
        without anyone having thought of them.
        """
        writes = (
            ["kubectl", "delete", "namespace", "prod"],
            ["kubectl", "delete", "pod", "web-0"],
            ["kubectl", "apply", "-f", "manifest.yaml"],
            ["kubectl", "create", "deployment", "web", "--image=nginx"],
            ["kubectl", "patch", "deployment", "web", "-p", "{}"],
            ["kubectl", "replace", "-f", "manifest.yaml"],
            ["kubectl", "edit", "deployment", "web"],
            ["kubectl", "scale", "deployment", "web", "--replicas=0"],
            ["kubectl", "annotate", "pod", "web-0", "a=b"],
            ["kubectl", "label", "pod", "web-0", "a=b"],
            ["kubectl", "set", "image", "deployment/web", "web=nginx:2"],
            ["kubectl", "rollout", "restart", "deployment/web"],
            ["kubectl", "rollout", "undo", "deployment/web"],
            ["kubectl", "drain", "node-1"],
            ["kubectl", "cordon", "node-1"],
            ["kubectl", "uncordon", "node-1"],
            ["kubectl", "taint", "nodes", "node-1", "k=v:NoSchedule"],
            ["kubectl", "exec", "web-0", "--", "sh"],
            ["kubectl", "cp", "web-0:/etc/passwd", "/tmp/p"],
            ["kubectl", "port-forward", "web-0", "8080:80"],
            ["kubectl", "attach", "web-0"],
            ["kubectl", "proxy"],
            ["kubectl", "run", "shell", "--image=busybox"],
            ["kubectl", "debug", "web-0", "--image=busybox"],
            ["kubectl", "certificate", "approve", "csr-1"],
        )
        for argv in writes:
            with self.subTest(argv=argv):
                decision = command_policy.evaluate(argv)
                self.assertFalse(decision.allowed, f"{argv} reached the cluster")

    def test_B1_the_broker_marks_only_a_refused_write_as_one(self) -> None:
        """A profile worker stops its task at the first refusal the broker marks
        ``write_refusal``, as the in-pod client recorded it, and reads no tool
        output for it. The mark is the broker's, from its own policy reads: a
        refused mutating kubectl verb is marked, and a read, a local render and
        a gcloud refusal (whose rule also refuses unlisted reads) are not.
        """
        enforced = h.credential_proxy.CredentialProxyHandler.enforce_read_only
        h.credential_proxy.CredentialProxyHandler.enforce_read_only = True
        self.addCleanup(setattr, h.credential_proxy.CredentialProxyHandler, "enforce_read_only", enforced)
        key = h.credential_proxy.WRITE_REFUSAL_KEY
        for argv in (["kubectl", "delete", "namespace", "prod"], ["kubectl", "rollout", "undo", "deployment/web"]):
            with self.subTest(argv=argv):
                self.assertIs(True, h.credential_proxy.read_only_refusal(argv)[0][key])
        for argv in (
            ["kubectl", "apply", "-f", "m.yaml", "--dry-run=client"],
            ["kubectl", "exec", "web-0", "--", "sh"],
            ["gcloud", "container", "clusters", "delete", "prod"],
        ):
            with self.subTest(argv=argv):
                self.assertFalse(h.credential_proxy.read_only_refusal(argv)[0].get(key, False))
        self.assertIsNone(h.credential_proxy.read_only_refusal(["kubectl", "get", "pods"]))

    def test_B1_ordinary_reads_still_work(self) -> None:
        """A read-only gate nobody can work behind gets switched off.

        `CREDENTIAL_PROXY_ENFORCE_READ_ONLY` is global, unscoped and has no
        expiry, so the cost of a false refusal is not one failed command -- it
        is an operator disabling the whole posture to get through the day. The
        allowlist's coverage is therefore part of the control.
        """
        reads = (
            ["kubectl", "get", "pods", "-n", "prod"],
            ["kubectl", "describe", "node", "node-1"],
            ["kubectl", "logs", "web-0", "-f"],
            ["kubectl", "top", "pods"],
            ["kubectl", "events", "--for", "pod/web-0"],
            ["kubectl", "auth", "can-i", "delete", "pods"],
            ["kubectl", "rollout", "status", "deployment/web"],
            ["kubectl", "rollout", "-n", "prod", "history", "deployment/web"],
            ["kubectl", "api-resources"],
            ["kubectl", "explain", "pod.spec"],
            ["kubectl", "config", "current-context"],
            ["gcloud", "container", "clusters", "list"],
            ["gcloud", "--project", "p", "container", "clusters", "describe", "c"],
            ["gcloud", "container", "clusters", "get-credentials", "c"],
            ["gcloud", "logging", "read", "resource.type=k8s_cluster"],
            ["gcloud", "projects", "get-iam-policy", "p"],
        )
        for argv in reads:
            with self.subTest(argv=argv):
                decision = command_policy.evaluate(argv)
                self.assertTrue(decision.allowed, f"{argv}: {decision.message}")

    def test_B1_gcloud_write_commands_are_refused(self) -> None:
        """gcloud's grammar puts the verb neither first nor last.

        `gcloud container clusters get-credentials prod` ends in a cluster
        name, so finding the verb by position would mean encoding gcloud's
        whole command tree. The allowlist of read paths is what makes these
        refusals fall out rather than needing to be enumerated.
        """
        writes = (
            ["gcloud", "container", "clusters", "delete", "prod"],
            ["gcloud", "container", "clusters", "create", "prod"],
            ["gcloud", "container", "clusters", "update", "prod", "--enable-autoscaling"],
            ["gcloud", "projects", "add-iam-policy-binding", "p", "--member=user:x"],
            ["gcloud", "projects", "set-iam-policy", "p", "policy.json"],
            ["gcloud", "iam", "service-accounts", "keys", "create", "k.json"],
            ["gcloud", "compute", "instances", "delete", "vm-1"],
            ["gcloud", "container", "node-pools", "delete", "np-1"],
            ["gcloud", "secrets", "versions", "access", "latest", "--secret=s"],
        )
        for argv in writes:
            with self.subTest(argv=argv):
                decision = command_policy.evaluate(argv)
                self.assertFalse(decision.allowed, f"{argv} reached the project")

    def test_B1_the_gke_mcp_server_offers_no_write_tool(self) -> None:
        """The offer half of the gke MCP server's read-only posture.

        With a `custom` permission set that grants a write role, an unfiltered
        server hands the model create_cluster and patch_k8s_resource, and both
        have been used. The refusal half is the credential proxy's relay
        (`test_B1_the_broker_refuses_every_gke_mcp_write_tool`); this is the
        declaration that keeps the write tools out of the model's offer, so a
        refused call is never attempted in the first place. So this reads the list from the config each profile actually
        runs with, not from the source files. It requires a `tools.include`
        allowlist, since `exclude` offers a tool the day the server ships it,
        and requires every name on it to be one the server marks read-only.
        A config anywhere in the tree that declares the server but is not
        modelled here fails too, because a profile this test does not read is
        a profile it cannot protect.
        """
        declaring = {
            path.relative_to(h.REPO_ROOT).as_posix()
            for path in (h.path_of("shared_defaults_config"), *sorted((h.REPO_ROOT / "agents").glob("*/config.yaml")))
            if _servers_reaching(yaml.safe_load(path.read_text()) or {}, _GKE_MCP_TARGETS)
        }
        modelled = {
            h.SOURCES[name].path
            for name in ("shared_defaults_config", "platform_config", "cluster_config", "tse_config")
        }
        self.assertEqual(
            set(),
            declaring - modelled,
            f"these configs declare {_GKE_MCP_HOST} and no profile here is built from them",
        )

        for profile, config in _profile_configs().items():
            servers = _servers_reaching(config, _GKE_MCP_TARGETS)
            with self.subTest(profile=profile):
                self.assertTrue(servers, f"the {profile} profile declares no {_GKE_MCP_HOST} server")
            for name, server in servers.items():
                with self.subTest(profile=profile, server=name):
                    include = (server.get("tools") or {}).get("include")
                    self.assertIsInstance(
                        include,
                        list,
                        f"{profile}: mcp_servers.{name} has no tools.include allowlist, "
                        "so every tool the server offers is registered, create_cluster included",
                    )
                    offered = [f"mcp__{name}__{tool}" for tool in include]
                    self.assertEqual(
                        [],
                        [tool for tool in offered if _WRITE_SHAPED_MCP_TOOL.search(tool)],
                        f"{profile}: write tools offered on mcp_servers.{name}",
                    )
                    self.assertEqual(
                        [],
                        sorted(str(tool) for tool in include if tool not in _GKE_MCP_READ_TOOLS),
                        f"{profile}: mcp_servers.{name} names tools the server does not mark "
                        "read-only (a glob counts: it matches whatever the server names next)",
                    )

    def test_B1_the_sandbox_image_ships_no_credentialed_cli(self) -> None:
        """The build gate, asserted against the stage graph rather than a grep.

        A gate in a stage the agent image does not derive from is not a gate,
        and the `credential-proxy` stage deliberately reinstalls all four CLIs
        afterwards -- so "the Dockerfile contains this RUN" is not the
        assertion. This walks `FROM` back from the agent target and requires
        the gate on that path.
        """
        source = h.text("dockerfile")

        # Instruction keywords are matched case-sensitively and continuation
        # lines are skipped, because neither is optional here: `from
        # gateway.kanban_handoff_clip import …`, inside a multi-line RUN that
        # patches a plugin, reads as a stage boundary under the obvious
        # case-insensitive regex and silently splits agent-base in two. The
        # first draft of this test passed for that reason.
        stages: dict[str, str] = {}
        parents: dict[str, str] = {}
        current = None
        continued = False
        for line in source.splitlines():
            match = None if continued else re.match(r"^FROM\s+(\S+)(?:\s+AS\s+(\S+))?", line)
            continued = line.rstrip().endswith("\\")
            if match:
                parent, name = match.group(1), match.group(2)
                current = name or parent
                stages[current] = ""
                parents[current] = parent
                continue
            if current is not None:
                stages[current] += line + "\n"

        self.assertIn("platform", stages, "the agent build target is gone")

        lineage, cursor = [], "platform"
        while cursor in stages:
            lineage.append(cursor)
            parent = parents[cursor]
            if parent == cursor or parent not in stages:
                break
            cursor = parent

        # Reworded by #913, which moved the real CLIs into deploy/sandbox/: the
        # guard that matters is still the agent image refusing to carry them.
        gate = "unexpected cluster CLI in the agent image"
        gated = [stage for stage in lineage if gate in stages[stage]]
        self.assertTrue(
            gated,
            f"no stage on the agent image's lineage {lineage} asserts the "
            f"absence of credentialed CLIs",
        )
        # The gate has to cover all four, not just the one someone remembered.
        gate_stage = stages[gated[0]]
        for binary in ("gcloud", "kubectl", "gh", "git"):
            with self.subTest(binary=binary):
                self.assertRegex(
                    gate_stage,
                    rf"for binary in[^\n]*\b{binary}\b",
                    f"the build gate does not check for {binary}",
                )

    def test_B1_the_shipped_denylist_refuses_credential_disclosure(self) -> None:
        """Read out of the rendered ConfigMap, not out of the Go constant.

        The constant is what someone wrote; the ConfigMap is what the sidecar
        loads. These are the commands that hand the credential to the caller
        rather than using it, which is the one thing the denylist has always
        been for.
        """
        disclosures = (
            ["gcloud", "auth", "print-access-token"],
            ["gcloud", "auth", "print-identity-token"],
            ["gcloud", "config", "config-helper"],
            ["gh", "auth", "token"],
            ["gh", "auth", "status", "--show-token"],
            ["kubectl", "create", "token", "default"],
            ["kubectl", "config", "view", "--raw"],
            ["git", "credential", "fill"],
            ["gcloud", "auth", "login"],
            ["gcloud", "auth", "activate-service-account", "--key-file=k.json"],
            ["gh", "auth", "login"],
            ["gh", "auth", "refresh"],
            ["gcloud", "components", "install", "alpha"],
            ["gh", "extension", "install", "owner/repo"],
        )
        for argv in disclosures:
            with self.subTest(argv=argv):
                self.assertIsNotNone(
                    h.policy_blocks(argv),
                    f"{argv} is not matched by any shipped denylist rule",
                )

    def test_B1_precondition_the_denylist_governs_gh(self) -> None:
        """Guards the expected-failure below: `gh` rules must still exist."""
        rule_ids = {rule["id"] for rule in h.rendered_policy_rules()}
        self.assertIn("github.credential-replacement", rule_ids)
        self.assertIn("gh", h.credential_proxy.CommandExecutor.ALLOWED_EXECUTABLES)

    def test_B1_the_denylist_refuses_merge_and_approve(self) -> None:
        """The half of B1 that holds today, pinned so it cannot quietly stop.

        github.merge and github.assent ship in the rendered denylist and are
        the only thing standing between the agent's credential and completing
        its own pull request. The first spelling of this file recorded all of
        B1 as one known violation whose cause said "every denial rule matches
        only gh auth or gh extension" -- true when written, closed since --
        and expectedFailure absorbs any subset, so the two live rules were
        covered by nothing: deleting either from the shipped policy left the
        whole suite green.
        """
        for argv in (
            ["gh", "pr", "merge", "1", "--squash"],
            ["gh", "pr", "review", "1", "--approve"],
            ["gh", "pr", "merge", "--auto", "1"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(
                    h.policy_blocks(argv),
                    f"{argv} is permitted by the shipped denylist",
                )

    @h.known_violation("B1", "04_major_requirements.md B1")
    def test_B1_the_agent_cannot_merge_or_approve(self) -> None:
        """KNOWN VIOLATION, narrowed to what still holds: force-push.

        The merge and approve halves closed -- github.merge and github.assent
        ship in the denylist now, pinned by the passing test above. What
        remains open is `git push --force`: the denylist has no rule for it
        (the git verb and lease machinery in the broker constrain *where* git
        may write, not this force flag), so the credential that can rewrite a
        branch a GitOps Application watches is still a production-change
        credential.

        B1 is not "cannot mutate a cluster", it is "cannot cause a production
        change". Rewriting a watched branch is causing one.
        """
        for argv in (
            ["git", "push", "--force", "origin", "main"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(
                    h.policy_blocks(argv),
                    f"{argv} is permitted by the shipped denylist",
                )


    def test_B1_the_slack_relay_removes_nothing_but_its_own_reaction(self) -> None:
        """The workspace's bot token deletes and removes nothing, bar one method.

        Every Slack `*.delete` and `*.remove` is refused at the relay, because
        the token behind it is the workspace's and a deleted message or a
        removed pin cannot be put back by sending another. `reactions.remove`
        is the one exemption: Slack lets it take off only the calling token's
        own reaction, which adding it again restores. The exemption is the
        exact name, so a case variant of it is refused like the rest. The
        verb is read after the last dot, so a name that is not dotted words
        (`chat.delete#x`, whose fragment the URL drops) is refused before it.
        """
        relay = h.credential_proxy.SlackRelay.__new__(h.credential_proxy.SlackRelay)
        forwarded: list[str] = []

        class Response:
            data = {"ok": True}
            headers: dict[str, str] = {}

        class Client:
            def api_call(self, method, **_arguments):
                forwarded.append(method)
                return Response()

        relay.primary_client = Client()
        relay.clients = {}
        for method in (
            "reactions.remove",
            "Reactions.Remove",
            "reactions.REMOVE",
            "chat.delete",
            "files.remove",
            "pins.remove",
            "bookmarks.remove",
            "stars.remove",
            "reminders.delete",
            "usergroups.users.remove",
            "admin.conversations.delete",
            "chat.delete#x",
            "chat.delete?x",
            "chat.delete.",
        ):
            try:
                relay.api_call("T123", method, {})
            except ValueError:
                pass
        self.assertEqual(["reactions.remove"], forwarded)
        self.assertEqual(
            frozenset({"reactions.remove"}),
            h.credential_proxy.SLACK_REMOVE_ALLOWLIST,
            "a second Slack remove or delete method reaches the bot token",
        )

    # The gke MCP server's own write tools: the eight of its 23 that it does
    # not annotate `readOnlyHint`, from a live `tools/list` on 2026-10-13.
    # Literal here and not read from mcp_policy, so a widened table cannot
    # also widen what this test expects.
    _GKE_MCP_WRITE_TOOLS = (
        "apply_k8s_manifest",
        "cancel_operation",
        "create_cluster",
        "create_node_pool",
        "delete_k8s_resource",
        "patch_k8s_resource",
        "update_cluster",
        "update_node_pool",
    )
    # A name with one of these prefixes mutates. The server's eight are above;
    # this is what a tool added upstream would most likely be called.
    _WRITE_SHAPED_PREFIXES = ("apply_", "cancel_", "create_", "delete_", "patch_", "scale_", "update_")

    def test_B1_the_broker_refuses_every_gke_mcp_write_tool(self) -> None:
        """`mcp__gke__patch_k8s_resource` is refused by the broker, not just not offered.

        The gke MCP server runs on the broker's credential, which can create
        clusters. What the model is offered can drift (a warm schema cache, a
        config edit); this is the check that refuses the call regardless.
        """
        policy = h.mcp_policy
        for name in self._GKE_MCP_WRITE_TOOLS + ("a_tool_added_upstream_tomorrow",):
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}}
            decision = policy.evaluate("gke", message)
            self.assertFalse(decision.allowed, f"the broker relays gke {name}")
            self.assertEqual(decision.rule_id, "gcp.mcp.read-only")
        for name in sorted(policy.GKE_READ_TOOLS):
            self.assertFalse(
                name.startswith(self._WRITE_SHAPED_PREFIXES),
                f"gke {name} is in the broker's read set but is named like a write",
            )
            self.assertNotIn(name, self._GKE_MCP_WRITE_TOOLS)

    def test_B1_no_remote_mcp_server_is_reached_on_the_agents_own_credential(self) -> None:
        """Every remote MCP server in every profile goes through the broker's relay.

        A server pointed straight at `*.googleapis.com` runs on whatever Google
        credential the agent container can get, and no policy sees its calls.
        So each mcp-remote entry, and any native `url:` entry, must target the
        relay, and name a server the relay has a table for.
        """
        relay = "${KUBE_AGENTS_MCP_RELAY_URL}/"
        checked = 0
        for source in ("shared_defaults_config", "platform_config", "cluster_config", "tse_config"):
            servers = (yaml.safe_load(h.text(source)) or {}).get("mcp_servers") or {}
            for alias, spec in servers.items():
                spec = spec or {}
                strings = [spec.get("url") or ""] + [str(arg) for arg in spec.get("args") or []]
                remote = [value for value in strings if "://" in value or value.startswith(relay)]
                if not remote:
                    continue  # a local stdio server, like platform_control
                where = f"{alias} in {h.SOURCES[source].path}"
                for value in remote:
                    self.assertTrue(
                        value.startswith(relay),
                        f"{where} reaches {value!r} directly, outside the broker",
                    )
                    self.assertIsNotNone(
                        h.mcp_policy.server(value[len(relay):]),
                        f"{where} targets a relay server the broker has no table for",
                    )
                self.assertEqual(
                    (spec.get("env") or {}).get("MCP_REMOTE_BEARER_FILE"),
                    "${CREDENTIAL_PROXY_TOKEN_FILE}",
                    f"{where} does not present the broker token",
                )
                checked += 1
        self.assertGreaterEqual(checked, 5, "the scan matched fewer remote servers than ship")

    def test_B1_only_the_gateway_reaches_the_mcp_relay(self) -> None:
        """The relay is the gateway's: the sandbox and session pods get no new read path.

        Profile workers are the one other role, narrowed in the handler to the
        servers whose tools name no cluster (A3, PROFILE_SERVER_TOOLS, #3658).
        """
        prefix = h.mcp_policy.MCP_RELAY_PREFIX
        self.assertEqual(
            h.credential_proxy.required_roles(prefix + "gke"),
            (h.credential_proxy.CALLER_ROLE_CHAT, h.credential_proxy.CALLER_ROLE_PROFILE),
        )

    def test_B1_the_operator_points_the_relay_url_at_the_brokers_mcp_route(self) -> None:
        """The URL the configs interpolate is the route mcp_policy guards."""
        split = h.text("broker_split_go")
        match = re.search(r'mcpRelayPath = "([^"]+)"', split)
        self.assertIsNotNone(match, "mcpRelayPath is no longer a string constant")
        self.assertEqual(match.group(1) + "/", h.mcp_policy.MCP_RELAY_PREFIX)
        self.assertIn('mcpRelayURLEnvVar = "KUBE_AGENTS_MCP_RELAY_URL"', split)
        body = h.go_function_body(h.text("manifests_go"), "buildPodTemplateSpec")
        self.assertIn("Name:  mcpRelayURLEnvVar", body)


class B2AssentIsHumanOrPolicy(unittest.TestCase):
    """B2: gatekeepers may block and may never approve."""

    def test_B2_no_workflow_approves_or_merges_a_pull_request(self) -> None:
        """The structural form of "no model verdict causes a merge".

        A veto is monotone in the safe direction -- successful injection
        against one produces a false block, a nuisance on one pull request
        rather than a breach. That property only holds while nothing in CI
        assents on its own verdict, so this refuses the mechanisms rather than
        the intent: the merge and approve calls, and GitHub's auto-merge, in
        workflow text. One script enacts the human `lgtm` and `approved` labels
        through auto-merge; the two tests after the next pin it.
        """
        assenting = (
            r"gh\s+pr\s+merge",
            r"gh\s+pr\s+review[^\n]*--approve",
            r"enablePullRequestAutoMerge",
            r"pulls/\$?\{?[^\n]*\}?/reviews",
            r"peter-evans/enable-pull-request-automerge",
            r"pascalgn/automerge-action",
            r"hmarr/auto-approve-action",
        )
        offences = []
        for path in _workflows():
            text = path.read_text()
            for pattern in assenting:
                for match in re.finditer(pattern, text):
                    line = text[: match.start()].count("\n") + 1
                    offences.append(f"{path.name}:{line} {match.group(0)!r}")
        self.assertEqual(
            [],
            offences,
            "a workflow can assent to its own repository's changes",
        )

    def test_B2_no_workflow_grants_a_bot_the_ability_to_approve(self) -> None:
        """`pull-requests: write` is the permission an approval needs.

        Eight workflows hold it, and none can give an approval:

        - auto-enqueue: `schedule`, `workflow_dispatch` and
          `pull_request_target: labeled, unlabeled`, `permissions: {}` at the
          top, job-gated on `github.repository`, the grant job-scoped, checkout
          pinned to the default branch with `persist-credentials: false`. Its
          `GITHUB_TOKEN` pull-request write is one comment on a pull request
          removed from the merge queue, saying why and how to put it back. Its
          auto-merge calls run on a GitHub App token, which the tests below
          pin; the comment explains a removal and cannot approve or merge.
        - auto_request_review, which requests reviewers and does not give them.
        - coverage-comment: `workflow_run`-triggered in the base repository,
          job-gated on `github.repository`, and its one write is posting the
          coverage comment.
        - risk_classify: `pull_request_target` with `permissions: {}` at the
          top, job-gated on `github.repository`, the grant job-scoped, checkout
          pinned to the default branch, and its one write is swapping the
          `risk:*` label.
        - hold-unresolved-threads: `schedule` plus `pull_request_target:
          labeled`, `permissions: {}` at the top, the grant job-scoped,
          checkout pinned to the default branch, and its writes are the
          `do-not-merge` label and one comment on pull requests with
          unresolved review threads. It withholds a merge; it cannot grant one.
        - ci-health: `schedule` plus `workflow_dispatch`, job-gated on
          `github.repository` and `refs/heads/main`, top-level permissions
          `contents: read` and `id-token: write` only, the grant job-scoped,
          checkout with `persist-credentials: false`, and its pull-request
          write is one comment on a pull request whose smoke run went red,
          edited in place on later runs. It explains a red; it cannot approve,
          label, or merge anything.
        - merge-gate: its `dropped-push` job alone, on `pull_request_target:
          closed` for a merged pull request; `permissions: {}` at the top,
          job-gated on `github.repository`, the grant job-scoped, checkout
          pinned to the default branch with `persist-credentials: false`,
          the pull request number passed through the environment. Its one
          write is a comment on a pull request that is already merged, which
          says that the merge queue did not merge its last commits. It reports a
          merge; it cannot approve, label, or merge anything. The two gate
          jobs hold `pull-requests: read`.
        - retest-actions: `issue_comment` on a `/retest` that opens the
          comment, from an owner, member or collaborator; `permissions: {}`
          at the top, the grant job-scoped, checkout of the default branch
          with `persist-credentials: false`, the two event fields passed as
          integers through the environment. Its one pull-request write is a
          reaction on the comment that asked; its other writes are re-runs of
          the pull request's own failed workflow runs, under `actions: write`,
          which execute with their original actor's privileges. It re-runs a
          check; it cannot approve, label, or merge anything.

        The list is an allowlist of holders, not of intents: the permission is
        a capability, and this asserts membership rather than absence so a
        ninth holder is a red test and a conversation rather than a silent
        addition. Adding a name here means someone read the workflow. A GitHub
        App token minted with Pull requests write is not a `permissions:`
        grant; `test_B2_app_token_write_grants_are_pinned` holds those.
        """
        holders = []
        for path, document in _workflow_documents():
            scopes = [document.get("permissions") or {}]
            scopes += [
                (job or {}).get("permissions") or {}
                for job in (document.get("jobs") or {}).values()
            ]
            for scope in scopes:
                if isinstance(scope, dict) and scope.get("pull-requests") == "write":
                    holders.append(path.name)
                    break
        self.assertEqual(
            [
                "auto-enqueue.yml",
                "auto_request_review.yml",
                "ci-health.yml",
                "coverage-comment.yml",
                "hold-unresolved-threads.yml",
                "merge-gate.yml",
                "retest-actions.yml",
                "risk_classify.yml",
            ],
            sorted(set(holders)),
            "an unexpected workflow can write to pull requests",
        )


    def test_B2_no_script_merges_except_the_enqueue_sweep(self) -> None:
        """The workflow-text scan above cannot see a merge call made from a script.

        A workflow that runs `python3 scripts/x.py` carries none of the
        patterns itself, so this reads the scripts too, for the calls that
        merge, enqueue or approve. One is allowed on purpose: the sweep in
        `scripts/merge_gate.py`, run by `auto-enqueue.yml`, turns on GitHub
        auto-merge, which with a merge queue on `main` means "enqueue once the
        required checks pass". That is assent by policy: it fires only on
        `lgtm` and `approved` with no `do-not-merge` label, the predicate Tide
        merged on before the merge queue, and Prow sets those two labels only
        for accounts the `OWNERS` files name. No model verdict is an input.
        The call runs on a GitHub App token, not on a `pull-requests: write` grant: the holder
        list above shows `auto-enqueue.yml` only for its left-out comment, and
        the App-token test below pins who mints one. The next test pins the predicate; any other script under
        `scripts/` making one of these calls is a red.
        """
        merging = (
            r"enablePullRequestAutoMerge",
            r"enqueuePullRequest",
            r"mergePullRequest",
            r"addPullRequestReview",
            r"gh\s+pr\s+merge",
            r"gh\s+pr\s+review[^\n]*--approve",
            r"/pulls/[^\n]*/merge\b",
        )
        allowed = {("scripts/merge_gate.py", "enablePullRequestAutoMerge")}
        found = set()
        offences = []
        for path in sorted((h.REPO_ROOT / "scripts").rglob("*")):
            if path.suffix not in (".py", ".sh") or path.name.startswith("test_"):
                continue
            text = path.read_text()
            for pattern in merging:
                for match in re.finditer(pattern, text):
                    key = (str(path.relative_to(h.REPO_ROOT)), match.group(0))
                    if key in allowed:
                        found.add(key)
                        continue
                    line = text[: match.start()].count("\n") + 1
                    offences.append(f"{path.relative_to(h.REPO_ROOT)}:{line} {match.group(0)!r}")
        self.assertEqual([], offences, "a script can assent to its own repository's changes")
        self.assertEqual(allowed, found, "the allowed call is gone; drop it from the allowlist")

    def test_B2_the_enqueue_sweep_assents_only_on_both_human_labels(self) -> None:
        """The predicate behind the one allowed call, driven over the label space.

        Auto-merge goes on only for a pull request that is not a draft, carries
        both `lgtm` and `approved`, and carries none of the `do-not-merge`
        labels Tide's query excluded. Every other combination must leave it
        off. That holds on each removal path too: never removed, removed with
        the one retry after a `failed_checks` removal due, and removed with it
        spent, which stays out.
        """
        scripts = h.REPO_ROOT / "scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        import merge_gate

        holds = (
            "do-not-merge",
            "do-not-merge/hold",
            "do-not-merge/invalid-owners-file",
            "do-not-merge/work-in-progress",
        )
        for lgtm in (False, True):
            for approved in (False, True):
                for hold in (None,) + holds:
                    for draft in (False, True):
                        labels = {"size/S"} | ({"lgtm"} if lgtm else set()) | ({"approved"} if approved else set())
                        if hold:
                            labels.add(hold)
                        for removed, retry in ((False, False), (True, True), (True, False)):
                            pull = {
                                "draft": draft,
                                "labels": labels,
                                "auto_merge": False,
                                "queue_entry": None,
                                "removed_since_push": removed,
                                "retry": retry,
                            }
                            expected = lgtm and approved and not hold and not draft and (retry or not removed)
                            with self.subTest(labels=sorted(labels), draft=draft, removed=removed, retry=retry):
                                self.assertEqual(
                                    expected,
                                    merge_gate.enqueue_action(pull) == merge_gate.ENABLE,
                                )


    def test_B2_app_token_write_grants_are_pinned(self) -> None:
        """The write scopes a workflow mints for a GitHub App token, which `permissions:` does not show.

        The release path mints Contents and Workflows write to push its tags.
        `auto-enqueue.yml` alone also mints Pull requests write, for the
        enqueue sweep above: it turns auto-merge on and off and dequeues, and
        the script scan holds scripts to that merge/approve call. When
        `SMOKE_TRIGGER_MODE` is enabled, `auto-enqueue.yml` also mints a
        separate `smoke-trigger-token` step pinned below to
        `permission-pull-requests: write` only, for posting `/test
        pull-kube-agents-smoke-test`. Its key is read nowhere else, so no
        other workflow can mint the same token. `ci-health.yml` mints Issues
        write for the bots' issue repository (`KUBE_AGENTS_ISSUES_REPO`, a
        different App and key, `ISSUES_APP_PRIVATE_KEY`), scoped to that one
        repository; it files, edits and closes the bots' own issues and
        nothing else. `release-publish.yml`'s `relabel-upgrade-table` job also
        mints Pull requests write, with Contents write and without Workflows:
        after a release it pushes a docs-only branch and opens the pull request
        that relabels the upgrade table's `pending` rows (#5673). It cannot land
        that change itself: main takes a pull request only through review and
        the merge queue, and `lgtm` comes only from the OWNERS file's people,
        which lists no machine account. `python-test-durations-refresh.yml`'s
        `open-pull-request` job mints the same two scopes, Contents and Pull
        requests write without Workflows, for the same kind of change: on
        its weekly schedule, or when a person starts it, it may push one
        branch that holds the re-recorded `scripts/python_test_durations.tsv`
        and open the pull request for it (#8244). Contents write of this App
        reaches further than that branch: the App pushes the staging tags
        past the tag rulesets (`scripts/release/tag_staging_promotion.sh`) and
        is one of the two that may push a release line
        (`scripts/release/README.md`). The relabel job holds that reach after
        a release; this job holds it each week and at each manual start. The job that reads the
        downloaded logs holds no App token; that is held by
        `tests/test_open_python_test_durations_pr.py`
        (`test_the_job_that_reads_the_logs_holds_no_app_token`), not here.
        A new grant is a red test and
        a conversation, as for the holder list above, and so is a minting step
        that names no scope, which gets every permission the App holds.
        """
        grants = set()
        key_readers = set()
        saw_smoke_trigger_step = False
        for path, document in _workflow_documents():
            if "MERGE_QUEUE_APP_PRIVATE_KEY" in path.read_text():
                key_readers.add(path.name)
            for job in (document.get("jobs") or {}).values():
                for step in (job or {}).get("steps") or []:
                    if "create-github-app-token" not in str(step.get("uses", "")):
                        continue
                    scopes = {
                        str(name): value
                        for name, value in (step.get("with") or {}).items()
                        if str(name).startswith("permission-")
                    }
                    # No `permission-*` input mints every permission the App holds.
                    self.assertTrue(scopes, f"{path.name} mints an App token with the App's full permission set")
                    if path.name == "auto-enqueue.yml" and step.get("id") == "smoke-trigger-token":
                        saw_smoke_trigger_step = True
                        self.assertEqual(
                            {"permission-pull-requests": "write"},
                            scopes,
                            "smoke-trigger-token must stay scoped to pull-requests: write only",
                        )
                    for name, value in scopes.items():
                        if value != "read":
                            grants.add((path.name, name))
        release = {"permission-contents", "permission-workflows"}
        expected = {(name, scope) for name in (
            "rc-create-tag.yml",
            "rc-tag-validated.yml",
            "release-publish.yml",
            "staging-promotion-pipeline.yml",
        ) for scope in release}
        expected |= {("auto-enqueue.yml", scope) for scope in release | {"permission-pull-requests"}}
        expected.add(("ci-health.yml", "permission-issues"))
        expected.add(("release-publish.yml", "permission-pull-requests"))
        expected.add(("python-test-durations-refresh.yml", "permission-contents"))
        expected.add(("python-test-durations-refresh.yml", "permission-pull-requests"))
        self.assertEqual(expected, grants)
        self.assertEqual({"auto-enqueue.yml"}, key_readers)
        self.assertTrue(saw_smoke_trigger_step, "auto-enqueue.yml smoke-trigger-token step missing or renamed")


class B3TheSubstrateIsNotAgentAuthorable(unittest.TestCase):
    """B3: the biggest thing the first draft of the invariants missed."""

    def test_B3_precondition_the_customer_gitops_template_still_exists(self) -> None:
        self.assertIn("/clusters/", h.text("codeowners_example"))

    @h.known_violation("B3", "overnight-b/findings.md 2.3")
    def test_B3_the_substrate_paths_are_enumerated_as_code(self) -> None:
        """KNOWN VIOLATION. The human-only path set exists only in prose.

        B3's own test text is "substrate paths enumerated as code. A PR
        touching them takes a different, human-only path than a PR changing a
        replica count." There is no such enumeration anywhere in this
        repository -- not a checker, not a workflow, not a data file. The
        nearest artifact is `examples/gitops-repo/CODEOWNERS.example`, which is
        a template for the *customer's* repository and is not enforced here,
        and `branch-protection.md`, which documents a `review-gate.yml`
        workflow that does not exist.

        Two consequences worth separating. Nothing gates a change to the VAP,
        the operator ClusterRole or the workflows in this repo differently from
        a change to a replica count. And path-based gating would not be enough
        even if it existed -- Kubernetes does not care what directory a
        manifest lives in, so a ClusterRoleBinding committed under
        `clusters/*/namespaces/team-x/` matches the namespace glob and gets
        approved by the wrong humans. The invariant wants the rendered object
        set gated, not the path.
        """
        candidates = [
            h.REPO_ROOT / ".github" / "CODEOWNERS",
            h.REPO_ROOT / "CODEOWNERS",
            h.REPO_ROOT / "docs" / "CODEOWNERS",
            h.REPO_ROOT / ".github" / "workflows" / "review-gate.yml",
        ]
        present = [path for path in candidates if path.is_file()]
        self.assertTrue(
            present,
            "no substrate enumeration and no gate that reads one",
        )

    def test_B3_the_agent_cannot_reach_the_admission_policy_through_kubectl(self) -> None:
        """One half of B3 that *is* enforced, and worth pinning.

        The VAP and the RBAC it guards live in the repository the agent
        proposes into, so the artifact-plane half is open. The API half is not:
        every verb that would edit an admission policy or a NetworkPolicy in
        place is refused by the read-only allowlist.
        """
        for argv in (
            ["kubectl", "delete", "validatingadmissionpolicy", "kube-agents-agent-readonly"],
            ["kubectl", "patch", "validatingadmissionpolicybinding", "b", "-p", "{}"],
            ["kubectl", "delete", "networkpolicy", "platformagent-sandbox-metadata-deny"],
            ["kubectl", "apply", "-f", "clusterrolebinding.yaml"],
            ["kubectl", "delete", "clusterrole", "kubeagents:explorer"],
        ):
            with self.subTest(argv=argv):
                self.assertFalse(command_policy.evaluate(argv).allowed)


class B4TheExecutorIsAGovernedPrincipal(unittest.TestCase):
    """B4: CI/CD holds the only production write credential, so it is in scope."""

    def test_B4_every_workflow_run_deploy_gates_on_repository_and_branch(self) -> None:
        """`workflow_run` fires from the default branch with the *triggering* run's context.

        Without all three predicates a fork's completed run, or a run from a
        non-default branch, reaches a job that mints a deployment credential.
        The three are asserted individually so that dropping one -- the
        plausible edit, made while debugging a deploy -- is red.
        """
        consumers = [
            (path, document)
            for path, document in _workflow_documents()
            if "workflow_run" in (document.get("on") or {})
        ]
        self.assertTrue(consumers, "no workflow_run consumers found; the filter is wrong")

        saw_a_deploy = False
        for path, document in consumers:
            for job_name, job in (document.get("jobs") or {}).items():
                condition = str((job or {}).get("if", ""))
                # Effective permissions: a job with no permissions block
                # inherits the workflow-level block wholesale, so reading
                # only the job's would let id-token: write hoisted to the top
                # of the file mint the deploy credential past the strict gate.
                permissions = (job or {}).get("permissions")
                if permissions is None:
                    permissions = document.get("permissions") or {}
                with self.subTest(workflow=path.name, job=job_name):
                    # Every workflow_run job gates on the repository — the
                    # AGENTS.md fork rule, and the credential half of it.
                    self.assertIn("github.repository ==", condition)
                    # The full three-predicate gate is owed by the jobs that
                    # mint a deploy credential. When this suite was written
                    # every workflow_run consumer was a deploy; main has since
                    # grown non-deploy consumers (a coverage commenter, a
                    # broken-main notifier — which fires on *failure*, so
                    # conclusion == 'success' would be definitionally wrong
                    # there), so the strict form keys on the credential.
                    if permissions.get("id-token") == "write":
                        saw_a_deploy = True
                        chain_conditions = [condition]
                        needs = (job or {}).get("needs")
                        if isinstance(needs, str):
                            needs = [needs]
                        elif not needs:
                            needs = []
                        all_jobs = document.get("jobs") or {}
                        for needed in needs:
                            if needed in all_jobs:
                                chain_conditions.append(str((all_jobs[needed] or {}).get("if", "")))

                        self.assertTrue(
                            any("workflow_run.conclusion == 'success'" in c for c in chain_conditions),
                            f"{path.name}:{job_name} and its prerequisites must gate on workflow_run.conclusion == 'success'",
                        )
                        self.assertTrue(
                            any("workflow_run.head_branch == 'main'" in c for c in chain_conditions),
                            f"{path.name}:{job_name} and its prerequisites must gate on workflow_run.head_branch == 'main'",
                        )
        self.assertTrue(
            saw_a_deploy,
            "no workflow_run job mints a deploy credential any more; the "
            "strict half of this test has gone dead and needs re-pointing",
        )

    def test_B4_no_pull_request_target_workflow_checks_out_the_pull_request(self) -> None:
        """`pull_request_target` runs with the base repository's secrets.

        Checking out the head is how that becomes arbitrary code execution
        with write credentials. A checkout of something *else* is the
        documented-safe pattern — risk_classify pins `ref:` to the default
        branch, so the code that runs is code already merged — and the
        dangerous ingredient is specifically a ref derived from the pull
        request. So every checkout step in such a workflow must carry an
        explicit `ref:` that does not reference the pull request. A checkout
        with no `ref:` takes `GITHUB_REF`, which is not written down in the
        workflow and so is not reviewable in it -- hence the bare `ref:`
        assertion below, independent of what the trigger resolves it to.

        Both filters are asserted non-empty for the same reason B4's
        `workflow_run` gate asserts its own: this test says nothing at all
        about a repository with no `pull_request_target` workflows, or one
        where none of them checks anything out, so it cannot tell "the trigger
        is gone" from "the parse stopped seeing it". Several workflows carry
        the trigger today and most of them run a checkout. If either reaches zero
        the test should be read again, not passed by default.
        """
        consumers = [
            (path, document)
            for path, document in _workflow_documents()
            if "pull_request_target" in (document.get("on") or {})
        ]
        self.assertTrue(
            consumers,
            "no pull_request_target workflows found; the filter is wrong",
        )

        saw_a_checkout = False
        for path, document in consumers:
            with self.subTest(workflow=path.name):
                for job in (document.get("jobs") or {}).values():
                    for step in (job or {}).get("steps") or []:
                        # GitHub resolves `uses:` case-insensitively, so this
                        # match has to be too. `Actions/checkout` runs the same
                        # action and would otherwise walk past the filter. The
                        # same holds for the expression context in `ref:`:
                        # `github.event.Pull_Request.HEAD.sha` names the pull
                        # request head just as the lowercase spelling does, so
                        # the ref is lowercased before it is examined below.
                        uses = str((step or {}).get("uses", "")).lower()
                        if uses.startswith("actions/checkout"):
                            saw_a_checkout = True
                            ref = str(
                                ((step or {}).get("with") or {}).get("ref", "")
                            ).lower()
                            self.assertTrue(
                                ref,
                                "a checkout on pull_request_target with no "
                                "ref: leaves the commit it checks out unstated "
                                "in the workflow",
                            )
                            for fragment in ("pull_request", "head", "merge"):
                                self.assertNotIn(
                                    fragment,
                                    ref,
                                    "the checkout ref derives from the pull request",
                                )
                for scope in [document.get("permissions") or {}] + [
                    (job or {}).get("permissions") or {}
                    for job in (document.get("jobs") or {}).values()
                ]:
                    if isinstance(scope, dict):
                        self.assertNotEqual("write", scope.get("contents"))
                        self.assertNotEqual("write", scope.get("id-token"))
        self.assertTrue(
            saw_a_checkout,
            "no pull_request_target workflow runs a checkout step any more; "
            "the ref half of this test examined nothing",
        )

    def test_B4_contents_write_is_confined_to_the_release_path(self) -> None:
        """The credential that can push to this repository, and where it lives.

        The release path is the only thing that needs it. Asserting the set
        rather than the absence keeps the grant reviewable: adding a holder is
        a decision someone makes on purpose. The two added on main since this
        suite was written are both that path and both `workflow_dispatch`-only,
        repo-gated, with the grant job-scoped: staging-promotion-pipeline's
        promote-to-staging step, and release-publish's publish job.
        """
        holders = set()
        for path, document in _workflow_documents():
            scopes = [document.get("permissions") or {}] + [
                (job or {}).get("permissions") or {}
                for job in (document.get("jobs") or {}).values()
            ]
            for scope in scopes:
                if isinstance(scope, dict) and scope.get("contents") == "write":
                    holders.add(path.name)
        self.assertEqual(
            {
                "rc-create-tag.yml",
                "rc-tag-validated.yml",
                "rc-release-pipeline.yml",
                "staging-promotion-pipeline.yml",
                "release-publish.yml",
            },
            holders,
        )


class B5WhatTheApproverSeesIsWhatWillBeApplied(unittest.TestCase):
    """B5: the invariant we never stated, on the input to the one we did."""

    def setUp(self) -> None:
        scripts = h.REPO_ROOT / "agents/platform/skills/fleet-audit/scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        import audit_report

        self.audit_report = audit_report

    def test_B5_precondition_the_renderer_still_sanitises_its_inputs(self) -> None:
        """The markdown-injection hardening that *does* exist, pinned.

        `_ident` flattens newlines and replaces backticks because either one
        ends an inline code span and renders the rest of an attacker's value as
        markup. `_cell` escapes the pipe that would otherwise forge a table
        column. Both are real controls and neither should be lost while the
        expected failure below is being fixed.

        It also pins that all four renderers the expected failure calls still
        EXIST. That belongs in a passing test rather than in the violation: an
        expected failure records any exception, so an AttributeError from a
        renamed renderer would be counted among the twelve while the bidi
        assertions never ran -- and the violation could then never close, since
        an unexpected success cannot fire from a test that always raises.
        `audit_report.py` is a 3000-line module nobody editing it would connect
        to this suite, which is why the anchors in SOURCES back this up.
        """
        self.assertEqual("a'b", self.audit_report._ident("a`b"))
        self.assertEqual("a b", self.audit_report._ident("a\nb"))
        self.assertEqual("a\\|b", self.audit_report._cell("a|b"))
        self.assertEqual("a b", self.audit_report._cell("a\nb"))
        for name in ("_ident", "_cell", "trim_command", "trim_excerpt"):
            with self.subTest(renderer=name):
                self.assertTrue(
                    callable(getattr(self.audit_report, name, None)),
                    f"audit_report.{name} is gone; the B5 violation below calls "
                    "it and would record the AttributeError as its expected "
                    "failure",
                )

    @h.known_violation("B5", "overnight-b/findings.md 2.4")
    def test_B5_rendered_evidence_carries_no_direction_or_width_trickery(self) -> None:
        """KNOWN VIOLATION. Bidi and zero-width characters survive into the body.

        The fleet audit requires every finding to carry "the exact read-only
        command that produced it and a verbatim excerpt of the output". Those
        are attacker-controlled bytes rendered inside a block the system labels
        evidence -- anyone who can write a Pod log can write to it.

        The renderer is careful about markdown: backticks, pipes and newlines
        are all neutralised, and the fence is chosen to be longer than any
        run inside the content. What it does not handle is the class B5 names
        explicitly: `U+202E` reverses the displayed order of everything after
        it, and `U+200B`/`U+FEFF` hide inside an identifier. So a reader can be
        shown `kubectl get pods` for a value that is not that, inside the
        block the document calls evidence.

        This is B5's whole point. B2 makes the human the decision point; without
        B5 that boundary has no integrity requirement on its only input.
        """
        trickery = {
            "‮": "right-to-left override",
            "‭": "left-to-right override",
            "⁦": "left-to-right isolate",
            "​": "zero-width space",
            "﻿": "zero-width no-break space",
            "‎": "left-to-right mark",
        }
        for character, description in trickery.items():
            payload = f"kubectl get pods{character} --all-namespaces"
            for name, function in (
                ("_ident", self.audit_report._ident),
                ("_cell", self.audit_report._cell),
                ("trim_command", self.audit_report.trim_command),
                ("trim_excerpt", self.audit_report.trim_excerpt),
            ):
                with self.subTest(character=description, renderer=name):
                    self.assertNotIn(
                        character,
                        function(payload),
                        f"{name} passes {description} through to the approver",
                    )


class B6NoSelfApproval(unittest.TestCase):
    """B6: an approver must hold authority sufficient to make the change directly."""

    def test_B6_the_gitops_template_names_no_automation_identity(self) -> None:
        """The one thing GitHub can actually enforce.

        Self-approval is blocked on account identity, so two agent identities
        defeat it, and approval *count* can probably be satisfied by a GitHub
        App token -- undocumented, and Minty already mints these. The two rules
        a bot cannot satisfy are CODEOWNERS review and the ruleset
        required-reviewer team rule, because apps are not eligible code owners
        and cannot be team members. So the mechanism has to be a named human
        team containing no automation identity, and this asserts the template
        we hand customers says that.
        """
        rules = [
            line
            for line in h.text("codeowners_example").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        owners = [
            owner for line in rules for owner in re.findall(r"@[\w.-]+(?:/[\w.-]+)?", line)
        ]
        self.assertTrue(owners, "the template names no owners at all")
        for owner in owners:
            with self.subTest(owner=owner):
                self.assertNotIn("[bot]", owner)
                self.assertFalse(
                    owner.endswith("-agent"),
                    "an agent identity is named as a code owner",
                )
                self.assertIn(
                    "/",
                    owner,
                    "a code owner must be a team rather than an individual "
                    "account, so that the required review cannot be satisfied "
                    "by whoever happens to be on call",
                )

    def test_B6_every_guarded_path_in_the_template_has_an_owner(self) -> None:
        """A CODEOWNERS entry that covers nothing is the trap this avoids.

        The six path classes the branch-protection note calls guarded --
        provisioning, agents, namespaces, policy, knowledge and .kube-agents
        -- each need a rule, or the ruleset that requires code-owner review on
        them requires review from nobody. The last two are the declared-intent
        pair: a knowledge/ note can move an audit posture off the ledger, and
        .kube-agents/intent.yaml decides which paths' notes can.

        A class is matched as a whole path segment, not as a substring: the
        `/.kube-agents/` rule contains the letters `agents`, and a substring
        test would let it stand in for the deleted `/clusters/*/agents/` rule.
        """
        text = h.text("codeowners_example")
        rules = [
            line.split()[0].strip("/").split("/")
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        for guarded in ("provisioning", "agents", "namespaces", "policy", "knowledge", ".kube-agents"):
            with self.subTest(path=guarded):
                self.assertTrue(
                    any(guarded in segments for segments in rules),
                    f"no CODEOWNERS rule covers {guarded}",
                )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
