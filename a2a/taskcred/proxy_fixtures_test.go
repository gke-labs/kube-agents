package taskcred

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
)

// The credential proxy verifies AudienceCredentialProxy in Python
// (agents/platform/scripts/task_credential.py), and the two verifiers must
// agree. These fixtures are how: tokens signed here with fixed seeds, each
// with the verdict Verify gives it (go_ok) and the verdict the proxy must give
// it (proxy_ok). TestCredentialProxyFixtures re-verifies the checked-in file
// with Verify on every run, and the Python suite (test_task_credential.py)
// verifies the same file, so a change to either verifier that moves a verdict
// fails one of them.
//
// The two verdicts differ only where the proxy is deliberately stricter: the
// encodings the Python verifier refuses (non-canonical base64url, a JSON
// null, header keys beyond typ and alg). A credential with no target is
// refused by both unless it is a report credential (tier unattended and a
// trigger, #5619) or a claims-only one (a requester and interactive, no
// permit, trigger or scheduled run, any other tier, #5624): a proxy
// credential with no target confines nothing, and Verify holds the same rule
// so the dispatcher never mints a shape the proxy refuses.
//
// To regenerate after changing a case or the format:
//
//	cd a2a && go test ./taskcred -run TestCredentialProxyFixtures -update-proxy-fixtures
//
// then run the Python side:
//
//	cd agents/platform/scripts && python3 -m unittest test_task_credential
//
// Every hand-signed token is deterministic (Ed25519 signatures are, and the
// times are fixed), so regenerating changes nothing but the cases minted
// through Mint, whose iat and nonce are the wall clock's and crypto/rand's.
var updateProxyFixtures = flag.Bool("update-proxy-fixtures", false, "rewrite testdata/credential_proxy_fixtures.json")

const proxyFixturesPath = "testdata/credential_proxy_fixtures.json"

// The verifier settings every case uses unless it says otherwise: the
// callout's skew, and an hour's ceiling so the lifetime cases stay readable.
const (
	fixtureMaxLifetime = time.Hour
	fixtureSkew        = 30 * time.Second
	// 2030-01-01T00:00:00Z: well clear of the wall clock, so no case depends
	// on when the suite runs.
	fixtureNow int64 = 1893456000
)

type proxyFixtureFile struct {
	Comment            string         `json:"comment"`
	Regenerate         string         `json:"regenerate"`
	Audience           string         `json:"audience"`
	Trusted            []string       `json:"trusted"`
	Untrusted          string         `json:"untrusted"`
	MaxLifetimeSeconds int64          `json:"max_lifetime_seconds"`
	SkewSeconds        int64          `json:"skew_seconds"`
	Cases              []proxyFixture `json:"cases"`
}

type proxyFixture struct {
	Name    string `json:"name"`
	Token   string `json:"token"`
	Now     int64  `json:"now"`
	GoOK    bool   `json:"go_ok"`
	ProxyOK bool   `json:"proxy_ok"`
	// Trusted overrides the file's list for one case (the untrusted-key and
	// rotation cases).
	Trusted []string `json:"trusted,omitempty"`
	// Claims is what a verifier that accepts the token must read out of it.
	Claims *proxyFixtureClaims `json:"claims,omitempty"`
}

type proxyFixtureClaims struct {
	Task    string  `json:"task"`
	Profile string  `json:"profile"`
	Tier    string  `json:"tier"`
	Pod     string  `json:"pod"`
	PodUID  string  `json:"pod_uid"`
	Expires int64   `json:"exp"`
	Target  *Target `json:"target"`
	// Permits is what the verifier must read out of the permits claim: absent
	// (null in the file) for a credential that carries none.
	Permits []Permit `json:"permits"`
	Trigger *Trigger `json:"trigger,omitempty"`
	// The run claims (#4685, Track 7), each omitted when the credential
	// carries none.
	Requester    *Requester    `json:"requester,omitempty"`
	Interactive  bool          `json:"interactive,omitempty"`
	ScheduledRun *ScheduledRun `json:"scheduled_run,omitempty"`
	// ChildScript (#8282), omitted when the credential carries none.
	ChildScript string `json:"child_script,omitempty"`
	// RepoRead (#8290), omitted when the credential does not claim it.
	RepoRead bool `json:"repo_read,omitempty"`
	// ReportOnly, ClaimsOnly and RepoReadOnly are Claims.ReportOnly,
	// Claims.ClaimsOnly (#5624) and Claims.RepoReadOnly (#8290), which the
	// proxy's report_only, claims_only and repo_read_only must match.
	ReportOnly   bool `json:"report_only,omitempty"`
	ClaimsOnly   bool `json:"claims_only,omitempty"`
	RepoReadOnly bool `json:"repo_read_only,omitempty"`
	// AuditReportRead, omitted when the credential does not claim it, and
	// Claims.AuditReportReadOnly, which the proxy's audit_report_read_only
	// must match.
	AuditReportRead     bool `json:"audit_report_read,omitempty"`
	AuditReportReadOnly bool `json:"audit_report_read_only,omitempty"`
}

// fixtureKey is a task-signing key from a fixed 32-byte seed.
func fixtureKey(t *testing.T, fill byte) (nkeys.KeyPair, string) {
	t.Helper()
	kp, err := nkeys.FromRawSeed(nkeys.PrefixByteCluster, bytes.Repeat([]byte{fill}, 32))
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	return kp, pub
}

var fixtureTarget = Target{Project: "proj-a", Location: "us-central1", Cluster: "cluster-a"}

// fixturePayload is a credential-proxy payload in the shape Mint writes, with
// fixed times. edits replace substrings to make each variant.
func fixturePayload(iss string, iat, exp int64, edits ...string) string {
	p := fmt.Sprintf(`{"jti":"FIXTUREJTI","iat":%d,"iss":%q,"sub":"fixturenonce","aud":"credential-proxy","exp":%d,`+
		`"nats":{"type":"kube-agents-task","version":2,"task":"task-1","profile":"auditor","tier":"read",`+
		`"pod":"auditor-read-x7k2p","pod_uid":"0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0",`+
		`"target":{"project":"proj-a","location":"us-central1","cluster":"cluster-a"}}}`, iat, iss, exp)
	for i := 0; i+1 < len(edits); i += 2 {
		p = strings.Replace(p, edits[i], edits[i+1], 1)
	}
	return p
}

func buildProxyFixtures(t *testing.T) proxyFixtureFile {
	kp, pub := fixtureKey(t, 0x11)
	otherKP, otherPub := fixtureKey(t, 0x22)
	iat, exp := fixtureNow-60, fixtureNow+600
	base := fixturePayload(pub, iat, exp)
	wantClaims := &proxyFixtureClaims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Expires: exp, Target: &fixtureTarget,
	}
	sign := func(payload string) string { return signRaw(t, kp, jwt.AlgorithmNkey, payload) }
	edited := func(edits ...string) string {
		p := fixturePayload(pub, iat, exp, edits...)
		if p == base {
			t.Fatalf("fixture edit %q did not apply", edits)
		}
		return sign(p)
	}
	refused := func(name, token string) proxyFixture {
		return proxyFixture{Name: name, Token: token, Now: fixtureNow}
	}

	var cases []proxyFixture
	add := func(c proxyFixture) { cases = append(cases, c) }

	// Accepted.
	add(proxyFixture{Name: "valid", Token: sign(base), Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: wantClaims})
	mintNow := time.Now()
	minted, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), Target: &fixtureTarget,
	})
	if err != nil {
		t.Fatal(err)
	}
	mintedClaims := *wantClaims
	mintedClaims.Expires = mintNow.Add(10 * time.Minute).Unix()
	add(proxyFixture{Name: "minted by taskcred.Mint", Token: minted, Now: mintNow.Unix(), GoOK: true, ProxyOK: true, Claims: &mintedClaims})
	add(proxyFixture{Name: "the second of two trusted keys (rotation)", Token: sign(base), Now: fixtureNow, GoOK: true, ProxyOK: true,
		Trusted: []string{otherPub, pub}, Claims: wantClaims})
	add(proxyFixture{Name: "expired inside the skew", Token: sign(base), Now: exp + 29, GoOK: true, ProxyOK: true, Claims: wantClaims})
	permitted := `"cluster":"cluster-a"}`
	withPermit := `"cluster":"cluster-a"},"permits":["vcs:proposal-create"]`
	permitClaims := *wantClaims
	permitClaims.Permits = []Permit{PermitVCSProposalCreate}
	add(proxyFixture{Name: "a permit", Token: edited(permitted, withPermit), Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &permitClaims})
	mintedWithPermit, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), Target: &fixtureTarget, Permits: []Permit{PermitVCSProposalCreate},
	})
	if err != nil {
		t.Fatal(err)
	}
	trig := `,"target":{"project":"proj-a","location":"us-central1","cluster":"cluster-a"}`
	withTrigger := func(trigger string) string {
		return edited(trig, trig+`,"trigger":`+trigger)
	}
	builtin := Trigger{Name: "schedule/compliance-audit", Origin: TriggerOriginBuiltin, Stream: "compliance-audit"}
	builtinClaims := *wantClaims
	builtinClaims.Trigger = &builtin
	add(proxyFixture{Name: "a builtin schedule trigger", Token: withTrigger(`{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit"}`),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &builtinClaims})
	collector := Trigger{Name: "stall-watch", Origin: TriggerOriginBuiltin}
	collectorClaims := *wantClaims
	collectorClaims.Trigger = &collector
	add(proxyFixture{Name: "a collector trigger with no stream", Token: withTrigger(`{"name":"stall-watch","origin":"builtin"}`),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &collectorClaims})
	noStream := Trigger{Name: "schedule/compliance-audit", Origin: TriggerOriginBuiltin}
	noStreamClaims := *wantClaims
	noStreamClaims.Trigger = &noStream
	// A built-in schedule's script run (#5622): both readers take the script.
	scripted := Trigger{Name: "schedule/compliance-audit", Origin: TriggerOriginBuiltin, Stream: "compliance-audit", Script: "compliance-audit"}
	scriptedClaims := *wantClaims
	scriptedClaims.Trigger = &scripted
	add(proxyFixture{Name: "a builtin schedule trigger naming a script", Token: withTrigger(`{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &scriptedClaims})
	add(proxyFixture{Name: "a schedule trigger with an explicit empty stream", Token: withTrigger(`{"name":"schedule/compliance-audit","origin":"builtin","stream":""}`),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &noStreamClaims})
	mintedTrigger, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), Target: &fixtureTarget, Trigger: &builtin,
	})
	if err != nil {
		t.Fatal(err)
	}
	mintedPermitClaims := mintedClaims
	mintedPermitClaims.Permits = []Permit{PermitVCSProposalCreate}
	add(proxyFixture{Name: "minted by taskcred.Mint with a permit", Token: mintedWithPermit, Now: mintNow.Unix(), GoOK: true, ProxyOK: true, Claims: &mintedPermitClaims})
	mintedTriggerClaims := mintedClaims
	mintedTriggerClaims.Trigger = &builtin
	add(proxyFixture{Name: "a trigger minted by taskcred.Mint", Token: mintedTrigger, Now: mintNow.Unix(), GoOK: true, ProxyOK: true, Claims: &mintedTriggerClaims})
	add(proxyFixture{Name: "a lowercase typ (jwt/v2 upper-cases it)", Token: signWithHeader(t, kp, `{"typ":"jwt","alg":"ed25519-nkey"}`, base),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: wantClaims})

	// A report credential (#5619): no target, which the proxy takes only from
	// an unattended task a trigger started, and holds to the audit-report routes.
	report := func(tier, trigger string) string {
		edits := []string{`"tier":"read"`, `"tier":"` + tier + `"`}
		if trigger == "" {
			edits = append(edits, trig, ``)
		} else {
			edits = append(edits, trig, `,"trigger":`+trigger)
		}
		return edited(edits...)
	}
	reportClaims := func(trigger Trigger) *proxyFixtureClaims {
		c := *wantClaims
		c.Tier, c.Target, c.Trigger, c.ReportOnly = "unattended", nil, &trigger, true
		return &c
	}
	add(proxyFixture{Name: "a report credential: unattended, a builtin schedule trigger, no target",
		Token: report("unattended", `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit"}`),
		Now:   fixtureNow, GoOK: true, ProxyOK: true, Claims: reportClaims(builtin)})
	add(proxyFixture{Name: "a report credential: unattended, a collector trigger, no target",
		Token: report("unattended", `{"name":"stall-watch","origin":"builtin"}`),
		Now:   fixtureNow, GoOK: true, ProxyOK: true, Claims: reportClaims(collector)})

	// No target and not a report credential: both refuse.
	noTarget := edited(`,"target":{"project":"proj-a","location":"us-central1","cluster":"cluster-a"}`, ``)
	add(refused("no target", noTarget))
	add(refused("no target, a trigger, at the read tier",
		report("read", `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit"}`)))
	add(refused("no target, a trigger, at a custom tier",
		report("nightly", `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit"}`)))
	add(refused("no target, unattended, no trigger", report("unattended", "")))

	// A migrated schedule's run (#9880): a schedule/<name> trigger with no
	// stream and no script, at the unattended tier only, beside a target. It is
	// no report credential and never carries the unattended write permit.
	const migratedTrigger = `{"name":"schedule/nightly-digest","origin":"migrated"}`
	migrated := Trigger{Name: "schedule/nightly-digest", Origin: TriggerOriginMigrated}
	migratedClaims := *wantClaims
	migratedClaims.Tier = "unattended"
	migratedClaims.Trigger = &migrated
	unattendedWith := func(trigger string) string {
		return edited(`"tier":"read"`, `"tier":"unattended"`, trig, trig+`,"trigger":`+trigger)
	}
	add(proxyFixture{Name: "a migrated schedule trigger, unattended, a target", Token: unattendedWith(migratedTrigger),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &migratedClaims})
	add(refused("a migrated schedule trigger at the read tier", withTrigger(migratedTrigger)))
	add(refused("a migrated schedule trigger with a stream",
		unattendedWith(`{"name":"schedule/nightly-digest","origin":"migrated","stream":"nightly-digest"}`)))
	add(refused("a migrated schedule trigger with a script",
		unattendedWith(`{"name":"schedule/nightly-digest","origin":"migrated","script":"feedback-prompt"}`)))
	add(refused("a migrated trigger on a bare source", unattendedWith(`{"name":"stall-watch","origin":"migrated"}`)))
	add(refused("no target, unattended, a migrated schedule trigger", report("unattended", migratedTrigger)))
	add(refused("a requester beside a migrated schedule trigger",
		edited(`"tier":"read"`, `"tier":"unattended"`, trig, trig+`,"trigger":`+migratedTrigger+`,"requester":{"backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`)))
	add(refused("the unattended permit, a migrated schedule trigger",
		edited(`"tier":"read"`, `"tier":"unattended"`, trig, trig+`,"permits":["vcs:unattended-write"],"trigger":`+migratedTrigger)))

	// Go accepts, the proxy refuses: stricter by design.
	add(proxyFixture{Name: "a null target, unattended, a trigger",
		Token: edited(`"tier":"read"`, `"tier":"unattended"`, trig, `,"target":null,"trigger":{"name":"stall-watch","origin":"builtin"}`), Now: fixtureNow, GoOK: true})
	add(proxyFixture{Name: "a null name", Token: edited(`"sub":"fixturenonce"`, `"sub":"fixturenonce","name":null`), Now: fixtureNow, GoOK: true})
	add(proxyFixture{Name: "a header key beyond typ and alg", Token: signWithHeader(t, kp, `{"typ":"JWT","alg":"ed25519-nkey","kid":"x"}`, base),
		Now: fixtureNow, GoOK: true})
	add(proxyFixture{Name: "a null trigger stream", Token: withTrigger(`{"name":"schedule/nightly","origin":"builtin","stream":null}`), Now: fixtureNow, GoOK: true})
	add(proxyFixture{Name: "a null trigger", Token: withTrigger(`null`), Now: fixtureNow, GoOK: true})
	add(proxyFixture{Name: "a non-canonical base64url signature", Token: nonCanonicalSignature(t, sign(base)), Now: fixtureNow, GoOK: true})

	// Signature and issuer.
	parts := strings.Split(sign(base), ".")
	raw, _ := base64.RawURLEncoding.DecodeString(parts[1])
	tampered := strings.Replace(string(raw), `"task":"task-1"`, `"task":"task-2"`, 1)
	add(refused("tampered after signing", parts[0]+"."+base64.RawURLEncoding.EncodeToString([]byte(tampered))+"."+parts[2]))
	add(refused("signed by an untrusted key, naming it", signRaw(t, otherKP, jwt.AlgorithmNkey, fixturePayload(otherPub, iat, exp))))
	add(refused("signed by an untrusted key, naming the trusted one", signRaw(t, otherKP, jwt.AlgorithmNkey, base)))
	add(proxyFixture{Name: "a valid token, verified by a verifier that trusts another key", Token: sign(base), Now: fixtureNow, Trusted: []string{otherPub}})
	add(refused("a v1 header, signed the v1 way", signRaw(t, kp, jwt.AlgorithmNkeyOld, base)))
	add(refused("a v1 header over a v2 signature", func() string {
		v1, _ := json.Marshal(jwt.Header{Type: jwt.TokenTypeJwt, Algorithm: jwt.AlgorithmNkeyOld})
		p := strings.Split(sign(base), ".")
		return base64.RawURLEncoding.EncodeToString(v1) + "." + p[1] + "." + p[2]
	}()))
	add(refused("not a JWT", "a.b"))
	valid := sign(base)
	add(refused("the signature truncated", valid[:len(valid)-4]))

	// Strict JSON.
	add(refused("a duplicate aud", edited(`"aud":"credential-proxy"`, `"aud":"nats","aud":"credential-proxy"`)))
	add(refused("a duplicate nats key", edited(`"task":"task-1"`, `"task":"task-2","task":"task-1"`)))
	add(refused("a duplicate target key", edited(`"cluster":"cluster-a"`, `"cluster":"other","cluster":"cluster-a"`)))
	add(refused("a case-variant AUD beside aud", edited(`"aud":"credential-proxy"`, `"aud":"credential-proxy","AUD":"nats"`)))
	add(refused("a case-variant Task", edited(`"task":"task-1"`, `"Task":"task-1"`)))
	add(refused("a case-variant target key", edited(`"cluster":"cluster-a"`, `"Cluster":"cluster-a"`)))
	add(refused("an unknown top-level claim", edited(`"sub":"fixturenonce"`, `"sub":"fixturenonce","grants":"a2a.>"`)))
	add(refused("an unknown nats claim", edited(`"tier":"read"`, `"tier":"read","grants":"a2a.>"`)))
	add(refused("an unknown target claim", edited(`"cluster":"cluster-a"`, `"cluster":"cluster-a","server":"https://x"`)))
	add(refused("an unknown trigger claim", withTrigger(`{"name":"schedule/a","origin":"builtin","scope":"fleet"}`)))
	add(refused("a case-variant trigger key", withTrigger(`{"Name":"schedule/a","origin":"builtin"}`)))
	add(refused("a duplicate trigger key", withTrigger(`{"name":"schedule/b","name":"schedule/a","origin":"builtin"}`)))
	add(refused("a NaN", edited(`"version":2`, `"version":NaN`)))

	// Permits: a closed set of strings, in a non-empty list, on this
	// audience alone.
	add(refused("an unknown permit", edited(permitted, `"cluster":"cluster-a"},"permits":["vcs:proposal-merge"]`)))
	add(refused("a known permit beside an unknown one", edited(permitted, `"cluster":"cluster-a"},"permits":["vcs:proposal-create","vcs:branch-delete"]`)))
	add(refused("a case variant of the permit", edited(permitted, `"cluster":"cluster-a"},"permits":["VCS:proposal-create"]`)))
	add(refused("the permit twice", edited(permitted, `"cluster":"cluster-a"},"permits":["vcs:proposal-create","vcs:proposal-create"]`)))
	add(refused("permits on the nats audience", edited(`"aud":"credential-proxy"`, `"aud":"nats"`, permitted, withPermit)))
	add(refused("permits as a bare string", edited(permitted, `"cluster":"cluster-a"},"permits":"vcs:proposal-create"`)))
	add(refused("a number in permits", edited(permitted, `"cluster":"cluster-a"},"permits":[1]`)))
	add(refused("an object in permits", edited(permitted, `"cluster":"cluster-a"},"permits":[{"name":"vcs:proposal-create"}]`)))
	add(refused("permits as an object", edited(permitted, `"cluster":"cluster-a"},"permits":{"vcs:proposal-create":true}`)))
	add(refused("an empty permits list", edited(permitted, `"cluster":"cluster-a"},"permits":[]`)))
	add(refused("a null permits", edited(permitted, `"cluster":"cluster-a"},"permits":null`)))
	add(refused("a duplicate permits key", edited(permitted, `"cluster":"cluster-a"},"permits":["x"],"permits":["vcs:proposal-create"]`)))
	add(refused("a case-variant Permits", edited(permitted, `"cluster":"cluster-a"},"Permits":["vcs:proposal-create"]`)))

	// The unattended write permit (docs/designs/unattended-write-permit.md,
	// rows 1 and 2): only beside a builtin schedule trigger that binds its
	// stream, never beside the confirmed permit. Nothing mints it yet.
	const (
		unattendedOnly  = `["vcs:unattended-write"]`
		scheduleTrigger = `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit"}`
	)
	// withPermits puts a permits claim, and a trigger when one is given, on
	// the credential with a cluster target.
	withPermits := func(permits, trigger string) string {
		tail := `"cluster":"cluster-a"},"permits":` + permits
		if trigger != "" {
			tail += `,"trigger":` + trigger
		}
		return edited(permitted, tail)
	}
	// reportWithPermits is the same on a report credential: no target.
	reportWithPermits := func(permits, trigger string) string {
		return edited(`"tier":"read"`, `"tier":"unattended"`, trig, `,"permits":`+permits+`,"trigger":`+trigger)
	}
	unattendedClaims := func(c proxyFixtureClaims) *proxyFixtureClaims {
		c.Permits = []Permit{PermitVCSUnattendedWrite}
		return &c
	}
	add(proxyFixture{Name: "the unattended permit, a builtin schedule trigger with a stream", Token: withPermits(unattendedOnly, scheduleTrigger),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: unattendedClaims(builtinClaims)})
	add(proxyFixture{Name: "the unattended permit on a report credential", Token: reportWithPermits(unattendedOnly, scheduleTrigger),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: unattendedClaims(*reportClaims(builtin))})
	add(proxyFixture{Name: "the unattended permit, a schedule trigger with a stream and a script",
		Token: withPermits(unattendedOnly, `{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`),
		Now:   fixtureNow, GoOK: true, ProxyOK: true, Claims: unattendedClaims(scriptedClaims)})
	mintedUnattended, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), Target: &fixtureTarget, Trigger: &builtin,
		Permits: []Permit{PermitVCSUnattendedWrite},
	})
	if err != nil {
		t.Fatal(err)
	}
	add(proxyFixture{Name: "minted by taskcred.Mint with the unattended permit", Token: mintedUnattended, Now: mintNow.Unix(),
		GoOK: true, ProxyOK: true, Claims: unattendedClaims(mintedTriggerClaims)})
	// As before this permit existed: no verifier rule joins the confirmed
	// permit and a trigger. The design's "a task whose grant binds a trigger
	// never gets vcs:proposal-create" is a rule for the mint (row 1 names
	// a2a/dispatch/admission.go), which a later change adds; today the
	// trigger ingress's fixed changeRequested=false holds it.
	confirmedWithTrigger := builtinClaims
	confirmedWithTrigger.Permits = []Permit{PermitVCSProposalCreate}
	add(proxyFixture{Name: "the confirmed permit beside a builtin schedule trigger with a stream",
		Token: withPermits(`["vcs:proposal-create"]`, scheduleTrigger), Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &confirmedWithTrigger})
	add(refused("the unattended permit and no trigger", withPermits(unattendedOnly, "")))
	add(refused("the unattended permit, a collector trigger", withPermits(unattendedOnly, `{"name":"stall-watch","origin":"builtin"}`)))
	add(refused("the unattended permit, a schedule trigger with no stream",
		withPermits(unattendedOnly, `{"name":"schedule/compliance-audit","origin":"builtin"}`)))
	add(refused("the unattended permit, a schedule trigger with an explicit empty stream",
		withPermits(unattendedOnly, `{"name":"schedule/compliance-audit","origin":"builtin","stream":""}`)))
	add(refused("the unattended permit, a schedule trigger with a script and no stream",
		withPermits(unattendedOnly, `{"name":"schedule/compliance-audit","origin":"builtin","script":"compliance-audit"}`)))
	add(refused("the unattended permit on a report credential with a collector trigger",
		reportWithPermits(unattendedOnly, `{"name":"stall-watch","origin":"builtin"}`)))
	add(refused("both permits, the unattended one first", withPermits(`["vcs:unattended-write","vcs:proposal-create"]`, scheduleTrigger)))
	add(refused("both permits, the confirmed one first", withPermits(`["vcs:proposal-create","vcs:unattended-write"]`, scheduleTrigger)))
	add(refused("the unattended permit twice", withPermits(`["vcs:unattended-write","vcs:unattended-write"]`, scheduleTrigger)))
	add(refused("a case variant of the unattended permit", withPermits(`["VCS:unattended-write"]`, scheduleTrigger)))
	add(refused("the unattended permit on the nats audience",
		edited(`"aud":"credential-proxy"`, `"aud":"nats"`, permitted, `"cluster":"cluster-a"},"permits":`+unattendedOnly+`,"trigger":`+scheduleTrigger)))
	add(refused("the unattended permit, a trigger with a user origin",
		withPermits(unattendedOnly, `{"name":"schedule/compliance-audit","origin":"user","stream":"compliance-audit"}`)))
	// Without the permit Go reads a null trigger, or a null stream, as none
	// and accepts the credential (above); with the permit it must refuse,
	// as the proxy does.
	add(refused("the unattended permit and a null trigger", withPermits(unattendedOnly, `null`)))
	add(refused("the unattended permit and a null trigger stream",
		withPermits(unattendedOnly, `{"name":"schedule/compliance-audit","origin":"builtin","stream":null}`)))

	// Types.
	add(refused("version 1", edited(`"version":2`, `"version":1`)))
	add(refused("version as a string", edited(`"version":2`, `"version":"2"`)))
	add(refused("version as a bool", edited(`"version":2`, `"version":true`)))
	add(refused("version as a float", edited(`"version":2`, `"version":2.5`)))
	add(refused("exp as a string", edited(fmt.Sprintf(`"exp":%d`, exp), fmt.Sprintf(`"exp":"%d"`, exp))))
	add(refused("exp in exponent form", edited(fmt.Sprintf(`"exp":%d`, exp), fmt.Sprintf(`"exp":%de0`, exp))))
	add(refused("aud as a list", edited(`"aud":"credential-proxy"`, `"aud":["credential-proxy"]`)))
	add(refused("another type", edited(`"type":"kube-agents-task"`, `"type":"user"`)))

	// Audience.
	add(refused("the nats audience", edited(`"aud":"credential-proxy"`, `"aud":"nats"`)))
	add(refused("the nats audience with no target",
		sign(fixturePayload(pub, iat, exp, `"aud":"credential-proxy"`, `"aud":"nats"`,
			`,"target":{"project":"proj-a","location":"us-central1","cluster":"cluster-a"}`, ``))))
	add(refused("an unknown audience", edited(`"aud":"credential-proxy"`, `"aud":"credential-proxy-x"`)))

	// Times, with the verifier's clock moved rather than the token's.
	add(proxyFixture{Name: "expired a minute ago", Token: sign(base), Now: exp + 60})
	add(proxyFixture{Name: "expired exactly skew ago", Token: sign(base), Now: exp + 30})
	add(proxyFixture{Name: "issued in the future past the skew", Token: sign(base), Now: iat - 31})
	add(refused("expiry past the ceiling plus skew from now", sign(fixturePayload(pub, fixtureNow, fixtureNow+3600+31))))
	add(proxyFixture{Name: "a span past the ceiling, with exp-now inside it",
		Token: sign(fixturePayload(pub, fixtureNow-3600, fixtureNow+60)), Now: fixtureNow})
	add(refused("not valid yet (nbf)", edited(`"sub":"fixturenonce"`, fmt.Sprintf(`"sub":"fixturenonce","nbf":%d`, fixtureNow+120))))
	add(refused("no expiry", edited(fmt.Sprintf(`"exp":%d`, exp), `"exp":0`)))
	add(refused("no issue time", edited(fmt.Sprintf(`"iat":%d,`, iat), ``)))
	add(refused("an empty jti", edited(`"jti":"FIXTUREJTI"`, `"jti":""`)))
	add(refused("an empty subject", edited(`"sub":"fixturenonce"`, `"sub":""`)))

	// Shapes.
	add(refused("an uppercase pod", edited(`"pod":"auditor-read-x7k2p"`, `"pod":"Auditor-read-x7k2p"`)))
	add(refused("a dotted task", edited(`"task":"task-1"`, `"task":"task.1"`)))
	add(refused("a pod name past 63 bytes", edited(`"pod":"auditor-read-x7k2p"`, `"pod":"`+strings.Repeat("p", 64)+`"`)))
	add(refused("a pod_uid with a slash", edited(`"pod_uid":"0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"`, `"pod_uid":"a/b"`)))
	add(refused("a target field with a space", edited(`"project":"proj-a"`, `"project":"proj a"`)))
	add(refused("a trigger that is not an object", withTrigger(`"schedule/a"`)))
	add(refused("a trigger with no name", withTrigger(`{"origin":"builtin"}`)))
	add(refused("a trigger name with a dot", withTrigger(`{"name":"schedule/a.b","origin":"builtin"}`)))
	add(refused("a trigger name with three segments", withTrigger(`{"name":"schedule/a/b","origin":"builtin"}`)))
	add(refused("a trigger with an unknown origin", withTrigger(`{"name":"schedule/a","origin":"admin"}`)))
	add(refused("a trigger with no origin", withTrigger(`{"name":"schedule/a"}`)))
	add(refused("a trigger stream under another path", withTrigger(`{"name":"schedule/a","origin":"builtin","stream":"team/a"}`)))
	add(refused("a trigger with a user origin", withTrigger(`{"name":"schedule/a","origin":"user"}`)))
	add(refused("a trigger naming another schedule's stream", withTrigger(`{"name":"schedule/compliance-audit","origin":"builtin","stream":"ai-security-audit"}`)))
	add(refused("a trigger stream on a bare source", withTrigger(`{"name":"stall-watch","origin":"builtin","stream":"stall-watch"}`)))
	add(refused("a trigger stream with a doubled user prefix", withTrigger(`{"name":"schedule/x","origin":"builtin","stream":"user/user/x"}`)))
	add(refused("a trigger name with an empty schedule", withTrigger(`{"name":"schedule/","origin":"builtin"}`)))
	add(refused("a trigger name past 63 bytes", withTrigger(`{"name":"schedule/`+strings.Repeat("a", 64)+`","origin":"builtin"}`)))
	add(refused("an uppercase trigger name", withTrigger(`{"name":"Schedule/a","origin":"builtin"}`)))
	add(refused("a non-ASCII trigger name", withTrigger(`{"name":"schedule/caf\u00e9","origin":"builtin"}`)))
	add(refused("a trigger script that is a path", withTrigger(`{"name":"schedule/a","origin":"builtin","script":"/opt/scripts/run.sh"}`)))
	add(refused("a trigger script on a collector trigger", withTrigger(`{"name":"stall-watch","origin":"builtin","script":"stall-watch"}`)))
	add(refused("a trigger script on a bare schedule trigger", withTrigger(`{"name":"schedule","origin":"builtin","script":"compliance-audit"}`)))
	add(refused("an upper-case trigger script", withTrigger(`{"name":"schedule/a","origin":"builtin","script":"Run"}`)))
	add(refused("a dotted trigger script", withTrigger(`{"name":"schedule/a","origin":"builtin","script":"run.sh"}`)))
	add(refused("a non-ASCII trigger script", withTrigger(`{"name":"schedule/a","origin":"builtin","script":"caf\u00e9"}`)))
	add(refused("an over-long trigger script", withTrigger(`{"name":"schedule/a","origin":"builtin","script":"`+strings.Repeat("a", 64)+`"}`)))
	add(refused("a case-variant trigger script key", withTrigger(`{"name":"schedule/a","origin":"builtin","SCRIPT":"a"}`)))
	// As a null stream: Go reads it as none, the stricter proxy refuses it.
	add(proxyFixture{Name: "a null trigger script", Token: withTrigger(`{"name":"schedule/nightly","origin":"builtin","script":null}`), Now: fixtureNow, GoOK: true})
	add(refused("a trigger origin as a number", withTrigger(`{"name":"schedule/a","origin":1}`)))
	add(refused("an empty target field", edited(`"cluster":"cluster-a"`, `"cluster":""`)))

	// A project target (#6667, docs/designs/profile-reads-with-no-cluster.md
	// row 2): {project} with no location or cluster key, at the read tier
	// (a child below a scheduled run) or unattended with a builtin schedule
	// trigger (the run's top task), and a script run's. No other key set is a target, a key that
	// is present is never empty, and a permit never rides beside it. The
	// release before refuses every one of these: its readers require all
	// three keys, non-empty (test_task_credential.py holds that verdict).
	const clusterTargetJSON = `"target":{"project":"proj-a","location":"us-central1","cluster":"cluster-a"}`
	projectTarget := func(target string, more ...string) string {
		return edited(append([]string{clusterTargetJSON, `"target":` + target}, more...)...)
	}
	projectClaims := *wantClaims
	projectClaims.Target = &Target{Project: "proj-a"}
	add(proxyFixture{Name: "a project target", Token: projectTarget(`{"project":"proj-a"}`), Now: fixtureNow, GoOK: true, ProxyOK: true,
		Claims: &projectClaims})
	projectTopClaims := projectClaims
	projectTopClaims.Tier = ReportTier
	projectTopClaims.Trigger = &builtin
	add(proxyFixture{Name: "a project target, unattended, a builtin schedule trigger",
		Token: projectTarget(`{"project":"proj-a"},"trigger":`+scheduleTrigger, `"tier":"read"`, `"tier":"unattended"`),
		Now:   fixtureNow, GoOK: true, ProxyOK: true, Claims: &projectTopClaims})
	projectScriptClaims := projectTopClaims
	projectScriptClaims.Trigger = &scripted
	add(proxyFixture{Name: "a project target, a builtin schedule trigger naming a script",
		Token: projectTarget(`{"project":"proj-a"},"trigger":{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`,
			`"tier":"read"`, `"tier":"unattended"`),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &projectScriptClaims})
	add(refused("a project target with a permit", projectTarget(`{"project":"proj-a"},"permits":["vcs:proposal-create"]`)))
	add(refused("a project target with the unattended permit",
		projectTarget(`{"project":"proj-a"},"permits":["vcs:unattended-write"],"trigger":`+scheduleTrigger)))
	add(refused("a project target with an empty location and cluster", projectTarget(`{"project":"proj-a","location":"","cluster":""}`)))
	add(refused("a target with a location and no cluster", projectTarget(`{"project":"proj-a","location":"us-central1"}`)))
	add(refused("a target with a cluster and no location", projectTarget(`{"project":"proj-a","cluster":"cluster-a"}`)))
	add(refused("a target with a location, an empty cluster key", projectTarget(`{"project":"proj-a","location":"us-central1","cluster":""}`)))
	add(refused("a target with an empty location key, a cluster", projectTarget(`{"project":"proj-a","location":"","cluster":"cluster-a"}`)))
	add(refused("a project target with repo_read", projectTarget(`{"project":"proj-a"},"repo_read":true`)))
	add(refused("a target with no project", projectTarget(`{"location":"us-central1","cluster":"cluster-a"}`)))
	add(refused("a project target with an empty project", projectTarget(`{"project":""}`)))
	add(refused("an empty target object", projectTarget(`{}`)))
	add(refused("a project target with a null location", projectTarget(`{"project":"proj-a","location":null}`)))
	add(refused("a project target on the nats audience",
		projectTarget(`{"project":"proj-a"}`, `"aud":"credential-proxy"`, `"aud":"nats"`)))

	// A namespace target (#3009, docs/designs/profile-namespace-bound.md):
	// the three keys of a cluster target with the key namespace beside them,
	// and the near shapes. Neither verifier knows the key, and both refuse a
	// key that comes twice, which is the reason for the duplicate, so both
	// refuse every one of these. The last case differs from "a builtin
	// schedule trigger naming a script", which both accept, by the key alone.
	// A later change makes the four-key target valid; the names stay.
	add(refused("a namespace target",
		projectTarget(`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":"team-a"}`)))
	add(refused("a namespace target with no location and no cluster", projectTarget(`{"project":"proj-a","namespace":"team-a"}`)))
	add(refused("a namespace target with an empty namespace",
		projectTarget(`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":""}`)))
	add(refused("a namespace target with a null namespace",
		projectTarget(`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":null}`)))
	add(refused("a namespace target with a case-variant namespace key",
		projectTarget(`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","Namespace":"team-a"}`)))
	add(refused("a namespace target with a duplicate namespace key",
		projectTarget(`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":"team-b","namespace":"team-a"}`)))
	add(refused("a namespace target, a builtin schedule trigger naming a script",
		projectTarget(`{"project":"proj-a","location":"us-central1","cluster":"cluster-a","namespace":"team-a"},"trigger":{"name":"schedule/compliance-audit","origin":"builtin","stream":"compliance-audit","script":"compliance-audit"}`)))

	// The run claims (#4685, Track 7): optional, read by both verifiers, and
	// refused when present and malformed.
	withRun := func(claims string) string { return edited(trig, trig+claims) }
	requesterJSON := `"requester":{"backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`
	scheduledJSON := `"scheduled_run":{"origin":"user","schedule":"kubeagents-system/daily-report"}`
	requester := Requester{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	scheduledRun := ScheduledRun{Origin: "user", Schedule: "kubeagents-system/daily-report"}
	runClaims := func(r *Requester, interactive bool, s *ScheduledRun) *proxyFixtureClaims {
		c := *wantClaims
		c.Requester, c.Interactive, c.ScheduledRun = r, interactive, s
		return &c
	}
	add(proxyFixture{Name: "an interactive credential with its requester", Token: withRun(`,` + requesterJSON + `,"interactive":true`),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: runClaims(&requester, true, nil)})
	add(proxyFixture{Name: "a requester alone", Token: withRun(`,` + requesterJSON),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: runClaims(&requester, false, nil)})
	add(proxyFixture{Name: "a scheduled run alone", Token: withRun(`,` + scheduledJSON),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: runClaims(nil, false, &scheduledRun)})
	add(proxyFixture{Name: "a user scheduled run with its creator as requester", Token: withRun(`,` + requesterJSON + `,` + scheduledJSON),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: runClaims(&requester, false, &scheduledRun)})
	mintedRun, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), Target: &fixtureTarget, Requester: &requester, Interactive: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	mintedRunClaims := mintedClaims
	mintedRunClaims.Requester, mintedRunClaims.Interactive = &requester, true
	add(proxyFixture{Name: "run claims minted by taskcred.Mint", Token: mintedRun, Now: mintNow.Unix(), GoOK: true, ProxyOK: true, Claims: &mintedRunClaims})
	// Go reads a null object claim as none, as it does a null trigger; the
	// proxy refuses a null.
	add(proxyFixture{Name: "a null requester", Token: withRun(`,"requester":null`), Now: fixtureNow, GoOK: true})
	add(proxyFixture{Name: "a null scheduled run", Token: withRun(`,"scheduled_run":null`), Now: fixtureNow, GoOK: true})
	scheduleTriggerJSON := `"trigger":{"name":"schedule/a","origin":"builtin","stream":"a"}`
	for _, c := range []struct{ name, claims string }{
		{"interactive with no requester", `,"interactive":true`},
		{"interactive false", `,` + requesterJSON + `,"interactive":false`},
		{"interactive null", `,` + requesterJSON + `,"interactive":null`},
		{"interactive as a string", `,` + requesterJSON + `,"interactive":"true"`},
		{"interactive as a number", `,` + requesterJSON + `,"interactive":1`},
		{"interactive with a trigger", `,` + requesterJSON + `,"interactive":true,` + scheduleTriggerJSON},
		{"interactive with a scheduled run", `,` + requesterJSON + `,"interactive":true,` + scheduledJSON},
		{"a scheduled run with a trigger", `,` + scheduledJSON + `,` + scheduleTriggerJSON},
		{"a requester with a raw user id", `,"requester":{"backend":"slack","subject":"U012ABCDEF"}`},
		{"a requester with uppercase hex", `,"requester":{"backend":"slack","subject":"hmac:0123456789ABCDEF0123456789abcdef"}`},
		{"a requester with 31 hex digits", `,"requester":{"backend":"slack","subject":"hmac:0123456789abcdef0123456789abcde"}`},
		{"a requester with a dotted backend", `,"requester":{"backend":"sl.ack","subject":"hmac:0123456789abcdef0123456789abcdef"}`},
		{"a requester with an uppercase backend", `,"requester":{"backend":"Slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`},
		{"a requester with no subject", `,"requester":{"backend":"slack"}`},
		{"a requester with an unknown key", `,"requester":{"backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef","name":"x"}`},
		{"a requester with a case-variant key", `,"requester":{"Backend":"slack","subject":"hmac:0123456789abcdef0123456789abcdef"}`},
		{"a requester that is a string", `,"requester":"slack"`},
		{"a requester subject as a number", `,"requester":{"backend":"slack","subject":1}`},
		{"a scheduled run with a builtin origin", `,"scheduled_run":{"origin":"builtin","schedule":"kubeagents-system/daily-report"}`},
		{"a scheduled run with no namespace", `,"scheduled_run":{"origin":"user","schedule":"daily-report"}`},
		{"a scheduled run with a dotted name", `,"scheduled_run":{"origin":"user","schedule":"kubeagents-system/daily.report"}`},
		{"a scheduled run with three segments", `,"scheduled_run":{"origin":"user","schedule":"kubeagents-system/a/b"}`},
		{"a scheduled run with no origin", `,"scheduled_run":{"schedule":"kubeagents-system/daily-report"}`},
		{"a scheduled run with an unknown key", `,"scheduled_run":{"origin":"user","schedule":"kubeagents-system/daily-report","stream":"x"}`},
		{"a scheduled run with a case-variant key", `,"scheduled_run":{"origin":"user","SCHEDULE":"kubeagents-system/daily-report"}`},
		{"a case-variant scheduled_run claim", `,"Scheduled_Run":{"origin":"user","schedule":"kubeagents-system/daily-report"}`},
		{"a camelCase scheduledRun claim", `,"scheduledRun":{"origin":"user","schedule":"kubeagents-system/daily-report"}`},
		{"a duplicate requester", `,` + requesterJSON + `,` + requesterJSON},
	} {
		add(refused(c.name, withRun(c.claims)))
	}
	add(refused("interactive at the unattended tier", edited(`"tier":"read"`, `"tier":"unattended"`, trig, trig+`,`+requesterJSON+`,"interactive":true`)))
	add(refused("a scheduled run at the unattended tier", edited(`"tier":"read"`, `"tier":"unattended"`, trig, trig+`,`+scheduledJSON)))
	add(refused("a requester on the nats audience", edited(`"aud":"credential-proxy"`, `"aud":"nats"`, trig, trig+`,`+requesterJSON)))
	add(refused("a scheduled run on the nats audience", edited(`"aud":"credential-proxy"`, `"aud":"nats"`, trig, trig+`,`+scheduledJSON)))

	// The report run (#7950) was read and never minted, and the broker now
	// computes the run's declared-intent record itself: it is no claim, so
	// both verifiers refuse a credential carrying it, as any unknown key.
	reportRunJSON := `"report_run":{"task":"task-0123456789abcdef0123456789abcdef","stream":"compliance-audit"}`
	add(refused("a report run alone", withRun(`,`+reportRunJSON)))
	add(refused("a null report run", withRun(`,"report_run":null`)))

	// The child script (#8282): optional, read by both verifiers, only at
	// the read tier, never beside a trigger or interactive, and refused when
	// present and malformed or empty. The dispatcher mints it on a script
	// child's credential.
	childScriptJSON := `"child_script":"drift-record"`
	childScriptClaims := *wantClaims
	childScriptClaims.ChildScript = "drift-record"
	add(proxyFixture{Name: "a child script alone", Token: withRun(`,` + childScriptJSON),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &childScriptClaims})
	mintedChildScript, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), Target: &fixtureTarget, ChildScript: "drift-record",
	})
	if err != nil {
		t.Fatal(err)
	}
	mintedChildScriptClaims := mintedClaims
	mintedChildScriptClaims.ChildScript = "drift-record"
	add(proxyFixture{Name: "a child script minted by taskcred.Mint", Token: mintedChildScript, Now: mintNow.Unix(), GoOK: true, ProxyOK: true, Claims: &mintedChildScriptClaims})
	// Beside a requester (a person's chain, not their own turn): no rule
	// pairs them, so both verifiers take it.
	childScriptRequesterClaims := childScriptClaims
	childScriptRequesterClaims.Requester = &Requester{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	add(proxyFixture{Name: "a child script with a requester", Token: withRun(`,` + childScriptJSON + `,` + requesterJSON),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &childScriptRequesterClaims})
	for _, c := range []struct{ name, claims string }{
		{"an empty child script", `,"child_script":""`},
		{"a null child script", `,"child_script":null`},
		{"a child script with a trigger", `,` + childScriptJSON + `,` + scheduleTriggerJSON},
		{"a child script with interactive", `,` + childScriptJSON + `,` + requesterJSON + `,"interactive":true`},
		{"a child script with a report run", `,` + childScriptJSON + `,` + reportRunJSON},
		{"a child script that is a path", `,"child_script":"../drift-record"`},
		{"a dotted child script", `,"child_script":"drift.record"`},
		{"an uppercase child script", `,"child_script":"Drift-record"`},
		{"a child script that is a number", `,"child_script":1`},
		{"a child script that is an object", `,"child_script":{"name":"drift-record"}`},
		{"a case-variant child_script claim", `,"Child_Script":"drift-record"`},
		{"a camelCase childScript claim", `,"childScript":"drift-record"`},
		{"a duplicate child script", `,` + childScriptJSON + `,"child_script":"retro-review"`},
	} {
		add(refused(c.name, withRun(c.claims)))
	}
	add(refused("a child script at the unattended tier", edited(`"tier":"read"`, `"tier":"unattended"`, trig, trig+`,`+childScriptJSON)))
	add(refused("a child script on the nats audience", edited(`"aud":"credential-proxy"`, `"aud":"nats"`, trig, trig+`,`+childScriptJSON)))
	add(refused("no target and a child script", edited(trig, `,`+childScriptJSON)))

	// A claims-only credential (#5624): no target, a requester and
	// interactive, nothing else, at any tier but the report tier. Both
	// verifiers take it, neither reads it as a report credential, and
	// kube-proxy/taskgate refuses it for naming no cluster.
	claimsOnly := func(tier, claims string) string {
		edits := []string{trig, `,` + requesterJSON + `,"interactive":true` + claims}
		if tier != "read" {
			edits = append(edits, `"tier":"read"`, `"tier":"`+tier+`"`)
		}
		return edited(edits...)
	}
	claimsOnlyClaims := func(tier string) *proxyFixtureClaims {
		c := *wantClaims
		c.Tier, c.Target, c.Requester, c.Interactive, c.ClaimsOnly = tier, nil, &requester, true, true
		return &c
	}
	add(proxyFixture{Name: "a claims-only credential: a requester, interactive, no target", Token: claimsOnly("read", ""),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: claimsOnlyClaims("read")})
	add(proxyFixture{Name: "a claims-only credential at a custom tier", Token: claimsOnly("nightly", ""),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: claimsOnlyClaims("nightly")})
	mintedClaimsOnly, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), Requester: &requester, Interactive: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	mintedClaimsOnlyClaims := *claimsOnlyClaims("read")
	mintedClaimsOnlyClaims.Expires = mintNow.Add(10 * time.Minute).Unix()
	add(proxyFixture{Name: "a claims-only credential minted by taskcred.Mint", Token: mintedClaimsOnly, Now: mintNow.Unix(), GoOK: true, ProxyOK: true,
		Claims: &mintedClaimsOnlyClaims})
	add(refused("no target, a requester and no interactive", edited(trig, `,`+requesterJSON)))
	add(refused("no target, interactive and no requester", edited(trig, `,"interactive":true`)))
	add(refused("no target, a scheduled run and its requester", edited(trig, `,`+requesterJSON+`,`+scheduledJSON)))
	add(refused("a claims-only credential with a permit", claimsOnly("read", `,"permits":["vcs:proposal-create"]`)))
	add(refused("a claims-only credential with a trigger", claimsOnly("read", `,`+scheduleTriggerJSON)))
	add(refused("a claims-only credential with a scheduled run", claimsOnly("read", `,`+scheduledJSON)))
	add(refused("a claims-only credential with a report run", claimsOnly("read", `,`+reportRunJSON)))
	add(refused("a claims-only credential at the report tier", claimsOnly(ReportTier, "")))
	add(refused("a claims-only credential at the report tier with a trigger", claimsOnly(ReportTier, `,`+scheduleTriggerJSON)))
	add(refused("a claims-only credential on the nats audience",
		edited(`"aud":"credential-proxy"`, `"aud":"nats"`, trig, `,`+requesterJSON+`,"interactive":true`)))
	add(refused("a claims-only credential claiming repo_read", claimsOnly("read", `,"repo_read":true`)))

	// A repository-read credential (#8290): no target, repo_read true, no
	// permit, trigger, interactive or run claim, at any tier but the report
	// tier; a requester may come with it. Both verifiers take it, and neither
	// reads it as a report or claims-only credential. The dispatcher mints it
	// for an opted-in profile's read-tier task naming no cluster.
	repoRead := func(tier, claims string) string {
		edits := []string{trig, `,"repo_read":true` + claims}
		if tier != "read" {
			edits = append(edits, `"tier":"read"`, `"tier":"`+tier+`"`)
		}
		return edited(edits...)
	}
	repoReadClaims := func(tier string) *proxyFixtureClaims {
		c := *wantClaims
		c.Tier, c.Target, c.RepoRead, c.RepoReadOnly = tier, nil, true, true
		return &c
	}
	add(proxyFixture{Name: "a repository-read credential: repo_read, no target", Token: repoRead("read", ""),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: repoReadClaims("read")})
	add(proxyFixture{Name: "a repository-read credential at a custom tier", Token: repoRead("nightly", ""),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: repoReadClaims("nightly")})
	repoReadRequesterClaims := *repoReadClaims("read")
	repoReadRequesterClaims.Requester = &requester
	add(proxyFixture{Name: "a repository-read credential with a requester", Token: repoRead("read", `,`+requesterJSON),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &repoReadRequesterClaims})
	mintedRepoRead, err := Mint(kp, Claims{
		Task: "task-1", Profile: "auditor", Tier: "read", Pod: "auditor-read-x7k2p",
		PodUID: "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", Audience: AudienceCredentialProxy,
		Expires: mintNow.Add(10 * time.Minute), RepoRead: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	mintedRepoReadClaims := *repoReadClaims("read")
	mintedRepoReadClaims.Expires = mintNow.Add(10 * time.Minute).Unix()
	add(proxyFixture{Name: "a repository-read credential minted by taskcred.Mint", Token: mintedRepoRead, Now: mintNow.Unix(), GoOK: true, ProxyOK: true,
		Claims: &mintedRepoReadClaims})
	for _, c := range []struct{ name, token string }{
		{"a repository-read credential with a write permit", repoRead("read", `,"permits":["vcs:proposal-create"]`)},
		{"a repository-read credential with the unattended write permit", repoRead("read", `,"permits":["vcs:unattended-write"]`)},
		{"a repository-read credential with a trigger", repoRead("read", `,`+scheduleTriggerJSON)},
		{"a repository-read credential with interactive", repoRead("read", `,`+requesterJSON+`,"interactive":true`)},
		{"a repository-read credential with a scheduled run", repoRead("read", `,`+scheduledJSON)},
		{"a repository-read credential with a report run", repoRead("read", `,`+reportRunJSON)},
		// A script child is held to its cluster; a repository-read
		// credential names none (#8282, #8290).
		{"a repository-read credential with a child script", repoRead("read", `,`+childScriptJSON)},
		{"a repository-read credential at the report tier", repoRead(ReportTier, "")},
		{"a repository-read credential at the report tier with a trigger", repoRead(ReportTier, `,`+scheduleTriggerJSON)},
		{"a repository-read credential with a target", withRun(`,"repo_read":true`)},
		{"repo_read false", edited(trig, `,"repo_read":false`)},
		{"repo_read null", edited(trig, `,"repo_read":null`)},
		{"repo_read as a string", edited(trig, `,"repo_read":"true"`)},
		{"repo_read as a number", edited(trig, `,"repo_read":1`)},
		{"a case-variant repo_read claim", edited(trig, `,"Repo_Read":true`)},
		{"a camelCase repoRead claim", edited(trig, `,"repoRead":true`)},
		{"a duplicate repo_read", repoRead("read", `,"repo_read":true`)},
		{"a repository-read credential on the nats audience",
			edited(`"aud":"credential-proxy"`, `"aud":"nats"`, trig, `,"repo_read":true`)},
	} {
		add(refused(c.name, c.token))
	}

	// An audit-report-read credential
	// (docs/designs/platform-as-profile-persona.md row 12): no target,
	// audit_report_read true, at the read tier, with no permit, trigger,
	// interactive, scheduled run, child script or repo_read; a requester may
	// come with it. Both verifiers take it, and neither reads it as a report,
	// claims-only or repository-read credential. Nothing mints it in this
	// release (Mint refuses it), so no case here is minted by taskcred.Mint.
	auditReportRead := func(tier, claims string) string {
		edits := []string{trig, `,"audit_report_read":true` + claims}
		if tier != AuditReportReadTier {
			edits = append(edits, `"tier":"read"`, `"tier":"`+tier+`"`)
		}
		return edited(edits...)
	}
	auditReportReadClaims := *wantClaims
	auditReportReadClaims.Target, auditReportReadClaims.AuditReportRead, auditReportReadClaims.AuditReportReadOnly = nil, true, true
	add(proxyFixture{Name: "an audit-report-read credential: audit_report_read, no target", Token: auditReportRead(AuditReportReadTier, ""),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &auditReportReadClaims})
	auditReportReadRequesterClaims := auditReportReadClaims
	auditReportReadRequesterClaims.Requester = &requester
	add(proxyFixture{Name: "an audit-report-read credential with a requester", Token: auditReportRead(AuditReportReadTier, `,`+requesterJSON),
		Now: fixtureNow, GoOK: true, ProxyOK: true, Claims: &auditReportReadRequesterClaims})
	for _, c := range []struct{ name, token string }{
		{"an audit-report-read credential at a custom tier", auditReportRead("nightly", "")},
		{"an audit-report-read credential at the report tier", auditReportRead(ReportTier, "")},
		{"an audit-report-read credential at the report tier with a trigger", auditReportRead(ReportTier, `,`+scheduleTriggerJSON)},
		{"an audit-report-read credential with a write permit", auditReportRead(AuditReportReadTier, `,"permits":["vcs:proposal-create"]`)},
		{"an audit-report-read credential with the unattended write permit", auditReportRead(AuditReportReadTier, `,"permits":["vcs:unattended-write"]`)},
		{"an audit-report-read credential with a trigger", auditReportRead(AuditReportReadTier, `,`+scheduleTriggerJSON)},
		{"an audit-report-read credential with interactive", auditReportRead(AuditReportReadTier, `,`+requesterJSON+`,"interactive":true`)},
		{"an audit-report-read credential with a scheduled run", auditReportRead(AuditReportReadTier, `,`+scheduledJSON)},
		{"an audit-report-read credential with a report run", auditReportRead(AuditReportReadTier, `,`+reportRunJSON)},
		{"an audit-report-read credential with a child script", auditReportRead(AuditReportReadTier, `,`+childScriptJSON)},
		{"an audit-report-read credential claiming repo_read", auditReportRead(AuditReportReadTier, `,"repo_read":true`)},
		{"an audit-report-read credential with a target", withRun(`,"audit_report_read":true`)},
		{"a project target with audit_report_read", projectTarget(`{"project":"proj-a"},"audit_report_read":true`)},
		{"audit_report_read false", edited(trig, `,"audit_report_read":false`)},
		{"audit_report_read null", edited(trig, `,"audit_report_read":null`)},
		{"audit_report_read as a string", edited(trig, `,"audit_report_read":"true"`)},
		{"audit_report_read as a number", edited(trig, `,"audit_report_read":1`)},
		{"a case-variant audit_report_read claim", edited(trig, `,"Audit_Report_Read":true`)},
		{"a camelCase auditReportRead claim", edited(trig, `,"auditReportRead":true`)},
		{"a duplicate audit_report_read", auditReportRead(AuditReportReadTier, `,"audit_report_read":true`)},
		{"an audit-report-read credential on the nats audience",
			edited(`"aud":"credential-proxy"`, `"aud":"nats"`, trig, `,"audit_report_read":true`)},
	} {
		add(refused(c.name, c.token))
	}
	// Go reads a null object claim as none, as on each other shape; the
	// proxy refuses a null.
	for _, c := range []struct{ name, claims string }{
		{"an audit-report-read credential with a null target", `,"target":null`},
		{"an audit-report-read credential with a null trigger", `,"trigger":null`},
		{"an audit-report-read credential with a null scheduled run", `,"scheduled_run":null`},
		{"an audit-report-read credential with a null requester", `,"requester":null`},
	} {
		add(proxyFixture{Name: c.name, Token: auditReportRead(AuditReportReadTier, c.claims), Now: fixtureNow, GoOK: true})
	}

	return proxyFixtureFile{
		Comment: "Task credentials for the credential-proxy audience, with the verdict taskcred.Verify gives each (go_ok) " +
			"and the one agents/platform/scripts/task_credential.py must give (proxy_ok). Generated by proxy_fixtures_test.go; " +
			"the seeds are fixed test values, never a deployed key.",
		Regenerate:         "cd a2a && go test ./taskcred -run TestCredentialProxyFixtures -update-proxy-fixtures",
		Audience:           string(AudienceCredentialProxy),
		Trusted:            []string{pub},
		Untrusted:          otherPub,
		MaxLifetimeSeconds: int64(fixtureMaxLifetime / time.Second),
		SkewSeconds:        int64(fixtureSkew / time.Second),
		Cases:              cases,
	}
}

// signWithHeader signs payload under a hand-written v2 header.
func signWithHeader(t *testing.T, kp nkeys.KeyPair, header, payload string) string {
	t.Helper()
	h := base64.RawURLEncoding.EncodeToString([]byte(header))
	p := base64.RawURLEncoding.EncodeToString([]byte(payload))
	sig, err := kp.Sign([]byte(h + "." + p))
	if err != nil {
		t.Fatal(err)
	}
	return h + "." + p + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func TestCredentialProxyFixtures(t *testing.T) {
	if *updateProxyFixtures {
		doc, err := json.MarshalIndent(buildProxyFixtures(t), "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(filepath.Dir(proxyFixturesPath), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(proxyFixturesPath, append(doc, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	raw, err := os.ReadFile(proxyFixturesPath)
	if err != nil {
		t.Fatalf("%v; regenerate with -update-proxy-fixtures", err)
	}
	var file proxyFixtureFile
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if file.Audience != string(AudienceCredentialProxy) || len(file.Cases) == 0 {
		t.Fatalf("fixture file names audience %q and %d cases", file.Audience, len(file.Cases))
	}
	maxLifetime := time.Duration(file.MaxLifetimeSeconds) * time.Second
	skew := time.Duration(file.SkewSeconds) * time.Second
	seen := map[string]bool{}
	for _, c := range file.Cases {
		if seen[c.Name] {
			t.Errorf("two cases are named %q", c.Name)
		}
		seen[c.Name] = true
		trusted := file.Trusted
		if c.Trusted != nil {
			trusted = c.Trusted
		}
		got, err := Verify(c.Token, trusted, AudienceCredentialProxy, time.Unix(c.Now, 0), maxLifetime, skew)
		if (err == nil) != c.GoOK {
			t.Errorf("%s: Verify err = %v, fixture says go_ok=%v", c.Name, err, c.GoOK)
			continue
		}
		if c.ProxyOK && !c.GoOK {
			t.Errorf("%s: the proxy may be stricter than Verify, never laxer", c.Name)
		}
		if err == nil && c.Claims != nil {
			w := c.Claims
			if got.Task != w.Task || got.Profile != w.Profile || got.Tier != w.Tier || got.Pod != w.Pod ||
				got.PodUID != w.PodUID || got.Expires.Unix() != w.Expires ||
				(got.Target == nil) != (w.Target == nil) || (got.Target != nil && *got.Target != *w.Target) ||
				(got.Trigger == nil) != (w.Trigger == nil) || (got.Trigger != nil && *got.Trigger != *w.Trigger) ||
				(got.Requester == nil) != (w.Requester == nil) || (got.Requester != nil && *got.Requester != *w.Requester) ||
				got.Interactive != w.Interactive ||
				(got.ScheduledRun == nil) != (w.ScheduledRun == nil) || (got.ScheduledRun != nil && *got.ScheduledRun != *w.ScheduledRun) ||
				got.ChildScript != w.ChildScript ||
				!slices.Equal(got.Permits, w.Permits) ||
				got.RepoRead != w.RepoRead || got.AuditReportRead != w.AuditReportRead ||
				got.ReportOnly(nil) != w.ReportOnly || got.ClaimsOnly(nil) != w.ClaimsOnly || got.RepoReadOnly(nil) != w.RepoReadOnly ||
				got.AuditReportReadOnly() != w.AuditReportReadOnly {
				t.Errorf("%s: claims = %+v (target %+v), fixture says %+v", c.Name, got, got.Target, w)
			}
		}
	}
}

// nonCanonicalSignature sets the unused low bits of the signature segment's
// last character. A 64-byte Ed25519 signature is 86 base64url characters, and
// the last carries 2 bits of signature and 4 unused ones: Go's non-strict
// RawURLEncoding ignores them, so the token still verifies, while the proxy
// re-encodes the decoded bytes and refuses a segment that doesn't round-trip.
func nonCanonicalSignature(t *testing.T, token string) string {
	t.Helper()
	const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
	parts := strings.Split(token, ".")
	signature := parts[2]
	if len(signature) != 86 {
		t.Fatalf("signature segment is %d characters, want 86", len(signature))
	}
	last := strings.IndexByte(alphabet, signature[85])
	if last < 0 || last&0x0f != 0 {
		t.Fatalf("signature's last character %q is not canonical to begin with", signature[85])
	}
	parts[2] = signature[:85] + string(alphabet[last|0x01])
	return strings.Join(parts, ".")
}
