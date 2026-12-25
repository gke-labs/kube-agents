// Package answerscrub is the scrub an executor runs on a task's answer
// before it is published: the secret values the task's tool results
// carried, exact-matched out (Seen), then the shape rules (ScrubInline).
package answerscrub

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"unicode/utf8"
)

// What of an answer reaches TASKS. The answer stays on the stream (the
// result artifact, each turn artifact, and the card reports a turn folds
// into its answer), because the gateway delivers from it, so the copy a
// person is shown and the copy the stream keeps are one message, scrubbed
// once before it is published (Scrub). Two passes:
//
//   - the Kubernetes Secret values this task's tool results carried
//     (Seen), exact-matched in their plain and base64 forms, for a
//     secret with no shape: a value decoded from a Secret's data and
//     repeated, in the answer or in a card's report;
//   - the shape rules (ScrubInline), for a secret written in a form
//     that says what it is.
//
// The set takes the data and stringData values of objects whose kind is
// Secret, under any key but the connection settings seenSecretSkippedKeys
// names, and the values a shape rule catches in a result's text where the
// key, flag or prose noun in front names a credential outright, or the
// rule's own shape is a credential's (secretSink), one word with no space.
// Values under eight bytes are not tracked. A Secret's name, a byte count,
// an image digest or a phrase is never tracked: the set redacts its values
// everywhere in the answer.
//
// An executor hands each tool result it sees to the task's set
// (CollectToolResult). Kubernetes Secret data reaches a result when a tool
// prints the object: kubectl's -o json or -o yaml in the shell sandbox (a
// real kubectl there, talking to the k8s API proxy), or a file or MCP
// result holding the same manifest. A value printed bare (a jsonpath read
// piped through base64 -d) has no structure to read, so only the shape
// rules see it.
const (
	// Redacted is the marker a scrubbed value is replaced with.
	Redacted = "[redacted]"
	// ToolResultParseCap is the most of one tool result's text the Secret
	// readers (JSON and YAML) read: an executor's own cap on the result body
	// it accepts, so a Secret list of any size it accepts is read whole.
	ToolResultParseCap = 8 << 20
)

const (
	// seenSecretMinBytes is the shortest value tracked: below it an exact
	// match redacts ordinary words.
	seenSecretMinBytes = 8
	// seenSecretMaxValueBytes is the longest value tracked; a longer one
	// (a bundle, a kubeconfig) is left to the shape rules.
	seenSecretMaxValueBytes = 16 << 10
	// The set's two pools (Seen) each have a fixed reserve: Secret
	// object data 384 entries and 768 KiB, shape-caught values 128 entries
	// and 256 KiB. seenSecretMaxEntries and seenSecretMaxBytes are the
	// totals.
	seenSecretPoolEntries = 384
	seenSecretPoolBytes   = 768 << 10
	seenShapePoolEntries  = 128
	seenShapePoolBytes    = 256 << 10
	seenSecretMaxEntries  = seenSecretPoolEntries + seenShapePoolEntries
	seenSecretMaxBytes    = seenSecretPoolBytes + seenShapePoolBytes
	// One tool result's allowance in each pool, about a third of it,
	// charged with the entries it actually added.
	seenSecretResultEntries = 128
	seenSecretResultBytes   = 256 << 10
	seenShapeResultEntries  = 64
	seenShapeResultBytes    = 96 << 10
	// toolResultScanCap bounds how much of one result's text the shape
	// rules scan, and, a second time over, how much of the values read out
	// of its texts they scan (toolResultCollector.embeddedBudget).
	toolResultScanCap = 1 << 20
	// toolResultParseCap bounds the text the Secret readers (a whole JSON
	// parse, the scan of JSON cut short, the YAML reader) read:
	// ToolResultParseCap.
	toolResultParseCap = ToolResultParseCap
	// toolResultNestDepth bounds how deep JSON text inside a result's
	// strings is parsed (a terminal result is JSON whose output is
	// kubectl's JSON).
	toolResultNestDepth = 4
	// redactShrinkCloneMinCap and redactShrinkCloneFactor release an
	// oversized strings.Builder buffer when Redact shrinks text sharply
	// (such as one large tracked value replaced by Redacted).
	redactShrinkCloneMinCap = 1024
	redactShrinkCloneFactor = 2
)

// seenSecretSkippedKeys are the Secret data keys whose values are a
// connection's settings, not credentials: a user or database name, a host,
// a port. An exact match on one would redact an ordinary word everywhere
// in the answer, so they are not tracked, like a service account token
// Secret's namespace. Matched on the key's last component (split on _, -
// and ., in any case), so DB_HOST, POSTGRES_USER and db.name are settings
// too, while DB_PASSWORD stays tracked.
var seenSecretSkippedKeys = map[string]bool{
	"username": true, "user": true, "host": true, "hostname": true, "port": true,
	"database": true, "db": true, "dbname": true, "name": true,
}

// seenSecretKeySkipped says whether a Secret's value under key is not
// tracked.
func seenSecretKeySkipped(key string, saToken bool) bool {
	k := strings.ToLower(strings.TrimSpace(key))
	last := k
	if i := strings.LastIndexAny(k, "_-."); i >= 0 {
		last = k[i+1:]
	}
	return seenSecretSkippedKeys[k] || seenSecretSkippedKeys[last] || (saToken && k == "namespace")
}

// Seen is one task's set of secret values seen in its tool results,
// in two pools: values from Secret objects, and values the shape rules
// caught (secretSink). It lives with the task (an executor's per-task
// state) and is cleared, and closed to further values, when the task finalizes. No value
// in it is logged or published: it is read only to redact (Redact).
//
// Each pool has a fixed reserve, and each tool result is a generation with
// an allowance in each pool. A result may evict only its own earlier
// entries, never an earlier result's: past its allowance a new value
// replaces that result's own oldest entry, and when the pool is full of
// earlier results' entries the value is refused and counted (refused, a
// number only). So neither pool can flush the other, and no result, a
// forged or huge one included, can flush what earlier results carried; a
// task whose results hold more values than the pools keep tracks the
// earliest ones. A spare form of a value (addSpareLocked) is the one
// exception: it takes only free room, and any result's spare is dropped
// before another entry when room is needed. A value both pools would
// hold is kept in the Secret pool when it can take the value, else in the
// shape pool: in exactly one.
type Seen struct {
	mu      sync.Mutex
	set     map[string]bool // value -> held in the Secret pool
	secret  seenPool
	shape   seenPool
	charge  map[seenCharge]seenUse // each generation's use of each pool
	trie    *valueTrie             // immutable cached radix trie over tracked values; nil when stale
	nextGen uint64
	refused int  // values refused because a pool was full of earlier results'
	closed  bool // the task has finalized: a late delivery adds nothing
}

// seenPool is one pool's entries in insertion order, the oldest first.
type seenPool struct {
	entries []seenEntry
	bytes   int
}

type seenEntry struct {
	v   string
	gen uint64
	// spare: an extra form of a value (addSpareLocked), dropped before any
	// other entry whenever room is needed.
	spare bool
}

type seenCharge struct {
	gen    uint64
	secret bool
}

type seenUse struct{ entries, bytes int }

// newGen is a fresh generation, one per tool result.
func (s *Seen) newGen() uint64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.nextGen++
	return s.nextGen
}

func (s *Seen) pool(fromSecret bool) (p *seenPool, maxEntries, maxBytes, allowEntries, allowBytes int) {
	if fromSecret {
		return &s.secret, seenSecretPoolEntries, seenSecretPoolBytes, seenSecretResultEntries, seenSecretResultBytes
	}
	return &s.shape, seenShapePoolEntries, seenShapePoolBytes, seenShapeResultEntries, seenShapeResultBytes
}

// Add tracks a Secret's plain value (a stringData value) and its base64
// form, as a result of its own.
func (s *Seen) Add(v string) { s.addPlain(v, true, s.newGen()) }

// AddShape tracks a value a shape rule caught, and its base64 form, in the
// shape-caught pool, as a result of its own.
func (s *Seen) AddShape(v string) { s.addPlain(v, false, s.newGen()) }

func (s *Seen) addPlain(v string, fromSecret bool, gen uint64) {
	v = strings.TrimSpace(v)
	if !seenSecretSized(v) {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.addLocked(v, fromSecret, gen)
	s.addLocked(base64.StdEncoding.EncodeToString([]byte(v)), fromSecret, gen)
}

// addEncoded tracks a Secret data value: the base64 form as given, and the
// decoded value when it decodes to text, trimmed, with that trimmed value's
// own base64 when trimming changed it (a file's or echo's trailing newline
// gone, as a re-encoding of the value would have it). That third form is a
// spare (addSpareLocked): it never takes the place of another value. A
// value that decodes to fewer than seenSecretMinBytes is not tracked in
// either form.
func (s *Seen) addEncoded(b64 string, gen uint64) {
	b64 = strings.TrimSpace(b64)
	raw, err := base64.StdEncoding.DecodeString(b64)
	if err == nil && len(strings.TrimSpace(string(raw))) < seenSecretMinBytes {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.addLocked(b64, true, gen)
	if err != nil || !utf8.Valid(raw) {
		return
	}
	trimmed := strings.TrimSpace(string(raw))
	s.addLocked(trimmed, true, gen)
	if trimmed != string(raw) {
		s.addSpareLocked(base64.StdEncoding.EncodeToString([]byte(trimmed)), gen)
	}
}

// addSpareLocked tracks v in the Secret pool for generation gen only while
// gen's allowance and the pool both have room for it, evicting nothing,
// and as a spare: the first entry dropped when another value needs room.
// So the Secret pool's other entries are exactly what they would be with
// no spare form tracked at all.
func (s *Seen) addSpareLocked(v string, gen uint64) {
	if s.closed || !seenSecretSized(v) || strings.Contains(v, Redacted) {
		return
	}
	if _, held := s.set[v]; held {
		return
	}
	if s.set == nil {
		s.set = make(map[string]bool)
		s.charge = make(map[seenCharge]seenUse)
	}
	p, maxEntries, maxBytes, allowEntries, allowBytes := s.pool(true)
	key := seenCharge{gen, true}
	u := s.charge[key]
	if u.entries+1 > allowEntries || u.bytes+len(v) > allowBytes || len(p.entries)+1 > maxEntries || p.bytes+len(v) > maxBytes {
		return
	}
	p.entries = append(p.entries, seenEntry{v, gen, true})
	p.bytes += len(v)
	s.set[v] = true
	s.charge[key] = seenUse{u.entries + 1, u.bytes + len(v)}
	s.trie = nil
}

func seenSecretSized(v string) bool {
	return len(v) >= seenSecretMinBytes && len(v) <= seenSecretMaxValueBytes
}

// addLocked tracks v in its pool for generation gen, as Seen says.
func (s *Seen) addLocked(v string, fromSecret bool, gen uint64) {
	if s.closed || !seenSecretSized(v) || strings.Contains(v, Redacted) {
		return
	}
	if s.set == nil {
		s.set = make(map[string]bool)
		s.charge = make(map[seenCharge]seenUse)
	}
	inSecret, held := s.set[v]
	// Held only as a spare: added as if not held, the spare dropped only
	// once the add is sure to succeed, so a refused add keeps it tracked.
	spare := held && inSecret && s.secret.holdsSpare(v)
	if spare {
		inSecret, held = false, false
	}
	if held && (!fromSecret || inSecret) {
		return
	}
	p, maxEntries, maxBytes, allowEntries, allowBytes := s.pool(fromSecret)
	key := seenCharge{gen, fromSecret}
	// Whether p can take v at all, reclaiming only gen's own entries, is
	// known before anything changes: a value p refuses evicts nothing, and
	// one the shape pool holds stays there.
	own := s.charge[key]
	if allowEntries < 1 || len(v) > allowBytes {
		return
	}
	// Other results' spares can be dropped for it too.
	for _, e := range p.entries {
		if e.spare && e.gen != gen {
			own.entries++
			own.bytes += len(e.v)
		}
	}
	if len(p.entries)-own.entries+1 > maxEntries || p.bytes-own.bytes+len(v) > maxBytes {
		s.refused++
		return
	}
	if spare {
		s.removeLocked(&s.secret, true, func(e seenEntry) bool { return e.spare && e.v == v })
	}
	if held {
		// A shape-caught value a Secret also holds moves to the Secret pool.
		s.removeLocked(&s.shape, false, func(e seenEntry) bool { return e.v == v })
	}
	// A spare goes first, its own result's within the allowance and any
	// result's within the pool, then gen's own oldest entry.
	for u := s.charge[key]; u.entries+1 > allowEntries || u.bytes+len(v) > allowBytes; u = s.charge[key] {
		if !s.removeLocked(p, fromSecret, func(e seenEntry) bool { return e.gen == gen && e.spare }) &&
			!s.removeLocked(p, fromSecret, func(e seenEntry) bool { return e.gen == gen }) {
			return // nothing of its own left to replace: refused
		}
	}
	for len(p.entries)+1 > maxEntries || p.bytes+len(v) > maxBytes {
		if !s.removeLocked(p, fromSecret, func(e seenEntry) bool { return e.spare }) &&
			!s.removeLocked(p, fromSecret, func(e seenEntry) bool { return e.gen == gen }) {
			s.refused++
			return
		}
	}
	p.entries = append(p.entries, seenEntry{v, gen, false})
	p.bytes += len(v)
	s.set[v] = fromSecret
	u := s.charge[key]
	s.charge[key] = seenUse{u.entries + 1, u.bytes + len(v)}
	s.trie = nil
}

// holdsSpare says whether v is one of p's spares.
func (p *seenPool) holdsSpare(v string) bool {
	for _, e := range p.entries {
		if e.spare && e.v == v {
			return true
		}
	}
	return false
}

// removeLocked drops the oldest entry of p that match says, and says
// whether there was one.
func (s *Seen) removeLocked(p *seenPool, fromSecret bool, match func(seenEntry) bool) bool {
	for i, e := range p.entries {
		if !match(e) {
			continue
		}
		p.entries = slices.Delete(p.entries, i, i+1)
		p.bytes -= len(e.v)
		delete(s.set, e.v)
		key := seenCharge{e.gen, fromSecret}
		if u := s.charge[key]; u.entries <= 1 {
			delete(s.charge, key)
		} else {
			s.charge[key] = seenUse{u.entries - 1, u.bytes - len(e.v)}
		}
		s.trie = nil
		return true
	}
	return false
}

// Size is how many values the set holds.
func (s *Seen) Size() int {
	if s == nil {
		return 0
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.set)
}

// Has says whether v is tracked; for tests.
func (s *Seen) Has(v string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, ok := s.set[v]
	return ok
}

// Values is every tracked value; for tests.
func (s *Seen) Values() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.valuesLocked()
}

func (s *Seen) valuesLocked() []string {
	out := make([]string, 0, len(s.secret.entries)+len(s.shape.entries))
	for _, e := range s.secret.entries {
		out = append(out, e.v)
	}
	for _, e := range s.shape.entries {
		out = append(out, e.v)
	}
	return out
}

// cachedTrie returns an immutable radix trie over the tracked values, or nil
// when none are tracked. Because a built valueTrie is never mutated, callers
// may match against it after the lock is released.
func (s *Seen) cachedTrie() *valueTrie {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.secret.entries)+len(s.shape.entries) == 0 {
		return nil
	}
	if s.trie == nil {
		s.trie = newValueTrie(s.valuesLocked())
	}
	return s.trie
}

// Clear forgets every value and takes no more: the task has finalized, so
// a tool result still on its way adds nothing. It says how many
// values the set refused while it was open (a count, never a value).
func (s *Seen) Clear() int {
	if s == nil {
		return 0
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	n := s.refused
	s.set, s.secret, s.shape, s.charge, s.trie, s.refused, s.closed = nil, seenPool{}, seenPool{}, nil, nil, 0, true
	return n
}

// Redact replaces every tracked value in text with the marker, the longest
// first where two overlap: read left to right, the longest tracked value
// that starts at a position is replaced and the read resumes after it, as
// strings.Replacer does with the values ordered longest first. A tracked
// value whose run (wrappedRunBytes, read forward from the value's end) ends
// in a joiner followed at once by a line break and a wrapped rest, by the
// rule the wrap pass reads one with (wrappedRestEnd), is replaced with the
// run's tail and the rest as one marker, as the wrap pass replaces the same
// text when nothing is tracked.
func (s *Seen) Redact(text string) string {
	if s == nil || text == "" {
		return text
	}
	trie := s.cachedTrie()
	if trie == nil {
		return text
	}
	var sb strings.Builder
	last, taken := 0, 0 // last: text before it is read; taken: text before it is written or replaced
	matched := false
	var runs runEnd
	trie.eachMatch(text, func(start, end int) {
		if !matched {
			matched = true
			sb.Grow(len(text))
		}
		if start > taken {
			sb.WriteString(text[max(last, taken):start])
		}
		last = end
		if start >= taken {
			sb.WriteString(Redacted)
		}
		if end > taken {
			taken = end
			// The head is the value and the rest of its run: a value may
			// be tracked without a trailing dot, or sit inside a longer
			// token.
			head := runs.end(text, end)
			if rest := wrappedRestEnd(text, head); rest > head {
				taken = rest
			}
		}
	})
	if !matched {
		return text
	}
	if len(text) > taken {
		sb.WriteString(text[max(last, taken):])
	}
	return finishRedacted(sb.String(), sb.Cap())
}

// finishRedacted returns the constant Redacted when the whole result collapsed
// to it, and clones out when it sits inside a much larger builder buffer so
// callers do not retain an oversized backing array.
func finishRedacted(out string, bufCap int) string {
	if out == Redacted {
		return Redacted
	}
	if bufCap > redactShrinkCloneMinCap && len(out)*redactShrinkCloneFactor < bufCap {
		return strings.Clone(out)
	}
	return out
}

// valueTrie is a radix trie over a set of values: each node holds the bytes
// its values share past its parent's edge, and an edge per next byte. It
// has at most two nodes per value and refers to the values' own bytes, so
// it costs memory in the number of values, and finding the longest value
// at a position reads at most that value's length.
type valueTrie struct{ nodes []trieNode }

type trieNode struct {
	prefix string // bytes after the parent's edge byte, common to the node's values
	term   bool   // a value ends after prefix
	edges  []byte // the next byte of each child, ascending
	kids   []int  // the child at each edge
}

// newValueTrie builds the trie over vals; empty values are left out.
func newValueTrie(vals []string) *valueTrie {
	sorted := make([]string, 0, len(vals))
	for _, v := range vals {
		if v != "" {
			sorted = append(sorted, v)
		}
	}
	slices.Sort(sorted)
	sorted = slices.Compact(sorted)
	t := &valueTrie{}
	if len(sorted) > 0 {
		t.build(sorted, 0)
	}
	return t
}

// build adds the node for vals (sorted, distinct, non-empty past depth
// unless one ends there) whose first depth bytes are already read, and
// returns its index.
func (t *valueTrie) build(vals []string, depth int) int {
	first, lastV := vals[0], vals[len(vals)-1]
	cp := depth
	for cp < len(first) && cp < len(lastV) && first[cp] == lastV[cp] {
		cp++
	}
	id := len(t.nodes)
	t.nodes = append(t.nodes, trieNode{prefix: first[depth:cp]})
	if len(first) == cp {
		t.nodes[id].term = true
		vals = vals[1:]
	}
	for len(vals) > 0 {
		c := vals[0][cp]
		n := 1
		for n < len(vals) && vals[n][cp] == c {
			n++
		}
		kid := t.build(vals[:n], cp+1)
		t.nodes[id].edges = append(t.nodes[id].edges, c)
		t.nodes[id].kids = append(t.nodes[id].kids, kid)
		vals = vals[n:]
	}
	return id
}

// longestAt is the end of the longest value that text[p:] starts with, or
// -1.
func (t *valueTrie) longestAt(text string, p int) int {
	if len(t.nodes) == 0 {
		return -1
	}
	best, n := -1, &t.nodes[0]
	for {
		if !strings.HasPrefix(text[p:], n.prefix) {
			return best
		}
		p += len(n.prefix)
		if n.term {
			best = p
		}
		if p == len(text) {
			return best
		}
		k, ok := slices.BinarySearch(n.edges, text[p])
		if !ok {
			return best
		}
		n = &t.nodes[n.kids[k]]
		p++
	}
}

// hasPrefix says whether some value starts with q.
func (t *valueTrie) hasPrefix(q string) bool {
	if len(t.nodes) == 0 {
		return false
	}
	n := &t.nodes[0]
	for {
		if len(q) <= len(n.prefix) {
			return strings.HasPrefix(n.prefix, q)
		}
		if !strings.HasPrefix(q, n.prefix) {
			return false
		}
		q = q[len(n.prefix):]
		k, ok := slices.BinarySearch(n.edges, q[0])
		if !ok {
			return false
		}
		n = &t.nodes[n.kids[k]]
		q = q[1:]
	}
}

// eachMatch calls fn with the start and end of each match in text, left to
// right: at each position the longest value there, the read resuming after
// it; no two matches overlap.
func (t *valueTrie) eachMatch(text string, fn func(start, end int)) {
	for p := 0; p < len(text); {
		if end := t.longestAt(text, p); end > p {
			fn(p, end)
			p = end
			continue
		}
		p++
	}
}

// runEnd finds where the run of wrappedRunBytes starting at an offset of a
// text ends, remembering the last run it read: matches in order inside one
// long run then read it once, not once each.
type runEnd struct{ from, to int }

func (r *runEnd) end(text string, at int) int {
	if r.to > 0 && at >= r.from && at <= r.to {
		return r.to
	}
	to := at
	for to < len(text) && wrappedRunByte[text[to]] {
		to++
	}
	r.from, r.to = at, to
	return to
}

// Scrub is what of an answer goes on TASKS: the task's seen
// values exact-matched out, then the shape rules. seen may be nil (no
// tool results read, or nothing seen).
func Scrub(text string, seen *Seen) string {
	// The scrub as it stands first: the seen pass, the rules, and the joined
	// JWT parts' last step, those parts read from the text as given (the
	// seen pass can take a JWT match's start before the rules see it). The
	// glued Authorization step then adds to that whole output, its keys
	// read from the text as given and as the seen pass leaves it (#9536).
	redacted := seen.Redact(text)
	if !hasStringLineEscape(text) || !hasStringLineEscape(redacted) {
		out := scrubLastStepOf(scrubInlineJoinedJWTs(redacted), lastStepTexts{parts: jwtJoinedParts(text)})
		given, glued := gluedAuthorizationCredentials(text)
		if redacted != text {
			after, gluedAfter := gluedAuthorizationCredentials(redacted)
			given = append(given, after...)
			glued = glued || gluedAfter
		}
		return readWhole(scrubGluedAuthorizationLast(out, lastStepTexts{creds: given, gluedAuth: glued}), func(o string) string { return Scrub(o, seen) })
	}
	// A line or control escape inside a JSON string: the seen pass reads the
	// whole text, the rest a piece between such escapes at a time
	// (scrubStringLines). The last step's texts are what the whole text and
	// each of its pieces give, as given and as the seen pass leaves it.
	parts := lastStepTextsOfPieces(text, func(s string) lastStepTexts { return lastStepTexts{parts: jwtJoinedParts(s)} })
	glued := func(s string) lastStepTexts {
		creds, g := gluedAuthorizationCredentials(s)
		return lastStepTexts{creds: creds, gluedAuth: g}
	}
	given, after := lastStepTextsOfPieces(text, glued), lastStepTextsOfPieces(redacted, glued)
	sharedParts := lastStepTexts{shared: newLastStepSet(parts.parts, nil)}
	last := lastStepTexts{gluedAuth: given.gluedAuth || after.gluedAuth, shared: newLastStepSet(nil, append(given.creds, after.creds...))}
	core := func(p string) string {
		return scrubGluedAuthorizationLast(scrubLastStepOf(scrubInlineJoinedJWTs(p), sharedParts), last)
	}
	return scrubStringLines(redacted, core, func(s string) string { return wholeChain(core(s)) })
}

var (
	// yamlSecretKindPattern finds a kind: Secret line at a scope's own top
	// level (column 0 once a list item is dedented), a trailing comment
	// allowed; yamlAnySecretKindPattern finds one at any depth, to decide
	// whether a text is worth reading for scopes at all.
	yamlSecretKindPattern    = regexp.MustCompile(`(?m)^kind:[ \t]*["']?Secret["']?[ \t]*(?:#.*)?\r?$`)
	yamlAnySecretKindPattern = regexp.MustCompile(`(?m)^[ \t]*(?:-[ \t]+)*kind:[ \t]*["']?Secret["']?[ \t]*(?:#.*)?\r?$`)
	yamlDocSeparatorPattern  = regexp.MustCompile(`(?m)^---[ \t]*(?:#.*)?\r?$`)
	yamlListItemPattern      = regexp.MustCompile(`^([ \t]*)-[ \t]+\S`)
	yamlTopBlockPattern      = regexp.MustCompile(`^(data|stringData)[ \t]*:[ \t]*(?:#.*)?$`)
	yamlDataEntryPattern     = regexp.MustCompile(`^[ \t]+["']?([-A-Za-z0-9_./]+)["']?[ \t]*:[ \t]*(.*?)[ \t]*$`)
)

// CollectToolResult adds the secret values one tool result carries: every
// value of a Kubernetes Secret's data (base64, decoded too) and stringData,
// whether the result holds the object as JSON (at any depth, in JSON text
// inside a string included, or cut short) or as YAML (a document, or an
// item of a list), and the values secretSink describes: a string under a
// JSON key that names a credential outright, and what the shape rules hand
// on from the result's text.
func (s *Seen) CollectToolResult(raw json.RawMessage) {
	if s == nil || len(raw) == 0 {
		return
	}
	c := toolResultCollector{set: s, budget: toolResultScanCap, embeddedBudget: toolResultScanCap, gen: s.newGen()}
	var v any
	if json.Unmarshal(raw, &v) != nil {
		c.text(string(raw), 0)
		return
	}
	c.value(v, 0)
}

type toolResultCollector struct {
	set    *Seen
	budget int // bytes of text the shape rules may still read
	// embeddedBudget is the same for the values read out of the result's
	// texts (embeddedJSON): a budget of its own, so a large value found in
	// one string doesn't leave a later string without its shape scan.
	embeddedBudget int
	inEmbedded     bool   // reading embedded values: budget is theirs
	gen            uint64 // this result's generation (Seen)
}

func (c *toolResultCollector) addSecret(v string)          { c.set.addPlain(v, true, c.gen) }
func (c *toolResultCollector) addSecretEncoded(b64 string) { c.set.addEncoded(b64, c.gen) }

func (c *toolResultCollector) value(v any, depth int) {
	switch t := v.(type) {
	case string:
		c.text(t, depth)
	case map[string]any:
		secret := false
		kind, _ := t["kind"].(string)
		if items, ok := t["items"].([]any); ok && kind == "SecretList" {
			// The API server's SecretList leaves kind off its items: each
			// is a Secret.
			for _, it := range items {
				if m, ok := it.(map[string]any); ok && m["kind"] == nil {
					m["kind"] = "Secret"
				}
			}
		}
		if kind == "Secret" {
			c.secretObject(t)
			secret = true
		}
		for k, x := range t {
			if secret && (k == "data" || k == "stringData") {
				continue // read above
			}
			if sv, ok := x.(string); ok && keyClearlyNamesSecret(k) && !jsonValueNotASecret(sv) {
				c.exactCaught(sv)
			}
			c.value(x, depth)
		}
	case []any:
		for _, x := range t {
			c.value(x, depth)
		}
	}
}

// envVarReferencePattern is a value that is wholly an upper-case
// environment variable reference ($DB_PASSWORD, ${DB_PASSWORD}).
var envVarReferencePattern = regexp.MustCompile(`^\$\{?[A-Z_][A-Z0-9_]*\}?$`)

// jsonValueNotASecret says a decoded JSON string under a credential key is
// plainly not a value: the whole of it, as decoded, is a state word
// (credentialStateWords, credentialWholeValueWords: password: disabled) or
// an upper-case environment variable reference. A narrower test than the
// free-text valueNotASecret on purpose: the value's edges are exact, so it
// is not trimmed, and a value that only looks like a placeholder ($(...),
// <...>, a mixed-case $name) can be a credential and is tracked.
func jsonValueNotASecret(v string) bool {
	lower := strings.ToLower(v)
	return credentialStateWords[lower] || credentialWholeValueWords[lower] || envVarReferencePattern.MatchString(v)
}

// secretObject adds a decoded Secret object's values, but for the keys
// seenSecretKeySkipped names.
func (c *toolResultCollector) secretObject(m map[string]any) {
	saToken := m["type"] == "kubernetes.io/service-account-token"
	// In key order, so which values a result over its allowance keeps
	// (its last) does not depend on map order.
	if data, ok := m["data"].(map[string]any); ok {
		for _, k := range slices.Sorted(maps.Keys(data)) {
			if sv, ok := data[k].(string); ok && !seenSecretKeySkipped(k, saToken) {
				c.addSecretEncoded(sv)
			}
		}
	}
	if sd, ok := m["stringData"].(map[string]any); ok {
		for _, k := range slices.Sorted(maps.Keys(sd)) {
			if sv, ok := sd[k].(string); ok && !seenSecretKeySkipped(k, saToken) {
				c.addSecret(sv)
			}
		}
	}
}

// text reads one string of a result: as JSON when it is JSON text (read
// whole, or scanned when cut short), as YAML when it holds a kind: Secret
// line (both within toolResultParseCap), and through the shape rules within
// the scan budget. JSON that
// parses is read as a structure, so the shape rules see each of its
// strings unescaped, and then as text too, so the rules that need a key
// and its value together see pairs that span fields or items (an env
// entry's name and value, a flag and its value in an args list, a header
// list's name and value).
func (c *toolResultCollector) text(t string, depth int) {
	if t == "" {
		return
	}
	scan := capBytes(t, toolResultScanCap)
	parse := capBytes(t, toolResultParseCap)
	embedded := false
	if trimmed := strings.TrimSpace(parse); depth < toolResultNestDepth && (strings.HasPrefix(trimmed, "{") || strings.HasPrefix(trimmed, "[")) {
		var v any
		if json.Unmarshal([]byte(trimmed), &v) == nil {
			c.value(v, depth+1)
			c.shapeScan(blankMultilineJSONStrings(scan))
			return
		}
		// Not one JSON value: values on their own lines, a value cut short,
		// or a line that opens with a brace and isn't JSON. Scanned whole as
		// cut-short JSON, as before, which also reads a value later on a line;
		// and read line by line as well, as text that doesn't open with JSON
		// is, so a bad line that throws the whole scan off hides nothing after
		// it.
		if strings.Contains(parse, "Secret") {
			c.jsonSecretScan(trimmed)
			embedded = true
		}
	} else if depth < toolResultNestDepth && strings.Contains(parse, "Secret") {
		// The whole text read, not the shape scan's first part of it: a
		// Secret printed after a long log is still read.
		embedded = true
	}
	// YAML Secrets are read as far as JSON ones are, the parse cap, not
	// only the shape scan's first part: a Secret printed after a long log is
	// still read.
	if strings.Contains(parse, "Secret") && yamlAnySecretKindPattern.MatchString(parse) {
		c.yamlSecrets(parse)
	}
	c.shapeScan(scan)
	// After the text's own shape scan: the values read here go through the
	// shape rules too, against a budget of their own (embeddedBudget), so they
	// use up neither the budget the text itself is scanned with nor what is
	// left of it for the result's later strings. A value nested inside one
	// already being read draws from the same embedded budget.
	if embedded {
		if c.inEmbedded {
			c.embeddedJSON(parse, depth)
		} else {
			c.inEmbedded = true
			c.budget, c.embeddedBudget = c.embeddedBudget, c.budget
			c.embeddedJSON(parse, depth)
			c.budget, c.embeddedBudget = c.embeddedBudget, c.budget
			c.inEmbedded = false
		}
	}
}

// toolResultEmbeddedStarts bounds how many lines embeddedJSON tries to
// decode from; past it, the rest of the text is scanned once
// (jsonSecretScan) instead. A stray quote in that rest ends at its line
// (jsonSecretScan), so it can't hide what comes after it.
const toolResultEmbeddedStarts = 256

// embeddedJSON reads the JSON values in t that start on a line of their own
// after other text (a warning line, a step's echo, a second command's output
// before a kubectl -o json): each line that opens with { or [ is decoded
// from there, a value and any that follow it on the same run, and a Secret
// among them is read as one read whole would be. A line inside a value
// already read is not tried again.
//
// A line that doesn't decode (cut short, or a brace that opens no JSON) is
// scanned as cut-short JSON (jsonSecretScan) only up to the next line that
// opens a value no deeper than the line it started on, and
// the lines from there are tried again, so one bad line hides nothing after
// it. A try that fails, at once or after values it read, ends its stretch:
// the rest of it is scanned, not tried again. So each byte of t is decoded
// at most once and scanned at most once, but for the retries below.
//
// A value whose nested value starts a line no deeper than its own opening
// brace (after a key's colon, say) runs past its stretch: its decode ends
// early, with the stretch. Then it is decoded again from where that decode
// started, over the rest of t, and the decoder finds its end; the lines
// inside it are then still tried from the stretch's end. A retry that fails
// falls back to the stretch as above; the first that reads to the end of t
// also scans from its start to the end, once. What the retries read past
// their stretches is bounded by len(t) in all (retry), so the work stays
// linear; past that, a value cut by its stretch is scanned as above: the
// last retry may read to the end of t, so the retries read at most twice
// len(t) past their stretches in all. It returns how many bytes the
// retries' decoders took from t, and the scan to the end read, counted
// apart from that bound (a test holds them to a multiple of len(t)).
func (c *toolResultCollector) embeddedJSON(t string, depth int) (retried int) {
	tries, retry, scannedToEnd := 0, len(t), false
	for off := 0; off < len(t); {
		nl := strings.IndexByte(t[off:], '\n')
		lineEnd := len(t)
		if nl >= 0 {
			lineEnd = off + nl
		}
		start := off
		for start < lineEnd && (t[start] == ' ' || t[start] == '\t') {
			start++
		}
		if start == lineEnd || (t[start] != '{' && t[start] != '[') {
			off = lineEnd + 1
			continue
		}
		if tries == toolResultEmbeddedStarts {
			if strings.Contains(t[start:], "Secret") {
				c.jsonSecretScan(t[start:])
			}
			return retried
		}
		tries++
		end := nextValueLineAt(t, lineEnd, start-off)
		stretch := t[start:end]
		dec := json.NewDecoder(strings.NewReader(stretch))
		read, failed, short := 0, false, false
		for {
			var v any
			if err := dec.Decode(&v); err != nil {
				failed, short = true, errors.Is(err, io.ErrUnexpectedEOF)
				break
			}
			read = int(dec.InputOffset())
			c.value(v, depth+1)
			rest := strings.TrimLeft(stretch[read:], " \t\r\n")
			if rest == "" || (rest[0] != '{' && rest[0] != '[') {
				break
			}
		}
		if failed && short && end < len(t) && retry > 0 {
			from := start + read
			n, past, pulled, ok := c.decodePast(t[from:], end-from, depth)
			retried += pulled
			retry -= past
			if ok {
				// The lines inside the value are still tried on their own
				// from the stretch's end, so a value nested where c.value
				// doesn't read it as a Secret (under a key a later one
				// overwrites, in an object that isn't one) is read; and what
				// follows the value on its last line is scanned.
				lineEnd := len(t)
				if i := strings.IndexByte(t[from+n:], '\n'); i >= 0 {
					lineEnd = from + n + i
				}
				if strings.Contains(t[from+n:lineEnd], "Secret") {
					c.jsonSecretScan(t[from+n : lineEnd])
				}
				off = end
				continue
			}
			if past == len(t)-end && !scannedToEnd {
				// The retry read to the end of t, cut short: the value may
				// run to the end of the output. What it read is scanned
				// once, from the try's start, so a cut-short Secret's kind
				// and data are read in one scan. Only the first such retry
				// scans; the lines are still tried after it, as below, since
				// what failed may be a broken line before a value of its own.
				scannedToEnd = true
				if strings.Contains(t[from:], "Secret") {
					c.jsonSecretScan(t[from:])
					retried += len(t) - from
				}
			}
		}
		if failed {
			// The failed decode read the stretch from the last value read
			// (or its start) up to its error; the rest of the stretch is
			// scanned instead, once, and no line in it is tried again, so
			// no byte is decoded twice.
			if strings.Contains(stretch[read:], "Secret") {
				c.jsonSecretScan(stretch[read:])
			}
			off = end
			continue
		}
		// The values read end before other text on their last line: the
		// rest of that line is scanned, as a value read whole after other
		// text on its line would be.
		next := start + read
		lineEnd = len(t)
		off = len(t)
		if i := strings.IndexByte(t[next:], '\n'); i >= 0 {
			lineEnd = next + i
			off = lineEnd + 1
		}
		if strings.Contains(t[next:lineEnd], "Secret") {
			c.jsonSecretScan(t[next:lineEnd])
		}
	}
	return retried
}

// decodePast decodes one JSON value from the start of t, which a stretch of
// cut bytes cut short, and reads it (c.value) when it decodes whole. It
// returns the value's length, what the decode read past cut whether it
// decoded or not, and how many bytes the decoder took from t.
func (c *toolResultCollector) decodePast(t string, cut int, depth int) (n, past, pulled int, ok bool) {
	src := &countingReader{r: strings.NewReader(t)}
	dec := json.NewDecoder(src)
	var v any
	err := dec.Decode(&v)
	read := len(t) // a value cut short at the end of t read all of it
	var syntax *json.SyntaxError
	switch {
	case err == nil:
		read = int(dec.InputOffset())
	case errors.As(err, &syntax):
		read = int(syntax.Offset)
	}
	past = max(read-cut, 0)
	if err != nil {
		return 0, past, src.n, false
	}
	c.value(v, depth+1)
	return read, past, src.n, true
}

// countingReader counts the bytes read through it.
type countingReader struct {
	r *strings.Reader
	n int
}

func (cr *countingReader) Read(p []byte) (int, error) {
	n, err := cr.r.Read(p)
	cr.n += n
	return n, err
}

// nextValueLineAt is where the first line after from starts that opens with
// { or [ after at most indent spaces or tabs, or len(t): where a value
// printed after the one at from, at its depth or shallower, would start. A
// brace indented deeper is a nested value's, inside the one being read.
func nextValueLineAt(t string, from, indent int) int {
	for i := from; i < len(t); {
		nl := strings.IndexByte(t[i:], '\n')
		if nl < 0 {
			return len(t)
		}
		i += nl + 1
		j := i
		for j < len(t) && j-i <= indent && (t[j] == ' ' || t[j] == '\t') {
			j++
		}
		if j-i <= indent && j < len(t) && (t[j] == '{' || t[j] == '[') {
			return i
		}
	}
	return len(t)
}

// blankMultilineJSONStrings is JSON text t for the shape rules that pair
// sibling fields (an env entry's name and value, a flag and its value in an
// args list): every string token holding an escaped line break inside it is
// emptied in place, since c.value already reads it as text of its own and
// its \n would run one line's value into the next. A string whose escaped
// breaks all trail it ("value\n") is kept: nothing follows the break to run
// into, and an answer may quote the value in that escaped spelling. Keys
// keep their order; a string cut short at the end of t is left as it is.
func blankMultilineJSONStrings(t string) string {
	if !strings.Contains(t, `\n`) && !strings.Contains(t, `\r`) {
		return t
	}
	var sb strings.Builder
	sb.Grow(len(t))
	for i := 0; i < len(t); {
		if t[i] != '"' {
			sb.WriteByte(t[i])
			i++
			continue
		}
		end, multiline := i+1, false
		for end < len(t) && t[end] != '"' {
			if t[end] == '\\' && end+1 < len(t) {
				if t[end+1] == 'n' || t[end+1] == 'r' {
					multiline = true
				}
				end++
			}
			end++
		}
		if end >= len(t) {
			sb.WriteString(t[i:])
			break
		}
		if multiline && !onlyTrailingBreaks(t[i+1:end]) {
			sb.WriteString(`""`)
		} else {
			sb.WriteString(t[i : end+1])
		}
		i = end + 1
	}
	return sb.String()
}

// onlyTrailingBreaks reports whether the escaped JSON string body b holds
// its escaped line breaks (\n, \r) only at its end, after some other text.
func onlyTrailingBreaks(b string) bool {
	trimmed := b
	for {
		if t, ok := strings.CutSuffix(trimmed, `\n`); ok {
			trimmed = t
			continue
		}
		if t, ok := strings.CutSuffix(trimmed, `\r`); ok {
			trimmed = t
			continue
		}
		break
	}
	if trimmed == "" || strings.HasSuffix(trimmed, `\`) {
		return false
	}
	return !strings.Contains(trimmed, `\n`) && !strings.Contains(trimmed, `\r`)
}

// shapeScan runs the shape rules over scan, within what is left of the
// result's scan budget, handing what they catch to shapeCaught.
func (c *toolResultCollector) shapeScan(scan string) {
	if c.budget <= 0 {
		return
	}
	if len(scan) > c.budget {
		scan = capBytes(scan, c.budget)
	}
	c.budget -= len(scan)
	scrubInlineTo(scan, c.shapeCaught)
}

// shapeCaught tracks a value secretSink hands on, cut from free text, its
// quotes and trailing punctuation taken off (trimValueEdges), in the
// shape-caught pool (trackShape).
func (c *toolResultCollector) shapeCaught(v string) { c.trackShape(trimValueEdges(v)) }

// exactCaught tracks a value whose edges are already exact, a decoded JSON
// string, as it is: trailing punctuation in it is its own, not a
// sentence's (trackShape). Where trimValueEdges would change it, the
// trimmed form is tracked as well, unless it is a state word or an env
// var reference (jsonValueNotASecret), for an answer that drops the
// value's quotes or trailing punctuation; Redact replaces the longest
// match first, so the exact form still covers its own punctuation.
func (c *toolResultCollector) exactCaught(v string) {
	c.trackShape(v)
	if tv := trimValueEdges(v); tv != v && !jsonValueNotASecret(tv) {
		c.trackShape(tv)
	}
}

// trackShape adds v to the shape-caught pool unless it holds a space (a
// phrase, "14 bytes" or "denied for user ...", is not a credential to
// match everywhere).
func (c *toolResultCollector) trackShape(v string) {
	if strings.ContainsAny(v, " \t\r\n") {
		return
	}
	c.set.addPlain(v, false, c.gen)
}

// jsonSecretScan reads Secret data out of JSON text that does not parse
// whole (cut short): a scan that tracks each object's own kind, type and
// data and stringData blocks, so a block is read for the object it belongs
// to, whatever other kinds the text holds (an ownerReference, another item
// of a list). An object's pairs are taken when it closes, or at the cut
// when its kind was read before it; a pair cut short is not taken. In
// kubectl's output a block comes before its own object's kind, so an item
// cut inside its data is taken as a Secret when every item of its list
// read before it was one (kubectl get secrets -o json, cut short); a
// single Secret cut there, with no kind read at all, is not read. An item
// of a SecretList's items is a Secret: the API server's list (kubectl get
// --raw, a curl through the API proxy) leaves kind off its items. When
// the list's own kind comes after its items (keys sorted: jq -S, a
// re-marshalled map), a kind-less item is held until the list settles. An
// object cut before its type was read may be a service-account token, so
// its namespace is not taken.
func (c *toolResultCollector) jsonSecretScan(t string) {
	type pair struct {
		key, value string
		stringData bool
	}
	type frame struct {
		object     bool
		key        string
		haveKey    bool
		kind       string
		saToken    bool
		typeSeen   bool
		owner      *frame // a data block's object
		parent     *frame
		stringData bool
		pairs      []pair
		// an array's items read whole so far: Secrets, and anything else
		secretItems, otherItems int
		// kind-less items of this object's items, held until its kind is known
		deferred []*frame
	}
	var stack []*frame
	take := func(f *frame, cut bool) {
		saToken := f.saToken || cut && !f.typeSeen
		for _, p := range f.pairs {
			switch {
			case seenSecretKeySkipped(p.key, saToken):
			case p.stringData:
				c.addSecret(p.value)
			default:
				c.addSecretEncoded(p.value)
			}
		}
	}
	settle := func(f *frame, cut bool) {
		if !f.object || f.owner != nil {
			return
		}
		if f.kind == "SecretList" {
			for _, d := range f.deferred {
				take(d, false)
			}
		}
		f.deferred = nil
		kind := f.kind
		if p := f.parent; !cut && kind == "" && p != nil && !p.object && p.parent != nil && p.parent.key == "items" && p.parent.kind == "" {
			p.parent.deferred = append(p.parent.deferred, f)
			return
		}
		if p := f.parent; kind == "" && p != nil && !p.object && p.parent != nil && p.parent.kind == "SecretList" && p.parent.key == "items" {
			kind = "Secret" // the API server's SecretList leaves kind off its items
		}
		if p := f.parent; !cut && p != nil && !p.object {
			if kind == "Secret" {
				p.secretItems++
			} else {
				p.otherItems++
			}
		}
		if p := f.parent; cut && kind == "" && p != nil && !p.object && p.secretItems > 0 && p.otherItems == 0 {
			kind = "Secret"
		}
		if kind != "Secret" {
			return
		}
		take(f, cut)
	}
	valueDone := func() {
		if n := len(stack); n > 0 {
			stack[n-1].haveKey = false
		}
	}
	for i := 0; i < len(t); {
		ch := t[i]
		switch ch {
		case '{', '[':
			f := &frame{object: ch == '{'}
			if n := len(stack); n > 0 {
				f.parent = stack[n-1]
			}
			if n := len(stack); n > 0 && ch == '{' {
				if p := stack[n-1]; p.object && p.haveKey && p.owner == nil && (p.key == "data" || p.key == "stringData") {
					f.owner, f.stringData = p, p.key == "stringData"
				}
			}
			stack = append(stack, f)
			i++
		case '}', ']':
			if n := len(stack); n > 0 {
				settle(stack[n-1], false)
				stack = stack[:n-1]
			}
			valueDone()
			i++
		case '"':
			end := i + 1
			for end < len(t) && t[end] != '"' && t[end] != '\n' {
				if t[end] == '\\' && end+1 < len(t) && t[end+1] != '\n' {
					end++
				}
				end++
			}
			if end >= len(t) {
				i = len(t) // a string cut short: nothing after it is read
				break
			}
			if t[end] == '\n' {
				// No JSON string holds a raw line break: this quote opens none
				// (a stray quote on a line that isn't JSON). The scan goes on at
				// the line's end, so the quote can't pair with the next line's
				// and turn what follows inside out. If it stood where a value
				// goes, that value is done: the next line's string is a key.
				i = end
				valueDone()
				break
			}
			var str string
			ok := json.Unmarshal([]byte(t[i:end+1]), &str) == nil
			i = end + 1
			n := len(stack)
			if n == 0 || !stack[n-1].object {
				break
			}
			top := stack[n-1]
			if !top.haveKey {
				j := i
				for j < len(t) && (t[j] == ' ' || t[j] == '\t' || t[j] == '\r' || t[j] == '\n') {
					j++
				}
				if j < len(t) && t[j] == ':' {
					top.key, top.haveKey, i = str, true, j+1
				}
				break
			}
			if ok {
				switch {
				case top.owner != nil:
					top.owner.pairs = append(top.owner.pairs, pair{top.key, str, top.stringData})
				case top.key == "kind":
					top.kind = str
				case top.key == "type":
					top.typeSeen = true
					top.saToken = str == "kubernetes.io/service-account-token"
				}
			}
			top.haveKey = false
		case ',':
			valueDone()
			i++
		default:
			i++
		}
	}
	for k := len(stack) - 1; k >= 0; k-- {
		settle(stack[k], true)
	}
}

// yamlSecrets reads the data and stringData blocks of each YAML scope in t
// whose own kind is Secret: a document, and each list item at any depth
// (kubectl's -o yaml of several Secrets is a List whose items are
// indented), each item read only for its own lines.
//
// One pass over a document's lines keeps the list items still open, each at
// the column its keys start, and marks the innermost one whose own kind line
// is Secret: a line cut to that item's column that reads kind: Secret, as
// yamlScope tests it. An outer item can't own a line indented past an inner
// one. A second pass gives each line to the items that own it (below), so a
// line is read for at most two items however the items nest or however many
// blank lines run between them, and no Secret item is ever skipped. A Secret
// nested in another's non-data field owns its own lines; an item nested in a
// Secret that isn't one gives its lines to that Secret; and an item inside a
// Secret's data or stringData block (a "- " line in a block scalar there)
// gives them to that Secret, and, when it reads kind: Secret and is the
// innermost such item, to itself as well. It returns the bytes the item reads took in all, blank lines
// included (a test holds them to twice the document's size, and to its size
// where no Secret sits in another's data).
func (c *toolResultCollector) yamlSecrets(t string) (itemBytes int) {
	for _, doc := range yamlDocSeparatorPattern.Split(t, -1) {
		if !yamlAnySecretKindPattern.MatchString(doc) {
			continue
		}
		lines := strings.Split(doc, "\n")
		for i := range lines {
			lines[i] = strings.TrimRight(lines[i], "\r")
		}
		c.yamlScope(lines)
		type openItem struct{ col, start int }
		var open []openItem
		var secretItems []openItem
		marked := -1 // the start of the item last marked, so an item is marked once
		for k, line := range lines {
			if t := strings.TrimSpace(line); t == "" || strings.HasPrefix(t, "#") {
				continue // a blank or comment line, at any column, ends no item
			}
			indent := yamlIndent(line)
			for len(open) > 0 && indent < open[len(open)-1].col {
				open = open[:len(open)-1]
			}
			if m := yamlListItemPattern.FindStringSubmatchIndex(line); m != nil {
				open = append(open, openItem{col: m[1] - 1, start: k})
			}
			if len(open) == 0 {
				continue
			}
			top := open[len(open)-1]
			if top.start != marked && indent <= top.col && yamlSecretKindPattern.MatchString(line[top.col:]) {
				secretItems = append(secretItems, top)
				marked = top.start
			}
		}
		marks := make(map[int]bool, len(secretItems))
		for _, it := range secretItems {
			marks[it.start] = true
		}
		// An item has up to two owners. Its owner is the innermost marked
		// item open at it, unless it opened in a Secret's data or stringData
		// block: there it is text of that Secret's value, even a "- " line
		// reading kind: Secret, and that Secret is its owner. A "- kind:
		// Secret" line there is a Secret's manifest embedded in the value too,
		// so the innermost such item is also its second owner (sec), read
		// with a scope of its own, as main read it. Both are found when the
		// item opens, so a line's owners cost nothing however deep the items
		// nest, and a line is read for at most two items.
		type ownedItem struct {
			col, owner, ownerCol int
			self                 bool // its own owner, so inData is live for it
			inData               bool // its owner's line is in its data or stringData block
			sec, secCol          int  // the innermost Secret item opened in owner's data, if any
		}
		var order []int // the owners' starts, in the order first read
		bodies := make(map[int][]string, len(secretItems))
		read := func(owner, col int, line string) {
			if _, ok := bodies[owner]; !ok {
				order = append(order, owner)
			}
			bodies[owner] = append(bodies[owner], line[col:])
			itemBytes += len(line) + 1
		}
		var stack []ownedItem
		for k, line := range lines {
			if t := strings.TrimSpace(line); t == "" || strings.HasPrefix(t, "#") {
				// A blank or comment line, at any column, ends no item: it is
				// counted to each owner it falls in and read by no one. The
				// empty piece after a final newline is no line at all.
				if len(stack) > 0 && k < len(lines)-1 {
					top := stack[len(stack)-1]
					if top.owner >= 0 {
						itemBytes += len(line) + 1
					}
					if top.sec >= 0 {
						itemBytes += len(line) + 1
					}
				}
				continue
			}
			indent := yamlIndent(line)
			for len(stack) > 0 && indent < stack[len(stack)-1].col {
				stack = stack[:len(stack)-1]
			}
			pushed := false
			if m := yamlListItemPattern.FindStringSubmatchIndex(line); m != nil {
				item := ownedItem{col: m[1] - 1, owner: -1, sec: -1}
				var parent ownedItem
				hasParent := len(stack) > 0
				if hasParent {
					parent = stack[len(stack)-1]
				}
				switch {
				case hasParent && parent.owner >= 0 && parent.inData:
					item.owner, item.ownerCol, item.inData = parent.owner, parent.ownerCol, true
					item.sec, item.secCol = parent.sec, parent.secCol
					if marks[k] {
						item.sec, item.secCol = k, item.col
					}
				case marks[k]:
					item.owner, item.ownerCol, item.self = k, item.col, true
				case hasParent:
					item.owner, item.ownerCol, item.inData = parent.owner, parent.ownerCol, parent.inData
					item.sec, item.secCol = parent.sec, parent.secCol
				}
				stack = append(stack, item)
				pushed = true
			}
			if len(stack) == 0 {
				continue
			}
			top := &stack[len(stack)-1]
			if top.self && (pushed || indent == top.col) {
				// One of the owner's own keys: it opens or closes a block.
				top.inData = yamlTopBlockPattern.MatchString(line[top.col:])
			}
			if top.owner >= 0 {
				read(top.owner, top.ownerCol, line)
			}
			if top.sec >= 0 {
				read(top.sec, top.secCol, line)
			}
		}
		for _, start := range order {
			c.yamlScope(bodies[start])
		}
	}
	return itemBytes
}

// yamlScope reads one scope's top-level data and stringData blocks when
// its own top-level kind is Secret. lines are dedented: the scope's keys
// start at column 0.
func (c *toolResultCollector) yamlScope(lines []string) {
	secret, saToken := false, false
	for _, l := range lines {
		if yamlSecretKindPattern.MatchString(l) {
			secret = true
		}
		if strings.HasPrefix(l, "type:") && strings.Contains(l, "kubernetes.io/service-account-token") {
			saToken = true
		}
	}
	if !secret {
		return
	}
	block := ""
	for _, l := range lines {
		if strings.TrimSpace(l) == "" || strings.HasPrefix(strings.TrimSpace(l), "#") {
			continue
		}
		if yamlIndent(l) == 0 {
			block = ""
			if m := yamlTopBlockPattern.FindStringSubmatch(l); m != nil {
				block = m[1]
			}
			continue
		}
		if block == "" {
			continue
		}
		em := yamlDataEntryPattern.FindStringSubmatch(l)
		if em == nil || seenSecretKeySkipped(em[1], saToken) {
			continue
		}
		// Both forms of a quoted value with escapes in it: an answer may
		// repeat the value or quote the manifest as written.
		v, raw := yamlScalar(em[2])
		for _, x := range slices.Compact([]string{v, raw}) {
			if block == "data" {
				c.addSecretEncoded(x)
			} else {
				c.addSecret(x)
			}
		}
	}
}

// yamlScalar is an entry's value: a quoted one's contents with its escapes
// read, and raw, the contents as written between the quotes (yamlQuoted),
// else the value with a trailing comment taken off (and an opening quote
// that never closes), raw the same.
func yamlScalar(v string) (value, raw string) {
	if len(v) >= 2 && (v[0] == '"' || v[0] == '\'') {
		if q, r, ok := yamlQuoted(v); ok {
			return q, r
		}
		v = v[1:]
	}
	if i := strings.Index(v, " #"); i >= 0 {
		v = v[:i]
	}
	v = strings.TrimSpace(v)
	return v, v
}

func yamlIndent(l string) int {
	return len(l) - len(strings.TrimLeft(l, " \t"))
}

// yamlEscapes are the one-character escapes of a double-quoted YAML scalar.
var yamlEscapes = map[byte]string{
	'0': "\x00", 'a': "\a", 'b': "\b", 't': "\t", '\t': "\t", 'n': "\n", 'v': "\v", 'f': "\f",
	'r': "\r", 'e': "\x1b", ' ': " ", '"': "\"", '/': "/", '\\': "\\", 'N': "\u0085",
	'_': "\u00a0", 'L': "\u2028", 'P': "\u2029",
}

// yamlQuoted reads the quoted scalar v opens with: raw is its contents as
// written, value the same with its escapes read (in double quotes the
// backslash escapes, in single quotes each doubled quote as one), or raw
// again when an escape is not YAML's. ok is false when the quote does not
// close.
func yamlQuoted(v string) (value, raw string, ok bool) {
	q := v[0]
	end := -1
	for i := 1; i < len(v) && end < 0; i++ {
		switch {
		case q == '"' && v[i] == '\\':
			i++
		case v[i] != q:
		case q == '\'' && i+1 < len(v) && v[i+1] == '\'':
			i++
		default:
			end = i
		}
	}
	if end < 0 {
		return "", "", false
	}
	raw = v[1:end]
	if q == '\'' {
		return strings.ReplaceAll(raw, "''", "'"), raw, true
	}
	if value, ok = yamlUnescape(raw); !ok {
		value = raw
	}
	return value, raw, true
}

// yamlUnescape reads the backslash escapes of a double-quoted scalar's
// contents; ok is false when one is not YAML's.
func yamlUnescape(raw string) (string, bool) {
	if !strings.Contains(raw, "\\") {
		return raw, true
	}
	var sb strings.Builder
	for i := 0; i < len(raw); i++ {
		if raw[i] != '\\' {
			sb.WriteByte(raw[i])
			continue
		}
		if i+1 >= len(raw) {
			return "", false
		}
		i++
		if e, ok := yamlEscapes[raw[i]]; ok {
			sb.WriteString(e)
			continue
		}
		n := map[byte]int{'x': 2, 'u': 4, 'U': 8}[raw[i]]
		if n == 0 || i+n >= len(raw) {
			return "", false
		}
		u, err := strconv.ParseUint(raw[i+1:i+1+n], 16, 32)
		// Bounded before the conversion, so rune(u) is in range.
		if err != nil || u > utf8.MaxRune {
			return "", false
		}
		r := rune(u)
		if !utf8.ValidRune(r) {
			return "", false
		}
		sb.WriteRune(r)
		i += n
	}
	return sb.String(), true
}

// capBytes is s cut to at most maxBytes, at a rune boundary.
func capBytes(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	for maxBytes > 0 && !utf8.RuneStart(s[maxBytes]) {
		maxBytes--
	}
	return s[:maxBytes]
}
