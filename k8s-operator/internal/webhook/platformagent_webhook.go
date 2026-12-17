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

package webhook

import (
	"context"
	goerrors "errors"
	"fmt"
	"path"
	"regexp"
	"slices"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/webhook/admission"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
)

// PreventDeletionAnnotation blocks deletion when set to "true".
// Note that this serves as an accidental-deletion guardrail rather than an authorization control,
// as a principal with update permissions can remove the annotation before deleting.
const PreventDeletionAnnotation = "kubeagents.x-k8s.io/prevent-deletion"

// DefaultPort is the port the webhook server binds to unless --webhook-port says otherwise.
//
// It is 10250 rather than controller-runtime's 9443 because GKE's automatic
// control-plane-to-node firewall rule permits only tcp:443 and tcp:10250. On a private
// cluster the API server dials the endpoint pod IP on the Service's targetPort, so a
// webhook on any other port is unreachable until someone adds a VPC firewall rule per
// cluster — and with failurePolicy=Fail an unreachable webhook blocks every PlatformAgent
// create, update, and delete. 10250 is the kubelet's port, but the kubelet binds it on the
// node IP in a separate network namespace, so a pod listening on 10250 does not collide.
//
// The manifests must agree with this value: config/manager/manager.yaml sets it as the
// container port and config/webhook/service.yaml as the Service targetPort. A mismatch
// reproduces exactly the outage described above, so TestWebhookPortsMatchDefault guards it.
const DefaultPort = 10250

// The refusals validateBusCredentialSource makes, one per route in
// agentv1alpha1.BusCredentialRoutes; the Secret route has one text for each
// of the two families of the operator's own Secrets. Each names the thing
// matched, so the author reading the field error knows which line to change
// and why.
const (
	busTokenAudienceForbiddenFmt             = "volume %q projects a serviceAccountToken for audience %q, which is the A2A bus token audience; the operator projects that token for the platform-agent container alone"                             // #nosec G101 -- Error message format, not a credential
	agentAPIAuthBusTokenAudienceForbiddenFmt = "volume %q projects a serviceAccountToken for audience %q, which is the A2A bus audience of the agent-api-auth container's own principal; the operator projects that token for agent-api-auth alone" // #nosec G101 -- Error message format, not a credential
	watcherTokenAudienceForbiddenFmt         = "volume %q projects a serviceAccountToken for audience %q, which is the credential proxy's watcher token audience; the operator projects that token for the agent-api-auth container alone"          // #nosec G101 -- Error message format, not a credential
	busCredsSecretForbiddenFmt               = "volume %q mounts Secret %q, which has the name of a Secret that the operator renders with A2A bus credentials for its own workloads; it may not be mounted by the CR"                               // #nosec G101 -- Error message format, not a credential
	forgeCredsSecretForbiddenFmt             = "volume %q mounts Secret %q, which a forge or an external MCP server names in credentialsRef for the credential proxy alone; it may not be mounted by the CR"                                        // #nosec G101 -- Error message format, not a credential
	forgeCredsEnvForbiddenFmt                = "container %q references Secret %q, which a forge or an external MCP server names in credentialsRef for the credential proxy alone; it may not be referenced by the CR"                              // #nosec G101 -- Error message format, not a credential
	// externalMCPOperatorSecretForbiddenFmt and externalMCPForgeSecretForbiddenFmt
	// are two of the three refusals of validateExternalMCPCredentialsRefs.
	externalMCPOperatorSecretForbiddenFmt = "credentialsRef names Secret %q, a Secret whose name has one of the forms that the field credentialsRef lists; an external MCP server may not use it as its credential" // #nosec G101 -- Error message format, not a credential
	externalMCPForgeSecretForbiddenFmt    = "credentialsRef names Secret %q, the Secret of a forge's credentialsRef; an external MCP server may not use it as its credential"                                       // #nosec G101 -- Error message format, not a credential
	// externalMCPSharedKeyForbiddenFmt is the third refusal of
	// validateExternalMCPCredentialsRefs: it names the Secret and the key,
	// which is the name of a key and no value.
	externalMCPSharedKeyForbiddenFmt = "credentialsRef names key %q of Secret %q, a key that the chart or the operator uses in the shared credentials Secret; an external MCP server may not use it as its credential" // #nosec G101 -- Error message format, not a credential
	// inferenceKeySecretForbiddenFmt is validateBusCredentialSource's refusal
	// of a Secret with the name of an inference gateway caller key.
	inferenceKeySecretForbiddenFmt = "volume %q mounts Secret %q, which has the name of a Secret that the operator writes inference gateway caller keys into; each caller is given its own class's key by the operator, and the CR may not mount one" // #nosec G101 -- Error message format, not a credential
)

// The data volume size checks on spec.storage.size. A PersistentVolumeClaim
// cannot shrink, so a lower size is refused. Removing the field is allowed with
// a warning, because the operator never shrinks a claim and an upgrade can drop
// a key the target chart does not declare.
const (
	storageSizeNotPositiveMsg = "the data volume size must be greater than zero"
	storageSizeTooLargeFmt    = "the data volume size must be at most %s, the largest persistent disk size"
	storageSizeShrinkFmt      = "cannot lower the data volume size from %[1]s to %[2]s: a PersistentVolumeClaim cannot shrink. Keep %[1]s or raise it."
	storageSizeRemovedWarnFmt = "spec.storage.size was removed, so the data volume size goes from %s to the operator default %s. Existing data claims keep their current size, because a PersistentVolumeClaim cannot shrink; only new claims get the default."
)

// The operator-namespace rule. Every write verb the operator holds on a
// namespaced kind is in a Role bound in its own namespace and that
// namespace's profile namespace (docs/designs/operator-namespaced-write-verbs.md),
// so a PlatformAgent anywhere else fails its first Secret or Deployment write
// with forbidden and sits Degraded/RBACIncomplete until someone copies the
// Role and binds it there by hand. A create elsewhere is refused. An update
// of one that already exists (made while the webhook was off, or before this
// rule) is allowed with a warning, as validateStorageSize lets a stored value
// through: the controller's own finalizer and annotation writes pass through
// this webhook, so a refusal would wedge the object rather than move it.
const (
	operatorNamespaceRefusedFmt = "a PlatformAgent must be created in the operator's namespace %[1]q, not %[2]q: the Role that carries the operator's write verbs is bound in %[1]q and its profile namespace only, so an agent in %[2]q cannot be reconciled"
	operatorNamespaceWarnFmt    = "this PlatformAgent is in namespace %[2]q, not the operator's namespace %[1]q, where the Role that carries the operator's write verbs is bound. It is reconciled only while %[2]q and %[3]q hold a copy of that Role and a RoleBinding to it; a new PlatformAgent outside %[1]q is refused"
)

// minterListNotCheckedWarnFmt is the admission warning when the token
// minter's size check could not be made: a ConfigMap could not be read, or
// the spec adds GitHub repositories while a stored repository list does not
// parse or the GitHub organisation cannot be read from the spec (which the
// checks above refuse on their own). The save is admitted on this check: it
// is about capacity, and the reconcile makes it again and is the one that
// holds.
const minterListNotCheckedWarnFmt = "the repository list was not checked against the token minter's size (%v). The operator makes the check when it reconciles: it reports a list that does not fit on the Ready condition, and does not render this spec while the check cannot be made"

// maxStorageSize is the largest spec.storage.size: 64TiB is the largest
// persistent disk. A larger value is a typo (Ei for Gi, say) that would patch
// both claims to a size no disk can reach, and a claim cannot shrink back.
var maxStorageSize = resource.MustParse("64Ti")

// log is for logging in this package.
var platformagentlog = logf.Log.WithName("platformagent-resource")

// SetupPlatformAgentWebhookWithManager registers the webhook for PlatformAgent
// in the manager. operatorNamespace is the namespace the operator runs in, as
// main.go reads it from POD_NAMESPACE; PlatformAgentCustomValidator.OperatorNamespace
// says what it holds the object to and what an empty value means.
func SetupPlatformAgentWebhookWithManager(mgr ctrl.Manager, operatorNamespace string) error {
	return ctrl.NewWebhookManagedBy(mgr, &agentv1alpha1.PlatformAgent{}).
		WithDefaulter(&PlatformAgentCustomDefaulter{}).
		WithValidator(&PlatformAgentCustomValidator{
			Client:            mgr.GetAPIReader(),
			OperatorNamespace: operatorNamespace,
		}).
		Complete()
}

// +kubebuilder:webhook:path=/mutate-kubeagents-x-k8s-io-v1alpha1-platformagent,mutating=true,failurePolicy=fail,sideEffects=None,groups=kubeagents.x-k8s.io,resources=platformagents,verbs=create;update,versions=v1alpha1,name=mplatformagent.kb.io,admissionReviewVersions=v1

// PlatformAgentCustomDefaulter struct to implement admission.Defaulter.
type PlatformAgentCustomDefaulter struct{}

var _ admission.Defaulter[*agentv1alpha1.PlatformAgent] = &PlatformAgentCustomDefaulter{}

// memorySpecDefaultProvider is MemorySpec.Provider's schema default.
const memorySpecDefaultProvider = "multiuser_memory"

// Default implements admission.Defaulter so a webhook will be registered for the type PlatformAgent.
func (d *PlatformAgentCustomDefaulter) Default(ctx context.Context, platformAgent *agentv1alpha1.PlatformAgent) error {
	platformagentlog.Info("defaulting PlatformAgent", "name", platformAgent.Name)

	if platformAgent.Spec.Deployment != nil {
		// Tag is deliberately not defaulted: persisting "latest" would be
		// misleading when Image is omitted and the operator falls back to its
		// default platform-agent version (see resolveAgentImage).
		if platformAgent.Spec.Deployment.ImagePullPolicy == nil || *platformAgent.Spec.Deployment.ImagePullPolicy == "" {
			platformAgent.Spec.Deployment.ImagePullPolicy = ptr.To(corev1.PullIfNotPresent)
		}
	}
	if platformAgent.Spec.Harness != nil {
		if platformAgent.Spec.Harness.Memory == nil {
			platformAgent.Spec.Harness.Memory = &agentv1alpha1.MemorySpec{}
		}
		if platformAgent.Spec.Harness.Memory.UserProfileEnabled == nil {
			platformAgent.Spec.Harness.Memory.UserProfileEnabled = ptr.To(false)
		}
		// The schema's own defaults for the block (MemorySpec), which the API
		// server writes into a block this defaulter creates. Writing them here
		// too lets specUnchanged's defaulted copy of a stored object without
		// the block match the update the API server admits for it.
		if platformAgent.Spec.Harness.Memory.MemoryEnabled == nil {
			platformAgent.Spec.Harness.Memory.MemoryEnabled = ptr.To(false)
		}
		if platformAgent.Spec.Harness.Memory.Provider == "" {
			platformAgent.Spec.Harness.Memory.Provider = memorySpecDefaultProvider
		}
	}
	// The retired mode. An apply that still says "today" (an install.env or a
	// manifest from before the removal) is moved, not refused: the object it
	// writes is the one the operator runs anyway.
	if platformAgent.Spec.Mode == nil || *platformAgent.Spec.Mode != agentv1alpha1.PlatformAgentModeNext {
		if platformAgent.Spec.Mode != nil {
			platformagentlog.Info("rewriting the retired spec.mode", "name", platformAgent.Name, "from", *platformAgent.Spec.Mode, "to", agentv1alpha1.PlatformAgentModeNext)
		}
		platformAgent.Spec.Mode = ptr.To(agentv1alpha1.PlatformAgentModeNext)
	}

	return nil
}

// +kubebuilder:webhook:path=/validate-kubeagents-x-k8s-io-v1alpha1-platformagent,mutating=false,failurePolicy=fail,sideEffects=None,groups=kubeagents.x-k8s.io,resources=platformagents,verbs=create;update;delete,versions=v1alpha1,name=vplatformagent.kb.io,admissionReviewVersions=v1

// PlatformAgentCustomValidator struct to implement admission.Validator.
type PlatformAgentCustomValidator struct {
	Client client.Reader

	// OperatorNamespace is the namespace the operator's pods run in, from
	// POD_NAMESPACE (controller.OperatorNamespaceEnv) as main.go reads it.
	// A PlatformAgent is admitted in this namespace only, because the Role
	// that carries the operator's write verbs is bound there and in its
	// profile namespace and nowhere else. Empty, as under `make run` off the
	// cluster, skips the rule: there is no namespace to hold the object to.
	OperatorNamespace string
}

var _ admission.Validator[*agentv1alpha1.PlatformAgent] = &PlatformAgentCustomValidator{}

// ValidateCreate implements admission.Validator so a webhook will be registered for the type PlatformAgent.
func (v *PlatformAgentCustomValidator) ValidateCreate(ctx context.Context, platformAgent *agentv1alpha1.PlatformAgent) (admission.Warnings, error) {
	platformagentlog.Info("validating PlatformAgent creation", "name", platformAgent.Name)

	return v.validatePlatformAgent(ctx, nil, platformAgent)
}

// ValidateUpdate implements admission.Validator so a webhook will be registered for the type PlatformAgent.
func (v *PlatformAgentCustomValidator) ValidateUpdate(ctx context.Context, oldObj, platformAgent *agentv1alpha1.PlatformAgent) (admission.Warnings, error) {
	platformagentlog.Info("validating PlatformAgent update", "name", platformAgent.Name)

	warnings, err := v.validatePlatformAgent(ctx, oldObj, platformAgent)
	if err == nil || !specUnchanged(ctx, oldObj, platformAgent) {
		return warnings, err
	}
	// An update that leaves the spec as it is stored, such as the operator's
	// own finalizer add or an annotation, is admitted when every refusal is on
	// an entry the render leaves out of the Pod anyway
	// (controller.RenderLeavesOut). Refusing it would only keep the finalizer
	// off, and the reconcile stopped before the render wrote the condition
	// that names the entry (gke-labs/kube-agents#9279). The one-PlatformAgent-
	// per-cluster refusal is admitted on the same terms: the operator names
	// the other agents on the SinglePlatformAgent condition, and refusing
	// the update would stop the agent's reconcile before it writes that
	// condition. Any other refusal still refuses: its entry, or the cluster
	// state it reads, is held at admission alone. A create, and a change to
	// the spec, are checked in full.
	var invalid *apierrors.StatusError
	if !goerrors.As(err, &invalid) || !apierrors.IsInvalid(err) || invalid.ErrStatus.Details == nil {
		return warnings, err
	}
	kept := make([]string, 0, len(invalid.ErrStatus.Details.Causes))
	for _, cause := range invalid.ErrStatus.Details.Causes {
		if isOnePlatformAgentPerCluster(cause) {
			kept = append(kept, fmt.Sprintf(unchangedSpecOtherAgentsFmt, cause.Message))
			continue
		}
		if !controller.RenderLeavesOut(platformAgent, cause.Field) {
			return warnings, err
		}
		kept = append(kept, fmt.Sprintf(unchangedSpecKeptFmt, cause.Field, cause.Message))
	}
	return append(warnings, kept...), nil
}

// unchangedSpecKeptFmt is the warning for each refusal an update with an
// unchanged spec is admitted with: the field, then the refusal's message.
const unchangedSpecKeptFmt = "%s: %s. The stored spec already has this entry, and the operator leaves it out of the Pod; " +
	"this update leaves the spec as it is, so it is admitted, and a change to the spec is refused until it is fixed"

// unchangedSpecOtherAgentsFmt is the warning an update with an unchanged
// spec is admitted with while another PlatformAgent exists.
const unchangedSpecOtherAgentsFmt = "%s. This update leaves the spec as it is, so it is admitted; the operator names the other " +
	"PlatformAgents on the SinglePlatformAgent condition, and a change to the spec is refused while another exists"

// onePlatformAgentPerClusterDetail is the refusal of a second PlatformAgent.
const onePlatformAgentPerClusterDetail = "only one PlatformAgent is allowed per cluster"

// onePlatformAgentPerCluster is the refusal of a second PlatformAgent.
func onePlatformAgentPerCluster() *field.Error {
	return field.Forbidden(field.NewPath(""), onePlatformAgentPerClusterDetail)
}

// isOnePlatformAgentPerCluster says whether cause is that refusal.
func isOnePlatformAgentPerCluster(cause metav1.StatusCause) bool {
	e := onePlatformAgentPerCluster()
	return cause.Type == metav1.CauseType(e.Type) && cause.Field == e.Field && cause.Message == e.ErrorBody()
}

// specUnchanged says whether platformAgent's spec is the stored one's, as the
// defaulter leaves each. The defaulter runs on every update before this
// webhook, so the incoming spec carries its defaults even when the stored
// one, written while the webhook was off or before a default existed, does
// not; comparing the raw stored spec would call such an update a change.
func specUnchanged(ctx context.Context, oldObj, platformAgent *agentv1alpha1.PlatformAgent) bool {
	if oldObj == nil {
		return false
	}
	stored := oldObj.DeepCopy()
	if err := (&PlatformAgentCustomDefaulter{}).Default(ctx, stored); err != nil {
		return false
	}
	return equality.Semantic.DeepEqual(stored.Spec, platformAgent.Spec)
}

// validatePlatformAgent checks platformAgent. oldObj is the stored object on an
// update and nil on a create; only the checks that compare the two read it.
func (v *PlatformAgentCustomValidator) validatePlatformAgent(ctx context.Context, oldObj, platformAgent *agentv1alpha1.PlatformAgent) (admission.Warnings, error) {
	// Skip validation for terminating agents to avoid deadlocks during deletion (e.g. finalizer removal)
	if platformAgent.DeletionTimestamp != nil {
		return nil, nil
	}

	var allErrs field.ErrorList
	var warnings admission.Warnings

	// 0. The agent lives in the operator's namespace, where its write Role is bound.
	namespaceErrs, namespaceWarnings := v.validateOperatorNamespace(oldObj, platformAgent)
	allErrs = append(allErrs, namespaceErrs...)
	warnings = append(warnings, namespaceWarnings...)

	// 0a. GCP resource names that reach gcloud argv, as the schema patterns
	// hold them, for installs whose CRD predates the patterns.
	allErrs = append(allErrs, validateGCPResourceNames(oldObj, platformAgent)...)

	// 1. Enforce 1 PlatformAgent per cluster limit (enforced at cluster level on the Hub/Management cluster)
	if v.Client != nil {
		var list agentv1alpha1.PlatformAgentList
		if err := v.Client.List(ctx, &list); err != nil {
			return nil, err
		}
		for _, item := range list.Items {
			// Skip terminating agents to prevent deadlocking new platformagent deployment
			if item.DeletionTimestamp != nil {
				continue
			}
			if item.Name != platformAgent.Name || item.Namespace != platformAgent.Namespace {
				allErrs = append(allErrs, onePlatformAgentPerCluster())
				break
			}
		}
	}

	// 2. Validate Deployment Security Constraints
	if platformAgent.Spec.Deployment != nil {
		depPath := field.NewPath("spec", "deployment")

		// 2a. Validate sensitive environment variable overrides and forge credential Secret references
		allErrs = append(allErrs, validateForgeCredentialEnvVars("platform-agent", platformAgent.Spec.Deployment.Env, platformAgent.Spec.Integration, depPath.Child("env"))...)
		for i, env := range platformAgent.Spec.Deployment.Env {
			if agentv1alpha1.IsSensitiveEnvVar(env.Name) {
				allErrs = append(allErrs, field.Forbidden(
					depPath.Child("env").Index(i).Child("name"),
					fmt.Sprintf("overriding sensitive environment variable %q is forbidden", env.Name),
				))
			}
		}

		// 2b. Validate InitContainers security context
		for i := range platformAgent.Spec.Deployment.InitContainers {
			initPath := depPath.Child("initContainers").Index(i)
			allErrs = append(allErrs, validateContainerSecurity(platformAgent.Spec.Deployment.InitContainers[i].SecurityContext, initPath)...)
			initMountErrs, initMountWarnings := validateReservedVolumeMounts(platformAgent.Spec.Deployment.InitContainers[i].VolumeMounts, false,
				storedContainerMountNames(oldObj, initContainersOf, platformAgent.Spec.Deployment.InitContainers[i].Name), initPath.Child("volumeMounts"))
			allErrs = append(allErrs, initMountErrs...)
			warnings = append(warnings, initMountWarnings...)
			allErrs = append(allErrs, validateForgeCredentialContainerEnv(platformAgent.Spec.Deployment.InitContainers[i], platformAgent.Spec.Integration, initPath)...)
			nameErrs, nameWarnings := validateOperatorContainerName(oldObj, initContainersOf, platformAgent.Spec.Deployment.InitContainers[i].Name, initPath.Child("name"))
			allErrs = append(allErrs, nameErrs...)
			warnings = append(warnings, nameWarnings...)
		}

		// 2c. Validate Sidecars security context
		for i := range platformAgent.Spec.Deployment.Sidecars {
			sidecarPath := depPath.Child("sidecars").Index(i)
			allErrs = append(allErrs, validateContainerSecurity(platformAgent.Spec.Deployment.Sidecars[i].SecurityContext, sidecarPath)...)
			sidecar := platformAgent.Spec.Deployment.Sidecars[i]
			sidecarMountErrs, sidecarMountWarnings := validateReservedVolumeMounts(sidecar.VolumeMounts, controller.IsA2ABridgeSidecar(sidecar),
				storedContainerMountNames(oldObj, sidecarsOf, sidecar.Name), sidecarPath.Child("volumeMounts"))
			allErrs = append(allErrs, sidecarMountErrs...)
			warnings = append(warnings, sidecarMountWarnings...)
			allErrs = append(allErrs, validateForgeCredentialContainerEnv(platformAgent.Spec.Deployment.Sidecars[i], platformAgent.Spec.Integration, sidecarPath)...)
			nameErrs, nameWarnings := validateOperatorContainerName(oldObj, sidecarsOf, sidecar.Name, sidecarPath.Child("name"))
			allErrs = append(allErrs, nameErrs...)
			warnings = append(warnings, nameWarnings...)
		}

		// 2d. Validate ExtraVolumes & SidecarVolumes (hostPath forbidden)
		for i, vol := range platformAgent.Spec.Deployment.ExtraVolumes {
			if vol.HostPath != nil {
				allErrs = append(allErrs, field.Forbidden(
					depPath.Child("extraVolumes").Index(i).Child("hostPath"),
					"hostPath volumes are forbidden for security reasons",
				))
			}
			allErrs = append(allErrs, validateReservedVolumeName(platformAgent, vol.Name, depPath.Child("extraVolumes").Index(i).Child("name"))...)
			allErrs = append(allErrs, validateBusCredentialSource(vol, depPath.Child("extraVolumes").Index(i))...)
			allErrs = append(allErrs, validateForgeCredentialSource(vol, platformAgent.Spec.Integration, depPath.Child("extraVolumes").Index(i))...)
		}
		for i, vol := range platformAgent.Spec.Deployment.SidecarVolumes {
			if vol.HostPath != nil {
				allErrs = append(allErrs, field.Forbidden(
					depPath.Child("sidecarVolumes").Index(i).Child("hostPath"),
					"hostPath volumes are forbidden for security reasons",
				))
			}
			allErrs = append(allErrs, validateReservedVolumeName(platformAgent, vol.Name, depPath.Child("sidecarVolumes").Index(i).Child("name"))...)
			allErrs = append(allErrs, validateBusCredentialSource(vol, depPath.Child("sidecarVolumes").Index(i))...)
			allErrs = append(allErrs, validateForgeCredentialSource(vol, platformAgent.Spec.Integration, depPath.Child("sidecarVolumes").Index(i))...)
		}

		// 2db. Storages: each renders a volume named <name>-vol into the agent
		// Pod, which can land on an operator volume's name or not be a valid
		// volume name at all; either is a Deployment the API server refuses
		// (#9045). Its claim takes the bare name, which a trailing '-' makes a
		// claim the API server refuses (#9034). The render leaves such a
		// storage out as well. No ratchet: a stored one never applied, except
		// one named after an operator volume that a release up to 0.29.0 did
		// not render yet (see controller.StorageDropped); after a one-step
		// upgrade from there, an update that changes the spec is refused
		// until it is renamed (an unchanged spec is admitted with a warning).
		for i, st := range platformAgent.Spec.Deployment.Storages {
			allErrs = append(allErrs, validateStorageVolumeName(platformAgent, st.Name, depPath.Child("storages").Index(i).Child("name"))...)
		}

		// 2dc. A volume source may not name a claim the operator or the chart
		// manages for another component: a persistentVolumeClaim volume on
		// either list, or a storage, whose claim is its name. One the stored
		// object already had is admitted with a warning, since it may have
		// mounted before; the render leaves it out either way.
		var storedExtraClaims, storedSidecarClaims, storedStorages map[string]bool
		if oldObj != nil && oldObj.Spec.Deployment != nil {
			storedExtraClaims = volumeClaimNames(oldObj.Spec.Deployment.ExtraVolumes)
			storedSidecarClaims = volumeClaimNames(oldObj.Spec.Deployment.SidecarVolumes)
			storedStorages = storageNames(oldObj.Spec.Deployment.Storages)
		}
		for _, list := range []struct {
			field   string
			volumes []corev1.Volume
			stored  map[string]bool
		}{
			{"extraVolumes", platformAgent.Spec.Deployment.ExtraVolumes, storedExtraClaims},
			{"sidecarVolumes", platformAgent.Spec.Deployment.SidecarVolumes, storedSidecarClaims},
		} {
			for i, vol := range list.volumes {
				if vol.PersistentVolumeClaim == nil {
					continue
				}
				errs, warns := validateManagedClaim(platformAgent.Name, vol.PersistentVolumeClaim.ClaimName, list.stored,
					depPath.Child(list.field).Index(i).Child("persistentVolumeClaim", "claimName"))
				allErrs = append(allErrs, errs...)
				warnings = append(warnings, warns...)
			}
		}
		for i, st := range platformAgent.Spec.Deployment.Storages {
			errs, warns := validateManagedClaim(platformAgent.Name, st.Name, storedStorages, depPath.Child("storages").Index(i).Child("name"))
			allErrs = append(allErrs, errs...)
			warnings = append(warnings, warns...)
		}

		// 2da. The fifth user-authored mount surface. Unlike the four above it
		// names no container of its own: buildBaseContainers appends this list
		// verbatim to the platform-agent container AND to
		// platform-agent-dashboard, so a reserved name here reaches a second
		// container without the CR ever mentioning one.
		var storedExtraMounts map[string]bool
		if oldObj != nil && oldObj.Spec.Deployment != nil {
			storedExtraMounts = volumeMountNames(oldObj.Spec.Deployment.ExtraVolumeMounts)
		}
		extraMountErrs, extraMountWarnings := validateReservedVolumeMounts(platformAgent.Spec.Deployment.ExtraVolumeMounts, false,
			storedExtraMounts, depPath.Child("extraVolumeMounts"))
		allErrs = append(allErrs, extraMountErrs...)
		warnings = append(warnings, extraMountWarnings...)
		caPathErrs, caPathWarnings := validateReservedMountPaths(oldObj, platformAgent.Spec.Deployment, depPath)
		allErrs = append(allErrs, caPathErrs...)
		warnings = append(warnings, caPathWarnings...)

		// 2e. Validate ImagePullSecrets name a Secret, each of them exactly once.
		// Neither shape is caught anywhere below: corev1.LocalObjectReference
		// makes Name optional, so the CRD schema admits `- {}` and `- name: ""`,
		// and core PodSpec validation does not reliably reject them either — on
		// GKE 1.35.6 an empty name is a warning rather than an error. The kubelet
		// then looks for a Secret named "", fails, and pulls anonymously, so the
		// agent lands in ImagePullBackOff against a CR that looks like it
		// configured a pull identity. A repeat fails further away still:
		// PodSpec.imagePullSecrets is a server-side-apply list-map keyed on name,
		// so two identical entries make every apply of the generated Deployment
		// fail with `duplicate entries for key` — a reconcile error on an object
		// the author never wrote. The controller normalizes both away for installs
		// running without this webhook (resolveImagePullSecrets, which the chart's
		// default leaves as the only line of defence); rejecting here puts the
		// error on the object that has the typo.
		seenPullSecrets := make(map[string]struct{}, len(platformAgent.Spec.Deployment.ImagePullSecrets))
		for i, ref := range platformAgent.Spec.Deployment.ImagePullSecrets {
			namePath := depPath.Child("imagePullSecrets").Index(i).Child("name")
			name := strings.TrimSpace(ref.Name)
			if name == "" {
				allErrs = append(allErrs, field.Required(
					namePath,
					"an imagePullSecrets entry must name a Secret in the agent's namespace",
				))
				continue
			}
			if _, dup := seenPullSecrets[name]; dup {
				allErrs = append(allErrs, field.Duplicate(namePath, name))
				continue
			}
			seenPullSecrets[name] = struct{}{}
		}

		// 2f. The credential-proxy container's requests and limits, checked as
		// the operator will render them rather than as written: the override is
		// merged over the defaults per key, so a CR that raises only
		// requests.memory collides with a limit it never wrote. The row it
		// merges over is the one the CR renders, the latched tier under auto,
		// read off the status this object carries. The reconciler runs the
		// same function before it writes the proxy Deployment, so this
		// refuses at apply what the operator refuses at reconcile anyway.
		proxyErrs, proxyWarnings := controller.ValidateCredentialProxyResources(platformAgent, depPath.Child("credentialProxy", "resources"))
		allErrs = append(allErrs, proxyErrs...)
		warnings = append(warnings, proxyWarnings...)

		// 2g. The agent-api-auth sidecar's requests and limits, checked the same
		// way: merged over the defaults per key, so the reconciler refuses at
		// reconcile what this refuses at apply.
		apiAuthErrs, apiAuthWarnings := controller.ValidateAgentAPIAuthResources(platformAgent, depPath.Child("agentAPIAuth", "resources"))
		allErrs = append(allErrs, apiAuthErrs...)
		warnings = append(warnings, apiAuthWarnings...)

		// 2h. The exec tier's objects are named after the agent, so a name too
		// long for them is refused while the tier is on.
		allErrs = append(allErrs, controller.ValidateCredentialProxyExec(platformAgent, field.NewPath("metadata", "name"))...)
	}

	// 2i. The shell container's requests and limits, checked the same way as
	// the credential-proxy and agent-api-auth overrides above: merged over the
	// defaults per key, so the reconciler refuses
	// at reconcile what this refuses at apply. Outside the deployment block
	// because the field sits under spec.harness.experimental.shellSandbox.
	sandboxErrs, sandboxWarnings := controller.ValidateShellSandboxResources(platformAgent,
		field.NewPath("spec", "harness", "experimental", "shellSandbox", "resources"))
	allErrs = append(allErrs, sandboxErrs...)
	warnings = append(warnings, sandboxWarnings...)

	// 3. Validate Security ServiceAccountName
	// Note: This check serves as a name-based tripwire against obvious misconfigurations
	// (e.g., binding to literal names like "cluster-admin" or "system:admin"). It is NOT
	// full security enforcement against privileged ServiceAccounts. Genuine RBAC enforcement
	// requires inspecting RoleBinding / ClusterRoleBinding resources, which is controller
	// and admission-policy territory to avoid time-of-check to time-of-use (TOCTOU) issues
	// at webhook admission time.
	if platformAgent.Spec.Security != nil && platformAgent.Spec.Security.ServiceAccountName != "" {
		sa := platformAgent.Spec.Security.ServiceAccountName
		// The controller parks on the same rule (controller.RestrictedServiceAccountName).
		if controller.RestrictedServiceAccountName(sa) {
			allErrs = append(allErrs, field.Forbidden(
				field.NewPath("spec", "security", "serviceAccountName"),
				controller.RestrictedServiceAccountMessage(sa),
			))
		}
		// The name the broker and its Workload Identity binding run as must not
		// be one the operator mints for another workload: the gateway, the A2A
		// session pods and the rest would then share the broker's cloud
		// identity, and two reconcilers would fight over one ServiceAccount.
		if msg := controller.ReservedServiceAccountOverride(platformAgent); msg != "" {
			allErrs = append(allErrs, field.Forbidden(field.NewPath("spec", "security", "serviceAccountName"), msg))
		}
	}

	// 4. Validate the forge integration. Each forge and each repository on it is
	// checked by the declared provider's own rules rather than by GitHub's
	// applied to everyone. `spec.integration.github` is a deprecated alias that
	// resolves to the same declaration, so the field paths below are rendered in
	// whichever spelling was written.
	gitErrs, gitWarnings := validateGitIntegration(platformAgent.Spec.Integration)
	allErrs = append(allErrs, gitErrs...)
	warnings = append(warnings, gitWarnings...)

	// 4a. An external MCP server's credentialsRef may not name a Secret with a
	// name form of the operator's credential Secrets, or the Secret of a
	// forge's credentialsRef.
	allErrs = append(allErrs, validateExternalMCPCredentialsRefs(platformAgent)...)

	// 5. The data volume size: above zero, at most maxStorageSize, and on an
	// update never lower than the size the stored object resolves to.
	storageErrs, storageWarnings := validateStorageSize(oldObj, platformAgent)
	allErrs = append(allErrs, storageErrs...)
	warnings = append(warnings, storageWarnings...)

	// 6. The bus's server count, on an update: a change while a migration
	// runs is refused; otherwise a change is how a migration starts.
	allErrs = append(allErrs, validateBusReplicas(oldObj, platformAgent)...)
	// 7. Leaving next while a bus migration holds the bus: the run's
	// staging claim can hold the only copy of the bus's data.

	// 8. Effective kanban.admission memoryBudgetMiB >= workerRssCapMiB so a
	// single worker's RSS cap never exceeds the pod's memory admission budget.
	admissionErrs, admissionWarnings := validateKanbanAdmission(oldObj, platformAgent)
	allErrs = append(allErrs, admissionErrs...)
	warnings = append(warnings, admissionWarnings...)

	// 9. Tier membership (#3659): no unattended or legacy tier for a person,
	// and no person listed twice. A tier nothing defines yet is let through:
	// the gateway refuses that member's profile tasks until it exists.
	memberErrs, err := controller.ValidateTierMembership(ctx, v.Client, oldObj, platformAgent, field.NewPath("spec", "tiers", "membership"))
	if err != nil {
		return nil, err
	}
	allErrs = append(allErrs, memberErrs...)

	// 10. The token minter can hold a policy for each GitHub repository the
	// declaration adds (controller.MinterListRefusal). Asked on a create and
	// on a change to spec.integration only: the operator's own finalizer and
	// annotation writes pass through this webhook, and the reconcile reports
	// a stored spec it refuses on the Ready condition. A ConfigMap that
	// cannot be read admits the save with a warning: an error returned here
	// is a denial whatever the failurePolicy, and this is a capacity check
	// the reconcile repeats.
	if v.Client != nil && (oldObj == nil || !equality.Semantic.DeepEqual(oldObj.Spec.Integration, platformAgent.Spec.Integration)) {
		refusal, err := controller.MinterListRefusal(ctx, v.Client, platformAgent)
		if err != nil {
			platformagentlog.Error(err, "the token minter size check could not be made; admitting without it", "name", platformAgent.Name)
			warnings = append(warnings, fmt.Sprintf(minterListNotCheckedWarnFmt, err))
		} else if refusal != "" {
			allErrs = append(allErrs, field.Forbidden(integrationFieldRoot.Child("repositories"), refusal))
		}
	}

	if len(allErrs) > 0 {
		return warnings, apierrors.NewInvalid(
			schema.GroupKind{Group: "kubeagents.x-k8s.io", Kind: "PlatformAgent"},
			platformAgent.Name,
			allErrs,
		)
	}

	return warnings, nil
}

// validateOperatorNamespace holds a PlatformAgent to v.OperatorNamespace: a
// create elsewhere is refused on metadata.namespace, naming the operator's
// namespace and why; an update of an object already stored elsewhere (oldObj
// not nil) is allowed with a warning naming the two namespaces that need the
// Role. metadata.namespace is immutable, so an update never moves an object
// into or out of the namespace. An empty OperatorNamespace (off the cluster)
// checks nothing.
func (v *PlatformAgentCustomValidator) validateOperatorNamespace(oldObj, platformAgent *agentv1alpha1.PlatformAgent) (field.ErrorList, admission.Warnings) {
	if v.OperatorNamespace == "" || platformAgent.Namespace == v.OperatorNamespace {
		return nil, nil
	}
	if oldObj != nil {
		return nil, admission.Warnings{fmt.Sprintf(operatorNamespaceWarnFmt,
			v.OperatorNamespace, platformAgent.Namespace, controller.ProfileNamespaceName(platformAgent))}
	}
	return field.ErrorList{field.Forbidden(field.NewPath("metadata", "namespace"),
		fmt.Sprintf(operatorNamespaceRefusedFmt, v.OperatorNamespace, platformAgent.Namespace))}, nil
}

// validateBusReplicas refuses an update that changes
// spec.harness.tuning.busReplicas while the bus's migration is under way:
// a run converts to the count it started for, and turning it around mid-way
// is not a migration it knows how to make. Setting the field to the other
// count on an existing bus is otherwise how a migration starts (#4225).
// Best effort: the run is read from the stored object's status.
func validateBusReplicas(oldObj, platformAgent *agentv1alpha1.PlatformAgent) field.ErrorList {
	if oldObj == nil {
		return nil
	}
	run := oldObj.Status.BusMigration
	if run == nil || run.Phase == "Done" || run.Phase == "Abandoned" || run.Phase == "Failed" {
		return nil
	}
	previous, asked := busReplicasField(oldObj), busReplicasField(platformAgent)
	if (previous == nil) == (asked == nil) && (previous == nil || *previous == *asked) {
		return nil
	}
	return field.ErrorList{field.Forbidden(field.NewPath("spec", "harness", "tuning", "busReplicas"),
		fmt.Sprintf("the A2A bus's %s migration is under way (phase %s); busReplicas can change again once it has ended (status.busMigration)", run.Leg, run.Phase))}
}

func busReplicasField(pa *agentv1alpha1.PlatformAgent) *int {
	if pa.Spec.Harness == nil || pa.Spec.Harness.Tuning == nil {
		return nil
	}
	return pa.Spec.Harness.Tuning.BusReplicas
}

// validateStorageSize refuses a spec.storage.size of zero or less or above
// maxStorageSize, and on an update (oldObj not nil) an explicit size lower
// than the one the stored object resolves to. Both sides go through controller.ResolveDataStorageSize, so an
// absent field compares as the operator default. A removed field is allowed
// with a warning when the default is lower than the stored size: the operator
// never shrinks a claim, so the claims keep their size.
func validateStorageSize(oldObj, platformAgent *agentv1alpha1.PlatformAgent) (field.ErrorList, admission.Warnings) {
	sizePath := field.NewPath("spec", "storage", "size")
	newSize := storageSize(platformAgent)
	// A value the stored object already carries passes the range checks, so a
	// CR written while the webhook was off stays open to every other update.
	unchanged := oldObj != nil && sameStorageSize(storageSize(oldObj), newSize)
	if newSize != nil && !unchanged && newSize.Sign() <= 0 {
		return field.ErrorList{field.Invalid(sizePath, newSize.String(), storageSizeNotPositiveMsg)}, nil
	}
	if newSize != nil && !unchanged && newSize.Cmp(maxStorageSize) > 0 {
		return field.ErrorList{field.Invalid(sizePath, newSize.String(), fmt.Sprintf(storageSizeTooLargeFmt, maxStorageSize.String()))}, nil
	}
	if oldObj == nil {
		return nil, nil
	}
	oldResolved := controller.ResolveDataStorageSize(oldObj)
	// A stored size above the limit compares as the limit, so lowering it to a
	// size the webhook admits is not refused as a shrink.
	if oldResolved.Cmp(maxStorageSize) > 0 {
		oldResolved = maxStorageSize.DeepCopy()
	}
	newResolved := controller.ResolveDataStorageSize(platformAgent)
	if newResolved.Cmp(oldResolved) >= 0 {
		return nil, nil
	}
	if newSize == nil {
		return nil, admission.Warnings{fmt.Sprintf(storageSizeRemovedWarnFmt, oldResolved.String(), newResolved.String())}
	}
	return field.ErrorList{field.Forbidden(sizePath, fmt.Sprintf(storageSizeShrinkFmt, oldResolved.String(), newResolved.String()))}, nil
}

// sameStorageSize reports whether a and b are both absent or the same quantity.
func sameStorageSize(a, b *resource.Quantity) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	return a.Cmp(*b) == 0
}

// storageSize is spec.storage.size as written, or nil when it is absent.
func storageSize(platformAgent *agentv1alpha1.PlatformAgent) *resource.Quantity {
	if platformAgent.Spec.Storage == nil {
		return nil
	}
	return platformAgent.Spec.Storage.Size
}

// validateKanbanAdmission rejects creates or updates whose resolved
// kanban.admission block sets memoryBudgetMiB below workerRssCapMiB. When
// oldObj already carried a mismatched configuration and neither
// spec.deployment.resources nor spec.harness.tuning.admission changed, the
// update passes with a warning so unrelated edits to an existing CR are not
// deadlocked.
func validateKanbanAdmission(oldObj, platformAgent *agentv1alpha1.PlatformAgent) (field.ErrorList, admission.Warnings) {
	errs := controller.ValidateKanbanAdmission(platformAgent)
	if len(errs) == 0 {
		return nil, nil
	}
	if oldObj != nil && controller.KanbanAdmissionInputsEqual(oldObj, platformAgent) && len(controller.ValidateKanbanAdmission(oldObj)) > 0 {
		return nil, admission.Warnings{fmt.Sprintf("%s: %s", errs[0].Field, errs[0].Detail)}
	}
	return errs, nil
}

// validateReservedVolumeMounts refuses a user-authored container that mounts a
// volume the operator renders for one specific container of its own: the
// projected bus token and the watchers' broker token. agentv1alpha1.ReservedVolumeNames
// says what that buys and why the render strips them as well as this rejecting
// them.
//
// It refuses a mount of the gateway pod's other credential volumes too
// (controller.GatewayVolumeMountRefused, #8853), except that the declared bridge
// sidecar (onBridge) keeps the two the rendered bridge inherits. Those were
// mountable by name before, and such a mount applied, so they ratchet: a mount
// the stored object's same container (or extraVolumeMounts) already had is
// admitted with a warning, and the render leaves it out either way. The two
// ReservedVolumeNames members never ratchet; they were refused from the start.
// path is the mount LIST's own path, not the container's: the three callers
// name three different fields (a container's volumeMounts under initContainers
// or sidecars, and spec.deployment.extraVolumeMounts, which hangs off the
// deployment directly), and a helper that appended "volumeMounts" itself would
// have reported the third one at a field that does not exist.
func validateReservedVolumeMounts(mounts []corev1.VolumeMount, onBridge bool, stored map[string]bool, path *field.Path) (field.ErrorList, admission.Warnings) {
	var errs field.ErrorList
	var warnings admission.Warnings
	for i, m := range mounts {
		_, reserved := agentv1alpha1.ReservedVolumeNames[m.Name]
		if !reserved && !agentv1alpha1.IsForgeCredentialVolumeName(m.Name) {
			if !controller.GatewayVolumeMountRefused(m.Name, onBridge) {
				continue
			}
			if stored[m.Name] {
				warnings = append(warnings, fmt.Sprintf(reservedVolumeMountKeptFmt, path.Index(i).Child("name"), m.Name))
				continue
			}
		}
		msg := fmt.Sprintf(reservedVolumeMountFmt, m.Name)
		if !reserved && !agentv1alpha1.IsForgeCredentialVolumeName(m.Name) && !controller.GatewayVolumeMountRefused(m.Name, true) {
			// An executor volume: refused here, mountable on the declared bridge.
			msg = fmt.Sprintf(executorVolumeMountFmt, m.Name)
		}
		errs = append(errs, field.Forbidden(path.Index(i).Child("name"), msg))
	}
	return errs, warnings
}

// reservedVolumeMountFmt refuses a mount of a credential volume the operator
// renders for one container of its own; executorVolumeMountFmt refuses one of
// the two the declared bridge sidecar may mount, and says so.
const (
	reservedVolumeMountFmt = "volume %q is rendered by the operator for a single container and may not be mounted here"
	executorVolumeMountFmt = "volume %q is rendered by the operator for the containers that run the agent's tasks; " +
		"only the declared bridge sidecar may mount it"
)

// reservedVolumeMountKeptFmt is the warning an update gets for a mount of one
// of the gateway pod's credential volumes that the stored object already had.
const reservedVolumeMountKeptFmt = "%s: volume %q is rendered by the operator for its own containers; it was admitted before " +
	"such mounts were refused, so this update is admitted, but the operator leaves the mount out of the Pod (VolumesDropped " +
	"names it). Remove it to clear this warning"

// The two container lists storedContainerMountNames reads.
const (
	initContainersOf = iota
	sidecarsOf
)

// storedContainerMountNames is the set of volume names the stored object's
// container of this name, on that list, mounts: nil on a create, or when the
// stored object has no such container.
func storedContainerMountNames(oldObj *agentv1alpha1.PlatformAgent, list int, name string) map[string]bool {
	if oldObj == nil || oldObj.Spec.Deployment == nil {
		return nil
	}
	containers := oldObj.Spec.Deployment.InitContainers
	if list == sidecarsOf {
		containers = oldObj.Spec.Deployment.Sidecars
	}
	for _, c := range containers {
		if c.Name == name {
			return volumeMountNames(c.VolumeMounts)
		}
	}
	return nil
}

// operatorContainerNameMsg is the refusal for a CR container under one of the
// operator's container names in the agent Pod.
const operatorContainerNameMsg = "the operator renders a container of this name into the agent Pod, and a Pod " +
	"may not have two containers of one name; rename it"

// operatorContainerNameKeptFmt is the warning an update gets for such a
// container the stored object already had.
const operatorContainerNameKeptFmt = "%s: the operator renders a container named %q into the agent Pod; the stored " +
	"object already has this entry, so this update is admitted, but the operator leaves the entry out of the Pod " +
	"(ContainersDropped names it). Rename it to clear this warning"

// validateOperatorContainerName refuses an initContainers or sidecars entry
// under one of the operator's fixed container names in the agent Pod
// (controller.OperatorContainerNameReserved, #9120): two containers of one
// name is a Deployment the API server refuses. A sidecar named hermes-bridge
// is a declared bridge and is not refused.
//
// Ratcheted: an entry under that name the stored object already has on the
// same list is admitted with a warning, and the render leaves it out. The
// ratchet is the same for every name, whether or not an older release
// rendered that container, so this check never blocks an update to a
// PlatformAgent that already carries the entry. A staging container name, stage-<plugin>, is not refused here: it
// depends on which plugins attach and on the cluster, which the webhook does
// not see, so only the render drops it.
func validateOperatorContainerName(oldObj *agentv1alpha1.PlatformAgent, list int, name string, fldPath *field.Path) (field.ErrorList, admission.Warnings) {
	if !controller.OperatorContainerNameReserved(name, list == sidecarsOf) {
		return nil, nil
	}
	if storedContainerNamed(oldObj, list, name) {
		return nil, admission.Warnings{fmt.Sprintf(operatorContainerNameKeptFmt, fldPath.String(), name)}
	}
	return field.ErrorList{field.Invalid(fldPath, name, operatorContainerNameMsg)}, nil
}

// storedContainerNamed reports whether the stored object has a container of
// this name on that list: false on a create.
func storedContainerNamed(oldObj *agentv1alpha1.PlatformAgent, list int, name string) bool {
	if oldObj == nil || oldObj.Spec.Deployment == nil {
		return false
	}
	containers := oldObj.Spec.Deployment.InitContainers
	if list == sidecarsOf {
		containers = oldObj.Spec.Deployment.Sidecars
	}
	for _, c := range containers {
		if c.Name == name {
			return true
		}
	}
	return false
}

// volumeMountNames is the set of volume names a mount list names.
func volumeMountNames(mounts []corev1.VolumeMount) map[string]bool {
	names := make(map[string]bool, len(mounts))
	for _, m := range mounts {
		names[m.Name] = true
	}
	return names
}

// validateReservedVolumeName refuses a user-supplied volume that shadows one of
// those names. Two volumes with one name is a Deployment server-side apply
// rejects outright, so this is a wedged-reconcile guard as much as a credential
// one.
//
// The bus CA bundle's name is reserved here and only here: the bundle is
// public, so a container mounting it by name is admitted, but a second volume
// under the name is the same refused Deployment (#3698). So are the rest of the
// gateway pod's operator volume names (controller.GatewayVolumeNameReserved,
// #8853), the two rendered only under a chat backend only when this agent has
// one. No ratchet: a stored volume under one of them gave a Deployment the API
// server refused, so it never applied.
func validateReservedVolumeName(agent *agentv1alpha1.PlatformAgent, name string, path *field.Path) field.ErrorList {
	_, reserved := agentv1alpha1.ReservedVolumeNames[name]
	if !reserved && name != agentv1alpha1.A2ANATSCAVolumeName && !agentv1alpha1.IsForgeCredentialVolumeName(name) &&
		!controller.GatewayVolumeNameReserved(agent, name) {
		return nil
	}
	return field.ErrorList{field.Forbidden(
		path, fmt.Sprintf("volume name %q is reserved by the operator", name),
	)}
}

// validateStorageVolumeName refuses a storage whose volume,
// controller.StorageVolumeName, is an operator volume of the agent Pod or not
// a valid volume name. See controller.StorageDropped.
func validateStorageVolumeName(agent *agentv1alpha1.PlatformAgent, name string, path *field.Path) field.ErrorList {
	volume := controller.StorageVolumeName(name)
	switch {
	case controller.StorageVolumeNameInvalid(name):
		return field.ErrorList{field.Invalid(path, name, fmt.Sprintf(storageVolumeNameInvalidFmt, volume))}
	case controller.StorageClaimNameInvalid(name):
		return field.ErrorList{field.Invalid(path, name, storageClaimNameInvalidMsg)}
	case controller.StorageVolumeNameCollides(agent, name):
		return field.ErrorList{field.Forbidden(path, fmt.Sprintf(storageVolumeNameReservedFmt, volume))}
	}
	return nil
}

// The refusals validateStorageVolumeName gives.
const (
	storageVolumeNameReservedFmt = "this storage renders the volume %q, a name the operator renders into the agent Pod; " +
		"two volumes of one name are refused, so rename the storage"
	storageVolumeNameInvalidFmt = "this storage renders the volume %q, which is not a valid volume name: lowercase " +
		"letters, digits and '-', starting with a letter or digit, at most 63 characters, so a storage name of at most 59"
	storageClaimNameInvalidMsg = "this storage's claim is named after it, and a claim name must end with a letter or digit"
)

// reservedCAMountPathFmt is the refusal for a user mount at the bus CA
// bundle's path, on extraVolumeMounts or storages.
const reservedCAMountPathFmt = "mount path %q is at, under or above " + agentv1alpha1.A2ANATSCAMountPath +
	", where the operator mounts the A2A bus CA bundle in the platform-agent container; a mount there collides with the bundle, replaces part of it, or hides it"

// reservedCAMountPathKeptFmt is the warning an update gets for a mount under or
// above the bus CA bundle's path, or at it written another way, that the stored
// object already carried.
const reservedCAMountPathKeptFmt = "%s: mount path %q is at, under or above " + agentv1alpha1.A2ANATSCAMountPath +
	", where the operator mounts the A2A bus CA bundle; it was admitted before such mounts were refused, so this update is admitted, " +
	"but the operator leaves the mount out of the Pod (VolumesDropped names it). Remove it, or move it, to clear this warning"

// validateReservedMountPaths refuses a spec.deployment.extraVolumeMounts entry
// or storages[].mountPath at, under or above the bus CA bundle's mount path.
// Both render into the platform-agent container, which already mounts the
// bundle there (#3698): two mounts at one path is a Deployment the API server
// refuses, and a mount under or above it replaces or hides the bundle.
// Sidecars and init containers are not checked: the operator adds the bundle
// to a sidecar only when it has no mount of that name or path, and never to an
// init container.
//
// One ratchet, for an update. A mount under or above the path rendered
// beside the bundle before this was refused, so a stored object can carry one
// that applied. So can a mount at the path written another way than the
// literal path (`/etc/a2a-nats-ca/`): the API server's duplicate check compares
// the strings, so it admitted the pod, and the render lists the bundle's mount
// after the user's, so on containerd, which keeps that order for mounts at one
// cleaned path, the bundle was mounted over it and the bus kept working
// (#8965). An update that keeps a mount the stored object already had at that
// path is admitted with a warning rather than refused, so a CR that carried
// one is not frozen until its author finds it; the render drops it either way.
// Paths compare after path.Clean, so a kept mount written another way than the
// stored one (`/etc` stored, `/etc/` in the update) still ratchets. Only the
// literal path never ratchets, and a stored entry at it is not counted: it gave
// a Deployment the API server refused, so it never applied.
func validateReservedMountPaths(oldObj *agentv1alpha1.PlatformAgent, dep *agentv1alpha1.DeploymentSpec, depPath *field.Path) (field.ErrorList, admission.Warnings) {
	stored := map[string]bool{}
	if oldObj != nil && oldObj.Spec.Deployment != nil {
		for _, m := range oldObj.Spec.Deployment.ExtraVolumeMounts {
			if m.MountPath != agentv1alpha1.A2ANATSCAMountPath && agentv1alpha1.A2ANATSCAMountPathOverlaps(m.MountPath) {
				stored[path.Clean(m.MountPath)] = true
			}
		}
		for _, st := range oldObj.Spec.Deployment.Storages {
			if st.MountPath != agentv1alpha1.A2ANATSCAMountPath && agentv1alpha1.A2ANATSCAMountPathOverlaps(st.MountPath) {
				stored[path.Clean(st.MountPath)] = true
			}
		}
	}
	var errs field.ErrorList
	var warnings admission.Warnings
	check := func(at *field.Path, p string) {
		if !agentv1alpha1.A2ANATSCAMountPathOverlaps(p) {
			return
		}
		if p != agentv1alpha1.A2ANATSCAMountPath && stored[path.Clean(p)] {
			warnings = append(warnings, fmt.Sprintf(reservedCAMountPathKeptFmt, at.String(), p))
			return
		}
		errs = append(errs, field.Forbidden(at, fmt.Sprintf(reservedCAMountPathFmt, p)))
	}
	for i, m := range dep.ExtraVolumeMounts {
		check(depPath.Child("extraVolumeMounts").Index(i).Child("mountPath"), m.MountPath)
	}
	for i, st := range dep.Storages {
		check(depPath.Child("storages").Index(i).Child("mountPath"), st.MountPath)
	}
	return errs, warnings
}

func validateForgeCredentialSource(vol corev1.Volume, integration *agentv1alpha1.PlatformAgentIntegrationSpec, path *field.Path) field.ErrorList {
	if integration == nil {
		return nil
	}
	var errs field.ErrorList
	for _, route := range integration.BrokerCredentialRoutes(vol) {
		at := path.Child("secret", "secretName")
		if route.Source != agentv1alpha1.BusCredentialRouteVolumeSource {
			at = path.Child("projected", "sources").Index(route.Source).Child("secret", "name")
		}
		errs = append(errs, field.Forbidden(at, fmt.Sprintf(forgeCredsSecretForbiddenFmt, vol.Name, route.Secret)))
	}
	return errs
}

func validateForgeCredentialEnvVars(containerName string, envVars []corev1.EnvVar, integration *agentv1alpha1.PlatformAgentIntegrationSpec, path *field.Path) field.ErrorList {
	if integration == nil {
		return nil
	}
	brokerSecrets := integration.BrokerCredentialSecretNames()
	if len(brokerSecrets) == 0 {
		return nil
	}
	var errs field.ErrorList
	for i, e := range envVars {
		if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && slices.Contains(brokerSecrets, e.ValueFrom.SecretKeyRef.Name) {
			errs = append(errs, field.Forbidden(
				path.Index(i).Child("valueFrom", "secretKeyRef", "name"),
				fmt.Sprintf(forgeCredsEnvForbiddenFmt, containerName, e.ValueFrom.SecretKeyRef.Name),
			))
		}
	}
	return errs
}

func validateForgeCredentialContainerEnv(container corev1.Container, integration *agentv1alpha1.PlatformAgentIntegrationSpec, path *field.Path) field.ErrorList {
	if integration == nil {
		return nil
	}
	errs := validateForgeCredentialEnvVars(container.Name, container.Env, integration, path.Child("env"))
	brokerSecrets := integration.BrokerCredentialSecretNames()
	if len(brokerSecrets) == 0 {
		return errs
	}
	for i, ef := range container.EnvFrom {
		if ef.SecretRef != nil && slices.Contains(brokerSecrets, ef.SecretRef.Name) {
			errs = append(errs, field.Forbidden(
				path.Child("envFrom").Index(i).Child("secretRef", "name"),
				fmt.Sprintf(forgeCredsEnvForbiddenFmt, container.Name, ef.SecretRef.Name),
			))
		}
	}
	return errs
}

// validateBusCredentialSource refuses a user-supplied volume whose SOURCE
// would deliver the A2A bus credential, whatever the volume is called: a
// projected serviceAccountToken for the bus audience, or a Secret with the
// name of one that the operator writes for its own workloads
// (agentv1alpha1.IsOperatorCredentialSecretName: the bus credentials and the
// inference gateway's caller keys, by the form of the name), as a `secret`
// volume or a projected `secret` source. Each caller gets its own class's key
// from the operator's render alone. Volumes only; env is not checked, and
// BusCredentialRoutes says why. validateReservedVolumeName above is the name half of the same
// reservation; agentv1alpha1.BusCredentialRoutes is the source half, and the
// render strips what this refuses, because the chart's default failurePolicy
// is Ignore. The error lands on the field that matched, not on the volume, so
// the author is told which line and why.
//
// A guard against a misconfiguration by the CR's author, not a boundary
// against a hostile sidecar: KSA tokens are pod-scoped and the callout cannot
// tell which container presented one.
// path is the volume's own path (the list element).
func validateBusCredentialSource(vol corev1.Volume, path *field.Path) field.ErrorList {
	var errs field.ErrorList
	for _, route := range agentv1alpha1.BusCredentialRoutes(vol) {
		switch route.Kind {
		case agentv1alpha1.BusCredentialRouteAudience:
			errs = append(errs, field.Forbidden(
				path.Child("projected", "sources").Index(route.Source).Child("serviceAccountToken", "audience"),
				fmt.Sprintf(busTokenAudienceForbiddenFmt, vol.Name, agentv1alpha1.A2ABusTokenAudience),
			))
		case agentv1alpha1.BusCredentialRouteAgentAPIAuthAudience:
			errs = append(errs, field.Forbidden(
				path.Child("projected", "sources").Index(route.Source).Child("serviceAccountToken", "audience"),
				fmt.Sprintf(agentAPIAuthBusTokenAudienceForbiddenFmt, vol.Name, agentv1alpha1.A2AAgentAPIAuthBusTokenAudience),
			))
		case agentv1alpha1.BusCredentialRouteWatcherAudience:
			errs = append(errs, field.Forbidden(
				path.Child("projected", "sources").Index(route.Source).Child("serviceAccountToken", "audience"),
				fmt.Sprintf(watcherTokenAudienceForbiddenFmt, vol.Name, agentv1alpha1.WatcherTokenAudience),
			))
		case agentv1alpha1.BusCredentialRouteSecret:
			at := path.Child("secret", "secretName")
			if route.Source != agentv1alpha1.BusCredentialRouteVolumeSource {
				at = path.Child("projected", "sources").Index(route.Source).Child("secret", "name")
			}
			// The bus form first: a name can have both forms, and then the
			// operator's Secret of that name is a bus Secret.
			format := inferenceKeySecretForbiddenFmt
			if agentv1alpha1.IsA2ACredentialSecretName(route.Secret) {
				format = busCredsSecretForbiddenFmt
			}
			errs = append(errs, field.Forbidden(at, fmt.Sprintf(format, vol.Name, route.Secret)))
		}
	}
	return errs
}

// managedClaimForbiddenFmt and managedClaimStoredWarningFmt are the
// refusal of a new volume source naming a claim the operator or the chart
// manages for another component, and the warning for one the stored object
// already had.
const (
	managedClaimForbiddenFmt = "claim %q is managed by the operator or the chart for another component; a PlatformAgent " +
		"volume source may not name it (the agent's own claims, %s and %s, are allowed)"
	managedClaimStoredWarningFmt = "%s: claim %q is managed by the operator or the chart for another component; the " +
		"operator no longer mounts it into the agent Pod. Remove the entry"
)

// validateManagedClaim refuses claim at path when it is a managed claim
// (agentv1alpha1.ManagedClaimName) that stored does not hold, and warns when
// it does.
func validateManagedClaim(agentName, claim string, stored map[string]bool, path *field.Path) (field.ErrorList, admission.Warnings) {
	if !agentv1alpha1.ManagedClaimName(agentName, claim) {
		return nil, nil
	}
	if stored[claim] {
		return nil, admission.Warnings{fmt.Sprintf(managedClaimStoredWarningFmt, path.String(), claim)}
	}
	return field.ErrorList{field.Forbidden(path, fmt.Sprintf(managedClaimForbiddenFmt, claim,
		agentName+agentv1alpha1.AgentDataClaimSuffix, agentv1alpha1.SystemMetadataClaimName))}, nil
}

// volumeClaimNames is the set of claims the persistentVolumeClaim volumes in
// vols name.
func volumeClaimNames(vols []corev1.Volume) map[string]bool {
	names := map[string]bool{}
	for _, v := range vols {
		if v.PersistentVolumeClaim != nil {
			names[v.PersistentVolumeClaim.ClaimName] = true
		}
	}
	return names
}

// storageNames is the set of the storages' names, which are their claims'.
func storageNames(storages []agentv1alpha1.StorageSpec) map[string]bool {
	names := map[string]bool{}
	for _, st := range storages {
		names[st.Name] = true
	}
	return names
}

// validateExternalMCPCredentialsRefs refuses an external MCP server whose
// credentialsRef names a Secret with one of the name forms of
// agentv1alpha1.IsExternalMCPReservedSecretName (the credential Secrets that
// the operator writes), the Secret of a forge's credentialsRef, or a key of
// the shared credentials Secret that the chart or the operator uses
// (agentv1alpha1.IsSharedCredentialsSecretKey). The render
// leaves such an item out (ValidExternalMCPServers), because the chart's
// default failurePolicy is Ignore. A guard against a misconfiguration by the
// CR's author, as validateBusCredentialSource is.
func validateExternalMCPCredentialsRefs(platformAgent *agentv1alpha1.PlatformAgent) field.ErrorList {
	integration := platformAgent.Spec.Integration
	if integration == nil {
		return nil
	}
	var errs field.ErrorList
	for i, server := range integration.MCPServers {
		name := server.CredentialsRef.Name
		path := integrationFieldRoot.Child("mcpServers").Index(i).Child("credentialsRef", "name")
		switch {
		case agentv1alpha1.IsExternalMCPReservedSecretName(name):
			errs = append(errs, field.Forbidden(path, fmt.Sprintf(externalMCPOperatorSecretForbiddenFmt, name)))
		case integration.ExternalMCPCredentialsRefNamesForgeSecret(name):
			errs = append(errs, field.Forbidden(path, fmt.Sprintf(externalMCPForgeSecretForbiddenFmt, name)))
		case agentv1alpha1.IsSharedCredentialsSecretKey(name, server.CredentialsRef.Key):
			keyPath := integrationFieldRoot.Child("mcpServers").Index(i).Child("credentialsRef", "key")
			errs = append(errs, field.Forbidden(keyPath, fmt.Sprintf(externalMCPSharedKeyForbiddenFmt, server.CredentialsRef.Key, name)))
		}
	}
	return errs
}

// integrationFieldRoot is the spec path the forge declaration hangs off.
var integrationFieldRoot = field.NewPath("spec", "integration")

// validateGitIntegration checks the forge declaration against the rules of the
// providers it names, one error per field rather than stopping at the first,
// and returns the declarations that are valid but do nothing as warnings.
func validateGitIntegration(integration *agentv1alpha1.PlatformAgentIntegrationSpec) (field.ErrorList, admission.Warnings) {
	var errs field.ErrorList
	if integration == nil {
		return errs, nil
	}
	resolved, err := integration.ResolveGit()
	if err != nil {
		// Both spellings set. Neither field is at fault on its own, so the error
		// hangs off the integration itself.
		return append(errs, field.Invalid(integrationFieldRoot, "", err.Error())), nil
	}
	for _, p := range resolved.Problems() {
		errs = append(errs, field.Invalid(integrationPath(p.Path), p.Value, p.Err.Error()))
	}
	return errs, resolved.Warnings()
}

// integrationPath renders an IntegrationFieldPath under spec.integration.
func integrationPath(p agentv1alpha1.IntegrationFieldPath) *field.Path {
	path := integrationFieldRoot.Child(p.List)
	if p.Index >= 0 {
		path = path.Index(p.Index)
	}
	if p.Field != "" {
		path = path.Child(p.Field)
	}
	return path
}

// validateContainerSecurity refuses each securityContext setting
// controller.ContainerSecurityRefusals names; the render leaves such a
// container out of the Pod (ContainersDropped).
func validateContainerSecurity(sc *corev1.SecurityContext, path *field.Path) field.ErrorList {
	var errs field.ErrorList
	for _, r := range controller.ContainerSecurityRefusals(sc) {
		errs = append(errs, field.Forbidden(path.Child("securityContext", r.Field...), r.Message))
	}
	return errs
}

// ValidateDelete implements admission.Validator so a webhook will be registered for the type PlatformAgent.
func (v *PlatformAgentCustomValidator) ValidateDelete(ctx context.Context, platformAgent *agentv1alpha1.PlatformAgent) (admission.Warnings, error) {
	platformagentlog.Info("validating PlatformAgent deletion", "name", platformAgent.Name)

	if platformAgent.Annotations != nil && platformAgent.Annotations[PreventDeletionAnnotation] == "true" {
		return nil, apierrors.NewForbidden(
			schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "platformagents"},
			platformAgent.Name,
			fmt.Errorf("deletion is blocked by annotation %s=true", PreventDeletionAnnotation),
		)
	}

	return nil, nil
}

var (
	// gcpNameRE is HarnessSpec's location and clusterName schema pattern.
	gcpNameRE = regexp.MustCompile(`^[a-z0-9][a-z0-9-]*$`)
	// gcpProjectRE is the projectId schema pattern: a plain, domain-scoped or
	// partitioned project ID.
	gcpProjectRE = regexp.MustCompile(`^([a-z0-9][a-z0-9.-]*:)?[a-z0-9][a-z0-9-]*$`)
	// pubsubNameRE is GoogleChatSpec's topic and subscription schema pattern.
	pubsubNameRE = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9._~%+-]{2,254}$`)
)

// validateGCPResourceNames holds spec.harness's project, location and cluster
// and spec.integration.googleChat's project, topic and subscription to the
// schema's GCP name patterns: each is passed to gcloud as an argument. An
// empty value is left to the fields' own required rules. On an update a value
// equal to the stored one is not checked, as CRD validation ratcheting leaves
// it, so an object stored before the patterns existed can still be edited
// elsewhere.
func validateGCPResourceNames(oldObj, pa *agentv1alpha1.PlatformAgent) field.ErrorList {
	type name struct {
		path      *field.Path
		value     string
		old       string
		re        *regexp.Regexp
		maxLength int
	}
	var names []name
	if h := pa.Spec.Harness; h != nil {
		var old agentv1alpha1.HarnessSpec
		if oldObj != nil && oldObj.Spec.Harness != nil {
			old = *oldObj.Spec.Harness
		}
		hp := field.NewPath("spec", "harness")
		names = append(names,
			name{hp.Child("projectId"), h.ProjectID, old.ProjectID, gcpProjectRE, 128},
			name{hp.Child("location"), h.Location, old.Location, gcpNameRE, 63},
			name{hp.Child("clusterName"), h.ClusterName, old.ClusterName, gcpNameRE, 63},
		)
	}
	if pa.Spec.Integration != nil && pa.Spec.Integration.GoogleChat != nil {
		gc := pa.Spec.Integration.GoogleChat
		var old agentv1alpha1.GoogleChatSpec
		if oldObj != nil && oldObj.Spec.Integration != nil && oldObj.Spec.Integration.GoogleChat != nil {
			old = *oldObj.Spec.Integration.GoogleChat
		}
		gp := field.NewPath("spec", "integration", "googleChat")
		names = append(names,
			name{gp.Child("projectId"), gc.ProjectID, old.ProjectID, gcpProjectRE, 128},
			name{gp.Child("topicName"), gc.TopicName, old.TopicName, pubsubNameRE, 255},
			name{gp.Child("subscriptionName"), gc.SubscriptionName, old.SubscriptionName, pubsubNameRE, 255},
		)
	}
	var errs field.ErrorList
	for _, n := range names {
		if n.value == "" || (oldObj != nil && n.value == n.old) {
			continue
		}
		if len(n.value) > n.maxLength || !n.re.MatchString(n.value) {
			errs = append(errs, field.Invalid(n.path, n.value, fmt.Sprintf("must be a valid Google Cloud resource name (%s, at most %d characters)", n.re.String(), n.maxLength)))
		}
	}
	return errs
}
