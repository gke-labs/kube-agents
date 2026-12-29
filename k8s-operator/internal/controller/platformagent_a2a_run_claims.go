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
	"fmt"
	"os"
	"strings"
	"sync/atomic"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The run claims' switch (spec.harness.tuning.runClaims, #4685 Track 7): the
// operator renders the gateway's A2A_MINT_RUN_CLAIMS=true only while the
// field is on and the gateway and broker images are known to be at the
// release that ends a session turn credential with its turn, or later. A
// newer broker with an older gateway refuses every session credential, and an
// older broker doesn't refuse an ended turn's credential, so both matter.
//
// Tags can't be compared as versions (images are also tagged by commit), so
// "known" means one of two things: both images are the ones the operator
// derives from its own image, which one workflow built from the operator's
// commit; or the admin lists both rendered refs in runClaimsImagesVerifiedAnnotation.
// Anything else is refused, and the RunClaims condition names the image and
// the two ways out.
const (
	// a2aMintRunClaimsEnvVar is gateway.EnvMintRunClaims: the gateway mints
	// only when it is exactly "true".
	a2aMintRunClaimsEnvVar = "A2A_MINT_RUN_CLAIMS"

	// runClaimsImagesVerifiedAnnotation lists, comma-separated, the gateway
	// and broker image refs the admin vouches are at the required release or
	// later. It counts only while its refs equal the rendered ones exactly,
	// so a later image change refuses the switch again.
	runClaimsImagesVerifiedAnnotation = "kubeagents.x-k8s.io/run-claims-images-verified"

	// credentialProxyRepositoryName is the broker's repository, as
	// resolveCredentialProxyImage names it beside the release agent image.
	credentialProxyRepositoryName = "credential-proxy" // #nosec G101 -- Image repository name, not a credential

	// runClaimsCondition is present while spec.harness.tuning.runClaims is
	// true: True (runClaimsReasonEnabled) when the verdict renders the gateway's env, False
	// (runClaimsReasonImagesOverridden or runClaimsReasonVersionUnknown) when
	// the operator refuses. Absent while the field is unset or false.
	runClaimsCondition              = "RunClaims"
	runClaimsReasonEnabled          = "Enabled"
	runClaimsReasonImagesOverridden = "ImagesOverridden"
	runClaimsReasonVersionUnknown   = "VersionUnknown"
)

// runningOperatorImage is the image the operator's own pod runs, read from
// its pod spec at startup (cmd/main.go), or "" when it couldn't be read.
var runningOperatorImage atomic.Pointer[string]

// SetRunningOperatorImage records the image the operator's own pod runs, for
// the run claims' version guard to compare with OPERATOR_IMAGE.
func SetRunningOperatorImage(image string) {
	runningOperatorImage.Store(&image)
}

// runningOperatorImageRef is what SetRunningOperatorImage recorded, or "".
func runningOperatorImageRef() string {
	if p := runningOperatorImage.Load(); p != nil {
		return *p
	}
	return ""
}

// operatorImageCheck is what checkOperatorImage found.
type operatorImageCheck int

const (
	// operatorImageVerified: OPERATOR_IMAGE is tagged and is the image the
	// operator's own pod runs.
	operatorImageVerified operatorImageCheck = iota
	operatorImageUnset
	operatorImageDigestOnly
	operatorImageRunningUnknown
	operatorImageRunningDigestOnly
	operatorImageMismatch
)

// checkOperatorImage is the one check that OPERATOR_IMAGE names the release
// the operator runs: tagged, and equal to its own pod's image under
// deriveImageFromOperator's normalization (registry prefix and tag, so a
// mirrored install, whose chart rewrites both the same way, still matches).
// The run claims' version guard and the Hermes cron yield mark both read it,
// so they can't disagree about what release this is.
func checkOperatorImage() (opImg, running string, check operatorImageCheck) {
	opImg = os.Getenv(operatorImageEnvVar)
	switch {
	case opImg == "":
		return opImg, "", operatorImageUnset
	case !imageRefHasTag(opImg):
		return opImg, "", operatorImageDigestOnly
	}
	running = runningOperatorImageRef()
	switch {
	case running == "":
		return opImg, running, operatorImageRunningUnknown
	// A running image pinned by digest alone names no release, and the
	// derivation would read it as :latest, which an OPERATOR_IMAGE of
	// :latest would then equal.
	case !imageRefHasTag(running):
		return opImg, running, operatorImageRunningDigestOnly
	case deriveImageFromOperator(opImg, a2aKVCompactOperatorRepository) != deriveImageFromOperator(running, a2aKVCompactOperatorRepository):
		return opImg, running, operatorImageMismatch
	}
	return opImg, running, operatorImageVerified
}

// imageRefTag is a reference's tag ("" when it has none), its digest aside.
func imageRefTag(ref string) string {
	last := ref
	if i := strings.LastIndex(last, "/"); i >= 0 {
		last = last[i+1:]
	}
	if i := strings.Index(last, "@"); i >= 0 {
		last = last[:i]
	}
	if i := strings.Index(last, ":"); i >= 0 {
		return last[i+1:]
	}
	return ""
}

// runClaimsVerdict is the switch's state for one PlatformAgent: on is
// whether the gateway mints; reason and message are the condition's, empty
// while the field is off.
type runClaimsVerdict struct {
	requested bool
	on        bool
	reason    string
	message   string
}

// runClaimsRequested is whether spec.harness.tuning.runClaims is true.
func runClaimsRequested(agent *agentv1alpha1.PlatformAgent) bool {
	return agent.Spec.Harness != nil && agent.Spec.Harness.Tuning != nil &&
		agent.Spec.Harness.Tuning.RunClaims != nil && *agent.Spec.Harness.Tuning.RunClaims
}

// runClaimsImagesVerified is whether the annotation lists exactly the two
// rendered refs: two comma-separated entries, trimmed, that are the gateway's
// and the broker's in either order. Equal refs (one image serving both) are
// listed twice, which the fix message spells out.
func runClaimsImagesVerified(agent *agentv1alpha1.PlatformAgent, gateway, broker string) bool {
	value, ok := agent.Annotations[runClaimsImagesVerifiedAnnotation]
	if !ok {
		return false
	}
	entries := strings.Split(value, ",")
	if len(entries) != 2 {
		return false
	}
	first, second := strings.TrimSpace(entries[0]), strings.TrimSpace(entries[1])
	return (first == gateway && second == broker) || (first == broker && second == gateway)
}

// runClaimsAnnotationFix is the way out that keeps the images: the
// annotation, naming the refs it must list.
func runClaimsAnnotationFix(gateway, broker string) string {
	return fmt.Sprintf("set the annotation %s on this PlatformAgent to %q once both images are verified at the release that ends a session turn credential with its turn or later",
		runClaimsImagesVerifiedAnnotation, gateway+","+broker)
}

// runClaimsBrokerOverride names what put the broker image apart from the
// operator's derivation: the env var or CR field that set it.
func runClaimsBrokerOverride(agent *agentv1alpha1.PlatformAgent) string {
	switch {
	case os.Getenv(credentialProxyImageEnvVar) != "":
		return credentialProxyImageEnvVar
	case agent.Spec.Deployment != nil && agent.Spec.Deployment.Image != "":
		return "spec.deployment.image/tag (on a Helm install, platformAgent.deployment.image.repository/tag)"
	case os.Getenv(platformAgentImageEnvVar) != "":
		return platformAgentImageEnvVar
	}
	return "the agent image"
}

// runClaimsDecide is the switch's verdict. The images compared are the ones
// the operator renders: a2aGatewayImage for the gateway and
// resolveCredentialProxyImage for the broker.
func runClaimsDecide(agent *agentv1alpha1.PlatformAgent) runClaimsVerdict {
	if !runClaimsRequested(agent) {
		return runClaimsVerdict{}
	}
	gateway := a2aGatewayImage()
	broker := resolveCredentialProxyImage(agent.Spec.Deployment)
	if runClaimsImagesVerified(agent, gateway, broker) {
		return runClaimsVerdict{requested: true, on: true, reason: runClaimsReasonEnabled, message: fmt.Sprintf(
			"the gateway and broker images allow run claims; the gateway renders A2A_MINT_RUN_CLAIMS; the gateway image %s and broker image %s are listed in %s",
			gateway, broker, runClaimsImagesVerifiedAnnotation) + runClaimsChatNote(agent)}
	}
	opImg, running, check := checkOperatorImage()
	switch check {
	case operatorImageUnset, operatorImageDigestOnly:
		why := "OPERATOR_IMAGE is unset"
		if opImg != "" {
			why = fmt.Sprintf("OPERATOR_IMAGE %s is pinned by digest alone", opImg)
		}
		return runClaimsVerdict{requested: true, reason: runClaimsReasonVersionUnknown, message: fmt.Sprintf(
			"spec.harness.tuning.runClaims is refused: %s, so the operator can't tell the release of the gateway image %s or the broker image %s; set OPERATOR_IMAGE to a tagged reference, or %s",
			why, gateway, broker, runClaimsAnnotationFix(gateway, broker))}
	// OPERATOR_IMAGE must be the image the operator runs: an env var left
	// behind by an image bump (a kustomize images: edit, a chart
	// operator.extraEnv) would derive an older release's gateway and broker.
	case operatorImageRunningUnknown:
		return runClaimsVerdict{requested: true, reason: runClaimsReasonVersionUnknown, message: fmt.Sprintf(
			"spec.harness.tuning.runClaims is refused: the operator couldn't read the image its own pod runs, so it can't confirm that OPERATOR_IMAGE %s is that image and the gateway image %s and broker image %s are its release; check that the operator may get its own pod, or %s",
			opImg, gateway, broker, runClaimsAnnotationFix(gateway, broker))}
	case operatorImageRunningDigestOnly:
		return runClaimsVerdict{requested: true, reason: runClaimsReasonVersionUnknown, message: fmt.Sprintf(
			"spec.harness.tuning.runClaims is refused: the operator runs %s, pinned by digest alone, which names no release, so the gateway image %s and broker image %s can't be confirmed as its release; run the operator from a tagged image (a digest beside the tag is fine), or %s",
			running, gateway, broker, runClaimsAnnotationFix(gateway, broker))}
	case operatorImageMismatch:
		return runClaimsVerdict{requested: true, reason: runClaimsReasonVersionUnknown, message: fmt.Sprintf(
			"spec.harness.tuning.runClaims is refused: OPERATOR_IMAGE is %s but the operator runs %s, so the gateway image %s and broker image %s derived from it may be another release; make OPERATOR_IMAGE match the operator's image, or drop it, or %s",
			opImg, running, gateway, broker, runClaimsAnnotationFix(gateway, broker))}
	}
	var overrides []string
	if derived := deriveImageFromOperator(opImg, a2aGatewayImageName); gateway != derived {
		source := "the gateway image"
		if os.Getenv(a2aGatewayImageEnvVar) != "" {
			source = a2aGatewayImageEnvVar
		}
		overrides = append(overrides, fmt.Sprintf("the gateway image is %s, set by %s, not %s", gateway, source, derived))
	}
	if derived := deriveImageFromOperator(opImg, credentialProxyRepositoryName); broker != derived {
		overrides = append(overrides, fmt.Sprintf("the broker image is %s, set by %s, not %s", broker, runClaimsBrokerOverride(agent), derived))
	}
	if len(overrides) > 0 {
		return runClaimsVerdict{requested: true, reason: runClaimsReasonImagesOverridden, message: fmt.Sprintf(
			"spec.harness.tuning.runClaims is refused: %s (derived from OPERATOR_IMAGE %s); remove the override so the operator derives both images, or %s",
			strings.Join(overrides, "; "), opImg, runClaimsAnnotationFix(gateway, broker))}
	}
	return runClaimsVerdict{requested: true, on: true, reason: runClaimsReasonEnabled, message: fmt.Sprintf(
		"the gateway and broker images allow run claims; the gateway renders A2A_MINT_RUN_CLAIMS; the gateway image %s and broker image %s are derived from OPERATOR_IMAGE %s, the image the operator runs",
		gateway, broker, opImg) + runClaimsChatNote(agent)}
}

// runClaimsChatNote is what the Enabled message adds unless chat turns can
// carry the interactive claim: it rides on the session turn credential, which
// the gateway mints only for a person's turn on the conversation's own
// session pod (the session default route) with the session cluster view on
// (mintsSessionTurnCredential). Otherwise chat turns carry the requester
// alone and a schedule write from chat is refused (#9806). Empty when both
// hold.
func runClaimsChatNote(agent *agentv1alpha1.PlatformAgent) string {
	if a2aSessionClusterViewEnabled(agent) && resolveA2ADefaultRoute(agent) == agentv1alpha1.DefaultRouteSession {
		return ""
	}
	return "; chat turns carry the interactive claim only on the session default route with the session cluster view on, so until both hold, a schedule write from chat is refused"
}

// syncRunClaims writes the RunClaims condition from runClaimsDecide: absent
// while the field is off, True while the verdict renders the env, and False with a
// Warning event, once it is first stored, while the operator refuses.
func (r *PlatformAgentReconciler) syncRunClaims(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	v := runClaimsDecide(agent)
	if !v.requested {
		if meta.RemoveStatusCondition(&agent.Status.Conditions, runClaimsCondition) {
			return r.Status().Update(ctx, agent)
		}
		return nil
	}
	status := metav1.ConditionFalse
	if v.on {
		status = metav1.ConditionTrue
	}
	prior := meta.FindStatusCondition(agent.Status.Conditions, runClaimsCondition)
	first := prior == nil || prior.Reason != v.reason || prior.Message != v.message
	if !meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: runClaimsCondition, Status: status, Reason: v.reason,
		Message: v.message, ObservedGeneration: agent.Generation,
	}) {
		return nil
	}
	if err := r.Status().Update(ctx, agent); err != nil {
		return err
	}
	if first && !v.on {
		r.recordEvent(agent, "Warning", v.reason, v.message)
	}
	return nil
}
