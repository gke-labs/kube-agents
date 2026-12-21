package authcallout

import (
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// A credential the session-signing key signed (#5624, Track 7) is the
// credential broker's, for the session role alone. The callout trusts the
// task-signing key, so it refuses one in either audience, for the key.
func TestTheCalloutRefusesASessionKeyCredential(t *testing.T) {
	t.Parallel()
	_, taskPub := taskSigningKey(t)
	sessionKP, _ := taskSigningKey(t)
	svc := newTaskTestService(t, []string{taskPub}, 0)
	requester := &taskcred.Requester{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	for name, token := range map[string]string{
		"the nats audience": taskToken(t, sessionKP, nil),
		"claims-only on the proxy audience": taskToken(t, sessionKP, func(c *taskcred.Claims) {
			c.Audience, c.Requester, c.Interactive = taskcred.AudienceCredentialProxy, requester, true
		}),
	} {
		t.Run(name, func(t *testing.T) {
			d, err := authorizeWithTask(svc, tokenAuditorPod1, token)
			if err == nil {
				t.Fatalf("authorized with grants %+v", d.perms)
			}
			if !strings.Contains(err.Error(), "not a trusted task-signing key") {
				t.Errorf("refusal %q does not name the key", err)
			}
		})
	}
}
