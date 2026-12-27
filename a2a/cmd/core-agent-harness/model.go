package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"iter"
	"os"
	"strconv"
	"time"

	adkmodel "google.golang.org/adk/v2/model"

	"github.com/go-steer/core-agent/v3/pkg/config"
	"github.com/go-steer/core-agent/v3/pkg/models"
	_ "github.com/go-steer/core-agent/v3/pkg/models/gemini"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// newModel builds the turn's model; tests replace it.
var newModel = buildModel

// placeholderKey stands in for the model credential: the Gemini client
// refuses an empty key, and the worker's gateway proxy, the only endpoint it
// reaches, drops it and authenticates the call itself.
const placeholderKey = "gateway-proxy-owns-the-key"

// buildModel is the turn's model: Gemini, at the base URL the adapter put in
// GOOGLE_GEMINI_BASE_URL (the loopback gateway proxy), with URL context and
// code execution always off and Google Search on only when the turn's
// policy grants web search, so every other tool the model can call is one
// the policy offers. Search runs server-side, not gated per call, as
// WebSearch does on Claude Code; it works only where the endpoint behind
// the proxy offers it. Under the install's model alias, which core-models'
// name rule drops search for, turnModel adds search where the route behind
// the alias offers it (websearch.go).
//
// The adapter strips every other model endpoint and credential from this
// process's environment (a2a/cmd/worker-adapter, startHarnessGateway).
func buildModel(ctx context.Context, name string, webSearch bool) (adkmodel.LLM, error) {
	cfg := config.DefaultConfig()
	cfg.Model.Provider = config.ProviderGemini
	cfg.Model.Name = name
	cfg.Model.APIKey = placeholderKey
	off, search := false, webSearch
	cfg.Model.BuiltinTools = &config.BuiltinToolsConfig{WebSearch: &search, URLContext: &off, CodeExecution: &off}
	p, err := models.Resolve(cfg)
	if err != nil {
		return nil, err
	}
	m, err := p.Model(ctx, name)
	if err != nil {
		return nil, err
	}
	return cutRetry{LLM: sideCallsWithoutBuiltins{m}, minCut: streamIdle(os.Getenv(streamIdleEnv))}, nil
}

// sideCallsWithoutBuiltins sends each side call, a one-shot request core-agent
// makes beside the turn's loop (the summarizer that compacts the history is
// the one a turn makes), with no server-side built-ins. core-agent sends a
// side call with no tools of its own, but the Gemini client adds Google
// Search to every request unless the call is marked; and core-agent's check
// that drops search for a model older than Gemini 3 applies only to a
// request with function declarations, so an unmarked side call would carry
// search on every model name. Since v3.3.0 core-agent marks its summarizer
// call itself (pkg/agent/compactor.go); this keeps any other side call it
// makes, now or later, marked too. The marker only takes tools away.
type sideCallsWithoutBuiltins struct{ adkmodel.LLM }

func (m sideCallsWithoutBuiltins) GenerateContent(ctx context.Context, req *adkmodel.LLMRequest, stream bool) iter.Seq2[*adkmodel.LLMResponse, error] {
	if models.SideCallName(ctx) != "" {
		ctx = models.WithoutBuiltins(ctx)
	}
	return m.LLM.GenerateContent(ctx, req, stream)
}

// WithoutBuiltins keeps core-agent's model-level unwrap reachable through
// the wrapper.
func (m sideCallsWithoutBuiltins) WithoutBuiltins() adkmodel.LLM {
	if wb, ok := m.LLM.(interface{ WithoutBuiltins() adkmodel.LLM }); ok {
		return sideCallsWithoutBuiltins{wb.WithoutBuiltins()}
	}
	return m
}

// streamIdleEnv is where the worker adapter puts its gateway proxy's idle
// bound, in milliseconds (a2a/cmd/worker-adapter, coreAgentStreamIdleEnv).
const streamIdleEnv = "GW_PROXY_STREAM_IDLE_MS"

// defaultStreamIdle is the proxy's default bound, for a harness started
// without streamIdleEnv.
const defaultStreamIdle = 120 * time.Second

// streamIdle is the bound streamIdleEnv states, or the default for an unset
// or unusable value.
func streamIdle(raw string) time.Duration {
	if ms, err := strconv.ParseInt(raw, 10, 64); err == nil && ms > 0 {
		return time.Duration(ms) * time.Millisecond
	}
	return defaultStreamIdle
}

// cutRetryBackoff is the pause before a cut call is sent again; a variable so
// tests need not wait it out.
var cutRetryBackoff = 2 * time.Second

// cutRetry sends a streamed model call once more when the worker's gateway
// proxy cut it for silence before it yielded anything (#9058). The proxy
// cuts an answer that sends nothing for its idle bound, and the harness reads
// the cut as an unexpected EOF; core-agent's own retry takes only a
// provider's rate-limit or overload status (and, since core-models v0.17.0, a
// stream cut after content, which it cannot send again once content was
// yielded), so the turn failed.
//
// The proxy breaks the connection the same way for an answer that carries an
// error or ends short (gatewayproxy_answercheck.go), and those must not be
// sent again: a deterministic error would repeat, and an in-stream rate limit
// would skip core-agent's retry budget. They arrive with the answer, before
// any idle bound, so only a cut at least minCut (the proxy's bound) after the
// call began is retried. A cut core-agent's retry already answered, a
// RetryError, is not retried again. A call that yielded
// nothing has handed the turn no text and no tool call, since a tool runs only
// from a call's final response, so sending the same request again repeats
// nothing. A call that yielded anything, or failed any other way, ends as it
// did; and there is one retry, not a loop, so a model that is silent every
// time still fails the turn, one idle bound later. Each retry writes one line
// to stderr (coreagentwire.ModelCutRetryLogPrefix), which the worker logs, and
// every attempt that ends in an error writes one more first, with what it had
// yielded (coreagentwire.ModelStreamErrorLogPrefix, streamTally): counts only.
type cutRetry struct {
	adkmodel.LLM
	minCut time.Duration
}

func (m cutRetry) GenerateContent(ctx context.Context, req *adkmodel.LLMRequest, stream bool) iter.Seq2[*adkmodel.LLMResponse, error] {
	if !stream {
		return m.LLM.GenerateContent(ctx, req, stream)
	}
	return func(yield func(*adkmodel.LLMResponse, error) bool) {
		start := time.Now()
		yielded := false
		var cut error
		tally := streamTally{start: start}
		for resp, err := range m.LLM.GenerateContent(ctx, req, stream) {
			if err != nil && ctx.Err() == nil {
				tally.logError()
			}
			if err != nil && !yielded && m.idleCut(err, time.Since(start)) && ctx.Err() == nil {
				cut = err
				break
			}
			yielded = true
			tally.see(resp)
			if !yield(resp, err) {
				return
			}
		}
		if cut == nil {
			return
		}
		fmt.Fprintf(refusalLog, "%s%d ms; retrying once\n", coreagentwire.ModelCutRetryLogPrefix, time.Since(start).Milliseconds())
		t := time.NewTimer(cutRetryBackoff)
		select {
		case <-ctx.Done():
			t.Stop()
			yield(nil, cut)
			return
		case <-t.C:
		}
		retry := streamTally{start: time.Now()}
		for resp, err := range m.LLM.GenerateContent(ctx, req, stream) {
			if err != nil && ctx.Err() == nil {
				retry.logError()
			}
			retry.see(resp)
			if !yield(resp, err) {
				return
			}
		}
	}
}

// streamTally counts what one attempt at a streamed model call yielded, for
// the line it writes if the attempt ends in an error (#9504): bytes of
// visible text and of thought, whether a function-call part began, when the
// last piece came, and the last finish reason a chunk carried. A finish
// reason before the error says the model had finished and only the stream's
// end went missing. Counts and an enum only, never the text.
type streamTally struct {
	start, last   time.Time
	text, thought int
	functionCall  bool
	finish        string
}

func (t *streamTally) see(resp *adkmodel.LLMResponse) {
	if resp == nil {
		return
	}
	t.last = time.Now()
	if resp.FinishReason != "" {
		t.finish = string(resp.FinishReason)
	}
	if resp.Content == nil {
		return
	}
	for _, p := range resp.Content.Parts {
		if p == nil {
			continue
		}
		if p.FunctionCall != nil {
			t.functionCall = true
		}
		if p.Text != "" {
			if p.Thought {
				t.thought += len(p.Text)
			} else {
				t.text += len(p.Text)
			}
		}
	}
}

func (t *streamTally) logError() {
	since := t.start
	if !t.last.IsZero() {
		since = t.last
	}
	fmt.Fprintf(refusalLog, "%s%d ms; text %d B, thought %d B, function call %t, silent %d ms, finish %s\n",
		coreagentwire.ModelStreamErrorLogPrefix, time.Since(t.start).Milliseconds(),
		t.text, t.thought, t.functionCall, time.Since(since).Milliseconds(), finishWord(t.finish))
}

// finishWord is a finish reason as the stream-error line spells it: the enum
// as Gemini names it, "none" for no finish reason, and "other" for anything
// that isn't an upper-case enum word, so the line keeps its fixed shape.
func finishWord(reason string) string {
	if reason == "" {
		return "none"
	}
	if len(reason) > 40 {
		return "other"
	}
	for _, r := range reason {
		if (r < 'A' || r > 'Z') && r != '_' {
			return "other"
		}
	}
	return reason
}

// idleCut reports whether err, after elapsed, is the proxy's idle cut: an
// unexpected EOF no sooner than the idle bound, which core-agent's own retry
// did not touch.
func (m cutRetry) idleCut(err error, elapsed time.Duration) bool {
	var retried *models.RetryError
	return errors.Is(err, io.ErrUnexpectedEOF) && !errors.As(err, &retried) && elapsed >= m.minCut
}

// WithoutBuiltins keeps core-agent's model-level unwrap reachable through
// the wrapper.
func (m cutRetry) WithoutBuiltins() adkmodel.LLM {
	if wb, ok := m.LLM.(interface{ WithoutBuiltins() adkmodel.LLM }); ok {
		return cutRetry{LLM: wb.WithoutBuiltins(), minCut: m.minCut}
	}
	return m
}
