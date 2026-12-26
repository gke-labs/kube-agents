"""The chart's shadow-mode replay proxy (litellm.replayShadow).

Off, the chart renders nothing of it. On, the proxy takes the inference-gateway
Service while LiteLLM moves behind inference-gateway-upstream, the two told
apart by one label key, and the proxy keeps `app: litellm` because the worker
pods' egress policies admit only that label. The schema refuses the proxy
without an image and a job kind. The quota preflight counts its pods.

The render tests need helm: without it they skip on a laptop and fail with CI
set, the rule tests/test_rendered_workloads_rollout_quota.py follows.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _ROOT / "charts" / "kube-agents"
_TEMPLATE = _CHART / "templates" / "litellm.yaml"
_CI_ENV = _ROOT / "hack" / "ci-env.sh"
_LITELLM_POLICY_GO = _ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_litellm_policy.go"

_REQUIRED = (
    "platformAgent.harness.clusterName=ci-cluster",
    "platformAgent.harness.location=us-central1",
    "platformAgent.harness.projectId=ci-project",
)
_ROLE = "kubeagents.x-k8s.io/inference-role"
_IMAGE_REPOSITORY = "us-central1-docker.pkg.dev/pool/kube-agents/replay-proxy-shadow"
_IMAGE_TAG = "pr-4700-abcdef0-1790000000000000000"
_ON = (
    "litellm.replayShadow.enabled=true",
    f"litellm.replayShadow.image.repository={_IMAGE_REPOSITORY}",
    f"litellm.replayShadow.image.tag={_IMAGE_TAG}",
    "litellm.replayShadow.job.kind=presubmit",
    "litellm.replayShadow.job.project=pool",
    "litellm.replayShadow.job.build=1790000000000000000",
    "litellm.replayShadow.job.pr=4700",
)
_PROXY = "inference-replay-shadow"
# Every job kind the CI files under; tests/test_ci_replay_shadow.py holds the
# other copies equal to this one.
_JOB_KINDS = ("nightly", "nightly-untrusted", "presubmit", "replay-lane")
_PROXY_CONTAINER = "replay-shadow-proxy"
_LITELLM_CONTAINER = "litellm-container"
_HELM_TIMEOUT_SECONDS = 120
# What replay mode's volume keeps free beyond the lane's cache and the proxy's
# budget (charts/kube-agents/templates/litellm.yaml says why).
_REPLAY_VOLUME_HEADROOM_BYTES = 256 * 1024 ** 2

_PROBE_TEMPLATE = """
apiVersion: v1
kind: ConfigMap
metadata:
  name: probe-requirements
data:
  requirements: |
    {{ include "kube-agents.quotaRequirements" . }}
"""


def _helm():
    if shutil.which("helm") is None:
        if os.environ.get("CI"):
            raise AssertionError("helm is not on PATH but CI is set: install helm rather than skipping")
        raise unittest.SkipTest("helm not installed and CI is unset")
    return "helm"


def _render(sets=(), chart=_CHART, show_only=None):
    args = [_helm(), "template", "test-release", str(chart)]
    for value in (*_REQUIRED, *sets):
        args += ["--set-string" if "=" in value and not value.endswith(("=true", "=false")) else "--set", value]
    if show_only:
        args += ["--show-only", show_only]
    return subprocess.run(args, capture_output=True, text=True, timeout=_HELM_TIMEOUT_SECONDS)


def _docs(text):
    return [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]


def _find(docs, kind, name):
    for doc in docs:
        if doc.get("kind") == kind and doc["metadata"]["name"] == name:
            return doc
    raise AssertionError(f"no {kind}/{name} rendered")


def _selects(selector, labels):
    return all(labels.get(k) == v for k, v in selector.items())


class TemplateTextTest(unittest.TestCase):
    """What the template says, without rendering it."""

    def test_proxy_container_is_never_the_name_the_litellm_log_collector_reads(self):
        text = _TEMPLATE.read_text()
        self.assertIn(f"- name: {_PROXY_CONTAINER}", text)
        collector = _CI_ENV.read_text()
        self.assertIn(f'readonly LITELLM_LOG_CONTAINER="{_LITELLM_CONTAINER}"', collector)
        self.assertNotEqual(_PROXY_CONTAINER, _LITELLM_CONTAINER)

    def test_the_operators_usage_poller_reads_the_container_the_chart_names(self):
        """The operator gates its LiteLLM scrape on this container's name and reads no pod
        without it, so a rename on either side would leave the three inference totals
        standing still with no Warning, since an unread pod opens no failure streak."""
        match = re.search(r'^\s*litellmContainerName\s*=\s*"([^"]+)"', _LITELLM_POLICY_GO.read_text(), re.M)
        self.assertIsNotNone(match, f"litellmContainerName not found in {_LITELLM_POLICY_GO}")
        self.assertEqual(match.group(1), _LITELLM_CONTAINER)


class DisabledTest(unittest.TestCase):
    def test_off_by_default_renders_nothing_of_the_proxy(self):
        res = _render()
        self.assertEqual(res.returncode, 0, res.stderr)
        for absent in (_ROLE, "inference-gateway-upstream", _PROXY, _PROXY_CONTAINER, "REPLAY_"):
            self.assertNotIn(absent, res.stdout)

    def test_off_leaves_inference_gateway_selecting_app_litellm_alone(self):
        docs = _docs(_render(show_only="templates/litellm.yaml").stdout)
        self.assertEqual(_find(docs, "Service", "inference-gateway")["spec"]["selector"], {"app": "litellm"})
        labels = _find(docs, "Deployment", "litellm")["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels, {"app": "litellm"})


class EnabledTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        res = _render(_ON, show_only="templates/litellm.yaml")
        if res.returncode != 0:
            raise AssertionError(res.stderr)
        cls.docs = _docs(res.stdout)
        cls.proxy = _find(cls.docs, "Deployment", _PROXY)
        cls.litellm = _find(cls.docs, "Deployment", "litellm")
        cls.proxy_labels = cls.proxy["spec"]["template"]["metadata"]["labels"]
        cls.litellm_labels = cls.litellm["spec"]["template"]["metadata"]["labels"]
        cls.container = cls.proxy["spec"]["template"]["spec"]["containers"][0]
        cls.env = {e["name"]: e.get("value") for e in cls.container["env"]}

    def test_both_pod_kinds_keep_app_litellm_and_differ_by_role(self):
        self.assertEqual(self.proxy_labels, {"app": "litellm", _ROLE: "replay-shadow"})
        self.assertEqual(self.litellm_labels, {"app": "litellm", _ROLE: "litellm"})

    def test_inference_gateway_selects_the_proxy_and_never_litellm(self):
        selector = _find(self.docs, "Service", "inference-gateway")["spec"]["selector"]
        self.assertTrue(_selects(selector, self.proxy_labels))
        self.assertFalse(_selects(selector, self.litellm_labels))

    def test_upstream_selects_litellm_and_never_the_proxy(self):
        upstream = _find(self.docs, "Service", "inference-gateway-upstream")["spec"]
        self.assertTrue(_selects(upstream["selector"], self.litellm_labels))
        self.assertFalse(_selects(upstream["selector"], self.proxy_labels))
        self.assertEqual(upstream["ports"], [{"protocol": "TCP", "port": 80, "targetPort": 8080}])
        self.assertEqual((self.env["REPLAY_UPSTREAM_HOST"], self.env["REPLAY_UPSTREAM_PORT"]),
                         ("inference-gateway-upstream", "80"))

    def test_proxy_deployment_selects_only_its_own_pods(self):
        selector = self.proxy["spec"]["selector"]["matchLabels"]
        self.assertTrue(_selects(selector, self.proxy_labels))
        self.assertFalse(_selects(selector, self.litellm_labels))

    def test_no_selector_keys_on_pod_template_hash(self):
        selectors = [
            _find(self.docs, "Service", "inference-gateway")["spec"]["selector"],
            _find(self.docs, "Service", "inference-gateway-upstream")["spec"]["selector"],
            self.proxy["spec"]["selector"],
            _find(self.docs, "NetworkPolicy", "inference-replay-shadow-egress")["spec"],
        ]
        for selector in selectors:
            self.assertNotIn("pod-template-hash", json.dumps(selector))

    def test_proxy_spreads_over_its_own_pods_of_one_revision(self):
        [spread] = self.proxy["spec"]["template"]["spec"]["topologySpreadConstraints"]
        self.assertEqual(spread["labelSelector"]["matchLabels"], self.proxy["spec"]["selector"]["matchLabels"])
        self.assertEqual(spread["matchLabelKeys"], ["pod-template-hash"])
        self.assertEqual(spread["whenUnsatisfiable"], "ScheduleAnyway")

    def test_probes(self):
        self.assertEqual(self.container["readinessProbe"]["httpGet"], {"path": "/health/readiness", "port": 8080})
        self.assertEqual(self.container["livenessProbe"]["httpGet"], {"path": "/replay/healthz", "port": 8080})

    def test_rollout_never_drops_below_the_running_count(self):
        self.assertEqual(self.proxy["spec"]["replicas"], 2)
        self.assertEqual(self.proxy["spec"]["strategy"]["rollingUpdate"], {"maxSurge": 1, "maxUnavailable": 0})

    def test_security_context(self):
        pod = self.proxy["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertEqual(pod["securityContext"]["runAsUser"], 65532)
        self.assertIs(pod["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        ctx = self.container["securityContext"]
        self.assertIs(ctx["readOnlyRootFilesystem"], True)
        self.assertIs(ctx["allowPrivilegeEscalation"], False)
        self.assertEqual(ctx["capabilities"], {"drop": ["ALL"]})

    def test_container_and_image(self):
        self.assertEqual(self.container["name"], _PROXY_CONTAINER)
        self.assertEqual(self.container["image"], f"{_IMAGE_REPOSITORY}:{_IMAGE_TAG}")

    def test_fingerprint_inputs_are_what_litellm_runs(self):
        annotation = self.litellm["spec"]["template"]["metadata"]["annotations"]["checksum/config"]
        self.assertEqual(self.env["REPLAY_LITELLM_CONFIG_CHECKSUM"], annotation)
        litellm_container = next(c for c in self.litellm["spec"]["template"]["spec"]["containers"]
                                 if c["name"] == _LITELLM_CONTAINER)
        self.assertEqual(self.env["REPLAY_LITELLM_IMAGE"], litellm_container["image"])

    def test_job_tags(self):
        self.assertEqual({k: self.env[k] for k in ("REPLAY_JOB_KIND", "REPLAY_JOB_PROJECT", "REPLAY_JOB_BUILD",
                                                   "REPLAY_JOB_PR")},
                         {"REPLAY_JOB_KIND": "presubmit", "REPLAY_JOB_PROJECT": "pool",
                          "REPLAY_JOB_BUILD": "1790000000000000000", "REPLAY_JOB_PR": "4700"})

    def test_data_budget_sits_under_the_volume_and_the_volume_under_ephemeral_storage(self):
        mib = 1024 ** 2
        volume = self.proxy["spec"]["template"]["spec"]["volumes"][0]
        self.assertEqual(volume["emptyDir"]["sizeLimit"], "2Gi")
        budget = int(self.env["REPLAY_DATA_MAX_BYTES"])
        self.assertLess(budget, 2048 * mib)
        for side in ("requests", "limits"):
            self.assertEqual(self.container["resources"][side]["ephemeral-storage"], "2304Mi")
        self.assertEqual((self.env["REPLAY_STORE_DIR"], self.env["REPLAY_LOG_DIR"]), ("/data/store", "/data/logs"))
        # /data is the one writable mount; the other is the litellm-config
        # ConfigMap the key is read from (tests/test_litellm_replay_key.py).
        self.assertEqual(self.container["volumeMounts"], [
            {"name": "data", "mountPath": "/data"},
            {"name": "litellm-config", "mountPath": "/etc/replay-proxy/litellm-config", "readOnly": True},
        ])

    def test_a_pod_being_replaced_outlives_one_segment_and_one_collector_pass(self):
        segment = int(self.env["REPLAY_LOG_SEGMENT_SECONDS"])
        command = self.container["lifecycle"]["preStop"]["exec"]["command"]
        pre_stop = int(re.search(r"time\.sleep\((\d+)\)", command[-1]).group(1))
        # The collector's pace as CI sets it, not a copy that could drift.
        collector_interval = int(re.search(r"REPLAY_SHADOW_COLLECTOR_INTERVAL_SECONDS=(\d+)", _CI_ENV.read_text()).group(1))
        self.assertGreater(pre_stop, segment + collector_interval)
        self.assertGreater(self.proxy["spec"]["template"]["spec"]["terminationGracePeriodSeconds"], pre_stop)
        # The hook tells the proxy it is draining, where the proxy looks for it.
        self.assertIn(os.path.join(self.env["REPLAY_LOG_DIR"], ".draining"), command[-1])

    def test_egress_policy_allows_dns_and_litellm_only(self):
        policy = _find(self.docs, "NetworkPolicy", "inference-replay-shadow-egress")["spec"]
        self.assertEqual(policy["policyTypes"], ["Egress"])
        self.assertTrue(_selects(policy["podSelector"]["matchLabels"], self.proxy_labels))
        self.assertFalse(_selects(policy["podSelector"]["matchLabels"], self.litellm_labels))
        dns, litellm = policy["egress"]
        self.assertEqual(sorted((p["port"], p["protocol"]) for p in dns["ports"]), [(53, "TCP"), (53, "UDP")])
        self.assertEqual(litellm["ports"], [{"port": 8080, "protocol": "TCP"}])
        [peer] = litellm["to"]
        self.assertEqual(peer, {"podSelector": {"matchLabels": {"app": "litellm", _ROLE: "litellm"}}})


class PdbTest(unittest.TestCase):
    """The LiteLLM budget never counts the proxy; the proxy has its own."""

    def _pdbs(self, sets=()):
        res = _render(sets, show_only="templates/pdb.yaml")
        self.assertEqual(res.returncode, 0, res.stderr)
        return {d["metadata"]["name"]: d["spec"] for d in _docs(res.stdout) if d.get("kind") == "PodDisruptionBudget"}

    def test_off_the_litellm_budget_selects_app_litellm_and_there_is_no_proxy_budget(self):
        pdbs = self._pdbs()
        self.assertEqual(pdbs["litellm"]["selector"]["matchLabels"], {"app": "litellm"})
        self.assertNotIn(_PROXY, pdbs)

    def test_on_each_budget_selects_one_pod_kind(self):
        docs = _docs(_render(_ON, show_only="templates/litellm.yaml").stdout)
        proxy_labels = _find(docs, "Deployment", _PROXY)["spec"]["template"]["metadata"]["labels"]
        litellm_labels = _find(docs, "Deployment", "litellm")["spec"]["template"]["metadata"]["labels"]
        pdbs = self._pdbs(_ON)
        litellm, proxy = pdbs["litellm"], pdbs[_PROXY]
        self.assertTrue(_selects(litellm["selector"]["matchLabels"], litellm_labels))
        self.assertFalse(_selects(litellm["selector"]["matchLabels"], proxy_labels))
        self.assertTrue(_selects(proxy["selector"]["matchLabels"], proxy_labels))
        self.assertFalse(_selects(proxy["selector"]["matchLabels"], litellm_labels))
        self.assertEqual((litellm["maxUnavailable"], proxy["maxUnavailable"]), (1, 1))
        self.assertNotIn("minAvailable", proxy)


class SchemaTest(unittest.TestCase):
    def test_on_without_a_job_kind_is_refused(self):
        sets = [s for s in _ON if not s.startswith("litellm.replayShadow.job.kind")]
        res = _render(sets)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("/litellm/replayShadow/job/kind", res.stderr)

    def test_every_kind_the_ci_files_under_renders_and_is_stamped(self):
        for kind in _JOB_KINDS:
            with self.subTest(kind=kind):
                # The lane's kind renders only in replay mode, which takes both switches.
                lane = ("litellm.replayShadow.mode=replay", "litellm.replayShadow.allowServe=true") \
                    if kind == "replay-lane" else ()
                res = _render([*_ON, f"litellm.replayShadow.job.kind={kind}", *lane],
                              show_only="templates/litellm.yaml")
                self.assertEqual(res.returncode, 0, res.stderr)
                container = _find(_docs(res.stdout), "Deployment", _PROXY)["spec"]["template"]["spec"]["containers"][0]
                self.assertEqual({e["name"]: e.get("value") for e in container["env"]}["REPLAY_JOB_KIND"], kind)

    def test_on_with_an_unknown_job_kind_is_refused(self):
        res = _render([*_ON, "litellm.replayShadow.job.kind=weekly"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("/litellm/replayShadow/job/kind", res.stderr)

    def test_on_without_an_image_is_refused(self):
        sets = [s for s in _ON if not s.startswith("litellm.replayShadow.image.")]
        res = _render(sets)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("/litellm/replayShadow/image/repository", res.stderr)
        self.assertIn("/litellm/replayShadow/image/tag", res.stderr)

    def test_off_needs_neither(self):
        res = _render(["litellm.replayShadow.enabled=false"])
        self.assertEqual(res.returncode, 0, res.stderr)


_RECORD = tuple(s for s in _ON if not s.startswith("litellm.replayShadow.job.kind")) + (
    "litellm.replayShadow.job.kind=nightly", "litellm.replayShadow.mode=record")
_REPLAY = tuple(s for s in _ON if not s.startswith("litellm.replayShadow.job.kind")) + (
    "litellm.replayShadow.job.kind=replay-lane", "litellm.replayShadow.mode=replay",
    "litellm.replayShadow.allowServe=true")
# A pull request's run in replay mode (EVAL_REPLAY_PRESUBMIT), before its case list.
_PRESUBMIT_REPLAY = (*_ON, "litellm.replayShadow.mode=replay", "litellm.replayShadow.allowServe=true")
_MODE_VARS = ("REPLAY_MODE", "REPLAY_CACHE_DIR", "REPLAY_ALLOW_SERVE")
_SAFE_TO_EVICT = "cluster-autoscaler.kubernetes.io/safe-to-evict"


def _proxy_pod_template(sets):
    res = _render(sets, show_only="templates/litellm.yaml")
    if res.returncode != 0:
        raise AssertionError(res.stderr)
    return _find(_docs(res.stdout), "Deployment", _PROXY)["spec"]["template"]


def _proxy_env(sets):
    container = _proxy_pod_template(sets)["spec"]["containers"][0]
    return {e["name"]: e.get("value") for e in container["env"]}


def _proxy_pod_annotations(sets):
    return _proxy_pod_template(sets)["metadata"].get("annotations") or {}


class ModesTest(unittest.TestCase):
    """record and replay (values.yaml, replayShadow.mode): replay takes two switches; shadow is unchanged."""

    def test_the_default_mode_renders_what_shadow_rendered_before_the_modes(self):
        env = _proxy_env(_ON)
        for name in _MODE_VARS:
            self.assertNotIn(name, env)
        self.assertEqual(env["REPLAY_DATA_MAX_BYTES"], "1610612736")
        self.assertEqual(_proxy_env([*_ON, "litellm.replayShadow.mode=shadow"]), env)

    def test_record_saves_under_the_cache_dir_and_never_serves(self):
        env = _proxy_env(_RECORD)
        self.assertEqual((env["REPLAY_MODE"], env["REPLAY_CACHE_DIR"]), ("record", "/data/replay-cache"))
        self.assertNotIn("REPLAY_ALLOW_SERVE", env)
        self.assertEqual(env["REPLAY_DATA_MAX_BYTES"], "1610612736", "the proxy counts the cache in the budget")

    def test_replay_with_both_switches_serves(self):
        env = _proxy_env(_REPLAY)
        self.assertEqual((env["REPLAY_MODE"], env["REPLAY_ALLOW_SERVE"], env["REPLAY_JOB_KIND"]),
                         ("replay", "yes", "replay-lane"))
        self.assertEqual(env["REPLAY_DATA_MAX_BYTES"], "268435456", "the seeded cache sits outside the budget")

    def test_the_lanes_cache_and_replays_budget_fit_the_volume_together(self):
        # The lane's two cache limits as CI sets them (served and stored messages, #7036), not
        # copies that could drift: both are seeded into every pod beside the logs and store.
        cache = 0
        for name in ("REPLAY_LANE_CACHE_MAX_BYTES", "REPLAY_LANE_MESSAGE_MAX_BYTES"):
            match = re.search(rf"{name}=\$\(\((\d+(?: \* \d+)*)\)\)", _CI_ENV.read_text())
            self.assertIsNotNone(match, f"hack/ci-env.sh sets {name}=$((a * b * ...)), which this reads")
            limit = 1
            for factor in match.group(1).split(" * "):
                limit *= int(factor)
            cache += limit
        template = _proxy_pod_template(_REPLAY)
        size = template["spec"]["volumes"][0]["emptyDir"]["sizeLimit"]
        self.assertTrue(size.endswith("Gi"), size)
        volume = int(size[:-len("Gi")]) * 1024 ** 3
        budget = int(_proxy_env(_REPLAY)["REPLAY_DATA_MAX_BYTES"])
        self.assertGreaterEqual(volume - cache - budget, _REPLAY_VOLUME_HEADROOM_BYTES)

    def test_replay_without_allow_serve_or_allow_serve_without_replay_is_refused(self):
        without = [s for s in _REPLAY if "allowServe" not in s]
        alone = [*_ON, "litellm.replayShadow.allowServe=true"]
        for sets in (without, [*without, "litellm.replayShadow.allowServe=false"], alone,
                     [*_RECORD, "litellm.replayShadow.allowServe=true"]):
            with self.subTest(sets=sets[-2:]):
                res = _render(sets)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("/litellm/replayShadow", res.stderr)

    def test_each_mode_is_held_to_its_job_kind(self):
        for sets in ([*_RECORD, "litellm.replayShadow.job.kind=presubmit"],
                     [*_REPLAY, "litellm.replayShadow.job.kind=nightly"],
                     [*_REPLAY, "litellm.replayShadow.job.kind=presubmit"],
                     [*_ON, "litellm.replayShadow.job.kind=replay-lane"]):
            with self.subTest(sets=sets[-1]):
                res = _render(sets)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("/litellm/replayShadow", res.stderr)

    def test_the_cache_dir_is_one_directory_beside_logs_and_store(self):
        for cache_dir in ("/data/logs", "/data/store", "/etc/cache", "/data/a/b", "/data/../x"):
            with self.subTest(cache_dir=cache_dir):
                res = _render([*_RECORD, f"litellm.replayShadow.cacheDir={cache_dir}"])
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("/litellm/replayShadow/cacheDir", res.stderr)
        self.assertEqual(_proxy_env([*_RECORD, "litellm.replayShadow.cacheDir=/data/answers"])["REPLAY_CACHE_DIR"],
                         "/data/answers")

    def test_only_a_replay_pod_refuses_autoscaler_scale_down(self):
        """A replay pod holds the seeded cache in its emptyDir, and a replacement serves nothing
        until the collector's next pass seeds it. Shadow and record pods have no seeded
        cache, and lose only what their preStop drain cannot hand the collector."""
        for mode, sets, expected in (("replay", _REPLAY, "false"), ("record", _RECORD, None), ("shadow", _ON, None)):
            with self.subTest(mode=mode):
                self.assertEqual(_proxy_pod_annotations(sets).get(_SAFE_TO_EVICT), expected)

    def test_an_unknown_mode_is_refused(self):
        res = _render([*_ON, "litellm.replayShadow.mode=serve"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("/litellm/replayShadow/mode", res.stderr)

    def test_serve_cases_render_in_replay_mode_only_and_only_when_listed(self):
        cases = "litellm.replayShadow.serveCases={case-a,case.b_2}"
        self.assertEqual(_proxy_env([*_REPLAY, cases])["REPLAY_SERVE_CASES"], "case-a,case.b_2")
        for sets in (_REPLAY, [*_RECORD, cases], [*_ON, cases]):
            with self.subTest(sets=sets[-1]):
                self.assertNotIn("REPLAY_SERVE_CASES", _proxy_env(sets))

    def test_a_serve_case_that_is_not_a_case_id_is_refused(self):
        for cases in ("{has space}", "{-dash}", "{a/b}", "{case-a,case-a}"):
            with self.subTest(cases=cases):
                res = _render([*_REPLAY, f"litellm.replayShadow.serveCases={cases}"])
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("/litellm/replayShadow/serveCases", res.stderr)

    def test_a_presubmit_replays_only_with_a_case_list(self):
        """EVAL_REPLAY_PRESUBMIT (hack/ci-env.sh): a pull request's proxy serves, and only the listed cases.

        The proxy serves every request when REPLAY_SERVE_CASES is empty, so the
        schema refuses a presubmit in replay mode without a list. The values are
        set the way replay_shadow_helm_args sets them, one indexed string each."""
        presubmit = [*_PRESUBMIT_REPLAY, "litellm.replayShadow.serveCases[0]=case-a",
                     "litellm.replayShadow.serveCases[1]=case.b_2"]
        env = _proxy_env(presubmit)
        self.assertEqual((env["REPLAY_MODE"], env["REPLAY_ALLOW_SERVE"], env["REPLAY_JOB_KIND"], env["REPLAY_SERVE_CASES"]),
                         ("replay", "yes", "presubmit", "case-a,case.b_2"))
        self.assertEqual(_proxy_pod_annotations(presubmit).get(_SAFE_TO_EVICT), "false")
        res = _render(_PRESUBMIT_REPLAY)
        self.assertNotEqual(res.returncode, 0, "the default empty list")
        self.assertIn("/litellm/replayShadow", res.stderr)
        for kind in ("nightly", "nightly-untrusted"):
            with self.subTest(kind=kind):
                res = _render([*presubmit, f"litellm.replayShadow.job.kind={kind}"])
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("/litellm/replayShadow", res.stderr)


class ModeValuesTextTest(unittest.TestCase):
    """What values.yaml ships, read without helm: the default never serves."""

    def test_the_defaults_are_shadow_and_no_serving(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text())["litellm"]["replayShadow"]
        self.assertEqual((values["mode"], values["allowServe"], values["cacheDir"], values["serveCases"]),
                         ("shadow", False, "/data/replay-cache", []))
        cache_dir = re.search(r'readonly REPLAY_CACHE_POD_DIR="/data/\$\{REPLAY_CACHE_SUBDIR\}"', _CI_ENV.read_text())
        self.assertIsNotNone(cache_dir, "hack/ci-env.sh sets the same cache directory the chart defaults to")
        self.assertIn('readonly REPLAY_CACHE_SUBDIR="replay-cache"', _CI_ENV.read_text())


class QuotaTest(unittest.TestCase):
    """kube-agents.quotaRequirements counts the proxy's two pods, through a probe template."""

    @classmethod
    def setUpClass(cls):
        _helm()
        cls.tmp = tempfile.mkdtemp()
        cls.chart = pathlib.Path(cls.tmp) / "kube-agents"
        shutil.copytree(_CHART, cls.chart)
        (cls.chart / "templates" / "zz-probe.yaml").write_text(_PROBE_TEMPLATE)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def requirements(self, sets=()):
        res = _render(sets, chart=self.chart, show_only="templates/zz-probe.yaml")
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(_docs(res.stdout)[0]["data"]["requirements"])

    def test_two_proxy_pods_are_counted(self):
        off, on = self.requirements(), self.requirements(_ON)
        mib = 1024 ** 2
        self.assertEqual(on["pods"] - off["pods"], 2)
        self.assertEqual(on["requestsCpu"] - off["requestsCpu"], 2 * 100)
        self.assertEqual(on["limitsCpu"] - off["limitsCpu"], 2 * 1000)
        self.assertEqual(on["requestsMemory"] - off["requestsMemory"], 2 * 512 * mib)
        self.assertEqual(on["limitsMemory"] - off["limitsMemory"], 2 * 2048 * mib)
        self.assertEqual(on["requestsEphemeral"] - off["requestsEphemeral"], 2 * 2304 * mib)

    def test_not_counted_without_litellm(self):
        self.assertEqual(self.requirements(["litellm.enabled=false"])["pods"],
                         self.requirements(["litellm.enabled=false", *_ON])["pods"])


if __name__ == "__main__":
    unittest.main()
