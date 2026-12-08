package gateway

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The child-script claim (#8282) is never inherited down a delegation. A
// profile task's child is minted a fresh root grant, which no Narrows
// compares with its parent's. The gateway reads nothing from the parent's
// grant on this path today (mintTaskCapability builds the root from the
// route and the run claims), and nothing on it writes the claim, so this
// test holds the outcome rather than a check: with the parent's grant
// rewritten to bind one (a new revision, as a later mint would write), the
// child's block and root grant name none. A change that copies a claim from
// the parent's grant, its latest revision, or the block fails it. The
// conformance row's scan of the gateway's source is the other half: it
// refuses any gateway code that names the claim.
func TestChildScript_AChildRootUnderAParentBindingOneCarriesNone(t *testing.T) {
	t.Parallel()
	r := startClaimsProfileRig(t, true)
	ctx := context.Background()
	r.adapter.inbox <- profileTurn("discord:cs/child", "chat", nil)
	origin := submissionOn(t, r, "chat")
	ref, present, err := capability.RefFromAuthority(origin.Authority)
	if err != nil || !present {
		t.Fatalf("the parent's grant: %+v, %v, %v", ref, present, err)
	}
	bindChildScript(t, r.url, ref.Key, "drift-record")
	parent := r.execFor(t, origin, "chat")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := parent.PublishArtifact(ctx, delegateArtifactWithParameters(t, "prod-east", "look at prod", nil)); err != nil {
		t.Fatal(err)
	}
	child := submissionOn(t, r, "prod-east")
	if kind := submitKindOf(t, r, "prod-east", child.TaskID); kind != lib.SubmitKindChild {
		t.Fatalf("the child was submitted as %q, want %q", kind, lib.SubmitKindChild)
	}
	if strings.Contains(string(child.Authority), `"childScript"`) {
		t.Fatalf("a profile task's child names a child script on its block: %s", child.Authority)
	}
	if got := grantOf(t, r, child).ChildScript; got != "" {
		t.Fatalf("a profile task's child root binds child script %q, want none", got)
	}
	if script, err := capability.ChildScriptFromAuthority(child.Authority); err != nil || script != "" {
		t.Fatalf("the dispatcher's reader takes child script %q, %v from the child's block, want none", script, err)
	}
}

// bindChildScript rewrites the grant at key to bind script, the way a
// later release's mint would.
func bindChildScript(t *testing.T, url, key, script string) {
	t.Helper()
	nc, err := connectTest(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	kv, err := js.KeyValue(ctx, capability.Bucket)
	if err != nil {
		t.Fatal(err)
	}
	e, err := kv.Get(ctx, key)
	if err != nil {
		t.Fatal(err)
	}
	var entry capability.Entry
	if err := json.Unmarshal(e.Value(), &entry); err != nil {
		t.Fatal(err)
	}
	entry.ChildScript = script
	value, err := json.Marshal(entry)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Update(ctx, key, value, e.Revision()); err != nil {
		t.Fatal(err)
	}
}
