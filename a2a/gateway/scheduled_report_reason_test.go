package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/slack-go/slack"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// platformText is text only a chat platform's answer carries: no reply and no
// reason token may hold it.
const platformText = "Workspace T0SECRETIVE says the bot was removed by U0ADMIN"

// timeoutError is a transport error as net/http returns one.
type timeoutError struct{}

func (timeoutError) Error() string   { return platformText }
func (timeoutError) Timeout() bool   { return true }
func (timeoutError) Temporary() bool { return true }

var _ net.Error = timeoutError{}

// errNotifyPoster fails every post with err.
type errNotifyPoster struct{ err error }

func (p errNotifyPoster) PostNotify(_, _, _ string) (string, string, error) { return "", "", p.err }

// TestScheduledPostReasonClassesEachFailure: each failure the gateway can
// tell apart by type or code maps to its fixed token, wrapped or bare, and
// an error it cannot class is other whatever its text says.
func TestScheduledPostReasonClassesEachFailure(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name string
		err  error
		want string
	}{
		{"slack: the bot is not in the channel", slack.SlackErrorResponse{Err: "not_in_channel"}, lib.ScheduleReportChannelRefused},
		{"slack: the channel is archived", slack.SlackErrorResponse{Err: "is_archived"}, lib.ScheduleReportChannelRefused},
		{"slack: the channel is not found", slack.SlackErrorResponse{Err: "channel_not_found"}, lib.ScheduleReportChannelRefused},
		{"slack: the token is invalid", slack.SlackErrorResponse{Err: "invalid_auth"}, lib.ScheduleReportCredentialRefused},
		{"slack: the token is revoked", slack.SlackErrorResponse{Err: "token_revoked"}, lib.ScheduleReportCredentialRefused},
		{"slack: the token lacks the scope", slack.SlackErrorResponse{Err: "missing_scope"}, lib.ScheduleReportCredentialRefused},
		{"slack: another error code", slack.SlackErrorResponse{Err: "msg_too_long"}, lib.ScheduleReportOther},
		{"slack: HTTP 401 says nothing of the token", slack.StatusCodeError{Code: http.StatusUnauthorized, Status: "401"}, lib.ScheduleReportOther},
		{"slack: rate limited", &slack.RateLimitedError{RetryAfter: time.Second}, lib.ScheduleReportRateLimited},
		{"slack: HTTP 429", slack.StatusCodeError{Code: http.StatusTooManyRequests, Status: "429"}, lib.ScheduleReportRateLimited},
		{"slack: HTTP 503", slack.StatusCodeError{Code: http.StatusServiceUnavailable, Status: "503"}, lib.ScheduleReportPlatformUnavailable},
		{"slack: HTTP 404 says nothing of the channel", slack.StatusCodeError{Code: http.StatusNotFound, Status: "404"}, lib.ScheduleReportOther},
		{"gchat: 401", &gchatAPIError{Status: http.StatusUnauthorized, Err: errors.New(platformText)}, lib.ScheduleReportCredentialRefused},
		{"gchat: 403", &gchatAPIError{Status: http.StatusForbidden, Err: errors.New(platformText)}, lib.ScheduleReportChannelRefused},
		{"gchat: 404", &gchatAPIError{Status: http.StatusNotFound, Err: errors.New(platformText)}, lib.ScheduleReportChannelRefused},
		{"gchat: 429", &gchatAPIError{Status: http.StatusTooManyRequests, Err: errors.New(platformText)}, lib.ScheduleReportRateLimited},
		{"gchat: 500", &gchatAPIError{Status: http.StatusInternalServerError, Err: errors.New(platformText)}, lib.ScheduleReportPlatformUnavailable},
		{"gchat: 400", &gchatAPIError{Status: http.StatusBadRequest, Err: errors.New(platformText)}, lib.ScheduleReportOther},
		{"teams: 401", &teamsUpstreamError{Status: http.StatusUnauthorized, Err: errors.New(platformText)}, lib.ScheduleReportCredentialRefused},
		{"teams: 403", &teamsUpstreamError{Status: http.StatusForbidden, Err: errors.New(platformText)}, lib.ScheduleReportChannelRefused},
		{"teams: 404", &teamsUpstreamError{Status: http.StatusNotFound, Err: errors.New(platformText)}, lib.ScheduleReportChannelRefused},
		{"teams: 429", &teamsUpstreamError{Status: http.StatusTooManyRequests, Err: errors.New(platformText)}, lib.ScheduleReportRateLimited},
		{"teams: 502", &teamsUpstreamError{Status: http.StatusBadGateway, Err: errors.New(platformText)}, lib.ScheduleReportPlatformUnavailable},
		{"the poster's transport timeout", &homePosterError{err: timeoutError{}}, lib.ScheduleReportPlatformUnavailable},
		{"the poster's dial that failed", &homePosterError{err: &net.OpError{Op: "dial", Err: errors.New("connection refused")}}, lib.ScheduleReportPlatformUnavailable},
		{"the poster's deadline", &homePosterError{err: context.DeadlineExceeded}, lib.ScheduleReportPlatformUnavailable},
		{"the poster's error of no class", &homePosterError{err: errors.New(platformText)}, lib.ScheduleReportOther},
		{"a deadline that is not the poster's", fmt.Errorf("the day's thread was not read in time: %w", context.DeadlineExceeded), lib.ScheduleReportOther},
		{"a transport error that is not the poster's", timeoutError{}, lib.ScheduleReportOther},
		{"a gateway-side error", errors.New("the thread claim is busy"), lib.ScheduleReportOther},
		{"the route's channel check", errHomeChannelRefused, lib.ScheduleReportChannelRefused},
		{"the route did not take it", errNotifyRouteUnavailable, lib.ScheduleReportRouteUnavailable},
		{"no answer in time", fmt.Errorf("%w: %w", errPostOutcomeUnknown, context.DeadlineExceeded), lib.ScheduleReportNoAnswer},
		{"text that names a class is not a class", errors.New("not_in_channel rate limited 503 timeout"), lib.ScheduleReportOther},
		{"a refusal with no cause", &homePostError{text: "not_in_channel"}, lib.ScheduleReportOther},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, err := range []error{tc.err, &homePostError{text: "post failed: " + tc.err.Error(), cause: tc.err}} {
				got := scheduledPostReason(err)
				if got != tc.want {
					t.Errorf("scheduledPostReason(%T) = %q, want %q", err, got, tc.want)
				}
				if !slices.Contains(lib.ScheduleReportReasons(), got) {
					t.Errorf("%q is not one of the fixed tokens", got)
				}
			}
		})
	}
}

// TestPostHomeReportKeepsTheFailuresType: a post through the notify route's
// worker answers with the route's text, as before, and still classes by the
// poster's own error; the route's own refusals class without a poster.
func TestPostHomeReportKeepsTheFailuresType(t *testing.T) {
	t.Parallel()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	armed := func(n *Notifier) *Notifier {
		n.jobs, n.done = make(chan notifyJob, notifyQueueDepth), make(chan struct{})
		go n.work()
		t.Cleanup(func() { close(n.jobs) })
		return n
	}
	mk := func(p notifyPoster, home string) *Notifier {
		n, err := NewGchatNotifier(p, home, nil)
		if err != nil {
			t.Fatal(err)
		}
		return n
	}

	_, err := armed(mk(errNotifyPoster{slack.SlackErrorResponse{Err: "is_archived"}}, testHome)).postHomeReport(ctx, testHome, "", "Two findings.", nil, "")
	if err == nil || err.Error() != "post failed: is_archived" || scheduledPostReason(err) != lib.ScheduleReportChannelRefused {
		t.Errorf("a refused channel: err = %v, reason %q", err, scheduledPostReason(err))
	}
	_, err = armed(mk(errNotifyPoster{&gchatAPIError{Status: http.StatusTooManyRequests, Err: errors.New("relay 502")}}, testHome)).postHomeReport(ctx, testHome, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportRateLimited {
		t.Errorf("a rate limit: err = %v, reason %q", err, got)
	}
	_, err = armed(mk(errNotifyPoster{timeoutError{}}, testHome)).postHomeReport(ctx, testHome, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportPlatformUnavailable {
		t.Errorf("a transport timeout from the poster: err = %v, reason %q", err, got)
	}
	_, err = armed(mk(errNotifyPoster{errors.New(platformText)}, testHome)).postHomeReport(ctx, testHome, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportOther {
		t.Errorf("an error of no class: err = %v, reason %q", err, got)
	}

	// The route's own refusals: not started, stopping, and its check of a
	// home the file named.
	_, err = mk(&fakeNotifyPoster{}, testHome).postHomeReport(ctx, testHome, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportRouteUnavailable {
		t.Errorf("a route not started: err = %v, reason %q", err, got)
	}
	stopping := mk(&fakeNotifyPoster{}, testHome)
	stopping.jobs, stopping.done = make(chan notifyJob, notifyQueueDepth), make(chan struct{})
	answered := make(chan error, 1)
	go func() {
		_, err := stopping.postHomeReport(ctx, testHome, "", "Two findings.", nil, "")
		answered <- err
	}()
	waitFor(t, "the queued post", func() bool { return len(stopping.jobs) == 1 })
	stopping.mu.Lock()
	stopping.stopping = true
	stopping.mu.Unlock()
	go stopping.work()
	t.Cleanup(func() { close(stopping.jobs) })
	if err := <-answered; err == nil || scheduledPostReason(err) != lib.ScheduleReportRouteUnavailable {
		t.Errorf("a stopping route: err = %v, reason %q", err, scheduledPostReason(err))
	}
	poster := &fakeNotifyPoster{}
	checked := armed(mk(poster, ""))
	checked.SetHomeVerifier(func(context.Context, string) (string, error) { return homeRefusedArchived, nil })
	_, err = checked.postHomeReport(ctx, testHome, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportChannelRefused || len(poster.all()) != 0 {
		t.Errorf("a home the check refused: err = %v, reason %q, posts %d", err, got, len(poster.all()))
	}
}

// TestATriggerStatusCarriesWhyAReportWasNotPosted: a run whose post the
// platform refused answers its status with post_failed and the reason's
// token; the record keeps the platform's text and the reply carries none of
// it.
func TestATriggerStatusCarriesWhyAReportWasNotPosted(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.scheduledRetry = 100 * time.Millisecond
	refusal := &homePostError{text: "post failed: " + platformText, cause: slack.SlackErrorResponse{Err: "not_in_channel"}}
	tr.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME", fail: func(int) bool { return true }, err: refusal})
	s := goodScheduleSubmit()
	taskID := runScheduled(t, tr, s, "Two findings.", nil)
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "a failed attempt", func(r *ScheduledReport) bool { return r.Attempts >= 1 })
	if rep.DeliveryReason != lib.ScheduleReportChannelRefused || !strings.Contains(rep.LastError, platformText) {
		t.Fatalf("record after a failed attempt = %+v, want the token beside the error text", rep)
	}
	rep = waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "post_failed", func(r *ScheduledReport) bool { return r.Status == scheduledPostFailed })
	if rep.DeliveryReason != lib.ScheduleReportChannelRefused || !strings.Contains(rep.LastError, platformText) {
		t.Fatalf("record = %+v, want the token beside the error text", rep)
	}
	var got lib.TriggerStatusReply
	waitFor(t, "the delivery in the status", func() bool {
		got = tr.status(t, s, taskID)
		return got.Delivery == scheduledPostFailed
	})
	if got.DeliveryReason != lib.ScheduleReportChannelRefused {
		t.Fatalf("status = %+v, want delivery reason %s", got, lib.ScheduleReportChannelRefused)
	}
	wire, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	for _, leak := range []string{platformText, "T0SECRETIVE", "not_in_channel", "post failed"} {
		if strings.Contains(string(wire), leak) {
			t.Errorf("the status reply %s carries the platform's text %q", wire, leak)
		}
	}
}

// TestATriggerStatusOfADeliveredReportCarriesNoReason: a report that was
// posted, and one posted on a retry after a failure, answer with no reason.
func TestATriggerStatusOfADeliveredReportCarriesNoReason(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	tr.g.scheduledRetry = 100 * time.Millisecond
	tr.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME", fail: func(call int) bool { return call == 1 },
		err: &slack.RateLimitedError{RetryAfter: time.Second}})
	s := goodScheduleSubmit()
	taskID := runScheduled(t, tr, s, "Two findings.", nil)
	rep := waitForScheduledReport(t, tr.rig, "compliance-audit", taskID, "posted", func(r *ScheduledReport) bool { return r.Status == scheduledPosted })
	if rep.Attempts != 2 || rep.DeliveryReason != "" || rep.LastError != "" {
		t.Fatalf("record = %+v, want posted on the second attempt with the failure cleared", rep)
	}
	var got lib.TriggerStatusReply
	waitFor(t, "the delivery in the status", func() bool {
		got = tr.status(t, s, taskID)
		return got.Delivery != ""
	})
	if got.Delivery != scheduledPosted || got.DeliveryReason != "" {
		t.Fatalf("status = %+v, want posted with no delivery reason", got)
	}
}

// TestAnUnknownPostRecordsWhy: a post with no answer in time is recorded
// no_answer, one left started outcome_lost, and each answers its status
// reader with that token.
func TestAnUnknownPostRecordsWhy(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	r.g.setHomeReporters(&fakeHomeReporter{home: "C0HOME", fail: func(int) bool { return true },
		err: fmt.Errorf("%w: %w", errPostOutcomeUnknown, context.DeadlineExceeded)})
	rec, ref, s := scheduledChatRun("task-00000000000000d1")
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Two findings.", terminalTry{redeliverable: true, delivery: 1}) {
		t.Fatal("handed back")
	}
	if status, reason, err := r.g.scheduledReportStatus(ctx, "compliance-audit", ref.ID); err != nil || status != scheduledPostUnknown || reason != lib.ScheduleReportNoAnswer {
		t.Fatalf("no answer: status = %q, reason = %q, %v", status, reason, err)
	}

	rec, ref, s = scheduledChatRun("task-00000000000000d2")
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	// A second attempt left started, after a first the platform refused:
	// the record's error text is the lost outcome's, not the first attempt's.
	if _, err := putScheduledReport(ctx, kv, scheduledReportKey("compliance-audit", ref.ID), ScheduledReport{
		JobKey: "compliance-audit", TaskID: ref.ID, Status: scheduledPosting, Text: "Two findings.",
		Attempts: 1, LastError: "post failed: not_in_channel", DeliveryReason: lib.ScheduleReportChannelRefused,
		PostStartedAt: time.Now().Add(-2 * scheduledPostTimeout),
	}, 0); err != nil {
		t.Fatal(err)
	}
	if r.g.deliverScheduledReport(ctx, rec, ref, ref.ID, s, "Two findings.", terminalTry{redeliverable: true, delivery: 2}) {
		t.Fatal("handed back")
	}
	if status, reason, err := r.g.scheduledReportStatus(ctx, "compliance-audit", ref.ID); err != nil || status != scheduledPostUnknown || reason != lib.ScheduleReportOutcomeLost {
		t.Fatalf("left started: status = %q, reason = %q, %v", status, reason, err)
	}
	if rep := readScheduledReport(t, r, "compliance-audit", ref.ID); rep.LastError != scheduledOutcomeLostNote {
		t.Fatalf("left started: lastError = %q beside %s, want %q", rep.LastError, rep.DeliveryReason, scheduledOutcomeLostNote)
	}
}

// TestARecordThatCannotBeWrittenRecordsWhy: a terminal given up on because
// its record could not be read or written leaves a record still posting as
// post_failed with record_unavailable, or, when a post had started, as
// post_unknown with outcome_lost; the status reply carries each token.
func TestARecordThatCannotBeWrittenRecordsWhy(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	kv, err := r.client.KV(ctx, lib.ScheduledReportsBucket)
	if err != nil {
		t.Fatal(err)
	}
	storeErr := errors.New("nats: timeout")
	for _, tc := range []struct {
		taskID                  string
		started                 time.Time
		status, reason, errText string
	}{
		{"task-00000000000000e1", time.Time{}, scheduledPostFailed, lib.ScheduleReportRecordUnavailable, storeErr.Error()},
		{"task-00000000000000e2", time.Now().Add(-time.Second), scheduledPostUnknown, lib.ScheduleReportOutcomeLost, scheduledOutcomeLostNote},
	} {
		key := scheduledReportKey("compliance-audit", tc.taskID)
		if _, err := putScheduledReport(ctx, kv, key, ScheduledReport{
			JobKey: "compliance-audit", TaskID: tc.taskID, Status: scheduledPosting, Text: "Two findings.", PostStartedAt: tc.started,
		}, 0); err != nil {
			t.Fatal(err)
		}
		// A try that can't go back: the give-up.
		if r.g.scheduledRecordFailed(r.g.scheduledStore(ctx), key, terminalTry{}, storeErr, nil, scheduledPosting, false) {
			t.Fatalf("%s: handed back", tc.taskID)
		}
		rep := readScheduledReport(t, r, "compliance-audit", tc.taskID)
		if rep.Status != tc.status || rep.DeliveryReason != tc.reason || rep.LastError != tc.errText || !rep.PostStartedAt.IsZero() {
			t.Fatalf("%s: record = %+v, want %s with %s and error %q", tc.taskID, rep, tc.status, tc.reason, tc.errText)
		}
		if status, reason, err := r.g.scheduledReportStatus(ctx, "compliance-audit", tc.taskID); err != nil || status != tc.status || reason != tc.reason {
			t.Fatalf("%s: status = %q, reason = %q, %v", tc.taskID, status, reason, err)
		}
	}
}

// TestAReportRecordsReplyReason: only a failed or unknown post answers with a
// reason; a record from before the field, or one holding anything but a
// fixed token, answers other, never what it holds.
func TestAReportRecordsReplyReason(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name string
		rec  ScheduledReport
		want string
	}{
		{"posted", ScheduledReport{Status: scheduledPosted}, ""},
		{"stored with no home", ScheduledReport{Status: scheduledStoredNoHome}, ""},
		{"local", ScheduledReport{Status: scheduledLocal}, ""},
		{"silent", ScheduledReport{Status: scheduledSilent}, ""},
		{"no delivery", ScheduledReport{Status: scheduledNoDelivery}, ""},
		{"still posting after a failed attempt", ScheduledReport{Status: scheduledPosting, LastError: platformText, DeliveryReason: lib.ScheduleReportRateLimited}, ""},
		{"failed", ScheduledReport{Status: scheduledPostFailed, LastError: platformText, DeliveryReason: lib.ScheduleReportRateLimited}, lib.ScheduleReportRateLimited},
		{"unknown", ScheduledReport{Status: scheduledPostUnknown, DeliveryReason: lib.ScheduleReportOutcomeLost}, lib.ScheduleReportOutcomeLost},
		{"failed, from before the field", ScheduledReport{Status: scheduledPostFailed, LastError: platformText}, lib.ScheduleReportOther},
		{"failed, holding text", ScheduledReport{Status: scheduledPostFailed, DeliveryReason: platformText}, lib.ScheduleReportOther},
	} {
		if got := tc.rec.replyReason(); got != tc.want {
			t.Errorf("%s: replyReason = %q, want %q", tc.name, got, tc.want)
		}
	}
}
