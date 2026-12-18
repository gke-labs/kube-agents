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
	"bytes"
	"compress/gzip"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"k8s.io/apimachinery/pkg/runtime"

	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
)

// cacheSizes gives several pages of each resource at cachePageLimit, and a
// Pod page well over the size from which a page is compressed.
var cacheSizes = fakeapiserver.Sizes{Nodes: 12, Pods: 250, Events: 230}

const cachePageLimit = 100

// answer is one response, its body as it came off the wire.
type answer struct {
	status          int
	contentType     string
	contentEncoding string
	vary            string
	// lengthHeader is the Content-Length header as sent, and chunked whether
	// the body came in chunks: the framing a proxy in front branches on.
	lengthHeader string
	chunked      bool
	body         []byte
}

// framing is how an answer's body was delimited, for a message.
func (a answer) framing() string {
	return fmt.Sprintf("Content-Length %q, chunked %t", a.lengthHeader, a.chunked)
}

// fakePair is one fake cluster served twice: as it is, the socketless
// handler on a listener with nothing in front, and behind a page cache of
// maxBytes.
type fakePair struct {
	fake   *fakeapiserver.Handler
	cache  *pageCache
	plain  string
	cached string
	client *http.Client
}

func startPair(t *testing.T, maxBytes int64) fakePair {
	t.Helper()
	fake := fakeapiserver.NewHandler(fakeapiserver.Options{Seed: 1, Sizes: cacheSizes})
	plain := httptest.NewServer(fake)
	t.Cleanup(plain.Close)
	cache := newPageCache(fake, fake.Generator(), maxBytes)
	cached := httptest.NewServer(cache)
	t.Cleanup(cached.Close)
	// No transparent gzip: the test sets Accept-Encoding itself and reads
	// the bytes that were sent.
	client := &http.Client{Transport: &http.Transport{DisableCompression: true}}
	t.Cleanup(client.CloseIdleConnections)
	return fakePair{fake: fake, cache: cache, plain: plain.URL, cached: cached.URL, client: client}
}

func (p fakePair) get(t *testing.T, base, pathAndQuery, accept string, gzipped bool) answer {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, base+pathAndQuery, nil)
	if err != nil {
		t.Fatal(err)
	}
	if accept != "" {
		req.Header.Set(headerAccept, accept)
	}
	if gzipped {
		req.Header.Set(headerAcceptEncoding, encodingGzip)
	}
	resp, err := p.client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return answer{
		status:          resp.StatusCode,
		contentType:     resp.Header.Get(headerContentType),
		contentEncoding: resp.Header.Get(headerContentEncoding),
		vary:            resp.Header.Get(headerVary),
		lengthHeader:    resp.Header.Get("Content-Length"),
		chunked:         len(resp.TransferEncoding) == 1 && resp.TransferEncoding[0] == "chunked",
		body:            body,
	}
}

func gunzip(t *testing.T, body []byte) []byte {
	t.Helper()
	zr, err := gzip.NewReader(bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	out, err := io.ReadAll(zr)
	if err != nil {
		t.Fatal(err)
	}
	return out
}

// pageQueries pages one resource through the uncached fake in JSON and
// returns each page's path and query, the continue tokens included, with
// extra laid over the first query.
func (p fakePair) pageQueries(t *testing.T, path string, extra url.Values) []string {
	t.Helper()
	var queries []string
	token := ""
	for {
		query := url.Values{"limit": {fmt.Sprint(cachePageLimit)}}
		for key, values := range extra {
			query[key] = values
		}
		if token != "" {
			query.Set("continue", token)
		}
		pathAndQuery := path + "?" + query.Encode()
		queries = append(queries, pathAndQuery)
		got := p.get(t, p.plain, pathAndQuery, runtime.ContentTypeJSON, false)
		var list struct {
			Metadata struct {
				Continue string `json:"continue"`
			} `json:"metadata"`
		}
		if err := json.Unmarshal(got.body, &list); err != nil || got.status != http.StatusOK {
			t.Fatalf("%s: status %d, %v", pathAndQuery, got.status, err)
		}
		if token = list.Metadata.Continue; token == "" {
			return queries
		}
		if len(queries) > cacheSizes.Pods {
			t.Fatalf("%s: still paging after %d pages", path, len(queries))
		}
	}
}

// Behind the cache every page of every resource is the fake's own bytes, in
// JSON and in protobuf, across continue tokens, the first time and replayed;
// a request that accepts gzip gets a page over the threshold compressed, and
// those bytes decompress to the fake's. The headers a proxy reads are the
// fake's too: the same Content-Type, no Content-Length where the fake sends
// none and the same framing, with Content-Encoding and Vary only as an API
// server adds them to a page over the threshold. Each page is taken from the
// fake once per wire format and compressed once, however often it is asked
// for.
func TestPageCacheReplaysTheFakesBytes(t *testing.T) {
	p := startPair(t, defaultPageCacheBytes)
	accepts := []string{"", runtime.ContentTypeJSON, runtime.ContentTypeProtobuf}
	var keys, compressible int64
	for _, path := range []string{nodesPath, podsPath, eventsPath} {
		queries := p.pageQueries(t, path, nil)
		if len(queries) < 2 && path != nodesPath {
			t.Fatalf("%s: one page, the continue tokens are not exercised", path)
		}
		for _, pathAndQuery := range queries {
			for _, accept := range accepts {
				keys++
				want := p.get(t, p.plain, pathAndQuery, accept, true)
				if want.status != http.StatusOK || want.contentEncoding != "" {
					t.Fatalf("the fake itself: %s as %q: status %d, encoding %q", pathAndQuery, accept, want.status, want.contentEncoding)
				}
				wantGzip := len(want.body) > gzipThresholdBytes
				wantVary := want.vary
				if wantGzip {
					compressible++
					wantVary = headerAcceptEncoding
					if !want.chunked || want.lengthHeader != "" {
						t.Fatalf("the fake itself: %s as %q: %s; a page this size is expected in chunks", pathAndQuery, accept, want.framing())
					}
				}
				for pass := 1; pass <= 2; pass++ {
					for _, asked := range []bool{false, true} {
						got := p.get(t, p.cached, pathAndQuery, accept, asked)
						body := got.body
						if asked && wantGzip {
							if got.contentEncoding != encodingGzip {
								t.Fatalf("%s as %q, pass %d: %d bytes sent with encoding %q to a request that accepts gzip", pathAndQuery, accept, pass, len(want.body), got.contentEncoding)
							}
							body = gunzip(t, got.body)
						} else if got.contentEncoding != "" {
							t.Errorf("%s as %q, pass %d, gzip accepted %t: encoding %q, want none", pathAndQuery, accept, pass, asked, got.contentEncoding)
						}
						if got.vary != wantVary {
							t.Errorf("%s as %q, pass %d, gzip accepted %t: Vary %q, want %q", pathAndQuery, accept, pass, asked, got.vary, wantVary)
						}
						// Identity bytes are framed as the fake frames them; compressed
						// ones are a page over the threshold, sent in chunks like it.
						if got.lengthHeader != want.lengthHeader && (got.contentEncoding == "" || got.lengthHeader != "") {
							t.Errorf("%s as %q, pass %d, gzip accepted %t: %s; the fake sends %s", pathAndQuery, accept, pass, asked, got.framing(), want.framing())
						}
						if got.chunked != want.chunked {
							t.Errorf("%s as %q, pass %d, gzip accepted %t: %s; the fake sends %s", pathAndQuery, accept, pass, asked, got.framing(), want.framing())
						}
						if got.status != want.status || got.contentType != want.contentType || !bytes.Equal(body, want.body) {
							t.Errorf("%s as %q, pass %d, gzip accepted %t: status %d, type %q, %d bytes; the fake answers status %d, type %q, %d bytes", pathAndQuery, accept, pass, asked, got.status, got.contentType, len(body), want.status, want.contentType, len(want.body))
						}
					}
				}
			}
		}
	}
	if compressible == 0 {
		t.Fatalf("no page is over %d bytes, so no answer was compressed", gzipThresholdBytes)
	}
	if fills, compressions := p.cache.fills.Load(), p.cache.compressions.Load(); fills != keys || compressions != compressible {
		t.Errorf("%d pages taken from the fake and %d compressed; want one each for the %d distinct pages and the %d over the threshold", fills, compressions, keys, compressible)
	}
}

// A profile with a Pod payload is served padded, and replayed like any other
// page: the sweep's page of padded Pods, under two callers' selectors, is
// generated once, and its gzip stays over the 2 MiB an entry of the proxy's
// response cache may hold (DefaultCacheMaxEntryBytes in k8s-api-proxy), which
// is what a sweep on such a profile is run for.
func TestPageCacheReplaysPaddedPodsOverTheProxysCacheEntrySize(t *testing.T) {
	const (
		payloadBytes         = 48 << 10
		proxyCacheEntryBytes = 2 << 20
		acceptJSON           = "application/json"
	)
	sizes := cacheSizes
	sizes.PodPayloadBytes = payloadBytes
	fake := fakeapiserver.NewHandler(fakeapiserver.Options{Seed: 1, Sizes: sizes})
	cache := newPageCache(fake, fake.Generator(), defaultPageCacheBytes)
	cached := httptest.NewServer(cache)
	t.Cleanup(cached.Close)
	client := &http.Client{Transport: &http.Transport{DisableCompression: true}}
	t.Cleanup(client.CloseIdleConnections)
	pair := fakePair{fake: fake, cache: cache, cached: cached.URL, client: client}

	page := func(caller int) string {
		return podsPath + "?" + url.Values{"limit": {fmt.Sprint(cachePageLimit)}, paramFieldSelector: {fmt.Sprintf("metadata.name!=saturation-caller-%d", caller)}}.Encode()
	}
	identity := pair.get(t, pair.cached, page(1), acceptJSON, false)
	if identity.status != http.StatusOK || len(identity.body) < cachePageLimit*payloadBytes {
		t.Fatalf("the padded page: status %d, %d bytes; want 200 and at least the %d bytes of padding", identity.status, len(identity.body), cachePageLimit*payloadBytes)
	}
	zipped := pair.get(t, pair.cached, page(2), acceptJSON, true)
	if zipped.contentEncoding != encodingGzip {
		t.Fatalf("Content-Encoding %q for a request that accepts gzip, want gzip", zipped.contentEncoding)
	}
	if len(zipped.body) <= proxyCacheEntryBytes {
		t.Errorf("the padded page is %d bytes in gzip, want over the proxy's %d a cache entry", len(zipped.body), proxyCacheEntryBytes)
	}
	if !bytes.Equal(gunzip(t, zipped.body), identity.body) {
		t.Error("the gzip of the padded page does not inflate to the page")
	}
	if fills, compressions := cache.fills.Load(), cache.compressions.Load(); fills != 1 || compressions != 1 {
		t.Errorf("%d fills and %d compressions for two callers of one padded page, want one of each", fills, compressions)
	}
	t.Logf("a page of %d padded Pods: %d bytes of JSON, %d in gzip", cachePageLimit, len(identity.body), len(zipped.body))
}

// The sweep's callers each send a selector of their own that excludes
// nothing. All of them, on every page, are one cached page each, with the
// bytes the fake gives any of them; requests that arrive together take one
// answer. A selector that names an object is not cached and still leaves
// the object out, and what the cache leaves alone is the fake's to answer.
func TestPageCacheSharesOnePageAmongSelectorsThatExcludeNothing(t *testing.T) {
	p := startPair(t, defaultPageCacheBytes)
	selector := func(name string) url.Values { return url.Values{paramFieldSelector: {fieldName + "!=" + name}} }
	queries := p.pageQueries(t, podsPath, selector("saturation-caller-0"))
	if len(queries) < 2 {
		t.Fatal("one page of pods, the continue tokens are not exercised")
	}
	const callers = 8
	// The one fill of a page is held until every caller has found the page,
	// so the callers do arrive together: a second fill would show.
	arrivals := make(chan struct{}, callers)
	p.cache.arrived = func() { arrivals <- struct{}{} }
	p.cache.filling = func() {
		for i := 0; i < callers; i++ {
			<-arrivals
		}
	}
	for _, pathAndQuery := range queries {
		want := p.get(t, p.plain, pathAndQuery, "", false)
		var wait sync.WaitGroup
		answers := make([]answer, callers)
		for i := 0; i < callers; i++ {
			wait.Add(1)
			go func(i int) {
				defer wait.Done()
				own := strings.Replace(pathAndQuery, "saturation-caller-0", fmt.Sprintf("saturation-caller-%d", i), 1)
				answers[i] = p.get(t, p.cached, own, "", false)
			}(i)
		}
		wait.Wait()
		for i, got := range answers {
			if got.status != http.StatusOK || !bytes.Equal(got.body, want.body) {
				t.Errorf("%s, caller %d: status %d, %d bytes; the fake answers %d bytes", pathAndQuery, i, got.status, len(got.body), len(want.body))
			}
		}
	}
	if fills := p.cache.fills.Load(); fills != int64(len(queries)) {
		t.Errorf("%d pages taken from the fake for %d callers over %d pages; want one a page", fills, callers, len(queries))
	}
	p.cache.arrived, p.cache.filling = nil, nil

	fills := p.cache.fills.Load()
	named, _ := p.fake.Generator().PodName(3)
	pathAndQuery := podsPath + "?" + selector(named).Encode()
	for pass := 1; pass <= 2; pass++ {
		got, want := p.get(t, p.cached, pathAndQuery, "", true), p.get(t, p.plain, pathAndQuery, "", false)
		if got.status != http.StatusOK || got.contentEncoding != "" || !bytes.Equal(got.body, want.body) {
			t.Errorf("a selector that names pod %s, pass %d: status %d, encoding %q, %d bytes; the fake answers %d bytes", named, pass, got.status, got.contentEncoding, len(got.body), len(want.body))
		}
		if bytes.Contains(got.body, []byte(`"name":"`+named+`"`)) {
			t.Errorf("a selector that names pod %s, pass %d: the pod is in the answer", named, pass)
		}
	}
	if got := p.get(t, p.cached, podsPath+"?fieldSelector=spec.nodeName%3Dx", "", false); got.status != http.StatusBadRequest {
		t.Errorf("a selector the fake refuses: status %d through the cache, want 400", got.status)
	}
	if after := p.cache.fills.Load(); after != fills {
		t.Errorf("%d pages taken for the cache by requests it leaves to the fake", after-fills)
	}
	for name, req := range map[string]*http.Request{
		"a watch":                   httptest.NewRequest(http.MethodGet, podsPath+"?watch=true", nil),
		"a write":                   httptest.NewRequest(http.MethodPost, podsPath, nil),
		"another path":              httptest.NewRequest(http.MethodGet, "/api/v1/namespaces", nil),
		"two selectors":             httptest.NewRequest(http.MethodGet, podsPath+"?fieldSelector=metadata.name%21%3Da&fieldSelector=metadata.name%21%3Db", nil),
		"a selector with two terms": httptest.NewRequest(http.MethodGet, podsPath+"?fieldSelector=metadata.name%21%3Da%2Cmetadata.name%21%3Db", nil),
		"a selector that equals":    httptest.NewRequest(http.MethodGet, podsPath+"?fieldSelector=metadata.name%3Da", nil),
		"a node's name on nodes":    httptest.NewRequest(http.MethodGet, nodesPath+"?fieldSelector=metadata.name%21%3D"+p.fake.Generator().NodeName(0), nil),
	} {
		if key, ok := p.cache.key(req); ok {
			t.Errorf("%s has the cache key %q, want it left to the fake", name, key)
		}
	}
	// A name is an object's only on its own resource: a Node's name excludes nothing from Pods.
	other := httptest.NewRequest(http.MethodGet, podsPath+"?fieldSelector=metadata.name%21%3D"+p.fake.Generator().NodeName(0), nil)
	none := httptest.NewRequest(http.MethodGet, podsPath+"?fieldSelector=metadata.name%21%3Dsaturation-caller-5", nil)
	otherKey, otherOK := p.cache.key(other)
	noneKey, noneOK := p.cache.key(none)
	if !otherOK || !noneOK || otherKey != noneKey {
		t.Errorf("keys %q (%t) and %q (%t), want one key for two selectors that exclude no pod", otherKey, otherOK, noneKey, noneOK)
	}
}

// The cache keeps no more than its allowance: a page that does not fit is
// answered, with the fake's bytes, and taken from the fake again the next
// time, while a page that fits is taken once.
func TestPageCacheKeepsNoMoreThanItsAllowance(t *testing.T) {
	probe := startPair(t, defaultPageCacheBytes)
	queries := probe.pageQueries(t, podsPath, nil)
	first := probe.get(t, probe.plain, queries[0], "", false)
	second := probe.get(t, probe.plain, queries[1], "", false)
	allowance := int64(len(first.body) + len(second.body)/2)

	p := startPair(t, allowance)
	var logged logLines
	p.cache.logf = logged.printf
	for pass := 1; pass <= 3; pass++ {
		for i, want := range []answer{first, second} {
			if got := p.get(t, p.cached, queries[i], "", false); !bytes.Equal(got.body, want.body) {
				t.Errorf("page %d, pass %d: %d bytes, the fake answers %d", i, pass, len(got.body), len(want.body))
			}
		}
	}
	if fills := p.cache.fills.Load(); fills != 1+3 {
		t.Errorf("%d pages taken from the fake; want the first once and the second, which does not fit, on each of three passes", fills)
	}
	p.cache.mu.Lock()
	used, pages := p.cache.used, len(p.cache.pages)
	p.cache.mu.Unlock()
	if used != int64(len(first.body)) || pages != 1 {
		t.Errorf("the cache holds %d bytes in %d pages under an allowance of %d; want the first page's %d alone", used, pages, allowance, len(first.body))
	}

	if lines := logged.all(); len(lines) != 1 || !strings.Contains(lines[0], "the page cache is full") || !strings.Contains(lines[0], fmt.Sprint(len(second.body))) {
		t.Errorf("logged %q; want one line, for the first page refused, with its %d bytes", lines, len(second.body))
	}

	// A page that is not kept takes nothing for its compressed copy either:
	// it is compressed for each request that asks, and the allowance stays
	// as it was.
	none := startPair(t, 1)
	none.cache.logf = (&logLines{}).printf
	for pass := 1; pass <= 2; pass++ {
		if got := none.get(t, none.cached, queries[0], "", true); got.contentEncoding != encodingGzip || !bytes.Equal(gunzip(t, got.body), first.body) {
			t.Errorf("a page that does not fit, compressed, pass %d: encoding %q, or not the fake's bytes", pass, got.contentEncoding)
		}
	}
	none.cache.mu.Lock()
	used, pages = none.cache.used, len(none.cache.pages)
	none.cache.mu.Unlock()
	if fills, compressions := none.cache.fills.Load(), none.cache.compressions.Load(); used != 0 || pages != 0 || fills != 2 || compressions != 2 {
		t.Errorf("an allowance of one byte holds %d bytes in %d pages after %d fills and %d compressions; want nothing held, and a fill and a compression a request", used, pages, fills, compressions)
	}

	// The compressed copy is under the same allowance: with room for the
	// page alone it is made for each request that asks and not kept.
	full := startPair(t, int64(len(first.body)))
	for pass := 1; pass <= 2; pass++ {
		if got := full.get(t, full.cached, queries[0], "", true); got.contentEncoding != encodingGzip || !bytes.Equal(gunzip(t, got.body), first.body) {
			t.Errorf("the first page compressed, pass %d: encoding %q, or not the fake's bytes", pass, got.contentEncoding)
		}
	}
	full.cache.mu.Lock()
	used = full.cache.used
	full.cache.mu.Unlock()
	if fills, compressions := full.cache.fills.Load(), full.cache.compressions.Load(); fills != 1 || compressions != 2 || used != int64(len(first.body)) {
		t.Errorf("%d pages taken, %d compressions, %d bytes held; want the page taken once and held alone, and a compression a request", fills, compressions, used)
	}
}

// logLines collects what the cache logs.
type logLines struct {
	mu    sync.Mutex
	lines []string
}

func (l *logLines) printf(format string, args ...any) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.lines = append(l.lines, fmt.Sprintf(format, args...))
}

func (l *logLines) all() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]string(nil), l.lines...)
}

// A panic in the fake while a page is taken does not stay with the page:
// that request is answered 500, the panic is logged, and the next request
// for the page asks the fake again and is answered.
func TestPageCacheDoesNotKeepAPanic(t *testing.T) {
	fake := fakeapiserver.NewHandler(fakeapiserver.Options{Seed: 1, Sizes: cacheSizes})
	plain := httptest.NewServer(fake)
	t.Cleanup(plain.Close)
	var calls atomic.Int64
	once := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) == 1 {
			panic("the first answer fails")
		}
		fake.ServeHTTP(w, r)
	})
	cache := newPageCache(once, fake.Generator(), defaultPageCacheBytes)
	var logged logLines
	cache.logf = logged.printf
	cached := httptest.NewServer(cache)
	t.Cleanup(cached.Close)
	p := fakePair{fake: fake, cache: cache, plain: plain.URL, cached: cached.URL, client: &http.Client{Transport: &http.Transport{DisableCompression: true}}}
	t.Cleanup(p.client.CloseIdleConnections)

	pathAndQuery := nodesPath + "?limit=5"
	if got := p.get(t, p.cached, pathAndQuery, "", false); got.status != http.StatusInternalServerError || !strings.Contains(string(got.body), fillPanicMessage) {
		t.Fatalf("the request whose fill panicked: status %d, body %q; want a 500 that says so", got.status, got.body)
	}
	want := p.get(t, p.plain, pathAndQuery, "", false)
	for pass := 1; pass <= 2; pass++ {
		if got := p.get(t, p.cached, pathAndQuery, "", false); got.status != http.StatusOK || !bytes.Equal(got.body, want.body) {
			t.Errorf("request %d after the panic: status %d, %d bytes; the fake answers %d bytes", pass, got.status, len(got.body), len(want.body))
		}
	}
	if fills := cache.fills.Load(); fills != 1 || calls.Load() != 2 {
		t.Errorf("%d pages taken in %d calls of the fake; want the panic, then one page taken and replayed", fills, calls.Load())
	}
	if lines := logged.all(); len(lines) != 1 || !strings.Contains(lines[0], "panicked") || !strings.Contains(lines[0], pathAndQuery) {
		t.Errorf("logged %q; want one line naming the panic and the request", lines)
	}
}

// Gzip is sent to a request that asks for it and to no other: an entry that
// weighs gzip at zero refuses it, and identity or a wildcard does not ask.
func TestAcceptsGzip(t *testing.T) {
	for header, want := range map[string]bool{
		"gzip":                     true,
		"GZIP":                     true,
		"gzip, deflate, br":        true,
		"deflate, gzip;q=0.5":      true,
		"gzip; q=1.0":              true,
		"gzip;q=0":                 false,
		"gzip; Q=0.0":              false,
		"br, gzip;q=0, deflate":    false,
		"identity":                 false,
		"identity;q=1, *;q=0":      false,
		"*":                        false,
		"":                         false,
		"deflate":                  false,
		"x-gzip-like, notgzip":     false,
		"gzip;q=abc":               true,
		"deflate;q=0, gzip;q=0.01": true,
	} {
		if got := acceptsGzip(header); got != want {
			t.Errorf("Accept-Encoding %q: gzip accepted %t, want %t", header, got, want)
		}
	}
}

// The sweep's Secret read reaches the fake as k8s-api-proxy forwards it: the
// Accept header the proxy sets for a Secret list, and each caller's selector.
// The cache answers every caller from one page, taken from the fake once,
// and that page is the metadata list, which carries the padding and no data.
func TestPageCacheReplaysTheSecretPageTheProxyAsksFor(t *testing.T) {
	const (
		payloadBytes = 4 << 10
		proxyAccept  = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"
		callers      = 5
	)
	sizes := cacheSizes
	sizes.Secrets, sizes.SecretPayloadBytes = 2*cachePageLimit, payloadBytes
	fake := fakeapiserver.NewHandler(fakeapiserver.Options{Seed: 1, Sizes: sizes})
	cache := newPageCache(fake, fake.Generator(), defaultPageCacheBytes)
	var first []byte
	for caller := 0; caller < callers; caller++ {
		query := url.Values{"limit": {fmt.Sprint(cachePageLimit)}, paramFieldSelector: {fmt.Sprintf("metadata.name!=saturation-caller-%d", caller)}}
		req := httptest.NewRequest(http.MethodGet, redactedKindPath+"?"+query.Encode(), nil)
		req.Header.Set(headerAccept, proxyAccept)
		rec := httptest.NewRecorder()
		cache.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK || rec.Header().Get(headerContentType) != proxyAccept {
			t.Fatalf("caller %d: status %d as %q, want 200 as the metadata list", caller, rec.Code, rec.Header().Get(headerContentType))
		}
		if caller == 0 {
			first = rec.Body.Bytes()
		} else if !bytes.Equal(rec.Body.Bytes(), first) {
			t.Errorf("caller %d was sent a page that differs from the first caller's", caller)
		}
	}
	if got := cache.fills.Load(); got != 1 {
		t.Errorf("the fake was asked %d times for %d callers, want once", got, callers)
	}
	if len(first) < cachePageLimit*payloadBytes || bytes.Contains(first, []byte(`"data"`)) {
		t.Errorf("the page is %d bytes, want at least the padding of %d Secrets and no data field", len(first), cachePageLimit)
	}
	// A name that is a Secret's is the fake's to filter, not the cache's.
	named := httptest.NewRequest(http.MethodGet, redactedKindPath+"?fieldSelector="+url.QueryEscape("metadata.name!="+fake.Generator().Secret(0).Name), nil)
	if _, replayed := cache.key(named); replayed {
		t.Error("a selector that names a Secret is answered from the cache")
	}
}
