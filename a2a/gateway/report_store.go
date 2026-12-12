package gateway

// A scheduled run's report from the fleet-audit report store (#5618, design
// scheduling-on-profiles.md §4 and §1 item 4).
//
// A builtin audit's run ends with `audit_report.py finish` writing an
// envelope to the install's report store, and the envelope carries the
// chat-ready report: {"schema": "kube-agents.report/v1", "card":
// <kube-agents.chat/v1>, "text": ..., "silent": bool}. The relay reads it
// through the credential broker's a2a-reports role (GET .../publish/latest,
// the broker resolving `publish` to the install's publish key), and posts
// it in place of the run's trailing message. Anything short of a report
// this run wrote (no store, 404, a refusal, a timeout, another audit's or an
// earlier run's envelope, a malformed one) falls back to the trailing
// message, as before the store.
//
// Which report a conversation sees is decided here, not by the broker: the
// role reads any audit's report on the publish key. The audit id is the
// run's own trigger stream, recorded on its task entry at submit from the
// operator's validated submission, never chat input, and only a builtin
// trigger reads (no user schedule writes the store).

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// reportStoreSchema is the report object's schema in the envelope.
	reportStoreSchema = "kube-agents.report/v1"
	// reportStorePublishKey is the store-key segment the broker resolves to
	// the install's publish key for the a2a-reports role alone. Every real
	// key holds %2F; this one doesn't, so it can't name a repository.
	reportStorePublishKey = "publish"
	// reportStoreRoute and reportStoreLatest bracket the broker's read of a
	// stream's newest report: <base>/v1/audit-reports/<audit id>/<key>/latest.
	reportStoreRoute  = "/v1/audit-reports/"
	reportStoreLatest = "/latest"
	// reportStoreTimeout bounds the read, out of the post's own budget.
	reportStoreTimeout = 3 * time.Second
	// reportStoreBodyMax is the store listener's own envelope cap.
	reportStoreBodyMax = 1 << 20
	// reportStoreTokenMax bounds the projected token read.
	reportStoreTokenMax = 16 << 10
	// reportStoreCardMax bounds the card kept on the run's record; a larger
	// one is dropped and the text posts alone.
	reportStoreCardMax = 32 << 10
	// reportStoreWriterHeader carries the broker's writer stamp on GET
	// latest and runs/{ts}; reportStoreWriterSchedule prefixes a builtin
	// schedule run's: builtin-schedule:<audit id>:<task id>.
	reportStoreWriterHeader   = "X-Report-Writer"
	reportStoreWriterSchedule = "builtin-schedule:"
	// reportStoreCanarySuffix ends a canary schedule's name, and so its
	// stream: the operator's builtinCanarySuffix
	// (k8s-operator/internal/controller/platformagent_builtin_schedules.go).
	// A canary of audit A runs on stream A-canary and its envelope keeps
	// audit_id A, with shadow and shadow_stream naming the stream.
	reportStoreCanarySuffix = "-canary"
	// reportStoreDryRunParameter is the task parameter every canary row
	// carries, set to "true": the operator's builtinDryRunParameter.
	reportStoreDryRunParameter = "dry_run"
)

// storedReport is the report a run wrote to the store.
type storedReport struct {
	Text   string
	Card   json.RawMessage
	Silent bool
}

// reportStoreReader reads the newest report of an audit stream; nil
// reads nothing.
type reportStoreReader interface {
	latest(ctx context.Context, auditID string) (*reportEnvelope, error)
}

// reportEnvelope is the part of a stored envelope the relay reads.
type reportEnvelope struct {
	AuditID    string `json:"audit_id"`
	FinishedAt string `json:"finished_at"`
	// Shadow and ShadowStream are a canary's shadow publish (audit_report.py
	// report_envelope): audit_id stays the audit, and shadow_stream names
	// the canary's own stream. They are the body's word, so they only let
	// envelopeNotTheRuns match a canary's stream that the schedule watch
	// shows is a built-in dry-run canary of that audit.
	Shadow       bool   `json:"shadow,omitempty"`
	ShadowStream string `json:"shadow_stream,omitempty"`
	// Writer is the broker's stamp of who wrote the envelope, from the
	// X-Report-Writer response header, not the body: the broker sets it on
	// each write from the caller it verified (builtin-schedule:<audit
	// id>:<task id> for a builtin schedule's run, shell for the platform
	// shell) and strips any a client sends, and the store keeps it beside
	// the envelope. It ties an envelope to one run. The body's `scheduled`
	// (finish --scheduled) is the model's word and not read.
	Writer string `json:"-"`
	Report *struct {
		Schema string          `json:"schema"`
		Card   json.RawMessage `json:"card,omitempty"`
		Text   string          `json:"text"`
		Silent bool            `json:"silent,omitempty"`
	} `json:"report,omitempty"`
}

// errReportStoreMissing is the store's 404: no report for the stream.
var errReportStoreMissing = errors.New("no stored report")

// brokerReportStore reads through the credential broker, presenting the
// gateway's a2a-reports token, re-read per call (it rotates hourly).
type brokerReportStore struct {
	base      string
	tokenFile string
	client    *http.Client
}

// newBrokerReportStore is the reader for base and tokenFile, nil when
// either is unset (an install without the role reads nothing).
func newBrokerReportStore(base, tokenFile string) reportStoreReader {
	base, tokenFile = strings.TrimRight(strings.TrimSpace(base), "/"), strings.TrimSpace(tokenFile)
	if base == "" || tokenFile == "" {
		return nil
	}
	// A relay client, as the gateway's other broker calls are: no proxy
	// variables (newRelayHTTPClient). A redirect is an answer, not
	// followed: the token goes to the broker's URL and nowhere else.
	client := newRelayHTTPClient(reportStoreTimeout)
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return brokerReportStore{base: base, tokenFile: tokenFile, client: client}
}

func (s brokerReportStore) latest(ctx context.Context, auditID string) (*reportEnvelope, error) {
	token, err := readReportStoreToken(s.tokenFile)
	if err != nil {
		return nil, err
	}
	u := s.base + reportStoreRoute + url.PathEscape(auditID) + "/" + reportStorePublishKey + reportStoreLatest
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/json")
	resp, err := s.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return nil, errReportStoreMissing
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("report store answered %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, reportStoreBodyMax+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > reportStoreBodyMax {
		return nil, errors.New("report store envelope over its cap")
	}
	var env reportEnvelope
	if err := json.Unmarshal(raw, &env); err != nil {
		return nil, fmt.Errorf("report store envelope: %w", err)
	}
	env.Writer = resp.Header.Get(reportStoreWriterHeader)
	return &env, nil
}

func readReportStoreToken(path string) (string, error) {
	f, err := os.Open(path) // #nosec G304 -- the operator-projected a2a-reports token (A2A_REPORT_STORE_TOKEN_FILE), not task data
	if err != nil {
		return "", err
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, reportStoreTokenMax))
	if err != nil {
		return "", err
	}
	token := string(bytes.TrimSpace(raw))
	if token == "" {
		return "", errors.New("empty a2a-reports token")
	}
	return token, nil
}

// storedReportFor is ref's run's report from the store, or nil to fall back
// to the trailing message. Only a builtin schedule's run reads, by its own
// stream, and only an envelope the broker stamped as this run's task's is
// its report (envelopeNotTheRuns), and only one that carries a usable chat
// report (envelopeReportUnusable) is posted from the store.
//
// miss says why the store holds nothing this run wrote: no envelope at
// all, or an envelope that is not the run's (envelopeNotTheRuns), fixed
// words only. It is "" whenever the run's own envelope is there, chat
// report or not, and when nothing is known: a run that reads no store, or
// a read that failed. The run's job is its envelope; the chat report in it
// is optional (audit_report.py writes the envelope without one when it
// can't render the text), so an envelope stamped as this run's with no
// usable report falls back to the result text and is never a miss. A
// failed read is not an absence either, so the caller never fails a run on
// one (scheduledCauseNoStoredReport).
func (g *Gateway) storedReportFor(ctx context.Context, ref TaskRef, logArgs []any) (report *storedReport, miss string) {
	if g.reportStore == nil || ref.TriggerOrigin != lib.TriggerOriginBuiltin || ref.TriggerStream == "" {
		return nil, ""
	}
	ctx, cancel := context.WithTimeout(ctx, reportStoreTimeout)
	defer cancel()
	env, err := g.reportStore.latest(ctx, ref.TriggerStream)
	switch {
	case errors.Is(err, errReportStoreMissing):
		g.log.Info("scheduled report: none in the store; posting the run's result", logArgs...)
		return nil, reportStoreNoneMiss
	case err != nil:
		g.log.Warn("scheduled report: store read failed; posting the run's result", append(logArgs, "err", err)...)
		return nil, ""
	}
	if why := g.envelopeNotTheRuns(env, ref); why != "" {
		g.log.Info("scheduled report: stored report is not this run's; posting the run's result", append(logArgs, "why", why)...)
		if strings.HasSuffix(why, shadowNoScheduleWatch) {
			// The gateway can't tell whether a shadow envelope is this
			// canary's without a synced watch: not known absent.
			return nil, ""
		}
		return nil, why
	}
	if why := envelopeReportUnusable(env); why != "" {
		// The run stored its envelope; only the chat report in it is
		// missing or empty. Not a miss.
		g.log.Info("scheduled report: the run's stored envelope has no usable chat report; posting the run's result", append(logArgs, "why", why)...)
		return nil, ""
	}
	out := &storedReport{Text: env.Report.Text, Silent: env.Report.Silent}
	if out.Silent && strings.TrimSpace(out.Text) == "" {
		out.Text = scheduledSilentMarker
	}
	if card := env.Report.Card; len(card) > 0 && !bytes.Equal(bytes.TrimSpace(card), []byte("null")) {
		if len(card) <= reportStoreCardMax {
			out.Card = card
		} else {
			g.log.Warn("scheduled report: stored card over its cap; posting the text", append(logArgs, "bytes", len(card))...)
		}
	}
	return out, ""
}

// shadowNoScheduleWatch is shadowCanaryMismatch's refusal when no synced
// schedule watch can check a canary: a refusal for want of knowing, which
// storedReportFor never reports as a miss.
const shadowNoScheduleWatch = "a shadow envelope with no schedule watch to check its canary"

// reportStoreNoneMiss is storedReportFor's miss when the store holds no
// envelope at all for the run's stream.
const reportStoreNoneMiss = "none in the store"

// envelopeMismatch says why env is not ref's run's report, "" when it is:
// it must be this audit's, and stamped by the broker as written by this
// run's own task. latest may still be an earlier run's when this one's
// store write failed, and an on-demand run of the same audit (the shell, or
// another task) writes the same stream.
//
// A shadow canary's envelope names its audit, not its stream
// (shadowCanaryMismatch): it is read from the canary's own stream, as every
// envelope is read from the run's, and the broker's writer stamp below
// still ties it to this run's task.
// It is both checks together, the reason a store read posts the result text.
func (g *Gateway) envelopeMismatch(env *reportEnvelope, ref TaskRef) string {
	if why := g.envelopeNotTheRuns(env, ref); why != "" {
		return why
	}
	return envelopeReportUnusable(env)
}

// envelopeNotTheRuns says why env was not written by ref's run, "" when it
// was: it must be this audit's (or this canary's, shadowCanaryMismatch) and
// carry the broker's stamp for this run's task.
func (g *Gateway) envelopeNotTheRuns(env *reportEnvelope, ref TaskRef) string {
	if env.AuditID != ref.TriggerStream {
		if !env.Shadow {
			return "another audit's envelope"
		}
		if why := g.shadowCanaryMismatch(env, ref); why != "" {
			return "another audit's envelope: " + why
		}
	}
	if !strings.HasPrefix(env.Writer, reportStoreWriterSchedule) {
		return "not written by a builtin schedule's run"
	}
	if ref.ID == "" || env.Writer != reportStoreWriterSchedule+ref.TriggerStream+":"+ref.ID {
		return "another run's envelope"
	}
	return ""
}

// envelopeReportUnusable says why the run's own envelope env carries no
// chat report to post, "" when it does.
func envelopeReportUnusable(env *reportEnvelope) string {
	if env.Report == nil || env.Report.Schema != reportStoreSchema {
		return "no " + reportStoreSchema + " report"
	}
	if strings.TrimSpace(env.Report.Text) == "" && !env.Report.Silent {
		return "an empty report"
	}
	return ""
}

// shadowCanaryMismatch says why env, a shadow envelope whose audit_id is not
// ref's stream, is not a shadow canary's of that audit, "" when it is: its
// shadow_stream is ref's stream, that stream is the audit's name with the
// canary suffix, and the install holds a built-in AgentSchedule of that name
// with dry_run "true" (the operator renders canary rows, and only it may
// mark one built-in). A gateway whose schedule watch isn't armed, or hasn't
// synced, can't tell, and refuses.
func (g *Gateway) shadowCanaryMismatch(env *reportEnvelope, ref TaskRef) string {
	if env.ShadowStream != ref.TriggerStream {
		return "a shadow envelope of another stream"
	}
	if env.AuditID == "" || ref.TriggerStream != env.AuditID+reportStoreCanarySuffix {
		return "a shadow envelope whose stream is not its audit's canary"
	}
	if g.schedules == nil || !g.schedules.synced() {
		return shadowNoScheduleWatch
	}
	sched, ok := g.schedules.get(ref.TriggerStream)
	if !ok {
		return "a shadow envelope with no AgentSchedule " + ref.TriggerStream
	}
	if !sched.Builtin {
		return "a shadow envelope whose AgentSchedule is not a built-in"
	}
	if sched.Parameters[reportStoreDryRunParameter] != "true" {
		return "a shadow envelope whose AgentSchedule is not a dry run"
	}
	return ""
}
