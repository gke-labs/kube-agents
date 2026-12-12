package main

import (
	"errors"
	"fmt"
	"strings"
	"sync/atomic"
	"time"

	"google.golang.org/adk/v2/agent"
	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/adk/v2/plugin"
	"google.golang.org/genai"
)

// turnCapPluginName names the plugin that caps a turn's model calls and emits
// a single late budget notice near the turn or wall-clock limit.
const turnCapPluginName = "kube-agents-turn-cap"

// errMaxTurns is the error the turn cap refuses a model call with, which
// ends the turn's run; finish reports it as coreagentwire.ReasonMaxTurns.
var errMaxTurns = errors.New("the turn used its model calls")

// lateNoticeMinMaxTurns is the minimum turn cap at which the 80% late wrap-up
// notice fires; smaller caps (such as single-shot helpers) do not benefit from
// mid-turn pacing notices.
const lateNoticeMinMaxTurns = 10

// budgetNow is the clock used for elapsed-time checks; tests replace it.
var budgetNow = time.Now

// budgetInstruction returns one concise system-instruction line stating the
// turn's real hard limits when either maxTurns or deadlineSeconds is set, or
// "" when neither is advertised.
func budgetInstruction(maxTurns, deadlineSeconds int) string {
	var parts []string
	if maxTurns > 0 {
		parts = append(parts, fmt.Sprintf("at most %d model calls", maxTurns))
	}
	if deadlineSeconds > 0 {
		parts = append(parts, fmt.Sprintf("%d seconds wall-clock time", deadlineSeconds))
	}
	if len(parts) == 0 {
		return ""
	}
	return "Turn budget: " + strings.Join(parts, " and ") + ". Pace parallel tool reads accordingly and finish with a grounded answer before the limit."
}

// turnCapPlugin enforces max (when > 0) and appends a single late wrap-up
// notice to the model's system instruction once either 80% of max model calls
// (for max >= lateNoticeMinMaxTurns) or 80% of deadline (when > 0) is reached.
func turnCapPlugin(max int, deadline time.Duration) (*plugin.Plugin, error) {
	var calls atomic.Int64
	var warned atomic.Bool
	start := budgetNow()
	return plugin.New(plugin.Config{
		Name: turnCapPluginName,
		BeforeModelCallback: func(_ agent.Context, req *adkmodel.LLMRequest) (*adkmodel.LLMResponse, error) {
			n := calls.Add(1)
			if max > 0 && n > int64(max) {
				return nil, fmt.Errorf("%w (%d)", errMaxTurns, max)
			}
			if req == nil || warned.Load() {
				return nil, nil
			}
			turnNear := max >= lateNoticeMinMaxTurns && n >= int64(max*4/5)
			elapsed := budgetNow().Sub(start)
			timeNear := deadline > 0 && elapsed >= deadline*4/5
			if (turnNear || timeNear) && warned.CompareAndSwap(false, true) {
				appendLateBudgetNotice(req, n, max, elapsed, deadline)
			}
			return nil, nil
		},
	})
}

func appendLateBudgetNotice(req *adkmodel.LLMRequest, call int64, max int, elapsed, deadline time.Duration) {
	var details []string
	if max > 0 {
		remaining := int64(max) - call + 1
		if remaining < 0 {
			remaining = 0
		}
		details = append(details, fmt.Sprintf("model call %d of %d (%d left including this call)", call, max, remaining))
	}
	if deadline > 0 {
		left := deadline - elapsed
		if left < 0 {
			left = 0
		}
		details = append(details, fmt.Sprintf("%d seconds elapsed of %d seconds (%d seconds remaining)", int(elapsed.Seconds()), int(deadline.Seconds()), int(left.Seconds())))
	}
	notice := "Budget notice: approaching turn limit (" + strings.Join(details, "; ") + "). Wrap up remaining checks and deliver your grounded answer now."
	if req.Config == nil {
		req.Config = &genai.GenerateContentConfig{}
	}
	if req.Config.SystemInstruction == nil {
		req.Config.SystemInstruction = genai.NewContentFromText(notice, genai.RoleUser)
		return
	}
	cp := *req.Config.SystemInstruction
	cp.Parts = append(append([]*genai.Part(nil), cp.Parts...), genai.NewPartFromText(notice))
	req.Config.SystemInstruction = &cp
}
