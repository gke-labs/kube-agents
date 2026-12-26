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
	"fmt"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/memlimit"
)

func bridgeTestPod(agent *agentv1alpha1.PlatformAgent) corev1.PodTemplateSpec {
	return buildPodTemplateSpec(agent, "h", "h", "h", "h", nil, renderOptions{})
}

// provisionedAgent is a next agent whose bus has been provisioned once. The
// rendered bridge is in the pod before that too (#5962); tests use this for
// the settled state.
func provisionedAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	setBusProvisionedCondition(agent, true, "provision-job", metav1.Now())
	return agent
}

func containersNamed(pod corev1.PodTemplateSpec, name string) []corev1.Container {
	var out []corev1.Container
	for _, c := range pod.Spec.Containers {
		if c.Name == name {
			out = append(out, c)
		}
	}
	return out
}

func envIndex(c corev1.Container) map[string]corev1.EnvVar {
	out := map[string]corev1.EnvVar{}
	for _, e := range c.Env {
		out[e.Name] = e
	}
	return out
}

// A stock next install, with no sidecar declared, gets a bridge: the executor
// the gateway routes chat to. Its environment is CI's declaration, rendered:
// the bus address, the static bridge principal and its password, the default
// concurrency, the activity secret, shared-state setup skipped, and the
// executor environment every task-executing sidecar gets.
func TestANextInstallWithNoDeclaredBridgeGetsOne(t *testing.T) {
	agent := provisionedAgent()
	pod := bridgeTestPod(agent)

	bridges := containersNamed(pod, a2aBridgeContainerName)
	if len(bridges) != 1 {
		t.Fatalf("got %d %s containers, want 1", len(bridges), a2aBridgeContainerName)
	}
	b := bridges[0]
	agentC := containersNamed(pod, "platform-agent")[0]
	env := envIndex(b)

	want := map[string]string{
		a2aBridgeNATSURLEnvVar:     a2aNATSClientURL(agent),
		a2aBridgeNATSUserEnvVar:    a2aBridgeUser,
		a2aBridgeConcurrencyEnvVar: strconv.Itoa(a2aRenderedBridgeDefaultConcurrency),
		sharedStateSetupEnvVar:     sharedStateSetupSkip,
	}
	for name, value := range want {
		if env[name].Value != value {
			t.Errorf("%s = %q, want %q", name, env[name].Value, value)
		}
	}
	if ref := env[a2aBridgeNATSPasswordEnvVar].ValueFrom; ref == nil || ref.SecretKeyRef == nil ||
		ref.SecretKeyRef.Name != a2aCredsSecretName(agent) || ref.SecretKeyRef.Key != a2aBridgePasswordKey {
		t.Errorf("NATS_PASSWORD = %+v, want the %s key of %s", env[a2aBridgeNATSPasswordEnvVar], a2aBridgePasswordKey, a2aCredsSecretName(agent))
	}
	if ref := env[a2aActivitySecretEnvVar].ValueFrom; ref == nil || ref.SecretKeyRef == nil || ref.SecretKeyRef.Key != a2aBridgeActivityKey {
		t.Errorf("%s = %+v, want the activity key", a2aActivitySecretEnvVar, env[a2aActivitySecretEnvVar])
	}
	for _, name := range []string{"POD_NAMESPACE", a2aCapabilityRequiredEnvVar} {
		if _, ok := env[name]; !ok {
			t.Errorf("the rendered bridge lacks %s, the executor environment a declared bridge gets", name)
		}
	}
	// The agent's own bus identity names the `agent` principal; the bridge
	// is a different principal and must not carry it.
	if _, ok := env[a2aBusUserEnv]; ok {
		t.Errorf("the rendered bridge carries %s, the agent container's bus identity", a2aBusUserEnv)
	}
	if _, ok := env[a2aBridgeExecutorEnvVar]; ok {
		t.Errorf("the rendered bridge pins %s with no operator setting; the shipped default should decide", a2aBridgeExecutorEnvVar)
	}

	// Never the bus token: the pod's ServiceAccount is the agent's principal.
	for _, m := range b.VolumeMounts {
		if a2aIsBusTokenMount(m) {
			t.Error("the rendered bridge mounts the bus token")
		}
	}
	// The agent's state, which is what the bridge runs Hermes against.
	mounted := map[string]bool{}
	for _, m := range b.VolumeMounts {
		mounted[m.Name] = true
	}
	for _, m := range agentC.VolumeMounts {
		if !a2aIsBusTokenMount(m) && !mounted[m.Name] {
			t.Errorf("the rendered bridge lacks the agent's mount %s", m.Name)
		}
	}
	if !reflect.DeepEqual(b.SecurityContext, agentC.SecurityContext) {
		t.Error("the rendered bridge's securityContext differs from the agent container's")
	}
	// Its own resources, not the agent's (gke-labs#2748).
	if !reflect.DeepEqual(b.Resources, a2aRenderedBridgeDefaultResources()) {
		t.Errorf("the rendered bridge's resources = %+v, want the defaults", b.Resources)
	}
	if b.Image != deriveImageFromOperator(agentC.Image, a2aBridgeImageName) {
		t.Errorf("image = %q, want the agent image's registry and tag under %s", b.Image, a2aBridgeImageName)
	}
}

// With no operator setting the rendered bridge runs the api executor, the
// shipped default and what the next eval lane measures (hack/ci-deploy.sh sets
// no A2A_BRIDGE_EXECUTOR): it carries no BRIDGE_EXECUTOR, and it keeps the
// agent container's non-blank API_SERVER_KEY, which is what the bridge's
// bridgeExecutor requires before it starts. The pod's
// actual container is checked, not a2aRenderedBridgeSettings, so a copy that
// dropped the key would show here even if the settings still listed it.
func TestARenderedBridgeWithNoExecutorSettingRunsTheAPIExecutor(t *testing.T) {
	t.Setenv(a2aBridgeExecutorOperatorEnvVar, "")
	b := containersNamed(bridgeTestPod(provisionedAgent()), a2aBridgeContainerName)[0]
	env := envIndex(b)
	if e, ok := env[a2aBridgeExecutorEnvVar]; ok {
		t.Errorf("the rendered bridge sets %s=%q with no operator setting", a2aBridgeExecutorEnvVar, e.Value)
	}
	if key := env[a2aBridgeAPIServerKeyEnvVar]; strings.TrimSpace(key.Value) == "" && key.ValueFrom == nil {
		t.Errorf("the rendered bridge has no %s, so the bridge would refuse to start", a2aBridgeAPIServerKeyEnvVar)
	}
	if !a2aBridgeRunsAPIExecutor(b) {
		t.Error("the operator does not read the rendered bridge as an api bridge, so it would render no activity hook for it")
	}
}

// A CR that declares its own bridge keeps it, and the operator renders none,
// so the pod never carries two containers of one name.
func TestADeclaredBridgeWins(t *testing.T) {
	agent := a2aTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{
		Name: a2aBridgeContainerName, Image: "registry.example/declared-bridge:1",
		Env: []corev1.EnvVar{{Name: a2aBridgeConcurrencyEnvVar, Value: "5"}},
	}}}
	bridges := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName)
	if len(bridges) != 1 || bridges[0].Image != "registry.example/declared-bridge:1" {
		t.Fatalf("bridges = %+v, want the one declared", bridges)
	}
	if n := a2aBridgeConcurrency(agent); n != 5 {
		t.Errorf("the budget reads %d workers, want the declared 5 alone", n)
	}
}

// The operator settings reach the rendered bridge, and the budget reads the
// same concurrency the bridge runs with.
func TestTheOperatorSettingsReachTheRenderedBridge(t *testing.T) {
	t.Setenv(a2aBridgeImageEnvVar, "registry.example/hermes-bridge:pinned")
	t.Setenv(a2aBridgeConcurrencyOperatorEnvVar, "6")
	t.Setenv(a2aBridgeExecutorOperatorEnvVar, a2aBridgeExecutorAPI)
	agent := provisionedAgent()
	b := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName)[0]
	env := envIndex(b)
	if b.Image != "registry.example/hermes-bridge:pinned" {
		t.Errorf("image = %q, want the override", b.Image)
	}
	if env[a2aBridgeConcurrencyEnvVar].Value != "6" || env[a2aBridgeExecutorEnvVar].Value != a2aBridgeExecutorAPI {
		t.Errorf("concurrency/executor = %q/%q, want 6/api", env[a2aBridgeConcurrencyEnvVar].Value, env[a2aBridgeExecutorEnvVar].Value)
	}
	if n := a2aBridgeConcurrency(agent); n != 6 {
		t.Errorf("the TASKS budget reads %d workers, the bridge runs 6", n)
	}
}

// With no operator setting the rendered bridge runs
// a2aRenderedBridgeDefaultConcurrency workers, Hermes's own gateway pool, and
// the TASKS budget reads the same number rather than the module default a CR
// with no bridge at all would get.
func TestARenderedBridgeAtItsDefaultIsBudgetedAtTheRenderedDefault(t *testing.T) {
	agent := a2aTestAgent()
	if n, capped, defaulted := a2aBridgeWorkers(agent); n != a2aRenderedBridgeDefaultConcurrency || capped || defaulted {
		t.Errorf("a2aBridgeWorkers = %d,%v,%v; want the rendered default %d with no flags", n, capped, defaulted, a2aRenderedBridgeDefaultConcurrency)
	}
}

// The bridge is in the pod from the first render, before the bus is
// provisioned: it waits for the bus instead of exiting, so the pod template
// does not change when provisioning completes and a fresh install rolls the
// agent once (#5962). The TASKS budget counts it from the start too, so the
// first provisioning Job is sized for it and nothing re-renders.
func TestTheRenderedBridgeIsInThePodAndBudgetedFromTheStart(t *testing.T) {
	t.Setenv(a2aBridgeConcurrencyOperatorEnvVar, "6")
	agent := a2aTestAgent()
	if got := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName); len(got) != 1 {
		t.Errorf("before provisioning the pod has %d bridge containers, want 1", len(got))
	}
	if n := a2aBridgeConcurrency(agent); n != 6 {
		t.Errorf("before provisioning the budget reads %d workers, want the 6 the bridge will run", n)
	}
	before := a2aProvisionScript(agent)
	setBusProvisionedCondition(agent, true, "provision-job", metav1.Now())
	if got := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName); len(got) != 1 {
		t.Errorf("after provisioning the pod has %d bridge containers, want 1", len(got))
	}
	if a2aProvisionScript(agent) != before {
		t.Error("the provision script changed when the bus was provisioned; the Job would re-render")
	}
}

// A migration that changes the server count drops BusProvisioned so Ready
// waits for the provision Job after it. The bridge stays in the pod through
// the run, both legs and after Done until that Job completes: dropping it
// rolled the agent pod out and back in on ka-next-4 (#4488 live run).
func TestTheBridgeStaysInThePodThroughABusMigration(t *testing.T) {
	for _, phase := range []busMigrationPhase{busMigrationShrinking, busMigrationConverting, busMigrationRestoring, busMigrationDone} {
		agent := provisionedAgent()
		want := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName)
		if len(want) != 1 {
			t.Fatalf("a provisioned agent has %d bridge containers, want 1", len(want))
		}
		agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationGrow), RunID: "1-1", Phase: string(phase)}
		meta.RemoveStatusCondition(&agent.Status.Conditions, busProvisionedConditionType)
		pod := bridgeTestPod(agent)
		if got := containersNamed(pod, a2aBridgeContainerName); len(got) != 1 {
			t.Errorf("%s: the pod has %d bridge containers with BusProvisioned dropped by the run, want 1", phase, len(got))
		}
		if _, ok := envIndex(containersNamed(pod, a2aAgentContainerName)[0])[a2aActivitySecretEnvVar]; !ok {
			t.Errorf("%s: the agent container lost %s with the bridge kept", phase, a2aActivitySecretEnvVar)
		}
	}
	// A run given up waits, like a first bring-up, for the provision Job
	// that recreates what it did not put back.
	agent := a2aTestAgent()
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationGrow), RunID: "1-1", Phase: string(busMigrationFailed), GivenUp: true}
	if got := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName); len(got) != 0 {
		t.Errorf("a given-up run on an unprovisioned bus has %d bridge containers, want 0", len(got))
	}
}

// The bridge image is swapped in beside the agent's only for the release
// platform-agent repository by tag; a custom repository or a digest pin falls
// back to the image the other release A2A images resolve to.
func TestTheBridgeImageFollowsTheAgentOnlyWhereItCan(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/kube-agents/k8s-operator:v9")
	cases := map[string]string{
		"ghcr.io/gke-labs/kube-agents/platform-agent:abc":      "ghcr.io/gke-labs/kube-agents/hermes-bridge:abc",
		"registry.example/mirror/my-agent:v1":                  "registry.example/kube-agents/hermes-bridge:v9",
		"ghcr.io/gke-labs/kube-agents/platform-agent@sha256:0": "registry.example/kube-agents/hermes-bridge:v9",
	}
	for agentImage, want := range cases {
		if got := a2aBridgeImage(agentImage); got != want {
			t.Errorf("a2aBridgeImage(%q) = %q, want %q", agentImage, got, want)
		}
	}
}

// A refusal for a rendered bridge points at the operator setting that sized it,
// not at a CR sidecar nobody declared.
func TestARefusalForARenderedBridgeNamesTheOperatorSetting(t *testing.T) {
	t.Setenv(a2aBridgeConcurrencyOperatorEnvVar, "8")
	agent := a2aTestAgent()
	status := a2aProvisionRefusalStatus(agent)
	if !strings.Contains(status, a2aBridgeConcurrencyOperatorEnvVar) || strings.Contains(status, "spec.deployment.sidecars") {
		t.Errorf("refusal status = %q; want it to name %s and not a CR sidecar", status, a2aBridgeConcurrencyOperatorEnvVar)
	}
	if !strings.Contains(a2aProvisionScript(agent), a2aBridgeConcurrencyOperatorEnvVar) {
		t.Error("the provision script's notes do not name the operator setting for a rendered bridge")
	}
}

// The refusal an install created before the rendered default meets: no
// operator setting, ten workers, a TASKS stream made at the floor. Its remedy
// must not say that unsetting the setting gets the bridge's own default of 2;
// unset is what it already is, and it runs the rendered default.
func TestARefusalAtTheRenderedDefaultDoesNotOfferUnsetAsALowerCount(t *testing.T) {
	t.Setenv(a2aBridgeConcurrencyOperatorEnvVar, "")
	agent := a2aTestAgent()
	status := a2aProvisionRefusalStatus(agent)
	ten := strconv.Itoa(a2aRenderedBridgeDefaultConcurrency)
	for _, want := range []string{"its default of " + ten, "unset, the rendered bridge runs " + ten} {
		if !strings.Contains(status, want) {
			t.Errorf("refusal status lacks %q:\n%s", want, status)
		}
	}
	if strings.Contains(status, "bridge's default of 2") {
		t.Errorf("refusal status offers the bridge's own default of 2 to a rendered bridge:\n%s", status)
	}
	script := a2aProvisionScript(agent)
	if !strings.Contains(script, "unset, it runs "+ten) || !strings.Contains(script, "or "+ten+" when that is unset") {
		t.Error("the provision script's refusal does not name the rendered default for an unset operator setting")
	}
}

// An operator setting the render cannot read as a count is reported against
// that setting, not against a CR sidecar.
func TestAnUnreadableOperatorSettingIsReportedAgainstItself(t *testing.T) {
	t.Setenv(a2aBridgeConcurrencyOperatorEnvVar, "lots")
	status := a2aProvisionRefusalStatus(a2aTestAgent())
	if !strings.Contains(status, a2aBridgeConcurrencyOperatorEnvVar) || strings.Contains(status, "spec.deployment.sidecars") {
		t.Errorf("refusal status = %q; want the operator setting named, not a CR sidecar", status)
	}
}

// A bridge declared under another name is still a declared bridge, by the
// same rule every other reader uses (it sets BRIDGE_CONCURRENCY), so the
// operator renders no second one beside it.
func TestABridgeDeclaredUnderAnotherNameStillWins(t *testing.T) {
	agent := provisionedAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{
		Name: "my-bridge", Image: "registry.example/bridge:1",
		Env: []corev1.EnvVar{{Name: a2aBridgeConcurrencyEnvVar, Value: "3"}},
	}}}
	if got := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName); len(got) != 0 {
		t.Errorf("the operator rendered a bridge beside one declared as my-bridge (%d containers)", len(got))
	}
	if n := a2aBridgeConcurrency(agent); n != 3 {
		t.Errorf("the budget reads %d workers, want the declared 3 alone", n)
	}
}

// The bridge runs Hermes against the agent's profile state, so it inherits the
// agent container's env: every entry but the dropped names reaches it once,
// value or valueFrom as written. Checked entry by entry, so a duplicated or
// shadowed name fails rather than collapsing in an index.
func TestTheRenderedBridgeCarriesTheAgentsEnvExceptTheDroppedNames(t *testing.T) {
	pod := bridgeTestPod(provisionedAgent())
	b := containersNamed(pod, a2aBridgeContainerName)[0]
	agentC := containersNamed(pod, "platform-agent")[0]
	dropped := a2aBridgeDroppedAgentEnv
	carried := 0
	for _, want := range agentC.Env {
		var got []corev1.EnvVar
		for _, e := range b.Env {
			if e.Name == want.Name {
				got = append(got, e)
			}
		}
		if dropped[want.Name] {
			// The bridge sets some of these itself (NATS_URL, the activity
			// secret), with values that may match the agent's; the drop is
			// held by the tests that name each one.
			continue
		}
		if len(got) != 1 || !reflect.DeepEqual(got[0], want) {
			t.Errorf("the agent's %s reaches the bridge as %+v, want it once as %+v", want.Name, got, want)
			continue
		}
		carried++
	}
	if carried == 0 {
		t.Fatal("no agent env entry reached the bridge; the probe is vacuous")
	}
}

// The bridge binary doesn't need BRIDGE_CONCURRENCY set, so a sidecar running
// the hermes-bridge image under another name, with the key unset or arriving
// through envFrom, is a declared bridge too. Rendering a second one beside it
// would put two listeners on the activity door's port.
func TestABridgeImageUnderAnotherNameWithNoConcurrencyStillWins(t *testing.T) {
	for name, sidecar := range map[string]corev1.Container{
		"key unset": {Name: "my-bridge", Image: "registry.example/hermes-bridge:1"},
		"envFrom": {Name: "my-bridge", Image: "registry.example/kube-agents/hermes-bridge@sha256:" + strings.Repeat("a", 64),
			EnvFrom: []corev1.EnvFromSource{{ConfigMapRef: &corev1.ConfigMapEnvSource{LocalObjectReference: corev1.LocalObjectReference{Name: "bridge-env"}}}}},
	} {
		t.Run(name, func(t *testing.T) {
			agent := provisionedAgent()
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{sidecar}}
			if got := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName); len(got) != 0 {
				t.Errorf("the operator rendered a bridge beside a hermes-bridge image declared as %s (%d containers)", sidecar.Name, len(got))
			}
		})
	}
	// A sidecar on some other image, setting nothing, is not a bridge.
	agent := provisionedAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{Name: "sidecar", Image: "registry.example/log-shipper:1"}}}
	if got := containersNamed(bridgeTestPod(agent), a2aBridgeContainerName); len(got) != 1 {
		t.Errorf("an unrelated sidecar suppressed the rendered bridge (%d containers)", len(got))
	}
}

// An executor value the bridge refuses would crash-loop the whole agent pod, so
// the operator passes through only api; anything else leaves the shipped
// default to decide. That includes cli, which the bridge refuses at start now
// that its image carries no Hermes.
func TestAnUnknownExecutorSettingIsNotRendered(t *testing.T) {
	for value, want := range map[string]string{"api": "api", "cli": "", "CLI": "", "subprocess": "", " cli": ""} {
		t.Run(value, func(t *testing.T) {
			t.Setenv(a2aBridgeExecutorOperatorEnvVar, value)
			b := containersNamed(bridgeTestPod(provisionedAgent()), a2aBridgeContainerName)[0]
			got, ok := envIndex(b)[a2aBridgeExecutorEnvVar]
			if want == "" && ok {
				t.Errorf("%s=%q rendered %s=%q; the bridge refuses it", a2aBridgeExecutorOperatorEnvVar, value, a2aBridgeExecutorEnvVar, got.Value)
			}
			if want != "" && got.Value != want {
				t.Errorf("%s = %q, want %q", a2aBridgeExecutorEnvVar, got.Value, want)
			}
		})
	}
}

// An operator still setting the retired cli executor says so where the
// install's owner looks: a Warning Event on the PlatformAgent, with a fixed
// message that names the setting and what runs instead. Unset, api, another
// refused value, and a CR that declares its own bridge get none.
func TestTheRetiredCliSettingIsAWarningEventOnThePlatformAgent(t *testing.T) {
	declared := a2aTestAgent()
	declared.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{Name: a2aBridgeContainerName, Image: "registry.example/declared-bridge:1"}}}
	for _, tc := range []struct {
		name, setting string
		agent         *agentv1alpha1.PlatformAgent
		want          bool
	}{
		{"cli", a2aBridgeExecutorRetiredCLI, a2aTestAgent(), true},
		{"unset", "", a2aTestAgent(), false},
		{"api", a2aBridgeExecutorAPI, a2aTestAgent(), false},
		{"another refused value", "subprocess", a2aTestAgent(), false},
		{"cli with a declared bridge", a2aBridgeExecutorRetiredCLI, declared, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(a2aBridgeExecutorOperatorEnvVar, tc.setting)
			rec := record.NewFakeRecorder(4)
			r := &PlatformAgentReconciler{Recorder: rec}
			r.recordRetiredBridgeExecutor(tc.agent)
			select {
			case e := <-rec.Events:
				if !tc.want {
					t.Fatalf("an Event was written: %s", e)
				}
				for _, want := range []string{corev1.EventTypeWarning, reasonBridgeExecutorRetired, a2aBridgeExecutorOperatorEnvVar + "=cli", "runs the api executor"} {
					if !strings.Contains(e, want) {
						t.Errorf("Event %q does not carry %q", e, want)
					}
				}
			default:
				if tc.want {
					t.Fatal("no Event was written")
				}
			}
		})
	}
	// No recorder (the golden harness, most tests): nothing to write to, no panic.
	t.Setenv(a2aBridgeExecutorOperatorEnvVar, a2aBridgeExecutorRetiredCLI)
	(&PlatformAgentReconciler{}).recordRetiredBridgeExecutor(a2aTestAgent())
}

// An unreadable operator concurrency is reported in the provision script's
// note against the operator setting, not against a CR sidecar.
func TestTheProvisionNoteForAnUnreadableSettingNamesIt(t *testing.T) {
	t.Setenv(a2aBridgeConcurrencyOperatorEnvVar, "lots")
	script := a2aProvisionScript(a2aTestAgent())
	if !strings.Contains(script, "NOTE: the operator's "+a2aBridgeConcurrencyOperatorEnvVar) || strings.Contains(script, "NOTE: a spec.deployment.sidecars entry sets") {
		t.Error("the provision script's read note does not name the operator setting for a rendered bridge")
	}
}

// A refused executor value is recorded as logged, once per value, so the
// typo shows up in the operator log instead of only as the bridge's start line.
// Unset and the accepted value are not refusals; the retired cli is one.
func TestARefusedExecutorSettingIsLoggedOnce(t *testing.T) {
	for _, v := range []string{"", a2aBridgeExecutorAPI} {
		t.Setenv(a2aBridgeExecutorOperatorEnvVar, v)
		a2aRenderedBridgeExecutor()
		if _, logged := a2aRefusedBridgeExecutors.Load(v); logged {
			t.Errorf("%q was logged as refused", v)
		}
	}
	t.Setenv(a2aBridgeExecutorOperatorEnvVar, a2aBridgeExecutorRetiredCLI)
	if got := a2aRenderedBridgeExecutor(); got != "" {
		t.Fatalf("the retired cli executor rendered %q", got)
	}
	if _, logged := a2aRefusedBridgeExecutors.Load(a2aBridgeExecutorRetiredCLI); !logged {
		t.Error("the retired cli executor was not logged as refused")
	}
	t.Setenv(a2aBridgeExecutorOperatorEnvVar, "Cli-refused-once")
	if got := a2aRenderedBridgeExecutor(); got != "" {
		t.Fatalf("a refused value rendered %q", got)
	}
	if _, logged := a2aRefusedBridgeExecutors.Load("Cli-refused-once"); !logged {
		t.Error("the refused value was not logged")
	}
}

// The rendered bridge no longer copies the agent container's resources: that
// doubled a next pod's requests and left it unschedulable on a cluster sized
// for today (gke-labs#2748). With the defaults its requests are a quarter of
// the agent container's or less (an eighth before the request was raised to
// be livable under an Autopilot clamp).
func TestTheRenderedBridgeDoesNotDoubleThePodsRequests(t *testing.T) {
	pod := bridgeTestPod(provisionedAgent())
	b := containersNamed(pod, a2aBridgeContainerName)[0]
	agentC := containersNamed(pod, "platform-agent")[0]
	for _, name := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
		bridge, agent := b.Resources.Requests[name], agentC.Resources.Requests[name]
		if agent.IsZero() {
			t.Fatalf("the agent container requests no %s; the comparison is vacuous", name)
		}
		if bridge.MilliValue()*4 > agent.MilliValue() {
			t.Errorf("the bridge requests %s %s, more than a quarter of the agent container's %s", bridge.String(), name, agent.String())
		}
	}
	if err := a2aBridgeResourcesRefusal(a2aRenderedBridgeDefaultResources()); err != nil {
		t.Errorf("the defaults fail the override's own check: %v", err)
	}
}

// A2A_BRIDGE_RESOURCES replaces the defaults whole, for a cli install or one
// that needs more. A value the operator can't use (not JSON, or a request
// above its limit) is ignored and logged once, and the defaults stand.
func TestTheBridgeResourcesSettingOverridesTheDefaults(t *testing.T) {
	t.Setenv(a2aBridgeResourcesOperatorEnvVar, `{"requests":{"cpu":"500m","memory":"2Gi"},"limits":{"memory":"5Gi"}}`)
	got := containersNamed(bridgeTestPod(provisionedAgent()), a2aBridgeContainerName)[0].Resources
	if q := got.Requests[corev1.ResourceMemory]; q.String() != "2Gi" {
		t.Errorf("memory request = %s, want the setting's 2Gi", q.String())
	}
	if q := got.Limits[corev1.ResourceMemory]; q.String() != "5Gi" {
		t.Errorf("memory limit = %s, want the setting's 5Gi", q.String())
	}
	if _, ok := got.Limits[corev1.ResourceCPU]; ok {
		t.Error("the setting is used whole, but a default CPU limit was merged into it")
	}

	for _, bad := range []string{"lots", `{"requests":{"memory":"1Gi"},"limits":{"memory":"512Mi"}}`, `{"cpu":"1"}`, `{"request":{"memory":"1Gi"}}`, `{}`,
		`{"requests":{"cpu":"-1"}}`, `{"limits":{"foo":"1"}}`, `{"requests":{"example.com/gpu":"1"}}`,
		`{"limits":{"memory":"0"}}`, `{"limits":{"memory":"1Gi"},"claims":[{"name":"x"}]}`,
		`{"requests":{"cpu":"10E"}}`,
		`{"requests":{"cpu":"500m"}}{"limits":{"memory":"5Gi"}}`, `{"requests":{"cpu":"500m"}} trailing`,
		`{"requests":{"cpu":"500m"}}}`, `{"requests":{"cpu":"500m"}}]`} {
		t.Run(bad, func(t *testing.T) {
			t.Setenv(a2aBridgeResourcesOperatorEnvVar, bad)
			got := containersNamed(bridgeTestPod(provisionedAgent()), a2aBridgeContainerName)[0].Resources
			if !reflect.DeepEqual(got, a2aRenderedBridgeDefaultResources()) {
				t.Errorf("an unusable setting rendered %+v, want the defaults", got)
			}
			if _, logged := a2aRefusedBridgeResources.Load(bad); !logged {
				t.Error("the unusable setting was not logged")
			}
		})
	}
}

// An operator that still sets the retired cli executor renders the api bridge
// at the api size. It used to copy the agent container's resources for a
// bridge that ran a hermes chat per task; the rendered bridge runs none, so
// the copy would only double the pod's requests again (gke-labs#2748). An
// override the operator can't use changes nothing, and a usable one still wins.
func TestAnOperatorStillSettingCliRendersTheAPIBridgeAtItsOwnSize(t *testing.T) {
	t.Setenv(a2aBridgeExecutorOperatorEnvVar, a2aBridgeExecutorRetiredCLI)
	for name, value := range map[string]string{"unset": "", "unusable": `{"limits":{"foo":"1"}}`} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(a2aBridgeResourcesOperatorEnvVar, value)
			b := containersNamed(bridgeTestPod(provisionedAgent()), a2aBridgeContainerName)[0]
			if !reflect.DeepEqual(b.Resources, a2aRenderedBridgeDefaultResources()) {
				t.Errorf("with the cli setting and the override %s the bridge got %+v, want the api defaults", name, b.Resources)
			}
			if e, ok := envIndex(b)[a2aBridgeExecutorEnvVar]; ok {
				t.Errorf("the rendered bridge sets %s=%q, which the bridge refuses at start", a2aBridgeExecutorEnvVar, e.Value)
			}
			if !a2aBridgeRunsAPIExecutor(b) {
				t.Error("the operator does not read the rendered bridge as an api bridge")
			}
		})
	}
	t.Setenv(a2aBridgeResourcesOperatorEnvVar, `{"requests":{"memory":"2Gi"},"limits":{"memory":"5Gi"}}`)
	b := containersNamed(bridgeTestPod(provisionedAgent()), a2aBridgeContainerName)[0]
	if q := b.Resources.Limits[corev1.ResourceMemory]; q.String() != "5Gi" {
		t.Errorf("with a usable override the bridge has a memory limit of %s, want the override's 5Gi", q.String())
	}
}

// The agent container's API_SERVER_KEY can come from an AgentPlugin's env, and
// a blank or unresolvable one would switch the bridge to cli, which the api
// defaults can't hold. The bridge sets its own key instead of inheriting it,
// so whatever the agent container carries, the bridge runs api, is sized for
// api, and its executor, sizing and activity hook agree.
func TestAPluginsAPIServerKeyDoesNotReachTheBridge(t *testing.T) {
	agentC := containersNamed(bridgeTestPod(provisionedAgent()), "platform-agent")[0]
	for name, key := range map[string]corev1.EnvVar{
		"blank": {Name: a2aBridgeAPIServerKeyEnvVar, Value: " "},
		"valueFrom": {Name: a2aBridgeAPIServerKeyEnvVar, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
			LocalObjectReference: corev1.LocalObjectReference{Name: "plugin-secret"}, Key: "k", Optional: ptr.To(true)}}},
	} {
		t.Run(name, func(t *testing.T) {
			c := agentC.DeepCopy()
			replaced := false
			for i := range c.Env {
				if c.Env[i].Name == a2aBridgeAPIServerKeyEnvVar {
					c.Env[i] = key
					replaced = true
				}
			}
			if !replaced {
				t.Fatalf("the agent container carries no %s; the probe is vacuous", a2aBridgeAPIServerKeyEnvVar)
			}
			b := buildA2ABridgeContainer(provisionedAgent(), *c)
			var keys []corev1.EnvVar
			for _, e := range b.Env {
				if e.Name == a2aBridgeAPIServerKeyEnvVar {
					keys = append(keys, e)
				}
			}
			if len(keys) != 1 || keys[0].Value != loopbackAgentAPIKey || keys[0].ValueFrom != nil {
				t.Errorf("the bridge's %s = %+v, want the bridge's own %q once", a2aBridgeAPIServerKeyEnvVar, keys, loopbackAgentAPIKey)
			}
			if !a2aBridgeRunsAPIExecutor(b) {
				t.Error("the bridge would run cli")
			}
			if !reflect.DeepEqual(b.Resources, a2aRenderedBridgeDefaultResources()) {
				t.Errorf("the bridge got %+v, want the api defaults", b.Resources)
			}
		})
	}
}

// The bridge's debugging switch for error text on TASKS is never on by
// configuration: an AgentPlugin's env that sets it reaches the agent container
// but not the bridge, and the bridge's own "false" also beats an envFrom key.
func TestAPluginCannotTurnOnTheBridgesErrorText(t *testing.T) {
	c := containersNamed(bridgeTestPod(provisionedAgent()), "platform-agent")[0].DeepCopy()
	c.Env = append(c.Env, corev1.EnvVar{Name: a2aBridgeDebugErrorTextEnvVar, Value: "true"})
	c.EnvFrom = append(c.EnvFrom, corev1.EnvFromSource{ConfigMapRef: &corev1.ConfigMapEnvSource{LocalObjectReference: corev1.LocalObjectReference{Name: "plugin-env"}}})
	b := buildA2ABridgeContainer(provisionedAgent(), *c)
	var got []corev1.EnvVar
	for _, e := range b.Env {
		if e.Name == a2aBridgeDebugErrorTextEnvVar {
			got = append(got, e)
		}
	}
	if len(got) != 1 || got[0].Value != "false" || got[0].ValueFrom != nil {
		t.Errorf("the bridge's %s = %+v, want its own \"false\" once", a2aBridgeDebugErrorTextEnvVar, got)
	}
}

// The gateway's busy-notice threshold is the bridge's worker count: the turn
// that finds every worker taken is the first one told it waits. It follows
// the rendered bridge's default and the operator setting that sizes it, and a
// declared bridge's own count; the operator's A2A_BUSY_NOTICE_AT overrides
// all three, and a value that is not a count falls back instead of reaching
// a gateway that would refuse it at boot.
func TestTheBusyNoticeThresholdIsTheBridgeWorkerCount(t *testing.T) {
	rendered := func(agent *agentv1alpha1.PlatformAgent) string {
		t.Helper()
		dep := buildA2AGatewayDeployment(agent)
		for _, e := range dep.Spec.Template.Spec.Containers[0].Env {
			if e.Name == a2aBusyNoticeAtEnvVar {
				return e.Value
			}
		}
		t.Fatalf("the gateway Deployment does not render %s", a2aBusyNoticeAtEnvVar)
		return ""
	}
	if got := rendered(a2aTestAgent()); got != strconv.Itoa(a2aRenderedBridgeDefaultConcurrency) {
		t.Errorf("default threshold = %q, want the rendered bridge's %d", got, a2aRenderedBridgeDefaultConcurrency)
	}

	t.Setenv(a2aBridgeConcurrencyOperatorEnvVar, "4")
	if got := rendered(a2aTestAgent()); got != "4" {
		t.Errorf("threshold with the bridge at 4 workers = %q, want 4", got)
	}

	declared := a2aTestAgent()
	declared.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Sidecars: []corev1.Container{{
		Name: a2aBridgeContainerName, Image: "registry.example/declared-bridge:1",
		Env: []corev1.EnvVar{{Name: a2aBridgeConcurrencyEnvVar, Value: "3"}},
	}}}
	if got := rendered(declared); got != "3" {
		t.Errorf("threshold with a declared 3-worker bridge = %q, want 3", got)
	}

	t.Setenv(a2aBusyNoticeAtEnvVar, "7")
	if got := rendered(declared); got != "7" {
		t.Errorf("threshold with the operator override = %q, want 7", got)
	}
	for _, bad := range []string{"0", "-2", "junk"} {
		t.Setenv(a2aBusyNoticeAtEnvVar, bad)
		if got := rendered(declared); got != "3" {
			t.Errorf("threshold with override %q = %q, want the worker count 3", bad, got)
		}
	}
}

// The rendered bridge is sized for GKE Autopilot without Pod bursting, which
// sets each limit to its request: the pinned pair, the requests inside the 1
// to 6.5 GiB per vCPU band Autopilot admits unchanged, and the memory limit
// handed to the binary through the Downward API from the container's own
// limits.memory, so the bridge's Go soft limit follows whichever figure the
// cluster admitted. The reference names no container, so it reads the
// bridge's limit and not the agent container's.
func TestTheRenderedBridgeIsSizedForAnAutopilotClamp(t *testing.T) {
	b := containersNamed(bridgeTestPod(provisionedAgent()), a2aBridgeContainerName)[0]
	want := corev1.ResourceRequirements{
		Requests: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse("250m"),
			corev1.ResourceMemory: resource.MustParse("512Mi"),
		},
		Limits: corev1.ResourceList{
			corev1.ResourceCPU:    resource.MustParse("1"),
			corev1.ResourceMemory: resource.MustParse("1Gi"),
		},
	}
	if !reflect.DeepEqual(b.Resources, want) {
		t.Errorf("resources = %+v, want %+v", b.Resources, want)
	}
	if err := autopilotRequestsBandCheck(b.Resources); err != nil {
		t.Error(err)
	}

	var refs []*corev1.ResourceFieldSelector
	for _, e := range b.Env {
		if e.Name == a2aBridgeMemoryLimitEnvVar {
			if e.ValueFrom == nil {
				t.Fatalf("%s = %q, want a resourceFieldRef", e.Name, e.Value)
			}
			refs = append(refs, e.ValueFrom.ResourceFieldRef)
		}
	}
	if len(refs) != 1 || refs[0] == nil || refs[0].Resource != "limits.memory" || refs[0].ContainerName != "" {
		t.Errorf("%s = %+v, want exactly one resourceFieldRef to this container's limits.memory", a2aBridgeMemoryLimitEnvVar, refs)
	}
}

// An agent container that carries BRIDGE_MEMORY_LIMIT_BYTES of its own (a
// plugin's env, a hand-set value) does not reach the bridge: the bridge's
// own Downward API reference is the one entry, so the soft limit is read from
// the bridge's container and not from a number someone wrote.
func TestAnAgentsMemoryLimitVariableDoesNotReachTheBridge(t *testing.T) {
	agentC := containersNamed(bridgeTestPod(provisionedAgent()), a2aAgentContainerName)[0]
	agentC.Env = append(agentC.Env, corev1.EnvVar{Name: a2aBridgeMemoryLimitEnvVar, Value: "1"})
	b := buildA2ABridgeContainer(provisionedAgent(), agentC)
	var got []corev1.EnvVar
	for _, e := range b.Env {
		if e.Name == a2aBridgeMemoryLimitEnvVar {
			got = append(got, e)
		}
	}
	if len(got) != 1 || got[0].ValueFrom == nil || got[0].ValueFrom.ResourceFieldRef == nil {
		t.Errorf("the bridge's %s = %+v, want the bridge's own resourceFieldRef once", a2aBridgeMemoryLimitEnvVar, got)
	}
	if slices.ContainsFunc(b.Env, func(e corev1.EnvVar) bool { return e.Name == a2aBridgeMemoryLimitEnvVar && e.Value == "1" }) {
		t.Error("the agent's hand-set value reached the bridge")
	}
}

// GOMEMLIMIT is applied by the Go runtime before main, ahead of the limit the
// bridge derives from its own container, and the agent container's env is
// assembled from the plugins' spec.Env: a plugin's GOMEMLIMIT on the Python
// agent must not become the bridge's soft limit. Only the env channel is
// filtered by name; EnvFrom is copied as the agent's.
func TestAnAgentsGoMemLimitDoesNotReachTheBridge(t *testing.T) {
	agentC := containersNamed(bridgeTestPod(provisionedAgent()), a2aAgentContainerName)[0]
	agentC.Env = append(agentC.Env, corev1.EnvVar{Name: memlimit.GoMemLimitEnv, Value: "1"})
	b := buildA2ABridgeContainer(provisionedAgent(), agentC)
	if slices.ContainsFunc(b.Env, func(e corev1.EnvVar) bool { return e.Name == memlimit.GoMemLimitEnv }) {
		t.Errorf("the agent's %s reached the bridge, where the runtime would apply it over the derived limit", memlimit.GoMemLimitEnv)
	}
	if !slices.ContainsFunc(b.Env, func(e corev1.EnvVar) bool {
		return e.Name == a2aBridgeMemoryLimitEnvVar && e.ValueFrom != nil && e.ValueFrom.ResourceFieldRef != nil
	}) {
		t.Errorf("the bridge's %s resourceFieldRef is missing; the derived limit has nothing to read", a2aBridgeMemoryLimitEnvVar)
	}
}

// A bridge declared on the CR binds its pre-created intake durable as the
// rendered one does (#4173): the bridge principal is refused creating it, so
// without the flag it would wait out its bind window and exit. Another
// sidecar gets nothing.
func TestADeclaredBridgeBindsThePreCreatedIntake(t *testing.T) {
	got := a2aExecutorSidecarEnv([]corev1.Container{
		{Name: a2aBridgeContainerName, Image: "example.com/hermes-bridge:v1",
			Env: []corev1.EnvVar{{Name: a2aBridgeDurablePrecreatedEnvVar, Value: "false"}}},
		{Name: "log-shipper", Image: "example.com/fluent-bit:v1"},
	})
	value := func(c corev1.Container) (string, bool) {
		for _, e := range c.Env {
			if e.Name == a2aBridgeDurablePrecreatedEnvVar {
				return e.Value, true
			}
		}
		return "", false
	}
	if v, ok := value(got[0]); !ok || v != "true" {
		t.Errorf("the declared bridge's %s = %q (set %v), want \"true\"", a2aBridgeDurablePrecreatedEnvVar, v, ok)
	}
	if v, ok := value(got[1]); ok {
		t.Errorf("a sidecar that isn't the bridge got %s=%q", a2aBridgeDurablePrecreatedEnvVar, v)
	}
}

// TestTheBridgeIsToldTheChannelsAnIncidentMayName: the rendered bridge names
// the CR's Slack and Google Chat home channels and the projected learned
// Slack and Google Chat homes' files, which an incident write must name before the bridge
// stores it (a2a/hermes-bridge/report_incident.go); with no chat armed it
// names none, and an inherited copy of any of them is dropped.
func TestTheBridgeIsToldTheChannelsAnIncidentMayName(t *testing.T) {
	envOf := func(env []corev1.EnvVar) map[string]string {
		out := map[string]string{}
		for _, e := range env {
			out[e.Name] = e.Value
		}
		return out
	}
	got := envOf(a2aBridgeIncidentEnv(chatAgent()))
	want := map[string]string{
		a2aBridgeIncidentSlackHomeEnvVar: "C0SEEDED",
		a2aBridgeIncidentSlackFileEnvVar: agentChatHomeDir + "/" + homeChannelProjectionKey,
		a2aBridgeIncidentGchatHomeEnvVar: "spaces/SEEDED",
		a2aBridgeIncidentGchatFileEnvVar: agentChatHomeDir + "/" + homeChannelProjectionGchatKey,
	}
	if len(got) != len(want) {
		t.Fatalf("incident env = %v, want %v", got, want)
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %q, want %q", k, got[k], v)
		}
	}
	if env := a2aBridgeIncidentEnv(a2aTestAgent()); len(env) != 0 {
		t.Errorf("an install with no chat names %v", env)
	}
	for _, name := range []string{a2aBridgeIncidentSlackHomeEnvVar, a2aBridgeIncidentGchatHomeEnvVar, a2aBridgeIncidentSlackFileEnvVar, a2aBridgeIncidentGchatFileEnvVar} {
		if !a2aBridgeDroppedAgentEnv[name] {
			t.Errorf("%s inherited from the agent container would reach the bridge", name)
		}
	}
}

// autopilotRequestsBandCheck says whether the requests pair sits in the band
// GKE Autopilot admits unchanged (autopilotMinMemoryBytesPerVCPU to
// autopilotMaxMemoryBytesPerVCPU per vCPU), and whether each request is at
// or under its limit, so a no-burst clamp of the limits onto the requests
// leaves a pod the manifest describes.
func autopilotRequestsBandCheck(r corev1.ResourceRequirements) error {
	cpu, mem := r.Requests.Cpu(), r.Requests.Memory()
	if cpu.IsZero() || mem.IsZero() {
		return fmt.Errorf("requests = %+v, want both cpu and memory set", r.Requests)
	}
	perVCPU := mem.Value() * 1000 / cpu.MilliValue()
	if perVCPU < autopilotMinMemoryBytesPerVCPU || perVCPU > autopilotMaxMemoryBytesPerVCPU {
		return fmt.Errorf("requests %s CPU and %s memory are %.2f GiB per vCPU, outside the %d to %.1f GiB per vCPU GKE Autopilot admits unchanged",
			cpu, mem, float64(perVCPU)/float64(bytesPerGiB), autopilotMinMemoryBytesPerVCPU/bytesPerGiB, float64(autopilotMaxMemoryBytesPerVCPU)/float64(bytesPerGiB))
	}
	for name, req := range r.Requests {
		if lim, ok := r.Limits[name]; ok && req.Cmp(lim) > 0 {
			return fmt.Errorf("the %s request %s is above its limit %s", name, req.String(), lim.String())
		}
	}
	return nil
}
