package authcallout

import (
	"context"
	"io"
	"log/slog"
	"os"
	"slices"
	"testing"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
	authnv1 "k8s.io/api/authentication/v1"
)

// The operator's map with spec.harness.tuning.triage.watcherSubmit on
// (k8s-operator: TestRenderedTriageWatchersFixture writes the fixture): the
// gateway pod's ServiceAccount holds the agent's entry for the bus audience,
// triage-watchers' for the agent-api-auth container's own audience, and
// alert-webhook's for the alert-webhook audience.
const (
	triageWatchersFixturePath = "testdata/rendered-identity-map-triage-watchers.json"
	renderedGatewayPodSA      = "system:serviceaccount:kubeagents-system:agent-gateway-agent"
	renderedBusAudience       = "a2a-bus"
	renderedAgentAPIAuthAud   = "a2a-bus-agent-api-auth"
	renderedAlertWebhookAud   = "a2a-bus-alert-webhook"
	triageBusToken            = "token-for-the-gateway-pods-bus-audience"
	triageAgentAPIAuthToken   = "token-for-agent-api-auth-alone"
	triageAlertWebhookToken   = "token-for-the-alert-webhook-audience"
)

var (
	triageWatchersPublish   = []string{"a2a.trigger.event-watcher.submit", "a2a.trigger.drift-detector.submit"}
	triageWatchersSubscribe = []string{"a2a.trigger.reply.event-watcher.>", "a2a.trigger.reply.drift-detector.>"}
	alertWebhookPublish     = []string{"a2a.trigger.alert-webhook.submit"}
	alertWebhookSubscribe   = []string{"a2a.trigger.reply.alert-webhook.>"}
)

func renderedTriageWatchersMap(t *testing.T) []byte {
	t.Helper()
	raw, err := os.ReadFile(triageWatchersFixturePath)
	if err != nil {
		t.Fatalf("reading %s: %v\nRegenerate with: go test ./internal/controller/ -run 'Fixture' -update (in k8s-operator)", triageWatchersFixturePath, err)
	}
	return raw
}

// The map parses, and each audience of the gateway pod's ServiceAccount
// resolves to its own entry: the bus audience to the agent, the agent-api-auth
// audience to triage-watchers with exactly the two watchers' submit grants,
// and the alert-webhook audience to alert-webhook with exactly its own.
func TestTheOperatorsTriageWatchersMapParses(t *testing.T) {
	m, err := ParseIdentityMap(renderedTriageWatchersMap(t))
	if err != nil {
		t.Fatalf("the operator's map with the watchers' submit on does not parse: %v", err)
	}
	agent, ok := m.Lookup(renderedGatewayPodSA, "")
	if !ok || agent.User != "agent" {
		t.Errorf("bus audience entry = %+v, %v; want the agent", agent, ok)
	}
	id, ok := m.Lookup(renderedGatewayPodSA, renderedAgentAPIAuthAud)
	if !ok {
		t.Fatal("the operator's map has no agent-api-auth audience entry")
	}
	if id.User != "triage-watchers" || id.Account != AccountApp || id.Narrowing != "" ||
		!slices.Equal(id.Grants.Publish, triageWatchersPublish) || !slices.Equal(id.Grants.Subscribe, triageWatchersSubscribe) ||
		len(id.Grants.DenyPublish) > 0 || len(id.Grants.DenySubscribe) > 0 {
		t.Errorf("agent-api-auth audience entry = %+v", id)
	}
	alert, ok := m.Lookup(renderedGatewayPodSA, renderedAlertWebhookAud)
	if !ok {
		t.Fatal("the operator's map has no alert-webhook audience entry")
	}
	if alert.User != "alert-webhook" || alert.Account != AccountApp || alert.Narrowing != "" ||
		!slices.Equal(alert.Grants.Publish, alertWebhookPublish) || !slices.Equal(alert.Grants.Subscribe, alertWebhookSubscribe) ||
		len(alert.Grants.DenyPublish) > 0 || len(alert.Grants.DenySubscribe) > 0 {
		t.Errorf("alert-webhook audience entry = %+v", alert)
	}
}

// Through authorize, with the callout accepting the two extra audiences as the
// operator configures them: the agent-api-auth token mints triage-watchers
// with the two watchers' submit grants and nothing more, the alert-webhook
// token mints alert-webhook with its own submit grants and nothing more, and
// the pod's bus token still mints the agent. Neither extra audience's token
// mints a subject of the other's.
func TestTheRenderedTriageWatchersEntryMintsOnlyForItsAudience(t *testing.T) {
	issuerKP, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatal(err)
	}
	issuerSeed, _ := issuerKP.Seed()
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	store := NewStore(log)
	if err := store.Update(renderedTriageWatchersMap(t)); err != nil {
		t.Fatalf("loading the rendered map: %v", err)
	}
	audiences := map[string]string{
		triageBusToken:          renderedBusAudience,
		triageAgentAPIAuthToken: renderedAgentAPIAuthAud,
		triageAlertWebhookToken: renderedAlertWebhookAud,
	}
	review := reviewer(t, func(req *authnv1.TokenReview) (*authnv1.TokenReview, error) {
		aud, known := audiences[req.Spec.Token]
		if !known || !slices.Contains(req.Spec.Audiences, aud) {
			req.Status = authnv1.TokenReviewStatus{Authenticated: false, Error: "token audiences are invalid"}
			return req, nil
		}
		req.Status = authnv1.TokenReviewStatus{Authenticated: true, User: authnv1.UserInfo{Username: renderedGatewayPodSA}, Audiences: []string{aud}}
		return req, nil
	})
	validator, err := NewTokenValidator(review, renderedBusAudience, renderedAgentAPIAuthAud, renderedAlertWebhookAud)
	if err != nil {
		t.Fatal(err)
	}
	svc, err := NewService(store, validator, Config{IssuerSeed: string(issuerSeed), ReservedPrincipals: renderedFixtureAuthUsers(t), ReservedAddressees: renderedFixtureAddressees(t)}, log)
	if err != nil {
		t.Fatal(err)
	}
	authorize := func(token string) decision {
		t.Helper()
		req := &jwt.AuthorizationRequestClaims{}
		req.ConnectOptions.Token = token
		d, err := svc.authorize(context.Background(), req)
		if err != nil {
			t.Fatalf("authorize(%s): %v", token, err)
		}
		return d
	}
	d := authorize(triageAgentAPIAuthToken)
	if d.user != "triage-watchers" || !slices.Equal([]string(d.perms.Pub.Allow), triageWatchersPublish) ||
		!slices.Equal([]string(d.perms.Sub.Allow), triageWatchersSubscribe) {
		t.Errorf("the agent-api-auth token minted %q publish %v subscribe %v", d.user, d.perms.Pub.Allow, d.perms.Sub.Allow)
	}
	d = authorize(triageAlertWebhookToken)
	if d.user != "alert-webhook" || !slices.Equal([]string(d.perms.Pub.Allow), alertWebhookPublish) ||
		!slices.Equal([]string(d.perms.Sub.Allow), alertWebhookSubscribe) {
		t.Errorf("the alert-webhook token minted %q publish %v subscribe %v", d.user, d.perms.Pub.Allow, d.perms.Sub.Allow)
	}
	if d := authorize(triageBusToken); d.user != "agent" {
		t.Errorf("the pod's bus token minted %q, want the agent", d.user)
	}
}
