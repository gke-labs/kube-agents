"""Unit tests for watcher_policy: what the broker relays for the gateway's watchers."""

import json
import sys
import unittest
import urllib.parse

import watcher_policy as w

SUB = "projects/kagents-dev/subscriptions/platform-agent-drift-audit-sub"
PUBSUB = w.PUBSUB_HOST
TARGET = "kagents-dev/us-east4/fleet-a/"


class GcpTest(unittest.TestCase):
    def test_the_drift_detectors_four_calls_on_its_subscription_are_allowed(self):
        cases = [
            ("GET", "v1/" + SUB, b""),
            ("POST", "v1/" + SUB + ":pull", json.dumps({"maxMessages": 10}).encode()),
            ("POST", "v1/" + SUB + ":acknowledge", json.dumps({"ackIds": ["a", "b"]}).encode()),
            ("POST", "v1/" + SUB + ":modifyAckDeadline", json.dumps({"ackIds": ["a"], "ackDeadlineSeconds": 60}).encode()),
        ]
        for method, path, body in cases:
            with self.subTest(path=path):
                self.assertTrue(w.evaluate_gcp(method, PUBSUB, path, body, SUB).allowed)

    def test_a_subscription_named_by_project_number_or_domain_project_is_allowed(self):
        for sub in ("projects/123456789/subscriptions/drift-sub",
                    "projects/example.com:my-proj/subscriptions/drift-sub"):
            with self.subTest(sub=sub):
                self.assertTrue(w.evaluate_gcp("POST", PUBSUB, "v1/" + sub + ":pull", b"{}", sub).allowed)

    def test_any_other_subscription_is_refused(self):
        for other in (
            "projects/kagents-dev/subscriptions/someone-elses-sub",
            "projects/another-project/subscriptions/platform-agent-drift-audit-sub",
        ):
            with self.subTest(other=other):
                decision = w.evaluate_gcp("POST", PUBSUB, "v1/" + other + ":pull", b"{}", SUB)
                self.assertEqual(decision.rule_id, w.RULE_GCP_SUBSCRIPTION)

    def test_pubsub_is_refused_outright_when_the_detector_is_off(self):
        decision = w.evaluate_gcp("POST", PUBSUB, "v1/" + SUB + ":pull", b"{}", "")
        self.assertEqual(decision.rule_id, w.RULE_GCP_SUBSCRIPTION)

    def test_other_pubsub_verbs_and_topics_are_refused(self):
        for method, path in (
            ("POST", "v1/" + SUB + ":seek"),
            ("DELETE", "v1/" + SUB),
            ("PATCH", "v1/" + SUB),
            ("POST", "v1/projects/kagents-dev/topics/t:publish"),
            ("GET", "v1/projects/kagents-dev/subscriptions"),
        ):
            with self.subTest(method=method, path=path):
                self.assertFalse(w.evaluate_gcp(method, PUBSUB, path, b"{}", SUB).allowed)
        for verb in (":pull", ":acknowledge", ":modifyAckDeadline"):
            with self.subTest(verb=verb):
                decision = w.evaluate_gcp("GET", PUBSUB, "v1/" + SUB + verb, b"", SUB)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.rule_id, w.RULE_GCP_METHOD)

    def test_a_post_body_with_an_unexpected_key_or_type_is_refused(self):
        for verb, body in (
            (":pull", {"maxMessages": 10, "subscription": "x"}),
            (":pull", {"maxMessages": "10"}),
            (":pull", {"maxMessages": True}),
            (":acknowledge", {"ackIds": [1]}),
            (":modifyAckDeadline", {"ackIds": ["a"], "ackDeadlineSeconds": 60, "pushConfig": {}}),
        ):
            with self.subTest(verb=verb, body=body):
                decision = w.evaluate_gcp("POST", PUBSUB, "v1/" + SUB + verb, json.dumps(body).encode(), SUB)
                self.assertEqual(decision.rule_id, w.RULE_GCP_BODY)

    def test_gke_allows_one_cluster_read_and_nothing_else(self):
        self.assertTrue(
            w.evaluate_gcp("GET", w.GKE_HOST, "v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a", b"", SUB).allowed
        )
        for method, path in (
            ("GET", "v1/projects/kagents-dev/locations/us-east4/clusters"),
            ("POST", "v1/projects/kagents-dev/locations/us-east4/clusters"),
            ("DELETE", "v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a"),
            ("POST", "v1/projects/kagents-dev/locations/us-east4/clusters/fleet-a:setMasterAuth"),
        ):
            with self.subTest(method=method, path=path):
                self.assertFalse(w.evaluate_gcp(method, w.GKE_HOST, path, b"", SUB).allowed)

    def test_a_cluster_is_projected_to_the_fields_the_watchers_read(self):
        body = json.dumps({
            "name": "c", "location": "us-east4", "status": "RUNNING", "endpoint": "1.2.3.4",
            "controlPlaneEndpointsConfig": {"dnsEndpointConfig": {"endpoint": "c.example"}},
            "autopilot": {"enabled": True}, "currentNodeCount": 3,
            "masterAuth": {"clusterCaCertificate": "CA", "clientCertificate": "CERT", "clientKey": "KEY",
                           "username": "admin", "password": "pw"},
            "nodePools": [{}], "legacyAbac": {"enabled": True},
        }).encode()
        projected = json.loads(w.project_cluster(body))
        self.assertEqual(projected["masterAuth"], {"clusterCaCertificate": "CA"})
        self.assertEqual(set(projected), set(w.CLUSTER_FIELDS) | {"masterAuth", "nodePools"})

    def test_an_answer_that_is_not_a_cluster_object_is_not_projected(self):
        for body in (b"not json", b"[]", b'"x"'):
            with self.subTest(body=body):
                self.assertIsNone(w.project_cluster(body))

    def test_a_cluster_named_by_project_number_is_read_and_targeted(self):
        # GKE takes a project number in a cluster's resource name, and a profile
        # may carry one; the Go side's identity check admits it.
        self.assertTrue(
            w.evaluate_gcp("GET", w.GKE_HOST, "v1/projects/123456789012/locations/us-east4/clusters/fleet-a", b"", SUB).allowed
        )
        self.assertTrue(w.evaluate_k8s("GET", "123456789012/us-east4/fleet-a/api/v1/events", {}).allowed)

    def test_no_other_host(self):
        self.assertEqual(
            w.evaluate_gcp("GET", "iamcredentials.googleapis.com", "v1/x", b"", SUB).rule_id, w.RULE_GCP_ROUTE
        )


class K8sTest(unittest.TestCase):
    def evaluate(self, path, method="GET", query=None):
        return w.evaluate_k8s(method, TARGET + path, query or {})

    def test_events_list_and_watch_are_allowed(self):
        self.assertTrue(self.evaluate("api/v1/events", query={"limit": ["500"]}).allowed)
        decision = self.evaluate("api/v1/events", query={"watch": ["true"], "resourceVersion": ["7"]})
        self.assertTrue(decision.allowed)
        self.assertTrue(w.is_watch({"watch": ["true"]}))

    def test_named_reads_of_the_listed_kinds_are_allowed(self):
        for path in (
            "api/v1/namespaces/default/configmaps/app",
            "api/v1/namespaces/team-a",
            "apis/apps/v1/namespaces/default/deployments/web",
            "apis/rbac.authorization.k8s.io/v1/clusterroles/admin",
            "apis/argoproj.io/v1alpha1/namespaces/argocd/applications/guestbook",
            "apis/configsync.gke.io/v1beta1/namespaces/config-management-system/rootsyncs/root-sync",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.evaluate(path).rule_id, "kubernetes.watcher.named-get")
        self.assertEqual(self.evaluate("api/v1/namespaces/default/secrets/db").rule_id, w.RULE_K8S_SECRETS)

    def test_every_table_entry_is_a_named_read(self):
        for group, resource in sorted(w.WATCHER_NAMED_READS):
            prefix = "api/v1" if not group else f"apis/{group}/v1"
            for path in (f"{prefix}/{resource}/x", f"{prefix}/namespaces/default/{resource}/x"):
                with self.subTest(path=path):
                    self.assertEqual(self.evaluate(path).rule_id, "kubernetes.watcher.named-get")

    def test_an_unlisted_kind_is_refused_by_the_kind_rule(self):
        for path in (
            "api/v1/nodes/node-1",
            "apis/coordination.k8s.io/v1/namespaces/kube-system/leases/kube-scheduler",
            "apis/cert-manager.io/v1/namespaces/default/certificates/tls",
            "apis/networking.gke.io/v1/namespaces/default/managedcertificates/c",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.evaluate(path).rule_id, w.RULE_K8S_KIND)

    POD_META_ACCEPT = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"

    def pod(self, path, accept=POD_META_ACCEPT, query=None):
        return w.evaluate_k8s("GET", TARGET + path, query or {}, accept)

    def test_a_named_pod_is_read_only_as_metadata(self):
        # The event watcher's owner lookup: one Pod's ObjectMeta as JSON, which the broker projects.
        for accept in (
            self.POD_META_ACCEPT,
            "application/json; as=PartialObjectMetadata; g=meta.k8s.io; v=v1",
            "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1,"
            "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1",
        ):
            with self.subTest(accept=accept):
                self.assertEqual(
                    self.pod("api/v1/namespaces/default/pods/web-0", accept=accept).rule_id, w.RULE_K8S_POD_METADATA
                )
        self.assertNotIn(("", "pods"), w.WATCHER_NAMED_READS, "a full Pod read must stay refused")

    def test_a_named_pod_read_that_could_return_more_than_metadata_is_refused(self):
        for accept in (
            "",
            "application/json",
            "application/vnd.kubernetes.protobuf",
            # A list's metadata shape is not the object's.
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            # One range that asks for the whole Pod is enough to get it.
            self.POD_META_ACCEPT + ",application/json",
            "application/json;as=Table;g=meta.k8s.io;v=v1",
            "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1;as=Table",
            # Only JSON can be projected; the broker never relays protobuf here.
            "application/vnd.kubernetes.protobuf;as=PartialObjectMetadata;g=meta.k8s.io;v=v1",
            "*/*;as=PartialObjectMetadata;g=meta.k8s.io;v=v1",
        ):
            with self.subTest(accept=accept):
                self.assertEqual(self.pod("api/v1/namespaces/default/pods/web-0", accept=accept).rule_id, w.RULE_K8S_ACCEPT)
        for query in ({"fieldSelector": ["x"]}, {"resourceVersion": ["0"]}, {"watch": ["true"]}):
            with self.subTest(query=query):
                self.assertEqual(self.pod("api/v1/namespaces/default/pods/web-0", query=query).rule_id, w.RULE_K8S_QUERY)

    @staticmethod
    def _key_paths(value, prefix=""):
        """Every key path in a JSON value, lists entered without an index."""
        paths = set()
        if isinstance(value, dict):
            for key, child in value.items():
                path = f"{prefix}.{key}" if prefix else key
                paths.add(path)
                paths |= K8sTest._key_paths(child, path)
        elif isinstance(value, list):
            for child in value:
                paths |= K8sTest._key_paths(child, prefix + "[]")
        return paths

    FULL_POD_METADATA = {
        "kind": "PartialObjectMetadata",
        "apiVersion": "meta.k8s.io/v1",
        "metadata": {
            "name": "checkout-6cfdb6b98b-zwv24", "namespace": "default", "uid": "u-1",
            "labels": {"app": "checkout", "pod-template-hash": "6cfdb6b98b", "team": "payments"},
            "annotations": {"kubectl.kubernetes.io/last-applied-configuration": '{"env":"hunter2"}'},
            "managedFields": [{"manager": "kubectl"}],
            "resourceVersion": "7", "creationTimestamp": "2026-11-04T00:00:00Z", "finalizers": ["x"],
            "ownerReferences": [
                {"kind": "ConfigMap", "name": "c"},
                {"kind": "ReplicaSet", "name": "checkout-6cfdb6b98b", "controller": True, "uid": "u-2",
                 "apiVersion": "apps/v1", "blockOwnerDeletion": True},
            ],
        },
    }

    def test_a_projected_pod_has_exactly_the_owner_lookups_key_paths(self):
        # Pinned so that no later change widens what the watcher token reads of
        # a Pod without this test changing too.
        projected = json.loads(w.project_pod_metadata(json.dumps(self.FULL_POD_METADATA).encode()))
        self.assertEqual(
            self._key_paths(projected),
            {
                "metadata",
                "metadata.ownerReferences",
                "metadata.ownerReferences[].kind",
                "metadata.ownerReferences[].name",
                "metadata.ownerReferences[].controller",
                "metadata.labels",
                "metadata.labels.pod-template-hash",
            },
        )
        self.assertEqual(projected, {"metadata": {
            "ownerReferences": [{"kind": "ReplicaSet", "name": "checkout-6cfdb6b98b", "controller": True}],
            "labels": {"pod-template-hash": "6cfdb6b98b"},
        }})

    def test_a_projected_pod_keeps_the_hash_only_for_a_replicaset_and_only_the_controller(self):
        for owners, want in (
            # Not a ReplicaSet: the hash label is not needed, so not relayed.
            ([{"kind": "StatefulSet", "name": "web", "controller": True}],
             {"ownerReferences": [{"kind": "StatefulSet", "name": "web", "controller": True}]}),
            # No controller at all: nothing.
            ([{"kind": "ConfigMap", "name": "c"}, {"kind": "Job", "name": "j", "controller": False}], {}),
            ([], {}),
            # Only the first well-formed controller entry.
            ([{"kind": 7, "name": "x", "controller": True}, {"kind": "Job", "name": "j", "controller": True},
              {"kind": "DaemonSet", "name": "d", "controller": True}],
             {"ownerReferences": [{"kind": "Job", "name": "j", "controller": True}]}),
            ("not-a-list", {}),
            # A controller the lookup does not fold on (a static Pod's Node, a
            # custom controller) is not relayed, and the first controller decides.
            ([{"kind": "Node", "name": "node-a", "controller": True}], {}),
            ([{"kind": "Rollout", "name": "r", "controller": True}, {"kind": "Job", "name": "j", "controller": True}], {}),
        ):
            with self.subTest(owners=owners):
                body = {"kind": "PartialObjectMetadata", "metadata": {"labels": {"pod-template-hash": "h"}, "ownerReferences": owners}}
                self.assertEqual(json.loads(w.project_pod_metadata(json.dumps(body).encode())), {"metadata": want})
        # A ReplicaSet without the hash label, or whose name does not end in
        # it, is not a Deployment's: not relayed.
        for labels in ({}, {"rollouts-pod-template-hash": "h"}, {"pod-template-hash": ""}, "not-a-map",
                       {"pod-template-hash": "other"}):
            with self.subTest(labels=labels):
                body = {"kind": "PartialObjectMetadata", "metadata": {
                    "labels": labels, "ownerReferences": [{"kind": "ReplicaSet", "name": "c-h", "controller": True}]}}
                self.assertEqual(json.loads(w.project_pod_metadata(json.dumps(body).encode())), {"metadata": {}})
        for body in (b"not json", b"[]", b'{"kind":"Pod","metadata":{}}', b'{"kind":"PartialObjectMetadata"}'):
            with self.subTest(body=body):
                self.assertIsNone(w.project_pod_metadata(body))

    def test_the_pod_rule_reaches_no_list_subresource_or_cluster_scoped_path(self):
        self.assertEqual(self.pod("api/v1/pods/web-0").rule_id, w.RULE_K8S_KIND)
        for path in ("api/v1/namespaces/default/pods/web-0/log", "api/v1/namespaces/default/pods/web-0/exec"):
            with self.subTest(path=path):
                self.assertFalse(self.pod(path).allowed)
        self.assertEqual(self.pod("api/v1/namespaces/default/pods", query={"limit": ["1"]}).rule_id, w.RULE_K8S_PATH)

    def test_a_listed_plural_under_another_group_is_refused(self):
        # The group used to be captured and never checked.
        for path in (
            "apis/apps/v1/namespaces/default/configmaps/app",
            "apis/example.com/v1/namespaces/default/deployments/web",
            "apis/evil.argoproj.io/v1/namespaces/argocd/applications/a",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.evaluate(path).rule_id, w.RULE_K8S_KIND)

    def test_a_secret_keeps_its_own_rule_under_any_group(self):
        for path in ("api/v1/namespaces/default/secrets/db", "apis/example.com/v1/namespaces/default/secrets/db"):
            with self.subTest(path=path):
                self.assertEqual(self.evaluate(path).rule_id, w.RULE_K8S_SECRETS)

    def test_the_reconciler_kinds_are_the_six_the_agent_can_read(self):
        # The agent's minimal ClusterRole grants get/list/watch on these six
        # (gke-labs/kube-agents#2987, buildPlatformMinimalClusterRole). A change
        # here without the same change there, or the reverse, is the drift the
        # RECONCILER_NAMED_READS comment warns about.
        self.assertEqual(
            w.RECONCILER_NAMED_READS,
            {
                ("argoproj.io", "applications"),
                ("kustomize.toolkit.fluxcd.io", "kustomizations"),
                ("source.toolkit.fluxcd.io", "gitrepositories"),
                ("source.toolkit.fluxcd.io", "ocirepositories"),
                ("configsync.gke.io", "rootsyncs"),
                ("configsync.gke.io", "reposyncs"),
            },
        )
        self.assertLessEqual(w.RECONCILER_NAMED_READS, w.WATCHER_NAMED_READS)

    def test_a_malformed_table_is_refused_at_import(self):
        for table in (
            frozenset({("", "secrets")}),
            frozenset({("example.com", "secrets")}),
            frozenset({("", "watch")}),
            frozenset({("", "Deployments")}),
            frozenset({("Apps", "deployments")}),
            frozenset({("apps", "deployments/scale")}),
        ):
            with self.subTest(table=table):
                with self.assertRaises(ValueError):
                    w._validate_named_reads(table)

    def test_every_write_verb_is_refused(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for path in ("api/v1/events", "api/v1/namespaces/default/pods/x"):
                with self.subTest(method=method, path=path):
                    self.assertEqual(self.evaluate(path, method=method).rule_id, w.RULE_K8S_METHOD)

    def test_other_lists_watches_and_subresources_are_refused(self):
        for path in (
            "api/v1/pods",
            "api/v1/namespaces/default/pods",
            "api/v1/namespaces/default/events",
            "api/v1/namespaces/default/pods/x/exec",
            "api/v1/namespaces/default/pods/x/log",
            "api/v1/namespaces/default/serviceaccounts/x/token",
            "apis/apps/v1/deployments",
            "api/v1/secrets",
            "api",
            "version",
            "api/v1/namespaces/../secrets/x",
        ):
            with self.subTest(path=path):
                self.assertFalse(self.evaluate(path).allowed)

    def test_the_legacy_watch_and_proxy_paths_are_refused(self):
        # The API server still serves watch/<resource>; read as a named GET it
        # would be a cluster-wide watch of Secrets.
        for path in ("api/v1/watch/secrets", "api/v1/watch/events", "apis/apps/v1/watch/deployments",
                     "api/v1/namespaces/default/watch/pods", "api/v1/proxy/nodes",
                     "api/v1/namespaces/default/configmaps/..", "api/v1/nodes/."):
            with self.subTest(path=path):
                self.assertEqual(self.evaluate(path).rule_id, w.RULE_K8S_LEGACY)

    def test_rbac_names_with_colons_and_capitals_are_named_reads(self):
        for path in ("apis/rbac.authorization.k8s.io/v1/clusterroles/system:aggregate-to-edit",
                     "apis/rbac.authorization.k8s.io/v1/namespaces/team/rolebindings/MyBinding"):
            with self.subTest(path=path):
                self.assertEqual(self.evaluate(path).rule_id, "kubernetes.watcher.named-get")

    def test_watch_is_decided_like_the_api_server_decides_it(self):
        # apimachinery's Convert_Slice_string_To_bool: false only for "0" or a
        # case-insensitive "false"; every other first value streams, the empty
        # string included.
        for value in ("t", "1", "true", "yes", "on", "f", "F", "2", "tRuE", ""):
            with self.subTest(value=value):
                self.assertTrue(w.is_watch({"watch": [value, "0"]}))
        for value in ("0", "false", "FALSE", "False"):
            with self.subTest(value=value):
                self.assertFalse(w.is_watch({"watch": [value, "1"]}))
        self.assertFalse(w.is_watch({}))

    def test_watch_false_is_read_with_unicode_case_folding(self):
        # The table has the code points that fold to `0` and to each letter of
        # `false`, besides the character itself. The first assertion holds
        # that casefold() takes the same ones.
        word = "false"
        table = {"0": set(), "f": {"F"}, "a": {"A"}, "l": {"L"}, "s": {"S", "\u017f"}, "e": {"E"}}
        python_takes: dict[str, set[str]] = {character: set() for character in table}
        for other in map(chr, range(sys.maxunicode + 1)):
            folded = other.casefold()
            if folded in python_takes and folded != other:
                python_takes[folded].add(other)
        self.assertEqual(table, python_takes)
        for index, letter in enumerate(word):
            for other in sorted(table[letter]):
                value = word[:index] + other + word[index + 1 :]
                with self.subTest(value=ascii(value)):
                    self.assertFalse(w.is_watch({"watch": [value, "1"]}))

    def test_the_watches_client_go_actually_sends_are_allowed(self):
        # Copied from the broker's access log on a live run of the k8s-event-watcher
        # (ka-next-4, 2026-10-14): the watch-list request, the paginated list
        # fallback, and its continuation.
        import urllib.parse
        for query in (
            "allowWatchBookmarks=true&resourceVersionMatch=NotOlderThan&sendInitialEvents=true"
            "&timeout=5m49s&timeoutSeconds=349&watch=true",
            "limit=500&resourceVersion=0",
            "continue=eyJ2IjoibWV0YS5rOHMuaW8vdjEifQ&limit=500",
            "allowWatchBookmarks=true&resourceVersion=12345&timeout=7m2s&timeoutSeconds=422&watch=true",
        ):
            with self.subTest(query=query):
                parsed = urllib.parse.parse_qs(query, keep_blank_values=True)
                self.assertTrue(self.evaluate("api/v1/events", query=parsed).allowed)

    def test_query_keys_are_held_to_what_the_clients_send(self):
        self.assertEqual(
            self.evaluate("api/v1/events", query={"watch": ["1"], "dryRun": ["All"]}).rule_id, w.RULE_K8S_QUERY
        )
        self.assertEqual(
            self.evaluate("api/v1/namespaces/default/configmaps/app", query={"watch": ["1"]}).rule_id, w.RULE_K8S_QUERY
        )

    COUNT_ACCEPT = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"

    def count(self, path, query=None, accept=COUNT_ACCEPT):
        return w.evaluate_k8s("GET", TARGET + path, {"limit": ["1"]} if query is None else query, accept)

    def test_the_five_count_lists_are_allowed_with_limit_one_and_the_metadata_accept(self):
        for path in sorted(w.COUNT_LIST_PATHS):
            with self.subTest(path=path):
                self.assertEqual(self.count(path).rule_id, w.RULE_K8S_COUNT_LIST)
        self.assertEqual(
            w.COUNT_LIST_PATHS,
            {"api/v1/pods", "apis/apps/v1/deployments", "apis/apps/v1/statefulsets",
             "apis/apps/v1/daemonsets", "apis/batch/v1/cronjobs"},
        )

    def test_a_count_list_takes_any_accept_whose_every_range_is_metadata_only(self):
        for accept in (
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            "application/vnd.kubernetes.protobuf;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            "application/vnd.kubernetes.protobuf;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,"
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            "application/json; as=PartialObjectMetadataList; g=meta.k8s.io; v=v1",
        ):
            with self.subTest(accept=accept):
                self.assertEqual(self.count("api/v1/pods", accept=accept).rule_id, w.RULE_K8S_COUNT_LIST)

    def test_a_count_list_without_the_metadata_accept_is_refused(self):
        # The one item would come back whole: a pod's environment, a CronJob's
        # template. One plain range beside the metadata one is enough for the
        # server to pick it.
        for accept in (
            "",
            "application/json",
            "application/vnd.kubernetes.protobuf,application/json",
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json",
            "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1",
            "application/json;as=Table;g=meta.k8s.io;v=v1",
            'application/json;as="PartialObjectMetadataList";g=meta.k8s.io;v=v1',
            "application/json;AS=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            "application/json;as=partialobjectmetadatalist;g=meta.k8s.io;v=v1",
            ",application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            # The server keeps the last duplicate, so a second `as` after the
            # metadata one would answer a Table: printer columns are spec and
            # status.
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1;as=Table",
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1;as = Table",
            "application/json;as=Table;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1",
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1;v=v1beta1",
            # Missing, extra or valueless parameters: not the table the Go
            # client sends.
            "application/json;as=PartialObjectMetadataList",
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io",
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1;charset=utf-8",
            "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1;q",
            "application/json;as=PartialObjectMetadataList;g=example.com;v=v1",
        ):
            with self.subTest(accept=accept):
                self.assertEqual(self.count("api/v1/pods", accept=accept).rule_id, w.RULE_K8S_ACCEPT)

    def test_a_count_list_carries_exactly_limit_one(self):
        # The query is compared whole, so a limit below one (0, blank, -1: a
        # "limit at most 1" would take them, and the server reads 0 and blank
        # as no limit) and a spelling of one that is not "1" are refused too.
        for query in (
            {},
            {"limit": ["0"]},
            {"limit": [""]},
            {"limit": ["-1"]},
            {"limit": ["01"]},
            {"limit": ["2"]},
            {"limit": ["500"]},
            {"limit": ["1", "1"]},
            {"limit": ["1"], "labelSelector": ["app=web"]},
            {"limit": ["1"], "fieldSelector": ["spec.nodeName=n1"]},
            {"limit": ["1"], "continue": ["abc"]},
            {"limit": ["1"], "watch": ["true"]},
            {"limit": ["1"], "resourceVersion": ["0"]},
            {"watch": ["true"]},
        ):
            with self.subTest(query=query):
                self.assertEqual(self.count("api/v1/pods", query=query).rule_id, w.RULE_K8S_QUERY)

    def test_a_count_of_anything_but_the_five_is_refused(self):
        # The namespaced forms, the kinds a count would be a dump of, the
        # plurals under another group or version, and a trailing slash.
        for path in (
            "api/v1/namespaces/default/pods",
            "apis/apps/v1/namespaces/default/deployments",
            "api/v1/secrets",
            "api/v1/nodes",
            "api/v1/configmaps",
            "api/v1/serviceaccounts",
            "apis/apps/v1/replicasets",
            "apis/batch/v1/jobs",
            "apis/apps/v1beta1/deployments",
            "apis/example.com/v1/deployments",
            "apis/batch/v1/pods",
            "api/v1/pods/",
            "api/v1/watch/pods",
        ):
            with self.subTest(path=path):
                decision = self.count(path)
                self.assertFalse(decision.allowed)
                self.assertNotEqual(decision.rule_id, w.RULE_K8S_COUNT_LIST)
        self.assertEqual(self.count("api/v1/events").rule_id, w.RULE_K8S_EVENTS)

    def test_the_metadata_accept_changes_nothing_for_events_and_named_reads(self):
        self.assertEqual(
            w.evaluate_k8s("GET", TARGET + "api/v1/events", {"limit": ["500"]}, self.COUNT_ACCEPT).rule_id,
            w.RULE_K8S_EVENTS,
        )
        self.assertEqual(
            w.evaluate_k8s("GET", TARGET + "api/v1/namespaces/default/configmaps/app", {}, self.COUNT_ACCEPT).rule_id,
            w.RULE_K8S_NAMED_GET,
        )
        self.assertEqual(
            w.evaluate_k8s("GET", TARGET + "api/v1/namespaces/default/pods", {"limit": ["1"]}, self.COUNT_ACCEPT).rule_id,
            w.RULE_K8S_PATH,
        )

    def test_the_cluster_projection_keeps_the_node_count_and_drops_the_rest(self):
        relayed = json.loads(w.project_cluster(json.dumps({
            "name": "c", "currentNodeCount": 7,
            "nodePools": [{"name": "default-pool", "config": {"serviceAccount": "sa@proj.iam"}}],
            "masterAuth": {"clusterCaCertificate": "CA", "clientKey": "KEY"},
        }).encode()))
        self.assertEqual(
            relayed,
            {
                "name": "c",
                "currentNodeCount": 7,
                "masterAuth": {"clusterCaCertificate": "CA"},
                "nodePools": [{"name": "default-pool"}],
            },
        )

    def test_a_malformed_target_is_refused(self):
        for rest in ("kagents-dev/us-east4/Fleet_A/api/v1/events", "KAGENTS/us-east4/c/api/v1/events", "a/b/c"):
            with self.subTest(rest=rest):
                self.assertEqual(w.evaluate_k8s("GET", rest, {}).rule_id, w.RULE_K8S_TARGET)

    def test_no_refusal_repeats_caller_text(self):
        for decision in (
            w.evaluate_k8s("GET", TARGET + "api/v1/MARKER", {}),
            w.evaluate_k8s("MARKER", TARGET + "api/v1/events", {}),
            w.evaluate_k8s("GET", TARGET + "api/v1/pods", {"limit": ["MARKER"]}),
            w.evaluate_k8s("GET", TARGET + "api/v1/pods", {"limit": ["1"]}, "MARKER"),
            w.evaluate_gcp("GET", "MARKER.googleapis.com", "MARKER", b"", SUB),
        ):
            with self.subTest(rule=decision.rule_id):
                self.assertNotIn("MARKER", decision.message)
                self.assertRegex(decision.rule_id, r"^[a-z0-9]+(\.[a-z0-9-]+)+$")


ALERTS = "projects/kagents-dev/subscriptions/gke-stockout-alerts-sub"
OTHER = "projects/kagents-dev/subscriptions/second-route-sub"
PLATFORM_SET = frozenset({ALERTS, OTHER})


class PlatformPubsubTest(unittest.TestCase):
    """The platform adapter's relay: the same four calls, on a set of subscriptions."""

    def test_the_four_calls_are_allowed_on_every_listed_subscription(self):
        for sub in (ALERTS, OTHER):
            cases = [
                ("GET", "v1/" + sub, b"", "gcp.pubsub.subscription-get"),
                ("POST", "v1/" + sub + ":pull", json.dumps({"maxMessages": 10}).encode(), "gcp.pubsub.subscription-pull"),
                ("POST", "v1/" + sub + ":acknowledge", json.dumps({"ackIds": ["a"]}).encode(), "gcp.pubsub.subscription-acknowledge"),
                ("POST", "v1/" + sub + ":modifyAckDeadline", json.dumps({"ackIds": ["a"], "ackDeadlineSeconds": 0}).encode(),
                 "gcp.pubsub.subscription-modifyAckDeadline"),
            ]
            for method, path, body, rule in cases:
                with self.subTest(sub=sub, path=path):
                    decision = w.evaluate_pubsub(method, PUBSUB, path, body, PLATFORM_SET)
                    self.assertTrue(decision.allowed, decision)
                    self.assertEqual(decision.rule_id, rule)

    def test_a_subscription_outside_the_set_is_refused(self):
        for other in (SUB, "projects/another-project/subscriptions/gke-stockout-alerts-sub"):
            with self.subTest(other=other):
                decision = w.evaluate_pubsub("POST", PUBSUB, "v1/" + other + ":pull", b"{}", PLATFORM_SET)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.rule_id, w.RULE_PUBSUB_SUBSCRIPTION)

    def test_an_empty_set_refuses_every_pubsub_call(self):
        decision = w.evaluate_pubsub("POST", PUBSUB, "v1/" + ALERTS + ":pull", b"{}", frozenset())
        self.assertEqual(decision.rule_id, w.RULE_PUBSUB_SUBSCRIPTION)

    def test_the_gke_host_and_every_other_host_are_refused(self):
        for host in (w.GKE_HOST, "iamcredentials.googleapis.com", "container.googleapis.com"):
            with self.subTest(host=host):
                decision = w.evaluate_pubsub("GET", host, "v1/projects/p/locations/l/clusters/c", b"", PLATFORM_SET)
                self.assertEqual(decision.rule_id, w.RULE_PUBSUB_ROUTE)

    def test_other_verbs_topics_and_bodies_are_refused_as_for_the_watcher(self):
        for method, path, body, rule in (
            ("POST", "v1/" + ALERTS + ":seek", b"{}", w.RULE_PUBSUB_ROUTE),
            ("DELETE", "v1/" + ALERTS, b"", w.RULE_PUBSUB_METHOD),
            ("POST", "v1/projects/kagents-dev/topics/t:publish", b"{}", w.RULE_PUBSUB_ROUTE),
            ("POST", "v1/" + ALERTS, b"{}", w.RULE_PUBSUB_METHOD),
            ("GET", "v1/" + ALERTS + ":pull", b"", w.RULE_PUBSUB_METHOD),
            ("GET", "v1/" + ALERTS + ":acknowledge", b"", w.RULE_PUBSUB_METHOD),
            ("GET", "v1/" + ALERTS + ":modifyAckDeadline", b"", w.RULE_PUBSUB_METHOD),
            ("POST", "v1/" + ALERTS + ":pull", json.dumps({"maxMessages": "10"}).encode(), w.RULE_PUBSUB_BODY),
            ("POST", "v1/" + ALERTS + ":acknowledge", json.dumps({"ackIds": [1]}).encode(), w.RULE_PUBSUB_BODY),
        ):
            with self.subTest(method=method, path=path):
                decision = w.evaluate_pubsub(method, PUBSUB, path, body, PLATFORM_SET)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.rule_id, rule)

    def test_the_platform_relay_names_itself_and_repeats_no_caller_text(self):
        decision = w.evaluate_pubsub("POST", PUBSUB, "v1/projects/MARKER/subscriptions/MARKER:pull", b"{}", PLATFORM_SET)
        self.assertFalse(decision.allowed)
        self.assertNotIn("MARKER", decision.message)
        self.assertNotIn("watcher", decision.message)

    def test_the_watcher_evaluator_is_unchanged(self):
        decision = w.evaluate_gcp("POST", PUBSUB, "v1/" + ALERTS + ":pull", b"{}", SUB)
        self.assertEqual(decision.rule_id, w.RULE_GCP_SUBSCRIPTION)
        self.assertEqual(decision.message, "The watcher relay reaches only the drift detector's configured subscription.")
        self.assertEqual(w.evaluate_gcp("GET", PUBSUB, "v1/" + SUB, b"", SUB).rule_id, "gcp.watcher.subscription-get")

    def test_upstream_field_masks_match_cluster_projection_and_omit_client_key(self):
        self.assertEqual(
            w.GKE_CLUSTER_UPSTREAM_FIELDS,
            "autopilot,controlPlaneEndpointsConfig,currentNodeCount,endpoint,location,name,status,masterAuth/clusterCaCertificate,nodePools/name",
        )
        self.assertEqual(
            w.WATCHER_ENDPOINT_UPSTREAM_FIELDS,
            "endpoint,controlPlaneEndpointsConfig,masterAuth/clusterCaCertificate",
        )
        self.assertNotIn("nodePools/config", w.GKE_CLUSTER_UPSTREAM_FIELDS)
        self.assertNotIn("clientKey", w.GKE_CLUSTER_UPSTREAM_FIELDS)


class WatcherMonitoringTimeSeriesTest(unittest.TestCase):
    """Unit tests for the watcher's narrow Cloud Monitoring timeSeries rule."""

    PROJECT = "kagents-dev"
    DOMAIN_PROJECT = "example.com:my-proj"
    START = "2026-12-22T18:00:00Z"
    END = "2026-12-22T18:15:00Z"

    @classmethod
    def _path(cls, project=None):
        return f"v3/projects/{project or cls.PROJECT}/timeSeries"

    @classmethod
    def _stage1_filter(cls, project=None, cluster_expr='"fleet-a"'):
        proj = project or cls.PROJECT
        return (
            f'metric.type="{w.MONITORING_METRIC_PENDING_PODS}"'
            f' AND metric.labels.type="user_pod"'
            f' AND metric.labels.reason="unable_to_provision"'
            f' AND resource.type="k8s_entity"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.labels.project_id="{proj}"'
            f' AND resource.labels.cluster_name={cluster_expr}'
        )

    @classmethod
    def _stage2_filter(
        cls,
        project=None,
        location="us-central1",
        cluster="fleet-a",
        entity="Balanced",
    ):
        proj = project or cls.PROJECT
        return (
            f'metric.type="{w.MONITORING_METRIC_FAILED_PROVISIONING}"'
            f' AND resource.type="k8s_entity"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.labels.project_id="{proj}"'
            f' AND resource.labels.location="{location}"'
            f' AND resource.labels.cluster_name="{cluster}"'
            f' AND resource.labels.entity_name="{entity}"'
        )

    @classmethod
    def _stage1_query(cls, *, project=None, cluster_expr='"fleet-a"', start=None, end=None, view="FULL", extra=None):
        pairs = [
            ("filter", cls._stage1_filter(project=project, cluster_expr=cluster_expr)),
            ("interval.startTime", cls.START if start is None else start),
            ("interval.endTime", cls.END if end is None else end),
        ]
        if view is not None:
            pairs.append(("view", view))
        if extra:
            pairs.extend(extra)
        return urllib.parse.urlencode(pairs)

    @classmethod
    def _stage2_query(
        cls,
        *,
        project=None,
        location="us-central1",
        cluster="fleet-a",
        entity="Balanced",
        start=None,
        end=None,
        view="FULL",
        period="86400s",
        aligner="ALIGN_SUM",
        extra=None,
    ):
        pairs = [
            ("filter", cls._stage2_filter(project=project, location=location, cluster=cluster, entity=entity)),
            ("interval.startTime", cls.START if start is None else start),
            ("interval.endTime", cls.END if end is None else end),
        ]
        if view is not None:
            pairs.append(("view", view))
        if period is not None:
            pairs.append(("aggregation.alignmentPeriod", period))
        if aligner is not None:
            pairs.append(("aggregation.perSeriesAligner", aligner))
        if extra:
            pairs.extend(extra)
        return urllib.parse.urlencode(pairs)

    def _eval(self, path=None, query="", method="GET", host=w.MONITORING_HOST, universe_domain=w.DEFAULT_UNIVERSE_DOMAIN):
        return w.evaluate_gcp(
            method,
            host,
            self._path() if path is None else path,
            b"",
            SUB,
            query=query,
            universe_domain=universe_domain,
        )

    def test_stage1_single_cluster_and_one_of_boundaries_are_allowed_and_rebuilt(self):
        # Single cluster, 1-cluster one_of (B=1), 2-cluster one_of with space,
        # and 50-cluster one_of (B=50).
        fifty = ",".join(f'"c-{i}"' for i in range(50))
        for label, expr, expected_clusters in (
            ("single", '"fleet-a"', ("fleet-a",)),
            ("one_of_1", 'one_of("fleet-a")', ("fleet-a",)),
            ("one_of_2_spaced", 'one_of("fleet-a", "fleet-b")', ("fleet-a", "fleet-b")),
            ("one_of_50", f"one_of({fifty})", tuple(f"c-{i}" for i in range(50))),
        ):
            with self.subTest(label=label):
                q = self._stage1_query(cluster_expr=expr, extra=[("pageSize", "1"), ("alt", "json"), ("prettyPrint", "false")])
                decision = self._eval(query=q)
                self.assertTrue(decision.allowed, decision)
                self.assertEqual(decision.rule_id, w.RULE_GCP_MONITORING_TIMESERIES)
                parsed = w.parse_monitoring_timeseries_request(self._path(), q)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed.stage, w.MONITORING_STAGE_PENDING_PODS)
                self.assertEqual(parsed.project, self.PROJECT)
                self.assertEqual(parsed.clusters, expected_clusters)
                self.assertIsNone(parsed.location)
                self.assertIsNone(parsed.entity_name)
                # Canonical rebuild never keeps extra space after comma in one_of.
                if label == "one_of_2_spaced":
                    self.assertIn('one_of%28%22fleet-a%22%2C%22fleet-b%22%29', parsed.rebuilt_query)

    def test_stage1_canonical_rebuild_normalises_clause_and_query_order(self):
        # Reordered filter clauses and reordered query params rebuild to one canonical form.
        reordered_filter = (
            f'resource.labels.cluster_name="fleet-a"'
            f' AND resource.labels.project_id="{self.PROJECT}"'
            f' AND resource.labels.entity_type="ComputeClass"'
            f' AND resource.type="k8s_entity"'
            f' AND metric.labels.reason="unable_to_provision"'
            f' AND metric.labels.type="user_pod"'
            f' AND metric.type="{w.MONITORING_METRIC_PENDING_PODS}"'
        )
        raw_query = urllib.parse.urlencode(
            [
                ("prettyPrint", "true"),
                ("view", "FULL"),
                ("interval.endTime", self.END),
                ("filter", reordered_filter),
                ("interval.startTime", self.START),
            ]
        )
        parsed = w.parse_monitoring_timeseries_request(self._path(), raw_query)
        self.assertIsNotNone(parsed)
        canonical_pairs = urllib.parse.parse_qsl(parsed.rebuilt_query, strict_parsing=True)
        self.assertEqual(
            [k for k, _ in canonical_pairs],
            ["filter", "interval.startTime", "interval.endTime", "view", "prettyPrint"],
        )
        self.assertEqual(canonical_pairs[0][1], self._stage1_filter())

    def test_stage2_valid_locations_and_entity_names_are_allowed(self):
        # Covers regions, standard zones, AI zones, custom-universe locations,
        # built-in Autopilot ComputeClass names (mixed case) and CRD length boundaries (1 and 253).
        for location, entity in (
            ("us-central1", "Balanced"),
            ("us-central1-a", "Scale-Out"),
            ("us-central1-ai1a", "Performance"),
            ("u-us-east1-a", "Accelerator"),
            ("northamerica-northeast1", "a"),
            ("europe-west4-b", "c" * 253),
            ("asia-east1", "gpu_h100.v2-pool"),
        ):
            with self.subTest(location=location, entity=entity[:16]):
                q = self._stage2_query(location=location, entity=entity, extra=[("pageSize", "20000"), ("pageToken", "t" * 2048)])
                decision = self._eval(query=q)
                self.assertTrue(decision.allowed, decision)
                self.assertEqual(decision.rule_id, w.RULE_GCP_MONITORING_TIMESERIES)
                parsed = w.parse_monitoring_timeseries_request(self._path(), q)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed.stage, w.MONITORING_STAGE_FAILED_PROVISIONING)
                self.assertEqual(parsed.location, location)
                self.assertEqual(parsed.entity_name, entity)
                self.assertEqual(parsed.clusters, ("fleet-a",))

    def test_domain_scoped_and_length_boundary_project_ids_are_allowed(self):
        for project in (self.DOMAIN_PROJECT, "a12345", "a" + "0" * 28 + "z"):
            with self.subTest(project=project):
                path = self._path(project=project)
                self.assertTrue(self._eval(path=path, query=self._stage1_query(project=project)).allowed)
                self.assertTrue(self._eval(path=path, query=self._stage2_query(project=project)).allowed)

    def test_page_size_boundaries(self):
        for val, want in (
            ("0", False),
            ("1", True),
            ("20000", True),
            ("20001", False),
            ("-1", False),
            ("+1", False),
            ("01", False),
            ("1.0", False),
            ("", False),
            ("abc", False),
            (" 10", False),
        ):
            with self.subTest(pageSize=val):
                q = self._stage1_query(extra=[("pageSize", val)])
                decision = self._eval(query=q)
                self.assertEqual(decision.allowed, want, decision)
                if not want:
                    self.assertEqual(decision.rule_id, w.RULE_GCP_QUERY)

    def test_one_of_boundaries_and_syntax(self):
        fifty_one = ",".join(f'"c-{i}"' for i in range(51))
        for expr in (
            "one_of()",
            f"one_of({fifty_one})",
            'one_of("fleet-a",)',
            'one_of(,"fleet-a")',
            'one_of("fleet-a",  "fleet-b")',
            'one_of(("fleet-a"))',
            'one_of(fleet-a)',
            'one_of("Fleet-A")',
        ):
            with self.subTest(expr=expr[:32]):
                decision = self._eval(query=self._stage1_query(cluster_expr=expr))
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.rule_id, w.RULE_GCP_QUERY)

    def test_page_token_and_entity_name_boundaries(self):
        for token, want in (
            ("", False),
            ("a", True),
            ("a" * 2048, True),
            ("a" * 2049, False),
            ("tok en", False),
            ("tok\nen", False),
            ("tok;en", False),
        ):
            with self.subTest(pageToken=len(token)):
                decision = self._eval(query=self._stage1_query(extra=[("pageToken", token)]))
                self.assertEqual(decision.allowed, want, decision)
        for entity, want in (
            ("", False),
            ("a", True),
            ("a" * 253, True),
            ("a" * 254, False),
            (".", False),
            ("..", False),
            ("has space", False),
            ("has/slash", False),
            ('has"quote', False),
        ):
            with self.subTest(entity=entity[:16]):
                decision = self._eval(query=self._stage2_query(entity=entity))
                self.assertEqual(decision.allowed, want, decision)

    def test_timestamp_boundaries_and_ordering(self):
        for start, end, want in (
            ("2026-12-22T18:00:00Z", "2026-12-22T18:00:00Z", True),
            ("2026-12-22T18:00:00.1Z", "2026-12-22T18:00:00.123456789Z", True),
            ("2026-12-22T18:00:00.000000002Z", "2026-12-22T18:00:00.000000001Z", False),
            ("2026-12-22T18:15:01Z", "2026-12-22T18:15:00Z", False),
            ("2026-12-22T18:00:00.1234567890Z", "2026-12-22T18:15:00Z", False),
            ("2026-12-22T18:00:00.Z", "2026-12-22T18:15:00Z", False),
            ("2026-12-22T18:00:00+00:00", "2026-12-22T18:15:00Z", False),
            ("2026-02-29T00:00:00Z", "2026-03-01T00:00:00Z", False),
        ):
            with self.subTest(start=start, end=end):
                decision = self._eval(query=self._stage1_query(start=start, end=end))
                self.assertEqual(decision.allowed, want, decision)

    def test_duplicate_keys_semicolons_and_malformed_query_encoding_are_refused(self):
        base = self._stage1_query()
        stage2 = self._stage2_query()
        bad_queries = (
            "",
            base + "&filter=" + urllib.parse.quote(self._stage1_filter()),
            base + "&pageSize=1&pageSize=2",
            base + "&view=FULL",
            base + "&alt=json&alt=json",
            base + "&prettyPrint=false&prettyPrint=true",
            stage2 + "&aggregation.alignmentPeriod=86400s",
            # Percent-encoded key name must not slip past allowlist or dedup.
            base.replace("filter=", "%66ilter=", 1),
            base + "&%66ilter=" + urllib.parse.quote(self._stage1_filter()),
            # Raw and percent-encoded semicolons (upper and lower hex).
            base + ";alt=json",
            base + "&pageToken=abc%3Bdef",
            base + "&pageToken=abc%3bdef",
            base + "&alt=json%3B",
            # Empty segments, bare keys, broken percent escapes, bad UTF-8.
            "&" + base,
            base + "&",
            base.replace("&", "&&", 1),
            base + "&pageToken",
            base + "&pageToken=abc%zz",
            base + "&pageToken=abc%2",
            base + "&pageToken=abc%",
            base + "&pageToken=%ff",
        )
        for query in bad_queries:
            with self.subTest(query=query[:48]):
                decision = self._eval(query=query)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.rule_id, w.RULE_GCP_QUERY)

    def test_stage1_and_stage2_query_keys_cannot_cross_contaminate(self):
        for label, query in (
            ("stage1_alignmentPeriod", self._stage1_query(extra=[("aggregation.alignmentPeriod", "86400s")])),
            ("stage1_perSeriesAligner", self._stage1_query(extra=[("aggregation.perSeriesAligner", "ALIGN_SUM")])),
            ("stage1_crossSeriesReducer", self._stage1_query(extra=[("aggregation.crossSeriesReducer", "REDUCE_SUM")])),
            ("stage1_groupByFields", self._stage1_query(extra=[("aggregation.groupByFields", "resource.labels.cluster_name")])),
            ("stage1_secondaryAgg", self._stage1_query(extra=[("secondaryAggregation.alignmentPeriod", "60s")])),
            ("stage1_orderBy", self._stage1_query(extra=[("orderBy", "interval.startTime")])),
            ("stage1_missing_view", self._stage1_query(view=None)),
            ("stage1_headers_view", self._stage1_query(view="HEADERS")),
            ("stage1_bad_alt", self._stage1_query(extra=[("alt", "media")])),
            ("stage1_bad_prettyPrint", self._stage1_query(extra=[("prettyPrint", "1")])),
            ("stage2_missing_period", self._stage2_query(period=None)),
            ("stage2_missing_aligner", self._stage2_query(aligner=None)),
            ("stage2_wrong_period_86399s", self._stage2_query(period="86399s")),
            ("stage2_wrong_period_86401s", self._stage2_query(period="86401s")),
            ("stage2_wrong_aligner", self._stage2_query(aligner="ALIGN_DELTA")),
            ("stage2_crossSeriesReducer", self._stage2_query(extra=[("aggregation.crossSeriesReducer", "REDUCE_SUM")])),
            ("stage2_groupByFields", self._stage2_query(extra=[("aggregation.groupByFields", "resource.labels.cluster_name")])),
            ("stage2_secondaryAgg", self._stage2_query(extra=[("secondaryAggregation.perSeriesAligner", "ALIGN_SUM")])),
        ):
            with self.subTest(case=label):
                decision = self._eval(query=query)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.rule_id, w.RULE_GCP_QUERY)

    def test_filter_injection_and_mismatch_variants_are_refused(self):
        s1 = self._stage1_filter()
        s2 = self._stage2_filter()
        bad_stage1_filters = (
            s1.replace(f'project_id="{self.PROJECT}"', 'project_id="other-proj"'),
            s1.replace('cluster_name="fleet-a"', 'cluster_name="fleet-a" OR resource.labels.cluster_name="fleet-b"'),
            s1.replace('metric.type=', 'NOT metric.type='),
            s1.replace('cluster_name="fleet-a"', 'cluster_name!="fleet-a"'),
            s1.replace('cluster_name="fleet-a"', 'cluster_name=~".*"'),
            f"({s1})",
            s1 + ' -- comment',
            s1 + ' # comment',
            s1 + ' /* comment */',
            s1.replace(" AND ", " and ", 1),
            s1.replace("=", " = ", 1),
            s1.replace('resource.labels.project_id', 'resource.label.project_id'),
            s1 + ' AND resource.labels.location="us-central1"',
            s1 + ' AND resource.labels.entity_name="Balanced"',
            s1 + ' AND metric.labels.type="user_pod"',
            s1.replace(' AND metric.labels.reason="unable_to_provision"', ""),
            s1.replace('user_pod', 'system_pod'),
            s1.replace('unable_to_provision', 'no_action_taken'),
            s1.replace('k8s_entity', 'k8s_pod'),
            s1.replace('ComputeClass', 'CustomCompute'),
            s1.replace(w.MONITORING_METRIC_PENDING_PODS, "kubernetes.io/container/cpu/core_usage_time"),
        )
        for bad_filter in bad_stage1_filters:
            with self.subTest(stage=1, bad_filter=bad_filter[:48]):
                q = urllib.parse.urlencode(
                    [("filter", bad_filter), ("interval.startTime", self.START), ("interval.endTime", self.END), ("view", "FULL")]
                )
                self.assertEqual(self._eval(query=q).rule_id, w.RULE_GCP_QUERY)

        bad_stage2_filters = (
            s2.replace(f'project_id="{self.PROJECT}"', 'project_id="other-proj"'),
            s2.replace('cluster_name="fleet-a"', 'cluster_name=one_of("fleet-a","fleet-b")'),
            s2 + ' AND metric.labels.type="user_pod"',
            s2.replace(' AND resource.labels.entity_name="Balanced"', ""),
            s2.replace('k8s_entity', 'k8s_pod'),
            s2.replace('ComputeClass', 'CustomCompute'),
            s2.replace('location="us-central1"', 'location="US-CENTRAL1"'),
            s2.replace('location="us-central1"', 'location="a"'),
            s2.replace('location="us-central1"', 'location="' + "a" * 64 + '"'),
        )
        for bad_filter in bad_stage2_filters:
            with self.subTest(stage=2, bad_filter=bad_filter[:48]):
                q = urllib.parse.urlencode(
                    [
                        ("filter", bad_filter),
                        ("interval.startTime", self.START),
                        ("interval.endTime", self.END),
                        ("view", "FULL"),
                        ("aggregation.alignmentPeriod", "86400s"),
                        ("aggregation.perSeriesAligner", "ALIGN_SUM"),
                    ]
                )
                self.assertEqual(self._eval(query=q).rule_id, w.RULE_GCP_QUERY)

    def test_methods_paths_project_numbers_and_universe_domains(self):
        q = self._stage1_query()
        for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD"):
            with self.subTest(method=method):
                self.assertEqual(self._eval(method=method, query=q).rule_id, w.RULE_GCP_METHOD)
        for path in (
            "v3/projects/123456789012/timeSeries",
            "v3/projects/a1234/timeSeries",
            "v3/projects/" + "a" + "0" * 29 + "z/timeSeries",
            "v3/projects/Kagents-Dev/timeSeries",
            f"v3/projects/{self.PROJECT}/timeSeries:query",
            f"v3/projects/{self.PROJECT}/alertPolicies",
            f"v3/projects/{self.PROJECT}/metricDescriptors",
            f"v3/projects/{self.PROJECT}/timeSeries/extra",
            f"v3/projects/{self.PROJECT}/timeSeries/",
            f"/v3/projects/{self.PROJECT}/timeSeries",
            f"v3/projects/{self.PROJECT}/timeSeries\n",
            f"v3/projects/{self.PROJECT}%2Fother/timeSeries",
            "v3/projects/../timeSeries",
            f"v1/projects/{self.PROJECT}/timeSeries",
        ):
            with self.subTest(path=path):
                self.assertEqual(self._eval(path=path, query=q).rule_id, w.RULE_GCP_ROUTE)

        custom = "universe.example.test"
        self.assertEqual(
            self._eval(host=w.monitoring_host(custom), query=q, universe_domain=custom).rule_id,
            w.RULE_GCP_MONITORING_TIMESERIES,
        )
        self.assertEqual(
            self._eval(host=w.MONITORING_HOST, query=q, universe_domain=custom).rule_id,
            w.RULE_GCP_ROUTE,
        )
        self.assertEqual(
            self._eval(host=w.MONITORING_HOST, query=q, universe_domain="mtls.googleapis.com").rule_id,
            w.RULE_GCP_ROUTE,
        )
        # Platform Pub/Sub relay never reaches Monitoring.
        self.assertEqual(
            w.evaluate_pubsub("GET", w.MONITORING_HOST, self._path(), b"", PLATFORM_SET).rule_id,
            w.RULE_PUBSUB_ROUTE,
        )

    def test_monitoring_refusals_repeat_no_caller_text(self):
        for decision in (
            self._eval(method="POST", path="v3/projects/MARKER/timeSeries", query="filter=MARKER"),
            self._eval(path="v3/projects/MARKER/alertPolicies", query="filter=MARKER"),
            self._eval(query="filter=MARKER"),
        ):
            with self.subTest(rule=decision.rule_id):
                self.assertNotIn("MARKER", decision.message)
                self.assertRegex(decision.rule_id, r"^[a-z0-9]+(\.[a-z0-9-]+)+$")

    def test_filter_monitoring_timeseries_drops_foreign_blocked_malformed_and_execution_errors(self):
        keep = {
            "resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "location": "us-central1", "cluster_name": "fleet-a"}},
            "points": [{"value": {"int64Value": "3"}}],
        }
        blocked = {
            "resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "location": "us-central1", "cluster_name": "fleet-b"}},
        }
        foreign = {
            "resource": {"type": "k8s_entity", "labels": {"project_id": "other-proj", "location": "us-central1", "cluster_name": "fleet-a"}},
        }
        missing_location = {"resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "cluster_name": "fleet-a"}}}
        missing_cluster = {"resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "location": "us-central1"}}}
        empty_location = {"resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "location": "", "cluster_name": "fleet-a"}}}
        empty_cluster = {"resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "location": "us-central1", "cluster_name": ""}}}
        non_string_location = {"resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "location": 1, "cluster_name": "fleet-a"}}}
        non_string_cluster = {"resource": {"type": "k8s_entity", "labels": {"project_id": self.PROJECT, "location": "us-central1", "cluster_name": 1}}}
        raw = json.dumps(
            {
                "timeSeries": [
                    keep,
                    blocked,
                    foreign,
                    missing_location,
                    missing_cluster,
                    empty_location,
                    empty_cluster,
                    non_string_location,
                    non_string_cluster,
                    {"resource": "bad"},
                ],
                "nextPageToken": "next-1",
                "unit": "1",
                "executionErrors": [],
                "unexpected": True,
            }
        ).encode("utf-8")
        out = w.filter_monitoring_timeseries(raw, self.PROJECT, lambda _p, _l, c: c == "fleet-b")
        self.assertIsNotNone(out)
        self.assertEqual(json.loads(out), {"timeSeries": [keep], "nextPageToken": "next-1", "unit": "1"})

        # Empty object, empty timeSeries list, absent executionErrors, empty [] and null executionErrors pass cleanly.
        for clean_payload, expected_doc in (
            ({}, {}),
            ({"timeSeries": []}, {"timeSeries": []}),
            ({"timeSeries": [keep]}, {"timeSeries": [keep]}),
            ({"timeSeries": [keep], "executionErrors": []}, {"timeSeries": [keep]}),
            ({"timeSeries": [keep], "executionErrors": None}, {"timeSeries": [keep]}),
        ):
            with self.subTest(clean=clean_payload):
                res = w.filter_monitoring_timeseries(
                    json.dumps(clean_payload).encode("utf-8"), self.PROJECT, lambda *_: False
                )
                self.assertIsNotNone(res)
                parsed_res = json.loads(res)
                self.assertEqual(parsed_res, expected_doc)
                self.assertNotIn("executionErrors", parsed_res)

        # Non-empty or malformed executionErrors raises MonitoringExecutionErrors with zero upstream text.
        for bad_exec_errors in (
            [{"code": 13, "message": "secret-metrics-scope-project"}],
            [{}],
            [None],
            {"code": 13, "message": "secret-metrics-scope-project"},
            "secret-metrics-scope-project",
            1,
            True,
            {},
            "",
            0,
            False,
        ):
            for series_field in ([], [keep]):
                with self.subTest(execution_errors=bad_exec_errors, has_series=bool(series_field)):
                    partial = json.dumps(
                        {"timeSeries": series_field, "executionErrors": bad_exec_errors}
                    ).encode("utf-8")
                    with self.assertRaises(w.MonitoringExecutionErrors) as exc_ctx:
                        w.filter_monitoring_timeseries(partial, self.PROJECT, lambda *_: False)
                    self.assertNotIn("secret-metrics-scope-project", str(exc_ctx.exception))

        # Malformed JSON or wrong types return None (-> 502).
        for bad in (b"\xff", b"not json", b"[]", b'"x"', b"null", b'{"timeSeries":"bad"}', b'{"timeSeries":null}', b'{"timeSeries":["bad"]}'):
            with self.subTest(bad=bad):
                self.assertIsNone(w.filter_monitoring_timeseries(bad, self.PROJECT, lambda *_: False))

        # Unreadable scope/hold exception propagates fail-closed.
        class Unreadable(RuntimeError):
            pass

        def fail(*_args):
            raise Unreadable("scope unreadable")

        with self.assertRaises(Unreadable):
            w.filter_monitoring_timeseries(json.dumps({"timeSeries": [keep]}).encode(), self.PROJECT, fail)


if __name__ == "__main__":
    unittest.main()
