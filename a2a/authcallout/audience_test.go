package authcallout

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"slices"
	"strings"
	"testing"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
	authnv1 "k8s.io/api/authentication/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// The map keyed on (ServiceAccount, audience): a token projected for an extra
// audience into one container of a pod is a principal of its own beside the
// pod's primary entry, because a container cannot read a volume projected into
// its neighbour.

const (
	extraAudience  = "a2a-bus-sidecar"
	otherAudience  = "a2a-bus-another-sidecar"
	sharedSA       = "system:serviceaccount:kubeagents-system:agent-gateway"
	primaryToken   = "token-for-the-bus"
	extraToken     = "token-for-the-sidecar"
	bothToken      = "token-for-both"
	neitherToken   = "token-for-the-api-server"
	unmappedAudTok = "token-for-another-sidecar"
)

// audienceReviewer answers as the API server does: the status audiences are
// the intersection of the requested ones and the token's own.
func audienceReviewer(t *testing.T, tokenAudiences map[string][]string) *fake.Clientset {
	t.Helper()
	return reviewer(t, func(req *authnv1.TokenReview) (*authnv1.TokenReview, error) {
		own, ok := tokenAudiences[req.Spec.Token]
		if !ok {
			req.Status = authnv1.TokenReviewStatus{Authenticated: false, Error: "invalid bearer token"}
			return req, nil
		}
		var both []string
		for _, a := range req.Spec.Audiences {
			if slices.Contains(own, a) {
				both = append(both, a)
			}
		}
		if len(both) == 0 {
			req.Status = authnv1.TokenReviewStatus{Authenticated: false, Error: "token audiences are invalid"}
			return req, nil
		}
		req.Status = authnv1.TokenReviewStatus{
			Authenticated: true,
			User:          authnv1.UserInfo{Username: sharedSA},
			Audiences:     both,
		}
		return req, nil
	})
}

var tokenAudiences = map[string][]string{
	primaryToken:   {testAudience},
	extraToken:     {extraAudience},
	bothToken:      {testAudience, extraAudience},
	neitherToken:   {"https://kubernetes.default.svc"},
	unmappedAudTok: {otherAudience},
}

func TestValidateRequestsEveryAcceptedAudience(t *testing.T) {
	var seen []string
	c := reviewer(t, func(req *authnv1.TokenReview) (*authnv1.TokenReview, error) {
		seen = slices.Clone(req.Spec.Audiences)
		return authenticated(gatewaySA, testAudience)(req)
	})
	v, err := NewTokenValidator(c, testAudience, extraAudience, otherAudience)
	if err != nil {
		t.Fatalf("NewTokenValidator: %v", err)
	}
	if _, err := v.Validate(context.Background(), "a-token"); err != nil {
		t.Fatalf("Validate: %v", err)
	}
	if want := []string{testAudience, extraAudience, otherAudience}; !slices.Equal(seen, want) {
		t.Errorf("audiences sent = %v, want %v", seen, want)
	}
}

func TestValidateAttestsTheAudienceTheTokenIsBoundTo(t *testing.T) {
	v, err := NewTokenValidator(audienceReviewer(t, tokenAudiences), testAudience, extraAudience)
	if err != nil {
		t.Fatalf("NewTokenValidator: %v", err)
	}
	for token, want := range map[string]string{primaryToken: "", extraToken: extraAudience} {
		got, err := v.Validate(context.Background(), token)
		if err != nil {
			t.Fatalf("Validate(%s): %v", token, err)
		}
		if got.ServiceAccount != sharedSA || got.Audience != want {
			t.Errorf("Validate(%s) = %+v, want %s with audience %q", token, got, sharedSA, want)
		}
	}
}

// A validator configured with no extra audience is the callout as it was:
// a token bound to an audience it was not told about authenticates nothing.
func TestValidateWithoutExtraAudiencesRefusesAnExtraAudiencesToken(t *testing.T) {
	v, err := NewTokenValidator(audienceReviewer(t, tokenAudiences), testAudience)
	if err != nil {
		t.Fatalf("NewTokenValidator: %v", err)
	}
	if got, err := v.Validate(context.Background(), extraToken); err == nil {
		t.Fatalf("Validate accepted a token for an audience it does not serve: %+v", got)
	}
}

func TestValidateRefusesATokenForTwoAcceptedAudiences(t *testing.T) {
	v, err := NewTokenValidator(audienceReviewer(t, tokenAudiences), testAudience, extraAudience)
	if err != nil {
		t.Fatalf("NewTokenValidator: %v", err)
	}
	got, err := v.Validate(context.Background(), bothToken)
	if err == nil {
		t.Fatalf("Validate accepted a token bound to two accepted audiences: %+v", got)
	}
	if got != (Attested{}) {
		t.Errorf("Validate returned %+v alongside an error", got)
	}
	if !strings.Contains(err.Error(), "more than one accepted audience") {
		t.Errorf("error = %v", err)
	}
}

func TestValidateRefusesATokenForNoAcceptedAudience(t *testing.T) {
	// The authenticator ignoring spec.audiences, which the check after
	// Authenticated exists for, with extra audiences configured.
	c := reviewer(t, authenticated(sharedSA, "https://kubernetes.default.svc"))
	v, err := NewTokenValidator(c, testAudience, extraAudience)
	if err != nil {
		t.Fatalf("NewTokenValidator: %v", err)
	}
	_, err = v.Validate(context.Background(), neitherToken)
	if err == nil || !strings.Contains(err.Error(), "not for audience") {
		t.Fatalf("Validate = %v, want a refusal naming the audiences", err)
	}
}

func TestNewTokenValidatorRefusesABadExtraAudience(t *testing.T) {
	for name, extras := range map[string][]string{
		"empty":                    {""},
		"padded":                   {" " + extraAudience},
		"the primary named again":  {testAudience},
		"one extra named twice":    {extraAudience, extraAudience},
		"empty after a good extra": {extraAudience, ""},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := NewTokenValidator(fake.NewSimpleClientset(), testAudience, extras...); err == nil {
				t.Fatalf("a validator with extra audiences %q was built", extras)
			}
		})
	}
}

func audienceMap(entries ...string) string {
	return fmt.Sprintf(`{"version": "aud-1", "identities": [%s]}`, strings.Join(entries, ","))
}

func audienceEntry(user, audience, extra string) string {
	aud := ""
	if audience != "" {
		aud = fmt.Sprintf(`"audience": %q,`, audience)
	}
	return fmt.Sprintf(`{"serviceAccount": %q, %s "user": %q, "account": "APP", %s
		"grants": {"publish": ["a2a.%s.>"], "subscribe": ["_INBOX.%s.>"]}}`, sharedSA, aud, user, extra, user, user)
}

func TestLookupIsKeyedOnTheServiceAccountAndTheAudience(t *testing.T) {
	m, err := ParseIdentityMap([]byte(audienceMap(
		audienceEntry("gateway", "", ""),
		audienceEntry("sidecar", extraAudience, ""),
	)))
	if err != nil {
		t.Fatalf("ParseIdentityMap: %v", err)
	}
	for audience, want := range map[string]string{"": "gateway", extraAudience: "sidecar"} {
		id, ok := m.Lookup(sharedSA, audience)
		if !ok || id.User != want {
			t.Errorf("Lookup(%q) = %q, %v; want %q", audience, id.User, ok, want)
		}
	}
	if id, ok := m.Lookup(sharedSA, otherAudience); ok {
		t.Errorf("Lookup for an audience with no entry found %q", id.User)
	}
}

// An entry for an extra audience alone does not give the ServiceAccount a
// primary entry: the pod's own token still authenticates nothing.
func TestAnExtraAudienceEntryIsNotThePrimaryOne(t *testing.T) {
	m, err := ParseIdentityMap([]byte(audienceMap(audienceEntry("sidecar", extraAudience, ""))))
	if err != nil {
		t.Fatalf("ParseIdentityMap: %v", err)
	}
	if id, ok := m.Lookup(sharedSA, ""); ok {
		t.Errorf("the primary audience found the extra audience's entry %q", id.User)
	}
}

func TestParseIdentityMapRefusesBadAudienceEntries(t *testing.T) {
	cases := map[string]struct {
		raw  string
		want string
	}{
		"two entries for one ServiceAccount and audience": {
			audienceMap(audienceEntry("a", extraAudience, ""), audienceEntry("b", extraAudience, "")),
			"duplicate serviceAccount",
		},
		"two primary entries for one ServiceAccount, as before": {
			audienceMap(audienceEntry("a", "", ""), audienceEntry("b", "", "")),
			"duplicate serviceAccount",
		},
		"one user across two audiences": {
			audienceMap(audienceEntry("a", "", ""), audienceEntry("a", extraAudience, "")),
			"duplicate user",
		},
		"a padded audience": {
			audienceMap(audienceEntry("a", " "+extraAudience, "")),
			"padded",
		},
		"an extra audience's entry that narrows": {
			audienceMap(audienceEntry("a", extraAudience, `"narrowing": "pod",`)),
			"narrows on nothing",
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			_, err := ParseIdentityMap([]byte(tc.raw))
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("ParseIdentityMap = %v, want an error containing %q", err, tc.want)
			}
		})
	}
}

// End to end through authorize: one ServiceAccount, two tokens, two users.
func TestAuthorizeResolvesEachAudienceToItsOwnEntry(t *testing.T) {
	issuerKP, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatal(err)
	}
	issuerSeed, _ := issuerKP.Seed()
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	store := NewStore(log)
	if err := store.Update([]byte(audienceMap(
		audienceEntry("gateway", "", ""),
		audienceEntry("sidecar", extraAudience, ""),
	))); err != nil {
		t.Fatalf("loading the identity map: %v", err)
	}
	validator, err := NewTokenValidator(audienceReviewer(t, tokenAudiences), testAudience, extraAudience, otherAudience)
	if err != nil {
		t.Fatal(err)
	}
	svc, err := NewService(store, validator, Config{IssuerSeed: string(issuerSeed), ReservedPrincipals: renderedFixtureAuthUsers(t), ReservedAddressees: renderedFixtureAddressees(t)}, log)
	if err != nil {
		t.Fatal(err)
	}
	authorize := func(token string) (decision, error) {
		req := &jwt.AuthorizationRequestClaims{}
		req.ConnectOptions.Token = token
		return svc.authorize(context.Background(), req)
	}
	for token, want := range map[string]string{primaryToken: "gateway", extraToken: "sidecar"} {
		d, err := authorize(token)
		if err != nil {
			t.Fatalf("authorize(%s): %v", token, err)
		}
		if d.user != want {
			t.Errorf("authorize(%s) user = %q, want %q", token, d.user, want)
		}
		if pub := d.perms.Pub.Allow; !slices.Equal([]string(pub), []string{"a2a." + want + ".>"}) {
			t.Errorf("authorize(%s) publish = %v, want only its own entry's", token, pub)
		}
	}
	// An accepted audience the map has no entry for refuses, naming it.
	if _, err := authorize(unmappedAudTok); err == nil || !strings.Contains(err.Error(), otherAudience) {
		t.Errorf("authorize for an audience with no entry = %v, want a refusal naming %q", err, otherAudience)
	}
	if _, err := authorize(bothToken); err == nil {
		t.Error("authorize accepted a token bound to two accepted audiences")
	}
}
