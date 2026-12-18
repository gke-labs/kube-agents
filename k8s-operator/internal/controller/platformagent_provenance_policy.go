package controller

import (
	"context"
	"fmt"
	"sync"

	authenticationv1 "k8s.io/api/authentication/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// provenancePolicyMessageMaxChars bounds the ProvenancePolicy condition's
// message, as the HermesCron condition's is.
const provenancePolicyMessageMaxChars = 512

// platformAgentSelf is the operator's own username as the API server reports
// it, asked once and kept, for the PlatformAgent reconciler's checks of the
// admission policies that exempt exactly that identity.
type platformAgentSelf struct {
	mu   sync.Mutex
	name string
}

// operatorUsername is the operator's username (a SelfSubjectReview, which
// every authenticated identity may create), asked once and kept.
func (r *PlatformAgentReconciler) operatorUsername(ctx context.Context) (string, error) {
	r.self.mu.Lock()
	defer r.self.mu.Unlock()
	if r.self.name != "" {
		return r.self.name, nil
	}
	review := &authenticationv1.SelfSubjectReview{}
	if err := r.Create(ctx, review); err != nil {
		return "", err
	}
	if review.Status.UserInfo.Username == "" {
		return "", fmt.Errorf("the API server reported no username")
	}
	r.self.name = review.Status.UserInfo.Username
	return r.self.name, nil
}

// reconcileProvenancePolicy writes the ProvenancePolicy condition: True only
// while the provenance admission policy and its binding hold as shipped
// (provenancePolicyInPlace), False otherwise, recomputed on every pass and
// never kept from the last one. A migrated schedule's unattended tier and
// the Hermes cron retirement's yield list trust the migration's marks only
// while it is True, so it runs before the Hermes cron step in the same pass.
// A read error reads as not in place, with the error in the message, rather
// than failing the pass: whatever the condition said before stops counting.
func (r *PlatformAgentReconciler) reconcileProvenancePolicy(ctx context.Context, agent *agentv1alpha1.PlatformAgent) {
	log := logf.FromContext(ctx)
	reader := r.APIReader
	if reader == nil {
		reader = r.Client
	}
	inForce, why, err := provenancePolicyInPlace(ctx, reader, r.operatorUsername, agent.Namespace)
	uid := inForce.uid
	cond := metav1.Condition{
		Type: platformAgentConditionProvenancePolicy, Status: metav1.ConditionTrue, Reason: provenancePolicyReasonInPlace,
		Message:            "the AgentSchedule provenance admission policy " + agentScheduleProvenancePolicyName + " holds as shipped (uid " + string(uid) + ")",
		ObservedGeneration: agent.Generation,
	}
	if err != nil || uid == "" {
		if err != nil {
			why = "can't tell whether the AgentSchedule provenance admission policy holds: " + err.Error()
		}
		cond.Status, cond.Reason, cond.Message = metav1.ConditionFalse, provenancePolicyReasonMissing, why
	}
	cond.Message = truncateForCondition(cond.Message, provenancePolicyMessageMaxChars)
	prior := apimeta.FindStatusCondition(agent.Status.Conditions, platformAgentConditionProvenancePolicy)
	if prior != nil && prior.Status == cond.Status && prior.Reason == cond.Reason && prior.Message == cond.Message && prior.ObservedGeneration == cond.ObservedGeneration {
		return
	}
	before := agent.Status.DeepCopy()
	apimeta.SetStatusCondition(&agent.Status.Conditions, cond)
	if err := r.Status().Update(ctx, agent); err != nil {
		// A conflict is another write to the PlatformAgent since this pass
		// read it (an annotation, another pass): routine, and the next pass
		// writes the condition again, so it isn't logged as an error.
		if apierrors.IsConflict(err) {
			log.V(1).Info("the PlatformAgent changed since this pass read it; the ProvenancePolicy condition is written on the next pass")
		} else {
			log.Error(err, "can't write the ProvenancePolicy condition; leaving the status as it was")
		}
		agent.Status = *before
	}
}
