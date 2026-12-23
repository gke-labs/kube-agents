/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// sizingTier is one of the three preset rows spec.deployment.sizingProfile
// selects for the credential-proxy container, the agent-api-auth sidecar and
// the shell container. Ordered: a higher tier compares greater, which lets
// resolveSizingTier promote and demote across tiers under the auto profile.
type sizingTier int

const (
	sizingTierSmall sizingTier = iota
	sizingTierMedium
	sizingTierFleet
)

const (
	// The spec.deployment.sizingProfile values. small is also what an absent
	// field means, so an install that predates the field renders as it did.
	sizingProfileSmall  = "small"
	sizingProfileMedium = "medium"
	sizingProfileFleet  = "fleet"
	sizingProfileAuto   = "auto"

	// The cluster counts at which the auto profile earns a tier, read off
	// the larger of status.usage.clustersRegistered and clustersMonitored.
	// A fleet of ten clusters outgrows the small broker's two-command memory
	// budget, and at twenty-five the event watcher's informers outgrow a 4Gi
	// sidecar. Below the first the tier stays small.
	sizingMediumClusterThreshold int64 = 10
	sizingFleetClusterThreshold  int64 = 25

	// Multi-axis proactive floor thresholds (docs/site/src/content/docs/deploy/fleet-sizing.md
	// plus measured node-pool and PR-volume ceilings). Under sizingProfile=auto the
	// proactive floor is the highest tier earned by any observed dimension.
	sizingMediumFleetNodesThreshold       int64 = 1000
	sizingFleetFleetNodesThreshold        int64 = 15000
	sizingMediumFleetNodePoolsThreshold   int64 = 100
	sizingFleetFleetNodePoolsThreshold    int64 = 500
	sizingMediumFleetControllersThreshold int64 = 500
	sizingFleetFleetControllersThreshold  int64 = 3000
	sizingMediumFleetPodsThreshold        int64 = 5000
	sizingFleetFleetPodsThreshold         int64 = 30000
	sizingMediumMaxClusterPodsThreshold   int64 = 2500
	sizingFleetMaxClusterPodsThreshold    int64 = 7500
	sizingMediumRemediationsOpenThreshold int64 = 25
	sizingFleetRemediationsOpenThreshold  int64 = 100

	// sizingFloorRetainPct is the retain band of the fleet-shape floor: once
	// the install runs at a tier, a reading keeps that tier in the floor until
	// it falls below this percentage of the tier's threshold. The floor steps
	// the tier up on one reading at the threshold, and the step down waits for
	// the idle soak and the cooldown, so without the band a reading that
	// hovers at a threshold would move the tier, and restart the proxy, the
	// gateway and the shell, each way. 80 leaves a fifth of the threshold
	// between the step up and the release.
	sizingFloorRetainPct int64 = 80

	// Autopilot request rows for agent-api-auth and shell-sandbox on medium and
	// fleet tiers (4 GiB/vCPU, inside Autopilot's 1..6.5 GiB/vCPU band and
	// <= the tier's limits). Without bursting, Autopilot clamps limits down to
	// requests, so keeping the small row's 384Mi / 512Mi requests would leave
	// both containers with zero additional memory on medium and fleet.
	agentAPIAuthMediumAutopilotCPURequest    = "500m"
	agentAPIAuthMediumAutopilotMemoryRequest = "2Gi"
	agentAPIAuthFleetAutopilotCPURequest     = "1"
	agentAPIAuthFleetAutopilotMemoryRequest  = "4Gi"
	shellSandboxMediumAutopilotCPURequest    = "500m"
	shellSandboxMediumAutopilotMemoryRequest = "2Gi"
	shellSandboxFleetAutopilotCPURequest     = "1"
	shellSandboxFleetAutopilotMemoryRequest  = "4Gi"

	// The medium row. The broker gets 1 CPU and 4Gi of requests, 2 CPU and
	// 4Gi of limits; the Autopilot CPU request stays at the small row's 2
	// CPU, because Autopilot without bursting runs the pod at its requests
	// and a step up that lowered the broker's CPU there would be a step down.
	// The memory limit sizes the broker's child memory budget
	// (credentialProxyAdmittedRequests): 4Gi admits 22 requests in memory, so
	// under sizingProfile=auto medium raises the slot cap from 8 to 12 with
	// 1792 MiB headroom (fixed medium keeps 8 to leave existing upgrades
	// unchanged). The sidecar's memory limit doubles to 4Gi for the event
	// watcher's informers; its requests, CPU limit and ephemeral-storage
	// limit keep the small row's figures, and the shell keeps the small row
	// entirely. On GKE Autopilot the sidecar and the shell take the
	// requests of the Autopilot constants above.
	credentialProxyMediumCPURequest            = "1"
	credentialProxyMediumMemoryRequest         = "4Gi"
	credentialProxyMediumAutopilotCPURequest   = "2"
	credentialProxyMediumCPULimit              = "2"
	credentialProxyMediumMemoryLimit           = "4Gi"
	credentialProxyMediumMaxConcurrentCommands = "12"
	agentAPIAuthMediumMemoryLimit              = "4Gi"

	// The fleet row. The broker gets 4 CPU and 8Gi of requests on both
	// cluster types (2 GiB per vCPU, inside the band Autopilot admits
	// unchanged), 8 CPU and 8Gi of limits, under sizingProfile=auto raises
	// the slot cap to 16 (45 admitted in 8Gi via
	// credentialProxyAdmittedRequests, leaving 5184 MiB headroom; fixed fleet
	// keeps 8), and keeps the 8Gi ephemeral-storage limit, which already
	// holds its two emptyDir caps and is the most Autopilot admits per pod
	// with headroom. The sidecar's memory limit goes to 8Gi and the shell's
	// to 4Gi, for the fan-out of a fleet sweep; every other figure keeps the
	// small row's, except their requests on GKE Autopilot (the Autopilot
	// constants above).
	credentialProxyFleetCPURequest            = "4"
	credentialProxyFleetMemoryRequest         = "8Gi"
	credentialProxyFleetCPULimit              = "8"
	credentialProxyFleetMemoryLimit           = "8Gi"
	credentialProxyFleetEphemeralStorageLimit = "8Gi"
	credentialProxyFleetMaxConcurrentCommands = "16"
	agentAPIAuthFleetMemoryLimit              = "8Gi"
	shellSandboxFleetMemoryLimit              = "4Gi"

	// The condition reporting that the auto profile earned a higher tier
	// than the namespace's admission has room for: a ResourceQuota short of
	// the step (sizingCappedByQuotaReason), or a LimitRange whose bound the
	// earned row crosses (sizingCappedByLimitRangeReason). Written only in that state, on the
	// ReplicasLimited pattern, by resolveSizingTier alone; the Ready and
	// Degraded writers carry it through as they read it. The message names
	// the quota and the dimension, or the LimitRange, the bound and the
	// container, because the person reading `kubectl describe` decides
	// between raising the object and naming a tier. It carries no
	// quantities: the status write and the Warning event are gated on the
	// message, and the quota's free figure moves with every pod the
	// namespace admits, so a figure in the message would write status and
	// record a Warning on every session pod a busy install runs. The figures
	// go in the event and the log line, recorded when the message changes.
	sizingCappedByQuotaConditionType = "SizingCappedByQuota"
	sizingCappedByQuotaReason        = "ResourceQuotaShort"
	sizingCappedByLimitRangeReason   = "LimitRangeShort"
	sizingCappedByCapacityReason     = "SurgeUnschedulable"
	sizingSurgePendingTimeout        = 2 * time.Minute
	sizingCountPodsResource          = corev1.ResourceName("count/pods")
	// sizingCappedByQuotaMessageFormat takes the tier earned, the quota's
	// name, the quota key, the running tier the refused step was measured
	// from, and the tier that stays: the running tier again when every step
	// was refused, the admitted candidate when a lower step was taken, so
	// the figures the event and the log carry beside it (the refused step's
	// free and need) belong to the step the message names.
	sizingCappedByQuotaMessageFormat = "spec.deployment.sizingProfile is auto and the fleet shape earns the %s tier, " +
		"but ResourceQuota %s has no room on %s for the step up from %s; the %s tier stays until the quota is raised " +
		"or sizingProfile names the tier, which the operator applies without this check"
	sizingCappedByUtilizationQuotaMessageFormat = "spec.deployment.sizingProfile is auto and sustained utilization requires the %s tier, " +
		"but ResourceQuota %s has no room on %s for the step from %s; the %s tier stays until the quota is raised " +
		"or sizingProfile names the tier, which the operator applies without this check"
	sizingCappedByLimitRangeMessageFormat = "spec.deployment.sizingProfile is auto and the fleet shape earns the %s tier, " +
		"but LimitRange %s sets a per-%s %s on %s that the %s crosses at the step up from %s; " +
		"the %s tier stays until the LimitRange admits the row or sizingProfile names the tier, " +
		"which the operator applies without this check"
	sizingCappedByUtilizationLimitRangeMessageFormat = "spec.deployment.sizingProfile is auto and sustained utilization requires the %s tier, " +
		"but LimitRange %s sets a per-%s %s on %s that the %s crosses at the step from %s; " +
		"the %s tier stays until the LimitRange admits the row or sizingProfile names the tier, " +
		"which the operator applies without this check"
	sizingSurgeStalledMessageFormat = "spec.deployment.sizingProfile is auto and surge pod %s for %s while transitioning to the %s tier stayed Pending (%s); " +
		"the active %s tier stays until cluster capacity accommodates the surge or sizingProfile names the tier"
	sizingUpgradeCappedByQuotaMessageFormat = "Autopilot %s tier raises agent-api-auth and shell-sandbox requests on upgrade, " +
		"but ResourceQuota %s has no room on %s; previous requests stay until the quota is raised"
	sizingUpgradeCappedByLimitRangeMessageFormat = "Autopilot %s tier raises agent-api-auth and shell-sandbox requests on upgrade, " +
		"but LimitRange %s sets a per-%s %s on %s that the %s crosses; previous requests stay until the LimitRange admits the row"
	// The two item scopes the step-up check reads, as the LimitRange spec's
	// type field names them in lower case, and what each is read against:
	// a Container item against the sized container, a Pod item against the
	// pod the sized container runs in.
	sizingLimitRangeScopeContainer         = "container"
	sizingLimitRangeScopePod               = "pod"
	sizingLimitRangeContainerSubjectFormat = "%s container"
	sizingLimitRangePodSubjectFormat       = "%s container's pod"
	// sizingLimitRangeRatioFigureFormat prints the limit-to-request ratio a
	// render carries, for the event and the log.
	sizingLimitRangeRatioFigureFormat = "%.3g"
	// sizingStepRefusedMessageFormat is the SizingCappedByQuota message the
	// back-out writes (sizingRefusedStep): a pod of the latched tier that
	// admission refused on a ResourceQuota for a key the step up to that
	// tier moved, whether the quota check admitted the step and the
	// namespace admitted another pod between the measurement and the
	// Recreate, or an explicit profile set the tier before auto did. It
	// takes the workload whose pod was refused, the tier stepped back from,
	// the quota admission named, admission's own message, and the tier that
	// stays. Admission's message is part of the condition because it is one
	// of the two things that tell one refusal from the next (the other is
	// the figure it asked for, sizingRefusalIsTheSteps): the pod name it
	// carries is the ReplicaSet's, so the same refusal read again on a
	// later pass is not stepped back from twice, and a refusal of the lower
	// row's pod, a new ReplicaSet's, is.
	sizingStepRefusedMessageFormat = "spec.deployment.sizingProfile is auto and admission refused the pod %s recreates at the %s tier, " +
		"ResourceQuota %s having no room for it (%s); " +
		"the %s tier stays until the quota is raised or sizingProfile names the tier, which the operator applies without this check"
	// resourceQuotaExceededPhrase opens the quota admission plugin's refusal
	// ("exceeded quota: <name>, requested: <key>=<quantity>,..., used: ...,
	// limited: ..."), the name running to the next
	// resourceQuotaExceededNameEnd; the requested list, the keys the pod
	// crossed with the quantities the pod asked for on them, runs from
	// resourceQuotaRequestedPhrase to resourceQuotaUsedPhrase, its pairs
	// separated by resourceQuotaListSeparator and each key from its quantity
	// by resourceQuotaPairSeparator.
	resourceQuotaExceededPhrase  = "exceeded quota: "
	resourceQuotaExceededNameEnd = ","
	resourceQuotaRequestedPhrase = "requested: "
	resourceQuotaUsedPhrase      = ", used: "
	resourceQuotaListSeparator   = ","
	resourceQuotaPairSeparator   = "="
	// sizingStepBackHoldInterval is how long after a step back
	// (sizingRefusedStep) the gate measures no step up, so that a namespace
	// whose slack sits near a step's size, with pods landing in the
	// broker's drain window, cycles between two rows at most once per
	// interval rather than on every pass the lower row settles. The record
	// is the operator's own (steppedBackAt), kept the way the pruned-field
	// echo is: a restart forgets it and measures on the next settled pass,
	// at worst one cycle early. The steady-state requeue is capped at what
	// is left of the interval while the hold stands (sizingStepBackRequeue),
	// so the step is measured when the hold ends rather than at the next
	// event.
	sizingStepBackHoldInterval = 10 * time.Minute
	// sizingCappedByQuotaEventFormat is the Warning event's text: the
	// condition message, then the figures as they stood when it was written.
	// It takes the message, the cluster count, the free quantity, the quota
	// key and the quantity the step adds.
	sizingCappedByQuotaEventFormat = "%s (at %d clusters: %s of %s free, the step adds %s)"
	// sizingCappedByLimitRangeEventFormat is the LimitRange cap's Warning
	// event: the message, the cluster count, the bound, its quantity and the
	// container's figure at the refused row.
	sizingCappedByLimitRangeEventFormat = "%s (at %d clusters: the %s is %s, the row's figure %s)"
	// sizingLimitRangeMax, sizingLimitRangeMin and sizingLimitRangeRatio
	// name the three bounds of a LimitRange item the step-up check reads, as
	// the LimitRange spec spells them.
	sizingLimitRangeMax   = "max"
	sizingLimitRangeMin   = "min"
	sizingLimitRangeRatio = "maxLimitRequestRatio"
	// sizingTierChangedReason is the Normal event a tier change records, and
	// sizingCappedByQuotaEventReason and sizingCappedByLimitRangeEventReason
	// the Warning the first capped pass records.
	sizingTierChangedReason             = "SizingTierChanged"
	sizingCappedByQuotaEventReason      = "SizingCappedByQuota"
	sizingCappedByLimitRangeEventReason = "SizingCappedByLimitRange"
	sizingTierChangedMessageFormat      = "sizing tier %s -> %s (spec.deployment.sizingProfile %s)"

	// The three sized workloads the step-up check reads back: the gateway
	// workload (a Deployment, or a StatefulSet under useStatefulSet) named
	// with this suffix carries the agent-api-auth sidecar, the credential
	// proxy Deployment (credentialProxyName) the broker, and the shell
	// StatefulSet (shellSandboxName) the shell container
	// (shellSandboxContainerName).
	gatewayWorkloadNameSuffix = "-gateway"

	// How the hold names the workload it waits on, in the log line the pass
	// that measures no step writes (sizingTierUnsettledWorkload).
	sizingUnsettledDeploymentFormat  = "Deployment/%s"
	sizingUnsettledStatefulSetFormat = "StatefulSet/%s"

	// The generateName suffix of the Pod sizingAdmittedPriorityClass asks
	// admission about, after the proxy Deployment's name; the Pod is a dry
	// run and never exists, the name is what an audit log shows.
	sizingDryRunPodSuffix = "-sizing-dry-run-"

	// The annotation GKE Autopilot's admission writes on a workload whose
	// resources it changed, on the Deployment's or StatefulSet's own metadata
	// and not on its pod template or its pods: a JSON record with the
	// containers' requests and limits as they came in (input) and as it left
	// them (output). It is the one record of what the operator wrote before
	// the rewrite, and the clamp readings below (autopilotClampedLimits) take
	// the clamp from it and from nothing else; a workload without it is read
	// as written. The readers take a pod template, so a caller hands them the
	// template with the workload's record (sizingTemplateWithWorkloadRecord).
	autopilotResourceAdjustmentAnnotation = "autopilot.gke.io/resource-adjustment"
)

// autopilotAdjustment is the autopilotResourceAdjustmentAnnotation record:
// each side lists the pod template's containers and init containers by name
// with the requests and limits they carried on that side, a key absent where
// nothing was set. Keys this operator does not read (modified, and any the
// record grows) are ignored.
type autopilotAdjustment struct {
	Input  autopilotAdjustmentSide `json:"input"`
	Output autopilotAdjustmentSide `json:"output"`
}

type autopilotAdjustmentSide struct {
	Containers     []autopilotAdjustedContainer `json:"containers"`
	InitContainers []autopilotAdjustedContainer `json:"initContainers"`
}

type autopilotAdjustedContainer struct {
	Name     string              `json:"name"`
	Requests corev1.ResourceList `json:"requests"`
	Limits   corev1.ResourceList `json:"limits"`
}

// sizingSettledRequests and sizingSettledLimits are the resource names the
// settled check (sizedContainerCarries) compares on a sized container's
// template: the figures the tier rows move. The proxy's ephemeral-storage is
// a limit alone in its row, so it is read on that side only; no row sets an
// ephemeral-storage request (the broker's render adds one equal to the limit,
// withEphemeralStorageRequest).
//
// sizingClampSignalLimits are the names whose lowered limit shows that the
// cluster's admission sets limits to requests (sizingRunningLimitsClamped).
// Ephemeral-storage is not one: Autopilot holds that limit at its request
// with Pod bursting too.
var (
	sizingSettledRequests   = []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory}
	sizingSettledLimits     = []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory, corev1.ResourceEphemeralStorage}
	sizingClampSignalLimits = []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory}
)

// sizingShortfall is one ResourceQuota dimension without room for a step up:
// the quota, the key, what was free and what the step adds. The condition
// message is built from the quota and the key alone (see
// sizingCappedByQuotaMessageFormat); the figures reach the event and the log.
type sizingShortfall struct {
	quota string
	key   corev1.ResourceName
	free  resource.Quantity
	need  resource.Quantity
}

// sizingBound is one LimitRange bound a candidate tier's render crosses: the
// LimitRange, the item's scope (sizingLimitRangeScopeContainer or Pod), the
// bound (sizingLimitRangeMax, Min or Ratio), the resource name, the sized
// container, the bound's quantity and the figure the render carries against
// it (a quantity, or a ratio printed with sizingLimitRangeRatioFigureFormat).
// As with sizingShortfall, the condition message is built from the names
// alone; the quantities reach the event and the log.
type sizingBound struct {
	limitRange string
	scope      string
	bound      string
	key        corev1.ResourceName
	container  string
	quantity   resource.Quantity
	figure     string
}

// subject is what the condition message says crosses the bound: the sized
// container for a Container item, its pod for a Pod item.
func (b *sizingBound) subject() string {
	if b.scope == sizingLimitRangeScopePod {
		return fmt.Sprintf(sizingLimitRangePodSubjectFormat, b.container)
	}
	return fmt.Sprintf(sizingLimitRangeContainerSubjectFormat, b.container)
}

// sizingRefusal is a sized Deployment whose pod admission refused on a
// ResourceQuota, read off its ReplicaFailure condition
// (sizingRefusedStep): the workload (kind and name), the quota the message
// names, and the message as the condition carries it.
type sizingRefusal struct {
	workload     string
	quota        string
	message      string
	rollbackTier sizingTier
}

// sizingCap is the SizingCappedByQuota condition's content: the reason
// (sizingCappedByQuotaReason or sizingCappedByLimitRangeReason) and the
// message. The zero value is the condition absent.
type sizingCap struct {
	reason  string
	message string
}

// sizedRender is one of the three sized containers with its resources as the
// reconciler renders them at a tier (renderedSizedContainersAt).
type sizedRender struct {
	container string
	resources corev1.ResourceRequirements
}

// sizingQuotaDimensions are the compute/ephemeral ResourceQuota hard keys
// the step check reads, each with the container resource it counts and the
// side of the step it is compared with. The bare names count requests, as the
// API server reads them. `pods` and `count/pods` are read alongside these by
// sizingQuotaReadsAStep and sizingQuotaShortfall for credential-proxy's
// active-standby surge pod; storage and other `count/*` keys are not moved by
// a tier change and are not read.
var sizingQuotaDimensions = []struct {
	key      corev1.ResourceName
	resource corev1.ResourceName
	limits   bool
}{
	{corev1.ResourceCPU, corev1.ResourceCPU, false},
	{corev1.ResourceRequestsCPU, corev1.ResourceCPU, false},
	{corev1.ResourceLimitsCPU, corev1.ResourceCPU, true},
	{corev1.ResourceMemory, corev1.ResourceMemory, false},
	{corev1.ResourceRequestsMemory, corev1.ResourceMemory, false},
	{corev1.ResourceLimitsMemory, corev1.ResourceMemory, true},
	{corev1.ResourceEphemeralStorage, corev1.ResourceEphemeralStorage, false},
	{corev1.ResourceRequestsEphemeralStorage, corev1.ResourceEphemeralStorage, false},
	{corev1.ResourceLimitsEphemeralStorage, corev1.ResourceEphemeralStorage, true},
}

// String is the tier's name as spec.deployment.sizingProfile and
// status.effectiveSizingTier spell it.
func (t sizingTier) String() string {
	switch t {
	case sizingTierMedium:
		return sizingProfileMedium
	case sizingTierFleet:
		return sizingProfileFleet
	default:
		return sizingProfileSmall
	}
}

// parseSizingTier reads a tier name; false for anything that is not one of
// the three, auto and "" included.
func parseSizingTier(name string) (sizingTier, bool) {
	switch name {
	case sizingProfileSmall:
		return sizingTierSmall, true
	case sizingProfileMedium:
		return sizingTierMedium, true
	case sizingProfileFleet:
		return sizingTierFleet, true
	default:
		return sizingTierSmall, false
	}
}

// sizingProfileOf is spec.deployment.sizingProfile, with an absent block or
// field read as small.
func sizingProfileOf(deployment *agentv1alpha1.DeploymentSpec) string {
	if deployment == nil || deployment.SizingProfile == "" {
		return sizingProfileSmall
	}
	return deployment.SizingProfile
}

// specSizingTier is the tier the spec alone fixes: an explicit profile's
// tier, and small under auto, where the tier is whatever the latch has
// reached (renderedSizingTier). resolveSizingTier starts from it; an
// override is validated, at admission and at render, against the rendered
// tier, since the webhook reads the status the latch is kept in.
func specSizingTier(deployment *agentv1alpha1.DeploymentSpec) sizingTier {
	tier, _ := parseSizingTier(sizingProfileOf(deployment))
	return tier
}

// renderedSizingTier is the tier the builders render: an explicit profile's,
// or under auto the latched status.effectiveSizingTier, small before the
// first pass wrote one. resolveSizingTier writes the status before any builder
// reads this, so the render and the status agree within a pass; a golden
// fixture carries the status it wants rendered.
func renderedSizingTier(agent *agentv1alpha1.PlatformAgent) sizingTier {
	if agent == nil {
		return sizingTierSmall
	}
	if sizingProfileOf(agent.Spec.Deployment) != sizingProfileAuto {
		return specSizingTier(agent.Spec.Deployment)
	}
	tier, _ := parseSizingTier(agent.Status.EffectiveSizingTier)
	return tier
}

// sizingTierForClusterCount is the tier the auto profile earns at a cluster
// count.
func sizingTierForClusterCount(count int64) sizingTier {
	switch {
	case count >= sizingFleetClusterThreshold:
		return sizingTierFleet
	case count >= sizingMediumClusterThreshold:
		return sizingTierMedium
	default:
		return sizingTierSmall
	}
}

// observedClusterCount is the larger of status.usage.clustersRegistered and
// clustersMonitored, false when the operator has no current reading of either
// (before the first poll, while the event watcher is disabled, after two
// polls that read no gateway replica). Monitored cannot exceed registered on
// one poll, but the two are written from one reading each and the larger is
// the one a fleet is sized for.
func observedClusterCount(agent *agentv1alpha1.PlatformAgent) (int64, bool) {
	usage := agent.Status.Usage
	if usage.ClustersRegistered == nil && usage.ClustersMonitored == nil {
		return 0, false
	}
	var count int64
	if usage.ClustersRegistered != nil {
		count = *usage.ClustersRegistered
	}
	if usage.ClustersMonitored != nil {
		count = max(count, *usage.ClustersMonitored)
	}
	return count, true
}

// sizingTierForMetric returns the tier earned by a single metric value against
// its medium and fleet thresholds.
func sizingTierForMetric(value, mediumThreshold, fleetThreshold int64) sizingTier {
	switch {
	case value >= fleetThreshold:
		return sizingTierFleet
	case value >= mediumThreshold:
		return sizingTierMedium
	default:
		return sizingTierSmall
	}
}

// sizingRetainThreshold is the smallest reading that keeps a tier whose
// threshold is threshold in the floor: sizingFloorRetainPct of it, rounded up.
func sizingRetainThreshold(threshold int64) int64 {
	return (threshold*sizingFloorRetainPct + sizingPercentScale - 1) / sizingPercentScale
}

// sizingTierRetainedForMetric returns the highest tier, no higher than
// running, that a single metric value keeps in the floor through the retain
// band (sizingFloorRetainPct). It never returns a tier above running, so the
// band holds a tier the install already runs at and earns none.
func sizingTierRetainedForMetric(value, mediumThreshold, fleetThreshold int64, running sizingTier) sizingTier {
	switch {
	case running >= sizingTierFleet && value >= sizingRetainThreshold(fleetThreshold):
		return sizingTierFleet
	case running >= sizingTierMedium && value >= sizingRetainThreshold(mediumThreshold):
		return sizingTierMedium
	default:
		return sizingTierSmall
	}
}

// observedSizingFloor returns the highest proactive tier earned across all
// live fleet dimensions in status.usage (clusters, nodes, node pools,
// controllers, pods, largest single-cluster pods, and currently open
// remediation PRs), and whether at least one dimension has a reading.
// Lifetime cumulative counters (such as proposalsAuthored) are intentionally
// excluded so quiet installs can step back down.
//
// running is the tier the install runs at. Each dimension but the cluster
// count also keeps, through the retain band, the tiers up to running that its
// reading is still inside (sizingTierRetainedForMetric). The band reads the
// running tier, which is in status.effectiveSizingTier, so it holds across an
// operator restart; it does not record which dimension earned the tier, so any
// dimension inside the band holds it. The cluster count keeps its thresholds
// as they are.
func observedSizingFloor(agent *agentv1alpha1.PlatformAgent, running sizingTier) (sizingTier, bool) {
	floor := sizingTierSmall
	known := false
	if count, ok := observedClusterCount(agent); ok {
		known = true
		floor = max(floor, sizingTierForClusterCount(count))
	}
	usage := agent.Status.Usage
	check := func(p *int64, med, flt int64) {
		if p == nil {
			return
		}
		known = true
		floor = max(floor, sizingTierForMetric(*p, med, flt), sizingTierRetainedForMetric(*p, med, flt, running))
	}
	check(usage.FleetNodes, sizingMediumFleetNodesThreshold, sizingFleetFleetNodesThreshold)
	check(usage.FleetNodePools, sizingMediumFleetNodePoolsThreshold, sizingFleetFleetNodePoolsThreshold)
	check(usage.FleetControllers, sizingMediumFleetControllersThreshold, sizingFleetFleetControllersThreshold)
	check(usage.FleetPods, sizingMediumFleetPodsThreshold, sizingFleetFleetPodsThreshold)
	check(usage.FleetMaxClusterPods, sizingMediumMaxClusterPodsThreshold, sizingFleetMaxClusterPodsThreshold)
	check(usage.RemediationsOpen, sizingMediumRemediationsOpenThreshold, sizingFleetRemediationsOpenThreshold)
	return floor, known
}

// credentialProxyTierResources is the credential-proxy container's row before
// the CR's override: the small row is the operator's defaults, with the
// Autopilot requests when autopilot is true. Fresh maps on every call, because
// the resolver writes the override into them.
func credentialProxyTierResources(tier sizingTier, autopilot bool) corev1.ResourceRequirements {
	cpuRequest, memoryRequest := credentialProxyCPURequest, credentialProxyMemoryRequest
	cpuLimit, memoryLimit, ephemeralLimit := credentialProxyCPULimit, credentialProxyMemoryLimit, credentialProxyEphemeralStorageLimit
	switch tier {
	case sizingTierMedium:
		cpuRequest, memoryRequest = credentialProxyMediumCPURequest, credentialProxyMediumMemoryRequest
		cpuLimit, memoryLimit = credentialProxyMediumCPULimit, credentialProxyMediumMemoryLimit
		if autopilot {
			cpuRequest = credentialProxyMediumAutopilotCPURequest
		}
	case sizingTierFleet:
		cpuRequest, memoryRequest = credentialProxyFleetCPURequest, credentialProxyFleetMemoryRequest
		cpuLimit, memoryLimit, ephemeralLimit = credentialProxyFleetCPULimit, credentialProxyFleetMemoryLimit, credentialProxyFleetEphemeralStorageLimit
	default:
		if autopilot {
			cpuRequest, memoryRequest = credentialProxyAutopilotCPURequest, credentialProxyAutopilotMemoryRequest
		}
	}
	return corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(cpuRequest),
			corev1.ResourceMemory: resource.MustParse(memoryRequest),
		},
		Limits: corev1.ResourceList{
			corev1.ResourceCPU:              resource.MustParse(cpuLimit),
			corev1.ResourceMemory:           resource.MustParse(memoryLimit),
			corev1.ResourceEphemeralStorage: resource.MustParse(ephemeralLimit),
		},
	}
}

func credentialProxyTierMaxConcurrentCommands(tier sizingTier) string {
	switch tier {
	case sizingTierMedium:
		return credentialProxyMediumMaxConcurrentCommands
	case sizingTierFleet:
		return credentialProxyFleetMaxConcurrentCommands
	default:
		return credentialProxyMaxConcurrentCommands
	}
}

// credentialProxySlotCapForAgent returns the rendered broker command-slot cap.
// Fixed/default profiles keep credentialProxyMaxConcurrentCommands ("8") so
// existing medium/fleet upgrades keep identical runtime concurrency; opt-in
// sizingProfile=auto scales 8/12/16 across tiers.
func credentialProxySlotCapForAgent(agent *agentv1alpha1.PlatformAgent, tier sizingTier) string {
	if agent == nil || sizingProfileOf(agent.Spec.Deployment) != sizingProfileAuto {
		return credentialProxyMaxConcurrentCommands
	}
	return credentialProxyTierMaxConcurrentCommands(tier)
}

func credentialProxySlotCapIntForAgent(agent *agentv1alpha1.PlatformAgent, tier sizingTier) int64 {
	v, _ := strconv.ParseInt(credentialProxySlotCapForAgent(agent, tier), 10, 64)
	return v
}

// agentAPIAuthTierResources is the agent-api-auth sidecar's row before the
// CR's override on Standard clusters.
func agentAPIAuthTierResources(tier sizingTier) corev1.ResourceRequirements {
	return agentAPIAuthTierResourcesFor(tier, false)
}

// agentAPIAuthTierResourcesFor is the agent-api-auth sidecar's row before the
// CR's override. On GKE Autopilot, medium and fleet raise CPU and memory
// requests alongside limits so non-bursting Autopilot does not clamp the
// sidecar back to 384Mi.
func agentAPIAuthTierResourcesFor(tier sizingTier, autopilot bool) corev1.ResourceRequirements {
	cpuRequest, memoryRequest := agentAPIAuthCPURequest, agentAPIAuthMemoryRequest
	memoryLimit := agentAPIAuthMemoryLimit
	switch tier {
	case sizingTierMedium:
		memoryLimit = agentAPIAuthMediumMemoryLimit
		if autopilot {
			cpuRequest, memoryRequest = agentAPIAuthMediumAutopilotCPURequest, agentAPIAuthMediumAutopilotMemoryRequest
		}
	case sizingTierFleet:
		memoryLimit = agentAPIAuthFleetMemoryLimit
		if autopilot {
			cpuRequest, memoryRequest = agentAPIAuthFleetAutopilotCPURequest, agentAPIAuthFleetAutopilotMemoryRequest
		}
	}
	return corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(cpuRequest),
			corev1.ResourceMemory: resource.MustParse(memoryRequest),
		},
		Limits: corev1.ResourceList{
			corev1.ResourceCPU:              resource.MustParse(agentAPIAuthCPULimit),
			corev1.ResourceMemory:           resource.MustParse(memoryLimit),
			corev1.ResourceEphemeralStorage: resource.MustParse(agentAPIAuthEphemeralStorageLimit),
		},
	}
}

// shellSandboxTierResources is the shell container's row before the CR's
// override on Standard clusters.
func shellSandboxTierResources(tier sizingTier) corev1.ResourceRequirements {
	return shellSandboxTierResourcesFor(tier, false)
}

// shellSandboxTierResourcesFor is the shell container's row before the CR's
// override. On GKE Autopilot, medium and fleet raise CPU and memory requests so
// non-bursting Autopilot does not clamp the shell back to 512Mi.
func shellSandboxTierResourcesFor(tier sizingTier, autopilot bool) corev1.ResourceRequirements {
	cpuRequest, memoryRequest := shellSandboxCPURequest, shellSandboxMemoryRequest
	memoryLimit := shellSandboxMemoryLimit
	switch tier {
	case sizingTierMedium:
		if autopilot {
			cpuRequest, memoryRequest = shellSandboxMediumAutopilotCPURequest, shellSandboxMediumAutopilotMemoryRequest
		}
	case sizingTierFleet:
		memoryLimit = shellSandboxFleetMemoryLimit
		if autopilot {
			cpuRequest, memoryRequest = shellSandboxFleetAutopilotCPURequest, shellSandboxFleetAutopilotMemoryRequest
		}
	}
	return corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(cpuRequest),
			corev1.ResourceMemory: resource.MustParse(memoryRequest),
		},
		Limits: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(shellSandboxCPULimit),
			corev1.ResourceMemory: resource.MustParse(memoryLimit),
		},
	}
}

// sizingStep is what a step from one tier to another adds, per resource name,
// on the requests side and on the limits side: the rendered changes across the
// three containers a profile sizes, each side as the reconciler renders that
// tier (the CR's override where the tier admits it, the row where it does
// not). The gateway Deployment (Recreate) and shell StatefulSet (ordered
// RollingUpdate) charge their container deltas (after - before), whereas
// credential-proxy rolls with active-standby RollingUpdate (maxSurge: 1,
// maxUnavailable: 0) and charges the full replacement surge pod plus one pod
// slot while both replicas coexist before drain.
type sizingStep struct {
	requests  corev1.ResourceList
	limits    corev1.ResourceList
	surgePods int64
}

// The step's limits side is read through a clamped flag: whether the
// cluster's admission lowers every container's limit to its request, as GKE
// Autopilot's does without Pod bursting. It is a property of the cluster, not
// of a container or a name: the pods a step recreates are all clamped the
// same way, so a limits.* quota is charged the request on every name, and the
// step's limits side is the requests side's movement rather than the rows'
// limits movement (the sidecar's 2Gi to 8Gi memory limit over a 384Mi request
// moves the quota by nothing; the broker's 2 to 8 CPU limit over a 2 to 4 CPU
// request moves it by 2, though its medium row's equal 2/2 pair would not
// show the clamp on its own). It is read once per measuring pass off
// Autopilot's own record on the running workloads (sizingRunningLimitsClamped),
// and false, the rows' limits as written, wherever that record shows no
// clamp: a Standard cluster, and Autopilot with bursting, where limits
// survive.

// renderedCredentialProxyResourcesAt is the credential-proxy container as
// reconcileCredentialProxy renders it at tier: the CR's override merged over
// the row when the tier's validator admits it, and the bare row when it
// refuses it, because the reconciler strips a refused override and renders
// the row (credentialProxyResourcesRefusal, read at the rendered tier). The
// step between two tiers reads each side through this rather than through the
// resolver alone: an override the lower row refuses and the higher row admits
// (a 3 CPU request against the small row's 2 CPU limit and the fleet row's 8)
// moves the pod from the row to the override, and a step that merged it on
// both sides would count that move as zero and consult no quota for it. The
// validator is the one the reconciler reads, so the two agree on every
// refusal; the stripped render is the resolver on a nil override, the row.
func renderedCredentialProxyResourcesAt(deployment *agentv1alpha1.DeploymentSpec, autopilot bool, tier sizingTier) corev1.ResourceRequirements {
	if errs, _ := validateCredentialProxyResourcesAt(deployment, tier, credentialProxyResourcesPath); len(errs) > 0 {
		return credentialProxyTierResources(tier, autopilot)
	}
	return resolveCredentialProxyResourcesFor(deployment, autopilot, tier)
}

// renderedAgentAPIAuthResourcesAt is the agent-api-auth sidecar as
// reconcileWorkload renders it at tier, on renderedCredentialProxyResourcesAt's
// rule.
func renderedAgentAPIAuthResourcesAt(deployment *agentv1alpha1.DeploymentSpec, autopilot bool, tier sizingTier) corev1.ResourceRequirements {
	if errs, _ := validateAgentAPIAuthResourcesAt(deployment, tier, agentAPIAuthResourcesPath); len(errs) > 0 {
		return agentAPIAuthTierResourcesFor(tier, autopilot)
	}
	return resolveAgentAPIAuthResourcesFor(deployment, autopilot, tier)
}

// renderedShellSandboxResourcesAt is the shell container as
// reconcileShellSandbox renders it at tier, on
// renderedCredentialProxyResourcesAt's rule.
func renderedShellSandboxResourcesAt(agent *agentv1alpha1.PlatformAgent, autopilot bool, tier sizingTier) corev1.ResourceRequirements {
	if errs, _ := validateShellSandboxResourcesAt(agent, tier, shellSandboxResourcesPath); len(errs) > 0 {
		return shellSandboxTierResourcesFor(tier, autopilot)
	}
	return resolveShellSandboxResourcesFor(agent, autopilot, tier)
}

// sizingStepBetween is the sizingStep from tier from to tier to for agent,
// each side as the reconciler renders that tier, the limits side read through
// clamped (sizingRunningLimitsClamped). Because credential-proxy rolls with
// active-standby RollingUpdate (maxSurge: 1, maxUnavailable: 0), its tier step
// charges the full replacement surge pod (old + new coexist before drain) plus
// one pod slot, whereas gateway and shell charge their container deltas.
func sizingStepBetween(agent *agentv1alpha1.PlatformAgent, autopilot bool, clamped bool, from, to sizingTier) sizingStep {
	before, after := renderedSizedContainersAt(agent, autopilot, from), renderedSizedContainersAt(agent, autopilot, to)
	step := sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
	for i := range before {
		if before[i].container == credentialProxyContainerName {
			addSurgeStep(&step, before[i].resources, after[i].resources, clamped, from != to)
			continue
		}
		addRenderStep(&step, before[i].resources, after[i].resources, clamped)
	}
	return step
}

// sizingStepSurgeOnly computes only the transient surge headroom required to
// spin up credential-proxy at tier to while from is still active (used when
// stepping down so concurrent gateway/shell reductions do not offset surge needs).
func sizingStepSurgeOnly(agent *agentv1alpha1.PlatformAgent, autopilot bool, clamped bool, from, to sizingTier) sizingStep {
	before, after := renderedSizedContainersAt(agent, autopilot, from), renderedSizedContainersAt(agent, autopilot, to)
	step := sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
	for i := range before {
		if before[i].container == credentialProxyContainerName {
			addSurgeStep(&step, before[i].resources, after[i].resources, clamped, from != to)
			break
		}
	}
	return step
}

// sizedContainerStepBetween computes the sizing step of one named container:
// active-standby surge accounting on credential-proxy when canSurge is true, or
// Recreate container deltas (0 surge pods) on step-up and an empty step on
// step-down (to < from) when canSurge is false.
func sizedContainerStepBetween(agent *agentv1alpha1.PlatformAgent, autopilot bool, clamped bool, canSurge bool, name string, from, to sizingTier) sizingStep {
	if !canSurge && to < from {
		return sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
	}
	before, after := renderedSizedContainersAt(agent, autopilot, from), renderedSizedContainersAt(agent, autopilot, to)
	step := sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
	for i := range before {
		if before[i].container == name {
			if canSurge && name == credentialProxyContainerName {
				addSurgeStep(&step, before[i].resources, after[i].resources, clamped, from != to)
			} else {
				addRenderStep(&step, before[i].resources, after[i].resources, clamped)
			}
		}
	}
	return step
}

// sizingStepSum is the room two steps need when the namespace must admit
// both: the positive entries of each side added, and the surge pods added. A
// negative entry is left out, so a reduction in one step cannot offset the
// other's increase: the two do not land in one admission.
func sizingStepSum(a, b sizingStep) sizingStep {
	sum := sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}, surgePods: a.surgePods + b.surgePods}
	for _, step := range []sizingStep{a, b} {
		addResourcePositive(sum.requests, step.requests)
		addResourcePositive(sum.limits, step.limits)
	}
	return sum
}

func addResourcePositive(total, add corev1.ResourceList) {
	for _, name := range sortedResourceNames(add) {
		quantity := add[name]
		if quantity.Sign() <= 0 {
			continue
		}
		sum := total[name]
		sum.Add(quantity)
		total[name] = sum
	}
}

// addSurgeStep charges the full replacement surge pod when either its
// resources change or a tier transition changes CREDENTIAL_PROXY_MAX_CONCURRENT_COMMANDS
// (which changes the pod template hash and still triggers a RollingUpdate surge).
func addSurgeStep(step *sizingStep, before, after corev1.ResourceRequirements, clamped bool, templateChanged bool) {
	fromReq, toReq := effectiveRequests(before), effectiveRequests(after)
	fromLim := clampedLimits(before.Limits, fromReq, clamped)
	toLim := clampedLimits(after.Limits, toReq, clamped)
	if !templateChanged && equality.Semantic.DeepEqual(fromReq, toReq) && equality.Semantic.DeepEqual(fromLim, toLim) {
		return
	}
	addResourceFull(step.requests, toReq)
	addResourceFull(step.limits, toLim)
	step.surgePods = 1
}

func addResourceFull(total, add corev1.ResourceList) {
	for _, name := range sortedResourceNames(add) {
		sum := total[name]
		sum.Add(add[name])
		total[name] = sum
	}
}

// addRenderStep adds to step what one container's render moves from before
// to after: the requests as admission accounts them (effectiveRequests) and
// the limits through clamped.
func addRenderStep(step *sizingStep, before, after corev1.ResourceRequirements, clamped bool) {
	fromRequests, toRequests := effectiveRequests(before), effectiveRequests(after)
	addResourceDelta(step.requests, fromRequests, toRequests)
	addResourceDelta(step.limits,
		clampedLimits(before.Limits, fromRequests, clamped),
		clampedLimits(after.Limits, toRequests, clamped))
}

// renderedSizedContainersAt is the three sized containers as the reconciler
// renders them at tier, in one order: the broker, the sidecar, the shell.
func renderedSizedContainersAt(agent *agentv1alpha1.PlatformAgent, autopilot bool, tier sizingTier) []sizedRender {
	deployment := agent.Spec.Deployment
	return []sizedRender{
		{credentialProxyContainerName, renderedCredentialProxyResourcesAt(deployment, autopilot, tier)},
		{agentAPIAuthContainerName, renderedAgentAPIAuthResourcesAt(deployment, autopilot, tier)},
		{shellSandboxContainerName, renderedShellSandboxResourcesAt(agent, autopilot, tier)},
	}
}

// clampedLimits is limits with every name replaced by its figure in requests
// when clamped, the limit Autopilot's admission sets on each name without
// bursting; limits as given otherwise.
func clampedLimits(limits, requests corev1.ResourceList, clamped bool) corev1.ResourceList {
	if !clamped {
		return limits
	}
	out := corev1.ResourceList{}
	for name, quantity := range limits {
		if request, ok := requests[name]; ok {
			quantity = request
		}
		out[name] = quantity.DeepCopy()
	}
	return out
}

// effectiveRequests is a container's requests as the API server accounts
// them against a quota: a name with a limit and no request takes the limit,
// the proxy's ephemeral-storage among them.
func effectiveRequests(rr corev1.ResourceRequirements) corev1.ResourceList {
	requests := corev1.ResourceList{}
	for name, quantity := range rr.Requests {
		requests[name] = quantity.DeepCopy()
	}
	for name, quantity := range rr.Limits {
		if _, set := requests[name]; !set {
			requests[name] = quantity.DeepCopy()
		}
	}
	return requests
}

// addResourceDelta adds to - from, per name, into total. A name present on
// one side only counts as zero on the other.
func addResourceDelta(total, from, to corev1.ResourceList) {
	for _, name := range sortedResourceNames(to) {
		delta := to[name].DeepCopy()
		if before, ok := from[name]; ok {
			delta.Sub(before)
		}
		sum := total[name]
		sum.Add(delta)
		total[name] = sum
	}
	for _, name := range sortedResourceNames(from) {
		if _, ok := to[name]; ok {
			continue
		}
		sum := total[name]
		sum.Sub(from[name])
		total[name] = sum
	}
}

// sizingScopeSelectsThePods reports whether one scope requirement of a
// ResourceQuota selects the three sized pods, as the quota admission plugin
// evaluates it against a pod. Every scope but PriorityClass has a fixed
// answer, because the three pods have one shape: a request on every sized
// container, so never BestEffort; no activeDeadlineSeconds, so never
// Terminating; no cross-namespace affinity term; and VolumeAttributesClass
// tracks claims, never a pod's cpu or memory. PriorityClass is read against
// classes, the priorityClassName admission gives the pod a step recreates
// (sizingAdmittedPriorityClass): the controller sets none, but the API
// server's Priority admission fills in the cluster's globalDefault
// PriorityClass when one exists, and the quota plugin, which runs after it,
// matches the scope against the filled-in name, so a fixed answer would skip
// a quota scoped `In` that default, which binds the pods, and read a
// `DoesNotExist` one, which does not. The requirement selects the pods when
// it selects any class in the set. resolveSizingTier measures no step while
// admission has given no answer (sizingQuotaPriorityClasses), so an empty set
// reaches this only from a caller that did not ask; it is read as selecting
// the pods, as is a scope this operator does not know: the side that holds
// the tier rather than promotes past a quota that binds.
func sizingScopeSelectsThePods(req corev1.ScopedResourceSelectorRequirement, classes []string) bool {
	switch req.ScopeName {
	case corev1.ResourceQuotaScopeNotTerminating, corev1.ResourceQuotaScopeNotBestEffort:
		return true
	case corev1.ResourceQuotaScopeTerminating, corev1.ResourceQuotaScopeBestEffort,
		corev1.ResourceQuotaScopeCrossNamespacePodAffinity, corev1.ResourceQuotaScopeVolumeAttributesClass:
		return false
	case corev1.ResourceQuotaScopePriorityClass:
		if len(classes) == 0 {
			return true
		}
		return slices.ContainsFunc(classes, func(class string) bool { return priorityClassRequirementSelects(req, class) })
	default:
		return true
	}
}

// priorityClassRequirementSelects evaluates a PriorityClass scope requirement
// against one pod's priorityClassName the way the quota admission plugin
// does: a pod with no class has no PriorityClass label to match, so In and
// Exists miss it and NotIn and DoesNotExist match it; a pod with one matches
// In and NotIn on the value and Exists outright. An operator this operator
// does not know selects, the holding side.
func priorityClassRequirementSelects(req corev1.ScopedResourceSelectorRequirement, class string) bool {
	switch req.Operator {
	case corev1.ScopeSelectorOpIn:
		return class != "" && slices.Contains(req.Values, class)
	case corev1.ScopeSelectorOpNotIn:
		return !slices.Contains(req.Values, class)
	case corev1.ScopeSelectorOpExists:
		return class != ""
	case corev1.ScopeSelectorOpDoesNotExist:
		return class == ""
	default:
		return true
	}
}

// sizingQuotaScopesPriorityClass reports whether a ResourceQuota has a
// PriorityClass scope in spec.scopes or spec.scopeSelector, the one scope
// whose answer needs the live pods read.
func sizingQuotaScopesPriorityClass(quota *corev1.ResourceQuota) bool {
	if slices.Contains(quota.Spec.Scopes, corev1.ResourceQuotaScopePriorityClass) {
		return true
	}
	if quota.Spec.ScopeSelector == nil {
		return false
	}
	return slices.ContainsFunc(quota.Spec.ScopeSelector.MatchExpressions, func(req corev1.ScopedResourceSelectorRequirement) bool {
		return req.ScopeName == corev1.ResourceQuotaScopePriorityClass
	})
}

// sizingQuotaBindsThePods reports whether a ResourceQuota counts the three
// sized pods at all: an unscoped quota does, and a scoped one does when every
// entry of spec.scopes (each an Exists requirement, as the API server reads
// them) and every requirement of spec.scopeSelector selects them, a
// PriorityClass requirement read against classes (sizingScopeSelectsThePods).
// A quota that cannot count these pods cannot refuse them either, so the
// step-up check does not read it; the chart's quota preflight skips every
// scoped quota for the same reason, and this is the same call made per scope
// so a NotTerminating or NotBestEffort quota, which does bind them, still
// holds the tier.
func sizingQuotaBindsThePods(quota *corev1.ResourceQuota, classes []string) bool {
	for _, scope := range quota.Spec.Scopes {
		if !sizingScopeSelectsThePods(corev1.ScopedResourceSelectorRequirement{ScopeName: scope, Operator: corev1.ScopeSelectorOpExists}, classes) {
			return false
		}
	}
	if quota.Spec.ScopeSelector == nil {
		return true
	}
	for _, req := range quota.Spec.ScopeSelector.MatchExpressions {
		if !sizingScopeSelectsThePods(req, classes) {
			return false
		}
	}
	return true
}

// sizingAdmittedPriorityClass is the spec.priorityClassName the pod a step
// recreates will carry, asked of admission itself: a server-side dry-run
// create (client.DryRunAll) of a Pod built from the live credential-proxy
// Deployment's template, which the API server runs through its admission
// chain and returns as mutated without persisting. The Priority plugin in
// that chain fills in the cluster's globalDefault PriorityClass when one
// exists, so the answer is the name the quota plugin will match the real
// replacement's scopes against: "" on a cluster with no default, the
// default's name on one that has it, whenever it was created. Reading the
// classes off the running pods could not see a default created after them,
// since admission fills a class in at creation and never rewrites a running
// pod, and the pod a Recreate rollout makes is a new one. The template is the
// proxy's own, so the Pod carries its labels, service account and requests:
// what the namespace's webhooks and quotas would see. The second value is
// false when admission gave no answer: no proxy Deployment (not reached from
// resolveSizingTier, which holds on a missing workload before asking), or a
// dry run refused. A refusal says nothing about the class, and it need not
// come from a quota the step would trip: the dry run adds a whole pod at the
// running tier where the step adds one pod's difference, so a pods count
// quota at its cap, or a requests.cpu quota with less than the broker's
// request free, refuses the dry run and would admit the step; a webhook that
// declines dry runs or a verb the ClusterRole lacks refuses it too. The
// caller therefore measures no step on a refusal (resolveSizingTier holds, as
// it does for a workload that has not settled) rather than reading a
// PriorityClass requirement as binding, which would cap the tier on a quota
// that may not count the pods and name it as the one to raise. The refusal,
// with the quota or webhook it names, is in the log line here on every pass
// it holds. The Pod goes through the writing client, as the writes do;
// nothing is cached or created.
func (r *PlatformAgentReconciler) sizingAdmittedPriorityClass(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (string, bool) {
	log := logf.FromContext(ctx)
	proxy := &appsv1.Deployment{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, proxy); err != nil {
		log.Info("no credential-proxy Deployment to ask admission about the sizing pods' priority class; the sizing step is held",
			"name", agent.Name, "namespace", agent.Namespace, "error", err.Error())
		return "", false
	}
	template := proxy.Spec.Template
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Namespace:    agent.Namespace,
			GenerateName: credentialProxyName(agent) + sizingDryRunPodSuffix,
			Labels:       template.Labels,
			Annotations:  template.Annotations,
		},
		Spec: *template.Spec.DeepCopy(),
	}
	if err := r.Create(ctx, pod, client.DryRunAll); err != nil {
		log.Info("admission refused the dry-run Pod that asks the sizing pods' priority class; the sizing step is held until it answers",
			"name", agent.Name, "namespace", agent.Namespace, "error", err.Error())
		return "", false
	}
	return pod.Spec.PriorityClassName, true
}

// sizingDeploymentSettled and sizingStatefulSetSettled report whether one
// sized workload has settled at rendered: its roll is complete by the two-term
// test the status writers use (deploymentRollIncomplete, its StatefulSet
// twin), every replica is available (ready, for a StatefulSet), both the
// count the spec asks for and the count the operator renders for it
// (replicas), and the template carries rendered's figures for the sized
// container (sizedContainerCarries). The available term tracks active-standby
// RollingUpdate warmup on credential-proxy as well as Recreate transitions on
// sibling workloads before all replicas settle.
// The rendered count is what reads a workload scaled to zero by hand: its
// spec asks for nothing and its roll is complete, but the quota's used total
// charges no pod of it while the step is measured from its row, the same
// under-count as a workload that is not there, and the operator's next apply
// puts the replica back, so it has not settled until that replica is
// available. The gateway under spec.deployment.scaleToZero renders zero and
// settles at zero.
func sizingDeploymentSettled(dep *appsv1.Deployment, container string, rendered corev1.ResourceRequirements, replicas int32) bool {
	return !bool(deploymentRollIncomplete(dep)) &&
		dep.Status.AvailableReplicas >= max(ptr.Deref(dep.Spec.Replicas, 1), replicas) &&
		sizedContainerCarries(sizingTemplateWithWorkloadRecord(dep.Spec.Template, dep.Annotations), container, rendered)
}

func sizingStatefulSetSettled(sts *appsv1.StatefulSet, container string, rendered corev1.ResourceRequirements, replicas int32) bool {
	return !bool(statefulSetRollIncomplete(sts)) &&
		sts.Status.ReadyReplicas >= max(ptr.Deref(sts.Spec.Replicas, 1), replicas) &&
		sizedContainerCarries(sizingTemplateWithWorkloadRecord(sts.Spec.Template, sts.Annotations), container, rendered)
}

// sizedContainerCarries reports whether the container named name in a pod
// template (its containers or, for the native sidecar, its init containers)
// carries at least rendered's figures on the names sizingSettledRequests and
// sizingSettledLimits list, or is not in the template at all, in which case
// nothing of it is charged. At least rather than equal, because GKE
// Autopilot's admission rewrites a workload's template (an ephemeral-storage
// request added, a request raised to a minimum), and on the requests side
// only ever upward, so an equal test would never settle there.
//
// The limits side is different on Autopilot: without Pod bursting its
// admission lowers every container's limit to its request, so a limit a row
// sets above its request (the broker's 2 CPU over 1 on Standard, the
// sidecar's 2Gi over 384Mi) never reaches the template, and a check that
// wanted the row's limit there would hold the tier for good. The clamp is
// taken from Autopilot's own record of the rewrite, the
// autopilotResourceAdjustmentAnnotation on the workload
// (autopilotClampedLimits): on a name the record shows lowered to its request,
// and which the row also requests, the requests side, already compared,
// stands for the limit. The quota is charged the one figure on both sides
// there, a template whose requests carry the tier's runs what the tier runs,
// and a lower tier's template, whose requests fall short on a figure the step
// raises, still does not settle; two rows that differ in a limit alone (the
// sidecar's small and medium) clamp to one template and charge the same, so
// the lower one settles the higher tier, which is what the quota's used total
// holds. Every other limit is compared as written: on a Standard cluster and
// under bursting, where no record is written and the limits survive; a name
// the record shows unchanged, among them an equal pair the operator wrote
// itself, from a row (the broker's 2 CPU request and limit at medium) or from
// a CR override pinned to the lower row's limit (a 2Gi memory request on the
// sidecar), which the template's figures alone could not tell from a clamp;
// and a name the row sets a limit for alone (the proxy's ephemeral-storage),
// which the render requests in full, so a limit under the row there is a
// template the row has not reached.
//
// A template rendered at a lower tier falls short on a figure the step raises;
// one whose override has since been lowered reads as settled with the quota
// charged more than the step assumes, the safe side.
func sizedContainerCarries(template corev1.PodTemplateSpec, name string, rendered corev1.ResourceRequirements) bool {
	found := sizedContainer(template, name)
	if found == nil {
		return true
	}
	for _, resourceName := range sizingSettledRequests {
		wanted, moved := rendered.Requests[resourceName]
		if !moved {
			continue
		}
		if got, set := found.Resources.Requests[resourceName]; !set || got.Cmp(wanted) < 0 {
			return false
		}
	}
	clamped, _ := autopilotClampedLimits(template, name)
	for _, resourceName := range sizingSettledLimits {
		wanted, moved := rendered.Limits[resourceName]
		if !moved {
			continue
		}
		got, set := found.Resources.Limits[resourceName]
		if !set {
			return false
		}
		if _, rowRequests := rendered.Requests[resourceName]; rowRequests && clamped[resourceName] {
			continue
		}
		if got.Cmp(wanted) < 0 {
			return false
		}
	}
	return true
}

// sizedContainer is the container named name in a pod template (its
// containers or, for the native sidecar, its init containers), nil when the
// template does not carry it.
func sizedContainer(template corev1.PodTemplateSpec, name string) *corev1.Container {
	var found *corev1.Container
	for _, list := range [][]corev1.Container{template.Spec.Containers, template.Spec.InitContainers} {
		for i := range list {
			if list[i].Name == name {
				found = &list[i]
			}
		}
	}
	return found
}

// sizingTemplateWithWorkloadRecord is template carrying Autopilot's
// resource-adjustment record when only the workload's own metadata has it,
// which is where GKE writes it. A reader given the template alone finds no
// record and counts every lowered limit as written. A record on the template
// itself wins. The template handed in is not changed.
func sizingTemplateWithWorkloadRecord(template corev1.PodTemplateSpec, workload map[string]string) corev1.PodTemplateSpec {
	record, onWorkload := workload[autopilotResourceAdjustmentAnnotation]
	if _, onTemplate := template.Annotations[autopilotResourceAdjustmentAnnotation]; onTemplate || !onWorkload {
		return template
	}
	annotations := make(map[string]string, len(template.Annotations)+1)
	for key, value := range template.Annotations {
		annotations[key] = value
	}
	annotations[autopilotResourceAdjustmentAnnotation] = record
	template.Annotations = annotations
	return template
}

// autopilotAdjustmentOf is the autopilotResourceAdjustmentAnnotation record
// on a pod template: nil with no error when the template carries none (a
// Standard cluster, or Autopilot where admission changed nothing), an error
// when it carries one this operator cannot read, which the callers treat as
// absent and sizingRunningLimitsClamped logs.
func autopilotAdjustmentOf(template corev1.PodTemplateSpec) (*autopilotAdjustment, error) {
	raw, present := template.Annotations[autopilotResourceAdjustmentAnnotation]
	if !present {
		return nil, nil
	}
	record := &autopilotAdjustment{}
	if err := json.Unmarshal([]byte(raw), record); err != nil {
		return nil, fmt.Errorf("reading the %s annotation: %w", autopilotResourceAdjustmentAnnotation, err)
	}
	return record, nil
}

// container is the record's entry for the container named name on one side,
// among the containers and the init containers.
func (s autopilotAdjustmentSide) container(name string) (autopilotAdjustedContainer, bool) {
	for _, list := range [][]autopilotAdjustedContainer{s.Containers, s.InitContainers} {
		for _, entry := range list {
			if entry.Name == name {
				return entry, true
			}
		}
	}
	return autopilotAdjustedContainer{}, false
}

// autopilotClampedLimits is the set of resource names on which Autopilot's
// record on a pod template shows it lowered the container named name's limit
// to its request: the output carries a limit equal to its request there, and
// the input carried a higher one. Nil, nothing clamped, with no record, with
// a record the container is not in, and on every name the record shows
// unchanged, an equal pair the operator wrote itself included. Autopilot
// leaves the record of an earlier rewrite on a workload it later admits
// unchanged, so a name whose limit and request on the template are no longer
// the record's output is not clamped either: a later row can carry the old
// clamped limit over a lower request; a template with no container to compare (a
// caller that has only the annotations) is read from the record alone. The
// error is autopilotAdjustmentOf's.
func autopilotClampedLimits(template corev1.PodTemplateSpec, name string) (map[corev1.ResourceName]bool, error) {
	record, err := autopilotAdjustmentOf(template)
	if record == nil || err != nil {
		return nil, err
	}
	input, inputHas := record.Input.container(name)
	output, outputHas := record.Output.container(name)
	if !inputHas || !outputHas {
		return nil, nil
	}
	running := sizedContainer(template, name)
	clamped := map[corev1.ResourceName]bool{}
	for resourceName, limit := range output.Limits {
		request, requested := output.Requests[resourceName]
		before, wasLimited := input.Limits[resourceName]
		if !requested || !wasLimited || limit.Cmp(request) != 0 || before.Cmp(limit) <= 0 {
			continue
		}
		if running != nil {
			nowLimit, limited := running.Resources.Limits[resourceName]
			nowRequest, nowRequested := running.Resources.Requests[resourceName]
			if !limited || !nowRequested || nowLimit.Cmp(limit) != 0 || nowRequest.Cmp(request) != 0 {
				continue
			}
		}
		clamped[resourceName] = true
	}
	return clamped, nil
}

// sizingRunningLimitsClamped reports whether the cluster's admission lowers
// limits to requests, read off Autopilot's record on the three running
// workloads (autopilotClampedLimits): true when any sized container's record
// shows a CPU or memory limit lowered to its request. Another name lowered
// alone does not count: Autopilot holds an ephemeral-storage limit at its
// request with Pod bursting too, which says nothing about CPU and memory. The
// reads are the cache hits
// sizingTierUnsettledWorkload makes, and the caller measures only once that
// check has passed, so the templates read here carry the running tier. False
// where no record shows a clamp: a Standard cluster, Autopilot with bursting,
// and a clamping cluster whose three templates happen to carry no pair the
// clamp could lower (every row's limit at its request), where the step counts
// the rows' limits as written, the side that holds. A record this operator
// cannot read is logged and read as absent. A workload that cannot be read
// has no record.
func (r *PlatformAgentReconciler) sizingRunningLimitsClamped(ctx context.Context, agent *agentv1alpha1.PlatformAgent) bool {
	clamped := false
	note := func(template corev1.PodTemplateSpec, workload, container string) {
		names, err := autopilotClampedLimits(template, container)
		if err != nil {
			logf.FromContext(ctx).Info("the sizing step cannot read Autopilot's resource-adjustment record on a sized workload and counts its limits as written",
				"name", agent.Name, "namespace", agent.Namespace, "workload", workload, "error", err.Error())
			return
		}
		for _, resourceName := range sizingClampSignalLimits {
			if names[resourceName] {
				clamped = true
			}
		}
	}
	proxyKey := client.ObjectKey{Namespace: agent.Namespace, Name: credentialProxyName(agent)}
	proxy := &appsv1.Deployment{}
	if err := r.Get(ctx, proxyKey, proxy); err == nil {
		note(sizingTemplateWithWorkloadRecord(proxy.Spec.Template, proxy.Annotations), fmt.Sprintf(sizingUnsettledDeploymentFormat, proxyKey.Name), credentialProxyContainerName)
	}
	shellKey := client.ObjectKey{Namespace: agent.Namespace, Name: shellSandboxName(agent)}
	shell := &appsv1.StatefulSet{}
	if err := r.Get(ctx, shellKey, shell); err == nil {
		note(sizingTemplateWithWorkloadRecord(shell.Spec.Template, shell.Annotations), fmt.Sprintf(sizingUnsettledStatefulSetFormat, shellKey.Name), shellSandboxContainerName)
	}
	gatewayKey := client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + gatewayWorkloadNameSuffix}
	if useStatefulSet(agent) {
		gateway := &appsv1.StatefulSet{}
		if err := r.Get(ctx, gatewayKey, gateway); err == nil {
			note(sizingTemplateWithWorkloadRecord(gateway.Spec.Template, gateway.Annotations), fmt.Sprintf(sizingUnsettledStatefulSetFormat, gatewayKey.Name), agentAPIAuthContainerName)
		}
		return clamped
	}
	gateway := &appsv1.Deployment{}
	if err := r.Get(ctx, gatewayKey, gateway); err == nil {
		note(sizingTemplateWithWorkloadRecord(gateway.Spec.Template, gateway.Annotations), fmt.Sprintf(sizingUnsettledDeploymentFormat, gatewayKey.Name), agentAPIAuthContainerName)
	}
	return clamped
}

// sizingAutopilot is the cluster type the sizing reads measure and compare the
// credential proxy at: the one it is rendered at (credentialProxyAutopilot),
// so a proxy kept at its Autopilot requests while discovery cannot answer is
// not read as unsettled or measured at the Standard ones. A failed read of the
// running proxy keeps the Standard answer, and is logged.
func (r *PlatformAgentReconciler) sizingAutopilot(ctx context.Context, agent *agentv1alpha1.PlatformAgent) bool {
	autopilot, _, err := r.credentialProxyAutopilot(ctx, agent)
	if err != nil {
		logf.FromContext(ctx).Info("sizing reads the credential proxy at the Standard requests: its cluster type could not be read",
			"name", agent.Name, "namespace", agent.Namespace, "error", err.Error())
		return false
	}
	return autopilot
}

// sizingAutopilotForTier is the cluster type resolveSizingTier decides the
// tier and the same-tier upgrade hold at, or the error of the read. The pass
// renders the gateway and the shell later and reads the type again there. A
// failed read here that answered Standard would clear the hold, and a read
// that then succeeds would render the Autopilot rows with no check, so the
// pass ends on the error.
func (r *PlatformAgentReconciler) sizingAutopilotForTier(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	autopilot, _, err := r.credentialProxyAutopilot(ctx, agent)
	if err != nil {
		return false, fmt.Errorf("sizing could not read the cluster type: %w", err)
	}
	return autopilot, nil
}

// sizingTierUnsettledWorkload is "" when the three sized workloads have
// settled at tier, or names the first that has not (its kind and name, for the
// log line the hold writes): settled means each carries tier's render, its
// roll is complete and every replica is available, so that every
// ResourceQuota's used total includes the pods the tier runs and nothing
// older. The step-up check measures each candidate step from the running tier
// against those totals, and the latch runs ahead of the pods:
// resolveSizingTier writes status.effectiveSizingTier before the workloads are
// re-rendered, and the write re-enqueues the CR at once while workloads
// recreate or surge. A pass in that window that measured the next step from the latch would count the admitted
// step as already charged and could promote past the quota; it measures
// nothing until the pods have settled instead, and the workloads' status
// updates re-enqueue the CR when they have. The reads are cache hits (both
// kinds are Owns()'d). A workload that cannot be read has not settled, and
// one that is not there is among them, at small as above it: the step is
// measured as the difference between the running tier's row and the earned
// one's, and a used total that charges no pod of the workload does not charge
// the row the step is measured from, so a step measured without it would come
// up short by the whole small footprint when the workload is recreated at the
// earned row (the recreate path, when a template change the API server
// refuses as an immutable-field update is answered by deleting the workload
// and the pass ends before it is recreated; or a workload deleted by hand). The
// hold lasts the one pass that recreates it: the steps after this one create
// the missing workload at the running tier, its status re-enqueues the CR, and
// the next pass measures. The first pass of a fresh install never reaches this
// check, since it has no cluster reading to earn a step with.
func (r *PlatformAgentReconciler) sizingTierUnsettledWorkload(ctx context.Context, agent *agentv1alpha1.PlatformAgent, tier sizingTier) string {
	autopilot := r.sizingAutopilot(ctx, agent)
	// The gateway and the shell are rendered at the Standard rows while a
	// same-tier Autopilot upgrade is held (sizingUpgradeHeld), so that is the
	// render they settle at; compared with the Autopilot rows they would never
	// read as settled and the hold would stop every later tier step.
	gatewayShellAutopilot := autopilot && !r.isSizingUpgradeHeld(agent)
	// The proxy Deployment and the shell StatefulSet are rendered with one
	// replica (credential_proxy_manifests.go, shell_sandbox_manifests.go);
	// the gateway's count is the spec's, zero under scaleToZero.
	const singleReplica int32 = 1
	gatewayReplicas, _ := resolveDeploymentReplicasAndStrategy(agent.Spec.Deployment)
	proxy := &appsv1.Deployment{}
	proxyKey := client.ObjectKey{Namespace: agent.Namespace, Name: credentialProxyName(agent)}
	if err := r.Get(ctx, proxyKey, proxy); err != nil ||
		!sizingDeploymentSettled(proxy, credentialProxyContainerName, renderedCredentialProxyResourcesAt(agent.Spec.Deployment, autopilot, tier), singleReplica) {
		return fmt.Sprintf(sizingUnsettledDeploymentFormat, proxyKey.Name)
	}
	shell := &appsv1.StatefulSet{}
	shellKey := client.ObjectKey{Namespace: agent.Namespace, Name: shellSandboxName(agent)}
	if err := r.Get(ctx, shellKey, shell); err != nil ||
		!sizingStatefulSetSettled(shell, shellSandboxContainerName, renderedShellSandboxResourcesAt(agent, gatewayShellAutopilot, tier), singleReplica) {
		return fmt.Sprintf(sizingUnsettledStatefulSetFormat, shellKey.Name)
	}
	gatewayKey := client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + gatewayWorkloadNameSuffix}
	sidecar := renderedAgentAPIAuthResourcesAt(agent.Spec.Deployment, gatewayShellAutopilot, tier)
	if useStatefulSet(agent) {
		gateway := &appsv1.StatefulSet{}
		if err := r.Get(ctx, gatewayKey, gateway); err != nil ||
			!sizingStatefulSetSettled(gateway, agentAPIAuthContainerName, sidecar, gatewayReplicas) {
			return fmt.Sprintf(sizingUnsettledStatefulSetFormat, gatewayKey.Name)
		}
		return ""
	}
	gateway := &appsv1.Deployment{}
	if err := r.Get(ctx, gatewayKey, gateway); err != nil ||
		!sizingDeploymentSettled(gateway, agentAPIAuthContainerName, sidecar, gatewayReplicas) {
		return fmt.Sprintf(sizingUnsettledDeploymentFormat, gatewayKey.Name)
	}
	return ""
}

// sizingTierSettled is sizingTierUnsettledWorkload with no workload to name.
func (r *PlatformAgentReconciler) sizingTierSettled(ctx context.Context, agent *agentv1alpha1.PlatformAgent, tier sizingTier) bool {
	return r.sizingTierUnsettledWorkload(ctx, agent, tier) == ""
}

// sizingQuotas lists the ResourceQuotas in the agent's namespace in name
// order, so the condition message is stable across passes. ResourceQuota is
// not a watched kind, so the list goes through the API reader, as the A2A
// session quota's reads do.
func (r *PlatformAgentReconciler) sizingQuotas(ctx context.Context, agent *agentv1alpha1.PlatformAgent) ([]corev1.ResourceQuota, error) {
	quotas := &corev1.ResourceQuotaList{}
	if err := r.a2aReader().List(ctx, quotas, client.InNamespace(agent.Namespace)); err != nil {
		return nil, fmt.Errorf("listing ResourceQuotas for the sizing step: %w", err)
	}
	slices.SortFunc(quotas.Items, func(a, b corev1.ResourceQuota) int { return strings.Compare(a.Name, b.Name) })
	return quotas.Items, nil
}

// sizingQuotaReadsAStep reports whether a ResourceQuota constrains a key the
// step-up check reads (sizingQuotaDimensions plus pods/count/pods for
// credential-proxy active-standby surge headroom). A quota whose hard keys are
// other count/* or storage keys alone is not moved by a tier change, so it can
// neither refuse a step nor cap the tier, whatever its scopes select.
func sizingQuotaReadsAStep(quota *corev1.ResourceQuota) bool {
	for _, dim := range sizingQuotaDimensions {
		if _, constrained := quota.Spec.Hard[dim.key]; constrained {
			return true
		}
	}
	for _, podKey := range []corev1.ResourceName{corev1.ResourcePods, sizingCountPodsResource} {
		if _, constrained := quota.Spec.Hard[podKey]; constrained {
			return true
		}
	}
	return false
}

// sizingQuotaPriorityClasses is the one-element set of the class admission
// gives the sized pods (sizingAdmittedPriorityClass) when a quota in quotas
// has a PriorityClass scope, the one scope whose answer needs admission asked,
// and constrains a key the step moves (sizingQuotaReadsAStep, including pods
// and count/pods for active-standby surge headroom); nil without asking
// otherwise. A PriorityClass-scoped quota on storage or other count/* keys
// alone is read by nothing the class decides, and the dry run it would force
// can be refused by an unrelated admission check. The second value is false
// when admission was asked and gave no answer; the caller then measures no
// step.
func (r *PlatformAgentReconciler) sizingQuotaPriorityClasses(ctx context.Context, agent *agentv1alpha1.PlatformAgent, quotas []corev1.ResourceQuota) ([]string, bool) {
	for i := range quotas {
		if sizingQuotaScopesPriorityClass(&quotas[i]) && sizingQuotaReadsAStep(&quotas[i]) {
			class, answered := r.sizingAdmittedPriorityClass(ctx, agent)
			if !answered {
				return nil, false
			}
			return []string{class}, true
		}
	}
	return nil, true
}

// sizingStepBetweenForRollout returns sizingStepBetween on step-up and
// sizingStepSurgeOnly on step-down when canSurge is true (active-standby
// RollingUpdate), or Recreate container deltas (0 surge pods) on step-up and
// an empty step on step-down when the operator cannot reach port 8766 (off-cluster).
func sizingStepBetweenForRollout(agent *agentv1alpha1.PlatformAgent, autopilot, clamped, canSurge bool, from, to sizingTier) sizingStep {
	if canSurge {
		if to < from {
			return sizingStepSurgeOnly(agent, autopilot, clamped, from, to)
		}
		return sizingStepBetween(agent, autopilot, clamped, from, to)
	}
	if to < from {
		return sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
	}
	before, after := renderedSizedContainersAt(agent, autopilot, from), renderedSizedContainersAt(agent, autopilot, to)
	step := sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
	for i := range before {
		addRenderStep(&step, before[i].resources, after[i].resources, clamped)
	}
	return step
}

// sizingQuotaShortfall is nil when every quota in quotas (the namespace's
// ResourceQuotas, in name order) that counts the sized pods has room for the
// step from tier from to tier to (read via sizingStepBetweenForRollout using
// canSurge), or the first quota and dimension that is short, dimensions in
// sizingQuotaDimensions order so the condition message is stable across passes.
// The hard figure is the spec's, the used figure the quota controller's last
// accounting (zero on a quota it has not accounted yet, which admission then
// settles). A quota whose scopes cannot select the three pods
// (sizingQuotaBindsThePods, a PriorityClass scope read against classes) is not
// read: admission would never evaluate them against it, so it can neither
// refuse the step nor be raised to admit it. The step's limits side is read
// through clamped (sizingRunningLimitsClamped).
func sizingQuotaShortfall(agent *agentv1alpha1.PlatformAgent, autopilot bool, clamped bool, canSurge bool, quotas []corev1.ResourceQuota, classes []string, from, to sizingTier) *sizingShortfall {
	if len(quotas) == 0 {
		return nil
	}
	return sizingQuotaShortfallForStep(quotas, classes, sizingStepBetweenForRollout(agent, autopilot, clamped, canSurge, from, to))
}

func sizingQuotaShortfallForStep(quotas []corev1.ResourceQuota, classes []string, step sizingStep) *sizingShortfall {
	if len(quotas) == 0 {
		return nil
	}
	for i := range quotas {
		quota := &quotas[i]
		if !sizingQuotaBindsThePods(quota, classes) {
			continue
		}
		for _, dim := range sizingQuotaDimensions {
			hard, constrained := quota.Spec.Hard[dim.key]
			if !constrained {
				continue
			}
			side := step.requests
			if dim.limits {
				side = step.limits
			}
			need, moved := side[dim.resource]
			if !moved || need.Sign() <= 0 {
				continue
			}
			free := hard.DeepCopy()
			if used, ok := quota.Status.Used[dim.key]; ok {
				free.Sub(used)
			}
			if free.Cmp(need) < 0 {
				return &sizingShortfall{quota: quota.Name, key: dim.key, free: free, need: need}
			}
		}
		if step.surgePods > 0 {
			need := *resource.NewQuantity(step.surgePods, resource.DecimalSI)
			for _, podKey := range []corev1.ResourceName{corev1.ResourcePods, sizingCountPodsResource} {
				hard, constrained := quota.Spec.Hard[podKey]
				if !constrained {
					continue
				}
				free := hard.DeepCopy()
				if used, ok := quota.Status.Used[podKey]; ok {
					free.Sub(used)
				}
				if free.Cmp(need) < 0 {
					return &sizingShortfall{quota: quota.Name, key: podKey, free: free, need: need}
				}
			}
		}
	}
	return nil
}

// sizingLimitRanges lists the LimitRanges in the agent's namespace in name
// order, so the condition message is stable across passes. LimitRange is not
// a watched kind, so the list goes through the API reader, as sizingQuotas
// does.
func (r *PlatformAgentReconciler) sizingLimitRanges(ctx context.Context, agent *agentv1alpha1.PlatformAgent) ([]corev1.LimitRange, error) {
	ranges := &corev1.LimitRangeList{}
	if err := r.a2aReader().List(ctx, ranges, client.InNamespace(agent.Namespace)); err != nil {
		return nil, fmt.Errorf("listing LimitRanges for the sizing step: %w", err)
	}
	slices.SortFunc(ranges.Items, func(a, b corev1.LimitRange) int { return strings.Compare(a.Name, b.Name) })
	return ranges.Items, nil
}

// sizedPodTemplates is the pod template each sized container runs in, keyed
// by the container's name (renderedSizedContainersAt's names), read off the
// three sized workloads; a workload that cannot be read has no entry. The
// reads are the cache hits sizingTierUnsettledWorkload makes.
func (r *PlatformAgentReconciler) sizedPodTemplates(ctx context.Context, agent *agentv1alpha1.PlatformAgent) map[string]corev1.PodTemplateSpec {
	templates := map[string]corev1.PodTemplateSpec{}
	proxy := &appsv1.Deployment{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, proxy); err == nil {
		templates[credentialProxyContainerName] = proxy.Spec.Template
	}
	shell := &appsv1.StatefulSet{}
	if err := r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: shellSandboxName(agent)}, shell); err == nil {
		templates[shellSandboxContainerName] = shell.Spec.Template
	}
	gatewayKey := client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + gatewayWorkloadNameSuffix}
	if useStatefulSet(agent) {
		gateway := &appsv1.StatefulSet{}
		if err := r.Get(ctx, gatewayKey, gateway); err == nil {
			templates[agentAPIAuthContainerName] = gateway.Spec.Template
		}
		return templates
	}
	gateway := &appsv1.Deployment{}
	if err := r.Get(ctx, gatewayKey, gateway); err == nil {
		templates[agentAPIAuthContainerName] = gateway.Spec.Template
	}
	return templates
}

// sizingPodFigures is the pod-level requests and limits the LimitRanger
// plugin checks a Pod-type item against, for the pod template the sized
// container named name runs in, with that container's resources replaced by
// rendered (the candidate's render) and every container read as admission
// reads it (effectiveRequests, the limits through clamped). The sum is the
// scheduler's: the containers and the restartable init containers added up,
// and each other init container, with the restartable ones before it, taken
// as a floor on each name. A template that is not there is read as the sized
// container alone.
func sizingPodFigures(template corev1.PodTemplateSpec, name string, rendered corev1.ResourceRequirements, clamped bool) (corev1.ResourceList, corev1.ResourceList) {
	figures := func(container corev1.Container) (corev1.ResourceList, corev1.ResourceList) {
		rr := container.Resources
		if container.Name == name {
			rr = rendered
		}
		requests := effectiveRequests(rr)
		return requests, clampedLimits(rr.Limits, requests, clamped)
	}
	add := func(total, more corev1.ResourceList) {
		for key, quantity := range more {
			sum := total[key]
			sum.Add(quantity)
			total[key] = sum
		}
	}
	floor := func(total, more corev1.ResourceList) {
		for key, quantity := range more {
			if current, ok := total[key]; !ok || current.Cmp(quantity) < 0 {
				total[key] = quantity.DeepCopy()
			}
		}
	}
	requests, limits := corev1.ResourceList{}, corev1.ResourceList{}
	if sizedContainer(template, name) == nil {
		return figures(corev1.Container{Name: name})
	}
	for _, container := range template.Spec.Containers {
		req, lim := figures(container)
		add(requests, req)
		add(limits, lim)
	}
	restartableRequests, restartableLimits := corev1.ResourceList{}, corev1.ResourceList{}
	initRequests, initLimits := corev1.ResourceList{}, corev1.ResourceList{}
	for _, container := range template.Spec.InitContainers {
		req, lim := figures(container)
		if container.RestartPolicy != nil && *container.RestartPolicy == corev1.ContainerRestartPolicyAlways {
			add(requests, req)
			add(limits, lim)
			add(restartableRequests, req)
			add(restartableLimits, lim)
			floor(initRequests, restartableRequests)
			floor(initLimits, restartableLimits)
			continue
		}
		// lim is the template's own map when not clamped (clampedLimits
		// hands limits back as given, nil when the container sets none),
		// so the sum goes into a fresh map: the template is read once per
		// candidate tier and per Pod-type item, and a sum written into it
		// would be read again by the next call.
		own := lim
		lim = corev1.ResourceList{}
		add(lim, own)
		add(lim, restartableLimits)
		add(req, restartableRequests)
		floor(initRequests, req)
		floor(initLimits, lim)
	}
	floor(requests, initRequests)
	floor(limits, initLimits)
	return requests, limits
}

// sizingLimitRangeBound is nil when every item of every LimitRange in ranges
// (the namespace's, in name order) admits the three sized containers, and
// the pods they run in, as tier to renders them, or the first bound one of
// them crosses: ranges, items, containers (renderedSizedContainersAt's
// order) and resource names each in a fixed order, so the condition message
// is stable across passes. It reads the checks the LimitRanger admission
// plugin makes against the recreated pod, after the pod's own defaulting has
// copied a limit set alone into the request (effectiveRequests): on a
// Container-type item, the sized container's limit or request above max, its
// request or limit under min, and its limit-to-request ratio above
// maxLimitRequestRatio; on a Pod-type item, the same three on the pod's
// sums (sizingPodFigures), the sized container swapped for the candidate's
// render in the running template read off templates (sizedPodTemplates),
// since the pod's sum moves by exactly the sized container's step. A name
// the container, or the pod, does not set is not read: the plugin fills a
// container's from the item's default, which the API server sets to max
// where none is given, so it admits, and a min, a ratio or a Pod-type bound
// with no figure to read refuses the running pods' recreation the same
// whatever the tier. The limits side is read through clamped
// (sizingRunningLimitsClamped), since the plugin's validation runs after
// Autopilot's rewrite and sees the clamped limit, and a clamped ratio is one.
// The ratio is compared as the plugin compares it, limit over request in
// milli-units against the item's figure.
func sizingLimitRangeBound(agent *agentv1alpha1.PlatformAgent, autopilot bool, clamped bool, ranges []corev1.LimitRange, templates map[string]corev1.PodTemplateSpec, to sizingTier) *sizingBound {
	return sizingLimitRangeBoundFor(renderedSizedContainersAt(agent, autopilot, to), clamped, ranges, templates)
}

// sizingLimitRangeBoundFor is sizingLimitRangeBound over the containers given,
// for a step that moves fewer than the three sized containers.
func sizingLimitRangeBoundFor(containers []sizedRender, clamped bool, ranges []corev1.LimitRange, templates map[string]corev1.PodTemplateSpec) *sizingBound {
	if len(ranges) == 0 {
		return nil
	}
	for i := range ranges {
		for _, item := range ranges[i].Spec.Limits {
			var scope string
			switch item.Type {
			case corev1.LimitTypeContainer:
				scope = sizingLimitRangeScopeContainer
			case corev1.LimitTypePod:
				scope = sizingLimitRangeScopePod
			default:
				continue
			}
			for _, rendered := range containers {
				var requests, limits corev1.ResourceList
				if scope == sizingLimitRangeScopePod {
					requests, limits = sizingPodFigures(templates[rendered.container], rendered.container, rendered.resources, clamped)
				} else {
					requests = effectiveRequests(rendered.resources)
					limits = clampedLimits(rendered.resources.Limits, requests, clamped)
				}
				crossed := func(bound string, key corev1.ResourceName, quantity resource.Quantity, figure string) *sizingBound {
					return &sizingBound{limitRange: ranges[i].Name, scope: scope, bound: bound, key: key, container: rendered.container, quantity: quantity, figure: figure}
				}
				for _, key := range sortedResourceNames(item.Max) {
					if limit, set := limits[key]; set && limit.Cmp(item.Max[key]) > 0 {
						return crossed(sizingLimitRangeMax, key, item.Max[key], limit.String())
					}
					if request, set := requests[key]; set && request.Cmp(item.Max[key]) > 0 {
						return crossed(sizingLimitRangeMax, key, item.Max[key], request.String())
					}
				}
				for _, key := range sortedResourceNames(item.Min) {
					if request, set := requests[key]; set && request.Cmp(item.Min[key]) < 0 {
						return crossed(sizingLimitRangeMin, key, item.Min[key], request.String())
					}
					if limit, set := limits[key]; set && limit.Cmp(item.Min[key]) < 0 {
						return crossed(sizingLimitRangeMin, key, item.Min[key], limit.String())
					}
				}
				for _, key := range sortedResourceNames(item.MaxLimitRequestRatio) {
					request, requested := requests[key]
					limit, limited := limits[key]
					if !requested || !limited || request.Sign() <= 0 {
						continue
					}
					enforced := item.MaxLimitRequestRatio[key]
					ratio := float64(limit.MilliValue()) / float64(request.MilliValue())
					if ratio > enforced.AsApproximateFloat64() {
						return crossed(sizingLimitRangeRatio, key, enforced, fmt.Sprintf(sizingLimitRangeRatioFigureFormat, ratio))
					}
				}
			}
		}
	}
	return nil
}

// sizingRefusedStep is the ResourceQuota refusal the latched tier's pods
// met at admission, or nil. The gate measures a step against the quotas'
// used totals once and writes the latch before the proxy Deployment
// (RollingUpdate maxSurge: 1, maxUnavailable: 0) or gateway Deployment asks
// admission for its new pod; a pod the namespace admits in that window (a
// session pod, an A2A job, a sibling agent's step) takes the room the gate
// found, the ReplicaSet's create is refused with "exceeded quota", and the
// Deployment carries ReplicaFailure True with admission's message. This reads
// it. Both the proxy Deployment and the gateway's, when it is a Deployment, are
// read for a ReplicaFailure condition whose message names a quota
// (resourceQuotaNamedIn) and is the target tier's step being refused
// (sizingRefusalIsTheSteps: a key the step moved on that pod — including
// `pods`/`count/pods` for credential-proxy surge headroom — asked for at that
// tier's figure and not the running tier's); the first found is returned, and
// the caller steps back (to tier - 1 on step-up or activeTier on step-down)
// and writes the cap with admission's message. A refusal on a key the step
// does not move (other `count/*` or storage keys, a requests.memory quota
// refusing the gateway's pod, whose sidecar's request every row keeps) is not
// the step's and is left to the settled hold, which logs the workload that
// cannot settle; stepping back would recreate the broker at a lower row the
// refusal does not care about. The StatefulSets (the shell, the gateway under
// useStatefulSet) carry no such condition and are not read: their refused
// pod shows as the hold the settled wait logs. Nil at small, where there is
// no tier to step back to, and for a refusal the condition on the CR
// already records: the ReplicaSet keeps its condition until it is scaled
// away, and the Deployment copies it for a pass or two after the step back,
// so the same message is read as already answered, as is a message asking
// for the row above's figure, whichever Deployment carries it and whatever
// the condition says; the lower row's pod, refused by a new ReplicaSet,
// comes with a new message at the lower figure and is stepped back from in
// turn.
func proxyContainerSlotCapEnv(pod *corev1.Pod) (string, bool) {
	liveC := brokerPodContainer(pod)
	if liveC == nil {
		return "", false
	}
	for _, env := range liveC.Env {
		if env.Name == credentialProxyMaxConcurrentCommandsEnv {
			return env.Value, true
		}
	}
	return "", false
}

func proxyContainerMatchesTierForCluster(pod *corev1.Pod, deployment *agentv1alpha1.DeploymentSpec, autopilot bool, tier sizingTier, clamped bool) bool {
	if gotSlots, hasEnv := proxyContainerSlotCapEnv(pod); hasEnv && (podHasCredentialProxyStandby(pod) || gotSlots != credentialProxyMaxConcurrentCommands) {
		return gotSlots == credentialProxyTierMaxConcurrentCommands(tier)
	}
	wantRes := renderedCredentialProxyResourcesAt(deployment, autopilot, tier)
	return proxyContainerMatchesTierResourcesForCluster(pod, wantRes, clamped)
}

func brokerActiveTierFromPods(pods []corev1.Pod, agent *agentv1alpha1.PlatformAgent, autopilot, clamped bool, target sizingTier) (sizingTier, bool) {
	var order []sizingTier
	if target > sizingTierSmall {
		order = append(order, target-1)
	}
	for _, c := range []sizingTier{sizingTierFleet, sizingTierMedium, sizingTierSmall} {
		if c != target && !slices.Contains(order, c) {
			order = append(order, c)
		}
	}
	for i := range pods {
		pod := &pods[i]
		if pod.DeletionTimestamp != nil || pod.Status.Phase != corev1.PodRunning || brokerPodContainer(pod) == nil {
			continue
		}
		if proxyContainerMatchesTierForCluster(pod, agent.Spec.Deployment, autopilot, target, clamped) {
			continue
		}
		for _, candidate := range order {
			if proxyContainerMatchesTierForCluster(pod, agent.Spec.Deployment, autopilot, candidate, clamped) {
				return candidate, true
			}
		}
	}
	return 0, false
}

func hasRunningBrokerAtTier(pods []corev1.Pod, agent *agentv1alpha1.PlatformAgent, autopilot, clamped bool, target sizingTier) bool {
	for i := range pods {
		pod := &pods[i]
		if pod.DeletionTimestamp != nil || pod.Status.Phase != corev1.PodRunning || brokerPodContainer(pod) == nil {
			continue
		}
		if proxyContainerMatchesTierForCluster(pod, agent.Spec.Deployment, autopilot, target, clamped) {
			return true
		}
	}
	return false
}

func (r *PlatformAgentReconciler) hasActiveBrokerAtOtherTier(ctx context.Context, agent *agentv1alpha1.PlatformAgent, autopilot, clamped bool, target sizingTier) bool {
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(credentialProxySelector(agent))); err != nil {
		return false
	}
	_, hasDiff := brokerActiveTierFromPods(pods.Items, agent, autopilot, clamped, target)
	return hasDiff
}

func (r *PlatformAgentReconciler) sizingRefusedStep(ctx context.Context, agent *agentv1alpha1.PlatformAgent, tier sizingTier) *sizingRefusal {
	autopilot := r.sizingAutopilot(ctx, agent)
	clamped := r.sizingRunningLimitsClamped(ctx, agent)
	pods := &corev1.PodList{}
	activeTier, hasActiveDiff := sizingTier(0), false
	hasTargetPod := false
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(credentialProxySelector(agent))); err == nil {
		activeTier, hasActiveDiff = brokerActiveTierFromPods(pods.Items, agent, autopilot, clamped, tier)
		if !hasActiveDiff {
			hasTargetPod = hasRunningBrokerAtTier(pods.Items, agent, autopilot, clamped, tier)
		}
	}
	sameTierProxy := !hasActiveDiff && hasTargetPod
	isStepDown := hasActiveDiff && activeTier > tier
	if tier == sizingTierSmall && !isStepDown {
		return nil
	}
	from := tier - 1
	rollbackTier := tier - 1
	if hasActiveDiff {
		from = activeTier
		rollbackTier = activeTier
	}
	var sized []struct {
		key       client.ObjectKey
		container string
	}
	if !sameTierProxy {
		sized = append(sized, struct {
			key       client.ObjectKey
			container string
		}{client.ObjectKey{Namespace: agent.Namespace, Name: credentialProxyName(agent)}, credentialProxyContainerName})
	}
	if !isStepDown && !useStatefulSet(agent) {
		sized = append(sized, struct {
			key       client.ObjectKey
			container string
		}{client.ObjectKey{Namespace: agent.Namespace, Name: agent.Name + gatewayWorkloadNameSuffix}, agentAPIAuthContainerName})
	}
	if len(sized) == 0 {
		return nil
	}
	recorded := sizingCappedCondition(agent).message
	canSurge := r.canControlBroker() && credentialProxyActiveStandby(agent)
	for _, workload := range sized {
		dep := &appsv1.Deployment{}
		if err := r.Get(ctx, workload.key, dep); err != nil {
			continue
		}
		for _, cond := range dep.Status.Conditions {
			if cond.Type != appsv1.DeploymentReplicaFailure || cond.Status != corev1.ConditionTrue {
				continue
			}
			quota, named := resourceQuotaNamedIn(cond.Message)
			if !named || strings.Contains(recorded, cond.Message) {
				continue
			}
			if !sizingRefusalIsTheSteps(agent, autopilot, clamped, canSurge, dep.Spec.Template, workload.container, from, tier, quotaRefusalRequested(cond.Message)) {
				continue
			}
			return &sizingRefusal{workload: fmt.Sprintf(sizingUnsettledDeploymentFormat, workload.key.Name), quota: quota, message: cond.Message, rollbackTier: rollbackTier}
		}
	}
	return nil
}

// sizingRefusalIsTheSteps reports whether a quota refusal of the pod the
// sized container named name runs in, read with the latch transitioning from
// from to to under canSurge (active-standby RollingUpdate when true, Recreate
// when false), is a refusal of that transition's pod on a key the step moved.
func sizingRefusalIsTheSteps(agent *agentv1alpha1.PlatformAgent, autopilot bool, clamped bool, canSurge bool, template corev1.PodTemplateSpec, name string, from, to sizingTier, requested corev1.ResourceList) bool {
	if (to == sizingTierSmall && from <= to) || len(requested) == 0 {
		return false
	}
	step := sizedContainerStepBetween(agent, autopilot, clamped, canSurge, name, from, to)
	var atRequests, atLimits, aboveRequests, aboveLimits corev1.ResourceList
	for _, rendered := range renderedSizedContainersAt(agent, autopilot, to) {
		if rendered.container == name {
			atRequests, atLimits = sizingPodFigures(template, name, rendered.resources, clamped)
		}
	}
	if to < sizingTierFleet {
		for _, rendered := range renderedSizedContainersAt(agent, autopilot, to+1) {
			if rendered.container == name {
				aboveRequests, aboveLimits = sizingPodFigures(template, name, rendered.resources, clamped)
			}
		}
	}
	sawAbove := false
	for _, dim := range sizingQuotaDimensions {
		asked, named := requested[dim.key]
		if !named {
			continue
		}
		side, at, above := step.requests, atRequests, aboveRequests
		if dim.limits {
			side, at, above = step.limits, atLimits, aboveLimits
		}
		if moved, ok := side[dim.resource]; !ok || moved.Sign() <= 0 {
			continue
		}
		if bound, ok := above[dim.resource]; ok && asked.Cmp(bound) >= 0 {
			if own, has := at[dim.resource]; !has || bound.Cmp(own) > 0 {
				sawAbove = true
				continue
			}
		}
		return true
	}
	if !sawAbove && step.surgePods > 0 {
		for _, podKey := range []corev1.ResourceName{corev1.ResourcePods, sizingCountPodsResource} {
			if asked, named := requested[podKey]; named && asked.Sign() > 0 && asked.Value() <= step.surgePods {
				return true
			}
		}
	}
	return false
}

// resourceQuotaNamedIn is the ResourceQuota an admission refusal names, as
// the quota plugin words it (resourceQuotaExceededPhrase), and whether the
// message carries one.
func resourceQuotaNamedIn(message string) (string, bool) {
	_, after, found := strings.Cut(message, resourceQuotaExceededPhrase)
	if !found {
		return "", false
	}
	name, _, _ := strings.Cut(after, resourceQuotaExceededNameEnd)
	name = strings.TrimSpace(name)
	return name, name != ""
}

// quotaRefusalRequested is the requested list of an admission refusal, as
// the quota plugin words it (resourceQuotaRequestedPhrase): the quota keys
// the pod crossed, each with the figure the pod asked for on it. Empty when
// the message carries none; a pair that does not parse is skipped.
func quotaRefusalRequested(message string) corev1.ResourceList {
	requested := corev1.ResourceList{}
	_, after, found := strings.Cut(message, resourceQuotaRequestedPhrase)
	if !found {
		return requested
	}
	list, _, _ := strings.Cut(after, resourceQuotaUsedPhrase)
	for _, pair := range strings.Split(list, resourceQuotaListSeparator) {
		key, value, ok := strings.Cut(strings.TrimSpace(pair), resourceQuotaPairSeparator)
		if !ok {
			continue
		}
		quantity, err := resource.ParseQuantity(strings.TrimSpace(value))
		if err != nil {
			continue
		}
		requested[corev1.ResourceName(strings.TrimSpace(key))] = quantity
	}
	return requested
}

// sizingCappedConditionCurrent reports whether the SizingCappedByQuota
// condition on the CR already says capped, where the zero value means
// absent.
func sizingCappedConditionCurrent(agent *agentv1alpha1.PlatformAgent, capped sizingCap) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType)
	if capped.message == "" {
		return existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionTrue &&
		existing.Reason == capped.reason && existing.Message == capped.message
}

// setSizingCappedCondition writes the SizingCappedByQuota condition, or
// removes it when capped is the zero value. The caller does the API write.
func setSizingCappedCondition(agent *agentv1alpha1.PlatformAgent, capped sizingCap, now metav1.Time) {
	if capped.message == "" {
		meta.RemoveStatusCondition(&agent.Status.Conditions, sizingCappedByQuotaConditionType)
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               sizingCappedByQuotaConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             capped.reason,
		Message:            capped.message,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}

// sizingCappedCondition is the reason and message the SizingCappedByQuota
// condition on the CR carries, the zero value when it is absent or not a
// condition this operator writes.
func sizingCappedCondition(agent *agentv1alpha1.PlatformAgent) sizingCap {
	existing := meta.FindStatusCondition(agent.Status.Conditions, sizingCappedByQuotaConditionType)
	if existing == nil || existing.Status != metav1.ConditionTrue ||
		(existing.Reason != sizingCappedByQuotaReason &&
			existing.Reason != sizingCappedByLimitRangeReason &&
			existing.Reason != sizingCappedByCapacityReason) {
		return sizingCap{}
	}
	return sizingCap{reason: existing.Reason, message: existing.Message}
}

// sizingSurgeStall records a stalled Pending surge rollout to roll back once
// sizingSurgePendingTimeout elapses.
type sizingSurgeStall struct {
	podName      string
	reason       string
	rollbackTier sizingTier
}

func (r *PlatformAgentReconciler) sizingSurgeStalled(ctx context.Context, agent *agentv1alpha1.PlatformAgent, tier sizingTier, now time.Time) (*sizingSurgeStall, time.Duration) {
	if !r.canControlBroker() || !credentialProxyActiveStandby(agent) {
		return nil, 0
	}
	autopilot := r.sizingAutopilot(ctx, agent)
	clamped := r.sizingRunningLimitsClamped(ctx, agent)
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(credentialProxySelector(agent))); err != nil {
		return nil, 0
	}
	activeTier, hasActiveDiff := brokerActiveTierFromPods(pods.Items, agent, autopilot, clamped, tier)
	if !hasActiveDiff && hasRunningBrokerAtTier(pods.Items, agent, autopilot, clamped, tier) {
		return nil, 0
	}
	isStepDown := hasActiveDiff && activeTier > tier
	if tier <= sizingTierSmall && !isStepDown {
		return nil, 0
	}
	rollbackTier := tier - 1
	if hasActiveDiff {
		rollbackTier = activeTier
	}
	var minCreatedAt time.Time
	if prevStatus := r.previousSizingStatus(agent); prevStatus != nil && prevStatus.LastTransitionTime != nil {
		minCreatedAt = prevStatus.LastTransitionTime.Time
	}
	hasActive := false
	var earliestPending *corev1.Pod
	var pendingSince time.Time
	var pendingReason string
	for i := range pods.Items {
		pod := &pods.Items[i]
		if pod.DeletionTimestamp != nil {
			continue
		}
		if pod.Status.Phase == corev1.PodRunning {
			hasActive = true
			continue
		}
		if pod.Status.Phase != corev1.PodPending {
			continue
		}
		if !minCreatedAt.IsZero() && !pod.CreationTimestamp.IsZero() && pod.CreationTimestamp.Time.Before(minCreatedAt) {
			continue
		}
		if brokerPodContainer(pod) != nil && !proxyContainerMatchesTierForCluster(pod, agent.Spec.Deployment, autopilot, tier, clamped) {
			continue
		}
		since, reason := pendingSurgeStartTime(pod)
		if since.IsZero() {
			continue
		}
		if earliestPending == nil || since.Before(pendingSince) {
			earliestPending = pod
			pendingSince = since
			pendingReason = reason
		}
	}
	if !hasActive || earliestPending == nil {
		return nil, 0
	}
	elapsed := now.Sub(pendingSince)
	if elapsed >= sizingSurgePendingTimeout {
		return &sizingSurgeStall{podName: earliestPending.Name, reason: pendingReason, rollbackTier: rollbackTier}, 0
	}
	return nil, sizingSurgePendingTimeout - elapsed
}

func pendingSurgeStartTime(pod *corev1.Pod) (time.Time, string) {
	for _, cond := range pod.Status.Conditions {
		if cond.Type == corev1.PodScheduled && cond.Status == corev1.ConditionFalse {
			reason := cond.Reason
			if cond.Message != "" {
				if reason != "" {
					reason = reason + ": " + cond.Message
				} else {
					reason = cond.Message
				}
			}
			if reason == "" {
				reason = string(corev1.PodReasonUnschedulable)
			}
			if !cond.LastTransitionTime.IsZero() {
				return cond.LastTransitionTime.Time, reason
			}
			if !pod.CreationTimestamp.IsZero() {
				return pod.CreationTimestamp.Time, reason
			}
			return time.Time{}, reason
		}
	}
	if !pod.CreationTimestamp.IsZero() {
		return pod.CreationTimestamp.Time, string(corev1.PodPending)
	}
	return time.Time{}, ""
}

func (r *PlatformAgentReconciler) sizingStatusPruned(agent *agentv1alpha1.PlatformAgent) bool {
	recorded, pruned := r.prunedSizingStatus.Load(client.ObjectKeyFromObject(agent))
	if !pruned {
		return false
	}
	return r.clockNow().Sub(recorded.(time.Time)) < usageStatusReprobeInterval
}

func (r *PlatformAgentReconciler) noteSizingStatusEcho(ctx context.Context, agent *agentv1alpha1.PlatformAgent, wanted *agentv1alpha1.SizingStatus) {
	key := client.ObjectKeyFromObject(agent)
	if wanted == nil {
		return
	}
	if agent.Status.Sizing != nil {
		r.prunedSizingStatus.Delete(key)
		r.sizingUtilState.Store(key, wanted.DeepCopy())
		return
	}
	fresh := r.sizingStatusPruned(agent)
	r.prunedSizingStatus.Store(key, r.clockNow())
	r.sizingUtilState.Store(key, wanted.DeepCopy())
	if !fresh {
		logf.FromContext(ctx).Info("the served CRD has no status.sizing; apply this release's CRD to get it, which is probed again after the interval",
			"platformagent", key.String(), "reprobeAfter", usageStatusReprobeInterval.String())
	}
}

func (r *PlatformAgentReconciler) previousSizingStatus(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.SizingStatus {
	if agent.Status.Sizing != nil {
		return agent.Status.Sizing
	}
	if _, wasPruned := r.prunedSizingStatus.Load(client.ObjectKeyFromObject(agent)); wasPruned {
		if saved, ok := r.sizingUtilState.Load(client.ObjectKeyFromObject(agent)); ok {
			return saved.(*agentv1alpha1.SizingStatus)
		}
	}
	return nil
}

func sizingStatusEquivalent(cur, next *agentv1alpha1.SizingStatus) bool {
	if cur == nil && next == nil {
		return true
	}
	if cur == nil || next == nil {
		return false
	}
	if cur.ActiveTier != next.ActiveTier ||
		cur.DesiredTier != next.DesiredTier ||
		cur.Trigger != next.Trigger ||
		cur.LastObservedDimension != next.LastObservedDimension ||
		cur.LastObservedWorkload != next.LastObservedWorkload ||
		!metav1TimePtrEqual(cur.ScaleUpSustainedSince, next.ScaleUpSustainedSince) ||
		!metav1TimePtrEqual(cur.ScaleDownSustainedSince, next.ScaleDownSustainedSince) ||
		!metav1TimePtrEqual(cur.LastTransitionTime, next.LastTransitionTime) {
		return false
	}
	if (cur.LastObservedPeakPct == nil) != (next.LastObservedPeakPct == nil) {
		return false
	}
	if cur.LastObservedPeakPct != nil {
		diff := *cur.LastObservedPeakPct - *next.LastObservedPeakPct
		if diff < 0 {
			diff = -diff
		}
		if diff >= sizingTelemetryWriteDeltaPct {
			return false
		}
	}
	return true
}

func metav1TimePtrEqual(a, b *metav1.Time) bool {
	if a == nil && b == nil {
		return true
	}
	if a == nil || b == nil {
		return false
	}
	return a.Time.Equal(b.Time)
}

func (r *PlatformAgentReconciler) sizingAutoRequeue(agent *agentv1alpha1.PlatformAgent) time.Duration {
	if sizingProfileOf(agent.Spec.Deployment) != sizingProfileAuto {
		return secretEnvReprobeInterval
	}
	if v, ok := r.sizingNextRequeue.Load(client.ObjectKeyFromObject(agent)); ok {
		if d := v.(time.Duration); d > 0 {
			return d
		}
	}
	return sizingUtilizationPollInterval
}

// resolveSizingTier decides the tier this pass renders and writes it to
// status.effectiveSizingTier, status.sizing, and the SizingCappedByQuota condition
// before any builder reads renderedSizingTier,
// so the status is the record of what the pods run even when a later step of
// the pass fails. An explicit profile sets its tier and manual trigger state.
// Under auto, tier selection starts from the active/latched tier, enforces the
// fleet-shape floor, promotes to the lowest relieving tier when sustained
// utilization hits sizingStepUpThresholdPct, and steps down one tier at a time
// after sizingTransitionCooldown when strictly shrinking observed dimensions
// stay at or below sizingStepDownThresholdPct of tier - 1. Quota/LimitRange
// gates charge the active-standby surge pod when the operator can control
// standby cutovers (Recreate deltas otherwise), stalled or refused surges roll
// back without deleting the healthy active broker, and pruned fields are
// tolerated via echo records while settled.
func (r *PlatformAgentReconciler) resolveSizingTier(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	profile := sizingProfileOf(agent.Spec.Deployment)
	latched, _ := parseSizingTier(agent.Status.EffectiveSizingTier)
	tier := specSizingTier(agent.Spec.Deployment)
	capped := sizingCap{}
	var short *sizingShortfall
	var bound *sizingBound
	var refused *sizingRefusal
	var stalled *sizingSurgeStall
	var count int64
	var desired sizingTier
	now := r.clockNow()
	prevStatus := r.previousSizingStatus(agent)
	var nextSizing *agentv1alpha1.SizingStatus

	if profile != sizingProfileAuto {
		desired = tier
		nextSizing = &agentv1alpha1.SizingStatus{
			ActiveTier:  tier.String(),
			DesiredTier: tier.String(),
			Trigger:     sizingTriggerManual,
		}
		if prevStatus != nil {
			nextSizing.LastTransitionTime = prevStatus.LastTransitionTime
			nextSizing.LastObservedPeakPct = prevStatus.LastObservedPeakPct
			nextSizing.LastObservedDimension = prevStatus.LastObservedDimension
			nextSizing.LastObservedWorkload = prevStatus.LastObservedWorkload
		}
		if previous := agent.Status.EffectiveSizingTier; previous != "" && previous != tier.String() {
			t := metav1.NewTime(now.Truncate(time.Second))
			nextSizing.LastTransitionTime = &t
		}
		r.sizingNextRequeue.Delete(client.ObjectKeyFromObject(agent))
		r.sizingUpgradeHeld.Delete(client.ObjectKeyFromObject(agent))
	} else {
		tier = latched
		running := tier
		if refused = r.sizingRefusedStep(ctx, agent, tier); refused != nil {
			from := tier
			tier = refused.rollbackTier
			desired = from
			capped = sizingCap{reason: sizingCappedByQuotaReason, message: fmt.Sprintf(sizingStepRefusedMessageFormat,
				refused.workload, from, refused.quota, refused.message, tier)}
			nextSizing = &agentv1alpha1.SizingStatus{}
			if prevStatus != nil {
				nextSizing = prevStatus.DeepCopy()
			}
			nextSizing.ActiveTier = tier.String()
			nextSizing.DesiredTier = desired.String()
			nextSizing.ScaleUpSustainedSince = nil
			nextSizing.ScaleDownSustainedSince = nil
			t := metav1.NewTime(now.Truncate(time.Second))
			nextSizing.LastTransitionTime = &t
			if nextSizing.Trigger == "" {
				nextSizing.Trigger = sizingTriggerClusterCount
			}
			r.sizingNextRequeue.Delete(client.ObjectKeyFromObject(agent))
			rollbackAutopilot := false
			if tier > sizingTierSmall {
				var typeErr error
				if rollbackAutopilot, typeErr = r.sizingAutopilotForTier(ctx, agent); typeErr != nil {
					return typeErr
				}
			}
			if rollbackAutopilot {
				if err := r.checkSameTierAutopilotUpgrade(ctx, agent, true, r.sizingRunningLimitsClamped(ctx, agent), tier, sizingStep{}, &capped, &short, &bound); err != nil {
					return err
				}
			} else {
				r.sizingUpgradeHeld.Delete(client.ObjectKeyFromObject(agent))
			}
		} else {
			var surgeWait time.Duration
			stalled, surgeWait = r.sizingSurgeStalled(ctx, agent, tier, now)
			if stalled != nil {
				from := tier
				tier = stalled.rollbackTier
				desired = from
				capped = sizingCap{reason: sizingCappedByCapacityReason, message: fmt.Sprintf(sizingSurgeStalledMessageFormat,
					stalled.podName, sizingWorkloadProxy, from, stalled.reason, tier)}
				nextSizing = &agentv1alpha1.SizingStatus{}
				if prevStatus != nil {
					nextSizing = prevStatus.DeepCopy()
				}
				nextSizing.ActiveTier = tier.String()
				nextSizing.DesiredTier = desired.String()
				nextSizing.ScaleUpSustainedSince = nil
				nextSizing.ScaleDownSustainedSince = nil
				t := metav1.NewTime(now.Truncate(time.Second))
				nextSizing.LastTransitionTime = &t
				if nextSizing.Trigger == "" {
					nextSizing.Trigger = sizingTriggerUtilization
				}
				r.sizingNextRequeue.Delete(client.ObjectKeyFromObject(agent))
				rollbackAutopilot := false
				if tier > sizingTierSmall {
					var typeErr error
					if rollbackAutopilot, typeErr = r.sizingAutopilotForTier(ctx, agent); typeErr != nil {
						return typeErr
					}
				}
				if rollbackAutopilot {
					if err := r.checkSameTierAutopilotUpgrade(ctx, agent, true, r.sizingRunningLimitsClamped(ctx, agent), tier, sizingStep{}, &capped, &short, &bound); err != nil {
						return err
					}
				} else {
					r.sizingUpgradeHeld.Delete(client.ObjectKeyFromObject(agent))
				}
			} else {
				observed, countKnown := observedClusterCount(agent)
				if countKnown {
					count = observed
				}
				floor, floorKnown := observedSizingFloor(agent, running)
				autopilot, typeErr := r.sizingAutopilotForTier(ctx, agent)
				if typeErr != nil {
					return typeErr
				}
				clamped := r.sizingRunningLimitsClamped(ctx, agent)
				brokerMismatched := r.hasActiveBrokerAtOtherTier(ctx, agent, autopilot, clamped, running)
				var sample SizingUtilizationSample
				if !brokerMismatched {
					sample = r.sizingSamplesFor(ctx, agent)
				}
				if brokerMismatched {
					// Wait for active-standby cutover to finish before scoring utilization so an
					// older-tier active broker pod's child budget or watermark cannot skew the new tier.
					desired = tier
					nextSizing = &agentv1alpha1.SizingStatus{
						ActiveTier:  tier.String(),
						DesiredTier: desired.String(),
						Trigger:     sizingTriggerClusterCount,
					}
					if prevStatus != nil {
						nextSizing = prevStatus.DeepCopy()
					}
					if floor > desired {
						desired = floor
						nextSizing.DesiredTier = desired.String()
						switch nextSizing.Trigger {
						case "", sizingTriggerManual, sizingTriggerClusterCount:
							nextSizing.Trigger = sizingTriggerClusterCount
						default:
							nextSizing.Trigger = sizingTriggerBoth
						}
					} else {
						nextSizing.DesiredTier = desired.String()
					}
					nextPoll := sizingUtilizationPollInterval
					if surgeWait > 0 {
						nextPoll = minRequeue(nextPoll, surgeWait)
					}
					r.sizingNextRequeue.Store(client.ObjectKeyFromObject(agent), nextPoll)
				} else if !floorKnown && !sample.HasAnyData() {
					// Preserve any standing cap when the event watcher is on (outage
					// or pre-first-poll), or clear it when the watcher is switched off.
					if eventWatcherEnabled(agent) {
						capped = sizingCappedCondition(agent)
					}
					nextSizing = prevStatus
					desired = tier
				} else {
					decision := r.evaluateSizingUtilization(agent, autopilot, clamped, tier, floor, prevStatus, sample, now)
					desired = decision.DesiredTier
					nextSizing = decision.NextStatus

					nextPoll := minRequeue(decision.RequeueAfter, sizingUtilizationPollInterval)
					if surgeWait > 0 {
						nextPoll = minRequeue(nextPoll, surgeWait)
					}
					r.sizingNextRequeue.Store(client.ObjectKeyFromObject(agent), nextPoll)
				}

				if desired != running {
					quotas, err := r.sizingQuotas(ctx, agent)
					if err != nil {
						return err
					}
					ranges, err := r.sizingLimitRanges(ctx, agent)
					if err != nil {
						return err
					}
					waitingOn := ""
					if len(quotas) > 0 || len(ranges) > 0 {
						waitingOn = r.sizingTierUnsettledWorkload(ctx, agent, running)
					}
					heldFor, heldBack := time.Duration(0), false
					if waitingOn == "" && desired > running {
						heldFor, heldBack = r.sizingStepBackHeld(agent)
					}
					classes, answered := []string(nil), true
					if waitingOn == "" && !heldBack {
						classes, answered = r.sizingQuotaPriorityClasses(ctx, agent, quotas)
					}
					// What a step down admitted in this pass and has not rolled
					// yet; the same-tier upgrade check below adds it to its own step.
					var pendingStep sizingStep
					switch {
					case waitingOn != "":
						capped = sizingCappedCondition(agent)
						if agent.Status.Sizing == nil && prevStatus == nil {
							nextSizing = nil
						}
						logf.FromContext(ctx).Info("sizing step held until the running tier's workloads settle",
							"name", agent.Name, "namespace", agent.Namespace, "tier", running.String(), "desired", desired.String(),
							"waitingOn", waitingOn, "clusters", count)
					case heldBack:
						capped = sizingCappedCondition(agent)
						if agent.Status.Sizing == nil && prevStatus == nil {
							nextSizing = nil
						}
						logf.FromContext(ctx).Info("sizing step held after a step back until the hold interval passes",
							"name", agent.Name, "namespace", agent.Namespace, "tier", running.String(), "desired", desired.String(),
							"heldFor", heldFor.Round(time.Second).String(), "holdInterval", sizingStepBackHoldInterval.String(), "clusters", count)
					case !answered:
						capped = sizingCappedCondition(agent)
						if agent.Status.Sizing == nil && prevStatus == nil {
							nextSizing = nil
						}
						logf.FromContext(ctx).Info("sizing step held until admission answers the sizing pods' priority class",
							"name", agent.Name, "namespace", agent.Namespace, "tier", running.String(), "desired", desired.String(),
							"clusters", count)
					default:
						canSurge := r.canControlBroker() && credentialProxyActiveStandby(agent)
						// While the same-tier upgrade is held, the gateway and the
						// shell run below the running tier's Autopilot rows, and a
						// step up also rolls them from there. heldStep is that
						// part, which the tier step does not have.
						held := autopilot && r.isSizingUpgradeHeld(agent)
						templates := map[string]corev1.PodTemplateSpec{}
						if len(ranges) > 0 || held {
							templates = r.sizedPodTemplates(ctx, agent)
						}
						var heldStep sizingStep
						if held {
							heldStep, _ = sizingSameTierAutopilotUpgradeStep(agent, clamped, templates, running)
						}
						if desired > running {
							for candidate := desired; candidate > running; candidate-- {
								if crossed := sizingLimitRangeBound(agent, autopilot, clamped, ranges, templates, candidate); crossed != nil {
									bound, short = crossed, nil
									continue
								}
								tierStep := sizingStepBetweenForRollout(agent, autopilot, clamped, canSurge, running, candidate)
								if held {
									tierStep = sizingStepSum(tierStep, heldStep)
								}
								if shortfall := sizingQuotaShortfallForStep(quotas, classes, tierStep); shortfall != nil {
									short, bound = shortfall, nil
									continue
								}
								tier = candidate
								break
							}
							quotaFmt := sizingCappedByQuotaMessageFormat
							rangeFmt := sizingCappedByLimitRangeMessageFormat
							if !(floorKnown && floor >= desired) {
								quotaFmt = sizingCappedByUtilizationQuotaMessageFormat
								rangeFmt = sizingCappedByUtilizationLimitRangeMessageFormat
							}
							switch {
							case bound != nil:
								capped = sizingCap{reason: sizingCappedByLimitRangeReason, message: fmt.Sprintf(rangeFmt,
									desired, bound.limitRange, bound.scope, bound.bound, bound.key, bound.subject(), running, tier)}
							case short != nil:
								capped = sizingCap{reason: sizingCappedByQuotaReason, message: fmt.Sprintf(quotaFmt,
									desired, short.quota, short.key, running, tier)}
							}
						} else {
							// Step-down: ensure Limits and credential-proxy surge fit quota/LimitRange before rolling.
							if crossed := sizingLimitRangeBoundFor(sizingStepDownContainers(agent, autopilot, held, desired), clamped, ranges, templates); crossed != nil {
								bound = crossed
							} else if shortfall := sizingQuotaShortfall(agent, autopilot, clamped, canSurge, quotas, classes, running, desired); shortfall != nil {
								short = shortfall
							} else {
								tier = desired
								pendingStep = sizingStepBetweenForRollout(agent, autopilot, clamped, canSurge, running, desired)
							}
							switch {
							case bound != nil:
								capped = sizingCap{reason: sizingCappedByLimitRangeReason, message: fmt.Sprintf(sizingCappedByUtilizationLimitRangeMessageFormat,
									desired, bound.limitRange, bound.scope, bound.bound, bound.key, bound.subject(), running, tier)}
							case short != nil:
								capped = sizingCap{reason: sizingCappedByQuotaReason, message: fmt.Sprintf(sizingCappedByUtilizationQuotaMessageFormat,
									desired, short.quota, short.key, running, tier)}
							}
						}
					}
					if tier <= running {
						if err := r.checkSameTierAutopilotUpgrade(ctx, agent, autopilot, clamped, tier, pendingStep, &capped, &short, &bound); err != nil {
							return err
						}
					} else {
						r.sizingUpgradeHeld.Delete(client.ObjectKeyFromObject(agent))
					}
				} else {
					// A watcher outage clears the cluster count and the fleet-shape
					// fields but not remediationsOpen, which the broker reports, so
					// the floor can still be known while the reading that earned a
					// standing cap is gone. With no cluster count and no utilization
					// sample the pass has nothing to judge the cap by: keep it.
					watcherReadingGone := eventWatcherEnabled(agent) && !countKnown && !sample.HasAnyData()
					if _, heldBack := r.sizingStepBackHeld(agent); heldBack || watcherReadingGone {
						capped = sizingCappedCondition(agent)
					}
					if err := r.checkSameTierAutopilotUpgrade(ctx, agent, autopilot, clamped, running, sizingStep{}, &capped, &short, &bound); err != nil {
						return err
					}
					if (floorKnown || sample.HasAnyData()) && agent.Status.Sizing == nil && prevStatus == nil && !sample.HasAnyData() && sizingCappedConditionCurrent(agent, capped) && agent.Status.EffectiveSizingTier == tier.String() {
						// Settled legacy/seeded CR with no utilization data yet: do not force a spurious Status write.
						nextSizing = nil
					}
				}

				if tier != running && nextSizing != nil {
					nextSizing.ActiveTier = tier.String()
					nextSizing.ScaleUpSustainedSince = nil
					nextSizing.ScaleDownSustainedSince = nil
					t := metav1.NewTime(now.Truncate(time.Second))
					nextSizing.LastTransitionTime = &t
				}
			}
		}
	}

	tierSettled := agent.Status.EffectiveSizingTier == tier.String() ||
		(agent.Status.EffectiveSizingTier == "" && r.sizingTierPruned(agent))
	sizingSettled := r.sizingStatusPruned(agent) || sizingStatusEquivalent(agent.Status.Sizing, nextSizing)
	if tierSettled && sizingCappedConditionCurrent(agent, capped) && sizingSettled {
		return nil
	}
	log := logf.FromContext(ctx)
	if previous := agent.Status.EffectiveSizingTier; previous != tier.String() {
		log.Info("sizing tier resolved", "name", agent.Name, "namespace", agent.Namespace, "from", previous, "to", tier.String(), "profile", profile)
		if previous != "" {
			r.recordEvent(agent, corev1.EventTypeNormal, sizingTierChangedReason, fmt.Sprintf(sizingTierChangedMessageFormat, previous, tier, profile))
		}
	}
	if refused != nil {
		log.Info("sizing tier stepped back: admission refused the recreated pod on a ResourceQuota", "name", agent.Name, "namespace", agent.Namespace,
			"workload", refused.workload, "quota", refused.quota, "from", agent.Status.EffectiveSizingTier, "to", tier.String(), "admission", refused.message)
		r.recordEvent(agent, corev1.EventTypeWarning, sizingCappedByQuotaEventReason, capped.message)
	}
	if stalled != nil {
		log.Info("sizing tier rolled back: surge pod stayed Pending past timeout", "name", agent.Name, "namespace", agent.Namespace,
			"pod", stalled.podName, "reason", stalled.reason, "from", agent.Status.EffectiveSizingTier, "to", tier.String())
		r.recordEvent(agent, corev1.EventTypeWarning, sizingCappedByCapacityReason, capped.message)
	}
	if short != nil && !sizingCappedConditionCurrent(agent, capped) {
		log.Info("sizing tier capped by ResourceQuota", "name", agent.Name, "namespace", agent.Namespace,
			"quota", short.quota, "key", short.key, "free", short.free.String(), "adds", short.need.String(), "clusters", count)
		r.recordEvent(agent, corev1.EventTypeWarning, sizingCappedByQuotaEventReason,
			fmt.Sprintf(sizingCappedByQuotaEventFormat, capped.message, count, short.free.String(), short.key, short.need.String()))
	}
	if bound != nil && !sizingCappedConditionCurrent(agent, capped) {
		log.Info("sizing tier capped by LimitRange", "name", agent.Name, "namespace", agent.Namespace,
			"limitRange", bound.limitRange, "scope", bound.scope, "bound", bound.bound, "key", bound.key, "container", bound.container,
			"quantity", bound.quantity.String(), "figure", bound.figure, "clusters", count)
		r.recordEvent(agent, corev1.EventTypeWarning, sizingCappedByLimitRangeEventReason,
			fmt.Sprintf(sizingCappedByLimitRangeEventFormat, capped.message, count, bound.bound, bound.quantity.String(), bound.figure))
	}
	agent.Status.EffectiveSizingTier = tier.String()
	agent.Status.Sizing = nextSizing
	setSizingCappedCondition(agent, capped, metav1.Now())
	if err := r.Status().Update(ctx, agent); err != nil {
		return err
	}
	if refused != nil || stalled != nil {
		r.steppedBackAt.Store(client.ObjectKeyFromObject(agent), now)
	}
	r.noteSizingTierEcho(ctx, agent)
	r.noteSizingStatusEcho(ctx, agent, nextSizing)
	return nil
}

func (r *PlatformAgentReconciler) isSizingUpgradeHeld(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil {
		return false
	}
	_, held := r.sizingUpgradeHeld.Load(client.ObjectKeyFromObject(agent))
	return held
}

// checkSameTierAutopilotUpgrade runs sizingSameTierAutopilotUpgradePreflight
// whenever an auto-sized Autopilot install resolves to medium or fleet without
// stepping up (same-tier steady state, held/capped transition, step-down, or
// refused/stalled rollback). When no prior cap reason is set, a LimitRange or
// ResourceQuota shortfall populates capped/short/bound; an existing cap reason
// is preserved while sizingUpgradeHeld still guards the workload renders.
func (r *PlatformAgentReconciler) checkSameTierAutopilotUpgrade(
	ctx context.Context,
	agent *agentv1alpha1.PlatformAgent,
	autopilot, clamped bool,
	tier sizingTier,
	pending sizingStep,
	capped *sizingCap,
	short **sizingShortfall,
	bound **sizingBound,
) error {
	if !autopilot || tier <= sizingTierSmall {
		r.sizingUpgradeHeld.Delete(client.ObjectKeyFromObject(agent))
		return nil
	}
	upShort, upBound, answered, err := r.sizingSameTierAutopilotUpgradePreflight(ctx, agent, clamped, tier, pending)
	if err != nil {
		return err
	}
	if capped == nil || capped.reason != "" {
		return nil
	}
	switch {
	case !answered:
		*capped = sizingCappedCondition(agent)
	case upBound != nil:
		*bound = upBound
		*capped = sizingCap{reason: sizingCappedByLimitRangeReason, message: fmt.Sprintf(sizingUpgradeCappedByLimitRangeMessageFormat,
			tier, upBound.limitRange, upBound.scope, upBound.bound, upBound.key, upBound.subject())}
	case upShort != nil:
		*short = upShort
		*capped = sizingCap{reason: sizingCappedByQuotaReason, message: fmt.Sprintf(sizingUpgradeCappedByQuotaMessageFormat,
			tier, upShort.quota, upShort.key)}
	}
	return nil
}

// sizingStepDownContainers is the three sized containers as a step down to
// tier renders them. While the same-tier upgrade is held, the gateway sidecar
// and the shell render at the Standard rows, and the same-tier check that
// follows the step down decides whether they take the Autopilot rows.
func sizingStepDownContainers(agent *agentv1alpha1.PlatformAgent, autopilot, held bool, tier sizingTier) []sizedRender {
	containers := renderedSizedContainersAt(agent, autopilot, tier)
	if !held {
		return containers
	}
	standard := renderedSizedContainersAt(agent, false, tier)
	for i := range containers {
		if containers[i].container != credentialProxyContainerName {
			containers[i] = standard[i]
		}
	}
	return containers
}

// sizingSameTierAutopilotUpgradeTargets is the two containers the same-tier
// upgrade moves, at tier's Autopilot rows: the gateway sidecar and the shell.
// The broker is not one: its Autopilot row did not change.
func sizingSameTierAutopilotUpgradeTargets(agent *agentv1alpha1.PlatformAgent, tier sizingTier) []sizedRender {
	return []sizedRender{
		{agentAPIAuthContainerName, renderedAgentAPIAuthResourcesAt(agent.Spec.Deployment, true, tier)},
		{shellSandboxContainerName, renderedShellSandboxResourcesAt(agent, true, tier)},
	}
}

// sizingSameTierAutopilotUpgradeStep computes the net resource increase when
// live gateway (agent-api-auth) or shell (shell-sandbox) templates on an
// Autopilot medium/fleet install still carry pre-upgrade lower requests than
// the current tier's Autopilot rows. Returns hasIncrease=false when neither
// workload exists yet or both already carry at least the Autopilot row.
func sizingSameTierAutopilotUpgradeStep(agent *agentv1alpha1.PlatformAgent, clamped bool, templates map[string]corev1.PodTemplateSpec, tier sizingTier) (sizingStep, bool) {
	step := sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
	for _, target := range sizingSameTierAutopilotUpgradeTargets(agent, tier) {
		tmpl, ok := templates[target.container]
		if !ok {
			continue
		}
		live := sizedContainer(tmpl, target.container)
		if live == nil {
			continue
		}
		// The gateway and the shell are admitted apart, so a reduction on
		// one does not pay for the other's increase.
		containerStep := sizingStep{requests: corev1.ResourceList{}, limits: corev1.ResourceList{}}
		addRenderStep(&containerStep, live.Resources, target.resources, clamped)
		step = sizingStepSum(step, containerStep)
	}
	for _, q := range step.requests {
		if q.Sign() > 0 {
			return step, true
		}
	}
	for _, q := range step.limits {
		if q.Sign() > 0 {
			return step, true
		}
	}
	return step, false
}

// sizingSameTierAutopilotUpgradePreflight checks ResourceQuota and LimitRange
// headroom before an Autopilot medium or fleet install rolls existing gateway
// or shell workloads from pre-upgrade lower requests to the new Autopilot rows.
// When refused (or while PriorityClass admission cannot answer), it marks
// sizingUpgradeHeld so reconcileWorkload and reconcileShellSandbox keep the
// pre-upgrade requests without deleting or disrupting running pods.
//
// pending is a step the same pass already admitted and has not rolled (the
// broker's surge on a step down). The quota must take both, so the check reads
// their sum.
func (r *PlatformAgentReconciler) sizingSameTierAutopilotUpgradePreflight(ctx context.Context, agent *agentv1alpha1.PlatformAgent, clamped bool, tier sizingTier, pending sizingStep) (*sizingShortfall, *sizingBound, bool, error) {
	key := client.ObjectKeyFromObject(agent)
	templates := r.sizedPodTemplates(ctx, agent)
	step, hasIncrease := sizingSameTierAutopilotUpgradeStep(agent, clamped, templates, tier)
	if !hasIncrease {
		r.sizingUpgradeHeld.Delete(key)
		return nil, nil, true, nil
	}
	quotas, err := r.sizingQuotas(ctx, agent)
	if err != nil {
		return nil, nil, false, err
	}
	ranges, err := r.sizingLimitRanges(ctx, agent)
	if err != nil {
		return nil, nil, false, err
	}
	if len(quotas) == 0 && len(ranges) == 0 {
		r.sizingUpgradeHeld.Delete(key)
		return nil, nil, true, nil
	}
	if crossed := sizingLimitRangeBoundFor(sizingSameTierAutopilotUpgradeTargets(agent, tier), clamped, ranges, templates); crossed != nil {
		r.sizingUpgradeHeld.Store(key, struct{}{})
		return nil, crossed, true, nil
	}
	classes, answered := r.sizingQuotaPriorityClasses(ctx, agent, quotas)
	if !answered {
		r.sizingUpgradeHeld.Store(key, struct{}{})
		return nil, nil, false, nil
	}
	if shortfall := sizingQuotaShortfallForStep(quotas, classes, sizingStepSum(step, pending)); shortfall != nil {
		r.sizingUpgradeHeld.Store(key, struct{}{})
		return shortfall, nil, true, nil
	}
	r.sizingUpgradeHeld.Delete(key)
	return nil, nil, true, nil
}

// sizingStepBackHeld reports whether this CR's latch was stepped back
// (sizingRefusedStep) within the last sizingStepBackHoldInterval, and for
// how long the hold has stood. The record is in memory (steppedBackAt), as
// the pruned-field echo's is: an operator restart reads no hold.
func (r *PlatformAgentReconciler) sizingStepBackHeld(agent *agentv1alpha1.PlatformAgent) (time.Duration, bool) {
	recorded, stepped := r.steppedBackAt.Load(client.ObjectKeyFromObject(agent))
	if !stepped {
		return 0, false
	}
	held := r.clockNow().Sub(recorded.(time.Time))
	return held, held < sizingStepBackHoldInterval
}

// sizingStepBackRequeue is how soon the steady-state requeue has to fire for
// the step-back hold: what is left of sizingStepBackHoldInterval while a hold
// stands for this CR (sizingStepBackHeld), so the step the hold delays is
// measured when the interval ends. The hold's end is a time, and a quiet
// namespace sends no event for it: the lower row's workloads settle within
// the interval, and the usage poller writes status only when a counter
// moves, so without this the step would wait for the fifteen-minute requeue.
// With no hold it returns the secret re-read's interval, the ceiling the
// caller already applies, so the min it feeds leaves the caller's value alone.
func (r *PlatformAgentReconciler) sizingStepBackRequeue(agent *agentv1alpha1.PlatformAgent) time.Duration {
	held, heldBack := r.sizingStepBackHeld(agent)
	if !heldBack {
		return secretEnvReprobeInterval
	}
	return sizingStepBackHoldInterval - held
}

// sizingTierPruned reports whether the served CRD has been seen to drop
// status.effectiveSizingTier for this CR within the last
// usageStatusReprobeInterval. A stale record reads false, which is what makes
// the next pass probe the field again.
func (r *PlatformAgentReconciler) sizingTierPruned(agent *agentv1alpha1.PlatformAgent) bool {
	recorded, pruned := r.prunedSizingTier.Load(client.ObjectKeyFromObject(agent))
	if !pruned {
		return false
	}
	return time.Since(recorded.(time.Time)) < usageStatusReprobeInterval
}

// noteSizingTierEcho reads the server's copy of status.effectiveSizingTier
// back after resolveSizingTier's write, which always carries a tier.
// controller-runtime decodes the response into agent through a decoder that
// zeroes the target first, so a field the served CRD does not know comes back
// "" although a tier was just written. An echo without the field is recorded
// with the time, and said once per record; an echo with it clears the record.
func (r *PlatformAgentReconciler) noteSizingTierEcho(ctx context.Context, agent *agentv1alpha1.PlatformAgent) {
	key := client.ObjectKeyFromObject(agent)
	if agent.Status.EffectiveSizingTier != "" {
		r.prunedSizingTier.Delete(key)
		return
	}
	fresh := r.sizingTierPruned(agent)
	r.prunedSizingTier.Store(key, time.Now())
	if !fresh {
		logf.FromContext(ctx).Info("the served CRD has no status.effectiveSizingTier; apply this release's CRD to get it, which is probed again after the interval",
			"platformagent", key.String(), "reprobeAfter", usageStatusReprobeInterval.String())
	}
}
