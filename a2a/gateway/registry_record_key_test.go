package gateway

import (
	"bytes"
	"context"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// seedRecordAt writes raw as the record at the bucket key for sessionKey,
// as another writer would.
func seedRecordAt(t *testing.T, r *rig, sessionKey, raw string) {
	t.Helper()
	kv, err := r.client.KV(context.Background(), lib.SessionStateBucket)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put(context.Background(), kvKey(sessionKey), []byte(raw)); err != nil {
		t.Fatal(err)
	}
}

// storedRecordAt returns the bytes stored at the bucket key for sessionKey.
func storedRecordAt(t *testing.T, r *rig, sessionKey string) []byte {
	t.Helper()
	kv, err := r.client.KV(context.Background(), lib.SessionStateBucket)
	if err != nil {
		t.Fatal(err)
	}
	entry, err := kv.Get(context.Background(), kvKey(sessionKey))
	if err != nil {
		t.Fatal(err)
	}
	return entry.Value()
}

func TestRegistryGetReturnsTheRecordStoredForTheRequestedKey(t *testing.T) {
	ctx := context.Background()
	r := startRig(t)
	key := "discord:g/record-key-same"
	if err := r.g.reg.Put(ctx, &SessionRecord{Key: key, ContextID: "ctx-same", Addressee: "platform", Kind: "group"}); err != nil {
		t.Fatal(err)
	}
	rec, err := r.g.reg.Get(ctx, key)
	if err != nil {
		t.Fatal(err)
	}
	if rec == nil || rec.Key != key || rec.ContextID != "ctx-same" {
		t.Fatalf("Get(%q) = %+v, want the record stored for it", key, rec)
	}
}

func TestRegistryGetReadsARecordNamingAnotherKeyAsAbsent(t *testing.T) {
	ctx := context.Background()
	r := startRig(t)
	key := "discord:g/record-key-requested"
	raw := `{"key":"discord:g/record-key-other","contextId":"ctx-other","addressee":"platform","kind":"group"}`
	seedRecordAt(t, r, key, raw)
	rec, err := r.g.reg.Get(ctx, key)
	if err != nil {
		t.Fatalf("Get(%q) err = %v, want none", key, err)
	}
	if rec != nil {
		t.Fatalf("Get(%q) = %+v, want nil for a record stored with another key", key, rec)
	}
	if got := storedRecordAt(t, r, key); !bytes.Equal(got, []byte(raw)) {
		t.Fatalf("stored record = %s, want it unchanged by the read", got)
	}
}

func TestRegistryGetReadsARecordWithNoKeyAsAbsent(t *testing.T) {
	cases := []struct {
		name, key, raw string
	}{
		{"empty key", "discord:g/record-key-empty", `{"key":"","contextId":"ctx-empty","addressee":"platform","kind":"group"}`},
		{"no key field", "discord:g/record-key-missing", `{"contextId":"ctx-missing","addressee":"platform","kind":"group"}`},
		{"empty key requested", "", `{"key":"","contextId":"ctx-blank","addressee":"platform","kind":"group"}`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			r := startRig(t)
			seedRecordAt(t, r, tc.key, tc.raw)
			rec, err := r.g.reg.Get(ctx, tc.key)
			if err != nil {
				t.Fatalf("Get(%q) err = %v, want none", tc.key, err)
			}
			if rec != nil {
				t.Fatalf("Get(%q) = %+v, want nil for a record with no stored key", tc.key, rec)
			}
		})
	}
}

func TestMintSessionDoesNotAdoptARecordNamingAnotherKey(t *testing.T) {
	ctx := context.Background()
	r := startRig(t)
	conv := "discord:g/record-key-mint"
	raw := `{"key":"discord:g/record-key-mint-other","contextId":"ctx-other","addressee":"platform","kind":"group"}`
	seedRecordAt(t, r, conv, raw)
	rec, err := r.g.mintSession(ctx, InboundMessage{Conversation: conv, Kind: "group"})
	if err == nil {
		t.Fatalf("mintSession(%q) = %+v, want an error", conv, rec)
	}
	if rec != nil {
		t.Fatalf("mintSession(%q) = %+v, want no record", conv, rec)
	}
	if got := storedRecordAt(t, r, conv); !bytes.Equal(got, []byte(raw)) {
		t.Fatalf("stored record = %s, want it unchanged by the mint", got)
	}
}
