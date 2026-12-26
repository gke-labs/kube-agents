// Package cronmigrate is the one-time import of hand-made Hermes cron jobs
// into user AgentSchedules (scheduling-on-profiles.md section 6, "migration"):
// each job in a profile's cron/jobs.json that is not a built-in becomes an
// origin: user AgentSchedule that names no creator and carries the
// migration's marks. It runs at its profile's unattended tier, as the job ran
// on Hermes cron, while the provenance admission policy keeps the marks to
// the operator. A job that was paused, or whose schedule was read in another
// time zone, is created suspended and runs only once a person adopts it,
// whatever its spec.suspend later says (the reconciler keys on the
// annotations recording each). A person may adopt one through the schedule
// tool's confirm to run it at their own tier. A job whose delivery target a
// schedule can't post to yet runs anyway: to the home channel if that was a
// target, else store-only, keeping each run's report and posting nothing.
// Its original Hermes record is kept in its profile's originals Secret,
// owned by the PlatformAgent and written by the operator; the agent reads it
// only on an install that grants it Secret reads (the record came from the
// agent's own volume). A later release carries the target over exactly
// (#10780).
//
// A jobs.json is on the agent's own volume, which the agent can write, so
// every field is untrusted input: nothing here runs it, a schedule is created
// only where the reconciler would admit one, each object is held to a size,
// and it gets no more than the job had: its profile's unattended tier.
// What the operator knows (which profiles exist, how many user schedules the
// install already has) comes in as Inputs, never from the volume.
package cronmigrate

import (
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/validation"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
)

// Labels and annotations a migrated schedule carries: the marks, which the
// reconciler and the provenance policy key on (controller.MigratedFromLabel),
// and annotations keeping what the CRD has no field for, so a person reading
// or adopting it sees what the Hermes job did (its time zone, its delivery
// target, that it was paused).
const (
	MigratedFromLabel      = controller.MigratedFromLabel
	MigratedFromHermesCron = controller.MigratedFromHermesCron

	JobIDAnnotation    = controller.MigratedJobIDAnnotation
	JobNameAnnotation  = "kubeagents.x-k8s.io/migrated-job-name"
	TimezoneAnnotation = controller.MigratedTimezoneAnnotation
	DeliverAnnotation  = controller.MigratedDeliverAnnotation
	PausedAnnotation   = controller.MigratedPausedAnnotation
	DroppedAnnotation  = "kubeagents.x-k8s.io/migrated-dropped"
	// StoreOnlyAnnotation, OriginalAnnotation and OriginalSHA256Annotation
	// mark a job kept store-only (its reason's code) and its original Hermes
	// record: the record's sha256, and the Secret name and key it is kept
	// under, set only once Run has stored it.
	StoreOnlyAnnotation      = controller.MigratedStoreOnlyAnnotation
	OriginalAnnotation       = controller.MigratedOriginalAnnotation
	OriginalSHA256Annotation = controller.MigratedOriginalSHA256Annotation
	// OriginalMaxBytes bounds one kept record: a larger one keeps only its
	// sha256.
	OriginalMaxBytes   = 64 << 10
	namePrefix         = "user-"
	profileNamePartMax = 40
	nameHashLen        = 10
	annotationValueMax = 512
	promptMaxBytes     = 16384
	skillsMax          = 16
	maxTurnsMin        = 1
	maxTurnsMax        = 1000
	objectMaxBytes     = 24 << 10
	scheduleMaxLen     = 128
	clipMax            = 64
	deliverLocal       = "local"
	// deliverAll is Hermes's every connected platform's home channel.
	deliverAll = "all"
	// deliverOrigin is Hermes's conversation the job came from.
	deliverOrigin = "origin"
	// deliverBotChat is Hermes's inbound turn into a profile's Bot Chat.
	deliverBotChat       = "bot-chat"
	scheduleKindCron     = "cron"
	hermesStateCompleted = "completed"
	hermesStatePaused    = "paused"
)

// retiredBuiltinIDs are built-in job ids an older image shipped and a volume
// may still hold (deploy/shared/docker-entrypoint.sh retires them). Their
// templates are gone, so they are skipped by id.
var retiredBuiltinIDs = []string{
	"blueprint-sync", "policy-propagation", "global-capacity-orchestrator",
	"standardization-validator", "lifecycle-deprecation-manager",
	"github-issue-resolver", "first-run-quick-value-audit",
}

//go:embed builtin_jobs.json
var builtinJobsJSON []byte

// builtinJob is a shipped roster entry (agents/platform/cron/jobs.json,
// agents/chat/defaults/cron/jobs.json), with the prompt and script stripped.
type builtinJob struct {
	Roster string   `json:"roster"`
	ID     string   `json:"id"`
	Prompt string   `json:"prompt"`
	Skills []string `json:"skills"`
	Script string   `json:"script"`
}

// builtinJobs are the shipped roster entries by id, and the retired ids
// with no entry. A job with one of these ids is skipped by its id alone:
// the volume's copy tracks the agent image of the pod's last start, which
// may be an older release than this operator's, so its prompt may differ
// from today's roster even when nobody touched it, and importing it would
// duplicate a built-in. The entry is kept to say when the job differs.
func builtinJobs() map[string][]builtinJob {
	var all []builtinJob
	if err := json.Unmarshal(builtinJobsJSON, &all); err != nil {
		panic(fmt.Sprintf("cronmigrate: builtin_jobs.json: %v", err))
	}
	byID := map[string][]builtinJob{}
	for _, j := range all {
		byID[j.ID] = append(byID[j.ID], j)
	}
	for _, id := range retiredBuiltinIDs {
		if _, ok := byID[id]; !ok {
			byID[id] = nil
		}
	}
	return byID
}

// matchesTemplate is cron_job_template.py's rule: a shipped entry with
// this id has the same stripped prompt and script and the same skills. The
// SOP pins a prompt may hold are filled with numbers by the image build
// (scripts/generate_sop_geography.py --fill), so each matches only the
// shape the fill writes.
func matchesTemplate(entries []builtinJob, j hermesJob, skills []string) bool {
	for _, b := range entries {
		bs, js := b.Skills, skills
		if bs == nil {
			bs = []string{}
		}
		if js == nil {
			js = []string{}
		}
		if promptMatches(b.Prompt, strings.TrimSpace(j.Prompt)) && strings.TrimSpace(j.Script) == b.Script && slices.Equal(js, bs) {
			return true
		}
	}
	return false
}

var sopPins = map[string]string{
	regexp.QuoteMeta("{sop-line-count}"):     `[0-9]+`,
	regexp.QuoteMeta("{section-line-range}"): `[0-9]+-[0-9]+`,
}

func promptMatches(template, prompt string) bool {
	if !strings.Contains(template, "{") {
		return template == prompt
	}
	pattern := regexp.QuoteMeta(template)
	for placeholder, shape := range sopPins {
		pattern = strings.ReplaceAll(pattern, placeholder, shape)
	}
	re, err := regexp.Compile("^" + pattern + "$")
	return err == nil && re.MatchString(prompt)
}

// Inputs is what the operator knows and the volume must not decide.
type Inputs struct {
	// Namespace is where the schedules are created (the PlatformAgent's).
	Namespace string
	// Profiles are the AgentProfiles a user schedule may name: existing,
	// not scriptsOnly. A job whose profile is not here is kept, never run,
	// under its own profile name (#10783).
	Profiles []string
	// LiveUserSchedules is how many user schedules the install already has;
	// the import creates at most MaxUserSchedules minus this many.
	LiveUserSchedules int
	// Timezones is each profile's Hermes time zone, where it is not UTC
	// (HERMES_TIMEZONE or the profile's config.yaml); recorded, not applied.
	Timezones map[string]string
	// ChatPlatforms are the install's connected chat platforms, in Hermes's
	// names (slack, google_chat). With exactly one, a job that delivered to
	// that platform by name, or to `all`, delivered to its home channel, which
	// is what `chat` posts to; with none or several, such a job is noted.
	ChatPlatforms []string
	// PlatformAgent is the PlatformAgent whose jobs these are. It names each
	// profile's originals Secret (OriginalsSecretName).
	PlatformAgent string
}

// CapReason is the skip for a job past the install's cap.
var CapReason = fmt.Sprintf("the install already has %d user schedules, the most it admits", controller.MaxUserSchedules)

// Outcome is one job's result: the schedule to create, or why not.
type Outcome struct {
	Profile  string
	JobID    string
	Schedule *agentv1alpha1.AgentSchedule
	// Skipped is the one-line reason the job was not imported, "" when
	// Schedule is set.
	Skipped string
	// Notes are what the import changed or left out of an imported job.
	Notes []string
	// DifferingBuiltin is a skipped built-in whose content is not this
	// release's template: an edit that is not migrated, so the result
	// names it for the person (Result.DifferingBuiltins).
	DifferingBuiltin bool
	// Original is the job's Hermes record to keep in its profile's
	// originals Secret, for a job whose delivery the schedule doesn't carry:
	// Run keeps it before creating Schedule.
	Original *Original
	// raw is the job's own bytes, so Run can keep a job it can't make run
	// (the cap full, the API server refusing it) as a kept-only record.
	raw json.RawMessage
	// in is the plan's inputs, for the same.
	in Inputs
}

// Original is a Hermes record kept in its profile's originals Secret
// (OriginalsSecretName) under Key, the schedule's name. Record is nil when
// the record is over OriginalMaxBytes, so only its sha256 is kept, on the
// schedule. For an unreadable file (fileOriginal), Record is its first
// OriginalMaxBytes, and FileSize and FileSHA256 describe the whole file.
type Original struct {
	Key        string
	Record     []byte
	FileSize   int
	FileSHA256 string
}

// StoreOnlyReason is why a migrated job is kept store-only: a code that
// notices, tests and the console key on, recorded in StoreOnlyAnnotation.
// The person-facing words are the Outcome's note.
type StoreOnlyReason string

// ReasonUncarriedDelivery is a job whose delivery target the schedule can't
// post to yet (#10780). It is the one code whose schedule runs; every other
// is a kept-only record that never runs (controller.migratedStoreOnlyRunnable).
const ReasonUncarriedDelivery StoreOnlyReason = controller.MigratedStoreOnlyUncarriedDelivery

// The kept-only codes (#10783): a job the import can't make a schedule that
// runs from is kept as a record, suspended, store-only and never run, with
// its original Hermes record in its profile's originals Secret.
const (
	// ReasonInvalid: not a job object, no id, a second job with its id, or
	// skills that aren't a list of names.
	ReasonInvalid StoreOnlyReason = "invalid"
	// ReasonScript: it runs a script (or no agent), which a user schedule
	// cannot.
	ReasonScript StoreOnlyReason = "script"
	// ReasonNotCron: no schedule, a one-shot or an interval, or an expression
	// the import doesn't read.
	ReasonNotCron StoreOnlyReason = "not-cron"
	// ReasonUnlistedProfile: its profile is not one the operator lists for
	// user schedules (a missing AgentProfile, a scriptsOnly one, a name the
	// list leaves out). Kept under its original profile name (I-1047 A).
	ReasonUnlistedProfile StoreOnlyReason = "unlisted-profile"
	// ReasonOutOfBounds: a field past a user schedule's bounds (no prompt, a
	// prompt, skills, max_turns or annotation too large, an expression that
	// never fires or fires too often, an object too large).
	ReasonOutOfBounds StoreOnlyReason = "out-of-bounds"
	// ReasonOverCap: a job that would run, past the install's cap. Kept, so
	// it isn't lost; a person re-creates it once there is room.
	ReasonOverCap StoreOnlyReason = "over-cap"
	// ReasonRefused: the API server refused the schedule the job would make.
	ReasonRefused StoreOnlyReason = "refused"
	// ReasonNameTaken: another object holds the name the job's schedule
	// would have. Kept under a name of its own.
	ReasonNameTaken StoreOnlyReason = "name-taken"
	// ReasonEditedBuiltin: a built-in's id whose content is not this
	// release's template: the person's edited copy, kept so the edit isn't
	// lost. An unedited copy is dropped: the built-in row covers it.
	ReasonEditedBuiltin StoreOnlyReason = "edited-builtin"
)

// keptOnlySchedule and keptOnlyPrompt stand in for a kept-only record's
// schedule and prompt, which the CRD requires and the job may not have in a
// form a schedule takes: a valid yearly expression and a prompt saying the
// job is kept, not run. The record never runs (its code holds it), so
// neither is ever used; the job's own fields are in its kept record.
const keptOnlySchedule = "0 0 1 1 *"

func keptOnlyPrompt(secret, key, profile string) string {
	// Whether the record was stored is known only after Run tries: the
	// prompt says where it goes, and the migrated-original annotation, set
	// only once stored, says whether it is there.
	p := "This job was kept from Hermes cron and is not run. Its original Hermes record goes in the Secret " + secret + " under the key " + key + " when it can be kept: the annotation " + OriginalAnnotation + " is set only once it is, and " + OriginalSHA256Annotation + " always names it."
	if keptProfileRef(profile) != profile {
		p += " Its profile was " + strconv.Quote(profile) + ", which a profileRef can't hold."
	}
	return p
}

// keptOnly is the Outcome keeping a job the import can't make a schedule
// that runs from: named from key (the job's id, or a stand-in for a job with
// none usable), under profile, with why and that it is kept as its note.
func keptOnly(profile, id, key string, raw json.RawMessage, in Inputs, reason StoreOnlyReason, why string) Outcome {
	name := scheduleName(profile, key)
	annotationID := id
	if strings.HasPrefix(key, "\x00dup:") {
		annotationID = "" // a second job with an id taken: its own stand-in id
	}
	// PausedAnnotation too, as defence in depth: a reconciler from before
	// the kept-only hold (a rollback past it) holds a paused migrated job
	// forever and leaves it out of the cap, so even there a kept record
	// never runs. The kept-only hold answers first where it exists.
	annotations := map[string]string{JobIDAnnotation: keptJobID(annotationID, key), PausedAnnotation: "true"}
	s := &agentv1alpha1.AgentSchedule{
		TypeMeta: metav1.TypeMeta{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "AgentSchedule"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: in.Namespace,
			Labels: map[string]string{
				agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser,
				MigratedFromLabel:                      MigratedFromHermesCron,
			},
			Annotations: annotations,
		},
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   keptOnlySchedule,
			Suspend:    true,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: keptProfileRef(profile)},
			Prompt:     keptOnlyPrompt(OriginalsSecretName(in.PlatformAgent, profile), name, profile),
		},
	}
	o := Outcome{Profile: profile, JobID: id, Schedule: s, Notes: []string{why + ", so it is kept, not run: its original Hermes record goes in its profile's originals Secret where it can be kept (later notes say if not)"}}
	if ref := keptProfileRef(profile); ref != profile {
		o.Notes = append(o.Notes, "its profile "+strconv.Quote(profile)+" is longer than a profileRef holds, so the record names "+ref)
	}
	o.storeOnly(raw, reason, false)
	return o
}

// keptJobID is the job-id annotation of a kept record: its id, or for a job
// with none usable (or one too long to annotate) a stand-in from key.
func keptJobID(id, key string) string {
	if id != "" && len(id) <= annotationValueMax {
		return id
	}
	sum := sha256.Sum256([]byte(key))
	return "kept-" + hex.EncodeToString(sum[:])[:nameHashLen]
}

// keptProfileRef is the profile a kept record names: its own, or a stand-in
// from its hash where profileRef can't hold it (empty, or over 63
// characters); the original is in the record and the note.
func keptProfileRef(profile string) string {
	if profile != "" && len(profile) <= 63 {
		return profile
	}
	sum := sha256.Sum256([]byte(profile))
	return "hermes-profile-" + hex.EncodeToString(sum[:])[:nameHashLen]
}

// rawKey and dupKey name a job that has no usable id, or a second job with
// an id already taken, from its bytes: unchanged while the job is, so a run
// again names the same record. A JSON id spelling the same key is possible
// but loses nothing: the name is then taken, and sameImport keeps it apart.
func rawKey(raw json.RawMessage) string {
	sum := sha256.Sum256(raw)
	return "\x00raw:" + hex.EncodeToString(sum[:])
}

func dupKey(id string, raw json.RawMessage) string {
	sum := sha256.Sum256(raw)
	return "\x00dup:" + id + ":" + hex.EncodeToString(sum[:])
}

// keepOriginal records raw as the job's original: its sha256 on the
// schedule, and the record itself for Run to store (nil past
// OriginalMaxBytes, with a note).
func (o *Outcome) keepOriginal(raw []byte) {
	sum := sha256.Sum256(raw)
	o.Schedule.Annotations[OriginalSHA256Annotation] = hex.EncodeToString(sum[:])
	o.Original = &Original{Key: o.Schedule.Name}
	if len(raw) > OriginalMaxBytes {
		o.Notes = append(o.Notes, fmt.Sprintf("its Hermes record is over %d bytes, so only its sha256 is kept", OriginalMaxBytes))
		return
	}
	o.Original.Record = slices.Clone(raw)
}

// storeOnly keeps o's job store-only for reason: its runs keep their report
// and post nothing, and when it can't run (runs false) it is created
// suspended. Its original record is kept (keepOriginal), so a later
// release can carry it over.
func (o *Outcome) storeOnly(raw []byte, reason StoreOnlyReason, runs bool) {
	o.Schedule.Spec.Delivery.Mode = agentv1alpha1.AgentScheduleDeliveryLocal
	o.Schedule.Spec.Suspend = o.Schedule.Spec.Suspend || !runs
	o.Schedule.Annotations[StoreOnlyAnnotation] = string(reason)
	o.keepOriginal(raw)
}

// OriginalsSecretName is the Secret keeping profile's original Hermes
// records for PlatformAgent agent: one per profile, named from a hash so any
// profile name fits.
func OriginalsSecretName(agent, profile string) string {
	return agentv1alpha1.HermesCronOriginalsSecretName(agent, profile)
}

// File is one profile's cron/jobs.json, read whole.
type File struct {
	Profile string
	Data    []byte
	// Err is why the file could not be read; Plan reports it.
	Err error
}

// Plan maps every job in files to an Outcome, in profile order then file
// order. It never fails on a job or a file: a bad file or job is an Outcome
// with a reason. The install's cap is Run's to apply, since only a create
// that lands takes a place under it (CapReason).
func Plan(files []File, in Inputs) []Outcome {
	builtins := builtinJobs()
	profiles := map[string]bool{}
	for _, p := range in.Profiles {
		profiles[p] = true
	}
	sorted := slices.Clone(files)
	sort.SliceStable(sorted, func(i, j int) bool { return sorted[i].Profile < sorted[j].Profile })

	var out []Outcome
	for _, f := range sorted {
		jobs, err := parseJobs(f.Data)
		if f.Err != nil {
			err = f.Err
		}
		if err != nil {
			o := Outcome{Profile: f.Profile, Skipped: "the profile's cron/jobs.json is unreadable: " + err.Error()}
			if f.Err == nil && len(f.Data) > 0 {
				// Read but not a jobs file: what was read is kept (#10783),
				// so no job in it is lost unseen; nothing in it runs.
				o.Original = fileOriginal(f.Data)
				o.Notes = append(o.Notes, fmt.Sprintf("its first %d of %d bytes are kept under the key %s in its profile's originals Secret (the whole file's sha256 is %s)",
					len(o.Original.Record), o.Original.FileSize, FileOriginalKey, o.Original.FileSHA256))
			}
			out = append(out, o)
			continue
		}
		seen := map[string]bool{}
		for i, raw := range jobs {
			o := planJob(f.Profile, i, raw, in, profiles, builtins, seen)
			o.raw, o.in = raw, in
			out = append(out, o)
		}
	}
	return out
}

// hermesJob is the part of a Hermes cron job the import reads.
type hermesJob struct {
	ID             string          `json:"id"`
	Name           string          `json:"name"`
	Schedule       json.RawMessage `json:"schedule"`
	Prompt         string          `json:"prompt"`
	Skills         json.RawMessage `json:"skills"`
	Skill          string          `json:"skill"`
	MaxTurns       json.RawMessage `json:"max_turns"`
	Enabled        *bool           `json:"enabled"`
	Deliver        json.RawMessage `json:"deliver"`
	Origin         json.RawMessage `json:"origin"`
	FailureDeliver json.RawMessage `json:"failure_deliver"`
	NoAgent        bool            `json:"no_agent"`
	Script         string          `json:"script"`
	State          string          `json:"state"`
	PausedAt       json.RawMessage `json:"paused_at"`
	Model          json.RawMessage `json:"model"`
	EnabledToolset json.RawMessage `json:"enabled_toolsets"`
	Risk           json.RawMessage `json:"risk"`
}

// parseJobs reads {"jobs": [...]} or a bare list (cron_jobs_sync.py reads
// both). Each element stays raw, so one bad job does not lose the file.
func parseJobs(data []byte) ([]json.RawMessage, error) {
	var wrapped struct {
		Jobs *[]json.RawMessage `json:"jobs"`
	}
	if err := json.Unmarshal(data, &wrapped); err == nil && wrapped.Jobs != nil {
		return *wrapped.Jobs, nil
	}
	var bare []json.RawMessage
	if err := json.Unmarshal(data, &bare); err != nil {
		return nil, fmt.Errorf("not a jobs object or list")
	}
	return bare, nil
}

func planJob(profile string, index int, raw json.RawMessage, in Inputs, profiles map[string]bool, builtins map[string][]builtinJob, seen map[string]bool) Outcome {
	skip := func(id, why string) Outcome { return Outcome{Profile: profile, JobID: id, Skipped: why} }
	var j hermesJob
	if err := json.Unmarshal(raw, &j); err != nil {
		return keptOnly(profile, "", rawKey(raw), raw, in, ReasonInvalid, fmt.Sprintf("job %d is not a job object", index))
	}
	id := strings.TrimSpace(j.ID)
	if id == "" {
		return keptOnly(profile, "", rawKey(raw), raw, in, ReasonInvalid, fmt.Sprintf("job %d has no id", index))
	}
	if seen[id] {
		return keptOnly(profile, id, dupKey(id, raw), raw, in, ReasonInvalid, "a second job with this id in the same file (the first was taken)")
	}
	seen[id] = true
	skills, skillsOK := jobSkills(j)
	if !skillsOK {
		return keptOnly(profile, id, id, raw, in, ReasonInvalid, "its skills are not a list of names")
	}
	if entries, ok := builtins[id]; ok {
		if entries != nil && !matchesTemplate(entries, j, skills) {
			// Its content is not this release's template: edited, or from
			// an older release. Either way it is not imported, and the
			// result says so by name, so an edit is not lost unseen.
			o := keptOnly(profile, id, id, raw, in, ReasonEditedBuiltin, "built-in "+strconv.Quote(id)+" differs from this release's template (edited, or from an older release): your edited copy")
			o.DifferingBuiltin = true
			return o
		}
		return skip(id, "a built-in job (built-ins are the operator's)")
	}
	if j.NoAgent || strings.TrimSpace(j.Script) != "" {
		return keptOnly(profile, id, id, raw, in, ReasonScript, "it runs a script, which a user schedule cannot")
	}
	if strings.EqualFold(strings.TrimSpace(j.State), hermesStateCompleted) {
		return skip(id, "a one-shot job that already ran")
	}
	expr, why := cronExpr(j.Schedule)
	if why != "" {
		return keptOnly(profile, id, id, raw, in, ReasonNotCron, why)
	}
	if !profiles[profile] {
		return keptOnly(profile, id, id, raw, in, ReasonUnlistedProfile, "its profile "+strconv.Quote(clip(profile))+" is not an AgentProfile a user schedule may name")
	}
	prompt := strings.TrimSpace(j.Prompt)
	if prompt == "" {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, "it has no prompt")
	}
	if len(prompt) > promptMaxBytes {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, fmt.Sprintf("its prompt is over %d bytes", promptMaxBytes))
	}
	if len(skills) > skillsMax {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, fmt.Sprintf("it names more than %d skills", skillsMax))
	}
	if dup := firstDuplicate(skills); dup != "" {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, "it names the skill "+strconv.Quote(clip(dup))+" twice")
	}
	interval, err := controller.UserScheduleInterval(expr)
	if errors.Is(err, controller.ErrScheduleNeverFires) {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, "its schedule "+err.Error())
	}
	if err != nil {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, "its schedule is not a cron expression the operator reads: "+err.Error())
	}
	if interval < controller.UserScheduleMinInterval {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, fmt.Sprintf("it fires more often than every %s, the most a user schedule may", controller.UserScheduleMinInterval))
	}

	var notes []string
	// A job is created suspended, and the reconciler admits it only once
	// adopted, if it was paused, or if its schedule was read in another
	// time zone: the import
	// doesn't set spec.timeZone yet (#9880), so the job would fire at another
	// hour, and it waits until spec.timeZone names its Hermes zone.
	suspend := false
	annotations := map[string]string{JobIDAnnotation: id}
	if name := strings.TrimSpace(j.Name); name != "" {
		annotations[JobNameAnnotation] = name
	}
	if tz := in.Timezones[profile]; tz != "" && tz != "UTC" {
		annotations[TimezoneAnnotation] = tz
		notes = append(notes, "its schedule was read in "+tz+" and would now be read in UTC, so it is suspended and runs only once adopted, with its hours set in UTC")
		suspend = true
	}
	mode, deliverNote, original := deliveryMode(j.Deliver, j.Origin, in.ChatPlatforms)
	if deliverNote != "" {
		// Not a wait: it runs, posting where the schedule can (the home
		// channel, if that was a target) or store-only, and its record is
		// kept so a later release carries the rest over (#10780).
		annotations[DeliverAnnotation] = original
		notes = append(notes, deliverNote)
	}
	if paused(j) {
		annotations[PausedAnnotation] = "true"
		notes = append(notes, "it was paused in Hermes, so it is suspended and runs only once adopted")
		suspend = true
	}
	var dropped []string
	for name, v := range map[string]json.RawMessage{"model": j.Model, "enabled_toolsets": j.EnabledToolset, "risk": j.Risk} {
		if present(v) {
			dropped = append(dropped, name)
		}
	}
	sort.Strings(dropped)
	if len(dropped) > 0 {
		annotations[DroppedAnnotation] = strings.Join(dropped, ",")
		notes = append(notes, "left out (no AgentSchedule field): "+strings.Join(dropped, ", "))
	}
	for k, v := range annotations {
		if len(v) > annotationValueMax {
			return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, fmt.Sprintf("its %s is over %d bytes", strings.TrimPrefix(k, "kubeagents.x-k8s.io/"), annotationValueMax))
		}
	}
	maxTurns, why := jobMaxTurns(j.MaxTurns)
	if why != "" {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, why)
	}

	s := &agentv1alpha1.AgentSchedule{
		TypeMeta: metav1.TypeMeta{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "AgentSchedule"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      scheduleName(profile, id),
			Namespace: in.Namespace,
			Labels: map[string]string{
				agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser,
				MigratedFromLabel:                      MigratedFromHermesCron,
			},
			Annotations: annotations,
		},
		Spec: agentv1alpha1.AgentScheduleSpec{
			Schedule:   expr,
			Suspend:    suspend,
			ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: profile},
			Prompt:     prompt,
			Skills:     skills,
			Delivery:   agentv1alpha1.AgentScheduleDelivery{Mode: mode},
			MaxTurns:   maxTurns,
		},
	}
	o := Outcome{Profile: profile, JobID: id, Schedule: s, Notes: notes}
	if deliverNote != "" {
		if mode == agentv1alpha1.AgentScheduleDeliveryLocal {
			o.storeOnly(raw, ReasonUncarriedDelivery, true)
		} else {
			o.keepOriginal(raw)
		}
	}
	// A failure lane of its own is kept too, so a later release can carry
	// it (#10800).
	if note := failureLane(j.FailureDeliver, j.Deliver); note != "" {
		o.Notes = append(o.Notes, note)
		if o.Original == nil {
			o.keepOriginal(raw)
		}
	}
	if b, err := json.Marshal(s); err != nil || len(b) > objectMaxBytes {
		return keptOnly(profile, id, id, raw, in, ReasonOutOfBounds, fmt.Sprintf("the schedule it would make is over %d bytes", objectMaxBytes))
	}
	return o
}

// jobSkills is the job's skill list as cron_job_template.py reads it: a
// list, or a legacy single "skill", or none. Anything else is malformed.
func jobSkills(j hermesJob) ([]string, bool) {
	if present(j.Skills) {
		var skills []string
		if err := json.Unmarshal(j.Skills, &skills); err != nil {
			return nil, false
		}
		return skills, true
	}
	if s := strings.TrimSpace(j.Skill); s != "" {
		return []string{s}, true
	}
	return nil, true
}

// clip shortens an agent-written value for a log line.
func clip(s string) string {
	if len(s) <= clipMax {
		return s
	}
	return s[:clipMax] + "…"
}

// firstDuplicate is the first name that appears twice, or "".
func firstDuplicate(names []string) string {
	seen := map[string]bool{}
	for _, n := range names {
		if seen[n] {
			return n
		}
		seen[n] = true
	}
	return ""
}

// cronExpr is the job's 5-field cron expression, or why it has none: an
// interval or a one-shot job has no expression an AgentSchedule can hold.
func cronExpr(raw json.RawMessage) (string, string) {
	if !present(raw) {
		return "", "it has no schedule"
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return checkExpr(s)
	}
	var obj struct {
		Kind string `json:"kind"`
		Expr string `json:"expr"`
	}
	if err := json.Unmarshal(raw, &obj); err != nil {
		return "", "its schedule is neither a cron expression nor a schedule object"
	}
	if kind := strings.TrimSpace(obj.Kind); kind != "" && kind != scheduleKindCron {
		return "", "its schedule is of kind " + strconv.Quote(kind) + ", which an AgentSchedule cannot hold"
	}
	return checkExpr(obj.Expr)
}

func checkExpr(expr string) (string, string) {
	expr = strings.Join(strings.Fields(expr), " ")
	if expr == "" {
		return "", "its schedule has no cron expression"
	}
	if len(expr) > scheduleMaxLen || len(strings.Fields(expr)) != 5 {
		return "", "its schedule is not a 5-field cron expression"
	}
	return expr, ""
}

// deliveryMode maps Hermes's deliver (a string or list, comma-separated) to
// the CRD's two modes: local when every target is local or none can be
// posted to yet (store-only), chat when the home channel is among them.
// note is "" when the mapping loses nothing; original is what the job said.
//
// It loses nothing when every target is one the CRD can say: `local`, `chat`
// (the home channel), or, on an install with exactly one chat platform,
// `all` or that platform named bare. Hermes reads `all` as every platform
// with a home channel, and a bare platform as its home channel, except that
// with no home channel set it posts to the job's origin when that is on the
// platform: so a bare platform loses nothing only for a job whose origin
// isn't on it. A list of those is the same as its parts: chat keeps the
// run's report as local does and also posts it, so local alongside chat adds
// nothing. A deliver that is missing, empty or names no target is local, as
// Hermes reads it. Any other target (origin, a channel, a thread, another
// platform, `all` or a bare platform with none or several platforms, a bare
// platform the job's origin is on) the CRD cannot name yet, so it is noted,
// and the job posts only to the home channel when that was one of its
// targets, or else runs store-only (local).
func deliveryMode(raw, origin json.RawMessage, platforms []string) (mode, note, original string) {
	targets := deliverTargets(raw)
	original = strings.Join(targets, ",")
	if !slices.ContainsFunc(targets, func(t string) bool { return t != deliverLocal }) {
		return agentv1alpha1.AgentScheduleDeliveryLocal, "", original
	}
	homeChannel := func(t string) bool {
		if t == agentv1alpha1.AgentScheduleDeliveryChat {
			return true
		}
		if len(platforms) != 1 {
			return false
		}
		return t == deliverAll || (t == platforms[0] && !originOn(origin, t))
	}
	if !slices.ContainsFunc(targets, func(t string) bool { return t != deliverLocal && !homeChannel(t) }) {
		return agentv1alpha1.AgentScheduleDeliveryChat, "", original
	}
	// Some target the CRD can't name yet (#10780). The job keeps posting
	// where it already posted that the CRD can name, the home channel, and
	// otherwise runs store-only: each run's report is kept, and nothing is
	// posted anywhere the job didn't post.
	if slices.ContainsFunc(targets, homeChannel) {
		return agentv1alpha1.AgentScheduleDeliveryChat, "it delivered to " + original + ", and a schedule can't post to all of that yet, so it reports to the home channel only", original
	}
	return agentv1alpha1.AgentScheduleDeliveryLocal, "it delivered to " + original + ", which a schedule can't post to yet, so it runs store-only: each run's report is kept, not posted", original
}

// deliverTargets is a Hermes delivery value's targets: a string or list,
// comma-separated, blanks dropped; one that can't be read is one target
// that no rule matches.
func deliverTargets(raw json.RawMessage) []string {
	if !present(raw) {
		return nil
	}
	var one string
	var many []string
	switch {
	case json.Unmarshal(raw, &one) == nil:
		return splitTargets([]string{one})
	case json.Unmarshal(raw, &many) == nil:
		return splitTargets(many)
	}
	return []string{"(unreadable)"}
}

// laneTargets is a delivery's targets as the lane they reach: no target is
// local, as Hermes reads it; local alongside anything else adds nothing (the
// run's report is kept either way); order and repeats don't matter.
func laneTargets(targets []string) []string {
	if len(targets) == 0 {
		return []string{deliverLocal}
	}
	var out []string
	for _, t := range targets {
		if t != deliverLocal && !slices.Contains(out, t) {
			out = append(out, t)
		}
	}
	if len(out) == 0 {
		return []string{deliverLocal}
	}
	slices.Sort(out)
	return out
}

// failureLane is a note for a job whose failure notices went somewhere its
// reports didn't, or "". Hermes sends a failed run's notices to
// failure_deliver when it names any target, else to deliver. A schedule has
// no failure route yet (#10800), so a failed run's report goes where its
// other reports go, and the failure lane gets nothing until a later release
// carries it from the job's kept record.
func failureLane(failure, deliver json.RawMessage) string {
	f := deliverTargets(failure)
	if len(f) == 0 || slices.Equal(laneTargets(f), laneTargets(deliverTargets(deliver))) {
		return ""
	}
	return "its failure notices went to " + clip(strings.Join(f, ",")) + ", which a schedule can't route yet, so a failed run's report goes where its other reports go"
}

// originOn is whether the job's origin may be on platform: Hermes posts a
// bare platform there when the platform has no home channel. An origin that
// can't be read may be, so it counts.
func originOn(origin json.RawMessage, platform string) bool {
	if !present(origin) {
		return false
	}
	var o struct {
		Platform *string `json:"platform"`
	}
	if json.Unmarshal(origin, &o) != nil || o.Platform == nil {
		return true
	}
	return *o.Platform == platform
}

func splitTargets(in []string) []string {
	var out []string
	for _, s := range in {
		for _, t := range strings.Split(s, ",") {
			if t = strings.TrimSpace(t); t != "" {
				out = append(out, t)
			}
		}
	}
	return out
}

// jobMaxTurns maps max_turns to maxTurns, within the CRD's bounds.
func jobMaxTurns(raw json.RawMessage) (*int32, string) {
	if !present(raw) {
		return nil, ""
	}
	var n float64
	if err := json.Unmarshal(raw, &n); err != nil || n != float64(int64(n)) {
		return nil, "its max_turns is not a whole number"
	}
	if n < maxTurnsMin || n > maxTurnsMax {
		return nil, fmt.Sprintf("its max_turns is outside %d to %d", maxTurnsMin, maxTurnsMax)
	}
	v := int32(n)
	return &v, ""
}

// paused is any of Hermes's three ways to say a job is paused.
func paused(j hermesJob) bool {
	return (j.Enabled != nil && !*j.Enabled) || strings.EqualFold(strings.TrimSpace(j.State), hermesStatePaused) || present(j.PausedAt)
}

// present is a field that is there and not null or empty.
func present(raw json.RawMessage) bool {
	s := strings.TrimSpace(string(raw))
	return s != "" && s != "null" && s != `""` && s != "[]" && s != "{}"
}

// scheduleName is the object's name: deterministic per profile and job id,
// so a run again creates nothing new, and a valid DNS label.
func scheduleName(profile, id string) string {
	sum := sha256.Sum256([]byte(profile + "\x00" + id))
	part := strings.Trim(dnsPart(profile), "-")
	if len(part) > profileNamePartMax {
		part = strings.Trim(part[:profileNamePartMax], "-")
	}
	name := namePrefix + part + "-" + hex.EncodeToString(sum[:])[:nameHashLen]
	if part == "" {
		name = namePrefix + hex.EncodeToString(sum[:])[:nameHashLen]
	}
	if errs := validation.IsDNS1123Label(name); len(errs) > 0 {
		return namePrefix + hex.EncodeToString(sum[:])[:nameHashLen]
	}
	return name
}

func dnsPart(s string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(s) {
		if r >= 'a' && r <= 'z' || r >= '0' && r <= '9' || r == '-' {
			b.WriteRune(r)
		} else {
			b.WriteByte('-')
		}
	}
	return b.String()
}

// kept is o, a job that would run, kept instead as a kept-only record for
// reason (Run: the cap full, the API server refusing it), named as o was so
// a run again finds it. ok is false when o carries no job to keep.
func (o Outcome) kept(reason StoreOnlyReason, why string) (Outcome, bool) {
	if o.Schedule == nil || o.raw == nil {
		return o, false
	}
	k := keptOnly(o.Profile, o.JobID, o.JobID, o.raw, o.in, reason, why)
	k.raw, k.in = o.raw, o.in
	return k, true
}

// FileOriginalKey is the key a profile's unreadable jobs.json is kept
// under in its originals Secret: never a schedule's name, which starts
// "user-".
const FileOriginalKey = "jobs.json"

// fileOriginal is a jobs.json that was read but isn't a jobs file, kept as a
// free-standing record with no schedule: its first OriginalMaxBytes, with
// the whole file's length and sha256.
func fileOriginal(data []byte) *Original {
	sum := sha256.Sum256(data)
	return &Original{Key: FileOriginalKey, Record: slices.Clone(data[:min(len(data), OriginalMaxBytes)]), FileSize: len(data), FileSHA256: hex.EncodeToString(sum[:])}
}

// takenElsewhere is o kept, never run, under a name of its own, since
// another object holds o's name: named from o's own name, which is already
// one per job (an id, or for a job with none usable its bytes), so a run
// again finds the same whatever happened to the holder, and two jobs never
// share one. It keeps o's job-id annotation, which is likewise its own.
func (o Outcome) takenElsewhere() Outcome {
	key := "\x00taken:" + o.Schedule.Name
	k := keptOnly(o.Profile, o.JobID, key, o.raw, o.in, ReasonNameTaken, "its name "+o.Schedule.Name+" is held by another schedule")
	k.Schedule.Annotations[JobIDAnnotation] = o.Schedule.Annotations[JobIDAnnotation]
	k.raw, k.in = o.raw, o.in
	return k
}
