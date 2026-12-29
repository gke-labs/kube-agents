package capability

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nuid"
)

// The verification service, and the client brokers reach it with.
//
// 09 §4 makes the verifier the only component holding read across the bucket,
// which is why it is its own workload rather than a library every broker links.
// The rule it enforces that nothing else can — "the verifier authenticates its
// caller" — needs an answer to a question NATS does not answer on its own: a
// message does not carry its publisher.
//
// The answer is the subject, and it is the mechanism A3 already shipped for the
// task plane. A caller reaches the verifier at `a2a.cap.verify.<its-own-name>`,
// and the server refuses any principal publishing on a token that is not its
// own, with the permissions it attached when that principal authenticated. So
// the last token of the subject the request arrived on IS the authenticated
// caller — not a claim in the payload, which the caller writes and could write
// anything into. This is why A3b is sequential after A3 and not parallel with
// it: without subject-derived identity there is nothing here to authenticate
// against.
const (
	// VerifyPrefix is the request namespace. One token follows: the caller.
	VerifyPrefix = "a2a.cap.verify."
	// VerifySubscribe is what the verifier listens on.
	VerifySubscribe = VerifyPrefix + "*"
	// VerifyQueue lets the verifier scale horizontally without duplicating
	// answers.
	VerifyQueue = "cap-verifier"

	// ReplyPrefix is the answer namespace, and it is deliberately NOT
	// _INBOX.
	//
	// The verifier answers wherever the caller says, and the caller set is
	// every broker on the bus, so its publish grant cannot be narrowed to
	// one inbox. Under _INBOX that grant would be `_INBOX.>`: the verifier
	// could publish into the gateway's inbox, which is where the gateway
	// reads its JetStream API replies. A component whose whole job is to
	// answer questions would have been able to forge a stream-create
	// acknowledgement to the component that creates streams.
	//
	// A namespace of its own costs one subscribe grant on each caller and
	// buys the verifier a publish grant — `a2a.cap.reply.>` — that reaches
	// nothing but capability answers.
	//
	// Living under `a2a.` rather than `_INBOX` has a consequence that an
	// earlier revision of this comment got wrong, and the way it was wrong
	// is worth keeping. `a2a.>` is a real subscribe grant on this bus — the
	// read-only `web` user and the `console` user, the two credentials
	// published to a browser, hold it — and that grant covers both
	// subjects above. The comment used to reason about what a browser could OBSERVE there (caller, key,
	// revision, verb, verdict; never a capability, since neither message
	// carries one) and accept it as a subset of what `web` already reads
	// off `a2a.tasks.>`.
	//
	// That is true and it is not the risk. NATS lets any principal
	// permitted to subscribe to a subject join any QUEUE GROUP on it, so
	// `web` could join `cap-verifier` and take a share of the verify
	// requests — not to answer them, which it cannot (no publish under
	// `a2a.cap.reply.>`), but to swallow them. Check asks again after a
	// swallowed ask, inside its reach window, so each one costs a task a
	// timeout of delay, and a task whose asks are all swallowed for the
	// window is refused: a browser credential would have slowed every
	// task on the bus and rejected some of them. A subscriber on a
	// request subject intercepts; it does not merely watch.
	//
	// So `web` and `console` are denied `a2a.cap.>` outright (webIdentity
	// and consoleIdentity, in
	// k8s-operator/internal/controller/platformagent_a2a_identities.go).
	// The general rule this leaves behind: any future grant wide enough to
	// cover VerifySubscribe has to be checked against queue-group theft,
	// not just against disclosure.
	ReplyPrefix = "a2a.cap.reply."
	// ReplyPublish is the verifier's whole publish grant on this path.
	ReplyPublish = ReplyPrefix + ">"

	// askConnPoll paces the check for a dropped or reconnected connection
	// while one ask waits for its reply.
	askConnPoll = 20 * time.Millisecond
)

// ReplySubject is where one request's answer goes. The caller's own name is
// the second token, so the verifier can check that a caller is not asking to
// be answered into somebody else's namespace, and so each caller subscribes to
// its own answers and no one else's.
func ReplySubject(caller string) (string, error) {
	if err := checkToken("caller", caller); err != nil {
		return "", err
	}
	return ReplyPrefix + caller + "." + nuid.Next(), nil
}

// ReplySubscribe is the one subscribe grant a broker needs to hear answers.
func ReplySubscribe(caller string) (string, error) {
	if err := checkToken("caller", caller); err != nil {
		return "", err
	}
	return ReplyPrefix + caller + ".>", nil
}

// VerifySubject is where a caller asks. The caller's own name is the subject's
// last token, and the server is what makes that true.
func VerifySubject(caller string) (string, error) {
	if err := checkToken("caller", caller); err != nil {
		return "", err
	}
	return VerifyPrefix + caller, nil
}

// callerFromSubject reads the authenticated caller off the request subject.
func callerFromSubject(subject string) (string, error) {
	rest, ok := strings.CutPrefix(subject, VerifyPrefix)
	if !ok || rest == "" || strings.Contains(rest, ".") {
		return "", refuse("the request did not arrive on a caller-scoped verify subject")
	}
	return rest, nil
}

// Request is what a broker asks, or the dispatcher asking profile.run. It carries no identity: the subject carries
// that, and a payload field would be one the caller writes.
type Request struct {
	Ref      Ref   `json:"ref"`
	Verb     Verb  `json:"verb"`
	Resource Scope `json:"resource"`

	// Profile and Tier are profile.run's, and only profile.run's: what the
	// dispatcher means to run and at which tier. Any other verb carrying
	// either is refused, so a field one verb reads can never be quietly
	// ignored by another.
	Profile string `json:"profile,omitempty"`
	Tier    Tier   `json:"tier,omitempty"`

	// Trigger is profile.run's too: the trigger the submission claims,
	// which must equal the grant's (nil only against a grant with none).
	// Refused on any other verb, like Profile and Tier.
	Trigger *Trigger `json:"trigger,omitempty"`
	// ChildScript is profile.run's too (#8282): the child script the
	// submission claims, which must equal the grant's ("" only against a
	// grant with none). Refused on any other verb, like Profile and Tier.
	ChildScript string `json:"childScript,omitempty"`
	// Requester, Interactive and ScheduledRun are profile.run's run claims
	// (#4685, Track 7), each of which must equal the grant's, as Trigger
	// must. Refused on any other verb, like Profile and Tier.
	Requester    *Requester    `json:"requester,omitempty"`
	Interactive  bool          `json:"interactive,omitempty"`
	ScheduledRun *ScheduledRun `json:"scheduledRun,omitempty"`
	// RequestID binds a capability decision to the request that asked for
	// it (#5647): the client draws a fresh one per check (requestIDBytes of
	// crypto/rand, hex), the verifier echoes it in its Response, and the
	// client acts only on the answer to its own question. Defence in depth for
	// the dispatcher's admission, which mints a task's credentials on the
	// verifier's answer; each check already has its own reply inbox. Omitted
	// by a client from before it existed, which a verifier still answers; one
	// that is present but not well-formed makes the request not well-formed.
	RequestID string `json:"requestId,omitempty"`
}

// malformedRequestReason is the refusal for a request that doesn't decode or
// carries a malformed request id.
const malformedRequestReason = "the request is not well-formed"

// requestIDBytes is the entropy in one request id: 128 bits.
const requestIDBytes = 16

// acceptUnechoedReply is whether a client acts on a reply that carries no
// request id, which is what a verifier from before #5647 sends. False: every
// verifier a one-step rollback can reach (docs/site/src/content/docs/deploy/
// rollback.md) echoes the id, because a GA release with the echo was
// published and was no longer the newest before this turned false. An
// un-echoed reply is dropped like one carrying another id, and a check that
// gets no answer of its own fails closed at its timeout.
const acceptUnechoedReply = false

// newRequestID draws a fresh request id.
func newRequestID() (string, error) {
	var b [requestIDBytes]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(b[:]), nil
}

// validRequestID reports whether id is exactly what newRequestID produces:
// requestIDBytes of lowercase hex.
func validRequestID(id string) bool {
	if len(id) != 2*requestIDBytes {
		return false
	}
	for i := 0; i < len(id); i++ {
		c := id[i]
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

// isAnswerTo reports whether resp is the answer to the request that carried
// id: it echoes id, or it carries no id at all and acceptUnechoed holds (an
// older verifier's reply). A reply carrying a different id never is.
func isAnswerTo(resp Response, id string, acceptUnechoed bool) bool {
	if resp.RequestID == "" {
		return acceptUnechoed
	}
	return sameRequestID(resp.RequestID, id)
}

// sameRequestID compares the id a reply echoes against the one that was sent.
// An empty echo never matches.
func sameRequestID(got, want string) bool {
	return got != "" && subtle.ConstantTimeCompare([]byte(got), []byte(want)) == 1
}

// Response is a verdict and the rule behind it. It deliberately does NOT carry
// the resolved tier or scope: the broker asked whether a verb is permitted, and
// answering with the capability itself would hand the store's contents to the
// one party 09 §4 withholds them from.
type Response struct {
	Allowed bool   `json:"allowed"`
	Reason  string `json:"reason,omitempty"`
	// RequestID echoes the request's id (#5647), so the caller can tell this
	// answer is the answer to its own question. Empty when the request carried
	// none, as a client from before #5647 sends.
	RequestID string `json:"requestId,omitempty"`
	// RunClaimsChecked says this verifier compared the request's run claims
	// (requester, interactive, scheduled run) with the grant's, which it does
	// on every profile.run it allows (#5624) but one: a request carrying no
	// run claims against a grant binding some is allowed unchecked, so it
	// runs without them (PermitsProfile's downgrade, #7733). A verifier from before the
	// claims decodes them leniently and drops them unchecked, so it never
	// sets this: a caller that would mint the claims into a credential mints
	// them only when it is set, and fails closed on an older verifier.
	RunClaimsChecked bool `json:"runClaimsChecked,omitempty"`
	// ChildScriptChecked says this verifier compared the request's child
	// script (#8282) with the grant's and found them equal: set on a
	// profile.run it allows that names one. A verifier from before the claim
	// decodes the field leniently, drops it unchecked and never sets this, so
	// a caller puts a child script on a credential only when it is set.
	ChildScriptChecked bool `json:"childScriptChecked,omitempty"`
}

// Service answers verification requests. It holds the only Store in the
// deployment.
type Service struct {
	Resolver *Resolver
	Log      *slog.Logger
}

// Answer applies the rules to one request. Split out from the subscription so
// the rules can be tested without a bus.
func (s *Service) Answer(ctx context.Context, subject string, data []byte) Response {
	// The id is read first, on its own, so the two refusals below answer the
	// request that asked too: a client that acts only on its own id would
	// otherwise drop them, and a refusal would end as an unreachable check.
	id := echoableRequestID(data)
	caller, err := callerFromSubject(subject)
	if err != nil {
		return Response{Reason: Reason(err), RequestID: id}
	}
	var req Request
	if err := json.Unmarshal(data, &req); err != nil || (req.RequestID != "" && !validRequestID(req.RequestID)) {
		return Response{Reason: malformedRequestReason, RequestID: id}
	}
	resp := s.decide(ctx, caller, req)
	resp.RequestID = req.RequestID
	return resp
}

// echoableRequestID is the request id in data when it is well-formed, read on
// its own, so a request whose other fields don't decode still gets its id
// back; "" when there is none to echo (not JSON, no id, or an id that isn't
// what newRequestID produces).
func echoableRequestID(data []byte) string {
	var probe struct {
		RequestID string `json:"requestId"`
	}
	if json.Unmarshal(data, &probe) != nil || !validRequestID(probe.RequestID) {
		return ""
	}
	return probe.RequestID
}

// decide is Answer's verdict on a request that parsed. Answer stamps the
// request id on whatever it returns, so no branch here can forget it.
func (s *Service) decide(ctx context.Context, caller string, req Request) Response {
	// The walk and the verb check are answered differently on purpose, and
	// the split is the whole anti-oracle argument.
	//
	// Every way the WALK can fail tells the caller something about a chain
	// it has not shown any right to: "no entry at the pinned revision" says
	// the key is not there, "the entry does not name the caller as its
	// delegate" says it is. Request ids are not secrets, but a verifier that
	// answers "does this one exist" to anyone who can name one is a lookup
	// service for live requests. So every walk refusal is one sentence, and
	// the rule that actually fired goes to the verifier's own log.
	//
	// The VERB check is the other side of that line. Reaching it means the
	// walk succeeded, which means this caller is the principal the chain
	// names — it already knows the capability exists, because it holds it.
	// Telling it which verb or which scope was out of bounds gives away
	// nothing it did not bring, and it is the difference between a
	// debuggable refusal and a mystery.
	leaf, err := s.Resolver.Resolve(ctx, caller, req.Ref)
	switch {
	case err == nil:
	case errors.Is(err, ErrRefused):
		if s.Log != nil && Reason(err) == RuleUnsignedAboveGate {
			// Above the gate only a signing gateway writes, so an
			// unsigned entry there is a writer that should not exist.
			s.Log.Error("ALERT verifier_cap_unsigned_above_gate: an unsigned capability entry written after the signed-since gate; refused",
				"caller", caller, "key", clip(req.Ref.Key), "revision", req.Ref.Revision,
				"rule", Reason(err))
		} else if s.Log != nil {
			s.Log.Info("capability walk refused",
				"caller", caller, "key", clip(req.Ref.Key), "revision", req.Ref.Revision,
				"rule", Reason(err))
		}
		return Response{Reason: WalkRefused}
	default:
		// Store trouble is not a denial, but it is answered as one. The
		// operator's signal is the log line; the caller's is a verdict.
		if s.Log != nil {
			s.Log.Error("capability store unavailable; failing closed", "err", err)
		}
		return Response{Reason: WalkRefused}
	}
	if req.Verb == VerbProfileRun {
		claims := RunClaims{Requester: req.Requester, Interactive: req.Interactive, ScheduledRun: req.ScheduledRun}
		checked, err := PermitsProfileScript(leaf, req.Profile, req.Tier, req.Resource, req.Trigger, req.ChildScript, claims)
		if err != nil {
			return Response{Reason: Reason(err)}
		}
		if !checked && s.Log != nil {
			// The downgrade (PermitsProfile): the operator's sign of a
			// dispatcher that forwards no claims beside a gateway that
			// mints them. Named by key, never by claim value.
			s.Log.Info("profile.run permitted without the grant's run claims: the request carries none, so the task runs without them",
				"caller", caller, "key", clip(req.Ref.Key), "revision", req.Ref.Revision)
		}
		// PermitsProfileScript held a named script equal to the grant's.
		return Response{Allowed: true, RunClaimsChecked: checked, ChildScriptChecked: req.ChildScript != ""}
	}
	if req.Profile != "" || req.Tier != "" || req.Trigger != nil || req.ChildScript != "" {
		return Response{Reason: "profile, tier, trigger and child script are only read for profile.run"}
	}
	if req.Requester != nil || req.Interactive || req.ScheduledRun != nil {
		return Response{Reason: "the run claims are only read for profile.run"}
	}
	if err := Permits(leaf, req.Verb, req.Resource); err != nil {
		return Response{Reason: Reason(err)}
	}
	return Response{Allowed: true}
}

// WalkRefused is the single answer every chain-walk refusal gets. One string
// for the whole class, so a caller cannot tell a key that is not there from
// one that is not its own.
const WalkRefused = "the capability does not authorize this caller"

// clip bounds a caller-supplied value on its way into the verifier's log. The
// key is chosen by whoever sent the request and the log is not.
func clip(s string) string {
	const max = 96
	if len(s) <= max {
		return s
	}
	return s[:max] + "…"
}

// Subscribe starts answering and returns as soon as the subscription is
// established on the server. It exists in this shape so a caller can know the
// verifier is listening before it lets anything ask: a request that races the
// subscription gets no answer, and a client that gets none for its whole
// reach window reads that as a denial. Pair it with DrainAndCancel at
// shutdown; the context handed here is the one that ordering is about.
func (s *Service) Subscribe(ctx context.Context, nc *nats.Conn) (*nats.Subscription, error) {
	sub, err := nc.QueueSubscribe(VerifySubscribe, VerifyQueue, func(m *nats.Msg) {
		s.handle(ctx, m)
	})
	if err != nil {
		return nil, err
	}
	if err := nc.Flush(); err != nil {
		_ = sub.Unsubscribe()
		return nil, err
	}
	return sub, nil
}

// DrainAndCancel is the verifier's shutdown, and it lives here rather than
// inline in cmd/verifier so the ordering is pinned by a test on the thing that
// ships instead of by a test that restates it.
//
// Two orderings, one of which is silently wrong. Every path into the resolver
// takes a context; cancel the handlers' context before the drain and each
// request still queued is answered through Answer's fail-closed branch --
// `allowed: false`, which a broker reads as the capability being bad and uses
// to reject a task nothing was wrong with. "This process is going away" and
// "the store is unreachable" arrive as the same error, and the fail-closed
// branch cannot tell them apart. So the drain has to outlive the signal, and
// handlerCancel runs after it, never before.
//
// The whole connection drains, not one subscription: sub.Drain() returns as
// soon as the drain is SCHEDULED, so it races the caller's nc.Close() and the
// answers it exists to deliver go out over a severed connection or not at all.
// nc.Drain() walks the subscriptions, flushes, then closes, and the closed
// handler is how a caller learns it finished. Waiting for that is the point.
//
// A Drain() error is logged and the wait still runs. Returning there would
// cancel the handlers immediately -- the exact defect above, in the one path
// where the drain has already gone wrong and in-flight answers most need the
// time.
func DrainAndCancel(log *slog.Logger, nc *nats.Conn, handlerCancel context.CancelFunc, timeout time.Duration) {
	drained := make(chan struct{})
	nc.SetClosedHandler(func(*nats.Conn) { close(drained) })
	if err := nc.Drain(); err != nil && log != nil {
		log.Warn("drain", "err", err)
	}
	select {
	case <-drained:
	case <-time.After(timeout):
		if log != nil {
			log.Warn("drain did not finish within the deadline; in-flight requests may be unanswered",
				"timeout", timeout)
		}
	}
	// Only now: a handler still writing its reply needs its context live.
	handlerCancel()
}

func (s *Service) handle(ctx context.Context, m *nats.Msg) {
	caller, cerr := callerFromSubject(m.Subject)
	// The reply subject is chosen by the caller, and the verifier's publish
	// grant covers the whole reply namespace. Answering wherever asked
	// would let one broker have the verifier deliver into another's reply
	// namespace — a forged verdict, from the one component every broker
	// believes. session.go documents the same shape on the JetStream path;
	// this is the one place on the capability path where it would apply, so
	// it is closed here rather than inherited.
	if cerr == nil && !strings.HasPrefix(m.Reply, ReplyPrefix+caller+".") {
		if s.Log != nil {
			s.Log.Warn("verify request asked for a reply outside the caller's inbox; dropped",
				"caller", caller)
		}
		return
	}
	resp := s.Answer(ctx, m.Subject, m.Data)
	b, err := json.Marshal(resp)
	if err != nil {
		return
	}
	if err := m.Respond(b); err != nil && s.Log != nil {
		s.Log.Warn("verify reply failed", "err", err)
	}
}

// DefaultTimeout bounds one ask. The verifier is on the request path, so a
// broker that waits forever turns a verifier outage into a wedged task rather
// than a refused one.
const DefaultTimeout = 5 * time.Second

const (
	// DefaultReachWindow is how long Check keeps asking a verifier it could
	// not reach before it refuses. It is the bus coming back, not the
	// verifier being down: when NATS restarts, every client reconnects on
	// its own clock, and an executor that is back first refuses whatever
	// lands before the verifiers are. gke-labs/kube-agents#3270 saw that
	// gap at 3.75s (the executor back at 22:02:03.46, the surviving
	// verifier at 22:02:07.21), and a task arriving at 22:02:06.31 was
	// refused 2ms after it was accepted.
	//
	// Ten seconds covers the slower of the two ways a verifier comes back.
	// A verifier that kept its pod reconnects within nats.go's default
	// reconnect wait plus the verifier's jitter (2s + 0.5s, or 4s under
	// TLS). A verifier whose bucket bind was in flight when the bus went
	// away answers only after that bind attempt times out and the next one
	// runs: jetstream's 5s API timeout plus cmd/verifier's 2s
	// bindRetryInterval, so up to 7s after the bus is back. Ten is that plus
	// a reconnect wait, and it stays far inside every grace the gateway
	// gives a task: the first-event grace and the task deadline are
	// floored at a minute, and the executor has already published
	// `submitted` before it asks.
	//
	// It is not a longer outage tolerance. A verifier that stays away is
	// refused with the same reason as before, ten seconds later.
	DefaultReachWindow = 10 * time.Second

	// reachBackoffInitial and reachBackoffMax pace the asks inside the
	// window. No-responders comes back from the server in about a
	// millisecond, so without a pause the loop would spin; the cap keeps a
	// verifier that subscribes mid-window from waiting more than a second
	// to be asked again.
	reachBackoffInitial = 100 * time.Millisecond
	reachBackoffMax     = time.Second

	// unreachableRule is the refusal when no verifier answered. Callers
	// and operators read it; it is unchanged by the retry.
	unreachableRule = "the verifier could not be reached"
	// malformedAnswerRule is the refusal when a verifier answered with
	// something that does not parse.
	malformedAnswerRule = "the verifier's answer was not well-formed"
)

// Client is the broker side. It knows its own name because the operator told
// the pod, and it cannot lie about it: it can only publish on its own subject.
type Client struct {
	nc      *nats.Conn
	self    string
	subject string
	// Timeout bounds one ask; zero means DefaultTimeout.
	Timeout time.Duration
	// ReachWindow bounds how long Check keeps asking when no verifier
	// answers: zero means DefaultReachWindow, negative means ask once.
	ReachWindow time.Duration
	// Log, when set, gets one line when a check reaches the verifier only
	// after a retry, so a reconnect gap the window rode out is visible.
	Log *slog.Logger
}

// NewClient builds the broker's verifier client. self is the principal's own
// name — the session pod name for a session, which is also the name the
// gateway wrote into the capability's delegate field.
func NewClient(nc *nats.Conn, self string) (*Client, error) {
	subj, err := VerifySubject(self)
	if err != nil {
		return nil, err
	}
	return &Client{nc: nc, self: self, subject: subj}, nil
}

// errUnreachable marks an ask that got no answer at all: no responders, a
// timeout, or a publish or subscribe the connection refused. It is the only
// outcome Check retries.
var errUnreachable = refuse(unreachableRule)

// IsUnreachable reports whether err is Check's refusal for an ask no
// verifier answered within the window, rather than a verdict. A caller that
// can hold its request (the profile dispatcher holds a submission) asks
// again; every other caller treats it as the refusal it is.
func IsUnreachable(err error) bool { return errors.Is(err, errUnreachable) }

// Check asks whether the capability at ref permits verb v on resource r.
// A nil error means permitted. Everything else — refused, unreachable,
// malformed — is a denial, because the alternative is a broker that proceeds
// when it could not find out.
//
// An ask nobody answers is asked again, with backoff, for up to ReachWindow
// (or Timeout, if that is longer). Any answer ends it at once: a verdict is a
// verdict whether it came first time or fifth, and a deny is never retried.
// ctx ends the wait too, with the unreachable refusal, so a caller that is
// shutting down or was canceled tells the two apart by ctx.Err() as before.
func (c *Client) Check(ctx context.Context, ref Ref, v Verb, r Scope) error {
	_, err := c.check(ctx, Request{Ref: ref, Verb: v, Resource: r})
	return err
}

// CheckProfileRun asks profile.run: may the grant at ref run profile at tier
// for target, started by trigger. target is the task's target scope, or the
// install's namespace scope for a task with none; it is never empty. trigger
// is the one the submission claims (TriggerFromAuthority), nil when it claims
// none; the verifier permits only when it equals the grant's.
func (c *Client) CheckProfileRun(ctx context.Context, ref Ref, profile string, tier Tier, target Scope, trigger *Trigger) error {
	_, err := c.CheckProfileRunClaims(ctx, ref, profile, tier, target, trigger, RunClaims{})
	return err
}

// CheckProfileRunClaims is CheckProfileRun with the run claims the
// submission claims (RunClaimsFromAuthority) on the request, each of which
// the verifier holds equal to the grant's. claimsChecked is the permitting
// answer's RunClaimsChecked: true only when err is nil and the verifier says
// it compared the claims. A verifier from before the claims permits without
// it, having dropped them unchecked, and so does this one when claims is
// empty against a grant binding some (PermitsProfile's downgrade), so a
// caller mints the claims into a credential only when claimsChecked is set.
func (c *Client) CheckProfileRunClaims(ctx context.Context, ref Ref, profile string, tier Tier, target Scope, trigger *Trigger, claims RunClaims) (claimsChecked bool, err error) {
	answer, err := c.CheckProfileRunScript(ctx, ref, profile, tier, target, trigger, "", claims)
	return answer.RunClaimsChecked, err
}

// CheckProfileRunScript is CheckProfileRunClaims with the child script the
// submission claims (ChildScriptFromAuthority, "" for none) on the request,
// which the verifier holds equal to the grant's both ways (#8282). It
// returns the permitting answer, the zero Response with the error that
// denied it otherwise. A caller copies the child script into a credential
// only when the answer's ChildScriptChecked is set, as it does the run
// claims on RunClaimsChecked: a verifier from before the claim permits
// without comparing it.
func (c *Client) CheckProfileRunScript(ctx context.Context, ref Ref, profile string, tier Tier, target Scope, trigger *Trigger, childScript string, claims RunClaims) (Response, error) {
	return c.check(ctx, Request{
		Ref: ref, Verb: VerbProfileRun, Resource: target, Profile: profile, Tier: tier, Trigger: trigger, ChildScript: childScript,
		Requester: claims.Requester, Interactive: claims.Interactive, ScheduledRun: claims.ScheduledRun,
	})
}

// check asks req and returns the permitting answer, or the zero Response and
// the error that denied it.
func (c *Client) check(ctx context.Context, req Request) (Response, error) {
	// One id per check. Every ask of the check is the same question, so the
	// answer to any of them, late or not, is the answer to this one.
	id, err := newRequestID()
	if err != nil {
		return Response{}, err
	}
	req.RequestID = id
	b, err := json.Marshal(req)
	if err != nil {
		return Response{}, err
	}
	timeout := c.Timeout
	if timeout <= 0 {
		timeout = DefaultTimeout
	}
	window := c.ReachWindow
	if window == 0 {
		window = DefaultReachWindow
	}
	// The whole check, every retry included, ends at the later of one
	// ask's timeout and the window, and never after the caller's own ctx.
	budget := max(timeout, window)
	reach, cancel := context.WithTimeout(ctx, budget)
	defer cancel()

	// The reply subject is spelled here rather than taken from the
	// connection's inbox prefix. Answers ride their own namespace, not
	// _INBOX (see ReplyPrefix), so nats.Request would ask from a subject
	// the verifier drops — and the client would read the drop as the
	// verifier being down, a fail-closed bug that would take a deployment
	// out silently.
	//
	// One reply subject and one subscription serve every ask of this
	// check, so an answer that arrives after its own ask timed out still
	// counts: a slow verifier's late verdict is used, not dropped and asked
	// for again.
	reply, err := ReplySubject(c.self)
	if err != nil {
		return Response{}, err
	}
	var sub *nats.Subscription
	defer func() {
		if sub != nil {
			_ = sub.Unsubscribe()
		}
	}()

	start := time.Now()
	backoff := reachBackoffInitial
	for attempt := 1; ; attempt++ {
		if sub == nil {
			// Subscribed here rather than once above so a subscribe the
			// connection refuses is retried like any other unreachable ask.
			if s, err := c.nc.SubscribeSync(reply); err == nil {
				sub = s
			}
		}
		err := errUnreachable
		var resp Response
		if sub != nil {
			resp, err = c.ask(reach, timeout, reply, sub, b, id)
		}
		if !errors.Is(err, errUnreachable) {
			if attempt > 1 && c.Log != nil {
				c.Log.Info("capability check reached the verifier after a retry",
					"caller", c.self, "attempts", attempt,
					"waited", time.Since(start).Round(time.Millisecond),
					"allowed", err == nil)
			}
			return resp, err
		}
		// A closed connection will not come back, and a caller whose ctx
		// ended has stopped asking.
		if window < 0 || c.nc.IsClosed() || reach.Err() != nil {
			return Response{}, err
		}
		select {
		case <-reach.Done():
			return Response{}, err
		case <-time.After(backoff):
		}
		backoff = min(backoff*2, reachBackoffMax)
	}
}

// ask is one request and its answer, on the check's reply subscription.
// errUnreachable means nothing answered; any other error is the verifier's
// verdict or an answer that did not parse.
// Only a reply that echoes id is this check's answer (#5647). A reply that
// parses but carries a different id is not an answer at all: it is dropped,
// and the wait goes on, so a correct answer later in the window is still acted
// on, and with none the ask ends as every unanswered ask does, in
// errUnreachable and, once the window is spent, a refusal. A reply with no id
// is dropped the same way (acceptUnechoedReply).
func (c *Client) ask(ctx context.Context, timeout time.Duration, reply string, sub *nats.Subscription, body []byte, id string) (Response, error) {
	if !c.nc.IsConnected() {
		return Response{}, errUnreachable
	}
	askCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	if err := c.nc.PublishRequest(c.subject, reply, body); err != nil {
		return Response{}, errUnreachable
	}
	stopWatch, _ := watchConnDrop(askCtx, c.nc, cancel)
	defer stopWatch()
	for {
		// No responders arrives here as nats.ErrNoResponders, within a
		// millisecond: the server answers a request on a subject nobody is
		// subscribed to with a 503 status. That is the shape of the gap after
		// a bus restart, and the reason it was refused at once before the
		// retry.
		msg, err := sub.NextMsgWithContext(askCtx)
		if err != nil {
			return Response{}, errUnreachable
		}
		var resp Response
		if err := json.Unmarshal(msg.Data, &resp); err != nil {
			return Response{}, refuse(malformedAnswerRule)
		}
		if !isAnswerTo(resp, id, acceptUnechoedReply) {
			if c.Log != nil {
				c.Log.Warn("capability check dropped a reply that is not the answer to its request",
					"caller", c.self, "carriedID", resp.RequestID != "")
			}
			continue
		}
		if !resp.Allowed {
			return Response{}, &Refusal{Rule: resp.Reason}
		}
		return resp, nil
	}
}
