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
	"fmt"
	"log"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"

	"k8s.io/apimachinery/pkg/fields"
	"k8s.io/apimachinery/pkg/selection"

	"github.com/gke-labs/kube-agents/k8s-operator/pkg/fakeapiserver"
)

// The page cache. The fake cluster this command serves never changes: nothing
// adds an Event, expires a version or arms a throttle. A list page is then a
// function of the request alone, so the cache keeps the bytes the fake
// answered the first time and replays them: generating and encoding a page is
// paid once a page, not once a request. It wraps the fake's handler here and
// is no part of fakeapiserver, whose other users change their clusters and
// get every answer generated.
const (
	nodesPath  = "/api/v1/nodes"
	podsPath   = "/api/v1/pods"
	eventsPath = "/api/v1/events"
	// redactedKindPath is replayed for a profile that sets Secrets: the sweep's
	// Secret read, which k8s-api-proxy forwards with an Accept header of
	// its own, so the page kept is the metadata list it asks for.
	redactedKindPath = "/api/v1/secrets"

	paramWatch         = "watch"
	paramTrue          = "true"
	paramFieldSelector = "fieldSelector"
	// fieldName is the field of the one selector the cache reads: a single
	// `metadata.name!=<value>` requirement, which the fake answers by
	// leaving out the object of that name.
	fieldName = "metadata.name"
	// excludesNothing stands in the cache key for every such selector whose
	// name no object of the resource has. The fake's answer does not hold
	// the name, so all of them are one page.
	excludesNothing = fieldName + "!="

	headerAccept          = "Accept"
	headerContentType     = "Content-Type"
	headerAcceptEncoding  = "Accept-Encoding"
	headerContentEncoding = "Content-Encoding"
	headerVary            = "Vary"
	encodingGzip          = "gzip"
	encodingSeparator     = ","
	encodingParameter     = ";"
	// qualityParameter is the weight an Accept-Encoding entry may carry;
	// zero says the encoding is not acceptable.
	qualityParameter = "q="
	qualityBits      = 64
	// keySeparator joins the parts of a cache key; no path, query or Accept
	// header holds a newline.
	keySeparator = "\n"

	// gzipThresholdBytes and gzipLevel are kube-apiserver's: it compresses a
	// response of more than 128 KiB for a client that accepts gzip, at
	// level 4 (defaultGzipThresholdBytes and defaultGzipContentEncodingLevel
	// in k8s.io/apiserver's responsewriters).
	gzipThresholdBytes = 128 << 10
	gzipLevel          = 4

	// fullCacheFormat is logged once, when the first page is refused room:
	// from then on what does not fit is generated, and compressed, for
	// every request, which costs a run the cheap upstream it asked for.
	fullCacheFormat = programName + ": the page cache is full: a page of %d bytes does not fit in what is left of --" + flagPageCacheBytes + "=%d (%d in use); it and every page after it that does not fit is generated for each request"
	// fillPanicFormat is logged, and fillPanicMessage answered with a 500,
	// when the fake panics while a page is taken from it.
	fillPanicFormat  = programName + ": the fake panicked answering %s: %v"
	fillPanicMessage = "the fake upstream failed to generate this page"
	// gzipLevelPanicFormat is for a gzipLevel the library refuses, which is
	// a constant's mistake and no request's.
	gzipLevelPanicFormat = "gzip level %d: %v"
)

// page is one answer of the fake, kept: its Content-Type, its body as the
// fake wrote it and, once a request has asked for it, the body compressed.
type page struct {
	fill        sync.Once
	status      int
	contentType string
	body        []byte
	// kept says the body has its room in the allowance and the page stays
	// in the cache; failed, that the fake panicked answering it.
	kept, failed bool

	mu sync.Mutex
	gz []byte
}

// pageCache replays the fake's list pages. maxBytes bounds the bodies it
// keeps, compressed copies included; a page that does not fit is answered
// and not kept, so a cache that is full generates what it does not hold.
type pageCache struct {
	next     http.Handler
	names    map[string]map[string]struct{}
	maxBytes int64

	mu    sync.Mutex
	pages map[string]*page
	used  int64

	// fills counts the answers taken from the fake for the cache and
	// compressions the bodies compressed: what a replayed page spares.
	fills, compressions atomic.Int64

	// full logs the first refusal of room, once; logf is where it goes.
	full sync.Once
	logf func(format string, args ...any)
	// arrived and filling are for tests: called when a request has found
	// its page, before it waits for the answer, and inside the one fill,
	// before the fake is asked. Nil outside tests.
	arrived, filling func()
}

// newPageCache wraps next, the handler of a fake cluster built from gen that
// nothing changes after this call, keeping at most maxBytes of bodies. It
// lists the name of every object once, so a selector can be told to exclude
// nothing without generating a page.
func newPageCache(next http.Handler, gen *fakeapiserver.Generator, maxBytes int64) *pageCache {
	sizes := gen.Sizes()
	nodes := make(map[string]struct{}, sizes.Nodes)
	for i := 0; i < sizes.Nodes; i++ {
		nodes[gen.NodeName(i)] = struct{}{}
	}
	pods := make(map[string]struct{}, sizes.Pods)
	for i := 0; i < sizes.Pods; i++ {
		name, _ := gen.PodName(i)
		pods[name] = struct{}{}
	}
	events := make(map[string]struct{}, sizes.Events)
	for i := 0; i < sizes.Events; i++ {
		events[gen.Event(i).Name] = struct{}{}
	}
	secrets := make(map[string]struct{}, sizes.Secrets)
	for i := 0; i < sizes.Secrets; i++ {
		secrets[gen.Secret(i).Name] = struct{}{}
	}
	return &pageCache{
		next:     next,
		names:    map[string]map[string]struct{}{nodesPath: nodes, podsPath: pods, eventsPath: events, redactedKindPath: secrets},
		maxBytes: maxBytes,
		pages:    map[string]*page{},
		logf:     log.Printf,
	}
}

// excludedName is the name a selector leaves out, when the selector is the
// single `metadata.name!=<value>` requirement, and false for any other.
func excludedName(selector string) (string, bool) {
	parsed, err := fields.ParseSelector(selector)
	if err != nil {
		return "", false
	}
	reqs := parsed.Requirements()
	if len(reqs) != 1 || reqs[0].Field != fieldName || reqs[0].Operator != selection.NotEquals {
		return "", false
	}
	return reqs[0].Value, true
}

// key is the cache key of a request, and false for one the cache leaves to
// the fake: anything but a GET of a list of the three resources or of
// Secrets, a watch,
// and a list under a selector that names an object or is of another form,
// which the fake filters or refuses each time. Everything else that can
// change the answer is in the key: the path, the query in a fixed order and
// the Accept header that picks JSON or protobuf.
func (c *pageCache) key(r *http.Request) (string, bool) {
	names, ok := c.names[r.URL.Path]
	if !ok || r.Method != http.MethodGet {
		return "", false
	}
	query := r.URL.Query()
	if query.Get(paramWatch) == paramTrue {
		return "", false
	}
	if selectors, ok := query[paramFieldSelector]; ok {
		if len(selectors) != 1 {
			return "", false
		}
		if selectors[0] != "" {
			name, ok := excludedName(selectors[0])
			if !ok {
				return "", false
			}
			if _, named := names[name]; named {
				return "", false
			}
			query.Set(paramFieldSelector, excludesNothing)
		}
	}
	return strings.Join([]string{r.URL.Path, query.Encode(), r.Header.Get(headerAccept)}, keySeparator), true
}

// admit takes n bytes of the cache's allowance and reports whether they fit.
// The first refusal is logged.
func (c *pageCache) admit(n int) bool {
	c.mu.Lock()
	used := c.used
	fits := used+int64(n) <= c.maxBytes
	if fits {
		c.used += int64(n)
	}
	c.mu.Unlock()
	if !fits {
		c.full.Do(func() { c.logf(fullCacheFormat, n, c.maxBytes, used) })
	}
	return fits
}

// drop takes a page out of the cache, if it is still the one under key.
func (c *pageCache) drop(key string, p *page) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.pages[key] == p {
		delete(c.pages, key)
	}
}

// recorder is the response writer the fake answers into for the cache.
type recorder struct {
	header http.Header
	status int
	body   bytes.Buffer
}

func (r *recorder) Header() http.Header         { return r.header }
func (r *recorder) WriteHeader(status int)      { r.status = status }
func (r *recorder) Write(b []byte) (int, error) { return r.body.Write(b) }

// acceptsGzip reports whether an Accept-Encoding header asks for gzip: an
// entry that names it and does not weigh it at zero. Nothing else counts,
// `identity` and `*` included, so a client is sent gzip only when it said so.
func acceptsGzip(header string) bool {
	for _, part := range strings.Split(header, encodingSeparator) {
		name, parameters, _ := strings.Cut(part, encodingParameter)
		if !strings.EqualFold(strings.TrimSpace(name), encodingGzip) {
			continue
		}
		for _, parameter := range strings.Split(parameters, encodingParameter) {
			weight, isWeight := strings.CutPrefix(strings.ToLower(strings.TrimSpace(parameter)), qualityParameter)
			if !isWeight {
				continue
			}
			if q, err := strconv.ParseFloat(strings.TrimSpace(weight), qualityBits); err == nil && q == 0 {
				return false
			}
		}
		return true
	}
	return false
}

// ServeHTTP answers a list page from the cache, taking it from the fake the
// first time, and hands every other request to the fake. A page over
// gzipThresholdBytes goes out compressed to a request that accepts gzip, as
// an API server sends it, and the compressed bytes are kept too. Requests
// for one page that arrive together wait for the one answer. The answer
// carries no Content-Length, as the fake's own carries none: the server
// frames a page as it frames the fake's, chunked once it is past the
// server's buffer, which is how an API server sends a list, and a proxy in
// front reads both the same way.
func (c *pageCache) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	key, ok := c.key(r)
	if !ok {
		c.next.ServeHTTP(w, r)
		return
	}
	c.mu.Lock()
	p, held := c.pages[key]
	if !held {
		p = &page{}
		c.pages[key] = p
	}
	c.mu.Unlock()
	if c.arrived != nil {
		c.arrived()
	}
	p.fill.Do(func() { c.take(key, p, r) })
	if p.failed {
		http.Error(w, fillPanicMessage, http.StatusInternalServerError)
		return
	}
	body := p.body
	w.Header().Set(headerContentType, p.contentType)
	if p.status == http.StatusOK && len(body) > gzipThresholdBytes {
		w.Header().Add(headerVary, headerAcceptEncoding)
		if acceptsGzip(r.Header.Get(headerAcceptEncoding)) {
			body = c.compressed(p)
			w.Header().Set(headerContentEncoding, encodingGzip)
		}
	}
	w.WriteHeader(p.status)
	_, _ = w.Write(body)
}

// take asks the fake for the page of r, once a page. A refusal is answered
// and not kept, and so is a page the allowance has no room for: the next
// request asks the fake again. A panic in the fake does not stay with the
// key either: the page is marked failed for the requests that wait on it
// and dropped, so the next request tries afresh.
func (c *pageCache) take(key string, p *page, r *http.Request) {
	defer func() {
		if cause := recover(); cause != nil {
			p.failed = true
			c.drop(key, p)
			c.logf(fillPanicFormat, r.URL.RequestURI(), cause)
		}
	}()
	if c.filling != nil {
		c.filling()
	}
	rec := &recorder{header: http.Header{}, status: http.StatusOK}
	c.next.ServeHTTP(rec, r)
	c.fills.Add(1)
	p.status, p.contentType, p.body = rec.status, rec.header.Get(headerContentType), rec.body.Bytes()
	p.kept = p.status == http.StatusOK && c.admit(len(p.body))
	if !p.kept {
		c.drop(key, p)
	}
}

// compressed is the page's body in gzip, compressed on the first request
// that asks and kept when the page itself is kept and the allowance has
// room; for a page that is not in the cache it is made for each request and
// takes nothing of the allowance.
func (c *pageCache) compressed(p *page) []byte {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.gz != nil {
		return p.gz
	}
	var out bytes.Buffer
	zw, err := gzip.NewWriterLevel(&out, gzipLevel)
	if err != nil {
		panic(fmt.Sprintf(gzipLevelPanicFormat, gzipLevel, err))
	}
	_, _ = zw.Write(p.body)
	_ = zw.Close()
	c.compressions.Add(1)
	if p.kept && c.admit(out.Len()) {
		p.gz = out.Bytes()
	}
	return out.Bytes()
}
