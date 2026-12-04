package main

import (
	"errors"
	"fmt"
	"sync/atomic"

	"google.golang.org/adk/v2/agent"
	adkmodel "google.golang.org/adk/v2/model"
	"google.golang.org/adk/v2/plugin"
)

// turnCapPluginName names the plugin that caps a turn's model calls.
const turnCapPluginName = "kube-agents-turn-cap"

// errMaxTurns is the error the turn cap refuses a model call with, which
// ends the turn's run; finish reports it as coreagentwire.ReasonMaxTurns.
var errMaxTurns = errors.New("the turn used its model calls")

// turnCapPlugin refuses the model call past max: a turn may make max calls
// to the model, the turn budget Claude Code's --max-turns set for the same
// worker before core-agent. Every call the agent loop makes passes it, each
// model call after a tool result included; core-agent's history compaction
// before the turn doesn't, since it calls the model outside the loop.
func turnCapPlugin(max int) (*plugin.Plugin, error) {
	var calls atomic.Int64
	return plugin.New(plugin.Config{
		Name: turnCapPluginName,
		BeforeModelCallback: func(agent.Context, *adkmodel.LLMRequest) (*adkmodel.LLMResponse, error) {
			if calls.Add(1) > int64(max) {
				return nil, fmt.Errorf("%w (%d)", errMaxTurns, max)
			}
			return nil, nil
		},
	})
}
