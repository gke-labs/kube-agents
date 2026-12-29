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
	"encoding/json"
	"fmt"
	"io"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/memlimit"
)

// The Hermes bridge, rendered by the operator.
//
// The bridge is the platform agent's executor on the bus: it consumes
// a2a.tasks.platform.*.in, runs Hermes, and publishes the result. Until this
// file, it existed only as a sidecar the CR declared on spec.deployment.sidecars,
// and only CI declared one (hack/ci-deploy.sh), so a stock `next` install had no
// executor and answered nothing. The bridge is release surface now, so the
// operator renders it beside the agent container on every install.
//
// A CR that declares its own bridge sidecar keeps it: the declared one wins and
// the operator renders none (a2aBridgeDeclared says what counts as declared), so
// an install that already carries one does not get two bridges.
//
// The rendered container is the agent container with the bridge's own settings
// on top, exactly as ci-deploy.sh built the declared one: the agent's env and
// mounts (from when the bridge ran Hermes itself against the agent's profile
// state; its image is the bridge binary alone now and it reaches Hermes over
// loopback, so the copy is wider than it needs and is kept as it was),
// its securityContext, pull policy and envFrom (not its resources, which are
// the bridge's own: a2aRenderedBridgeResources); then the bus address,
// the static `bridge` principal's password, the concurrency, the activity
// secret and AGENT_SHARED_STATE_SETUP=skip. It never gets the bus token: the
// pod's ServiceAccount is the agent's principal, and the bridge authenticates
// with its own password for exactly that reason (bridgeIdentity).

const (
	// a2aBridgeContainerName is the bridge's container name, rendered or
	// declared. A CR sidecar under this name is the declared bridge.
	a2aBridgeContainerName = "hermes-bridge"

	// a2aBridgeImageEnvVar overrides the rendered bridge's image. Unset, the
	// image is derived from the agent container's: the bridge is published
	// beside the platform-agent image under the same tag, and the card wait
	// asks the agent container's session-kv server for an endpoint of the
	// same release (a2a/docs/hermes-bridge.md, "Where it runs"), so it takes
	// the agent image's registry and tag.
	a2aBridgeImageEnvVar = "A2A_BRIDGE_IMAGE"
	a2aBridgeImageName   = "hermes-bridge"

	// platformAgentImageName is the release agent image's repository name,
	// the one the bridge image is published beside.
	platformAgentImageName = "platform-agent"

	// a2aAgentContainerName is the agent container the bridge is rendered from.
	a2aAgentContainerName = platformAgentContainerName

	// a2aBridgeExecutorRetiredCLI is the subprocess executor's name, which
	// A2A_BRIDGE_EXECUTOR used to accept. The bridge image carries no Hermes
	// to run a child per task and the bridge refuses the value at start
	// (executorRetiredCLI in a2a/cmd/hermes-bridge/main.go), so the operator
	// refuses it too, by name, and renders the api bridge.
	a2aBridgeExecutorRetiredCLI = "cli"

	// reasonBridgeExecutorRetired is the Warning Event on a PlatformAgent
	// whose operator still sets A2A_BRIDGE_EXECUTOR=cli: the install asked
	// for one executor and runs another, and a log line in the operator is
	// not where its owner looks. The message is fixed, so the recorder folds
	// the repeats of every reconcile into one Event.
	reasonBridgeExecutorRetired  = "BridgeExecutorRetired"
	bridgeExecutorRetiredMessage = "the operator sets " + a2aBridgeExecutorOperatorEnvVar + "=" + a2aBridgeExecutorRetiredCLI + ", which is no longer supported: the hermes-bridge image carries no Hermes to run a subprocess per task. The rendered bridge runs the " + a2aBridgeExecutorAPI + " executor at its default resources. Remove the setting from the operator's environment"

	// a2aRenderedBridgeDefaultConcurrency is the rendered bridge's worker
	// count when the operator sets none: the size of the pool Hermes's own
	// gateway runs model turns on today (gateway/run.py, ThreadPoolExecutor
	// max_workers=10, at the pinned hermes-agent tag), so moving chat onto the
	// bridge does not narrow it. The bridge binary's own default (2,
	// a2aBridgeDefaultConcurrency) still applies to a sidecar the CR declares
	// without setting it. At the default maxSessions the TASKS budget for 10
	// workers is above the 64-consumer floor, so an install whose TASKS stream
	// was created before this at the floor is refused by the provision Job
	// with the remedy named (recreate TASKS or lower maxSessions).
	a2aRenderedBridgeDefaultConcurrency = 10

	// a2aBridgeResourcesOperatorEnvVar overrides the rendered bridge's
	// resources: a corev1.ResourceRequirements in JSON, used whole. Unset, or
	// not one the operator can use, the bridge gets
	// a2aRenderedBridgeDefaultResources (a2aRenderedBridgeResources).
	a2aBridgeResourcesOperatorEnvVar = "A2A_BRIDGE_RESOURCES"

	// a2aBridgeConcurrencyOperatorEnvVar sets the rendered bridge's
	// BRIDGE_CONCURRENCY: an operator setting, like the other next-only
	// knobs, since no CR field carries it. Unset, the bridge's own default.
	// Read with the same rule as a declared sidecar's value
	// (a2aBridgeConcurrencyOf).
	a2aBridgeConcurrencyOperatorEnvVar = "A2A_BRIDGE_CONCURRENCY"

	// a2aBridgeExecutorOperatorEnvVar pins the rendered bridge's
	// BRIDGE_EXECUTOR. The bridge runs one executor, api, so the setting has
	// one accepted value and nothing to choose between; it is still read so a
	// value an install carries from before is answered in the log rather
	// than ignored silently (a2aRenderedBridgeExecutor). Unset, the bridge's
	// shipped default decides (api, since the operator sets the bridge's
	// API_SERVER_KEY), and the next eval lane leaves it unset so it measures
	// that default.
	a2aBridgeExecutorOperatorEnvVar = "A2A_BRIDGE_EXECUTOR"

	// The bridge's own environment contract (a2a/cmd/hermes-bridge/main.go),
	// spelled here because the operator cannot import that module.
	a2aBridgeNATSURLEnvVar      = "NATS_URL"
	a2aBridgeNATSUserEnvVar     = "NATS_USER"
	a2aBridgeNATSPasswordEnvVar = "NATS_PASSWORD"

	// a2aBridgeMemoryLimitEnvVar carries the bridge container's memory limit
	// in bytes, written by the Downward API from the container's own
	// limits.memory (a2aBridgeMemoryLimitResource), which the bridge turns
	// into the Go runtime's soft memory limit (nine tenths of it; an explicit
	// GOMEMLIMIT wins), as the manager does from OPERATOR_MEMORY_LIMIT_BYTES.
	// Read from the container itself so it follows whatever the bridge is
	// rendered with (the defaults or A2A_BRIDGE_RESOURCES), and on Autopilot
	// the limit the cluster
	// admitted rather than the one written here. With no memory limit
	// rendered the Downward API reports the node's allocatable memory.
	a2aBridgeMemoryLimitEnvVar   = "BRIDGE_MEMORY_LIMIT_BYTES"
	a2aBridgeMemoryLimitResource = "limits.memory"

	// The channels this install's chat backend serves, which an incident
	// write over the incident route must name before the bridge stores it
	// (a2a/hermes-bridge/report_incident.go): the CR's Slack and Google
	// Chat home channels, and the projected files a gateway's learned Slack
	// and Google Chat homes are read from. Rendered only when there is one, and set here
	// rather than inherited, so an AgentPlugin's env cannot widen them.
	a2aBridgeIncidentSlackHomeEnvVar = "A2A_BRIDGE_SLACK_HOME_CHANNEL"
	a2aBridgeIncidentGchatHomeEnvVar = "A2A_BRIDGE_GCHAT_HOME_CHANNEL"
	a2aBridgeIncidentSlackFileEnvVar = "A2A_BRIDGE_SLACK_HOME_FILE"
	a2aBridgeIncidentGchatFileEnvVar = "A2A_BRIDGE_GCHAT_HOME_FILE"

	// The rendered bridge's default pair; a2aRenderedBridgeDefaultResources
	// says how they were sized. Named so the install prerequisites page's
	// check can read them (tests/test_quota_preflight.py).
	a2aRenderedBridgeCPURequest    = "250m"
	a2aRenderedBridgeMemoryRequest = "512Mi"
	a2aRenderedBridgeCPULimit      = "1"
	a2aRenderedBridgeMemoryLimit   = "1Gi"

	// a2aBusyNoticeAtEnvVar is the gateway's busy-notice threshold: how many
	// fixed-route tasks have to be ahead of a new turn before the gateway
	// says the system is busy (Config.BusyNoticeAt in a2a/gateway). Read from
	// the CONTROLLER's environment and rendered onto the gateway under the
	// same name, the override shape A2A_STRICT_EVENTS_WRITER has, since no CR
	// field carries it. Unset, or not a count of at least one, the render
	// uses the bridge's worker count (a2aBusyNoticeAt says why).
	a2aBusyNoticeAtEnvVar = "A2A_BUSY_NOTICE_AT"
)

// a2aBridgeDeclared reports whether the CR declares its own bridge sidecar:
// one named hermes-bridge, any sidecar whose env sets BRIDGE_CONCURRENCY (which
// is how every other reader of a declared bridge identifies one: the TASKS
// budget, the activity hook, a2aExecutorSidecarEnv), or any sidecar running the
// hermes-bridge image. The bridge binary doesn't need BRIDGE_CONCURRENCY set,
// so the image catches one that leaves it unset or takes it through envFrom.
// Missing any of these would render a second bridge beside the declared one,
// and the two would fight over the activity door's port.
func a2aBridgeDeclared(agent *agentv1alpha1.PlatformAgent) bool {
	if agent == nil || agent.Spec.Deployment == nil {
		return false
	}
	// Only the sidecars the render keeps: one left out under an operator
	// container's name is not in the pod, so it is no bridge (#9120).
	return slices.ContainsFunc(keptCRSidecars(agent), a2aIsBridgeSidecar)
}

// a2aIsBridgeSidecar reports whether a declared sidecar is the bridge: by its
// container name, its BRIDGE_CONCURRENCY, or its image.
func a2aIsBridgeSidecar(c corev1.Container) bool {
	if c.Name == a2aBridgeContainerName {
		return true
	}
	if _, set := a2aBridgeConcurrencyValue(c); set {
		return true
	}
	return imageRepositoryName(c.Image) == a2aBridgeImageName
}

// a2aBridgeRendered reports whether the operator renders the bridge for this
// agent: the agent carries its next-only wiring, and the CR declares no bridge
// of its own.
func a2aBridgeRendered(agent *agentv1alpha1.PlatformAgent) bool {
	return !a2aBridgeDeclared(agent)
}

// a2aBridgeInPod reports whether the rendered bridge is in the pod: from the
// first render, whether or not the bus is provisioned yet. Until it is, the
// bridge waits for the bus and its runtime-state bucket instead of exiting
// (waitForBus in a2a/hermes-bridge), and the agent pod is Ready meanwhile:
// the agent's own API serves without the bus, and BusProvisioned says the bus
// is not there yet. It used to be withheld until BusProvisioned, which put the
// bridge in the pod template a pass after the provisioning Job and so rolled
// the agent Deployment a second time on every fresh install (#5962). The TASKS
// budget counts the bridge from the first render too (a2aBridgeSidecars).
//
// One exception, from the bus migration (#4488): a run given up has the
// provision Job recreate, empty, the streams it did not put back, so the
// bridge leaves the pod until the bus is provisioned again and comes back to
// the recreated streams, rather than hold the ones the run gave up on. A run
// in progress keeps the bridge: the streams come through it. The record goes
// when the stack is torn down, so a later bring-up is a first render again.
func a2aBridgeInPod(agent *agentv1alpha1.PlatformAgent) bool {
	if !a2aBridgeRendered(agent) {
		return false
	}
	run := agent.Status.BusMigration
	return !(run != nil && run.GivenUp && !busProvisioned(agent))
}

// a2aRenderedBridgeSettings is the part of the rendered bridge's environment
// that the render-time readers (the TASKS budget, the activity hook) look at,
// built without the agent container: those readers run where the pod has not
// been built. The full container (buildA2ABridgeContainer) carries the same
// values, so the two cannot disagree about what they read.
func a2aRenderedBridgeSettings() []corev1.EnvVar {
	env := []corev1.EnvVar{
		{Name: a2aBridgeConcurrencyEnvVar, Value: a2aRenderedBridgeConcurrency()},
		// Copied from the agent container in the real render; the value
		// is the agent's constant, which is what selects the api executor
		// when BRIDGE_EXECUTOR is unset.
		{Name: a2aBridgeAPIServerKeyEnvVar, Value: loopbackAgentAPIKey},
	}
	if executor := a2aRenderedBridgeExecutor(); executor != "" {
		env = append(env, corev1.EnvVar{Name: a2aBridgeExecutorEnvVar, Value: executor})
	}
	return env
}

// a2aRenderedBridgeExecutor is the operator's A2A_BRIDGE_EXECUTOR when it is
// the one the bridge accepts (api), else "". The bridge refuses any other
// value at startup, before it dials the bus, and the container would
// crash-loop the whole agent pod; a refused value is therefore treated as
// unset, so the shipped default, api, decides. That includes cli, which the
// setting accepted while the bridge image carried Hermes
// (a2aBridgeExecutorRetiredCLI): an install that still sets it gets the api
// bridge, a different executor (and so a different persona) than the one it
// asked for, and the log line says so by name; the reconciler also writes a
// Warning Event on the PlatformAgent (recordRetiredBridgeExecutor). Each
// refused value is logged once.
func a2aRenderedBridgeExecutor() string {
	switch v := os.Getenv(a2aBridgeExecutorOperatorEnvVar); v {
	case "", a2aBridgeExecutorAPI:
		return v
	case a2aBridgeExecutorRetiredCLI:
		if _, seen := a2aRefusedBridgeExecutors.LoadOrStore(v, true); !seen {
			logf.Log.WithName("platformagent-controller").Info(
				"Ignoring "+a2aBridgeExecutorOperatorEnvVar+"="+a2aBridgeExecutorRetiredCLI+": the cli executor is no longer supported, because the bridge image carries no Hermes to run a subprocess per task. The rendered bridge runs "+a2aBridgeExecutorAPI+"; remove the setting",
				"value", v)
		}
		return ""
	default:
		if _, seen := a2aRefusedBridgeExecutors.LoadOrStore(v, true); !seen {
			logf.Log.WithName("platformagent-controller").Info(
				"Ignoring "+a2aBridgeExecutorOperatorEnvVar+": the bridge accepts only "+a2aBridgeExecutorAPI+", so the rendered bridge runs its shipped default",
				"value", v)
		}
		return ""
	}
}

// recordRetiredBridgeExecutor writes reasonBridgeExecutorRetired on an agent
// whose bridge the operator renders while its own environment still asks for
// the retired cli executor. A CR that declares its own bridge is not told:
// the operator setting does not reach that sidecar.
func (r *PlatformAgentReconciler) recordRetiredBridgeExecutor(agent *agentv1alpha1.PlatformAgent) {
	if os.Getenv(a2aBridgeExecutorOperatorEnvVar) != a2aBridgeExecutorRetiredCLI || !a2aBridgeRendered(agent) {
		return
	}
	r.recordEvent(agent, corev1.EventTypeWarning, reasonBridgeExecutorRetired, bridgeExecutorRetiredMessage)
}

// a2aRefusedBridgeExecutors holds each refused A2A_BRIDGE_EXECUTOR value
// already logged, so a reconcile loop logs a typo once rather than per pass.
var a2aRefusedBridgeExecutors sync.Map

// a2aRenderedBridgeConcurrency is the rendered bridge's BRIDGE_CONCURRENCY:
// the operator setting when it is set, else a2aRenderedBridgeDefaultConcurrency.
// An invalid operator value is passed through as written, so the budget and
// the bridge fall back the same way they do for a declared sidecar's.
func a2aRenderedBridgeConcurrency() string {
	if v := os.Getenv(a2aBridgeConcurrencyOperatorEnvVar); v != "" {
		return v
	}
	return strconv.Itoa(a2aRenderedBridgeDefaultConcurrency)
}

// a2aBusyNoticeAt is the gateway's A2A_BUSY_NOTICE_AT: the operator's own
// A2A_BUSY_NOTICE_AT when it is a count of at least one, else the bridge's
// worker count for this CR (a2aBridgeConcurrency, the number the TASKS budget
// reads: the rendered bridge's, 10 by default, or a declared sidecar's). The
// fixed addressee's executor runs that many tasks at once, so a turn with
// that many ahead of it is the first one that waits, and that is when the
// notice says so. A value that is not a count falls back rather than passing
// through: the gateway refuses one at boot, and a typo in an informational
// knob must not crash-loop the gateway.
func a2aBusyNoticeAt(agent *agentv1alpha1.PlatformAgent) string {
	if v := os.Getenv(a2aBusyNoticeAtEnvVar); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 1 {
			return strconv.Itoa(n)
		}
	}
	return strconv.Itoa(a2aBridgeConcurrency(agent))
}

// a2aBridgeSidecars is every sidecar the bridge readers consider: the CR's
// declared ones, plus the rendered bridge's settings when the operator renders
// it. The TASKS budget and the activity hook read this rather than
// spec.deployment.sidecars, so a rendered bridge is budgeted and hooked
// exactly like a declared one.
func a2aBridgeSidecars(agent *agentv1alpha1.PlatformAgent) []corev1.Container {
	return a2aBridgeSidecarsWhen(agent, a2aBridgeRendered(agent))
}

// a2aBridgeSidecarsInPod is a2aBridgeSidecars as the pod has them now: the
// rendered bridge only once it is in the pod (a2aBridgeInPod). The activity
// hook reads this, so the agent is not configured to post to a bridge door
// that is not there yet.
func a2aBridgeSidecarsInPod(agent *agentv1alpha1.PlatformAgent) []corev1.Container {
	return a2aBridgeSidecarsWhen(agent, a2aBridgeInPod(agent))
}

func a2aBridgeSidecarsWhen(agent *agentv1alpha1.PlatformAgent, withRendered bool) []corev1.Container {
	var out []corev1.Container
	if agent != nil && agent.Spec.Deployment != nil {
		out = append(out, keptCRSidecars(agent)...)
	}
	if withRendered {
		out = append(out, corev1.Container{Name: a2aBridgeContainerName, Env: a2aRenderedBridgeSettings()})
	}
	return out
}

// a2aBridgeImage is the rendered bridge's image: the operator override; or,
// when the agent runs the release platform-agent image by tag, that image with
// its last path segment swapped for the bridge's (same registry, same commit);
// or else the image the other release A2A images resolve to
// (a2aReleaseImage). The swap is only sound for the stock repository name and
// a tag: a custom repository has no bridge published beside it, and a digest
// names one build the swap cannot carry over (it would fall back to :latest).
func a2aBridgeImage(agentImage string) string {
	if override := os.Getenv(a2aBridgeImageEnvVar); override != "" {
		return override
	}
	if imageRepositoryName(agentImage) == platformAgentImageName && imageRefHasTag(agentImage) {
		return deriveImageFromOperator(agentImage, a2aBridgeImageName)
	}
	return a2aReleaseImage(a2aBridgeImageEnvVar, a2aBridgeImageName)
}

// imageRepositoryName is a reference's last path segment without its tag or
// digest: "platform-agent" for ghcr.io/x/platform-agent:v1.
func imageRepositoryName(ref string) string {
	name := ref
	if i := strings.LastIndex(name, "/"); i >= 0 {
		name = name[i+1:]
	}
	if i := strings.IndexAny(name, ":@"); i >= 0 {
		name = name[:i]
	}
	return name
}

// a2aBridgeOwnEnv is what the bridge sets for itself, on top of the agent's
// env. The names are dropped from the copied agent env first, so the agent's
// own values for them (its bus user, its shared-state role) cannot leak in.
func a2aBridgeOwnEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	env := []corev1.EnvVar{
		{Name: sharedStateSetupEnvVar, Value: sharedStateSetupSkip},
		{Name: a2aBridgeNATSURLEnvVar, Value: a2aNATSClientURL(agent)},
		{Name: a2aBridgeNATSUserEnvVar, Value: a2aBridgeUser},
		{Name: a2aBridgeNATSPasswordEnvVar, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
			LocalObjectReference: corev1.LocalObjectReference{Name: a2aCredsSecretName(agent)},
			Key:                  a2aBridgePasswordKey,
		}}},
		{Name: a2aBridgeConcurrencyEnvVar, Value: a2aRenderedBridgeConcurrency()},
		// The intake binds the durable the provision Job created (#4173).
		{Name: a2aBridgeDurablePrecreatedEnvVar, Value: "true"},
		a2aActivitySecretEnv(agent),
		// The bearer the agent's API server accepts (the managed .env pins the
		// same). Set here rather than inherited: the agent container's entry
		// can come from an AgentPlugin's env, and a blank or unresolvable one
		// would leave the bridge without the key it refuses to start without.
		{Name: a2aBridgeAPIServerKeyEnvVar, Value: loopbackAgentAPIKey},
		// This container's own memory limit, not the agent container's: no
		// containerName, so the kubelet resolves it against the container
		// the variable is in.
		{Name: a2aBridgeMemoryLimitEnvVar, ValueFrom: &corev1.EnvVarSource{ResourceFieldRef: &corev1.ResourceFieldSelector{
			Resource: a2aBridgeMemoryLimitResource,
		}}},
		// Off, whatever an AgentPlugin or an envFrom source says.
		{Name: a2aBridgeDebugErrorTextEnvVar, Value: "false"},
	}
	if executor := a2aRenderedBridgeExecutor(); executor != "" {
		env = append(env, corev1.EnvVar{Name: a2aBridgeExecutorEnvVar, Value: executor})
	}
	env = append(env, a2aBridgeIncidentEnv(agent)...)
	return env
}

// a2aBridgeIncidentEnv names the channels an incident write may name: the
// CR's Slack and Google Chat homes, and the projected learned homes (the
// projection is mounted into the agent container, whose mounts the bridge
// copies, whenever Slack or Google Chat is armed).
func a2aBridgeIncidentEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	var env []corev1.EnvVar
	if a2aSlackArmed(agent) {
		if home := a2aSlackHomeChannel(agent); home != "" {
			env = append(env, corev1.EnvVar{Name: a2aBridgeIncidentSlackHomeEnvVar, Value: home})
		}
		env = append(env, corev1.EnvVar{Name: a2aBridgeIncidentSlackFileEnvVar, Value: agentChatHomeDir + "/" + homeChannelProjectionKey})
	}
	if a2aChatArmed(agent) {
		if home := strings.TrimSpace(agent.Spec.Integration.GoogleChat.HomeChannel); home != "" {
			env = append(env, corev1.EnvVar{Name: a2aBridgeIncidentGchatHomeEnvVar, Value: home})
		}
		env = append(env, corev1.EnvVar{Name: a2aBridgeIncidentGchatFileEnvVar, Value: agentChatHomeDir + "/" + homeChannelProjectionGchatKey})
	}
	return env
}

// a2aBridgeDebugErrorTextEnvVar is the bridge's debugging switch that adds a
// failed tool call's error text to its activity entry on TASKS. Error text is
// free text a tool wrote and can carry a value it was handed, so it is not a
// customer setting: the rendered bridge drops any inherited copy (an
// AgentPlugin's env reaches the agent container unfiltered) and sets it false
// itself, which also overrides an envFrom key. A maintainer turns it on by
// editing the Deployment with the operator paused; a sidecar the CR declares
// as its own bridge is the CR author's container and keeps its own env.
const a2aBridgeDebugErrorTextEnvVar = "BRIDGE_DEBUG_ERROR_TEXT"

// a2aBridgeDroppedAgentEnv are agent env names the bridge must not inherit:
// its own settings (replaced above, API_SERVER_KEY and the debug switch among
// them, so no plugin value blanks its key or turns on error text), the
// agent's bus identity, which names the `agent` principal and its inbox rather
// than the bridge's, and GOMEMLIMIT, which the Go runtime applies before main
// and which would otherwise let a plugin's value on the Python agent container
// override the soft limit the bridge derives from its own admitted memory
// limit. A bridge-specific GOMEMLIMIT belongs in a2aBridgeOwnEnv.
var a2aBridgeDroppedAgentEnv = map[string]bool{
	a2aBridgeDebugErrorTextEnvVar:    true,
	sharedStateSetupEnvVar:           true,
	a2aBridgeNATSURLEnvVar:           true,
	a2aBridgeNATSUserEnvVar:          true,
	a2aBridgeNATSPasswordEnvVar:      true,
	a2aBridgeConcurrencyEnvVar:       true,
	a2aBridgeDurablePrecreatedEnvVar: true,
	a2aBridgeExecutorEnvVar:          true,
	a2aActivitySecretEnvVar:          true,
	a2aBusUserEnv:                    true,
	a2aBridgeAPIServerKeyEnvVar:      true,
	a2aBridgeMemoryLimitEnvVar:       true,
	memlimit.GoMemLimitEnv:           true,
	a2aBridgeIncidentSlackHomeEnvVar: true,
	a2aBridgeIncidentGchatHomeEnvVar: true,
	a2aBridgeIncidentSlackFileEnvVar: true,
	a2aBridgeIncidentGchatFileEnvVar: true,
}

// buildA2ABridgeContainer renders the bridge from the finished agent
// container. Called after every mount the agent container gets, so the copy is
// of what the agent actually runs with; the bus token is then removed, since
// the bridge never holds it, and the schedule destinations table is added.
func buildA2ABridgeContainer(agent *agentv1alpha1.PlatformAgent, agentContainer corev1.Container) corev1.Container {
	return buildA2ABridgeContainerExcluding(agent, agentContainer, nil)
}

// buildA2ABridgeContainerExcluding renders the bridge from the finished agent
// container while omitting any environment variable listed in excludedEnv
// (such as variables contributed by AgentPlugin specs, which belong only on
// the agent container and not on hermes-bridge).
func buildA2ABridgeContainerExcluding(agent *agentv1alpha1.PlatformAgent, agentContainer corev1.Container, excludedEnv map[string]bool) corev1.Container {
	env := make([]corev1.EnvVar, 0, len(agentContainer.Env))
	for _, e := range agentContainer.Env {
		if !a2aBridgeDroppedAgentEnv[e.Name] && !excludedEnv[e.Name] {
			env = append(env, e)
		}
	}
	env = append(env, a2aBridgeOwnEnv(agent)...)

	mounts := make([]corev1.VolumeMount, 0, len(agentContainer.VolumeMounts))
	for _, m := range agentContainer.VolumeMounts {
		if !a2aIsBusTokenMount(m) {
			mounts = append(mounts, m)
		}
	}
	// The schedule destinations table, the bridge's own mount: the agent
	// container does not carry it (platformagent_schedule_destinations.go).
	if scheduleDestinationsMounted(agent) {
		mounts = append(mounts, scheduleDestinationsMount(agentScheduleDestinationsDir))
	}

	c := corev1.Container{
		Name:            a2aBridgeContainerName,
		Image:           a2aBridgeImage(agentContainer.Image),
		ImagePullPolicy: agentContainer.ImagePullPolicy,
		Env:             env,
		EnvFrom:         agentContainer.EnvFrom,
		VolumeMounts:    mounts,
		SecurityContext: agentContainer.SecurityContext.DeepCopy(),
	}
	c.Resources = a2aRenderedBridgeResources()
	return c
}

// a2aRenderedBridgeDefaultResources sizes the rendered bridge for the api
// executor, the default: a Go relay to the agent container's API server, where
// the turn itself runs. Measured idle at 1m CPU and 4-5Mi on three next
// installs (gke-labs#2748). The request is sized to be livable as a ceiling
// at the rendered default concurrency (a2aRenderedBridgeDefaultConcurrency),
// because GKE Autopilot without Pod bursting sets each limit to its request.
// The measured figures behind the pair, and what the request holds at that
// concurrency, are stated once in a2a/docs/hermes-bridge.md ("It has its own
// resources") and not repeated here. The bridge sets its Go soft memory limit
// from whichever of the two the cluster admitted (a2aBridgeMemoryLimitEnvVar).
// The pair sits in
// the 1 to 6.5 GiB per vCPU band Autopilot admits unchanged, so adding it
// to the agent pod, whose total requests Autopilot evaluates, does not pull
// the pod out of the band on its own.
func a2aRenderedBridgeDefaultResources() corev1.ResourceRequirements {
	return corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(a2aRenderedBridgeCPURequest),
			corev1.ResourceMemory: resource.MustParse(a2aRenderedBridgeMemoryRequest),
		},
		Limits: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse(a2aRenderedBridgeCPULimit),
			corev1.ResourceMemory: resource.MustParse(a2aRenderedBridgeMemoryLimit),
		},
	}
}

// a2aRenderedBridgeResources is the rendered bridge's resources. The
// operator's A2A_BRIDGE_RESOURCES wins when it reads as exactly one usable
// ResourceRequirements (a2aBridgeResourcesRefusal); a value it can't use is
// logged once and ignored. Otherwise the bridge gets
// a2aRenderedBridgeDefaultResources rather than a copy of the agent
// container's, which doubled the agent pod's requests and left next pods
// unschedulable on clusters sized for today (gke-labs#2748). The copy
// survived that change for a bridge pinned to the cli executor, which ran a
// hermes chat per task; that executor is gone, and with it the one case that
// needed the agent container's size.
func a2aRenderedBridgeResources() corev1.ResourceRequirements {
	fallback := a2aRenderedBridgeDefaultResources()
	raw := os.Getenv(a2aBridgeResourcesOperatorEnvVar)
	if raw == "" {
		return fallback
	}
	// Strict, and exactly one value: a misspelled key that decoded to nothing
	// would render the bridge with no resources at all, and anything after
	// the first value (a second object, a stray closer, text) would be
	// dropped unread.
	var r corev1.ResourceRequirements
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.DisallowUnknownFields()
	err := dec.Decode(&r)
	if err == nil {
		if extra := dec.Decode(new(json.RawMessage)); extra != io.EOF {
			err = fmt.Errorf("it has content after the first JSON value")
		}
	}
	if err == nil {
		err = a2aBridgeResourcesRefusal(r)
	}
	if err != nil {
		if _, seen := a2aRefusedBridgeResources.LoadOrStore(raw, true); !seen {
			logf.Log.WithName("platformagent-controller").Info(
				"Ignoring "+a2aBridgeResourcesOperatorEnvVar+": it is not a usable ResourceRequirements in JSON, so the rendered bridge gets the resources it would get without it",
				"value", raw, "error", err.Error())
		}
		return fallback
	}
	return r
}

// a2aBridgeResourcesRefusal says why the API server would refuse r on the
// bridge container, or why it would leave the bridge unsized, or nil. The
// rules are the credential proxy override's (ValidateCredentialProxyResources):
// cpu, memory and ephemeral-storage only, no negative quantity, no zero limit,
// no quantity past what an int64 carries, no claims, and no request above its
// limit. The proxy's Autopilot warnings and floor are its own and not
// carried. A value the server refuses would fail every agent Deployment
// update, so it is caught here and refused instead.
func a2aBridgeResourcesRefusal(r corev1.ResourceRequirements) error {
	if len(r.Requests) == 0 && len(r.Limits) == 0 {
		return fmt.Errorf("it sets neither requests nor limits")
	}
	if len(r.Claims) > 0 {
		return fmt.Errorf("claims are not supported on the bridge")
	}
	// Requests before limits, names in order, so a value with two faults is
	// always refused for the same one.
	for _, sl := range []struct {
		side string
		list corev1.ResourceList
	}{{"request", r.Requests}, {"limit", r.Limits}} {
		side, list := sl.side, sl.list
		for _, name := range sortedResourceNames(list) {
			q := list[name]
			if !slices.Contains(acceptedContainerResourceNames, name) {
				return fmt.Errorf("%s is not cpu, memory or ephemeral-storage", name)
			}
			if q.Sign() < 0 {
				return fmt.Errorf("the %s %s %s is negative", name, side, q.String())
			}
			if side == "limit" && q.IsZero() {
				return fmt.Errorf("the %s limit is zero", name)
			}
			// Past int64 the scheduler and kubelet read a wrapped figure,
			// zero or negative, so the quantity isn't what was written.
			if slices.Contains(byteCountResources, name) && q.Cmp(maxByteCount) > 0 {
				return fmt.Errorf("the %s %s %s is more bytes than an int64 holds", name, side, q.String())
			}
			if name == corev1.ResourceCPU && q.Cmp(*maxCPUMilli) > 0 {
				return fmt.Errorf("the cpu %s %s is more millicores than an int64 holds", side, q.String())
			}
		}
	}
	for name, req := range r.Requests {
		if lim, ok := r.Limits[name]; ok && req.Cmp(lim) > 0 {
			return fmt.Errorf("the %s request %s is above its limit %s", name, req.String(), lim.String())
		}
	}
	return nil
}

// a2aRefusedBridgeResources holds each refused A2A_BRIDGE_RESOURCES value
// already logged.
var a2aRefusedBridgeResources sync.Map
