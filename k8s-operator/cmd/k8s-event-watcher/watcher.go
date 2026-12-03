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
	"context"
	"fmt"
	"log"
	"sync"
	"time"

	authenticationv1 "k8s.io/api/authentication/v1"
	authorizationv1 "k8s.io/api/authorization/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sruntime "k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/util/runtime"
	"k8s.io/apimachinery/pkg/watch"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/tools/cache"
	"k8s.io/client-go/tools/cache/synctrack"
)

const (
	// forbiddenRetryInterval is how long an informer whose Event list or watch
	// the API server refused with 403 Forbidden waits before trying again. A
	// 403 is a permission the identity does not hold, and permissions change
	// on the order of minutes when someone edits an IAM binding or a
	// RoleBinding — not on the cadence the reflector's default backoff
	// assumes for a flapping connection. That backoff settles at 30 to 60
	// seconds between attempts (a 30-second cap with full jitter), so a fleet
	// where every cluster refuses the list is a refused request, logged twice,
	// from one cluster or another every second or two, for the life of the
	// process. The informer is kept, not stopped: a cluster whose permission
	// is granted or restored during the hold is picked up on the next
	// attempt, with no restart. One length before and after the initial sync:
	// a permission revoked from a running fleet is the same refused request
	// on the same clock, and cluster_up reports the held cluster as down for
	// the whole interval (see handleWatchError). The preflight that runs
	// before the informer is built holds a refused cluster on the same clock
	// (see awaitPermitted): a permission is a permission whichever request
	// discovers it missing.
	forbiddenRetryInterval = 10 * time.Minute

	// preflightResource and the two verbs are what the preflight asks the API
	// server about: the core Events list and watch the informer is about to
	// make, at the cluster scope, in that order. The list is asked first
	// because it is the first request the classic reflector makes and the
	// permission GKE's IAM names in its refusal; the watch is asked only once
	// the list is allowed, so a denied cluster costs one review per check,
	// not two. Both are required: the reflector's watch-list mode (see
	// newListWatch) streams the initial state through the watch and falls
	// back to the list only when that stream fails, so an identity granted
	// watch but not list would have been served there and is held here. That
	// grant shape does not occur in practice — every role template and IAM
	// role pairs the two — and the hold is the price of asking for the
	// permissions the informer is documented to need rather than the ones a
	// particular reflector mode happens to exercise.
	preflightResource  = "events"
	preflightListVerb  = "list"
	preflightWatchVerb = "watch"

	// preflightNoReason stands in for a review that came back denied with an
	// empty status.reason. Kubernetes RBAC never sets one, so this is what
	// the host cluster of every install prints when the pod's service account
	// lacks the grant: the line says what an empty reason means and what to
	// grant, rather than leaving the operator with a blank where the 403 it
	// replaces (see awaitPermitted) named both remediation paths.
	preflightNoReason = "no reason given (Kubernetes RBAC returns none; grant list and watch on events to this identity)"

	// preflightDeniedFormat is the one line a denied preflight logs per check:
	// cluster, resource, verb, the identity that was refused (see whoAmI),
	// hold, and the authorizer's reason, which on GKE names the missing IAM
	// permission.
	preflightDeniedFormat = "watcher: [%s] %s %s denied at preflight for %s, holding %s before the next check: %s"

	// directProfile is the Profile main.go gives the one cluster reached with
	// the process's own credential rather than as a Google identity (the
	// broker's, through the credential proxy, or the pod's without one); whoAmI
	// reads it to say which of the two was refused when the API server will not
	// name the identity itself. Through the broker the preflight's reviews are
	// refused before they are asked, so whoAmI is reached on a profile cluster
	// only without one.
	directProfile = "direct"
	// The two fallbacks whoAmI names in that case, and the shape it wraps
	// them in with the reason the identity could not be read.
	directIdentityFallback          = "the process's own credential (in a pod, its service account)"
	profileIdentityFallback         = "the pod's Google identity"
	preflightIdentityFallbackFormat = "%s (not named: SelfSubjectReview %s)"
	preflightIdentityEmpty          = "returned no username"
	// preflightInconclusiveFormat is the one line logged when the review
	// could not decide, before falling through to building the informer.
	preflightInconclusiveFormat = "watcher: [%s] preflight inconclusive, starting the informer anyway: %v"

	// marksRecordedFormat is the one line logged per list or watch-list
	// stream that carried cluster-autoscaler marks: the cluster, how many
	// were put on record ahead of the batch's delivery (see recordMark), and
	// which of the two sources brought them.
	marksRecordedFormat = "watcher: [%s] %d autoscaler mark(s) in the %s recorded ahead of its delivery"
	marksSourceList     = "list"
	marksSourceStream   = "watch-list stream"
	// pagedListPageSize is the page the list call asks for when the
	// reflector falls back from a watch-list stream to a list: a control
	// plane without the WatchList feature gate (off before 1.32 and at 1.33)
	// refuses sendInitialEvents, and a stream that fails falls back too.
	// client-go's reflector would collect every page of that list before the
	// queue saw one Event, so the whole backlog of a thousand-node cluster
	// sat in memory at once; listInPages dispatches each page and drops it,
	// so the backlog costs one page whatever the cluster holds. 500 is the
	// API server's own default page.
	pagedListPageSize = 500
	// pagedListResourceVersion is the resource version the paged list asks
	// at: empty, a quorum read served from etcd in pages. "0" would be served
	// from the watch cache, which ignores the limit and answers the whole
	// backlog in one response, which is the size this exists to bound.
	pagedListResourceVersion = ""
	// reasonSelectorFormat is the field selector the mark pass lists with,
	// one autoscaler reason at a time: a few objects a cluster, read before
	// the backlog so every mark is on record ahead of the FailedScheduling
	// events judged against it (see recordMark).
	reasonSelectorFormat = "reason=%s"
	// pagedListFormat and relistFormat are the one line each per paged list:
	// the first is the initial sync without a watch-list stream, the second a
	// list after the sync, which is the loop a slow batch can fall into and
	// which nothing logged before (client-go reports the fallback at V(4)).
	pagedListFormat = "watcher: [%s] listing Events in pages of %d: the API server served no watch-list stream (WatchList is off on control planes before 1.32 and at 1.33) or the stream failed"
	relistFormat    = "watcher: [%s] relisting Events in pages of %d after the initial sync: the watch could not be resumed or the watch-list stream failed"
	// restreamFormat is the watch-list path's relist: a second stream with
	// sendInitialEvents after the first delivered its backlog.
	restreamFormat = "watcher: [%s] re-streaming Events through a new watch-list stream after the initial sync: the watch could not be resumed"
	// initialEventsEndValue is the value the API server sets on the bookmark
	// annotation that ends a watch-list stream's initial events.
	initialEventsEndValue = "true"
	// deliveryQueueDepth is how many converted events may wait between the
	// controller that pops them off the reflector's queue and the goroutine
	// that dispatches them. The pop runs under the queue's lock, so a full
	// channel holds the reflector until the dispatcher catches up — the
	// pressure a slow daemon exerts lands on the watch connection rather than
	// on this process's heap. Sized for a burst, not a backlog: a 1,900-node
	// cluster's initial list is tens of thousands of events, nearly all of
	// which the filter drops in microseconds.
	deliveryQueueDepth = 1024
	// syncTrackerName names what Run's sync tracker waits for, in the
	// tracker's own Name().
	syncTrackerName = "initial Event list delivered"
)

// preflightVerbs is the order the preflight asks in (see preflightResource).
var preflightVerbs = [...]string{preflightListVerb, preflightWatchVerb}

// eventDispatcher represents the callback target for processed events.
// Decoupled into an interface to allow injecting mock implementations in tests.
type eventDispatcher interface {
	Dispatch(ctx context.Context, ev TriageEvent)
	// RecordScaleUpMark puts a cluster-autoscaler verdict on record without
	// forwarding, counting or logging it, and reports whether the event was
	// admitted as one. The watcher calls it for every mark a list or
	// watch-list stream carries, before the informer delivers any of that
	// batch (see recordMark); the same event reaches Dispatch when the batch
	// is delivered, where it is counted once and logged via the per-pod
	// repeat-throttled scale-up mark memo.
	RecordScaleUpMark(ev TriageEvent) bool
}

// errorHandlerOnce guards registration of the client-go error handler.
// runtime.ErrorHandlers is a process-global slice that client-go reads while
// informers are running, so registering from each Run call would both append
// duplicates — logging every informer error once per call — and, if Run is
// ever entered concurrently, race on the slice header.
var errorHandlerOnce sync.Once

// watcher manages one cluster's client-go reflector loop. It converts each
// Event the reflector lists or watches — a creation or a repeat alike — to a
// TriageEvent payload, forwards it to the eventDispatcher, and keeps no copy:
// there is no informer store behind it, because nothing in this binary reads
// an Event back once it has been dispatched (the dedup and scale-up memos
// hold their own bounded entries), and a store would otherwise grow with the
// event backlog of every watched cluster for no reader.
type watcher struct {
	client kubernetes.Interface
	// watchClient opens the Events watch: cluster.WatchClient, or client when
	// that is nil (see targetCluster.WatchClient and watchConfig).
	watchClient kubernetes.Interface
	dispatcher  eventDispatcher
	cluster     targetCluster
	// forbiddenHold is the wait applied by handleWatchError after a 403 and by
	// awaitPermitted after a denied preflight; it is forbiddenRetryInterval
	// everywhere except tests, which shorten it.
	forbiddenHold time.Duration
	// gate bounds how many clusters receive their initial Event state at
	// once (see listGate). Shared across every watcher in the process; nil
	// admits everything.
	gate *listGate

	// onWatching is Run's callback, kept on the watcher so that
	// handleWatchError and the watch func of the ListWatch can report a
	// transition from their own goroutines. Nil until Run is entered.
	onWatching func(watching bool)
	// onRelist is called, from the reflector's goroutine, each time the
	// reflector lists the cluster's Events again after the initial sync: a
	// watch it could not resume, or a watch-list stream that failed. Nil
	// reports nothing.
	onRelist func()
	// deliveries and tracker are Run's delivery channel and sync tracker,
	// kept on the watcher so listInPages, which runs on the reflector's
	// goroutine, can hand each page's Events to the same delivery goroutine
	// the queue feeds and count them toward the same sync. Set in Run before
	// the reflector starts.
	deliveries chan delivery
	tracker    *synctrack.SingleFileTracker
	// backlogDone, guarded by stateMu, is set once a paged list or a
	// watch-list stream has delivered the cluster's whole backlog; a list or
	// stream that starts after that is a relist, whether or not Run has seen
	// the sync yet (synced is Run's goroutine's view and can lag).
	backlogDone bool
	// The watch state, guarded by stateMu: synced is set once Run's
	// WaitForCacheSync has returned, held while a 403 has the reflector
	// waiting and no watch has succeeded since, and watching is the last
	// value reported through onWatching. Two flags rather than one because
	// the reflector and Run observe the initial sync on different goroutines:
	// the reflector can have its first watch refused before Run has seen the
	// list complete, and the caller has to hear the same sequence either way
	// (see markSynced). stateMu is held across the onWatching call so that
	// transitions reach the callback in the order they happened; a gauge set
	// from them must end on the latest state, and an atomic flag alone would
	// not order the calls.
	stateMu  sync.Mutex
	synced   bool
	held     bool
	watching bool
	// broken is set while the reflector's last list or watch failed for a
	// reason other than a 403 (an unreachable API server, a bad credential,
	// a partition: client-go retries those on its own backoff and tells
	// nobody) and cleared by the next list or watch that succeeds. It is
	// reported through onWatching like held is, so a caller that reads
	// "watching" as "events are being delivered" is told when they are not.
	broken bool
}

// newWatcher constructs a watcher. There is no resync period: a resync
// re-fires every object a store holds, and this watcher holds none.
func newWatcher(client kubernetes.Interface, dispatcher eventDispatcher, cluster targetCluster) *watcher {
	watchClient := cluster.WatchClient
	if watchClient == nil {
		watchClient = client
	}
	return &watcher{
		client:        client,
		watchClient:   watchClient,
		dispatcher:    dispatcher,
		cluster:       cluster,
		forbiddenHold: forbiddenRetryInterval,
	}
}

// Run asks whether this identity may list and watch Events on the cluster,
// holds until it may (see awaitPermitted), then starts the reflector, the
// delivery goroutine and blocks until ctx is cancelled. Returns any startup error
// (e.g., initial list failure, or ctx cancelled while held at preflight);
// shutdown-path errors are logged but not returned so callers can distinguish
// "startup failed, restart me" from "clean shutdown."
//
// onWatching is called with true once the initial list has completed, with
// false when a 403 Forbidden takes the cluster out of that state (see
// handleWatchError), and with true again when a later attempt succeeds. It
// fires once per transition, never twice with the same value, and never
// before the initial list has completed: a cluster held at preflight or from
// its first list never hears anything. The call is made from a reflector
// goroutine, so it must not block.
func (w *watcher) Run(ctx context.Context, onWatching func(watching bool)) error {
	w.onWatching = onWatching
	if err := w.awaitPermitted(ctx); err != nil {
		return err
	}
	// The reflector lists and watches into a DeltaFIFO, the controller pops
	// each delta and process hands the Event to the delivery goroutine, which
	// converts and dispatches it. That is the whole pipeline: no indexer, no
	// shared informer, so an Event is referenced by this process only between
	// the reflector receiving it and the dispatcher returning. Add and Update
	// both reach dispatch — an Update is the API server bumping an Event's
	// Count / LastTimestamp when the kubelet reports a repeat, and each one is
	// another observation feeding the dedup window's LastSeen. Deletions are
	// dropped: an Event expiring says nothing about whether its incident is
	// resolved, and a tombstone must not trigger an investigation.
	//
	// The pop runs under the queue's lock, so a process that blocks on a full
	// delivery channel also blocks the reflector's next Add or Replace. That is
	// deliberate: the back-pressure of a slow daemon goes to the watch, where
	// the API server buffers, instead of into an unbounded buffer here.
	//
	// The sync keeps the shared informer's meaning: it is reported once every
	// Event of the initial list has been dispatched and the dispatcher has
	// returned, which is what the handler registration's HasSynced waited for
	// before. The same client-go tracker does it here — Start as an initial
	// Event is handed to delivery, Finished once it has been dispatched,
	// UpstreamHasSynced once the queue has popped its initial batch — so
	// cluster_up and the no-cluster-synced exit in main.go still say that
	// events have reached the daemon, not merely this process.
	deliveries := make(chan delivery, deliveryQueueDepth)
	queue := cache.NewDeltaFIFOWithOptions(cache.DeltaFIFOOptions{Transformer: stripManagedFields})
	tracker := synctrack.NewSingleFileTracker(syncTrackerName)
	w.deliveries, w.tracker = deliveries, tracker
	controller := cache.New(&cache.Config{
		Queue:                        queue,
		ListerWatcher:                w.newListWatch(),
		ObjectType:                   &corev1.Event{},
		WatchErrorHandlerWithContext: w.handleWatchError,
		Process: func(obj any, isInInitialList bool) error {
			deltas, ok := obj.(cache.Deltas)
			if !ok {
				log.Printf("watcher: unexpected object type on pop: %T", obj)
				return nil
			}
			for _, delta := range deltas {
				ev, ok := eventFromDelta(delta)
				if !ok {
					continue
				}
				if isInInitialList {
					tracker.Start()
				}
				select {
				case deliveries <- delivery{event: ev, initial: isInInitialList}:
				case <-ctx.Done():
					return nil
				}
			}
			return nil
		},
	})
	// Report client-go's internal errors ("unknown object type in
	// cache" on shutdown, where cache.HandleCrash trips over
	// ctx.Done races) through our logger too. Note this appends to
	// runtime.ErrorHandlers rather than replacing it, so klog's
	// default UnhandledError line still fires alongside ours: the
	// slice ships with logError already in it and handleError runs
	// every entry. apimachinery v0.36 has no SetErrorHandlers, and
	// assigning the slice directly would drop the rate-limiting
	// backoff handler that sits beside logError. The default panic
	// handler still fires for real crashes. Registered once per
	// process — see errorHandlerOnce.
	errorHandlerOnce.Do(func() {
		runtime.ErrorHandlers = append(runtime.ErrorHandlers, func(_ context.Context, err error, _ string, _ ...any) {
			log.Printf("watcher: informer error: %v", err)
		})
	})

	// One delivery goroutine per cluster, so a cluster's events reach its
	// dispatcher in the order the API server handed them over, which the
	// dedup window and the scale-up marks both rely on.
	// Run joins it before returning, so a caller that deletes the cluster's
	// gauge series once Run has returned (clusterSet.stop) is behind the
	// last dispatch that could write one.
	delivered := make(chan struct{})
	defer func() { <-delivered }()
	go func() {
		defer close(delivered)
		for {
			select {
			case <-ctx.Done():
				return
			case d := <-deliveries:
				w.dispatch(ctx, d.event)
				if d.initial {
					tracker.Finished()
				}
			}
		}
	}()
	// The queue's own checker tells the tracker when the initial batch has
	// been popped, as the shared informer's listener learns it from the
	// same checker; process cannot ask the queue itself, because the pop
	// holds the queue's lock while process runs. The queue counts an item
	// as popped before process starts it, so there is a moment in which the
	// last initial Event is neither started nor finished and the tracker
	// could read as synced one Event early; client-go's listener has the
	// same moment, and it only matters if every earlier Event has already
	// been dispatched, which is the state the sync is about to report.
	go func() {
		select {
		case <-queue.HasSyncedChecker().Done():
			tracker.UpstreamHasSynced()
		case <-ctx.Done():
		}
	}()
	go controller.RunWithContext(ctx)
	// WaitForCacheSync blocks until the initial list has been delivered in
	// full (see the tracker above). Nothing downstream depends on the wait —
	// the queue and the one delivery goroutine fix the order events reach the
	// dispatcher whether or not Run is still here — but what follows it does:
	// markSynced, and through it cluster_up and the no-cluster-synced exit in
	// main.go.
	if !cache.WaitForCacheSync(ctx.Done(), tracker.HasSynced) {
		return fmt.Errorf("watcher: cache sync failed (reflector stopped before initial list completed)")
	}
	// Only now is this cluster actually being watched. Everything before here
	// is a cluster we are *trying* to watch: WaitForCacheSync has no timeout
	// and the reflector retries a failed initial list forever, so an
	// unreachable API server, a bad CA, or a missing events permission blocks
	// on the line above indefinitely rather than returning an error. Callers
	// that want to know whether a cluster is live have to be told, because
	// they cannot infer it from Run having not returned.
	w.markSynced()
	<-ctx.Done()
	return nil
}

// awaitPermitted runs the preflight and holds the cluster until it passes: a
// denied verb logs one line and waits forbiddenHold, or until ctx is done,
// before asking again. Nothing is built for a held cluster — no reflector, no
// cache, no retry loop — so a fleet where every cluster refuses the list is
// one line per cluster in the first second of the process and one more per
// cluster per hold, with the reason the authorizer gave, instead of a hold
// discovered from inside the reflector's retry. A cluster granted during the
// hold is picked up on the next check, with no restart, which is the same
// contract handleWatchError keeps after the informer is up.
//
// The preflight is advisory: a review that cannot be made at all (an
// authorizer that does not answer SelfSubjectAccessReview, a stripped
// system:basic-user) or that the authorizer could not decide (a webhook
// outage; see preflight) is logged once and the informer is built exactly as
// it would have been without the preflight, so this can only make
// a denied cluster quieter, never withhold one the reflector would have
// watched. It is also blind to a permission revoked after it ran; that is
// handleWatchError's path. Nothing is reported through onWatching from here:
// the caller has not heard true yet, and a held cluster is exactly the
// "never synced" a cluster_up of 0 already means.
//
// A cancelled ctx during the hold returns an error, as a cancelled
// WaitForCacheSync does, so the caller sees the same "startup did not
// complete" for a cluster that was still held when the process stopped.
func (w *watcher) awaitPermitted(ctx context.Context) error {
	for {
		verb, reason, err := w.preflight(ctx)
		if err != nil {
			if ctx.Err() != nil {
				return fmt.Errorf("watcher: stopped during preflight: %w", ctx.Err())
			}
			log.Printf(preflightInconclusiveFormat, w.cluster.Name, err)
			return nil
		}
		if verb == "" {
			return nil
		}
		if reason == "" {
			reason = preflightNoReason
		}
		log.Printf(preflightDeniedFormat, w.cluster.Name, preflightResource, verb, w.whoAmI(ctx), w.forbiddenHold, reason)
		if !holdOrDone(ctx, w.forbiddenHold) {
			return fmt.Errorf("watcher: stopped while held at preflight (%s %s denied: %s): %w", preflightResource, verb, reason, ctx.Err())
		}
	}
}

// holdOrDone waits d, or until ctx is done, whichever comes first, and reports
// whether the hold ran its full length. Both holds go through here — the
// preflight's after a denial (awaitPermitted) and the reflector's after a 403
// (handleWatchError) — so the one clock and one contract the comments above
// promise cannot drift apart between two copies of the same select.
func holdOrDone(ctx context.Context, d time.Duration) bool {
	hold := time.NewTimer(d)
	defer hold.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-hold.C:
		return true
	}
}

// preflight asks the API server, one SelfSubjectAccessReview per verb in
// preflightVerbs, whether this identity may list and then watch Events at the
// cluster scope, stopping at the first refusal. It returns the refused verb
// and the review's status.reason, or an empty verb when both are allowed. An
// error means the question was not answered, not that the answer was no;
// awaitPermitted treats the two differently. A review that comes back not
// allowed with status.evaluationError set is an error here, not a refusal:
// the authorizer chain could not decide (a webhook authorizer, GKE's IAM
// among them, that cannot reach its backend), and the API server answers the
// list itself with a 500 in that state, not a 403, which the reflector
// retries on its default backoff. Holding on it would withhold a cluster the
// reflector would have been watching moments after the authorizer recovered.
//
// SelfSubjectAccessReview needs no grant of its own — system:basic-user binds
// it to system:authenticated — and on GKE it resolves through the same
// authorizer chain as the list itself, IAM included, so the reason it returns
// is the one the reflector would have been refused with.
func (w *watcher) preflight(ctx context.Context) (string, string, error) {
	for _, verb := range preflightVerbs {
		review := &authorizationv1.SelfSubjectAccessReview{
			Spec: authorizationv1.SelfSubjectAccessReviewSpec{
				ResourceAttributes: &authorizationv1.ResourceAttributes{
					Group:    "",
					Resource: preflightResource,
					Verb:     verb,
				},
			},
		}
		result, err := w.client.AuthorizationV1().SelfSubjectAccessReviews().Create(ctx, review, metav1.CreateOptions{})
		if err != nil {
			return "", "", fmt.Errorf("SelfSubjectAccessReview for %s %s: %w", verb, preflightResource, err)
		}
		if result.Status.Allowed {
			continue
		}
		if result.Status.EvaluationError != "" {
			return "", "", fmt.Errorf("SelfSubjectAccessReview for %s %s: authorizer could not decide: %s", verb, preflightResource, result.Status.EvaluationError)
		}
		return verb, result.Status.Reason, nil
	}
	return "", "", nil
}

// whoAmI names the identity the preflight was refused as, so the denial line
// can say who to grant the permission to. A held cluster never reaches the
// reflector, so that line replaces the 403 the operator used to read, which
// named the identity (`User "<gsa>@<project>.iam.gserviceaccount.com" cannot
// list resource "events"`); without it a denial with no reason, which is what
// RBAC returns, cannot be told apart between the pod's service account on the
// host cluster and its Google identity on a profile cluster, and the two are
// fixed in different places. The API server answers a SelfSubjectReview with
// the username it authenticated the caller as — the Google identity's email
// through GKE's authenticator, `system:serviceaccount:<ns>:<name>` for a
// service-account token — and system:basic-user grants that review as it
// does the access review. When it will not say (an older API server, a
// stripped basic-user role), the line falls back to which credential this
// cluster is reached with (see directProfile) and says why it could not do
// better. Asked only on a denial, so an allowed cluster pays nothing.
func (w *watcher) whoAmI(ctx context.Context) string {
	review, err := w.client.AuthenticationV1().SelfSubjectReviews().Create(ctx, &authenticationv1.SelfSubjectReview{}, metav1.CreateOptions{})
	var why string
	switch {
	case err != nil:
		why = err.Error()
	case review.Status.UserInfo.Username == "":
		why = preflightIdentityEmpty
	default:
		return review.Status.UserInfo.Username
	}
	source := profileIdentityFallback
	if w.cluster.Profile == directProfile {
		source = directIdentityFallback
	}
	return fmt.Sprintf(preflightIdentityFallbackFormat, source, why)
}

// newListWatch builds the informer's list and watch calls: the same
// Events(NamespaceAll).List and .Watch the informer factory would make,
// wrapped the same way so the reflector uses watch-list semantics against a
// real client and not against the fake one in tests, plus three hooks — a
// watch call that returns without error reports the cluster as watching
// again, a list that does ends a hold without reporting anything, and both
// put the cluster-autoscaler marks they carry on record before the informer
// delivers them (see recordMark).
//
// The watch call is the recovery signal rather than the list because it is
// the last request the reflector makes before events flow, whichever mode it
// is in. Under client-go's WatchListClient feature, on by default since 0.35,
// a recovered reflector streams its initial state through the watch call and
// may never call List at all; and in the classic mode an identity that may
// list but not watch would otherwise read as up for the instant between each
// relist and the refused watch that follows it.
//
// Both calls that bring a cluster's initial state into the process go through
// the gate (see listGate): the List holds a slot for the length of the call,
// and a watch opened with sendInitialEvents holds one until the bookmark that
// ends its initial events, or until the stream fails or is stopped before
// that. A watch without sendInitialEvents carries live events only and is not
// gated. A slot refused because ctx ended returns ctx's error, which is what
// the reflector sees from a cancelled request anyway.
func (w *watcher) newListWatch() cache.ListerWatcher {
	return cache.ToListWatcherWithWatchListSemantics(&cache.ListWatch{
		ListWithContextFunc: func(ctx context.Context, _ metav1.ListOptions) (k8sruntime.Object, error) {
			return w.listInPages(ctx)
		},
		WatchFuncWithContext: func(ctx context.Context, opts metav1.ListOptions) (watch.Interface, error) {
			initial := opts.SendInitialEvents != nil && *opts.SendInitialEvents
			release := func() {}
			if initial {
				var err error
				if release, err = w.gate.acquire(ctx); err != nil {
					return nil, err
				}
			}
			wi, err := w.watchClient.CoreV1().Events(metav1.NamespaceAll).Watch(ctx, opts)
			if err != nil {
				release()
				return wi, err
			}
			w.watchEstablished()
			if initial {
				// Counted once the server has accepted the stream: a reflector
				// with watch-list on asks for one first on every relist, and a
				// control plane without the gate refuses it before the paged
				// list, which counts that relist itself.
				if w.isRelist() {
					log.Printf(restreamFormat, w.cluster.Name)
					w.countRelist()
				}
				observe := w.markObserver()
				wi = gatedWatch(wi, func(in watch.Event) {
					observe(in)
					if in.Type == watch.Bookmark && isInitialEventsEnd(in.Object) {
						w.backlogDelivered()
					}
				}, release)
			}
			return wi, nil
		},
	}, w.client)
}

// markSynced records that the initial list has completed and reports it. Run
// calls it once WaitForCacheSync returns, which is on Run's goroutine and so
// may come after the reflector has already had the watch that follows the
// list refused: in that case the caller hears true and then false here, the
// same two reports in the same order as when the 403 lands after Run has seen
// the sync. The cluster did complete its list either way, so the caller's
// count of synced clusters — and the no-cluster-synced exit in main.go built
// on it — is the same whichever goroutine got there first.
func (w *watcher) markSynced() {
	w.stateMu.Lock()
	defer w.stateMu.Unlock()
	w.synced = true
	w.reportLocked(true)
	if w.held || w.broken {
		w.reportLocked(false)
	}
}

// listCompleted is the list func's hook: a list that returned without error
// ends the hold a refused list began, but reports nothing, because the watch
// that follows is the signal (see newListWatch). Without it a cluster held
// from its first list and then granted both permissions would be reported as
// synced, held and recovered within the space of the watch call whenever Run
// saw the list complete before the reflector opened the watch.
func (w *watcher) listCompleted() {
	w.stateMu.Lock()
	defer w.stateMu.Unlock()
	w.held = false
	w.broken = false
}

// isRelist reports whether a paged list or watch-list stream about to start
// is a second delivery of the cluster's backlog: Run has seen the sync, or
// an earlier list or stream completed its backlog (backlogDelivered).
func (w *watcher) isRelist() bool {
	w.stateMu.Lock()
	defer w.stateMu.Unlock()
	return w.synced || w.backlogDone
}

// backlogDelivered records that the whole backlog has been handed to the
// delivery goroutine: the paged list's last page, or the bookmark that ends a
// watch-list stream's initial events.
func (w *watcher) backlogDelivered() {
	w.stateMu.Lock()
	defer w.stateMu.Unlock()
	w.backlogDone = true
}

// countRelist reports a relist to the metrics hook, when one is installed.
func (w *watcher) countRelist() {
	if w.onRelist != nil {
		w.onRelist()
	}
}

// markBroken records a list or watch failure that is not a 403. Reported as
// not watching once synced, as a hold is; nothing is held, since client-go's
// own backoff is retrying, and the next successful list or watch clears it.
func (w *watcher) markBroken() {
	w.stateMu.Lock()
	defer w.stateMu.Unlock()
	w.broken = true
	if w.synced {
		w.reportLocked(false)
	}
}

// markHeld records a 403 from the list or the watch. Before the initial list
// has completed there is nothing to report — the caller has not heard true
// yet — and markSynced picks the state up if the list completes meanwhile.
func (w *watcher) markHeld() {
	w.stateMu.Lock()
	defer w.stateMu.Unlock()
	w.held = true
	if w.synced {
		w.reportLocked(false)
	}
}

// watchEstablished is the watch func's hook: a watch call that returned
// without error ends any hold. Before the initial list has completed it only
// clears the flag — the first successful watch is opened before
// WaitForCacheSync returns, and Run reports that one — so the caller's first
// true still means "initial list complete" as it always has. After the sync
// it reports the transition back to watching that ends a hold.
func (w *watcher) watchEstablished() {
	w.stateMu.Lock()
	defer w.stateMu.Unlock()
	w.held = false
	w.broken = false
	if w.synced {
		w.reportLocked(true)
	}
}

// reportLocked reports a transition through onWatching, once per change. A
// repeat of the current state is dropped, so the informer's many watch calls
// and repeated holds cost the caller nothing. Caller holds stateMu.
func (w *watcher) reportLocked(watching bool) {
	if w.watching == watching {
		return
	}
	w.watching = watching
	if w.onWatching != nil {
		w.onWatching(watching)
	}
}

// handleWatchError is the informer's watch error handler. The reflector calls
// it synchronously from its retry loop, after a list or watch failed and
// before the backoff that precedes the next attempt, so time spent in here is
// added to the retry interval. That is the lever this uses: a 403 Forbidden,
// from the list or from the watch, before or after the initial sync, holds
// the reflector for forbiddenHold, or until the informer is stopped,
// whichever comes first. Every other error goes to the default handler
// unchanged and retries on the default backoff. The reflector wraps the list
// error with %w and passes the watch error through as is, so
// apierrors.IsForbidden sees the StatusError either way; a client-go that
// stopped wrapping would fall back to the default path, which is the pre-hold
// behaviour rather than a new failure.
//
// A cluster that has already synced is reported as not watching before the
// hold starts, and as watching again by the first watch call that succeeds
// afterwards (see newListWatch), so cluster_up reads 0 for the whole hold
// rather than 1 for a cluster whose events are up to forbiddenHold stale.
// That is what lets the hold apply after the sync at all: an identity whose
// permission is revoked mid-run, or that may list but not watch, gets the
// same treatment as one that never had it, because the operator who edited
// the binding did not make that distinction and cannot see it. A cluster
// whose list is refused never syncs, so nothing is reported for it: it stays
// at 0, WaitForCacheSync in Run stays blocked, and the no-cluster-synced exit
// in main.go still fires when every cluster is held from the start.
//
// One log line per attempt, and the default handler is skipped for the held
// 403 so klog's "Failed to watch" and the runtime.ErrorHandlers echo of it
// stay quiet too.
func (w *watcher) handleWatchError(ctx context.Context, r *cache.Reflector, err error) {
	if !apierrors.IsForbidden(err) {
		w.markBroken()
		cache.DefaultWatchErrorHandler(ctx, r, err)
		return
	}
	w.markHeld()
	log.Printf("watcher: [%s] events forbidden, holding %s before the next attempt: %v", w.cluster.Name, w.forbiddenHold, err)
	holdOrDone(ctx, w.forbiddenHold)
}

// stripManagedFields is the queue's transformer: it drops managedFields from
// every object before it is queued. An Event's managedFields are a copy of
// its own field paths and are read by nothing here, and the queue holds a
// whole initial batch until the delivery goroutine has popped it, so the
// bytes saved are multiplied by the backlog of the largest cluster. An object
// the accessor cannot read (a DeletedFinalStateUnknown) is queued as it is.
func stripManagedFields(obj any) (any, error) {
	if accessor, err := meta.Accessor(obj); err == nil {
		accessor.SetManagedFields(nil)
	}
	return obj, nil
}

// eventFromDelta returns the Event a delta should deliver, or ok=false when it
// carries nothing to dispatch. A Deleted delta is dropped: an Event expiring
// says nothing about whether its incident is resolved, and dispatching the
// tombstone would feed the dedup window or open a card for a fault the API
// server merely stopped remembering (see Run). Anything whose object is not a
// *corev1.Event — a DeletedFinalStateUnknown, or a type confusion — is logged
// and dropped too.
func eventFromDelta(delta cache.Delta) (*corev1.Event, bool) {
	if delta.Type == cache.Deleted {
		return nil, false
	}
	ev, ok := delta.Object.(*corev1.Event)
	if !ok {
		log.Printf("watcher: unexpected object type on %s: %T", delta.Type, delta.Object)
		return nil, false
	}
	return ev, true
}

// delivery is one Event on its way from the controller's pop to the
// dispatcher, flagged when it belongs to the initial list the sync waits on.
type delivery struct {
	event   *corev1.Event
	initial bool
}

// dispatch converts a *corev1.Event to the internal TriageEvent
// shape and hands it to the dispatcher. Extracted so both AddFunc
// and UpdateFunc share one code path. The watcher's own cluster name
// is stamped onto the event here, at the point where the source is
// unambiguous.
func (w *watcher) dispatch(ctx context.Context, ev *corev1.Event) {
	w.dispatcher.Dispatch(ctx, toTriageEvent(ev, w.cluster))
}

// recordMark puts a cluster-autoscaler mark on record ahead of the informer
// delivering it, and reports whether the event was one. The informer delivers
// a list in an order that puts a pod's FailedScheduling ahead of the
// TriggeredScaleUp or NotTriggerScaleUp recorded against it: a plain list is
// served in name order, which for one pod is creation order, and a watch-list
// stream is handed to the reflector's queue in map order. Judged as they
// arrive, the FailedScheduling would be decided before its mark was on record
// and open a card for a pod that scheduled while the watcher was not
// watching. That is true of the initial list and of every relist after a
// watch the reflector could not resume — a 410 after a disconnect longer
// than the watch cache retains, an API server upgrade, the hold after a 403
// (handleWatchError) — and client-go flags only the first of those as the
// initial list, so a guard on delivery would cover the restart and not the
// relist. The marks are therefore recorded off the list or the stream itself,
// as the API server hands it to the reflector, which is before the queue is
// replaced and so before any of the batch reaches delivery.
// Recording keeps the latest mark by event time and is idempotent, so the
// informer delivering the same mark afterwards changes nothing; the
// dispatcher counts it once and logs it via the per-pod repeat-throttled mark memo.
func (w *watcher) recordMark(ev *corev1.Event) bool {
	if scaleUpVerdictFor(ev.Reason) == scaleUpNone {
		return false
	}
	return w.dispatcher.RecordScaleUpMark(toTriageEvent(ev, w.cluster))
}

// listInPages is the informer's list call. The reflector reaches it only
// when it has no watch-list stream: the control plane refused
// sendInitialEvents (WatchList off, before 1.32 and at 1.33) or the stream
// failed, and on every relist after a watch it could not resume. client-go's
// own list collects every page before the queue sees one Event, so the whole
// backlog of a thousand-node cluster is in memory at once; this lists the
// pages itself, hands each page's Events to the delivery goroutine and drops
// it, and returns an empty list carrying the first page's resource version
// for the reflector to watch from. The queue's initial batch is then empty,
// and the sync tracker counts the pages' Events instead, so Run's sync still
// means every Event of the backlog has been dispatched.
//
// The marks come first: a field-selected list per autoscaler reason puts
// every TriggeredScaleUp and NotTriggerScaleUp on record before the first
// page is delivered, which is what recordMark needs and what the single
// collected list gave for free. The gate slot is held across both passes, as
// the watch-list slot is held to the bookmark. The mark passes and the data
// pass are separate snapshots, seconds apart: a mark written between them
// is not on record when its pod's FailedScheduling is delivered, but a pod
// the autoscaler ruled on seconds ago has been pending for seconds, and the
// count backstop and the minimum span hold its event until the mark, which
// the data pass or the watch delivers after it, has been recorded.
//
// A page that fails returns the error to the reflector. A 410 on a continue
// token, a snapshot the API server has compacted under a slow batch, makes
// the reflector list again at once, from the start, inside the same list
// call; only a second failure reaches its backoff. The Events already
// dispatched reach the dispatcher again then, as a relist's Events always
// did, and the dedup window takes them.
func (w *watcher) listInPages(ctx context.Context) (k8sruntime.Object, error) {
	release, err := w.gate.acquire(ctx)
	if err != nil {
		return nil, err
	}
	defer release()
	relist := w.isRelist()
	if relist {
		log.Printf(relistFormat, w.cluster.Name, pagedListPageSize)
		w.countRelist()
	} else {
		log.Printf(pagedListFormat, w.cluster.Name, pagedListPageSize)
	}

	recorded := 0
	for _, reason := range scaleUpMarkReasons {
		opts := metav1.ListOptions{FieldSelector: fmt.Sprintf(reasonSelectorFormat, reason)}
		if _, err := w.eachEventPage(ctx, opts, func(ev *corev1.Event) error {
			// The selector is the API server's to honour; a server that
			// answers the whole backlog instead (client-go's fake does) must
			// not have each mark recorded once per pass.
			if ev.Reason != reason {
				return nil
			}
			if w.recordMark(ev) {
				recorded++
			}
			return nil
		}); err != nil {
			return nil, err
		}
	}
	if recorded > 0 {
		log.Printf(marksRecordedFormat, w.cluster.Name, recorded, marksSourceList)
	}

	resourceVersion, err := w.eachEventPage(ctx, metav1.ListOptions{}, func(ev *corev1.Event) error {
		if !relist {
			w.tracker.Start()
		}
		select {
		case w.deliveries <- delivery{event: ev, initial: !relist}:
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	})
	if err != nil {
		return nil, err
	}
	w.backlogDelivered()
	w.listCompleted()
	return &corev1.EventList{ListMeta: metav1.ListMeta{ResourceVersion: resourceVersion}}, nil
}

// eachEventPage lists the cluster's Events in pages of pagedListPageSize at
// pagedListResourceVersion, with opts' field selector, and calls fn on each
// Event with its managedFields stripped (as the queue's transformer strips
// them). It returns the first page's resource version, the snapshot every
// later page continues from, which is where a watch resumes.
func (w *watcher) eachEventPage(ctx context.Context, opts metav1.ListOptions, fn func(*corev1.Event) error) (string, error) {
	opts.Limit = pagedListPageSize
	opts.ResourceVersion = pagedListResourceVersion
	var resourceVersion string
	for {
		list, err := w.client.CoreV1().Events(metav1.NamespaceAll).List(ctx, opts)
		if err != nil {
			return "", err
		}
		if resourceVersion == "" {
			resourceVersion = list.ResourceVersion
		}
		// The whole page first, then the calls: a page is held until its
		// last Event has been handed over, and a server that ignores the
		// limit answers the whole backlog as one page.
		for i := range list.Items {
			list.Items[i].SetManagedFields(nil)
		}
		for i := range list.Items {
			if err := fn(&list.Items[i]); err != nil {
				return "", err
			}
		}
		if list.Continue == "" {
			return resourceVersion, nil
		}
		opts.Continue = list.Continue
	}
}

// recordMarksFromStream wraps a watch opened with sendInitialEvents, which is
// how the reflector's watch-list mode replaces the list, and records each mark
// as it streams in (see recordMark). The reflector hands the initial events
// to the reflector's queue only once the bookmark that ends them has arrived,
// so every mark is on record before any of the batch is delivered; the count
// is logged at that bookmark. Events pass through unchanged and in order.
func (w *watcher) recordMarksFromStream(wi watch.Interface) watch.Interface {
	return observeWatch(wi, w.markObserver())
}

// markObserver is the per-stream observer recordMarksFromStream installs,
// on its own so gatedWatch can compose it with the slot release on one
// forwarding layer rather than stacking a second.
func (w *watcher) markObserver() func(watch.Event) {
	recorded := 0
	return func(in watch.Event) {
		switch in.Type {
		case watch.Added, watch.Modified:
			if ev, ok := in.Object.(*corev1.Event); ok && w.recordMark(ev) {
				recorded++
			}
		case watch.Bookmark:
			if recorded > 0 && isInitialEventsEnd(in.Object) {
				log.Printf(marksRecordedFormat, w.cluster.Name, recorded, marksSourceStream)
				recorded = 0
			}
		}
	}
}

// isInitialEventsEnd reports whether a bookmark is the one the API server
// annotates as ending a watch-list stream's initial events.
func isInitialEventsEnd(obj k8sruntime.Object) bool {
	m, err := meta.Accessor(obj)
	if err != nil {
		return false
	}
	return m.GetAnnotations()[metav1.InitialEventsAnnotationKey] == initialEventsEndValue
}

// observedWatch forwards a watch's events unchanged and in order, calling
// observe on each before it is forwarded, on a goroutine of its own.
// watch.Filter would do the same but sends on an unbuffered channel with no
// way out, so a reflector that stops the watch with an event in flight would
// leave that goroutine blocked for the life of the process; this one selects
// on its own stop as well.
type observedWatch struct {
	incoming watch.Interface
	result   chan watch.Event
	stop     chan struct{}
	stopOnce sync.Once
	// ended is closed once the forwarding goroutine has returned, whether
	// because the upstream closed or because Stop was called: the signal a
	// holder of something tied to the stream's life (gatedWatch's slot) waits
	// on without draining result.
	ended chan struct{}
}

func observeWatch(wi watch.Interface, observe func(watch.Event)) *observedWatch {
	ow := &observedWatch{incoming: wi, result: make(chan watch.Event), stop: make(chan struct{}), ended: make(chan struct{})}
	go func() {
		defer close(ow.ended)
		defer close(ow.result)
		for ev := range wi.ResultChan() {
			observe(ev)
			select {
			case ow.result <- ev:
			case <-ow.stop:
				return
			}
		}
	}()
	return ow
}

func (ow *observedWatch) ResultChan() <-chan watch.Event { return ow.result }

// Stop stops the upstream watch and releases the forwarding goroutine.
func (ow *observedWatch) Stop() {
	ow.stopOnce.Do(func() { close(ow.stop) })
	ow.incoming.Stop()
}

// toTriageEvent flattens a *corev1.Event to the internal payload
// shape. Timestamps prefer LastTimestamp (kubelet-set); fall back
// to EventTime / CreationTimestamp per k8s API convention.
// clusterName identifies the source cluster and is stamped onto the
// event so it reaches InjectPayload and the metric labels.
func toTriageEvent(ev *corev1.Event, cluster targetCluster) TriageEvent {
	first := ev.FirstTimestamp.Time
	if first.IsZero() {
		first = ev.EventTime.Time
	}
	if first.IsZero() {
		first = ev.CreationTimestamp.Time
	}
	// Series is where events.k8s.io/v1 recorders keep the repeat: kubelet and
	// cluster-autoscaler bump LastTimestamp and Count on the core/v1 object,
	// but upstream kube-scheduler records through the new API, on which the
	// first occurrence is EventTime and every repeat lands on Series. Read
	// through to the core/v1 shape the informer lists, that is a Count of
	// zero and a LastTimestamp of zero with the live values on Series, and no
	// Series at all until the first repeat. Without these fallbacks every
	// event of a series would read as count zero — which the count debounces
	// pass through as "this emitter does not count" — and, once it had
	// repeated, as last seen at its first occurrence. An event with EventTime
	// set and no Series is that first occurrence, one sighting, and is counted
	// as one rather than left at the fail-open zero; the debounce that would
	// hold a legacy emitter's first event holds this one too.
	last := ev.LastTimestamp.Time
	if last.IsZero() && ev.Series != nil {
		last = ev.Series.LastObservedTime.Time
	}
	if last.IsZero() {
		last = ev.EventTime.Time
	}
	if last.IsZero() {
		last = ev.CreationTimestamp.Time
	}
	count := int(ev.Count)
	if count == 0 && ev.Series != nil {
		count = int(ev.Series.Count)
	}
	if count == 0 && !ev.EventTime.IsZero() {
		count = 1
	}

	// The event references its target via InvolvedObject.
	// InvolvedObject.UID is what we key dedup on.
	uid := string(ev.InvolvedObject.UID)

	// ControllerRef: for a Pod, the owning workload is on the Pod's
	// OwnerReferences, which the event does not carry. It is filled
	// after the filter and dedup admit the event (dispatcher.Dispatch,
	// ownerResolver), so a dropped event costs no Pod read.
	controllerRef := ""

	return TriageEvent{
		Key: EventKey{
			UID:    uid,
			Reason: ev.Reason,
		},
		Cluster:       cluster.Name,
		Project:       cluster.ProjectID,
		Location:      cluster.Location,
		Autopilot:     cluster.Autopilot,
		Namespace:     ev.InvolvedObject.Namespace,
		KindOfObject:  ev.InvolvedObject.Kind,
		Name:          ev.InvolvedObject.Name,
		Container:     ev.InvolvedObject.FieldPath,
		Message:       truncateMessage(ev.Message),
		FirstSeen:     first,
		LastSeen:      last,
		ControllerRef: controllerRef,
		Node:          nodeFromSource(ev),
		Labels:        labelsFromMeta(ev.ObjectMeta),
		Count:         count,
		Type:          ev.Type,
		Reporter:      reporterFromEvent(ev),
	}
}

// reporterFromEvent names the component that recorded an event. The legacy
// recorder sets Source.Component and, since client-go copies the source onto
// the newer fields as well, ReportingController to the same name; an
// events.k8s.io/v1 recorder sets only ReportingController. Read through the
// core/v1 shape the informer lists, that is Source.Component when present and
// ReportingController otherwise.
func reporterFromEvent(ev *corev1.Event) string {
	if ev.Source.Component != "" {
		return ev.Source.Component
	}
	return ev.ReportingController
}

// truncateMessage caps the payload's message field. K8s event
// messages are supposed to be small but we've seen kubelet emit
// multi-KB stack traces; playbook skills don't need more than a
// few hundred bytes to categorize.
func truncateMessage(msg string) string {
	const max = 2048
	if len(msg) <= max {
		return msg
	}
	return msg[:max] + "... [truncated by k8s-event-watcher]"
}

// nodeFromSource pulls the node name out of an Event's Source or
// ReportingController fields, whichever the API server populated.
func nodeFromSource(ev *corev1.Event) string {
	if ev.Source.Host != "" {
		return ev.Source.Host
	}
	if ev.ReportingInstance != "" {
		return ev.ReportingInstance
	}
	return ""
}

// labelsFromMeta returns a shallow copy of the event's own labels
// (not the involved object's — that would require an extra API
// call). Empty when no labels are set.
func labelsFromMeta(m metav1.ObjectMeta) map[string]string {
	if len(m.Labels) == 0 {
		return nil
	}
	out := make(map[string]string, len(m.Labels))
	for k, v := range m.Labels {
		out[k] = v
	}
	return out
}
