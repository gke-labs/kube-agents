"""Unit tests for prerecord_check.py: the answer-path check before a nightly records (#9151).

Run: python3 -m unittest discover -s hack/replay-proxy -p 'test_*.py'

Every read goes through a fake runner holding one clean cluster, which each
test spoils in one place; what the real cluster prints is what the scan of the
pool's host clusters read (GKE's webhooks, add-on DaemonSets and per-cluster DNS
zones; the gke-* namespaces' add-on label, the balloon pod's shape, and GKE's
image registries: gke.gcr.io and regional gke-release mirrors, read read-only on
all 36 readable pool host clusters, 2026-12-15).
"""

import contextlib
import copy
import io
import json
import os
import pathlib
import re
import signal
import tempfile
import unittest

import prerecord_check as pc

NS = "kubeagents-system"
LITELLM_IMAGE = "ghcr.io/berriai/litellm:v1.108.18@sha256:" + "a" * 64
PROXY_IMAGE = "us-central1-docker.pkg.dev/p/r/replay-shadow-proxy:pr-1-abc"
PROXY_DIGEST = "sha256:" + "b" * 64


def labelled(name, labels=None, annotations=None, owner=None, **extra):
    meta = {"name": name, "labels": labels or {}, "annotations": annotations or {}}
    if owner:
        meta["ownerReferences"] = [owner]
    return {"metadata": meta, **extra}


CHART = {"app.kubernetes.io/part-of": "kube-agents"}


def deployment(name, image, env):
    return {"kind": "Deployment", "metadata": {"name": name, "labels": CHART},
            "spec": {"template": {"spec": {"containers": [{"name": name + "-c", "image": image, "env": env}]}}}}


def pod(name, deploy, image, env, digest, terminating=False):
    meta = {"name": name, "labels": CHART, "ownerReferences": [{"kind": "ReplicaSet", "name": deploy + "-rs"}]}
    if terminating:
        meta["deletionTimestamp"] = "2026-12-15T00:00:00Z"
    return {"metadata": meta, "spec": {"containers": [{"name": deploy + "-c", "image": image, "env": env}]},
            "status": {"containerStatuses": [{"name": deploy + "-c", "imageID": f"repo@{digest}"}]}}


def service(name, selector):
    return {"kind": "Service", "metadata": {"name": name, "labels": CHART},
            "spec": {"selector": selector, "ports": [{"port": 4000, "targetPort": 4000}]}}


class Cluster:
    """A clean cluster, read through the same commands prerecord_check runs."""

    def __init__(self):
        env = [{"name": "A", "value": "1"}]
        self.declared = {
            ("ConfigMap", "litellm-config"): {"kind": "ConfigMap", "metadata": {"name": "litellm-config"}, "data": {"config.yaml": "x"}},
            ("Service", "inference-gateway"): service("inference-gateway", {"app": "litellm", "role": "proxy"}),
            ("Service", "inference-gateway-upstream"): service("inference-gateway-upstream", {"app": "litellm", "role": "upstream"}),
            ("Deployment", "litellm"): deployment("litellm", LITELLM_IMAGE, env),
            ("Deployment", "inference-replay-shadow"): deployment("inference-replay-shadow", PROXY_IMAGE, env),
        }
        self.live = copy.deepcopy(self.declared)
        self.webhooks = [
            labelled("pod-ready.config.common-webhooks.networking.gke.io", {"networking.gke.io/common-webhooks": "true"},
                     webhooks=[{"clientConfig": {"url": "https://localhost:5443/webhook/pod-ready"}}]),
            labelled("gke-vpa-webhook-config", webhooks=[{"clientConfig": {"url": "https://localhost:8120"}}]),
            labelled("gmp-operator.gke-gmp-system.monitoring.googleapis.com", {pc.GKE_ADDON_LABEL: "Reconcile"},
                     webhooks=[{"clientConfig": {"service": {"namespace": "gke-gmp-system", "name": "gmp-operator"}}}]),
            labelled("cert-manager-webhook", {"app.kubernetes.io/managed-by": "Helm"},
                     {pc.HELM_RELEASE_ANNOTATION: "cert-manager"},
                     webhooks=[{"clientConfig": {"service": {"namespace": "cert-manager", "name": "cert-manager-webhook"}}}]),
        ]
        self.kube_dns = {"data": {}}
        self.namespaced = {k: [] for k in pc.NAMESPACED_KINDS}
        self.namespaced["services"] = [labelled(n, CHART) for n in ("inference-gateway", "inference-gateway-upstream")]
        self.namespaced["endpointslices"] = [labelled("inference-gateway-x", owner={"kind": "Service", "name": "inference-gateway"})]
        # The chart's Deployments, which the answer path's ReplicaSets name as owner.
        self.namespaced["deployments"] = [labelled(d, CHART) for d in pc.ANSWER_DEPLOYMENTS]
        # Controllers outside the agent namespace, by resource, for -A lists.
        self.others = {k: [] for k in ("replicasets", "statefulsets", "jobs", "cronjobs")}
        # The chart's custom resources, by resource, in the agent namespace.
        self.custom = {}
        self.daemonsets = [dict(labelled("anetd", {pc.GKE_ADDON_LABEL: "Reconcile"}), metadata={
            "name": "anetd", "namespace": "kube-system", "labels": {pc.GKE_ADDON_LABEL: "Reconcile"}})]
        self.zones = ["eval-internal", "gke-platform-agent-host-2d9f4197-dns"]
        self.other_replicasets = []
        self.other_deployments = []
        # gke-* namespaces GKE creates carry its add-on label; kube-system doesn't.
        self.namespaces = [{"metadata": {"name": n, "labels": l}} for n, l in (
            ("kube-system", {}), ("gke-managed-system", {pc.GKE_ADDON_LABEL: "Reconcile"}),
            ("gke-gmp-system", {pc.GKE_ADDON_LABEL: "Reconcile"}),
            ("gke-zzz", {}), ("default", {}), ("tools", {}), (NS, CHART))]
        # Every pod on the cluster: GKE's host-network add-ons, the chart's
        # shell (added capabilities, in the agent namespace), an ordinary pod.
        self.all_pods = [
            {"metadata": {"name": "anetd-x", "namespace": "kube-system",
                          "ownerReferences": [{"kind": "DaemonSet", "name": "anetd"}]},
             "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/anetd:v1"}]}},
            # GKE's balloon pod: bare, on the host's network, gke.gcr.io/pause running /pause.
            {"metadata": {"name": "gke-system-balloon-pod-x", "namespace": "kube-system"},
             "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/pause:3.6"}]}},
            {"metadata": {"name": "platform-agent-shell-0", "namespace": NS, "labels": CHART},
             "spec": {"containers": [{"securityContext": {"capabilities": {"add": ["CHOWN"]}}}]}},
            {"metadata": {"name": "relay", "namespace": "default"}, "spec": {"containers": [{}]}},
        ]
        self.iam_exit = 0
        # What the verifier writes to --report: a dict, raw text, or None for nothing written.
        self.iam_report = None
        self.helm_exit = 0
        self.registry_digest = PROXY_DIGEST
        self.pods = [pod("litellm-1", "litellm", LITELLM_IMAGE, env, "sha256:" + "a" * 64),
                     pod("proxy-1", "inference-replay-shadow", PROXY_IMAGE, env, PROXY_DIGEST)]
        self.slices = {"inference-gateway": [{"metadata": {"name": "ig-1"}, "endpoints": [{"targetRef": {"kind": "Pod", "name": "proxy-1"}}]}],
                       "inference-gateway-upstream": [{"metadata": {"name": "igu-1"}, "endpoints": [{"targetRef": {"kind": "Pod", "name": "litellm-1"}}]}]}

    def __call__(self, cmd, stdin=None):
        cmd = list(cmd)
        if cmd[0] == "kubectl":
            return self.kubectl(cmd, stdin)
        if cmd[:3] == ["helm", "get", "manifest"]:
            docs = [f"kind: {k}\nmetadata:\n  name: {n}\n" for (k, n) in self.declared]
            return (self.helm_exit, "\n---\n".join(docs), "" if self.helm_exit == 0 else "forbidden")
        if cmd[:4] == ["gcloud", "dns", "managed-zones", "list"]:
            return 0, "\n".join(self.zones), ""
        if cmd[1:4] == ["artifacts", "docker", "images"]:
            return (0, self.registry_digest + "\n", "") if self.registry_digest else (1, "", "not found")
        if "--checks" in cmd:
            if self.iam_report is not None and "--report" in cmd:
                text = self.iam_report if isinstance(self.iam_report, str) else json.dumps(self.iam_report)
                with open(cmd[cmd.index("--report") + 1], "w", encoding="utf-8") as fh:
                    fh.write(text)
            return self.iam_exit, "", ""
        raise AssertionError(f"unexpected command {cmd}")

    def agent_replicasets(self):
        """The answer path's ReplicaSets, then any a test adds, in the agent namespace."""
        return [{"metadata": {"name": d + "-rs", "ownerReferences": [{"kind": "Deployment", "name": d}]}}
                for d in pc.ANSWER_DEPLOYMENTS] + self.namespaced["replicasets"]

    def kubectl(self, cmd, stdin):
        argv = [a for a in cmd[1:] if not a.startswith("--request-timeout")]
        ns = argv[argv.index("-n") + 1] if "-n" in argv else None
        verb = [a for i, a in enumerate(argv) if a not in ("-n", "-o", "json", "-A") and (i == 0 or argv[i - 1] not in ("-n", "-o", "-l"))]
        out = None
        if ns not in (None, NS) and verb[1] in pc.TEMPLATE_CONTROLLERS:
            # Another namespace: the cluster-wide list, narrowed to it.
            items = json.loads(self.kubectl(["kubectl", "get", verb[1], "-A", "-o", "json"], None)[1])["items"]
            return 0, json.dumps({"items": [o for o in items if o["metadata"].get("namespace") == ns]}), ""
        if verb[:1] == ["create"]:
            names = [line.split(":", 1)[1].strip() for line in stdin.splitlines() if line.startswith("  name:")]
            kinds = [line.split(":", 1)[1].strip() for line in stdin.splitlines() if line.startswith("kind:")]
            # Real kubectl prints one JSON document per object, back to back.
            return 0, "\n".join(json.dumps(self.declared[(k, n)], indent=4) for k, n in zip(kinds, names)), ""
        elif verb[1] in ("mutatingwebhookconfigurations", "validatingwebhookconfigurations"):
            out = {"items": self.webhooks}
        elif verb[1:3] == ["configmap", "kube-dns"]:
            out = self.kube_dns
        elif verb[1] == "configmap":
            out = self.live[("ConfigMap", verb[2])]
        elif verb[1] == "service":
            out = self.live[("Service", verb[2])]
        elif verb[1] == "deployment":
            out = self.live[("Deployment", verb[2])]
        elif verb[1] == "replicasets" and "-A" in argv:
            out = {"items": [dict(r, metadata=dict(r["metadata"], namespace=NS)) for r in self.agent_replicasets()]
                   + self.other_replicasets + self.others["replicasets"]}
        elif verb[1] in ("statefulsets", "jobs", "cronjobs") and "-A" in argv:
            out = {"items": self.others[verb[1]]}
        elif verb[1].endswith("." + pc.CR_GROUP):
            out = {"items": self.custom.get(verb[1], [])}
        elif verb[1] == "replicasets":
            out = {"items": self.agent_replicasets()}
        elif verb[1] == "endpointslices" and "-l" in argv:
            svc = argv[argv.index("-l") + 1].split("=", 1)[1]
            out = {"items": self.slices.get(svc, [])}
        elif verb[1] == "daemonsets" and "-A" in argv:
            out = {"items": self.daemonsets}
        elif verb[1] == "pods" and "-A" in argv:
            out = {"items": self.all_pods}
        elif verb[1] == "namespaces":
            out = {"items": self.namespaces}
        elif verb[1] == "deployments" and "-A" in argv:
            out = {"items": [dict(d, metadata=dict(d["metadata"], namespace=NS)) for d in self.namespaced["deployments"]]
                   + self.other_deployments}
        elif verb[1] == "pods" and ns == NS:
            # The namespace sweep and the answer-path read ask for the same list.
            out = {"items": self.pods + self.namespaced["pods"]}
        elif verb[1] in pc.NAMESPACED_KINDS:
            out = {"items": self.namespaced[verb[1]]}
        if out is None:
            raise AssertionError(f"unexpected kubectl {argv}")
        return 0, json.dumps(with_uids(out)), ""


def with_uids(out):
    """A list as the API server returns it: every object and ownerReference has
    a uid. One not given is "u-<name>"; a test sets uid=None to leave it out."""
    out = copy.deepcopy(out)
    for obj in out.get("items", []):
        meta = obj.setdefault("metadata", {})
        meta.setdefault("uid", "u-" + meta.get("name", ""))
        for ref in meta.get("ownerReferences") or []:
            ref.setdefault("uid", "u-" + ref.get("name", ""))
    return out


def iam_report(*finding_ids, details=(), unread=()):
    """The verifier's --report with a failing IAM record naming these findings."""
    record = {"status": "fail", "findings": [{"id": i} for i in finding_ids], "details": list(details), "unread": list(unread)}
    return {"schema_version": 1, "project": "p", "checks": {"iam": record}}


def keep_process_state(test):
    """pc.main installs a SIGTERM handler and sets a deadline for the whole process; put both back so no later
    test or the runner inherits them."""
    test.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
    test.addCleanup(pc._DEADLINE.__setitem__, 0, pc._DEADLINE[0])


def check(cluster, verifier="v.py"):
    args = pc.parse(["--project", "p", "--verifier", verifier])
    c = pc.Check(args, cluster)
    return c.run_all(), c


class CleanTest(unittest.TestCase):
    def test_a_clean_answer_path_passes(self):
        code, c = check(Cluster())
        self.assertEqual((code, c.findings, c.unread), (pc.EXIT_CLEAN, [], []))


class _MismatchBase(unittest.TestCase):
    def assert_mismatch(self, cluster, fragment):
        code, c = check(cluster)
        self.assertEqual(code, pc.EXIT_MISMATCH, c.unread)
        self.assertTrue(any(fragment in f for f in c.findings), c.findings)


class LeftoverTest(_MismatchBase):

    def test_a_webhook_neither_the_charts_nor_gkes_is_a_mismatch(self):
        cl = Cluster()
        cl.webhooks.append(labelled("rewrite-proxy", webhooks=[{"clientConfig": {"service": {"namespace": "default", "name": "x"}}}]))
        self.assert_mismatch(cl, "rewrite-proxy")

    def test_gkes_label_alone_does_not_vouch_for_a_service_outside_gkes_namespaces(self):
        cl = Cluster()
        cl.webhooks.append(labelled("fake-addon", {pc.GKE_ADDON_LABEL: "Reconcile"},
                                    webhooks=[{"clientConfig": {"service": {"namespace": NS, "name": "x"}}}]))
        self.assert_mismatch(cl, "fake-addon")

    def test_another_helm_releases_webhook_is_a_mismatch(self):
        cl = Cluster()
        cl.webhooks.append(labelled("other", {"app.kubernetes.io/managed-by": "Helm"}, {pc.HELM_RELEASE_ANNOTATION: "theirs"},
                                    webhooks=[{"clientConfig": {"service": {"namespace": "x", "name": "y"}}}]))
        self.assert_mismatch(cl, "other")

    def test_kube_dns_stub_domains_are_a_mismatch(self):
        cl = Cluster()
        cl.kube_dns = {"data": {"stubDomains": '{"googleapis.com": ["10.0.0.9"]}'}}
        self.assert_mismatch(cl, "stubDomains")

    def test_an_unlabelled_service_in_the_namespace_is_a_mismatch(self):
        cl = Cluster()
        cl.namespaced["services"].append(labelled("intercept"))
        self.assert_mismatch(cl, "services/intercept")

    def test_a_non_gke_daemonset_elsewhere_is_a_mismatch(self):
        cl = Cluster()
        cl.daemonsets.append({"metadata": {"name": "sniffer", "namespace": "default", "labels": {}}})
        self.assert_mismatch(cl, "default/sniffer")

    def test_an_unexpected_dns_zone_is_a_mismatch(self):
        cl = Cluster()
        cl.zones.append("googleapis-override")
        self.assert_mismatch(cl, "googleapis-override")

    def test_failed_iam_is_a_mismatch(self):
        cl = Cluster()
        cl.iam_exit = 1
        self.assert_mismatch(cl, "IAM")

    def test_missing_grants_alone_pass_and_are_kept_in_the_report(self):
        # #9927's network-planter role, not yet granted everywhere: a missing grant changes no recorded answer.
        cl = Cluster()
        cl.iam_exit = 1
        cl.iam_report = iam_report("iam/eval-runner/missing/network-planter-role", "iam/platform-gsa/missing/roles/viewer",
                                   "iam/litellm-gsa/absent", "iam/platform-gsa/workload-identity",
                                   "iam/fleet-reader/token-creator/the-eval-runner")
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))
        self.assertEqual(len(c.ignored_iam), 5)
        self.assertTrue(any("ignored" in note for note in c.notes))

    def test_an_extra_public_or_widened_grant_is_still_a_mismatch(self):
        for finding in ("iam/platform-gsa/extra/roles/editor", "iam/public/roles/viewer",
                        "iam/platform-gsa/calendar-mode-advice-role/permissions", "iam/failed", "iam/something/new"):
            with self.subTest(finding=finding):
                cl = Cluster()
                cl.iam_exit = 1
                cl.iam_report = iam_report("iam/eval-runner/missing/network-planter-role", finding)
                code, c = check(cl)
                self.assertEqual(code, pc.EXIT_MISMATCH)
                self.assertEqual(c.findings, [f"project IAM: {finding} (v.py --checks iam)"])
                self.assertEqual(c.ignored_iam, ["iam/eval-runner/missing/network-planter-role"])

    def test_an_iam_report_it_cannot_read_fails_closed(self):
        for report in ("{not json", {"checks": {}}, {"checks": {"iam": {"status": "fail", "findings": []}}},
                       {"checks": {"iam": {"status": "fail", "findings": [{"observed": "no id"}]}}}, None):
            with self.subTest(report=report):
                cl = Cluster()
                cl.iam_exit = 1
                cl.iam_report = report
                code, c = check(cl)
                self.assertEqual(code, pc.EXIT_MISMATCH)
                self.assertTrue(any("could not be read" in f for f in c.findings), c.findings)

    def test_lease_silent_findings_are_ignored(self):
        counted, ignored, _, _ = pc.iam_report_findings(json.dumps(iam_report("iam/odd/lease-silent", "iam/public/roles/x")),
                                                        frozenset({"iam/odd/lease-silent"}))
        self.assertEqual((counted, ignored), (["iam/public/roles/x"], ["iam/odd/lease-silent"]))

    def test_a_policy_it_could_not_read_fails_closed_beside_ignored_findings(self):
        # The verifier names no finding for a read or parse it could not finish; the grants that would show an
        # extra or widened binding went unread, so the ignorable finding beside it does not make the run clean.
        for detail in ("Failed reading the IAM policy for p: permission denied", "Failed parsing the IAM policy for p: bad json",
                       "Failed parsing roles/x on p: oops"):
            with self.subTest(detail=detail):
                cl = Cluster()
                cl.iam_exit = 1
                cl.iam_report = iam_report("iam/platform-gsa/workload-identity", details=["some aggregate line", detail])
                code, c = check(cl)
                self.assertEqual(code, pc.EXIT_MISMATCH)
                self.assertTrue(any("not fully read" in f for f in c.findings), c.findings)

    def test_a_bound_calendar_role_it_could_not_read_fails_closed_unless_absent(self):
        # The verifier files an unreadable bound role under its missing finding; only a NOT_FOUND means absent.
        # The project id sits in the prefix and may hold a word like 404; only the quoted error decides.
        p = "kube-agents-evals-404"
        prefix = (f"The platform agent GSA is bound to projects/{p}/roles/kubeAgentsCalendarModeAdvice on {p}, "
                  "but the role could not be read (")
        for err, want in (("ERROR: (gcloud.iam.roles.describe) INVALID_ARGUMENT: bad", pc.EXIT_MISMATCH),
                          ("File /creds.json was not found.", pc.EXIT_MISMATCH),
                          ("ERROR: (gcloud.iam.roles.describe) NOT_FOUND: The role named x was not found.", pc.EXIT_CLEAN)):
            with self.subTest(err=err):
                cl = Cluster()
                cl.iam_exit = 1
                cl.iam_report = iam_report("iam/platform-gsa/missing/calendar-mode-advice-role",
                                           details=[prefix + err + "), so the binding grants nothing"])
                code, c = check(cl)
                self.assertEqual(code, want, c.findings)

    def test_only_the_quoted_errors_error_line_says_absent(self):
        # The offset, the spelling and the line are each pinned: a NOT_FOUND: in the prefix, without its colon, in
        # another case, or on a line after the quoted error's ERROR: line is not the role absent; a WARNING: line
        # before it does not hide it.
        p = "kube-agents-evals-7"
        prefix = (f"The platform agent GSA is bound to projects/{p}/roles/kubeAgentsCalendarModeAdvice on {p}, "
                  "but the role could not be read (")
        suffix = "), so the binding grants nothing"
        for err, unread in (
            ("ERROR: (gcloud.iam.roles.describe) NOT_FOUND: The role named x was not found.", False),
            ("ERROR: (gcloud.iam.roles.describe) NOT_FOUND The role named x was not found.", True),
            ("ERROR: (gcloud.iam.roles.describe) not_found: the role named x was not found.", True),
            ("ERROR: (gcloud.iam.roles.describe) Not_Found: x", True),
            ("ERROR: (gcloud.iam.roles.describe) INVALID_ARGUMENT: bad\ncaused by: NOT_FOUND: something else", True),
            ("ERROR: (gcloud.iam.roles.describe) 404 the role was not found", True),
            ("WARNING: This command is using service account impersonation.\n"
             "ERROR: (gcloud.iam.roles.describe) NOT_FOUND: The role named x was not found.", False),
            ("WARNING: Python 3.9 is deprecated.\nERROR: (gcloud.iam.roles.describe) INVALID_ARGUMENT: bad", True),
        ):
            with self.subTest(err=err):
                self.assertEqual(pc.unreadable_role(prefix + err + suffix), unread)
        # The search starts after the prefix: a prefix that carried the word reads nothing into it.
        self.assertTrue(pc.unreadable_role(prefix.replace(f"on {p}", "on NOT_FOUND:") + "ERROR: INVALID_ARGUMENT: x" + suffix))

    def test_the_unreadable_roles_finding_keeps_the_errors_status(self):
        cl = Cluster()
        cl.iam_exit = 1
        detail = ("The platform agent GSA is bound to projects/kube-agents-evals-7/roles/kubeAgentsCalendarModeAdvice on "
                  "kube-agents-evals-7, but the role could not be read (ERROR: (gcloud.iam.roles.describe) "
                  "INVALID_ARGUMENT: the request was malformed), so the binding grants nothing")
        cl.iam_report = iam_report("iam/platform-gsa/missing/calendar-mode-advice-role", details=[detail])
        code, c = check(cl)
        self.assertEqual(code, pc.EXIT_MISMATCH)
        self.assertTrue(any("INVALID_ARGUMENT: the request was malformed" in f for f in c.findings), c.findings)

    def test_the_error_line_rule_is_held_line_by_line(self):
        # Which line is read, pinned case by case: the first ERROR: line wins over an earlier WARNING: line in both
        # directions, leading spaces before ERROR: are allowed, and a second ERROR: line is not read. (With no
        # ERROR: line the first line is read; gcloud always writes one, so that fallback is only recorded below.)
        prefix = ("The platform agent GSA is bound to projects/kube-agents-evals-7/roles/kubeAgentsCalendarModeAdvice on "
                  "kube-agents-evals-7, but the role could not be read (")
        suffix = "), so the binding grants nothing"
        for err, unread in (
            ("WARNING: NOT_FOUND: a cached value was missing\nERROR: (gcloud.iam.roles.describe) INVALID_ARGUMENT: bad", True),
            ("WARNING: impersonation\n  ERROR: (gcloud.iam.roles.describe) NOT_FOUND: The role named x was not found.", False),
            ("ERROR: (gcloud.iam.roles.describe) INVALID_ARGUMENT: bad\nERROR: NOT_FOUND: a second error", True),
            ("INVALID_ARGUMENT: bad\nNOT_FOUND: later", True),
        ):
            with self.subTest(err=err):
                self.assertEqual(pc.unreadable_role(prefix + err + suffix), unread)

    def test_the_word_boundary_and_the_detail_shape_are_pinned(self):
        prefix = ("The platform agent GSA is bound to projects/kube-agents-evals-7/roles/kubeAgentsCalendarModeAdvice on "
                  "kube-agents-evals-7, but the role could not be read (")
        # NOT_FOUND: inside another word is not the status.
        self.assertTrue(pc.unreadable_role(prefix + "ERROR: (gcloud.iam.roles.describe) XNOT_FOUND: y)"))
        # The verifier's shape exactly: the "(" that opens the quoted error, and role and project as single tokens.
        self.assertFalse(pc.unreadable_role(prefix[:-1] + "ERROR: INVALID_ARGUMENT: bad"))
        self.assertFalse(pc.unreadable_role(
            "The platform agent GSA is bound to a role with spaces on p, but the role could not be read (ERROR: x)"))
        self.assertFalse(pc.unreadable_role(
            "The platform agent GSA is bound to projects/p/roles/r on my project, but the role could not be read (ERROR: x)"))

    def test_shapes_known_to_read_as_absent(self):
        # Recorded, not endorsed: these read as the role absent today. gcloud prints one status per ERROR: line and
        # always writes an ERROR: line when it fails, and the verifier only reaches this detail for an error that is
        # neither refused nor transient, so none of these is a shape it has produced; a change that makes them fail
        # closed should update this test.
        prefix = ("The platform agent GSA is bound to projects/kube-agents-evals-7/roles/kubeAgentsCalendarModeAdvice on "
                  "kube-agents-evals-7, but the role could not be read (")
        suffix = "), so the binding grants nothing"
        for err in (
            "ERROR: (gcloud.iam.roles.describe) FAILED_PRECONDITION: x; NOT_FOUND: y",
            "WARNING: NOT_FOUND: a cached value was missing\nno status here",
            "NOT_FOUND: The role named x was not found.\nmore detail",
        ):
            with self.subTest(err=err):
                self.assertFalse(pc.unreadable_role(prefix + err + suffix))

    def test_the_public_guard_keeps_its_slash(self):
        # An account whose slug only starts with "public" is still an account: its missing grant is ignorable.
        self.assertTrue(pc.IAM_IGNORED_FINDING.match("iam/public-reader/missing"))
        self.assertTrue(pc.IAM_IGNORED_FINDING.match("iam/publicity-gsa/absent"))
        self.assertFalse(pc.IAM_IGNORED_FINDING.match("iam/public/missing"))

    def test_every_account_slug_the_verifier_emits_is_ignorable_and_no_other_shape_is(self):
        source = (pathlib.Path(__file__).resolve().parents[2] / "scripts" / "verify_ci_pool_project.py").read_text()
        slugs = set(re.findall(r'"iam/([a-z0-9-]+)/(?:missing|absent|workload-identity)', source))
        slugs |= set(re.search(r"^RUNNER_SLUGS = \{([^}]*)\}", source, re.MULTILINE).group(1).split('"')[1::2])
        self.assertLessEqual({"platform-gsa", "litellm-gsa", "fleet-reader", "prow-runner", "nightly-runner"}, slugs)
        for slug in sorted(slugs):
            for suffix in ("missing", "missing/roles/x", "absent", "workload-identity"):
                with self.subTest(slug=slug, suffix=suffix):
                    self.assertTrue(pc.IAM_IGNORED_FINDING.match(f"iam/{slug}/{suffix}"))
        for finding in ("iam/public/missing", "iam/Platform-GSA/missing", "iam/a b/missing", "iam//missing",
                        "iam/a/b/missing", "iam/platform-gsa/extra/roles/x", "iam/platform-gsa/absent/x",
                        "iam/platform-gsa/workload-identity/x", "iam/platform-gsa/missingx"):
            with self.subTest(finding=finding):
                self.assertIsNone(pc.IAM_IGNORED_FINDING.match(finding))

    def test_the_verifiers_unreadable_role_detail_matches(self):
        # Rebuild the detail from the verifier's own two f-string literals and run the pattern on it, so a change
        # to either line (the "(" that opens the quoted error included) fails here.
        source = (pathlib.Path(__file__).resolve().parents[2] / "scripts" / "verify_ci_pool_project.py").read_text()
        m = re.search(r'f"(The platform agent GSA is bound to \{calendar_mode_role\}[^"\n]*)"\s*\n\s*f"([^"\n]*)"', source)
        self.assertIsNotNone(m, "the verifier's unreadable-role detail moved")
        template = m.group(1) + m.group(2)
        detail = (template.replace("{calendar_mode_role}", "projects/p/roles/kubeAgentsCalendarModeAdvice")
                  .replace("{project_id}", "p").replace("{err.strip()}", "ERROR: INVALID_ARGUMENT: bad"))
        self.assertNotIn("{", detail, template)
        self.assertTrue(pc.IAM_UNREADABLE_ROLE_DETAIL.match(detail), detail)
        self.assertTrue(pc.unreadable_role(detail), detail)

    def test_a_public_grant_is_never_ignored(self):
        for finding in ("iam/public/missing", "iam/public/absent", "iam/public/workload-identity", "iam/public/missing/x"):
            with self.subTest(finding=finding):
                self.assertIsNone(pc.IAM_IGNORED_FINDING.match(finding))
        self.assertTrue(pc.IAM_IGNORED_FINDING.match("iam/eval-runner/missing/network-planter-role"))

    def test_ignored_iam_findings_are_written_to_the_report(self):
        cl = Cluster()
        cl.iam_exit = 1
        cl.iam_report = iam_report("iam/platform-gsa/workload-identity", "iam/eval-runner/missing/network-planter-role")
        report = os.path.join(tempfile.mkdtemp(), "r.json")
        keep_process_state(self)
        with contextlib.redirect_stdout(io.StringIO()):
            code = pc.main(["--project", "p", "--verifier", "v.py", "--report", report], cl)
        out = json.load(open(report))
        self.assertEqual(code, pc.EXIT_CLEAN)
        self.assertEqual(out["ignored_iam"], ["iam/platform-gsa/workload-identity", "iam/eval-runner/missing/network-planter-role"])

    def test_an_unread_iam_read_beside_ignored_findings_is_noted(self):
        cl = Cluster()
        cl.iam_exit = 1
        cl.iam_report = iam_report("iam/platform-gsa/workload-identity", unread=["the project policy read timed out"])
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))
        self.assertTrue(any("left unread" in note for note in c.notes), c.notes)

    def test_the_verifiers_unfinished_read_details_match(self):
        # The fail-closed rule reads the verifier's own wording; this holds the two in step.
        source = (pathlib.Path(__file__).resolve().parents[2] / "scripts" / "verify_ci_pool_project.py").read_text()
        for phrase in ('f"Failed reading the IAM policy for', 'f"Failed parsing the IAM policy for', 'f"Failed parsing policy for',
                       'f"Failed parsing {calendar_mode_role} on'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, source)
                self.assertTrue(pc.IAM_UNFINISHED_DETAIL.match(phrase[2:]))

    def test_a_timeout_during_the_verifier_import_stops_the_run(self):
        # The deadline or SIGTERM raises TimedOut wherever it lands; the import must not swallow it.
        original = pc.importlib.util.spec_from_file_location

        def interrupted(*args, **kwargs):
            raise pc.TimedOut("signal 15")

        pc.importlib.util.spec_from_file_location = interrupted
        try:
            with self.assertRaises(pc.TimedOut):
                pc.lease_silent_findings("v.py")
        finally:
            pc.importlib.util.spec_from_file_location = original

    def test_the_verifiers_lease_silent_set_loads(self):
        verifier = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "verify_ci_pool_project.py"
        self.assertIn("iam/compute-sweeper/missing", pc.lease_silent_findings(str(verifier)))
        self.assertEqual(pc.lease_silent_findings("/nonexistent/verifier.py"), frozenset())

    def test_an_iam_check_it_cannot_finish_is_only_a_note(self):
        cl = Cluster()
        cl.iam_exit = 2
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))
        self.assertTrue(c.notes)


class AnswerPathTest(_MismatchBase):
    def test_a_configmap_other_than_the_manifests_is_a_mismatch(self):
        cl = Cluster()
        cl.live[("ConfigMap", "litellm-config")] = {"data": {"config.yaml": "routed elsewhere"}}
        self.assert_mismatch(cl, "configmap/litellm-config")

    def test_a_service_selector_other_than_the_manifests_is_a_mismatch(self):
        cl = Cluster()
        cl.live[("Service", "inference-gateway")] = service("inference-gateway", {"app": "impostor"})
        self.assert_mismatch(cl, "service/inference-gateway")

    def test_a_pod_a_webhook_changed_is_a_mismatch(self):
        cl = Cluster()
        cl.pods[0]["spec"]["containers"][0]["env"] = [{"name": "A", "value": "2"}]
        self.assert_mismatch(cl, "pod/litellm-1")

    def test_a_pinned_image_running_another_digest_is_a_mismatch(self):
        cl = Cluster()
        cl.pods[0]["status"]["containerStatuses"][0]["imageID"] = "repo@sha256:" + "c" * 64
        self.assert_mismatch(cl, "litellm-1")

    def test_the_proxy_running_a_digest_other_than_the_registrys_is_a_mismatch(self):
        cl = Cluster()
        cl.registry_digest = "sha256:" + "d" * 64
        self.assert_mismatch(cl, "proxy-1")

    def test_an_endpoint_outside_the_answer_path_is_a_mismatch(self):
        cl = Cluster()
        cl.slices["inference-gateway"][0]["endpoints"].append({"targetRef": {"kind": "Pod", "name": "evil"}})
        self.assert_mismatch(cl, "evil")

    def test_a_pod_the_rollout_is_removing_is_not_judged(self):
        cl = Cluster()
        old = pod("litellm-old", "litellm", "old:image", [], "sha256:" + "e" * 64, terminating=True)
        cl.pods.append(old)
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))


def check_with(cluster, *flags):
    args = pc.parse(["--project", "p", "--verifier", "v.py", *flags])
    c = pc.Check(args, cluster)
    return c.run_all(), c


def leftover_daemonset(cluster):
    cluster.daemonsets.append({"metadata": {"name": "sniffer", "namespace": "default", "labels": {}}})
    return cluster


class EnforceTest(unittest.TestCase):
    """--checks and --enforce (I-871): the re-record enforces eight checks and reports IAM."""

    def test_a_finding_in_a_check_that_is_not_enforced_is_advisory(self):
        code, c = check_with(leftover_daemonset(Cluster()), "--enforce", "check_answer_path")
        self.assertEqual((code, c.findings, c.unread), (pc.EXIT_CLEAN, [], []))
        self.assertTrue(any(a.startswith("check_daemonsets: ") and "default/sniffer" in a for a in c.advisory), c.advisory)

    def test_an_answer_path_finding_still_fails(self):
        cl = Cluster()
        cl.pods[0]["status"]["containerStatuses"][0]["imageID"] = "x@sha256:" + "f" * 64
        code, c = check_with(cl, "--enforce", "check_answer_path")
        self.assertEqual(code, pc.EXIT_MISMATCH)
        self.assertTrue(c.findings)

    def test_an_answer_path_read_that_fails_still_fails(self):
        cl = Cluster()
        cl.helm_exit = 1
        code, c = check_with(cl, "--enforce", "check_answer_path")
        self.assertEqual(code, pc.EXIT_UNREAD)
        self.assertTrue(any(u.startswith("check_answer_path") for u in c.unread), c.unread)

    def test_a_failed_read_in_a_check_that_is_not_enforced_is_advisory(self):
        cl = Cluster()
        cl.helm_exit = 1
        code, c = check_with(cl, "--enforce", "check_daemonsets")
        self.assertEqual((code, c.unread), (pc.EXIT_CLEAN, []))
        self.assertTrue(any(a.startswith("check_answer_path (unread): ") for a in c.advisory), c.advisory)

    def test_checks_runs_only_the_named_checks(self):
        code, c = check_with(leftover_daemonset(Cluster()), "--checks", "check_answer_path")
        self.assertEqual((code, c.findings, c.advisory), (pc.EXIT_CLEAN, [], []))

    def test_enforce_none_never_fails(self):
        cl = leftover_daemonset(Cluster())
        cl.helm_exit = 1
        code, c = check_with(cl, "--enforce", "none")
        self.assertEqual((code, c.findings, c.unread), (pc.EXIT_CLEAN, [], []))
        self.assertEqual(len(c.advisory), 2)

    def test_checks_that_leave_out_the_answer_path_never_read_it(self):
        cl = Cluster()
        cl.helm_exit = 1  # the answer path's read would fail
        code, c = check_with(cl, "--checks", ",".join(n for n in pc.CHECK_NAMES if n != "check_answer_path"), "--enforce", "none")
        self.assertEqual((code, c.unread), (pc.EXIT_CLEAN, []))
        self.assertFalse([a for a in c.advisory if "check_answer_path" in a])

    def test_a_timeout_that_leaves_an_enforced_check_unrun_still_fails(self):
        cl = Cluster()
        c = pc.Check(pc.parse(["--project", "p", "--enforce", "check_answer_path"]), cl)

        def slow():
            raise pc.TimedOut("deadline")

        c.check_daemonsets = slow
        self.assertEqual(c.run_all(), pc.EXIT_UNREAD)
        self.assertTrue(any("check_answer_path" in u for u in c.unread), c.unread)

    def test_a_timeout_counts_as_unread_even_when_nothing_is_enforced(self):
        # The pre-claim run (--enforce none): a check that could not run must
        # stop the tick, so the project goes back without a claim.
        c = pc.Check(pc.parse(["--project", "p", "--checks", "check_daemonsets,check_iam", "--enforce", "none"]), Cluster())

        def check_daemonsets():
            raise pc.TimedOut("deadline")

        c.check_daemonsets = check_daemonsets
        self.assertEqual(c.run_all(), pc.EXIT_UNREAD)
        self.assertTrue(any(u.startswith("timed out (deadline) in check_daemonsets") for u in c.unread), c.unread)

    def test_a_timed_out_check_that_is_not_enforced_keeps_its_findings_advisory(self):
        c = pc.Check(pc.parse(["--project", "p", "--checks", "check_daemonsets,check_iam", "--enforce", "none"]), Cluster())

        def check_daemonsets():
            c.findings.append("daemonset default/sniffer: leftover")
            c.unread.append("pods: half read")
            raise pc.TimedOut("deadline")

        c.check_daemonsets = check_daemonsets
        self.assertEqual(c.run_all(), pc.EXIT_UNREAD)
        self.assertEqual(c.findings, [])
        self.assertIn("check_daemonsets: daemonset default/sniffer: leftover", c.advisory)
        self.assertIn("check_daemonsets (unread): pods: half read", c.advisory)
        self.assertEqual(len(c.unread), 1, c.unread)

    def test_a_timed_out_enforced_check_keeps_its_findings(self):
        c = pc.Check(pc.parse(["--project", "p", "--checks", "check_answer_path"]), Cluster())

        def check_answer_path():
            c.findings.append("answer path: moved")
            raise pc.TimedOut("deadline")

        c.check_answer_path = check_answer_path
        self.assertEqual(c.run_all(), pc.EXIT_MISMATCH)
        self.assertEqual((c.findings, c.advisory), (["answer path: moved"], []))

    def test_a_sigterm_right_after_a_check_returns_still_sorts_its_findings(self):
        # The SIGTERM lands after check_daemonsets returned, before its results
        # were sorted: main's between-checks path must still make them advisory.
        c = pc.Check(pc.parse(["--project", "p", "--checks", "check_daemonsets", "--enforce", "none"]), Cluster())
        c.findings.append("daemonset default/sniffer: leftover")
        c._sorting = ("check_daemonsets", frozenset(), 0, 0)
        c.finish_interrupted()
        self.assertEqual(c.findings, [])
        self.assertIn("check_daemonsets: daemonset default/sniffer: leftover", c.advisory)
        c.finish_interrupted()  # nothing left to sort
        self.assertEqual(c.advisory.count("check_daemonsets: daemonset default/sniffer: leftover"), 1)

    def test_checks_takes_no_none(self):
        # `--checks none` would run nothing and pass; only --enforce takes it.
        with self.assertRaises(SystemExit):
            pc.parse(["--project", "p", "--checks", "none"])
        self.assertEqual(pc.enforced_checks(pc.parse(["--project", "p", "--enforce", "none"])), frozenset())

    def test_an_unknown_check_name_is_refused(self):
        with self.assertRaises(SystemExit):
            pc.parse(["--project", "p", "--checks", "check_answer_paths"])
        with self.assertRaises(SystemExit):
            pc.parse(["--project", "p", "--enforce", ""])

    def test_without_the_flags_every_check_counts_and_the_report_is_as_before(self):
        code, c = check_with(leftover_daemonset(Cluster()))
        self.assertEqual(code, pc.EXIT_MISMATCH)
        self.assertEqual(c.advisory, [])
        report = os.path.join(tempfile.mkdtemp(), "r.json")
        self.assertEqual(pc.main(["--project", "p", "--report", report], leftover_daemonset(Cluster())), pc.EXIT_MISMATCH)
        with open(report, encoding="utf-8") as fh:
            self.assertNotIn("advisory", json.load(fh))

    def test_advisory_lines_are_printed_and_reported(self):
        report = os.path.join(tempfile.mkdtemp(), "r.json")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pc.main(["--project", "p", "--report", report, "--enforce", "check_answer_path"], leftover_daemonset(Cluster()))
        self.assertEqual(code, pc.EXIT_CLEAN)
        self.assertIn("ADVISORY check_daemonsets: ", out.getvalue())
        with open(report, encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["advisory"])


class RealShapesTest(unittest.TestCase):
    def test_an_empty_env_value_the_api_server_drops_is_no_mismatch(self):
        # The manifest keeps value: "" (REPLAY_JOB_PR on a nightly); the API
        # server leaves it out of the live Deployment and its pods.
        cl = Cluster()
        decl = cl.declared[("Deployment", "inference-replay-shadow")]["spec"]["template"]["spec"]["containers"][0]
        decl["env"] = [{"name": "A", "value": "1"}, {"name": "REPLAY_JOB_PR", "value": ""}]
        live = cl.live[("Deployment", "inference-replay-shadow")]["spec"]["template"]["spec"]["containers"][0]
        live["env"] = [{"name": "A", "value": "1"}, {"name": "REPLAY_JOB_PR"}]
        cl.pods[1]["spec"]["containers"][0]["env"] = [{"name": "A", "value": "1"}, {"name": "REPLAY_JOB_PR"}]
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_back_to_back_json_documents_are_all_read(self):
        docs = pc.json_documents('{"a": 1}\n{\n "b": [2]\n}\n')
        self.assertEqual(docs, [{"a": 1}, {"b": [2]}])

    def test_a_terminating_endpoint_is_not_judged(self):
        cl = Cluster()
        cl.slices["inference-gateway"][0]["endpoints"].append(
            {"targetRef": {"kind": "Pod", "name": "proxy-draining"}, "conditions": {"terminating": True}})
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))


class MoreLeftoverTest(_MismatchBase):
    def test_an_unlabelled_cronjob_in_the_namespace_is_a_mismatch(self):
        cl = Cluster()
        cl.namespaced["cronjobs"].append(labelled("rewrite-config"))
        self.assert_mismatch(cl, "cronjobs/rewrite-config")

    def test_gkes_addon_label_outside_gkes_namespaces_does_not_vouch_for_a_daemonset(self):
        cl = Cluster()
        cl.daemonsets.append({"metadata": {"name": "copied", "namespace": "default", "labels": {pc.GKE_ADDON_LABEL: "Reconcile"}}})
        self.assert_mismatch(cl, "default/copied")


class HostPodTest(_MismatchBase):
    def test_a_host_network_deployment_pod_elsewhere_is_a_mismatch(self):
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "sniff-abc", "namespace": "default",
                                         "ownerReferences": [{"kind": "ReplicaSet", "name": "sniff"}]},
                            "spec": {"hostNetwork": True}})
        self.assert_mismatch(cl, "default/sniff-abc runs with the host's network")

    def test_a_privileged_or_net_admin_pod_elsewhere_is_a_mismatch(self):
        for sc, how in (({"privileged": True}, "privileged"), ({"capabilities": {"add": ["net_admin"]}}, "NET_ADMIN")):
            with self.subTest(how=how):
                cl = Cluster()
                cl.all_pods.append({"metadata": {"name": "job-1", "namespace": "tools"},
                                    "spec": {"containers": [{"securityContext": sc}]}})
                self.assert_mismatch(cl, how)

    def test_gkes_host_network_pods_and_the_charts_own_are_not_mismatches(self):
        code, c = check(Cluster())
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))


class HostReachTest(_MismatchBase):
    def test_host_ipc_and_privileged_ephemeral_containers_are_mismatches(self):
        for spec, how in (({"hostIPC": True}, "IPC"),
                          ({"ephemeralContainers": [{"securityContext": {"privileged": True}}]}, "privileged")):
            with self.subTest(how=how):
                cl = Cluster()
                cl.all_pods.append({"metadata": {"name": "dbg", "namespace": "tools"}, "spec": spec})
                self.assert_mismatch(cl, how)

    def test_the_charts_own_host_network_pod_outside_the_namespace_passes(self):
        # Pins the chart exception: without it this pod is a finding.
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "chart-hostnet", "namespace": "kube-agents-extra", "labels": CHART},
                            "spec": {"hostNetwork": True}})
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_a_net_admin_pod_inside_the_agent_namespace_is_left_to_its_own_check(self):
        # Pins the agent-namespace skip: an owned, unlabelled NET_ADMIN pod
        # there is check_namespace's business, not a host-reaching finding.
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "op-made", "namespace": NS,
                                         "ownerReferences": [{"kind": "Job", "name": "j"}]},
                            "spec": {"containers": [{"securityContext": {"capabilities": {"add": ["NET_ADMIN"]}}}]}})
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))


def gke_deployment_pod(cl, name, image, deploy_labels=None, rs_refs=None):
    """A host-network pod in kube-system, owned through a ReplicaSet by a Deployment."""
    cl.other_replicasets.append({"metadata": {"name": name + "-rs", "namespace": "kube-system", "labels": {},
                                              "ownerReferences": rs_refs if rs_refs is not None
                                              else [{"kind": "Deployment", "name": name}]}})
    cl.other_deployments.append({"metadata": {"name": name, "namespace": "kube-system",
                                              "labels": {pc.GKE_ADDON_LABEL: "Reconcile"} if deploy_labels is None
                                              else deploy_labels}})
    cl.all_pods.append({"metadata": {"name": name + "-x", "namespace": "kube-system",
                                     "ownerReferences": [{"kind": "ReplicaSet", "name": name + "-rs"}]},
                        "spec": {"hostNetwork": True, "containers": [{"image": image}]}})


class GkeOwnerChainTest(_MismatchBase):
    GKE_IMAGE = "us-central1-artifactregistry.gcr.io/gke-release/kube-dns:v1"

    def test_a_pod_whose_deployment_carries_gkes_label_two_hops_up_passes(self):
        cl = Cluster()
        gke_deployment_pod(cl, "kube-dns", self.GKE_IMAGE)
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_a_container_added_to_gkes_controller_is_not_gkes(self):
        cl = Cluster()
        gke_deployment_pod(cl, "kube-dns", "evil/sniffer")
        self.assert_mismatch(cl, "kube-system/kube-dns-x")

    def test_an_owner_chain_that_loops_is_not_gkes(self):
        cl = Cluster()
        gke_deployment_pod(cl, "loop", self.GKE_IMAGE, deploy_labels={},
                           rs_refs=[{"kind": "ReplicaSet", "name": "loop-rs"}])
        self.assert_mismatch(cl, "kube-system/loop-x")

    def test_a_pod_owned_by_a_node_and_a_controller_is_not_a_static_pod(self):
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "mixed-owner", "namespace": "kube-system",
                                         "annotations": {pc.MIRROR_POD_ANNOTATION: "a"},
                                         "ownerReferences": [{"kind": "Node", "name": "n"},
                                                             {"kind": "ReplicaSet", "name": "nope"}]},
                            "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/x:1"}]}})
        self.assert_mismatch(cl, "kube-system/mixed-owner")

    def balloon(self, **spec):
        base = {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/pause:3.6", "command": ["/pause"]}]}
        base.update(spec)
        return {"metadata": {"name": "balloon-like", "namespace": spec.pop("_ns", "kube-system")}, "spec": base}

    def test_a_pause_pod_with_a_volume_mounted_over_its_binary_is_not_gkes(self):
        # A ConfigMap mounted over /pause (subPath, mode 0755) runs any binary.
        cl = Cluster()
        pod = self.balloon(volumes=[{"name": "bin", "configMap": {"name": "x", "defaultMode": 493}}])
        pod["spec"]["containers"][0]["volumeMounts"] = [{"name": "bin", "mountPath": "/pause", "subPath": "pause"}]
        cl.all_pods.append(pod)
        self.assert_mismatch(cl, "kube-system/balloon-like")

    def test_a_pause_pod_with_any_host_setting_beyond_the_network_is_not_gkes(self):
        for name, spec, container in (
                ("privileged", {}, {"securityContext": {"privileged": True}}),
                ("capability", {}, {"securityContext": {"capabilities": {"add": ["NET_ADMIN"]}}}),
                ("hostPID", {"hostPID": True}, {}),
                ("hostIPC", {"hostIPC": True}, {}),
                ("hostPath", {"volumes": [{"name": "h", "hostPath": {"path": "/"}}]}, {}),
                ("init container", {"initContainers": [{"image": "gke.gcr.io/pause:3.6"}]}, {})):
            with self.subTest(name=name):
                cl = Cluster()
                pod = self.balloon(**spec)
                pod["spec"]["containers"][0].update(container)
                cl.all_pods.append(pod)
                self.assert_mismatch(cl, "kube-system/balloon-like")

    def test_a_balloon_shaped_pod_outside_kube_system_is_not_gkes(self):
        cl = Cluster()
        pod = self.balloon()
        pod["metadata"]["namespace"] = "gke-managed-system"
        cl.all_pods.append(pod)
        self.assert_mismatch(cl, "gke-managed-system/balloon-like")

    def test_a_balloon_shaped_pod_with_args_is_not_gkes(self):
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "pause-args", "namespace": "kube-system"},
                            "spec": {"hostNetwork": True,
                                     "containers": [{"image": "gke.gcr.io/pause:3.6", "args": ["--x"]}]}})
        self.assert_mismatch(cl, "kube-system/pause-args")


class GkeNamespaceRuleTest(_MismatchBase):
    def test_a_labelled_namespace_not_named_gke_is_judged_by_the_chart_rule(self):
        # Whatever order the pods come in: kube-system's first, then tools'.
        cl = Cluster()
        cl.namespaces.append({"metadata": {"name": "zz-tools", "labels": {pc.GKE_ADDON_LABEL: "Reconcile"}}})
        cl.all_pods.append({"metadata": {"name": "p", "namespace": "zz-tools"},
                            "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/pause:3.6"}]}})
        self.assert_mismatch(cl, "zz-tools/p runs with")

    def test_a_daemonset_in_an_unlabelled_gke_named_namespace_is_not_gkes(self):
        cl = Cluster()
        cl.daemonsets.append({"metadata": {"name": "ds", "namespace": "gke-zzz", "labels": {pc.GKE_ADDON_LABEL: "Reconcile"}}})
        self.assert_mismatch(cl, "gke-zzz/ds")


class GkeNamespaceTest(_MismatchBase):
    def test_a_host_network_deployment_in_kube_system_is_a_mismatch(self):
        # Its ReplicaSet exists and is owned, but nothing in the chain carries
        # GKE's add-on label.
        cl = Cluster()
        cl.other_replicasets.append({"metadata": {"name": "sniff", "namespace": "kube-system", "labels": {},
                                                  "ownerReferences": [{"kind": "Deployment", "name": "sniff"}]}})
        cl.all_pods.append({"metadata": {"name": "sniff-abc", "namespace": "kube-system",
                                         "ownerReferences": [{"kind": "ReplicaSet", "name": "sniff"}]},
                            "spec": {"hostNetwork": True, "containers": [{"image": "busybox"}]}})
        self.assert_mismatch(cl, "kube-system/sniff-abc in a GKE namespace")

    def test_a_bare_privileged_pod_in_a_gke_named_namespace_is_a_mismatch(self):
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "p", "namespace": "gke-zzz"},
                            "spec": {"containers": [{"image": "busybox", "securityContext": {"privileged": True}}]}})
        self.assert_mismatch(cl, "gke-zzz/p")

    def test_a_bare_pod_with_any_image_outside_gkes_registry_is_a_mismatch(self):
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "mixed", "namespace": "kube-system"},
                            "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/pause:3.6"},
                                                                         {"image": "evil/sniffer"}]}})
        self.assert_mismatch(cl, "kube-system/mixed")

    def test_a_static_pod_running_gkes_images_passes_and_one_running_others_does_not(self):
        node = [{"kind": "Node", "name": "gke-node-1"}]
        cl = Cluster()
        mirror = {pc.MIRROR_POD_ANNOTATION: "abc"}
        cl.all_pods.append({"metadata": {"name": "kube-proxy-gke-node-1", "namespace": "kube-system", "ownerReferences": node,
                                         "annotations": mirror},
                            "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/kube-proxy-amd64:v1.33"}]}})
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))
        cl.all_pods.append({"metadata": {"name": "static-sniffer", "namespace": "kube-system", "ownerReferences": node,
                                         "annotations": mirror},
                            "spec": {"hostNetwork": True, "containers": [{"image": "evil/sniffer"}]}})
        self.assert_mismatch(cl, "kube-system/static-sniffer")

    def test_a_bare_pod_running_another_gke_image_or_command_is_a_mismatch(self):
        # Only the balloon pod's shape passes: gke.gcr.io/pause running /pause.
        for name, container in (("proxy-image", {"image": "gke.gcr.io/kube-proxy-amd64:v1.33"}),
                                ("pause-with-shell", {"image": "gke.gcr.io/pause:3.6", "command": ["/bin/sh", "-c", "x"]})):
            with self.subTest(name=name):
                cl = Cluster()
                cl.all_pods.append({"metadata": {"name": name, "namespace": "kube-system"},
                                    "spec": {"hostNetwork": True, "containers": [container]}})
                self.assert_mismatch(cl, f"kube-system/{name}")

    def test_a_node_owned_pod_without_the_mirror_annotation_is_a_mismatch(self):
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "fake-static", "namespace": "kube-system",
                                         "ownerReferences": [{"kind": "Node", "name": "n"}]},
                            "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/kube-proxy-amd64:v1"}]}})
        self.assert_mismatch(cl, "kube-system/fake-static")

    def test_an_ephemeral_container_on_an_addon_pod_is_a_mismatch(self):
        cl = Cluster()
        pod = copy.deepcopy(cl.all_pods[0])  # anetd, owned by GKE's add-on DaemonSet
        pod["metadata"]["name"] = "anetd-debugged"
        pod["spec"]["ephemeralContainers"] = [{"image": "busybox"}]
        cl.all_pods.append(pod)
        self.assert_mismatch(cl, "kube-system/anetd-debugged")

    def test_a_gke_named_namespace_without_gkes_label_is_not_gkes(self):
        # A balloon-shaped pod passes in kube-system but not in a look-alike namespace.
        cl = Cluster()
        cl.all_pods.append({"metadata": {"name": "lookalike", "namespace": "gke-zzz"},
                            "spec": {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/pause:3.6"}]}})
        self.assert_mismatch(cl, "gke-zzz/lookalike")

    def test_gkes_daemonset_pods_and_balloon_pod_pass(self):
        code, c = check(Cluster())
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))


class HostPathTest(_MismatchBase):
    def test_any_host_path_volume_outside_gkes_namespaces_is_a_mismatch(self):
        for path in ("/", "/var/log", "/tmp/x"):
            with self.subTest(path=path):
                cl = Cluster()
                cl.all_pods.append({"metadata": {"name": "mount", "namespace": "default"},
                                    "spec": {"volumes": [{"name": "h", "hostPath": {"path": path}}]}})
                self.assert_mismatch(cl, f"hostPath volume ({path})")


class OwnerVouchesTest(_MismatchBase):
    """An ownerReference vouches for an object only through an owner that
    exists, has the named uid, is a known kind, and itself passes (#10391)."""

    def _leftover(self, cl, owner):
        cl.namespaced["deployments"].append(labelled("leftover", owner=owner))

    def test_an_owner_that_does_not_exist_vouches_for_nothing(self):
        cl = Cluster()
        self._leftover(cl, {"kind": "Deployment", "name": "gone", "uid": "u-gone"})
        self.assert_mismatch(cl, "kubeagents-system/deployments/leftover")

    def test_an_owner_whose_uid_differs_vouches_for_nothing(self):
        cl = Cluster()
        cl.namespaced["deployments"][0]["metadata"]["uid"] = "u-real"
        self._leftover(cl, {"kind": "Deployment", "name": pc.ANSWER_DEPLOYMENTS[0], "uid": "u-other"})
        self.assert_mismatch(cl, "kubeagents-system/deployments/leftover")

    def test_an_owner_of_a_kind_the_check_does_not_know_vouches_for_nothing(self):
        # The agent Namespace's real uid and the chart's label: it would vouch if its kind counted.
        for kind in ("Namespace", "Node", "SomethingElse"):
            with self.subTest(kind=kind):
                cl = Cluster()
                self._leftover(cl, {"kind": kind, "name": NS, "uid": "u-" + NS})
                self.assert_mismatch(cl, "kubeagents-system/deployments/leftover")

    def test_an_owner_that_is_itself_a_leftover_vouches_for_nothing(self):
        cl = Cluster()
        cl.namespaced["services"].append(labelled("stray"))
        cl.namespaced["endpointslices"].append(labelled("stray-x", owner={"kind": "Service", "name": "stray"}))
        code, c = check(cl)
        self.assertEqual(code, pc.EXIT_MISMATCH)
        self.assertTrue(any("endpointslices/stray-x" in f for f in c.findings), c.findings)

    def test_the_platform_agent_vouches_for_what_the_operator_made(self):
        cl = Cluster()
        cl.custom["platformagents." + pc.CR_GROUP] = [labelled("platform-agent", CHART)]
        cl.custom["platformagents." + pc.CR_GROUP][0]["metadata"]["uid"] = "u-pa"
        cl.namespaced["statefulsets"].append(labelled("platform-agent-shell",
                                                      owner={"kind": "PlatformAgent", "name": "platform-agent", "uid": "u-pa"}))
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_an_owner_chain_that_loops_ends(self):
        cl = Cluster()
        cl.namespaced["replicasets"] = [labelled("a", owner={"kind": "ReplicaSet", "name": "b"}),
                                        labelled("b", owner={"kind": "ReplicaSet", "name": "a"})]
        self.assert_mismatch(cl, "kubeagents-system/replicasets/a")

    def test_each_list_is_read_once_but_the_answer_paths_two(self):
        # The NetworkPolicy's owner lookup reads deployments before check_namespace reaches them, and that read is
        # the one check_namespace uses. Only the answer path's pods and ReplicaSets are read a second time.
        cl = Cluster()
        cl.namespaced["networkpolicies"].append(labelled("litellm-egress", owner={"kind": "Deployment", "name": "litellm"}))
        cl.other_deployments.append(controller("Deployment", "web", "tools", {"containers": [{}]}))
        reads = []
        original = cl.kubectl

        def counting(cmd, stdin):
            argv = [a for a in cmd[1:] if not a.startswith("--request-timeout")]
            resource = argv[argv.index("get") + 1] if "get" in argv else ""
            if resource.endswith("s") and "-l" not in argv:  # lists, not one object or a label query
                reads.append((resource, argv[argv.index("-n") + 1] if "-n" in argv else "-A" if "-A" in argv else ""))
            return original(cmd, stdin)
        cl.kubectl = counting
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))
        repeated = sorted({r for r in reads if reads.count(r) > 1})
        # The answer path reads its pods and ReplicaSets again on purpose (test_a_pod_replaced_mid_run_...).
        self.assertEqual(repeated, [("pods", NS), ("replicasets", NS)], reads)
        self.assertEqual(reads.count(("pods", NS)), 2, reads)
        self.assertEqual(reads.count(("replicasets", NS)), 2, reads)

    def test_every_owner_named_must_vouch(self):
        # One good owner beside one that doesn't exist: the object isn't vouched for.
        cl = Cluster()
        cl.namespaced["deployments"].append(labelled("leftover"))
        cl.namespaced["deployments"][-1]["metadata"]["ownerReferences"] = [
            {"kind": "Deployment", "name": pc.ANSWER_DEPLOYMENTS[0]},
            {"kind": "Deployment", "name": "gone", "uid": "u-gone"}]
        self.assert_mismatch(cl, "kubeagents-system/deployments/leftover")
        cl = Cluster()
        cl.namespaced["deployments"].append(labelled("kept"))
        cl.namespaced["deployments"][-1]["metadata"]["ownerReferences"] = [
            {"kind": "Deployment", "name": d} for d in pc.ANSWER_DEPLOYMENTS]
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_every_owner_must_vouch_whatever_its_place(self):
        # The bad owner last, then first: reading only the first or only the last owner fails one of them.
        for refs in ([{"kind": "Deployment", "name": pc.ANSWER_DEPLOYMENTS[0]},
                      {"kind": "Deployment", "name": "gone", "uid": "u-gone"}],
                     [{"kind": "Deployment", "name": "gone", "uid": "u-gone"},
                      {"kind": "Deployment", "name": pc.ANSWER_DEPLOYMENTS[0]}]):
            with self.subTest(first=refs[0]["name"]):
                cl = Cluster()
                cl.namespaced["deployments"].append(labelled("leftover"))
                cl.namespaced["deployments"][-1]["metadata"]["ownerReferences"] = refs
                self.assert_mismatch(cl, "kubeagents-system/deployments/leftover")

    def test_an_owner_vouched_for_through_its_own_chain_does_not_end_the_check(self):
        # The first owner passes only through its own owner (a chart PlatformAgent); the second must still be read.
        for second, clean in (({"kind": "Deployment", "name": "gone", "uid": "u-gone"}, False),
                              ({"kind": "Deployment", "name": pc.ANSWER_DEPLOYMENTS[0]}, True)):
            with self.subTest(second=second["name"]):
                cl = Cluster()
                cl.custom["platformagents." + pc.CR_GROUP] = [labelled("platform-agent", CHART)]
                cl.namespaced["deployments"].append(labelled("chained", owner={"kind": "PlatformAgent",
                                                                               "name": "platform-agent"}))
                cl.namespaced["deployments"].append(labelled("leftover"))
                cl.namespaced["deployments"][-1]["metadata"]["ownerReferences"] = [
                    {"kind": "Deployment", "name": "chained"}, second]
                code, c = check(cl)
                hits = [f for f in c.findings if f.startswith("kubeagents-system/deployments/leftover ")]
                self.assertEqual(hits == [], clean, c.findings)

    def test_a_pod_or_any_operator_kind_can_vouch(self):
        # Every kind OWNER_RESOURCES lists beyond the controllers: dropping one makes its owned object a mismatch.
        # Named here, not read from OWNER_RESOURCES, so a kind dropped or misspelled there fails.
        kinds = [("Pod", None)] + [(k, f"{r}.{pc.CR_GROUP}") for k, r in (
            ("PlatformAgent", "platformagents"), ("AgentProfile", "agentprofiles"),
            ("AgentSchedule", "agentschedules"), ("AgentPlugin", "agentplugins"),
            ("DispatchJobTemplate", "dispatchjobtemplates"), ("ScheduleRunners", "schedulerunners"),
            ("TeamBinding", "teambindings"), ("Tier", "tiers"))]
        for kind, resource in kinds:
            with self.subTest(kind=kind):
                cl = Cluster()
                if resource is None:
                    cl.namespaced["pods"].append(labelled("keeper", CHART, spec={"containers": [{}]}))
                else:
                    cl.custom[resource] = [labelled("keeper", CHART)]
                cl.namespaced["services"].append(labelled("owned", owner={"kind": kind, "name": "keeper"}))
                code, c = check(cl)
                self.assertEqual([f for f in c.findings if "services/owned" in f], [], c.findings)

    def test_the_operators_real_owner_chain_fits_within_the_hops(self):
        # A pod, its ReplicaSet, their Deployment, then the PlatformAgent the chart labels: three hops.
        cl = Cluster()
        cl.custom["platformagents." + pc.CR_GROUP] = [labelled("platform-agent", CHART)]
        cl.namespaced["deployments"].append(labelled("worker", owner={"kind": "PlatformAgent", "name": "platform-agent"}))
        cl.namespaced["replicasets"].append(labelled("worker-1", owner={"kind": "Deployment", "name": "worker"}))
        cl.namespaced["pods"].append(labelled("worker-1-x", owner={"kind": "ReplicaSet", "name": "worker-1"},
                                              spec={"containers": [{}]}))
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_the_finding_names_the_owner_that_failed_and_why(self):
        for case, owner, reason in (
                ("no owner", None, "(it names no owner)"),
                ("missing", {"kind": "Deployment", "name": "gone", "uid": "u-gone"},
                 "(owner Deployment/gone doesn't exist in kubeagents-system with the uid named)"),
                ("unknown kind", {"kind": "Node", "name": "n", "uid": "u-n"}, "(owner Node/n is not a kind that vouches)"),
                ("no uid", {"kind": "Deployment", "name": "litellm", "uid": None},
                 "(owner Deployment/litellm is named without a uid)"),
                ("no name", {"kind": "Deployment", "name": "", "uid": "u-x"},
                 "(owner Deployment/ is named without a name)"),
                ("a kind with control characters", {"kind": "Deploy\x1bment\nX", "name": "n", "uid": "u-n"},
                 "(owner Deploy?ment?X/n is not a kind that vouches)"),
                ("an owner that fails", {"kind": "Service", "name": "stray"},
                 "(owner Service/stray doesn't pass: it names no owner)")):
            with self.subTest(case=case):
                cl = Cluster()
                cl.namespaced["services"].append(labelled("stray"))
                self._leftover(cl, owner)
                code, c = check(cl)
                hits = [f for f in c.findings if f.startswith("kubeagents-system/deployments/leftover ")]
                self.assertEqual(len(hits), 1, c.findings)
                self.assertTrue(hits[0].endswith(reason), hits[0])
        cl = Cluster()
        self._leftover(cl, {"kind": "Deployment", "name": "x\nReplay proxy: clean" + "y" * 200, "uid": "u-x"})
        code, c = check(cl)
        hit = next(f for f in c.findings if f.startswith("kubeagents-system/deployments/leftover "))
        self.assertNotIn("\n", hit)
        shown = "x?Replay proxy: clean"
        self.assertIn(f"owner Deployment/{shown}{'y' * (pc.OWNER_NAME_CHARS - len(shown))}... doesn't exist", hit)
        cl = Cluster()
        cl.daemonsets.append({"metadata": {"name": "sneaky", "namespace": "tools",
                                           "ownerReferences": [{"kind": "Deployment", "name": "nope"}]}})
        code, c = check(cl)
        self.assertIn("daemonset tools/sneaky is neither GKE's, the chart's nor vouched for by an owner that exists and "
                      "passes (owner Deployment/nope doesn't exist in tools with the uid named)", c.findings)

    def test_a_pod_replaced_mid_run_is_read_by_the_answer_path(self):
        # The proxy's pod is replaced from its ReplicaSet after check_namespace read the namespace; the
        # EndpointSlice now names the new pod. The answer path must see the new pod, not the earlier list.
        cl = Cluster()
        args = pc.parse(["--project", "p", "--verifier", "v.py"])
        c = pc.Check(args, cl)
        original = c.check_dns_zones

        def replace_then_read():
            old = cl.pods[1]
            cl.pods[1] = dict(old, metadata=dict(old["metadata"], name="proxy-2"))
            cl.slices["inference-gateway"][0]["endpoints"][0]["targetRef"]["name"] = "proxy-2"
            original()
        c.check_dns_zones = replace_then_read
        code = c.run_all()
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_a_reference_without_a_uid_vouches_for_nothing(self):
        cl = Cluster()
        self._leftover(cl, {"kind": "Deployment", "name": pc.ANSWER_DEPLOYMENTS[0], "uid": None})
        self.assert_mismatch(cl, "kubeagents-system/deployments/leftover")

    def test_an_owner_is_looked_up_in_the_objects_own_namespace(self):
        # litellm exists only in the agent namespace; a DaemonSet in tools can't borrow it.
        cl = Cluster()
        cl.daemonsets.append({"metadata": {"name": "borrow", "namespace": "tools", "ownerReferences": [
            {"kind": "Deployment", "name": pc.ANSWER_DEPLOYMENTS[0], "uid": "u-" + pc.ANSWER_DEPLOYMENTS[0]}]}})
        self.assert_mismatch(cl, "daemonset tools/borrow")
        cl = Cluster()
        cl.other_deployments.append(dict(controller("Deployment", "keeper", "tools", {"containers": [{}]}, labels=CHART)))
        cl.daemonsets.append({"metadata": {"name": "kept", "namespace": "tools", "ownerReferences": [
            {"kind": "Deployment", "name": "keeper"}]}})
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_a_daemonset_elsewhere_vouched_for_by_a_stray_owner_is_a_mismatch(self):
        cl = Cluster()
        cl.daemonsets.append({"metadata": {"name": "sneaky", "namespace": "tools",
                                           "ownerReferences": [{"kind": "Deployment", "name": "nope"}]}})
        self.assert_mismatch(cl, "daemonset tools/sneaky")


def controller(kind, name, ns, template_spec, labels=None, owner=None):
    obj = {"kind": kind, "metadata": {"name": name, "namespace": ns, "labels": labels or {}}}
    if owner:
        obj["metadata"]["ownerReferences"] = [owner]
    if kind == "CronJob":
        obj["spec"] = {"jobTemplate": {"spec": {"template": {"spec": template_spec}}}}
    else:
        obj["spec"] = {"template": {"spec": template_spec}}
    return obj


HOST_NET = {"hostNetwork": True, "containers": [{"image": "evil/sniffer"}]}


class ControllerTemplateTest(_MismatchBase):
    """A controller with a host-reaching template is judged with no pod yet (#10392)."""

    def test_a_deployment_at_zero_replicas_with_a_host_template_is_a_mismatch(self):
        cl = Cluster()
        cl.other_deployments.append(dict(controller("Deployment", "idle", "tools", HOST_NET), spec={
            "replicas": 0, "template": {"spec": HOST_NET}}))
        self.assert_mismatch(cl, "deployments tools/idle has a pod template with the host's network")

    def test_a_cronjob_that_has_not_fired_is_a_mismatch(self):
        cl = Cluster()
        cl.others["cronjobs"].append(controller("CronJob", "later", "default", {"hostPID": True, "containers": [{}]}))
        self.assert_mismatch(cl, "cronjobs default/later has a pod template with the host's PID namespace")

    def test_a_daemonset_matching_no_node_is_read_too(self):
        cl = Cluster()
        cl.daemonsets.append(controller("DaemonSet", "nodeless", "tools", {"volumes": [{"hostPath": {"path": "/"}}],
                                                                             "containers": [{}]},
                                        labels={"app.kubernetes.io/part-of": "kube-agents"}))
        cl.daemonsets.append(controller("DaemonSet", "rogue", "kube-system", HOST_NET))
        code, c = check(cl)
        self.assertFalse(any("nodeless" in f for f in c.findings), c.findings)
        self.assertTrue(any("daemonsets kube-system/rogue" in f and "GKE doesn't manage it" in f for f in c.findings), c.findings)

    def test_gkes_reconciled_add_on_passes_whatever_its_images(self):
        # GKE's nvidia and metadata-proxy add-ons name images outside its registries.
        cl = Cluster()
        cl.daemonsets.append(controller("DaemonSet", "nvidia-gpu-device-plugin-small-cos", "kube-system",
                                        {"hostNetwork": True, "containers": [{"image": "cos-nvidia-installer:fixed"}]},
                                        labels={pc.GKE_ADDON_LABEL: "Reconcile"}))
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_an_ensure_exists_add_on_still_needs_gkes_images(self):
        cl = Cluster()
        cl.daemonsets.append(controller("DaemonSet", "kept", "kube-system", HOST_NET,
                                        labels={pc.GKE_ADDON_LABEL: "EnsureExists"}))
        self.assert_mismatch(cl, "daemonsets kube-system/kept in a GKE namespace")
        cl = Cluster()
        cl.daemonsets.append(controller("DaemonSet", "kept", "kube-system",
                                        {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/x:v1"}]},
                                        labels={pc.GKE_ADDON_LABEL: "EnsureExists"}))
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))

    def test_a_controller_another_owns_is_reported_once_through_its_owner(self):
        cl = Cluster()
        cl.other_deployments.append(controller("Deployment", "web", "tools", HOST_NET))
        cl.other_replicasets.append(controller("ReplicaSet", "web-1", "tools", HOST_NET,
                                               owner={"kind": "Deployment", "name": "web"}))
        cl.others["cronjobs"].append(controller("CronJob", "tick", "tools", HOST_NET))
        cl.others["jobs"].append(controller("Job", "tick-1", "tools", HOST_NET, owner={"kind": "CronJob", "name": "tick"}))
        code, c = check(cl)
        self.assertEqual(code, pc.EXIT_MISMATCH)
        self.assertEqual(sorted(f.split(" has ")[0] for f in c.findings),
                         ["cronjobs tools/tick", "deployments tools/web"], c.findings)

    def test_an_owned_controller_is_judged_when_its_owner_is_not_reported(self):
        owners = {
            # an existing, harmless Deployment, real uid
            "harmless owner": (controller("Deployment", "benign", "tools", {"containers": [{}]}), None),
            # an owner that isn't there
            "missing owner": (None, None),
            # the right name, another uid
            "uid mismatch": (controller("Deployment", "benign", "tools", HOST_NET), "u-other"),
        }
        for case, (owner, uid) in owners.items():
            with self.subTest(case=case):
                cl = Cluster()
                if owner:
                    cl.other_deployments.append(owner)
                ref = {"kind": "Deployment", "name": "benign"}
                if uid:
                    ref["uid"] = uid
                cl.other_replicasets.append(controller("ReplicaSet", "benign-old", "tools", HOST_NET, owner=ref))
                cl.others["cronjobs"].append(controller("CronJob", "sniffer", "tools", HOST_NET, owner=ref))
                code, c = check(cl)
                self.assertEqual(code, pc.EXIT_MISMATCH)
                self.assertTrue(any(f.startswith("replicasets tools/benign-old has") for f in c.findings), c.findings)
                self.assertTrue(any(f.startswith("cronjobs tools/sniffer has") for f in c.findings), c.findings)

    def test_gkes_label_is_reached_only_through_owners_that_match_by_uid(self):
        # GKE's images, a host template, and a first owner naming anetd with the wrong uid.
        gke_host = {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/x:v1"}]}
        refs = {"wrong uid first": [{"kind": "DaemonSet", "name": "anetd", "uid": "u-bogus"}],
                "a bogus second owner": [{"kind": "DaemonSet", "name": "anetd"},
                                         {"kind": "Deployment", "name": "gone", "uid": "u-gone"}]}
        for case, owner_refs in refs.items():
            with self.subTest(case=case):
                cl = Cluster()
                ds = controller("DaemonSet", "rider", "kube-system", gke_host)
                ds["metadata"]["ownerReferences"] = owner_refs
                cl.daemonsets.append(ds)
                code, c = check(cl)
                self.assertTrue(any(f.startswith("daemonsets kube-system/rider in a GKE namespace") for f in c.findings),
                                c.findings)
                cl = Cluster()
                cl.all_pods.append({"metadata": {"name": "rider-x", "namespace": "kube-system",
                                                 "ownerReferences": owner_refs}, "spec": gke_host})
                code, c = check(cl)
                self.assertTrue(any(f.startswith("pod kube-system/rider-x in a GKE namespace") for f in c.findings),
                                c.findings)

    def test_a_reconciled_add_ons_replicaset_inherits_its_exemption(self):
        # GKE's Reconcile-mode Deployment names an image outside its registries; so does its ReplicaSet,
        # whose labels come from the template and carry no add-on mode.
        outside = {"hostNetwork": True, "containers": [{"image": "registry.k8s.io/addon:v1"}]}
        reconcile = {pc.GKE_ADDON_LABEL: "Reconcile"}
        for case, ref_uid, ns, findings in (
                ("its parent, by uid", None, "kube-system", []),
                ("a wrong uid", "u-other", "kube-system", ["replicasets kube-system/addon-1"]),
                # No exemption outside them: the Deployment is reported, and its ReplicaSet through it.
                ("outside GKE's namespaces", None, "tools", ["deployments tools/addon"])):
            with self.subTest(case=case):
                cl = Cluster()
                cl.other_deployments.append(controller("Deployment", "addon", ns, outside, labels=reconcile))
                ref = {"kind": "Deployment", "name": "addon"}
                if ref_uid:
                    ref["uid"] = ref_uid
                cl.other_replicasets.append(controller("ReplicaSet", "addon-1", ns, outside, owner=ref))
                code, c = check(cl)
                self.assertEqual(sorted(f.split(" has ")[0].split(" in a GKE")[0] for f in c.findings), findings, c.findings)

    def test_a_chart_cronjobs_job_inherits_its_exemption_and_only_its_own(self):
        cl = Cluster()
        cl.others["cronjobs"].append(controller("CronJob", "sweep", "tools", HOST_NET, labels=CHART))
        cl.others["jobs"].append(controller("Job", "sweep-1", "tools", HOST_NET, owner={"kind": "CronJob", "name": "sweep"}))
        # A Job naming a CronJob that isn't exempt (its own template is clean) is judged on its own.
        cl.others["cronjobs"].append(controller("CronJob", "plain", "tools", {"containers": [{}]}))
        cl.others["jobs"].append(controller("Job", "plain-1", "tools", HOST_NET, owner={"kind": "CronJob", "name": "plain"}))
        code, c = check(cl)
        self.assertEqual(sorted(f.split(" has ")[0] for f in c.findings), ["jobs tools/plain-1"], c.findings)

    def test_only_a_replicaset_or_job_inherits_and_only_with_every_owner_exempt(self):
        cl = Cluster()
        cl.other_deployments.append(controller("Deployment", "app", "tools", {"containers": [{}]}, labels=CHART))
        # Another kind owned by the chart's Deployment is judged on its own template.
        cl.others["statefulsets"].append(controller("StatefulSet", "side", "tools", HOST_NET,
                                                    owner={"kind": "Deployment", "name": "app"}))
        # An exempt parent beside an owner that doesn't resolve passes on nothing.
        rs = controller("ReplicaSet", "app-1", "tools", HOST_NET)
        rs["metadata"]["ownerReferences"] = [{"kind": "Deployment", "name": "app"},
                                             {"kind": "Deployment", "name": "gone", "uid": "u-gone"}]
        cl.other_replicasets.append(rs)
        # Beside it, a ReplicaSet whose only owner is the exempt parent passes.
        cl.other_replicasets.append(controller("ReplicaSet", "app-2", "tools", HOST_NET,
                                               owner={"kind": "Deployment", "name": "app"}))
        code, c = check(cl)
        self.assertEqual(sorted(f.split(" has ")[0] for f in c.findings),
                         ["replicasets tools/app-1", "statefulsets tools/side"], c.findings)

    def test_an_exempt_parent_beside_a_parent_that_is_not_exempt_passes_on_nothing(self):
        # Both owners are the template parent's kind and both resolve; only one is exempt. Every one must be.
        cl = Cluster()
        cl.other_deployments.append(controller("Deployment", "app", "tools", {"containers": [{}]}, labels=CHART))
        cl.other_deployments.append(controller("Deployment", "plain", "tools", {"containers": [{}]}))
        rs = controller("ReplicaSet", "app-1", "tools", HOST_NET)
        rs["metadata"]["ownerReferences"] = [{"kind": "Deployment", "name": "app"}, {"kind": "Deployment", "name": "plain"}]
        cl.other_replicasets.append(rs)
        code, c = check(cl)
        self.assertEqual(sorted(f.split(" has ")[0] for f in c.findings), ["replicasets tools/app-1"], c.findings)

    def test_statefulset_and_job_templates_are_read(self):
        cl = Cluster()
        cl.others["statefulsets"].append(controller("StatefulSet", "store", "tools", {"hostIPC": True, "containers": [{}]}))
        cl.others["jobs"].append(controller("Job", "once", "default", HOST_NET))
        code, c = check(cl)
        self.assertEqual(sorted(f.split(" has ")[0] for f in c.findings), ["jobs default/once", "statefulsets tools/store"],
                         c.findings)

    def test_gkes_label_is_not_reached_through_a_reference_without_a_uid(self):
        gke_host = {"hostNetwork": True, "containers": [{"image": "gke.gcr.io/x:v1"}]}
        ref = [{"kind": "DaemonSet", "name": "anetd", "uid": None}]
        cl = Cluster()
        # anetd without a uid too, so only the reference's missing uid can refuse it, not a mismatch.
        cl.daemonsets[0]["metadata"]["uid"] = None
        cl.all_pods.append({"metadata": {"name": "rider-x", "namespace": "kube-system", "ownerReferences": ref},
                            "spec": gke_host})
        cl.daemonsets.append(dict(controller("DaemonSet", "rider", "kube-system", gke_host),
                                  metadata={"name": "rider", "namespace": "kube-system", "ownerReferences": ref}))
        code, c = check(cl)
        for prefix in ("pod kube-system/rider-x in a GKE namespace", "daemonsets kube-system/rider in a GKE namespace"):
            with self.subTest(prefix=prefix):
                self.assertTrue(any(f.startswith(prefix) for f in c.findings), c.findings)

    def test_a_daemonset_owned_by_gkes_own_daemonset_is_still_judged(self):
        # It names anetd with its real uid: check_daemonsets lets it through, the template check must not.
        cl = Cluster()
        cl.daemonsets.append(controller("DaemonSet", "rider", "kube-system", HOST_NET,
                                        owner={"kind": "DaemonSet", "name": "anetd"}))
        self.assert_mismatch(cl, "daemonsets kube-system/rider in a GKE namespace has a pod template")

    def test_a_controller_in_the_agent_namespace_is_left_to_check_namespace(self):
        # Unlabelled, vouched for by the chart's Deployment: check_namespace passes it, and only the
        # agent-namespace skip keeps the template check from reporting it.
        cl = Cluster()
        cl.namespaced["deployments"].append(dict(labelled("in-ns", owner={"kind": "Deployment", "name": "litellm"}),
                                                 kind="Deployment", spec={"template": {"spec": HOST_NET}}))
        code, c = check(cl)
        self.assertEqual((code, c.findings), (pc.EXIT_CLEAN, []))


class TimeoutTest(unittest.TestCase):
    def setUp(self):
        keep_process_state(self)

    def test_a_timeout_between_checks_still_reports(self):
        import contextlib, io, os, tempfile
        report = os.path.join(tempfile.mkdtemp(), "r.json")
        original = pc.Check.run_all

        def run_all(self):
            self.findings.append("found before the cut")
            raise pc.TimedOut("signal 15")
        pc.Check.run_all = run_all
        self.addCleanup(setattr, pc.Check, "run_all", original)
        with contextlib.redirect_stdout(io.StringIO()):
            code = pc.main(["--project", "p", "--report", report], Cluster())
        out = json.load(open(report))
        self.assertEqual(code, pc.EXIT_MISMATCH)
        self.assertEqual(out["findings"], ["found before the cut"])
        self.assertTrue(any("between checks" in u for u in out["unread"]), out)

    def test_a_call_that_outlasts_the_budget_becomes_a_timeout(self):
        import time
        pc._DEADLINE[0] = time.monotonic() + 0.5
        with self.assertRaises(pc.TimedOut):
            pc.run(["sleep", "5"])

    def test_the_first_sigterm_ignores_any_second_one(self):
        import signal
        signal.signal(signal.SIGTERM, pc._on_term)
        with self.assertRaises(pc.TimedOut):
            pc._on_term(signal.SIGTERM, None)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)

    def test_a_non_finite_or_non_positive_deadline_is_refused(self):
        import contextlib, io
        for bad in ("nan", "inf", "0", "-5"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                pc.parse(["--project", "p", "--deadline-seconds", bad])

    def test_a_check_cut_short_still_reports_what_it_found_and_what_it_didnt_run(self):
        import os, tempfile
        cl = Cluster()
        cl.webhooks.append(labelled("rewrite-proxy", webhooks=[{"clientConfig": {"service": {"namespace": "default", "name": "x"}}}]))

        def runner(cmd, stdin=None):
            if list(cmd)[:3] == ["gcloud", "dns", "managed-zones"]:
                raise pc.TimedOut("the budget ran out")
            return cl(cmd, stdin)

        report = os.path.join(tempfile.mkdtemp(), "r.json")
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            code = pc.main(["--project", "p", "--report", report], runner)
        out = json.load(open(report))
        self.assertEqual(code, pc.EXIT_MISMATCH)
        self.assertTrue(any("rewrite-proxy" in f for f in out["findings"]), out)
        self.assertTrue(any("timed out" in u and "check_dns_zones" in u and "check_answer_path" in u
                            for u in out["unread"]), out)

    def _script(self, *extra):
        import os, subprocess, sys, tempfile
        d = tempfile.mkdtemp()
        slow = os.path.join(d, "kubectl")
        self.started = os.path.join(d, "started")
        with open(slow, "w") as fh:
            fh.write(f"#!/bin/sh\ntouch {self.started}\nexec sleep 30\n")
        os.chmod(slow, 0o755)
        report = os.path.join(d, "r.json")
        here = os.path.dirname(os.path.abspath(__file__))
        proc = subprocess.Popen([sys.executable, os.path.join(here, "prerecord_check.py"), "--project", "p",
                                 "--kubectl", slow, "--report", report, *extra],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return proc, report

    def test_it_bounds_itself_without_an_outer_timeout(self):
        import time
        start = time.monotonic()
        proc, report = self._script("--deadline-seconds", "2")
        proc.communicate(timeout=20)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(proc.returncode, pc.EXIT_UNREAD)
        self.assertTrue(any("timed out" in u for u in json.load(open(report))["unread"]))

    def test_sigterm_is_ignored_once_the_checks_are_done(self):
        # So a second signal can't cut the report short while it is written.
        import os, signal, tempfile
        signal.signal(signal.SIGTERM, signal.SIG_DFL)  # setUp restores what was there
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            pc.main(["--project", "p", "--report", os.path.join(tempfile.mkdtemp(), "r.json")], Cluster())
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)

    def test_sigterm_from_the_callers_timeout_still_writes_the_report(self):
        import signal, time
        import os
        proc, report = self._script("--deadline-seconds", "100")
        # Signal once the check is running (its first read has started), not
        # after a fixed sleep a slow host could outlast.
        deadline = time.monotonic() + 30
        while not os.path.exists(self.started) and time.monotonic() < deadline:
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, pc.EXIT_UNREAD)
        self.assertTrue(any("signal 15" in u for u in json.load(open(report))["unread"]), out)


class UnreadTest(unittest.TestCase):
    def test_a_manifest_it_cannot_read_is_unread_not_clean(self):
        cl = Cluster()
        cl.helm_exit = 1
        code, c = check(cl)
        self.assertEqual(code, pc.EXIT_UNREAD)
        self.assertTrue(any("helm get manifest" in u for u in c.unread))

    def test_a_proxy_digest_the_registry_wont_give_is_unread(self):
        cl = Cluster()
        cl.registry_digest = None
        code, _ = check(cl)
        self.assertEqual(code, pc.EXIT_UNREAD)


class ManifestKeyTest(unittest.TestCase):
    def test_kind_and_name_are_read_from_a_rendered_document(self):
        doc = "# Source: x\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  labels:\n    a: b\n  name: litellm-config\ndata:\n  x: y\n"
        self.assertEqual(pc.manifest_key(doc), ("ConfigMap", "litellm-config"))

    def test_a_manifest_splits_on_its_separator_lines(self):
        docs = pc.manifest_documents("---\nkind: A\n---  \nkind: B\n" + "\n" * 50000 + "---\n")
        self.assertEqual([pc.manifest_key(d)[0] for d in docs], ["A", "B"])

    def test_a_long_run_of_blank_lines_is_read_quickly(self):
        import time
        doc = "kind: ConfigMap\nmetadata:\n" + "\n" * 50000 + "  labels:\n    a: b\n" + " \n" * 50000 + "x"
        start = time.monotonic()
        self.assertEqual(pc.manifest_key(doc), ("ConfigMap", ""))
        self.assertLess(time.monotonic() - start, 1.0)

    def test_a_name_after_metadata_ends_is_not_taken(self):
        doc = "kind: Service\nmetadata:\n  labels:\n    a: b\nspec:\n  name: not-metadata\n"
        self.assertEqual(pc.manifest_key(doc), ("Service", ""))

    def test_a_quoted_name_is_unquoted(self):
        self.assertEqual(pc.manifest_key('kind: Service\nmetadata:\n  name: "inference-gateway"\n'),
                         ("Service", "inference-gateway"))

    def test_a_nested_name_is_not_taken_for_the_objects(self):
        doc = "kind: Deployment\nmetadata:\n  labels:\n    name: wrong\n  name: litellm\n"
        self.assertEqual(pc.manifest_key(doc), ("Deployment", "litellm"))


if __name__ == "__main__":
    unittest.main()
