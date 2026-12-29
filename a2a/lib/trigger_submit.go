package lib

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

// A trigger's submission (#4685, Track 2): an unattended source asks the
// gateway for one task on a profile, over request/reply on
// TriggerSubmitSubject(source). The callout binds the subject's source to
// the caller's identity, so the source is the gateway's to trust, not the
// request's to claim. The gateway checks the request (ValidateTriggerSubmit),
// mints the task's grant with the trigger bound (capability.Entry.Trigger),
// writes the trigger into the envelope's authority block, and answers with
// the task's id or a refusal (TriggerSubmitReply).

// TriggerSubmitSubjectPrefix and TriggerSubmitSubjectSuffix frame
// a2a.trigger.<source>.submit.
const (
	TriggerSubmitSubjectPrefix = "a2a.trigger."
	TriggerSubmitSubjectSuffix = ".submit"
)

// TriggerReplySubjectPrefix opens the subjects the gateway answers a
// submission on: a2a.trigger.reply.<source>.<id>. A namespace of its own,
// not the caller's _INBOX, for the reason the verifier answers on
// a2a.cap.reply.>: a grant to publish into callers' inboxes would reach
// where they read their JetStream replies.
const TriggerReplySubjectPrefix = "a2a.trigger.reply."

// TriggerReplySubject is where source's submission id is answered.
func TriggerReplySubject(source, id string) string {
	return TriggerReplySubjectPrefix + source + "." + id
}

// ValidTriggerReplySubject reports whether reply is
// a2a.trigger.reply.<source>.<id>, with id one subject token.
func ValidTriggerReplySubject(source, reply string) bool {
	id, ok := strings.CutPrefix(reply, TriggerReplySubjectPrefix+source+".")
	return ok && id != "" && !strings.ContainsAny(id, ".*> \t\r\n")
}

// TriggerSourceSchedule is the source whose triggers are AgentSchedules,
// published by the operator's reconciler.
const TriggerSourceSchedule = triggerScheduleSource

// TriggerRunNowKeyPrefix opens a schedule's run-now idempotency key
// (run-now/<ns>/<name>/<token>). No event source may take it as its name,
// or its keys could spell a schedule's.
const TriggerRunNowKeyPrefix = "run-now"

// TriggerSubmitSubject is where source submits.
func TriggerSubmitSubject(source string) string {
	return TriggerSubmitSubjectPrefix + source + TriggerSubmitSubjectSuffix
}

// ParseTriggerSubmitSubject returns the source of a2a.trigger.<source>.submit.
func ParseTriggerSubmitSubject(subject string) (string, error) {
	rest, ok := strings.CutPrefix(subject, TriggerSubmitSubjectPrefix)
	if !ok {
		return "", fmt.Errorf("subject %q is not %s<source>%s", subject, TriggerSubmitSubjectPrefix, TriggerSubmitSubjectSuffix)
	}
	source, ok := strings.CutSuffix(rest, TriggerSubmitSubjectSuffix)
	if !ok || !ValidSubjectToken(source) {
		return "", fmt.Errorf("subject %q is not %s<source>%s", subject, TriggerSubmitSubjectPrefix, TriggerSubmitSubjectSuffix)
	}
	return source, nil
}

// ScheduleDelivery is where an unattended run's result goes (the design's
// section 4): the AgentSchedule's spec.delivery, carried on the submission
// and recorded on the task's session record for the relay (Track 3).
type ScheduleDelivery struct {
	// Mode is chat (the install's home channel), local (kept, not posted),
	// or thread (into a home-channel thread the gateway opened, named by
	// Platform, ChatID and ThreadID).
	Mode string `json:"mode"`
	// SilentWhenClean posts nothing for a run that found nothing.
	SilentWhenClean bool `json:"silentWhenClean,omitempty"`
	// JobKey groups a schedule's posts into one thread per UTC day; it is
	// part of KV keys and subjects, so a DNS-1123 label. A thread delivery
	// keeps it as the run's record key and opens no day thread. An alert
	// route's chat delivery groups its posts into one thread under it alone.
	JobKey string `json:"jobKey"`
	// Platform, ChatID and ThreadID name, for mode thread alone, the
	// existing thread the result posts into: a thread the gateway itself
	// opened with a keyed home post (NotifyThreadsBucket). The gateway
	// refuses the mode at ingress unless it trusts the submitting source
	// for it, the chat is its home channel and the thread is on its record.
	Platform string `json:"platform,omitempty"`
	ChatID   string `json:"chatId,omitempty"`
	ThreadID string `json:"threadId,omitempty"`
	// IncidentSource, for mode thread alone, names the writer on the
	// incident row the posted result is kept under: a2a- and up to 28 of
	// a-z, 0-9 and - (ValidIncidentSource). Empty is
	// ScheduleDeliveryThreadSource. IncidentSourceTriage passes that check,
	// but the trigger ingress refuses it unless the trigger is a triage
	// trigger (TriageIncidentTrigger).
	IncidentSource string `json:"incidentSource,omitempty"`
}

// The three delivery modes.
const (
	ScheduleDeliveryChat   = "chat"
	ScheduleDeliveryLocal  = "local"
	ScheduleDeliveryThread = "thread"
)

// ScheduleDeliveryThreadSource is a thread delivery's incident source when
// the submission names none.
const ScheduleDeliveryThreadSource = "a2a-trigger"

// scheduleDeliveryTargetMaxLen bounds a thread delivery's platform, chat
// and thread ids: a Google Chat thread name is the longest, well under it.
const scheduleDeliveryTargetMaxLen = 256

// incidentSourcePattern is the gateway's incident sources: session-kv's rule
// (1-32 of a-z, 0-9 and -) inside an a2a- prefix, so a source a trigger names
// can only ever be one of the gateway's own writers, and session-kv's
// replace (same source only) never reaches a row another writer stored.
var incidentSourcePattern = regexp.MustCompile(`^a2a-[a-z0-9-]{1,28}$`)

// IncidentSourceSchedule is the scheduled reports' incident source, the
// bridge's default (a2a/hermes-bridge/report_incident.go): reserved, so a
// thread delivery's rows never replace a scheduled report's.
const IncidentSourceSchedule = "a2a-schedule"

// IncidentSourceAlert is the incident source of an alert route's posted
// report (the gateway's keepIncident): reserved as IncidentSourceSchedule
// is, so a thread delivery never writes or replaces a row under it.
const IncidentSourceAlert = "a2a-alert"

// ValidIncidentSource reports whether s is an incident source a thread
// delivery may write under: one of the gateway's, never the scheduled
// reports' and never the alert runs'. IncidentSourceTriage is one, but the
// trigger ingress takes it only from a triage trigger
// (TriageIncidentTrigger).
func ValidIncidentSource(s string) bool {
	return s != IncidentSourceSchedule && s != IncidentSourceAlert && incidentSourcePattern.MatchString(s)
}

// ValidKeptIncidentSource reports whether s is an incident source a keep of
// the gateway may name (IncidentKeep.Source): a thread delivery's
// (ValidIncidentSource), or the alert runs' own, which only the gateway's
// post of an alert run names.
func ValidKeptIncidentSource(s string) bool {
	return s == IncidentSourceAlert || ValidIncidentSource(s)
}

// IncidentSourceOf is d's incident source: its own, or the default.
func (d ScheduleDelivery) IncidentSourceOf() string {
	if d.IncidentSource != "" {
		return d.IncidentSource
	}
	return ScheduleDeliveryThreadSource
}

// ValidateScheduleDelivery is the check the gateway makes at ingress and a
// reader of the recorded copy may repeat: a mode that is exactly chat,
// local or thread, never empty, and a job key that is a DNS-1123 label. A
// thread delivery names its platform, chat and thread, and the others name
// none of them. Whether the gateway takes a thread delivery from a given
// source, chat and thread is its own check, beyond this one.
func ValidateScheduleDelivery(d ScheduleDelivery) error {
	if d.Mode != ScheduleDeliveryChat && d.Mode != ScheduleDeliveryLocal && d.Mode != ScheduleDeliveryThread {
		return fmt.Errorf("delivery mode %q is not %q, %q or %q", d.Mode, ScheduleDeliveryChat, ScheduleDeliveryLocal, ScheduleDeliveryThread)
	}
	if !validDNS1123Label(d.JobKey) {
		return fmt.Errorf("delivery job key %q is not a DNS-1123 label", d.JobKey)
	}
	if d.Mode != ScheduleDeliveryThread {
		if d.Platform != "" || d.ChatID != "" || d.ThreadID != "" || d.IncidentSource != "" {
			return fmt.Errorf("delivery mode %q names a thread; only mode %q does", d.Mode, ScheduleDeliveryThread)
		}
		return nil
	}
	for _, f := range []struct{ name, v string }{{"platform", d.Platform}, {"chat", d.ChatID}, {"thread", d.ThreadID}} {
		if f.v == "" || len(f.v) > scheduleDeliveryTargetMaxLen || strings.TrimSpace(f.v) != f.v || strings.ContainsFunc(f.v, unicode.IsControl) {
			return fmt.Errorf("thread delivery %s %q is empty, longer than %d bytes, or not a plain id", f.name, f.v, scheduleDeliveryTargetMaxLen)
		}
	}
	if d.IncidentSource != "" && !ValidIncidentSource(d.IncidentSource) {
		return fmt.Errorf("thread delivery incident source %q is not a2a- and up to 28 of a-z, 0-9 and -", d.IncidentSource)
	}
	return nil
}

// ScheduleRef names the AgentSchedule a submission is for: the record and the
// audit log carry it, and with the schedule check on (A2A_SCHEDULE_CHECK) the
// gateway holds the submission to the AgentSchedule of that name, read from
// its own watch of the install's namespace.
type ScheduleRef struct {
	Namespace string `json:"namespace"`
	Name      string `json:"name"`
}

// TriggerSubmit is a trigger's request for one task.
type TriggerSubmit struct {
	// Trigger is the trigger the task's grant binds. A schedule's: name
	// schedule/<stream>, origin builtin, stream the schedule's report
	// stream, and script the profile script a script run executes, absent on
	// a prompt run. An event source's (#6572): name <source>/<kind>, origin
	// builtin, no stream or script. A migrated schedule's (#9880): name
	// schedule/<name>, origin migrated, no stream or script.
	Trigger TriggerClaim `json:"trigger"`
	// IdempotencyKey names the run: schedule/<ns>/<name>/<slot-unix> or
	// run-now/<ns>/<name>/<token> for a schedule, <source>/<kind>/<token>
	// for an event source. A repeat answers with the same task.
	IdempotencyKey string `json:"idempotencyKey"`
	// Schedule is the AgentSchedule the run is for; empty for an event
	// source.
	Schedule ScheduleRef `json:"schedule"`
	// Profile is the AgentProfile that runs the task, at the unattended tier.
	Profile string `json:"profile"`
	// Prompt is the task's text.
	Prompt string `json:"prompt"`
	// Skills are skill names the run is asked to load.
	Skills []string `json:"skills,omitempty"`
	// Parameters are the task's parameters, as any submission's.
	Parameters map[string]string `json:"parameters,omitempty"`
	// ActiveDeadlineSeconds is validated and not yet applied: the run has
	// the profile's deadline (#8276). Applying it needs the schedule
	// reconciler's Lost deadline to follow first, or an older operator
	// records a shorter run Lost while it still runs.
	ActiveDeadlineSeconds int64 `json:"activeDeadlineSeconds,omitempty"`
	// MaxTurns caps each of the run's turns' model calls below its profile's
	// per-turn budget: the
	// gateway carries it on the task (TaskParameters.MaxTurns), and the
	// worker runs the task with the lower of the two (#8121).
	MaxTurns int32 `json:"maxTurns,omitempty"`
	// Delivery is where the result goes.
	Delivery ScheduleDelivery `json:"delivery"`
	// Creator is a user schedule's creator (#5624, Track 7): the verified
	// requester the schedule tool stamped on it (its
	// kubeagents.x-k8s.io/created-by-backend and created-by-subject
	// annotations), the person whose tier the run goes at. Required on an
	// origin user submission, and never on a built-in or migrated one, which
	// runs at the unattended tier for no person.
	Creator *TriggerCreator `json:"creator,omitempty"`
	// TriageOf names the scheduled script run a triage submission is for
	// (#10779): required on source TriageTriggerSource, which only the
	// gateway publishes, and refused on every other. A triage submission
	// carries no prompt: the gateway derives it from that run's own requests.
	TriageOf *TriggerTriageOrigin `json:"triageOf,omitempty"`
}

// TriggerTriageOrigin is a triage submission's originating run: the
// schedule conversation that holds it, its task id, and the episode key of
// the rows the triage run is for.
type TriggerTriageOrigin struct {
	Conversation string `json:"conversation"`
	TaskID       string `json:"taskId"`
	Episode      string `json:"episode"`
}

// TriageIdempotencyKey is the one idempotency key a triage submission for
// origin may carry: the pair's name, the run's task id and a digest of the
// episode key, so each episode of a run submits once.
func TriageIdempotencyKey(origin TriggerTriageOrigin) string {
	sum := sha256.Sum256([]byte(origin.Episode))
	return TriageTriggerSource + "/" + TriageKindStallWatch + "/" + origin.TaskID + "." + hex.EncodeToString(sum[:8])
}

// validateTriageOrigin holds a triage submission to its shape: an origin
// naming a schedule conversation, a task id and an episode within the
// triage requests' bounds, its own idempotency key, and no prompt, skills,
// turn cap or deadline.
func validateTriageOrigin(s TriggerSubmit) error {
	o := s.TriageOf
	switch {
	case o == nil:
		return errors.New("a triage submission names its originating run")
	case !strings.HasPrefix(o.Conversation, "trigger:schedule/") || len(o.Conversation) > 256:
		return errors.New("a triage submission's origin is not a schedule conversation")
	case o.TaskID == "" || len(o.TaskID) > 128 || strings.ContainsAny(o.TaskID, "/ .\t\r\n"):
		return errors.New("a triage submission's origin names no task id")
	case o.Episode == "" || len(o.Episode) > triageEpisodeMaxBytes:
		return errors.New("a triage submission's origin names no episode")
	case s.Prompt != "":
		return errors.New("a triage submission carries no prompt: the gateway derives it")
	case len(s.Skills) != 0 || s.MaxTurns != 0 || s.ActiveDeadlineSeconds != 0:
		return errors.New("a triage submission carries no skills, turn cap or deadline: the profile's apply")
	case s.IdempotencyKey != TriageIdempotencyKey(*o):
		return errors.New("a triage submission's idempotency key is not its origin's")
	}
	return nil
}

// TriggerCreator is a user schedule's creator: a backend and the install's
// pseudonym for the person on it, the pair tier membership is keyed on
// (ValidateRequester's shape).
type TriggerCreator struct {
	Backend string `json:"backend"`
	Subject string `json:"subject"`
}

// TriggerClaim is the trigger as a submission names it: the fields
// capability.Trigger binds (lib can't import capability).
type TriggerClaim struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
	Stream string `json:"stream,omitempty"`
	// Script names the profile script a built-in schedule's run executes in
	// place of a model turn (#5622): one of the profile's spec.scripts, by
	// name, never a path. Empty for a prompt run. The gateway mints it into
	// the task's grant and authority, and the dispatcher resolves it against
	// the profile's allowlist at admission.
	Script string `json:"script,omitempty"`
}

// Bounds on a submission, the AgentSchedule CRD's own: what the reconciler
// can send is what the gateway accepts.
const (
	TriggerSubmitPromptMaxLen     = 16384
	TriggerSubmitSkillsMax        = 16
	TriggerSubmitDeadlineMin      = 60
	TriggerSubmitDeadlineMax      = 86400
	TriggerSubmitMaxTurnsMax      = 1000
	triggerSubmitIdempotencyMaxLn = 512
)

// ValidateTriggerSubmit reports the first way s is malformed for source, or
// nil. It checks the shape and the trigger's binding to the source: for the
// schedule source, to its schedule (validateScheduleSubmit, or
// validateMigratedScheduleSubmit for a migrated one); for any other
// source, an event source, to an event kind (validateEventSubmit). Whether
// the gateway admits the source at all, and whether the profile exists and
// admits the unattended tier, is the gateway's to answer.
func ValidateTriggerSubmit(source string, s TriggerSubmit) error {
	if !ValidSubjectToken(source) {
		return fmt.Errorf("trigger source %q is not a dot-free DNS-1123 label", source)
	}
	if s.Trigger.Origin == TriggerOriginMigrated {
		// A migrated schedule's run (#9880): a schedule's trigger with no
		// stream and no script, from the schedule source alone, naming no
		// creator. Which schedules may submit it is the gateway's to check.
		if err := validateMigratedScheduleSubmit(source, s); err != nil {
			return err
		}
	} else if s.Trigger.Origin == TriggerOriginUser {
		// A user schedule's run (#5624): its tier is its creator's, so it
		// binds no trigger to its grant and runs no script and writes no
		// report stream; ValidateTrigger, which every holder of a trigger
		// shares, takes builtin and migrated but never the user origin.
		if err := validateUserScheduleSubmit(source, s); err != nil {
			return err
		}
	} else {
		if err := ValidateTrigger(s.Trigger.Name, s.Trigger.Origin, s.Trigger.Stream, s.Trigger.Script); err != nil {
			return err
		}
		if s.Creator != nil {
			return fmt.Errorf("a %s trigger's submission names no creator", s.Trigger.Origin)
		}
		bind := validateEventSubmit
		if source == TriggerSourceSchedule {
			bind = validateScheduleSubmit
		}
		if err := bind(source, s); err != nil {
			return err
		}
	}
	if !ValidSubjectToken(s.Profile) {
		return fmt.Errorf("profile %q is not a DNS-1123 label", s.Profile)
	}
	if source == TriageTriggerSource {
		if err := validateTriageOrigin(s); err != nil {
			return err
		}
	} else {
		if s.TriageOf != nil {
			return fmt.Errorf("a %s submission names no triage origin", source)
		}
		// Characters, as the CRD's maxLength counts them, not bytes: a
		// prompt of non-ASCII text the API server admitted would otherwise
		// be refused at every slot.
		if strings.TrimSpace(s.Prompt) == "" || utf8.RuneCountInString(s.Prompt) > TriggerSubmitPromptMaxLen {
			return fmt.Errorf("prompt is empty or longer than %d characters", TriggerSubmitPromptMaxLen)
		}
	}
	if len(s.Skills) > TriggerSubmitSkillsMax {
		return fmt.Errorf("%d skills, at most %d", len(s.Skills), TriggerSubmitSkillsMax)
	}
	for _, sk := range s.Skills {
		if !validDNS1123Label(sk) {
			return fmt.Errorf("skill %q is not a DNS-1123 label", sk)
		}
	}
	if err := ValidateTaskParameters(s.Parameters); err != nil {
		return err
	}
	if d := s.ActiveDeadlineSeconds; d != 0 && (d < TriggerSubmitDeadlineMin || d > TriggerSubmitDeadlineMax) {
		return fmt.Errorf("active deadline %ds is outside %d-%d", d, TriggerSubmitDeadlineMin, TriggerSubmitDeadlineMax)
	}
	if t := s.MaxTurns; t < 0 || t > TriggerSubmitMaxTurnsMax {
		return fmt.Errorf("max turns %d is outside 0-%d", t, TriggerSubmitMaxTurnsMax)
	}
	return ValidateScheduleDelivery(s.Delivery)
}

// validateScheduleSubmit checks a schedule source's binding: a trigger named
// schedule/<name> whose stream is its own name, the schedule it names, and a
// key for a run of that schedule.
func validateScheduleSubmit(source string, s TriggerSubmit) error {
	src, name, _ := strings.Cut(s.Trigger.Name, "/")
	if src != source || name == "" {
		return fmt.Errorf("trigger name %q is not %s/<schedule> for source %q", s.Trigger.Name, source, source)
	}
	if s.Trigger.Stream != name {
		return fmt.Errorf("trigger stream %q is not the schedule's own name %q", s.Trigger.Stream, name)
	}
	if !validDNS1123Label(s.Schedule.Namespace) || s.Schedule.Name == "" || len(s.Schedule.Name) > 253 {
		return fmt.Errorf("schedule %s/%s is not a namespace and a name", s.Schedule.Namespace, s.Schedule.Name)
	}
	if s.Schedule.Name != name {
		return fmt.Errorf("trigger %q does not name schedule %q", s.Trigger.Name, s.Schedule.Name)
	}
	return validateIdempotencyKey(s.IdempotencyKey, s.Schedule)
}

// validateMigratedScheduleSubmit checks a migrated schedule's submission: the
// schedule source only; a trigger ValidateTrigger admits for the migrated
// origin (schedule/<name>, no stream, no script); the schedule it names and a
// key for a run of it; and no creator.
func validateMigratedScheduleSubmit(source string, s TriggerSubmit) error {
	if source != TriggerSourceSchedule {
		return fmt.Errorf("an origin %s submission comes from the %s source only, not %q", TriggerOriginMigrated, TriggerSourceSchedule, source)
	}
	if err := ValidateTrigger(s.Trigger.Name, s.Trigger.Origin, s.Trigger.Stream, s.Trigger.Script); err != nil {
		return err
	}
	_, name, _ := strings.Cut(s.Trigger.Name, "/")
	if !validDNS1123Label(s.Schedule.Namespace) || s.Schedule.Name != name {
		return fmt.Errorf("trigger %q does not name schedule %s/%s", s.Trigger.Name, s.Schedule.Namespace, s.Schedule.Name)
	}
	if s.Creator != nil {
		return fmt.Errorf("a %s schedule's submission names no creator", TriggerOriginMigrated)
	}
	return validateIdempotencyKey(s.IdempotencyKey, s.Schedule)
}

// validateUserScheduleSubmit checks a user schedule's submission: the
// schedule source only; a trigger named schedule/<name>, both dot-free
// DNS-1123 labels, with no stream and no script; the schedule it names and a
// key for a run of it; and a creator in the form tier membership is keyed on.
func validateUserScheduleSubmit(source string, s TriggerSubmit) error {
	if source != TriggerSourceSchedule {
		return fmt.Errorf("an origin %s submission comes from the %s source only, not %q", TriggerOriginUser, TriggerSourceSchedule, source)
	}
	src, name, _ := strings.Cut(s.Trigger.Name, "/")
	if src != source || !ValidSubjectToken(name) {
		return fmt.Errorf("trigger name %q is not %s/<schedule> for source %q", s.Trigger.Name, source, source)
	}
	if s.Trigger.Stream != "" || s.Trigger.Script != "" {
		return fmt.Errorf("a user schedule's run writes no report stream and runs no script")
	}
	if !validDNS1123Label(s.Schedule.Namespace) || s.Schedule.Name != name {
		return fmt.Errorf("trigger %q does not name schedule %s/%s", s.Trigger.Name, s.Schedule.Namespace, s.Schedule.Name)
	}
	if s.Creator == nil {
		return fmt.Errorf("a user schedule's submission names no creator")
	}
	if err := ValidateRequester(s.Creator.Backend, s.Creator.Subject); err != nil {
		return fmt.Errorf("creator: %w", err)
	}
	return validateIdempotencyKey(s.IdempotencyKey, s.Schedule)
}

// validateEventSubmit checks an event source's binding (#6572): a trigger
// named <source>/<kind>, the kind of event it reports; no schedule, and so
// no stream or script, which only a schedule's trigger binds
// (ValidateTrigger); and a key <source>/<kind>/<token>, the token the
// source's own dedupe already names the event by, one segment.
func validateEventSubmit(source string, s TriggerSubmit) error {
	src, kind, _ := strings.Cut(s.Trigger.Name, "/")
	if src != source || kind == "" {
		return fmt.Errorf("trigger name %q is not %s/<kind> for source %q", s.Trigger.Name, source, source)
	}
	if s.Schedule != (ScheduleRef{}) {
		return fmt.Errorf("an event source's submission names no schedule")
	}
	prefix := s.Trigger.Name + "/"
	token, ok := strings.CutPrefix(s.IdempotencyKey, prefix)
	if !ok || token == "" {
		return fmt.Errorf("idempotency key %q is not %s<token>", s.IdempotencyKey, prefix)
	}
	// The token is one segment of letters, digits, '.', '_' and '-': the
	// key names one run's own record (the gateway's trigger:<key>), so it
	// can't reach into another key's shape.
	for i := 0; i < len(token); i++ {
		if c := token[i]; !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '.' || c == '_' || c == '-') {
			return fmt.Errorf("idempotency key %q has a token that is not letters, digits, '.', '_' and '-'", s.IdempotencyKey)
		}
	}
	return validateIdempotencyToken(s.IdempotencyKey)
}

// validateIdempotencyKey checks key names a run of sched:
// schedule/<ns>/<name>/<slot-unix> or run-now/<ns>/<name>/<token>.
func validateIdempotencyKey(key string, sched ScheduleRef) error {
	if len(key) > triggerSubmitIdempotencyMaxLn {
		return fmt.Errorf("idempotency key longer than %d bytes", triggerSubmitIdempotencyMaxLn)
	}
	parts := strings.Split(key, "/")
	if len(parts) != 4 || (parts[0] != TriggerSourceSchedule && parts[0] != TriggerRunNowKeyPrefix) {
		return fmt.Errorf("idempotency key %q is not schedule/<ns>/<name>/<slot> or run-now/<ns>/<name>/<token>", key)
	}
	if parts[1] != sched.Namespace || parts[2] != sched.Name {
		return fmt.Errorf("idempotency key %q is not for schedule %s/%s", key, sched.Namespace, sched.Name)
	}
	if parts[3] == "" {
		return fmt.Errorf("idempotency key %q has no run token", key)
	}
	return validateIdempotencyToken(key)
}

// validateIdempotencyToken checks key's length and that it holds no space or
// control character.
func validateIdempotencyToken(key string) error {
	if len(key) > triggerSubmitIdempotencyMaxLn {
		return fmt.Errorf("idempotency key longer than %d bytes", triggerSubmitIdempotencyMaxLn)
	}
	for i := 0; i < len(key); i++ {
		if c := key[i]; c <= ' ' || c == 0x7f {
			return fmt.Errorf("idempotency key %q holds a space or control character", key)
		}
	}
	return nil
}

// TriggerSubmitReply is the gateway's answer: the task's id, or a refusal.
type TriggerSubmitReply struct {
	TaskID  string          `json:"taskId,omitempty"`
	Refused *TriggerRefusal `json:"refused,omitempty"`
}

// TriggerRefusal says why no task was started.
type TriggerRefusal struct {
	Reason string `json:"reason"`
	Detail string `json:"detail,omitempty"`
}

// The refusal reasons. rate_limited and unavailable are worth retrying at a
// later slot; the rest say the submission itself is wrong.
const (
	TriggerRefusedRateLimited    = "rate_limited"
	TriggerRefusedInvalid        = "invalid"
	TriggerRefusedProfileUnknown = "profile_unknown"
	TriggerRefusedTierNotAllowed = "tier_not_allowed"
	TriggerRefusedUnavailable    = "unavailable"
	// TriggerRefusedCreatorUnauthorized refuses a user schedule's run whose
	// creator isn't accepted (#5624): the backend is off, its allowlist no
	// longer admits them, or the target profile's allowlist excludes them.
	// Not retried; the reconciler counts it in skipCounts.creatorUnauthorized.
	TriggerRefusedCreatorUnauthorized = "creator_unauthorized"
	// TriggerRefusedRunClaimsOff refuses every user schedule's run while the
	// gateway mints no run claims (A2A_MINT_RUN_CLAIMS off, #5624): a user
	// run never goes without its scheduledRun marker, which the broker's
	// scheduled-work rule reads. Not retried; the reconciler counts it in
	// skipCounts.runClaimsOff. Turning the switch on is what enables user
	// schedules.
	TriggerRefusedRunClaimsOff = "run_claims_off"
)

// A trigger's status query (#5617): what state is one task the gateway
// started for this source in? The operator's reconciler asks on
// TriggerStatusSubject(source), with a reply subject in the source's reply
// namespace (TriggerReplySubject), and the gateway answers from its fold of
// TASKS, for a task it recorded on that source's trigger records and no
// other. The source never reads TASKS itself.

// TriggerStatusSubjectSuffix ends a2a.trigger.<source>.status.
const TriggerStatusSubjectSuffix = ".status"

// TriggerStatusSubject is where source asks after a task.
func TriggerStatusSubject(source string) string {
	return TriggerSubmitSubjectPrefix + source + TriggerStatusSubjectSuffix
}

// ParseTriggerStatusSubject returns the source of a2a.trigger.<source>.status.
func ParseTriggerStatusSubject(subject string) (string, error) {
	rest, ok := strings.CutPrefix(subject, TriggerSubmitSubjectPrefix)
	if !ok {
		return "", fmt.Errorf("subject %q is not %s<source>%s", subject, TriggerSubmitSubjectPrefix, TriggerStatusSubjectSuffix)
	}
	source, ok := strings.CutSuffix(rest, TriggerStatusSubjectSuffix)
	if !ok || !ValidSubjectToken(source) {
		return "", fmt.Errorf("subject %q is not %s<source>%s", subject, TriggerSubmitSubjectPrefix, TriggerStatusSubjectSuffix)
	}
	return source, nil
}

// TriggerStatus asks after one task of one schedule.
type TriggerStatus struct {
	Schedule ScheduleRef `json:"schedule"`
	TaskID   string      `json:"taskId"`
}

// ValidateTriggerStatus reports the first way s is malformed for source.
func ValidateTriggerStatus(source string, s TriggerStatus) error {
	if source != TriggerSourceSchedule {
		return fmt.Errorf("trigger source %q is not %q", source, TriggerSourceSchedule)
	}
	if !validDNS1123Label(s.Schedule.Namespace) || s.Schedule.Name == "" || len(s.Schedule.Name) > 253 {
		return fmt.Errorf("schedule %s/%s is not a namespace and a name", s.Schedule.Namespace, s.Schedule.Name)
	}
	if !ValidSubjectToken(s.TaskID) {
		return fmt.Errorf("task id %q is not one subject token", s.TaskID)
	}
	return nil
}

// A trigger's stop (#6052): end one task the gateway started for this source.
// The operator's reconciler asks on TriggerStopSubject(source) when an
// AgentSchedule's stop annotation names a new token, with a reply subject in
// the source's reply namespace, and the gateway answers only for a task it
// recorded on that source's trigger record: it writes the task's cancel and
// its dispatcher stop record, so a run still starting has its Job removed and
// a running one is canceled. A source can stop nothing it didn't start.

// TriggerStopSubjectSuffix ends a2a.trigger.<source>.stop.
const TriggerStopSubjectSuffix = ".stop"

// TriggerStopSubject is where source asks to stop a task.
func TriggerStopSubject(source string) string {
	return TriggerSubmitSubjectPrefix + source + TriggerStopSubjectSuffix
}

// ParseTriggerStopSubject returns the source of a2a.trigger.<source>.stop.
func ParseTriggerStopSubject(subject string) (string, error) {
	rest, ok := strings.CutPrefix(subject, TriggerSubmitSubjectPrefix)
	if !ok {
		return "", fmt.Errorf("subject %q is not %s<source>%s", subject, TriggerSubmitSubjectPrefix, TriggerStopSubjectSuffix)
	}
	source, ok := strings.CutSuffix(rest, TriggerStopSubjectSuffix)
	if !ok || !ValidSubjectToken(source) {
		return "", fmt.Errorf("subject %q is not %s<source>%s", subject, TriggerSubmitSubjectPrefix, TriggerStopSubjectSuffix)
	}
	return source, nil
}

// TriggerStop asks to end one task of one schedule. Its shape is
// TriggerStatus's, and so are its checks.
type TriggerStop = TriggerStatus

// ValidateTriggerStop reports the first way s is malformed for source.
func ValidateTriggerStop(source string, s TriggerStop) error {
	return ValidateTriggerStatus(source, s)
}

// The stop's outcomes.
const (
	// TriggerStopStopped: the cancel and the stop record were written.
	TriggerStopStopped = "stopped"
	// TriggerStopAlreadyFinal: the task had already ended; nothing written.
	TriggerStopAlreadyFinal = "already_final"
	// TriggerStopUnknownRun: no run of this schedule's trigger record has
	// that task, so nothing is written. A source can't stop another's task.
	TriggerStopUnknownRun = "unknown_run"
)

// TriggerStopReply is the gateway's answer: an outcome, or a refusal (the
// reasons of TriggerRefusal: a malformed stop, or a record that couldn't be
// read).
type TriggerStopReply struct {
	Result  string          `json:"result,omitempty"`
	Refused *TriggerRefusal `json:"refused,omitempty"`
}

// TriggerStatusReply is the gateway's answer: the task's state, or a
// refusal (the reasons of TriggerRefusal; unknown for a task the gateway
// never started for this schedule, or whose record is gone).
type TriggerStatusReply struct {
	// Found is false when no record of the task remains: the reconciler
	// reads that as Lost.
	Found bool `json:"found"`
	// State is the task's A2A state, and Terminal whether it has ended. A
	// completed run the gateway fails for want of its stored report answers
	// failed, with Reason no-stored-report (no-cluster-in-scope when the
	// install's scope definitely holds no cluster, scope-listing-unavailable
	// when the run's cluster listing was unavailable); until such a run's record has
	// decided, its terminal is held back for at most three minutes
	// (working, not Terminal). See a2a/gateway/trigger_ingress.go
	// handleTriggerStatus.
	State    TaskState `json:"state,omitempty"`
	Terminal bool      `json:"terminal,omitempty"`
	// EndedAt is when it ended, when Terminal.
	EndedAt string          `json:"endedAt,omitempty"`
	Refused *TriggerRefusal `json:"refused,omitempty"`
	// Delivery is how the run's report was delivered, from the gateway's
	// scheduled-reports store: no_delivery, local, silent, stored_no_home,
	// posting (still in flight), posted, post_failed or post_unknown (a post
	// started or timed out with no outcome, never retried). Omitted while there
	// is no record. The reconciler keeps asking while it reads posting.
	Delivery string `json:"delivery,omitempty"`
	// Reason is why a Terminal task ended: the bare token of the executor's
	// `reason: <token>[ - detail]` terminal message, never its detail, and
	// only a token the gateway knows (its reason tables); or, on a completed
	// run the gateway fails for want of its stored report, no-stored-report,
	// or in its place no-cluster-in-scope when the install's scope definitely
	// holds no cluster and scope-listing-unavailable when the run's cluster
	// listing was unavailable. Omitted otherwise.
	// The reconciler stores it on the run (AgentScheduleRun.reason).
	Reason string `json:"reason,omitempty"`
	// DeliveryReason is why the report was not posted, or may not have been:
	// one of the ScheduleReport* reason tokens below, sent only beside a
	// Delivery of post_failed or post_unknown, and never the chat platform's
	// or the gateway's error text, which stays in the report record and the
	// gateway's log. Omitted otherwise, and by a gateway from before the
	// field. The reconciler stores it on the run
	// (AgentScheduleRun.deliveryReason).
	DeliveryReason string `json:"deliveryReason,omitempty"`
}

// Why a scheduled report was not posted (Delivery post_failed) or may not
// have been (post_unknown): the classes the gateway can tell apart from the
// type or code of the failure, never from its text. The set is fixed; a
// failure in none of the classes is ScheduleReportOther.
const (
	// ScheduleReportChannelRefused: the channel was refused. The chat
	// platform refused the post (the bot is not a member, or the channel is
	// archived or not found), or the gateway's own check of the channel did
	// before posting (a channel shared outside the workspace, a direct
	// message, a malformed id).
	ScheduleReportChannelRefused = "channel_refused"
	// ScheduleReportCredentialRefused: the chat platform refused the
	// gateway's credential (the bot token or app credential is invalid,
	// revoked, expired or lacks the scope to post).
	ScheduleReportCredentialRefused = "credential_refused" // #nosec G101 -- a reason token, not a credential
	// ScheduleReportRateLimited: the chat platform rate-limited the post.
	ScheduleReportRateLimited = "rate_limited"
	// ScheduleReportPlatformUnavailable: the chat platform could not be
	// reached, timed out, or answered with a server error.
	ScheduleReportPlatformUnavailable = "platform_unavailable"
	// ScheduleReportRouteUnavailable: the gateway's own notify route did not
	// take the post (stopping, not started, its queue full, or no check
	// for a schedule's destination).
	ScheduleReportRouteUnavailable = "route_unavailable"
	// ScheduleReportNoAnswer: the post was handed to the route and no answer
	// came back in time (post_unknown).
	ScheduleReportNoAnswer = "no_answer"
	// ScheduleReportOutcomeLost: a post started and its outcome was never
	// recorded, as when the gateway stopped mid-post (post_unknown).
	ScheduleReportOutcomeLost = "outcome_lost"
	// ScheduleReportNoTime: the batch the run's terminal came in had no time
	// left to post, and the try could not go back for another (post_failed).
	ScheduleReportNoTime = "no_time"
	// ScheduleReportRecordUnavailable: the gateway could not read or write
	// the report's record, so it posted nothing more.
	ScheduleReportRecordUnavailable = "record_unavailable"
	// ScheduleReportOther: a failure in none of the classes above.
	ScheduleReportOther = "other"
)

// ScheduleReportReasons lists every DeliveryReason token, for the tests that
// keep the gateway, this list and the operator's copy in step.
func ScheduleReportReasons() []string {
	return []string{
		ScheduleReportChannelRefused, ScheduleReportCredentialRefused, ScheduleReportRateLimited, ScheduleReportPlatformUnavailable,
		ScheduleReportRouteUnavailable, ScheduleReportNoAnswer, ScheduleReportOutcomeLost,
		ScheduleReportNoTime, ScheduleReportRecordUnavailable, ScheduleReportOther,
	}
}
