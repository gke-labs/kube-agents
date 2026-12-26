package capability

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// Bucket is the KV bucket the provision Job creates (`nats kv add cap
// --history=1`). It was reserved for this and has been empty since.
const Bucket = "cap"

// Stream and SubjectPrefix are how the bucket is actually spelled on the wire.
// A KV key does not live at its bare name: bucket `cap` is stream `KV_cap` on
// `$KV.cap.>`. Every permission and every denial test has to be written in this
// space — written against the bare key names they match no subject any KV
// operation touches, so they grant and deny nothing, and a denial test written
// that way passes on a server where no `$KV` permission is configured at all.
const (
	Stream        = "KV_" + Bucket
	SubjectPrefix = "$KV." + Bucket + "."

	// storeGetTimeout bounds one GetRevision call, matching JetStream's
	// default timeout when ctx has no deadline; storeGetAttemptTimeout
	// bounds each attempt inside it so a reply lost across a reconnect is
	// retried before the ask's own timeout expires.
	storeGetTimeout        = DefaultTimeout
	storeGetAttemptTimeout = time.Second
)

// Subject is the wire subject a key lives at.
func Subject(key string) string { return SubjectPrefix + key }

// JetStream API subjects the verifier needs, and the only ones. A get by
// revision is stream.GetMsg, which rides DIRECT.GET on a direct-enabled stream
// and STREAM.MSG.GET otherwise; binding the bucket reads STREAM.INFO.
//
// Deliberately absent: subscribe on `$KV.cap.>`. 09 §4 names that subject
// alongside the API ones, and it is right to name it — as something no broker
// may hold. The verifier does not need it either: it resolves on demand and
// never watches, and a subscribe there would give the one component that can
// read every capability a live feed of every capability being minted.
var VerifierAPISubjects = []string{
	"$JS.API.STREAM.INFO." + Stream,
	"$JS.API.DIRECT.GET." + Stream,
	"$JS.API.STREAM.MSG.GET." + Stream,
}

// MintedHeaders is every header Minter.Write stores on an entry: the
// expected-last-sequence-per-subject that makes the write a create. The read
// side accepts an entry carrying these and nothing else of its own, so a
// header added to Write must be added here, and TestAMintedEntryPassesTheGuard
// fails until it is.
var MintedHeaders = []string{jetstream.ExpectedLastSubjSeqHeader}

// ErrBucketDrifted is what a store wrapped by the verifier's config check
// returns while the bucket's config has lost a provisioned setting: every read
// is refused until the setting is back (cmd/verifier capbucket.go).
var ErrBucketDrifted = errors.New("capability: the bucket's config is not the provisioned one")

// kvOperationHeader marks a KV delete or purge (the library's KV-Operation).
const kvOperationHeader = "KV-Operation"

// ErrNotMinted is what the store returns for a message in the bucket that
// Minter.Write did not write: one the server copied in from another stream
// (a source, which stamps Nats-Stream-Source) or republished into the
// bucket's subjects (which stamps Nats-Stream, Nats-Subject, Nats-Sequence and
// Nats-Last-Sequence), or one carrying any header of a publisher's own. The
// bucket's own config is checked separately; this check is per read, so it
// holds between those checks and for a republish set on another stream.
var ErrNotMinted = errors.New("capability: the entry was not written by a minter")

// checkMinted refuses m unless its headers are a minted entry's. A direct get
// answers with the stream, subject, sequence and time stamp added as headers,
// one value each; a message that already carried any of them (a republish)
// answers with two, and a plain stream get returns only what was stored.
// Header names are compared exactly: the server writes its own canonically,
// and any other spelling is a publisher's and refused.
func checkMinted(m *jetstream.RawStreamMsg, key string, revision uint64) error {
	for name, vals := range m.Header {
		ok := len(vals) == 1
		switch name {
		case jetstream.StreamHeader:
			ok = ok && vals[0] == Stream
		case jetstream.SubjectHeader:
			ok = ok && vals[0] == Subject(key)
		case jetstream.SequenceHeader:
			ok = ok && vals[0] == strconv.FormatUint(revision, 10)
		case jetstream.TimeStampHeaer:
		default:
			ok = ok && slices.Contains(MintedHeaders, name)
		}
		if !ok {
			return fmt.Errorf("%w: header %q", ErrNotMinted, name)
		}
	}
	return nil
}

// streamStore is the verifier's read side. It reads the bucket as a stream,
// not through jetstream.KeyValue, because a KV entry exposes no headers and
// checkMinted needs them. The grants are the same: STREAM.INFO to bind, and
// DIRECT.GET or STREAM.MSG.GET to read by sequence.
type streamStore struct {
	stream jetstream.Stream
	nc     *nats.Conn
}

// errStoreConnDropped marks a GetRevision attempt aborted because the
// underlying NATS connection dropped or reconnected while the request was in
// flight.
var errStoreConnDropped = errors.New("capability store connection dropped mid-request")

// NewStore binds the bucket for reading. Only the verification service calls
// this; a broker that did would be refused by the server at the first get.
func NewStore(ctx context.Context, js jetstream.JetStream) (Store, error) {
	st, err := js.Stream(ctx, Stream)
	if err != nil {
		return nil, fmt.Errorf("bind %s bucket: %w", Bucket, err)
	}
	return streamStore{stream: st, nc: js.Conn()}, nil
}

func (s streamStore) GetRevision(ctx context.Context, key string, revision uint64) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, storeGetTimeout)
	defer cancel()
	backoff := reachBackoffInitial
	for {
		m, err := s.getRevisionAttempt(ctx, revision)
		switch {
		case err == nil:
			// The sequence is the revision; the subject must be the key's,
			// so a pin that resolves to some other key's write is not found
			// rather than returned. A delete or purge marker is not an entry.
			if m.Subject != Subject(key) || m.Header.Get(kvOperationHeader) != "" {
				return nil, ErrNotFound
			}
			if err := checkMinted(m, key, revision); err != nil {
				return nil, err
			}
			return m.Data, nil
		case errors.Is(err, jetstream.ErrMsgNotFound):
			return nil, ErrNotFound
		case !isTransientStoreErr(err) || (s.nc != nil && s.nc.IsClosed()) || ctx.Err() != nil:
			return nil, err
		}
		select {
		case <-ctx.Done():
			return nil, err
		case <-time.After(backoff):
		}
		backoff = min(backoff*2, reachBackoffMax)
	}
}

func (s streamStore) getRevisionAttempt(ctx context.Context, revision uint64) (*jetstream.RawStreamMsg, error) {
	if s.nc != nil && s.nc.IsClosed() {
		return nil, nats.ErrConnectionClosed
	}
	if s.nc != nil && !s.nc.IsConnected() {
		tick := time.NewTicker(askConnPoll)
		defer tick.Stop()
		for !s.nc.IsConnected() {
			if s.nc.IsClosed() {
				return nil, nats.ErrConnectionClosed
			}
			select {
			case <-ctx.Done():
				return nil, errStoreConnDropped
			case <-tick.C:
			}
		}
	}
	attemptCtx, cancelAttempt := context.WithTimeout(ctx, storeGetAttemptTimeout)
	defer cancelAttempt()
	stopWatch, dropped := watchConnDrop(attemptCtx, s.nc, cancelAttempt)
	defer stopWatch()
	m, err := s.stream.GetMsg(attemptCtx, revision)
	if err != nil && dropped.Load() {
		if s.nc != nil && s.nc.IsClosed() {
			return nil, nats.ErrConnectionClosed
		}
		return nil, errStoreConnDropped
	}
	return m, err
}

// watchConnDrop polls nc at askConnPoll while ctx is live and calls cancel as
// soon as nc disconnects or its reconnect counter advances.
func watchConnDrop(ctx context.Context, nc *nats.Conn, cancel context.CancelFunc) (func(), *atomic.Bool) {
	var dropped atomic.Bool
	if nc == nil {
		return cancel, &dropped
	}
	reconnects := nc.Stats().Reconnects
	watched := make(chan struct{})
	go func() {
		defer close(watched)
		tick := time.NewTicker(askConnPoll)
		defer tick.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-tick.C:
				if !nc.IsConnected() || nc.Stats().Reconnects != reconnects {
					dropped.Store(true)
					cancel()
					return
				}
			}
		}
	}()
	return func() {
		cancel()
		<-watched
	}, &dropped
}

func isTransientStoreErr(err error) bool {
	if errors.Is(err, nats.ErrConnectionClosed) {
		return false
	}
	return errors.Is(err, errStoreConnDropped) ||
		errors.Is(err, nats.ErrDisconnected) ||
		errors.Is(err, nats.ErrConnectionReconnecting) ||
		errors.Is(err, nats.ErrTimeout) ||
		errors.Is(err, nats.ErrNoResponders) ||
		errors.Is(err, context.DeadlineExceeded)
}

// Minter is the write side, and it is deliberately not a jetstream.KeyValue.
//
// A KV put is a core publish to the key's own subject with an expected-last-
// sequence header; the revision comes back on the publish ack. Binding the
// bucket the library way would additionally require `$JS.API.STREAM.INFO.KV_cap`,
// which is a read, and 09 §4's rule is that no broker may read the bucket at
// all. Publishing directly means the gateway and every broker can be granted
// exactly one subject — their own namespace — and nothing else.
type Minter struct {
	js jetstream.JetStream
	// Sign, when set, signs each entry before it is written (signing.go).
	// Nil writes it unsigned.
	Sign EntrySigner
}

func NewMinter(js jetstream.JetStream) *Minter { return &Minter{js: js} }

// WithSigner sets the minter's signer and returns it.
func (m *Minter) WithSigner(s EntrySigner) *Minter {
	m.Sign = s
	return m
}

// Write creates an entry and returns the pinned reference. The expected-last-
// sequence-per-subject of 0 makes this a create rather than an update: a
// second write to the same key is refused by the server.
//
// That refusal is a nicety, not the control. A subject permission cannot
// express "create but do not update", so a caller that wanted to overwrite
// could publish without the header. What actually protects a resolved entry is
// that every reference pins the revision the write returned.
func (m *Minter) Write(ctx context.Context, key string, e Entry) (Ref, error) {
	if err := e.Validate(); err != nil {
		return Ref{}, err
	}
	if _, _, err := writerOf(key); err != nil {
		return Ref{}, err
	}
	b, err := json.Marshal(e)
	if err != nil {
		return Ref{}, fmt.Errorf("marshal capability entry: %w", err)
	}
	if m.Sign != nil {
		if b, err = m.Sign(key, b); err != nil {
			return Ref{}, err
		}
	}
	ack, err := m.js.PublishMsg(ctx,
		&nats.Msg{Subject: Subject(key), Data: b},
		jetstream.WithExpectLastSequencePerSubject(0))
	if err != nil {
		return Ref{}, fmt.Errorf("write capability entry: %w", err)
	}
	return Ref{Key: key, Revision: ack.Sequence}, nil
}

// Mint is the gateway's call: a root at key `root.<request-id>` — subject
// `$KV.cap.root.<request-id>`, the gateway's whole grant — naming the principal
// the gateway is about to dispatch to. The gateway allocates the request id and
// the principal's name in the same breath, which is what makes the delegate
// predictable before the credential exists.
//
// A plain root's bounds are NOT derived from the requester. An earlier version
// of this comment said they were ("from the requester's own authority"), and
// that described a product this one is not: mintCapability
// (a2a/gateway/authority.go) fills Tier and Scope from g.cfg, which is
// install-wide configuration, and varies only Delegate, by route, not by who
// asked. A profile task's root (mintTaskCapability, a2a/gateway/profiles.go)
// takes its route's tier, profile and scope. For a person's turn, or a
// session's delegation, the tier is the one the turn's authors share
// (tierFor, a2a/gateway/tier_membership.go), refused among other cases if
// they differ or if it doesn't fit under the install's AuthorityTier. A
// profile task's child takes its parent's (read under an unattended parent).
// The scope is the install namespace, or the task's target cluster when the
// task names one. A schedule's task is minted by mintTriggerGrant
// (a2a/gateway/trigger_ingress.go) at the profile's unattended-mode tier, on the same
// route scope, and names no run claims.
// With the gateway's default-off A2A_MINT_RUN_CLAIMS set, a person's profile
// root may also name its requester and, on the turn's own root, the
// interactive mark (Requester and Interactive, from runClaimsFor). On
// profile.run the verifier requires the submission's run claims to equal the
// grant's, or to be absent altogether against a grant binding no scheduled
// run, in which case the task runs without them (PermitsProfile's
// downgrade). That is an identity check, not a bound.
func (m *Minter) Mint(ctx context.Context, requestID string, e Entry) (Ref, error) {
	key, err := RootKey(requestID)
	if err != nil {
		return Ref{}, err
	}
	if e.Parent != nil {
		return Ref{}, refuse("a root carries a parent")
	}
	return m.Write(ctx, key, e)
}

// Attenuate is a broker's call: a child in its OWN namespace, narrower than the
// parent it descends from, naming the next principal. It refuses to write
// something wider before the server ever sees it — the verifier catches a
// widening either way, but a hop that widens by accident should find out at the
// write rather than have its work refused a hop later.
func (m *Minter) Attenuate(ctx context.Context, self string, n int, parent Entry, parentRef Ref, child Entry) (Ref, error) {
	key, err := HopKey(self, n)
	if err != nil {
		return Ref{}, err
	}
	if parent.Delegate != self {
		return Ref{}, refuse("the parent does not name this principal as its delegate")
	}
	if parentRef.Revision == 0 {
		return Ref{}, refuse("the reference is not pinned to a revision")
	}
	child.Parent = &parentRef
	if err := Narrows(parent, child); err != nil {
		return Ref{}, err
	}
	return m.Write(ctx, key, child)
}
