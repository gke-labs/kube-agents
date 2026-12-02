package proxyserver

import (
	"bufio"
	"bytes"
	"encoding/json"
	"log/slog"
	"net/http"
	"testing"
	"time"
)

// The audit message and the keys bench/kube_agents_bench/kube_proxy_audit.py reads from a
// record, as k8sapiproxy's audit.go names them (auditMessage and its auditKey constants,
// which that package's golden file holds to the sink).
const (
	testAuditMessage      = "k8s-api-proxy request"
	testAuditKeyOutcome   = "outcome"
	testAuditKeyVerb      = "verb"
	testAuditKeyResource  = "resource"
	testAuditKeyNamespace = "namespace"
	testAuditKeyUsername  = "caller_username"
	testAuditCaller       = "agent-a1"
)

// The logger the server builds for production is the one the audit sink writes through, so
// its handler decides what an audit record looks like in the container log. A request
// through a handler built on it has to leave exactly one audit record, as one JSON object
// on one line, with the message, a time and the keys the bench's reader matches on. A text
// handler here would pass every other test and leave that reader no record.
func TestProductionLoggerWritesEachAuditRecordAsOneJSONObject(t *testing.T) {
	clearProxyEnv(t)
	is := newTestJWTIssuer(t)
	up := newCountingUpstream(t)
	var logs bytes.Buffer
	h := buildTestHandler(t, parseTestFlags(t, is.jwtArgs(up.srv.URL)...), newLogger(&logs))

	if rec := getPods(h, is.sign(testAuditCaller, testJWTAudience, nil)); rec.Code != http.StatusOK {
		t.Fatalf("code = %d, want 200; body = %s", rec.Code, rec.Body.String())
	}

	var audits []map[string]any
	lines := bufio.NewScanner(&logs)
	for lines.Scan() {
		var record map[string]any
		if err := json.Unmarshal(lines.Bytes(), &record); err != nil {
			t.Fatalf("a log line is not one JSON object: %v: %s", err, lines.Text())
		}
		if record[slog.MessageKey] == testAuditMessage {
			audits = append(audits, record)
		}
	}
	if err := lines.Err(); err != nil {
		t.Fatal(err)
	}
	if len(audits) != 1 {
		t.Fatalf("%d audit records for one request, want 1", len(audits))
	}
	record := audits[0]
	stamp, _ := record[slog.TimeKey].(string)
	if _, err := time.Parse(time.RFC3339Nano, stamp); err != nil {
		t.Errorf("%s = %v, want an RFC 3339 time: %v", slog.TimeKey, record[slog.TimeKey], err)
	}
	for key, want := range map[string]string{
		testAuditKeyOutcome:   "forwarded",
		testAuditKeyVerb:      "list",
		testAuditKeyResource:  "pods",
		testAuditKeyNamespace: "default",
		testAuditKeyUsername:  testAuditCaller,
	} {
		if got := record[key]; got != want {
			t.Errorf("%s = %v, want %q", key, got, want)
		}
	}
}
