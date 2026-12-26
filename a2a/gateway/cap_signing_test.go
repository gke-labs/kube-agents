package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"

	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// clusterKey writes a fresh cluster nkey seed to a file and returns the
// file's path and the key's public half.
func clusterKey(t *testing.T) (path, public string) {
	t.Helper()
	kp, err := nkeys.CreateCluster()
	if err != nil {
		t.Fatal(err)
	}
	seed, err := kp.Seed()
	if err != nil {
		t.Fatal(err)
	}
	public, err = kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	path = filepath.Join(t.TempDir(), "cap-signing-seed")
	if err := os.WriteFile(path, seed, 0o400); err != nil {
		t.Fatal(err)
	}
	return path, public
}

// rootCapability runs one ask and returns the stored value of the root entry
// the gateway minted for it, with its reference.
func rootCapability(t *testing.T, r *rig, conv string) (capability.Ref, []byte) {
	t.Helper()
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: conv + "-ask", Text: "check the pods on x"}
	origin := r.awaitTask(t, "platform")
	var auth Authority
	if err := json.Unmarshal(origin.Authority, &auth); err != nil {
		t.Fatal(err)
	}
	var grants AuthorityGrants
	if err := json.Unmarshal(auth.Grants, &grants); err != nil {
		t.Fatalf("grants: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	store, err := capability.NewStore(ctx, r.client.JetStream())
	if err != nil {
		t.Fatal(err)
	}
	raw, err := store.GetRevision(ctx, grants.Capability.Key, grants.Capability.Revision)
	if err != nil {
		t.Fatal(err)
	}
	return grants.Capability, raw
}

// A gateway given the signing seed signs every root entry it mints: the
// verifier resolves it with that key listed and refuses it with another.
func TestTheGatewaySignsTheEntriesItMints(t *testing.T) {
	t.Parallel()
	path, public := clusterKey(t)
	_, otherPublic := clusterKey(t)
	r := startRigWith(t, func(c *Config) { c.CapSigningSeedFile = path })

	ref, raw := rootCapability(t, r, "discord:g1/thread-signed")
	if !bytes.Contains(raw, []byte(`,"sig":"`)) {
		t.Fatalf("the minted entry carries no signature: %d bytes", len(raw))
	}
	if got := capEntriesSigned(t, r.g.Metrics()); got != "1" {
		t.Fatalf("%s = %s with the seed, want 1", capEntriesSignedName, got)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	store, err := capability.NewStore(ctx, r.client.JetStream())
	if err != nil {
		t.Fatal(err)
	}
	keys, err := capability.ParseEntryKeys(public)
	if err != nil {
		t.Fatal(err)
	}
	if entry, err := (&capability.Resolver{Store: store, Keys: keys}).Resolve(ctx, "platform", ref); err != nil || entry.Delegate != "platform" {
		t.Fatalf("resolve with the gateway's key listed: %+v, %v", entry, err)
	}
	other, err := capability.ParseEntryKeys(otherPublic)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := (&capability.Resolver{Store: store, Keys: other}).Resolve(ctx, "platform", ref); capability.Reason(err) != "the entry's signature is not valid" {
		t.Fatalf("resolve with another key listed: %v, want the signature refusal", err)
	}
}

// Without the seed the gateway mints unsigned entries, as before.
func TestAGatewayWithoutTheSeedMintsUnsigned(t *testing.T) {
	t.Parallel()
	r := startRigWith(t, nil)
	_, raw := rootCapability(t, r, "discord:g1/thread-unsigned")
	if bytes.Contains(raw, []byte(`"sig"`)) {
		t.Fatal("a gateway with no seed signed the entry")
	}
	if got := capEntriesSigned(t, r.g.Metrics()); got != "0" {
		t.Fatalf("%s = %s with no seed, want 0", capEntriesSignedName, got)
	}
}

// capEntriesSigned reads the gateway's cap_entries_signed series: its value,
// or "absent".
func capEntriesSigned(t *testing.T, m *Metrics) string {
	t.Helper()
	families, err := m.registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range families {
		if f.GetName() == metricsNamespace+"_"+metricsSubsystem+"_"+capEntriesSignedName {
			if len(f.GetMetric()) != 1 {
				t.Fatalf("%d series, want 1", len(f.GetMetric()))
			}
			return strconv.FormatFloat(f.GetMetric()[0].GetGauge().GetValue(), 'f', -1, 64)
		}
	}
	return "absent"
}

// The series is the gateway's own statement of how it mints: 1 with the
// seed, 0 without, and no sample until the gateway has recorded it, so a
// scrape never reads a false 0. The operator records the signed-since gate
// only while every gateway replica reports 1 (#9150 step 2).
func TestCapEntriesSignedSaysWhetherTheGatewaySigns(t *testing.T) {
	m := NewMetrics()
	if got := capEntriesSigned(t, m); got != "absent" {
		t.Fatalf("before the gateway records it: %s, want absent", got)
	}
	m.setCapEntriesSigned(false)
	if got := capEntriesSigned(t, m); got != "0" {
		t.Fatalf("unsigned: %s", got)
	}
	m.setCapEntriesSigned(true)
	if got := capEntriesSigned(t, m); got != "1" {
		t.Fatalf("signed: %s", got)
	}
	var none *Metrics
	none.setCapEntriesSigned(true) // no panic
}

// The production wiring: FromEnv reads the seed's path from
// A2A_CAP_SIGNING_SEED_FILE (trimmed), and leaves it empty when the variable
// is unset. Without this, a dropped line would mint unsigned entries that the
// verifier still accepts, and nothing would fail.
func TestFromEnvReadsTheCapSigningSeedPath(t *testing.T) {
	setBaseEnv(t)
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.CapSigningSeedFile != "" {
		t.Fatalf("CapSigningSeedFile = %q with the variable unset, want empty", cfg.CapSigningSeedFile)
	}

	t.Setenv(EnvCapSigningSeedFile, " /var/run/kube-agents/cap-signing/seed ")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.CapSigningSeedFile != "/var/run/kube-agents/cap-signing/seed" {
		t.Fatalf("CapSigningSeedFile = %q", cfg.CapSigningSeedFile)
	}
}
