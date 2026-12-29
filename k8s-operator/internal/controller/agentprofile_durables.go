package controller

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The profiles' shared durables on PROFILE_SUBMITS (#3660, "Admission and
// holding"; contract on #3655): one per (profile, tier, kind), created and
// owned by the operator, read only by the dispatcher. The stream is the
// profiles' own so that the operator is the only principal that can make or
// edit a consumer on it (a2aProfileSubmitStream). This is lib.EnsureHeldConsumer's
// contract restated here, because this module can't import that one: a
// durable made here must pass SubscribeHeld's checks on the stored config
// (the held-durable fixture test holds that). SubscribeHeld's intake check
// still takes the .in class on this tree; the dispatcher's PR moves it to
// the submit shape these durables filter on.
const (
	// heldMarkerKey/Value are lib's: the metadata SubscribeHeld requires,
	// so the dispatcher binds only a durable made for held delivery, and
	// the mark this operator deletes by, so it never removes a consumer it
	// didn't make.
	a2aHeldMarkerKey   = "kube-agents.held-delivery"
	a2aHeldMarkerValue = "v1"

	// a2aHeldAckWait is lib.DefaultHeldAckWait: the redelivery window the
	// dispatcher's in-progress acks keep open. Fixed once a durable exists;
	// changing it means re-creating the durable (see ensureDurable).
	a2aHeldAckWait = 2 * time.Minute
)

// profileDurableOf parses a durable name as profile-<name>-<tier>-<kind>
// for one profile: allowedTiers holds no hyphen, so the split is unambiguous
// (profile a with tier b-c and profile a-b with tier c can't both exist).
func profileDurableOf(profile, name string) bool {
	rest, ok := strings.CutPrefix(name, "profile-"+profile+"-")
	if !ok {
		return false
	}
	tier, kind, ok := strings.Cut(rest, "-")
	return ok && allowedTierNameRE.MatchString(tier) && slices.Contains(a2aSubmitKinds, kind)
}

// profileDurable is one durable as the operator wants it.
type profileDurable struct {
	name          string
	filter        string
	maxAckPending int
	// existed is a durable the operator has made before: its tier is in the
	// profile's status.durableTiers. A lookup that can't find one is
	// re-checked before it is re-created (durableRecheck); a tier new to
	// the profile gets its durable at once.
	existed bool
}

// durableRecreateDelay is how long a durable that existed must stay "not
// found" before the operator re-creates it: two passes, a bus retry apart
// (agentProfileBusRetry). A re-created durable starts from the stream's
// first message with a fresh ack floor, and a lookup can answer "not found"
// for a durable that exists while a new stream leader hasn't received its
// assignment yet, as after the one-to-three bus migration raises the
// stream's replicas (#6174, #6283). The dispatcher acks a replay of a
// settled submit (its lease tombstone), so a re-create costs a re-offer,
// not a re-run, but a durable that is only late doesn't need one.
const durableRecreateDelay = 30 * time.Second

// errDurableAwaitingRecheck is a durable that existed, now not found, not
// yet re-created: the reconcile retries on the bus retry and re-creates it
// once it is still missing durableRecreateDelay later.
var errDurableAwaitingRecheck = errors.New("it existed before and a lookup can't find it now; the operator looks again before re-creating it (a new stream leader may not have its assignment yet)")

// durableRecheck remembers when each durable that existed was first found
// missing. In memory: an operator restart starts the wait over, which only
// delays a re-create.
type durableRecheck struct {
	mu           sync.Mutex
	firstMissing map[string]time.Time
	now          func() time.Time
}

func newDurableRecheck() *durableRecheck {
	return &durableRecheck{firstMissing: map[string]time.Time{}, now: time.Now}
}

// due reports whether name, found missing now, has been missing for
// durableRecreateDelay; the first miss starts the wait.
func (g *durableRecheck) due(name string) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	now := g.now()
	first, ok := g.firstMissing[name]
	if !ok {
		g.firstMissing[name] = now
		return false
	}
	return now.Sub(first) >= durableRecreateDelay
}

// clear forgets name's miss: it was found, or made.
func (g *durableRecheck) clear(name string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	delete(g.firstMissing, name)
}

// profileDurableFilter is lib.ProfileDurableFilter.
func profileDurableFilter(profile, tier, kind string) string {
	return fmt.Sprintf("%s%s.%s.%s.*", a2aProfileSubmitPrefix, profile, tier, kind)
}

// desiredProfileDurables are the durables a profile with a rendered identity
// has: one per (allowed tier, kind), each capped at the profile's
// concurrency. The child durable has the same cap as the top one but its
// own, so children never queue behind their parents' kind.
func desiredProfileDurables(p *agentv1alpha1.AgentProfile) []profileDurable {
	var out []profileDurable
	for _, tier := range p.AllowedTierList() {
		for _, kind := range a2aSubmitKinds {
			out = append(out, profileDurable{
				name:          profileDurableName(p.Name, tier, kind),
				filter:        profileDurableFilter(p.Name, tier, kind),
				maxAckPending: int(p.Spec.Concurrency),
				existed:       slices.Contains(p.Status.DurableTiers, tier),
			})
		}
	}
	return out
}

// profileDurableNamesFor are the durable names a profile could have at
// tiers: one per (tier, kind). The operator finds a profile's durables by
// name, never by listing the stream: its bus identity holds only the
// consumer create, info and delete verbs on PROFILE_SUBMITS
// (a2aOperatorIdentity), and a list would need the stream's info and the
// consumer-names verb besides. A name allowedTiers couldn't list is skipped.
func profileDurableNamesFor(profile string, tiers []string) []string {
	var out []string
	seen := map[string]bool{}
	for _, tier := range tiers {
		if !allowedTierNameRE.MatchString(tier) || seen[tier] {
			continue
		}
		seen[tier] = true
		for _, kind := range a2aSubmitKinds {
			out = append(out, profileDurableName(profile, tier, kind))
		}
	}
	return out
}

// ensureDurable creates the durable, or updates an existing one's
// MaxAckPending, as lib.EnsureHeldConsumer does: only a durable known not to
// exist is created, and an existing one's filter and AckWait are never moved
// under a bound dispatcher, which checked the filter and took its heartbeat
// pace from AckWait when it bound. A consumer under the name that doesn't
// carry the held marker isn't this operator's, and is refused.
func ensureDurable(ctx context.Context, js jetstream.JetStream, d profileDurable) error {
	return ensureDurableGated(ctx, js, d, nil)
}

// ensureDurableGated is ensureDurable with gate deciding when a durable
// that existed, now not found, is re-created (durableRecheck). A nil gate
// creates it at once.
func ensureDurableGated(ctx context.Context, js jetstream.JetStream, d profileDurable, gate *durableRecheck) error {
	existing, err := js.Consumer(ctx, a2aProfileSubmitStream, d.name)
	switch {
	case errors.Is(err, jetstream.ErrConsumerNotFound):
		if d.existed && gate != nil && !gate.due(d.name) {
			return fmt.Errorf("durable %s: %w", d.name, errDurableAwaitingRecheck)
		}
	case err != nil:
		return fmt.Errorf("durable %s: look it up: %w", d.name, err)
	default:
		old := existing.CachedInfo().Config
		switch {
		case old.Metadata[a2aHeldMarkerKey] != a2aHeldMarkerValue:
			return fmt.Errorf("a consumer named %s exists on %s without the held-delivery mark; the operator doesn't adopt it", d.name, a2aProfileSubmitStream)
		case old.FilterSubject != d.filter || len(old.FilterSubjects) > 0:
			return fmt.Errorf("durable %s filters %q; refusing to move it to %q under a bound dispatcher (re-create it)", d.name, old.FilterSubject, d.filter)
		case old.AckWait != a2aHeldAckWait:
			return fmt.Errorf("durable %s has AckWait %v; refusing to change it to %v under a bound dispatcher (re-create it)", d.name, old.AckWait, a2aHeldAckWait)
		case heldConfigTampered(old) != "":
			// The mark is a public constant, so it proves nothing on its
			// own: anything this operator would have left at its default
			// and that is set says someone else made the consumer.
			return fmt.Errorf("a consumer named %s exists on %s that %s, which the operator never sets; it doesn't adopt it", d.name, a2aProfileSubmitStream, heldConfigTampered(old))
		case old.MaxAckPending == d.maxAckPending:
			if gate != nil {
				gate.clear(d.name)
			}
			return nil
		}
	}
	_, err = js.CreateOrUpdateConsumer(ctx, a2aProfileSubmitStream, jetstream.ConsumerConfig{
		Durable:       d.name,
		FilterSubject: d.filter,
		AckPolicy:     jetstream.AckExplicitPolicy,
		MaxAckPending: d.maxAckPending,
		AckWait:       a2aHeldAckWait,
		Metadata:      map[string]string{a2aHeldMarkerKey: a2aHeldMarkerValue},
	})
	if errors.Is(err, jetstream.ErrMaximumConsumersLimit) {
		return fmt.Errorf("durable %s: %s has no consumer slot left for it (%w); it holds %d durables, two per allowed tier for each of %d profiles", d.name, a2aProfileSubmitStream, err, a2aProfileDurablesAllowed, a2aProfileDurablesAllowed/4)
	}
	if err != nil {
		return fmt.Errorf("durable %s: %w", d.name, err)
	}
	if gate != nil {
		gate.clear(d.name)
	}
	return nil
}

// heldConfigTampered is lib's check of the same name: the first setting the
// operator leaves at its default that a stored consumer has changed, or "".
// The dispatcher refuses to bind such a durable, and the operator refuses to
// adopt one. lib.heldConfigTampered holds the list, and
// tests/test_held_config_tampered_parity.py keeps both function declarations
// (signature through closing brace) byte-identical.
func heldConfigTampered(cc jetstream.ConsumerConfig) string {
	switch {
	case cc.DeliverSubject != "":
		return "pushes to " + cc.DeliverSubject
	case cc.HeadersOnly:
		return "delivers headers only"
	case cc.InactiveThreshold != 0:
		return "is deleted after " + cc.InactiveThreshold.String() + " inactive"
	case cc.MaxDeliver > 0:
		return fmt.Sprintf("stops redelivering after %d deliveries", cc.MaxDeliver)
	case cc.DeliverPolicy != jetstream.DeliverAllPolicy:
		return "does not start at the first submission"
	case cc.ReplayPolicy != jetstream.ReplayInstantPolicy:
		return "replays at the original rate"
	case len(cc.BackOff) > 0:
		return "backs off redeliveries"
	case cc.RateLimit != 0:
		return "is rate limited"
	case cc.PauseUntil != nil && !cc.PauseUntil.IsZero():
		return "is paused until " + cc.PauseUntil.String()
	case cc.PriorityPolicy != jetstream.PriorityPolicyNone || len(cc.PriorityGroups) > 0:
		return "pins or overflows deliveries to a priority group"
	case cc.MaxRequestBatch != 0 || cc.MaxRequestExpires != 0 || cc.MaxRequestMaxBytes != 0:
		return "limits pull requests"
	case cc.MemoryStorage:
		return "keeps its state in memory, lost on a server restart"
	}
	return ""
}

// deleteDurable deletes the named durable if it exists and carries the held
// marker. Deleting it drops whatever submissions it held unacknowledged; a
// profile or tier that goes away takes its queue with it.
func deleteDurable(ctx context.Context, js jetstream.JetStream, name string) error {
	existing, err := js.Consumer(ctx, a2aProfileSubmitStream, name)
	switch {
	case errors.Is(err, jetstream.ErrConsumerNotFound):
		return nil
	case err != nil:
		return fmt.Errorf("durable %s: look it up: %w", name, err)
	}
	if existing.CachedInfo().Config.Metadata[a2aHeldMarkerKey] != a2aHeldMarkerValue {
		return nil
	}
	if err := js.DeleteConsumer(ctx, a2aProfileSubmitStream, name); err != nil && !errors.Is(err, jetstream.ErrConsumerNotFound) {
		return fmt.Errorf("deleting durable %s: %w", name, err)
	}
	return nil
}

// SyncDurables makes the profile's durables on the bus exactly want: each
// one created or its cap updated, and the profile's durable at every tier in
// probe that want doesn't name deleted if this operator made it. want empty
// deletes them all. probe is every tier the profile could have a durable at
// (durableProbeTiers): the operator finds durables by name, not by listing.
func (n *natsCardPublisher) SyncDurables(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profile string, want []profileDurable, probe []string) error {
	nc, err := n.conn(agent)
	if err != nil {
		return err
	}
	js, err := jetstream.New(nc)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, cardBusTimeout)
	defer cancel()
	return syncDurablesGated(ctx, js, profile, want, probe, n.recheck)
}

// syncDurables is SyncDurables on a JetStream handle, re-creating a missing
// durable at once.
func syncDurables(ctx context.Context, js jetstream.JetStream, profile string, want []profileDurable, probe []string) error {
	return syncDurablesGated(ctx, js, profile, want, probe, nil)
}

// syncDurablesGated is syncDurables with gate holding back the re-create of
// a durable that existed (ensureDurableGated).
func syncDurablesGated(ctx context.Context, js jetstream.JetStream, profile string, want []profileDurable, probe []string, gate *durableRecheck) error {
	keep := map[string]bool{}
	for _, d := range want {
		keep[d.name] = true
	}
	// Dropped names first: on a stream with no spare consumer slot, a tier
	// swap needs the old tier's slots before the new tier's durables fit.
	for _, name := range profileDurableNamesFor(profile, probe) {
		if keep[name] {
			continue
		}
		if err := deleteDurable(ctx, js, name); err != nil {
			return err
		}
		// A dropped durable's wait goes with it: a tier added back later
		// starts a new one rather than finding an old miss already due.
		if gate != nil {
			gate.clear(name)
		}
	}
	// Every wanted durable is tried: one held back for a re-check doesn't
	// keep the rest from being made or updated.
	var held error
	for _, d := range want {
		err := ensureDurableGated(ctx, js, d, gate)
		switch {
		case errors.Is(err, errDurableAwaitingRecheck):
			held = err
		case err != nil:
			return err
		}
	}
	return held
}

// maxDurableTiers is status.durableTiers' MaxItems. Draining tiers have no
// cap of their own (every owned tier still inside the drain window drains),
// so the record is bounded here rather than left for the API server to
// refuse, which would fail every status write for the profile.
const maxDurableTiers = 32

// durableTiersOf is the status.durableTiers record for v: the renderable
// tiers, then the draining ones by name, at most maxDurableTiers, sorted. A
// draining tier past the cap counts as new, re-created on its first miss.
func durableTiersOf(v tierVerdict) []string {
	tiers := append([]string(nil), v.renderable...)
	for _, tier := range v.drainingTiers() {
		if len(tiers) >= maxDurableTiers {
			break
		}
		if !slices.Contains(tiers, tier) {
			tiers = append(tiers, tier)
		}
	}
	if len(tiers) > maxDurableTiers {
		tiers = tiers[:maxDurableTiers]
	}
	slices.Sort(tiers)
	return slices.Compact(tiers)
}
