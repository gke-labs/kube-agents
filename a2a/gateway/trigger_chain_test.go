package gateway

import (
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// The dispatcher keeps a trigger's chain off the interactive reserve by the
// requester backend in each child's authority block (#8864). A child's block
// is its parent's attribution with a via of its own (the delegation path's
// AuthorityFromAttribution), so the backend reaches a child and a grandchild
// unchanged; and the trigger ingress writes the constant the dispatcher
// reads.
func TestATriggersRequesterBackendReachesItsChildrenAndGrandchildren(t *testing.T) {
	if triggerRequesterBackend != capability.TriggerRequesterBackend {
		t.Fatalf("the trigger ingress writes %q, the dispatcher reads %q", triggerRequesterBackend, capability.TriggerRequesterBackend)
	}
	parent := Authority{Requester: AuthorityRequester{Principal: "trigger:compliance-audit", Backend: triggerRequesterBackend}}
	attribution := parent.Attribution()
	for depth := 1; depth <= 2; depth++ {
		child, err := AuthorityFromAttribution(attribution)
		if err != nil {
			t.Fatal(err)
		}
		child.Via = &AuthorityVia{TaskID: "task-parent", Session: "fleet-audit"}
		backend, err := capability.RequesterBackendFromAuthority(child.Render(&capability.Ref{Key: "cap", Revision: 1}))
		if err != nil || backend != capability.TriggerRequesterBackend {
			t.Fatalf("depth %d: backend %q, err %v", depth, backend, err)
		}
		attribution = child.Attribution()
	}
}
