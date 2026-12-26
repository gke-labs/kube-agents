"""The profile role on the Cloud API relay: the holds of the grant.

docs/designs/profile-broker-surface.md gives a profile caller the Monitoring,
Trace and Logging entries of the relay. These tests hold the checks
that the broker makes for such a caller
(credential_proxy.profile_api_relay_refusal): the listed entries and no other,
a task credential with a target, the project of the task named by its ID, no
query key that can name another project, a target that is not excluded or
held. While the install excludes a cluster, no Trace read and no Monitoring
read passes but an anchored timeSeries read and the metric descriptors, each
with its answer cut.
They also hold the log rule in the relay's body step
(CredentialProxyHandler._api_relay_body): a profile caller's Logging filter
gets the clause that leaves out the container logs of the profile namespace
and of the platform namespace, and a filter that can't take it is refused.
That step also refuses the read, with a scope rule, when the broker can't
read the scope file.
Two tests hold the task keys on the relay's audit record: each record of a
profile task has them, and a caller with no task gets none.
The last tests hold the answer: for a caller of REDACTED_OUTPUT_ROLES the
handler relays a body of the JSON type alone, passes it through
redact_reply_body and sends its own `Content-Type` with it, and the shell
role gets the upstream's type and bytes.
Two tests join the client and the handler: a read that the `ApiSession` of a
profile worker sends, with the task credential file of the worker, is
forwarded for each entry of the set, and the same read with no task
credential file is refused.
Each test runs on the shipped route table, which admits the profile role on
the relay.
"""

from __future__ import annotations

import email.message
import gzip
import http.client
import io
import json
import logging
import os
import string
import tempfile
import threading
import types
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from unittest import mock

import api_policy
import credential_proxy
import credential_proxy_client
import instance_metadata
import monitoring_exclusion
import scope_exclude
import task_confinement
import task_credential
from credential_proxy import CredentialProxyHandler, Policy
from credential_proxy_client import ClusterTarget
from test_credential_proxy_profile import (
    CLAIMS_ONLY, DOC, POD, POD_UID, PROFILE_SA, SCHEDULED, TARGET, VALID, expected_task_keys, task_keys_of,
)

OTHER_CLUSTER = ClusterTarget(project=TARGET.project, location=TARGET.location, cluster="cluster-b")
OTHER_PROJECT = "proj-b"
PROJECT_NUMBER = "123456789012"
TRACE_ID = "0123456789abcdef0123456789abcdef"
MONITORING_HOST = "monitoring.googleapis.com"
TRACE_HOST = "cloudtrace.googleapis.com"
LOGGING_HOST = "logging.googleapis.com"
GKE_HOST = "container.googleapis.com"
LOGGING_PATH = "v2/entries:list"
PLATFORM_NAMESPACE = "kubeagents-system"
# PROFILE_SA is a ServiceAccount of the namespace kubeagents-profiles.
NAMESPACE_CLAUSE = (
    'NOT (resource.type="k8s_container" AND '
    'resource.labels.namespace_name=~"^(kubeagents-profiles|kubeagents-system)$")'
)
OTHER_CLUSTER_CLAUSE = (
    'NOT resource.labels.cluster_name=~"^(cluster-b)$"'
    ' AND NOT labels."compute.googleapis.com/resource_name"=~"^gk[e3]-(cluster-b-)" AND NOT protoPayload.resourceName=~"/(instances|disks|instanceGroupManagers|instanceGroups|instanceTemplates|firewalls|addresses|forwardingRules)/gk[e3]-(cluster-b-)"'
)
CALLER_FILTER = "severity>=ERROR"
# Every caller's Logging read also leaves out Compute Engine audit entries
# other than the kept methods (instance_metadata), ANDed on last.
INSERTS = instance_metadata.COMPUTE_AUDIT_CLAUSE


ANCHORED_QUERY = urllib.parse.urlencode(
    [
        (
            "filter",
            'metric.type="kubernetes.io/container/cpu/core_usage_time" AND resource.type="k8s_container"'
            f' AND resource.labels.project_id="{TARGET.project}" AND resource.labels.location="{TARGET.location}"'
            f' AND resource.labels.cluster_name="{TARGET.cluster}"',
        ),
        ("aggregation.crossSeriesReducer", "REDUCE_SUM"),
        ("aggregation.groupByFields", "resource.labels.project_id"),
        ("aggregation.groupByFields", "resource.labels.location"),
        ("aggregation.groupByFields", "resource.labels.cluster_name"),
    ],
    quote_via=urllib.parse.quote,
)


def series_of(target: ClusterTarget) -> dict:
    """A timeSeries entry whose resource labels name ``target``."""
    return {
        "resource": {
            "type": "k8s_container",
            "labels": {"project_id": target.project, "location": target.location, "cluster_name": target.cluster},
        },
        "points": [{"value": {"int64Value": "1"}}],
    }


def get_paths(project: str) -> dict[str, tuple[str, str]]:
    """The GET entries of the profile set: rule id -> (host, path)."""
    return {
        "gcp.api.monitoring.timeseries-list": (MONITORING_HOST, f"v3/projects/{project}/timeSeries"),
        "gcp.api.monitoring.metricdescriptors-list": (MONITORING_HOST, f"v3/projects/{project}/metricDescriptors"),
        "gcp.api.monitoring.promql-read": (
            MONITORING_HOST, f"v1/projects/{project}/location/global/prometheus/api/v1/query",
        ),
        "gcp.api.cloudtrace.traces-list": (TRACE_HOST, f"v1/projects/{project}/traces"),
        "gcp.api.cloudtrace.traces-get": (TRACE_HOST, f"v1/projects/{project}/traces/{TRACE_ID}"),
    }


def gke_paths(project: str) -> dict[str, str]:
    return {
        api_policy.GKE_CLUSTER_LIST_RULE: f"v1/projects/{project}/locations/-/clusters",
        api_policy.GKE_CLUSTER_GET_RULE: f"v1/projects/{project}/locations/{TARGET.location}/clusters/{TARGET.cluster}",
    }


def exclusions_for(test: unittest.TestCase, excluded=(), held=(), hold_all=False, reason=""):
    """A real scope_exclude.Exclusions over a scope file and a hold file of this test."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)

    def refs(targets):
        return [
            dict(zip(scope_exclude.CLUSTER_REF_KEYS, (t.project, t.location, t.cluster))) for t in targets
        ]

    scope_path = os.path.join(folder.name, "scope.json")
    hold_path = os.path.join(folder.name, "hold.json")
    with open(scope_path, "w", encoding="utf-8") as stream:
        json.dump({scope_exclude.EXCLUDE_KEY: {scope_exclude.CLUSTERS_KEY: refs(excluded)}}, stream)
    with open(hold_path, "w", encoding="utf-8") as stream:
        json.dump(
            {
                scope_exclude.HOLD_ALL_KEY: hold_all,
                scope_exclude.HOLD_REASON_KEY: reason,
                scope_exclude.CLUSTERS_KEY: refs(held),
            },
            stream,
        )
    return scope_exclude.Exclusions(path=lambda: scope_path, holds=scope_exclude.Holds(path=lambda: hold_path))


def profile_principal(target=TARGET):
    return credential_proxy.Principal(
        workload=PROFILE_SA, role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid=POD_UID,
        task=object() if target is not None else None, task_target=target,
    )


class ProfileApiRelaySetTest(unittest.TestCase):
    """The set of entries, and the check that runs at import."""

    def test_the_set_is_an_explicit_list_of_entries_of_the_table(self):
        # Spelled here, not the table without two entries: a route that a later
        # change adds to the relay is not a grant to the profile role.
        self.assertEqual(
            {
                "gcp.api.monitoring.timeseries-list",
                "gcp.api.monitoring.metricdescriptors-list",
                "gcp.api.monitoring.promql-read",
                "gcp.api.logging.entries-list",
                "gcp.api.cloudtrace.traces-list",
                "gcp.api.cloudtrace.traces-get",
            },
            credential_proxy.PROFILE_API_RELAY_RULES,
        )
        table = {route.rule_id for route in api_policy.API_READ_ROUTES}
        self.assertLessEqual(credential_proxy.PROFILE_API_RELAY_RULES, table)
        self.assertFalse(
            {api_policy.GKE_CLUSTER_LIST_RULE, api_policy.GKE_CLUSTER_GET_RULE} & credential_proxy.PROFILE_API_RELAY_RULES
        )

    def test_a_rule_that_the_table_does_not_have_is_refused_at_import(self):
        with self.assertRaisesRegex(ValueError, "does not have"):
            credential_proxy._validate_profile_api_relay_rules(
                credential_proxy.PROFILE_API_RELAY_RULES | {"gcp.api.monitoring.renamed"},
                api_policy.API_READ_ROUTES,
            )

    def test_a_cluster_rule_in_the_set_is_refused_at_import(self):
        for rule in (api_policy.GKE_CLUSTER_LIST_RULE, api_policy.GKE_CLUSTER_GET_RULE):
            with self.subTest(rule=rule), self.assertRaisesRegex(ValueError, "GKE cluster rule"):
                credential_proxy._validate_profile_api_relay_rules(
                    credential_proxy.PROFILE_API_RELAY_RULES | {rule}, api_policy.API_READ_ROUTES,
                )


class ProfileApiRelayRefusalTest(unittest.TestCase):
    """profile_api_relay_refusal, one input class for each test."""

    def refusal(self, rule_id, path, resource=None, principal=None, exclusions=None, query=""):
        return credential_proxy.profile_api_relay_refusal(
            profile_principal() if principal is None else principal,
            rule_id, path, query, resource,
            exclusions_for(self) if exclusions is None else exclusions,
        )

    def each_read(self, project=TARGET.project):
        """(rule id, path, resource) for each entry of the set on ``project``."""
        for rule_id, (_, path) in get_paths(project).items():
            yield rule_id, path, None
        yield api_policy.LOGGING_ENTRIES_LIST_RULE, LOGGING_PATH, f"projects/{project}"

    def test_each_entry_of_the_set_passes_on_the_project_of_the_task(self):
        seen = set()
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                self.assertIsNone(self.refusal(rule_id, path, resource))
                seen.add(rule_id)
        self.assertEqual(credential_proxy.PROFILE_API_RELAY_RULES, seen)

    def test_another_role_passes_each_entry_and_each_project(self):
        cases = list(self.each_read(OTHER_PROJECT)) + [
            (rule, path, None) for rule, path in gke_paths(OTHER_PROJECT).items()
        ]
        for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION, ""):
            principal = credential_proxy.Principal(workload="system:serviceaccount:ns:other", role=role)
            for rule_id, path, resource in cases:
                with self.subTest(role=role, rule=rule_id):
                    self.assertIsNone(self.refusal(rule_id, path, resource, principal=principal))
        rule_id, path, resource = cases[0]
        self.assertIsNone(
            credential_proxy.profile_api_relay_refusal(None, rule_id, path, "", resource, exclusions_for(self)),
            "a request with no principal is not a profile caller",
        )

    def test_a_project_task_gets_no_relay_read(self):
        # #6667: what the relay grants a project target is the broker-surface
        # design's to decide (profile-reads-with-no-cluster.md row 16), so
        # until it does, each entry of the set is refused, on the task's own
        # project too.
        principal = profile_principal(target=task_confinement.ProjectTarget(TARGET.project))
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_PROJECT_TASK),
                    self.refusal(rule_id, path, resource, principal=principal),
                )

    def test_the_two_cluster_entries_are_refused(self):
        for rule_id, path in gke_paths(TARGET.project).items():
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    (credential_proxy.RULE_PROFILE_API_RELAY_ENTRY, credential_proxy.PROFILE_API_RELAY_ENTRY_REFUSED),
                    self.refusal(rule_id, path),
                )

    def test_a_rule_that_is_not_in_the_set_is_refused(self):
        self.assertEqual(
            credential_proxy.RULE_PROFILE_API_RELAY_ENTRY,
            self.refusal("gcp.api.some.new-entry", f"v1/projects/{TARGET.project}/things")[0],
        )

    def test_a_caller_with_no_task_target_reaches_no_entry(self):
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_NO_TASK),
                    self.refusal(rule_id, path, resource, principal=profile_principal(target=None)),
                )

    def test_a_report_credential_reaches_no_entry(self):
        # A report credential fills `task` and leaves `task_target` None.
        principal = credential_proxy.Principal(
            workload=PROFILE_SA, role=credential_proxy.CALLER_ROLE_PROFILE, task=object(), task_target=None,
        )
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    task_confinement.RULE_TASK_TARGET, self.refusal(rule_id, path, resource, principal=principal)[0],
                )

    def test_another_project_is_refused(self):
        for rule_id, path, resource in self.each_read(OTHER_PROJECT):
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_OTHER_PROJECT),
                    self.refusal(rule_id, path, resource),
                )

    def test_a_project_number_is_refused(self):
        for rule_id, path, resource in self.each_read(PROJECT_NUMBER):
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_PROJECT_NUMBER),
                    self.refusal(rule_id, path, resource),
                )

    def test_a_task_whose_project_is_all_digits_gets_no_read_and_its_own_message(self):
        # Such a task does not pass by equality, and the message does not send
        # the caller to a read that the next check refuses.
        principal = profile_principal(
            target=ClusterTarget(project=PROJECT_NUMBER, location=TARGET.location, cluster=TARGET.cluster),
        )
        for project in (PROJECT_NUMBER, TARGET.project):
            for rule_id, path, resource in self.each_read(project):
                with self.subTest(project=project, rule=rule_id):
                    self.assertEqual(
                        (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_TASK_PROJECT_NUMBER),
                        self.refusal(rule_id, path, resource, principal=principal),
                    )

    def test_a_query_key_that_can_name_another_project_is_refused(self):
        refused = (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_QUERY_KEY)
        for rule_id, (_, path) in get_paths(TARGET.project).items():
            for key in (
                "name", "parent", "projectId", "project_id", "userProject", "user_project",
                # Each key is held bare and with a leading `$`.
                "$name", "$parent", "$projectId", "$project_id", "$userProject", "$user_project",
            ):
                for query in (
                    f"{key}=projects/{OTHER_PROJECT}", f"pageSize=5&{key}={OTHER_PROJECT}", f"{key}={OTHER_PROJECT}&view=FULL",
                    key, f"&&{key}=", f"pageSize=5;{key}={OTHER_PROJECT}", f"{key.upper()}={OTHER_PROJECT}",
                    # Leading byte order marks are not a part of the key (api_relay_query_key).
                    f"%EF%BB%BF{key}={OTHER_PROJECT}", f"pageSize=5;%EF%BB%BF%EF%BB%BF{key.upper()}",
                ):
                    with self.subTest(rule=rule_id, query=query):
                        self.assertEqual(refused, self.refusal(rule_id, path, query=query))
            # A percent-escape in the key is read as the upstream reads it.
            for query in (f"%24userProject={OTHER_PROJECT}", "n%61me=projects/x", "pa%72ent=projects/x"):
                with self.subTest(rule=rule_id, query=query):
                    self.assertEqual(refused, self.refusal(rule_id, path, query=query))

    def test_the_keys_of_a_read_itself_pass(self):
        queries = (
            "", "filter=metric.type%3D%22a%22&interval.endTime=2026-01-01T00%3A00%3A00Z&pageSize=5",
            # A value or a longer key that holds a refused word is not that key.
            "filter=name%3Dparent", "displayName=a&names=b&parentId=c&view=FULL", "query=up%7Bname%3D%22a%22%7D",
            # Each character of the form, also under an escape, and a key with no value.
            "interval.endTime=2026-01-01T00%3A00%3A00Z&aggregation.groupByFields=a&$alt=json&%24.xgafv=2",
            "match[]=up&match%5B%5D=up&page-size=5&page_token=a&prettyPrint",
            # An empty piece has no key.
            "pageSize=5&&view=FULL", "pageSize=5&", ";pageSize=5;",
        )
        for rule_id, (_, path) in get_paths(TARGET.project).items():
            for query in queries:
                with self.subTest(rule=rule_id, query=query):
                    self.assertIsNone(self.refusal(rule_id, path, query=query))

    def test_a_query_key_in_another_form_is_refused(self):
        refused = (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_QUERY_KEY_FORM_REFUSED)
        queries = (
            # A byte that is no UTF-8 text, a NUL, a space, a `+`, a zero width character.
            "name%FF=projects/x", "%FFname=projects/x", "name%00=projects/x", "%00name=projects/x",
            "%20name=projects/x", "name%20=projects/x", "+name=projects/x", "name+=projects/x",
            "%E2%80%8Bname=projects/x", "name%E2%80%8B=projects/x", "na%E2%80%8Bme=projects/x",
            # The same for a key that is not in the list.
            "page%20Size=5", "pageSize%00=5", "view%E2%80%8B=FULL", "pageSize=5&filter%FF=a", "pageSize=5;+view=FULL",
            # A byte order mark is not in the form: in front of a key that is not in the list, inside and behind a key.
            "%EF%BB%BFdisplayName=a", "displayName=a&%EF%BB%BFnames=b", "na%EF%BB%BFme=projects/x",
            "name%EF%BB%BF=projects/x",
            # Other characters, a second encode, and a piece with a value and no key.
            "page%2FSize=5", "page%3ASize=5", "page%2CSize=5", "page%7ESize=5", "%25EF%25BB%25BFname=projects/x",
            "n%2561me=projects/x", "=projects/x", "pageSize=5&=a", "%3Dname=projects/x", "%C3%B1ame=projects/x",
            # A raw `;` separates keys, so the text behind one in a value is a key.
            "filter=a;b%20c", "filter=a;b%20c=d&pageSize=5",
        )
        for rule_id, (_, path) in get_paths(TARGET.project).items():
            for query in queries:
                with self.subTest(rule=rule_id, query=query):
                    self.assertEqual(refused, self.refusal(rule_id, path, query=query))

    def test_the_form_has_each_character_of_its_set_and_no_other(self):
        form = credential_proxy.PROFILE_API_RELAY_QUERY_KEY_FORM
        admitted = {chr(code) for code in range(0x250) if form.fullmatch(chr(code))}
        self.assertEqual(set(string.ascii_letters + string.digits + "_.$[]-"), admitted)
        for key in ("", "a b", "a\nb", "ab\n", "\ufeffab", "ab\u200b"):
            with self.subTest(key=key):
                self.assertIsNone(form.fullmatch(key))

    def test_the_message_names_each_refused_key(self):
        self.assertEqual(
            {spelling for key in credential_proxy.PROFILE_API_RELAY_REFUSED_QUERY_KEY_NAMES for spelling in (key, f"${key}")},
            set(credential_proxy.PROFILE_API_RELAY_REFUSED_QUERY_KEYS),
        )
        names = ", ".join(sorted(credential_proxy.PROFILE_API_RELAY_REFUSED_QUERY_KEY_NAMES))
        self.assertIn(f"(one of {names}, bare or with a leading $,", credential_proxy.PROFILE_API_RELAY_QUERY_KEY)

    def test_the_check_and_the_strip_list_read_a_key_the_same_way(self):
        # A key that the strip list sees under an escape is a key for the check too.
        for pair, key in (
            ("k%65y=1", "key"), ("a+b=1", "a b"), ("name", "name"), ("=x", ""),
            ("%EF%BB%BFname=1", "name"), ("%EF%BB%BF%ef%bb%bfk%65y", "key"), ("%EF%BB%BF=x", ""),
            # Only a byte order mark, only in front, and after one decode.
            ("a%EF%BB%BFb=1", "a\ufeffb"), ("ab%EF%BB%BF", "ab\ufeff"), ("+b=1", " b"),
            ("%E2%80%8Bb", "\u200bb"), ("%25EF%25BB%25BFb", "%EF%BB%BFb"),
        ):
            self.assertEqual(key, credential_proxy.api_relay_query_key(pair))
        self.assertEqual("pageSize=5", credential_proxy.strip_credential_query_keys("k%65y=1&pageSize=5"))
        self.assertEqual("pageSize=5", credential_proxy.strip_credential_query_keys("%EF%BB%BFk%65y=1&pageSize=5"))

    def test_another_role_keeps_each_query_key(self):
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:other", role=credential_proxy.CALLER_ROLE_SHELL,
        )
        for rule_id, (_, path) in get_paths(OTHER_PROJECT).items():
            for query in ("name=projects/x", "$name=projects/x", "page%20Size=5", "=a"):
                with self.subTest(rule=rule_id, query=query):
                    self.assertIsNone(self.refusal(rule_id, path, principal=principal, query=query))

    def test_a_read_whose_project_the_broker_cannot_read_is_refused(self):
        for resource in (None, "", "folders/123", "projects/", "projects"):
            with self.subTest(resource=resource):
                self.assertEqual(
                    (task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_NO_PROJECT),
                    self.refusal(api_policy.LOGGING_ENTRIES_LIST_RULE, LOGGING_PATH, resource),
                )
        self.assertEqual(
            credential_proxy.PROFILE_API_RELAY_NO_PROJECT,
            self.refusal("gcp.api.monitoring.timeseries-list", f"v3/folders/{TARGET.project}/timeSeries")[1],
        )

    def test_a_task_whose_target_is_excluded_reaches_no_entry(self):
        exclusions = exclusions_for(self, excluded=(TARGET,))
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                rule, message = self.refusal(rule_id, path, resource, exclusions=exclusions)
                self.assertEqual(scope_exclude.RULE_EXCLUDED_CLUSTER, rule)
                self.assertIn(TARGET.cluster, message)

    def test_a_task_whose_target_is_held_reaches_no_entry(self):
        for name, exclusions in (
            ("this cluster", exclusions_for(self, held=(TARGET,), reason="a maintenance window")),
            ("each cluster", exclusions_for(self, hold_all=True)),
        ):
            for rule_id, path, resource in self.each_read():
                with self.subTest(hold=name, rule=rule_id):
                    self.assertEqual(
                        scope_exclude.RULE_HELD_CLUSTER,
                        self.refusal(rule_id, path, resource, exclusions=exclusions)[0],
                    )

    def test_a_hold_of_another_cluster_refuses_nothing(self):
        exclusions = exclusions_for(self, held=(OTHER_CLUSTER,))
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                self.assertIsNone(self.refusal(rule_id, path, resource, exclusions=exclusions))

    def test_each_unfiltered_get_entry_is_refused_while_the_install_excludes_a_cluster(self):
        exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        for rule_id, (_, path) in get_paths(TARGET.project).items():
            if rule_id in (monitoring_exclusion.TIMESERIES_RULE, monitoring_exclusion.METRIC_DESCRIPTORS_RULE):
                continue
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    (scope_exclude.RULE_EXCLUDED_CLUSTER, credential_proxy.PROFILE_API_RELAY_UNFILTERED),
                    self.refusal(rule_id, path, exclusions=exclusions),
                )

    def test_a_timeseries_read_must_be_anchored_while_the_install_excludes_a_cluster(self):
        exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        _, path = get_paths(TARGET.project)[monitoring_exclusion.TIMESERIES_RULE]
        for query in ("", "filter=" + urllib.parse.quote('metric.type="kubernetes.io/x"'), ANCHORED_QUERY + "&fields=x"):
            with self.subTest(query=query):
                rule, message = self.refusal(
                    monitoring_exclusion.TIMESERIES_RULE, path, exclusions=exclusions, query=query,
                )
                self.assertEqual(credential_proxy.RULE_PROFILE_MONITORING_UNANCHORED, rule)
                self.assertTrue(message.startswith(credential_proxy.PROFILE_API_RELAY_UNANCHORED), message)
        self.assertIsNone(self.refusal(
            monitoring_exclusion.TIMESERIES_RULE, path, exclusions=exclusions, query=ANCHORED_QUERY,
        ))
        # With no cluster excluded, the read is held to nothing more than before.
        self.assertIsNone(self.refusal(monitoring_exclusion.TIMESERIES_RULE, path, query=""))

    def test_the_metric_descriptors_pass_while_the_install_excludes_a_cluster(self):
        _, path = get_paths(TARGET.project)[monitoring_exclusion.METRIC_DESCRIPTORS_RULE]
        self.assertIsNone(self.refusal(
            monitoring_exclusion.METRIC_DESCRIPTORS_RULE, path,
            exclusions=exclusions_for(self, excluded=(OTHER_CLUSTER,)),
        ))

    def test_the_logging_entry_passes_while_the_install_excludes_another_cluster(self):
        # Its body gets the clause that leaves the excluded cluster out (_api_relay_body).
        self.assertIsNone(
            self.refusal(
                api_policy.LOGGING_ENTRIES_LIST_RULE, LOGGING_PATH, f"projects/{TARGET.project}",
                exclusions=exclusions_for(self, excluded=(OTHER_CLUSTER,)),
            )
        )

    def test_a_scope_file_that_the_broker_cannot_read_refuses_each_entry(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        missing = os.path.join(folder.name, "scope.json")
        exclusions = scope_exclude.Exclusions(path=lambda: missing, holds=scope_exclude.Holds(path=lambda: ""))
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                self.assertEqual(
                    scope_exclude.RULE_EXCLUDE_UNREADABLE,
                    self.refusal(rule_id, path, resource, exclusions=exclusions)[0],
                )

    def test_the_project_of_each_entry_is_read_from_its_own_place(self):
        for rule_id, path, resource in self.each_read():
            with self.subTest(rule=rule_id):
                self.assertEqual(TARGET.project, credential_proxy.profile_api_relay_project(rule_id, path, resource))
        # The Logging read does not take its project from the path, and a GET read not from a resource.
        self.assertIsNone(
            credential_proxy.profile_api_relay_project(
                api_policy.LOGGING_ENTRIES_LIST_RULE, f"v3/projects/{TARGET.project}/timeSeries", None,
            )
        )
        self.assertIsNone(
            credential_proxy.profile_api_relay_project(
                "gcp.api.monitoring.timeseries-list", LOGGING_PATH, f"projects/{TARGET.project}",
            )
        )


class _StubAuthenticator:
    authenticates = True

    def __init__(self, principal):
        self.principal = principal

    def authenticate(self, headers):
        return self.principal


class _RecordingRelay:
    """Stands in for GoogleApiRelay: records each fetch and answers `answer`, a 200 unless a test sets another."""

    def __init__(self):
        self.fetches = []
        self.answer = credential_proxy.ApiRelayResponse(status=200, content_type="application/json", body=b"{}")

    def authorization_header(self):
        return "Bearer broker-token"

    def fetch(self, host, target, authorization, **kwargs):
        self.fetches.append((host, target, kwargs))
        return self.answer


def _json_bytes(body) -> bytes:
    return json.dumps(body).encode("utf-8")


class _SocketHttp:
    """Stands in for the `requests` session of `ApiSession`: it sends each request to its URL over a socket.

    `requests` is not in requirements-test.txt, and a test that needs it is
    skipped where the package is absent. This has the two calls that
    `ApiSession` makes, keeps the headers that the session gave it, and
    answers with `status_code`, `headers`, `content` and `json()`.
    """

    def __init__(self):
        self.sent = []

    def _send(self, method, url, headers, data=None):
        parts = urllib.parse.urlsplit(url)
        self.sent.append({"method": method, "url": url, "headers": dict(headers or {})})
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
        try:
            target = f"{parts.path}?{parts.query}" if parts.query else parts.path
            connection.request(method, target, body=data, headers=dict(headers or {}))
            response = connection.getresponse()
            raw = response.read()
            return types.SimpleNamespace(
                status_code=response.status, headers=dict(response.getheaders()), content=raw,
                json=lambda: json.loads(raw),
            )
        finally:
            connection.close()

    def get(self, url, *, params=None, headers=None, timeout=None):
        if params:
            url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params, doseq=True)}"
        return self._send("GET", url, headers)

    def post(self, url, *, json=None, headers=None, timeout=None):
        return self._send("POST", url, {**(headers or {}), "Content-Type": "application/json"}, _json_bytes(json))


class ProfileApiRelayRouteTest(unittest.TestCase):
    """The relay handler over a socket, for a profile caller with a real task credential.

    Each test serves the handler behind the shipped route table, which admits
    the profile role on the relay, so that the handler's own check is what
    answers.
    """

    HANDLER_ATTRIBUTES = (
        "policy", "max_request_bytes", "authenticator", "profile_gate", "api_relay", "exclusions", "broker_role",
        "universe_domain",
    )

    def setUp(self):
        for attribute in self.HANDLER_ATTRIBUTES:
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        self.principal = credential_proxy.Principal(
            workload=PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE, pod=POD, pod_uid=POD_UID,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=tuple(DOC["trusted"]),
            identities={PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")},
            max_lifetime_raw=f"{DOC['max_lifetime_seconds']}s",
            clock=lambda: VALID["now"],
        )
        self.relay = _RecordingRelay()
        CredentialProxyHandler.api_relay = self.relay
        CredentialProxyHandler.exclusions = exclusions_for(self)
        # Not from the environment of the machine that runs the test.
        CredentialProxyHandler.universe_domain = credential_proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
        # The platform namespace, as the operator renders it into the broker's environment.
        environment = mock.patch.dict(os.environ, {credential_proxy.PLATFORM_NAMESPACE_ENV: PLATFORM_NAMESPACE})
        environment.start()
        self.addCleanup(environment.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def raw_request(self, method, host, path, body=None, token=VALID["token"], query=""):
        """The status, the headers and the bytes of the answer."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        self.addCleanup(connection.close)
        headers = {}
        if token is not None:
            headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        url = f"{credential_proxy.API_RELAY_PREFIX}{host}/{path}"
        connection.request(method, f"{url}?{query}" if query else url, body=data, headers=headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()

    def request(self, method, host, path, body=None, token=VALID["token"], query=""):
        status, _, raw = self.raw_request(method, host, path, body=body, token=token, query=query)
        return status, json.loads(raw) if raw else {}

    def get(self, rule_id, project=TARGET.project, **kwargs):
        host, path = get_paths(project)[rule_id]
        return self.request("GET", host, path, **kwargs)

    def logging_read(self, project=TARGET.project, filter_text=CALLER_FILTER, **kwargs):
        body = {api_policy.LOGGING_RESOURCE_NAMES: [f"projects/{project}"]}
        if filter_text is not None:
            body[api_policy.LOGGING_FILTER] = filter_text
        return self.request("POST", LOGGING_HOST, LOGGING_PATH, body=body, **kwargs)

    def forwarded_filter(self):
        """The filter of the one Logging body that reached the upstream."""
        self.assertEqual(1, len(self.relay.fetches))
        return json.loads(self.relay.fetches[0][2]["body"])[api_policy.LOGGING_FILTER]

    def assert_refused(self, answer, rule, message=None):
        status, body = answer
        self.assertEqual(403, status, body)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body.get("code"), body)
        self.assertEqual(rule, body.get("rule"), body)
        if message is not None:
            self.assertEqual(message, body.get("message"), body)
        self.assertEqual([], self.relay.fetches, "a refused read reached the upstream")

    def test_the_shipped_route_table_admits_the_profile_role_beside_the_shell(self):
        self.assertEqual(
            (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_PROFILE),
            credential_proxy.required_roles(credential_proxy.API_RELAY_PREFIX + "x"),
        )
        status, body = self.get("gcp.api.monitoring.timeseries-list")
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.relay.fetches))

    def test_each_get_entry_on_the_project_of_the_task_is_forwarded(self):
        for rule_id, (host, path) in get_paths(TARGET.project).items():
            with self.subTest(rule=rule_id):
                self.relay.fetches.clear()
                status, body = self.get(rule_id)
                self.assertEqual(200, status, body)
                self.assertEqual([(host, f"/{path}", {})], self.relay.fetches)

    def test_the_logging_entry_on_the_project_of_the_task_is_forwarded(self):
        status, body = self.logging_read()
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.relay.fetches))
        host, target, kwargs = self.relay.fetches[0]
        self.assertEqual((LOGGING_HOST, f"/{LOGGING_PATH}"), (host, target))
        self.assertEqual([f"projects/{TARGET.project}"], json.loads(kwargs["body"])[api_policy.LOGGING_RESOURCE_NAMES])

    # -- the client: the `ApiSession` of a profile worker against this handler --

    def client_session(self, task_token=VALID["token"]):
        """An `ApiSession` at this handler and its transport, with the two token files of a worker.

        With `task_token` None the task credential file is absent, as it is
        outside a task.
        """
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        caller_file = os.path.join(folder.name, "caller-token")
        task_file = os.path.join(folder.name, "task-token")
        with open(caller_file, "w", encoding="utf-8") as stream:
            stream.write("caller-token\n")
        if task_token is not None:
            with open(task_file, "w", encoding="utf-8") as stream:
                stream.write(task_token + "\n")
        environment = mock.patch.dict(os.environ, {
            "CREDENTIAL_PROXY_TOKEN_FILE": caller_file,
            credential_proxy_client.TASK_TOKEN_FILE_ENV: task_file,
            # The handler is pinned to the default domain in `setUp`; the client reads these two names.
            credential_proxy_client.GOOGLE_CLOUD_UNIVERSE_DOMAIN_ENV: "",
            credential_proxy_client.CLOUDSDK_UNIVERSE_DOMAIN_ENV: "",
        })
        environment.start()
        self.addCleanup(environment.stop)
        transport = _SocketHttp()
        session = credential_proxy_client.ApiSession(f"http://127.0.0.1:{self.server.server_port}", http=transport)
        return session, transport

    def recorded_profile_checks(self):
        """Each answer that `profile_api_relay_refusal` gives the handler from here on."""
        answers = []
        check = credential_proxy.profile_api_relay_refusal

        def recording(*args, **kwargs):
            answer = check(*args, **kwargs)
            answers.append(answer)
            return answer

        patcher = mock.patch.object(credential_proxy, "profile_api_relay_refusal", recording)
        patcher.start()
        self.addCleanup(patcher.stop)
        return answers

    def test_each_entry_of_the_set_through_the_client_session_is_forwarded(self):
        """The client and the handler together: `ApiSession` sends the task credential of the worker, the task
        names the cluster, the read names the project of the task by its ID, and the install excludes no cluster.
        The profile check refuses no entry of the set."""
        session, transport = self.client_session()
        checks = self.recorded_profile_checks()
        reads = [(rule_id, host, path, None) for rule_id, (host, path) in get_paths(TARGET.project).items()]
        reads.append((
            api_policy.LOGGING_ENTRIES_LIST_RULE, LOGGING_HOST, LOGGING_PATH,
            {api_policy.LOGGING_RESOURCE_NAMES: [f"projects/{TARGET.project}"], api_policy.LOGGING_FILTER: CALLER_FILTER},
        ))
        self.assertEqual(credential_proxy.PROFILE_API_RELAY_RULES, {rule_id for rule_id, *_ in reads})
        # One read has a query, sent with `params=` as each caller of the session sends it.
        params = {"filter": 'metric.type="a"', "interval.endTime": "2026-01-01T00:00:00Z", "pageSize": "5"}
        query = "filter=metric.type%3D%22a%22&interval.endTime=2026-01-01T00%3A00%3A00Z&pageSize=5"
        for rule_id, host, path, body in reads:
            with self.subTest(rule=rule_id):
                self.relay.fetches.clear()
                transport.sent.clear()
                checks.clear()
                url = f"https://{host}/{path}"
                with_query = rule_id == "gcp.api.monitoring.timeseries-list"
                if body is not None:
                    answer = session.post(url, json=body)
                else:
                    answer = session.get(url, params=params if with_query else None)
                self.assertEqual(200, answer.status_code, answer.content)
                [sent] = transport.sent
                self.assertEqual("Bearer caller-token", sent["headers"].get("Authorization"))
                self.assertEqual(VALID["token"], sent["headers"].get(credential_proxy_client.TASK_CREDENTIAL_HEADER))
                self.assertEqual([None], checks, "the profile check did not run one time, or it refused the read")
                [(to_host, target, _)] = self.relay.fetches
                self.assertEqual((host, f"/{path}?{query}" if with_query else f"/{path}"), (to_host, target))

    def test_a_read_through_the_client_session_with_no_task_credential_file_is_refused(self):
        session, transport = self.client_session(task_token=None)
        checks = self.recorded_profile_checks()
        host, path = get_paths(TARGET.project)["gcp.api.monitoring.timeseries-list"]
        answer = session.get(f"https://{host}/{path}")
        [sent] = transport.sent
        self.assertNotIn(credential_proxy_client.TASK_CREDENTIAL_HEADER, sent["headers"])
        self.assert_refused((answer.status_code, answer.json()), task_confinement.RULE_TASK_TARGET)
        self.assertEqual([(task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_NO_TASK)], checks)

    # -- the log rule: the container logs of the profile and platform namespaces stay out --

    def test_a_logging_read_leaves_out_the_two_namespaces_when_no_cluster_is_excluded(self):
        status, body = self.logging_read()
        self.assertEqual(200, status, body)
        self.assertEqual(f"(\n{CALLER_FILTER}\n) AND {NAMESPACE_CLAUSE} AND {INSERTS}", self.forwarded_filter())

    def test_a_logging_read_with_no_filter_gets_the_clause_as_its_filter(self):
        status, body = self.logging_read(filter_text=None)
        self.assertEqual(200, status, body)
        self.assertEqual(f"{NAMESPACE_CLAUSE} AND {INSERTS}", self.forwarded_filter())

    def test_a_logging_read_gets_both_clauses_while_the_install_excludes_another_cluster(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        status, body = self.logging_read()
        self.assertEqual(200, status, body)
        self.assertEqual(
            f"(\n{CALLER_FILTER}\n) AND {OTHER_CLUSTER_CLAUSE} AND {NAMESPACE_CLAUSE} AND {INSERTS}", self.forwarded_filter(),
        )

    def test_a_filter_that_names_the_namespaces_can_not_shed_the_clause(self):
        asked = 'resource.labels.namespace_name="kubeagents-system" OR severity>=DEFAULT'
        status, body = self.logging_read(filter_text=asked)
        self.assertEqual(200, status, body)
        self.assertEqual(f"(\n{asked}\n) AND {NAMESPACE_CLAUSE} AND {INSERTS}", self.forwarded_filter())

    def test_a_filter_that_could_swallow_the_clause_is_refused_with_no_cluster_excluded(self):
        for filter_text in (
            'jsonPayload.message="unterminated',
            "resource.labels.namespace_name='kubeagents-system'",
            "severity>=ERROR -- the rest is a comment",
            "(severity>=ERROR",
        ):
            with self.subTest(filter=filter_text):
                answer = self.logging_read(filter_text=filter_text)
                self.assert_refused(answer, task_confinement.RULE_PROFILE_LOG_READ)
                self.assertEqual(credential_proxy.cluster_metadata_scope.WITHHELD_FILTER, answer[1]["message"])

    def test_a_logging_read_is_refused_when_the_broker_can_not_name_the_platform_namespace(self):
        with mock.patch.dict(os.environ):
            del os.environ[credential_proxy.PLATFORM_NAMESPACE_ENV]
            answer = self.logging_read()
        self.assert_refused(answer, task_confinement.RULE_PROFILE_LOG_READ)
        self.assertEqual(credential_proxy.cluster_metadata_scope.WITHHELD_NAMESPACES_UNKNOWN, answer[1]["message"])

    def test_the_shell_role_gets_no_namespace_clause_and_the_inserts_clause(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(
                workload="system:serviceaccount:kubeagents-system:shell", role=credential_proxy.CALLER_ROLE_SHELL,
            )
        )
        status, body = self.logging_read(token=None)
        self.assertEqual(200, status, body)
        self.assertEqual(f"(\n{CALLER_FILTER}\n) AND {INSERTS}", self.forwarded_filter())
        # And with a cluster excluded the cluster clause, then the inserts clause.
        self.relay.fetches.clear()
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        status, body = self.logging_read(token=None)
        self.assertEqual(200, status, body)
        self.assertEqual(f"(\n{CALLER_FILTER}\n) AND {OTHER_CLUSTER_CLAUSE} AND {INSERTS}", self.forwarded_filter())

    # A page of the stand-in upstream, for the answers below.
    PAGE = {"timeSeries": [{"metric": {"type": "a-metric-of-the-upstream"}}]}

    def upstream_answers(self, answer):
        """Make the stand-in upstream answer `answer` from here on."""
        self.relay.fetch = lambda *_args, **_kwargs: answer

    def test_an_answer_with_a_body_in_a_content_coding_is_a_502_for_a_profile_caller(self):
        # The relay asks the upstream for no content coding and decodes none.
        # A caller of REDACTED_OUTPUT_ROLES gets the broker's own two fields
        # and no byte of the upstream body.
        self.upstream_answers(credential_proxy.ApiRelayResponse(
            status=200, content_type="application/json", body=gzip.compress(json.dumps(self.PAGE).encode()),
            content_coding="gzip",
        ))
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, answer = self.get("gcp.api.monitoring.timeseries-list")
        self.assertEqual(502, status, answer)
        self.assertEqual(
            {"error": credential_proxy.API_RELAY_REPLY_CODED_MESSAGE, "code": credential_proxy.API_RELAY_UPSTREAM_UNEXPECTED_CODE},
            answer,
        )
        messages = [record.getMessage() for record in logs.records]
        self.assertEqual(
            [("api", credential_proxy.AUDIT_STATUS_STARTED), ("api reply coded", credential_proxy.AUDIT_STATUS_FAILED)],
            [
                (record.getMessage().split(" request_id=", 1)[0], getattr(record, credential_proxy.AUDIT_EXTRA_KEY)["status"])
                for record in logs.records
                if hasattr(record, credential_proxy.AUDIT_EXTRA_KEY)
            ],
            messages,
        )
        self.assertFalse(any("api forwarded" in message for message in messages), messages)

    def test_an_answer_with_no_content_coding_or_with_no_body_is_relayed_to_a_profile_caller(self):
        for name, upstream, relayed in (
            (
                "no content coding",
                credential_proxy.ApiRelayResponse(
                    status=200, content_type="application/json", body=json.dumps(self.PAGE).encode(),
                ),
                self.PAGE,
            ),
            (
                "a content coding and no body",
                credential_proxy.ApiRelayResponse(
                    status=200, content_type="application/json", body=b"", content_coding="gzip",
                ),
                {},
            ),
        ):
            with self.subTest(name):
                self.upstream_answers(upstream)
                self.assertEqual((200, relayed), self.get("gcp.api.monitoring.timeseries-list"))

    def test_another_project_is_refused(self):
        for rule_id in get_paths(OTHER_PROJECT):
            with self.subTest(rule=rule_id):
                self.assert_refused(self.get(rule_id, project=OTHER_PROJECT), task_confinement.RULE_TASK_TARGET)
        self.assert_refused(self.logging_read(project=OTHER_PROJECT), task_confinement.RULE_TASK_TARGET)

    def test_a_project_number_is_refused(self):
        self.assert_refused(
            self.get("gcp.api.monitoring.timeseries-list", project=PROJECT_NUMBER), task_confinement.RULE_TASK_TARGET,
            credential_proxy.PROFILE_API_RELAY_PROJECT_NUMBER,
        )
        self.assert_refused(
            self.logging_read(project=PROJECT_NUMBER), task_confinement.RULE_TASK_TARGET,
            credential_proxy.PROFILE_API_RELAY_PROJECT_NUMBER,
        )

    def test_a_query_key_that_can_name_another_project_is_refused(self):
        for query in (f"name=projects/{OTHER_PROJECT}", f"pageSize=5&%24userProject={OTHER_PROJECT}"):
            with self.subTest(query=query):
                self.assert_refused(
                    self.get("gcp.api.monitoring.timeseries-list", query=query), task_confinement.RULE_TASK_TARGET,
                    credential_proxy.PROFILE_API_RELAY_QUERY_KEY,
                )
        self.assert_refused(
            self.get("gcp.api.monitoring.timeseries-list", query="pageSize=5&page%20Size=5"),
            task_confinement.RULE_TASK_TARGET, credential_proxy.PROFILE_API_RELAY_QUERY_KEY_FORM_REFUSED,
        )
        # The keys of the read itself are forwarded as the caller wrote them.
        status, body = self.get("gcp.api.monitoring.timeseries-list", query="pageSize=5")
        self.assertEqual(200, status, body)
        host, path = get_paths(TARGET.project)["gcp.api.monitoring.timeseries-list"]
        self.assertEqual([(host, f"/{path}?pageSize=5", {})], self.relay.fetches)

    def test_a_caller_with_no_task_credential_is_refused(self):
        self.assert_refused(self.get("gcp.api.cloudtrace.traces-list", token=None), task_confinement.RULE_TASK_TARGET)
        self.assert_refused(self.logging_read(token=None), task_confinement.RULE_TASK_TARGET)

    def test_a_cluster_entry_is_refused(self):
        for rule_id, path in gke_paths(TARGET.project).items():
            with self.subTest(rule=rule_id):
                self.assert_refused(
                    self.request("GET", GKE_HOST, path), credential_proxy.RULE_PROFILE_API_RELAY_ENTRY,
                )

    def test_a_task_whose_target_is_excluded_is_refused(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(TARGET,))
        self.assert_refused(self.get("gcp.api.monitoring.timeseries-list"), scope_exclude.RULE_EXCLUDED_CLUSTER)
        self.assert_refused(self.logging_read(), scope_exclude.RULE_EXCLUDED_CLUSTER)

    def test_a_task_whose_target_is_held_is_refused(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, held=(TARGET,))
        self.assert_refused(self.get("gcp.api.cloudtrace.traces-get"), scope_exclude.RULE_HELD_CLUSTER)
        self.assert_refused(self.logging_read(), scope_exclude.RULE_HELD_CLUSTER)

    def test_an_unfiltered_get_entry_is_refused_while_the_install_excludes_another_cluster(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        for rule_id in get_paths(TARGET.project):
            if rule_id in (monitoring_exclusion.TIMESERIES_RULE, monitoring_exclusion.METRIC_DESCRIPTORS_RULE):
                continue
            with self.subTest(rule=rule_id):
                self.assert_refused(self.get(rule_id), scope_exclude.RULE_EXCLUDED_CLUSTER)
        self.assert_refused(
            self.get(monitoring_exclusion.TIMESERIES_RULE), credential_proxy.RULE_PROFILE_MONITORING_UNANCHORED,
        )

    def timeseries_answer(self, answer):
        self.relay.answer = credential_proxy.ApiRelayResponse(
            status=200, content_type="application/json", body=_json_bytes(answer),
        )

    def test_an_anchored_timeseries_read_is_forwarded_rebuilt_and_its_answer_cut_to_the_target(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        target_series = series_of(TARGET)
        self.timeseries_answer({
            "timeSeries": [target_series, series_of(OTHER_CLUSTER), {"points": []}],
            "nextPageToken": "next",
            "other": "x",
        })
        # The caller's bytes: `+` for a space, and the keys in its own order.
        status, body = self.get(monitoring_exclusion.TIMESERIES_RULE, query=ANCHORED_QUERY.replace("%20", "+"))
        self.assertEqual(200, status, body)
        self.assertEqual({"timeSeries": [target_series], "nextPageToken": "next"}, body)
        (host, target, _), = self.relay.fetches
        _, path = get_paths(TARGET.project)[monitoring_exclusion.TIMESERIES_RULE]
        self.assertEqual((MONITORING_HOST, f"/{path}?{ANCHORED_QUERY}"), (host, target))

    def test_a_timeseries_answer_is_not_cut_when_no_cluster_is_excluded(self):
        answer = {"timeSeries": [series_of(OTHER_CLUSTER), {"points": []}], "other": "x"}
        self.timeseries_answer(answer)
        status, body = self.get(monitoring_exclusion.TIMESERIES_RULE, query="filter=x")
        self.assertEqual((200, answer), (status, body))
        self.assertEqual("/" + get_paths(TARGET.project)[monitoring_exclusion.TIMESERIES_RULE][1] + "?filter=x",
                         self.relay.fetches[0][1])

    def test_a_timeseries_answer_not_of_the_apis_shape_is_a_502(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        for answer in ([], {"timeSeries": {}}, {"timeSeries": ["x"]}):
            with self.subTest(answer=answer):
                self.timeseries_answer(answer)
                status, body = self.get(monitoring_exclusion.TIMESERIES_RULE, query=ANCHORED_QUERY)
                self.assertEqual(502, status, body)

    def test_the_scope_is_read_again_when_the_answer_comes(self):
        # An edit that lands during the read: the target excluded, the file
        # unreadable, or a first exclusion while an unanchored read was out.
        for name, after, rule in (
            ("target excluded", lambda: exclusions_for(self, excluded=(OTHER_CLUSTER, TARGET)),
             scope_exclude.RULE_EXCLUDED_CLUSTER),
            ("target held", lambda: exclusions_for(self, excluded=(OTHER_CLUSTER,), held=(TARGET,)),
             scope_exclude.RULE_HELD_CLUSTER),
            ("unreadable", lambda: scope_exclude.Exclusions(
                path=lambda: "/nonexistent/scope.json", holds=scope_exclude.Holds(path=lambda: "")),
             scope_exclude.RULE_EXCLUDE_UNREADABLE),
        ):
            with self.subTest(edit=name):
                CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
                swapped = after()
                self.relay.fetches.clear()
                self.relay.fetch = self._swap_then_answer(swapped)
                status, body = self.get(monitoring_exclusion.TIMESERIES_RULE, query=ANCHORED_QUERY)
                self.assertEqual(403, status, body)
                self.assertEqual(rule, body.get("rule"), body)
        CredentialProxyHandler.exclusions = exclusions_for(self)
        self.relay.fetch = self._swap_then_answer(exclusions_for(self, excluded=(OTHER_CLUSTER,)))
        status, body = self.get("gcp.api.cloudtrace.traces-list")
        self.assertEqual((403, scope_exclude.RULE_EXCLUDED_CLUSTER), (status, body.get("rule")), body)
        self.timeseries_answer({"timeSeries": [series_of(OTHER_CLUSTER)]})
        self.relay.fetch = self._swap_then_answer(exclusions_for(self, excluded=(OTHER_CLUSTER,)))
        CredentialProxyHandler.exclusions = exclusions_for(self)
        status, body = self.get(monitoring_exclusion.TIMESERIES_RULE, query="filter=x")
        # The query went up unanchored: its answer can't be attributed by its labels alone.
        self.assertEqual((403, credential_proxy.RULE_PROFILE_MONITORING_UNANCHORED), (status, body.get("rule")), body)

    def _swap_then_answer(self, exclusions):
        relay = self.relay

        def fetch(host, target, authorization, **kwargs):
            CredentialProxyHandler.exclusions = exclusions
            relay.fetches.append((host, target, kwargs))
            return relay.answer

        return fetch

    def test_the_metric_descriptors_are_forwarded_while_the_install_excludes_another_cluster(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        kept = {"type": "kubernetes.io/container/cpu/core_usage_time"}
        self.relay.answer = credential_proxy.ApiRelayResponse(
            status=200, content_type="application/json",
            body=_json_bytes({"metricDescriptors": [kept, {"type": "prometheus.googleapis.com/app/gauge"}]}),
        )
        status, body = self.get(monitoring_exclusion.METRIC_DESCRIPTORS_RULE)
        self.assertEqual((200, {"metricDescriptors": [kept]}), (status, body))
        self.assertEqual(1, len(self.relay.fetches))

    def test_each_2xx_timeseries_answer_is_cut(self):
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        self.relay.answer = credential_proxy.ApiRelayResponse(
            status=203, content_type="application/json",
            body=_json_bytes({"timeSeries": [series_of(TARGET), series_of(OTHER_CLUSTER)]}),
        )
        status, body = self.get(monitoring_exclusion.TIMESERIES_RULE, query=ANCHORED_QUERY)
        self.assertEqual((203, {"timeSeries": [series_of(TARGET)]}), (status, body))

    def test_the_logging_read_of_a_profile_leaves_out_the_cluster_that_the_install_excludes(self):
        # The check passes the Logging entry while a cluster is excluded only
        # because the handler adds this clause to the filter that it forwards.
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        clause = CredentialProxyHandler.exclusions.log_exclusion_clause()
        self.assertIn(OTHER_CLUSTER.cluster, clause)
        status, body = self.logging_read()
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.relay.fetches))
        forwarded = json.loads(self.relay.fetches[0][2]["body"])[api_policy.LOGGING_FILTER]
        self.assertIn(clause, forwarded)
        self.assertIn("severity>=ERROR", forwarded)

    def body_checked_lines(self, read, **kwargs):
        """The answer of `read`, and the `api body checked` lines that it wrote."""
        prefix = credential_proxy.API_RELAY_BODY_CHECKED_LOG.split("%", 1)[0]
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            answer = read(**kwargs)
        return answer, [line for line in (record.getMessage() for record in logs.records) if line.startswith(prefix)]

    def test_a_logging_read_that_the_profile_check_refuses_writes_no_body_checked_line(self):
        # That line says that the relay accepted the read for the resource.
        answer, lines = self.body_checked_lines(self.logging_read, project=OTHER_PROJECT)
        self.assert_refused(answer, task_confinement.RULE_TASK_TARGET)
        self.assertEqual([], lines)
        (status, body), lines = self.body_checked_lines(self.logging_read)
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(lines), lines)
        self.assertTrue(lines[0].endswith(f"resource=projects/{TARGET.project}"), lines)

    def test_a_refusal_for_a_profile_caller_leaves_one_blocked_audit_record(self):
        # The audit record of a refusal is on its warning line: the verdict
        # `blocked` and the rule of the answer. A refused read writes no other
        # verdict between `started` and its answer.
        profile_line = credential_proxy.API_RELAY_PROFILE_REFUSED_LOG.split("%", 1)[0]
        log_rule_line = credential_proxy.API_RELAY_BLOCKED_LOG.split("%", 1)[0]
        for name, read, rule, line in (
            (
                "a GET for another project",
                lambda: self.get("gcp.api.monitoring.timeseries-list", project=OTHER_PROJECT),
                task_confinement.RULE_TASK_TARGET,
                profile_line,
            ),
            (
                "an entry outside the profile set",
                lambda: self.request("GET", GKE_HOST, gke_paths(TARGET.project)[api_policy.GKE_CLUSTER_LIST_RULE]),
                credential_proxy.RULE_PROFILE_API_RELAY_ENTRY,
                profile_line,
            ),
            (
                "a Logging read for another project",
                lambda: self.logging_read(project=OTHER_PROJECT),
                task_confinement.RULE_TASK_TARGET,
                profile_line,
            ),
            # The body step's refusal for the log rule writes the policy's refusal line.
            (
                "a Logging filter that can't take the clause of the log rule",
                lambda: self.logging_read(filter_text="(severity>=ERROR"),
                task_confinement.RULE_PROFILE_LOG_READ,
                log_rule_line,
            ),
        ):
            with self.subTest(name):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    answer = read()
                self.assert_refused(answer, rule)
                messages = [record.getMessage() for record in logs.records]
                refusals = [record for record in logs.records if record.getMessage().startswith(line)]
                self.assertEqual(1, len(refusals), messages)
                self.assertEqual(logging.WARNING, refusals[0].levelno)
                self.assertTrue(refusals[0].getMessage().endswith(f"rule={rule}"), messages)
                audit = getattr(refusals[0], credential_proxy.AUDIT_EXTRA_KEY, {})
                self.assertEqual(credential_proxy.AUDIT_STATUS_BLOCKED, audit.get("status"), audit)
                self.assertEqual(rule, audit.get("rule"), audit)
                self.assertEqual(credential_proxy.API_RELAY_AUDIT_TOOL, audit.get("tool"), audit)
                self.assertEqual(
                    [credential_proxy.AUDIT_STATUS_STARTED, credential_proxy.AUDIT_STATUS_BLOCKED],
                    [
                        getattr(record, credential_proxy.AUDIT_EXTRA_KEY)["status"]
                        for record in logs.records
                        if hasattr(record, credential_proxy.AUDIT_EXTRA_KEY)
                    ],
                    messages,
                )

    def test_a_logging_read_is_refused_in_the_body_step_when_the_scope_file_can_not_be_read(self):
        # The body step asks the scope file for the clause of the excluded
        # clusters before the profile check runs, so the refusal is its own:
        # the answer and the line `scope refusal` (_refuse_excluded_cluster).
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        missing = os.path.join(folder.name, "scope.json")
        exclusions = scope_exclude.Exclusions(path=lambda: missing, holds=scope_exclude.Holds(path=lambda: ""))
        CredentialProxyHandler.exclusions = exclusions
        with self.assertRaises(scope_exclude.ExcludedCluster) as body_step:
            exclusions.log_exclusion_clause()
        rule = scope_exclude.RULE_EXCLUDE_UNREADABLE
        self.assertEqual(rule, body_step.exception.rule)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            answer = self.logging_read()
        # The message of the body step's read. The profile check refuses the
        # same file with another message, so this is not its answer.
        self.assert_refused(answer, rule, str(body_step.exception))
        messages = [record.getMessage() for record in logs.records]
        # The audit record of the refusal is on the warning line. Without the
        # line, the read leaves `started` and no verdict.
        refusals = [record for record in logs.records if record.getMessage().startswith("scope refusal ")]
        self.assertEqual(1, len(refusals), messages)
        self.assertEqual(logging.WARNING, refusals[0].levelno)
        self.assertIn(f" rule={rule} ", refusals[0].getMessage())
        audit = getattr(refusals[0], credential_proxy.AUDIT_EXTRA_KEY, {})
        self.assertEqual(credential_proxy.AUDIT_STATUS_BLOCKED, audit.get("status"), audit)
        self.assertEqual(rule, audit.get("rule"), audit)
        self.assertEqual(credential_proxy.API_RELAY_AUDIT_TOOL, audit.get("tool"), audit)
        # One verdict: the profile check, which reads the same file, adds no second one.
        self.assertEqual(
            [credential_proxy.AUDIT_STATUS_STARTED, credential_proxy.AUDIT_STATUS_BLOCKED],
            [
                getattr(record, credential_proxy.AUDIT_EXTRA_KEY)["status"]
                for record in logs.records
                if hasattr(record, credential_proxy.AUDIT_EXTRA_KEY)
            ],
            messages,
        )

    def test_an_exec_pod_holds_a_profile_caller_the_same_way(self):
        # The exec tier serves the relay too (credential_proxy.exec_pod_serves).
        CredentialProxyHandler.broker_role = credential_proxy.EXEC_ROLE
        self.assert_refused(
            self.get("gcp.api.monitoring.timeseries-list", project=OTHER_PROJECT), task_confinement.RULE_TASK_TARGET,
        )
        self.assert_refused(
            self.request("GET", GKE_HOST, gke_paths(TARGET.project)[api_policy.GKE_CLUSTER_LIST_RULE]),
            credential_proxy.RULE_PROFILE_API_RELAY_ENTRY,
        )
        self.assert_refused(self.logging_read(project=OTHER_PROJECT), task_confinement.RULE_TASK_TARGET)
        status, body = self.get("gcp.api.monitoring.timeseries-list")
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.relay.fetches))

    def test_the_shell_role_is_not_held_by_the_profile_check(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(
                workload="system:serviceaccount:kubeagents-system:shell", role=credential_proxy.CALLER_ROLE_SHELL,
            )
        )
        CredentialProxyHandler.exclusions = exclusions_for(self, excluded=(OTHER_CLUSTER,))
        status, body = self.get("gcp.api.monitoring.timeseries-list", project=OTHER_PROJECT, token=None)
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.relay.fetches))

    # -- the task keys on the audit record (#6674) --

    @staticmethod
    def audits_of(logs):
        """The tool-execution audit mapping of each record that carries one, in order."""
        mappings = [getattr(record, credential_proxy.AUDIT_EXTRA_KEY, None) for record in logs.records]
        return [m for m in mappings if m and m.get("event_type") == credential_proxy.TOOL_EXECUTION_AUDIT_EVENT]

    def test_the_records_of_a_profile_task_carry_the_task_keys_of_its_credential(self):
        monitoring = "gcp.api.monitoring.timeseries-list"

        def an_answer_of_another_type(token):
            answer = credential_proxy.ApiRelayResponse(status=200, content_type="text/plain", body=b"text")
            with mock.patch.object(self.relay, "answer", answer):
                return self.get(monitoring, token=token)

        # Each status that the relay writes: `started` and one verdict.
        reads = {
            "a forwarded GET": (lambda token: self.get(monitoring, token=token), "completed"),
            "a forwarded Logging read": (lambda token: self.logging_read(token=token), "completed"),
            "a path that is not in normal form": (
                lambda token: self.request("GET", MONITORING_HOST, f"v3/projects/{TARGET.project}/../x", token=token),
                "rejected",
            ),
            "a read of another project, which the profile check refuses": (
                lambda token: self.get(monitoring, project=OTHER_PROJECT, token=token), "blocked",
            ),
            "a Logging filter that the body step refuses": (
                lambda token: self.logging_read(filter_text="(severity>=ERROR", token=token), "blocked",
            ),
            "an upstream answer of another type": (an_answer_of_another_type, "failed"),
        }
        for credential, case in (("a builtin schedule trigger", SCHEDULED), ("no trigger", VALID)):
            for name, (read, verdict) in reads.items():
                with self.subTest(name, credential=credential):
                    with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                        read(case["token"])
                    audits = self.audits_of(logs)
                    self.assertEqual(["started", verdict], [audit["status"] for audit in audits])
                    for audit in audits:
                        self.assertEqual(expected_task_keys(case), task_keys_of(audit))
                        self.assertEqual(credential_proxy.API_RELAY_AUDIT_TOOL, audit["tool"])
                        self.assertEqual(POD, audit["pod"])
        self.assertEqual(
            {"task", "jti", "profile", "tier", "trigger", "triggerOrigin"}, set(expected_task_keys(SCHEDULED)),
        )

    def test_a_caller_with_no_task_gets_the_records_with_no_task_key(self):
        monitoring = "gcp.api.monitoring.timeseries-list"

        def as_the_profile(token):
            return self.get(monitoring, token=token)

        def as_the_shell(token):
            self.as_the_shell()
            return self.get(monitoring, token=token)

        for name, read, token, verdict in (
            ("a profile caller with no task credential", as_the_profile, None, "blocked"),
            # The gate admits a claims-only credential as no task.
            ("a profile caller with a claims-only credential", as_the_profile, CLAIMS_ONLY["token"], "blocked"),
            # Last: it changes the caller of the server.
            ("the shell role", as_the_shell, None, "completed"),
        ):
            with self.subTest(name):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    read(token)
                audits = self.audits_of(logs)
                self.assertEqual(["started", verdict], [audit["status"] for audit in audits])
                for audit in audits:
                    self.assertEqual({}, task_keys_of(audit))
                    self.assertEqual(credential_proxy.API_RELAY_AUDIT_TOOL, audit["tool"])

    # -- the answer: a caller of REDACTED_OUTPUT_ROLES gets it through redact_reply_body --

    # A synthetic token of a shape credential_shapes replaces. The Logging
    # tests put it after a newline in an entry's text, so the answer carries
    # it behind a JSON `\\n`.
    TOKEN = "ya29.a0SyntheticApiRelayToken_0123456789abcdef"

    def answer(self, body, status=200, content_type="application/json"):
        """Make the stand-in upstream answer `body`."""
        self.relay.answer = credential_proxy.ApiRelayResponse(status=status, content_type=content_type, body=body)

    def entries(self, text):
        return json.dumps({"entries": [{"textPayload": text}]}).encode("utf-8")

    def raw_logging_read(self, **kwargs):
        body = {api_policy.LOGGING_RESOURCE_NAMES: [f"projects/{TARGET.project}"], api_policy.LOGGING_FILTER: CALLER_FILTER}
        return self.raw_request("POST", LOGGING_HOST, LOGGING_PATH, body=body, **kwargs)

    def raw_get(self, rule_id="gcp.api.monitoring.timeseries-list", **kwargs):
        host, path = get_paths(TARGET.project)[rule_id]
        return self.raw_request("GET", host, path, **kwargs)

    def as_the_shell(self):
        CredentialProxyHandler.authenticator = _StubAuthenticator(
            credential_proxy.Principal(
                workload="system:serviceaccount:kubeagents-system:shell", role=credential_proxy.CALLER_ROLE_SHELL,
            )
        )

    def test_the_answer_of_a_logging_read_is_redacted_for_a_profile_caller(self):
        self.answer(self.entries(f"the job printed:\n{self.TOKEN}\nand stopped"))
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, raw = self.raw_logging_read()
        self.assertEqual(200, status, raw)
        self.assertNotIn(self.TOKEN.encode(), raw)
        self.assertEqual("the job printed:\n[REDACTED]\nand stopped", json.loads(raw)["entries"][0]["textPayload"])
        # The length that is sent and the length in the forwarded line are those of the redacted body.
        self.assertEqual(len(raw), int(headers["Content-Length"]))
        self.assertTrue(any("api reply redacted" in line and "shapes=1" in line for line in logs.output), logs.output)
        self.assertTrue(any("api forwarded" in line and f"bytes={len(raw)} " in line for line in logs.output), logs.output)
        self.assertFalse(any(self.TOKEN in line for line in logs.output), logs.output)

    def test_the_answer_of_a_get_entry_is_redacted_for_a_profile_caller(self):
        self.answer(json.dumps({"timeSeries": [{"metric": {"labels": {"note": f"key {self.TOKEN}"}}}]}).encode())
        status, headers, raw = self.raw_get()
        self.assertEqual(200, status, raw)
        self.assertEqual({"timeSeries": [{"metric": {"labels": {"note": "key [REDACTED]"}}}]}, json.loads(raw))
        self.assertEqual(len(raw), int(headers["Content-Length"]))

    def test_an_answer_with_no_shape_reaches_a_profile_caller_byte_for_byte(self):
        # Digests and UUIDs are not shapes, and nothing is re-serialised.
        page = (
            b'{"entries":   [{"textPayload": "image@sha256:3f1c9a6e2b7d4c8f0a5e1b9d7c3a2f6e4d8b0c1a9e7f5d3b2c4a6e8f0d1b3c5a'
            b' uid 6f1e2d3c-4b5a-4968-8776-5a4b3c2d1e0f"}]}'
        )
        self.answer(page)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, raw = self.raw_logging_read()
        self.assertEqual((200, page), (status, raw))
        self.assertEqual(len(page), int(headers["Content-Length"]))
        self.assertFalse(any("api reply redacted" in line for line in logs.output), logs.output)

    def test_an_error_answer_of_the_upstream_is_redacted_for_a_profile_caller(self):
        # The JSON body of an error status goes back too, so the step reads it.
        self.answer(json.dumps({"error": {"code": 403, "message": f"denied for {self.TOKEN}"}}).encode(), status=403)
        status, _, raw = self.raw_logging_read()
        self.assertEqual(403, status, raw)
        self.assertEqual("denied for [REDACTED]", json.loads(raw)["error"]["message"])

    def test_an_answer_with_a_body_of_another_type_is_a_502_and_is_not_relayed_for_a_profile_caller(self):
        # A caller of REDACTED_OUTPUT_ROLES gets a body of the JSON type alone.
        # For a body of another type the handler answers on its own account:
        # its own two fields and no byte of the upstream body.
        page = "a page of the upstream in plain text"
        self.answer(f"{page}\n".encode(), content_type="text/plain")
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, raw = self.raw_get()
        self.assertEqual(
            (
                502,
                {
                    "error": credential_proxy.API_RELAY_REPLY_NOT_JSON_MESSAGE,
                    "code": credential_proxy.API_RELAY_UPSTREAM_UNEXPECTED_CODE,
                },
            ),
            (status, json.loads(raw)),
        )
        # The type and the length are those of the broker's own answer.
        self.assertEqual(("application/json", str(len(raw))), (headers["Content-Type"], headers["Content-Length"]))
        self.assertNotIn(page.encode(), raw)
        messages = [record.getMessage() for record in logs.records]
        self.assertFalse(any(page in message for message in messages), messages)
        self.assertFalse(any("api forwarded" in message for message in messages), messages)
        self.assertEqual(
            [("api", credential_proxy.AUDIT_STATUS_STARTED), ("api reply not json", credential_proxy.AUDIT_STATUS_FAILED)],
            [
                (record.getMessage().split(" request_id=", 1)[0], getattr(record, credential_proxy.AUDIT_EXTRA_KEY)["status"])
                for record in logs.records
                if hasattr(record, credential_proxy.AUDIT_EXTRA_KEY)
            ],
            messages,
        )

    def test_an_answer_of_the_json_type_that_does_not_parse_as_json_is_redacted_as_text_for_a_profile_caller(self):
        # The type decides what the relay passes on; the redaction reads a
        # body that does not parse as JSON as text.
        self.answer(f"upstream said é {self.TOKEN}\n".encode())
        status, headers, raw = self.raw_get()
        self.assertEqual((200, "upstream said é [REDACTED]\n".encode()), (status, raw))
        self.assertEqual("application/json", headers["Content-Type"])
        self.assertEqual(len(raw), int(headers["Content-Length"]))

    def test_a_profile_caller_gets_the_type_of_the_relay_and_the_shell_the_type_of_the_upstream(self):
        # Over HTTP, with a stand-in upstream whose header has parameters: a
        # profile caller gets the relay's own type with a body and no type
        # with none, and the shell gets the header as it came.
        parameter = "a-parameter-of-the-stand-in-upstream"
        content_type = f"application/json; charset=UTF-8; note={parameter}"
        page = json.dumps({"timeSeries": []}).encode()
        self.answer(page, content_type=content_type)
        status, headers, raw = self.raw_get()
        self.assertEqual((200, page, "application/json"), (status, raw, headers["Content-Type"]))
        self.assertNotIn(parameter, repr(headers))
        self.answer(b"", content_type=content_type)
        status, headers, raw = self.raw_get()
        self.assertEqual((200, b"", "0"), (status, raw, headers["Content-Length"]))
        self.assertNotIn("Content-Type", headers)
        self.as_the_shell()
        self.answer(page, content_type=content_type)
        status, headers, raw = self.raw_get(token=None)
        self.assertEqual((200, page, content_type), (status, raw, headers["Content-Type"]))

    def test_an_answer_that_is_not_utf8_text_is_a_502_and_is_not_relayed_for_a_profile_caller(self):
        # `redact_reply_body` reads a body as UTF-8 text for a role of its set;
        # for another body the handler answers on its own account. The answer
        # has the JSON type, so the step that reads the body is the one asked.
        self.answer(b"\xff\xfe upstream said hello\n")
        status, _, raw = self.raw_get()
        self.assertEqual(
            (
                502,
                {
                    "error": credential_proxy.API_RELAY_REPLY_UNREDACTABLE_MESSAGE,
                    "code": credential_proxy.API_RELAY_UPSTREAM_UNEXPECTED_CODE,
                },
            ),
            (status, json.loads(raw)),
        )

    def test_an_answer_that_the_redaction_cannot_process_is_a_502_and_is_not_relayed(self):
        # A stand-in for the function raises: whatever makes it fail, the
        # handler answers on its own account and sends no byte of the upstream.
        page = self.entries(f"the job printed:\n{self.TOKEN}\nand stopped")
        self.answer(page)
        failure = mock.patch.object(
            credential_proxy, "redact_reply_body", side_effect=RuntimeError("the stand-in does not process this body")
        )
        with failure, self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, _, raw = self.raw_logging_read()
        self.assertEqual(502, status, raw)
        self.assertEqual(credential_proxy.API_RELAY_UPSTREAM_UNEXPECTED_CODE, json.loads(raw)["code"])
        self.assertNotIn(self.TOKEN.encode(), raw)
        messages = [record.getMessage() for record in logs.records]
        self.assertFalse(any(self.TOKEN in message or "the stand-in" in message for message in messages), messages)
        self.assertFalse(any("api forwarded" in message for message in messages), messages)
        verdicts = [
            (record.getMessage().split(" request_id=", 1)[0], getattr(record, credential_proxy.AUDIT_EXTRA_KEY)["status"])
            for record in logs.records
            if hasattr(record, credential_proxy.AUDIT_EXTRA_KEY)
        ]
        self.assertEqual(
            [("api", credential_proxy.AUDIT_STATUS_STARTED), ("api reply unredactable", credential_proxy.AUDIT_STATUS_FAILED)],
            verdicts,
            messages,
        )
        self.assertTrue(any(message.endswith("type=RuntimeError") for message in messages), messages)

    def test_the_answer_of_the_shell_role_is_relayed_as_it_came(self):
        self.as_the_shell()
        page = self.entries(f"the job printed:\n{self.TOKEN}\nand stopped")
        self.answer(page)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, headers, raw = self.raw_logging_read(token=None)
        self.assertEqual((200, page), (status, raw))
        self.assertEqual(len(page), int(headers["Content-Length"]))
        self.assertFalse(any("api reply redacted" in line for line in logs.output), logs.output)

    def test_the_answer_is_redacted_for_the_two_roles_of_the_list_alone(self):
        # The route table admits the profile role on the relay and not the
        # session role (the first test of this class holds both). The handler
        # passes the caller's role to redact_reply_body with the default set.
        page = self.entries(f"token {self.TOKEN}")
        for role, redacted in (
            (credential_proxy.CALLER_ROLE_PROFILE, True),
            (credential_proxy.CALLER_ROLE_SESSION, True),
            (credential_proxy.CALLER_ROLE_SHELL, False),
            (credential_proxy.CALLER_ROLE_CHAT, False),
        ):
            with self.subTest(role=role):
                body, count = credential_proxy.redact_reply_body(page, role)
                self.assertEqual((redacted, int(redacted)), (self.TOKEN.encode() not in body, count))


class ApiRelayAnswerTypeTest(unittest.TestCase):
    """The type of the answer that the Cloud API relay passes on, for each role.

    For a caller of REDACTED_OUTPUT_ROLES the handler relays a body of the JSON
    type alone: an answer with a body of another type, or of no type, is a 502
    on the broker's own account, for a 2xx and for an error status of the
    upstream. With a body that it relays the handler sends its own
    `Content-Type`, `application/json`.
    An answer with no body passes, with no `Content-Type`, and the shell role
    gets the type and the bytes as they came. The handler is called as the
    route would call it, with an upstream that stands in.
    """

    # A plain page of the stand-in upstream. No answer here carries its text
    # unless the handler relays the body.
    PAGE = b"a page of the stand-in upstream\n"
    JSON_PAGE = b'{"timeSeries": [{"metric": {"type": "a-metric-of-the-upstream"}}]}'
    # A `Content-Type` that names a media type other than application/json, and
    # the header of an answer that names none.
    OTHER_TYPES = (
        "text/plain",
        "text/plain; charset=UTF-8",
        "text/html",
        "text/event-stream",
        "application/octet-stream",
        "application/x-protobuf",
        "application/xml",
        "application/x-ndjson",
        "application/json-seq",
        "application/jsonl",
        "application/problem+json",
        "application/vnd.api+json; charset=UTF-8",
        "multipart/mixed; boundary=part",
        "text/json",
        "json",
        "application/json2",
        "x-application/json",
        "text/plain; note=application/json",
        # A value with a comma is read as more than one type: two `Content-Type`
        # headers of one answer arrive joined that way.
        "application/json, text/html",
        "application/json; charset=UTF-8, text/html",
        "text/html, application/json",
        "application/json,application/json",
        # A space and a tab are the white space of a header value, and no other character is.
        "application/json\xa0",
        "\x0capplication/json",
        "application/json\x1f; charset=UTF-8",
        "",
    )
    # A `Content-Type` that names application/json: a parameter and the letter
    # case are not read.
    JSON_TYPES = (
        "application/json",
        "application/json; charset=UTF-8",
        "application/json;charset=utf-8",
        "Application/JSON",
        "APPLICATION/JSON; CHARSET=UTF-8",
        " application/json ",
        "\tapplication/json\t; charset=UTF-8",
        "application/json ; charset=UTF-8",
        "application/json;",
    )
    SET_ROLES = (credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SESSION)

    def answer_for(self, role, upstream_answer):
        """What `_handle_api_relay` sends a caller of `role` for one Monitoring read.

        The mapping holds the broker's own answer (`refused`: its status and
        payload) or the relayed status and headers; then the bytes that were
        written and the records that were logged.
        """

        class Upstream:
            def authorization_header(self):
                return "Bearer broker-token"

            def fetch(self, *args, **kwargs):
                return upstream_answer

        host, path = get_paths(TARGET.project)["gcp.api.monitoring.timeseries-list"]
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:caller", role=role, pod=POD, pod_uid=POD_UID,
            task=types.SimpleNamespace(report_only=False), task_target=TARGET,
        )
        handler.command = "GET"
        handler.path = f"{credential_proxy.API_RELAY_PREFIX}{host}/{path}?pageSize=5"
        handler.headers = email.message.Message()
        handler.universe_domain = credential_proxy.credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN
        handler.api_relay, handler.exclusions = Upstream(), exclusions_for(self)
        sent = {"refused": None, "status": None, "headers": {}}

        def send_header(name, value):
            # A second header of one name is a second line of the answer.
            self.assertNotIn(name, sent["headers"])
            sent["headers"][name] = value

        handler._json = lambda status, payload: sent.update(refused=(int(status), payload))
        handler.send_response = lambda status: sent.update(status=int(status))
        handler.send_header = send_header
        handler._end_headers = lambda: None
        handler.wfile = io.BytesIO()
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            handler._handle_api_relay()
        return sent, handler.wfile.getvalue(), logs.records

    def upstream(self, content_type, body=PAGE, status=200):
        return credential_proxy.ApiRelayResponse(status=status, content_type=content_type, body=body)

    def verdicts(self, records):
        return [
            (record.getMessage().split(" request_id=", 1)[0], getattr(record, credential_proxy.AUDIT_EXTRA_KEY)["status"])
            for record in records
            if hasattr(record, credential_proxy.AUDIT_EXTRA_KEY)
        ]

    def assert_the_502_of_the_relay(self, sent, written, records, upstream_status):
        """The whole answer, no byte of the upstream body, the line with the upstream's status, the verdict."""
        self.assertEqual(
            (
                502,
                {
                    "error": credential_proxy.API_RELAY_REPLY_NOT_JSON_MESSAGE,
                    "code": credential_proxy.API_RELAY_UPSTREAM_UNEXPECTED_CODE,
                },
            ),
            sent["refused"],
        )
        self.assertEqual((None, {}, b""), (sent["status"], sent["headers"], written))
        messages = [record.getMessage() for record in records]
        self.assertFalse(any(self.PAGE.decode().strip() in message for message in messages), messages)
        self.assertFalse(any("api forwarded" in message for message in messages), messages)
        self.assertEqual(
            [("api", credential_proxy.AUDIT_STATUS_STARTED), ("api reply not json", credential_proxy.AUDIT_STATUS_FAILED)],
            self.verdicts(records),
            messages,
        )
        verdict = next(record for record in records if record.getMessage().startswith("api reply not json "))
        self.assertRegex(
            verdict.getMessage(),
            rf"^api reply not json request_id=[0-9a-f-]{{36}} host={MONITORING_HOST} "
            rf"rule=gcp\.api\.monitoring\.timeseries-list status={upstream_status}$",
        )
        # A warning, as each other answer that the relay does not pass on, and
        # the audit record has the time that the upstream took.
        self.assertEqual(logging.WARNING, verdict.levelno)
        self.assertIn("duration_ms", getattr(verdict, credential_proxy.AUDIT_EXTRA_KEY))

    def assert_relayed(self, sent, written, records, upstream_answer, content_type):
        """The upstream's status and bytes, and `content_type` as the one `Content-Type` (None: no such header)."""
        self.assertIsNone(sent["refused"])
        self.assertEqual((upstream_answer.status, upstream_answer.body), (sent["status"], written))
        headers = {"Content-Length": str(len(upstream_answer.body))}
        if content_type is not None:
            headers["Content-Type"] = content_type
        # The headers of the handler, and no other.
        self.assertEqual(headers, sent["headers"])
        self.assertEqual(
            [("api", credential_proxy.AUDIT_STATUS_STARTED), ("api forwarded", credential_proxy.AUDIT_STATUS_COMPLETED)],
            self.verdicts(records),
        )

    def assert_relayed_as_it_came(self, sent, written, records, upstream_answer):
        """The upstream's status, its `Content-Type` as it came (none when it sent none) and its bytes."""
        self.assert_relayed(sent, written, records, upstream_answer, upstream_answer.content_type or None)

    def assert_relayed_with_the_type_of_the_relay(self, sent, written, records, upstream_answer):
        """For a role of the set: the relay's own type with a body, no type with no body, and the upstream's bytes."""
        self.assert_relayed(
            sent, written, records, upstream_answer, "application/json" if upstream_answer.body else None
        )

    def test_the_two_roles_of_the_set_are_the_roles_of_these_tests(self):
        self.assertEqual(frozenset(self.SET_ROLES), credential_proxy.REDACTED_OUTPUT_ROLES)

    def test_a_body_of_another_type_or_of_no_type_is_a_502_for_each_role_of_the_set(self):
        for role in self.SET_ROLES:
            for content_type in self.OTHER_TYPES:
                with self.subTest(role=role, content_type=content_type):
                    sent, written, records = self.answer_for(role, self.upstream(content_type))
                    self.assert_the_502_of_the_relay(sent, written, records, 200)

    def test_an_error_answer_with_a_body_of_another_type_is_a_502_and_the_line_keeps_its_status(self):
        for role in self.SET_ROLES:
            for status in (400, 403, 404, 429, 500, 503):
                with self.subTest(role=role, status=status):
                    sent, written, records = self.answer_for(role, self.upstream("text/html", status=status))
                    self.assert_the_502_of_the_relay(sent, written, records, status)

    def test_a_body_of_the_json_type_is_relayed_to_each_role_of_the_set(self):
        # With the relay's own `Content-Type`: no parameter and no letter case of the upstream's header.
        for role in self.SET_ROLES:
            for content_type in self.JSON_TYPES:
                with self.subTest(role=role, content_type=content_type):
                    upstream_answer = self.upstream(content_type, body=self.JSON_PAGE)
                    sent, written, records = self.answer_for(role, upstream_answer)
                    self.assert_relayed_with_the_type_of_the_relay(sent, written, records, upstream_answer)

    def test_an_error_answer_of_the_json_type_is_relayed_to_each_role_of_the_set(self):
        error = b'{"error": {"code": 403, "message": "the caller has no permission"}}'
        for role in self.SET_ROLES:
            with self.subTest(role=role):
                upstream_answer = self.upstream("application/json; charset=UTF-8", body=error, status=403)
                sent, written, records = self.answer_for(role, upstream_answer)
                self.assert_relayed_with_the_type_of_the_relay(sent, written, records, upstream_answer)

    def test_an_answer_with_no_body_is_relayed_to_each_role_of_the_set_for_each_type(self):
        # With no `Content-Type`: the relay sends its own type with a body alone.
        for role in self.SET_ROLES:
            for content_type in ("text/html", "text/plain; charset=UTF-8", "application/octet-stream", "application/json", ""):
                for status in (200, 204, 404):
                    with self.subTest(role=role, content_type=content_type, status=status):
                        upstream_answer = self.upstream(content_type, body=b"", status=status)
                        sent, written, records = self.answer_for(role, upstream_answer)
                        self.assert_relayed_with_the_type_of_the_relay(sent, written, records, upstream_answer)

    def test_a_role_of_the_set_gets_the_type_of_the_relay_for_an_upstream_header_with_parameters(self):
        # For an upstream header with parameters a role of the set gets the
        # relay's own type with a body and no type with none; the shell gets
        # the value as it came.
        parameter = "a-parameter-of-the-stand-in-upstream"
        content_type = f"application/json; charset=UTF-8; note={parameter}"
        for role in self.SET_ROLES:
            for body in (self.JSON_PAGE, b""):
                with self.subTest(role=role, body=body):
                    sent, written, records = self.answer_for(role, self.upstream(content_type, body=body))
                    expected = {"Content-Length": str(len(body))}
                    if body:
                        expected["Content-Type"] = credential_proxy.API_RELAY_REPLY_JSON_TYPE
                    self.assertEqual((None, 200, expected, body), (sent["refused"], sent["status"], sent["headers"], written))
                    self.assertNotIn(parameter, repr(sent["headers"]))
                    self.assertFalse(any(parameter in record.getMessage() for record in records))
        for body in (self.JSON_PAGE, b""):
            with self.subTest(role=credential_proxy.CALLER_ROLE_SHELL, body=body):
                sent, written, _ = self.answer_for(credential_proxy.CALLER_ROLE_SHELL, self.upstream(content_type, body=body))
                self.assertEqual(
                    (None, 200, {"Content-Type": content_type, "Content-Length": str(len(body))}, body),
                    (sent["refused"], sent["status"], sent["headers"], written),
                )

    def test_the_shell_role_gets_each_answer_as_it_came(self):
        # The type, the status and the bytes of the upstream, for each type of the two lists.
        for content_type in self.OTHER_TYPES + self.JSON_TYPES:
            for status in (200, 403):
                with self.subTest(content_type=content_type, status=status):
                    upstream_answer = self.upstream(content_type, status=status)
                    sent, written, records = self.answer_for(credential_proxy.CALLER_ROLE_SHELL, upstream_answer)
                    self.assert_relayed_as_it_came(sent, written, records, upstream_answer)

    def test_the_media_type_is_read_with_no_parameter_and_in_each_letter_case(self):
        for content_type in self.JSON_TYPES:
            with self.subTest(content_type=content_type):
                self.assertTrue(credential_proxy.is_json_content_type(content_type))
        for content_type in self.OTHER_TYPES:
            with self.subTest(content_type=content_type):
                self.assertFalse(credential_proxy.is_json_content_type(content_type))


if __name__ == "__main__":
    unittest.main()
