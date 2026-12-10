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
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/prometheus/common/expfmt"
	"github.com/prometheus/common/model"
	corev1 "k8s.io/api/core/v1"
)

// The profile identity map's generation, as each proxy replica reports it
// (#8155): a gauge with one series whose generation label is the hex SHA-256
// of the identities file the replica last loaded, "" before any map has
// loaded, or "unconfigured" when the replica runs without the profile
// audience. The operator compares it with the hash of the map it wrote
// (profileIdentitiesSHA256) to learn which replicas have loaded which map.
const (
	// kubeProxyProfileGateInfoMetric is kube-proxy's, served on its metrics
	// port (kube-proxy/taskgate/live.go, gateInfoMetric).
	kubeProxyProfileGateInfoMetric = "kubeagents_kube_proxy_profile_gate_info"
	// credentialProxyProfileGateInfoMetric is the broker's, served on its
	// metrics port (credential_proxy.py, PROFILE_GATE_INFO_METRIC).
	credentialProxyProfileGateInfoMetric = "kubeagents_credential_proxy_profile_gate_info" // #nosec G101 -- Prometheus metric name, not a credential
	// proxyProfileGenerationLabel names the label both gauges carry.
	proxyProfileGenerationLabel = "generation"
	// proxyProfileGenerationUnconfigured is the generation a replica without
	// the profile audience reports. It is no file's hash.
	proxyProfileGenerationUnconfigured = "unconfigured"

	// proxyProfileGenerationTimeout bounds one read, connect to last byte. A
	// metrics listener answers in milliseconds; the bus's /varz read takes
	// the same bound.
	proxyProfileGenerationTimeout = 3 * time.Second
	// proxyProfileGenerationMaxBytes caps how much of a /metrics body one
	// read consumes. The broker's whole body is tens of kilobytes; a body
	// past this without the gauge reads as not reporting.
	proxyProfileGenerationMaxBytes = 4 << 20
)

// proxyGenerationReading is one replica's answer. Reports is false when the
// listener answered without the gauge: an image older than the readers, or a
// replica that takes its map from env rather than the mounted file. Such a
// replica can't confirm a map, and the operator falls back to rolling it.
type proxyGenerationReading struct {
	Pod        string
	Reports    bool
	Generation string
}

// loaded reports whether the replica reports a map's hash: not "" (nothing
// loaded yet) and not the unconfigured marker.
func (g proxyGenerationReading) loaded() bool {
	return g.Reports && g.Generation != "" && g.Generation != proxyProfileGenerationUnconfigured
}

// proxyGenerationClient reads a replica's metrics listener by its pod IP. It
// takes no proxy from the operator's environment and follows no redirect, as
// a2aBusVarzClient: a pod's answer must not steer the operator's GET
// elsewhere.
var proxyGenerationClient = &http.Client{
	Transport:     &http.Transport{Proxy: nil},
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

// readProxyGeneration reads family from pod's metrics listener on port.
func readProxyGeneration(ctx context.Context, pod *corev1.Pod, port int32, family string) (proxyGenerationReading, error) {
	if pod.Status.PodIP == "" {
		return proxyGenerationReading{}, fmt.Errorf("pod %s has no IP yet", pod.Name)
	}
	url := "http://" + net.JoinHostPort(pod.Status.PodIP, strconv.Itoa(int(port))) + "/metrics"
	return readProxyGenerationAt(ctx, url, pod.Name, family)
}

// readProxyGenerationAt reads family from the /metrics body at url, pod's,
// within proxyProfileGenerationTimeout and proxyProfileGenerationMaxBytes.
func readProxyGenerationAt(ctx context.Context, url, pod, family string) (proxyGenerationReading, error) {
	ctx, cancel := context.WithTimeout(ctx, proxyProfileGenerationTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return proxyGenerationReading{}, err
	}
	resp, err := proxyGenerationClient.Do(req)
	if err != nil {
		return proxyGenerationReading{}, err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return proxyGenerationReading{}, fmt.Errorf("%s (%s) answered %s", url, pod, resp.Status)
	}
	reports, generation, err := parseProxyGeneration(io.LimitReader(resp.Body, proxyProfileGenerationMaxBytes), family)
	if err != nil {
		return proxyGenerationReading{}, fmt.Errorf("reading %s (%s): %w", url, pod, err)
	}
	return proxyGenerationReading{Pod: pod, Reports: reports, Generation: generation}, nil
}

// errProxyGenerationAmbiguous is a body carrying the gauge with more than one
// generation: a replica holds one map, so that is not an answer to act on.
var errProxyGenerationAmbiguous = errors.New("the profile gate gauge carries more than one generation")

// parseProxyGeneration scans a Prometheus text body for family's samples. Only
// a line whose leading name is family is parsed, alone, with expfmt (as the
// usage poller's foldUsageBody parses its lines), so the name in a comment or
// another series' label value counts for nothing. Lines past the poller's
// bound are skipped. Every sample must carry one generation; a body with none
// does not report.
func parseProxyGeneration(body io.Reader, family string) (bool, string, error) {
	reader := bufio.NewReaderSize(body, usageScrapeLineBuffer)
	reports := false
	generation := ""
	for {
		line, overLong, err := usageReadScrapeLine(reader)
		if err != nil && !errors.Is(err, io.EOF) {
			return false, "", err
		}
		if !overLong && usageLeadingName(strings.TrimLeft(line, " \t")) == family {
			parser := expfmt.NewTextParser(model.UTF8Validation)
			families, perr := parser.TextToMetricFamilies(strings.NewReader(strings.TrimLeft(line, " \t") + "\n"))
			if perr != nil {
				return false, "", fmt.Errorf("parsing a %s line: %w", family, perr)
			}
			for _, metric := range families[family].GetMetric() {
				value := usageLabelValue(metric, proxyProfileGenerationLabel)
				if reports && value != generation {
					return false, "", errProxyGenerationAmbiguous
				}
				reports, generation = true, value
			}
		}
		if errors.Is(err, io.EOF) {
			return reports, generation, nil
		}
	}
}
