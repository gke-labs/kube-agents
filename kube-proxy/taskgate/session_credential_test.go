package taskgate

import (
	"testing"

	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// A credential the session-signing key signed (#5624, Track 7) is the
// credential broker's, for its session role alone. The gate trusts the
// task-signing key, so it refuses one for the key, whatever its shape.
func TestASessionKeyCredentialIsRefused(t *testing.T) {
	_, pub := newTestKey(t)
	sessionKP, _ := newTestKey(t)
	hook := New(Config{Identities: testIdentities(), SigningKeys: []string{pub}, MaxLifetime: testLifetime}, nil, nil)
	claimsOnly := testClaims()
	claimsOnly.Target = nil
	claimsOnly.Requester = &taskcred.Requester{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	claimsOnly.Interactive = true
	for name, c := range map[string]taskcred.Claims{
		"claims-only":                  claimsOnly,
		"naming this worker's cluster": testClaims(),
	} {
		t.Run(name, func(t *testing.T) {
			credential := mintTest(t, sessionKP, c)
			assertRefused(t, hook(testAttrs(testWorker, testClusterID, testExtra(), credential)), ReasonTaskCredential, credential)
		})
	}
}
