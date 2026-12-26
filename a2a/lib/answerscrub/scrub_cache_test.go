package answerscrub

import (
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"unsafe"
)

var benchSink string

func cachedTriePtr(s *Seen) *valueTrie {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.trie
}

func TestSeenRedact_TrieCacheInvalidation(t *testing.T) {
	t.Parallel()

	var s Seen
	if got := s.Redact("plain text"); got != "plain text" {
		t.Fatalf("empty Redact = %q, want %q", got, "plain text")
	}
	if cachedTriePtr(&s) != nil {
		t.Fatal("empty Seen populated cached trie")
	}

	s.Add(synthSecretPlain)
	if cachedTriePtr(&s) != nil {
		t.Fatal("Add should leave cached trie nil until Redact")
	}
	if got := s.Redact("a " + synthSecretPlain + " b"); got != "a "+Redacted+" b" {
		t.Fatalf("Redact after Add = %q", got)
	}
	t1 := cachedTriePtr(&s)
	if t1 == nil {
		t.Fatal("Redact did not cache trie")
	}

	// Repeated Redact and non-mutating Adds keep the same trie pointer.
	// Call addLocked directly for the Redacted-containing string because
	// addPlain still tracks its base64 form.
	_ = s.Redact("no match here")
	s.Add(synthSecretPlain)
	s.Add(synthShortSecret)
	refusedGen := s.newGen()
	s.mu.Lock()
	s.addLocked("prefix-"+Redacted+"-suffix", true, refusedGen)
	s.mu.Unlock()
	if got := cachedTriePtr(&s); got != t1 {
		t.Fatal("non-mutating operations invalidated cached trie")
	}

	// Add invalidates the cache.
	s.Add(synthSecretPlain2)
	if cachedTriePtr(&s) != nil {
		t.Fatal("Add of new value did not invalidate cached trie")
	}
	if got := s.Redact(synthSecretPlain + " " + synthSecretPlain2); got != Redacted+" "+Redacted {
		t.Fatalf("Redact after second Add = %q", got)
	}
	t2 := cachedTriePtr(&s)
	if t2 == nil || t2 == t1 {
		t.Fatal("expected a rebuilt trie after second Add")
	}

	// AddShape invalidates the cache.
	s.AddShape(synthCardToken)
	if cachedTriePtr(&s) != nil {
		t.Fatal("AddShape did not invalidate cached trie")
	}
	if got := s.Redact("card " + synthCardToken); got != "card "+Redacted {
		t.Fatalf("Redact after AddShape = %q", got)
	}

	// addSpareLocked invalidates the cache.
	spareVal := "synthetic-spare-value-0005"
	spareGen := s.newGen()
	s.mu.Lock()
	s.addSpareLocked(spareVal, spareGen)
	s.mu.Unlock()
	if cachedTriePtr(&s) != nil {
		t.Fatal("addSpareLocked did not invalidate cached trie")
	}
	if got := s.Redact("spare " + spareVal); got != "spare "+Redacted {
		t.Fatalf("Redact after addSpareLocked = %q", got)
	}

	// Eviction via removeLocked invalidates the cache and stops redacting the evicted value.
	var evict Seen
	gen := evict.newGen()
	evict.mu.Lock()
	for i := range seenSecretResultEntries {
		evict.addLocked(fmt.Sprintf("synthetic-evict-%04d", i), true, gen)
	}
	evict.mu.Unlock()
	oldest := "synthetic-evict-0000"
	newest := fmt.Sprintf("synthetic-evict-%04d", seenSecretResultEntries)
	if got := evict.Redact(oldest); got != Redacted {
		t.Fatalf("Redact before eviction = %q", got)
	}
	if cachedTriePtr(&evict) == nil {
		t.Fatal("evict trie was not cached")
	}
	evict.mu.Lock()
	evict.addLocked(newest, true, gen)
	evict.mu.Unlock()
	if cachedTriePtr(&evict) != nil {
		t.Fatal("eviction did not invalidate cached trie")
	}
	if got := evict.Redact(oldest + " " + newest); got != oldest+" "+Redacted {
		t.Fatalf("Redact after eviction = %q, want %q", got, oldest+" "+Redacted)
	}
	beforeDirectRemove := cachedTriePtr(&evict)
	if beforeDirectRemove == nil {
		t.Fatal("evict trie was not re-cached after eviction")
	}
	evict.mu.Lock()
	removedMissing := evict.removeLocked(&evict.secret, true, func(e seenEntry) bool { return e.v == "nonexistent-value" })
	evict.mu.Unlock()
	if removedMissing || cachedTriePtr(&evict) != beforeDirectRemove {
		t.Fatal("non-matching removeLocked modified state or invalidated cached trie")
	}
	evict.mu.Lock()
	removedNewest := evict.removeLocked(&evict.secret, true, func(e seenEntry) bool { return e.v == newest })
	evict.mu.Unlock()
	if !removedNewest || cachedTriePtr(&evict) != nil {
		t.Fatalf("direct removeLocked: removed=%v trie=%p, want true and nil", removedNewest, cachedTriePtr(&evict))
	}
	if got := evict.Redact(newest); got != newest {
		t.Fatalf("Redact after direct removeLocked = %q, want %q", got, newest)
	}

	// Clear drops the cached trie, stops redacting, and keeps the set closed.
	s.Clear()
	if cachedTriePtr(&s) != nil {
		t.Fatal("Clear did not drop cached trie")
	}
	if got := s.Redact(synthSecretPlain); got != synthSecretPlain {
		t.Fatalf("Redact after Clear = %q, want %q", got, synthSecretPlain)
	}
	s.Add("synthetic-after-clear-0006")
	if cachedTriePtr(&s) != nil {
		t.Fatal("Add after Clear populated cached trie")
	}
}

func TestSeenRedact_ZeroMatchReturnsInput(t *testing.T) {
	t.Parallel()

	var s Seen
	s.Add(synthSecretPlain)
	s.AddShape(synthCardToken)
	in := strings.Repeat("ordinary-output-line ", 16)
	got := s.Redact(in)
	if got != in {
		t.Fatalf("Redact = %q, want %q", got, in)
	}
	if unsafe.StringData(got) != unsafe.StringData(in) {
		t.Fatal("zero-match Redact copied input string instead of returning it directly")
	}
}

func TestSeenRedact_ShrinksOversizedBuffer(t *testing.T) {
	t.Parallel()

	bigVal := "synthetic-large-" + strings.Repeat("z", redactShrinkCloneMinCap*redactShrinkCloneFactor)
	var s Seen
	s.Add(bigVal)

	gotExact := s.Redact(bigVal)
	if gotExact != Redacted {
		t.Fatalf("Redact(bigVal) = %q, want %q", gotExact, Redacted)
	}
	if unsafe.StringData(gotExact) != unsafe.StringData(Redacted) {
		t.Fatal("Redact collapsing to Redacted did not return the constant marker")
	}

	wantWrapped := "head " + Redacted + " tail"
	if gotWrapped := s.Redact("head " + bigVal + " tail"); gotWrapped != wantWrapped {
		t.Fatalf("Redact(wrapped bigVal) = %q, want %q", gotWrapped, wantWrapped)
	}

	var sb strings.Builder
	sb.Grow(redactShrinkCloneMinCap*redactShrinkCloneFactor + 1)
	sb.WriteString(wantWrapped)
	raw := sb.String()
	cloned := finishRedacted(raw, sb.Cap())
	if cloned != raw || unsafe.StringData(cloned) == unsafe.StringData(raw) {
		t.Fatal("finishRedacted did not detach oversized backing array")
	}
	kept := finishRedacted(raw, len(raw))
	if unsafe.StringData(kept) != unsafe.StringData(raw) {
		t.Fatal("finishRedacted cloned a tightly sized string")
	}
}

func TestSeenRedact_ConcurrentAddRedactAndClear(t *testing.T) {
	t.Parallel()

	var s Seen
	var done atomic.Bool
	var readers sync.WaitGroup
	for g := range 4 {
		readers.Add(1)
		go func(id int) {
			defer readers.Done()
			payload := fmt.Sprintf("worker-%d %s %s ok", id, synthSecretPlain, synthCardToken)
			for i := 0; !done.Load() || i < 8; i++ {
				_ = s.Redact(payload)
				_ = s.Redact("no-match-payload")
				_ = s.Values()
				_ = Scrub(payload, &s)
			}
		}(g)
	}

	var writers sync.WaitGroup
	for g := range 4 {
		writers.Add(1)
		go func(id int) {
			defer writers.Done()
			for i := range 32 {
				v := fmt.Sprintf("synthetic-concurrent-%d-%03d", id, i)
				if i%3 == 0 {
					s.Add(v)
				} else if i%3 == 1 {
					s.AddShape(v)
				} else {
					s.addEncoded(b64(v+"\n"), s.newGen())
				}
			}
		}(g)
	}
	s.Add(synthSecretPlain)
	s.AddShape(synthCardToken)
	writers.Wait()
	s.Clear()
	done.Store(true)
	readers.Wait()

	if cachedTriePtr(&s) != nil || s.Size() != 0 {
		t.Fatalf("after Clear: size=%d trie=%p, want 0 and nil", s.Size(), cachedTriePtr(&s))
	}
}

func TestScrub_NoMatchMatchesNilSeenOnGluedAuth(t *testing.T) {
	t.Parallel()

	var s Seen
	s.Add("synthetic-unmatched-value-9999")
	text := "curl password=synthetic-pw-1111Authorization: Bearer synthetic-bearer-token-2222"
	got := Scrub(text, &s)
	want := Scrub(text, nil)
	if got != want {
		t.Fatalf("Scrub(text, unmatched) = %q, want %q", got, want)
	}
}

func BenchmarkSeenRedact(b *testing.B) {
	var s Seen
	for i := range 64 {
		s.Add(fmt.Sprintf("synthetic-benchmark-value-%04d", i))
	}
	noMatch := strings.Repeat("pod web-0 is Ready in namespace default; ", 100)
	match := noMatch + "synthetic-benchmark-value-0032" + noMatch
	_ = s.Redact(noMatch)

	b.Run("NoMatch", func(b *testing.B) {
		b.ReportAllocs()
		for b.Loop() {
			benchSink = s.Redact(noMatch)
		}
	})
	b.Run("Match", func(b *testing.B) {
		b.ReportAllocs()
		for b.Loop() {
			benchSink = s.Redact(match)
		}
	})
}
