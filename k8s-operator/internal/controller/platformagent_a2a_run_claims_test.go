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
	"strings"
	"testing"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	runClaimsTestOperator = "ghcr.io/gke-labs/kube-agents/k8s-operator:0.50.0"
	runClaimsTestGateway  = "ghcr.io/gke-labs/kube-agents/a2a-gateway:0.50.0"
	runClaimsTestBroker   = "ghcr.io/gke-labs/kube-agents/credential-proxy:0.50.0"
)

// runClaimsTestEnv clears every image override and sets OPERATOR_IMAGE.
func runClaimsTestEnv(t *testing.T, operatorImage string) {
	t.Helper()
	for _, name := range []string{a2aGatewayImageEnvVar, credentialProxyImageEnvVar, platformAgentImageEnvVar} {
		t.Setenv(name, "")
	}
	t.Setenv(operatorImageEnvVar, operatorImage)
	setRunningOperatorImage(t, operatorImage)
}

// setRunningOperatorImage records image as the operator pod's own for the
// test, and restores what was recorded before.
func setRunningOperatorImage(t *testing.T, image string) {
	t.Helper()
	prior := runningOperatorImageRef()
	SetRunningOperatorImage(image)
	t.Cleanup(func() { SetRunningOperatorImage(prior) })
}

func runClaimsTestAgent(on *bool) *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: on}}
	return agent
}

// gatewayMintEnv is A2A_MINT_RUN_CLAIMS on the rendered gateway, and whether
// it is there at all.
func gatewayMintEnv(t *testing.T, agent *agentv1alpha1.PlatformAgent) (string, bool) {
	t.Helper()
	v, n := envValueCount(buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env, a2aMintRunClaimsEnvVar)
	if n > 1 {
		t.Fatalf("the gateway carries %s %d times", a2aMintRunClaimsEnvVar, n)
	}
	return v, n == 1
}

// TestTheRunClaimsSwitchIsOffUnlessSet: unset or false renders no
// A2A_MINT_RUN_CLAIMS, so the gateway is the one an install had, and the
// verdict carries no condition.
func TestTheRunClaimsSwitchIsOffUnlessSet(t *testing.T) {
	runClaimsTestEnv(t, runClaimsTestOperator)
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no harness":  a2aTestAgent(),
		"no field":    runClaimsTestAgent(nil),
		"field false": runClaimsTestAgent(ptr.To(false)),
	} {
		t.Run(name, func(t *testing.T) {
			if v, set := gatewayMintEnv(t, agent); set {
				t.Errorf("the gateway carries %s=%q, want it absent", a2aMintRunClaimsEnvVar, v)
			}
			if v := runClaimsDecide(agent); v.requested || v.on || v.reason != "" {
				t.Errorf("verdict %+v, want none", v)
			}
		})
	}
}

// TestTheRunClaimsSwitchRendersOnDerivedImages: on, with both images the
// ones the operator derives from OPERATOR_IMAGE, renders exactly "true" and
// reports Enabled. A mirrored install counts as derived: the chart puts
// global.imageRegistry on OPERATOR_IMAGE, PLATFORM_AGENT_IMAGE and the CR's
// spec.deployment.image alike (kube-agents.imageRepository keeps the last
// path segment under the registry), so the gateway and broker derived from
// the mirror's operator ref are the ones rendered.
func TestTheRunClaimsSwitchRendersOnDerivedImages(t *testing.T) {
	for _, c := range []struct {
		name, operator, agentImage, crImage, crTag, gateway, broker string
	}{
		{name: "published", operator: runClaimsTestOperator, gateway: runClaimsTestGateway, broker: runClaimsTestBroker},
		{
			name:       "mirror, as the chart renders it",
			operator:   "registry.example/mirror/k8s-operator:0.50.0",
			agentImage: "registry.example/mirror/platform-agent:0.50.0",
			crImage:    "registry.example/mirror/platform-agent", crTag: "0.50.0",
			gateway: "registry.example/mirror/a2a-gateway:0.50.0",
			broker:  "registry.example/mirror/credential-proxy:0.50.0",
		},
		{
			name:     "mirror with a port, operator only",
			operator: "mirror.corp.internal:5000/kube-agents/k8s-operator:rc_2612031200_9d3f486",
			gateway:  "mirror.corp.internal:5000/kube-agents/a2a-gateway:rc_2612031200_9d3f486",
			broker:   "mirror.corp.internal:5000/kube-agents/credential-proxy:rc_2612031200_9d3f486",
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			runClaimsTestEnv(t, c.operator)
			t.Setenv(platformAgentImageEnvVar, c.agentImage)
			agent := runClaimsTestAgent(ptr.To(true))
			if c.crImage != "" {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Image: c.crImage, Tag: ptr.To(c.crTag)}
			}
			if got := a2aGatewayImage(); got != c.gateway {
				t.Fatalf("gateway image %s, want %s", got, c.gateway)
			}
			if got := resolveCredentialProxyImage(agent.Spec.Deployment); got != c.broker {
				t.Fatalf("broker image %s, want %s", got, c.broker)
			}
			if v, set := gatewayMintEnv(t, agent); !set || v != "true" {
				t.Errorf("%s set=%v %q, want \"true\"", a2aMintRunClaimsEnvVar, set, v)
			}
			v := runClaimsDecide(agent)
			if !v.on || v.reason != runClaimsReasonEnabled {
				t.Errorf("verdict %+v, want on, %s", v, runClaimsReasonEnabled)
			}
		})
	}
}

// TestTheRunClaimsSwitchIsRefusedOnAnOverride: an image apart from the
// derived one refuses the switch, renders no env, and the message names the
// override (env var or CR field, and the ref) and both fixes.
func TestTheRunClaimsSwitchIsRefusedOnAnOverride(t *testing.T) {
	for _, c := range []struct {
		name    string
		setup   func(t *testing.T, agent *agentv1alpha1.PlatformAgent)
		names   []string
		gateway string
		broker  string
	}{
		{
			name: "gateway env",
			setup: func(t *testing.T, _ *agentv1alpha1.PlatformAgent) {
				t.Setenv(a2aGatewayImageEnvVar, "example.com/gw:custom")
			},
			names:   []string{"the gateway image is example.com/gw:custom, set by A2A_GATEWAY_IMAGE, not " + runClaimsTestGateway},
			gateway: "example.com/gw:custom", broker: runClaimsTestBroker,
		},
		{
			name: "broker env",
			setup: func(t *testing.T, _ *agentv1alpha1.PlatformAgent) {
				t.Setenv(credentialProxyImageEnvVar, "example.com/cp:custom")
			},
			names:   []string{"the broker image is example.com/cp:custom, set by CREDENTIAL_PROXY_IMAGE, not " + runClaimsTestBroker},
			gateway: runClaimsTestGateway, broker: "example.com/cp:custom",
		},
		{
			name: "agent image env at another tag",
			setup: func(t *testing.T, _ *agentv1alpha1.PlatformAgent) {
				t.Setenv(platformAgentImageEnvVar, "ghcr.io/gke-labs/kube-agents/platform-agent:0.49.0")
			},
			names:   []string{"the broker image is ghcr.io/gke-labs/kube-agents/credential-proxy:0.49.0, set by PLATFORM_AGENT_IMAGE, not " + runClaimsTestBroker},
			gateway: runClaimsTestGateway, broker: "ghcr.io/gke-labs/kube-agents/credential-proxy:0.49.0",
		},
		{
			name: "custom agent image on the CR",
			setup: func(_ *testing.T, agent *agentv1alpha1.PlatformAgent) {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Image: "example.com/my-agent:v1"}
			},
			names:   []string{"the broker image is example.com/my-agent-credential-proxy:v1, set by spec.deployment.image/tag (on a Helm install, platformAgent.deployment.image.repository/tag), not " + runClaimsTestBroker},
			gateway: runClaimsTestGateway, broker: "example.com/my-agent-credential-proxy:v1",
		},
		{
			name: "both",
			setup: func(t *testing.T, _ *agentv1alpha1.PlatformAgent) {
				t.Setenv(a2aGatewayImageEnvVar, "example.com/gw:custom")
				t.Setenv(credentialProxyImageEnvVar, "example.com/cp:custom")
			},
			names:   []string{"A2A_GATEWAY_IMAGE", "CREDENTIAL_PROXY_IMAGE"},
			gateway: "example.com/gw:custom", broker: "example.com/cp:custom",
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			runClaimsTestEnv(t, runClaimsTestOperator)
			agent := runClaimsTestAgent(ptr.To(true))
			c.setup(t, agent)
			if v, set := gatewayMintEnv(t, agent); set {
				t.Errorf("the gateway carries %s=%q, want it absent", a2aMintRunClaimsEnvVar, v)
			}
			v := runClaimsDecide(agent)
			if v.on || !v.requested || v.reason != runClaimsReasonImagesOverridden {
				t.Fatalf("verdict %+v, want refused, %s", v, runClaimsReasonImagesOverridden)
			}
			for _, want := range append(c.names,
				"remove the override",
				runClaimsImagesVerifiedAnnotation,
				`"`+c.gateway+","+c.broker+`"`,
			) {
				if !strings.Contains(v.message, want) {
					t.Errorf("message %q lacks %q", v.message, want)
				}
			}

			// The annotation listing exactly the rendered refs allows it,
			// in either order and with spaces after the comma.
			for _, value := range []string{c.gateway + "," + c.broker, c.broker + ", " + c.gateway} {
				agent.Annotations = map[string]string{runClaimsImagesVerifiedAnnotation: value}
				if v, set := gatewayMintEnv(t, agent); !set || v != "true" {
					t.Errorf("annotation %q: %s set=%v %q, want \"true\"", value, a2aMintRunClaimsEnvVar, set, v)
				}
				if v := runClaimsDecide(agent); !v.on || v.reason != runClaimsReasonEnabled {
					t.Errorf("annotation %q: verdict %+v, want on", value, v)
				}
			}

			// A stale or partial annotation counts for nothing.
			for _, value := range []string{
				"example.com/gw:older," + c.broker,
				c.gateway + ",example.com/cp:older",
				c.gateway,
				c.gateway + "," + c.broker + ",example.com/extra:1",
				"",
			} {
				agent.Annotations = map[string]string{runClaimsImagesVerifiedAnnotation: value}
				if v, set := gatewayMintEnv(t, agent); set {
					t.Errorf("annotation %q: the gateway carries %s=%q, want it absent", value, a2aMintRunClaimsEnvVar, v)
				}
				if v := runClaimsDecide(agent); v.on || v.reason != runClaimsReasonImagesOverridden {
					t.Errorf("annotation %q: verdict %+v, want refused", value, v)
				}
			}
		})
	}
}

// TestTheRunClaimsSwitchIsRefusedWhenNothingCanBeDerived: an operator image
// pinned by digest alone, or none, names no release, so the switch is refused
// with VersionUnknown (the annotation still opens it).
func TestTheRunClaimsSwitchIsRefusedWhenNothingCanBeDerived(t *testing.T) {
	digest := "ghcr.io/gke-labs/kube-agents/k8s-operator@sha256:" + strings.Repeat("1", 64)
	for name, operator := range map[string]string{"digest-only": digest, "unset": ""} {
		t.Run(name, func(t *testing.T) {
			runClaimsTestEnv(t, operator)
			agent := runClaimsTestAgent(ptr.To(true))
			if v, set := gatewayMintEnv(t, agent); set {
				t.Errorf("the gateway carries %s=%q, want it absent", a2aMintRunClaimsEnvVar, v)
			}
			v := runClaimsDecide(agent)
			if v.on || v.reason != runClaimsReasonVersionUnknown {
				t.Fatalf("verdict %+v, want refused, %s", v, runClaimsReasonVersionUnknown)
			}
			for _, want := range []string{"OPERATOR_IMAGE", operator, runClaimsImagesVerifiedAnnotation} {
				if !strings.Contains(v.message, want) {
					t.Errorf("message %q lacks %q", v.message, want)
				}
			}
			agent.Annotations = map[string]string{
				runClaimsImagesVerifiedAnnotation: a2aGatewayImage() + "," + resolveCredentialProxyImage(nil),
			}
			if v := runClaimsDecide(agent); !v.on {
				t.Errorf("with the annotation: verdict %+v, want on", v)
			}
		})
	}
}

// TestTheRunClaimsConditionFollowsTheVerdict: the condition is absent while
// the field is off, True on Enabled, False with one Warning event over
// repeated passes on a refusal, and removed once the field is off again.
func TestTheRunClaimsConditionFollowsTheVerdict(t *testing.T) {
	runClaimsTestEnv(t, runClaimsTestOperator)
	scheme := setupScheme()
	agent := runClaimsTestAgent(nil)
	agent.Generation = 1
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec}
	ctx := context.Background()
	sync := func() *metav1.Condition {
		t.Helper()
		if err := r.syncRunClaims(ctx, agent); err != nil {
			t.Fatal(err)
		}
		return meta.FindStatusCondition(agent.Status.Conditions, runClaimsCondition)
	}

	// A status write reads the stored object back, spec included, so a spec
	// change goes to the store first.
	setField := func(on *bool) {
		t.Helper()
		agent.Spec.Harness.Tuning.RunClaims = on
		if err := cl.Update(ctx, agent); err != nil {
			t.Fatal(err)
		}
	}

	if c := sync(); c != nil {
		t.Fatalf("field unset: condition %+v, want none", c)
	}
	setField(ptr.To(true))
	if c := sync(); c == nil || c.Status != metav1.ConditionTrue || c.Reason != runClaimsReasonEnabled {
		t.Fatalf("derived images: condition %+v, want True %s", c, runClaimsReasonEnabled)
	}
	if len(rec.Events) != 0 {
		t.Errorf("%d events on Enabled, want none", len(rec.Events))
	}

	t.Setenv(a2aGatewayImageEnvVar, "example.com/gw:custom")
	sync()
	c := sync()
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != runClaimsReasonImagesOverridden ||
		!strings.Contains(c.Message, "A2A_GATEWAY_IMAGE") {
		t.Fatalf("override: condition %+v, want False %s naming A2A_GATEWAY_IMAGE", c, runClaimsReasonImagesOverridden)
	}
	if len(rec.Events) != 1 {
		t.Errorf("%d events over two refused passes, want one Warning", len(rec.Events))
	}

	setField(ptr.To(false))
	if c := sync(); c != nil {
		t.Errorf("field off: condition %+v, want removed", c)
	}
}

// TestTheReconcileWritesTheRunClaimsConditionAndEnv: through Reconcile, the
// switch on an install with derived images stores RunClaims True; a gateway
// override then stores False. (The env per verdict is held above.)
func TestTheReconcileWritesTheRunClaimsConditionAndEnv(t *testing.T) {
	runClaimsTestEnv(t, runClaimsTestOperator)
	agent := runClaimsTestAgent(ptr.To(true))
	r, cl, req := a2aGateTestReconciler(t, agent)
	r.Recorder = record.NewFakeRecorder(64)
	ctx := context.Background()
	check := func(status metav1.ConditionStatus, reason string, env bool) {
		t.Helper()
		reconcileTwice(t, ctx, r, req)
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
			t.Fatal(err)
		}
		c := meta.FindStatusCondition(got.Status.Conditions, runClaimsCondition)
		if c == nil || c.Status != status || c.Reason != reason {
			t.Fatalf("after Reconcile the condition is %+v, want %s %s", c, status, reason)
		}
		if on := runClaimsDecide(got).on; on != env {
			t.Fatalf("the gateway would render the env: %v, want %v", on, env)
		}
	}
	check(metav1.ConditionTrue, runClaimsReasonEnabled, true)
	t.Setenv(a2aGatewayImageEnvVar, "example.com/gw:custom")
	check(metav1.ConditionFalse, runClaimsReasonImagesOverridden, false)
}

// TestTheRunClaimsSwitchChecksOperatorImageAgainstTheRunningImage:
// OPERATOR_IMAGE counts only while it is the image the operator's pod runs,
// compared as the derivation reads it (registry prefix and tag). One left
// behind by an image bump, or an unread pod image, refuses with
// VersionUnknown naming both refs and the fix.
func TestTheRunClaimsSwitchChecksOperatorImageAgainstTheRunningImage(t *testing.T) {
	digest := "@sha256:" + strings.Repeat("2", 64)
	for _, c := range []struct {
		name, running string
		on            bool
		names         []string
	}{
		{name: "equal", running: runClaimsTestOperator, on: true},
		{name: "equal with a digest beside the tag", running: runClaimsTestOperator + digest, on: true},
		{
			name: "an older running image", running: "ghcr.io/gke-labs/kube-agents/k8s-operator:0.49.0",
			names: []string{"OPERATOR_IMAGE is " + runClaimsTestOperator, "the operator runs ghcr.io/gke-labs/kube-agents/k8s-operator:0.49.0", "make OPERATOR_IMAGE match the operator's image, or drop it"},
		},
		{
			name: "another registry", running: "registry.example/mirror/k8s-operator:0.50.0",
			names: []string{"the operator runs registry.example/mirror/k8s-operator:0.50.0"},
		},
		{
			name: "a running image pinned by digest alone", running: "ghcr.io/gke-labs/kube-agents/k8s-operator" + digest,
			names: []string{"the operator runs ghcr.io/gke-labs/kube-agents/k8s-operator" + digest, "pinned by digest alone"},
		},
		{
			name: "unreadable", running: "",
			names: []string{"couldn't read the image its own pod runs", "get its own pod"},
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			runClaimsTestEnv(t, runClaimsTestOperator)
			setRunningOperatorImage(t, c.running)
			agent := runClaimsTestAgent(ptr.To(true))
			v := runClaimsDecide(agent)
			if _, set := gatewayMintEnv(t, agent); set != c.on {
				t.Errorf("env rendered=%v, want %v", set, c.on)
			}
			if c.on {
				if !v.on || v.reason != runClaimsReasonEnabled {
					t.Fatalf("verdict %+v, want on", v)
				}
				return
			}
			if v.on || v.reason != runClaimsReasonVersionUnknown {
				t.Fatalf("verdict %+v, want refused, %s", v, runClaimsReasonVersionUnknown)
			}
			for _, want := range append(c.names, runClaimsImagesVerifiedAnnotation) {
				if !strings.Contains(v.message, want) {
					t.Errorf("message %q lacks %q", v.message, want)
				}
			}
		})
	}
}

// A running image pinned by digest alone is refused even when OPERATOR_IMAGE
// is :latest, which the derivation would otherwise read the digest as.
func TestTheRunClaimsSwitchRefusesADigestOnlyRunningImageAgainstLatest(t *testing.T) {
	latest := "ghcr.io/gke-labs/kube-agents/k8s-operator:latest"
	runClaimsTestEnv(t, latest)
	setRunningOperatorImage(t, "ghcr.io/gke-labs/kube-agents/k8s-operator@sha256:"+strings.Repeat("3", 64))
	agent := runClaimsTestAgent(ptr.To(true))
	v := runClaimsDecide(agent)
	if v.on || v.reason != runClaimsReasonVersionUnknown {
		t.Fatalf("verdict %+v, want refused, %s", v, runClaimsReasonVersionUnknown)
	}
	if !strings.Contains(v.message, "pinned by digest alone") {
		t.Errorf("message %q doesn't say the running image is pinned by digest alone", v.message)
	}
	if _, set := gatewayMintEnv(t, agent); set {
		t.Error("A2A_MINT_RUN_CLAIMS rendered for a digest-only running operator")
	}
}

// The annotation lists exactly the two rendered refs, in either order: one
// image serving both is listed twice and passes, and a duplicate beside the
// pair, a missing ref or an extra one does not.
func TestTheRunClaimsAnnotationListsExactlyTheTwoRefs(t *testing.T) {
	const gw, br = "example.com/a2a-gateway:v1", "example.com/credential-proxy:v1"
	const same = "example.com/unified:v1"
	for _, c := range []struct {
		name, value, gateway, broker string
		ok                           bool
	}{
		{name: "in order", value: gw + "," + br, gateway: gw, broker: br, ok: true},
		{name: "reversed, with spaces", value: " " + br + " , " + gw, gateway: gw, broker: br, ok: true},
		{name: "one image for both, listed twice", value: same + "," + same, gateway: same, broker: same, ok: true},
		{name: "one image for both, listed once", value: same, gateway: same, broker: same},
		{name: "a duplicate beside the pair", value: gw + "," + gw + "," + br, gateway: gw, broker: br},
		{name: "the gateway twice", value: gw + "," + gw, gateway: gw, broker: br},
		{name: "an extra ref", value: gw + "," + br + ",example.com/other:v1", gateway: gw, broker: br},
		{name: "a stale ref", value: gw + ",example.com/credential-proxy:v0", gateway: gw, broker: br},
	} {
		t.Run(c.name, func(t *testing.T) {
			agent := runClaimsTestAgent(ptr.To(true))
			agent.Annotations = map[string]string{runClaimsImagesVerifiedAnnotation: c.value}
			if got := runClaimsImagesVerified(agent, c.gateway, c.broker); got != c.ok {
				t.Errorf("runClaimsImagesVerified(%q) = %v, want %v", c.value, got, c.ok)
			}
		})
	}
}

// TestTheRunClaimsEnabledMessageSaysWhatChatNeeds: unless the default route
// is session and the session cluster view is on, Enabled says chat turns
// carry the interactive claim only then (the gateway mints a chat turn's
// interactive on the session turn credential, #9806); with both, the message
// is as before. Both ways to Enabled carry it: derived images and vouched
// ones.
func TestTheRunClaimsEnabledMessageSaysWhatChatNeeds(t *testing.T) {
	const note = "chat turns carry the interactive claim only on the session default route with the session cluster view on"
	for _, vouched := range []bool{false, true} {
		for _, c := range []struct {
			name  string
			view  string
			route string
			want  bool
		}{
			{"session route, view by default", "", agentv1alpha1.DefaultRouteSession, false},
			{"session route, view on", "true", agentv1alpha1.DefaultRouteSession, false},
			{"session route, view off", "false", agentv1alpha1.DefaultRouteSession, true},
			{"platform route, view on", "true", agentv1alpha1.DefaultRoutePlatform, true},
			{"platform route, view by default", "", agentv1alpha1.DefaultRoutePlatform, true},
		} {
			runClaimsTestEnv(t, runClaimsTestOperator)
			t.Setenv(a2aSessionClusterViewEnvVar, c.view)
			agent := runClaimsTestAgent(ptr.To(true))
			agent.Spec.Harness.Tuning.DefaultRoute = ptr.To(c.route)
			if vouched {
				agent.Annotations = map[string]string{runClaimsImagesVerifiedAnnotation: runClaimsTestGateway + "," + runClaimsTestBroker}
			}
			if got := resolveA2ADefaultRoute(agent); got != c.route {
				t.Fatalf("%s: default route %q, want %q", c.name, got, c.route)
			}
			v := runClaimsDecide(agent)
			if !v.on || v.reason != runClaimsReasonEnabled {
				t.Fatalf("vouched=%v %s: verdict %+v, want Enabled", vouched, c.name, v)
			}
			if got := strings.Contains(v.message, note); got != c.want {
				t.Errorf("vouched=%v %s: note present %v, want %v (message %q)", vouched, c.name, got, c.want, v.message)
			}
		}
	}
}
