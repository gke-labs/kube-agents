"""The rendered chart carries no mapping key twice, across its feature toggles.

A label written by hand above `include "kube-agents.labels"` renders the
key twice in one mapping when the helper emits it too. PyYAML's default
loaders keep the last value and say nothing, so a render test that uses
`yaml.safe_load_all` passes. A strict YAML parser (such as Flux) refuses the
manifest.

This test loads every rendered document with a loader that refuses a
duplicate key, renders `_VALUE_SETS` covering every document-rendering
template in `charts/kube-agents/templates/`, and reports both the template
path and `<kind>/<metadata.name>` on any duplicate key.

It also holds the default render still (#8637): a digest per rendered
document of a default install, kept in `_DEFAULT_RENDER_DIGESTS`, so a change
that alters what a default install renders shows up in the diff as a changed
line naming the object. And every value that is off by default (false, "",
an empty list or map, 0) must render the same when it is unset, the form an
older values file or an omitted key takes, so an opt-in (Preview) value
renders nothing until an install sets it.

Run: python3 -m unittest discover -s tests -p 'test_chart_no_duplicate_keys.py' -v
"""

import concurrent.futures
import functools
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_TEMPLATES_DIR = _CHART / "templates"
_MAKEFILE = _REPO_ROOT / "Makefile"
_HELM = shutil.which("helm")
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
]
_WEB_CONSOLE_ENVIRONMENT = [
    "--set", "webConsole.enabled=true",
    "--set", "webConsole.environment.enabled=true",
]
_BOTH_PROFILES = [
    "--set", "profiles.tse.enabled=true",
    "--set", "profiles.cluster.enabled=true",
]
_HINDSIGHT = ["--set", "hindsight.enabled=true"]
_WEBHOOKS_CERT_MANAGER = [
    "--set", "operator.webhooks.enabled=true",
    "--set", "operator.webhooks.certManager.enabled=true",
]
_WEBHOOKS_EXTERNAL_CERT = [
    "--set", "operator.webhooks.enabled=true",
    "--set", "operator.webhooks.certManager.enabled=false",
]
_GITHUB_MINTER_GHES = [
    "--set", "githubMinter.enabled=true",
    "--set", "githubMinter.org=acme",
    "--set", "githubMinter.repo=acme/infra",
    "--set-string", "githubMinter.appId=12345",
    "--set", "platformAgent.integration.forges[0].name=github",
    "--set", "platformAgent.integration.forges[0].provider=github",
    "--set", "platformAgent.integration.forges[0].host=ghe.example.com",
    "--set", "platformAgent.integration.forges[0].namespace=acme",
    "--set", "platformAgent.integration.forges[0].caBundleRef.name=ghe-ca",
    "--set", "platformAgent.integration.forges[0].caBundleRef.key=ca.crt",
    "--set", "platformAgent.integration.repositories[0].forge=github",
    "--set", "platformAgent.integration.repositories[0].repository=infra",
    "--set", "platformAgent.integration.repositories[0].role=gitops",
]
_FULL_INTEGRATIONS_AND_MONITORING = [
    *_WEB_CONSOLE_ENVIRONMENT,
    *_BOTH_PROFILES,
    "--set", "profiles.fleetAudit.enabled=true",
    "--set", "profiles.fleetAuditProject.enabled=true",
    "--set", "profiles.helpers.enabled=true",
    "--set", "profiles.helpersCluster.enabled=true",
    *_HINDSIGHT,
    "--set", "plugins.pubsubPlatform.enabled=true",
    "--set", "plugins.stockoutInvestigator.enabled=true",
    "--set", "platformAgent.credentials.create=true",
    "--set", "platformAgent.credentials.data.API_SERVER_KEY=test-api-key",
    "--set", "platformAgent.credentials.data.SANDBOX_SSH_PUBLIC_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest",
    "--set", "platformAgent.deployment.credentialProxy.exec.replicas=2",
    "--set", "platformAgent.healthRules.enabled=true",
    "--set", "platformAgent.podMonitoring=true",
    "--set", "platformAgent.serviceMonitor=true",
    "--set", "platformAgent.serviceMonitorLabels.release=prometheus",
    "--set", "platformAgent.vmPodScrape=true",
    "--set", "platformAgent.vmPodScrapeLabels.release=victoria",
    "--set", "platformAgent.monitoringScraperNamespace=monitoring",
    "--set", "operator.metrics.podMonitoring=true",
    "--set", "litellm.podMonitoring=true",
    "--set", "hindsight.podMonitoring=true",
    "--set", "platformAgent.integration.forges[0].name=gitlab",
    "--set", "platformAgent.integration.forges[0].provider=gitlab",
    "--set", "platformAgent.integration.forges[0].host=gitlab.example.com",
    "--set", "platformAgent.integration.forges[0].namespace=acme/platform",
    "--set", "platformAgent.integration.forges[0].credentialsRef.name=gitlab-token",
    "--set", "platformAgent.integration.forges[0].caBundleRef.name=gitlab-ca",
    "--set", "platformAgent.integration.forges[0].caBundleRef.key=ca.crt",
    "--set", "platformAgent.integration.repositories[0].forge=gitlab",
    "--set", "platformAgent.integration.repositories[0].repository=infra",
    "--set", "platformAgent.integration.repositories[0].role=gitops",
    "--set", "platformAgent.integration.slack.enabled=true",
    "--set", "platformAgent.integration.googleChat.enabled=true",
    "--set", "platformAgent.integration.teams.enabled=true",
    "--set", "platformAgent.integration.teams.tenantId=00000000-0000-0000-0000-000000000000",
    "--set", "platformAgent.integration.teams.allowAllUsers=true",
    "--set", "platformAgent.integration.teams.inbound.enabled=true",
    "--api-versions", "kubeagents.x-k8s.io/v1alpha1/Tier",
    "--api-versions", "monitoring.googleapis.com/v1/PodMonitoring",
    "--api-versions", "monitoring.googleapis.com/v1/Rules",
    "--api-versions", "monitoring.coreos.com/v1/ServiceMonitor",
    "--api-versions", "operator.victoriametrics.com/v1beta1/VMPodScrape",
]
_OPENAI_COMPATIBLE_AND_REPLAY_SHADOW = [
    "--set", "litellm.modelProvider=openai_compatible",
    "--set", "litellm.modelDefaultName=meta-llama/Llama-3.3-70B-Instruct",
    "--set", "litellm.openaiCompatible.apiBase=https://llm.internal.example.com:8443/v1",
    "--set", "litellm.openaiCompatible.egressCIDRs[0]=10.200.0.0/16",
    "--set", "litellm.openaiCompatible.caBundleSecretRef.name=llm-ca",
    "--set", "litellm.openaiCompatible.caBundleSecretRef.key=ca.crt",
    "--set", "litellm.envFromSecret=litellm-oauth",
    "--set", "litellm.redaction.enabled=true",
    "--set", "litellm.traceLogEnabled=true",
    "--set", "litellm.otel=true",
    "--set", "litellm.replayShadow.enabled=true",
    "--set", "litellm.replayShadow.image.repository=us-central1-docker.pkg.dev/pool/kube-agents/replay-proxy-shadow",
    "--set", "litellm.replayShadow.image.tag=v1",
    "--set", "litellm.replayShadow.job.kind=presubmit",
]
_VERTEX_WITHOUT_PLATFORM_AGENT = [
    "--set", "platformAgent.enabled=false",
    "--set", "litellm.modelProvider=vertex_ai",
    "--set", "litellm.vertex.credentialsSecretRef.name=vertex-sa",
    "--set", "litellm.vertex.credentialsSecretRef.key=sa.json",
    "--set", "litellm.vertex.projectSecretRef.name=vertex-project",
    "--set", "litellm.vertex.projectSecretRef.key=project-id",
    "--set", "litellm.vertex.sessionAffinity.enabled=true",
]
_TEAM_BINDING = [
    "--set", "admissionPolicy.teamBindingPrincipals[0]=ana@example.com",
    "--set-json",
    'teamBindings=[{"name":"payments","members":[{"backend":"slack","user":"U0ABC123"}],"clusters":[{"name":"prod",'
    '"cluster":{"projectId":"ci-project","location":"us-central1","clusterName":"ci-cluster"},"namespaces":["payments"]}]}]',
]
# Each entry is one render. The name appears in the failure message.
_VALUE_SETS = {
    "defaults": [],
    "a team binding with a named principal": _TEAM_BINDING,
    "web console with environment": _WEB_CONSOLE_ENVIRONMENT,
    "web console with environment and both profiles": [
        *_WEB_CONSOLE_ENVIRONMENT, *_BOTH_PROFILES,
    ],
    "web console with environment, both profiles and hindsight": [
        *_WEB_CONSOLE_ENVIRONMENT, *_BOTH_PROFILES, *_HINDSIGHT,
    ],
    "webhooks with cert-manager": _WEBHOOKS_CERT_MANAGER,
    "webhooks with external certificates": _WEBHOOKS_EXTERNAL_CERT,
    "github minter on GitHub Enterprise Server with CA": _GITHUB_MINTER_GHES,
    "gitlab, teams, plugins, profiles, tiers, health rules and monitoring": _FULL_INTEGRATIONS_AND_MONITORING,
    "openai_compatible with custom CA, redaction and replay shadow": _OPENAI_COMPATIBLE_AND_REPLAY_SHADOW,
    "vertex_ai without platformAgent (a2a-quota-chart-pods and static litellm-policy)": _VERTEX_WITHOUT_PLATFORM_AGENT,
}
_RELEASE = "test-release"
_NAMESPACE = "default"
# The five objects the web console environment adds. Each one carried
# `app.kubernetes.io/instance` twice.
_ENVIRONMENT_OBJECTS = [
    ("ClusterRole", f"{_RELEASE}-web-console-environment"),
    ("ClusterRoleBinding", f"{_RELEASE}-web-console-environment"),
    ("Role", f"{_RELEASE}-web-console-environment"),
    ("RoleBinding", f"{_RELEASE}-web-console-environment"),
    ("ServiceAccount", "platform-agent-web-console"),  # named from the agent (#9208)
]
_INSTANCE_LABEL = "app.kubernetes.io/instance"
_YAML_MERGE_TAG = "tag:yaml.org,2002:merge"
# helm writes this comment above each document. It names the template.
_SOURCE_PREFIX = "# Source: "
_UNKNOWN_SOURCE = "unknown template"
_UNKNOWN_RESOURCE = "unknown resource"
_DOCUMENT_SEPARATOR = "---"
_KIND_PREFIX = "kind:"
_METADATA_KEY = "metadata:"
_NAME_PREFIX = "name:"
_METADATA_INDENT = "  "
# quota-preflight.yaml runs lookup-based ResourceQuota validation at install
# time and never emits a YAML document.
_NON_RENDERING_TEMPLATES = frozenset({"quota-preflight.yaml"})
_CHART_TEMPLATES_PREFIX = "kube-agents/templates/"
_MAKEFILE_TARGET_HEADER = "chart-check:"
_TEST_FILE_NAME = "test_chart_no_duplicate_keys.py"
_VALUES_FILE = _CHART / "values.yaml"
_DEFAULT_RENDER_DIGESTS = _REPO_ROOT / "tests" / "testdata" / "chart_default_render_digests.txt"
_UPDATE_ENV = "UPDATE_CHART_DEFAULT_RENDER"
# The release stamp (scripts/release/common.sh, create_stamped_release_commit)
# rewrites Chart.yaml's version and appVersion and writes release-digests.yaml
# on a release line. Both reach the render (the chart and version labels, the
# default image tags, digest pins), so the record is taken from a copy of the
# chart with the two versions fixed and no digests file: one record holds on
# main and on every stamped release branch.
_RECORD_CHART_VERSION = "0.0.0-record"
_RECORD_APP_VERSION = "v0.0.0-record"
_RELEASE_DIGESTS_NAME = "release-digests.yaml"
_CHART_VERSION_LINE = re.compile(r"^version:.*$", re.MULTILINE)
_CHART_APP_VERSION_LINE = re.compile(r"^appVersion:.*$", re.MULTILINE)
_REGENERATE_COMMAND = (
    f"{_UPDATE_ENV}=1 python3 -m unittest discover -s tests -p '{_TEST_FILE_NAME}'"
)
# The default render's one generated value: litellm.yaml writes a fresh
# randAlphaNum master key on every render. Masked by its name alone, so any
# other value that changes between two renders fails the determinism test.
_GENERATED_VALUE = re.compile(r"^(\s*LITELLM_MASTER_KEY: ).*$", re.MULTILINE)
_GENERATED_PLACEHOLDER = r"\1<generated>"
# The values `_REQUIRED` sets: unsetting one fails the render by design.
_REQUIRED_KEYS = frozenset(_REQUIRED[i + 1].split("=", 1)[0] for i in range(0, len(_REQUIRED), 2))
# Values off by default that render differently unset: known gaps, none
# today. An entry is a recorded gap, not an exemption for a new value: the
# test fails once an entry renders the same unset, so it goes with its fix.
_UNSET_DIFFERS_FROM_OFF = {}


class DuplicateKeyError(yaml.YAMLError):
    """A mapping carries the same key twice. `line` counts from 1."""

    def __init__(self, key, line):
        super().__init__(f"duplicate key {key!r} at line {line} of the render")
        self.key = key
        self.line = line


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping with a repeated key."""

    def construct_mapping(self, node, deep=False):
        # Keys are compared as written (resolved tag and text). A merge key
        # or a composite key is left to SafeLoader.
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == _YAML_MERGE_TAG or not isinstance(key_node, yaml.ScalarNode):
                continue
            key = (key_node.tag, key_node.value)
            if key in seen:
                raise DuplicateKeyError(key_node.value, key_node.start_mark.line + 1)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


@functools.lru_cache(maxsize=None)
def _render_cached(values):
    return _helm_template(_CHART, values)


def _helm_template(chart, values):
    proc = subprocess.run(
        # An explicit namespace: without one, helm takes Release.Namespace from
        # HELM_NAMESPACE or the kube context, and the render, the recorded
        # digests included, would follow whoever runs it.
        [_HELM, "template", _RELEASE, str(chart), "--namespace", _NAMESPACE, *_REQUIRED, *values],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"helm template failed with {list(values)}: {proc.stderr}")
    return proc.stdout


def _render(values):
    return _render_cached(tuple(values))


def _template_at(text, line):
    """The template that produced `line` of the render, from helm's Source comment."""
    for candidate in reversed(text.splitlines()[:line]):
        if candidate.startswith(_SOURCE_PREFIX):
            return candidate[len(_SOURCE_PREFIX):]
    return _UNKNOWN_SOURCE


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def _resource_at(text, line):
    """The `<kind>/<metadata.name>` of the document containing `line` (1-indexed)."""
    lines = text.splitlines()
    start = 0
    for idx in range(min(line, len(lines)) - 1, -1, -1):
        if lines[idx].rstrip() == _DOCUMENT_SEPARATOR:
            start = idx + 1
            break
    end = len(lines)
    for idx in range(start, len(lines)):
        if idx >= line and lines[idx].rstrip() == _DOCUMENT_SEPARATOR:
            end = idx
            break
    kind = None
    name = None
    in_metadata = False
    for raw in lines[start:end]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw.startswith(" "):
            in_metadata = False
            if stripped.startswith(_KIND_PREFIX):
                kind = _unquote(stripped[len(_KIND_PREFIX):])
            elif stripped == _METADATA_KEY:
                in_metadata = True
        elif in_metadata and raw.startswith(_METADATA_INDENT) and not raw.startswith(_METADATA_INDENT * 2):
            if stripped.startswith(_NAME_PREFIX):
                name = _unquote(stripped[len(_NAME_PREFIX):])
    if kind and name:
        return f"{kind}/{name}"
    if kind:
        return kind
    return _UNKNOWN_RESOURCE


def _format_failure(name, err, rendered):
    template = _template_at(rendered, err.line)
    resource = _resource_at(rendered, err.line)
    return f"render with {name}: {err}, in {template} ({resource})"


def _load_strict(text):
    return [doc for doc in yaml.load_all(text, Loader=_UniqueKeyLoader) if doc]


def _stamp_chart_yaml(chart_yaml, version, app_version):
    """Set Chart.yaml's version and appVersion lines, failing if either line is not found once."""
    text, n = _CHART_VERSION_LINE.subn(f"version: {version}", chart_yaml.read_text(), count=1)
    if n != 1:
        raise AssertionError(f"no version line in {chart_yaml}")
    text, n = _CHART_APP_VERSION_LINE.subn(f'appVersion: "{app_version}"', text, count=1)
    if n != 1:
        raise AssertionError(f"no appVersion line in {chart_yaml}")
    chart_yaml.write_text(text)


def _recorded_render(chart):
    """The default render of `chart` as the record takes it: release-stamped fields fixed."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = pathlib.Path(tmp) / chart.name
        shutil.copytree(chart, copy)
        _stamp_chart_yaml(copy / "Chart.yaml", _RECORD_CHART_VERSION, _RECORD_APP_VERSION)
        (copy / _RELEASE_DIGESTS_NAME).unlink(missing_ok=True)
        return _helm_template(copy, ())


def _masked(text):
    return _GENERATED_VALUE.sub(_GENERATED_PLACEHOLDER, text)


def _documents(text):
    """(template, `<kind>/<metadata.name>`, document text) for each rendered document."""
    docs = []
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.rstrip() == _DOCUMENT_SEPARATOR]
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        body = "\n".join(lines[start + 1:end])
        if not body.strip():
            continue
        docs.append((_template_at(body, 1), _resource_at(body, 1), body))
    return docs


def _render_digests(text):
    """One `<sha256> <template> <kind>/<name>` line per document of a masked render."""
    out = []
    seen = {}
    for template, resource, body in _documents(_masked(text)):
        # The same object can render more than once (one Role per watched
        # namespace): a second copy is named `#2`, so every line names one.
        name = f"{template} {resource}"
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:
            name = f"{name} #{seen[name]}"
        out.append(f"{_content_digest(body)} {name}")
    return out


def _content_digest(body):
    """sha256 of a document's content, not its formatting.

    Helm releases differ in how they lay out the same YAML: between the helm
    CI pins (v4.2.3) and v4.3.0, the admission policies' CEL block scalars
    are laid out differently and one embedded file gains a trailing newline.
    So the digest is of the parsed document dumped as sorted JSON, with
    trailing newlines dropped from each string: a changed value, key or list
    order changes it, a changed layout does not.
    """
    content = _without_trailing_newlines(yaml.safe_load(body))
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _without_trailing_newlines(value):
    if isinstance(value, str):
        return value.rstrip("\n")
    if isinstance(value, list):
        return [_without_trailing_newlines(v) for v in value]
    if isinstance(value, dict):
        return {k: _without_trailing_newlines(v) for k, v in value.items()}
    return value


def _read_digests(path):
    return [
        line for line in path.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _digest_header():
    return [
        "# The default render of charts/kube-agents (test_chart_no_duplicate_keys.py, #8637):",
        "# one line per document, <sha256 of its parsed content> <template> <kind>/<name>.",
        "# A change here is a change to what a default install renders. Regenerate with:",
        f"#   {_REGENERATE_COMMAND}",
    ]


def _changed_documents(want, got):
    """The documents whose line differs, named by template and object, not by digest."""
    def by_name(lines):
        return {line.split(" ", 1)[1]: line for line in lines}
    want_by, got_by = by_name(want), by_name(got)
    changed = sorted(n for n in want_by.keys() & got_by.keys() if want_by[n] != got_by[n])
    added = sorted(got_by.keys() - want_by.keys())
    removed = sorted(want_by.keys() - got_by.keys())
    parts = []
    for label, names in (("changed", changed), ("added", added), ("removed", removed)):
        if names:
            parts.append(f"{label}: " + "; ".join(names))
    if not parts and want != got:
        parts.append("the same documents in a different order, or a repeated name")
    return parts


def _off_leaves(values, path=()):
    """Dotted keys of values.yaml leaves that are off by default: false, "", [], {} or 0."""
    leaves = []
    if isinstance(values, dict) and values:
        for key, value in values.items():
            leaves.extend(_off_leaves(value, path + (str(key),)))
        return leaves
    off = (
        values is False
        or values == ""
        or (isinstance(values, (list, dict)) and not values)
        or (type(values) is int and values == 0)
    )
    if off and path:
        leaves.append(path)
    return leaves


def _off_blocks(values, path=()):
    """Dotted keys of values.yaml maps whose every leaf is off by default, at any depth.

    An install can unset a whole block as it can a leaf, and a template that
    reads `.Values.a.b.enabled` fails on a nil `.Values.a.b` that a missing
    `enabled` alone would not show.
    """
    blocks = []
    if not isinstance(values, dict) or not values:
        return blocks
    for key, value in values.items():
        child = path + (str(key),)
        if isinstance(value, dict) and value:
            if _off_leaves(value) and len(_off_leaves(value)) == _leaf_count(value):
                blocks.append(child)
            blocks.extend(_off_blocks(value, child))
    return blocks


def _leaf_count(values):
    if isinstance(values, dict) and values:
        return sum(_leaf_count(v) for v in values.values())
    return 1


def _set_path(path):
    """The --set path of a key: helm splits on dots and commas, so a key carrying one escapes it."""
    return ".".join(part.replace("\\", "\\\\").replace(".", "\\.").replace(",", "\\,") for part in path)


def _render_or_error(values):
    try:
        return _render(values)
    except AssertionError as err:
        return f"<render failed: {err}>"


class UniqueKeyLoaderTest(unittest.TestCase):
    """The loader itself, so the render test cannot pass on a loader that accepts everything."""

    def test_refuses_a_repeated_key(self):
        with self.assertRaises(DuplicateKeyError):
            _load_strict("labels:\n  a: x\n  a: x\n")

    def test_refuses_a_repeated_key_in_a_nested_mapping(self):
        with self.assertRaises(DuplicateKeyError):
            _load_strict("metadata:\n  labels:\n    a: x\n    b: y\n    a: z\n")

    def test_accepts_a_key_that_overrides_a_merged_one(self):
        docs = _load_strict("base: &base\n  a: x\nuse:\n  <<: *base\n  a: y\n")
        self.assertEqual(docs[0]["use"]["a"], "y")

    def test_accepts_the_same_key_in_two_mappings(self):
        docs = _load_strict("one:\n  a: x\ntwo:\n  a: x\n---\none:\n  a: x\n")
        self.assertEqual(len(docs), 2)

    def test_identifies_template_resource_and_duplicate_key_on_failure(self):
        manifest = (
            "---\n"
            "# Source: kube-agents/templates/web-console.yaml\n"
            "apiVersion: v1\n"
            "kind: Service\n"
            "metadata:\n"
            "  name: test-release-web-console\n"
            "---\n"
            "# Source: kube-agents/templates/web-console.yaml\n"
            "apiVersion: rbac.authorization.k8s.io/v1\n"
            "kind: ClusterRole\n"
            "metadata:\n"
            '  name: "test-release-web-console-environment"\n'
            "  labels:\n"
            "    app.kubernetes.io/instance: test-release\n"
            "    app.kubernetes.io/name: web-console\n"
            "    app.kubernetes.io/instance: test-release\n"
        )
        with self.assertRaises(DuplicateKeyError) as ctx:
            _load_strict(manifest)
        self.assertEqual(ctx.exception.key, _INSTANCE_LABEL)
        self.assertEqual(
            _template_at(manifest, ctx.exception.line),
            "kube-agents/templates/web-console.yaml",
        )
        self.assertEqual(
            _resource_at(manifest, ctx.exception.line),
            "ClusterRole/test-release-web-console-environment",
        )
        msg = _format_failure("web console", ctx.exception, manifest)
        self.assertIn("kube-agents/templates/web-console.yaml", msg)
        self.assertIn("ClusterRole/test-release-web-console-environment", msg)
        self.assertIn(_INSTANCE_LABEL, msg)

    def test_resource_at_ignores_indented_separator_inside_block_scalar(self):
        manifest = (
            "---\n"
            "# Source: kube-agents/templates/github-minter.yaml\n"
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: github-token-minter-config\n"
            "data:\n"
            "  default.yaml: |\n"
            "    ---\n"
            "    version: v2\n"
            "  duplicate: one\n"
            "  duplicate: two\n"
        )
        with self.assertRaises(DuplicateKeyError) as ctx:
            _load_strict(manifest)
        self.assertEqual(
            _resource_at(manifest, ctx.exception.line),
            "ConfigMap/github-token-minter-config",
        )

    def test_chart_check_target_runs_duplicate_key_suite(self):
        makefile = _MAKEFILE.read_text(encoding="utf-8")
        self.assertIn(_MAKEFILE_TARGET_HEADER, makefile)
        after = makefile.split(_MAKEFILE_TARGET_HEADER, 1)[1]
        recipe_lines = []
        for line in after.splitlines()[1:]:
            if line.startswith("\t"):
                recipe_lines.append(line)
            elif line.strip():
                break
        self.assertTrue(
            any(_TEST_FILE_NAME in line for line in recipe_lines),
            f"chart-check target in Makefile must run {_TEST_FILE_NAME}: {recipe_lines}",
        )


@unittest.skipUnless(_HELM, "helm not on PATH")
class ChartNoDuplicateKeysTest(unittest.TestCase):
    """Render the chart and load each document with the strict loader."""

    def test_no_rendered_document_repeats_a_key(self):
        for name, values in _VALUE_SETS.items():
            with self.subTest(values=name):
                rendered = _render(values)
                try:
                    docs = _load_strict(rendered)
                except DuplicateKeyError as err:
                    self.fail(_format_failure(name, err, rendered))
                self.assertTrue(docs, f"render with {name} produced no documents")

    def test_value_sets_cover_every_document_rendering_template(self):
        expected = {
            path.name
            for path in _TEMPLATES_DIR.glob("*.yaml")
            if path.name not in _NON_RENDERING_TEMPLATES
        }
        rendered_templates = set()
        for values in _VALUE_SETS.values():
            rendered = _render(values)
            for line in rendered.splitlines():
                if line.startswith(_SOURCE_PREFIX):
                    source = line[len(_SOURCE_PREFIX):].strip()
                    if source.startswith(_CHART_TEMPLATES_PREFIX):
                        rendered_templates.add(source[len(_CHART_TEMPLATES_PREFIX):])
        self.assertEqual(
            expected - rendered_templates,
            set(),
            f"chart templates not rendered by any _VALUE_SETS entry: {sorted(expected - rendered_templates)}",
        )

    def test_environment_objects_keep_the_instance_label(self):
        docs = _load_strict(_render(_WEB_CONSOLE_ENVIRONMENT))
        labels = {
            (doc["kind"], doc["metadata"]["name"]): doc["metadata"].get("labels", {})
            for doc in docs
        }
        for obj in _ENVIRONMENT_OBJECTS:
            with self.subTest(obj=obj):
                self.assertIn(obj, labels)
                self.assertEqual(labels[obj].get(_INSTANCE_LABEL), _RELEASE)



class DefaultRenderHelpersTest(unittest.TestCase):
    """The digest and leaf helpers, so the render tests cannot pass on helpers that see nothing."""

    def test_the_mask_replaces_only_the_master_key_value(self):
        text = "  LITELLM_MASTER_KEY: abc\n  OTHER_KEY: abc\n"
        self.assertEqual(_masked(text), "  LITELLM_MASTER_KEY: <generated>\n  OTHER_KEY: abc\n")

    def test_a_changed_document_is_named_by_template_and_object(self):
        one = "---\n# Source: kube-agents/templates/a.yaml\nkind: ConfigMap\nmetadata:\n  name: a\ndata:\n  k: v\n"
        two = one.replace("k: v", "k: w")
        want, got = _render_digests(one), _render_digests(two)
        self.assertNotEqual(want, got)
        self.assertEqual(_changed_documents(want, got), ["changed: kube-agents/templates/a.yaml ConfigMap/a"])

    def test_the_digest_ignores_layout_but_not_content(self):
        block = "kind: ConfigMap\ndata:\n  f: |\n    a\n    b\n"
        flow = 'kind: ConfigMap\ndata:\n  f: "a\\nb"\n'
        self.assertEqual(_content_digest(block), _content_digest(flow))
        self.assertNotEqual(_content_digest(block), _content_digest(block.replace("    b", "    c")))

    def test_a_repeated_object_is_named_by_its_copy(self):
        doc = "---\n# Source: kube-agents/templates/a.yaml\nkind: Role\nmetadata:\n  name: r\nrules: []\n"
        changed = doc + doc.replace("rules: []", "rules: [x]")
        names = [line.split(" ", 1)[1] for line in _render_digests(doc + doc)]
        self.assertEqual(names, ["kube-agents/templates/a.yaml Role/r", "kube-agents/templates/a.yaml Role/r #2"])
        self.assertEqual(
            _changed_documents(_render_digests(doc + doc), _render_digests(changed)),
            ["changed: kube-agents/templates/a.yaml Role/r #2"],
        )

    def test_off_leaves_are_false_empty_or_zero(self):
        values = {"a": {"on": True, "off": False, "s": "", "t": "x", "l": [], "m": {}, "n": 0, "r": 2, "z": None}}
        self.assertEqual(
            sorted(".".join(p) for p in _off_leaves(values)),
            ["a.l", "a.m", "a.n", "a.off", "a.s"],
        )

    def test_the_chart_stamp_refuses_a_chart_yaml_it_cannot_stamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            chart_yaml = pathlib.Path(tmp) / "Chart.yaml"
            chart_yaml.write_text("apiVersion: v2\nversion: 0.1.0\n")
            with self.assertRaises(AssertionError):
                _stamp_chart_yaml(chart_yaml, "1.2.3", "1.2.3")

    def test_off_blocks_are_maps_whose_every_leaf_is_off(self):
        values = {"a": {"x": False, "y": ""}, "b": {"x": False, "y": True}, "c": {"d": {"e": 0}, "f": []}, "g": {}}
        self.assertEqual(sorted(".".join(p) for p in _off_blocks(values)), ["a", "c", "c.d"])

    def test_a_key_with_a_dot_is_escaped_for_set(self):
        self.assertEqual(_set_path(("annotations", "iam.gke.io/x")), "annotations.iam\\.gke\\.io/x")


@unittest.skipUnless(_HELM, "helm not on PATH")
class DefaultRenderTest(unittest.TestCase):
    """What a default install renders stays as recorded, and an unset off value renders nothing new."""

    def test_the_default_render_is_deterministic_apart_from_the_master_key(self):
        first = _masked(_render_cached.__wrapped__(()))
        second = _masked(_render_cached.__wrapped__(()))
        self.assertEqual(
            _changed_documents(_render_digests(first), _render_digests(second)), [],
            "two default renders differ outside LITELLM_MASTER_KEY: a template generates a value per render",
        )
        self.assertEqual(first, second)

    def test_the_default_render_matches_the_recorded_digests(self):
        got = _render_digests(_recorded_render(_CHART))
        if os.environ.get(_UPDATE_ENV) == "1":
            _DEFAULT_RENDER_DIGESTS.parent.mkdir(parents=True, exist_ok=True)
            _DEFAULT_RENDER_DIGESTS.write_text("\n".join(_digest_header() + got) + "\n")
        want = _read_digests(_DEFAULT_RENDER_DIGESTS)
        if want != got:
            self.fail(
                "the default render changed: " + " | ".join(_changed_documents(want, got))
                + f". If the change is intended, regenerate the record with: {_REGENERATE_COMMAND}"
            )

    def test_a_release_stamp_leaves_the_record_as_it_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            stamped = pathlib.Path(tmp) / _CHART.name
            shutil.copytree(_CHART, stamped)
            # The stamp's own shape: the bare SemVer release tag in both
            # (scripts/release/common.sh, stamp_helm_chart_versions).
            _stamp_chart_yaml(stamped / "Chart.yaml", "1.2.3", "1.2.3")
            (stamped / _RELEASE_DIGESTS_NAME).write_text(
                'appVersion: "1.2.3"\nimages:\n  a2a-worker: "sha256:' + "a" * 64 + '"\n'
            )
            self.assertNotEqual(
                _render_digests(_helm_template(stamped, ())), _render_digests(_render([])),
                "precondition: the stamp should change the plain render, or this case proves nothing",
            )
            self.assertEqual(
                _changed_documents(_render_digests(_recorded_render(_CHART)), _render_digests(_recorded_render(stamped))),
                [],
                "a release-stamped chart must match the same record as main",
            )

    def test_an_off_value_renders_the_same_unset(self):
        default = _masked(_render([]))
        if default != _masked(_render_cached.__wrapped__(())):
            self.fail("the default render is not deterministic, so no unset value can be compared with it: "
                      "see test_the_default_render_is_deterministic_apart_from_the_master_key")
        values = yaml.safe_load(_VALUES_FILE.read_text())
        leaves = [p for p in _off_leaves(values) + _off_blocks(values) if ".".join(p) not in _REQUIRED_KEYS]
        self.assertGreater(len(leaves), 50, "found too few off-by-default values: is values.yaml read?")
        unset = {p: ("--set", f"{_set_path(p)}=null") for p in leaves}
        with concurrent.futures.ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
            renders = dict(zip(unset, pool.map(_render_or_error, unset.values())))
        for path, rendered in renders.items():
            key = ".".join(path)
            same = _masked(rendered) == default
            with self.subTest(value=key):
                if key in _UNSET_DIFFERS_FROM_OFF:
                    self.assertFalse(
                        same,
                        f"{key} now renders the same unset: drop it from _UNSET_DIFFERS_FROM_OFF",
                    )
                elif not same:
                    detail = rendered if rendered.startswith("<render failed") else " | ".join(
                        _changed_documents(_render_digests(default), _render_digests(rendered)))
                    self.fail(
                        f"{key} is off by default but renders differently unset ({detail}). An opt-in "
                        "value must render nothing until an install sets it: test it with `if`, not "
                        "by printing it."
                    )

    def test_an_unset_telemetry_value_renders_as_off_with_otel_on(self):
        # The unset-off check unsets one value on the defaults, where otel is
        # off; with litellm.otel on, the collector namespace check reads
        # telemetry too, and toString turns a nil into "<nil>" (#8637).
        otel = ("--set", "litellm.otel=true")
        want = _masked(_render(otel))
        for unset in ("telemetry=null", "telemetry.collectorNamespace=null"):
            with self.subTest(unset=unset):
                got = _masked(_render_or_error(otel + ("--set", unset)))
                self.assertEqual(got, want, f"{unset} with litellm.otel on renders differently: {got[:200]}")

    def test_an_unset_telemetry_value_renders_as_off_in_the_static_litellm_policy(self):
        # Without platformAgent the static litellm-policy renders, and it
        # names the collector's namespace through kube-agents.otlpCollectorNamespace,
        # a path no default render reaches (#8637).
        base = (*_VERTEX_WITHOUT_PLATFORM_AGENT, "--set", "litellm.otel=true")
        want = _masked(_render(base))
        self.assertIn("litellm-policy", want, "precondition: the static litellm-policy did not render")
        for unset in ("telemetry=null", "telemetry.collectorNamespace=null", "telemetry.otlpEndpoint=null"):
            with self.subTest(unset=unset):
                got = _masked(_render_or_error((*base, "--set", unset)))
                self.assertEqual(got, want, f"{unset} without platformAgent renders differently: {got[:200]}")

    def test_every_known_gap_is_still_a_value(self):
        values = yaml.safe_load(_VALUES_FILE.read_text())
        leaves = {".".join(p) for p in _off_leaves(values) + _off_blocks(values)}
        self.assertEqual(set(_UNSET_DIFFERS_FROM_OFF) - leaves, set())


if __name__ == "__main__":
    unittest.main()
