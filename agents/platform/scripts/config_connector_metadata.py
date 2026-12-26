"""Config Connector VM metadata in the broker's Kubernetes reads.

The rule is written once, in docs/designs/config-connector-node-metadata.md:
a read of a Config Connector kind that carries VM instance metadata
(`METADATA_KINDS`, ``ContainerCluster`` and ``ComputeInstance`` among them)
returns each metadata value at that kind's paths as ``[REDACTED]`` with its
key kept, and every annotation value replaced, keys kept, except Config
Connector's settings and the watch-list bookmark marker. kube-proxy applies it
to ``kubectl``; this module applies it to the broker's MCP relay, for the gke
server's ``get_k8s_resource`` and ``describe_k8s_resource``, and to the
``kubectl`` the broker runs (`kubectl_refusal`, `kubectl_argv`,
`kubectl_redact_output`, at the end of this file), for every caller. The
table comes from a sweep of Config Connector's CRDs
(hack/kcc-instance-metadata-sweep.py), and so does the list of the other
kinds in the same API groups (`UNCOVERED_KINDS`).

A call reaches the kinds when its ``resourceType`` is any spelling the server
could resolve to them (`reaches_by_arguments`). A spelling in one of their API
groups reaches unless it names one of that group's other kinds, so a kind a
later Config Connector release adds to such a group is treated as one of the
kinds until the sweep is run again. For a call that reaches the kinds:

- ``describe_k8s_resource`` is refused: its answer is free text.
- ``get_k8s_resource`` with ``customColumns`` is refused: a column can name a
  spec field.
- a YAML or JSON ``output`` is parsed, and each object of the kinds is
  redacted. Output that can't be parsed is refused, and so is an object of an
  unknown kind in one of their groups.
- a table ``output`` passes when each section that may list the kinds has
  only the Namespace and Name columns and the CRDs' printer columns, in that
  order, and each row's cells sit under them. A section whose rows name
  another kind passes as it came.
- an error's message is withheld. A JSON-RPC error and a response's
  ``errors`` keep their codes; an error result's text is withheld whole.
  A reply that only names a group to a call that names only reviewed other
  kinds (`names_only_other_kinds`) keeps its errors as they came.

Argument names are read as the server may read them, in any letter case and
with or without underscores (``resourceType``, ``ResourceType``,
``resource_type``); a call that names one argument twice that way, or names
one with a character outside ASCII, is refused. A ``resourceType`` with a
character outside ASCII reaches the kinds, since Go folds some of those
characters onto ASCII letters,
and so is a ``get_k8s_resource`` call with an ``outputFormat`` outside table,
wide, yaml and json, whatever its kind.

A reply that names one of the kinds' API groups (`names_the_group`) is read
too, for a spelling the first test misses. Such a reply may as well be about
something else that names the group (the CRDs themselves, a role's rules), so
only what can be about the kinds is judged: a YAML or JSON object of the kinds
is redacted, a describe whose object is one of them is refused, and so is a
table read with ``customColumns``.

Output with no object of the kinds passes as it came. In a reply that reaches
the kinds, keys this module doesn't know are dropped, a JSON-RPC error keeps
only its code, and any shape it can't read is refused.

Every check returns None, or a refusal the relay answers with.

The broker's ``kubectl`` is read the same way. A ``get``, ``describe`` or
``wait`` reaches the kinds when a word the flag walk leaves (not a flag or a
flag's value) is one of their spellings, by the same group test, when a
``--raw`` path names one of them or a resource it can't tell, or when ``-f``
or ``-k`` names the objects. For such a read, ``describe``, a format other
than a table, ``wide``, ``name``, ``yaml`` or ``json``, ``--template``, a
watch, a sort on another field than name, namespace or creation time, and
``wait --for=jsonpath`` are refused. A table runs with ``--show-kind`` and its
header, so its sections are judged as the MCP tables are, with the label
columns kubectl adds after the printer columns allowed too. YAML, JSON and raw
output is parsed and redacted, and so is the YAML or JSON output of any other
``get`` or ``wait`` that names one of the groups (a watch's JSON object by
object). Output cut short, or that can't be read, is withheld, with a note of
its own for a read that only names a group.
"""

from __future__ import annotations

import functools
import json
import re
from typing import Any

SERVER = "gke"
GET_TOOL = "get_k8s_resource"
DESCRIBE_TOOL = "describe_k8s_resource"
TOOLS = frozenset({GET_TOOL, DESCRIBE_TOOL})

RULE = "gcp.config-connector-node-metadata"

# The Config Connector kinds that hold Compute Engine VM metadata, and where:
# the same table as kube-proxy's kccMetadataKinds
# (k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go), from the review recorded in
# k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json. Each path
# is dotted, a step ending in `[]` is each item of a list, and its shape is
# SHAPE_MAP (a map of key to value: each value replaced), SHAPE_PAIRS (a list
# of key/value objects: each value replaced), SHAPE_STRING (a script:
# replaced whole) or SHAPE_STRINGS (a list of scripts: each replaced whole).
SHAPE_MAP, SHAPE_PAIRS, SHAPE_STRING, SHAPE_STRINGS = "map", "pairs", "string", "strings"
EACH_ITEM = "[]"
_COMPUTE, _CONTAINER, _DATAPROC, _NOTEBOOKS, _TPU = (
    f"{name}.cnrm.cloud.google.com" for name in ("compute", "container", "dataproc", "notebooks", "tpu")
)
METADATA_KINDS: dict[tuple[str, str], tuple[str, tuple[tuple[str, str], ...]]] = {
    (_CONTAINER, "ContainerCluster"): ("containerclusters", (("spec.nodeConfig.metadata", SHAPE_MAP),)),
    (_CONTAINER, "ContainerNodePool"): ("containernodepools", (("spec.nodeConfig.metadata", SHAPE_MAP),)),
    (_COMPUTE, "ComputeInstance"): (
        "computeinstances", (("spec.metadata", SHAPE_PAIRS), ("spec.metadataStartupScript", SHAPE_STRING)),
    ),
    (_COMPUTE, "ComputeInstanceTemplate"): (
        "computeinstancetemplates", (("spec.metadata", SHAPE_PAIRS), ("spec.metadataStartupScript", SHAPE_STRING)),
    ),
    (_COMPUTE, "ComputeProjectMetadata"): ("computeprojectmetadatas", (("spec.metadata", SHAPE_MAP),)),
    (_COMPUTE, "ComputeInstanceSetting"): ("computeinstancesettings", (("spec.metadata.items", SHAPE_MAP),)),
    (_COMPUTE, "ComputePerInstanceConfig"): (
        "computeperinstanceconfigs", (("spec.preservedState.metadata", SHAPE_MAP),),
    ),
    (_COMPUTE, "ComputeRegionPerInstanceConfig"): (
        "computeregionperinstanceconfigs", (("spec.preservedState.metadata", SHAPE_MAP),),
    ),
    (_DATAPROC, "DataprocCluster"): ("dataprocclusters", (("spec.config.gceClusterConfig.metadata", SHAPE_MAP),)),
    (_DATAPROC, "DataprocWorkflowTemplate"): (
        "dataprocworkflowtemplates",
        (("spec.placement.managedCluster.config.gceClusterConfig.metadata", SHAPE_MAP),),
    ),
    (_NOTEBOOKS, "NotebookInstance"): ("notebookinstances", (("spec.metadata", SHAPE_MAP),)),
    (_NOTEBOOKS, "NotebookInstanceV2"): ("notebookinstancev2s", (("spec.gceSetup.metadata", SHAPE_MAP),)),
    (_NOTEBOOKS, "NotebooksRuntime"): (
        "notebooksruntimes", (("spec.virtualMachine.virtualMachineConfig.metadata", SHAPE_MAP),),
    ),
    (_TPU, "TPUVirtualMachine"): ("tpuvirtualmachines", (("spec.metadata", SHAPE_MAP),)),
    (_TPU, "TPUQueuedResource"): ("tpuqueuedresources", (("spec.tpu.nodeSpec[].node.metadata", SHAPE_MAP),)),
    ("vmmigration.cnrm.cloud.google.com", "VMMigrationMigratingVM"): (
        "vmmigrationmigratingvms",
        (
            ("spec.computeEngineTargetDefaults.metadata", SHAPE_MAP),
            ("status.observedState.recentCloneJobs[].computeEngineTargetDetails.metadata", SHAPE_MAP),
            ("status.observedState.recentCutoverJobs[].computeEngineTargetDetails.metadata", SHAPE_MAP),
        ),
    ),
    ("hypercomputecluster.cnrm.cloud.google.com", "HypercomputeClusterCluster"): (
        "hypercomputeclusterclusters",
        (
            ("spec.orchestrator.slurm.loginNodes.startupScript", SHAPE_STRING),
            ("spec.orchestrator.slurm.nodeSets[].computeInstance.startupScript", SHAPE_STRING),
            ("spec.orchestrator.slurm.prologBashScripts", SHAPE_STRINGS),
            ("spec.orchestrator.slurm.epilogBashScripts", SHAPE_STRINGS),
        ),
    ),
    ("aiplatform.cnrm.cloud.google.com", "AIPlatformNotebookRuntimeTemplate"): (
        "aiplatformnotebookruntimetemplates",
        (("spec.softwareConfig.postStartupScriptConfig.postStartupScript", SHAPE_STRING),),
    ),
}
# The other kinds of those groups, as UNCOVERED_KINDS lists them: the review's
# `uncovered_kinds` (kind, plural, short names). A word in one of the groups
# reaches the kinds above unless it is one of these kinds' names, so a kind
# Config Connector adds to such a group counts as covered until it's reviewed.
UNCOVERED_KINDS: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    "aiplatform.cnrm.cloud.google.com": (
        ("AIPlatformAgentAnomalyDetectionScope", "aiplatformagentanomalydetectionscopes", ("gcpaiplatformagentanomalydetectionscope", "gcpaiplatformagentanomalydetectionscopes")),
        ("AIPlatformArtifact", "aiplatformartifacts", ("gcpaiplatformartifact", "gcpaiplatformartifacts")),
        ("AIPlatformBatchPredictionJob", "aiplatformbatchpredictionjobs", ("gcpaiplatformbatchpredictionjob", "gcpaiplatformbatchpredictionjobs")),
        ("AIPlatformCachedContent", "aiplatformcachedcontents", ("gcpaiplatformcachedcontent", "gcpaiplatformcachedcontents")),
        ("AIPlatformContext", "aiplatformcontexts", ("gcpaiplatformcontext", "gcpaiplatformcontexts")),
        ("AIPlatformCustomJob", "aiplatformcustomjobs", ("gcpaiplatformcustomjob", "gcpaiplatformcustomjobs")),
        ("AIPlatformExecution", "aiplatformexecutions", ("gcpaiplatformexecution", "gcpaiplatformexecutions")),
        ("AIPlatformFeatureView", "aiplatformfeatureviews", ("gcpaiplatformfeatureview", "gcpaiplatformfeatureviews")),
        ("AIPlatformHyperparameterTuningJob", "aiplatformhyperparametertuningjobs", ("gcpaiplatformhyperparametertuningjob", "gcpaiplatformhyperparametertuningjobs")),
        ("AIPlatformMetadataSchema", "aiplatformmetadataschemas", ("gcpaiplatformmetadataschema", "gcpaiplatformmetadataschemas")),
        ("AIPlatformModel", "aiplatformmodels", ("gcpaiplatformmodel", "gcpaiplatformmodels")),
        ("AIPlatformModelDeploymentMonitoringJob", "aiplatformmodeldeploymentmonitoringjobs", ("gcpaiplatformmodeldeploymentmonitoringjob", "gcpaiplatformmodeldeploymentmonitoringjobs")),
        ("AIPlatformModelMonitor", "aiplatformmodelmonitors", ("gcpaiplatformmodelmonitor", "gcpaiplatformmodelmonitors")),
        ("AIPlatformNasJob", "aiplatformnasjobs", ("gcpaiplatformnasjob", "gcpaiplatformnasjobs")),
        ("AIPlatformNotebookExecutionJob", "aiplatformnotebookexecutionjobs", ("gcpaiplatformnotebookexecutionjob", "gcpaiplatformnotebookexecutionjobs")),
        ("AIPlatformOnlineEvaluator", "aiplatformonlineevaluators", ("gcpaiplatformonlineevaluator", "gcpaiplatformonlineevaluators")),
        ("AIPlatformPersistentResource", "aiplatformpersistentresources", ("gcpaiplatformpersistentresource", "gcpaiplatformpersistentresources")),
        ("AIPlatformPipelineJob", "aiplatformpipelinejobs", ("gcpaiplatformpipelinejob", "gcpaiplatformpipelinejobs")),
        ("AIPlatformRAGCorpus", "aiplatformragcorpuses", ("gcpaiplatformragcorpora", "gcpaiplatformragcorpus")),
        ("AIPlatformRAGEngineConfig", "aiplatformragengineconfigs", ("gcpaiplatformragengineconfig", "gcpaiplatformragengineconfigs")),
        ("AIPlatformRAGFile", "aiplatformragfiles", ("gcpaiplatformragfile", "gcpaiplatformragfiles")),
        ("AIPlatformReasoningEngine", "aiplatformreasoningengines", ("gcpaiplatformreasoningengine", "gcpaiplatformreasoningengines")),
        ("AIPlatformSchedule", "aiplatformschedules", ("gcpaiplatformschedule", "gcpaiplatformschedules")),
        ("AIPlatformSpecialistPool", "aiplatformspecialistpools", ("gcpaiplatformspecialistpool", "gcpaiplatformspecialistpools")),
        ("VertexAIFeatureOnlineStore", "vertexaifeatureonlinestores", ("gcpvertexaifeatureonlinestore", "gcpvertexaifeatureonlinestores")),
        ("VertexAIStudy", "vertexaistudies", ("gcpvertexaistudies", "gcpvertexaistudy")),
        ("VertexAITrainingPipeline", "vertexaitrainingpipelines", ("gcpvertexaitrainingpipeline", "gcpvertexaitrainingpipelines")),
        ("VertexAITuningJob", "vertexaituningjobs", ("gcpvertexaituningjob", "gcpvertexaituningjobs")),
    ),
    "compute.cnrm.cloud.google.com": (
        ("ComputeAddress", "computeaddresses", ("gcpcomputeaddress", "gcpcomputeaddresses")),
        ("ComputeAutoscaler", "computeautoscalers", ("gcpcomputeautoscaler", "gcpcomputeautoscalers")),
        ("ComputeBackendBucket", "computebackendbuckets", ("gcpcomputebackendbucket", "gcpcomputebackendbuckets")),
        ("ComputeBackendBucketSignedURLKey", "computebackendbucketsignedurlkeys", ("gcpcomputebackendbucketsignedurlkey", "gcpcomputebackendbucketsignedurlkeys")),
        ("ComputeBackendService", "computebackendservices", ("gcpcomputebackendservice", "gcpcomputebackendservices")),
        ("ComputeBackendServiceSignedURLKey", "computebackendservicesignedurlkeys", ("gcpcomputebackendservicesignedurlkey", "gcpcomputebackendservicesignedurlkeys")),
        ("ComputeCompositeHealthCheck", "computecompositehealthchecks", ("gcpcomputecompositehealthcheck", "gcpcomputecompositehealthchecks")),
        ("ComputeCrossSiteNetwork", "computecrosssitenetworks", ("gcpcomputecrosssitenetwork", "gcpcomputecrosssitenetworks")),
        ("ComputeDisk", "computedisks", ("gcpcomputedisk", "gcpcomputedisks")),
        ("ComputeDiskResourcePolicyAttachment", "computediskresourcepolicyattachments", ("gcpcomputediskresourcepolicyattachment", "gcpcomputediskresourcepolicyattachments")),
        ("ComputeExternalVPNGateway", "computeexternalvpngateways", ("gcpcomputeexternalvpngateway", "gcpcomputeexternalvpngateways")),
        ("ComputeFirewall", "computefirewalls", ("gcpcomputefirewall", "gcpcomputefirewalls")),
        ("ComputeFirewallPolicy", "computefirewallpolicies", ("gcpcomputefirewallpolicies", "gcpcomputefirewallpolicy")),
        ("ComputeFirewallPolicyAssociation", "computefirewallpolicyassociations", ("gcpcomputefirewallpolicyassociation", "gcpcomputefirewallpolicyassociations")),
        ("ComputeFirewallPolicyRule", "computefirewallpolicyrules", ("gcpcomputefirewallpolicyrule", "gcpcomputefirewallpolicyrules")),
        ("ComputeForwardingRule", "computeforwardingrules", ("gcpcomputeforwardingrule", "gcpcomputeforwardingrules")),
        ("ComputeFutureReservation", "computefuturereservations", ("gcpcomputefuturereservation", "gcpcomputefuturereservations")),
        ("ComputeGlobalFrontendSetting", "computeglobalfrontendsettings", ("gcpcomputeglobalfrontendsetting", "gcpcomputeglobalfrontendsettings")),
        ("ComputeGlobalNetworkEndpoint", "computeglobalnetworkendpoints", ("gcpcomputeglobalnetworkendpoint", "gcpcomputeglobalnetworkendpoints")),
        ("ComputeGlobalNetworkEndpointGroup", "computeglobalnetworkendpointgroups", ("gcpcomputeglobalnetworkendpointgroup", "gcpcomputeglobalnetworkendpointgroups")),
        ("ComputeGlobalVMExtensionPolicy", "computeglobalvmextensionpolicies", ("gcpcomputeglobalvmextensionpolicies", "gcpcomputeglobalvmextensionpolicy")),
        ("ComputeHTTPHealthCheck", "computehttphealthchecks", ("gcpcomputehttphealthcheck", "gcpcomputehttphealthchecks")),
        ("ComputeHTTPSHealthCheck", "computehttpshealthchecks", ("gcpcomputehttpshealthcheck", "gcpcomputehttpshealthchecks")),
        ("ComputeHealthAggregationPolicy", "computehealthaggregationpolicies", ("gcpcomputehealthaggregationpolicies", "gcpcomputehealthaggregationpolicy")),
        ("ComputeHealthCheck", "computehealthchecks", ("gcpcomputehealthcheck", "gcpcomputehealthchecks")),
        ("ComputeHealthCheckService", "computehealthcheckservices", ("gcpcomputehealthcheckservice", "gcpcomputehealthcheckservices")),
        ("ComputeHealthSource", "computehealthsources", ("gcpcomputehealthsource", "gcpcomputehealthsources")),
        ("ComputeImage", "computeimages", ("gcpcomputeimage", "gcpcomputeimages")),
        ("ComputeInstanceGroup", "computeinstancegroups", ("gcpcomputeinstancegroup", "gcpcomputeinstancegroups")),
        ("ComputeInstanceGroupManager", "computeinstancegroupmanagers", ("gcpcomputeinstancegroupmanager", "gcpcomputeinstancegroupmanagers")),
        ("ComputeInstanceGroupManagerResizeRequest", "computeinstancegroupmanagerresizerequests", ("gcpcomputeinstancegroupmanagerresizerequest", "gcpcomputeinstancegroupmanagerresizerequests")),
        ("ComputeInstanceGroupNamedPort", "computeinstancegroupnamedports", ("gcpcomputeinstancegroupnamedport", "gcpcomputeinstancegroupnamedports")),
        ("ComputeInstantSnapshot", "computeinstantsnapshots", ("gcpcomputeinstantsnapshot", "gcpcomputeinstantsnapshots")),
        ("ComputeInstantSnapshotGroup", "computeinstantsnapshotgroups", ("gcpcomputeinstantsnapshotgroup", "gcpcomputeinstantsnapshotgroups")),
        ("ComputeInterconnect", "computeinterconnects", ("gcpcomputeinterconnect", "gcpcomputeinterconnects")),
        ("ComputeInterconnectAttachment", "computeinterconnectattachments", ("gcpcomputeinterconnectattachment", "gcpcomputeinterconnectattachments")),
        ("ComputeInterconnectAttachmentGroup", "computeinterconnectattachmentgroups", ("gcpcomputeinterconnectattachmentgroup", "gcpcomputeinterconnectattachmentgroups")),
        ("ComputeInterconnectGroup", "computeinterconnectgroups", ("gcpcomputeinterconnectgroup", "gcpcomputeinterconnectgroups")),
        ("ComputeLicense", "computelicenses", ("gcpcomputelicense", "gcpcomputelicenses")),
        ("ComputeMachineImage", "computemachineimages", ("gcpcomputemachineimage", "gcpcomputemachineimages")),
        ("ComputeManagedSSLCertificate", "computemanagedsslcertificates", ("gcpcomputemanagedsslcertificate", "gcpcomputemanagedsslcertificates")),
        ("ComputeNetwork", "computenetworks", ("gcpcomputenetwork", "gcpcomputenetworks")),
        ("ComputeNetworkAttachment", "computenetworkattachments", ("gcpcomputenetworkattachment", "gcpcomputenetworkattachments")),
        ("ComputeNetworkEdgeSecurityService", "computenetworkedgesecurityservices", ("gcpcomputenetworkedgesecurityservice", "gcpcomputenetworkedgesecurityservices")),
        ("ComputeNetworkEndpoint", "computenetworkendpoints", ("gcpcomputenetworkendpoint", "gcpcomputenetworkendpoints")),
        ("ComputeNetworkEndpointGroup", "computenetworkendpointgroups", ("gcpcomputenetworkendpointgroup", "gcpcomputenetworkendpointgroups")),
        ("ComputeNetworkFirewallPolicy", "computenetworkfirewallpolicies", ("gcpcomputenetworkfirewallpolicies", "gcpcomputenetworkfirewallpolicy")),
        ("ComputeNetworkFirewallPolicyAssociation", "computenetworkfirewallpolicyassociations", ("gcpcomputenetworkfirewallpolicyassociation", "gcpcomputenetworkfirewallpolicyassociations")),
        ("ComputeNetworkFirewallPolicyRule", "computenetworkfirewallpolicyrules", ("gcpcomputenetworkfirewallpolicyrule", "gcpcomputenetworkfirewallpolicyrules")),
        ("ComputeNetworkPeering", "computenetworkpeerings", ("gcpcomputenetworkpeering", "gcpcomputenetworkpeerings")),
        ("ComputeNetworkPeeringRoutesConfig", "computenetworkpeeringroutesconfigs", ("gcpcomputenetworkpeeringroutesconfig", "gcpcomputenetworkpeeringroutesconfigs")),
        ("ComputeNodeGroup", "computenodegroups", ("gcpcomputenodegroup", "gcpcomputenodegroups")),
        ("ComputeNodeTemplate", "computenodetemplates", ("gcpcomputenodetemplate", "gcpcomputenodetemplates")),
        ("ComputeNotificationEndpoint", "computenotificationendpoints", ("gcpcomputenotificationendpoint", "gcpcomputenotificationendpoints")),
        ("ComputeOrganizationSecurityPolicy", "computeorganizationsecuritypolicies", ("gcpcomputeorganizationsecuritypolicies", "gcpcomputeorganizationsecuritypolicy")),
        ("ComputeOrganizationSecurityPolicyAssociation", "computeorganizationsecuritypolicyassociations", ("gcpcomputeorganizationsecuritypolicyassociation", "gcpcomputeorganizationsecuritypolicyassociations")),
        ("ComputeOrganizationSecurityPolicyRule", "computeorganizationsecuritypolicyrules", ("gcpcomputeorganizationsecuritypolicyrule", "gcpcomputeorganizationsecuritypolicyrules")),
        ("ComputePacketMirroring", "computepacketmirrorings", ("gcpcomputepacketmirroring", "gcpcomputepacketmirrorings")),
        ("ComputePreviewFeature", "computepreviewfeatures", ("gcpcomputepreviewfeature", "gcpcomputepreviewfeatures")),
        ("ComputePublicAdvertisedPrefix", "computepublicadvertisedprefixes", ("gcpcomputepublicadvertisedprefix", "gcpcomputepublicadvertisedprefixes")),
        ("ComputeRegionAutoscaler", "computeregionautoscalers", ("gcpcomputeregionautoscaler", "gcpcomputeregionautoscalers")),
        ("ComputeRegionDiskResourcePolicyAttachment", "computeregiondiskresourcepolicyattachments", ("gcpcomputeregiondiskresourcepolicyattachment", "gcpcomputeregiondiskresourcepolicyattachments")),
        ("ComputeRegionNetworkEndpointGroup", "computeregionnetworkendpointgroups", ("gcpcomputeregionnetworkendpointgroup", "gcpcomputeregionnetworkendpointgroups")),
        ("ComputeRegionSSLPolicy", "computeregionsslpolicies", ("gcpcomputeregionsslpolicies", "gcpcomputeregionsslpolicy")),
        ("ComputeReservation", "computereservations", ("gcpcomputereservation", "gcpcomputereservations")),
        ("ComputeResourcePolicy", "computeresourcepolicies", ("gcpcomputeresourcepolicies", "gcpcomputeresourcepolicy")),
        ("ComputeRolloutPlan", "computerolloutplans", ("gcpcomputerolloutplan", "gcpcomputerolloutplans")),
        ("ComputeRoute", "computeroutes", ("gcpcomputeroute", "gcpcomputeroutes")),
        ("ComputeRoutePolicy", "computeroutepolicies", ("gcpcomputeroutepolicies", "gcpcomputeroutepolicy")),
        ("ComputeRouter", "computerouters", ("gcpcomputerouter", "gcpcomputerouters")),
        ("ComputeRouterInterface", "computerouterinterfaces", ("gcpcomputerouterinterface", "gcpcomputerouterinterfaces")),
        ("ComputeRouterNAT", "computerouternats", ("gcpcomputerouternat", "gcpcomputerouternats")),
        ("ComputeRouterPeer", "computerouterpeers", ("gcpcomputerouterpeer", "gcpcomputerouterpeers")),
        ("ComputeSSLCertificate", "computesslcertificates", ("gcpcomputesslcertificate", "gcpcomputesslcertificates")),
        ("ComputeSSLPolicy", "computesslpolicies", ("gcpcomputesslpolicies", "gcpcomputesslpolicy")),
        ("ComputeSecurityPolicy", "computesecuritypolicies", ("gcpcomputesecuritypolicies", "gcpcomputesecuritypolicy")),
        ("ComputeServiceAttachment", "computeserviceattachments", ("gcpcomputeserviceattachment", "gcpcomputeserviceattachments")),
        ("ComputeSharedVPCHostProject", "computesharedvpchostprojects", ("gcpcomputesharedvpchostproject", "gcpcomputesharedvpchostprojects")),
        ("ComputeSharedVPCServiceProject", "computesharedvpcserviceprojects", ("gcpcomputesharedvpcserviceproject", "gcpcomputesharedvpcserviceprojects")),
        ("ComputeSnapshot", "computesnapshots", ("gcpcomputesnapshot", "gcpcomputesnapshots")),
        ("ComputeSnapshotSetting", "computesnapshotsettings", ("gcpcomputesnapshotsetting", "gcpcomputesnapshotsettings")),
        ("ComputeStoragePool", "computestoragepools", ("gcpcomputestoragepool", "gcpcomputestoragepools")),
        ("ComputeSubnetwork", "computesubnetworks", ("gcpcomputesubnetwork", "gcpcomputesubnetworks")),
        ("ComputeTargetGRPCProxy", "computetargetgrpcproxies", ("gcpcomputetargetgrpcproxies", "gcpcomputetargetgrpcproxy")),
        ("ComputeTargetHTTPProxy", "computetargethttpproxies", ("gcpcomputetargethttpproxies", "gcpcomputetargethttpproxy")),
        ("ComputeTargetHTTPSProxy", "computetargethttpsproxies", ("gcpcomputetargethttpsproxies", "gcpcomputetargethttpsproxy")),
        ("ComputeTargetInstance", "computetargetinstances", ("gcpcomputetargetinstance", "gcpcomputetargetinstances")),
        ("ComputeTargetPool", "computetargetpools", ("gcpcomputetargetpool", "gcpcomputetargetpools")),
        ("ComputeTargetSSLProxy", "computetargetsslproxies", ("gcpcomputetargetsslproxies", "gcpcomputetargetsslproxy")),
        ("ComputeTargetTCPProxy", "computetargettcpproxies", ("gcpcomputetargettcpproxies", "gcpcomputetargettcpproxy")),
        ("ComputeTargetVPNGateway", "computetargetvpngateways", ("gcpcomputetargetvpngateway", "gcpcomputetargetvpngateways")),
        ("ComputeURLMap", "computeurlmaps", ("gcpcomputeurlmap", "gcpcomputeurlmaps")),
        ("ComputeVMExtensionPolicy", "computevmextensionpolicies", ("gcpcomputevmextensionpolicies", "gcpcomputevmextensionpolicy")),
        ("ComputeVPNGateway", "computevpngateways", ("gcpcomputevpngateway", "gcpcomputevpngateways")),
        ("ComputeVPNTunnel", "computevpntunnels", ("gcpcomputevpntunnel", "gcpcomputevpntunnels")),
        ("ComputeWireGroup", "computewiregroups", ("gcpcomputewiregroup", "gcpcomputewiregroups")),
    ),
    "dataproc.cnrm.cloud.google.com": (
        ("DataprocAutoscalingPolicy", "dataprocautoscalingpolicies", ("gcpdataprocautoscalingpolicies", "gcpdataprocautoscalingpolicy")),
        ("DataprocBatch", "dataprocbatches", ("gcpdataprocbatch", "gcpdataprocbatches")),
        ("DataprocJob", "dataprocjobs", ("gcpdataprocjob", "gcpdataprocjobs")),
        ("DataprocNodeGroup", "dataprocnodegroups", ("gcpdataprocnodegroup", "gcpdataprocnodegroups")),
        ("DataprocSession", "dataprocsessions", ("gcpdataprocsession", "gcpdataprocsessions")),
        ("DataprocSessionTemplate", "dataprocsessiontemplates", ("gcpdataprocsessiontemplate", "gcpdataprocsessiontemplates")),
    ),
    "notebooks.cnrm.cloud.google.com": (
        ("NotebooksEnvironment", "notebooksenvironments", ("gcpnotebooksenvironment", "gcpnotebooksenvironments")),
        ("NotebooksExecution", "notebooksexecutions", ("gcpnotebooksexecution", "gcpnotebooksexecutions")),
        ("NotebooksSchedule", "notebooksschedules", ("gcpnotebooksschedule", "gcpnotebooksschedules")),
    ),
    "tpu.cnrm.cloud.google.com": (
        ("TPUNode", "tpunodes", ("gcptpunode", "gcptpunodes")),
    ),
    "vmmigration.cnrm.cloud.google.com": (
        ("VMMigrationDatacenterConnector", "vmmigrationdatacenterconnectors", ("gcpvmmigrationdatacenterconnector", "gcpvmmigrationdatacenterconnectors")),
        ("VMMigrationGroup", "vmmigrationgroups", ("gcpvmmigrationgroup", "gcpvmmigrationgroups")),
        ("VMMigrationSource", "vmmigrationsources", ("gcpvmmigrationsource", "gcpvmmigrationsources")),
        ("VMMigrationTargetProject", "vmmigrationtargetprojects", ("gcpvmmigrationtargetproject", "gcpvmmigrationtargetprojects")),
    ),
}

GROUPS = frozenset(group for group, _ in METADATA_KINDS)
KINDS = frozenset(kind for _, kind in METADATA_KINDS)
LIST_KIND_SUFFIX = "List"
LIST_KIND = "List"
# A group as a word of its own: not the end of another group's name, such as
# `edgecontainer.cnrm.cloud.google.com`.
GROUP_WORD = re.compile(r"(?<![A-Za-z0-9-])(?:" + "|".join(re.escape(group) for group in sorted(GROUPS)) + ")")

# Every `resourceType` word that resolves to one of the kinds: the singular,
# plural and short names in their CRDs' `spec.names` (each kind's are its
# singular and plural, and both with `gcp` in front), their one category,
# `gcp`, and `all`. Matched case-folded, before any `.group` suffix.
RESOURCE_TYPES = frozenset(
    word
    for (_, kind), (resource, _) in METADATA_KINDS.items()
    for name in (kind.casefold(), resource)
    for word in (name, "gcp" + name)
) | {"gcp", "all"}
# The words a table row of the kinds starts with (`computeinstance.<group>/name`,
# with or without a version).
ROW_WORDS = frozenset(kind.casefold() for kind in KINDS)
# The keys a reply may carry; others are dropped from a reply that reaches the kinds.
REPLY_KEYS = frozenset({"jsonrpc", "id", "result", "error"})
RESULT_KEYS = frozenset({"content", "structuredContent", "isError"})
RESPONSE_KEYS = {GET_TOOL: frozenset({"output", "errors"}), DESCRIBE_TOOL: frozenset({"description", "errors"})}

# A table section of the kinds may carry only these columns: the API
# server's Name and the CRDs' printer columns, none of which reads spec.
TABLE_COLUMNS = frozenset({"NAMESPACE", "NAME", "AGE", "READY", "STATUS", "STATUS AGE"})
# The columns kubectl prints, in order: the namespace under all namespaces,
# the name, the CRD's printer columns, then each -L column in the caller's
# order, then LABELS for --show-labels.
NAMESPACE_COLUMN = "NAMESPACE"
NAME_COLUMN = "NAME"
PRINTER_COLUMNS = TABLE_COLUMNS - {NAMESPACE_COLUMN, NAME_COLUMN}
TABLE_FORMATS = frozenset({"", "table", "wide"})
PARSED_FORMATS = frozenset({"json", "yaml"})
NO_RESOURCES = re.compile(r"^No resources found( in \S+ namespace)?\.?$")
COLUMN_GAP = re.compile(r" {2,}")
# A table cell: words joined by single spaces (a header such as STATUS AGE is one).
TABLE_CELL = re.compile(r"\S+(?: \S+)*")
OTHER_WHITESPACE = re.compile(r"[^\S ]")

REDACTED = "[REDACTED]"
REDACTED_ANNOTATION = "kubeagents.x-k8s.io/redacted"
REDACTED_ANNOTATION_TEXT = "true (VM metadata values are redacted by the credential proxy)"
# The annotations whose values a read keeps (docs/designs/config-connector-node-metadata.md).
SETTING_ANNOTATIONS = frozenset(
    "cnrm.cloud.google.com/" + key
    for key in (
        "project-id", "folder-id", "organization-id", "deletion-policy", "state-into-spec",
        "management-conflict-prevention-policy", "reconcile-interval-in-seconds",
        "remove-default-node-pool",
    )
)
INITIAL_EVENTS_END = "k8s.io/initial-events-end"
# A describe's own object is named on a top-level `Kind:` line; a nested one
# (a CRD's `Names:` block) is indented.
DESCRIBED_KIND = re.compile(r"^Kind:\s+(?:" + "|".join(sorted(KINDS)) + r")\s*$", re.MULTILINE)

WITHHELD_ERROR = "The error's message is withheld: the call reads the Config Connector kinds that carry VM metadata."

REFUSED_DESCRIBE = (
    RULE,
    "describe_k8s_resource is refused for the Config Connector kinds that carry VM metadata, since its "
    "free text can carry VM metadata values. Use get_k8s_resource with outputFormat json or "
    "yaml, which returns them with those values redacted.",
)
REFUSED_COLUMNS = (
    RULE,
    "get_k8s_resource with customColumns is refused for the Config Connector kinds that carry VM metadata, "
    "since a column can name a VM metadata value. Leave customColumns out, or use outputFormat "
    "json or yaml.",
)
REFUSED_ARGUMENTS = (
    RULE,
    "get_k8s_resource and describe_k8s_resource are refused when two arguments name the same "
    "field in different spellings. Send each argument once.",
)
REFUSED_FORMAT = (
    RULE,
    "get_k8s_resource is refused with an outputFormat other than table, wide, yaml or json.",
)
REFUSED_REPLY = (
    "UPSTREAM_UNREADABLE",
    "the upstream reply for the Config Connector kinds that carry VM metadata could not be read",
)


# The broker's kubectl (see the kubectl section below for how each is used).
KUBECTL = "kubectl"
KUBECTL_GET = "get"
KUBECTL_DESCRIBE = "describe"
KUBECTL_WAIT = "wait"
KUBECTL_OBJECT_VERBS = frozenset({KUBECTL_GET, KUBECTL_DESCRIBE, KUBECTL_WAIT})
# The output formats each verb may print the kinds in: a table (""/wide),
# names, or YAML or JSON that the broker parses. wait prints no table.
KUBECTL_FORMATS = {
    KUBECTL_GET: frozenset({"", "wide", "name", "yaml", "json"}),
    KUBECTL_WAIT: frozenset({"", "name", "yaml", "json"}),
}
KUBECTL_TABLE_FORMATS = frozenset({"", "wide"})
# The sort keys a read of the kinds may take: a sort on another field
# orders the rows by its value. kubectl takes both spellings.
KUBECTL_SORT_KEYS = frozenset(
    spelling
    for field in ("metadata.name", "metadata.namespace", "metadata.creationTimestamp")
    for spelling in (field, "." + field, "{." + field + "}", "{" + field + "}")
)
# pflag's shorthands, for the three verbs: those that take a value, and the
# boolean ones. A shorthand in neither set makes the argv unreadable. `-v`
# (klog's verbosity) is in neither: it is refused (KUBECTL_VERBOSITY_FLAGS).
KUBECTL_VALUE_SHORTHANDS = frozenset("olLnsfk")
KUBECTL_BOOLEAN_SHORTHANDS = frozenset("ARwh")
KUBECTL_HELP_SHORTHAND = "h"
KUBECTL_HELP_FLAG = "--help"
# klog's verbosity flags. At level 8 and above client-go logs each response
# body on stderr, which the broker returns as it came.
KUBECTL_VERBOSITY_FLAGS = frozenset({"-v", "--v", "--vmodule"})
# The long flags of kubectl get and wait, and kubectl's global ones, that take
# a value or are boolean (k8s.io/kubectl v0.38). pflag gives a value-taking
# flag written without `=` the next token, whatever it looks like. A long flag
# in none of these sets, or in KUBECTL_READ_FLAGS below, makes the argv
# unreadable.
KUBECTL_VALUE_FLAGS = frozenset(
    {
        "--namespace", "--context", "--cluster", "--kubeconfig", "--server", "--user", "--token",
        "--request-timeout", "--cache-dir", "--certificate-authority", "--client-certificate",
        "--client-key", "--tls-server-name", "--username", "--password", "--kuberc", "--profile",
        "--profile-output", "--log-flush-frequency", "--proxy-url",
        "--selector", "--field-selector", "--filename", "--kustomize", "--chunk-size",
        "--subresource", "--timeout",
    }
)
KUBECTL_BOOLEAN_FLAGS = frozenset(
    {
        "--insecure-skip-tls-verify", "--disable-compression", "--match-server-version",
        "--warnings-as-errors",
        "--all-namespaces", "--ignore-not-found", "--show-managed-fields", "--server-print",
        "--recursive", "--allow-missing-template-keys", "--output-watch-events", "--all", "--local",
    }
)
KUBECTL_END_OF_FLAGS = "--"
# Flags that read the objects from a file or a kustomize directory, which the
# broker can't see: a read with one may be of the kinds.
KUBECTL_SOURCE_FLAGS = frozenset({"--filename", "--kustomize"})
KUBECTL_SOURCE_SHORTHANDS = frozenset("fk")
KUBECTL_WATCH_FLAGS = frozenset({"--watch", "--watch-only"})
KUBECTL_WATCH_SHORTHAND = "w"
KUBECTL_TEMPLATE_FLAG = "--template"
KUBECTL_SORT_FLAG = "--sort-by"
KUBECTL_FOR_FLAG = "--for"
KUBECTL_FOR_JSONPATH = "jsonpath="
KUBECTL_RAW_FLAG = "--raw"
KUBECTL_NO_HEADERS_FLAG = "--no-headers"
KUBECTL_SHOW_KIND_FLAG = "--show-kind"
KUBECTL_SHOW_LABELS_FLAG = "--show-labels"
KUBECTL_LABELS_COLUMN = "LABELS"
# Long flags whose value this module reads, with the shorthand pflag gives them.
KUBECTL_READ_FLAGS = {
    "--output": "o",
    "--label-columns": "L",
    KUBECTL_TEMPLATE_FLAG: None,
    KUBECTL_SORT_FLAG: None,
    KUBECTL_FOR_FLAG: None,
    KUBECTL_RAW_FLAG: None,
}
KUBECTL_BOOLEAN_READ_FLAGS = frozenset(
    {KUBECTL_NO_HEADERS_FLAG, KUBECTL_SHOW_KIND_FLAG, KUBECTL_SHOW_LABELS_FLAG} | KUBECTL_WATCH_FLAGS
)
# strconv.ParseBool, as pflag reads a boolean flag's `=value`.
TRUE_WORDS = frozenset({"1", "t", "T", "TRUE", "true", "True"})
FALSE_WORDS = frozenset({"0", "f", "F", "FALSE", "false", "False"})

WITHHELD_KUBECTL_OUTPUT = (
    "The output is withheld: it reads the Config Connector kinds that carry VM metadata, and the broker "
    "could not take their VM metadata values out of it.\n"
)
# For a read the argv doesn't show to reach the kinds, whose JSON or YAML names
# one of their API groups (_parsed_output_names_the_group): it may hold none of
# the kinds, so the note doesn't say it reads them.
WITHHELD_KUBECTL_GROUP_OUTPUT = (
    "The output is withheld: it names an API group of the Config Connector kinds that carry VM metadata, "
    "and the broker could not read it to check it for their VM metadata values.\n"
)
REFUSED_KUBECTL_DESCRIBE = (
    RULE,
    "kubectl describe is refused for the Config Connector kinds that carry VM metadata, since its free "
    "text can carry VM metadata values. Use kubectl get with -o yaml or -o json, which returns "
    "them with those values redacted.",
)
REFUSED_KUBECTL_FORMAT = (
    RULE,
    "kubectl reads of the Config Connector kinds that carry VM metadata take only a table, -o wide, "
    "-o name, -o yaml or -o json, with no --template, since another format can print a VM "
    "metadata value.",
)
REFUSED_KUBECTL_WATCH = (
    RULE,
    "kubectl --watch is refused for the Config Connector kinds that carry VM metadata. Read them once.",
)
REFUSED_KUBECTL_SORT = (
    RULE,
    "kubectl --sort-by is refused for the Config Connector kinds that carry VM metadata on a field other "
    "than .metadata.name, .metadata.namespace or .metadata.creationTimestamp, since the order "
    "can tell a VM metadata value.",
)
REFUSED_KUBECTL_WAIT = (
    RULE,
    "kubectl wait --for=jsonpath is refused for the Config Connector kinds that carry VM metadata, since "
    "its answer can tell a VM metadata value. Wait for a condition instead.",
)
REFUSED_KUBECTL_VERBOSITY = (
    RULE,
    "kubectl -v, --v and --vmodule are refused for the Config Connector kinds that carry VM metadata, since "
    "a verbose log prints each response whole.",
)
REFUSED_KUBECTL_ARGUMENTS = (
    RULE,
    "kubectl reads of the Config Connector kinds that carry VM metadata are refused when the broker can't "
    "read every flag. Spell each flag out.",
)


class Unreadable(Exception):
    """A reply, or a part of one, this module can't redact."""


class Ambiguous(Exception):
    """Two argument names that the server may read as one field."""


def _canonical(key: str) -> str:
    # Go's encoding/json matches a field name in any case (its folding agrees
    # with casefold on the ASCII letters' look-alikes), and protojson also
    # takes the snake_case name.
    return key.casefold().replace("_", "")


def _arguments(arguments: Any) -> dict[str, Any]:
    """The arguments keyed by canonical name; Ambiguous if two keys collide."""
    if not isinstance(arguments, dict):
        return {}
    canonical: dict[str, Any] = {}
    for key, value in arguments.items():
        if not isinstance(key, str) or not key.isascii():
            raise Ambiguous(repr(key))
        name = _canonical(key)
        if name in canonical:
            raise Ambiguous(name)
        canonical[name] = value
    return canonical


def _call(server_name: str, message: Any) -> tuple[str, dict[str, Any]] | None:
    """The tool and canonical arguments of a gke tools/call this module reads, or None.

    Raises Ambiguous for arguments that name one field twice.
    """
    if server_name != SERVER or not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") not in TOOLS:
        return None
    return params["name"], _arguments(params.get("arguments"))


def _output_format(arguments: dict[str, Any]) -> str | None:
    """The canonical outputFormat, or None if it isn't a string."""
    value = arguments.get("outputformat") or ""
    return value.strip().casefold() if isinstance(value, str) else None


def _custom_columns(arguments: dict[str, Any]) -> bool:
    return arguments.get("customcolumns") not in (None, "")


def reaches_by_arguments(arguments: dict[str, Any]) -> bool:
    """Whether `resourceType` (canonical arguments, `_arguments`) may resolve to one of the kinds.

    The value is judged as a kubectl resource word (`_word_reaches`): each
    comma-separated part, before any ``/name``, is case-folded and matched
    against the word list cut at its first dot, a part in one of the kinds'
    groups reaches unless it names a reviewed other kind of that group, and a
    character outside ASCII reaches. A value that isn't a string reaches them:
    the server's reading of it is unknown.
    """
    value = arguments.get("resourcetype")
    if not isinstance(value, str):
        return True
    return _word_reaches(value)


def names_the_group(body: bytes) -> bool:
    """Whether a reply names one of the kinds' API groups, as a word of its own."""
    return GROUP_WORD.search(body.decode("utf-8", "replace")) is not None


def names_only_other_kinds(arguments: dict[str, Any]) -> bool:
    """Whether `resourceType` names only reviewed other kinds of the groups (`UNCOVERED_WORDS`).

    Each comma-separated part, case-folded and cut before any ``/name``, must
    be exactly one of their words (kind, plural or short name), alone or
    followed by its own group. Anything else, a version in the word among
    them, is False. For such a call an error's text is the API server's not
    found or forbidden message about that kind, so it passes.
    """
    value = arguments.get("resourcetype")
    if not isinstance(value, str) or not value.isascii():
        return False
    parts = _decoded(value).split(",")
    for part in parts:
        word, _, group = part.split("/", 1)[0].strip().partition(".")
        if not word or word in RESOURCE_TYPES:
            return False
        if group:
            if word not in UNCOVERED_WORDS.get(group, frozenset()):
                return False
        elif not any(word in words for words in UNCOVERED_WORDS.values()):
            return False
    return True


def check_call(server_name: str, message: Any) -> tuple[str, str] | None:
    """The refusal for a call that reaches the kinds in a form that can't be redacted."""
    try:
        call = _call(server_name, message)
    except Ambiguous:
        return REFUSED_ARGUMENTS
    if call is None:
        return None
    tool, arguments = call
    if tool == GET_TOOL and _output_format(arguments) not in PARSED_FORMATS | TABLE_FORMATS:
        return REFUSED_FORMAT
    if not reaches_by_arguments(arguments):
        return None
    if tool == DESCRIBE_TOOL:
        return REFUSED_DESCRIBE
    if _custom_columns(arguments):
        return REFUSED_COLUMNS
    return None


def _redact_annotations(obj: dict[str, Any]) -> bool:
    meta = obj.get("metadata")
    annotations = meta.get("annotations") if isinstance(meta, dict) else None
    if annotations is None:
        return False
    if not isinstance(annotations, dict):
        raise Unreadable("metadata.annotations is not a map")
    redacted = False
    for key, value in list(annotations.items()):
        if key == INITIAL_EVENTS_END and value == "true":
            continue
        if key not in SETTING_ANNOTATIONS:
            annotations[key] = REDACTED
            redacted = True
    return redacted


def _redact_value(value: Any, shape: str, at: str) -> bool:
    """Replace the metadata values in `value`, a path's last step, in place; whether any was."""
    if shape == SHAPE_MAP:
        if not isinstance(value, dict):
            raise Unreadable(f"{at} is not a map")
        for key in value:
            value[key] = REDACTED
        return bool(value)
    if shape == SHAPE_PAIRS:
        if not isinstance(value, list):
            raise Unreadable(f"{at} is not a list")
        redacted = False
        for pair in value:
            if not isinstance(pair, dict):
                raise Unreadable(f"an item of {at} is not an object")
            other = set(pair) - {"key", "value"}
            if other:
                raise Unreadable(f"an item of {at} has another field {sorted(other)[0]!r}")
            if "value" in pair:
                pair["value"] = REDACTED
                redacted = True
        return redacted
    if shape == SHAPE_STRINGS:
        if not isinstance(value, list):
            raise Unreadable(f"{at} is not a list")
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise Unreadable(f"an item of {at} is not a string")
            value[index] = REDACTED
        return bool(value)
    if not isinstance(value, str):
        raise Unreadable(f"{at} is not a string")
    return True


def _redact_path(node: dict[str, Any], steps: list[str], shape: str, at: str = "") -> bool:
    """Redact the metadata at `steps` under `node` in place; whether anything was.

    A missing or null step is nothing to redact. A step of the wrong type is
    unreadable. A step ending in EACH_ITEM is each item of a list, a null item
    skipped.
    """
    step, rest = steps[0], steps[1:]
    field = step.removesuffix(EACH_ITEM)
    here = f"{at}.{field}" if at else field
    value = node.get(field)
    if value is None:
        return False
    if not rest:
        replaced = _redact_value(value, shape, here)
        if shape == SHAPE_STRING:
            node[field] = REDACTED
        return replaced
    if step.endswith(EACH_ITEM):
        if not isinstance(value, list):
            raise Unreadable(f"{here} is not a list")
        redacted = False
        for item in value:
            if item is None:
                continue
            if not isinstance(item, dict):
                raise Unreadable(f"an item of {here} is not an object")
            redacted = _redact_path(item, rest, shape, here + EACH_ITEM) or redacted
        return redacted
    if not isinstance(value, dict):
        raise Unreadable(f"{here} is not an object")
    return _redact_path(value, rest, shape, here)


def redact_object(obj: dict[str, Any], paths: tuple[tuple[str, str], ...]) -> None:
    """Redact one object of the kinds in place, at its kind's `paths` (METADATA_KINDS)."""
    redacted = _redact_annotations(obj)
    for path, shape in paths:
        redacted = _redact_path(obj, path.split("."), shape) or redacted
    if redacted:
        meta = obj.setdefault("metadata", {})
        if not isinstance(meta, dict):
            raise Unreadable("metadata is not an object")
        annotations = meta.get("annotations")
        if not isinstance(annotations, dict):
            annotations = meta["annotations"] = {}
        annotations[REDACTED_ANNOTATION] = REDACTED_ANNOTATION_TEXT


def _group_and_kind(obj: dict[str, Any]) -> tuple[str | None, Any]:
    api_version = obj.get("apiVersion")
    group = api_version.split("/", 1)[0] if isinstance(api_version, str) else None
    return group, obj.get("kind")


def redact_document(doc: Any) -> int:
    """Redact every object of the kinds in one parsed document, in place.

    An object of the kinds, their typed lists (each item as the list's kind),
    and a generic List's items are walked. An object of a reviewed other kind
    of the same groups (`UNCOVERED_KIND_NAMES`), or of another group, passes as
    it came. An object of any other kind of these groups is unreadable. Returns
    how many objects of the kinds it read.
    """
    if not isinstance(doc, dict):
        raise Unreadable("the document is not an object")
    group, kind = _group_and_kind(doc)
    entry = METADATA_KINDS.get((group, kind)) if isinstance(group, str) and isinstance(kind, str) else None
    if entry is not None:
        redact_object(doc, entry[1])
        return 1
    if kind == LIST_KIND:
        items = doc.get("items")
        if items is None:
            return 0
        if not isinstance(items, list):
            raise Unreadable("items is not a list")
        return sum(redact_document(item) for item in items)
    list_entry = (
        METADATA_KINDS.get((group, kind.removesuffix(LIST_KIND_SUFFIX)))
        if isinstance(group, str) and isinstance(kind, str) and kind.endswith(LIST_KIND_SUFFIX)
        else None
    )
    if list_entry is None:
        if isinstance(group, str) and group in GROUPS and _kind_word(kind) not in UNCOVERED_KIND_NAMES.get(group, frozenset()):
            # A kind of one of the groups that the review didn't see counts as one of the kinds.
            raise Unreadable(f"unexpected kind {kind!r} in {group!r}")
        return 0
    items = doc.get("items")
    if items is None:
        return 0
    if not isinstance(items, list):
        raise Unreadable("items is not a list")
    # A typed list: each item is the list's kind, whether or not it names its
    # own (an API list's items can leave it out).
    for item in items:
        if not isinstance(item, dict):
            raise Unreadable("a list item is not an object")
        redact_object(item, list_entry[1])
    return len(items)


def _no_duplicates(pairs: list[tuple[Any, Any]]) -> dict[Any, Any]:
    obj: dict[Any, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise Unreadable("a key is repeated")
        obj[key] = value
    return obj


@functools.cache
def _yaml_loader() -> Any:
    import yaml  # lazy: keeps the module importable without pyyaml, as elsewhere in this directory

    # libyaml's parser where pyyaml was built with it: the pure Python one
    # takes seconds on output near the broker's cap. The constructors are the
    # same Python ones either way.
    base = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

    class Loader(base):  # type: ignore[misc,valid-type]
        """SafeLoader that refuses a repeated mapping key, which it would otherwise read last-wins."""

    def mapping(loader: Any, node: Any, deep: bool = False) -> Any:
        loader.flatten_mapping(node)
        return _no_duplicates(
            [(loader.construct_object(k, deep=deep), loader.construct_object(v, deep=deep)) for k, v in node.value]
        )

    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    # A bare `=` resolves to YAML 1.1's value tag, which SafeLoader can't
    # construct; it is the string kubectl printed.
    Loader.add_constructor("tag:yaml.org,2002:value", yaml.SafeLoader.construct_yaml_str)
    # So does a bare `<<` as a value (the merge tag); as a key, flatten_mapping
    # reads it before any constructor runs.
    Loader.add_constructor("tag:yaml.org,2002:merge", yaml.SafeLoader.construct_yaml_str)

    # A plain scalar shaped like a date that isn't one (`2001-99-99`) resolves
    # to the timestamp tag, and `0b_` or `0x_` to the int tag, and SafeLoader
    # can't build either. Each is the string kubectl printed. The float tag
    # resolves only on forms it builds.
    def or_string(construct: Any) -> Any:
        def constructor(loader: Any, node: Any) -> Any:
            try:
                return construct(loader, node)
            except ValueError:
                return yaml.SafeLoader.construct_yaml_str(loader, node)

        return constructor

    Loader.add_constructor("tag:yaml.org,2002:timestamp", or_string(yaml.SafeLoader.construct_yaml_timestamp))
    Loader.add_constructor("tag:yaml.org,2002:int", or_string(yaml.SafeLoader.construct_yaml_int))
    return Loader


def _parsed_documents(output: str, output_format: str) -> list[Any]:
    """The documents of a JSON or YAML output, parsed once; a repeated key is Unreadable."""
    if output_format == "json":
        try:
            return [json.loads(output, object_pairs_hook=_no_duplicates)]
        except ValueError as exc:
            raise Unreadable("the output is not JSON") from exc
    import yaml  # lazy: keeps the module importable without pyyaml, as elsewhere in this directory

    try:
        return [doc for doc in yaml.load_all(output, Loader=_yaml_loader()) if doc is not None]  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as exc:
        raise Unreadable("the output is not YAML") from exc


def _redact_parsed(output: str, output_format: str, named: bool = False) -> str:
    """`output` with each document's values redacted, or `output` itself when
    none needed it. With `named`, a document that names no kind and
    apiVersion is Unreadable: kubectl names both on every document it prints,
    and one that names neither (YAML cut inside a list's items, which sort
    before its kind) can't be judged.
    """
    if NO_RESOURCES.match(output.strip()):
        return output
    docs = _parsed_documents(output, output_format)
    if named:
        for doc in docs:
            if not (isinstance(doc, dict) and isinstance(doc.get("kind"), str) and isinstance(doc.get("apiVersion"), str)):
                raise Unreadable("a document that names no kind")
    if not sum(redact_document(doc) for doc in docs):
        return output
    if output_format == "json":
        return json.dumps(docs[0], indent=4)
    import yaml  # lazy: keeps the module importable without pyyaml, as elsewhere in this directory

    return yaml.dump_all(docs, Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), sort_keys=False)


def _cells_under(row: str, header: str) -> bool:
    """Whether each of a table row's cells sits under one of the header's columns."""
    if OTHER_WHITESPACE.search(row):
        return False
    starts = [cell.start() for cell in TABLE_CELL.finditer(header)]
    ends = {start: following - len("  ") for start, following in zip(starts, starts[1:])}
    for cell in TABLE_CELL.finditer(row):
        # Every column judged here holds one word (a name, an age, a
        # condition, a label value); only a header such as STATUS AGE has two.
        if " " in cell.group() or cell.start() not in starts:
            return False
        if cell.start() in ends and cell.end() > ends[cell.start()]:
            return False
    return True


def _columns_in_place(columns: list[str], label_columns: tuple[frozenset[str], ...]) -> bool:
    """Whether a header is the namespace (optional) and name, then printer
    columns, each at most once, then exactly one column per `label_columns`
    entry in that order, each one of the headers its entry allows."""
    index = 1 if columns[:1] == [NAMESPACE_COLUMN] else 0
    if columns[index:index + 1] != [NAME_COLUMN]:
        return False
    index += 1
    seen: set[str] = set()
    while index < len(columns) and columns[index] in PRINTER_COLUMNS - seen:
        seen.add(columns[index])
        index += 1
    rest = columns[index:]
    return len(rest) == len(label_columns) and all(column in allowed for column, allowed in zip(rest, label_columns))


def check_table(output: str, label_columns: tuple[frozenset[str], ...] = ()) -> None:
    """Refuse a table with a section of the kinds whose columns aren't in
    place (`_columns_in_place`): TABLE_COLUMNS, then the label columns kubectl
    added (`label_columns`, one entry per column, in order). A header is
    judged by position, so a label column can't stand in for a printer
    column the CRD adds later.

    Sections are separated by blank lines. A section passes as it came only
    when every row names another kind (`kind/name`, as the server writes rows
    when it lists more than one type); any other section's header is judged,
    and each of its rows must have its cells under the header's columns.
    """
    for section in re.split(r"\n\s*\n", output.strip("\n")):
        lines = [line for line in section.split("\n") if line.strip()]
        if not lines or (len(lines) == 1 and NO_RESOURCES.match(lines[0].strip())):
            continue
        # Under all namespaces the first column is the namespace, and the
        # kind/name word is the second.
        word = 1 if COLUMN_GAP.split(lines[0].strip())[0].strip() == NAMESPACE_COLUMN else 0
        rows = [(line.split() + ["", ""])[word] for line in lines[1:]]
        if rows and all(_row_names_another_kind(row) for row in rows):
            continue
        columns = [column.strip() for column in COLUMN_GAP.split(lines[0].strip())]
        if not _columns_in_place(columns, label_columns):
            raise Unreadable(f"unexpected table columns {columns!r}")
        # The printer starts each cell where its column's header starts and
        # pads every column but the last to its widest cell, so a cell that
        # starts anywhere else, runs up to the next column, or holds more than
        # one word, has no header to judge it by. An empty cell is simply absent. Whitespace other than
        # spaces would move cells, so it is refused too.
        if any(not _cells_under(line, lines[0]) for line in lines[1:]):
            raise Unreadable("a table row has a cell outside the columns")


def _redact_response(
    tool: str, response: Any, output_format: str, by_arguments: bool, custom_columns: bool, other_kinds: bool,
) -> Any:
    """One carrier's response document, redacted.

    `by_arguments` is whether the call's resourceType reaches the kinds;
    when it doesn't, the reply only names their group, and a describe or a
    table is judged by the narrower test the module docstring gives.
    `other_kinds` (`names_only_other_kinds`) passes the errors as they came.
    """
    if not isinstance(response, dict):
        raise Unreadable("the response is not an object")
    for key in set(response) - RESPONSE_KEYS[tool]:
        del response[key]
    errors = response.get("errors")
    if errors is not None and not other_kinds:
        if not isinstance(errors, list):
            raise Unreadable("errors is not a list")
        response["errors"] = [
            {"code": error.get("code"), "message": WITHHELD_ERROR} if isinstance(error, dict)
            else {"message": WITHHELD_ERROR}
            for error in errors
        ]
    if tool == DESCRIBE_TOOL:
        description = response.get("description")
        if description in (None, ""):
            return response
        if not isinstance(description, str):
            raise Unreadable("description is not a string")
        if by_arguments or DESCRIBED_KIND.search(description):
            raise Unreadable("describe output can't be redacted")
        return response
    output = response.get("output")
    if output in (None, ""):
        return response
    if not isinstance(output, str):
        raise Unreadable("output is not a string")
    if output_format in PARSED_FORMATS:
        response["output"] = _redact_parsed(output, output_format, named=True)
    elif output_format in TABLE_FORMATS:
        if by_arguments:
            check_table(output)
        elif custom_columns:
            raise Unreadable("a custom-columns table can't be judged")
    else:
        raise Unreadable(f"unexpected output format {output_format!r}")
    return response


def redact_reply(server_name: str, message: Any, body: bytes) -> tuple[bytes, bool] | None:
    """A gke k8s-resource reply with the rule applied, and whether the call reached the kinds.

    Returns the body unchanged for a call this module doesn't read or that
    doesn't reach the kinds. None means the reply can't be redacted and
    the relay refuses it. Both carriers are redacted and written back in the
    form they came in: ``content[].text`` holding the response as a JSON
    document, and ``structuredContent``. An error result (``isError``) has its
    text withheld.
    """
    try:
        call = _call(server_name, message)
    except Ambiguous:
        return None
    if call is None:
        return body, False
    tool, arguments = call
    by_arguments = reaches_by_arguments(arguments)
    if not (by_arguments or names_the_group(body)):
        return body, False
    other_kinds = not by_arguments and names_only_other_kinds(arguments)
    custom_columns = _custom_columns(arguments)
    output_format = _output_format(arguments)
    if output_format is None:
        return None
    try:
        reply = json.loads(body, object_pairs_hook=_no_duplicates)
        if not isinstance(reply, dict):
            raise Unreadable("the reply is not one JSON-RPC message")
        for key in set(reply) - REPLY_KEYS:
            del reply[key]
        if "error" in reply:
            # The server's own error: its code alone, since its message or
            # data can quote the object, unless the call names only other kinds.
            if not other_kinds:
                error = reply["error"]
                reply["error"] = {
                    "code": error.get("code") if isinstance(error, dict) else None, "message": WITHHELD_ERROR,
                }
            reply.pop("result", None)
            return json.dumps(reply).encode(), True
        result = reply.get("result")
        if not isinstance(result, dict):
            raise Unreadable("result is not an object")
        for key in set(result) - RESULT_KEYS:
            del result[key]
        content = result.get("content") or []
        if not isinstance(content, list):
            raise Unreadable("content is not a list")
        for entry in content:
            if not isinstance(entry, dict) or entry.get("type") != "text":
                raise Unreadable("a content entry is not text")
            if result.get("isError"):
                if not other_kinds:
                    entry.clear()
                    entry.update(type="text", text=WITHHELD_ERROR)
                continue
            text = entry.get("text", "")
            if not isinstance(text, str):
                raise Unreadable("a text entry is not a string")
            document = json.loads(text, object_pairs_hook=_no_duplicates)
            entry.clear()
            entry.update(type="text", text=json.dumps(
                _redact_response(tool, document, output_format, by_arguments, custom_columns, other_kinds),
            ))
        if "structuredContent" in result:
            if result.get("isError"):
                if not other_kinds:
                    result["structuredContent"] = {"errors": [{"message": WITHHELD_ERROR}]}
            else:
                result["structuredContent"] = _redact_response(
                    tool, result["structuredContent"], output_format, by_arguments, custom_columns, other_kinds,
                )
        if not content and "structuredContent" not in result:
            raise Unreadable("the reply has neither carrier")
    except Exception:  # noqa: BLE001 - every failure is the one answer, a refusal
        # Unreadable, a parse error, a repeated key, or input nested too deep.
        return None
    return json.dumps(reply).encode(), True


# ---------------------------------------------------------------------------
# kubectl, as the broker runs it for a /v1/exec caller (a profile worker with
# no kube-proxy, or any role whose kubectl goes to the broker). The broker's
# kubectl runs read verbs alone (command_policy.KUBECTL_READ_VERBS); of those,
# get, describe and wait print an object. The same rule applies to them.



class KubectlFlags:
    """The flags of a kubectl get, describe or wait argv this module reads.

    The argv is walked as pflag walks it: a value-taking flag written without
    `=` takes the next token as its value, whatever it looks like, and `--`
    ends the flags. A flag this doesn't know, a second output format, or a
    value-taking flag with no value makes the argv unreadable.
    """

    def __init__(self, argv: list[str]) -> None:
        import command_policy  # lazy: keeps the MCP half importable on its own

        self.output = ""
        self.template = False
        self.watch = False
        self.sort_keys: list[str] = []
        self.for_values: list[str] = []
        self.raw = False
        self.no_headers = False
        self.show_kind = False
        self.show_labels = False
        self.label_columns: list[str] = []
        self.verbose = False
        self.help = False
        # The words left once the flags and their values are taken out, the
        # --raw paths, and whether a file or kustomize directory names the objects.
        self.positional: list[str] = []
        self.raw_paths: list[str] = []
        self.files = False
        # Indexes in the argv of the --no-headers flags (not of a value spelled so).
        self.no_headers_at: list[int] = []
        # Index in the argv of the `--` that ends the flags, not of a flag's
        # value spelled so; None when nothing ends them.
        self.end_of_flags_at: int | None = None
        self._outputs = 0
        tokens = command_policy.kubectl_canonical_flag_names(argv)
        index = 1
        while index < len(tokens):
            token = tokens[index]
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            if token == KUBECTL_END_OF_FLAGS:
                self.end_of_flags_at = index
                self.positional.extend(tokens[index + 1:])
                break
            took = False
            if token.startswith("--"):
                took = self._long(token, following, index)
            elif token.startswith("-") and len(token) > 1:
                took = self._shorthands(token[1:], following)
            else:
                self.positional.append(token)
            index += 2 if took else 1

    def _long(self, token: str, following: str | None, index: int) -> bool:
        """Read one long flag; whether it took the next token as its value."""
        name, separator, value = token.partition("=")
        if name in KUBECTL_VERBOSITY_FLAGS:
            self.verbose = True
            return not separator and following is not None
        if name in KUBECTL_READ_FLAGS or name in KUBECTL_VALUE_FLAGS:
            if not separator:
                if following is None:
                    raise Unreadable(f"{name} has no value")
                value = following
            if name in KUBECTL_READ_FLAGS:
                self._value(name, value)
            elif name in KUBECTL_SOURCE_FLAGS:
                self.files = True
            return not separator
        if name == KUBECTL_HELP_FLAG:
            self.help = self._boolean(name, separator, value)
            return False
        if name in KUBECTL_BOOLEAN_FLAGS:
            self._boolean(name, separator, value)
            return False
        if name not in KUBECTL_BOOLEAN_READ_FLAGS:
            raise Unreadable(f"unknown flag {name}")
        on = self._boolean(name, separator, value)
        if name in KUBECTL_WATCH_FLAGS:
            # Any spelling, even `=false`: no read of the kinds needs one.
            self.watch = True
        elif name == KUBECTL_NO_HEADERS_FLAG:
            self.no_headers = on
            self.no_headers_at.append(index)
        elif name == KUBECTL_SHOW_KIND_FLAG:
            self.show_kind = on
        else:
            self.show_labels = on
        return False

    @staticmethod
    def _boolean(name: str, separator: str, value: str) -> bool:
        if not separator or value in TRUE_WORDS:
            return True
        if value in FALSE_WORDS:
            return False
        raise Unreadable(f"{name} takes true or false")

    def _shorthands(self, cluster: str, following: str | None) -> bool:
        """Read one cluster of shorthands; whether it took the next token as a value."""
        for position, letter in enumerate(cluster):
            if letter in KUBECTL_BOOLEAN_SHORTHANDS:
                if letter == KUBECTL_WATCH_SHORTHAND:
                    self.watch = True
                elif letter == KUBECTL_HELP_SHORTHAND:
                    self.help = True
                continue
            if "-" + letter in KUBECTL_VERBOSITY_FLAGS:
                self.verbose = True
                return position + 1 == len(cluster) and following is not None
            if letter not in KUBECTL_VALUE_SHORTHANDS:
                raise Unreadable(f"unknown shorthand -{letter}")
            rest = cluster[position + 1:]
            took = False
            if rest.startswith("="):
                value = rest[1:]
            elif rest:
                value = rest
            elif following is None:
                raise Unreadable(f"-{letter} has no value")
            else:
                value, took = following, True
            for name, shorthand in KUBECTL_READ_FLAGS.items():
                if shorthand == letter:
                    self._value(name, value)
            if letter in KUBECTL_SOURCE_SHORTHANDS:
                self.files = True
            return took
        return False

    def _value(self, name: str, value: str) -> None:
        if name == "--output":
            # pflag keeps the last one; two are refused rather than judged.
            self._outputs += 1
            if self._outputs > 1:
                raise Unreadable("more than one output format")
            self.output = value
        elif name == "--label-columns":
            self.label_columns.extend(part.strip() for part in value.split(","))
        elif name == KUBECTL_TEMPLATE_FLAG:
            self.template = True
        elif name == KUBECTL_SORT_FLAG:
            self.sort_keys.append(value)
        elif name == KUBECTL_FOR_FLAG:
            self.for_values.append(value)
        else:
            self.raw = True
            self.raw_paths.append(value)

    @property
    def output_format(self) -> str:
        return self.output.strip().casefold()

    def label_headers(self) -> tuple[frozenset[str], ...]:
        """The headers kubectl may print for each -L column, in order (the key,
        or its last segment, upper case), then LABELS for --show-labels."""
        headers = [
            frozenset({column.rsplit("/", 1)[-1].upper(), column.upper()})
            for column in self.label_columns if column
        ]
        if self.show_labels:
            headers.append(frozenset({KUBECTL_LABELS_COLUMN}))
        return tuple(headers)


def _kubectl_verb(argv: list[str]) -> str | None:
    """The verb of a kubectl argv when it is one of KUBECTL_OBJECT_VERBS, else None."""
    if not argv or argv[0] != KUBECTL:
        return None
    import command_policy  # lazy: keeps the MCP half importable on its own

    verb, _ = command_policy._kubectl_verb_and_flag(argv)  # noqa: SLF001 - the gate's own reading of the verb
    if not verb or verb[0] not in KUBECTL_OBJECT_VERBS:
        return None
    return verb[0]


def _decoded(token: str) -> str:
    import urllib.parse

    return urllib.parse.unquote(token).casefold()


# A word in one of the groups (`resource.group`, `resource.version.group`, or
# a --raw path's resource) reaches the kinds unless it names one of
# UNCOVERED_KINDS in that group (REACH_BY_GROUP_ALONE False), so another kind
# of the group, such as compute's ComputeNetwork, reads as before, and a word
# the review didn't see counts as one of the kinds. True would count every word
# in one of the groups.
REACH_BY_GROUP_ALONE = False
UNCOVERED_WORDS = {
    group: frozenset(
        word.casefold() for kind, resource, short_names in kinds for word in (kind, resource, *short_names)
    )
    for group, kinds in UNCOVERED_KINDS.items()
}
# The kinds of UNCOVERED_KINDS by name, for a document's `kind`.
UNCOVERED_KIND_NAMES = {group: frozenset(kind for kind, _, _ in kinds) for group, kinds in UNCOVERED_KINDS.items()}
API_PATH_PREFIX = "apis"
# The --raw paths whose output is the API's JSON.
RAW_API_PATH_PREFIXES = ("/api/", "/apis/")


def _kind_word(kind: Any) -> Any:
    """A document's kind, or its items' kind for a typed list."""
    return kind.removesuffix(LIST_KIND_SUFFIX) if isinstance(kind, str) and kind != LIST_KIND_SUFFIX else kind
NAMESPACES_SEGMENT = "namespaces"
DOT_SEGMENTS = frozenset({".", ".."})


def _raw_resource(path: str, group: str) -> str | None:
    """The resource segment of a decoded --raw path in `group`, or None if it names none.

    `/apis/<group>/<version>/<resource>...` or
    `/apis/<group>/<version>/namespaces/<namespace>/<resource>...`.
    """
    segments = [segment for segment in path.split("?", 1)[0].split("/") if segment]
    if DOT_SEGMENTS.intersection(segments):
        # kubectl cleans the path before it sends it, so what a dot segment
        # names isn't what is read.
        return None
    for index in range(len(segments) - 1):
        if segments[index] == API_PATH_PREFIX and segments[index + 1] == group:
            rest = segments[index + 3:]
            if rest[:1] == [NAMESPACES_SEGMENT]:
                rest = rest[2:]
            return rest[0] if rest else None
    return None


def names_a_kind_by_group(decoded: str) -> bool:
    """Whether a decoded, case-folded word or --raw path in one of the groups may
    read one of the kinds: unless REACH_BY_GROUP_ALONE, when what it names is
    not one of that group's UNCOVERED_KINDS. A path whose resource can't be
    told (discovery, a path this doesn't read) reaches.
    """
    for match in GROUP_WORD.finditer(decoded):
        if REACH_BY_GROUP_ALONE:
            return True
        group = match.group(0)
        if decoded.startswith("/"):
            word = _raw_resource(decoded, group)
        else:
            word = decoded.split("/", 1)[0].split(".", 1)[0]
        if not word or word not in UNCOVERED_WORDS.get(group, frozenset()):
            return True
    return False


def _word_reaches(token: str) -> bool:
    """Whether one resource-type word or --raw path may read one of the kinds."""
    if not token.isascii():
        return True
    decoded = _decoded(token)
    if decoded.startswith("/"):
        return names_a_kind_by_group(decoded)
    for part in decoded.split(","):
        part = part.strip()
        # Stripped after the cut too: `containerclusters /c` names the type.
        if names_a_kind_by_group(part) or part.split("/", 1)[0].strip().split(".", 1)[0] in RESOURCE_TYPES:
            return True
    return False


def kubectl_reaches(argv: list[str]) -> bool:
    """Whether a kubectl argv may read one of the kinds.

    The words the flag walk leaves (`KubectlFlags.positional`) are read as
    resource types, as `reaches_by_arguments` reads `resourceType`, and each
    --raw path by its resource (`names_a_kind_by_group`). A flag's value isn't
    a resource type. A read from a file or kustomize directory reaches, since
    the broker can't see which kinds it names, and so does an argv whose flags
    can't be read, every token of it then read as a word.
    """
    try:
        flags = KubectlFlags(argv)
    except Unreadable:
        return any(_word_reaches(token) for token in argv[1:] if not token.startswith("-"))
    if flags.files:
        return True
    # A --raw value that isn't a path from the root (`x:/apis/...`) reaches:
    # its resource can't be told.
    if any(not _decoded(path).startswith("/") for path in flags.raw_paths):
        return True
    return any(_word_reaches(token) for token in flags.positional + flags.raw_paths)


def kubectl_refusal(argv: list[str]) -> tuple[str, str] | None:
    """The refusal for a kubectl read of the kinds in a form that can't be redacted, or None."""
    verb = _kubectl_verb(argv)
    if verb is None or not kubectl_reaches(argv):
        return None
    try:
        flags = KubectlFlags(argv)
    except Unreadable:
        return REFUSED_KUBECTL_DESCRIBE if verb == KUBECTL_DESCRIBE else REFUSED_KUBECTL_ARGUMENTS
    if flags.help:
        # kubectl prints its usage and reads nothing.
        return None
    if verb == KUBECTL_DESCRIBE:
        return REFUSED_KUBECTL_DESCRIBE
    if flags.verbose:
        return REFUSED_KUBECTL_VERBOSITY
    if flags.watch:
        return REFUSED_KUBECTL_WATCH
    if flags.template or flags.output_format not in KUBECTL_FORMATS[verb]:
        return REFUSED_KUBECTL_FORMAT
    if any(key.strip() not in KUBECTL_SORT_KEYS for key in flags.sort_keys):
        return REFUSED_KUBECTL_SORT
    if any(value.strip().casefold().startswith(KUBECTL_FOR_JSONPATH) for value in flags.for_values):
        return REFUSED_KUBECTL_WAIT
    return None


def _kubectl_table(argv: list[str]) -> KubectlFlags | None:
    """The flags of a get the broker reads as a table, or None."""
    if _kubectl_verb(argv) != KUBECTL_GET or not kubectl_reaches(argv):
        return None
    try:
        flags = KubectlFlags(argv)
    except Unreadable:
        return None
    if flags.help or flags.verbose or flags.raw or flags.output_format not in KUBECTL_TABLE_FORMATS:
        return None
    return flags


def kubectl_argv(argv: list[str]) -> tuple[list[str], bool]:
    """The argv the broker runs for a table read of the kinds, and
    whether the caller asked for no header.

    The read runs with each row's kind (``--show-kind``) and its header (no
    ``--no-headers``), so `kubectl_redact_output` can tell the rows of the two
    kinds and judge their columns; it drops the header after when the caller
    asked. Applied before task confinement, so a profile task's confined argv
    is the one that runs. Any other argv as it came, and False.
    """
    flags = _kubectl_table(argv)
    if flags is None:
        return argv, False
    dropped = set(flags.no_headers_at)
    kept = [token for index, token in enumerate(argv) if index not in dropped]
    # Before the `--` that ends the flags, not one that is a flag's value
    # (`-L --`), which would make `--show-kind` that flag's value.
    end_at = flags.end_of_flags_at
    end = len(kept) if end_at is None else end_at - sum(index < end_at for index in dropped)
    return kept[:end] + [KUBECTL_SHOW_KIND_FLAG] + kept[end:], flags.no_headers


def _json_documents(output: str) -> list[str]:
    """The JSON documents in `output`, printed one after another.

    `kubectl wait -o json` prints each object it waited for on its own, with no
    List around them, and `kubectl get --watch -o json` each object (or, with
    `--output-watch-events`, each event) as it comes.
    """
    decoder = json.JSONDecoder()
    documents: list[str] = []
    index = 0
    while True:
        while index < len(output) and output[index].isspace():
            index += 1
        if index == len(output):
            return documents
        try:
            _, end = decoder.raw_decode(output, index)
        except ValueError as exc:
            raise Unreadable("the output is not JSON") from exc
        documents.append(output[index:end])
        index = end


def _row_names_another_kind(row: str) -> bool:
    """Whether a table row's `kind/name` word names a kind other than these:
    not one of their words, and not a kind of their groups that the record
    doesn't list as another kind (`names_a_kind_by_group`)."""
    if "/" not in row:
        return False
    kind = row.casefold().split("/", 1)[0]
    return kind.split(".", 1)[0] not in ROW_WORDS and not names_a_kind_by_group(kind)


def _without_headers(output: str) -> str:
    sections = re.split(r"(\n\s*\n)", output)
    return "".join(
        part if index % 2 else part.split("\n", 1)[1] if "\n" in part else ""
        for index, part in enumerate(sections)
    )


def _parsed_output_names_the_group(argv: list[str], verb: str, stdout: str) -> bool:
    """Whether a get or wait the argv doesn't show to reach the kinds printed
    JSON or YAML that names one of their groups. Such output is redacted as a
    reaching read's is: the word lists are one Config Connector release's, and
    a name they don't know (a short name a later release adds) still prints
    each object's apiVersion. A --raw read counts only for a path under the
    API (`/api/`, `/apis/`): another raw endpoint, such as the API server's
    `/metrics`, prints text that names the groups in its labels. An argv
    whose flags can't be read counts when the output names a group."""
    if verb not in (KUBECTL_GET, KUBECTL_WAIT) or GROUP_WORD.search(stdout) is None:
        return False
    try:
        flags = KubectlFlags(argv)
    except Unreadable:
        return True
    if flags.raw:
        # A value that doesn't start with `/` (a scheme, a host) counts too.
        return any(not _decoded(path).startswith("/") or _decoded(path).startswith(RAW_API_PATH_PREFIXES)
                   for path in flags.raw_paths)
    return flags.output_format in PARSED_FORMATS


def kubectl_redact_output(
    argv: list[str], stdout: str, cut: bool, drop_headers: bool = False,
) -> tuple[str, str | None]:
    """A kubectl read's stdout with the rule applied, and what was done.

    `argv` is the argv that ran, after `kubectl_argv`; `drop_headers` is the
    second value `kubectl_argv` returned. The second value is
    None for a read that doesn't reach the kinds and printed no JSON or YAML
    that names their groups (`_parsed_output_names_the_group`; stdout as it came),
    "kept" when nothing needed redacting, "redacted", or "withheld" when the
    output can't be read (cut short, unparseable, or a table section of the
    kinds with a column this doesn't know).
    """
    verb = _kubectl_verb(argv)
    if verb in (None, KUBECTL_DESCRIBE) or not stdout:
        return stdout, None
    reaches = kubectl_reaches(argv)
    if not reaches and not _parsed_output_names_the_group(argv, verb, stdout):
        return stdout, None
    try:
        if cut:
            raise Unreadable("the output was cut short")
        flags = KubectlFlags(argv)
        if flags.help:
            return stdout, "kept"
        if flags.verbose:
            raise Unreadable("a verbose read")
        output_format = "json" if flags.raw else flags.output_format
        # `wait` prints each object it waited for on its own, and a watch
        # (refused when the argv reaches the kinds) prints each object or event
        # as it comes: JSON documents one after another, each read on its own.
        # An event (--output-watch-events) names no kind, so it is withheld.
        if output_format == "json" and (verb == KUBECTL_WAIT or flags.watch):
            documents = _json_documents(stdout)
            redacted_documents = [_redact_parsed(document, output_format, named=True) for document in documents]
            if all(after is before for after, before in zip(redacted_documents, documents)):
                return stdout, "kept"
            return "\n".join(redacted_documents) + "\n", "redacted"
        if output_format in PARSED_FORMATS:
            redacted = _redact_parsed(stdout, output_format, named=True)
            return redacted, "kept" if redacted is stdout else "redacted"
        if verb == KUBECTL_GET and output_format in KUBECTL_TABLE_FORMATS:
            check_table(stdout, flags.label_headers())
            return (_without_headers(stdout) if drop_headers or flags.no_headers else stdout), "kept"
        if output_format == "name" or (verb == KUBECTL_WAIT and output_format == ""):
            return stdout, "kept"
        raise Unreadable(f"unexpected output format {output_format!r}")
    except Exception:  # noqa: BLE001 - every failure is the one answer, the output withheld
        return (WITHHELD_KUBECTL_OUTPUT if reaches else WITHHELD_KUBECTL_GROUP_OUTPUT), "withheld"
