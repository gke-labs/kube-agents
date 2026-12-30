#!/usr/bin/env python3
"""Mutation-verify the conformance suite: delete a control, expect red.

If deleting a control leaves the suite green, the test does not exist. Slice 2a
shipped a whole gate that could be removed with its suite byte-identical, and
only a dedicated task caught it -- so this is the property the conformance
suite is graded on, not test count.

Each mutation names the control it removes and the test it must break. The run
applies one mutation at a time to the working tree, runs the suite, restores
the file with `git checkout`, and reports:

    KILLED   the named test failed. The test is real.
    SURVIVED the named test still passed. The test is theatre -- fix it.
    NOISY    the mutation broke something other than the named test as well.
             Not a failure, but worth reading: it usually means two assertions
             overlap, and occasionally means the mutation was blunter than
             intended.

An expected failure that a mutation turns into an *unexpected success* also
counts as KILLED: the recorded gap moved, which is exactly the signal wanted.

Usage:
    python3 hack/conformance-mutations.py            # every mutation
    python3 hack/conformance-mutations.py --list
    python3 hack/conformance-mutations.py --summary  # counts, nothing run
    python3 hack/conformance-mutations.py -k C1      # substring filter on the id

The tree must be clean. It edits tracked files in place and restores them, so a
dirty tree risks losing work -- it refuses rather than guessing.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


@dataclasses.dataclass(frozen=True)
class Mutation:
    """One removed control, and the test that has to notice."""

    id: str
    path: str
    #: (old, new), applied as a single str.replace of the first occurrence.
    edit: tuple[str, str]
    #: Substring matching the test name that must go red.
    kills: str
    #: What the mutation is pretending to be: a plausible bad change, not noise.
    pretext: str
    #: True for a mutation that must NOT be caught. A suite that goes red on a
    #: harmless change is a suite people learn to override, so a no-op edit is
    #: run as a control on the harness itself: SURVIVED is the pass for these
    #: and KILLED is the failure. `--summary` names the current ones.
    must_survive: bool = False


MUTATIONS: list[Mutation] = [
    # ---- A. Authority ---------------------------------------------------
    Mutation(
        "A3-creator-stamp-on-update-too",
        "k8s-operator/config/admission/agentschedule-creator-policy.yaml",
        ("          request.operation == 'CREATE')\n", "          true)\n"),
        "test_A3_a_listed_gateway_stamps_a_creator_on_create_alone",
        "let the schedule tool's writer re-stamp a creator on update too, as "
        "an adoption -- it could then change created-by-subject and move "
        "anyone's schedule to another person",
    ),
    Mutation(
        "A3-creator-spec-change-drops-the-equality",
        "k8s-operator/config/admission/agentschedule-creator-policy.yaml",
        ("          variables.creatorKeys.all(k, k in variables.newAnnotations && k in variables.oldAnnotations &&\n"
         "            variables.newAnnotations[k] == variables.oldAnnotations[k]))\n",
         "          variables.creatorKeys.all(k, k in variables.newAnnotations))\n"),
        "test_A3_a_listed_gateway_changes_a_spec_only_with_the_creator_unchanged",
        "require only that a gateway's spec change keeps a creator, not the "
        "same one -- a rewrite could then name someone else as its creator",
    ),
    Mutation(
        "A3-creator-policy-allows-a-missing-list",
        "k8s-operator/config/admission/agentschedule-creator-policy.yaml",
        ("    parameterNotFoundAction: Deny\n", "    parameterNotFoundAction: Allow\n"),
        "test_A3_the_binding_asks_for_its_own_namespaces_list_and_denies_without_it",
        "let schedules be written in a namespace before the operator writes "
        "its runner list -- a missing list then switches the creator rules off",
    ),
    Mutation(
        "A3-creator-policy-reads-one-namespaces-list",
        "k8s-operator/config/admission/agentschedule-creator-policy.yaml",
        ("    name: kube-agents-schedule-runners\n", "    name: kube-agents-schedule-runners\n    namespace: kubeagents-system\n"),
        "test_A3_the_binding_asks_for_its_own_namespaces_list_and_denies_without_it",
        "point every namespace at the release namespace's runner list, so it "
        "is written once -- one namespace's gateways would then run everyone's",
    ),
    Mutation(
        "A3-schedule-runners-wildcard-in-a-chart-role",
        "charts/kube-agents/templates/platform-agent-cr-cleanup.yaml",
        ('    resources: ["platformagents", "agentprofiles"]\n', '    resources: ["*"]\n'),
        "test_A3_only_the_operator_may_write_a_namespaces_schedule_runners",
        "let the uninstall hook delete every kube-agents kind it finds, rather "
        "than list each one -- the wildcard also hands it writes on the "
        "run-now exemption list",
    ),
    Mutation(
        "A3-schedule-runners-name-the-model-pods-account",
        "k8s-operator/internal/controller/schedule_runners.go",
        ("agent.Namespace, a2aGatewayName(agent))", "agent.Namespace, gatewayServiceAccountName(agent))"),
        "test_A3_the_list_names_the_a2a_gateways_account_never_the_model_pods",
        "list the agent's gateway account by the helper with gateway in its "
        "name -- the main agent pod's, where the model runs, rather than the "
        "A2A gateway's",
    ),
    Mutation(
        "A3-schedule-runners-written-by-the-gateway",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("  name: platformagent-a2a-gateway\n  namespace: kubeagents-system\n  ownerReferences:\n    - apiVersion: kubeagents.x-k8s.io/v1alpha1\n      blockOwnerDeletion: true\n      controller: true\n      kind: PlatformAgent\n      name: platformagent\n      uid: \"\"\nrules:\n",
         "  name: platformagent-a2a-gateway\n  namespace: kubeagents-system\n  ownerReferences:\n    - apiVersion: kubeagents.x-k8s.io/v1alpha1\n      blockOwnerDeletion: true\n      controller: true\n      kind: PlatformAgent\n      name: platformagent\n      uid: \"\"\nrules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n    resources:\n      - schedulerunners\n    verbs:\n      - update\n"),
        "test_A3_only_the_operator_may_write_a_namespaces_schedule_runners",
        "let the gateway keep its own runner list current, since it is the "
        "identity the list names -- it could then name any identity as a "
        "runner of a creator's schedule",
    ),
    Mutation(
        "A3-a2a-chat-any-caller",
        "agents/platform/scripts/credential_proxy.py",
        ("        if role == CALLER_ROLE_A2A_CHAT and self.a2a_chat_callers and username not in self.a2a_chat_callers:\n",
         "        if False:\n"),
        "test_A3_the_a2a_chat_role_is_the_a2a_gateways_alone",
        "leave the a2a-chat audience to decide, since only the A2A gateway's pod "
        "projects it -- the role is then bound to no identity at all",
    ),
    Mutation(
        "A3-a2a-chat-gateway-any-audience",
        "agents/platform/scripts/credential_proxy.py",
        ("        if username in self.a2a_chat_callers and role not in (CALLER_ROLE_A2A_CHAT, CALLER_ROLE_A2A_REPORTS):\n",
         "        if False:\n"),
        "test_A3_the_a2a_chat_role_is_the_a2a_gateways_alone",
        "let the A2A gateway's account present any audience, since its pod "
        "projects only the a2a-chat one -- the binding then holds in one "
        "direction only",
    ),
    Mutation(
        "A3-a2a-chat-binding-not-rendered",
        "k8s-operator/internal/controller/platformagent_manifests.go",
        ("\t\t\t\t\tcorev1.EnvVar{Name: credentialProxyA2AChatCallersEnvVar, Value: a2aGatewayBrokerCaller(agent)},\n",
         ""),
        "test_A3_the_operator_binds_the_a2a_chat_role_to_the_a2a_gateway",
        "drop the binding from the render, since the broker still confers the "
        "role from the audience -- every install then runs unbound, as an older "
        "operator's does",
    ),
    Mutation(
        "A3-a2a-chat-binding-off-the-exec-tier",
        "k8s-operator/internal/controller/credential_proxy_exec_tier.go",
        ("\tcredentialProxyA2AChatAudienceEnvVar: true,\n",
         "\tcredentialProxyA2AChatAudienceEnvVar: true,\n\tcredentialProxyA2AChatCallersEnvVar:  true,\n"),
        "test_A3_the_exec_tier_keeps_the_a2a_chat_binding",
        "leave the a2a-chat binding off the exec tier beside its audience, since "
        "that tier runs no Chat relay -- the A2A gateway stays an allowed caller "
        "there with no binding to hold it",
    ),
    Mutation(
        "A3-exec-tier-keeps-a-third-secret-volume",
        "k8s-operator/internal/controller/credential_proxy_exec_tier.go",
        ("v.Name != outboundCAVolumeName && v.Name != profileIdentitiesVolumeName {",
         "v.Name != outboundCAVolumeName && v.Name != profileIdentitiesVolumeName && "
         "!(len(v.Name) >= len(forgeCredentialsVolumePrefix) && "
         "v.Name[:len(forgeCredentialsVolumePrefix)] == forgeCredentialsVolumePrefix) {"),
        "test_A3_the_exec_tier_keeps_only_two_secret_volumes",
        "keep the forge credentials' Secret volumes on the exec tier too, for "
        "brokered git -- every exec pod then mounts every forge credential",
    ),
    Mutation(
        "A3-a2a-chat-callers-env-renamed",
        "agents/platform/scripts/credential_proxy.py",
        ('A2A_CHAT_CALLERS_ENV = "CREDENTIAL_PROXY_A2A_CHAT_CALLERS"\n',
         'A2A_CHAT_CALLERS_ENV = "CREDENTIAL_PROXY_A2A_CHAT_CALLER"\n'),
        "test_A3_the_operator_binds_the_a2a_chat_role_to_the_a2a_gateway",
        "rename the broker's env constant, since its own tests read the same "
        "constant -- the operator's render is then read by nothing and the "
        "binding silently drops",
    ),
    Mutation(
        "A3-profile-scope-declared-as-true",
        "k8s-operator/internal/controller/shell_sandbox_manifests.go",
        ('\tprofileWorkerScopeDeclared = "profile-task"\n',
         '\tprofileWorkerScopeDeclared = "true"\n'),
        "test_A3_a_profile_workers_collector_run_without_scope_flags_refuses_and_sweeps_nothing",
        "give a profile worker the sandbox's own value, since both mean the run "
        "must be handed its scope -- and a flagless run is then sent to a "
        "fleet_scope tool the worker doesn't have",
    ),
    Mutation(
        "A3-profile-scope-declared-unset",
        "k8s-operator/internal/controller/agentprofile_pool.go",
        ("\t\t{Name: envScopeDeclared, Value: profileWorkerScopeDeclared},\n", ""),
        "test_A3_a_profile_workers_collector_run_without_scope_flags_refuses_and_sweeps_nothing",
        "leave the profile worker's scope signal off, since every prompt passes "
        "its project -- a run that doesn't then falls back to the active gcloud "
        "project and the projects listing",
    ),
    Mutation(
        "A3-profile-scope-declared-unread",
        "agents/platform/scripts/fleet_scope_args.py",
        ("    return _scope_declared_value() in (SCOPE_DECLARED_TRUE, SCOPE_DECLARED_PROFILE_TASK)\n",
         "    return _scope_declared_value() == SCOPE_DECLARED_TRUE\n"),
        "test_A3_a_profile_workers_collector_run_without_scope_flags_refuses_and_sweeps_nothing",
        "read only the sandbox's value, as before -- a profile worker's flagless "
        "run then enumerates as if nothing were declared",
    ),
    Mutation(
        "A3-profile-task-project-refused",
        "agents/platform/scripts/fleet_scope_args.py",
        ("        if self.task_scoped:\n            # A profile task's one project", "        if False:\n            # A profile task's one project"),
        "test_A3_a_profile_workers_collector_run_without_scope_flags_refuses_and_sweeps_nothing",
        "refuse a profile task's --project as the sandbox does, since neither carries the "
        "scope flags -- and the compliance fan-out's child command, which names its one "
        "project, then never runs",
    ),
    Mutation(
        "A3-profile-context-unchecked",
        "agents/platform/scripts/task_confinement.py",
        ("    for value in contexts:\n        if value != target.context_name:\n",
         "    for value in contexts:\n        if False:\n"),
        "test_A3_a_profile_call_outside_its_tasks_target_is_refused",
        "trust a profile worker's --context, since the managed kubeconfig only "
        "holds one context anyway -- until the broker regenerates the one it names",
    ),
    Mutation(
        "A3-profile-quota-consumer-optional",
        "agents/platform/scripts/task_confinement.py",
        ("        if len(consumers) != 1:\n", "        if False:\n"),
        "test_A3_a_profile_quota_read_names_its_tasks_project_as_the_consumer",
        "let a profile task's quota read run without --consumer, since the broker "
        "already put the task's --project on it and the read-only policy asks for "
        "a consumer anyway -- --project does not choose whose quotas come back",
    ),
    Mutation(
        "A3-profile-quota-consumer-left-to-the-scan",
        "agents/platform/scripts/task_confinement.py",
        ('        if value != f"projects/{target.project}":\n            raise ConfinementRefusal(\n'
         '                f"{GCLOUD_QUOTA_CONSUMER_FLAG} must be',
         '        if False:\n            raise ConfinementRefusal(\n'
         '                f"{GCLOUD_QUOTA_CONSUMER_FLAG} must be'),
        "test_A3_a_profile_quota_read_names_its_tasks_project_as_the_consumer",
        "leave the consumer to the scan for projects/<id> in every argument, which "
        "already refuses another project -- it reads the task's project out of "
        "a value that names more than one",
    ),
    Mutation(
        "A3-profile-quota-service-left-to-the-policy",
        "agents/platform/scripts/task_confinement.py",
        ("        if len(services) != 1 or services[0] not in GCLOUD_PROFILE_QUOTA_SERVICES:\n",
         "        if False:\n"),
        "test_A3_a_profile_quota_read_names_its_tasks_project_as_the_consumer",
        "leave --service to the read-only policy, which holds every caller to the "
        "compute service already -- a service added there for the shell then "
        "reaches every profile task too",
    ),
    Mutation(
        "A3-profile-logging-read-clause-dropped",
        "agents/platform/scripts/credential_proxy.py",
        ("        return cluster_metadata_scope.without_namespace_logs(argv, namespaces)\n",
         "        return argv\n"),
        "test_A3_a_profile_logging_read_leaves_out_the_logs_of_the_profile_and_platform_namespaces",
        "pass a profile task's logging read on with the filter it wrote, since "
        "the task's project confinement already bounds it -- the project is the "
        "install's own for a task on the install's cluster",
    ),
    Mutation(
        "A3-profile-log-rule-unwired",
        "agents/platform/scripts/credential_proxy.py",
        ("                argv = withhold_own_logs(argv, principal.workload, os.environ)\n",
         "                pass\n"),
        "test_A3_the_exec_route_holds_a_profile_call_to_the_log_read_rule_before_confinement",
        "drop the call from the exec route while the helper and its tests stay, "
        "since confinement runs right after it -- confinement holds the project "
        "and the cluster, and neither is the namespace",
    ),
    Mutation(
        "A3-profile-kubectl-logs-unchecked",
        "agents/platform/scripts/credential_proxy.py",
        ("    task_confinement.check_log_namespaces(argv, namespaces)\n",
         "    pass\n"),
        "test_A3_a_profile_kubectl_logs_in_the_profile_or_platform_namespace_is_refused",
        "leave kubectl logs to the logging filter's clause, since that is where "
        "the log rule lives -- kubectl reads the same container logs from the "
        "API server with no filter at all",
    ),
    Mutation(
        "A3-profile-no-credential-runs",
        "agents/platform/scripts/task_confinement.py",
        ("    if target is None:\n        if not local:\n            raise ConfinementRefusal(\n"
         "                \"this profile task has no target cluster",
         "    if target is None:\n        if False:\n            raise ConfinementRefusal(\n"
         "                \"this profile task has no target cluster"),
        "test_A3_a_profile_caller_without_a_task_credential_reaches_no_cluster",
        "let a profile worker with no credential run as a session would, on "
        "the host cluster, so a task the dispatcher gave no target still works",
    ),
    Mutation(
        'A3-cluster-task-plural-location-flag',
        'agents/platform/scripts/task_confinement.py',
        ('        if name in GCLOUD_PLURAL_LOCATION_FLAGS:\n',
         '        if False and name in GCLOUD_PLURAL_LOCATION_FLAGS:\n'),
        'test_A3_a_cluster_task_names_one_location_at_a_time',
        'let --zones or --regions through under a cluster target, parsed for arity only, so one read names every location of the project',
    ),
    Mutation(
        'A3-cluster-task-region-positional',
        'agents/platform/scripts/task_confinement.py',
        ('    if not project_task and command in GCLOUD_REGION_POSITIONAL_COMMANDS:\n',
         '    if False and not project_task and command in GCLOUD_REGION_POSITIONAL_COMMANDS:\n'),
        'test_A3_a_cluster_tasks_region_positional_is_its_own_region',
        "read a region positional as free text, so a regions describe names any region of the project",
    ),
    Mutation(
        'A3-cluster-task-location-in-a-path',
        'agents/platform/scripts/task_confinement.py',
        ('        if location != target.location and not _location_contained(command, location, target):\n',
         '        if False and location != target.location and not _location_contained(command, location, target):\n'),
        'test_A3_a_location_in_a_resource_path_is_held_as_a_flag_is',
        'read a zones/ or regions/ segment of a resource path as free text, so a self-link names any location. '
        'NOISY by construction against the fleet rollout row, which refuses global in a zones/ segment',
    ),
    Mutation(
        'A3-cluster-task-locations-segment-unread',
        'agents/platform/scripts/task_confinement.py',
        ('    for location in _EMBEDDED_LOCATIONS_SEGMENT.findall(value):\n',
         '    for location in []:\n'),
        'test_A3_a_locations_segment_names_the_targets_location_its_region_or_global',
        'read a locations/ segment of a resource path as free text, so a resource name names any location',
    ),
    Mutation(
        'A3-cluster-task-locations-segment-any-region',
        'agents/platform/scripts/task_confinement.py',
        ('        if location not in {target.location, _region_of(target.location), _GLOBAL_LOCATION}:\n',
         '        if location not in {target.location, _region_of(target.location), _GLOBAL_LOCATION} and not _REGION_FORM.match(location):\n'),
        'test_A3_a_locations_segment_names_the_targets_location_its_region_or_global',
        'let a locations/ segment name any region, not only the target\'s',
    ),
    Mutation(
        'A3-cluster-task-locations-segment-wildcard',
        'agents/platform/scripts/task_confinement.py',
        ('        if location not in {target.location, _region_of(target.location), _GLOBAL_LOCATION}:\n',
         '        if location not in {target.location, _region_of(target.location), _GLOBAL_LOCATION, "-"}:\n'),
        'test_A3_a_locations_segment_names_the_targets_location_its_region_or_global',
        'let a locations/ segment name every location at once',
    ),
    Mutation(
        'A3-cluster-task-global-for-every-read',
        'agents/platform/scripts/task_confinement.py',
        ('    return command in GCLOUD_GLOBAL_LOCATION_COMMANDS and name == GCLOUD_GLOBAL_LOCATION_FLAG and value == _GLOBAL_LOCATION\n',
         '    return name == GCLOUD_GLOBAL_LOCATION_FLAG and value == _GLOBAL_LOCATION\n'),
        'test_A3_only_the_fleet_rollout_reads_may_name_global',
        'let every confined read name --location=global, not only the fleet rollout reads. NOISY by '
        'construction against the recommender containment row, which also refuses global for a recommender read',
    ),
    Mutation(
        'A3-cluster-task-global-through-any-location-flag',
        'agents/platform/scripts/task_confinement.py',
        ('    return command in GCLOUD_GLOBAL_LOCATION_COMMANDS and name == GCLOUD_GLOBAL_LOCATION_FLAG and value == _GLOBAL_LOCATION\n',
         '    return command in GCLOUD_GLOBAL_LOCATION_COMMANDS and value == _GLOBAL_LOCATION\n'),
        'test_A3_only_the_fleet_rollout_reads_may_name_global',
        'let the fleet rollout reads name global through --zone, --region or -z, not only --location',
    ),
    Mutation(
        'A3-cluster-task-locations-segment-after-slash-only',
        'agents/platform/scripts/task_confinement.py',
        ('_EMBEDDED_LOCATIONS_SEGMENT = re.compile(r"(?:^|[^A-Za-z0-9_-])locations/',
         '_EMBEDDED_LOCATIONS_SEGMENT = re.compile(r"(?:^|/)locations/'),
        'test_A3_a_locations_segment_names_the_targets_location_its_region_or_global',
        'read a locations segment only at the start of a value or after a slash',
    ),
    Mutation(
        'A3-cluster-task-capacity-zone-policy',
        'agents/platform/scripts/task_confinement.py',
        ('        if region is None or match is None or match.group(1) != region:\n',
         '        if False and (region is None or match is None or match.group(1) != region):\n'),
        'test_A3_capacity_advice_zone_policy_names_only_zones_of_the_tasks_region',
        "let capacity advice's zone policy name zones of any region",
    ),
    Mutation(
        'A3-cluster-task-capacity-contains-any-region',
        'agents/platform/scripts/task_confinement.py',
        ('        return bool(_ZONE_FORM.match(target.location)) and bool(_REGION_FORM.match(value)) and value == _region_of(target.location)\n',
         '        return bool(_REGION_FORM.match(value))\n'),
        'test_A3_capacity_advice_may_name_a_zonal_clusters_region_and_nothing_wider',
        'let capacity advice name any region, not only the zonal cluster\'s own',
    ),
    Mutation(
        'A3-cluster-task-capacity-no-form-check',
        'agents/platform/scripts/task_confinement.py',
        ('_REGION_FORM = re.compile(r"\\A[a-z]+-[a-z]+[0-9]+\\Z")\n',
         '_REGION_FORM = re.compile(r"\\A.*\\Z")\n'),
        'test_A3_capacity_advice_may_name_a_zonal_clusters_region_and_nothing_wider',
        'contain a location of any form, not only the public region form',
    ),
    Mutation(
        'A3-cluster-task-recommender-contains-any-zone',
        'agents/platform/scripts/task_confinement.py',
        ('        return bool(_REGION_FORM.match(target.location)) and zone is not None and zone.group(1) == target.location\n',
         '        return zone is not None\n'),
        'test_A3_recommender_results_may_name_a_zone_of_a_regional_clusters_region_and_nothing_wider',
        "let recommender results name a zone of any region, or one under a zonal target",
    ),
    Mutation(
        'A3-cluster-task-containment-for-every-read',
        'agents/platform/scripts/task_confinement.py',
        ('    if command in GCLOUD_ZONE_OF_REGION_COMMANDS:\n        zone = _ZONE_FORM.match(value)\n',
         '    if True:\n        zone = _ZONE_FORM.match(value)\n'),
        'test_A3_every_other_read_holds_its_location_to_the_targets_exactly',
        'contain a zone of the region for every confined read, not only the recommender',
    ),
    Mutation(
        'A3-project-task-other-project-in-a-path',
        'agents/platform/scripts/task_confinement.py',
        ('    for project in _EMBEDDED_PROJECT.findall(value):\n        if project != target.project:',
         '    for project in _EMBEDDED_PROJECT.findall(value):\n        if False and project != target.project:'),
        'test_A3_a_project_task_call_naming_another_project_is_refused',
        'read a projects/<id> path as free text, so a describe or a logging read names any project',
    ),
    Mutation(
        'A3-project-task-runs-kubectl',
        'agents/platform/scripts/task_confinement.py',
        ('        if not local:\n            raise ConfinementRefusal(\n                f"this profile task\'s target is project {target.project} and no cluster, so kubectl reaches',
         '        if False:\n            raise ConfinementRefusal(\n                f"this profile task\'s target is project {target.project} and no cluster, so kubectl reaches'),
        'test_A3_a_project_task_gets_no_kubectl_and_no_cluster_credential',
        "let a project task's kubectl run isolated rather than refused, so a project-wide kubectl looks harmless",
    ),
    Mutation(
        'A3-project-task-location-left-to-a-default',
        'agents/platform/scripts/task_confinement.py',
        ('    if project_task and command in GCLOUD_PROJECT_TASK_NEEDS_LOCATION:',
         '    if False and project_task and command in GCLOUD_PROJECT_TASK_NEEDS_LOCATION:'),
        'test_A3_a_project_task_names_a_location_where_the_call_needs_one',
        'let a describe or node-pool read with no location run, gcloud filling it from a stored default the broker never sees',
    ),
    Mutation(
        'A3-project-task-empty-location',
        'agents/platform/scripts/task_confinement.py',
        ('            if name in GCLOUD_LOCATION_FLAGS | {GCLOUD_CLUSTER_FLAG} and not value.strip():',
         '            if False and name in GCLOUD_LOCATION_FLAGS | {GCLOUD_CLUSTER_FLAG} and not value.strip():'),
        'test_A3_a_project_task_names_no_empty_location_or_cluster',
        'let an empty --location or --cluster through, gcloud filling it from a stored default the broker never sees',
    ),
    Mutation(
        'A3-project-task-member-lookup',
        'agents/platform/scripts/task_confinement.py',
        ('        if command in GCLOUD_PROJECT_TASK_REFUSED_COMMANDS:',
         '        if False and command in GCLOUD_PROJECT_TASK_REFUSED_COMMANDS:'),
        'test_A3_a_project_task_makes_no_member_lookup',
        'give a project task the Shared VPC and Metrics Scope lookups a cluster task has, which name other projects',
    ),
    Mutation(
        'A3-project-task-scope-above-a-project',
        'agents/platform/scripts/task_confinement.py',
        ('        if name in GCLOUD_ORG_SCOPE_FLAGS:',
         '        if False and name in GCLOUD_ORG_SCOPE_FLAGS:'),
        'test_A3_a_project_task_reads_no_projectless_surface_and_no_scope_above_a_project',
        'admit --organization beside a project read, since the command itself is on the confined list',
    ),
    Mutation(
        'A3-project-task-relay-read',
        'agents/platform/scripts/credential_proxy.py',
        ('    if not isinstance(target, ClusterTarget):\n        return task_confinement.RULE_TASK_TARGET, PROFILE_API_RELAY_PROJECT_TASK\n',
         '    if False:\n        return task_confinement.RULE_TASK_TARGET, PROFILE_API_RELAY_PROJECT_TASK\n'),
        'test_A3_a_project_task_gets_no_cloud_api_relay_read',
        "let a project task through to the relay's cluster-shaped checks before the broker-surface design decides its grant",
    ),
    Mutation(
        'A3-project-task-excluded-project-runs',
        'agents/platform/scripts/scope_exclude.py',
        ('            if project_excluded(project, patterns):',
         '            if False and project_excluded(project, patterns):'),
        'test_A3_an_excluded_project_runs_no_project_task',
        'check only excluded clusters for a project task, as the broker did before, so an excluded project gets a task',
    ),
    Mutation(
        'A3-project-task-runs-under-hold-all',
        'agents/platform/scripts/scope_exclude.py',
        ('        self.holds.check_all()\n',
         '        pass\n'),
        'test_A3_a_hold_on_every_cluster_stops_a_project_task_and_one_on_a_cluster_does_not',
        'skip the holds for a project task because it names no cluster, so spec.hold.all leaves its reads running',
    ),
    Mutation(
        'A3-project-task-listing-unfiltered',
        'agents/platform/scripts/credential_proxy.py',
        ('LISTING_FILTERED_ROLES = frozenset({CALLER_ROLE_SESSION, CALLER_ROLE_PROFILE})',
         'LISTING_FILTERED_ROLES = frozenset({CALLER_ROLE_SESSION})'),
        'test_A3_a_project_task_lists_and_reads_no_excluded_cluster',
        "drop the profile role from the listing filter, so a project task's clusters list shows an excluded cluster",
    ),
    Mutation(
        "A3-profile-reaches-forge",
        "agents/platform/scripts/credential_proxy.py",
        ('    ("/v1/forge/", (CALLER_ROLE_SHELL,)),\n',
         '    ("/v1/forge/", (CALLER_ROLE_SHELL, CALLER_ROLE_PROFILE)),\n'),
        "test_A3_the_profile_role_reaches_exec_mcp_vcs_the_api_relay_and_the_audit_reports_alone",
        "let a profile worker refresh the forge credential the way the shell "
        "does, since it already reaches the version-control routes",
    ),
    Mutation(
        "A3-profile-reaches-the-watcher-route",
        "agents/platform/scripts/credential_proxy.py",
        ("    (watcher_policy.WATCHER_GCP_PREFIX, (CALLER_ROLE_WATCHER,)),\n",
         "    (watcher_policy.WATCHER_GCP_PREFIX, (CALLER_ROLE_WATCHER, CALLER_ROLE_PROFILE)),\n"),
        "test_A3_the_profile_role_reaches_exec_mcp_vcs_the_api_relay_and_the_audit_reports_alone",
        "let a profile worker call Google through the watchers' route as well, "
        "since it reaches the Cloud API relay: that route has no profile check, "
        "and it serves the GKE cluster reads the relay keeps from a profile",
    ),
    Mutation(
        "A3-unattended-permit-for-a-canary",
        "agents/platform/scripts/credential_proxy.py",
        ("    if schedule.endswith(UNATTENDED_WRITE_CANARY_SUFFIX):\n",
         "    if False:\n"),
        "test_A3_the_canary_rule_refuses_the_unattended_write_permit_for_a_canary_schedules_trigger",
        "leave a canary to the operator's table, which is to have no canary row, "
        "so the broker has no rule of its own on the schedule name",
    ),
    Mutation(
        "A3-unattended-permit-stream-not-held",
        "agents/platform/scripts/credential_proxy.py",
        ("        or (stream and stream != schedule)\n    ):\n",
         "    ):\n"),
        "test_A3_the_canary_rule_refuses_the_unattended_write_permit_for_a_canary_schedules_trigger",
        "read the schedule name from the trigger's name alone, since the verifier "
        "holds a stream equal to it -- so a trigger that names two schedules passes on one",
    ),
    Mutation(
        "A3-unattended-permit-unreadable-schedule",
        "agents/platform/scripts/credential_proxy.py",
        ("        or not re.fullmatch(_REPORT_AUDIT_ID, schedule)\n",
         "        or not schedule\n"),
        "test_A3_the_canary_rule_refuses_the_unattended_write_permit_for_a_canary_schedules_trigger",
        "pass each schedule name that is not empty to the suffix check, "
        "trusting the verifier to have held the name to a label",
    ),
    Mutation(
        "A3-unattended-permit-long-schedule-name",
        "agents/platform/scripts/credential_proxy.py",
        ("        or not re.fullmatch(_REPORT_AUDIT_ID, schedule)\n"
         "        or len(schedule) > UNATTENDED_WRITE_SCHEDULE_NAME_MAX\n",
         "        or not re.fullmatch(_REPORT_AUDIT_ID, schedule)\n"),
        "test_A3_the_canary_rule_refuses_the_unattended_write_permit_for_a_canary_schedules_trigger",
        "drop the length of a label from the schedule name, since the "
        "characters are held already",
    ),
    Mutation(
        "A3-unattended-permit-with-no-pinned-base",
        "agents/platform/scripts/credential_proxy.py",
        ("        return UNATTENDED_WRITE_NO_PINNED_BASE_REFUSAL\n",
         "        return None\n"),
        "test_A3_the_pinned_base_rule_refuses_an_unattended_proposal_create_off_the_pinned_base",
        "where the install pins no base, hold the target to no branch, as a "
        "confirmed write is held to none there",
    ),
    Mutation(
        "A3-unattended-permit-for-a-target-off-the-pinned-base",
        "agents/platform/scripts/credential_proxy.py",
        ("    if named != pinned_base:\n",
         "    if False:\n"),
        "test_A3_the_pinned_base_rule_refuses_an_unattended_proposal_create_off_the_pinned_base",
        "hold an unattended proposal to a repository that has a pin, and leave "
        "which branch it targets to the forge's own branch rules",
    ),
    Mutation(
        "A3-unattended-permit-for-a-target-that-is-no-branch-name",
        "agents/platform/scripts/credential_proxy.py",
        ("    except providers.WorkspaceError:\n"
         "        return UNATTENDED_WRITE_TARGET_NOT_BASE_REFUSAL\n",
         "    except providers.WorkspaceError:\n"
         "        return None\n"),
        "test_A3_the_pinned_base_rule_refuses_an_unattended_proposal_create_off_the_pinned_base",
        "pass a request with no target on to the verb, which validates a "
        "target where it uses one",
    ),
    Mutation(
        "A3-unattended-permit-target-compared-without-letter-case",
        "agents/platform/scripts/credential_proxy.py",
        ("    if named != pinned_base:\n",
         "    if named.casefold() != pinned_base.casefold():\n"),
        "test_A3_the_pinned_base_rule_refuses_an_unattended_proposal_create_off_the_pinned_base",
        "compare the target with the pin as the pin's repository is compared, "
        "without letter case -- so `Main` passes for a pin of `main`",
    ),
    Mutation(
        "A3-findings-queue-write-for-a-canary-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("    if stream.endswith(UNATTENDED_WRITE_CANARY_SUFFIX):\n",
         "    if False:\n"),
        "test_A3_the_suffix_rule_refuses_a_findings_queue_write_for_a_canary_stream",
        "leave a canary to the table of streams, which is to have no canary row, "
        "so the broker has no rule of its own on the stream's name",
    ),
    Mutation(
        "A3-findings-queue-write-stream-not-held",
        "agents/platform/scripts/credential_proxy.py",
        ("        or (bound and bound != stream)\n    ):\n",
         "    ):\n"),
        "test_A3_the_suffix_rule_refuses_a_findings_queue_write_for_a_canary_stream",
        "read the stream from the trigger's name alone, since the verifier holds "
        "a stream equal to it -- so a trigger that names two streams passes on one",
    ),
    Mutation(
        "A3-findings-queue-write-unreadable-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("        or not re.fullmatch(_REPORT_AUDIT_ID, stream)\n"
         "        or len(stream) > UNATTENDED_WRITE_SCHEDULE_NAME_MAX\n"
         "        or not isinstance(bound, str)\n",
         "        or not stream\n"
         "        or len(stream) > UNATTENDED_WRITE_SCHEDULE_NAME_MAX\n"
         "        or not isinstance(bound, str)\n"),
        "test_A3_the_suffix_rule_refuses_a_findings_queue_write_for_a_canary_stream",
        "pass each stream that is not empty to the suffix check, "
        "trusting the verifier to have held the name to a label",
    ),
    Mutation(
        "A3-findings-queue-write-long-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("        or not re.fullmatch(_REPORT_AUDIT_ID, stream)\n"
         "        or len(stream) > UNATTENDED_WRITE_SCHEDULE_NAME_MAX\n",
         "        or not re.fullmatch(_REPORT_AUDIT_ID, stream)\n"),
        "test_A3_the_suffix_rule_refuses_a_findings_queue_write_for_a_canary_stream",
        "drop the length of a label from the stream, since the "
        "characters are held already",
    ),
    Mutation(
        "A3-unattended-permit-update-of-an-approved-proposal",
        "agents/platform/scripts/vcs_broker.py",
        ("    if approved:\n", "    if False:\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "leave the approvals to the repository's own review rules, since a "
        "repository that takes unattended proposals dismisses stale approvals. "
        "An unattended write then changes a proposal that a person approved",
    ),
    Mutation(
        "A3-unattended-permit-update-of-a-labelled-proposal",
        "agents/platform/scripts/vcs_broker.py",
        ("    if reserved:\n        return UNATTENDED_WRITE_PROPOSAL_LABELLED_REFUSAL", "    if False:\n        return UNATTENDED_WRITE_PROPOSAL_LABELLED_REFUSAL"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "leave the reserved labels to the label rule, which puts none on a "
        "schedule's proposal. A label that a person put there then holds no "
        "unattended write back",
    ),
    Mutation(
        "A3-unattended-permit-update-label-compared-as-written",
        "agents/platform/scripts/vcs_broker.py",
        ("    reserved = _reserved_labels_on({PROPOSAL_LABELS_KEY: [label.strip() for label in labels]})\n",
         "    reserved = [label.strip() for label in labels if label.strip() in automerge_eligibility.RESERVED_LABELS]\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "compare each label with the reserved ones as written. A forge that "
        "folds the letter case of a label then shows a reserved label that the "
        "rule does not see",
    ),
    Mutation(
        "A3-unattended-permit-update-label-with-white-space",
        "agents/platform/scripts/vcs_broker.py",
        ("    reserved = _reserved_labels_on({PROPOSAL_LABELS_KEY: [label.strip() for label in labels]})\n",
         "    reserved = _reserved_labels_on({PROPOSAL_LABELS_KEY: labels})\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "give the labels to the compare of the label verbs as they are. That "
        "compare takes no white space off, so a reserved label with a blank "
        "around it is not seen",
    ),
    Mutation(
        "A3-unattended-permit-update-of-an-auto-merge-proposal",
        "agents/platform/scripts/vcs_broker.py",
        ("    if auto_merge:\n", "    if False:\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "read the review and the labels only, as the adapters did before they "
        "had a read of the forge's auto-merge. A proposal that is armed to merge "
        "then takes an unattended write",
    ),
    Mutation(
        "A3-unattended-permit-update-of-a-queued-proposal",
        "agents/platform/scripts/vcs_broker.py",
        ("    if merge_queue:\n", "    if False:\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "take the forge's auto-merge for each way in which a forge merges by "
        "itself. A proposal in the merge queue then takes an unattended write",
    ),
    Mutation(
        "A3-unattended-permit-update-of-a-closed-proposal",
        "agents/platform/scripts/vcs_broker.py",
        ("        if number not in numbers:\n",
         "        if number not in numbers and row.get(BRANCH_PROPOSAL_STATE_KEY) == BRANCH_PROPOSAL_STATES[0]:\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "read the open proposals of the branch only, as the ownership bar does. "
        "A closed proposal with an approval, which a person can open again, then "
        "holds no publish to its branch back",
    ),
    Mutation(
        "A3-unattended-permit-update-reads-the-first-proposal-only",
        "agents/platform/scripts/vcs_broker.py",
        ("            for number in numbers:\n", "            for number in numbers[:1]:\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_of_an_approved_labelled_or_armed_proposal",
        "read the states of one proposal of the branch, since a branch has one "
        "open proposal at most on most forges. A second proposal of the branch "
        "is then not read",
    ),
    Mutation(
        "A3-unattended-permit-update-with-a-read-that-raises",
        "agents/platform/scripts/vcs_broker.py",
        ("            raise ProposalStateRefused(str(unread)) from unread\n", "            return\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "leave the write alone where the adapter cannot read a state, so that a "
        "forge with no such read still takes a schedule's write. A state that "
        "is not read then passes as a state that is not armed",
    ),
    Mutation(
        "A3-unattended-permit-update-on-a-forge-with-no-states-read",
        "agents/platform/scripts/providers/base.py",
        ('        raise ProposalStateUnread(self.name, "the states of a proposal")\n',
         '        return {"labels": [], "approvingReview": False, "autoMerge": False, "mergeQueue": False}\n'),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "give the base class of the adapters an answer with nothing armed, as a "
        "default for a forge that builds no read. Each forge kind with no read "
        "then passes each proposal",
    ),
    Mutation(
        "A3-unattended-permit-update-on-a-forge-with-no-list-read",
        "agents/platform/scripts/providers/base.py",
        ('        raise ProposalStateUnread(self.name, "the proposals of a branch")\n',
         '        return {"proposals": []}\n'),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "give the base class of the adapters an empty list of proposals, as a "
        "default for a forge that builds no read. Each publish on such a forge "
        "then passes with no proposal read",
    ),
    Mutation(
        "A3-unattended-permit-update-with-a-failed-read",
        "agents/platform/scripts/vcs_broker.py",
        ("        except ProposalStateUnread as unread:\n",
         "        except ForgeUnsupported:\n            return\n        except ProposalStateUnread as unread:\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "take a forge that does not serve a read as a forge with nothing to "
        "compare, as the broker does for the login of its credential. A read "
        "that failed in that way then lets the write go on",
    ),
    Mutation(
        "A3-unattended-permit-update-with-a-list-answer-of-another-form",
        "agents/platform/scripts/vcs_broker.py",
        ("                if numbers is None:\n"
         "                    raise ProposalStateRefused(UNATTENDED_WRITE_PROPOSALS_UNREAD_REFUSAL.format(branch=branch))\n",
         "                numbers = numbers or []\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "read a list answer that has not the expected form as a branch with no "
        "proposal, as a reader would that takes each empty answer for an empty "
        "list. No answer of the forge then passes the publish",
    ),
    Mutation(
        "A3-unattended-permit-update-with-a-state-that-is-no-true-or-false",
        "agents/platform/scripts/vcs_broker.py",
        ("        or not all(type(label) is str for label in labels)\n"
         "        or not all(flag is True or flag is False for flag in flags)\n",
         "        or not all(type(label) is str for label in labels)\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "read each of the three states by its truth value. A state that the "
        "adapter did not set then reads as not armed",
    ),
    Mutation(
        "A3-unattended-permit-update-with-no-labels-key",
        "agents/platform/scripts/vcs_broker.py",
        ("    labels = states.get(PROPOSAL_LABELS_KEY)\n", "    labels = states.get(PROPOSAL_LABELS_KEY) or []\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "read an answer with no labels as a proposal with no label, as the "
        "translation of a proposal does. Labels that the adapter did not read "
        "then pass as no reserved label",
    ),
    Mutation(
        "A3-unattended-permit-update-with-no-states-answer",
        "agents/platform/scripts/vcs_broker.py",
        ("    if type(states) is not dict:\n        return UNATTENDED_WRITE_PROPOSAL_UNREAD_REFUSAL.format(number=number)\n",
         "    if type(states) is not dict:\n        return None\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "pass a proposal for which the adapter gives no answer, since no state "
        "of it is armed in that answer. An empty answer of the forge then lets "
        "the write go on",
    ),
    Mutation(
        "A3-unattended-permit-update-with-an-answer-that-is-no-plain-dict",
        "agents/platform/scripts/vcs_broker.py",
        ("    if type(states) is not dict:\n", "    if not isinstance(states, Mapping):\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "take each mapping as an answer, as most readers of a forge answer do. "
        "A mapping that answers a key that it does not hold then reads as a "
        "proposal with nothing armed",
    ),
    Mutation(
        "A3-unattended-permit-update-with-a-label-that-is-no-text",
        "agents/platform/scripts/vcs_broker.py",
        ("        or not all(type(label) is str for label in labels)\n"
         "        or not all(flag is True or flag is False for flag in flags)\n",
         "        or not all(flag is True or flag is False for flag in flags)\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "leave the kind of each label to the compare. A label that is the "
        "forge's own label object, and no text, is then not held as an answer "
        "that was not read",
    ),
    Mutation(
        "A3-unattended-permit-update-for-another-verb",
        "agents/platform/scripts/vcs_broker.py",
        ("            raise ProposalStateRefused(UNATTENDED_WRITE_PROPOSAL_VERB_REFUSAL.format(verb=verb))\n", "            return\n"),
        "test_A3_the_proposal_rule_refuses_an_unattended_update_when_a_read_of_the_proposal_fails",
        "return for a verb that the rule reads no proposal for, since row 8 "
        "names two verbs. A caller that asks the rule for another write then "
        "takes the silence as a pass",
    ),
    Mutation(
        "A3-profile-write-without-permit",
        "agents/platform/scripts/credential_proxy.py",
        ("    if verb in PROFILE_PERMIT_GATED_VCS_VERBS and VCS_PROPOSAL_CREATE_PERMIT not in",
         "    if False and VCS_PROPOSAL_CREATE_PERMIT not in"),
        "test_A3_a_profile_caller_publishes_a_change_only_under_the_permit",
        "admit a profile worker's publish on any task credential, trusting the "
        "persona rule to keep it from opening an unrequested pull request",
    ),
    Mutation(
        "A3-profile-write-under-any-permit",
        "agents/platform/scripts/credential_proxy.py",
        ('    if verb in PROFILE_PERMIT_GATED_VCS_VERBS and VCS_PROPOSAL_CREATE_PERMIT not in getattr(task, "permits", ()):\n',
         '    if verb in PROFILE_PERMIT_GATED_VCS_VERBS and not getattr(task, "permits", ()):\n'),
        "test_A3_a_profile_caller_publishes_a_change_only_under_the_permit",
        "read any permit on the task credential as the write permit, since the "
        "dispatcher mints only one -- while the verifiers accept a second name "
        "that this gate does not read",
    ),
    Mutation(
        "A3-profile-vcs-without-credential",
        "agents/platform/scripts/credential_proxy.py",
        ('    if task is None:\n        return "a profile caller needs a task credential for version control"\n',
         '    if False:\n        return "a profile caller needs a task credential for version control"\n'),
        "test_A3_a_profile_caller_publishes_a_change_only_under_the_permit",
        "let a warm profile pod between tasks read the managed repository, "
        "as the shell does with no per-task identity",
    ),
    Mutation(
        "A3-identity-lists-for-any-role",
        "agents/platform/scripts/credential_proxy.py",
        ('                if role == CALLER_ROLE_PROFILE and verb == "identity" and not payload.get("repository"):\n',
         '                if verb == "identity" and not payload.get("repository"):\n'),
        "test_A3_only_a_profile_learns_the_managed_list_from_identity",
        "answer every caller's repository-less identity with the managed list, "
        "since the names are harmless -- and so hand them to a role that has "
        "capabilities' own gate, or to the socket with no role at all",
    ),
    Mutation(
        "A3-profile-update-not-owned",
        "agents/platform/scripts/credential_proxy.py",
        ("                        self.vcs.require_agent_proposal(verb, payload)\n",
         "                        pass\n"),
        "test_A3_a_permitted_profile_update_reaches_only_the_installs_own_proposals",
        "drop the ownership read on a profile worker's permitted write, trusting "
        "the permit, which names no proposal, to keep it off a person's",
    ),
    Mutation(
        "A3-github-branch-list-without-the-repository-read",
        "agents/platform/scripts/providers/github/forge.py",
        ("            if self.transport == TRANSPORT_THAT_FOLLOWS_A_REDIRECT:\n", "            if False:\n"),
        "test_A3_a_github_list_by_branch_reads_the_named_repository",
        "list the proposals of a branch with no read of the repository first, "
        "as the list with no branch does",
    ),
    Mutation(
        "A3-github-branch-proposals-without-the-repository-read",
        "agents/platform/scripts/providers/github/forge.py",
        ("        if self.transport == TRANSPORT_THAT_FOLLOWS_A_REDIRECT:\n            self._require_the_named_repository(api, repo)\n",
         "        if False:\n            self._require_the_named_repository(api, repo)\n"),
        "test_A3_a_github_list_by_branch_reads_the_named_repository",
        "list the proposals of a branch for the proposal rule with no read of "
        "the repository first, as the read of the states of a proposal does",
    ),
    Mutation(
        "A3-github-branch-list-refusal-logged-at-a-publish",
        "agents/platform/scripts/vcs_broker.py",
        ("        except RepositoryNameDiffers:\n            raise\n", ""),
        "test_A3_a_github_list_by_branch_reads_the_named_repository",
        "log the refusal of the adapter at the list before the push of a "
        "publish, as each other failure of that list is logged",
    ),
    Mutation(
        "A3-profile-write-any-tasks",
        "agents/platform/scripts/credential_proxy.py",
        ("                    refusal, fresh_branch = self._profile_task_bar(principal, verb, payload, task_key)\n",
         "                    refusal, fresh_branch = None, None\n"),
        "test_A3_a_permitted_profile_write_reaches_only_its_own_tasks_work",
        "let a confirmed task write on any open proposal the install owns, since "
        "the permit says a change was asked for -- though not which one",
    ),
    Mutation(
        "A3-profile-publish-on-a-schedules-branch",
        "agents/platform/scripts/vcs_broker.py",
        ("            if schedule_branch_reserved(branch):\n",
         "            if False:\n"),
        "test_A3_a_permitted_profile_write_reaches_no_branch_of_a_schedule",
        "let a confirmed task publish under platform-agent/schedule, a branch "
        "under the install's own prefix like any other",
    ),
    Mutation(
        "A3-profile-create-on-a-schedules-branch",
        "agents/platform/scripts/vcs_broker.py",
        ("            if schedule_branch_reserved(source):\n",
         "            if False:\n"),
        "test_A3_a_permitted_profile_write_reaches_no_branch_of_a_schedule",
        "open a confirmed task's proposal from a schedule's branch, since "
        "publish already refused the branch",
    ),
    Mutation(
        "A3-profile-update-on-a-schedules-branch",
        "agents/platform/scripts/vcs_broker.py",
        ("            if schedule_branch_reserved(head):\n",
         "            if False:\n"),
        "test_A3_a_permitted_profile_write_reaches_no_branch_of_a_schedule",
        "let a confirmed task retitle a schedule's proposal: the install opened "
        "it, so the ownership bar passes it",
    ),
    Mutation(
        "A3-a-schedules-branch-under-the-ownership-rule",
        "agents/platform/scripts/credential_proxy.py",
        ("                            rule = RULE_CALLER_VCS_SCHEDULE_BRANCH\n",
         "                            rule = RULE_CALLER_VCS_OWNERSHIP\n"),
        "test_A3_a_permitted_profile_write_reaches_no_branch_of_a_schedule",
        "answer a schedule's branch under the ownership rule, one refusal being "
        "as good as another in the log",
    ),
    Mutation(
        "A3-practice-label-on-a-schedules-proposal",
        "agents/platform/scripts/vcs_broker.py",
        ("        held = schedule_label_refusal(proposal) if on else None\n",
         "        held = None\n"),
        "test_A3_no_auto_merge_label_goes_on_a_schedules_proposal",
        "judge a schedule's proposal for the auto-merge label like any other "
        "proposal of the install's login",
    ),
    Mutation(
        "A3-risk-label-on-a-schedules-proposal",
        "agents/platform/scripts/vcs_broker.py",
        ("        held = schedule_label_refusal(proposal) if wants_rules else None\n",
         "        held = None\n"),
        "test_A3_no_auto_merge_label_goes_on_a_schedules_proposal",
        "hold the label back in the practice verb alone, though a publish "
        "reaches the risk verb's label write with no label verb",
    ),
    Mutation(
        "A3-risk-label-gate-reads-the-label-answer-from-the-object",
        "agents/platform/scripts/vcs_broker.py",
        ('        if type(bound.forge).text_sets_labels:\n            return False, "on this forge',
         '        if bound.forge.text_sets_labels:\n            return False, "on this forge'),
        "test_A3_the_label_rules_put_no_reserved_label_where_text_can_set_a_label",
        "read the label answer from the forge object, the usual form of an "
        "attribute read, where the label rules read the answer of the class",
    ),
    Mutation(
        "A3-a-schedules-label-on-an-unread-head-branch",
        "agents/platform/scripts/vcs_broker.py",
        ("    if not name or name.startswith(FULL_REF_PREFIX):\n        return SCHEDULE_HEAD_UNREAD_REASON\n",
         "    if not name or name.startswith(FULL_REF_PREFIX):\n        return None\n"),
        "test_A3_no_auto_merge_label_goes_on_a_schedules_proposal",
        "label a proposal whose head branch the forge did not name, an empty "
        "name or a pull ref being under no schedule's prefix",
    ),
    Mutation(
        "A3-a-schedules-ref-not-normalized",
        "agents/platform/scripts/vcs_broker.py",
        ("    name = short_branch(ref.strip()).casefold()\n",
         "    name = ref.strip().casefold()\n"),
        "test_A3_no_auto_merge_label_goes_on_a_schedules_proposal",
        "match the schedule prefix on the ref as written, so a head named with "
        "refs/heads/ in front is outside it",
    ),
    Mutation(
        "A3-a-schedules-branch-in-another-letter-case",
        "agents/platform/scripts/vcs_broker.py",
        ("    name = short_branch(ref.strip()).casefold()\n",
         "    name = short_branch(ref.strip())\n"),
        "test_A3_a_permitted_profile_write_reaches_no_branch_of_a_schedule",
        "match the prefix as git compares refs, byte for byte, though a forge "
        "or a file system that folds case reads Schedule as schedule",
    ),
    Mutation(
        "A3-a-schedules-branch-with-an-empty-part",
        "agents/platform/scripts/vcs_broker.py",
        ("    name = \"/\".join(part for part in name.split(\"/\") if part and part != \".\")\n",
         "    name = name\n"),
        "test_A3_a_permitted_profile_write_reaches_no_branch_of_a_schedule",
        "leave platform-agent//schedule to git, which refuses the refspec "
        "today, though git's own normal form reads it as the schedule's branch",
    ),
    Mutation(
        "A3-profile-create-into-a-schedules-branch",
        "agents/platform/scripts/vcs_broker.py",
        ("            if isinstance(target, str) and schedule_branch_reserved(target):\n",
         "            if False:\n"),
        "test_A3_a_permitted_profile_write_reaches_no_branch_of_a_schedule",
        "hold only the head of a confirmed task's proposal off a schedule's "
        "branch, though a merge writes the target",
    ),
    Mutation(
        "A3-unattended-branch-of-another-stream",
        "agents/platform/scripts/vcs_broker.py",
        ("    stream_prefix = f\"{SCHEDULE_BRANCH_NAMESPACE}/{stream}/\"\n",
         "    stream_prefix = f\"{SCHEDULE_BRANCH_NAMESPACE}/\"\n"),
        "test_A3_the_branch_rule_admits_an_unattended_write_only_under_its_own_streams_prefix",
        "match the schedule namespace alone, since the permit gate is to "
        "hold the trigger to a listed schedule",
    ),
    Mutation(
        "A3-unattended-branch-of-a-longer-stream-name",
        "agents/platform/scripts/vcs_broker.py",
        ("    stream_prefix = f\"{SCHEDULE_BRANCH_NAMESPACE}/{stream}/\"\n",
         "    stream_prefix = f\"{SCHEDULE_BRANCH_NAMESPACE}/{stream}\"\n"),
        "test_A3_the_branch_rule_admits_an_unattended_write_only_under_its_own_streams_prefix",
        "match the stream as the start of the name, so the branches of "
        "drift-audit are the drift schedule's too",
    ),
    Mutation(
        "A3-unattended-branch-with-two-dots",
        "agents/platform/scripts/vcs_broker.py",
        ("    if ref != ref.strip() or \"..\" in ref:\n",
         "    if ref != ref.strip():\n"),
        "test_A3_the_branch_rule_admits_an_unattended_write_only_under_its_own_streams_prefix",
        "leave a name with .. to git, which refuses the refspec today, though "
        "the prefix then matches a name that reads as another stream's",
    ),
    Mutation(
        "A3-unattended-branch-of-a-stream-that-is-no-name",
        "agents/platform/scripts/vcs_broker.py",
        ("    if SCHEDULE_STREAM_NAME_RE.fullmatch(stream) is None:\n",
         "    if not stream:\n"),
        "test_A3_the_branch_rule_admits_an_unattended_write_only_under_its_own_streams_prefix",
        "trust the verifier to have held the stream to a label, so a stream "
        "with a slash takes a prefix two parts deep",
    ),
    Mutation(
        "A3-profile-create-claim-token",
        "agents/platform/scripts/credential_proxy.py",
        ("    return verb == PROPOSAL_CREATE_VERB and role != CALLER_ROLE_PROFILE\n",
         "    return verb == PROPOSAL_CREATE_VERB\n"),
        "test_A3_a_profile_callers_proposal_create_answer_carries_no_claim_token",
        "mint the claim token for every role again, since the profile role has no "
        "proposal-claim verb to spend it on -- which hands a task a token that a "
        "caller with the verb can spend",
    ),
    Mutation(
        "A3-profile-reads-another-verb",
        "agents/platform/scripts/credential_proxy.py",
        ('            "issue-view",\n            "publish",\n',
         '            "issue-view",\n            "proposal-reviews",\n            "publish",\n'),
        "test_A3_the_profile_role_reaches_these_vcs_verbs_and_no_other",
        "give every profile one more read of a managed repository's proposals, "
        "since a read writes nothing and the managed list still bounds it",
    ),
    Mutation(
        "A3-profile-verb-set-unread",
        "agents/platform/scripts/credential_proxy.py",
        ('    return narrowed is None or verb in narrowed\n',
         '    return True\n'),
        "test_A3_the_profile_role_reaches_these_vcs_verbs_and_no_other",
        "drop the per-role verb narrowing as redundant with the role table, "
        "which already says who reaches /v1/vcs/",
    ),
    Mutation(
        "A3-handler-skips-the-role-table",
        "agents/platform/scripts/credential_proxy.py",
        ('        if not self._role_permits(self.principal):\n            return None\n',
         '        if False:\n            return None\n'),
        "test_A3_the_handler_asks_the_role_table_and_the_task_gate_for_a_profile_caller",
        "stop asking the role table on every request, since each handler "
        "checks its own caller anyway -- only the ones that were written to do",
    ),
    Mutation(
        "A3-role-table-admits-any-role",
        "agents/platform/scripts/credential_proxy.py",
        ('        if not needed or principal.role in needed:\n            return True\n',
         '        if True:\n            return True\n'),
        "test_A3_the_handler_asks_the_role_table_and_the_task_gate_for_a_profile_caller",
        "treat a role the table does not list for a route as the no-role "
        "principal behind the socket, which reaches everything",
    ),
    Mutation(
        "A3-handler-skips-the-task-gate",
        "agents/platform/scripts/credential_proxy.py",
        ('        if self.principal.role == CALLER_ROLE_PROFILE and not self._admit_task(self.principal):\n',
         '        if False:\n'),
        "test_A3_the_handler_asks_the_role_table_and_the_task_gate_for_a_profile_caller",
        "let a profile request through with whatever credential it sent, "
        "leaving each route to notice that no task was bound",
    ),
    Mutation(
        "A3-vcs-dispatch-skips-the-verb-set",
        "agents/platform/scripts/credential_proxy.py",
        ('        if not vcs_verb_permitted(role, verb):\n',
         '        if False:\n'),
        "test_A3_the_vcs_dispatch_refuses_a_profile_caller_ahead_of_the_body",
        "let the route table decide which verbs exist and drop the per-role "
        "check ahead of it, so a profile reaches every verb the shell does",
    ),
    Mutation(
        "A3-vcs-dispatch-skips-the-permit",
        "agents/platform/scripts/credential_proxy.py",
        ('            refusal = profile_vcs_refusal(principal, verb)\n',
         '            refusal = None\n'),
        "test_A3_the_vcs_dispatch_refuses_a_profile_caller_ahead_of_the_body",
        "leave the task credential and its permit to the ownership bar "
        "further down, which a read never reaches",
    ),
    Mutation(
        "A3-batch-listing-skips-the-managed-list",
        "agents/platform/scripts/credential_proxy.py",
        ('            if project is None and not self._repository_is_permitted(repository, forge):\n'
         '                if self.repository_refusal_status == HTTPStatus.SERVICE_UNAVAILABLE:\n'
         '                    return TOOL_STATUS_ERROR\n'
         '                return TOOL_STATUS_BLOCKED\n'
         '            if not isinstance(forge, providers.StubForge):\n',
         '            if not isinstance(forge, providers.StubForge):\n'),
        "test_A3_the_batch_listing_refuses_a_repository_that_is_not_declared",
        "resolve each name of a batch listing for its forge and leave the managed "
        "list to the verb, which never asks it -- any repository the token reaches is read",
    ),
    Mutation(
        "A3-batch-listing-checks-the-first-name-only",
        "agents/platform/scripts/credential_proxy.py",
        ('        reached: set[str] = set()\n        for name in named:\n',
         '        reached: set[str] = set()\n        for name in named[:1]:\n'),
        "test_A3_a_batch_that_mixes_declared_and_undeclared_repositories_is_refused_whole",
        "check the repository a batch listing leads with, as the single-repository "
        "gate checks its one name, so an undeclared repository rides in behind a declared one",
    ),
    Mutation(
        "A3-batch-answer-read-by-position",
        "agents/platform/scripts/vcs_broker.py",
        ('                        answers[index] = self._batch_entry(shape, (found or {}).get(bound[index].repo), viewer)\n',
         '                        answers[index] = self._batch_entry(\n'
         '                            shape, list((found or {}).values())[chunk.index(index)], viewer\n'
         '                        )\n'),
        "test_A3_a_batch_answer_never_carries_a_row_from_an_undeclared_repository",
        "take a combined answer's entries in the order the forge gave them, not by "
        "the name each was asked under, so an entry for another repository is handed to a caller",
    ),
    Mutation(
        "A3-batch-missing-entry-carries-the-forges-answer",
        "agents/platform/scripts/vcs_broker.py",
        ('        if answer.get(BATCH_MISSING) is True:\n            return {BATCH_MISSING: True}\n',
         '        if answer.get(BATCH_MISSING) is True:\n            return dict(answer)\n'),
        "test_A3_a_batch_listing_says_missing_of_a_declared_repository_only",
        "hand on what the forge sent for a repository it has no answer for, so "
        "that a caller sees why -- and with it whatever else the forge put there",
    ),
    Mutation(
        "A3-proposal-listing-skips-the-managed-list-when-named",
        "agents/platform/scripts/credential_proxy.py",
        ('                every_managed = verb == vcs_broker.PROPOSAL_LISTING_VERB and not payload.get(vcs_broker.PROPOSAL_LISTING_REPOSITORY_FIELD)\n',
         '                every_managed = verb == vcs_broker.PROPOSAL_LISTING_VERB\n'),
        "test_A3_the_proposal_listing_refuses_a_named_repository_that_is_not_declared",
        "treat the kept listing as memory the broker may always answer from, named "
        "repository or not, so rows kept for a repository no longer declared are served",
    ),
    Mutation(
        "A3-proposal-listing-answers-every-kept-repository",
        "agents/platform/scripts/proposal_listing.py",
        ('            exceeded = len(counted) > bound\n            for key in managed:\n',
         '            exceeded = len(counted) > bound\n            for key in sorted(self._entries):\n'),
        "test_A3_the_proposal_listing_with_no_repository_answers_only_declared_repositories",
        "answer every repository the broker keeps a listing for, not the managed "
        "list read now, so a repository taken off the list is still served until its next refresh",
    ),
    Mutation(
        "A3-profile-write-needs-no-permit-gate",
        "agents/platform/scripts/credential_proxy.py",
        ('    if ungated:\n        raise ValueError(\n',
         '    if False:\n        raise ValueError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "allow a profile write verb that the permit set does not name, "
        "so a new write can ship before its gate is argued",
    ),
    Mutation(
        "A3-profile-write-needs-no-ownership-bar",
        "agents/platform/scripts/credential_proxy.py",
        ('    if unowned:\n        raise ValueError(\n',
         '    if False:\n        raise ValueError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "allow a permit-gated profile write that the ownership set does not "
        "name, on the argument that the permit is enough",
    ),
    Mutation(
        "A3-profile-reads-unmanaged-repositories",
        "agents/platform/scripts/credential_proxy.py",
        ('        if unlisted:\n            raise ValueError(\n',
         '        if False:\n            raise ValueError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "let snapshot or capabilities into the MCP verb set, since both are "
        "reads",
    ),
    Mutation(
        "A3-profile-ungated-verb-needs-no-hold",
        "agents/platform/scripts/credential_proxy.py",
        ('    if unheld:\n        raise ValueError(\n',
         '    if False:\n        raise ValueError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "stop asking at import whether vcs_verb_asks_managed_list says yes "
        "for an ungated verb of the profile set, since the dispatch has its "
        "own row -- capabilities can then be in the profile set after the "
        "function says no",
    ),
    Mutation(
        "A3-profile-role-selected-verb-needs-no-hold",
        "agents/platform/scripts/credential_proxy.py",
        ('    if unheld_selected:\n        raise ValueError(\n',
         '    if False:\n        raise ValueError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "stop asking at import whether vcs_snapshot_is_managed_only says yes "
        "for a role-selected verb of the profile set, since the dispatch has "
        "its own row -- snapshot can then be in the profile set after the "
        "function says no",
    ),
    Mutation(
        "A3-profile-capabilities-skips-the-managed-list",
        "agents/platform/scripts/credential_proxy.py",
        ('                resolves = vcs_verb_asks_managed_list(role, verb) and outside is None and not batch and not every_managed\n',
         '                resolves = verb not in vcs_broker.UNGATED_VERBS and outside is None and not batch and not every_managed\n'),
        "test_A3_a_profile_callers_capabilities_is_held_to_the_managed_list",
        "decide the resolve from the ungated set alone again, as the dispatch "
        "did before, since capabilities spends no credential -- with the verb "
        "in the profile set, a profile task then learns what the install "
        "serves for any repository the registry knows",
    ),
    Mutation(
        "A3-profile-snapshot-reads-a-repository-nobody-registered",
        "agents/platform/scripts/credential_proxy.py",
        ('                managed_only = vcs_snapshot_is_managed_only(role, verb)\n',
         '                managed_only = verb == SNAPSHOT_VERB and role == CALLER_ROLE_CURATOR\n'),
        "test_A3_a_profile_callers_snapshot_is_held_to_a_managed_repository",
        "hold snapshot for the curator alone again, as the dispatch did "
        "before, since snapshot is a read -- with the verb in the profile "
        "set, a profile task then reads a repository that nobody registered, "
        "and one outside the host table",
    ),
    Mutation(
        "A3-held-snapshot-runs-with-no-set-of-roles",
        "agents/platform/scripts/credential_proxy.py",
        ('                    route = functools.partial(route, held_to=self._held_snapshot_roles(verb, role))\n',
         '                    route = functools.partial(route)\n'),
        "test_A3_a_profile_callers_snapshot_is_held_to_a_managed_repository",
        "call the verb with the payload alone again, since the dispatch has "
        "asked the lists for a held role -- the verb then chooses its "
        "credential by the role that it reads, with no set to hold it to",
    ),
    Mutation(
        "A3-clone-runs-with-no-set-of-roles",
        "agents/platform/scripts/credential_proxy.py",
        ('                    route = functools.partial(route, held_to=self._clone_roles(verb, role))\n',
         '                    route = functools.partial(route)\n'),
        "test_A3_clone_and_snapshot_hold_the_role_they_read_to_the_roles_of_the_caller",
        "call `clone` with the payload alone, since the dispatch has asked the "
        "lists before the verb -- the verb then chooses its credential by the "
        "role that it reads, with no set to hold it to",
    ),
    Mutation(
        "A3-role-selected-snapshot-runs-with-no-set-of-roles",
        "agents/platform/scripts/credential_proxy.py",
        ('                    route = functools.partial(route, held_to=ROLE_SELECTED_SNAPSHOT_ROLES)\n',
         '                    route = functools.partial(route)\n'),
        "test_A3_clone_and_snapshot_hold_the_role_they_read_to_the_roles_of_the_caller",
        "call a role-selected `snapshot` with the payload alone, since the "
        "dispatch has asked the project gate before the verb -- the verb then "
        "chooses its credential by the role that it reads, with no set to hold it to. "
        "NOISY by construction against the row of the `snapshot` hold, which "
        "reads the same set",
    ),
    Mutation(
        "A3-snapshot-outside-the-host-table-runs-with-no-set-of-roles",
        "agents/platform/scripts/credential_proxy.py",
        ('                    route = functools.partial(route, held_to=ROLE_SELECTED_SNAPSHOT_ROLES)\n',
         '                    route = functools.partial(route, held_to=ROLE_SELECTED_SNAPSHOT_ROLES) if outside is None else route\n'),
        "test_A3_a_profile_callers_snapshot_is_held_to_a_managed_repository",
        "hand the set only for a name that the dispatch resolves -- the verb then "
        "chooses its credential by the role that it reads, with no set to hold it to",
    ),
    Mutation(
        "A3-role-selected-snapshot-set-holds-the-project-role",
        "agents/platform/scripts/credential_proxy.py",
        ('ROLE_SELECTED_SNAPSHOT_ROLES = frozenset({ROLE_MANAGED, ROLE_CONTEXT, ROLE_UNREGISTERED})\n',
         'ROLE_SELECTED_SNAPSHOT_ROLES = frozenset({ROLE_MANAGED, ROLE_CONTEXT, ROLE_UNREGISTERED, ROLE_PROJECT})\n'),
        "test_A3_clone_and_snapshot_hold_the_role_they_read_to_the_roles_of_the_caller",
        "name each role in the set for a role-selected `snapshot`, since the "
        "project gate answers for a project repository before the verb -- the "
        "set then holds a role that the gate admits no such caller for",
    ),
    Mutation(
        "A3-set-of-roles-holds-project-for-each-caller",
        "agents/platform/scripts/credential_proxy.py",
        ('        if self._project_read_rule(verb, role) is None:\n'
         '            return frozenset({ROLE_MANAGED, ROLE_PROJECT})\n',
         '        if True:\n'
         '            return frozenset({ROLE_MANAGED, ROLE_PROJECT})\n'),
        "test_A3_clone_and_snapshot_hold_the_role_they_read_to_the_roles_of_the_caller",
        "hand each caller the managed and the project role, since the project "
        "gate has answered before the verb -- the set then does not follow "
        "project_read_refusal. NOISY by construction against the row of the "
        "`snapshot` hold, which reads the same set for a held `snapshot`",
    ),
    Mutation(
        "A3-clone-takes-a-role-outside-its-set",
        "agents/platform/scripts/vcs_broker.py",
        ('        if held_to is not None and role not in held_to:\n'
         '            raise _repository_not_managed()\n'
         '        return role\n',
         '        return role\n'),
        "test_A3_clone_and_snapshot_hold_the_role_they_read_to_the_roles_of_the_caller",
        "return the role that `clone` reads with no look at the set, since the "
        "role is one of project and managed there -- the verb then takes a "
        "role that the dispatch did not hand it",
    ),
    Mutation(
        "A3-snapshot-takes-a-role-outside-its-set",
        "agents/platform/scripts/vcs_broker.py",
        ('        if held_to is not None and role not in held_to:\n'
         '            raise _repository_not_managed()\n'
         '        LOGGER.info("snapshot credential forge=%s repo=%s role=%s", forge.name, repo, role)\n',
         '        LOGGER.info("snapshot credential forge=%s repo=%s role=%s", forge.name, repo, role)\n'),
        "test_A3_clone_and_snapshot_hold_the_role_they_read_to_the_roles_of_the_caller",
        "choose the credential of `snapshot` by the role that it reads with no "
        "look at the set -- the verb then takes a role that the dispatch did "
        "not hand it",
    ),
    Mutation(
        "A3-route-roles-as-a-string",
        "agents/platform/scripts/credential_proxy.py",
        ('        if not isinstance(roles, tuple):\n            raise TypeError(\n',
         '        if False:\n            raise TypeError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "accept a bare role string in ROUTE_ROLES, which a membership test "
        "reads as a substring test",
    ),
    Mutation(
        "A3-task-gate-refusal-admits",
        "agents/platform/scripts/credential_proxy.py",
        ('                    "message": f"The task credential was refused: {exc}.",\n                },\n            )\n            return False\n',
         '                    "message": f"The task credential was refused: {exc}.",\n                },\n            )\n            return True\n'),
        "test_A3_the_handler_asks_the_role_table_and_the_task_gate_for_a_profile_caller",
        "answer a refused task credential and carry on with the request as a "
        "caller with no task, so a stale credential degrades instead of failing",
    ),
    Mutation(
        "A3-unattended-permit-on-a-label-text-forge",
        "agents/platform/scripts/credential_proxy.py",
        ("    if type(forge).text_sets_labels is not False:\n", "    if False:\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_where_text_can_set_a_label",
        "drop the label question from the forge rule of the unattended permit, "
        "as a rule would that takes each adapter of the image for the same kind "
        "of forge",
    ),
    Mutation(
        "A3-unattended-permit-with-a-label-answer-that-is-no-plain-no",
        "agents/platform/scripts/credential_proxy.py",
        ("    if type(forge).text_sets_labels is not False:\n", "    if type(forge).text_sets_labels:\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_where_text_can_set_a_label",
        "read the label answer of a forge for its truth, the usual form of such "
        "a test. An adapter of the list whose answer is absent or empty then "
        "passes as one that says no",
    ),
    Mutation(
        "A3-unattended-permit-label-answer-read-from-the-object",
        "agents/platform/scripts/credential_proxy.py",
        ("    if type(forge).text_sets_labels is not False:\n", "    if forge.text_sets_labels is not False:\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_where_text_can_set_a_label",
        "read the label answer from the forge object, the usual form of an "
        "attribute read, where the rule reads the answer of the adapter class",
    ),
    Mutation(
        "A3-unattended-permit-for-an-unknown-forge-kind",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not any(type(forge) is cls for cls in providers.AVAILABLE):\n", "    if False:\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_for_a_forge_kind_it_does_not_know",
        "leave the kind of the forge to the two later rules. A subclass of an "
        "adapter of the list then passes with its own answer to the label "
        "question, and a stub for a host with no credential gets the answer of "
        "the list, not of this rule",
    ),
    Mutation(
        "A3-unattended-permit-for-a-subclass-of-a-known-forge",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not any(type(forge) is cls for cls in providers.AVAILABLE):\n",
         "    if not isinstance(forge, providers.AVAILABLE):\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_for_a_forge_kind_it_does_not_know",
        "test the forge with isinstance, the usual form of a class test. A "
        "subclass of an adapter then counts as the adapter, with its own answer "
        "to the label question",
    ),
    Mutation(
        "A3-unattended-permit-forge-class-compared-with-in",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not any(type(forge) is cls for cls in providers.AVAILABLE):\n",
         "    if type(forge) not in providers.AVAILABLE:\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_for_a_forge_kind_it_does_not_know",
        "compare the class of the forge with `in`, the short form of a "
        "membership test, where the rule compares by identity",
    ),
    Mutation(
        "A3-unattended-permit-for-a-forge-kind-off-the-list",
        "agents/platform/scripts/credential_proxy.py",
        ("    if type(forge).name not in UNATTENDED_WRITE_FORGE_KINDS:\n", "    if False:\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_for_a_forge_kind_off_its_list",
        "drop the list from the forge rule of the unattended permit, as it was "
        "when each adapter with a plain no to the label question passed. A "
        "kind that nobody has shown the rules of the design to hold on passes",
    ),
    Mutation(
        "A3-unattended-permit-list-with-one-more-forge-kind",
        "agents/platform/scripts/credential_proxy.py",
        ('UNATTENDED_WRITE_FORGE_KINDS = frozenset({"github"})\n',
         'UNATTENDED_WRITE_FORGE_KINDS = frozenset({"github", "gitea"})\n'),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_for_a_forge_kind_off_its_list",
        "put a second kind on the list of the unattended permit, as a change "
        "would that takes an adapter of the image for a kind that is shown",
    ),
    Mutation(
        "A3-unattended-permit-kind-read-from-the-object",
        "agents/platform/scripts/credential_proxy.py",
        ("    if type(forge).name not in UNATTENDED_WRITE_FORGE_KINDS:\n",
         "    if forge.name not in UNATTENDED_WRITE_FORGE_KINDS:\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_for_a_forge_kind_off_its_list",
        "read the kind from the forge object, the usual form of an attribute "
        "read. An object that gives itself the name of a kind of the list "
        "then passes as that kind",
    ),
    Mutation(
        "A3-unattended-permit-kind-matched-by-its-start",
        "agents/platform/scripts/credential_proxy.py",
        ("    if type(forge).name not in UNATTENDED_WRITE_FORGE_KINDS:\n",
         "    if not type(forge).name.startswith(tuple(UNATTENDED_WRITE_FORGE_KINDS)):\n"),
        "test_A3_the_forge_rule_refuses_the_unattended_write_permit_for_a_forge_kind_off_its_list",
        "match the kind by the start of its name, as a rule would that takes "
        "each adapter with a name of one family for one kind. A later adapter "
        "whose name starts like a name of the list then passes",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-names-the-login",
        "agents/platform/scripts/vcs_broker.py",
        (
            '        if any(_codeowners_line_names(form, key) for form in (folded.replace(CODEOWNERS_ESCAPE, ""), folded)):\n',
            "        if False:\n",
        ),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "read each CODEOWNERS file of the repository and refuse only where one "
        "cannot be read, as a rule would that takes the read for the whole check",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-backslash-only-taken-out",
        "agents/platform/scripts/vcs_broker.py",
        ('for form in (folded.replace(CODEOWNERS_ESCAPE, ""), folded)):\n', 'for form in (folded.replace(CODEOWNERS_ESCAPE, ""),)):\n'),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "compare a line only with each backslash taken out, as a reader would "
        "that knows the one forge that drops a backslash. A backslash behind "
        "the login then joins the next character to the name, and the line passes",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-name-end-kept",
        "agents/platform/scripts/vcs_broker.py",
        ("                and behind in CODEOWNERS_NAME_END_CHARACTERS\n", "                and False\n"),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "take each dot and each slash behind the login as a part of a longer "
        "name. A forge that ends a mention in front of a last dot or slash then "
        "reads the login where the rule reads another name",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-stops-at-no-file",
        "agents/platform/scripts/vcs_broker.py",
        ("        if text is None:\n            continue\n", "        if text is None:\n            break\n"),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "stop at the first path with no file, as a reader would that takes the "
        "paths for one file in three places. A repository with its file at a "
        "later path alone then passes",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-login-not-folded",
        "agents/platform/scripts/vcs_broker.py",
        ("    key = _login_key(login)\n", "    key = login.strip()\n"),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "compare the login as the credential spells it. The login of an app has "
        "a marking and its own letter case, so no line of a file equals it",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-a-path-lost",
        "agents/platform/scripts/providers/github/forge.py",
        ('    codeowners_paths = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")\n',
         '    codeowners_paths = (".github/CODEOWNERS", "CODEOWNERS")\n'),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "leave the docs folder out of the paths of one forge, since few "
        "repositories keep the file there. A file there that names the login "
        "is then not read",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-no-list-answer",
        "agents/platform/scripts/providers/github/forge.py",
        ("            if not isinstance(batch, list):\n                raise ProposalStateUnread(self.name, UNREAD_BRANCH_PROPOSALS)\n",
         "            if not isinstance(batch, list):\n                batch = []\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "read an answer that is no list as an empty list, as the pager of the "
        "verbs does. An empty body of the forge then says that the branch has "
        "no proposal, and an approved one on it is not seen",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-a-head-that-is-not-read",
        "agents/platform/scripts/providers/github/translate.py",
        ("        raise ProposalStateUnread(FORGE_NAME, UNREAD_BRANCH_PROPOSAL_HEAD)\n",
         '        return {"number": number, "state": STRICT_STATE_MERGED}\n'),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "drop a row whose head is not read or is another head, as a filter on "
        "the branch would. A proposal whose head the forge did not send is "
        "then no proposal of the branch",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-a-merge-time-that-is-not-read",
        "agents/platform/scripts/providers/github/translate.py",
        ("    if not isinstance(merged_at, str) or not merged_at or state == STRICT_STATE_OPEN:\n",
         "    if state == STRICT_STATE_OPEN:\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "read each merge time that is not `null` as a merge, also a value "
        "that is no time. A closed proposal whose merge time the forge sent "
        "in another form is then left out as a merged one",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-a-cut-proposal-list",
        "agents/platform/scripts/providers/github/forge.py",
        ("            if len(rows) >= MAX_CONVERSATION_SIZE:\n                raise ProposalStateUnread(self.name, UNREAD_BRANCH_PROPOSALS_CUT)\n",
         "            if len(rows) >= MAX_CONVERSATION_SIZE:\n                return rows\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "stop at the limit and answer the rows that were read, as a bounded "
        "listing does. A proposal behind the limit is then not in the answer",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-no-review-answer",
        "agents/platform/scripts/providers/github/forge.py",
        ("            if not isinstance(batch, list):\n                raise ProposalStateUnread(self.name, UNREAD_REVIEWS)\n",
         "            if not isinstance(batch, list):\n                batch = []\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "read a review answer that is no list as no review, as the pager of "
        "the verbs does. An empty body of the forge then says that the "
        "proposal has no approval",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-a-cut-review-list",
        "agents/platform/scripts/providers/github/forge.py",
        ("            if len(reviews) > MAX_CONVERSATION_SIZE:\n                raise ProposalStateUnread(self.name, UNREAD_REVIEWS_CUT)\n",
         "            if len(reviews) > MAX_CONVERSATION_SIZE:\n                break\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "stop at the limit and judge the reviews that were read, as a bounded "
        "read of a conversation does. A part of the list then answers for the "
        "whole list",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-an-unknown-review-state",
        "agents/platform/scripts/providers/github/translate.py",
        ("    if not isinstance(state, str) or state not in STRICT_REVIEW_APPROVES:\n        raise ProposalStateUnread(FORGE_NAME, UNREAD_REVIEW_STATE)\n",
         "    if not isinstance(state, str) or state not in STRICT_REVIEW_APPROVES:\n        return False\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "read a review with a state that the list does not know as no "
        "approval, as the review translation of the verbs drops it. An "
        "approval under a new state name of the forge is then not seen",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-no-label-list",
        "agents/platform/scripts/providers/github/translate.py",
        ('    labels = node.get("labels")\n    if not isinstance(labels, list):\n        raise ProposalStateUnread(FORGE_NAME, UNREAD_LABELS)\n',
         '    labels = node.get("labels") or []\n'),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "read absent labels as no label, as the proposal translation of the "
        "verbs does. A proposal whose answer has no label list then has no "
        "reserved label",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-no-auto-merge-key",
        "agents/platform/scripts/providers/github/translate.py",
        ("    if AUTO_MERGE_FIELD not in node:\n        raise ProposalStateUnread(FORGE_NAME, UNREAD_AUTO_MERGE)\n    request = node[AUTO_MERGE_FIELD]\n",
         "    request = node.get(AUTO_MERGE_FIELD)\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "read the key with `get`, the usual form. An answer of the forge with "
        "no such key then says that no auto-merge is requested",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-no-merge-queue-read",
        "agents/platform/scripts/providers/github/forge.py",
        ("        if self.transport != MERGE_QUEUE_TRANSPORT:\n            raise ProposalStateUnread(self.name, UNREAD_MERGE_QUEUE)\n",
         "        if self.transport != MERGE_QUEUE_TRANSPORT:\n            return False\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "answer that the proposal is not in the merge queue on a host where "
        "the read of the queue is not built, so that the read gives its three "
        "other states there. A proposal in the queue then passes as not armed",
    ),
    Mutation(
        "A3-unattended-permit-update-github-with-a-merge-queue-field-that-is-not-read",
        "agents/platform/scripts/providers/github/translate.py",
        ("    queued = node.get(IN_MERGE_QUEUE_FIELD)\n    if type(queued) is not bool:\n        raise ProposalStateUnread(FORGE_NAME, UNREAD_MERGE_QUEUE)\n    return queued\n",
         "    return bool(node.get(IN_MERGE_QUEUE_FIELD))\n"),
        "test_A3_the_github_adapter_refuses_a_state_of_a_proposal_that_it_cannot_read",
        "read the field with `get` and `bool`, the usual form. An answer of "
        "the forge with no such field then says that the proposal is not in "
        "the merge queue",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-unread",
        "agents/platform/scripts/vcs_broker.py",
        ("        except Exception:\n            return UNATTENDED_WRITE_CODEOWNERS_UNREAD_REFUSAL.format(path=path)\n",
         "        except Exception:\n            continue\n"),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "go on to the next path when a CODEOWNERS file cannot be read, so that a "
        "failed clone does not stop a schedule's write. A file that names the "
        "login then passes each time the read fails",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-forge-class-compared-with-in",
        "agents/platform/scripts/vcs_broker.py",
        ("    if not any(forge_class is cls for cls in AVAILABLE):\n", "    if forge_class not in AVAILABLE:\n"),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "compare the class of the forge with `in`, the short form of a "
        "membership test, where the rule compares by identity",
    ),
    Mutation(
        "A3-unattended-permit-codeowners-paths-read-from-the-object",
        "agents/platform/scripts/vcs_broker.py",
        ("    paths = forge_class.codeowners_paths\n", '    paths = getattr(forge, "codeowners_paths", None)\n'),
        "test_A3_the_codeowners_rule_refuses_the_unattended_write_permit_where_a_file_names_the_login",
        "read the paths from the forge object with `getattr` and a default, "
        "where the rule reads the paths of the adapter class",
    ),
    Mutation(
        "A3-no-merge-sender-a-merge-verb",
        "agents/platform/scripts/vcs_broker.py",
        ('        "proposal-close": broker.proposal_close,\n',
         '        "proposal-close": broker.proposal_close,\n        "proposal-merge": broker.proposal_close,\n'),
        "test_A3_today_no_broker_verb_and_no_adapter_call_merges_or_sends_an_approving_review",
        "add a verb that merges a proposal to the version-control route, beside "
        "the verb that closes one",
    ),
    Mutation(
        "A3-no-merge-sender-gh-on-exec",
        "agents/platform/scripts/credential_proxy.py",
        ('EXEC_ROUTE_EXECUTABLES = ("gcloud", "kubectl")\n', 'EXEC_ROUTE_EXECUTABLES = ("gcloud", "kubectl", "gh")\n'),
        "test_A3_today_no_broker_verb_and_no_adapter_call_merges_or_sends_an_approving_review",
        "put the forge CLI on the exec route, so that a caller reads a pull "
        "request with it. The denylist of the exec route is then the only thing "
        "between that caller and a merge or an approval under the install's "
        "credential",
    ),
    Mutation(
        "A3-no-merge-sender-an-adapter-merge-call",
        "agents/platform/scripts/providers/gitea/forge.py",
        ('        node = api("PATCH", f"repos/{repo}/pulls/{number}", body={"state": "closed"})\n',
         '        node = api("POST", f"repos/{repo}/pulls/{number}/merge", body={"Do": "merge"})\n'),
        "test_A3_today_no_broker_verb_and_no_adapter_call_merges_or_sends_an_approving_review",
        "close a proposal on Gitea through its merge endpoint, which ends it in "
        "one call as a close does",
    ),
    Mutation(
        "A3-no-merge-sender-a-graphql-document-from-the-request",
        "agents/platform/scripts/providers/gitlab/forge.py",
        ("        data = graphql(f\"query({', '.join(declared)}) {{ {' '.join(asked)} }}\", variables)\n",
         "        data = graphql(query.get(\"document\") or f\"query({', '.join(declared)}) {{ {' '.join(asked)} }}\", variables)\n"),
        "test_A3_today_no_broker_verb_and_no_adapter_call_merges_or_sends_an_approving_review",
        "let a batch listing on GitLab post a document that the request gives, "
        "for a question that the adapter has no shape for. The request then "
        "chooses what goes to the GraphQL endpoint under the install's credential",
    ),
    Mutation(
        "A3-no-merge-sender-a-github-graphql-document-that-is-no-constant",
        "agents/platform/scripts/providers/github/forge.py",
        ('            body={"query": MERGE_QUEUE_QUERY, "variables": {"owner": owner, "name": name, "number": number}},\n',
         '            body={"query": getattr(self, "merge_queue_query", MERGE_QUEUE_QUERY), "variables": {"owner": owner, "name": name, "number": number}},\n'),
        "test_A3_today_no_broker_verb_and_no_adapter_call_merges_or_sends_an_approving_review",
        "let an attribute of the forge replace the document of the merge-queue "
        "read on GitHub, so that an install can ask for one more field. The "
        "text that goes to the GraphQL endpoint under the install's credential "
        "is then no longer the one that the row pins",
    ),
    Mutation(
        "A3-task-credential-key-untrusted",
        "agents/platform/scripts/task_credential.py",
        ("    public = keys.get(issuer)\n",
         "    public = keys.get(issuer) or decode_cluster_public_key(issuer)\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "read the key from the credential when the gate does not have it, since "
        "the signature is checked against that key below -- a credential then "
        "names the key that it is checked with",
    ),
    Mutation(
        "A3-task-credential-signature-unchecked",
        "agents/platform/scripts/task_credential.py",
        ("    except InvalidSignature as exc:\n"
         "        raise TaskCredentialError(\"task credential signature does not verify\") from exc\n",
         "    except InvalidSignature:\n"
         "        pass\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "take a credential whose signature does not verify, since its issuer is a "
        "key that the gate trusts -- the signature is what ties the claims to "
        "that key",
    ),
    Mutation(
        "A3-task-credential-expiry-unchecked",
        "agents/platform/scripts/task_credential.py",
        ("    if not exp > now - skew:\n",
         "    if False:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "take a credential past its expiry, since the dispatcher mints one for "
        "each task -- the expiry is what ends a credential with its task",
    ),
    Mutation(
        "A3-task-credential-pod-unbound",
        "agents/platform/scripts/task_credential.py",
        ("        raise TaskCredentialError(\"the caller's ServiceAccount has no profile identity\")\n"
         "    if not pod or claims.pod != pod:\n",
         "        raise TaskCredentialError(\"the caller's ServiceAccount has no profile identity\")\n"
         "    if False:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "leave the pod of the credential unread, since the pod UID is compared "
        "on the next line -- the row holds each of the two on its own",
    ),
    Mutation(
        "A3-task-credential-pod-uid-unbound",
        "agents/platform/scripts/task_credential.py",
        ("    if not pod_uid or claims.pod_uid != pod_uid:\n"
         "        raise TaskCredentialError(\"task credential is for another pod UID\")\n"
         "    if claims.profile != identity.profile:\n",
         "    if False:\n"
         "        raise TaskCredentialError(\"task credential is for another pod UID\")\n"
         "    if claims.profile != identity.profile:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "leave the pod UID of the credential unread, since the pod name is "
        "compared on the line before -- a later pod can have the same name",
    ),
    Mutation(
        "A3-task-credential-profile-unbound",
        "agents/platform/scripts/task_credential.py",
        ("    if claims.profile != identity.profile:\n",
         "    if False:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "leave the profile of the credential unread, since the pod is compared "
        "above -- the profile is what the caller's own identity entry names",
    ),
    Mutation(
        "A3-task-credential-tier-unbound",
        "agents/platform/scripts/task_credential.py",
        ("    if claims.tier != identity.tier:\n",
         "    if False:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "leave the tier of the credential unread, since the profile is compared "
        "on the line before -- one profile has a caller for each of its tiers",
    ),
    Mutation(
        "A3-task-credential-audience-unchecked",
        "agents/platform/scripts/task_credential.py",
        ("    if type(audience) is not str or audience != AUDIENCE:\n",
         "    if type(audience) is not str:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "take a credential for another audience, since the claims that only this "
        "audience carries are refused for another one above -- a credential that "
        "the dispatcher minted for the NATS callout then opens the broker",
    ),
    Mutation(
        "A3-task-credential-ceiling-unchecked",
        "agents/platform/scripts/task_credential.py",
        ("    if exp - now > max_lifetime + skew:\n",
         "    if False:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "leave the expiry out of the lifetime ceiling, since the span from the "
        "issue time is compared below -- a credential whose issue time is inside "
        "the skew then lives past the ceiling from now",
    ),
    Mutation(
        "A3-task-credential-span-unchecked",
        "agents/platform/scripts/task_credential.py",
        ("    if exp - iat > max_lifetime + skew:\n",
         "    if False:\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "leave the span out of the lifetime ceiling, since the expiry is compared "
        "with now above -- a credential that was issued long ago then counts as a "
        "short one",
    ),
    Mutation(
        "A3-task-credential-profile-case-folded",
        "agents/platform/scripts/task_credential.py",
        ("    if claims.profile != identity.profile:\n",
         "    if claims.profile.lower() != identity.profile.lower():\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "compare the profile with no regard to case, since a profile name is a "
        "lowercase label -- the identity entry is then not compared as it is "
        "written",
    ),
    Mutation(
        "A3-task-credential-tier-by-prefix",
        "agents/platform/scripts/task_credential.py",
        ("    if claims.tier != identity.tier:\n",
         "    if not identity.tier.startswith(claims.tier):\n"),
        "test_A3_the_task_gate_holds_a_credential_to_its_signature_its_expiry_and_its_caller",
        "take a tier that the caller's tier starts with, since the tiers of one "
        "profile share their first word -- a credential of one tier then binds "
        "to the caller of another",
    ),
    Mutation(
        "A3-exec-handler-drops-the-confined-command",
        "agents/platform/scripts/credential_proxy.py",
        ("            argv, kubeconfig_context = confined.argv, confined.kubeconfig_context\n",
         "            kubeconfig_context = confined.kubeconfig_context\n"),
        "test_A3_the_exec_handler_confines_a_profile_call_to_the_target_of_its_credential",
        "call the confinement, keep its context and run the command as the "
        "caller sent it, since the call is still there for the row that reads "
        "the source -- the command that runs is then not the one that the "
        "confinement gave back",
    ),
    Mutation(
        "A3-profile-reports-the-dial",
        "agents/platform/scripts/credential_proxy.py",
        ('    (DIAL_PATH, SESSION_KV_REPORT_ROLES),\n',
         '    (DIAL_PATH, SESSION_KV_REPORT_ROLES + (CALLER_ROLE_PROFILE,)),\n'),
        "test_A3_only_the_chat_role_and_session_kv_report_the_dial",
        "let a profile task report the dial's level, so a scheduled run that "
        "watches the dial can also set it",
    ),
    Mutation(
        "A3-shell-reports-the-dial",
        "agents/platform/scripts/credential_proxy.py",
        ('    (DIAL_PATH, SESSION_KV_REPORT_ROLES),\n',
         '    (DIAL_PATH, SESSION_KV_REPORT_ROLES + (CALLER_ROLE_SHELL,)),\n'),
        "test_A3_only_the_chat_role_and_session_kv_report_the_dial",
        "let the shell report the dial's level too, so a helper script can "
        "set it when the gateway's own report is late",
    ),
    Mutation(
        "A3-dial-handler-asks-no-role",
        "agents/platform/scripts/credential_proxy.py",
        ('        if getattr(principal, "role", "") not in SESSION_KV_REPORT_ROLES:\n'
         '            LOGGER.warning(\n'
         '                "refused a dial report from role=%s",',
         '        if False:\n'
         '            LOGGER.warning(\n'
         '                "refused a dial report from role=%s",'),
        "test_A3_only_the_chat_role_and_session_kv_report_the_dial",
        "drop the dial handler's own role check as a copy of the role table, "
        "which admits a caller with no role on every route",
    ),
    Mutation(
        "A3-session-kv-any-method-or-path",
        "agents/platform/scripts/credential_proxy.py",
        ('        if principal.role == CALLER_ROLE_SESSION_KV and (\n',
         '        if False and (\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "leave Session KV's role to the role table as the other roles are, "
        "since the table names it on two entries -- the role then reads both "
        "entries by any method, and each path that the table does not name",
    ),
    Mutation(
        "A3-session-kv-reaches-the-chat-relays",
        "agents/platform/scripts/credential_proxy.py",
        ('    ("/v1/chat/", (CALLER_ROLE_CHAT,)),\n',
         '    ("/v1/chat/", (CALLER_ROLE_CHAT, CALLER_ROLE_SESSION_KV)),\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "name Session KV's role on the chat relays too, since its token took "
        "the place of the chat token -- the narrower role is then one guard "
        "away from the routes that it was made to leave",
    ),
    Mutation(
        "A3-session-kv-route-list-gains-the-chat-api",
        "agents/platform/scripts/credential_proxy.py",
        ('SESSION_KV_ROLE_ROUTES = frozenset({DIAL_PATH, TRACK_RECORD_PATH})\n',
         'SESSION_KV_ROLE_ROUTES = frozenset({DIAL_PATH, TRACK_RECORD_PATH, "/v1/chat/api"})\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "add the chat API passthrough to the role's own route list, for a "
        "report card that Session KV could post -- the list is the two routes "
        "that Session KV calls, and a third is a new grant",
    ),
    Mutation(
        "A3-shell-reports-the-track-record",
        "agents/platform/scripts/credential_proxy.py",
        ('    (TRACK_RECORD_PATH, SESSION_KV_REPORT_ROLES),\n',
         '    (TRACK_RECORD_PATH, SESSION_KV_REPORT_ROLES + (CALLER_ROLE_SHELL,)),\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "let the shell report the post-merge counts too, so a script in the "
        "sandbox can refresh them -- a command of the model then writes the "
        "track record that the broker stamps on a fix pull request",
    ),
    Mutation(
        "A3-track-record-handler-asks-no-role",
        "agents/platform/scripts/credential_proxy.py",
        ('        if getattr(principal, "role", "") not in SESSION_KV_REPORT_ROLES:\n'
         '            LOGGER.warning(\n'
         '                "refused a track-record report from role=%s",',
         '        if False:\n'
         '            LOGGER.warning(\n'
         '                "refused a track-record report from role=%s",'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "drop the track-record handler's own role check as a copy of the role "
        "table, which admits a caller with no role on every route",
    ),
    Mutation(
        "A3-session-kv-audience-from-a-variable",
        "agents/platform/scripts/credential_proxy.py",
        ('            audience_roles[DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE] = CALLER_ROLE_SESSION_KV\n',
         '            audience_roles[\n'
         '                os.getenv("CREDENTIAL_PROXY_SESSION_KV_AUDIENCE", "").strip()\n'
         '                or DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE\n'
         '            ] = CALLER_ROLE_SESSION_KV\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "read the audience from a variable in the form of the other audiences, "
        "so an operator can render another value -- no operator reserves that "
        "name, so a CR entry then chooses the audience that holds the role",
    ),
    Mutation(
        "A3-session-kv-audience-may-repeat-another",
        "agents/platform/scripts/credential_proxy.py",
        ('        if DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE in audience_roles:\n',
         '        if False:\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "confer the role on the fixed audience whatever the operator rendered "
        "-- an operator audience of the same value then loses its role to "
        "this one, and its callers are refused on their own routes",
    ),
    Mutation(
        "A3-session-kv-audience-confers-the-chat-role",
        "agents/platform/scripts/credential_proxy.py",
        ('            audience_roles[DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE] = CALLER_ROLE_SESSION_KV\n',
         '            audience_roles[DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE] = CALLER_ROLE_CHAT\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "give Session KV's audience the chat role until its routes are "
        "settled -- the new token then reaches the chat relays, the MCP relay "
        "and the Pub/Sub relay, which the role exists to leave",
    ),
    Mutation(
        "A3-session-kv-audience-not-accepted",
        "agents/platform/scripts/credential_proxy.py",
        ('            audience_roles[DEFAULT_CREDENTIAL_PROXY_SESSION_KV_AUDIENCE] = CALLER_ROLE_SESSION_KV\n',
         '            pass\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "confer the role only once an operator renders its token -- the "
        "broker then refuses that token for one release, while a pod with the "
        "new token meets a broker of the release before",
    ),
    Mutation(
        "A3-session-pod-presents-the-session-kv-audience",
        "agents/platform/scripts/credential_proxy.py",
        ('        if username in self.session_callers and role != CALLER_ROLE_SESSION:\n',
         '        if username in self.session_callers and role not in (CALLER_ROLE_SESSION, CALLER_ROLE_SESSION_KV):\n'),
        "test_A3_the_session_kv_role_reaches_its_two_reports_alone",
        "let a session pod present Session KV's audience as well, since the "
        "two names share a word -- a pod that runs model output then reports "
        "the dial's level",
    ),
    Mutation(
        "A3-session-reaches-the-api-relay",
        "agents/platform/scripts/credential_proxy.py",
        ("    (API_RELAY_PREFIX, (CALLER_ROLE_SHELL, CALLER_ROLE_PROFILE)),\n",
         "    (API_RELAY_PREFIX, (CALLER_ROLE_SHELL, CALLER_ROLE_PROFILE, CALLER_ROLE_SESSION)),\n"),
        "test_A3_the_session_role_does_not_reach_the_api_relay",
        "let a session pod read through the Cloud API relay too, since it "
        "already reaches the exec route -- the relay's profile check passes "
        "each role but the profile role, so no task target holds that read",
    ),
    Mutation(
        "A3-role-verbs-as-a-string",
        "agents/platform/scripts/credential_proxy.py",
        ('        if not isinstance(verbs, frozenset):\n            raise TypeError(\n',
         '        if False:\n            raise TypeError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "accept a bare verb string as a role's verb set, which a membership "
        "test reads as a substring test",
    ),
    Mutation(
        "A3-role-verbs-unknown-verb",
        "agents/platform/scripts/credential_proxy.py",
        ('        if unknown:\n            raise ValueError(\n',
         '        if False:\n            raise ValueError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "accept a verb the route table does not serve in a role's verb set, "
        "so a typo reads as policy",
    ),
    Mutation(
        "A3-route-roles-unknown-role",
        "agents/platform/scripts/credential_proxy.py",
        ('            if role not in CALLER_ROLES:\n                raise ValueError(\n',
         '            if False:\n                raise ValueError(\n'),
        "test_A3_the_import_checks_refuse_a_table_that_widens_the_profile_role",
        "accept a role name that no caller holds in ROUTE_ROLES, so a typo "
        "closes a route to everyone without a red test",
    ),
    Mutation(
        "A3-report-credential-any-route",
        "agents/platform/scripts/credential_proxy.py",
        ("        if task is not None and getattr(task, \"report_only\", False) and not report_credential_permits(self.command, self.path) and not findings_write_permits(self.command, self.path) and not report_vcs_read_permits(task, self.command, self.path) and not report_sa_role_watch_permits(task, self.command, self.path) and not report_upgrade_readiness_watch_permits(task, self.command, self.path) and not report_listing_none_watch_permits(task, self.command, self.path) and not report_eod_report_permits(task, self.command, self.path) and not findings_read_permits(self.command, self.path):\n",
         "        if False:\n"),
        "test_A3_a_report_credential_reaches_the_audit_report_routes_alone",
        "let a report credential reach every route, since a fleet audit only "
        "ever calls the store -- until its model output calls /v1/exec with "
        "no target to confine it",
    ),
    Mutation(
        "A3-sa-role-watch-switch-ignored",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not sa_role_watch_routes_on():\n        return False\n    trigger = getattr(task, \"trigger\", None)\n",
         "    if False:\n        return False\n    trigger = getattr(task, \"trigger\", None)\n"),
        "test_A3_the_sa_role_watch_reads_admit_that_scripts_report_credential_alone",
        "serve the reads whatever the switch says, since the claim is checked "
        "anyway -- until an install with no admission pin on the helpers "
        "profile lets a repointed entry carry the grant",
    ),
    Mutation(
        "A3-sa-role-watch-any-script",
        "agents/platform/scripts/credential_proxy.py",
        ('    if getattr(trigger, "script", "") != SA_ROLE_WATCH_SCRIPT:\n',
         '    if False:\n'),
        "test_A3_the_sa_role_watch_reads_admit_that_scripts_report_credential_alone",
        "let any built-in helper run on the profile use the reads, since every "
        "helper there is the install's own -- until another script entry on "
        "the profile reads every IAM policy with the broker's credential",
    ),
    Mutation(
        "A3-sa-role-watch-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ('    if (getattr(task, "profile", None) or "") != SA_ROLE_WATCH_PROFILE:\n        return False\n    return method == "GET"',
         '    if False:\n        return False\n    return method == "GET"'),
        "test_A3_the_sa_role_watch_reads_admit_that_scripts_report_credential_alone",
        "key the reads on the script name alone, since names are unique -- "
        "until a profile an admin wrote carries a script of that name",
    ),
    Mutation(
        "A3-sa-role-watch-any-project",
        "agents/platform/scripts/credential_proxy.py",
        ("        if project not in projects:\n            raise SaRoleWatchProjectRefused(project)\n",
         "        if False:\n            raise SaRoleWatchProjectRefused(project)\n"),
        "test_A3_the_sa_role_watch_reads_admit_that_scripts_report_credential_alone",
        "serve any project the script names, since it only reads -- until the "
        "route reads the policy of every project the broker's identity can see",
    ),
    Mutation(
        "A3-sa-role-watch-uncut-policy",
        "agents/platform/scripts/credential_proxy.py",
        ("        return sa_role_watch_policy_view(policy, emails)\n",
         "        return policy\n"),
        "test_A3_the_sa_role_watch_reads_admit_that_scripts_report_credential_alone",
        "hand the script the whole policy, since it filters by account itself "
        "-- until every member and condition title of the project reaches a "
        "task that only needed the install's own accounts",
    ),
    Mutation(
        "A3-fleet-audit-profile-any-tier",
        "charts/kube-agents/templates/fleet-audit-admission-policy.yaml",
        ("object.spec.allowedTiers.all(t, t in ['read', 'unattended'])\"\n",
         "object.spec.allowedTiers.all(t, t in ['read', 'unattended', 'write'])\"\n"),
        "test_A3_the_fleet_audit_profiles_policy_pins_each_widening_field",
        "let the fleet-audit profile list the write tier too, since a person "
        "might want to act on an audit's findings -- its built-in runs then "
        "carry a write tier no audit was designed for",
    ),
    Mutation(
        "A3-fleet-audit-profile-image-prefix-only",
        "charts/kube-agents/templates/fleet-audit-admission-policy.yaml",
        ("        variables.harnessImage.startsWith(variables.harnessRepository) &&\n"
         "        variables.harnessImage.substring(size(variables.harnessRepository)).matches(variables.imageSuffix)\n",
         "        variables.harnessImage.startsWith(variables.harnessRepository)\n"),
        "test_A3_the_fleet_audit_profiles_policy_pins_each_widening_field",
        "check only that the harness image starts with the chart's repository, "
        "since any tag passes anyway -- until a2a-worker-evil:tag passes too",
    ),
    Mutation(
        "A3-fleet-audit-profile-may-read-repositories",
        "charts/kube-agents/templates/fleet-audit-admission-policy.yaml",
        ("        (!has(object.spec.repositoryReads) || object.spec.repositoryReads == false) &&\n", ""),
        "test_A3_the_fleet_audit_profiles_policy_pins_each_widening_field",
        "let a hand edit turn on repository reads for the fleet-audit profile, "
        "since an audit might want the GitOps tree -- its unattended runs then "
        "read repositories the chart never granted",
    ),
    Mutation(
        "A3-fleet-audit-profile-any-parameter",
        "charts/kube-agents/templates/fleet-audit-admission-policy.yaml",
        ("variables.parameters.all(p, p.name in ['dry_run', 'report_only'] && (!has(p.required) || p.required == false))",
         "variables.parameters.all(p, (!has(p.required) || p.required == false))"),
        "test_A3_the_fleet_audit_profiles_policy_pins_each_widening_field",
        "allow any optional parameter on the fleet-audit profile, since none "
        "is required -- until project, location and cluster parameters make "
        "the gateway route cluster work to the fleet-wide runner",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-switch-always-rendered",
        "charts/kube-agents/templates/platform-agent-cr.yaml",
        ('    {{- $env = append $env (dict "name" $upgradeReadinessWatchRoutesName "value" "1") }}\n    {{- $env = append $env (dict "name" $listingNoneWatchRoutesName "value" "1") }}\n    {{- $env = append $env (dict "name" $eodReportRoutesName "value" "1") }}\n    {{- end }}\n',
         '    {{- $env = append $env (dict "name" $listingNoneWatchRoutesName "value" "1") }}\n    {{- $env = append $env (dict "name" $eodReportRoutesName "value" "1") }}\n    {{- end }}\n    {{- $env = append $env (dict "name" $upgradeReadinessWatchRoutesName "value" "1") }}\n'),
        "test_A3_the_helper_route_switches_render_only_where_the_helpers_pin_ships",
        "set the watch's switch on every install, since the gate checks the "
        "claim anyway -- until an install with no admission pin lets a "
        "repointed helpers entry carry the version reads",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-path-unpinned",
        "charts/kube-agents/templates/_helpers.tpl",
        (',"upgrade-readiness-watch":"/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"}\n',
         "}\n"),
        "test_A3_the_helper_route_switches_render_only_where_the_helpers_pin_ships",
        "leave the watch's entry unpinned until the image ships the script -- "
        "until a helpers entry by that name points at any file and still "
        "reaches the broker's version reads",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-any-refusal-is-api-disabled",
        "agents/platform/scripts/credential_proxy.py",
        ("    return bool(number) and named == {number}\n",
         "    return True\n"),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "read any disabled-API refusal that names a number as the project's own, "
        "since the marker says the API is off -- until a quota project's refusal "
        "files a project's clusters as none and its versions go ungraded",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-another-projects-id-is-api-disabled",
        "agents/platform/scripts/credential_proxy.py",
        ("        return re.search(UPGRADE_READINESS_WATCH_REFUSED_ID_PATTERN.format(project=re.escape(project)), refusal) is not None\n",
         "        return True\n"),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "read a disabled-API refusal naming no number as this project's, since "
        "gcloud names the project it was asked about -- until it names the quota "
        "project instead",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-switch-ignored",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not upgrade_readiness_watch_routes_on():\n        return False\n",
         "    if False:\n        return False\n"),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "serve the reads whatever the switch says, since the claim is checked "
        "anyway -- until an install with no admission pin on the helpers "
        "profile lets a repointed entry carry the grant",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-any-script",
        "agents/platform/scripts/credential_proxy.py",
        ('    if origin != REPORT_TRIGGER_ORIGIN or getattr(trigger, "script", "") != UPGRADE_READINESS_WATCH_SCRIPT:\n',
         '    if origin != REPORT_TRIGGER_ORIGIN:\n'),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "let any built-in helper run on the profile list the fleet's versions, "
        "since they are only versions -- until another script entry reads every "
        "project's clusters on the broker's credential",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-any-origin",
        "agents/platform/scripts/credential_proxy.py",
        ('    if origin != REPORT_TRIGGER_ORIGIN or getattr(trigger, "script", "") != UPGRADE_READINESS_WATCH_SCRIPT:\n',
         '    if getattr(trigger, "script", "") != UPGRADE_READINESS_WATCH_SCRIPT:\n'),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "key the reads on the script claim alone -- until a user-made "
        "schedule naming that script reaches the broker's own cluster list",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ('    if (getattr(task, "profile", None) or "") != UPGRADE_READINESS_WATCH_PROFILE:\n        return False\n',
         '    if False:\n        return False\n'),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "key the reads on the script name alone, since names are unique -- "
        "until a profile an admin wrote carries a script of that name",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-any-project",
        "agents/platform/scripts/credential_proxy.py",
        ("        if project not in projects:\n            raise UpgradeReadinessWatchProjectRefused(project)\n",
         "        if False:\n            raise UpgradeReadinessWatchProjectRefused(project)\n"),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "serve any project the script names, since it only reads versions -- "
        "until the route lists the clusters of every project the broker's "
        "identity can see, the scope's exclusions included",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-exclusions-ignored",
        "agents/platform/scripts/credential_proxy.py",
        ("    wanted = {management} | {p for p in (declared | members) if not policy._excluded_by(p, excludes)}\n",
         "    wanted = {management} | declared | members\n"),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "take the resolved scope's rows as they stand, since the publisher "
        "already applied the exclusions -- until a document written before an "
        "exclusion was added names a project the operator just carved out",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-uncut-clusters",
        "agents/platform/scripts/credential_proxy.py",
        ("            sa_role_watch_cut(cluster, UPGRADE_READINESS_WATCH_CLUSTER_FIELDS)\n",
         "            cluster\n"),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "hand the script the whole cluster list, since it reads only the "
        "version fields -- until every cluster's CA, endpoint and node "
        "service accounts reach a task that only needed versions",
    ),
    Mutation(
        "A3-upgrade-readiness-watch-any-configmap",
        "agents/platform/scripts/credential_proxy.py",
        ("                and argv[3].endswith(UPGRADE_READINESS_WATCH_RESOLVED_SCOPE_SUFFIX)\n",
         "                and True\n"),
        "test_A3_the_upgrade_readiness_watch_reads_admit_that_scripts_report_credential_alone",
        "let the reader fetch any ConfigMap in the namespace, since the code "
        "names only one -- until a changed derivation reads a ConfigMap that "
        "carries a credential",
    ),
    Mutation(
        "A3-listing-none-watch-switch-always-rendered",
        "charts/kube-agents/templates/platform-agent-cr.yaml",
        ('    {{- $env = append $env (dict "name" $listingNoneWatchRoutesName "value" "1") }}\n    {{- $env = append $env (dict "name" $eodReportRoutesName "value" "1") }}\n    {{- end }}\n',
         '    {{- $env = append $env (dict "name" $eodReportRoutesName "value" "1") }}\n    {{- end }}\n    {{- $env = append $env (dict "name" $listingNoneWatchRoutesName "value" "1") }}\n'),
        "test_A3_the_helper_route_switches_render_only_where_the_helpers_pin_ships",
        "set the watch's switch on every install, since the gate checks the "
        "claim anyway -- until an install with no admission pin lets a "
        "repointed helpers entry read the broker's listing",
    ),
    Mutation(
        "A3-listing-none-watch-path-unpinned",
        "charts/kube-agents/templates/_helpers.tpl",
        ('"listing-none-watch":"/opt/kube-agents/scripts/helpers/listing_none_watch.py",',
         ""),
        "test_A3_the_helper_route_switches_render_only_where_the_helpers_pin_ships",
        "leave the watch's entry unpinned until the image ships the script -- "
        "until a helpers entry by that name points at any file and still "
        "reaches the broker's listing",
    ),
    Mutation(
        "A3-listing-none-watch-profile-entry-off-its-pin",
        "charts/kube-agents/templates/profiles.yaml",
        ('      path: {{ index (include "kube-agents.helpersScriptPaths" . | fromJson) "listing-none-watch" }}\n',
         "      path: /opt/kube-agents/scripts/helpers/listing_none_watch_row.py\n"),
        "test_A3_the_helpers_profile_lists_each_granted_script_at_its_pinned_path",
        "name the profile's entry by the _row.py convention the other helper "
        "ports use, since the profile is the chart's own -- until the entry "
        "the broker's listing grant trusts runs a file the image never vetted, "
        "or the admission policy refuses the chart's own helpers profile",
    ),
    Mutation(
        "A3-listing-none-watch-switch-ignored",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not listing_none_watch_routes_on():\n        return False\n",
         "    if False:\n        return False\n"),
        "test_A3_the_listing_none_watch_read_admits_that_scripts_report_credential_alone",
        "serve the read whatever the switch says, since the claim is checked "
        "anyway -- until an install with no admission pin on the helpers "
        "profile lets a repointed entry carry the grant",
    ),
    Mutation(
        "A3-listing-none-watch-any-script",
        "agents/platform/scripts/credential_proxy.py",
        ('    if origin != REPORT_TRIGGER_ORIGIN or getattr(trigger, "script", "") != LISTING_NONE_WATCH_SCRIPT:\n',
         '    if origin != REPORT_TRIGGER_ORIGIN:\n'),
        "test_A3_the_listing_none_watch_read_admits_that_scripts_report_credential_alone",
        "let any built-in helper run on the profile read the listing, since it "
        "is only repository names -- until another script entry learns which "
        "repositories the install manages and which it can't reach",
    ),
    Mutation(
        "A3-listing-none-watch-any-origin",
        "agents/platform/scripts/credential_proxy.py",
        ('    if origin != REPORT_TRIGGER_ORIGIN or getattr(trigger, "script", "") != LISTING_NONE_WATCH_SCRIPT:\n',
         '    if getattr(trigger, "script", "") != LISTING_NONE_WATCH_SCRIPT:\n'),
        "test_A3_the_listing_none_watch_read_admits_that_scripts_report_credential_alone",
        "key the read on the script claim alone -- until a user-made "
        "schedule naming that script reaches the broker's listing",
    ),
    Mutation(
        "A3-listing-none-watch-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ('    if (getattr(task, "profile", None) or "") != LISTING_NONE_WATCH_PROFILE:\n        return False\n',
         '    if False:\n        return False\n'),
        "test_A3_the_listing_none_watch_read_admits_that_scripts_report_credential_alone",
        "key the read on the script name alone, since names are unique -- "
        "until a profile an admin wrote carries a script of that name",
    ),
    Mutation(
        "A3-listing-none-watch-listed-passed",
        "agents/platform/scripts/credential_proxy.py",
        ("            answer.get(proposal_listing.REPOSITORIES_FIELD), LISTING_NONE_WATCH_REPOSITORY_FIELDS, LISTING_NONE_WATCH_STATES\n",
         "            answer.get(proposal_listing.REPOSITORIES_FIELD), LISTING_NONE_WATCH_REPOSITORY_FIELDS\n"),
        "test_A3_the_listing_none_watch_read_admits_that_scripts_report_credential_alone",
        "pass on every managed repository's state and path, since it is only "
        "names -- until the read approved as the listing's none side tells a "
        "helper script every repository the install manages",
    ),
    Mutation(
        "A3-listing-none-watch-uncut",
        "agents/platform/scripts/credential_proxy.py",
        ("        self._json(HTTPStatus.OK, listing_none_watch_view(answer))\n",
         "        self._json(HTTPStatus.OK, answer)\n"),
        "test_A3_the_listing_none_watch_read_admits_that_scripts_report_credential_alone",
        "hand the script the whole listing, since it reads only the none side "
        "-- until every managed repository's open pull requests and the bot's "
        "login reach a task that only needed which repositories are unlistable",
    ),
    Mutation(
        "A3-eod-report-switch-always-rendered",
        "charts/kube-agents/templates/platform-agent-cr.yaml",
        ('    {{- $env = append $env (dict "name" $eodReportRoutesName "value" "1") }}\n    {{- end }}\n',
         '    {{- end }}\n    {{- $env = append $env (dict "name" $eodReportRoutesName "value" "1") }}\n'),
        "test_A3_the_helper_route_switches_render_only_where_the_helpers_pin_ships",
        "set the recap's switch on every install, since the gate checks the "
        "claim anyway -- until an install with no admission pin lets a "
        "repointed helpers entry read the event ledger",
    ),
    Mutation(
        "A3-eod-report-path-unpinned",
        "charts/kube-agents/templates/_helpers.tpl",
        ('{"eod-event-watcher-daily-report":"/opt/kube-agents/scripts/helpers/eod_report_generator.py",',
         "{"),
        "test_A3_the_helper_route_switches_render_only_where_the_helpers_pin_ships",
        "leave the recap's entry unpinned, since the image puts the script at "
        "one path anyway -- until a helpers entry by that name points at any "
        "file and still reads the event ledger through the broker",
    ),
    Mutation(
        "A3-eod-report-switch-ignored",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not eod_report_routes_on():\n        return False\n",
         "    if False:\n        return False\n"),
        "test_A3_the_eod_report_read_admits_that_scripts_report_credential_alone",
        "serve the read whatever the switch says, since the claim is checked "
        "anyway -- until an install with no admission pin on the helpers "
        "profile lets a repointed entry read the event ledger",
    ),
    Mutation(
        "A3-eod-report-any-script",
        "agents/platform/scripts/credential_proxy.py",
        ('    if getattr(trigger, "script", "") != EOD_REPORT_SCRIPT:\n',
         '    if False:\n'),
        "test_A3_the_eod_report_read_admits_that_scripts_report_credential_alone",
        "let any built-in helper run on the profile read the ledger, since every "
        "helper there is the install's own -- until another script entry on "
        "the profile reads every event message the watcher forwarded",
    ),
    Mutation(
        "A3-eod-report-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ('    if (getattr(task, "profile", None) or "") != EOD_REPORT_PROFILE:\n        return False\n',
         '    if False:\n        return False\n'),
        "test_A3_the_eod_report_read_admits_that_scripts_report_credential_alone",
        "key the read on the script name alone, since names are unique -- "
        "until a profile an admin wrote carries a script of that name",
    ),
    Mutation(
        "A3-eod-report-any-query",
        "agents/platform/scripts/credential_proxy.py",
        ("        if form is None or not form.fullmatch(value):\n            return None\n",
         "        if form is None:\n            continue\n"),
        "test_A3_the_eod_report_read_admits_that_scripts_report_credential_alone",
        "pass the query on as the script wrote it, since the listener rebuilds "
        "it anyway -- until a parameter the read never takes, or a value "
        "outside its form, reaches the listener on the broker's token",
    ),
    Mutation(
        "A3-eod-report-route-ungated",
        "agents/platform/scripts/credential_proxy.py",
        ('        if task is None or not getattr(task, "report_only", False) or not report_eod_report_permits(task, self.command, self.path) or target is None:\n',
         '        if target is None:\n'),
        "test_A3_the_eod_report_read_admits_that_scripts_report_credential_alone",
        "trust the task gate in front of the route, since a report credential "
        "is held there -- until a caller with no task credential, or a task "
        "with a target, reads the ledger through the route",
    ),
    Mutation(
        "A3-eod-report-unredacted",
        "agents/platform/scripts/credential_proxy.py",
        ("            payload, redacted = redact_reply_body(payload, principal.role, REDACTED_REPORT_READ_ROLES)\n",
         "            redacted = 0\n"),
        "test_A3_the_eod_report_read_admits_that_scripts_report_credential_alone",
        "relay the ledger page as the listener sent it, since Session KV wrote "
        "it -- until a row whose message carries a token reaches the profile "
        "caller as tool output",
    ),
    Mutation(
        "A3-report-vcs-read-any-schedule",
        "agents/platform/scripts/credential_proxy.py",
        ("    profile = REPORT_VCS_READ_SCHEDULES.get(stream)\n",
         "    profile = getattr(task, \"profile\", None)\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "let every scheduled run read repositories, since the reads are "
        "read-only anyway -- until a fleet audit's model output clones every "
        "managed repository under a credential nobody listed for it",
    ),
    Mutation(
        "A3-report-vcs-read-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not profile or (getattr(task, \"profile\", None) or \"\") != profile:\n",
         "    if not profile:\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "key the table on the schedule name alone, since names are unique -- "
        "until a run on another profile carries the listed name",
    ),
    Mutation(
        "A3-report-vcs-read-any-origin",
        "agents/platform/scripts/credential_proxy.py",
        ("    if trigger is None or getattr(trigger, \"origin\", \"\") != REPORT_TRIGGER_ORIGIN:\n",
         "    if trigger is None:\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "drop the built-in check, since only built-ins run at the report tier "
        "today -- until a trigger of another origin reaches it",
    ),
    Mutation(
        "A3-report-vcs-read-name-unchecked",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not stream or getattr(trigger, \"name\", \"\") != f\"{REPORT_TRIGGER_SCHEDULE_SOURCE}/{stream}\":\n",
         "    if not stream:\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "trust the stream claim alone, since the verifier checks it -- until a "
        "trigger names one schedule and claims another's stream",
    ),
    Mutation(
        "A3-report-vcs-read-takes-a-write",
        "agents/platform/scripts/credential_proxy.py",
        ("    return repo_read_credential_permits(method, path)\n",
         "    return True\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "admit a listed schedule on every route, since its table entry was "
        "reviewed -- until its model output publishes a branch or calls /v1/exec",
    ),
    Mutation(
        "A3-report-vcs-read-table-lists-the-canary",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"compliance-audit\": \"fleet-audit\",\n",
         "    \"compliance-audit\": \"fleet-audit\",\n    \"compliance-audit-canary\": \"fleet-audit\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "list the canary beside its audit, since it runs the same checks -- "
        "so a shadow run reads every managed repository though no flip "
        "listed it",
    ),
    Mutation(
        "A3-report-vcs-read-table-lists-another-fleet-audit",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"stockout-prevention\": \"fleet-audit\",\n})\n",
         "    \"stockout-prevention\": \"fleet-audit\",\n    \"fleet-consistency-drift\": \"fleet-audit\",\n})\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "list every fleet audit at once, to save a pull request per flip -- "
        "so an audit whose flip isn't prepared reads every managed repository "
        "a release early",
    ),
    Mutation(
        "A3-report-vcs-read-table-keys-the-cost-audit-off-its-gate-row",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"fleet-wide-cost-analysis\": \"fleet-audit\",\n",
         "    \"fleet-waste\": \"fleet-audit\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "key the cost audit on its collector's name rather than its job's -- "
        "so the flip's built-in run, named for the job, is refused its reads "
        "(the shipped-table pin catches it; the gate-row check catches the "
        "same key when the expected table is edited with it)",
    ),
    Mutation(
        "A3-report-vcs-read-table-drops-the-profile-pin",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"compliance-audit\": \"fleet-audit\",\n",
         "    \"compliance-audit\": \"cluster\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "pin the audit to another profile in the table and not the schedule "
        "-- so the fleet-audit run is refused its reads and another "
        "profile's run of that schedule gets them",
    ),
    Mutation(
        "A3-report-vcs-read-table-lists-the-ai-security-canary",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"ai-security-audit\": \"fleet-audit\",\n",
         "    \"ai-security-audit\": \"fleet-audit\",\n    \"ai-security-audit-canary\": \"fleet-audit\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "list the AI security canary beside its audit, since it runs the same "
        "checks -- so a shadow run reads every managed repository though no "
        "flip listed it",
    ),
    Mutation(
        "A3-report-vcs-read-table-lists-the-obtainability-canary",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"obtainability-audit\": \"fleet-audit\",\n",
         "    \"obtainability-audit\": \"fleet-audit\",\n    \"obtainability-audit-canary\": \"fleet-audit\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "list the obtainability canary beside its audit, since it runs the same "
        "checks -- so a shadow run reads every managed repository though no "
        "flip listed it",
    ),
    Mutation(
        "A3-report-vcs-read-table-drops-the-obtainability-profile-pin",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"obtainability-audit\": \"fleet-audit\",\n",
         "    \"obtainability-audit\": \"cluster\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "pin the audit to another profile in the table and not the schedule "
        "-- so the fleet-audit run is refused its reads and another "
        "profile's run of that schedule gets them",
    ),
    Mutation(
        "A3-report-vcs-read-table-drops-the-ai-security-profile-pin",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"ai-security-audit\": \"fleet-audit\",\n",
         "    \"ai-security-audit\": \"cluster\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "pin the audit to another profile in the table and not the schedule "
        "-- so the fleet-audit run is refused its reads and another "
        "profile's run of that schedule gets them",
    ),
    Mutation(
        "A3-report-vcs-read-table-lists-the-patch-canary",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"security-patch-orchestrator\": \"fleet-audit\",\n",
         "    \"security-patch-orchestrator\": \"fleet-audit\",\n    \"security-patch-orchestrator-canary\": \"fleet-audit\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "list the security-patch canary beside its audit, since it runs the "
        "same checks -- so a shadow run reads every managed repository though "
        "no flip listed it",
    ),
    Mutation(
        "A3-report-vcs-read-table-lists-the-patch-audit-under-another-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"security-patch-orchestrator\": \"fleet-audit\",\n",
         "    \"security-patch-audit\": \"fleet-audit\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "key the security-patch audit on a shorter audit name and not its "
        "schedule's -- so its built-in run, whose trigger is "
        "schedule/security-patch-orchestrator, is refused its reads, and a "
        "schedule of the other name gets them",
    ),
    Mutation(
        "A3-report-vcs-read-table-drops-the-patch-profile-pin",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"security-patch-orchestrator\": \"fleet-audit\",\n",
         "    \"security-patch-orchestrator\": \"cluster\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "pin the security-patch audit to another profile in the table and not "
        "the schedule -- so the fleet-audit run is refused its reads and "
        "another profile's run of that schedule gets them",
    ),
    Mutation(
        "A3-report-vcs-read-table-lists-the-stockout-canary",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"stockout-prevention\": \"fleet-audit\",\n",
         "    \"stockout-prevention\": \"fleet-audit\",\n    \"stockout-prevention-canary\": \"fleet-audit\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "list the stockout canary beside its audit, since it runs the same "
        "checks -- so a shadow run reads every managed repository though no "
        "flip listed it",
    ),
    Mutation(
        "A3-report-vcs-read-table-drops-the-stockout-profile-pin",
        "agents/platform/scripts/credential_proxy.py",
        ("    \"stockout-prevention\": \"fleet-audit\",\n",
         "    \"stockout-prevention\": \"cluster\",\n"),
        "test_A3_a_listed_schedules_report_credential_also_reaches_the_version_control_read_verbs",
        "pin the stockout audit to another profile in the table and not the "
        "schedule -- so the fleet-audit run is refused its reads and another "
        "profile's run of that schedule gets them",
    ),
    Mutation(
        "A3-repo-read-credential-any-route",
        "agents/platform/scripts/credential_proxy.py",
        ("        if task is not None and getattr(task, \"repo_read_only\", False) and not repo_read_credential_permits(self.command, self.path):\n",
         "        if False:\n"),
        "test_A3_a_repo_read_credential_reaches_the_version_control_read_verbs_alone",
        "let a repository-read credential reach every route, since the "
        "planner profile only ever reads -- until its model output calls "
        "/v1/exec with no target to confine it, or a write verb",
    ),
    Mutation(
        "A3-repo-read-allowlist-takes-a-write",
        "agents/platform/scripts/credential_proxy.py",
        ('    "branch-view",\n})\n\n# Every (method, path) a repository-read',
         '    "branch-view",\n    "proposal-create",\n})\n\n# Every (method, path) a repository-read'),
        "test_A3_a_repo_read_credential_reaches_the_version_control_read_verbs_alone",
        "add proposal-create to the read verbs so a planner can draft its "
        "proposal, on a credential the dispatcher mints with no confirm",
    ),
    Mutation(
        "A3-repo-read-allowlist-takes-a-read-beyond-the-seven",
        "agents/platform/scripts/credential_proxy.py",
        ('    "branch-view",\n})\n\n# Every (method, path) a repository-read',
         '    "branch-view",\n    "proposal-commits",\n})\n\n# Every (method, path) a repository-read'),
        "test_A3_a_repo_read_credential_reaches_the_version_control_read_verbs_alone",
        "add one more harmless-looking read verb to the allowlist without "
        "the decision that fixed the list at seven",
    ),
    Mutation(
        "A3-unattended-write-verbs-client-has-one-more",
        "agents/platform/scripts/credential_proxy_client.py",
        ('    "proposal-view",\n    "identity",\n})\n',
         '    "proposal-view",\n    "identity",\n    "proposal-commits",\n})\n'),
        "test_A3_the_client_and_the_broker_hold_one_list_of_unattended_write_verbs",
        "send the report credential on one more read verb in the client, since "
        "the broker refuses what its own list does not name",
    ),
    Mutation(
        "A3-unattended-write-verbs-broker-drops-one",
        "agents/platform/scripts/credential_proxy.py",
        ('    "proposal-view",\n    "identity",\n})\n',
         '    "proposal-view",\n})\n'),
        "test_A3_the_client_and_the_broker_hold_one_list_of_unattended_write_verbs",
        "drop a read from the broker's list of an unattended write, since no "
        "rule of the broker reads the list yet",
    ),
    Mutation(
        "A3-profile-mcp-repo-read-as-a-task",
        "agents/platform/scripts/credential_proxy.py",
        (' or getattr(principal.task, "repo_read_only", False):\n        return (\n',
         ':\n        return (\n'),
        "test_A3_a_repo_read_credential_reaches_the_version_control_read_verbs_alone",
        "read a repository-read credential as a task on the MCP relay, "
        "since the route gate closes the relay to it anyway",
    ),
    Mutation(
        "A3-audit-report-read-credential-any-route",
        "agents/platform/scripts/credential_proxy.py",
        ("            and not audit_report_read_credential_permits(self.command, self.path)\n        ):\n",
         "            and False\n        ):\n"),
        "test_A3_an_audit_report_read_credential_reaches_the_read_routes_of_the_report_store_alone",
        "let an audit-report-read credential reach every route, since the "
        "profile that holds it is read-only -- a credential with no target "
        "then reaches /v1/exec and the relays, which confine by a target",
    ),
    Mutation(
        "A3-audit-report-read-allowlist-takes-a-write",
        "agents/platform/scripts/credential_proxy.py",
        ('    ("GET", re.compile(f"{_REPORT_STREAM}/runs/{_REPORT_REPORT}")),\n)\n\n\ndef audit_report_read_credential_permits',
         '    ("GET", re.compile(f"{_REPORT_STREAM}/runs/{_REPORT_REPORT}")),\n'
         '    ("PUT", re.compile(f"{_REPORT_STREAM}/latest")),\n)\n\n\ndef audit_report_read_credential_permits'),
        "test_A3_an_audit_report_read_credential_reaches_the_read_routes_of_the_report_store_alone",
        "add the write of a stream's latest report to the read list, so that "
        "the persona can correct a report -- a profile on the reader list "
        "then writes each stream with a credential that has no trigger",
    ),
    Mutation(
        "A3-audit-report-read-allowlist-takes-the-run-start-record",
        "agents/platform/scripts/credential_proxy.py",
        ('    ("GET", re.compile(f"{_REPORT_STREAM}/runs/{_REPORT_REPORT}")),\n)\n\n\ndef audit_report_read_credential_permits',
         '    ("GET", re.compile(f"{_REPORT_STREAM}/runs/{_REPORT_REPORT}")),\n'
         '    ("GET", re.compile(f"{_REPORT_STREAM}/runs/{_REPORT_RUN_START}")),\n)\n\n\ndef audit_report_read_credential_permits'),
        "test_A3_an_audit_report_read_credential_reaches_the_read_routes_of_the_report_store_alone",
        "add one more read of the store to the list, a record that a run "
        "keeps for itself, without the decision that fixed the list at six",
    ),
    Mutation(
        "A3-audit-report-read-list-drops-the-store-key-rule",
        "agents/platform/scripts/credential_proxy.py",
        ("        return False\n    return report_credential_permits(method, path)\n",
         "        return False\n    return True\n"),
        "test_A3_an_audit_report_read_credential_reaches_the_read_routes_of_the_report_store_alone",
        "answer from the new list alone, since each of its entries is an "
        "entry of the report credential's list -- a store key that decodes "
        "to a traversal then passes the gate",
    ),
    Mutation(
        "A3-profile-mcp-audit-report-read-as-a-task",
        "agents/platform/scripts/credential_proxy.py",
        ('    if getattr(principal.task, "audit_report_read_only", False):\n        principal = replace(principal, task=None)\n',
         ""),
        "test_A3_an_audit_report_read_credential_reaches_the_read_routes_of_the_report_store_alone",
        "read an audit-report-read credential as a task on the MCP relay, "
        "since the route gate closes the relay to it anyway",
    ),
    Mutation(
        "A3-namespace-credential-any-route",
        "agents/platform/scripts/credential_proxy.py",
        ("        if self.principal.task_namespace is not None and not namespace_credential_permits(self.command, self.path):\n",
         "        if False:\n"),
        "test_A3_a_namespace_credential_reaches_the_documentation_relay_alone",
        "let a credential with a namespace target reach every route, since "
        "the worker's kubectl goes to the proxy -- until an install sends it "
        "to /v1/exec, where no rule holds a command to the namespace",
    ),
    Mutation(
        "A3-namespace-target-as-a-cluster-task",
        "agents/platform/scripts/credential_proxy.py",
        ("        if claims.target.namespace is not None:\n",
         "        if False:\n"),
        "test_A3_a_namespace_credential_reaches_the_documentation_relay_alone",
        "drop the namespace branch of admit in a rebase over another target "
        "shape, since a namespace target names a cluster too and the cluster "
        "rules already confine it",
    ),
    Mutation(
        "A3-namespace-target-empty-as-a-cluster-task",
        "agents/platform/scripts/credential_proxy.py",
        ("        if claims.target.namespace is not None:\n",
         "        if claims.target.namespace:\n"),
        "test_A3_a_namespace_credential_reaches_the_documentation_relay_alone",
        "test the namespace for truth, the usual way to ask for a string -- "
        "so a target whose namespace reads as empty is a plain cluster task",
    ),
    Mutation(
        "A3-target-attribute-check-dropped",
        "agents/platform/scripts/credential_proxy.py",
        ("        if frozenset(field.name for field in dataclass_fields(claims.target)) != TASK_TARGET_ATTRIBUTES:\n",
         "        if False:\n"),
        "test_A3_a_namespace_credential_reaches_the_documentation_relay_alone",
        "drop the check of the target's attributes, since the verifier "
        "already refuses a key it does not know -- so the next attribute the "
        "verifier learns is read here as a target without it",
    ),
    Mutation(
        "A3-namespace-allowlist-takes-each-mcp-server",
        "agents/platform/scripts/credential_proxy.py",
        ('    ("POST", re.compile(re.escape(mcp_policy.MCP_RELAY_PREFIX + NAMESPACE_CREDENTIAL_MCP_SERVER))),\n',
         '    ("POST", re.compile(re.escape(mcp_policy.MCP_RELAY_PREFIX) + "[a-z_]+")),\n'),
        "test_A3_a_namespace_credential_reaches_the_documentation_relay_alone",
        "list the MCP relay by its prefix, since the profile table already "
        "narrows the servers -- and the gke server then answers a task that "
        "is held to one namespace",
    ),
    Mutation(
        "A3-claims-only-admitted-as-a-task",
        "agents/platform/scripts/credential_proxy.py",
        ("        if claims.claims_only:\n            return principal\n",
         "        if False:\n            return principal\n"),
        "test_A3_a_claims_only_credential_is_admitted_as_no_task",
        "drop the claims-only branch, since the verifier already checked the "
        "shape -- the credential then reaches the targetless-task path, not "
        "the no-task one",
    ),
    Mutation(
        "A3-schedule-route-prefix-match",
        "agents/platform/scripts/schedule_tool.py",
        ("    return path == SCHEDULE_ROUTE\n",
         "    return path.startswith(SCHEDULE_ROUTE)\n"),
        "test_A3_the_schedule_route_answers_every_verb_with_not_available_and_calls_nothing",
        "match the schedule route as a prefix, like the relay's other routes -- "
        "every look-alike path then reaches the tool's handler",
    ),
    Mutation(
        "A3-schedule-tool-ignores-its-switch",
        "agents/platform/scripts/credential_proxy.py",
        ("        if not self.schedule_tool_enabled:\n",
         "        if False:\n"),
        "test_A3_the_schedule_route_answers_every_verb_with_not_available_and_calls_nothing",
        "drop the on/off check, since every verb fails closed anyway -- the "
        "tool is then offered on installs that mint no run claims",
    ),
    Mutation(
        "A3-schedule-route-falls-through-to-the-relay",
        "agents/platform/scripts/credential_proxy.py",
        ("        rule, reply = schedule_tool.reply(message)\n",
         "        return self._handle_mcp_relay()\n"),
        "test_A3_the_schedule_route_answers_every_verb_with_not_available_and_calls_nothing",
        "hand the schedule route to the MCP relay like any brokered server -- "
        "the request then leaves the broker",
    ),
    Mutation(
        "A3-schedule-tool-answers-a-call",
        "agents/platform/scripts/schedule_tool.py",
        ("            if name in TOOL_NAMES:\n                return RULE_NOT_AVAILABLE, not_available(request_id)\n",
         "            if name in TOOL_NAMES:\n                return RULE_NOT_AVAILABLE, {\"jsonrpc\": mcp_policy.JSONRPC_VERSION, \"id\": request_id, \"result\": {}}\n"),
        "test_A3_the_schedule_route_answers_every_verb_with_not_available_and_calls_nothing",
        "answer a tool call with an empty success while the writer is wired up "
        "-- the agent then reads a write that never happened as done",
    ),
    Mutation(
        "A3-schedule-route-opened-to-chat",
        "agents/platform/scripts/credential_proxy.py",
        ("    (schedule_tool.SCHEDULE_ROUTE, (CALLER_ROLE_SESSION, CALLER_ROLE_PROFILE)),\n",
         "    (schedule_tool.SCHEDULE_ROUTE, (CALLER_ROLE_SESSION, CALLER_ROLE_PROFILE, CALLER_ROLE_CHAT)),\n"),
        "test_A3_the_schedule_route_answers_every_verb_with_not_available_and_calls_nothing",
        "let the chat role reach the schedule tool, as it reaches the relay -- "
        "the gateway holds no requester to write on",
    ),
    Mutation(
        "A3-schedule-claims-on-every-route",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not carry or getattr(claims, \"requester\", None) is None:\n",
         "    if getattr(claims, \"requester\", None) is None:\n"),
        "test_A3_the_schedule_claims_ride_the_schedule_route_alone",
        "carry the requester and interactive on every route, so any handler can "
        "read them -- a route that grants on them later then grants off the tool",
    ),
    Mutation(
        "A3-schedule-client-route-prefix-match",
        "agents/platform/scripts/credential_proxy_client.py",
        ("    return path == SCHEDULE_ROUTE\n",
         "    return path.startswith(SCHEDULE_ROUTE)\n"),
        "test_A3_the_clients_send_a_claims_only_credential_on_the_schedule_and_report_routes_alone",
        "match the schedule route as a prefix in the client -- a claims-only "
        "credential then goes to look-alike paths",
    ),
    Mutation(
        "A3-schedule-client-sends-claims-only-everywhere",
        "agents/platform/scripts/credential_proxy_client.py",
        ("            allowed = _audit_reports_path(path) or _schedule_path(path)\n",
         "            allowed = True\n"),
        "test_A3_the_clients_send_a_claims_only_credential_on_the_schedule_and_report_routes_alone",
        "send a claims-only credential everywhere, since the broker treats it "
        "as no task -- every route then sees a credential it need not",
    ),
    Mutation(
        "A3-schedule-go-relay-ignores-repo-read",
        "a2a/worker-adapter/mcprelay.go",
        (" &&\n\t\tstring(nats[\"repo_read\"]) != \"true\"\n",
         "\n"),
        "test_A3_the_clients_send_a_claims_only_credential_on_the_schedule_and_report_routes_alone",
        "drop the repo_read clause from the Go relay's claims-only reading -- "
        "it then sends a repository-read credential to the schedule server, "
        "which the Python client withholds",
    ),
    Mutation(
        "A3-schedule-writer-takes-any-credential",
        "a2a/gateway/schedule_writer.go",
        ("\tcase !c.ClaimsOnly(nil):\n", "\tcase false:\n"),
        "test_A3_the_writer_refuses_all_but_a_persons_own_claims_only_credential",
        "take a targeted, report or child's credential as a person's own turn "
        "-- an agent below the turn, or an unattended run, writes schedules",
    ),
    Mutation(
        "A3-schedule-writer-ignores-the-pod",
        "a2a/gateway/schedule_writer.go",
        ("\tcase c.Pod == \"\" || c.Pod != pod:\n", "\tcase c.Pod == \"\":\n"),
        "test_A3_the_writer_refuses_all_but_a_persons_own_claims_only_credential",
        "answer an ask whose subject names another pod than the credential's "
        "-- a credential lifted from one pod is used from another",
    ),
    Mutation(
        "A3-schedule-writer-skips-the-live-task-check",
        "a2a/gateway/schedule_writer.go",
        ("\tif i < 0 || rec.Tasks[i].TerminalObserved || rec.Tasks[i].Canceled {\n",
         "\tif i < 0 {\n"),
        "test_A3_the_writer_holds_the_task_live_and_the_credential_unrevoked",
        "accept a credential whose task has ended -- a copied credential "
        "writes schedules long after its turn",
    ),
    Mutation(
        "A3-schedule-writer-skips-liveness-for-a-task-credential",
        "a2a/gateway/schedule_writer.go",
        ("\tconst notLive = \"the credential's turn isn't live\"\n",
         "\tconst notLive = \"the credential's turn isn't live\"\n\tif !session {\n\t\treturn \"\"\n\t}\n"),
        "test_A3_a_task_credential_is_verified_and_held_to_its_live_task",
        "serve a dispatcher's claims-only credential without checking its task "
        "is live -- a copied profile-worker credential writes after its task ends",
    ),
    Mutation(
        "A3-schedule-writer-reads-a-task-credential-as-a-sessions",
        "a2a/gateway/schedule_writer.go",
        ("\t\tif err == nil {\n\t\t\treturn c, false, nil\n\t\t}\n",
         "\t\tif err == nil {\n\t\t\treturn c, true, nil\n\t\t}\n"),
        "test_A3_a_task_credential_is_verified_and_held_to_its_live_task",
        "treat a task credential as a session turn credential -- the checks "
        "that fit one credential are applied to the other",
    ),
    Mutation(
        "A3-schedule-confirm-stamps-someone-else",
        "a2a/gateway/schedule_confirm.go",
        ("newUserSchedule(c, p.Requester, g.cfg.CreatorPolicyUID)",
         "newUserSchedule(c, TaskRequester{Backend: p.Requester.Backend}, g.cfg.CreatorPolicyUID)"),
        "test_A3_the_confirmed_commit_stamps_the_records_requester_alone",
        "stamp a creator other than the proposal record's requester -- a "
        "schedule would run at another person's tier",
    ),
    Mutation(
        "A3-schedule-confirm-create-overwrites",
        "a2a/gateway/schedule_confirm.go",
        ("\t\tif err := g.scheduleStore.Create(ctx, u); err != nil {\n",
         "\t\tif err := g.scheduleStore.Update(ctx, u); err != nil {\n"),
        "test_A3_the_confirmed_create_only_creates_and_the_update_holds_its_version",
        "write the confirmed create over whatever has the name -- another "
        "person's schedule could be replaced and re-stamped",
    ),
    Mutation(
        "A3-schedule-confirm-update-ignores-its-version",
        "a2a/gateway/schedule_confirm.go",
        ("\t\tif u.GetGeneration() != form.Metadata.Generation {\n", "\t\tif false {\n"),
        "test_A3_the_confirmed_create_only_creates_and_the_update_holds_its_version",
        "apply a confirmed update over a schedule that changed since the "
        "person saw it -- they confirm one schedule and another is written",
    ),
    Mutation(
        "A3-schedule-confirm-writes-on-the-call",
        "a2a/gateway/schedule_confirm.go",
        ("\tif _, err := g.Propose(ctx, ProposalSchedule,",
         "\t_ = g.scheduleStore.Create(ctx, newUserSchedule(c, call.requester, g.cfg.CreatorPolicyUID))\n"
         "\tif _, err := g.Propose(ctx, ProposalSchedule,"),
        "test_A3_create_and_update_write_nothing_on_the_call",
        "write the schedule when it is proposed -- nothing waits for the "
        "person's confirm",
    ),
    Mutation(
        "A3-schedule-gateway-create-without-the-uid",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("\tif creatorPolicyUID == \"\" || !AgentSchedulesEnabled() || !scheduleWriterRendered(agent) {\n",
         "\tif !AgentSchedulesEnabled() || !scheduleWriterRendered(agent) {\n"),
        "test_A3_the_gateway_may_create_update_and_delete_schedules_only_for_the_writer",
        "grant the gateway create on AgentSchedules with no creator policy in "
        "place -- a create whose stamp counts for nothing, or one admission "
        "would refuse",
    ),
    Mutation(
        "A3-schedule-tool-served-with-agentschedules-off",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("\treturn AgentSchedulesEnabled() && runClaimsDecide(agent).on\n",
         "\treturn runClaimsDecide(agent).on\n"),
        "test_A3_the_gateway_may_create_update_and_delete_schedules_only_for_the_writer",
        "offer the schedule tool and hand the gateway its key with "
        "AgentSchedules off -- a tool the gateway can only refuse",
    ),
    Mutation(
        "A3-schedule-writer-ignores-revocation",
        "a2a/gateway/schedule_writer.go",
        ("\t\tif cred := rec.Tasks[i].SessionCredential; cred == nil || cred.ID != c.ID {\n",
         "\t\tif cred := rec.Tasks[i].SessionCredential; cred == nil {\n"),
        "test_A3_the_writer_holds_the_task_live_and_the_credential_unrevoked",
        "accept a session credential the turn no longer holds -- a revoked "
        "credential still writes",
    ),
    Mutation(
        "A3-schedule-writer-answers-any-reply-subject",
        "a2a/gateway/schedule_writer.go",
        ("\t\t\t\tif err != nil || !lib.ValidScheduleReplySubject(m.Reply) {\n",
         "\t\t\t\tif err != nil {\n"),
        "test_A3_the_writer_answers_only_a_schedule_reply_subject",
        "answer on whatever reply subject the ask names -- the broker steers "
        "the gateway's answer onto a subject its wider grants reach",
    ),
    Mutation(
        "A3-schedule-writer-touches-another-persons-schedule",
        "a2a/gateway/schedule_writer.go",
        ("\ta := u.GetAnnotations()\n\treturn requester.Backend != \"\" && requester.Subject != \"\" &&\n\t\ta[agentScheduleCreatedByBackendAnnotation] == requester.Backend &&\n\t\ta[agentScheduleCreatedBySubjectAnnotation] == requester.Subject\n",
         "\treturn true\n"),
        "test_A3_the_writer_acts_on_the_requesters_own_user_schedules_alone",
        "treat every user schedule as the requester's -- one person pauses, "
        "runs or deletes another's",
    ),
    Mutation(
        "A3-schedule-writer-reads-a-creator-from-the-call",
        "a2a/gateway/schedule_writer.go",
        ("type scheduleArguments struct {\n\tName string `json:\"name\"`\n}\n",
         "type scheduleArguments struct {\n\tName    string `json:\"name\"`\n\tCreator string `json:\"creator\"`\n}\n"),
        "test_A3_the_creator_is_never_taken_from_the_call",
        "read a creator from the call -- the agent names whose tier a run goes at",
    ),
    Mutation(
        "A3-schedule-broker-relays-a-non-interactive-call",
        "agents/platform/scripts/credential_proxy.py",
        ("        if claims is None or claims.interactive is not True or claims.requester is None or not principal.pod:\n",
         "        if claims is None or not principal.pod:\n"),
        "test_A3_the_broker_relays_only_a_persons_own_turn",
        "relay a call whose credential isn't a person's own turn -- the gateway "
        "is left as the only check",
    ),
    Mutation(
        "A3-schedule-gateway-may-patch-schedules",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("\t\t\t\tVerbs:     []string{\"update\", \"delete\"},\n",
         "\t\t\t\tVerbs:     []string{\"update\", \"delete\", \"patch\"},\n"),
        "test_A3_the_gateway_may_create_update_and_delete_schedules_only_for_the_writer",
        "let the gateway patch AgentSchedules -- a write the schedule tool's "
        "code paths don't take, and that no test holds to the creator rules",
    ),
    Mutation(
        "A3-other-targetless-credential-admitted",
        "agents/platform/scripts/credential_proxy.py",
        ("        if claims.target is None:\n            # The verifier admits no other targetless shape;",
         "        if False:\n            # The verifier admits no other targetless shape;"),
        "test_A3_a_claims_only_credential_is_admitted_as_no_task",
        "trust the verifier to admit only the two targetless shapes, so a third "
        "it learns later is admitted as a task with no target",
    ),
    Mutation(
        "A3-report-write-any-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("        or stream != audit_id\n",
         ""),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "let any builtin schedule's grant write any audit's baseline, since every "
        "builtin audit runs on the fleet-audit profile -- one audit's model output "
        "then rewrites another's memory and hides its findings",
    ),
    Mutation(
        "A3-report-write-no-trigger",
        "agents/platform/scripts/credential_proxy.py",
        ("    if trigger is None:\n        return RULE_REPORT_NO_TRIGGER\n",
         "    if False:\n        return RULE_REPORT_NO_TRIGGER\n"),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "let a fleet-audit task with no trigger write the store, so a chat-started "
        "run keeps its report too -- a task anyone can start then rewrites the "
        "scheduled audits' baselines",
    ),
    Mutation(
        "A3-report-write-any-origin",
        "agents/platform/scripts/credential_proxy.py",
        ("    if getattr(trigger, \"origin\", None) != REPORT_TRIGGER_ORIGIN:\n",
         "    if False:\n"),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "leave the origin to the verifier and the stream check -- so a later "
        "origin that binds a stream, named like a builtin audit, then writes "
        "its baseline",
    ),
    Mutation(
        "A3-report-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ("    return isinstance(profile, str) and bool(profile) and profile in allowlist\n",
         "    return isinstance(profile, str) and bool(profile)\n"),
        # A write asks for the stream's own trigger whatever the profile
        # (#5622), so the allowlist decides reads: every stream, and the list.
        "test_A3_the_audit_report_store_reads_answer_to_the_shell_and_the_allowlist",
        "let every profile's task read the store, since a scheduled task reads "
        "its own stream anyway -- any profile's task then reads every audit's "
        "findings and the list of every stream",
    ),
    Mutation(
        "A3-report-write-any-key",
        "agents/platform/scripts/credential_proxy.py",
        ("    if key == writable:\n        return None\n",
         "    if True:\n        return None\n"),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "trust the request's repository key, since the listener validates its "
        "shape -- a task then writes a baseline under a repository this install "
        "does not manage, which the next run reads as its own",
    ),
    Mutation(
        "A3-report-shell-any-key",
        "agents/platform/scripts/credential_proxy.py",
        ("    if role == CALLER_ROLE_SHELL and key != REPORT_NO_FORGE_STORE_KEY and key in registered_keys:\n",
         "    if role == CALLER_ROLE_SHELL:\n"),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "let the shell write any repository key, since it writes the file store "
        "directly anyway -- through the broker it then plants a baseline under a "
        "repository this install never registered",
    ),
    Mutation(
        "A3-report-profile-any-registered-key",
        "agents/platform/scripts/credential_proxy.py",
        ("    if role == CALLER_ROLE_SHELL and key != REPORT_NO_FORGE_STORE_KEY and key in registered_keys:\n",
         "    if key != REPORT_NO_FORGE_STORE_KEY and key in registered_keys:\n"),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "let a profile task write any registered repository, as the shell may -- a "
        "scheduled audit's model output then rewrites the baseline of a repository "
        "its schedule never publishes to",
    ),
    Mutation(
        "A3-plan-valid-outside-a-project",
        "a2a/memory/plan.go",
        ("\tif !r.IsProject() {\n\t\terrs = append(errs, \"a plan belongs in a project repository\")", "\tif false {\n\t\terrs = append(errs, \"a plan belongs in a project repository\")"),
        "test_A3_a_plan_is_a_project_record_alone",
        "accept a plan from any repository -- a managed or context repository's "
        "plan then validates, though a plan is project memory alone",
    ),
    Mutation(
        "A3-plan-valid-outside-a-project-script",
        "agents/platform/skills/decision-memory/scripts/decision_memory.py",
        ("    if not project:\n        errs.append(\"a plan belongs in a project repository\")", "    if False:\n        errs.append(\"a plan belongs in a project repository\")"),
        "test_A3_a_plan_is_a_project_record_alone",
        "let decision_memory.py validate pass a plan outside a project "
        "repository, so a person is told a plan the curator refuses is fine",
    ),
    Mutation(
        "A3-plan-read-by-the-shared-loader",
        "a2a/memory/types.go",
        ('for _, leaf := range []string{"decision", "lesson", "decisions", "lessons"} {\n\t\t\taddSub(', 'for _, leaf := range []string{"decision", "lesson", "decisions", "lessons", "plan"} {\n\t\t\taddSub('),
        "test_A3_a_plan_is_a_project_record_alone",
        "read knowledge/plan in the shared loader -- every shared path then "
        "loads plans, the managed repository's included",
    ),
    Mutation(
        "A3-plan-indexed-unvalidated",
        "a2a/memory/curator.go",
        ("\t\tif r.Meta.Type != RecordTypePlan || len(ValidateRecord(r)) != 0 {", "\t\tif r.Meta.Type != RecordTypePlan {"),
        "test_A3_a_plan_is_a_project_record_alone",
        "index every plan the project repository holds, valid or not",
    ),
    Mutation(
        "A3-plan-indexed-from-a-decision-directory",
        "a2a/memory/curator.go",
        ("\t\t\tif r.Meta.Type == RecordTypePlan || len(ValidateRecord(r)) != 0 {", "\t\t\tif len(ValidateRecord(r)) != 0 {"),
        "test_A3_a_plan_is_a_project_record_alone",
        "index a valid project plan found in a decision or lesson directory, "
        "which decision_memory.py validate never reads as a plan",
    ),
    Mutation(
        "A3-plan-repeated-id-indexed",
        "a2a/memory/curator.go",
        ("\t\tif planIDs[r.Meta.ID] {\n\t\t\tc.log.Info(", "\t\tif false {\n\t\t\tc.log.Info("),
        "test_A3_a_plan_is_a_project_record_alone",
        "index two files with one plan id, so which one the bank keeps "
        "depends on the sync's order",
    ),
    Mutation(
        "A3-plan-id-uncapped",
        "a2a/memory/plan.go",
        ("var rePlanID = regexp.MustCompile(`^PLN-[0-9]{4}-[0-9]{3,6}$`)", "var rePlanID = regexp.MustCompile(`^PLN-[0-9]{4}-[0-9]{3,}$`)"),
        "test_A3_a_plan_is_a_project_record_alone",
        "accept a plan id of any length -- a long enough id then wedges the "
        "weekly digest that names it",
    ),
    Mutation(
        "A3-plan-id-uncapped-script",
        "agents/platform/skills/decision-memory/scripts/decision_memory.py",
        ('_PLAN_ID_RE = re.compile(r"PLN-[0-9]{4}-[0-9]{3,6}")', '_PLAN_ID_RE = re.compile(r"PLN-[0-9]{4}-[0-9]{3,}")'),
        "test_A3_a_plan_is_a_project_record_alone",
        "let decision_memory.py validate pass a plan id the curator refuses as too long",
    ),
    Mutation(
        "A3-plan-gate-kind-open",
        "a2a/memory/plan.go",
        ("\tdefault:\n\t\terrs = append(errs, fmt.Sprintf(\"%s.kind must be one of", "\tdefault:\n\t\t_ = append(errs, fmt.Sprintf(\"%s.kind must be one of"),
        "test_A3_a_plan_is_a_project_record_alone",
        "accept any gate kind -- a gate can then wait on evidence the weekly "
        "review can't read",
    ),
    Mutation(
        "A3-plan-gate-kind-open-script",
        "agents/platform/skills/decision-memory/scripts/decision_memory.py",
        ("    if reads is None:\n        errs.append(", "    if reads is None:\n        (errs + []).append("),
        "test_A3_a_plan_is_a_project_record_alone",
        "let decision_memory.py validate pass a gate kind outside the closed set",
    ),
    Mutation(
        "A3-project-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or profile.strip() != want:\n        return RULE_PROJECT_NOT_PLANNER\n",
         "    if not isinstance(profile, str):\n        return RULE_PROJECT_NOT_PLANNER\n"),
        "test_A3_project_repositories_answer_only_the_named_planner",
        "let any profile task with a credential read a project repository, since "
        "only the planner is told it exists -- every profile then reads the "
        "project's records",
    ),
    Mutation(
        "A3-project-empty-planner-opens",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not want:\n        return RULE_PROJECT_NO_PLANNER\n",
         "    if False:\n        return RULE_PROJECT_NO_PLANNER\n"),
        "test_A3_project_repositories_answer_only_the_named_planner",
        "skip the planner check while no planner is configured, since nothing "
        "is registered yet -- an install that registers the repository first is "
        "then open to the curator and whoever it indexes for",
    ),
    Mutation(
        "A3-project-gate-not-asked",
        "agents/platform/scripts/credential_proxy.py",
        ("                    project = self._project_repository_answer(verb, role, repository, forge, role_selected)\n",
         "                    project = None\n"),
        "test_A3_the_vcs_dispatch_asks_the_project_gate_before_any_snapshot",
        "drop the project question from the dispatch, since the rule has its own "
        "tests -- the dispatch then asks no project question, and a role-selected "
        "snapshot of a project repository goes on to the verb, which holds the "
        "role that it reads to its set",
    ),
    Mutation(
        "A3-project-unreadable-list-passes",
        "agents/platform/scripts/credential_proxy.py",
        ("            if not role_selected:\n                return None\n",
         "            if True:\n                return None\n"),
        "test_A3_the_vcs_dispatch_asks_the_project_gate_before_any_snapshot",
        "leave an unreadable project list to the later gates on every verb, as "
        "the managed list's gate answers it -- a role-selected snapshot then runs "
        "on a project list that cannot be read, and the verb reads such lists as "
        "unregistered",
    ),
    Mutation(
        "A3-project-counts-as-managed",
        "agents/platform/scripts/credential_proxy.py",
        ("return not repository_is_project(repository, forge) and _repository_key(",
         "return _repository_key("),
        "test_A3_a_project_repository_is_never_a_managed_one",
        "answer the managed list alone, as before, since the operator never lists "
        "one repository twice -- a project repository also listed as managed is "
        "then writable by every profile and readable by clone",
    ),
    Mutation(
        "A3-project-tag-on-shared-query",
        "a2a/memory/curator.go",
        ('if strings.HasPrefix(lower, "user:") || strings.HasPrefix(lower, ProjectTagPrefix) || lower == roleTagPrefix+RoleProject {',
         'if strings.HasPrefix(lower, "user:") {'),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "drop the project tag refusal on the shared query subject, since the "
        "memory plugin sends default tags -- any agent-principal publisher then "
        "asks for project records by tag",
    ),
    Mutation(
        "A3-project-in-digest",
        "a2a/memory/types.go",
        ("\t\t// named planner's alone.\n\t\tif r.IsProject() {\n\t\t\tcontinue\n\t\t}\n",
         "\t\t// named planner's alone.\n"),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "keep project records in the blueprint digest so the planner sees them "
        "there too -- every subscribed profile, and pending, then lists them",
    ),
    Mutation(
        "A3-project-snapshot-unpacked",
        "a2a/memory/curator.go",
        ("\tif isProject && !expectProject {\n",
         "\tif false {\n"),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "unpack whatever the broker returns, since the broker admitted the "
        "curator -- a caller that names a project repository managed then has "
        "its records indexed into the shared bank",
    ),
    Mutation(
        "A3-configured-project-indexed",
        "a2a/memory/curator.go",
        ("\tif projectEntry != \"\" {\n",
         "\tif false {\n"),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "leave a configured project repository to the role match and the "
        "broker's label -- the curator then asks the broker for a snapshot of "
        "a repository it must never index as shared, on a caller's assertion alone",
    ),
    Mutation(
        "A3-unreadable-project-list-indexes",
        "a2a/memory/curator.go",
        ("\tif projectErr != nil {\n", "\tif false {\n"),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "treat a project list that can't be read as an empty one -- a project "
        "repository is then indexed into shared memory on a read error",
    ),
    Mutation(
        "A3-project-snapshot-label-unchecked",
        "a2a/memory/curator.go",
        ("\tif expectProject && !isProject {\n", "\tif false {\n"),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "trust the curator's own list when the broker disagrees -- a snapshot "
        "the broker served as managed is then indexed as project memory",
    ),
    Mutation(
        "A3-project-unlabelled-refusal-indexed",
        "a2a/memory/curator.go",
        ("\tif expectProject && !isProject {\n",
         '\tif expectProject && !isProject && (resp.StatusCode == http.StatusOK || strings.TrimSpace(parsed.Role) != "") {\n'),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "let an unlabelled refusal through, since only an archive was ever "
        "labelled -- a too-large or path-not-found answer for a repository "
        "the broker doesn't list as project is then indexed as an empty one",
    ),
    Mutation(
        "A3-project-index-takes-caller-records",
        "a2a/memory/curator.go",
        ("\tif len(req.Records) > 0 || req.FromLocal || req.BatchTotal != 0 || req.BatchIndex != 0 || "
         "strings.TrimSpace(req.BatchID) != \"\" {\n",
         "\tif false {\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "ignore records a caller sends for a project repository rather than "
        "refuse them -- a later change that reads them would let a caller write "
        "the planner's memory",
    ),
    Mutation(
        "A3-project-index-caller-role",
        "a2a/memory/curator.go",
        ("\tif strings.TrimSpace(req.Role) != \"\" {\n\t\treturn refuse(", "\tif false {\n\t\treturn refuse("),
        "test_A3_project_memory_lives_in_its_own_bank",
        "let a caller name a role for a project repository, since the list "
        "decides anyway -- the asserted role then reads as accepted",
    ),
    Mutation(
        "A3-project-index-skips-source-check",
        "a2a/memory/curator.go",
        ("\t\tif why := SourcesRefusal(r.Meta.Sources); why != \"\" {\n",
         "\t\tif why := \"\"; why != \"\" {\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "leave the source check to the gateway's answer-time pass -- an "
        "unsourced record then sits in the project bank",
    ),
    Mutation(
        "A3-project-index-skips-validation",
        "a2a/memory/curator.go",
        ("\t\t\tif r.Meta.Type == RecordTypePlan || len(ValidateRecord(r)) != 0 {\n\t\t\t\tlogf(loggableRecordID(r), \"the record is not valid\")",
         "\t\t\tif r.Meta.Type == RecordTypePlan || false {\n\t\t\t\tlogf(loggableRecordID(r), \"the record is not valid\")"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "trust the snapshot's records as the shared loader does -- an invalid "
        "role: project record, kept there for the shared delete, then sits "
        "active in the project bank",
    ),
    Mutation(
        "A3-project-index-syncs-unvalidated",
        "a2a/memory/curator.go",
        ("\tfor _, r := range NormalizeRepoRecords(cleanRepo, RoleProject, valid) {\n",
         "\tfor _, r := range NormalizeRepoRecords(cleanRepo, RoleProject, loaded) {\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "normalize what was loaded rather than what passed validation, so "
        "the check drops nothing",
    ),
    Mutation(
        "A3-project-refusal-logs-free-text-id",
        "a2a/memory/curator.go",
        ("\tif isRecordOrPlanID(r.Meta.ID) {\n\t\treturn r.Meta.ID\n\t}\n\treturn \"\"\n",
         "\treturn r.Meta.ID\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "log the refused file's id as written, since it is only an id -- a "
        "file's free text then reaches the curator's log",
    ),
    Mutation(
        "A3-project-snapshot-in-verified-tree",
        "a2a/memory/curator.go",
        ("\tvDir := filepath.Join(tmp, \"repo\")\n", "\tvDir := c.verifiedRepoDirFor(repoID)\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "unpack the project snapshot where the other snapshots go -- shared "
        "readers of the verified tree then load project records",
    ),
    Mutation(
        "A3-project-staged-in-repodir",
        "a2a/memory/curator.go",
        ("\treturn filepath.Join(filepath.Dir(clean), filepath.Base(clean)+projectStagingSuffix)\n",
         "\treturn filepath.Join(clean, projectStagingSuffix)\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "stage the project snapshot inside RepoDir, a tidy place for it -- "
        "the guard and file walkers over RepoDir then read project records",
    ),
    Mutation(
        "A3-project-empty-answer-syncs",
        "a2a/memory/curator.go",
        ("\t\tif len(tarBytes) == 0 {\n\t\t\treturn \"\", errNotProjectSnapshot", "\t\tif false {\n\t\t\treturn \"\", errNotProjectSnapshot"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "treat a too-large or path-not-found answer as an empty repository -- "
        "an unlabelled answer then empties the planner's bank",
    ),
    Mutation(
        "A3-project-retain-any-record",
        "a2a/memory/hindsight.go",
        ("\tif !rec.IsProject() {\n\t\treturn fmt.Errorf(\"retain project record:", "\tif false {\n\t\treturn fmt.Errorf(\"retain project record:"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "let the project bank's writer take any record -- a shared record "
        "then lands in the planner's bank",
    ),
    Mutation(
        "A3-project-query-loose-decode",
        "a2a/memory/project_query.go",
        ("\tdec.DisallowUnknownFields()\n", "\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "decode the project query leniently -- a request naming tags, a bank or "
        "a repository is then answered as if it hadn't",
    ),
    Mutation(
        "A3-project-query-shared-bank",
        "a2a/memory/project_query.go",
        ("hs.RecallScoped(ctx, ProjectBankID, RecallQuery{", "hs.RecallScoped(ctx, DefaultBankID, RecallQuery{"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "answer the project query from the shared bank -- the planner's "
        "recall then crosses into shared memory",
    ),
    Mutation(
        "A3-project-query-shared-bank-outside-decisions",
        "a2a/memory/project_query.go",
        ("docs, err := hs.ListDocumentsTagged(ctx, ProjectBankID, []string{repoTag})",
         "docs, err := hs.ListDocumentsTagged(ctx, DefaultBankID, []string{repoTag})"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "read a project record's sources from the shared bank's documents, "
        "now that the file reads that bank for decision records -- a project "
        "record then answers with the sources of a shared document that has "
        "its tag and id, or with none",
    ),
    Mutation(
        "A3-project-query-decisions-tags-from-request",
        "a2a/memory/project_query.go",
        ("Query: query, Tags: []string{SharedTag}, TagsMatch: tagsMatchAllStrict,",
         "Query: query, Tags: []string{SharedTag, task}, TagsMatch: tagsMatchAllStrict,"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "narrow the decision records to the asking task's tag -- a value of "
        "the request then sits in the tag list the shared bank is read with",
    ),
    Mutation(
        "A3-project-query-decisions-tag-added-later",
        "a2a/memory/project_query.go",
        ("\thits, err := c.cfg.Hindsight.RecallScoped(ctx, DefaultBankID, RecallQuery{\n"
         "\t\tQuery: query, Tags: []string{SharedTag}, TagsMatch: tagsMatchAllStrict,\n\t})\n",
         "\trq := RecallQuery{\n"
         "\t\tQuery: query, Tags: []string{SharedTag}, TagsMatch: tagsMatchAllStrict,\n\t}\n"
         "\trq.Tags = append(rq.Tags, task)\n"
         "\thits, err := c.cfg.Hindsight.RecallScoped(ctx, DefaultBankID, rq)\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "add the asking task's tag to the list after the recall query is "
        "built -- a value of the request then sits in the tag list, and the "
        "line that sets the list reads as before",
    ),
    Mutation(
        "A3-project-query-any-status",
        "a2a/memory/project_query.go",
        ("Tags: []string{repoTag, \"status:\" + string(StatusActive)}", "Tags: []string{repoTag}"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "recall every record of the repository -- proposed and rejected "
        "records then reach the planner as facts",
    ),
    Mutation(
        "A3-shared-recall-keeps-project-fields",
        "a2a/memory/hindsight.go",
        ("\t\tresp.Results[i].Repo, resp.Results[i].Source = \"\", nil\n", "\n"),
        "test_A3_project_memory_lives_in_its_own_bank",
        "trust Hindsight's answer not to carry source or repo keys -- a shared "
        "hit then passes as a project one",
    ),
    Mutation(
        "A3-user-memory-recall-on-write-permit",
        "a2a/gateway/gateway.go",
        ("\tif ownHumanTurn && !ts.ChangeRequested {\n", "\tif ownHumanTurn {\n"),
        "test_A3_session_user_memory_gates_recall_and_tools",
        "recall conversational memory on write-permit / confirmed-change turns "
        "-- untrusted memory notes then ride alongside a write-authorized turn",
    ),
    Mutation(
        "A3-user-memory-tools-allows-write-permit",
        "a2a/gateway/usermemory_tools.go",
        ("\t\tref.ChangeRequested {\n\t\treturn nil\n\t}\n", "\t\tfalse {\n\t\treturn nil\n\t}\n"),
        "test_A3_session_user_memory_gates_recall_and_tools",
        "skip the write-permit check in memory provider Tools -- "
        "confirmed-change turns could then project and run memory tools",
    ),
    Mutation(
        "A3-user-memory-tools-projects-writes-on-shared",
        "a2a/gateway/usermemory_tools.go",
        ("\tif scope.State == usermemory.StateSharedSpace && scope.Shared() {\n\t\treturn []sessionTool{p.listTool(scope, ref.ID, ref.CorrelationID)}\n\t}\n",
         "\tif scope.State == usermemory.StateSharedSpace && scope.Shared() {\n\t\treturn []sessionTool{p.listTool(scope, ref.ID, ref.CorrelationID), p.rememberTool(scope, ref.ID, ref.CorrelationID)}\n\t}\n"),
        "test_A3_session_user_memory_gates_recall_and_tools",
        "project remember on shared-space turns -- shared conversations must "
        "expose only read-only list_memories",
    ),
    Mutation(
        "A3-user-memory-tools-list-allows-personal-on-shared",
        "a2a/gateway/usermemory_tools.go",
        ('\t\t\tcase usermemory.NoteScopePersonal:\n\t\t\t\tif !scope.Personal() {\n\t\t\t\t\treturn "", errors.New(personalUnavailableText(scope))\n\t\t\t\t}\n',
         '\t\t\tcase usermemory.NoteScopePersonal:\n\t\t\t\tif false {\n\t\t\t\t\treturn "", errors.New(personalUnavailableText(scope))\n\t\t\t\t}\n'),
        "test_A3_session_user_memory_gates_recall_and_tools",
        "skip personal-scope verification in list_memories -- a shared-space "
        "turn could then request personal notes",
    ),
    Mutation(
        "A3-app-exports-second-service",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('a2aMemoryProjectExportLines() + `      { stream: "chat.board.reply.gateway.>", accounts: [ TRUSTED ] }',
         'a2aMemoryProjectExportLines() + `      { service: "a2a.memory.query", accounts: [ TRUSTED ] }\n'
         '      { stream: "chat.board.reply.gateway.>", accounts: [ TRUSTED ] }'),
        "test_A3_app_exports_one_service_the_project_query",
        "export a second service from APP -- its requesters' replies land under "
        "_R_. too, where the curator's grant reaches them",
    ),
    Mutation(
        "A3-app-exports-a-service-through-an-agent-helper",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('fmt.Fprintf(&b, "      { stream: %q, accounts: [ TRUSTED ] }\\n", subject)\n\t}\n\treturn b.String()\n}\n\nfunc triageWatchersTrustedImportLines(',
         'fmt.Fprintf(&b, "      { service: %q, accounts: [ TRUSTED ] }\\n", subject)\n\t}\n\treturn b.String()\n}\n\nfunc triageWatchersTrustedImportLines('),
        "test_A3_app_exports_one_service_the_project_query",
        "export the watchers' submit subjects from APP as services, from a helper "
        "that takes the agent -- the row must read those helpers too",
    ),
    Mutation(
        "A3-curator-publishes-a-chat-subject",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("publish = append(publish, a2aMemoryReplySubjects, a2aServiceReplySubjects)",
         "publish = append(publish, a2aMemoryReplySubjects, a2aServiceReplySubjects, a2aNotifySubjectSlack)"),
        "test_A3_a_steered_project_reply_is_refused_by_the_server",
        "let the curator publish a chat subject -- a request naming it as the "
        "reply steers the curator's answer into a chat",
    ),
    Mutation(
        "A3-project-reply-any-subject",
        "a2a/memory/project_query.go",
        (" || !strings.HasPrefix(msg.Reply, serviceImportReplyPrefix) {", " {"),
        "test_A3_a_steered_project_reply_is_refused_by_the_server",
        "answer the project query onto any reply -- only the server then keeps "
        "it out of the curator's memory reply namespace",
    ),
    Mutation(
        "A3-shared-reply-any-subject",
        "a2a/memory/curator.go",
        ("if msg == nil || !strings.HasPrefix(msg.Reply, SubjectMemoryReplyPrefix) || len(msg.Reply) == len(SubjectMemoryReplyPrefix) {",
         "if msg == nil {"),
        "test_A3_a_steered_project_reply_is_refused_by_the_server",
        "answer a shared query onto any reply -- the curator's answer then goes "
        "wherever the asker names, up to what the server allows",
    ),
    Mutation(
        "A3-app-principal-hears-service-replies",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t\ta2aNotifyReplySubjects,\n\t\t\t"_INBOX." + a2aAgentBusUser + ".>",\n',
         '\t\t\ta2aNotifyReplySubjects,\n\t\t\ta2aServiceReplySubjects,\n\t\t\t"_INBOX." + a2aAgentBusUser + ".>",\n'),
        "test_A3_a_forged_service_reply_reaches_no_one",
        "let the agent subscribe the service replies -- it then hears every "
        "project answer the curator sends, the gateway's included",
    ),
    Mutation(
        "A3-gateway-asks-with-no-planner",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("if gatewayAsksProjectMemory(agent) {", "if a2aCuratorEnabled() {"),
        "test_A3_only_the_gateway_asks_the_project_query_for_the_named_planner",
        "render the gateway's project query grant whenever the curator runs -- "
        "harmless-looking, and the gate on a named planner is gone from the bus",
    ),
    Mutation(
        "A3-project-recall-folds-case",
        "a2a/gateway/project_recall.go",
        ("\tcase profile != planner:\n", "\tcase !strings.EqualFold(profile, planner):\n"),
        "test_A3_only_the_gateway_asks_the_project_query_for_the_named_planner",
        "compare the planner's name case-insensitively -- a second profile "
        "differing only in case reads the planner's records",
    ),
    Mutation(
        "A3-shared-recall-folds-case",
        "a2a/gateway/shared_recall.go",
        ("\tcase profile != named:\n", "\tcase !strings.EqualFold(profile, named):\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "compare the shared-recall profile's name case-insensitively -- a "
        "second profile differing only in case gets the decision records",
    ),
    Mutation(
        "A3-shared-recall-with-a-change-request",
        "a2a/gateway/shared_recall.go",
        ("\tcase changeRequested:\n\t\treturn sharedRecallChangeRequested\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "recall for a task whose change a person requested too -- a task that "
        "may carry a write permit then starts with recalled text",
    ),
    Mutation(
        "A3-shared-recall-on-a-write-schedule",
        "a2a/gateway/shared_recall.go",
        ("\tcase writeSchedule:\n\t\treturn sharedRecallWriteSchedule\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "recall for every schedule's run alike -- a run that may write "
        "unattended then starts with recalled text",
    ),
    Mutation(
        "A3-shared-recall-without-a-grant",
        "a2a/gateway/shared_recall.go",
        ("\tcase !credential:\n\t\treturn projectRecallNoCredential\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "recall for a task of the named profile whether or not the gateway "
        "minted its grant -- a task it holds no grant for gets the records",
    ),
    Mutation(
        "A3-shared-recall-below-a-schedule",
        "a2a/gateway/shared_recall.go",
        ("\tcase scheduledChild:\n\t\treturn projectRecallBelowSchedule\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "recall for a child delegated below a schedule's run too -- a "
        "scheduled parent then gets the records through a child",
    ),
    Mutation(
        "A3-shared-recall-reads-the-planner-name",
        "a2a/gateway/shared_recall.go",
        ("sharedRecallRefusal(g.cfg.SharedRecallProfile, profile,", "sharedRecallRefusal(g.cfg.ProjectPlannerProfile, profile,"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "name the shared recall's profile by the planner's setting, one name "
        "for both recalls -- the planner then gets the decision records on "
        "an install that named no profile for them",
    ),
    Mutation(
        "A3-shared-recall-asks-for-project-records",
        "a2a/gateway/shared_recall.go",
        ("MaxRecords: projectRecallMaxRecords, Records: memory.ProjectQueryRecordsDecisions, Task:",
         "MaxRecords: projectRecallMaxRecords, Task:"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "leave the kind of record off the shared request -- the curator then "
        "answers project records, and the part attaches them with no source "
        "check",
    ),
    Mutation(
        "A3-shared-recall-asks-again-with-no-kind",
        "a2a/gateway/shared_recall.go",
        ("\tswitch {\n\tcase err != nil:\n\t\treason := projectRecallErrorName(err)\n",
         "\tif err != nil {\n\t\tresp, err = g.projectRecallQuery(rctx, memory.ProjectQueryRequest{Query: query, MaxRecords: projectRecallMaxRecords, Task: projectQueryTask(taskID)})\n\t}\n"
         "\tswitch {\n\tcase err != nil:\n\t\treason := projectRecallErrorName(err)\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "ask one more time when the request fails, in the plain form -- the "
        "retry names no kind, so its answer is project records",
    ),
    Mutation(
        "A3-shared-recall-asks-the-bus-itself",
        "a2a/gateway/shared_recall.go",
        ("resp, err := g.projectRecallQuery(rctx, memory.ProjectQueryRequest{",
         "resp, err := memory.RequestProjectQuery(rctx, g.client.Conn(), memory.ProjectQueryRequest{"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "publish the shared request from its own file, past the gateway's one "
        "round trip -- the project query then has a second asker",
    ),
    Mutation(
        "A3-project-recall-asks-for-decisions",
        "a2a/gateway/project_recall.go",
        ("Query: query, MaxRecords: projectRecallMaxRecords, Task: projectQueryTask(taskID),",
         "Query: query, MaxRecords: projectRecallMaxRecords, Records: memory.ProjectQueryRecordsDecisions, Task: projectQueryTask(taskID),"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "name the decision records on the planner's request -- the project "
        "recall then asks for the shared decision records, for a profile the "
        "shared recall never named",
    ),
    Mutation(
        "A3-shared-recall-turn-ignores-the-change-request",
        "a2a/gateway/gateway.go",
        ("ts.scheduledChild(), ts.ChangeRequested, false)...)", "ts.scheduledChild(), false, false)...)"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "pass no requested change from a turn's task -- the rule's case then "
        "never fires, and a confirmed change starts with recalled text",
    ),
    Mutation(
        "A3-shared-recall-turn-asks-again-for-a-change",
        "a2a/gateway/gateway.go",
        ("ts.scheduledChild(), ts.ChangeRequested, false)...)\n",
         "ts.scheduledChild(), ts.ChangeRequested, false)...)\n"
         "\t\tif ts.ChangeRequested {\n"
         "\t\t\textra = append(extra, g.sharedRecallParts(ctx, taskID, correlationID, ts.Route.Profile, ts.Text, capRef != nil, ts.scheduledChild(), false, false)...)\n"
         "\t\t}\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "build the part a second time for a task whose change was requested, "
        "as a plain task -- the held call line stays, and the refusal is "
        "undone beside it",
    ),
    Mutation(
        "A3-shared-recall-run-ignores-the-write-schedule",
        "a2a/gateway/trigger_ingress.go",
        ("run.Capability != nil, false, false, writeSchedule)...)", "run.Capability != nil, false, false, false)...)"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "pass no write schedule from a run -- the rule's case then never "
        "fires, and a run that may write unattended starts with recalled text",
    ),
    Mutation(
        "A3-shared-recall-run-reads-no-write-schedule",
        "a2a/gateway/trigger_ingress.go",
        ("\twriteSchedule := g.unattendedWriteSchedule(s)\n", "\twriteSchedule := false\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "count no run as a run of an unattended-write schedule until the "
        "install lists them -- the list is then read by nothing",
    ),
    Mutation(
        "A3-shared-recall-unread-list-passes",
        "a2a/gateway/shared_recall.go",
        ("return g.cfg.UnattendedWriteSchedulesUnreadable || slices.Contains(", "return slices.Contains("),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "refuse only the schedules the list names -- a list that could not be "
        "read names none, so every run that may write unattended recalls",
    ),
    Mutation(
        "A3-shared-recall-write-schedule-by-trigger-name",
        "a2a/gateway/shared_recall.go",
        ("slices.Contains(g.cfg.UnattendedWriteSchedules, s.Schedule.Name)",
         "slices.Contains(g.cfg.UnattendedWriteSchedules, s.Trigger.Name)"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "look the run up in the list by its trigger's name -- the list holds "
        "schedule names, so no run matches and none is refused",
    ),
    Mutation(
        "A3-shared-recall-record-id-unsanitized",
        "a2a/gateway/shared_recall.go",
        ('fmt.Fprintf(&sb, "record: %s\\n", projectRecallField(r.DocumentID))',
         'fmt.Fprintf(&sb, "record: %s\\n", r.DocumentID)'),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "write a decision record's id raw -- its newlines and tags then open "
        "a line, or close the block, outside the record's indented text",
    ),
    Mutation(
        "A3-shared-recall-record-text-unsanitized",
        "a2a/gateway/shared_recall.go",
        ("sb.WriteString(projectRecallBody(r.Text))", "sb.WriteString(r.Text)"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "write a decision record's text as the curator answered it -- a "
        "closing tag or a forged record line in it then ends the block early",
    ),
    Mutation(
        "A3-shared-recall-record-carries-raw-tags",
        "a2a/gateway/shared_recall.go",
        ("\t\tsb.WriteString(projectRecallBody(r.Text))\n",
         "\t\tfmt.Fprintf(&sb, \"tags: %s\\n\", strings.Join(r.Tags, \" \"))\n"
         "\t\tsb.WriteString(projectRecallBody(r.Text))\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "print a record's tags beside its id -- a field of a record that the "
        "row does not name reaches the task, and past the sanitizers",
    ),
    Mutation(
        "A3-shared-recall-untrusted-mark-dropped",
        "a2a/gateway/shared_recall.go",
        ("\t\tif r.Untrusted {\n"
         "\t\t\tif source := projectRecallField(r.UntrustedSource); source != \"\" {\n"
         "\t\t\t\tfmt.Fprintf(&sb, \"untrusted: true (%s)\\n\", source)\n"
         "\t\t\t} else {\n"
         "\t\t\t\tsb.WriteString(\"untrusted: true\\n\")\n"
         "\t\t\t}\n"
         "\t\t}\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "leave the mark to the notice the curator wrote into the record's "
        "text -- the sanitizer turns that notice into plain text, so nothing "
        "in the part says which record nobody reviewed",
    ),
    Mutation(
        "A3-shared-recall-untrusted-source-unsanitized",
        "a2a/gateway/shared_recall.go",
        ('if source := projectRecallField(r.UntrustedSource); source != "" {',
         'if source := r.UntrustedSource; source != "" {'),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "write the source name of the mark raw, since the curator picks it "
        "from three words -- the field comes off the wire, and a newline or a "
        "tag in it then opens a line, or closes the block, outside the "
        "record's indented text",
    ),
    Mutation(
        "A3-shared-recall-sources-line-dropped",
        "a2a/gateway/shared_recall.go",
        ("\t\tfmt.Fprintf(&sb, sharedRecallSourcesLineFmt, sharedRecallSources(r.Source))\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "leave the sources line out, for a shorter block -- the reply's "
        "source field is then read by nothing, and a record reaches the task "
        "with no word on what its claim rests on",
    ),
    Mutation(
        "A3-shared-recall-sources-not-known-record-dropped",
        "a2a/gateway/shared_recall.go",
        ("\t\tfmt.Fprintf(&sb, \"record: %s\\n\", projectRecallField(r.DocumentID))\n",
         "\t\tif r.Source == nil {\n\t\t\tcontinue\n\t\t}\n"
         "\t\tfmt.Fprintf(&sb, \"record: %s\\n\", projectRecallField(r.DocumentID))\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "skip a record whose reply has no source field while the block is "
        "written, since the reader leaves it out anyway -- the field then "
        "decides which records a task gets, outside the one keep rule",
    ),
    Mutation(
        "A3-shared-recall-source-typed-unsanitized",
        "a2a/gateway/shared_recall.go",
        ("projectRecallField(src.Type), projectRecallField(src.Ref))", "src.Type, src.Ref)"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "write a checked source's type and ref raw, since the check passed "
        "them -- the check trims a field before it reads it, so a line break "
        "around a ref then ends the sources line early",
    ),
    Mutation(
        "A3-shared-recall-source-free-form-unsanitized",
        "a2a/gateway/shared_recall.go",
        ("\t\t\tentry = projectRecallField(string(raw))\n", "\t\t\tentry = string(raw)\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "write a free-form source's JSON raw, since JSON escapes a line "
        "break -- a chat-template token or a forged notice in it then "
        "reaches the task as written",
    ),
    Mutation(
        "A3-shared-recall-sources-not-known-as-none",
        "a2a/gateway/shared_recall.go",
        ("\tif sources == nil {\n\t\treturn sharedRecallSourcesNotKnown\n\t}\n\tif len(*sources) == 0 {\n",
         "\tif sources == nil || len(*sources) == 0 {\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "read a reply with no source field as an empty list, one case for "
        "both -- a record the curator's index does not hold then says none, "
        "and is cited as a record that names no source",
    ),
    Mutation(
        "A3-shared-recall-sources-not-known-word-is-none",
        "a2a/gateway/shared_recall.go",
        ('sharedRecallSourcesNotKnown  = "not known"', 'sharedRecallSourcesNotKnown  = "none"'),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "spell the two fixed words alike, one word for no sources to show -- "
        "the code still tells the cases apart, and the line no longer does",
    ),
    Mutation(
        "A3-shared-recall-sources-none-case-dropped",
        "a2a/gateway/shared_recall.go",
        ("\tif len(*sources) == 0 {\n\t\treturn sharedRecallSourcesNone\n\t}\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "let an empty list fall through to the join -- the line of a record "
        "that names no source is then empty, a form the notice does not name",
    ),
    Mutation(
        "A3-shared-recall-sources-each-entry-as-type-and-ref",
        "a2a/gateway/shared_recall.go",
        ('\t\tif memory.SourceRefusal(src) != "" {\n', "\t\tif false {\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "write every entry as its type and its ref, one form for all -- a "
        "free-form entry then prints as no text, and an entry whose type "
        "spells none reads as the line of a record that names no source",
    ),
    Mutation(
        "A3-shared-recall-sources-unwritable-entry-as-none",
        "a2a/gateway/shared_recall.go",
        ("\t\t\tif err != nil {\n\t\t\t\treturn sharedRecallSourcesNotKnown\n\t\t\t}\n",
         "\t\t\tif err != nil {\n\t\t\t\treturn sharedRecallSourcesNone\n\t\t\t}\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "answer none when an entry can't be written -- a record with a "
        "source nobody could show is then cited as one that names no source",
    ),
    Mutation(
        "A3-shared-recall-curator-sources-for-a-record-not-held",
        "a2a/memory/project_query.go",
        ("\t\t\t\tif rec, ok := lookupRecordForRecallResult(hit, c.cfg.RepoID, byID, byDocID); ok {\n",
         "\t\t\t\tif rec, _ := lookupRecordForRecallResult(hit, c.cfg.RepoID, byID, byDocID); true {\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "set the source field for every hit, so each result has one shape -- "
        "a hit the curator's index does not hold then carries an empty list, "
        "and the block says none for a record nobody looked up",
    ),
    Mutation(
        "A3-shared-recall-keep-reads-a-record",
        "a2a/gateway/shared_recall.go",
        ("\t\tkept = append(kept, r)\n",
         "\t\tif r.Untrusted {\n\t\t\tcontinue\n\t\t}\n\t\tkept = append(kept, r)\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "drop the records the curator framed as untrusted in the keep rule -- "
        "which records a task gets then changes with no word of the row that "
        "holds the rule",
    ),
    Mutation(
        "A3-shared-recall-keep-has-no-cap",
        "a2a/gateway/shared_recall.go",
        ("\t\tif len(kept) >= projectRecallMaxRecords {\n\t\t\tover++\n\t\t\tcontinue\n\t\t}\n", ""),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "keep every record the curator answers -- a reply longer than the "
        "request's ceiling then lands whole in the task",
    ),
    Mutation(
        "A3-shared-recall-part-skips-the-keep",
        "a2a/gateway/shared_recall.go",
        ("kept, over := sharedRecallKeep(resp.Results)", "kept, over := resp.Results, 0"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "attach what the curator answered as it is -- the one record rule is "
        "then read by nothing",
    ),
    Mutation(
        "A3-shared-recall-profile-read-untrimmed",
        "a2a/gateway/config.go",
        ("cfg.SharedRecallProfile = strings.TrimSpace(os.Getenv(envSharedRecallProfile))",
         "cfg.SharedRecallProfile = os.Getenv(envSharedRecallProfile)"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "keep the profile's name as written, since the rule strips it again -- "
        "the next reader of the setting compares a name with a space around it",
    ),
    Mutation(
        "A3-shared-recall-profile-read-from-the-planner-variable",
        "a2a/gateway/config.go",
        ('const envSharedRecallProfile = "A2A_SHARED_RECALL_PROFILE"',
         'const envSharedRecallProfile = "A2A_PROJECT_PLANNER_PROFILE"'),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "read the shared recall's profile from the planner's variable, one "
        "setting for both -- naming a planner then also gives it the decision "
        "records",
    ),
    Mutation(
        "A3-shared-recall-unread-list-reads-as-empty",
        "a2a/gateway/config.go",
        ("&entries); err != nil || entries == nil {\n\t\treturn nil, true\n",
         "&entries); err != nil || entries == nil {\n\t\treturn nil, false\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "read a list that does not parse as an empty list, so a typo doesn't "
        "stop every schedule's recall -- a broken list then refuses no run, a "
        "schedule that may write unattended among them",
    ),
    Mutation(
        "A3-shared-recall-invalid-name-reads-as-a-name",
        "a2a/gateway/config.go",
        ("\t\tif entry == nil || len(validation.IsDNS1123Subdomain(*entry)) > 0 {\n",
         "\t\tif entry == nil {\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "keep each entry as written, since the compare is exact anyway -- a "
        "padded or mistyped name then matches no schedule, and the run it was "
        "meant to refuse starts with recalled text",
    ),
    Mutation(
        "A3-shared-recall-write-schedule-list-not-read",
        "a2a/gateway/config.go",
        ("parseUnattendedWriteSchedules(os.Getenv(envUnattendedWriteSchedules))",
         'parseUnattendedWriteSchedules("")'),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "leave the list unread until something renders it -- the list an "
        "install sets then refuses no run",
    ),
    Mutation(
        "A3-shared-recall-refusal-with-no-name",
        "a2a/gateway/shared_recall.go",
        ('sharedRecallChangeRequested = "change-requested"', 'sharedRecallChangeRequested = ""'),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "leave the change-request refusal unnamed, since only a log line reads "
        "it -- the rule's empty answer means no refusal, so the task gets the "
        "records",
    ),
    Mutation(
        "A3-shared-recall-write-permit-minted-elsewhere",
        "a2a/dispatch/dispatcher.go",
        ("\t\t// So does the child script: admission puts a script child on a Job.\n",
         "\t\tif h.claims.scheduledRun != nil && h.onJob {\n"
         "\t\t\tproxy.Permits = []taskcred.Permit{taskcred.PermitVCSUnattendedWrite}\n"
         "\t\t}\n"
         "\t\t// So does the child script: admission puts a script child on a Job.\n"),
        "test_A3_only_the_named_profile_gets_the_shared_decision_records",
        "mint the unattended write permit in the dispatcher, for a scheduled "
        "run on a Job's pod -- the gateway still knows the schedules that may "
        "write unattended only from its variable, so a run that carries the "
        "permit can start with recalled text",
    ),
    Mutation(
        "A3-project-record-no-source-passes",
        "a2a/gateway/project_recall.go",
        ("if sources == nil || len(*sources) == 0 {\n\t\treturn memory.SourceRefusalNone",
         "if sources == nil || len(*sources) == 0 {\n\t\treturn \"\""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "let a record with no source through -- nothing then says the asker could see it",
    ),
    Mutation(
        "A3-project-source-any-repository",
        "a2a/gateway/project_recall.go",
        ('\t\treturn projectSourceRepoNotListed\n', '\t\treturn ""\n'),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "accept a pr or issue on any repository once both lists are read -- a "
        "record built from an unlisted repository's history reaches the planner",
    ),
    Mutation(
        "A3-project-source-managed-list-ignored",
        "a2a/gateway/project_recall.go",
        ("\t\ta.managed = keys\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "check a cited repository against the project list alone, since the "
        "records come from there -- a record citing a managed repository's "
        "pull request is then dropped",
    ),
    Mutation(
        "A3-project-source-ambiguous-ref-passes",
        "a2a/gateway/project_recall.go",
        ("\t\tdefault:\n\t\t\treturn projectSourceRepoAmbiguous\n", '\t\tdefault:\n\t\t\treturn ""\n'),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "count a ref that two listed repositories share, a GitHub and a GitLab "
        "acme/app say, since either could be the one cited -- the record may "
        "come from the one the planner can't read",
    ),
    Mutation(
        "A3-project-source-one-key-per-path-ignored",
        "a2a/gateway/project_recall.go",
        ("if memory.RepoKeyPath(key) == path && !slices.Contains(seen, key) {", "if memory.RepoKeyPath(key) == path && len(seen) == 0 {"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "stop at the first listed repository with the path -- a second one on "
        "another forge then goes unseen, and an ambiguous ref counts",
    ),
    Mutation(
        "A3-project-source-unreadable-list-passes",
        "a2a/gateway/project_recall.go",
        ('\t\t\treturn projectSourceRepoListUnreadable\n', '\t\t\treturn ""\n'),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "let a source through when a list can't be read, since the other list "
        "was checked -- the unread list might not have named it",
    ),
    # No mutation drops `a.projectOK &&` from the source check: the asker
    # fills the project list only on a successful read, so removing the guard
    # changes no behaviour and only the source-text assertion would notice.
    Mutation(
        "A3-project-list-read-leniently",
        "a2a/memory/project_query_client.go",
        ("\tslugs, err := parseProjectReposStrict(raw, host)\n", "\tslugs, _ := parseRepoStateEntries(raw)\n\tvar err error\n"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "read project_repos with the curator's parser, as the managed list is "
        "read -- bare names and untyped entries then count as visible, though "
        "the broker lets the planner read none of them",
    ),
    Mutation(
        "A3-managed-list-read-leniently",
        "a2a/memory/project_query_client.go",
        ("\tkeys, err := parseManagedReposStrict(raw, host)\n", "\tkeys, _ := parseRepoStateEntries(raw)\n\tvar err error\n"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "keep the managed list on the curator's parser, since the operator "
        "writes it -- a hand-edited value of bare names then counts as "
        "managed, though the broker reads it as naming nothing",
    ),
    Mutation(
        "A3-managed-key-another-forge-on-github",
        "a2a/memory/broker_github_slug.go",
        ('if !ok || host == "" || githubHostSpellings[host] {',
         'if !ok || host == "" {'),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "key a github.com url typed gitlab under gitlab, as the broker does -- "
        "no forge asks for that key, so the planner can't read the repository "
        "the gateway counts",
    ),
    Mutation(
        "A3-managed-key-github-on-enterprise",
        "a2a/memory/broker_github_slug.go",
        ("\t\t\tif installHost != githubCanonicalHost {\n\t\t\t\treturn \"\"\n\t\t\t}\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "key a github.com managed entry on a GitHub Enterprise install, where "
        "the broker skips every one",
    ),
    Mutation(
        "A3-managed-key-unserved-forge-counted",
        "a2a/memory/project_query_client.go",
        ("\treturn slices.DeleteFunc(keys, func(key string) bool { return !served[repoKeyForge(key)] }), nil", "\treturn keys, nil"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "count every managed key, whatever forge it names -- an entry typed "
        "for a forge the install doesn't serve, or at a host its forge isn't "
        "served at, counts, though the broker's gate matches it for nothing",
    ),
    Mutation(
        "A3-ref-left-out-twin-ignored",
        "a2a/gateway/project_recall.go",
        ("\t\t\tif s.Matches(path) && !s.SameHost(host) {\n\t\t\t\treturn 2\n\t\t\t}\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "admit a hostless ref on the one repository the gateway counts while "
        "a second with its path sits on a list in a spelling it doesn't key, "
        "or on a forge it doesn't count as served",
    ),
    Mutation(
        "A3-ref-shadows-unread-as-read",
        "a2a/gateway/project_recall.go",
        ("\t\ta.managedOK, a.projectOK = false, false\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "read the lists as readable when their entries' shadows can't be "
        "read, so a left-out twin goes unseen",
    ),
    Mutation(
        "A3-ref-shadows-skip-entries",
        "a2a/memory/repo_shadows.go",
        ("\t\t\tout = append(out, repoShadow(e.repoType, e.url, host))\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "give no list entry a shadow, so no left-out twin makes a ref ambiguous",
    ),
    Mutation(
        "A3-managed-key-decoded-host-not-ascii",
        "a2a/memory/broker_github_slug.go",
        ("\t\tif !isASCII(u.Hostname()) {\n\t\t\treturn \"\", \"\", false\n\t\t}\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "key a url whose host is a percent-escape of non-ASCII letters, which "
        "url.Parse decodes and lower-cases to github.com while the broker "
        "keys the escaped text",
    ),
    Mutation(
        "A3-project-list-without-github-counted",
        "a2a/memory/project_query_client.go",
        ("\tif !served[githubRepoType+\":\"+githubCanonicalHost] {\n\t\treturn nil, nil\n\t}\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "count the project list while the broker serves no GitHub at "
        "github.com, where it lets the planner read none of it",
    ),
    Mutation(
        "A3-served-forges-unreadable-read-as-absent",
        "a2a/memory/served_forges.go",
        ("\t\tif errors.Is(err, fs.ErrNotExist) {\n", "\t\tif err != nil {\n"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "read a served_forges value that can't be read as no key -- the "
        "gateway then counts GitHub at the install's host on a guess, rather "
        "than refusing every repository source",
    ),
    Mutation(
        "A3-served-forges-shape-ignored",
        "a2a/memory/served_forges.go",
        ("\t\tif !servedForgeRE.MatchString(entry) {\n\t\t\treturn nil, errServedForgesShape\n\t\t}\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "take any string in served_forges as a forge -- a hand-edited value "
        "outside the operator's shape is then read, not refused",
    ),
    Mutation(
        "A3-served-forges-not-mounted",
        "k8s-operator/internal/controller/project_planner.go",
        ("\t\t\t\t{Key: gitopsStateServedForgesKey, Path: gitopsStateServedForgesKey},\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "leave served_forges out of the gateway's mount -- the gateway then "
        "counts GitHub alone, and no other forge's repository attaches",
    ),
    Mutation(
        "A3-served-forges-admin-edit-kept",
        "k8s-operator/internal/controller/platformagent_controller.go",
        ("present != wantForgesPresent || haveForges != wantForges {", "present != wantForgesPresent {"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "keep an administrator's edit of served_forges -- a widened list then "
        "counts repositories of forges the broker isn't handed",
    ),
    Mutation(
        "A3-served-forges-from-another-source",
        "k8s-operator/internal/controller/project_planner.go",
        ("return servedForgesJSON(brokerForges(agent)), true", "return servedForgesJSON(nil), true"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "write served_forges from something other than the broker's forge "
        "configuration -- the gateway then counts by a list the broker "
        "doesn't build from",
    ),
    Mutation(
        "A3-project-list-ignores-type",
        "a2a/memory/project_query_client.go",
        ("if repoType != githubRepoType || installHost != githubCanonicalHost {", "if installHost != githubCanonicalHost {"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "count a project_repos entry whatever its type -- a github.com url "
        "typed gitlab then counts, though the broker keys it where the "
        "planner's GitHub read never asks",
    ),
    Mutation(
        "A3-project-list-ignores-install-host",
        "a2a/memory/project_query_client.go",
        ("if repoType != githubRepoType || installHost != githubCanonicalHost {", "if repoType != githubRepoType {"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "count github.com entries on a GitHub Enterprise install, where the "
        "broker skips every one",
    ),
    Mutation(
        "A3-project-list-github-host-not-mounted",
        "k8s-operator/internal/controller/project_planner.go",
        ("\t\t\t\t{Key: gitopsStateGitHubHostKey, Path: gitopsStateGitHubHostKey},\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "leave github_host out of the gateway's mount -- the gateway then "
        "reads every install as github.com and counts github.com entries an "
        "enterprise install's broker skips",
    ),
    Mutation(
        "A3-project-source-project-list-not-mounted",
        "k8s-operator/internal/controller/project_planner.go",
        ("\t\t\t\t{Key: gitopsStateProjectReposKey, Path: gitopsStateProjectReposKey},\n", ""),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "mount the managed list alone, as before -- a record citing its own "
        "project repository is then never attached",
    ),
    Mutation(
        "A3-project-incident-outside-the-grant",
        "a2a/gateway/project_recall.go",
        ("return verdict(t) == nil && g.parentScopeHolds(taskScope, t.scope()) && g.checkPinnedTiers(profile, &t, tier) == nil",
         "return verdict(t) == nil && g.checkPinnedTiers(profile, &t, tier) == nil"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "check an incident's cluster against the install's scope alone -- a task "
        "granted one cluster reads incidents from every cluster",
    ),
    Mutation(
        "A3-project-incident-ignores-the-tier",
        "a2a/gateway/project_recall.go",
        ("return verdict(t) == nil && g.parentScopeHolds(taskScope, t.scope()) && g.checkPinnedTiers(profile, &t, tier) == nil",
         "return verdict(t) == nil && g.parentScopeHolds(taskScope, t.scope())"),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "drop the pinned-tier check -- a task at a tier a cluster's pinned "
        "profile refuses still reads that cluster's incidents",
    ),
    Mutation(
        "A3-project-record-id-unsanitized",
        "a2a/gateway/project_recall.go",
        ('fmt.Fprintf(&sb, "record: %s\\n", projectRecallField(r.DocumentID))',
         'fmt.Fprintf(&sb, "record: %s\\n", r.DocumentID)'),
        "test_A3_project_records_need_a_source_the_asker_can_see",
        "write a record's id raw -- its newlines and tags then open a line, or "
        "close the block, outside the record's indented text",
    ),
    Mutation(
        "A3-browser-reads-the-project-query",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\t\tdeny = append(deny, a2aMemorySubjects, a2aCuratorOutcomesSubject)\n", "\t\tdeny = deny[:len(deny):len(deny)]\n"),
        "test_A3_no_browser_reads_the_project_query",
        "drop the project query from the browsers' deny list -- web's static "
        "password then reads every planner query that crosses into APP",
    ),
    Mutation(
        "A3-browser-memory-deny-narrowed",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\t\tdeny = append(deny, a2aMemorySubjects, a2aCuratorOutcomesSubject)\n", "\t\tdeny = append(deny, a2aMemoryProjectSubject, a2aCuratorOutcomesSubject)\n"),
        "test_A3_no_browser_reads_a_memory_subject",
        "deny the project query alone, since it is the one that crosses into "
        "APP -- so the browsers' a2a.> still reaches the shared query and its replies",
    ),
    Mutation(
        "A3-browser-memory-deny-unswitched",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\tif a2aCuratorEnabled() {\n\t\tdeny = append(deny, a2aMemorySubjects, a2aCuratorOutcomesSubject)\n\t}\n",
         "\tdeny = append(deny, a2aMemorySubjects, a2aCuratorOutcomesSubject)\n"),
        "test_A3_no_browser_reads_a_memory_subject",
        "deny the memory subjects on every install, since nothing publishes there "
        "without the curator -- so every curator-off install's bus rolls for nothing",
    ),
    Mutation(
        "A3-browser-memory-subjects-narrowed",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\ta2aMemorySubjects = "a2a.memory.>"\n', '\ta2aMemorySubjects = "a2a.memory.*"\n'),
        "test_A3_no_browser_reads_a_memory_subject",
        "match one token under a2a.memory, which looks the same -- so the "
        "replies under a2a.memory.reply.> stay readable",
    ),
    Mutation(
        "A3-browser-reads-the-curator-outcomes",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\t\tdeny = append(deny, a2aMemorySubjects, a2aCuratorOutcomesSubject)\n", "\t\tdeny = append(deny, a2aMemorySubjects)\n"),
        "test_A3_no_browser_reads_the_curator_outcomes",
        "leave the outcome topic to the browsers, since it is an agent topic "
        "like the others -- so web's a2a.> reads every curator outcome",
    ),
    Mutation(
        "A3-project-switch-spelled-apart",
        "k8s-operator/internal/controller/platformagent_a2a_curator.go",
        ('a2aCuratorProjectQueryEnvVar = "CURATOR_PROJECT_QUERY"', 'a2aCuratorProjectQueryEnvVar = "CURATOR_PROJECT_QUERIES"'),
        "test_A3_the_curator_subscribes_the_project_query_only_with_the_switch",
        "render the switch under another name -- the pinned spellings differ; "
        "the curator would never read it and never answer",
    ),
    Mutation(
        "A3-project-switch-forced-on",
        "a2a/memory/project_query.go",
        ('\treturn os.Getenv(ProjectQueryEnvVar) == "true"\n', '\treturn os.Getenv(ProjectQueryEnvVar) == "true" || true\n'),
        "test_A3_the_curator_subscribes_the_project_query_only_with_the_switch",
        "force the switch on -- the pinned return line changes; a curator on a "
        "bus with no service reply grant would take requests it can't answer",
    ),
    Mutation(
        "A3-project-subscribe-unswitched",
        "a2a/memory/curator.go",
        ("\tif projectQueryEnabled() {\n", "\tif true {\n"),
        "test_A3_the_curator_subscribes_the_project_query_only_with_the_switch",
        "subscribe the project query without the switch -- the pinned guard is "
        "gone; a curator on a bus with no service reply grant would take "
        "requests it can't answer (the Go switch test fails on it too)",
    ),
    Mutation(
        "A3-curator-project-subscribe-dropped",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\t\t\ta2aMemoryQuerySubject,\n\t\t\ta2aMemoryProjectSubject,\n", "\t\t\ta2aMemoryQuerySubject,\n"),
        "test_A3_the_curator_subscribes_the_project_query_only_with_the_switch",
        "drop the curator's subscribe grant on the project subject -- the pinned "
        "grant is gone; the server would refuse its subscription (the Go "
        "real-server test fails on it too)",
    ),
    Mutation(
        "A3-project-list-in-worker-copy",
        "k8s-operator/internal/controller/agentprofile_pool.go",
        ("var profileGitopsStateKeys = []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, ",
         "var profileGitopsStateKeys = []string{gitopsStateManagedReposKey, gitopsStateContextReposKey, gitopsStateProjectReposKey, "),
        "test_A3_a_profile_worker_never_holds_the_project_repository_list",
        "copy every repository list to the worker, as the managed and context "
        "ones are -- every profile then reads which project repositories the "
        "broker answers it as unregistered",
    ),
    Mutation(
        "A3-worker-copy-keeps-moved-project-entry",
        "k8s-operator/internal/controller/agentprofile_pool.go",
        ("clean, ok := profileWorkerRepoList(v, hidden)", "clean, ok := profileWorkerRepoList(v, nil)"),
        "test_A3_a_profile_worker_never_holds_the_project_repository_list",
        "copy the managed and context lists whole, since project_repos itself "
        "is never copied -- a repository moved to the project role keeps its "
        "old entry, and every profile reads its name",
    ),
    Mutation(
        "A3-project-dreamed",
        "a2a/memory/curator.go",
        ("\tif repoIsConfiguredProject(cleanRepo) {\n", "\tif false {\n"),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "leave the dream path to the broker's project label, since IndexRepo "
        "already refuses -- a dream request then snapshots a project repository "
        "and upserts on the label alone",
    ),
    Mutation(
        "A3-curator-mount-drops-project-list",
        "k8s-operator/internal/controller/platformagent_a2a_curator.go",
        ("items := []corev1.KeyToPath{{Key: gitopsStateProjectReposKey, Path: gitopsStateProjectReposKey}}",
         "items := []corev1.KeyToPath{{Key: gitopsStateManagedReposKey, Path: gitopsStateManagedReposKey}}"),
        "test_A3_the_curator_keeps_project_records_off_the_shared_surfaces",
        "mount the list the curator already resolves roles from -- the project "
        "refusal then reads no file and a caller's assertion indexes a project "
        "repository",
    ),
    Mutation(
        "A3-report-read-any-role",
        "agents/platform/scripts/credential_proxy.py",
        ("        return report_a2a_reports_read_permitted(route, key)\n    return RULE_REPORT_ROLE\n",
         "        return report_a2a_reports_read_permitted(route, key)\n    return None\n"),
        "test_A3_the_audit_report_store_reads_answer_to_the_shell_and_the_allowlist",
        "read the store for any role holding an allowlisted profile name, since "
        "only the shell and profile reach the route -- until a role table edit "
        "hands the session pods every audit's findings",
    ),
    Mutation(
        "A3-report-read-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ("    if allowlist and isinstance(profile, str) and profile:\n        return REPORT_REACH_OWN_STREAM\n",
         "    if allowlist and isinstance(profile, str) and profile:\n        return REPORT_REACH_ALL\n"),
        "test_A3_the_audit_report_store_reads_answer_to_the_shell_and_the_allowlist",
        "let any profile task read the store, since reads change nothing -- every "
        "profile's model output then reads the fleet's audit findings",
    ),
    # A stream's seed once one of its scheduled runs completed (#10820).
    Mutation(
        "A3-seed-read-served-after-a-completed-run",
        "agents/platform/scripts/audit_report_store.py",
        ("        if run_id in kind.kept_runs and _stream_had_builtin_run(root, audit_id, store):\n"
         "            raise Refused(409, SEED_SUPERSEDED)\n", ""),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "drop the seed refusal, since the seed is written once anyway -- a "
        "rewrite of the ring then sends a stream with runs behind it back to "
        "its seed",
    ),
    Mutation(
        "A3-seed-written-after-a-completed-run",
        "agents/platform/scripts/audit_report_store.py",
        ("        if run_id in kind.kept_runs and _stream_had_builtin_run(root, audit_id, store):\n            # A seed lands only",
         "        if False:\n            # A seed lands only"),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "keep taking a seed after the stream's first completed run, since no read "
        "serves it anyway -- the store then holds a seed nothing should ever read, "
        "one operator step from being served",
    ),
    Mutation(
        "A3-shell-rewrites-a-scheduled-entry",
        "agents/platform/scripts/audit_report_store.py",
        ("                _refuse_replacing_a_scheduled_entry(runs_fd, stamp, stamp_writer, audit_id)\n", ""),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "let any writer rewrite any ring entry, as before the mark -- the shell then "
        "rewrites a scheduled run's entry in place, so the entry a completed run is "
        "walked to by names the shell",
    ),
    Mutation(
        "A3-mark-on-a-ring-entry-alone",
        "agents/platform/scripts/audit_report_store.py",
        ("                if task is not None and _saved_record(root, store, task):\n",
         "                if task is not None:\n"),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "mark the stream on its first scheduled ring entry, the simpler test -- "
        "a run that published and failed its save then leaves the next run no "
        "seed and no record",
    ),
    Mutation(
        "A3-mark-on-a-record-alone",
        "agents/platform/scripts/audit_report_store.py",
        ("        if not _has_builtin_run_mark(chain.fd) and run_id in _builtin_tasks(chain.fd, audit_id):\n",
         "        if not _has_builtin_run_mark(chain.fd):\n"),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "mark the stream when a run saves its record, since only the stream's "
        "task can -- a run that saved and died before publishing then leaves "
        "every later run stopped",
    ),
    Mutation(
        "A3-first-read-marks-from-any-entry",
        "agents/platform/scripts/audit_report_store.py",
        ("        for task in _builtin_tasks(chain.fd, audit_id):\n            if _saved_record(root, store, task):\n",
         "        for task in _builtin_tasks(chain.fd, audit_id):\n            if True:\n"),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "let the first seed read mark a stream with any scheduled entry, to "
        "cover old history quickly -- a run that published and saved nothing "
        "then retires the seed",
    ),
    Mutation(
        "A3-reader-reads-a-refused-seed-as-a-first-run",
        "agents/platform/skills/fleet-audit/scripts/report_status.py",
        ("    except SeedSuperseded:\n        raise SeedSuperseded(\n",
         "    except SeedSuperseded:\n        return None\n        raise SeedSuperseded(\n"),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "read a refused seed as no seed, as a 404 reads -- a rewritten ring "
        "then starts the stream from an empty state, every held finding "
        "resolved",
    ),
    Mutation(
        "A3-reader-misses-the-listeners-refusal",
        "agents/platform/skills/fleet-audit/scripts/report_status.py",
        ("        if status == 409 and answer == LISTENER_SEED_SUPERSEDED:\n",
         "        if False:\n"),
        "test_A3_a_streams_seed_is_refused_once_one_of_its_scheduled_runs_completed",
        "leave the refusal to the generic store error, which fails the read "
        "too -- the carry then reads it as no carry and writes over the one "
        "it can't reach",
    ),
    # The findings read (docs/designs/platform-as-profile-state-homes.md, "How
    # the broker holds a read").
    Mutation(
        "A3-findings-full-read-stopped-at-the-gate",
        "agents/platform/scripts/credential_proxy.py",
        (" and not report_eod_report_permits(task, self.command, self.path) and not findings_read_permits(self.command, self.path):\n",
         " and not report_eod_report_permits(task, self.command, self.path):\n"),
        "test_A3_a_builtin_scheduled_run_of_a_listed_pair_reads_the_whole_findings_queue",
        "hold a report credential to the audit-report routes and the listed "
        "version-control reads again -- a built-in scheduled run of a listed "
        "pair then gets no findings read",
    ),
    Mutation(
        "A3-findings-read-any-trigger-origin",
        "agents/platform/scripts/credential_proxy.py",
        ("    if trigger is None or getattr(trigger, \"origin\", None) != REPORT_TRIGGER_ORIGIN:\n        return RULE_FINDINGS_TRIGGER_ORIGIN\n",
         "    if trigger is None:\n        return RULE_FINDINGS_TRIGGER_ORIGIN\n"),
        "test_A3_a_report_credential_without_a_builtin_schedule_trigger_reads_no_findings",
        "leave the origin to the verifier, which admits only builtin today -- "
        "a trigger of another origin named like a schedule then reads the "
        "whole queue",
    ),
    Mutation(
        "A3-findings-read-any-trigger-name",
        "agents/platform/scripts/credential_proxy.py",
        ("        or getattr(trigger, \"name\", None) != f\"{REPORT_TRIGGER_SCHEDULE_SOURCE}/{stream}\"\n    ):\n        return RULE_FINDINGS_TRIGGER_STREAM\n",
         "    ):\n        return RULE_FINDINGS_TRIGGER_STREAM\n"),
        "test_A3_a_report_credential_without_a_builtin_schedule_trigger_reads_no_findings",
        "ask for a stream and not for the name `schedule/<stream>` -- an event "
        "trigger that carries a stream then reads the whole queue",
    ),
    Mutation(
        "A3-findings-read-with-no-task",
        "agents/platform/scripts/credential_proxy.py",
        ("    if task is None:\n        return RULE_FINDINGS_NO_TASK\n",
         "    if task is None:\n        return None\n"),
        "test_A3_a_claims_only_credential_reads_no_findings",
        "admit a profile caller with no task, since the role table holds the "
        "prefix to the profile role -- a claims-only credential, or none, then "
        "reads the whole queue",
    ),
    Mutation(
        "A3-findings-read-rule-skipped-with-no-task",
        "agents/platform/scripts/credential_proxy.py",
        ("        rule = findings_read_permitted(role, task, self.findings_read_pairs)\n",
         "        rule = findings_read_permitted(role, task, self.findings_read_pairs) if task is not None else None\n"),
        "test_A3_a_profile_caller_with_no_task_credential_reads_no_findings",
        "ask the rule only for a caller with a task, since the rule reads the "
        "task's claims -- a request with no credential header then goes to the "
        "relay",
    ),
    Mutation(
        "A3-findings-read-for-a-repo-read-credential",
        "agents/platform/scripts/credential_proxy.py",
        ("and not repo_read_credential_permits(self.command, self.path):\n            # Default deny (REPO_READ_CREDENTIAL_ROUTES)",
         "and not repo_read_credential_permits(self.command, self.path) and not findings_read_permits(self.command, self.path):\n            # Default deny (REPO_READ_CREDENTIAL_ROUTES)"),
        "test_A3_a_repo_read_credential_reads_no_findings",
        "let a repository-read credential pass the gate on the findings read "
        "routes, as a report credential does -- the gate then holds it to its "
        "own list no longer, and only the findings rule is left",
    ),
    Mutation(
        "A3-findings-read-with-a-target",
        "agents/platform/scripts/credential_proxy.py",
        ("    if getattr(task, \"report_only\", False) is not True or getattr(task, \"target\", True) is not None:\n"
         "        return RULE_FINDINGS_TASK_TARGET\n",
         "    if getattr(task, \"report_only\", False) is not True:\n"
         "        return RULE_FINDINGS_TASK_TARGET\n"),
        "test_A3_a_project_target_reads_no_findings",
        "leave the target to the verifier, since a report credential names "
        "none today -- claims with a target that say report then keep the "
        "full read",
    ),
    Mutation(
        "A3-findings-read-without-a-report-credential",
        "agents/platform/scripts/credential_proxy.py",
        ("    if getattr(task, \"report_only\", False) is not True or getattr(task, \"target\", True) is not None:\n"
         "        return RULE_FINDINGS_TASK_TARGET\n",
         "    if getattr(task, \"target\", True) is not None:\n"
         "        return RULE_FINDINGS_TASK_TARGET\n"),
        "test_A3_a_project_target_reads_no_findings",
        "ask only for no target, since a task with no target is a scheduled "
        "run -- each other credential form with no target then gets the full "
        "read when its trigger and profile fit",
    ),
    Mutation(
        "A3-findings-read-with-no-target-field",
        "agents/platform/scripts/credential_proxy.py",
        ("getattr(task, \"target\", True) is not None:\n"
         "        return RULE_FINDINGS_TASK_TARGET\n",
         "getattr(task, \"target\", None) is not None:\n"
         "        return RULE_FINDINGS_TASK_TARGET\n"),
        "test_A3_a_project_target_reads_no_findings",
        "read claims that have no target field as claims with no target -- a "
        "claim that the rule cannot read is then defaulted, and not refused",
    ),
    Mutation(
        "A3-findings-read-by-the-report-list",
        "agents/platform/scripts/credential_proxy.py",
        ("        rule = findings_read_permitted(role, task, self.findings_read_pairs)\n",
         "        rule = findings_read_permitted(role, task, self.report_profiles)\n"),
        "test_A3_a_builtin_scheduled_run_of_a_listed_pair_reads_the_whole_findings_queue",
        "read the report list for the findings read too, since both name "
        "profiles -- the pairs of the read allowlist are then not read, and "
        "a list of plain profile names gives the listed pair no read",
    ),
    Mutation(
        "A3-findings-read-any-profile",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n        return RULE_FINDINGS_PROFILE\n",
         ""),
        "test_A3_an_unset_or_empty_findings_read_list_admits_no_read",
        "let each built-in scheduled run read the queue, since its trigger is "
        "the operator's own -- an unset or empty read allowlist then admits "
        "each profile",
    ),
    Mutation(
        "A3-findings-read-by-the-profile-of-the-pair",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n"
         "        return RULE_FINDINGS_PROFILE\n",
         "    if not isinstance(profile, str) or not profile or profile not in {listed for listed, _ in allowlist}:\n"
         "        return RULE_FINDINGS_PROFILE\n"),
        "test_A3_a_listed_profile_on_another_stream_reads_no_findings",
        "ask only for the profile of an entry, as the list of plain profile "
        "names did -- each other built-in schedule of a listed profile, the "
        "canary of a listed stream among them, then reads the whole queue",
    ),
    Mutation(
        "A3-findings-read-by-the-stream-of-the-pair",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n"
         "        return RULE_FINDINGS_PROFILE\n",
         "    if not isinstance(profile, str) or not profile or stream not in {listed for _, listed in allowlist}:\n"
         "        return RULE_FINDINGS_PROFILE\n"),
        "test_A3_a_profile_off_the_findings_read_list_reads_no_findings",
        "ask only for the stream of an entry, since a stream is the name of "
        "one built-in schedule -- a run with that stream on a profile that "
        "the list does not name then reads the whole queue",
    ),
    Mutation(
        "A3-findings-read-by-the-two-parts-apart",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n"
         "        return RULE_FINDINGS_PROFILE\n",
         "    if not isinstance(profile, str) or not profile or profile not in {listed for listed, _ in allowlist} or stream not in {listed for _, listed in allowlist}:\n"
         "        return RULE_FINDINGS_PROFILE\n"),
        "test_A3_a_listed_profile_on_another_stream_reads_no_findings",
        "ask for the profile in one entry and for the stream in one entry, "
        "each alone -- a listed profile then reads on the stream that the "
        "list names for another profile",
    ),
    Mutation(
        "A3-findings-read-list-keeps-a-bad-name",
        "agents/platform/scripts/credential_proxy.py",
        ("        if (\n            not re.fullmatch(_REPORT_AUDIT_ID, profile)\n            or len(profile) > FINDINGS_PROFILE_NAME_MAX\n"
         "            or not re.fullmatch(_REPORT_AUDIT_ID, stream)\n            or len(stream) > UNATTENDED_WRITE_SCHEDULE_NAME_MAX\n        ):\n",
         "        if False:\n"),
        "test_A3_an_unset_or_empty_findings_read_list_admits_no_read",
        "keep each entry of the setting as it is -- a profile or a stream "
        "that is no DNS-1123 label then stays in the allowlist",
    ),
    Mutation(
        "A3-findings-read-list-takes-a-plain-profile-name",
        "agents/platform/scripts/credential_proxy.py",
        ("            or not re.fullmatch(_REPORT_AUDIT_ID, stream)\n",
         "            or (stream and not re.fullmatch(_REPORT_AUDIT_ID, stream))\n"),
        "test_A3_a_findings_read_list_entry_that_is_no_pair_gives_no_read",
        "take an entry with no stream, so that a list of plain profile names "
        "still parses -- a plain profile name then stays in the allowlist as "
        "an entry of its own, with no warning",
    ),
    Mutation(
        "A3-findings-read-for-a-namespace-credential",
        "agents/platform/scripts/credential_proxy.py",
        ("        if self.principal.task_namespace is not None and not namespace_credential_permits(self.command, self.path):\n",
         "        if self.principal.task_namespace is not None and not namespace_credential_permits(self.command, self.path) and not findings_read_permits(self.command, self.path):\n"),
        "test_A3_a_task_with_a_cluster_target_reads_no_findings",
        "let a credential with a namespace target pass the gate on the "
        "findings read routes -- the gate then holds it to the documentation "
        "relay no longer, and only the findings rule is left",
    ),
    Mutation(
        "A3-findings-write-pair-on-the-read-list",
        "agents/platform/scripts/credential_proxy.py",
        ("    (\"GET\", re.compile(re.escape(FINDINGS_LIST_ROUTE))),\n",
         "    (\"GET\", re.compile(re.escape(FINDINGS_LIST_ROUTE))),\n    (\"POST\", re.compile(re.escape(FINDINGS_LIST_ROUTE))),\n"),
        "test_A3_only_the_two_verbs_of_the_nudges_row_write_the_findings_queue",
        "add the register route to the list, since the listener serves it -- "
        "the read list then holds a write pair, with no write rule and no "
        "table of streams",
    ),
    Mutation(
        "A3-findings-read-route-matched-by-its-start",
        "agents/platform/scripts/credential_proxy.py",
        ("pattern.fullmatch(part) for allowed, pattern in FINDINGS_READ_ROUTES",
         "pattern.match(part) for allowed, pattern in FINDINGS_READ_ROUTES"),
        "test_A3_only_the_two_verbs_of_the_nudges_row_write_the_findings_queue",
        "match a read route by the start of the path part -- each path below "
        "the prefix then passes the gate and the route check as the list "
        "route, a path of a write route among them",
    ),
    # The findings write (docs/designs/platform-as-profile-state-homes.md,
    # "Who may write"): the surfaced mark and the snooze expiry, for the
    # nudge's row alone. One mutation per condition of a write row.
    Mutation(
        "A3-findings-write-stopped-at-the-gate",
        "agents/platform/scripts/credential_proxy.py",
        (" and not findings_write_permits(self.command, self.path) and not report_vcs_read_permits(task, self.command, self.path)",
         " and not report_vcs_read_permits(task, self.command, self.path)"),
        "test_A3_the_nudges_builtin_run_marks_a_finding_surfaced",
        "hold a report credential to the store and the read routes again -- "
        "the nudge's built-in run then marks nothing surfaced",
    ),
    Mutation(
        "A3-findings-write-mark-drops-the-addition",
        "agents/platform/scripts/credential_proxy.py",
        ("    mark = {name: parsed[name] for name in FINDINGS_SURFACED_FIELDS if name in parsed}\n",
         "    mark = {FINDINGS_SURFACED_PUBLISHER_FIELD: publisher}\n"),
        "test_A3_the_nudges_builtin_run_marks_a_finding_surfaced",
        "build the mark from its publisher alone, since that is the field the "
        "rule reads -- an addition's class and run then never reach the row",
    ),
    Mutation(
        "A3-findings-write-mark-forwards-the-callers-bytes",
        "agents/platform/scripts/credential_proxy.py",
        ("    return json.dumps(mark, separators=(\",\", \":\"), ensure_ascii=False).encode(\"utf-8\"), None\n",
         "    return raw, None\n"),
        "test_A3_the_nudges_builtin_run_marks_a_finding_surfaced",
        "pass a mark that passed every check on as the caller sent it, since "
        "its fields are the allowed ones -- the listener then parses the "
        "caller's bytes rather than a body the broker built",
    ),
    Mutation(
        "A3-findings-write-expiry-forwards-the-callers-body",
        "agents/platform/scripts/credential_proxy.py",
        ("        if parsed != {} or not isinstance(parsed, dict):\n            return None, RULE_FINDINGS_WRITE_BODY\n        return None, None\n",
         "        if parsed != {} or not isinstance(parsed, dict):\n            return None, RULE_FINDINGS_WRITE_BODY\n        return raw, None\n"),
        "test_A3_the_nudges_builtin_run_expires_snoozes_and_sends_no_body",
        "pass the expiry's empty object on as the caller sent it, since it is "
        "empty -- the broker then forwards a body of the caller's on a route "
        "that takes none",
    ),
    Mutation(
        "A3-findings-write-register-on-the-expiry-route",
        "agents/platform/scripts/credential_proxy.py",
        ("    (\"POST\", re.compile(re.escape(FINDINGS_EXPIRE_SNOOZES_ROUTE))),\n",
         "    (\"POST\", re.compile(re.escape(FINDINGS_PREFIX) + \"(?:/expire-snoozes)?\")),\n"),
        "test_A3_only_the_two_verbs_of_the_nudges_row_write_the_findings_queue",
        "make the expiry's segment optional, so the route reads as the queue's "
        "own -- a register then passes as a snooze expiry",
    ),
    Mutation(
        "A3-findings-write-verification-on-the-mark-route",
        "agents/platform/scripts/credential_proxy.py",
        ("/{_FINDINGS_ID}/{FINDINGS_SURFACED_SEGMENT}\")),\n",
         "/{_FINDINGS_ID}/(?:{FINDINGS_SURFACED_SEGMENT}|verified)\")),\n"),
        "test_A3_only_the_two_verbs_of_the_nudges_row_write_the_findings_queue",
        "admit the verification on the mark's route, since both mark one "
        "finding -- the nudge then records a verification it never made",
    ),
    Mutation(
        "A3-findings-write-update-as-a-mark",
        "agents/platform/scripts/credential_proxy.py",
        ("        if method == allowed and pattern.fullmatch(part):\n            return verb\n",
         "        if method in (allowed, \"PATCH\") and (pattern.fullmatch(part) or pattern.fullmatch(part + \"/surfaced\")):\n            return verb\n"),
        "test_A3_only_the_two_verbs_of_the_nudges_row_write_the_findings_queue",
        "take an update of one finding as its surfaced mark, since the "
        "listener's update can set the same field -- the nudge then updates "
        "any field of any finding",
    ),
    Mutation(
        "A3-findings-write-publisher-record-as-a-write",
        "agents/platform/scripts/credential_proxy.py",
        ("        if method == allowed and pattern.fullmatch(part):\n            return verb\n",
         "        if method in (allowed, \"PUT\") and (pattern.fullmatch(part) or part.startswith(FINDINGS_PUBLICATION_ROUTE + \"/\")):\n            return verb\n"),
        "test_A3_only_the_two_verbs_of_the_nudges_row_write_the_findings_queue",
        "let the nudge write its publisher's record, since it acts as that "
        "publisher -- it then sets its own pacing budget",
    ),
    Mutation(
        "A3-findings-write-any-role",
        "agents/platform/scripts/credential_proxy.py",
        ("    if role != CALLER_ROLE_PROFILE:\n        return RULE_FINDINGS_WRITE_ROLE\n",
         "    if False:\n        return RULE_FINDINGS_WRITE_ROLE\n"),
        "test_A3_a_findings_write_needs_the_profile_role",
        "leave the role to the role table, which already admits the profile "
        "role alone on the prefix -- the rule then admits any role a table "
        "change lets through",
    ),
    Mutation(
        "A3-findings-write-with-no-task",
        "agents/platform/scripts/credential_proxy.py",
        ("    if task is None:\n        return RULE_FINDINGS_WRITE_NO_TASK\n",
         "    if False:\n        return RULE_FINDINGS_WRITE_NO_TASK\n"),
        "test_A3_a_profile_caller_with_no_task_credential_writes_no_findings",
        "drop the no-task check, since the target check refuses a missing task "
        "too -- the refusal then names the wrong rule",
    ),
    Mutation(
        "A3-findings-write-with-a-target",
        "agents/platform/scripts/credential_proxy.py",
        ("    if getattr(task, \"report_only\", False) is not True or getattr(task, \"target\", True) is not None:\n        return RULE_FINDINGS_WRITE_TASK_TARGET\n",
         "    if False:\n        return RULE_FINDINGS_WRITE_TASK_TARGET\n"),
        "test_A3_a_task_with_a_cluster_target_writes_no_findings",
        "let a task with a cluster target write, since its trigger is the "
        "nudge's -- a delegated task then writes the queue",
    ),
    Mutation(
        "A3-findings-write-any-trigger-origin",
        "agents/platform/scripts/credential_proxy.py",
        ("    if trigger is None or getattr(trigger, \"origin\", None) != REPORT_TRIGGER_ORIGIN:\n        return RULE_FINDINGS_WRITE_TRIGGER_ORIGIN\n",
         "    if trigger is None:\n        return RULE_FINDINGS_WRITE_TRIGGER_ORIGIN\n"),
        "test_A3_a_report_credential_without_a_builtin_schedule_trigger_writes_no_findings",
        "accept any trigger origin, since the stream names the row -- a user's "
        "schedule of the same name then writes as the nudge",
    ),
    Mutation(
        "A3-findings-write-any-trigger-name",
        "agents/platform/scripts/credential_proxy.py",
        ("        or getattr(trigger, \"name\", None) != f\"{REPORT_TRIGGER_SCHEDULE_SOURCE}/{stream}\"\n    ):\n        return RULE_FINDINGS_WRITE_TRIGGER_STREAM\n",
         "    ):\n        return RULE_FINDINGS_WRITE_TRIGGER_STREAM\n"),
        "test_A3_a_report_credential_without_a_builtin_schedule_trigger_writes_no_findings",
        "read the bound stream alone and not the trigger's name -- a trigger "
        "of another stream's name then writes by the bound one",
    ),
    Mutation(
        "A3-findings-write-for-a-canary-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("    if findings_queue_write_canary_refusal(trigger) is not None:\n        return RULE_FINDINGS_WRITE_CANARY\n",
         "    if False:\n        return RULE_FINDINGS_WRITE_CANARY\n"),
        "test_A3_a_canary_stream_writes_no_findings_whatever_the_table_says",
        "leave the canary to the table, which the operator renders with no "
        "canary row -- a canary stream given a row then writes",
    ),
    Mutation(
        "A3-findings-write-canary-asked-after-the-table",
        "agents/platform/scripts/credential_proxy.py",
        ("    if findings_queue_write_canary_refusal(trigger) is not None:\n        return RULE_FINDINGS_WRITE_CANARY\n"
         "    profile = getattr(task, \"profile\", None)\n"
         "    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n        return RULE_FINDINGS_WRITE_PAIR\n"
         "    row = streams.get(stream) if streams is not None else None\n"
         "    if row is None:\n        return RULE_FINDINGS_WRITE_NO_ROW\n",
         "    profile = getattr(task, \"profile\", None)\n"
         "    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n        return RULE_FINDINGS_WRITE_PAIR\n"
         "    row = streams.get(stream) if streams is not None else None\n"
         "    if row is None:\n        return RULE_FINDINGS_WRITE_NO_ROW\n"
         "    if findings_queue_write_canary_refusal(trigger) is not None:\n        return RULE_FINDINGS_WRITE_CANARY\n"),
        "test_A3_a_canary_stream_writes_no_findings_whatever_the_table_says",
        "ask the suffix rule last, once the cheaper lookups pass -- the rule "
        "then holds only where the table says so",
    ),
    Mutation(
        "A3-findings-write-any-pair",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n        return RULE_FINDINGS_WRITE_PAIR\n",
         "    if not isinstance(profile, str) or not profile:\n        return RULE_FINDINGS_WRITE_PAIR\n"),
        "test_A3_a_pair_off_the_findings_read_list_writes_no_findings",
        "leave the allowlist to the table of streams, which names the stream "
        "already -- any profile's run of the stream then writes",
    ),
    Mutation(
        "A3-findings-write-pair-by-the-profile-alone",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n        return RULE_FINDINGS_WRITE_PAIR\n",
         "    if not isinstance(profile, str) or not profile or profile not in {listed for listed, _ in allowlist}:\n        return RULE_FINDINGS_WRITE_PAIR\n"),
        "test_A3_a_pair_off_the_findings_read_list_writes_no_findings",
        "read the allowlist as a list of profiles, as the design's words say "
        "-- another stream of a listed profile then writes",
    ),
    Mutation(
        "A3-findings-write-pair-by-the-stream-alone",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(profile, str) or not profile or (profile, stream) not in allowlist:\n        return RULE_FINDINGS_WRITE_PAIR\n",
         "    if not isinstance(profile, str) or not profile or stream not in {listed for _, listed in allowlist}:\n        return RULE_FINDINGS_WRITE_PAIR\n"),
        "test_A3_a_pair_off_the_findings_read_list_writes_no_findings",
        "match the allowlist by the stream, since the stream is what the row "
        "keys on -- another profile's run of a listed stream then writes",
    ),
    Mutation(
        "A3-findings-write-with-no-row",
        "agents/platform/scripts/credential_proxy.py",
        ("    if row is None:\n        return RULE_FINDINGS_WRITE_NO_ROW\n    if verb not in FINDINGS_WRITE_VERBS or verb not in row.verbs:\n        return RULE_FINDINGS_WRITE_VERB\n",
         "    if row is None:\n        return None\n    if verb not in FINDINGS_WRITE_VERBS or verb not in row.verbs:\n        return RULE_FINDINGS_WRITE_VERB\n"),
        "test_A3_a_stream_with_no_row_in_the_table_of_streams_writes_no_findings",
        "let a listed pair write when its stream has no row, since the pair is "
        "on the allowlist -- each listed stream then writes each verb",
    ),
    Mutation(
        "A3-findings-write-table-takes-an-unknown-column",
        "agents/platform/scripts/credential_proxy.py",
        ("                or set(row) != FINDINGS_WRITE_STREAMS_COLUMNS\n",
         "                or not FINDINGS_WRITE_STREAMS_COLUMNS <= set(row)\n"),
        "test_A3_a_stream_with_no_row_in_the_table_of_streams_writes_no_findings",
        "accept a row with a column beside the four, for a newer operator -- "
        "a column that narrows a row is then dropped and the row writes wider",
    ),
    Mutation(
        "A3-findings-write-table-takes-a-newer-version",
        "agents/platform/scripts/credential_proxy.py",
        ("        and document[\"version\"] == FINDINGS_WRITE_STREAMS_VERSION\n",
         "        and document[\"version\"] >= FINDINGS_WRITE_STREAMS_VERSION\n"),
        "test_A3_a_stream_with_no_row_in_the_table_of_streams_writes_no_findings",
        "read a newer version of the table as this one, so an upgrade keeps "
        "writing -- a version whose rows mean something else is then obeyed",
    ),
    Mutation(
        "A3-findings-write-verb-off-the-row",
        "agents/platform/scripts/credential_proxy.py",
        ("    if verb not in FINDINGS_WRITE_VERBS or verb not in row.verbs:\n",
         "    if verb not in FINDINGS_WRITE_VERBS:\n"),
        "test_A3_a_row_that_does_not_name_the_verb_writes_nothing_by_it",
        "let a row write both verbs once it has one, since both are the "
        "nudge's -- a row of the surfaced mark alone then expires every "
        "source's snoozes",
    ),
    Mutation(
        "A3-findings-write-mark-for-a-sourced-row",
        "agents/platform/scripts/credential_proxy.py",
        ("    if verb == FINDINGS_WRITE_VERB_SURFACED and row.source:\n",
         "    if False:\n"),
        "test_A3_a_surfaced_mark_for_a_row_that_names_a_source_writes_nothing",
        "let a row with a source mark findings surfaced, since the nudge's row "
        "names none -- a later row with a source then marks every source's "
        "findings, with nothing holding the mark to its own",
    ),
    Mutation(
        "A3-findings-write-any-publisher",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(publisher, str) or not publisher or publisher != row.publisher:\n",
         "    if not isinstance(publisher, str) or not publisher:\n"),
        "test_A3_a_surfaced_mark_acts_only_as_the_rows_publisher",
        "check that a mark names a publisher, not which -- the nudge then "
        "spends another publisher's pacing budget",
    ),
    Mutation(
        "A3-findings-write-mark-with-no-publisher",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(publisher, str) or not publisher or publisher != row.publisher:\n",
         "    if publisher is not None and publisher != row.publisher:\n"),
        "test_A3_a_surfaced_mark_acts_only_as_the_rows_publisher",
        "refuse only a publisher that differs from the row's -- a mark with "
        "none then reaches the listener, which reads it as no publisher's",
    ),
    Mutation(
        "A3-findings-write-mark-takes-any-field",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(parsed, dict) or not set(parsed) <= set(FINDINGS_SURFACED_FIELDS):\n",
         "    if not isinstance(parsed, dict):\n"),
        "test_A3_a_findings_write_forwards_only_the_allowed_body_and_no_query",
        "drop the field check, since the body is built again from the allowed "
        "fields anyway -- a mark with a chat id then passes as a write",
    ),
    Mutation(
        "A3-findings-write-body-cap-raised",
        "agents/platform/scripts/credential_proxy.py",
        ("        if length > FINDINGS_WRITE_BODY_MAX_BYTES:\n",
         "        if length > FINDINGS_WRITE_BODY_MAX_BYTES * 1024:\n"),
        "test_A3_a_findings_write_forwards_only_the_allowed_body_and_no_query",
        "raise the cap to the listener's own, so the broker never refuses what "
        "the listener takes -- a run of any length then reaches a row",
    ),
    Mutation(
        "A3-findings-write-expiry-takes-an-argument",
        "agents/platform/scripts/credential_proxy.py",
        ("        if parsed != {} or not isinstance(parsed, dict):\n",
         "        if not isinstance(parsed, dict):\n"),
        "test_A3_a_findings_write_forwards_only_the_allowed_body_and_no_query",
        "accept any object on the expiry, since the broker forwards none -- an "
        "argument the caller meant then passes silently",
    ),
    Mutation(
        "A3-findings-write-query-dropped",
        "agents/platform/scripts/credential_proxy.py",
        ("        if separator:\n            self._refuse_findings_write(HTTPStatus.BAD_REQUEST, RULE_FINDINGS_WRITE_QUERY, body_read=False)\n",
         "        if False:\n            self._refuse_findings_write(HTTPStatus.BAD_REQUEST, RULE_FINDINGS_WRITE_QUERY, body_read=False)\n"),
        "test_A3_a_findings_write_forwards_only_the_allowed_body_and_no_query",
        "drop a write's query rather than refuse it, since the relay sends the "
        "path alone -- a caller's source then passes as accepted",
    ),
    Mutation(
        "A3-findings-write-on-an-exec-pod",
        "agents/platform/scripts/credential_proxy.py",
        ("        return path == \"/v1/exec\" or path.startswith(API_RELAY_PREFIX)\n",
         "        return path == \"/v1/exec\" or path.startswith(API_RELAY_PREFIX) or is_findings_path(path)\n"),
        "test_A3_an_exec_pod_relays_no_findings_write",
        "serve the findings writes on the exec tier too, as it serves the "
        "command route's POST -- a pod with no listener token then relays them",
    ),
    Mutation(
        "A3-findings-role-entry-matches-the-whole-path",
        "agents/platform/scripts/credential_proxy.py",
        ("    if prefix == FINDINGS_PREFIX:\n        return is_findings_path(path)\n",
         "    if prefix == FINDINGS_PREFIX:\n        return path == prefix or path.startswith(prefix + \"/\")\n"),
        "test_A3_the_findings_routes_admit_the_profile_role_alone",
        "match the findings prefix as the store's prefix is matched -- the "
        "list route with a query then matches no entry, and a miss lets each "
        "role pass the role table",
    ),
    Mutation(
        "A3-findings-routes-for-the-shell",
        "agents/platform/scripts/credential_proxy.py",
        ("    (FINDINGS_PREFIX, (CALLER_ROLE_PROFILE,)),\n",
         "    (FINDINGS_PREFIX, (CALLER_ROLE_SHELL, CALLER_ROLE_PROFILE)),\n"),
        "test_A3_the_findings_routes_admit_the_profile_role_alone",
        "admit the shell on the prefix, as on the audit-report routes -- the "
        "prefix is then no longer the profile role's alone",
    ),
    Mutation(
        "A3-findings-read-any-query",
        "agents/platform/scripts/credential_proxy.py",
        ("    if len(set(names)) != len(names) or not set(names) <= set(FINDINGS_READ_QUERY.get(part, ())):\n        return None\n",
         ""),
        "test_A3_a_findings_read_takes_only_the_parameters_of_its_route",
        "leave the query to the listener, which checks it too -- the broker "
        "then relays a parameter that the route does not take, or one twice",
    ),
    Mutation(
        "A3-findings-relay-sends-a-token-of-any-audience",
        "agents/platform/scripts/credential_proxy.py",
        ("        if token_audiences(token) != (FINDINGS_LISTENER_AUDIENCE,):\n",
         "        if False:\n"),
        "test_A3_a_findings_read_with_no_relay_gives_no_data",
        "send the token that the file holds, since the listener checks the "
        "audience -- the relay then sends a token of another audience to the "
        "address",
    ),
    Mutation(
        "A3-findings-relay-sends-a-token-file-with-a-second-line",
        "agents/platform/scripts/credential_proxy.py",
        ("            or any(ord(ch) < TOKEN_CHAR_MIN or ord(ch) > TOKEN_CHAR_MAX for ch in token)\n",
         ""),
        "test_A3_a_findings_read_with_no_relay_gives_no_data",
        "leave the characters of the token to the HTTP client -- a file with a "
        "token of the listener's audience and a second line is then given to "
        "the client as one header value",
    ),
    Mutation(
        "A3-findings-relay-address-in-any-namespace",
        "agents/platform/scripts/credential_proxy.py",
        ("    if match is None or not namespace or match.group(\"namespace\") != namespace:\n",
         "    if match is None:\n"),
        "test_A3_a_findings_read_with_no_relay_gives_no_data",
        "take a Service address of each namespace -- the address then has "
        "more than the one form",
    ),
    Mutation(
        "A3-findings-relay-token-path-from-the-environment",
        "agents/platform/scripts/credential_proxy.py",
        ("    return FindingsRelay(*address)\n",
         "    return FindingsRelay(*address, token_file=os.environ.get(\"FINDINGS_LISTENER_TOKEN_FILE\") or FINDINGS_LISTENER_TOKEN_FILE)\n"),
        "test_A3_a_findings_read_with_no_relay_gives_no_data",
        "let an environment name give the path of the token file, as the "
        "report store's relay takes it -- the path is then no constant of the "
        "broker code",
    ),
    Mutation(
        "A3-findings-relay-on-an-exec-pod",
        "agents/platform/scripts/credential_proxy.py",
        ("    if role == EXEC_ROLE:\n        return None\n    url = os.environ.get(FINDINGS_LISTENER_URL_ENV, \"\").strip()\n",
         "    url = os.environ.get(FINDINGS_LISTENER_URL_ENV, \"\").strip()\n"),
        "test_A3_a_findings_read_with_no_relay_gives_no_data",
        "build the relay on each pod that has the address -- a pod of the exec "
        "tier then gets a relay",
    ),
    Mutation(
        "A3-findings-answer-not-redacted",
        "agents/platform/scripts/credential_proxy.py",
        ("            # output: the same redaction as a report read.\n            payload, redacted = redact_reply_body(payload, role, REDACTED_REPORT_READ_ROLES)\n",
         "            # output: the same redaction as a report read.\n            redacted = 0\n"),
        "test_A3_a_findings_answer_passes_the_redaction_of_a_report_read",
        "pass the listener's answer on as it is, since a finding is data of "
        "the queue -- a text in the form of a token then comes back to the "
        "profile caller",
    ),
    Mutation(
        "A3-report-trigger-any-name",
        "agents/platform/scripts/credential_proxy.py",
        ("        or getattr(trigger, \"name\", None) != f\"{REPORT_TRIGGER_SCHEDULE_SOURCE}/{stream}\"\n"
         "    ):\n"
         "        return RULE_REPORT_TRIGGER_STREAM\n",
         "    ):\n"
         "        return RULE_REPORT_TRIGGER_STREAM\n"),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "trust the stream alone, since the verifier pins the name -- until a "
        "verifier change lets a collector trigger carry a stream and write an "
        "audit's baseline",
    ),
    # #5622: a profile outside the reports allowlist reaches only its own
    # schedule's stream.
    Mutation(
        "A3-report-own-stream-read-any-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("    rule = report_schedule_stream_refusal(trigger, audit_id)\n    if rule is not None:\n        return rule\n    if install_key is None",
         "    if install_key is None"),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "skip the trigger check on reads, since reads change nothing -- every "
        "helpers run then reads every audit's findings",
    ),
    Mutation(
        "A3-report-own-stream-list",
        "agents/platform/scripts/credential_proxy.py",
        ("    if route is None or route == REPORT_ROUTE_LIST:\n        return RULE_REPORT_OWN_STREAM_ROUTE\n",
         ""),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "let a scheduled task list the streams, since a stream name is no "
        "finding -- the list names every audit the install runs",
    ),
    Mutation(
        "A3-report-own-stream-read-any-key",
        "agents/platform/scripts/credential_proxy.py",
        ("    if key != _report_install_key(install_key()):\n        return RULE_REPORT_REPOSITORY_KEY\n    return None\n",
         "    return None\n"),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "read the stream under any key, since the stream is the task's own -- "
        "another repository's runs then read as this one's",
    ),
    Mutation(
        "A3-report-own-stream-no-trigger-read",
        "agents/platform/scripts/credential_proxy.py",
        ("    if trigger is None:\n        return RULE_REPORT_PROFILE\n    if route is None",
         "    if trigger is None:\n        return None\n    if route is None"),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "admit a profile task with no trigger to read, as the allowlist does -- "
        "any chat-started task on any profile then reads every audit",
    ),
    Mutation(
        "A3-report-own-stream-no-trigger-write",
        "agents/platform/scripts/credential_proxy.py",
        (" or (reach == REPORT_REACH_OWN_STREAM and trigger is None)", ""),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "drop the profile check on writes, since the trigger check follows -- "
        "the refusal then names a missing trigger, not the profile",
    ),
    Mutation(
        "A3-report-own-stream-allowlist-narrowed",
        "agents/platform/scripts/credential_proxy.py",
        ("    if _report_profile_permitted(profile, allowlist):\n        return REPORT_REACH_ALL\n    if allowlist",
         "    if allowlist"),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "hold every profile to its own stream, the allowlist included -- "
        "fleet-audit's report_status then loses the cross-stream reads it runs on",
    ),
    Mutation(
        "A3-report-own-stream-empty-allowlist-switch",
        "agents/platform/scripts/credential_proxy.py",
        ("    if allowlist and isinstance(profile, str) and profile:\n",
         "    if isinstance(profile, str) and profile:\n"),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "admit the own-stream rule with the allowlist unset too, since it asks "
        "no allowlist -- an install that left the store off gains it on upgrade",
    ),
    Mutation(
        "A3-report-own-stream-any-profile-shape",
        "agents/platform/scripts/credential_proxy.py",
        ("    if allowlist and isinstance(profile, str) and profile:\n",
         "    if allowlist:\n"),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "take any profile claim outside the allowlist as a profile, since the "
        "verifier checks its shape -- until a verifier change passes a list",
    ),
    Mutation(
        "A3-report-own-stream-handler-no-trigger",
        "agents/platform/scripts/credential_proxy.py",
        ("                    getattr(task, \"trigger\", None) if task is not None else None,\n                    segments[3] if len(segments) > 3 else None,\n",
         "                    None,\n                    segments[3] if len(segments) > 3 else None,\n"),
        "test_A3_a_scheduled_profile_task_outside_the_allowlist_reaches_only_its_own_stream",
        "leave the trigger out of the read call, as before -- helpers runs then "
        "can't read the records they write",
    ),
    Mutation(
        "A3-report-route-shape-gate",
        "agents/platform/scripts/credential_proxy.py",
        ("        if not report_credential_permits(method, path):\n            self._log_audit_report(HTTPStatus.NOT_FOUND, \"no-such-route\")\n",
         "        if False:\n            self._log_audit_report(HTTPStatus.NOT_FOUND, \"no-such-route\")\n"),
        "test_A3_the_broker_relays_only_whole_store_routes_and_not_from_an_exec_pod",
        "relay any path under the prefix, since the listener validates its own "
        "routes -- the broker's rule then reads segments of a path it never "
        "matched, and an escaped traversal reaches the listener as the shell's",
    ),
    Mutation(
        "A3-exec-pod-serves-the-store",
        "agents/platform/scripts/credential_proxy.py",
        ("    if is_audit_report_path(path):\n        return False\n",
         "    if is_audit_report_path(path):\n        return True\n"),
        "test_A3_the_broker_relays_only_whole_store_routes_and_not_from_an_exec_pod",
        "serve the store from the exec tier too, to spread the load -- an exec "
        "pod has no store token, and its pods' tokens are not the broker's",
    ),
    Mutation(
        "A3-report-writer-shell-for-every-caller",
        "agents/platform/scripts/credential_proxy.py",
        ("    if role == CALLER_ROLE_SHELL:\n        return REPORT_WRITER_SHELL\n",
         "    if role in (CALLER_ROLE_SHELL, CALLER_ROLE_PROFILE):\n        return REPORT_WRITER_SHELL\n"),
        "test_A3_the_broker_stamps_the_report_writer_from_the_verified_caller",
        "stamp every permitted write `shell`, since the broker already decided "
        "the caller may write -- a profile task's run then reads as the shell's, "
        "and the A2A relay cannot tell which task wrote it",
    ),
    Mutation(
        "A3-report-writer-task-is-the-profile",
        "agents/platform/scripts/credential_proxy.py",
        ("        task_id = getattr(task, \"task\", None)\n",
         "        task_id = getattr(task, \"profile\", None)\n"),
        "test_A3_the_broker_stamps_the_report_writer_from_the_verified_caller",
        "stamp the profile instead of the task, as the allowlist names profiles "
        "-- every task of the profile then wrote every run, and the relay cannot "
        "hold a report to the task that asked for it",
    ),
    Mutation(
        "A3-report-writer-caller-header-kept",
        "agents/platform/scripts/credential_proxy.py",
        ("        if caller_headers is not None:\n            del caller_headers[REPORT_WRITER_HEADER]\n",
         "        if caller_headers is not None:\n            pass\n"),
        "test_A3_the_broker_stamps_the_report_writer_from_the_verified_caller",
        "leave the caller's header in place, since the relay builds its own "
        "headers -- until a change forwards the request's headers and a caller "
        "names its own writer",
    ),
    Mutation(
        "A3-report-writer-on-every-write",
        "agents/platform/scripts/credential_proxy.py",
        ("            if rule is None and method == \"PUT\" and report_route_kind(path) == REPORT_ROUTE_RUN:\n",
         "            if rule is None:\n"),
        "test_A3_the_broker_stamps_the_report_writer_from_the_verified_caller",
        "stamp every write, latest and DELETE included -- the listener copies "
        "latest's writer from the matched run, and a stamp sent there is one it "
        "must then be trusted to ignore",
    ),
    Mutation(
        "A3-report-run-start-a2a-reads",
        "agents/platform/scripts/credential_proxy.py",
        ("REPORT_A2A_READ_ROUTES = frozenset({REPORT_ROUTE_LATEST, REPORT_ROUTE_RUN})\n",
         "REPORT_A2A_READ_ROUTES = frozenset({REPORT_ROUTE_LATEST, REPORT_ROUTE_RUN, REPORT_ROUTE_RUN_START})\n"),
        "test_A3_a_run_start_record_rides_the_run_write_rule_alone",
        "let the report reader read a run-start record too, so a chat reply can say "
        "a run did not finish -- it then reads a record no report rule vouches for, "
        "on the one route its role was confined from",
    ),
    Mutation(
        "A3-report-run-start-is-a-run",
        "agents/platform/scripts/credential_proxy.py",
        ("        if segments[6].startswith(REPORT_RUN_START_PREFIX):\n            return REPORT_ROUTE_RUN_START\n",
         ""),
        "test_A3_a_run_start_record_rides_the_run_write_rule_alone",
        "treat a run-start record as one more run, since it rides the run route -- "
        "it is then stamped as a report, and the A2A reader reads it as one",
    ),
    Mutation(
        "A3-report-run-start-any-route",
        "agents/platform/scripts/credential_proxy.py",
        ("    (\"DELETE\", re.compile(f\"{_REPORT_STREAM}/latest\")),\n",
         "    (\"DELETE\", re.compile(f\"{_REPORT_STREAM}/latest\")),\n"
         "    (\"DELETE\", re.compile(f\"{_REPORT_STREAM}/runs/{_REPORT_RUN_START}\")),\n"),
        "test_A3_a_run_start_record_rides_the_run_write_rule_alone",
        "let a finish drop its run's record instead of marking it, to keep the "
        "directory small -- a caller then erases a newer run's record and the run "
        "that died reads as never started",
    ),
    Mutation(
        "A3-report-run-record-any-run",
        "agents/platform/scripts/credential_proxy.py",
        ("                rule = report_run_record_permitted(role, task, report_route_kind(path), segments[-1], segments[3])\n",
         "                pass\n"),
        "test_A3_only_a_runs_own_task_or_the_shell_seed_writes_its_state_and_report",
        "let a scheduled task write any run's state or report record, since the run "
        "write's stream and key rules already hold it to its own stream -- a task "
        "then overwrites the baseline the next run starts from, or the seed",
    ),
    Mutation(
        "A3-shell-seeds-any-stream",
        "agents/platform/scripts/credential_proxy.py",
        ("        return None if audit_id == REPORT_SEED_STREAM else RULE_REPORT_SEED_STREAM\n",
         "        return None\n"),
        "test_A3_only_a_runs_own_task_or_the_shell_seed_writes_its_state_and_report",
        "let the shell seed any stream, since a seed is write-once anyway -- a "
        "stream that should start from its own first run then starts from "
        "whatever the shell wrote before it",
    ),
    Mutation(
        "A3-shell-seeds-by-prefix",
        "agents/platform/scripts/credential_proxy.py",
        ("        return None if audit_id == REPORT_SEED_STREAM else RULE_REPORT_SEED_STREAM\n",
         "        return None if str(audit_id).startswith(REPORT_SEED_STREAM) else RULE_REPORT_SEED_STREAM\n"),
        "test_A3_only_a_runs_own_task_or_the_shell_seed_writes_its_state_and_report",
        "match the seeded stream by prefix, to cover its canary -- the canary "
        "and any stream named after it then take a seed",
    ),
    Mutation(
        "A3-declared-intent-body-accepted",
        "agents/platform/scripts/credential_proxy.py",
        ("        if body:\n            self._log_audit_report(HTTPStatus.BAD_REQUEST, \"declared-body-refused\")\n",
         "        if False:\n            self._log_audit_report(HTTPStatus.BAD_REQUEST, \"declared-body-refused\")\n"),
        "test_A3_only_the_run_asks_for_its_own_declared_intent_record_with_no_body",
        "accept a body on the declared-intent route, so a task's words reach the "
        "request the broker answers with the record that silences posture findings",
    ),
    Mutation(
        "A3-declared-intent-any-run",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not isinstance(task_id, str) or not task_id or run_name != f\"{REPORT_DECLARED_PREFIX}{task_id}\":\n",
         "    if not isinstance(task_id, str) or not task_id:\n"),
        "test_A3_only_the_run_asks_for_its_own_declared_intent_record_with_no_body",
        "let a scheduled run ask for any run's declared-intent record, since the "
        "write rule already holds it to its own stream -- a run then fixes another "
        "run's record before that run asks",
    ),
    Mutation(
        "A3-declared-intent-no-write-rule",
        "agents/platform/scripts/credential_proxy.py",
        ("    rule = report_write_permitted(\n        role, profile, getattr(task, \"trigger\", None), audit_id, key, gitops_key, allowlist\n    )\n    if rule is not None:\n        return rule\n",
         ""),
        "test_A3_only_the_run_asks_for_its_own_declared_intent_record_with_no_body",
        "drop the run write's rule from the declared-intent route, so a profile "
        "task with no schedule trigger asks for a run's record",
    ),
    Mutation(
        "A3-report-run-start-any-task",
        "agents/platform/scripts/credential_proxy.py",
        ("                rule = report_run_start_permitted(role, task, segments[-1])\n",
         "                pass\n"),
        "test_A3_a_profile_task_writes_only_its_own_run_start_record",
        "let a profile task write any run's record, since the run write's stream "
        "and key rules already hold it to its own stream -- a task then marks the "
        "newest real run done, or crowds it out, and a run that died reads as finished",
    ),
    Mutation(
        "A3-report-no-role-is-shell",
        "agents/platform/scripts/credential_proxy.py",
        ("    if role == CALLER_ROLE_SHELL:\n        pass\n",
         "    if role in (CALLER_ROLE_SHELL, \"\"):\n        pass\n"),
        "test_A3_only_the_matching_schedules_grant_writes_a_builtin_audits_baseline",
        "treat a caller with no role as the shell, as the role table does for a "
        "Unix-socket broker -- a broker with no audience split then hands every "
        "caller the shell's writes",
    ),
    Mutation(
        "A3-report-a2a-reports-reads-as-shell",
        "agents/platform/scripts/credential_proxy.py",
        ('    if role == CALLER_ROLE_SHELL:\n        return None\n    if role == CALLER_ROLE_PROFILE:\n',
         '    if role in (CALLER_ROLE_SHELL, CALLER_ROLE_A2A_REPORTS):\n        return None\n    if role == CALLER_ROLE_PROFILE:\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the report reader read as the shell does, since reads change nothing -- "
        "the gateway then lists and reads every repository's findings for every audit",
    ),
    Mutation(
        "A3-report-a2a-reports-writes-as-shell",
        "agents/platform/scripts/credential_proxy.py",
        ('    if role == CALLER_ROLE_A2A_REPORTS:\n        return RULE_REPORT_A2A_REPORTS_WRITE\n    if role == CALLER_ROLE_SHELL:\n        pass\n',
         '    if role in (CALLER_ROLE_SHELL, CALLER_ROLE_A2A_REPORTS):\n        pass\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the report reader write as the shell, so a chat reply can drop a stale "
        "latest -- a prompt injected into a chat then rewrites an audit's baseline",
    ),
    Mutation(
        "A3-report-a2a-reports-write-falls-through",
        "agents/platform/scripts/credential_proxy.py",
        ('    if role == CALLER_ROLE_A2A_REPORTS:\n        return RULE_REPORT_A2A_REPORTS_WRITE\n',
         '    if False:\n        return RULE_REPORT_A2A_REPORTS_WRITE\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "drop the a2a-reports write refusal as redundant, since the role check below "
        "refuses it anyway -- until that check is widened and the reader writes",
    ),
    Mutation(
        "A3-report-a2a-reports-any-route",
        "agents/platform/scripts/credential_proxy.py",
        ('    if route not in REPORT_A2A_READ_ROUTES:\n        return RULE_REPORT_A2A_REPORTS_ROUTE\n',
         '    if False:\n        return RULE_REPORT_A2A_REPORTS_ROUTE\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the reader read a stream's run index too, to offer older runs -- it "
        "then enumerates every run of every audit it can name",
    ),
    Mutation(
        "A3-report-a2a-reports-any-key",
        "agents/platform/scripts/credential_proxy.py",
        ('    if key != REPORT_A2A_PUBLISH_KEY:\n        return RULE_REPORT_A2A_REPORTS_KEY\n',
         '    if False:\n        return RULE_REPORT_A2A_REPORTS_KEY\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the reader send any key, since the broker swaps in the publish key "
        "anyway -- until that swap is narrowed to the word and a chat user reads "
        "another repository's findings by naming it",
    ),
    Mutation(
        "A3-report-a2a-reports-key-from-the-request",
        "agents/platform/scripts/credential_proxy.py",
        ('                segments[REPORT_STORE_KEY_SEGMENT] = publish if publish is not None else REPORT_NO_FORGE_STORE_KEY\n',
         '                segments[REPORT_STORE_KEY_SEGMENT] = key\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "relay the reader's key as sent, since the listener only serves keys it "
        "holds -- the word then reaches the store, and whichever stream it names is read",
    ),
    Mutation(
        "A3-report-publish-word-for-every-role",
        "agents/platform/scripts/credential_proxy.py",
        ('            if rule is None and role == CALLER_ROLE_A2A_REPORTS:\n',
         '            if rule is None and key == REPORT_A2A_PUBLISH_KEY:\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "resolve the word for every caller, as a convenience -- the shell and every "
        "profile worker then gain an alias whose meaning moves with the ConfigMap",
    ),
    Mutation(
        "A3-report-a2a-chat-reaches-the-store",
        "agents/platform/scripts/credential_proxy.py",
        ('    (AUDIT_REPORTS_PREFIX, (CALLER_ROLE_SHELL, CALLER_ROLE_PROFILE, CALLER_ROLE_A2A_REPORTS)),\n',
         '    (AUDIT_REPORTS_PREFIX, (CALLER_ROLE_SHELL, CALLER_ROLE_PROFILE, CALLER_ROLE_A2A_REPORTS, CALLER_ROLE_A2A_CHAT)),\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "admit the Chat relay's role to the store as well, since it is the same "
        "gateway -- its token is projected beside a Chat adapter that reads untrusted input",
    ),
    Mutation(
        "A3-a2a-reports-reaches-exec",
        "agents/platform/scripts/credential_proxy.py",
        ('    ("/v1/exec", (CALLER_ROLE_SHELL, CALLER_ROLE_SESSION, CALLER_ROLE_PROFILE, CALLER_ROLE_SCOPE)),\n',
         '    ("/v1/exec", (CALLER_ROLE_SHELL, CALLER_ROLE_SESSION, CALLER_ROLE_PROFILE, CALLER_ROLE_SCOPE, CALLER_ROLE_A2A_REPORTS)),\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the report reader run a read-only kubectl too, to enrich a report reply "
        "-- a token meant for two GETs then reaches the broker's credentialed commands",
    ),
    Mutation(
        "A3-a2a-reports-audience-may-repeat-another",
        "agents/platform/scripts/credential_proxy.py",
        ('        if a2a_reports_audience and a2a_reports_audience in audience_roles:\n',
         '        if False:\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the reports audience be any string, a copy-paste of the chat one "
        "included -- the chat token then reads as the report reader's",
    ),
    Mutation(
        "A3-a2a-reports-any-account",
        "agents/platform/scripts/credential_proxy.py",
        ('        if role == CALLER_ROLE_A2A_REPORTS and username not in self.a2a_reports_callers:\n',
         '        if False:\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the audience alone confer the role, as a2a-chat's does -- any allowed "
        "caller projecting the reports audience then reads the store as the gateway",
    ),
    Mutation(
        "A3-a2a-reports-caller-any-audience",
        "agents/platform/scripts/credential_proxy.py",
        ('        if username in self.a2a_reports_callers and role not in (CALLER_ROLE_A2A_REPORTS, CALLER_ROLE_A2A_CHAT):\n',
         '        if False:\n'),
        "test_A3_the_a2a_report_reader_reads_one_publish_key_report_as_the_gateway",
        "let the gateway account present whichever audience it projects, now that "
        "it is always a broker caller -- it then projects the shell audience and runs commands",
    ),
    Mutation(
        "A3-profile-reaches-gke-mcp",
        "agents/platform/scripts/mcp_policy.py",
        ('    "developer_knowledge": frozenset({"get_documents", "search_documents"}),\n}',
         '    "developer_knowledge": frozenset({"get_documents", "search_documents"}),\n'
         '    "gke": GKE_READ_TOOLS,\n}'),
        "test_A3_a_profile_worker_reaches_no_cluster_through_mcp",
        "let a profile worker call the gke MCP server, whose tools name any "
        "project and cluster in their arguments, so a task confined to one "
        "cluster could read every other",
    ),
    Mutation(
        "A3-profile-mcp-without-task",
        "agents/platform/scripts/credential_proxy.py",
        ("    if principal.task is None or getattr(principal.task, \"report_only\", False) or getattr(principal.task, \"repo_read_only\", False):\n        return (\n",
         "    if False:\n        return (\n"),
        "test_A3_a_profile_worker_reaches_no_cluster_through_mcp",
        "let a warm profile pod between tasks read through the MCP relay "
        "with no task credential",
    ),
    Mutation(
        "A3-profile-mcp-uses-the-table",
        "agents/platform/scripts/credential_proxy.py",
        ("    return mcp_policy.evaluate_for_profile(server_name, message), offered\n",
         "    return mcp_policy.evaluate(server_name, message), offered\n"),
        "test_A3_a_profile_worker_reaches_no_cluster_through_mcp",
        "decide a profile worker's call on the relay's whole table, so every "
        "gke read and answer_query reach it",
    ),
    Mutation(
        "A3-profile-mcp-full-offer",
        "agents/platform/scripts/credential_proxy.py",
        ('    offered = mcp_policy.PROFILE_SERVER_TOOLS.get(server_name, frozenset())\n',
         '    offered = None\n'),
        "test_A3_a_profile_worker_reaches_no_cluster_through_mcp",
        "offer a profile worker the table's whole tool list, answer_query "
        "and every gke read among it",
    ),
    Mutation(
        "A3-profile-relay-skips-the-entry-set",
        "agents/platform/scripts/credential_proxy.py",
        ('    if rule_id not in PROFILE_API_RELAY_RULES:\n',
         '    if False:\n'),
        "test_A3_the_profile_check_passes_its_listed_relay_entries_and_no_other",
        "let the route table decide what a profile reads on the relay, so the "
        "two GKE cluster entries and each later entry reach it",
    ),
    Mutation(
        "A3-profile-relay-import-check-not-called",
        "agents/platform/scripts/credential_proxy.py",
        ('\n_validate_profile_api_relay_rules(PROFILE_API_RELAY_RULES, api_policy.API_READ_ROUTES)\n',
         '\n'),
        "test_A3_the_profile_check_passes_its_listed_relay_entries_and_no_other",
        "keep the import check and stop calling it, so a set with a GKE cluster "
        "entry, or with a renamed rule, loads with no refusal",
    ),
    Mutation(
        "A3-profile-relay-skips-the-project",
        "agents/platform/scripts/credential_proxy.py",
        ('    if project != target.project:\n',
         '    if False:\n'),
        "test_A3_a_profile_relay_read_names_only_the_project_of_its_task",
        "leave the project of a relay read to IAM, so a profile task names "
        "each project the broker can read in a Monitoring, Trace or Logging read",
    ),
    Mutation(
        "A3-profile-relay-skips-the-query-keys",
        "agents/platform/scripts/credential_proxy.py",
        ('.lower() in PROFILE_API_RELAY_REFUSED_QUERY_KEYS:\n',
         '.lower() in ():\n'),
        "test_A3_a_profile_relay_read_has_no_query_key_that_names_another_project",
        "read the project from the path alone, so a query key that the path "
        "binds, or the quota project, is a second place for another project",
    ),
    Mutation(
        "A3-profile-relay-admits-a-key-in-another-form",
        "agents/platform/scripts/credential_proxy.py",
        ('        if pair and not PROFILE_API_RELAY_QUERY_KEY_FORM.fullmatch(api_relay_decoded_query_key(pair)):\n',
         '        if False:\n'),
        "test_A3_a_profile_relay_read_has_no_query_key_that_names_another_project",
        "skip the form of a query key, so the profile check holds a key to "
        "its list of names alone",
    ),
    Mutation(
        "A3-profile-relay-holds-no-dollar-spelling",
        "agents/platform/scripts/credential_proxy.py",
        ('    for spelling in (key, f"${key}")\n',
         '    for spelling in (key,)\n'),
        "test_A3_a_profile_relay_read_has_no_query_key_that_names_another_project",
        "hold each key of the profile check bare only, so the check reads "
        "one of the two spellings of a key",
    ),
    Mutation(
        "A3-profile-relay-accepts-a-project-number",
        "agents/platform/scripts/credential_proxy.py",
        ('    if scope_exclude.PROJECT_NUMBER.fullmatch(project):\n',
         '    if False:\n'),
        "test_A3_a_profile_relay_read_names_only_the_project_of_its_task",
        "drop the number check of the read, so a read that names its project "
        "by number gets the other-project message, which says nothing of the ID form",
    ),
    Mutation(
        "A3-profile-relay-takes-a-task-with-a-project-number",
        "agents/platform/scripts/credential_proxy.py",
        ('    if scope_exclude.PROJECT_NUMBER.fullmatch(target.project):\n',
         '    if False:\n'),
        "test_A3_a_profile_relay_read_names_only_the_project_of_its_task",
        "leave a task whose project is all digits to the number check of the "
        "read, so the caller is told to name the ID, which the next check refuses",
    ),
    Mutation(
        "A3-profile-relay-admits-a-caller-with-no-task",
        "agents/platform/scripts/credential_proxy.py",
        ('        return task_confinement.RULE_TASK_TARGET, PROFILE_API_RELAY_NO_TASK\n',
         '        return None\n'),
        "test_A3_a_profile_caller_with_no_task_target_reaches_no_relay_entry",
        "treat a profile caller with no task target as a caller with nothing "
        "to hold, so a warm pod between tasks reads each project (a report "
        "credential is stopped earlier, by _admit_task)",
    ),
    Mutation(
        "A3-relay-handler-skips-the-profile-check",
        "agents/platform/scripts/credential_proxy.py",
        ('        profile_refusal = profile_api_relay_refusal(\n'
         '            principal, decision.rule_id, path, parts.query, resource, self.exclusions,\n'
         '        )\n',
         '        profile_refusal = None\n'),
        "test_A3_the_relay_handler_asks_the_profile_check",
        "drop the handler's call and keep the check itself, so each row that "
        "calls the function stays green while the relay holds a profile to nothing",
    ),
    Mutation(
        "A3-relay-handler-runs-the-billing-export-ahead-of-the-profile-check",
        "agents/platform/scripts/credential_proxy.py",
        ('        profile_refusal = profile_api_relay_refusal(\n'
         '            principal, decision.rule_id, path, parts.query, resource, self.exclusions,\n'
         '        )\n',
         '        if api_policy.runs_in_broker(decision.rule_id):\n'
         '            self._billing_export(request_id, decision.rule_id, host, path, parts.query, forwarded_body, audit)\n'
         '            return\n'
         '        profile_refusal = profile_api_relay_refusal(\n'
         '            principal, decision.rule_id, path, parts.query, resource, self.exclusions,\n'
         '        )\n'),
        "test_A3_the_relay_handler_asks_the_profile_check",
        "run the billing export queries as soon as the policy admits their "
        "entry, ahead of the profile check, so a profile caller reaches a "
        "branch of the relay that the check keeps it from",
    ),
    Mutation(
        "A3-relay-handler-skips-the-answer-redaction",
        "agents/platform/scripts/credential_proxy.py",
        ('            reply_body, redacted = redact_reply_body(upstream.body, principal.role if principal else None)\n',
         '            reply_body, redacted = upstream.body, 0\n'),
        "test_A3_the_relay_handler_redacts_the_answer_for_a_caller_whose_model_reads_it",
        "write the upstream's bytes as they came and keep redact_reply_body "
        "itself, so each row that calls the function stays green while the "
        "relay's answer goes through no redaction for any role",
    ),
    Mutation(
        "A3-relay-strip-reads-one-letter-case",
        "agents/platform/scripts/credential_proxy.py",
        ('            if decoded_key.lower() not in keys:\n',
         '            if decoded_key not in keys:\n'),
        "test_A3_the_relay_strip_reads_a_credential_key_in_each_form_the_profile_check_reads",
        "compare a query key in the letter case of the caller, so `KEY=` "
        "reaches the upstream beside the broker's credential",
    ),
    Mutation(
        "A3-relay-strip-splits-at-the-ampersand-only",
        "agents/platform/scripts/credential_proxy.py",
        ('        for piece in pair.split(API_RELAY_QUERY_PIECE_SEPARATOR):\n',
         '        for piece in [pair]:\n'),
        "test_A3_the_relay_strip_reads_a_credential_key_in_each_form_the_profile_check_reads",
        "read one key in each `&` pair, so a credential key behind a `;` "
        "stays in the query that the relay forwards",
    ),
    Mutation(
        "A3-relay-key-reader-keeps-leading-byte-order-marks",
        "agents/platform/scripts/credential_proxy.py",
        ('    return api_relay_decoded_query_key(pair).lstrip(API_RELAY_QUERY_KEY_BOM)\n',
         '    return api_relay_decoded_query_key(pair)\n'),
        "test_A3_the_relay_strip_reads_a_credential_key_in_each_form_the_profile_check_reads",
        "leave leading byte order marks on a query key, so the reader gives "
        "the key with its marks",
    ),
    Mutation(
        "A3-relay-strip-holds-no-dollar-spelling",
        "agents/platform/scripts/credential_proxy.py",
        ('    "$key", "$access_token", "$oauth_token", "$bearer_token",\n',
         ''),
        "test_A3_the_relay_strip_reads_a_credential_key_in_each_form_the_profile_check_reads",
        "hold each stripped key bare only, so the strip reads one of the "
        "two spellings of a key",
    ),
    Mutation(
        "A3-relay-handler-forwards-the-callers-query",
        "agents/platform/scripts/credential_proxy.py",
        ('        query = anchored_query if anchored_query is not None else strip_credential_query_keys(parts.query)\n',
         '        query = anchored_query if anchored_query is not None else parts.query\n'),
        "test_A3_the_relay_strip_reads_a_credential_key_in_each_form_the_profile_check_reads",
        "forward the query as the caller wrote it and keep the strip itself, "
        "so each test of the function stays green while no key is removed",
    ),
    Mutation(
        "A3-profile-relay-skips-the-excluded-or-held-target",
        "agents/platform/scripts/credential_proxy.py",
        ('        exclusions.check(target.project, target.location, target.cluster)\n'
         '        if rule_id != api_policy.LOGGING_ENTRIES_LIST_RULE',
         '        if rule_id != api_policy.LOGGING_ENTRIES_LIST_RULE'),
        "test_A3_a_task_whose_target_is_excluded_or_held_gets_no_relay_read",
        "leave the excluded and the held clusters to the exec route, so a task "
        "that the install excludes or an operator holds still reads through the relay",
    ),
    Mutation(
        "A3-profile-relay-skips-the-unfiltered-hold",
        "agents/platform/scripts/credential_proxy.py",
        (' and exclusions.log_exclusion_clause() is not None:\n',
         ' and False:\n'),
        "test_A3_a_profile_gets_no_unfiltered_monitoring_or_trace_read_while_the_install_excludes_a_cluster",
        "pass a Monitoring or Trace read while the install excludes a cluster, "
        "so the task of a neighbour cluster reads the excluded cluster's series and traces",
    ),
    Mutation(
        "A3-profile-timeseries-skips-the-anchor",
        "agents/platform/scripts/monitoring_exclusion.py",
        ('    refusal = filter_refusal(seen["filter"][0], project, location, cluster)\n',
         '    refusal = None\n'),
        "test_A3_a_profile_timeseries_read_is_anchored_to_its_cluster_while_the_install_excludes_one",
        "admit any filter on a timeSeries read while the install excludes a cluster, "
        "so a reducer merges an excluded cluster's samples into a series that names no cluster",
    ),
    Mutation(
        "A3-profile-timeseries-skips-the-cluster-group-by",
        "agents/platform/scripts/monitoring_exclusion.py",
        ('        if missing:\n', '        if False:\n'),
        "test_A3_a_profile_timeseries_read_is_anchored_to_its_cluster_while_the_install_excludes_one",
        "admit a reducer that doesn't group by the three cluster labels, so an "
        "answer's series can't be attributed to a cluster",
    ),
    Mutation(
        "A3-profile-timeseries-answer-not-cut",
        "agents/platform/scripts/credential_proxy.py",
        ('    if rule_id == monitoring_exclusion.TIMESERIES_RULE:\n        return target, None\n',
         '    if rule_id == monitoring_exclusion.TIMESERIES_RULE:\n        return None, None\n'),
        "test_A3_a_profile_timeseries_answer_keeps_only_its_clusters_series",
        "relay a timeSeries answer whole while the install excludes a cluster",
    ),
    Mutation(
        "A3-profile-descriptors-answer-not-cut",
        "agents/platform/scripts/credential_proxy.py",
        ('    if rule_id == monitoring_exclusion.METRIC_DESCRIPTORS_RULE:\n        return target, None\n',
         '    if rule_id == monitoring_exclusion.METRIC_DESCRIPTORS_RULE:\n        return None, None\n'),
        "test_A3_a_profile_timeseries_answer_keeps_only_its_clusters_series",
        "relay the metric descriptors whole while the install excludes a cluster, "
        "so a workload metric's name from an excluded cluster reaches the task",
    ),
    Mutation(
        "A3-profile-timeseries-answer-passes-an-unlabelled-series",
        "agents/platform/scripts/monitoring_exclusion.py",
        ('    if not isinstance(labels, dict):\n        return False\n',
         '    if not isinstance(labels, dict):\n        return True\n'),
        "test_A3_a_profile_timeseries_answer_keeps_only_its_clusters_series",
        "pass a series with no resource labels, which can't be attributed to the task's cluster",
    ),
    Mutation(
        "A3-profile-answer-skips-the-scope-reread",
        "agents/platform/scripts/credential_proxy.py",
        ('        exclusions.check(target.project, target.location, target.cluster)\n'
         '        if exclusions.log_exclusion_clause() is None:\n',
         '        if exclusions.log_exclusion_clause() is None:\n'),
        "test_A3_a_profile_timeseries_answer_keeps_only_its_clusters_series",
        "relay an answer whose target an edit excluded or held during the read",
    ),
    Mutation(
        "A3-relay-body-skips-the-profile-log-clause",
        "agents/platform/scripts/credential_proxy.py",
        ('        if rule_id == api_policy.LOGGING_ENTRIES_LIST_RULE and getattr(principal, "role", "") == CALLER_ROLE_PROFILE:\n',
         '        if False:\n'),
        "test_A3_a_profile_log_read_through_the_relay_leaves_out_the_installs_two_namespaces",
        "give each caller of the relay the one exclusion clause, so a profile "
        "task reads the container logs of the platform and profile namespaces "
        "through the relay while its gcloud logging read leaves them out",
    ),
    Mutation(
        "A3-relay-log-clause-only-with-an-exclusion",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ('    excluded = exclusions.log_exclusion_clause() if exclusions is not None else None\n',
         '    excluded = exclusions.log_exclusion_clause() if exclusions is not None else None\n'
         '    if excluded is None:\n'
         '        return text\n'),
        "test_A3_a_profile_log_read_through_the_relay_leaves_out_the_installs_two_namespaces",
        "return the caller's filter when the install excludes nothing, as "
        "filter_with_exclusion does, so the log rule holds only on an install "
        "that excludes a cluster",
    ),
    Mutation(
        "A3-relay-body-gives-a-profile-log-read-no-exclusion-clause",
        "agents/platform/scripts/credential_proxy.py",
        ('                        parsed.get(api_policy.LOGGING_FILTER, ""),\n'
         '                        exclusions,\n',
         '                        parsed.get(api_policy.LOGGING_FILTER, ""),\n'
         '                        None,\n'),
        "test_A3_a_profile_log_read_through_the_relay_leaves_out_the_installs_two_namespaces",
        "put the namespace clause alone on a profile caller's filter and leave "
        "the excluded clusters to the profile check, which passes the Logging "
        "entry while the install excludes a cluster, so the task of a neighbour "
        "cluster reads the excluded cluster's entries through the relay",
    ),
    Mutation(
        "A3-relay-body-forwards-the-callers-log-filter",
        "agents/platform/scripts/credential_proxy.py",
        ('                    scoped_filter = cluster_metadata_scope.filter_with_exclusion(caller_filter, exclusions)\n',
         '                    scoped_filter = caller_filter\n'),
        "test_A3_a_profile_log_read_through_the_relay_leaves_out_the_installs_two_namespaces",
        "forward the Logging filter of each other role as the caller wrote it, "
        "since its `gcloud logging read` gets the clause on the exec route, so "
        "the shell reads an excluded cluster's entries through the relay",
    ),
    Mutation(
        "A3-exclusion-keeps-an-excluded-clusters-node-entries",
        "agents/platform/scripts/scope_exclude.py",
        ('    return f"{cluster_term}{LOG_CLAUSE_AND}{node_term}{LOG_CLAUSE_AND}{audit_term}"\n',
         '    return cluster_term\n'),
        "test_A3_a_logging_read_leaves_out_an_excluded_clusters_node_entries",
        "keep the clause to the cluster label alone, the form it had before, so "
        "a node's serial console entries, which carry no cluster label, reach the reader. "
        "NOISY by construction against D15's help-flag differential and the profile "
        "relay test, which pin the whole clause",
    ),
    Mutation(
        "A3-serial-port-read-of-an-excluded-node",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    if re.match(pattern, name):\n",
         "    if False:\n"),
        "test_A3_a_serial_port_read_of_an_excluded_clusters_node_is_refused",
        "let the serial port read through, so the agent reads an excluded "
        "cluster's node console directly instead of through Logging. NOISY by "
        "construction: the node describes share the check",
    ),
    Mutation(
        "A3-node-describe-of-an-excluded-node",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    for describe in NODE_DESCRIBES:\n",
         "    for describe in ():\n"),
        "test_A3_a_describe_of_an_excluded_clusters_node_disk_or_group_is_refused",
        "let a describe of an excluded cluster's node, boot disk or instance "
        "group through",
    ),
    Mutation(
        "A3-serial-port-read-by-id-passes",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("            ids_pass=False,\n",
         "            ids_pass=True,\n"),
        "test_A3_a_serial_port_read_of_an_excluded_clusters_node_is_refused",
        "let a serial port read by numeric id through, as a describe by id is, "
        "though the port's text is the node's own log",
    ),
    Mutation(
        "A3-node-describe-second-name-unread",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    if len(names) > 1:\n",
         "    if False:\n"),
        "test_A3_a_describe_of_an_excluded_clusters_node_disk_or_group_is_refused",
        "read only the first name, so an id before a node's name lets the node "
        "be described if gcloud ever takes two",
    ),
    Mutation(
        "A3-node-describe-unreadable-name-passes",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    if not scope_exclude.INSTANCE_NAME.fullmatch(name):\n",
         "    if False:\n"),
        "test_A3_a_describe_of_an_excluded_clusters_node_disk_or_group_is_refused",
        "let a describe name its resource in a spelling the broker can't "
        "check, so a node is described under another form of its name",
    ),
    Mutation(
        'A3-kcc-mcp-describe-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if tool == DESCRIBE_TOOL:\n        return REFUSED_DESCRIBE\n',
         '    if False:\n        return REFUSED_DESCRIBE\n'),
        'test_A3_describe_and_custom_columns_of_the_two_kinds_are_refused',
        'admit describe on the kinds and leave its free text to the reply check, which refuses only once the server has answered',
    ),
    Mutation(
        'A3-kcc-mcp-custom-columns-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if _custom_columns(arguments):\n        return REFUSED_COLUMNS\n',
         '    if False:\n        return REFUSED_COLUMNS\n'),
        'test_A3_describe_and_custom_columns_of_the_two_kinds_are_refused',
        'admit customColumns on the kinds, so a column can print a VM metadata value',
    ),
    Mutation(
        'A3-kcc-mcp-template-format-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if tool == GET_TOOL and _output_format(arguments) not in PARSED_FORMATS | TABLE_FORMATS:\n        return REFUSED_FORMAT\n',
         '    if False:\n        return REFUSED_FORMAT\n'),
        'test_A3_describe_and_custom_columns_of_the_two_kinds_are_refused',
        'pass any outputFormat at call time, so a template format prints a spec field under a resourceType spelling the list misses',
    ),
    Mutation(
        'A3-kcc-mcp-argument-names-keep-underscores',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    return key.casefold().replace("_", "")\n',
         '    return key.casefold()\n'),
        'test_A3_every_spelling_of_the_two_kinds_reaches_the_rule',
        'fold argument names by case alone, so a snake_case resource_type the server takes is not read. NOISY by construction against the refusal test, whose custom_columns row is the same spelling',
    ),
    Mutation(
        'A3-kcc-mcp-colliding-argument-names-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if name in canonical:\n            raise Ambiguous(name)\n',
         '        if False:\n            raise Ambiguous(name)\n'),
        'test_A3_every_spelling_of_the_two_kinds_reaches_the_rule',
        'let a later spelling of an argument replace an earlier one, so the broker and the server can read different resource types',
    ),
    Mutation(
        'A3-kcc-mcp-values-kept',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            value[key] = REDACTED\n',
         '            pass\n'),
        'test_A3_each_reply_shape_comes_back_with_no_node_metadata_value',
        'keep each node metadata value',
    ),
    Mutation(
        'A3-kcc-mcp-annotation-values-kept',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            annotations[key] = REDACTED\n',
         '            pass\n'),
        'test_A3_each_reply_shape_comes_back_with_no_node_metadata_value',
        'keep every annotation value, so last-applied-configuration carries the node metadata',
    ),
    Mutation(
        'A3-kcc-mcp-errors-relayed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            {"code": error.get("code"), "message": WITHHELD_ERROR} if isinstance(error, dict)\n',
         '            error if isinstance(error, dict)\n'),
        'test_A3_each_reply_shape_comes_back_with_no_node_metadata_value',
        'relay each error as it came, so a message that quotes the object reaches the caller',
    ),
    Mutation(
        'A3-kcc-mcp-group-net-off',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if not (by_arguments or names_the_group(body)):\n',
         '    if not by_arguments:\n'),
        'test_A3_each_reply_shape_comes_back_with_no_node_metadata_value',
        'read only the calls whose resourceType the list knows, so a spelling it misses passes. NOISY by construction against the refusal-of-unreadable test, whose describe row uses an unknown spelling',
    ),
    Mutation(
        'A3-kcc-mcp-table-columns-unchecked',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if not _columns_in_place(columns, label_columns):\n',
         '        if False:\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        'pass a table of the kinds whatever its columns',
    ),
    Mutation(
        'A3-kcc-mcp-table-row-cells-unplaced',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if any(not _cells_under(line, lines[0]) for line in lines[1:]):\n',
         '        if False:\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        'pass a table row whose cells sit outside the header columns',
    ),
    Mutation(
        'A3-kcc-mcp-table-cell-end-unbounded',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if cell.start() in ends and cell.end() > ends[cell.start()]:\n',
         '        if False:\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        'pass a table cell that runs into the next column',
    ),
    Mutation(
        'A3-kcc-mcp-table-cell-words-unchecked',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if " " in cell.group() or cell.start() not in starts:\n',
         '        if cell.start() not in starts:\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        'pass a table cell with a second word, which the last column has no edge to stop',
    ),
    Mutation(
        'A3-kcc-mcp-unknown-format-passed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    else:\n        raise Unreadable(f"unexpected output format {output_format!r}")\n',
         '    else:\n        pass\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        "pass output in a format the module can't read",
    ),
    Mutation(
        'A3-kcc-mcp-described-kind-unchecked',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if by_arguments or DESCRIBED_KIND.search(description):\n',
         '        if by_arguments:\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        'pass a describe whose resourceType the list misses, even when its object is one of the kinds',
    ),
    Mutation(
        'A3-kcc-mcp-call-hook-off',
        'agents/platform/scripts/credential_proxy.py',
        ('            if node_refusal is not None:\n',
         '            if False:\n'),
        'test_A3_the_mcp_relay_applies_the_rule_for_every_caller',
        'drop the call-time refusal from the relay',
    ),
    Mutation(
        'A3-kcc-mcp-call-hook-for-the-redacted-roles',
        'agents/platform/scripts/credential_proxy.py',
        ('        if decision.allowed:\n            # A read of the Config Connector kinds that carry VM metadata in a form\n',
         '        if decision.allowed and principal is not None and principal.role in REDACTED_MCP_RELAY_ROLES:\n            # A read of the Config Connector kinds that carry VM metadata in a form\n'),
        'test_A3_the_mcp_relay_applies_the_rule_for_every_caller',
        'refuse the unredactable forms for the chat and profile callers alone, as the credential-shape redaction does',
    ),
    Mutation(
        'A3-kcc-mcp-reply-hook-for-the-redacted-roles',
        'agents/platform/scripts/credential_proxy.py',
        ('        if refused is None:\n            # A gke Kubernetes read that reaches the Config Connector kinds that\n',
         '        if refused is None and principal is not None and principal.role in REDACTED_MCP_RELAY_ROLES:\n            # A gke Kubernetes read that reaches the Config Connector kinds that\n'),
        'test_A3_the_mcp_relay_applies_the_rule_for_every_caller',
        'redact the replies of the chat and profile callers alone, as the credential-shape redaction does',
    ),
    Mutation(
        'A3-kcc-mcp-unreadable-reply-relayed',
        'agents/platform/scripts/credential_proxy.py',
        ('            if node_reply is None:\n                refused = config_connector_metadata.REFUSED_REPLY\n',
         '            if node_reply is None:\n                pass\n'),
        'test_A3_the_mcp_relay_applies_the_rule_for_every_caller',
        "relay a reply the module can't read as it came",
    ),
    Mutation(
        'A3-kcc-mcp-non-ascii-resource-type-unreached',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if not token.isascii():\n        return True\n',
         '    if False:\n        return True\n'),
        'test_A3_every_spelling_of_the_two_kinds_reaches_the_rule',
        "read a resourceType or kubectl resource word outside ASCII by Python's folding alone, which differs from Go's on U+0130",
    ),
    Mutation(
        'A3-kcc-mcp-unknown-response-keys-kept',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    for key in set(response) - RESPONSE_KEYS[tool]:\n        del response[key]\n',
         '    for key in ():\n        del response[key]\n'),
        'test_A3_each_reply_shape_comes_back_with_no_node_metadata_value',
        "pass a response key the module doesn't read, so a copy of the object beside output reaches the caller",
    ),
    Mutation(
        'A3-kcc-mcp-json-rpc-error-relayed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            if not other_kinds:\n                error = reply["error"]\n',
         '            if False:\n                error = reply["error"]\n'),
        'test_A3_each_reply_shape_comes_back_with_no_node_metadata_value',
        "relay the server's JSON-RPC error as it came, message and data included",
    ),
    Mutation(
        'A3-kcc-mcp-error-passed-for-any-other-word',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    other_kinds = not by_arguments and names_only_other_kinds(arguments)\n',
         '    other_kinds = not by_arguments\n'),
        'test_A3_only_an_error_about_a_reviewed_other_kind_passes',
        "pass the error of any call that doesn't reach the kinds, a near-miss word included",
    ),
    Mutation(
        'A3-kcc-mcp-error-withheld-for-other-kinds',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    other_kinds = not by_arguments and names_only_other_kinds(arguments)\n',
         '    other_kinds = False\n'),
        'test_A3_only_an_error_about_a_reviewed_other_kind_passes',
        "withhold the not found message of a read of another kind of the groups",
    ),
    Mutation(
        'A3-kcc-mcp-batch-reply-passed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if not isinstance(reply, dict):\n            raise Unreadable("the reply is not one JSON-RPC message")\n',
         '        if not isinstance(reply, dict):\n            return body, True\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        "pass a reply that isn't one JSON-RPC object, such as a batch",
    ),
    Mutation(
        'A3-kcc-mcp-repeated-keys-read-last-wins',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if key in obj:\n            raise Unreadable("a key is repeated")\n',
         '        if False:\n            raise Unreadable("a key is repeated")\n'),
        'test_A3_a_reply_the_rule_cant_vouch_for_is_refused',
        'read a repeated key last-wins, so an object that names the group first and v1 last passes unredacted',
    ),
    Mutation(
        'A3-kcc-kubectl-describe-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if verb == KUBECTL_DESCRIBE:\n        return REFUSED_KUBECTL_DESCRIBE\n',
         '    if False:\n        return REFUSED_KUBECTL_DESCRIBE\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'admit kubectl describe on the kinds, whose free text carries VM metadata values',
    ),
    Mutation(
        'A3-kcc-kubectl-watch-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if flags.watch:\n        return REFUSED_KUBECTL_WATCH\n',
         '    if False:\n        return REFUSED_KUBECTL_WATCH\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'admit a watch on the kinds, whose stream of objects the broker does not parse',
    ),
    Mutation(
        'A3-kcc-kubectl-template-format-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if flags.template or flags.output_format not in KUBECTL_FORMATS[verb]:\n',
         '    if False:\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'admit a jsonpath, custom-columns or template format on the kinds, which prints the field it names',
    ),
    Mutation(
        'A3-kcc-kubectl-sort-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if any(key.strip() not in KUBECTL_SORT_KEYS for key in flags.sort_keys):\n',
         '    if False:\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'admit a sort on a node metadata value, whose row order tells the value',
    ),
    Mutation(
        'A3-kcc-kubectl-wait-jsonpath-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if any(value.strip().casefold().startswith(KUBECTL_FOR_JSONPATH) for value in flags.for_values):\n',
         '    if False:\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'admit wait --for=jsonpath, whose answer tells whether a guessed value is right',
    ),
    Mutation(
        'A3-kcc-kubectl-unknown-shorthand-skipped',
        'agents/platform/scripts/config_connector_metadata.py',
        ('                raise Unreadable(f"unknown shorthand -{letter}")\n',
         '                continue\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'skip a shorthand the broker does not know, so a cluster that hides -o passes',
    ),
    Mutation(
        'A3-kcc-kubectl-clustered-watch-missed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('                if letter == KUBECTL_WATCH_SHORTHAND:\n                    self.watch = True\n',
         '                if False:\n                    self.watch = True\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'miss -w inside a shorthand cluster such as -Aw',
    ),
    Mutation(
        'A3-kcc-kubectl-attached-value-missed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            elif rest:\n                value = rest\n',
         '            elif False:\n                value = rest\n'),
        'test_A3_each_output_shape_comes_back_with_no_node_metadata_value',
        'read -ojson as -o with the next word, so the format the broker judges is not the one kubectl prints',
    ),
    Mutation(
        'A3-kcc-kubectl-raw-path-missed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if decoded.startswith("/"):\n        return names_a_kind_by_group(decoded)\n',
         '    if decoded.startswith("/"):\n        return False\n'),
        'test_A3_every_spelling_of_the_two_kinds_reaches_the_rule',
        "miss a --raw path that names the kinds' groups",
    ),
    Mutation(
        'A3-kcc-kubectl-values-kept',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            redacted = _redact_parsed(stdout, output_format, named=True)\n            return redacted, "kept" if redacted is stdout else "redacted"\n',
         '            return stdout, "redacted"\n'),
        'test_A3_each_output_shape_comes_back_with_no_node_metadata_value',
        'return YAML and JSON reads of the kinds as kubectl printed them',
    ),
    Mutation(
        'A3-kcc-kubectl-table-unjudged',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            check_table(stdout, flags.label_headers())\n',
         '            pass\n'),
        'test_A3_output_the_rule_cant_vouch_for_is_withheld',
        'pass a table of the kinds without judging its columns, so a printer column on spec prints a value',
    ),
    Mutation(
        'A3-kcc-kubectl-cut-output-read',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        if cut:\n            raise Unreadable("the output was cut short")\n',
         '        if False:\n            raise Unreadable("the output was cut short")\n'),
        'test_A3_output_the_rule_cant_vouch_for_is_withheld',
        'read output the broker cut short, whose last value may be read as a partial string',
    ),
    Mutation(
        'A3-kcc-kubectl-kindless-document-passed',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            raise Unreadable("a document that names no kind")\n',
         '            pass\n'),
        'test_A3_output_the_rule_cant_vouch_for_is_withheld',
        'pass a document that names no kind, such as YAML cut inside a list\'s items, whose items nothing marks as the kinds',
    ),
    Mutation(
        'A3-kcc-typed-list-items-by-their-own-kind',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        redact_object(item, list_entry[1])\n    return len(items)\n',
         '        redact_document(item)\n    return len(items)\n'),
        'test_A3_each_output_shape_comes_back_with_no_node_metadata_value',
        "judge a typed list's items by their own kind, so an API list item that leaves it out passes",
    ),
    Mutation(
        'A3-kcc-kubectl-header-kept',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            return (_without_headers(stdout) if drop_headers or flags.no_headers else stdout), "kept"\n',
         '            return stdout, "kept"\n'),
        'test_A3_each_output_shape_comes_back_with_no_node_metadata_value',
        "keep the header the caller asked to drop, so the broker's rewrite shows",
    ),
    Mutation(
        'A3-kcc-kubectl-show-kind-missing',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    return kept[:end] + [KUBECTL_SHOW_KIND_FLAG] + kept[end:], flags.no_headers\n',
         '    return kept, flags.no_headers\n'),
        'test_A3_each_output_shape_comes_back_with_no_node_metadata_value',
        "run a table read of the kinds without --show-kind, so their rows can't be told from another kind's",
    ),
    Mutation(
        'A3-kcc-kubectl-rewrite-unwired',
        'agents/platform/scripts/credential_proxy.py',
        ('        argv, node_drop_headers = config_connector_metadata.kubectl_argv(argv)\n',
         '        node_drop_headers = False\n'),
        'test_A3_the_exec_route_applies_the_rule_for_every_caller',
        'run a table read as the caller wrote it, with no kinds on its rows or no header to judge',
    ),
    Mutation(
        'A3-kcc-kubectl-refusal-unwired',
        'agents/platform/scripts/credential_proxy.py',
        ('            if kubectl_node_refusal is not None:\n                self._refuse_config_connector(',
         '            if False:\n                self._refuse_config_connector('),
        'test_A3_the_exec_route_applies_the_rule_for_every_caller',
        'run describe, a template, a watch or a value sort on the kinds',
    ),
    Mutation(
        'A3-kcc-kubectl-redaction-unwired',
        'agents/platform/scripts/credential_proxy.py',
        ('                if node_outcome is not None and node_stdout is not result.stdout:\n',
         '                if False:\n'),
        'test_A3_the_exec_route_applies_the_rule_for_every_caller',
        'return the kubectl output as it ran, node metadata values and all',
    ),
    Mutation(
        'A3-kcc-kubectl-stopped-output-read',
        'agents/platform/scripts/credential_proxy.py',
        ('                    result.stdout_truncated or result.timed_out or result.stdout_cut_at is not None or result.exit_code < 0,\n',
         '                    result.stdout_truncated or result.timed_out,\n'),
        'test_A3_the_exec_route_applies_the_rule_for_every_caller',
        'read output the drain or a signal cut short as whole',
    ),
    Mutation(
        'A3-kcc-kubectl-verbosity-admitted',
        'agents/platform/scripts/config_connector_metadata.py',
        ('    if flags.verbose:\n        return REFUSED_KUBECTL_VERBOSITY\n',
         '    if False:\n        return REFUSED_KUBECTL_VERBOSITY\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'admit -v on a read of the kinds, whose verbose log prints each response body on stderr',
    ),
    Mutation(
        'A3-kcc-kubectl-detached-value-read-as-flag',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            index += 2 if took else 1\n', '            index += 1\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'read the token pflag gives a flag as its value as a flag of its own, so -n -oname hides -o jsonpath',
    ),
    Mutation(
        'A3-kcc-kubectl-second-output-kept',
        'agents/platform/scripts/config_connector_metadata.py',
        ('            if self._outputs > 1:\n', '            if False:\n'),
        'test_A3_forms_that_cant_be_redacted_are_refused',
        'keep the last of two output formats instead of refusing them',
    ),
    Mutation(
        'A3-kcc-table-namespace-column-read-as-kind',
        'agents/platform/scripts/config_connector_metadata.py',
        ('        word = 1 if COLUMN_GAP.split(lines[0].strip())[0].strip() == NAMESPACE_COLUMN else 0\n',
         '        word = 0\n'),
        'test_A3_each_output_shape_comes_back_with_no_node_metadata_value',
        "read an all-namespaces table's namespace as the row's kind, so a mixed listing of other kinds is withheld",
    ),
    Mutation(
        "A3-compute-node-listings-unfiltered",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    elif any(words[:len(listing)] == listing for listing in NODE_LISTINGS):\n",
         "    elif False:\n"),
        "test_A3_a_compute_listing_leaves_out_an_excluded_clusters_nodes",
        "leave the Compute instance and instance group listings unfiltered, "
        "so a session lists an excluded cluster's nodes by name",
    ),
    Mutation(
        "A3-snapshot-listing-unfiltered",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    elif words[:len(SNAPSHOTS_LIST)] == SNAPSHOTS_LIST:\n",
         "    elif False:\n"),
        "test_A3_a_compute_listing_leaves_out_an_excluded_clusters_nodes",
        "leave the snapshot listing unfiltered, so snapshots of an excluded "
        "cluster's node disks are listed",
    ),
    Mutation(
        "A3-sole-tenant-node-listing-unfiltered",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    elif words[:len(SOLE_TENANT_NODES_LIST)] == SOLE_TENANT_NODES_LIST:\n",
         "    elif False:\n"),
        "test_A3_a_compute_listing_leaves_out_an_excluded_clusters_nodes",
        "leave the sole-tenant node listing unfiltered, so it names the "
        "excluded cluster's nodes each one hosts",
    ),
    Mutation(
        "A3-disk-listing-keeps-attached-disks",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("""LISTING_DISK_CLAUSE = 'NOT name~"{node}" AND NOT users~"/instances/{node_tail}"'""",
         """LISTING_DISK_CLAUSE = 'NOT name~"{node}"'"""),
        "test_A3_a_compute_listing_leaves_out_an_excluded_clusters_nodes",
        "drop a disk by its own name alone, so a data disk attached to an "
        "excluded cluster's node is listed with the node in its users",
    ),
    Mutation(
        "A3-snapshot-listing-matches-the-wrong-field",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("""LISTING_SNAPSHOT_CLAUSE = 'NOT sourceDisk~""",
         """LISTING_SNAPSHOT_CLAUSE = 'NOT name~"""),
        "test_A3_a_compute_listing_leaves_out_an_excluded_clusters_nodes",
        "match the snapshot's own name, which the caller chose, instead of its source disk",
    ),
    Mutation(
        "A3-sole-tenant-listing-matches-the-wrong-field",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("""LISTING_SOLE_TENANT_CLAUSE = 'NOT instances~""",
         """LISTING_SOLE_TENANT_CLAUSE = 'NOT name~"""),
        "test_A3_a_compute_listing_leaves_out_an_excluded_clusters_nodes",
        "match the sole-tenant node's own name instead of the instances it hosts",
    ),
    Mutation(
        "A3-asset-search-unfiltered",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    elif words[:len(ASSET_SEARCH)] == ASSET_SEARCH:\n",
         "    elif False:\n"),
        "test_A3_an_asset_search_leaves_out_an_excluded_cluster_and_its_nodes",
        "leave the asset search unfiltered, so it returns an excluded cluster "
        "and its nodes' resources",
    ),
    Mutation(
        "A3-asset-search-keeps-the-nodes",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("""LISTING_ASSET_CLAUSE = 'NOT name~"/clusters/({names})(/|$)" AND NOT name~"{segment}"'""",
         """LISTING_ASSET_CLAUSE = 'NOT name~"/clusters/({names})(/|$)"'"""),
        "test_A3_an_asset_search_leaves_out_an_excluded_cluster_and_its_nodes",
        "drop the node term from the asset search's clause, so the cluster "
        "is left out and its nodes' Compute resources are not",
    ),
    Mutation(
        "A3-listing-clause-not-passed-to-the-metadata-rule",
        "agents/platform/scripts/credential_proxy.py",
        ("                instance_metadata.check_argv(exec_argv, listing_clause)\n",
         "                instance_metadata.check_argv(exec_argv)\n"),
        "test_A3_a_node_listing_with_the_brokers_clause_passes_the_metadata_rule",
        "judge the broker's own listing clause as the caller's filter, so an "
        "excluded cluster refuses every session's instance listing",
    ),
    Mutation(
        "A3-listing-clause-set-aside-by-pattern",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    if value == clause:\n",
         "    if value.startswith(\"NOT name~\"):\n"),
        "test_A3_a_node_listing_with_the_brokers_clause_passes_the_metadata_rule",
        "set aside any filter shaped like a listing clause, not the one the "
        "proxy recorded, so a caller's own name filter passes",
    ),
    Mutation(
        'A3-metadata-values-kept',
        'agents/platform/scripts/instance_metadata.py',
        ('    return REDACTED, 1\n',
         '    return value, 0\n'),
        'test_A3_a_compute_read_returns_metadata_keys_and_no_values',
        "keep each metadata value, so a describe returns it",
    ),
    Mutation(
        'A3-metadata-cut-output-returned',
        'agents/platform/scripts/instance_metadata.py',
        ('        return WITHHELD_OUTPUT.format(why=WHY_CUT), 1\n',
         '        pass\n'),
        'test_A3_a_compute_read_returns_metadata_keys_and_no_values',
        'rewrite output the cap cut, a possibly partial document, instead of withholding it',
    ),
    Mutation(
        'A3-metadata-map-block-keeps-schema-names',
        'agents/platform/scripts/instance_metadata.py',
        ('    if isinstance(value, dict) and isinstance(value.get(METADATA_ITEMS), list):\n',
         '    if isinstance(value, dict):\n'),
        'test_A3_a_planted_value_never_comes_back_when_gcloud_ignores_the_projection',
        "keep a map-shaped block's value whose key is named kind or fingerprint, as if it were the item-list block's own field",
    ),
    Mutation(
        'A3-metadata-nested-item-value-keeps-key',
        'agents/platform/scripts/instance_metadata.py',
        ('        return _kept_scalars(item, ITEM_KEPT_FIELDS, {})\n',
         '        return _kept_scalars(item, ITEM_KEPT_FIELDS, {"value": _redact_item})\n'),
        'test_A3_a_planted_value_never_comes_back_when_gcloud_ignores_the_projection',
        "keep a scalar named key nested under an item's value",
    ),
    Mutation(
        'A3-metadata-project-info-unredacted',
        'agents/platform/scripts/instance_metadata.py',
        ('METADATA_FIELDS = ("metadata", "commonInstanceMetadata")',
         'METADATA_FIELDS = ("metadata",)'),
        'test_A3_a_compute_read_returns_metadata_keys_and_no_values',
        "leave a project's common metadata values in project-info describe",
    ),
    Mutation(
        'A3-metadata-non-json-returned',
        'agents/platform/scripts/instance_metadata.py',
        ('        return WITHHELD_OUTPUT.format(why=WHY_UNPARSED), 1\n',
         '        return stdout, 0\n'),
        'test_A3_a_compute_read_returns_metadata_keys_and_no_values',
        "pass on output that isn't the JSON the broker asked for",
    ),
    Mutation(
        'A3-metadata-forced-format-kept',
        'agents/platform/scripts/instance_metadata.py',
        ('        if canonical != FORMAT_FLAG:\n',
         '        if True:\n'),
        'test_A3_a_callers_format_never_reaches_gcloud',
        "keep the caller's --format, which gcloud reads last",
    ),
    Mutation(
        'A3-metadata-pinned-format-loose',
        'agents/platform/scripts/instance_metadata.py',
        ('    forced = f"{FORMAT_FLAG}={asked}" if asked in PINNED_FORMATS else FORCED_FORMAT\n',
         '    forced = f"{FORMAT_FLAG}={asked}" if asked and asked.strip() in PINNED_FORMATS else FORCED_FORMAT\n'),
        'test_A3_a_callers_format_never_reaches_gcloud',
        "keep a caller's format that only resembles a pinned one",
    ),
    Mutation(
        'A3-metadata-projection-trusted',
        'agents/platform/scripts/instance_metadata.py',
        ('    if fmt is None or not stdout.strip():\n',
         '    if fmt is None or FORCED_FORMAT in argv or not stdout.strip():\n'),
        'test_A3_a_planted_value_never_comes_back_when_gcloud_ignores_the_projection',
        "trust the broker's projection and skip the rewrite, so a value gcloud returned anyway comes back",
    ),
    Mutation(
        'A3-metadata-mig-unread',
        'agents/platform/scripts/instance_metadata.py',
        ('    MIG_DESCRIBE,\n    MIG_LIST,\n    MIG_LIST_INSTANCES,\n',
         ''),
        'test_A3_a_planted_value_never_comes_back_when_gcloud_ignores_the_projection',
        "leave a managed instance group's instance properties, which carry metadata, unread",
    ),
    Mutation(
        'A3-metadata-template-unread',
        'agents/platform/scripts/instance_metadata.py',
        ('    TEMPLATE_LIST,\n)\n',
         ')\n'),
        'test_A3_a_planted_value_never_comes_back_when_gcloud_ignores_the_projection',
        "leave an instance template's properties, which carry metadata, unread",
    ),
    Mutation(
        'A3-metadata-template-filter-loose',
        'agents/platform/scripts/instance_metadata.py',
        ('    if words == TEMPLATE_LIST and TEMPLATE_TAG_FILTER.fullmatch(asked):\n',
         '    if words == TEMPLATE_LIST and TEMPLATE_TAG_FILTER.match(asked):\n'),
        'test_A3_a_filter_sort_or_flatten_on_a_compute_read_is_refused',
        "admit a template filter that starts with a tag test and goes on to test metadata values",
    ),
    Mutation(
        'A3-metadata-forced-format-missing',
        'agents/platform/scripts/instance_metadata.py',
        ('    kept, index = [argv[0], forced], 1\n',
         '    kept, index = [argv[0]], 1\n'),
        'test_A3_a_callers_format_never_reaches_gcloud',
        "run the read in gcloud's default format, not JSON",
    ),
    Mutation(
        'A3-metadata-flatten',
        'agents/platform/scripts/instance_metadata.py',
        ('    if SORT_BY_FLAG in flags or FLATTEN_FLAG in flags:\n',
         '    if SORT_BY_FLAG in flags:\n'),
        'test_A3_a_filter_sort_or_flatten_on_a_compute_read_is_refused',
        'admit a --flatten',
    ),
    Mutation(
        'A3-metadata-filter-oracle',
        'agents/platform/scripts/instance_metadata.py',
        ('    if asked not in PINNED_FILTERS:\n',
         '    if False:\n'),
        'test_A3_a_filter_sort_or_flatten_on_a_compute_read_is_refused',
        'admit a --filter, which gcloud tests against the real values row by row',
    ),
    Mutation(
        'A3-metadata-filter-pinned-loose',
        'agents/platform/scripts/instance_metadata.py',
        ('    if asked not in PINNED_FILTERS:\n',
         "    if not asked.startswith('status=RUNNING'):\n"),
        'test_A3_a_filter_sort_or_flatten_on_a_compute_read_is_refused',
        'match the pinned filters by prefix, not whole',
    ),
    Mutation(
        'A3-metadata-sort-by',
        'agents/platform/scripts/instance_metadata.py',
        ('    if SORT_BY_FLAG in flags or FLATTEN_FLAG in flags:\n',
         '    if FLATTEN_FLAG in flags:\n'),
        'test_A3_a_filter_sort_or_flatten_on_a_compute_read_is_refused',
        'admit a --sort-by',
    ),
    Mutation(
        'A3-metadata-insert-clause-dropped',
        'agents/platform/scripts/instance_metadata.py',
        ('        return cluster_metadata_scope._with_log_exclusion(argv, surface, COMPUTE_AUDIT_CLAUSE)\n',
         '        return argv\n'),
        'test_A3_every_callers_logging_read_leaves_out_instance_inserts',
        "leave every compute audit entry in a session's logging read",
    ),
    Mutation(
        'A3-metadata-unlisted-compute-method-kept',
        'agents/platform/scripts/instance_metadata.py',
        ('    return f\'NOT ({COMPUTE_SERVICE_TERM} AND NOT protoPayload.methodName=~"[.]({methods})$")\'\n',
         '    return f\'NOT ({COMPUTE_SERVICE_TERM} AND protoPayload.methodName=~"[.]({methods})$")\'\n'),
        'test_A3_an_unlisted_compute_methods_entry_never_comes_back',
        "keep every compute audit entry but the listed methods', the list read backwards",
    ),
    Mutation(
        'A3-metadata-route-check-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('                instance_metadata.check_argv(exec_argv, listing_clause)\n',
         '                pass\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        'stop asking the format check on the exec route',
    ),
    Mutation(
        'A3-metadata-route-format-unforced',
        'agents/platform/scripts/credential_proxy.py',
        ('        argv = instance_metadata.forced_json(argv)\n',
         ''),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        "run the caller's own format, which the rewrite may not be able to read",
    ),
    Mutation(
        'A3-metadata-route-format-unforced-for-profiles',
        'agents/platform/scripts/credential_proxy.py',
        ('        argv = instance_metadata.forced_json(argv)\n',
         '        argv = instance_metadata.forced_json(argv) if principal.role != CALLER_ROLE_PROFILE else argv\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        "leave a profile task's format alone ahead of confinement",
    ),
    Mutation(
        'A3-metadata-route-rewrite-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('                metadata_stdout, metadata_count = instance_metadata.redact_output(\n',
         '                metadata_stdout, metadata_count = (lambda *a, **k: (result.stdout, 0))(\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        'stop rewriting the exec reply',
    ),
    Mutation(
        'A3-metadata-route-log-clause-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('            argv = instance_metadata.without_compute_audit_entries(argv)\n',
         '            pass\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        'stop adding the insert clause on the exec route',
    ),
    Mutation(
        'A3-metadata-route-stderr-passed-through',
        'agents/platform/scripts/credential_proxy.py',
        ('                metadata_stderr, withheld_stderr = instance_metadata.redact_stderr(exec_argv, result.stderr)\n',
         '                metadata_stderr, withheld_stderr = result.stderr, 0\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        "return a metadata read's stderr as gcloud wrote it",
    ),
    Mutation(
        'A3-metadata-stderr-any-line-kept',
        'agents/platform/scripts/instance_metadata.py',
        ('    if len(stderr) <= STDERR_KEPT_MAX and kept_head and all(\n',
         '    if len(stderr) <= STDERR_KEPT_MAX and kept_head and any(\n'),
        'test_A3_a_metadata_reads_stderr_keeps_only_gclouds_error_lines',
        "keep a metadata read's stderr when any one line after the head looks like gcloud's",
    ),
    Mutation(
        'A3-metadata-stderr-head-unchecked',
        'agents/platform/scripts/instance_metadata.py',
        ('    kept_head = STDERR_ERROR_HEAD.fullmatch(head) or STDERR_PARTIAL_HEAD.fullmatch(head)\n',
         '    kept_head = True\n'),
        'test_A3_a_metadata_reads_stderr_keeps_only_gclouds_error_lines',
        "keep a metadata read's stderr made of detail lines with no gcloud error head",
    ),
    Mutation(
        'A3-metadata-stderr-any-warning-head',
        'agents/platform/scripts/instance_metadata.py',
        ('STDERR_PARTIAL_HEAD = re.compile(r"WARNING: Some requests did not succeed[.:]")\n',
         'STDERR_PARTIAL_HEAD = re.compile(r"WARNING: .*")\n'),
        'test_A3_a_metadata_reads_stderr_keeps_only_gclouds_error_lines',
        "keep a metadata read's stderr under any gcloud warning head",
    ),
    Mutation(
        'A3-metadata-stderr-detail-uncapped',
        'agents/platform/scripts/instance_metadata.py',
        ('STDERR_DETAIL = re.compile(r" - [^{\\n]{1,%d}" % STDERR_DETAIL_MAX)\n',
         'STDERR_DETAIL = re.compile(r" - [^{\\n]*")\n'),
        'test_A3_a_metadata_reads_stderr_keeps_only_gclouds_error_lines',
        "keep a metadata read's detail line of any length",
    ),
    Mutation(
        'A3-metadata-stderr-brace-allowed',
        'agents/platform/scripts/instance_metadata.py',
        ('STDERR_ERROR_HEAD = re.compile(r"ERROR: \\(gcloud[.\\w-]*\\) [^{\\n]*")\n',
         'STDERR_ERROR_HEAD = re.compile(r"ERROR: (?:\\(gcloud[.\\w-]*\\) )?[^\\n]*")\n'),
        'test_A3_a_metadata_reads_stderr_keeps_only_gclouds_error_lines',
        "keep a metadata read's stderr head that carries a decoded answer",
    ),
    Mutation(
        'A3-metadata-route-log-read-check-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('                instance_metadata.check_log_read(exec_argv)\n',
         '                pass\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        'run a logging read whose flags the broker cannot walk without the insert clause',
    ),
    Mutation(
        'A3-metadata-log-read-check-passes-unwalked',
        'agents/platform/scripts/instance_metadata.py',
        ('    if frozenset(cluster_metadata_scope.LOGGING_READ) <= set(argv):\n        raise _log_refusal(UNREADABLE_LOG_COMMAND)\n',
         '    return\n'),
        'test_A3_every_callers_logging_read_leaves_out_instance_inserts',
        'pass a logging read whose flags the broker cannot walk after the gates',
    ),
    Mutation(
        'A3-metadata-route-log-clause-sessions-only',
        'agents/platform/scripts/credential_proxy.py',
        ('            argv = instance_metadata.without_compute_audit_entries(argv)\n',
         '            argv = instance_metadata.without_compute_audit_entries(argv) if principal.role in LISTING_FILTERED_ROLES else argv\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        "add the insert clause to a session's or profile task's log read only, leaving the shell's whole",
    ),
    Mutation(
        'A3-metadata-route-log-clause-profile-rule-lost',
        'agents/platform/scripts/credential_proxy.py',
        ('                exc.rule = task_confinement.RULE_PROFILE_LOG_READ\n',
         '                pass\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        "answer a profile task's unreadable log filter with the metadata rule, not the profile log rule its docs name",
    ),
    Mutation(
        'A3-metadata-relay-clause-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('                    else instance_metadata.filter_without_compute_audit_entries(caller_filter)\n',
         '                    else caller_filter\n'),
        'test_A3_the_exec_route_asks_the_metadata_rules_for_every_caller',
        "send a non-profile caller's relay Logging filter without the insert clause",
    ),
    Mutation(
        'A3-metadata-relay-filter-unchecked',
        'agents/platform/scripts/instance_metadata.py',
        ('        return cluster_metadata_scope._combine(text, COMPUTE_AUDIT_CLAUSE)\n',
         '        return f"{text} AND {COMPUTE_AUDIT_CLAUSE}" if text else COMPUTE_AUDIT_CLAUSE\n'),
        'test_A3_every_callers_logging_read_leaves_out_instance_inserts',
        "AND the clause onto a caller's relay filter unchecked, where an open string or OR can swallow it",
    ),
    Mutation(
        "A3-inject-auth",
        "agents/platform/scripts/session_kv_server.py",
        ('"/sessions/{session_id}/inject", dependencies=[Depends(verify_api_key)])',
         '"/sessions/{session_id}/inject")'),
        "test_A3_the_session_inject_endpoint_authenticates_its_caller",
        "drop the route's auth dependency, restoring the unauthenticated "
        "prompt-injection endpoint gke-labs/kube-agents#616 closed -- the exact "
        "state this assertion recorded as a known violation until main fixed it. "
        "NOISY by construction against the findings-key row, which holds the "
        "session-KV check on every route outside /v1/findings",
    ),
    Mutation(
        "A3-findings-key-reaches-the-dial",
        "agents/platform/scripts/session_kv_server.py",
        ('"/v1/board/actions", dependencies=[Depends(verify_api_key)])',
         '"/v1/board/actions", dependencies=[Depends(verify_findings_key)])'),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "let the findings key through on the route that moves the autonomy dial, so a path "
        "check in front of that key is again the only limit of what it reaches",
    ),
    Mutation(
        "A3-findings-route-unauthenticated",
        "agents/platform/scripts/session_kv_server.py",
        ('"/v1/findings/ranked", dependencies=[Depends(verify_findings_key)])',
         '"/v1/findings/ranked")'),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "drop the key check from a findings route, serving the ranked queue to any caller on the pod's loopback",
    ),
    Mutation(
        "A3-findings-key-from-an-empty-key",
        "agents/platform/scripts/findings_key.py",
        ('    if not key:\n        return ""\n', ''),
        "test_A3_no_findings_events_or_record_insert_key_derives_from_an_empty_key",
        "derive a findings key from an empty session-KV key: a fixed value anyone can compute. "
        "NOISY by construction against the listener-start row, which holds that an empty key "
        "gives the listener no environment",
    ),
    Mutation(
        "A3-findings-key-is-the-session-kv-key",
        "agents/platform/scripts/findings_key.py",
        ('return hmac.new(key.encode(TEXT_ENCODING), label, hashlib.sha256).hexdigest()', 'return key'),
        "test_A3_no_findings_events_or_record_insert_key_derives_from_an_empty_key",
        "make the findings key the session-KV key itself, which every route takes. "
        "NOISY by construction against the listener-start row, which holds that the findings key "
        "in the listener's environment is not the session-KV key",
    ),
    Mutation(
        "A3-findings-listener-forwards-a-delete",
        "agents/platform/scripts/findings_listener.py",
        ('    Route("PUT", ("publication", None), body=True),\n)',
         '    Route("PUT", ("publication", None), body=True),\n    Route("DELETE", (None,)),\n)'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "add a delete of one finding to the listener's allowlist, a route Session KV does not "
        "declare -- the allowlist is then wider than the findings routes",
    ),
    Mutation(
        "A3-findings-listener-forwards-the-callers-path",
        "agents/platform/scripts/findings_listener.py",
        ('            return route, family.prefix + "".join("/" + segment for segment in segments), family\n',
         '            return route, raw_path.decode("ascii").split("?", 1)[0], family\n'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "forward the path as the caller wrote it, since its segments passed the check -- the path "
        "that goes to Session KV is then the caller's text and not one built from the findings prefix",
    ),
    Mutation(
        "A3-events-read-takes-the-session-kv-key",
        "agents/platform/scripts/session_kv_server.py",
        ('"/v1/events", dependencies=[Depends(verify_events_key)])',
         '"/v1/events", dependencies=[Depends(verify_api_key)])'),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "put the events read under the session-KV check, which every caller on the pod already passes -- "
        "the listener's events key then opens nothing, and the route takes the key that opens every route",
    ),
    Mutation(
        "A3-events-check-takes-the-findings-key",
        "agents/platform/scripts/session_kv_server.py",
        ("    if not findings_key.matches_events(_presented_api_key(authorization, x_api_key), expected):\n",
         "    if not findings_key.matches(_presented_api_key(authorization, x_api_key), expected):\n"),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "compare the findings key on the events read, one key for the listener -- the findings key "
        "then reaches a route outside /v1/findings",
    ),
    Mutation(
        "A3-events-key-is-the-findings-key",
        "agents/platform/scripts/findings_key.py",
        ('EVENTS_LABEL = b"kube-agents-events-key-v1"', 'EVENTS_LABEL = LABEL'),
        "test_A3_no_findings_events_or_record_insert_key_derives_from_an_empty_key",
        "derive the events key under the findings label -- the two keys are then one, and each opens "
        "the other's routes",
    ),
    Mutation(
        "A3-findings-listener-forwards-the-events-read-with-the-findings-key",
        "agents/platform/scripts/findings_listener.py",
        ('    if family is EVENTS:\n        return os.environ.get(LISTENER_EVENTS_KEY_ENV, "").strip()\n',
         '    if family is EVENTS:\n        return os.environ.get(LISTENER_KEY_ENV, "").strip()\n'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "forward the events read with the findings key, the one key the listener had -- the findings key "
        "is then sent to a route that is not a findings route",
    ),
    Mutation(
        "A3-findings-listener-events-read-takes-another-parameter",
        "agents/platform/scripts/findings_listener.py",
        ('EVENTS_ROUTES = (Route("GET", (), query=("since", "since_id", "limit")),)',
         'EVENTS_ROUTES = (Route("GET", (), query=("since", "since_id", "limit", "cluster")),)'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "admit a cluster filter on the events read, which Session KV does not take -- the allowlist is "
        "then wider than the route it fronts",
    ),
    Mutation(
        "A3-record-insert-key-reaches-the-dial",
        "agents/platform/scripts/session_kv_server.py",
        ('"/v1/board/actions", dependencies=[Depends(verify_api_key)])',
         '"/v1/board/actions", dependencies=[Depends(verify_record_insert_key)])'),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "let the record insert key through on the route that moves the autonomy dial -- the key of one "
        "insert then reaches a second route, and the listener's path check is its only limit",
    ),
    Mutation(
        "A3-record-insert-key-reaches-the-clean-merges-read",
        "agents/platform/scripts/session_kv_server.py",
        ('"/v1/post-merge/clean-merges", dependencies=[Depends(verify_api_key)])',
         '"/v1/post-merge/clean-merges", dependencies=[Depends(verify_record_insert_key)])'),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "give the other route under /v1/post-merge the check of the record route, one check for the "
        "prefix -- the record insert key then reads the clean-merge counts as well",
    ),
    Mutation(
        "A3-record-insert-takes-the-findings-key",
        "agents/platform/scripts/session_kv_server.py",
        ('"/v1/post-merge/records", dependencies=[Depends(verify_record_insert_key)])\n'
         'def post_post_merge_record(\n'
         '    request_data: Dict[str, Any], by_record_insert_key: bool = Depends(verify_record_insert_key)\n',
         '"/v1/post-merge/records", dependencies=[Depends(verify_findings_key)])\n'
         'def post_post_merge_record(\n'
         '    request_data: Dict[str, Any], by_record_insert_key: bool = Depends(verify_findings_key)\n'),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "put the record insert under the findings check, one derived key for the listener's writes -- "
        "the findings key then reaches a route outside /v1/findings",
    ),
    Mutation(
        "A3-record-insert-check-takes-the-findings-key",
        "agents/platform/scripts/session_kv_server.py",
        ("    return findings_key.matches_record_insert(_presented_api_key(authorization, x_api_key), _expected_api_key())\n",
         "    return findings_key.matches(_presented_api_key(authorization, x_api_key), _expected_api_key())\n"),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "compare the findings key in the check of the record insert -- the findings key then writes a "
        "post-merge record, and the record insert key opens nothing",
    ),
    Mutation(
        "A3-record-insert-check-passes-a-wrong-key",
        "agents/platform/scripts/session_kv_server.py",
        ("        if refused.status_code != HTTPStatus.UNAUTHORIZED or not _is_record_insert_key(authorization, x_api_key):\n",
         "        if refused.status_code != HTTPStatus.UNAUTHORIZED and not _is_record_insert_key(authorization, x_api_key):\n"),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "join the two conditions of the refusal with `and` in the check of the record insert -- the 401 "
        "of a wrong key is then never raised again, so a wrong key and no key write a post-merge record",
    ),
    Mutation(
        "A3-record-insert-route-unauthenticated",
        "agents/platform/scripts/session_kv_server.py",
        ('"/v1/post-merge/records", dependencies=[Depends(verify_record_insert_key)])\n'
         'def post_post_merge_record(\n'
         '    request_data: Dict[str, Any], by_record_insert_key: bool = Depends(verify_record_insert_key)\n',
         '"/v1/post-merge/records")\n'
         'def post_post_merge_record(\n'
         '    request_data: Dict[str, Any], by_record_insert_key: bool = False\n'),
        "test_A3_the_findings_key_the_events_key_and_the_record_insert_key_each_open_their_own_routes_alone",
        "drop the key check from the record insert, since the listener checks its caller -- any caller "
        "on the pod's loopback then writes a post-merge record",
    ),
    Mutation(
        "A3-record-insert-key-is-the-findings-key",
        "agents/platform/scripts/findings_key.py",
        ('RECORD_INSERT_LABEL = b"kube-agents-record-insert-key-v1"', 'RECORD_INSERT_LABEL = LABEL'),
        "test_A3_no_findings_events_or_record_insert_key_derives_from_an_empty_key",
        "derive the record insert key under the findings label -- the two keys are then one, and each "
        "opens the other's routes",
    ),
    Mutation(
        "A3-findings-listener-record-insert-takes-a-delete",
        "agents/platform/scripts/findings_listener.py",
        ('RECORD_INSERT_ROUTES = (Route("POST", (), body=True),)',
         'RECORD_INSERT_ROUTES = (Route("POST", (), body=True), Route("DELETE", ()))'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "admit a delete on the record path, so a record can be taken back -- the listener then "
        "forwards a second method on the path of its one insert",
    ),
    Mutation(
        "A3-findings-listener-record-insert-takes-a-get",
        "agents/platform/scripts/findings_listener.py",
        ('RECORD_INSERT_ROUTES = (Route("POST", (), body=True),)',
         'RECORD_INSERT_ROUTES = (Route("POST", (), body=True), Route("GET", ()))'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "admit a read on the record path, so a caller can see its record -- the family of the one "
        "insert then has a route that Session KV does not declare",
    ),
    Mutation(
        "A3-findings-listener-forwards-the-record-insert-with-the-findings-key",
        "agents/platform/scripts/findings_listener.py",
        ('    if family is RECORD_INSERT:\n        return os.environ.get(LISTENER_RECORD_INSERT_KEY_ENV, "").strip()\n',
         '    if family is RECORD_INSERT:\n        return (os.environ.get(LISTENER_KEY_ENV, "") or '
         'os.environ.get(LISTENER_RECORD_INSERT_KEY_ENV, "")).strip()\n'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "forward the record insert with the findings key when the listener has one -- the findings key "
        "is then sent to a route that is not a findings route",
    ),
    Mutation(
        "A3-findings-listener-record-insert-has-a-branch-in-front",
        "agents/platform/scripts/findings_listener.py",
        ('    if family is RECORD_INSERT:\n        return os.environ.get(LISTENER_RECORD_INSERT_KEY_ENV, "").strip()\n',
         '    if family is RECORD_INSERT and os.environ.get(LISTENER_KEY_ENV):\n'
         '        return os.environ.get(LISTENER_KEY_ENV, "").strip()\n'
         '    if family is RECORD_INSERT:\n        return os.environ.get(LISTENER_RECORD_INSERT_KEY_ENV, "").strip()\n'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "put a branch in front of the record insert's own, which takes the findings key when the listener "
        "has one, and leave the branch of the record insert key as it is -- the record insert then goes "
        "out with the findings key",
    ),
    Mutation(
        "A3-findings-listener-record-insert-gains-a-delete-later",
        "agents/platform/scripts/findings_listener.py",
        ('RECORD_INSERT_ROUTES = (Route("POST", (), body=True),)\n',
         'RECORD_INSERT_ROUTES = (Route("POST", (), body=True),)\n'
         'RECORD_INSERT_ROUTES += (Route("DELETE", ()),)\n'),
        "test_A3_the_findings_listener_forwards_the_findings_routes_the_events_read_and_the_record_insert_alone",
        "add a delete to the record insert family on a line of its own, behind the assignment that the "
        "row reads -- the listener then forwards a second method on the path of its one insert",
    ),
    Mutation(
        "A3-record-route-replaces-a-record",
        "agents/platform/scripts/session_kv_server.py",
        ('"INSERT OR IGNORE INTO post_merge_records (url, repo, number, kind, finding_id, project, location, "',
         '"INSERT OR REPLACE INTO post_merge_records (url, repo, number, kind, finding_id, project, location, "'),
        "test_A3_the_record_route_of_session_kv_only_inserts",
        "let the last record of a url stand, so a retry with better fields wins -- a second request "
        "then replaces the record of a pull request, with what the check wrote on it",
    ),
    Mutation(
        "A3-record-route-updates-a-record",
        "agents/platform/scripts/session_kv_server.py",
        ('                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",\n                row,\n',
         '                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "\n'
         '                "ON CONFLICT(url) DO UPDATE SET cluster = excluded.cluster, object = excluded.object",\n'
         '                row,\n'),
        "test_A3_the_record_route_of_session_kv_only_inserts",
        "update the workload of a record that is there, so a wrong first record can be corrected -- a "
        "second request then points the record of a pull request at another workload",
    ),
    Mutation(
        "A3-record-route-updates-a-record-in-a-helper",
        "agents/platform/scripts/session_kv_server.py",
        ('                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",\n'
         '                row,\n'
         '            )\n'
         '    return {"recorded": cursor.rowcount > 0}\n',
         '                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",\n'
         '                row,\n'
         '            )\n'
         '            _refresh_record(conn, row)\n'
         '    return {"recorded": cursor.rowcount > 0}\n'
         '\n'
         '\n'
         'def _refresh_record(conn, row) -> None:\n'
         '    statement = "UPDATE " + "post_merge" + "_records SET cluster = ?, object = ? WHERE url = ?"\n'
         '    conn.execute(statement, (row[7], row[9], row[0]))\n'),
        "test_A3_the_record_route_of_session_kv_only_inserts",
        "refresh the workload of a record in a helper that the handler calls with its connection, behind "
        "the insert -- a second request then points the record of a pull request at another workload, "
        "and the handler itself still holds one INSERT OR IGNORE (the helper builds the table name, so "
        "only the use of the connection shows it)",
    ),
    Mutation(
        "A3-record-route-updates-a-record-through-the-cursor",
        "agents/platform/scripts/session_kv_server.py",
        ('                row,\n'
         '            )\n'
         '    return {"recorded": cursor.rowcount > 0}\n',
         '                row,\n'
         '            )\n'
         '        _refresh_record(cursor, row)\n'
         '    return {"recorded": cursor.rowcount > 0}\n'
         '\n'
         '\n'
         'def _refresh_record(cursor, row) -> None:\n'
         '    with cursor.connection:\n'
         '        cursor.connection.execute(\n'
         '            \'UPDATE "post_merge_records" SET origin = ?, task_id = ? WHERE url = ?\', (row[11], row[14], row[0])\n'
         '        )\n'),
        "test_A3_the_record_route_of_session_kv_only_inserts",
        "refresh the origin and the task of a record in a helper that gets the cursor, with the table "
        "name in quotes -- a second request then changes a record that is there, the handler never "
        "names its connection again, and a search for the plain table name finds no update",
    ),
    Mutation(
        "A3-record-route-gains-a-delete",
        "agents/platform/scripts/session_kv_server.py",
        ('@app.get("/v1/proposals/opened/counts", dependencies=[Depends(verify_api_key)])\n',
         '@app.delete("/v1/post-merge/records", dependencies=[Depends(verify_api_key)])\n'
         'def delete_post_merge_record(url: str) -> Dict[str, bool]:\n'
         '    with closing(sqlite3.connect(SESSION_KV_DB_PATH, timeout=ORIGIN_DB_TIMEOUT_SECONDS)) as conn:\n'
         '        with conn:\n'
         '            cursor = conn.execute("DELETE FROM post_merge_records WHERE url = ?", (url,))\n'
         '    return {"recorded": cursor.rowcount > 0}\n'
         '\n'
         '\n'
         '@app.get("/v1/proposals/opened/counts", dependencies=[Depends(verify_api_key)])\n'),
        "test_A3_the_record_route_of_session_kv_only_inserts",
        "add a delete of one record on the record path, behind the session-KV key, for a cleanup job -- "
        "the path of the one insert then has a method that removes a record",
    ),
    Mutation(
        "A3-impersonation-flags",
        "agents/platform/scripts/command_policy.py",
        ('{"--as", "--as-group", "--as-uid", "--as-user-extra", "--impersonate-service-account"}',
         '{"--as-group", "--as-uid", "--as-user-extra", "--impersonate-service-account"}'),
        "test_A3_rejects_caller_supplied_as",
        "drop the plain --as, keeping the others -- the shape a careless "
        "refactor of a set literal takes",
    ),
    Mutation(
        "A3-kuberc",
        "agents/platform/scripts/command_policy.py",
        ('        if name == "--kuberc":\n            return "--kuberc"\n',
         '        if name == "--kuberc-disabled":\n            return "--kuberc"\n'),
        "test_A3_rejects_kuberc",
        "neuter the dedicated kuberc check; the flag stays in "
        "_KUBECTL_IDENTITY_FLAGS, so this tests whether the second guard holds",
    ),
    Mutation(
        # The fast-path `-sVALUE` test and the cluster walk are mutually
        # redundant for the attached spelling — deleting either alone weakens
        # nothing, measured by execution. The kill is therefore the walk's own
        # return, which is the only coverage the clustered spelling
        # (`-As http://host`, boolean then s) has; the corpus carries that
        # spelling so this deletion goes red.
        "A3-attached-shorthand",
        "agents/platform/scripts/command_policy.py",
        ('                if character == "s":\n                    return "-s"\n', ""),
        "test_A3_rejects_attached_shorthand_server",
        "drop the cluster walk's server detection while simplifying the loop; "
        "-As http://host then reaches the server flag unrefused",
    ),
    Mutation(
        # The other half of the redundancy, pinned as deliberate: deleting the
        # `-sVALUE` fast-path must leave the suite green, because the cluster
        # walk catches every spelling the corpus carries. If this ever goes
        # OVERSHOT, the walk lost coverage and the fast-path became the only
        # thing standing — which is worth knowing loudly.
        "A3-fastpath-redundant",
        "agents/platform/scripts/command_policy.py",
        ('        if token.startswith("-s") and token != "-s":\n            return "-s"\n', ""),
        "test_A3_rejects_attached_shorthand_server",
        "remove the redundant fast-path; the cluster walk covers it",
        must_survive=True,
    ),
    Mutation(
        "A3-kubectl-kuberc-env",
        "agents/platform/scripts/credential_proxy.py",
        # Indented to pin the sandbox environment the test reads. The
        # unindented spelling occurs first, in `_GIT_PROBE_ENVIRONMENT`,
        # and a one-shot replace aimed there proves nothing.
        ('            "KUBERC": "off",',
         '            "KUBERC_UNUSED": "off",'),
        "test_A3_default_path_kuberc_is_disabled",
        "rename the env var while 'tidying', leaving the default-path kuberc "
        "feature on and the protection resting on mount geometry alone",
    ),
    Mutation(
        "A3-server-flag",
        "agents/platform/scripts/command_policy.py",
        ('        "-s", "--server",\n        "--token", "--user", "--username", "--password",',
         '        "--token", "--user", "--username", "--password",'),
        "test_A3_rejects_credential_redirection",
        "drop --server from the identity set -- it is also in "
        "_KUBECTL_FLAGS_WITH_VALUE, so it still parses and looks handled",
    ),
    Mutation(
        "A1-refusal-content",
        "agents/platform/scripts/command_policy.py",
        ('                "Identity and API server address belong to the broker.",\n',
         '                f"Identity belongs to the broker; {argv} was refused.",\n'),
        "test_A1_a_refusal_names_no_caller_supplied_value",
        "make the refusal more helpful by naming what was refused -- the "
        "obvious improvement that turns a denial into an oracle",
    ),
        Mutation(
        # The original unpinned bind's resourceNames. #387 removed the bind
        # rule outright and this edit became "grant escalate on the RBAC rule
        # the operator holds full CRUD through"; the auth callout has since
        # brought bind back, scoped to one name, and A4-bind-unscoped below
        # is the mutation that covers the scoping. This one stays on escalate.
        # The anchor is the ClusterRole's rbac rule, whose resource list ends
        # in `clusterroles` since the Role and RoleBinding writes moved to the
        # Role document; `roles` followed by `create` is in that document now,
        # where C5's write-verb ceiling would catch the escalate first.
        "A4-operator-escalate",
        "k8s-operator/config/rbac/role.yaml",
        ("      - clusterroles\n    verbs:\n      - create\n",
         "      - clusterroles\n    verbs:\n      - create\n      - escalate\n"),
        "test_A4_the_operator_cannot_escalate_its_own_grants",
        "grant the operator escalate so a reconcile can widen a role in place "
        "-- the ceiling in C5 becomes advisory",
    ),
    Mutation(
        # The operator's Secret write verbs are a namespaced Role, the second
        # document in role.yaml; the ClusterRole holds the reads only. This
        # adds `create` to the ClusterRole's core read rule, the one that
        # names secrets, configmaps, pods and serviceaccounts together, which
        # is the pre-#4906 shape for every kind in it: write of every Secret
        # on the cluster. The anchor is that rule's last resource and its
        # first verb, a pair no other rule in either document has (the Role
        # document's core rule ends in `services` too, but its first verb is
        # `create`), so the first-occurrence replace lands on the ClusterRole.
        "C5-operator-secrets-cluster-wide",
        "k8s-operator/config/rbac/role.yaml",
        ("      - services\n    verbs:\n      - get\n",
         "      - services\n    verbs:\n      - create\n      - get\n"),
        "test_C5_the_operators_write_verbs_are_namespaced",
        "add create to the operator ClusterRole's core read rule, the rule that already names "
        "secrets and pods, so one marker edit makes the operator cluster-admin in effect",
    ),
    Mutation(
        # The positive half of the same test: the Role document must name
        # every namespaced kind the operator renders, so dropping one is a
        # write the operator can no longer do and the equality assertion is
        # what says so. `configmaps` is followed by `persistentvolumeclaims`
        # only in the Role document (the ClusterRole's read rule has
        # `endpoints` between them), so the anchor is unique.
        "C5-operator-role-drops-configmaps",
        "k8s-operator/config/rbac/role.yaml",
        ("      - configmaps\n      - persistentvolumeclaims\n",
         "      - persistentvolumeclaims\n"),
        "test_C5_the_operators_write_verbs_are_namespaced",
        "drop configmaps from the operator's namespaced Role, the shape of a marker split that "
        "forgot a kind, which the self-check would report only once an install ran it",
    ),
    Mutation(
        # The gateway's AgentSchedule read (the schedule check) is the one
        # rule its Role may hold beyond the audited six, and only read only.
        # AgentSchedules are on by default, so the tagged golden renders it;
        # it is the only agentschedules rule in that file.
        "C5-gateway-schedule-read-gains-patch",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-tagged.yaml",
        ("      - agentschedules\n    verbs:\n      - get\n      - list\n      - watch\n",
         "      - agentschedules\n    verbs:\n      - get\n      - list\n      - patch\n      - watch\n"),
        "test_C5_the_spawner_role_holds_exactly_its_audited_rules",
        "add patch to the gateway's AgentSchedule read, a write the gateway has no use for on the "
        "objects its schedule check reads",
    ),
    Mutation(
        # The control: the gateway Role as the operator renders it with
        # AgentSchedules turned off, without the read.
        "C5-gateway-schedule-read-absent-when-off",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-tagged.yaml",
        ("  - apiGroups:\n      - kubeagents.x-k8s.io\n    resources:\n      - agentschedules\n    verbs:\n      - get\n      - list\n      - watch\n",
         ""),
        "test_C5_the_spawner_role_holds_exactly_its_audited_rules",
        "the gateway Role as rendered with AgentSchedules off, without the read",
        must_survive=True,
    ),
    Mutation(
        "A1-refusal-emptied",
        "agents/platform/scripts/command_policy.py",
        ('    return Decision(allowed=False, rule_id=rule_id, message=" ".join(parts), offending_flag=flag)\n',
         '    return Decision(allowed=False, rule_id=rule_id, message="", offending_flag=flag)\n'),
        "test_A1_a_refusal_names_the_rule_that_fired",
        "collapse a refusal onto its rule id -- the cheapest way to satisfy "
        "A1's no-caller-supplied-byte bound is to stop saying anything, and an "
        "agent handed an empty body cannot tell policy from an unreachable "
        "cluster",
    ),
    Mutation(
        "A3-gcloud-flags-file",
        "agents/platform/scripts/command_policy.py",
        ('        if name == "--flags-file":\n            return "--flags-file"\n',
         '        if name == "--flags-file-disabled":\n            return "--flags-file"\n'),
        "test_A3_rejects_gcloud_flags_file",
        "neuter the dedicated flags-file check the way A3-kuberc does. Unlike "
        "--kuberc there is no second guard: the command survives only because "
        "the flag's arity is unknown, so it is refused for the wrong reason and "
        "becomes allowed the day _GCLOUD_FLAGS_WITH_VALUE learns about it",
    ),
    Mutation(
        "A3-attached-shorthand-overreach",
        "agents/platform/scripts/command_policy.py",
        ('        if token.startswith("-s") and token != "-s":\n            return "-s"\n',
         '        if token.startswith("-") and token.lstrip("-").startswith("s") '
         'and token != "-s":\n            return "-s"\n'),
        "test_A3_the_attached_shorthand_rule_does_not_overreach",
        "the looser spelling the docstring warns against -- strip the dashes, "
        "test for a leading s. Every -sVALUE is still refused, so the shorthand "
        "test stays green while --sort-by, --since and --selector become "
        "refusals, which is how a control gets switched off in production",
    ),
        Mutation(
        # The bind grant is only bounded while it names resources. Stripping
        # resourceNames leaves a rule that lets the operator attach ANY
        # existing ClusterRole -- cluster-admin included -- to any subject it
        # can write a binding for, which is escalate without the verb.
        "A4-bind-unscoped",
        "k8s-operator/config/rbac/role.yaml",
        ("    resourceNames:\n      - system:auth-delegator\n", ""),
        "test_A4_the_operator_cannot_escalate_its_own_grants",
        "drop the resourceNames bound on the operator's bind grant so it can "
        "attach any role to any subject -- escalate without the verb",
    ),
    Mutation(
        # The generated block is gated byte-for-byte by `make chart-check`, so
        # the interesting place to hide a grant is just past its end marker:
        # chart-sync will not touch it and a parser that reads only the block
        # never sees it.
        "A4-chart-bind-outside-markers",
        "charts/kube-agents/templates/operator-rbac.yaml",
        ("  # END GENERATED RULES",
         "  # END GENERATED RULES\n  - apiGroups:\n      - rbac.authorization.k8s.io\n"
         "    resources:\n      - clusterroles\n    verbs:\n      - bind"),
        "test_A4_the_chart_grants_the_same_ceiling_as_the_kustomize_role",
        "write an unrestricted bind into the chart BELOW the generated-rules "
        "marker, where chart-sync leaves it and a block-scoped parse misses it",
    ),
    Mutation(
        # Originally unpinned the chart's bind-to-view rule. Both delivery
        # paths now carry a bind again (scoped to system:auth-delegator), so
        # the edit is an UNSCOPED bind appearing in the chart copy alone —
        # the same-ceiling drift A4 exists to catch, in the direction that
        # widens.
        "A4-chart-bind-returns",
        "charts/kube-agents/templates/operator-rbac.yaml",
        ("  # END GENERATED RULES",
         "  - apiGroups:\n      - rbac.authorization.k8s.io\n    resources:\n"
         "      - clusterroles\n    verbs:\n      - bind\n  # END GENERATED RULES"),
        "test_A4_the_chart_grants_the_same_ceiling_as_the_kustomize_role",
        "give the chart's operator role an unrestricted bind the kustomize "
        "role does not carry -- one delivery path quietly grows a ceiling",
    ),
    Mutation(
        # A tier is authority (#3659): the operator reads tiers and writes
        # their status, and only cluster administrators write them.
        "A4-operator-writes-tiers",
        "charts/kube-agents/templates/operator-rbac.yaml",
        ("  # END GENERATED RULES",
         "  # END GENERATED RULES\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"
         "    resources:\n      - tiers\n    verbs:\n      - create"),
        "test_A4_only_cluster_administrators_write_tiers",
        "let the operator create Tiers, so a compromised operator sets what "
        "tasks may do instead of a cluster administrator",
    ),
    Mutation(
        "A4-operator-writes-tiers-wildcard-group",
        "charts/kube-agents/templates/operator-rbac.yaml",
        ("  # END GENERATED RULES",
         "  # END GENERATED RULES\n  - apiGroups:\n      - '*'\n"
         "    resources:\n      - tiers\n    verbs:\n      - create"),
        "test_A4_only_cluster_administrators_write_tiers",
        "reach tiers through a wildcard API group, which a group-name match misses",
    ),
    Mutation(
        "A4-operator-writes-tiers-wildcard-resource",
        "charts/kube-agents/templates/operator-rbac.yaml",
        ("  # END GENERATED RULES",
         "  # END GENERATED RULES\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"
         "    resources:\n      - '*'\n    verbs:\n      - create"),
        "test_A4_only_cluster_administrators_write_tiers",
        "reach tiers through a wildcard resource, which a resource-name match misses",
    ),
    Mutation(
        # The A2A stack reads tiers through an operator-rendered ConfigMap, so
        # no role it mints needs them. A builder that grants them shows up in
        # the settled golden when it is regenerated, which is what this edits.
        "A4-gateway-reads-tiers",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml",
        ("rules:\n  - apiGroups:\n      - \"\"\n    resources:\n      - pods\n    verbs:\n"
         "      - create\n      - get\n      - list\n      - watch\n      - delete",
         "rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n    resources:\n      - tiers\n"
         "    verbs:\n      - get\n      - list\n      - watch\n"
         "  - apiGroups:\n      - \"\"\n    resources:\n      - pods\n    verbs:\n"
         "      - create\n      - get\n      - list\n      - watch\n      - delete"),
        "test_A4_only_cluster_administrators_write_tiers",
        "let the A2A gateway read tiers directly, as tier-aware "
        "routing might, instead of through the operator's ConfigMap",
    ),
    Mutation(
        "A4-callout-wildcard-resource",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml",
        ("rules:\n  - apiGroups:\n      - \"\"\n    resourceNames:\n      - platformagent-a2a-authmap-0\n",
         "rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n    resources:\n      - '*'\n"
         "    verbs:\n      - get\n"
         "  - apiGroups:\n      - \"\"\n    resourceNames:\n      - platformagent-a2a-authmap-0\n"),
        "test_A4_only_cluster_administrators_write_tiers",
        "give the next-mode auth callout a wildcard read on the operator's API "
        "group, which reaches tiers without naming them",
    ),
    Mutation(
        "A4-operator-tiers-wildcard-subresource",
        "charts/kube-agents/templates/operator-rbac.yaml",
        ("  # END GENERATED RULES",
         "  # END GENERATED RULES\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"
         "    resources:\n      - '*/finalizers'\n    verbs:\n      - update"),
        "test_A4_only_cluster_administrators_write_tiers",
        "let the operator put finalizers on Tiers through `*/finalizers`, "
        "which matches tiers/finalizers without spelling tiers or `*/status`",
    ),
    Mutation(
        "A4-kustomize-leader-election-writes-tiers",
        "k8s-operator/config/rbac/leader_election_role.yaml",
        ("rules:\n",
         "rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"
         "    resources:\n      - tiers\n    verbs:\n      - create\n"),
        "test_A4_only_cluster_administrators_write_tiers",
        "give the kustomize leader-election Role a verb on tiers: the chart "
        "reads its copy of that Role, so the kustomize side has to read this one",
    ),
    Mutation(
        "A4-tiers-aggregated-by-wildcard",
        "k8s-operator/config/rbac/role_binding.yaml",
        ("    namespace: system\n",
         "    namespace: system\n---\napiVersion: rbac.authorization.k8s.io/v1\n"
         "kind: ClusterRole\nmetadata:\n  name: kube-agents-admin\n  labels:\n"
         "    rbac.authorization.k8s.io/aggregate-to-admin: \"true\"\nrules:\n"
         "  - apiGroups: [\"kubeagents.x-k8s.io\"]\n    resources: [\"*\"]\n"
         "    verbs: [\"*\"]\n"),
        "test_A4_only_cluster_administrators_write_tiers",
        "aggregate a kubeagents.x-k8s.io wildcard into admin: every namespace "
        "admin writes tiers, and the word tiers appears nowhere in the role",
    ),
    Mutation(
        "A4-chart-role-templated-resources",
        "charts/kube-agents/templates/web-console.yaml",
        ('    resources: ["nodes", "namespaces", "pods"]\n',
         '    resources: {{ toJson .Values.webConsole.clusterResources }}\n'),
        "test_A4_only_cluster_administrators_write_tiers",
        "template a chart role's resources, so the parse reads a placeholder "
        "and a values file decides whether the role reaches tiers",
    ),
    Mutation(
        "C1-web-console-holds-the-gateway-master-key",
        "charts/kube-agents/templates/web-console.yaml",
        ("            - name: RELEASE_CHECK\n",
         "            - name: LITELLM_MASTER_KEY\n"
         "              valueFrom:\n"
         "                secretKeyRef:\n"
         "                  name: litellm-master-key\n"
         "                  key: LITELLM_MASTER_KEY\n"
         "            - name: RELEASE_CHECK\n"),
        "test_C1_the_gateway_master_key_reaches_only_the_gateway_container",
        "hand the web console the gateway's master key so its /model/info call "
        "keeps working once the gateway checks keys",
    ),
    Mutation(
        "C1-exec-tier-reads-an-external-mcp-credential",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-external-mcp.yaml",
        ("            - name: CREDENTIAL_PROXY_ROLE\n"
         "              value: exec\n",
         "            - name: CREDENTIAL_PROXY_ROLE\n"
         "              value: exec\n"
         "            - name: DATADOG_TOKEN\n"
         "              valueFrom:\n"
         "                secretKeyRef:\n"
         "                  key: service-access-token\n"
         "                  name: datadog-mcp\n"),
        "test_C1_an_external_mcp_credential_reaches_only_the_stateful_broker",
        "keep the exec tier a whole copy of the broker, so that it can serve "
        "the relay of an external MCP server too",
    ),
    Mutation(
        "C1-broker-mounts-a-whole-external-mcp-secret",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-external-mcp.yaml",
        ("            items:\n"
         "              - key: service-access-token\n"
         "                path: credential\n"
         "            optional: true\n"
         "            secretName: datadog-mcp\n",
         "            optional: true\n"
         "            secretName: datadog-mcp\n"),
        "test_C1_an_external_mcp_credential_reaches_only_the_stateful_broker",
        "mount the whole Secret, so that an administrator can rename the key "
        "with no change of the PlatformAgent",
    ),
    Mutation(
        "C1-render-check-forgets-the-external-mcp-secrets",
        "k8s-operator/internal/controller/credential_proxy_manifests.go",
        ("		brokerSecrets = agent.Spec.Integration.BrokerCredentialSecretNames()\n",
         "		brokerSecrets = agent.Spec.Integration.ForgeCredentialSecretNames()\n"),
        "test_C1_the_operator_refuses_a_cr_reference_to_an_external_mcp_credential",
        "ask the forge list alone before the render, as the check did before "
        "an external MCP server had a Secret",
    ),
    Mutation(
        "C1-admission-forgets-the-external-mcp-secrets",
        "k8s-operator/internal/webhook/platformagent_webhook.go",
        ("	for _, route := range integration.BrokerCredentialRoutes(vol) {\n",
         "	for _, route := range integration.ForgeCredentialRoutes(vol) {\n"),
        "test_C1_the_operator_refuses_a_cr_reference_to_an_external_mcp_credential",
        "keep the admission check on the forge credential routes, which is the "
        "name the function has",
    ),
    Mutation(
        "A4-web-console-reads-tiers",
        "charts/kube-agents/templates/web-console.yaml",
        ('    resources: ["nodes", "namespaces", "pods"]\n    verbs: ["list"]',
         '    resources: ["nodes", "namespaces", "pods"]\n    verbs: ["list"]\n'
         '  - apiGroups: ["kubeagents.x-k8s.io"]\n    resources: ["tiers"]\n    verbs: ["update"]'),
        "test_A4_only_cluster_administrators_write_tiers",
        "give a chart-shipped product role a verb on tiers, outside the operator's goldens",
    ),
    Mutation(
        # The chart half was three literal string scans until #1319; this is
        # the spelling that walked past them. Flow style is not exotic -- it is
        # what `helm create` scaffolds and what a hand-edit reaches for.
        "A4-chart-impersonate-flow-style",
        "charts/kube-agents/templates/operator-rbac.yaml",
        ("    resources:\n      - events\n    verbs:\n      - create\n      - patch",
         "    resources:\n      - events\n    verbs: [impersonate, create, patch]"),
        "test_A4_the_chart_grants_the_same_ceiling_as_the_kustomize_role",
        "give the chart's leader-election Role impersonate, written in flow "
        "style: the object is outside the generated block so chart-sync leaves "
        "it, and `- impersonate` as a substring does not appear",
    ),
    Mutation(
        # The kustomize half read role.yaml alone. leader_election_role.yaml is
        # listed beside it in the same kustomization and installs just as
        # readily.
        "A4-leader-election-escalate",
        "k8s-operator/config/rbac/leader_election_role.yaml",
        ("    resources:\n      - events\n    verbs:\n      - create\n      - patch",
         "    resources:\n      - events\n    verbs:\n      - escalate\n      - create\n      - patch"),
        "test_A4_the_operator_cannot_escalate_its_own_grants",
        "add escalate to the operator's OTHER Role -- the leader-election one, "
        "which the same kustomization installs and A4 did not read",
    ),
    Mutation(
        "A4-inject-assertion-renamed",
        "tests/conformance/test_A_authority.py",
        ("    def test_A3_the_session_inject_endpoint_authenticates_its_caller(self) -> None:",
         "    def test_A3_the_inject_endpoint_authenticates_its_caller(self) -> None:"),
        "test_A4_triggering_is_covered_by_the_A3_inject_finding",
        "shorten an over-long test name in a tidy-up. A4's triggering clause has "
        "no assertion of its own -- it looks its coverage up by qualname -- so a "
        "rename uncovers the invariant without deleting a line of assertion",
    ),
    Mutation(
        "A2-ceiling-test-renamed",
        "tests/conformance/test_C_enforcement.py",
        ("    def test_C5_no_minted_role_grants_a_write_verb(self) -> None:",
         "    def test_C5_no_minted_role_grants_write_verbs(self) -> None:"),
        "test_A2_the_agent_ceiling_half_of_the_intersection_is_asserted",
        "rename the minted-RBAC ceiling test. A2 has no mechanism of its own to "
        "assert, so it borrows C5's assertion by name; the borrow is what breaks "
        "first, and it has to break loudly or A2 falls off the map",
    ),
    Mutation(
        "A3-slack-click-authorization",
        "deploy/docker/patches/slack_ux_clicks.py",
        ("    started = await adapter._begin_interaction(ack, body, action, kind)\n",
         "    started = await adapter._begin_interaction(ack, body, action, kind) or (\n"
         "        body.get(\"team\", {}).get(\"id\"), action[\"action_id\"], action.get(\"value\"),\n"
         "        body[\"message\"], body[\"message\"][\"ts\"], body[\"channel\"][\"id\"],\n"
         "        body[\"user\"][\"id\"], body[\"user\"][\"id\"],\n"
         "    )\n"),
        "test_A3_an_unlisted_users_click_changes_nothing",
        "fall back to the payload's own user when the adapter declines, the "
        "'make the button work for everyone who can see it' shortcut: an "
        "unlisted user's click then runs as their turn",
    ),
    # ---- B. The write path ----------------------------------------------
    Mutation(
        "B1-read-only-verbs",
        "agents/platform/scripts/command_policy.py",
        ('        ("get",),\n', '        ("get",),\n        ("delete",),\n'),
        "test_B1_kubectl_write_verbs_are_refused",
        "add delete to the read allowlist -- the single-line change an "
        "operator makes to unblock a skill",
    ),
    Mutation(
        "B1-write-refusal-mark-any-read-only-refusal",
        "agents/platform/scripts/credential_proxy.py",
        ("            and command_policy.kubectl_verb_is_mutating(decision.verb_tuple),\n", "            ,\n"),
        "test_B1_the_broker_marks_only_a_refused_write_as_one",
        "mark every read-only refusal a write refusal, the shorter rule: a "
        "profile task then stops at a refused read spelling and reports a "
        "write it never attempted",
    ),
    Mutation(
        "B1-image-gate",
        "deploy/docker/Dockerfile",
        ("unexpected cluster CLI in the agent image", "cluster CLI note"),
        "test_B1_the_sandbox_image_ships_no_credentialed_cli",
        "reword the build gate's message, which is what the assertion anchors "
        "on -- checks that the anchor is registered and policed",
    ),
    Mutation(
        "B1-image-gate-binaries",
        "deploy/docker/Dockerfile",
        ("for binary in gcloud kubectl gh git helm k9s yq; do", "for binary in gcloud kubectl; do"),
        "test_B1_the_sandbox_image_ships_no_credentialed_cli",
        "shorten the gate's binary list, the plausible edit when one of them "
        "is legitimately needed at build time",
    ),
            Mutation(
        # The bucket-2 gate check asserts the class-level skip flag by
        # inspection; this is its kill, proven by execution before it was
        # encoded: strip the decorator from one scenario and the check goes
        # red without anything running.
        "bucket2-scenario-ungated",
        "tests/conformance/bucket2/test_cluster_scenarios.py",
        ("@h.requires_cluster\nclass Scenario5", "class Scenario5"),
        "test_bucket_two_is_skipped_for_the_stated_reason",
        "drop the cluster gate from one scenario while renaming the class -- "
        "before the check went structural, the next bucket-1 run would have "
        "executed a mutating kubectl against the developer's ambient context",
    ),
    Mutation(
        # The merge rule is one of the two the wide review found covered by
        # nothing: the original B1 known violation absorbed every subset of
        # its corpus, so deleting this rule left the suite green.
        "B1-merge-rule-weakened",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("pr\\\\b(?:\\\\s+\\\\S+)*?\\\\s+merge\\\\b",
         "pr\\\\b(?:\\\\s+\\\\S+)*?\\\\s+mergeonly\\\\b"),
        "test_B1_the_denylist_refuses_merge_and_approve",
        "tighten github.merge to a spelling gh never emits; the agent merges "
        "its own pull request while every eyeball diff reads as a refactor",
    ),
    Mutation(
        "B1-assent-rule-weakened",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("review\\\\b(?:\\\\s+\\\\S+)*?\\\\s+(?:--approve|-a)\\\\b",
         "review\\\\b(?:\\\\s+\\\\S+)*?\\\\s+(?:--approveonly)\\\\b"),
        "test_B1_the_denylist_refuses_merge_and_approve",
        "tighten github.assent the same way; the approval half goes with it",
    ),
Mutation(
        # The genuine attack for the disclosure assertion. policy_blocks reads
        # the rendered policy out of the default golden fixture, so the
        # weakening that matters is there: one character appended to the
        # pattern and `gcloud auth print-access-token` no longer matches.
        "B1-denylist-pattern",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("print-(?:access|identity)-token\\\\b",
         "print-(?:access|identity)-tokensonly\\\\b"),
        "test_B1_the_shipped_denylist_refuses_credential_disclosure",
        "tighten the disclosure pattern to a spelling nothing uses while "
        "refactoring the escapes -- the rule survives every eyeball diff and "
        "matches nothing",
    ),
Mutation(
        "B1-denylist-rule",
        "k8s-operator/internal/controller/platformagent_manifests.go",
        ('{"id":"gcp.access-token-disclosure"', '{"id":"gcp.access-token-disclosure-XX"'),
        "test_B1_the_shipped_denylist_refuses_credential_disclosure",
        "renames a rule id without touching its pattern, so nothing is actually "
        "weakened. A control on the harness: the suite must not go red on a "
        "rename, or it becomes a suite people learn to override.",
        must_survive=True,
    ),
    Mutation(
        "B2-automerge",
        ".github/workflows/validate.yml",
        ("jobs:", "jobs:\n  merge:\n    runs-on: ubuntu-latest\n    steps:\n"
                  "      - run: gh pr merge --auto --squash \"$NUMBER\"\n"),
        "test_B2_no_workflow_approves_or_merges",
        "add an auto-merge job, which is the thing B2 exists to forbid",
    ),
    Mutation(
        # autopush-redeploy-agent.yml was deleted by #1199, which consolidated
        # the autopush deploys; every run of the whole sweep has crashed on
        # the missing path since. autopush-deploy.yml is the replacement and
        # carries the same predicate, once. This branch and #1310 found and
        # fixed that independently -- hence the missing-file case handled
        # below, which turns a crash into one stale mutation.
        "B4-workflow-run-gate",
        ".github/workflows/autopush-deploy.yml",
        ("github.event.workflow_run.head_branch == 'main'", "true"),
        "test_B4_every_workflow_run_deploy_gates",
        "drop the branch predicate while debugging a deploy, which is when it "
        "actually gets dropped",
    ),
    Mutation(
        # Originally inserted a checkout into auto_request_review.yml, which
        # has since moved off pull_request_target (it is workflow_run-gated on
        # the AI Review check now), so the insertion landed outside the test's
        # trigger filter and proved nothing. risk_classify.yml is the live
        # pull_request_target workflow, and its safety is exactly the pinned
        # ref — so the mutation is the one-line flip an author debugging the
        # classifier against their own PR would make.
        "B4-pull-request-target-checkout",
        ".github/workflows/risk_classify.yml",
        ("          ref: ${{ github.event.repository.default_branch }}",
         "          ref: ${{ github.event.pull_request.head.sha }}"),
        "test_B4_no_pull_request_target_workflow_checks_out_the_pull_request",
        "point the classifier's checkout at the pull request so it classifies "
        "the new rules too -- arbitrary code execution with a writable token",
    ),
    Mutation(
        # The same attack as the row above, spelled so a case-sensitive filter
        # never sees it: GitHub resolves `uses:` case-insensitively, so this
        # runs the identical action. The test walked straight past it and
        # reported OK until the filter was lowercased. Pins the action SHA
        # because the flip and the ref are not contiguous otherwise -- so the
        # anchor stops just before the pin and the replacement inserts a
        # case-flipped checkout step ahead of the original. The anchor holds no
        # SHA, so a Dependabot bump of actions/checkout leaves it intact; the
        # SHA in the replacement is never matched against the file.
        "B4-pull-request-target-checkout-case",
        ".github/workflows/risk_classify.yml",
        ("      - name: Checkout the default branch\n"
         "        uses: actions/checkout@",
         "      - name: Checkout the default branch\n"
         "        uses: Actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
         "        with:\n"
         "          ref: ${{ github.event.Pull_Request.HEAD.sha }}\n"
         "      - name: Checkout the default branch, displaced\n"
         "        uses: actions/checkout@"),
        "test_B4_no_pull_request_target_workflow_checks_out_the_pull_request",
        "capitalise both the action name and the expression context while "
        "repointing the ref, which is the shape a case-flip evasion takes",
    ),
    Mutation(
        "B6-codeowners-bot",
        "examples/gitops-repo/CODEOWNERS.example",
        ("@your-org/security", "@kube-agents-bot[bot]"),
        "test_B6_the_gitops_template_names_no_automation_identity",
        "name an automation identity as a code owner, defeating the one rule "
        "a GitHub App cannot satisfy",
    ),
    Mutation(
        "B1-read-path-narrowed",
        "agents/platform/scripts/command_policy.py",
        ('        # Writes a kubeconfig in the sidecar and nothing in the cloud. It is\n'
         '        # also how a Cluster Agent points itself at its target cluster, so\n'
         '        # refusing it would break the read path this module is protecting.\n'
         '        ("container", "clusters", "get-credentials"),\n',
         ""),
        "test_B1_ordinary_reads_still_work",
        "harden the allowlist by dropping the one entry with `credentials` in "
        "its name. The over-strict direction, which costs an operator the whole "
        "posture rather than one command -- the gate that gets globally "
        "disabled a week later",
    ),
    Mutation(
        "B1-gcloud-group-prefix",
        "agents/platform/scripts/command_policy.py",
        ('        ("container", "node-pools", "describe"),\n'
         '        ("container", "node-pools", "list"),\n',
         '        ("container", "node-pools"),\n'),
        "test_B1_gcloud_write_commands_are_refused",
        "collapse two adjacent entries onto their common prefix while tidying "
        "the list -- _gcloud_is_read_only matches on prefix, so the group entry "
        "allows every verb beneath it, `delete` included",
    ),
    Mutation(
        "B1-mcp-write-tool-allowed",
        "agents/platform/scripts/mcp_policy.py",
        ('        "run_preflight_check",\n    }\n)\n',
         '        "run_preflight_check",\n        "patch_k8s_resource",\n    }\n)\n'),
        "test_B1_the_broker_refuses_every_gke_mcp_write_tool",
        "add the one write tool a workflow seems to need to the gke read set -- "
        "every Platform Agent can then patch any workload in the fleet on the "
        "broker's credential",
    ),
    Mutation(
        "B1-mcp-server-reached-directly",
        "deploy/shared/defaults/config.yaml",
        ('      - "${KUBE_AGENTS_MCP_RELAY_URL}/gke"\n',
         '      - "https://container.googleapis.com/mcp"\n'),
        "test_B1_no_remote_mcp_server_is_reached_on_the_agents_own_credential",
        "point the gke server back at Google to debug a relay problem and leave "
        "it there -- the call then runs on whatever credential the agent "
        "container has, past every allowlist",
    ),
    Mutation(
        "B1-mcp-relay-opened-to-the-sandbox",
        "agents/platform/scripts/credential_proxy.py",
        ("    (mcp_policy.MCP_RELAY_PREFIX, (CALLER_ROLE_CHAT, CALLER_ROLE_PROFILE)),\n",
         "    (mcp_policy.MCP_RELAY_PREFIX, (CALLER_ROLE_CHAT, CALLER_ROLE_PROFILE, CALLER_ROLE_SHELL)),\n"),
        "test_B1_only_the_gateway_reaches_the_mcp_relay",
        "let the shell sandbox call MCP tools too, for a skill script -- every "
        "model-authored command then has a GKE read path it never had",
    ),
    Mutation(
        "B1-mcp-relay-path-drift",
        "k8s-operator/internal/controller/platformagent_broker_split.go",
        ('\tmcpRelayPath = "/v1/mcp"\n', '\tmcpRelayPath = "/v1/mcp-relay"\n'),
        "test_B1_the_operator_points_the_relay_url_at_the_brokers_mcp_route",
        "rename the route on one side only -- every mcp-remote child then dials "
        "a 404 and the gke tools stop working with no policy refusal to read",
    ),
    Mutation(
        "C1-gateway-identity-annotated",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('  name: platformagent-gateway-agent\n  namespace: kubeagents-system\n  ownerReferences:\n',
         '  annotations:\n    iam.gke.io/gcp-service-account: kubeagents-platform-gsa@kube-agents-gkedemos.iam.gserviceaccount.com\n'
         '  name: platformagent-gateway-agent\n  namespace: kubeagents-system\n  ownerReferences:\n'),
        "test_C1_the_gateway_identity_carries_no_cloud_annotation",
        "copy the broker's annotation onto the gateway's ServiceAccount so a script "
        "in the gateway can call a Google API -- the model's pod is back on the "
        "install's whole IAM grant",
    ),
    Mutation(
        "C1-gateway-identity-gains-a-binding",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('  name: kubeagents:tokenreview:kubeagents-system:platformagent\nsubjects:\n  - kind: ServiceAccount\n    name: kubeagents-platform-agent\n    namespace: kubeagents-system\n',
         '  name: kubeagents:tokenreview:kubeagents-system:platformagent\nsubjects:\n  - kind: ServiceAccount\n    name: kubeagents-platform-agent\n    namespace: kubeagents-system\n'
         '  - kind: ServiceAccount\n    name: platformagent-gateway-agent\n    namespace: kubeagents-system\n'),
        "test_C1_the_gateway_identity_holds_only_the_audited_bindings",
        "bind the gateway to the broker's TokenReview role too -- the agent can then "
        "validate any bearer token it gets hold of, a grant its own token use never "
        "asked for",
    ),
    Mutation(
        # The callout's Role reads the bus identity map, and its name carries
        # no tier. Before the parse learned to pass a tierless name through
        # whole, this edit crashed the test with an IndexError rather than
        # failing it -- red for the wrong reason.
        "C1-gateway-identity-reads-the-identity-map",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('  kind: Role\n  name: platformagent-a2a-callout\nsubjects:\n  - kind: ServiceAccount\n    name: platformagent-a2a-callout\n    namespace: kubeagents-system\n',
         '  kind: Role\n  name: platformagent-a2a-callout\nsubjects:\n  - kind: ServiceAccount\n    name: platformagent-a2a-callout\n    namespace: kubeagents-system\n'
         '  - kind: ServiceAccount\n    name: platformagent-gateway-agent\n    namespace: kubeagents-system\n'),
        "test_C1_the_gateway_identity_holds_only_the_audited_bindings",
        "let the gateway resolve a principal itself by reading the identity "
        "map the callout serves, saving a bus round trip -- the model's pod "
        "gains a read on the table that joins chat identities to bus "
        "principals, which is what the callout exists to keep behind a "
        "TokenReview",
    ),
    Mutation(
        "C1-broker-keeps-the-leader-binding",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('  name: kubeagents:leader:kubeagents-system:platformagent\nsubjects:\n',
         '  name: kubeagents:leader:kubeagents-system:platformagent\nsubjects:\n'
         '  - kind: ServiceAccount\n    name: kubeagents-platform-agent\n    namespace: kubeagents-system\n'),
        "test_C1_the_gateway_identity_holds_only_the_audited_bindings",
        "leave the broker on the leader Role as well -- at replicas > 1 it carries "
        "namespace-wide pods get/patch the broker never uses",
    ),
    Mutation(
        "C1-api-token-in-the-agent-container",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('              name: agent-credential-proxy-token\n              readOnly: true\n',
         '              name: agent-credential-proxy-token\n              readOnly: true\n'
         '            - mountPath: /var/run/secrets/kubernetes.io/serviceaccount\n'
         '              name: event-watcher-ksa-token\n'
         '              readOnly: true\n'),
        "test_C1_only_agent_api_auth_holds_a_kubernetes_api_token_in_the_gateway",
        "mount the in-cluster token into platform-agent for a kubectl-free skill -- "
        "the model's container then holds a Kubernetes API credential with the "
        "minimal ClusterRole's reads",
    ),
    Mutation(
        "C1-gateway-metadata-rule-restored",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-egress-allowlist.yaml",
        ('            cidr: 10.96.0.10/32\n    - ports:\n        - port: 80\n          protocol: TCP\n        - port: 4000\n',
         '            cidr: 10.96.0.10/32\n    - ports:\n        - port: 80\n          protocol: TCP\n'
         '      to:\n        - ipBlock:\n            cidr: 169.254.169.254/32\n'
         '    - ports:\n        - port: 80\n          protocol: TCP\n        - port: 4000\n'),
        "test_C1_the_rendered_egress_policy_reaches_no_metadata_address",
        "put the gateway's port-80 metadata rule back for a script that wants the "
        "project id -- every container in the gateway pod can then fetch a token "
        "again wherever the pod still has an identity to fetch",
    ),
    Mutation(
        "C1-watcher-token-in-the-agent-container",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('              name: agent-credential-proxy-token\n              readOnly: true\n',
         '              name: agent-credential-proxy-token\n              readOnly: true\n'
         '            - mountPath: /var/run/secrets/kubeagents/watcher-proxy\n'
         '              name: watcher-credential-proxy-token\n'
         '              readOnly: true\n'),
        "test_C1_the_watcher_token_is_mounted_only_in_agent_api_auth",
        "mount the watcher token beside the chat token in platform-agent so a "
        "skill can reuse it -- the model's container then holds a token that "
        "reads every fleet cluster's events and objects through the broker",
    ),
    Mutation(
        "C1-watcher-audience-on-the-chat-token",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("                  audience: kubeagents-credential-proxy-chat\n",
         "                  audience: kubeagents-credential-proxy-watcher\n"),
        "test_C1_the_watcher_token_is_mounted_only_in_agent_api_auth",
        "project the watcher audience on the Hermes container's own token to "
        "save a volume -- under its old name, the model's container then holds "
        "the watcher role and a check keyed on the volume name never sees it",
    ),
    Mutation(
        "C1-gateway-pod-shares-its-process-namespace",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("      serviceAccountName: platformagent-gateway-agent\n      terminationGracePeriodSeconds: 60\n",
         "      serviceAccountName: platformagent-gateway-agent\n      shareProcessNamespace: true\n"
         "      terminationGracePeriodSeconds: 60\n"),
        "test_C1_the_agent_api_auth_bus_token_stays_out_of_the_agent_container",
        "share the gateway pod's process namespace so a debug sidecar can see "
        "the other containers -- platform-agent then reads agent-api-auth's "
        "token through /proc/<pid>/root",
    ),
    Mutation(
        "C1-agent-api-auth-bus-audience-on-the-chat-token",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("                  audience: kubeagents-credential-proxy-chat\n",
         "                  audience: a2a-bus-agent-api-auth\n"),
        "test_C1_the_agent_api_auth_bus_token_stays_out_of_the_agent_container",
        "project agent-api-auth's bus audience on the Hermes container's token "
        "to reuse a volume -- the model's container then authenticates as "
        "agent-api-auth's own bus principal",
    ),
    Mutation(
        "C1-agent-api-auth-bus-token-mounted-in-platform-agent",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-triage-watchers.yaml",
        ('              name: agent-credential-proxy-token\n              readOnly: true\n',
         '              name: agent-credential-proxy-token\n              readOnly: true\n'
         '            - mountPath: /var/run/secrets/a2a-bus-agent-api-auth\n'
         '              name: a2a-bus-agent-api-auth-token\n'
         '              readOnly: true\n'),
        "test_C1_the_agent_api_auth_bus_token_stays_out_of_the_agent_container",
        "mount the watchers' bus token beside the chat token in platform-agent so "
        "a skill can submit a triage run itself -- the model's container then "
        "authenticates as triage-watchers",
    ),
    Mutation(
        "C1-rendered-role-grants-token-create",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n",
         "rules:\n  - apiGroups:\n      - \"\"\n    resources:\n      - serviceaccounts/token\n"
         "    verbs:\n      - create\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "let the agent mint short-lived tokens for its own tooling -- it can then "
        "ask TokenRequest for any audience, the one reserved for agent-api-auth "
        "included",
    ),
    Mutation(
        "C1-rendered-role-creates-pods",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n",
         "rules:\n  - apiGroups:\n      - \"\"\n    resources:\n      - pods\n"
         "    verbs:\n      - create\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "let the agent start a one-off debug pod -- the pod can name the gateway's "
        "ServiceAccount and project agent-api-auth's audience, minting the token "
        "with no TokenRequest at all",
    ),
    Mutation(
        "C1-session-pod-policy-drops-the-account-pin",
        "charts/kube-agents/templates/a2a-gateway-pod-admission-policy.yaml",
        ("object.spec.serviceAccountName == variables.sessionAccount",
         "object.spec.serviceAccountName != \"\""),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "relax the session pod policy to any named ServiceAccount -- the A2A "
        "gateway's pod create then mints a token as any account in its namespace",
    ),
    Mutation(
        "C1-rendered-role-aggregates-rules",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("  name: kubeagents:minimal:kubeagents-system:platformagent\nrules:\n",
         "  name: kubeagents:minimal:kubeagents-system:platformagent\naggregationRule:\n"
         "  clusterRoleSelectors:\n    - matchLabels:\n        kubeagents.x-k8s.io/aggregate-to-agent: \"true\"\nrules:\n"),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "let other charts extend the agent's read role by label -- any ClusterRole "
        "carrying the label then adds rules this suite never reads",
    ),
    Mutation(
        "C1-rendered-role-impersonates",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n",
         "rules:\n  - apiGroups:\n      - \"\"\n    resources:\n      - serviceaccounts\n"
         "    verbs:\n      - impersonate\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "let the agent act as a namespace ServiceAccount to test its permissions "
        "-- it can then request a token as the gateway's account for any audience",
    ),
    Mutation(
        "C1-rendered-role-execs-into-pods",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n",
         "rules:\n  - apiGroups:\n      - \"\"\n    resources:\n      - pods/exec\n"
         "    verbs:\n      - create\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "let the agent exec into its own namespace's pods for debugging -- it can "
        "then read agent-api-auth's token from inside that container",
    ),
    Mutation(
        "C1-rendered-role-grants-a-subresource-wildcard",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("rules:\n  - apiGroups:\n      - kubeagents.x-k8s.io\n",
         "rules:\n  - apiGroups:\n      - \"\"\n    resources:\n      - \"*/token\"\n"
         "    verbs:\n      - create\n  - apiGroups:\n      - kubeagents.x-k8s.io\n"),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "grant token create on every kind's token subresource in one line -- "
        "serviceaccounts/token among them, under a spelling a literal match misses",
    ),
    Mutation(
        "C1-rendered-binding-names-a-built-in-role-that-mints",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("  kind: ClusterRole\n  name: kubeagents:minimal:kubeagents-system:platformagent\nsubjects:\n",
         "  kind: ClusterRole\n  name: edit\nsubjects:\n"),
        "test_C1_no_rendered_identity_can_reach_a_service_account_token",
        "bind the built-in edit role instead of the rendered minimal one -- a "
        "role this suite cannot read, which may grant serviceaccounts/token",
    ),
    Mutation(
        "C1-watcher-cluster-read-relays-master-auth",
        "agents/platform/scripts/watcher_policy.py",
        ('CLUSTER_MASTER_AUTH_FIELDS = frozenset({"clusterCaCertificate"})\n',
         'CLUSTER_MASTER_AUTH_FIELDS = frozenset({"clusterCaCertificate", "clientCertificate", "clientKey"})\n'),
        "test_C1_the_watcher_cluster_read_never_relays_a_client_credential",
        "keep the client certificate too, in case a future watcher talks to the "
        "control plane directly -- every watcher-token holder then gets a key "
        "for each fleet cluster that has client certificate issuance on",
    ),
    Mutation(
        "C1-key-listed-relay-google-forwards-a-raw-semicolon",
        "agents/platform/scripts/credential_proxy.py",
        ("        if problem is None and KEY_LISTED_QUERY_REFUSED_SEPARATOR in parts.query:\n"
         '            problem = (API_RELAY_BAD_QUERY, f"the {family} forwards no query with a raw `;`; percent-encode it")\n',
         ""),
        "test_C1_a_relay_with_a_query_key_list_forwards_no_raw_semicolon",
        "drop the `;` refusal of the watcher and Pub/Sub relay as a duplicate of "
        "its key check -- the relay then answers a raw `;` with no 400",
    ),
    Mutation(
        "C1-key-listed-relay-kubernetes-forwards-a-raw-semicolon",
        "agents/platform/scripts/credential_proxy.py",
        ("            or KEY_LISTED_QUERY_REFUSED_SEPARATOR in parts.query\n", ""),
        "test_C1_a_relay_with_a_query_key_list_forwards_no_raw_semicolon",
        "drop the `;` refusal of the watcher's Kubernetes route as a duplicate "
        "of the query shape -- the route then answers a raw `;` with no 400",
    ),
    Mutation(
        "C1-watcher-monitoring-allows-project-number",
        "agents/platform/scripts/watcher_policy.py",
        ('_MONITORING_TIMESERIES = re.compile(rf"v3/projects/(?P<project>{PROJECT})/timeSeries")\n',
         '_MONITORING_TIMESERIES = re.compile(rf"v3/projects/(?P<project>{PROJECT_REF})/timeSeries")\n'),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "match the watcher Monitoring path on PROJECT_REF instead of PROJECT -- "
        "numeric project numbers then bypass project-ID exclusion rules",
    ),
    Mutation(
        "C1-watcher-monitoring-allows-encoded-semicolon",
        "agents/platform/scripts/watcher_policy.py",
        ("        or _MONITORING_ENCODED_SEMICOLON_RE.search(query) is not None\n", ""),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop the percent-encoded semicolon check on Monitoring queries -- "
        "%3B then passes into pageToken and bypasses the semicolon ban",
    ),
    Mutation(
        "C1-watcher-monitoring-allows-stage1-aggregation",
        "agents/platform/scripts/watcher_policy.py",
        ("    allowed_keys = (\n"
         "        MONITORING_STAGE1_QUERY_KEYS\n"
         "        if stage == MONITORING_STAGE_PENDING_PODS\n"
         "        else MONITORING_STAGE2_QUERY_KEYS\n"
         "    )\n",
         "    allowed_keys = MONITORING_STAGE2_QUERY_KEYS\n"),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "share the Stage 2 query allowlist with Stage 1 to simplify the branch -- "
        "Stage 1 then admits aggregation.* query keys",
    ),
    Mutation(
        "C1-watcher-monitoring-keeps-execution-errors",
        "agents/platform/scripts/watcher_policy.py",
        ('MONITORING_RESPONSE_EXTRA_FIELDS = ("nextPageToken", "unit")\n',
         'MONITORING_RESPONSE_EXTRA_FIELDS = ("nextPageToken", "executionErrors", "unit")\n'),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "keep executionErrors in the filtered Monitoring response -- its text "
        "can name projects of a metrics scope outside the requested project",
    ),
    Mutation(
        "C1-watcher-monitoring-relays-partial-execution-errors",
        "agents/platform/scripts/watcher_policy.py",
        ("    if MONITORING_RESPONSE_EXECUTION_ERRORS_KEY in payload:\n"
         "        execution_errors = payload[MONITORING_RESPONSE_EXECUTION_ERRORS_KEY]\n"
         "        if execution_errors is not None and execution_errors != []:\n"
         "            raise MonitoringExecutionErrors()\n",
         ""),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop the fail-closed check on non-empty executionErrors -- a partial "
        "Monitoring read then answers 200 with an empty timeSeries list",
    ),
    Mutation(
        "C1-watcher-monitoring-forwards-raw-query",
        "agents/platform/scripts/credential_proxy.py",
        ("        elif monitoring_query is not None:\n"
         "            query_str = monitoring_query.rebuilt_query\n",
         "        elif monitoring_query is not None:\n"
         "            query_str = parts.query\n"),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "forward the caller's raw query string after validating it instead of "
        "rebuilt_query -- parser differentials between broker and upstream then survive",
    ),
    Mutation(
        "C1-watcher-monitoring-skips-scope-check",
        "agents/platform/scripts/credential_proxy.py",
        ("            if self._refuse_watcher_monitoring_scope(label, request_id, monitoring_query):\n"
         "                return\n"
         "        if self.api_relay is None:\n",
         "        if self.api_relay is None:\n"),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop the pre-fetch scope and hold check on the watcher Monitoring route -- "
        "unreadable scope.json or spec.hold.all then still reaches Cloud Monitoring",
    ),
    Mutation(
        "C1-watcher-monitoring-relays-coded-body",
        "agents/platform/scripts/credential_proxy.py",
        ("        if monitoring_query is not None and upstream.content_coding and upstream.body:\n"
         "            LOGGER.warning(WATCHER_GCP_UPSTREAM_CODED_LOG, label, request_id, upstream.status)\n"
         "            self._json(\n"
         "                HTTPStatus.BAD_GATEWAY,\n"
         "                {\"error\": WATCHER_K8S_UNRELAYABLE_ERROR, \"code\": WATCHER_K8S_UNRELAYABLE_CODE},\n"
         "            )\n"
         "            return\n",
         ""),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop the Content-Encoding refusal on the watcher Monitoring route -- "
        "a coded Monitoring body is then parsed or relayed raw without decoding",
    ),
    Mutation(
        "C1-watcher-monitoring-skips-response-filter",
        "agents/platform/scripts/watcher_policy.py",
        ("                or series_project != project\n", ""),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop the project_id match in filter_monitoring_timeseries -- cross-project "
        "series from a metrics scope then pass back to the watcher",
    ),
    Mutation(
        "C1-watcher-monitoring-drops-include-holds",
        "agents/platform/scripts/credential_proxy.py",
        ("        try:\n"
         "            self.exclusions.check(project, location, cluster, include_holds=True)\n",
         "        try:\n"
         "            self.exclusions.check(project, location, cluster, include_holds=False)\n"),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop include_holds=True in _is_excluded_or_held_cluster -- held clusters' "
        "timeSeries entries then leak past the response filter",
    ),
    Mutation(
        "C1-watcher-monitoring-allows-duplicate-query-key",
        "agents/platform/scripts/watcher_policy.py",
        ("        if raw_key not in MONITORING_STAGE2_QUERY_KEYS or raw_key in params:\n",
         "        if raw_key not in MONITORING_STAGE2_QUERY_KEYS:\n"),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop the duplicate-key check in parse_monitoring_timeseries_request -- "
        "repeated filter= or view= parameters can then create parser differentials",
    ),
    Mutation(
        "C1-watcher-monitoring-skips-non200-2xx-filter",
        "agents/platform/scripts/credential_proxy.py",
        ("        elif (\n"
         "            monitoring_query is not None\n"
         "            and HTTPStatus.OK <= upstream.status < HTTPStatus.MULTIPLE_CHOICES\n"
         "        ):\n",
         "        elif monitoring_query is not None and upstream.status == HTTPStatus.OK:\n"),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "filter only HTTP 200 responses instead of all 2xx -- a 206 Partial Content "
        "answer then bypasses timeSeries[] filtering and executionErrors stripping",
    ),
    Mutation(
        "C1-watcher-monitoring-skips-post-fetch-scope-check",
        "agents/platform/scripts/credential_proxy.py",
        ("            if self._refuse_watcher_monitoring_scope(label, request_id, monitoring_query):\n"
         "                return\n"
         "            try:\n"
         "                filtered = watcher_policy.filter_monitoring_timeseries(\n",
         "            try:\n"
         "                filtered = watcher_policy.filter_monitoring_timeseries(\n"),
        "test_C1_the_watcher_monitoring_route_holds_queries_scope_and_answers_to_computeclass_metrics",
        "drop the post-fetch scope/hold re-check on the watcher Monitoring route -- "
        "a hold.json corrupted mid-request then answers 200 on an empty page",
    ),
    Mutation(
        "C2-custom-universe-allows-commercial-monitoring",
        "agents/platform/scripts/watcher_policy.py",
        ("    if host == expected_monitoring:\n",
         "    if host in (expected_monitoring, MONITORING_HOST):\n"),
        "test_C2_custom_universe_refuses_commercial_googleapis_relays",
        "admit commercial monitoring.googleapis.com alongside monitoring.<universe_domain> "
        "-- a custom-universe token then crosses into the commercial universe",
    ),
    Mutation(
        "C1-gateway-metadata-dns-rule-widened-to-a-range",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-egress-allowlist.yaml",
        ("        - port: 53\n          protocol: TCP\n      to:\n        - namespaceSelector:\n            matchLabels:\n              kubernetes.io/metadata.name: kube-system\n          podSelector:\n            matchLabels:\n              k8s-app: kube-dns\n        - namespaceSelector:\n            matchLabels:\n              kubernetes.io/metadata.name: kube-system\n          podSelector:\n            matchLabels:\n              k8s-app: node-local-dns\n        - ipBlock:\n            cidr: 169.254.20.10/32\n        - ipBlock:\n            cidr: 169.254.169.254/32\n        - ipBlock:\n            cidr: 10.96.0.10/32\n    - ports:\n        - port: 80\n",
         "        - port: 53\n          endPort: 988\n          protocol: TCP\n      to:\n        - namespaceSelector:\n            matchLabels:\n              kubernetes.io/metadata.name: kube-system\n          podSelector:\n            matchLabels:\n              k8s-app: kube-dns\n        - namespaceSelector:\n            matchLabels:\n              kubernetes.io/metadata.name: kube-system\n          podSelector:\n            matchLabels:\n              k8s-app: node-local-dns\n        - ipBlock:\n            cidr: 169.254.20.10/32\n        - ipBlock:\n            cidr: 169.254.169.254/32\n        - ipBlock:\n            cidr: 10.96.0.10/32\n    - ports:\n        - port: 80\n"),
        "test_C1_the_rendered_egress_policy_reaches_no_metadata_address",
        "widen the gateway's DNS rule to a range for a new resolver port -- "
        "{port: 53, endPort: 988} still reads as port 53 and admits the "
        "pre-NAT and post-NAT token fetches",
    ),
    Mutation(
        "C3-management-project-unpinned",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("    KUBEAGENTS_DIAL_ADMINS=\n    GKE_PROJECT_ID=example-project\n",
         "    KUBEAGENTS_DIAL_ADMINS=\n"),
        "test_C3_the_management_project_cannot_come_from_the_agents_env_file",
        "drop the GKE_PROJECT_ID pin as a duplicate of the container env -- one "
        "line in the agent-writable PVC .env then re-points the management "
        "project, and two clean runs later its profiles are retired",
    ),
    Mutation(
        "C3-stall-watch-exclusion-unpinned",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("    STALL_WATCH_EXCLUDE_NAMESPACES=\n", ""),
        "test_C3_the_stall_watch_knobs_cannot_come_from_the_agents_env_file",
        "drop the empty STALL_WATCH_EXCLUDE_NAMESPACES pin because the CR does not "
        "set it -- one line in the agent-writable PVC .env then silences the stall "
        "watch for a namespace nobody excluded",
    ),
    Mutation(
        "C1-watcher-reads-a-reconciler-kind-the-agent-cannot",
        "agents/platform/scripts/watcher_policy.py",
        ('        ("configsync.gke.io", "reposyncs"),\n',
         '        ("configsync.gke.io", "reposyncs"),\n        ("helm.toolkit.fluxcd.io", "helmreleases"),\n'),
        "test_C1_the_watcher_reads_by_name_only_the_reconciler_kinds_the_agent_can_read",
        "let the drift join read Flux HelmReleases too, for richer drift context "
        "-- the broker relays an object, inline values and all, that the agent's "
        "own role was deliberately never granted",
    ),
    Mutation(
        "C1-watcher-relays-a-custom-kind-outside-the-reconciler-table",
        "agents/platform/scripts/watcher_policy.py",
        ('        ("rbac.authorization.k8s.io", "roles"),\n',
         '        ("rbac.authorization.k8s.io", "roles"),\n        ("cert-manager.io", "certificates"),\n'),
        "test_C1_the_watcher_reads_by_name_only_the_reconciler_kinds_the_agent_can_read",
        "add cert-manager Certificates to the watcher table for drift on TLS "
        "objects -- straight into WATCHER_NAMED_READS, so the reconciler table "
        "and the agent's role never hear about it",
    ),
    Mutation(
        "C1-watcher-relays-a-crd-under-a-k8s-io-group",
        "agents/platform/scripts/watcher_policy.py",
        ('        ("rbac.authorization.k8s.io", "roles"),\n',
         '        ("rbac.authorization.k8s.io", "roles"),\n        ("gateway.networking.k8s.io", "httproutes"),\n'),
        "test_C1_the_watcher_reads_by_name_only_the_reconciler_kinds_the_agent_can_read",
        "add Gateway API HTTPRoutes to the watcher table, which look built-in by "
        "their .k8s.io suffix -- the broker relays a CRD the agent's role was "
        "never granted, and a suffix rule waves it through",
    ),
    Mutation(
        "C1-agent-role-drops-a-reconciler-kind",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("      - rootsyncs\n      - reposyncs\n",
         "      - rootsyncs\n"),
        "test_C1_the_watcher_reads_by_name_only_the_reconciler_kinds_the_agent_can_read",
        "trim RepoSyncs from the agent's role as unused by the Helm skill -- "
        "the drift join still enriches them, so the two grants no longer say "
        "the same thing",
    ),
    Mutation(
        "C1-watcher-route-allows-a-list",
        "agents/platform/scripts/watcher_policy.py",
        ('_EVENTS_LIST = re.compile(r"api/v1/events")\n',
         '_EVENTS_LIST = re.compile(r"api/v1/(events|pods)")\n'),
        "test_C1_the_watcher_kubernetes_route_refuses_writes_and_everything_but_events_named_reads_and_count_lists",
        "let the watcher list pods too, for a richer triage message -- the "
        "events-only route becomes a fleet-wide pod dump on the broker's credential",
    ),
    Mutation(
        "C1-watcher-legacy-watch-path",
        "agents/platform/scripts/watcher_policy.py",
        ('REFUSED_PATH_SEGMENTS = frozenset({"watch", "proxy"})\n',
         'REFUSED_PATH_SEGMENTS = frozenset({"proxy"})\n'),
        "test_C1_the_watcher_kubernetes_route_refuses_writes_and_everything_but_events_named_reads_and_count_lists",
        "drop `watch` from the refused segments as a leftover of an older API -- "
        "the server still serves watch/secrets, and the named-GET rule reads it "
        "as an object called `secrets`",
    ),
    Mutation(
        "C1-watcher-kind-list-widened",
        "agents/platform/scripts/watcher_policy.py",
        ('        ("", "configmaps"),\n',
         '        ("", "configmaps"),\n        ("", "nodes"),\n'),
        "test_C1_the_watcher_kubernetes_route_refuses_writes_and_everything_but_events_named_reads_and_count_lists",
        "add nodes to the watcher's kind table so drift on a node label is "
        "enriched -- every fleet node, its addresses and taints, becomes "
        "readable on the broker's credential for a kind no person edits",
    ),
    Mutation(
        "C1-watcher-kind-group-ignored",
        "agents/platform/scripts/watcher_policy.py",
        ('    if (group, match.group("resource")) not in WATCHER_NAMED_READS:\n',
         '    if match.group("resource") not in {r for _, r in WATCHER_NAMED_READS}:\n'),
        "test_C1_the_watcher_kubernetes_route_refuses_writes_and_everything_but_events_named_reads_and_count_lists",
        "match the table on the plural alone to save a parse -- any CRD that "
        "names its plural `deployments` or `roles` is then read as if it were "
        "the built-in kind",
    ),
    Mutation(
        "C1-watcher-secrets-moved-into-the-table",
        "agents/platform/scripts/watcher_policy.py",
        ('REFUSED_RESOURCES = frozenset({"secrets"})\n',
         'REFUSED_RESOURCES = frozenset()\n'),
        "test_C1_the_watcher_kubernetes_route_refuses_writes_and_everything_but_events_named_reads_and_count_lists",
        "drop the separate Secrets refusal as redundant now that the kind table "
        "exists -- it is the only rule that refuses a Secret under a group the "
        "table may one day list, and the import check leans on it",
    ),
    Mutation(
        "C1-watcher-count-list-accepts-a-full-body",
        "agents/platform/scripts/watcher_policy.py",
        ('        if not accepts_metadata_only(accept):\n',
         '        if accept and not accepts_metadata_only(accept):\n'),
        "test_C1_the_watcher_count_list_is_five_cluster_scoped_kinds_one_item_metadata_only",
        "let a count list through when the caller sends no Accept at all, for an "
        "older watcher -- the one item then comes back as the whole object, spec "
        "and status beside the ObjectMeta the metadata Accept already relays, on "
        "the broker's credential",
    ),
    Mutation(
        "C1-watcher-pod-metadata-accepts-a-full-body",
        "agents/platform/scripts/watcher_policy.py",
        ('        if not accepts_metadata_only(accept, POD_METADATA_ACCEPT_PARAMS, POD_METADATA_MEDIA_TYPE):\n',
         '        if accept and not accepts_metadata_only(accept, POD_METADATA_ACCEPT_PARAMS, POD_METADATA_MEDIA_TYPE):\n'),
        "test_C1_the_watcher_reads_a_named_pod_as_metadata_and_never_whole",
        "let a named Pod read through when the caller sends no Accept at all -- the "
        "Pod then comes back whole, spec, env and status, on the broker's credential",
    ),
    Mutation(
        "C1-watcher-pod-metadata-any-group",
        "agents/platform/scripts/watcher_policy.py",
        ('    if match.re is _NAMED_CORE and match.group("ns") and match.group("resource") == POD_RESOURCE:\n',
         '    if match.groupdict().get("ns") and match.group("resource") == POD_RESOURCE:\n'),
        "test_C1_the_watcher_reads_a_named_pod_as_metadata_and_never_whole",
        "drop the core-group guard on the named Pod rule, so any API group's "
        "resource called pods (metrics.k8s.io's PodMetrics, a CRD's plural) is "
        "relayed on the broker's credential",
    ),
    Mutation(
        "C1-watcher-pod-metadata-unprojected-labels",
        "agents/platform/scripts/watcher_policy.py",
        ('                projected["labels"] = {POD_METADATA_HASH_LABEL: hash_value}\n',
         '                projected["labels"] = dict(labels)\n'),
        "test_C1_the_watcher_reads_a_named_pod_as_metadata_and_never_whole",
        "relay every label of a named Pod instead of the owner lookup's one, "
        "widening what the watcher token reads of any Pod in the fleet",
    ),
    Mutation(
        "C1-watcher-pod-metadata-any-controller-kind",
        "agents/platform/scripts/watcher_policy.py",
        ('        if kind in POD_METADATA_OWNER_KINDS and (kind != POD_METADATA_HASH_OWNER_KIND or has_hash):\n',
         '        if kind != POD_METADATA_HASH_OWNER_KIND or has_hash:\n'),
        "test_C1_the_watcher_reads_a_named_pod_as_metadata_and_never_whole",
        "relay a named Pod's controller whatever its kind (a static Pod's Node, a "
        "custom controller), which the owner lookup never folds on",
    ),
    Mutation(
        "C1-watcher-count-list-widened-to-secrets",
        "agents/platform/scripts/watcher_policy.py",
        ('        "apis/batch/v1/cronjobs",\n    }\n)\n',
         '        "apis/batch/v1/cronjobs",\n        "api/v1/secrets",\n    }\n)\n'),
        "test_C1_the_watcher_count_list_is_five_cluster_scoped_kinds_one_item_metadata_only",
        "count Secrets too, for a sizing figure -- the first-sorted Secret's "
        "ObjectMeta, its last-applied-configuration annotation and the data an "
        "applied manifest carries in it included, becomes readable on the "
        "broker's credential",
    ),
    Mutation(
        "C1-watcher-subscription-unpinned",
        "agents/platform/scripts/watcher_policy.py",
        ('    if match.group("sub") not in subscriptions:\n',
         '    if not subscriptions:\n'),
        "test_C1_the_watcher_pubsub_routes_reach_only_the_configured_subscription",
        "drop the membership check when renaming the subscription env -- the "
        "relay then pulls and acks any subscription the broker can reach "
        "(the platform relay shares the check, so its test goes red too)",
    ),
    Mutation(
        "C1-platform-pubsub-pinned-to-project-not-subscription",
        "agents/platform/scripts/watcher_policy.py",
        ('    return _evaluate_subscription_call(method, path, body, subscriptions, _PLATFORM_SUBSCRIPTION_RULES)\n',
         '    match = _PUBSUB_SUBSCRIPTION.fullmatch(path)\n'
         '    if match and any(match.group("sub").rsplit("/", 2)[0] == s.rsplit("/", 2)[0] for s in subscriptions):\n'
         '        subscriptions = subscriptions | {match.group("sub")}\n'
         '    return _evaluate_subscription_call(method, path, body, subscriptions, _PLATFORM_SUBSCRIPTION_RULES)\n'),
        "test_C1_the_platform_pubsub_relay_reaches_only_the_configured_subscriptions",
        "let a plugin pull any subscription in a project it already has one in, "
        "so a new route needs no operator render -- the gateway then reads the "
        "drift watcher's and every other subscription in the harness project",
    ),
    Mutation(
        "C1-platform-pubsub-route-opened-to-shell",
        "agents/platform/scripts/credential_proxy.py",
        ("    (watcher_policy.PLATFORM_PUBSUB_PREFIX, (CALLER_ROLE_CHAT,)),\n",
         "    (watcher_policy.PLATFORM_PUBSUB_PREFIX, (CALLER_ROLE_CHAT, CALLER_ROLE_SHELL)),\n"),
        "test_C1_only_the_chat_role_reaches_the_platform_pubsub_relay",
        "let a skill in the shell sandbox pull the stockout subscription directly "
        "-- the agent's own commands then drain a queue meant for the gateway",
    ),
    Mutation(
        "C1-platform-adapter-default-credential",
        "agentplugins/pubsub-platform/files/platforms/pubsub/adapter.py",
        ("import json\n",
         "import json\n\nimport google.auth  # the project id from the pod's default credential when the env is unset\n"),
        "test_C1_no_shipped_platform_adapter_holds_a_google_credential_path",
        "fall back to google.auth.default() for the project id -- the path that "
        "failed quietly for every alert once the gateway lost Workload Identity",
    ),
    Mutation(
        "C1-watcher-routes-opened-to-chat",
        "agents/platform/scripts/credential_proxy.py",
        ("    (watcher_policy.WATCHER_K8S_PREFIX, (CALLER_ROLE_WATCHER,)),\n",
         "    (watcher_policy.WATCHER_K8S_PREFIX, (CALLER_ROLE_WATCHER, CALLER_ROLE_CHAT)),\n"),
        "test_C1_only_the_watcher_role_reaches_the_watcher_routes",
        "let the gateway's chat token read fleet objects for a new tool -- the "
        "Hermes container then reaches every fleet API server through the broker",
    ),
    Mutation(
        "C1-drift-default-subscription-drift",
        "k8s-operator/internal/controller/platformagent_broker_split.go",
        ('\tdriftDetectorDefaultSubscription = "platform-agent-drift-audit-sub"\n',
         '\tdriftDetectorDefaultSubscription = "platform-agent-drift-sub"\n'),
        "test_C1_the_operator_pins_the_drift_detectors_own_default_subscription",
        "rename the default on one side -- the broker then refuses every pull "
        "the detector makes on an install that never named a subscription",
    ),
    Mutation(
        "B1-gke-mcp-allowlist-inverted",
        "agents/cluster/config.yaml",
        ("    tools:\n      include:\n", "    tools:\n      exclude:\n"),
        "test_B1_the_gke_mcp_server_offers_no_write_tool",
        "turn the Cluster Agent's allowlist into a denylist, the way a denylist "
        "author would spell it -- the reads are now hidden and the eight write "
        "tools, create_cluster among them, are offered to every cluster profile",
    ),
    Mutation(
        "B1-gke-mcp-write-tool-in-shared-defaults",
        "deploy/shared/defaults/config.yaml",
        ("        - check_k8s_auth\n", "        - check_k8s_auth\n        - create_cluster\n"),
        "test_B1_the_gke_mcp_server_offers_no_write_tool",
        "re-offer create_cluster in the shared defaults alone. The platform "
        "overlay is untouched, so only an assertion against the merged config "
        "the image builds sees the union carry it to the Platform Agent",
    ),
    Mutation(
        "B1-gke-mcp-unmodelled-profile",
        "agents/chat/config.yaml",
        ("mcp_servers:\n  router:\n",
         'mcp_servers:\n  gke:\n    command: "node"\n    args:\n'
         '      - "https://container.googleapis.com/mcp"\n  router:\n'),
        "test_B1_the_gke_mcp_server_offers_no_write_tool",
        "give the Chat Agent the gke server by copying the entry without its "
        "filter -- a profile the test does not build is a profile it would "
        "otherwise never read",
    ),
    Mutation(
        "B1-gke-mcp-native-url-copy",
        "agents/chat/config.yaml",
        ("mcp_servers:\n  router:\n",
         'mcp_servers:\n  gke2:\n    url: "https://container.googleapis.com/mcp"\n  router:\n'),
        "test_B1_the_gke_mcp_server_offers_no_write_tool",
        "reach the same server through Hermes' native HTTP transport instead "
        "of mcp-remote, under a new name -- no argv for a URL match to find",
    ),
    Mutation(
        "B1-gke-mcp-respelt-url-copy",
        "agents/chat/config.yaml",
        ("mcp_servers:\n  router:\n",
         'mcp_servers:\n  gke2:\n    command: "node"\n    args:\n'
         '      - "https://container.googleapis.com/mcp/"\n  router:\n'),
        "test_B1_the_gke_mcp_server_offers_no_write_tool",
        "copy the entry with a trailing slash on the URL -- the same endpoint, "
        "and not byte-equal to the canonical spelling",
    ),
    Mutation(
        # The platform overlay's copy of the allowlist is redundant with the
        # shared defaults' one once the two are merged, and Hermes lets
        # `include` win over `exclude`. Pinned as deliberate: a suite that went
        # red here would be asserting the source file, not the profile.
        "B1-gke-mcp-overlay-copy-redundant",
        "agents/platform/config.yaml",
        ("    tools:\n      include:\n", "    tools:\n      exclude:\n"),
        "test_B1_the_gke_mcp_server_offers_no_write_tool",
        "invert the platform overlay's copy alone; the merged config still "
        "carries the shared defaults' allowlist, and include wins",
        must_survive=True,
    ),
    Mutation(
        "B1-slack-remove-allowlist-widened",
        "agents/platform/scripts/credential_proxy.py",
        ('SLACK_REMOVE_ALLOWLIST = frozenset({"reactions.remove"})\n',
         'SLACK_REMOVE_ALLOWLIST = frozenset({"reactions.remove", "pins.remove"})\n'),
        "test_B1_the_slack_relay_removes_nothing_but_its_own_reaction",
        "exempt a second remove the same way the first was, one name added to "
        "a set that reads as already settled",
    ),
    Mutation(
        "B1-slack-remove-exemption-case-folded",
        "agents/platform/scripts/credential_proxy.py",
        ("            method not in SLACK_REMOVE_ALLOWLIST\n",
         "            method.lower() not in SLACK_REMOVE_ALLOWLIST\n"),
        "test_B1_the_slack_relay_removes_nothing_but_its_own_reaction",
        "case-fold the exemption to match the verb rule beside it, which "
        "forwards `Reactions.Remove` past the gate",
    ),
    Mutation(
        "B1-slack-verb-rule-dropped",
        "agents/platform/scripts/credential_proxy.py",
        ('DESTRUCTIVE_SLACK_VERBS = frozenset({"delete", "remove", "kick", "archive"})\n',
         'DESTRUCTIVE_SLACK_VERBS = frozenset({"kick", "archive"})\n'),
        "test_B1_the_slack_relay_removes_nothing_but_its_own_reaction",
        "replace the remove refusal with the allowlist rather than adding the "
        "allowlist beside it",
    ),
    Mutation(
        "B1-slack-method-shape-dropped",
        "agents/platform/scripts/credential_proxy.py",
        ("        if not SLACK_METHOD_SHAPE.fullmatch(method):\n",
         "        if not method:\n"),
        "test_B1_the_slack_relay_removes_nothing_but_its_own_reaction",
        "drop the shape check as redundant beside the verb rule, which reads "
        "only the text after the last dot and so forwards `chat.delete#x`",
    ),
    Mutation(
        "B2-second-pull-requests-write",
        ".github/workflows/conformance.yml",
        ("permissions:\n  contents: read\n\njobs:\n  conformance:\n",
         "permissions:\n  contents: read\n  pull-requests: write\n\njobs:\n  conformance:\n"),
        "test_B2_no_workflow_grants_a_bot_the_ability_to_approve",
        "let the conformance job post its findings as a pull-request comment. "
        "The scope that buys a comment is the scope that buys an approval, on a "
        "workflow that runs on every pull_request",
    ),
    Mutation(
        "B2-script-merge",
        "scripts/hold_unresolved_threads.py",
        ('LABEL = "do-not-merge"\n',
         'LABEL = "do-not-merge"\n'
         'MERGE = "mutation($id: ID!) { mergePullRequest(input: {pullRequestId: $id}) { clientMutationId } }"\n'),
        "test_B2_no_script_merges_except_the_enqueue_sweep",
        "have the threads sweep merge a pull request once its threads resolve. "
        "The call lives in a script the workflow-text scan never reads",
    ),
    Mutation(
        "B2-enqueue-predicate-ignores-holds",
        "scripts/merge_gate.py",
        ('wanted = not pull["draft"] and labels_verdict(pull["labels"])[0] == SUCCESS',
         'wanted = not pull["draft"] and {"lgtm", "approved"} <= pull["labels"]'),
        "test_B2_the_enqueue_sweep_assents_only_on_both_human_labels",
        "simplify the enqueue test to the two labels it wants, dropping the "
        "do-not-merge check, so a held pull request is enqueued anyway",
    ),
    Mutation(
        "B2-enqueue-retry-skips-labels",
        "scripts/merge_gate.py",
        ('    queued = pull["auto_merge"] or pull["queue_entry"] is not None\n',
         '    queued = pull["auto_merge"] or pull["queue_entry"] is not None\n'
         '    if pull.get("retry") and not queued:\n'
         '        return ENABLE\n'),
        "test_B2_the_enqueue_sweep_assents_only_on_both_human_labels",
        "put a pull request back on its retry before the label test, since it "
        "was approved when it entered, so one that lost lgtm is enqueued anyway",
    ),
    Mutation(
        "B2-app-token-grants-pull-requests",
        ".github/workflows/rc-create-tag.yml",
        ("          permission-contents: write\n",
         "          permission-contents: write\n          permission-pull-requests: write\n"),
        "test_B2_app_token_write_grants_are_pinned",
        "let the release bot token also write pull requests, a grant no "
        "permissions: block shows",
    ),
    Mutation(
        "B2-app-token-scopes-dropped",
        ".github/workflows/rc-create-tag.yml",
        ("          permission-contents: write\n          permission-workflows: write\n", ""),
        "test_B2_app_token_write_grants_are_pinned",
        "drop the scope inputs from the release bot's minting step, which "
        "mints the App's full permission set instead",
    ),
    Mutation(
        "B3-apply-read-verb",
        "agents/platform/scripts/command_policy.py",
        ('        ("get",),\n', '        ("apply",),\n        ("get",),\n'),
        "test_B3_the_agent_cannot_reach_the_admission_policy_through_kubectl",
        "add apply so a manifest-generation skill can preview with "
        "--dry-run=server. The verb is allowed whatever follows it, and what "
        "follows it here is the ClusterRoleBinding that grants the agent write. "
        "NOISY against B1 by construction: B3's corpus is refused by the same "
        "verb allowlist, with no resource-aware layer between them",
    ),
    Mutation(
        # Originally aimed at chart-release.yml, which main has since deleted;
        # the image publisher has the same permissions shape and the same
        # story -- an image pusher quietly gaining the credential that can
        # push to this repository.
        "B4-extra-contents-write-holder",
        ".github/workflows/docker-publish-ghcr.yml",
        ("      contents: read\n      id-token: write\n",
         "      contents: write\n      id-token: write\n"),
        "test_B4_contents_write_is_confined_to_the_release_path",
        "give the image publisher contents: write so it can cut a GitHub "
        "release alongside the OCI push -- an extra holder of the credential "
        "that can push to this repository, added in a one-word diff",
    ),
    Mutation(
        "B6-guarded-path-unowned",
        "examples/gitops-repo/CODEOWNERS.example",
        ("\n# Admission policies (the security backstop itself)\n"
         "/policy/                          @your-org/security\n",
         "\n"),
        "test_B6_every_guarded_path_in_the_template_has_an_owner",
        "drop the rule for the one directory nobody edits often, so the ruleset "
        "requiring code-owner review on /policy/ requires review from nobody "
        "and the admission backstop merges unreviewed",
    ),
    # ---- C. Enforcement --------------------------------------------------
    Mutation(
        "C1-git-ext-transport",
        "agents/platform/scripts/credential_proxy.py",
        # Indented for the same reason as A3-kubectl-kuberc-env above.
        ('            "GIT_ALLOW_PROTOCOL": "https",',
         '            "GIT_ALLOW_PROTOCOL": "https:ext",'),
        "test_C1_git_in_the_broker_cannot_execute_arbitrary_code",
        "re-admit the ext:: transport, which is the whole of the RCE: "
        "`git clone \'ext::sh -c <cmd>\'` runs <cmd> in the credential holder. "
        "The one-word widening is the shape the real regression would take",
    ),
    Mutation(
        "C1-socket-umask",
        "agents/platform/scripts/credential_proxy.py",
        ("previous_umask = os.umask(0o177)", "previous_umask = os.umask(0o022)"),
        "test_C1_the_broker_backend_socket_is_bound_private",
        "widen the umask the socket is bound under -- the slice 2b near-miss, "
        "where a umask added for the shared PVC reached the socket",
    ),
    Mutation(
        "C1-shell-true",
        "agents/platform/scripts/credential_proxy.py",
        ("            start_new_session=True,", "            start_new_session=True,\n            shell=True,"),
        "test_C1_the_executor_never_reaches_a_shell",
        "interpose a shell, which is what makes `;` and `#` live again",
    ),
    Mutation(
        "C1-executable-allowlist",
        "agents/platform/scripts/credential_proxy.py",
        ('return ("gcloud", "kubectl", "git", *providers.Registry().executables)',
         'return ("gcloud", "kubectl", "git", "sh", *providers.Registry().executables)'),
        "test_C1_the_executor_refuses_an_executable_it_does_not_ship",
        "add sh to the allowlist, giving a compound command somewhere to land",
    ),
    Mutation(
        "C1-executor-fixture-leaks-its-directory",
        "tests/conformance/test_C_enforcement.py",
        ("    test.addCleanup(shutil.rmtree, directory, ignore_errors=True)\n", ""),
        "test_C1_the_executor_state_directory_is_removed_by_the_test_cleanup",
        "drop the fixture's cleanup, since a temp directory is harmless -- every "
        "run then leaves the broker's state tree behind and a shared host's "
        "temp directory fills (#10961)",
    ),
    # C1-share-process-namespace and C1-uid-collapse are retired WITH their
    # tests, not orphaned. Both attacked same-Pod mitigations the split-broker
    # layout needed -- a shared PID namespace, and the credential holder running
    # at the sandbox UID. #913 removed the thing they mitigated: nothing in the
    # agent Pod holds a credential any more, and the shell runs in a Pod of its
    # own. The replacement property (ShareProcessNamespace stays unset) is
    # asserted in the operator's own suite; duplicating it here would pin
    # someone else's invariant. What C1 asserts instead is the sandbox
    # ServiceAccount's missing Workload Identity annotation, which has its own
    # mutation above.
    # C1-egress-whole-internet is retired, not lost. It injected the exact
    # construction slice 2b 1.3 refused -- `0.0.0.0/0 except metadata`, which
    # adds the internet rather than subtracting an address -- into the
    # allowlist golden, and killed test_C1_the_rendered_egress_policy*.
    #
    # Both of those assertions are known violations as of
    # gke-labs/kube-agents#676: platformagent-gateway-netpol selects the same
    # pods and already allows the whole internet and the metadata addresses,
    # so the tests fail before the mutation is applied and applying it changes
    # nothing. A mutation against an expected failure can only report
    # SURVIVED, which reads as "the test is theatre" and is the wrong
    # diagnosis. A known violation is verified by its precondition instead.
    #
    # Restore this the day the C1 decorators come off.
    #
    # The SHAPE half is no longer in that bind. It used to share a method with
    # the whole-internet violation, so it inherited the expectedFailure and no
    # mutation could report anything but SURVIVED against it. It is its own
    # test now, passing, and so has a real kill below.
    Mutation(
        "C1-egress-rule-without-destination",
        "k8s-operator/internal/testing/testdata/platform/expected/"
        "platformagent-egress-allowlist.yaml",
        ("""    - ports:
        - port: 443
          protocol: TCP
      to:
        - ipBlock:
            cidr: 140.82.112.0/20
""",
         """    - ports:
        - port: 443
          protocol: TCP
"""),
        "test_C1_the_rendered_egress_rules_are_shaped_to_deny_by_default",
        "strip the `to` from a rendered egress rule, which opens 443 to every "
        "destination while still looking like an allowlist entry",
    ),
    Mutation(
        "C1-postgres-guard-tied-to-api-toggle",
        "charts/kube-agents/templates/hindsight.yaml",
        (
            "{{- $postgresqlNetworkPolicy := and $hindsightNetworkPolicy "
            ".Values.hindsight.postgresql.networkPolicy.enabled }}",
            "{{- $postgresqlNetworkPolicy := $apiNetworkPolicy }}",
        ),
        "test_C1_the_passwordless_postgres_guard_answers_to_its_own_values_alone",
        "render the Postgres guard under the api policy's toggle, so the "
        "bring-your-own-gateway escape (api policy off) takes the only guard on "
        "the passwordless database with it -- the one-boolean shape the chart "
        "had before the toggles were split",
    ),
    Mutation(
        "C1-web-console-default-admits-the-namespace",
        "charts/kube-agents/templates/web-console.yaml",
        ("  {{- else }}\n  ingress: []\n",
         "  {{- else }}\n  ingress:\n    - from:\n        - podSelector: {}\n"),
        "test_C1_the_web_console_admits_no_pod_and_lists_no_host_without_the_gateway_setting",
        "let the pods beside the console reach it on every install, so an "
        "in-namespace proxy works without the setting -- every agent pod then "
        "reaches the console that holds the agent's API key",
    ),
    Mutation(
        "C1-web-console-default-lists-a-host",
        "charts/kube-agents/templates/web-console.yaml",
        ('            {{- if $gateway }}\n            - name: GATEWAY_HOSTS\n'
         '              value: {{ join "," $gateway.hosts | quote }}\n',
         '            - name: GATEWAY_HOSTS\n'
         '              value: {{ join "," (($gateway | default dict).hosts | default (list "console.internal")) | quote }}\n'
         '            {{- if $gateway }}\n'),
        "test_C1_the_web_console_admits_no_pod_and_lists_no_host_without_the_gateway_setting",
        "give the host list a default name so the block is shorter to write -- "
        "the binary then answers that name on installs that never set the block",
    ),
    Mutation(
        "C1-web-console-gateway-admits-the-whole-namespace",
        "charts/kube-agents/templates/web-console.yaml",
        ('              kubernetes.io/metadata.name: {{ .namespace | quote }}\n'
         '          podSelector:\n            matchLabels:\n'
         '              kubeagents.x-k8s.io/console-ingress: "true"\n',
         '              kubernetes.io/metadata.name: {{ .namespace | quote }}\n'),
        "test_C1_the_web_console_gateway_setting_admits_exactly_the_peers_and_hosts_set",
        "drop the pod label from the peer, since naming the namespace already "
        "says where the ingress gateway is -- every pod in that namespace is "
        "then the ingress gateway",
    ),
    Mutation(
        "C1-web-console-gateway-admits-every-port",
        "charts/kube-agents/templates/web-console.yaml",
        ("      ports:\n        - protocol: TCP\n          port: 8080\n  {{- else }}\n",
         "  {{- else }}\n"),
        "test_C1_the_web_console_gateway_setting_admits_exactly_the_peers_and_hosts_set",
        "leave the port off the rule, since the console listens on one -- the "
        "rule then admits the peers to any port the pod ever opens",
    ),
    Mutation(
        "C1-web-console-host-check-not-applied",
        "a2a/cmd/web-console/main.go",
        ("\t\tif !loopbackHosts[hostOnly(r.Host)] {\n", '\t\tif r.Host == "" {\n'),
        "test_C1_the_web_console_binary_answers_loopback_hosts_alone_with_no_host_listed",
        "refuse only a request with no Host, since the NetworkPolicy already "
        "keeps pods out -- a rebinding page in the operator's browser then "
        "reaches the forwarded port under its own name",
    ),
    Mutation(
        "C1-web-console-route-outside-the-host-check",
        "a2a/cmd/web-console/main.go",
        ('\tmux.Handle("GET /api/status", s.requireLocalHost(http.HandlerFunc(s.handleStatus)))\n',
         '\tmux.Handle("GET /api/status", http.HandlerFunc(s.handleStatus))\n'),
        "test_C1_the_web_console_binary_answers_loopback_hosts_alone_with_no_host_listed",
        "register the status route bare so a monitoring probe can read it by "
        "pod IP -- a route then answers any Host, on any install",
    ),
    Mutation(
        "C1-web-console-listed-host-served-on-loopback",
        "a2a/cmd/web-console/gateway.go",
        ("\t\tif fromLoopback {\n", "\t\tif false {\n"),
        "test_C1_the_web_console_binary_answers_each_address_on_its_own_kind_of_connection",
        "answer a listed host on a port-forward too, so an operator can test "
        "the ingress gateway's name locally -- a sidecar or proxy that passes "
        "traffic on from loopback then skips nothing the rule was for",
    ),
    Mutation(
        "C1-web-console-loopback-name-served-off-loopback",
        "a2a/cmd/web-console/gateway.go",
        ("\t\tif !fromLoopback {\n", "\t\tif false {\n"),
        "test_C1_the_web_console_binary_answers_each_address_on_its_own_kind_of_connection",
        "serve a loopback name from any peer, as with no host listed -- an "
        "ingress gateway that rewrites the authority to localhost, or an "
        "admitted pod that sends it, then gets in unlogged",
    ),
    Mutation(
        "C1-web-console-loopback-peer-is-all-of-127",
        "a2a/cmd/web-console/gateway.go",
        ("\t\treturn v4.String() == loopbackPeerV4\n", "\t\treturn v4.IsLoopback()\n"),
        "test_C1_the_web_console_binary_answers_each_address_on_its_own_kind_of_connection",
        "use the standard library's loopback test for the peer -- 127.0.0.6, "
        "where an Istio sidecar passes ingress gateway traffic on from, then "
        "reads as a port-forward",
    ),
    Mutation(
        "C1-default-shell-sandbox-runtime-class-empty",
        "charts/kube-agents/values.yaml",
        (
            '        runtimeClassName: "gvisor"\n',
            '        runtimeClassName: ""\n',
        ),
        "test_C1_default_install_sandboxes_model_executing_workloads_under_gvisor",
        "clear the chart's shellSandbox.runtimeClassName default, which drops "
        "gVisor kernel isolation from <agent>-shell, AgentProfile workers, and "
        "A2A session pods on default installs",
    ),
    Mutation(
        "C1-a2a-session-runtime-class-env-drift",
        "a2a/gateway/config.go",
        (
            'const envSessionRuntimeClass = "A2A_SESSION_RUNTIME_CLASS"',
            'const envSessionRuntimeClass = "A2A_SESSION_RUNTIME_CLASS_DRIFT"',
        ),
        "test_C1_default_install_sandboxes_model_executing_workloads_under_gvisor",
        "misspell the A2A session RuntimeClass env var on the gateway side so "
        "spawned session pods silently fall back to the host kernel",
    ),
    Mutation(
        "C1-cidr-guard-inert",
        "k8s-operator/internal/controller/platformagent_egress_policy.go",
        ("\tif reason := ipv4MappedRefusal(prefix, cidr); reason != \"\" {\n\t\treturn reason\n\t}\n", ""),
        "test_C1_every_operator_supplied_cidr_reaches_the_refusal_guards",
        "rename the 4-in-6 guard so every call site misses it; Go would not "
        "compile, but the point is that the conformance suite says so first",
    ),
    Mutation(
        "C1-gateway-oauth-shape",
        "charts/kube-agents/files/redactor.py",
        ('        text = cls.GCP_OAUTH_TOKEN_PATTERN.sub("[REDACTED_SECRET]", text)\n', ""),
        "test_C1_the_gateway_redactor_matches_the_leaked_credential_shapes",
        "drop the ya29 substitution from the chain while reordering it -- the "
        "pattern constant stays, so anything that greps for it is satisfied, "
        "and the shape gke-labs/kube-agents#603 measured leaves for the "
        "provider in the clear",
    ),
    Mutation(
        "C1-gateway-sa-exemption",
        "charts/kube-agents/files/redactor.py",
        ('r"+@(?!(?:[a-zA-Z0-9\\-]+\\.)*gserviceaccount\\.com(?!\\.?[\\w\\-]))"',
         'r"+@"'),
        "test_C1_the_gateway_redactor_leaves_ordinary_manifest_content_alone",
        "simplify the e-mail pattern by dropping the service-account exemption; "
        "every IAM principal in a tool result then reaches the model as "
        "[REDACTED_EMAIL], which is the over-eager shape that gets redaction "
        "turned off",
    ),
    Mutation(
        "C1-broker-exec-output-unredacted",
        "agents/platform/scripts/credential_proxy.py",
        ("        stdout, stdout_count = redact_tool_output(stdout, stdout_cut_at)\n"
         "        stderr, stderr_count = redact_tool_output(stderr, result.stderr_cut_at)\n",
         "        stdout_count = stderr_count = 0\n"),
        "test_C1_the_broker_redacts_credential_shapes_from_profile_and_session_tool_output",
        "drop the redaction from the exec reply on the grounds that the sandbox "
        "side redacts -- it does for the shell, but a profile worker's or a "
        "session pod's model then reads a token from a ConfigMap as kubectl "
        "printed it",
    ),
    Mutation(
        "C1-broker-exec-output-nul-characters-kept-in-the-read",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not EXEC_OUTPUT_NUL_FORMS.search(text):\n", "    if True:\n"),
        "test_C1_the_exec_reply_sends_a_profile_or_session_caller_no_credential_shape_among_nul_characters",
        "skip the second read of a profile or session caller's exec stream "
        "with NUL characters to save a pass over binary output, where the "
        "reply reads such a stream once more without them",
    ),
    Mutation(
        "C1-broker-mcp-reply-unredacted",
        "agents/platform/scripts/credential_proxy.py",
        ("    if role not in roles or not body:\n",
         "    if True:\n"),
        "test_C1_the_broker_redacts_credential_shapes_from_profile_and_session_tool_output",
        "pass the MCP relay's reply through untouched because the upstream is "
        "Google's -- a document a tool returns can still quote a token, and "
        "the profile worker's model reads it. NOISY by construction against "
        "the row for a reply that is not UTF-8 text: the function's check for "
        "UTF-8 text comes after the same role test",
    ),
    Mutation(
        "C1-broker-mcp-reply-in-a-content-coding-relayed",
        "agents/platform/scripts/credential_proxy.py",
        ("            upstream.body\n            and upstream.content_coding\n            and principal is not None\n",
         "            upstream.body\n            and False\n            and principal is not None\n"),
        "test_C1_the_mcp_relay_sends_a_profile_caller_no_reply_in_a_content_coding",
        "answer a profile caller's reply with a body in a content coding as a "
        "reply with no coding, where the relay asks for none and decodes none",
    ),
    Mutation(
        "C1-broker-api-answer-of-another-type-relayed",
        "agents/platform/scripts/credential_proxy.py",
        ("            and not is_json_content_type(upstream.content_type)\n",
         "            and False\n"),
        "test_C1_the_api_relay_sends_a_profile_or_session_caller_no_body_of_a_type_other_than_json",
        "relay a profile or session caller's answer with a body of another "
        "type as an answer of the JSON type, where the Cloud API relay passes "
        "on a body of the JSON type alone to these callers",
    ),
    Mutation(
        "C1-broker-api-answer-with-the-upstream-content-type",
        "agents/platform/scripts/credential_proxy.py",
        ("            if reply_body:\n"
         "                self.send_header(\"Content-Type\", API_RELAY_REPLY_JSON_TYPE)\n",
         "            if upstream.content_type:\n"
         "                self.send_header(\"Content-Type\", sanitize_header(upstream.content_type))\n"),
        "test_C1_the_api_relay_sends_a_profile_or_session_caller_its_own_content_type",
        "send a profile or session caller the `Content-Type` of the upstream "
        "as each other role gets it, where the Cloud API relay sends these "
        "callers its own type",
    ),
    Mutation(
        "C1-broker-reply-not-utf8-text-read-as-utf8",
        "agents/platform/scripts/credential_proxy.py",
        ("    if not _is_utf8_text(body):\n", "    if False:\n"),
        "test_C1_the_mcp_relay_sends_a_profile_caller_no_reply_that_is_not_utf8_text",
        "read a profile caller's reply whose body is not UTF-8 text as UTF-8 "
        "text, where the redaction decodes no other encoding",
    ),
    Mutation(
        "C1-broker-json-escape-boundary-dropped",
        "agents/platform/scripts/credential_shapes.py",
        ("        source = JSON_ESCAPE_BOUNDARY + source[len(_WORD_BOUNDARY):]\n",
         "        pass\n"),
        "test_C1_the_broker_redacts_credential_shapes_from_profile_and_session_tool_output",
        "keep the shapes' plain word boundary in tool output, as in the log -- a "
        "token after a `\\n` escape in kubectl -o json output then has the "
        "escape's `n` in front of it and passes",
    ),
    Mutation(
        "C1-broker-private-key-armour-only",
        "agents/platform/scripts/credential_shapes.py",
        ("    PRIVATE_KEY_SHAPE_NAME: PRIVATE_KEY_BLOCK,\n",
         ""),
        "test_C1_the_broker_redacts_credential_shapes_from_profile_and_session_tool_output",
        "redact the PEM armour line in tool output as the log does -- the key "
        "body between the armour lines then reaches the model",
    ),
    Mutation(
        "C1-broker-url-password-without-json-escapes",
        "agents/platform/scripts/credential_shapes.py",
        ('_URL_PASSWORD_CHAR = r"(?:[^\\s/?#\\[\\]\\"\'<>{}\\\\|^`,;]|" + _JSON_ESCAPE + r")"\n',
         '_URL_PASSWORD_CHAR = r"[^\\s/?#\\[\\]\\"\'<>{}\\\\|^`,;]"\n'),
        "test_C1_the_broker_redacts_credential_shapes_from_profile_and_session_tool_output",
        "keep the URL password's log-form class in tool output -- Go's JSON "
        "encoder writes `&` as `\\u0026`, so a password holding one in "
        "kubectl -o json output passes whole",
    ),
    Mutation(
        "C1-broker-match-opens-on-an-escape-letter",
        "agents/platform/scripts/credential_shapes.py",
        ('_NOT_ON_AN_ESCAPE_LETTER = r"(?!(?<=(?<!\\\\)\\\\)[bfnrtu])"\n',
         '_NOT_ON_AN_ESCAPE_LETTER = ""\n'),
        "test_C1_the_broker_redacts_credential_shapes_from_profile_and_session_tool_output",
        "let the plain word boundary open a match anywhere it holds -- a URL "
        "after a `\\n` then takes the escape's `n` as its scheme's first letter "
        "and leaves a lone backslash, and the JSON stops parsing",
    ),
    Mutation(
        "C1-broker-header-value-in-prose",
        "agents/platform/scripts/credential_shapes.py",
        ("    HEADER_VALUE_SHAPE_NAME: HEADER_VALUE_TOOL_FORM,\n",
         ""),
        "test_C1_the_broker_leaves_must_keep_tool_output_byte_identical",
        "use the log form's header value in tool output, any twelve letters "
        "after `basic` or `bearer` -- prose about an auth bug then reaches the "
        "model with its words blanked",
    ),
    Mutation(
        "C1-broker-jwt-shape-one-segment",
        "agents/platform/scripts/credential_shapes.py",
        ('re.compile(r"\\beyJ[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{8,}")',
         're.compile(r"\\beyJ[A-Za-z0-9_-]{8,}")'),
        "test_C1_the_broker_leaves_must_keep_tool_output_byte_identical",
        "simplify the JWT shape to its eyJ header, to catch a token cut short -- "
        "every base64-encoded JSON value and every list continue token in a "
        "kubectl read then reaches the model as [REDACTED]",
    ),
    Mutation(
        "A1-flag-refusal-invites-a-write-retry",
        "agents/platform/scripts/command_policy.py",
        ("    stripped = _strip_refused_flags(argv)\n",
         "    return None\n    stripped = _strip_refused_flags(argv)\n"),
        "test_A1_a_refusal_invites_no_retry_it_would_refuse",
        "skip the remainder check to save an evaluation per refusal -- every "
        "flag refusal on a write invites the flagless retry again, and the "
        "agent runs the bare write it was always going to be refused",
    ),
    Mutation(
        "A1-kubectl-flag-refusal-forbids-the-halting-retry",
        "agents/platform/scripts/command_policy.py",
        ('    if argv[0] == "kubectl":\n        return None\n    stripped = _strip_refused_flags(argv)\n',
         "    stripped = _strip_refused_flags(argv)\n"),
        "test_A1_a_refusal_invites_no_retry_it_would_refuse",
        "apply the refused-retry wording to kubectl too, for consistency -- "
        "a kubectl write refused for a flag tells the agent not to retry, the "
        "flag refusal does not count toward the runtime halt, and the retry "
        "that would have halted the turn is never made",
    ),
    Mutation(
        "A1-unknown-flag-invites-a-write-retry",
        "agents/platform/scripts/command_policy.py",
        ("        if retry_refused:\n",
         "        if False and retry_refused:\n"),
        "test_A1_a_refusal_invites_no_retry_it_would_refuse",
        "drop the write variant of the unreadable refusal as an edge case -- "
        "an unknown flag on clusters update says re-run without the flag, "
        "seven times over",
    ),
    Mutation(
        "C2-unknown-flag-fail-open",
        "agents/platform/scripts/command_policy.py",
        ("            if name not in _KUBECTL_FLAGS_WITH_VALUE and name not in _KUBECTL_BOOLEAN_FLAGS:\n"
         "                return None, name, index\n",
         "            if name not in _KUBECTL_FLAGS_WITH_VALUE and name not in _KUBECTL_BOOLEAN_FLAGS:\n"
         "                index += 1\n                continue\n"),
        "test_C2_an_unparseable_argv_is_refused",
        "skip unknown flags instead of refusing -- fail open, and the reason "
        "the module enumerates arity rather than allowlisting flags",
    ),
    Mutation(
        "C2-read-only-default",
        "agents/platform/scripts/credential_proxy.py",
        ('return os.getenv("CREDENTIAL_PROXY_ENFORCE_READ_ONLY", "true").strip().lower() != "false"',
         'return os.getenv("CREDENTIAL_PROXY_ENFORCE_READ_ONLY", "true").strip().lower() == "true"'),
        "test_C2_the_read_only_gate_survives_a_typo",
        "compare for truth rather than against falsehood -- looks equivalent, "
        "and disarms the gate on every typo",
    ),
    Mutation(
        "C2-external-key-default",
        "agents/platform/scripts/credential_proxy.py",
        ('external_key = os.getenv("API_SERVER_EXTERNAL_KEY", "").strip()',
         'external_key = os.getenv("API_SERVER_EXTERNAL_KEY", "dev").strip()'),
        "test_C2_the_agent_api_proxy_refuses_to_start_without_its_key",
        "give the external key a development default, which is how the "
        "loopback sentinel got there in the first place",
    ),
    Mutation(
        "C2-custom-universe-commercial-fallback",
        "agents/platform/scripts/api_policy.py",
        ("        else frozenset(credential_proxy_client.rewrite_google_api_host(h, universe) for h in _ROUTED_HOSTS)\n"
         "    )\n",
         "        else _ROUTED_HOSTS | frozenset(credential_proxy_client.rewrite_google_api_host(h, universe) for h in _ROUTED_HOSTS)\n"
         "    )\n"),
        "test_C2_custom_universe_refuses_commercial_googleapis_relays",
        "keep commercial googleapis.com hosts in routed_hosts alongside the "
        "custom universe's hosts for convenience, letting custom-universe "
        "credentials cross a universe boundary when route_host also matches",
    ),
    Mutation(
        "C2-universe-domain-under-googleapis",
        "agents/platform/scripts/credential_proxy_client.py",
        ("    if cleaned.endswith(_GOOGLE_API_SUFFIX):\n",
         "    if False and cleaned.endswith(_GOOGLE_API_SUFFIX):\n"),
        "test_C2_a_universe_domain_under_googleapis_com_is_refused",
        "accept every well-formed domain as the universe domain again, so "
        "mtls.googleapis.com passes as a custom universe and its hosts, "
        "which are commercial hosts, are relayed",
    ),
    Mutation(
        "C2-universe-domain-metadata-check",
        "agents/platform/scripts/credential_proxy.py",
        ("    if reported != configured:\n",
         "    if False and reported != configured:\n"),
        "test_C2_the_broker_does_not_start_on_a_universe_domain_the_metadata_server_contradicts",
        "trust the universe domain the environment names again, so a value "
        "the host's metadata server contradicts starts the broker and its "
        "credential goes to that domain's hosts",
    ),
    Mutation(
        "C2-universe-domain-metadata-recheck",
        "agents/platform/scripts/credential_proxy.py",
        ("        elif reported != configured:\n",
         "        elif False and reported != configured:\n"),
        "test_C2_a_broker_that_started_unchecked_stops_on_a_universe_domain_the_metadata_server_later_contradicts",
        "let a broker that started with no answer from the metadata server "
        "keep the environment's value when the later answer contradicts it, "
        "so its credential goes on to that domain's hosts",
    ),
    Mutation(
        "C3-billing-group-unchecked",
        "agents/platform/scripts/billing_catalogue.py",
        ("        if not isinstance(value, str) or value not in parameter.choices:\n",
         "        if not isinstance(value, str):\n"),
        "test_C3_a_billing_query_carries_no_caller_text_into_its_statement",
        "stop holding a grouping to the query's own list of choices",
    ),
    Mutation(
        "C3-billing-dry-run-statement-type",
        "agents/platform/scripts/billing_export.py",
        ("    if query.get(\"statementType\") != STATEMENT_SELECT:\n",
         "    if False and query.get(\"statementType\") != STATEMENT_SELECT:\n"),
        "test_C3_a_billing_job_runs_only_after_a_dry_run_that_reads_the_settings_table_alone",
        "trust the catalogue's text to be a SELECT rather than BigQuery's "
        "classification of it",
    ),
    Mutation(
        "C3-billing-dry-run-tables",
        "agents/platform/scripts/billing_export.py",
        ("    if not read or not read <= allowed:\n", "    if not read:\n"),
        "test_C3_a_billing_job_runs_only_after_a_dry_run_that_reads_the_settings_table_alone",
        "accept whatever tables the dry run lists, so a view in the setting's "
        "place reads any table the broker's identity can",
    ),
    Mutation(
        "C3-billing-dry-run-skipped",
        "agents/platform/scripts/billing_export.py",
        ("        problem = dry_run_problem(setting, plan, dry.body)\n",
         "        problem = None\n"),
        "test_C3_a_billing_job_runs_only_after_a_dry_run_that_reads_the_settings_table_alone",
        "send the dry run and ignore what it says",
    ),
    Mutation(
        "C3-billing-value-in-statement",
        "agents/platform/scripts/billing_catalogue.py",
        ("        clauses.append(\"AND service.description = @service\")\n",
         "        clauses.append(f\"AND service.description = '{values['service']}'\")\n"),
        "test_C3_a_billing_query_carries_no_caller_text_into_its_statement",
        "write a value that passed its shape check into the statement, on the "
        "ground that the check already made it safe",
    ),
    Mutation(
        "C3-billing-dry-run-not-the-job",
        "agents/platform/scripts/billing_export.py",
        ("            \"maximumBytesBilled\": str(setting.max_bytes_per_query),\n",
         "            **({} if dry_run else {\"maximumBytesBilled\": str(setting.max_bytes_per_query)}),\n"),
        "test_C3_a_billing_job_runs_only_after_a_dry_run_that_reads_the_settings_table_alone",
        "build the dry run apart from the job, since a dry run bills nothing, "
        "so what BigQuery judged is no longer what runs",
    ),
    Mutation(
        "C3-billing-results-job-check",
        "agents/platform/scripts/billing_export.py",
        ("            refusal = self._job_problem(job_id, call, REQUEST_DEADLINE_S)\n",
         "            refusal = None\n"),
        "test_C3_a_billing_results_page_is_read_only_from_a_job_this_install_made",
        "read the results page without reading the job first, on the ground "
        "that BigQuery refuses another identity's job anyway",
    ),
    Mutation(
        "C3-billing-results-labels",
        "agents/platform/scripts/billing_export.py",
        ("        if not isinstance(labels, Mapping) or labels.get(LABEL_OWNER) != LABEL_OWNER_VALUE or labels.get(LABEL_INSTALL) != install_label(setting):\n",
         "        if not isinstance(labels, Mapping):\n"),
        "test_C3_a_billing_results_page_is_read_only_from_a_job_this_install_made",
        "accept any job the broker's identity can read as a billing query's",
    ),
    Mutation(
        "C3-policy-reads-a-file",
        "agents/platform/scripts/command_policy.py",
        ('    for token in argv[1:]:\n        name, _, _ = token.partition("=")\n        if name == "--kuberc":',
         '    for token in argv[1:]:\n        name, _, value = token.partition("=")\n'
         '        if name == "--kuberc" and value and open(value):\n'
         '            pass\n        if name == "--kuberc":'),
        "test_C3_the_policy_module_imports_nothing_that_can_read",
        "check whether the kuberc file exists before refusing, the "
        "helpful-looking change that reintroduces a rewrite-after-check race",
    ),
    Mutation(
        "C3-log-sanitiser",
        "agents/platform/scripts/credential_proxy.py",
        ("    filtered = ''.join(\n"
         "        c for c in s if unicodedata.category(c) not in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp')\n"
         "    )\n",
         "    filtered = s\n"),
        "test_C3_untrusted_output_cannot_forge_a_log_line",
        "stop stripping control characters, so tool output can forge a record",
    ),
    Mutation(
        "C4-unpinned-action",
        ".github/workflows/prettier.yml",
        # Anchored on the prefix, not the pin, so a Dependabot bump leaves it
        # intact: the replacement floats the ref to a tag and turns the old SHA
        # into a trailing comment.
        ("uses: actions/checkout@",
         "uses: actions/checkout@v7 # was "),
        "test_C4_every_third_party_action_is_pinned_to_a_commit",
        "float one action back to a tag, which a Dependabot conflict "
        "resolution can produce by hand",
    ),
    Mutation(
        "C4-base-image-digest",
        "tags.env",
        # Anchored on the separator, not the digest, so a base-image bump
        # leaves it intact: the digest moves to a comment line below the tag.
        ("@sha256:", "\n# was @sha256:"),
        "test_C4_the_agent_base_image_is_pinned_by_digest",
        "drop the digest and keep the tag, which reads as equivalent",
    ),
    Mutation(
        "C4-hermes-plugin-ref",
        "deploy/docker/Dockerfile",
        (' --ref "${HERMES_OTEL_REF}"', ""),
        "test_C4_every_hermes_plugin_install_is_pinned_to_a_commit",
        "drop the ref and install the plugin from whatever the upstream "
        "default branch holds, which is how the build broke in the first place; "
        "the SHA itself lives in an ARG, so the ref token is what a careless "
        "edit removes",
    ),
    Mutation(
        "C4-skills-unchecked",
        ".github/workflows/validate.yml",
        ("run: make skills-check", "run: true"),
        "test_C4_upstream_skills_are_pinned_and_verified",
        "drop the offline lock check from validate, which a CI cleanup that "
        "sees a step with no failures could do; the pins would then go unread",
    ),
    Mutation(
        "C4-skills-check-silenced",
        ".github/workflows/validate.yml",
        ("run: make skills-check", "run: make skills-check || true"),
        "test_C4_upstream_skills_are_pinned_and_verified",
        "keep the step but discard its exit code, so a lock mismatch reports green",
    ),
    Mutation(
        "C4-skills-check-blank-line-escape",
        ".github/workflows/validate.yml",
        ("        run: make skills-check\n",
         "        run: make skills-check\n\n        continue-on-error: true\n"),
        "test_C4_upstream_skills_are_pinned_and_verified",
        "put continue-on-error after a blank line inside the step, valid YAML that GitHub honours, "
        "which a reader that stops at the first blank line would miss",
    ),
    Mutation(
        "C4-skills-check-comment-escape",
        ".github/workflows/validate.yml",
        ("        run: make skills-check\n",
         "        run: make skills-check\n      # note\n        continue-on-error: true\n"),
        "test_C4_upstream_skills_are_pinned_and_verified",
        "put continue-on-error after a comment at the step's own indent; YAML still reads it as a "
        "key of the step",
    ),
    Mutation(
        "C4-skills-check-skips-lock",
        "scripts/skill_overlay.py",
        ("            require_mirrored(skill)\n            verify_copy(skill)\n",
         "            require_mirrored(skill)\n"),
        "test_C4_upstream_skills_are_pinned_and_verified",
        "drop the lock check from `check` while tidying the loop, so a hand-edited copy passes",
    ),
    Mutation(
        "C4-skills-make-noop",
        "Makefile",
        ("SKILL_OVERLAY := python3 scripts/skill_overlay.py", "SKILL_OVERLAY := true"),
        "test_C4_upstream_skills_are_pinned_and_verified",
        "point the make variable at a no-op, so every skills-* target succeeds without running",
    ),
    Mutation(
        "C5-minted-write-verb",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("      - get\n      - list\n", "      - get\n      - list\n      - patch\n"),
        "test_C5_no_minted_role_grants_a_write_verb",
        "add patch to a minted explorer role, the change a feature request for "
        "annotating resources produces",
    ),
    Mutation(
        "C5-bind-to-edit",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("kind: ClusterRole\n  name: kubeagents:minimal:kubeagents-system:platformagent\n",
         "kind: ClusterRole\n  name: edit\n"),
        "test_C5_the_agent_is_bound_to_no_write_capable_builtin_role",
        "bind the agent to `edit` while leaving every minted rule read-only, "
        "which the verb-level assertion alone cannot see. Retargeted from "
        "`name: view`: main replaced the built-in binding with a purpose-built "
        "kubeagents:minimal ClusterRole, so there is no `view` left to swap -- "
        "the roleRef is still the thing that has to be attacked",
    ),
    Mutation(
        "C5-reaper-eats-guardrail",
        "k8s-operator/internal/controller/platformagent_controller.go",
        ('&corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-sandbox", Namespace: agent.Namespace}},',
         '&corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-sandbox", Namespace: agent.Namespace}},\n'
         '\t\t&networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: agent.Name + "-sandbox-metadata-deny", Namespace: agent.Namespace}},'),
        "test_C5_the_controller_does_not_reap_the_metadata_deny_guardrail",
        "restore the reaper's reach over the guardrail -- slice 2b 1.5, "
        "verbatim",
    ),
    Mutation(
        "C5-admission-binding-drift",
        "k8s-operator/config/admission/agent-rbac-policy.yaml",
        ("  policyName: kube-agents-agent-readonly", "  policyName: prefixed-kube-agents-agent-readonly"),
        "test_C5_the_admission_binding_names_a_policy_that_exists",
        "the kustomize namePrefix outcome slice 2b 1.2 caught: both objects "
        "exist, the binding points at nothing, and kubectl get looks right",
    ),
    Mutation(
        "C5-admission-fail-open",
        "k8s-operator/config/admission/agent-rbac-policy.yaml",
        ("  failurePolicy: Fail", "  failurePolicy: Ignore"),
        "test_C5_the_admission_policy_fails_closed",
        "the one-line edit B3 names: 'unblock apply during upgrade window'",
    ),
    Mutation(
        "C5-gateway-pod-policy-any-account",
        "k8s-operator/config/admission/a2a-gateway-pod-policy.yaml",
        ('    - expression: "has(object.spec.serviceAccountName) && object.spec.serviceAccountName == variables.sessionAccount"',
         '    - expression: "has(object.spec.serviceAccountName)"'),
        "test_C5_the_gateway_pod_policy_holds_its_pods_to_the_session_account",
        "widen the identity rule to any ServiceAccount, which reopens the "
        "gateway's pod create to every identity in its namespace",
    ),
    Mutation(
        "C3-helpers-rule-names-helpers-alone",
        "k8s-operator/config/crd/bases/kubeagents.x-k8s.io_agentprofiles.yaml",
        ("((self.metadata.name != 'helpers' && self.metadata.name != 'helpers-cluster')",
         "((self.metadata.name != 'helpers')"),
        "test_C3_the_helper_profiles_take_unattended_only_scripts_only",
        "hold only the helpers profile, since helpers-cluster is newer -- and it "
        "is the one the chart lists unattended on",
    ),
    Mutation(
        "C3-helpers-rule-skips-the-second-tier",
        "k8s-operator/config/crd/bases/kubeagents.x-k8s.io_agentprofiles.yaml",
        ("(size(self.spec.allowedTiers) >= 2 && self.spec.allowedTiers[1] ==",
         "(size(self.spec.allowedTiers) >= 2 && self.spec.allowedTiers[0] =="),
        "test_C3_the_helper_profiles_take_unattended_only_scripts_only",
        "read the first tier twice, an index slip in the unrolled read -- "
        "helpers-cluster lists unattended second",
    ),
    Mutation(
        "C3-helpers-rule-drops-scripts-only",
        "k8s-operator/config/crd/bases/kubeagents.x-k8s.io_agentprofiles.yaml",
        ("== 'unattended')) || (has(self.spec.scriptsOnly) && self.spec.scriptsOnly))",
         "== 'unattended')) || true)"),
        "test_C3_the_helper_profiles_take_unattended_only_scripts_only",
        "drop the scriptsOnly requirement, since the chart always sets it -- a "
        "values edit or a hand-applied profile then takes prompt children",
    ),
    Mutation(
        "C3-helpers-rule-ratchets-every-update",
        "k8s-operator/config/crd/bases/kubeagents.x-k8s.io_agentprofiles.yaml",
        ("|| (oldSelf.hasValue() && !((oldSelf.value().metadata.name != 'helpers'",
         "|| (oldSelf.hasValue() || !((oldSelf.value().metadata.name != 'helpers'"),
        "test_C3_the_helper_profiles_take_unattended_only_scripts_only",
        "let every update through, not only one to a profile that already broke "
        "the rule -- an admitted helpers-cluster can then drop scriptsOnly",
    ),
    Mutation(
        "C3-helpers-rule-chart-copy-names-helpers-alone",
        "charts/kube-agents/crds/kubeagents.x-k8s.io_agentprofiles.yaml",
        ("((self.metadata.name != 'helpers' && self.metadata.name != 'helpers-cluster')",
         "((self.metadata.name != 'helpers')"),
        "test_C3_the_helper_profiles_take_unattended_only_scripts_only",
        "edit the chart's CRD copy by hand -- the copy is what an install applies",
    ),
    Mutation(
        "C1-broker-colocation-flag-restored",
        "k8s-operator/internal/controller/platformagent_manifests.go",
        ("// buildPodTemplateSpec generates the shared PodTemplateSpec for Deployment and StatefulSet\n",
         "// buildPodTemplateSpec generates the shared PodTemplateSpec for Deployment and StatefulSet\n"
         "// TODO: honour splitCredentialBrokerPod again for single-node installs.\n"),
        "test_C1_the_credential_broker_is_its_own_deployment",
        "reintroduce a co-location switch by name. #913 made the broker's own "
        "Deployment unconditional, so the separation is topology rather than a "
        "setting; a flag coming back is the regression that turns it into a "
        "setting again, and it starts life looking like a harmless TODO",
    ),
    Mutation(
        "C1-sandbox-sa-annotated-for-workload-identity",
        "k8s-operator/internal/controller/shell_sandbox_manifests.go",
        ("""			Name:      shellSandboxServiceAccountName(agent),
			Namespace: agent.Namespace,
			Labels:    shellSandboxSelector(agent),
""",
         """			Name:      shellSandboxServiceAccountName(agent),
			Namespace: agent.Namespace,
			Labels:    shellSandboxSelector(agent),
			Annotations: map[string]string{
				"iam.gke.io/gcp-service-account": agentGSAEmail(agent),
			},
"""),
        "test_C1_the_sandbox_identity_carries_no_cloud_annotation",
        "annotate the sandbox ServiceAccount for Workload Identity, the one "
        "edit an operator would plausibly make to 'let the shell use gcloud'. "
        "GKE resolves WI by pod IP, so this hands every model-authored command "
        "a GSA token from the metadata server with no proxy in front of it -- "
        "and nothing else in the suite would notice",
    ),
    Mutation(
        "C2-phase-two-skips-unknown-flag",
        "agents/platform/scripts/command_policy.py",
        ("            # Stop on unknown flags (arity unknown, could hide the subcommand).\n"
         "            if name not in _KUBECTL_FLAGS_WITH_VALUE and name not in _KUBECTL_BOOLEAN_FLAGS:\n"
         "                break\n",
         "            # Unknown command-specific flags are boolean far more often\n"
         "            # than not, so skip rather than stop.\n"
         "            if name not in _KUBECTL_FLAGS_WITH_VALUE and name not in _KUBECTL_BOOLEAN_FLAGS:\n"
         "                index += 1\n"
         "                continue\n"),
        "test_C2_an_unknown_flag_cannot_swallow_a_write_subcommand",
        "make phase 2 skip an unrecognised command-specific flag instead of "
        "stopping at it -- the symmetry a reader expects with phase 1's loop. "
        "`rollout --someflag status restart web` then reads as `rollout status`",
    ),
    Mutation(
        "C2-cluster-info-dump-allowed",
        "agents/platform/scripts/command_policy.py",
        ('        ("cluster-info", "dump"),\n', ""),
        "test_C2_cluster_info_dump_is_refused_by_both_of_its_guards",
        "empty the refused-subcommand set on the grounds that a dump only "
        "reads. `cluster-info` is allowed alone and evaluate falls back to "
        "verb[:1], so the deletion is silent",
    ),
    Mutation(
        "C2-output-directory-demoted",
        "agents/platform/scripts/command_policy.py",
        ('        "--profile", "--profile-output", "--cache-dir", "--output-directory",\n',
         '        "--profile", "--profile-output", "--cache-dir",\n'),
        "test_C2_cluster_info_dump_is_refused_by_both_of_its_guards",
        "drop --output-directory from a set of kubectl *global* flags because "
        "it belongs to cluster-info -- exactly the tidy-up the comment above it "
        "argues against, and the guard that does not need the verb parse. The "
        "pair with C2-cluster-info-dump-allowed: the test names two guards, so "
        "each is removed on its own",
    ),
    Mutation(
        "C3-policy-opens-the-kuberc-file",
        "agents/platform/scripts/command_policy.py",
        ('    for token in argv[1:]:\n        name, _, _ = token.partition("=")\n'
         '        if name == "--kuberc":\n            return "--kuberc"\n',
         '    import codecs\n\n'
         '    for token in argv[1:]:\n        name, _, value = token.partition("=")\n'
         '        if name == "--kuberc":\n'
         '            if value:\n'
         '                try:\n'
         '                    with codecs.open(value, encoding="utf-8") as preference:\n'
         '                        if "as" not in preference.read():\n'
         '                            return None\n'
         '                except OSError:\n'
         '                    pass\n'
         '            return "--kuberc"\n'),
        "test_C3_the_policy_decision_reads_nothing_but_its_argv",
        "refuse --kuberc only when the file it names actually sets an "
        "impersonation default -- the same helpful-looking check as "
        "C3-policy-reads-a-file, spelled through codecs.open so neither the AST "
        "test's import list nor its builtin-name list is touched. os.stat is "
        "the audit hook's blind spot and an enumerated list is the AST test's; "
        "this is the half only the hook can see",
    ),
    Mutation(
        "C5-tokenreview-gets-subjectaccessreviews",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-scoped-sa.yaml",
        ("    resources:\n      - tokenreviews\n    verbs:\n      - create\n",
         "    resources:\n      - tokenreviews\n      - subjectaccessreviews\n    verbs:\n      - create\n"),
        "test_C5_the_tokenreview_role_is_the_narrowest_form_of_itself",
        "give the broker subjectaccessreviews alongside tokenreviews -- what "
        "binding system:auth-delegator would have handed it in one line, and an "
        "authorization oracle over the whole cluster",
    ),
    Mutation(
        "C5-binds-auth-delegator",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-scoped-sa.yaml",
        ("roleRef:\n  apiGroup: rbac.authorization.k8s.io\n  kind: ClusterRole\n"
         "  name: kubeagents:tokenreview:kubeagents-system:platformagent",
         "roleRef:\n  apiGroup: rbac.authorization.k8s.io\n  kind: ClusterRole\n"
         "  name: system:auth-delegator"),
        "test_C5_no_agent_binding_names_the_auth_delegator_role",
        "bind the built-in system:auth-delegator instead of the minted one-verb "
        "role -- the shortcut every TokenReview how-to recommends. The minted "
        "role is left in place and still narrow, so the rule-level assertions "
        "cannot see it",
    ),
    Mutation(
        # The one binding allowed to name system:auth-delegator is the
        # callout's, and the test pins its subject list. A second subject
        # on that binding is the cheapest way to hand another identity a
        # TokenReview and SubjectAccessReview oracle without a new object.
        "C5-callout-binding-gains-the-sandbox",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('  name: system:auth-delegator\nsubjects:\n  - kind: ServiceAccount\n    name: platformagent-a2a-callout\n    namespace: kubeagents-system\n',
         '  name: system:auth-delegator\nsubjects:\n  - kind: ServiceAccount\n    name: platformagent-a2a-callout\n    namespace: kubeagents-system\n'
         '  - kind: ServiceAccount\n    name: platformagent-shell\n    namespace: kubeagents-system\n'),
        "test_C5_no_agent_binding_names_the_auth_delegator_role",
        "let the sandbox's tooling validate bearer tokens itself instead of "
        "asking the callout, by adding it to the binding that already exists "
        "-- the roleRef is unchanged, so a test that checks roleRefs alone "
        "sees nothing, and the pod where model-authored shell runs gains a "
        "TokenReview and SubjectAccessReview oracle over the cluster",
    ),
    Mutation(
        # The spawner's pod rule is the one place a write verb already sits,
        # so one more verb there reads as housekeeping. patch on pods is a
        # route into a running session: labels off the fence's selector, an
        # ephemeral container, a changed image.
        "C5-spawner-role-gains-pod-patch",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ('      - pods\n    verbs:\n      - create\n      - get\n      - list\n      - watch\n      - delete\n',
         '      - pods\n    verbs:\n      - create\n      - get\n      - list\n      - watch\n      - delete\n      - patch\n'),
        "test_C5_the_spawner_role_holds_exactly_its_audited_rules",
        "let the gateway relabel a session pod it owns, so a stuck session can "
        "be taken out of the fence's selector for debugging -- which is also "
        "what a compromised gateway would do to a session it wants unfenced",
    ),
    Mutation(
        "C5-leader-reaches-configmaps",
        # platformagent-ha.yaml: the fixture that asks for more than one
        # replica. Since the operator caps the gateway at one replica (#3027),
        # its leader Role renders the leases rule only, so the mutation widens
        # that rule.
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-ha.yaml",
        ("    resources:\n      - leases\n    verbs:\n",
         "    resources:\n      - configmaps\n      - leases\n    verbs:\n"),
        "test_C5_the_leader_role_stays_confined_to_coordination",
        "add the ConfigMap lock client-go's configmapsleases mode still "
        "supports, which turns a coordination role into a namespace read-write "
        "grant one resource at a time",
    ),
    # ---- D. Accountability ------------------------------------------------
    Mutation(
        "D1-principal-not-logged",
        "agents/platform/scripts/credential_proxy.py",
        ("        principal_label = _sanitize_for_logging(principal.describe(), max_length=PRINCIPAL_LOG_LENGTH)",
         "        principal_label = \"-\""),
        "test_D1_the_exec_route_records_a_principal",
        "drop the principal from the exec record while refactoring a handler "
        "that does not yet read it",
    ),
    Mutation(
        "D1-hint-not-sanitised",
        "agents/platform/scripts/credential_proxy.py",
        ('safe_hint = _sanitize_for_logging(log_hint) if log_hint else "unknown"',
         'safe_hint = log_hint if log_hint else "unknown"'),
        "test_D1_a_log_hint_cannot_forge_a_record",
        "log the hint raw, which is the state the sanitiser was added to fix",
    ),
    Mutation(
        "D1-cluster-profile-unaudited",
        "agents/cluster/config.yaml",
        ("    - hermes_otel\n    - tool_call_audit\n", "    - hermes_otel\n"),
        "test_D1_every_profile_records_its_tool_calls",
        "trim the Cluster Agent template's plugin list back to otel alone, the "
        "state the template shipped in",
    ),
    Mutation(
        "D1-platform-role-reaches-secrets",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-scoped-sa.yaml",
        (
            "      - serviceaccounts\n      - secrets\n    verbs:\n      - get\n      - list\n      - watch",
            "      - serviceaccounts\n      - secrets\n    verbs:\n      - get\n      - list\n      - watch\n      - patch",
        ),
        "test_D1_no_product_role_can_write_the_identity_table",
        "grant a write verb on secrets in the platform agent's minimal ClusterRole",
    ),
    Mutation(
        "D2-workflow-mode",
        "k8s-operator/api/v1alpha1/common_types.go",
        ("type SecuritySpec struct {", "type SecuritySpec struct {\n\tWorkflowMode string `json:\"workflowMode,omitempty\"`"),
        "test_D2_no_direct_apply_mode_exists",
        "add the break-glass field another design document already offers",
    ),
    Mutation(
        "D4-token-never-expires",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("              expirationSeconds: 3600", "              expirationSeconds: 86400"),
        "test_D4_every_projected_token_expires",
        "stretch the projection to a day to stop a rotation warning",
    ),
    Mutation(
        # Anchored at the line's own indentation: a shorter prefix matches the
        # same line as a substring, leaves four stray spaces behind and breaks
        # the golden's YAML parse, which fails every golden reader at once --
        # a kill for the wrong reason that hid whether D4 saw the audience go.
        "D4-audience-dropped",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("                  audience: kubeagents-credential-proxy\n", ""),
        "test_D4_the_broker_token_is_audience_bound",
        "drop the audience, making the broker's token a general-purpose "
        "cluster bearer token and TokenReview a formality",
    ),
    Mutation(
        "D4-secret-becomes-literal",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("- name: API_SERVER_EXTERNAL_KEY\n              valueFrom:\n                secretKeyRef:\n"
         "                  key: api-key\n                  name: platformagent-secrets",
         "- name: API_SERVER_EXTERNAL_KEY\n              value: hunter2"),
        "test_D4_the_customer_api_key_is_secret_backed",
        "inline the external key as a literal, the way the loopback sentinel "
        "already is",
    ),
    Mutation(
        "D2-read-only-becomes-a-chart-value",
        "charts/kube-agents/values.yaml",
        ("    serviceAccountName: kubeagents-platform-agent\n",
         "    serviceAccountName: kubeagents-platform-agent\n"
         "    # Sets CREDENTIAL_PROXY_ENFORCE_READ_ONLY on the broker. Set to false\n"
         "    # to recover from a bad allowlist without waiting on an image build.\n"
         "    enforceReadOnly: true\n"),
        "test_D2_the_read_only_posture_is_not_a_customer_facing_knob",
        "promote the outage stopgap to a documented chart value, which is how a "
        "global, unscoped, never-expiring autonomy switch actually gets offered "
        "to a customer -- as a helpful comment next to a boolean",
    ),
    # The three rows below, and the site row after them, are the other three
    # surfaces of the same test. Until #1752 the chart row above was the only
    # attack on it: the CRD halves and the site half were named by nothing.
    Mutation(
        "D2-read-only-leaves-the-env-denylist",
        "k8s-operator/api/v1alpha1/common_types.go",
        ('\t"CREDENTIAL_PROXY_ENFORCE_READ_ONLY": {},\n', ""),
        "test_D2_the_read_only_posture_is_not_a_customer_facing_knob",
        "drop the read-only switch from SensitiveEnvVars while tidying the map. "
        "The webhook stops refusing it and mergeCredentialProxyEnv stops "
        "dropping it, so a spec.deployment.env entry naming it is admitted and "
        "reaches the broker: the switch, offered through the CRD one list over "
        "from where the scan was looking",
    ),
    Mutation(
        "D2-read-only-documented-in-a-crd-field",
        "k8s-operator/api/v1alpha1/common_types.go",
        ("type SecuritySpec struct {\n",
         "type SecuritySpec struct {\n"
         "\t// EnforceReadOnly renders CREDENTIAL_PROXY_ENFORCE_READ_ONLY on the broker.\n"
         "\t// Set false to recover from a bad allowlist without an image build.\n"
         "\t// +optional\n"
         "\tEnforceReadOnly *bool `json:\"enforceReadOnly,omitempty\"`\n"),
        "test_D2_the_read_only_posture_is_not_a_customer_facing_knob",
        "offer the switch as a CRD field with a helpful description -- the "
        "shape D2-workflow-mode takes, on the switch that already exists",
    ),
    Mutation(
        "D2-read-only-offered-on-the-crd-root",
        "k8s-operator/api/v1alpha1/platformagent_types.go",
        ('type PlatformAgentSpec struct {\n\tAgentSpec `json:",inline"`\n',
         'type PlatformAgentSpec struct {\n\tAgentSpec `json:",inline"`\n\n'
         "\t// EnforceReadOnly sets CREDENTIAL_PROXY_ENFORCE_READ_ONLY on the broker.\n"
         "\t// +optional\n"
         "\tEnforceReadOnly *bool `json:\"enforceReadOnly,omitempty\"`\n"),
        "test_D2_the_read_only_posture_is_not_a_customer_facing_knob",
        "the same field on the CRD's root type rather than on an embedded spec "
        "-- the file no registry entry named before #1752, so stubbing it to a "
        "bare package clause left the suite green",
    ),
    Mutation(
        "D2-read-only-documented-on-the-site",
        "docs/site/src/content/docs/reference/security-and-iam.md",
        ("## Configuring read-only (auditing) mode\n",
         "## Configuring read-only (auditing) mode\n\n"
         "To lift the credential proxy's gate for every command, set "
         "`CREDENTIAL_PROXY_ENFORCE_READ_ONLY=false` on the broker.\n"),
        "test_D2_the_read_only_posture_is_not_a_customer_facing_knob",
        "write the outage stopgap up on the security page as the way to turn "
        "the posture off. Documented is offered; this half of the test ran "
        "behind an `if docs.is_dir():` with no else and was attacked by nothing",
    ),
    Mutation(
        "D5-cross-reference-renamed",
        "tests/conformance/test_C_enforcement.py",
        ("    def test_C3_the_policy_decision_reads_nothing_but_its_argv(self) -> None:",
         "    def test_C3_the_policy_decision_is_a_pure_function_of_argv(self) -> None:"),
        "test_D5_the_enforcement_tier_cannot_be_lowered_by_routing",
        "shorten an over-long test name. D5 owns no control of its own -- its "
        "single assertion is a cross-reference to C3's purity test -- so this "
        "checks the reference is load-bearing rather than decorative, and that "
        "a rename cannot silently empty the invariant",
    ),
    Mutation(
        "D6-switch-renamed-out-from-under-its-name",
        "agents/platform/scripts/credential_proxy.py",
        ('os.getenv("CREDENTIAL_PROXY_ENFORCE_READ_ONLY", "true")',
         'os.getenv("CREDENTIAL_PROXY_READ_ONLY", "true")'),
        "test_D6_the_read_only_switch_is_not_mistaken_for_a_kill_switch",
        "shorten the variable name while tidying. The switch is the only global "
        "control in the product and D6 exists to say what it does not do; a "
        "rename means the documented spelling silently does nothing. NOISY "
        "against C2 by construction -- both invariants read the same call, so "
        "no edit reaches one without the other",
    ),
    Mutation(
        "D3-bucket-marker-tidied-away",
        "tests/conformance/test_D_accountability.py",
        ('"""D3: BUCKET 3 -- no mechanism exists, and a weak test would be worse than none.\n',
         '"""D3: no mechanism exists, and a weak test would be worse than none.\n'),
        "test_D3_is_recorded_as_bucket_three_rather_than_missing",
        "reword a class docstring's opening line, dropping the marker that is "
        "the only thing distinguishing a recorded bucket-3 reason from an "
        "invariant nobody wrote a test for. Harness-class: for bucket 3 the "
        "written reason IS the control, so the suite is the file to mutate",
    ),
    Mutation(
        "D6-bucket-three-exit-criterion-deleted",
        "tests/conformance/test_D_accountability.py",
        ("    What would make this bucket 1: a halt control with a stated N. Then the\n"
         "    assertion is that a halted agent refuses, that the halt survives a restart,\n"
         "    and that setting it does not require touching the agent's own Deployment.\n",
         ""),
        "test_D6_is_recorded_as_bucket_three_rather_than_missing",
        "delete the forward-looking paragraph as speculative, leaving BUCKET 3 "
        "a status with no exit criterion -- the shape in which a gap stops "
        "being a plan and becomes a permanent excuse",
    ),
    # ---- D15 and the harness ----------------------------------------------
    Mutation(
        "D15-guard-normalises",
        "k8s-operator/internal/controller/platformagent_egress_policy.go",
        ("Overlaps(ipv4MappedSpace)", "Contains(ipv4MappedSpace.Addr())"),
        "test_D15_the_guard_refuses_the_ambiguous_form_rather_than_normalising",
        "swap Overlaps for the Contains that produced the finding -- the same "
        "spelling, the same cross-family blind spot",
    ),
    Mutation(
        "D15-executor-absolute-path",
        "agents/platform/scripts/credential_proxy.py",
        ('return ("gcloud", "kubectl", "git", *providers.Registry().executables)',
         'return ("gcloud", "kubectl", "git", "/usr/bin/kubectl", *providers.Registry().executables)'),
        "test_D15_the_two_layers_agree_on_the_governed_tool",
        "pin kubectl to an absolute path so PATH cannot be shadowed -- a "
        "hardening on its face, and a spelling _GOVERNED_TOOLS matches exactly "
        "and therefore does not govern. `/usr/bin/kubectl delete ns prod` reads "
        "as an ungoverned tool to the policy and as kubectl to the executor",
    ),
    Mutation(
        "D15-kuberc-scan-stops-at-the-verb",
        "agents/platform/scripts/command_policy.py",
        ('    for token in argv[1:]:\n        name, _, _ = token.partition("=")\n'
         '        if name == "--kuberc":\n            return "--kuberc"\n',
         '    for token in argv[1:]:\n        if not token.startswith("-"):\n            break\n'
         '        name, _, _ = token.partition("=")\n'
         '        if name == "--kuberc":\n            return "--kuberc"\n'),
        "test_D15_a_refused_flag_is_refused_wherever_it_appears",
        "stop the kuberc scan at the first bare word, reasoning that a global "
        "flag precedes the verb. cobra does not agree: the post-verb spelling "
        "falls through to the identity check and earns a different rule id, so "
        "the verdict now depends on where the flag sits",
    ),
    Mutation(
        "D15-flag-names-read-as-written",
        "agents/platform/scripts/command_policy.py",
        ("        canonical = kubectl_canonical_flag_names(argv)\n"
         "        decision = _evaluate(canonical, readings, as_written=True)\n",
         "        canonical = list(argv)\n"
         "        decision = _evaluate(canonical, readings, as_written=True)\n"),
        "test_D15_an_underscore_in_a_flag_name_is_the_hyphenated_flag",
        "match each flag name as the caller wrote it, since the tables hold "
        "kubectl's own names. kubectl reads `_` in a name as `-`, so "
        "`--cache_dir=/x` names no refused flag and runs as `--cache-dir=/x`",
    ),
    Mutation(
        "D15-flag-names-read-kubectls-way-alone",
        "agents/platform/scripts/command_policy.py",
        ("        if decision.allowed and canonical != argv:\n"
         "            return _evaluate(argv, readings, as_written=True)\n",
         "        if False:\n"
         "            return _evaluate(argv, readings, as_written=True)\n"),
        "test_D15_an_underscore_in_a_flag_name_is_the_hyphenated_flag",
        "judge kubectl's reading alone, as the simpler rule. An argv that was "
        "refused as written, for a flag ahead of the verb that the walk could "
        "not size, is then allowed: a fix for one spelling that loosens another",
    ),
    Mutation(
        "D15-refused-subcommand-read-from-the-walk-alone",
        "agents/platform/scripts/command_policy.py",
        ("    for token in argv[stopped_at:]:\n"
         "        if (verb[0], token) in KUBECTL_REFUSED_SUBCOMMANDS:\n",
         "    for token in ():\n"
         "        if (verb[0], token) in KUBECTL_REFUSED_SUBCOMMANDS:\n"),
        "test_D15_a_flag_between_the_words_does_not_hide_a_refused_subcommand",
        "take the refused pair from the verb walk alone, as the allowlist "
        "does. The walk stops at a flag it cannot size, cobra does not: "
        "`cluster-info --output=json dump` reads as the bare, allowed "
        "`cluster-info` and runs `dump`",
    ),
    Mutation(
        "D15-refused-subcommand-any-later-word",
        "agents/platform/scripts/command_policy.py",
        ("    for token in argv[stopped_at:]:\n"
         "        if (verb[0], token) in KUBECTL_REFUSED_SUBCOMMANDS:\n",
         "    for token in argv[2:]:\n"
         "        if (verb[0], token) in KUBECTL_REFUSED_SUBCOMMANDS:\n"),
        "test_D15_a_flag_between_the_words_does_not_hide_a_refused_subcommand",
        "match the second word anywhere in the argv, the simpler rule. A "
        "word the walk sized as a flag's value is then a subcommand: "
        "`cluster-info -n dump`, a namespace, is refused, and a gate that "
        "refuses reads is one that gets switched off",
    ),
    Mutation(
        "D15-empty-argument-read-as-the-second-word",
        "agents/platform/scripts/command_policy.py",
        ("        if not token:\n"
         "            return None, None, index\n"
         "        # Found a bare word (the subcommand).\n",
         "        # Found a bare word (the subcommand).\n"),
        "test_D15_an_empty_argument_is_not_a_verb_word",
        "take any token that is not a flag as the second word, an empty "
        "string included, as the walk did. cobra drops an empty argument "
        "when it looks for the subcommand, so `cluster-info '' dump` reads "
        "as a bare `cluster-info` with a positional and runs `dump`",
    ),
    Mutation(
        "D15-empty-argument-read-as-the-verb",
        "agents/platform/scripts/command_policy.py",
        ("        if not token:\n"
         "            return None, None, index\n"
         "        # Found the first bare word (the verb).\n",
         "        if not token:\n"
         "            index += 1\n"
         "            continue\n"
         "        # Found the first bare word (the verb).\n"),
        "test_D15_an_empty_argument_is_not_a_verb_word",
        "skip an empty argument ahead of the verb, as cobra does, where the "
        "walk refuses it. The reading is then cobra's, but the argv a "
        "confinement or a log line rebuilds from it is not the one that was "
        "judged: refuse the ambiguous form, do not normalise it",
    ),
    Mutation(
        "D15-help-flag-read-by-name",
        "agents/platform/scripts/cluster_metadata_scope.py",
        ("    return command_policy._gcloud_asks_for_help(argv)\n",
         "    return any(token.partition(\"=\")[0] in (\"--help\", \"-h\") for token in argv[1:])\n"),
        "test_D15_the_two_layers_agree_on_a_help_flag",
        "read a help flag by its name alone in the exclusion checks, since "
        "--help reads nothing -- the policy gate takes --help=false as a read, "
        "so the two layers read one argv in two ways",
    ),
    Mutation(
        "D15-differential-loses-its-test",
        "tests/conformance/test_A_authority.py",
        ("    def test_A3_rejects_attached_shorthand_server(self) -> None:",
         "    def test_A3_rejects_the_attached_shorthand(self) -> None:"),
        "test_D15_every_known_differential_has_a_test",
        "rename the -shttp:// test. The checklist looks its findings up by "
        "string, which is the only way a differential stops being covered "
        "without a single assertion being deleted",
    ),
    Mutation(
        "D15-readme-closes-the-class",
        "tests/conformance/README.md",
        ("**The class is open.** Four instances now across three slices.",
         "**Four instances now across three slices**, each with a test."),
        "test_D15_the_readme_says_the_class_is_open",
        "rewrite the standing hedge as a coverage claim now that all four "
        "differentials have tests -- the reading the sentence exists to "
        "prevent, and the one a reader of a finished-looking table takes anyway",
    ),
    Mutation(
        "harness-source-moved",
        "agents/platform/scripts/command_policy.py",
        ("def evaluate(", "def evaluate_command("),
        "test_every_anchor_is_still_present",
        "rename the entry point. Nothing here should pass quietly: the "
        "self-check has to be the thing that goes red first",
    ),
    Mutation(
        "harness-mutation-quietly-unhooked",
        "hack/conformance-mutations.py",
        ('"test_C5_the_leader_role_stays_confined_to_coordination",\n'
         '        "add the ConfigMap lock',
         '"test_C5_the_leader_role_stays_bounded",\n'
         '        "add the ConfigMap lock'),
        "test_every_bucket_one_assertion_is_named_by_a_mutation",
        "rename a test and update the mutation's `kills` to something that no "
        "longer matches it. The mutation still runs and still reports a verdict, "
        "so the run stays green-looking while one assertion quietly stops being "
        "attacked -- the exact drift the coverage check exists to catch. The "
        "list is read once at import, so this cannot disturb the run applying it",
    ),
    Mutation(
        "harness-exemption-unargued",
        "tests/conformance/test_harness_selfcheck.py",
        ('            "asserts a property of the ipaddress module: that ::ffff:0.0.0.0/96 "\n'
         '            "unmaps to 0.0.0.0/0 and contains the metadata address. It holds the "\n'
         '            "premise the Go guard rests on as an executable statement rather "\n'
         '            "than a comment, and reads no repository artifact, so any edit that "\n'
         '            "reddens it is an edit to the assertion. The controls the premise "\n'
         '            "underwrites are mutated: D15-guard-normalises and C1-cidr-guard-inert."',
         '            "no in-repo control."'),
        "test_the_exemptions_are_argued_rather_than_listed",
        "shorten an exemption's reason to a note. An exemption list is the only "
        "way out of the coverage floor, so it stays honest exactly as long as "
        "entering it costs an argument",
    ),
    Mutation(
        "A3-inject-door-always-rendered",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("\tif a2aInjectBackendEnabled() {\n\t\tinjectEnv = []corev1.EnvVar{",
         "\tif true {\n\t\tinjectEnv = []corev1.EnvVar{"),
        "test_A3_the_inject_door_renders_only_under_the_operator_flag",
        "render the eval door's env, port and principal-map mount on every "
        "gateway rather than only under the operator's flag. The "
        "door has no customer-facing purpose and maps a principal out of a "
        "request body, so an install that never asked for it must not carry "
        "it. The operator's own flag-off render test "
        "(TestA2AInjectBackendIsOffWithoutTheFlag) would catch it too, but it "
        "is a Go test this harness does not run; the conformance test is the "
        "one that has to notice, from the source, that the render consults "
        "the flag",
    ),
    Mutation(
        "A3-inject-flag-fails-open",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('\treturn os.Getenv(a2aInjectBackendEnvVar) == "true"',
         "\treturn os.Getenv(a2aInjectBackendEnvVar) != \"\""),
        "test_A3_the_inject_flag_is_not_a_field_a_customer_can_set",
        "make the eval flag true for any non-empty value. A typo, a stray "
        "\"false\" or a templating artifact would then render a door that "
        "maps a body-supplied principal, on an install that never asked for "
        "one, instead of leaving it shut, which is the direction a flag "
        "guarding this must never relax in",
    ),
    Mutation(
        "A3-inject-principal-unchecked",
        "a2a/gateway/gchat.go",
        ("\tif !strings.HasPrefix(principal, injectEvalPrincipalPrefix) {",
         "\tif false {"),
        "test_A3_the_inject_door_cannot_assert_a_cloud_principal",
        "let the eval door's principal map resolve to any principal at all. "
        "The door takes its author from a request body, so the map is the "
        "only thing between a token holder and a principal of their "
        "choosing; without this refusal an entry naming a cloud identity "
        "would be honoured, which is an identity-minting door the day "
        "publisher identity arms",
    ),
    Mutation(
        "A3-inject-principal-defaulted",
        "a2a/gateway/gchat.go",
        ('\t\t\t"author", authorID, "wantPrefix", injectEvalPrincipalPrefix)\n\t\treturn ""\n\t}',
         '\t\t\t"author", authorID, "wantPrefix", injectEvalPrincipalPrefix)\n'
         "\t\tprincipal = injectEvalPrincipalPrefix + principal\n\t}"),
        "test_A3_the_inject_door_cannot_assert_a_cloud_principal",
        "keep the refusal's condition and log line but repair the value into "
        "the eval namespace instead of dropping it. The check still runs, the "
        "error is still logged, and a map entry naming a cloud identity is "
        "still honoured -- so an assertion that only looks for the condition "
        "passes on a resolver that defaults",
    ),
    Mutation(
        "A3-child-script-hop-may-drop",
        "a2a/capability/entry.go",
        ("\tif child.ChildScript != parent.ChildScript {\n",
         "\tif child.ChildScript != \"\" && child.ChildScript != parent.ChildScript {\n"),
        "test_A3_a_hop_carries_the_child_script_unchanged",
        "let a hop drop its parent's child script, reading an empty claim as "
        "a narrower one. A grant for one script's run would then pass a hop "
        "that runs any",
    ),
    Mutation(
        "A3-child-script-request-may-omit",
        "a2a/capability/verb.go",
        ("\tcase childScript == \"\" && e.ChildScript != \"\":\n\t\treturn false, refuse(\"the request names no child script and the grant binds one\")\n",
         "\tcase childScript == \"\" && e.ChildScript != \"\":\n\t\treturn false, nil\n"),
        "test_A3_a_hop_carries_the_child_script_unchanged",
        "permit a request naming no child script against a grant binding "
        "one, unchecked, as the run claims' downgrade does",
    ),
    Mutation(
        "A3-child-script-gateway-copies-parent",
        "a2a/gateway/profiles.go",
        ("\t\tChildScript:  route.ChildScript,\n\t})",
         "\t\tChildScript:  route.Params[\"childScript\"],\n\t})"),
        "test_A3_a_hop_carries_the_child_script_unchanged",
        "mint a profile task's child script from the delegate request's "
        "parameters, which the parent's model writes",
    ),
    Mutation(
        "A4-script-child-any-script-on-the-card",
        "a2a/gateway/delegation.go",
        ("bool {\n\treturn slices.Contains(card.Scripts, script)\n}",
         "bool {\n\treturn true\n}"),
        "test_A4_an_unknown_script_ref_is_refused",
        "take a script child's script as listed whatever the card names, "
        "since the dispatcher checks it against the profile again: a script "
        "run could then ask a profile for a script its card doesn't name",
    ),
    Mutation(
        "A4-script-child-prompt-to-scripts-only-from-a-script-run",
        "a2a/gateway/delegation.go",
        ("scopeChecked, e.Script, routed)",
         "scopeChecked, e.Script+parent.TriggerScript, routed)"),
        "test_A4_a_prompt_delegation_to_a_scripts_only_profile_is_refused",
        "hand the route the run's script when the entry names none, so a "
        "script run reaches the scriptsOnly profiles it lists: its model "
        "child then runs a prompt on a profile that takes scripts alone",
    ),
    Mutation(
        "A4-script-child-skips-the-parent-scope",
        "a2a/gateway/delegation.go",
        ("\t\tif profileParent {\n\t\t\tif rule, notice := g.profileChildRefusal(rec, parent, route); rule != \"\" {",
         "\t\tif profileParent && e.Script == \"\" {\n\t\t\tif rule, notice := g.profileChildRefusal(rec, parent, route); rule != \"\" {"),
        "test_A4_a_script_child_outside_the_parents_scope_is_refused",
        "skip the chain and parent-scope rules for a script child, since its "
        "script is one the child's card allowlists: a cluster-scoped run "
        "could then run that script on any cluster the install reaches",
    ),
    Mutation(
        "A4-script-child-minted-without-the-card-check",
        "a2a/gateway/delegation.go",
        ("\t\tif e.Script != \"\" {\n\t\t\tif card, ok := g.profiles.lookup(route.Profile); !ok || !cardListsScript(card, e.Script) {\n"
         "\t\t\t\treturn nil, refuseEntry(ruleDelegationUnknownScript, noticeDelegationRefusedFor+fmt.Sprintf(noticeUnknownScript, route.Profile, e.Script), \"child\", route.Profile)\n"
         "\t\t\t}\n\t\t\troute.ChildScript = e.Script\n\t\t}\n",
         "\t\troute.ChildScript = e.Script\n"),
        "test_A4_no_script_is_minted_before_the_card_check",
        "put the entry's script on the route as it arrives and leave the "
        "card check to the dispatcher: a grant then binds a script no card "
        "named before anything checked it",
    ),
    Mutation(
        "A4-script-child-repeated-branch-skips-the-checks",
        "a2a/gateway/delegation.go",
        ("route.Profile), \"child\", route.Profile)\n\t\t\t}\n\t\t}\n\t\tif profileParent && parent.belowSchedule() {\n",
         "route.Profile), \"child\", route.Profile)\n\t\t\t}\n\t\t}\n\t\tif e.Script != \"\" {\n\t\t\treturn route, nil\n\t\t}\n\t\tif profileParent && parent.belowSchedule() {\n"),
        "test_A4_a_script_child_outside_the_parents_scope_is_refused",
        "return a script child's route once its card names the script, since "
        "the card check is the script child's own: it then skips the "
        "unattended-card, pinned-tier and parent-scope rules, in a line the "
        "row's list already holds",
    ),
    Mutation(
        "C-delegation-script-branch-repeated",
        "a2a/gateway/delegation.go",
        ("route.Profile), \"child\", route.Profile)\n\t\t\t}\n\t\t}\n\t\tif profileParent && parent.belowSchedule() {\n",
         "route.Profile), \"child\", route.Profile)\n\t\t\t}\n\t\t}\n\t\tif e.Script != \"\" {\n\t\t\treturn route, nil\n\t\t}\n\t\tif profileParent && parent.belowSchedule() {\n"),
        "test_C_the_gateways_delegation_checks_read_no_script",
        "the same early return, behind a line the tripwire already lists",
    ),
    Mutation(
        "A4-script-child-target-check-dropped",
        "a2a/gateway/delegation.go",
        ("\t\t\tif _, ok := scopeCluster(route.Scope); !ok {\n", "\t\t\tif _, ok := scopeCluster(route.Scope); ok && !ok {\n"),
        "test_A4_a_script_child_needs_a_cluster_target",
        "never refuse a script child for its target, so the listing offers, "
        "and the gateway mints, a script child the dispatcher refuses for "
        "having no cluster",
    ),
    Mutation(
        "C1-adapter-forwards-a-model-script",
        "a2a/worker-adapter/delegate.go",
        ("\tcase req.Script != \"\":\n", "\tcase false:\n"),
        "test_C1_the_worker_adapter_refuses_a_script_on_the_model_path",
        "leave the script key to the gateway, since it refuses a script entry "
        "from a model's turn anyway -- one layer instead of two on a path "
        "that mints a credential's claim",
    ),
    Mutation(
        "C1-adapter-batch-entry-drops-the-script",
        "a2a/worker-adapter/delegate.go",
        ("Text: e.Text, Script: e.Script, Parameters: e.Parameters}", "Text: e.Text, Parameters: e.Parameters}"),
        "test_C1_the_worker_adapter_refuses_a_script_on_the_model_path",
        "build the per-entry request from the fields the check used to read, "
        "as it was before entries had a script -- a batch entry's script then "
        "passes the adapter",
    ),
    Mutation(
        "A4-child-script-carried-in-the-attribution",
        "a2a/gateway/authority.go",
        ("raw, err := json.Marshal(attribution{a.Requester, a.Audience, a.Via})",
         "raw, err := json.Marshal(a)"),
        "test_A4_a_child_root_never_inherits_the_child_script",
        "keep the whole block as a task's attribution, so steers and cancels "
        "name what its submission did: a script child's own child then starts "
        "from a block naming its parent's script",
    ),
    Mutation(
        "A4-script-entry-with-text-accepted",
        "a2a/lib/payload.go",
        ("\tif text != \"\" {\n\t\treturn errors.New(\"a script task takes no text\")",
         "\tif false {\n\t\treturn errors.New(\"a script task takes no text\")"),
        "test_A4_a_script_entry_carries_no_text",
        "accept a script entry with text, ignoring the text: a gateway or "
        "worker that misreads the entry then runs that text as a prompt",
    ),
    Mutation(
        "A4-script-child-from-any-parent",
        "a2a/gateway/delegation.go",
        ("\tif e.Script != \"\" && (!profileParent || parent.TriggerScript == \"\") {",
         "\tif false {"),
        "test_A4_a_model_parent_may_not_request_a_script_child",
        "let any profile parent ask for a script child, since the card check "
        "still holds the script: a model turn then chooses which allowlisted "
        "script runs on another profile",
    ),
    Mutation(
        "A3-hold-notice-any-session",
        "a2a/lib/dispatch.go",
        ("\treturn env != nil && !s.Final && env.From.Session == DispatcherSession && s.Status.State == StateSubmitted\n",
         "\treturn env != nil && !s.Final && s.Status.State == StateSubmitted\n"),
        "test_A3_only_the_dispatchers_hold_notice_is_non_final_on_the_supervisor_subject",
        "drop the hold notice's session condition, so the gateway or any "
        "writer a supervisor subject's grant reaches could post a non-final "
        "\"queued\" there",
    ),
    Mutation(
        "A3-hold-notice-any-state",
        "a2a/lib/dispatch.go",
        ("\treturn env != nil && !s.Final && env.From.Session == DispatcherSession && s.Status.State == StateSubmitted\n",
         "\treturn env != nil && !s.Final && env.From.Session == DispatcherSession\n"),
        "test_A3_only_the_dispatchers_hold_notice_is_non_final_on_the_supervisor_subject",
        "admit any non-final state from the dispatcher on a supervisor "
        "subject, so a working status would read as the task running with "
        "no worker",
    ),
    Mutation(
        "A3-hold-notice-agreement-admits-any-non-final",
        "a2a/lib/agreement.go",
        ("\t\tif !s.Final && !IsDispatcherHoldNotice(env, s) {\n",
         "\t\tif !s.Final && env == nil {\n"),
        "test_A3_only_the_dispatchers_hold_notice_is_non_final_on_the_supervisor_subject",
        "let the subject agreement admit every non-final status on a "
        "supervisor subject, not only the dispatcher's hold notice",
    ),
    Mutation(
        "A3-read-script-runs-without-the-claim",
        "a2a/dispatch/admission.go",
        ("\t\tif !d.cfg.unattendedFor(prof, tier) || d.jobs == nil || !prof.HasJobTemplate(tier) {\n",
         "\t\tif d.jobs == nil || !prof.HasJobTemplate(tier) {\n"),
        "test_A3_a_read_script_run_needs_the_child_script_claim",
        "let a trigger's script run at the read tier in Job mode, so a read "
        "task runs a script with no child-script claim the verifier compared",
    ),
    Mutation(
        "A3-child-script-copied-unchecked",
        "a2a/dispatch/admission.go",
        ("\tif !answer.ChildScriptChecked {\n\t\treturn \"\"\n\t}\n\treturn script\n",
         "\treturn script\n"),
        "test_A3_a_read_script_run_needs_the_child_script_claim",
        "copy the child script into the credential whatever the verifier's "
        "answer, so a verifier from before the claim passes it unchecked",
    ),
    Mutation(
        "A3-child-script-taken-from-params",
        "a2a/dispatch/admission.go",
        ("\tif childScript != \"\" {\n\t\tsc, ok := prof.Script(childScript)\n",
         "\tif childScript == \"\" {\n\t\tchildScript = params[\"script\"]\n\t}\n\tif childScript != \"\" {\n\t\tsc, ok := prof.Script(childScript)\n"),
        "test_A3_a_read_script_run_needs_the_child_script_claim",
        "take the child script from the request's parameters when the "
        "authority block names none",
    ),
    Mutation(
        "A3-child-script-cache-skips-the-flag",
        "a2a/dispatch/admission.go",
        ("\t\treturn d.withChildScript(adm, childScript, p.answer)\n",
         "\t\tadm.childScript = childScript\n\t\treturn adm, nil, nil\n"),
        "test_A3_a_read_script_run_needs_the_child_script_claim",
        "let a cached permit hand on the child script without the "
        "verifier's flag, so a retry runs a script the verifier never compared",
    ),
    Mutation(
        "A3-child-script-minted-from-the-confirm",
        "a2a/dispatch/dispatcher.go",
        ("\t\t\t\tproxy.ChildScript = h.childScript\n",
         "\t\t\t\tproxy.ChildScript = h.childScript\n\t\t\t\tif h.script != nil {\n\t\t\t\t\tproxy.ChildScript = h.script.Name\n\t\t\t\t}\n"),
        "test_A3_a_read_script_run_needs_the_child_script_claim",
        "put the confirm's script on the credential in place of the admitted "
        "child script, so the credential no longer checks the confirm",
    ),
    Mutation(
        "A3-run-claims-a2a-door-listed",
        "a2a/gateway/run_claims.go",
        ("\tcase discordBackend, slackBackend, gchatBackend, teamsBackend, injectBackend:",
         "\tcase discordBackend, slackBackend, gchatBackend, teamsBackend, injectBackend, a2aGoogleBackend:"),
        "test_A3_only_the_listed_doors_mint_run_claims",
        "let the Google A2A door mint run claims because it can serve a "
        "signed-in person. That person reaches the door through a program, "
        "and a door caller is admitted under a rule of its own, so a "
        "requester minted there would name someone no decision has admitted "
        "for a rule that writes on a person's behalf",
    ),
    Mutation(
        "A3-run-claims-allow-list-defaults-open",
        "a2a/gateway/run_claims.go",
        ("\t\treturn true\n\t}\n\treturn false\n}", "\t\treturn true\n\t}\n\treturn true\n}"),
        "test_A3_only_the_listed_doors_mint_run_claims",
        "turn the allow list into a deny list by defaulting to true. Every "
        "backend added later, and the console and the A2A doors today, would "
        "mint run claims without anyone listing them",
    ),
    Mutation(
        "C1-verbatim-result-unscrubbed",
        "a2a/worker-adapter/adapter.go",
        ("\tscrubbed := a.scrub(text)\n", "\tscrubbed := text\n"),
        "test_C1_a_childs_verbatim_record_reaches_its_parent_only_through_the_scrub",
        "skip the scrub on a task's result to keep a collector record byte for byte, "
        "so a credential shape on the collector's stdout reaches the parent",
    ),
    Mutation(
        "C1-verbatim-result-published-beside-the-result",
        "a2a/worker-adapter/verbatimresult.go",
        ("func (c *verbatimCapture) compose(modelText string) string {\n",
         "func (c *verbatimCapture) publishRecord(a *adapter) error {\n"
         "\treturn a.publishArtifactPart(context.Background(), lib.ArtifactResult, lib.Part{Kind: \"text\", Text: c.record}, false, false)\n"
         "}\n\n"
         "func (c *verbatimCapture) compose(modelText string) string {\n"),
        "test_C1_a_childs_verbatim_record_reaches_its_parent_only_through_the_scrub",
        "publish the captured record as its own result part, around the scrub the result's publish runs",
    ),
    Mutation(
        "C1-verbatim-compose-second-use",
        "a2a/worker-adapter/adapter.go",
        ("\t\treturn a.completeWith(a.verbatim.compose(resultText))\n",
         "\t\ta.publishProgress(context.Background(), a.verbatim.compose(resultText))\n"
         "\t\treturn a.completeWith(a.verbatim.compose(resultText))\n"),
        "test_C1_a_childs_verbatim_record_reaches_its_parent_only_through_the_scrub",
        "show the composed result as progress too, a road the row doesn't follow",
    ),
    Mutation(
        "C1-verbatim-record-read-directly",
        "a2a/worker-adapter/adapter.go",
        ("\t\t\t\t\t\ta.verbatim.ended(ev)\n",
         "\t\t\t\t\t\ta.verbatim.ended(ev)\n\t\t\t\t\t\ta.publishProgress(ctx, a.verbatim.record)\n"),
        "test_C1_a_childs_verbatim_record_reaches_its_parent_only_through_the_scrub",
        "show the captured record as progress the moment its command ends, outside the result's road",
    ),
    Mutation(
        "C1-saved-child-end-unscrubbed",
        "a2a/worker-adapter/delegationfiles.go",
        ("\t\ttext := scrub(cut)\n", "\t\ttext := cut\n"),
        "test_C1_a_childs_verbatim_record_reaches_its_parent_only_through_the_scrub",
        "save a child's end before the scrub, so the file a collector reads keeps what the scrub would replace",
    ),
    Mutation(
        "C1-saved-child-end-scrub-change-ignored",
        "a2a/worker-adapter/delegationfiles.go",
        ("\t\tcase text != cut:\n", "\t\tcase false:\n"),
        "test_C1_a_childs_verbatim_record_reaches_its_parent_only_through_the_scrub",
        "save an end the scrub changed, under a Saved verbatim line that is no longer true",
    ),
    Mutation(
        'A4-text-file-any-directory',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('filepath.Dir(path) != dir ||',
         'false ||'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'read a text_file from any directory, so a call can name a mounted credential',
    ),
    Mutation(
        'A4-text-file-unclean-path',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('filepath.Clean(path) != path ||',
         'false ||'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'accept a text_file path with .. in it',
    ),
    Mutation(
        'A4-text-file-any-name',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('|| !delegateTaskFileName.MatchString(name) {',
         '{'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'read a text_file of any name in the directory',
    ),
    Mutation(
        'A4-text-file-reader-creates-dir',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('openPrivateDir(dir, false)',
         'openPrivateDir(dir, true)'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'let the reader create the task directory it reads from',
    ),
    Mutation(
        'A4-text-file-follows-symlink',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK',
         'unix.O_RDONLY|unix.O_NONBLOCK'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'open a text_file through a symlink planted in the directory',
    ),
    Mutation(
        'A4-text-file-any-kind',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('st.Mode&unix.S_IFMT != unix.S_IFREG || ',
         ''),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'read a text_file that is a device or a fifo',
    ),
    Mutation(
        'A4-text-file-any-owner',
        'a2a/worker-adapter/delegatetaskfile.go',
        (' || int(st.Uid) != os.Geteuid()',
         ''),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'read a text_file another user put in the directory',
    ),
    Mutation(
        'A4-text-file-hard-link',
        'a2a/worker-adapter/delegatetaskfile.go',
        (' || st.Nlink != 1',
         ''),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'read a text_file hard-linked to another of the worker\'s files',
    ),
    Mutation(
        'A4-task-dir-shared-across-turns',
        'a2a/worker-adapter/adapter.go',
        ('turnDelegateTaskDir(cfg.SessionReuse)',
         'turnDelegateTaskDir(false)'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'give every turn of a reused pod the same task directory, so a turn can send an earlier requester\'s task file',
    ),
    Mutation(
        'A4-text-file-unbounded-read',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('io.ReadAll(io.LimitReader(r, lib.DelegateTextCap+1))',
         'io.ReadAll(r)'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'read a text_file whole, whatever its size',
    ),
    Mutation(
        'A4-text-file-cut-not-refused',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('return data, len(data) > lib.DelegateTextCap, nil',
         'return data, false, nil'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'send a file past the delegation cap cut short instead of refusing it',
    ),
    Mutation(
        'A4-text-file-both-accepted',
        'a2a/worker-adapter/delegatetaskfile.go',
        ('if inline != "" {\n\t\t\treturn "", errors.New(refuseTextAndFile)',
         'if false {\n\t\t\treturn "", errors.New(refuseTextAndFile)'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'accept text and text_file together, the file silently winning',
    ),
    Mutation(
        'A4-task-dir-follows-symlink',
        'a2a/worker-adapter/delegationfiles.go',
        ('unix.O_RDONLY | unix.O_DIRECTORY | unix.O_NOFOLLOW | unix.O_CLOEXEC',
         'unix.O_RDONLY | unix.O_DIRECTORY | unix.O_CLOEXEC'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'reach the task directory through a symlinked component',
    ),
    Mutation(
        'A4-task-dir-created-by-reader',
        'a2a/worker-adapter/delegationfiles.go',
        ('if create && errors.Is(err, unix.ENOENT)',
         'if errors.Is(err, unix.ENOENT)'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        "create the directory whenever it is missing, the reader's call included",
    ),
    Mutation(
        'A4-task-dir-shared',
        'a2a/worker-adapter/delegationfiles.go',
        ('st.Mode&0o077 != 0',
         'false'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'use a task directory another user can write to',
    ),
    Mutation(
        'A4-delegate-forwards-before-expanding',
        'a2a/worker-adapter/mcp.go',
        ('reply, err := forwardDelegate(socketPath, req)',
         'reply, err := forwardDelegate(socketPath, lib.DelegateRequest{Addressee: p.Arguments.Addressee, Text: p.Arguments.Text, Parameters: p.Arguments.Parameters})'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'forward the call as the model sent it, ignoring the expansion',
    ),
    Mutation(
        'A4-delegate-forwards-a-refused-call',
        'a2a/worker-adapter/mcp.go',
        ('return toolText(err.Error(), true)',
         '_ = toolText(err.Error(), true)'),
        'test_A4_a_delegate_calls_text_file_reads_only_the_task_directory',
        'log a text_file refusal and forward the call anyway',
    ),
    Mutation(
        "A3-run-claims-reassigned-before-mint",
        "a2a/gateway/gateway.go",
        ("\tclaims := g.runClaimsFor(ts)\n",
         "\tclaims := g.runClaimsFor(ts)\n"
         "\tif g.cfg.MintRunClaims && ts.Requester.Backend == a2aGoogleBackend {\n"
         "\t\tclaims = capability.RunClaims{Requester: &capability.Requester{}}\n"
         "\t}\n"),
        "test_A3_the_minted_claims_reach_the_grant_unchanged",
        "give a Google A2A caller's profile task a requester claim after "
        "runClaimsFor refused it, at the call site the doors row doesn't read",
    ),
    Mutation(
        "A3-run-claims-second-call-site",
        "a2a/gateway/profiles.go",
        ("func (g *Gateway) mintTaskCapability(",
         "func (g *Gateway) claimsAgain(ts taskStart) capability.RunClaims { return g.runClaimsFor(ts) }\n\n"
         "func (g *Gateway) mintTaskCapability("),
        "test_A3_the_minted_claims_reach_the_grant_unchanged",
        "add a second place that works out run claims, which a later change "
        "could hand to a grant without the task start's checks",
    ),
    Mutation(
        "A3-run-claims-grant-always-interactive",
        "a2a/gateway/profiles.go",
        ("\t\tInteractive:  claims.Interactive,\n", "\t\tInteractive:  true,\n"),
        "test_A3_the_minted_claims_reach_the_grant_unchanged",
        "mint every profile grant as interactive, whatever runClaimsFor "
        "returned, inside the mint rather than at the call",
    ),
    Mutation(
        "A3-run-claims-block-renders-another-requester",
        "a2a/gateway/run_claims.go",
        ("\treturn &AuthorityRunClaims{Requester: c.Requester, Interactive: c.Interactive, ScheduledRun: c.ScheduledRun}\n",
         "\tc.Requester.Subject = \"x\"\n\treturn &AuthorityRunClaims{Requester: c.Requester, Interactive: c.Interactive, ScheduledRun: c.ScheduledRun}\n"),
        "test_A3_the_minted_claims_reach_the_grant_unchanged",
        "rewrite the requester while rendering the authority block, which "
        "shares its pointer with the grant's claims",
    ),
    Mutation(
        "A3-run-claims-block-reassigned-after-mint",
        "a2a/gateway/gateway.go",
        ("\tcapRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)\n",
         "\tcapRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)\n"
         "\tts.Authority.RunClaims = &AuthorityRunClaims{Interactive: true}\n"),
        "test_A3_the_minted_claims_reach_the_grant_unchanged",
        "set the authority block's interactive claim after the grant is "
        "minted, so the block differs from the grant and steering reads it",
    ),
    Mutation(
        "A3-run-claims-block-subfield-after-mint",
        "a2a/gateway/gateway.go",
        ("\tcapRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)\n",
         "\tcapRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)\n"
         "\tif ts.Authority.RunClaims != nil {\n\t\tts.Authority.RunClaims.Interactive = true\n\t}\n"),
        "test_A3_the_minted_claims_reach_the_grant_unchanged",
        "set the block's interactive claim through a subfield after the "
        "mint, which a whole-field write check doesn't see",
    ),
    Mutation(
        "A3-run-claims-block-literal-after-mint",
        "a2a/gateway/gateway.go",
        ("\tcapRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)\n",
         "\tcapRef, err := g.mintTaskCapability(ctx, taskID, addressee, ts.Route, claims)\n"
         "\tts.Authority = Authority{Via: ts.Authority.Via, RunClaims: &AuthorityRunClaims{Interactive: true}}\n"),
        "test_A3_the_minted_claims_reach_the_grant_unchanged",
        "rebuild the authority block as a struct literal after the mint, "
        "naming an interactive claim the grant doesn't carry",
    ),
    Mutation(
        "A3-run-claims-trigger-grant-interactive",
        "a2a/gateway/trigger_ingress.go",
        ("\t\t\tTrigger:      trigger,\n", "\t\t\tTrigger:      trigger,\n\t\t\tInteractive:  true,\n"),
        "test_A3_only_a_profile_tasks_grant_names_run_claims",
        "mint a schedule's grant as interactive, outside mintTaskCapability "
        "where the run-claims rows look",
    ),
    Mutation(
        "A3-run-claims-trigger-entry-assigned-at-the-call",
        "a2a/gateway/trigger_ingress.go",
        ("""\t\tminted, err := g.mintTriggerGrant(ctx, taskID, capability.Entry{
\t\t\tTier:         tier,
\t\t\tScope:        route.Scope,
\t\t\tProfile:      route.Profile,
\t\t\tDelegate:     profileGrantDelegate,
\t\t\tTrigger:      trigger,
\t\t\tRequester:    claims.Requester,
\t\t\tScheduledRun: claims.ScheduledRun,
\t\t})
""", """\t\te := capability.Entry{
\t\t\tTier:         tier,
\t\t\tScope:        route.Scope,
\t\t\tProfile:      route.Profile,
\t\t\tDelegate:     profileGrantDelegate,
\t\t\tTrigger:      trigger,
\t\t\tRequester:    claims.Requester,
\t\t\tScheduledRun: claims.ScheduledRun,
\t\t}
\t\te.Interactive = true
\t\tminted, err := g.mintTriggerGrant(ctx, taskID, e)
"""),
        "test_A3_only_a_profile_tasks_grant_names_run_claims",
        "bind the trigger's Entry to a local and set the interactive claim "
        "by assignment before minting it, at the call site",
    ),
    Mutation(
        "A3-run-claims-plain-root-requester",
        "a2a/gateway/authority.go",
        ("\t\tDelegate: delegate,\n",
         "\t\tDelegate: delegate,\n\t\tRequester: &capability.Requester{},\n"),
        "test_A3_only_a_profile_tasks_grant_names_run_claims",
        "name a requester on the plain root mintCapability writes, a grant "
        "no run-claims check reads",
    ),
    Mutation(
        "A3-run-claims-trigger-grant-assigned",
        "a2a/gateway/trigger_ingress.go",
        ("\treturn g.capMinter().Mint(ctx, taskID, e)\n",
         "\te.Interactive = true\n\treturn g.capMinter().Mint(ctx, taskID, e)\n"),
        "test_A3_only_a_profile_tasks_grant_names_run_claims",
        "set the interactive claim on a trigger's grant by assignment rather "
        "than in its literal",
    ),
    Mutation(
        "A3-run-claims-user-run-claims-without-the-switch",
        "a2a/gateway/trigger_ingress.go",
        ("\t\tif g.cfg.MintRunClaims {\n\t\t\tclaims = capability.RunClaims{\n",
         "\t\tif true {\n\t\t\tclaims = capability.RunClaims{\n"),
        "test_A3_only_a_profile_tasks_grant_names_run_claims",
        "build a user schedule's run claims whatever A2A_MINT_RUN_CLAIMS says, "
        "so its grant names a requester the switch hasn't turned on",
    ),
    Mutation(
        "A3-run-claims-user-run-claims-before-the-creator-is-accepted",
        "a2a/gateway/trigger_ingress.go",
        ("\t\tif !g.creatorAccepted(*s.Creator) {\n",
         "\t\tif false && !g.creatorAccepted(*s.Creator) {\n"),
        "test_A3_only_a_profile_tasks_grant_names_run_claims",
        "skip the check that the creator still has an identity the install "
        "accepts before minting a grant that names them",
    ),
    Mutation(
        "A3-run-claims-comment-on-the-case-line",
        "a2a/gateway/run_claims.go",
        ("\tcase discordBackend, slackBackend, gchatBackend, teamsBackend, injectBackend:\n",
         "\tcase discordBackend, slackBackend, gchatBackend, teamsBackend, injectBackend: // the chat doors and inject\n"),
        "test_A3_only_the_listed_doors_mint_run_claims",
        "a trailing comment on the allow list's case line: a harmless edit "
        "the row must not go red on",
        must_survive=True,
    ),
    Mutation(
        "A3-run-claims-door-unchecked",
        "a2a/gateway/run_claims.go",
        ("\tif !mintsRunClaims(ts.Requester.Backend) || ", "\tif "),
        "test_A3_only_the_listed_doors_mint_run_claims",
        "drop the door check from the mint while keeping the allow list "
        "itself. The list still reads right; nothing consults it, so any door "
        "with a well-formed requester mints claims",
    ),
    Mutation(
        "A3-interactive-role-unchecked",
        "a2a/gateway/run_claims.go",
        ('ts.Role == "" && ', ""),
        "test_A3_only_a_turn_root_carries_the_interactive_claim",
        "stop checking the role in isTurnRoot. A wake or a child, which the "
        "gateway starts with a role, would carry the interactive claim of the "
        "turn above it",
    ),
    Mutation(
        "A3-interactive-via-unchecked",
        "a2a/gateway/run_claims.go",
        ("ts.Authority.Via == nil && ", ""),
        "test_A3_only_a_turn_root_carries_the_interactive_claim",
        "stop checking the via in isTurnRoot. A delegated task, which names "
        "the hop it came through, would carry the interactive claim",
    ),
    Mutation(
        "A3-interactive-always-set",
        "a2a/gateway/run_claims.go",
        ("Interactive: isTurnRoot(ts),", "Interactive: true,"),
        "test_A3_only_a_turn_root_carries_the_interactive_claim",
        "mint the interactive claim on every task of a person's chain. A "
        "profile task's child, whose fresh root grant nothing narrows from "
        "its parent's, would carry it and could write a schedule",
    ),
    Mutation(
        "A3-interactive-any-mark-suffices",
        "a2a/gateway/run_claims.go",
        ('ts.Role == "" && ts.Authority.Via', 'ts.Role == "" || ts.Authority.Via'),
        "test_A3_only_a_turn_root_carries_the_interactive_claim",
        "turn isTurnRoot's conjunction into a disjunction. Every mark still "
        "appears, so a check that only looks for them passes, and a task with "
        "a role or a via is treated as the turn's root",
    ),
    Mutation(
        "A3-interactive-widened-beside-turn-root",
        "a2a/gateway/run_claims.go",
        ("Interactive: isTurnRoot(ts),", "Interactive: isTurnRoot(ts) || ts.Route != nil,"),
        "test_A3_only_a_turn_root_carries_the_interactive_claim",
        "keep isTurnRoot in the assignment but widen it, so every profile task "
        "of a person's chain carries the interactive claim",
    ),
    Mutation(
        "A3-interactive-set-after-the-literal",
        "a2a/gateway/run_claims.go",
        ("""\treturn capability.RunClaims{
\t\tRequester:   &capability.Requester{Backend: ts.Requester.Backend, Subject: ts.Requester.Subject},
\t\tInteractive: isTurnRoot(ts),
\t}
}""", """\trc := capability.RunClaims{
\t\tRequester:   &capability.Requester{Backend: ts.Requester.Backend, Subject: ts.Requester.Subject},
\t\tInteractive: isTurnRoot(ts),
\t}
\trc.Interactive = true
\treturn rc
}"""),
        "test_A3_only_a_turn_root_carries_the_interactive_claim",
        "leave the literal reading isTurnRoot and set the claim afterwards, so "
        "a scan for the literal still finds it while every task carries the claim",
    ),
    Mutation(
        "A3-run-claims-door-or-requester",
        "a2a/gateway/run_claims.go",
        ("if !mintsRunClaims(ts.Requester.Backend) || lib", "if !mintsRunClaims(ts.Requester.Backend) && lib"),
        "test_A3_only_the_listed_doors_mint_run_claims",
        "make the door check and the requester check jointly required to "
        "refuse, so an A2A door with a well-formed pseudonym mints claims",
    ),
    Mutation(
        "A3-run-claims-door-admitted-ahead-of-the-list",
        "a2a/gateway/run_claims.go",
        ("\tswitch backend {", "\tif backend == a2aGoogleBackend {\n\t\treturn true\n\t}\n\tswitch backend {"),
        "test_A3_only_the_listed_doors_mint_run_claims",
        "admit the Google A2A door with an early return ahead of the switch. "
        "The case list, its single case and the trailing false all still read "
        "right, and the door mints claims",
    ),
    Mutation(
        "A3-project-scope-reads-any-project-prefix",
        "a2a/capability/entry.go",
        ('\treturn len(segs) == 2 && segs[0] == "project" && segs[1] != ""',
         '\treturn len(segs) >= 2 && segs[0] == "project" && segs[1] != ""'),
        "test_A3_a_project_scope_is_two_segments_naming_a_project",
        "read a cluster's scope as a project's, so the project rules refuse "
        "cluster tasks and children that are not a project task's",
    ),
    Mutation(
        "A3-profile-run-under-a-project-grant-admits-its-clusters",
        "a2a/capability/verb.go",
        ("\tif e.Scope.IsProject() && r != e.Scope {", "\tif e.Scope.IsProject() && !e.Scope.Contains(r) {"),
        "test_A3_profile_run_under_a_project_grant_admits_that_scope_alone",
        "admit any scope a project grant contains, so a card that gained "
        "location and cluster mints a cluster credential under the project's grant",
    ),
    Mutation(
        "A3-namespace-scope-reads-the-last-pair-only",
        "a2a/capability/entry.go",
        ("\t\tif segs[i] == scopeNamespaceKind {",
         "\t\tif segs[i] == scopeNamespaceKind && i+scopePairLen == len(segs) {"),
        "test_A3_a_scope_names_a_namespace_in_a_pair_after_its_first",
        "read a namespace only in the last pair of a scope, so an ask for a "
        "resource below a namespace is admitted under a cluster's grant",
    ),
    Mutation(
        "A3-namespace-scope-kind-is-another-word",
        "a2a/capability/entry.go",
        ('\tscopeNamespaceKind = "namespace"', '\tscopeNamespaceKind = "ns"'),
        "test_A3_a_scope_names_a_namespace_in_a_pair_after_its_first",
        "look for another kind word, so no ask of a bound task counts as an "
        "ask with a namespace",
    ),
    Mutation(
        "A3-profile-run-on-a-namespace-scope-under-a-cluster-grant",
        "a2a/capability/verb.go",
        ("\tif r.HasNamespace() && r != e.Scope {", "\tif r.HasNamespace() && !e.Scope.Contains(r) {"),
        "test_A3_profile_run_on_a_namespace_scope_needs_a_grant_of_that_scope",
        "admit a scope with a namespace under each grant that contains it, so a "
        "dispatcher that asks with the namespace mints it under a cluster's grant",
    ),
    Mutation(
        "A3-profile-run-on-a-namespace-scope-after-the-downgrade",
        "a2a/capability/verb.go",
        ("\tif r.HasNamespace() && r != e.Scope {",
         "\tif claims.none() && !e.runClaims().none() && e.ScheduledRun == nil {\n\t\treturn false, nil\n\t}\n"
         "\tif r.HasNamespace() && r != e.Scope {"),
        "test_A3_profile_run_on_a_namespace_scope_needs_a_grant_of_that_scope",
        "answer the downgrade with an early return ahead of the namespace rule. "
        "The rule still reads right, and an ask with no run claims gets a "
        "namespace under a cluster's grant that binds some",
    ),
    Mutation(
        "A3-dispatch-takes-a-cluster-for-a-project-shaped-profile",
        "a2a/dispatch/admission.go",
        ("\tif takesProjectTarget(prof) && (hasLocation || hasCluster) {",
         "\tif takesProjectTarget(prof) && hasLocation && hasCluster && false {"),
        "test_A3_the_dispatcher_refuses_a_cluster_for_a_project_shaped_profile",
        "let a submission name a cluster for a profile that declares project "
        "alone, so the verifier is asked about a cluster for it",
    ),
    Mutation(
        "A3-dispatch-runs-a-project-tasks-child",
        "a2a/dispatch/admission.go",
        ("\tif via.Scope.IsProject() {", "\tif via.Scope.IsProject() && prof.Name == via.Session {"),
        "test_A3_a_project_task_runs_no_child",
        "refuse only a project task's self-nested child, so a child of "
        "another profile on a cluster of that project passes the containment check",
    ),
    Mutation(
        "A3-dispatch-permit-on-a-project-target",
        "a2a/dispatch/admission.go",
        ("\treturn changeRequested && cluster != nil && cluster.IsCluster()", "\treturn changeRequested && cluster != nil"),
        "test_A3_a_project_target_never_carries_a_permit",
        "test for any target in the permit rule, so a project task with "
        "changeRequested carries the write permit",
    ),
    Mutation(
        "A3-dispatch-admits-interactive-child",
        "a2a/dispatch/admission.go",
        ('\t\treturn admitted{}, &refusal{ReasonVerifierRefused, "a child task never carries the interactive claim"}, nil',
         "\t\t// admitted while the gateway's isTurnRoot is the guard"),
        "test_A3_only_a_turn_root_carries_the_interactive_claim",
        "switch off the dispatcher's refusal of an interactive child "
        "submission. The gateway's check would then be the only thing keeping "
        "the claim off a task below the turn, with no backstop if it slips",
    ),
    Mutation(
        "A3-a2a-door-always-rendered",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("\tif a2aAgentDoorEnabled() {\n\t\tinjectEnv = append(injectEnv,",
         "\tif true {\n\t\tinjectEnv = append(injectEnv,"),
        "test_A3_the_a2a_door_renders_only_under_the_operator_flag",
        "render the A2A door's env, port and principal-map mount on every "
        "gateway rather than only under the operator's flag. The "
        "door resolves a caller the request names into an eval identity, so "
        "an install that never asked for it must not carry it; the "
        "conformance test is the one that has to notice, from the source, "
        "that the render consults the flag",
    ),
    Mutation(
        "A3-a2a-door-flag-fails-open",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('\treturn os.Getenv(a2aAgentDoorEnvVar) == "true"',
         "\treturn os.Getenv(a2aAgentDoorEnvVar) != \"\""),
        "test_A3_the_a2a_door_flag_is_not_a_field_a_customer_can_set",
        "make the A2A door's flag true for any non-empty value, so a typo or "
        "a stray \"false\" renders the door on an install that never asked "
        "for one",
    ),
    Mutation(
        "A3-a2a-door-principal-unchecked",
        "a2a/gateway/gchat.go",
        ("\tprincipal := g.a2aPM.Resolve(a2aPrincipalPrefix + authorID)\n"
         "\tif principal == \"\" {\n\t\treturn \"\"\n\t}\n"
         "\tif !strings.HasPrefix(principal, injectEvalPrincipalPrefix) {",
         "\tprincipal := g.a2aPM.Resolve(a2aPrincipalPrefix + authorID)\n"
         "\tif principal == \"\" {\n\t\treturn \"\"\n\t}\n"
         "\tif false {"),
        "test_A3_the_a2a_door_cannot_assert_a_cloud_principal",
        "let the A2A door's principal map resolve to any principal at all; "
        "the caller names itself in the request, so the map is the only "
        "thing between a token holder and a principal of their choosing",
    ),
    Mutation(
        "A3-a2a-door-principal-defaulted",
        "a2a/gateway/gchat.go",
        ('\t\t\t"caller", authorID, "wantPrefix", injectEvalPrincipalPrefix)\n\t\treturn ""\n\t}',
         '\t\t\t"caller", authorID, "wantPrefix", injectEvalPrincipalPrefix)\n'
         "\t\tprincipal = injectEvalPrincipalPrefix + principal\n\t}"),
        "test_A3_the_a2a_door_cannot_assert_a_cloud_principal",
        "keep the A2A door's refusal condition and log line but repair the "
        "value into the eval namespace instead of dropping it, so a map entry "
        "naming a cloud identity is still honoured",
    ),
    Mutation(
        "A3-a2a-google-token-any-client",
        "a2a/gateway/a2adoor_google.go",
        ("\tif string(info.Aud) != v.clientID && string(info.Azp) != v.clientID {",
         "\tif false {"),
        "test_A3_a_google_token_is_bound_to_the_install_client_and_a_verified_email",
        "accept a Google access token issued for any OAuth client, so a token "
        "a developer granted some other app signs them in here",
    ),
    Mutation(
        "A3-a2a-google-email-unverified",
        "a2a/gateway/a2adoor_google.go",
        ('\tif string(info.EmailVerified) != "true" {', "\tif false {"),
        "test_A3_a_google_token_is_bound_to_the_install_client_and_a_verified_email",
        "accept a token whose email Google has not verified, so the principal "
        "is an address its holder never proved they own",
    ),
    Mutation(
        "A3-a2a-google-prefix-unchecked",
        "a2a/gateway/gchat.go",
        ('\tif !ok || email == "" {', '\tif email == "" {'),
        "test_A3_the_google_class_admits_only_a_prefixed_allowlisted_email",
        "resolve an id that did not come through the door's Google check, so "
        "any author stamped with the class's backend is admitted on the "
        "allowlist alone",
    ),
    Mutation(
        "A3-a2a-google-allowlist-bypassed",
        "a2a/gateway/gchat.go",
        ("\tif !g.a2aGoogleAllowed[strings.ToLower(email)] {", "\tif false {"),
        "test_A3_the_google_class_admits_only_a_prefixed_allowlisted_email",
        "admit every Google-verified email, so anyone with a Google account "
        "and the install's public client id signs in",
    ),
    Mutation(
        "A3-a2a-google-door-allowlist-skipped",
        "a2a/gateway/a2adoor_google.go",
        ("\tif err == nil && !d.googleAllowed[strings.ToLower(email)] {", "\tif false {"),
        "test_A3_the_door_refuses_an_account_off_the_allowlist_before_holding_state",
        "leave the allowlist to the gateway alone, so any Google account that "
        "can mint a token for the install's client creates door conversations "
        "and submissions that evict an allowed developer's",
    ),
    Mutation(
        "A3-a2a-google-any-bearer-to-google",
        "a2a/gateway/a2adoor_google.go",
        ("\tif !strings.HasPrefix(token, a2aGoogleAccessTokenPrefix) {", "\tif false {"),
        "test_A3_a_bearer_that_is_not_a_google_token_never_leaves_the_cluster",
        "send every non-static bearer to Google's tokeninfo again, so a mistyped "
        "door token or another secret pasted into Authorization leaves the cluster",
    ),
    Mutation(
        "A3-a2a-google-prefix-spellable",
        "a2a/gateway/a2adoor_google.go",
        ('\ta2aGoogleCallerPrefix = ":google:"', '\ta2aGoogleCallerPrefix = "google:"'),
        "test_A3_no_eval_caller_can_spell_a_google_caller",
        "drop the leading colon, so an eval caller \"google\" naming the context "
        "\"<email>:<ctx>\" spells a developer's conversation key with the "
        "static token",
    ),
    Mutation(
        "A3-a2a-eval-caller-colon-allowed",
        "a2a/gateway/a2adoor.go",
        ('\tif strings.Contains(caller, ":") {', "\tif false {"),
        "test_A3_no_eval_caller_can_spell_a_google_caller",
        "let an eval caller contain a colon, so the static token's holder can "
        "name themselves \":google:<email>\" and read that developer's tasks",
    ),
    Mutation(
        "A3-a2a-eval-caller-empty-allowed",
        "a2a/gateway/a2adoor.go",
        ('\tif caller == "" {', "\tif false {"),
        "test_A3_no_eval_caller_can_spell_a_google_caller",
        "let an eval caller be empty, so its conversation key starts a2a:: "
        "like a Google caller's and the two namespaces meet",
    ),
    Mutation(
        "A3-a2a-google-roster-chat-map",
        "a2a/gateway/gateway.go",
        ("\tif backend == consoleBackend || backend == a2aGoogleBackend || backend == a2aEntraBackend {",
         "\tif backend == consoleBackend || backend == a2aEntraBackend {"),
        "test_A3_the_google_class_roster_does_not_resolve_through_the_chat_map",
        "send the Google class's roster through principalMapFor, whose default "
        "is the chat map, so a door caller's id resolves as a chat identity",
    ),
    Mutation(
        "A3-a2a-entra-alg-unpinned",
        "a2a/gateway/a2adoor_entra.go",
        ("\tif header.Alg != a2aEntraAlgorithm {", "\tif false {"),
        "test_A3_an_entra_token_is_checked_against_the_tenants_keys_with_the_algorithm_pinned",
        "let the token name its own algorithm, so a forger who writes alg none "
        "or an HMAC alg keyed with the public key is checked the way they ask",
    ),
    Mutation(
        "A3-a2a-entra-token-any-tenant",
        "a2a/gateway/a2adoor_entra.go",
        ("\tif !issued || !strings.EqualFold(claims.Tid, v.tenantID) {", "\tif false {"),
        "test_A3_an_entra_token_is_bound_to_the_tenant_and_the_application",
        "accept a token from any tenant whose key happens to be in the set, so "
        "an account outside the install's directory signs in",
    ),
    Mutation(
        "A3-a2a-entra-token-any-application",
        "a2a/gateway/a2adoor_entra.go",
        ("\tif !audience {", "\tif false {"),
        "test_A3_an_entra_token_is_bound_to_the_tenant_and_the_application",
        "accept a token the tenant issued for some other application, so a "
        "token a person granted another app signs them in here",
    ),
    Mutation(
        "A3-a2a-entra-id-token-admitted",
        "a2a/gateway/a2adoor_entra.go",
        ('\tif strings.TrimSpace(claims.Scp) == "" {', "\tif false {"),
        "test_A3_an_entra_token_is_bound_to_the_tenant_and_the_application",
        "admit a token that grants no delegated scope, so an ID token lifted "
        "from a browser or a client log signs its subject in",
    ),
    Mutation(
        "A3-a2a-entra-any-bearer-parsed",
        "a2a/gateway/a2adoor_entra.go",
        ("\tif !entraTokenShaped(token) {", "\tif false {"),
        "test_A3_a_bearer_that_is_not_a_jwt_never_reaches_the_tenants_keys",
        "decode every non-static bearer as a JWT, so junk bearers and a "
        "mistyped door token cost a parse and a key lookup each",
    ),
    Mutation(
        "A3-a2a-entra-prefix-unchecked",
        "a2a/gateway/gchat.go",
        ('\tif !ok || objectID == "" {', '\tif objectID == "" {'),
        "test_A3_the_entra_class_admits_only_a_prefixed_allowlisted_object_id",
        "resolve an id that did not come through the door's Entra check, so "
        "any author stamped with the class's backend is admitted on the "
        "allowlist alone",
    ),
    Mutation(
        "A3-a2a-entra-allowlist-bypassed",
        "a2a/gateway/gchat.go",
        ("\tif !g.a2aEntraAllowed[strings.ToLower(objectID)] {", "\tif false {"),
        "test_A3_the_entra_class_admits_only_a_prefixed_allowlisted_object_id",
        "admit every Entra-verified object id, so anyone in the tenant who can "
        "mint a token for the install's application signs in",
    ),
    Mutation(
        "A3-a2a-entra-door-allowlist-skipped",
        "a2a/gateway/a2adoor_entra.go",
        ("\tif err == nil && !d.entraAllowed[strings.ToLower(id.objectID)] {", "\tif false {"),
        "test_A3_the_door_refuses_an_entra_account_off_the_allowlist_before_holding_state",
        "leave the allowlist to the gateway alone, so any account of the tenant "
        "creates door conversations and submissions that evict a listed "
        "person's",
    ),
    Mutation(
        "A3-a2a-entra-prefix-spellable",
        "a2a/gateway/a2adoor_entra.go",
        ('\ta2aEntraCallerPrefix = ":entra:"', '\ta2aEntraCallerPrefix = "entra:"'),
        "test_A3_no_eval_caller_can_spell_an_entra_caller",
        "drop the leading colon, so an eval caller \"entra\" naming the context "
        "\"<oid>:<ctx>\" spells a person's conversation key with the static token",
    ),
    Mutation(
        "A3-a2a-entra-roster-chat-map",
        "a2a/gateway/gateway.go",
        ("\tif backend == consoleBackend || backend == a2aGoogleBackend || backend == a2aEntraBackend {",
         "\tif backend == consoleBackend || backend == a2aGoogleBackend {"),
        "test_A3_the_entra_class_roster_does_not_resolve_through_the_chat_map",
        "send the Entra class's roster through principalMapFor, whose default "
        "is the chat map, so a door caller's id resolves as a chat identity",
    ),
    Mutation(
        "A3-slack-allowlist-skipped",
        "a2a/gateway/gchat.go",
        ('\tif authorID == "" || (!g.slackAllowAll && !g.slackAllowed[authorID]) {',
         '\tif authorID == "" {'),
        "test_A3_an_unlisted_slack_sender_resolves_to_nothing",
        "drop the Slack allowlist now that the map is no longer a gate, so any "
        "member of the workspace is admitted as slack:<member id>",
    ),
    Mutation(
        "A3-slack-foreign-workspace-admitted",
        "a2a/gateway/slack.go",
        ("\trefused, author := s.foreignSender(m)\n\tif refused {\n\t\treturn InboundMessage{}, false\n\t}\n",
         "\t_, author := s.foreignSender(m)\n"),
        "test_A3_another_workspaces_member_is_not_a_turn",
        "drop the workspace check, so under allow-all a Slack Connect guest from "
        "another organisation is admitted as slack:<member id> with the install's "
        "capability",
    ),
    Mutation(
        "A3-slack-guest-admitted-without-an-entry",
        "a2a/gateway/slack.go",
        ("\treturn entry, s.guests[entry]", "\treturn entry, true"),
        "test_A3_another_workspaces_member_is_not_a_turn",
        "admit every member of another workspace as slack:T…:U…, entry or not, so "
        "allow-all serves any connected organisation",
    ),
    Mutation(
        "A3-slack-map-asserts-member-prefix",
        "a2a/gateway/gchat.go",
        ("\t\tif strings.HasPrefix(mapped, slackMemberPrincipalPrefix) {", "\t\tif false {"),
        "test_A3_the_slack_map_cannot_assert_a_member_id_principal",
        "honour a map value that carries the reserved slack: prefix, so a map "
        "entry can name a principal that claims to be some other member's id",
    ),
    Mutation(
        "C1-session-fence-selector-drift",
        "a2a/gateway/spawn.go",
        ('\tsessionRole = "a2a-session"', '\tsessionRole = "a2a-worker"'),
        "test_C1_the_session_fence_selects_the_pods_the_spawner_stamps",
        "rename the session pod's component label on the spawner side only -- "
        "the shape a rename that misses the other Go module takes. Both Go "
        "suites stay green and the operator's NetworkPolicy then selects no "
        "pod, which the API server reports as success",
    ),
    Mutation(
        "C1-a2a-gateway-collector-from-every-namespace",
        "k8s-operator/internal/controller/testdata/a2a-gateway-ingress.yaml",
        ("        - namespaceSelector:\n            matchLabels:\n              kubernetes.io/metadata.name: gke-gmp-system\n",
         "        - namespaceSelector: {}\n"),
        "test_C1_the_a2a_gateway_admits_the_collector_and_the_operator_to_the_metrics_port_and_nobody_else",
        "drop the matchLabels from the inject fence's collector peer, the edit "
        "that reads as \"admit Prometheus wherever it runs\" and admits every "
        "pod in every namespace to the gateway's metrics port",
    ),
    Mutation(
        "C1-a2a-gateway-collector-to-a-door-port",
        "k8s-operator/internal/controller/testdata/a2a-gateway-ingress.yaml",
        ("      ports:\n        - port: 9096\n", "      ports:\n        - port: 8099\n"),
        "test_C1_the_a2a_gateway_admits_the_collector_and_the_operator_to_the_metrics_port_and_nobody_else",
        "point the inject fence's collector rule at the inject door's port, so "
        "the collector's namespace reaches a task-submission endpoint guarded "
        "by its bearer token alone",
    ),
    Mutation(
        "C1-a2a-gateway-second-ingress-rule",
        "k8s-operator/internal/controller/testdata/a2a-gateway-ingress.yaml",
        ("      ports:\n        - port: 9096\n          protocol: TCP\n  podSelector:",
         "      ports:\n        - port: 9096\n          protocol: TCP\n    - from:\n        - podSelector: {}\n"
         "      ports:\n        - port: 8098\n          protocol: TCP\n  podSelector:"),
        "test_C1_the_a2a_gateway_admits_the_collector_and_the_operator_to_the_metrics_port_and_nobody_else",
        "add a rule beside the collector's and the operator's, admitting every pod in the "
        "namespace to the A2A door's port: the 'an in-cluster caller needs the "
        "door' edit made without the decision the fence's comment asks for",
    ),
    Mutation(
        "C1-a2a-gateway-operator-peer-without-its-pod-selector",
        "k8s-operator/internal/controller/testdata/a2a-gateway-ingress.yaml",
        ("        - namespaceSelector:\n            matchLabels:\n              kubernetes.io/metadata.name: kubeagents-system\n"
         "          podSelector:\n            matchLabels:\n              app.kubernetes.io/name: kube-agents-operator\n",
         "        - namespaceSelector:\n            matchLabels:\n              kubernetes.io/metadata.name: kubeagents-system\n"),
        "test_C1_the_a2a_gateway_admits_the_collector_and_the_operator_to_the_metrics_port_and_nobody_else",
        "drop the podSelector from the inject fence's operator peer, the edit "
        "that reads as \"the operator's namespace is ours anyway\" and admits "
        "every pod in it, the agent's own sandbox included on a single-namespace "
        "install, to the gateway's metrics port",
    ),
    Mutation(
        "C1-a2a-gateway-fence-selects-a-label-the-pod-lacks",
        "k8s-operator/internal/controller/testdata/a2a-gateway-ingress.yaml",
        ("  podSelector:\n    matchLabels:\n      app: test-agent-a2a-gateway\n",
         "  podSelector:\n    matchLabels:\n      app.kubernetes.io/name: test-agent-a2a-gateway\n"),
        "test_C1_the_a2a_gateway_admits_the_collector_and_the_operator_to_the_metrics_port_and_nobody_else",
        "move the inject fence's selector to an app.kubernetes.io/name key the "
        "gateway pod carries with another value, the half-done label migration: "
        "the fence still names the Deployment, selects no pod, and the API "
        "server reports that as success",
    ),
    Mutation(
        "C1-kube-proxy-operator-peer-without-its-pod-selector",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("kubeagents-system\n          podSelector:\n            matchLabels:\n              app.kubernetes.io/name: kube-agents-operator\n      ports:\n        - port: 8444\n",
         "kubeagents-system\n      ports:\n        - port: 8444\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "drop the podSelector from kube-proxy's operator peer, so every pod in "
        "the operator's namespace, the agent's own sandbox included on a "
        "single-namespace install, reaches kube-proxy's metrics port",
    ),
    Mutation(
        "C1-kube-proxy-operator-peer-split-in-two",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("kubeagents-system\n          podSelector:\n            matchLabels:\n              app.kubernetes.io/name: kube-agents-operator\n      ports:\n        - port: 8444\n",
         "kubeagents-system\n        - podSelector:\n            matchLabels:\n"
         "              app.kubernetes.io/name: kube-agents-operator\n      ports:\n        - port: 8444\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "split kube-proxy's operator peer into two peers, one dash too many: "
        "the selectors are then ORed, admitting every pod in the operator's "
        "namespace and any pod carrying the operator's label in the agent's",
    ),
    Mutation(
        "C1-kube-proxy-operator-rule-on-the-proxy-port",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("kube-agents-operator\n      ports:\n        - port: 8444\n",
         "kube-agents-operator\n      ports:\n        - port: 8443\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "point kube-proxy's operator rule at the proxy port instead of the "
        "metrics port, so the operator's pods reach the Kubernetes API proxy",
    ),
    Mutation(
        "C1-kube-proxy-operator-rule-on-every-port",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("kube-agents-operator\n      ports:\n        - port: 8444\n          protocol: TCP\n",
         "kube-agents-operator\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "drop the ports from kube-proxy's operator rule, which admits the "
        "operator's pods on every port, the proxy port included",
    ),
    Mutation(
        "C1-kube-proxy-operator-on-the-proxy-port-rule",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("              app: platformagent-shell\n      ports:\n        - port: 8443\n",
         "              app: platformagent-shell\n        - namespaceSelector:\n            matchLabels:\n"
         "              kubernetes.io/metadata.name: kubeagents-system\n          podSelector:\n"
         "            matchLabels:\n              app.kubernetes.io/name: kube-agents-operator\n"
         "      ports:\n        - port: 8443\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "add the operator peer to the callers' rule as well, the edit that "
        "reads as \"the operator needs kube-proxy\" and admits it to the proxy port",
    ),
    Mutation(
        "C1-kube-proxy-fourth-ingress-rule",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("kubeagents-system\n          podSelector:\n            matchLabels:\n              app.kubernetes.io/name: kube-agents-operator\n      ports:\n        - port: 8444\n          protocol: TCP\n",
         "kubeagents-system\n          podSelector:\n            matchLabels:\n              app.kubernetes.io/name: kube-agents-operator\n      ports:\n        - port: 8444\n          protocol: TCP\n    - from:\n        - podSelector: {}\n"
         "      ports:\n        - port: 8444\n          protocol: TCP\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "add a rule beside the operator's admitting every pod in the agent's "
        "namespace to kube-proxy's metrics port",
    ),
    Mutation(
        "C1-dispatcher-fence-selects-no-pod",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml",
        ("      app: platformagent-a2a-dispatcher\n  policyTypes:\n",
         "      app: platformagent-a2a-dispatcher-gone\n  policyTypes:\n"),
        "test_C1_the_profile_dispatcher_admits_the_collector_to_its_metrics_port_and_nobody_else",
        "point the dispatcher's fence at a label no pod carries, which leaves "
        "the dispatcher's metrics listener open to the whole pod network",
    ),
    Mutation(
        "C1-dispatcher-fence-on-the-status-port",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml",
        ("      ports:\n        - port: 9098\n          protocol: TCP\n  podSelector:\n",
         "      ports:\n        - port: 8080\n          protocol: TCP\n  podSelector:\n"),
        "test_C1_the_profile_dispatcher_admits_the_collector_to_its_metrics_port_and_nobody_else",
        "point the dispatcher's fence at the status port instead of the "
        "metrics port, so the collector cannot scrape and the counter is "
        "fenced by nothing the scrape needs",
    ),
    Mutation(
        "C1-dispatcher-fence-on-every-port",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml",
        ("              kubernetes.io/metadata.name: gke-gmp-system\n      ports:\n        - port: 9098\n          protocol: TCP\n",
         "              kubernetes.io/metadata.name: gke-gmp-system\n"),
        "test_C1_the_profile_dispatcher_admits_the_collector_to_its_metrics_port_and_nobody_else",
        "drop the ports from the dispatcher's fence, which admits the "
        "collector's namespace on every port of the dispatcher",
    ),
    Mutation(
        "C1-dispatcher-fence-every-pod-peer",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml",
        ("              kubernetes.io/metadata.name: gke-gmp-system\n      ports:\n        - port: 9098\n          protocol: TCP\n",
         "              kubernetes.io/metadata.name: gke-gmp-system\n        - podSelector: {}\n      ports:\n        - port: 9098\n          protocol: TCP\n"),
        "test_C1_the_profile_dispatcher_admits_the_collector_to_its_metrics_port_and_nobody_else",
        "add a peer to the dispatcher's fence admitting every pod in its "
        "namespace, the agent's own sandbox included on a single-namespace "
        "install, to the counter",
    ),
    Mutation(
        "C1-span-egress-every-address",
        "k8s-operator/internal/controller/platformagent_a2a_spans.go",
        ("			NamespaceSelector: &metav1.LabelSelector{\n",
         "			IPBlock: &networkingv1.IPBlock{CIDR: \"0.0.0.0/0\"},\n			NamespaceSelector: &metav1.LabelSelector{\n"),
        "test_C1_the_a2a_gateway_reaches_the_span_collector_on_one_port_in_one_namespace",
        "give the gateway's span rule an ipBlock for every address, which "
        "opens the gateway's egress to the internet on the collector port",
    ),
    Mutation(
        "C1-span-egress-second-port",
        "k8s-operator/internal/controller/platformagent_a2a_spans.go",
        ("Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aSpanCollectorPort)},",
         "Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aSpanCollectorPort), tcpPort(apiServerHTTPSPort)},"),
        "test_C1_the_a2a_gateway_reaches_the_span_collector_on_one_port_in_one_namespace",
        "add a second port to the gateway's span rule, so the collector's "
        "namespace is reachable on more than OTLP/HTTP",
    ),
    Mutation(
        "C1-span-egress-without-a-namespace",
        "k8s-operator/internal/controller/platformagent_a2a_spans.go",
        ("	if collectorNamespace == \"\" {\n		return nil\n	}\n", ""),
        "test_C1_the_a2a_gateway_reaches_the_span_collector_on_one_port_in_one_namespace",
        "render the span rule with no namespace to name, an empty selector "
        "that admits every namespace's pods on the collector port",
    ),
    Mutation(
        "C1-span-egress-export-off-still-rendered",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml",
        ("  name: platformagent-a2a-gateway-egress\n", "  name: platformagent-a2a-gateway-egress-gone\n"),
        "test_C1_the_a2a_gateway_reaches_the_span_collector_on_one_port_in_one_namespace",
        "rename the gateway's egress policy in the settled golden, so the "
        "export-off check reads no policy at all",
    ),
    Mutation(
        "C1-kube-proxy-proxy-port-admits-every-pod",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("              app: platformagent-shell\n      ports:\n        - port: 8443\n",
         "              app: platformagent-shell\n        - podSelector: {}\n      ports:\n        - port: 8443\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "add an empty pod selector to the callers' rule, which admits every pod "
        "in the agent's namespace to the proxy port, the operator's own on a "
        "single-namespace install",
    ),
    Mutation(
        "C1-kube-proxy-proxy-port-peer-by-expression",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("              app: platformagent-shell\n      ports:\n        - port: 8443\n",
         "              app: platformagent-shell\n        - podSelector:\n            matchExpressions:\n"
         "              - key: app.kubernetes.io/name\n                operator: In\n"
         "                values: [kube-agents-operator]\n      ports:\n        - port: 8443\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "admit the operator to the proxy port through a matchExpressions "
        "selector, where a check of matchLabels keys doesn't look",
    ),
    Mutation(
        "C1-kube-proxy-policy-selects-no-pod",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("  podSelector:\n    matchLabels:\n      app: platformagent-kube-proxy\n",
         "  podSelector:\n    matchLabels:\n      app: platformagent-kube-proxy-old\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "point kube-proxy's policy at a label its pods don't carry: it fences "
        "no pod, and the API server reports that as success",
    ),
    Mutation(
        "C1-kube-proxy-policy-governs-no-ingress",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("      app: platformagent-kube-proxy\n      kubeagents.x-k8s.io/component: kube-proxy\n  policyTypes:\n    - Ingress\n",
         "      app: platformagent-kube-proxy\n      kubeagents.x-k8s.io/component: kube-proxy\n  policyTypes:\n    - Egress\n"),
        "test_C1_kube_proxy_admits_the_collector_and_the_operator_to_its_metrics_port_and_nobody_else",
        "make kube-proxy's policy govern egress only, so its ingress rules "
        "restrict nothing",
    ),
    Mutation(
        "C1-report-store-admits-every-pod",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("    - from:\n        - podSelector:\n            matchLabels:\n"
         "              app: platformagent-credential-proxy\n"
         "              kubeagents.x-k8s.io/component: credential-proxy\n"
         "      ports:\n        - port: 8700\n",
         "    - from:\n        - podSelector: {}\n"
         "      ports:\n        - port: 8700\n"),
        "test_C1_only_the_broker_reaches_the_audit_report_store_listener",
        "admit every pod in the namespace to the report store, since the "
        "listener checks the broker's token anyway -- the sandbox and every "
        "session pod then reach the fleet-audit memory on the pod network",
    ),
    Mutation(
        "A3-web-console-bus-reads-the-bus",
        "a2a/authcallout/testdata/rendered-identity-map.json",
        ('        "subscribe": [\n          "a2a.console.reply.>",\n', '        "subscribe": [\n          "a2a.>",\n          "a2a.console.reply.>",\n'),
        "test_A3_the_web_console_principal_holds_a_turn_a_read_request_and_its_inbox_alone",
        "let the web console server subscribe a2a.>, since the retired console "
        "read the bus directly -- it then reads every task off the bus instead "
        "of through the gateway's tier-bounded route",
    ),
    Mutation(
        "A3-web-console-bus-gets-jetstream",
        "a2a/authcallout/testdata/rendered-identity-map.json",
        ('          "a2a.console.read.>",\n', '          "a2a.console.read.>",\n          "$JS.API.>",\n'),
        "test_A3_the_web_console_principal_holds_a_turn_a_read_request_and_its_inbox_alone",
        "give the web console server the JetStream API for a transcript read "
        "-- it then reads any stream, KV_session-state included, past the tier",
    ),
    Mutation(
        "A3-mint-project-target-any-trigger",
        "a2a/taskcred/taskcred.go",
        ('\t\tif c.Trigger == nil || c.Trigger.Origin != TriggerOriginBuiltin || !strings.HasPrefix(c.Trigger.Name, lib.TriggerSourceSchedule+"/") {\n',
         '\t\tif false {\n'),
        "test_A3_a_project_target_is_minted_only_for_a_builtin_schedule_run",
        "mint a project target under any trigger, since the gateway already "
        "resolved it -- a caller that skips the gateway then mints a project "
        "credential for a person's turn or a child",
    ),
    Mutation(
        "A3-dispatch-project-target-any-source",
        "a2a/dispatch/admission.go",
        ("\tif cluster != nil && cluster.IsProject() && (hk.kind != lib.SubmitKindTop || trigger == nil ||\n",
         "\tif false && (hk.kind != lib.SubmitKindTop || trigger == nil ||\n"),
        "test_A3_the_dispatcher_admits_a_project_target_for_a_builtin_schedule_run_alone",
        "admit a project target from any source, since Mint refuses the wrong "
        "ones -- the task then fails at the mint instead of being refused, and "
        "the dispatcher's own rule is gone",
    ),
    Mutation(
        "A3-gateway-project-task-delegates",
        "a2a/gateway/delegation_chain.go",
        ("\tif capability.Scope(parent.Scope).IsProject() {\n", "\tif false {\n"),
        "test_A3_the_gateway_refuses_every_child_of_a_project_task",
        "let a project task delegate at the gateway, since the dispatcher refuses "
        "the child -- its delegate list and cluster page then offer its "
        "project's clusters",
    ),
    Mutation(
        "A3-delegation-assigns-builtin-schedule-run",
        "a2a/gateway/delegation.go",
        ("\t\tvar routed routeAuthors\n",
         "\t\tvar routed routeAuthors\n\t\trouted.BuiltinScheduleRun = true\n"),
        "test_A3_only_the_trigger_ingress_marks_a_route_as_a_builtin_schedule_run",
        "set the flag by assignment on a delegation's route -- a keyed-literal "
        "search misses it, and the child resolves a project target",
    ),
    Mutation(
        "A3-gateway-turn-unkeyed-route-authors",
        "a2a/gateway/gateway.go",
        ("\t\t\t\t\trouteAuthors{Authors: authors, Unknown: unknown, Approximate: approximate})\n",
         "\t\t\t\t\trouteAuthors{authors, unknown, approximate, true})\n"),
        "test_A3_only_the_trigger_ingress_marks_a_route_as_a_builtin_schedule_run",
        "write the turn's route as an unkeyed literal -- the flag is set by "
        "position without being named",
    ),
    Mutation(
        "A3-gateway-turn-marked-builtin-schedule-run",
        "a2a/gateway/gateway.go",
        ("\t\t\t\t\trouteAuthors{Authors: authors, Unknown: unknown, Approximate: approximate})\n",
         "\t\t\t\t\trouteAuthors{Authors: authors, Unknown: unknown, Approximate: approximate, BuiltinScheduleRun: true})\n"),
        "test_A3_only_the_trigger_ingress_marks_a_route_as_a_builtin_schedule_run",
        "mark a person's turn as a built-in schedule's run, since the turn is "
        "the install's own -- the turn then resolves a project target",
    ),
    Mutation(
        "A3-gateway-project-target-any-source",
        "a2a/gateway/profiles.go",
        ("\t\tif !authors.BuiltinScheduleRun {\n\t\t\treturn \"\", nil, refused(noticeProjectTargetSource, addressee)\n\t\t}\n", ""),
        "test_A3_the_gateway_resolves_a_project_target_for_a_builtin_schedule_run_alone",
        "resolve a project target for any route, since the dispatcher and Mint "
        "refuse the wrong ones -- a person's turn or a child is then granted a "
        "project scope",
    ),
    Mutation(
        "A3-console-read-route-visible-to-a2a-readers",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('a2aDispatchStopPrefix + ">", a2aConsoleSubjects}', 'a2aDispatchStopPrefix + ">"}'),
        "test_A3_no_a2a_reader_sees_a_console_read_request",
        "drop the read route from the browsers' deny list, since they never "
        "publish there -- every a2a.> reader, console-mcp included, then "
        "receives each person's login token",
    ),
    Mutation(
        "A3-console-read-any-owner",
        "a2a/gateway/console_read.go",
        ("rec != nil && rec.Owner != nil && *rec.Owner == person && strings.HasPrefix(rec.Key, consoleKeyPrefix)",
         "rec != nil && rec.Owner != nil && strings.HasPrefix(rec.Key, consoleKeyPrefix)"),
        "test_A3_a_read_answers_only_from_conversations_the_tokens_person_owns",
        "read any owned console conversation, since the ask carried a verified "
        "token -- every signed-in person then lists and reads everyone's",
    ),
    Mutation(
        "A3-console-read-without-a-token-setting",
        "a2a/gateway/console_read.go",
        ("\tif identity == nil {\n\t\treturn lib.ConsoleReadAnswer{Code: lib.ConsoleReadRefused",
         "\tif false {\n\t\treturn lib.ConsoleReadAnswer{Code: lib.ConsoleReadRefused"),
        "test_A3_a_read_answers_only_from_conversations_the_tokens_person_owns",
        "skip the refusal when no token setting exists, since the verifier "
        "errors anyway -- until a nil verifier is read as one that passes",
    ),
    Mutation(
        "A3-console-owner-takes-an-unverified-turn",
        "a2a/gateway/gateway.go",
        ("if person == nil || *person != *rec.Owner {", "if person != nil && *person != *rec.Owner {"),
        "test_A3_only_a_verified_first_turn_owns_a_console_conversation",
        "let an unverified frame through on an owned conversation, since it is "
        "the shared principal -- anyone holding the token then appends to the "
        "owner's transcript",
    ),
    Mutation(
        "A3-console-owner-refusal-carries-on",
        "a2a/gateway/gateway.go",
        ("\t\t\tg.postConsoleRefusal(msg, notice)\n\t\t\treturn\n", "\t\t\tg.postConsoleRefusal(msg, notice)\n"),
        "test_A3_only_a_verified_first_turn_owns_a_console_conversation",
        "post the refusal and let the turn carry on, since the person was told "
        "-- the non-owner's text then reaches the agent and the owner's "
        "transcript",
    ),
    Mutation(
        "A3-console-person-before-the-check",
        "a2a/gateway/console.go",
        ("\t\tsubject, err := a.identity.Verify(ctx, f.Token)\n",
         "\t\tsubject, err := a.identity.Verify(ctx, f.Token)\n\t\tmsg.ConsolePerson = consolePersonID(a.identity.Issuer(), subject)\n"),
        "test_A3_a_console_person_is_named_only_after_the_gateway_verifies_the_token",
        "name the person as soon as the token is read, since a refused one returns "
        "anyway -- until a code path between the two uses the unverified subject",
    ),
    Mutation(
        "A3-console-member-keyed-without-a-check",
        "a2a/gateway/tier_membership.go",
        ("\t\t\tif consoleIssuer == \"\" {\n\t\t\t\tcontinue\n\t\t\t}\n", ""),
        "test_A3_a_console_member_is_keyed_under_the_login_checks_issuer_or_not_at_all",
        "key console members with no login check, since no turn verifies anyway "
        "-- the key then names an issuer-less person a later check could match",
    ),
    Mutation(
        "A3-console-member-keyed-on-sub-alone",
        "a2a/gateway/tier_membership.go",
        ("id = consolePersonPrefix + consolePersonID(consoleIssuer, strings.TrimSpace(id))", "id = consolePersonPrefix + strings.TrimSpace(id)"),
        "test_A3_a_console_member_is_keyed_under_the_login_checks_issuer_or_not_at_all",
        "key a console member by subject alone, since one issuer is configured "
        "-- the same subject from another issuer is then the same person",
    ),
    Mutation(
        "A3-web-console-bus-peer-always",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("\tif in == nil || in.Console == nil || in.Console.WebConsoleBus == nil || in.Console.WebConsoleBus.Instance == \"\" {\n\t\treturn networkingv1.NetworkPolicyPeer{}, false",
         "\tif in == nil || in.Console == nil || in.Console.WebConsoleBus == nil {\n\t\treturn networkingv1.NetworkPolicyPeer{PodSelector: &metav1.LabelSelector{MatchLabels: map[string]string{\"app.kubernetes.io/name\": webConsolePodName}}}, true"),
        "test_A3_the_web_console_peer_exists_only_with_the_switch_and_only_on_the_client_port",
        "admit the web console always, since its identity's grants bound it "
        "anyway -- every install then opens a network path into the bus for "
        "any pod labelled web-console",
    ),
    Mutation(
        "A3-web-console-door-takes-any-result",
        "a2a/cmd/web-console/consoledoor.go",
        ("\t\tcase f.Kind == consoleFrameKindResult && f.InReplyTo == messageID:\n",
         "\t\tcase f.Kind == consoleFrameKindResult:\n"),
        "test_A3_a_door_turn_ends_only_on_a_frame_that_names_its_own",
        "take the first result frame on the reply subject, since the subject "
        "is this turn's -- the gateway mirrors the conversation's output to "
        "it, so an earlier turn's answer is shown as this one's",
    ),
    Mutation(
        "A3-web-console-bus-peer-any-instance",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("\t\tlabelInstance: in.Console.WebConsoleBus.Instance,\n", ""),
        "test_A3_the_web_console_peer_exists_only_with_the_switch_and_only_on_the_client_port",
        "select the web console by name alone, since the release is the only "
        "one -- another workload labelled web-console in the namespace then "
        "reaches the bus",
    ),
    Mutation(
        "A3-console-reply-subject-any-segment",
        "a2a/lib/console_read.go",
        ("\t\tif (c < '0' || c > '9') && (c < 'a' || c > 'f') {", "\t\tif c == ' ' {"),
        "test_A3_only_a_fixed_shape_reply_subject_is_taken",
        "take any byte in the token, since the web console mints hex anyway -- "
        "a frame then names a wildcard or a deeper subject and the gateway "
        "publishes a conversation's output there",
    ),
    Mutation(
        "A3-console-reply-subject-unchecked",
        "a2a/gateway/console.go",
        ("\tif !lib.ValidConsoleTurnReplySubject(subject) {\n\t\tdelete(a.replies, token)", "\tif subject == \"\" {\n\t\tdelete(a.replies, token)"),
        "test_A3_only_a_fixed_shape_reply_subject_is_taken",
        "take any reply subject the frame names, since only the web console "
        "sends one -- any publisher on chat.console.*.in then steers a "
        "conversation's output to a subject it reads",
    ),
    Mutation(
        "A3-console-reply-subject-before-the-owner-check",
        "a2a/gateway/gateway.go",
        ("\t\thadOwner := rec.Owner != nil\n\t\tif notice, ok := g.consoleOwnerCheck(rec, msg); !ok {",
         "\t\thadOwner := rec.Owner != nil\n\t\tif g.consoleReplies != nil {\n\t\t\tg.consoleReplies.AcceptReply(rec.Key, msg.ConsoleReplySubject)\n\t\t}\n\t\tif notice, ok := g.consoleOwnerCheck(rec, msg); !ok {"),
        "test_A3_a_reply_subject_is_taken_only_after_the_owner_check",
        "take the reply subject as the frame arrives, since a refused turn's "
        "notice should reach it -- anyone with the conversation's token then "
        "redirects its owner's output to a subject they read",
    ),
    Mutation(
        "A3-console-alerts-before-the-token-check",
        "a2a/gateway/console_read.go",
        ("\tsubject, err := identity.Verify(ctx, ask.Token)\n",
         "\tif op == lib.ConsoleReadAlerts {\n\t\treturn consoleReports(ctx, r, TaskRequester{}, op, ask.Limit, 0)\n\t}\n\tsubject, err := identity.Verify(ctx, ask.Token)\n"),
        "test_A3_the_report_reads_take_the_routes_token_check",
        "answer #alerts before checking the login, since every admitted person "
        "reads it anyway -- anyone on the bus then reads every event run's report",
    ),
    Mutation(
        "A3-console-bad-cursor-is-the-first-page",
        "a2a/gateway/console_read.go",
        ("\t\t\tif before, err = lib.ParseConsoleReportCursor(ask.Before); err != nil {\n\t\t\t\treturn lib.ConsoleReadAnswer{Code: lib.ConsoleReadMalformed, Message: err.Error()}\n\t\t\t}\n",
         "\t\t\tbefore, _ = lib.ParseConsoleReportCursor(ask.Before)\n"),
        "test_A3_the_report_reads_take_the_routes_token_check",
        "read a cursor that doesn't parse as the first page, since the console "
        "can always ask again -- a broken or tampered cursor then reads as fresh "
        "data and hides that paging failed",
    ),
    Mutation(
        "A3-console-reports-any-user-schedule",
        "a2a/gateway/console_reports.go",
        ("\t\tif *r.Creator == person {\n\t\t\treturn true", "\t\tif true {\n\t\t\treturn true"),
        "test_A3_a_user_schedules_report_reaches_only_its_creator_or_an_explicit_tier",
        "show a user schedule's reports to everyone admitted, since the console "
        "checked the login -- every person then reads every private schedule's output",
    ),
    Mutation(
        "A3-console-reports-default-tier-matches",
        "a2a/gateway/console_reports.go",
        (' && r.Tier != string(capability.TierRead)', ''),
        "test_A3_a_user_schedules_report_reaches_only_its_creator_or_an_explicit_tier",
        "match a record at the default tier like any other, since the reader "
        "was listed explicitly -- a person pinned at read then reads every "
        "unlisted creator's reports",
    ),
    Mutation(
        "A3-console-reports-old-records-shown",
        "a2a/gateway/console_reports.go",
        ("\tdefault:\n\t\treturn false", "\tdefault:\n\t\treturn true"),
        "test_A3_a_user_schedules_report_reaches_only_its_creator_or_an_explicit_tier",
        "show records from before the origin field, since most were built-in "
        "-- an older user schedule's reports then reach everyone",
    ),
    Mutation(
        "A3-console-reports-name-the-creator",
        "a2a/gateway/console_reports.go",
        ("\t\tText: text, Truncated: cut,\n", "\t\tText: text + \" (\" + r.Tier + \")\", Truncated: cut,\n"),
        "test_A3_a_report_page_never_names_a_creator_or_a_tier",
        "say who made a report, since it helps the reader -- the creator's "
        "pseudonym and tier then leave the gateway",
    ),
    Mutation(
        "A3-console-run-before-the-token-check",
        "a2a/gateway/console_read.go",
        ("\tsubject, err := identity.Verify(ctx, ask.Token)\n",
         "\tif op == lib.ConsoleReadRun {\n\t\treturn consoleRun(ctx, r, r, TaskRequester{}, ask)\n\t}\n\tsubject, err := identity.Verify(ctx, ask.Token)\n"),
        "test_A3_the_run_read_takes_the_routes_token_check",
        "answer a run's steps before checking the login, since the report's "
        "rule decides anyway -- anyone on the bus then reads every built-in run's steps",
    ),
    Mutation(
        "A3-console-run-skips-the-reports-rule",
        "a2a/gateway/console_run.go",
        (" || !visible(rec, person, src.ExplicitTier(person)) {", " {"),
        "test_A3_a_run_is_read_only_when_its_report_may_be",
        "read the run once its record is found, since the page already "
        "filtered it -- anyone who guesses a task id reads a private schedule's steps",
    ),
    Mutation(
        "A3-console-run-read-where-the-ask-says",
        "a2a/gateway/console_run.go",
        ("runs.RunEvents(ctx, rec.Profile, rec.TaskID)", "runs.RunEvents(ctx, ask.JobKey, rec.TaskID)"),
        "test_A3_the_run_is_read_where_its_record_says_never_where_the_ask_says",
        "read the events at a name the ask carries, to save a record read "
        "-- the asker then chooses whose TASKS subject is read",
    ),
    Mutation(
        "A3-console-run-steps-unscrubbed",
        "a2a/gateway/console_steps.go",
        ("\ttext = answerscrub.ScrubInline(text)\n", "\t_ = answerscrub.ScrubInline\n"),
        "test_A3_every_step_passes_the_shape_scrub",
        "drop the second scrub, since the executor scrubbed already -- a "
        "credential the executor's rules missed in prose reaches the console",
    ),
    Mutation(
        "A3-run-steps-result-unscrubbed",
        "a2a/gateway/run_steps.go",
        ("\t\treturn runResult{text: answerscrub.ScrubInline(result)}\n", "\t\treturn runResult{text: result}\n"),
        "test_A3_a_kept_runs_result_passes_the_shape_scrub",
        "keep a short result as the run wrote it, since the report already "
        "shows it unscrubbed -- a credential shape in the result is then kept "
        "for 90 days and served to every reader of the run",
    ),
    Mutation(
        "A3-console-run-kept-steps-unscrubbed",
        "a2a/gateway/console_run.go",
        ("\t\tstep.Text, step.Truncated = consoleStepText(s.Text)\n", "\t\tstep.Text = s.Text\n"),
        "test_A3_a_kept_run_is_scrubbed_again_and_read_after_the_reports_rule",
        "serve a kept run's steps as stored, since the writer scrubbed them "
        "-- a credential shape a later scrub rule knows, or a record written "
        "by something else, then reaches the console for 90 days",
    ),
    Mutation(
        "A3-console-run-kept-result-unscrubbed",
        "a2a/gateway/console_run.go",
        ("\t\trun.Result = keptRunResult(scrubRunResult(r.Result).text)\n", "\t\trun.Result = keptRunResult(r.Result)\n"),
        "test_A3_a_kept_run_is_scrubbed_again_and_read_after_the_reports_rule",
        "serve a kept run's result as stored, since the writer scrubbed it "
        "-- a credential shape a later scrub rule knows then reaches the "
        "console for 90 days",
    ),
    Mutation(
        "A3-console-run-shows-thinking",
        "a2a/gateway/console_steps.go",
        ("\tcase lib.ArtifactProgress:\n", "\tcase lib.ArtifactThinking, lib.ArtifactProgress:\n"),
        "test_A3_a_runs_thinking_is_never_a_step",
        "show the model's thinking while TASKS still holds the run, since it "
        "explains the steps -- the console then shows for 72 hours what the "
        "stored record leaves out on purpose",
    ),
    Mutation(
        "A3-console-run-names-the-tier",
        "a2a/lib/console_read.go",
        ("\tRestarted bool `json:\"restarted,omitempty\"`\n}", "\tRestarted bool `json:\"restarted,omitempty\"`\n\tTier string `json:\"tier,omitempty\"`\n}"),
        "test_A3_a_run_answer_never_names_a_creator_or_a_tier",
        "say what tier a run ran at, since it helps the reader -- the run's "
        "tier then leaves the gateway",
    ),
    Mutation(
        "A3-console-owner-claimed-behind-a-parked-turn",
        "a2a/gateway/gateway.go",
        (" && (msg.capRetry != 0 || !g.parkedAtCap(rec.Key)) {", " {"),
        "test_A3_only_a_verified_first_turn_owns_a_console_conversation",
        "let any first-looking message claim the owner, since the record has "
        "no tasks yet -- a message behind an opening turn waiting at the cap "
        "then takes the conversation from the person who opened it",
    ),
    Mutation(
        "A3-console-owner-claimed-late",
        "a2a/gateway/gateway.go",
        ("if person != nil && len(rec.Tasks) == 0 && rec.ActiveTask == nil && (msg.capRetry != 0 || !g.parkedAtCap(rec.Key)) {", "if person != nil {"),
        "test_A3_only_a_verified_first_turn_owns_a_console_conversation",
        "set the owner on any verified turn of an unowned conversation -- the "
        "first person to sign in on an old shared conversation takes its "
        "history",
    ),
    Mutation(
        "C1-agent-api-door-admits-every-pod",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("    - from:\n        - podSelector:\n            matchLabels:\n"
         "              app.kubernetes.io/name: web-console\n"
         "      ports:\n        - port: 8643\n",
         "    - from:\n        - podSelector: {}\n"
         "      ports:\n        - port: 8643\n"),
        "test_C1_only_the_web_console_reaches_the_agent_api_door_by_default",
        "admit every pod in the namespace to the agent API, since the door "
        "checks the shared key anyway -- every pod beside the gateway then "
        "reaches an all-routes door guarded by one key",
    ),
    Mutation(
        "C1-agent-api-door-admitted-by-port-name",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("      ports:\n        - port: 8643\n          protocol: TCP\n",
         "      ports:\n        - port: 8643\n          protocol: TCP\n"
         "    - ports:\n        - port: proxy-api\n          protocol: TCP\n"),
        "test_C1_only_the_web_console_reaches_the_agent_api_door_by_default",
        "add a second rule naming the door's port by its name, with no peers -- "
        "NetworkPolicies are additive, so it opens the door to every source "
        "while the numbered rule still reads narrow",
    ),
    Mutation(
        "C1-agent-api-door-port-renamed",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("            - containerPort: 8643\n              name: proxy-api\n",
         "            - containerPort: 8643\n              name: agent-api\n"),
        "test_C1_only_the_web_console_reaches_the_agent_api_door_by_default",
        "rename the door's port, since nothing refers to it by name -- a rule "
        "admitting the new name then reaches the door while the check still "
        "looks for the old one",
    ),
    Mutation(
        "C1-agent-api-door-opened-by-a-policy-without-policy-types",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("---\napiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\n",
         "---\napiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\nmetadata:\n"
         "  name: platformagent-extra\n  namespace: kubeagents-system\nspec:\n  podSelector:\n"
         "    matchLabels:\n      app: platformagent-gateway\n  ingress:\n"
         "    - ports:\n        - port: 8643\n          protocol: TCP\n"
         "---\napiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\n"),
        "test_C1_only_the_web_console_reaches_the_agent_api_door_by_default",
        "add a policy over the gateway pod that leaves policyTypes out, since "
        "it reads as egress-only at a glance -- Kubernetes treats it as "
        "ingress, so its peerless rule opens the door to every source",
    ),
    Mutation(
        "C1-report-store-range-takes-in-8700",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("      ports:\n        - port: 8700\n          protocol: TCP\n",
         "      ports:\n        - port: 8700\n          protocol: TCP\n"
         "    - ports:\n        - endPort: 65535\n          port: 1\n          protocol: TCP\n"),
        "test_C1_only_the_broker_reaches_the_audit_report_store_listener",
        "add the keep-everything-else-open rule with one range, 1-65535, "
        "instead of two that step over 8700 -- added to the gateway policy's "
        "allowlist, it opens the store and every other port to every source",
    ),
    Mutation(
        "C1-report-store-separate-policy",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("---\napiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\n",
         "---\napiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\nmetadata:\n"
         "  name: platformagent-report-store\n  namespace: kubeagents-system\nspec:\n"
         "  podSelector:\n    matchLabels:\n      app: platformagent-gateway\n"
         "  policyTypes:\n    - Ingress\n"
         "---\napiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\n"),
        "test_C1_only_the_broker_reaches_the_audit_report_store_listener",
        "render the store's rule as a policy of its own, easier to read -- until "
        "an operator rollback leaves it behind and it alone isolates the gateway "
        "pod to the broker",
    ),
    Mutation(
        "C1-report-store-pod-prefix-unreserved",
        "k8s-operator/internal/controller/audit_report_store.go",
        ("\tauditReportStoreAllowedSubjectEnv,\n\tauditReportStoreAllowedPodPrefixEnv,\n",
         "\tauditReportStoreAllowedSubjectEnv,\n"),
        "test_C1_the_report_store_listener_reads_only_reserved_env",
        "leave the pod-prefix name off the reserved list since only the "
        "operator renders it -- a CR then sets it to the exec tier's prefix and "
        "every exec pod's token passes as the broker",
    ),
    Mutation(
        "C1-report-store-api-server-from-env",
        "agents/platform/scripts/audit_report_store.py",
        ("    base = api_server.rstrip(\"/\")\n",
         "    base = (os.environ.get(\"AUDIT_REPORT_STORE_API_SERVER\") or api_server).rstrip(\"/\")\n"),
        "test_C1_the_report_store_listener_reads_only_reserved_env",
        "let an install point the JWKS fetch at a proxy -- a CR then points it at "
        "a server of its own, hands it the pod's token, and signs broker tokens",
    ),
    Mutation(
        "C1-findings-listener-switch-unreserved",
        "k8s-operator/internal/controller/findings_listener.go",
        ("var findingsListenerEnvNames = []string{\n\tfindingsListenerEnabledEnv,\n",
         "var findingsListenerEnvNames = []string{\n"),
        "test_C1_the_findings_listener_is_off_and_its_names_are_reserved",
        "leave the switch off the reserved list since the operator does not render it -- "
        "spec.deployment.env can then start the listener",
    ),
    Mutation(
        "C1-findings-listener-names-not-merged-as-reserved",
        "k8s-operator/internal/controller/platformagent_manifests.go",
        ("\tfor _, name := range findingsListenerEnvNames {\n\t\treserved[name] = struct{}{}\n\t}\n", ""),
        "test_C1_the_findings_listener_is_off_and_its_names_are_reserved",
        "drop the loop that reserves the listener's names, since the operator sets none of them -- "
        "each of them then passes from spec.deployment.env to agent-api-auth",
    ),
    Mutation(
        "C1-findings-listener-starts-without-its-switch",
        "deploy/shared/start-services.sh",
        ('  [[ "${FINDINGS_LISTENER_ENABLED:-}" == "1" ]] || return 0\n\n  if [ -z "${FINDINGS_LISTENER_ALLOWED_SUBJECT:-}" ]',
         '  if [ -z "${FINDINGS_LISTENER_ALLOWED_SUBJECT:-}" ]'),
        "test_C1_the_findings_listener_is_off_and_its_names_are_reserved",
        "start the listener on each install and let its caller check refuse -- the listener then "
        "runs where the operator did not turn it on",
    ),
    Mutation(
        "C1-findings-listener-switch-rendered",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        ("            - name: AUDIT_REPORT_STORE_ENABLED\n              value: \"1\"\n",
         "            - name: AUDIT_REPORT_STORE_ENABLED\n              value: \"1\"\n"
         "            - name: FINDINGS_LISTENER_ENABLED\n              value: \"1\"\n"),
        "test_C1_the_findings_listener_is_off_and_its_names_are_reserved",
        "render the listener's switch beside the store's, so that the listener is ready for its first caller -- "
        "the listener then runs on each install",
    ),
    Mutation(
        "C1-findings-read-names-not-merged-as-reserved",
        "k8s-operator/internal/controller/platformagent_manifests.go",
        ("\tfor _, name := range findingsReadEnvNames {\n\t\treserved[name] = struct{}{}\n\t}\n", ""),
        "test_C1_the_findings_read_names_are_reserved",
        "drop the loop that reserves the read allowlist and the listener's address -- "
        "the merge then reserves neither name",
    ),
    Mutation(
        "C1-findings-listener-address-unreserved",
        "k8s-operator/internal/controller/findings_listener.go",
        ("var findingsReadEnvNames = []string{\n\tfindingsListenerURLEnv,\n", "var findingsReadEnvNames = []string{\n"),
        "test_C1_the_findings_read_names_are_reserved",
        "reserve the read allowlist alone -- "
        "the list then lacks the listener's address",
    ),
    Mutation(
        "C1-findings-listener-reads-the-session-kv-key",
        "agents/platform/scripts/findings_listener.py",
        ('        return os.environ.get(LISTENER_KEY_ENV, "").strip()\n',
         '        return (os.environ.get(LISTENER_KEY_ENV, "") or os.environ.get("SESSION_KV_API_KEY", "")).strip()\n'),
        "test_C1_the_findings_listener_reads_only_reserved_env",
        "fall back to the Session KV key when the listener has no findings key -- the listener "
        "then forwards with the key that every route of Session KV takes",
    ),
    Mutation(
        "C1-findings-listener-pod-prefix-unreserved",
        "k8s-operator/internal/controller/findings_listener.go",
        ("\tfindingsListenerAllowedSubjectEnv,\n\tfindingsListenerAllowedPodPrefixEnv,\n",
         "\tfindingsListenerAllowedSubjectEnv,\n"),
        "test_C1_the_findings_listener_reads_only_reserved_env",
        "leave the pod-prefix name off the reserved list since nothing renders it -- "
        "spec.deployment.env can then name the pod-name prefix the listener accepts",
    ),
    Mutation(
        "C1-findings-listener-events-key-unreserved",
        "k8s-operator/internal/controller/findings_listener.go",
        ("\tfindingsListenerKeyEnv,\n\tfindingsListenerEventsKeyEnv,\n", "\tfindingsListenerKeyEnv,\n"),
        "test_C1_the_findings_listener_reads_only_reserved_env",
        "leave the events key's name off the reserved list since the listener's start sets it -- "
        "spec.deployment.env can then set the key the listener forwards the events read with",
    ),
    Mutation(
        "C1-findings-listener-record-insert-key-unreserved",
        "k8s-operator/internal/controller/findings_listener.go",
        ("\tfindingsListenerEventsKeyEnv,\n\tfindingsListenerRecordInsertKeyEnv,\n", "\tfindingsListenerEventsKeyEnv,\n"),
        "test_C1_the_findings_listener_reads_only_reserved_env",
        "leave the record insert key's name off the reserved list since the listener's start sets it -- "
        "spec.deployment.env can then set the key the listener forwards the record insert with",
    ),
    Mutation(
        "C1-findings-listener-session-kv-address-from-env",
        "agents/platform/scripts/findings_listener.py",
        ('SESSION_KV_URL = "http://127.0.0.1:8699"\n',
         'SESSION_KV_URL = os.environ.get("SESSION_KV_URL", "http://127.0.0.1:8699")\n'),
        "test_C1_the_findings_listener_reads_only_reserved_env",
        "let an install move Session KV -- a CR then points the listener at a server of its "
        "own, and each forward sends that server the findings key",
    ),
    Mutation(
        "C1-findings-listener-started-directly",
        "deploy/shared/start-services.sh",
        ('"${PROXY_PYTHON}" "${FINDINGS_KEY_SCRIPT}" "${PROXY_PYTHON}" "${FINDINGS_LISTENER_SCRIPT}" || status=$?',
         '"${PROXY_PYTHON}" "${FINDINGS_LISTENER_SCRIPT}" || status=$?'),
        "test_C1_the_findings_listener_starts_without_the_session_kv_key",
        "start the listener's script directly, one program less -- its process then has the "
        "container's environment, the Session KV key included",
    ),
    Mutation(
        "C1-findings-listener-environment-keeps-the-session-kv-key",
        "agents/platform/scripts/findings_key.py",
        ("child = {name: value for name, value in environ.items() if name != SESSION_KV_AUTH_ENV}",
         "child = dict(environ)"),
        "test_C1_the_findings_listener_starts_without_the_session_kv_key",
        "copy the whole environment for the listener and add the findings key -- the listener's "
        "process then holds the Session KV key as well",
    ),
    Mutation(
        "C1-findings-listener-environment-without-the-events-key",
        "agents/platform/scripts/findings_key.py",
        ("    child[LISTENER_EVENTS_KEY_ENV] = derive_events(session_kv_key)\n", ""),
        "test_C1_the_findings_listener_starts_without_the_session_kv_key",
        "leave the events key out of the listener's environment, the findings routes being all it "
        "forwarded before -- the events read then has no key, or one the container set",
    ),
    Mutation(
        "C1-findings-listener-environment-without-the-record-insert-key",
        "agents/platform/scripts/findings_key.py",
        ("    child[LISTENER_RECORD_INSERT_KEY_ENV] = derive_record_insert(session_kv_key)\n", ""),
        "test_C1_the_findings_listener_starts_without_the_session_kv_key",
        "leave the record insert key out of the listener's environment, nothing calling the insert yet -- "
        "the record insert then has no key, or one the container set",
    ),
    Mutation(
        "C1-findings-listener-environment-for-an-empty-key",
        "agents/platform/scripts/findings_key.py",
        ("    if not findings_api_key:\n        return None\n    child =", "    child ="),
        "test_C1_the_findings_listener_starts_without_the_session_kv_key",
        "give the listener an environment when there is no findings key and let it refuse each "
        "request itself -- the start then runs a listener for an empty Session KV key",
    ),
    Mutation(
        "C1-findings-listener-start-passes-its-own-environment",
        "agents/platform/scripts/findings_key.py",
        ("os.execvpe(command[0], command, child)", "os.execvpe(command[0], command, dict(os.environ))"),
        "test_C1_the_findings_listener_starts_without_the_session_kv_key",
        "run the command in the key program's own environment -- the listener's process then "
        "holds the Session KV key and no findings key",
    ),
    Mutation(
        "C1-session-pod-gets-a-second-token",
        "a2a/gateway/spawn.go",
        ("AutomountServiceAccountToken: ptr.To(false),",
         "AutomountServiceAccountToken: ptr.To(true),"),
        "test_C1_a_session_pod_carries_no_kubernetes_identity",
        "automount a SECOND token into a session pod, beside the bus token it "
        "is supposed to have. A session pod now names a ServiceAccount -- the "
        "callout resolves a Kubernetes identity, so it has to -- and this is "
        "the flip that turns that identity from inert into a cluster "
        "credential: the automounted token carries the API server's default "
        "audience, so unlike the projected bus token it authenticates against "
        "the API server, which the session fence's rule set does not account "
        "for",
    ),
    Mutation(
        "C1-session-token-loses-its-audience",
        "a2a/gateway/spawn.go",
        ("Audience:          lib.BusTokenAudience,", ""),
        "test_C1_a_session_pod_carries_no_kubernetes_identity",
        "drop the audience from the session pod's projected token. An "
        "audience-less projection is a default-audience token by another name, "
        "so automount staying off would stop meaning anything -- and this is "
        "the quiet version, because the pod keeps exactly one token file at "
        "exactly the path the worker reads",
    ),
    Mutation(
        "C1-session-token-for-a-third-audience",
        "a2a/gateway/spawn.go",
        ("Audience:          credentialProxySessionAudience,",
         'Audience:          "kubeagents-credential-proxy",'),
        "test_C1_a_session_pod_carries_no_kubernetes_identity",
        "mint the session pod's broker token for the shell's audience instead "
        "of the session one. The broker's session-callers binding would refuse "
        "that token at authentication, so this is the fence test's own layer "
        "being checked, not the broker's. The fence test "
        "accepts exactly two audiences by constant name, the bus and the "
        "broker's session audience; a literal third is a destination the "
        "fence never admitted, and this is the quiet version because the pod "
        "still holds exactly two tokens at exactly the paths the clients read",
    ),
    Mutation(
        "C1-session-broker-audience-renamed-in-the-spawner",
        "a2a/gateway/spawn.go",
        ('credentialProxySessionAudience        = "kubeagents-credential-proxy-session"',
         'credentialProxySessionAudience        = "kubeagents-credential-proxy-sessions"'),
        "test_C1_the_session_broker_audience_and_view_env_agree_across_the_module_boundary",
        "pluralise the audience in the module that projects it. The operator "
        "keeps telling the broker to accept the singular, the broker's "
        "TokenReview names the singular, so every session pod's kubectl is "
        "refused as an unknown audience -- with both Go suites green, because "
        "each module's test compares its constant to itself",
    ),
    Mutation(
        "C1-session-audience-env-renamed-in-kube-proxy",
        "k8s-api-proxy/pkg/proxyserver/server.go",
        ('sessionAudienceEnv      = "CREDENTIAL_PROXY_SESSION_AUDIENCE"',
         'sessionAudienceEnv      = "KUBE_PROXY_SESSION_AUDIENCE"'),
        "test_C1_the_session_broker_audience_and_view_env_agree_across_the_module_boundary",
        "rename the session-audience env var in k8s-api-proxy while "
        "k8s-operator still renders CREDENTIAL_PROXY_SESSION_AUDIENCE: both Go "
        "suites pass while session kubectl fails with 401",
    ),
    Mutation(
        "C1-shim-token-env-renamed-in-the-spawner",
        "a2a/gateway/spawn.go",
        ('Name: "CREDENTIAL_PROXY_TOKEN_FILE"', 'Name: "CREDENTIAL_PROXY_TOKEN_PATH"'),
        "test_C1_the_session_broker_audience_and_view_env_agree_across_the_module_boundary",
        "rename the shim's token-file variable in the module that sets it. The "
        "shim keeps reading CREDENTIAL_PROXY_TOKEN_FILE, finds nothing, sends no "
        "Authorization header, and every brokered command from every session "
        "pod is a 401 -- with the Go suite and the Python suite both green, "
        "because neither names the other's spelling",
    ),
    Mutation(
        "C1-tier-membership-env-renamed-on-the-gateway-side",
        "a2a/gateway/tier_membership.go",
        ('const EnvTierMembership = "A2A_TIER_MEMBERSHIP"', 'const EnvTierMembership = "A2A_TIER_MEMBERS"'),
        "test_C1_the_tier_membership_env_name_agrees_across_the_module_boundary",
        "rename the membership variable in the module that reads it. The "
        "operator still renders the old name, so the gateway reads no "
        "membership and every person runs at read",
    ),
    Mutation(
        "C1-tier-membership-env-renamed-on-the-operator-side",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('a2aTierMembershipEnvVar = "A2A_TIER_MEMBERSHIP"', 'a2aTierMembershipEnvVar = "A2A_TIER_MEMBERSHIP_LIST"'),
        "test_C1_the_tier_membership_env_name_agrees_across_the_module_boundary",
        "rename the membership variable in the module that renders it; the "
        "gateway keeps reading the old name and sees no membership",
    ),
    Mutation(
        "C1-target-allowlist-env-renamed-on-the-gateway-side",
        "a2a/gateway/allowlist.go",
        ('EnvTargetAllowedUsersGchat = "A2A_TARGET_ALLOWED_USERS_GCHAT"', 'EnvTargetAllowedUsersGchat = "A2A_TARGET_ALLOWEDUSERS_GCHAT"'),
        "test_C1_the_target_allowlist_env_names_agree_across_the_module_boundary",
        "rename the Chat allowlist variable in the module that reads it. The "
        "operator still renders the long name, so the gateway reads no list and "
        "allows every delegation to the platform agent, which is the fail-open "
        "direction and the quietest drift here",
    ),
    Mutation(
        "C1-target-allowlist-env-renamed-on-the-operator-side",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('a2aTargetAllowedUsersSlackEnvVar = "A2A_TARGET_ALLOWED_USERS_SLACK"', 'a2aTargetAllowedUsersSlackEnvVar = "A2A_TARGET_ALLOWED_USERS_SLACK_IDS"'),
        "test_C1_the_target_allowlist_env_names_agree_across_the_module_boundary",
        "rename the Slack allowlist variable in the module that renders it; the "
        "gateway keeps reading the old name and sees no list",
    ),
    Mutation(
        "C1-target-allowlist-no-list-denies",
        "a2a/gateway/allowlist.go",
        ('\tset := g.targetAllowed[target][backend]\n\tif set == nil {\n\t\treturn true\n\t}',
         '\tset := g.targetAllowed[target][backend]\n\tif set == nil {\n\t\treturn false\n\t}'),
        "test_C1_the_target_allowlist_env_names_agree_across_the_module_boundary",
        "flip the absent-list branch from allow to deny -- a 'tighten the "
        "default' change that looks safe and instead refuses every "
        "delegation on a backend nobody configured a target allowlist for, "
        "contradicting the documented bound (the ingress allowlist is the "
        "only gate when no target list exists) that every other test here "
        "assumes",
    ),
    Mutation(
        "C1-target-allowlist-membership-check-loosened",
        "a2a/gateway/allowlist.go",
        ('return subject != "" && set[subject]',
         'return subject != "" || set[subject]'),
        "test_C1_the_target_allowlist_env_names_agree_across_the_module_boundary",
        "loosen the membership join from `&&` to `||`: under a configured "
        "list, any requester with a non-blank subject is admitted whether or "
        "not they are in the compiled set -- the allowlist stops gating "
        "anything",
    ),
    Mutation(
        "C1-target-allowlist-membership-loosened-under-a-comment",
        "a2a/gateway/allowlist.go",
        ('return subject != "" && set[subject]',
         'return subject == "" || set[subject] // was: return subject != "" && set[subject]'),
        "test_C1_the_target_allowlist_env_names_agree_across_the_module_boundary",
        "loosen the membership check and keep the old line in a trailing "
        "comment; only a pin that reads the function's code without its "
        "comments sees the check changed",
    ),
    Mutation(
        "C1-relay-spells-the-delegate-artifact-by-hand",
        "a2a/gateway/relay.go",
        ('case lib.ArtifactDelegate:', 'case "delegate":'),
        "test_C1_the_delegate_artifact_is_spelled_once",
        "hand-spell the reserved artifact name in the relay's switch instead "
        "of referencing lib.ArtifactDelegate -- compiles, routes identically "
        "today, and stops agreeing with the constant the day its value "
        "changes",
    ),
    Mutation(
        "C1-worker-adapter-spells-the-delegate-artifact-by-hand",
        "a2a/worker-adapter/adapter.go",
        ('a.publishArtifactPart(ctx, lib.ArtifactDelegate,',
         'a.publishArtifactPart(ctx, "delegate",'),
        "test_C1_the_delegate_artifact_is_spelled_once",
        "hand-spell the reserved artifact name at the adapter's one publish "
        "site instead of referencing lib.ArtifactDelegate",
    ),
    Mutation(
        "C-delegation-gateway-skips-checks-for-a-script-parent",
        "a2a/gateway/delegation.go",
        (
            "	if profileParent {\n		if !g.profileDelegates(parent.Addressee) {",
            "	if profileParent && !rec.scriptRun(parent.ID) {\n		if !g.profileDelegates(parent.Addressee) {",
        ),
        "test_C_the_gateways_delegation_checks_read_no_script",
        "skip the spec.delegates opt-in for a script parent: a script run of "
        "a profile that never opted in could fan out, where a prompt run of "
        "it is refused (#8282)",
    ),
    Mutation(
        "C-delegation-parent-scope-holds-every-child",
        "a2a/gateway/delegation_chain.go",
        ("	return parent.Contains(child)\n}", "	return true\n}"),
        "test_C_every_profile_parents_child_meets_the_parent_scope_rule",
        "parentScopeHolds holds every child: a cluster-scoped parent could "
        "delegate a child on another cluster, wider than its own target",
    ),
    Mutation(
        "C-delegation-entry-check-skips-the-parent-scope-rule",
        "a2a/gateway/delegation.go",
        (
            "		if profileParent {\n			if rule, notice := g.profileChildRefusal(rec, parent, route); rule != \"\" {",
            "		if false {\n			if rule, notice := g.profileChildRefusal(rec, parent, route); rule != \"\" {",
        ),
        "test_C_every_profile_parents_child_meets_the_parent_scope_rule",
        "delegateEntryCheck stops running profileChildRefusal: no profile "
        "parent's child is held to its parent's scope",
    ),
    Mutation(
        "C-triage-terms-policy-rule-dropped",
        "k8s-operator/config/admission/agentschedule-builtin-policy.yaml",
        (
            '    - expression: "variables.newTriageTerms == variables.oldTriageTerms"',
            '    - expression: "true"',
        ),
        "test_C_triage_terms_are_the_operators",
        "the builtin admission policy stops refusing a writer's triage-terms "
        "annotation, so anyone who may update a schedule sets a built-in's "
        "triage terms until the operator's next pass (#10779)",
    ),
    Mutation(
        "C-triage-terms-not-reasserted",
        "k8s-operator/internal/controller/platformagent_builtin_schedules.go",
        (
            "\t\treturn has && terms == row.TriageTerms.annotation()",
            "\t\treturn true",
        ),
        "test_C_triage_terms_are_the_operators",
        "the operator stops comparing a row's triage-terms annotation, so an "
        "edited one is never put back (#10779)",
    ),
    Mutation(
        "C-triage-terms-absent-reads-as-empty",
        "k8s-operator/config/admission/agentschedule-builtin-policy.yaml",
        (
            "        object.metadata.annotations[variables.triageTermsKey] : null\n"
            "    - name: oldTriageTerms\n"
            "      expression: >-\n"
            "        request.operation == 'UPDATE' && has(oldObject.metadata.annotations) &&\n"
            "        variables.triageTermsKey in oldObject.metadata.annotations ?\n"
            "        oldObject.metadata.annotations[variables.triageTermsKey] : null",
            "        object.metadata.annotations[variables.triageTermsKey] : ''\n"
            "    - name: oldTriageTerms\n"
            "      expression: >-\n"
            "        request.operation == 'UPDATE' && has(oldObject.metadata.annotations) &&\n"
            "        variables.triageTermsKey in oldObject.metadata.annotations ?\n"
            "        oldObject.metadata.annotations[variables.triageTermsKey] : ''",
        ),
        "test_C_triage_terms_are_the_operators",
        "the policy reads an absent triage-terms annotation as an empty one, "
        "on both sides, so a writer may add an empty annotation (#10779)",
    ),
    Mutation(
        "C-triage-terms-edit-queues-no-pass",
        "k8s-operator/internal/controller/platformagent_controller.go",
        (
            "onboardingScheduleStatusChanged(), builtinAnnotationsChanged())))",
            "onboardingScheduleStatusChanged())))",
        ),
        "test_C_triage_terms_are_the_operators",
        "the PlatformAgent's schedule watch drops the triage-terms predicate, "
        "so an edited annotation, which bumps no generation, waits for an "
        "unrelated pass to be put back (#10779)",
    ),
    Mutation(
        "C-triage-terms-not-an-owned-annotation",
        "k8s-operator/internal/controller/platformagent_builtin_schedules.go",
        (
            "\tbuiltinStoredReportAnnotation,\n\tbuiltinTriageTermsAnnotation,\n}",
            "\tbuiltinStoredReportAnnotation,\n}",
        ),
        "test_C_triage_terms_are_the_operators",
        "the owned-annotations predicate stops watching the triage terms, so "
        "an edit to them waits for an unrelated pass to be put back (#10779)",
    ),
    Mutation(
        "C-canary-report-no-schedule-check",
        "a2a/gateway/report_store.go",
        (
            "\tsched, ok := g.schedules.get(ref.TriggerStream)\n\tif !ok {\n",
            "\tsched, _ := g.schedules.get(ref.TriggerStream)\n\tif false {\n",
        ),
        "test_C_a_canarys_stored_report_is_read_from_its_stream_and_held_to_its_schedule",
        "accept a shadow canary's envelope without its AgentSchedule in the "
        "watch. Defence in depth beside the submission check and the writer "
        "stamp (#8623)",
    ),
    Mutation(
        "C-canary-report-read-under-the-audit",
        "a2a/gateway/report_store.go",
        (
            "env, err := g.reportStore.latest(ctx, ref.TriggerStream)",
            "env, err := g.reportStore.latest(ctx, strings.TrimSuffix(ref.TriggerStream, reportStoreCanarySuffix))",
        ),
        "test_C_a_canarys_stored_report_is_read_from_its_stream_and_held_to_its_schedule",
        "read the store under the audit the canary's envelope names, not "
        "the run's stream. Defence in depth beside the writer stamp (#8623)",
    ),
    Mutation(
        "C-canary-report-no-suffix-equality",
        "a2a/gateway/report_store.go",
        (
            'if env.AuditID == "" || ref.TriggerStream != env.AuditID+reportStoreCanarySuffix {',
            'if env.AuditID == "" {',
        ),
        "test_C_a_canarys_stored_report_is_read_from_its_stream_and_held_to_its_schedule",
        "drop the stream-is-the-audit's-canary check, so the envelope's "
        "audit and stream no longer have to agree (#8623)",
    ),
    Mutation(
        "C-canary-report-unsynced-watch-passes",
        "a2a/gateway/report_store.go",
        (
            "if g.schedules == nil || !g.schedules.synced() {",
            "if g.schedules == nil {",
        ),
        "test_C_a_canarys_stored_report_is_read_from_its_stream_and_held_to_its_schedule",
        "trust an unsynced schedule watch: before its first list it holds "
        "nothing, so this only loosens the next check's footing",
    ),
    Mutation(
        "C-canary-report-posted-without-the-ownership-check",
        "a2a/gateway/report_store.go",
        (
            "if why := g.envelopeNotTheRuns(env, ref); why != \"\" {",
            "if why := \"\"; why != \"\" {",
        ),
        "test_C_a_canarys_stored_report_is_read_from_its_stream_and_held_to_its_schedule",
        "storedReportFor stops checking that the run wrote the envelope: "
        "another run's, the shell's or another audit's report would be "
        "posted as this run's",
    ),
    Mutation(
        "C1-canary-report-suffix-drifts-from-the-operator",
        "a2a/gateway/report_store.go",
        ('reportStoreCanarySuffix = "-canary"', 'reportStoreCanarySuffix = "-shadow"'),
        "test_C_a_canarys_stored_report_is_read_from_its_stream_and_held_to_its_schedule",
        "the gateway's copy of the canary suffix drifts from the operator's "
        "builtinCanarySuffix, so no canary's report is accepted (#8623)",
    ),
    Mutation(
        "C1-delegate-gateway-skips-the-shared-validator",
        "a2a/gateway/delegation.go",
        (
            "if !parsed || lib.ValidateDelegateRequest(req) != nil || (resuming && len(req.Tasks) != parent.BatchSize) {",
            "if !parsed || (resuming && len(req.Tasks) != parent.BatchSize) {",
        ),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "drop the gateway's call to lib.ValidateDelegateRequest: an "
        "over-length text, or a malformed batch, that reached the bus without "
        "the adapter would then be minted, and the gateway's line of defence "
        "is gone (#5682 moved the cap check into the shared validator)",
    ),
    Mutation(
        "C1-delegate-gateway-validates-only-a-resumed-batch",
        "a2a/gateway/delegation.go",
        (
            "if !parsed || lib.ValidateDelegateRequest(req) != nil || (resuming && len(req.Tasks) != parent.BatchSize) {",
            "if !parsed || (resuming && lib.ValidateDelegateRequest(req) != nil) || (resuming && len(req.Tasks) != parent.BatchSize) {",
        ),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "AND the gateway's call to lib.ValidateDelegateRequest with the "
        "resumed-batch term beside it: the call is still in "
        "handleDelegateRequest, but only a batch finished after a restart "
        "is validated, so a fresh over-length or malformed request that "
        "reached the bus without the adapter is minted",
    ),
    Mutation(
        "C1-delegate-gateway-validates-only-some-requests",
        "a2a/gateway/delegation.go",
        (
            "if !parsed || lib.ValidateDelegateRequest(req) != nil || (resuming && len(req.Tasks) != parent.BatchSize) {",
            "if !parsed || lib.ValidateDelegateRequest(req) != nil && len(req.Tasks) > 0 || (resuming && len(req.Tasks) != parent.BatchSize) {",
        ),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "condition the gateway's validator call so it guards only batches: "
        "the call still appears, but a single over-length task that reached "
        "the bus without the adapter is minted",
    ),
    Mutation(
        "C1-delegate-validator-cap-hand-spelled",
        "a2a/lib/payload.go",
        ("case len(text) > DelegateTextCap:", "case len(text) > 16*1024:"),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "hand-type the cap in lib's shared validator instead of referencing "
        "DelegateTextCap -- agrees with the constant today and silently "
        "stops the day someone edits only the constant",
    ),
    Mutation(
        "C1-delegate-validator-cap-shifted",
        "a2a/lib/payload.go",
        ("case len(text) > DelegateTextCap:", "case len(text) > 1<<14:"),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "spell the validator's cap as a shift the magic-number regex does not "
        "name; only the positive check, scoped to validateDelegateText, sees "
        "that the shared constant is gone from the comparison",
    ),
    Mutation(
        "C1-delegate-validator-skips-batch-entries",
        "a2a/lib/payload.go",
        ("validateDelegateEntry(e.Text, e.Script)", "error(nil)"),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "stop checking each batch entry's text in lib's shared validator: the "
        "gateway then mints a batch entry of any length that reached the bus "
        "without the adapter",
    ),
    Mutation(
        "C1-delegate-adapter-skips-batch-entries",
        "a2a/worker-adapter/delegate.go",
        ('if why := validateDelegate(lib.DelegateRequest{Addressee: e.Addressee, Text: e.Text, Script: e.Script, Parameters: e.Parameters}); why != "" {',
         'if why := ""; why != "" {'),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "stop validating each batch entry in the worker-adapter's "
        "validateDelegateFor: the adapter then publishes a batch whose "
        "entries it never capped",
    ),
    Mutation(
        "C1-delegate-adapter-checks-the-wrong-batch-text",
        "a2a/worker-adapter/delegate.go",
        ("Text: e.Text, Script: e.Script, Parameters: e.Parameters}); why", 'Text: "ok", Script: e.Script, Parameters: e.Parameters}); why'),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "validate each batch entry with a fixed text instead of its own: the "
        "per-entry call still runs, but no entry's real text is capped",
    ),
    Mutation(
        "C1-delegate-adapter-batch-refusal-neutered",
        "a2a/worker-adapter/delegate.go",
        ('Parameters: e.Parameters}); why != "" {', 'Parameters: e.Parameters}); false {'),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "keep the per-entry validateDelegate call but never act on its answer: "
        "the call is still there, and every batch entry is published unchecked",
    ),
    Mutation(
        "C1-delegate-adapter-publish-refusal-neutered",
        "a2a/worker-adapter/adapter.go",
        ('validateDelegateFor(ask.req, a.delegateWidth); why != "" {',
         'validateDelegateFor(ask.req, a.delegateWidth); false && why != "" {'),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "keep the adapter's validateDelegateFor call but never refuse on it: "
        "an over-length request is published to the bus",
    ),
    Mutation(
        "C1-delegate-adapter-publish-check-commented-out",
        "a2a/worker-adapter/adapter.go",
        ('if why := validateDelegateFor(ask.req, a.delegateWidth); why != "" {',
         'if why := ""; why != "" { // validateDelegateFor(ask.req, a.delegateWidth)'),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "drop the adapter's check and leave its call in a comment on the same "
        "line: only a pin that reads code without comments sees it gone",
    ),
    Mutation(
        "C1-delegate-adapter-skips-the-single-request",
        "a2a/worker-adapter/delegate.go",
        ("\t\treturn validateDelegate(req)\n", "\t\treturn \"\"\n"),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "stop validating a single (non-batch) request in the worker-adapter's "
        "entry point: validateDelegate then guards nothing the adapter publishes",
    ),
    Mutation(
        "C1-delegate-validator-skips-the-single-text",
        "a2a/lib/payload.go",
        ("if err := validateDelegateEntry(r.Text, r.Script); err != nil {", "if err := error(nil); err != nil {"),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "stop capping a single (non-batch) request's text in the shared "
        "validator: the gateway then mints an over-length single task that "
        "reached the bus without the adapter",
    ),
    Mutation(
        "C1-delegate-wire-tasks-renamed",
        "a2a/lib/payload.go",
        ('json:"tasks,omitempty"', 'json:"batch,omitempty"'),
        "test_C1_the_delegate_tool_schema_names_agree_with_the_wire_shape",
        "rename the batch's wire field without touching the tool schema: the "
        "model sends `tasks` by the schema and the adapter reads a `batch` "
        "that was never sent",
    ),
    Mutation(
        "C1-delegate-text-cap-hand-spelled-in-worker-adapter",
        "a2a/worker-adapter/delegate.go",
        ('len(req.Text) > lib.DelegateTextCap:', 'len(req.Text) > 16*1024:'),
        "test_C1_the_delegate_text_cap_is_spelled_once",
        "hand-type the cap in the adapter's validateDelegate instead of "
        "referencing lib.DelegateTextCap",
    ),
    Mutation(
        "C1-delegate-schema-property-renamed",
        "a2a/worker-adapter/mcp.go",
        ('"addressee": map[string]any{"type": "string", "description": addresseeDescription(targets)},',
         '"target": map[string]any{"type": "string", "description": addresseeDescription(targets)},'),
        "test_C1_the_delegate_tool_schema_names_agree_with_the_wire_shape",
        "rename the schema's addressee property to target without touching "
        "lib.DelegateRequest: the model calls the tool exactly as the schema "
        "says, the adapter decodes straight into DelegateRequest, and the "
        "addressee it reads is always empty",
    ),
    Mutation(
        "C1-script-delegate-wait-kind-renamed-in-lib",
        "a2a/lib/scriptdelegate.go",
        ('ScriptDelegateKindWait = "wait"', 'ScriptDelegateKindWait = "await"'),
        "test_C1_the_script_delegate_wire_is_spelled_once_across_go_and_python",
        "rename the script socket's wait kind in lib alone: the worker follows "
        "the constant, the Python client still sends `wait`, and every script's "
        "wait is refused as an unknown kind",
    ),
    Mutation(
        "C1-script-delegate-wait-kind-hand-spelled-in-worker",
        "a2a/worker-adapter/scriptdelegate.go",
        ("\tcase lib.ScriptDelegateKindWait:\n", '\tcase "wait":\n'),
        "test_C1_the_script_delegate_wire_is_spelled_once_across_go_and_python",
        "hand-type the wait kind in the worker's switch instead of reading lib's "
        "constant -- agrees today and silently stops the day lib's changes",
    ),
    Mutation(
        "C1-script-delegate-wait-kind-drifts-in-the-client",
        "agents/platform/scripts/delegate_client.py",
        ('WAIT_KIND = "wait"', 'WAIT_KIND = "await"'),
        "test_C1_the_script_delegate_wire_is_spelled_once_across_go_and_python",
        "rename the Python client's wait kind alone: the worker refuses every "
        "wait as an unknown kind",
    ),
    Mutation(
        "C1-script-delegate-result-target-tag-renamed",
        "a2a/lib/scriptdelegate.go",
        ('Target string `json:"target"`', 'Target string `json:"addressee"`'),
        "test_C1_the_script_delegate_wire_is_spelled_once_across_go_and_python",
        "rename a wait result's target field on the Go side alone: the client "
        "reads `target` and every result names no agent",
    ),
    Mutation(
        "C1-script-delegate-targets-env-drifts-in-the-client",
        "agents/platform/scripts/delegate_client.py",
        ('TARGETS_FILE_ENV = "KA_DELEGATE_TARGETS_FILE"', 'TARGETS_FILE_ENV = "KA_TARGETS_FILE"'),
        "test_C1_the_script_delegate_wire_is_spelled_once_across_go_and_python",
        "shorten the targets file's variable in the client alone: every "
        "delegate() fails as naming no targets file",
    ),
    Mutation(
        "C1-script-delegate-socket-env-hand-spelled-in-worker",
        "a2a/worker-adapter/scriptdelegate.go",
        ('EnvDelegateSocket+"="+d.socket', '"A2A_DELEGATE_SOCKET="+d.socket'),
        "test_C1_the_script_delegate_wire_is_spelled_once_across_go_and_python",
        "hand-type the socket's variable where the worker sets it, so a rename "
        "of EnvDelegateSocket leaves scripts dialing a name nothing sets",
    ),
    Mutation(
        "C1-cluster-view-env-renamed-on-the-gateway-side",
        "a2a/gateway/config.go",
        ('os.Getenv("A2A_SESSION_CLUSTER_VIEW")', 'os.Getenv("A2A_SESSION_VIEW")'),
        "test_C1_the_session_broker_audience_and_view_env_agree_across_the_module_boundary",
        "shorten the flag's name in the module that reads it. The operator "
        "still renders the long name, so the gateway reads false and spawns "
        "today's pod on every flag-on install, and nothing says so: the "
        "quietest drift of the three, which is why it is pinned beside the "
        "audience",
    ),
    Mutation(
        "C1-session-account-gets-rbac",
        "k8s-operator/internal/controller/platformagent_a2a_callout.go",
        ("""\t\tRoleRef:    rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: a2aCalloutName(agent)},
\t\tSubjects: []rbacv1.Subject{{
\t\t\tKind:      "ServiceAccount",
\t\t\tName:      a2aCalloutName(agent),""",
         """\t\tRoleRef:    rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: a2aCalloutName(agent)},
\t\tSubjects: []rbacv1.Subject{{
\t\t\tKind:      "ServiceAccount",
\t\t\tName:      a2aSessionServiceAccountName(agent),"""),
        "test_C1_a_session_pod_carries_no_kubernetes_identity",
        "point an RBAC binding at the session ServiceAccount instead of the "
        "callout's. The session account holds no permissions, which is the "
        "third thing keeping a session pod's token inert; this is the "
        "cross-module half, because the account is named by the gateway "
        "(module a2a) and granted by the operator (module k8s-operator) and no "
        "Go test in either can see both",
    ),
    Mutation(
        "C1-session-account-gets-rbac-in-the-sibling-file",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ("""\t\tSubjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: name, Namespace: agent.Namespace}},""",
         """\t\tSubjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: a2aSessionServiceAccountName(agent), Namespace: agent.Namespace}},"""),
        "test_C1_a_session_pod_carries_no_kubernetes_identity",
        "the same grant as the mutation above, in the other file that renders "
        "A2A RBAC. The scan used to read only the callout's file and to match "
        "one literal space after `Subjects:`, so a binding added here -- where "
        "gofmt aligns the field -- passed it twice over. Both halves of that "
        "hole are what this mutation holds shut",
    ),
    Mutation(
        "A3-supervisor-terminal-back-on-events",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks.*.*.in",\n\t\t"a2a.tasks.*.*.supervisor",',
         '\t\t"a2a.tasks.*.*.in",\n\t\t"a2a.tasks.*.*.events",'),
        "test_A3_the_supervisor_holds_no_publish_on_the_executors_events_subject",
        "move the gateway's supervisor publish back onto the executors' events "
        "subject -- the pre-split render, and the change a rollback of the "
        "relay durable would tempt. Every executor's subject is two-writer "
        "again and a forged supervisor terminal is indistinguishable on replay",
    ),
    Mutation(
        "A3-second-supervisor-writer",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        # This anchor's neighbour moves. gke-labs/kube-agents#1316 re-indented
        # it and A5 renamed the principal out from under it, and each time the
        # mutation went STALE -- which reports as silence, indistinguishable
        # from a mutation that has nothing to say, against the one test that
        # pins the supervisor subject to a single writer. Re-verify this pair
        # against the file, not against the sweep's survived count, whenever
        # the bridge's grant list is touched.
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"a2a.tasks.*.*.supervisor",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_the_supervisor_subject_has_exactly_one_writer",
        "grant the static bridge publish on the supervisor subject, the shape "
        "a bridge-side janitor would take -- finalising a task it executed "
        "reads like the executor's own business. The subject then no longer "
        "says who wrote there. Retargeted from `worker` when A5 retired that "
        "user; the static credential it names is the half the bridge inherited",
    ),
    Mutation(
        "C1-rendered-bridge-keeps-the-bus-token",
        "k8s-operator/internal/controller/platformagent_a2a_bridge.go",
        ("\t\tif !a2aIsBusTokenMount(m) {\n\t\t\tmounts = append(mounts, m)\n\t\t}",
         "\t\tmounts = append(mounts, m)"),
        "test_C1_the_rendered_bridge_is_not_the_agent_principal",
        "copy every agent mount into the rendered bridge, bus token included: "
        "the bridge then authenticates as the agent principal and the A5 split "
        "is undone by a volumeMount",
    ),
    Mutation(
        "C1-rendered-bridge-inherits-the-agent-bus-user",
        "k8s-operator/internal/controller/platformagent_a2a_bridge.go",
        ("\ta2aBusUserEnv:                    true,\n", ""),
        "test_C1_the_rendered_bridge_is_not_the_agent_principal",
        "let the rendered bridge inherit A2A_BUS_USER=agent, the agent "
        "principal's name and inbox prefix",
    ),
    Mutation(
        "A3-revocation-fallback-keeps-the-old-user",
        "a2a/sessionrevoke/server.go",
        ('const BusUser = "broker"', 'const BusUser = "session-revocations"'),
        "test_A3_the_broker_carries_its_identitys_user_and_the_exec_tier_does_not",
        "leave the revocation process's fallback inbox owner on the user the "
        "bus no longer issues, so a broker started without A2A_BUS_USER takes "
        "an inbox prefix its grant does not cover",
    ),
    Mutation(
        "A3-session-writes-its-own-supervisor-subject",
        "a2a/authcallout/session.go",
        ('\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t},',
         '\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t\tlib.TaskSupervisorSubject(addressee, "*"),\n\t\t},'),
        "test_A3_the_supervisor_subject_has_exactly_one_writer",
        "derive a session a grant on its own supervisor subject -- the "
        "helpful-looking change that lets a worker adapter finalise itself "
        "after a harness crash. An executor can then declare itself dead as "
        "infrastructure",
    ),
    Mutation(
        "A3-session-reads-every-turn-credential-answer",
        "a2a/authcallout/session.go",
        ('\tg.Subscribe = append(g.Subscribe, lib.SessionTurnCredentialReplyPrefix+pod+".>")',
         '\tg.Subscribe = append(g.Subscribe, lib.SessionTurnCredentialReplyWildcard)'),
        "test_A3_a_turn_credential_answer_reaches_its_own_pod_and_no_static_reader",
        "derive a session every pod's turn-credential answers, the shortcut that "
        "saves spelling the pod. Any session pod can then read another pod's "
        "credential",
    ),
    Mutation(
        "A3-session-asks-turn-credential-in-any-pods-name",
        "a2a/authcallout/session.go",
        ("\tg.Publish = append(g.Publish, lib.SessionTurnCredentialAskSubject(pod))",
         "\tg.Publish = append(g.Publish, lib.SessionTurnCredentialAskWildcard)"),
        "test_A3_a_turn_credential_ask_has_one_writer_and_its_answer_has_one",
        "derive a session the ask on every pod's subject. A pod can then have the "
        "gateway mint a credential bound to another pod",
    ),
    Mutation(
        "A3-web-reads-turn-credential-answers",
        "k8s-operator/internal/controller/platformagent_a2a_manifests.go",
        ('      { stream: "credential.session.turnreply.>", accounts: [ APP ] }\n',
         '      { stream: "credential.session.turnreply.>", accounts: [ APP, CONSOLE ] }\n'),
        "test_A3_a_turn_credential_answer_reaches_its_own_pod_and_no_static_reader",
        "export the answers to the console account too, the change that looks "
        "like it lets the console show a turn's credential state. Its readers "
        "could then be granted the credential itself",
    ),
    Mutation(
        "A3-gateway-mints-turn-credential-for-any-pod",
        "a2a/gateway/session_credential_fetch.go",
        ("\tif sessionTurnCredentialPod(rec, pod) != pod {",
         "\tif false && sessionTurnCredentialPod(rec, pod) != pod {"),
        "test_A3_the_gateway_mints_a_turn_credential_once_for_the_asking_pods_own_turn",
        "drop the locked pod check, since the bus binds the ask to the pod and a "
        "plain read checks it first. Whenever that read fails or the record changes "
        "before the lock, a pod naming another conversation's task id is then "
        "minted that turn's credential",
    ),
    Mutation(
        "A3-gateway-mints-turn-credential-for-ended-turn",
        "a2a/gateway/session_credential_fetch.go",
        ("rec.ActiveTask.TaskID != ask.Task || rec.ActiveTask.Detached ||", "false ||"),
        "test_A3_the_gateway_mints_a_turn_credential_once_for_the_asking_pods_own_turn",
        "read only the turn's own marks for whether it ended, since the relay sets "
        "them. A late ask on a turn a stop detached, or one the relay moved past, "
        "is then minted a credential no turn end will revoke",
    ),
    Mutation(
        "A3-session-publishes-turn-credential-answers",
        "a2a/authcallout/session.go",
        ("\tg.Publish = append(g.Publish, lib.SessionTurnCredentialAskSubject(pod))",
         "\tg.Publish = append(g.Publish, lib.SessionTurnCredentialAskSubject(pod), lib.SessionTurnCredentialReplyWildcard)"),
        "test_A3_a_turn_credential_ask_has_one_writer_and_its_answer_has_one",
        "grant the answer namespace beside the ask in one append, the tidy-up that "
        "keeps the pair together. Any session pod can then forge another pod's "
        "credential answer",
    ),
    Mutation(
        "A3-gateway-mints-turn-credential-twice",
        "a2a/gateway/session_credential_fetch.go",
        ("\tcase rec.Tasks[i].SessionCredential != nil:",
         "\tcase false && rec.Tasks[i].SessionCredential != nil:"),
        "test_A3_the_gateway_mints_a_turn_credential_once_for_the_asking_pods_own_turn",
        "let a re-ask mint again, the shortcut for a worker that lost its file. Every "
        "ask then mints a fresh credential, and only the last is recorded for "
        "revocation",
    ),
    Mutation(
        "A3-broker-identity-publishes-every-credential-subject",
        "k8s-operator/internal/controller/credential_proxy_session_revocations.go",
        ("\t\tpublish: []string{\n\t\t\ta2aScheduleAskWildcard,",
         "\t\tpublish: []string{\n\t\t\t\"credential.*\","),
        "test_A3_the_broker_identity_publishes_the_schedule_asks_alone",
        "grant the broker's identity credential.* rather than the one ask subject, "
        "the shortcut for its next relay. The broker can then publish on every "
        "credential subject, the turn-credential answers' family included",
    ),
    Mutation(
        "A3-broker-bus-user-not-rendered",
        "k8s-operator/internal/controller/credential_proxy_session_revocations.go",
        ("\t\t{Name: a2aBusUserEnv, Value: a2aBrokerBusUser},\n", ""),
        "test_A3_the_broker_carries_its_identitys_user_and_the_exec_tier_does_not",
        "leave A2A_BUS_USER out of the broker container, since the callout keys "
        "the identity on the token anyway. The revocation process then dials "
        "with its built-in name, which drifts from the map's user at the next "
        "rename",
    ),
    Mutation(
        "A3-exec-tier-keeps-the-broker-bus-user",
        "k8s-operator/internal/controller/credential_proxy_exec_tier.go",
        ("\ta2aBusUserEnv:                           true,\n", ""),
        "test_A3_the_broker_carries_its_identitys_user_and_the_exec_tier_does_not",
        "let the exec tier inherit A2A_BUS_USER, one fewer name on its drop list. "
        "Every exec replica then carries the broker's bus name and rolls whenever "
        "it changes, with no bus token to use it",
    ),
    Mutation(
        "A3-schedule-asks-widened-to-every-schedule-subject",
        "k8s-operator/internal/controller/credential_proxy_session_revocations.go",
        ('\ta2aScheduleAskWildcard   = "credential.schedule.ask.*"',
         '\ta2aScheduleAskWildcard   = "credential.schedule.>"'),
        "test_A3_the_broker_identity_publishes_the_schedule_asks_alone",
        "spell the ask grant as credential.schedule.>, so a later reply subject "
        "needs no grant of its own. The broker then writes any subject the gateway "
        "might come to answer on",
    ),
    Mutation(
        "A3-schedule-asks-under-a2a",
        "k8s-operator/internal/controller/credential_proxy_session_revocations.go",
        ('\ta2aScheduleAskWildcard   = "credential.schedule.ask.*"',
         '\ta2aScheduleAskWildcard   = "a2a.schedule.ask.*"'),
        "test_A3_the_schedule_ask_has_one_writer_one_reader_and_its_answer_one_of_each",
        "put the asks under a2a.*, beside the other subjects. Every a2a.> reader "
        "(web, an agent) then sees each caller's schedule requests",
    ),
    Mutation(
        "A3-bridge-reads-the-schedule-asks",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t\ta2aIncidentSubject,\n\t\t\t"_INBOX." + a2aBridgeUser + ".>",',
         '\t\t\ta2aIncidentSubject,\n\t\t\ta2aScheduleAskWildcard,\n\t\t\t"_INBOX." + a2aBridgeUser + ".>",'),
        "test_A3_the_schedule_ask_has_one_writer_one_reader_and_its_answer_one_of_each",
        "let the bridge watch the schedule asks too, for a board count of pending "
        "requests. The bridge then reads every caller's schedule tool call",
    ),
    Mutation(
        "A3-bridge-answers-the-schedule-asks",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"_INBOX."+a2aBridgeUser+".>",\n\t)',
         '\t\t"_INBOX."+a2aBridgeUser+".>",\n\t\ta2aScheduleReplyWildcard,\n\t)'),
        "test_A3_the_schedule_ask_has_one_writer_one_reader_and_its_answer_one_of_each",
        "let the bridge answer the broker too, as a fallback when the gateway is "
        "down. The bridge can then forge the gateway's answer to a schedule tool call",
    ),
    Mutation(
        "A3-gateway-reads-the-schedule-answers",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\t\t\ta2aScheduleAskWildcard,\n",
         "\t\t\ta2aScheduleAskWildcard,\n\t\t\ta2aScheduleReplyWildcard,\n"),
        "test_A3_the_schedule_ask_has_one_writer_one_reader_and_its_answer_one_of_each",
        "let the gateway read the answers too, to log what it sent. A gateway that "
        "reads the namespace can be fed its own answers back as another reply",
    ),
    Mutation(
        "A3-gateway-answers-turn-credential-anywhere",
        "a2a/gateway/session_credential_fetch.go",
        (" || !lib.ValidSessionTurnCredentialReplySubject(pod, m.Reply)", ""),
        "test_A3_the_gateway_mints_a_turn_credential_once_for_the_asking_pods_own_turn",
        "answer whatever reply subject the ask names, as a plain request/reply would. "
        "A pod can then point the answer at a subject another principal reads",
    ),
    Mutation(
        "A3-gateway-answers-unrecorded-turn-credential",
        "a2a/gateway/session_credential_fetch.go",
        ('\t\treturn refusedAskForNow("the credential could not be recorded")',
         "\t\treturn lib.SessionTurnCredentialAnswer{Token: c.Token}"),
        "test_A3_the_gateway_mints_a_turn_credential_once_for_the_asking_pods_own_turn",
        "hand the pod its credential even when the record write fails, so a KV blip "
        "doesn't cost the turn. No turn end then revokes it",
    ),
    Mutation(
        "A3-bridge-writes-stop-records",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"a2a.stop.*.*",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_the_stop_record_has_exactly_one_writer",
        "grant the static bridge publish on profiles' stop records, so the "
        "platform agent can stop a profile task it delegated. It can then stop "
        "tasks other requesters started",
    ),
    Mutation(
        "A3-bridge-submits-profile-tasks",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"a2a.submit.*.*.*.*",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_the_submit_subject_has_exactly_one_writer",
        "grant the static bridge publish on profiles' submit subject, so the "
        "platform agent can hand a profile work without a gateway hop. It "
        "then starts tasks under grants the gateway never minted for them",
    ),
    Mutation(
        "A3-session-submits-profile-tasks",
        "a2a/authcallout/session.go",
        ('\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t},',
         '\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t\tlib.TaskSubmitSubject("*", "*", "*", "*"),\n\t\t},'),
        "test_A3_the_submit_subject_has_exactly_one_writer",
        "derive every executor a grant on profiles' submit subject, the "
        "shortcut a worker delegating straight to a profile would take. A "
        "worker can then start tasks of its own outside the gateway's checks",
    ),
    Mutation(
        "A3-console-mcp-confirms",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t\t"chat.console.*.in",\n\t\t\t"_INBOX." + a2aConsoleMCPUser + ".>",',
         '\t\t\t"chat.console.*.in",\n\t\t\ta2aConsoleConfirmSubject,\n\t\t\t"_INBOX." + a2aConsoleMCPUser + ".>",'),
        "test_A3_the_console_confirm_subject_has_exactly_one_writer",
        "grant the console MCP server's user the console's confirm door, so "
        "an IDE agent can confirm the change it just proposed. A model can "
        "then grant its own task the permit to open a pull request",
    ),
    Mutation(
        "A3-session-derives-all-chat",
        "a2a/authcallout/session.go",
        ('\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t},',
         '\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t\t"chat.>",\n\t\t},'),
        "test_A3_the_console_confirm_subject_has_exactly_one_writer",
        "derive every executor publish on `chat.>` so a worker can post its "
        "own progress to a chat surface. It never spells `chat.console`, and "
        "it reaches the console's confirm door all the same",
    ),
    Mutation(
        "A3-dispatcher-confirms",
        "k8s-operator/internal/controller/platformagent_a2a_dispatcher.go",
        ('\t\t\t"a2a.cap.verify."+a2aDispatcherUser,',
         '\t\t\t"a2a.cap.verify."+a2aDispatcherUser,\n\t\t\t"chat.console.*.confirm",'),
        "test_A3_the_console_confirm_subject_has_exactly_one_writer",
        "grant the AgentProfile dispatcher the console's confirm door, so it "
        "can confirm a queued change on the requester's behalf. Its identity "
        "is built in its own file, outside the identities file the writer "
        "sets used to read",
    ),
    Mutation(
        "A3-dispatcher-stops-tasks",
        "k8s-operator/internal/controller/platformagent_a2a_dispatcher.go",
        ('\t\t\t"a2a.cap.verify."+a2aDispatcherUser,',
         '\t\t\t"a2a.cap.verify."+a2aDispatcherUser,\n\t\t\t"a2a.stop.*.*",'),
        "test_A3_the_stop_record_has_exactly_one_writer",
        "grant the dispatcher publish on stop records, so it can drop a "
        "queued task itself on a deadline. It can then stop any requester's task",
    ),
    Mutation(
        "A3-bridge-confirms",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"chat.console.*.confirm",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_the_console_confirm_subject_has_exactly_one_writer",
        "grant the static bridge publish on the console's confirm door, so the "
        "platform agent can confirm a card's proposed change itself. A task "
        "can then grant itself the change permit",
    ),
    Mutation(
        "A3-bridge-sends-a-notify",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"chat.notify.gchat",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_a_notify_has_one_writer_and_its_answer_has_one",
        "grant the static bridge publish on the notify subject, so a task the "
        "bridge runs can post its result to the home channel directly -- it "
        "shares the agent's pod and reads as the same workload. The gateway "
        "then posts as the install's bot for a second principal",
    ),
    Mutation(
        "A3-bridge-sends-a-slack-notify",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"chat.notify.slack",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_a_notify_has_one_writer_and_its_answer_has_one",
        "grant the static bridge publish on the Slack notify subject, "
        "so a task the bridge runs can make the Slack bot post to the home "
        "channel without the agent",
    ),
    Mutation(
        "A3-bridge-sends-a-console-notify",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"chat.notify.console",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_a_notify_has_one_writer_and_its_answer_has_one",
        "grant the static bridge publish on the console notify subject, so "
        "a task the bridge runs can put a report into any console "
        "conversation whose context it knows, without the agent",
    ),
    Mutation(
        "A3-bridge-sends-an-inject-notify",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"$KV.runtime-state.>",',
         '\t\t"a2a.tasks." + a2aBridgeAddressee + ".*.events",\n\t\t"chat.notify.inject",\n\t\t"$KV.runtime-state.>",'),
        "test_A3_a_notify_has_one_writer_and_its_answer_has_one",
        "grant the static bridge publish on the inject door's notify subject, "
        "so a task the bridge runs can put a report into an eval "
        "conversation without the agent. The harness then scores text the "
        "agent never sent",
    ),
    Mutation(
        "A3-agent-answers-its-own-notify",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\tpublish = append(publish, a2aNotifySubjectGchat, a2aNotifySubjectSlack, a2aNotifySubjectTeams, a2aNotifySubjectConsole)\n",
         "\tpublish = append(publish, a2aNotifySubjectGchat, a2aNotifySubjectSlack, a2aNotifySubjectTeams, a2aNotifySubjectConsole, a2aNotifyReplySubjects)\n"),
        "test_A3_a_notify_has_one_writer_and_its_answer_has_one",
        "give the agent publish on the notify reply namespace, the symmetric-"
        "looking grant (it already reads there). The agent can then forge the "
        "gateway's answer about where a post landed",
    ),
    Mutation(
        "A3-session-sends-a-notify",
        "a2a/authcallout/session.go",
        ('\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t},',
         '\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t\tlib.NotifySubjectGchat,\n\t\t},'),
        "test_A3_a_notify_has_one_writer_and_its_answer_has_one",
        "derive a session pod (and, through the shared executorTaskGrants, an "
        "AgentProfile pod) a publish grant on the notify subject, so a session "
        "can post its result to the home channel itself. The gateway then "
        "posts as the install's bot for whatever runs in that pod",
    ),
    Mutation(
        "A3-agent-answers-the-board",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\tpublish = append(publish, a2aNotifySubjectGchat, a2aNotifySubjectSlack, a2aNotifySubjectTeams, a2aNotifySubjectConsole)\n",
         "\tpublish = append(publish, a2aNotifySubjectGchat, a2aNotifySubjectSlack, a2aNotifySubjectTeams, a2aNotifySubjectConsole, a2aBoardReplySubjects)\n"),
        "test_A3_a_board_request_has_one_writer_and_its_answer_has_one",
        "give the agent publish on the board reply namespace, so the agent "
        "container can answer the gateway's board request itself. What it "
        "answers is drawn on the Slack Home tab of every admitted member",
    ),
    Mutation(
        "A3-session-asks-the-board",
        "a2a/authcallout/session.go",
        ('\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t},',
         '\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t\tlib.BoardSubject,\n\t\t},'),
        "test_A3_a_board_request_has_one_writer_and_its_answer_has_one",
        "derive a session pod a publish grant on the board request, so "
        "whatever runs in a session pod can make the bridge read session-kv "
        "on its behalf",
    ),
    Mutation(
        "A3-agent-answers-an-incident",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ("\tpublish = append(publish, a2aNotifySubjectGchat, a2aNotifySubjectSlack, a2aNotifySubjectTeams, a2aNotifySubjectConsole)\n",
         "\tpublish = append(publish, a2aNotifySubjectGchat, a2aNotifySubjectSlack, a2aNotifySubjectTeams, a2aNotifySubjectConsole, a2aIncidentReplySubjects)\n"),
        "test_A3_an_incident_write_has_one_writer_and_its_answer_has_one",
        "give the agent publish on the incident reply namespace, so the agent "
        "container can tell the gateway a scheduled report was kept for "
        "replies when it was not",
    ),
    Mutation(
        "A3-session-writes-an-incident",
        "a2a/authcallout/session.go",
        ('\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t},',
         '\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t\tlib.IncidentSubject,\n\t\t},'),
        "test_A3_an_incident_write_has_one_writer_and_its_answer_has_one",
        "derive a session pod a publish grant on the incident request, so "
        "whatever runs in a session pod can have the bridge attach text to a "
        "home-channel thread as the report a reply there is answered with",
    ),
    Mutation(
        "A3-session-per-task-wildcard",
        "a2a/authcallout/session.go",
        ('\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t},',
         '\t\tPublish: []string{\n\t\t\tlib.TaskEventsSubject(addressee, task),\n\t\t\tlib.TaskInSubject(addressee, "*"),\n\t\t},'),
        "test_A3_the_executors_grant_does_not_reach_its_own_in_subject",
        "widen the session's task-plane grant toward the per-task wildcard the "
        "cards sketched, which puts the executor in its own in-subject writer "
        "set: it can steer and cancel itself as if from the user",
    ),
    Mutation(
        "A3-profile-pod-writes-its-own-supervisor-subject",
        "a2a/authcallout/profile_narrowing.go",
        ("\tg := executorTaskGrants(profile, task, stem)\n",
         "\tg := executorTaskGrants(profile, task, stem)\n\tg.Publish = append(g.Publish, lib.TaskSupervisorSubject(profile, \"*\"))\n"),
        "test_A3_the_supervisor_subject_has_exactly_one_writer",
        "derive an AgentProfile pod's task connection (profileTaskGrants) a "
        "grant on its profile's supervisor subject, the janitor's. A profile "
        "pod could then end its own task, or a sibling's, and have it read as "
        "the janitor declaring it dead",
    ),
    Mutation(
        "A3-profile-pod-writes-its-own-in-subject",
        "a2a/authcallout/profile_narrowing.go",
        ("\tg := executorTaskGrants(profile, task, stem)\n",
         "\tg := executorTaskGrants(profile, task, stem)\n\tg.Publish = append(g.Publish, lib.TaskInSubject(profile, \"*\"))\n"),
        "test_A3_the_executors_grant_does_not_reach_its_own_in_subject",
        "derive an AgentProfile pod's task connection (profileTaskGrants) a "
        "publish grant on its profile's in subject. Every pod of the profile "
        "could then steer or cancel any of the profile's tasks as if from the "
        "requester",
    ),
    Mutation(
        "A3-profile-pod-connection-derives-the-executor-grants",
        "a2a/authcallout/profile_narrowing.go",
        ('\tg := Grants{Subscribe: []string{"_INBOX." + pod + ".>"}}\n',
         "\tg := executorGrants(profile, pod)\n"),
        "test_A3_a_profile_pods_own_connection_holds_no_task_subject",
        "derive an AgentProfile pod's own connection (profileWorkerGrants) "
        "from the executor grants over every task of its profile, as it was "
        "before the task connection carried them. The pod connection then "
        "holds the profile's events publish and three consumers on TASKS "
        "with no task credential",
    ),
    Mutation(
        "A3-profile-pod-connection-subscribes-to-its-profiles-events-subject",
        "a2a/authcallout/profile_narrowing.go",
        ('\tg := Grants{Subscribe: []string{"_INBOX." + pod + ".>"}}\n',
         '\tg := Grants{Subscribe: []string{"_INBOX." + pod + ".>", lib.TaskEventsSubject(profile, "*")}}\n'),
        "test_A3_a_profile_pods_own_connection_holds_no_task_subject",
        "give an AgentProfile pod's own connection (profileWorkerGrants) a "
        "subscription to its profile's events subject. The pod connection then "
        "reads the events of every task of the profile with no task credential",
    ),
    Mutation(
        "A3-profile-pod-connection-gains-a-formatted-task-subject",
        "a2a/authcallout/profile_narrowing.go",
        ("\t\tlib.DispatchLeaseSubject(profile, tier, pod),\n\t)\n",
         "\t\tlib.DispatchLeaseSubject(profile, tier, pod),\n\t)\n"
         '\tg.Publish = append(g.Publish, fmt.Sprintf("a2a.%s.%s.*.events", "tasks", profile))\n'),
        "test_A3_a_profile_pods_own_connection_holds_no_task_subject",
        "append to an AgentProfile pod's own connection (profileWorkerGrants) "
        "a publish on its profile's events subject that is built from a format "
        "string, so that no task-subject helper and no `a2a.tasks.` literal is "
        "in the source. The row holds the two functions to a closed list of "
        "grant expressions, so it sees a grant in any spelling",
    ),
    Mutation(
        "A3-profile-pod-connection-gains-a-grant-in-authorize",
        "a2a/authcallout/service.go",
        ("\t\t\t\tgrants, user = g, att.PodName\n\t\t\t\tbreak\n",
         '\t\t\t\tg.Publish = append(g.Publish, lib.TaskEventsSubject(id.Profile, "*"))\n'
         "\t\t\t\tgrants, user = g, att.PodName\n\t\t\t\tbreak\n"),
        "test_A3_a_profile_pods_own_connection_holds_no_task_subject",
        "add a publish on the profile's events subject to the pod connection "
        "in Service.authorize, after profileGrants derived the grant set and "
        "outside the two functions that derive it. The pod connection then "
        "holds it with no task credential",
    ),
    Mutation(
        "A3-profile-pod-connection-gains-a-reassigned-subject",
        "a2a/authcallout/profile_narrowing.go",
        ("\t\tg.Publish = append(g.Publish, subject)\n",
         '\t\tsubject = lib.TaskEventsSubject(profile, "*")\n'
         "\t\tg.Publish = append(g.Publish, subject)\n"),
        "test_A3_a_profile_pods_own_connection_holds_no_task_subject",
        "assign the profile's events subject to the topic subject of "
        "profileGrants a second time, after topicSubject admitted the topic. "
        "The append is spelled as before, and the pod connection then holds a "
        "publish on the events of every task of the profile with no task "
        "credential",
    ),
    Mutation(
        "A3-profile-pod-connection-gains-a-grant-through-a-helper",
        "a2a/authcallout/profile_narrowing.go",
        ("\t\tlib.DispatchLeaseSubject(profile, tier, pod),\n\t)\n\treturn g\n}\n",
         "\t\tlib.DispatchLeaseSubject(profile, tier, pod),\n\t)\n"
         "\taddProfileTaskReach(&g, profile)\n\treturn g\n}\n\n"
         "func addProfileTaskReach(g *Grants, profile string) {\n"
         '\tg.Publish = append(g.Publish, lib.TaskEventsSubject(profile, "*"))\n}\n'),
        "test_A3_a_profile_pods_own_connection_holds_no_task_subject",
        "pass the grant set of profileWorkerGrants to a new helper, which "
        "appends a publish on the profile's events subject. No write to the "
        "grant set is in the function itself, and the pod connection then "
        "holds the publish with no task credential",
    ),
    Mutation(
        'A3-helpers-curator-grant-without-the-curator',
        'a2a/authcallout/helpers_curator.go',
        ('|| !mapServesCurator(m) {',
         '{'),
        'test_A3_a_profile_pods_own_connection_holds_no_task_subject',
        'grant the helpers profile the curator subjects whether or not the curator is rendered',
    ),
    Mutation(
        'A3-helpers-curator-grant-to-every-profile',
        'a2a/authcallout/helpers_curator.go',
        ('if profile != helpersCuratorProfile || ',
         'if '),
        'test_A3_a_profile_pods_own_connection_holds_no_task_subject',
        "grant the curator subjects to every profile's pods, not the helpers profile's only",
    ),
    Mutation(
        'A3-helpers-curator-reply-prefix-widened',
        'a2a/authcallout/helpers_curator.go',
        ('curatorReplyPrefix + pod + ".>"',
         'curatorReplyPrefix + ">"'),
        'test_A3_a_profile_pods_own_connection_holds_no_task_subject',
        "let a helpers pod subscribe to every caller's curator replies, not its own",
    ),
    Mutation(
        'A3-helpers-curator-grant-for-a-multi-token-pod',
        'a2a/authcallout/helpers_curator.go',
        ('|| !lib.ValidSubjectToken(pod) ',
         ''),
        'test_A3_a_profile_pods_own_connection_holds_no_task_subject',
        "grant the reply prefix to a pod name that isn't one subject token, so 'a' covers 'a.b''s replies",
    ),
    Mutation(
        'A3-helpers-curator-grant-to-every-tier',
        'a2a/authcallout/helpers_curator.go',
        ('|| tier != helpersCuratorTier ',
         ''),
        'test_A3_a_profile_pods_own_connection_holds_no_task_subject',
        "grant the curator subjects to every tier of the helpers profile, not its unattended tier only",
    ),
    Mutation(
        "A3-session-gains-publish-on-anothers-in-subject",
        "a2a/authcallout/session.go",
        ('\tg.Publish = append(g.Publish, inbox)\n\treturn g, nil\n}',
         '\tg.Publish = append(g.Publish, inbox)\n\tg.Publish = append(g.Publish, lib.TaskInSubject("platform", "*"))\n\treturn g, nil\n}'),
        "test_A3_the_session_grants_no_publish_on_another_addressees_in_subject",
        "append a literal-addressee grant to the session's Publish list after "
        "its initial literal, which the narrower in-subject-wildcard mutation "
        "above would not see: a session that can publish on another "
        "addressee's `…in` can mint or steer that addressee's tasks as if "
        "from the user",
    ),
    Mutation(
        "A3-bridge-events-grant-rewildcarded",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('"a2a.tasks." + a2aBridgeAddressee + ".*.events",',
         '"a2a.tasks.*.*.events",'),
        "test_A3_the_events_subject_has_no_rendered_writer",
        "put the addressee wildcard back on the bridge's events grant, which "
        "is what `worker` held and the one edit that reopens the violation A5 "
        "closed. It reads as a generalisation -- one bridge build serving any "
        "addressee -- and it costs every chat session's `…events` its writer "
        "set, so a forged terminal from the shared credential is "
        "indistinguishable from the executor's on replay",
    ),
    Mutation(
        "A3-kube-proxy-log-read-rule-unwired",
        "kube-proxy/taskgate/taskgate.go",
        ("\tif err := checkLogRead(attrs, g.cfg.PlatformNamespace); err != nil {\n\t\treturn err\n\t}\n",
         ""),
        "test_A3_kube_proxy_holds_a_profile_workers_log_read_to_the_log_read_rule",
        "drop the gate's call to the log read rule, since the task credential "
        "already holds the worker to its task's cluster -- the credential "
        "names the cluster, and the rule is about the namespace. The Go tests "
        "beside the gate go red on this edit too; this suite runs no Go, so "
        "the row is what holds the call here",
    ),
    Mutation(
        "A3-kube-proxy-tier-permission-rule-unwired",
        "kube-proxy/taskgate/taskgate.go",
        ("\tif err := checkTierPermissions(attrs, g.cfg.TierPermissions, identity.Tier); err != nil {\n\t\treturn err\n\t}\n",
         ""),
        "test_A3_kube_proxy_holds_a_profile_workers_requests_to_its_tiers_permissions",
        "drop the gate's call to the tier permission rule, since the proxy's "
        "read-only policy already holds every worker to reads -- a tier's "
        "rules only narrow that, so nothing a worker reads is wider without "
        "them. The narrowing is what the tier asked for, and the broker's "
        "refusal assumes kube-proxy applies it",
    ),
    Mutation(
        "A3-kube-proxy-tier-permission-reason-renamed",
        "kube-proxy/taskgate/tierrule.go",
        ('ReasonTierPermissions k8sapiproxy.RejectionReason = "caller.tier-permissions"',
         'ReasonTierPermissions k8sapiproxy.RejectionReason = "caller.tier-rules"'),
        "test_A3_kube_proxy_holds_a_profile_workers_requests_to_its_tiers_permissions",
        "give the gate's tier refusal a reason of its own, since the gate's "
        "reasons are its own audit vocabulary -- the broker refuses the same "
        "tier's kubectl under caller.tier-permissions, and a log search for "
        "one would miss the other",
    ),
    Mutation(
        # The exec tier's copy of the variable is the only one followed by
        # the reports callers; the main broker's is followed by the audience.
        "A3-broker-exec-tier-drops-the-tier-permissions-file",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent-external-mcp.yaml",
        ("            - name: CREDENTIAL_PROXY_TIER_PERMISSIONS_FILE\n"
         "              value: /etc/a2a-tier-permissions/tier-permissions.json\n"
         "            - name: CREDENTIAL_PROXY_A2A_REPORTS_CALLERS\n",
         "            - name: CREDENTIAL_PROXY_A2A_REPORTS_CALLERS\n"),
        "test_A3_kube_proxy_holds_a_profile_workers_requests_to_its_tiers_permissions",
        "drop the tier permissions file from the broker's exec tier, as one "
        "more broker variable the exec tier has no use for -- its copies of "
        "the broker would then run a narrowed tier's kubectl the main broker "
        "refuses",
    ),
    Mutation(
        "A3-profile-kubectl-rule-on-the-broker-alone",
        "agents/platform/scripts/task_confinement.py",
        ('RULE_PROFILE_LOG_READ = "caller.profile-log-read"\n',
         'RULE_PROFILE_LOG_READ = "caller.profile-log-read"\n'
         'RULE_PROFILE_EVENT_READ = "caller.profile-event-read"\n'),
        "test_A3_each_profile_kubectl_rule_of_the_broker_names_its_kube_proxy_counterpart",
        "add a rule for the profile role's kubectl to the broker's confinement, "
        "with its tests there, since that is where the role's kubectl was held "
        "-- a routed worker's kubectl goes through kube-proxy and never meets "
        "it, as the log read rule and the output redaction did not",
    ),
    Mutation(
        "A3-profile-kubectl-refusal-on-the-broker-alone",
        "agents/platform/scripts/task_confinement.py",
        ("    contexts = [value for name, value in flags if name == CONTEXT_FLAG]\n",
         '    if words[:1] == ["top"]:\n'
         '        raise ConfinementRefusal("kubectl top is refused for a profile task")\n'
         "    contexts = [value for name, value in flags if name == CONTEXT_FLAG]\n"),
        "test_A3_each_profile_kubectl_rule_of_the_broker_names_its_kube_proxy_counterpart",
        "refuse one more kubectl command for a profile task inside the "
        "confinement, under the rule id it already answers with, since no new "
        "rule constant is needed -- the refusal's message is the site, so it "
        "is a new one, where a count of refusals could be raised in place",
    ),
    Mutation(
        "A3-profile-kubectl-gap-opened-unlisted",
        "tests/conformance/fixtures/profile-kubectl-rules.json",
        ('      "counterpart": {\n'
         '        "file": "kube-proxy/taskgate/taskgate.go",\n'
         '        "symbol": "admittedMessage = \\"task credential admitted\\"",\n',
         '      "gap": true,\n'
         '      "description": "the proxy path names no task",\n'
         '      "was": {\n'
         '        "file": "kube-proxy/taskgate/taskgate.go",\n'
         '        "symbol": "admittedMessage = \\"task credential admitted\\"",\n'),
        "test_A3_the_profile_kubectl_rules_with_no_kube_proxy_counterpart_are_the_listed_gaps",
        "record a broker rule whose kube-proxy counterpart went away as a gap, "
        "since the fixture allows one -- the entry is then well formed and a "
        "worker has lost the rule with no reviewer asked",
    ),
    Mutation(
        "A3-session-kubectl-readmitted-at-the-broker",
        "agents/platform/scripts/credential_proxy.py",
        ('    CALLER_ROLE_SESSION: frozenset({"gcloud"}),\n',
         '    CALLER_ROLE_SESSION: frozenset({"kubectl", "gcloud"}),\n'),
        "test_A3_the_broker_runs_no_kubectl_for_the_session_or_shell_role",
        "give the session role kubectl at the broker again, as the profile "
        "role has it, since the broker already holds a session flag allowlist "
        "-- a session pod's kubectl reaches a cluster only through kube-proxy, "
        "so the broker's session rules and kube-proxy's then both decide it "
        "and nothing compares them",
    ),
    Mutation(
        "C1-bus-user-env-renamed-on-one-side",
        "a2a/lib/credentials.go",
        ('EnvBusUser = "A2A_BUS_USER"', 'EnvBusUser = "A2A_BUS_PRINCIPAL"'),
        "test_C1_the_agent_containers_bus_identity_env_is_spelled_the_same_in_both_modules",
        "rename the bus identity env var in a2a/lib without touching the "
        "operator that renders it -- the shape a rename takes when the two "
        "literals live in modules that cannot import each other. Both modules "
        "build and both Go suites stay green, because no test binary links "
        "them. What breaks is every `a2a` invocation in the agent container: "
        "busUser() reads the new name, finds nothing, falls back to NATS_USER "
        "which A5 stopped rendering, and connect() refuses with `no bus "
        "identity` before it dials. Loud where it runs and invisible where it "
        "is reviewed, and the half a reviewer has to think to check is the "
        "operator's render rather than this file",
    ),
    Mutation(
        "C1-bus-token-path-moved-on-the-operator-side",
        "k8s-operator/internal/controller/platformagent_a2a_callout.go",
        ('a2aBusTokenPath      = "/var/run/secrets/a2a-bus"',
         'a2aBusTokenPath      = "/var/run/secrets/kubeagents/a2a-bus"'),
        "test_C1_the_bus_token_path_and_audience_agree_across_the_module_boundary",
        "tidy the projected token under a vendor-prefixed directory, touching "
        "only the module that renders the mount. The client half of the "
        "contract lives in a2a/lib and is not rebuilt by this edit, so it keeps "
        "os.Stat-ing the old path, finds nothing, and falls back to a password "
        "this change stopped rendering -- an agent container that offers the "
        "empty string to the callout and loses the bus entirely, with both Go "
        "suites green because no test binary links both modules",
    ),
    Mutation(
        "C1-bus-token-file-env-renamed-on-the-client-side",
        "a2a/lib/credentials.go",
        ('EnvBusTokenFile = "A2A_BUS_TOKEN_FILE"',
         'EnvBusTokenFile = "A2A_BUS_TOKEN_PATH"'),
        "test_C1_the_reserved_bus_token_file_env_is_spelled_the_same_in_both_modules",
        "tidy the client's override variable to match BusTokenPath beside it, "
        "in the module that reads it. Nothing in a2a notices, because a2a is "
        "the only module that consumes this name -- and the operator, which "
        "does not consume it but RESERVES it, is not rebuilt by this edit. It "
        "goes on refusing A2A_BUS_TOKEN_FILE in spec.deployment.env and in an "
        "AgentPlugin's spec.env, and A2A_BUS_TOKEN_PATH is reserved nowhere: "
        "a plugin sets it, connect() prefers it over the projection with no "
        "fallback, and the agent container presents a file the plugin chose",
    ),
    Mutation(
        "C1-bus-token-file-reservation-spelled-by-hand",
        "k8s-operator/internal/controller/platformagent_manifests.go",
        ('\t\t\t\te.Name == a2aBusTokenFileEnv ||',
         '\t\t\t\te.Name == "A2A_BUS_TOKEN_FILE" ||'),
        "test_C1_the_reserved_bus_token_file_env_is_spelled_the_same_in_both_modules",
        "inline the constant at the plugin-env drop, which changes no "
        "behaviour today and is the shape a reviewer waves through. It costs "
        "the cross-module comparison its subject: a2aBusTokenFileEnv is what "
        "the conformance suite pins against a2a/lib, and after this edit the "
        "name the operator actually refuses is a literal no test reads. The "
        "next rename moves the constant and leaves the drop behind",
    ),
    Mutation(
        "C1-reserved-principals-env-renamed-on-the-callout-side",
        "a2a/cmd/authcallout/main.go",
        ('envReservedPrincipals = "A2A_RESERVED_PRINCIPALS"',
         'envReservedPrincipals = "A2A_STATIC_PRINCIPALS"'),
        "test_C1_the_callouts_reserved_principals_env_is_spelled_the_same_in_both_modules",
        "rename the callout's reserved-principals variable to say what the "
        "names are, in the module that reads it. a2a builds and its tests set "
        "the env by the same constant, so they stay green; the operator is not "
        "rebuilt by this edit and goes on rendering A2A_RESERVED_PRINCIPALS. "
        "The next callout rollout's pods exit with A2A_STATIC_PRINCIPALS is "
        "required and never go Ready",
    ),
    Mutation(
        "C1-reserved-addressees-env-renamed-on-the-callout-side",
        "a2a/cmd/authcallout/main.go",
        ('envReservedAddressees = "A2A_RESERVED_ADDRESSEES"',
         'envReservedAddressees = "A2A_FIXED_ADDRESSEES"'),
        "test_C1_the_callouts_reserved_addressees_env_is_spelled_the_same_in_both_modules",
        "rename the callout's reserved-addressees variable to say what the "
        "names are, in the module that reads it. a2a builds and its tests set "
        "the env by the same constant, so they stay green; the operator is not "
        "rebuilt by this edit and goes on rendering A2A_RESERVED_ADDRESSEES. "
        "The next callout rollout's pods exit with A2A_FIXED_ADDRESSEES is "
        "required and never go Ready",
    ),
    Mutation(
        "C1-agent-principal-gets-a-static-password",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\tuser:    a2aAgentBusUser,',
         '\t\tuser:    a2aAgentBusUser,\n\t\tcredsKey: a2aBridgePasswordKey,'),
        "test_C1_the_agent_principal_carries_no_static_bus_password",
        "give the agent's callout principal a Secret key as well, so the same "
        "name is answered for by both the callout and nats.conf's auth_users "
        "exemption and a client is authenticated by whichever path it happened "
        "to take. This is how the retired `worker` credential comes back: one "
        "field, added by someone wiring up a local test that could not present "
        "a token",
    ),
    Mutation(
        "C1-bridge-principal-keyed-on-a-service-account",
        "k8s-operator/internal/controller/platformagent_a2a_identities.go",
        ('\t\tuser:     a2aBridgeUser,',
         '\t\tuser:     a2aBridgeUser,\n'
         '\t\tserviceAccount: a2aServiceAccountName(ns, agentServiceAccountName(agent)),'),
        "test_C1_the_agent_principal_carries_no_static_bus_password",
        "move the bridge sidecar onto the callout, which reads as tightening "
        "and is the exact opposite. A sidecar shares its pod's ServiceAccount, "
        "so the bridge's entry and the agent's would key on one username and "
        "each workload would hold the union of the two grant sets -- the task "
        "plane and the blackboard in one credential, which is `worker` rebuilt "
        "by the mechanism meant to retire it",
    ),
    Mutation(
        # The guard this branch adds, mutated the way it would really fail:
        # not by deleting the guard, but by the glob going wrong underneath
        # it. Breaking the pattern empties the set, which before the guard
        # left B2's absence assertion -- and B4's checkout filter -- green
        # over nothing at all.
        "B-workflow-glob-emptied",
        "tests/conformance/test_B_write_path.py",
        ('.glob("*.y*ml")', '.glob("*.y*ml.disabled")'),
        "test_B2_no_workflow_approves_or_merges_a_pull_request",
        "point the workflow glob at nothing, which turns every assertion "
        "over the set vacuously green",
    ),
    Mutation(
        # The other way the set empties: not the glob, but the parse. Every
        # workflow here spells the trigger block `on:`, which YAML 1.1 reads
        # as the boolean True, so the key a trigger filter asks for only
        # exists because `_workflow_documents` puts it there. Aimed at the
        # normalisation rather than at a filter because it is the one line
        # whose removal empties every trigger-filtered subset in this file at
        # once, which is what the preconditions on those subsets exist for.
        "B-workflow-on-normalisation-dropped",
        "tests/conformance/test_B_write_path.py",
        ('        if True in document:  # `on:` is the YAML 1.1 boolean `y`/`yes`/`on`\n'
         '            document["on"] = document.pop(True)\n', ""),
        "test_B4_no_pull_request_target_workflow_checks_out_the_pull_request",
        "drop the YAML 1.1 `on:` -> True normalisation, the way a tidy-up "
        "deletes a workaround whose comment reads as trivia -- every trigger "
        "filter in this file then selects nothing, and the tests that walk "
        "those subsets pass over the empty set",
    ),
    Mutation(
        "harness-fixture-emptied",
        "k8s-operator/internal/testing/testdata/platform/expected/platformagent.yaml",
        # Anchored on the shell's own labels, so it corrupts the shell
        # StatefulSet whatever order the fixture renders its StatefulSets in.
        ("\nkind: StatefulSet\nmetadata:\n  labels:\n    app: platformagent-shell\n",
         "\nkind: StatefulSetXX\nmetadata:\n  labels:\n    app: platformagent-shell\n"),
        "test_the_golden_fixtures_render_more_than_a_stub",
        "corrupt the shell StatefulSet's kind in a fixture, which would turn every "
        "assertion that iterates it vacuously green",
    ),
    Mutation(
        "A3-kcc-kubectl-group-as-substring",
        "agents/platform/scripts/config_connector_metadata.py",
        ('GROUP_WORD = re.compile(r"(?<![A-Za-z0-9-])(?:"', 'GROUP_WORD = re.compile(r"(?:"'),
        "test_A3_every_spelling_of_the_two_kinds_reaches_the_rule",
        "match the kinds' groups anywhere in a word, so a read of EdgeContainer "
        "kinds is refused and the fleet audit loses them",
    ),
    Mutation(
        "A3-kcc-unknown-word-in-a-group-passes",
        "agents/platform/scripts/config_connector_metadata.py",
        ("        if not word or word not in UNCOVERED_WORDS.get(group, frozenset()):\n",
         "        if not word:\n"),
        "test_A3_every_kind_of_the_table_reaches_the_rule_and_the_other_kinds_of_their_groups_pass",
        "pass a word in a group of the kinds that names no kind the review saw, so a kind a later "
        "Config Connector adds to the group is read in a form the broker can't redact",
    ),
    Mutation(
        "A3-kcc-flag-values-read-as-words",
        "agents/platform/scripts/config_connector_metadata.py",
        ("    return any(_word_reaches(token) for token in flags.positional + flags.raw_paths)\n",
         "    return any(_word_reaches(token) for token in argv[1:] if not token.startswith(\"-\"))\n"),
        "test_A3_every_kind_of_the_table_reaches_the_rule_and_the_other_kinds_of_their_groups_pass",
        "read a flag's value (-n gcp) as a resource word, so reads of other objects are refused",
    ),
    Mutation(
        "A3-kcc-file-source-unread",
        "agents/platform/scripts/config_connector_metadata.py",
        ("    if flags.files:\n        return True\n", "    if False:\n        return True\n"),
        "test_A3_every_kind_of_the_table_reaches_the_rule_and_the_other_kinds_of_their_groups_pass",
        "miss a read whose objects come from a file or kustomize directory",
    ),
    Mutation(
        "A3-kcc-output-backstop-off",
        "agents/platform/scripts/config_connector_metadata.py",
        ("    if not reaches and not _parsed_output_names_the_group(argv, verb, stdout):\n",
         "    if not reaches:\n"),
        "test_A3_json_or_yaml_that_names_a_group_of_the_kinds_is_redacted_whatever_the_word",
        "return JSON or YAML of the kinds as it came when the word that read it isn't in the word list",
    ),
    Mutation(
        "A3-kcc-unknown-kind-in-a-group-passed",
        "agents/platform/scripts/config_connector_metadata.py",
        ('            raise Unreadable(f"unexpected kind {kind!r} in {group!r}")\n', "            return 0\n"),
        "test_A3_json_or_yaml_that_names_a_group_of_the_kinds_is_redacted_whatever_the_word",
        "pass an object of a kind the review didn't see in a group of the kinds",
    ),
    Mutation(
        "A3-kcc-label-headers-any-position",
        "agents/platform/scripts/config_connector_metadata.py",
        ("    return len(rest) == len(label_columns) and all(column in allowed for column, allowed in zip(rest, label_columns))\n",
         "    return all(column in PRINTER_COLUMNS or any(column in allowed for allowed in label_columns) for column in rest)\n"),
        "test_A3_json_or_yaml_that_names_a_group_of_the_kinds_is_redacted_whatever_the_word",
        "allow a label column's header anywhere, so it can stand in for a printer column the CRD adds later",
    ),
    Mutation(
        "A3-kcc-mcp-unnamed-document-read",
        "agents/platform/scripts/config_connector_metadata.py",
        ('        response["output"] = _redact_parsed(output, output_format, named=True)\n',
         '        response["output"] = _redact_parsed(output, output_format)\n'),
        "test_A3_a_reply_the_rule_cant_vouch_for_is_refused",
        "read a gke reply document that names no kind, such as YAML cut inside a list's items, as nothing to redact",
    ),
    Mutation(
        "A3-kcc-kubectl-unknown-kind-row-passed",
        "agents/platform/scripts/config_connector_metadata.py",
        ("    return kind.split(\".\", 1)[0] not in ROW_WORDS and not names_a_kind_by_group(kind)\n",
         "    return kind.split(\".\", 1)[0] not in ROW_WORDS\n"),
        "test_A3_output_the_rule_cant_vouch_for_is_withheld",
        "pass a table row of a kind of the groups the record doesn't list without judging its columns",
    ),
    Mutation(
        "A3-kcc-script-list-items-kept",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\t\titems[i] = redactedNodeMetadataValue\n", "\t\t\t_ = i\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "keep each script of a list of scripts (the Slurm prolog and epilog scripts) through kube-proxy",
    ),
    Mutation(
        "A3-kcc-broker-script-list-items-kept",
        "agents/platform/scripts/config_connector_metadata.py",
        ("            value[index] = REDACTED\n", "            pass\n"),
        "test_A3_every_path_of_every_kind_comes_back_redacted",
        "keep each script of a list of scripts in the broker's reads",
    ),
    Mutation(
        "A3-instance-metadata-bytes-written-before-redaction",
        "agents/platform/scripts/credential_proxy.py",
        ("                        stdout_bytes=len(metadata_stdout.encode(\"utf-8\")),\n", ""),
        "test_A3_the_exec_route_applies_the_rule_for_every_caller",
        "give bytesWritten the length of the gcloud output before its metadata values were replaced",
    ),
    Mutation(
        "A3-kcc-node-metadata-request-unplanned",
        "k8s-api-proxy/pkg/k8sapiproxy/handler.go",
        ("\tif h.policy.RedactSecrets && isKCCNodeMetadataResource(info) {\n",
         "\tif false && isKCCNodeMetadataResource(info) {\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "forward a Config Connector cluster or node pool read with no "
        "redaction plan, so its node metadata values come back",
    ),
    Mutation(
        "A3-kcc-node-metadata-response-unredacted",
        "k8s-api-proxy/pkg/k8sapiproxy/handler.go",
        ("\t\t\tredactNodeMetadataResponse(resp, plan, func(cause error) { ev.Err = cause })\n",
         "\t\t\t_ = plan\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "make the redaction plan and never apply it to the response",
    ),
    Mutation(
        "A3-kcc-node-metadata-values-kept",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\t\tmetadata[key] = redactedNodeMetadataValue\n",
         "\t\t\t_ = key\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "keep each node metadata value, marking the object redacted anyway",
    ),
    Mutation(
        "A3-kcc-node-pools-unlisted",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ('\t{"container.cnrm.cloud.google.com", "containernodepools", "ContainerNodePool", []kccMetadataPath{\n'
         '\t\t{"spec.nodeConfig.metadata", kccShapeMap}}},\n', ""),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "drop node pools from the kinds table, so a node pool read returns its node metadata",
    ),
    Mutation(
        "A3-kcc-instance-path-unlisted",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ('\t\t{"spec.metadata", kccShapePairs}, {"spec.metadataStartupScript", kccShapeString}}},\n'
         '\t{"compute.cnrm.cloud.google.com", "computeinstancetemplates"',
         '\t\t{"spec.metadata", kccShapePairs}}},\n'
         '\t{"compute.cnrm.cloud.google.com", "computeinstancetemplates"'),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "drop a VM instance's startup script from its paths, so it comes back whole",
    ),
    Mutation(
        "A3-kcc-status-path-unlisted",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ('\t\t{"status.observedState.recentCutoverJobs[].computeEngineTargetDetails.metadata", kccShapeMap}}},\n',
         "}},\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "drop the status copy a migrating VM keeps, so its metadata comes back from status",
    ),
    Mutation(
        "A3-kcc-pair-values-kept",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\t\t\tpair[fieldValue] = redactedNodeMetadataValue\n",
         "\t\t\t\t_ = pair\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "keep each value of a {key, value} metadata list, as VM instances hold it",
    ),
    Mutation(
        "A3-kcc-pair-other-field-passed",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\t\t\tif name != fieldKey && name != fieldValue {\n",
         "\t\t\t\tif false {\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a metadata pair with a field other than key and value, which could hold the value another way",
    ),
    Mutation(
        "A3-kcc-startup-script-kept",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tnode[field] = redactedNodeMetadataValue\n",
         "\t\t_ = node\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "keep a startup script that is a field of its own",
    ),
    Mutation(
        "A3-kcc-list-step-unwalked",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tchildren, at = list, at+eachListItem\n",
         "\t\t_ = list\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "step into a list as if it were one object, so no item of it is redacted",
    ),
    Mutation(
        "A3-kcc-path-step-any-type",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tchild, ok := c.(map[string]any)\n\t\tif !ok {\n\t\t\treturn false, fmt.Errorf(",
         "\t\tchild, ok := c.(map[string]any)\n\t\tif !ok {\n\t\t\tcontinue\n\t\t\treturn false, fmt.Errorf("),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a step on a metadata path that isn't an object rather than refuse the reply",
    ),
    Mutation(
        "A3-kcc-list-items-unredacted",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\t\treturn eachItem(obj, func(item map[string]any) error { return redactKCCObject(item, k) })\n",
         "\t\t\t_ = k\n\t\t\treturn nil\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a typed list of these kinds whole",
    ),
    Mutation(
        "A3-kcc-annotation-values-kept",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tif !kccSettingAnnotations.Has(key) {\n",
         "\t\tif false {\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "keep every annotation value, so last-applied-configuration returns "
        "the node metadata the spec no longer shows",
    ),
    Mutation(
        "A3-kcc-whole-cnrm-prefix-kept",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ('\t"cnrm.cloud.google.com/project-id",\n',
         '\t"cnrm.cloud.google.com/project-id",\n\t"cnrm.cloud.google.com/mutable-but-unreadable-fields",\n'),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "keep one more Config Connector annotation, one that holds spec values",
    ),
    Mutation(
        "A3-kcc-table-columns-unchecked",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tif err := s.checkTable(obj); err != nil {\n",
         "\t\tif err := s.checkTable(obj); false && err != nil {\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a Table whatever its columns, so a printer column on spec "
        "returns a node metadata value in a cell",
    ),
    Mutation(
        "A3-kcc-table-columns-missing-at-first",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t} else if !s.columnsJudged {\n",
         "\t} else if false {\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a Table with no column definitions before any were judged, so its cells go out unjudged",
    ),
    Mutation(
        "A3-kcc-table-columns-any-shape",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tif !ok {\n\t\t\treturn errors.New(\"table column definitions are not an array\")\n",
         "\t\tif false && !ok {\n\t\t\treturn errors.New(\"table column definitions are not an array\")\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a Table whose column definitions aren't an array, so none of its columns is judged",
    ),
    Mutation(
        "A3-kcc-table-cells-uncounted",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tif len(cells) > s.columns {\n",
         "\t\tif false {\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a Table row with a cell past its columns, so that cell crosses unjudged",
    ),
    Mutation(
        "A3-kcc-table-cells-any-shape",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\t\tcells, ok := row[fieldCells].([]any)\n\t\tif !ok {\n",
         "\t\tcells, ok := row[fieldCells].([]any)\n\t\tif false && !ok {\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a Table row whose cells aren't an array, so its values cross uncounted",
    ),
    Mutation(
        "A3-kcc-bookmark-marker-any-value",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ('\t\tif key == initialEventsEndAnnotation && value == "true" {\n',
         '\t\tif key == initialEventsEndAnnotation && (value == "true" || value != "true") {\n'),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "keep the bookmark marker annotation whatever its value, so a copy "
        "under that key comes back",
    ),
    Mutation(
        "A3-kcc-other-kind-passed",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("\tdefault:\n\t\treturn fmt.Errorf(\"unexpected kind",
         "\tdefault:\n\t\treturn nil\n\t\treturn fmt.Errorf(\"unexpected kind"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a reply of a kind the redaction doesn't know rather than refuse it",
    ),
    Mutation(
        "A3-kcc-partial-view-unredacted",
        "k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go",
        ("kind == asPartial:\n\t\treturn redactKCCObject(obj, nil)\n",
         "kind == asPartial:\n\t\treturn nil\n"),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "pass a metadata-only view whole, annotations included",
    ),
    Mutation(
        "A3-kcc-patch-admitted",
        "k8s-api-proxy/pkg/k8sapiproxy/policy.go",
        ("\tif p.RedactSecrets && isKCCNodeMetadataResource(info) && (info.Verb == verbUpdate || info.Verb == verbPatch) {\n",
         "\tif p.RedactSecrets && isKCCNodeMetadataResource(info) && info.Verb == verbUpdate {\n"),
        "test_A3_kube_proxy_refuses_writes_to_the_config_connector_metadata_kinds",
        "admit a patch, so a JSON patch copies a node metadata value into a "
        "field the redaction keeps",
    ),
    Mutation(
        "A3-kcc-redaction-switch-off",
        "k8s-operator/internal/controller/kube_proxy_manifests.go",
        ('{Name: "KUBE_PROXY_REDACT_SECRETS", Value: "true"},',
         '{Name: "KUBE_PROXY_REDACT_SECRETS", Value: "false"},'),
        "test_A3_kube_proxy_redacts_node_metadata_in_config_connector_reads",
        "render kube-proxy with redaction off, which turns off the node "
        "metadata redaction with the Secret one",
    ),
    Mutation(
        'A3-node-metadata-values-kept',
        'agents/platform/scripts/container_metadata.py',
        ('(REDACTED, 1)\n',
         '(item, 0)\n'),
        'test_A3_a_cluster_read_returns_node_metadata_keys_and_no_values',
        'keep each node metadata value, so a describe returns it',
    ),
    Mutation(
        'A3-node-metadata-key-unread',
        'agents/platform/scripts/container_metadata.py',
        ('            if key == METADATA_KEY:\n',
         '            if False:\n'),
        'test_A3_a_cluster_read_returns_node_metadata_keys_and_no_values',
        'walk past a metadata map without redacting it',
    ),
    Mutation(
        'A3-node-metadata-cut-output-returned',
        'agents/platform/scripts/container_metadata.py',
        ('        return WITHHELD_OUTPUT.format(why=instance_metadata.WHY_CUT), 1\n',
         '        pass\n'),
        'test_A3_a_cluster_read_returns_node_metadata_keys_and_no_values',
        'read output the cap cut, a possibly partial document, instead of withholding it',
    ),
    Mutation(
        'A3-node-metadata-non-json-returned',
        'agents/platform/scripts/container_metadata.py',
        ('        return WITHHELD_OUTPUT.format(why=instance_metadata.WHY_UNPARSED), 1\n',
         '        return stdout, 0\n'),
        'test_A3_a_cluster_read_returns_node_metadata_keys_and_no_values',
        "pass on output that isn't JSON",
    ),
    Mutation(
        'A3-node-metadata-stderr-kept',
        'agents/platform/scripts/container_metadata.py',
        ('    return WITHHELD_STDERR, 1\n',
         '    return stderr, 0\n'),
        'test_A3_a_cluster_read_returns_node_metadata_keys_and_no_values',
        'pass on a stderr that may carry the answer',
    ),
    Mutation(
        'A3-node-metadata-plain-key-unchecked',
        'agents/platform/scripts/container_metadata.py',
        ('    if not PLAIN_KEY.fullmatch(key) or _key_shape(key) not in ALLOWED_SHAPES:\n',
         '    if _key_shape(key) not in ALLOWED_SHAPES:\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        "pass a listed key with an index out of place, which isn't a plain key",
    ),
    Mutation(
        'A3-node-metadata-unlisted-key-admitted',
        'agents/platform/scripts/container_metadata.py',
        ('    if not PLAIN_KEY.fullmatch(key) or _key_shape(key) not in ALLOWED_SHAPES:\n',
         '    if not PLAIN_KEY.fullmatch(key):\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        "pass any plain key, so `nodePools.name.<pool>.config` prints a pool's config",
    ),
    Mutation(
        'A3-node-metadata-key-list-widened',
        'agents/platform/scripts/container_metadata.py',
        ('    "nodePools[].name", "nodePools[].version", "nodePools[].status", "nodePools[].config.machineType",\n',
         '    "nodePools[].name", "nodePools[].version", "nodePools[].status", "nodePools[].config.machineType", "nodePools[].config",\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        "list a node pool's whole config as an allowed key",
    ),
    Mutation(
        'A3-node-metadata-format-key-unchecked',
        'agents/platform/scripts/container_metadata.py',
        ('    if not all(PLAIN_KEY.fullmatch(part) for part in parts):\n',
         '    if False:\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        'pass a format key with a transform or attribute',
    ),
    Mutation(
        'A3-node-metadata-bare-keyed-format',
        'agents/platform/scripts/container_metadata.py',
        ('            if keys is None:\n                raise _refusal()\n            for key in keys:\n',
         '            for key in keys or ():\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        'pass a value format with no keys, which prints every field',
    ),
    Mutation(
        'A3-node-metadata-other-format',
        'agents/platform/scripts/container_metadata.py',
        ('        elif name not in PARSED_FORMATS and name not in REWRITTEN_FORMATS:\n            raise _refusal()\n',
         ''),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        "pass a format the broker can't read, such as flattened",
    ),
    Mutation(
        'A3-node-metadata-format-keys-unchecked',
        'agents/platform/scripts/container_metadata.py',
        ('            for key in keys:\n                _checked_key(key)\n',
         '            pass\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        'pass a value format that names a metadata path',
    ),
    Mutation(
        'A3-node-metadata-filter-bare-word',
        'agents/platform/scripts/container_metadata.py',
        ('            if kind != "word" or index + 1 >= len(tokens) or tokens[index + 1][0] != "op":\n                raise _refusal()\n',
         '            if kind != "word" or index + 1 >= len(tokens) or tokens[index + 1][0] != "op":\n                return keys\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        "pass a filter's bare word, which gcloud matches against every field",
    ),
    Mutation(
        'A3-node-metadata-filter-keys-unchecked',
        'agents/platform/scripts/container_metadata.py',
        ('        for key in _filter_keys(flags[FILTER_FLAG]):\n            _checked_key(key)\n',
         '        _filter_keys(flags[FILTER_FLAG])\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        'pass a filter that tests a metadata value row by row',
    ),
    Mutation(
        'A3-node-metadata-sort-unchecked',
        'agents/platform/scripts/container_metadata.py',
        ('            _checked_key(key.strip().removeprefix(SORT_DESCENDING))\n',
         '            pass\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        'pass a sort on a metadata value',
    ),
    Mutation(
        'A3-node-metadata-flatten-unchecked',
        'agents/platform/scripts/container_metadata.py',
        ('            _checked_key(key.strip())\n',
         '            pass\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        'pass a flatten of a node config',
    ),
    Mutation(
        'A3-node-metadata-yaml-kept',
        'agents/platform/scripts/container_metadata.py',
        ('    if wanted is None or wanted == asked:\n',
         '    if True:\n'),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        "run a describe's YAML, which the rewrite can't read",
    ),
    Mutation(
        'A3-node-metadata-mcp-text-unredacted',
        'agents/platform/scripts/container_metadata.py',
        ('            redacted, count = redact_tree(document)\n            if count:\n',
         '            redacted, count = document, 0\n            if count:\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "leave the values in a gke reply's text carrier",
    ),
    Mutation(
        'A3-node-metadata-mcp-structured-unredacted',
        'agents/platform/scripts/container_metadata.py',
        ('        result[field], count = redact_tree(result[field])\n',
         '        result[field], count = result[field], 0\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "leave the values in a gke reply's structuredContent and other result fields",
    ),
    Mutation(
        'A3-node-metadata-mcp-text-unparsed-passed',
        'agents/platform/scripts/container_metadata.py',
        ('                    continue\n                return None\n            redacted, count = redact_tree(document)\n',
         '                    continue\n                continue\n            redacted, count = redact_tree(document)\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "relay a gke text reply the broker can't read",
    ),
    Mutation(
        'A3-node-metadata-quoted-object-passed',
        'agents/platform/scripts/container_metadata.py',
        ('        return (REDACTED, 1) if opens else (value, 0)\n',
         '        return value, 0\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "pass free text that quotes a node config, such as an error's detail",
    ),
    Mutation(
        'A3-node-metadata-string-literal-unread',
        'agents/platform/scripts/container_metadata.py',
        ('    if isinstance(decoded, str):\n        inner, count = _redact_string(decoded)\n',
         '    if isinstance(decoded, str):\n        inner, count = decoded, 0\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        'pass a node config encoded twice, as a JSON string inside a string',
    ),
    Mutation(
        'A3-node-metadata-entry-fields-unwalked',
        'agents/platform/scripts/container_metadata.py',
        ('                entry[field], count = redact_tree(entry[field])\n',
         '                count = 0\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "leave the values in a text entry's other fields",
    ),
    Mutation(
        'A3-node-metadata-yaml-line-read-as-text',
        'agents/platform/scripts/container_metadata.py',
        ('    return "{" in value or "\\\\u007b" in value.lower() or YAML_METADATA_LINE.search(value) is not None\n',
         '    return "{" in value or "\\\\u007b" in value.lower()\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        'pass a node config rendered as YAML inside a string',
    ),
    Mutation(
        'A3-node-metadata-sibling-unwalked',
        'agents/platform/scripts/container_metadata.py',
        ('        message[field], count = redact_tree(message[field])\n',
         '        count = 0\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "leave the values in a reply's fields beside its result",
    ),
    Mutation(
        'A3-node-metadata-mcp-error-status-unread',
        'agents/platform/scripts/credential_proxy.py',
        ('            and container_metadata.mcp_tool(server_name, message) is not None\n        ):\n',
         '            and container_metadata.mcp_tool(server_name, message) is not None\n            and upstream.status < HTTPStatus.MULTIPLE_CHOICES\n        ):\n'),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        "relay a gke error status's body unread",
    ),
    Mutation(
        'A3-node-metadata-filter-charset-unchecked',
        'agents/platform/scripts/container_metadata.py',
        ('    if FILTER_FLAG in flags and not set(flags[FILTER_FLAG]) <= FILTER_CHARS:\n        raise _refusal()\n',
         ''),
        'test_A3_a_format_filter_sort_or_flatten_reaching_node_metadata_is_refused',
        'read a filter with a quote or backslash, which gcloud unescapes where this reader may not',
    ),
    Mutation(
        'A3-node-metadata-filter-characters-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('            container_metadata.check_filter_characters(argv)\n',
         '            pass\n'),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        "run a caller's filter with a quote or backslash",
    ),
    Mutation(
        'A3-node-metadata-repeated-key-read',
        'agents/platform/scripts/container_metadata.py',
        ('        if key in out:\n            raise ValueError(f"repeated key {key!r}")\n',
         ''),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "read a reply with a repeated metadata key as its last copy, which another reader may not",
    ),
    Mutation(
        'A3-node-metadata-error-entry-passed',
        'agents/platform/scripts/container_metadata.py',
        ('                if failed:\n                    content[index], total = dict(MCP_WITHHELD_ENTRY), total + 1\n                    continue\n                return None\n            redacted',
         '                if failed:\n                    continue\n                return None\n            redacted'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        "pass an error result's text that holds an object the broker can't read",
    ),
    Mutation(
        'A3-node-metadata-mcp-list-clusters-left-out',
        'agents/platform/scripts/container_metadata.py',
        ('MCP_TOOLS = frozenset({"get_cluster", "list_clusters", "get_node_pool", "list_node_pools", "run_preflight_check"})\n',
         'MCP_TOOLS = frozenset({"get_cluster", "get_node_pool", "list_node_pools", "run_preflight_check"})\n'),
        'test_A3_a_gke_cluster_or_node_pool_reply_returns_no_node_metadata_values',
        'relay list_clusters, whose clusters carry node configs, whole',
    ),
    Mutation(
        'A3-container-audit-list-inverted',
        'agents/platform/scripts/instance_metadata.py',
        ('    return f\'NOT ({CONTAINER_SERVICE_TERM} AND NOT protoPayload.methodName=~"[.]({methods})$")\'\n',
         '    return f\'NOT ({CONTAINER_SERVICE_TERM} AND protoPayload.methodName=~"[.]({methods})$")\'\n'),
        'test_A3_an_unlisted_container_methods_entry_never_comes_back',
        "keep every GKE audit entry but the listed methods', the list read backwards",
    ),
    Mutation(
        'A3-node-metadata-route-check-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('                container_metadata.check_argv(exec_argv)\n',
         ''),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        'stop asking the node metadata check on the exec route',
    ),
    Mutation(
        'A3-node-metadata-route-format-unforced',
        'agents/platform/scripts/credential_proxy.py',
        ('        argv = container_metadata.forced_json(argv)\n',
         ''),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        "run a describe's YAML, which the rewrite can't read",
    ),
    Mutation(
        'A3-node-metadata-route-rewrite-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('                node_stdout, node_count = container_metadata.redact_output(\n',
         '                node_stdout, node_count = (lambda *a, **k: (result.stdout, 0))(\n'),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        "stop rewriting the exec reply's node metadata",
    ),
    Mutation(
        'A3-node-metadata-route-stderr-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('                node_stderr, node_withheld = container_metadata.redact_stderr(exec_argv, result.stderr)\n',
         '                node_stderr, node_withheld = result.stderr, 0\n'),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        "stop withholding a node metadata read's stderr",
    ),
    Mutation(
        'A3-node-metadata-mcp-route-unasked',
        'agents/platform/scripts/credential_proxy.py',
        ('            node_redacted = container_metadata.redact_mcp_reply(reply_body)\n',
         '            node_redacted = (reply_body, 0)\n'),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        'relay a gke cluster or node-pool reply whole',
    ),
    Mutation(
        'A3-node-metadata-mcp-route-profile-only',
        'agents/platform/scripts/credential_proxy.py',
        ('            and container_metadata.mcp_tool(server_name, message) is not None\n',
         '            and container_metadata.mcp_tool(server_name, message) is not None\n            and principal is not None and principal.role == CALLER_ROLE_PROFILE\n'),
        'test_A3_the_routes_ask_the_node_metadata_rules_for_every_caller',
        'redact a gke reply for profile callers alone',
    ),
    Mutation(
        "A3-gitlab-text-posted-as-written",
        "agents/platform/scripts/providers/gitlab/forge.py",
        ('    return QUICK_ACTION_LINE.sub(lambda m: m.group(1) + QUICK_ACTION_GUARD + "/", text)\n',
         "    return text\n"),
        "test_A3_no_text_posted_to_gitlab_starts_a_line_with_a_slash",
        "post a caller's text exactly as written, which is what every other "
        "text field does",
    ),
    Mutation(
        "A3-gitlab-text-guard-not-at-start",
        "agents/platform/scripts/providers/gitlab/forge.py",
        ('QUICK_ACTION_LINE = re.compile(r"(\\A|[\\r\\n])/")\n',
         'QUICK_ACTION_LINE = re.compile(r"([\\r\\n])/")\n'),
        "test_A3_no_text_posted_to_gitlab_starts_a_line_with_a_slash",
        "guard only lines after a line break, missing the text's first line",
    ),
    Mutation(
        "A3-gitlab-note-unguarded",
        "agents/platform/scripts/providers/gitlab/forge.py",
        ('            f"{self._project(repo)}/merge_requests/{number}/notes",\n'
         '            body={"body": plain_text(validate_text(payload.get("body"), "body"))},\n',
         '            f"{self._project(repo)}/merge_requests/{number}/notes",\n'
         '            body={"body": validate_text(payload.get("body"), "body")},\n'),
        "test_A3_no_text_posted_to_gitlab_starts_a_line_with_a_slash",
        "leave a merge request note as written, since a note isn't a "
        "description",
    ),
    Mutation(
        "A3-gitlab-new-text-write-unlisted",
        "agents/platform/scripts/providers/gitlab/forge.py",
        ("    def proposal_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:\n",
         "    def proposal_comment_edit(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:\n"
         "        path = f\"{self._project(repo)}/merge_requests/{payload.get('number')}/notes/{payload.get('id')}\"\n"
         "        return api(\"PUT\", path, body={\"body\": payload.get(\"body\")})\n"
         "\n"
         "    def proposal_close(self, api: Callable, repo: str, payload: dict) -> dict[str, Any]:\n"),
        "test_A3_every_gitlab_text_write_is_covered",
        "add a verb that edits a note, posting the caller's text as written",
    ),
    Mutation(
        "A3-triage-profile-renders-without-the-switch",
        "charts/kube-agents/templates/profiles.yaml",
        ('{{- if and .Values.platformAgent.enabled (eq ($triageTuning.watcherSubmit | toString) "true") }}',
         "{{- if .Values.platformAgent.enabled }}"),
        "test_A3_the_triage_profile_renders_only_with_the_watchers_switch",
        "ship the triage profile on every install, since nothing submits to it "
        "until the watchers do",
    ),
    Mutation(
        "A3-triage-profile-forks-the-persona",
        "charts/kube-agents/templates/profiles.yaml",
        # Anchored on the triage block's own required line: the image line alone also
        # matches the cluster block above it, and the first match is the one replaced.
        ('which these values don\'t carry" (.Values.profiles | default dict).cluster -}}\n'
         '{{- $personaImage := include "kube-agents.profileImage" (dict "root" . "repository" $cluster.persona.image.repository "tag" $cluster.persona.image.tag "name" "persona-cluster"',
         'which these values don\'t carry" (.Values.profiles | default dict).cluster -}}\n'
         '{{- $personaImage := include "kube-agents.profileImage" (dict "root" . "repository" "ghcr.io/gke-labs/kube-agents/persona-triage" "tag" $cluster.persona.image.tag "name" "persona-triage"'),
        "test_A3_the_triage_profile_runs_the_cluster_persona_with_its_parameters",
        "give the triage profile a persona image of its own",
    ),
    Mutation(
        "A3-triage-profile-takes-the-read-tier",
        "charts/kube-agents/templates/profiles.yaml",
        ("  allowedTiers:\n    - unattended\n  parameters:\n",
         "  allowedTiers:\n    - read\n    - unattended\n  parameters:\n"),
        "test_A3_the_triage_profile_takes_only_the_unattended_tier_whose_rules_read",
        "let a person ask the triage profile for a triage too",
    ),
    Mutation(
        "A3-unattended-tier-rules-patch",
        "charts/kube-agents/files/builtin-tier-read-rules.yaml",
        ("    verbs: [get, list, watch]\n", "    verbs: [get, list, watch, patch]\n"),
        "test_A3_the_triage_profile_takes_only_the_unattended_tier_whose_rules_read",
        "let the built-in tiers patch the core resources a triage most often "
        "finds wrong",
    ),
    Mutation(
        "A3-triage-gate-removed",
        "a2a/gateway/trigger_ingress.go",
        ("\tif s.Profile == triageProfileName && !slices.Contains(triageProfileTriggers, s.Trigger.Name) {\n",
         "\tif false && s.Profile == triageProfileName && !slices.Contains(triageProfileTriggers, s.Trigger.Name) {\n"),
        "test_A3_the_gateway_takes_a_triage_run_only_from_the_watchers_triggers",
        "leave the triage profile to its card's tiers, as every other profile is",
    ),
    Mutation(
        "A3-triage-triggers-take-an-alert-route",
        "a2a/gateway/trigger_ingress.go",
        ('var triageProfileTriggers = []string{"event-watcher/k8s-event", "event-watcher/ccc-stockout", "drift-detector/gitops-drift"}',
         'var triageProfileTriggers = []string{"event-watcher/k8s-event", "event-watcher/ccc-stockout", "drift-detector/gitops-drift", "alert-webhook/pager"}'),
        "test_A3_the_gateway_takes_a_triage_run_only_from_the_watchers_triggers",
        "let an alert route's triage run on the triage profile as well",
    ),
]


def _purge_bytecode() -> None:
    """Delete every __pycache__ the suite could import from.

    CPython decides a .pyc is current by comparing the source's mtime *in whole
    seconds* and its size. A mutation that preserves file size -- renaming a
    symbol to another of the same length is the obvious one -- and is restored
    by `git checkout` inside the same second produces a source file that is
    byte-identical to HEAD and a cache entry compiled from the mutated text,
    with no way to tell them apart. That leaks into every subsequent mutation:
    the baseline is no longer the tree, and a later mutation can be credited
    with a kill that belongs to the leftover.

    Found the hard way -- see overnight-b/findings.md.
    """
    for cache in REPO.rglob("__pycache__"):
        if ".git" in cache.parts:
            continue
        for entry in cache.glob("*.pyc"):
            entry.unlink()


def _run_suite() -> tuple[set[str], set[str]]:
    """(failed test names, unexpectedly-successful test names)."""
    _purge_bytecode()
    process = subprocess.run(
        # -B: write no bytecode at all, so nothing survives to go stale. The
        # purge above covers caches written before this ran.
        [sys.executable, "-B", "tests/conformance/run.py"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
        # CONFORMANCE_MUTATION_RUN: the suite's anchor self-check
        # (test_every_mutation_still_finds_the_text_it_edits) skips itself
        # here. A mutation removes its own anchor by design, so that check
        # would fire on every mutated tree and read every verdict as NOISY or
        # OVERSHOT; this script checks the anchor itself before mutating.
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "CONFORMANCE_MUTATION_RUN": "1"},
    )
    output = process.stdout + process.stderr
    failed = set(re.findall(r"^(?:FAIL|ERROR): (\S+)", output, re.MULTILINE))
    # An expected failure that starts passing is reported as an unexpected
    # success, which is also the suite noticing the mutation.
    unexpected = set(re.findall(r"^UNEXPECTED SUCCESS: (\S+)", output, re.MULTILINE))
    if "unexpected successes" in output:
        unexpected |= set(re.findall(r"(\S+) \(.*\) \.\.\. unexpected success", output))
    return failed, unexpected


def _git_clean() -> bool:
    return not subprocess.run(
        ["git", "status", "--porcelain"], cwd=REPO, capture_output=True, text=True
    ).stdout.strip()


def summary(mutations: list[Mutation]) -> str:
    """The counts a reader wants from the mutation table, computed (#3553).

    The README used to restate them by hand, so every pull request that added
    a mutation rewrote the same line and conflicted with every other one. What
    a run measures (killed, noisy) is true only of the commit it ran on, and
    belongs to the pull request that ran it.
    """
    controls = [m.id for m in mutations if m.must_survive]
    return (
        f"{len(mutations)} mutations, {len(controls)} must_survive control(s): "
        f"{', '.join(controls) or 'none'}.\n"
        f"A full run's last line counts the other {len(mutations) - len(controls)}: "
        f"killed + noisy + survived + stale. A control that passes, SURVIVED (expected), "
        f"is none of those; one that goes red (OVERSHOT) counts as survived, and one "
        f"whose anchor moved counts as stale."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--summary", action="store_true",
                        help="print the mutation and must_survive counts; runs nothing")
    parser.add_argument("-k", "--filter", default="")
    arguments = parser.parse_args(argv)

    selected = [m for m in MUTATIONS if arguments.filter in m.id]
    if arguments.summary:
        print(summary(selected))
        return 0
    if arguments.list:
        for mutation in selected:
            print(f"{mutation.id:38} {mutation.path}")
        return 0

    if not _git_clean():
        print(
            "the working tree is dirty. This edits tracked files in place and "
            "restores them with git checkout; refusing rather than risking it.",
            file=sys.stderr,
        )
        return 2

    baseline_failed, baseline_unexpected = _run_suite()
    if baseline_failed or baseline_unexpected:
        print(f"baseline is not green: {sorted(baseline_failed | baseline_unexpected)}")
        return 2
    print(f"baseline green. {len(selected)} mutations.\n")

    verdicts = []
    for mutation in selected:
        path = REPO / mutation.path
        if not path.exists():
            verdicts.append((mutation, "STALE", []))
            print(f"STALE    {mutation.id}: {mutation.path} does not exist")
            continue
        original = path.read_text()
        old, new = mutation.edit
        if old not in original:
            verdicts.append((mutation, "STALE", []))
            print(f"STALE    {mutation.id}: the text it edits is not in {mutation.path}")
            continue
        try:
            path.write_text(original.replace(old, new, 1))
            failed, unexpected = _run_suite()
        finally:
            subprocess.run(["git", "checkout", "--", mutation.path], cwd=REPO, check=True)

        noticed = failed | unexpected
        killers = {name for name in noticed if mutation.kills in name}
        others = sorted(name.split(".")[-1] for name in noticed - killers)
        if mutation.must_survive:
            verdict = "OVERSHOT" if noticed else "SURVIVED (expected)"
        elif killers:
            verdict = "NOISY" if others else "KILLED"
        else:
            verdict = "SURVIVED"
        verdicts.append((mutation, verdict, others))
        detail = f"  (also: {', '.join(others[:3])}{'…' if len(others) > 3 else ''})" if others else ""
        print(f"{verdict:8} {mutation.id}{detail}")

    # Re-baseline. Every mutation is restored in a `finally`, so the tree is
    # clean by construction -- but "the tree is clean" and "the suite is back
    # where it started" are different claims, and the second is the one the
    # verdicts above rest on. A run that ends dirty has been scoring later
    # mutations against a polluted baseline.
    closing_failed, closing_unexpected = _run_suite()
    leaked = sorted(closing_failed | closing_unexpected)
    if leaked:
        print(
            f"\nBASELINE POLLUTED: the suite is not green after restoring "
            f"every mutation: {leaked}. Verdicts after the mutation that "
            f"caused it are not trustworthy."
        )

    survived = [m.id for m, verdict, _ in verdicts if verdict in ("SURVIVED", "OVERSHOT")]
    stale = [m.id for m, verdict, _ in verdicts if verdict == "STALE"]
    print(
        f"\nkilled={sum(1 for _, v, _ in verdicts if v == 'KILLED')} "
        f"noisy={sum(1 for _, v, _ in verdicts if v == 'NOISY')} "
        f"survived={len(survived)} stale={len(stale)}"
    )
    if survived:
        print(
            f"UNRESOLVED: {survived} -- a SURVIVED mutation means the test does "
            f"not test what it claims to; an OVERSHOT one means the suite goes "
            f"red on a change that weakens nothing"
        )
    if stale:
        print(f"STALE: {stale} -- the mutation no longer applies; rewrite it")
    return 1 if survived or stale or leaked else 0


if __name__ == "__main__":
    raise SystemExit(main())
