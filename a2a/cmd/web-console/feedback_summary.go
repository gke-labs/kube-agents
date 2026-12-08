/*
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

// GET /api/feedback-summary: what "/feedback summary" is answered with in
// chat, for the page's own "/feedback summary" command. The text is
// lib/feedbacksummary's, the gateway's producer: the fenced block, or one of
// its two fixed notices when the PlatformAgent cannot be read or the block
// would name an identifier of the install. The console reads the same two
// inputs the gateway does, the PlatformAgent resource and the API server's
// /version, with the service account /api/environment reads through. It has
// no access to the gateway's session records, so it hands the render no task
// roll-up and the gateway tasks line reads unavailable, over the render's full
// window: the gateway's own window follows its session lifetime, which the
// console is not told.
//
// The answer is always 200: a notice is an answer, as it is in chat, and no
// error text reaches the page.

package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/feedbacksummary"
)

const (
	// The API server's version route, and the field of it the block prints.
	feedbackSummaryVersionPath = "/version"
	// What the log says when the PlatformAgent cannot be read because the
	// console has no way to ask: no service account, or no namespace.
	feedbackSummaryNoKubeReason      = "no service account token is mounted"
	feedbackSummaryNoNamespaceReason = envPodNamespace + " is not set"
)

// feedbackSummaryResponse is GET /api/feedback-summary's body.
type feedbackSummaryResponse struct {
	// Text is what the gateway would post in chat: the block with its code
	// fences, or a fixed notice.
	Text string `json:"text"`
	// Available is true when Text is the block, false when it is a notice.
	Available bool `json:"available"`
}

func (s *server) handleFeedbackSummary(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), environmentTimeout)
	defer cancel()
	writeJSON(w, http.StatusOK, s.feedbackSummary(ctx, time.Now()))
}

// feedbackSummary reads the two inputs and renders. The reads are live, not
// /api/environment's cached ones: the command is typed, not polled, and the
// block is dated.
func (s *server) feedbackSummary(ctx context.Context, now time.Time) feedbackSummaryResponse {
	cr, err := s.readPlatformAgent(ctx)
	if err != nil {
		log.Printf(logPrefix+"feedback summary unavailable: %v", err)
		return feedbackSummaryResponse{Text: feedbacksummary.UnavailableNotice}
	}
	var ver struct {
		GitVersion string `json:"gitVersion"`
	}
	if err := s.kube.get(ctx, feedbackSummaryVersionPath, &ver); err != nil {
		log.Printf(logPrefix+"feedback summary: server version unavailable: %v", err)
	}
	text, leaked := feedbacksummary.Answer(now, cr, ver.GitVersion, feedbacksummary.DefaultWindow, feedbacksummary.TaskRollup{}, false)
	if leaked > 0 {
		log.Printf(logPrefix+"feedback summary refused: the block named %d identifier(s) of the install", leaked)
		return feedbackSummaryResponse{Text: text}
	}
	return feedbackSummaryResponse{Text: text, Available: true}
}

// readPlatformAgent is the install's PlatformAgent resource as the API serves
// it, spec included: the audit reads the spec for the names the block must
// not carry.
func (s *server) readPlatformAgent(ctx context.Context) (map[string]any, error) {
	if s.kube == nil {
		return nil, errors.New(feedbackSummaryNoKubeReason)
	}
	if s.cfg.PodNamespace == "" {
		return nil, errors.New(feedbackSummaryNoNamespaceReason)
	}
	var cr map[string]any
	if err := s.kube.get(ctx, fmt.Sprintf(platformAgentsAPIPath, s.cfg.PodNamespace, s.cfg.PlatformAgentName), &cr); err != nil {
		return nil, err
	}
	return cr, nil
}
