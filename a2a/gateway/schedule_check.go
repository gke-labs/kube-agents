package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/dynamic/dynamicinformer"
	"k8s.io/client-go/tools/cache"
)

// The schedule check (Config.ScheduleCheck): the trigger ingress holds a
// schedule's submission to the AgentSchedule it names, read from a watch of
// the install's namespace, so a run is one its schedule exists for and
// describes. The operator renders the schedules, and only its ServiceAccount
// may mark one built-in (the builtin admission policy), so the object the
// API server holds is what the check trusts; it says nothing about who may
// write AgentSchedules, which RBAC and that policy decide.

// agentScheduleGVR is the AgentSchedule resource the watch reads.
var agentScheduleGVR = schema.GroupVersionResource{Group: "kubeagents.x-k8s.io", Version: "v1alpha1", Resource: "agentschedules"}

// The AgentSchedule's origin label and the kind of the controller a built-in
// one carries (the operator's agentScheduleOrigin applies the same test, with
// the table of built-in names besides, which only the operator holds).
const (
	agentScheduleOriginLabel = "kubeagents.x-k8s.io/origin"
	// The annotations the schedule tool stamps a user schedule's creator in
	// (lib.TriggerCreator).
	agentScheduleCreatedByBackendAnnotation = "kubeagents.x-k8s.io/created-by-backend"
	agentScheduleCreatedBySubjectAnnotation = "kubeagents.x-k8s.io/created-by-subject"
	// agentScheduleRunNowAnnotation asks for one run now; its value is the
	// token a run-now's idempotency key ends in.
	agentScheduleRunNowAnnotation = "kubeagents.x-k8s.io/run-now"
	// agentScheduleStoredReportAnnotation, at agentScheduleStoredReportRequired,
	// says the schedule's runs store their report in the report store, so a
	// completed run with none failed (scheduled_reports.go,
	// scheduledCauseNoStoredReport). The operator stamps it on the built-in rows
	// that store one and reasserts it; the gateway honours it on a built-in
	// only (scheduleView.StoredReportRequired) and ignores it on a user
	// schedule, so it is not a user-facing knob.
	agentScheduleStoredReportAnnotation = "kubeagents.x-k8s.io/stored-report"
	agentScheduleStoredReportRequired   = "required"
	// The provenance marks of a schedule migrated from a Hermes cron job
	// (#5624): the job it came from. The admission policy
	// kube-agents-agentschedule-provenance (#9910) lets only the operator
	// set them, on create, and nobody change them after. A creatorless user
	// schedule runs as origin migrated, at the built-in unattended tier, only
	// with both (#9880).
	agentScheduleMigratedFromLabel       = "kubeagents.x-k8s.io/migrated-from"
	agentScheduleMigratedJobIDAnnotation = "kubeagents.x-k8s.io/migrated-job-id"
	// agentScheduleAcceptedCondition is the operator's verdict on a schedule;
	// a migrated one is True only while the provenance policy is in place.
	agentScheduleAcceptedCondition = "Accepted"
	agentScheduleOwnerKind         = "PlatformAgent"
	agentScheduleOwnerAPIGroup     = "kubeagents.x-k8s.io"
	// scheduleRunNowKeyPrefix begins a run-now's idempotency key
	// (run-now/<ns>/<name>/<token>); a slot's begins schedule/.
	scheduleRunNowKeyPrefix = "run-now/"
	// scheduleScriptRunTextFormat is the operator's text for a script run's
	// prompt (agentschedule_submitter.go scriptRunTaskTextFormat): a script
	// run's prompt is this, never the spec's, which a script schedule leaves
	// empty.
	scheduleScriptRunTextFormat = "Scheduled script run: %s (no model turn)."
)

// scheduleCheckGrace is how long after the watch first syncs, after the
// last event for a schedule, or after a submission key's first miss, a
// submission the cache can't confirm is answered unavailable rather than
// refused: the operator can submit a slot of a schedule it just created or
// edited before the watch delivers the change. The operator retries
// unavailable within the slot's window, with the same idempotency key, so a
// late sight still runs that slot once.
const scheduleCheckGrace = 2 * time.Minute

// scheduleMissesMax bounds the misses the source remembers. Only the
// operator submits, a slot or a run-now at a time, so the bound is far above
// what it keeps in flight; a key past it is never recorded, so it stays
// unavailable, and the operator skips its slot at the slot's deadline.
const scheduleMissesMax = 4096

// scheduleView is what the check reads of one AgentSchedule.
type scheduleView struct {
	Name    string
	Builtin bool // the origin label says builtin and a PlatformAgent controls it
	// StoredReportRequired is a built-in's stored-report annotation
	// (agentScheduleStoredReportAnnotation): its runs store their report.
	// Always false on a user schedule, whatever it is annotated.
	StoredReportRequired bool
	Profile              string
	Prompt               string
	Script               string
	Skills               []string
	Parameters           map[string]string
	Suspend              bool
	// Delivery is the spec's, before the operator's defaults.
	Delivery lib.ScheduleDelivery
	// ActiveDeadlineSeconds and MaxTurns are the spec's, zero when unset.
	ActiveDeadlineSeconds int64
	MaxTurns              int32
	// CreatedByBackend and CreatedBySubject are the creator annotations.
	CreatedByBackend string
	CreatedBySubject string
	// Migrated says the schedule carries both provenance marks: it came
	// from a Hermes cron job by the operator's import.
	Migrated bool
	// Accepted says the schedule's Accepted condition is True. The gateway
	// reads it only as a second check: the status subresource can be
	// written by anyone allowed to, so the trust root stays the operator's
	// bound submission (#9880).
	Accepted bool
	// AcceptedAtGeneration says that Accepted condition is True and was
	// written for the schedule's current generation (its observedGeneration
	// is the object's generation): a user schedule's run needs it (#11140),
	// so a spec edit the operator hasn't judged yet runs nothing.
	AcceptedAtGeneration bool
	// RunNowTokens are the run-now tokens a run-now of this schedule may
	// answer: the annotation's, and the pending slot's while one is in
	// flight (the annotation may have moved on since it was claimed).
	RunNowTokens []string
	// Settings is a built-in's spec.settings, the install's settings for its
	// helper (#10787), read section by section: nil when the row has none, a
	// user schedule carries some, or no section the gateway knows reads.
	// SettingsDropped names each known section that doesn't read or breaks
	// its bounds, left out of Settings while the others are kept; a section
	// the gateway doesn't know is ignored. SettingsUnreadable says the field
	// itself isn't a settings object: its runs then carry none, and the
	// script fails visibly, rather than the whole row reading as absent.
	Settings           *lib.ScheduleSettingsSections
	SettingsDropped    []string
	SettingsUnreadable bool
}

// scheduleSource is the watch the check reads, behind an interface so tests
// can hold one.
type scheduleSource interface {
	// synced says the first list has completed.
	synced() bool
	// get is the named schedule in the install's namespace, if the cache
	// holds it.
	get(name string) (scheduleView, bool)
	// settled says a miss or a mismatch for the submission keyed key, of
	// schedule name, is the schedule's and not the watch's lag: the cache's
	// view of name has held since before now-scheduleCheckGrace, the
	// watch's first sync included, and so has key's first miss. The second
	// clock covers a change the operator acted on before this watch
	// delivered it, which no event of this watch dates: the operator
	// retries unavailable with the same key, so its first miss here starts
	// the grace that change gets.
	settled(name, key string, now time.Time) bool
}

// scheduleCheck answers a schedule submission against the source: "" when
// the run may go on, or a refusal reason and detail. A source that hasn't
// synced, and a miss or a mismatch the cache may not have caught up with
// yet, are unavailable, which the operator retries; the rest are invalid,
// which it doesn't.
func scheduleCheck(src scheduleSource, s lib.TriggerSubmit, now time.Time) (reason, detail string) {
	if src == nil || !src.synced() {
		return lib.TriggerRefusedUnavailable, "the gateway hasn't read the install's AgentSchedules yet"
	}
	name := s.Schedule.Name
	lag := func(detail string) (string, string) {
		if src.settled(name, s.IdempotencyKey, now) {
			return lib.TriggerRefusedInvalid, detail
		}
		return lib.TriggerRefusedUnavailable, detail + " (the gateway's view of it may not be current yet)"
	}
	sched, ok := src.get(name)
	if !ok {
		return lag("no AgentSchedule " + s.Schedule.Namespace + "/" + name)
	}
	if want := "schedule/" + name; s.Trigger.Name != want {
		return lib.TriggerRefusedInvalid, fmt.Sprintf("the trigger is %s, not the schedule's %s", s.Trigger.Name, want)
	}
	switch s.Trigger.Origin {
	case lib.TriggerOriginBuiltin:
		if !sched.Builtin {
			return lag("AgentSchedule " + name + " is not a built-in the install's PlatformAgent renders")
		}
	case lib.TriggerOriginUser:
		if sched.Builtin {
			return lag("AgentSchedule " + name + " is a built-in, not a user schedule")
		}
		// The operator submits only a user schedule it accepted, writing
		// Accepted for the current generation before the submit; one the
		// settled view doesn't read accepted at its generation runs nothing,
		// under a reason of its own. A view that may lag the operator's
		// status write is unavailable, which the operator retries.
		if !sched.AcceptedAtGeneration {
			detail := "AgentSchedule " + name + " isn't Accepted at its current generation"
			if src.settled(name, s.IdempotencyKey, now) {
				return lib.TriggerRefusedNotAccepted, detail
			}
			return lib.TriggerRefusedUnavailable, detail + " (the gateway's view of it may not be current yet)"
		}
	case lib.TriggerOriginMigrated:
		if problem := migratedScheduleProblem(sched); problem != "" {
			return lag("AgentSchedule " + name + " " + problem)
		}
	default:
		// An origin with no provenance rule here fails closed.
		return lib.TriggerRefusedInvalid, fmt.Sprintf("the schedule check has no rule for a %q submission", s.Trigger.Origin)
	}
	if problem := scheduleMismatch(sched, s); problem != "" {
		return lag("the submission doesn't match AgentSchedule " + name + ": " + problem)
	}
	if sched.Suspend && !isRunNowOf(sched, s) {
		return lag("AgentSchedule " + name + " is suspended")
	}
	return "", ""
}

// isRunNowOf says the submission is a run-now the schedule asked for: its
// key is the operator's run-now key for one of the schedule's run-now
// tokens. A run-now runs a suspended schedule; a slot doesn't.
func isRunNowOf(sched scheduleView, s lib.TriggerSubmit) bool {
	for _, token := range sched.RunNowTokens {
		if s.IdempotencyKey == scheduleRunNowKeyPrefix+s.Schedule.Namespace+"/"+sched.Name+"/"+token {
			return true
		}
	}
	return false
}

// scheduleMismatch names the first field of the submission the schedule
// doesn't say, or "". It expects what the operator's triggerSubmitFor builds
// from the schedule: a script run's prompt is the operator's fixed text for
// that script, and it carries no skills or turn cap; delivery takes the
// operator's defaults (mode chat, job key the schedule's name); a user
// schedule's creator is its creator annotations. Skills and parameters
// compare as sets and maps, absent equal to empty.
func scheduleMismatch(sched scheduleView, s lib.TriggerSubmit) string {
	prompt, skills, maxTurns := sched.Prompt, sched.Skills, sched.MaxTurns
	if sched.Script != "" {
		prompt, skills, maxTurns = fmt.Sprintf(scheduleScriptRunTextFormat, sched.Script), nil, 0
	}
	delivery := sched.Delivery
	if delivery.Mode == "" {
		delivery.Mode = lib.ScheduleDeliveryChat
	}
	if delivery.JobKey == "" {
		delivery.JobKey = sched.Name
	}
	switch {
	case s.Profile != sched.Profile:
		return fmt.Sprintf("profile %q, not %q", s.Profile, sched.Profile)
	case s.Trigger.Script != sched.Script:
		return fmt.Sprintf("script %q, not %q", s.Trigger.Script, sched.Script)
	case s.Prompt != prompt:
		return "another prompt"
	case !slices.Equal(sortedCopy(s.Skills), sortedCopy(skills)):
		return "other skills"
	case !maps.Equal(nonNil(s.Parameters), nonNil(sched.Parameters)):
		return "other parameters"
	case s.Delivery != delivery:
		return "another delivery"
	case s.ActiveDeadlineSeconds != sched.ActiveDeadlineSeconds:
		return fmt.Sprintf("activeDeadlineSeconds %d, not %d", s.ActiveDeadlineSeconds, sched.ActiveDeadlineSeconds)
	case s.MaxTurns != maxTurns:
		return fmt.Sprintf("maxTurns %d, not %d", s.MaxTurns, maxTurns)
	}
	if s.Trigger.Origin == lib.TriggerOriginUser {
		want := lib.TriggerCreator{Backend: sched.CreatedByBackend, Subject: sched.CreatedBySubject}
		if s.Creator == nil || *s.Creator != want || want.Backend == "" || want.Subject == "" {
			return "another creator than the schedule's"
		}
	}
	return ""
}

// migratedScheduleProblem names why sched may not take a migrated run, or ""
// (#9880): it must be no built-in, carry both operator-only provenance marks
// (#9910's policy holds them, and the schedule's spec, to the operator), name
// no creator, and be Accepted, which the operator sets for a migrated schedule
// only while the provenance policy is in place. A creator on the schedule
// keeps it a user schedule, run at its adopter's tier. Every unknown answer is
// a problem.
func migratedScheduleProblem(sched scheduleView) string {
	switch {
	case sched.Builtin:
		return "is a built-in, not a migrated schedule"
	case !sched.Migrated:
		return "doesn't carry both migration marks"
	case sched.CreatedByBackend != "" || sched.CreatedBySubject != "":
		return "names a creator, so it runs as its creator's schedule"
	case !sched.Accepted:
		return "isn't Accepted"
	}
	return ""
}

func sortedCopy(v []string) []string {
	out := slices.Clone(v)
	slices.Sort(out)
	if out == nil {
		out = []string{}
	}
	return out
}

func nonNil(m map[string]string) map[string]string {
	if m == nil {
		return map[string]string{}
	}
	return m
}

// informerScheduleSource is the scheduleSource a namespaced watch of
// AgentSchedules backs.
type informerScheduleSource struct {
	informer cache.SharedIndexInformer
	now      func() time.Time

	mu       sync.Mutex
	syncedAt time.Time
	events   map[string]time.Time // the last change to each name's view
	views    map[string]string    // each name's view as last stamped
	misses   map[string]time.Time // each refused key's first miss
}

// newInformerScheduleSource watches namespace's AgentSchedules with client
// until ctx ends. A watch the Role doesn't allow never syncs, so every
// schedule submission is answered unavailable: the check fails closed, and
// the log says why.
func newInformerScheduleSource(ctx context.Context, client dynamic.Interface, namespace string, logf func(msg string, args ...any)) *informerScheduleSource {
	factory := dynamicinformer.NewFilteredDynamicSharedInformerFactory(client, 0, namespace, nil)
	inf := factory.ForResource(agentScheduleGVR).Informer()
	src := &informerScheduleSource{informer: inf, now: time.Now, events: map[string]time.Time{}, views: map[string]string{}, misses: map[string]time.Time{}}
	// The stamp is taken in the transform, which runs before the store
	// holds the object, so get never returns a view that settled reads as
	// older than it is (an event handler runs after the store write). Only
	// a change to what the check reads stamps: the operator's status writes
	// leave the view, and so the grace, alone.
	_ = inf.SetTransform(func(obj any) (any, error) {
		if u, ok := obj.(*unstructured.Unstructured); ok {
			v, readable := scheduleViewOf(u)
			view := scheduleViewFingerprint(readable, v)
			src.mu.Lock()
			if src.views[u.GetName()] != view {
				src.views[u.GetName()] = view
				src.events[u.GetName()] = src.now()
			}
			src.mu.Unlock()
		}
		return obj, nil
	})
	_, _ = inf.AddEventHandler(cache.ResourceEventHandlerFuncs{
		DeleteFunc: func(obj any) {
			if d, ok := obj.(cache.DeletedFinalStateUnknown); ok {
				obj = d.Obj
			}
			if u, ok := obj.(*unstructured.Unstructured); ok {
				src.mu.Lock()
				delete(src.views, u.GetName())
				src.events[u.GetName()] = src.now()
				src.mu.Unlock()
			}
		},
	})
	_ = inf.SetWatchErrorHandler(func(_ *cache.Reflector, err error) {
		// Before the first list, every schedule submission is answered
		// unavailable; after it, the check keeps reading the cache's last
		// view until the watch lists again.
		logf("AgentSchedule watch failed; until it lists again, schedule submissions are answered unavailable before the first list and checked against the last list after it", "err", err)
	})
	go inf.Run(ctx.Done())
	go func() {
		if cache.WaitForCacheSync(ctx.Done(), inf.HasSynced) {
			src.mu.Lock()
			src.syncedAt = src.now()
			src.mu.Unlock()
		}
	}()
	return src
}

func (s *informerScheduleSource) synced() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return !s.syncedAt.IsZero()
}

func (s *informerScheduleSource) settled(name, key string, now time.Time) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	first, seen := s.misses[key]
	if !seen {
		// A key past twice the grace has had its invalid answer, which
		// the operator doesn't retry, so it is forgotten.
		for k, t := range s.misses {
			if now.Sub(t) > 2*scheduleCheckGrace {
				delete(s.misses, k)
			}
		}
		if len(s.misses) >= scheduleMissesMax {
			return false
		}
		s.misses[key] = now
		first = now
	}
	last := s.syncedAt
	if t := s.events[name]; t.After(last) {
		last = t
	}
	if first.After(last) {
		last = first
	}
	return !last.IsZero() && now.Sub(last) >= scheduleCheckGrace
}

func (s *informerScheduleSource) get(name string) (scheduleView, bool) {
	for _, obj := range s.informer.GetStore().List() {
		u, ok := obj.(*unstructured.Unstructured)
		if ok && u.GetName() == name {
			return scheduleViewOf(u)
		}
	}
	return scheduleView{}, false
}

// agentScheduleObject is the part of an AgentSchedule the check reads.
type agentScheduleObject struct {
	Spec struct {
		Suspend    bool `json:"suspend"`
		ProfileRef struct {
			Name string `json:"name"`
		} `json:"profileRef"`
		Delivery struct {
			Mode            string `json:"mode"`
			SilentWhenClean bool   `json:"silentWhenClean"`
			JobKey          string `json:"jobKey"`
		} `json:"delivery"`
		ActiveDeadlineSeconds *int64            `json:"activeDeadlineSeconds"`
		MaxTurns              *int32            `json:"maxTurns"`
		Prompt                string            `json:"prompt"`
		Script                string            `json:"script"`
		Skills                []string          `json:"skills"`
		Parameters            map[string]string `json:"parameters"`
	} `json:"spec"`
	Status struct {
		PendingSlot *struct {
			RunNow string `json:"runNow"`
		} `json:"pendingSlot"`
		Conditions []struct {
			Type               string `json:"type"`
			Status             string `json:"status"`
			ObservedGeneration int64  `json:"observedGeneration"`
		} `json:"conditions"`
	} `json:"status"`
}

// scheduleViewOf reads u, or reports false for an object it can't read,
// which the check then treats as absent.
func scheduleViewOf(u *unstructured.Unstructured) (scheduleView, bool) {
	var o agentScheduleObject
	if err := runtime.DefaultUnstructuredConverter.FromUnstructured(u.Object, &o); err != nil {
		return scheduleView{}, false
	}
	v := scheduleView{
		Name:       u.GetName(),
		Builtin:    u.GetLabels()[agentScheduleOriginLabel] == lib.TriggerOriginBuiltin && controlledByAPlatformAgent(u.GetOwnerReferences()),
		Profile:    o.Spec.ProfileRef.Name,
		Prompt:     o.Spec.Prompt,
		Script:     o.Spec.Script,
		Skills:     o.Spec.Skills,
		Parameters: o.Spec.Parameters,
		Suspend:    o.Spec.Suspend,
		Delivery: lib.ScheduleDelivery{
			Mode:            o.Spec.Delivery.Mode,
			SilentWhenClean: o.Spec.Delivery.SilentWhenClean,
			JobKey:          o.Spec.Delivery.JobKey,
		},
		CreatedByBackend: u.GetAnnotations()[agentScheduleCreatedByBackendAnnotation],
		CreatedBySubject: u.GetAnnotations()[agentScheduleCreatedBySubjectAnnotation],
	}
	v.StoredReportRequired = v.Builtin && u.GetAnnotations()[agentScheduleStoredReportAnnotation] == agentScheduleStoredReportRequired
	v.Migrated = u.GetLabels()[agentScheduleMigratedFromLabel] != "" && u.GetAnnotations()[agentScheduleMigratedJobIDAnnotation] != ""
	for _, c := range o.Status.Conditions {
		if c.Type == agentScheduleAcceptedCondition {
			v.Accepted = c.Status == string(metav1.ConditionTrue)
			v.AcceptedAtGeneration = v.Accepted && c.ObservedGeneration == u.GetGeneration()
		}
	}
	if d := o.Spec.ActiveDeadlineSeconds; d != nil {
		v.ActiveDeadlineSeconds = *d
	}
	if t := o.Spec.MaxTurns; t != nil {
		v.MaxTurns = *t
	}
	if token := u.GetAnnotations()[agentScheduleRunNowAnnotation]; token != "" {
		v.RunNowTokens = append(v.RunNowTokens, token)
	}
	if p := o.Status.PendingSlot; p != nil && p.RunNow != "" {
		v.RunNowTokens = append(v.RunNowTokens, p.RunNow)
	}
	if v.Builtin {
		v.Settings, v.SettingsDropped, v.SettingsUnreadable = scheduleSettingsOfRow(u)
	}
	return v, true
}

// scheduleViewFingerprint is what the watch compares to tell a change to what
// the check reads from a write that leaves it alone (the operator's status
// writes): the view by value. Settings is a pointer, which %#v prints as an
// address that differs on every decode, so it is compared by its encoding.
func scheduleViewFingerprint(readable bool, v scheduleView) string {
	settings := v.Settings
	v.Settings = nil
	raw, err := json.Marshal(settings)
	if err != nil {
		raw = []byte("unencodable")
	}
	return fmt.Sprintf("%t %#v %s", readable, v, raw)
}

// scheduleSettingsOfRow reads u's spec.settings apart from the rest of the
// row, section by section as the worker reads the part
// (lib.ScheduleSettingsSectionsOf): each known section strictly and within
// its bounds, dropped alone and named when it doesn't read; a section the
// gateway doesn't know is ignored. So a settings field that doesn't read costs
// only the settings, and a section only itself: nil sections with none read,
// and unreadable true only when the field isn't a settings object.
func scheduleSettingsOfRow(u *unstructured.Unstructured) (*lib.ScheduleSettingsSections, []string, bool) {
	raw, found, err := unstructured.NestedFieldNoCopy(u.Object, "spec", "settings")
	if err != nil {
		return nil, nil, true
	}
	if !found || raw == nil {
		return nil, nil, false
	}
	data, err := json.Marshal(raw)
	if err != nil {
		return nil, nil, true
	}
	sections, dropped, err := lib.ScheduleSettingsSectionsOf(data)
	if err != nil {
		return nil, nil, true
	}
	if sections == (lib.ScheduleSettingsSections{}) {
		return nil, dropped, false
	}
	return &sections, dropped, false
}

// controlledByAPlatformAgent says refs name a PlatformAgent as controller.
// The install has one PlatformAgent per namespace, and the namespace is the
// install's, so it is the install's own.
func controlledByAPlatformAgent(refs []metav1.OwnerReference) bool {
	for _, r := range refs {
		if r.Controller != nil && *r.Controller && r.Kind == agentScheduleOwnerKind &&
			strings.SplitN(r.APIVersion, "/", 2)[0] == agentScheduleOwnerAPIGroup {
			return true
		}
	}
	return false
}

// SetScheduleSource arms the schedule check with a watch of namespace's
// AgentSchedules through client, until ctx ends (Config.ScheduleCheck).
func (g *Gateway) SetScheduleSource(ctx context.Context, client dynamic.Interface, namespace string) {
	g.schedules = newInformerScheduleSource(ctx, client, namespace, g.log.Error)
	g.scheduleStore = newDynamicScheduleStore(client, namespace)
}
