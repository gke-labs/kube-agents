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

// Command kwok-fake-upstream serves one fake cluster
// (pkg/fakeapiserver) on a loopback address until it is
// signalled: core Nodes, Pods and Events at the counts of a scale-lane
// profile, the Pods padded as the profile's pod_payload_bytes asks, and the
// Secrets of a profile that sets secrets, padded in their annotations as its
// secret_payload_bytes asks. It is
// the upstream the scale lane's saturation sweep (tests/scale/kwok) puts
// behind k8s-api-proxy when the sweep is to load the proxy and not an API
// server: plain HTTP, no authentication and no authorization. The cluster
// never changes, so a list page is
// generated and encoded the first time it is asked for and its bytes are
// replayed after that (pagecache.go), compressed for a request that accepts
// gzip as an API server compresses them. It prints one line once its
// listener is open, `serving <URL>`, and nothing else on stdout.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
)

const (
	programName = "kwok-fake-upstream"

	// The flags. The three counts are also keys of a profile file.
	flagListenAddr     = "listen-addr"
	flagProfile        = "profile"
	flagNodes          = "nodes"
	flagPods           = "pods"
	flagEvents         = "events"
	flagSeed           = "seed"
	flagPageCacheBytes = "page-cache-bytes"
	// flagPrefix is how a message names a flag.
	flagPrefix = "--"
	// podPayloadKey is a profile key that is not a count, and has no flag:
	// bytes of padding on every Pod, as kwok-seed adds them.
	podPayloadKey = "pod_payload_bytes"
	// secretsKey and secretPayloadKey are the two profile keys kwok-seed
	// refuses: how many Secrets the fake serves, and the bytes of annotation
	// values on each. No flag sets either.
	secretsKey       = "secrets"
	secretPayloadKey = "secret_payload_bytes"

	// defaultSeed is kwok-seed's, so with one profile the fake serves the
	// generator's objects the seeder starts from, before the seeder moves
	// them into its namespaces and drops the Pods' ownerReferences and
	// status.
	defaultSeed = 0
	// unsetCount is a count flag left alone: the profile's count stands.
	unsetCount = -1
	// defaultPageCacheBytes holds the sweep's working set: its callers read
	// the first page of each of the three resources and no other, and the
	// script's calibration reads ask for the same three under the same
	// keys, each kept as JSON and as gzip. That is a few MiB together on
	// the smoke profile and about 47 MiB with the padded Pods of
	// smoke-heavy (27.0 MiB of JSON for the Pods page as one run read it,
	// and its gzip). At the largest payload a profile may set the Pods
	// page comes to about 129 MiB of JSON and, where gzip keeps three
	// quarters of it, about 97 MiB more: computed, and inside this
	// allowance. The cache is not all the process holds: generating and
	// encoding a page takes memory of its own while it lasts.
	defaultPageCacheBytes = 256 << 20

	// servingLineFormat is the one line on stdout, written once the listener
	// is open: a caller waits for it and then connects. saturation.sh holds
	// the prefix, and tests/test_scale_lane_wiring.py reads both sides.
	servingPrefix     = "serving "
	servingScheme     = "http://"
	servingLineFormat = servingPrefix + servingScheme + "%s\n"

	// listenNetwork is what the listener is opened on.
	listenNetwork = "tcp"
	// localhostName is the one host name --listen-addr takes beside a
	// loopback IP.
	localhostName = "localhost"
	// The port of --listen-addr as strconv reads it: decimal, sixteen bits.
	portBase = 10
	portBits = 16

	// readHeaderTimeout bounds a connection that sends no request; the
	// callers are on loopback and send theirs at once.
	readHeaderTimeout = 10 * time.Second

	exitFailure = 1
	exitUsage   = 2
)

// config is the command line, parsed.
type config struct {
	listenAddr     string
	profilePath    string
	nodes          int
	pods           int
	events         int
	seed           int64
	pageCacheBytes int64
}

// profile is a scale-lane profile file (tests/scale/kwok/profiles/*.json) as
// kwok-seed reads it: the same keys, so an unknown one fails here as it does
// there. The fake serves three of the five counts, and pads its Pods with
// PodPayloadBytes as the seeder pads the ones it creates; Namespaces and
// Services are read and not served. Secrets and SecretPayloadBytes are the
// fake's alone: it serves that many Secrets, each padded in its annotations,
// and kwok-seed refuses a profile that sets either.
// tests/test_scale_lane_wiring.py holds the keys to kwok-seed's.
type profile struct {
	Nodes              int `json:"nodes"`
	Pods               int `json:"pods"`
	Namespaces         int `json:"namespaces"`
	Services           int `json:"services"`
	Events             int `json:"events"`
	PodPayloadBytes    int `json:"pod_payload_bytes,omitempty"`
	Secrets            int `json:"secrets,omitempty"`
	SecretPayloadBytes int `json:"secret_payload_bytes,omitempty"`
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	os.Exit(run(ctx, os.Args[1:], os.Stdout, os.Stderr))
}

// run is the command: it serves until ctx is done and returns the exit
// code. Zero for a run that served and was ended, and for -h; exitUsage for
// a command line or a profile it refuses; exitFailure when it cannot listen
// or the listener fails.
func run(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	cfg, err := parseFlags(args, stderr)
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		fmt.Fprintln(stderr, programName+": "+err.Error())
		return exitUsage
	}
	sizes, err := cfg.sizes()
	if err != nil {
		fmt.Fprintln(stderr, programName+": "+err.Error())
		return exitUsage
	}
	listener, err := net.Listen(listenNetwork, cfg.listenAddr)
	if err != nil {
		fmt.Fprintln(stderr, programName+": "+err.Error())
		return exitFailure
	}
	if err := serve(ctx, listener, fakeapiserver.Options{Seed: cfg.seed, Sizes: sizes}, cfg.pageCacheBytes, stdout); err != nil {
		fmt.Fprintln(stderr, programName+": "+err.Error())
		return exitFailure
	}
	return 0
}

// parseFlags parses args into a config whose flags are valid by themselves;
// usage and flag errors go to output. The counts are resolved by sizes,
// which reads the profile.
func parseFlags(args []string, output io.Writer) (config, error) {
	var cfg config
	fs := flag.NewFlagSet(programName, flag.ContinueOnError)
	fs.SetOutput(output)
	fs.StringVar(&cfg.listenAddr, flagListenAddr, "", "loopback address and port to serve on, e.g. 127.0.0.1:18445; port 0 picks a free one, which the serving line names (required)")
	fs.StringVar(&cfg.profilePath, flagProfile, "", "scale-lane profile JSON whose nodes, pods and events counts the fake serves, as kwok-seed reads it, its Pods padded by the profile's pod_payload_bytes; a profile may also set secrets and secret_payload_bytes, the Secrets the fake serves and the bytes of annotation values on each, which kwok-seed refuses")
	fs.IntVar(&cfg.nodes, flagNodes, unsetCount, "nodes count; overrides the profile's")
	fs.IntVar(&cfg.pods, flagPods, unsetCount, "pods count; overrides the profile's")
	fs.IntVar(&cfg.events, flagEvents, unsetCount, "events count; overrides the profile's")
	fs.Int64Var(&cfg.seed, flagSeed, defaultSeed, "generator seed; one seed gives one set of objects, and kwok-seed's default is the same")
	fs.Int64Var(&cfg.pageCacheBytes, flagPageCacheBytes, defaultPageCacheBytes, "most bytes of encoded list pages kept for replay: each page as the fake first answered it, per wire format, and its gzip once a request asked for it; a page that does not fit is generated every time, and 0 keeps none and compresses nothing")
	if err := fs.Parse(args); err != nil {
		return config{}, err
	}
	if fs.NArg() > 0 {
		return config{}, fmt.Errorf("unexpected argument %q", fs.Arg(0))
	}
	set := map[string]bool{}
	fs.Visit(func(f *flag.Flag) { set[f.Name] = true })
	if err := cfg.validate(set); err != nil {
		return config{}, err
	}
	return cfg, nil
}

// validate rejects a listen address that is not a loopback host and a port,
// a count flag given a value of zero or less, the value that stands for a
// flag left alone included, and a negative cache size. set names the flags
// the command line gave. Nothing here is authenticated, so the listener
// stays on loopback.
func (c config) validate(set map[string]bool) error {
	if c.listenAddr == "" {
		return errors.New(flagPrefix + flagListenAddr + " is required")
	}
	host, port, err := net.SplitHostPort(c.listenAddr)
	if err != nil {
		return fmt.Errorf("%s%s %q is not host:port: %w", flagPrefix, flagListenAddr, c.listenAddr, err)
	}
	if ip := net.ParseIP(host); host != localhostName && (ip == nil || !ip.IsLoopback()) {
		return fmt.Errorf("%s%s %q must name a loopback address (127.0.0.1, ::1 or %s): the fake authenticates nothing", flagPrefix, flagListenAddr, c.listenAddr, localhostName)
	}
	if _, err := strconv.ParseUint(port, portBase, portBits); err != nil {
		return fmt.Errorf("%s%s %q: the port must be a number from 0 to 65535", flagPrefix, flagListenAddr, c.listenAddr)
	}
	for _, count := range c.counts() {
		if set[count.name] && count.value <= 0 {
			return fmt.Errorf("%s%s must be greater than zero, got %d", flagPrefix, count.name, count.value)
		}
	}
	if c.pageCacheBytes < 0 {
		return fmt.Errorf("%s%s must not be negative, got %d", flagPrefix, flagPageCacheBytes, c.pageCacheBytes)
	}
	return nil
}

// count is one count flag with the value it holds.
type count struct {
	name  string
	value int
}

// counts lists the count flags in the order a message names them.
func (c config) counts() []count {
	return []count{{flagNodes, c.nodes}, {flagPods, c.pods}, {flagEvents, c.events}}
}

// loadProfile reads a profile file. An unknown key is an error, as it is for
// kwok-seed.
func loadProfile(path string) (profile, error) {
	raw, err := os.ReadFile(path) // #nosec G304 -- the profile the command line names; reading it is the point
	if err != nil {
		return profile{}, fmt.Errorf("profile: %w", err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var p profile
	if err := dec.Decode(&p); err != nil {
		return profile{}, fmt.Errorf("profile %s: %w", path, err)
	}
	return p, nil
}

// sizes is what the fake serves: the profile's nodes, pods and events, the
// three counts kwok-seed hands the generator, each replaced by its flag when
// that was set, and the profile's Pod payload, which the generator pads
// every Pod with as kwok-seed pads the ones it creates. The rules are
// kwok-seed's for the same values: each count greater than zero, since Pods
// run on a Node and Events concern a Pod by index modulo the counts, at
// least as many Pods as Nodes, and a payload from zero to the seeder's
// limit, so a profile the seeder refuses is refused here, but for one that
// sets the profile's Secrets or their payload, which only the fake serves.
func (c config) sizes() (fakeapiserver.Sizes, error) {
	var p profile
	if c.profilePath != "" {
		loaded, err := loadProfile(c.profilePath)
		if err != nil {
			return fakeapiserver.Sizes{}, err
		}
		p = loaded
	} else if c.nodes == unsetCount || c.pods == unsetCount || c.events == unsetCount {
		return fakeapiserver.Sizes{}, fmt.Errorf("either %[1]s%[2]s or all of %[1]s%[3]s, %[1]s%[4]s and %[1]s%[5]s are required", flagPrefix, flagProfile, flagNodes, flagPods, flagEvents)
	}
	sizes := fakeapiserver.Sizes{Nodes: p.Nodes, Pods: p.Pods, Events: p.Events}
	sizes.PodPayloadBytes = p.PodPayloadBytes
	sizes.Secrets, sizes.SecretPayloadBytes = p.Secrets, p.SecretPayloadBytes
	if c.nodes != unsetCount {
		sizes.Nodes = c.nodes
	}
	if c.pods != unsetCount {
		sizes.Pods = c.pods
	}
	if c.events != unsetCount {
		sizes.Events = c.events
	}
	for _, resolved := range []count{{flagNodes, sizes.Nodes}, {flagPods, sizes.Pods}, {flagEvents, sizes.Events}} {
		if resolved.value <= 0 {
			return fakeapiserver.Sizes{}, fmt.Errorf("%s must be greater than zero, got %d", resolved.name, resolved.value)
		}
	}
	if sizes.Pods < sizes.Nodes {
		return fakeapiserver.Sizes{}, fmt.Errorf("%s (%d) must be at least %s (%d), as kwok-seed requires", flagPods, sizes.Pods, flagNodes, sizes.Nodes)
	}
	if sizes.PodPayloadBytes < 0 || sizes.PodPayloadBytes > fakeapiserver.MaxPodPayloadBytes {
		return fakeapiserver.Sizes{}, fmt.Errorf("%s must be between 0 and %d, got %d, as kwok-seed requires", podPayloadKey, fakeapiserver.MaxPodPayloadBytes, sizes.PodPayloadBytes)
	}
	if sizes.Secrets < 0 {
		return fakeapiserver.Sizes{}, fmt.Errorf("%s must not be negative, got %d", secretsKey, sizes.Secrets)
	}
	if sizes.SecretPayloadBytes < 0 || sizes.SecretPayloadBytes > fakeapiserver.MaxSecretPayloadBytes {
		return fakeapiserver.Sizes{}, fmt.Errorf("%s must be between 0 and %d, got %d", secretPayloadKey, fakeapiserver.MaxSecretPayloadBytes, sizes.SecretPayloadBytes)
	}
	return sizes, nil
}

// serve runs one fake cluster of opts on listener until ctx is done, and
// writes the serving line to stdout once the listener can take connections:
// it is open already, so a client that connects after the line is queued
// until Serve accepts it. The fake's handler is served here, on the
// listener the caller chose, behind a page cache of pageCacheBytes unless
// that is zero: fakeapiserver.NewHandler opens no listener of its own, and
// the sizes it is not given stay zero, so beside the three resources, and
// the Secrets of a profile that has them, it serves discovery and its
// default Namespaces and nothing else. Ending is
// abrupt on purpose: a request in flight when the signal arrives is cut,
// and nothing is kept that it could lose.
func serve(ctx context.Context, listener net.Listener, opts fakeapiserver.Options, pageCacheBytes int64, stdout io.Writer) error {
	fake := fakeapiserver.NewHandler(opts)
	var handler http.Handler = fake
	if pageCacheBytes > 0 {
		handler = newPageCache(handler, fake.Generator(), pageCacheBytes)
	}
	server := &http.Server{Handler: handler, ReadHeaderTimeout: readHeaderTimeout}
	if _, err := fmt.Fprintf(stdout, servingLineFormat, listener.Addr()); err != nil {
		_ = listener.Close()
		return fmt.Errorf("serving line: %w", err)
	}
	served := make(chan error, 1)
	go func() { served <- server.Serve(listener) }()
	select {
	case err := <-served:
		return err
	case <-ctx.Done():
	}
	_ = server.Close()
	<-served
	return nil
}
