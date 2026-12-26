package taskcred

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
)

// The session-signing key (#5624, Track 7): VerifySession trusts it for the
// claims-only shape alone, and the two key sets never verify each other's
// credentials. session_fixtures.json holds Go and the Python verifier
// (task_credential.verify_session) to one verdict per token.

func sessionClaims(now time.Time) Claims {
	c := validClaims(now)
	c.Audience = AudienceCredentialProxy
	c.Profile, c.Pod = "chat", "chat-session-abc12"
	c.Requester, c.Interactive = &testRequester, true
	return c
}

func sessionKeysFor(t *testing.T, pubs ...string) SessionKeys {
	t.Helper()
	keys, err := ParseSessionKeys(strings.Join(pubs, ","))
	if err != nil {
		t.Fatalf("ParseSessionKeys: %v", err)
	}
	return keys
}

func TestASessionCredentialVerifiesUnderTheSessionKeyOnly(t *testing.T) {
	sessionKP, sessionPub := signingKey(t)
	_, taskPub := signingKey(t)
	now := time.Now()
	token := mint(t, sessionKP, sessionClaims(now))

	got, err := VerifySession(token, sessionKeysFor(t, sessionPub), now, testLifetime, testSkew)
	if err != nil {
		t.Fatalf("VerifySession refused a claims-only session credential: %v", err)
	}
	if !got.ClaimsOnly(nil) || got.Pod != "chat-session-abc12" {
		t.Errorf("claims = %+v", got)
	}
	if _, err := VerifySession(token, sessionKeysFor(t, taskPub), now, testLifetime, testSkew); err == nil {
		t.Error("VerifySession accepted a credential signed by a key it does not trust")
	}
	// The dispatcher's verifiers trust the task-signing key alone.
	for _, aud := range []Audience{AudienceCredentialProxy, AudienceNATS} {
		if _, err := Verify(token, []string{taskPub}, aud, now, testLifetime, testSkew); err == nil {
			t.Errorf("Verify(%s) with the task-signing key accepted a session-key credential", aud)
		}
	}
}

func TestADispatcherCredentialIsRefusedBySessionVerification(t *testing.T) {
	taskKP, taskPub := signingKey(t)
	_, sessionPub := signingKey(t)
	now := time.Now()
	// The same claims-only shape, signed by the dispatcher's key.
	token := mint(t, taskKP, sessionClaims(now))
	if _, err := Verify(token, []string{taskPub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
		t.Fatalf("the dispatcher's claims-only credential should verify under its own key: %v", err)
	}
	if _, err := VerifySession(token, sessionKeysFor(t, sessionPub), now, testLifetime, testSkew); err == nil {
		t.Error("VerifySession accepted a credential signed by the task-signing key")
	}
}

func TestASessionKeyCredentialOfAnotherShapeIsRefused(t *testing.T) {
	kp, pub := signingKey(t)
	keys := sessionKeysFor(t, pub)
	now := time.Now()
	for name, edit := range map[string]func(*Claims){
		"a target": func(c *Claims) { c.Target = &Target{Project: "p", Location: "us-central1", Cluster: "c"} },
		"a target and a permit": func(c *Claims) {
			c.Target, c.Permits = &Target{Project: "p", Location: "l", Cluster: "c"}, []Permit{PermitVCSProposalCreate}
		},
		"no interactive, with a target": func(c *Claims) {
			c.Interactive, c.Target = false, &Target{Project: "p", Location: "l", Cluster: "c"}
		},
		"a report credential": func(c *Claims) {
			c.Requester, c.Interactive, c.Tier = nil, false, ReportTier
			c.Trigger = &Trigger{Name: "schedule/a", Origin: TriggerOriginBuiltin, Stream: "a"}
		},
		"a scheduled run with a target": func(c *Claims) {
			c.Interactive, c.ScheduledRun = false, &testScheduledRun
			c.Target = &Target{Project: "p", Location: "l", Cluster: "c"}
		},
	} {
		c := sessionClaims(now)
		edit(&c)
		token := mint(t, kp, c)
		if _, err := Verify(token, []string{pub}, AudienceCredentialProxy, now, testLifetime, testSkew); err != nil {
			t.Fatalf("%s: the shape should be one Verify accepts, so only VerifySession's own rule refuses it: %v", name, err)
		}
		if _, err := VerifySession(token, keys, now, testLifetime, testSkew); err == nil || !strings.Contains(err.Error(), "claims-only") {
			t.Errorf("%s: VerifySession err = %v, want the claims-only refusal", name, err)
		}
	}
	nats := sessionClaims(now)
	nats.Audience, nats.Requester, nats.Interactive = AudienceNATS, nil, false
	if _, err := VerifySession(mint(t, kp, nats), keys, now, testLifetime, testSkew); err == nil {
		t.Error("VerifySession accepted a nats-audience credential")
	}
}

func TestParseSessionKeys(t *testing.T) {
	_, a := signingKey(t)
	_, b := signingKey(t)
	_, c := signingKey(t)
	if keys, err := ParseSessionKeys(" "); err != nil || !keys.Empty() {
		t.Errorf("blank = %+v, %v; want none", keys, err)
	}
	if _, err := VerifySession("x.y.z", SessionKeys{}, time.Now(), testLifetime, testSkew); err == nil {
		t.Error("VerifySession with no key verified something")
	}
	for name, raw := range map[string]string{
		"a repeat":     a + "," + a,
		"three keys":   a + "," + b + "," + c,
		"an empty one": a + ",",
		"not a key":    "Cnope",
	} {
		if _, err := ParseSessionKeys(raw); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	keys := sessionKeysFor(t, a, b)
	if !keys.Overlaps([]string{c, b}) || keys.Overlaps([]string{c}) || keys.Overlaps(nil) {
		t.Error("Overlaps is wrong")
	}
}

// The session fixtures: tokens signed with fixed seeds, each with the verdict
// VerifySession gives it under the session key (session_ok) and Verify gives
// it under the task-signing key (task_ok). The Python suite
// (agents/platform/scripts/test_credential_proxy_session_credential.py)
// checks the same file with verify_session and verify.
//
//	cd a2a && go test ./taskcred -run TestSessionFixtures -update-proxy-fixtures

const sessionFixturesPath = "testdata/session_fixtures.json"

type sessionFixtureFile struct {
	Comment            string           `json:"comment"`
	Regenerate         string           `json:"regenerate"`
	SessionTrusted     []string         `json:"session_trusted"`
	TaskTrusted        []string         `json:"task_trusted"`
	MaxLifetimeSeconds int64            `json:"max_lifetime_seconds"`
	SkewSeconds        int64            `json:"skew_seconds"`
	Cases              []sessionFixture `json:"cases"`
}

type sessionFixture struct {
	Name      string `json:"name"`
	Token     string `json:"token"`
	Now       int64  `json:"now"`
	SessionOK bool   `json:"session_ok"`
	TaskOK    bool   `json:"task_ok"`
}

func buildSessionFixtures(t *testing.T) sessionFixtureFile {
	taskKP, taskPub := fixtureKey(t, 0x11)
	sessionKP, sessionPub := fixtureKey(t, 0x33)
	iat, exp := fixtureNow-60, fixtureNow+600
	const (
		target    = `,"target":{"project":"proj-a","location":"us-central1","cluster":"cluster-a"}`
		requester = `,"requester":{"backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`
		session   = `"profile":"chat","tier":"read","pod":"chat-session-abc12"`
		auditor   = `"profile":"auditor","tier":"read","pod":"auditor-read-x7k2p"`
	)
	pubOf := map[nkeys.KeyPair]string{taskKP: taskPub, sessionKP: sessionPub}
	signAt := func(kp nkeys.KeyPair, iat, exp int64, edits ...string) string {
		p := fixturePayload(pubOf[kp], iat, exp, append([]string{auditor, session}, edits...)...)
		return signRaw(t, kp, jwt.AlgorithmNkey, p)
	}
	sign := func(kp nkeys.KeyPair, edits ...string) string { return signAt(kp, iat, exp, edits...) }
	claimsOnly := []string{target, requester + `,"interactive":true`}
	var cases []sessionFixture
	add := func(name string, token string, sessionOK, taskOK bool) {
		cases = append(cases, sessionFixture{Name: name, Token: token, Now: fixtureNow, SessionOK: sessionOK, TaskOK: taskOK})
	}
	add("claims-only, signed by the session key", sign(sessionKP, claimsOnly...), true, false)
	add("claims-only, signed by the task-signing key", sign(taskKP, claimsOnly...), false, true)
	add("a target, signed by the session key", sign(sessionKP), false, false)
	add("a target, a requester and interactive, signed by the session key",
		sign(sessionKP, target, target+requester+`,"interactive":true`), false, false)
	add("claims-only with a permit, signed by the session key",
		sign(sessionKP, target, requester+`,"interactive":true,"permits":["vcs:proposal-create"]`), false, false)
	add("claims-only with a scheduled run, signed by the session key",
		sign(sessionKP, target, requester+`,"interactive":true,"scheduled_run":{"origin":"user","schedule":"ns/daily"}`), false, false)
	add("claims-only with a report run, signed by the session key",
		sign(sessionKP, target, requester+`,"interactive":true,"report_run":{"task":"task-1","stream":"a"}`), false, false)
	add("a report credential, signed by the session key",
		sign(sessionKP, target, `,"trigger":{"name":"schedule/a","origin":"builtin","stream":"a"}`, `"tier":"read"`, `"tier":"unattended"`), false, false)
	add("a requester without interactive and no target, signed by the session key", sign(sessionKP, target, requester), false, false)
	add("a repository-read credential, signed by the session key", sign(sessionKP, target, `,"repo_read":true`), false, false)
	add("claims-only claiming repo_read, signed by the session key",
		sign(sessionKP, target, requester+`,"interactive":true,"repo_read":true`), false, false)
	add("claims-only on the nats audience, signed by the session key",
		sign(sessionKP, append(claimsOnly, `"aud":"credential-proxy"`, `"aud":"nats"`)...), false, false)
	// A null target, trigger or scheduled run: Verify reads each as absent,
	// and VerifySession, like the Python reader, refuses the claim's presence.
	for _, claim := range []string{"target", "trigger", "scheduled_run"} {
		add("claims-only with a null "+claim+", signed by the session key",
			sign(sessionKP, target, requester+`,"interactive":true,"`+claim+`":null`), false, false)
	}
	// The lifetime ceiling (max_lifetime_seconds, plus the skew): issued now,
	// a credential expiring at the ceiling verifies and one a second past the
	// ceiling and skew is refused, rather than shortened.
	ceiling := int64(fixtureMaxLifetime / time.Second)
	skewSeconds := int64(fixtureSkew / time.Second)
	add("claims-only, signed by the session key, expiring at the lifetime ceiling",
		signAt(sessionKP, fixtureNow, fixtureNow+ceiling, claimsOnly...), true, false)
	add("claims-only, signed by the session key, expiring at the lifetime ceiling plus the skew",
		signAt(sessionKP, fixtureNow, fixtureNow+ceiling+skewSeconds, claimsOnly...), true, false)
	add("claims-only, signed by the session key, expiring past the lifetime ceiling",
		signAt(sessionKP, fixtureNow, fixtureNow+ceiling+skewSeconds+1, claimsOnly...), false, false)
	expired := sign(sessionKP, claimsOnly...)
	cases = append(cases, sessionFixture{Name: "claims-only, signed by the session key, expired", Token: expired, Now: exp + 31})

	return sessionFixtureFile{
		Comment: "Session credentials (#5624), with the verdict taskcred.VerifySession gives each under the session key " +
			"(session_ok) and taskcred.Verify gives it under the task-signing key (task_ok); " +
			"agents/platform/scripts/task_credential.py must give the same two. The seeds are fixed test values, never a deployed key.",
		Regenerate:         "cd a2a && go test ./taskcred -run TestSessionFixtures -update-proxy-fixtures",
		SessionTrusted:     []string{sessionPub},
		TaskTrusted:        []string{taskPub},
		MaxLifetimeSeconds: int64(fixtureMaxLifetime / time.Second),
		SkewSeconds:        int64(fixtureSkew / time.Second),
		Cases:              cases,
	}
}

func TestSessionFixtures(t *testing.T) {
	if *updateProxyFixtures {
		doc, err := json.MarshalIndent(buildSessionFixtures(t), "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(filepath.Dir(sessionFixturesPath), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(sessionFixturesPath, append(doc, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	raw, err := os.ReadFile(sessionFixturesPath)
	if err != nil {
		t.Fatalf("%v; regenerate with -update-proxy-fixtures", err)
	}
	var file sessionFixtureFile
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Cases) == 0 {
		t.Fatal("no cases")
	}
	sessionKeys := sessionKeysFor(t, file.SessionTrusted...)
	if sessionKeys.Overlaps(file.TaskTrusted) {
		t.Fatal("the fixture's session and task-signing keys overlap")
	}
	maxLifetime := time.Duration(file.MaxLifetimeSeconds) * time.Second
	skew := time.Duration(file.SkewSeconds) * time.Second
	var sessionAccepted, taskAccepted int
	for _, c := range file.Cases {
		now := time.Unix(c.Now, 0)
		_, err := VerifySession(c.Token, sessionKeys, now, maxLifetime, skew)
		if (err == nil) != c.SessionOK {
			t.Errorf("%s: VerifySession err = %v, fixture says session_ok=%v", c.Name, err, c.SessionOK)
		}
		_, err = Verify(c.Token, file.TaskTrusted, AudienceCredentialProxy, now, maxLifetime, skew)
		if (err == nil) != c.TaskOK {
			t.Errorf("%s: Verify err = %v, fixture says task_ok=%v", c.Name, err, c.TaskOK)
		}
		if c.SessionOK && c.TaskOK {
			t.Errorf("%s: one token verifies under both key sets", c.Name)
		}
		if c.SessionOK {
			sessionAccepted++
		}
		if c.TaskOK {
			taskAccepted++
		}
	}
	if sessionAccepted == 0 || taskAccepted == 0 {
		t.Errorf("the fixtures accept %d tokens under the session key and %d under the task key; each needs one, or a refusal proves nothing", sessionAccepted, taskAccepted)
	}
}

// The null and ceiling fixtures are refused by VerifySession's own rules: a
// null target, trigger or scheduled run is one Verify accepts under the same
// key, and the credential past the ceiling differs from one VerifySession
// accepts only in its expiry.
func TestTheSessionNullAndCeilingFixturesAreRefusedForTheirOwnReason(t *testing.T) {
	raw, err := os.ReadFile(sessionFixturesPath)
	if err != nil {
		t.Fatal(err)
	}
	var file sessionFixtureFile
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	keys := sessionKeysFor(t, file.SessionTrusted...)
	maxLifetime := time.Duration(file.MaxLifetimeSeconds) * time.Second
	skew := time.Duration(file.SkewSeconds) * time.Second
	cases := map[string]sessionFixture{}
	for _, c := range file.Cases {
		cases[c.Name] = c
	}
	for _, claim := range []string{"target", "trigger", "scheduled_run"} {
		c, ok := cases["claims-only with a null "+claim+", signed by the session key"]
		if !ok {
			t.Fatalf("no null %s fixture", claim)
		}
		if _, err := Verify(c.Token, file.SessionTrusted, AudienceCredentialProxy, time.Unix(c.Now, 0), maxLifetime, skew); err != nil {
			t.Fatalf("null %s: Verify should read it as absent, so only VerifySession's rule refuses it: %v", claim, err)
		}
		if _, err := VerifySession(c.Token, keys, time.Unix(c.Now, 0), maxLifetime, skew); err == nil || !strings.Contains(err.Error(), "a "+claim+" claim, even as null") {
			t.Errorf("null %s: VerifySession err = %v, want the null-claim refusal", claim, err)
		}
	}
	at, past := cases["claims-only, signed by the session key, expiring at the lifetime ceiling"], cases["claims-only, signed by the session key, expiring past the lifetime ceiling"]
	if at.Token == "" || past.Token == "" {
		t.Fatal("no ceiling fixtures")
	}
	if _, err := VerifySession(at.Token, keys, time.Unix(at.Now, 0), maxLifetime, skew); err != nil {
		t.Errorf("at the ceiling: %v", err)
	}
	if _, err := VerifySession(past.Token, keys, time.Unix(past.Now, 0), maxLifetime, skew); err == nil || !strings.Contains(err.Error(), "ceiling") {
		t.Errorf("past the ceiling: VerifySession err = %v, want the ceiling refusal", err)
	}
}

// VerifySessionWith holds the claims-only shape to the reader's tier modes,
// as Verify's shapes are: a session credential at a tier in unattended mode
// is refused, whatever the tier is called. VerifySession, with no mode, knows
// only the built-in unattended tier.
func TestASessionCredentialIsRefusedAtAnyUnattendedModeTier(t *testing.T) {
	sessionKP, sessionPub := signingKey(t)
	now := time.Now()
	c := sessionClaims(now)
	c.Tier = "nightly"
	token := mint(t, sessionKP, c)
	nightlyUnattended := func(tier string) bool { return tier == "nightly" || tier == ReportTier }
	if _, err := VerifySessionWith(token, sessionKeysFor(t, sessionPub), now, testLifetime, testSkew, nightlyUnattended); err == nil || !strings.Contains(err.Error(), "claims-only") {
		t.Fatalf("VerifySessionWith = %v, want the claims-only refusal at an unattended-mode tier", err)
	}
	if _, err := VerifySession(token, sessionKeysFor(t, sessionPub), now, testLifetime, testSkew); err != nil {
		t.Fatalf("VerifySession with the default mode refused a tier it does not know as unattended: %v", err)
	}
	c.Tier = "oncall"
	if _, err := VerifySessionWith(mint(t, sessionKP, c), sessionKeysFor(t, sessionPub), now, testLifetime, testSkew, nightlyUnattended); err != nil {
		t.Fatalf("VerifySessionWith refused a session credential at an interactive-mode tier: %v", err)
	}
}
