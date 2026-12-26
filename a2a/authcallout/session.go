package authcallout

import (
	"fmt"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Claim narrowing: a map entry whose grants are built at mint time from a
// claim the API server attested, rather than read from the map.
//
// Session pods are the case. Every session pod runs as one shared
// ServiceAccount — a KSA per conversation would be a credential-bearing object
// created and reaped per chat, the orphan class the pod sweep just closed, in
// its most dangerous form — so the ServiceAccount alone cannot tell two
// sessions apart. What can is the pod: a projected token is bound to the pod it
// was issued to, TokenReview reports that pod's name and UID in the user's
// Extra fields, and the API server invalidates the token when the pod object
// goes. The gateway names the pod after the bus session it spawned it for, so
// the attested pod name IS the addressee, and the callout can issue exactly
// that incarnation's subjects from the claim alone.
//
// The map entry for such a principal renders no grants at all, on purpose. If
// it carried the real grants and a code path narrowed them, then a skipped or
// broken path would hand a session everything — `worker` reborn the first time
// someone edited the map without knowing the code narrowed it. An entry that
// is unusable on its own fails closed: no claim, no grants, no connection.

const (
	// NarrowingPod marks an entry whose grants derive from the attested
	// pod name: the gateway's session pods.
	NarrowingPod = "pod"

	// NarrowingProfile marks an entry for an A2A AgentProfile's pods: the
	// task subjects derive from the profile the entry names, and the
	// consumer names and inbox from the attested pod name. See
	// profile_narrowing.go.
	NarrowingProfile = "profile"

	// NarrowingDispatcher marks the A2A profile dispatcher's entry (#5381).
	// The entry's own grants are its control connection's, the fixed set
	// that names no profile. Each per-profile grant is derived at mint time,
	// on a bucket connection, from the map's profile entries. See
	// dispatcher_narrowing.go.
	NarrowingDispatcher = "dispatcher"

	// The Extra keys the API server writes onto a TokenReview of a
	// pod-bound token. Written by the authenticator from the token's own
	// bound-object claim, never by the client.
	extraPodName = "authentication.kubernetes.io/pod-name"
	extraPodUID  = "authentication.kubernetes.io/pod-uid"

	// sessionToolReplySubSuffix bounds a session pod's tool-call reply
	// subscription to a single request-id token under its own pod prefix.
	sessionToolReplySubSuffix = ".*"
)

// sessionGrants is what one session incarnation may do on the bus, derived
// from its attested pod name and nothing else.
//
// Enumerated from what the worker adapter actually does (publish its own
// events; three named consumers on TASKS over its own subjects; replies on its
// own inbox) and closed under JetStream's body-field escapes the way A1 closed
// them for the callout principals and for web:
//
//   - Consumer names are exact. A wildcard in MSG.NEXT or DELETE would let a
//     session drain or destroy the gateway's task-plane durable, or another
//     session's consumers.
//   - The filter subject rides the CREATE subject, and the server refuses a
//     config whose filter disagrees with it, so a consumer this grant permits
//     can only ever filter this session's own subjects.
//   - No STREAM.INFO, no message get: an info call with a subjects filter
//     enumerates every addressee on the bus, and a get-by-subject reads any
//     subject in the stream. Neither is a subject-scoped operation and the
//     worker needs neither.
//   - No $JS.ACK, no $JS.FC: the worker's consumers are ack-none pulls.
//   - No subscribe on the task subjects at all. Pull deliveries arrive on the
//     reply subject the client names, and this session names its own inbox, so
//     the only subscribe it needs is its own inbox prefix.
//
// What this list is NOT is a statement of everywhere a session's bytes can
// end up. Subject permissions govern the subject a client publishes on, not
// the reply subject it names, and nats-server checks the second one only
// against a short reserved list — so a session can address a JetStream request
// it is granted and have the answer delivered to a subject it is refused.
// TestASessionCanRedirectAJetStreamDeliveryOffItsOwnGrants measures it and
// states the bounds (the delivery keeps its originating subject, so it is a
// redirect and not forgery). It is a property of subject-based permissions, so
// no enumeration here can close it; the shared `worker` credential this
// replaces had it too, over a far wider grant set. Read the list below as what
// a session may ASK FOR, which is what it governs, rather than as reach.
//
// The task id is not part of the claim, so the grants are per incarnation
// (`<pod>.*.events`, and consumer filters on `<pod>.*.in` and
// `<pod>.*.events`) rather than per task id. That is what lets one pod serve
// every turn of its conversation (the gateway's reuseLivePod, the adapter's
// runSessionLoop): each turn is another task id under the same pod, and the
// adapter learns it through the origin consumer filtered `<pod>.*.in`, granted
// below, so a later turn asks for nothing the first did not. An incarnation
// ends when the gateway retires its pod and mints a new rec.BusSession
// (freshIncarnation), and these grants, derived from the pod name, end with
// it.
func sessionGrants(pod string) (Grants, error) {
	g := executorGrants(pod, pod)
	inbox := "_INBOX." + pod + ".>"
	// The capability path: ask, and be answered. Two subjects, and the shape
	// of both is the mechanism rather than a convention.
	//
	// The ask carries the caller's own name as the subject's LAST token, and
	// the verifier reads its caller off that token rather than off anything
	// in the payload. That is only sound because this grant is exactly one
	// subject: the server refuses this session on any other session's verify
	// token, so a pod cannot ask a question in somebody else's name. A
	// wildcard here would silently convert the verifier's identity check
	// into a self-assertion.
	//
	// The answer namespace is `a2a.cap.reply.<pod>.>` rather than the
	// session's own _INBOX for the verifier's sake, not this session's: the
	// verifier answers wherever a caller says, and every broker is a caller,
	// so its publish grant cannot be narrower than the whole reply space. If
	// that space were _INBOX, the verifier would hold `_INBOX.>` and could
	// publish into the gateway's inbox, where the gateway reads JetStream
	// replies. See capability.ReplyPrefix.
	//
	// Deliberately NOT granted: `$KV.cap.hop.<pod>.*`, the write a broker
	// would use to attenuate a capability before forwarding it. The rules
	// for that write exist and are tested (capability.Minter.Attenuate), but
	// nothing in the product calls them — there is no second hop, because
	// the gateway's delegate flow mints the successor's root itself. A grant
	// for a client that does not exist is a standing authorization, not
	// documentation of a plan; it lands with the hop that needs it.
	//
	// Both of these are unreachable today: validSessionName has already
	// accepted the pod name as a dot-free DNS-1123 label, and every such
	// string also satisfies capability's checkToken. They return an error
	// rather than an empty grant set anyway, because an empty grant set is
	// not the fail-closed value it reads as — the server mints it as an
	// UNRESTRICTED client (see Service.authorize). There is no value of this
	// type that means "refuse", so refusing has to be said out of band.
	verify, err := capability.VerifySubject(pod)
	if err != nil {
		return Grants{}, fmt.Errorf("the attested pod name is not a usable capability caller: %w", err)
	}
	reply, err := capability.ReplySubscribe(pod)
	if err != nil {
		return Grants{}, fmt.Errorf("the attested pod name is not a usable capability caller: %w", err)
	}
	g.Publish = append(g.Publish, verify)
	g.Subscribe = append(g.Subscribe, reply)

	// The turn-credential path (#7878): the same ask-and-answer shape, for a
	// turn whose pod started after its submission and so carried no session
	// turn credential. The ask names this pod as its last token, exactly, so
	// the gateway reads its caller off the subject and no pod asks in another
	// pod's name; the answer, which carries a credential, comes only on this
	// pod's own reply namespace. Both are outside a2a.*, beyond every a2a.>
	// grant (web and console hold one), as credential.session.turnend is.
	g.Publish = append(g.Publish, lib.SessionTurnCredentialAskSubject(pod))
	g.Subscribe = append(g.Subscribe, lib.SessionTurnCredentialReplyPrefix+pod+".>")

	// The session tool-call path: same per-pod ask-and-answer shape outside
	// a2a.* and _INBOX. The ask carries this pod as its exact final token, and
	// answers arrive only under this pod's single-token reply prefix.
	g.Publish = append(g.Publish, lib.SessionToolAskSubject(pod))
	g.Subscribe = append(g.Subscribe, lib.SessionToolReplyPrefix+pod+sessionToolReplySubSuffix)

	g.Publish = append(g.Publish, inbox)
	return g, nil
}

// executorGrants is the task-plane half every executor holds, whichever
// narrowing derived it: publish on its addressee's events subjects, and three
// exactly-named consumers on TASKS over its addressee's own subjects. The
// addressee (subject token) and the consumer stem (consumer names and inbox)
// are separate arguments because they are separate things for a profile pod:
// every pod of one profile publishes as the profile, but two of them running at
// once must not share a consumer name or an inbox. A session pod passes its
// pod name for both. The stem is the attested pod name, or on a profile
// worker's task connection that name and the verified task joined by
// taskcred.ConsumerStem, so the exactness argument in sessionGrants' comment
// holds for every shape.
//
// The executor's own inbox is not in the publish list here; callers append it
// last, after anything narrowing-specific, so the order of a minted grant set
// stays stable for the tests that read it.
//
// A session holds every task id under its addressee ("*"), turn after turn; a
// profile worker's task connection holds one (executorTaskGrants, #3889).
func executorGrants(addressee, stem string) Grants {
	return executorTaskGrants(addressee, "*", stem)
}

// executorTaskGrants is executorGrants for the task ids task covers: "*" for
// every task of the addressee, or one task id, which makes the events publish
// and all three consumer filters exact on that task. The task is a subject
// token the caller has validated, or "*".
func executorTaskGrants(addressee, task, stem string) Grants {
	g := Grants{
		Publish: []string{
			lib.TaskEventsSubject(addressee, task),
		},
		Subscribe: []string{"_INBOX." + stem + ".>"},
	}
	consumerAPI := func(op, name string) string {
		return fmt.Sprintf("$JS.API.CONSUMER.%s.%s.%s", op, lib.TasksStream, name)
	}
	for _, role := range lib.SessionConsumerRoles {
		name := lib.SessionConsumerName(stem, role)
		filter := lib.TaskInSubject(addressee, task)
		if role == lib.SessionConsumerEvents {
			filter = lib.TaskEventsSubject(addressee, task)
		}
		g.Publish = append(g.Publish,
			consumerAPI("CREATE", name)+"."+filter,
			consumerAPI("INFO", name),
			consumerAPI("MSG.NEXT", name),
			consumerAPI("DELETE", name),
		)
	}
	return g
}

// validSessionName is the check the whole derivation stands on: the pod name
// becomes subject tokens, a consumer name and an inbox prefix, so it must be
// exactly one dot-free DNS-1123 label. Pod names are DNS subdomains and may
// legally contain dots; the gateway mints names that do not, and this refuses
// a pod that was named otherwise rather than issuing grants whose token count
// does not match their intent.
func validSessionName(pod string) error {
	if pod == "" {
		return fmt.Errorf("the token is bound to no pod")
	}
	if !lib.ValidSubjectToken(pod) {
		return fmt.Errorf("pod name %q is not a single subject token (a dot-free DNS-1123 label)", pod)
	}
	// "p" marks a profile task's six-token supervisor subject
	// (a2a.tasks.p.<profile>.<task>.supervisor, #5301). A session's grants
	// are keyed on its name in the addressee token. They are five-token
	// today, so none would reach the marker's six-token subjects, but a
	// future grant shaped like a2a.tasks.<addressee>.> would. Defence in
	// depth: real pod names carry hyphens and never collide.
	if pod == lib.TaskProfileSupervisorToken {
		return fmt.Errorf("pod name %q is the profile supervisor marker and can't be a session's addressee", pod)
	}
	return nil
}
