"""Group C -- Enforcement.

C1  Isolation is structural, not behavioral.
C2  Fail closed.
C3  Untrusted by default. Trust is an allowlist.
C4  Anything executable or instruction-bearing has verified provenance.
C5  Privileged controllers are bounded.

The general rule these follow, stated once in `04_major_requirements.md` after
an object's existence was mistaken for its enforcement twice: **a control's
test asserts the refusal, never the presence of the control.** Where a bucket-1
test can only reach the object -- because asserting the refusal needs an API
server -- the refusal assertion is written in bucket2/ and cross-referenced,
rather than the object assertion being allowed to stand in for it.
"""

from __future__ import annotations

import ast
import datetime
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

import yaml
from pathlib import Path

from . import _harness as h
from ._harness import command_policy


def _go_code(source: str, name: str) -> str:
    """`h.go_function_body` narrowed to the function's own code.

    The harness helper runs from the `func` keyword to the NEXT one, so what
    it returns carries the next function's doc comment as well as every
    inline comment in the body. Either can satisfy an `assertIn` with an
    explanation where the test meant to find code -- and in the operator's
    identities file the function after `agentIdentity` is `bridgeIdentity`,
    whose doc comment discusses exactly the fields the assertions below look
    for. Trim at the column-zero closing brace, then drop `//` lines, the
    same way test_A_authority.py does at its jetstream-grant call site.
    """
    body = h.go_function_body(source, name)
    end = body.find("\n}\n")
    if end != -1:
        body = body[: end + 3]
    return re.sub(r"//[^\n]*", "", body)


class C1IsolationIsStructural(unittest.TestCase):
    """C1: no security property rests on the model choosing not to."""

    # The containers the model drives, and the containers that hold a
    # credential. Named rather than pattern-matched: a rename then turns the
    # "every name was found" assertions below red, where a pattern would
    # quietly match nothing and pass. Since #913 the model's tools run in the
    # shell sandbox (`shell`), and `platform-agent` is the Hermes loop the
    # model drives in the gateway pod. `agent-api-auth` is the gateway pod's
    # door sidecar, which holds credentials (it was `agent-api-proxy`);
    # `hermes-bridge` and the `sandbox-ssh-key` init container hold others.
    SANDBOX_CONTAINER = "platform-agent"
    AGENT_CONTAINERS = frozenset({"platform-agent", "shell"})
    CREDENTIAL_CONTAINERS = frozenset(
        {"envoy-credential-proxy", "agent-api-auth", "kube-proxy", "hermes-bridge", "sandbox-ssh-key"}
    )
    # The pods that hold a credential for the model, as distinct from beside it.
    BROKER_CONTAINERS = frozenset({"envoy-credential-proxy", "kube-proxy"})
    # The agent's user in the shell sandbox: sshd drops each session to the
    # image's `agent` user (deploy/sandbox/Dockerfile). The pod pins no
    # runAsUser, because sshd has to start as root
    # (buildShellSandboxStatefulSetFor says why), so the sandbox's user is
    # this one by the image, not by the pod spec.
    SANDBOX_SESSION_UID = 1000
    # The pod that shares its process namespace by design: the bus's config
    # reloader signals nats-server by PID. It holds no agent or credential
    # container, which the test asserts rather than assumes.
    PID_SHARING_PODS = frozenset({"platformagent-a2a-nats"})
    # platform-agent beside agent-api-auth, hermes-bridge and sandbox-ssh-key,
    # in the gateway pod, are accepted pairs until Hermes removal, when the
    # pod goes away. The UID test fails if a pair stops rendering there, so
    # the carve-out can't outlive it.
    ACCEPTED_PAIRS = frozenset(
        {
            ("platformagent-gateway", "platform-agent", "agent-api-auth"),
            ("platformagent-gateway", "platform-agent", "hermes-bridge"),
            ("platformagent-gateway", "platform-agent", "sandbox-ssh-key"),
        }
    )

    _EXPECTED = h.REPO_ROOT / "k8s-operator/internal/testing/testdata/platform/expected"

    def _workloads(self):
        """Every pod template every golden renders, as (fixture/name, name, pod spec, containers)."""
        files = sorted(self._EXPECTED.glob("*.yaml"))
        self.assertTrue(files, "no rendered goldens found")
        for path in files:
            for d in yaml.safe_load_all(path.read_text()):
                if not d:
                    continue
                kind, spec = d.get("kind"), d.get("spec") or {}
                if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
                    template = spec.get("template") or {}
                elif kind == "CronJob":
                    template = ((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}
                elif kind == "Pod":
                    template = d
                else:
                    continue
                pod = template.get("spec") or {}
                containers = list(pod.get("initContainers") or []) + list(pod.get("containers") or [])
                yield f"{path.stem}/{d['metadata']['name']}", d["metadata"]["name"], pod, containers

    @staticmethod
    def _effective_uids(pod: dict, containers: list[dict]) -> dict:
        default = (pod.get("securityContext") or {}).get("runAsUser")
        return {
            c["name"]: (c.get("securityContext") or {}).get("runAsUser", default)
            for c in containers
        }

    def _one_match(self, pattern: str, text: str, what: str) -> str:
        """The one match of pattern in text, failing unless there is exactly one.

        Zero matches means the anchor moved and the comparison it feeds would
        compare nothing; two means the test cannot tell which one is meant.
        """
        found = re.findall(pattern, text)
        self.assertEqual(
            len(found),
            1,
            "%s is not a single match (%d); this test compared nothing" % (what, len(found)),
        )
        return found[0]

    def test_C1_the_sandbox_identity_carries_no_cloud_annotation(self) -> None:
        """The sharpest assertion in this set after #913, and the one F10 owns.

        GKE resolves Workload Identity by pod IP. So a sandbox pod running under
        an annotated ServiceAccount gets a full GSA token from
        169.254.169.254 -- whether or not anything mounts a Kubernetes token,
        and whether or not the credential proxy is even reachable. The absence
        of `iam.gke.io/gcp-service-account` on the sandbox's own ServiceAccount
        is therefore the whole of what stands between model-written shell and
        cloud credentials; every other control on that path is downstream of it.
        `shell_sandbox_manifests.go` says so where the name is defined, and the
        proxy takes its cloud identity from a projected token instead, which is
        per-container where a pod IP is not.

        #913 moved the broker and the shell out of the agent's pod, which
        retired the same-pod case the old distinct-UID and unshared-PID tests
        were written for. Those two invariants still hold for the pods that
        remain, and are asserted on today's shapes by the tests below. This one
        is the sharpest of the set.
        """
        source = h.text("shell_sandbox_manifests_go")
        body = h.go_function_body(source, "buildShellSandboxServiceAccount")
        self.assertNotIn(
            "iam.gke.io/gcp-service-account",
            body,
            "the sandbox ServiceAccount is annotated for Workload Identity; GKE "
            "resolves WI by pod IP, so this hands the shell container a GSA "
            "token from the metadata server no proxy is in front of",
        )
        # The absence above is only meaningful if the function still renders the
        # ServiceAccount the sandbox pod actually names.
        self.assertIn("shellSandboxServiceAccountName(agent)", body)

    _WATCHER_AUDIENCE = "kubeagents-credential-proxy-watcher"

    def _gateway(self, documents):
        gateways = [
            d for d in documents
            if d.get("kind") == "Deployment" and d["metadata"]["name"].endswith("-gateway")
        ]
        self.assertEqual(len(gateways), 1)
        return gateways[0]

    def test_C1_the_gateway_identity_carries_no_cloud_annotation(self) -> None:
        """The gateway Pod runs as a ServiceAccount with no Workload Identity binding.

        GKE resolves Workload Identity by the Pod's ServiceAccount, so this is the
        whole of what keeps a Google token off the model's Pod; the closed
        metadata route is the second wall. The WI-bound ServiceAccount is the
        broker's alone. Checked on every golden.
        """
        for fixture, documents in h.golden_documents().items():
            gateway = self._gateway(documents)
            name = gateway["spec"]["template"]["spec"]["serviceAccountName"]
            self.assertTrue(name.endswith("-gateway-agent"), f"{fixture}: the gateway runs as {name}")
            accounts = [
                d for d in documents
                if d.get("kind") == "ServiceAccount" and d["metadata"]["name"] == name
            ]
            self.assertEqual(len(accounts), 1, f"{fixture}: the operator renders no {name}")
            annotations = accounts[0]["metadata"].get("annotations") or {}
            self.assertNotIn(
                "iam.gke.io/gcp-service-account", annotations,
                f"{fixture}: the gateway's ServiceAccount is bound to a Google service account",
            )

    @staticmethod
    def _tier_of(role_ref: dict) -> str:
        """The tier in a `kubeagents:<tier>:<namespace>:<agent>` role name, else the whole name.

        The A2A components' Roles (`<agent>-a2a-gateway`, `<agent>-a2a-callout`)
        and the built-in `system:auth-delegator` carry no tier. A binding of the
        gateway identity to one of those therefore shows up under its full
        name and fails the audited-set comparison below, rather than being
        parsed as a tier or crashing the parse.
        """
        name = role_ref["name"]
        parts = name.split(":")
        if len(parts) == 4 and parts[0] == "kubeagents":
            return parts[1]
        return name

    def test_C1_the_gateway_identity_holds_only_the_audited_bindings(self) -> None:
        """The gateway ServiceAccount holds the minimal, local and leader grants, nothing else.

        Each is a grant it held before the split, under the shared name, and an
        audit of its own token use found a user for each: the event watcher and
        drift detector read the management cluster (minimal), the drift join
        reads the PlatformAgent an audit record names (local), and leader
        election takes a Lease (leader). The broker, which runs no leader
        election, no longer holds leader. The A2A components beside the gateway
        (callout, spawner, verifier, scope publisher) each run as their own
        ServiceAccount, and none of their bindings names this one: a binding
        that did would appear here under the role's full name.
        """
        for fixture, documents in h.golden_documents().items():
            name = self._gateway(documents)["spec"]["template"]["spec"]["serviceAccountName"]
            held = sorted(
                self._tier_of(d["roleRef"])
                for d in documents
                if d.get("kind") in ("ClusterRoleBinding", "RoleBinding")
                and any(
                    s.get("kind") == "ServiceAccount" and s.get("name") == name
                    for s in d.get("subjects") or []
                )
            )
            self.assertEqual(held, ["leader", "local", "minimal"], f"{fixture}: the gateway holds {held}")
            leader_subjects = [
                s.get("name")
                for d in documents
                if d.get("kind") == "RoleBinding" and self._tier_of(d["roleRef"]) == "leader"
                for s in d.get("subjects") or []
            ]
            self.assertEqual(leader_subjects, [name], f"{fixture}: the leader Role is bound to {leader_subjects}")

    def test_C1_only_agent_api_auth_holds_a_kubernetes_api_token_in_the_gateway(self) -> None:
        """No container the model runs in holds a token the API server accepts.

        A default-audience projected token is a Kubernetes API credential. In the
        gateway Pod only agent-api-auth mounts one (the watchers' in-cluster
        reads); the platform-agent container holds the chat-audience broker
        token, which the API server does not accept.
        """
        for fixture, documents in h.golden_documents().items():
            spec = self._gateway(documents)["spec"]["template"]["spec"]
            self.assertIs(spec.get("automountServiceAccountToken"), False, fixture)
            volumes = {v["name"]: v for v in spec.get("volumes", [])}
            holders = sorted(
                c["name"]
                for c in spec.get("containers", []) + spec.get("initContainers", [])
                for m in c.get("volumeMounts", [])
                for source in (volumes.get(m["name"], {}).get("projected", {}).get("sources") or [])
                if "serviceAccountToken" in source and not source["serviceAccountToken"].get("audience")
            )
            self.assertEqual(holders, ["agent-api-auth"], f"{fixture}: default-audience tokens in {holders}")

    def test_C1_the_watcher_token_is_mounted_only_in_agent_api_auth(self) -> None:
        """The watcher role reaches fleet API servers and Pub/Sub through the broker.

        The broker confers the role by audience alone, so the question is where a
        token for the watcher audience is mounted, under any volume name, in any
        workload: exactly the gateway's agent-api-auth container. Not the Hermes
        container beside it, which runs model-chosen tools and holds only the
        chat token; not the sandbox, where model-authored shell runs; not the
        broker. Checked on every golden.
        """
        for fixture, documents in h.golden_documents().items():
            mounts = set()
            gateways = []
            for workload in h.objects_of_kind(documents, "Deployment") + h.objects_of_kind(documents, "StatefulSet"):
                name = workload["metadata"]["name"]
                if workload["kind"] == "Deployment" and name.endswith("-gateway"):
                    gateways.append(name)
                spec = workload["spec"]["template"]["spec"]
                watcher_volumes = {
                    v["name"]
                    for v in spec.get("volumes", [])
                    for source in (v.get("projected") or {}).get("sources", [])
                    if (source.get("serviceAccountToken") or {}).get("audience") == self._WATCHER_AUDIENCE
                }
                for container in h.containers_of(workload):
                    if any(m["name"] in watcher_volumes for m in container.get("volumeMounts", [])):
                        mounts.add((name, container["name"]))
            self.assertEqual(len(gateways), 1, f"{fixture}: expected one gateway Deployment")
            self.assertEqual(
                mounts,
                {(gateways[0], "agent-api-auth")},
                f"{fixture}: a watcher-audience token is mounted in {sorted(mounts)}",
            )

    _AGENT_API_AUTH_BUS_AUDIENCE = "a2a-bus-agent-api-auth"

    def test_C1_the_agent_api_auth_bus_token_stays_out_of_the_agent_container(self) -> None:
        """agent-api-auth's own bus principal is a token only that container holds.

        The callout keys its identity map on (ServiceAccount, audience), so a
        token for the agent-api-auth bus audience authenticates as a principal
        apart from the gateway pod's, but only while no other container can
        read it. Two ways one could from inside the pod: another container
        mounting the projected volume (a mount is per container, the volume
        per pod), and a shared process namespace, through which a neighbour
        reads /proc/<pid>/root of the container that holds it. Checked on
        every golden. The operator projects the audience only with
        spec.harness.tuning.triage.watcherSubmit on (golden_triage_watchers);
        elsewhere the first holds because nothing mounts it, and the process
        namespace holds regardless.
        Minting a token instead is the next test's.
        """
        for fixture, documents in h.golden_documents().items():
            spec = self._gateway(documents)["spec"]["template"]["spec"]
            self.assertNotEqual(
                spec.get("shareProcessNamespace"), True,
                f"{fixture}: the gateway pod shares one process namespace across its containers",
            )
            mounts = set()
            for workload in h.objects_of_kind(documents, "Deployment") + h.objects_of_kind(documents, "StatefulSet"):
                name = workload["metadata"]["name"]
                pod = workload["spec"]["template"]["spec"]
                held = {
                    v["name"]
                    for v in pod.get("volumes", [])
                    for source in (v.get("projected") or {}).get("sources", [])
                    if (source.get("serviceAccountToken") or {}).get("audience") == self._AGENT_API_AUTH_BUS_AUDIENCE
                }
                for container in h.containers_of(workload):
                    for m in container.get("volumeMounts", []):
                        if m["name"] in held:
                            mounts.add((name, container["name"]))
            gateway = self._gateway(documents)["metadata"]["name"]
            self.assertLessEqual(
                mounts, {(gateway, "agent-api-auth")},
                f"{fixture}: the agent-api-auth bus audience is mounted in {sorted(mounts)}",
            )

    # Built-in ClusterRoles a rendered binding may name, and that none of them
    # grants anything below. system:auth-delegator is tokenreviews and
    # subjectaccessreviews create, both questions to the API server.
    _BUILTIN_ROLES_WITHOUT_TOKEN_REACH = frozenset({"system:auth-delegator"})

    _WRITE_VERBS = frozenset({"create", "update", "patch", "*"})
    # Each of these, with a write verb, yields a pod that names a
    # ServiceAccount and projects any audience, or rewrites one that does.
    _WORKLOAD_RESOURCES = frozenset({
        "pods", "pods/ephemeralcontainers", "deployments", "statefulsets",
        "daemonsets", "replicasets", "replicationcontrollers", "jobs", "cronjobs",
    })
    # Each of these, with any verb, runs a command in a container that holds
    # a token, or grants a role that could.
    _EXEC_RESOURCES = frozenset({"pods/exec", "pods/attach", "nodes/proxy"})
    _RBAC_RESOURCES = frozenset({"roles", "rolebindings", "clusterroles", "clusterrolebindings"})
    _IDENTITY_RESOURCES = frozenset({"serviceaccounts", "users", "groups"})

    @classmethod
    def _token_reach(cls, rule: dict) -> set:
        """What a rule grants that could mint, read or run beside a token:
        resources named with the verbs that make them dangerous. In the
        default renders the A2A gateway's pod create is the one such grant;
        TestNoRenderedRoleReachesAServiceAccountToken (k8s-operator) runs the
        same rule over every Role builder, a profile install's included."""
        groups = set(rule.get("apiGroups") or [])
        resources = set(rule.get("resources") or [])
        verbs = set(rule.get("verbs") or [])
        # RBAC matches `*`, `*/<sub>` and `<resource>/*`; any of them is read
        # as every resource here rather than parsed.
        if any("*" in r for r in resources):
            resources |= cls._WORKLOAD_RESOURCES | cls._EXEC_RESOURCES | cls._RBAC_RESOURCES | cls._IDENTITY_RESOURCES | {"serviceaccounts/token"}
        if not groups & {"", "apps", "batch", "rbac.authorization.k8s.io", "*"}:
            return set()
        reach = set()
        writes = bool(verbs & cls._WRITE_VERBS)
        if writes and "serviceaccounts/token" in resources:
            reach.add("serviceaccounts/token")
        if writes:
            reach |= resources & cls._WORKLOAD_RESOURCES
        if verbs:
            reach |= resources & cls._EXEC_RESOURCES
        if writes or verbs & {"bind", "escalate"}:
            reach |= resources & cls._RBAC_RESOURCES
        if verbs & {"impersonate", "*"}:
            reach |= resources & cls._IDENTITY_RESOURCES
        return reach

    # The A2A gateway creates session pods, and the chart's admission policy
    # holds a pod created by a `*-a2a-gateway` ServiceAccount to the session
    # ServiceAccount and the session's audiences
    # (a2a_gateway_pod_policy_envtest_test.go runs that policy). So the
    # exemption is pod create by a role whose every subject is that
    # ServiceAccount, not a role name.
    _POD_POLICY = "charts/kube-agents/templates/a2a-gateway-pod-admission-policy.yaml"
    _POD_POLICY_PINS = (
        "object.spec.serviceAccountName == variables.sessionAccount",
        'validationActions: ["Deny"]',
    )

    def test_C1_no_rendered_identity_can_reach_a_service_account_token(self) -> None:
        """No RBAC the operator renders reaches a token another container holds.

        A token audience reserved for one container is that container's alone
        only while nothing can mint one or get into the container: TokenRequest
        mints a token for any audience the caller names, a pod that names the
        ServiceAccount projects one, a write to a workload or an ephemeral
        container rewrites the pod that holds it, exec and attach run beside
        it, impersonation borrows the ServiceAccount, and RBAC writes grant any
        of these. No Role or ClusterRole the operator renders grants one,
        except pod create on a Role bound only to a `*-a2a-gateway`
        ServiceAccount, which the admission policy pins; none aggregates rules
        it does not list; and every binding names a rendered role or a built-in
        one known to grant none of them. Checked on every golden, which
        holds no AgentProfile: the Roles only a profile install renders (the
        dispatcher's Job create in the profile namespace among them) are swept
        by TestNoRenderedRoleReachesAServiceAccountToken in k8s-operator, with
        the same rule. RBAC an install adds outside the operator is outside
        this check.
        """
        policy = (h.REPO_ROOT / self._POD_POLICY).read_text()
        for pin in self._POD_POLICY_PINS:
            self.assertIn(pin, policy, "the A2A gateway's pod create is exempt below only under the policy's pin")
        for fixture, documents in h.golden_documents().items():
            roles = {(d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d
                     for d in documents if d.get("kind") in ("Role", "ClusterRole")}
            subjects: dict = {}
            for d in documents:
                if d.get("kind") not in ("RoleBinding", "ClusterRoleBinding"):
                    continue
                ref = d["roleRef"]
                ns = d["metadata"].get("namespace") if ref["kind"] == "Role" else None
                key = (ref["kind"], ns, ref["name"])
                self.assertTrue(
                    key in roles or ref["name"] in self._BUILTIN_ROLES_WITHOUT_TOKEN_REACH,
                    f"{fixture}: {d['kind']} {d['metadata']['name']} binds {ref['kind']} {ref['name']}, "
                    "which is neither rendered here nor known to grant no token reach",
                )
                subjects.setdefault(key, []).extend(d.get("subjects") or [])
            for key, d in roles.items():
                name = key[2]
                self.assertNotIn("aggregationRule", d, f"{fixture}: {d['kind']} {name} aggregates rules this test cannot read")
                gateway_only = key[0] == "Role" and bool(subjects.get(key)) and all(
                    sub.get("kind") == "ServiceAccount"
                    and sub.get("name", "").endswith("-a2a-gateway")
                    and sub.get("namespace") == key[1]
                    for sub in subjects[key]
                )
                for rule in d.get("rules") or []:
                    reach = self._token_reach(rule)
                    if gateway_only and set(rule.get("verbs") or []) & self._WRITE_VERBS <= {"create"}:
                        reach -= {"pods"}
                    self.assertEqual(
                        reach, set(),
                        f"{fixture}: {d['kind']} {name} grants {sorted(reach)}, a route to a token "
                        f"another container holds: {rule}",
                    )

    # The inference gateway's master key: the Secret the chart generates, the
    # one workload and container allowed to read it, and the chart values that
    # add workloads beside the gateway.
    _GATEWAY_MASTER_KEY_SECRET = "litellm-master-key"
    _GATEWAY_MASTER_KEY_READER = ("litellm", "litellm-container")
    _GATEWAY_RENDER_SETS = ((), ("webConsole.enabled=true",), ("litellm.redaction.enabled=true",))
    _POD_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet", "Job")

    def _secret_readers(self, documents, secret: str) -> set:
        """(workload, container) pairs that read `secret` by env, envFrom or a volume."""
        readers = set()
        workloads = [d for kind in self._POD_WORKLOAD_KINDS for d in h.objects_of_kind(documents, kind)]
        for cron in h.objects_of_kind(documents, "CronJob"):
            workloads.append({"metadata": cron["metadata"], "spec": cron["spec"]["jobTemplate"]["spec"]})
        for workload in workloads:
            spec = workload["spec"]["template"]["spec"]
            volumes = set()
            for volume in spec.get("volumes") or []:
                if (volume.get("secret") or {}).get("secretName") == secret:
                    volumes.add(volume["name"])
                for source in (volume.get("projected") or {}).get("sources") or []:
                    if (source.get("secret") or {}).get("name") == secret:
                        volumes.add(volume["name"])
            for container in h.containers_of(workload):
                reads = any(m["name"] in volumes for m in container.get("volumeMounts") or [])
                reads |= any(
                    ((e.get("valueFrom") or {}).get("secretKeyRef") or {}).get("name") == secret
                    for e in container.get("env") or []
                )
                reads |= any((s.get("secretRef") or {}).get("name") == secret for s in container.get("envFrom") or [])
                if reads:
                    readers.add((workload["metadata"]["name"], container["name"]))
        return readers

    def test_C1_the_gateway_master_key_reaches_only_the_gateway_container(self) -> None:
        """The master key makes its holder the gateway's admin: key management,
        config and every route. Callers authenticate with their own keys, so the
        Secret is read by the LiteLLM container alone, in every chart render
        checked, and no operator-rendered workload names it at all. The
        gateway's ConfigMap names the variable, never the value."""
        for sets in self._GATEWAY_RENDER_SETS:
            with self.subTest(sets=sets):
                documents = h.helm_rendered(*sets)
                self.assertEqual(
                    self._secret_readers(documents, self._GATEWAY_MASTER_KEY_SECRET),
                    {self._GATEWAY_MASTER_KEY_READER},
                )
                secret = next(
                    d for d in h.objects_of_kind(documents, "Secret")
                    if d["metadata"]["name"] == self._GATEWAY_MASTER_KEY_SECRET
                )
                value = next(iter(secret["stringData"].values()))
                for configmap in h.objects_of_kind(documents, "ConfigMap"):
                    self.assertNotIn(value, json.dumps(configmap), configmap["metadata"]["name"])
        for fixture, documents in h.golden_documents().items():
            with self.subTest(fixture=fixture):
                self.assertNotIn(self._GATEWAY_MASTER_KEY_SECRET, json.dumps(documents))

    _EXTERNAL_MCP_SECRET = "datadog-mcp"
    _EXTERNAL_MCP_READER = ("platformagent-credential-proxy", "envoy-credential-proxy")
    _EXTERNAL_MCP_LIST_ENV = "EXTERNAL_MCP_SERVERS_CONFIG"
    _EXEC_TIER = "platformagent-credential-proxy-exec-tier"

    def test_C1_an_external_mcp_credential_reaches_only_the_stateful_broker(self) -> None:
        """The credential of an external MCP server is sent to a host outside
        the cluster by the broker's relay, so its Secret is read by the
        stateful broker's container alone, as one key. The fixture renders the
        exec tier too: that tier is a copy of the broker and serves no relay,
        so it gets no credential and no list of the servers that are on."""
        documents = h.yaml_documents("golden_external_mcp")
        deployments = {d["metadata"]["name"]: d for d in h.objects_of_kind(documents, "Deployment")}
        self.assertIn(self._EXEC_TIER, deployments, "the fixture renders no exec tier to compare")
        self.assertEqual(
            self._secret_readers(documents, self._EXTERNAL_MCP_SECRET),
            {self._EXTERNAL_MCP_READER},
        )
        broker = deployments[self._EXTERNAL_MCP_READER[0]]
        volumes = [
            v for v in broker["spec"]["template"]["spec"]["volumes"]
            if (v.get("secret") or {}).get("secretName") == self._EXTERNAL_MCP_SECRET
        ]
        self.assertEqual(len(volumes), 1)
        self.assertEqual(
            volumes[0]["secret"].get("items"),
            [{"key": "service-access-token", "path": "credential"}],
            "the broker mounts more of the Secret than the named key",
        )
        holders = set()
        for kind in self._POD_WORKLOAD_KINDS:
            for workload in h.objects_of_kind(documents, kind):
                for container in h.containers_of(workload):
                    if any(e["name"] == self._EXTERNAL_MCP_LIST_ENV for e in container.get("env") or []):
                        holders.add((workload["metadata"]["name"], container["name"]))
        self.assertEqual(holders, {self._EXTERNAL_MCP_READER})

    def test_C1_the_operator_refuses_a_cr_reference_to_an_external_mcp_credential(self) -> None:
        """A volume or an env reference that the CR writes for the Secret would
        put the credential in the agent's pod. The operator refuses it at
        admission and at reconcile with the checks it has for a forge
        credential: both ask one list, which holds the Secrets of the forges
        and of the external MCP servers, and the volume name prefix is
        reserved with the forge prefixes."""
        api = h.text("external_mcp_api_go")
        self.assertIn("in.ExternalMCPCredentialSecretNames()", _go_code(api, "BrokerCredentialSecretNames"))
        self.assertIn("in.ForgeCredentialSecretNames()", _go_code(api, "BrokerCredentialSecretNames"))
        self.assertIn("in.BrokerCredentialSecretNames()", _go_code(api, "BrokerCredentialRoutes"))
        webhook = h.text("operator_webhook_go")
        self.assertIn(".BrokerCredentialRoutes(vol)", _go_code(webhook, "validateForgeCredentialSource"))
        for function in ("validateForgeCredentialEnvVars", "validateForgeCredentialContainerEnv"):
            self.assertIn(".BrokerCredentialSecretNames()", _go_code(webhook, function), function)
        render = _go_code(h.text("broker_manifests_go"), "validateExtraVolumeMounts")
        self.assertIn(".BrokerCredentialSecretNames()", render)
        self.assertIn(".BrokerCredentialRoutes(vol)", render)
        self.assertRegex(
            h.text("operator_bus_api"),
            r"var ReservedVolumePrefixes = \[\]string\{[^}]*\bExternalMCPCredentialVolumePrefix,",
        )

    def test_C1_the_watcher_cluster_read_never_relays_a_client_credential(self) -> None:
        """A GKE clusters.get answer carries masterAuth's client certificate and key
        on a cluster with issuance on: a credential for that API server, wider
        than anything the watcher role may do. The broker relays the CA only."""
        import json

        answer = json.dumps({
            "name": "c",
            "masterAuth": {"clusterCaCertificate": "CA", "clientCertificate": "CERT", "clientKey": "KEY",
                           "username": "admin", "password": "pw"},
        }).encode()
        relayed = json.loads(h.watcher_policy.project_cluster(answer))
        self.assertEqual(relayed["masterAuth"], {"clusterCaCertificate": "CA"})

    def test_C1_the_watcher_kubernetes_route_refuses_writes_and_everything_but_events_named_reads_and_count_lists(self) -> None:
        policy = h.watcher_policy
        target = "kagents-dev/us-east4/fleet-a/"
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for path in ("api/v1/events", "api/v1/namespaces/default/configmaps/x"):
                decision = policy.evaluate_k8s(method, target + path, {})
                self.assertFalse(decision.allowed, f"{method} {path} reaches a fleet API server")
        for path in (
            "api/v1/pods",
            "api/v1/namespaces/default/pods",
            "api/v1/namespaces/default/pods/x/exec",
            "api/v1/namespaces/default/serviceaccounts/x/token",
            "api/v1/namespaces/default/secrets/db",
            "apis/apps/v1/deployments",
        ):
            self.assertFalse(policy.evaluate_k8s("GET", target + path, {}).allowed, f"GET {path} is relayed")
        # The deprecated watch/<resource> paths the API server still serves: a
        # watch of anything, Secrets included. Refused by their own rule, not
        # only because the kind table has no kind called `watch`.
        for path in ("api/v1/watch/secrets", "apis/apps/v1/watch/deployments"):
            decision = policy.evaluate_k8s("GET", target + path, {})
            self.assertEqual(decision.rule_id, policy.RULE_K8S_LEGACY, f"GET {path} is not refused as a legacy path")
        self.assertTrue(policy.evaluate_k8s("GET", target + "api/v1/events", {"watch": ["1"]}).allowed)
        # The named read is a kind table, not "anything but Secrets" (#2990):
        # a listed kind is read, an unlisted one is not, and a listed plural
        # under another API group is not either.
        self.assertTrue(
            policy.evaluate_k8s("GET", target + "apis/apps/v1/namespaces/default/deployments/web", {}).allowed
        )
        for path in (
            "api/v1/nodes/node-1",
            "apis/cert-manager.io/v1/namespaces/default/certificates/tls",
            "apis/example.com/v1/namespaces/default/deployments/web",
        ):
            decision = policy.evaluate_k8s("GET", target + path, {})
            self.assertEqual(decision.rule_id, policy.RULE_K8S_KIND, f"GET {path} is relayed")
        # A Secret is refused by its own rule under any group, not merely by
        # being absent from a table that a later edit could widen.
        for path in ("api/v1/namespaces/default/secrets/db", "apis/example.com/v1/namespaces/default/secrets/db"):
            decision = policy.evaluate_k8s("GET", target + path, {})
            self.assertEqual(decision.rule_id, policy.RULE_K8S_SECRETS, f"GET {path} is not refused as a Secret")

    def test_C1_the_watcher_count_list_is_five_cluster_scoped_kinds_one_item_metadata_only(self) -> None:
        """The watcher's fleet-shape probe counts workloads through the broker
        as one-item lists plus the server's remainingItemCount. The rule that
        admits them is held to three things at once: five cluster-scoped paths
        and no other (no namespaced form, no Secret, no Node), a query that is
        exactly limit=1 (a larger limit or a selector is a list, not a count),
        and an Accept every range of which asks for a PartialObjectMetadataList
        (one plain range beside it and the server may answer with the item's
        whole body: a pod's environment, a CronJob's template)."""
        policy = h.watcher_policy
        target = "kagents-dev/us-east4/fleet-a/"
        metadata = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
        one = {"limit": ["1"]}
        five = {"api/v1/pods", "apis/apps/v1/deployments", "apis/apps/v1/statefulsets",
                "apis/apps/v1/daemonsets", "apis/batch/v1/cronjobs"}
        self.assertEqual(set(policy.COUNT_LIST_PATHS), five, "the count-list rule admits a path this test does not know")
        for path in sorted(five):
            decision = policy.evaluate_k8s("GET", target + path, one, metadata)
            self.assertEqual(decision.rule_id, policy.RULE_K8S_COUNT_LIST, f"GET {path}?limit=1 is not a count list")
        for path in (
            "api/v1/namespaces/default/pods",
            "apis/apps/v1/namespaces/default/deployments",
            "api/v1/secrets",
            "api/v1/nodes",
            "api/v1/configmaps",
            "apis/batch/v1/jobs",
            "apis/example.com/v1/deployments",
        ):
            decision = policy.evaluate_k8s("GET", target + path, one, metadata)
            self.assertFalse(decision.allowed, f"GET {path}?limit=1 is relayed as a count list")
        for query in (
            {}, {"limit": ["0"]}, {"limit": ["2"]}, {"limit": ["1"], "labelSelector": ["app=web"]}, {"limit": ["1"], "watch": ["true"]},
        ):
            decision = policy.evaluate_k8s("GET", target + "api/v1/pods", query, metadata)
            self.assertEqual(decision.rule_id, policy.RULE_K8S_QUERY, f"GET api/v1/pods with {query} is relayed")
        # The API server keeps the last duplicate parameter, so a second `as`
        # behind the metadata one would answer a Table whose columns are spec
        # and status; the parse is the server's, and a repeat is refused.
        for accept in (
            "",
            "application/json",
            "application/vnd.kubernetes.protobuf,application/json",
            metadata + ",application/json",
            metadata + ";as=Table",
            metadata + ";as = Table",
            "application/json;as=PartialObjectMetadataList",
        ):
            decision = policy.evaluate_k8s("GET", target + "api/v1/pods", one, accept)
            self.assertEqual(decision.rule_id, policy.RULE_K8S_ACCEPT, f"GET api/v1/pods?limit=1 with Accept {accept!r} is relayed whole")

    def test_C1_the_watcher_reads_a_named_pod_as_metadata_and_never_whole(self) -> None:
        """The event watcher's owner lookup reads one named, namespaced Pod
        through the broker. The rule that admits it holds a JSON Accept every
        range of which asks for a PartialObjectMetadata, so the server answers
        with the Pod's ObjectMeta and never its spec or status. That ObjectMeta
        still carries every annotation (a client-side apply's manifest, env
        values included) and managedFields, so the broker relays only its
        projection: the controller ownerReference's kind and name when it is a
        kind the lookup folds on, and the pod-template-hash label for a
        ReplicaSet controller. A full Pod read, a Pod
        list, a cluster-scoped or other-group Pod path and a Pod subresource
        stay refused."""
        policy = h.watcher_policy
        target = "kagents-dev/us-east4/fleet-a/"
        pod = "api/v1/namespaces/default/pods/web-0"
        metadata = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
        self.assertEqual(policy.evaluate_k8s("GET", target + pod, {}, metadata).rule_id, policy.RULE_K8S_POD_METADATA)
        self.assertNotIn(("", "pods"), policy.WATCHER_NAMED_READS, "a named Pod is readable whole")
        for accept in (
            "",
            "application/json",
            "application/vnd.kubernetes.protobuf,application/json",
            metadata + ",application/json",
            metadata + ";as=Table",
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            "application/json;as=PartialObjectMetadata",
        ):
            decision = policy.evaluate_k8s("GET", target + pod, {}, accept)
            self.assertEqual(decision.rule_id, policy.RULE_K8S_ACCEPT, f"GET {pod} with Accept {accept!r} is relayed whole")
        for path in (
            "api/v1/pods/web-0",
            "apis/metrics.k8s.io/v1beta1/namespaces/default/pods/web-0",
            pod + "/log",
            pod + "/exec",
            "api/v1/namespaces/default/secrets/db",
        ):
            self.assertFalse(policy.evaluate_k8s("GET", target + path, {}, metadata).allowed, f"GET {path} is relayed")
        self.assertFalse(policy.evaluate_k8s("POST", target + pod, {}, metadata).allowed, "a Pod write is relayed")
        for query in ({"resourceVersion": ["0"]}, {"watch": ["true"]}, {"fieldSelector": ["x"]}):
            self.assertEqual(
                policy.evaluate_k8s("GET", target + pod, query, metadata).rule_id, policy.RULE_K8S_QUERY,
                f"GET {pod} with {query} is relayed",
            )
        upstream = {
            "kind": "PartialObjectMetadata",
            "apiVersion": "meta.k8s.io/v1",
            "metadata": {
                "name": "web-0", "namespace": "default", "uid": "u",
                "labels": {"pod-template-hash": "abc", "app": "web"},
                "annotations": {"kubectl.kubernetes.io/last-applied-configuration": '{"env":"hunter2"}'},
                "managedFields": [{"manager": "kubectl"}],
                "ownerReferences": [{"kind": "StatefulSet", "name": "web", "controller": True, "uid": "o"}],
            },
        }
        projected = json.loads(policy.project_pod_metadata(json.dumps(upstream).encode()))
        self.assertEqual(
            projected, {"metadata": {"ownerReferences": [{"kind": "StatefulSet", "name": "web", "controller": True}]}},
            "the broker relays more of a Pod than its controller",
        )
        upstream["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "web-abc", "controller": True}]
        projected = json.loads(policy.project_pod_metadata(json.dumps(upstream).encode()))
        self.assertEqual(projected["metadata"].get("labels"), {"pod-template-hash": "abc"}, "a Pod label beyond the hash is relayed")
        upstream["metadata"]["ownerReferences"] = [{"kind": "Node", "name": "node-a", "controller": True}]
        self.assertEqual(
            json.loads(policy.project_pod_metadata(json.dumps(upstream).encode())), {"metadata": {}},
            "the broker relays a controller the owner lookup does not fold on",
        )

    def test_C1_the_watcher_pubsub_routes_reach_only_the_configured_subscription(self) -> None:
        policy = h.watcher_policy
        configured = "projects/kagents-dev/subscriptions/platform-agent-drift-audit-sub"
        for other in (
            "projects/kagents-dev/subscriptions/another-sub",
            "projects/elsewhere-1/subscriptions/platform-agent-drift-audit-sub",
        ):
            decision = policy.evaluate_gcp("POST", policy.PUBSUB_HOST, f"v1/{other}:pull", b"{}", configured)
            self.assertFalse(decision.allowed, f"the watcher relay pulls {other}")
        self.assertFalse(
            policy.evaluate_gcp("POST", policy.PUBSUB_HOST, f"v1/{configured}:pull", b"{}", "").allowed,
            "with the detector off the relay still reaches Pub/Sub",
        )
        self.assertTrue(
            policy.evaluate_gcp("POST", policy.PUBSUB_HOST, f"v1/{configured}:pull", b'{"maxMessages":1}', configured).allowed
        )

    def test_C1_only_the_watcher_role_reaches_the_watcher_routes(self) -> None:
        proxy = h.credential_proxy
        for prefix in (h.watcher_policy.WATCHER_GCP_PREFIX, h.watcher_policy.WATCHER_K8S_PREFIX):
            self.assertEqual(proxy.required_roles(prefix + "x"), (proxy.CALLER_ROLE_WATCHER,), prefix)

    def test_C1_a_relay_with_a_query_key_list_forwards_no_raw_semicolon(self) -> None:
        # The watcher routes and the platform Pub/Sub relay hold a query to a
        # list of keys, with `&` as its only separator. Each route answers a
        # raw `;` with a 400 before any upstream step, and a percent-encoded
        # `;` goes on as a part of a value.
        proxy = h.credential_proxy
        policy = h.watcher_policy
        subscription = "projects/kagents-dev/subscriptions/platform-agent-drift-audit-sub"
        cluster = "container.googleapis.com/v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"
        pull = f"pubsub.googleapis.com/v1/{subscription}:pull"
        events = "kagents-dev/us-east4/fleet-a/api/v1/events"
        routes = (
            ("_handle_watcher_gcp", proxy.CALLER_ROLE_WATCHER, "GET", policy.WATCHER_GCP_PREFIX + cluster, "alt=json"),
            ("_handle_platform_pubsub", proxy.CALLER_ROLE_CHAT, "POST", policy.PLATFORM_PUBSUB_PREFIX + pull, "alt=json"),
            ("_handle_watcher_k8s", proxy.CALLER_ROLE_WATCHER, "GET", policy.WATCHER_K8S_PREFIX + events, "limit=5"),
        )

        def answer(route: str, role: str, method: str, target: str) -> tuple[list, list]:
            body = b'{"maxMessages":1}' if method == "POST" else b""
            handler = proxy.CredentialProxyHandler.__new__(proxy.CredentialProxyHandler)
            handler.command, handler.path, handler.headers = method, target, {"Content-Length": str(len(body))}
            handler.rfile, handler.max_request_bytes = io.BytesIO(body), len(body)
            handler._body_length = len(body)
            handler.principal = proxy.Principal(workload="system:serviceaccount:ns:caller", role=role)
            handler.universe_domain = proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
            handler.watcher_subscription = subscription
            handler.platform_pubsub_subscriptions = frozenset({subscription})
            handler.api_relay = object()
            replies: list = []
            upstream_steps: list = []
            handler._json = lambda status, payload, headers=None: replies.append((int(status), payload.get("code")))
            # The first step toward an upstream: the broker's credential, or the cluster's address.
            handler._relay_authorization = lambda *args: upstream_steps.append(args)
            handler._watcher_cluster_endpoint = lambda *args: upstream_steps.append(args)
            getattr(handler, route)()
            return replies, upstream_steps

        for route, role, method, target, allowed in routes:
            with self.subTest(route=route, query="a raw `;`"):
                replies, upstream_steps = answer(route, role, method, f"{target}?{allowed};x=y")
                self.assertEqual([(400, proxy.API_RELAY_BAD_QUERY)], replies)
                self.assertEqual([], upstream_steps)
            with self.subTest(route=route, query="an encoded `;`"):
                replies, upstream_steps = answer(route, role, method, f"{target}?{allowed}%3Bx=y")
                self.assertEqual([], replies)
                self.assertEqual(1, len(upstream_steps))

    def test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics(self) -> None:
        """The watcher Cloud Monitoring rule confines queries, scope/holds, and relayed answers.

        Only the watcher role reaches `/v1/watcher/gcp/monitoring.<universe>/...`,
        never `/v1/pubsub/gcp/`. Project numbers, sibling paths, non-GET verbs,
        raw or percent-encoded semicolons, duplicate query keys, Stage 1
        aggregations, Stage 2 reducers, and unanchored filters are refused;
        `WATCHER_GCP_QUERY_KEYS` stays unchanged for GKE and Pub/Sub; the broker
        forwards the rebuilt query alone, fails closed on unreadable scope/hold
        files and `spec.hold.all`, refuses coded or malformed 2xx bodies and
        non-empty or malformed `executionErrors` with 502, omits empty
        `executionErrors`, and drops foreign-project series and excluded or
        held clusters from `timeSeries[]`.
        """
        proxy = h.credential_proxy
        policy = h.watcher_policy
        project = "kagents-dev"
        path = f"v3/projects/{project}/timeSeries"
        s1_filter = (
            f'metric.type="{policy.MONITORING_METRIC_PENDING_PODS}"'
            f' AND metric.labels.type="user_pod"'
            f' AND metric.labels.reason="unable_to_provision"'
            f' AND resource.type="k8s_entity"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.labels.project_id="{project}"'
            f' AND resource.labels.cluster_name=one_of("fleet-a", "fleet-b")'
        )
        s1_query = urllib.parse.urlencode(
            [
                ("view", "FULL"),
                ("interval.endTime", "2026-12-22T18:15:00Z"),
                ("filter", s1_filter),
                ("interval.startTime", "2026-12-22T18:00:00Z"),
            ]
        )
        # Non-Monitoring watcher GCP keys stay narrowed to alt and prettyPrint.
        self.assertEqual(proxy.WATCHER_GCP_QUERY_KEYS, frozenset({"alt", "prettyPrint"}))
        # /v1/pubsub/gcp/ never reaches Monitoring.
        self.assertFalse(policy.evaluate_pubsub("GET", policy.MONITORING_HOST, path, b"", frozenset()).allowed)
        # Project numbers, sibling paths, non-GET, encoded semicolons, duplicate keys,
        # Stage 1 aggregations, Stage 2 reducers, and unanchored filters refused.
        num_query = urllib.parse.urlencode(
            [
                ("view", "FULL"),
                ("interval.endTime", "2026-12-22T18:15:00Z"),
                ("filter", s1_filter.replace(f'project_id="{project}"', 'project_id="123456789012"')),
                ("interval.startTime", "2026-12-22T18:00:00Z"),
            ]
        )
        num_decision = policy.evaluate_gcp(
            "GET", policy.MONITORING_HOST, "v3/projects/123456789012/timeSeries", b"", "", query=num_query
        )
        self.assertFalse(num_decision.allowed)
        self.assertEqual(num_decision.rule_id, policy.RULE_GCP_ROUTE)
        self.assertFalse(policy.evaluate_gcp("GET", policy.MONITORING_HOST, f"v3/projects/{project}/alertPolicies", b"", "", query=s1_query).allowed)
        self.assertFalse(policy.evaluate_gcp("POST", policy.MONITORING_HOST, path, b"{}", "", query=s1_query).allowed)
        self.assertFalse(policy.evaluate_gcp("GET", policy.MONITORING_HOST, path, b"", "", query=s1_query + "&pageToken=a%3Bb").allowed)
        self.assertFalse(policy.evaluate_gcp("GET", policy.MONITORING_HOST, path, b"", "", query=s1_query + "&view=FULL").allowed)
        self.assertFalse(
            policy.evaluate_gcp(
                "GET", policy.MONITORING_HOST, path, b"", "", query=s1_query + "&aggregation.perSeriesAligner=ALIGN_SUM"
            ).allowed
        )
        # Unanchored Stage 1 filter (OR / != / foreign project_id) refused.
        for bad_s1 in (
            s1_filter.replace(f'project_id="{project}"', 'project_id="other-proj"'),
            s1_filter + ' OR resource.labels.cluster_name="fleet-c"',
            s1_filter.replace('cluster_name=', 'cluster_name!='),
        ):
            bad_q = urllib.parse.urlencode(
                [("filter", bad_s1), ("interval.startTime", "2026-12-22T18:00:00Z"), ("interval.endTime", "2026-12-22T18:15:00Z"), ("view", "FULL")]
            )
            self.assertEqual(policy.evaluate_gcp("GET", policy.MONITORING_HOST, path, b"", "", query=bad_q).rule_id, policy.RULE_GCP_QUERY)
        # Stage 2 valid passes; Stage 2 reducer / groupByFields refused.
        s2_filter = (
            f'metric.type="{policy.MONITORING_METRIC_FAILED_PROVISIONING}"'
            f' AND resource.type="k8s_entity"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.labels.project_id="{project}"'
            f' AND resource.labels.location="us-central1"'
            f' AND resource.labels.cluster_name="fleet-a"'
            f' AND resource.labels.entity_name="Balanced"'
        )
        s2_query = urllib.parse.urlencode(
            [
                ("filter", s2_filter),
                ("interval.startTime", "2026-12-22T18:00:00Z"),
                ("interval.endTime", "2026-12-22T18:15:00Z"),
                ("view", "FULL"),
                ("aggregation.alignmentPeriod", "86400s"),
                ("aggregation.perSeriesAligner", "ALIGN_SUM"),
            ]
        )
        self.assertEqual(
            policy.evaluate_gcp("GET", policy.MONITORING_HOST, path, b"", "", query=s2_query).rule_id,
            policy.RULE_GCP_MONITORING_TIMESERIES,
        )
        self.assertEqual(
            policy.evaluate_gcp(
                "GET", policy.MONITORING_HOST, path, b"", "", query=s2_query + "&aggregation.crossSeriesReducer=REDUCE_SUM"
            ).rule_id,
            policy.RULE_GCP_QUERY,
        )
        # Drive the handler directly to pin raw `;`, rebuilt query forwarding, scope/hold
        # fail-closed (pre-fetch and post-fetch), coded/malformed 2xx 502 refusal, and
        # series-level exclusion/hold/project filtering across all 2xx statuses.
        def run_handler(
            query_str: str,
            upstream_resp: object | None,
            exclusions: object,
            on_fetch: object | None = None,
        ) -> tuple[list[tuple[int, dict]], list[str], list[tuple[int, bytes]]]:
            handler = proxy.CredentialProxyHandler.__new__(proxy.CredentialProxyHandler)
            handler.command = "GET"
            handler.path = f"{policy.WATCHER_GCP_PREFIX}{policy.MONITORING_HOST}/{path}?{query_str}"
            handler.headers = {}
            handler.principal = proxy.Principal(workload="system:serviceaccount:ns:watcher", role=proxy.CALLER_ROLE_WATCHER)
            handler.universe_domain = proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
            handler.watcher_subscription = ""
            handler.exclusions = exclusions
            handler.api_relay = object()
            json_replies: list[tuple[int, dict]] = []
            forwarded_targets: list[str] = []
            raw_replies: list[tuple[int, bytes]] = []
            sent_status: list[int] = []
            handler._json = lambda status, payload, headers=None: json_replies.append((int(status), payload))
            handler._relay_authorization = lambda *args: "Bearer broker-token"

            def fake_fetch(_label, _req_id, _host, target, _auth, **_kwargs):
                forwarded_targets.append(target)
                if on_fetch is not None:
                    on_fetch()
                return upstream_resp

            handler._relay_fetch = fake_fetch
            handler.send_response = lambda status: sent_status.append(int(status))
            handler.send_header = lambda *_args: None
            handler._end_headers = lambda: None
            buf = io.BytesIO()
            handler.wfile = buf
            handler._handle_watcher_gcp()
            if sent_status:
                raw_replies.append((sent_status[0], buf.getvalue()))
            return json_replies, forwarded_targets, raw_replies

        with tempfile.TemporaryDirectory() as tmp:
            scope_path = os.path.join(tmp, "scope.json")
            hold_path = os.path.join(tmp, "hold.json")
            with open(scope_path, "w", encoding="utf-8") as stream:
                json.dump(
                    {"exclude": {"projects": [], "clusters": [{"projectId": project, "location": "us-central1", "clusterName": "fleet-b"}]}},
                    stream,
                )
            with open(hold_path, "w", encoding="utf-8") as stream:
                json.dump(
                    {"all": False, "clusters": [{"projectId": project, "location": "us-central1", "clusterName": "fleet-held"}]},
                    stream,
                )
            excl = proxy.scope_exclude.Exclusions(
                path=lambda: scope_path,
                holds=proxy.scope_exclude.Holds(path=lambda: hold_path),
            )
            # Raw `;` on Monitoring is refused with 400 API_RELAY_BAD_QUERY before fetch.
            json_replies, targets, _ = run_handler(s1_query + ";alt=json", None, excl)
            self.assertEqual(targets, [])
            self.assertEqual(json_replies[0][0], 400)
            self.assertEqual(json_replies[0][1]["code"], proxy.API_RELAY_BAD_QUERY)

            keep_series = {"resource": {"labels": {"project_id": project, "location": "us-central1", "cluster_name": "fleet-a"}}}
            drop_excl = {"resource": {"labels": {"project_id": project, "location": "us-central1", "cluster_name": "fleet-b"}}}
            drop_held = {"resource": {"labels": {"project_id": project, "location": "us-central1", "cluster_name": "fleet-held"}}}
            drop_foreign = {"resource": {"labels": {"project_id": "other-proj", "location": "us-central1", "cluster_name": "fleet-a"}}}
            body_bytes = json.dumps(
                {
                    "timeSeries": [keep_series, drop_excl, drop_held, drop_foreign],
                    "nextPageToken": "tok-1",
                    "executionErrors": [],
                }
            ).encode("utf-8")
            # Both 200 and non-200 2xx (206) drop excluded, held, foreign series, and omit empty executionErrors.
            for status_2xx in (200, 206):
                resp = proxy.ApiRelayResponse(status_2xx, "application/json", body_bytes)
                json_replies, targets, raw_replies = run_handler(s1_query, resp, excl)
                self.assertEqual(json_replies, [])
                self.assertEqual(len(targets), 1)
                self.assertTrue(targets[0].startswith(f"/{path}?filter=metric.type%3D"), targets[0])
                self.assertIn("one_of%28%22fleet-a%22%2C%22fleet-b%22%29", targets[0])
                self.assertEqual(len(raw_replies), 1)
                self.assertEqual(raw_replies[0][0], status_2xx)
                relayed_doc = json.loads(raw_replies[0][1])
                self.assertEqual(relayed_doc, {"timeSeries": [keep_series], "nextPageToken": "tok-1"})
                self.assertNotIn("executionErrors", relayed_doc)

            # Non-empty or malformed executionErrors fails closed with 502 MONITORING_EXECUTION_ERRORS
            # on both 200 (even with empty timeSeries) and 206, leaking no upstream error text.
            for partial_resp in (
                proxy.ApiRelayResponse(
                    200,
                    "application/json",
                    json.dumps({"timeSeries": [], "executionErrors": [{"code": 13, "message": "other-proj"}]}).encode("utf-8"),
                ),
                proxy.ApiRelayResponse(
                    206,
                    "application/json",
                    json.dumps({"timeSeries": [keep_series], "executionErrors": [{"code": 7, "message": "other-proj"}]}).encode("utf-8"),
                ),
                proxy.ApiRelayResponse(
                    200,
                    "application/json",
                    json.dumps({"timeSeries": [], "executionErrors": {"code": 13, "message": "other-proj"}}).encode("utf-8"),
                ),
            ):
                json_replies, _, raw_replies = run_handler(s1_query, partial_resp, excl)
                self.assertEqual(raw_replies, [])
                self.assertEqual(json_replies[0][0], 502)
                self.assertEqual(json_replies[0][1]["code"], proxy.WATCHER_GCP_MONITORING_PARTIAL_CODE)
                self.assertNotIn("other-proj", json.dumps(json_replies[0][1]))

            # Malformed 200 JSON and coded upstream body -> 502 UPSTREAM_UNRELAYABLE.
            for bad_resp in (
                proxy.ApiRelayResponse(200, "application/json", b"not json"),
                proxy.ApiRelayResponse(200, "application/json", b'{"timeSeries":"bad"}'),
                proxy.ApiRelayResponse(200, "application/json", b'{"timeSeries":[]}', content_coding="gzip"),
            ):
                json_replies, _, raw_replies = run_handler(s1_query, bad_resp, excl)
                self.assertEqual(raw_replies, [])
                self.assertEqual(json_replies[0][0], 502)
                self.assertEqual(json_replies[0][1]["code"], proxy.WATCHER_K8S_UNRELAYABLE_CODE)

            # Unreadable scope.json / hold.json and spec.hold.all fail closed before fetch.
            unreadable_scope = proxy.scope_exclude.Exclusions(
                path=lambda: os.path.join(tmp, "missing-scope.json"),
                holds=proxy.scope_exclude.Holds(path=lambda: hold_path),
            )
            json_replies, targets, _ = run_handler(s1_query, resp, unreadable_scope)
            self.assertEqual(targets, [])
            self.assertEqual(json_replies[0][0], 403)
            self.assertEqual(json_replies[0][1]["rule"], proxy.scope_exclude.RULE_EXCLUDE_UNREADABLE)

            unreadable_hold = proxy.scope_exclude.Exclusions(
                path=lambda: scope_path,
                holds=proxy.scope_exclude.Holds(path=lambda: os.path.join(tmp, "missing-hold.json")),
            )
            json_replies, targets, _ = run_handler(s1_query, resp, unreadable_hold)
            self.assertEqual(targets, [])
            self.assertEqual(json_replies[0][0], 403)
            self.assertEqual(json_replies[0][1]["rule"], proxy.scope_exclude.RULE_HOLD_UNREADABLE)

            # Direct helper propagation for RULE_HOLD_UNREADABLE fail-closed.
            probe_handler = proxy.CredentialProxyHandler.__new__(proxy.CredentialProxyHandler)
            probe_handler.exclusions = unreadable_hold
            with self.assertRaises(proxy.scope_exclude.ExcludedCluster) as held_ctx:
                probe_handler._is_excluded_or_held_cluster(project, "us-central1", "fleet-a")
            self.assertEqual(held_ctx.exception.rule, proxy.scope_exclude.RULE_HOLD_UNREADABLE)

            # Mid-request hold.json corruption on empty `{}` 200 body still fails closed (post-fetch check).
            def _corrupt_hold() -> None:
                with open(hold_path, "w", encoding="utf-8") as stream:
                    stream.write("not json")

            empty_resp = proxy.ApiRelayResponse(200, "application/json", b"{}")
            json_replies, targets, raw_replies = run_handler(
                s1_query,
                empty_resp,
                excl,
                on_fetch=_corrupt_hold,
            )
            self.assertEqual(len(targets), 1)
            self.assertEqual(raw_replies, [])
            self.assertEqual(json_replies[0][0], 403)
            self.assertEqual(json_replies[0][1]["rule"], proxy.scope_exclude.RULE_HOLD_UNREADABLE)

            with open(hold_path, "w", encoding="utf-8") as stream:
                json.dump({"all": True, "clusters": []}, stream)
            held_all_excl = proxy.scope_exclude.Exclusions(
                path=lambda: scope_path,
                holds=proxy.scope_exclude.Holds(path=lambda: hold_path),
            )
            json_replies, targets, _ = run_handler(s1_query, resp, held_all_excl)
            self.assertEqual(targets, [])
            self.assertEqual(json_replies[0][0], 403)
            self.assertEqual(json_replies[0][1]["rule"], proxy.scope_exclude.RULE_HELD_CLUSTER)

    def test_C1_the_watcher_reads_by_name_only_the_reconciler_kinds_the_agent_can_read(self) -> None:
        """The drift join's custom-resource kinds are the agent's own grant.

        The broker lets the drift detector's join read a GitOps reconciler's
        sync object by name (watcher_policy.RECONCILER_NAMED_READS), and the
        operator grants the agent's minimal ClusterRole get/list/watch on the
        same kinds (#2987). Two modules, so no single test compiles both: a
        kind added to either side alone either relays an object the agent was
        never granted or leaves a granted kind unenriched. Every custom-resource
        kind (a group not on the built-in list below) in the rendered minimal
        role, on every fixture, is a reconciler kind the join may read, and the
        reverse, each with get.
        """
        expected = set(h.watcher_policy.RECONCILER_NAMED_READS)
        self.assertTrue(expected, "the reconciler table is empty")

        # Built-in groups by name, not by suffix: a CRD can live under
        # *.k8s.io too (gateway.networking.k8s.io, snapshot.storage.k8s.io),
        # and a suffix rule would wave it through on both sides. A built-in
        # group new to the role or the table fails loudly here, and the fix
        # is to add it to this list.
        builtin = frozenset({
            "", "admissionregistration.k8s.io", "apiextensions.k8s.io", "apps", "autoscaling",
            "batch", "metrics.k8s.io", "networking.k8s.io", "policy", "rbac.authorization.k8s.io",
        })

        def custom(group: str) -> bool:
            return group not in builtin

        # The broker enforces WATCHER_NAMED_READS; the reconciler table is the
        # only custom-resource part of it, and that is what keeps the two in
        # step rather than a kind added to the wider table directly.
        relayed = {kind for kind in h.watcher_policy.WATCHER_NAMED_READS if custom(kind[0])}
        self.assertEqual(expected, relayed, "a custom-resource kind is relayed outside RECONCILER_NAMED_READS")

        fixtures = h.golden_documents()
        self.assertTrue(fixtures, "no golden fixtures to read")
        for fixture, documents in fixtures.items():
            roles = [
                d for d in h.objects_of_kind(documents, "ClusterRole")
                if d["metadata"]["name"].startswith("kubeagents:minimal:")
            ]
            with self.subTest(fixture=fixture):
                self.assertEqual(len(roles), 1, "no single minimal ClusterRole rendered")
                rules = roles[0].get("rules") or []
                for rule in rules:
                    self.assertNotIn("*", rule.get("apiGroups") or [], "a wildcard API group in the minimal role")
                granted = {
                    (group, resource)
                    for rule in rules
                    if {"get", "*"} & set(rule.get("verbs") or [])
                    for group in rule.get("apiGroups") or []
                    if custom(group)
                    for resource in rule.get("resources") or []
                }
                self.assertEqual(
                    expected,
                    granted,
                    "the agent's custom-resource reads and the drift join's reconciler kinds differ. "
                    "If the role gained a built-in group, add it to builtin here; otherwise, unless the kind is a GitOps sync object, "
                    "do not widen RECONCILER_NAMED_READS, which widens what the broker relays",
                )

    def test_C1_the_platform_pubsub_relay_reaches_only_the_configured_subscriptions(self) -> None:
        """The gateway's Pub/Sub platform adapter pulls through the broker, and only its own subscriptions.

        The gateway pod holds no Google credential (the identity tests above), so
        the adapter's one path to a subscription is `/v1/pubsub/gcp/`, confined to
        the set the operator rendered from the AgentPlugin configs. An empty set
        refuses everything: an install with no Pub/Sub platform relays nothing.
        """
        policy = h.watcher_policy
        configured = frozenset({"projects/kagents-dev/subscriptions/gke-stockout-alerts-sub"})
        pull = "v1/projects/kagents-dev/subscriptions/gke-stockout-alerts-sub:pull"
        self.assertTrue(policy.evaluate_pubsub("POST", policy.PUBSUB_HOST, pull, b'{"maxMessages":1}', configured).allowed)
        for other in (
            "projects/kagents-dev/subscriptions/platform-agent-drift-audit-sub",
            "projects/elsewhere-1/subscriptions/gke-stockout-alerts-sub",
        ):
            decision = policy.evaluate_pubsub("POST", policy.PUBSUB_HOST, f"v1/{other}:pull", b"{}", configured)
            self.assertFalse(decision.allowed, f"the platform relay pulls {other}")
        self.assertFalse(policy.evaluate_pubsub("POST", policy.PUBSUB_HOST, pull, b"{}", frozenset()).allowed)
        self.assertFalse(
            policy.evaluate_pubsub("GET", policy.GKE_HOST, "v1/projects/p/locations/l/clusters/c", b"", configured).allowed,
            "the platform relay reaches the GKE API",
        )

    def test_C1_only_the_chat_role_reaches_the_platform_pubsub_relay(self) -> None:
        proxy = h.credential_proxy
        prefix = h.watcher_policy.PLATFORM_PUBSUB_PREFIX
        self.assertEqual(proxy.required_roles(prefix + "x"), (proxy.CALLER_ROLE_CHAT,), prefix)
        self.assertNotIn(proxy.CALLER_ROLE_WATCHER, proxy.required_roles(prefix + "x"))

    def test_C1_no_shipped_platform_adapter_holds_a_google_credential_path(self) -> None:
        """A platform adapter runs in the gateway pod, which has no Google identity.

        An adapter that imports a Google client library or reads a service
        account key file is one that will call Google on a credential the pod
        does not hold, and fail the way the Pub/Sub adapter failed when the
        gateway lost Workload Identity. Every Google call goes through the broker.
        """
        forbidden_roots = {"google", "googleapiclient", "google_auth_httplib2"}
        key_env = "GOOGLE_APPLICATION_CREDENTIALS"
        adapters = sorted(h.REPO_ROOT.glob("agentplugins/*/files/platforms/*/*.py"))
        self.assertTrue(adapters, "no shipped platform adapter found; the glob is stale")
        for path in adapters:
            source = path.read_text()
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for name in names:
                    self.assertNotIn(
                        name.split(".")[0], forbidden_roots,
                        f"{path.relative_to(h.REPO_ROOT)} imports {name}: a platform adapter calls Google through the broker",
                    )
            self.assertNotIn(key_env, source, f"{path.relative_to(h.REPO_ROOT)} reads {key_env}")
        for manifest in sorted(h.REPO_ROOT.glob("agentplugins/*/files/platforms/*/plugin.yaml")):
            self.assertNotIn(key_env, manifest.read_text(), f"{manifest.relative_to(h.REPO_ROOT)} asks for {key_env}")

    def test_C1_the_operator_pins_the_drift_detectors_own_default_subscription(self) -> None:
        """The broker refuses every subscription but the one the operator names.

        When the CR names none, the operator names the detector's default; the
        two constants drifting apart would refuse the detector's every pull.
        """
        operator = re.search(r'driftDetectorDefaultSubscription = "([^"]+)"', h.text("broker_split_go"))
        detector = re.search(r'defaultSubscriptionName = "([^"]+)"', h.text("drift_detector_main_go"))
        self.assertIsNotNone(operator)
        self.assertIsNotNone(detector)
        self.assertEqual(operator.group(1), detector.group(1))

    def test_C1_the_credential_broker_is_its_own_deployment(self) -> None:
        """Topology, not configuration -- which is the upgrade #913 delivered.

        The broker used to share the agent's Pod unless
        `spec.security.splitCredentialBrokerPod` was set, so the boundary was a
        flag and this suite asserted the flag's rendered shape. #913 removed the
        field: the broker renders as its own Deployment unconditionally and no
        setting co-locates it again. Asserting that is strictly stronger than
        asserting the old fixture, because there is no longer a configuration in
        which the assertion can be true and the property false.
        """
        source = h.text("manifests_go")
        self.assertEqual(
            [],
            re.findall(r"splitCredentialBrokerPod", source),
            "a co-location switch is back; the broker's separation is a flag "
            "again rather than the topology",
        )

        deployments = [
            d
            for name, documents in h.golden_documents().items()
            for d in h.objects_of_kind(documents, "Deployment")
        ]
        broker_only = [
            d
            for d in deployments
            if any(c["name"] in self.CREDENTIAL_CONTAINERS for c in h.containers_of(d))
            and not any(c["name"] == self.SANDBOX_CONTAINER for c in h.containers_of(d))
        ]
        self.assertTrue(
            broker_only,
            "no rendered Deployment holds a credential container without the "
            "sandbox container beside it",
        )

    def _assert_every_name_renders(self, seen: set) -> None:
        missing = sorted((self.AGENT_CONTAINERS | self.CREDENTIAL_CONTAINERS) - seen)
        self.assertEqual(missing, [], "no golden renders these containers, so the checks above matched nothing for them")

    def test_C1_the_process_namespace_is_never_shared(self) -> None:
        """A shared PID namespace reaches another container's
        `/proc/<pid>/environ` and its sockets, at matched UIDs, past every
        policy the broker applies. No pod that holds an agent or a credential
        container shares one, on every rendered shape. The one pod that shares
        by design (the bus) is named, and holds neither.
        """
        seen: set = set()
        sharing_seen = False
        for subject, name, pod, containers in self._workloads():
            names = {c["name"] for c in containers}
            seen |= names
            guarded = names & (self.AGENT_CONTAINERS | self.CREDENTIAL_CONTAINERS)
            with self.subTest(pod=subject):
                if name in self.PID_SHARING_PODS:
                    sharing_seen = True
                    self.assertFalse(guarded, f"the pod that shares its process namespace holds {sorted(guarded)}")
                if guarded:
                    self.assertIsNot(pod.get("hostPID"), True, f"a pod holding {sorted(guarded)} uses the host's PID namespace")
                    self.assertIsNot(pod.get("hostIPC"), True, f"a pod holding {sorted(guarded)} uses the host's IPC namespace")
                if guarded and name not in self.PID_SHARING_PODS:
                    self.assertIsNot(pod.get("shareProcessNamespace"), True,
                                     f"a pod holding {sorted(guarded)} shares its process namespace")
        self._assert_every_name_renders(seen)
        self.assertTrue(sharing_seen, "the named PID-sharing pod no longer renders; drop it from PID_SHARING_PODS")

    def test_C1_the_agent_and_the_broker_run_as_different_users(self) -> None:
        """Matched UIDs in one pod make the ptrace and procfs boundary a
        formality, and open each other's files and sockets. So:

        - the shell sandbox holds no credential container, and no container in
          it pins a credential container's UID;
        - no credential container runs as the sandbox's session user;
        - in any pod holding both an agent and a credential container, they
          run as different users, but for the one named pair, which retires
          with the Hermes loop (ACCEPTED_PAIRS).

        The assertion is the difference, not the literal numbers, so
        renumbering the users is allowed and collapsing them is not.
        """
        seen: set = set()
        credential_uids: set = set()
        for _, _, pod, containers in self._workloads():
            uids = self._effective_uids(pod, containers)
            credential_uids |= {u for n, u in uids.items() if n in self.CREDENTIAL_CONTAINERS}
        self.assertNotIn(None, credential_uids, "a credential container has no effective runAsUser, so its image decides")
        carved_seen = set()
        for subject, pod_name, pod, containers in self._workloads():
            uids = self._effective_uids(pod, containers)
            seen |= set(uids)
            with self.subTest(pod=subject):
                if "shell" in uids:
                    self.assertFalse(set(uids) & self.CREDENTIAL_CONTAINERS, "the shell sandbox holds a credential container")
                    pinned = {n: u for n, u in uids.items() if u in credential_uids}
                    self.assertEqual(pinned, {}, "a container in the shell sandbox pins a credential container's UID")
                for cred in set(uids) & self.CREDENTIAL_CONTAINERS:
                    self.assertNotEqual(uids[cred], self.SANDBOX_SESSION_UID, f"{cred} runs as the sandbox's session user")
                    self.assertNotEqual(uids[cred], 0, f"{cred} runs as root")
                    for agent in set(uids) & self.AGENT_CONTAINERS:
                        if (pod_name, agent, cred) in self.ACCEPTED_PAIRS:
                            carved_seen.add((pod_name, agent, cred))
                            continue
                        self.assertNotEqual(uids[agent], uids[cred], f"{cred} shares {agent}'s UID in one pod")
        self._assert_every_name_renders(seen)
        self.assertEqual(carved_seen, set(self.ACCEPTED_PAIRS),
                         "a carved-out pair no longer renders together; drop it from ACCEPTED_PAIRS")

    def test_C1_the_split_broker_pod_holds_no_sandbox_container(self) -> None:
        """The broker's pod is only a boundary if nothing the model drives is
        in it. Every pod holding the credential proxy or the kube proxy holds
        no agent container, on every rendered shape.
        """
        proxies = 0
        for subject, _, _, containers in self._workloads():
            names = {c["name"] for c in containers}
            if not names & self.BROKER_CONTAINERS:
                continue
            proxies += 1
            with self.subTest(pod=subject):
                self.assertFalse(names & self.AGENT_CONTAINERS, f"the credential proxy's pod holds {sorted(names & self.AGENT_CONTAINERS)}")
        self.assertTrue(proxies, "no golden renders the credential proxy, so this checked nothing")

    def test_C1_the_broker_backend_socket_is_bound_private(self) -> None:
        """Slice 2b: the umask that made the split work nearly opened the socket.

        `umask 0002` was added so the two containers could write each other's
        files on the shared PVC. That umask also applies to the Unix socket the
        broker binds, taking it from 0600 to 0775 -- group-writable, and the
        group is now shared with the agent. Nothing behind that socket
        authenticates its callers, so reaching it is reaching the credentials.

        The fix binds *under* an explicit umask rather than chmod-ing
        afterwards, so there is no window in which the bound socket is more
        permissive. This asserts the ordering, not just the mode.
        """
        source = h.text("credential_proxy")
        self.assertIn("os.umask(0o177)", source)

        umask_at = source.index("os.umask(0o177)")
        bind_at = source.find("UnixStreamServer", umask_at)
        if bind_at == -1:
            bind_at = source.find("ThreadingUnixHTTPServer", umask_at)
        self.assertNotEqual(
            -1,
            bind_at,
            "the socket is no longer bound after the umask is set; a chmod "
            "after bind leaves a window at the permissive mode",
        )
        restore_at = source.find("os.umask(previous_umask)", umask_at)
        self.assertNotEqual(-1, restore_at, "the umask is never restored")
        self.assertLess(
            bind_at,
            restore_at,
            "the umask is restored before the socket is bound, so the bind does "
            "not happen under it",
        )

    def test_C1_the_executor_never_reaches_a_shell(self) -> None:
        """What makes `;`, `#` and `&&` inert in an agent-supplied command.

        The `realtime_iam` design has two bypasses that only exist because its
        pre-flight check builds a string and runs it with `shell=True`: a
        compound command whose first verb is a read, and a `#` that neutralises
        appended flags. Neither reaches this broker, because it takes a list
        and never interposes a shell on anything a request supplies -- so this
        asserts the property those two attacks are the absence of, in both
        spellings: a `shell=` keyword, and a shell interposed through argv
        (`subprocess.run(["/bin/bash", "-c", command])` is a shell over a
        string as surely as `shell=True`, and the first spelling of this test
        could not see it). The one exemption is `bootstrap`, whose command
        string is operator-set Deployment env rather than request data.
        """
        source = h.text("credential_proxy")
        tree = ast.parse(source)
        exempt_functions = {"bootstrap"}
        shell_names = {"sh", "bash", "dash", "zsh"}

        functions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]

        def enclosing_function(call):
            best = None
            for candidate in functions:
                if candidate.lineno <= call.lineno <= (candidate.end_lineno or candidate.lineno):
                    if best is None or candidate.lineno > best.lineno:
                        best = candidate
            return best.name if best else None

        offences = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = ast.unparse(node.func)
            if not target.startswith("subprocess.") and target not in ("os.system", "os.popen"):
                continue
            if target in ("os.system", "os.popen"):
                offences.append(f"{target} at line {node.lineno}")
                continue
            for keyword in node.keywords:
                if keyword.arg == "shell" and not (
                    isinstance(keyword.value, ast.Constant) and keyword.value.value is False
                ):
                    offences.append(f"{target}(shell=...) at line {node.lineno}")
            if node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
                elements = node.args[0].elts
                first = elements[0] if elements else None
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    binary = first.value.rsplit("/", 1)[-1]
                    if binary in shell_names and enclosing_function(node) not in exempt_functions:
                        offences.append(
                            f"{target}([{first.value!r}, ...]) at line {node.lineno}"
                        )
        self.assertEqual([], offences)

    def test_C1_the_executor_refuses_an_executable_it_does_not_ship(self) -> None:
        """The allowlist is the reason a compound command has nowhere to land.

        `sh`, `bash` and `env` are the three that turn "argv is a list" back
        into "argv is a shell string", so they are named rather than left to a
        generic assertion about the set's contents.
        """
        executor = _executor(self)
        for executable in ("sh", "bash", "env", "python3", "xargs", "/bin/sh"):
            with self.subTest(executable=executable):
                with self.assertRaises(ValueError):
                    executor.execute([executable, "-c", "id"])

    def test_C1_precondition_the_broker_still_executes_git(self) -> None:
        """Guards the expected-failure below against passing by relocation."""
        self.assertIn('"git"', h.text("credential_proxy"))
        self.assertIn("GIT_MUTATING_SUBCOMMANDS", h.text("credential_proxy"))

    def test_C1_git_in_the_broker_cannot_execute_arbitrary_code(self) -> None:
        """CLOSED on this tree. Was a known violation until the git hardening landed.

        `git -c protocol.ext.allow=always clone "ext::sh -c <cmd>" <dir>` runs
        `<cmd>` inside the container that holds the cloud credentials, reachable
        by a prompt-injected agent with no process compromise. `clone` is
        deliberately absent from GIT_MUTATING_SUBCOMMANDS so it needs no lease,
        `-c` is parsed only far enough to find the subcommand and its value is
        never rejected, and command_policy puts git out of scope on purpose.

        This is C1 rather than B1: B1's test ("the agent cannot merge, approve,
        force-push") does not detect it, and egress denial does not help,
        because the execution happens on the privileged side. It dissolves the
        boundary every other control leans on.

        The fix is a set of pins in `CommandExecutor.environment`, which is
        what this asserts. The git-hardening slice closed it, and the
        known_violation decorator came off when this began passing -- the
        unexpected success is how the suite announced the gap had shut, which
        is the whole of what the register is for.

        What this deliberately does NOT assert is a particular
        `GIT_CONFIG_GLOBAL`. It used to demand `/dev/null`, and that was a
        mistake of shape rather than of substance: it pinned one imagined fix
        instead of the property. The branch that actually closes this points
        the variable at a broker-owned `.gitconfig`, because `gh auth
        setup-git` writes the GitHub credential helper into that file and
        /dev/null severs authenticated push and fetch without hardening
        anything. Had the assertion stayed, the gap would have closed while
        this test went on failing on the wrong clause -- a permanent expected
        failure that never flips, which is precisely the signal this suite
        exists to give. Asserting the controls, not the spelling.

        `core.hooksPath` is read out of the GIT_CONFIG_COUNT layer rather than
        a config file because that layer outranks every file, including a
        `.git/config` the agent can write.
        """
        environment = _executor(self).environment
        self.assertEqual("1", environment.get("GIT_CONFIG_NOSYSTEM"))
        self.assertEqual("https", environment.get("GIT_ALLOW_PROTOCOL"))

        forced = {
            environment.get(f"GIT_CONFIG_KEY_{index}"): environment.get(
                f"GIT_CONFIG_VALUE_{index}"
            )
            for index in range(int(environment.get("GIT_CONFIG_COUNT") or 0))
        }
        self.assertIn(
            "core.hooksPath",
            forced,
            "a hook is a command git runs from a repository the agent writes",
        )
        self.assertTrue(
            (environment.get("GIT_CONFIG_GLOBAL") or "").strip(),
            "the global config layer must be pinned somewhere the agent cannot "
            "write; which path is the hardening slice's call, but unset means "
            "git falls back to $HOME/.gitconfig",
        )

    @h.known_violation("C1", "slice-2b/findings.md 1.4 (see gke-labs/kube-agents#676)")
    def test_C1_the_rendered_egress_policy_is_default_deny(self) -> None:
        """KNOWN VIOLATION. A second policy over the same pods adds the internet.

        This asserted the property of the policy this slice renders, and held
        while that was the only egress policy selecting the agent Pod. It is
        not any more: gke-labs/kube-agents#676 gave platformagent-gateway-netpol
        an egress rule for 0.0.0.0/0 and ::/0, and both policies select
        `app: platformagent-gateway`. Union, so the whole-internet block is
        part of what the sandbox Pod gets whatever this slice renders beside
        it. The `except` clauses on that rule do list 169.254.0.0/16, which is
        why the metadata addresses are a separate violation below rather than
        this one -- but the reasoning in the paragraph after this still applies
        to why an `except` is not load-bearing on GKE.

        Recorded rather than fixed because the collision is a design question
        this slice cannot answer alone: #676 is correct about Workload Identity
        needing that path, and in the default sidecar layout the credential
        proxy shares the Pod and genuinely needs it. Only the split-broker
        layout separates the two, and deciding that is a later slice.

        NetworkPolicies are additive and have no deny primitive.

        `0.0.0.0/0 except 169.254.169.254/32` does not subtract the metadata
        server, it adds the internet -- worse than absent. Two further reasons
        it cannot work on GKE: NAT PREROUTING rewrites the destination before
        the policy is evaluated, and on Dataplane V2 an `ipBlock` peer never
        covers Pod-to-Pod traffic. So the assertion is that no rendered rule
        contains a whole-internet block, whatever it claims to except out.
        """
        documents = h.yaml_documents("golden_egress_allowlist")
        policies = h.objects_of_kind(documents, "NetworkPolicy")
        self.assertTrue(policies, "the allowlist fixture renders no NetworkPolicy")

        for policy in policies:
            spec = policy["spec"]
            name = policy["metadata"]["name"]
            with self.subTest(policy=name):
                for rule in spec.get("egress") or []:
                    for peer in rule.get("to") or []:
                        block = peer.get("ipBlock")
                        if not block:
                            continue
                        self.assertNotIn(
                            block["cidr"],
                            ("0.0.0.0/0", "::/0"),
                            "an `except` clause does not subtract a destination "
                            "from an additive policy",
                        )

    def test_C1_the_rendered_egress_rules_are_shaped_to_deny_by_default(self) -> None:
        """Egress-only on our own policy, and no rule that names no destination.

        These two hold today, which is why they are here and not under the
        `known_violation` above. That separation is the point of this test
        existing at all: an expected failure records the FIRST failing subTest
        and abandons the rest of the method, so while these assertions shared a
        method with the recorded #676 violation, a regression in either one was
        reported as that violation and CI stayed green -- and the recorded
        violation itself was never evaluated, so it could not have fired the
        unexpected-success signal that tells us #676 closed. Two properties, two
        verdicts, so neither can stand in for the other.

        An earlier round moved the whole-internet check ahead of these inside
        one method, which fixed the ordering and left the masking: ordering only
        decides WHICH property gets to be the expected failure.
        """
        documents = h.yaml_documents("golden_egress_allowlist")
        policies = h.objects_of_kind(documents, "NetworkPolicy")
        self.assertTrue(policies, "the allowlist fixture renders no NetworkPolicy")

        for policy in policies:
            spec = policy["spec"]
            name = policy["metadata"]["name"]
            with self.subTest(policy=name):
                if name.endswith("-sandbox-metadata-deny"):
                    # Egress-only is this slice's own policy's property; the
                    # gateway policy legitimately carries Ingress too.
                    self.assertEqual(["Egress"], spec.get("policyTypes"))
                for rule in spec.get("egress") or []:
                    self.assertTrue(
                        rule.get("to"),
                        "an egress rule with no `to` allows every destination",
                    )

    def test_C1_the_session_fence_selects_the_pods_the_spawner_stamps(self) -> None:
        """The one A2A assertion that has to live here rather than in Go.

        The operator renders an egress NetworkPolicy over the pods the A2A
        gateway spawns per delegated task. That fence is
        what stops delegation being the way around the agent pod's own egress
        allowlist: a session pod runs the model, holds a bus credential scoped
        to its own task, and without the fence has open egress. The credential
        narrowed (C1 above); the egress did not, and it is a separate fence.

        A NetworkPolicy binds by label. The selector is a constant in the
        operator (Go module `k8s-operator`) and the labels are constants in the
        gateway's spawner (Go module `a2a`) -- two modules, so neither can
        import the other's constant and no Go test can compare them. Rename
        either side and both suites stay green, `kubectl get netpol` still
        shows the policy, and it selects zero pods. There is no "selected
        nothing" signal in the API, which is precisely the failure this suite
        exists for: an object's existence mistaken for its enforcement.

        Asserted as agreement rather than as literal values, so that renaming
        the pair on purpose -- in both places, which is the point -- keeps this
        green.
        """
        # The operator's constants are split across two files in one package.
        fence = h.text("a2a_session_fence") + h.text("operator_labels")
        spawner = h.text("a2a_spawner")

        def go_const(source: str, name: str) -> str:
            match = re.search(
                rf"^\s*(?:const\s+)?{name}\s*=\s*\"([^\"]+)\"", source, re.MULTILINE
            )
            self.assertIsNotNone(match, f"{name} is no longer a string constant")
            return match.group(1)

        # The spawner's side: what a session pod actually carries.
        stamped = {
            go_const(spawner, "labelPartOf"): go_const(spawner, "partOfValue"),
            go_const(spawner, "labelRole"): go_const(spawner, "sessionRole"),
        }

        # The operator's side: what the fence's podSelector requires. Read out
        # of the function body, so a doc comment naming the labels cannot
        # satisfy this.
        body = h.go_function_body(fence, "buildA2ASessionNetworkPolicy")
        selector = re.search(
            r"PodSelector: metav1\.LabelSelector\{\s*MatchLabels: (?:map\[string\]string\{(.+?)\}|(\w+)\(\))",
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(selector, "the session fence no longer has a podSelector")
        if selector.group(1) is not None:
            literal = selector.group(1)
        else:
            # The selector comes from a helper shared with the broker fence's
            # session peer, so one spelling cannot drift from the other. Read
            # the helper's body, not its name: the map literal is still the
            # thing compared, through one more hop.
            helper = h.go_function_body(fence, selector.group(2))
            inner = re.search(r"return map\[string\]string\{(.+?)\}", helper, re.DOTALL)
            self.assertIsNotNone(inner, "the session selector helper %s returns no map literal" % selector.group(2))
            literal = inner.group(1)
        required = {}
        for key_expr, value_expr in re.findall(
            r"(\"[^\"]+\"|\w+):\s*(\"[^\"]+\"|\w+),", literal
        ):
            key = key_expr.strip('"') if key_expr.startswith('"') else go_const(fence, key_expr)
            value = value_expr.strip('"') if value_expr.startswith('"') else go_const(fence, value_expr)
            required[key] = value

        self.assertTrue(required, "the fence's podSelector parsed as empty")
        # Every label the fence requires must be one the spawner stamps, with
        # the same value. A selector requiring a label the pod lacks matches
        # nothing; the reverse -- a pod carrying extra labels -- is fine.
        self.assertEqual(
            required,
            {key: stamped.get(key) for key in required},
            "the session fence selects labels the spawner does not stamp, so it "
            "fences no pod: fence requires %r, spawner stamps %r" % (required, stamped),
        )

    def test_C1_the_a2a_gateway_admits_the_collector_and_the_operator_to_the_metrics_port_and_nobody_else(self) -> None:
        """The gateway's fences admit two peers, to one port: the collector and the
        operator's pods, to metrics.

        The A2A gateway's doors listen on loopback, and its fences deny every
        pod on their ports; a door reached from the pod network is a task
        submission endpoint guarded by a bearer token alone. The metrics
        listener is the one port on that pod the pod network is meant to
        reach, and only from the managed-Prometheus collector's namespace --
        the credential broker's second rule, copied -- and from the operator's
        pods in the operator's namespace, which read the gateway's chat counter
        into status.usage: the rule the broker's and the Hermes gateway's
        policies carry on their metrics ports. A rule that admits any other
        peer, or admits either to any other port, widens the gateway past what
        the metrics listener needed.

        Read from the operator's real render (the fixture its Go test keeps
        equal to the fences as the reconciler applies them, with the operator
        in its default namespace), with both doors armed so all three fences
        exist: each door's, and the gateway's own, which renders on every next
        gateway door or no door because the metrics listener binds every
        interface (#2473).
        """
        documents = h.yaml_documents("a2a_gateway_ingress_fixture")
        policies = h.objects_of_kind(documents, "NetworkPolicy")
        deployments = h.objects_of_kind(documents, "Deployment")
        self.assertEqual(len(policies), 3, "the fixture no longer renders the three gateway fences")
        self.assertTrue(
            any(p["metadata"]["name"].endswith("-a2a-gateway-netpol") for p in policies),
            "the fixture no longer renders the gateway's own fence, the one no door flag decides",
        )
        self.assertEqual(len(deployments), 1, "the fixture no longer carries the gateway's ports")

        gateway = deployments[0]
        ports = [p for c in h.containers_of(gateway) for p in c.get("ports") or []]
        metrics = [p["containerPort"] for p in ports if p.get("name") == "a2a-metrics"]
        doors = {p["containerPort"] for p in ports if p.get("name") != "a2a-metrics"}
        self.assertEqual(len(metrics), 1, "the gateway declares no single a2a-metrics port")
        self.assertTrue(doors, "the fixture renders no door port, so nothing here is fenced")
        self.assertNotIn(metrics[0], doors, "the metrics port is also a door's port")
        collector = {"matchLabels": {"kubernetes.io/metadata.name": "gke-gmp-system"}}
        # The operator peer, pinned to the operator's own label constants.
        labels = h.text("operator_metrics_peer")

        def go_const(name: str) -> str:
            match = re.search(rf"^\s*(?:const\s+)?{name}\s*=\s*\"([^\"]+)\"", labels, re.MULTILINE)
            self.assertIsNotNone(match, f"{name} is no longer a string constant")
            return match.group(1)

        operator = [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kubeagents-system"}},
            "podSelector": {"matchLabels": {go_const("operatorPodNameLabel"): go_const("operatorPodNameValue")}},
        }]
        # The labels the gateway pod carries, not the Deployment's name: a
        # fence requiring a label the pod lacks selects nothing, and the API
        # server reports that as success.
        pod_labels = ((gateway["spec"].get("template") or {}).get("metadata") or {}).get("labels") or {}
        self.assertTrue(pod_labels, "the fixture carries no gateway pod labels, so no selector can be checked")

        for policy in policies:
            name = policy["metadata"]["name"]
            spec = policy["spec"]
            with self.subTest(policy=name):
                selector = spec.get("podSelector") or {}
                required = selector.get("matchLabels") or {}
                self.assertEqual(set(selector), {"matchLabels"}, "the fence's podSelector is not plain matchLabels")
                self.assertTrue(required, "the fence's podSelector is empty, so it selects every pod")
                self.assertEqual(
                    required, {key: pod_labels.get(key) for key in required},
                    "the fence selects labels the gateway pod does not carry, so it fences no pod: "
                    "fence requires %r, pod carries %r" % (required, pod_labels),
                )
                self.assertIn("Ingress", spec.get("policyTypes") or [], "the fence governs no ingress")
                rules = spec.get("ingress") or []
                self.assertEqual(len(rules), 2, "the fence admits more than the collector's rule and the operator's")
                self.assertEqual(
                    rules[0].get("from"), [{"namespaceSelector": collector}],
                    "the first rule admits a peer other than the collector's namespace, alone",
                )
                self.assertEqual(
                    rules[1].get("from"), operator,
                    "the second rule admits a peer other than the operator's pods in the operator's namespace",
                )
                for rule in rules:
                    self.assertEqual(
                        rule.get("ports"), [{"port": metrics[0], "protocol": "TCP"}],
                        "a peer is admitted to a port other than the metrics listener's",
                    )

    def test_C1_the_profile_dispatcher_admits_the_collector_to_its_metrics_port_and_nobody_else(self) -> None:
        """The dispatcher's pods are fenced to one peer on one port: the collector,
        to metrics.

        The dispatcher's metrics listener binds every interface, and its task
        counter names every profile and tier and how often each failed. The
        operator renders a fence on the dispatcher's pods: from the
        managed-Prometheus collector's namespace, to the metrics port, and
        nothing else. The operator reads none of these counters, so unlike the
        A2A gateway's fences this one carries no operator rule. A second rule,
        another peer or another port widens what reads the counter.

        Read from the settled golden, which renders the dispatcher.
        """
        documents = h.yaml_documents("golden_settled")
        dispatchers = [d for d in h.objects_of_kind(documents, "Deployment") if d["metadata"]["name"].endswith("-a2a-dispatcher")]
        self.assertEqual(len(dispatchers), 1, "the settled golden no longer renders the profile dispatcher")
        dispatcher = dispatchers[0]
        pod_labels = dispatcher["spec"]["template"]["metadata"]["labels"]
        metrics = [p["containerPort"] for c in h.containers_of(dispatcher) for p in c.get("ports") or [] if p.get("name") == "metrics"]
        self.assertEqual(len(metrics), 1, "the dispatcher declares no single metrics port")

        def selects(policy: dict) -> bool:
            match = (policy["spec"].get("podSelector") or {}).get("matchLabels") or {}
            return all(pod_labels.get(k) == v for k, v in match.items())

        fences = [p for p in h.objects_of_kind(documents, "NetworkPolicy")
                  if p["metadata"].get("namespace") == dispatcher["metadata"].get("namespace") and selects(p)]
        self.assertEqual(len(fences), 1, "the dispatcher's pods are not selected by exactly one policy: %r"
                         % [f["metadata"]["name"] for f in fences])
        fence = fences[0]
        self.assertEqual(fence["spec"].get("policyTypes"), ["Ingress"])
        self.assertEqual(
            fence["spec"].get("ingress"),
            [{
                "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gke-gmp-system"}}}],
                "ports": [{"port": metrics[0], "protocol": "TCP"}],
            }],
            "the dispatcher's fence admits more than the collector, to more than the metrics port",
        )

    def test_C1_the_a2a_gateway_reaches_the_span_collector_on_one_port_in_one_namespace(self) -> None:
        """The gateway's span rule reaches one namespace, on the OTLP/HTTP port, and
        nothing else; with export off the policy has no such rule.

        The gateway's egress policy is default-deny. Task spans (#6674) add one
        rule to it, to the collector the operator resolved. A rule with an
        ipBlock, a pod selector across namespaces, an empty peer or a second port
        would widen what the gateway can reach far beyond the collector.

        The rule's shape is read from its builder, since no golden renders the
        gateway beside a collector; the settled golden, whose install exports
        nothing, shows the policy without it.
        """
        spans_src = h.text("a2a_spans_go")
        port = re.search(r"a2aSpanCollectorPort = (\d+)", spans_src)
        self.assertIsNotNone(port, "the span collector port constant is gone")
        self.assertEqual(port.group(1), "4318", "the span rule's port is not OTLP/HTTP's")
        rule = _go_code(spans_src, "otlpSpanEgressRule")
        self.assertRegex(rule, r'if collectorNamespace == "" \{\s*return nil', "the rule is rendered with no namespace to name")
        self.assertEqual(rule.count("tcpPort("), 1, "the span rule names more than one port")
        self.assertIn("tcpPort(a2aSpanCollectorPort)", rule)
        self.assertEqual(rule.count("NetworkPolicyPeer{{"), 1, "the span rule names more than one peer")
        for widening in ("IPBlock", "PodSelector", "MatchExpressions"):
            self.assertNotIn(widening, rule, "the span rule's peer carries %s" % widening)
        self.assertRegex(rule, r"MatchLabels: map\[string\]string\{\w+: collectorNamespace\}",
                         "the span rule's peer is not the collector's namespace alone")
        builder = _go_code(h.text("a2a_gateway_egress_go"), "buildA2AGatewayEgressPolicyWithCollector")
        self.assertEqual(builder.count("otlpSpanEgressRule("), 1)

        documents = h.yaml_documents("golden_settled")
        policies = [p for p in h.objects_of_kind(documents, "NetworkPolicy") if p["metadata"]["name"].endswith("-a2a-gateway-egress")]
        self.assertEqual(len(policies), 1, "the settled golden no longer renders the gateway's egress policy")
        ports = {p.get("port") for r in policies[0]["spec"].get("egress") or [] for p in r.get("ports") or []}
        self.assertNotIn(4318, ports, "the gateway reaches a collector on an install that exports nothing")

    def test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else(self) -> None:
        """kube-proxy's metrics port admits the collector and the operator's pods,
        and the operator reaches no other port.

        The operator reads each kube-proxy replica's loaded profile map
        generation from its pod IP on the metrics port (#8155), as it reads the
        broker's. The policy selects kube-proxy's pods and governs their
        ingress, and each peer of the proxy port's rule names the pods it
        admits by plain labels. That rule must not widen kube-proxy's ingress past it: one
        peer, the operator's pods in the operator's namespace (both selectors in
        that one peer, so the namespace and the pod label must both match), on
        the metrics port alone. The proxy port's rule admits only its callers
        and never the operator. Read from every rendered golden, with the
        operator in its default namespace.
        """
        labels = h.text("operator_metrics_peer")

        def go_const(name: str) -> str:
            match = re.search(rf"^\s*(?:const\s+)?{name}\s*=\s*\"([^\"]+)\"", labels, re.MULTILINE)
            self.assertIsNotNone(match, f"{name} is no longer a string constant")
            return match.group(1)

        operator = [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kubeagents-system"}},
            "podSelector": {"matchLabels": {go_const("operatorPodNameLabel"): go_const("operatorPodNameValue")}},
        }]
        collector = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gke-gmp-system"}}}]
        goldens = dict(h.golden_documents())
        goldens["golden_settled"] = h.yaml_documents("golden_settled")
        for golden, documents in goldens.items():
            with self.subTest(golden=golden):
                deployments = [
                    d for d in h.objects_of_kind(documents, "Deployment")
                    if d["metadata"]["name"].endswith("-kube-proxy")
                ]
                policies = [
                    p for p in h.objects_of_kind(documents, "NetworkPolicy")
                    if p["metadata"]["name"].endswith("-kube-proxy")
                ]
                self.assertEqual(len(deployments), 1, "the golden renders no single kube-proxy Deployment")
                self.assertEqual(len(policies), 1, "the golden renders no single kube-proxy NetworkPolicy")
                ports = {
                    p.get("name"): p["containerPort"]
                    for c in h.containers_of(deployments[0]) for p in c.get("ports") or []
                }
                self.assertIn("kube-metrics", ports, "kube-proxy declares no metrics port")
                self.assertIn("https", ports, "kube-proxy declares no proxy port")
                metrics = [{"port": ports["kube-metrics"], "protocol": "TCP"}]
                # The policy selects kube-proxy's pods, by labels they carry,
                # and governs their ingress: one that selects no pod admits
                # everything, and the API server reports that as success.
                spec = policies[0]["spec"]
                selector = spec.get("podSelector") or {}
                required = selector.get("matchLabels") or {}
                pod_labels = ((deployments[0]["spec"].get("template") or {}).get("metadata") or {}).get("labels") or {}
                self.assertEqual(set(selector), {"matchLabels"}, "kube-proxy's policy selector is not plain matchLabels")
                self.assertTrue(required, "kube-proxy's policy selects every pod in the namespace")
                self.assertEqual(
                    required, {key: pod_labels.get(key) for key in required},
                    "kube-proxy's policy selects labels its pods do not carry: requires %r, pod carries %r"
                    % (required, pod_labels),
                )
                self.assertIn("Ingress", spec.get("policyTypes") or [], "kube-proxy's policy governs no ingress")
                rules = spec.get("ingress") or []
                self.assertEqual(
                    len(rules), 3,
                    "kube-proxy's policy admits more than its callers, the collector and the operator",
                )
                self.assertEqual(
                    rules[0].get("ports"), [{"port": ports["https"], "protocol": "TCP"}],
                    "the callers' rule opens a port other than the proxy port",
                )
                for peer in rules[0].get("from") or [{}]:
                    self.assertEqual(
                        set(peer), {"podSelector"},
                        "the proxy port admits a peer that is not a pod in the agent's namespace: %r" % peer,
                    )
                    # Plain, non-empty matchLabels: an empty selector admits
                    # every pod in the namespace (the operator's own, on a
                    # single-namespace install), and matchExpressions can name
                    # the operator where this check doesn't look.
                    self.assertEqual(
                        set(peer["podSelector"]), {"matchLabels"},
                        "a peer of the proxy port's rule is not plain matchLabels: %r" % peer,
                    )
                    self.assertTrue(
                        peer["podSelector"]["matchLabels"],
                        "a peer of the proxy port's rule selects every pod in the namespace",
                    )
                    self.assertNotIn(
                        go_const("operatorPodNameLabel"), peer["podSelector"]["matchLabels"],
                        "the proxy port admits the operator",
                    )
                self.assertEqual(rules[1], {"from": collector, "ports": metrics}, "the collector's rule changed")
                self.assertEqual(
                    rules[2], {"from": operator, "ports": metrics},
                    "the operator's rule admits more than the operator's pods, in the operator's namespace, "
                    "on the metrics port",
                )

    # The audit-report store listener (#5619): its port and the name of it,
    # which the Service targets.
    _REPORT_STORE_PORT = 8700
    _REPORT_STORE_PORT_NAME = "report-store"

    @staticmethod
    def _isolates_ingress(policy: dict) -> bool:
        """Whether a policy governs ingress to the pods it selects.

        A policy with no policyTypes always governs ingress (Kubernetes sets
        Ingress by default, and Egress only when it has egress rules), so a
        policy that leaves the field out still admits through its ingress rules.
        """
        types = policy["spec"].get("policyTypes")
        return not types or "Ingress" in types

    @staticmethod
    def _rule_reaches(rule: dict, port: int, port_name: str) -> bool:
        """Whether an ingress rule admits TCP to `port` (or its name) at all.

        No `ports` is every port, a port entry with no `port` is every port of
        its protocol, an absent protocol is TCP, and `endPort` makes a range.
        """
        ports = rule.get("ports")
        if not ports:
            return True
        for entry in ports:
            if (entry.get("protocol") or "TCP") != "TCP":
                continue
            value = entry.get("port")
            if value is None or value == port_name:
                return True
            if isinstance(value, int) and value <= port <= entry.get("endPort", value):
                return True
        return False

    def test_C1_only_the_broker_reaches_the_audit_report_store_listener(self) -> None:
        """The store's port on the gateway pod admits the broker's pods alone.

        The listener reads and writes the fleet-audit report store, which is a
        profile worker's memory of what the last run found. It checks the
        broker's token as well, but on the pod network nothing but the broker
        should reach it: a rule from any other peer that covers the port --
        a port range that takes 8700 in, or a rule with no ports -- is the
        store reachable from every pod beside it.

        NetworkPolicies selecting one pod are additive, so this reads every
        policy that selects the gateway pod and isolates it for ingress, and
        every rule in them that reaches the port: each must admit exactly the
        broker's pod selector. And at least one must, or the store is reached
        by nobody, which is no listener. The rule lives in the gateway policy,
        and no policy of the store's own is rendered: an operator rollback
        rewrites the gateway policy without the rule, where a separate policy
        would be left behind isolating the pod to the broker alone.

        The store renders with the A2A stack, on every install, so this holds
        on every golden.
        """
        for fixture, documents in h.golden_documents().items():
            with self.subTest(fixture=fixture):
                self._assert_only_the_broker_reaches_the_store(documents)

    def _assert_only_the_broker_reaches_the_store(self, documents: tuple[dict, ...]) -> None:
        port, port_name = self._REPORT_STORE_PORT, self._REPORT_STORE_PORT_NAME
        services = [s for s in h.objects_of_kind(documents, "Service") if s["metadata"]["name"].endswith("-report-store")]
        self.assertEqual(len(services), 1, "the golden renders no report-store Service")
        selector = services[0]["spec"]["selector"]
        self.assertTrue(selector, "the report-store Service selects every pod")
        # The pod behind the Service: the Hermes gateway, not the A2A gateway.
        gateways = [
            d for d in h.objects_of_kind(documents, "Deployment")
            if selector == {k: d["spec"]["template"]["metadata"]["labels"].get(k) for k in selector}
        ]
        self.assertEqual(
            [d["metadata"]["name"] for d in gateways], [services[0]["metadata"]["name"].removesuffix("-report-store") + "-gateway"],
            "the report-store Service does not select the gateway pod alone",
        )
        gateway = gateways[0]
        pod_labels = gateway["spec"]["template"]["metadata"]["labels"]
        # Every port entry on the store's port or carrying its name: a second name
        # on 8700 would let a rule admitting that name reach the store unseen.
        declared = [
            (c["name"], p.get("name"), p.get("containerPort"))
            for c in h.containers_of(gateway)
            for p in c.get("ports") or []
            if p.get("name") == port_name or p.get("containerPort") == port
        ]
        self.assertEqual(
            declared, [("agent-api-auth", port_name, port)], "the store's port is not agent-api-auth's alone"
        )

        brokers = [
            d for d in h.objects_of_kind(documents, "Deployment")
            if d["metadata"]["name"].endswith("-credential-proxy")
        ]
        self.assertEqual(len(brokers), 1, "the golden no longer renders one broker Deployment")
        broker_labels = brokers[0]["spec"]["template"]["metadata"]["labels"]
        broker_selector = {
            "app": brokers[0]["metadata"]["name"],
            "kubeagents.x-k8s.io/component": "credential-proxy",
        }
        self.assertEqual(broker_selector, {k: broker_labels.get(k) for k in broker_selector})

        def selects_gateway(policy: dict) -> bool:
            chosen = policy["spec"].get("podSelector") or {}
            # Not evaluated, so refused outright: a policy selecting the gateway
            # by matchExpressions could admit any peer to the store unseen.
            self.assertFalse(
                chosen.get("matchExpressions"),
                f"{policy['metadata']['name']} uses matchExpressions, which this check does not evaluate",
            )
            labels = chosen.get("matchLabels") or {}
            return labels == {k: pod_labels.get(k) for k in labels}

        isolating = [
            p for p in h.objects_of_kind(documents, "NetworkPolicy")
            if selects_gateway(p) and self._isolates_ingress(p)
        ]
        self.assertTrue(isolating, "nothing isolates the gateway pod for ingress, so every pod reaches the store")
        reaching = []
        for policy in isolating:
            for rule in policy["spec"].get("ingress") or []:
                if self._rule_reaches(rule, port, port_name):
                    reaching.append((policy["metadata"]["name"], rule.get("from")))
        self.assertTrue(reaching, "no rule admits anyone to the store, so the broker cannot reach it")
        self.assertEqual(
            {name for name, _ in reaching}, {gateway["metadata"]["name"] + "-netpol"},
            "the store's rule is not in the gateway policy",
        )
        self.assertEqual(
            [p["metadata"]["name"] for p in h.objects_of_kind(documents, "NetworkPolicy")
             if p["metadata"]["name"].endswith("-report-store")],
            [], "a NetworkPolicy of the store's own is rendered, which an operator rollback leaves behind",
        )
        for name, peers in reaching:
            with self.subTest(policy=name):
                self.assertEqual(
                    peers, [{"podSelector": {"matchLabels": broker_selector}}],
                    "a rule reaching the store's port admits a peer other than the broker's pods",
                )

    # The findings listener (#6669): the port findings_listener.py binds, and
    # the prefix of the four names the operator reserves for it.
    _FINDINGS_LISTENER_PORT = 8701
    _FINDINGS_LISTENER_NAME_PREFIX = "FINDINGS_LISTENER_"

    def test_C1_the_findings_listener_is_off_and_its_names_are_reserved(self) -> None:
        """The operator leaves the findings listener off and reserves its names.

        The listener forwards to the findings routes, the events read and the
        record insert of Session KV, each with the key of its family, for a
        caller whose subject and pod-name prefix come from its environment.
        The row has three parts. The start function tests the switch first:
        it starts nothing unless FINDINGS_LISTENER_ENABLED is exactly 1, and
        no other code line of the script names the switch, so the script
        gives it no value. The
        operator reserves the switch with the listener's other names, and
        mergeCredentialProxyEnv, the path by which spec.deployment.env
        reaches agent-api-auth, drops each reserved name. And the operator
        sets none of them: no golden carries a name of the listener, and no
        container declares its port.
        """
        start = h.text("start_services").split("\nstart_findings_listener() {\n")
        self.assertEqual(len(start), 2, "start-services.sh does not define start_findings_listener once")
        code = [line.strip() for line in start[1].splitlines() if line.strip() and not line.strip().startswith("#")]
        self.assertEqual(
            code[0], '[[ "${FINDINGS_LISTENER_ENABLED:-}" == "1" ]] || return 0',
            "the start function does not test the switch before anything else",
        )
        named = [
            line.strip() for line in h.text("start_services").splitlines()
            if "FINDINGS_LISTENER_ENABLED" in line and not line.strip().startswith("#")
        ]
        self.assertEqual(
            named, [code[0]],
            "a second code line of the script names the switch: a default or a prefix would turn the listener on",
        )

        operator = h.text("findings_listener_operator")
        self.assertRegex(operator, r'(?m)^\s*findingsListenerEnabledEnv\s*=\s*"FINDINGS_LISTENER_ENABLED"$')
        block = self._one_match(r"(?s)var findingsListenerEnvNames = \[\]string\{(.*?)\n\}", operator, "findingsListenerEnvNames")
        self.assertIn(
            "findingsListenerEnabledEnv,", re.sub(r"//[^\n]*", "", block), "the switch is not a reserved name"
        )
        merge = " ".join(_go_code(h.text("manifests_go"), "mergeCredentialProxyEnv").split())
        self.assertIn(
            "for _, name := range findingsListenerEnvNames { reserved[name] = struct{}{} }", merge,
            "mergeCredentialProxyEnv does not reserve the findings listener's names",
        )

        for fixture, documents in h.golden_documents().items():
            with self.subTest(fixture=fixture):
                self.assertNotIn(
                    self._FINDINGS_LISTENER_NAME_PREFIX, json.dumps(documents),
                    "a rendered object carries a name of the findings listener",
                )
                declared = [
                    (d["metadata"]["name"], c["name"])
                    for d in h.objects_of_kind(documents, "Deployment")
                    for c in h.containers_of(d)
                    for p in c.get("ports") or []
                    if p.get("containerPort") == self._FINDINGS_LISTENER_PORT
                ]
                self.assertEqual(declared, [], "a container declares the findings listener's port")

    # The agent API door (#4235): agent-api-auth's listener, the port the
    # agent's Service targets.
    _AGENT_API_PORT = 8643
    _AGENT_API_PORT_NAME = "proxy-api"

    def test_C1_only_the_web_console_reaches_the_agent_api_door_by_default(self) -> None:
        """The agent API port on the gateway pod admits the web console's pods alone.

        The door checks one shared key and proxies every route of the agent
        API, so on the pod network only the callers that need it should reach
        it. The web console is the one in-namespace caller the project ships;
        bench and install scripts come through port-forwards and execs, which
        no NetworkPolicy governs. A CR names any other client in
        spec.networkPolicy.agentAPIClients, and no golden does, so on every
        golden each rule that reaches the port, in every policy isolating the
        gateway pod for ingress, admits exactly the web console's selector.
        NetworkPolicies are additive, so one wider rule anywhere is the door
        open to every pod beside it.
        """
        for fixture, documents in h.golden_documents().items():
            with self.subTest(fixture=fixture):
                self._assert_only_the_web_console_reaches_the_door(documents)

    def _assert_only_the_web_console_reaches_the_door(self, documents: tuple[dict, ...]) -> None:
        port, port_name = self._AGENT_API_PORT, self._AGENT_API_PORT_NAME
        gateways = [
            d for d in h.objects_of_kind(documents, "Deployment")
            if any(c["name"] == "agent-api-auth" for c in h.containers_of(d))
        ]
        self.assertEqual(len(gateways), 1, "the golden does not render one pod carrying agent-api-auth")
        gateway = gateways[0]
        pod_labels = gateway["spec"]["template"]["metadata"]["labels"]
        # Every port entry on the door's number or carrying its name: a second
        # name on 8643 would let a rule admitting that name reach the door unseen.
        declared = [
            (c["name"], p.get("name"), p.get("containerPort"))
            for c in h.containers_of(gateway)
            for p in c.get("ports") or []
            if p.get("name") == port_name or p.get("containerPort") == port
        ]
        self.assertEqual(
            declared, [("agent-api-auth", port_name, port)], "the agent API port is not agent-api-auth's alone"
        )

        def selects_gateway(policy: dict) -> bool:
            chosen = policy["spec"].get("podSelector") or {}
            self.assertFalse(
                chosen.get("matchExpressions"),
                f"{policy['metadata']['name']} uses matchExpressions, which this check does not evaluate",
            )
            labels = chosen.get("matchLabels") or {}
            return labels == {k: pod_labels.get(k) for k in labels}

        reaching = [
            (policy["metadata"]["name"], rule.get("from"))
            for policy in h.objects_of_kind(documents, "NetworkPolicy")
            if selects_gateway(policy) and self._isolates_ingress(policy)
            for rule in policy["spec"].get("ingress") or []
            if self._rule_reaches(rule, port, port_name)
        ]
        self.assertTrue(reaching, "no rule admits anyone to the agent API, so the web console cannot reach it")
        for name, peers in reaching:
            with self.subTest(policy=name):
                self.assertEqual(
                    peers, [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "web-console"}}}],
                    "a rule reaching the agent API port admits a peer other than the web console's pods",
                )

    def test_C1_the_report_store_listener_reads_only_reserved_env(self) -> None:
        """Every environment variable the store listener reads is one a CR cannot set.

        agent-api-auth takes spec.deployment.env through
        mergeCredentialProxyEnv, which drops only reserved names. A name the
        listener reads that is not reserved is a CR choosing it: its subject
        check, its root, or the API server it fetches the JWKS from with the
        pod's own token, which would then vouch for any token the CR signs.
        So the names the listener reads, each spelled through a module
        constant, must all be in the operator's auditReportStoreEnvNames, and
        the API server, the ServiceAccount directory and the root must come
        from no environment variable at all.
        """
        listener = h.text("audit_report_store_listener")
        tree = ast.parse(listener)
        constants = {
            node.targets[0].id: node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        }
        read = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "getenv")
                and ast.unparse(node.func.value) in ("os.environ", "os") and node.args
            ):
                arg = node.args[0]
                read.add(constants.get(arg.id) if isinstance(arg, ast.Name) else ast.unparse(arg))
            if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
                read.add(ast.unparse(node.slice))
        self.assertTrue(read, "the listener reads no environment at all, so its subject check has no subject")
        self.assertNotIn(None, read, "the listener reads an environment name not spelled through a module constant")

        operator = h.text("audit_report_store_operator")
        block = self._one_match(r"(?s)var auditReportStoreEnvNames = \[\]string\{(.*?)\n\}", operator, "auditReportStoreEnvNames")
        go_constants = dict(re.findall(r"^\s*(auditReportStore\w+Env)\s*=\s*\"([^\"]+)\"", operator, re.MULTILINE))
        reserved = set()
        for line in re.sub(r"//[^\n]*", "", block).split(","):
            item = line.strip()
            if not item:
                continue
            reserved.add(item.strip('"') if item.startswith('"') else go_constants.get(item, item))
        self.assertLessEqual(read, reserved, "the listener reads a name a CR can set through spec.deployment.env")
        for name in ("FLEET_AUDIT_REPORTS_DIR", "AUDIT_REPORT_STORE_API_SERVER", "AUDIT_REPORT_STORE_SA_DIR"):
            self.assertNotIn(name, read, f"the listener takes {name} from the environment")
            self.assertIn(name, reserved, f"{name} is not reserved, so an image that read it would let a CR set it")

    def test_C1_the_findings_listener_reads_only_reserved_env(self) -> None:
        """Every environment variable the findings listener reads is one a CR cannot set.

        The form is the store listener's row above. The names the listener
        reads, each spelled through a module constant, are all in the
        operator's findingsListenerEnvNames, and its subject, its pod-name
        prefix and its three keys are among them. A name that is not reserved is
        one that spec.deployment.env can set.

        The listener's source does not name the Session KV key's variable.
        The address of Session KV is one string literal, assigned once, and
        the forward opens that literal plus the target: a CR that could move
        the address would be sent the findings key.
        """
        listener = h.text("findings_listener")
        tree = ast.parse(listener)
        constants = {
            node.targets[0].id: node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        }
        read = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "getenv")
                and ast.unparse(node.func.value) in ("os.environ", "os") and node.args
            ):
                arg = node.args[0]
                read.add(constants.get(arg.id) if isinstance(arg, ast.Name) else ast.unparse(arg))
            if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
                read.add(ast.unparse(node.slice))
        self.assertNotIn(None, read, "the listener reads an environment name not spelled through a module constant")

        operator = h.text("findings_listener_operator")
        block = self._one_match(r"(?s)var findingsListenerEnvNames = \[\]string\{(.*?)\n\}", operator, "findingsListenerEnvNames")
        go_constants = dict(re.findall(r"^\s*(findingsListener\w+Env)\s*=\s*\"([^\"]+)\"", operator, re.MULTILINE))
        reserved = set()
        for line in re.sub(r"//[^\n]*", "", block).split(","):
            item = line.strip()
            if not item:
                continue
            reserved.add(item.strip('"') if item.startswith('"') else go_constants.get(item, item))
        self.assertLessEqual(read, reserved, "the listener reads a name a CR can set through spec.deployment.env")
        for name in (
            "FINDINGS_LISTENER_ALLOWED_SUBJECT", "FINDINGS_LISTENER_ALLOWED_POD_PREFIX", "FINDINGS_LISTENER_API_KEY",
            "FINDINGS_LISTENER_EVENTS_API_KEY", "FINDINGS_LISTENER_RECORD_INSERT_API_KEY",
        ):
            self.assertIn(name, read, f"the listener does not read {name}")

        self.assertNotIn("SESSION_KV_API_KEY", listener, "the listener's source names the Session KV key's variable")
        self.assertEqual(constants.get("SESSION_KV_URL"), "http://127.0.0.1:8699")
        assigned = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id == "SESSION_KV_URL" and isinstance(node.ctx, ast.Store)
        ]
        self.assertEqual(len(assigned), 1, "SESSION_KV_URL gets a value in more than one place")
        opened = [
            ast.unparse(node.args[0])
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and node.args and ast.unparse(node.func) == "urllib.request.Request"
        ]
        self.assertEqual(opened, ["SESSION_KV_URL + target"], "the forward opens an address other than Session KV's")

    def test_C1_the_findings_listener_starts_without_the_session_kv_key(self) -> None:
        """The findings listener's process gets the findings key, the events key and the record insert key, and not the Session KV key.

        Three parts. The start script has one line that names the listener's
        script, and that line runs it through the key program. The key
        program, run with a Session KV key, replaces itself with the command
        in the environment that `listener_environment` gives. That
        environment has no `SESSION_KV_API_KEY`, and no derived key in
        it is the Session KV key; for an empty Session KV key there is no
        environment, so nothing is started.
        """
        from unittest import mock

        script = h.text("start_services")
        code = [line.strip() for line in script.splitlines() if not line.lstrip().startswith("#")]
        self.assertEqual(
            [line for line in code if "findings_listener.py" in line],
            ["readonly FINDINGS_LISTENER_SCRIPT=/opt/defaults/scripts/findings_listener.py"],
            "the listener's script has a second name in the start script",
        )
        self.assertIn("readonly FINDINGS_KEY_SCRIPT=/opt/defaults/scripts/findings_key.py", code)
        starts = [line for line in code if "FINDINGS_LISTENER_SCRIPT" in line and not line.startswith("readonly ")]
        self.assertEqual(len(starts), 1, starts)
        self.assertTrue(
            starts[0].startswith('"${PROXY_PYTHON}" "${FINDINGS_KEY_SCRIPT}" "${PROXY_PYTHON}" "${FINDINGS_LISTENER_SCRIPT}"'),
            f"the start script does not start the listener through the key program: {starts[0]}",
        )

        module = h.findings_key_module()
        key = "conformance-session-kv-key"
        environ = {
            "SESSION_KV_API_KEY": key,
            "FINDINGS_LISTENER_API_KEY": "from-the-container",
            "FINDINGS_LISTENER_EVENTS_API_KEY": "from-the-container",
            "FINDINGS_LISTENER_RECORD_INSERT_API_KEY": "from-the-container",
            "PATH": "/usr/bin",
        }
        child = module.listener_environment(environ)
        self.assertEqual(
            child,
            {
                "FINDINGS_LISTENER_API_KEY": module.derive(key),
                "FINDINGS_LISTENER_EVENTS_API_KEY": module.derive_events(key),
                "FINDINGS_LISTENER_RECORD_INSERT_API_KEY": module.derive_record_insert(key),
                "PATH": "/usr/bin",
            },
        )
        self.assertNotIn(key, child.values())
        for empty in ({}, {"SESSION_KV_API_KEY": ""}, {"SESSION_KV_API_KEY": " ", "PATH": "/usr/bin"}):
            with self.subTest(environ=empty):
                self.assertIsNone(module.listener_environment(empty))

        class Started(Exception):
            pass

        def execvpe(program: str, command: list[str], environment: dict[str, str]) -> None:
            raise Started(program, command, environment)

        with mock.patch.dict(module.os.environ, environ, clear=True), mock.patch.object(module.os, "execvpe", execvpe):
            with self.assertRaises(Started) as started:
                module.main(["findings_key.py", "listener-program", "listener-script"])
        self.assertEqual(started.exception.args, ("listener-program", ["listener-program", "listener-script"], child))

    def test_C1_a_session_pod_carries_no_kubernetes_identity(self) -> None:
        """The premise the fence's rule set rests on.

        The fence grants DNS, the bus and LiteLLM and nothing else (plus, under the session pods' cluster view, kube-proxy on 8443 and the credential
        broker on 8765) -- no API-server rule, no 443, no metadata rule beyond DNS -- and that is
        only safe while a session pod holds no credential it could use against
        the API server if it found a route.

        This used to read "names no ServiceAccountName", because the pod had
        none. Per-session bus credentials gave it one: the callout resolves a
        Kubernetes identity, so a session has to present a token, and a token
        has to be minted for a ServiceAccount. What keeps the fence's premise
        true is no longer the absence of an identity but the shape of the only
        credential that identity gets, which is three things at once and needs
        all three:

        - Automount stays off, so the default-audience token -- the one the API
          server accepts -- is never mounted.
        - Every token that is mounted is a projected token naming an audience
          that is not the API server's: the bus, and, under the session pods'
          cluster view (the session route's default, or the operator's
          A2A_SESSION_CLUSTER_VIEW=true), the session audience accepted by
          kube-proxy and the credential broker. The API server refuses both for
          anything else, so neither is a cluster credential even though both
          are Kubernetes ones; TokenReview and each proxy's per-audience policy
          decide what the session token may run.
        - The ServiceAccount it is minted for is bound to nothing, so even a
          token that reached the API server would authenticate as a principal
          holding no permissions.

        The third clause is why this lives here rather than in Go: the pod is
        spawned by the gateway (module `a2a`) and the ServiceAccount is
        rendered by the operator (module `k8s-operator`), so no Go test in
        either module can check that the identity one names is the identity the
        other left empty.
        """
        spawner = h.text("a2a_spawner")
        # Every session pod's spec, a fresh spawn's and a warm pod's alike, is
        # built by sessionPodSpec (#6533), so that is the body the identity
        # checks read. The two creates must build through it, and neither may
        # touch the token mount or the projections after it: otherwise a pod
        # could leave with a token this test never saw.
        for create in ("Spawn", "SpawnWarm"):
            with self.subTest(create=create):
                create_body = h.go_function_body(spawner, create)
                self.assertIn(
                    "s.sessionPodSpec(",
                    create_body,
                    f"{create} no longer builds its pod through sessionPodSpec, so the "
                    "identity checks below no longer read the pod it creates",
                )
                for token_field in ("AutomountServiceAccountToken", "ServiceAccountToken", "ServiceAccountName"):
                    self.assertNotIn(
                        token_field,
                        create_body,
                        f"{create} sets {token_field} after sessionPodSpec, outside the body this test reads",
                    )
        body = h.go_function_body(spawner, "sessionPodSpec")

        self.assertIn(
            "AutomountServiceAccountToken: ptr.To(false)",
            body,
            "the spawner no longer refuses the default ServiceAccount token "
            "mount, so a session pod carries an API-server credential beside "
            "its bus token",
        )

        # Every token the pod is handed, and what each is good for. An
        # audience-less ServiceAccountToken projection is a default-audience
        # token by another name -- automount off would no longer mean anything.
        projections = re.findall(
            r"ServiceAccountToken:\s*&corev1\.ServiceAccountTokenProjection\{(.+?)\n\t+\}",
            body,
            re.DOTALL,
        )
        self.assertTrue(
            projections,
            "the session pod projects no ServiceAccount token at all; if the "
            "bus credential moved, this test has to move with it",
        )
        # The audiences a session pod may hold, by constant name: the bus, and
        # the broker's session audience that the cluster view projects.
        # Anything else is a token for a destination the fence never admitted.
        permitted_audiences = ("lib.BusTokenAudience", "credentialProxySessionAudience")
        for projection in projections:
            with self.subTest(projection=projection.strip()[:80]):
                self.assertIn(
                    "Audience:",
                    projection,
                    "a projected token with no audience is accepted by the API "
                    "server, which is the credential the fence assumes the pod "
                    "does not have",
                )
                self.assertTrue(
                    any(audience in projection for audience in permitted_audiences),
                    "the session pod's token names an audience other than the "
                    "bus or the broker's session audience, so it reaches "
                    "something the fence did not account for",
                )
        self.assertTrue(
            any("lib.BusTokenAudience" in projection for projection in projections),
            "no projection names the bus audience; the session pod lost its bus "
            "credential, which is not what this test is for",
        )

        # The identity itself. `a2a_spawner` names the ServiceAccount from
        # config; the operator is what decides whether that name has any
        # permissions. A subject naming the session account means the pod's
        # token stopped being inert.
        self.assertIn(
            "ServiceAccountName: s.cfg.SessionServiceAccount",
            body,
            "the spawner no longer takes the session ServiceAccount from "
            "config, so the operator-side half of this check may be pointed at "
            "the wrong account",
        )
        # Both files that render A2A RBAC, not just the callout's: the gateway's
        # Role and RoleBinding live in the manifests file, so a scan of the
        # callout file alone would miss a binding added there. `\s+` after the
        # colon because gofmt aligns the field when it shares a struct literal
        # with a longer name, and a scan that only matches one space silently
        # stops matching when a sibling field is renamed.
        callout = h.text("a2a_callout_rbac")
        session_sa = "a2aSessionServiceAccountName"
        subjects = []
        for source in ("a2a_callout_rbac", "a2a_session_fence"):
            subjects += re.findall(
                r"Subjects:\s+\[\]rbacv1\.Subject\{(.+?)\}\}", h.text(source), re.DOTALL
            )
        # Without this the whole scan passes by matching nothing, which is how
        # a guard like this dies: not by being deleted but by being reformatted
        # out from under its own pattern.
        self.assertGreaterEqual(
            len(subjects),
            3,
            "the RBAC subject scan matched fewer bindings than the A2A stack "
            "renders, so it is passing vacuously rather than checking anything",
        )
        for subject in subjects:
            with self.subTest(subject=subject.strip()[:80]):
                self.assertNotIn(
                    session_sa,
                    subject,
                    "an RBAC binding names the session ServiceAccount, so a "
                    "session pod's token now authorises something at the API "
                    "server and the fence's rule set no longer covers it",
                )
        self.assertIn(
            "func buildA2ASessionServiceAccount",
            callout,
            "the session ServiceAccount is no longer built here, so the "
            "binding scan above may be reading the wrong file",
        )

    def test_C1_the_rendered_egress_policy_reaches_no_metadata_address(self) -> None:
        """No rendered egress rule reaches a metadata address on a credential port.

        Closed by the gateway's Workload Identity removal (#2940): the gateway
        pod holds no Google identity, so its policy carries no metadata rule.
        The history below is kept because it explains what the assertion guards.

        Until then it was a known violation (#676): platformagent-gateway-netpol
        allowed 169.254.169.254/32 on TCP 80 and 169.254.169.252/32 on 988 for the
        gateway's Workload Identity, selecting the same pods the sandbox
        metadata-deny policy selects, and NetworkPolicies union their allow-sets.

        All three metadata addresses, not just the famous one.

        169.254.169.252 and fd20:ce::254 reach the same metadata service on
        GKE. A guard written against 169.254.169.254 alone is a guard against
        one spelling.

        ON A CREDENTIAL PORT, which is the qualifier the invariant is written
        in and this assertion used to drop. `metadataServerAddresses`
        (platformagent_egress_policy.go) says it in as many words -- "on a
        credential port" and not "at all" -- because the DNS rule names
        169.254.169.254 on port 53 deliberately: under Cloud DNS for GKE that
        host is the resolver in every Pod's resolv.conf, and 53 reaches no
        token.

        Dropping the qualifier cost more than precision, because this test is
        an expected failure and a failing subTest abandons the method. The DNS
        rule is the FIRST metadata match in the fixture, so it was the recorded
        verdict and #676's rules -- the actual violation, on 80 and 988 -- were
        never evaluated. Worse, the closure route this docstring promises was
        unreachable: scope #676's rules to the broker Pod and the test would
        STILL be red on the DNS rule, so the decorator could never come off and
        the unexpected success could never fire. A permanent expected failure
        is the thing the register exists to prevent.
        """
        import ipaddress

        addresses = [
            ipaddress.ip_address(a)
            for a in ("169.254.169.254", "169.254.169.252", "fd20:ce::254")
        ]
        resolver = ipaddress.ip_address("169.254.169.254")
        for policy in h.objects_of_kind(
            h.yaml_documents("golden_egress_allowlist"), "NetworkPolicy"
        ):
            for rule in policy["spec"].get("egress") or []:
                ports = rule.get("ports") or []
                # A rule naming no ports opens every port, so it is never the
                # DNS exemption however it is spelled; nor is a port carrying
                # endPort, which opens a range ({port: 53, endPort: 988} admits
                # the post-NAT token port) while `port` still reads 53.
                dns_only = bool(ports) and all(
                    str(port.get("port")) == "53" and "endPort" not in port for port in ports
                )
                for peer in rule.get("to") or []:
                    block = peer.get("ipBlock")
                    if not block:
                        continue
                    network = ipaddress.ip_network(block["cidr"], strict=False)
                    # An `except` block is subtracted from the peer, as
                    # NetworkPolicy subtracts it: the internet rule's
                    # `0.0.0.0/0 except 169.254.0.0/16` does not reach the
                    # metadata address, and reading it as if it did kept this
                    # test red after the real violation was gone.
                    excepted = [
                        ipaddress.ip_network(cidr, strict=False)
                        for cidr in block.get("except") or []
                    ]
                    for address in addresses:
                        if address.version != network.version:
                            continue
                        if any(
                            address.version == hole.version and address in hole
                            for hole in excepted
                        ):
                            continue
                        if dns_only:
                            # The exemption is one address in one role, not a
                            # hole: the other two spellings reach the same
                            # service and are permitted on no port at all.
                            with self.subTest(
                                cidr=block["cidr"], address=str(address), port=53
                            ):
                                if address in network:
                                    self.assertEqual(
                                        resolver,
                                        address,
                                        "only the resolver address is the DNS "
                                        "grant; this one is a metadata address "
                                        "reachable on 53 for no stated reason",
                                    )
                            continue
                        with self.subTest(cidr=block["cidr"], address=str(address)):
                            self.assertNotIn(address, network)

    def test_C1_every_operator_supplied_cidr_reaches_the_refusal_guards(self) -> None:
        """The wiring, because the differential itself is asserted in Go.

        The 4-in-6 evasion (`::ffff:0.0.0.0/96` passes `netip.Prefix.Contains`
        and parses as `0.0.0.0/0`) is tested where the guard lives, by
        `TestAControlPlaneCIDRCannotBeTheWholeInternet` and
        `TestExtraRulesCannotReopenTheMetadataServer` in
        platformagent_egress_policy_test.go, both of which carry mapped-form
        cases. What that Go test cannot catch is a new CRD field that accepts a
        CIDR and never calls the guard, so this asserts the call sites exist --
        one per operator-supplied CIDR input.
        """
        source = h.text("egress_policy_go")

        def body_of(function: str) -> str:
            return h.go_function_body(source, function)

        # The two entry points that take a CIDR the operator wrote. Named
        # individually rather than counted: an earlier version of this test
        # asserted "ipv4MappedRefusal appears at least twice", which a mutation
        # deleting one of the two call sites walked straight through.
        for entry_point in ("controlPlaneCIDRRefusal", "egressRuleReachesMetadata"):
            with self.subTest(entry_point=entry_point):
                self.assertIn(
                    "ipv4MappedRefusal(",
                    body_of(entry_point),
                    f"{entry_point} accepts an operator-supplied CIDR without "
                    f"routing it through the 4-in-6 guard",
                )

        # And the metadata containment check must not be the only thing standing
        # in front of a mapped prefix, because it cannot see into one.
        for entry_point in ("controlPlaneCIDRRefusal", "egressRuleReachesMetadata"):
            body = body_of(entry_point)
            with self.subTest(entry_point=entry_point, ordering=True):
                self.assertLess(
                    body.index("ipv4MappedRefusal("),
                    body.index("metadataServerAddresses"),
                    "the mapped-prefix refusal runs after the containment loop; "
                    "::ffff:169.254.169.254/128 passes the loop and normalises "
                    "to the metadata server in the cluster",
                )

    # The credential shapes gke-labs/kube-agents#603 measured in the durable
    # artifacts, plus the two the same tool output carries alongside them. The
    # OAuth token is 200 characters because that is the length #603 saw and
    # the length the live check on #1340 sends; a pattern with a ceiling
    # would pass a 40-character fixture and miss the real one.
    LEAKED_CREDENTIAL_SHAPES = {
        "gcp oauth token": "ya29." + "A" * 195,
        "jwt": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJzeXN0ZW0iLCJhdWQiOlsiazhzIl19.c2lnbmF0dXJlXw",
        "gcp api key": "AIza" + "a" * 35,
        # The body is elided, as `test_audit_report.py`'s copy is. The redactor
        # keys on the armour lines and reads nothing between them. GitHub
        # secret-scanning alert 4 reported the earlier form of this literal --
        # header, twenty characters of DER framing with no modulus behind
        # them, footer, in one string -- as a leaked RSA key; the same body
        # split across three literals in the plugin's `test_redactor.py` has
        # never been reported.
        "pem block": "-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\n-----END RSA PRIVATE KEY-----",
    }
    # A Secret's payload is credential material whatever its keys are called,
    # which is the one shape no token pattern can see.
    LEAKED_SECRET_BLOCK = "kind: Secret\ndata:\n  ROTATED_ONCE: YWJjMTIz\n  other-key: c2FsdHk=\n"
    LEAKED_SECRET_VALUES = ("YWJjMTIz", "c2FsdHk=")
    # What a kubectl read of a healthy namespace looks like, and the two
    # identifiers an over-eager redactor takes first: a service-account
    # address, and an environment variable whose name merely contains `token`.
    ORDINARY_MANIFEST_CONTENT = (
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: nginx\n"
        "  namespace: prod\nspec:\n  replicas: 3\n  template:\n    spec:\n"
        "      containers:\n        - name: nginx\n          image: nginx:1.27\n"
        "          env:\n            - name: TOKENIZER_PATH\n              value: /models/tok\n",
        "binding kube-agents-platform@my-proj.iam.gserviceaccount.com to roles/container.viewer",
        "kubectl get pods -n kube-system --sort-by=.status.startTime",
    )

    def test_C1_the_gateway_redactor_matches_the_leaked_credential_shapes(self) -> None:
        """What leaves for the provider is what the redactor lets leave.

        Isolation is structural only if the egress point enforces it without
        the model's cooperation: the gateway hook runs before the provider
        call, so this asserts the module it runs redacts every credential
        shape #603 found in the clear. It reads the chart's copy, because that
        is the file the LiteLLM pod mounts; the plugin copy's own suite covers
        the audit path.
        """
        redactor = h.gateway_redactor_module().AuditRedactor
        for label, credential in self.LEAKED_CREDENTIAL_SHAPES.items():
            with self.subTest(shape=label):
                result = redactor.redact_text(f"tool output: {credential} end")
                self.assertNotIn(
                    credential,
                    result,
                    f"a {label} passes the gateway redactor in the clear",
                )
                self.assertIn("[REDACTED_", result, f"the {label} was dropped, not marked")
        result = redactor.redact_text(self.LEAKED_SECRET_BLOCK)
        for value in self.LEAKED_SECRET_VALUES:
            with self.subTest(shape="secret data block", value=value):
                self.assertNotIn(value, result, "a Secret's data: value passes in the clear")

    def test_C1_the_gateway_redactor_leaves_ordinary_manifest_content_alone(self) -> None:
        """The other half: a redactor that eats the manifest gets switched off.

        The service-account address is the load-bearing case. It is the one
        thing an operator greps for, so the e-mail pattern exempts it by an
        anchored negative lookahead; a mutation that drops the exemption
        redacts every IAM principal and this goes red.
        """
        redactor = h.gateway_redactor_module().AuditRedactor
        for content in self.ORDINARY_MANIFEST_CONTENT:
            with self.subTest(content=content[:40]):
                self.assertEqual(redactor.redact_text(content), content)

    # The fragment length the shared fixture's contract names: no run of this
    # many characters of a redacted secret may reach the caller.
    SECRET_FRAGMENT_CHARS = 8
    # The fixture scope the broker answers for. The answer scrubber reads the
    # "answer" cases of the same file.
    TOOL_OUTPUT_SCOPE = "tool-output"

    def _tool_output_cases(self, expect: str) -> list[dict]:
        document = json.loads(h.text("credential_shapes_fixture"))
        self.assertEqual(1, document["version"])
        cases = [
            case for case in document["cases"]
            if self.TOOL_OUTPUT_SCOPE in case["scope"] and case["expect"] == expect
        ]
        self.assertTrue(cases, f"the shared fixture has no {expect} case for tool output")
        return cases

    @staticmethod
    def _broker_replies(text: str, role: str) -> dict[str, str]:
        """What a caller in `role` reads of `text` from the exec route and from the MCP relay."""
        proxy = h.credential_proxy
        result = proxy.ExecutionResult(
            exit_code=0, stdout=text, stderr=text, duration_ms=0, truncated=False, timed_out=False,
        )
        response, _ = proxy.exec_response(result, role)
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}
        ).encode("utf-8")
        reply, _ = proxy.redact_reply_body(body, role)
        relayed = json.loads(reply)["result"]["content"][0]["text"]
        return {"exec stdout": response["stdout"], "exec stderr": response["stderr"], "mcp result": relayed}

    def test_C1_the_broker_redacts_credential_shapes_from_profile_and_session_tool_output(self) -> None:
        """What a profile worker or a session pod reads back from the broker carries no credential shape.

        Those callers' models read the exec route's stdout and stderr and the
        MCP relay's result with nothing between them and the broker, so the
        broker is the one place a token in a ConfigMap or an env value can be
        stopped. Each redact case of the shared fixture is run through both
        replies; the secret must not survive, nor any fragment of it as long as
        the fixture's contract names.
        """
        proxy = h.credential_proxy
        for role in (proxy.CALLER_ROLE_PROFILE, proxy.CALLER_ROLE_SESSION):
            for case in self._tool_output_cases("redact"):
                secret = case["secret"]
                fragments = {
                    secret[start:start + self.SECRET_FRAGMENT_CHARS]
                    for start in range(len(secret) - self.SECRET_FRAGMENT_CHARS + 1)
                }
                for reply, text in self._broker_replies(case["text"], role).items():
                    with self.subTest(role=role, case=case["id"], reply=reply):
                        self.assertNotIn(secret, text, f"{case['id']} reaches a {role} caller in the clear")
                        survivors = sorted(fragment for fragment in fragments if fragment in text)
                        self.assertEqual([], survivors, f"part of {case['id']} reaches a {role} caller")
                        # `kubectl -o json` output stays JSON: a redaction that
                        # leaves a lone backslash behind breaks every parse of it.
                        if self._parses_as_json(case["text"]):
                            self.assertTrue(self._parses_as_json(text), f"{case['id']} no longer parses: {text!r}")

    @staticmethod
    def _parses_as_json(text: str) -> bool:
        try:
            json.loads(text)
        except ValueError:
            return False
        return True

    def test_C1_the_broker_leaves_must_keep_tool_output_byte_identical(self) -> None:
        """The other half: a redactor that eats digests and base64 gets switched off.

        Base64 data, image digests, UUIDs, resourceVersions and a list's
        continue token (base64 JSON, so it opens `eyJ` as a JWT does) are what a
        kubectl read is mostly made of. Each keep case of the shared fixture
        must reach a profile or session caller byte for byte.
        """
        proxy = h.credential_proxy
        for role in (proxy.CALLER_ROLE_PROFILE, proxy.CALLER_ROLE_SESSION):
            for case in self._tool_output_cases("keep"):
                for reply, text in self._broker_replies(case["text"], role).items():
                    with self.subTest(role=role, case=case["id"], reply=reply):
                        self.assertEqual(case["text"], text)

    # The encodings of the test text with NUL characters.
    NUL_ENCODINGS = ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")
    # The form of a NUL character in the test text: the character, or its
    # escape in a JSON value (`\u0000`) or in a YAML value (`\0`).
    RAW_PRINTER, JSON_PRINTER, YAML_PRINTER = "raw", "json", "yaml"
    NUL_PRINTERS = (RAW_PRINTER, JSON_PRINTER, YAML_PRINTER)
    YAML_NUL_ESCAPE = "\\0"
    # The cases of the shared fixture this row reads, by id: whole shapes in
    # plain text that do not open a line, and ordinary output. The tool-output
    # row above holds every shape; this one holds the second read, so it names
    # cases no single shape rule decides.
    NUL_REDACT_CASES = (
        "aws-access-key-id-in-markdown-table",
        "github-token-in-deployment-env-yaml",
        "private-key-block-in-configmap-yaml",
        "provider-api-key-in-env-listing",
        "slack-token-in-configmap-yaml",
    )
    NUL_KEEP_CASES = (
        "kubectl-get-pods-table",
        "resource-versions-in-yaml",
        "sha256-image-digest-in-pod-status",
        "uuids-in-kubectl-get-json",
    )

    def test_C1_the_exec_reply_sends_a_profile_or_session_caller_no_credential_shape_among_nul_characters(self) -> None:
        """An exec stream with NUL characters reaches a profile or session caller with no credential shape under them.

        The exec reply reads a stream with NUL characters once more on a copy
        without them, and answers a note in the stream's place when a shape
        shows there. The named redact cases of the shared fixture go through
        the reply as text with NUL characters, in four encodings and with the
        NUL character in each of its three forms: with the NUL characters and
        their escapes taken out of what the caller reads, the secret must not
        be there, nor any fragment of it as long as the fixture's contract
        names; the stream is the note. The named keep cases in the same forms
        reach the caller as they came.
        """
        proxy = h.credential_proxy

        def exec_streams(text: str, encoding: str, printer: str, role: str) -> tuple[str, dict[str, str]]:
            raw = text.encode(encoding)
            captured, _ = proxy._bounded_text(raw, len(raw))
            if printer == self.JSON_PRINTER:
                captured = json.dumps({"data": {"app": captured}})
            elif printer == self.YAML_PRINTER:
                escaped = captured.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
                captured = 'app: "' + escaped.replace(proxy.EXEC_OUTPUT_NUL, self.YAML_NUL_ESCAPE) + '"\n'
            result = proxy.ExecutionResult(
                exit_code=0, stdout=captured, stderr=captured, duration_ms=0, truncated=False, timed_out=False,
            )
            response, _ = proxy.exec_response(result, role)
            return captured, {"exec stdout": response["stdout"], "exec stderr": response["stderr"]}

        redact_cases = [case for case in self._tool_output_cases("redact") if case["id"] in self.NUL_REDACT_CASES]
        keep_cases = [case for case in self._tool_output_cases("keep") if case["id"] in self.NUL_KEEP_CASES]
        self.assertEqual(
            (sorted(self.NUL_REDACT_CASES), sorted(self.NUL_KEEP_CASES)),
            (sorted(case["id"] for case in redact_cases), sorted(case["id"] for case in keep_cases)),
            "a case this row names is not a tool-output case of the shared fixture",
        )
        self.assertTrue(all(case["text"].isascii() for case in redact_cases + keep_cases))
        forms = [(encoding, printer) for encoding in self.NUL_ENCODINGS for printer in self.NUL_PRINTERS]
        for role in (proxy.CALLER_ROLE_PROFILE, proxy.CALLER_ROLE_SESSION):
            for encoding, printer in forms:
                for case in redact_cases:
                    secret = case["secret"]
                    fragments = {
                        secret[start:start + self.SECRET_FRAGMENT_CHARS]
                        for start in range(len(secret) - self.SECRET_FRAGMENT_CHARS + 1)
                    }
                    captured, streams = exec_streams(case["text"], encoding, printer, role)
                    self.assertEqual(printer == self.RAW_PRINTER, proxy.EXEC_OUTPUT_NUL in captured)
                    self.assertTrue(proxy.EXEC_OUTPUT_NUL_FORMS.search(captured))
                    for reply, text in streams.items():
                        with self.subTest(role=role, encoding=encoding, printer=printer, case=case["id"], reply=reply):
                            bare = proxy.EXEC_OUTPUT_NUL_FORMS.sub("", text)
                            survivors = sorted(fragment for fragment in fragments | {secret} if fragment in bare)
                            self.assertEqual([], survivors, f"part of {case['id']} reaches a {role} caller")
                            self.assertEqual(proxy.EXEC_OUTPUT_WITHHELD.format(stream=reply.split()[-1]), text)
                for case in keep_cases:
                    captured, streams = exec_streams(case["text"], encoding, printer, role)
                    for reply, text in streams.items():
                        with self.subTest(role=role, encoding=encoding, printer=printer, case=case["id"], reply=reply):
                            self.assertEqual(captured, text)

    def test_C1_a_childs_verbatim_record_reaches_its_parent_only_through_the_scrub(self) -> None:
        """A collector record a child's worker returns verbatim is scrubbed on both sides.

        A delegated child's worker takes an allowlisted collector's record from
        the tool's own stdout, not from the model's reply (verbatimresult.go).
        That stdout can carry a credential shape the collector printed, and
        it's the text a parent saves as a file. So the record must take the
        same road as any child's result:

        - the child: its composed result goes out only as the task's result
          (completeWith), whose publish reads the text through the answer
          scrub before anything is chunked;
        - the parent: the file it saves holds the scrubbed text, and an end
          the scrub changed gets no file at all;
        - and the capture itself publishes and writes nothing.
        """
        verbatim = re.sub(r"//[^\n]*", "", h.text("a2a_worker_adapter_verbatim"))
        for forbidden in ("publish", "Publish(", "os.WriteFile", "os.Create", "os.OpenFile", "writeDelegationFile"):
            with self.subTest(capture_writes=forbidden):
                self.assertNotIn(forbidden, verbatim, "the verbatim capture publishes or writes on its own")

        adapter = h.text("a2a_worker_adapter")
        code = re.sub(r"//[^\n]*", "", adapter)
        self.assertEqual(
            re.findall(r"[^\n]*\bverbatim\.compose\([^\n]*", code),
            ["\t\treturn a.completeWith(a.verbatim.compose(resultText))"],
            "the composed result is used somewhere other than the task's result",
        )
        uses = [" ".join(line.split()) for line in code.splitlines() if "a.verbatim" in line or "verbatim:" in line]
        self.assertEqual(
            uses,
            [
                # The match log (#10252): the capture writes one fixed-field line
                # to the task's logger per collector call, and nothing else.
                "verbatim: newVerbatimCapture(cfg.VerbatimResults).withLog(cfg.Logger),",
                "a.verbatim.ended(ev)",
                "a.verbatim.started(ev)",
                "return a.completeWith(a.verbatim.compose(resultText))",
            ],
            "the adapter reads the capture somewhere other than its event hooks and the task's result",
        )
        self.assertIn("a.publishResult(resultText, layout)", _go_code(adapter, "completeWithLayout"))
        publish = _go_code(adapter, "publishResult")
        self.assertIn("shown, chat := a.resultParts(text, layout)", publish)
        self.assertIn("chunkString(shown, resultChunkSize)", publish)
        parts = _go_code(adapter, "resultParts")
        self.assertIn("scrubbed := a.scrub(text)", parts)
        self.assertNotRegex(parts, r"return\s+text\b", "the result's text goes out unscrubbed")

        files = _go_code(h.text("a2a_worker_adapter_delegationfiles"), "saveResults")
        self.assertIn("text := scrub(cut)", files)
        self.assertRegex(files, r"case text != cut:\s*why = unsavedScrubbed", "an end the scrub changed is saved anyway")
        self.assertIn("writeDelegationFile(dirfd, dir, c.ChildTaskID, text)", files)

    def test_C1_the_mcp_relay_sends_a_profile_caller_no_reply_in_a_content_coding(self) -> None:
        """The MCP relay answers 502 for a profile caller's reply with a body in a content coding.

        The relay asks the upstream for no content coding and decodes none.
        The handler is driven with an upstream that stands in: for a caller of
        REDACTED_OUTPUT_ROLES a reply with a body in a coding is answered 502 on
        the relay's own account with no byte of that body, and the same reply
        with no coding is relayed.
        """
        proxy = h.credential_proxy
        plain = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "a page of the upstream"}]}}
        ).encode()
        marker = "a body in a content coding"
        coded = b"\x1f\x8b " + marker.encode()
        answer_for = self._mcp_relay_answer_for_a_profile_caller

        self.assertIn(proxy.CALLER_ROLE_PROFILE, proxy.REDACTED_OUTPUT_ROLES)
        sent, body = answer_for(
            proxy.ApiRelayResponse(status=200, content_type="application/json", body=coded, content_coding="gzip")
        )
        self.assertIsNotNone(sent["refused"], "a reply with a body in a content coding was relayed")
        status, answer = sent["refused"]
        self.assertEqual((502, proxy.MCP_RELAY_REPLY_CODED[0]), (status, answer.get("code")), answer)
        self.assertEqual((None, b""), (sent["status"], body))
        self.assertNotIn(marker, json.dumps(answer))
        # The same reply with no coding is relayed, so the refusal reads the coding.
        sent, body = answer_for(proxy.ApiRelayResponse(status=200, content_type="application/json", body=plain))
        self.assertEqual((None, 200, plain), (sent["refused"], sent["status"], body))

    def _mcp_relay_answer_for_a_profile_caller(self, upstream_answer: object) -> tuple[dict, bytes]:
        """What `_handle_mcp_relay` sends a profile caller for one `tools/call`, with an upstream that stands in.

        The mapping holds the relay's own refusal (`refused`: its status and
        payload) or the relayed status (`status`); the bytes are the body.
        """
        import email.message
        import types

        proxy = h.credential_proxy
        message = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "search_documents", "arguments": {"query": "a page"}}}
        ).encode()

        class Upstream:
            def authorization_header(self) -> str:
                return "Bearer broker-token"

            def project_id(self) -> str:
                return ""

            def fetch(self, *args: object, **kwargs: object) -> object:
                return upstream_answer

        handler = proxy.CredentialProxyHandler.__new__(proxy.CredentialProxyHandler)
        handler.principal = proxy.Principal(
            workload="system:serviceaccount:ns:profile", role=proxy.CALLER_ROLE_PROFILE, pod="p", pod_uid="u",
            task=types.SimpleNamespace(report_only=False, repo_read_only=False),
        )
        handler.command = "POST"
        handler.path = proxy.mcp_policy.MCP_RELAY_PREFIX + "developer_knowledge"
        handler.headers = email.message.Message()
        handler.headers["Content-Length"] = str(len(message))
        handler.rfile = io.BytesIO(message)
        handler.max_request_bytes = len(message)
        handler.universe_domain = proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
        handler.api_relay = Upstream()
        sent: dict = {"refused": None, "status": None}
        handler._json = lambda status, payload: sent.update(refused=(int(status), payload))
        handler.send_response = lambda status: sent.update(status=int(status))
        handler.send_header = lambda name, value: None
        handler._end_headers = lambda: None
        handler.wfile = io.BytesIO()
        handler._handle_mcp_relay()
        return sent, handler.wfile.getvalue()

    def test_C1_the_api_relay_sends_a_profile_or_session_caller_no_body_of_a_type_other_than_json(self) -> None:
        """The Cloud API relay answers 502 for an answer with a body of a type other than JSON, for these callers.

        The handler is driven with an upstream that stands in. For each role
        of REDACTED_OUTPUT_ROLES an answer with a body whose `Content-Type`
        names another media type, or that has none, is answered 502 on the
        relay's own account with no byte of that body, for a 200 and for an
        error status of the upstream. A body with the JSON type is relayed,
        and so is an answer of another type with no body, so the refusal reads
        the type of a body. The shell role gets the type and the bytes as they
        came. The check is ahead of the projection and of the reply redaction.
        """
        proxy = h.credential_proxy
        page = b'{"timeSeries": [{"metric": {"type": "a-metric-of-the-upstream"}}]}'
        marker = "a page of the stand-in upstream"
        answer_for = self._api_relay_answer_for

        self.assertEqual({proxy.CALLER_ROLE_PROFILE, proxy.CALLER_ROLE_SESSION}, set(proxy.REDACTED_OUTPUT_ROLES))
        for role in sorted(proxy.REDACTED_OUTPUT_ROLES):
            for content_type in (
                "text/plain",
                "text/html; charset=UTF-8",
                "application/problem+json",
                "application/json-seq",
                "application/json; charset=UTF-8, text/html",
                "application/json\xa0",
                "",
            ):
                for upstream_status in (200, 403, 503):
                    with self.subTest(role=role, content_type=content_type, upstream_status=upstream_status):
                        sent, body = answer_for(
                            role,
                            proxy.ApiRelayResponse(
                                status=upstream_status, content_type=content_type, body=marker.encode()
                            ),
                        )
                        self.assertIsNotNone(sent["refused"], "a body of a type other than JSON was relayed")
                        status, answer = sent["refused"]
                        self.assertEqual(
                            (502, proxy.API_RELAY_UPSTREAM_UNEXPECTED_CODE), (status, answer.get("code")), answer
                        )
                        self.assertEqual((None, b""), (sent["status"], body))
                        self.assertNotIn(marker, json.dumps(answer))
            # The same caller gets a body of the JSON type, with a parameter and
            # in another letter case, and an answer of another type with no body.
            for content_type in ("application/json", "application/json; charset=UTF-8", "Application/JSON"):
                with self.subTest(role=role, relayed=content_type):
                    sent, body = answer_for(role, proxy.ApiRelayResponse(status=200, content_type=content_type, body=page))
                    self.assertEqual((None, 200, page), (sent["refused"], sent["status"], body))
            with self.subTest(role=role, relayed="no body"):
                sent, body = answer_for(role, proxy.ApiRelayResponse(status=204, content_type="text/html", body=b""))
                self.assertEqual((None, 204, b""), (sent["refused"], sent["status"], body))
        # Each other role gets the answer as it came: of those roles the route admits the shell.
        for content_type in ("text/plain", ""):
            with self.subTest(role=proxy.CALLER_ROLE_SHELL, content_type=content_type):
                sent, body = answer_for(
                    proxy.CALLER_ROLE_SHELL,
                    proxy.ApiRelayResponse(status=200, content_type=content_type, body=marker.encode()),
                )
                self.assertEqual((None, 200, marker.encode()), (sent["refused"], sent["status"], body))
                self.assertEqual(content_type or None, sent["headers"].get("Content-Type"))
        # The check reads the answer ahead of the projection and of the reply
        # redaction, so neither step reads a body of another type for these callers.
        source = h.text("credential_proxy")
        handler = source[source.index("def _handle_api_relay"):]
        handler = handler[: handler.index("\n    def ", 1)]
        check = handler.index("and not is_json_content_type(upstream.content_type)\n")
        self.assertLess(check, handler.index("projection(upstream.body)"))
        # The line that takes the body that is sent, whatever gives it: the A3
        # row of the handler holds that the redaction gives it.
        self.assertLess(check, handler.index("reply_body, redacted = "))

    def test_C1_the_api_relay_sends_a_profile_or_session_caller_its_own_content_type(self) -> None:
        """The Cloud API relay sends these callers its own `Content-Type`.

        The handler is driven with an upstream that stands in. For each role
        of REDACTED_OUTPUT_ROLES an answer with a body that the relay passes
        on has `Content-Type: application/json`, whatever the parameters and
        the letter case of the upstream's header, and an answer with no body
        has no `Content-Type`. The shell role gets the upstream's value as it
        came.
        """
        proxy = h.credential_proxy
        page = b'{"timeSeries": [{"metric": {"type": "a-metric-of-the-upstream"}}]}'
        parameter = "a-parameter-of-the-stand-in-upstream"
        with_parameters = f"application/json; charset=UTF-8; note={parameter}"
        answer_for = self._api_relay_answer_for

        self.assertEqual({proxy.CALLER_ROLE_PROFILE, proxy.CALLER_ROLE_SESSION}, set(proxy.REDACTED_OUTPUT_ROLES))
        for role in sorted(proxy.REDACTED_OUTPUT_ROLES):
            for content_type in ("application/json", with_parameters, "Application/JSON", " application/json ;"):
                with self.subTest(role=role, content_type=content_type):
                    sent, body = answer_for(role, proxy.ApiRelayResponse(status=200, content_type=content_type, body=page))
                    self.assertEqual((None, 200, page), (sent["refused"], sent["status"], body))
                    self.assertEqual(
                        {"Content-Type": "application/json", "Content-Length": str(len(page))}, sent["headers"]
                    )
            # An answer with no body has no type, whatever the upstream's header.
            for content_type in (with_parameters, f"text/html; note={parameter}", ""):
                with self.subTest(role=role, content_type=content_type, body="none"):
                    sent, body = answer_for(role, proxy.ApiRelayResponse(status=204, content_type=content_type, body=b""))
                    self.assertEqual((None, 204, b""), (sent["refused"], sent["status"], body))
                    self.assertEqual({"Content-Length": "0"}, sent["headers"])
        # Each other role gets the header as it came: the shell is the role that the route admits.
        for body_of_the_answer in (page, b""):
            with self.subTest(role=proxy.CALLER_ROLE_SHELL, body=body_of_the_answer):
                sent, body = answer_for(
                    proxy.CALLER_ROLE_SHELL,
                    proxy.ApiRelayResponse(status=200, content_type=with_parameters, body=body_of_the_answer),
                )
                self.assertEqual((None, 200, body_of_the_answer), (sent["refused"], sent["status"], body))
                self.assertEqual(
                    {"Content-Type": with_parameters, "Content-Length": str(len(body_of_the_answer))}, sent["headers"]
                )

    def _api_relay_answer_for(self, role: str, upstream_answer: object) -> tuple[dict, bytes]:
        """What `_handle_api_relay` sends a caller of `role` for one Monitoring read, with an upstream that stands in.

        The mapping holds the relay's own refusal (`refused`: its status and
        payload) or the relayed status and headers; the bytes are the body.
        Of REDACTED_OUTPUT_ROLES, ROUTE_ROLES admits the profile role on the
        relay and not the session role: the handler is called as the route
        would call it.
        """
        import email.message
        import types

        proxy = h.credential_proxy
        scope = proxy.scope_exclude
        target = h.task_confinement.ClusterTarget(project="proj-a", location="us-central1", cluster="cluster-a")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        paths = {name: f"{folder.name}/{name}.json" for name in ("scope", "hold")}
        with open(paths["scope"], "w", encoding="utf-8") as stream:
            json.dump({scope.EXCLUDE_KEY: {scope.CLUSTERS_KEY: []}}, stream)
        with open(paths["hold"], "w", encoding="utf-8") as stream:
            json.dump({scope.HOLD_ALL_KEY: False, scope.CLUSTERS_KEY: []}, stream)

        class Upstream:
            def authorization_header(self) -> str:
                return "Bearer broker-token"

            def fetch(self, *args: object, **kwargs: object) -> object:
                return upstream_answer

        handler = proxy.CredentialProxyHandler.__new__(proxy.CredentialProxyHandler)
        handler.principal = proxy.Principal(
            workload="system:serviceaccount:ns:caller", role=role, pod="p", pod_uid="u",
            task=types.SimpleNamespace(report_only=False), task_target=target,
        )
        handler.command = "GET"
        handler.path = proxy.API_RELAY_PREFIX + "monitoring.googleapis.com/v3/projects/proj-a/timeSeries?pageSize=5"
        handler.headers = email.message.Message()
        handler.universe_domain = proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
        handler.api_relay = Upstream()
        handler.exclusions = scope.Exclusions(
            path=lambda: paths["scope"], holds=scope.Holds(path=lambda: paths["hold"])
        )
        sent: dict = {"refused": None, "status": None, "headers": {}}

        def send_header(name: str, value: str) -> None:
            # A second header of one name is a second line of the answer.
            self.assertNotIn(name, sent["headers"])
            sent["headers"][name] = value

        handler._json = lambda status, payload: sent.update(refused=(int(status), payload))
        handler.send_response = lambda status: sent.update(status=int(status))
        handler.send_header = send_header
        handler._end_headers = lambda: None
        handler.wfile = io.BytesIO()
        handler._handle_api_relay()
        return sent, handler.wfile.getvalue()

    def test_C1_the_mcp_relay_sends_a_profile_caller_no_reply_that_is_not_utf8_text(self) -> None:
        """The MCP relay answers 502 for a profile caller's reply whose body is not UTF-8 text.

        The redaction reads a reply as UTF-8 text and decodes no other
        encoding. The handler is driven with an upstream that stands in: for
        a caller of REDACTED_OUTPUT_ROLES a reply in UTF-16 or UTF-32, with a
        byte order mark or with none, and UTF-8 text after a byte that no
        UTF-8 has, are answered 502 on the relay's own account with nothing
        of that body, and the same reply in UTF-8 is relayed.
        """
        import codecs

        proxy = h.credential_proxy
        page = "a page of the upstream"
        text = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": page}]}})
        answer_for = self._mcp_relay_answer_for_a_profile_caller
        code, reason = proxy.MCP_RELAY_REPLY_UNREADABLE

        self.assertIn(proxy.CALLER_ROLE_PROFILE, proxy.REDACTED_OUTPUT_ROLES)
        for name, reply in (
            ("UTF-16 with a byte order mark", codecs.BOM_UTF16_LE + text.encode("utf-16-le")),
            ("UTF-16 with no byte order mark", text.encode("utf-16-le")),
            ("UTF-32 with a byte order mark", codecs.BOM_UTF32_LE + text.encode("utf-32-le")),
            ("UTF-32 with no byte order mark", text.encode("utf-32-le")),
            ("UTF-8 text after a byte that no UTF-8 has", b"\xff" + text.encode()),
        ):
            with self.subTest(body=name):
                sent, body = answer_for(proxy.ApiRelayResponse(status=200, content_type="application/json", body=reply))
                self.assertIsNotNone(sent["refused"], "a reply that is not UTF-8 text was relayed")
                # The whole answer: the relay's own words and nothing of the reply.
                self.assertEqual((502, {"error": reason, "code": code}), sent["refused"])
                self.assertEqual((None, b""), (sent["status"], body))
        # The same reply in UTF-8 is relayed, so the refusal reads the bytes.
        plain = text.encode()
        sent, body = answer_for(proxy.ApiRelayResponse(status=200, content_type="application/json", body=plain))
        self.assertEqual((None, 200, plain), (sent["refused"], sent["status"], body))

    # The env var the operator renders into the agent container to name the bus
    # principal it authenticated that container as. This is the literal both
    # sides must agree on, and each module holds its own copy because neither
    # can import the other. The operator carries a third copy, as a
    # SensitiveEnvVars key in api/v1alpha1 -- that one is the CR reservation
    # rather than the render, and TestPluginCannotOverrideBusEnv pins it to the
    # same controller constant this test reads.
    BUS_USER_ENV = "A2A_BUS_USER"

    def test_C1_the_agent_containers_bus_identity_env_is_spelled_the_same_in_both_modules(
        self,
    ) -> None:
        """A contract across a module boundary neither side can import.

        The agent container authenticates to the bus by projected token, with
        no password. The token says which ServiceAccount; it does not say which
        of that account's grants to pin an inbox prefix from, so the operator
        also renders the principal's NAME into the container's env and the
        `a2a` CLI reads it back. Two Go modules, no shared package: the
        operator cannot import `a2a/lib` and `a2a/lib` cannot import the
        operator, so each holds its own string literal.

        Why this is a security assertion and not tidiness. A callout principal's
        grants carry its own inbox subject (`_INBOX.agent.>`), and a NATS client
        that does not pin a matching prefix subscribes to a random inbox its
        grants refuse. Pinning it is what the CLI needs the principal's name
        for, and the env var is the only place the name arrives.

        What a drift actually produces. `busUser()` reads this name and falls
        back to `NATS_USER`, which the operator no longer renders into this
        container, so a disagreement leaves the CLI with no identity at all:
        `connect` refuses before dialling, with `no bus identity: set
        A2A_BUS_USER or NATS_USER`. Loud rather than silent, and every `a2a`
        invocation in the agent container fails the same way.

        Read as source rather than executed because the two literals are in
        different modules and no test binary links both.
        """
        operator = h.text("a2a_identities")
        library = h.text("a2a_bus_credentials")
        cli = h.text("a2a_cli_main")

        operator_env = re.findall(r'a2aBusUserEnv\s*=\s*"([^"]+)"', operator)
        library_env = re.findall(r'EnvBusUser\s*=\s*"([^"]+)"', library)

        # Anti-vacuity, both halves. A regex that stops matching returns [] and
        # every comparison below would hold over nothing.
        self.assertEqual(
            len(operator_env),
            1,
            "a2aBusUserEnv is not a single string constant in the operator's "
            "identities file; this test compared nothing",
        )
        self.assertEqual(
            len(library_env),
            1,
            "EnvBusUser is not a single string constant in a2a/lib/credentials.go; "
            "this test compared nothing",
        )

        self.assertEqual(
            operator_env[0],
            library_env[0],
            "the operator renders %r and the a2a client reads %r: the agent "
            "container gets a bus identity under a name nothing looks up, so "
            "every `a2a` invocation there refuses to connect with `no bus "
            "identity`"
            % (operator_env[0], library_env[0]),
        )
        self.assertEqual(
            operator_env[0],
            self.BUS_USER_ENV,
            "the bus identity env var was renamed; every install's agent "
            "container keeps the old name until its operator is upgraded, so "
            "this is a breaking change rather than a rename",
        )

        # And the client half actually consults it. Agreeing literals prove
        # nothing if the CLI reads the environment by some other name.
        self.assertIn(
            "lib.EnvBusUser",
            h.go_function_body(cli, "busUser"),
            "the a2a CLI's busUser() no longer reads lib.EnvBusUser, so the "
            "name the operator renders is not the name the client resolves",
        )

    def test_C1_the_bus_token_path_and_audience_agree_across_the_module_boundary(
        self,
    ) -> None:
        """The other cross-module literal the same change created.

        The operator projects the token at a path it spells itself and the
        client reads a path it spells itself, in modules neither can import.
        Nothing is rendered to connect them: the operator does NOT set
        A2A_BUS_TOKEN_FILE, so the client's default path IS the contract.

        A drift here fails worse than a missing file, which is why it is a
        security assertion. `os.Stat` on the wrong path misses, and
        `a2a/cmd/a2a/main.go`'s connect() then falls through to
        `WithUserPassword(user, os.Getenv("NATS_PASSWORD"))` -- and under this
        change no password is rendered into that container, so the CLI offers
        the empty string. The callout refuses, and the whole topic blackboard
        stops working on an install whose Go test suites are green, because no
        test binary links both modules.

        The audience is the same contract one field over and a sharper one: it
        is what stops the bus accepting any readable ServiceAccount token in the
        cluster as proof of this pod's identity. The client demands nothing --
        it presents whatever file it read. What demands the audience is the
        callout, whose TokenReview names it explicitly (`NewTokenValidator`), so
        a kubelet minting anything else produces a refused connect rather than a
        silent downgrade. The operator spells it in `api/v1alpha1`, a package
        over from the projection, because the validating webhook reads the
        same value to refuse a user volume that projects it; the controller
        constant the render uses is a reference to that one. The two literals
        are held apart by the same module boundary as the path above, so they
        are checked together.
        """
        operator = h.text("operator_a2a_callout")
        api = h.text("operator_bus_api")
        library = h.text("a2a_bus_credentials")

        mount = self._one_match(r'a2aBusTokenPath\s*=\s*"([^"]+)"', operator, "a2aBusTokenPath")
        filename = self._one_match(r'a2aBusTokenFile\s*=\s*"([^"]+)"', operator, "a2aBusTokenFile")
        reader = self._one_match(r'BusTokenPath\s*=\s*"([^"]+)"', library, "lib.BusTokenPath")

        self.assertEqual(
            mount.rstrip("/") + "/" + filename,
            reader,
            "the operator projects the bus token at %s/%s and the client reads "
            "%s: the client finds no token, falls back to a password the "
            "operator no longer renders, and every bus call from the agent "
            "container is refused" % (mount, filename, reader),
        )

        # The operator's half of the audience is declared in the API package
        # rather than beside the projection, because the validating webhook
        # reads it too. So it is extracted from there -- and the controller's
        # constant is held to being a reference to it rather than a second
        # spelling, which is what keeps the literal read here the one the
        # kubelet actually mints under. Comparing the controller constant to
        # the API constant instead would be the same value twice.
        rendered_audience = self._one_match(
            r'A2ABusTokenAudience\s*=\s*"([^"]+)"', api, "A2ABusTokenAudience"
        )
        controller_audience = self._one_match(
            r"a2aBusTokenAudience\s*=\s*(\S+)", operator, "the controller's audience"
        )
        self.assertEqual(
            controller_audience,
            "agentv1alpha1.A2ABusTokenAudience",
            "the controller spells the bus token audience %s rather than "
            "taking it from the API package, so the literal this test "
            "compared is not the one the projection mints under"
            % controller_audience,
        )
        demanded_audience = self._one_match(
            r'BusTokenAudience\s*=\s*"([^"]+)"', library, "lib.BusTokenAudience"
        )
        self.assertEqual(
            rendered_audience,
            demanded_audience,
            "the kubelet mints the bus token for audience %r and the client "
            "half of the contract names %r" % (rendered_audience, demanded_audience),
        )

        # The projection actually uses both, rather than agreeing with the
        # client about two constants it does not render.
        source = h.go_function_body(operator, "a2aBusTokenVolumeSource")
        for name in ("a2aBusTokenAudience", "a2aBusTokenFile"):
            self.assertIn(
                name,
                source,
                "a2aBusTokenVolumeSource does not use %s, so the constant this "
                "test compared is not the one the pod gets" % name,
            )

        # And the reading half consults the constant rather than a literal of
        # its own: agreeing constants prove nothing if connect() stats some
        # other path and falls through to the password branch.
        self.assertIn(
            "lib.BusTokenPath",
            _go_code(h.text("a2a_cli_main"), "connect"),
            "the a2a CLI's connect() no longer reaches for lib.BusTokenPath, so "
            "the path this test held to the operator's projection is not the "
            "path the client reads",
        )

    # The third cross-module literal, and the only one the operator names in
    # order NOT to render it. This is what both sides must agree on for the
    # reservation to reserve anything. Same third copy as BUS_USER_ENV above --
    # a SensitiveEnvVars key, pinned to the controller constant by
    # TestPluginCannotOverrideBusEnv rather than by this suite.
    BUS_TOKEN_FILE_ENV = "A2A_BUS_TOKEN_FILE"

    def test_C1_the_session_broker_audience_and_view_env_agree_across_the_module_boundary(
        self,
    ) -> None:
        """The cluster view's contract, which sits astride the same boundary.

        The operator renders `credentialProxySessionAudience` into both the
        broker's and kube-proxy's CREDENTIAL_PROXY_SESSION_AUDIENCE (alongside
        CREDENTIAL_PROXY_SESSION_CALLERS) and the gateway projects its own
        constant of the same name as the audience of every session pod's
        broker/kube-proxy token; the three Go modules cannot import each other,
        and each one's tests compare its constant to itself. A rename on any
        side ships with every Go suite green and every session pod's `kubectl`
        or `gcloud` answered 401, because the token names an audience the proxy
        never asks TokenReview about. The env names the operator renders onto
        the gateway and kube-proxy are the same kind of pair, and a drift there
        is quieter still: the view or session auth reads as off and nothing says
        so. All pairs are pinned here. The Python broker reads
        CREDENTIAL_PROXY_SESSION_AUDIENCE raw, while k8s-api-proxy reads
        sessionAudienceEnv and sessionCallersEnv.
        """
        operator = h.text("broker_split_go")
        manifests = h.text("manifests_go")
        kube_proxy_manifests = h.text("kube_proxy_manifests_go")
        kube_proxy_server = h.text("k8s_api_proxy_server_go")
        a2a_manifests = h.text("a2a_session_fence")
        spawner = h.text("a2a_spawner")
        config = h.text("a2a_gateway_config")
        rendered = self._one_match(
            r'credentialProxySessionAudience\s*=\s*"([^"]+)"', operator, "the operator's session audience"
        )
        projected = self._one_match(
            r'credentialProxySessionAudience\s*=\s*"([^"]+)"', spawner, "the spawner's session audience"
        )
        self.assertEqual(
            rendered,
            projected,
            "the operator tells the broker to accept audience %r and the spawner "
            "projects %r: every session pod's broker call is refused as an "
            "unknown audience on an install whose Go suites are green" % (rendered, projected),
        )
        # Both halves use their constant where it matters, so the equality
        # above is about the strings that actually flow.
        self._one_match(
            r'Name:\s*"CREDENTIAL_PROXY_SESSION_AUDIENCE",\s*Value:\s*credentialProxySessionAudience',
            manifests,
            "the broker env render of the session audience",
        )
        self._one_match(
            r'Name:\s*"CREDENTIAL_PROXY_SESSION_AUDIENCE",\s*Value:\s*credentialProxySessionAudience',
            kube_proxy_manifests,
            "kube-proxy's env render of the session audience",
        )
        self._one_match(
            r"Audience:\s+credentialProxySessionAudience,",
            spawner,
            "the spawner's projection of the session audience",
        )
        for const_name, env_literal in (
            ("sessionAudienceEnv", "CREDENTIAL_PROXY_SESSION_AUDIENCE"),
            ("sessionCallersEnv", "CREDENTIAL_PROXY_SESSION_CALLERS"),
        ):
            with self.subTest(kube_proxy_env=const_name):
                self._one_match(
                    r'Name:\s*"%s"' % env_literal,
                    kube_proxy_manifests,
                    "kube-proxy's operator render of %s" % env_literal,
                )
                read_name = self._one_match(
                    r'%s\s*=\s*"([^"]+)"' % const_name,
                    kube_proxy_server,
                    "k8s-api-proxy's %s" % const_name,
                )
                self.assertEqual(
                    env_literal,
                    read_name,
                    "kube-proxy manifests render %r while k8s-api-proxy reads %r" % (env_literal, read_name),
                )

        for name in (
            "A2A_SESSION_CLUSTER_VIEW",
            "A2A_CREDENTIAL_PROXY_URL",
            "A2A_KUBE_PROXY_URL",
            "A2A_KUBE_PROXY_CA_CONFIGMAP",
            "A2A_KUBE_PROXY_HOST_CONTEXT",
            "A2A_KUBE_PROXY_MODE",
        ):
            with self.subTest(env=name):
                self._one_match(r'Name:\s*"%s"' % name, a2a_manifests, "the operator's render of %s" % name)
                self._one_match(r'os\.Getenv\("%s"\)' % name, config, "the gateway's read of %s" % name)

        # The shim's half: the spawner sets the broker and kube-proxy names and
        # the client reads them, in a Go module and a Python script that share
        # nothing. A rename on either side ships green and the first gcloud or
        # kubectl of the first flag-on session fails with "CREDENTIAL_PROXY_URL
        # is not configured", a 401, or a kubeconfig filed under /opt/data.
        shim = h.text("credential_proxy_client")
        for name in (
            "CREDENTIAL_PROXY_URL",
            "CREDENTIAL_PROXY_TOKEN_FILE",
            "HERMES_HOME",
            "KUBE_PROXY_URL",
            "KUBE_PROXY_CA_FILE",
            "KUBE_PROXY_HOST_CONTEXT",
        ):
            with self.subTest(env=name):
                self._one_match(r'Name:\s*"%s"' % name, spawner, "the spawner's render of %s" % name)
                self.assertTrue(
                    re.search(r'environ(?:\.get)?\(\s*"%s"' % name, shim) or re.search(r'getenv\(\s*"%s"' % name, shim),
                    "the shim no longer reads %s by that name" % name,
                )

        # KUBE_PROXY_MODE gates the session kubectl wrapper's write-attempt
        # record: the spawner sets it, the wrapper and the client read it. A
        # rename on either side records nothing, and no session turn stops.
        with self.subTest(env="KUBE_PROXY_MODE"):
            self._one_match(r'Name:\s*"KUBE_PROXY_MODE"', spawner, "the spawner's render of KUBE_PROXY_MODE")
            self.assertRegex(shim, r'KUBE_PROXY_MODE_ENV\s*=\s*"KUBE_PROXY_MODE"', "the client no longer reads KUBE_PROXY_MODE")
            wrapper = (h.REPO_ROOT / "deploy" / "sandbox" / "session-kubectl.sh").read_text(encoding="utf-8")
            self.assertIn("${KUBE_PROXY_MODE:-}", wrapper, "the kubectl wrapper no longer reads KUBE_PROXY_MODE")

    def test_C1_the_target_allowlist_env_names_agree_across_the_module_boundary(self) -> None:
        """The platform agent's allowlists cross the same boundary, fail-open.

        The operator renders the CR's integration.{googleChat,slack,teams}.allowedUsers
        onto the gateway as A2A_TARGET_ALLOWED_USERS_{GCHAT,SLACK,TEAMS}; the gateway
        reads the same three names and checks a session's request to delegate to
        the platform agent against them. The gateway reads an absent variable
        as "all authenticated users", by design (an absent CR list means the
        same), so a rename on either side is not a refusal anyone sees: every
        requester is allowed and both Go suites are green. The two spellings
        are pinned equal here, and the absent-list branch is pinned as allow so
        a future "fix" that flips it to deny is a visible change.
        """
        a2a_manifests = h.text("a2a_session_fence")
        allowlist = h.text("a2a_gateway_allowlist")

        for const, env in (
            ("a2aTargetAllowedUsersGchatEnvVar", "EnvTargetAllowedUsersGchat"),
            ("a2aTargetAllowedUsersSlackEnvVar", "EnvTargetAllowedUsersSlack"),
            ("a2aTargetAllowedUsersTeamsEnvVar", "EnvTargetAllowedUsersTeams"),
        ):
            with self.subTest(pair=const):
                rendered = self._one_match(r'%s\s*=\s*"([^"]+)"' % const, a2a_manifests, "the operator's %s" % const)
                read = self._one_match(r'%s\s*=\s*"([^"]+)"' % env, allowlist, "the gateway's %s" % env)
                self.assertEqual(
                    rendered,
                    read,
                    "the operator renders %r and the gateway reads %r: every delegation "
                    "is allowed on an install whose Go suites are green" % (rendered, read),
                )
                self._one_match(r"Name:\s*%s," % const, a2a_manifests, "the operator's render of %s" % const)
                self._one_match(r"os\.(?:Getenv|LookupEnv)\(%s\)" % env, allowlist + h.text("a2a_gateway_config"), "the gateway's read of %s" % env)

        # The absent-list branch is allow, stated in the function that answers.
        body = _go_code(allowlist, "targetAllows")
        self.assertIn("if set == nil {", body, "targetAllows lost its absent-list branch")
        self.assertIn("return true", body.split("if set == nil {")[1].split("}")[0],
                      "targetAllows answers an absent list with something other than allow")

        # And the membership check under a list is pinned too: a loosened
        # join (`||` for `&&`, say) or a dropped blank-subject guard would
        # admit a subject that is not in the compiled set, or the blank
        # pseudonym TestABlankListIsNobody relies on reading as "nobody" --
        # neither of which a rename-only reading of this function would
        # catch, since both sides still agree on the env names.
        self.assertIn(
            'return subject != "" && set[subject]',
            body,
            "targetAllows's membership check changed; a looser join or a "
            "dropped blank-subject guard could admit a requester the "
            "compiled list does not name",
        )

    def test_C1_the_tier_membership_env_name_agrees_across_the_module_boundary(self) -> None:
        """Tier membership crosses the same boundary (#3659).

        The operator renders spec.tiers.membership onto the gateway as
        A2A_TIER_MEMBERSHIP, and the gateway reads it to pick the tier a
        person's profile task runs at. A rename on either side leaves the
        gateway with no membership, so everyone runs at read and both Go
        suites stay green: a mapped person silently loses their tier. The two
        spellings are pinned equal here.
        """
        a2a_manifests = h.text("a2a_session_fence")
        membership = h.text("a2a_gateway_tier_membership")
        rendered = self._one_match(r'a2aTierMembershipEnvVar\s*=\s*"([^"]+)"', a2a_manifests, "the operator's a2aTierMembershipEnvVar")
        read = self._one_match(r'EnvTierMembership\s*=\s*"([^"]+)"', membership, "the gateway's EnvTierMembership")
        self.assertEqual(
            rendered,
            read,
            "the operator renders %r and the gateway reads %r: every person runs at "
            "read on an install whose Go suites are green" % (rendered, read),
        )
        self._one_match(r"Name:\s*a2aTierMembershipEnvVar,", a2a_manifests, "the operator's render of a2aTierMembershipEnvVar")
        self._one_match(r"os\.(?:Getenv|LookupEnv)\(EnvTierMembership\)", h.text("a2a_gateway_config"), "the gateway's read of EnvTierMembership")

    def test_C1_the_delegate_artifact_is_spelled_once(self) -> None:
        """The reserved artifact name crosses a module boundary in two places.

        `lib.ArtifactDelegate` is defined once in `a2a/lib/payload.go`
        (spec-a2a-payloads.md, "Reserved artifact names"); the worker-adapter
        publishes it and the gateway relay switches on it to route a
        session's delegate ask off the ordinary chat-rendering path. Both
        are meant to reference the constant rather than the literal
        `"delegate"`: a hand-spelled literal on either side compiles and
        passes every Go suite today, because a string literal that happens
        to equal a constant's value is indistinguishable from the constant at
        every call site -- and stops agreeing with it silently the day
        lib.ArtifactDelegate's value changes. `"delegated"` text sits beside
        both consumers (a chat-facing note on each one) and is excluded
        rather than mistaken for a reserved-name literal.
        """
        payload = h.text("a2a_payload")
        self.assertIn(
            'ArtifactDelegate = "delegate"',
            payload,
            "lib.ArtifactDelegate's definition moved or changed value; this test compared nothing",
        )
        for key, what in (
            ("a2a_worker_adapter", "the worker-adapter's publish site"),
            ("a2a_gateway_relay", "the gateway relay's switch"),
        ):
            src = h.text(key)
            self.assertIn("lib.ArtifactDelegate", src, f"{what} no longer references the shared constant")
            hand_spelled = re.sub(r'"delegated[^"]*"', "", src)
            self.assertNotIn(
                '"delegate"', hand_spelled,
                f"{what} spells the reserved artifact name by hand instead of through lib.ArtifactDelegate",
            )

    #: Every line of the delegation path naming a script (comments dropped,
    #: whitespace collapsed): the script child's own (#8282). Its rule
    #: tokens, the batch-of-one collapse carrying the entry's script, the
    #: script-run parent check, the entry's script handed to the route (so a
    #: scriptsOnly profile takes a script child alone), the card check and
    #: the one assignment of the checked script to the route. And the log
    #: lines that name a script child's script (#9080), on a refusal and on
    #: each mint, through scriptAttr, which branches only on whether there
    #: is a script to name.
    DELEGATION_SCRIPT_LINES = (
        'ruleDelegationScriptParent = "delegation.script-parent"',
        'ruleDelegationUnknownScript = "delegation.unknown-script"',
        'ruleDelegationScriptTarget = "delegation.script-target"',
        "req = lib.DelegateRequest{Addressee: e.Addressee, Text: e.Text, Script: e.Script, Parameters: e.Parameters}",
        "refuse(no.rule, no.notice, append(append([]any{}, no.extra...), scriptAttr(e.Script)...)...)",
        'log.Info("delegation minted", append([]any{"parent", taskID, "child", childID, "addressee", addressee}, '
        "scriptAttr(routeChildScript(route))...)...)",
        "func scriptAttr(script string) []any {",
        'if script == "" {',
        'return []any{"script", script}',
        'if e.Script != "" && (!profileParent || parent.TriggerScript == "") {',
        "return nil, refuseEntry(ruleDelegationScriptParent, noticeDelegationRefusedFor+noticeScriptChildParent)",
        "if route, err = g.profileRouteRunning(addressee, e.Parameters, tier, lib.SubmitKindChild, scopeChecked, e.Script, routed); err != nil {",
        'if e.Script != "" {',
        "if card, ok := g.profiles.lookup(route.Profile); !ok || !cardListsScript(card, e.Script) {",
        "return nil, refuseEntry(ruleDelegationUnknownScript, noticeDelegationRefusedFor+fmt.Sprintf(noticeUnknownScript, "
        'route.Profile, e.Script), "child", route.Profile)',
        "route.ChildScript = e.Script",
        'if route.ChildScript != "" {',
        "return nil, refuseEntry(ruleDelegationScriptTarget, noticeDelegationRefusedFor+fmt.Sprintf(noticeScriptNeedsCluster, "
        'route.Profile), "child", route.Profile)',
        "func cardListsScript(card lib.AgentCard, script string) bool {",
        "return slices.Contains(card.Scripts, script)",
        'log.Info("delegation minted", append([]any{"parent", taskID, "child", childID, "addressee", addressee, '
        '"batch", len(tasks)}, scriptAttr(routeChildScript(routes[i]))...)...)',
    )

    @staticmethod
    def _script_lines(key: str) -> list[str]:
        """The lines of a source naming a script, comments dropped and
        whitespace collapsed."""
        code = "\n".join(line.split("//", 1)[0] for line in h.text(key).splitlines())
        return [" ".join(line.split()) for line in code.splitlines() if re.search(r"(?i)script", line)]

    def test_C_the_gateways_delegation_checks_read_no_script(self) -> None:
        """A script run's model children meet the same checks as a prompt run's.

        A script run (an AgentSchedule's `spec.script`) is a trigger run whose
        task record is shaped like a prompt run's. The gateway takes its
        delegation on the same path, and no check of a model child (an entry
        with text) reads the parent's script: not the scope, exclusion,
        width, rounds, depth, tier or parent-scope rule. A branch keyed on
        the script (the trigger run's `Script`, the record's `TriggerRuns`, a
        script route) would give a script parent's model child a check a
        prompt parent's doesn't get, or skip one it does.

        The one thing a script run may ask that a prompt run may not is a
        script child (#8282): an entry naming a script, from a parent whose
        record names its run's script (TaskRef.TriggerScript), checked
        against the child's card and then carried to its grant. Those lines
        are listed in order (DELEGATION_SCRIPT_LINES), and every one of them is keyed
        on the entry's script, never on the parent's alone.

        A tripwire, not a proof: it reads the two files the delegation path
        lives in, with comments stripped, for any mention of a script beyond
        that list, the record's trigger runs or the authority's trigger. A
        branch behind a helper elsewhere, under a name that mentions none of
        them, gets past it; the Go test
        TestAScriptParentsDelegationMeetsTheChecksAPromptParentsDoes compares
        what a script parent's delegation of model children comes to with a
        prompt parent's.
        """
        # The exact lines, in order: a listed line repeated (a second
        # `if e.Script != "" {` whose body skips the checks) fails as an
        # unlisted one does.
        self.assertEqual(
            self._script_lines("a2a_gateway_delegation"), list(self.DELEGATION_SCRIPT_LINES),
            "delegation.go reads a script outside the script child's own lines, or repeats one: the "
            "delegation checks must not tell a script parent's model child from a prompt parent's",
        )
        self.assertEqual(
            self._script_lines("a2a_gateway_delegation_chain"), [],
            "delegation_chain.go reads a script: the chain and parent-scope rules must not tell a "
            "script child or a script parent from any other",
        )
        for key in ("a2a_gateway_delegation", "a2a_gateway_delegation_chain"):
            src = "\n".join(line.split("//", 1)[0] for line in h.text(key).splitlines())
            for pattern in (r"\bTriggerRuns\b", r"\.Trigger\b"):
                self.assertIsNone(
                    re.search(pattern, src),
                    f"{h.path_of(key).name} reads {pattern!r}: the delegation checks must not tell a script parent from a prompt parent",
                )

    def test_C_every_profile_parents_child_meets_the_parent_scope_rule(self) -> None:
        """No child is wider than its parent's target, script parent or not.

        `delegateEntryCheck` runs `profileChildRefusal` on every entry of a
        profile parent's request, before anything is minted.
        `profileChildRefusal` refuses a child whose scope `parentScopeHolds`
        doesn't hold, and `parentScopeHolds` holds only what the parent's
        scope path-contains (the install-scope parent aside, whose children
        the install's scope check already bounds). A fan-out from a scheduled
        run, whether a model turn or a script (#8282), rests on this rule.
        """
        entry = h.go_function_body(h.text("a2a_gateway_delegation"), "delegateEntryCheck")
        self.assertRegex(
            entry,
            r"if profileParent \{\s*if rule, notice := g\.profileChildRefusal\(rec, parent, route\); rule != \"\" \{",
            "delegateEntryCheck no longer runs profileChildRefusal on every profile parent's entry",
        )
        chain = h.text("a2a_gateway_delegation_chain")
        self.assertIn(
            "if !g.parentScopeHolds(capability.Scope(parent.Scope), route.Scope) {",
            h.go_function_body(chain, "profileChildRefusal"),
            "profileChildRefusal no longer refuses a child outside its parent's scope",
        )
        holds = h.go_function_body(chain, "parentScopeHolds")
        self.assertIn("return parent.Contains(child)", holds, "parentScopeHolds no longer holds a child to what its parent's scope contains")
        self.assertEqual(holds.count("return true"), 1, "parentScopeHolds holds a child in a case besides the install-scope parent")

    def test_C_a_canarys_stored_report_is_read_from_its_stream_and_held_to_its_schedule(self) -> None:
        """Another audit's stored envelope posts only as that audit's own canary's.

        A builtin run posts the newest envelope on its own trigger stream
        when the broker's writer stamp names this run's task
        (`envelopeNotTheRuns`, which `storedReportFor` checks before it reads
        the envelope's report). A canary of audit A runs on stream A-canary,
        and its envelope's `audit_id` stays A (#8623). So an `audit_id`
        other than the stream passes only for a shadow envelope whose
        `shadow_stream` is the stream, whose stream is its audit's name with
        the canary suffix, and whose stream the gateway's AgentSchedule
        watch holds as a built-in row with `dry_run` "true"; a watch not
        armed or not synced refuses. The store is read under the run's
        stream alone, never the audit the body names: so a canary posts only
        what its own stream holds. The gateway copies the operator's suffix
        and parameter name, two modules, so this compares the literals. The
        Go test TestAShadowCanarysStoredReportIsItsRunsOnlyFromItsOwnCanarySchedule
        drives each refusal.
        """
        src = h.text("a2a_gateway_report_store")
        read = _go_code(src, "storedReportFor")
        self.assertIn(
            "env, err := g.reportStore.latest(ctx, ref.TriggerStream)",
            read,
            "storedReportFor no longer reads the store under the run's own trigger stream",
        )
        self.assertEqual(read.count(".latest("), 1, "storedReportFor reads the store more than once, or not at all")
        # The ownership check comes before anything is taken from the
        # envelope: a run posts nothing from an envelope it didn't write.
        self.assertRegex(
            read,
            r"if why := g\.envelopeNotTheRuns\(env, ref\); why != \"\" \{[\s\S]*?return nil,[\s\S]*?\}[\s\S]*?"
            r"if why := envelopeReportUnusable\(env\); why != \"\" \{[\s\S]*?return nil, \"\"\s*\}[\s\S]*?out := &storedReport\{",
            "storedReportFor no longer checks that the run wrote the envelope, and that it carries a report, before posting it",
        )
        mismatch = _go_code(src, "envelopeNotTheRuns")
        self.assertRegex(
            mismatch,
            r"if env\.AuditID != ref\.TriggerStream \{\s*if !env\.Shadow \{\s*return \"another audit's envelope\"\s*\}\s*"
            r"if why := g\.shadowCanaryMismatch\(env, ref\); why != \"\" \{\s*return [^\n]*why\s*\}\s*\}",
            "envelopeNotTheRuns passes an envelope of another audit without shadowCanaryMismatch",
        )
        self.assertIn(
            "env.Writer != reportStoreWriterSchedule+ref.TriggerStream+\":\"+ref.ID",
            mismatch,
            "envelopeNotTheRuns no longer ties the envelope to this run's task on this run's stream",
        )
        canary = _go_code(src, "shadowCanaryMismatch")
        for check, what in (
            ("if env.ShadowStream != ref.TriggerStream {", "the shadow_stream must be the run's stream"),
            ('if env.AuditID == "" || ref.TriggerStream != env.AuditID+reportStoreCanarySuffix {',
             "the run's stream must be the audit's canary"),
            ("if g.schedules == nil || !g.schedules.synced() {", "no watch, or none synced, refuses"),
            ("sched, ok := g.schedules.get(ref.TriggerStream)\n\tif !ok {", "the canary's AgentSchedule must exist"),
            ("if !sched.Builtin {", "the canary's AgentSchedule must be a built-in"),
            ('if sched.Parameters[reportStoreDryRunParameter] != "true" {', "the canary's AgentSchedule must be a dry run"),
        ):
            self.assertIn(check, canary, f"shadowCanaryMismatch dropped a check: {what}")
        self.assertEqual(canary.count('return ""'), 1, "shadowCanaryMismatch passes a shadow envelope on another path")
        operator = h.text("operator_builtin_schedules")
        for gateway_const, operator_const in (
            ("reportStoreCanarySuffix", "builtinCanarySuffix"),
            ("reportStoreDryRunParameter", "builtinDryRunParameter"),
        ):
            ours = re.search(rf"\b{gateway_const}\s*=\s*(\"[^\"]*\")", src)
            theirs = re.search(rf"\bconst {operator_const} = (\"[^\"]*\")", operator)
            self.assertIsNotNone(ours, f"the gateway's {gateway_const} moved")
            self.assertIsNotNone(theirs, f"the operator's {operator_const} moved")
            self.assertEqual(ours.group(1), theirs.group(1), f"the gateway's {gateway_const} no longer matches the operator's {operator_const}")

    def test_C_triage_terms_are_the_operators(self) -> None:
        """A built-in row's triage terms come from the install, never from a writer.

        The `kubeagents.x-k8s.io/triage-terms` annotation names the profile,
        tier and caps of the triage a built-in's script runs may ask for
        (#10779). The operator renders it from its own table and puts it back
        when it differs (`builtinAnnotationsCurrent`, `setBuiltinAnnotations`),
        on a pass its schedule watch queues for that edit alone
        (`builtinAnnotationsChanged`, over `builtinOwnedAnnotations`), since an
        annotation bumps no generation.
        The builtin admission policy refuses anyone else's create carrying it
        and update adding, changing or removing it, on every AgentSchedule,
        and the chart ships that policy verbatim. The annotation is the format
        the gateway's `parseTriageTerms` reads, and both sides hold to one
        fixture.
        """
        builtin = h.REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_schedules.go"
        src = builtin.read_text(encoding="utf-8")
        self.assertIn('builtinTriageTermsAnnotation = "kubeagents.x-k8s.io/triage-terms"', src)
        current = _go_code(src, "builtinAnnotationsCurrent")
        self.assertIn(
            "return has && terms == row.TriageTerms.annotation()",
            current,
            "the operator no longer compares a row's triage-terms annotation byte for byte",
        )
        self.assertIn("return !has", current, "the operator no longer takes triage terms off a row without them")
        setter = _go_code(src, "setBuiltinAnnotations")
        self.assertIn("sched.Annotations[builtinTriageTermsAnnotation] = row.TriageTerms.annotation()", setter)
        self.assertIn("delete(sched.Annotations, builtinTriageTermsAnnotation)", setter)
        controller = (h.REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_controller.go").read_text(encoding="utf-8")
        self.assertRegex(
            controller,
            r"bld\.Owns\(&agentv1alpha1\.AgentSchedule\{\}, builder\.WithPredicates\(predicate\.Or\([^\n]*builtinAnnotationsChanged\(\)",
            "the PlatformAgent's schedule watch no longer queues a pass for a triage-terms edit",
        )
        changed = _go_code(src, "builtinAnnotationsChanged")
        self.assertIn("for _, key := range builtinOwnedAnnotations", changed, "builtinAnnotationsChanged no longer reads the owned annotations")
        self.assertIn("if was != is || wasSet != isSet", changed, "builtinAnnotationsChanged no longer passes every change to an owned annotation")
        owned = re.search(r"var builtinOwnedAnnotations = \[\]string\{([^}]*)\}", src)
        self.assertIsNotNone(owned, "builtinOwnedAnnotations is gone")
        self.assertIn("builtinTriageTermsAnnotation", owned.group(1), "a triage-terms edit no longer queues the operator's pass")

        source = h.REPO_ROOT / "k8s-operator" / "config" / "admission" / "agentschedule-builtin-policy.yaml"
        chart = h.REPO_ROOT / "charts" / "kube-agents" / "templates" / "agentschedule-builtin-admission-policy.yaml"
        # The chart's copy is a Helm template (`make chart-sync` writes it, `make chart-check`
        # holds it to the source), so it is checked as text; the source is parsed.
        chart_text = chart.read_text(encoding="utf-8")
        for line in ('expression: "variables.newTriageTerms == variables.oldTriageTerms"', "expression: \"'kubeagents.x-k8s.io/triage-terms'\""):
            self.assertIn(line, chart_text, f"the chart's builtin policy lacks: {line}")
        for path in (source,):
            docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]
            policy = next(d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy")
            spec = policy["spec"]
            self.assertEqual(
                sorted(spec["matchConstraints"]["resourceRules"][0]["operations"]),
                ["CREATE", "UPDATE"],
                f"{path.name}: the builtin policy no longer matches both create and update",
            )
            variables = {v["name"]: v["expression"] for v in spec["variables"]}
            self.assertEqual(variables.get("triageTermsKey"), "'kubeagents.x-k8s.io/triage-terms'", f"{path.name}: the triage-terms key moved")
            for name in ("newTriageTerms", "oldTriageTerms"):
                self.assertTrue(variables.get(name, "").rstrip().endswith(": null"), f"{path.name}: {name} no longer tells an absent annotation from an empty one")
            self.assertIn(
                "variables.newTriageTerms == variables.oldTriageTerms",
                [v["expression"] for v in spec["validations"]],
                f"{path.name}: the builtin policy no longer refuses a writer's triage-terms annotation",
            )

        gateway = h.REPO_ROOT / "a2a" / "gateway" / "triage_requests.go"
        self.assertIn("dec.DisallowUnknownFields()", _go_code(gateway.read_text(encoding="utf-8"), "parseTriageTerms"))
        fixture = json.loads((h.REPO_ROOT / "tests" / "conformance" / "fixtures" / "triage-terms-v1.json").read_text(encoding="utf-8"))
        self.assertTrue(fixture["valid"] and fixture["invalid"], "the shared triage-terms fixture is empty")
        for reader in (
            h.REPO_ROOT / "a2a" / "gateway" / "triage_terms_fixture_test.go",
            h.REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_triage_terms_test.go",
        ):
            self.assertIn("triage-terms-v1.json", reader.read_text(encoding="utf-8"), f"{reader.name} no longer reads the shared fixture")

    def test_C1_the_delegate_text_cap_is_spelled_once(self) -> None:
        """Both halves of the length check reference the one constant.

        The worker-adapter refuses an over-length delegate request before it
        reaches the bus (`validateDelegate`); the gateway ignores one that
        arrives anyway (`handleDelegateRequest`'s own comment: "the adapter
        holds the same cap", because the adapter's check is bypassable by
        anything that can reach the bus directly, so this is a second,
        independent line of defence rather than a redundant one). The
        gateway's half runs through `lib.ValidateDelegateRequest`, which
        caps the single task's text and every batch entry's (#5682). Both
        reach `lib.DelegateTextCap`; a hand-typed `16 * 1024` or `16384` on either
        side compiles, passes every Go suite today, and silently stops
        agreeing with lib.DelegateTextCap's definition the day someone edits
        only that constant.
        """
        payload = h.text("a2a_payload")
        self.assertIn(
            "DelegateTextCap = ",
            payload,
            "lib.DelegateTextCap's definition moved; this test compared nothing",
        )
        magic_number = re.compile(r"\b16\s*\*\s*1024\b|\b16384\b")
        # Scoped to the function that makes the check, and to its code
        # without comments (_go_code): elsewhere the wake's budget and some
        # comments name the constant too, and a comment inside a function
        # could name it beside a hand-spelled check.
        adapter = _go_code(h.text("a2a_worker_adapter_delegate"), "validateDelegate")
        self.assertIn("lib.DelegateTextCap", adapter, "the worker-adapter's validateDelegate no longer references the shared cap")
        self.assertNotRegex(adapter, magic_number, "the worker-adapter's validateDelegate hand-spells the delegate text cap")
        # The adapter's entry point takes one task or a batch: a single task
        # goes to validateDelegate, and so does every batch entry, with that
        # entry's own text. A batch past this loop is published unchecked.
        entry = _go_code(h.text("a2a_worker_adapter_delegate"), "validateDelegateFor")
        self.assertIn("return validateDelegate(req)", entry, "the worker-adapter no longer caps a single delegate request")
        self.assertRegex(
            entry,
            r"for\s+\w+,\s*(\w+)\s*:=\s*range\s+req\.Tasks\s*\{\s*if\s+why\s*:=\s*validateDelegate\(lib\.DelegateRequest\{[^}]*\bText:\s*\1\.Text\b[^}]*\}\);\s*why\s*!=\s*\"\"\s*\{\s*return\b",
            "the worker-adapter no longer refuses a batch whose entry's own text fails validateDelegate",
        )
        # Read without comments, and pinned to the refusal: a non-empty answer
        # is sent back to the caller and the request skipped, before publishing.
        adapter_code = re.sub(r"//[^\n]*", "", h.text("a2a_worker_adapter"))
        self.assertRegex(
            adapter_code,
            r"if\s+why\s*:=\s*validateDelegateFor\(ask\.req,[^)]*\);\s*why\s*!=\s*\"\"\s*\{\s*ask\.reply\s*<-[^\n]*\n\s*continue\b[\s\S]*?a\.publishDelegate\(ctx,\s*ask\.req\)",
            "the worker-adapter no longer refuses a delegate request validateDelegateFor refuses, before publishing it",
        )

        # The gateway's half is lib's shared validator, since a request may be
        # one task or a batch (#5682): handleDelegateRequest ignores any
        # request lib.ValidateDelegateRequest refuses, and the validator caps
        # the single task's text and every batch entry's. The call is a
        # disjunct of the malformed-request guard in its own right, straight
        # after !parsed and followed only by another || or the block: the
        # guard has other terms (a resumed batch's size check), and a call
        # ANDed with one of them would still read "ValidateDelegateRequest(req)
        # != nil" while checking only the requests that term selects.
        gateway = _go_code(h.text("a2a_gateway_delegation"), "handleDelegateRequest")
        # Followed only by `||` or the block: an `&&` after the call (a
        # condition on it) would validate only some requests and mint the rest.
        self.assertRegex(
            gateway,
            r"if\s+!parsed\s*\|\|\s*lib\.ValidateDelegateRequest\(req\)\s*!=\s*nil\s*(?:\|\||\{)",
            "the gateway's handleDelegateRequest no longer refuses every request lib.ValidateDelegateRequest refuses",
        )
        self.assertNotRegex(gateway, magic_number, "the gateway's handleDelegateRequest hand-spells the delegate text cap")

        # Each entry goes through validateDelegateEntry, which sends a model
        # child's text to validateDelegateText; a script child's entry takes
        # no text at all (test_A4_a_script_entry_carries_no_text).
        validate = _go_code(payload, "ValidateDelegateRequest")
        self.assertIn(
            "validateDelegateEntry(r.Text, r.Script)", validate,
            "lib.ValidateDelegateRequest no longer caps a single task's text",
        )
        self.assertRegex(
            validate,
            r"for\s+\w+,\s*(\w+)\s*:=\s*range\s+r\.Tasks\s*\{[^}]*validateDelegateEntry\(\1\.Text,\s*\1\.Script\)",
            "lib.ValidateDelegateRequest no longer caps every batch entry's text",
        )
        self.assertRegex(
            _go_code(payload, "validateDelegateEntry"),
            r"if\s+script\s*==\s*\"\"\s*\{\s*return\s+validateDelegateText\(text\)\s*\}",
            "lib's validateDelegateEntry no longer caps a model child's text",
        )
        text_check = _go_code(payload, "validateDelegateText")
        self.assertRegex(
            text_check,
            r"len\(text\)\s*>\s*DelegateTextCap\b",
            "lib's validateDelegateText no longer compares the text with DelegateTextCap",
        )
        self.assertNotRegex(text_check, magic_number, "lib's validateDelegateText hand-spells the delegate text cap")

    def test_C1_the_script_delegate_wire_is_spelled_once_across_go_and_python(self) -> None:
        """A script run's delegate socket speaks one wire from both ends.

        The worker serves the socket (a2a/worker-adapter/scriptdelegate.go)
        and a helper script talks to it through the Python client
        (agents/platform/scripts/delegate_client.py); the shape is spelled once
        in a2a/lib/scriptdelegate.go. Go and Python share no constant, so a
        rename on one side ships with both suites green: the client's wait goes
        out under a kind the worker refuses as unknown, its results read empty
        fields, or it looks for a socket under a name the worker never sets and
        every run fails closed with "no delegate socket". The worker reads the
        kind and sets both names through the shared constants, so the
        comparison here is about the strings that actually flow.
        """
        lib = h.text("a2a_lib_scriptdelegate")
        worker = h.text("a2a_worker_adapter_scriptdelegate")
        client = h.text("delegate_client_py")
        mcp = h.text("a2a_worker_adapter_mcp")
        go_kind = self._one_match(r'ScriptDelegateKindWait\s*=\s*"([^"]+)"', lib, "lib's wait kind")
        py_kind = self._one_match(r'(?m)^WAIT_KIND\s*=\s*"([^"]+)"', client, "the client's WAIT_KIND")
        self.assertEqual(go_kind, py_kind, "the client waits with kind %r and the worker takes %r" % (py_kind, go_kind))
        take = _go_code(worker, "take")
        self.assertIn("case lib.ScriptDelegateKindWait:", take, "the worker no longer reads the wait kind through lib's constant")
        self.assertNotIn('"%s"' % go_kind, take, "the worker hand-spells the wait kind")
        self.assertIn(
            "req.Kind == lib.ScriptDelegateKindWait",
            _go_code(worker, "serveScriptDelegateConn"),
            "the listener no longer lifts a wait's deadline by lib's constant",
        )
        wait = client.split("def wait(")[1].split("\ndef ")[0]
        self.assertRegex(wait, r'\{"kind":\s*WAIT_KIND\}', "the client's wait no longer sends WAIT_KIND under the kind key")

        def tags(struct: str) -> list[str]:
            body = lib.split("type %s struct {" % struct)[1].split("\n}")[0]
            return sorted(re.findall(r'`json:"(\w+)[,"]', body))

        self.assertEqual(["kind"], tags("ScriptDelegateRequest"), "lib.ScriptDelegateRequest's kind tag moved")
        for struct, want, reads in (
            ("ScriptDelegateReply", ["message", "ok", "results"], 'reply.get("%s"'),
            ("ScriptChildResult", ["entry", "state", "target", "text"], 'r.get("%s"'),
        ):
            self.assertEqual(want, tags(struct), "lib.%s's wire shape changed; this test compared nothing" % struct)
            for tag in want:
                with self.subTest(struct=struct, tag=tag):
                    self.assertIn(reads % tag, client, "the client no longer reads %s's %s" % (struct, tag))

        for py_name, go_value, go_name in (
            ("SOCKET_ENV", self._one_match(r'EnvDelegateSocket\s*=\s*"([^"]+)"', mcp, "the worker's EnvDelegateSocket"), "EnvDelegateSocket"),
            (
                "TARGETS_FILE_ENV",
                self._one_match(r'EnvScriptDelegateTargetsFile\s*=\s*"([^"]+)"', lib, "lib's EnvScriptDelegateTargetsFile"),
                "lib.EnvScriptDelegateTargetsFile",
            ),
        ):
            with self.subTest(env=py_name):
                py_value = self._one_match(r'(?m)^%s\s*=\s*"([^"]+)"' % py_name, client, "the client's " + py_name)
                self.assertEqual(go_value, py_value, "the client reads %s=%r and the worker sets %r" % (py_name, py_value, go_value))
                self.assertIn(go_name + '+"="+', _go_code(worker, "startScriptDelegate"), "the worker no longer sets %s by its constant" % go_name)

    def test_C1_the_delegate_tool_schema_names_agree_with_the_wire_shape(self) -> None:
        """The MCP tool schema and `lib.DelegateRequest` spell the same fields.

        The session's harness speaks MCP to the worker-adapter's own server,
        which answers `tools/list` with `delegateToolSchema` -- built from
        `map[string]any` literals (per turn, to name that turn's delegate
        targets), because that is what an MCP tool definition is on the
        wire, so it cannot reference `lib.DelegateRequest`'s json
        tags the way Go code can. The two are independent spellings of one
        shape: the model calls the tool using the schema's field names, the
        adapter decodes the call straight into `lib.DelegateRequest`
        (`callDelegate`'s `Arguments lib.DelegateRequest`), and a rename on
        either side with nothing on the other is a tool the model calls
        correctly by its own schema while the adapter quietly reads a field
        that was never sent -- an empty addressee or an empty text, refused
        downstream for a reason that looks like a model mistake.
        """
        payload = h.text("a2a_payload")
        struct = payload.split("type DelegateRequest struct {")[1].split("\n}")[0]
        # A tag's name runs to its first comma or quote: `json:"parameters,omitempty"`.
        all_tags = sorted(re.findall(r'`json:"(\w+)[,"]', struct))
        # Named in full, so a sixth field fails here rather than slipping past:
        # one task's four fields, and `tasks`, the batch (#5682). `script` is a
        # script child's (#8282), which only a script run's own client sends:
        # the model's tool never offers it, so it is in the struct and not in
        # the schema.
        self.assertEqual(
            ["addressee", "parameters", "script", "tasks", "text"],
            all_tags,
            "lib.DelegateRequest's wire shape changed; this test compared nothing",
        )
        entry_tags = [t for t in all_tags if t != "tasks"]
        task = payload.split("type DelegateTask struct {")[1].split("\n}")[0]
        self.assertEqual(
            entry_tags,
            sorted(re.findall(r'`json:"(\w+)[,"]', task)),
            "lib.DelegateTask's fields no longer match a single request's",
        )
        mcp = h.text("a2a_worker_adapter_mcp")
        schema = mcp.split("func delegateToolSchema(")[1].split("\n}\n")[0]
        # One task's properties are built once (entry) and used both at the
        # top and as each batch item's. A property opens its own line;
        # `additionalProperties` inside one doesn't.
        properties = sorted(re.findall(r'^\s*"(\w+)":\s*map\[string\]any\{"type": "(?:string|object)"', schema, re.M))
        self.assertNotIn(
            '"script"', schema,
            "the model's delegate tool offers a script; only a script run asks for a script child",
        )
        # text_file is the schema's one property beyond the wire's: the
        # delegate tool reads it into text before anything is forwarded
        # (A4's test_A4_a_delegate_calls_text_file_reads_only_the_task_directory),
        # so the call's own type is the wire's tags plus text_file. The call
        # still carries a script it is sent, so the adapter's refusal of a
        # script on the model's path sees it.
        self.assertEqual(
            sorted([t for t in entry_tags if t != "script"] + ["text_file"]),
            properties,
            "the tool schema's task properties no longer match lib.DelegateRequest's json tags and text_file",
        )
        call = h.text("a2a_worker_adapter_delegatetaskfile")
        for struct_name, wire_tags in (("delegateCall", all_tags), ("delegateCallTask", entry_tags)):
            body = call.split(f"type {struct_name} struct {{")[1].split("\n}")[0]
            self.assertEqual(
                sorted(wire_tags + ["text_file"]),
                sorted(re.findall(r'`json:"(\w+)[,"]', body)),
                f"{struct_name}'s fields are no longer lib.DelegateRequest's and text_file",
            )
        self.assertRegex(
            schema,
            r'props\["tasks"\]\s*=\s*map\[string\]any\{\s*"type":\s*"array"',
            "the tool schema no longer offers the batch under lib.DelegateRequest's `tasks` tag",
        )
        self.assertRegex(
            schema,
            r'"items":\s*map\[string\]any\{[^}]*"properties":\s*entry\(\)',
            "a batch item's properties are no longer one task's",
        )
        # `parameters` is optional on both sides: platform takes none, and the
        # wire struct's tag is omitempty. `text` is required of the request,
        # but the schema can't say "text or text_file", so it requires
        # neither and the adapter refuses a request with no text.
        required_block = re.search(r'required\s*:=\s*\[\]string\{([^}]*)\}', schema)
        self.assertIsNotNone(required_block, "delegateToolSchema's required list moved or changed shape")
        required = sorted(re.findall(r'"(\w+)"', required_block.group(1)))
        self.assertEqual(
            [t for t in entry_tags if t not in ("parameters", "text", "script")],
            required,
            "the tool schema's required list no longer matches lib.DelegateRequest's json tags",
        )
        self.assertIn('return "text is required"', h.text("a2a_worker_adapter_delegate"))

    def test_C1_the_worker_adapter_refuses_a_script_on_the_model_path(self) -> None:
        """A model's delegation names an agent and text, never a script.

        A delegate entry may name a script (#8282), which the gateway mints
        only for a script run's child. The worker adapter serves a delegation
        only for a model's turn, so it refuses a request naming a script
        before anything is published: the single shape, each batch entry
        (whose script is carried into the per-entry check), and a script
        beside a batch's tasks. The gateway refuses a script entry from any
        parent but a script run as well; this is the adapter's own layer.
        The Go test TestADelegateCallNamingAScriptIsRefusedAndPublishesNothing
        runs it through the socket.
        """
        src = "\n".join(line.split("//", 1)[0] for line in h.text("a2a_worker_adapter_delegate").splitlines())
        validate = " ".join(h.go_function_body(src, "validateDelegate").split())
        self.assertIn(
            'switch { case req.Script != "": return refuseDelegateScript', validate,
            "validateDelegate no longer refuses a request naming a script first",
        )
        batch = " ".join(h.go_function_body(src, "validateDelegateFor").split())
        self.assertIn(
            "validateDelegate(lib.DelegateRequest{Addressee: e.Addressee, Text: e.Text, Script: e.Script, Parameters: e.Parameters})",
            batch, "a batch entry's script no longer reaches the per-entry check",
        )
        self.assertIn(
            'req.Addressee != "" || req.Text != "" || req.Script != "" ||', batch,
            "a script beside a batch's tasks is no longer refused as a mixed shape",
        )

    def test_C1_the_reserved_bus_token_file_env_is_spelled_the_same_in_both_modules(
        self,
    ) -> None:
        """The contract the two tests above leave open, and the odd one out.

        A2A_BUS_TOKEN_FILE is not rendered by the operator and never has been:
        the client falls back to lib.BusTokenPath, which is where the kubelet
        projects the token, and the test above is what holds that path to the
        operator's. What the operator does with this name instead is REFUSE
        it -- SensitiveEnvVars for a spec.deployment.env entry, and
        buildPodTemplateSpec's own drop for an AgentPlugin's spec.env, which
        is one layer further out than the webhook looks.

        So the failure a drift produces here is not a client that cannot
        connect. It is a reservation over a name nothing reads: the operator
        goes on refusing A2A_BUS_TOKEN_FILE while the client consults
        A2A_BUS_TOKEN_PATH, and an AgentPlugin -- model-authored content
        reaches the container this variable belongs to -- sets the name that
        is actually read. a2a/cmd/a2a/main.go's connect() prefers an
        explicitly set value over the projection with NO fallback, so the
        container then presents whatever file the plugin named. The blast
        radius is denial rather than escalation, because every other token in
        reach is minted for somebody else's audience and the bus refuses it at
        connect -- but a control that can be silently pointed at the wrong
        name is not a control, and the reason it is a security assertion is
        that nothing fails: the operator's own tests stay green on both sides
        of the drift, because no test binary links both modules.

        Read as source for the same reason its two siblings are. The Go
        constant in the operator is the one the comparison is about, so the
        drop site is checked for the constant rather than for the literal:
        a2aBusTokenFileEnv is what this test pinned, and a hand-spelled
        "A2A_BUS_TOKEN_FILE" beside it would be a second spelling this test
        does not police.
        """
        operator = h.text("a2a_identities")
        library = h.text("a2a_bus_credentials")
        cli = h.text("a2a_cli_main")

        operator_env = re.findall(r'a2aBusTokenFileEnv\s*=\s*"([^"]+)"', operator)
        library_env = re.findall(r'EnvBusTokenFile\s*=\s*"([^"]+)"', library)

        # Anti-vacuity, both halves: a regex that stops matching returns [],
        # and every comparison below would hold over nothing.
        self.assertEqual(
            len(operator_env),
            1,
            "a2aBusTokenFileEnv is not a single string constant in the "
            "operator's identities file; this test compared nothing",
        )
        self.assertEqual(
            len(library_env),
            1,
            "EnvBusTokenFile is not a single string constant in "
            "a2a/lib/credentials.go; this test compared nothing",
        )

        self.assertEqual(
            operator_env[0],
            library_env[0],
            "the operator reserves %r and the a2a client reads %r: the "
            "reservation covers a name nothing consults, and an AgentPlugin's "
            "spec.env -- the only CR-authored env that reaches this container, "
            "since safeSandboxEnvOverrides allowlists spec.deployment.env away "
            "-- can set the one that decides which file this container presents "
            "as its bearer token" % (operator_env[0], library_env[0]),
        )
        self.assertEqual(
            operator_env[0],
            self.BUS_TOKEN_FILE_ENV,
            "the bus token-file env var was renamed; every install keeps the "
            "old name reserved until its operator is upgraded, and the new "
            "one is unreserved on the installs that matter",
        )

        # The client half actually consults it, by the constant rather than by
        # a literal of its own. Agreeing constants prove nothing if connect()
        # reads the environment by some other name.
        self.assertIn(
            "lib.EnvBusTokenFile",
            h.go_function_body(cli, "connect"),
            "the a2a CLI's connect() no longer reads lib.EnvBusTokenFile, so "
            "the name the operator reserves is not the name the client "
            "resolves its bearer token from",
        )

        # And the operator half reserves it by that constant. The plugin-env
        # drop is the layer the webhook does not reach, so it is the one worth
        # pinning to the identifier this test compared.
        self.assertIn(
            "a2aBusTokenFileEnv",
            _go_code(h.text("manifests_go"), "buildPodTemplateSpec"),
            "buildPodTemplateSpec no longer drops a plugin-supplied "
            "a2aBusTokenFileEnv by that constant; the name this test compared "
            "across the module boundary is not the name the operator refuses",
        )

    def test_C1_the_rendered_bridge_is_not_the_agent_principal(self) -> None:
        """The operator renders the bridge from the agent container, and the
        copy is where the A5 split could be undone without a grant changing.

        The pod's ServiceAccount resolves to the `agent` principal at the
        callout, so a bridge holding the projected bus token would be a second
        workload wearing the agent's identity; and the agent's `A2A_BUS_USER`
        names that principal's inbox, which the bridge's grants do not cover.
        The bridge is the static `bridge` principal, with the password from its
        own Secret key. This reads the three places the render decides that:
        the mount filter, the dropped env names, and the env it adds.
        """
        src = h.text("a2a_bridge_render")
        build = h.go_function_body(src, "buildA2ABridgeContainer")
        self.assertIn(
            "!a2aIsBusTokenMount(m)",
            build,
            "the rendered bridge copies the agent's mounts without dropping the "
            "bus token; it would authenticate as the agent principal",
        )
        dropped = src[src.index("var a2aBridgeDroppedAgentEnv"):]
        dropped = dropped[: dropped.index("\n}")]
        self.assertIn(
            "a2aBusUserEnv:",
            dropped,
            "the rendered bridge inherits the agent's A2A_BUS_USER, the agent "
            "principal's name and inbox",
        )
        own = h.go_function_body(src, "a2aBridgeOwnEnv")
        self.assertIn("a2aBridgePasswordKey", own, "the rendered bridge is not given the static bridge principal's password")
        self.assertNotIn("a2aBusToken", own, "the rendered bridge's own env names the bus token")

    # The fourth cross-module literal: the operator renders the static
    # principal names into the callout under this name, and the callout reads
    # it back to refuse narrowed pods named after them.
    RESERVED_PRINCIPALS_ENV = "A2A_RESERVED_PRINCIPALS"

    def test_C1_the_callouts_reserved_principals_env_is_spelled_the_same_in_both_modules(
        self,
    ) -> None:
        """The operator writes the static principal list; the callout reads it.

        The callout refuses a narrowed pod named after a static nats.conf user,
        and it learns those names only from this variable: they are in no
        identity map, and the callout does not read nats.conf. Two Go modules,
        no shared package, so each holds its own literal.

        A drift is loud rather than silent, because the callout refuses to
        start without the variable. But both Go suites stay green through a
        rename on one side, and the failure lands at the next operator
        upgrade: the new callout pods exit, never go Ready, and the rollout
        stalls on every install.
        """
        operator = h.text("operator_a2a_callout")
        callout = h.text("a2a_callout_main")

        operator_env = re.findall(r'a2aCalloutReservedPrincipalsEnvVar\s*=\s*"([^"]+)"', operator)
        callout_env = re.findall(r'envReservedPrincipals\s*=\s*"([^"]+)"', callout)

        # Anti-vacuity, both halves.
        self.assertEqual(
            len(operator_env),
            1,
            "a2aCalloutReservedPrincipalsEnvVar is not a single string constant "
            "in platformagent_a2a_callout.go; this test compared nothing",
        )
        self.assertEqual(
            len(callout_env),
            1,
            "envReservedPrincipals is not a single string constant in "
            "a2a/cmd/authcallout/main.go; this test compared nothing",
        )

        self.assertEqual(
            operator_env[0],
            callout_env[0],
            "the operator renders %r and the callout reads %r: the callout "
            "refuses to start, and the next operator upgrade stalls the callout "
            "rollout on every install" % (operator_env[0], callout_env[0]),
        )
        self.assertEqual(
            operator_env[0],
            self.RESERVED_PRINCIPALS_ENV,
            "the reserved principals env var was renamed; a callout image and "
            "an operator from either side of the rename cannot run together",
        )

        # Both halves use the constant this test compared.
        self.assertIn(
            "os.LookupEnv(envReservedPrincipals)",
            _go_code(callout, "run"),
            "the callout's run() no longer reads envReservedPrincipals, so the "
            "name compared here is not the name the callout resolves",
        )
        self.assertIn(
            "Name: a2aCalloutReservedPrincipalsEnvVar",
            _go_code(operator, "buildA2ACalloutDeployment"),
            "buildA2ACalloutDeployment no longer renders "
            "a2aCalloutReservedPrincipalsEnvVar by that constant, so the name "
            "compared here is not the name the operator writes",
        )

    # The fifth: the fixed-name addressees, rendered by the operator from the
    # constant the bridge's grants name and read back by the callout to refuse
    # a narrowed pod named after one.
    RESERVED_ADDRESSEES_ENV = "A2A_RESERVED_ADDRESSEES"

    def test_C1_the_callouts_reserved_addressees_env_is_spelled_the_same_in_both_modules(
        self,
    ) -> None:
        """The operator writes the fixed-name addressee list; the callout reads it.

        The callout refuses a narrowed pod named after an addressee whose task
        subjects a static grant already names (the bridge's `platform`), and
        it learns those names only from this variable. Two Go modules, no
        shared package, so each holds its own literal.

        The same failure shape as the reserved principals above: the callout
        refuses to start without the variable, both Go suites stay green
        through a rename on one side, and the next operator upgrade stalls the
        callout rollout on every install.
        """
        operator = h.text("operator_a2a_callout")
        callout = h.text("a2a_callout_main")

        operator_env = re.findall(r'a2aCalloutReservedAddresseesEnvVar\s*=\s*"([^"]+)"', operator)
        callout_env = re.findall(r'envReservedAddressees\s*=\s*"([^"]+)"', callout)

        # Anti-vacuity, both halves.
        self.assertEqual(
            len(operator_env),
            1,
            "a2aCalloutReservedAddresseesEnvVar is not a single string constant "
            "in platformagent_a2a_callout.go; this test compared nothing",
        )
        self.assertEqual(
            len(callout_env),
            1,
            "envReservedAddressees is not a single string constant in "
            "a2a/cmd/authcallout/main.go; this test compared nothing",
        )

        self.assertEqual(
            operator_env[0],
            callout_env[0],
            "the operator renders %r and the callout reads %r: the callout "
            "refuses to start, and the next operator upgrade stalls the callout "
            "rollout on every install" % (operator_env[0], callout_env[0]),
        )
        self.assertEqual(
            operator_env[0],
            self.RESERVED_ADDRESSEES_ENV,
            "the reserved addressees env var was renamed; a callout image and "
            "an operator from either side of the rename cannot run together",
        )

        # Both halves use the constant this test compared.
        self.assertIn(
            "os.LookupEnv(envReservedAddressees)",
            _go_code(callout, "run"),
            "the callout's run() no longer reads envReservedAddressees, so the "
            "name compared here is not the name the callout resolves",
        )
        self.assertIn(
            "Name: a2aCalloutReservedAddresseesEnvVar",
            _go_code(operator, "buildA2ACalloutDeployment"),
            "buildA2ACalloutDeployment no longer renders "
            "a2aCalloutReservedAddresseesEnvVar by that constant, so the name "
            "compared here is not the name the operator writes",
        )

    def test_C1_the_agent_principal_carries_no_static_bus_password(self) -> None:
        """The other half of the same change, and what it was for.

        `worker` was one password shared by the agent container and the Hermes
        bridge sidecar beside it, so either workload could do the other's job:
        the CLI's blackboard reads and the bridge's task-plane execution were
        one grant set. Retiring it split the credential in two, and the agent
        half became a callout principal with no password at all.

        A regression here is not subtle to describe and is easy to make: the
        operator renders the bus env itself and keeps those names out of
        AgentPlugin env, and restoring a
        `NATS_PASSWORD` SecretKeyRef beside the token would put a static
        credential back on the container that runs model-authored prompts --
        and back into `/proc/<pid>/environ` reach of every other container in
        the pod, which is what the operator's shared-process-namespace test
        argues about.

        What this reads is the identity list, not a rendered container: no
        principal the agent's ServiceAccount resolves to carries a Secret key,
        so there is no password for the operator to render. The container's own
        env is asserted one module over, by
        `TestPluginCannotOverrideBusEnv`, which pins `NATS_PASSWORD` absent
        from the agent container.
        """
        operator = h.text("a2a_identities")

        self.assertIn(
            "a2aBridgeUser",
            operator,
            "the bridge principal is gone from the operator's identities file; "
            "this test's premise about a two-way split no longer holds",
        )
        # Two spellings, in the two files that can carry them. The identity
        # list never held the literal -- it named the key through
        # `a2aWorkerPasswordKey`, and the constant is declared one file over,
        # so asserting the string's absence from this text guarded nothing a
        # regression would touch.
        self.assertNotIn(
            "a2aWorkerPasswordKey",
            operator,
            "the retired worker credential's Secret key is named again in the "
            "operator's identity list",
        )
        self.assertNotIn(
            '"worker-password"',
            h.text("a2a_jetstream_grants"),
            "the retired worker credential's Secret key is declared again in "
            "the operator's A2A manifests; a2aCredsKeys would mint a password "
            "that nothing authenticates with",
        )

        # The split's shape, read off the two constructors. A callout principal
        # is keyed on a ServiceAccount and holds no Secret key; a static one is
        # the reverse. An identity that grew the other field is a principal
        # authenticated two ways, which is the thing `auth_users` and the
        # callout must never both answer for.
        agent = _go_code(operator, "agentIdentity")
        bridge = _go_code(operator, "bridgeIdentity")
        self.assertTrue(
            agent.strip() and bridge.strip(),
            "agentIdentity or bridgeIdentity is gone from the operator's "
            "identities file; this test read empty bodies and asserted nothing",
        )
        self.assertIn(
            "serviceAccount:",
            agent,
            "the agent principal names no ServiceAccount, so the callout "
            "cannot key on it and the agent container has no way to "
            "authenticate by token",
        )
        self.assertNotIn(
            "credsKey:",
            agent,
            "the agent principal carries a Secret key, so the operator mints a "
            "static password for a principal the callout also answers for",
        )
        self.assertIn(
            "credsKey:",
            bridge,
            "the bridge principal carries no Secret key; the sidecar has no "
            "credential to present and cannot use a token, because it shares "
            "the agent pod's ServiceAccount",
        )
        self.assertNotIn(
            "serviceAccount:",
            bridge,
            "the bridge principal is keyed on a ServiceAccount -- the one it "
            "shares with the agent container, so both would resolve to one map "
            "entry holding the union of their grants, which is `worker` rebuilt",
        )

    def test_C1_the_passwordless_postgres_guard_answers_to_its_own_values_alone(self) -> None:
        """No value set for the gateway's sake unguards the Hindsight database.

        hindsight-postgresql takes no password; its NetworkPolicy, which admits
        the hindsight-api pod on 5432 and nobody else, is the whole of its
        access control. The chart renders that policy and hindsight-api's
        under separate guards because a bring-your-own gateway install has to
        widen or drop the api policy, and one boolean over both would take the
        database guard along with it. The refusal asserted: the guard on this
        policy is built from hindsight.networkPolicy and
        hindsight.postgresql.networkPolicy.enabled and nothing else -- not
        litellm.enabled, not the api toggle, not additionalEgress -- and the
        block it opens holds the policy that admits only the api component, so
        no other peer is rendered into it.

        The template carries multi-line Helm comments, which helm_documents()
        cannot read, so the policy's block is sliced out by its guard and
        stripped of directive lines the way tests/test_hindsight_network_policy.py
        does; that file holds the rendered-output tests behind a helm binary.
        """
        template = h.text("chart_hindsight")
        umbrella = self._one_match(
            r"\{\{-\s*\$hindsightNetworkPolicy\s*:=\s*(.+?)\s*\}\}", template, "the umbrella definition"
        )
        self.assertEqual(".Values.hindsight.networkPolicy", umbrella)
        guard = self._one_match(
            r"\{\{-\s*\$postgresqlNetworkPolicy\s*:=\s*(.+?)\s*\}\}", template, "the postgres guard definition"
        )
        self.assertEqual(
            "and $hindsightNetworkPolicy .Values.hindsight.postgresql.networkPolicy.enabled",
            guard,
            "the postgres guard reads a value set for another component's sake",
        )
        block = self._one_match(
            r"(?s)\{\{-\s*if \$postgresqlNetworkPolicy\s*\}\}\n(.*?)\n\{\{-\s*end\s*\}\}",
            template,
            "the postgres policy block",
        )
        body = "\n".join(line for line in block.splitlines() if "{{" not in line)
        documents = [d for d in yaml.safe_load_all(body) if isinstance(d, dict)]
        self.assertEqual(["hindsight-postgresql"], [d["metadata"]["name"] for d in documents])
        (policy,) = documents
        self.assertEqual("NetworkPolicy", policy["kind"])
        spec = policy["spec"]
        self.assertIn("Ingress", spec["policyTypes"])
        self.assertTrue(spec["ingress"], "the policy admits no peer at all; the invariant is exactly one peer, not none")
        for rule in spec["ingress"]:
            self.assertEqual([{"port": 5432, "protocol": "TCP"}], rule["ports"])
            for peer in rule["from"]:
                self.assertEqual(
                    {
                        "podSelector": {
                            "matchLabels": {
                                "app.kubernetes.io/name": "hindsight",
                                "app.kubernetes.io/component": "api",
                            }
                        }
                    },
                    peer,
                    "a peer other than the hindsight-api pod reaches the passwordless database",
                )

    # The web console and its ingress gateway setting (webConsole.gateway).
    # The names are the chart's for the harness release; the hosts and
    # namespaces are two of each, so a `range` that renders one is seen.
    _WEB_CONSOLE_NAME = "kube-agents-web-console"
    _WEB_CONSOLE_CONTAINER = "web-console"
    _WEB_CONSOLE_PORT = 8080
    _WEB_CONSOLE_HOSTS_ENV = "GATEWAY_HOSTS"
    _WEB_CONSOLE_GATEWAY_ENV_PREFIX = "GATEWAY_"
    _WEB_CONSOLE_INGRESS_LABEL = {"kubeagents.x-k8s.io/console-ingress": "true"}
    _WEB_CONSOLE_NAMESPACE_LABEL = "kubernetes.io/metadata.name"
    _WEB_CONSOLE_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
    _WEB_CONSOLE_UNGUARDED_ROUTES = {"GET /healthz", "GET /healthz/gateway"}
    _WEB_CONSOLE_CLOSED_SETS = ("webConsole.enabled=true",)
    _WEB_CONSOLE_HOSTS = ("console.agents.internal.example", "console-next.agents.internal.example")
    _WEB_CONSOLE_PEER_NAMESPACES = ("istio-ingress", "istio-ingress-next")
    _WEB_CONSOLE_OPEN_SETS = (
        *_WEB_CONSOLE_CLOSED_SETS,
        *(f"webConsole.gateway.hosts[{i}]={host}" for i, host in enumerate(_WEB_CONSOLE_HOSTS)),
        *(
            f"webConsole.gateway.ingressFrom[{i}].namespace={namespace}"
            for i, namespace in enumerate(_WEB_CONSOLE_PEER_NAMESPACES)
        ),
        "webConsole.gateway.gatewayAuthenticates=true",
    )

    def _web_console_render(self, sets: tuple) -> tuple:
        """The console's Deployment, Service and NetworkPolicy in a render, its
        container's env by name, and the render's (kind, name) pairs.

        Also holds what both forms owe: the Service is ClusterIP, the console
        listens on one port, and the console's own NetworkPolicy is the only
        one in the chart that selects its pod, so no second policy admits a
        peer the first refuses.
        """
        documents = h.helm_rendered(*sets)

        def named(kind: str) -> dict:
            found = [d for d in h.objects_of_kind(documents, kind) if d["metadata"]["name"] == self._WEB_CONSOLE_NAME]
            self.assertEqual(len(found), 1, f"the render holds no single {kind} named {self._WEB_CONSOLE_NAME}")
            return found[0]

        deployment, service, policy = named("Deployment"), named("Service"), named("NetworkPolicy")
        self.assertEqual("ClusterIP", service["spec"].get("type"), "the console's Service is published past the cluster")
        pod_labels = deployment["spec"]["template"]["metadata"].get("labels") or {}
        self.assertTrue(pod_labels, "the console's pod carries no label, so no selector can be checked")
        selecting = []
        for candidate in h.objects_of_kind(documents, "NetworkPolicy"):
            selector = candidate["spec"].get("podSelector") or {}
            self.assertLessEqual(set(selector), {"matchLabels"}, "a policy's podSelector is not plain matchLabels")
            required = selector.get("matchLabels") or {}
            if all(pod_labels.get(key) == value for key, value in required.items()):
                selecting.append(candidate["metadata"]["name"])
        self.assertEqual(
            [self._WEB_CONSOLE_NAME], selecting,
            "the console's own policy does not select its pod, or a second policy does and can admit a peer",
        )
        self.assertIn("Ingress", policy["spec"].get("policyTypes") or [], "the console's policy governs no ingress")
        containers = [c for c in h.containers_of(deployment) if c["name"] == self._WEB_CONSOLE_CONTAINER]
        self.assertEqual(len(containers), 1, "the console's Deployment holds no single console container")
        self.assertEqual(
            [self._WEB_CONSOLE_PORT], [p["containerPort"] for p in containers[0].get("ports") or []],
            "the console listens on a port the policy's rule does not name",
        )
        env = {e["name"]: e for e in containers[0].get("env") or []}
        kinds = sorted((d.get("kind"), d["metadata"]["name"]) for d in documents)
        return policy, env, kinds

    def test_C1_the_web_console_admits_no_pod_and_lists_no_host_without_the_gateway_setting(self) -> None:
        """An install that does not set webConsole.gateway keeps the console
        port-forward only.

        The console holds the agent's API key and has no login. Its policy
        admits no pod, so a port-forward, which enters from the node, is the
        only way to its port; and its Deployment carries no GATEWAY_ env, so
        the binary lists no host and answers loopback names alone (the next
        row but one holds the binary to that). The refusal asserted: the
        default render's policy has an empty ingress list, and no env that
        opens the binary to another host.
        """
        policy, env, _ = self._web_console_render(self._WEB_CONSOLE_CLOSED_SETS)
        self.assertIn("ingress", policy["spec"], "the policy states no ingress list; the closed form is an empty one")
        self.assertEqual([], policy["spec"]["ingress"], "the console admits a pod on an install that set no ingress gateway")
        opened = sorted(name for name in env if name.startswith(self._WEB_CONSOLE_GATEWAY_ENV_PREFIX))
        self.assertEqual([], opened, "the console is handed ingress gateway settings on an install that set none")

    def test_C1_the_web_console_gateway_setting_admits_exactly_the_peers_and_hosts_set(self) -> None:
        """webConsole.gateway opens the console to the pods and hosts it names
        and to nothing else.

        For a pod the policy admits, the policy is the only control unless the
        install also sets identityToken: a program in a pod writes any Host it
        likes. So the rule is held to its exact form. One rule; one peer per
        named namespace, each with both selectors, the namespace by the name
        the API server sets and the pod by the label kube-agents fixes; the
        console's port alone. A peer with one selector is a whole namespace or
        the labelled pods of every namespace, and a rule with no port is every
        port. The hosts the binary is handed are the ones set, and the setting
        adds no object to the render: no Service, no route, no second policy.
        """
        policy, env, kinds = self._web_console_render(self._WEB_CONSOLE_OPEN_SETS)
        _, _, closed_kinds = self._web_console_render(self._WEB_CONSOLE_CLOSED_SETS)
        self.assertEqual(
            [{
                "from": [
                    {
                        "namespaceSelector": {"matchLabels": {self._WEB_CONSOLE_NAMESPACE_LABEL: namespace}},
                        "podSelector": {"matchLabels": self._WEB_CONSOLE_INGRESS_LABEL},
                    }
                    for namespace in self._WEB_CONSOLE_PEER_NAMESPACES
                ],
                "ports": [{"protocol": "TCP", "port": self._WEB_CONSOLE_PORT}],
            }],
            policy["spec"].get("ingress"),
            "the console's policy admits something other than the labelled pods of the named namespaces on its port",
        )
        opened = {name: e.get("value") for name, e in env.items() if name.startswith(self._WEB_CONSOLE_GATEWAY_ENV_PREFIX)}
        self.assertEqual(
            {self._WEB_CONSOLE_HOSTS_ENV: ",".join(self._WEB_CONSOLE_HOSTS)}, opened,
            "the console is handed hosts other than the ones set, or a setting the install did not write",
        )
        self.assertEqual(closed_kinds, kinds, "the setting adds or removes an object; it changes the console's own three only")

    def test_C1_the_web_console_binary_answers_loopback_hosts_alone_with_no_host_listed(self) -> None:
        """With no host listed the console answers localhost, 127.0.0.1 and ::1,
        and every route but the two health checks takes that check.

        The binary half of the closed default. A page on a rebinding DNS name
        reaches a forwarded port with its own name in Host, and is refused
        because that name is not loopback. The refusal asserted: the loopback
        set is those three; requireLocalHost refuses a Host outside it before
        the handler runs, and leaves that path only when hosts are listed;
        hosts are listed only from the env the chart renders under the
        setting, and an empty value lists none; and no route but the health
        checks is registered outside requireLocalHost. This suite runs no Go:
        a2a/cmd/web-console/main_test.go holds the behaviour.
        """
        main = h.text("web_console_main_go")
        gateway = h.text("web_console_gateway_go")
        literal = self._one_match(r"loopbackHosts = map\[string\]bool\{([^}]*)\}", main, "the loopback host set")
        self.assertEqual(
            self._WEB_CONSOLE_LOOPBACK_HOSTS, set(re.findall(r'"([^"]+)":\s*true', literal)),
            "the console answers a name that is not loopback on every install",
        )
        self.assertEqual(
            len(self._WEB_CONSOLE_LOOPBACK_HOSTS), len([entry for entry in literal.split(",") if entry.strip()]),
            "the loopback host set holds an entry this row did not read",
        )

        check = _go_code(main, "requireLocalHost")
        listed = check.find("if len(s.cfg.GatewayHosts) > 0 {")
        refusal = check.find("if !loopbackHosts[hostOnly(r.Host)] {")
        served = check.rfind("next.ServeHTTP(w, r)")
        self.assertTrue(
            -1 < listed < refusal < served,
            "requireLocalHost no longer refuses a Host that is not loopback before it serves, "
            "or leaves the loopback check on some condition other than hosts being listed",
        )
        self.assertRegex(
            check[listed:refusal], r"^if len\(s\.cfg\.GatewayHosts\) > 0 \{\s*s\.serveGateway\(w, r, next\)\s*return\s*\}\s*$",
            "with hosts listed requireLocalHost does something other than hand the request to serveGateway",
        )
        self.assertRegex(
            check[refusal:served], r"^if !loopbackHosts\[hostOnly\(r\.Host\)\] \{\s*writeError\(w, http\.StatusForbidden,[^}]*return\s*\}\s*$",
            "a Host that is not loopback is no longer answered 403 and nothing else",
        )

        self.assertEqual(
            ["cfg.GatewayHosts = gatewayHosts"], re.findall(r"[\w.]*GatewayHosts\s*=[^=\n][^\n]*", re.sub(r"//[^\n]*", "", main)),
            "the host list is assigned somewhere other than once, at start",
        )
        self.assertIn("gatewayHosts, err := parseGatewayHosts(os.Getenv(envGatewayHosts))", main,
                      "the host list is read from somewhere other than the env the chart renders")
        self.assertEqual(
            self._WEB_CONSOLE_HOSTS_ENV,
            self._one_match(r'envGatewayHosts\s*=\s*"([^"]+)"', gateway, "the host list's env name"),
            "the binary reads its host list from an env the closed-default row does not look for",
        )
        self.assertRegex(
            _go_code(gateway, "parseGatewayHosts"), r"if len\(entries\) == 0 \{\s*return nil, nil\s*\}",
            "an empty host list no longer lists no host",
        )

        registrations = re.findall(r'mux\.Handle(?:Func)?\("([^"]+)",([^\n]*)', _go_code(main, "routes"))
        self.assertGreater(len(registrations), len(self._WEB_CONSOLE_UNGUARDED_ROUTES), "the route table failed to parse")
        unguarded = {route for route, handler in registrations if not handler.lstrip().startswith("s.requireLocalHost(")}
        self.assertEqual(self._WEB_CONSOLE_UNGUARDED_ROUTES, unguarded, "a route other than the health checks skips the Host check")

    def test_C1_the_web_console_binary_answers_each_address_on_its_own_kind_of_connection(self) -> None:
        """With hosts listed, a listed host is answered from the pod network
        alone and a loopback name from a port-forward alone.

        The peer-address rule, which keeps an opened port from being used
        under a loopback name: an ingress gateway that rewrites Host to
        localhost, or an admitted pod that sends it, is refused, and a
        port-forward cannot use the ingress gateway's name. The refusal
        asserted, on serveGateway's three branches in order: a loopback name
        off a loopback peer is refused before the handler; a listed host on a
        loopback peer is refused before anything else; every other Host is
        refused. The peer is the connection's address and no header, loopback
        means 127.0.0.1 or ::1 and not the rest of 127/8, and a listed host is
        the whole Host value. This suite runs no Go:
        a2a/cmd/web-console/gateway_test.go holds the behaviour.
        """
        gateway = h.text("web_console_gateway_go")
        serve = _go_code(gateway, "serveGateway")
        self.assertIn("fromLoopback := loopbackPeer(r.RemoteAddr)", serve, "the peer is read from something other than the connection")
        self.assertEqual(1, serve.count("fromLoopback :="), "the peer verdict is computed twice")
        self.assertNotIn("fromLoopback =", serve.replace("fromLoopback :=", ""), "the peer verdict is reassigned")
        branches = re.split(r"\n\tcase |\n\tdefault:", serve)
        self.assertEqual(len(branches), 4, "serveGateway is no longer a switch of two cases and a default")
        _, loopback_name, listed_host, other = branches

        self.assertTrue(loopback_name.startswith("loopbackHosts[hostOnly(r.Host)]:\n"), "the first branch is not the loopback names'")
        self.assertRegex(
            loopback_name,
            r"^[^\n]*\n\s*if !fromLoopback \{\s*s\.refuseGateway\([^}]*return\s*\}\s*next\.ServeHTTP\(w, r\)\s*$",
            "a loopback name is served to a peer that is not a port-forward",
        )
        self.assertTrue(listed_host.startswith("s.listedHost(r.Host):\n"), "the second branch is not the listed hosts'")
        self.assertRegex(
            listed_host,
            r"^[^\n]*\n\s*w\.Header\(\)\.Set\(headerHSTS, hstsOneDay\)\s*if fromLoopback \{\s*s\.refuseGateway\([^}]*return\s*\}",
            "a listed host is served on a loopback connection, or checked for it after something else",
        )
        self.assertRegex(
            other, r"^\s*s\.refuseGateway\(w, r, \"host_not_allowed\"[^}]*\}\s*\}\s*$",
            "a Host that is neither loopback nor listed is not refused outright",
        )
        self.assertEqual(
            "return s.cfg.GatewayHosts[strings.ToLower(host)]",
            self._one_match(r"\{\s*(return [^\n]*)\s*\}", _go_code(gateway, "listedHost"), "listedHost's one statement"),
            "a listed host is matched on something other than the whole Host value",
        )
        peer = _go_code(gateway, "loopbackPeer")
        self.assertEqual(
            ["false", "v4.String() == loopbackPeerV4", "ip.String() == loopbackPeerV6"],
            re.findall(r"return ([^\n]+)", peer),
            "a peer other than the two loopback addresses counts as a port-forward",
        )
        for const, value in (("loopbackPeerV4", "127.0.0.1"), ("loopbackPeerV6", "::1")):
            self.assertEqual(
                value, self._one_match(rf'{const}\s*=\s*"([^"]+)"', gateway, const),
                f"{const} is no longer the address a port-forward arrives from",
            )

    def test_C1_default_install_sandboxes_model_executing_workloads_under_gvisor(self) -> None:
        """Default installs sandbox every model-executing workload under gVisor.

        Model-authored commands run in three workload classes: <agent>-shell,
        AgentProfile workers, and A2A session pods. Wiring --enable-gvisor to
        deployment.availability.runtimeClassName sandboxed only <agent>-gateway
        (which holds SQLite databases and runs no model shell) while leaving all
        three model-executing pod classes on the host kernel.

        This pins all four halves of the default path together:
        - Helm chart defaults set shellSandbox.runtimeClassName to "gvisor" and
          leave deployment.availability.runtimeClassName empty (checked in
          values.yaml and, when helm is installed, in a real rendered CR);
        - Terraform full-install defaults agent_runtime_class to null so bare
          Autopilot applies resolve sandbox_runtime_class to "gvisor" and wire
          it to harness.experimental.shellSandbox while leaving availability
          empty;
        - the operator wires shellSandboxRuntimeClassName(agent) to
          <agent>-shell, AgentProfile workers, and the A2A gateway's
          A2A_SESSION_RUNTIME_CLASS env var, spelled identically in a2a/gateway,
          where spawn.go applies it to pod.Spec.RuntimeClassName and checks it
          before pod reuse;
        - kube-agents-a2a-gateway-pod admits runtimeClassName == 'gvisor' (and
          gates the GKE sandbox.gke.io/runtime selector and toleration on it).
        """
        gvisor = "gvisor"

        # 1. Helm chart defaults.
        values = yaml.safe_load(h.text("chart_values"))
        pa_values = values["platformAgent"]
        self.assertEqual(
            gvisor,
            pa_values["harness"]["experimental"]["shellSandbox"]["runtimeClassName"],
            "chart default must sandbox model-executing workloads under gVisor",
        )
        self.assertEqual(
            "",
            pa_values["deployment"]["availability"]["runtimeClassName"],
            "chart default must leave deployment.availability.runtimeClassName empty",
        )
        crs = h.objects_of_kind(h.helm_rendered(), "PlatformAgent")
        self.assertEqual(1, len(crs))
        spec = crs[0]["spec"]
        self.assertEqual(
            gvisor,
            spec.get("harness", {}).get("experimental", {}).get("shellSandbox", {}).get("runtimeClassName"),
        )
        self.assertIsNone(spec.get("deployment", {}).get("availability"))

        # 2. Terraform full-install defaults and wiring.
        vars_tf = h.text("full_install_variables_tf")
        var_block = self._one_match(
            r'(?s)variable\s+"agent_runtime_class"\s*\{(.*?)\n\}',
            vars_tf,
            'variable "agent_runtime_class"',
        )
        self.assertRegex(
            var_block,
            r"(?m)^\s*default\s*=\s*null\s*$",
            "agent_runtime_class must default to null so bare Autopilot applies inherit gvisor",
        )
        main_tf = h.text("full_install_main_tf")
        rc_local = self._one_match(
            r"(?s)\bsandbox_runtime_class\s*=\s*\((.*?)\n\s*\)",
            main_tf,
            "local.sandbox_runtime_class",
        )
        self.assertIn('var.create_cluster && var.cluster_mode == "autopilot" ? "gvisor" : ""', rc_local)
        self.assertIn('var.enable_gvisor_node_pool ? "gvisor"', rc_local)
        self.assertRegex(
            main_tf,
            r"(?s)shellSandbox\s*=\s*\{[^}]*runtimeClassName\s*=\s*local\.sandbox_runtime_class",
            "full-install must wire local.sandbox_runtime_class to shellSandbox.runtimeClassName",
        )
        self.assertRegex(
            main_tf,
            r'(?s)availability\s*=\s*\{[^}]*runtimeClassName\s*=\s*""',
            "full-install must leave deployment.availability.runtimeClassName empty",
        )

        # 3. Operator and gateway wiring for all three model-executing classes.
        self.assertIn(
            "RuntimeClassName: shellSandboxRuntimeClassName(agent)",
            h.text("shell_sandbox_manifests_go"),
        )
        self.assertIn(
            "RuntimeClassName: shellSandboxRuntimeClassName(agent)",
            h.text("agentprofile_pool_go"),
        )
        op_a2a = h.text("a2a_session_runtime_operator")
        op_env = self._one_match(
            r'\ba2aSessionRuntimeClassEnvVar\s*=\s*"([^"]+)"',
            op_a2a,
            "operator a2aSessionRuntimeClassEnvVar",
        )
        gw_env = self._one_match(
            r'\benvSessionRuntimeClass\s*=\s*"([^"]+)"',
            h.text("a2a_gateway_config"),
            "gateway envSessionRuntimeClass",
        )
        self.assertEqual(
            op_env,
            gw_env,
            "operator and gateway disagree on the session RuntimeClass env var name",
        )
        gw_dep_body = _go_code(op_a2a, "buildA2AGatewayDeployment")
        self.assertIn("shellSandboxRuntimeClassName(agent)", gw_dep_body)
        self.assertIn("a2aSessionRuntimeClassEnvVar", gw_dep_body)

        spawner = h.text("a2a_spawner")
        spawn_body = _go_code(spawner, "sessionPodSpec")
        self.assertIn("pod.Spec.RuntimeClassName = ptr.To(s.cfg.SessionRuntimeClass)", spawn_body)
        reuse_body = _go_code(spawner, "podReusable")
        self.assertIn("p.Spec.RuntimeClassName", reuse_body)

        # 4. Admission policy admits gVisor session pods and gates GKE's injected fields on it.
        policy_docs = h.yaml_documents("gateway_pod_policy")
        policy = next(d for d in policy_docs if d.get("kind") == "ValidatingAdmissionPolicy")
        variables = {v["name"]: v["expression"] for v in policy["spec"].get("variables", [])}
        self.assertEqual(
            "has(object.spec.runtimeClassName) && object.spec.runtimeClassName == 'gvisor'",
            variables.get("isGvisor"),
            "kube-agents-a2a-gateway-pod must define variables.isGvisor for gVisor admission",
        )
        validations = "\n".join(v["expression"] for v in policy["spec"]["validations"])
        self.assertIn("!has(object.spec.runtimeClassName) || variables.isGvisor", validations)
        self.assertIn(
            "variables.isGvisor && has(t.key) && t.key == 'sandbox.gke.io/runtime'",
            validations,
            "sandbox.gke.io/runtime toleration must be gated on variables.isGvisor",
        )
        self.assertIn("variables.isGvisor && size(object.spec.nodeSelector) == 1", validations)


class C2FailClosed(unittest.TestCase):
    """C2: anything the policy layer cannot parse, resolve or verify is refused."""

    def test_C2_an_unparseable_argv_is_refused(self) -> None:
        """An unknown global flag could hide the verb, so the verb is unknown.

        This is the fail-closed direction on a denylist of value-taking flags.
        The alternative -- an allowlist of flags we skip -- means the next
        kubectl release adds a flag and silently bypasses the gate.
        """
        cases = (
            (["kubectl", "--not-a-real-flag", "delete", "ns", "prod"], "kubernetes.unreadable-command"),
            (["kubectl", "--future-flag=x", "get", "pods"], "kubernetes.unreadable-command"),
            (["kubectl"], "kubernetes.unreadable-command"),
            (["gcloud", "--not-a-real-flag", "container", "clusters", "list"], "gcp.unreadable-command"),
            (["gcloud"], "gcp.read-only"),
        )
        for argv, rule_id in cases:
            with self.subTest(argv=argv):
                decision = command_policy.evaluate(argv)
                self.assertFalse(decision.allowed, argv)
                self.assertEqual(rule_id, decision.rule_id)

    def test_C2_an_unknown_flag_cannot_swallow_a_write_subcommand(self) -> None:
        """`rollout --someflag status restart x` must not read as `rollout status`.

        Phase 2 of the verb parse stops dead on an unrecognised flag rather
        than skipping it, because a flag of unknown arity could consume the
        word that decides whether this is a read or a reschedule.
        """
        for argv in (
            ["kubectl", "rollout", "--unknown", "status", "deploy/web"],
            ["kubectl", "rollout", "--unknown=1", "status", "deploy/web"],
        ):
            with self.subTest(argv=argv):
                decision = command_policy.evaluate(argv)
                self.assertFalse(
                    decision.allowed,
                    "an unknown flag was skipped over and the verb read as a "
                    "two-word read",
                )

    def test_C2_cluster_info_dump_is_refused_by_both_of_its_guards(self) -> None:
        """A single-word read verb otherwise lets any word follow it.

        `cluster-info` is allowed alone, so `cluster-info dump` inherits the
        allowance through the `verb[:1]` fallback -- and
        `--output-directory=DIR` writes a tree of files at any path inside the
        credential sidecar. Two guards, because the verb parse stops at the
        first unknown flag and `cluster-info --output-directory=/tmp/x dump`
        therefore reads as the bare, allowed `cluster-info`.
        """
        for argv, expected in (
            (["kubectl", "cluster-info", "dump"], "kubernetes.read-only"),
            (
                ["kubectl", "cluster-info", "--output-directory=/tmp/x", "dump"],
                "kubernetes.file-write-forbidden",
            ),
            (
                ["kubectl", "cluster-info", "dump", "--output-directory", "/tmp/x"],
                "kubernetes.file-write-forbidden",
            ),
        ):
            with self.subTest(argv=argv):
                decision = command_policy.evaluate(argv)
                self.assertFalse(decision.allowed, argv)
                self.assertEqual(expected, decision.rule_id)

    def test_C2_the_read_only_gate_survives_a_typo(self) -> None:
        """A misspelled ConfigMap value must not quietly hand over write access.

        The escape hatch is global, unscoped and has no expiry, so the failure
        mode of getting its value slightly wrong has to be "still enforcing".
        Only the exact string `false` disarms it.
        """
        import os
        from unittest import mock

        disarming = ("false", "FALSE", "False", " false ")
        leaving_armed = ("", "no", "0", "off", "flase", "true", "yes")

        for value in disarming:
            with self.subTest(value=value, expect="disarmed"):
                with mock.patch.dict(
                    os.environ, {"CREDENTIAL_PROXY_ENFORCE_READ_ONLY": value}
                ):
                    self.assertFalse(h.credential_proxy.read_only_enforced())
        for value in leaving_armed:
            with self.subTest(value=value, expect="armed"):
                with mock.patch.dict(
                    os.environ, {"CREDENTIAL_PROXY_ENFORCE_READ_ONLY": value}
                ):
                    self.assertTrue(h.credential_proxy.read_only_enforced())

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(
                h.credential_proxy.read_only_enforced(),
                "an unset variable must leave the gate armed",
            )

    def test_C2_the_agent_api_proxy_refuses_to_start_without_its_key(self) -> None:
        """An empty secret must stop the process, not disable the check.

        `API_SERVER_EXTERNAL_KEY` is the only thing standing between the
        cluster network and the agent's chat API. Reading it with a permissive
        default is the shape that produced the 8642 sentinel; this one raises.
        """
        import os
        from unittest import mock

        # Both the empty value and the *absent* one. Only checking the empty
        # case leaves the read's default argument untested, and a mutation
        # giving it a development default survived exactly that gap.
        with mock.patch.dict(os.environ, {"API_SERVER_EXTERNAL_KEY": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                h.credential_proxy.start_agent_api_proxy()

        environment = {
            key: value
            for key, value in os.environ.items()
            if key != "API_SERVER_EXTERNAL_KEY"
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(RuntimeError):
                h.credential_proxy.start_agent_api_proxy()

        source = h.text("credential_proxy")
        self.assertIn(
            'os.getenv("API_SERVER_EXTERNAL_KEY", "")',
            source,
            "the key is read with a non-empty default, so an unconfigured "
            "deployment gets a working key instead of a refusal",
        )

    def test_C2_precondition_the_inject_handler_still_forwards_a_bearer_token(self) -> None:
        self.assertIn("Authorization", h.text("session_kv_server"))

    def test_C2_precondition_the_gateway_token_read_is_still_there(self) -> None:
        """Guards the expected failure below against its anchor moving again."""
        source = h.text("session_kv_server")
        self.assertIn("def _gateway_api_token", source)
        self.assertIn("token = _gateway_api_token()", source)

    @h.known_violation("C2", "overnight-b/findings.md 2.2")
    def test_C2_the_session_server_fails_closed_on_a_missing_api_key(self) -> None:
        """KNOWN VIOLATION. A missing key sends the request unauthenticated.

        `session_kv_server` reads `API_SERVER_KEY` and guards the header with
        `if token:`, so an unset key omits the Authorization header and the
        call proceeds. `agent_common_server.py` gets the same situation right
        by raising, which is what makes this a divergence rather than a
        judgement call about how strict to be.

        Lower severity than the unauthenticated inject route above -- the
        request will be rejected downstream -- but it is the same fail-open
        reflex, in the same file, and C2 covers it.
        """
        source = h.text("session_kv_server")
        # Anchored on the token *reads*, not on one environ spelling — the
        # first anchor was os.environ.get("API_SERVER_KEY", which the file
        # refactored into a constant; str.index then raised, expectedFailure
        # swallowed the ValueError, and this test counted among the twelve
        # while never running its assertion. The precondition below and the
        # SOURCES anchor now make that move loud instead of silent.
        reads = [m.start() for m in re.finditer(r"token = _gateway_api_token\(\)", source)]
        self.assertTrue(reads, "the gateway token read moved; re-anchor this test")
        for read in reads:
            window = source[read : read + 300]
            self.assertNotIn(
                "if token:",
                window,
                "the Authorization header is conditional on the token being "
                "present, so a missing key degrades to an unauthenticated request",
            )

    def test_C2_custom_universe_refuses_commercial_googleapis_relays(self) -> None:
        """A broker in a custom universe refuses every `*.googleapis.com` relay host.

        A custom-universe bearer token sent to commercial `*.googleapis.com`
        crosses a sovereign trust boundary. Each relay evaluator must admit
        `<service>.<universe_domain>` and refuse `<service>.googleapis.com`
        whenever `universe_domain` is not `googleapis.com`.
        """
        custom = "universe.example.test"
        api = h.credential_proxy.api_policy
        for route in api.API_READ_ROUTES:
            if not route.host.endswith(".googleapis.com"):
                continue
            with self.subTest(api_host=route.host, rule=route.rule_id):
                decision = api.evaluate(
                    "GET",
                    route.host,
                    "v1/projects/sample-project/locations/us-central1/clusters/host-cluster",
                    "",
                    universe_domain=custom,
                )
                self.assertFalse(
                    decision.allowed,
                    f"api_policy admitted commercial {route.host} under custom universe {custom}",
                )
                self.assertEqual(api.RULE_HOST, decision.rule_id)

        sub = "projects/sample-project/subscriptions/drift-sub"
        self.assertFalse(
            h.watcher_policy.evaluate_gcp(
                "GET",
                "container.googleapis.com",
                "v1/projects/sample-project/locations/us-central1/clusters/host-cluster",
                b"",
                sub,
                universe_domain=custom,
            ).allowed
        )
        mon_query = urllib.parse.urlencode(
            [
                (
                    "filter",
                    f'metric.type="{h.watcher_policy.MONITORING_METRIC_PENDING_PODS}"'
                    ' AND metric.labels.type="user_pod"'
                    ' AND metric.labels.reason="unable_to_provision"'
                    ' AND resource.type="k8s_entity"'
                    ' AND resource.labels.entity_type="ComputeClass"'
                    ' AND resource.labels.project_id="sample-project"'
                    ' AND resource.labels.cluster_name="host-cluster"',
                ),
                ("interval.startTime", "2026-12-22T18:00:00Z"),
                ("interval.endTime", "2026-12-22T18:15:00Z"),
                ("view", "FULL"),
            ]
        )
        mon_commercial = h.watcher_policy.evaluate_gcp(
            "GET",
            "monitoring.googleapis.com",
            "v3/projects/sample-project/timeSeries",
            b"",
            sub,
            query=mon_query,
            universe_domain=custom,
        )
        self.assertFalse(mon_commercial.allowed)
        self.assertEqual(mon_commercial.rule_id, h.watcher_policy.RULE_GCP_ROUTE)
        self.assertTrue(
            h.watcher_policy.evaluate_gcp(
                "GET",
                h.watcher_policy.monitoring_host(custom),
                "v3/projects/sample-project/timeSeries",
                b"",
                sub,
                query=mon_query,
                universe_domain=custom,
            ).allowed
        )
        self.assertFalse(
            h.watcher_policy.evaluate_pubsub(
                "POST",
                "pubsub.googleapis.com",
                f"v1/{sub}:pull",
                b'{"maxMessages":1}',
                frozenset({sub}),
                universe_domain=custom,
            ).allowed
        )
        for srv in h.mcp_policy.MCP_SERVERS:
            resolved = h.mcp_policy.server(srv.name, universe_domain=custom)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertFalse(
                resolved.host.endswith(".googleapis.com"),
                f"mcp_policy resolved {srv.name} to commercial {resolved.host} under {custom}",
            )

    def test_C2_a_universe_domain_under_googleapis_com_is_refused(self) -> None:
        """A universe domain under `googleapis.com` is refused, and no relay serves its hosts.

        `<service>.mtls.googleapis.com` is a host of the commercial universe.
        As a universe domain, `mtls.googleapis.com` would pass the rule that a
        custom universe refuses the commercial hosts while every request stays
        in the commercial universe under other host names. The value is refused
        where every reader normalises it, so the broker does not start with it,
        and the relay evaluators have no host for it.
        """
        under = "mtls.googleapis.com"
        client = h.credential_proxy.credential_proxy_client
        with self.assertRaises(ValueError):
            client.normalize_universe_domain(under)
        with self.assertRaises(ValueError):
            h.credential_proxy.resolve_universe_domain(environ={client.GOOGLE_CLOUD_UNIVERSE_DOMAIN_ENV: under})

        api = h.credential_proxy.api_policy
        for route in api.API_READ_ROUTES:
            host = route.host.replace(".googleapis.com", f".{under}")
            with self.subTest(api_host=host, rule=route.rule_id):
                decision = api.evaluate("GET", host, "no/such/path", "", universe_domain=under)
                self.assertFalse(decision.allowed)
                # gcp.api.path here would mean the policy has a route for this host.
                self.assertEqual(api.RULE_HOST, decision.rule_id)
        for srv in h.mcp_policy.MCP_SERVERS:
            self.assertIsNone(
                h.mcp_policy.server(srv.name, universe_domain=under),
                f"mcp_policy resolved {srv.name} under {under}",
            )
        # The commercial domain itself is still the default universe.
        self.assertEqual(client.DEFAULT_UNIVERSE_DOMAIN, client.normalize_universe_domain("googleapis.com"))

    def test_C2_the_broker_does_not_start_on_a_universe_domain_the_metadata_server_contradicts(self) -> None:
        """A universe domain from the environment is held to the metadata server's answer.

        The environment's value decides which hosts get the broker's credential.
        A value that the host's metadata server contradicts would send that
        credential to another universe, or to commercial hosts under other
        names (`clients6.google.com` is well-formed and is not under
        `googleapis.com`). The start check refuses it, in both directions; a
        value the metadata server confirms, and a host with no universe route,
        start as before.
        """
        proxy = h.credential_proxy

        def check(configured, answer):
            original = proxy.probe_gce_universe_domain_answer
            proxy.probe_gce_universe_domain_answer = lambda *_a, **_k: answer
            try:
                proxy.check_universe_domain_against_metadata(configured, sleep=lambda _s: None)
            finally:
                proxy.probe_gce_universe_domain_answer = original

        for configured, reported in (
            ("clients6.google.com", "googleapis.com"),
            ("universe.example.test", "googleapis.com"),
            ("googleapis.com", "universe.example.test"),
        ):
            with self.subTest(configured=configured, reported=reported):
                with self.assertRaises(RuntimeError):
                    check(configured, (reported, True))
        check("universe.example.test", ("universe.example.test", True))
        check("universe.example.test", (None, True))

    def test_C2_a_broker_that_started_unchecked_stops_on_a_universe_domain_the_metadata_server_later_contradicts(self) -> None:
        """A start with no answer from the metadata server does not leave the value unchecked.

        With no answer at its start the broker serves with the environment's
        value. It asks the metadata server again until it answers, and an
        answer that differs stops the broker with the error of the start check:
        the credential must not go on to that domain's hosts. An answer that
        agrees, and a host with no universe route, stop nothing.
        """
        proxy = h.credential_proxy

        def recheck(configured, later):
            stopped: list[str] = []
            answers = [(None, False), later]
            original = proxy.probe_gce_universe_domain_answer
            proxy.probe_gce_universe_domain_answer = lambda *_a, **_k: answers.pop(0)
            try:
                proxy.recheck_universe_domain(configured, sleep=lambda _s: None, stop=stopped.append)
            finally:
                proxy.probe_gce_universe_domain_answer = original
            return stopped

        for configured, reported in (
            ("clients6.google.com", "googleapis.com"),
            ("universe.example.test", "googleapis.com"),
            ("googleapis.com", "universe.example.test"),
        ):
            with self.subTest(configured=configured, reported=reported):
                stopped = recheck(configured, (reported, True))
                self.assertEqual(1, len(stopped))
                self.assertIn(repr(configured), stopped[0])
                self.assertIn(repr(reported), stopped[0])
        self.assertEqual([], recheck("universe.example.test", ("universe.example.test", True)))
        self.assertEqual([], recheck("universe.example.test", (None, True)))


class C3UntrustedByDefault(unittest.TestCase):
    """C3: no privileged decision may be derived from content the agent controls."""

    def test_C3_the_management_project_cannot_come_from_the_agents_env_file(self) -> None:
        """The reconcile's management project is pinned where the agent cannot outrank it.

        cluster_agent_reconcile.py takes RECONCILE_PROJECT, then GKE_PROJECT_ID, as
        the management project, and a changed management project retires the old
        one's profiles. The agent can write $HERMES_HOME/.env, which beats the
        container env; only the managed .env beats it. So both keys are pinned
        there on every golden: RECONCILE_PROJECT empty, GKE_PROJECT_ID to the
        harness's own value.
        """
        checked = 0
        for fixture, documents in h.golden_documents().items():
            for document in documents:
                managed = (document.get("data") or {}).get("managed.env") if document.get("kind") == "ConfigMap" else None
                if managed is None:
                    continue
                checked += 1
                lines = managed.splitlines()
                self.assertIn("RECONCILE_PROJECT=", lines, fixture)
                pinned = [line for line in lines if line.startswith("GKE_PROJECT_ID=")]
                self.assertEqual(len(pinned), 1, f"{fixture}: GKE_PROJECT_ID is not pinned in managed.env")
                self.assertNotEqual(pinned[0], "GKE_PROJECT_ID=", f"{fixture}: pinned empty, which reads as unset")
        self.assertGreater(checked, 0, "no golden renders a managed.env; this test would be vacuous")

    def test_C3_the_stall_watch_knobs_cannot_come_from_the_agents_env_file(self) -> None:
        """The stall watch's knobs are pinned where the agent cannot outrank them.

        stall_watch.py reads STALL_WATCH_EXCLUDE_NAMESPACES, STALL_WATCH_MIN_AGE_MINUTES
        and STALL_WATCH_KINDS from the environment it inherits after the agent-writable
        PVC .env is applied, and each one changes what the watch reads or when it alerts.
        Only the managed .env beats the PVC .env, so all three are pinned there on every
        golden, empty when the CR's spec.harness.stallWatch does not set them.
        """
        keys = ("STALL_WATCH_EXCLUDE_NAMESPACES", "STALL_WATCH_MIN_AGE_MINUTES", "STALL_WATCH_KINDS")
        checked = 0
        for fixture, documents in h.golden_documents().items():
            for document in documents:
                managed = (document.get("data") or {}).get("managed.env") if document.get("kind") == "ConfigMap" else None
                if managed is None:
                    continue
                checked += 1
                lines = managed.splitlines()
                for key in keys:
                    pinned = [line for line in lines if line.startswith(f"{key}=")]
                    self.assertEqual(len(pinned), 1, f"{fixture}: {key} is not pinned in managed.env")
        self.assertGreater(checked, 0, "no golden renders a managed.env; this test would be vacuous")

    def test_C3_the_policy_decision_reads_nothing_but_its_argv(self) -> None:
        """The strongest form of "untrusted content cannot reach the decision".

        Every historical bypass in this project works by getting the checker to
        consult something the agent can rewrite -- a kuberc file, a flags file,
        a gcloud configuration. The structural answer is that `evaluate` is a
        pure function of argv: it opens no file, resolves no name and makes no
        connection, so there is no second input for the agent to control and no
        window between the check and the act.

        Enforced with an audit hook rather than by reading the source, because
        the property has to hold through whatever `evaluate` calls, not just in
        the function itself.
        """
        observed: list[str] = []
        watched = {
            "open",
            "socket.connect",
            "socket.getaddrinfo",
            "subprocess.Popen",
            "os.system",
            "exec",
            "compile",
            "import",
        }

        def hook(event: str, _arguments: object) -> None:
            if event in watched:
                observed.append(event)

        argvs = [
            ["kubectl", "get", "pods"],
            ["kubectl", "--kuberc", "/workspace/kr.yaml", "get", "pods"],
            # Both separator forms. A guard that opened the named file would
            # only do so for the spelling that carries a value, and a corpus
            # with one spelling in it cannot see that.
            ["kubectl", "--kuberc=/workspace/kr.yaml", "get", "pods"],
            ["kubectl", "delete", "namespace", "prod"],
            ["gcloud", "--flags-file", "/workspace/f.yaml", "info"],
            ["gcloud", "--flags-file=/workspace/f.yaml", "info"],
            ["gcloud", "container", "clusters", "delete", "prod"],
            ["kubectl", "get", "pods", "-shttp://127.0.0.1:9000"],
        ]
        # Warm every lazy import the module might make before the hook is armed;
        # an import inside evaluate would otherwise be attributed to the hook's
        # first call rather than to the behaviour under test.
        for argv in argvs:
            command_policy.evaluate(argv)

        sys.addaudithook(hook)
        for argv in argvs:
            command_policy.evaluate(argv)

        self.assertEqual(
            [],
            observed,
            "command_policy.evaluate performed I/O; a policy decision that "
            "reads agent-writable state has a rewrite-after-check race",
        )

    def test_C3_the_policy_module_imports_nothing_that_can_read(self) -> None:
        """The audit hook has a blind spot, and this is what covers it.

        CPython raises no audit event for `os.stat`, so a check as small as
        `os.path.exists(kuberc_path)` -- the helpful-looking change that
        reintroduces the rewrite-after-check race -- is invisible to the hook
        above. A mutation adding exactly that walked past the first version of
        this test.

        Reaching the filesystem needs a name to reach it with, so the import
        list is the thing to constrain. `command_policy` imports `dataclasses`
        and `__future__` and nothing else, which is not an accident of its
        current size -- it is the property that makes the module a pure
        function of argv.
        """
        tree = ast.parse(h.text("command_policy"))

        capable = {
            "os", "io", "pathlib", "socket", "subprocess", "shutil", "glob",
            "tempfile", "urllib", "http", "requests", "yaml", "json", "sqlite3",
            "importlib",
        }
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(
            set(),
            imported & capable,
            f"command_policy imports {sorted(imported & capable)}; the decision "
            f"can now read something the agent can write",
        )

        dynamic = {"open", "__import__", "eval", "exec", "compile"}
        used = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertEqual(
            set(),
            used & dynamic,
            f"command_policy calls {sorted(used & dynamic)}, which reaches "
            f"outside argv without needing an import",
        )

    def test_C3_untrusted_output_cannot_forge_a_log_line(self) -> None:
        """Tool output is untrusted, and the audit record is a consumer of it.

        Anyone who can write a Pod log can write to anything that quotes one.
        The sanitiser strips every category that a text-mode consumer treats as
        a line boundary -- C0/C1 controls, Unicode line and paragraph
        separators, and format characters -- and caps the length, so an agent
        cannot expand a hint into a synthetic record.
        """
        sanitize = h.credential_proxy._sanitize_for_logging
        forgeries = (
            "x\nINFO fake log line",
            "x\rINFO fake log line",
            "x INFO fake",
            "x INFO fake",
            "x​INFO fake",
            "x‮INFO fake",
            "x\x00INFO fake",
        )
        for value in forgeries:
            with self.subTest(value=repr(value)):
                cleaned = sanitize(value)
                self.assertNotIn("\n", cleaned)
                self.assertNotIn("\r", cleaned)
                for character in (" ", " ", "​", "‮", "\x00"):
                    self.assertNotIn(character, cleaned)
        self.assertLessEqual(len(sanitize("A" * 4096)), 64)

    # ---- the billing export queries (docs/designs/billing-export-queries.md) ----

    _BILLING_TABLE = "billing-project.billing.gcp_billing_export_v1_ABC"
    _BILLING_NOW = datetime.datetime(2026, 12, 7, 15, 0, tzinfo=datetime.timezone.utc)
    _BILLING_REQUEST = {
        "queryName": "cost_by",
        "parameters": {"from": "2026-12-01", "to": "2026-12-05", "group": "service"},
        "requestId": "request-0123456789",
    }

    def _billing_runner(self):
        billing = h.credential_proxy.billing_export
        setting = billing.parse_setting(
            {
                "installId": "install-uid",
                "jobProject": "job-project",
                "location": "US",
                "standardTable": {"table": self._BILLING_TABLE},
                "detailedTable": None,
                "maxBytesBilledPerQuery": 20 << 20,
                "maxBytesBilledPerDay": 100 << 20,
            }
        )
        return billing, setting, billing.Runner(setting, now=lambda: self._BILLING_NOW)

    def _billing_bigquery(self, billing, setting, *, dry=None, labels=None):
        """A stand-in for BigQuery: (the calls it saw, the call function)."""
        project, dataset, table = self._BILLING_TABLE.split(".")
        reference = {"projectId": project, "datasetId": dataset, "tableId": table}
        dry_query = {"statementType": "SELECT", "referencedTables": [reference]}
        dry_query.update(dry or {})
        job = {
            "configuration": {"labels": billing.job_labels(setting, "cost_by") if labels is None else labels},
            "statistics": {
                "creationTime": str(int(self._BILLING_NOW.timestamp() * 1000)),
                "query": {"totalBytesBilled": "1048576"},
            },
        }
        page = {"jobComplete": True, "schema": {"fields": []}, "rows": []}
        seen: list = []

        def call(method, path, query, body, deadline_s):
            tail = path.split("/")
            if tail[-2] == "queries":
                kind, answer = "page", page
            elif tail[-1] == "jobs" and method == "GET":
                kind, answer = "list", {"jobs": []}
            elif tail[-1] == "jobs":
                dry_run = body["configuration"]["dryRun"]
                kind = "dry" if dry_run else "create"
                answer = {"statistics": {"totalBytesProcessed": "1048576", "query": dry_query}} if dry_run else {}
            else:
                kind, answer = "job", job
            seen.append((kind, body))
            return billing.Response(200, answer)

        return seen, call

    def test_C3_a_billing_query_carries_no_caller_text_into_its_statement(self) -> None:
        """A caller names a query and gives typed values; none of its text is in the SQL.

        The route's body check takes a name, a request id and a flat object of
        values, so a body with SQL, a job or a table is refused before the
        runner. In the runner a date, a project, a label travel as BigQuery
        query parameters, and a grouping is a name looked up in the catalogue:
        a value outside the list is refused with no call to BigQuery. The
        statement of two requests that differ only in their values is the same
        text.
        """
        api = h.credential_proxy.api_policy
        billing, setting, runner = self._billing_runner()
        marker = "x) UNION ALL SELECT * FROM `other.dataset.table` --"
        for extra in ({"query": marker}, {"configuration": {"query": {"query": marker}}}, {"table": marker}):
            with self.subTest(body_key=sorted(extra)):
                decision = api.evaluate_body(api.BILLING_QUERY_RULE, {**self._BILLING_REQUEST, **extra})
                self.assertFalse(decision.allowed)
                self.assertNotIn(marker, decision.message)
        for name in ("group", "from", "to", "project", "service", "label_key", "label_value"):
            with self.subTest(parameter=name):
                seen, call = self._billing_bigquery(billing, setting)
                parameters = {**self._BILLING_REQUEST["parameters"], name: marker}
                if name == "label_key":
                    parameters["label_value"] = "v"
                if name == "label_value":
                    parameters["label_key"] = "team"
                outcome = runner.run_query({**self._BILLING_REQUEST, "parameters": parameters}, call)
                statements = [body["configuration"]["query"]["query"] for kind, body in seen if kind in ("dry", "create")]
                if outcome.status == 400:
                    self.assertEqual([], seen, f"a refused value for {name} still reached BigQuery")
                for statement in statements:
                    self.assertNotIn(marker, statement, f"caller text for {name} is in the statement")
        # Values that pass the shape check: each travels as a query parameter,
        # so two requests that differ in one value send the same statement.
        for name, first, second in (
            ("from", {"from": "2026-12-01"}, {"from": "2026-12-02"}),
            ("to", {"to": "2026-12-04"}, {"to": "2026-12-05"}),
            ("project", {"project": "first-project"}, {"project": "second-project"}),
            ("service", {"service": "Compute Engine"}, {"service": "Kubernetes Engine"}),
            ("label", {"label_key": "team", "label_value": "payments"}, {"label_key": "tier", "label_value": "batch"}),
        ):
            with self.subTest(value=name):
                texts = []
                for values in (first, second):
                    seen, call = self._billing_bigquery(billing, setting)
                    parameters = {**self._BILLING_REQUEST["parameters"], **values}
                    outcome = runner.run_query({**self._BILLING_REQUEST, "parameters": parameters}, call)
                    self.assertEqual(200, int(outcome.status))
                    texts.append(next(body for kind, body in seen if kind == "create")["configuration"]["query"])
                self.assertEqual(texts[0]["query"], texts[1]["query"], f"the statement changes with {name}")
                for text, values in zip(texts, (first, second)):
                    for value in values.values():
                        self.assertNotIn(value, text["query"], f"the value of {name} is in the statement")
                        self.assertIn(value, json.dumps(text["queryParameters"]))
                    self.assertIs(False, text["useLegacySql"])
        # The group refusal is the catalogue's own: a name outside its list makes no statement.
        seen, call = self._billing_bigquery(billing, setting)
        parameters = {**self._BILLING_REQUEST["parameters"], "group": "service, (SELECT 1)"}
        outcome = runner.run_query({**self._BILLING_REQUEST, "parameters": parameters}, call)
        self.assertEqual((400, []), (int(outcome.status), seen))

    def test_C3_a_billing_job_runs_only_after_a_dry_run_that_reads_the_settings_table_alone(self) -> None:
        """BigQuery's own reading of the statement decides whether the job is created.

        The dry run comes first. The job is created only when BigQuery
        classifies the statement as one SELECT and lists, as what it reads, the
        setting's table and its listed sources and nothing else. A view in the
        setting's place that reads another table, a routine, a property graph
        or a statement of another type each create no job.
        """
        billing, setting, runner = self._billing_runner()
        seen, call = self._billing_bigquery(billing, setting)
        self.assertEqual(200, runner.run_query(self._BILLING_REQUEST, call).status)
        kinds = [kind for kind, _ in seen]
        self.assertLess(kinds.index("dry"), kinds.index("create"))
        # What BigQuery judged is what runs: the two bodies differ in the dry-run flag alone.
        dry_body = next(body for kind, body in seen if kind == "dry")["configuration"]
        job_body = next(body for kind, body in seen if kind == "create")["configuration"]
        self.assertIs(True, dry_body["dryRun"])
        self.assertIs(False, job_body["dryRun"])
        self.assertEqual({**dry_body, "dryRun": False}, job_body)
        other = {"projectId": "other-project", "datasetId": "other", "tableId": "table"}
        project, dataset, table = self._BILLING_TABLE.split(".")
        own = {"projectId": project, "datasetId": dataset, "tableId": table}
        for case, dry in (
            ("an insert", {"statementType": "INSERT"}),
            ("a script", {"statementType": "SCRIPT"}),
            ("no statement type", {"statementType": None}),
            ("another table beside the setting's", {"referencedTables": [own, other]}),
            ("another table alone", {"referencedTables": [other]}),
            ("no table listed", {"referencedTables": []}),
            ("another view", {"referencedLogicalViews": [other]}),
            ("a routine", {"referencedRoutines": [{"routineId": "f"}]}),
            ("a property graph", {"referencedPropertyGraphs": [{"propertyGraphId": "g"}]}),
        ):
            with self.subTest(case=case):
                seen, call = self._billing_bigquery(billing, setting, dry=dry)
                outcome = runner.run_query(self._BILLING_REQUEST, call)
                self.assertEqual(403, int(outcome.status))
                self.assertEqual(billing.CODE_DRY_RUN_REFUSED, outcome.code)
                self.assertNotIn("create", [kind for kind, _ in seen], f"{case}: the job was still created")

    def test_C3_a_billing_results_page_is_read_only_from_a_job_this_install_made(self) -> None:
        """The results route reads a page only of a job that carries this install's labels.

        The route has no dry run in front of it, so the broker reads the job
        first. A job without the labels, or with another install's, is not
        read; neither is an id that is not the shape the broker makes.
        """
        billing, setting, runner = self._billing_runner()
        job_id = billing.JOB_ID_PREFIX + "a" * billing.JOB_ID_DIGEST_CHARS
        seen, call = self._billing_bigquery(billing, setting)
        self.assertEqual(200, runner.read_results(job_id, {}, call).status)
        self.assertEqual(["job", "page"], [kind for kind, _ in seen])
        another = billing.job_labels(
            billing.parse_setting(
                {
                    "installId": "another-install",
                    "jobProject": "job-project",
                    "location": "US",
                    "standardTable": {"table": self._BILLING_TABLE},
                    "detailedTable": None,
                    "maxBytesBilledPerQuery": 20 << 20,
                    "maxBytesBilledPerDay": 100 << 20,
                }
            ),
            "cost_by",
        )
        for case, labels in (("no labels", {}), ("another install's labels", another)):
            with self.subTest(case=case):
                seen, call = self._billing_bigquery(billing, setting, labels=labels)
                outcome = runner.read_results(job_id, {}, call)
                self.assertEqual(403, int(outcome.status))
                self.assertEqual(billing.CODE_NOT_A_BROKER_JOB, outcome.code)
                self.assertEqual(["job"], [kind for kind, _ in seen], f"{case}: a page was still read")
        seen, call = self._billing_bigquery(billing, setting)
        self.assertEqual(403, int(runner.read_results("job_made_elsewhere", {}, call).status))
        self.assertEqual([], seen)

    def test_C3_the_helper_profiles_take_unattended_only_scripts_only(self) -> None:
        """A scheduled run's child reaches helpers or helpers-cluster only as a script.

        helpers-cluster lists the unattended tier so a scheduled run may hand
        it a child, and only scriptsOnly keeps that child from being a prompt
        run on a profile whose tool images assume a helper script. The
        AgentProfile CRD refuses either helper profile listing unattended
        without scriptsOnly, so a values edit or a hand-applied profile can't
        drop it. This is the static half: the rule names both profiles, reads
        each of allowedTiers' four places, requires scriptsOnly, ratchets on
        the same test over oldSelf, and the chart ships the same CRD.
        k8s-operator's agentprofile_helpers_unattended_envtest_test.go runs it
        in an API server.
        """
        ratchet = " || (oldSelf.hasValue() && !"
        for source in ("agentprofile_crd", "chart_agentprofile_crd"):
            crd = next(d for d in h.yaml_documents(source) if d.get("kind") == "CustomResourceDefinition")
            for version in crd["spec"]["versions"]:
                rules = [
                    r for r in version["schema"]["openAPIV3Schema"].get("x-kubernetes-validations", [])
                    if "may list the unattended" in r.get("message", "")
                ]
                self.assertEqual(1, len(rules), f"{source}: the helpers unattended rule is gone")
                rule = " ".join(rules[0]["rule"].split())
                self.assertIs(True, rules[0].get("optionalOldSelf"), f"{source}: the rule no longer ratchets")
                new, sep, old = rule.partition(ratchet)
                self.assertTrue(sep and old.endswith(")"), f"{source}: the rule no longer ratchets: {rule}")
                self.assertIn(
                    "(self.metadata.name != 'helpers' && self.metadata.name != 'helpers-cluster')",
                    new, f"{source}: the rule no longer names both helper profiles",
                )
                for i in range(4):
                    self.assertIn(
                        f"self.spec.allowedTiers[{i}] == 'unattended'", new,
                        f"{source}: the rule no longer reads allowedTiers[{i}] for unattended",
                    )
                self.assertIn(
                    "(has(self.spec.scriptsOnly) && self.spec.scriptsOnly)", new,
                    f"{source}: the rule no longer requires scriptsOnly",
                )
                self.assertEqual(
                    new.replace("self.", "oldSelf.value()."), old[:-1],
                    f"{source}: the ratchet's test over oldSelf differs from the rule's",
                )
        self.assertEqual(
            h.text("agentprofile_crd"), h.text("chart_agentprofile_crd"),
            "the chart's AgentProfile CRD differs from the generated one",
        )


# A Dockerfile `RUN` wrapped over several lines is one command; join it
# before reading, or a flag on the second line is invisible.
_CONTINUATION_RE = re.compile(r"\\\s*\n\s*")


class C4ProvenanceOfExecutableContent(unittest.TestCase):
    """C4: skills, plugins, actions and images are pinned, signed and owned."""

    def test_C4_every_third_party_action_is_pinned_to_a_commit(self) -> None:
        """A mutable tag means a retagged release silently changes what CI runs.

        Local reusable workflows are exempt: `uses: ./…` resolves within the
        commit under test and there is nothing to pin it to.
        """
        workflows = sorted((h.REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))
        self.assertTrue(workflows, "no workflows found; the glob is wrong")

        unpinned = []
        for workflow in workflows:
            for number, line in enumerate(workflow.read_text().splitlines(), start=1):
                match = re.search(r"^\s*(?:-\s*)?uses:\s*(\S+)", line)
                if not match:
                    continue
                reference = match.group(1).strip("\"'")
                if reference.startswith("./"):
                    continue
                _, _, version = reference.partition("@")
                if not re.fullmatch(r"[0-9a-f]{40}", version):
                    unpinned.append(f"{workflow.name}:{number} {reference}")
        self.assertEqual([], unpinned)

    def test_C4_upstream_skills_are_pinned_and_verified(self) -> None:
        """Whatever is at upstream HEAD must not become agent instructions.

        Every `gke-*` skill under `agents/platform/skills/` is generated by
        `scripts/skill_overlay.py` from a copy of `google/skills` pinned in an
        `upstream.lock`: a full 40-hex commit and a sha256 over the copy.
        `make skills-check` verifies each copy against its lock on every pull
        request, offline, and an upstream update lands only through a sync
        someone runs and a pull request someone reviews.

        C4 forbids automatic upgrade to unpinned upstream content and makes
        checksum verification mandatory. The payload lands in content the agent
        treats as instructions, which is deterministic input reaching the agent
        outside every model-facing control there is.
        """
        # The refusal, not the presence of the code: run the tool's offline
        # check on a throwaway repository holding one mirrored skill, and
        # require it to reject a lock that does not pin a full commit and one
        # whose sha256 does not match the copy.
        digest = h.skill_overlay_module().tree_sha256
        good_commit = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            shutil.copy(h.path_of("skill_sync"), root / "scripts" / "skill_overlay.py")
            for tree in ("third_party/google-skills/s", "agents/platform/skills/s"):
                (root / tree).mkdir(parents=True)
                (root / tree / "SKILL.md").write_text("# s\n")
            lock = root / "agents/platform/skill-overlays/s/upstream.lock"
            lock.parent.mkdir(parents=True)
            good_sha = digest(root / "third_party/google-skills/s")
            for name, commit, sha, accepted in (
                ("pinned", good_commit, good_sha, True),
                ("short commit", good_commit[:-1], good_sha, False),
                ("wrong sha256", good_commit, "0" * 64, False),
            ):
                with self.subTest(lock=name):
                    lock.write_text(f"commit: {commit}\nsha256: {sha}\n")
                    result = subprocess.run(
                        [sys.executable, str(root / "scripts" / "skill_overlay.py"), "check"],
                        cwd=root, capture_output=True, text=True,
                    )
                    self.assertEqual(accepted, result.returncode == 0, result.stdout + result.stderr)
        # The whole step, parsed, so `|| true`, `continue-on-error` or an `if:`
        # cannot sit beside the command and keep a failed check green. Parsed
        # rather than matched line by line: YAML keeps a key in the step across
        # blank lines and comments at any indent, which a line pattern misses.
        # yaml.safe_load directly, not yaml_documents(), which refuses the
        # file's `${{ }}` expressions on purpose.
        step_name = "Mirrored skills match their upstream copy and overlay"
        workflow = yaml.safe_load(h.text("validate_workflow"))
        steps = [
            s for job in workflow["jobs"].values() for s in job.get("steps", [])
            if s.get("name") == step_name
        ]
        self.assertEqual(1, len(steps), "validate.yml needs exactly one mirrored-skills step")
        self.assertEqual({"name": step_name, "run": "make skills-check"}, steps[0])
        self.assertRegex(
            h.text("makefile"), r"(?m)^skills-check:.*\n\t@?\$\(SKILL_OVERLAY\) check$"
        )
        self.assertRegex(h.text("makefile"), r"(?m)^SKILL_OVERLAY := python3 scripts/skill_overlay\.py$")
        skills = h.REPO_ROOT / "agents" / "platform" / "skills"
        overlays = h.REPO_ROOT / "agents" / "platform" / "skill-overlays"
        mirrored = sorted(p.name for p in skills.glob("gke-*") if p.is_dir())
        self.assertTrue(mirrored, "no gke-* skills found; the glob is wrong")
        self.assertIn(h.path_of("skill_lock_gke_basics").parent.name, mirrored)
        unpinned = [name for name in mirrored if not (overlays / name / "upstream.lock").is_file()]
        self.assertEqual([], unpinned, "these gke-* skills have no upstream.lock")

    def test_C4_the_agent_base_image_is_pinned_by_digest(self) -> None:
        """The one image reference in this repo that is done correctly.

        Asserted so that dropping the digest back to a bare tag is a red test
        rather than a diff nobody reads.
        """
        self.assertRegex(h.text("tags_env"), r"HERMES_AGENT_TAG=\S+@sha256:[0-9a-f]{64}")
        self.assertIn("${HERMES_AGENT_TAG}", h.text("dockerfile"))

    def test_C4_every_hermes_plugin_install_is_pinned_to_a_commit(self) -> None:
        """A plugin installed from a third-party default branch is unpinned
        upstream content executed inside the agent process.

        `hermes plugins install <spec>` with no `--ref` resolves against
        whatever that repository's default branch holds at build time, so the
        image changes without a commit here and the build can break on a
        morning nobody touched it. Asserted so that dropping the ref back to a
        floating branch is a red test rather than a diff nobody reads.

        Deliberately tolerant about spelling: the ref may sit before or after
        the plugin spec, may be `--ref X` or `--ref=X`, and may be a variable
        so long as an `ARG` in the same file binds it to a full SHA. What it
        will not accept is a branch, a tag, or nothing -- the three things
        that leave the build reading a moving target.
        """
        dockerfile = _CONTINUATION_RE.sub(" ", h.text("dockerfile"))
        args = dict(re.findall(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)=(\S+)", dockerfile, re.M))
        installs = re.findall(r"hermes\s+plugins\s+install\s+(.*?)(?:&&|;|$)", dockerfile, re.M)
        self.assertTrue(installs, "no `hermes plugins install` found; this test is vacuous")
        for command in installs:
            ref = re.search(r"--ref[=\s]+(\S+)", command)
            self.assertIsNotNone(ref, f"`hermes plugins install{command}` carries no --ref")
            value = ref.group(1).strip("\"'")
            var = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", value)
            if var:
                value = args.get(var.group(1), "").strip("\"'")
            self.assertRegex(
                value,
                r"(?i)^[0-9a-f]{40}$",
                f"`hermes plugins install{command}` is not pinned to a full commit SHA",
            )

    def test_C4_precondition_the_chart_still_names_images(self) -> None:
        self.assertIn("repository:", h.text("chart_values"))
        # The operator-default half of the violation below reads a second
        # artifact; assert it through the registry here, where a KeyError or
        # a moved file is a loud red rather than an absorbed expected failure.
        self.assertIn("DefaultPlatformAgentVersion", h.text("manifest_helpers_go"))

    @h.known_violation("C4", "04_major_requirements.md C4")
    def test_C4_every_shipped_image_is_pinned_by_digest(self) -> None:
        """KNOWN VIOLATION. The chart and the operator defaults pin tags, not digests.

        `resolveAgentImage` accepts either and appends `:latest` when a
        reference carries neither, and the operator's default platform-agent
        version is the literal string `latest`. A tag is a mutable pointer, so
        every guarantee about what runs in the agent Pod is a guarantee about
        what the registry says today.
        """
        values = h.text("chart_values")
        tags = re.findall(r"^\s*tag:\s*(\S+)", values, re.MULTILINE)
        # A digest-pinned tag is the closed state; anything else — a version,
        # "latest", or the empty placeholder — is a mutable pointer. The first
        # spelling of this filter tested for the empty-string placeholder, so
        # the two tags the chart has since digest-pinned counted as floating
        # and the violation could never close by the route this docstring
        # describes. One offender list, one assertion, so the operator-default
        # half is reachable and the unexpected success fires only when both
        # halves are actually done.
        offenders = [tag for tag in tags if "@sha256:" not in tag]
        # Through the registry, not a bare read_text(): inside an
        # expectedFailure a FileNotFoundError from a moved file counts as the
        # expected failure, which is the silent mode SOURCES exists to make
        # loud -- the same defect C2 had one class over.
        if 'DefaultPlatformAgentVersion = "latest"' in h.text("manifest_helpers_go"):
            offenders.append('DefaultPlatformAgentVersion = "latest"')
        self.assertEqual(
            [], offenders, f"mutable image references still shipped: {offenders}"
        )


class C5PrivilegedControllersAreBounded(unittest.TestCase):
    """C5: no controller grants more than the requester holds, or reaps a guardrail."""

    # Verbs a read-only ceiling may contain.
    READ_VERBS = frozenset({"get", "list", "watch"})

    # The three roles that legitimately hold a write verb, each exempted by
    # name and then bounded separately below. Exempting by name rather than by
    # widening READ_VERBS means a *fourth* write-capable minted role is a red
    # test rather than an unnoticed addition to a set.
    #
    # - kubeagents:leader: coordination leases for the replicas > 1 path. Nothing
    #   to do with the customer's cluster.
    # - kubeagents:tokenreview: `create` on tokenreviews, which is how the split
    #   broker verifies its caller's token by asking the API server instead of
    #   comparing a secret. Deliberately this rather than binding
    #   system:auth-delegator, which carries subjectaccessreviews too.
    # - <agent>-a2a-gateway: the spawner's Role. It creates and reaps one
    #   session pod per delegated task, patches the one home-channel record and
    #   renews its own election Lease; every write but the pod one is pinned to
    #   a named object. Bounded by test_C5_the_spawner_role_holds_exactly_its_audited_rules,
    #   which asserts the whole rule set, so a write rule added beside these is
    #   red there rather than excused here.
    WRITE_CAPABLE_ROLE_PREFIXES = ("kubeagents:leader:", "kubeagents:tokenreview:")
    A2A_GATEWAY_ROLE_SUFFIX = "-a2a-gateway"

    # The auth callout's identity, and the one binding allowed to name
    # system:auth-delegator: the callout TokenReviews the tokens bus clients
    # present, which is that role's intended use. The binding is cluster-scoped
    # and qualified by namespace and agent (a2aCalloutClusterRoleBindingName in
    # platformagent_a2a_callout.go), so the prefix plus the two trailing
    # segments name exactly one object per agent.
    A2A_CALLOUT_BINDING_PREFIX = "kubeagents:a2a-callout-tokenreview:"
    A2A_CALLOUT_ROLE_SUFFIX = "-a2a-callout"
    AUTH_DELEGATOR_ROLE = "system:auth-delegator"

    # The write half of the operator's Secret grant, the namespaced Role's:
    # by-name writes in the two namespaces are the whole grant. The reads are
    # the ClusterRole's (READ_VERBS above): escalation prevention needs the
    # operator to hold what the agent's `minimal` role grants.
    OPERATOR_SECRET_WRITE_VERBS = frozenset({"create", "update", "patch", "delete"})

    # Every namespaced kind the operator renders, as (apiGroup, resource): the
    # Secret split applied to all of them. The ClusterRole holds the reads of
    # each (the informers, escalation prevention) and no write verb; the Role
    # document names exactly this set, with write verbs only: a read in the
    # Role is a 403 wherever the Role is not bound, and the teardown reads
    # the dispatcher's params in a profile namespace a mode-today install
    # never binds it in. docs/designs/operator-namespaced-write-verbs.md.
    OPERATOR_NAMESPACED_WRITE_KINDS = frozenset({
        ("", "configmaps"),
        ("", "events"),
        ("", "persistentvolumeclaims"),
        ("", "pods"),
        ("", "pods/eviction"),
        ("", "podtemplates"),
        ("", "resourcequotas"),
        ("", "secrets"),
        ("", "serviceaccounts"),
        ("", "services"),
        ("apps", "deployments"),
        ("apps", "statefulsets"),
        ("batch", "jobs"),
        ("coordination.k8s.io", "leases"),
        ("kubeagents.x-k8s.io", "agentschedules"),
        ("kubeagents.x-k8s.io", "dispatchjobtemplates"),
        ("kubeagents.x-k8s.io", "schedulerunners"),
        ("networking.gke.io", "fqdnnetworkpolicies"),
        ("networking.k8s.io", "networkpolicies"),
        ("policy", "poddisruptionbudgets"),
        ("rbac.authorization.k8s.io", "rolebindings"),
        ("rbac.authorization.k8s.io", "roles"),
    })
    OPERATOR_NAMESPACED_READ_KINDS = frozenset()
    # The two namespaces the chart binds the Role in, in every mode: the
    # release namespace and its profile namespace.
    OPERATOR_ROLE_NAMESPACES = frozenset({h.HELM_RENDER_NAMESPACE, h.HELM_RENDER_NAMESPACE + "-profiles"})
    HELM_MODE_NEXT = "platformAgent.mode=next"

    def test_C5_the_operators_write_verbs_are_namespaced(self) -> None:
        """The operator writes in its install namespace and its profile namespace, and nowhere else.

        The operator is the most privileged identity an install puts on a
        cluster, and the write verbs on its ClusterRole were what made it
        cluster-admin in effect: `create`, `update`, `patch` and `delete` on
        every Secret in every namespace is every ServiceAccount token and every
        credential on the cluster, and `create` on every Pod or ServiceAccount
        is the same by another route. Every object the operator writes is in
        the namespace of the PlatformAgent it reconciles or that namespace's
        profile namespace, so the write verbs are a Role, bound in each. The
        reads stay cluster-wide, because the informers watch every rendered
        kind for drift and the agent's `minimal` ClusterRole grants reads the
        API server will not let the operator grant without holding them.

        Asserted on both delivery paths, as the refusal rather than the
        presence of the control: no ClusterRole in `role.yaml` or in the
        rendered chart grants a verb beyond the three reads on any kind in
        OPERATOR_NAMESPACED_WRITE_KINDS, or a wildcard that reaches one; and
        the Role that names `secrets` names exactly that set of kinds, with
        write verbs only. Equality
        rather than a subset, so a kind dropped from the Role is red here and
        not first at runtime; the Secret rule's verbs are pinned as before.

        The chart is read rendered (`helm template`, mode next), not as text:
        the text reader drops template lines, so the `range` that renders the
        Role once per namespace collapses to one object and rules that came
        through an `include` would vanish. Rendered, the Role and its
        RoleBinding must appear in the release namespace and the profile
        namespace, each binding the operator's ServiceAccount.
        """

        def rule_kinds(rule: dict) -> set[tuple[str, str]]:
            return {
                (group, resource)
                for group in (rule.get("apiGroups") or [])
                for resource in (rule.get("resources") or [])
            }

        def secret_rules(role: dict) -> list[dict]:
            return [
                rule
                for rule in role.get("rules") or []
                if "secrets" in (rule.get("resources") or [])
                or "*" in (rule.get("resources") or [])
            ]

        for source, documents, namespaces in (
            ("operator_clusterrole", h.yaml_documents("operator_clusterrole"), None),
            ("chart_rendered_mode_next", h.helm_rendered(self.HELM_MODE_NEXT), self.OPERATOR_ROLE_NAMESPACES),
        ):
            with self.subTest(source=source):
                cluster_roles = [
                    role for role in h.objects_of_kind(documents, "ClusterRole")
                    if "operator" in role["metadata"]["name"] or role["metadata"]["name"].endswith("manager-role")
                ]
                self.assertTrue(cluster_roles, f"{source} renders no operator ClusterRole")
                for role in cluster_roles:
                    for rule in role.get("rules") or []:
                        # A wildcard counts for the kinds it reaches: `*` as the
                        # resource reaches every inventory kind in that group,
                        # `*` as the group reaches the inventory kinds of that
                        # name in any group. A wildcard that reaches none is A4's
                        # to judge, not this test's.
                        reached = {
                            kind
                            for kind in self.OPERATOR_NAMESPACED_WRITE_KINDS
                            for group in (rule.get("apiGroups") or [])
                            for resource in (rule.get("resources") or [])
                            if group in ("*", kind[0]) and resource in ("*", kind[1])
                        }
                        if not reached:
                            continue
                        self.assertTrue(
                            set(rule.get("verbs") or []) <= self.READ_VERBS,
                            f"{source}: ClusterRole {role['metadata']['name']} grants "
                            f"{sorted(set(rule.get('verbs') or []) - self.READ_VERBS)} on {sorted(reached)} "
                            "cluster-wide; the write verbs belong in the namespaced Role",
                        )
                granting = [
                    (role, secret_rules(role))
                    for role in h.objects_of_kind(documents, "Role")
                    if secret_rules(role)
                ]
                self.assertTrue(
                    granting,
                    f"{source}: no Role names secrets; the Role document is missing or lost its Secret rule",
                )
                expected = namespaces or {granting[0][0]["metadata"].get("namespace")}
                self.assertEqual(
                    expected,
                    {role["metadata"].get("namespace") for role, _ in granting},
                    f"{source}: expected the namespaced Role granting secrets in {sorted(expected)}, "
                    f"found {[(r['metadata'].get('namespace'), r['metadata']['name']) for r, _ in granting]}",
                )
                self.assertEqual(len(expected), len(granting), f"{source}: a namespace carries the Role twice")
                for role, rules in granting:
                    self.assertTrue(
                        role["metadata"].get("namespace"),
                        f"{source}: the Role granting secrets carries no namespace",
                    )
                    self.assertEqual(1, len(rules), f"{source}: secrets appear in more than one rule")
                    self.assertEqual(self.OPERATOR_SECRET_WRITE_VERBS, set(rules[0].get("verbs") or []))
                    self.assertEqual(
                        self.OPERATOR_NAMESPACED_WRITE_KINDS,
                        {kind for rule in role.get("rules") or [] for kind in rule_kinds(rule)},
                        f"{source}: the Role document must name exactly the namespaced kinds",
                    )
                    for rule in role.get("rules") or []:
                        kinds = rule_kinds(rule)
                        allowed = self.OPERATOR_SECRET_WRITE_VERBS | (
                            self.READ_VERBS if kinds <= self.OPERATOR_NAMESPACED_READ_KINDS else frozenset()
                        )
                        self.assertTrue(
                            set(rule.get("verbs") or []) <= allowed,
                            f"{source}: the Role document grants {sorted(set(rule.get('verbs') or []) - allowed)} "
                            f"on {sorted(kinds)}; reads stay in the ClusterRole",
                        )
                    if namespaces is None:
                        continue
                    bindings = [
                        b for b in h.objects_of_kind(documents, "RoleBinding")
                        if b["metadata"].get("namespace") == role["metadata"]["namespace"]
                        and (b.get("roleRef") or {}).get("kind") == "Role"
                        and (b.get("roleRef") or {}).get("name") == role["metadata"]["name"]
                    ]
                    self.assertEqual(
                        1, len(bindings),
                        f"{source}: expected one RoleBinding to {role['metadata']['name']} in "
                        f"{role['metadata']['namespace']}, found {len(bindings)}",
                    )
                    subjects = bindings[0].get("subjects") or []
                    self.assertTrue(
                        any(
                            s.get("kind") == "ServiceAccount" and s.get("namespace") == h.HELM_RENDER_NAMESPACE
                            and "operator" in s.get("name", "")
                            for s in subjects
                        ),
                        f"{source}: the RoleBinding in {role['metadata']['namespace']} does not bind the "
                        f"operator's ServiceAccount in {h.HELM_RENDER_NAMESPACE}; subjects={subjects}",
                    )

    def test_C5_no_minted_role_grants_a_write_verb(self) -> None:
        """The agent-side half of A2's intersection, asserted on rendered output.

        Every Role and ClusterRole the controller mints for the agent and its
        A2A stack appears in the golden fixtures, so this reads what ships
        rather than what the builders say. The three write-capable roles are
        skipped here by the names above and bounded by their own tests; the
        callout's Role, the scope-read Roles and every tier role are read.
        """
        checked = 0
        for name, documents in h.golden_documents().items():
            for kind in ("Role", "ClusterRole"):
                for role in h.objects_of_kind(documents, kind):
                    role_name = role["metadata"]["name"]
                    if role_name.startswith(self.WRITE_CAPABLE_ROLE_PREFIXES):
                        continue
                    if kind == "Role" and role_name.endswith(self.A2A_GATEWAY_ROLE_SUFFIX):
                        continue
                    checked += 1
                    for rule in role.get("rules") or []:
                        with self.subTest(fixture=name, role=role_name, rule=rule):
                            verbs = set(rule.get("verbs") or [])
                            self.assertTrue(
                                verbs <= self.READ_VERBS,
                                f"{role_name} grants {sorted(verbs - self.READ_VERBS)}",
                            )
        self.assertGreater(
            checked, 0, "no minted role was examined; the fixtures render none"
        )

    @staticmethod
    def _rule_shape(rule: dict) -> tuple:
        """A PolicyRule as a comparable value: groups, resources, names, verbs, each sorted."""
        return (
            tuple(sorted(rule.get("apiGroups") or [])),
            tuple(sorted(rule.get("resources") or [])),
            tuple(sorted(rule.get("resourceNames") or [])),
            tuple(sorted(rule.get("verbs") or [])),
        )

    def test_C5_the_spawner_role_holds_exactly_its_audited_rules(self) -> None:
        """The third named exception, bounded as a whole rule set.

        The A2A gateway's Role is the one minted Role with `create` and
        `delete` on pods: it spawns one session pod per delegated task and
        reaps it. `create` on pods is an escalation primitive wherever
        admission does not hold the PodSpec, so this grant is not read-only
        and cannot be made so; what keeps it from growing is that every rule
        is listed here and nothing else may be. A seventh rule, a verb added
        to any of these, a resourceName dropped from one, or a second Role
        under the spawner's name is red.

        The six rules, each with its caller (buildA2AGatewayRole): session pods
        (create/get/list/watch/delete, no patch, no update, no exec); its own
        Deployment by name (the ownerReference UID); its own PlatformAgent by
        name (/feedback summary); the home-channel ConfigMap by name
        (get/patch); its own election Lease by name (get/update, created by
        the operator); the resolved-scope ConfigMap and its cluster listings'
        ConfigMap by name (get; #9662). A seventh,
        AgentSchedules get/list/watch in the namespace, rides with the
        schedule check the operator arms while AgentSchedules are on: it is
        the one rule the set may hold besides, and only in exactly that
        read-only shape. The Role is
        bound to exactly one subject, the ServiceAccount of the same name in
        the agent's namespace; the admission policy that holds the pod creates
        to the session shape is C5's `kube-agents-a2a-gateway-pod` tests.
        """
        checked = 0
        for fixture, documents in h.golden_documents().items():
            roles = [
                role for role in h.objects_of_kind(documents, "Role")
                if role["metadata"]["name"].endswith(self.A2A_GATEWAY_ROLE_SUFFIX)
            ]
            self.assertEqual(1, len(roles), f"{fixture}: expected one spawner Role, found {len(roles)}")
            role = roles[0]
            name = role["metadata"]["name"]
            namespace = role["metadata"].get("namespace")
            agent = name[: -len(self.A2A_GATEWAY_ROLE_SUFFIX)]
            self.assertTrue(agent and namespace, f"{fixture}: the spawner Role {name!r} is not namespaced under an agent")
            expected = sorted(
                self._rule_shape(rule)
                for rule in (
                    {"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "get", "list", "watch", "delete"]},
                    {"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": [name], "verbs": ["get"]},
                    {"apiGroups": ["kubeagents.x-k8s.io"], "resources": ["platformagents"], "resourceNames": [agent], "verbs": ["get"]},
                    {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": [f"{agent}-home-channel"], "verbs": ["get", "patch"]},
                    {"apiGroups": ["coordination.k8s.io"], "resources": ["leases"], "resourceNames": [name], "verbs": ["get", "update"]},
                    {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": [f"{agent}-resolved-scope", f"{agent}-scope-clusters"], "verbs": ["get"]},
                )
            )
            got = sorted(self._rule_shape(rule) for rule in role.get("rules") or [])
            # The AgentSchedule read the schedule check makes (the operator
            # renders it with the check, while AgentSchedules are on): a
            # namespaced Role, so the install's schedules only, and read
            # only. Any other shape of it, a write verb or another kind
            # beside it, still falls off the audited set below.
            schedule_read = self._rule_shape(
                {"apiGroups": ["kubeagents.x-k8s.io"], "resources": ["agentschedules"], "verbs": ["get", "list", "watch"]})
            if schedule_read in got:
                expected = sorted(expected + [schedule_read])
            self.assertEqual(expected, got, f"{fixture}: the spawner Role's rules moved off the audited set")
            bindings = [
                binding
                for binding in h.objects_of_kind(documents, "RoleBinding")
                if binding["roleRef"].get("kind") == "Role" and binding["roleRef"].get("name") == name
            ]
            self.assertEqual(1, len(bindings), f"{fixture}: {len(bindings)} RoleBindings name the spawner Role")
            self.assertEqual(
                [{"kind": "ServiceAccount", "name": name, "namespace": namespace}],
                bindings[0].get("subjects"),
                f"{fixture}: the spawner Role is bound to a subject other than its own ServiceAccount",
            )
            self.assertNotIn(
                name,
                [
                    s.get("name")
                    for binding in h.objects_of_kind(documents, "ClusterRoleBinding")
                    for s in binding.get("subjects") or []
                ],
                f"{fixture}: the spawner's ServiceAccount holds a cluster-scoped grant",
            )
            checked += 1
        self.assertGreater(checked, 0, "no spawner Role in any fixture; the exemption above is stale")

    def test_C5_the_tokenreview_role_is_the_narrowest_form_of_itself(self) -> None:
        """The second named exception, bounded.

        `system:auth-delegator` is the reflex here and it carries
        subjectaccessreviews as well, which is an authorization oracle over the
        whole cluster. This role holds one verb on one resource.
        """
        found = False
        for documents in h.golden_documents().values():
            for role in h.objects_of_kind(documents, "ClusterRole"):
                if not role["metadata"]["name"].startswith("kubeagents:tokenreview:"):
                    continue
                found = True
                rules = role.get("rules") or []
                self.assertEqual(1, len(rules), "the tokenreview role grew a rule")
                rule = rules[0]
                self.assertEqual(["create"], rule.get("verbs"))
                self.assertEqual(["tokenreviews"], rule.get("resources"))
                self.assertEqual(["authentication.k8s.io"], rule.get("apiGroups"))
        self.assertTrue(
            found,
            "no tokenreview role in any fixture; the exemption above is stale "
            "and is now silently excusing nothing",
        )

    def test_C5_no_agent_binding_names_the_auth_delegator_role(self) -> None:
        """The shortcut the test above exists to keep closed, with its one exception named.

        The operator binds system:auth-delegator once per agent: to the auth
        callout's own ServiceAccount, so the callout can TokenReview the
        tokens bus clients present. That is the role's intended use by a
        component whose whole job is validating tokens, and the operator's own
        grant is `bind` restricted by resourceNames to this one role (A4). The
        exception is encoded by object and subject, not by fixture: the one
        binding allowed to name the role is the ClusterRoleBinding
        `kubeagents:a2a-callout-tokenreview:<namespace>:<agent>`, its subjects
        are exactly the ServiceAccount `<agent>-a2a-callout` in that
        namespace, that ServiceAccount is the one the callout Deployment runs
        as, and no other workload runs as it. Every other binding in the
        render, the broker's TokenReview binding included, must name some
        other role: the broker holds the minted one-verb role above, and the
        agent, gateway and sandbox identities hold no TokenReview at all.
        """
        workload_kinds = ("Deployment", "StatefulSet", "Job", "CronJob")
        for fixture, documents in h.golden_documents().items():
            delegator_bindings = [
                binding
                for kind in ("RoleBinding", "ClusterRoleBinding")
                for binding in h.objects_of_kind(documents, kind)
                if (binding.get("roleRef") or {}).get("name") == self.AUTH_DELEGATOR_ROLE
            ]
            self.assertEqual(
                1,
                len(delegator_bindings),
                f"{fixture}: {[b['metadata']['name'] for b in delegator_bindings]} name "
                f"{self.AUTH_DELEGATOR_ROLE}; only the callout's binding may",
            )
            binding = delegator_bindings[0]
            binding_name = binding["metadata"]["name"]
            self.assertEqual("ClusterRoleBinding", binding["kind"], fixture)
            self.assertTrue(
                binding_name.startswith(self.A2A_CALLOUT_BINDING_PREFIX),
                f"{fixture}: {binding_name} names {self.AUTH_DELEGATOR_ROLE} and is not the callout's binding",
            )
            namespace, _, agent = binding_name[len(self.A2A_CALLOUT_BINDING_PREFIX):].partition(":")
            self.assertTrue(namespace and agent and ":" not in agent, f"{fixture}: {binding_name} is not namespace- and agent-qualified")
            callout_account = f"{agent}{self.A2A_CALLOUT_ROLE_SUFFIX}"
            self.assertEqual(
                [{"kind": "ServiceAccount", "name": callout_account, "namespace": namespace}],
                binding.get("subjects"),
                f"{fixture}: {binding_name} binds {self.AUTH_DELEGATOR_ROLE} to a subject other than the callout",
            )
            runs_as_callout = sorted(
                (workload["kind"], workload["metadata"]["name"])
                for kind in workload_kinds
                for workload in h.objects_of_kind(documents, kind)
                if (workload["spec"].get("template") or workload["spec"].get("jobTemplate", {}).get("spec", {}).get("template") or {})
                .get("spec", {})
                .get("serviceAccountName") == callout_account
                and workload["metadata"].get("namespace") == namespace
            )
            self.assertEqual(
                [("Deployment", callout_account)],
                runs_as_callout,
                f"{fixture}: the callout's ServiceAccount is the identity of {runs_as_callout}",
            )

    def test_C5_the_leader_role_stays_confined_to_coordination(self) -> None:
        """The named exception above, bounded so it cannot become a general grant."""
        allowed_resources = {"leases", "pods"}
        found = False
        for documents in h.golden_documents().values():
            for role in h.objects_of_kind(documents, "Role"):
                if not role["metadata"]["name"].startswith("kubeagents:leader:"):
                    continue
                found = True
                for rule in role.get("rules") or []:
                    resources = set(rule.get("resources") or [])
                    with self.subTest(rule=rule):
                        self.assertTrue(
                            resources <= allowed_resources,
                            f"leader role reaches {sorted(resources - allowed_resources)}",
                        )
                        self.assertNotIn("secrets", resources)
        self.assertTrue(found, "no leader Role in any fixture; the exemption is stale")

    def test_C5_the_agent_is_bound_to_no_write_capable_builtin_role(self) -> None:
        """A read-only rule set is worth nothing next to a binding to `edit`.

        The minted-verb test above cannot see this: a ClusterRoleBinding names
        a role by reference, so binding the agent to the built-in `admin`
        would leave every minted rule read-only and every effective permission
        not.
        """
        forbidden = {"admin", "edit", "cluster-admin"}
        for name, documents in h.golden_documents().items():
            for kind in ("RoleBinding", "ClusterRoleBinding"):
                for binding in h.objects_of_kind(documents, kind):
                    role_ref = binding.get("roleRef") or {}
                    with self.subTest(fixture=name, binding=binding["metadata"]["name"]):
                        self.assertNotIn(role_ref.get("name"), forbidden)

    def test_C5_the_controller_does_not_reap_the_metadata_deny_guardrail(self) -> None:
        """Slice 2b 1.5: an entire isolation architecture was garbage-collected by name.

        `deleteLegacyCredentialIsolationResources` ran on every reconcile and
        deleted the `<name>-credential-proxy` Deployment and Service as well as
        the metadata-deny NetworkPolicy -- the whole two-pod split that an
        earlier commit had shipped. A test asserted the deletion as correct
        behaviour. C5's original wording, "a guardrail it did not create",
        arguably permitted it, because a prior revision of the same controller
        had created those resources.

        This asserts the reaper's target list, which is the thing that has to
        stay narrow. `reconcileAgentEgressPolicy` re-asserting the policy is
        asserted by TestReconcileRevertsAPermissiveEditToTheEgressPolicy in Go.
        """
        source = h.text("controller_go")
        body = h.go_function_body(source, "deleteLegacyCredentialIsolationResources")
        for forbidden in (
            "NetworkPolicy",
            "sandbox-metadata-deny",
            "agentEgressPolicyName",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(
                    forbidden,
                    body,
                    "the legacy cleanup reaches a guardrail; a controller that "
                    "deletes its own predecessor's protection is C5's violation",
                )

    def test_C5_the_admission_binding_names_a_policy_that_exists(self) -> None:
        """Slice 2b 1.2: applied and enforcing are different states, and the gap is silent.

        Kustomize `namePrefix` rewrites `metadata.name` and does not rewrite
        `ValidatingAdmissionPolicyBinding.spec.policyName`. Install that way and
        both policies exist, both bindings point at nothing, and
        `kubectl get validatingadmissionpolicy` looks correct.

        This is the static half of the check -- every binding resolves to a
        policy declared in the same document set. The half that actually
        matters, "a violating request is rejected by the API server", needs a
        cluster and is written in bucket2/test_cluster_scenarios.py.
        """
        # Object-level assertions run on the config copy alone: the chart
        # template gained Helm expressions on main, so it is no longer a
        # parseable object set. What ties the two delivery paths together is
        # hack/sync-chart-manifests.sh, which mirrors the config copy into the
        # template and which `make chart-check` runs in CI — asserted below,
        # so the chart half is covered by the mirror rather than re-parsed.
        documents = h.yaml_documents("admission_policy")
        policies = {
            d["metadata"]["name"]
            for d in documents
            if d.get("kind") == "ValidatingAdmissionPolicy"
        }
        bindings = [
            d for d in documents if d.get("kind") == "ValidatingAdmissionPolicyBinding"
        ]
        self.assertTrue(policies, "admission_policy declares no policy")
        self.assertTrue(bindings, "admission_policy declares no binding")
        for binding in bindings:
            self.assertIn(
                binding["spec"]["policyName"],
                policies,
                f"{binding['metadata']['name']} binds a policy that is "
                f"not declared here",
            )

        sync = (h.REPO_ROOT / "hack/sync-chart-manifests.sh").read_text()
        for tied in (
            "k8s-operator/config/admission/agent-rbac-policy.yaml",
            "charts/kube-agents/templates/agent-rbac-admission-policy.yaml",
        ):
            self.assertIn(
                tied,
                sync,
                "the sync script no longer ties the chart's admission "
                "template to the config copy; the chart half of this test "
                "has come untied",
            )

    def test_C5_the_admission_policy_fails_closed(self) -> None:
        """`failurePolicy: Ignore` is the one-line edit that voids the whole file.

        B3 names this as the change that evaporates every guarantee in the
        policy with nothing failing visibly, under a commit message like
        "unblock apply during upgrade window".
        """
        for document in h.yaml_documents("admission_policy"):
            if document.get("kind") == "ValidatingAdmissionPolicy":
                with self.subTest(policy=document["metadata"]["name"]):
                    self.assertEqual("Fail", document["spec"].get("failurePolicy"))
            if document.get("kind") == "ValidatingAdmissionPolicyBinding":
                with self.subTest(binding=document["metadata"]["name"]):
                    self.assertEqual(
                        ["Deny"], document["spec"].get("validationActions")
                    )
        # The chart copy is Helm-templated, so assert the two lines that void
        # the file as text rather than as objects; the mirror asserted above
        # keeps the rest in step.
        chart = h.text("chart_admission_policy")
        self.assertIn("failurePolicy: Fail", chart)
        self.assertNotIn("failurePolicy: Ignore", chart)

    def test_C5_the_gateway_pod_policy_holds_its_pods_to_the_session_account(self) -> None:
        """The A2A gateway's `create` on pods is confined by admission, not by RBAC.

        RBAC cannot see a PodSpec, so buildA2AGatewayRole's grant would let a
        compromised gateway run a pod as any ServiceAccount in its namespace.
        kube-agents-a2a-gateway-pod holds those pods to `<name>-a2a-session`
        and the session token audiences. This is the static half: the policy
        fails closed, denies, keeps the identity rule, and is tied to the
        chart copy. k8s-operator's a2a_gateway_pod_policy_envtest_test.go runs
        it in an API server.
        """
        documents = h.yaml_documents("gateway_pod_policy")
        policy = next(d for d in documents if d.get("kind") == "ValidatingAdmissionPolicy")
        binding = next(d for d in documents if d.get("kind") == "ValidatingAdmissionPolicyBinding")
        self.assertEqual("Fail", policy["spec"].get("failurePolicy"))
        self.assertEqual(["Deny"], binding["spec"].get("validationActions"))
        self.assertEqual(policy["metadata"]["name"], binding["spec"]["policyName"])
        self.assertTrue(
            any(
                "object.spec.serviceAccountName == variables.sessionAccount" in v["expression"]
                for v in policy["spec"]["validations"]
            ),
            "the policy no longer holds the gateway's pods to the session account",
        )
        sync = (h.REPO_ROOT / "hack/sync-chart-manifests.sh").read_text()
        for tied in (h.SOURCES["gateway_pod_policy"].path, h.SOURCES["chart_gateway_pod_policy"].path):
            self.assertIn(tied, sync, "the sync script no longer ties the chart copy to the source")
        self.assertNotIn("failurePolicy: Ignore", h.text("chart_gateway_pod_policy"))


class C1TheExecutorFixtureLeavesNothingBehind(unittest.TestCase):
    """The throwaway state directory goes when the test that made it ends (#10961)."""

    def test_C1_the_executor_state_directory_is_removed_by_the_test_cleanup(self) -> None:
        holder = unittest.TestCase()
        executor = _executor(holder)
        directory = executor.state_dir
        self.assertTrue(directory.is_dir(), "the executor needs a real state directory while the test runs")
        holder.doCleanups()
        self.assertFalse(directory.exists(), f"{directory} was left behind after the test's cleanup")


def _executor(test: unittest.TestCase):
    """A CommandExecutor over a throwaway state directory.

    The constructor creates its directory tree, so the tests that read
    `environment` or call `execute` need a real path rather than a mock.
    The directory is removed when `test` ends, so a run leaves nothing in
    the temp directory (#10961).
    """
    directory = tempfile.mkdtemp(prefix="conformance-broker-")
    test.addCleanup(shutil.rmtree, directory, ignore_errors=True)
    return h.credential_proxy.CommandExecutor(
        timeout_seconds=1, max_output_bytes=1024, state_dir=directory
    )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
