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

package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"sync"
	"testing"
)

// replicaMetrics is a trimmed LiteLLM /metrics body with two series per
// counter, the _created series the parser must skip, and a label value that
// holds a space and a brace.
func replicaMetrics(scale int) string {
	return fmt.Sprintf(`# HELP litellm_input_tokens_metric_total Total number of input tokens from LLM requests
# TYPE litellm_input_tokens_metric_total counter
litellm_input_tokens_metric_total{model="gemini-3.5-flash",team="a b}"} %d.0
litellm_input_tokens_metric_total{model="hermes-agent"} %d.0
litellm_input_tokens_metric_created{model="gemini-3.5-flash"} 1.7e+09
litellm_output_tokens_metric_total{model="gemini-3.5-flash"} %d.0
litellm_total_tokens_metric_total{model="gemini-3.5-flash"} %d.0
litellm_spend_metric_total{model="gemini-3.5-flash"} %d.25
litellm_spend_metric_created{model="gemini-3.5-flash"} 1.7e+09
litellm_requests_metric_total{model="gemini-3.5-flash"} 999.0
`, 100*scale, 50*scale, 30*scale, 180*scale, scale)
}

type fakeResolver struct {
	addrs []string
	err   error
	mu    sync.Mutex
	calls int
}

func (r *fakeResolver) LookupHost(_ context.Context, _ string) ([]string, error) {
	r.mu.Lock()
	r.calls++
	r.mu.Unlock()
	return r.addrs, r.err
}

func insightsServer(cfg config, resolver hostResolver, bodies map[string]string, failures map[string]error) *server {
	s := newServer(cfg)
	s.resolver = resolver
	s.fetchMetrics = func(_ context.Context, addr string) ([]byte, error) {
		if err := failures[addr]; err != nil {
			return nil, err
		}
		return []byte(bodies[addr]), nil
	}
	return s
}

func insightsReq() *http.Request {
	return httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/insights", nil)
}

func TestSumMetricsSkipsCreatedAndOtherSeries(t *testing.T) {
	got, _, err := sumMetricsByClass(strings.NewReader(replicaMetrics(1)))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]float64{metricInputTokens: 150, metricOutputTokens: 30, metricTotalTokens: 180, metricSpendUSD: 1.25}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %v, want %v", k, got[k], v)
		}
	}
	if len(got) != len(want) {
		t.Errorf("kept series %v, want only the usage counters", got)
	}
	if _, _, err := sumMetricsByClass(strings.NewReader("litellm_spend_metric_total{} abc\n")); err == nil || !strings.Contains(err.Error(), "has a value that is not a number") {
		t.Errorf("a garbled value gave %v, want 'has a value that is not a number'", err)
	}
}

// classMetrics is one replica's exposition with the caller class on every
// series the way LiteLLM writes it, plus the label shapes the split has to
// survive: a class after a value holding braces, commas and escaped quotes, an
// empty class, LiteLLM's "None" for an unset one, no class, and no label block.
func classMetrics(scale int) string {
	return fmt.Sprintf(`litellm_spend_metric_total{api_key_alias="agent",model="m",team="agent",user="None"} %d.5
litellm_total_tokens_metric_total{api_key_alias="agent",model="m",team="agent"} %d
litellm_input_tokens_metric_total{team="agent"} %d
litellm_output_tokens_metric_total{team="agent"} %d
litellm_spend_metric_total{model="a \"quoted\" one, with team=\"curator\" and } inside",team="tier-readonly"} %d.25
litellm_total_tokens_metric_total{ team = "tier-readonly" , model="m" } %d
litellm_spend_metric_total{model="m",team=""} %d.125
litellm_spend_metric_total{model="m"} %d
litellm_total_tokens_metric_total %d
litellm_total_tokens_metric_total{api_key_alias="None",team="None"} %d
litellm_total_tokens_metric_total{team="gateway-probe"} 0
`, scale, 100*scale, 70*scale, 30*scale, scale, 40*scale, scale, scale, 7*scale, 2*scale)
}

func TestSeriesLabelReadsOddLabelBlocks(t *testing.T) {
	for block, want := range map[string]string{
		`team="agent"`:                             "agent",
		`model="m",team="tier-a",user="u"`:         "tier-a",
		`model="team=\"x\", }",team="curator"`:     "curator",
		`model="back\\",team="keyless"`:            "keyless",
		`team="a b}"`:                              "a b}",
		`team="line\nbreak"`:                       "line\nbreak",
		` team = "spaced" ,`:                       "spaced",
		`api_key_alias="agent",team_alias="agent"`: "",
		`model="m"`:                                "",
		``:                                         "",
		`team="unterminated`:                       "",
		`model=bare,team="agent"`:                  "",
		`model="m" team="agent"`:                   "agent",
		`team`:                                     "",
		`team="first",team="second"`:               "first",
		`team="agent",broken`:                      "",
		`team="agent" "stray"`:                     "",
		`team="agent",model="unterminated`:         "",
		`team="agent",model=bare`:                  "",
		`team="agent",model="m"`:                   "agent",
		`team="agent",`:                            "agent",
	} {
		if got := seriesLabel(block, callerClassLabel); got != want {
			t.Errorf("seriesLabel(%q) = %q, want %q", block, got, want)
		}
	}
}

func TestSumMetricsByClassCountsEverySeriesOnce(t *testing.T) {
	totals, byClass, err := sumMetricsByClass(strings.NewReader(classMetrics(1)))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]map[string]float64{
		"agent":         {metricSpendUSD: 1.5, metricTotalTokens: 100, metricInputTokens: 70, metricOutputTokens: 30},
		"tier-readonly": {metricSpendUSD: 1.25, metricTotalTokens: 40},
		"":              {metricSpendUSD: 2.125, metricTotalTokens: 9},
		"gateway-probe": {metricTotalTokens: 0},
	}
	if !reflect.DeepEqual(byClass, want) {
		t.Errorf("by class = %v, want %v", byClass, want)
	}
	sums := map[string]float64{}
	for _, metrics := range byClass {
		for name, v := range metrics {
			sums[name] += v
		}
	}
	if !reflect.DeepEqual(sums, totals) {
		t.Errorf("the classes add up to %v, the totals are %v", sums, totals)
	}
	if _, _, err := sumMetricsByClass(strings.NewReader("litellm_spend_metric_total{team=\"agent\" 1\n")); err == nil {
		t.Error("a series with no closing brace was read")
	}
}

func TestUsageByClassOrdersNamesAndCaps(t *testing.T) {
	rows := usageByClass(map[string]map[string]float64{
		"curator":       {metricTotalTokens: 5},
		"agent":         {metricSpendUSD: 2, metricTotalTokens: 10},
		"":              {metricSpendUSD: 3},
		"a2a-session":   {metricTotalTokens: 5},
		"gateway-probe": {metricTotalTokens: 0},
		// Equal spend: the one with more tokens goes first, though its name
		// sorts last.
		"tier-admin":    {metricSpendUSD: 1, metricTotalTokens: 3},
		"tier-readonly": {metricSpendUSD: 1, metricTotalTokens: 7},
	})
	var got []string
	for _, row := range rows {
		got = append(got, row.Class+"/"+row.Kind)
	}
	if want := []string{"/" + usageClassKindUnlabelled, "agent/", "tier-readonly/", "tier-admin/", "a2a-session/", "curator/"}; !reflect.DeepEqual(got, want) {
		t.Errorf("rows = %v, want %v (largest spend first, then most tokens, then by name, an all-zero class left out)", got, want)
	}

	many := map[string]map[string]float64{}
	for i := 0; i < maxUsageClasses+3; i++ {
		many[fmt.Sprintf("tier-%02d", i)] = map[string]float64{metricSpendUSD: float64(100 - i), metricTotalTokens: 1}
	}
	// The smallest figure of all: without its own rule the row of calls with
	// no class would be added into the row for the rest.
	many[""] = map[string]float64{metricSpendUSD: 0.5, metricTotalTokens: 1}
	rows = usageByClass(many)
	if len(rows) != maxUsageClasses+2 {
		t.Fatalf("%d rows, want %d classes, the row with no class and one row for the rest", len(rows), maxUsageClasses)
	}
	if noClass := rows[len(rows)-2]; noClass.Kind != usageClassKindUnlabelled || noClass.SpendUSD != 0.5 {
		t.Errorf("row before the last = %+v, want the calls with no class kept as their own row", noClass)
	}
	last := rows[len(rows)-1]
	if last.Kind != usageClassKindOther || last.Classes != 3 || last.TotalTokens != 3 {
		t.Errorf("last row = %+v, want the 3 smallest classes added together", last)
	}
	var spend float64
	for _, row := range rows {
		spend += row.SpendUSD
	}
	var all float64
	for _, metrics := range many {
		all += metrics[metricSpendUSD]
	}
	if spend != all {
		t.Errorf("capped rows add up to %v, the classes to %v", spend, all)
	}
}

func TestInsightsSplitsTheScrapeByCallerClass(t *testing.T) {
	resolver := &fakeResolver{addrs: []string{"10.0.0.1", "10.0.0.2"}}
	cfg := config{LiteLLMPeersHost: "peers"}
	bodies := map[string]string{"10.0.0.1": classMetrics(1), "10.0.0.2": classMetrics(2)}
	want := []classUsage{
		{Kind: usageClassKindUnlabelled, usageReading: usageReading{TotalTokens: 27, SpendUSD: 6.25}},
		{Class: "agent", usageReading: usageReading{InputTokens: 210, OutputTokens: 90, TotalTokens: 300, SpendUSD: 4}},
		{Class: "tier-readonly", usageReading: usageReading{TotalTokens: 120, SpendUSD: 3.5}},
	}
	adds := func(t *testing.T, rows []classUsage, to usageReading) {
		t.Helper()
		var sum usageReading
		for _, row := range rows {
			sum.InputTokens += row.InputTokens
			sum.OutputTokens += row.OutputTokens
			sum.TotalTokens += row.TotalTokens
			sum.SpendUSD += row.SpendUSD
		}
		if sum != to {
			t.Errorf("the rows add up to %+v, the scrape read %+v", sum, to)
		}
	}

	t.Run("scrape as the headline", func(t *testing.T) {
		u := decode[insightsResponse](t, serve(insightsServer(cfg, resolver, bodies, nil).routes(), insightsReq())).Usage
		if !reflect.DeepEqual(u.ByClass, want) {
			t.Errorf("by class = %+v, want %+v", u.ByClass, want)
		}
		adds(t, u.ByClass, u.usageReading)
	})
	t.Run("totals since install as the headline", func(t *testing.T) {
		h := insightsServerWithStatus(t, cfg, resolver, bodies, fullUsageStatus).routes()
		u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
		if u.Source != usageSourcePlatformAgent || u.Live == nil {
			t.Fatalf("usage = %+v, want the status totals with a live reading", u)
		}
		if !reflect.DeepEqual(u.ByClass, want) {
			t.Errorf("by class = %+v, want the scrape's split %+v", u.ByClass, want)
		}
		adds(t, u.ByClass, *u.Live)
	})
	t.Run("no replica answered", func(t *testing.T) {
		down := &fakeResolver{err: &net.DNSError{IsNotFound: true}}
		h := insightsServerWithStatus(t, cfg, down, nil, fullUsageStatus).routes()
		body := serve(h, insightsReq()).Body.String()
		if strings.Contains(body, `"by_class"`) {
			t.Errorf("a read with no scrape carried a split: %s", body)
		}
	})
}

func TestInsightsSumsEveryReplica(t *testing.T) {
	resolver := &fakeResolver{addrs: []string{"10.0.0.1", "10.0.0.2"}}
	cfg := config{LiteLLMPeersHost: "peers.ns.svc.cluster.local"}
	h := insightsServer(cfg, resolver, map[string]string{"10.0.0.1": replicaMetrics(1), "10.0.0.2": replicaMetrics(2)}, nil).routes()

	got := decode[insightsResponse](t, serve(h, insightsReq()))
	u := got.Usage
	if u.InputTokens != 450 || u.OutputTokens != 90 || u.TotalTokens != 540 || u.SpendUSD != 3.5 {
		t.Errorf("usage = %+v, want the two replicas summed", u)
	}
	if u.ReplicasFound != 2 || u.ReplicasRead != 2 || u.Error != "" {
		t.Errorf("replicas = %d of %d, error %q", u.ReplicasRead, u.ReplicasFound, u.Error)
	}
	serve(h, insightsReq())
	if resolver.calls != 1 {
		t.Errorf("a second request inside the cache interval looked the replicas up again (%d lookups)", resolver.calls)
	}
}

func TestInsightsReportsAPartialRead(t *testing.T) {
	resolver := &fakeResolver{addrs: []string{"10.0.0.1", "10.0.0.2"}}
	cfg := config{LiteLLMPeersHost: "peers"}
	h := insightsServer(cfg, resolver,
		map[string]string{"10.0.0.1": replicaMetrics(1)},
		map[string]error{"10.0.0.2": errors.New("connection refused")}).routes()

	u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if u.ReplicasFound != 2 || u.ReplicasRead != 1 {
		t.Errorf("replicas = %d of %d, want 1 of 2", u.ReplicasRead, u.ReplicasFound)
	}
	if u.InputTokens != 150 {
		t.Errorf("input tokens = %d, want the one replica that answered", u.InputTokens)
	}
	if !strings.Contains(u.Error, "10.0.0.2") || !strings.Contains(u.Error, "connection refused") {
		t.Errorf("error %q does not name the failed replica", u.Error)
	}
	serve(h, insightsReq())
	if resolver.calls != 1 {
		t.Errorf("a second partial read request inside the cache interval looked the replicas up again (%d lookups)", resolver.calls)
	}
}

func TestInsightsCapsPeersAt32(t *testing.T) {
	addrs := make([]string, 35)
	bodies := make(map[string]string)
	for i := range addrs {
		addrs[i] = fmt.Sprintf("10.0.0.%d", i+1)
		bodies[addrs[i]] = replicaMetrics(1)
	}
	resolver := &fakeResolver{addrs: addrs}
	cfg := config{LiteLLMPeersHost: "peers"}
	h := insightsServer(cfg, resolver, bodies, nil).routes()

	u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if u.ReplicasFound != 35 || u.ReplicasRead != 32 {
		t.Errorf("replicas = %d of %d, want 32 of 35", u.ReplicasRead, u.ReplicasFound)
	}
	if !strings.Contains(u.Error, "32 of 35") || !strings.Contains(u.Error, "3 over the 32-replica cap") {
		t.Errorf("error = %q, want capped replica notice", u.Error)
	}

	// When a replica also fails under the cap, Error reports the total
	// ReplicasFound (35) and the skipped count alongside the failure.
	hFail := insightsServer(cfg, resolver, bodies, map[string]error{"10.0.0.1": errors.New("connection refused")}).routes()
	uFail := decode[insightsResponse](t, serve(hFail, insightsReq())).Usage
	if uFail.ReplicasFound != 35 || uFail.ReplicasRead != 31 || !strings.Contains(uFail.Error, "1 of 35") || !strings.Contains(uFail.Error, "3 over the 32-replica cap") {
		t.Errorf("capped partial read = %+v", uFail)
	}
}

func TestInsightsWithoutLiteLLM(t *testing.T) {
	resolver := &fakeResolver{}
	h := insightsServer(config{}, resolver, nil, nil).routes()
	u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if u.Error != errUsageDisabled || u.ReplicasFound != 0 {
		t.Errorf("usage = %+v, want the not-enabled explanation", u)
	}
	if resolver.calls != 0 {
		t.Errorf("looked up replicas with no peers host configured")
	}
}

func TestInsightsReportsALookupFailure(t *testing.T) {
	resolver := &fakeResolver{err: errors.New("server misbehaving")}
	h := insightsServer(config{LiteLLMPeersHost: "peers"}, resolver, nil, nil).routes()
	u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if !strings.Contains(u.Error, "server misbehaving") {
		t.Errorf("error %q does not carry the lookup failure", u.Error)
	}

	notFound := &fakeResolver{err: &net.DNSError{Err: "no such host", Name: "peers", IsNotFound: true}}
	hNotFound := insightsServer(config{LiteLLMPeersHost: "peers"}, notFound, nil, nil).routes()
	uNotFound := decode[insightsResponse](t, serve(hNotFound, insightsReq())).Usage
	if uNotFound.Error != errNoReplicaReady || uNotFound.ReplicasFound != 0 {
		t.Errorf("not-found DNS lookup gave %+v, want %q", uNotFound, errNoReplicaReady)
	}
}

func TestInsightsModelIdentityAndClusterFromEnv(t *testing.T) {
	t.Setenv(envModelName, "gemini-3.5-flash")
	t.Setenv(envModelProvider, "vertex_ai")
	t.Setenv(envAgentKSA, "kubeagents-platform-agent")
	t.Setenv(envAgentGSA, "agent@p.iam.gserviceaccount.com")
	t.Setenv(envAgentRoles, " roles/container.viewer, ,roles/logging.viewer ")
	t.Setenv(envClusterName, "c1")
	t.Setenv(envProjectID, "p")
	t.Setenv(envLocation, "us-central1")
	t.Setenv(envLiteLLMPeersHost, "")
	t.Setenv(envLiteLLMURL, "")
	got := decode[insightsResponse](t, serve(newServer(loadConfig()).routes(), insightsReq()))
	if got.Model != (modelInfo{Name: "gemini-3.5-flash", Provider: "vertex_ai"}) {
		t.Errorf("model = %+v", got.Model)
	}
	id := got.Identity
	if id.KubernetesServiceAccount != "kubeagents-platform-agent" || id.GCPServiceAccount != "agent@p.iam.gserviceaccount.com" ||
		strings.Join(id.Roles, "|") != "roles/container.viewer|roles/logging.viewer" {
		t.Errorf("identity = %+v", id)
	}
	if got.Cluster != (clusterInfo{Name: "c1", Project: "p", Location: "us-central1"}) {
		t.Errorf("cluster = %+v", got.Cluster)
	}

	t.Setenv(envAgentRoles, "")
	rec := serve(newServer(loadConfig()).routes(), insightsReq())
	if !strings.Contains(rec.Body.String(), `"roles":[]`) {
		t.Errorf("no roles should encode as an empty list: %s", rec.Body.String())
	}
}

// The real fetcher, against a replica served over HTTP: it reads /metrics and
// refuses a body over the limit instead of undercounting.
func TestFetchPeerMetrics(t *testing.T) {
	big := false
	replica := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != litellmMetricsPath {
			http.NotFound(w, r)
			return
		}
		if big {
			_, _ = w.Write([]byte(strings.Repeat("#", maxMetricsBodyBytes+1)))
			return
		}
		_, _ = w.Write([]byte(replicaMetrics(1)))
	}))
	defer replica.Close()
	u, _ := url.Parse(replica.URL)
	host, port, _ := net.SplitHostPort(u.Host)
	s := newServer(config{LiteLLMPeersHost: "peers"})
	s.resolver = &fakeResolver{addrs: []string{host}}
	s.peerPort = port

	if got := s.readUsage(context.Background()); got.ReplicasRead != 1 || got.InputTokens != 150 {
		t.Errorf("usage = %+v", got)
	}
	big = true
	if got := s.readUsage(context.Background()); got.ReplicasRead != 0 || !strings.Contains(got.Error, "larger") {
		t.Errorf("oversized body: usage = %+v", got)
	}
}

func TestInsightsDoesNotCacheFailedOrCancelledUsageRead(t *testing.T) {
	resolver := &fakeResolver{err: errors.New("temporary DNS outage")}
	cfg := config{LiteLLMPeersHost: "peers"}
	s := insightsServer(cfg, resolver, map[string]string{"10.0.0.1": replicaMetrics(1)}, nil)
	h := s.routes()

	first := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if !strings.Contains(first.Error, "temporary DNS outage") {
		t.Fatalf("first usage = %+v, want DNS error", first)
	}
	// Once DNS recovers inside the cache TTL, the next request must retry
	// instead of serving the cached failure.
	resolver.mu.Lock()
	resolver.err = nil
	resolver.addrs = []string{"10.0.0.1"}
	resolver.mu.Unlock()
	second := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if second.Error != "" || second.ReplicasRead != 1 || second.InputTokens != 150 {
		t.Errorf("second usage after DNS recovery = %+v, want fresh healthy read", second)
	}
}

func TestInsightsLiveModelFromLiteLLM(t *testing.T) {
	mockLiteLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/model/info" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"data": [
				{
					"model_name": "model-default",
					"litellm_params": {
						"model": "vertex_ai/publishers/google/models/gemini-2.5-pro"
					},
					"model_info": {
						"key": "vertex_ai/gemini-2.5-pro",
						"litellm_provider": "vertex_ai"
					}
				}
			]
		}`))
	}))
	defer mockLiteLLM.Close()

	cfg := config{
		LiteLLMURL:    mockLiteLLM.URL,
		ModelName:     "fallback-model",
		ModelProvider: "fallback-provider",
	}
	s := newServer(cfg)
	res := decode[insightsResponse](t, serve(s.routes(), insightsReq()))
	if res.Model.Name != "gemini-2.5-pro" || res.Model.Provider != "vertex_ai" {
		t.Errorf("got model %+v, want gemini-2.5-pro via vertex_ai", res.Model)
	}
}

func TestInsightsLiveModelPreferredTarget(t *testing.T) {
	mockLiteLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/model/info" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"data": [
				{
					"model_name": "model-default",
					"litellm_params": {"model": "vertex_ai/gemini-3.5-flash"},
					"model_info": {"litellm_provider": "vertex_ai"}
				},
				{
					"model_name": "specialist-agent",
					"litellm_params": {"model": "anthropic/claude-opus-5"},
					"model_info": {"litellm_provider": "anthropic"}
				}
			]
		}`))
	}))
	defer mockLiteLLM.Close()

	cfg := config{
		LiteLLMURL:    mockLiteLLM.URL,
		AssistModel:   "specialist-agent",
		ModelName:     "fallback-model",
		ModelProvider: "fallback-provider",
	}
	s := newServer(cfg)
	res := decode[insightsResponse](t, serve(s.routes(), insightsReq()))
	if res.Model.Name != "claude-opus-5" || res.Model.Provider != "anthropic" {
		t.Errorf("got model %+v, want claude-opus-5 via anthropic", res.Model)
	}
}

func TestInsightsLiveModelFallbackOnError(t *testing.T) {
	mockLiteLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "internal server error", http.StatusInternalServerError)
	}))
	defer mockLiteLLM.Close()

	cfg := config{
		LiteLLMURL:    mockLiteLLM.URL,
		ModelName:     "gemini-3.5-flash",
		ModelProvider: "vertex_ai",
	}
	s := newServer(cfg)
	res := decode[insightsResponse](t, serve(s.routes(), insightsReq()))
	if res.Model.Name != "gemini-3.5-flash" || res.Model.Provider != "vertex_ai" {
		t.Errorf("got model %+v, want fallback model", res.Model)
	}
}

func TestParseLiteLLMModelInfo(t *testing.T) {
	tests := []struct {
		name            string
		json            string
		preferred       string
		defaultName     string
		defaultProvider string
		wantName        string
		wantProvider    string
		wantErr         bool
	}{
		{
			name:     "vertex model garden prefix stripped",
			json:     `{"data":[{"model_name":"model-default","litellm_params":{"model":"vertex_ai/publishers/google/models/gemini-2.5-pro"},"model_info":{"litellm_provider":"vertex_ai"}}]}`,
			wantName: "gemini-2.5-pro", wantProvider: "vertex_ai",
		},
		{
			name:     "openai provider without slash",
			json:     `{"data":[{"model_name":"model-default","litellm_params":{"model":"gpt-5.4"},"model_info":{"litellm_provider":"openai"}}]}`,
			wantName: "gpt-5.4", wantProvider: "openai",
		},
		{
			name:    "empty list errors",
			json:    `{"data":[]}`,
			wantErr: true,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := parseLiteLLMModelInfo([]byte(tc.json), tc.preferred, tc.defaultName, tc.defaultProvider)
			if (err != nil) != tc.wantErr {
				t.Fatalf("parseLiteLLMModelInfo() error = %v, wantErr %v", err, tc.wantErr)
			}
			if !tc.wantErr && (got.Name != tc.wantName || got.Provider != tc.wantProvider) {
				t.Errorf("got %+v, want name %q provider %q", got, tc.wantName, tc.wantProvider)
			}
		})
	}
}

// insightsServerWithStatus is insightsServer with a kube client reading the
// PlatformAgent off a fake API whose status.usage is statusUsage.
func insightsServerWithStatus(t *testing.T, cfg config, resolver hostResolver, bodies map[string]string, statusUsage string) *server {
	t.Helper()
	api := fakeUsageStatusAPI(t, statusUsage)
	t.Cleanup(api.Close)
	cfg.PodNamespace, cfg.PlatformAgentName = "kubeagents-system", "platform-agent"
	s := insightsServer(cfg, resolver, bodies, nil)
	s.kube = &kubeClient{base: api.URL, client: api.Client()}
	return s
}

func TestInsightsPrefersTheStatusTotals(t *testing.T) {
	resolver := &fakeResolver{addrs: []string{"10.0.0.1"}}
	cfg := config{LiteLLMPeersHost: "peers"}
	h := insightsServerWithStatus(t, cfg, resolver, map[string]string{"10.0.0.1": replicaMetrics(1)}, fullUsageStatus).routes()

	u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if u.Source != usageSourcePlatformAgent {
		t.Errorf("source = %q, want the PlatformAgent's totals", u.Source)
	}
	if u.InputTokens != 1234567 || u.OutputTokens != 89012 || u.TotalTokens != 1234567+89012 || u.SpendUSD != 4.56789 {
		t.Errorf("headline = %+v, want the totals since install", u.usageReading)
	}
	if u.ReplicasFound != 1 || u.ReplicasRead != 1 || u.Error != "" {
		t.Errorf("replicas = %d of %d, error %q", u.ReplicasRead, u.ReplicasFound, u.Error)
	}
	if u.Live == nil || u.Live.InputTokens != 150 || u.Live.OutputTokens != 30 || u.Live.TotalTokens != 180 || u.Live.SpendUSD != 1.25 {
		t.Errorf("live = %+v, want the one replica's scrape", u.Live)
	}
	serve(h, insightsReq())
	if resolver.calls != 1 {
		t.Errorf("a second request inside the cache interval read again (%d lookups)", resolver.calls)
	}
}

func TestInsightsKeepsTheStatusTotalsWhenNoReplicaAnswers(t *testing.T) {
	resolver := &fakeResolver{err: &net.DNSError{IsNotFound: true}}
	cfg := config{LiteLLMPeersHost: "peers"}
	h := insightsServerWithStatus(t, cfg, resolver, nil, fullUsageStatus).routes()

	u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
	if u.Source != usageSourcePlatformAgent || u.TotalTokens != 1234567+89012 || u.Live != nil {
		t.Errorf("usage = %+v, want the totals since install and no live reading", u)
	}
	if u.ReplicasRead != 0 || u.Error != errNoReplicaReady {
		t.Errorf("replicas = %d, error %q; the scrape's failure should still be reported", u.ReplicasRead, u.Error)
	}
	serve(h, insightsReq())
	if resolver.calls != 1 {
		t.Errorf("a read that carried the totals was not cached (%d lookups)", resolver.calls)
	}
}

func TestInsightsFallsBackToTheScrapeWithoutTotals(t *testing.T) {
	resolver := &fakeResolver{addrs: []string{"10.0.0.1"}}
	cfg := config{LiteLLMPeersHost: "peers"}
	for name, status := range map[string]string{
		"no usage block": "",
		"no totals":      `{"clustersRegistered": 1, "toolExecutionsTotal": 7}`,
	} {
		t.Run(name, func(t *testing.T) {
			h := insightsServerWithStatus(t, cfg, resolver, map[string]string{"10.0.0.1": replicaMetrics(1)}, status).routes()
			u := decode[insightsResponse](t, serve(h, insightsReq())).Usage
			if u.Source != usageSourceLiteLLM || u.InputTokens != 150 || u.TotalTokens != 180 || u.Live != nil {
				t.Errorf("usage = %+v, want the scrape as the headline", u)
			}
		})
	}
}

func TestInsightsWithoutAKubeClientKeepsTheScrape(t *testing.T) {
	resolver := &fakeResolver{addrs: []string{"10.0.0.1"}}
	s := insightsServer(config{LiteLLMPeersHost: "peers"}, resolver, map[string]string{"10.0.0.1": replicaMetrics(2)}, nil)
	s.kube = nil
	u := decode[insightsResponse](t, serve(s.routes(), insightsReq())).Usage
	if u.Source != usageSourceLiteLLM || u.InputTokens != 300 || u.Live != nil {
		t.Errorf("usage = %+v", u)
	}
	body := serve(s.routes(), insightsReq()).Body.String()
	if strings.Contains(body, `"live"`) {
		t.Errorf("a scrape-only reading should carry no live sub-object: %s", body)
	}
}
