package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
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

// Sealed FLEET_AUDIT_RECORD lines from audit_report.py's own record CLI
// (`record --audit compliance-audit … --seal`, as test_findings_records.py
// builds a child's result), each with one finding (#9807). The first's
// excerpt is a kubectl answer; the second's carries a synthetic token the
// script on main leaves in place. The parent's parse_record accepts both as
// sealed; after the gateway's scrub it refuses the second on its digest
// (test_findings_records.py, test_a_record_changed_on_the_way_fails_its_digest).
const (
	sealedCleanRecord   = "FLEET_AUDIT_RECORD {\"audit\":\"compliance-audit\",\"clusters\":[{\"checks_run\":[{\"check\":\"privileged-container\",\"command\":\"kubectl --context prod-a get privileged-container --all-namespaces -o json\"},{\"check\":\"host-namespace\",\"command\":\"kubectl --context prod-a get host-namespace --all-namespaces -o json\"},{\"check\":\"hostpath-mount\",\"command\":\"kubectl --context prod-a get hostpath-mount --all-namespaces -o json\"},{\"check\":\"cluster-admin-binding\",\"command\":\"kubectl --context prod-a get cluster-admin-binding --all-namespaces -o json\"},{\"check\":\"wildcard-rbac\",\"command\":\"kubectl --context prod-a get wildcard-rbac --all-namespaces -o json\"},{\"check\":\"netpol-missing\",\"command\":\"kubectl --context prod-a get netpol-missing --all-namespaces -o json\"},{\"check\":\"default-sa-automount\",\"command\":\"kubectl --context prod-a get default-sa-automount --all-namespaces -o json\"},{\"check\":\"workload-identity-off\",\"command\":\"kubectl --context prod-a get workload-identity-off --all-namespaces -o json\"},{\"check\":\"legacy-metadata\",\"command\":\"kubectl --context prod-a get legacy-metadata --all-namespaces -o json\"},{\"check\":\"public-control-plane\",\"command\":\"kubectl --context prod-a get public-control-plane --all-namespaces -o json\"},{\"check\":\"podsecurity-gaps\",\"command\":\"kubectl --context prod-a get podsecurity-gaps --all-namespaces -o json\"},{\"check\":\"kcc-object-wedged\",\"command\":\"kubectl --context prod-a get kcc-object-wedged --all-namespaces -o json\"},{\"check\":\"image-floating-tag\",\"command\":\"kubectl --context prod-a get image-floating-tag --all-namespaces -o json\"},{\"check\":\"unbound-sa-automount\",\"command\":\"kubectl --context prod-a get unbound-sa-automount --all-namespaces -o json\"},{\"check\":\"lb-world-open\",\"command\":\"kubectl --context prod-a get lb-world-open --all-namespaces -o json\"},{\"check\":\"anonymous-rbac-binding\",\"command\":\"kubectl --context prod-a get anonymous-rbac-binding --all-namespaces -o json\"},{\"check\":\"configsync-reconciler-stalled\",\"command\":\"kubectl --context prod-a get configsync-reconciler-stalled --all-namespaces -o json\"},{\"check\":\"webhook-backend-unreachable\",\"command\":\"kubectl --context prod-a get webhook-backend-unreachable --all-namespaces -o json\"},{\"check\":\"serviceentry-host-collision\",\"command\":\"kubectl --context prod-a get serviceentry-host-collision --all-namespaces -o json\"},{\"check\":\"webhook-ca-bundle-expired\",\"command\":\"kubectl --context prod-a get webhook-ca-bundle-expired --all-namespaces -o json\"},{\"check\":\"wi-gsa-iam-binding-unverifiable\",\"command\":\"kubectl --context prod-a get wi-gsa-iam-binding-unverifiable --all-namespaces -o json\"},{\"check\":\"kcc-kubelet-cfs-quota-drift\",\"command\":\"kubectl --context prod-a get kcc-kubelet-cfs-quota-drift --all-namespaces -o json\"}],\"location\":\"us-east1\",\"name\":\"prod-a\",\"project\":\"acme-prod\"}],\"declared\":[],\"declared_intent_searched\":[],\"digest\":\"bbfa4705512d4e10a12e73cfae8b2223327f21696bbc8d65748a62e736ee6a2c\",\"findings\":[{\"check\":\"netpol-missing\",\"cluster\":\"prod-a\",\"evidence\":{\"command\":\"kubectl --context prod-a get networkpolicy -n payments\",\"excerpt\":\"{\\\"apiVersion\\\":\\\"v1\\\",\\\"items\\\":[],\\\"kind\\\":\\\"List\\\",\\\"metadata\\\":{\\\"resourceVersion\\\":\\\"\\\"}}\"},\"impact\":\"All pod-to-pod traffic in the namespace is unrestricted.\",\"namespace\":\"payments\",\"object\":\"Namespace/payments\",\"recommendation\":{\"action\":\"Apply a default-deny NetworkPolicy.\",\"rationale\":\"Default-deny at the namespace is the smallest change that closes the exposure.\",\"risk\":\"Unlabelled callers break on apply; list them first.\"},\"remediation\":{\"kind\":\"manual\",\"note\":\"Apply a default-deny NetworkPolicy.\"},\"severity\":\"critical\",\"title\":\"Namespace has no NetworkPolicy\"}],\"kind\":\"fleet-audit-findings-record\",\"resolved_because\":[],\"skipped\":[],\"version\":1}"
	sealedPlantedRecord = "FLEET_AUDIT_RECORD {\"audit\":\"compliance-audit\",\"clusters\":[{\"checks_run\":[{\"check\":\"privileged-container\",\"command\":\"kubectl --context prod-b get privileged-container --all-namespaces -o json\"},{\"check\":\"host-namespace\",\"command\":\"kubectl --context prod-b get host-namespace --all-namespaces -o json\"},{\"check\":\"hostpath-mount\",\"command\":\"kubectl --context prod-b get hostpath-mount --all-namespaces -o json\"},{\"check\":\"cluster-admin-binding\",\"command\":\"kubectl --context prod-b get cluster-admin-binding --all-namespaces -o json\"},{\"check\":\"wildcard-rbac\",\"command\":\"kubectl --context prod-b get wildcard-rbac --all-namespaces -o json\"},{\"check\":\"netpol-missing\",\"command\":\"kubectl --context prod-b get netpol-missing --all-namespaces -o json\"},{\"check\":\"default-sa-automount\",\"command\":\"kubectl --context prod-b get default-sa-automount --all-namespaces -o json\"},{\"check\":\"workload-identity-off\",\"command\":\"kubectl --context prod-b get workload-identity-off --all-namespaces -o json\"},{\"check\":\"legacy-metadata\",\"command\":\"kubectl --context prod-b get legacy-metadata --all-namespaces -o json\"},{\"check\":\"public-control-plane\",\"command\":\"kubectl --context prod-b get public-control-plane --all-namespaces -o json\"},{\"check\":\"podsecurity-gaps\",\"command\":\"kubectl --context prod-b get podsecurity-gaps --all-namespaces -o json\"},{\"check\":\"kcc-object-wedged\",\"command\":\"kubectl --context prod-b get kcc-object-wedged --all-namespaces -o json\"},{\"check\":\"image-floating-tag\",\"command\":\"kubectl --context prod-b get image-floating-tag --all-namespaces -o json\"},{\"check\":\"unbound-sa-automount\",\"command\":\"kubectl --context prod-b get unbound-sa-automount --all-namespaces -o json\"},{\"check\":\"lb-world-open\",\"command\":\"kubectl --context prod-b get lb-world-open --all-namespaces -o json\"},{\"check\":\"anonymous-rbac-binding\",\"command\":\"kubectl --context prod-b get anonymous-rbac-binding --all-namespaces -o json\"},{\"check\":\"configsync-reconciler-stalled\",\"command\":\"kubectl --context prod-b get configsync-reconciler-stalled --all-namespaces -o json\"},{\"check\":\"webhook-backend-unreachable\",\"command\":\"kubectl --context prod-b get webhook-backend-unreachable --all-namespaces -o json\"},{\"check\":\"serviceentry-host-collision\",\"command\":\"kubectl --context prod-b get serviceentry-host-collision --all-namespaces -o json\"},{\"check\":\"webhook-ca-bundle-expired\",\"command\":\"kubectl --context prod-b get webhook-ca-bundle-expired --all-namespaces -o json\"},{\"check\":\"wi-gsa-iam-binding-unverifiable\",\"command\":\"kubectl --context prod-b get wi-gsa-iam-binding-unverifiable --all-namespaces -o json\"},{\"check\":\"kcc-kubelet-cfs-quota-drift\",\"command\":\"kubectl --context prod-b get kcc-kubelet-cfs-quota-drift --all-namespaces -o json\"}],\"location\":\"us-east1\",\"name\":\"prod-b\",\"project\":\"acme-prod\"}],\"declared\":[],\"declared_intent_searched\":[],\"digest\":\"eca388ba4125ca3c8593859de7cf7c7909d0c26cc20eefa77ff21637c5813d4d\",\"findings\":[{\"check\":\"netpol-missing\",\"cluster\":\"prod-b\",\"evidence\":{\"command\":\"kubectl --context prod-b get networkpolicy -n payments\",\"excerpt\":\"token: ghp_SYNTHETICTOKEN0123456789abcdefABCDEF\"},\"impact\":\"All pod-to-pod traffic in the namespace is unrestricted.\",\"namespace\":\"payments\",\"object\":\"Namespace/payments\",\"recommendation\":{\"action\":\"Apply a default-deny NetworkPolicy.\",\"rationale\":\"Default-deny at the namespace is the smallest change that closes the exposure.\",\"risk\":\"Unlabelled callers break on apply; list them first.\"},\"remediation\":{\"kind\":\"manual\",\"note\":\"Apply a default-deny NetworkPolicy.\"},\"severity\":\"critical\",\"title\":\"Namespace has no NetworkPolicy\"}],\"kind\":\"fleet-audit-findings-record\",\"resolved_because\":[],\"skipped\":[],\"version\":1}"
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
	scrub := func(s string) string { handed = len(s); return answerscrub.ScrubInline(s) }
	out, _ := childResultTextWith(strings.Repeat("eyJ-", 1<<20), scrub)
	if handed > lib.ChildResultTextCap+childResultScrubMargin {
		t.Fatalf("scrubbed %d bytes, want at most the cap plus the margin (%d)", handed, lib.ChildResultTextCap+childResultScrubMargin)
	}
	if len(out) > lib.ChildResultTextCap || !strings.HasSuffix(out, childResultCutNote) {
		t.Fatalf("len %d, want the cut at the cap with its note", len(out))
	}
}

func TestATextCutAtTheWindowEndsInTheNoteEvenWhenTheScrubShortensIt(t *testing.T) {
	// Masks early in the text shrink it under the cap; the window still cut
	// what came after, so the parent is told.
	var b strings.Builder
	for b.Len() < 24<<10 {
		b.WriteString("token: " + childTestJWT + "\n")
	}
	for b.Len() < lib.ChildResultTextCap+childResultScrubMargin+4096 {
		b.WriteString("pod checkout-gateway restarted\n")
	}
	out, scrubbed := childResultText(b.String())
	if !scrubbed || len(out) >= lib.ChildResultTextCap || !strings.HasSuffix(out, childResultCutNote) {
		t.Fatalf("len %d, scrubbed %v, note %v: want a shortened text that still ends in the cut note",
			len(out), scrubbed, strings.HasSuffix(out, childResultCutNote))
	}
}

func TestAFragmentTheWindowsEdgeCutIsNeverRelayed(t *testing.T) {
	// The window's edge lands inside a credential past the cap. Masks earlier
	// shrink the text, so without dropping the margin the window's tail, and
	// the fragment in it, would fit under the cap.
	var b strings.Builder
	for b.Len() < 24<<10 {
		b.WriteString("token: " + childTestJWT + "\n")
	}
	for b.Len() < lib.ChildResultTextCap+childResultScrubMargin-20 {
		b.WriteString("x")
	}
	edge := "FRAGMENTmarker" + childTestToken
	text := b.String() + edge + strings.Repeat(" tail", 100)
	out, _ := childResultText(text)
	if strings.Contains(out, "FRAGMENTmarker") || strings.Contains(out, "ghp_") {
		t.Fatalf("the window's edge reached the parent: ...%q", out[max(0, len(out)-80):])
	}
}

func TestAnExecutorScrubbedTextPassesTheGatewayUnchanged(t *testing.T) {
	// The executors publish
	// ScrubMarkerBracketRuns(ScrubKeySeparatorForms(Scrub(text, seen))), and
	// the gateway's pass is the same three steps, so a result the executor
	// scrubbed is not changed again in transit: read over the shared
	// fixture's texts, and over a bracket-glued spelling the bracket step
	// exists for. (A word right after a run the bracket step took is the
	// known exception: the gateway masks it again, failing closed.)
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
	fixture.Cases = append(fixture.Cases,
		struct {
			ID    string   `json:"id"`
			Text  string   `json:"text"`
			Scope []string `json:"scope"`
		}{ID: "bracket-glued-pair", Text: "token=abc&session=[REDACTED]a1B2c3D4e5"})
	for _, c := range fixture.Cases {
		executor := answerscrub.ScrubMarkerBracketRuns(answerscrub.ScrubKeySeparatorForms(answerscrub.Scrub(c.Text, nil)))
		if out, scrubbed := childResultText(executor); scrubbed || out != executor {
			t.Errorf("%s: the gateway changed an executor-scrubbed text:\n got %q\nwant %q", c.ID, out, executor)
		}
		n++
	}
	if n == 0 {
		t.Fatal("no fixture cases read")
	}
}

// TestTheGatewaysScrubReadsTheSeparatorFormsTheExecutorsDo: a child text
// that skipped its executor's scrub and spells a credential pair with an
// arrow straight after the key, or backticks before its colon, is masked by
// the gateway's scrub, as the executors' second step masks it.
func TestTheGatewaysScrubReadsTheSeparatorFormsTheExecutorsDo(t *testing.T) {
	const value = "SYNTHq7mX2vR9tL4wN8zB"
	for _, text := range []string{
		"the token-> " + value + " end",
		"the token`: " + value + " end",
		"password=> " + value,
		"the token→ " + value + " end",
		"password⇒ " + value,
		"the token``: " + value + " end",
	} {
		if got := gatewayScrub(text); strings.Contains(got, value) {
			t.Errorf("%q: the gateway's scrub left the value: %q", text, got)
		}
		if out, scrubbed := childResultText(text); !scrubbed || strings.Contains(out, value) {
			t.Errorf("%q: the child result route left the value (scrubbed %v): %q", text, scrubbed, out)
		}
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
	if r.g.metrics != nil {
		if n := counterValue(t, r.g.metrics.childResultsScrubbed.WithLabelValues("child_result")); n != 1 {
			t.Fatalf("child_results_scrubbed_total{path=child_result} = %v, want 1", n)
		}
	}
}

func TestASessionParentsWakeCarriesTheChildsResultScrubbed(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	_, _, child := delegated(t, r, spawn, "discord:g1/t-wake-scrub", "")
	completeTask(t, r.execFor(t, child, targetPlatform), "the deploy log shows "+childTestToken)
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	wake := r.awaitTask(t, spawn.calls()[1].Session)
	got := envText(t, wake)
	if strings.Contains(got, childTestToken) || !strings.Contains(got, answerscrub.Redacted) {
		t.Fatalf("wake text = %q, want the token masked", got)
	}
	if !loggedContaining(r, "child result scrubbed at the gateway", child.TaskID)() {
		t.Fatalf("no scrub warning naming the child:\n%s", r.logs.String())
	}
	if r.g.metrics != nil {
		if n := counterValue(t, r.g.metrics.childResultsScrubbed.WithLabelValues("wake")); n != 1 {
			t.Fatalf("child_results_scrubbed_total{path=wake} = %v, want 1", n)
		}
	}
}

func TestAWakePieceTheWindowCutEndsInTheTruncatedNote(t *testing.T) {
	var b strings.Builder
	for b.Len() < 8<<10 {
		b.WriteString("token: " + childTestJWT + "\n")
	}
	for b.Len() < lib.DelegateTextCap+childResultScrubMargin+4096 {
		b.WriteString("pod restarted\n")
	}
	result, _, _, scrubbed := wakeChildTexts(lib.StateCompleted, b.String(), "", nil)
	if !scrubbed || !strings.HasSuffix(result, wakeTruncatedNote) || strings.Contains(result, "eyJhbGci") {
		t.Fatalf("len %d, scrubbed %v, note %v", len(result), scrubbed, strings.HasSuffix(result, wakeTruncatedNote))
	}
	if plain, _, _, s := wakeChildTexts(lib.StateCompleted, "fleet is green", "", []string{"first answer"}); s || plain != "fleet is green" {
		t.Fatalf("plain = %q (scrubbed %v)", plain, s)
	}
}

func TestTheGatewaysScrubIsIdempotent(t *testing.T) {
	// A second pass of the gateway's scrub changes nothing over the shared
	// fixture's texts raw and the masked sealed record (#9807). Not every
	// text is a fixed point yet: answerscrub's contract test names the known
	// exception (#9847).
	raw, err := os.ReadFile(filepath.Join("..", "..", "tests", "conformance", "fixtures", "credential-shapes.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []struct {
			ID   string `json:"id"`
			Text string `json:"text"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	texts := map[string]string{"planted sealed record": sealedPlantedRecord}
	for _, c := range fixture.Cases {
		texts[c.ID] = c.Text
	}
	for id, text := range texts {
		once := gatewayScrub(text)
		if twice := gatewayScrub(once); twice != once {
			t.Errorf("%s: a second pass changed the text:\n once %q\ntwice %q", id, once, twice)
		}
	}
}

// TestTheScrubCounterStartsAtZeroOnEveryPath: a rate() over a path that has
// never scrubbed reads 0, not no data, as the spec promises every counter.
func TestTheScrubCounterStartsAtZeroOnEveryPath(t *testing.T) {
	m := NewMetrics()
	if n := seriesCount(t, m, "kubeagents_a2a_gateway_"+childResultsScrubbedName); n != len(metricsScrubPaths) {
		t.Fatalf("series at start: got %d, want one per path (%d)", n, len(metricsScrubPaths))
	}
}

// TestAWakeCountsOnlyTheFieldItCarries: the wake carries the result for a
// completed child and the reason for one that failed, was canceled or was
// rejected; a credential shape in the other field is scrubbed but not counted,
// since the parent never reads it.
func TestAWakeCountsOnlyTheFieldItCarries(t *testing.T) {
	planted := "see " + childTestToken
	for _, tc := range []struct {
		state          lib.TaskState
		result, reason string
		want           bool
	}{
		{lib.StateCompleted, "fleet is green", planted, false},
		{lib.StateCompleted, planted, "done", true},
		{lib.StateFailed, planted, "it broke", false},
		{lib.StateFailed, "partial", planted, true},
		{lib.StateCanceled, planted, "stopped", false},
		{lib.StateRejected, "x", planted, true},
	} {
		result, reason, _, scrubbed := wakeChildTexts(tc.state, tc.result, tc.reason, nil)
		if scrubbed != tc.want {
			t.Errorf("%s: scrubbed = %v, want %v", tc.state, scrubbed, tc.want)
		}
		if strings.Contains(result+reason, childTestToken) {
			t.Errorf("%s: a field kept the token", tc.state)
		}
	}
}

// TestWakeCarriesReasonAgreesWithWakeText: the field the scrub counts is the
// one wakeText puts in the wake, for every state a wake can carry.
func TestWakeCarriesReasonAgreesWithWakeText(t *testing.T) {
	for _, state := range []lib.TaskState{lib.StateCompleted, lib.StateFailed, lib.StateCanceled, lib.StateRejected, lib.StateInputRequired} {
		text := wakeText(state, "child-1", "", nil, "RESULTMARK", "REASONMARK", wakeAudience(0), false, false)
		carriesReason := strings.Contains(text, "REASONMARK") && !strings.Contains(text, "RESULTMARK")
		carriesResult := strings.Contains(text, "RESULTMARK") && !strings.Contains(text, "REASONMARK")
		if carriesReason == carriesResult {
			t.Fatalf("%s: wake carries neither or both: %q", state, text)
		}
		if got := wakeCarriesReason(state); got != carriesReason {
			t.Errorf("%s: wakeCarriesReason = %v, wakeText carries the reason = %v", state, got, carriesReason)
		}
	}
}

// TestAFanOutWakeCarriesEachChildsResultScrubbed: a session parent that
// delegated to a batch wakes once with every child's text, each scrubbed
// before its cut to the batch's share.
func TestAFanOutWakeCarriesEachChildsResultScrubbed(t *testing.T) {
	t.Parallel()
	r, spawn := startBatchRig(t, 2)
	f := fanOut(t, r, spawn, "discord:g1/t-fanout-scrub", platformTask("one"), platformTask("two"))
	completeTask(t, r.execFor(t, f.envs[0], targetPlatform), "the deploy log shows "+childTestToken)
	completeTask(t, r.execFor(t, f.envs[1], targetPlatform), "all green")
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	got := envText(t, r.awaitTask(t, spawn.calls()[1].Session))
	if strings.Contains(got, childTestToken) || !strings.Contains(got, answerscrub.Redacted) || !strings.Contains(got, "all green") {
		t.Fatalf("fan-out wake = %q, want the token masked and the other result whole", got)
	}
	if !loggedContaining(r, "child result scrubbed at the gateway", f.kids[0].ID, scrubPathFanOut)() {
		t.Fatalf("no scrub warning naming the child on the fan-out path:\n%s", r.logs.String())
	}
	if loggedContaining(r, "child result scrubbed at the gateway", f.kids[1].ID)() {
		t.Fatalf("a scrub warning for the clean child:\n%s", r.logs.String())
	}
	if r.g.metrics != nil {
		if n := counterValue(t, r.g.metrics.childResultsScrubbed.WithLabelValues(scrubPathFanOut)); n != 1 {
			t.Fatalf("child_results_scrubbed_total{path=fanout} = %v, want 1", n)
		}
	}
}

// TestTheRehydrationPrimerReplaysAChildsWordsScrubbed: a re-spawned parent's
// primer replays what a child it delegated to answered, and how a failed one
// ended, scrubbed before the primer's cut; the parent's own turns are not the
// child's words and are left as they are.
func TestTheRehydrationPrimerReplaysAChildsWordsScrubbed(t *testing.T) {
	t.Parallel()
	logs := &lockedBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewTextHandler(logs, nil)))
	r.logs = logs
	conv := "discord:g1/primer-scrub"
	r.adapter.inbox <- InboundMessage{
		Conversation: conv, Kind: "group", AuthorID: "1001",
		MessageID: "d-primer-scrub-1", Text: "check the deploy",
	}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishArtifact(ctx, lib.Artifact{
		Name:  lib.ArtifactResult,
		Parts: []lib.Part{{Kind: "text", Text: "the deploy log shows " + childTestToken}},
	}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	someone := TaskRequester{Backend: "discord", Subject: "someone-hash"}
	rec := &SessionRecord{
		Key: conv, ContextID: origin.ContextID, Addressee: "platform",
		Tasks: []TaskRef{
			{ID: origin.TaskID, Addressee: "platform", Role: taskRoleChild, Requester: &someone},
			{ID: "task-now", Addressee: "platform", Request: "and now?", Requester: &someone},
		},
	}
	var primer string
	waitFor(t, "the child's result on the stream", func() bool {
		primer, _, _, _ = r.g.buildRehydrationPrimer(ctx, rec, "task-now")
		return strings.Contains(primer, "which you delegated to, answered")
	})
	if strings.Contains(primer, childTestToken) || !strings.Contains(primer, answerscrub.Redacted) {
		t.Fatalf("primer = %q, want the child's token masked", primer)
	}
	if !loggedContaining(r, "child result scrubbed at the gateway", origin.TaskID, scrubPathPrimer)() {
		t.Fatalf("no scrub warning on the primer path:\n%s", r.logs.String())
	}
}

// TestAPrimedChildsFailureReasonIsScrubbed: a failed child's reason is
// scrubbed before primerTurnEndCap cuts it, so the cut can't split a token.
func TestAPrimedChildsFailureReasonIsScrubbed(t *testing.T) {
	g := &Gateway{log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	reason := strings.Repeat("x", primerTurnEndCap-10) + " " + childTestToken
	failed := &lib.Task{State: lib.StateFailed, FinalMessage: &lib.Message{Parts: []lib.Part{{Kind: "text", Text: reason}}}}
	got := primerTurnEndWith(failed, func(s string) string {
		return g.scrubPrimerText(s, primerTurnEndCap, TaskRef{ID: "c"}, lib.StateFailed)
	})
	if strings.Contains(got, "ghp_") {
		t.Fatalf("failure reason = %q, want no token fragment", got)
	}
	if plain := primerTurnEnd(failed); !strings.Contains(plain, "ghp_") {
		t.Fatalf("unscrubbed reason = %q: the test no longer puts a token fragment at the cut", plain)
	}
}

// TestAFanOutWakeScrubsAnEndAnOlderGatewayRecorded: an end a gateway from
// before the scrub recorded holds its text raw; the wake scrubs it again.
func TestAFanOutWakeScrubsAnEndAnOlderGatewayRecorded(t *testing.T) {
	kids := []TaskRef{
		{ID: "k1", BatchIndex: 0, Addressee: targetPlatform, BatchEnd: &BatchEnd{State: lib.StateCompleted, Text: "the deploy log shows " + childTestToken}},
		{ID: "k2", BatchIndex: 1, Addressee: targetPlatform, BatchEnd: &BatchEnd{State: lib.StateCompleted, Text: "all green"}},
	}
	got := batchWakeText("how is it?", kids, wakeAudience(0), false, false)
	if strings.Contains(got, childTestToken) || !strings.Contains(got, answerscrub.Redacted) || !strings.Contains(got, "all green") {
		t.Fatalf("wake = %q, want the raw end masked", got)
	}
}

// TestAFanOutChildsTokenAtItsShareEdgeIsMaskedWhole: the scrub runs before the
// cut to the batch's share, so a token the cut would split is masked whole.
func TestAFanOutChildsTokenAtItsShareEdgeIsMaskedWhole(t *testing.T) {
	t.Parallel()
	r, spawn := startBatchRig(t, 2)
	f := fanOut(t, r, spawn, "discord:g1/t-fanout-edge", platformTask("one"), platformTask("two"))
	edge := strings.Repeat("x", batchShare(2)-len(fmt.Sprintf(wakeBatchCutNote, 2))-12) + " " + childTestToken + strings.Repeat(" y", 64)
	completeTask(t, r.execFor(t, f.envs[0], targetPlatform), edge)
	completeTask(t, r.execFor(t, f.envs[1], targetPlatform), "all green")
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	got := envText(t, r.awaitTask(t, spawn.calls()[1].Session))
	if strings.Contains(got, "ghp_") {
		t.Fatalf("a token fragment at the share edge reached the wake: %q", got[max(0, len(got)-600):])
	}
}

// TestTheRehydrationPrimerReplaysAFailedChildsReasonScrubbed: a failed
// child's reason, as the primer replays it, is scrubbed.
func TestTheRehydrationPrimerReplaysAFailedChildsReasonScrubbed(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/primer-reason-scrub"
	r.adapter.inbox <- InboundMessage{
		Conversation: conv, Kind: "group", AuthorID: "1001",
		MessageID: "d-primer-reason-1", Text: "check the deploy",
	}
	origin := r.awaitTask(t, "platform")
	publishFinal(t, r, origin, "platform", lib.StateFailed, "reason: the log shows "+childTestToken)
	ctx := context.Background()
	someone := TaskRequester{Backend: "discord", Subject: "someone-hash"}
	rec := &SessionRecord{
		Key: conv, ContextID: origin.ContextID, Addressee: "platform",
		Tasks: []TaskRef{
			{ID: origin.TaskID, Addressee: "platform", Role: taskRoleChild, Requester: &someone},
			{ID: "task-now", Addressee: "platform", Request: "and now?", Requester: &someone},
		},
	}
	var primer string
	waitFor(t, "the child's end on the stream", func() bool {
		primer, _, _, _ = r.g.buildRehydrationPrimer(ctx, rec, "task-now")
		return strings.Contains(primer, "failed")
	})
	if strings.Contains(primer, childTestToken) || !strings.Contains(primer, answerscrub.Redacted) {
		t.Fatalf("primer = %q, want the failed child's reason masked", primer)
	}
}

// TestABracketGluedRunIsMaskedAtTheGateway: a token-shaped run glued onto a
// marker's "]" in a text no executor scrubbed is masked at the gateway, as
// the executors' own bracket step masks it.
func TestABracketGluedRunIsMaskedAtTheGateway(t *testing.T) {
	out, scrubbed := childResultText("token=v1.[REDACTED]a1B2c3D4e5")
	if !scrubbed || strings.Contains(out, "a1B2c3D4e5") {
		t.Fatalf("got %q, want the glued run masked", out)
	}
	if piece, changed := scrubWakePiece("token=v1.[REDACTED]a1B2c3D4e5"); !changed || strings.Contains(piece, "a1B2c3D4e5") {
		t.Fatalf("wake piece %q, want the glued run masked", piece)
	}
}

// TestAPrimedChildsLongAnswerKeepsItsTextAndItsCutMark: a clean answer longer
// than the primer's cap is cut there, every byte before the cut kept, and the
// cut marked with "…".
func TestAPrimedChildsLongAnswerKeepsItsTextAndItsCutMark(t *testing.T) {
	g := &Gateway{log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	text := strings.Repeat("all pods are healthy. ", 2000)
	got := g.scrubPrimerText(text, primerTaskResultCap, TaskRef{ID: "c"}, lib.StateCompleted)
	if want := text[:primerTaskResultCap-len("…")] + "…"; got != want {
		t.Fatalf("got %d bytes ending %q, want the first %d bytes and the mark", len(got), got[max(0, len(got)-20):], primerTaskResultCap-len("…"))
	}
}

// TestAPrimedChildsLongAnswerKeepsItsCleanOpeningPastAMaskBeyondTheCap: a
// mask the scrub makes past the primer's cap shortens the window, but takes
// nothing from the clean opening before the cap: the primer keeps that
// opening and its cut mark, never just the mark.
func TestAPrimedChildsLongAnswerKeepsItsCleanOpeningPastAMaskBeyondTheCap(t *testing.T) {
	g := &Gateway{log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	opening := strings.Repeat("all pods are healthy. ", 200)[:4000]
	var b strings.Builder
	b.WriteString(opening)
	for range 40 {
		b.WriteString("token: " + childTestJWT + "\n")
	}
	for b.Len() < 20<<10 {
		b.WriteString("checkout-gateway restarted once. ")
	}
	for _, c := range []struct {
		name string
		cap  int
	}{{"result", primerTaskResultCap}, {"reason", primerTurnEndCap}} {
		got := g.scrubPrimerText(b.String(), c.cap, TaskRef{ID: "c"}, lib.StateCompleted)
		if want := opening[:c.cap-len("…")] + "…"; got != want {
			t.Errorf("%s: got %d bytes %q..., want the first %d bytes of the opening and the mark", c.name, len(got), got[:min(len(got), 40)], c.cap-len("…"))
		}
	}
}

// windowEdgeHead lays out a window the scrub's edge cuts inside a credential:
// a clean opening up to maskAt, a run the fake scrub masks (maskLen bytes,
// before or past the cap), filler, then the head of a credential the
// edge splits, which a real scrub could not read whole and so leaves as it
// is. The head is long enough that the mask before the cap shifts its start
// under the cap. inside puts a mask in the middle of the head. The head is
// spelled HEAD so a test can find any byte of it.
func windowEdgeHead(capBytes, maskAt, maskLen int, inside bool) (text string, scrub func(string) string) {
	margin := childResultScrubMargin
	head := strings.Repeat("HEAD", 3000)
	if inside {
		head = head[:2000] + "MASKME" + head[2000:]
	}
	run := "MASKME" + strings.Repeat("M", maskLen-len("MASKME"))
	var b strings.Builder
	b.WriteString(strings.Repeat("o", maskAt))
	b.WriteString(run)
	for b.Len() < capBytes+margin-len(head) {
		b.WriteString("f")
	}
	b.WriteString(head)
	text = b.String() + strings.Repeat("HEAD", 50) // the credential goes on past the window
	scrub = func(s string) string {
		s = strings.Replace(s, run, "[REDACTED]", 1)
		return strings.ReplaceAll(s, "MASKME", "[REDACTED]")
	}
	return text, scrub
}

// TestASplitCredentialsHeadNeverComesInsideTheCap: the window's edge splits a
// credential, whose head the scrub leaves as it is. A mask before the cap
// shortens the text by more than the head is long, and the head must still
// not reach the cap, with or without a mask inside the head. With a mask past
// the cap the clean opening is kept whole.
func TestASplitCredentialsHeadNeverComesInsideTheCap(t *testing.T) {
	const capBytes = 2000
	for _, c := range []struct {
		name    string
		maskAt  int
		maskLen int
		inside  bool
	}{
		{"mask before the cap", 100, 6000, false},
		{"mask before the cap, a mask inside the head", 100, 6000, true},
		{"mask past the cap", 2100, 4200, false},
		{"mask past the cap, a mask inside the head", 2100, 4200, true},
	} {
		text, scrub := windowEdgeHead(capBytes, c.maskAt, c.maskLen, c.inside)
		out, _, cut := scrubWindowWith(text, capBytes, scrub)
		got := capWithNote(out, cut, capBytes, childResultCutNote)
		if strings.Contains(got, "HEAD") {
			t.Errorf("%s: a split credential's head reached the cap: ...%q", c.name, got[max(0, len(got)-60):])
		}
		if c.maskAt > capBytes && got != strings.Repeat("o", capBytes-len(childResultCutNote))+childResultCutNote {
			t.Errorf("%s: got %d bytes, want the clean opening up to the cap and the note", c.name, len(got))
		}
	}
}

// TestASmallMaskBeforeTheCapKeepsTheTextAfterIt: when the scrub changes
// something before the cap, the window still keeps all but its last margin
// bytes, so the text after a small mask is kept up to near the cap, not cut
// at the mask.
func TestASmallMaskBeforeTheCapKeepsTheTextAfterIt(t *testing.T) {
	const capBytes = 2000
	text := strings.Repeat("o", 100) + "MASKMEMASKME" + strings.Repeat("k", capBytes+childResultScrubMargin)
	scrub := func(s string) string { return strings.Replace(s, "MASKMEMASKME", "[REDACTED]", 1) }
	out, _, cut := scrubWindowWith(text, capBytes, scrub)
	got := capWithNote(out, cut, capBytes, childResultCutNote)
	if kept := strings.Count(got, "k"); kept < capBytes-200 {
		t.Fatalf("kept %d bytes of the text after the mask, want nearly all of it up to the cap (%d bytes)", kept, len(got))
	}
}

// TestAWindowCutFanOutEntryNamesTheBatchsCut: an entry the scrub's window cut
// ends in the batch's own cut note, for a result and for a question, even when
// the scrub shortened it below its share.
func TestAWindowCutFanOutEntryNamesTheBatchsCut(t *testing.T) {
	text := "-----BEGIN RSA PRIVATE KEY-----\n" + strings.Repeat("A", 64<<10)
	for _, question := range []bool{false, true} {
		out, _, cut := scrubWindow(text, batchShare(2))
		if !cut {
			t.Fatal("the window did not cut the text")
		}
		got := cutBatchText(out, 2, question, cut)
		note := fmt.Sprintf(wakeBatchCutNote, 2)
		if question {
			note = fmt.Sprintf(wakeBatchQuestionCutNote, 2)
		}
		if !strings.HasSuffix(got, note) || strings.Contains(got, wakeTruncatedNote) {
			t.Fatalf("question=%v: entry = %q, want it to end in the batch's note", question, got)
		}
	}
}

// TestTheScrubWarningNamesTheSameFieldsOnEveryRoute: the Warn names the child,
// its profile, the parent, the state and the route, whichever route logs it.
func TestTheScrubWarningNamesTheSameFieldsOnEveryRoute(t *testing.T) {
	for _, path := range metricsScrubPaths {
		var buf lockedBuffer
		g := &Gateway{log: slog.New(slog.NewTextHandler(&buf, nil))}
		g.noteChildScrubbed(path, TaskRef{ID: "kid", Addressee: "cluster"}, "mom", lib.StateCompleted)
		line := buf.String()
		for _, want := range []string{"child=kid", "profile=cluster", "parent=mom", "state=completed", "path=" + path} {
			if !strings.Contains(line, want) {
				t.Errorf("%s: warning %q lacks %q", path, line, want)
			}
		}
	}
}

// TestALongJWTTheCapSplitsIsMaskedOnEveryRoute: a JWT whose first parts run
// for kilobytes past a small cap is read whole by the window, so no head of it
// survives the primer's caps or a full fan-out's share.
func TestALongJWTTheCapSplitsIsMaskedOnEveryRoute(t *testing.T) {
	g := &Gateway{log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	token := "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9." + strings.Repeat("mHJ10bJLom4u", 500) + "." + strings.Repeat("Sg", 171)
	text := "failed: " + token
	for _, limit := range []int{primerTurnEndCap, primerTaskResultCap} {
		if got := g.scrubPrimerText(text, limit, TaskRef{ID: "c"}, lib.StateFailed); strings.Contains(got, "eyJhbGci") || strings.Contains(got, "mHJ10bJL") {
			t.Errorf("primer cap %d: a JWT head survived: %q", limit, got[:min(len(got), 80)])
		}
	}
	out, _, cut := scrubWindow(text, batchShare(lib.DelegateBatchMax))
	if got := cutBatchText(out, lib.DelegateBatchMax, false, cut); strings.Contains(got, "eyJhbGci") || strings.Contains(got, "mHJ10bJL") {
		t.Errorf("fan-out share: a JWT head survived: %q", got[:min(len(got), 80)])
	}
}

// TestAFanOutEntryReadsTheWakesWindowForALongJWT: a JWT whose payload runs
// past a fan-out entry's share by more than the margin is read whole by the
// window a single child's wake reads, so no head of it reaches the wake.
func TestAFanOutEntryReadsTheWakesWindowForALongJWT(t *testing.T) {
	t.Parallel()
	r, spawn := startBatchRig(t, 2)
	f := fanOut(t, r, spawn, "discord:g1/t-fanout-long-jwt", platformTask("one"), platformTask("two"))
	token := "eyJhbGciOiJSUzI1NiJ9." + strings.Repeat("Qk9EWWJvZHk", 30*1024/11) + ".SIGNATUREsignature0123"
	completeTask(t, r.execFor(t, f.envs[0], targetPlatform), "failed: "+token)
	completeTask(t, r.execFor(t, f.envs[1], targetPlatform), "all green")
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	got := envText(t, r.awaitTask(t, spawn.calls()[1].Session))
	if strings.Contains(got, "eyJhbGci") || strings.Contains(got, "Qk9EWWJv") {
		t.Fatalf("a JWT head reached the fan-out wake: %q", got[:min(len(got), 400)])
	}
}

// TestAWakeScrubsTheChildsEarlierTurns: an earlier turn's answer a wake
// carries is scrubbed and counted like the result.
func TestAWakeScrubsTheChildsEarlierTurns(t *testing.T) {
	result, _, turns, scrubbed := wakeChildTexts(lib.StateCompleted, "done", "", []string{"first answer: " + childTestToken})
	if !scrubbed || strings.Contains(turns[0], childTestToken) || !strings.Contains(turns[0], answerscrub.Redacted) || result != "done" {
		t.Fatalf("turns = %q scrubbed = %v, want the earlier turn masked and counted", turns, scrubbed)
	}
}
