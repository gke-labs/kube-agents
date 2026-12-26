package lib

import (
	"regexp"
	"testing"
)

// Envelope ids come from crypto/rand like the other ids (identifiers.go):
// "env-" and 128 bits as lowercase hex.
var envelopeIDForm = regexp.MustCompile(`^env-[0-9a-f]{32}$`)

func TestEnvelopeIDsComeFromCryptoRandLikeTheOtherIDs(t *testing.T) {
	t.Parallel()
	seen := map[string]bool{}
	for i := 0; i < 1000; i++ {
		env, err := NewMessageEnvelope(Party{Session: "gateway"}, NewTaskID(), NewContextID(), NewCorrelationID(), []byte(`{"role":"user","parts":[{"kind":"text","text":"hi"}],"messageId":"m"}`))
		if err != nil {
			t.Fatalf("NewMessageEnvelope: %v", err)
		}
		if !envelopeIDForm.MatchString(env.EnvelopeID) {
			t.Fatalf("envelope id %q, want env- and 32 lowercase hex characters", env.EnvelopeID)
		}
		if seen[env.EnvelopeID] {
			t.Fatalf("envelope id %q minted twice in %d", env.EnvelopeID, i+1)
		}
		seen[env.EnvelopeID] = true
	}
}

// WithEnvelopeID still sets the id a caller gives.
func TestWithEnvelopeIDStillOverridesTheMintedID(t *testing.T) {
	t.Parallel()
	env, err := NewMessageEnvelope(Party{Session: "gateway"}, NewTaskID(), NewContextID(), NewCorrelationID(), []byte(`{"role":"user","parts":[{"kind":"text","text":"hi"}],"messageId":"m"}`), WithEnvelopeID("env-fixed"))
	if err != nil {
		t.Fatalf("NewMessageEnvelope: %v", err)
	}
	if env.EnvelopeID != "env-fixed" {
		t.Fatalf("envelope id %q, want env-fixed", env.EnvelopeID)
	}
}
