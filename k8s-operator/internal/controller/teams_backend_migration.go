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

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// spec.integration.teams.backend takes "gateway" alone: the A2A gateway serves
// Microsoft Teams for every agent, and the CRD refuses "hermes". An object
// stored with "hermes" before the enum narrowed keeps that value. On
// Kubernetes 1.29 the API server then refuses each write of the object's spec
// or metadata that leaves the value in place, the removal of the finalizer
// included; from 1.30 on it tolerates the unchanged value. This file moves a
// stored "hermes" to "gateway" so the object stays writable and says what
// runs. It is the only reader of the retired value in the operator: the
// render does not read the field (a2aTeamsArmed).
const (
	// teamsBackendRetired is the stored value this file rewrites.
	teamsBackendRetired = "hermes"
	// teamsBackendGateway is the one value the CRD takes.
	teamsBackendGateway = "gateway"
	// teamsBackendMigratedReason is the Event reason for the one-time rewrite.
	teamsBackendMigratedReason = "TeamsBackendMigrated"
	// teamsBackendMigratedMessageFmt names the value the CR carried.
	teamsBackendMigratedMessageFmt = "spec.integration.teams.backend %q is retired; set to %q. The A2A gateway serves Microsoft Teams."
	// teamsBackendMigrationPatch is the merge patch that sets the field.
	teamsBackendMigrationPatch = `{"spec":{"integration":{"teams":{"backend":"` + teamsBackendGateway + `"}}}}`
	// teamsBackendMigrationRefusedReason is the Warning Event reason when
	// admission refuses the patch; the object reconciles as it stands.
	teamsBackendMigrationRefusedReason = "TeamsBackendMigrationRefused"
	// teamsBackendMigrationRefusedMessageFmt names the stored value and the refusal.
	teamsBackendMigrationRefusedMessageFmt = "spec.integration.teams.backend %q is retired but could not be set to %q: %s. The install reconciles as it stands; the operator tries again on each pass."
)

// migrateRetiredTeamsBackend patches a stored spec.integration.teams.backend
// "hermes" to "gateway". An absent field, an empty value and "gateway" get no
// patch. Returns true when it patched, in which case the caller returns and
// lets the update event drive the next pass on the fresh object.
func (r *PlatformAgentReconciler) migrateRetiredTeamsBackend(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	if agent.Spec.Integration == nil || agent.Spec.Integration.Teams == nil || agent.Spec.Integration.Teams.Backend != teamsBackendRetired {
		return false, nil
	}
	if err := r.Patch(ctx, agent, client.RawPatch(types.MergePatchType, []byte(teamsBackendMigrationPatch))); err != nil {
		// The patch changes the spec, so the validating webhook checks the
		// whole object (it checks nothing on an object with a deletion
		// timestamp). A stored object it refuses for another entry stays as
		// it is and reconciles as it stands; the migration is not a reason
		// to stop rendering it.
		if apierrors.IsInvalid(err) || apierrors.IsForbidden(err) {
			logf.FromContext(ctx).Info("the retired spec.integration.teams.backend was not migrated: admission refused the patch", "from", teamsBackendRetired, "error", err.Error())
			if r.Recorder != nil {
				r.Recorder.Eventf(agent, corev1.EventTypeWarning, teamsBackendMigrationRefusedReason, teamsBackendMigrationRefusedMessageFmt, teamsBackendRetired, teamsBackendGateway, err.Error())
			}
			return false, nil
		}
		return false, err
	}
	logf.FromContext(ctx).Info("migrated the retired spec.integration.teams.backend", "from", teamsBackendRetired, "to", teamsBackendGateway)
	if r.Recorder != nil {
		r.Recorder.Eventf(agent, corev1.EventTypeNormal, teamsBackendMigratedReason, teamsBackendMigratedMessageFmt, teamsBackendRetired, teamsBackendGateway)
	}
	return true, nil
}
