"""The web console's chart wiring keeps it reachable only through port-forward.

The console holds the Platform Agent's API key and has no login of its own, so
its access boundary is the chart: a ClusterIP Service whose type cannot be
changed, and a NetworkPolicy that refuses ingress from every other pod. A
values knob that reopened `LoadBalancer`, or a template that dropped the
policy, would let any workload — or any host — drive the agent through it.

It also pins the two wiring mistakes the first version shipped: a Session KV
URL (that server listens on the agent pod's loopback and no other pod can reach
it) and a LiteLLM fallback that answered as the bare model, not the agent.

The insights banner adds three things checked here: env that carries the model
and the install-time identity, a headless Service the console resolves to find
every LiteLLM replica, and the model helper both templates share so the banner
names the model LiteLLM serves.

`helm` is not installed on the runner that executes this suite, so this reads
the templates and the schema rather than a real render, the way
test_chart_topology_spread.py does. The render tests at the end run only where
helm is installed.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_web_console.py' -v
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._autopilot import gib_per_vcpu, gib_per_vcpu_in_band
from tests.testing.release import parse_required_release_images
CHART_DIR = REPO_ROOT / "charts" / "kube-agents"
TEMPLATE = CHART_DIR / "templates" / "web-console.yaml"
LITELLM_TEMPLATE = CHART_DIR / "templates" / "litellm.yaml"
HELPERS = CHART_DIR / "templates" / "_helpers.tpl"
VALUES = CHART_DIR / "values.yaml"
SCHEMA = CHART_DIR / "values.schema.json"
IMAGES = REPO_ROOT / "images.json"
RELEASE_COMMON = REPO_ROOT / "scripts" / "release" / "common.sh"
PUBLISH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "docker-publish-ghcr.yml"

IMAGE_NAME = "web-console"
DOCKERFILE = "a2a/Dockerfile.web-console"
MODEL_HELPER = 'include "kube-agents.litellmModel" .'
INSIGHTS_ENV = ("MODEL_NAME", "MODEL_PROVIDER", "LITELLM_PEERS_HOST", "AGENT_KSA", "AGENT_GSA", "AGENT_ROLES")
HELM_REQUIRED = (
    "--set", "platformAgent.harness.clusterName=c1",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=p",
)


def _documents(text: str) -> list[str]:
    """The template's YAML documents, Helm directives and comments stripped."""
    body = re.sub(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", "", text, flags=re.S)
    return [d for d in body.split("\n---\n") if d.strip()]


def _plain_yaml(doc: str) -> str:
    """A document parseable as YAML: directive-only lines dropped, inline ones stubbed."""
    lines = [l for l in doc.splitlines() if not re.fullmatch(r"\s*\{\{.*\}\}\s*", l)]
    return re.sub(r"\{\{.*?\}\}", "x", "\n".join(lines))


def _kind(doc: str) -> str:
    match = re.search(r"^kind:\s*(\S+)", doc, flags=re.M)
    return match.group(1) if match else ""


class WebConsoleChartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.template = TEMPLATE.read_text()
        cls.raw_docs = _documents(cls.template)
        cls.docs = {}
        cls.headless = None
        for doc in cls.raw_docs:
            if "clusterIP: None" in doc:
                cls.headless = doc
                continue
            cls.docs.setdefault(_kind(doc), doc)

    def test_service_type_is_a_literal_cluster_ip(self) -> None:
        # The fourth document is the headless LiteLLM peers Service the console
        # resolves to reach each LiteLLM pod; the rest are the console's
        # environment service account and RBAC bindings.
        self.assertEqual(
            [_kind(d) for d in self.raw_docs],
            ["Deployment", "Service", "NetworkPolicy", "Service", "ServiceAccount", "ClusterRole",
             "ClusterRoleBinding", "Role", "RoleBinding"],
        )
        self.assertIn("clusterIP: None", self.raw_docs[3])
        service = self.docs["Service"]
        self.assertRegex(service, r"(?m)^\s+type: ClusterIP$")
        self.assertRegex(service, r"(?m)^\s+port: 8080$")
        self.assertNotIn(".Values.webConsole.service", self.template)
        self.assertNotIn("nodePort", self.template)

    def test_schema_refuses_a_service_type(self) -> None:
        schema = json.loads(SCHEMA.read_text())
        web_console = schema["properties"]["webConsole"]
        self.assertFalse(web_console.get("additionalProperties", True))
        self.assertNotIn("service", web_console["properties"])
        values = yaml.safe_load(VALUES.read_text())
        self.assertNotIn("service", values["webConsole"])

    def test_network_policy_refuses_all_ingress(self) -> None:
        self.assertIn("NetworkPolicy", self.docs, "the console renders without its NetworkPolicy")
        policy = yaml.safe_load(_plain_yaml(self.docs["NetworkPolicy"]))
        spec = policy["spec"]
        self.assertIn("Ingress", spec["policyTypes"])
        self.assertEqual(spec.get("ingress"), [], "the policy admits some ingress")
        deployment = yaml.safe_load(_plain_yaml(self.docs["Deployment"]))
        self.assertEqual(
            spec["podSelector"]["matchLabels"],
            deployment["spec"]["selector"]["matchLabels"],
            "policy podSelector.matchLabels does not equal Deployment selector.matchLabels",
        )
        self.assertEqual(
            spec["podSelector"]["matchLabels"]["app.kubernetes.io/name"],
            deployment["spec"]["template"]["metadata"]["labels"].get("app.kubernetes.io/name"),
        )
        self.assertIn('{{- include "kube-agents.labels" . | nindent 8 }}', self.docs["Deployment"])

    def test_console_chats_only_through_the_agent_gateway(self) -> None:
        # Chat turns go to Hermes. LITELLM_PEERS_HOST reads LiteLLM's metrics,
        # and LITELLM_URL is read by one route, POST /api/assist, which edits
        # a feedback draft's wording with a single completion; neither carries
        # a chat turn, and Session KV and the proxy port stay out.
        deployment = self.docs["Deployment"]
        self.assertIn("HERMES_URL", deployment)
        self.assertRegex(deployment, r"svc\.cluster\.local:8642")
        for gone in ("SESSION_KV", "8699", ":4000", "LITELLM_BASE", "OPENAI_"):
            self.assertNotIn(gone, deployment, f"the console still wires {gone}")
        self.assertEqual(deployment.count("inference-gateway"), 1, "the gateway URL is wired once, for /api/assist")

    def test_insights_env_is_wired(self) -> None:
        deployment = self.docs["Deployment"]
        for name in INSIGHTS_ENV:
            self.assertRegex(deployment, rf"(?m)^\s+- name: {name}$", f"{name} is not set on the console")
        litellm_only = re.search(
            r"\{\{- if \.Values\.litellm\.enabled \}\}(.*?)\{\{- end \}\}", deployment, flags=re.S
        )
        self.assertIsNotNone(litellm_only, "the LiteLLM env is not guarded by litellm.enabled")
        for name in ("MODEL_NAME", "MODEL_PROVIDER", "LITELLM_PEERS_HOST"):
            self.assertIn(f"name: {name}", litellm_only.group(1))
        self.assertIn(".Values.platformAgent.security.serviceAccountName", deployment)
        self.assertIn('join "," ($identity.roles | default list)', deployment)

    def test_model_helper_is_shared_with_litellm(self) -> None:
        helpers = HELPERS.read_text()
        self.assertIn('define "kube-agents.litellmModel"', helpers)
        self.assertIn("$defaultModels := dict", helpers)
        litellm = LITELLM_TEMPLATE.read_text()
        self.assertIn(MODEL_HELPER, litellm)
        self.assertNotIn("$defaultModels := dict", litellm, "litellm.yaml keeps a second copy of the defaults")
        self.assertIn(MODEL_HELPER, self.docs["Deployment"])

    def test_headless_service_finds_the_litellm_pods(self) -> None:
        self.assertIsNotNone(self.headless, "no headless Service for the LiteLLM replicas")
        service = yaml.safe_load(_plain_yaml(self.headless))
        self.assertEqual(service["kind"], "Service")
        self.assertEqual(service["spec"]["clusterIP"], "None")
        self.assertEqual([p["port"] for p in service["spec"]["ports"]], [8080])
        litellm = LITELLM_TEMPLATE.read_text()
        for key, value in service["spec"]["selector"].items():
            self.assertRegex(
                litellm,
                rf"(?s)kind: Deployment.*?selector:\s*\n\s*matchLabels:\s*\n\s*{key}: {value}\n",
                f"the LiteLLM Deployment does not select on {key}: {value}",
            )
        # Rendered only inside the console's own guard and LiteLLM's.
        self.assertRegex(
            self.template,
            r"(?s)\{\{- if \.Values\.litellm\.enabled \}\}\s*---\s*\{\{- /\*.*?\*/\}\}\s*apiVersion: v1\s*kind: Service",
        )

    def test_litellm_policy_admits_the_console(self) -> None:
        # The metrics fetch crosses litellm-policy. Both copies (this chart's
        # and the operator's) admit every pod in the namespace on 8080.
        litellm = LITELLM_TEMPLATE.read_text()
        self.assertRegex(litellm, r"(?s)ingress:\s*\n\s*- from:\s*\n\s*- podSelector: \{\}\s*\n\s*ports:\s*\n\s*- port: 8080")
        operator = (REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_litellm_policy.go").read_text()
        self.assertRegex(operator, r"(?s)tcpPort\(litellmPort\),.*?PodSelector: &metav1\.LabelSelector\{\}")
        policy = yaml.safe_load(_plain_yaml(self.docs["NetworkPolicy"]))
        self.assertEqual(policy["spec"]["policyTypes"], ["Ingress"], "the console's policy now restricts egress")

    def test_schema_bounds_the_agent_identity(self) -> None:
        schema = json.loads(SCHEMA.read_text())
        identity = schema["properties"]["webConsole"]["properties"]["agentIdentity"]
        self.assertFalse(identity.get("additionalProperties", True))
        self.assertEqual(identity["properties"]["gcpServiceAccount"]["type"], "string")
        self.assertEqual(identity["properties"]["roles"]["type"], "array")
        values = yaml.safe_load(VALUES.read_text())["webConsole"]["agentIdentity"]
        self.assertEqual(values, {"gcpServiceAccount": "", "roles": []})
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        whole = json.loads(SCHEMA.read_text())
        ok = {"webConsole": {"agentIdentity": {"gcpServiceAccount": "a@p.iam.gserviceaccount.com", "roles": ["roles/x"]}}}
        jsonschema.validate(ok, whole)
        for bad in (
            {"gcpServiceAccount": 1},
            {"roles": "roles/x"},
            {"roles": ["a,b"]},
            {"roles": [""]},
            {"user": "someone"},
        ):
            with self.subTest(bad=bad), self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate({"webConsole": {"agentIdentity": bad}}, whole)

    def test_replica_count_is_not_a_value(self) -> None:
        values = yaml.safe_load(VALUES.read_text())
        self.assertNotIn("replicaCount", values["webConsole"])
        self.assertRegex(self.docs["Deployment"], r"(?m)^\s+replicas: 1$")

    def test_resources_are_sized_for_an_autopilot_clamp(self) -> None:
        """GKE Autopilot without Pod bursting sets each limit to its request, so the
        request is what the console runs under. The pinned pair, both limits declared, the
        requests inside the 1 to 6.5 GiB per vCPU band Autopilot admits unchanged, and the
        memory limit handed to the binary from the container's own limits.memory."""
        resources = yaml.safe_load(VALUES.read_text())["webConsole"]["resources"]
        self.assertEqual(
            resources,
            {
                "requests": {"cpu": "100m", "memory": "128Mi"},
                "limits": {"cpu": "500m", "memory": "256Mi"},
            },
        )
        ratio = gib_per_vcpu(resources["requests"]["cpu"], resources["requests"]["memory"])
        self.assertTrue(gib_per_vcpu_in_band(ratio), ratio)
        self.assertRegex(
            self.docs["Deployment"],
            r"(?m)^\s+- name: WEB_CONSOLE_MEMORY_LIMIT_BYTES\n\s+valueFrom:\n\s+resourceFieldRef:\n\s+resource: limits\.memory$",
        )

    def test_quota_preflight_counts_the_console(self) -> None:
        self.assertRegex(
            HELPERS.read_text(),
            # kube-agents.chartWorkloads, which the preflight and the operator's chart-pods
            # count both read (#4893).
            r'(?s)if \.Values\.webConsole\.enabled -\}\}(?:(?!\{\{- end).)*append \$w \(dict "name" "web-console" "standing" true "values" \.Values\.webConsole ',
        )

    def test_off_by_default(self) -> None:
        values = yaml.safe_load(VALUES.read_text())
        self.assertIs(values["webConsole"]["enabled"], False)

    def test_refuses_to_render_without_the_agent(self) -> None:
        # A console with no Platform Agent renders a Deployment whose secret
        # ref and upstream Service do not exist; it fails at render instead.
        self.assertRegex(
            self.template,
            r'(?s)if \.Values\.webConsole\.enabled \}\}\s*\{\{- if not \.Values\.platformAgent\.enabled \}\}\s*\{\{- fail ',
        )

    def test_no_access_widening_knobs(self) -> None:
        self.assertNotIn("ALLOWED_HOSTS", self.template)
        # The one env that carries hosts appears once, inside the
        # webConsole.gateway conditional.
        self.assertEqual(self.template.count("- name: GATEWAY_HOSTS"), 1)
        self.assertRegex(
            self.template,
            r'(?s)\{\{- if \$gateway \}\}\s*- name: GATEWAY_HOSTS\s*value: \{\{ join "," \$gateway\.hosts \| quote \}\}\s*'
            r"\{\{- if \$identityToken \}\}\s*- name: GATEWAY_IDENTITY_TOKEN\s*value: \{\{ toJson \$identityToken \| quote \}\}\s*\{\{- end \}\}\s*\{\{- end \}\}",
        )
        self.assertEqual(self.template.count("- name: GATEWAY_IDENTITY_TOKEN"), 1)
        self.assertIn("{{- $gateway := .Values.webConsole.gateway }}", self.template)
        self.assertFalse((CHART_DIR / "values-poc.yaml").exists(), "values-poc.yaml bypasses install.sh")

    def test_environment_role_grants_only_platformagent_agentprofile_and_replicaset_access(self) -> None:
        role = yaml.safe_load(_plain_yaml(self.docs["Role"]))
        resources = [tuple(r.get("resources", ())) for r in role["rules"]]
        self.assertEqual(resources, [("platformagents",), ("agentprofiles",), ("replicasets",)])
        ap_rule = next(r for r in role["rules"] if r.get("resources") == ["agentprofiles"])
        self.assertEqual(ap_rule.get("apiGroups"), ["kubeagents.x-k8s.io"])
        self.assertEqual(ap_rule.get("verbs"), ["get", "list"])
        self.assertNotIn("resourceNames", ap_rule)
        cluster_role = yaml.safe_load(_plain_yaml(self.docs["ClusterRole"]))
        for rule in cluster_role["rules"] + role["rules"]:
            if "pods" in rule.get("resources", ()):
                self.assertEqual(rule.get("verbs"), ["list"])
        binding = yaml.safe_load(_plain_yaml(self.docs["RoleBinding"]))
        self.assertIn("subjects", binding)
        self.assertNotIn("subjects", binding.get("roleRef", {}))

    def test_latest_tag_is_pulled_every_time(self) -> None:
        # A node that cached `latest` never picks up a new build under IfNotPresent,
        # and an integer tag must be cast to string before `eq $tag "latest"`.
        self.assertIn('| default .Chart.AppVersion | toString }}', self.template)
        self.assertIn('(ternary "Always" "IfNotPresent" (eq $tag "latest"))', self.template)
        self.assertEqual(yaml.safe_load(VALUES.read_text())["webConsole"]["image"]["pullPolicy"], "")

    def test_image_inventory_renders_the_console(self) -> None:
        self.assertRegex(
            (REPO_ROOT / "hack" / "check-image-inventory.sh").read_text(),
            r"(?m)^check_toggle webConsole --set webConsole\.enabled=true$",
        )

    def test_image_pull_secrets_helper_is_not_double_wrapped(self) -> None:
        # kube-agents.imagePullSecrets already emits `imagePullSecrets:`, so
        # wrapping it in a second `imagePullSecrets:` key nests a map under a
        # list field and breaks Deployment rendering when pull secrets are set.
        deployment = self.docs["Deployment"]
        self.assertIn(
            '{{- with (include "kube-agents.imagePullSecrets" .) }}\n'
            "      {{- . | nindent 6 }}\n"
            "      {{- end }}",
            deployment,
        )
        self.assertNotRegex(deployment, r"(?m)^\s*imagePullSecrets:\s*$")

    def test_peers_service_truncates_release_name_before_suffix(self) -> None:
        # Truncating the full "<release>-web-console-litellm-peers" string at
        # 63 characters turns a 50- or 51-character release name into
        # "<release>-web-console", colliding with the console's own Service.
        # Both Services truncate the release prefix before appending their suffix.
        self.assertIn(
            '{{- $name := printf "%s-web-console" (.Release.Name | trunc 51 | trimSuffix "-") }}',
            self.template,
        )
        self.assertIn(
            '{{- $peersName := printf "%s-web-console-litellm-peers" (.Release.Name | trunc 37 | trimSuffix "-") }}',
            self.template,
        )

    def test_chat_platform_env_is_wired_from_integration(self) -> None:
        deployment = self.docs["Deployment"]
        self.assertIn("name: CHAT_PLATFORM", deployment)
        for platform in ("$integ.slack", "$integ.googleChat"):
            self.assertIn(platform, self.template)
        # The relay delivers to Slack and Google Chat only, so Teams alone
        # must not make the agent-session threads read-only.
        self.assertNotIn("$integ.teams", self.template)


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class WebConsoleRenderTest(unittest.TestCase):
    """A real render, where helm is installed."""

    def _render(self, *values: str, release: str = "t") -> list[dict]:
        out = subprocess.run(
            ["helm", "template", release, str(CHART_DIR), "-n", "ns", *HELM_REQUIRED, *values],
            capture_output=True, text=True, check=True,
        ).stdout
        return [d for d in yaml.safe_load_all(out) if d]

    def _headless(self, docs: list[dict]) -> list[dict]:
        return [d for d in docs if d["kind"] == "Service" and d["spec"].get("clusterIP") == "None"]

    def _console_env(self, docs: list[dict]) -> dict[str, str]:
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-web-console")
        return {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}

    def test_memory_limit_reaches_the_console_from_its_own_limit(self) -> None:
        docs = self._render("--set", "webConsole.enabled=true")
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-web-console")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e for e in container["env"]}
        self.assertEqual(
            env["WEB_CONSOLE_MEMORY_LIMIT_BYTES"]["valueFrom"],
            {"resourceFieldRef": {"resource": "limits.memory"}},
        )
        self.assertEqual(container["resources"]["limits"]["memory"], "256Mi")

    def test_headless_service_only_with_both_toggles(self) -> None:
        self.assertEqual(self._headless(self._render()), [])
        self.assertEqual(self._headless(self._render("--set", "webConsole.enabled=true", "--set", "litellm.enabled=false")), [])
        both = self._headless(self._render("--set", "webConsole.enabled=true"))
        self.assertEqual(len(both), 1)
        self.assertEqual(both[0]["spec"]["selector"], {"app": "litellm"})

    def test_env_carries_model_and_identity(self) -> None:
        env = self._console_env(self._render(
            "--set", "webConsole.enabled=true",
            "--set", "litellm.modelProvider=anthropic",
            "--set", "webConsole.agentIdentity.gcpServiceAccount=a@p.iam.gserviceaccount.com",
            "--set", "webConsole.agentIdentity.roles={roles/container.viewer,roles/logging.viewer}",
        ))
        self.assertEqual(env["MODEL_NAME"], "claude-opus-5")
        self.assertEqual(env["MODEL_PROVIDER"], "anthropic")
        self.assertEqual(env["LITELLM_PEERS_HOST"], "t-web-console-litellm-peers.ns.svc.cluster.local")
        self.assertEqual(env["AGENT_KSA"], "kubeagents-platform-agent")
        self.assertEqual(env["AGENT_GSA"], "a@p.iam.gserviceaccount.com")
        self.assertEqual(env["AGENT_ROLES"], "roles/container.viewer,roles/logging.viewer")

        without = self._console_env(self._render("--set", "webConsole.enabled=true", "--set", "litellm.enabled=false"))
        for name in ("MODEL_NAME", "MODEL_PROVIDER", "LITELLM_PEERS_HOST"):
            self.assertNotIn(name, without)

    def test_chat_platform_names_only_platforms_the_relay_delivers_to(self) -> None:
        on = "--set", "webConsole.enabled=true"
        self.assertNotIn("CHAT_PLATFORM", self._console_env(self._render(*on)))
        slack = self._console_env(self._render(*on, "--set", "platformAgent.integration.slack.enabled=true"))
        self.assertEqual(slack["CHAT_PLATFORM"], "Slack")
        teams = self._console_env(self._render(*on, "--set", "platformAgent.integration.teams.enabled=true"))
        self.assertNotIn("CHAT_PLATFORM", teams)

    def test_long_release_name_keeps_the_peers_service_a_dns_label(self) -> None:
        # 50- through 53-character release names exercise both the 37-char
        # truncation on "<release>-web-console-litellm-peers" and the 51-char
        # truncation on "<release>-web-console", keeping both Services valid
        # 63-character DNS labels and distinct from each other.
        for release in ("r" * 47 + "-ab", "r" * 48 + "-ab", "r" * 49 + "-ab", "r" * 50 + "-ab"):
            with self.subTest(release=release):
                docs = self._render("--set", "webConsole.enabled=true", release=release)
                (service,) = self._headless(docs)
                name = service["metadata"]["name"]
                self.assertLessEqual(len(name), 63)
                self.assertTrue(name.endswith("-web-console-litellm-peers"))
                console_services = [
                    d for d in docs
                    if d["kind"] == "Service"
                    and d["spec"].get("clusterIP") != "None"
                    and d["metadata"].get("labels", {}).get("app.kubernetes.io/name") == "web-console"
                ]
                self.assertEqual(len(console_services), 1)
                console_name = console_services[0]["metadata"]["name"]
                self.assertLessEqual(len(console_name), 63)
                self.assertTrue(console_name.endswith("-web-console"))
                self.assertNotEqual(name, console_name)
                deployment = next(
                    d for d in docs
                    if d["kind"] == "Deployment" and d["metadata"]["name"] == console_name
                )
                env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
                self.assertEqual(env["LITELLM_PEERS_HOST"], f"{name}.ns.svc.cluster.local")

    def test_console_and_litellm_name_the_same_model(self) -> None:
        docs = self._render("--set", "webConsole.enabled=true", "--set", "litellm.modelDefaultName=my-model")
        config = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "litellm-config")
        self.assertIn("model: gemini/my-model", config["data"]["config.yaml"])
        self.assertEqual(self._console_env(docs)["MODEL_NAME"], "my-model")

    def test_assist_points_at_the_install_gateway_or_is_off(self) -> None:
        env = self._console_env(self._render("--set", "webConsole.enabled=true"))
        self.assertEqual(env["LITELLM_URL"], "http://inference-gateway.ns.svc.cluster.local")
        self.assertEqual(env["ASSIST_MODEL"], "model-default")

        for off in (("--set", "webConsole.assist.enabled=false"), ("--set", "litellm.enabled=false")):
            without = self._console_env(self._render("--set", "webConsole.enabled=true", *off))
            self.assertNotIn("LITELLM_URL", without, off)
            self.assertNotIn("ASSIST_MODEL", without, off)

        own = self._console_env(self._render(
            "--set", "webConsole.enabled=true", "--set", "litellm.enabled=false",
            "--set", "webConsole.assist.url=http://gateway.other.svc.cluster.local:4000",
            "--set", "webConsole.assist.model=editor",
        ))
        self.assertEqual(own["LITELLM_URL"], "http://gateway.other.svc.cluster.local:4000")
        self.assertEqual(own["ASSIST_MODEL"], "editor")

    def test_release_check_is_a_toggle_with_a_repo(self) -> None:
        env = self._console_env(self._render("--set", "webConsole.enabled=true"))
        self.assertEqual(env["RELEASE_CHECK"], "true")
        self.assertEqual(env["RELEASE_REPO"], "gke-labs/kube-agents")
        off = self._console_env(self._render("--set", "webConsole.enabled=true", "--set", "webConsole.releaseCheck.enabled=false"))
        self.assertEqual(off["RELEASE_CHECK"], "false")
        with self.assertRaises(subprocess.CalledProcessError):
            self._render("--set", "webConsole.enabled=true", "--set", "webConsole.releaseCheck.repo=not a repo")
        with self.assertRaises(subprocess.CalledProcessError):
            self._render("--set", "webConsole.enabled=true", "--set", "webConsole.assist.url=ftp://x")

    def test_environment_rbac_binds_console_sa_without_cluster_admin_or_pod_create(self) -> None:
        docs = self._render("--set", "webConsole.enabled=true")
        sa_names = [d["metadata"]["name"] for d in docs if d["kind"] == "ServiceAccount"]
        self.assertNotIn("kube-agents-upgrader", sa_names)
        role = next(d for d in docs if d["kind"] == "Role" and d["metadata"]["name"] == "t-web-console-environment")
        resources = [tuple(r.get("resources", ())) for r in role["rules"]]
        self.assertEqual(resources, [("platformagents",), ("agentprofiles",), ("replicasets",)])
        ap_rule = next(r for r in role["rules"] if r.get("resources") == ["agentprofiles"])
        self.assertEqual(ap_rule.get("apiGroups"), ["kubeagents.x-k8s.io"])
        self.assertEqual(ap_rule.get("verbs"), ["get", "list"])
        self.assertNotIn("resourceNames", ap_rule)
        cluster_role = next(d for d in docs if d["kind"] == "ClusterRole" and d["metadata"]["name"] == "t-web-console-environment")
        for r in cluster_role["rules"] + role["rules"]:
            if "pods" in (r.get("resources") or []):
                self.assertEqual(r.get("verbs"), ["list"])
            self.assertNotIn("*", r.get("verbs") or [])
        binding = next(d for d in docs if d["kind"] == "RoleBinding" and d["metadata"]["name"] == "t-web-console-environment")
        self.assertEqual(
            [(s["kind"], s["name"]) for s in binding.get("subjects") or []],
            [("ServiceAccount", "platform-agent-web-console")],
            "the console's namespace Role binds nobody",
        )
        for b in docs:
            if b["kind"] in ("ClusterRoleBinding", "RoleBinding"):
                self.assertNotEqual((b.get("roleRef") or {}).get("name"), "cluster-admin")

    def test_environment_disabled_leaves_the_console_account_without_api_access(self) -> None:
        docs = self._render(
            "--set", "webConsole.enabled=true",
            "--set", "webConsole.environment.enabled=false",
        )
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-web-console")
        pod_spec = deployment["spec"]["template"]["spec"]
        # With the environment page off the console has no Kubernetes API
        # access (#3878): its own ServiceAccount (which carries its bus
        # principal, #9208), no default token, and no binding names it.
        self.assertEqual(pod_spec.get("serviceAccountName"), "platform-agent-web-console")
        self.assertFalse(pod_spec.get("automountServiceAccountToken"))
        sa = next(d for d in docs if d["kind"] == "ServiceAccount" and d["metadata"]["name"] == "platform-agent-web-console")
        self.assertFalse(sa.get("automountServiceAccountToken"))
        for b in docs:
            if b["kind"] in ("RoleBinding", "ClusterRoleBinding"):
                for subject in b.get("subjects") or []:
                    self.assertNotEqual(subject.get("name"), "platform-agent-web-console", b["metadata"]["name"])



@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class WebConsoleBusTokenTest(unittest.TestCase):
    """The console pod presents a bus token for its own ServiceAccount (#9208).

    The operator keys the console's bus principal (webConsoleBusIdentity) on
    <agent>-web-console, and the callout accepts a token only for the bus's
    audience; these pin the chart's half against the operator's constants.
    """

    def test_the_bus_token_matches_the_operators_projection(self) -> None:
        callout = (REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_a2a_callout.go").read_text(encoding="utf-8")
        audience = (REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "common_types.go").read_text(encoding="utf-8")
        identities = (REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_a2a_identities.go").read_text(encoding="utf-8")
        want_audience = re.search(r'A2ABusTokenAudience\s*=\s*"([^"]+)"', audience).group(1)
        want_expiry = int(re.search(r"a2aBusTokenExpirySec\s*=\s*(\d+)", callout).group(1))
        want_path = re.search(r'a2aBusTokenPath\s*=\s*"([^"]+)"', callout).group(1)
        want_file = re.search(r'a2aBusTokenFile\s*=\s*"([^"]+)"', callout).group(1)
        self.assertIn('return agent.Name + "-web-console"', identities)

        docs = WebConsoleRenderTest()._render("--set", "webConsole.enabled=true")
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-web-console")
        pod = deployment["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "platform-agent-web-console")
        volume = next(v for v in pod["volumes"] if v["name"] == "a2a-bus-token")
        self.assertEqual(
            volume["projected"]["sources"],
            [{"serviceAccountToken": {"audience": want_audience, "expirationSeconds": want_expiry, "path": want_file}}],
        )
        mount = next(m for c in pod["containers"] for m in c.get("volumeMounts") or [] if m["name"] == "a2a-bus-token")
        self.assertEqual(mount, {"name": "a2a-bus-token", "mountPath": want_path, "readOnly": True})


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class WebConsoleGatewayIdentityTest(unittest.TestCase):
    """The console's login token setting reaches the A2A gateway (#9208) as
    spec.integration.console.identityToken, and the console's own env keeps
    the keys it reads alone."""

    _BASE = [
        "--set", "webConsole.enabled=true",
        "--set", "webConsole.gateway.hosts[0]=console.agents.internal.example",
        "--set", "webConsole.gateway.ingressFrom[0].namespace=istio-ingress",
        "--set", "webConsole.gateway.gatewayAuthenticates=true",
        "--set", "webConsole.gateway.identityToken.header=Authorization",
        "--set", "webConsole.gateway.identityToken.issuer=https://login.example.com",
        "--set", "webConsole.gateway.identityToken.audiences[0]=kube-agents-console",
        "--set", "webConsole.gateway.identityToken.jwksUri=https://login.example.com/jwks",
        "--set", "webConsole.gateway.identityToken.requiredClaims.hd[0]=example.com",
    ]

    def _cr_and_env(self, *extra):
        docs = WebConsoleRenderTest()._render(*self._BASE, *extra)
        cr = next(d for d in docs if d["kind"] == "PlatformAgent")
        env = WebConsoleRenderTest()._console_env(docs)
        return cr, json.loads(env["GATEWAY_IDENTITY_TOKEN"])

    def test_the_gateway_gets_the_setting_with_its_own_audience(self) -> None:
        cr, console = self._cr_and_env(
            "--set", "webConsole.gateway.identityToken.gatewayAudiences[0]=kube-agents-gateway",
            "--set", "webConsole.gateway.identityToken.maxLifetimeSeconds=600",
        )
        self.assertEqual(
            cr["spec"]["integration"]["console"]["identityToken"],
            {
                "issuer": "https://login.example.com",
                "audiences": ["kube-agents-gateway"],
                "jwksUri": "https://login.example.com/jwks",
                "requiredClaims": [{"name": "hd", "values": ["example.com"]}],
                "maxLifetimeSeconds": 600,
            },
        )
        self.assertEqual(sorted(console), ["audiences", "header", "issuer", "jwksUri", "requiredClaims"])

    def test_max_lifetime_reaches_the_console_only_with_enforce_token_max_lifetime(self) -> None:
        lifetime = ("--set", "webConsole.gateway.identityToken.maxLifetimeSeconds=600")
        _, console = self._cr_and_env(*lifetime)
        self.assertNotIn("maxLifetimeSeconds", console)
        _, console = self._cr_and_env(*lifetime, "--set", "webConsole.gateway.enforceTokenMaxLifetime=false")
        self.assertNotIn("maxLifetimeSeconds", console)
        _, console = self._cr_and_env(*lifetime, "--set", "webConsole.gateway.enforceTokenMaxLifetime=true")
        self.assertEqual(console["maxLifetimeSeconds"], 600)

    def test_the_two_identity_switches_render_only_when_true(self) -> None:
        switches = {
            "enforceTokenMaxLifetime": "GATEWAY_ENFORCE_TOKEN_MAX_LIFETIME",
            "refuseStaleKeys": "GATEWAY_REFUSE_STALE_KEYS",
        }
        env = WebConsoleRenderTest()._console_env(WebConsoleRenderTest()._render(*self._BASE))
        for name in switches.values():
            self.assertNotIn(name, env)
        for value, key in switches.items():
            off = WebConsoleRenderTest()._console_env(WebConsoleRenderTest()._render(*self._BASE, "--set", f"webConsole.gateway.{value}=false"))
            self.assertNotIn(key, off)
            on = WebConsoleRenderTest()._console_env(WebConsoleRenderTest()._render(*self._BASE, "--set", f"webConsole.gateway.{value}=true"))
            self.assertEqual(on[key], "true")
            for other in set(switches.values()) - {key}:
                self.assertNotIn(other, on)

    def test_without_a_gateway_audience_the_consoles_audiences_are_used(self) -> None:
        cr, _ = self._cr_and_env()
        self.assertEqual(cr["spec"]["integration"]["console"]["identityToken"]["audiences"], ["kube-agents-console"])

    def test_no_listed_host_gives_the_gateway_nothing(self) -> None:
        docs = WebConsoleRenderTest()._render("--set", "webConsole.enabled=true")
        cr = next(d for d in docs if d["kind"] == "PlatformAgent")
        self.assertNotIn("console", (cr["spec"].get("integration") or {}))

    def test_the_cr_field_is_guarded_against_an_older_crd(self) -> None:
        cr = (REPO_ROOT / "charts" / "kube-agents" / "templates" / "platform-agent-cr.yaml").read_text(encoding="utf-8")
        self.assertIn(
            '{{- include "kube-agents.crdFieldGuard" (dict "value" "webConsole.gateway.identityToken" "path" (list "integration") "field" "console") }}',
            cr,
        )


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class WebConsoleBusPathTest(unittest.TestCase):
    """webConsole.gatewayTurns gives the web console the bus (#9346): the
    PlatformAgent's spec.integration.console.webConsoleBus, naming the pod's
    release, and the pod the bus's address, CA and principal as the
    operator gives its own bus clients. Off, none of it renders."""

    def _render(self, *extra):
        return WebConsoleRenderTest()._render("--set", "webConsole.enabled=true", *extra)

    def test_on_the_cr_names_the_release_and_the_pod_gets_the_bus(self) -> None:
        docs = self._render("--set", "webConsole.gatewayTurns=true")
        cr = next(d for d in docs if d["kind"] == "PlatformAgent")
        self.assertEqual(cr["spec"]["integration"]["console"], {"webConsoleBus": {"instance": "t"}})
        env = WebConsoleRenderTest()._console_env(docs)
        self.assertEqual(env["WEB_CONSOLE_GATEWAY_TURNS"], "true")
        self.assertEqual(env["NATS_URL"], "tls://platform-agent-a2a-nats.ns.svc:4222")
        self.assertEqual(env["NATS_CA_FILE"], "/etc/a2a-nats-ca/ca.crt")
        self.assertEqual(env["A2A_BUS_USER"], "web-console")
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-web-console")
        pod = deployment["spec"]["template"]["spec"]
        self.assertIn({"name": "a2a-nats-ca", "configMap": {"name": "platform-agent-a2a-nats-ca-bundle"}}, pod["volumes"])
        mount = next(m for c in pod["containers"] for m in c.get("volumeMounts") or [] if m["name"] == "a2a-nats-ca")
        self.assertEqual(mount, {"name": "a2a-nats-ca", "mountPath": "/etc/a2a-nats-ca", "readOnly": True})
        # The pod's labels are the ones the operator's bus peer selects.
        labels = deployment["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels.get("app.kubernetes.io/name"), "web-console")
        self.assertEqual(labels.get("app.kubernetes.io/instance"), "t")

    def test_on_the_console_gets_neither_the_agent_address_nor_its_key(self) -> None:
        env = WebConsoleRenderTest()._console_env(self._render("--set", "webConsole.gatewayTurns=true"))
        self.assertNotIn("HERMES_URL", env)
        self.assertNotIn("API_SERVER_KEY", env)

    def test_off_the_console_keeps_the_agent_address_and_its_key(self) -> None:
        for extra in ((), ("--set", "webConsole.gatewayTurns=false")):
            env = WebConsoleRenderTest()._console_env(self._render(*extra))
            self.assertEqual(env["HERMES_URL"], "http://platform-agent.ns.svc.cluster.local:8642")
            self.assertIn("API_SERVER_KEY", env)

    def test_off_nothing_of_the_bus_renders(self) -> None:
        docs = self._render()
        cr = next(d for d in docs if d["kind"] == "PlatformAgent")
        self.assertNotIn("console", (cr["spec"].get("integration") or {}))
        env = WebConsoleRenderTest()._console_env(docs)
        for name in ("WEB_CONSOLE_GATEWAY_TURNS", "NATS_URL", "NATS_CA_FILE", "A2A_BUS_USER"):
            self.assertNotIn(name, env)

    def test_on_with_the_login_check_both_render(self) -> None:
        docs = WebConsoleRenderTest()._render(*WebConsoleGatewayIdentityTest._BASE, "--set", "webConsole.gatewayTurns=true")
        cr = next(d for d in docs if d["kind"] == "PlatformAgent")
        console = cr["spec"]["integration"]["console"]
        self.assertEqual(console["webConsoleBus"], {"instance": "t"})
        self.assertEqual(console["identityToken"]["issuer"], "https://login.example.com")

    def test_the_field_is_guarded_against_an_older_crd(self) -> None:
        cr = (REPO_ROOT / "charts" / "kube-agents" / "templates" / "platform-agent-cr.yaml").read_text(encoding="utf-8")
        self.assertIn(
            '{{- include "kube-agents.crdFieldGuard" (dict "value" "webConsole.gatewayTurns" "path" (list "integration" "console") "field" "webConsoleBus") }}',
            cr,
        )


GATEWAY_HOST = "console.agents.internal.example"
GATEWAY_NAMESPACE = "istio-ingress"
GATEWAY_POD_LABEL = {"kubeagents.x-k8s.io/console-ingress": "true"}
QUOTA_CHART_PODS_ANNOTATION = "kubeagents.x-k8s.io/a2a-quota-chart-pods"
GATEWAY_DIGEST_ANNOTATION = "kubeagents.x-k8s.io/web-console-gateway-digest"
GATEWAY_KINDS_NEVER_RENDERED = {"Gateway", "VirtualService", "HTTPRoute", "AuthorizationPolicy", "Ingress"}
SIGN_OUT_ENV = "GATEWAY_SIGN_OUT_URL"
SIGN_OUT_URL_MAX = 2048
# The console's test (a2a/cmd/web-console/gateway_test.go) holds the same lists.
SIGN_OUT_URLS_ACCEPTED = (
    "/",
    "/oauth2/sign_out",
    "/oauth2/sign_out?rd=https%3A%2F%2Flogin.example.com%2Flogout",
    "https://login.example.com",
    "https://login.example.com/logout",
    "https://login.example.com:8443/logout?client_id=console#done",
    # The percent-encoded dollar sign holds no "$", so nothing expands it.
    "/oauth2/sign_out?rd=%24(PORT)",
    "https://login.example.com/logout?next=%24%24#%24",
    # The host is DNS labels in either case: one label, an IPv4 address and a
    # label of 63 characters pass.
    "https://LOGIN.Example.COM/logout",
    "https://login/logout",
    "https://192.0.2.10/logout",
    "https://a-b.example.com/logout",
    "https://" + "a" * 63 + ".example.com/logout",
    # The port is 1 to 65535.
    "https://login.example.com:1/logout",
    "https://login.example.com:443/logout",
    "https://login.example.com:65535/logout",
    "/" + "a" * (SIGN_OUT_URL_MAX - 1),
)
# Kubernetes expands $(NAME) and turns $$ into $ in a container's env value, so
# no "$" is accepted anywhere.
SIGN_OUT_URLS_WITH_A_DOLLAR_SIGN = (
    "$",
    "/$",
    "/sign_out$",
    "/$(PORT)",
    "/oauth2/sign_out?rd=$(HERMES_URL)",
    "/oauth2/sign_out#$(PORT)",
    "/a$$b",
    "/$$(PORT)",
    "https://login.example.com$",
    "https://$(PORT)/logout",
    "https://login.example.com:$(PORT)/logout",
    "https://login.example.com/$(PORT)",
    "https://login.example.com/logout?rd=$(HERMES_URL)",
    "https://login.example.com/logout#$(PORT)",
    "https://login.example.com/logout?next=$$",
)
SIGN_OUT_URLS_REFUSED = (
    "javascript:alert(1)",
    "data:text/html,x",
    "http://login.example.com/logout",
    "//login.example.com/logout",
    "/\\login.example.com",
    "/a\\b",
    "https://login.example.com\\@other.example",
    "https://user:pw@login.example.com/",
    "https:///logout",
    "HTTPS://login.example.com/logout",
    "sign_out",
    "/sign out",
    "/sign\tout",
    "/sign\nout",
    " /sign_out",
    "/sign_out\x7f",
    "/sign_out\x00",
    "/caf\u00e9",
    *SIGN_OUT_URLS_WITH_A_DOLLAR_SIGN,
    # A host that is not DNS labels.
    "https://./x",
    "https://-/x",
    "https://a..b/x",
    "https://.example.com/x",
    "https://-a.example.com/x",
    "https://a-.example.com/x",
    "https://login.example.com./x",
    "https://login_1.example.com/x",
    "https://[::1]/x",
    "https://" + "a" * 64 + ".example.com/x",
    # A port outside 1 to 65535, with a leading zero, or empty.
    "https://login.example.com:0/x",
    "https://login.example.com:65536/x",
    "https://login.example.com:70000/x",
    "https://login.example.com:99999/x",
    "https://login.example.com:100000/x",
    "https://login.example.com:0443/x",
    "https://login.example.com:00443/x",
    "https://login.example.com:/x",
    "/" + "a" * SIGN_OUT_URL_MAX,
)


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class WebConsoleGatewayTest(unittest.TestCase):
    """webConsole.gateway: the block that opens the console to an ingress gateway."""

    def _render(self, gateway: object = None, *extra: str) -> subprocess.CompletedProcess:
        args = ["helm", "template", "t", str(CHART_DIR), "-n", "ns", *HELM_REQUIRED, "--set", "webConsole.enabled=true", *extra]
        if gateway is not None:
            args += ["--set-json", "webConsole.gateway=" + json.dumps(gateway)]
        return subprocess.run(args, capture_output=True, text=True)

    def _docs(self, gateway: object = None, *extra: str) -> list[dict]:
        out = self._render(gateway, *extra)
        self.assertEqual(out.returncode, 0, out.stderr)
        return [d for d in yaml.safe_load_all(out.stdout) if d]

    def _block(self, **changes: object) -> dict:
        block = {"hosts": [GATEWAY_HOST], "ingressFrom": [{"namespace": GATEWAY_NAMESPACE}], "gatewayAuthenticates": True}
        block.update(changes)
        return {k: v for k, v in block.items() if v is not None}

    def _console(self, docs: list[dict], kind: str) -> dict:
        return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == "t-web-console")

    def _refused(self, gateway: object, why: str) -> str:
        out = self._render(gateway)
        self.assertNotEqual(out.returncode, 0, f"rendered with {why}")
        return out.stderr

    def test_policy_admits_exactly_the_listed_peers_on_the_console_port(self) -> None:
        block = self._block(ingressFrom=[{"namespace": GATEWAY_NAMESPACE}, {"namespace": "istio-ingress-next"}])
        policy = self._console(self._docs(block), "NetworkPolicy")
        self.assertEqual(policy["spec"]["policyTypes"], ["Ingress"])
        self.assertEqual(
            policy["spec"]["ingress"],
            [
                {
                    "from": [
                        {
                            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": namespace}},
                            "podSelector": {"matchLabels": GATEWAY_POD_LABEL},
                        }
                        for namespace in (GATEWAY_NAMESPACE, "istio-ingress-next")
                    ],
                    "ports": [{"protocol": "TCP", "port": 8080}],
                }
            ],
        )

    def test_default_render_is_closed_and_carries_none_of_the_block(self) -> None:
        docs = self._docs()
        self.assertEqual(self._console(docs, "NetworkPolicy")["spec"]["ingress"], [])
        deployment = self._console(docs, "Deployment")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertNotIn("GATEWAY_HOSTS", {e["name"] for e in container["env"]})
        self.assertNotIn("GATEWAY_IDENTITY_TOKEN", {e["name"] for e in container["env"]})
        self.assertNotIn("strategy", deployment["spec"])
        self.assertNotIn(GATEWAY_DIGEST_ANNOTATION, deployment["spec"]["template"]["metadata"].get("annotations") or {})
        self.assertEqual(container["readinessProbe"]["httpGet"]["path"], "/healthz")

    def test_the_block_changes_only_the_deployment_and_the_policy(self) -> None:
        def stable(docs: list[dict]) -> dict:
            # The chart generates a LiteLLM key per render; it is not part of the comparison.
            return {
                (d["kind"], d["metadata"]["name"]): d
                for d in docs
                if not (d["kind"] == "Secret" and "LITELLM_MASTER_KEY" in (d.get("stringData") or d.get("data") or {}))
            }

        closed, opened = stable(self._docs()), stable(self._docs(self._block()))
        self.assertEqual(set(closed), set(opened), "the block adds or removes an object")
        changed = {key for key in closed if closed[key] != opened[key]}
        # The PlatformAgent changes in one place: its count of the chart's pods drops
        # by the surge pod a Recreate rollout never adds.
        agent = ("PlatformAgent", "platform-agent")
        self.assertEqual(changed, {("Deployment", "t-web-console"), ("NetworkPolicy", "t-web-console"), agent})

        def without_pod_count(doc: dict) -> dict:
            doc = json.loads(json.dumps(doc))
            doc["metadata"]["annotations"].pop(QUOTA_CHART_PODS_ANNOTATION)
            return doc

        self.assertEqual(without_pod_count(closed[agent]), without_pod_count(opened[agent]))
        pods = [int(doc[agent]["metadata"]["annotations"][QUOTA_CHART_PODS_ANNOTATION]) for doc in (closed, opened)]
        self.assertEqual(pods[0] - pods[1], 1)
        self.assertFalse(GATEWAY_KINDS_NEVER_RENDERED & {kind for kind, _ in opened})
        service = opened[("Service", "t-web-console")]
        self.assertEqual(service["spec"]["type"], "ClusterIP")

    def test_deployment_carries_the_hosts_and_rolls_by_recreate(self) -> None:
        block = self._block(hosts=[GATEWAY_HOST, "console-next.agents.internal.example"])
        deployment = self._console(self._docs(block), "Deployment")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["GATEWAY_HOSTS"], GATEWAY_HOST + ",console-next.agents.internal.example")
        self.assertEqual(deployment["spec"]["strategy"], {"type": "Recreate", "rollingUpdate": None})
        self.assertEqual(deployment["spec"]["replicas"], 1)
        self.assertEqual(container["readinessProbe"]["httpGet"]["path"], "/healthz/gateway")
        self.assertEqual(container["livenessProbe"]["httpGet"]["path"], "/healthz")

    def test_a_change_of_hosts_or_peers_replaces_the_pod(self) -> None:
        def digest(block: dict) -> str:
            return self._console(self._docs(block), "Deployment")["spec"]["template"]["metadata"]["annotations"][GATEWAY_DIGEST_ANNOTATION]

        base = digest(self._block())
        self.assertEqual(base, digest(self._block()), "the digest is not stable across renders")
        self.assertNotEqual(base, digest(self._block(hosts=["other.agents.internal.example"])))
        self.assertNotEqual(base, digest(self._block(ingressFrom=[{"namespace": "other-ingress"}])))

    def test_sign_out_url_reaches_the_console_only_when_set(self) -> None:
        self.assertNotIn(SIGN_OUT_ENV, self._env(self._block()))
        self.assertNotIn(SIGN_OUT_ENV, self._env(self._block(signOutUrl="")))
        for url in SIGN_OUT_URLS_ACCEPTED:
            self.assertEqual(self._env(self._block(signOutUrl=url))[SIGN_OUT_ENV], url)
        # The value lives in the gateway block, so without the block there is
        # nowhere to set it and the Deployment carries none of it.
        container = self._console(self._docs(), "Deployment")["spec"]["template"]["spec"]["containers"][0]
        self.assertNotIn(SIGN_OUT_ENV, {e["name"] for e in container["env"]})
        self.assertEqual(TEMPLATE.read_text().count("- name: " + SIGN_OUT_ENV), 1)

    def test_admin_subjects_reach_the_console_as_one_json_list(self) -> None:
        self.assertNotIn("GATEWAY_ADMIN_SUBJECTS", self._env(self._block()))
        subjects = ["CN=alice,OU=platform,O=example", "bob@example.com"]
        block = self._block(adminSubjects=subjects, identityToken=self._identity())
        self.assertEqual(json.loads(self._env(block)["GATEWAY_ADMIN_SUBJECTS"]), subjects)

    def test_an_admin_subject_kubernetes_would_expand_is_refused(self) -> None:
        for subject in ["$(PORT)", "a$$b"]:
            stderr = self._refused(self._block(adminSubjects=[subject], identityToken=self._identity()), f"adminSubjects {subject!r}")
            self.assertIn("Kubernetes expands", stderr)
            self.assertIn("adminSubjects", stderr)

    def test_admin_subjects_without_identity_token_are_refused(self) -> None:
        stderr = self._refused(self._block(adminSubjects=["bob@example.com"]), "adminSubjects without identityToken")
        self.assertIn("webConsole.gateway.adminSubjects is set without webConsole.gateway.identityToken", stderr)

    def test_a_sign_out_url_the_page_would_not_link_to_is_refused(self) -> None:
        for url in SIGN_OUT_URLS_REFUSED:
            self.assertIn("signOutUrl", self._refused(self._block(signOutUrl=url), f"signOutUrl {url!r}"))
        self._refused(self._block(signOutUrl=7), "a signOutUrl that is not text")

    def _sign_out_patterns(self) -> dict[str, str]:
        console = REPO_ROOT / "a2a" / "cmd" / "web-console"
        server = re.search(r"gatewaySignOutURLPattern = regexp\.MustCompile\(`([^`]+)`\)", (console / "gateway.go").read_text())
        page = re.search(r"const SIGN_OUT_URL_PATTERN =\s*/(.+)/;\n", (console / "static" / "index.html").read_text())
        gateway = json.loads(SCHEMA.read_text())["properties"]["webConsole"]["properties"]["gateway"]
        return {
            "server": server.group(1),
            # A JavaScript regex literal writes "/" as "\/" outside a character class.
            "page": page.group(1).replace("\\/", "/"),
            "chart": gateway["properties"]["signOutUrl"]["pattern"],
        }

    def test_the_chart_the_server_and_the_page_hold_one_sign_out_pattern(self) -> None:
        patterns = self._sign_out_patterns()
        self.assertEqual(patterns["page"], patterns["server"])
        # The schema also takes the empty string, which sets no link.
        self.assertEqual(patterns["chart"], patterns["server"] + "|^$")

    def test_no_sign_out_pattern_takes_a_dollar_sign_anywhere(self) -> None:
        for name, pattern in self._sign_out_patterns().items():
            for good in SIGN_OUT_URLS_ACCEPTED:
                self.assertRegex(good, pattern, name)
                for at in range(len(good) + 1):
                    bad = good[:at] + "$" + good[at:]
                    self.assertIsNone(re.search(pattern, bad), f"the {name} pattern takes {bad[:80]!r}")

    def test_every_sign_out_pattern_takes_printable_ascii_without_dollar_and_backslash(self) -> None:
        # The classes name each punctuation character; this holds the set they
        # take, one code point at a time. fullmatch, because Python's "$" also
        # matches before a last newline, which Go's and JavaScript's does not.
        points = [*range(0x80), 0xA0, 0xE9, 0x2028, 0xFFFD, 0x1F600]
        prefixes = {"/": True, "/a": False, "/a/": False, "https://login.example.com/": False, "https://login.example.com?": False, "https://login.example.com#": False}
        for name, pattern in self._sign_out_patterns().items():
            compiled = re.compile(pattern)
            for point in points:
                for prefix, first in prefixes.items():
                    taken = 0x20 < point < 0x7F and chr(point) not in "$\\" and not (first and chr(point) == "/")
                    for value in (prefix + chr(point), prefix + chr(point) + "z"):
                        self.assertEqual(compiled.fullmatch(value) is not None, taken, f"the {name} pattern on {value!r}")

    def test_every_sign_out_pattern_takes_ports_1_to_65535_only(self) -> None:
        for name, pattern in self._sign_out_patterns().items():
            compiled = re.compile(pattern)
            for port in range(100002):
                self.assertEqual(compiled.fullmatch(f"https://login.example.com:{port}/x") is not None, 1 <= port <= 65535, f"the {name} pattern on port {port}")
            for port in ("", "00", "01", "0443", "00443", "065535", "+443", "44a"):
                self.assertIsNone(compiled.fullmatch(f"https://login.example.com:{port}/x"), f"the {name} pattern on port {port!r}")

    def test_a_sign_out_url_with_a_dollar_sign_never_reaches_the_env(self) -> None:
        # Kubernetes rewrites $(NAME) in an env value with another variable's
        # value, and $$ with $. The render fails on every such value, and a
        # value that renders arrives as written with no "$" in it.
        for url in SIGN_OUT_URLS_WITH_A_DOLLAR_SIGN:
            self.assertIn("signOutUrl", self._refused(self._block(signOutUrl=url), f"signOutUrl {url!r}"))
        # Every character the pattern takes after the first slash, in order.
        every_character = "/" + "".join(chr(c) for c in range(0x21, 0x7F) if chr(c) not in "$\\")
        for url in ("/oauth2/sign_out?rd=%24(PORT)", "https://login.example.com/logout?next=%24%24#%24", "/{{.Release.Name}}", every_character):
            value = self._env(self._block(signOutUrl=url))[SIGN_OUT_ENV]
            self.assertEqual(value, url)
            self.assertNotIn("$", value)

    def test_a_dollar_sign_is_refused_when_the_schema_is_skipped(self) -> None:
        # Without the schema the template's own check is the only one before
        # Kubernetes rewrites the value, which the console then cannot refuse.
        skip = "--skip-schema-validation"
        for url in SIGN_OUT_URLS_WITH_A_DOLLAR_SIGN:
            out = self._render(self._block(signOutUrl=url), skip)
            self.assertNotEqual(out.returncode, 0, f"rendered with signOutUrl {url!r}")
            self.assertIn("webConsole.gateway.signOutUrl", out.stderr)
            self.assertIn("%24", out.stderr)
        self.assertIn("signOutUrl", self._render(self._block(signOutUrl=["/$(PORT)"]), skip).stderr)

        def env(block: dict) -> dict:
            container = self._console(self._docs(block, skip), "Deployment")["spec"]["template"]["spec"]["containers"][0]
            return {e["name"]: e.get("value") for e in container["env"]}

        for url in SIGN_OUT_URLS_ACCEPTED:
            self.assertEqual(env(self._block(signOutUrl=url))[SIGN_OUT_ENV], url)
        # The check reads a value of any kind: unset, empty or not text renders.
        self.assertNotIn(SIGN_OUT_ENV, env(self._block()))
        self.assertNotIn(SIGN_OUT_ENV, env(self._block(signOutUrl="")))
        self.assertEqual(env(self._block(signOutUrl=7))[SIGN_OUT_ENV], "7")

    def _identity(self, **changes: object) -> dict:
        block = {
            "header": "Authorization",
            "issuer": "https://login.example.com",
            "audiences": ["kube-agents-console"],
            "jwksUri": "https://login.example.com/.well-known/jwks.json",
        }
        block.update(changes)
        return {k: v for k, v in block.items() if v is not None}

    def _env(self, gateway: dict) -> dict:
        container = self._console(self._docs(gateway), "Deployment")["spec"]["template"]["spec"]["containers"][0]
        return {e["name"]: e.get("value") for e in container["env"]}

    def test_without_identity_token_the_deployment_carries_none_of_it(self) -> None:
        self.assertNotIn("GATEWAY_IDENTITY_TOKEN", self._env(self._block()))

    def test_identity_token_reaches_the_console_as_written(self) -> None:
        fetched = self._identity(requiredClaims={"hd": ["example.com"], "groups": ["platform", "sre"]})
        self.assertEqual(json.loads(self._env(self._block(identityToken=fetched))["GATEWAY_IDENTITY_TOKEN"]), fetched)

    def test_written_in_keys_are_json_text_and_reach_the_console_as_the_key_set(self) -> None:
        keys = {"keys": [{"kty": "EC", "kid": "k", "crv": "P-256", "x": "AA", "y": "AA"}, {"kty": "RSA", "kid": "r", "n": "AQAB", "e": "AQAB"}]}
        written = self._identity(jwksUri=None, jwks=json.dumps(keys))
        passed = json.loads(self._env(self._block(identityToken=written))["GATEWAY_IDENTITY_TOKEN"])
        self.assertEqual(passed, {**written, "jwks": keys})

    def test_written_in_keys_as_yaml_are_refused_with_the_reason(self) -> None:
        keys = {"keys": [{"kty": "RSA", "kid": "k", "n": "AQAB", "e": "AQAB"}]}
        stderr = self._refused(self._block(identityToken=self._identity(jwksUri=None, jwks=keys)), "a key set written as an object")
        self.assertIn("jwks must be text", stderr)
        self.assertIn("read as booleans", stderr)

    def test_a_change_of_identity_token_replaces_the_pod(self) -> None:
        def digest(block: dict) -> str:
            return self._console(self._docs(block), "Deployment")["spec"]["template"]["metadata"]["annotations"][GATEWAY_DIGEST_ANNOTATION]

        base = digest(self._block(identityToken=self._identity()))
        self.assertNotEqual(base, digest(self._block()))
        self.assertNotEqual(base, digest(self._block(identityToken=self._identity(audiences=["another-app"]))))

    def test_an_identity_token_the_console_would_refuse_is_refused_at_render(self) -> None:
        keys = json.dumps({"keys": [{"kty": "RSA", "kid": "k", "n": "AQAB", "e": "AQAB"}]})
        for why, identity in {
            "both jwksUri and jwks": self._identity(jwks=keys),
            "neither jwksUri nor jwks": self._identity(jwksUri=None),
            "an http issuer": self._identity(issuer="http://login.example.com"),
            "an http jwksUri": self._identity(jwksUri="http://login.example.com/keys"),
            "a jwksUri with a user": self._identity(jwksUri="https://u:p@login.example.com/keys"),
            "no audiences": self._identity(audiences=[]),
            "an empty audience": self._identity(audiences=[""]),
            "no issuer": self._identity(issuer=None),
            "no header": self._identity(header=None),
            "a header that is not a header name": self._identity(header="X Login:"),
            "a required claim with no value": self._identity(requiredClaims={"hd": []}),
            "a required claim with an empty name": self._identity(requiredClaims={"": ["x"]}),
            "a required claim with an empty value": self._identity(requiredClaims={"hd": [""]}),
            "written-in keys with no key": self._identity(jwksUri=None, jwks='{"keys": []}'),
            "written-in keys that are not JSON": self._identity(jwksUri=None, jwks="{not json"),
            "written-in keys with no keys list": self._identity(jwksUri=None, jwks='{"kty": "RSA"}'),
            "written-in keys that are empty text": self._identity(jwksUri=None, jwks=""),
            "an unknown key": self._identity(algorithms=["none"]),
        }.items():
            self._refused(self._block(identityToken=identity), why)

    def test_a_block_that_is_not_whole_is_refused(self) -> None:
        for why, gateway in {
            "an empty block": {},
            "hosts without peers": self._block(ingressFrom=None),
            "peers without hosts": self._block(hosts=None),
            "an empty host list": self._block(hosts=[]),
            "an empty peer list": self._block(ingressFrom=[]),
            "an unknown key": self._block(serviceType="LoadBalancer"),
            "socketLifetime, which only the A2A console takes": self._block(socketLifetime="15m"),
        }.items():
            self._refused(gateway, why)

    def test_a_block_without_the_acknowledgement_is_refused_with_what_it_states(self) -> None:
        for why, value in {"no acknowledgement": None, "the acknowledgement set to false": False}.items():
            stderr = self._refused(self._block(gatewayAuthenticates=value), why)
            self.assertIn("webConsole.gateway.gatewayAuthenticates must be true", stderr)
            self.assertIn(
                "every route on an ingress gateway named here that reaches this console authenticates its users "
                "and admits only those who should use it",
                stderr,
            )
        self._refused(self._block(gatewayAuthenticates="true"), "the acknowledgement as text")

    def test_hosts_are_exact_lowercase_names(self) -> None:
        for why, host in {
            "a wildcard": "*.agents.internal.example",
            "an IP address": "10.0.0.5",
            "a scheme": "https://console.agents.internal.example",
            "a path": "console.agents.internal.example/chat",
            "a trailing dot": "console.agents.internal.example.",
            "a port": "console.agents.internal.example:443",
            "an uppercase letter": "Console.agents.internal.example",
            "a loopback name": "localhost",
            "a loopback address": "127.0.0.1",
        }.items():
            self._refused(self._block(hosts=[host]), why)
        five = [f"console-{n}.agents.internal.example" for n in range(5)]
        self._refused(self._block(hosts=five), "a fifth host")
        self.assertEqual(self._render(self._block(hosts=five[:4])).returncode, 0, "four hosts are refused")

    def test_peers_are_namespace_names_and_nothing_else(self) -> None:
        for why, peers in {
            "a podLabels key": [{"namespace": GATEWAY_NAMESPACE, "podLabels": {"app": "gateway"}}],
            "an ipBlock": [{"ipBlock": {"cidr": "10.0.0.0/8"}}],
            "a namespace that is not a DNS label": [{"namespace": "Istio_Ingress"}],
            "an empty namespace": [{"namespace": ""}],
            "a fifth entry": [{"namespace": f"ingress-{n}"} for n in range(5)],
        }.items():
            self._refused(self._block(ingressFrom=peers), why)
        err = self._refused(self._block(ingressFrom=[{"namespace": "ns"}]), "the release's own namespace")
        self.assertIn("own namespace", err)


class WebConsoleImageTest(unittest.TestCase):
    """The image the chart pulls is built, signed, inventoried and released."""

    def test_inventory_entry(self) -> None:
        entries = {e["name"]: e for e in json.loads(IMAGES.read_text())["images"]}
        self.assertIn(IMAGE_NAME, entries)
        entry = entries[IMAGE_NAME]
        self.assertEqual(entry["origin"], "first-party")
        self.assertEqual(entry["repository"], f"ghcr.io/gke-labs/kube-agents/{IMAGE_NAME}")
        values = yaml.safe_load(VALUES.read_text())
        self.assertEqual(values["webConsole"]["image"]["repository"], entry["repository"])

    def test_release_requires_the_image(self) -> None:
        self.assertIn(IMAGE_NAME, parse_required_release_images(RELEASE_COMMON.read_text()))

    def test_publish_workflow_builds_and_signs_it(self) -> None:
        workflow = PUBLISH_WORKFLOW.read_text()
        self.assertIn(f"file: {DOCKERFILE}", workflow)
        self.assertIn(f"/{IMAGE_NAME}@$WEB_CONSOLE_DIGEST", workflow)
        self.assertTrue((REPO_ROOT / DOCKERFILE).is_file())


if __name__ == "__main__":
    unittest.main()
