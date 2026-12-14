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

// Command kwok-load reads pages through k8s-api-proxy from N concurrent
// workers that share one HTTP transport, and prints what it counted as one
// JSON object. It is the caller the scale lane (tests/scale/kwok) needs to
// load the proxy without spending the machine on the callers: a worker is a
// goroutine on a kept-alive connection, not a CLI process per read. A 429 is
// a refusal, waited out and retried as client-go does; the result tells the
// proxy's refusals from the API server's, and both from requests that were
// still refused once their retries were spent. The rate and the latencies it
// reports are of 2xx answers only.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const (
	programName = "kwok-load"

	defaultWorkers  = 16
	defaultDuration = 30 * time.Second
	// defaultMaxRetries is client-go's count for a request answered 429
	// with Retry-After, so a request here is refused for good where the
	// CLI's would be.
	defaultMaxRetries = 10
	// defaultRetryAfterCap is five of the proxy's one-second Retry-After: a
	// larger value from anything else on the path cannot park a worker for
	// a whole run.
	defaultRetryAfterCap = 5 * time.Second
	defaultAcceptGzip    = true
	defaultMaxRequests   = 0

	exitFailure = 1
	exitUsage   = 2
)

func main() {
	cfg, err := parseFlags(os.Args[1:], os.Stderr)
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			os.Exit(0)
		}
		fmt.Fprintln(os.Stderr, err)
		os.Exit(exitUsage)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	os.Exit(execute(ctx, cfg, os.Stdout, os.Stderr))
}

// execute runs cfg, writes the result to stdout as one JSON object and
// returns the exit code: zero unless the run could not start or not one
// request completed with a 2xx, so a caller that only reports can still read
// the JSON of a run in which every request was refused or failed.
func execute(ctx context.Context, cfg config, stdout, stderr io.Writer) int {
	r, err := run(ctx, cfg)
	if err != nil {
		fmt.Fprintln(stderr, err)
		return exitFailure
	}
	if err := json.NewEncoder(stdout).Encode(r); err != nil {
		fmt.Fprintln(stderr, err)
		return exitFailure
	}
	if r.ByStatusClass.Class2xx == 0 {
		fmt.Fprintln(stderr, "no request completed with a 2xx status")
		return exitFailure
	}
	return 0
}

// parseFlags parses args into a validated config; usage and flag errors go
// to output.
func parseFlags(args []string, output io.Writer) (config, error) {
	var cfg config
	fs := flag.NewFlagSet(programName, flag.ContinueOnError)
	fs.SetOutput(output)
	fs.StringVar(&cfg.baseURL, "base-url", "", "the proxy's URL with the cluster's path prefix, e.g. https://127.0.0.1:8443/clusters/<id> (required)")
	fs.Func("path", "a request path and query appended to --base-url, e.g. '/api/v1/pods?limit=500'; repeat for several, which a worker makes in order (required)", func(value string) error {
		cfg.paths = append(cfg.paths, value)
		return nil
	})
	fs.IntVar(&cfg.workers, "workers", defaultWorkers, "concurrent workers, each with one request in flight")
	fs.DurationVar(&cfg.duration, "duration", defaultDuration, "how long the workers run; a request in flight at the end is counted as cut off")
	fs.Int64Var(&cfg.maxRequests, "max-requests", defaultMaxRequests, "stop once this many requests have been started; 0 runs for the whole --duration")
	fs.StringVar(&cfg.tokenFile, "token-file", "", "file holding a bearer token to send; empty sends none")
	fs.StringVar(&cfg.caFile, "ca-file", "", "PEM CA bundle that verifies the proxy's certificate; empty uses the system roots")
	fs.StringVar(&cfg.distinctQuery, "distinct-query", "", "query parameter appended to every request with the worker's index after it, e.g. 'fieldSelector=metadata.name%21%3Dkwok-load-worker-', so the proxy cannot coalesce the workers' reads; empty sends every worker the same request")
	fs.BoolVar(&cfg.acceptGzip, "accept-gzip", defaultAcceptGzip, "send Accept-Encoding: gzip as the CLI does; the body is discarded undecoded either way")
	fs.IntVar(&cfg.maxRetries, "max-retries", defaultMaxRetries, "times one request is sent again after a 429")
	fs.DurationVar(&cfg.retryAfterCap, "retry-after-cap", defaultRetryAfterCap, "longest a 429's Retry-After is waited out")
	if err := fs.Parse(args); err != nil {
		return config{}, err
	}
	if fs.NArg() > 0 {
		return config{}, fmt.Errorf("unexpected argument %q", fs.Arg(0))
	}
	if err := cfg.validate(); err != nil {
		return config{}, err
	}
	return cfg, nil
}
