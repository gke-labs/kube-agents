package answerscrub

import (
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"strings"
	"testing"
)

// contractCorpus is a seeded set of texts shaped like what a sealed record's
// excerpt carries (kubectl, YAML, gcloud and log output), each also embedded
// in a record-shaped JSON line, plus texts the rules legitimately change: a
// broker-masked value and synthetic credential-shaped values. Generated at
// test time; nothing is checked in (#9807, #9847).
func contractCorpus(seed uint64, n int) []string {
	r := rand.New(rand.NewPCG(seed, seed))
	pick := func(xs ...string) string { return xs[r.IntN(len(xs))] }
	hex := func(n int) string {
		var b strings.Builder
		for range n {
			b.WriteByte("0123456789abcdef"[r.IntN(16)])
		}
		return b.String()
	}
	alnum := func(n int) string {
		const a = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
		var b strings.Builder
		for range n {
			b.WriteByte(a[r.IntN(len(a))])
		}
		return b.String()
	}
	ns := func() string { return pick("payments", "checkout", "kube-system", "monitoring", "data", "default") }
	app := func() string { return pick("api", "web", "worker", "gateway", "redis", "trainer") }
	generic := []func() string{
		func() string {
			return fmt.Sprintf(`Events: Normal Pulled image "gcr.io/proj/%s@sha256:%s"`, app(), hex(64))
		},
		func() string {
			return fmt.Sprintf("kind: ClusterRoleBinding\nroleRef:\n  name: cluster-admin\nsubjects:\n- kind: ServiceAccount\n  name: %s\n  namespace: %s", app(), ns())
		},
		func() string { return "rules:\n- apiGroups: [\"*\"]\n  resources: [\"*\"]\n  verbs: [\"*\"]" },
		func() string {
			return fmt.Sprintf("bindings:\n- members:\n  - serviceAccount:%s@proj-%s.iam.gserviceaccount.com\n  role: roles/owner", app(), hex(4))
		},
		func() string { return "securityContext:\n  privileged: true\n  runAsUser: 0" },
		func() string { return "hostPath:\n  path: /var/run/docker.sock" },
		func() string {
			return fmt.Sprintf("%s has zero NetworkPolicies; all pod-to-pod traffic is allowed", ns())
		},
		func() string {
			return fmt.Sprintf(`10.0.%d.%d - - [15/Dec/2026:10:00:00 +0000] "GET /healthz HTTP/1.1" 200 2 "-" "kube-probe/1.31"`, r.IntN(256), 1+r.IntN(254))
		},
		func() string { return "automountServiceAccountToken: true" },
		func() string { return "masterAuthorizedNetworksConfig: {}\nlegacyAbac: enabled: true" },
		func() string { return fmt.Sprintf("annotations:\n  checksum/config: %s", hex(64)) },
		func() string {
			return fmt.Sprintf("resourceVersion: \"%d\"\nuid: %s-%s-%s-%s-%s", 1000000+r.IntN(99000000), hex(8), hex(4), hex(4), hex(4), hex(12))
		},
		func() string {
			return "nodeConfig:\n  oauthScopes:\n  - https://www.googleapis.com/auth/cloud-platform"
		},
		func() string {
			return fmt.Sprintf("workloadIdentityConfig: null; pods use the node service account %s-compute@developer.gserviceaccount.com", hex(12))
		},
		func() string { return "password authentication is disabled on the database; client cert auth required" },
		func() string {
			return fmt.Sprintf("webhook %s.example.com failurePolicy: Fail, timeoutSeconds: 30", app())
		},
	}
	// Texts the rules change on purpose: a value the broker already masked,
	// and synthetic credential shapes.
	changed := []func() string{
		func() string {
			return fmt.Sprintf("env:\n- name: DB_PASSWORD\n  value: [REDACTED]\n- name: %s_TOKEN\n  value: [REDACTED]", strings.ToUpper(app()))
		},
		func() string { return "token: ghp_SYNTHETIC" + alnum(32) },
		func() string {
			return fmt.Sprintf("DATABASE_URL=postgres://app:Synth%s@db.%s:5432/app", alnum(12), ns())
		},
		func() string { return "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9." + alnum(24) + "." + alnum(30) },
		func() string { return "aws_secret_access_key = SYNTH" + alnum(35) },
		func() string { return "password=SYNTH" + alnum(8) + "Authorization: Bearer SYNTH" + alnum(30) },
		func() string {
			return "eyJhbGciOiJIUzI1NiJ9." + alnum(20) + "." + alnum(24) + "-eyJhbGciOiJIUzI1NiJ9." + alnum(20) + "." + alnum(24)
		},
	}
	var out []string
	for range n {
		var text string
		if r.IntN(4) == 0 {
			text = changed[r.IntN(len(changed))]()
		} else {
			text = generic[r.IntN(len(generic))]()
		}
		out = append(out, text)
		line, _ := json.Marshal(map[string]any{"kind": "findings", "findings": []any{map[string]any{
			"cluster": "proj-a/us-central1/c1", "evidence": map[string]string{"excerpt": text}}}})
		out = append(out, "FLEET_AUDIT_RECORD "+string(line))
	}
	return out
}

// TestScrubInlineIsAFixedPointAndScrubAgreesWithIt is the contract a seal over
// ScrubInline's output leans on (#9847, option D): one pass of ScrubInline
// leaves a text a second pass doesn't change, and the executor's Scrub with
// no seen values changes it no further. A rule added to one scrub path and
// not the other, or a rule that isn't idempotent, fails here first.
func TestScrubInlineIsAFixedPointAndScrubAgreesWithIt(t *testing.T) {
	corpus := contractCorpus(9847, 400)
	changed := 0
	for i, text := range corpus {
		once := ScrubInline(text)
		if once != text {
			changed++
		}
		if twice := ScrubInline(once); twice != once {
			t.Errorf("text %d: ScrubInline is not a fixed point:\n once %q\ntwice %q", i, once, twice)
		}
		if executor := Scrub(once, nil); executor != once {
			t.Errorf("text %d: Scrub changed ScrubInline's output:\n inline %q\n  scrub %q", i, once, executor)
		}
		if a, b := Scrub(text, nil), ScrubInline(text); a != b {
			t.Errorf("text %d: Scrub(x, nil) and ScrubInline(x) differ:\n scrub %q\ninline %q", i, a, b)
		}
	}
	// The synthetic credentials and masked values are about a quarter of the
	// texts, each in two forms: a corpus the rules no longer touch has lost
	// its point, so too few changes fail too.
	t.Logf("%d of %d texts changed", changed, len(corpus))
	if floor := len(corpus) / 8; changed < floor {
		t.Fatalf("%d of %d texts changed, want at least %d", changed, len(corpus), floor)
	}
}

// TestTheExecutorsOutputPassesTheGatewaysScrub: the executors publish
// ScrubMarkerBracketRuns(ScrubKeySeparatorForms(Scrub(text, seen))), and the
// gateway scrubs what a child publishes with the same three steps on its way
// to a parent (#9807).
// Over the seeded corpus the gateway's pass leaves the executors' output as
// it is. One class is a known exception, kept here as an expected failure so
// the test says so the day it is fixed (#9847): a word right after a run the
// bracket step took, which the gateway's second pass masks too (failing
// closed, with a Warn at the gateway).
func TestTheExecutorsOutputPassesTheGatewaysScrub(t *testing.T) {
	gateway := func(s string) string { return ScrubMarkerBracketRuns(ScrubKeySeparatorForms(ScrubInline(s))) }
	executor := func(s string) string { return ScrubMarkerBracketRuns(ScrubKeySeparatorForms(Scrub(s, nil))) }
	for i, text := range contractCorpus(9807, 400) {
		e := executor(text)
		if g := gateway(e); g != e {
			t.Errorf("text %d: the gateway's scrub changed the executors' output:\n executor %q\n  gateway %q", i, e, g)
		}
	}
	expectedFailures := map[string]string{
		"a word after a run the bracket step took": "token=v1.[REDACTED]" + "a1B2c3D4e5" + " " + "f6G7h8J9k0",
	}
	for class, text := range expectedFailures {
		if e := executor(text); gateway(e) == e {
			t.Errorf("%s: now passes the gateway unchanged; move it out of expectedFailures", class)
		}
	}
}
