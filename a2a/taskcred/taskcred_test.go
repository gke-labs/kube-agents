package taskcred

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/nats-io/jwt/v2"
	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nkeys"
)

const (
	testLifetime = time.Hour
	testSkew     = 30 * time.Second
)

func signingKey(t *testing.T) (nkeys.KeyPair, string) {
	t.Helper()
	kp, err := NewSigningKey()
	if err != nil {
		t.Fatalf("NewSigningKey: %v", err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatalf("PublicKey: %v", err)
	}
	return kp, pub
}

func validClaims(now time.Time) Claims {
	return Claims{
		Task:     "task-1",
		Profile:  "auditor",
		Tier:     "read",
		Pod:      "auditor-read-x7k2p",
		PodUID:   "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0",
		Audience: AudienceNATS,
		Expires:  now.Add(10 * time.Minute),
	}
}

func mint(t *testing.T, kp nkeys.KeyPair, c Claims) string {
	t.Helper()
	tok, err := Mint(kp, c)
	if err != nil {
		t.Fatalf("Mint: %v", err)
	}
	return tok
}

func TestAMintedCredentialVerifiesAndCarriesItsClaims(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	want := validClaims(now)
	got, err := Verify(mint(t, kp, want), []string{pub}, AudienceNATS, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("Verify: %v", err)
	}
	if got.Task != want.Task || got.Profile != want.Profile || got.Tier != want.Tier ||
		got.Pod != want.Pod || got.PodUID != want.PodUID || got.Audience != want.Audience {
		t.Errorf("claims = %+v, want %+v", got, want)
	}
	if got.Expires.Unix() != want.Expires.Unix() {
		t.Errorf("exp = %v, want %v", got.Expires, want.Expires)
	}
	if got.Issuer != pub || got.ID == "" || got.IssuedAt.IsZero() || got.Target != nil {
		t.Errorf("iss/jti/iat/target = %q/%q/%v/%v", got.Issuer, got.ID, got.IssuedAt, got.Target)
	}
}

// Two credentials minted in the same second for the same claims still differ:
// jwt/v2 hashes the standard claims into the jti, and the subject is a nonce.
func TestEveryMintHasItsOwnJTI(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	c := validClaims(now)
	a, err := Verify(mint(t, kp, c), []string{pub}, AudienceNATS, now, testLifetime, testSkew)
	if err != nil {
		t.Fatal(err)
	}
	b, err := Verify(mint(t, kp, c), []string{pub}, AudienceNATS, now, testLifetime, testSkew)
	if err != nil {
		t.Fatal(err)
	}
	if a.ID == b.ID {
		t.Errorf("two mints share jti %q", a.ID)
	}
}

func TestACredentialFromAnUntrustedKeyIsRefused(t *testing.T) {
	kp, _ := signingKey(t)
	_, other := signingKey(t)
	now := time.Now()
	if _, err := Verify(mint(t, kp, validClaims(now)), []string{other}, AudienceNATS, now, testLifetime, testSkew); err == nil {
		t.Fatal("a credential signed by a key the verifier does not trust was accepted")
	}
}

// Rotation: the verifier trusts the old key and the new one at once.
func TestTheSecondTrustedKeyIsAccepted(t *testing.T) {
	_, oldPub := signingKey(t)
	kp, newPub := signingKey(t)
	now := time.Now()
	if _, err := Verify(mint(t, kp, validClaims(now)), []string{oldPub, newPub}, AudienceNATS, now, testLifetime, testSkew); err != nil {
		t.Fatalf("a credential from the second trusted key was refused: %v", err)
	}
}

func TestTheTrustedKeyListIsBounded(t *testing.T) {
	kp, pub := signingKey(t)
	_, b := signingKey(t)
	_, c := signingKey(t)
	now := time.Now()
	tok := mint(t, kp, validClaims(now))
	for name, trusted := range map[string][]string{
		"none":                {},
		"three":               {pub, b, c},
		"an account key":      {accountPub(t)},
		"garbage beside ours": {pub, "not-a-key"},
	} {
		if _, err := Verify(tok, trusted, AudienceNATS, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func accountPub(t *testing.T) string {
	t.Helper()
	kp, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatal(err)
	}
	pub, _ := kp.PublicKey()
	return pub
}

// The Go check of a trusted key is wider than the Python verifier and than what
// signs: nkeys v0.5 makes an ML-DSA cluster key a valid cluster public key. This
// test holds the difference in view. test_task_credential.py holds the other
// side: the Python verifier refuses such a key.
func TestAnMLDSAClusterKeyIsATrustedKeyAndNoSigningKey(t *testing.T) {
	const ed25519PublicKeyChars = 56
	for _, alg := range []nkeys.Alg{nkeys.AlgMLDSA44, nkeys.AlgMLDSA65, nkeys.AlgMLDSA87} {
		pair, err := nkeys.CreatePairWithAlg(nkeys.PrefixByteCluster, alg)
		if err != nil {
			t.Fatalf("%v: CreatePairWithAlg: %v", alg, err)
		}
		pub, err := pair.PublicKey()
		if err != nil {
			t.Fatalf("%v: PublicKey: %v", alg, err)
		}
		if len(pub) <= ed25519PublicKeyChars {
			t.Fatalf("%v: public key of %d characters, want more than %d", alg, len(pub), ed25519PublicKeyChars)
		}
		if !ValidPublicKey(pub) {
			t.Errorf("%v: ValidPublicKey refused an ML-DSA cluster key; the comment on it and task_credential.py say that it accepts one", alg)
		}
		if keys, err := ParseTrustedKeys(pub); err != nil || len(keys) != 1 {
			t.Errorf("%v: ParseTrustedKeys = %d keys, %v; want the one key", alg, len(keys), err)
		}
		seed, err := pair.Seed()
		if err != nil {
			t.Fatalf("%v: Seed: %v", alg, err)
		}
		if _, err := ParseSigningKey(seed); err == nil {
			t.Errorf("%v: ParseSigningKey loaded an ML-DSA seed; only an Ed25519 seed signs", alg)
		}
	}
}

// A credential signed by an account key, whose public half is then trusted,
// is still refused: the issuer must be a task-signing key, not merely listed.
func TestOnlyATaskSigningKeyCanIssue(t *testing.T) {
	acct, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := Mint(acct, validClaims(time.Now())); err == nil {
		t.Error("Mint signed with an account key")
	}
	seed, _ := acct.Seed()
	if _, err := ParseSigningKey(seed); err == nil {
		t.Error("ParseSigningKey accepted an account seed")
	}
	kp, _ := signingKey(t)
	cseed, _ := kp.Seed()
	if _, err := ParseSigningKey(cseed); err != nil {
		t.Errorf("ParseSigningKey refused a cluster seed: %v", err)
	}

	// Hand-signed with the account key through jwt/v2 directly.
	now := time.Now()
	gc := jwt.NewGenericClaims("nonce")
	gc.Audience = string(AudienceNATS)
	gc.Expires = now.Add(time.Minute).Unix()
	gc.Data = map[string]interface{}{"type": TokenType, "task": "t", "profile": "p", "tier": "read", "pod": "p-1", "pod_uid": "u"}
	tok, err := gc.Encode(acct)
	if err != nil {
		t.Fatal(err)
	}
	acctPub, _ := acct.PublicKey()
	if _, err := Verify(tok, []string{acctPub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
		t.Error("a credential issued by a trusted account key was accepted")
	}
}

func TestExpiryAndLifetimeAreRefusedNotClamped(t *testing.T) {
	kp, pub := signingKey(t)
	// Mint stamps iat with the wall clock, so the credential's expiry is
	// fixed and each case moves the verifier's clock instead: remaining is
	// exp minus the verifier's now. The span is the ceiling plus skew, the
	// most the span check allows, so "past the ceiling plus skew" puts the
	// verifier's clock just behind iat (inside the skew) and is refused by
	// the exp-now check alone.
	exp := time.Unix(time.Now().Add(testLifetime+testSkew).Unix(), 0)
	c := validClaims(time.Now())
	c.Expires = exp
	tok := mint(t, kp, c)
	cases := []struct {
		name      string
		remaining time.Duration
		accept    bool
	}{
		{"expired a minute ago", -time.Minute, false},
		{"expired exactly skew ago", -testSkew, false},
		{"expired inside the skew", -testSkew + 2*time.Second, true},
		{"well inside the ceiling", 30 * time.Minute, true},
		{"at the ceiling plus skew", testLifetime + testSkew, true},
		{"past the ceiling plus skew", testLifetime + testSkew + 2*time.Second, false},
		{"a day out", 24 * time.Hour, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			now := exp.Add(-tc.remaining)
			got, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew)
			if tc.accept && err != nil {
				t.Fatalf("refused: %v", err)
			}
			if !tc.accept && err == nil {
				t.Fatalf("accepted with exp %v at %v", got.Expires, now)
			}
			if tc.accept && got.Expires.Unix() != exp.Unix() {
				t.Errorf("exp came back as %v, want %v unchanged", got.Expires, exp)
			}
		})
	}
}

// iat is the wall clock at Mint; a verifier whose clock is behind by more than
// the skew refuses it.
func TestACredentialFromTheFutureIsRefused(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	tok := mint(t, kp, validClaims(now))
	if _, err := Verify(tok, []string{pub}, AudienceNATS, now.Add(-2*testSkew), testLifetime, testSkew); err == nil {
		t.Error("a credential issued after the verifier's now+skew was accepted")
	}
}

func TestTheAudienceMustMatch(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	nats := mint(t, kp, validClaims(now))
	if _, err := Verify(nats, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil {
		t.Error("a nats credential verified for the credential proxy")
	}
	proxy := validClaims(now)
	proxy.Audience = AudienceCredentialProxy
	proxy.Target = &Target{Project: "my-project", Location: "us-central1", Cluster: "prod-1"}
	if _, err := Verify(mint(t, kp, proxy), []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
		t.Error("a credential-proxy credential verified for nats")
	}
}

func TestUnknownAudiencesAreRefused(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	c := validClaims(now)
	c.Audience = "gateway"
	if _, err := Mint(kp, c); err == nil {
		t.Error("Mint accepted an unknown audience")
	}
	if _, err := Verify(mint(t, kp, validClaims(now)), []string{pub}, "gateway", now, testLifetime, testSkew); err == nil {
		t.Error("Verify accepted an unknown expected audience")
	}
	if _, err := Verify(mint(t, kp, validClaims(now)), []string{pub}, "", now, testLifetime, testSkew); err == nil {
		t.Error("Verify accepted an empty expected audience")
	}
	// Signed with an unknown audience, bypassing Mint's check.
	tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) { gc.Audience = "gateway" })
	if _, err := Verify(tok, []string{pub}, "gateway", now, testLifetime, testSkew); err == nil {
		t.Error("a credential naming an unknown audience verified")
	}
}

// handMint signs a credential through jwt/v2 directly, so a test can write
// claims Mint would refuse to.
func handMint(t *testing.T, kp nkeys.KeyPair, now time.Time, edit func(*jwt.GenericClaims)) string {
	t.Helper()
	c := validClaims(now)
	gc := jwt.NewGenericClaims("nonce-for-a-hand-minted-credential")
	gc.Audience = string(c.Audience)
	gc.Expires = c.Expires.Unix()
	gc.Data = map[string]interface{}{
		"type": TokenType, "task": c.Task, "profile": c.Profile, "tier": c.Tier, "pod": c.Pod, "pod_uid": c.PodUID,
	}
	edit(gc)
	tok, err := gc.Encode(kp)
	if err != nil {
		t.Fatal(err)
	}
	return tok
}

func TestMalformedClaimsAreRefused(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	bad := []string{"", "a.b", "*", ">", "a*", "a>", "has space", "tab\there", "UPPER", "-lead", strings.Repeat("a", 64), "a\nb"}
	for _, field := range []string{"task", "profile", "tier", "pod"} {
		for _, v := range bad {
			c := validClaims(now)
			switch field {
			case "task":
				c.Task = v
			case "profile":
				c.Profile = v
			case "tier":
				c.Tier = v
			case "pod":
				c.Pod = v
			}
			if _, err := Mint(kp, c); err == nil {
				t.Errorf("Mint accepted %s %q", field, v)
			}
			tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) { gc.Data[field] = v })
			if _, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
				t.Errorf("Verify accepted %s %q", field, v)
			}
		}
	}
	for _, v := range []string{"", "has space", "a.b", strings.Repeat("a", 65), "UID"} {
		tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) { gc.Data["pod_uid"] = v })
		if _, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
			t.Errorf("Verify accepted pod_uid %q", v)
		}
	}
	for name, edit := range map[string]func(*jwt.GenericClaims){
		"a missing task":      func(gc *jwt.GenericClaims) { delete(gc.Data, "task") },
		"a non-string tier":   func(gc *jwt.GenericClaims) { gc.Data["tier"] = 7 },
		"an unknown claim":    func(gc *jwt.GenericClaims) { gc.Data["grants"] = "a2a.>" },
		"another token type":  func(gc *jwt.GenericClaims) { gc.Data["type"] = "user" },
		"no token type":       func(gc *jwt.GenericClaims) { delete(gc.Data, "type") },
		"no expiry":           func(gc *jwt.GenericClaims) { gc.Expires = 0 },
		"a future not-before": func(gc *jwt.GenericClaims) { gc.NotBefore = now.Add(time.Hour).Unix() },
		"a target under nats": func(gc *jwt.GenericClaims) { gc.Data["target"] = Target{"p", "l", "c"} },
		"an empty target": func(gc *jwt.GenericClaims) {
			gc.Audience = string(AudienceCredentialProxy)
			gc.Data["target"] = Target{}
		},
		"a spaced target name": func(gc *jwt.GenericClaims) {
			gc.Audience = string(AudienceCredentialProxy)
			gc.Data["target"] = Target{"p", "l", "c d"}
		},
	} {
		aud := AudienceNATS
		tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) {
			edit(gc)
			aud = Audience(gc.Audience)
		})
		if _, err := Verify(tok, []string{pub}, aud, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestATargetIsForTheCredentialProxyAlone(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	target := &Target{Project: "my-project", Location: "us-central1", Cluster: "prod-1"}

	c := validClaims(now)
	c.Target = target
	if _, err := Mint(kp, c); err == nil {
		t.Error("Mint put a target on a nats credential")
	}

	c.Audience = AudienceCredentialProxy
	got, err := Verify(mint(t, kp, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("a proxy credential with a target was refused: %v", err)
	}
	if got.Target == nil || *got.Target != *target {
		t.Errorf("target = %+v, want %+v", got.Target, target)
	}

	// With no target it is a report credential, a claims-only one, or
	// nothing (#5619, #5624): see
	// TestATargetlessProxyCredentialIsAReportOrClaimsOnlyCredential.
	c.Target = nil
	if _, err := Mint(kp, c); err == nil {
		t.Error("Mint made a read-tier proxy credential with no target and no trigger")
	}
}

// A proxy credential with no target confines nothing, so Go holds it to the
// Python verifier's rule (#5619): only a ReportTier task with a trigger may
// omit the target, at Mint and at Verify both, beside the claims-only shape
// (#5624), which TestAClaimsOnlyCredential covers.
func TestATargetlessProxyCredentialIsAReportOrClaimsOnlyCredential(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	trig := Trigger{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit"}
	report := validClaims(now)
	report.Audience, report.Tier, report.Trigger = AudienceCredentialProxy, ReportTier, &trig
	got, err := Verify(mint(t, kp, report), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil || got.Target != nil || got.Trigger == nil || *got.Trigger != trig || got.Tier != ReportTier {
		t.Fatalf("a report credential: %+v, %v", got, err)
	}
	if !got.ReportOnly(nil) || got.ClaimsOnly(nil) {
		t.Errorf("a report credential: ReportOnly %v, ClaimsOnly %v; want true, false", got.ReportOnly(nil), got.ClaimsOnly(nil))
	}

	for name, edit := range map[string]func(*Claims){
		"the read tier, a trigger":        func(c *Claims) { c.Tier = "read" },
		"a custom tier, a trigger":        func(c *Claims) { c.Tier = "nightly" },
		"the unattended tier, no trigger": func(c *Claims) { c.Trigger = nil },
	} {
		c := report
		edit(&c)
		if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), "names no target") {
			t.Errorf("%s: Mint err = %v; want the no-target refusal", name, err)
		}
		tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) {
			gc.Audience = string(AudienceCredentialProxy)
			gc.Data["tier"] = c.Tier
			if c.Trigger != nil {
				gc.Data["trigger"] = map[string]any{"name": c.Trigger.Name, "origin": c.Trigger.Origin, "stream": c.Trigger.Stream}
			}
		})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: Verify accepted a proxy credential with no target", name)
		}
	}
}

// Any edit to the payload after signing breaks the signature.
func TestATamperedPayloadIsRefused(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	tok := mint(t, kp, validClaims(now))
	parts := strings.Split(tok, ".")
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		t.Fatal(err)
	}
	var body map[string]interface{}
	if err := json.Unmarshal(raw, &body); err != nil {
		t.Fatal(err)
	}
	body["nats"].(map[string]interface{})["task"] = "task-2"
	edited, _ := json.Marshal(body)
	parts[1] = base64.RawURLEncoding.EncodeToString(edited)
	if _, err := Verify(strings.Join(parts, "."), []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
		t.Error("a credential whose task was edited after signing was accepted")
	}

	// A v1 header over the same payload and signature is refused too.
	v1, _ := json.Marshal(jwt.Header{Type: jwt.TokenTypeJwt, Algorithm: jwt.AlgorithmNkeyOld})
	parts = strings.Split(tok, ".")
	parts[0] = base64.RawURLEncoding.EncodeToString(v1)
	if _, err := Verify(strings.Join(parts, "."), []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
		t.Error("a v1-header credential was accepted")
	}

	for _, junk := range []string{"", "a.b", "a.b.c", tok + "x"} {
		if _, err := Verify(junk, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
			t.Errorf("%q was accepted", junk)
		}
	}
}

// signRaw signs a hand-written payload. v1 signs the payload segment alone,
// the way jwt v1 did; v2 signs header.payload.
func signRaw(t *testing.T, kp nkeys.KeyPair, alg, payload string) string {
	t.Helper()
	head, _ := json.Marshal(jwt.Header{Type: jwt.TokenTypeJwt, Algorithm: alg})
	h := base64.RawURLEncoding.EncodeToString(head)
	p := base64.RawURLEncoding.EncodeToString([]byte(payload))
	input := h + "." + p
	if alg == jwt.AlgorithmNkeyOld {
		input = p
	}
	sig, err := kp.Sign([]byte(input))
	if err != nil {
		t.Fatal(err)
	}
	return h + "." + p + "." + base64.RawURLEncoding.EncodeToString(sig)
}

// A genuine v1 credential, signed the v1 way by a trusted key, so its
// signature verifies: refused for its header alone. jwt/v2 v2.9+ picks v1
// verification only when the payload's nats.version is <= 1 (otherwise the
// legacy "ed25519" header verifies as v2 over header.payload), so test both.
func TestARealV1CredentialIsRefused(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	parts := strings.Split(mint(t, kp, validClaims(now)), ".")
	raw, _ := base64.RawURLEncoding.DecodeString(parts[1])

	v1Payload := strings.Replace(string(raw), `"version":2`, `"version":1`, 1)
	if v1Payload == string(raw) {
		t.Fatal("the minted payload did not carry version 2")
	}
	v1 := signRaw(t, kp, jwt.AlgorithmNkeyOld, v1Payload)
	if _, err := jwt.DecodeGeneric(v1); err != nil {
		t.Fatalf("the hand-made v1 token is not a valid v1 JWT, so this test proves nothing: %v", err)
	}
	if _, err := Verify(v1, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "header") {
		t.Errorf("a validly signed v1 credential: %v, want a header refusal", err)
	}

	// jwt/v2 v2.9+ also accepts the legacy "ed25519" header on a v2 payload
	// when signed over header.payload. Only checkHeader stands between this
	// token and acceptance.
	head, _ := json.Marshal(jwt.Header{Type: jwt.TokenTypeJwt, Algorithm: jwt.AlgorithmNkeyOld})
	h := base64.RawURLEncoding.EncodeToString(head)
	p := parts[1]
	sig, err := kp.Sign([]byte(h + "." + p))
	if err != nil {
		t.Fatal(err)
	}
	legacyAlgV2 := h + "." + p + "." + base64.RawURLEncoding.EncodeToString(sig)
	if _, err := jwt.DecodeGeneric(legacyAlgV2); err != nil {
		t.Fatalf("the hand-made legacy-alg v2 token did not decode, so this check proves nothing: %v", err)
	}
	if _, err := Verify(legacyAlgV2, []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "header") {
		t.Errorf("a validly signed v2 credential with legacy ed25519 header: %v, want a header refusal", err)
	}
}

// The payload is read with exact keys: no duplicates, no case variants of an
// allowed key, no unknown top-level claim. Each variant below is validly
// signed by a trusted key and decodes under encoding/json to a credential that
// would otherwise verify.
func TestClaimKeysAreReadExactly(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	base := fmt.Sprintf(`{"jti":"J","iat":%d,"iss":%q,"sub":"nonce","aud":"nats","exp":%d,`+
		`"nats":{"type":"kube-agents-task","version":2,"task":"task-1","profile":"auditor","tier":"read","pod":"auditor-read-x7k2p","pod_uid":"uid-1"}}`,
		now.Unix(), pub, now.Add(10*time.Minute).Unix())
	if _, err := Verify(signRaw(t, kp, jwt.AlgorithmNkey, base), []string{pub}, AudienceNATS, now, testLifetime, testSkew); err != nil {
		t.Fatalf("the base payload was refused, so the variants prove nothing: %v", err)
	}
	for name, edit := range map[string][2]string{
		"a duplicate aud":             {`"aud":"nats"`, `"aud":"credential-proxy","aud":"nats"`},
		"an AUD beside aud":           {`"aud":"nats"`, `"aud":"credential-proxy","AUD":"nats"`},
		"a duplicate task":            {`"task":"task-1"`, `"task":"task-2","task":"task-1"`},
		"a case-variant Task":         {`"task":"task-1"`, `"Task":"task-1"`},
		"a case-variant TYPE":         {`"type":"kube-agents-task"`, `"TYPE":"kube-agents-task"`},
		"a case-variant Exp":          {`"exp":`, `"Exp":`},
		"an unknown top-level claim":  {`"sub":"nonce"`, `"sub":"nonce","grants":"a2a.>"`},
		"an unknown top-level object": {`"sub":"nonce"`, `"sub":"nonce","perms":{"pub":">"}`},
	} {
		payload := strings.Replace(base, edit[0], edit[1], 1)
		if payload == base {
			t.Fatalf("%s: the edit did not apply", name)
		}
		if _, err := Verify(signRaw(t, kp, jwt.AlgorithmNkey, payload), []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestTheConsumerStemIsUnambiguous(t *testing.T) {
	if got := ConsumerStem("auditor-read-x7k2p", "task-1"); got != "auditor-read-x7k2p_task-1" {
		t.Errorf("ConsumerStem = %q", got)
	}
	// "-" would let pod "a-b" with task "c" collide with pod "a" and task
	// "b-c"; "_" is in neither half's alphabet.
	if ConsumerStem("a-b", "c") == ConsumerStem("a", "b-c") {
		t.Error("two (pod, task) pairs share a stem")
	}
	// The longest inputs: a pod name and a task id are each a DNS-1123
	// label, at most 63 bytes.
	long := ConsumerStem(strings.Repeat("p", 63), strings.Repeat("t", 63))
	if len(long) != 127 {
		t.Errorf("the longest stem is %d bytes, want 127", len(long))
	}
	for _, role := range []string{"origin", "in", "events"} {
		if n := len(long + "-" + role); n > natsserver.JSMaxNameLen {
			t.Errorf("the longest %s consumer name is %d bytes, past nats-server's JSMaxNameLen (%d)", role, n, natsserver.JSMaxNameLen)
		}
	}
}

// The credential's own span is held to the ceiling too: one minted for longer
// is refused even once enough of it has passed that exp-now would fit.
func TestACredentialSpanningMoreThanTheCeilingIsRefused(t *testing.T) {
	kp, pub := signingKey(t)
	minted := time.Now()
	c := validClaims(minted)
	c.Expires = minted.Add(testLifetime + testSkew + 5*time.Minute)
	tok := mint(t, kp, c)
	later := minted.Add(10 * time.Minute) // exp-now is now inside the ceiling
	if _, err := Verify(tok, []string{pub}, AudienceNATS, later, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "spans") {
		t.Errorf("a credential spanning past the ceiling: %v, want a span refusal", err)
	}
	// Control: the same check passes a span inside the ceiling plus skew.
	c.Expires = minted.Add(testLifetime + testSkew - time.Second)
	if _, err := Verify(mint(t, kp, c), []string{pub}, AudienceNATS, later, testLifetime, testSkew); err != nil {
		t.Errorf("a span inside the ceiling plus skew was refused: %v", err)
	}
}

// nats.version is written by jwt/v2 on every Encode, so Mint's credentials
// always carry 2; Verify requires exactly that. Hand-signed with a trusted key,
// so only the version check stands between each variant and acceptance.
func TestTheClaimsVersionIsJWTv2s(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	parts := strings.Split(mint(t, kp, validClaims(now)), ".")
	raw, _ := base64.RawURLEncoding.DecodeString(parts[1])
	if !strings.Contains(string(raw), `"version":2`) {
		t.Fatalf("a minted credential's payload carries no version 2: %s", raw)
	}
	base := fmt.Sprintf(`{"jti":"J","iat":%d,"iss":%q,"sub":"nonce","aud":"nats","exp":%d,`+
		`"nats":{"type":"kube-agents-task","version":2,"task":"task-1","profile":"auditor","tier":"read","pod":"auditor-read-x7k2p","pod_uid":"uid-1"}}`,
		now.Unix(), pub, now.Add(10*time.Minute).Unix())
	if _, err := Verify(signRaw(t, kp, jwt.AlgorithmNkey, base), []string{pub}, AudienceNATS, now, testLifetime, testSkew); err != nil {
		t.Fatalf("the version-2 control was refused: %v", err)
	}
	for name, repl := range map[string]string{
		"version 1":    `"version":1,`,
		"version 3":    `"version":3,`,
		"no version":   ``,
		"a string":     `"version":"2",`,
		"a fractional": `"version":2.5,`,
	} {
		payload := strings.Replace(base, `"version":2,`, repl, 1)
		if _, err := Verify(signRaw(t, kp, jwt.AlgorithmNkey, payload), []string{pub}, AudienceNATS, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

// natsBlock decodes a token's nats claim block as raw JSON values, so a test
// can see which keys a minted credential carries, not just what Verify reads.
func natsBlock(t *testing.T, token string) map[string]json.RawMessage {
	t.Helper()
	parts := strings.Split(token, ".")
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		t.Fatal(err)
	}
	var top struct {
		Nats map[string]json.RawMessage `json:"nats"`
	}
	if err := json.Unmarshal(raw, &top); err != nil {
		t.Fatal(err)
	}
	return top.Nats
}

func TestPermitsAreForTheCredentialProxyAlone(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()

	c := validClaims(now)
	c.Permits = []Permit{PermitVCSProposalCreate}
	if _, err := Mint(kp, c); err == nil {
		t.Error("Mint put permits on a nats credential")
	}
	// Hand-minted, so the verifier's own check is what refuses it, not Mint's.
	tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) {
		gc.Data["permits"] = []string{string(PermitVCSProposalCreate)}
	})
	_, err := Verify(tok, []string{pub}, AudienceNATS, now, testLifetime, testSkew)
	if err == nil || !strings.Contains(err.Error(), "may not carry permits") {
		t.Errorf("a nats credential with permits: err = %v, want the permits refusal", err)
	}

	c.Audience = AudienceCredentialProxy
	c.Target = &Target{Project: "p", Location: "l", Cluster: "c"}
	got, err := Verify(mint(t, kp, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("a proxy credential with a permit was refused: %v", err)
	}
	if len(got.Permits) != 1 || got.Permits[0] != PermitVCSProposalCreate {
		t.Errorf("permits = %v, want [%s]", got.Permits, PermitVCSProposalCreate)
	}
}

func TestMalformedPermitsAreRefused(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	for name, permits := range map[string][]Permit{
		"an unknown permit":             {"vcs:proposal-merge"},
		"a known permit twice":          {PermitVCSProposalCreate, PermitVCSProposalCreate},
		"a known and an unknown permit": {PermitVCSProposalCreate, "vcs:branch-delete"},
	} {
		c := validClaims(now)
		c.Audience = AudienceCredentialProxy
		c.Target = &Target{Project: "p", Location: "l", Cluster: "c"}
		c.Permits = permits
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("Mint accepted %s", name)
		}
	}
	for name, value := range map[string]interface{}{
		"an unknown permit":            []string{"vcs:proposal-merge"},
		"a case variant of the permit": []string{"VCS:proposal-create"},
		"the permit twice":             []string{"vcs:proposal-create", "vcs:proposal-create"},
		"an empty list":                []string{},
		"a null":                       nil,
		"a bare string":                "vcs:proposal-create",
		"a number in the list":         []interface{}{1},
		"an object in the list":        []interface{}{map[string]string{"name": "vcs:proposal-create"}},
		"an object":                    map[string]bool{"vcs:proposal-create": true},
	} {
		tok := handMint(t, kp, now, func(gc *jwt.GenericClaims) {
			gc.Audience = string(AudienceCredentialProxy)
			gc.Data["permits"] = value
		})
		if _, err := Verify(tok, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

// A credential minted with no permit carries no permits key at all, never an
// empty list, so it is the same claim set a verifier from before the claim
// existed accepts.
func TestNoPermitOmitsTheClaim(t *testing.T) {
	kp, _ := signingKey(t)
	now := time.Now()
	want := []string{"pod", "pod_uid", "profile", "target", "task", "tier", "type", "version"}
	for name, permits := range map[string][]Permit{"nil": nil, "empty": {}} {
		c := validClaims(now)
		c.Audience = AudienceCredentialProxy
		c.Target = &Target{Project: "p", Location: "l", Cluster: "c"}
		c.Permits = permits
		block := natsBlock(t, mint(t, kp, c))
		var got []string
		for k := range block {
			got = append(got, k)
		}
		slices.Sort(got)
		if !slices.Equal(got, want) {
			t.Errorf("%s permits: nats keys = %v, want exactly %v", name, got, want)
		}
	}
}

// The unattended write permit rides only on a builtin schedule trigger that
// binds its stream, and never beside the confirmed permit
// (docs/designs/unattended-write-permit.md, rows 1 and 2): never beside the
// event triggers the triage profile takes, so no write opt-in reaches a
// run of that profile. Mint and Verify
// share the check, so Mint refuses each shape as well; the parity fixtures
// hold Verify and the Python verifier to the same verdicts.
func TestTheUnattendedWritePermitNeedsAScheduleTriggerWithItsStream(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	proxy := func(permits []Permit, trigger *Trigger) Claims {
		c := validClaims(now)
		c.Audience = AudienceCredentialProxy
		c.Target = &Target{Project: "p", Location: "l", Cluster: "c"}
		c.Permits, c.Trigger = permits, trigger
		return c
	}
	schedule := &Trigger{Name: "schedule/nightly", Origin: TriggerOriginBuiltin, Stream: "nightly"}
	only := []Permit{PermitVCSUnattendedWrite}

	report := proxy(only, schedule)
	report.Tier, report.Target = ReportTier, nil
	scripted := *schedule
	scripted.Script = "nightly"
	for name, c := range map[string]Claims{
		"a cluster target":           proxy(only, schedule),
		"a report credential":        report,
		"a trigger naming a script":  proxy(only, &scripted),
		"the confirmed permit alone": proxy([]Permit{PermitVCSProposalCreate}, schedule),
	} {
		got, err := Verify(mint(t, kp, c), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
		if err != nil {
			t.Errorf("%s: refused: %v", name, err)
			continue
		}
		if !slices.Equal(got.Permits, c.Permits) || got.Trigger == nil || *got.Trigger != *c.Trigger {
			t.Errorf("%s: permits = %v, trigger = %+v, want %v and %+v", name, got.Permits, got.Trigger, c.Permits, *c.Trigger)
		}
	}

	collectorReport := proxy(only, &Trigger{Name: "stall-watch", Origin: TriggerOriginBuiltin})
	collectorReport.Tier, collectorReport.Target = ReportTier, nil
	for name, c := range map[string]Claims{
		"no trigger":                                     proxy(only, nil),
		"a collector trigger":                            proxy(only, &Trigger{Name: "stall-watch", Origin: TriggerOriginBuiltin}),
		"the event watcher's trigger":                    proxy(only, &Trigger{Name: "event-watcher/k8s-event", Origin: TriggerOriginBuiltin}),
		"the event watcher's stockout trigger":           proxy(only, &Trigger{Name: "event-watcher/ccc-stockout", Origin: TriggerOriginBuiltin}),
		"the drift detector's trigger":                   proxy(only, &Trigger{Name: "drift-detector/gitops-drift", Origin: TriggerOriginBuiltin}),
		"a schedule trigger with no stream":              proxy(only, &Trigger{Name: "schedule/nightly", Origin: TriggerOriginBuiltin}),
		"a schedule trigger with a script and no stream": proxy(only, &Trigger{Name: "schedule/nightly", Origin: TriggerOriginBuiltin, Script: "nightly"}),
		"a report credential with a collector trigger":   collectorReport,
		"both permits, the unattended one first":         proxy([]Permit{PermitVCSUnattendedWrite, PermitVCSProposalCreate}, schedule),
		"both permits, the confirmed one first":          proxy([]Permit{PermitVCSProposalCreate, PermitVCSUnattendedWrite}, schedule),
		"the permit twice":                               proxy([]Permit{PermitVCSUnattendedWrite, PermitVCSUnattendedWrite}, schedule),
	} {
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("Mint accepted the unattended permit with %s", name)
		}
	}
}

// unattendedWriteTrigger states the permit's rule whole. Trigger.validate
// refuses some of these shapes first today (another origin, a stream that is
// not the schedule's own name), so only a direct call shows that the permit's
// rule refuses them by itself.
func TestTheUnattendedWriteTriggerRuleStandsWithoutTheTriggerShapeCheck(t *testing.T) {
	for name, tc := range map[string]struct {
		trigger *Trigger
		want    bool
	}{
		"a builtin schedule trigger with its stream": {&Trigger{Name: "schedule/nightly", Origin: TriggerOriginBuiltin, Stream: "nightly"}, true},
		"the same, naming a script":                  {&Trigger{Name: "schedule/nightly", Origin: TriggerOriginBuiltin, Stream: "nightly", Script: "nightly"}, true},
		"no trigger":                                 {nil, false},
		"no stream":                                  {&Trigger{Name: "schedule/nightly", Origin: TriggerOriginBuiltin}, false},
		"no stream and an empty schedule name":       {&Trigger{Name: "schedule/", Origin: TriggerOriginBuiltin}, false},
		"a user origin":                              {&Trigger{Name: "schedule/nightly", Origin: "user", Stream: "nightly"}, false},
		"another schedule's stream":                  {&Trigger{Name: "schedule/nightly", Origin: TriggerOriginBuiltin, Stream: "weekly"}, false},
		"a stream on another source":                 {&Trigger{Name: "watch/nightly", Origin: TriggerOriginBuiltin, Stream: "nightly"}, false},
		"a stream on a bare source":                  {&Trigger{Name: "nightly", Origin: TriggerOriginBuiltin, Stream: "nightly"}, false},
	} {
		if got := unattendedWriteTrigger(tc.trigger); got != tc.want {
			t.Errorf("%s: unattendedWriteTrigger = %v, want %v", name, got, tc.want)
		}
	}
}

// TestIsCluster: a target names a cluster only with a location and a cluster
// beside its project; one that names a project alone (#6667) names none.
func TestIsCluster(t *testing.T) {
	for _, c := range []struct {
		target Target
		want   bool
	}{
		{Target{Project: "proj", Location: "us-central1", Cluster: "alpha"}, true},
		{Target{Project: "proj"}, false},
		{Target{Project: "proj", Location: "us-central1"}, false},
		{Target{Project: "proj", Cluster: "alpha"}, false},
	} {
		if got := c.target.IsCluster(); got != c.want {
			t.Errorf("%+v.IsCluster() = %v, want %v", c.target, got, c.want)
		}
	}
}

// TestIsProject: a project target names a project and neither a location nor
// a cluster (#6667); a cluster target is never one, nor is a partial target.
func TestIsProject(t *testing.T) {
	for _, c := range []struct {
		target Target
		want   bool
	}{
		{Target{Project: "proj"}, true},
		{Target{Project: "proj", Location: "us-central1", Cluster: "alpha"}, false},
		{Target{Project: "proj", Location: "us-central1"}, false},
		{Target{Project: "proj", Cluster: "alpha"}, false},
		{Target{}, false},
	} {
		if got := c.target.IsProject(); got != c.want {
			t.Errorf("%+v.IsProject() = %v, want %v", c.target, got, c.want)
		}
	}
}

// Mint writes a project target (#6667, rows 3, 4 and 10) only for a built-in
// schedule's own run: with no trigger or an event trigger it refuses though
// validate admits the claims, with a repository read (which validate
// refuses) it refuses too, and the token it mints for the built-in run
// verifies. A project target encodes as {"project": ...} alone, the spelling
// Verify requires.
func TestMintTakesAProjectTargetOnlyForABuiltinScheduleRun(t *testing.T) {
	kp, err := NewSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	base := Claims{Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy, Expires: time.Now().Add(10 * time.Minute)}

	c := base
	c.Target = &Target{Project: "proj-a"}
	if err := c.validate(nil); err != nil {
		t.Fatalf("validate refuses a project target: %v", err)
	}
	if _, err := Mint(kp, c); err == nil || !strings.Contains(err.Error(), "built-in schedule's own run") {
		t.Fatalf("Mint of a project target with no trigger = %v; want the built-in-run refusal", err)
	}
	run := base
	run.Tier = ReportTier
	run.Target = &Target{Project: "proj-a"}
	run.Trigger = &Trigger{Name: lib.TriggerSourceSchedule + "/gce-audit", Origin: TriggerOriginBuiltin, Stream: "gce-audit"}
	token, err := Mint(kp, run)
	if err != nil {
		t.Fatalf("Mint of a built-in schedule run's project target: %v", err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	got, err := Verify(token, []string{pub}, AudienceCredentialProxy, time.Now(), testLifetime, testSkew)
	if err != nil || got.Target == nil || !got.Target.IsProject() || got.Target.Project != "proj-a" || len(got.Permits) != 0 {
		t.Fatalf("the minted project credential verifies as %+v, %v; want target {proj-a} and no permit", got.Target, err)
	}
	for name, edit := range map[string]func(*Claims){
		"an event trigger": func(c *Claims) { c.Trigger = &Trigger{Name: "event-watcher", Origin: TriggerOriginBuiltin} },
		// validate refuses a repository read with any target or trigger.
		"a repository read": func(c *Claims) { c.RepoRead = true },
	} {
		c := run
		c.Trigger = &Trigger{Name: run.Trigger.Name, Origin: run.Trigger.Origin, Stream: run.Trigger.Stream}
		edit(&c)
		if _, err := Mint(kp, c); err == nil {
			t.Errorf("Mint of a project target with %s: minted; want a refusal", name)
		}
	}
	encoded, err := json.Marshal(c.Target)
	if err != nil {
		t.Fatal(err)
	}
	if string(encoded) != `{"project":"proj-a"}` {
		t.Errorf("a project target encodes as %s, want {\"project\":\"proj-a\"}", encoded)
	}
	cluster := base
	cluster.Target = &Target{Project: "proj-a", Location: "us-central1", Cluster: "cluster-a"}
	if _, err := Mint(kp, cluster); err != nil {
		t.Fatalf("Mint of a cluster target: %v", err)
	}

	for name, edit := range map[string]func(*Claims){
		"a permit":                  func(c *Claims) { c.Permits = []Permit{PermitVCSProposalCreate} },
		"a location and no cluster": func(c *Claims) { c.Target.Location = "us-central1" },
		"a cluster and no location": func(c *Claims) { c.Target.Cluster = "cluster-a" },
		"no project":                func(c *Claims) { c.Target.Project = "" },
		"the nats audience":         func(c *Claims) { c.Audience = AudienceNATS },
	} {
		c := base
		c.Target = &Target{Project: "proj-a"}
		edit(&c)
		if err := c.validate(nil); err == nil {
			t.Errorf("%s beside a project target: validate admits it; want a refusal", name)
		}
	}
}

// checkTargetKeys holds the raw target claim to its two key sets on its own,
// whatever validate would also refuse after it.
func TestCheckTargetKeys(t *testing.T) {
	for name, c := range map[string]struct {
		target any
		ok     bool
	}{
		"a cluster target":              {map[string]any{"project": "p", "location": "l", "cluster": "c"}, true},
		"a project target":              {map[string]any{"project": "p"}, true},
		"no target object":              {nil, true},
		"no project":                    {map[string]any{"location": "l", "cluster": "c"}, false},
		"a location and no cluster":     {map[string]any{"project": "p", "location": "l"}, false},
		"a cluster and no location":     {map[string]any{"project": "p", "cluster": "c"}, false},
		"an empty location and cluster": {map[string]any{"project": "p", "location": "", "cluster": ""}, false},
		"an empty location, a cluster":  {map[string]any{"project": "p", "location": "", "cluster": "c"}, false},
		"a location, an empty cluster":  {map[string]any{"project": "p", "location": "l", "cluster": ""}, false},
		"a null cluster":                {map[string]any{"project": "p", "location": "l", "cluster": nil}, false},
	} {
		nats := map[string]interface{}{}
		if c.target != nil {
			nats["target"] = c.target
		}
		if err := checkTargetKeys(nats); (err == nil) != c.ok {
			t.Errorf("%s: checkTargetKeys = %v, want ok=%v", name, err, c.ok)
		}
	}
}

// The Go verifier's half of the state "The proxy or the broker is below A,
// and a bound credential exists" of docs/designs/profile-namespace-bound.md
// (#3009): Verify refuses a target with the key namespace, and each near
// shape, for the key: the decode knows no such field, in any case and with
// any value, and the strict walk refuses the key twice. Each variant below is
// validly signed by a trusted key, and the base payload, which differs by
// that key (the second variant by its location and cluster too), verifies.
func TestATargetWithANamespaceKeyIsRefusedForTheKey(t *testing.T) {
	kp, pub := signingKey(t)
	now := time.Now()
	const clusterTarget = `"target":{"project":"proj-a","location":"us-central1","cluster":"cluster-a"}`
	base := fmt.Sprintf(`{"jti":"J","iat":%d,"iss":%q,"sub":"nonce","aud":"credential-proxy","exp":%d,`+
		`"nats":{"type":"kube-agents-task","version":2,"task":"task-1","profile":"auditor","tier":"read","pod":"auditor-read-x7k2p","pod_uid":"uid-1",`+
		clusterTarget+`}}`, now.Unix(), pub, now.Add(10*time.Minute).Unix())
	if _, err := Verify(signRaw(t, kp, jwt.AlgorithmNkey, base), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
		t.Fatalf("the base payload was refused, so the variants prove nothing: %v", err)
	}
	for name, c := range map[string]struct{ target, want string }{
		"a namespace target": {`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":"team-a"}`, "unknown field"},
		"a namespace target with no location and no cluster":   {`{"project":"proj-a","namespace":"team-a"}`, "unknown field"},
		"a namespace target with an empty namespace":           {`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":""}`, "unknown field"},
		"a namespace target with a null namespace":             {`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":null}`, "unknown field"},
		"a namespace target with a case-variant namespace key": {`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","Namespace":"team-a"}`, "unknown field"},
		"a namespace target with a duplicate namespace key":    {`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":"team-b","namespace":"team-a"}`, "appears twice"},
	} {
		payload := strings.Replace(base, clusterTarget, `"target":`+c.target, 1)
		if payload == base {
			t.Fatalf("%s: the edit did not apply", name)
		}
		_, err := Verify(signRaw(t, kp, jwt.AlgorithmNkey, payload), []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew)
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: Verify = %v, want a refusal that names %q", name, err, c.want)
		}
	}
}
