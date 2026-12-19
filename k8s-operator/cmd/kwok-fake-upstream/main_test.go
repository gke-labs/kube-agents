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

package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
)

// profilesDir is tests/scale/kwok/profiles from this package, and
// fakeProfile the one profile only this command takes.
const (
	profilesDir = "../../../tests/scale/kwok/profiles"
	fakeProfile = "../../../tests/scale/kwok/profiles/fake/smoke-secrets.json"
)

func TestParseFlagsDefaults(t *testing.T) {
	cfg, err := parseFlags([]string{"--listen-addr", "127.0.0.1:18445", "--profile", "smoke.json"}, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	want := config{listenAddr: "127.0.0.1:18445", profilePath: "smoke.json", nodes: -1, pods: -1, events: -1, seed: 0, pageCacheBytes: 256 << 20}
	if cfg != want {
		t.Errorf("config = %+v, want %+v", cfg, want)
	}
	for _, addr := range []string{"127.0.0.1:0", "[::1]:18445", "localhost:18445", "127.0.0.2:1"} {
		if _, err := parseFlags([]string{"--listen-addr", addr, "--profile", "smoke.json"}, io.Discard); err != nil {
			t.Errorf("--listen-addr %s: %v, want it accepted", addr, err)
		}
	}
}

func TestParseFlagsRejects(t *testing.T) {
	cases := []struct {
		name    string
		args    []string
		wantErr string
	}{
		{"no listen address", []string{"--profile", "smoke.json"}, "--listen-addr is required"},
		{"no port", []string{"--listen-addr", "127.0.0.1"}, "not host:port"},
		{"every interface", []string{"--listen-addr", ":18445"}, "loopback"},
		{"the unspecified address", []string{"--listen-addr", "0.0.0.0:18445"}, "loopback"},
		{"a routable address", []string{"--listen-addr", "10.0.0.1:18445"}, "loopback"},
		{"a host name", []string{"--listen-addr", "example.com:18445"}, "loopback"},
		{"a named port", []string{"--listen-addr", "127.0.0.1:http"}, "port must be a number"},
		{"a port out of range", []string{"--listen-addr", "127.0.0.1:65536"}, "port must be a number"},
		{"zero nodes", []string{"--listen-addr", "127.0.0.1:0", "--nodes", "0"}, "--nodes must be greater than zero"},
		{"negative pods", []string{"--listen-addr", "127.0.0.1:0", "--pods", "-2"}, "--pods must be greater than zero"},
		{"zero events", []string{"--listen-addr", "127.0.0.1:0", "--events", "0"}, "--events must be greater than zero"},
		{"the value an unset count holds", []string{"--listen-addr", "127.0.0.1:0", "--nodes=-1"}, "--nodes must be greater than zero"},
		{"a negative page cache", []string{"--listen-addr", "127.0.0.1:0", "--page-cache-bytes", "-1"}, "--page-cache-bytes must not be negative"},
		{"a count that is not a number", []string{"--listen-addr", "127.0.0.1:0", "--nodes", "many"}, "invalid value"},
		{"an unknown flag", []string{"--listen-addr", "127.0.0.1:0", "--kubeconfig", "x"}, "not defined"},
		{"stray argument", []string{"--listen-addr", "127.0.0.1:0", "extra"}, "unexpected argument"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := parseFlags(c.args, io.Discard)
			if err == nil || !strings.Contains(err.Error(), c.wantErr) {
				t.Fatalf("err = %v, want %q", err, c.wantErr)
			}
		})
	}
}

// The lane's profile files give the counts kwok-seed hands the generator; a
// count flag replaces one; a profile whose Pods the seeder pads gives the
// payload too, and one whose payload the seeder refuses is refused.
func TestSizesFromTheProfileFilesAndTheFlags(t *testing.T) {
	smoke := filepath.Join(profilesDir, "smoke.json")
	got, err := config{profilePath: smoke, nodes: unsetCount, pods: unsetCount, events: unsetCount}.sizes()
	if want := (fakeapiserver.Sizes{Nodes: 100, Pods: 3000, Events: 5000}); err != nil || got != want {
		t.Errorf("smoke.json: %+v, %v; want %+v", got, err, want)
	}
	got, err = config{profilePath: smoke, nodes: unsetCount, pods: 400, events: unsetCount}.sizes()
	if want := (fakeapiserver.Sizes{Nodes: 100, Pods: 400, Events: 5000}); err != nil || got != want {
		t.Errorf("smoke.json with --pods 400: %+v, %v; want %+v", got, err, want)
	}
	got, err = config{nodes: 3, pods: 4, events: 5}.sizes()
	if want := (fakeapiserver.Sizes{Nodes: 3, Pods: 4, Events: 5}); err != nil || got != want {
		t.Errorf("the three flags without a profile: %+v, %v; want %+v", got, err, want)
	}
	if _, err := (config{nodes: 5, pods: 4, events: 5}).sizes(); err == nil || !strings.Contains(err.Error(), "pods (4) must be at least nodes (5)") {
		t.Errorf("fewer pods than nodes: %v, want it refused as kwok-seed refuses it", err)
	}
	if _, err := (config{nodes: 3, pods: unsetCount, events: 5}).sizes(); err == nil || !strings.Contains(err.Error(), "either --profile or all of") {
		t.Errorf("two flags without a profile: %v, want the three asked for", err)
	}
	// smoke-heavy is the smoke counts with the payload its file names.
	got, err = config{profilePath: filepath.Join(profilesDir, "smoke-heavy.json"), nodes: unsetCount, pods: unsetCount, events: unsetCount}.sizes()
	if want := (fakeapiserver.Sizes{Nodes: 100, Pods: 3000, Events: 5000, PodPayloadBytes: 48 << 10}); err != nil || got != want {
		t.Errorf("smoke-heavy.json: %+v, %v; want %+v", got, err, want)
	}
	// The fake's own profile adds the Secrets and their payload.
	got, err = config{profilePath: fakeProfile, nodes: unsetCount, pods: unsetCount, events: unsetCount}.sizes()
	if want := (fakeapiserver.Sizes{Nodes: 100, Pods: 3000, Events: 5000, Secrets: 1000, SecretPayloadBytes: 28 << 10}); err != nil || got != want {
		t.Errorf("%s: %+v, %v; want %+v", fakeProfile, got, err, want)
	}
	// Every profile file of the lane is read with the keys it has: one this
	// command does not know fails here before it fails a sweep.
	files, err := filepath.Glob(filepath.Join(profilesDir, "*.json"))
	if err != nil || len(files) == 0 {
		t.Fatalf("no profile files under %s: %v", profilesDir, err)
	}
	for _, file := range files {
		if _, err := (config{profilePath: file, nodes: unsetCount, pods: unsetCount, events: unsetCount}).sizes(); err != nil {
			t.Errorf("%s: %v", file, err)
		}
	}
	dir := t.TempDir()
	// A payload the seeder refuses is refused here, by its key.
	for name, body := range map[string]string{
		"negative-payload.json": `{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "pod_payload_bytes": -1}`,
		"payload-over.json":     `{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "pod_payload_bytes": 262145}`,
	} {
		path := filepath.Join(dir, name)
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := (config{profilePath: path, nodes: unsetCount, pods: unsetCount, events: unsetCount}).sizes(); err == nil || !strings.Contains(err.Error(), "pod_payload_bytes must be between 0 and 262144") {
			t.Errorf("%s: %v, want the payload refused by its key", name, err)
		}
	}
	for name, c := range map[string]struct{ body, wantErr string }{
		"negative-secrets.json":    {`{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "secrets": -1}`, "secrets must not be negative"},
		"secret-payload-over.json": {`{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "secrets": 1, "secret_payload_bytes": 131073}`, "secret_payload_bytes must be between 0 and 131072"},
		"negative-secret-pad.json": {`{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "secrets": 1, "secret_payload_bytes": -1}`, "secret_payload_bytes must be between 0 and 131072"},
	} {
		path := filepath.Join(dir, name)
		if err := os.WriteFile(path, []byte(c.body), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := (config{profilePath: path, nodes: unsetCount, pods: unsetCount, events: unsetCount}).sizes(); err == nil || !strings.Contains(err.Error(), c.wantErr) {
			t.Errorf("%s: %v, want %q", name, err, c.wantErr)
		}
	}
	// A payload of exactly its limit is taken, the Pods' and the Secrets'.
	for name, c := range map[string]struct {
		body string
		want fakeapiserver.Sizes
	}{
		"largest-payload.json":    {`{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "pod_payload_bytes": 262144}`, fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1, PodPayloadBytes: fakeapiserver.MaxPodPayloadBytes}},
		"largest-secret-pad.json": {`{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "secrets": 1, "secret_payload_bytes": 131072}`, fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1, Secrets: 1, SecretPayloadBytes: fakeapiserver.MaxSecretPayloadBytes}},
	} {
		path := filepath.Join(dir, name)
		if err := os.WriteFile(path, []byte(c.body), 0o600); err != nil {
			t.Fatal(err)
		}
		if got, err := (config{profilePath: path, nodes: unsetCount, pods: unsetCount, events: unsetCount}).sizes(); err != nil || got != c.want {
			t.Errorf("%s: %+v, %v; want %+v", name, got, err, c.want)
		}
	}
	for name, body := range map[string]string{
		"unknown.json":   `{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1, "events": 1, "node_count": 1}`,
		"no-events.json": `{"nodes": 1, "pods": 1, "namespaces": 1, "services": 1}`,
		"not-json.json":  `nodes: 1`,
	} {
		path := filepath.Join(dir, name)
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := (config{profilePath: path, nodes: unsetCount, pods: unsetCount, events: unsetCount}).sizes(); err == nil {
			t.Errorf("%s: accepted, want an error", name)
		}
	}
	if _, err := (config{profilePath: filepath.Join(dir, "missing.json")}).sizes(); err == nil {
		t.Error("a profile file that does not exist: accepted, want an error")
	}
}

// listPage is the part of a list response the paging reads.
type listPage struct {
	Metadata struct {
		Continue string `json:"continue"`
	} `json:"metadata"`
	Items []json.RawMessage `json:"items"`
}

// serve prints the serving line for the listener it was given and then
// answers on it, with the page cache and without: each of the three
// resources, and the Secrets, pages to its count under the sweep's selector, which excludes
// nothing, and the run ends when its context does. The test reads the line
// before it sends anything, so it waits on the server and on no clock.
func TestServeAnswersOnTheGivenListenerUntilItsContextEnds(t *testing.T) {
	for name, pageCacheBytes := range map[string]int64{"replaying pages": defaultPageCacheBytes, "generating every page": 0} {
		t.Run(name, func(t *testing.T) { serveAndPage(t, pageCacheBytes) })
	}
}

func serveAndPage(t *testing.T, pageCacheBytes int64) {
	sizes := fakeapiserver.Sizes{Nodes: 7, Pods: 23, Events: 31, Secrets: 17, SecretPayloadBytes: 64}
	const pageLimit = 10
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stdout, stdoutWriter := io.Pipe()
	ended := make(chan error, 1)
	go func() {
		ended <- serve(ctx, listener, fakeapiserver.Options{Seed: 1, Sizes: sizes}, pageCacheBytes, stdoutWriter)
		_ = stdoutWriter.Close()
	}()
	line, err := bufio.NewReader(stdout).ReadString('\n')
	if err != nil {
		t.Fatalf("no serving line: %v (serve: %v)", err, <-ended)
	}
	if want := fmt.Sprintf("serving http://%s\n", listener.Addr()); line != want {
		t.Fatalf("serving line %q, want %q", line, want)
	}
	base := strings.TrimSuffix(strings.TrimPrefix(line, servingPrefix), "\n")
	client := &http.Client{Transport: &http.Transport{}}
	defer client.CloseIdleConnections()
	for path, count := range map[string]int{"/api/v1/nodes": sizes.Nodes, "/api/v1/pods": sizes.Pods, "/api/v1/events": sizes.Events, "/api/v1/secrets": sizes.Secrets} {
		served := 0
		token := ""
		for pages := 1; ; pages++ {
			query := url.Values{"limit": {fmt.Sprint(pageLimit)}, "fieldSelector": {"metadata.name!=saturation-caller-7"}}
			if token != "" {
				query.Set("continue", token)
			}
			resp, err := client.Get(base + path + "?" + query.Encode())
			if err != nil {
				t.Fatalf("%s, page %d: %v", path, pages, err)
			}
			body, err := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if err != nil || resp.StatusCode != http.StatusOK {
				t.Fatalf("%s, page %d: status %d, %v: %s", path, pages, resp.StatusCode, err, body)
			}
			var page listPage
			if err := json.Unmarshal(body, &page); err != nil {
				t.Fatalf("%s, page %d: %v", path, pages, err)
			}
			if page.Metadata.Continue != "" && len(page.Items) != pageLimit {
				t.Errorf("%s, page %d holds %d items before the last page, want %d", path, pages, len(page.Items), pageLimit)
			}
			served += len(page.Items)
			token = page.Metadata.Continue
			if token == "" {
				break
			}
			if pages > count {
				t.Fatalf("%s: still paging after %d pages of %d objects", path, pages, count)
			}
		}
		if served != count {
			t.Errorf("%s: %d objects over the pages, want %d", path, served, count)
		}
	}
	// What the cache does not hold is the fake's to answer: its discovery,
	// and a path it does not serve.
	for path, want := range map[string]int{"/api": http.StatusOK, "/api/v1/configmaps": http.StatusNotFound} {
		resp, err := client.Get(base + path)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != want {
			t.Errorf("%s: status %d, want %d", path, resp.StatusCode, want)
		}
	}
	cancel()
	if err := <-ended; err != nil {
		t.Errorf("serve returned %v once its context ended, want nil", err)
	}
	if _, err := listener.Accept(); err == nil {
		t.Error("the listener is still open after serve returned")
	}
}

// A listener that is closed before serve starts is an error, after the line:
// the caller that waits for the line sees the process exit non-zero.
func TestServeReturnsTheListenersError(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	if err := serve(context.Background(), listener, fakeapiserver.Options{Sizes: fakeapiserver.Sizes{Nodes: 1, Pods: 1, Events: 1}}, defaultPageCacheBytes, io.Discard); err == nil {
		t.Error("serve on a closed listener returned nil")
	}
}

// run's exit codes: 2 for a command line or a profile it refuses, with the
// reason on stderr and nothing on stdout; 1 when the address is taken; 0 for
// -h, and for a run that served until its context ended.
func TestRunExitCodes(t *testing.T) {
	taken, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer taken.Close()
	counts := []string{"--nodes", "3", "--pods", "4", "--events", "5"}
	for _, c := range []struct {
		name       string
		args       []string
		wantCode   int
		wantStderr string
	}{
		{"no listen address", counts, exitUsage, "--listen-addr is required"},
		{"an address that is not loopback", append([]string{"--listen-addr", "0.0.0.0:0"}, counts...), exitUsage, "loopback"},
		{"no counts", []string{"--listen-addr", "127.0.0.1:0"}, exitUsage, "either --profile or all of --nodes, --pods and --events"},
		{"an address already taken", append([]string{"--listen-addr", taken.Addr().String()}, counts...), exitFailure, "address already in use"},
		{"help", []string{"-h"}, 0, "-listen-addr"},
	} {
		t.Run(c.name, func(t *testing.T) {
			var stdout, stderr strings.Builder
			if code := run(context.Background(), c.args, &stdout, &stderr); code != c.wantCode {
				t.Errorf("exit code %d, want %d (stderr: %s)", code, c.wantCode, stderr.String())
			}
			if !strings.Contains(stderr.String(), c.wantStderr) {
				t.Errorf("stderr %q, want it to hold %q", stderr.String(), c.wantStderr)
			}
			if stdout.Len() != 0 {
				t.Errorf("stdout %q, want nothing: no serving line without a listener", stdout.String())
			}
		})
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stdout, stdoutWriter := io.Pipe()
	var stderr strings.Builder
	exited := make(chan int, 1)
	go func() {
		exited <- run(ctx, append([]string{"--listen-addr", "127.0.0.1:0"}, counts...), stdoutWriter, &stderr)
		_ = stdoutWriter.Close()
	}()
	line, err := bufio.NewReader(stdout).ReadString('\n')
	if err != nil || !strings.HasPrefix(line, servingPrefix+servingScheme+"127.0.0.1:") {
		t.Fatalf("serving line %q, %v (exit code %d, stderr %s)", line, err, <-exited, stderr.String())
	}
	resp, err := http.Get(strings.TrimSuffix(strings.TrimPrefix(line, servingPrefix), "\n") + "/api/v1/nodes")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Errorf("nodes: status %d, want 200", resp.StatusCode)
	}
	cancel()
	if code := <-exited; code != 0 {
		t.Errorf("exit code %d once the context ended, want 0 (stderr: %s)", code, stderr.String())
	}
}
