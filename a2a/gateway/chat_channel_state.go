package gateway

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// A channel's open state for the chats op's titles (#10221) lives in a key of
// its own in the session-state bucket, one per channel or space, apart from
// any thread's record: a thread's /new or its TTL reap deletes the record and
// never the channel's state, so a channel a newer turn saw private stays
// closed whichever of its threads outlive that turn's.
//
// Each placing turn in a channel the gateway can name (chatChannelOf: Slack
// channels and Google Chat spaces; a Teams or Discord channel is never open)
// writes its word, newest by the turn's send time winning (NoteChatChannel).
// The value holds the word and its time alone: no title, no name, no thread.
// The chats op reads the keys of the channels on its page (ChatChannels);
// no key, one that can't be read or decoded, reads closed. The keys sit
// outside "sessions.>", so no session scan, watch or reap sees them, and are
// reached through the grants the registry already uses (Get is a DIRECT.GET,
// Create, Update and Delete are publishes on $KV.session-state.>, the prune's
// listing is the filtered consumer the session scan opens). Nothing deletes a
// key but the age prune (PruneChatChannels), and deleting one only closes a
// channel until its next placing turn.
const (
	// chatChannelKeyPrefix starts every channel's key:
	// console.chat-channel.<backend>.<id>, the id being the channel or space
	// id chatChannelOf names (a Slack channel id, a Google Chat
	// "spaces/AAA") in unpadded base64url, so any id is one token of the
	// KV key charset and no two ids share a key.
	chatChannelKeyPrefix = "console.chat-channel."
	// chatChannelWriteAttempts bounds a word's conditional writes: each
	// conflict re-reads the key, and a stored word as new as this one ends
	// the write.
	chatChannelWriteAttempts = 5
	// chatChannelMaxAgeTTLs is how many SessionTTLs a channel's key outlives
	// its last placing turn before the age prune may delete it: past every
	// thread record of the channel that turn's time could matter to.
	chatChannelMaxAgeTTLs = 4
)

// chatChannelKeyBackends are the backends whose channels get a key: those
// whose channels the gateway can name (chatChannelOf).
var chatChannelKeyBackends = []string{slackBackend, gchatBackend}

// chatChannelWord is what a channel's key holds: whether the newest placing
// turn saw the channel open, and that turn's send time.
type chatChannelWord struct {
	Open bool      `json:"open"`
	At   time.Time `json:"at"`
}

// supersedes reports whether w replaces cur as a channel's word: a newer
// send time, or the same one saying private where cur says open, so a tie
// reads closed.
func (w chatChannelWord) supersedes(cur chatChannelWord) bool {
	return w.At.After(cur.At) || (w.At.Equal(cur.At) && cur.Open && !w.Open)
}

// chatChannelKey is the key of channel (backend:id, as chatChannelOf names
// it), or false for one no key is kept for.
func chatChannelKey(channel string) (string, bool) {
	backend, id, ok := strings.Cut(channel, ":")
	if !ok || id == "" {
		return "", false
	}
	for _, b := range chatChannelKeyBackends {
		if b == backend {
			return chatChannelKeyPrefix + backend + "." + base64.RawURLEncoding.EncodeToString([]byte(id)), true
		}
	}
	return "", false
}

// chatChannelMaxAge is how long a channel's key is kept past its word's time
// at a SessionTTL of ttl (the default's when unset).
func chatChannelMaxAge(ttl time.Duration) time.Duration {
	if ttl <= 0 {
		ttl = defaultSessionTTL
	}
	return chatChannelMaxAgeTTLs * ttl
}

// NoteChatChannel stores w as channel's word unless the stored one is as new
// (chatChannelWord.supersedes): Create when there is none, else Update at
// the revision read, re-reading on a conflict up to chatChannelWriteAttempts
// times. A stored value that doesn't decode is replaced. A channel no key is
// kept for is no write. An error leaves the stored word as it was.
func (r *Registry) NoteChatChannel(ctx context.Context, channel string, w chatChannelWord) error {
	key, ok := chatChannelKey(channel)
	if !ok {
		return nil
	}
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	err = noteChatChannelWord(ctx, kv, key, w)
	if err != nil && !w.Open {
		// A private word that couldn't be stored must not leave an older
		// open word standing: drop the key, so the channel reads closed
		// (no key) until a later turn stores its word. If the delete fails
		// too, the bucket is failing and reads of it fail closed as well.
		if derr := kv.Delete(ctx, key); derr != nil {
			return fmt.Errorf("%w; and the key could not be dropped: %v", err, derr)
		}
	}
	return err
}

// noteChatChannelWord stores w at key newest-wins, at the read revision.
func noteChatChannelWord(ctx context.Context, kv jetstream.KeyValue, key string, w chatChannelWord) error {
	data, err := json.Marshal(w)
	if err != nil {
		return err
	}
	for range chatChannelWriteAttempts {
		entry, err := kv.Get(ctx, key)
		switch {
		case errors.Is(err, jetstream.ErrKeyNotFound):
			_, err = kv.Create(ctx, key, data)
		case err != nil:
			return fmt.Errorf("channel state %s: %w", key, err)
		default:
			var cur chatChannelWord
			if json.Unmarshal(entry.Value(), &cur) == nil && !w.supersedes(cur) {
				return nil
			}
			_, err = kv.Update(ctx, key, data, entry.Revision())
		}
		if err == nil {
			return nil
		}
		if !isRevisionConflict(err) {
			return fmt.Errorf("channel state %s: %w", key, err)
		}
	}
	return fmt.Errorf("channel state %s: still conflicting after %d attempts", key, chatChannelWriteAttempts)
}

// ChatChannels reads the words of channels. A channel with no key, or whose
// key can't be read or doesn't decode, has no entry and reads closed; errs
// names each failed read.
func (r *Registry) ChatChannels(ctx context.Context, channels []string) (words map[string]chatChannelWord, errs []error) {
	words = map[string]chatChannelWord{}
	if len(channels) == 0 {
		return words, nil
	}
	kv, err := r.kv(ctx)
	if err != nil {
		return words, []error{err}
	}
	for _, ch := range channels {
		key, ok := chatChannelKey(ch)
		if !ok {
			continue
		}
		if _, seen := words[ch]; seen {
			continue
		}
		entry, err := kv.Get(ctx, key)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			continue
		}
		if err != nil {
			errs = append(errs, fmt.Errorf("channel state %s: %w", key, err))
			continue
		}
		var w chatChannelWord
		if err := json.Unmarshal(entry.Value(), &w); err != nil {
			errs = append(errs, fmt.Errorf("channel state %s: %w", key, err))
			continue
		}
		words[ch] = w
	}
	return words, errs
}

// PruneChatChannels deletes backend's channel keys whose word is older than
// maxAge at now, each at the revision read, so a word written meanwhile
// stays. A key that doesn't decode is left: it reads closed anyway.
func (r *Registry) PruneChatChannels(ctx context.Context, backend string, now time.Time, maxAge time.Duration) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	keys, err := listKeysDrained(ctx, func(lctx context.Context) (jetstream.KeyLister, error) {
		return kv.ListKeysFiltered(lctx, chatChannelKeyPrefix+backend+".*")
	})
	if err != nil {
		return err
	}
	cutoff := now.Add(-maxAge)
	for _, key := range keys {
		entry, err := kv.Get(ctx, key)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			continue
		}
		if err != nil {
			return fmt.Errorf("channel state %s: %w", key, err)
		}
		var w chatChannelWord
		if json.Unmarshal(entry.Value(), &w) != nil || !w.At.Before(cutoff) {
			continue
		}
		if err := kv.Delete(ctx, key, jetstream.LastRevision(entry.Revision())); err != nil && !errors.Is(err, jetstream.ErrKeyNotFound) && !isRevisionConflict(err) {
			return fmt.Errorf("channel state %s: %w", key, err)
		}
	}
	return nil
}

// noteChatChannel stores a placing turn's word on the channel the
// conversation key names. A failure is logged and the turn goes on: the
// channel keeps its stored word until the next placing turn.
func (g *Gateway) noteChatChannel(ctx context.Context, key string, w chatChannelWord) {
	ch := chatChannelOf(key)
	if ch == "" {
		return
	}
	if err := g.reg.NoteChatChannel(ctx, ch, w); err != nil {
		g.log.Warn("console chats: the channel's open state was not stored; a private word drops the key, so the channel reads closed", "conversation", key, "err", err)
	}
}
