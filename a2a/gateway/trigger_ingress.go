package gateway

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The trigger ingress (#4685, Track 2; docs/designs/scheduling-on-profiles.md
// section 3): an unattended source asks the elected gateway for a task on
// lib.TriggerSubmitSubject(source), request/reply. The callout binds the
// subject's source to the caller's identity, so the source is trusted here
// and nothing in the request is. The gateway checks the request, caps each
// trigger's rate, mints the task's root grant with the trigger bound
// (capability.Entry.Trigger), writes the same trigger into the envelope's
// authority block (Authority.Trigger), records the run and its delivery on
// the trigger's own conversation, publishes the submission on the profile's
// unattended intake, and answers with the task's id or a refusal.
//
// An event source (#6572) submits the same way, with a trigger named
// <source>/<kind> and no schedule, and only for a kind the install admits
// (TriggerEventKinds, empty by default). Each run has its own conversation,
// trigger:<key>, and each kind its own rate bucket.
//
// Only a source the callout grants publish on the subject can reach it: the
// operator, as the schedule source, unless A2A_AGENT_SCHEDULES is "false"
// (#5617).
// No event source has that grant yet.

const (
	// triggerSubmitWildcard is every source's submission subject.
	triggerSubmitWildcard = lib.TriggerSubmitSubjectPrefix + "*" + lib.TriggerSubmitSubjectSuffix
	// triggerStatusWildcard is every source's status query subject.
	triggerStatusWildcard = lib.TriggerSubmitSubjectPrefix + "*" + lib.TriggerStatusSubjectSuffix
	// triggerStopWildcard is every source's stop subject.
	triggerStopWildcard = lib.TriggerSubmitSubjectPrefix + "*" + lib.TriggerStopSubjectSuffix
	// triggerConversationPrefix opens a trigger's own conversation key:
	// trigger:<source>/<namespace>/<name>.
	triggerConversationPrefix = "trigger:"
	// triggerRequesterBackend and triggerRequesterVerifiedBy are the
	// requester stamp's backend and how the source was verified: the
	// callout bound the subject to an unattended source's ServiceAccount.
	triggerRequesterBackend    = capability.TriggerRequesterBackend
	triggerRequesterVerifiedBy = "unattended-ksa"
	// triggerAudienceKind is the audience kind of a trigger's task: no
	// conversation reads it as it runs.
	triggerAudienceKind = "unattended"
	// DefaultTriggerRatePerHour is each trigger's cap when the config sets
	// none: twelve an hour, so a schedule every five minutes runs every
	// time (#5635).
	DefaultTriggerRatePerHour = 12
	// DefaultTriggerEventRatePerHour is each admitted event kind's cap when
	// the config sets none (#6572): above the largest daily alert quota the
	// session store applies to one kind before it asks for a triage, so one
	// day's alerts pass in a burst and a runaway source is held to the cap
	// on each kind the install admits.
	DefaultTriggerEventRatePerHour = 30
	// triggerLimiterMax bounds the limiter's map: past it, a full bucket
	// (one that would admit at once anyway) is dropped first.
	triggerLimiterMax = 4096
	// triggerIngressRetry is the wait before retrying a failed subscribe.
	triggerIngressRetry = 5 * time.Second
	// triggerTaskIDHex is the hex width of a task id derived from an
	// idempotency key, the width lib.NewTaskID mints.
	triggerTaskIDHex = 16

	// triageProfileName is the AgentProfile the event watcher's and the
	// drift detector's own triage runs go to: rendered by the chart only
	// with spec.harness.tuning.triage.watcherSubmit on
	// (charts/kube-agents/templates/profiles.yaml), and a name the chart
	// refuses in profiles.custom. The rule below holds for any profile of
	// this name, whoever applied it.
	triageProfileName = "triage"
)

// triageProfileTriggers are the only triggers a run on triageProfileName is
// taken from: each watcher's source with its own kinds, and the triage
// source with the stall watch's kind, as the operator admits
// them (A2A_TRIGGER_EVENT_KINDS, platformagent_triage_watchers.go). A
// trigger's name is bound to the source it arrived on (validateEventSubmit),
// so each entry is taken only from its own source.
// An AgentProfile has no field that says which triggers it takes, so this is
// the one profile the ingress holds to a list: a schedule, an alert route or
// any other event source naming it is refused, whatever its card's tiers say.
var triageProfileTriggers = []string{"event-watcher/k8s-event", "event-watcher/ccc-stockout", "drift-detector/gitops-drift", "triage/stall-watch"}

// startTriggerIngress subscribes the elected gateway to every source's
// submission subject, retrying a failed subscribe as the directory does, for
// as long as the term's ctx lives.
func (g *Gateway) startTriggerIngress(ctx context.Context) {
	g.startTriggerStop(ctx)
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isTriggerSubscriptionRefusal(err) {
			select {
			case denied <- struct{}{}:
			default:
			}
		}
	})
	go func() {
		defer remove()
		for {
			// A refusal from a previous attempt's subscriptions is spent.
			select {
			case <-denied:
			default:
			}
			sub, err := g.client.SubscribeCore(triggerSubmitWildcard, func(m *nats.Msg) {
				// Answered only on the source's own reply namespace
				// (lib.TriggerReplySubject): a submission naming any other
				// reply subject is dropped before anything is started, so
				// no answer, and no task, goes where the source can't read.
				source, err := lib.ParseTriggerSubmitSubject(m.Subject)
				if err != nil || !lib.ValidTriggerReplySubject(source, m.Reply) {
					g.log.Info("trigger submission dropped: no reply subject in the source's namespace", "subject", m.Subject)
					return
				}
				reply := g.handleTriggerSubmit(ctx, m.Subject, m.Data)
				if data, err := json.Marshal(reply); err == nil {
					if err := m.Respond(data); err != nil {
						g.log.Warn("trigger submission reply failed", "subject", m.Subject, taskAttr(reply.TaskID), "err", err)
					}
				}
			})
			if err == nil {
				status, serr := g.client.SubscribeCore(triggerStatusWildcard, func(m *nats.Msg) {
					source, err := lib.ParseTriggerStatusSubject(m.Subject)
					if err != nil || !lib.ValidTriggerReplySubject(source, m.Reply) {
						g.log.Info("trigger status query dropped: no reply subject in the source's namespace", "subject", m.Subject)
						return
					}
					if data, err := json.Marshal(g.handleTriggerStatus(ctx, m.Subject, m.Data)); err == nil {
						if err := m.Respond(data); err != nil {
							g.log.Warn("trigger status reply failed", "subject", m.Subject, "err", err)
						}
					}
				})
				if serr != nil {
					sub.Stop()
					err = serr
				} else {
					// A refused SUB arrives after the flush, as an async
					// permissions violation (the bus hasn't loaded the
					// gateway's trigger grants yet, say, on an upgrade that
					// rolled the gateway first). A server reload doesn't
					// revive a refused subscription, so drop both and
					// subscribe again after the retry wait.
					select {
					case <-ctx.Done():
						sub.Stop()
						status.Stop()
						return
					case <-denied:
						sub.Stop()
						status.Stop()
						err = errTriggerSubscriptionRefused
					}
				}
			}
			g.log.Warn("trigger ingress subscription failed; retrying", "err", err, "in", triggerIngressRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(triggerIngressRetry):
			}
		}
	}()
}

// errTriggerSubscriptionRefused is the retry's reason when the server refused
// a trigger subscription after accepting the SUB.
var errTriggerSubscriptionRefused = errors.New("the server refused a trigger subscription (permissions violation)")

// isTriggerSubscriptionRefusal reports whether err is the server refusing a
// subscription on the trigger subjects. nats.go hands these with a nil
// subscription, so the subject comes from the error text.
func isTriggerSubscriptionRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, "Permissions Violation")) &&
		strings.Contains(text, "Subscription to \"a2a.trigger.") && !strings.Contains(text, "Subscription to \""+triggerStopWildcard+"\"")
}

// isTriggerStopSubscriptionRefusal reports whether err is the server refusing
// the stop subscription, which is retried on its own.
func isTriggerStopSubscriptionRefusal(err error) bool {
	if err == nil {
		return false
	}
	text := err.Error()
	return (errors.Is(err, nats.ErrPermissionViolation) || strings.Contains(text, "Permissions Violation")) &&
		strings.Contains(text, "Subscription to \""+triggerStopWildcard+"\"")
}

// startTriggerStop subscribes the elected gateway to every source's stop
// subject (#6052), on its own retry loop: the stop grant is newer than the
// submit and status ones, so a bus that hasn't loaded it yet refuses this
// subscription alone, and submissions and status queries carry on meanwhile.
func (g *Gateway) startTriggerStop(ctx context.Context) {
	denied := make(chan struct{}, 1)
	remove := g.client.OnAsyncError(func(err error) {
		if isTriggerStopSubscriptionRefusal(err) {
			select {
			case denied <- struct{}{}:
			default:
			}
		}
	})
	go func() {
		defer remove()
		for {
			select {
			case <-denied:
			default:
			}
			sub, err := g.client.SubscribeCore(triggerStopWildcard, func(m *nats.Msg) {
				source, err := lib.ParseTriggerStopSubject(m.Subject)
				if err != nil || !lib.ValidTriggerReplySubject(source, m.Reply) {
					g.log.Info("trigger stop dropped: no reply subject in the source's namespace", "subject", m.Subject)
					return
				}
				if data, err := json.Marshal(g.handleTriggerStop(ctx, m.Subject, m.Data)); err == nil {
					if err := m.Respond(data); err != nil {
						g.log.Warn("trigger stop reply failed", "subject", m.Subject, "err", err)
					}
				}
			})
			if err == nil {
				select {
				case <-ctx.Done():
					sub.Stop()
					return
				case <-denied:
					sub.Stop()
					err = errTriggerSubscriptionRefused
				}
			}
			g.log.Warn("trigger stop subscription failed; retrying", "err", err, "in", triggerIngressRetry)
			select {
			case <-ctx.Done():
				return
			case <-time.After(triggerIngressRetry):
			}
		}
	}()
}

// triggerRefused is a refusal reply, logged with the trigger it was for.
func (g *Gateway) triggerRefused(trigger, reason, detail string) lib.TriggerSubmitReply {
	g.log.Info("trigger submission refused", lib.LogKeyTrigger, trigger, "reason", reason, "detail", detail)
	return lib.TriggerSubmitReply{Refused: &lib.TriggerRefusal{Reason: reason, Detail: detail}}
}

// handleTriggerSubmit answers one submission.
func (g *Gateway) handleTriggerSubmit(ctx context.Context, subject string, data []byte) lib.TriggerSubmitReply {
	source, err := lib.ParseTriggerSubmitSubject(subject)
	if err != nil {
		return g.triggerRefused("", lib.TriggerRefusedInvalid, err.Error())
	}
	var s lib.TriggerSubmit
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&s); err != nil {
		return g.triggerRefused("", lib.TriggerRefusedInvalid, "the submission is not well-formed")
	}
	if _, err := dec.Token(); err != io.EOF {
		return g.triggerRefused("", lib.TriggerRefusedInvalid, "the submission has data after its object")
	}
	if err := lib.ValidateTriggerSubmit(source, s); err != nil {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, err.Error())
	}
	// A schedule's trigger identity is schedule/<name>, with no namespace in
	// it: the grant, the report stream it binds and the rate cap all key on
	// it. A built-in schedule lives in the install's own namespace (one
	// PlatformAgent per cluster, which owns them), so a schedule anywhere
	// else is refused, and two namespaces never share a trigger. An event
	// trigger names no schedule; it must be a kind the install admits.
	event := source != lib.TriggerSourceSchedule
	switch {
	case event && !slices.Contains(g.cfg.TriggerEventKinds, s.Trigger.Name):
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "event trigger "+s.Trigger.Name+" is not one this install admits")
	case !event && (g.cfg.Namespace == "" || s.Schedule.Namespace != g.cfg.Namespace):
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "schedule "+s.Schedule.Namespace+"/"+s.Schedule.Name+" is not in the install's namespace")
	}
	// The triage profile takes the triggers on triageProfileTriggers and
	// nothing else,
	// whoever applied a profile of that name. Checked before the key's
	// record is read: a retry of a run admitted before this rule (on a
	// hand-made profile named triage) is refused too, not answered.
	if s.Profile == triageProfileName && !slices.Contains(triageProfileTriggers, s.Trigger.Name) {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "trigger "+strconv.Quote(s.Trigger.Name)+" from source "+strconv.Quote(source)+" may not run on profile "+triageProfileName+", which takes runs only from the "+strings.Join(triageProfileTriggers, ", ")+" triggers")
	}
	// A triage submission (source lib.TriageTriggerSource, which only the
	// gateway publishes) carries no prompt: it is held to the scheduled
	// script run it names, and its prompt is derived from that run's own
	// requests, never taken from the submission (triageOriginCheck). It
	// takes this check in place of the schedule check, and every gate below.
	if source == lib.TriageTriggerSource {
		prompt, reason, detail := g.triageOriginCheck(ctx, s)
		if reason != "" {
			return g.triggerRefused(s.Trigger.Name, reason, detail)
		}
		s.Prompt = prompt
	}
	key := triggerConversationKey(source, s.Schedule)
	bucket := key
	if event {
		// An event run is its own conversation, so its delivery and
		// active task are its own and its key is answered for as long as
		// the record lives; its kind is its rate bucket.
		key = triggerConversationPrefix + s.IdempotencyKey
		bucket = triggerConversationPrefix + s.Trigger.Name
	}
	// One submission at a time per trigger, and the relay's batches for its
	// tasks wait on the same lock (relayBatch): the record read here is the
	// one written back, and a fast executor's terminal finds its TaskRef.
	lock := g.lockSession(key)
	lock.Lock()
	defer lock.Unlock()

	rec, err := g.reg.Get(ctx, key)
	if err != nil {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedUnavailable, "the trigger's record could not be read")
	}
	// A run already on the bus under this key is that run, answered with its
	// task before any directory check: it needs nothing from the directory,
	// and a new leader that hasn't read DIRECTORY yet, or a profile deleted
	// since, would otherwise answer its retry profile_unknown in place of
	// the task it started.
	if run := rec.triggerRun(s.IdempotencyKey); run != nil && run.Published {
		return lib.TriggerSubmitReply{TaskID: run.Task}
	}
	// So is one published within the key record's 24 hours whose run has
	// since left TriggerRuns. A run still in TriggerRuns, pending, is
	// published again below instead.
	if rec.triggerRun(s.IdempotencyKey) == nil {
		if task, ok := rec.triggerKeyTask(s.IdempotencyKey, time.Now()); ok {
			return lib.TriggerSubmitReply{TaskID: task}
		}
	}
	// A schedule's run, new or pending, is held to the AgentSchedule it
	// names (schedule_check.go): it exists, its origin is the submission's,
	// it says everything the operator builds the submission from (profile,
	// script, prompt, skills, parameters, delivery, deadline, turn cap and
	// a user schedule's creator, or a migrated schedule's marks, its lack of
	// a creator and Accepted), and a slot isn't the suspended schedule's. A run already published is
	// answered above, so a schedule deleted since still gets its task back.
	if !event && g.cfg.ScheduleCheck {
		if reason, detail := scheduleCheck(g.schedules, s, time.Now()); reason != "" {
			return g.triggerRefused(s.Trigger.Name, reason, detail)
		}
	}
	// A pending run (recorded, its publish unmarked) is published again as
	// its first submission asked, with the profile, request and route its
	// grant was minted for: a retry naming another profile is refused, and
	// the rest of a retry's request is replaced by the pinned one before the
	// checks below. A retry from another origin is refused below, where a
	// user run's creator and tier are checked against the run's. A run
	// recorded before the request was pinned is refused: nothing says what
	// its grant was minted for.
	if run := rec.triggerRun(s.IdempotencyKey); run != nil {
		if run.Request == nil {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "the key's pending run was recorded before its request was kept, so it is not published again; resubmit under a new idempotency key")
		}
		if s.Profile != run.Request.Profile {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "the key's pending run was minted for another profile")
		}
		s = run.Request.apply(s)
		// With the schedule check on, the schedule must still say what the
		// run was minted from: a schedule edited since refuses the pending
		// run, and its next slot runs what it says now.
		if !event && g.cfg.ScheduleCheck {
			if reason, detail := scheduleCheck(g.schedules, s, time.Now()); reason != "" {
				return g.triggerRefused(s.Trigger.Name, reason, "the key's pending run no longer matches its schedule: "+detail)
			}
		}
	}
	// A thread delivery posts into a thread the gateway opened, and only
	// from a source the install trusts for it (notify_threads.go). Checked
	// after the key's own run is answered: a retry of a run already started
	// gets its task, whatever the home channel, the source list or the
	// thread's record say now. A pending run publishes the delivery pinned
	// at its first submission, which took this check, so its retry's own
	// delivery needs none; a pending run recorded before the delivery was
	// pinned publishes the retry's, so that retry takes it.
	if pending := rec.triggerRun(s.IdempotencyKey); s.Delivery.Mode == lib.ScheduleDeliveryThread && (pending == nil || pending.Delivery == nil) {
		if reason, detail := g.threadDeliveryRefusal(ctx, source, s.Delivery); reason != "" {
			return g.triggerRefused(s.Trigger.Name, reason, detail)
		}
		// The triage source is held to the standard of one an apply acts
		// on (lib.IncidentApplySources, once it is added), so only a
		// triage trigger may name it (triageIncidentRefusal checks it again where
		// the row is written).
		if s.Delivery.IncidentSource == lib.IncidentSourceTriage && !lib.TriageIncidentTrigger(s.Trigger.Name) {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "trigger "+s.Trigger.Name+" may not name incident source "+lib.IncidentSourceTriage)
		}
	}
	// The tier the run goes at: for a built-in schedule or an event, the
	// unattended-mode tier the profile's card lists (the built-in unattended,
	// or a Tier resource of that mode, #9769), set below once the card is
	// read; for a migrated schedule (#9880) the built-in unattended alone;
	// for a user schedule (#5624) its creator's, resolved now by the lookup
	// that person's own turn takes (tierFor), never unattended.
	// A creator with no identity the install still accepts
	// (creatorAccepted) is refused, and not retried; nothing falls back to
	// a wider tier.
	tier := capability.TierUnattended
	var creator *TaskRequester
	user := s.Trigger.Origin == lib.TriggerOriginUser
	// A migrated schedule's run (#9880) goes at unattended, as a built-in's
	// does, with its own trigger and no run claims: the schedule check held
	// it to an accepted, creatorless schedule with both provenance marks, and
	// the PlatformAgent must say the provenance policy is in place now.
	if s.Trigger.Origin == lib.TriggerOriginMigrated {
		if reason, detail := g.migratedRunRefusal(ctx); reason != "" {
			return g.triggerRefused(s.Trigger.Name, reason, detail)
		}
	}
	if user {
		// A user run carries its run claims, the scheduledRun marker the
		// broker's scheduled-work rule reads above all, or it doesn't run:
		// with the mint off, every user schedule is refused, first.
		if !g.cfg.MintRunClaims {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedRunClaimsOff, "user schedules run only while the gateway mints run claims (A2A_MINT_RUN_CLAIMS), and it doesn't")
		}
		creator = &TaskRequester{Backend: s.Creator.Backend, Subject: s.Creator.Subject}
		if !g.creatorAccepted(*s.Creator) {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedCreatorUnauthorized, "the schedule's creator no longer has an identity this install accepts")
		}
		t, err := g.tierFor([]TaskRequester{*creator}, false)
		if err != nil {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedTierNotAllowed, "the schedule's creator has no tier a run can take: "+err.Error())
		}
		if t == capability.TierUnattended || !capability.IsInteractiveProfileTier(t) {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedTierNotAllowed, "the schedule's creator is at tier "+string(t)+", which a user schedule's run can't take")
		}
		tier = t
	}
	card, ok := g.profiles.lookup(s.Profile)
	if !ok {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedProfileUnknown, "no profile "+s.Profile+" in the directory")
	}
	// A migrated run stays at the built-in unattended tier, the only tier
	// its credential is carried at (taskcred), so a profile whose
	// unattended mode is a Tier resource refuses it below rather than
	// minting a credential every reader refuses.
	if !user && s.Trigger.Origin != lib.TriggerOriginMigrated {
		// A profile that lists no unattended-mode tier is refused below as
		// it always was, at the built-in tier's name.
		if t := cardUnattendedTier(card); t != "" {
			tier = t
		}
	}
	if !cardAllowsTier(card, tier) {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedTierNotAllowed, "profile "+s.Profile+" does not allow the "+string(tier)+" tier")
	}
	// The same route every profile task takes (profileRouteFor): the
	// install's namespace scope, or a target the scope file admits; the
	// parameters the persona declares; a pin's tiers on its cluster. A
	// target that routes the task to another profile isn't this schedule's.
	// A scriptsOnly profile takes a run that names a script alone. A pending
	// run is published with the trigger its grant was minted with
	// (publishTriggerRun), not the retry's, so its script is the one held to
	// the card.
	script := s.Trigger.Script
	if run := rec.triggerRun(s.IdempotencyKey); run != nil && run.Trigger != nil {
		script = run.Trigger.Script
	}
	// A schedule or a trigger is no person, so its run is routed for no
	// author (profile-namespace-bound.md, "Decisions"); a user schedule's
	// creator sets the run's tier above, and is no author of the run either.
	// A project-shaped profile's target resolves for a built-in schedule's
	// own run alone (#6667, row 4): a user schedule's run and an event
	// trigger are refused it.
	route, err := g.scriptRouteFor(s.Profile, s.Parameters, tier, lib.SubmitKindTop, script, routeAuthors{BuiltinScheduleRun: builtinScheduleRun(s.Trigger)})
	if err != nil {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, err.Error())
	}
	// A user run reaches only a profile its creator's own delegation could:
	// the profile's per-backend allowlist, as a person's delegation to it is
	// checked (delegateEntryCheck), so the run is nothing wider than their turn.
	if user && !g.targetAllows(route.Profile, creator.Backend, creator.Subject) {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedCreatorUnauthorized, "the schedule's creator isn't on profile "+route.Profile+"'s allowlist")
	}
	if route.Profile != s.Profile {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "the submission's target routes to profile "+route.Profile+", not "+s.Profile)
	}
	// A run naming no cluster gets a report credential. The dispatcher mints
	// it at any unattended-mode tier and the broker checks that mode from its
	// tiers file, so a run at a Tier resource of that mode may name none. A
	// script run is the exception: the worker re-verifies its credential with
	// no tier table, so it takes one at the built-in tier alone, and a script
	// run at a Tier resource names a cluster or is refused here.
	if !user && tier != capability.TierUnattended && script != "" {
		if _, ok := scopeCluster(route.Scope); !ok {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedTierNotAllowed, "a script run at tier "+string(tier)+" must name a cluster; a script run that names none runs only at the built-in unattended tier")
		}
	}
	// A migrated run (#9880) gets no report credential, so with no cluster
	// the dispatcher refuses it at admission. It is refused here instead,
	// before a grant is minted or a task published that can only fail.
	if s.Trigger.Origin == lib.TriggerOriginMigrated {
		if _, ok := scopeCluster(route.Scope); !ok {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedTierNotAllowed, "a migrated schedule's run must name a cluster: it gets no report credential")
		}
	}

	// A run recorded but not yet published (its publish failed, or the
	// gateway stopped) is published again with the same grant and envelope
	// id, so the stream dedupes a publish that had in fact landed. It
	// takes the route checks above, since it does reach the dispatcher.
	// Neither it nor a published run mints or spends the rate budget.
	if run := rec.triggerRun(s.IdempotencyKey); run != nil {
		// A user run is published at the tier, and with the creator, its
		// grant was minted for. The checks above ran at the creator's tier
		// now; if that isn't the tier recorded (their membership changed
		// between attempts), the run is refused, never sent at the tier it
		// held before. Nor is a run minted for one origin sent for another.
		if user != (run.Creator != nil) || (run.Trigger != nil && run.Trigger.Origin != s.Trigger.Origin) {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "the key's pending run was minted for another origin")
		}
		if user && (run.Tier != string(tier) || *run.Creator != *creator) {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedTierNotAllowed, "the schedule's creator or their tier changed since this run was minted")
		}
		// A built-in run is held the same way to the unattended-mode tier
		// its grant was minted at (#9769), an empty record being the
		// built-in tier: the checks above ran at the card's tier now, and
		// the run is published at the recorded one.
		if recorded := cmp.Or(run.Tier, string(capability.TierUnattended)); !user && recorded != string(tier) {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedTierNotAllowed, "the profile's unattended-mode tier changed since this run was minted")
		}
		// The route, resolved again from the pinned request, is the one the
		// grant was minted for, or the run isn't sent: the task's record
		// holds its children to the scope it names.
		if route.Profile != run.Request.Profile || string(route.Scope) != run.Request.Scope {
			return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "the key's pending run no longer routes to the profile and scope its grant was minted for")
		}
		return g.publishTriggerRun(ctx, rec, s, route, *run)
	}

	limiter := g.triggerLimiterFor(event)
	if !limiter.allow(bucket, time.Now()) {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedRateLimited, "the trigger is over its rate cap")
	}
	// Every failure from here until the run is recorded hands the token back:
	// the attempt count, not the rate budget, is what bounds the retries of
	// one key (#5923), and it is kept in the record.
	refuse := func(reason, detail string) lib.TriggerSubmitReply {
		limiter.refund(bucket, time.Now())
		return g.triggerRefused(s.Trigger.Name, reason, detail)
	}
	if rec == nil {
		rec = &SessionRecord{Key: key, ContextID: "ctx-" + randHex(contextIDHexWidth), Kind: triggerAudienceKind, LastActivity: time.Now().UTC()}
		if err := g.reg.Create(ctx, rec); err != nil {
			if !errors.Is(err, ErrSessionExists) {
				return refuse(lib.TriggerRefusedUnavailable, "the trigger's record could not be written")
			}
			if rec, err = g.reg.Get(ctx, key); err != nil || rec == nil {
				return refuse(lib.TriggerRefusedUnavailable, "the trigger's record could not be read")
			}
		}
	}
	// The cap bucket's writes are create-only, so a key an earlier attempt
	// minted can't be minted again. The attempt is recorded before each mint
	// (TriggerPending), so a retry after a record-write failure or a restart
	// resumes there, and each failure costs one attempt. An attempt that was
	// never recorded as a run was never published (the run is recorded before
	// its publish), so the next attempt's task id is safe to use.
	trigger := &capability.Trigger{Name: s.Trigger.Name, Origin: s.Trigger.Origin, Stream: s.Trigger.Stream, Script: s.Trigger.Script}
	// A user schedule's run binds no trigger: its tier is its creator's, and
	// its grant carries the run claims instead, the creator as requester and
	// the schedule it belongs to, behind A2A_MINT_RUN_CLAIMS as every run
	// claim is. Never interactive: no human turn is at its root.
	var claims capability.RunClaims
	var scheduledRun string
	if user {
		trigger = nil
		scheduledRun = s.Schedule.Namespace + "/" + s.Schedule.Name
		if g.cfg.MintRunClaims {
			claims = capability.RunClaims{
				Requester:    &capability.Requester{Backend: creator.Backend, Subject: creator.Subject},
				ScheduledRun: &capability.ScheduledRun{Origin: lib.ScheduledRunOriginUser, Schedule: scheduledRun},
			}
		}
	}
	attempt := rec.TriggerPending[s.IdempotencyKey].Attempt
	var run TriggerRun
	for {
		if attempt >= triggerMintAttempts {
			g.log.Error("trigger run out of mint attempts", lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, "idempotencyKey", s.IdempotencyKey, "attempts", attempt)
			return refuse(lib.TriggerRefusedUnavailable, "the run's task grants could not be minted")
		}
		taskID := triggerTaskID(s.IdempotencyKey, attempt)
		if p, ok := rec.TriggerPending[s.IdempotencyKey]; !ok || p.Attempt != attempt {
			rec.setTriggerPending(s.IdempotencyKey, TriggerPendingRun{Attempt: attempt, Task: taskID})
			if err := g.reg.Put(ctx, rec); err != nil {
				g.log.Error("trigger attempt write failed", "conversation", rec.Key, lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, "err", err)
				return refuse(lib.TriggerRefusedUnavailable, "the trigger's record could not be written")
			}
		}
		minted, err := g.mintTriggerGrant(ctx, taskID, capability.Entry{
			Tier:         tier,
			Scope:        route.Scope,
			Profile:      route.Profile,
			Delegate:     profileGrantDelegate,
			Trigger:      trigger,
			Requester:    claims.Requester,
			ScheduledRun: claims.ScheduledRun,
		})
		if err == nil {
			delivery := s.Delivery
			run = TriggerRun{Key: s.IdempotencyKey, Task: taskID, Capability: &minted, CorrelationID: "corr-" + randHex(contextIDHexWidth), Trigger: trigger, Delivery: &delivery, Request: triggerRunRequest(s, route)}
			if user {
				run.Tier, run.Creator, run.ScheduledRun, run.RunClaims = string(tier), creator, scheduledRun, authorityRunClaims(claims)
			} else if tier != capability.TierUnattended {
				// A built-in run at a Tier resource of the unattended mode
				// (#9769) is published again at the tier its grant names.
				// At the built-in tier the record stays as before.
				run.Tier = string(tier)
			}
			break
		}
		if isMintedAlready(err) {
			// The next attempt is recorded before anything else, so a retry
			// never mints this one again, even once the cap is reached.
			g.log.Warn("trigger task grant already minted by an unrecorded attempt; minting the next", lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID)
			attempt++
			rec.setTriggerPending(s.IdempotencyKey, TriggerPendingRun{Attempt: attempt, Task: triggerTaskID(s.IdempotencyKey, attempt)})
			if err := g.reg.Put(ctx, rec); err != nil {
				g.log.Error("trigger attempt write failed", "conversation", rec.Key, lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, "err", err)
				return refuse(lib.TriggerRefusedUnavailable, "the trigger's record could not be written")
			}
			continue
		}
		g.log.Error("trigger task capability mint failed", lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, "err", err)
		return refuse(lib.TriggerRefusedUnavailable, "the task's grant could not be minted")
	}

	// Recorded, pending, before its publish: a retry after anything below
	// fails publishes this run again rather than minting another.
	// The key record goes in the same write: a publish whose mark write
	// fails leaves the run unmarked, and once newer runs push it out of
	// TriggerRuns the key must still answer with this task. Answering an
	// unpublished run's key with its task fails closed (the reconciler reads
	// it as lost).
	delete(rec.TriggerPending, s.IdempotencyKey)
	rec.addTriggerRun(run)
	rec.recordTriggerKey(run.Key, run.Task, time.Now(), g.triggerKeysKept())
	if err := g.reg.Put(ctx, rec); err != nil {
		// A write that failed but landed refunds a token it used: the retry
		// republishes the recorded run without spending one. That lets one
		// run past the cap per such failure, never a second task for the key.
		g.log.Error("trigger record write failed", "conversation", rec.Key, lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, run.Task, correlationAttr(run.CorrelationID), "err", err)
		return refuse(lib.TriggerRefusedUnavailable, "the trigger's record could not be written")
	}
	return g.publishTriggerRun(ctx, rec, s, route, run)
}

// publishTriggerRun registers run where the relay looks, publishes its
// submission and marks it published. Called under the trigger's lock with
// run already recorded (pending) on rec.
func (g *Gateway) publishTriggerRun(ctx context.Context, rec *SessionRecord, s lib.TriggerSubmit, route *profileRoute, run TriggerRun) lib.TriggerSubmitReply {
	taskID := run.Task
	trigger := run.Trigger
	// A user schedule's run (run.Creator) binds no trigger. A built-in run
	// recorded before Trigger was kept has no Request either and is
	// refused before here; the rebuild from the submission is a fallback.
	if trigger == nil && run.Creator == nil {
		trigger = &capability.Trigger{Name: s.Trigger.Name, Origin: s.Trigger.Origin, Stream: s.Trigger.Stream, Script: s.Trigger.Script}
	}
	tier := capability.TierUnattended
	if run.Tier != "" {
		tier = capability.Tier(run.Tier)
	}
	authority := g.triggerAuthority(rec, s.Trigger.Name, trigger)
	// The run claims its grant binds, which the verifier holds the authority
	// block equal to.
	authority.RunClaims = run.RunClaims
	requester := TaskRequester{Backend: triggerRequesterBackend, Subject: s.Trigger.Name}
	if run.Creator != nil {
		// The creator is a user schedule's run's requester: the run claims
		// name them, and the tasks below copy them.
		requester = *run.Creator
	}
	now := time.Now()
	// The run's delivery, one copy that the conversation and the run's
	// entry both point at: the one pinned when the run was minted, or, on a
	// run recorded before Delivery was kept, the submission's.
	delivery := s.Delivery
	if run.Delivery != nil {
		delivery = *run.Delivery
	}
	// The run's entry on the record, written below. A run of a profile whose
	// card says it delegates carries the profiles the delegation would
	// accept from this entry and the width (profileTargetsParts, #6789), as
	// a profile task started from a turn does; any other run is submitted
	// as it was.
	// The profile and scope the record holds the task's children to are
	// the ones its grant was minted for: the pinned route. Every run that
	// reaches here has one (a new run pins it at mint, and a pending run
	// without one is refused); the route is the fallback all the same.
	addressee, scope := route.Profile, string(route.Scope)
	if run.Request != nil {
		addressee, scope = run.Request.Profile, run.Request.Scope
	}
	entry := TaskRef{
		ID: taskID, Addressee: addressee, CorrelationID: run.CorrelationID, Capability: run.Capability,
		Requester: &requester, Attribution: authority.Attribution(), StartedAt: now.UTC(),
		RootTaskID: taskID, Tier: string(tier), Request: capAsk(s.Prompt), ScheduledRun: run.ScheduledRun,
		Delivery: &delivery, TriggerStream: s.Trigger.Stream, TriggerOrigin: s.Trigger.Origin,
		// Its scope, recorded as a profile task's is: the scope its
		// children are held to when it fans out (#6744).
		Scope: scope,
		// The script of the run's recorded trigger, the one its grant was
		// minted with: what makes it a script run (TaskRef.TriggerScript).
		TriggerScript: triggerScript(trigger),
	}
	// The schedule's cap on the run's model turns rides the task, for the
	// worker to apply below its own (#8121).
	taskRoute := *route
	taskRoute.MaxTurns = s.MaxTurns
	// A script run's sweep first: it records the rounds the run is held to
	// and what it leaves out, which the targets part then advertises.
	sweepParts := g.scriptSweepParts(&entry, taskID)
	extra, page := g.profileTargetsPartsWithPage(rec, entry, taskID)
	// What the run's own page said of its listing, kept for the cause of a
	// run that stores no report: that page, not one built later.
	entry.ScopeListingUnavailable = page != nil && scopeListingUnavailable(*page)
	extra = append(extra, sweepParts...)
	// A run of the project planner (its tick) carries the project records
	// its prompt recalls, as a turn's task does (project_recall.go). The run
	// is its chain's root; a planner child delegated below it gets none.
	extra = append(extra, g.projectRecallParts(ctx, taskID, run.CorrelationID, route.Profile, route.Scope, tier, s.Prompt, run.Capability != nil, false)...)
	// A script run carries its built-in row's install settings (#10787),
	// which its script and every script child read from one file.
	if entry.TriggerScript != "" {
		extra = append(extra, g.scheduleSettingsParts(rec, taskID, run.CorrelationID)...)
	}
	payload, err := submissionPayload(triggerTaskText(s), taskID, rec.ContextID, &taskRoute, false, extra...)
	if err != nil {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "the task's message could not be built")
	}
	env, err := lib.NewMessageEnvelope(gatewayParty, taskID, rec.ContextID, run.CorrelationID, payload,
		lib.WithTo(lib.Party{Session: route.Profile}),
		lib.WithAuthority(authority.Render(run.Capability)),
		// The run's envelope id: a publish repeated inside the stream's
		// duplicate window is the stream's duplicate, not a second task.
		lib.WithEnvelopeID("env-"+taskID))
	if err != nil {
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedInvalid, "the task's envelope could not be built")
	}

	// Registered where the relay looks before the publish, as startTask
	// does, so the executor's first event finds its conversation.
	prevActive, prevTasks, prevDelivery := rec.ActiveTask, rec.Tasks, rec.Delivery
	rec.Delivery = &delivery
	rec.ActiveTask = &ActiveTask{TaskID: taskID, CorrelationID: run.CorrelationID, Ask: truncateRunes(s.Prompt, askCap),
		SubmittedAt: now, Capability: run.Capability}
	if !rec.hasTask(taskID) {
		rec.Tasks = append(append([]TaskRef(nil), rec.Tasks...), entry)
		if len(rec.Tasks) > taskHistoryCap {
			rec.Tasks = rec.Tasks[len(rec.Tasks)-taskHistoryCap:]
		}
	}
	// A submission is the trigger's turn: it keeps the record alive for the
	// reaper (sessionPruneDue) as an inbound message does a chat's.
	rec.LastActivity = now.UTC()
	rec.LastTaskActivity = now.UTC()
	if err := g.reg.Put(ctx, rec); err != nil {
		g.log.Error("trigger record write failed", "conversation", rec.Key, lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, correlationAttr(run.CorrelationID), "err", err)
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedUnavailable, "the trigger's record could not be written")
	}
	g.mu.Lock()
	g.taskSessions[taskID] = rec.Key
	g.relays[taskID] = &relayState{local: true}
	g.mu.Unlock()
	if err := g.reg.IndexTask(ctx, taskID, rec.Key); err != nil {
		g.log.Error("trigger task index write failed", lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, correlationAttr(run.CorrelationID), "err", err)
	}
	pubCtx, submitSpan := startSubmitSpan(ctx, env, route.Profile, string(tier), lib.SubmitKindTop, trigger)
	_, err = g.client.PublishSeq(pubCtx, lib.TaskSubmitSubject(route.Profile, string(tier), lib.SubmitKindTop, taskID), env, lib.WithResend())
	endSubmitSpan(submitSpan, err)
	if err != nil {
		g.log.Error("trigger task publish failed", lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, correlationAttr(run.CorrelationID), "err", err)
		g.mu.Lock()
		delete(g.taskSessions, taskID)
		delete(g.relays, taskID)
		g.mu.Unlock()
		// The run stays recorded, pending, for the retry to publish.
		rec.ActiveTask, rec.Tasks, rec.Delivery = prevActive, prevTasks, prevDelivery
		if err := g.reg.Put(ctx, rec); err != nil {
			g.log.Error("trigger record restore failed", "conversation", rec.Key, lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, correlationAttr(run.CorrelationID), "err", err)
		}
		return g.triggerRefused(s.Trigger.Name, lib.TriggerRefusedUnavailable, "the task could not be published")
	}
	// On the bus: a repeat of the key is now answered with the task. A
	// write that fails here leaves the run pending, and a repeat republishes
	// it under the same envelope id, which the stream dedupes inside its
	// window; the task id still goes back, so the reconciler holds it.
	rec.markTriggerRunPublished(run.Key)
	if err := g.reg.Put(ctx, rec); err != nil {
		g.log.Error("trigger run write failed", "conversation", rec.Key, lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, correlationAttr(run.CorrelationID), "err", err)
	}
	g.log.Info("trigger task started", lib.LogKeyTrigger, s.Trigger.Name, lib.LogKeyTriggerOrigin, s.Trigger.Origin, lib.LogKeyTask, taskID, correlationAttr(run.CorrelationID),
		lib.LogKeyProfile, route.Profile, lib.LogKeyTier, string(tier), "idempotencyKey", s.IdempotencyKey)
	return lib.TriggerSubmitReply{TaskID: taskID}
}

// handleTriggerStatus answers what state one of a schedule's tasks is in,
// for a task this gateway recorded on that schedule's trigger record and no
// other, so a source reads only the tasks it started. A recorded run with no
// events yet is submitted; a task the record no longer holds is not found,
// which the reconciler reads as Lost.
func (g *Gateway) handleTriggerStatus(ctx context.Context, subject string, data []byte) lib.TriggerStatusReply {
	refuse := func(reason, detail string) lib.TriggerStatusReply {
		return lib.TriggerStatusReply{Refused: &lib.TriggerRefusal{Reason: reason, Detail: detail}}
	}
	source, err := lib.ParseTriggerStatusSubject(subject)
	if err != nil {
		return refuse(lib.TriggerRefusedInvalid, err.Error())
	}
	var q lib.TriggerStatus
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&q); err != nil {
		return refuse(lib.TriggerRefusedInvalid, "the query is not well-formed")
	}
	if _, err := dec.Token(); err != io.EOF {
		return refuse(lib.TriggerRefusedInvalid, "the query has data after its object")
	}
	if err := lib.ValidateTriggerStatus(source, q); err != nil {
		return refuse(lib.TriggerRefusedInvalid, err.Error())
	}
	if g.cfg.Namespace == "" || q.Schedule.Namespace != g.cfg.Namespace {
		return refuse(lib.TriggerRefusedInvalid, "schedule "+q.Schedule.Namespace+"/"+q.Schedule.Name+" is not in the install's namespace")
	}
	rec, err := g.reg.Get(ctx, triggerConversationKey(source, q.Schedule))
	if err != nil {
		return refuse(lib.TriggerRefusedUnavailable, "the trigger's record could not be read")
	}
	var run *TriggerRun
	if rec != nil {
		for i := range rec.TriggerRuns {
			if rec.TriggerRuns[i].Task == q.TaskID {
				run = &rec.TriggerRuns[i]
			}
		}
	}
	if run == nil {
		return lib.TriggerStatusReply{Found: false}
	}
	var ref *TaskRef
	for i := range rec.Tasks {
		if rec.Tasks[i].ID == q.TaskID {
			ref = &rec.Tasks[i]
		}
	}
	if ref == nil || ref.Addressee == "" || !run.Published {
		return lib.TriggerStatusReply{Found: true, State: lib.StateSubmitted}
	}
	task, _, endedAt, err := g.replayForTerminalAt(ctx, ref.Addressee, q.TaskID)
	if err != nil || task == nil || task.State == "" {
		return lib.TriggerStatusReply{Found: true, State: lib.StateSubmitted}
	}
	reply := lib.TriggerStatusReply{Found: true, State: task.State, Terminal: task.Final}
	if task.Final && !endedAt.IsZero() {
		// When the stream stored the terminal, so the run's completion time
		// is its end and not when the operator asked.
		reply.EndedAt = endedAt.UTC().Format(time.RFC3339Nano)
	}
	// A completed run's task has no reason to record: only a run that ended
	// otherwise (failed, rejected, canceled) carries one. The run's record
	// can still fail a completed run below (scheduledCauseNoStoredReport).
	if task.Final && task.State != lib.StateCompleted && task.FinalMessage != nil {
		reply.Reason = runReasonToken(joinTextParts(task.FinalMessage.Parts))
	}
	if !task.Final {
		return reply
	}
	// How the run's report was delivered, from its SCHEDULED_REPORTS
	// record (scheduled_reports.go): omitted while there is none or it
	// can't be read, so the reconciler asks again.
	view, err := g.scheduledRunStatus(ctx, rec, q.TaskID)
	if err != nil {
		g.log.Warn("scheduled report status unreadable; the status reply omits it", lib.LogKeyTask, q.TaskID, correlationAttr(run.CorrelationID), "err", err)
	}
	// A run the gateway stopped (ref.Canceled) writes no record (relayTerminal:
	// its stop is its record), so there is nothing to wait for: it answers at
	// once, as any run did before the hold (#9145).
	expects := task.State == lib.StateCompleted && !ref.Canceled && g.expectsStoredReport(rec, *ref)
	if expects && (view == nil || view.Undecided) && g.triggerStatusHolds(endedAt) {
		// The operator settles a run's outcome on the first terminal
		// answer, and the relay's handling of the same terminal, which can
		// come later, decides whether the record fails it: a record not
		// yet written, or one a try that went back for want of time left
		// (it read the store, but the next try reads it again), has not
		// decided. So a run whose schedule stores its report answers not
		// yet terminal until its record has decided, for
		// triggerStatusHoldMax from the terminal at most; past that it
		// answers as any run does, so a record that never decides still
		// settles the run.
		return lib.TriggerStatusReply{Found: true, State: lib.StateWorking}
	}
	if view != nil {
		reply.Delivery, reply.DeliveryReason = view.Status, view.Reason
		if task.State == lib.StateCompleted && view.Cause != "" {
			// A completed run the record fails (scheduledCauseNoStoredReport):
			// the schedule records it failed, with the cause as its reason.
			reply.State, reply.Reason = lib.StateFailed, view.Cause
		}
		return reply
	}
	return reply
}

// triggerStatusHoldMax bounds how long after a run's terminal its status
// reply holds back the terminal for want of a decided record
// (handleTriggerStatus). It covers the relay's record retries
// (scheduledRecordAttempts, scheduledPostRetryDelay apart) and a try that
// went back for want of time, and stays inside the operator's grace past a
// run's deadline before it calls the run lost (agentScheduleLostGrace, five
// minutes) with two minutes to spare: a run's terminal comes by its
// deadline, so the hold never turns one lost. A record that decides later
// than this still records its cause, but the run has settled completed.
const triggerStatusHoldMax = 3 * time.Minute

// triggerStatusHolds reports whether a terminal the stream stored at endedAt
// is recent enough to hold back. A zero endedAt (none read) never holds.
func (g *Gateway) triggerStatusHolds(endedAt time.Time) bool {
	return !endedAt.IsZero() && g.scheduleClock().Sub(endedAt) < triggerStatusHoldMax
}

// triggerAuthority is the authority a trigger's task rides: the trigger as
// requester, its own conversation as audience, and the trigger the grant was
// minted with. The run's cancel rides the same.
func (g *Gateway) triggerAuthority(rec *SessionRecord, triggerName string, trigger *capability.Trigger) Authority {
	return Authority{
		Requester: AuthorityRequester{
			Principal:  g.ps.Hash("trigger:" + triggerName),
			Backend:    triggerRequesterBackend,
			Subject:    AuditSubject(triggerName),
			VerifiedBy: triggerRequesterVerifiedBy,
		},
		Audience: AuthorityAudience{Conversation: rec.Key, Kind: triggerAudienceKind},
		Trigger:  trigger,
	}
}

// handleTriggerStop ends one of a schedule's tasks (#6052), for a task this
// gateway recorded on that schedule's trigger record and no other, so a
// source stops only the tasks it started. It writes the task's cancel on its
// .in subject and its dispatcher stop record: a run still starting has its
// Job removed, and a running one is canceled. A task already ended, or one
// already stopped, writes nothing again.
func (g *Gateway) handleTriggerStop(ctx context.Context, subject string, data []byte) lib.TriggerStopReply {
	refuse := func(reason, detail string) lib.TriggerStopReply {
		return lib.TriggerStopReply{Refused: &lib.TriggerRefusal{Reason: reason, Detail: detail}}
	}
	source, err := lib.ParseTriggerStopSubject(subject)
	if err != nil {
		return refuse(lib.TriggerRefusedInvalid, err.Error())
	}
	var q lib.TriggerStop
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&q); err != nil {
		return refuse(lib.TriggerRefusedInvalid, "the stop is not well-formed")
	}
	if _, err := dec.Token(); err != io.EOF {
		return refuse(lib.TriggerRefusedInvalid, "the stop has data after its object")
	}
	if err := lib.ValidateTriggerStop(source, q); err != nil {
		return refuse(lib.TriggerRefusedInvalid, err.Error())
	}
	if g.cfg.Namespace == "" || q.Schedule.Namespace != g.cfg.Namespace {
		return refuse(lib.TriggerRefusedInvalid, "schedule "+q.Schedule.Namespace+"/"+q.Schedule.Name+" is not in the install's namespace")
	}
	key := triggerConversationKey(source, q.Schedule)
	// Under the trigger's lock, as a submission and the relay's batches are:
	// the cancel mark written back is on the record they read.
	lock := g.lockSession(key)
	lock.Lock()
	defer lock.Unlock()
	rec, err := g.reg.Get(ctx, key)
	if err != nil {
		return refuse(lib.TriggerRefusedUnavailable, "the trigger's record could not be read")
	}
	var run *TriggerRun
	if rec != nil {
		for i := range rec.TriggerRuns {
			if rec.TriggerRuns[i].Task == q.TaskID {
				run = &rec.TriggerRuns[i]
			}
		}
	}
	// Only a published run has a task to stop: a source learns a task id
	// from the answer to a submission that reached the bus.
	if run == nil || !run.Published {
		return lib.TriggerStopReply{Result: lib.TriggerStopUnknownRun}
	}
	ref, held := rec.TaskRefFor(q.TaskID)
	if !held {
		return lib.TriggerStopReply{Result: lib.TriggerStopUnknownRun}
	}
	if task, err := g.replayForTerminal(ctx, ref.Addressee, q.TaskID); err == nil && task != nil && task.Final {
		return lib.TriggerStopReply{Result: lib.TriggerStopAlreadyFinal}
	}
	if ref.Canceled {
		return lib.TriggerStopReply{Result: lib.TriggerStopStopped}
	}
	// The cancel's authority equals the grant's, as the run was published
	// with: a built-in run's trigger, or for a user schedule's run (#5624)
	// no trigger and the run claims its grant binds.
	var triggerName string
	var trigger *capability.Trigger
	switch {
	case run.Creator != nil:
		triggerName = source + "/" + q.Schedule.Name
	case run.Trigger != nil:
		triggerName, trigger = run.Trigger.Name, run.Trigger
	default:
		// A run recorded before its trigger was kept: the cancel's authority
		// has to equal the grant's trigger, which this record can't say.
		return refuse(lib.TriggerRefusedInvalid, "the run predates the record of its trigger; it ends at its deadline")
	}
	correlation := ref.CorrelationID
	if correlation == "" {
		correlation = run.CorrelationID
	}
	authority := g.triggerAuthority(rec, triggerName, trigger)
	authority.RunClaims = run.RunClaims
	env, err := lib.NewCancelEnvelope(gatewayParty, q.TaskID, rec.ContextID, correlation,
		lib.WithTo(lib.Party{Session: ref.Addressee}),
		lib.WithAuthority(authority.Render(run.Capability)))
	if err != nil {
		g.log.Error("trigger stop envelope build failed", lib.LogKeyTrigger, triggerName, lib.LogKeyTriggerOrigin, ref.TriggerOrigin, lib.LogKeyTask, q.TaskID, correlationAttr(correlation), "err", err)
		return refuse(lib.TriggerRefusedInvalid, "the cancel could not be built")
	}
	// The stop record first: the dispatcher reads that, not the cancel, for
	// a submission it still holds queued or a Job still starting, so it is
	// the half the stop exists for. Either publish failing is refused
	// unavailable with nothing marked, so the operator asks again and both
	// are sent again (the record is one per subject, and a second cancel for
	// the same task is answered as the first).
	if ref.Tier != "" {
		stopCtx, cancel := context.WithTimeout(ctx, dispatchStopWait)
		err := g.client.PublishDispatchStop(stopCtx, ref.Addressee, ref.ID)
		cancel()
		if err != nil {
			g.log.Error("trigger stop record publish failed", lib.LogKeyTrigger, triggerName, lib.LogKeyTriggerOrigin, ref.TriggerOrigin, lib.LogKeyTask, q.TaskID, correlationAttr(correlation), lib.LogKeyProfile, ref.Addressee, "err", err)
			return refuse(lib.TriggerRefusedUnavailable, "the stop record could not be published")
		}
	}
	if err := g.client.Publish(ctx, lib.TaskInSubject(ref.Addressee, q.TaskID), env); err != nil {
		g.log.Error("trigger stop cancel publish failed", lib.LogKeyTrigger, triggerName, lib.LogKeyTriggerOrigin, ref.TriggerOrigin, lib.LogKeyTask, q.TaskID, correlationAttr(correlation), "err", err)
		return refuse(lib.TriggerRefusedUnavailable, "the cancel could not be published")
	}
	rec.MarkCanceled(q.TaskID)
	if err := g.reg.Put(ctx, rec); err != nil {
		g.log.Error("trigger stop record write failed", "conversation", rec.Key, lib.LogKeyTrigger, triggerName, lib.LogKeyTriggerOrigin, ref.TriggerOrigin, lib.LogKeyTask, q.TaskID, correlationAttr(correlation), "err", err)
	}
	g.log.Info("trigger task stopped", "conversation", rec.Key, lib.LogKeyTrigger, triggerName, lib.LogKeyTriggerOrigin, ref.TriggerOrigin, lib.LogKeyTask, q.TaskID, correlationAttr(correlation), lib.LogKeyProfile, ref.Addressee)
	return lib.TriggerStopReply{Result: lib.TriggerStopStopped}
}

// triggerConversationKey is a trigger's own conversation:
// trigger:<source>/<namespace>/<name>.
func triggerConversationKey(source string, s lib.ScheduleRef) string {
	return triggerConversationPrefix + source + "/" + s.Namespace + "/" + s.Name
}

// unpostableTrigger reports whether conversation is a trigger's own, which
// no chat backend owns: the relay posts nothing there (a backend handed the
// key would refuse it, or worse, read it as one of its own). A schedule's
// result goes to the home channel, to its schedule's destination, into a
// thread the gateway opened in the home channel, or nowhere, by the record's
// Delivery and the operator's destinations table (deliverScheduledReport,
// from relayTerminal).
func (g *Gateway) unpostableTrigger(conversation string) bool {
	if !strings.HasPrefix(conversation, triggerConversationPrefix) {
		return false
	}
	g.log.Debug("nothing posted to a trigger's conversation", "conversation", conversation)
	return true
}

// triggerRunsKept bounds SessionRecord.TriggerRuns: a reconciler retries a
// slot only inside its starting deadline, so the recent runs are enough. It
// is taskHistoryCap, never more: a status query reads a run's addressee from
// the record's Tasks, which keeps that many, and a run kept here but trimmed
// there would answer "submitted" until the reconciler gave it up as lost.
const triggerRunsKept = taskHistoryCap

// triggerMintAttempts bounds the task ids one run may try, counting every
// attempt the record holds (TriggerPending), refunded or not: an earlier,
// unrecorded attempt leaves its grant key taken. Sixteen covers the
// reconciler's retries across one slot's starting deadline.
const triggerMintAttempts = 16

// triggerKeyTTL is how long a published run's key is answered with its task
// after the run has left TriggerRuns: longer than any reconciler's retries of
// one slot (#5617 asks for 24 hours).
const triggerKeyTTL = 24 * time.Hour

// triggerKeysKeptMin is the least TriggerKeys keeps whatever the clock does.
// The bound is a day of runs at the configured rate cap (triggerKeysKept), so
// no key a reconciler could still retry is evicted early.
const triggerKeysKeptMin = 512

// triggerPendingKept bounds TriggerPending: one entry per slot still being
// retried, which the reconciler keeps to one at a time per schedule (Forbid).
const triggerPendingKept = 64

// triggerKeysKept is how many published keys a trigger's record keeps: a
// day's worth at the rate cap, and at least triggerKeysKeptMin.
func (g *Gateway) triggerKeysKept() int {
	rate := g.cfg.TriggerRatePerHour
	if rate <= 0 {
		rate = DefaultTriggerRatePerHour
	}
	return max(triggerKeysKeptMin, rate*int(triggerKeyTTL/time.Hour)+1)
}

// triggerScript is the script a run's bound trigger names, "" for a run
// that binds none (a user schedule's) or names none (a prompt run).
func triggerScript(trigger *capability.Trigger) string {
	if trigger == nil {
		return ""
	}
	return trigger.Script
}

// mintTriggerGrant mints a trigger run's grant: triggerMint when a test sets
// it, the cap bucket's minter otherwise.
func (g *Gateway) mintTriggerGrant(ctx context.Context, taskID string, e capability.Entry) (capability.Ref, error) {
	if g.triggerMint != nil {
		return g.triggerMint(ctx, taskID, e)
	}
	return g.capMinter().Mint(ctx, taskID, e)
}

// setTriggerPending records key's mint attempt.
func (rec *SessionRecord) setTriggerPending(key string, p TriggerPendingRun) {
	if rec.TriggerPending == nil {
		rec.TriggerPending = map[string]TriggerPendingRun{}
	}
	if p.At.IsZero() {
		p.At = time.Now().UTC()
	}
	rec.TriggerPending[key] = p
	// A key a reconciler gave up on (its slot past the starting deadline, or
	// its attempts spent) is never recorded as a run, so its entry is dropped
	// here once it is a day old, then the oldest past triggerPendingKept.
	for k, v := range rec.TriggerPending {
		if k != key && p.At.Sub(v.At) > triggerKeyTTL {
			delete(rec.TriggerPending, k)
		}
	}
	for len(rec.TriggerPending) > triggerPendingKept {
		oldest := ""
		for k, v := range rec.TriggerPending {
			if k != key && (oldest == "" || v.At.Before(rec.TriggerPending[oldest].At)) {
				oldest = k
			}
		}
		delete(rec.TriggerPending, oldest)
	}
}

// triggerKeyTask is the task a run published under key within triggerKeyTTL
// started.
func (rec *SessionRecord) triggerKeyTask(key string, now time.Time) (string, bool) {
	if rec == nil {
		return "", false
	}
	k, ok := rec.TriggerKeys[key]
	if !ok || now.Sub(k.At) > triggerKeyTTL {
		return "", false
	}
	return k.Task, true
}

// recordTriggerKey records a published run's key, dropping keys older than
// triggerKeyTTL, then the oldest past triggerKeysKept.
func (rec *SessionRecord) recordTriggerKey(key, task string, now time.Time, kept int) {
	if rec.TriggerKeys == nil {
		rec.TriggerKeys = map[string]TriggerKeyRecord{}
	}
	rec.TriggerKeys[key] = TriggerKeyRecord{Task: task, At: now.UTC()}
	for k, v := range rec.TriggerKeys {
		if now.Sub(v.At) > triggerKeyTTL {
			delete(rec.TriggerKeys, k)
		}
	}
	for len(rec.TriggerKeys) > kept {
		oldest := ""
		for k, v := range rec.TriggerKeys {
			if oldest == "" || v.At.Before(rec.TriggerKeys[oldest].At) {
				oldest = k
			}
		}
		delete(rec.TriggerKeys, oldest)
	}
}

// isMintedAlready reports whether a mint failed because the grant's key
// already holds an entry (the bucket's writes are create-only).
func isMintedAlready(err error) bool {
	var apiErr *jetstream.APIError
	return errors.As(err, &apiErr) &&
		(apiErr.ErrorCode == jetstream.JSErrCodeStreamWrongLastSequence ||
			apiErr.ErrorCode == jetstream.JSErrCodeStreamWrongLastSequenceConstant)
}

// triggerRun is the recent run under key, or nil.
func (rec *SessionRecord) triggerRun(key string) *TriggerRun {
	if rec == nil {
		return nil
	}
	for i := range rec.TriggerRuns {
		if rec.TriggerRuns[i].Key == key {
			return &rec.TriggerRuns[i]
		}
	}
	return nil
}

// addTriggerRun records a run, keeping the newest triggerRunsKept.
func (rec *SessionRecord) addTriggerRun(r TriggerRun) {
	// A published run's retry is answered with its task before Request is
	// read, so only an unpublished run keeps it. A run marked published by
	// an earlier write still carries it, so it is dropped here as well as
	// at the mark: kept on every run, the record grows by up to a prompt
	// per run and can outgrow the bus's message size.
	for i := range rec.TriggerRuns {
		if rec.TriggerRuns[i].Published {
			rec.TriggerRuns[i].Request = nil
		}
	}
	rec.TriggerRuns = append(rec.TriggerRuns, r)
	if n := len(rec.TriggerRuns) - triggerRunsKept; n > 0 {
		rec.TriggerRuns = append([]TriggerRun(nil), rec.TriggerRuns[n:]...)
	}
}

// markTriggerRunPublished marks the run under key as on the bus.
func (rec *SessionRecord) markTriggerRunPublished(key string) {
	if r := rec.triggerRun(key); r != nil {
		r.Published = true
		// On the bus: its retry is answered with its task, so its pinned
		// request is no longer read (addTriggerRun).
		r.Request = nil
	}
}

// hasTask reports whether the record already lists taskID.
func (rec *SessionRecord) hasTask(taskID string) bool {
	for _, t := range rec.Tasks {
		if t.ID == taskID {
			return true
		}
	}
	return false
}

// triggerTaskID derives the run's task id from its idempotency key and the
// mint attempt, so the same run always names the same task (and the same
// grant key) unless an earlier attempt's grant took it. The key already
// names its trigger (lib.TriggerSubmit's validation: <source>/<kind>/<token>
// for an event source, schedule/<ns>/<name>/<slot> or run-now/<ns>/<name>/
// <token> for a schedule), so two triggers never share a key, and the hash
// needs no trigger name of its own.
func triggerTaskID(idempotencyKey string, attempt int) string {
	sum := sha256.Sum256([]byte("trigger-run\x00" + idempotencyKey + "\x00" + strconv.Itoa(attempt)))
	return "task-" + hex.EncodeToString(sum[:])[:triggerTaskIDHex*2]
}

// triggerTaskText is the task's text: the prompt, then the skills the run
// is asked to load, named so the executor's skill loader can find them.
func triggerTaskText(s lib.TriggerSubmit) string {
	if len(s.Skills) == 0 {
		return s.Prompt
	}
	return s.Prompt + "\n\nUse these skills: " + strings.Join(s.Skills, ", ") + "."
}

// cardAllowsTier reports whether a profile's card lists tier.
func cardAllowsTier(card lib.AgentCard, tier capability.Tier) bool {
	for _, t := range card.Tiers {
		if t == string(tier) {
			return true
		}
	}
	return false
}

// cardUnattendedTier is the tier of the unattended mode a profile's card
// lists, "" for none (#9769): the built-in unattended, or a Tier resource of
// that mode, read from the tier table, since the card carries names alone.
// The operator renders at most one live (decideTiers refuses a second).
func cardUnattendedTier(card lib.AgentCard) capability.Tier {
	for _, t := range card.Tiers {
		if capability.IsUnattendedProfileTier(capability.Tier(t)) {
			return capability.Tier(t)
		}
	}
	return ""
}

// cardListsUnattendedMode reports whether a profile's card lists a tier of
// the unattended mode.
func cardListsUnattendedMode(card lib.AgentCard) bool { return cardUnattendedTier(card) != "" }

// triggerLimiter is the gateway's per-trigger rate cap, made on first use.
func (g *Gateway) triggerLimiter() *triggerRateLimiter {
	g.triggerLimiterOnce.Do(func() {
		rate := g.cfg.TriggerRatePerHour
		if rate <= 0 {
			rate = DefaultTriggerRatePerHour
		}
		g.triggerLimits = newTriggerRateLimiter(rate)
	})
	return g.triggerLimits
}

// triggerLimiterFor is the schedules' limiter, or for an event source the
// event kinds', made on first use.
func (g *Gateway) triggerLimiterFor(event bool) *triggerRateLimiter {
	if !event {
		return g.triggerLimiter()
	}
	g.triggerEventLimiterOnce.Do(func() {
		rate := g.cfg.TriggerEventRatePerHour
		if rate <= 0 {
			rate = DefaultTriggerEventRatePerHour
		}
		g.triggerEventLimits = newTriggerRateLimiter(rate)
	})
	return g.triggerEventLimits
}

// triggerRateLimiter is a token bucket per trigger name: perHour tokens,
// refilled continuously. It lives in the elected gateway's memory, so a
// failover starts every bucket full, which can admit one extra burst; the
// reconciler's own one-run-per-slot rule (Forbid) is the steady bound.
type triggerRateLimiter struct {
	mu      sync.Mutex
	perHour float64
	buckets map[string]*triggerBucket
}

type triggerBucket struct {
	tokens float64
	at     time.Time
}

func newTriggerRateLimiter(perHour int) *triggerRateLimiter {
	return &triggerRateLimiter{perHour: float64(perHour), buckets: map[string]*triggerBucket{}}
}

// allow spends one of name's tokens at now, or reports false.
func (l *triggerRateLimiter) allow(name string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	b, ok := l.buckets[name]
	if !ok {
		if len(l.buckets) >= triggerLimiterMax {
			l.dropFullLocked(now)
		}
		if len(l.buckets) >= triggerLimiterMax {
			return false // every bucket is in use; fail closed
		}
		b = &triggerBucket{tokens: l.perHour, at: now}
		l.buckets[name] = b
	}
	b.tokens = min(l.perHour, b.tokens+now.Sub(b.at).Hours()*l.perHour)
	b.at = now
	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}

// refund gives name back the token a submission spent and didn't use (it
// failed before its run was recorded), never beyond the bucket's size.
func (l *triggerRateLimiter) refund(name string, now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	b, ok := l.buckets[name]
	if !ok {
		return
	}
	b.tokens = min(l.perHour, b.tokens+now.Sub(b.at).Hours()*l.perHour+1)
	b.at = now
}

// dropFullLocked forgets every bucket that would be full by now.
func (l *triggerRateLimiter) dropFullLocked(now time.Time) {
	for name, b := range l.buckets {
		if b.tokens+now.Sub(b.at).Hours()*l.perHour >= l.perHour {
			delete(l.buckets, name)
		}
	}
}

// builtinScheduleRun reports a built-in schedule's own run: a builtin trigger
// whose source is a schedule, the one route a project target resolves for
// (#6667, row 4; this release mints the top task's alone, and a child below
// it follows). A user schedule's run and an event trigger are not.
func builtinScheduleRun(t lib.TriggerClaim) bool {
	return t.Origin == lib.TriggerOriginBuiltin && strings.HasPrefix(t.Name, lib.TriggerSourceSchedule+"/")
}
