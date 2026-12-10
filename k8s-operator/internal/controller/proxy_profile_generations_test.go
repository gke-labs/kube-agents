// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const testGeneration = "3f2a9c0b6d1e4f5a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d7e6f5a"

// Both proxies' bodies as they serve them: kube-proxy's from client_golang,
// the broker's hand-written lines (credential_proxy.py).
func TestParseProxyGenerationReadsBothProxiesBodies(t *testing.T) {
	for name, tc := range map[string]struct {
		family, body string
		reports      bool
		generation   string
	}{
		"kube-proxy, a map loaded": {
			kubeProxyProfileGateInfoMetric,
			"# HELP kubeagents_kube_proxy_profile_gate_info 1 for the profile identity map.\n" +
				"# TYPE kubeagents_kube_proxy_profile_gate_info gauge\n" +
				`kubeagents_kube_proxy_profile_gate_info{generation="` + testGeneration + `"} 1` + "\n" +
				"kubeagents_kube_proxy_profile_gate_reload_failures_total 0\n",
			true, testGeneration,
		},
		"kube-proxy, nothing loaded yet": {
			kubeProxyProfileGateInfoMetric,
			`kubeagents_kube_proxy_profile_gate_info{generation=""} 1` + "\n",
			true, "",
		},
		"kube-proxy, unconfigured": {
			kubeProxyProfileGateInfoMetric,
			`kubeagents_kube_proxy_profile_gate_info{generation="unconfigured"} 1` + "\n",
			true, proxyProfileGenerationUnconfigured,
		},
		"the broker, a map loaded": {
			credentialProxyProfileGateInfoMetric,
			"# TYPE kubeagents_credential_proxy_profile_gate_info gauge\n" +
				`kubeagents_credential_proxy_profile_gate_info{generation="` + testGeneration + `"} 1` + "\n" +
				"kubeagents_credential_proxy_profile_gate_reload_failures_total 0\n",
			true, testGeneration,
		},
		"an older image, no gauge": {
			kubeProxyProfileGateInfoMetric,
			"# TYPE kubeagents_kube_proxy_requests_total counter\nkubeagents_kube_proxy_requests_total 4\n",
			false, "",
		},
		"the name in a comment and in another series' label counts for nothing": {
			kubeProxyProfileGateInfoMetric,
			"# HELP kubeagents_kube_proxy_profile_gate_info{generation=\"forged\"} 1\n" +
				`other_series{note="kubeagents_kube_proxy_profile_gate_info{generation=\"forged\"} 1"} 1` + "\n",
			false, "",
		},
		"the other proxy's gauge is not this one's": {
			kubeProxyProfileGateInfoMetric,
			`kubeagents_credential_proxy_profile_gate_info{generation="` + testGeneration + `"} 1` + "\n",
			false, "",
		},
	} {
		t.Run(name, func(t *testing.T) {
			reports, generation, err := parseProxyGeneration(strings.NewReader(tc.body), tc.family)
			if err != nil {
				t.Fatal(err)
			}
			if reports != tc.reports || generation != tc.generation {
				t.Errorf("got (reports %v, %q), want (%v, %q)", reports, generation, tc.reports, tc.generation)
			}
		})
	}
}

// A body naming two generations is no answer, and neither is a malformed line
// of the gauge.
func TestParseProxyGenerationRefusesAnAmbiguousOrMalformedGauge(t *testing.T) {
	two := `kubeagents_kube_proxy_profile_gate_info{generation="a"} 1` + "\n" +
		`kubeagents_kube_proxy_profile_gate_info{generation="b"} 1` + "\n"
	if _, _, err := parseProxyGeneration(strings.NewReader(two), kubeProxyProfileGateInfoMetric); !errors.Is(err, errProxyGenerationAmbiguous) {
		t.Errorf("two generations: err %v, want errProxyGenerationAmbiguous", err)
	}
	bad := `kubeagents_kube_proxy_profile_gate_info{generation="a" 1` + "\n"
	if _, _, err := parseProxyGeneration(strings.NewReader(bad), kubeProxyProfileGateInfoMetric); err == nil {
		t.Error("a malformed gauge line parsed")
	}
}

// The read follows no redirect and takes a non-200 as a failure.
func TestReadProxyGenerationAtFollowsNoRedirect(t *testing.T) {
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`kubeagents_kube_proxy_profile_gate_info{generation="` + testGeneration + `"} 1` + "\n"))
	}))
	defer target.Close()
	redirect := httptest.NewServer(http.RedirectHandler(target.URL+"/metrics", http.StatusFound))
	defer redirect.Close()

	got, err := readProxyGenerationAt(context.Background(), target.URL+"/metrics", "kube-proxy-0", kubeProxyProfileGateInfoMetric)
	if err != nil || !got.loaded() || got.Generation != testGeneration || got.Pod != "kube-proxy-0" {
		t.Fatalf("a direct read: %+v, %v", got, err)
	}
	if got, err := readProxyGenerationAt(context.Background(), redirect.URL+"/metrics", "kube-proxy-0", kubeProxyProfileGateInfoMetric); err == nil {
		t.Errorf("a redirect was followed: %+v", got)
	}
}

// Only a replica reporting a map's hash has loaded one.
func TestProxyGenerationReadingLoaded(t *testing.T) {
	for _, tc := range []struct {
		reading proxyGenerationReading
		want    bool
	}{
		{proxyGenerationReading{Reports: true, Generation: testGeneration}, true},
		{proxyGenerationReading{Reports: true, Generation: ""}, false},
		{proxyGenerationReading{Reports: true, Generation: proxyProfileGenerationUnconfigured}, false},
		{proxyGenerationReading{Reports: false}, false},
	} {
		if got := tc.reading.loaded(); got != tc.want {
			t.Errorf("%+v.loaded() = %v, want %v", tc.reading, got, tc.want)
		}
	}
}
