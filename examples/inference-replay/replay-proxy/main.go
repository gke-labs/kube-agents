// Copyright 2026 The Kubernetes Authors.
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

// replay-proxy is a standalone HTTP inference replay proxy that intercepts
// /v1/chat/completions requests, serves cached responses from a JSON file on
// disk when mode is "on", and forwards cache misses and all other requests to
// the upstream inference gateway.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"math/big"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf16"
	"unicode/utf8"
)

const (
	envInferenceURL = "INFERENCE_URL"
	envCacheFile    = "CACHE_FILE"
	envModeFile     = "MODE_FILE"

	defaultInferenceURL = "http://localhost:4000"
	defaultCacheFile    = "/data/replay_cache.json"
	defaultModeFile     = "/etc/replay/mode"
	defaultListenAddr   = ":8080"

	modeOn      = "on"
	modeOff     = "off"
	defaultMode = modeOff

	modePollInterval  = 1 * time.Second
	upstreamTimeout   = 60 * time.Second
	replayStreamDelay = 10 * time.Millisecond
	readHeaderTimeout = 10 * time.Second
	shutdownTimeout   = 10 * time.Second

	entryTypeCompletion = "completion"
	entryTypeStream     = "stream"

	cacheTmpSuffix = ".tmp"
	cacheDirPerm   = 0o750
	cacheFilePerm  = 0o600
	cacheIndent    = "  "

	pathChatCompletions = "/v1/chat/completions"

	routeChatCompletions = "POST /v1/chat/completions"
	routeAdminMode       = "GET /admin/mode"
	routeFallbackGet     = "GET /"
	routeFallbackPost    = "POST /"
	routeFallbackPut     = "PUT /"
	routeFallbackDelete  = "DELETE /"

	headerContentType      = "Content-Type"
	contentTypeJSON        = "application/json"
	contentTypeEventStream = "text/event-stream"

	bodyFieldMessages = "messages"
	bodyFieldStream   = "stream"

	errMsgBodyMustBeObject    = "Request body must be a JSON object"
	errMsgUpstreamPrefix      = "Failed to contact inference backend: "
	errMsgUpstreamTimeout     = "Failed to contact inference backend: read timeout"
	errMsgInvalidUpstreamJSON = "Inference backend returned invalid JSON"
	errMsgInvalidCacheEntry   = "Cached stream entry is malformed"

	lineEnding    = "\n"
	lineDelim     = '\n'
	crTrimCutset  = "\r\n"
	trailingSlash = "/"
	logPrefix     = "replay-proxy-v1: "

	jsonNull         = "null"
	jsonTrue         = "true"
	jsonFalse        = "false"
	jsonInfinity     = "Infinity"
	jsonNegInfinity  = "-Infinity"
	jsonCommaSep     = ", "
	jsonColonSep     = ": "
	jsonNegZeroFloat = "-0.0"
	jsonZeroFloat    = "0.0"
	jsonFloatSuffix  = ".0"
	jsonFloatChars   = ".eE"
	decimalBase      = 10
	hexBase          = 16
	hexEscapeLen     = 4
	unicodeEscapeLen = 6
	float64Bits      = 64
	runeBits         = 32
	pythonFixedMin   = 1e-4
	pythonFixedMax   = 1e16
	asciiPrintable   = 0x20
	asciiLimit       = 0x7f
	bmpLimit         = 0x10000
	highSurrogateMin = 0xd800
	highSurrogateMax = 0xdbff
	lowSurrogateMin  = 0xdc00
	lowSurrogateMax  = 0xdfff
)

var (
	validModes = []string{modeOff, modeOn}

	hopByHopRequestHeaders = map[string]struct{}{
		"host":              {},
		"content-length":    {},
		"transfer-encoding": {},
		"connection":        {},
		"accept-encoding":   {},
	}

	hopByHopResponseHeaders = map[string]struct{}{
		"transfer-encoding": {},
		"content-length":    {},
		"connection":        {},
	}

	// Per-message fields injected by clients (e.g. Hermes) that change every request
	// and would otherwise prevent any user-message body from ever cache-hitting.
	// Stripped only for hash computation — the original body is still forwarded upstream.
	volatileMsgFields = map[string]struct{}{
		"timestamp": {},
	}
)

type cacheEntry struct {
	Type string          `json:"type"`
	Data json.RawMessage `json:"data"`
}

type adminModeResponse struct {
	Mode       string   `json:"mode"`
	CacheSize  int      `json:"cache_size"`
	ValidModes []string `json:"valid_modes"`
}

type errorResponse struct {
	Detail string `json:"detail"`
}

type config struct {
	inferenceURL string
	cacheFile    string
	modeFile     string
	listenAddr   string
	pollInterval time.Duration
	streamDelay  time.Duration
	timeout      time.Duration
}

type replayProxy struct {
	inferenceURL string
	cacheFile    string
	modeFile     string
	pollInterval time.Duration
	streamDelay  time.Duration
	timeout      time.Duration
	client       *http.Client
	logger       *log.Logger

	modeMu      sync.RWMutex
	mode        string
	modeModTime time.Time
	hasModTime  bool

	cacheMu sync.RWMutex
	cache   map[string]cacheEntry
	saveMu  sync.Mutex
}

func envOrDefault(key, fallback string) string {
	if val, ok := os.LookupEnv(key); ok && val != "" {
		return val
	}
	return fallback
}

func loadConfigFromEnv() config {
	return config{
		inferenceURL: strings.TrimRight(envOrDefault(envInferenceURL, defaultInferenceURL), trailingSlash),
		cacheFile:    envOrDefault(envCacheFile, defaultCacheFile),
		modeFile:     envOrDefault(envModeFile, defaultModeFile),
		listenAddr:   defaultListenAddr,
		pollInterval: modePollInterval,
		streamDelay:  replayStreamDelay,
		timeout:      upstreamTimeout,
	}
}

func newReplayProxy(cfg config, logger *log.Logger) *replayProxy {
	if logger == nil {
		logger = log.New(os.Stderr, logPrefix, log.LstdFlags)
	}
	timeout := cfg.timeout
	if timeout <= 0 {
		timeout = upstreamTimeout
	}
	pollInterval := cfg.pollInterval
	if pollInterval <= 0 {
		pollInterval = modePollInterval
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DialContext = (&net.Dialer{
		Timeout: timeout,
	}).DialContext
	transport.ResponseHeaderTimeout = timeout
	p := &replayProxy{
		inferenceURL: strings.TrimRight(cfg.inferenceURL, trailingSlash),
		cacheFile:    cfg.cacheFile,
		modeFile:     cfg.modeFile,
		pollInterval: pollInterval,
		streamDelay:  cfg.streamDelay,
		timeout:      timeout,
		client: &http.Client{
			Transport: transport,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		logger: logger,
		mode:   defaultMode,
		cache:  make(map[string]cacheEntry),
	}
	p.loadCache()
	p.loadMode()
	return p
}

func (p *replayProxy) currentMode() string {
	p.modeMu.RLock()
	defer p.modeMu.RUnlock()
	return p.mode
}

func (p *replayProxy) loadMode() {
	info, err := os.Stat(p.modeFile)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return
		}
		p.logger.Printf("WARNING: Failed to stat mode file %s: %v; keeping mode=%s", p.modeFile, err, p.currentMode())
		return
	}

	p.modeMu.Lock()
	defer p.modeMu.Unlock()

	if p.hasModTime && info.ModTime().Equal(p.modeModTime) {
		return
	}
	// #nosec G304 -- modeFile is an operator-configured ConfigMap mount path from MODE_FILE.
	raw, err := os.ReadFile(p.modeFile)
	if err != nil {
		p.logger.Printf("WARNING: Failed to read mode file %s: %v; keeping mode=%s", p.modeFile, err, p.mode)
		return
	}
	newMode := strings.ToLower(strings.TrimSpace(string(raw)))
	if newMode != modeOn && newMode != modeOff {
		p.logger.Printf("WARNING: Invalid mode %q in %s; keeping mode=%s", newMode, p.modeFile, p.mode)
		return
	}
	p.modeModTime = info.ModTime()
	p.hasModTime = true
	if newMode != p.mode {
		p.logger.Printf("mode changed: %s -> %s", p.mode, newMode)
		p.mode = newMode
	}
}

func (p *replayProxy) startModeWatcher(ctx context.Context) {
	ticker := time.NewTicker(p.pollInterval)
	go func() {
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				p.loadMode()
			}
		}
	}()
}

func (p *replayProxy) loadCache() {
	// #nosec G304 -- cacheFile is an operator-configured PVC path from CACHE_FILE.
	raw, err := os.ReadFile(p.cacheFile)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			p.logger.Printf("Cache file %s not found, starting with empty cache.", p.cacheFile)
			return
		}
		p.logger.Printf("ERROR: Failed to load cache file: %v", err)
		return
	}
	var loaded map[string]cacheEntry
	if err := json.Unmarshal(raw, &loaded); err != nil {
		p.logger.Printf("ERROR: Failed to load cache file: %v", err)
		return
	}
	if loaded == nil {
		loaded = make(map[string]cacheEntry)
	}
	p.cacheMu.Lock()
	p.cache = loaded
	count := len(p.cache)
	p.cacheMu.Unlock()
	p.logger.Printf("Loaded %d entries from cache file %s", count, p.cacheFile)
}

func (p *replayProxy) saveCache() {
	p.saveMu.Lock()
	defer p.saveMu.Unlock()

	p.cacheMu.RLock()
	snapshot := make(map[string]cacheEntry, len(p.cache))
	for k, v := range p.cache {
		snapshot[k] = v
	}
	p.cacheMu.RUnlock()

	if err := writeCacheAtomic(p.cacheFile, snapshot); err != nil {
		p.logger.Printf("ERROR: Failed to save cache: %v", err)
		return
	}
	p.logger.Printf("Saved cache to %s", p.cacheFile)
}

func writeCacheAtomic(cacheFile string, snapshot map[string]cacheEntry) error {
	if err := os.MkdirAll(filepath.Dir(cacheFile), cacheDirPerm); err != nil {
		return err
	}
	data, err := json.MarshalIndent(snapshot, "", cacheIndent)
	if err != nil {
		return err
	}
	tmpPath := cacheFile + cacheTmpSuffix
	if err := os.WriteFile(tmpPath, data, cacheFilePerm); err != nil {
		return err
	}
	return os.Rename(tmpPath, cacheFile)
}

// preservedString holds Unicode code points including lone UTF-16 surrogates
// (0xd800..0xdfff) so canonical hashing matches Python's json.loads/json.dumps
// without collapsing lone surrogates to U+FFFD.
type preservedString []rune

func (s preservedString) equal(other preservedString) bool {
	if len(s) != len(other) {
		return false
	}
	for i := range s {
		if s[i] != other[i] {
			return false
		}
	}
	return true
}

func (s preservedString) asciiEquals(target string) bool {
	if len(s) != len(target) {
		return false
	}
	for i := range len(target) {
		if s[i] != rune(target[i]) {
			return false
		}
	}
	return true
}

func comparePreservedStrings(a, b preservedString) int {
	n := len(a)
	if len(b) < n {
		n = len(b)
	}
	for i := range n {
		if a[i] < b[i] {
			return -1
		}
		if a[i] > b[i] {
			return 1
		}
	}
	if len(a) < len(b) {
		return -1
	}
	if len(a) > len(b) {
		return 1
	}
	return 0
}

type jsonField struct {
	key preservedString
	val any
}

type jsonObject struct {
	fields []jsonField
}

func (o *jsonObject) getASCII(name string) (any, bool) {
	for _, f := range o.fields {
		if f.key.asciiEquals(name) {
			return f.val, true
		}
	}
	return nil, false
}

func (o *jsonObject) set(key preservedString, val any) {
	for i := range o.fields {
		if o.fields[i].key.equal(key) {
			o.fields[i].val = val
			return
		}
	}
	o.fields = append(o.fields, jsonField{key: key, val: val})
}

func (o *jsonObject) deleteASCII(name string) {
	kept := o.fields[:0]
	for _, f := range o.fields {
		if f.key.asciiEquals(name) {
			continue
		}
		kept = append(kept, f)
	}
	o.fields = kept
}

func deepCopyValue(v any) any {
	switch val := v.(type) {
	case *jsonObject:
		out := &jsonObject{fields: make([]jsonField, len(val.fields))}
		for i, f := range val.fields {
			keyCopy := append(preservedString(nil), f.key...)
			out.fields[i] = jsonField{key: keyCopy, val: deepCopyValue(f.val)}
		}
		return out
	case []any:
		out := make([]any, len(val))
		for i, elem := range val {
			out[i] = deepCopyValue(elem)
		}
		return out
	case preservedString:
		return append(preservedString(nil), val...)
	default:
		return val
	}
}

func canonicalizeForHash(body *jsonObject) *jsonObject {
	canonical, _ := deepCopyValue(body).(*jsonObject)
	rawMessages, ok := canonical.getASCII(bodyFieldMessages)
	if !ok {
		return canonical
	}
	messages, ok := rawMessages.([]any)
	if !ok {
		return canonical
	}
	for _, item := range messages {
		msg, ok := item.(*jsonObject)
		if !ok {
			continue
		}
		for field := range volatileMsgFields {
			msg.deleteASCII(field)
		}
	}
	return canonical
}

func encodePythonJSONCodePoints(buf *bytes.Buffer, cps preservedString) {
	buf.WriteByte('"')
	for _, cp := range cps {
		switch cp {
		case '"':
			buf.WriteString(`\"`)
		case '\\':
			buf.WriteString(`\\`)
		case '\b':
			buf.WriteString(`\b`)
		case '\f':
			buf.WriteString(`\f`)
		case '\n':
			buf.WriteString(`\n`)
		case '\r':
			buf.WriteString(`\r`)
		case '\t':
			buf.WriteString(`\t`)
		default:
			if cp < asciiPrintable {
				fmt.Fprintf(buf, `\u%04x`, cp)
			} else if cp < asciiLimit {
				buf.WriteByte(byte(cp))
			} else if cp < bmpLimit {
				fmt.Fprintf(buf, `\u%04x`, cp)
			} else {
				r1, r2 := utf16.EncodeRune(cp)
				fmt.Fprintf(buf, `\u%04x\u%04x`, r1, r2)
			}
		}
	}
	buf.WriteByte('"')
}

func encodePythonJSONNumber(buf *bytes.Buffer, num json.Number) error {
	raw := num.String()
	if !strings.ContainsAny(raw, jsonFloatChars) {
		if i, ok := new(big.Int).SetString(raw, decimalBase); ok {
			buf.WriteString(i.String())
			return nil
		}
	}
	f, err := strconv.ParseFloat(raw, float64Bits)
	if err != nil {
		if errors.Is(err, strconv.ErrRange) && math.IsInf(f, 0) {
			if math.IsInf(f, -1) {
				buf.WriteString(jsonNegInfinity)
			} else {
				buf.WriteString(jsonInfinity)
			}
			return nil
		}
		return err
	}
	if f == 0 {
		if math.Signbit(f) {
			buf.WriteString(jsonNegZeroFloat)
		} else {
			buf.WriteString(jsonZeroFloat)
		}
		return nil
	}
	abs := math.Abs(f)
	if abs >= pythonFixedMin && abs < pythonFixedMax {
		formatted := strconv.FormatFloat(f, 'f', -1, float64Bits)
		if !strings.ContainsRune(formatted, '.') {
			formatted += jsonFloatSuffix
		}
		buf.WriteString(formatted)
		return nil
	}
	buf.WriteString(strconv.FormatFloat(f, 'e', -1, float64Bits))
	return nil
}

func encodePythonJSONValue(buf *bytes.Buffer, v any) error {
	switch val := v.(type) {
	case nil:
		buf.WriteString(jsonNull)
	case bool:
		if val {
			buf.WriteString(jsonTrue)
		} else {
			buf.WriteString(jsonFalse)
		}
	case json.Number:
		return encodePythonJSONNumber(buf, val)
	case preservedString:
		encodePythonJSONCodePoints(buf, val)
	case []any:
		buf.WriteByte('[')
		for i, elem := range val {
			if i > 0 {
				buf.WriteString(jsonCommaSep)
			}
			if err := encodePythonJSONValue(buf, elem); err != nil {
				return err
			}
		}
		buf.WriteByte(']')
	case *jsonObject:
		fields := append([]jsonField(nil), val.fields...)
		sort.Slice(fields, func(i, j int) bool {
			return comparePreservedStrings(fields[i].key, fields[j].key) < 0
		})
		buf.WriteByte('{')
		for i, f := range fields {
			if i > 0 {
				buf.WriteString(jsonCommaSep)
			}
			encodePythonJSONCodePoints(buf, f.key)
			buf.WriteString(jsonColonSep)
			if err := encodePythonJSONValue(buf, f.val); err != nil {
				return err
			}
		}
		buf.WriteByte('}')
	default:
		b, err := json.Marshal(val)
		if err != nil {
			return err
		}
		buf.Write(b)
	}
	return nil
}

func getRequestHash(body *jsonObject) (string, error) {
	canonical := canonicalizeForHash(body)
	var buf bytes.Buffer
	if err := encodePythonJSONValue(&buf, canonical); err != nil {
		return "", err
	}
	sum := sha256.Sum256(buf.Bytes())
	return hex.EncodeToString(sum[:]), nil
}

type jsonParser struct {
	data []byte
	pos  int
}

func (jp *jsonParser) skipWS() {
	for jp.pos < len(jp.data) {
		switch jp.data[jp.pos] {
		case ' ', '\t', '\r', '\n':
			jp.pos++
		default:
			return
		}
	}
}

func parseHex4(b []byte) (rune, error) {
	v, err := strconv.ParseInt(string(b), hexBase, runeBits)
	return rune(v), err
}

func (jp *jsonParser) parseString() (preservedString, error) {
	if jp.pos >= len(jp.data) || jp.data[jp.pos] != '"' {
		return nil, errors.New(errMsgBodyMustBeObject)
	}
	jp.pos++
	var out preservedString
	for jp.pos < len(jp.data) {
		b := jp.data[jp.pos]
		if b == '"' {
			jp.pos++
			return out, nil
		}
		if b == '\\' {
			jp.pos++
			if jp.pos >= len(jp.data) {
				return nil, errors.New(errMsgBodyMustBeObject)
			}
			esc := jp.data[jp.pos]
			jp.pos++
			switch esc {
			case '"', '\\', '/':
				out = append(out, rune(esc))
			case 'b':
				out = append(out, '\b')
			case 'f':
				out = append(out, '\f')
			case 'n':
				out = append(out, '\n')
			case 'r':
				out = append(out, '\r')
			case 't':
				out = append(out, '\t')
			case 'u':
				if jp.pos+hexEscapeLen > len(jp.data) {
					return nil, errors.New(errMsgBodyMustBeObject)
				}
				u1, err := parseHex4(jp.data[jp.pos : jp.pos+hexEscapeLen])
				if err != nil {
					return nil, err
				}
				jp.pos += hexEscapeLen
				if u1 >= highSurrogateMin && u1 <= highSurrogateMax &&
					jp.pos+unicodeEscapeLen <= len(jp.data) &&
					jp.data[jp.pos] == '\\' && jp.data[jp.pos+1] == 'u' {
					u2, err2 := parseHex4(jp.data[jp.pos+2 : jp.pos+unicodeEscapeLen])
					if err2 == nil && u2 >= lowSurrogateMin && u2 <= lowSurrogateMax {
						jp.pos += unicodeEscapeLen
						r := utf16.DecodeRune(u1, u2)
						out = append(out, r)
						continue
					}
				}
				out = append(out, u1)
			default:
				return nil, errors.New(errMsgBodyMustBeObject)
			}
			continue
		}
		r, size := utf8.DecodeRune(jp.data[jp.pos:])
		out = append(out, r)
		jp.pos += size
	}
	return nil, errors.New(errMsgBodyMustBeObject)
}

func (jp *jsonParser) parseObject() (*jsonObject, error) {
	jp.pos++ // skip '{'
	obj := &jsonObject{}
	jp.skipWS()
	if jp.pos < len(jp.data) && jp.data[jp.pos] == '}' {
		jp.pos++
		return obj, nil
	}
	for {
		jp.skipWS()
		key, err := jp.parseString()
		if err != nil {
			return nil, err
		}
		jp.skipWS()
		if jp.pos >= len(jp.data) || jp.data[jp.pos] != ':' {
			return nil, errors.New(errMsgBodyMustBeObject)
		}
		jp.pos++
		val, err := jp.parseValue()
		if err != nil {
			return nil, err
		}
		obj.set(key, val)
		jp.skipWS()
		if jp.pos >= len(jp.data) {
			return nil, errors.New(errMsgBodyMustBeObject)
		}
		if jp.data[jp.pos] == '}' {
			jp.pos++
			return obj, nil
		}
		if jp.data[jp.pos] != ',' {
			return nil, errors.New(errMsgBodyMustBeObject)
		}
		jp.pos++
	}
}

func (jp *jsonParser) parseArray() ([]any, error) {
	jp.pos++ // skip '['
	var arr []any
	jp.skipWS()
	if jp.pos < len(jp.data) && jp.data[jp.pos] == ']' {
		jp.pos++
		return arr, nil
	}
	for {
		val, err := jp.parseValue()
		if err != nil {
			return nil, err
		}
		arr = append(arr, val)
		jp.skipWS()
		if jp.pos >= len(jp.data) {
			return nil, errors.New(errMsgBodyMustBeObject)
		}
		if jp.data[jp.pos] == ']' {
			jp.pos++
			return arr, nil
		}
		if jp.data[jp.pos] != ',' {
			return nil, errors.New(errMsgBodyMustBeObject)
		}
		jp.pos++
	}
}

func (jp *jsonParser) parseLiteral(lit string, val any) (any, error) {
	if !bytes.HasPrefix(jp.data[jp.pos:], []byte(lit)) {
		return nil, errors.New(errMsgBodyMustBeObject)
	}
	jp.pos += len(lit)
	return val, nil
}

func (jp *jsonParser) parseNumber() (json.Number, error) {
	start := jp.pos
	for jp.pos < len(jp.data) {
		switch jp.data[jp.pos] {
		case ' ', '\t', '\r', '\n', ',', ']', '}':
			return json.Number(jp.data[start:jp.pos]), nil
		default:
			jp.pos++
		}
	}
	return json.Number(jp.data[start:jp.pos]), nil
}

func (jp *jsonParser) parseValue() (any, error) {
	jp.skipWS()
	if jp.pos >= len(jp.data) {
		return nil, errors.New(errMsgBodyMustBeObject)
	}
	switch jp.data[jp.pos] {
	case '{':
		return jp.parseObject()
	case '[':
		return jp.parseArray()
	case '"':
		return jp.parseString()
	case 't':
		return jp.parseLiteral(jsonTrue, true)
	case 'f':
		return jp.parseLiteral(jsonFalse, false)
	case 'n':
		return jp.parseLiteral(jsonNull, nil)
	default:
		return jp.parseNumber()
	}
}

func parseJSONObject(raw []byte) (*jsonObject, error) {
	if !json.Valid(raw) {
		return nil, errors.New(errMsgBodyMustBeObject)
	}
	jp := &jsonParser{data: raw}
	jp.skipWS()
	if jp.pos >= len(jp.data) || jp.data[jp.pos] != '{' {
		return nil, errors.New(errMsgBodyMustBeObject)
	}
	obj, err := jp.parseObject()
	if err != nil {
		return nil, err
	}
	jp.skipWS()
	if jp.pos != len(jp.data) {
		return nil, errors.New(errMsgBodyMustBeObject)
	}
	return obj, nil
}

func copyForwardHeaders(dst, src http.Header) {
	for k, values := range src {
		if _, skip := hopByHopRequestHeaders[strings.ToLower(k)]; skip {
			continue
		}
		for _, v := range values {
			dst.Add(k, v)
		}
	}
}

func copyResponseHeaders(dst, src http.Header) {
	for k, values := range src {
		if _, skip := hopByHopResponseHeaders[strings.ToLower(k)]; skip {
			continue
		}
		for _, v := range values {
			dst.Add(k, v)
		}
	}
}

func writeJSONError(w http.ResponseWriter, statusCode int, detail string) {
	w.Header().Set(headerContentType, contentTypeJSON)
	w.WriteHeader(statusCode)
	_ = json.NewEncoder(w).Encode(errorResponse{Detail: detail})
}

func (p *replayProxy) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc(routeChatCompletions, p.handleChatCompletions)
	mux.HandleFunc(routeAdminMode, p.handleAdminMode)
	mux.HandleFunc(routeFallbackGet, p.handleFallback)
	mux.HandleFunc(routeFallbackPost, p.handleFallback)
	mux.HandleFunc(routeFallbackPut, p.handleFallback)
	mux.HandleFunc(routeFallbackDelete, p.handleFallback)
	return mux
}

func (p *replayProxy) handleAdminMode(w http.ResponseWriter, _ *http.Request) {
	p.cacheMu.RLock()
	cacheSize := len(p.cache)
	p.cacheMu.RUnlock()

	resp := adminModeResponse{
		Mode:       p.currentMode(),
		CacheSize:  cacheSize,
		ValidModes: append([]string(nil), validModes...),
	}
	w.Header().Set(headerContentType, contentTypeJSON)
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(resp)
}

func (p *replayProxy) handleChatCompletions(w http.ResponseWriter, r *http.Request) {
	mode := p.currentMode() // snapshot for this request — mid-request reload cannot tear

	rawBody, err := io.ReadAll(r.Body)
	if err != nil {
		writeJSONError(w, http.StatusBadRequest, errMsgBodyMustBeObject)
		return
	}
	bodyObj, err := parseJSONObject(rawBody)
	if err != nil {
		writeJSONError(w, http.StatusBadRequest, errMsgBodyMustBeObject)
		return
	}
	reqHash, err := getRequestHash(bodyObj)
	if err != nil {
		writeJSONError(w, http.StatusBadRequest, errMsgBodyMustBeObject)
		return
	}
	rawStream, _ := bodyObj.getASCII(bodyFieldStream)
	isStream, _ := rawStream.(bool)

	p.logger.Printf("chat completion request. mode=%s, hash=%s, stream=%t", mode, reqHash, isStream)

	if mode == modeOff {
		if isStream {
			p.forwardStream(w, r, rawBody, reqHash, false)
			return
		}
		p.forwardCompletion(w, r, rawBody, reqHash, false)
		return
	}

	p.cacheMu.RLock()
	entry, hit := p.cache[reqHash]
	p.cacheMu.RUnlock()

	if hit {
		p.logger.Printf("Cache hit for hash: %s. Replaying response.", reqHash)
		if entry.Type == entryTypeStream {
			p.replayStream(w, r, entry.Data)
			return
		}
		w.Header().Set(headerContentType, contentTypeJSON)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(entry.Data)
		return
	}

	p.logger.Printf("Cache miss for hash: %s. Forwarding to %s", reqHash, p.inferenceURL)
	if isStream {
		p.forwardStream(w, r, rawBody, reqHash, true)
		return
	}
	p.forwardCompletion(w, r, rawBody, reqHash, true)
}

func (p *replayProxy) replayStream(w http.ResponseWriter, r *http.Request, rawLines json.RawMessage) {
	var lines []string
	if err := json.Unmarshal(rawLines, &lines); err != nil {
		writeJSONError(w, http.StatusInternalServerError, errMsgInvalidCacheEntry)
		return
	}
	w.Header().Set(headerContentType, contentTypeEventStream)
	w.WriteHeader(http.StatusOK)
	flusher, canFlush := w.(http.Flusher)

	for _, line := range lines {
		if _, err := io.WriteString(w, line+lineEnding); err != nil {
			return
		}
		if canFlush {
			flusher.Flush()
		}
		if p.streamDelay > 0 {
			timer := time.NewTimer(p.streamDelay)
			select {
			case <-r.Context().Done():
				timer.Stop()
				return
			case <-timer.C:
			}
		}
	}
}

func (p *replayProxy) forwardCompletion(w http.ResponseWriter, r *http.Request, rawBody []byte, reqHash string, record bool) {
	ctx, cancel := context.WithTimeout(r.Context(), p.timeout)
	defer cancel()

	upstreamReq, err := http.NewRequestWithContext(ctx, http.MethodPost, p.inferenceURL+pathChatCompletions, bytes.NewReader(rawBody))
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}
	copyForwardHeaders(upstreamReq.Header, r.Header)
	if upstreamReq.Header.Get(headerContentType) == "" {
		upstreamReq.Header.Set(headerContentType, contentTypeJSON)
	}

	// #nosec G704 -- intentional forwarding proxy to operator-configured INFERENCE_URL.
	resp, err := p.client.Do(upstreamReq)
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}
	defer resp.Body.Close()

	respBytes, err := io.ReadAll(resp.Body)
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}

	if resp.StatusCode != http.StatusOK {
		copyResponseHeaders(w.Header(), resp.Header)
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(respBytes)
		return
	}

	if !json.Valid(respBytes) {
		writeJSONError(w, http.StatusBadGateway, errMsgInvalidUpstreamJSON)
		return
	}

	if record {
		stored := append(json.RawMessage(nil), respBytes...)
		p.cacheMu.Lock()
		p.cache[reqHash] = cacheEntry{
			Type: entryTypeCompletion,
			Data: stored,
		}
		p.cacheMu.Unlock()
		p.saveCache()
	}

	w.Header().Set(headerContentType, contentTypeJSON)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(respBytes)
}

func (p *replayProxy) forwardStream(w http.ResponseWriter, r *http.Request, rawBody []byte, reqHash string, record bool) {
	upstreamReq, err := http.NewRequestWithContext(r.Context(), http.MethodPost, p.inferenceURL+pathChatCompletions, bytes.NewReader(rawBody))
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}
	copyForwardHeaders(upstreamReq.Header, r.Header)
	if upstreamReq.Header.Get(headerContentType) == "" {
		upstreamReq.Header.Set(headerContentType, contentTypeJSON)
	}

	// #nosec G704 -- intentional forwarding proxy to operator-configured INFERENCE_URL.
	resp, err := p.client.Do(upstreamReq)
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		readTimer := time.AfterFunc(p.timeout, func() {
			_ = resp.Body.Close()
		})
		content, readErr := io.ReadAll(resp.Body)
		timedOut := !readTimer.Stop()
		if readErr != nil {
			writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+readErr.Error())
			return
		}
		if timedOut {
			writeJSONError(w, http.StatusBadGateway, errMsgUpstreamTimeout)
			return
		}
		copyResponseHeaders(w.Header(), resp.Header)
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(content)
		return
	}

	w.Header().Set(headerContentType, contentTypeEventStream)
	w.WriteHeader(http.StatusOK)
	flusher, canFlush := w.(http.Flusher)

	reader := bufio.NewReader(resp.Body)
	var recordedLines []string
	streamComplete := false

	for {
		readTimer := time.AfterFunc(p.timeout, func() {
			_ = resp.Body.Close()
		})
		line, readErr := reader.ReadString(lineDelim)
		timedOut := !readTimer.Stop()
		if len(line) > 0 {
			trimmed := strings.TrimRight(line, crTrimCutset)
			if record {
				recordedLines = append(recordedLines, trimmed)
			}
			if _, writeErr := io.WriteString(w, trimmed+lineEnding); writeErr != nil {
				return
			}
			if canFlush {
				flusher.Flush()
			}
		}
		if timedOut {
			break
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) {
				streamComplete = true
			}
			break
		}
	}

	if record && streamComplete && len(recordedLines) > 0 {
		encoded, err := json.Marshal(recordedLines)
		if err != nil {
			p.logger.Printf("ERROR: Failed to encode stream lines for hash %s: %v", reqHash, err)
			return
		}
		p.logger.Printf("Recording stream response for hash: %s", reqHash)
		p.cacheMu.Lock()
		p.cache[reqHash] = cacheEntry{
			Type: entryTypeStream,
			Data: encoded,
		}
		p.cacheMu.Unlock()
		p.saveCache()
	}
}

func (p *replayProxy) handleFallback(w http.ResponseWriter, r *http.Request) {
	p.logger.Printf("Fallback forwarding for path: %q", r.URL.Path)

	rawBody, err := io.ReadAll(r.Body)
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), p.timeout)
	defer cancel()

	targetURL := p.inferenceURL + trailingSlash + strings.TrimLeft(r.URL.RequestURI(), trailingSlash)
	// #nosec G704 -- intentional forwarding proxy to operator-configured INFERENCE_URL.
	upstreamReq, err := http.NewRequestWithContext(ctx, r.Method, targetURL, bytes.NewReader(rawBody))
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}
	copyForwardHeaders(upstreamReq.Header, r.Header)

	// #nosec G704 -- intentional forwarding proxy to operator-configured INFERENCE_URL.
	resp, err := p.client.Do(upstreamReq)
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}
	defer resp.Body.Close()

	respBytes, err := io.ReadAll(resp.Body)
	if err != nil {
		writeJSONError(w, http.StatusBadGateway, errMsgUpstreamPrefix+err.Error())
		return
	}

	copyResponseHeaders(w.Header(), resp.Header)
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(respBytes)
}

func main() {
	logger := log.New(os.Stderr, logPrefix, log.LstdFlags)
	cfg := loadConfigFromEnv()
	proxy := newReplayProxy(cfg, logger)
	logger.Printf("Starting in mode=%s", proxy.currentMode())

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	proxy.startModeWatcher(ctx)

	srv := &http.Server{
		Addr:              cfg.listenAddr,
		Handler:           proxy.Handler(),
		ReadHeaderTimeout: readHeaderTimeout,
	}

	errCh := make(chan error, 1)
	go func() {
		errCh <- srv.ListenAndServe()
	}()

	select {
	case err := <-errCh:
		if err != nil && !errors.Is(err, http.ErrServerClosed) {
			logger.Fatalf("server error: %v", err)
		}
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
		defer cancel()
		if err := srv.Shutdown(shutdownCtx); err != nil {
			logger.Printf("ERROR: graceful shutdown failed: %v", err)
		}
		if err := <-errCh; err != nil && !errors.Is(err, http.ErrServerClosed) {
			logger.Fatalf("server error: %v", err)
		}
	}
	fmt.Fprintln(os.Stderr, "replay-proxy stopped")
}
