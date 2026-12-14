package controller

import (
	"context"
	"fmt"
	"sync"
	"unicode/utf8"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// profileNamespaceConditionType is the PlatformAgent condition that carries a
// failure confined to the AgentProfile namespace (#3793). The namespace is
// optional, so such a failure never stops the agent's own namespace
// (profileNamespaceFailure): until this condition, it showed only as a
// Warning Event and in the operator log.
//
// It is False, with reason ProfileNamespaceFailed and the pass's first
// failure as its message, on a pass that hit one. It is removed by a full
// pass (updateStatusReady) that hit none: every site that can fail runs
// before that write in the same pass, and none can fail while the namespace
// is absent, so a full pass with no failure is a clean one. A pass that parks
// early (updateStatusDegraded) writes it when that pass failed and otherwise
// leaves it as it stands, since such a pass never reached most of the sites,
// and a pass that ends in an error writes no status at all. A site behind a
// gate of its own (kube-proxy's Role apply after a failed read, the served
// keys only while the probe is up) can be skipped by a full pass, which then
// clears the condition for that pass and the next failing pass sets it again:
// one write each way, not a loop. Failures during deletion never surface, as
// the deletion path writes no status.
const profileNamespaceConditionType = "ProfileNamespaceReady"

// profileNamespaceMessageMax bounds the condition's message: an API error
// can be long, and the message is read in kubectl describe.
const profileNamespaceMessageMax = 1024

// profileNamespaceFailures collects one reconcile pass's profile-namespace
// failures. Reconcile puts one in the pass's context
// (withProfileNamespaceFailures), every failure site adds to it through
// profileNamespaceFailure, and the status writers read it.
type profileNamespaceFailures struct {
	mu    sync.Mutex
	first string
	count int
}

type profileNamespaceFailuresKey struct{}

// withProfileNamespaceFailures returns ctx carrying a fresh collector for one
// reconcile pass. It is a pointer, so it survives the context values the pass
// adds after it.
func withProfileNamespaceFailures(ctx context.Context) context.Context {
	return context.WithValue(ctx, profileNamespaceFailuresKey{}, &profileNamespaceFailures{})
}

// profileNamespaceFailuresFrom is the pass's collector, or nil when ctx
// carries none (a helper called outside Reconcile, as some tests do).
func profileNamespaceFailuresFrom(ctx context.Context) *profileNamespaceFailures {
	f, _ := ctx.Value(profileNamespaceFailuresKey{}).(*profileNamespaceFailures)
	return f
}

func (f *profileNamespaceFailures) add(message string) {
	if f == nil {
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.count == 0 {
		f.first = message
	}
	f.count++
}

// message is the condition's message for the pass, or "" when it failed
// nowhere. The first failure, and how many more the pass had, so the text is
// the same from one failing pass to the next and the status is not rewritten
// on every pass.
func (f *profileNamespaceFailures) message() string {
	if f == nil {
		return ""
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.count == 0 {
		return ""
	}
	msg := f.first
	if len(msg) > profileNamespaceMessageMax {
		// Cut on a rune boundary: a cut through a multibyte character is stored
		// as U+FFFD, so the stored message would never equal this one and every
		// pass would rewrite the status.
		cut := profileNamespaceMessageMax
		for cut > 0 && !utf8.RuneStart(msg[cut]) {
			cut--
		}
		msg = msg[:cut] + "..."
	}
	if f.count > 1 {
		msg = fmt.Sprintf("%s (and %d more profile-namespace failures this pass)", msg, f.count-1)
	}
	return msg
}

// profileNamespaceConditionCurrent reports whether the condition already says
// what a writer would make it say: msg when the pass failed; absent when it
// did not and clearClean is set (a full pass); anything at all when it did
// not and clearClean is unset (a park, which leaves it as it stands). Both
// status writers gate their write on it, so the condition alone never
// rewrites the status on a pass where it would not change.
func profileNamespaceConditionCurrent(agent *agentv1alpha1.PlatformAgent, msg string, clearClean bool) bool {
	existing := meta.FindStatusCondition(agent.Status.Conditions, profileNamespaceConditionType)
	if msg == "" {
		return !clearClean || existing == nil
	}
	return existing != nil && existing.Status == metav1.ConditionFalse &&
		existing.Reason == reasonProfileNamespaceFailed && existing.Message == msg &&
		existing.ObservedGeneration == agent.Generation
}

// setProfileNamespaceCondition writes the condition False with msg when the
// pass failed, and when it did not, removes it on a full pass (clearClean)
// and leaves it on a park. The caller does the API write.
func setProfileNamespaceCondition(agent *agentv1alpha1.PlatformAgent, msg string, clearClean bool, now metav1.Time) {
	if msg == "" {
		if clearClean {
			meta.RemoveStatusCondition(&agent.Status.Conditions, profileNamespaceConditionType)
		}
		return
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               profileNamespaceConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             reasonProfileNamespaceFailed,
		Message:            msg,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: now,
	})
}
