package gateway

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// Synthetic values only. JWT and token shapes, not credentials.
const (
	childTestToken = "ghp_SYNTHETICTOKEN0123456789abcdefABCDEF"
	childTestJWT   = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzeW50aGV0aWMifQ.SYNTHETICsignatureSYNTHETICsig"
	childTestPEM   = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKSYNTHETICKEYMATERIALSYNTHETICKEYMATERIAL\n-----END RSA PRIVATE KEY-----"
)

// Sealed FLEET_AUDIT_RECORD lines from audit_report.py's own seal_record
// (#9807): one clean, one with a synthetic token planted in a field the
// script's publishable_text would have masked. The parent's parse_record
// accepts the first and accepts the second as sealed; after the gateway's
// scrub it refuses the second on its digest
// (test_findings_records.py, test_a_record_changed_on_the_way_fails_its_digest).
const (
	sealedCleanRecord   = "FLEET_AUDIT_RECORD {\"audit\":\"fleet-security-audit\",\"clusters\":[{\"name\":\"prod-a\",\"project\":\"p1\"}],\"declared\":[],\"declared_intent_searched\":[],\"digest\":\"82bb91dfd4fb0de67898407e9c136f09987790eb697a0186420789be5ee9122b\",\"findings\":[],\"kind\":\"fleet-audit-findings-record\",\"resolved_because\":[],\"skipped\":[],\"version\":1}"
	sealedPlantedRecord = "FLEET_AUDIT_RECORD {\"audit\":\"fleet-security-audit\",\"clusters\":[{\"name\":\"prod-a\",\"note\":\"token ghp_SYNTHETICTOKEN0123456789abcdefABCDEF\",\"project\":\"p1\"}],\"declared\":[],\"declared_intent_searched\":[],\"digest\":\"64bf5f268c7580f64d43d9148a806a018474198778d154d301c9984ebe436449\",\"findings\":[],\"kind\":\"fleet-audit-findings-record\",\"resolved_because\":[],\"skipped\":[],\"version\":1}"
)

func TestAChildResultIsScrubbedBeforeTheParentReadsIt(t *testing.T) {
	for _, secret := range []string{childTestToken, childTestJWT} {
		out, scrubbed := childResultText("the child found " + secret + " in the config")
		if !scrubbed || strings.Contains(out, secret) || !strings.Contains(out, answerscrub.Redacted) {
			t.Fatalf("result with %.8s… = %q (scrubbed %v), want it masked", secret, out, scrubbed)
		}
	}
	plain := "checkout-gateway has 3 replicas and no PodDisruptionBudget"
	if out, scrubbed := childResultText(plain); scrubbed || out != plain {
		t.Fatalf("plain result = %q (scrubbed %v), want it as given", out, scrubbed)
	}
}

func TestASealedRecordIsScrubbedLikeAnyTextAndACleanOnePassesWhole(t *testing.T) {
	// The gateway knows nothing of seals: a clean sealed line passes byte for
	// byte, so its digest still holds at the parent; a planted credential in
	// one is masked, so the line no longer matches its digest and the parent
	// refuses the record (fail-closed).
	if out, scrubbed := childResultText(sealedCleanRecord); scrubbed || out != sealedCleanRecord {
		t.Fatalf("clean sealed record changed:\n got %q\nwant %q", out, sealedCleanRecord)
	}
	out, scrubbed := childResultText(sealedPlantedRecord)
	if !scrubbed || strings.Contains(out, childTestToken) || !strings.HasPrefix(out, "FLEET_AUDIT_RECORD ") {
		t.Fatalf("planted sealed record = %q (scrubbed %v), want the token masked in place", out, scrubbed)
	}
}

func TestACredentialStraddlingTheCapIsMaskedWholeBeforeTheCut(t *testing.T) {
	for name, secret := range map[string]string{"JWT": childTestJWT, "PEM block": childTestPEM, "token": childTestToken} {
		t.Run(name, func(t *testing.T) {
			pad := strings.Repeat("a ", (lib.ChildResultTextCap-len(secret)/2)/2)
			text := pad + secret + " " + strings.Repeat("b ", 2048)
			if len(pad) >= lib.ChildResultTextCap || len(pad)+len(secret) <= lib.ChildResultTextCap {
				t.Fatalf("the %s doesn't straddle the cap", name)
			}
			out, scrubbed := childResultText(text)
			if !scrubbed || len(out) > lib.ChildResultTextCap || !strings.HasSuffix(out, childResultCutNote) {
				t.Fatalf("len %d, scrubbed %v, cut note %v", len(out), scrubbed, strings.HasSuffix(out, childResultCutNote))
			}
			body := strings.TrimSuffix(out, childResultCutNote)
			for _, piece := range []string{secret[:12], secret[len(secret)-12:], "PRIVATE KEY-----"} {
				if strings.Contains(body, piece) {
					t.Fatalf("a piece of the %s survived the cut: %q", name, piece)
				}
			}
		})
	}
}

func TestOnlyWhatCanSurviveTheCutIsScrubbed(t *testing.T) {
	var handed int
	orig := childResultScrub
	childResultScrub = func(s string) string { handed = len(s); return orig(s) }
	defer func() { childResultScrub = orig }()
	out, _ := childResultText(strings.Repeat("eyJ-", 1<<20))
	if handed > lib.ChildResultTextCap+childResultScrubMargin {
		t.Fatalf("scrubbed %d bytes, want at most the cap plus the margin (%d)", handed, lib.ChildResultTextCap+childResultScrubMargin)
	}
	if len(out) > lib.ChildResultTextCap || !strings.HasSuffix(out, childResultCutNote) {
		t.Fatalf("len %d, want the cut at the cap with its note", len(out))
	}
}

func TestAnExecutorScrubbedTextPassesTheGatewayUnchanged(t *testing.T) {
	// The executor's Scrub is a superset of the gateway's ScrubInline, so a
	// result the executor scrubbed is not changed again in transit: read over
	// the shared fixture's answer-scope texts.
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "conformance", "fixtures", "credential-shapes.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			ID    string   `json:"id"`
			Text  string   `json:"text"`
			Scope []string `json:"scope"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	n := 0
	for _, c := range fixture.Cases {
		executor := answerscrub.Scrub(c.Text, nil)
		if out, scrubbed := childResultText(executor); scrubbed || out != executor {
			t.Errorf("%s: the gateway changed an executor-scrubbed text:\n got %q\nwant %q", c.ID, out, executor)
		}
		n++
	}
	if n == 0 {
		t.Fatal("no fixture cases read")
	}
}

func TestAChildsResultReachesTheParentsInScrubbed(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	_, origin, kids := profileBatchParent(t, r, "console:tab-child-scrub", "a")
	completeChild(t, r, kids[0], "found "+childTestToken+" in the deploy log")
	waitFor(t, "the child's result on the parent's .in", func() bool {
		got := childResultsOn(t, r, "chat", origin.TaskID)
		return len(got) == 1
	})
	got := childResultsOn(t, r, "chat", origin.TaskID)[0]
	if strings.Contains(got.Text, childTestToken) || !strings.Contains(got.Text, answerscrub.Redacted) {
		t.Fatalf("parent read %q, want the token masked", got.Text)
	}
}
