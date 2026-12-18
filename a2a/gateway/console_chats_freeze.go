package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// The chats op's direct aggregate (consoleChatsAt) is frozen once per UTC
// hour per backend (#10221). The first read of the hour computes it and
// stores it in the session-state bucket under its own key, with KV Create so
// the first writer wins; every later read that hour, on any replica and after
// any restart, serves the stored value. A direct record deleted mid-hour (a
// /new, the idle reap) or one that becomes known direct mid-hour (a turn
// marking a group DM) changes nothing until the hour turns.
//
// The keys sit outside "sessions.>", so no session scan, watch or reap sees
// them (sessionRecordKeys), and are reached through the grants the registry
// already uses: Get is a DIRECT.GET, Create and Delete are publishes on
// $KV.session-state.>, and the prune's key listing is the same filtered
// consumer the session scan opens. The bucket has no per-message TTL (the
// provision Job's `kv add session-state` sets no marker TTL, so the server
// refuses a Nats-TTL header), so the hour's winning writer deletes the
// backend's keys older than the previous hour instead: after a successful prune
// at most two exist per backend, the previous hour's kept for a replica whose clock is a little
// behind. The hourly session-state compact then purges the delete markers.
const (
	// directChatsFreezePrefix starts every frozen aggregate's key:
	// console.chats-direct.<backend>.<YYYYMMDDHH>. A backend name is
	// lower-case letters (chatKeyBackends), within the KV key charset.
	directChatsFreezePrefix = "console.chats-direct."
	// directChatsFreezeHourLayout is the UTC hour a key names.
	directChatsFreezeHourLayout = "2006010215"
)

// frozenDirectChats is a backend's direct aggregate as stored for an hour:
// the row's Count and LastActivity. Latest is the zero time when no counted
// record had activity before the hour.
type frozenDirectChats struct {
	Count  int       `json:"count"`
	Latest time.Time `json:"latest"`
}

// directChatsFreezeKey is backend's key for the UTC hour hour starts.
func directChatsFreezeKey(backend string, hour time.Time) string {
	return directChatsFreezePrefix + backend + "." + hour.UTC().Format(directChatsFreezeHourLayout)
}

// FreezeDirectChats is backend's direct aggregate for the UTC hour hour
// starts: the stored value when one exists, else live, stored with KV Create
// so the first of any racing readers wins and the rest read its value back.
// created says this call stored it. Any read or write failure, and a stored
// value that doesn't decode, is an error, never live.
func (r *Registry) FreezeDirectChats(ctx context.Context, backend string, hour time.Time, live frozenDirectChats) (v frozenDirectChats, created bool, err error) {
	kv, err := r.kv(ctx)
	if err != nil {
		return frozenDirectChats{}, false, err
	}
	key := directChatsFreezeKey(backend, hour)
	v, found, err := readFrozenDirectChats(ctx, kv, key)
	if err != nil || found {
		return v, false, err
	}
	data, err := json.Marshal(live)
	if err != nil {
		return frozenDirectChats{}, false, err
	}
	if _, err := kv.Create(ctx, key, data); err == nil {
		return live, true, nil
	} else if !errors.Is(err, jetstream.ErrKeyExists) {
		return frozenDirectChats{}, false, fmt.Errorf("frozen aggregate %s: %w", key, err)
	}
	// Another reader stored the hour's value first. A replica that answered
	// the first Get absent may still be behind that write: wait for it.
	for attempt := 1; ; attempt++ {
		v, found, err := readFrozenDirectChats(ctx, kv, key)
		if err != nil || found {
			return v, false, err
		}
		if attempt >= recordReadAttempts {
			return frozenDirectChats{}, false, fmt.Errorf("frozen aggregate %s: stored by another reader and not read back", key)
		}
		select {
		case <-ctx.Done():
			return frozenDirectChats{}, false, ctx.Err()
		case <-time.After(time.Duration(attempt) * recordReadPause):
		}
	}
}

func readFrozenDirectChats(ctx context.Context, kv jetstream.KeyValue, key string) (frozenDirectChats, bool, error) {
	entry, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return frozenDirectChats{}, false, nil
	}
	if err != nil {
		return frozenDirectChats{}, false, fmt.Errorf("frozen aggregate %s: %w", key, err)
	}
	var v frozenDirectChats
	if err := json.Unmarshal(entry.Value(), &v); err != nil {
		return frozenDirectChats{}, false, fmt.Errorf("frozen aggregate %s: %w", key, err)
	}
	return v, true, nil
}

// PruneDirectChats deletes backend's frozen aggregates for hours before the
// one before hour, so the current and previous hours' are all that stay.
func (r *Registry) PruneDirectChats(ctx context.Context, backend string, hour time.Time) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	prefix := directChatsFreezePrefix + backend + "."
	keys, err := listKeysDrained(ctx, func(lctx context.Context) (jetstream.KeyLister, error) {
		return kv.ListKeysFiltered(lctx, prefix+"*")
	})
	if err != nil {
		return err
	}
	keep := hour.UTC().Add(-time.Hour)
	for _, key := range keys {
		at, err := time.Parse(directChatsFreezeHourLayout, strings.TrimPrefix(key, prefix))
		if err != nil || !at.Before(keep) {
			continue
		}
		if err := kv.Delete(ctx, key); err != nil && !errors.Is(err, jetstream.ErrKeyNotFound) {
			return fmt.Errorf("frozen aggregate %s: %w", key, err)
		}
	}
	return nil
}

// kvDirectChatsFreezer is the chats op's consoleChatsSource over the
// registry's bucket: the frozen direct aggregates and the channels' own
// keys. A failure is logged here; the caller omits the backend's row, or
// reads the channel closed.
//
// The hour's winning writer of a backend's aggregate also runs that
// backend's channel key age prune (PruneChatChannels), deleting keys whose
// word is older than channelMaxAge (chatChannelMaxAge of the SessionTTL;
// zero is the default TTL's): at most one listing per backend per hour,
// install-wide, on a path that already lists the bucket. A channel whose
// key is pruned reads closed until its next placing turn.
type kvDirectChatsFreezer struct {
	reg           *Registry
	log           *slog.Logger
	channelMaxAge time.Duration
}

// chatsStore is the chats op's source over this gateway's registry.
func (g *Gateway) chatsStore() kvDirectChatsFreezer {
	return kvDirectChatsFreezer{reg: g.reg, log: g.log, channelMaxAge: chatChannelMaxAge(g.cfg.SessionTTL)}
}

func (f kvDirectChatsFreezer) FreezeDirectChats(ctx context.Context, backend string, hour time.Time, live frozenDirectChats) (frozenDirectChats, error) {
	v, created, err := f.reg.FreezeDirectChats(ctx, backend, hour, live)
	if err != nil {
		f.log.Warn("console chats: the hour's direct aggregate could not be read or stored; its row is omitted", "backend", backend, "hour", hour.UTC().Format(directChatsFreezeHourLayout), "err", err)
		return frozenDirectChats{}, err
	}
	if created {
		if err := f.reg.PruneDirectChats(ctx, backend, hour); err != nil {
			f.log.Warn("console chats: older direct aggregates not deleted; the next hour's write retries", "backend", backend, "err", err)
		}
		f.pruneChatChannels(ctx, backend, hour)
	}
	return v, nil
}

// pruneChatChannels runs backend's channel key age prune at hour, for the
// backends that keep channel keys.
func (f kvDirectChatsFreezer) pruneChatChannels(ctx context.Context, backend string, hour time.Time) {
	if !slices.Contains(chatChannelKeyBackends, backend) {
		return
	}
	maxAge := f.channelMaxAge
	if maxAge <= 0 {
		maxAge = chatChannelMaxAge(0)
	}
	if err := f.reg.PruneChatChannels(ctx, backend, hour, maxAge); err != nil {
		f.log.Warn("console chats: old channel states not deleted; the next hour's write retries", "backend", backend, "err", err)
	}
}

// ChatChannels reads channels' open states; a failed read is logged and
// that channel reads closed.
func (f kvDirectChatsFreezer) ChatChannels(ctx context.Context, channels []string) map[string]chatChannelWord {
	words, errs := f.reg.ChatChannels(ctx, channels)
	for _, err := range errs {
		f.log.Warn("console chats: a channel's open state could not be read; its threads are listed untitled", "err", err)
	}
	return words
}
