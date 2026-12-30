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

package controller

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The agent image's gauge of the jobs still on Hermes cron
// (agents/chat/defaults/plugins/chat_metrics/hermes_cron_jobs.py), served on
// the platform agent container's chat metrics port beside the counters the
// usage poller reads. No job names, only counts by state.
const (
	hermesCronGaugeMetric = "kubeagents_hermes_cron_jobs"
	// hermesCronGaugeMaxAge is how long one reading stands for a CR.
	hermesCronGaugeMaxAge = time.Minute
	// hermesCronGaugeMaxBytes bounds the body read; a longer body reads as
	// missing (hermesCronCappedReader).
	hermesCronGaugeMaxBytes = 8 << 20
	// hermesCronGaugeLineBufferBytes is the line buffer: the gauge's lines are
	// far shorter, and a longer line (another family's) is skipped.
	hermesCronGaugeLineBufferBytes = 64 << 10
)

// hermesCronGaugeLine is one sample of the gauge, as the plugin renders it.
var hermesCronGaugeLine = regexp.MustCompile(`^` + hermesCronGaugeMetric + `\{state="([a-z_]+)"\} ([0-9]+)$`)

// hermesCronGauge is one reading. Counted is false when the agent couldn't
// count (it leaves running, yielded and paused out when a job store can't be
// read); YieldUnreadable is the agent saying its mounted list can't be read.
type hermesCronGauge struct {
	Counted                  bool
	Running, Yielded, Paused int64
	YieldUnreadable          bool
}

// hermesCronGaugeFunc reads an agent's gauge: nil and a reason when no Ready
// gateway pod answered, which reads as missing, never as zero.
type hermesCronGaugeFunc func(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*hermesCronGauge, string)

type hermesCronGaugeReading struct {
	at    time.Time
	gauge *hermesCronGauge
	why   string
}

// hermesCronGaugeOf is the agent's gauge, from a reading younger than
// hermesCronGaugeMaxAge when there is one.
func (r *PlatformAgentReconciler) hermesCronGaugeOf(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*hermesCronGauge, string) {
	key := hermesCronGaugeKey(agent)
	r.hermesCronGaugesMu.Lock()
	if prev, ok := r.hermesCronGauges[key]; ok && time.Since(prev.at) < hermesCronGaugeMaxAge {
		r.hermesCronGaugesMu.Unlock()
		return prev.gauge, prev.why
	}
	r.hermesCronGaugesMu.Unlock()
	read := r.HermesCronGauge
	if read == nil {
		read = r.scrapeHermesCronGauge
	}
	gauge, why := read(ctx, agent)
	r.hermesCronGaugesMu.Lock()
	if r.hermesCronGauges == nil {
		r.hermesCronGauges = map[string]hermesCronGaugeReading{}
	}
	r.hermesCronGauges[key] = hermesCronGaugeReading{at: time.Now(), gauge: gauge, why: why}
	r.hermesCronGaugesMu.Unlock()
	return gauge, why
}

// hermesCronGaugeKey keys the cache by UID, so a CR deleted and made again
// within hermesCronGaugeMaxAge doesn't read the old pod's count.
func hermesCronGaugeKey(agent *agentv1alpha1.PlatformAgent) string {
	if agent.UID != "" {
		return string(agent.UID)
	}
	return agent.Namespace + "/" + agent.Name
}

// forgetHermesCronGauge drops a deleted CR's reading (forgetUsageStatus).
func (r *PlatformAgentReconciler) forgetHermesCronGauge(agent *agentv1alpha1.PlatformAgent) {
	r.hermesCronGaugesMu.Lock()
	defer r.hermesCronGaugesMu.Unlock()
	delete(r.hermesCronGauges, hermesCronGaugeKey(agent))
}

// scrapeHermesCronGauge reads the gauge from the gateway pod that runs the
// agent: Ready, on its pod IP, the platform agent container's chat metrics
// port, and at more than one replica the leader, as the usage poller picks it.
// A pod that isn't Ready, or none at all, is missing, not zero.
func (r *PlatformAgentReconciler) scrapeHermesCronGauge(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*hermesCronGauge, string) {
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels(gatewayPodSelector(agent))); err != nil {
		return nil, "the gateway pods can't be listed: " + err.Error()
	}
	replicas := usagePollGatewayReplicas(agent.Spec.Deployment)
	// The usage poller's client for the same port: no proxy, no redirect, a
	// header bound and no keep-alive, so the agent's listener can't send the
	// operator's GET, made from the operator's network position, anywhere else.
	httpClient := newPodUsageSource().client
	var why []string
	for i := range pods.Items {
		pod := &pods.Items[i]
		leads := replicas <= 1 || pod.Labels[gatewayLeaderLabel] == gatewayLeaderLabelValue
		if pod.DeletionTimestamp != nil || pod.Status.PodIP == "" || !leads || !usageContainerReady(pod, platformAgentContainerName) {
			continue
		}
		port, ok := usagePodPort(pod, platformAgentContainerName, chatMetricsPortName)
		if !ok {
			why = append(why, "pod "+pod.Name+" has no "+chatMetricsPortName+" port")
			continue
		}
		gauge, err := readHermesCronGauge(ctx, httpClient, usageScrapeScheme+net.JoinHostPort(pod.Status.PodIP, strconv.Itoa(int(port)))+usageMetricsPath)
		if err != nil {
			why = append(why, "pod "+pod.Name+": "+err.Error())
			continue
		}
		return gauge, ""
	}
	if len(why) == 0 {
		return nil, "no Ready gateway pod"
	}
	return nil, strings.Join(why, "; ")
}

// readHermesCronGauge GETs one exposition and keeps only the gauge's lines.
func readHermesCronGauge(ctx context.Context, httpClient *http.Client, url string) (*hermesCronGauge, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("unreachable")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("status %d", resp.StatusCode)
	}
	return parseHermesCronGauge(&hermesCronCappedReader{r: resp.Body, left: hermesCronGaugeMaxBytes})
}

// errHermesCronGaugeTooLarge is a body past hermesCronGaugeMaxBytes: read as
// missing, never as an exposition that ended at the cap (a sample cut there
// would still parse, with a shorter count).
var errHermesCronGaugeTooLarge = errors.New("the exposition is over its size cap")

// hermesCronCappedReader reads at most left bytes and fails, rather than
// ending, when the body has more.
type hermesCronCappedReader struct {
	r    io.Reader
	left int64
}

func (c *hermesCronCappedReader) Read(p []byte) (int, error) {
	if c.left <= 0 {
		var one [1]byte
		if n, _ := c.r.Read(one[:]); n > 0 {
			return 0, errHermesCronGaugeTooLarge
		}
		return 0, io.EOF
	}
	if int64(len(p)) > c.left {
		p = p[:c.left]
	}
	n, err := c.r.Read(p)
	c.left -= int64(n)
	return n, err
}

// parseHermesCronGauge reads the gauge's samples from an exposition. A body
// without the family is an image that doesn't serve it: an error, so missing.
func parseHermesCronGauge(body io.Reader) (*hermesCronGauge, error) {
	reader := bufio.NewReaderSize(body, hermesCronGaugeLineBufferBytes)
	seen := map[string]int64{}
	for {
		raw, err := reader.ReadSlice('\n')
		if err == bufio.ErrBufferFull {
			// A line longer than the buffer is another family's (the gauge's
			// are short): skip the rest of it rather than fail the read.
			for err == bufio.ErrBufferFull {
				_, err = reader.ReadSlice('\n')
			}
			if err != nil && err != io.EOF {
				return nil, fmt.Errorf("the exposition can't be read")
			}
			if err == io.EOF {
				break
			}
			continue
		}
		if err != nil && err != io.EOF {
			return nil, fmt.Errorf("the exposition can't be read")
		}
		line := strings.TrimSpace(string(raw))
		if !strings.HasPrefix(line, hermesCronGaugeMetric+"{") {
			if err == io.EOF {
				break
			}
			continue
		}
		m := hermesCronGaugeLine.FindStringSubmatch(line)
		if m == nil {
			return nil, fmt.Errorf("a %s sample isn't one this operator reads", hermesCronGaugeMetric)
		}
		value, perr := strconv.ParseInt(m[2], 10, 64)
		if perr != nil || value > math.MaxInt32 {
			// Clamped: a count past int32 is no count a roster has, and the
			// sum of two must not wrap.
			value = math.MaxInt32
		}
		seen[m[1]] = value
		if err == io.EOF {
			break
		}
	}
	unreadable, served := seen["yield_unreadable"]
	if !served {
		return nil, fmt.Errorf("the agent image serves no %s", hermesCronGaugeMetric)
	}
	gauge := &hermesCronGauge{YieldUnreadable: unreadable > 0}
	running, hasRunning := seen["running"]
	yielded, hasYielded := seen["yielded"]
	paused, hasPaused := seen["paused"]
	if hasRunning && hasYielded && hasPaused {
		gauge.Counted, gauge.Running, gauge.Yielded, gauge.Paused = true, running, yielded, paused
	}
	return gauge, nil
}
